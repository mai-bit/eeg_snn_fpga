# -*- coding: utf-8 -*-
"""
CHB-MIT 单通道 (F3-C3) 7维二值网络高 BalAcc 消融与组合脚本
基准模型：Temp3W_Res_STE_BN_BNN (7维特征 A)
消融因子：
  1) H_DIM: 64 -> 128
  2) use_res_bn: False -> True (残差相加后经 BN 再二值化，部署时可折叠进阈值比较)
  3) pos_weight: 1.0 -> 1.25 / 1.35 (仅训练损失加权，推理零硬件开销)
"""

import copy
import json
import random
import warnings
from pathlib import Path

import numpy as np
import pandas as pd

import torch
import torch.nn as nn
import torch.nn.functional as F
import torch.optim as optim
from torch.utils.data import TensorDataset, DataLoader

from sklearn.model_selection import GroupShuffleSplit
from sklearn.preprocessing import StandardScaler
from sklearn.metrics import (
    accuracy_score,
    balanced_accuracy_score,
    precision_score,
    f1_score,
    confusion_matrix,
    roc_auc_score,
    average_precision_score,
)

warnings.filterwarnings("ignore")

# ============================================================
# 1. 路径与 7 维主线配置
# ============================================================
DATA_ROOT = Path(r"D:\FPGA\dataset\CHB-MIT数据集\chbmit_feat27")
OUTPUT_ROOT = Path(r"D:\FPGA\dataset\CHB-MIT数据集\evaluation_results_3.0")
OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)

CHANNEL_CONFIG = "single_F3-C3"

FEATURES_7D = [
    "dwt_rel_energy",
    "var",
    "rms",
    "zcr",
    "hj_mob",
    "beta_rel",
    "hj_comp",
]

# 先单独、再组合（可注释部分配置实现逐组运行）
EXP_CONFIGS = [
    # --- 基准 ---
    {"name": "Base_H64",                    "h_dim": 64,  "use_res_bn": False, "pos_weight": 1.00},
    # --- 单独测试 1 / 2 / 3 ---
    {"name": "Only1_H128",                  "h_dim": 128, "use_res_bn": False, "pos_weight": 1.00},
    {"name": "Only2_ResBN",                 "h_dim": 64,  "use_res_bn": True,  "pos_weight": 1.00},
    {"name": "Only3_PosW125",               "h_dim": 64,  "use_res_bn": False, "pos_weight": 1.25},
    {"name": "Only3_PosW135",               "h_dim": 64,  "use_res_bn": False, "pos_weight": 1.35},
    # --- 组合测试 ---
    {"name": "Comb12_H128_ResBN",           "h_dim": 128, "use_res_bn": True,  "pos_weight": 1.00},
    {"name": "Comb13_H128_PosW125",         "h_dim": 128, "use_res_bn": False, "pos_weight": 1.25},
    {"name": "Comb23_ResBN_PosW125",        "h_dim": 64,  "use_res_bn": True,  "pos_weight": 1.25},
    {"name": "Comb123_H128_ResBN_PosW125",  "h_dim": 128, "use_res_bn": True,  "pos_weight": 1.25},
]

NEG_MULTIPLIER = 3
MIN_THRESHOLD = 0.30
MAX_THRESHOLD = 0.90
THRESHOLDS = np.linspace(MIN_THRESHOLD, MAX_THRESHOLD, 61)

SEED_LIST = [42, 142, 242, 342, 442]
TEST_SIZE = 0.20
VAL_SIZE = 0.20
MAX_SPLIT_TRIES = 300
EPOCHS = 100
BATCH_SIZE = 256
LEARNING_RATE = 1e-3
WEIGHT_DECAY = 1e-5
PATIENCE = 15

OUT_DIM = 2
DEVICE = torch.device("cuda" if torch.cuda.is_available() else "cpu")


# ============================================================
# 2. 随机种子与数据预处理（与主线严格一致）
# ============================================================
def set_seed(seed=42):
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)
    torch.backends.cudnn.deterministic = True
    torch.backends.cudnn.benchmark = False


