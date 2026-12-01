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

## What I'm finding (so far)

**Physics vs. ML momentum prediction ([full findings](experiments/momentum-predictor-baseline-eval/findings.md)):** The ML model's aggregate advantage (e.g., 11px vs. 26px MAE at 800ms) is almost entirely driven by hesitation scrolls—non-monotonic decelerations where physics MAE blows out to 72px at 800ms while ML holds at ~21px. On ballistic flings and reading scrolls, physics is competitive or better, and its edge grows with horizon length. The interesting takeaway isn't "ML wins"—it's that regime detection probably matters more than model choice, and routing to ML only on detected hesitation gestures would capture most of the gain at a fraction of the cost.

## What I'd do next

The findings point pretty directly at a lightweight upstream regime classifier: if you can identify a hesitation gesture from the first 100ms of velocity samples, you can route to ML only where it earns its keep and use the physics model everywhere else. That's a cleaner architecture than running GBM on every scroll event and would let me measure the actual cost/quality tradeoff in the browser context.

Before building that, I'd want to stress-test the hesitation regime more—the 21px MAE at 800ms may be optimistic for sharper, multi-reversal hesitations—and sanity-check the synthetic friction and velocity distributions against at least a small set of real 60Hz touch traces. The synthetic dataset controls too much to treat these numbers as directly actionable yet.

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
