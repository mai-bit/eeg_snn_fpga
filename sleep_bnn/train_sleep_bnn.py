# -*- coding: utf-8 -*-
"""
Sleep-EDF 单通道 Fpz-Cz：纯 PyTorch+NumPy 零额外依赖版
硬件友好特征优选 (Top-7 vs Full-16) + 5-Seed 5 分类 BNN 消融训练 + Q6.10 硬件折叠逐比特验证
"""
import argparse
import copy
import csv
import json
import random
from pathlib import Path

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
from torch.utils.data import DataLoader, TensorDataset

CLASS_NAMES = ["W", "N1", "N2", "N3", "REM"]
NUM_CLASSES = 5
H_DIM = 64
SEEDS = [42, 142, 242, 342, 442]


def set_seed(seed: int):
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)


# ============================================================
# 纯 NumPy 评估指标 (Accuracy, Macro-F1, Cohen's Kappa)
# ============================================================
def compute_metrics(y_true: np.ndarray, y_pred: np.ndarray, num_classes: int = 5):
    cm = np.zeros((num_classes, num_classes), dtype=np.int64)
    for t, p in zip(y_true, y_pred):
        cm[int(t), int(p)] += 1
    total = cm.sum()
    acc = float(np.trace(cm) / max(total, 1)) * 100.0

    f1s = []
    for c in range(num_classes):
        tp = cm[c, c]
        fp = cm[:, c].sum() - tp
        fn = cm[c, :].sum() - tp
        denom = 2 * tp + fp + fn
        f1s.append((2.0 * tp / denom * 100.0) if denom > 0 else 0.0)
    mf1 = float(np.mean(f1s))

    po = np.trace(cm) / max(total, 1)
    pe = np.sum(cm.sum(axis=0) * cm.sum(axis=1)) / float(max(total * total, 1))
    kappa = float((po - pe) / (1.0 - pe)) if abs(1.0 - pe) > 1e-12 else 0.0
    return {"acc": acc, "mf1": mf1, "kappa": kappa, "per_f1": f1s}


# ============================================================
# 二值算子与 3 种对比模型 (5 分类)
# ============================================================
def binary_weight(w: torch.Tensor) -> torch.Tensor:
    return torch.where(w >= 0, torch.ones_like(w), -torch.ones_like(w))


class BinaryActivationSTE(torch.autograd.Function):
    @staticmethod
    def forward(ctx, x):
        ctx.save_for_backward(x)
        return torch.where(x >= 0, torch.ones_like(x), -torch.ones_like(x))

    @staticmethod
    def backward(ctx, grad_output):
        (x,) = ctx.saved_tensors
        return grad_output * (torch.abs(x) <= 1.0).float()


def binary_act(x):
    return BinaryActivationSTE.apply(x)


class STEBinaryLinear(nn.Linear):
    def forward(self, x):
        w_bin = binary_weight(self.weight)
        w_ste = self.weight + (w_bin - self.weight).detach()
        return F.linear(x, w_ste, self.bias)


class FCBaseline(nn.Module):
    def __init__(self, feat_dim: int, num_classes: int = NUM_CLASSES):
        super().__init__()
        self.net = nn.Sequential(
            nn.Linear(feat_dim * 3, H_DIM),
            nn.BatchNorm1d(H_DIM),
            nn.ReLU(),
            nn.Linear(H_DIM, H_DIM),
            nn.BatchNorm1d(H_DIM),
            nn.ReLU(),
            nn.Linear(H_DIM, num_classes),
        )

    def forward(self, x):
        return self.net(x.reshape(x.size(0), -1))


class STE_BN_BNN(nn.Module):
    def __init__(self, feat_dim: int, num_classes: int = NUM_CLASSES):
        super().__init__()
        self.bl1 = STEBinaryLinear(feat_dim, H_DIM, bias=False)
        self.bn1 = nn.BatchNorm1d(H_DIM)
        self.bl2 = STEBinaryLinear(H_DIM, H_DIM, bias=False)
        self.bn2 = nn.BatchNorm1d(H_DIM)
        self.bl3 = STEBinaryLinear(H_DIM, num_classes, bias=True)

    def forward(self, x):
        x_center = x[:, 1, :]
        h1 = binary_act(self.bn1(self.bl1(x_center)))
        h2 = binary_act(self.bn2(self.bl2(h1)))
        return self.bl3(h2)


