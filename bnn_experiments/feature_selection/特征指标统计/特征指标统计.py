import numpy as np
import pandas as pd
from scipy.stats import spearmanr, skew, kurtosis
from sklearn.model_selection import train_test_split
from sklearn.feature_selection import mutual_info_classif
from sklearn.metrics import roc_auc_score
import warnings
import os

warnings.filterwarnings("ignore")

# ===================== 配置 =====================
SEED_LIST = [42, 142, 242, 342, 442]
OUTER_TEST_RATIO = 0.2
VAL_SPLIT_RATIO = 0.25
LABEL_COL = "y3"
DROP_COLS = ["filename", "original_length", "length_action", "y2", "y3"]

PATH_DATA = r"C:\Users\mai\PycharmProjects\PythonProject\科研\EEG_Project\随机森林特征\bonn_full27_features.csv"
SAVE_DIR = r"C:\Users\mai\PycharmProjects\PythonProject\科研\EEG_Project\随机森林特征\特征指标统计"

BIN_ENTROPY = 20
EPS = 1e-8
os.makedirs(SAVE_DIR, exist_ok=True)

# 目标子集 Exact_Top6_Plus_Rank9
TARGET_FEATS = [
    "dwt_rel_energy",
    "var",
    "rms",
    "zcr",
    "hj_mob",
    "beta_rel",
    "hj_comp",
]

# ===================== 工具函数 =====================
def bhattacharyya_coeff(p, q):
    return np.sum(np.sqrt(p * q))

def calc_outlier_iqr(arr):
    q1 = np.percentile(arr, 25)
    q3 = np.percentile(arr, 75)
    iqr = q3 - q1
    lower = q1 - 1.5 * iqr
    upper = q3 + 1.5 * iqr
    cnt = np.sum((arr < lower) | (arr > upper))
    return cnt / len(arr)

def binary_feature_metrics(xf, y):
    thr = np.median(xf)
    b = (xf > thr).astype(np.int8)
    classes = np.unique(y)
    p_c = np.array([float(b[y == c].mean()) for c in classes])

    dP = float(p_c.max() - p_c.min())
    purity = float(np.mean([max(p, 1.0 - p) for p in p_c]))

    aucs = []
    for i in range(len(classes)):
        for j in range(i + 1, len(classes)):
            mask = np.isin(y, [classes[i], classes[j]])
            y_pair = (y[mask] == classes[j]).astype(int)
            x_pair = xf[mask]
            a = roc_auc_score(y_pair, x_pair)
            aucs.append(max(a, 1.0 - a))
    AUC = float(np.mean(aucs))

    rng = np.random.default_rng(0)
    noise = rng.normal(0.0, 0.1 * (np.std(xf, ddof=1) + EPS), size=xf.shape)
    flip = float(np.mean(((xf + noise) > thr) != b))
    return AUC, dP, purity, flip

def quant_snr(xf):
    thr = np.median(xf)
    b = (xf > thr)
    if np.all(b) or np.all(~b):
        return np.nan
    level_0 = xf[~b].mean()
    level_1 = xf[b].mean()
    x_recon = np.where(b, level_1, level_0)
    mse = np.mean((xf - x_recon) ** 2) + EPS
    signal_power = np.var(xf) + EPS
    return float(10.0 * np.log10(signal_power / mse))

