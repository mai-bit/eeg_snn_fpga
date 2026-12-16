# cv5fold：Bonn / CHB-MIT 五折交叉验证代码与结果

本目录保存 2026-12-16 完成的**五折交叉验证**实验（Bonn 3 分类 + CHB-MIT 2 分类），与 `bnn_experiments/` 中 1.0–5.0 版「留出法 + 多 Seed」结果相互独立，两套口径不可直接混比。

```
cv5fold/
├── bonn/                                  # Bonn 癫痫数据集（3 分类：Healthy / Interictal / Ictal）
│   ├── bonn_5fold_cv.py                   # 原文件名：五折交叉验证.py
│   └── results/
│       ├── 5fold_target7_vs_full27_result.csv    # Target-7 vs Full-27
│       └── 5fold_lit7d_vs_target7_result.csv     # 文献 4 组 Lit7 vs 本文 Target-7
└── chb_mit/                               # CHB-MIT（2 分类：seizure / non-seizure）
    ├── chb_mit_orig_net_5fold_cv.py              # 原文件名：原网络-五折交叉验证.py
    ├── chb_mit_eff_combo_5fold_cv.py             # 原文件名：有效改动组合-五折交叉验证.py
    ├── evaluation_results_single_v6.2_5fold_leakfree_A7vsB27/    # 122 文件（40 .pth + 40 metrics.json + 40 history.csv + 2 汇总 csv）
    └── evaluation_results_merged_eff_H128_C20_W120_5fold/       # 22 文件（10 .pth + 10 metrics.json + 2 汇总 csv）
```

---

## 一、Bonn（3 分类，epoch 级）

**协议**：`StratifiedKFold(n_splits=5, shuffle=True, random_state=42)`，在全部 epoch 上做分层五折；每折训练集内部再按 20% 切验证集用于早停选模型（`VAL_RATIO_IN_TRAIN=0.2`），报告的是该折**测试集**指标。训练 80 epoch、batch 32、Adam lr=1e-3，`FIXED_SEED=42`。

**模型**（4 个，参数量 / BOPS）：`FC-Baseline` 4867 / `STE-BNN` 4739 / `FullBinaryBNN` 4739 / `STE-BN-BNN` 4995，BOPS 均为 4736。

**特征集**：`target7`（dwt_rel_energy, var, rms, zcr, hj_mob, beta_rel, hj_comp）、`full27`，以及文献 4 组 `Lit7_TimeStat / Lit7_TimeWaveform / Lit7_FreqRhythm / Lit7_DWT_Hybrid` 加本文 `Target7_Ours`。

**测试准确率（5 折 mean ± std，std 取总体标准差）**

Target-7 vs Full-27（`5fold_target7_vs_full27_result.csv`）：

| 特征集 | FC-Baseline | STE-BNN | FullBinaryBNN | STE-BN-BNN |
| :--- | :---: | :---: | :---: | :---: |
| target7 | 0.9480 ± 0.0194 | 0.9580 ± 0.0279 | 0.9340 ± 0.0185 | 0.9400 ± 0.0167 |
| full27 | 0.9580 ± 0.0147 | 0.9660 ± 0.0242 | 0.9280 ± 0.0271 | 0.9580 ± 0.0133 |

文献特征集 vs 本文 7 维（`5fold_lit7d_vs_target7_result.csv`）：

| 特征集 | FC-Baseline | STE-BNN | FullBinaryBNN | STE-BN-BNN |
| :--- | :---: | :---: | :---: | :---: |
| Lit7_TimeStat | 0.9400 ± 0.0167 | 0.9360 ± 0.0441 | 0.8360 ± 0.0403 | 0.9080 ± 0.0325 |
| Lit7_TimeWaveform | 0.9500 ± 0.0228 | 0.9380 ± 0.0172 | 0.8320 ± 0.0232 | 0.9360 ± 0.0224 |
| Lit7_FreqRhythm | 0.8760 ± 0.0185 | 0.8820 ± 0.0256 | 0.8400 ± 0.0141 | 0.8240 ± 0.0488 |
| Lit7_DWT_Hybrid | 0.9340 ± 0.0258 | 0.9420 ± 0.0248 | 0.8820 ± 0.0256 | 0.9180 ± 0.0264 |
| **Target7_Ours** | 0.9480 ± 0.0194 | **0.9580 ± 0.0279** | **0.9340 ± 0.0185** | 0.9400 ± 0.0167 |

