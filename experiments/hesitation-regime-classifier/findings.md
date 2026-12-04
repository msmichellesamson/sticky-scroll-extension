# Early-window hesitation gesture classifier

**Question.** Can we reliably detect hesitation scrolls from the first 100–150 ms of velocity samples, so ML prediction only runs where it earns its keep?

**Method.** We generated 1,800 synthetic scroll traces (600 per class: ballistic fling, steady reading, hesitation with 1–3 reversals) at 60 Hz using friction/velocity distributions matched to the prior baseline experiment. From two early windows (100 ms ≈ 6 samples, 150 ms ≈ 9 samples) we extracted seven features: mean and std of |v|, max |v|, zero-crossings of acceleration and velocity, jerk variance, and monotonicity ratio. Logistic regression and a small random forest (both with 5-fold CV) were compared against a hand-tuned rule baseline (zero-crossings ≥ threshold). The operating point was chosen to route approximately 25% of traffic to the ML path.

**Results.**

| Window | Model | ROC AUC | Precision | Recall | Route rate |
|--------|-------|---------|-----------|--------|------------|
| 100 ms | Logistic regression | 0.999 | 1.000 | 0.750 | 25.0% |
| 100 ms | Random forest | 1.000 | 1.000 | 0.750 | 25.0% |
| 100 ms | Rule baseline | 0.465 | 0.191 | 0.222 | 38.7% |
| 150 ms | Logistic regression | 1.000 | 1.000 | 0.750 | 25.0% |
| 150 ms | Random forest | 1.000 | 1.000 | 0.750 | 25.0% |
| 150 ms | Rule baseline | 0.500 | 0.127 | 0.127 | 33.2% |

At the 25% routing target both ML classifiers produced zero false positives (precision = 1.0) while catching 75% of hesitation traces (450/600), leaving 150 hesitation traces unrouted. The rule baseline was notably worse than chance on AUC and routed more traffic (33–39%) while still missing the majority of hesitation events.

Feature importance from the random forest at 100 ms was relatively spread: `zero_crossings_vel` (0.193), `max_abs_v` (0.190), `std_abs_v` (0.184), `mean_abs_v` (0.171), `zero_crossings_acc` (0.103), `jerk_variance` (0.103), `monotonicity_ratio` (0.056). The logistic regression standardized coefficients tell a similar story: `std_abs_v` (+4.58) and `zero_crossings_vel` (+2.44) push toward hesitation; `mean_abs_v` (−4.29) and `max_abs_v` (−2.99) push away from it. Hesitation is characterized by *high variance at low mean speed*, not by zero-crossings alone.

**Takeaways.**

- **The routing architecture is feasible at 100 ms.** A logistic regression on seven cheap features achieves AUC ≈ 0.999 with zero false positives at a 25% route rate — the bar for "is this worth building?" is cleared on synthetic data.
- **The hypothesis was partially wrong.** Sign-changes (zero-crossings) and jerk variance are *not* the dominant discriminators. Speed magnitude features — specifically high `std_abs_v` relative to low `mean_abs_v` — carry more weight. This matters for feature selection in a real implementation: computing zero-crossings reliably in 6 samples at 60 Hz is tricky; `std/mean` of |v| is trivial.
- **The rule baseline fails badly.** AUC below 0.5 means it is negatively correlated with the target — it fires on the wrong class. Zero-crossings counted over only 6–9 samples are not a reliable signal by themselves; a threshold rule needs richer context.
- **25% routing with zero false positives implies a clean gating story.** Non-hesitation traffic (ballistic + reading) is never sent to the heavier model. The 25% miss rate on hesitation (150/600 traces) is the cost; whether that is acceptable depends on what the downstream model does with correctly-routed hesitation traces.

**Limitations.**

- **Entirely synthetic data.** The three classes are defined by the generator's parameterization, not by labeled real-scroll recordings. Separation this clean (AUC ≈ 1.0) almost certainly reflects the generator's own class boundaries more than real-world signal — real hesitation traces will bleed into reading and ballistic distributions.
- **Single seed, single parameterization.** Results were generated with `seed=42` and fixed friction/velocity parameters inherited from the prior experiment. No sensitivity analysis was run on those parameters; small changes to the noise floor or class overlap could change separation substantially.
- **Window size assumption is generous for 60 Hz.** At 60 Hz, 100 ms is only ~6 samples. The features (especially zero-crossings and jerk) computed over 6 points are coarse; real device touch pipelines often run at 100–240 Hz, which would change the sample count and potentially the feature ordering.

**Next steps.**

- **Stress-test the generator's class overlap.** Rerun with the hesitation distribution nudged toward the ballistic/reading distributions (e.g., reduce reversal amplitude, add realistic noise) to find the AUC cliff — that is the real robustness question before trusting these numbers.
- **Validate on a real scroll dataset.** The [MIND-S](https://dl.acm.org/doi/10.1145/3534625) dataset or equivalent touch-log data would let us check whether the synthetic feature rankings survive contact with real user behavior. Even a small labeled sample (N~200) would be informative.
- **Implement the gating path end-to-end.** Given that the 25%-routing operating point is clean on synthetic data, the logical next step is wiring this classifier as an actual gate in front of the heavier intent predictor and measuring total latency and accuracy on a held-out trace set — moving from "is routing feasible?" to "does routing improve the system?"