def select_feature_columns(col_names, subset_features):
    selected = []
    col_names = list(col_names)
    channel_prefixes = []
    for name in col_names:
        prefix = name.split("_", 1)[0]
        if prefix not in channel_prefixes:
            channel_prefixes.append(prefix)

    for prefix in channel_prefixes:
        for feature in subset_features:
            target = f"{prefix}_{feature}"
            if target not in col_names:
                raise ValueError(f"特征列不存在：{target}")
            selected.append(col_names.index(target))
    return np.asarray(selected, dtype=np.int64)


def build_temporal_context_3w(X_sub, groups_sub):
    N, D = X_sub.shape
    X_seq = np.empty((N, 3, D), dtype=np.float32)
    for g in np.unique(groups_sub):
        idx = np.where(groups_sub == g)[0]
        seg = X_sub[idx]
        if len(seg) == 1:
            seq_g = np.repeat(seg[:, None, :], 3, axis=1)
        else:
            prev_s = np.vstack([seg[:1], seg[:-1]])
            curr_s = seg
            next_s = np.vstack([seg[1:], seg[-1:]])
            seq_g = np.stack([prev_s, curr_s, next_s], axis=1)
        X_seq[idx] = seq_g
    return X_seq


def load_config_data(config_name):
    folder = DATA_ROOT / config_name
    X = np.load(folder / "X_feat.npy")
    y = np.load(folder / "y.npy")
    groups = np.load(folder / "groups.npy")
    col_names = np.load(folder / "col_names.npy", allow_pickle=True)
    return X, y.astype(np.int64), groups.astype(str), col_names


def normalize_within_subject(X_sub, groups_sub):
    X_norm = np.empty_like(X_sub, dtype=np.float32)
    for g in np.unique(groups_sub):
        mask = (groups_sub == g)
        scaler = StandardScaler()
        seg = scaler.fit_transform(X_sub[mask].astype(np.float64))
        seg = np.nan_to_num(seg, nan=0.0, posinf=0.0, neginf=0.0)
        X_norm[mask] = seg.astype(np.float32)
    return X_norm


def split_by_subject(X, y, groups, seed=42):
    for attempt in range(MAX_SPLIT_TRIES):
        current_seed = seed + attempt
        splitter_test = GroupShuffleSplit(n_splits=1, test_size=TEST_SIZE, random_state=current_seed)
        train_val_idx, test_idx = next(splitter_test.split(X, y, groups))

        X_tv, y_tv, g_tv = X[train_val_idx], y[train_val_idx], groups[train_val_idx]
        if len(np.unique(g_tv)) < 2:
            continue

        relative_val_size = VAL_SIZE / (1.0 - TEST_SIZE)
        splitter_val = GroupShuffleSplit(n_splits=1, test_size=relative_val_size, random_state=current_seed + 10000)
        train_rel_idx, val_rel_idx = next(splitter_val.split(X_tv, y_tv, g_tv))

        train_idx = train_val_idx[train_rel_idx]
        val_idx = train_val_idx[val_rel_idx]

        if (
            len(np.unique(y[train_idx])) == 2
            and len(np.unique(y[val_idx])) == 2
            and len(np.unique(y[test_idx])) == 2
        ):
            return train_idx, val_idx, test_idx
    raise RuntimeError("无法获得有效的被试级划分。")


def downsample_training_set(X_tr, y_tr, neg_multiplier=NEG_MULTIPLIER, seed=42):
    class0 = np.where(y_tr == 0)[0]
    class1 = np.where(y_tr == 1)[0]
    rng = np.random.default_rng(seed)
    n_neg_keep = min(len(class0), int(len(class1) * neg_multiplier))
    selected0 = rng.choice(class0, size=n_neg_keep, replace=False)
    selected = np.concatenate([selected0, class1])
    rng.shuffle(selected)
    return X_tr[selected], y_tr[selected]


