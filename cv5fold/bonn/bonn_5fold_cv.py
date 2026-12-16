import copy
import os
import torch
import torch.nn as nn
import torch.nn.functional as F
from torch.utils.data import Dataset, DataLoader
import numpy as np
from sklearn.model_selection import StratifiedKFold, train_test_split
from sklearn.preprocessing import MinMaxScaler
from sklearn.metrics import accuracy_score, f1_score, confusion_matrix, classification_report
import pandas as pd
import warnings
warnings.filterwarnings("ignore")

# ===================== 超参数（与SFS实验完全对齐） =====================
# 目标7维特征
FEAT_TARGET7 = [
    "dwt_rel_energy",
    "var",
    "rms",
    "zcr",
    "hj_mob",
    "beta_rel",
    "hj_comp",
]
# 全部27维特征列表，和之前实验保持一致
all_27_feat = [
    # 时域12
    "mean", "var", "zcr", "peak2peak", "max_amp", "min_amp",
    "ssc", "wamp", "waveform_length", "rms", "hj_mob", "hj_comp",
    # 频域10
    "peak_freq", "median_freq", "spectral_centroid", "spectral_spread",
    "global_rel_energy",
    "delta_rel", "theta_rel", "alpha_rel", "beta_rel", "gamma_rel",
    # 小波5
    "dwt_subband_energy", "dwt_rel_energy", "dwt_var", "dwt_mean", "dwt_max"
]

H_DIM = 64
OUT_DIM = 3
BATCH_SIZE = 32
EPOCHS = 80
LR = 1e-3
N_SPLITS = 5
VAL_RATIO_IN_TRAIN = 0.2
FIXED_SEED = 42  # 固定基础种子以保证折划分与初始化可复现

device = torch.device("cuda" if torch.cuda.is_available() else "cpu")


def set_seed(seed):
    torch.manual_seed(seed)
    np.random.seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)
        torch.backends.cudnn.deterministic = True
        torch.backends.cudnn.benchmark = False


def get_safe_batch_size(n_samples, max_batch_size=BATCH_SIZE):
    if n_samples < 2:
        raise ValueError("训练样本不足，无法正常训练BatchNorm模型")
    for bs in range(min(max_batch_size, n_samples), 1, -1):
        if n_samples % bs != 1:
            return bs
    return n_samples


# ===================== 二值化工具（和SFS工程完全一致） =====================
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


# ===================== 硬件开销统计（与SFS工程完全一致） =====================
def count_total_params(model):
    return sum(p.numel() for p in model.parameters() if p.requires_grad)


def count_bnn_bops(model):
    bops = 0
    for m in model.modules():
        if isinstance(m, nn.Linear):
            bops += m.in_features * m.out_features
    return bops


# ===================== 数据集类：沿用SFS工程 OuterEvalDataset =====================
class OuterEvalDataset(Dataset):
    def __init__(self, X_tr, X_val, X_te, y_tr, y_val, y_te, feat_idx, split="train"):
        self.scaler = MinMaxScaler((0, 1))
        self.scaler.fit(X_tr[:, feat_idx])
        if split == "train":
            X, y = X_tr[:, feat_idx], y_tr
        elif split == "val":
            X, y = X_val[:, feat_idx], y_val
        else:
            X, y = X_te[:, feat_idx], y_te
        self.X_scaled = self.scaler.transform(X)
        self.y = y

    def __len__(self):
        return len(self.X_scaled)

    def __getitem__(self, idx):
        return (torch.tensor(self.X_scaled[idx], dtype=torch.float32),
                torch.tensor(self.y[idx], dtype=torch.long))


# ===================== 1. Baseline FC 浮点基线 =====================
class BaselineFC(nn.Module):
    def __init__(self, feat_dim):
        super().__init__()
        self.net = nn.Sequential(
            nn.Linear(feat_dim, H_DIM),
            nn.ReLU(),
            nn.Linear(H_DIM, H_DIM),
            nn.ReLU(),
            nn.Linear(H_DIM, OUT_DIM)
        )

    def forward(self, x):
        return self.net(x)


