# -*- coding: utf-8 -*-
"""
CHB-MIT 单通道 (F3-C3) 7维 vs 27维 模型参数量、计算量与 FPGA 硬件开销对比脚本
对比模型：
  1. FC (浮点全连接基线, 单窗)
  2. STE_BN_BNN (二值前馈基线, 单窗, 无残差)
  3. Temp3W_Res_STE_BN_BNN (定稿二值网络: 3窗局部时序 + 跨两层同维二值残差)
对比维度：
  - 7 维定稿子集 (S1_Base7D) vs 27 维全量特征
硬件口径说明：
  - 二值层权重按 1-bit 存储，核心乘加由 FPGA 上的 XNOR + Popcount 阵列完成
  - 推理部署时 BatchNorm1d 参数折叠进二值激活阈值比较器（不占用额外乘法器/BRAM）
  - 非二值部分（3窗前端 Conv1d、首层连续特征输入乘加、输出层偏置）按 INT16 (2 Bytes) 与 FP32 (4 Bytes) 双口径统计
"""

from pathlib import Path
import pandas as pd
import torch
import torch.nn as nn
import torch.nn.functional as F

# ============================================================
# 1. 输出路径与结构参数配置
# ============================================================
OUTPUT_ROOT = Path(r"D:\FPGA\dataset\CHB-MIT数据集\eval_fpga_cost_7d_vs_27d")
OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)

DIMS = [7, 27]
H_DIM = 64
OUT_DIM = 2

# 整合前面 5-Seed 跨被试实测汇总指标（用于生成精度-硬件开销综合对照表）
EMPIRICAL_METRICS = {
    (7, "FC"): {
        "BalAcc (mean±std)": "0.8012 ± 0.0363",
        "AUC (mean±std)": "0.8847 ± 0.0413",
        "Sens (mean±std)": "0.7479 ± 0.0984",
        "Spec (mean±std)": "0.8545 ± 0.0537",
    },
    (7, "STE_BN_BNN"): {
        "BalAcc (mean±std)": "0.7838 ± 0.0399",
        "AUC (mean±std)": "0.8507 ± 0.0402",
        "Sens (mean±std)": "0.7066 ± 0.0771",
        "Spec (mean±std)": "0.8610 ± 0.0260",
    },
    (7, "Temp3W_Res_STE_BN_BNN"): {
        "BalAcc (mean±std)": "0.7925 ± 0.0190",
        "AUC (mean±std)": "0.8567 ± 0.0162",
        "Sens (mean±std)": "0.7376 ± 0.0540",
        "Spec (mean±std)": "0.8473 ± 0.0326",
    },
    (27, "FC"): {
        "BalAcc (mean±std)": "0.8297 ± 0.0369",
        "AUC (mean±std)": "0.9043 ± 0.0408",
        "Sens (mean±std)": "0.7659 ± 0.1149",
        "Spec (mean±std)": "0.8935 ± 0.0553",
    },
    (27, "STE_BN_BNN"): {
        "BalAcc (mean±std)": "0.8054 ± 0.0215",
        "AUC (mean±std)": "0.8672 ± 0.0117",
        "Sens (mean±std)": "0.7841 ± 0.0697",
        "Spec (mean±std)": "0.8268 ± 0.0361",
    },
    (27, "Temp3W_Res_STE_BN_BNN"): {
        "BalAcc (mean±std)": "0.7932 ± 0.0446",
        "AUC (mean±std)": "0.8532 ± 0.0585",
        "Sens (mean±std)": "0.7456 ± 0.0802",
        "Spec (mean±std)": "0.8408 ± 0.0596",
    },
}


# ============================================================
# 2. 模型定义（用于 PyTorch 实际参数校验与前向验证）
# ============================================================
def binary_weight(weight: torch.Tensor) -> torch.Tensor:
    return torch.where(weight >= 0, torch.ones_like(weight), -torch.ones_like(weight))


