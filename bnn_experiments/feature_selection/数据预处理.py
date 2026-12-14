# -*- coding: utf-8 -*-
"""
Bonn EEG 27 维特征提取（时域12 + 频域10 + 小波域5）

"""
import os
import warnings

import numpy as np
import pandas as pd
from scipy.signal import butter, filtfilt
from scipy.fft import rfft, rfftfreq
import pywt

warnings.filterwarnings("default")

# ============================================================
# 0. 实验固定参数
# ============================================================
FS = 173.61
N_SAMPLES = 4096
ALLOW_TRUNCATE_4097 = True
ALLOW_OTHER_LENGTH = False

BANDS = [
    ("delta", 0.5, 4.0),
    ("theta", 4.0, 8.0),
    ("alpha", 8.0, 13.0),
    ("beta", 13.0, 30.0),
    ("gamma", 30.0, 40.0),
]

CLASS_MAP_3 = {"Z": 0, "O": 0, "N": 1, "F": 1, "S": 2}
CLASS_MAP_2 = {"Z": 0, "O": 0, "N": 0, "F": 0, "S": 1}
FOLDERS = ["Z", "O", "N", "F", "S"]

# ===================== 27 维特征名称（严格顺序，与 CSV 列一致） =====================
FEAT_NAMES_FULL27 = [
    # 时域 12（删掉了 hj_act）
    "mean", "var", "zcr", "peak2peak", "max_amp", "min_amp",
    "ssc", "wamp", "waveform_length", "rms", "hj_mob", "hj_comp",
    # 频域 10（删掉了 mean_freq）
    "peak_freq", "median_freq", "spectral_centroid", "spectral_spread",
    "global_rel_energy",
    "delta_rel", "theta_rel", "alpha_rel", "beta_rel", "gamma_rel",
    # 小波域 5
    "dwt_subband_energy", "dwt_rel_energy", "dwt_var", "dwt_mean", "dwt_max",
]

assert len(FEAT_NAMES_FULL27) == 27, f"特征维度应为27，实际 {len(FEAT_NAMES_FULL27)}"


# ============================================================
# 1. 数据读取与长度处理
# ============================================================
def load_signal_file(file_path):
    sig = np.loadtxt(file_path, dtype=np.float64)
    if sig.ndim != 1:
        raise ValueError(f"数据不是一维信号：{file_path}, shape={sig.shape}")
    if not np.all(np.isfinite(sig)):
        raise ValueError(f"数据包含 NaN 或 Inf：{file_path}")

    original_length = len(sig)
    if original_length == N_SAMPLES:
        return sig, original_length, "unchanged"
    elif original_length == 4097 and ALLOW_TRUNCATE_4097:
        print(f"[长度处理] {os.path.basename(file_path)}: 4097 -> 4096，保留前4096点")
        return sig[:N_SAMPLES], original_length, "truncate_last_point"
    elif ALLOW_OTHER_LENGTH and original_length > N_SAMPLES:
        return sig[:N_SAMPLES], original_length, "truncate_to_4096"
    else:
        raise ValueError(f"{file_path} 样本长度错误：实际 {original_length}，要求 {N_SAMPLES}")


# ============================================================
# 2. Butterworth 带通滤波
# ============================================================
def butter_bandpass(lowcut=0.5, highcut=40.0, fs=FS, order=4):
    nyq = 0.5 * fs
    b, a = butter(order, [lowcut / nyq, highcut / nyq], btype="band")
    return b, a


def bandpass_filter(sig, lowcut=0.5, highcut=40.0, fs=FS, order=4):
    b, a = butter_bandpass(lowcut, highcut, fs, order)
    return filtfilt(b, a, sig)


