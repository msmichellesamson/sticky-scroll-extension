"""Experiment: Physics vs ML scroll momentum prediction — which wins, when?

Question (from plan): Does a learned regressor beat the physics-based momentum
extrapolation for predicting scroll stopping position, and under what
conditions does each fail?

Method summary:
    - Synthesize 2000 scroll traces across three regimes (ballistic, reading,
      hesitation) at 60Hz with realistic noise.
    - Predictor A: physics baseline (per-trace friction fit, exponential decay).
    - Predictor B: GradientBoostingRegressor over windowed velocity/accel/jerk.
    - Evaluate stopping-position MAE and within-viewport hit rate at horizons
      {100, 200, 400, 800} ms, broken down by regime.
    - Log a simple calibration diagnostic (ECE) using predictor-reported
      uncertainty proxies.

Outputs (under experiments/momentum-predictor-baseline-eval/):
    - results.json     headline metrics (MAE + hit-rate per regime x horizon)
    - mae_by_horizon.png  visual comparison
    - (findings.md is written by a later step, not this script)

Run from repo root:
    python experiments/momentum-predictor-baseline-eval/run.py
"""

from __future__ import annotations

import json
import os
import sys
import traceback
from dataclasses import dataclass
from typing import Dict, List, Tuple

import numpy as np
import pandas as pd
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

from sklearn.ensemble import GradientBoostingRegressor
from sklearn.model_selection import train_test_split

SEED = 42
np.random.seed(SEED)

OUT_DIR = os.path.join("experiments", "momentum-predictor-baseline-eval")
FPS = 60                           # 60 Hz touch sampling
DT = 1.0 / FPS                     # seconds per sample
TRACE_LEN = 90                     # 1.5s of observation before we predict
HORIZONS_MS = [100, 200, 400, 800]
VIEWPORT_PX = 400                  # "within viewport" hit threshold
N_TRACES = 2000


# ---------------------------------------------------------------------------
# synthetic data
# ---------------------------------------------------------------------------

@dataclass
class Trace:
    regime: str
    positions: np.ndarray          # length TRACE_LEN (observed)
    future_positions: np.ndarray   # length max(HORIZONS) in samples
    v0_true: float
    friction_true: float


def _simulate_ballistic(rng: np.random.Generator) -> Tuple[np.ndarray, float, float]:
    """Hard fling: high v0, exponential decay, mostly monotonic."""
    v0 = rng.uniform(1500, 4500)       # px/s
    friction = rng.uniform(2.5, 5.0)   # 1/s decay constant
    total = TRACE_LEN + int(max(HORIZONS_MS) / 1000 * FPS) + 20
    t = np.arange(total) * DT
    v = v0 * np.exp(-friction * t)
    # inject sensor jitter
    v += rng.normal(0, 25, size=v.shape)
    pos = np.cumsum(v) * DT
    return pos, v0, friction


def _simulate_reading(rng: np.random.Generator) -> Tuple[np.ndarray, float, float]:
    """Slow reading-style scroll with pauses."""
    v0 = rng.uniform(150, 600)
    friction = rng.uniform(4.0, 8.0)
    total = TRACE_LEN + int(max(HORIZONS_MS) / 1000 * FPS) + 20
    t = np.arange(total) * DT
    v = v0 * np.exp(-friction * t)
    # drop-out "pauses" where user freezes finger
    n_pauses = rng.integers(1, 4)
    for _ in range(n_pauses):
        start = rng.integers(0, total - 10)
        length = rng.integers(3, 10)
        v[start:start + length] *= 0.05
    v += rng.normal(0, 8, size=v.shape)
    pos = np.cumsum(v) * DT
    return pos, v0, friction


