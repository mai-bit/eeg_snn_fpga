# EEG-BNN-FPGA：面向可穿戴睡眠监测的硬件友好特征优选与二值化网络 FPGA 核

> 本分支（`feat/sleep-edf-bnn-fpga`）基于原 `feat/rf-feature-bnn-results` 中已定稿的 `Temp3W_Res_STE_BN_BNN` 架构，将主线任务拓展为 **PhysioNet Sleep-EDF-20 单通道睡眠分期（`Fpz-Cz`，AASM 5 分类：W / N1 / N2 / N3 / REM）**，并完成了从 **特征优选 → 5-Seed 训练 → 数学无损折叠 → 面积优化版 AXI4-Lite BNN 硬件 IP 核 → Verilator 真实数据仿真 & Yosys xc7 综合** 的完整闭环。

📄 **完整学术风设计方案与高清微架构图**：
- 本地直接双击打开：[docs/bnn_fpga_plan.html](docs/bnn_fpga_plan.html)
- 在线渲染预览：[点击在线查看 HTML 方案](https://htmlpreview.github.io/?https://github.com/mai-bit/eeg_snn_fpga/blob/feat/sleep-edf-bnn-fpga/docs/bnn_fpga_plan.html)

---

## 一、常见基础问题解答（FAQ）

### Q1：为什么这里的“全部特征”是 16 个，而不是之前 CHB-MIT / Bonn 的 27 个？
- 之前 CHB-MIT / Bonn 的 27 维属于**离线算法探索全集**，包含部分在 FPGA 上硬件代价偏高或对睡眠分期区分度较低的特征（如 `peak_freq`、`median_freq`、`spectral_centroid`、`spectral_spread`、`ssc`、`wamp` 等）。
- 本分支面向**可穿戴低功耗 FPGA 前端**，先做了一步 **硬件代价感知预筛选（Hardware-Aware Pre-filtering）**，构建了 **16 维纯定点极简候选特征池**，且专门补入了睡眠分期最关键的生理频带（如 N2 期标志 **12–16 Hz Sigma 纺锤波 `sigma_rel`** 与 **`log_delta_beta`**）：
  - **时域（6 维）**：`var`, `rms`, `zcr`, `hj_mob`, `hj_comp`, `waveform_length`
  - **睡眠核心频带相对功率（6 维）**：`delta_rel` (0.5–4 Hz), `theta_rel` (4–8 Hz), `alpha_rel` (8–12 Hz), `sigma_rel` (12–16 Hz), `beta_rel` (16–30 Hz), `gamma_rel` (30–45 Hz)
  - **经典睡眠生理比值（2 维）**：`log_delta_beta`, `log_theta_alpha`
  - **3 级 Haar 提升小波（2 维）**：`dwt_low_rel`, `dwt_mid_rel`
- 随后通过 **mRMR 去冗余算法** 从 16 维中精选出 **Top-8**（`log_delta_beta, waveform_length, rms, zcr, sigma_rel, theta_rel, hj_mob, var`），仅用一半特征维度即让 `FC_FP32` 反超 Full-16，且 BNN 准确率提升 **+4.86%**。
- *注：如果后续论文需要与原版 27 维做严格对齐对照，只需在 `sleep_bnn/preprocess_sleep_edf.py` 中补齐其余 11 维特征列即可一键复跑。*

---

### Q2：硬件端“都跑完了”吗？目前到底完成了哪些、还剩哪些？
为了避免误解，这里把**已完成**与**下一阶段待完成**的边界写清楚：

| 模块 / 阶段 | 当前状态 | 具体说明 |
| :--- | :---: | :--- |
| **1. BNN 推理核 RTL (`bnn_core_top.v`)** | ✅ 已完成 | 5 分类 1 路复用 + 统一同步 64-bit BRAM + 64-bit OR 门残差 + 1 共享 DSP48E1 |
| **2. AXI4-Lite IP 包装器 (`bnn_axi_lite_wrapper.v`)** | ✅ 已完成 | 标准 AXI4-Lite 从机接口（`CTRL / STATUS / RESULT / PERF_CYCLES / X_IN[0..11]` + IRQ） |
| **3. Verilator 真实数据逐比特仿真** | ✅ 已完成 | 灌入 **100 条真实 Sleep-EDF-20 人类波形 + 真实 ROM**，**`100/100 (100.0%)`** 对齐 PyTorch FP32，实测 **`394` 周期（`3.94 μs @ 100 MHz`）** |
| **4. Yosys Xilinx xc7 (Zynq-7020) 综合** | ✅ 已完成 | 完整 AXI4-Lite IP 核仅占 **`1,785 LUT (3.36%)` / `1 DSP (0.45%)` / `1,132 FF (1.06%)` / `3 BRAM36 (2.14%)`** |
| **5. RV32I 裸机驱动固件 (`sleep_bnn_fw.c`)** | ✅ 已完成 | 经 `riscv64-none-elf-gcc -march=rv32i` 零警告编译通过，代码体积仅 **`456 字节`** |
| **6. 8 维定点特征提取前端 RTL** | ⏳ 待完成 | 当前仿真特征由 Python 提取后以 Q6.10 灌入硬件核，下一步补齐纯定点前端 RTL |
| **7. 同规模 `FC_INT16` 硬件对照核** | ⏳ 待完成 | 用于论文中与 BNN 核做公平的 LUT / DSP / 功耗横向对比 |
| **8. Vivado 布局布线、比特流与 Zynq 上板实测** | ⏳ 待完成 | 生成比特流、接入 PicoRV32/PS 整片联调与 SAIF 动态功耗实测 |

---

### Q3：为什么推进得这么快？
1. **架构直接复用**：直接沿用了前期在 `feat/rf-feature-bnn-results` 中经过 5 个版本消融定稿的 **`Temp3W_Res_STE_BN_BNN`**，硬件核仅需将输出层从 2 分类扩展到 5 分类（仅增加 24 字节权重）。
2. **纯 NumPy 零依赖极速管线**：编写了纯 Python/NumPy 的 EDF+ 二进制解析器与零相位频域滤波，**15 秒**即可跑完 Sleep-EDF-20 全部 39 夜（42,308 个 30 秒 epoch）的特征提取。
3. **自动化软硬编译验证闭环**：打通了 `PyTorch .pth → 自动数学无损折叠 → Verilog .mem ROM 导出 → Verilator 5.022 逐比特自检 → Yosys 0.61 xc7 综合` 的脚本自动化流程，无需手工抄权重或手动拉波形。

---

## 二、核心实测结果汇总

### 1. Sleep-EDF-20 跨被试 5-Seed 消融结果（20 受试者，39 夜，42,308 epochs）

| 特征子集 | 模型架构 | Accuracy (%) | Macro-F1 (%) | Cohen's κ | Q6.10 硬件一致率 |
| :--- | :--- | :---: | :---: | :---: | :---: |
| Top-7 (ANOVA) | `FC_FP32` | 73.31 ± 4.20 | 66.98 ± 3.50 | 0.638 ± 0.055 | — |
| Top-7 (ANOVA) | `STE_BN_BNN` (0 DSP) | 62.25 ± 3.82 | 56.01 ± 3.49 | 0.496 ± 0.048 | — |
| Top-7 (ANOVA) | `Temp3W_Res_STE_BN_BNN` (1 DSP) | 67.34 ± 2.66 | 60.54 ± 1.81 | 0.560 ± 0.035 | 99.66% |
| **Top-8 (mRMR 去冗余)** | `FC_FP32` | **78.62 ± 6.92** | **71.69 ± 6.99** | **0.714 ± 0.089** | — |
| **Top-8 (mRMR 去冗余)** | `STE_BN_BNN` (0 DSP) | 67.01 ± 6.86 | 58.80 ± 6.78 | 0.557 ± 0.086 | — |
| **Top-8 (mRMR 去冗余)** | **`Temp3W_Res_STE_BN_BNN` (1 DSP)** | **72.20 ± 5.36** | **63.76 ± 3.93** | **0.627 ± 0.065** | **99.80%** |
| Full-16 (全量对照) | `FC_FP32` | 78.51 ± 6.61 | 71.73 ± 6.52 | 0.712 ± 0.084 | — |
| Full-16 (全量对照) | `Temp3W_Res_STE_BN_BNN` (1 DSP) | 73.32 ± 7.98 | 66.41 ± 6.29 | 0.645 ± 0.100 | ~99.7% |

### 2. Yosys 0.61 (Xilinx xc7 / Zynq-7020) 硬件架构优化前后实测对比

| 实测指标 | 优化前（8 路异步 ROM） | 优化后（1 路同步 BRAM 核） | 完整 AXI4-Lite IP 核 | Zynq-7020 占比 |
| :--- | :---: | :---: | :---: | :---: |
| **LUT (LUT1–LUT6)** | 8,051 | **1,545** *(−5.21×)* | **1,785** | **3.36%** (1,785 / 53,200) |
| **DSP48E1** | 1 | **1** | **1** | **0.45%** (1 / 220) |
| **Flip-Flops** | 601 | 667 | **1,132** | **1.06%** (1,132 / 106,400) |
| **BRAM** | 0 | 1×RAMB36 + 4×RAMB18 | **1×RAMB36 + 4×RAMB18** | **2.14%** (等效 3 / 140) |
| **单帧延迟 (@100 MHz)** | 217 cyc (2.17 μs) | 394 cyc (3.94 μs) | **394 cyc (3.94 μs)** | 占 30s 帧 0.000013% |
| **100 条真实样本一致率** | 100 / 100 (100.0%) | 100 / 100 (100.0%) | **100 / 100 (100.0%)** | 实测 Acc 77.0% 零掉点 |

---

## 三、仓库目录结构（本分支新增）

```text
├── docs/
│   └── bnn_fpga_plan.html             # 单文件学术风设计方案 + 300 DPI 高清微架构图
├── sleep_bnn/
│   ├── preprocess_sleep_edf.py        # 零依赖纯 NumPy EDF+ 解析与 16 维硬件友好特征提取
│   ├── train_sleep_bnn.py             # ANOVA Top-7 vs Full-16 5-Seed 消融 + Q6.10 折叠验证
│   ├── run_mrmr_top8.py               # mRMR 去冗余 Top-8 筛选与 5-Seed 训练验证
│   ├── export_sleep_bnn_hw.py         # PyTorch .pth -> 无损折叠 Verilog .mem ROM 导出器
│   ├── hw_rom_mrmr8/                  # 导出的 mRMR Top-8 真实 ROM (1.75 KB) + 100 条真实测试向量
│   ├── results/                       # ANOVA Top-7 / Full-16 权重与 CSV 结果
│   └── results_mrmr/                  # mRMR Top-8 权重与 CSV 结果
├── rtl_bnn/
│   ├── bnn_xnor_popcount64.v          # 纯 0-DSP 64-bit XNOR + 平衡树 Popcount (165 LUT)
│   ├── bnn_core_top.v                 # 1 路同步 BRAM 面积优化版 5 分类 BNN 核心
│   ├── bnn_axi_lite_wrapper.v         # 标准 AXI4-Lite 从机包装器 (可直接接入 PicoRV32 / Zynq PS)
│   ├── tb_bnn_core.sv                 # 随机向量自检 Testbench
│   ├── tb_bnn_real_sleep.sv           # 100 条真实 Sleep-EDF-20 人类波形核级验证
│   └── tb_bnn_axi_soc.sv              # 100 条真实 Sleep-EDF-20 波形 AXI4-Lite 端到端验证
└── firmware/
    └── sleep_bnn_fw.c                 # RV32I 裸机驱动固件 (456 Bytes)
```

---

## 四、快速复现命令

```bash
# 1. 提取 Sleep-EDF-20 16 维硬件友好特征（替换为你的 sleep-cassette 目录）
python sleep_bnn/preprocess_sleep_edf.py \
  --data-dir /path/to/sleep-edf-database-expanded-1.0.0/sleep-cassette \
  --out-dir sleep_bnn/data_cache --max-subjects 20

# 2. 运行 mRMR 去冗余 Top-8 5-Seed 消融训练 + Q6.10 硬件折叠验证
python sleep_bnn/run_mrmr_top8.py

# 3. 导出 Verilog 硬件 ROM (.mem)
python sleep_bnn/export_sleep_bnn_hw.py \
  --ckpt sleep_bnn/results_mrmr/seed42_mRMR8_Temp3W_Res_STE_BN_BNN.pth \
  --feat-dim 8 --q-frac 10 --out-dir sleep_bnn/hw_rom_mrmr8

# 4. 运行 Verilator AXI4-Lite 端到端真实数据仿真 (需 Verilator >= 5.0)
verilator --binary --timing -Wno-DECLFILENAME -Wno-UNUSEDSIGNAL -Wno-WIDTHEXPAND -Wno-WIDTHTRUNC \
  --top-module tb_bnn_axi_soc \
  rtl_bnn/bnn_xnor_popcount64.v rtl_bnn/bnn_core_top.v rtl_bnn/bnn_axi_lite_wrapper.v rtl_bnn/tb_bnn_axi_soc.sv
./obj_dir/Vtb_bnn_axi_soc
```