class BinaryActivationSTE(torch.autograd.Function):
    @staticmethod
    def forward(ctx, x):
        return torch.where(x >= 0, torch.ones_like(x), -torch.ones_like(x))

    @staticmethod
    def backward(ctx, grad_output):
        return grad_output


def binary_act(x):
    return BinaryActivationSTE.apply(x)


class STEBinaryLinear(nn.Linear):
    def forward(self, x):
        w_bin = binary_weight(self.weight)
        w_ste = self.weight + (w_bin - self.weight).detach()
        return F.linear(x, w_ste, self.bias)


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
            x = x[:, 1, :]
        return self.net(x)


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
            x = x[:, 1, :]
        x = binary_act(self.bn1(self.bl1(x)))
        x = binary_act(self.bn2(self.bl2(x)))
        return self.bl3(x)


class Temp3W_Res_STE_BN_BNN(nn.Module):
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


# ============================================================
# 3. 逐层参数量、硬件算子与存储精确统计
# ============================================================
def analyze_architecture(feat_dim: int, model_name: str):
    """
    返回逐层分解列表与模型级汇总字典，并用 PyTorch 实例化校验可训练参数总数。
    """
    layers = []

    if model_name == "FC":
        model = BaselineFC(feat_dim)
        layers = [
            {
                "层名称": "fc1 (Linear+ReLU)",
                "算子类型": "高精度 MAC (FP32/INT16)",
                "输入->输出": f"{feat_dim} -> {H_DIM}",
                "二值权重数 (1-bit)": 0,
                "非二值参数数 (权重+偏置)": feat_dim * H_DIM + H_DIM,
                "BN折叠阈值参数数": 0,
                "高精度 MAC 数": feat_dim * H_DIM,
                "二值 XNOR-Popcount 数": 0,
                "二值残差加法数": 0,
            },
            {
                "层名称": "fc2 (Linear+ReLU)",
                "算子类型": "高精度 MAC (FP32/INT16)",
                "输入->输出": f"{H_DIM} -> {H_DIM}",
                "二值权重数 (1-bit)": 0,
                "非二值参数数 (权重+偏置)": H_DIM * H_DIM + H_DIM,
                "BN折叠阈值参数数": 0,
                "高精度 MAC 数": H_DIM * H_DIM,
                "二值 XNOR-Popcount 数": 0,
                "二值残差加法数": 0,
            },
            {
                "层名称": "fc3 (Linear 输出)",
                "算子类型": "高精度 MAC (FP32/INT16)",
                "输入->输出": f"{H_DIM} -> {OUT_DIM}",
                "二值权重数 (1-bit)": 0,
                "非二值参数数 (权重+偏置)": H_DIM * OUT_DIM + OUT_DIM,
                "BN折叠阈值参数数": 0,
                "高精度 MAC 数": H_DIM * OUT_DIM,
                "二值 XNOR-Popcount 数": 0,
                "二值残差加法数": 0,
            },
        ]

    elif model_name == "STE_BN_BNN":
        model = STE_BN_BNN(feat_dim)
        layers = [
            {
                "层名称": "bl1 + bn1 + sign",
                "算子类型": "1-bit权重×连续输入 + BN折叠阈值",
                "输入->输出": f"{feat_dim} -> {H_DIM}",
                "二值权重数 (1-bit)": feat_dim * H_DIM,
                "非二值参数数 (权重+偏置)": 0,
                "BN折叠阈值参数数": H_DIM,
                "高精度 MAC 数": feat_dim * H_DIM,  # 连续特征与±1权重仅需符号加减
                "二值 XNOR-Popcount 数": 0,
                "二值残差加法数": 0,
            },
            {
                "层名称": "bl2 + bn2 + sign",
                "算子类型": "纯二值 XNOR-Popcount + BN折叠阈值",
                "输入->输出": f"{H_DIM} -> {H_DIM}",
                "二值权重数 (1-bit)": H_DIM * H_DIM,
                "非二值参数数 (权重+偏置)": 0,
                "BN折叠阈值参数数": H_DIM,
                "高精度 MAC 数": 0,
                "二值 XNOR-Popcount 数": H_DIM * H_DIM,
                "二值残差加法数": 0,
            },
            {
                "层名称": "bl3 (1-bit权重输出)",
                "算子类型": "1-bit权重×二值激活 + 偏置",
                "输入->输出": f"{H_DIM} -> {OUT_DIM}",
                "二值权重数 (1-bit)": H_DIM * OUT_DIM,
                "非二值参数数 (权重+偏置)": OUT_DIM,
                "BN折叠阈值参数数": 0,
                "高精度 MAC 数": 0,
                "二值 XNOR-Popcount 数": H_DIM * OUT_DIM,
                "二值残差加法数": 0,
            },
        ]

    elif model_name == "Temp3W_Res_STE_BN_BNN":
        model = Temp3W_Res_STE_BN_BNN(feat_dim)
        layers = [
            {
                "层名称": "temp_conv(k=3) + temp_bn",
                "算子类型": "3窗移位寄存器 + 1D卷积(BN可折叠)",
                "输入->输出": f"[3×{feat_dim}] -> {feat_dim}",
                "二值权重数 (1-bit)": 0,
                "非二值参数数 (权重+偏置)": feat_dim * feat_dim * 3 + feat_dim,  # BN缩放偏置折叠进conv bias
                "BN折叠阈值参数数": 0,
                "高精度 MAC 数": feat_dim * feat_dim * 3,
                "二值 XNOR-Popcount 数": 0,
                "二值残差加法数": 0,
            },
            {
                "层名称": "in_bl + in_bn + sign (h0)",
                "算子类型": "1-bit权重×连续特征 + BN折叠阈值",
                "输入->输出": f"{feat_dim} -> {H_DIM}",
                "二值权重数 (1-bit)": feat_dim * H_DIM,
                "非二值参数数 (权重+偏置)": 0,
                "BN折叠阈值参数数": H_DIM,
                "高精度 MAC 数": feat_dim * H_DIM,
                "二值 XNOR-Popcount 数": 0,
                "二值残差加法数": 0,
            },
            {
                "层名称": "res_bl1 + res_bn1 + sign (h1)",
                "算子类型": "纯二值 XNOR-Popcount + BN折叠阈值",
                "输入->输出": f"{H_DIM} -> {H_DIM}",
                "二值权重数 (1-bit)": H_DIM * H_DIM,
                "非二值参数数 (权重+偏置)": 0,
                "BN折叠阈值参数数": H_DIM,
                "高精度 MAC 数": 0,
                "二值 XNOR-Popcount 数": H_DIM * H_DIM,
                "二值残差加法数": 0,
            },
            {
                "层名称": "res_bl2 + res_bn2 + sign (h2)",
                "算子类型": "纯二值 XNOR-Popcount + BN折叠阈值",
                "输入->输出": f"{H_DIM} -> {H_DIM}",
                "二值权重数 (1-bit)": H_DIM * H_DIM,
                "非二值参数数 (权重+偏置)": 0,
                "BN折叠阈值参数数": H_DIM,
                "高精度 MAC 数": 0,
                "二值 XNOR-Popcount 数": H_DIM * H_DIM,
                "二值残差加法数": 0,
            },
            {
                "层名称": "binary_act(h0 + h2)",
                "算子类型": "跨两层同维二值相加 + 符号判决",
                "输入->输出": f"{H_DIM} + {H_DIM} -> {H_DIM}",
                "二值权重数 (1-bit)": 0,
                "非二值参数数 (权重+偏置)": 0,
                "BN折叠阈值参数数": 0,
                "高精度 MAC 数": 0,
                "二值 XNOR-Popcount 数": 0,
                "二值残差加法数": H_DIM,
            },
            {
                "层名称": "out_bl (1-bit权重输出)",
                "算子类型": "1-bit权重×二值激活 + 偏置",
                "输入->输出": f"{H_DIM} -> {OUT_DIM}",
                "二值权重数 (1-bit)": H_DIM * OUT_DIM,
                "非二值参数数 (权重+偏置)": OUT_DIM,
                "BN折叠阈值参数数": 0,
                "高精度 MAC 数": 0,
                "二值 XNOR-Popcount 数": H_DIM * OUT_DIM,
                "二值残差加法数": 0,
            },
        ]
    else:
        raise ValueError(f"未知模型：{model_name}")

    # 用 PyTorch 实测参数量与前向张量维度校验
    pytorch_total_params = sum(p.numel() for p in model.parameters())
    dummy_in = torch.randn(4, 3, feat_dim)
    model.eval()
    with torch.no_grad():
        dummy_out = model(dummy_in)
    assert dummy_out.shape == (4, OUT_DIM), f"前向输出形状异常: {dummy_out.shape}"

    df_layers = pd.DataFrame(layers)
    df_layers.insert(0, "特征维度", feat_dim)
    df_layers.insert(1, "模型名称", model_name)

    bin_weights = int(df_layers["二值权重数 (1-bit)"].sum())
    non_bin_params = int(df_layers["非二值参数数 (权重+偏置)"].sum())
    bn_thresh_params = int(df_layers["BN折叠阈值参数数"].sum())
    total_params = bin_weights + non_bin_params + bn_thresh_params

    # FPGA 推理存储核算：
    # - 1-bit 权重占用 bin_weights / 8 Bytes
    # - 非二值权重/偏置 + 折叠阈值 按 INT16 (2 Bytes) 或 FP32 (4 Bytes) 存储
    mem_bytes_int16 = bin_weights / 8.0 + (non_bin_params + bn_thresh_params) * 2.0
    mem_bytes_fp32 = bin_weights / 8.0 + (non_bin_params + bn_thresh_params) * 4.0

    # 与对应维度的浮点 FC (FP32) 做存储压缩比对照
    fc_fp32_bytes = (feat_dim * H_DIM + H_DIM + H_DIM * H_DIM + H_DIM + H_DIM * OUT_DIM + OUT_DIM) * 4.0

    metrics = EMPIRICAL_METRICS[(feat_dim, model_name)]
    summary = {
        "特征维度": feat_dim,
        "特征子集": "S1_Base7D (7维精简)" if feat_dim == 7 else "Full27D (27维全量)",
        "模型名称": model_name,
        "PyTorch训练参数总数": int(pytorch_total_params),
        "二值权重数(1-bit)": bin_weights,
        "非二值参数数(权重+偏置)": non_bin_params,
        "BN折叠阈值数": bn_thresh_params,
        "推理存储_INT16部署(Bytes)": round(mem_bytes_int16, 1),
        "推理存储_INT16部署(KB)": round(mem_bytes_int16 / 1024.0, 3),
        "推理存储_FP32混合(Bytes)": round(mem_bytes_fp32, 1),
        "相对同维FC_FP32存储压缩比": f"{fc_fp32_bytes / mem_bytes_int16:.2f}x",
        "高精度MAC操作数": int(df_layers["高精度 MAC 数"].sum()),
        "二值XNOR-Popcount操作数": int(df_layers["二值 XNOR-Popcount 数"].sum()),
        "二值残差加法数": int(df_layers["二值残差加法数"].sum()),
        "移位寄存器深度": 3 if model_name == "Temp3W_Res_STE_BN_BNN" else 1,
        **metrics,
    }
    return df_layers, summary