CSV 列：`fold, feat_set_tag, model, val_acc, test_acc, test_macro_f1, class0_recall, class1_recall, class2_recall, params, bops, feat_set`。

---

## 二、CHB-MIT（2 分类，被试级 leak-free）

**协议**：`StratifiedGroupKFold(n_splits=5, random_state=42)`，按**被试（group）**分组划分，保证同一被试不会同时出现在训练集与测试集；每折训练集内部再用 `GroupShuffleSplit` 按被试切验证集。`m=3 downsample`，两套特征配置：`A` = 7 维硬件友好集，`B` = 27 维全集。

**五个"有效改动"配置**（`chb_mit_eff_combo_5fold_cv.py`，同样按被试分组五折）：

| 配置 | H 维 | STE clip | pos_weight | BalAcc | AUC | Sens | Spec |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| Base_H64_Clip10_W100 | 64 | 1.0 | 1.0 | 0.7152 ± 0.0889 | 0.7770 ± 0.0988 | 0.6079 ± 0.1869 | 0.8225 ± 0.0389 |
| EffComb_H128_Clip20_W120 | 128 | 2.0 | 1.2 | 0.7104 ± 0.0788 | 0.7771 ± 0.0946 | 0.6011 ± 0.1743 | 0.8197 ± 0.0346 |

**主实验（A=7 维 / B=27 维 × 4 模型，`5fold_leakfree_summary_mean_std.csv`）**

| 特征配置 | 模型 | Accuracy | Balanced Acc | AUC |
| :--- | :--- | :---: | :---: | :---: |
| A (7 维) | FC | 0.8661 ± 0.0559 | 0.7466 ± 0.0935 | 0.8141 ± 0.0927 |
| A (7 维) | STE_BNN | 0.7866 ± 0.0716 | 0.6995 ± 0.0875 | 0.7278 ± 0.1124 |
| A (7 维) | FullBinaryBNN | 0.7544 ± 0.0892 | 0.6846 ± 0.0889 | 0.7447 ± 0.0948 |
| A (7 维) | **STE_BN_BNN** | 0.8006 ± 0.0515 | 0.7077 ± 0.0813 | 0.7837 ± 0.0775 |
| B (27 维) | FC | 0.8921 ± 0.0937 | 0.7551 ± 0.0474 | 0.8579 ± 0.0488 |
| B (27 维) | STE_BNN | 0.8032 ± 0.0617 | 0.7075 ± 0.0360 | 0.7552 ± 0.0315 |
| B (27 维) | FullBinaryBNN | 0.7661 ± 0.0806 | 0.7057 ± 0.0817 | 0.7554 ± 0.0912 |
| B (27 维) | **STE_BN_BNN** | 0.8585 ± 0.0517 | 0.7028 ± 0.0701 | 0.7804 ± 0.0785 |

单折目录命名：`fold{N}_m3_downsample_{A|B}_{模型}`，内含 `{模型}_best.pth`、`metrics.json`、`{模型}_history.csv`；汇总在 `5fold_leakfree_all_results.csv` 与 `5fold_leakfree_summary_mean_std.csv`。

---

## 三、复跑说明（注意路径与数据）

- 两个脚本都写的是本机绝对路径，换机器要先改：Bonn 读 `bonn_full27_features.csv`（`C:\Users\mai\PycharmProjects\...\随机森林特征\bonn_full27_features.csv`，未入库）；CHB-MIT 读 `D:\FPGA\dataset\CHB-MIT数据集\<config>\` 下的 `X_feat.npy / y.npy / groups.npy / col_names.npy`，并写 `OUTPUT_ROOT`。
- CHB-MIT 两个脚本分别写不同输出目录：`evaluation_results_single_v6.2_5fold_leakfree_A7vsB27`（原网络）与 `evaluation_results_merged_eff_H128_C20_W120_5fold`（有效改动组合）。
- 统计口径：CSV 里的 std 为总体标准差（ddof=0），与 `bnn_experiments/README.md` 中留出法结果的 ddof=1 不同，跨目录比较时需统一。