def compute_all_metrics(X, y, feat_names):
    n_feat = X.shape[1]
    classes = np.unique(y)
    n_cls = len(classes)
    cls_data = {}
    for c in classes:
        cls_data[c] = X[y == c, :]
    res_rows = []

    for f_idx, fname in enumerate(feat_names):
        xf = X[:, f_idx]

        # ---- MI互信息 ----
        mi = mutual_info_classif(X[:, [f_idx]], y, random_state=0)[0]
        MI_ori = float(mi)

        # ---- 巴氏Bc ----
        xf_all = cls_data[classes[0]][:, f_idx]
        for c in classes[1:]:
            xf_all = np.concatenate([xf_all, cls_data[c][:, f_idx]])
        bin_edges = np.histogram_bin_edges(xf_all, bins=BIN_ENTROPY)
        bc_pairs = []
        for i in range(n_cls):
            for j in range(i+1, n_cls):
                d1 = cls_data[classes[i]][:, f_idx]
                d2 = cls_data[classes[j]][:, f_idx]
                hist1, _ = np.histogram(d1, bins=bin_edges)
                hist2, _ = np.histogram(d2, bins=bin_edges)
                p1 = hist1 / (np.sum(hist1) + EPS)
                p2 = hist2 / (np.sum(hist2) + EPS)
                bc = bhattacharyya_coeff(p1, p2)
                bc_pairs.append(bc)
        Bc_avg = float(np.mean(bc_pairs))
        one_minus_Bc = 1.0 - Bc_avg

        # ---- R_range ----
        mu_list = []
        for c in classes:
            mu_list.append(np.mean(cls_data[c][:, f_idx]))
        std_global = np.std(xf, ddof=1) + EPS
        R_range = float(np.mean([abs(mu_list[i]-mu_list[j])
                                 for i in range(n_cls) for j in range(i+1,n_cls)]) / std_global)

        # ---- CV_cls ----
        global_mean_xf = np.mean(xf)
        global_std_xf = np.std(xf, ddof=1)
        cv_feature_valid = abs(global_mean_xf) >= 0.1 * (global_std_xf + EPS)
        cv_list = []
        for c in classes:
            arr = cls_data[c][:, f_idx]
            mc = np.mean(arr)
            sc = np.std(arr, ddof=1)
            if abs(mc) < 1e-6:
                cv_list.append(np.nan)
            else:
                cv_list.append(sc / abs(mc))
        if cv_feature_valid and not np.all(np.isnan(cv_list)):
            CV_cls = float(np.nanmean(cv_list))
        else:
            CV_cls = np.nan

        # ---- Fisher Ratio ----
        mu_global = np.mean(xf)
        sb = 0.0
        sw = 0.0
        N = len(xf)
        C = n_cls
        for c in classes:
            arr = cls_data[c][:, f_idx]
            nc = len(arr)
            muc = np.mean(arr)
            varc = np.var(arr, ddof=1)
            sb += nc * (muc - mu_global)**2
            sw += (nc - 1) * varc
        numerator = sb / (C - 1 + EPS)
        denominator = sw / (N - C + EPS)
        fisher_ratio = float(numerator / (denominator + EPS))

        # ---- 经验熵 ----
        hist_counts, _ = np.histogram(xf, bins=BIN_ENTROPY)
        p_hist = hist_counts / (np.sum(hist_counts) + EPS)
        p_hist = p_hist[p_hist > 0]
        emp_entropy = float(-np.sum(p_hist * np.log2(p_hist)))

        # ---- 基础统计量 ----
        feat_mean = float(np.mean(xf))
        feat_std = float(np.std(xf, ddof=1))
        feat_skew = float(skew(xf))
        feat_kurt = float(kurtosis(xf))
        outlier_ratio = calc_outlier_iqr(xf)
        mean_class_dist = float(np.mean([abs(mu_list[i]-mu_list[j])
                                         for i in range(n_cls) for j in range(i+1,n_cls)]))

        from scipy.stats import pearsonr
        pr, _ = pearsonr(xf, y)
        pearson_r = float(pr)

        AUC, dP, purity, flip = binary_feature_metrics(xf, y)
        SQNR = quant_snr(xf)

        row = {
            "feature": fname,
            "MI_ori": MI_ori,
            "Bc_avg": Bc_avg,
            "one_minus_Bc": one_minus_Bc,
            "R_range": R_range,
            "CV_cls": CV_cls,
            "fisher_ratio": fisher_ratio,
            "emp_entropy": emp_entropy,
            "feat_mean": feat_mean,
            "feat_std": feat_std,
            "skew": feat_skew,
            "kurt": feat_kurt,
            "outlier_ratio": outlier_ratio,
            "mean_class_dist": mean_class_dist,
            "pearson_r": pearson_r,
            "AUC": AUC,
            "dP": dP,
            "purity": purity,
            "flip": flip,
            "SQNR": SQNR
        }
        res_rows.append(row)
    return pd.DataFrame(res_rows)

# ===================== 加载数据，多seed计算 =====================
df_raw = pd.read_csv(PATH_DATA, encoding="utf-8-sig")
feat_names = [c for c in df_raw.columns if c not in DROP_COLS]
X_all = df_raw[feat_names].to_numpy(np.float32)
y_all = df_raw[LABEL_COL].to_numpy(np.int64)
print(f"✅数据集加载，特征数={len(feat_names)}")

per_seed_metrics = []
seed_split_info = []
for seed in SEED_LIST:
    print(f"\n==== Seed {seed} 划分 ====")
    X_tv, X_outer_test, y_tv, y_outer_test = train_test_split(
        X_all, y_all, test_size=OUTER_TEST_RATIO, random_state=seed, stratify=y_all
    )
    X_outer_train, X_outer_val, y_outer_train, y_outer_val = train_test_split(
        X_tv, y_tv, test_size=VAL_SPLIT_RATIO, random_state=seed, stratify=y_tv
    )
    thresh_all_feat = np.median(X_outer_train, axis=0)
    seed_split_info.append((X_outer_train, X_outer_val, X_outer_test, y_outer_test, thresh_all_feat))

    df_m_seed = compute_all_metrics(X_outer_train, y_outer_train, feat_names)
    df_m_seed["seed"] = seed
    per_seed_metrics.append(df_m_seed)
    out_seed = os.path.join(SAVE_DIR, f"metrics_seed_{seed}.csv")
    df_m_seed.to_csv(out_seed, index=False, encoding="utf-8-sig")