class Temp3W_Res_STE_BN_BNN(nn.Module):
    def __init__(self, feat_dim: int, num_classes: int = NUM_CLASSES):
        super().__init__()
        self.temp_conv = nn.Conv1d(feat_dim, feat_dim, kernel_size=3, padding=0, bias=False)
        self.temp_bn = nn.BatchNorm1d(feat_dim)

        self.in_bl = STEBinaryLinear(feat_dim, H_DIM, bias=False)
        self.in_bn = nn.BatchNorm1d(H_DIM)

        self.res_bl1 = STEBinaryLinear(H_DIM, H_DIM, bias=False)
        self.res_bn1 = nn.BatchNorm1d(H_DIM)
        self.res_bl2 = STEBinaryLinear(H_DIM, H_DIM, bias=False)
        self.res_bn2 = nn.BatchNorm1d(H_DIM)

        self.out_bl = STEBinaryLinear(H_DIM, num_classes, bias=True)

    def forward(self, x):
        x_feat = self.temp_bn(self.temp_conv(x.permute(0, 2, 1))).squeeze(-1)
        h0 = binary_act(self.in_bn(self.in_bl(x_feat)))
        h1 = binary_act(self.res_bn1(self.res_bl1(h0)))
        h2 = binary_act(self.res_bn2(self.res_bl2(h1)))
        h_out = binary_act(h0 + h2)
        return self.out_bl(h_out)


# ============================================================
# 被试级标准化、3 窗拼接、被试级划分与特征可分性打分
# ============================================================
def normalize_within_subject(X: np.ndarray, groups: np.ndarray) -> np.ndarray:
    X_out = np.empty_like(X, dtype=np.float32)
    for g in np.unique(groups):
        m = groups == g
        seg = X[m].astype(np.float64)
        mu = np.mean(seg, axis=0, keepdims=True)
        sd = np.std(seg, axis=0, keepdims=True) + 1e-8
        seg = (seg - mu) / sd
        X_out[m] = np.nan_to_num(seg, nan=0.0, posinf=0.0, neginf=0.0).astype(np.float32)
    return X_out


def build_temporal_3w(X: np.ndarray, groups: np.ndarray) -> np.ndarray:
    N, D = X.shape
    X_seq = np.empty((N, 3, D), dtype=np.float32)
    for g in np.unique(groups):
        idx = np.where(groups == g)[0]
        seg = X[idx]
        if len(seg) == 1:
            seq_g = np.repeat(seg[:, None, :], 3, axis=1)
        else:
            prev_s = np.vstack([seg[:1], seg[:-1]])
            next_s = np.vstack([seg[1:], seg[-1:]])
            seq_g = np.stack([prev_s, seg, next_s], axis=1)
        X_seq[idx] = seq_g
    return X_seq


def split_subjects(groups: np.ndarray, seed: int = 42):
    subjs = np.unique(groups)
    rng = np.random.default_rng(seed)
    perm = rng.permutation(subjs)
    n_te = max(1, int(round(len(subjs) * 0.20)))
    n_va = max(1, int(round(len(subjs) * 0.16)))
    te_set = set(perm[:n_te])
    va_set = set(perm[n_te : n_te + n_va])
    tr_idx = np.where([g not in te_set and g not in va_set for g in groups])[0]
    va_idx = np.where([g in va_set for g in groups])[0]
    te_idx = np.where([g in te_set for g in groups])[0]
    return tr_idx, va_idx, te_idx


