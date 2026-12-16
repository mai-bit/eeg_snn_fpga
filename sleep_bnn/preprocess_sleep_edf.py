# -*- coding: utf-8 -*-
"""
Sleep-EDF (sleep-cassette) 零第三方依赖极速单通道 Fpz-Cz 预处理与 16 维硬件友好特征提取脚本
仅依赖本地已安装的 numpy + scipy (无需下载 mne / pywavelets，20 名受试者约 15 秒跑完！)
"""
import argparse
import glob
import os
import re
from pathlib import Path

import numpy as np

AASM_MAP = {
    "Sleep stage W": 0,
    "Sleep stage 1": 1,
    "Sleep stage 2": 2,
    "Sleep stage 3": 3,
    "Sleep stage 4": 3,
    "Sleep stage R": 4,
}
CLASS_NAMES = ["W", "N1", "N2", "N3", "REM"]

FEAT_NAMES_16 = [
    "var", "rms", "zcr", "hj_mob", "hj_comp", "waveform_length",
    "delta_rel", "theta_rel", "alpha_rel", "sigma_rel", "beta_rel", "gamma_rel",
    "log_delta_beta", "log_theta_alpha",
    "dwt_low_rel", "dwt_mid_rel",
]

BANDS = {
    "delta": (0.5, 4.0),
    "theta": (4.0, 8.0),
    "alpha": (8.0, 12.0),
    "sigma": (12.0, 16.0),
    "beta":  (16.0, 30.0),
    "gamma": (30.0, 45.0),
}


def read_edf_single_channel(edf_path: str, target_ch: str = "EEG Fpz-Cz"):
    """纯 Python/NumPy 解析标准 EDF 单通道信号（毫秒级速度）。"""
    with open(edf_path, "rb") as f:
        hdr = f.read(256)
        n_records = int(hdr[236:244].decode("ascii").strip())
        rec_dur = float(hdr[244:252].decode("ascii").strip())
        ns = int(hdr[252:256].decode("ascii").strip())

        def read_fields(width):
            raw = f.read(ns * width)
            return [raw[i*width:(i+1)*width].decode("ascii", errors="ignore").strip() for i in range(ns)]

        labels = read_fields(16)
        _trans = read_fields(80)
        _pdim = read_fields(8)
        pmin = [float(x) for x in read_fields(8)]
        pmax = [float(x) for x in read_fields(8)]
        dmin = [float(x) for x in read_fields(8)]
        dmax = [float(x) for x in read_fields(8)]
        _pref = read_fields(80)
        nsamp = [int(x) for x in read_fields(8)]
        _res = read_fields(32)

        ch_idx = None
        for idx, lbl in enumerate(labels):
            if lbl == target_ch or target_ch in lbl:
                ch_idx = idx
                break
        if ch_idx is None:
            raise ValueError(f"未找到通道 {target_ch}，可用通道: {labels}")

        fs = nsamp[ch_idx] / rec_dur
        scale = (pmax[ch_idx] - pmin[ch_idx]) / (dmax[ch_idx] - dmin[ch_idx])
        offset = pmin[ch_idx] - scale * dmin[ch_idx]

        # 一次性读取全部 int16 数据并切片目标通道
        total_per_rec = sum(nsamp)
        ch_start = sum(nsamp[:ch_idx])
        ch_len = nsamp[ch_idx]
        raw_i16 = np.frombuffer(f.read(), dtype="<i2")
        actual_recs = len(raw_i16) // total_per_rec
        if n_records > 0:
            actual_recs = min(actual_recs, n_records)
        mat = raw_i16[: actual_recs * total_per_rec].reshape(actual_recs, total_per_rec)
        sig = mat[:, ch_start : ch_start + ch_len].reshape(-1).astype(np.float64) * scale + offset
        return sig, fs


