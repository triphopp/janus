# Final Locked OOS Train/Test Export

Urgency: `P1-high`

Status: `completed`

Source plan:

- `issues/P1-high/backtest-readiness/035-backtest-readiness-implementation-sequence.md`
- `docs/design/data_test_measurement_criteria.md`

## Summary

Add a true final chronological out-of-sample boundary that is separate from
inner walk-forward validation. The run writes one Train dataset, one locked Test
dataset, and a content-pinned split manifest.

## Why It Matters

Walk-forward folds alone do not provide a final untouched evaluation set. If the
chronological tail participates in fold diagnostics, tuning, or metrics before
final evaluation, the reported result is not truly out of sample.

## Scope

In scope:

- Decision-date-grain chronological Train/Test assignment.
- Configurable test ratio, purge, embargo, and CSV/Parquet output.
- Direct CLI control for OOS settings, explicit risk-free rate, pricing model,
  and Greek computation.
- Test removal before walk-forward folds and metrics.
- Canonical option Greeks from the selected pricing engine.
- Split manifest with model/rate/identity policy, gates, and file hashes.
- Artifact index routing for training and final-evaluation consumers.

Out of scope:

- Choosing a trading strategy or fitting a model inside Janus.
- Automatically opening the locked Test set during research iteration.

## Public-Safe Notes

- Tests use synthetic option rows only.
- No licensed vendor rows or local paths are embedded in public fixtures.
- ICE-native `T/T` and the CME-equivalent `LO` crosswalk are configuration
  metadata, not inferred from a pricing model.

## Acceptance Criteria

- [x] The requested ratio is assigned at decision-date grain.
- [x] Purge and embargo dates appear in neither primary data file.
- [x] Walk-forward validation and metrics consume Train only.
- [x] Test rows are stamped `test_oos_locked` and `oos_locked=true`.
- [x] `--rf-rate 0` is recorded as an explicit constant, not a fallback.
- [x] `black76_baw` exports `numerical_bump` Delta/Gamma/Vega/Theta/Rho from
  the BAW pricing path.
- [x] WTI source-native identity remains ICE `T/T`; `LO` remains reference-only.
- [x] Exactly two primary data files plus `split_manifest.json` are written.
- [x] `artifacts.json` points `canonical_backtest_input` to Train and
  `locked_oos_input` to the locked Test artifact.

## Evidence Required

- `tests/test_core/test_final_oos.py`
- `tests/test_cli/test_main.py`
- `tests/test_run_pipeline_config.py`
- `docs/guides/final_oos_export.md`

## Related Checks

- Gate: Train/Test date overlap
- Gate: chronological boundary
- Gate: locked Test role
- Gate: canonical pricing model and Greek method
- Gate: finite five-Greek output
- Gate: explicit row-level rate
- Gate: underlying/option root identity
- Expected status: all pass before files are advertised
