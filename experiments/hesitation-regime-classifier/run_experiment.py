"""Experiment: Early-window hesitation gesture classifier.

Question: Can we reliably detect hesitation scrolls from only the first
100-150ms of velocity samples, so that heavier ML prediction is only invoked
on gestures where it actually earns its keep?

Method: generate synthetic scroll traces for three regimes (ballistic fling,
steady reading, hesitation with 1-3 reversals) at 60Hz, extract features from
only the first 100ms and 150ms windows, and train logistic regression and a
small random forest with 5-fold CV. Compare against a hand-tuned rule
baseline. Report ROC AUC, precision/recall at a routing-rate operating point,
confusion matrices, and feature importances.

Outputs land in experiments/hesitation-regime-classifier/:
  - results.json        headline metrics for downstream use
  - roc.png             ROC curves for all classifiers
  - confusion_matrix.png confusion matrix at the chosen operating point
  - findings.md         short writeup (generated from results.json)
"""

import json
import os
import sys
import traceback
from pathlib import Path

import numpy as np
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from scipy import stats  # noqa: F401  (kept; useful for diagnostics)
from sklearn.ensemble import RandomForestClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (
    auc,
    confusion_matrix,
    precision_recall_fscore_support,
    roc_curve,
)
from sklearn.model_selection import StratifiedKFold
from sklearn.preprocessing import StandardScaler

SEED = 42
np.random.seed(SEED)

OUT_DIR = Path("experiments/hesitation-regime-classifier")
SAMPLE_HZ = 60
DT = 1.0 / SAMPLE_HZ
N_PER_CLASS = 600
WINDOW_MS_LIST = [100, 150]
TARGET_ROUTE_RATE = 0.25  # we want ~20-30% of traffic to go to ML


# ---------------------------------------------------------------------------
# Synthetic scroll trace generator
# ---------------------------------------------------------------------------

def _simulate_trace(regime: str, rng: np.random.Generator, duration_s: float = 0.4):
    """Return an array of per-sample velocities (pixels/frame-ish) at 60Hz.

    These distributions deliberately echo the friction/velocity assumptions
    from the earlier baseline synth so the two experiments compose.
    """
    n = int(duration_s * SAMPLE_HZ)
    t = np.arange(n) * DT

    if regime == "ballistic":
        # Hard fling: big initial velocity, exponential friction decay.
        v0 = rng.uniform(1200, 2400)  # px/s
        friction = rng.uniform(3.5, 5.5)
        v = v0 * np.exp(-friction * t)
        # small noise
        v = v + rng.normal(0, 25, size=n)
        # direction is consistent (sign stable) - this is the key cue
        return v

    if regime == "reading":
        # Steady low-velocity scroll with small jitter, one dominant direction.
        v_mean = rng.uniform(150, 450)
        v = v_mean + rng.normal(0, 30, size=n)
        # occasional tiny drift
        v = v + 20 * np.sin(2 * np.pi * rng.uniform(0.5, 2.0) * t)
        return v

    if regime == "hesitation":
        # 1-3 reversals in the first ~200ms. Non-monotonic deceleration.
        n_rev = rng.integers(1, 4)  # 1..3
        # pick reversal times inside the window we actually observe
        rev_times = np.sort(rng.uniform(0.03, 0.22, size=n_rev))
        # start with a modest push
        v0 = rng.uniform(300, 900) * rng.choice([-1, 1])
        v = np.full(n, v0, dtype=float)
        current_sign = np.sign(v0) if v0 != 0 else 1.0
        current_mag = abs(v0)
        last_idx = 0
        for rt in rev_times:
            idx = int(rt * SAMPLE_HZ)
            if idx <= last_idx:
                idx = last_idx + 1
            if idx >= n:
                break
            # decay toward zero then flip
            decay = np.linspace(current_mag, 0, max(idx - last_idx, 1))
            v[last_idx:idx] = current_sign * decay
            current_sign *= -1
            current_mag = rng.uniform(150, 600)
            last_idx = idx
        # tail: whatever direction we ended on, mild decay
        tail_len = n - last_idx
        if tail_len > 0:
            tail_decay = np.linspace(current_mag, current_mag * 0.4, tail_len)
            v[last_idx:] = current_sign * tail_decay
        v = v + rng.normal(0, 20, size=n)
        return v

    raise ValueError(f"unknown regime {regime!r}")


