# -*- coding: utf-8 -*-
"""
Sleep-EDF-20 去冗余 mRMR 特征优选 (Top-8) + 5-Seed 5 分类 BNN 对比 + Q6.10 硬件折叠验证
解决单变量 ANOVA 选入高度共线幅值特征 (rms/var/wl) 导致漏选多频带睡眠特征的问题。
"""
import copy
import csv
import json
from pathlib import Path

import numpy as np
import torch
import torch.nn as nn
from torch.utils.data import DataLoader, TensorDataset

from train_sleep_bnn import (
    CLASS_NAMES, NUM_CLASSES, H_DIM, SEEDS,
    set_seed, compute_metrics, normalize_within_subject,
    build_temporal_3w, split_subjects, rank_features_fisher_anova,
    FCBaseline, STE_BN_BNN, Temp3W_Res_STE_BN_BNN, verify_5class_hw_folding,
)


def select_mrmr(X: np.ndarray, y: np.ndarray, k: int = 8, lam: float = 0.85):
    """贪心 mRMR (Max-Relevance Min-Max-Redundancy) 特征筛选，彻底剔除高度共线特征。"""
    rel = rank_features_fisher_anova(X, y)
    rel_norm = rel / (np.max(rel) + 1e-12)
    corr = np.abs(np.corrcoef(X, rowvar=False))
    corr = np.nan_to_num(corr, nan=0.0)

    selected = []
    remaining = list(range(X.shape[1]))
    for _ in range(k):
        best_f, best_score = None, -1e9
        for f in remaining:
            if not selected:
                sc = rel_norm[f]
            else:
                max_red = max(corr[f, s] for s in selected)
                sc = rel_norm[f] - lam * max_red
            if sc > best_score:
                best_score = sc
                best_f = f
        selected.append(best_f)
        remaining.remove(best_f)
    return selected, rel_norm, corr


def train_and_eval_cosine(model, X_tr, y_tr, X_va, y_va, X_te, y_te, epochs=60, lr=2e-3, device="cpu"):
    model = model.to(device)
    counts = np.bincount(y_tr, minlength=NUM_CLASSES).astype(np.float32)
    weights = np.sqrt(counts.sum() / (NUM_CLASSES * np.maximum(counts, 1.0)))
    criterion = nn.CrossEntropyLoss(weight=torch.tensor(weights, dtype=torch.float32, device=device))
    optimizer = torch.optim.Adam(model.parameters(), lr=lr, weight_decay=1e-5)
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=epochs, eta_min=1e-4)

    tr_loader = DataLoader(TensorDataset(torch.from_numpy(X_tr), torch.from_numpy(y_tr)),
                           batch_size=256, shuffle=True, drop_last=True)
    best_score, best_state, patience = -1.0, None, 0

    for _ in range(epochs):
        model.train()
        for xb, yb in tr_loader:
            xb, yb = xb.to(device), yb.to(device)
            optimizer.zero_grad()
            loss = criterion(model(xb), yb)
            loss.backward()
            optimizer.step()
        scheduler.step()

        model.eval()
        with torch.no_grad():
            va_pred = model(torch.from_numpy(X_va).to(device)).argmax(dim=1).cpu().numpy()
            m_va = compute_metrics(y_va, va_pred)
            # 综合 Acc 与 Macro-F1 选验证集最优权重
            va_sc = 0.5 * m_va["acc"] + 0.5 * m_va["mf1"]
        if va_sc > best_score:
            best_score = va_sc
            best_state = copy.deepcopy(model.state_dict())
            patience = 0
        else:
            patience += 1
            if patience >= 12:
                break

    model.load_state_dict(best_state)
    model.eval()
    with torch.no_grad():
        te_pred = model(torch.from_numpy(X_te).to(device)).argmax(dim=1).cpu().numpy()
    return model, compute_metrics(y_te, te_pred)