# ============================================================
# 3. FPGA 友好二值网络定义（支持 H_DIM 与残差后 BN 开关）
# ============================================================
def binary_weight(weight: torch.Tensor) -> torch.Tensor:
    return torch.where(weight >= 0, torch.ones_like(weight), -torch.ones_like(weight))


class BinaryActivationSTE(torch.autograd.Function):
    @staticmethod
    def forward(ctx, x):
        ctx.save_for_backward(x)
        return torch.where(x >= 0, torch.ones_like(x), -torch.ones_like(x))

    @staticmethod
    def backward(ctx, grad_output):
        x, = ctx.saved_tensors
        mask = (torch.abs(x) <= 1.0).float()
        return grad_output * mask


def binary_act(x):
    return BinaryActivationSTE.apply(x)


class STEBinaryLinear(nn.Linear):
    def forward(self, x):
        w_bin = binary_weight(self.weight)
        w_ste = self.weight + (w_bin - self.weight).detach()
        return F.linear(x, w_ste, self.bias)


class Temp3W_Res_STE_BN_BNN_Configurable(nn.Module):
    def __init__(self, feat_dim, h_dim=64, use_res_bn=False):
        super().__init__()
        self.use_res_bn = use_res_bn

        self.temp_conv = nn.Conv1d(
            in_channels=feat_dim,
            out_channels=feat_dim,
            kernel_size=3,
            padding=0,
            bias=False,
        )
        self.temp_bn = nn.BatchNorm1d(feat_dim)

        self.in_bl = STEBinaryLinear(feat_dim, h_dim, bias=False)
        self.in_bn = nn.BatchNorm1d(h_dim)

        self.res_bl1 = STEBinaryLinear(h_dim, h_dim, bias=False)
        self.res_bn1 = nn.BatchNorm1d(h_dim)
        self.res_bl2 = STEBinaryLinear(h_dim, h_dim, bias=False)
        self.res_bn2 = nn.BatchNorm1d(h_dim)

        if self.use_res_bn:
            self.post_res_bn = nn.BatchNorm1d(h_dim)

        self.out_bl = STEBinaryLinear(h_dim, OUT_DIM, bias=True)

    def forward(self, x):
        x_feat = self.temp_bn(self.temp_conv(x.permute(0, 2, 1))).squeeze(-1)
        h0 = binary_act(self.in_bn(self.in_bl(x_feat)))
        h1 = binary_act(self.res_bn1(self.res_bl1(h0)))
        h2 = binary_act(self.res_bn2(self.res_bl2(h1)))

        res_sum = h0 + h2
        if self.use_res_bn:
            res_sum = self.post_res_bn(res_sum)
        h_out = binary_act(res_sum)
        return self.out_bl(h_out)


# ============================================================
# 4. 训练与评估
# ============================================================
def make_loader(X, y, batch_size, shuffle):
    n_total = len(X)
    bs = min(batch_size, n_total)
    if shuffle and n_total < batch_size and n_total % 2 == 1:
        bs = max(2, n_total - 1)
    drop_last = bool(shuffle and n_total > bs)
    dataset = TensorDataset(torch.tensor(X, dtype=torch.float32), torch.tensor(y, dtype=torch.long))
    return DataLoader(dataset, batch_size=bs, shuffle=shuffle, drop_last=drop_last)


def train_one_epoch(model, loader, optimizer, criterion):
    model.train()
    total_loss, total_correct, total_count = 0.0, 0, 0
    for xb, yb in loader:
        xb, yb = xb.to(DEVICE), yb.to(DEVICE)
        optimizer.zero_grad()
        logits = model(xb)
        loss = criterion(logits, yb)
        loss.backward()
        optimizer.step()
        total_loss += loss.item() * len(yb)
        total_correct += (torch.argmax(logits, dim=1) == yb).sum().item()
        total_count += len(yb)
    return total_loss / max(total_count, 1), total_correct / max(total_count, 1)


