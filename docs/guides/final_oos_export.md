# Final Locked OOS Train/Test Export

Janus treats final out-of-sample evaluation as a separate boundary from inner
walk-forward validation. The boundary is chronological and assigned at decision
date grain, so every option row for one market session stays on the same side.

## Command

```bash
python3 janus.py run WTI \
  --from 2020-01-01 \
  --to 2025-12-31 \
  --preset export \
  --pricing-model black76_baw \
  --compute-greeks \
  --rf-rate 0 \
  --oos-test-ratio 0.30 \
  --oos-purge-bars 0 \
  --oos-embargo-bars 1 \
  --oos-format parquet
```

`--oos-test-ratio` enables the feature. The same policy can be stored under the
instrument config:

```yaml
oos:
  enabled: true
  test_ratio: 0.30
  purge_bars: 0
  embargo_bars: 1
  output_format: parquet
```

`--rf-rate 0` is an explicit constant-rate policy. It sets both `rf_rate: 0`
and `rf_rate_source: constant`; it is not recorded as a missing-source fallback.

## Boundary Semantics

Given eleven ordered decision dates, `test_ratio: 0.30`, and one embargo date,
the ten exported dates split into seven Train dates and three locked Test dates:

```text
Train development:  d01 d02 d03 d04 d05 d06 d07
Embargo (excluded): d08
Test OOS locked:    d09 d10 d11
```

Configured purge dates are excluded before the embargo. If the canonical OOS
source contains `label_end_time` or `label_end_date`, Janus additionally removes
whole Train decision dates whose labels overlap the Test start.

The split is frozen before walk-forward folds and metrics are built. Therefore:

- walk-forward validation operates only inside `train_development`;
- Test dates cannot affect stability, tuning, fold selection, or metrics;
- row-local canonical transformations and quality/release checks can still be
  applied consistently when the final files are written.

## Files

```text
outputs/runs/<instrument>/<run_id>/exports/oos/
  train.parquet
  test_oos.parquet
  split_manifest.json
```

With `--oos-format csv`, the two data files use `.csv` instead. The manifest is
always JSON and includes:

- target and actual date/row ratios;
- Train, purge, label-overlap purge, embargo, and Test dates;
- `oos_locked: true` and the inner-validation scope;
- risk-free-rate values and source;
- pricing model and Greek method;
- exchange/product roots and optional crosswalk root;
- integrity-gate results and SHA-256 file hashes.

Every data row records `split_role`, `oos_locked`, the row-level rate, rate
source, product identity, pricing model, Greek method, and all five Greeks.

## WTI Contract and Greek Policy

The ICE source-native WTI identity is:

```text
exchange=ICE
underlying_root=T
option_root=T
equivalent_option_root_cme=LO
```

`LO` is a reference crosswalk and never replaces the ICE-native option root.

For `pricing_model=black76_baw`, Janus records
`greek_method=numerical_bump`. Delta, Gamma, Vega, Theta, and Rho are finite
differences of the BAW price engine, not European Black-76 closed-form Greeks.

## Artifact Index

When OOS output succeeds, `artifacts.json` routes consumers as follows:

```text
canonical_backtest_input = oos_train
locked_oos_input         = oos_test_locked
```

If option-market readiness is blocked, both OOS data files are withheld and no
locked-Test artifact is advertised.