def rank_features_fisher_anova(X: np.ndarray, y: np.ndarray) -> np.ndarray:
    """多类 ANOVA F-score (类间方差 / 类内方差) 评估特征区分度（纯 NumPy，零依赖）。"""
    N, D = X.shape
    mu_all = np.mean(X, axis=0)
    between = np.zeros(D, dtype=np.float64)
    within = np.zeros(D, dtype=np.float64)
    for c in range(NUM_CLASSES):
        xc = X[y == c]
        if len(xc) == 0:
            continue
        mu_c = np.mean(xc, axis=0)
        between += len(xc) * (mu_c - mu_all) ** 2
        within += np.sum((xc - mu_c) ** 2, axis=0)
    f_score = (between / max(NUM_CLASSES - 1, 1)) / (within / max(N - NUM_CLASSES, 1) + 1e-12)
    return f_score


# ============================================================
# Q6.10 硬件折叠逐比特验证
# ============================================================
def verify_5class_hw_folding(model: Temp3W_Res_STE_BN_BNN, X_test: np.ndarray, y_test: np.ndarray, q_frac: int = 10):
    model.eval()
    with torch.no_grad():
        logits_pt = model(torch.from_numpy(X_test)).cpu().numpy()
        pred_pt = np.argmax(logits_pt, axis=1)

    w_c = model.temp_conv.weight.detach().cpu().numpy().astype(np.float64)
    g_c = model.temp_bn.weight.detach().cpu().numpy().astype(np.float64)
    b_c = model.temp_bn.bias.detach().cpu().numpy().astype(np.float64)
    m_c = model.temp_bn.running_mean.detach().cpu().numpy().astype(np.float64)
    v_c = model.temp_bn.running_var.detach().cpu().numpy().astype(np.float64)
    s_c = g_c / np.sqrt(v_c + model.temp_bn.eps)
    w_conv_f = w_c * s_c[:, None, None]
    b_conv_f = b_c - m_c * s_c

    def fold_bn(w_bin, bn):
        gamma = bn.weight.detach().cpu().numpy().astype(np.float64)
        beta = bn.bias.detach().cpu().numpy().astype(np.float64)
        mean = bn.running_mean.detach().cpu().numpy().astype(np.float64)
        var = bn.running_var.detach().cpu().numpy().astype(np.float64)
        a = gamma / np.sqrt(var + bn.eps)
        w_eff = w_bin.copy()
        tau = np.zeros_like(gamma)
        for j in range(len(gamma)):
            if a[j] > 0:
                tau[j] = mean[j] - beta[j] / a[j]
            elif a[j] < 0:
                w_eff[j] = -w_bin[j]
                tau[j] = -(mean[j] - beta[j] / a[j])
            else:
                tau[j] = -1e9 if beta[j] >= 0 else 1e9
        return w_eff, tau

    w_in_eff, tau_in = fold_bn(binary_weight(model.in_bl.weight).detach().cpu().numpy(), model.in_bn)
    w_r1_eff, tau_r1 = fold_bn(binary_weight(model.res_bl1.weight).detach().cpu().numpy(), model.res_bn1)
    w_r2_eff, tau_r2 = fold_bn(binary_weight(model.res_bl2.weight).detach().cpu().numpy(), model.res_bn2)

    w_r1_bits = (w_r1_eff > 0).astype(np.uint8)
    T_r1 = np.clip(np.ceil((tau_r1 + H_DIM) / 2.0 - 1e-12).astype(np.int32), 0, H_DIM + 1)
    w_r2_bits = (w_r2_eff > 0).astype(np.uint8)
    T_r2 = np.clip(np.ceil((tau_r2 + H_DIM) / 2.0 - 1e-12).astype(np.int32), 0, H_DIM + 1)

    w_out_bits = (binary_weight(model.out_bl.weight).detach().cpu().numpy() > 0).astype(np.uint8)
    b_out = model.out_bl.bias.detach().cpu().numpy().astype(np.float64)

    S = 1 << q_frac
    X_q = np.round(X_test * S).astype(np.int32)
    w_conv_q = np.round(w_conv_f * S).astype(np.int32)
    b_conv_q = np.round(b_conv_f * S).astype(np.int32)
    x_feat_q = (np.einsum("ntd,odt->no", X_q, w_conv_q) >> q_frac) + b_conv_q[None, :]

    z0_q = x_feat_q @ w_in_eff.astype(np.int32).T
    h0_q = (z0_q >= np.round(tau_in * S).astype(np.int32)[None, :]).astype(np.uint8)

    p1_q = np.sum(~(h0_q[:, None, :] ^ w_r1_bits[None, :, :]) & 1, axis=2, dtype=np.int32)
    h1_q = (p1_q >= T_r1[None, :]).astype(np.uint8)
    p2_q = np.sum(~(h1_q[:, None, :] ^ w_r2_bits[None, :, :]) & 1, axis=2, dtype=np.int32)
    h2_q = (p2_q >= T_r2[None, :]).astype(np.uint8)
    hout_q = h0_q | h2_q

    p_out = np.sum(~(hout_q[:, None, :] ^ w_out_bits[None, :, :]) & 1, axis=2, dtype=np.int32)
    b_out_q = np.round(b_out * 128.0).astype(np.int32)
    pred_hw = np.argmax((p_out << 8) + b_out_q[None, :], axis=1)

    match_rate = float(np.mean(pred_hw == pred_pt) * 100.0)
    m_hw = compute_metrics(y_test, pred_hw)
    return match_rate, m_hw["acc"], m_hw["mf1"]