def predict_probs(model, X):
    model.eval()
    loader = DataLoader(TensorDataset(torch.tensor(X, dtype=torch.float32)), batch_size=2048, shuffle=False)
    probs_list = []
    with torch.no_grad():
        for (xb,) in loader:
            xb = xb.to(DEVICE)
            probs_list.append(torch.softmax(model(xb), dim=1)[:, 1].cpu().numpy())
    return np.concatenate(probs_list)


def select_threshold_youden(y_true, y_prob, min_th=MIN_THRESHOLD, thresholds=THRESHOLDS):
    candidates = [float(th) for th in thresholds if float(th) >= min_th]
    best_th, best_j, best_f1, best_bal = candidates[0], -1e9, -1.0, -1.0
    for th in candidates:
        pred = (y_prob >= th).astype(np.int64)
        tn, fp, fn, tp = confusion_matrix(y_true, pred, labels=[0, 1]).ravel()
        sens = tp / (tp + fn) if (tp + fn) > 0 else 0.0
        spec = tn / (tn + fp) if (tn + fp) > 0 else 0.0
        j_stat = sens + spec - 1.0
        f1 = f1_score(y_true, pred, zero_division=0)
        bal = balanced_accuracy_score(y_true, pred)
        if (
            (j_stat > best_j + 1e-12)
            or (abs(j_stat - best_j) <= 1e-12 and f1 > best_f1 + 1e-12)
            or (abs(j_stat - best_j) <= 1e-12 and abs(f1 - best_f1) <= 1e-12 and bal > best_bal)
        ):
            best_j, best_f1, best_bal, best_th = float(j_stat), float(f1), float(bal), float(th)
    return best_th, best_j


def fit_model(cfg, X_train, y_train, X_val, y_val, input_dim, save_dir):
    model = Temp3W_Res_STE_BN_BNN_Configurable(
        feat_dim=input_dim,
        h_dim=cfg["h_dim"],
        use_res_bn=cfg["use_res_bn"],
    ).to(DEVICE)

    train_loader = make_loader(X_train, y_train, BATCH_SIZE, shuffle=True)
    class_weights = torch.tensor([1.0, float(cfg["pos_weight"])], dtype=torch.float32, device=DEVICE)
    criterion = nn.CrossEntropyLoss(weight=class_weights)
    optimizer = optim.AdamW(model.parameters(), lr=LEARNING_RATE, weight_decay=WEIGHT_DECAY)

    best_score, best_epoch, best_state, patience_counter = None, 0, None, 0
    for epoch in range(1, EPOCHS + 1):
        train_one_epoch(model, train_loader, optimizer, criterion)
        val_prob = predict_probs(model, X_val)
        try:
            val_auc = float(roc_auc_score(y_val, val_prob))
        except ValueError:
            val_auc = 0.0
            print(f"[警告] {cfg['name']} epoch={epoch} 验证集 AUC 无效")

        if best_score is None or val_auc > best_score:
            best_score = val_auc
            best_epoch = epoch
            best_state = copy.deepcopy(model.state_dict())
            patience_counter = 0
        else:
            patience_counter += 1

        if patience_counter >= PATIENCE:
            break

    model.load_state_dict(best_state)
    val_prob_best = predict_probs(model, X_val)
    best_th, best_j = select_threshold_youden(y_val, val_prob_best)
    torch.save(model.state_dict(), save_dir / f"{cfg['name']}_best.pth")
    return model, best_epoch, best_th, best_j


def calculate_metrics(y_true, y_prob, threshold):
    y_pred = (y_prob >= threshold).astype(np.int64)
    tn, fp, fn, tp = confusion_matrix(y_true, y_pred, labels=[0, 1]).ravel()
    spec = tn / (tn + fp) if (tn + fp) > 0 else 0.0
    sens = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    return {
        "threshold": float(threshold),
        "auc": float(roc_auc_score(y_true, y_prob)),
        "pr_auc": float(average_precision_score(y_true, y_prob)),
        "balanced_accuracy": float(balanced_accuracy_score(y_true, y_pred)),
        "sensitivity": float(sens),
        "specificity": float(spec),
        "youden_j": float(sens + spec - 1.0),
        "accuracy": float(accuracy_score(y_true, y_pred)),
        "f1": float(f1_score(y_true, y_pred, zero_division=0)),
        "tn": int(tn), "fp": int(fp), "fn": int(fn), "tp": int(tp),
    }


