# -*- coding: utf-8 -*-
"""
Sleep-EDF 5 分类 Temp3W_Res_STE_BN_BNN 硬件参数导出器 (PyTorch .pth -> Verilog .mem ROM)

将训练好的 7 维 5 分类 BNN 权重执行全无损折叠并导出 Verilog ROM 初始化文件，
直接供 Phase 2 的 bnn_core_top.v 与 tb_bnn_core.sv 使用。
"""
import argparse
import json
from pathlib import Path

import numpy as np
import torch

from train_sleep_bnn import Temp3W_Res_STE_BN_BNN, binary_weight, H_DIM, NUM_CLASSES


def fold_conv_bn(conv, bn):
    w = conv.weight.detach().cpu().numpy().astype(np.float64)
    g = bn.weight.detach().cpu().numpy().astype(np.float64)
    b = bn.bias.detach().cpu().numpy().astype(np.float64)
    m = bn.running_mean.detach().cpu().numpy().astype(np.float64)
    v = bn.running_var.detach().cpu().numpy().astype(np.float64)
    s = g / np.sqrt(v + bn.eps)
    return w * s[:, None, None], b - m * s


def fold_bn_linear(w_bin, bn):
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


def write_hex_mem(path: Path, values, bits: int):
    mask = (1 << bits) - 1
    hex_w = (bits + 3) // 4
    with open(path, "w", encoding="utf-8") as f:
        for v in values:
            f.write(f"{int(v) & mask:0{hex_w}X}\n")


def pack_bits_to_hex_rows(bit_matrix: np.ndarray):
    """将 [N_out, N_in] 的 0/1 矩阵按行打包为十六进制整数 (bit 0 对应输入 0)"""
    rows = []
    for row in bit_matrix:
        val = 0
        for i, b in enumerate(row):
            if int(b):
                val |= (1 << i)
        rows.append(val)
    return rows


def main():
    parser = argparse.ArgumentParser(description="导出 Sleep-EDF 5 分类 BNN 折叠硬件 ROM (.mem)")
    parser.add_argument("--ckpt", type=str, required=True, help="训练好的 .pth 权重路径")
    parser.add_argument("--feat-dim", type=int, default=7)
    parser.add_argument("--q-frac", type=int, default=10, help="前端定点小数位 (默认 Q6.10)")
    parser.add_argument("--out-dir", type=str, default="sleep_bnn/hw_rom")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    S = 1 << args.q_frac

    model = Temp3W_Res_STE_BN_BNN(feat_dim=args.feat_dim, num_classes=NUM_CLASSES)
    model.load_state_dict(torch.load(args.ckpt, map_location="cpu", weights_only=True))
    model.eval()

    # Stage 1: temp_conv + temp_bn -> Q6.10 INT16
    w_conv_f, b_conv_f = fold_conv_bn(model.temp_conv, model.temp_bn)
    w_conv_q = np.clip(np.round(w_conv_f * S), -32768, 32767).astype(np.int32)
    b_conv_q = np.clip(np.round(b_conv_f * S), -32768, 32767).astype(np.int32)
    write_hex_mem(out_dir / "w_conv_q16.mem", w_conv_q.flatten(), 16)
    write_hex_mem(out_dir / "b_conv_q16.mem", b_conv_q.flatten(), 16)

    # Stage 2: in_bl + in_bn -> 7-bit 权重 + INT16 阈值
    w_in_eff, tau_in = fold_bn_linear(binary_weight(model.in_bl.weight).detach().cpu().numpy(), model.in_bn)
    w_in_bits = (w_in_eff > 0).astype(np.uint8)
    tau_in_q = np.clip(np.round(tau_in * S), -32768, 32767).astype(np.int32)
    write_hex_mem(out_dir / "w_in_bin.mem", pack_bits_to_hex_rows(w_in_bits), 8)
    write_hex_mem(out_dir / "tau_in_q16.mem", tau_in_q, 16)

    # Stage 3 & 4: res_bl1 / res_bl2 -> 64-bit 权重 + 7-bit 无符号整数 Popcount 阈值
    res_w_all = []
    res_t_all = []
    for tag, bl, bn in [("res1", model.res_bl1, model.res_bn1), ("res2", model.res_bl2, model.res_bn2)]:
        w_eff, tau = fold_bn_linear(binary_weight(bl.weight).detach().cpu().numpy(), bn)
        w_bits = (w_eff > 0).astype(np.uint8)
        T_int = np.clip(np.ceil((tau + H_DIM) / 2.0 - 1e-12).astype(np.int32), 0, H_DIM + 1)
        packed_w = pack_bits_to_hex_rows(w_bits)
        write_hex_mem(out_dir / f"w_{tag}_64b.mem", packed_w, 64)
        write_hex_mem(out_dir / f"t_{tag}_7b.mem", T_int, 8)
        res_w_all.extend(packed_w)
        res_t_all.extend(T_int.tolist())

    # Stage 6: out_bl (64 -> 5) -> 64-bit 权重 + 16-bit 定点偏置 (scale=128)
    w_out_bits = (binary_weight(model.out_bl.weight).detach().cpu().numpy() > 0).astype(np.uint8)
    b_out_q = np.clip(np.round(model.out_bl.bias.detach().cpu().numpy() * 128.0), -32768, 32767).astype(np.int32)
    packed_out = pack_bits_to_hex_rows(w_out_bits)
    write_hex_mem(out_dir / "w_out_64b.mem", packed_out, 64)
    write_hex_mem(out_dir / "b_out_q16.mem", b_out_q, 16)

    # Unified synchronous BRAM image (256 x 64-bit): [0..63]=res1, [64..127]=res2, [128..132]=out, rest 0
    w_unified = res_w_all + packed_out + [0] * (256 - len(res_w_all) - len(packed_out))
    t_unified = res_t_all + [0] * (128 - len(res_t_all))
    write_hex_mem(out_dir / "w_bin_unified_64b.mem", w_unified, 64)
    write_hex_mem(out_dir / "t_bin_unified_8b.mem", t_unified, 8)

    meta = {
        "feat_dim": args.feat_dim,
        "hidden_dim": H_DIM,
        "num_classes": NUM_CLASSES,
        "q_frac": args.q_frac,
        "total_rom_bytes": int(
            w_conv_q.size * 2 + b_conv_q.size * 2 +
            H_DIM * 1 + H_DIM * 2 +
            2 * (H_DIM * 8 + H_DIM * 1) +
            NUM_CLASSES * 8 + NUM_CLASSES * 2
        ),
    }
    (out_dir / "hw_meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    print(f"成功导出全部硬件 ROM 文件至 {out_dir} (总片上存储: {meta['total_rom_bytes']} 字节 = {meta['total_rom_bytes']/1024:.2f} KB)")


if __name__ == "__main__":
    main()
