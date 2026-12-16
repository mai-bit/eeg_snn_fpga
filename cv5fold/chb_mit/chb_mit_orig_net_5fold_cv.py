# -*- coding: utf-8 -*-
"""
CHB-MIT 单通道 (F3-C3) 主线多模型评估脚本（5 折被试级防泄露版，STE clip=2.0）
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
# 1. 路径与主线配置
# ============================================================
DATA_ROOT = Path(r"D:\FPGA\dataset\CHB-MIT数据集\chbmit_feat27")
OUTPUT_ROOT = Path(r"D:\FPGA\dataset\CHB-MIT数据集\evaluation_results_single_v6.2_5fold_leakfree_A7vsB27")
OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)

CHANNEL_CONFIGS = [
    "single_F3-C3",
]

SUBSETS = {
    "A": [
        "dwt_rel_energy",
        "var",
        "rms",
        "zcr",
        "hj_mob",
        "beta_rel",
        "hj_comp",
    ],
    "B": [
        "mean", "var", "zcr", "peak2peak", "max_amp", "min_amp",
        "ssc", "wamp", "waveform_length", "rms", "hj_mob", "hj_comp",
        "peak_freq", "median_freq", "spectral_centroid", "spectral_spread",
        "global_rel_energy", "delta_rel", "theta_rel", "alpha_rel", "beta_rel", "gamma_rel",
        "dwt_subband_energy", "dwt_rel_energy", "dwt_var", "dwt_mean", "dwt_max",
    ],
}

MODEL_NAMES = [
    "FC",
    "STE_BNN",
    "FullBinaryBNN",
    "STE_BN_BNN",
]

NEG_MULTIPLIER = 3
MIN_THRESHOLD = 0.30
MAX_THRESHOLD = 0.90
THRESHOLDS = np.linspace(MIN_THRESHOLD, MAX_THRESHOLD, 61)

# ============================================================
# 2. 训练超参数
# ============================================================
N_SPLITS = 5
VAL_RATIO_IN_TRAIN_VAL = 0.25
MAX_SPLIT_TRIES = 300
FIXED_SEED = 42
EPOCHS = 100
BATCH_SIZE = 256
LEARNING_RATE = 1e-3
WEIGHT_DECAY = 1e-5
PATIENCE = 15

H_DIM = 64
OUT_DIM = 2
STE_CLIP = 2.0

SELECT_METRIC = "val_auc"
DEVICE = torch.device("cuda" if torch.cuda.is_available() else "cpu")


# ============================================================
# 3. 随机种子与特征列选择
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


# ============================================================
# 4. 数据读取、标准化、被试划分与下采样
# ============================================================
def load_config_data(config_name):
    folder = DATA_ROOT / config_name
    if not folder.exists():
        raise FileNotFoundError(f"找不到数据目录：{folder}")

    X = np.load(folder / "X_feat.npy")
    y = np.load(folder / "y.npy")
    groups = np.load(folder / "groups.npy")
    col_names = np.load(folder / "col_names.npy", allow_pickle=True)

    if len(X) != len(y) or len(y) != len(groups):
        raise ValueError(f"{config_name}: X、y、groups 数量不一致")
    if X.shape[1] != len(col_names):
        raise ValueError(f"{config_name}: 特征维度和列名数量不一致")
    if not np.all(np.isfinite(X)):
        raise ValueError(f"{config_name}: X 中存在 NaN 或 Inf")

    print("\n读取数据：", config_name)
    print("X:", X.shape, "| y:", y.shape, "| 被试数:", len(np.unique(groups)))
    print("类别分布 [0:非发作, 1:发作]:", np.bincount(y.astype(int), minlength=2))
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
    if len(class0) == 0 or len(class1) == 0:
        raise ValueError("训练集中缺少某一个类别。")

    rng = np.random.default_rng(seed)
    n_neg_keep = min(len(class0), int(len(class1) * neg_multiplier))
    selected0 = rng.choice(class0, size=n_neg_keep, replace=False)
    selected = np.concatenate([selected0, class1])
    rng.shuffle(selected)
    return X_tr[selected], y_tr[selected]


# ============================================================
# 5. 二值化工具与网络定义（STE clip=2.0）
# ============================================================
def binary_weight(weight: torch.Tensor) -> torch.Tensor:
    return torch.where(weight >= 0, torch.ones_like(weight), -torch.ones_like(weight))


class BinaryActivationSTE(torch.autograd.Function):
    @staticmethod
    def forward(ctx, x, clip_val=STE_CLIP):
        ctx.save_for_backward(x)
        ctx.clip_val = float(clip_val)
        return torch.where(x >= 0, torch.ones_like(x), -torch.ones_like(x))

    @staticmethod
    def backward(ctx, grad_output):
        x, = ctx.saved_tensors
        mask = (torch.abs(x) <= ctx.clip_val).float()
        return grad_output * mask, None


def binary_act(x, clip_val=STE_CLIP):
    return BinaryActivationSTE.apply(x, clip_val)


class BaselineFC(nn.Module):
    def __init__(self, feat_dim):
        super().__init__()
        self.net = nn.Sequential(
            nn.Linear(feat_dim, H_DIM),
            nn.ReLU(),
            nn.Linear(H_DIM, H_DIM),
            nn.ReLU(),
            nn.Linear(H_DIM, OUT_DIM),
        )

    def forward(self, x):
        return self.net(x)


class STEBinaryLinear(nn.Linear):
    def forward(self, x):
        w_bin = binary_weight(self.weight)
        w_ste = self.weight + (w_bin - self.weight).detach()
        return F.linear(x, w_ste, self.bias)


class STE_BNN(nn.Module):
    def __init__(self, feat_dim):
        super().__init__()
        self.net = nn.Sequential(
            STEBinaryLinear(feat_dim, H_DIM, bias=False), nn.ReLU(),
            STEBinaryLinear(H_DIM, H_DIM, bias=False), nn.ReLU(),
            STEBinaryLinear(H_DIM, OUT_DIM, bias=True),
        )

    def forward(self, x):
        return self.net(x)


class FullBinaryLinear(nn.Linear):
    def forward(self, x):
        w_bin = binary_weight(self.weight)
        w_ste = self.weight + (w_bin - self.weight).detach()
        return F.linear(x, w_ste, self.bias)


class FullBinaryBNN(nn.Module):
    def __init__(self, feat_dim):
        super().__init__()
        self.bl1 = FullBinaryLinear(feat_dim, H_DIM, bias=False)
        self.bl2 = FullBinaryLinear(H_DIM, H_DIM, bias=False)
        self.bl3 = FullBinaryLinear(H_DIM, OUT_DIM, bias=True)

    def forward(self, x):
        x = self.bl1(x)
        x = binary_act(x, STE_CLIP)
        x = self.bl2(x)
        x = binary_act(x, STE_CLIP)
        return self.bl3(x)


class STEBNBinaryLinear(nn.Linear):
    def forward(self, x):
        w_bin = binary_weight(self.weight)
        w_ste = self.weight + (w_bin - self.weight).detach()
        return F.linear(x, w_ste, self.bias)


class STE_BN_BNN(nn.Module):
    def __init__(self, feat_dim):
        super().__init__()
        self.bl1 = STEBNBinaryLinear(feat_dim, H_DIM, bias=False)
        self.bn1 = nn.BatchNorm1d(H_DIM)
        self.bl2 = STEBNBinaryLinear(H_DIM, H_DIM, bias=False)
        self.bn2 = nn.BatchNorm1d(H_DIM)
        self.bl3 = STEBNBinaryLinear(H_DIM, OUT_DIM, bias=True)

    def forward(self, x):
        x = self.bl1(x)
        x = self.bn1(x)
        x = binary_act(x, STE_CLIP)
        x = self.bl2(x)
        x = self.bn2(x)
        x = binary_act(x, STE_CLIP)
        return self.bl3(x)


def build_model(model_name, input_dim):
    mapping = {
        "FC": BaselineFC,
        "STE_BNN": STE_BNN,
        "FullBinaryBNN": FullBinaryBNN,
        "STE_BN_BNN": STE_BN_BNN,
    }
    if model_name not in mapping:
        raise ValueError(f"未知模型：{model_name}")
    return mapping[model_name](input_dim)


# ============================================================
# 6. 训练、Youden 阈值搜索与评估
# ============================================================
def make_loader(X, y, batch_size, shuffle):
    n_total = len(X)
    if n_total < 2:
        raise ValueError("样本少于 2，无法训练/评估 BatchNorm 模型。")

    bs = min(batch_size, n_total)
    if shuffle and n_total < batch_size and n_total % 2 == 1:
        bs = max(2, n_total - 1)

    drop_last = bool(shuffle and n_total > bs)
    dataset = TensorDataset(
        torch.tensor(X, dtype=torch.float32),
        torch.tensor(y, dtype=torch.long),
    )
    return DataLoader(dataset, batch_size=bs, shuffle=shuffle, drop_last=drop_last)


def train_one_epoch(model, loader, optimizer, criterion):
    model.train()
    total_loss = 0.0
    total_correct = 0
    total_count = 0

    for xb, yb in loader:
        xb, yb = xb.to(DEVICE), yb.to(DEVICE)
        optimizer.zero_grad()
        logits = model(xb)
        loss = criterion(logits, yb)
        loss.backward()
        optimizer.step()

        total_loss += loss.item() * len(yb)
        pred = torch.argmax(logits, dim=1)
        total_correct += (pred == yb).sum().item()
        total_count += len(yb)

    return total_loss / max(total_count, 1), total_correct / max(total_count, 1)


def predict_probs(model, X):
    model.eval()
    X_tensor = torch.tensor(X, dtype=torch.float32)
    loader = DataLoader(TensorDataset(X_tensor), batch_size=2048, shuffle=False)
    all_probs = []

    with torch.no_grad():
        for (xb,) in loader:
            xb = xb.to(DEVICE)
            probs = torch.softmax(model(xb), dim=1)
            all_probs.append(probs[:, 1].cpu().numpy())

    return np.concatenate(all_probs)


def is_better_val(curr_score, best_score, metric_name):
    if best_score is None:
        return True
    if metric_name == "val_loss":
        return curr_score < best_score
    return curr_score > best_score


def select_threshold_youden(y_true, y_prob, min_th=MIN_THRESHOLD, thresholds=THRESHOLDS):
    candidates = [float(th) for th in thresholds if float(th) >= min_th]
    if not candidates:
        candidates = [float(min_th)]

    best_th = candidates[0]
    best_j = -1e9
    best_f1 = -1.0
    best_bal = -1.0

    for th in candidates:
        pred = (y_prob >= th).astype(np.int64)
        cm = confusion_matrix(y_true, pred, labels=[0, 1])
        tn, fp, fn, tp = cm.ravel()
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
            best_j = float(j_stat)
            best_f1 = float(f1)
            best_bal = float(bal)
            best_th = float(th)

    return best_th, best_j


def fit_model(model_name, X_train, y_train, X_val, y_val, input_dim, save_dir):
    model = build_model(model_name, input_dim).to(DEVICE)
    train_loader = make_loader(X_train, y_train, BATCH_SIZE, shuffle=True)
    criterion = nn.CrossEntropyLoss()
    optimizer = optim.AdamW(model.parameters(), lr=LEARNING_RATE, weight_decay=WEIGHT_DECAY)

    best_score = None
    best_epoch = 0
    best_state = None
    patience_counter = 0
    history = []

    for epoch in range(1, EPOCHS + 1):
        train_loss, train_acc = train_one_epoch(model, train_loader, optimizer, criterion)

        val_prob = predict_probs(model, X_val)
        val_pred_05 = (val_prob >= 0.5).astype(np.int64)
        with torch.no_grad():
            val_logits = model(torch.tensor(X_val, dtype=torch.float32).to(DEVICE))
            val_loss = criterion(val_logits, torch.tensor(y_val, dtype=torch.long).to(DEVICE)).item()

        val_acc = accuracy_score(y_val, val_pred_05)
        val_bal_acc = balanced_accuracy_score(y_val, val_pred_05)
        val_f1 = f1_score(y_val, val_pred_05, zero_division=0)
        try:
            val_auc = roc_auc_score(y_val, val_prob)
        except ValueError:
            val_auc = 0.0

        metric_map = {
            "val_loss": val_loss,
            "val_f1": val_f1,
            "val_bal_acc": val_bal_acc,
            "val_auc": val_auc,
        }
        curr_score = metric_map.get(SELECT_METRIC, val_auc)

        history.append({
            "epoch": epoch,
            "train_loss": train_loss,
            "train_accuracy": train_acc,
            "val_loss": val_loss,
            "val_accuracy_th05": val_acc,
            "val_balanced_accuracy_th05": val_bal_acc,
            "val_f1_th05": val_f1,
            "val_auc": val_auc,
        })

        if is_better_val(curr_score, best_score, SELECT_METRIC):
            best_score = curr_score
            best_epoch = epoch
            best_state = copy.deepcopy(model.state_dict())
            patience_counter = 0
        else:
            patience_counter += 1

        if patience_counter >= PATIENCE:
            break

    if best_state is None:
        raise RuntimeError("模型训练失败，没有获得有效权重。")

    model.load_state_dict(best_state)
    val_prob_best = predict_probs(model, X_val)
    best_th, best_j = select_threshold_youden(y_val, val_prob_best, min_th=MIN_THRESHOLD)

    torch.save(model.state_dict(), save_dir / f"{model_name}_best.pth")
    pd.DataFrame(history).to_csv(save_dir / f"{model_name}_history.csv", index=False)
    return model, best_epoch, best_th, best_j


def calculate_metrics_with_threshold(y_true, y_prob, threshold):
    y_pred = (y_prob >= threshold).astype(np.int64)
    cm = confusion_matrix(y_true, y_pred, labels=[0, 1])
    tn, fp, fn, tp = cm.ravel()
    specificity = tn / (tn + fp) if (tn + fp) > 0 else 0.0
    sensitivity = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    try:
        auc = float(roc_auc_score(y_true, y_prob))
    except ValueError:
        auc = np.nan
    try:
        pr_auc = float(average_precision_score(y_true, y_prob))
    except ValueError:
        pr_auc = np.nan

    return {
        "threshold": float(threshold),
        "accuracy": float(accuracy_score(y_true, y_pred)),
        "balanced_accuracy": float(balanced_accuracy_score(y_true, y_pred)),
        "precision": float(precision_score(y_true, y_pred, zero_division=0)),
        "sensitivity": float(sensitivity),
        "specificity": float(specificity),
        "youden_j": float(sensitivity + specificity - 1.0),
        "f1": float(f1_score(y_true, y_pred, zero_division=0)),
        "auc": auc,
        "pr_auc": pr_auc,
        "tn": int(tn),
        "fp": int(fp),
        "fn": int(fn),
        "tp": int(tp),
    }


def run_one_experiment(
    fold_idx,
    config_name,
    subset_name,
    model_name,
    X_norm,
    y,
    feature_indices,
    split_indices,
):
    _, tr_idx, val_idx, te_idx = split_indices
    exp_name = f"fold{fold_idx}_m{NEG_MULTIPLIER}_downsample_{subset_name}_{model_name}"
    save_dir = OUTPUT_ROOT / exp_name
    save_dir.mkdir(parents=True, exist_ok=True)

    X_selected = X_norm[:, feature_indices]
    X_train, y_train = downsample_training_set(
        X_selected[tr_idx], y[tr_idx], neg_multiplier=NEG_MULTIPLIER, seed=FIXED_SEED + fold_idx
    )
    X_val, y_val = X_selected[val_idx], y[val_idx]
    X_test, y_test = X_selected[te_idx], y[te_idx]

    model, best_epoch, best_th, val_j = fit_model(
        model_name,
        X_train,
        y_train,
        X_val,
        y_val,
        X_train.shape[1],
        save_dir,
    )

    test_prob = predict_probs(model, X_test)
    m_youden = calculate_metrics_with_threshold(y_test, test_prob, best_th)
    m_th05 = calculate_metrics_with_threshold(y_test, test_prob, 0.50)

    row = {
        "fold": fold_idx,
        "neg_multiplier": NEG_MULTIPLIER,
        "train_mode": "downsample",
        "select_metric": SELECT_METRIC,
        "ste_clip": STE_CLIP,
        "channel_config": config_name,
        "subset": subset_name,
        "model": model_name,
        "input_dim": int(X_train.shape[1]),
        "train_samples": int(len(y_train)),
        "best_epoch": int(best_epoch),
        "best_val_threshold": float(best_th),
        "val_youden_j": float(val_j),
        "auc": m_youden["auc"],
        "pr_auc": m_youden["pr_auc"],
        "balanced_accuracy": m_youden["balanced_accuracy"],
        "sensitivity": m_youden["sensitivity"],
        "specificity": m_youden["specificity"],
        "youden_j": m_youden["youden_j"],
        "accuracy": m_youden["accuracy"],
        "precision": m_youden["precision"],
        "f1": m_youden["f1"],
        "bal_acc_th05": m_th05["balanced_accuracy"],
        "sens_th05": m_th05["sensitivity"],
        "spec_th05": m_th05["specificity"],
        "acc_th05": m_th05["accuracy"],
        "f1_th05": m_th05["f1"],
        "tn": m_youden["tn"],
        "fp": m_youden["fp"],
        "fn": m_youden["fn"],
        "tp": m_youden["tp"],
    }

    with open(save_dir / "metrics.json", "w", encoding="utf-8") as f:
        json.dump(row, f, indent=4, ensure_ascii=False)

    print(
        f"[{exp_name}@ep{best_epoch}] th={best_th:.2f} | AUC={row['auc']:.4f} | "
        f"BalAcc={row['balanced_accuracy']:.4f} | Sens={row['sensitivity']:.4f} | "
        f"Spec={row['specificity']:.4f} | F1={row['f1']:.4f}"
    )
    return row


def build_5fold_summary(results_df):
    metric_cols = [
        "auc",
        "pr_auc",
        "balanced_accuracy",
        "sensitivity",
        "specificity",
        "youden_j",
        "accuracy",
        "precision",
        "f1",
        "best_val_threshold",
        "bal_acc_th05",
        "sens_th05",
        "spec_th05",
        "acc_th05",
        "f1_th05",
    ]
    rows = []
    for (subset, model), grp in results_df.groupby(["subset", "model"], sort=True):
        item = {
            "neg_multiplier": NEG_MULTIPLIER,
            "train_mode": "downsample",
            "select_metric": SELECT_METRIC,
            "ste_clip": STE_CLIP,
            "subset": subset,
            "model": model,
            "input_dim": int(grp["input_dim"].iloc[0]),
            "n_folds": int(len(grp)),
        }
        for col in metric_cols:
            mean_val = grp[col].mean()
            std_val = grp[col].std(ddof=1) if len(grp) > 1 else 0.0
            item[f"{col}_mean"] = round(float(mean_val), 4)
            item[f"{col}_std"] = round(float(std_val), 4)
            item[f"{col}_str"] = f"{mean_val:.4f} ± {std_val:.4f}"
        rows.append(item)
    return pd.DataFrame(rows)


def main():
    print("=" * 80)
    print(f"CHB-MIT 单通道 5 折被试级防泄露主线实验 (clip={STE_CLIP}, m={NEG_MULTIPLIER})")
    print("=" * 80)

    all_rows = []
    for config_name in CHANNEL_CONFIGS:
        X, y, groups, col_names = load_config_data(config_name)
        X_norm = normalize_within_subject(X, groups)
        splits = get_subject_5fold_splits(X_norm, y, groups, seed=FIXED_SEED)

        for split_item in splits:
            fold_idx = split_item[0]
            for subset_name, subset_features in SUBSETS.items():
                feature_indices = select_feature_columns(col_names, subset_features)
                for m_idx, model_name in enumerate(MODEL_NAMES):
                    set_seed(FIXED_SEED + fold_idx * 100 + m_idx)
                    row = run_one_experiment(
                        fold_idx=fold_idx,
                        config_name=config_name,
                        subset_name=subset_name,
                        model_name=model_name,
                        X_norm=X_norm,
                        y=y,
                        feature_indices=feature_indices,
                        split_indices=split_item,
                    )
                    all_rows.append(row)

    results_df = pd.DataFrame(all_rows)
    all_path = OUTPUT_ROOT / "5fold_leakfree_all_results.csv"
    summary_path = OUTPUT_ROOT / "5fold_leakfree_summary_mean_std.csv"

    if not results_df.empty:
        results_df = results_df.sort_values(by=["subset", "model", "fold"])
        results_df.to_csv(all_path, index=False, encoding="utf-8-sig")

        summary_df = build_5fold_summary(results_df)
        summary_df.to_csv(summary_path, index=False, encoding="utf-8-sig")

        view_cols = [
            "subset",
            "model",
            "input_dim",
            "auc_str",
            "balanced_accuracy_str",
            "sensitivity_str",
            "specificity_str",
            "f1_str",
            "best_val_threshold_str",
        ]
        print("\n" + "=" * 80)
        print("5 折被试级防泄露汇总表 (mean ± std)：", summary_path)
        print(summary_df[view_cols].to_string(index=False))


if __name__ == "__main__":
    main()