def train_and_eval(model, X_tr, y_tr, X_va, y_va, X_te, y_te, epochs=50, lr=1.5e-3, device="cpu"):
    model = model.to(device)
    counts = np.bincount(y_tr, minlength=NUM_CLASSES).astype(np.float32)
    weights = np.sqrt(counts.sum() / (NUM_CLASSES * np.maximum(counts, 1.0)))
    criterion = nn.CrossEntropyLoss(weight=torch.tensor(weights, dtype=torch.float32, device=device))
    optimizer = torch.optim.Adam(model.parameters(), lr=lr, weight_decay=1e-5)

    tr_loader = DataLoader(TensorDataset(torch.from_numpy(X_tr), torch.from_numpy(y_tr)), batch_size=256, shuffle=True, drop_last=True)
    best_mf1, best_state, patience = -1.0, None, 0

    for _ in range(epochs):
        model.train()
        for xb, yb in tr_loader:
            xb, yb = xb.to(device), yb.to(device)
            optimizer.zero_grad()
            loss = criterion(model(xb), yb)
            loss.backward()
            optimizer.step()

        model.eval()
        with torch.no_grad():
            va_pred = model(torch.from_numpy(X_va).to(device)).argmax(dim=1).cpu().numpy()
            va_mf1 = compute_metrics(y_va, va_pred)["mf1"]
        if va_mf1 > best_mf1:
            best_mf1 = va_mf1
            best_state = copy.deepcopy(model.state_dict())
            patience = 0
        else:
            patience += 1
            if patience >= 10:
                break

    model.load_state_dict(best_state)
    model.eval()
    with torch.no_grad():
        te_pred = model(torch.from_numpy(X_te).to(device)).argmax(dim=1).cpu().numpy()
    return model, compute_metrics(y_te, te_pred)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--cache-dir", type=str, default="sleep_bnn/data_cache")
    parser.add_argument("--out-dir", type=str, default="sleep_bnn/results")
    parser.add_argument("--top-k", type=int, default=7)
    parser.add_argument("--epochs", type=int, default=50)
    args = parser.parse_args()

    cache_dir = Path(args.cache_dir)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    X_raw = np.load(cache_dir / "X_feat.npy")
    y_all = np.load(cache_dir / "y.npy")
    groups = np.load(cache_dir / "groups.npy", allow_pickle=True)
    col_names = list(np.load(cache_dir / "col_names.npy", allow_pickle=True))

    X_norm = normalize_within_subject(X_raw, groups)
    device = "cuda" if torch.cuda.is_available() else "cpu"

    # 1. 5-Seed 训练集平均 ANOVA F-score 特征优选 (纯 NumPy 毫秒级完成)
    score_accum = np.zeros(len(col_names), dtype=np.float64)
    for seed in SEEDS:
        tr_idx, _, _ = split_subjects(groups, seed=seed)
        score_accum += rank_features_fisher_anova(X_norm[tr_idx], y_all[tr_idx])
    score_avg = score_accum / len(SEEDS)
    order = np.argsort(score_avg)[::-1]

    print("=== 16 维硬件友好特征可分性排序 (5-Seed ANOVA F-score) ===")
    for rank, idx in enumerate(order, 1):
        mark = " <-- TOP-7" if rank <= args.top_k else ""
        print(f"  #{rank:2d}  {col_names[idx]:18s} : {score_avg[idx]:8.1f}{mark}")

    top_indices = order[: args.top_k].tolist()
    top_names = [col_names[i] for i in top_indices]
    (out_dir / "selected_features.json").write_text(
        json.dumps({"top_k": args.top_k, "indices": top_indices, "names": top_names}, indent=2),
        encoding="utf-8",
    )

    # 2. 5-Seed 消融对比: Top-7 vs Full-16
    subsets = {f"Top{args.top_k}": top_indices, f"Full{len(col_names)}": list(range(len(col_names)))}
    rows = []

    for sub_name, feat_idx in subsets.items():
        X_sub = build_temporal_3w(X_norm[:, feat_idx], groups)
        D = len(feat_idx)
        print(f"\n================ 子集: {sub_name} (D={D}) ================")

        for model_name, cls in [
            ("FC_FP32", FCBaseline),
            ("STE_BN_BNN", STE_BN_BNN),
            ("Temp3W_Res_STE_BN_BNN", Temp3W_Res_STE_BN_BNN),
        ]:
            seed_res = []
            for seed in SEEDS:
                set_seed(seed)
                tr_idx, va_idx, te_idx = split_subjects(groups, seed=seed)
                model = cls(feat_dim=D, num_classes=NUM_CLASSES)
                model, m = train_and_eval(
                    model,
                    X_sub[tr_idx], y_all[tr_idx],
                    X_sub[va_idx], y_all[va_idx],
                    X_sub[te_idx], y_all[te_idx],
                    epochs=args.epochs, device=device,
                )

                hw_match = np.nan
                if model_name == "Temp3W_Res_STE_BN_BNN" and sub_name == f"Top{args.top_k}":
                    torch.save(model.state_dict(), out_dir / f"seed{seed}_{sub_name}_{model_name}.pth")
                    hw_match, _, _ = verify_5class_hw_folding(model.cpu(), X_sub[te_idx], y_all[te_idx], q_frac=10)

                seed_res.append((m["acc"], m["mf1"], m["kappa"], hw_match))
                rows.append([sub_name, model_name, seed, f"{m['acc']:.2f}", f"{m['mf1']:.2f}", f"{m['kappa']:.4f}", "" if np.isnan(hw_match) else f"{hw_match:.2f}"])

            arr = np.array(seed_res, dtype=np.float64)
            hw_str = f" | Q6.10 HW Match: {np.nanmean(arr[:, 3]):.2f}%" if not np.isnan(arr[:, 3]).all() else ""
            print(
                f"  {model_name:22s} | Acc: {arr[:,0].mean():.2f}±{arr[:,0].std():.2f}% "
                f"| MF1: {arr[:,1].mean():.2f}±{arr[:,1].std():.2f}% "
                f"| Kappa: {arr[:,2].mean():.3f}±{arr[:,2].std():.3f}{hw_str}"
            )

    csv_path = out_dir / "sleep_edf_5seed_results.csv"
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["subset", "model", "seed", "acc", "macro_f1", "kappa", "hw_q610_match"])
        w.writerows(rows)
    print(f"\n全部实验结果已保存至: {csv_path}")


if __name__ == "__main__":
    main()