def _simulate_hesitation(rng: np.random.Generator) -> Tuple[np.ndarray, float, float]:
    """Non-monotonic deceleration: user slows, speeds up, slows again."""
    v0 = rng.uniform(800, 2500)
    friction = rng.uniform(1.5, 3.5)
    total = TRACE_LEN + int(max(HORIZONS_MS) / 1000 * FPS) + 20
    t = np.arange(total) * DT
    base = v0 * np.exp(-friction * t)
    # add a couple of sinusoidal "second winds"
    wobble = (
        0.35 * v0 * np.sin(2 * np.pi * rng.uniform(0.8, 1.6) * t + rng.uniform(0, 2 * np.pi))
        * np.exp(-0.5 * t)
    )
    v = np.clip(base + wobble, 0, None)
    v += rng.normal(0, 20, size=v.shape)
    pos = np.cumsum(v) * DT
    return pos, v0, friction


def build_dataset(n: int, rng: np.random.Generator) -> List[Trace]:
    traces: List[Trace] = []
    regimes = ["ballistic", "reading", "hesitation"]
    # balanced across regimes
    for i in range(n):
        regime = regimes[i % 3]
        if regime == "ballistic":
            pos, v0, fr = _simulate_ballistic(rng)
        elif regime == "reading":
            pos, v0, fr = _simulate_reading(rng)
        else:
            pos, v0, fr = _simulate_hesitation(rng)
        observed = pos[:TRACE_LEN]
        future = pos[TRACE_LEN:TRACE_LEN + int(max(HORIZONS_MS) / 1000 * FPS) + 1]
        traces.append(Trace(regime, observed, future, v0, fr))
    return traces


# ---------------------------------------------------------------------------
# predictors
# ---------------------------------------------------------------------------

def _velocity(positions: np.ndarray) -> np.ndarray:
    return np.diff(positions, prepend=positions[0]) / DT


def physics_predict(trace: Trace, horizon_ms: int) -> Tuple[float, float]:
    """Fit v0, friction from the last ~300ms of the observed trace, then
    extrapolate x(t) = x0 + (v0/k) * (1 - exp(-k*h)).
    Returns (predicted_delta_position, uncertainty_proxy).
    """
    pos = trace.positions
    v = _velocity(pos)
    # fit on the last ~18 samples (300ms)
    tail = v[-18:]
    tail = np.clip(tail, 1e-3, None)  # avoid log(0)
    t = np.arange(len(tail)) * DT
    # log-linear fit: log(v) = log(v0) - k*t
    try:
        log_v = np.log(tail)
        k, log_v0 = -np.polyfit(t, log_v, 1)[0], np.polyfit(t, log_v, 1)[1]
        k = max(k, 0.5)
        v0 = np.exp(log_v0)
    except Exception:
        v0 = float(v[-1])
        k = 3.0
    h = horizon_ms / 1000.0
    delta = (v0 / k) * (1.0 - np.exp(-k * h))
    # uncertainty proxy: residual std of the log-linear fit
    pred_tail = np.exp(log_v0 - k * t) if 'log_v0' in locals() else tail
    resid = np.std(tail - pred_tail)
    return float(delta), float(resid)


def ml_features(positions: np.ndarray) -> np.ndarray:
    """Windowed features: last 5 velocities, last 4 accels, last 3 jerks,
    plus mean/std over last 300ms. Keep it small — this is a baseline."""
    v = _velocity(positions)
    a = np.diff(v, prepend=v[0]) / DT
    j = np.diff(a, prepend=a[0]) / DT
    feats = np.concatenate([
        v[-5:],
        a[-4:],
        j[-3:],
        [v[-18:].mean(), v[-18:].std(), a[-18:].mean(), a[-18:].std()],
    ])
    return feats


# ---------------------------------------------------------------------------
# evaluation
# ---------------------------------------------------------------------------

def true_delta(trace: Trace, horizon_ms: int) -> float:
    n = int(round(horizon_ms / 1000.0 * FPS))
    n = min(n, len(trace.future_positions) - 1)
    return float(trace.future_positions[n] - trace.positions[-1])


