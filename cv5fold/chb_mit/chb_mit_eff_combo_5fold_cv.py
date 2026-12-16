# -*- coding: utf-8 -*-
"""
CHB-MIT 单通道 (F3-C3) 7维 STE_BN_BNN 有效改进组合（H128 + Clip2.0 + W1.20）
5 折被试级交叉验证（严格避免跨被试泄露）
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

from sklearn.model_selection import GroupShuffleSplit, StratifiedGroupKFold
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
# 1. 路径与实验配置
# ============================================================
DATA_ROOT = Path(r"D:\FPGA\dataset\CHB-MIT数据集\chbmit_feat27")
OUTPUT_ROOT = Path(r"D:\FPGA\dataset\CHB-MIT数据集\evaluation_results_merged_eff_H128_C20_W120_5fold")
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

EXP_CONFIGS = [
    {"name": "Base_H64_Clip10_W100",    "h_dim": 64,  "ste_clip": 1.0, "pos_weight": 1.00},
    {"name": "EffComb_H128_Clip20_W120",  "h_dim": 128, "ste_clip": 2.0, "pos_weight": 1.20},
]

NEG_MULTIPLIER = 3
MIN_THRESHOLD = 0.30
MAX_THRESHOLD = 0.90
THRESHOLDS = np.linspace(MIN_THRESHOLD, MAX_THRESHOLD, 61)

N_SPLITS = 5
VAL_RATIO_IN_TRAIN_VAL = 0.25  # train_val 中划出 25% 被试作 val（相当于全量约 80% 占 60% train + 20% val，测试折占 20%）
MAX_SPLIT_TRIES = 300
FIXED_SEED = 42
EPOCHS = 100
BATCH_SIZE = 256
LEARNING_RATE = 1e-3
WEIGHT_DECAY = 1e-5
PATIENCE = 15

OUT_DIM = 2
DEVICE = torch.device("cuda" if torch.cuda.is_available() else "cpu")


# ============================================================
# 2. 随机种子与数据预处理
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


def load_config_data(config_name):
    folder = DATA_ROOT / config_name
    if not folder.exists():
        raise FileNotFoundError(f"找不到数据目录：{folder}")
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


def split_val_by_subject(tv_indices, y, groups, seed=42):
    tv_indices = np.asarray(tv_indices)
    y_tv = y[tv_indices]
    g_tv = groups[tv_indices]
    if len(np.unique(g_tv)) < 2:
        raise ValueError("train_val 被试数不足 2，无法切分验证集。")

    for attempt in range(MAX_SPLIT_TRIES):
        splitter = GroupShuffleSplit(
            n_splits=1,
            test_size=VAL_RATIO_IN_TRAIN_VAL,
            random_state=seed + attempt + 10000,
        )
        tr_rel, val_rel = next(splitter.split(tv_indices, y_tv, g_tv))
        tr_idx = tv_indices[tr_rel]
        val_idx = tv_indices[val_rel]
        if len(np.unique(y[tr_idx])) == 2 and len(np.unique(y[val_idx])) == 2:
            assert set(groups[tr_idx]).isdisjoint(set(groups[val_idx]))
            return tr_idx, val_idx

    raise RuntimeError("尝试多次仍无法获得类别完整的被试级 train/val 划分。")


def get_subject_5fold_splits(X, y, groups, seed=FIXED_SEED):
    """
    严格按被试做 5 折划分：每折 test 集为独立被试组，train/val 也在各自被试组内划分。
    """
    n_groups = len(np.unique(groups))
    splits = []
    if n_groups >= N_SPLITS:
        sgkf = StratifiedGroupKFold(n_splits=N_SPLITS, shuffle=True, random_state=seed)
        valid = True
        for fold_idx, (tv_idx, te_idx) in enumerate(sgkf.split(X, y, groups), start=1):
            if len(np.unique(y[te_idx])) < 2:
                valid = False
                break
            try:
                tr_idx, val_idx = split_val_by_subject(tv_idx, y, groups, seed=seed + fold_idx)
            except RuntimeError:
                valid = False
                break
            assert set(groups[tr_idx]).isdisjoint(set(groups[val_idx]))
            assert set(groups[tr_idx]).isdisjoint(set(groups[te_idx]))
            assert set(groups[val_idx]).isdisjoint(set(groups[te_idx]))
            splits.append((fold_idx, tr_idx, val_idx, te_idx))
        if valid and len(splits) == N_SPLITS:
            return splits

    # 回退方案：当被试数少于 5 或某折缺少正负样本时，仍严格按被试组划分 test/val/tr
    for fold_idx in range(1, N_SPLITS + 1):
        for attempt in range(MAX_SPLIT_TRIES):
            s_test = GroupShuffleSplit(n_splits=1, test_size=1.0 / N_SPLITS, random_state=seed + fold_idx * 31 + attempt)
            tv_idx, te_idx = next(s_test.split(X, y, groups))
            if len(np.unique(y[te_idx])) == 2:
                try:
                    tr_idx, val_idx = split_val_by_subject(tv_idx, y, groups, seed=seed + fold_idx * 97 + attempt)
                except RuntimeError:
                    continue
                assert set(groups[tr_idx]).isdisjoint(set(groups[val_idx]))
                assert set(groups[tr_idx]).isdisjoint(set(groups[te_idx]))
                assert set(groups[val_idx]).isdisjoint(set(groups[te_idx]))
                splits.append((fold_idx, tr_idx, val_idx, te_idx))
                break
        else:
            raise RuntimeError(f"第 {fold_idx} 折无法生成无泄露且类别完整的被试划分。")
    return splits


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
# 3. 二值算子与 STE_BN_BNN
# ============================================================
def binary_weight(weight: torch.Tensor) -> torch.Tensor:
    return torch.where(weight >= 0, torch.ones_like(weight), -torch.ones_like(weight))


class BinaryActivationSTE(torch.autograd.Function):
    @staticmethod
    def forward(ctx, x, clip_val=1.0):
        ctx.save_for_backward(x)
        ctx.clip_val = float(clip_val)
        return torch.where(x >= 0, torch.ones_like(x), -torch.ones_like(x))

    @staticmethod
    def backward(ctx, grad_output):
        x, = ctx.saved_tensors
        mask = (torch.abs(x) <= ctx.clip_val).float()
        return grad_output * mask, None


def binary_act(x, clip_val=1.0):
    return BinaryActivationSTE.apply(x, clip_val)


class STEBNBinaryLinear(nn.Linear):
    def forward(self, x):
        w_bin = binary_weight(self.weight)
        w_ste = self.weight + (w_bin - self.weight).detach()
        return F.linear(x, w_ste, self.bias)


class Merged_STE_BN_BNN(nn.Module):
    def __init__(self, feat_dim, h_dim=128, ste_clip=2.0):
        super().__init__()
        self.ste_clip = float(ste_clip)
        self.bl1 = STEBNBinaryLinear(feat_dim, h_dim, bias=False)
        self.bn1 = nn.BatchNorm1d(h_dim)
        self.bl2 = STEBNBinaryLinear(h_dim, h_dim, bias=False)
        self.bn2 = nn.BatchNorm1d(h_dim)
        self.bl3 = STEBNBinaryLinear(h_dim, OUT_DIM, bias=True)

    def forward(self, x):
        x = self.bl1(x)
        x = self.bn1(x)
        x = binary_act(x, self.ste_clip)
        x = self.bl2(x)
        x = self.bn2(x)
        x = binary_act(x, self.ste_clip)
        return self.bl3(x)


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
    model = Merged_STE_BN_BNN(
        feat_dim=input_dim,
        h_dim=cfg["h_dim"],
        ste_clip=cfg["ste_clip"],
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
    feat_idx = select_feature_columns(col_names, FEATURES_7D)
    X_sel = X_norm[:, feat_idx]

    splits = get_subject_5fold_splits(X_sel, y, groups, seed=FIXED_SEED)
    all_rows = []

    for fold_idx, tr_idx, val_idx, te_idx in splits:
        X_tr, y_tr = downsample_training_set(
            X_sel[tr_idx], y[tr_idx], neg_multiplier=NEG_MULTIPLIER, seed=FIXED_SEED + fold_idx
        )
        X_val, y_val = X_sel[val_idx], y[val_idx]
        X_te, y_te = X_sel[te_idx], y[te_idx]

        for cfg_idx, cfg in enumerate(EXP_CONFIGS):
            set_seed(FIXED_SEED + fold_idx * 100 + cfg_idx)
            exp_tag = f"fold{fold_idx}_{cfg['name']}"
            save_dir = OUTPUT_ROOT / exp_tag
            save_dir.mkdir(parents=True, exist_ok=True)

            model, best_ep, best_th, _ = fit_model(
                cfg, X_tr, y_tr, X_val, y_val, X_tr.shape[1], save_dir
            )
            test_prob = predict_probs(model, X_te)
            m = calculate_metrics(y_te, test_prob, best_th)

            row = {
                "fold": fold_idx,
                "exp_name": cfg["name"],
                "h_dim": cfg["h_dim"],
                "ste_clip": cfg["ste_clip"],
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
    df_all.to_csv(OUTPUT_ROOT / "merged_eff_5fold_leakfree_all.csv", index=False, encoding="utf-8-sig")

    order_map = {c["name"]: i for i, c in enumerate(EXP_CONFIGS)}
    sum_rows = []
    for name, grp in df_all.groupby("exp_name", sort=False):
        sum_rows.append({
            "order": order_map[name],
            "exp_name": name,
            "h_dim": int(grp["h_dim"].iloc[0]),
            "ste_clip": float(grp["ste_clip"].iloc[0]),
            "pos_weight": float(grp["pos_weight"].iloc[0]),
            "bal_acc_mean": round(float(grp["balanced_accuracy"].mean()), 4),
            "bal_acc_str": f"{grp['balanced_accuracy'].mean():.4f} ± {grp['balanced_accuracy'].std(ddof=1):.4f}",
            "auc_str": f"{grp['auc'].mean():.4f} ± {grp['auc'].std(ddof=1):.4f}",
            "sens_str": f"{grp['sensitivity'].mean():.4f} ± {grp['sensitivity'].std(ddof=1):.4f}",
            "spec_str": f"{grp['specificity'].mean():.4f} ± {grp['specificity'].std(ddof=1):.4f}",
        })
    df_sum = pd.DataFrame(sum_rows).sort_values("order").drop(columns=["order"])
    df_sum.to_csv(OUTPUT_ROOT / "merged_eff_5fold_leakfree_summary.csv", index=False, encoding="utf-8-sig")

    print("\n" + "=" * 80)
    print("7维 STE_BN_BNN (H128 + Clip2.0 + W1.20) 5 折被试级汇总 (mean ± std)：")
    print(df_sum.to_string(index=False))


if __name__ == "__main__":
    main()