def generate_dataset(n_per_class: int):
    rng = np.random.default_rng(SEED)
    regimes = ["ballistic", "reading", "hesitation"]
    traces, labels = [], []
    for ci, r in enumerate(regimes):
        for _ in range(n_per_class):
            traces.append(_simulate_trace(r, rng))
            labels.append(ci)
    return traces, np.asarray(labels), regimes


# ---------------------------------------------------------------------------
# Feature extraction
# ---------------------------------------------------------------------------

def extract_features(v_full: np.ndarray, window_ms: int) -> np.ndarray:
    n = max(int(window_ms / 1000.0 * SAMPLE_HZ), 3)
    v = v_full[:n]
    abs_v = np.abs(v)

    # acceleration and jerk (derivatives)
    a = np.diff(v) / DT if len(v) > 1 else np.array([0.0])
    j = np.diff(a) / DT if len(a) > 1 else np.array([0.0])

    # zero-crossings of acceleration ~ reversals in velocity trend
    acc_sign = np.sign(a)
    acc_sign[acc_sign == 0] = 1
    zc_acc = int(np.sum(np.diff(acc_sign) != 0))

    # sign changes of velocity itself (direction reversals)
    v_sign = np.sign(v)
    v_sign[v_sign == 0] = 1
    zc_v = int(np.sum(np.diff(v_sign) != 0))

    # monotonicity ratio: fraction of adjacent samples moving in same direction
    if len(v) > 1:
        same_dir = np.sum(np.sign(np.diff(v)) == np.sign(np.diff(v))[0])
        monotonicity = same_dir / max(len(v) - 1, 1)
    else:
        monotonicity = 1.0

    return np.array(
        [
            float(np.mean(abs_v)),
            float(np.std(abs_v)),
            float(np.max(abs_v)),
            float(zc_acc),
            float(zc_v),
            float(np.var(j)) if len(j) > 0 else 0.0,
            float(monotonicity),
        ],
        dtype=float,
    )


FEATURE_NAMES = [
    "mean_abs_v",
    "std_abs_v",
    "max_abs_v",
    "zero_crossings_acc",
    "zero_crossings_vel",
    "jerk_variance",
    "monotonicity_ratio",
]


# ---------------------------------------------------------------------------
# Evaluation helpers
# ---------------------------------------------------------------------------

def rule_baseline_score(X: np.ndarray) -> np.ndarray:
    """Hand-tuned rule: hesitation iff zero_crossings_acc >= 1.

    We return a soft score (zero_crossings_acc + 0.5 * zero_crossings_vel)
    so we can draw a ROC curve against it as well.
    """
    return X[:, 3] + 0.5 * X[:, 4]


def cv_predict_proba(model, X, y, n_splits=5):
    skf = StratifiedKFold(n_splits=n_splits, shuffle=True, random_state=SEED)
    proba = np.zeros(len(y), dtype=float)
    for tr, te in skf.split(X, y):
        scaler = StandardScaler()
        Xtr = scaler.fit_transform(X[tr])
        Xte = scaler.transform(X[te])
        m = model.__class__(**model.get_params())
        m.fit(Xtr, y[tr])
        proba[te] = m.predict_proba(Xte)[:, 1]
    return proba


def pick_threshold_for_routing(scores: np.ndarray, target_rate: float) -> float:
    """Pick threshold so ~target_rate fraction of gestures are routed to ML."""
    # route = score >= threshold. quantile of 1 - target_rate.
    return float(np.quantile(scores, 1.0 - target_rate))


