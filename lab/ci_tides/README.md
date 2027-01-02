# lab/ci_tides: can we predict fleet PR traffic the way oceanographers predict tides?

**Mad Scientist experiment. Draft, `do-not-merge`, never promoted without `lab:promote`.**

## Question

Harbour tide tables are built by *harmonic analysis*: a least-squares fit of
sinusoids at a fixed set of known periods ("constituents"), and nothing else.
Can the same method forecast when PRs arrive in Runner_Dashboard?

Fields fused: physical oceanography (harmonic tidal analysis) + CI/agent operations.

## Method

- `record.py`: one read-only `gh pr list --state all --limit 2000` call, binned
  into hourly UTC counts at `data/pr_hourly.json`. No writes anywhere else.
- `tides.py` (stdlib only): fits mean + linear trend + constituents
  - `S1` 24 h (solar diurnal: the human/owner day)
  - `S2` 12 h, `S3` 8 h (overtides from schedulers and cron cadences)
  - `W1` 168 h (the work week)
  - `M2` 12.42 h (lunar semi-diurnal): **the null control**. Nothing in CI
    should follow the moon, so a non-trivial M2 amplitude means the fit is
    hallucinating structure.
- Skill: fit on the first 75 %, forecast the last 25 %, compare RMSE with the
  climatological mean and with "same hour yesterday".
- Rayleigh check: separating M2 from S2 needs about 355 h (~15 days) of record.
  The snapshot taken on 2026-12-09 covers ~2,000 PRs from 2026-09-29 to
  2026-12-09 (~71 days), which is enough.

## Run

```bash
python -m lab.ci_tides.record     # refresh the snapshot (read-only GET)
python -m lab.ci_tides.report     # tide table + hold-out skill
python -m pytest lab/ci_tides -q  # synthetic known-answer tests
```

## Results

**Not run yet.** The authoring session (2026-12-08) had no permission to run
Python, so the recorder, the tests and the report were never executed. Nothing
below has been measured. These are the predictions to check:

1. Eyeballing the raw stamps shows bursts (e.g. dozens of PRs within minutes on
   2026-10-24 and 2026-10-25, and on 2026-11-02 15:5x UTC) that look like batch
   dispatch rather than a smooth tide. Prediction: skill against the mean is low
   but positive, and the burst residuals are the real finding: PR traffic is
   **forced** (scheduler storms) rather than **tidal**.
2. M2 amplitude should be about as small as the noise floor. If it isn't, the
   amplitude error bars are too optimistic.
3. The linear trend term will soak up the late-October surge, so a
   piecewise-stationary fit may be needed.

## What it would take to make it real (not built)

A tide-table panel on the dashboard ("expected PR inflow, next 24 h"), fitted
nightly from `/api/coordination` history instead of `gh`. It would only be
worth building if hold-out skill against "yesterday" is clearly positive.