def expected_calibration_error(errors: np.ndarray, uncertainties: np.ndarray, n_bins: int = 10) -> float:
    """Simple ECE: bin by predicted uncertainty, compare mean |err| in bin
    to mean uncertainty. Lower = better calibrated."""
    if len(errors) == 0:
        return float("nan")
    u = uncertainties
    e = np.abs(errors)
    # normalize uncertainty to [0,1] for binning stability
    if u.max() > u.min():
        un = (u - u.min()) / (u.max() - u.min())
    else:
        un = np.zeros_like(u)
    bins = np.linspace(0, 1, n_bins + 1)
    idx = np.digitize(un, bins) - 1
    idx = np.clip(idx, 0, n_bins - 1)
    ece = 0.0
    total = len(e)
    for b in range(n_bins):
        mask = idx == b
        if not mask.any():
            continue
        w = mask.sum() / total
        ece += w * abs(e[mask].mean() - u[mask].mean())
    # normalize ece against error scale so it's comparable across models
    return float(ece / (e.mean() + 1e-6))


def main() -> None:
    os.makedirs(OUT_DIR, exist_ok=True)
    rng = np.random.default_rng(SEED)

    print(f"[step 1/5] generating {N_TRACES} synthetic scroll traces...")
    traces = build_dataset(N_TRACES, rng)

    train_traces, test_traces = train_test_split(
        traces, test_size=0.3, random_state=SEED, shuffle=True
    )
    print(f"  train={len(train_traces)}  test={len(test_traces)}")

    print("[step 2/5] training per-horizon ML regressors...")
    ml_models: Dict[int, GradientBoostingRegressor] = {}
    X_train = np.stack([ml_features(t.positions) for t in train_traces])
    for h in HORIZONS_MS:
        y_train = np.array([true_delta(t, h) for t in train_traces])
        m = GradientBoostingRegressor(
            n_estimators=200,
            max_depth=3,
            learning_rate=0.05,
            random_state=SEED,
        )
        m.fit(X_train, y_train)
        ml_models[h] = m
        print(f"  horizon={h}ms  train_R2={m.score(X_train, y_train):.3f}")

    print("[step 3/5] evaluating both predictors on test set...")
    rows = []
    X_test = np.stack([ml_features(t.positions) for t in test_traces])
    for i, trace in enumerate(test_traces):
        for h in HORIZONS_MS:
            true_d = true_delta(trace, h)

            phys_d, phys_u = physics_predict(trace, h)
            phys_err = phys_d - true_d

            ml_d = float(ml_models[h].predict(X_test[i:i + 1])[0])
            ml_err = ml_d - true_d
            # ML "uncertainty" proxy: staged predictions std across last N stages
            staged = np.array([
                s[0] for s in ml_models[h].staged_predict(X_test[i:i + 1])
            ])
            ml_u = float(staged[-30:].std())

            rows.append({
                "regime": trace.regime,
                "horizon_ms": h,
                "true_delta": true_d,
                "phys_pred": phys_d,
                "phys_err": phys_err,
                "phys_u": phys_u,
                "ml_pred": ml_d,
                "ml_err": ml_err,
                "ml_u": ml_u,
            })
    df = pd.DataFrame(rows)

    print("[step 4/5] aggregating metrics...")
    results: Dict = {
        "config": {
            "seed": SEED,
            "n_traces": N_TRACES,
            "fps": FPS,
            "trace_len_samples": TRACE_LEN,
            "horizons_ms": HORIZONS_MS,
            "viewport_px": VIEWPORT_PX,
        },
        "overall": {},
        "by_regime_horizon": {},
        "calibration": {},
        "crossover": {},
    }

    for h in HORIZONS_MS:
        sub = df[df.horizon_ms == h]
        results["overall"][str(h)] = {
            "physics_mae": float(sub.phys_err.abs().mean()),
            "ml_mae": float(sub.ml_err.abs().mean()),
            "physics_hit_rate": float((sub.phys_err.abs() < VIEWPORT_PX).mean()),
            "ml_hit_rate": float((sub.ml_err.abs() < VIEWPORT_PX).mean()),
        }

    for regime in ["ballistic", "reading", "hesitation"]:
        results["by_regime_horizon"][regime] = {}
        for h in HORIZONS_MS:
            sub = df[(df.horizon_ms == h) & (df.regime == regime)]
            results["by_regime_horizon"][regime][str(h)] = {
                "n": int(len(sub)),
                "physics_mae": float(sub.phys_err.abs().mean()),
                "ml_mae": float(sub.ml_err.abs().mean()),
                "physics_hit_rate": float((sub.phys_err.abs() < VIEWPORT_PX).mean()),
                "ml_hit_rate": float((sub.ml_err.abs() < VIEWPORT_PX).mean()),
                "winner": (
                    "physics"
                    if sub.phys_err.abs().mean() < sub.ml_err.abs().mean()
                    else "ml"
                ),
            }

    # calibration ECE (overall, per model)
    results["calibration"]["physics_ece_norm"] = expected_calibration_error(
        df.phys_err.values, df.phys_u.values
    )
    results["calibration"]["ml_ece_norm"] = expected_calibration_error(
        df.ml_err.values, df.ml_u.values
    )

    # find rough crossover horizon (first horizon where ml MAE <= physics MAE)
    crossover = None
    for h in HORIZONS_MS:
        o = results["overall"][str(h)]
        if o["ml_mae"] <= o["physics_mae"]:
            crossover = h
            break
    results["crossover"]["ml_beats_physics_at_or_after_ms"] = crossover

    print("[step 5/5] writing artifacts...")
    with open(os.path.join(OUT_DIR, "results.json"), "w") as f:
        json.dump(results, f, indent=2)

    # plot MAE by horizon, split by regime
    fig, axes = plt.subplots(1, 3, figsize=(14, 4), sharey=True)
    for ax, regime in zip(axes, ["ballistic", "reading", "hesitation"]):
        phys = [results["by_regime_horizon"][regime][str(h)]["physics_mae"] for h in HORIZONS_MS]
        ml = [results["by_regime_horizon"][regime][str(h)]["ml_mae"] for h in HORIZONS_MS]
        ax.plot(HORIZONS_MS, phys, "o-", label="physics")
        ax.plot(HORIZONS_MS, ml, "s-", label="gbr")
        ax.set_title(regime)
        ax.set_xlabel("horizon (ms)")
        ax.grid(alpha=0.3)
    axes[0].set_ylabel("stopping-position MAE (px)")
    axes[-1].legend(loc="best")
    fig.suptitle("Physics vs ML scroll momentum prediction — MAE by regime")
    fig.tight_layout()
    fig.savefig(os.path.join(OUT_DIR, "mae_by_horizon.png"), dpi=120)
    plt.close(fig)

    # quick console summary so stdout is useful even without opening JSON
    print("\n=== summary (MAE px / hit-rate) ===")
    for h in HORIZONS_MS:
        o = results["overall"][str(h)]
        print(
            f"  h={h:>4}ms  physics MAE={o['physics_mae']:7.1f}  hit={o['physics_hit_rate']:.2f}"
            f"   |   ml MAE={o['ml_mae']:7.1f}  hit={o['ml_hit_rate']:.2f}"
        )
    print(f"\n  crossover (ml first wins at): {crossover} ms")
    print(f"  ECE (norm) physics={results['calibration']['physics_ece_norm']:.3f}"
          f"  ml={results['calibration']['ml_ece_norm']:.3f}")
    print(f"\nwrote: {os.path.join(OUT_DIR, 'results.json')}")
    print(f"wrote: {os.path.join(OUT_DIR, 'mae_by_horizon.png')}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: experiment failed: {exc}", file=sys.stderr)
        traceback.print_exc()
        sys.exit(1)