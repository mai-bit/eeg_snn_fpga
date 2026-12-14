# -*- coding: utf-8 -*-
"""
CHB-MIT 单通道 (F3-C3) 消融实验脚本（FPGA 友好版）
覆盖完整消融对照矩阵：
- Baseline (无 Step1, 无 Step2): FC, STE_BN_BNN
- Step1 Only (仅跨两层同维二值残差, 单窗): Res_STE_BN_BNN
- Step2 Only (仅 3 窗局部时序 Conv1d k=3, 无残差): Temp3W_STE_BN_BNN
- Step1 + Step2 (3 窗局部时序 + 跨两层同维二值残差): Temp3W_Res_STE_BN_BNN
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
# 1. 路径与实验配置（可按需注释切换单步运行）
# ============================================================
DATA_ROOT = Path(r"D:\FPGA\dataset\CHB-MIT数据集\chbmit_feat27")
OUTPUT_ROOT = Path(r"D:\FPGA\dataset\CHB-MIT数据集\eval_ablation_step1_step2_fpga")
OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)

CHANNEL_CONFIGS = ["single_F3-C3"]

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

# 提示：如果想每次只跑一个消融项，把其余模型注释掉即可，控制变量完全一致
MODEL_NAMES = [
    "FC",                      # 浮点基线 (单窗)
    "STE_BN_BNN",              # 二值基线 (无 Step1, 无 Step2)
    "Res_STE_BN_BNN",          # 仅 Step1: 跨两层同维二值残差 (单窗)
    "Temp3W_STE_BN_BNN",       # 仅 Step2: 3窗局部时序卷积 (无残差)
    "Temp3W_Res_STE_BN_BNN",   # Step1 + Step2: 3窗局部时序 + 跨两层同维二值残差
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

H_DIM = 64
OUT_DIM = 2
SELECT_METRIC = "val_auc"
DEVICE = torch.device("cuda" if torch.cuda.is_available() else "cpu")


# ============================================================
# 2. 随机种子、特征选择与 3 窗时序滑窗构造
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
    """
    在被试内部构造 [t-1, t, t+1] 3 窗局部时序特征（绝不跨被试拼接）。
    输出形状: [N, 3, D]，对应 Conv1d(in_channels=D, out_channels=D, kernel_size=3)。
    FPGA 上等价于每个特征通道维护长度为 3 的移位寄存器。
    """
    N, D = X_sub.shape
    X_seq = np.empty((N, 3, D), dtype=np.float32)

    for g in np.unique(groups_sub):
        idx = np.where(groups_sub == g)[0]
        seg = X_sub[idx]
        L = len(seg)
        if L == 1:
            seq_g = np.repeat(seg[:, None, :], 3, axis=1)
        else:
            prev_s = np.vstack([seg[:1], seg[:-1]])
            curr_s = seg
            next_s = np.vstack([seg[1:], seg[-1:]])
            seq_g = np.stack([prev_s, curr_s, next_s], axis=1)
        X_seq[idx] = seq_g

    return X_seq


# ============================================================
# 3. 数据读取、被试内标准化、跨被试划分与训练集下采样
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


def split_by_subject(X, y, groups, seed=42):
    unique_groups = np.unique(groups)
    if len(unique_groups) < 3:
        raise ValueError("被试数量不足 3，无法进行 train/val/test 被试级划分。")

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
            assert set(groups[train_idx]).isdisjoint(set(groups[val_idx]))
            assert set(groups[train_idx]).isdisjoint(set(groups[test_idx]))
            assert set(groups[val_idx]).isdisjoint(set(groups[test_idx]))
            return train_idx, val_idx, test_idx

    raise RuntimeError("尝试多次仍无法获得三个集合类别完整的被试级划分。")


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
# 4. 二值化算子与 5 个消融模型定义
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


# ------------------------------------------------------------
# (A) 基线：FC（单窗，无残差）
# ------------------------------------------------------------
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
        if x.ndim == 3:
            x = x[:, 1, :]  # 仅取当前中心窗 t
        return self.net(x)


# ------------------------------------------------------------
# (B) 基线：STE_BN_BNN（单窗，无残差）
# ------------------------------------------------------------
class STE_BN_BNN(nn.Module):
    def __init__(self, feat_dim):
        super().__init__()
        self.bl1 = STEBinaryLinear(feat_dim, H_DIM, bias=False)
        self.bn1 = nn.BatchNorm1d(H_DIM)
        self.bl2 = STEBinaryLinear(H_DIM, H_DIM, bias=False)
        self.bn2 = nn.BatchNorm1d(H_DIM)
        self.bl3 = STEBinaryLinear(H_DIM, OUT_DIM, bias=True)

    def forward(self, x):
        if x.ndim == 3:
            x = x[:, 1, :]  # 仅取当前中心窗 t
        x = binary_act(self.bn1(self.bl1(x)))
        x = binary_act(self.bn2(self.bl2(x)))
        return self.bl3(x)


# ------------------------------------------------------------
# (C) 仅 Step 1：Res_STE_BN_BNN（单窗 + 跨两层同维二值残差）
# ------------------------------------------------------------
class Res_STE_BN_BNN(nn.Module):
    """
    仅 Step 1（无时序滑窗）：
    - 跨两层同维二值残差连接：h0 和 h2 均先经过 binary_act 再相加，匹配 FPGA 纯二值特征图加法。
    """
    def __init__(self, feat_dim):
        super().__init__()
        self.in_bl = STEBinaryLinear(feat_dim, H_DIM, bias=False)
        self.in_bn = nn.BatchNorm1d(H_DIM)

        self.res_bl1 = STEBinaryLinear(H_DIM, H_DIM, bias=False)
        self.res_bn1 = nn.BatchNorm1d(H_DIM)
        self.res_bl2 = STEBinaryLinear(H_DIM, H_DIM, bias=False)
        self.res_bn2 = nn.BatchNorm1d(H_DIM)

        self.out_bl = STEBinaryLinear(H_DIM, OUT_DIM, bias=True)

    def forward(self, x):
        if x.ndim == 3:
            x = x[:, 1, :]  # 仅取当前中心窗 t
        h0 = binary_act(self.in_bn(self.in_bl(x)))
        h1 = binary_act(self.res_bn1(self.res_bl1(h0)))
        h2 = binary_act(self.res_bn2(self.res_bl2(h1)))
        h_out = binary_act(h0 + h2)
        return self.out_bl(h_out)


# ------------------------------------------------------------
# (D) 仅 Step 2：Temp3W_STE_BN_BNN（3 窗局部时序卷积 + 无残差二值网络）
# ------------------------------------------------------------
class Temp3W_STE_BN_BNN(nn.Module):
    """
    仅 Step 2（无 Step 1 残差）：
    - 输入 [B, 3, D]，经 Conv1d(kernel_size=3) 融合 [t-1, t, t+1] 局部时序特征（FPGA 上对应 3 级移位寄存器）
    - 后续保持与基线 STE_BN_BNN 完全一致的两层无残差二值前馈结构
    """
    def __init__(self, feat_dim):
        super().__init__()
        self.temp_conv = nn.Conv1d(
            in_channels=feat_dim,
            out_channels=feat_dim,
            kernel_size=3,
            padding=0,
            bias=False,
        )
        self.temp_bn = nn.BatchNorm1d(feat_dim)

        self.bl1 = STEBinaryLinear(feat_dim, H_DIM, bias=False)
        self.bn1 = nn.BatchNorm1d(H_DIM)
        self.bl2 = STEBinaryLinear(H_DIM, H_DIM, bias=False)
        self.bn2 = nn.BatchNorm1d(H_DIM)
        self.bl3 = STEBinaryLinear(H_DIM, OUT_DIM, bias=True)

    def forward(self, x):
        # x: [B, 3, D] -> [B, D, 3] -> Conv1d(k=3) -> [B, D, 1] -> [B, D]
        x_feat = self.temp_bn(self.temp_conv(x.permute(0, 2, 1))).squeeze(-1)
        x_h = binary_act(self.bn1(self.bl1(x_feat)))
        x_h = binary_act(self.bn2(self.bl2(x_h)))
        return self.bl3(x_h)


# ------------------------------------------------------------
# (E) Step 1 + Step 2：Temp3W_Res_STE_BN_BNN（3 窗局部时序 + 跨两层同维二值残差）
# ------------------------------------------------------------
class Temp3W_Res_STE_BN_BNN(nn.Module):
    """
    Step 1 + Step 2 组合：
    - 前端 3 窗局部时序 Conv1d(kernel_size=3) 提取上下文特征
    - 后端跨两层同维二值残差块（h0 与 h2 均为二值输出后相加）
    """
    def __init__(self, feat_dim):
        super().__init__()
        self.temp_conv = nn.Conv1d(
            in_channels=feat_dim,
            out_channels=feat_dim,
            kernel_size=3,
            padding=0,
            bias=False,
        )
        self.temp_bn = nn.BatchNorm1d(feat_dim)

        self.in_bl = STEBinaryLinear(feat_dim, H_DIM, bias=False)
        self.in_bn = nn.BatchNorm1d(H_DIM)

        self.res_bl1 = STEBinaryLinear(H_DIM, H_DIM, bias=False)
        self.res_bn1 = nn.BatchNorm1d(H_DIM)
        self.res_bl2 = STEBinaryLinear(H_DIM, H_DIM, bias=False)
        self.res_bn2 = nn.BatchNorm1d(H_DIM)

        self.out_bl = STEBinaryLinear(H_DIM, OUT_DIM, bias=True)

    def forward(self, x):
        x_feat = self.temp_bn(self.temp_conv(x.permute(0, 2, 1))).squeeze(-1)
        h0 = binary_act(self.in_bn(self.in_bl(x_feat)))
        h1 = binary_act(self.res_bn1(self.res_bl1(h0)))
        h2 = binary_act(self.res_bn2(self.res_bl2(h1)))
        h_out = binary_act(h0 + h2)
        return self.out_bl(h_out)


def build_model(model_name, input_dim):
    mapping = {
        "FC": BaselineFC,
        "STE_BN_BNN": STE_BN_BNN,
        "Res_STE_BN_BNN": Res_STE_BN_BNN,
        "Temp3W_STE_BN_BNN": Temp3W_STE_BN_BNN,
        "Temp3W_Res_STE_BN_BNN": Temp3W_Res_STE_BN_BNN,
    }
    if model_name not in mapping:
        raise ValueError(f"未知模型：{model_name}")
    return mapping[model_name](input_dim)


# ============================================================
# 5. 训练、早停与评估工具
# ============================================================
def make_loader(X, y, batch_size, shuffle):
    n_total = len(X)
    if n_total < 2:
        raise ValueError("样本少于 2，无法训练/评估 BatchNorm 模型。")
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
    if not candidates:
        candidates = [float(min_th)]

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


def fit_model(model_name, X_train, y_train, X_val, y_val, input_dim, save_dir):
    model = build_model(model_name, input_dim).to(DEVICE)
    train_loader = make_loader(X_train, y_train, BATCH_SIZE, shuffle=True)
    criterion = nn.CrossEntropyLoss()
    optimizer = optim.AdamW(model.parameters(), lr=LEARNING_RATE, weight_decay=WEIGHT_DECAY)

    best_score, best_epoch, best_state, patience_counter = None, 0, None, 0
    invalid_auc_epochs = 0
    history = []

    for epoch in range(1, EPOCHS + 1):
        train_loss, train_acc = train_one_epoch(model, train_loader, optimizer, criterion)
        val_prob = predict_probs(model, X_val)
        val_pred_05 = (val_prob >= 0.5).astype(np.int64)

        with torch.no_grad():
            val_logits = model(torch.tensor(X_val, dtype=torch.float32).to(DEVICE))
            val_loss = criterion(val_logits, torch.tensor(y_val, dtype=torch.long).to(DEVICE)).item()

        val_auc_valid = True
        try:
            val_auc = float(roc_auc_score(y_val, val_prob))
        except ValueError:
            val_auc = 0.0
            val_auc_valid = False
            invalid_auc_epochs += 1
            print(f"[警告] {model_name} epoch={epoch} 验证集 roc_auc_score 计算失败，已置 0.0")

        history.append({
            "epoch": epoch,
            "train_loss": train_loss,
            "train_accuracy": train_acc,
            "val_loss": val_loss,
            "val_balanced_accuracy_th05": float(balanced_accuracy_score(y_val, val_pred_05)),
            "val_auc": val_auc,
            "val_auc_valid": val_auc_valid,
        })

        if best_score is None or val_auc > best_score:
            best_score = val_auc
            best_epoch = epoch
            best_state = copy.deepcopy(model.state_dict())
            patience_counter = 0
        else:
            patience_counter += 1

        if patience_counter >= PATIENCE:
            break

    if best_state is None:
        raise RuntimeError("模型训练失败，未获得有效权重。")

    if invalid_auc_epochs > 0:
        print(f"[提示] {model_name} 共有 {invalid_auc_epochs} 个 epoch 验证集 AUC 无效，请检查该 seed 验证集分布。")

    model.load_state_dict(best_state)
    val_prob_best = predict_probs(model, X_val)
    best_th, best_j = select_threshold_youden(y_val, val_prob_best, min_th=MIN_THRESHOLD)

    torch.save(model.state_dict(), save_dir / f"{model_name}_best.pth")
    pd.DataFrame(history).to_csv(save_dir / f"{model_name}_history.csv", index=False)
    return model, best_epoch, best_th, best_j, invalid_auc_epochs


def calculate_metrics_with_threshold(y_true, y_prob, threshold):
    y_pred = (y_prob >= threshold).astype(np.int64)
    tn, fp, fn, tp = confusion_matrix(y_true, y_pred, labels=[0, 1]).ravel()
    spec = tn / (tn + fp) if (tn + fp) > 0 else 0.0
    sens = tp / (tp + fn) if (tp + fn) > 0 else 0.0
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
        "auc": auc,
        "pr_auc": pr_auc,
        "balanced_accuracy": float(balanced_accuracy_score(y_true, y_pred)),
        "sensitivity": float(sens),
        "specificity": float(spec),
        "youden_j": float(sens + spec - 1.0),
        "accuracy": float(accuracy_score(y_true, y_pred)),
        "precision": float(precision_score(y_true, y_pred, zero_division=0)),
        "f1": float(f1_score(y_true, y_pred, zero_division=0)),
        "tn": int(tn),
        "fp": int(fp),
        "fn": int(fn),
        "tp": int(tp),
    }


# ============================================================
# 6. 主流程与多 Seed 汇总
# ============================================================
def build_multiseed_summary(results_df):
    metric_cols = [
        "auc",
        "pr_auc",
        "balanced_accuracy",
        "sensitivity",
        "specificity",
        "youden_j",
        "accuracy",
        "f1",
        "best_val_threshold",
        "bal_acc_th05",
        "sens_th05",
        "spec_th05",
    ]
    rows = []
    for (subset, model), grp in results_df.groupby(["subset", "model"], sort=True):
        item = {
            "subset": subset,
            "model": model,
            "input_dim": int(grp["input_dim"].iloc[0]),
            "n_seeds": int(len(grp)),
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
    print("CHB-MIT 单通道消融实验 (Baseline vs Step1残差 vs Step2时序 vs Step1+Step2)")
    print("=" * 80)
    print(f"Device: {DEVICE} | Seeds: {SEED_LIST} | Models: {MODEL_NAMES}")

    all_rows = []
    for config_name in CHANNEL_CONFIGS:
        X, y, groups, col_names = load_config_data(config_name)
        X_norm = normalize_within_subject(X, groups)
        X_seq_norm = build_temporal_context_3w(X_norm, groups)

        for seed in SEED_LIST:
            train_idx, val_idx, test_idx = split_by_subject(X_norm, y, groups, seed=seed)

            for subset_name, subset_features in SUBSETS.items():
                feat_idx = select_feature_columns(col_names, subset_features)
                X_sel = X_seq_norm[:, :, feat_idx]  # [N, 3, D]

                X_tr, y_tr = downsample_training_set(
                    X_sel[train_idx], y[train_idx], neg_multiplier=NEG_MULTIPLIER, seed=seed
                )
                X_val, y_val = X_sel[val_idx], y[val_idx]
                X_te, y_te = X_sel[test_idx], y[test_idx]

                for model_name in MODEL_NAMES:
                    set_seed(seed)
                    exp_name = f"seed{seed}_{subset_name}_{model_name}"
                    save_dir = OUTPUT_ROOT / exp_name
                    save_dir.mkdir(parents=True, exist_ok=True)

                    model, best_ep, best_th, val_j, invalid_ep = fit_model(
                        model_name, X_tr, y_tr, X_val, y_val, X_tr.shape[2], save_dir
                    )
                    test_prob = predict_probs(model, X_te)
                    m_youden = calculate_metrics_with_threshold(y_te, test_prob, best_th)
                    m_th05 = calculate_metrics_with_threshold(y_te, test_prob, 0.50)

                    row = {
                        "seed": seed,
                        "channel_config": config_name,
                        "subset": subset_name,
                        "model": model_name,
                        "input_dim": int(X_tr.shape[2]),
                        "best_epoch": int(best_ep),
                        "invalid_val_auc_epochs": int(invalid_ep),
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
                        "tn": m_youden["tn"],
                        "fp": m_youden["fp"],
                        "fn": m_youden["fn"],
                        "tp": m_youden["tp"],
                    }
                    all_rows.append(row)

                    with open(save_dir / "metrics.json", "w", encoding="utf-8") as f:
                        json.dump(row, f, indent=4, ensure_ascii=False)

                    print(
                        f"[{exp_name}@ep{best_ep}] th={best_th:.2f} | AUC={row['auc']:.4f} | "
                        f"BalAcc={row['balanced_accuracy']:.4f} | Sens={row['sensitivity']:.4f} | "
                        f"Spec={row['specificity']:.4f}"
                    )

    df_all = pd.DataFrame(all_rows).sort_values(["subset", "model", "seed"])
    all_path = OUTPUT_ROOT / "ablation_all_results.csv"
    sum_path = OUTPUT_ROOT / "ablation_summary_mean_std.csv"

    df_all.to_csv(all_path, index=False, encoding="utf-8-sig")
    df_sum = build_multiseed_summary(df_all)
    df_sum.to_csv(sum_path, index=False, encoding="utf-8-sig")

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
    print("完整消融实验汇总表 (mean ± std)：", sum_path)
    print(df_sum[view_cols].to_string(index=False))


if __name__ == "__main__":
    main()