def main():
    cache_dir = Path(r"C:\Users\LynnHoo\.gemini\antigravity\scratch\eeg_snn_fpga\sleep_bnn\data_cache")
    out_dir = Path(r"C:\Users\LynnHoo\.gemini\antigravity\scratch\eeg_snn_fpga\sleep_bnn\results_mrmr")
    out_dir.mkdir(parents=True, exist_ok=True)

    X_raw = np.load(cache_dir / "X_feat.npy")
    y_all = np.load(cache_dir / "y.npy")
    groups = np.load(cache_dir / "groups.npy", allow_pickle=True)
    col_names = list(np.load(cache_dir / "col_names.npy", allow_pickle=True))

    X_norm = normalize_within_subject(X_raw, groups)
    device = "cuda" if torch.cuda.is_available() else "cpu"

    # 在 seed=42 训练集上做 mRMR 去冗余筛选 Top-8
    tr0, _, _ = split_subjects(groups, seed=42)
    mrmr_idx, rel_norm, _ = select_mrmr(X_norm[tr0], y_all[tr0], k=8, lam=0.85)
    mrmr_names = [col_names[i] for i in mrmr_idx]

    print("=== mRMR 去冗余优选 Top-8 硬件友好特征 ===")
    for r, idx in enumerate(mrmr_idx, 1):
        print(f"  #{r}  {col_names[idx]:18s} (Rel={rel_norm[idx]:.3f})")

    (out_dir / "selected_mrmr_top8.json").write_text(
        json.dumps({"indices": mrmr_idx, "names": mrmr_names}, indent=2), encoding="utf-8"
    )

    X_sub = build_temporal_3w(X_norm[:, mrmr_idx], groups)
    D = len(mrmr_idx)
    rows = []

    print(f"\n================ mRMR Top-8 (D={D}) 5-Seed 实测 ================")
    for model_name, cls in [
        ("FC_FP32", FCBaseline),
        ("STE_BN_BNN", STE_BN_BNN),
        ("Temp3W_Res_STE_BN_BNN", Temp3W_Res_STE_BN_BNN),
    ]:
        seed_res = []
        per_class_all = []
        for seed in SEEDS:
            set_seed(seed)
            tr_idx, va_idx, te_idx = split_subjects(groups, seed=seed)
            model = cls(feat_dim=D, num_classes=NUM_CLASSES)
            model, m = train_and_eval_cosine(
                model,
                X_sub[tr_idx], y_all[tr_idx],
                X_sub[va_idx], y_all[va_idx],
                X_sub[te_idx], y_all[te_idx],
                epochs=60, lr=2e-3, device=device,
            )

            hw_match = np.nan
            if model_name == "Temp3W_Res_STE_BN_BNN":
                torch.save(model.state_dict(), out_dir / f"seed{seed}_mRMR8_{model_name}.pth")
                hw_match, _, _ = verify_5class_hw_folding(model.cpu(), X_sub[te_idx], y_all[te_idx], q_frac=10)

            seed_res.append((m["acc"], m["mf1"], m["kappa"], hw_match))
            per_class_all.append(m["per_f1"])
            rows.append(["mRMR_Top8", model_name, seed, f"{m['acc']:.2f}", f"{m['mf1']:.2f}", f"{m['kappa']:.4f}",
                         "" if np.isnan(hw_match) else f"{hw_match:.2f}"])

        arr = np.array(seed_res, dtype=np.float64)
        pc = np.mean(per_class_all, axis=0)
        hw_str = f" | Q6.10 HW Match: {np.nanmean(arr[:, 3]):.2f}%" if not np.isnan(arr[:, 3]).all() else ""
        print(
            f"  {model_name:22s} | Acc: {arr[:,0].mean():.2f}±{arr[:,0].std():.2f}% "
            f"| MF1: {arr[:,1].mean():.2f}±{arr[:,1].std():.2f}% "
            f"| Kappa: {arr[:,2].mean():.3f}±{arr[:,2].std():.3f}{hw_str}"
        )
        print(f"      Per-Class F1 -> W:{pc[0]:.1f}% | N1:{pc[1]:.1f}% | N2:{pc[2]:.1f}% | N3:{pc[3]:.1f}% | REM:{pc[4]:.1f}%")

    with open(out_dir / "sleep_edf_mrmr_top8.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["subset", "model", "seed", "acc", "macro_f1", "kappa", "hw_q610_match"])
        w.writerows(rows)


if __name__ == "__main__":
    main()