# ===================== 2. STE-BNN 仅权重二值，ReLU激活【与SFS版本完全一致】 =====================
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
            STEBinaryLinear(H_DIM, OUT_DIM, bias=True)
        )

    def forward(self, x):
        return self.net(x)


# ===================== 3. FullBinaryBNN 权重+激活全二值，无BN【与SFS版本完全一致】 =====================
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
        x = binary_act(x)
        x = self.bl2(x)
        x = binary_act(x)
        return self.bl3(x)


# ===================== 4. STE-BN-BNN 权重二值+BN+二值激活【与SFS版本完全一致】 =====================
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
        x = binary_act(x)
        x = self.bl2(x)
        x = self.bn2(x)
        x = binary_act(x)
        return self.bl3(x)


# ===================== 训练评估函数，与SFS工程保持一致 =====================
def train_one_epoch(model, loader, opt):
    model.train()
    total_loss = 0.0
    for x, y in loader:
        x, y = x.to(device), y.to(device)
        opt.zero_grad()
        loss = F.cross_entropy(model(x), y)
        loss.backward()
        opt.step()
        total_loss += loss.item()
    return total_loss / len(loader)


def evaluate_on_fold(model_cls, feat_idx, X_tr, X_val, X_te,
                     y_tr, y_val, y_te, run_seed):
    set_seed(run_seed)
    ds_tr = OuterEvalDataset(X_tr, X_val, X_te, y_tr, y_val, y_te, feat_idx, "train")
    ds_v = OuterEvalDataset(X_tr, X_val, X_te, y_tr, y_val, y_te, feat_idx, "val")
    ds_te = OuterEvalDataset(X_tr, X_val, X_te, y_tr, y_val, y_te, feat_idx, "test")

    safe_bs = get_safe_batch_size(len(ds_tr))
    ld_tr = DataLoader(ds_tr, batch_size=safe_bs, shuffle=True, drop_last=False)
    ld_v = DataLoader(ds_v, batch_size=BATCH_SIZE, shuffle=False, drop_last=False)
    ld_te = DataLoader(ds_te, batch_size=BATCH_SIZE, shuffle=False, drop_last=False)

    model = model_cls(len(feat_idx)).to(device)
    opt = torch.optim.Adam(model.parameters(), lr=LR)

    best_val_acc, best_state = 0.0, None
    for _ in range(EPOCHS):
        train_one_epoch(model, ld_tr, opt)
        model.eval()
        preds_v, lab_v = [], []
        with torch.no_grad():
            for x, yb in ld_v:
                x, yb = x.to(device), yb.to(device)
                preds_v.extend(model(x).argmax(dim=1).cpu().numpy())
                lab_v.extend(yb.cpu().numpy())
        acc_v = accuracy_score(lab_v, preds_v)
        if acc_v > best_val_acc:
            best_val_acc = acc_v
            best_state = copy.deepcopy(model.state_dict())

    if best_state is None:
        raise RuntimeError("没有获得有效的最佳模型参数，请检查验证过程。")

    model.load_state_dict(best_state)
    model.eval()
    preds_t, lab_t = [], []
    with torch.no_grad():
        for x, yb in ld_te:
            x, yb = x.to(device), yb.to(device)
            preds_t.extend(model(x).argmax(dim=1).cpu().numpy())
            lab_t.extend(yb.cpu().numpy())

    test_acc = accuracy_score(lab_t, preds_t)
    test_f1 = f1_score(lab_t, preds_t, average="macro")
    cm = confusion_matrix(lab_t, preds_t)
    report = classification_report(lab_t, preds_t, output_dict=True, zero_division=0)
    return best_val_acc, test_acc, test_f1, cm, report