df_all_metrics = pd.concat(per_seed_metrics, ignore_index=True)
agg_cols = list(df_all_metrics.columns)
agg_cols.remove("seed")
numeric_agg_cols = [c for c in agg_cols if df_all_metrics[c].dtype in [np.float32, np.float64]]
df_agg_metric = df_all_metrics.groupby("feature")[numeric_agg_cols].mean().reset_index()

cv_valid_cnt = df_all_metrics.groupby("feature")["CV_cls"].apply(lambda x: (~x.isna()).sum()).reset_index()
cv_valid_cnt.columns = ["feature","cv_valid_seed_count"]
df_final = pd.merge(df_agg_metric, cv_valid_cnt, on="feature", how="left")
df_final.loc[df_final["cv_valid_seed_count"] < 3, "CV_cls"] = np.nan

df_final.to_csv(os.path.join(SAVE_DIR, "avg_all_feature_metrics.csv"), index=False, encoding="utf-8-sig")

# ===================== 二值码统计 =====================
def bit_code_stats(X_sub, y_sub, thresholds):
    D = X_sub.shape[1]
    B = (X_sub > thresholds).astype(np.int8)
    classes, inv = np.unique(y_sub, return_inverse=True)
    centers = np.array([B[inv == k].mean(axis=0) for k in range(len(classes))])
    inter = float(np.mean([np.sum(np.abs(centers[i] - centers[j])) / D
                           for i in range(len(classes)) for j in range(i + 1, len(classes))]))
    per_sample = np.sum(np.abs(B - centers[inv]), axis=1) / D
    intra_micro = float(per_sample.mean())
    intra_macro = float(np.mean([per_sample[inv == k].mean() for k in range(len(classes))]))
    J_micro = inter/(intra_micro+EPS)
    J_macro = inter/(intra_macro+EPS)
    return inter, intra_micro, intra_macro, J_micro, J_macro

# 评估目标子集 + 同维度随机对比
n_rand_per_seed = 200
rng_sub = np.random.default_rng(seed=0)
all_feat_idx = np.arange(len(feat_names))
metric_names = ["inter", "intra_micro", "intra_macro", "J_micro", "J_macro"]
LOWER_BETTER = {"intra_micro":True, "intra_macro":True}

sub_name = "Exact_Top6_Plus_Rank9"
sub_feats = TARGET_FEATS
idx_sub = [feat_names.index(f) for f in sub_feats]
dim = len(sub_feats)
seed_sub_res = []
seed_rand_pool = []

for (Xtr, Xval, Xte, yte, thresh_all) in seed_split_info:
    thresh_sub = thresh_all[idx_sub]
    seed_sub_res.append(bit_code_stats(Xte[:, idx_sub], yte, thresh_sub))
    rand_seed_buf = []
    for _ in range(n_rand_per_seed):
        r_idx = rng_sub.choice(all_feat_idx, size=dim, replace=False)
        rand_seed_buf.append(bit_code_stats(Xte[:, r_idx], yte, thresh_all[r_idx]))
    seed_rand_pool.append(np.array(rand_seed_buf))

sub_mat = np.array(seed_sub_res)
rand_pool = np.concatenate(seed_rand_pool)

out_rows = []
for m_idx, m_name in enumerate(metric_names):
    h_mean = float(np.mean(sub_mat[:, m_idx]))
    r_vec = rand_pool[:, m_idx]
    r_mean = float(np.mean(r_vec))
    r_std = float(np.std(r_vec, ddof=1))

    if LOWER_BETTER.get(m_name, False):
        cnt_better_rand = np.sum(r_vec <= h_mean)
        empirical_frac = float(cnt_better_rand / len(r_vec))
        d = (r_mean - h_mean) / r_std
        pct_better_than_rand = float(np.sum(r_vec >= h_mean)/len(r_vec)*100)
    else:
        cnt_better_rand = np.sum(r_vec >= h_mean)
        empirical_frac = float(cnt_better_rand / len(r_vec))
        d = (h_mean - r_mean) / r_std
        pct_better_than_rand = float(np.sum(r_vec <= h_mean)/len(r_vec)*100)

    out_rows.append({
        "subset": sub_name,
        "metric": m_name,
        "value": round(h_mean,4),
        "rand_mean": round(r_mean,4),
        "rand_std": round(r_std,4),
        "cohen_d": round(d,4)
    })

df_sub_eval = pd.DataFrame(out_rows)
sub_eval_csv = os.path.join(SAVE_DIR, "eval_Exact_Top6_Plus_Rank9.csv")
df_sub_eval.to_csv(sub_eval_csv, index=False, encoding="utf-8-sig")
print(f"\n✅目标子集评估结果保存 → {sub_eval_csv}")
print(df_sub_eval.to_string(index=False))