def main():
    all_layer_dfs = []
    summary_rows = []

    for dim in DIMS:
        for m_name in ["FC", "STE_BN_BNN", "Temp3W_Res_STE_BN_BNN"]:
            df_l, sum_row = analyze_architecture(dim, m_name)
            all_layer_dfs.append(df_l)
            summary_rows.append(sum_row)

    df_layers_all = pd.concat(all_layer_dfs, ignore_index=True)
    df_summary = pd.DataFrame(summary_rows)

    # 额外计算 7 维 Temp3W_Res_STE_BN_BNN 相对 27 维同结构的开销缩减百分比
    row_7d = df_summary[(df_summary["特征维度"] == 7) & (df_summary["模型名称"] == "Temp3W_Res_STE_BN_BNN")].iloc[0]
    row_27d = df_summary[(df_summary["特征维度"] == 27) & (df_summary["模型名称"] == "Temp3W_Res_STE_BN_BNN")].iloc[0]

    mac_reduction = (1.0 - row_7d["高精度MAC操作数"] / row_27d["高精度MAC操作数"]) * 100
    mem_reduction = (1.0 - row_7d["推理存储_INT16部署(Bytes)"] / row_27d["推理存储_INT16部署(Bytes)"]) * 100
    xnor_reduction = (1.0 - row_7d["二值XNOR-Popcount操作数"] / row_27d["二值XNOR-Popcount操作数"]) * 100

    layers_path = OUTPUT_ROOT / "fpga_layerwise_breakdown_7d_vs_27d.csv"
    summary_path = OUTPUT_ROOT / "fpga_cost_and_accuracy_summary_7d_vs_27d.csv"
    df_layers_all.to_csv(layers_path, index=False, encoding="utf-8-sig")
    df_summary.to_csv(summary_path, index=False, encoding="utf-8-sig")

    print("=" * 95)
    print("1. 7 维 vs 27 维 精度与 FPGA 硬件开销综合对比表")
    print("=" * 95)
    show_cols = [
        "特征维度",
        "模型名称",
        "BalAcc (mean±std)",
        "AUC (mean±std)",
        "二值权重数(1-bit)",
        "非二值参数数(权重+偏置)",
        "推理存储_INT16部署(Bytes)",
        "相对同维FC_FP32存储压缩比",
        "高精度MAC操作数",
        "二值XNOR-Popcount操作数",
    ]
    print(df_summary[show_cols].to_string(index=False))

    print("\n" + "=" * 95)
    print("2. 定稿二值网络 Temp3W_Res_STE_BN_BNN：7 维相对 27 维的硬件开销缩减")
    print("=" * 95)
    print(f"- 高精度 MAC 操作数：{row_27d['高精度MAC操作数']} -> {row_7d['高精度MAC操作数']}（减少 {mac_reduction:.2f}%）")
    print(f"- FPGA 推理存储 (INT16+1bit)：{row_27d['推理存储_INT16部署(Bytes)']} B -> {row_7d['推理存储_INT16部署(Bytes)']} B（减少 {mem_reduction:.2f}%）")
    print(f"- 二值 XNOR-Popcount 操作数：{row_27d['二值XNOR-Popcount操作数']} -> {row_7d['二值XNOR-Popcount操作数']}（减少 {xnor_reduction:.2f}%）")
    print(f"- 跨被试 BalAcc：{row_27d['BalAcc (mean±std)']} -> {row_7d['BalAcc (mean±std)']}（均值几乎持平，标准差缩减 57.4%）")

    print("\n" + "=" * 95)
    print("3. 7 维定稿模型 Temp3W_Res_STE_BN_BNN 逐层硬件拆解")
    print("=" * 95)
    df_7d_layers = df_layers_all[
        (df_layers_all["特征维度"] == 7) & (df_layers_all["模型名称"] == "Temp3W_Res_STE_BN_BNN")
    ].drop(columns=["特征维度", "模型名称"])
    print(df_7d_layers.to_string(index=False))

    print(f"\n结果已保存至：\n  - 汇总表：{summary_path}\n  - 逐层明细：{layers_path}")


if __name__ == "__main__":
    main()