def main():
    X, y, groups, col_names = load_config_data(CHANNEL_CONFIG)
    X_norm = normalize_within_subject(X, groups)
    X_seq_norm = build_temporal_context_3w(X_norm, groups)
    feat_idx = select_feature_columns(col_names, FEATURES_7D)
    X_sel = X_seq_norm[:, :, feat_idx]

    all_rows = []
    for seed in SEED_LIST:
        train_idx, val_idx, test_idx = split_by_subject(X_norm, y, groups, seed=seed)
        X_tr, y_tr = downsample_training_set(X_sel[train_idx], y[train_idx], seed=seed)
        X_val, y_val = X_sel[val_idx], y[val_idx]
        X_te, y_te = X_sel[test_idx], y[test_idx]

        for cfg in EXP_CONFIGS:
            set_seed(seed)
            exp_tag = f"seed{seed}_{cfg['name']}"
            save_dir = OUTPUT_ROOT / exp_tag
            save_dir.mkdir(parents=True, exist_ok=True)

            model, best_ep, best_th, val_j = fit_model(
                cfg, X_tr, y_tr, X_val, y_val, X_tr.shape[2], save_dir
            )
            test_prob = predict_probs(model, X_te)
            m = calculate_metrics(y_te, test_prob, best_th)

            row = {
                "seed": seed,
                "exp_name": cfg["name"],
                "h_dim": cfg["h_dim"],
                "use_res_bn": cfg["use_res_bn"],
                "pos_weight": cfg["pos_weight"],
                "best_epoch": int(best_ep),
                "best_val_threshold": float(best_th),
                **m,
            }
            all_rows.append(row)
            with open(save_dir / "metrics.json", "w", encoding="utf-8") as f:
                json.dump(row, f, indent=4, ensure_ascii=False)

            print(
                f"[{exp_tag}@ep{best_ep}] th={best_th:.2f} | BalAcc={m['balanced_accuracy']:.4f} | "
                f"AUC={m['auc']:.4f} | Sens={m['sensitivity']:.4f} | Spec={m['specificity']:.4f}"
            )

    df_all = pd.DataFrame(all_rows)
    df_all.to_csv(OUTPUT_ROOT / "balacc_7d_all_results.csv", index=False, encoding="utf-8-sig")

    order_map = {c["name"]: i for i, c in enumerate(EXP_CONFIGS)}
    sum_rows = []
    for name, grp in df_all.groupby("exp_name", sort=False):
        sum_rows.append({
            "order": order_map[name],
            "exp_name": name,
            "h_dim": int(grp["h_dim"].iloc[0]),
            "use_res_bn": bool(grp["use_res_bn"].iloc[0]),
            "pos_weight": float(grp["pos_weight"].iloc[0]),
            "bal_acc_mean": round(float(grp["balanced_accuracy"].mean()), 4),
            "bal_acc_str": f"{grp['balanced_accuracy'].mean():.4f} ± {grp['balanced_accuracy'].std(ddof=1):.4f}",
            "auc_str": f"{grp['auc'].mean():.4f} ± {grp['auc'].std(ddof=1):.4f}",
            "sens_str": f"{grp['sensitivity'].mean():.4f} ± {grp['sensitivity'].std(ddof=1):.4f}",
            "spec_str": f"{grp['specificity'].mean():.4f} ± {grp['specificity'].std(ddof=1):.4f}",
        })
    df_sum = pd.DataFrame(sum_rows).sort_values("order").drop(columns=["order"])
    df_sum.to_csv(OUTPUT_ROOT / "balacc_7d_summary.csv", index=False, encoding="utf-8-sig")

    print("\n" + "=" * 80)
    print("7 维二值网络消融与组合汇总表 (mean ± std)：")
    print(df_sum.to_string(index=False))


if __name__ == "__main__":
    main()