# ===================== 主入口（5折分层交叉验证） =====================
if __name__ == "__main__":
    csv_path = r"C:\Users\mai\PycharmProjects\PythonProject\科研\EEG_Project\随机森林特征\bonn_full27_features.csv"
    df = pd.read_csv(csv_path, encoding="utf-8-sig")
    X_all = df[all_27_feat].to_numpy(dtype=np.float32)
    y_all = df["y3"].to_numpy(dtype=np.int64)

    assert X_all.shape[1] == len(all_27_feat), "特征列数量不匹配！"
    assert np.isfinite(X_all).all(), "存在NaN/Inf！"
    assert set(np.unique(y_all)).issubset({0, 1, 2}), "标签异常！"
    print(f"原始全集 X shape={X_all.shape}, 类别分布={np.bincount(y_all)}")

    feat_target7 = FEAT_TARGET7
    target7_idx = [all_27_feat.index(f) for f in feat_target7]
    full27_idx = list(range(len(all_27_feat)))

    exp_groups = [
        ("target7", target7_idx, feat_target7),
        ("full27", full27_idx, all_27_feat)
    ]

    model_def_list = [BaselineFC, STE_BNN, FullBinaryBNN, STE_BN_BNN]
    model_name_list = ["FC-Baseline", "STE-BNN", "FullBinaryBNN", "STE-BN-BNN"]

    skf = StratifiedKFold(n_splits=N_SPLITS, shuffle=True, random_state=FIXED_SEED)
    out_dir = "eval_5fold_target7_vs_full27"
    os.makedirs(out_dir, exist_ok=True)
    res_rows = []

    for exp_tag, feat_idx, feat_list in exp_groups:
        print(f"\n===== 当前实验组：{exp_tag}，特征数 = {len(feat_idx)}（5折交叉验证） =====")
        for fold_id, (train_val_idx, test_idx) in enumerate(skf.split(X_all, y_all)):
            X_tv, y_tv = X_all[train_val_idx], y_all[train_val_idx]
            X_te, y_te = X_all[test_idx], y_all[test_idx]

            X_tr, X_val, y_tr, y_val = train_test_split(
                X_tv, y_tv,
                test_size=VAL_RATIO_IN_TRAIN,
                random_state=FIXED_SEED + fold_id,
                stratify=y_tv
            )
            print(f"\n========== Fold {fold_id + 1}/{N_SPLITS} ==========")
            print(f"Train:{X_tr.shape}, Val:{X_val.shape}, Test(Fold):{X_te.shape}")

            for m_idx, (m_cls, m_name) in enumerate(zip(model_def_list, model_name_list)):
                run_seed = FIXED_SEED + fold_id * 100 + m_idx
                val_acc, test_acc, test_f1, cm, report = evaluate_on_fold(
                    m_cls, feat_idx,
                    X_tr, X_val, X_te,
                    y_tr, y_val, y_te, run_seed
                )
                m_tmp = m_cls(len(feat_idx)).to(device)
                params = count_total_params(m_tmp)
                bops = count_bnn_bops(m_tmp)

                res_rows.append({
                    "fold": fold_id + 1,
                    "feat_set_tag": exp_tag,
                    "model": m_name,
                    "val_acc": round(val_acc, 4),
                    "test_acc": round(test_acc, 4),
                    "test_macro_f1": round(test_f1, 4),
                    "class0_recall": report["0"]["recall"],
                    "class1_recall": report["1"]["recall"],
                    "class2_recall": report["2"]["recall"],
                    "params": params,
                    "bops": bops,
                    "feat_set": str(feat_list)
                })
                print(f"{m_name:14s} | Val:{val_acc:.4f} Test:{test_acc:.4f} F1:{test_f1:.4f}")

    df_res = pd.DataFrame(res_rows)
    out_csv = os.path.join(out_dir, "5fold_target7_vs_full27_result.csv")
    df_res.to_csv(out_csv, index=False, encoding="utf-8-sig")

    print("\n========== 汇总 5 折测试集指标 mean ± std ==========")
    for exp_tag, _, _ in exp_groups:
        print(f"\n---------- {exp_tag} ----------")
        for m in model_name_list:
            sub_acc = df_res[(df_res["model"] == m) & (df_res["feat_set_tag"] == exp_tag)]["test_acc"]
            sub_f1 = df_res[(df_res["model"] == m) & (df_res["feat_set_tag"] == exp_tag)]["test_macro_f1"]
            print(
                f"{m:14s} | Acc: {sub_acc.mean():.4f} ± {sub_acc.std(ddof=1):.4f} "
                f"| Macro-F1: {sub_f1.mean():.4f} ± {sub_f1.std(ddof=1):.4f}"
            )

    print(f"\n✅ 全部结果保存在：{out_csv}")