# ============================================================
# 3. 时域特征 12 个（原13个，去掉 hj_act）
# ============================================================
def time_domain_12(sig):
    mean_ = np.mean(sig)
    var_ = np.var(sig)

    # ZCR 过零率
    x = sig - mean_
    cross = ((x[:-1] < 0) & (x[1:] >= 0)) | ((x[:-1] >= 0) & (x[1:] < 0))
    zcr = np.sum(cross) / (len(x) - 1)

    peak2peak = np.max(sig) - np.min(sig)
    max_amp = np.max(sig)
    min_amp = np.min(sig)

    # SSC 斜率符号变化
    dx = np.diff(sig)
    ssc = np.sum(((dx[:-1] > 0) & (dx[1:] < 0)) | ((dx[:-1] < 0) & (dx[1:] > 0))) / len(dx)

    # WAMP Willison 幅值
    wamp_th = 0.2
    wamp = np.sum(np.abs(np.diff(sig)) > wamp_th) / len(sig)

    # Hjorth（hj_act 与 var 完全重合，不再输出）
    var_sig = np.var(sig) + 1e-12
    dsig = np.diff(sig)
    var_d = np.var(dsig)
    hj_mob = np.sqrt(var_d / var_sig)
    d2sig = np.diff(dsig)
    var_d2 = np.var(d2sig)
    mob_d = np.sqrt(var_d2 / (var_d + 1e-12))
    hj_comp = mob_d / (hj_mob + 1e-12)

    waveform_length = np.sum(np.abs(np.diff(sig)))
    rms = np.sqrt(np.mean(sig ** 2))

    return np.array([
        mean_, var_, zcr, peak2peak, max_amp, min_amp,
        ssc, wamp, waveform_length, rms, hj_mob, hj_comp
    ], dtype=np.float64)


# ============================================================
# 4. 频域特征 10 个（原11个，去掉 mean_freq == spectral_centroid）
# ============================================================
def freq_domain_10(sig, fs=FS):
    N = len(sig)
    yf = rfft(sig)
    xf = rfftfreq(N, 1.0 / fs)
    power = np.abs(yf) ** 2
    mask = (xf >= 0.5) & (xf <= 40.0)
    f = xf[mask]
    p = power[mask]
    total_p = np.sum(p) + 1e-12

    peak_freq = f[np.argmax(p)]

    # 中值频率
    cum_p = np.cumsum(p)
    median_freq = f[np.argmax(cum_p >= 0.5 * total_p)]

    # 谱重心（与原先的 mean_freq 公式完全相同，故 mean_freq 不再单独输出）
    spectral_centroid = np.sum(f * p) / total_p

    # 谱扩散度
    spectral_spread = np.sqrt(np.sum(((f - spectral_centroid) ** 2) * p) / total_p)

    # 全局相对能量
    global_rel_energy = total_p / np.sum(power)

    # 五个频带相对能量
    band_rels = []
    for _, fl, fh in BANDS:
        b_mask = (xf >= fl) & (xf <= fh)
        band_rels.append(np.sum(power[b_mask]) / total_p)
    delta, theta, alpha, beta, gamma = band_rels

    return np.array([
        peak_freq, median_freq, spectral_centroid, spectral_spread,
        global_rel_energy, delta, theta, alpha, beta, gamma
    ], dtype=np.float64)


# ============================================================
# 5. 小波域 5 个特征（db4 小波，3 层分解）
# ============================================================
def dwt_domain_5(sig):
    coeffs = pywt.wavedec(sig, wavelet="db4", level=3)
    cA3, cD3, cD2, cD1 = coeffs
    subband = np.concatenate([cD1, cD2, cD3])

    subband_energy = np.sum(subband ** 2)
    total_energy = np.sum(sig ** 2) + 1e-12

    return np.array([
        subband_energy,
        subband_energy / total_energy,
        np.var(subband),
        np.mean(subband),
        np.max(subband)
    ], dtype=np.float64)


# ============================================================
# 6. 单样本完整 27 维特征入口
# ============================================================
def extract_all_27_features(raw_sig):
    sig_filt = bandpass_filter(raw_sig)
    ft_time = time_domain_12(sig_filt)
    ft_freq = freq_domain_10(sig_filt)
    ft_dwt = dwt_domain_5(sig_filt)
    full27 = np.concatenate([ft_time, ft_freq, ft_dwt])
    assert full27.shape[0] == 27
    return full27