def read_hypnogram_annotations(hyp_path: str):
    """纯 Python 解析 Sleep-EDF Hypnogram.edf 中的 EDF+ TAL 睡眠分期标注。"""
    with open(hyp_path, "rb") as f:
        hdr = f.read(256)
        ns = int(hdr[252:256].decode("ascii").strip())
        f.seek(256 + ns * 256)
        raw = f.read()

    # TAL 格式: +onset\x15duration\x14label\x14\x00
    pattern = re.compile(rb"([+-]?\d+(?:\.\d+)?)\x15(\d+(?:\.\d+)?)\x14([^\x14\x00]+)\x14")
    annots = []
    for m in pattern.finditer(raw):
        onset = float(m.group(1))
        dur = float(m.group(2))
        lbl = m.group(3).decode("ascii", errors="ignore").strip()
        if lbl in AASM_MAP:
            annots.append((onset, dur, AASM_MAP[lbl]))
    return annots


def haar_dwt_3level_energy(x: np.ndarray):
    """3 级 Haar 提升小波（纯移位加减，硬件最友好）相对能量比。"""
    n = (len(x) // 8) * 8
    c = x[:n]
    inv_s2 = 1.0 / np.sqrt(2.0)
    # Level 1
    cA1 = (c[0::2] + c[1::2]) * inv_s2
    cD1 = (c[0::2] - c[1::2]) * inv_s2
    # Level 2
    cA2 = (cA1[0::2] + cA1[1::2]) * inv_s2
    cD2 = (cA1[0::2] - cA1[1::2]) * inv_s2
    # Level 3
    cA3 = (cA2[0::2] + cA2[1::2]) * inv_s2
    cD3 = (cA2[0::2] - cA2[1::2]) * inv_s2

    eA3 = float(np.sum(cA3 * cA3))
    eD3 = float(np.sum(cD3 * cD3))
    eD2 = float(np.sum(cD2 * cD2))
    eD1 = float(np.sum(cD1 * cD1))
    etot = eA3 + eD3 + eD2 + eD1 + 1e-12
    return eA3 / etot, (eD3 + eD2) / etot


def extract_16_features(epoch: np.ndarray, freqs: np.ndarray, win: np.ndarray) -> np.ndarray:
    x = epoch - np.mean(epoch)
    eps = 1e-12

    var_x = float(np.var(x))
    rms_x = float(np.sqrt(np.mean(x * x) + eps))
    zcr_x = float(np.mean((x[:-1] * x[1:]) < 0))
    d1 = np.diff(x)
    d2 = np.diff(d1)
    wl_x = float(np.mean(np.abs(d1)))
    var_d1 = float(np.var(d1))
    var_d2 = float(np.var(d2))
    hj_mob = float(np.sqrt(var_d1 / (var_x + eps)))
    hj_comp = float(np.sqrt(var_d2 / (var_d1 + eps)) / (hj_mob + eps))

    fft_pow = np.abs(np.fft.rfft(x * win)) ** 2
    valid = (freqs >= 0.5) & (freqs <= 45.0)
    tot_pow = float(np.sum(fft_pow[valid]) + eps)

    brel = {}
    for k, (lo, hi) in BANDS.items():
        brel[k] = float(np.sum(fft_pow[(freqs >= lo) & (freqs < hi)]) / tot_pow)

    log_db = float(np.log((brel["delta"] + 1e-6) / (brel["beta"] + 1e-6)))
    log_ta = float(np.log((brel["theta"] + 1e-6) / (brel["alpha"] + 1e-6)))
    dwt_low, dwt_mid = haar_dwt_3level_energy(x)

    return np.array([
        var_x, rms_x, zcr_x, hj_mob, hj_comp, wl_x,
        brel["delta"], brel["theta"], brel["alpha"],
        brel["sigma"], brel["beta"], brel["gamma"],
        log_db, log_ta, dwt_low, dwt_mid,
    ], dtype=np.float32)


def find_psg_hypno_pairs(data_dir: Path):
    psg_files = sorted(glob.glob(str(data_dir / "**" / "*PSG.edf"), recursive=True))
    hyp_files = sorted(glob.glob(str(data_dir / "**" / "*Hypnogram.edf"), recursive=True))
    hyp_map = {os.path.basename(hf)[:7]: hf for hf in hyp_files}
    pairs = []
    for pf in psg_files:
        base = os.path.basename(pf)
        key = base[:7]
        if key in hyp_map:
            m = re.match(r"SC4(\d{2})", base)
            subj = f"SC{m.group(1)}" if m else base[:6]
            pairs.append((subj, pf, hyp_map[key]))
    return pairs


def process_recording(psg_path: str, hyp_path: str, channel: str = "EEG Fpz-Cz", trim_wake: int = 60):
    sig, fs = read_edf_single_channel(psg_path, channel)
    annots = read_hypnogram_annotations(hyp_path)
    if not annots:
        return None, None

    # 0.5 - 45 Hz 零相位频域带通滤波 (纯 NumPy，零依赖)
    n_sig = len(sig)
    spec = np.fft.rfft(sig - np.mean(sig))
    f_all = np.fft.rfftfreq(n_sig, d=1.0 / fs)
    spec[(f_all < 0.5) | (f_all > 45.0)] = 0.0
    sig = np.fft.irfft(spec, n=n_sig)

    win_len = int(round(30.0 * fs))
    # 展开为 30 秒 epoch 列表
    ep_onsets, ep_labels = [], []
    for onset, dur, lbl in annots:
        n_ep = int(round(dur / 30.0))
        for k in range(n_ep):
            s0 = int(round((onset + k * 30.0) * fs))
            if s0 + win_len <= len(sig):
                ep_onsets.append(s0)
                ep_labels.append(lbl)

    if not ep_labels:
        return None, None

    lbl_arr = np.array(ep_labels, dtype=np.int64)
    non_wake = np.where(lbl_arr != 0)[0]
    if len(non_wake) == 0:
        return None, None
    i0 = max(0, int(non_wake[0]) - trim_wake)
    i1 = min(len(lbl_arr), int(non_wake[-1]) + trim_wake + 1)

    freqs = np.fft.rfftfreq(win_len, d=1.0 / fs)
    hann = np.hanning(win_len)
    feats, ys = [], []
    for idx in range(i0, i1):
        seg = sig[ep_onsets[idx] : ep_onsets[idx] + win_len]
        if np.all(np.isfinite(seg)):
            feats.append(extract_16_features(seg, freqs, hann))
            ys.append(int(lbl_arr[idx]))

    return np.stack(feats, axis=0), np.array(ys, dtype=np.int64)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=str, required=True)
    parser.add_argument("--out-dir", type=str, default="sleep_bnn/data_cache")
    parser.add_argument("--channel", type=str, default="EEG Fpz-Cz")
    parser.add_argument("--max-subjects", type=int, default=20)
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    pairs = find_psg_hypno_pairs(Path(args.data_dir))
    unique_subjs = sorted({p[0] for p in pairs})
    if args.max_subjects > 0:
        keep = set(unique_subjs[: args.max_subjects])
        pairs = [p for p in pairs if p[0] in keep]

    print(f"找到 {len(pairs)} 条记录（{len({p[0] for p in pairs})} 名受试者），零依赖极速提取中...")
    X_list, y_list, g_list = [], [], []
    for i, (subj, pf, hf) in enumerate(pairs, 1):
        Xr, yr = process_recording(pf, hf, channel=args.channel)
        if Xr is None:
            continue
        X_list.append(Xr)
        y_list.append(yr)
        g_list.append(np.array([subj] * len(yr), dtype=object))
        if i % 10 == 0 or i == len(pairs):
            print(f"  已完成 [{i:2d}/{len(pairs)}] ({subj}: {len(yr)} epochs)")

    X_all = np.concatenate(X_list, axis=0)
    y_all = np.concatenate(y_list, axis=0)
    g_all = np.concatenate(g_list, axis=0)

    np.save(out_dir / "X_feat.npy", X_all)
    np.save(out_dir / "y.npy", y_all)
    np.save(out_dir / "groups.npy", g_all)
    np.save(out_dir / "col_names.npy", np.array(FEAT_NAMES_16, dtype=object))

    counts = np.bincount(y_all, minlength=5)
    print(f"\n提取完成！总 epochs: {len(y_all)} | 特征维数: {X_all.shape[1]} | 受试者: {len(np.unique(g_all))}")
    print("各类分布:", {CLASS_NAMES[c]: int(counts[c]) for c in range(5)})


if __name__ == "__main__":
    main()
