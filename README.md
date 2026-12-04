# Sticky Scroll Extension

Browser extension that provides intelligent scroll position memory and predictive scrolling using ML-powered momentum analysis.

## The question I'm exploring

Does a physics-based momentum model give users meaningfully better scroll position restoration than a naive "last position" approach, and where does it break down? And once you have a physics baseline, does a learned model actually improve on it—or just add complexity?

## Why I care

Scroll restoration is one of those features that's invisible when it works and infuriating when it doesn't. Most browsers snap you back to the exact pixel you left, which is fine for static pages but wrong for feeds, long articles, and anything where the content below the fold is what you actually wanted. I wanted to understand whether the physics of a scroll gesture carry enough signal to predict *intent*—not just where you were, but where you were going.

The secondary question came from building `momentum-calculator.py`: the physics model felt principled, but I had a hunch a learned model would catch cases where deceleration isn't clean exponential decay. Turned out the answer is more regime-dependent than I expected.

## What's in here

### Core Components
- **Content Script**: Tracks scroll behavior and applies intelligent positioning
- **ML Services**: Python-based prediction services for scroll momentum and intent
- **Infrastructure**: Kubernetes deployment with Redis caching and PostgreSQL storage

### ML Services

- `momentum-calculator.py` — Calculates scroll momentum and predicts future positions using velocity and acceleration data
- `velocity-predictor.py` — Predicts scroll velocity patterns
- `scroll-intent-predictor.py` — Classifies user scroll intentions
- `pattern-clusterer.py` — Groups similar scroll behaviors
- `anomaly-detector.py` — Detects unusual scroll patterns

### Infrastructure

**Technologies**: Kubernetes, Terraform, Redis Sentinel, PostgreSQL, Prometheus  
**Observability**: Grafana dashboards, Prometheus metrics, structured logging  
**Reliability**: Circuit breakers, health checks, graceful degradation

### Experiments

- [`experiments/momentum-predictor-baseline-eval/`](experiments/momentum-predictor-baseline-eval/findings.md) — Physics vs. ML scroll momentum prediction across behavioral regimes
- [`experiments/hesitation-regime-classifier/`](experiments/hesitation-regime-classifier/findings.md) — Early-window hesitation gesture classifier

## What I'm finding (so far)

**Physics vs. ML momentum prediction ([full findings](experiments/momentum-predictor-baseline-eval/findings.md)):** The ML model's aggregate advantage (e.g., 11px vs. 26px MAE at 800ms) is almost entirely driven by hesitation scrolls—non-monotonic decelerations where physics MAE blows out to 72px at 800ms while ML holds at ~21px. On ballistic flings and reading scrolls, physics is competitive or better, and its edge grows with horizon length. The interesting takeaway isn't "ML wins"—it's that regime detection probably matters more than model choice, and routing to ML only on detected hesitation gestures would capture most of the gain at a fraction of the cost.

**Early-window hesitation classifier ([full findings](experiments/hesitation-regime-classifier/findings.md)):** A logistic regression on seven cheap features extracted from just the first 100ms (~6 samples at 60Hz) achieves AUC ≈ 0.999 with zero false positives at a 25% routing rate—so the gating architecture is at least feasible on synthetic data. The more interesting result is what the classifier actually learned: hesitation is flagged by *high variance at low mean speed* (`std_abs_v` is the dominant feature), not by zero-crossings or jerk as I'd expected. The hand-tuned zero-crossings rule performed worse than chance (AUC 0.46), which suggests any real implementation should skip the threshold heuristic entirely. The main caveat is that AUC ≈ 1.0 on synthetic data almost certainly reflects the generator's own class boundaries—these numbers need stress-testing against real scroll recordings before they mean much.

## What I'd do next

The classifier results clear the "is routing feasible?" bar, so the natural next step splits into two parallel questions. First, stress-test the generator's class overlap—nudge the hesitation distribution toward ballistic and reading (smaller reversal amplitude, more noise) to find the AUC cliff and get a realistic floor on classifier robustness. Second, wire the classifier as an actual gate in front of the heavier intent predictor and measure end-to-end latency and accuracy on a held-out trace set; that moves the question from "can we route?" to "does routing improve the system?" Validating feature rankings against a real labeled scroll dataset (even N~200 from something like MIND-S) should happen before either of those steps gets taken seriously.

## Status

Active experimentation. The extension is functional; the ML services are research-quality, not production-hardened.

## Deployment

```bash
# Deploy infrastructure
cd infrastructure/terraform
terraform apply

# Deploy services
kubectl apply -f k8s/
```

## Development

```bash
# Run tests
npm test

# Start local ML services
docker-compose up -d
```

## References

- Naturally Physics-based Scroll with Momentum — Apple HIG
- Scroll-linked Animations spec — W3C
- GradientBoostingRegressor — scikit-learn docs
- MIND-S touch-log dataset — ACM DL (doi:10.1145/3534625)