# ============================================================
# 7. 数据集加载
# ============================================================
def load_bonn(root_dir):
    X_raw, X_full27 = [], []
    y3, y2 = [], []
    filenames, original_lengths, length_actions = [], [], []
    length_statistics = {}

    for folder in FOLDERS:
        folder_path = os.path.join(root_dir, folder)
        if not os.path.isdir(folder_path):
            raise FileNotFoundError(f"数据文件夹不存在：{folder_path}")
        files = sorted(f for f in os.listdir(folder_path) if f.lower().endswith(".txt"))
        if len(files) == 0:
            raise ValueError(f"{folder_path} 中没有 txt 文件")

        print(f"\n正在处理 {folder} 文件夹，共 {len(files)} 个文件")
        for fname in files:
            full_path = os.path.join(folder_path, fname)
            sig, original_len, action = load_signal_file(full_path)
            length_statistics[original_len] = length_statistics.get(original_len, 0) + 1

            X_raw.append(sig)
            X_full27.append(extract_all_27_features(sig))
            y3.append(CLASS_MAP_3[folder])
            y2.append(CLASS_MAP_2[folder])
            filenames.append(f"{folder}/{fname}")
            original_lengths.append(original_len)
            length_actions.append(action)

    if len(X_raw) == 0:
        raise ValueError("没有读取到任何 EEG 数据")

    print("\n原始样本长度统计：")
    for length, count in sorted(length_statistics.items()):
        print(f"长度 {length}: {count} 个文件")

    return (
        np.asarray(X_raw, dtype=np.float32),
        np.asarray(X_full27, dtype=np.float64),
        np.asarray(y3, dtype=np.int64),
        np.asarray(y2, dtype=np.int64),
        np.asarray(filenames, dtype=str),
        np.asarray(original_lengths, dtype=np.int64),
        np.asarray(length_actions, dtype=str),
    )


# ============================================================
# 8. 质量检查
# ============================================================
def check_features(X_full27):
    print("\n" + "=" * 70)
    print("27维完整特征集 质量检查")
    print("=" * 70)
    print("Shape:", X_full27.shape)
    print("NaN 总数量:", np.isnan(X_full27).sum())
    print("Inf 总数量:", np.isinf(X_full27).sum())
    print("存在NaN/Inf的样本数量:", np.sum(~np.all(np.isfinite(X_full27), axis=1)))
    print("=" * 70)


# ============================================================
# 9. 保存 CSV & NPZ
# ============================================================
def save_dataset(base_dir, X_raw, X_full27, y3, y2, names, original_lengths, length_actions):
    metadata = pd.DataFrame({
        "filename": names,
        "original_length": original_lengths,
        "length_action": length_actions,
        "y3": y3,
        "y2": y2,
    })
    df_feat = pd.DataFrame(X_full27, columns=FEAT_NAMES_FULL27)
    df_all = pd.concat([metadata, df_feat], axis=1)

    csv_path = os.path.join(base_dir, "bonn_full27_features.csv")
    npz_path = os.path.join(base_dir, "bonn_features_27.npz")

    df_all.to_csv(csv_path, index=False, encoding="utf-8-sig")
    np.savez_compressed(
        npz_path,
        X_raw=X_raw,
        X_full27=X_full27,
        y3=y3,
        y2=y2,
        names=np.asarray(names, dtype=str),
        original_lengths=original_lengths,
        length_actions=length_actions,
        feat_names=np.array(FEAT_NAMES_FULL27, dtype=str),
    )

    print("\n输出文件：")
    print(csv_path)
    print(npz_path, " key: X_full27 (27维)")


# ============================================================
# 10. 主程序
# ============================================================
if __name__ == "__main__":
    base_dir = os.path.dirname(os.path.abspath(__file__))
    ROOT = r"D:\FPGA\dataset\bonn癫痫数据集"

    print("=" * 70)
    print("Bonn EEG 完整27维特征提取（时域12 + 频域10 + 小波域5）")
    print("=" * 70)
    print(f"采样率:{FS} Hz, 样本点数:{N_SAMPLES}, 滤波0.5-40Hz")
    print(f"输出特征维度: {len(FEAT_NAMES_FULL27)}")

    (X_raw, X_full27, y3, y2, names, original_lengths, length_actions) = load_bonn(ROOT)

    print("\n数据集结果：")
    print("X_raw shape:", X_raw.shape)
    print("X_full27 shape:", X_full27.shape)
    print("三分类标签计数:", np.bincount(y3, minlength=3))
    print("二分类标签计数:", np.bincount(y2, minlength=2))

    check_features(X_full27)
    save_dataset(base_dir, X_raw, X_full27, y3, y2, names, original_lengths, length_actions)

    print("\n27维特征提取全部完成！")