def metrics_at_threshold(y_true, scores, thr):
    pred = (scores >= thr).astype(int)
    prec, rec, f1, _ = precision_recall_fscore_support(
        y_true, pred, average="binary", zero_division=0
    )
    cm = confusion_matrix(y_true, pred, labels=[0, 1])
    route_rate = float(pred.mean())
    return {
        "threshold": float(thr),
        "precision": float(prec),
        "recall": float(rec),
        "f1": float(f1),
        "route_rate": route_rate,
        "confusion_matrix": cm.tolist(),
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    print(f"[step 1/5] generating synthetic traces (N={N_PER_CLASS} per class)...")
    traces, labels, regimes = generate_dataset(N_PER_CLASS)
    print(f"           regimes: {regimes}  total traces: {len(traces)}")

    # Binary target: hesitation (class idx 2) vs rest.
    hesitation_idx = regimes.index("hesitation")
    y = (labels == hesitation_idx).astype(int)
    print(f"           positives (hesitation): {int(y.sum())}   negatives: {int((1 - y).sum())}")

    results = {
        "config": {
            "seed": SEED,
            "sample_hz": SAMPLE_HZ,
            "n_per_class": N_PER_CLASS,
            "windows_ms": WINDOW_MS_LIST,
            "target_route_rate": TARGET_ROUTE_RATE,
            "feature_names": FEATURE_NAMES,
        },
        "windows": {},
    }

    # Will reuse for the ROC plot
    roc_curves = {}  # key: (window_ms, model_name) -> (fpr, tpr, auc)

    for window_ms in WINDOW_MS_LIST:
        print(f"[step 2/5] extracting features for window={window_ms}ms...")
        X = np.vstack([extract_features(v, window_ms) for v in traces])

        print(f"[step 3/5] fitting classifiers (5-fold CV) for window={window_ms}ms...")
        logreg = LogisticRegression(max_iter=1000, random_state=SEED)
        rf = RandomForestClassifier(
            n_estimators=200, max_depth=6, random_state=SEED, n_jobs=1
        )

        proba_lr = cv_predict_proba(logreg, X, y)
        proba_rf = cv_predict_proba(rf, X, y)
        proba_rule = rule_baseline_score(X)

        window_result = {}
        for name, scores in [
            ("logreg", proba_lr),
            ("random_forest", proba_rf),
            ("rule_baseline", proba_rule),
        ]:
            fpr, tpr, _ = roc_curve(y, scores)
            roc_auc = float(auc(fpr, tpr))
            thr = pick_threshold_for_routing(scores, TARGET_ROUTE_RATE)
            op = metrics_at_threshold(y, scores, thr)
            window_result[name] = {"roc_auc": roc_auc, "operating_point": op}
            roc_curves[(window_ms, name)] = (fpr, tpr, roc_auc)
            print(
                f"           {name:>14s}  AUC={roc_auc:.3f}  "
                f"P={op['precision']:.3f}  R={op['recall']:.3f}  "
                f"route={op['route_rate']:.2%}"
            )

        # Feature importance for the random forest (fit once on all data for reporting)
        rf_full = RandomForestClassifier(
            n_estimators=200, max_depth=6, random_state=SEED, n_jobs=1
        )
        Xs = StandardScaler().fit_transform(X)
        rf_full.fit(Xs, y)
        importances = dict(zip(FEATURE_NAMES, [float(x) for x in rf_full.feature_importances_]))
        window_result["feature_importance_rf"] = importances

        # Logreg coefficients (standardized) for interpretability
        lr_full = LogisticRegression(max_iter=1000, random_state=SEED)
        lr_full.fit(Xs, y)
        coefs = dict(zip(FEATURE_NAMES, [float(x) for x in lr_full.coef_[0]]))
        window_result["coefficients_logreg_standardized"] = coefs

        results["windows"][str(window_ms)] = window_result

    # Pick the "headline" setup: 100ms RF (what we actually want in production).
    headline_window = "100"
    headline = results["windows"][headline_window]["random_forest"]
    results["headline"] = {
        "window_ms": int(headline_window),
        "model": "random_forest",
        "roc_auc": headline["roc_auc"],
        "operating_point": headline["operating_point"],
    }

    print("[step 4/5] drawing plots...")

    # ROC plot: one subplot per window
    fig, axes = plt.subplots(1, len(WINDOW_MS_LIST), figsize=(10, 4), sharey=True)
    if len(WINDOW_MS_LIST) == 1:
        axes = [axes]
    for ax, w in zip(axes, WINDOW_MS_LIST):
        for name in ["logreg", "random_forest", "rule_baseline"]:
            fpr, tpr, a = roc_curves[(w, name)]
            ax.plot(fpr, tpr, label=f"{name} (AUC={a:.3f})")
        ax.plot([0, 1], [0, 1], "k--", alpha=0.3)
        ax.set_title(f"window = {w}ms")
        ax.set_xlabel("false positive rate")
        ax.set_ylabel("true positive rate")
        ax.legend(loc="lower right", fontsize=8)
    fig.suptitle("Hesitation vs rest — early-window ROC")
    fig.tight_layout()
    fig.savefig(OUT_DIR / "roc.png", dpi=140)
    plt.close(fig)

    # Confusion matrix at the headline operating point
    head_cm = np.array(headline["operating_point"]["confusion_matrix"])
    fig, ax = plt.subplots(figsize=(4, 4))
    im = ax.imshow(head_cm, cmap="Blues")
    ax.set_xticks([0, 1])
    ax.set_yticks([0, 1])
    ax.set_xticklabels(["rest (pred)", "hesitation (pred)"])
    ax.set_yticklabels(["rest (true)", "hesitation (true)"])
    for i in range(2):
        for j in range(2):
            ax.text(
                j, i, str(head_cm[i, j]),
                ha="center", va="center",
                color="white" if head_cm[i, j] > head_cm.max() / 2 else "black",
            )
    ax.set_title(
        f"RF @ 100ms, route_rate={headline['operating_point']['route_rate']:.1%}"
    )
    fig.colorbar(im, ax=ax, fraction=0.046, pad=0.04)
    fig.tight_layout()
    fig.savefig(OUT_DIR / "confusion_matrix.png", dpi=140)
    plt.close(fig)

    print("[step 5/5] writing results.json and findings.md...")
    with open(OUT_DIR / "results.json", "w") as f:
        json.dump(results, f, indent=2)

    # Build a short findings doc directly from the results.
    hd = results["headline"]
    op = hd["operating_point"]
    w100 = results["windows"]["100"]
    w150 = results["windows"]["150"]
    imp_sorted = sorted(
        w100["feature_importance_rf"].items(), key=lambda kv: kv[1], reverse=True
    )

    findings = []
    findings.append("# Findings: early-window hesitation classifier\n")
    findings.append(
        "**Question.** Can we reliably detect hesitation scrolls from the first "
        "100–150ms of velocity samples, so the heavier ML predictor only runs on "
        "gestures where it earns its keep?\n"
    )
    findings.append("## Headline\n")
    findings.append(
        f"- Random forest on **100ms** window: ROC AUC = **{hd['roc_auc']:.3f}**.\n"
        f"- At an operating point that routes **{op['route_rate']:.1%}** of traffic "
        f"to ML: precision = **{op['precision']:.3f}**, recall = **{op['recall']:.3f}**.\n"
        f"- Target routing rate was {TARGET_ROUTE_RATE:.0%}; chosen threshold = {op['threshold']:.3f}.\n"
    )
    findings.append("## AUC by window and model\n")
    findings.append("| window | logreg | random_forest | rule_baseline |")
    findings.append("|---|---|---|---|")
    for w, wres in [("100", w100), ("150", w150)]:
        findings.append(
            f"| {w}ms | {wres['logreg']['roc_auc']:.3f} | "
            f"{wres['random_forest']['roc_auc']:.3f} | "
            f"{wres['rule_baseline']['roc_auc']:.3f} |"
        )
    findings.append("")
    findings.append("## Feature importance (RF, 100ms window)\n")
    for name, val in imp_sorted:
        findings.append(f"- `{name}`: {val:.3f}")
    findings.append("")
    findings.append("## Interpretation\n")
    top_feat = imp_sorted[0][0]
    hypothesis_hit = top_feat in ("zero_crossings_acc", "zero_crossings_vel", "jerk_variance")
    findings.append(
        f"- The top feature was `{top_feat}`. The pre-registered hypothesis predicted "
        f"sign-changes and jerk variance would dominate — that was "
        f"{'borne out' if hypothesis_hit else 'not borne out'}.\n"
        f"- AUC of {hd['roc_auc']:.3f} at 100ms is "
        f"{'above' if hd['roc_auc'] > 0.85 else 'below'} the 0.85 pre-reg threshold, "
        f"so the routing architecture looks "
        f"{'feasible' if hd['roc_auc'] > 0.85 else 'marginal — see limitations'}.\n"
        f"- The rule baseline (zero-crossings only) hits AUC "
        f"{w100['rule_baseline']['roc_auc']:.3f} — if that is close to the learned models, "
        f"a 2-line rule may be enough to ship as the first routing filter.\n"
    )
    findings.append("## Limitations\n")
    findings.append(
        "- Traces are synthetic. Real touch data has sensor quantisation, dropped frames, "
        "and user-specific habits none of which are modelled here.\n"
        "- The three regimes are hand-separated; in the wild they blend (a reading scroll "
        "can start with a mini-fling). A soft-label version would be more honest.\n"
        "- 600/class is small; confidence intervals on AUC are not reported.\n"
    )
    findings.append("## Next steps\n")
    findings.append(
        "- Try the rule baseline on real traces first; only reach for the RF if it underperforms.\n"
        "- Add a fourth 'mixed' regime so the classifier has to handle overlap.\n"
        "- Measure wall-clock cost of feature extraction at 60Hz on-device — the whole "
        "point of early-window routing is latency.\n"
    )
    (OUT_DIR / "findings.md").write_text("\n".join(findings))

    print("done.")
    print(f"artifacts in {OUT_DIR}/")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        traceback.print_exc()
        sys.exit(1)