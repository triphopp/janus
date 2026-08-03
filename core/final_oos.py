"""Locked chronological out-of-sample Train/Test exports.

The final OOS boundary is deliberately separate from walk-forward validation:

- inner walk-forward folds are built only from ``train_development`` dates;
- the chronological tail is held as ``test_oos_locked``;
- purge/embargo dates are exported to neither dataset;
- option Greeks are rebuilt through the canonical option-chain exporter, so a
  ``black76_baw`` run records numerical-bump Greeks from the BAW price engine.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

from core import option_chain_export as _option_export
from core import pricing_models as _pricing_models


TRAIN_ROLE = "train_development"
TEST_ROLE = "test_oos_locked"
SCHEMA_VERSION = 1


@dataclass(frozen=True)
class OOSSplitPlan:
    """Date-grain split assignment shared by analysis and export."""

    target_test_ratio: float
    date_col: str
    train_dates: tuple[str, ...]
    purge_dates: tuple[str, ...]
    embargo_dates: tuple[str, ...]
    test_dates: tuple[str, ...]
    label_end_col: Optional[str] = None
    label_purged_dates: tuple[str, ...] = ()

    @property
    def excluded_dates(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys((*self.purge_dates, *self.embargo_dates, *self.label_purged_dates)))

    @property
    def test_start(self) -> str:
        return self.test_dates[0]

    def to_dict(self) -> dict:
        return {
            "target_test_ratio": self.target_test_ratio,
            "date_col": self.date_col,
            "train_dates": list(self.train_dates),
            "purge_dates": list(self.purge_dates),
            "embargo_dates": list(self.embargo_dates),
            "label_end_col": self.label_end_col,
            "label_purged_dates": list(self.label_purged_dates),
            "test_dates": list(self.test_dates),
        }


@dataclass
class OOSContext:
    """Canonical option rows plus the immutable final OOS boundary."""

    source_frame: pd.DataFrame
    plan: OOSSplitPlan
    n_input_option_rows: int
    n_excluded_option_rows: int
    root_provenance: dict


def oos_config(cfg: dict | None) -> dict:
    """Return normalized final-OOS settings without mutating ``cfg``."""
    raw = dict((cfg or {}).get("oos") or {})
    enabled = bool(raw.get("enabled", False))
    ratio = raw.get("test_ratio", raw.get("test_size", 0.20))
    output_format = str(raw.get("output_format", "parquet")).strip().lower()
    out = {
        **raw,
        "enabled": enabled,
        "test_ratio": float(ratio),
        "purge_bars": int(raw.get("purge_bars", 0)),
        "embargo_bars": int(raw.get("embargo_bars", 0)),
        "output_format": output_format,
        "date_col": str(raw.get("date_col", "trade_date")),
    }
    _validate_config(out)
    return out


def is_enabled(cfg: dict | None) -> bool:
    return oos_config(cfg)["enabled"]


def _validate_config(cfg: dict) -> None:
    ratio = float(cfg["test_ratio"])
    if not np.isfinite(ratio) or not 0.0 < ratio < 1.0:
        raise ValueError("oos.test_ratio must be finite and strictly between 0 and 1")
    for key in ("purge_bars", "embargo_bars"):
        if int(cfg[key]) < 0:
            raise ValueError(f"oos.{key} must be >= 0")
    if cfg["output_format"] not in {"parquet", "csv"}:
        raise ValueError("oos.output_format must be 'parquet' or 'csv'")


def _date_key(value) -> Optional[str]:
    if value is None or pd.isna(value):
        return None
    try:
        stamp = pd.Timestamp(value)
    except (TypeError, ValueError):
        return None
    if stamp.tzinfo is not None:
        stamp = stamp.tz_localize(None)
    return stamp.strftime("%Y-%m-%d")


def _date_keys(series: pd.Series) -> pd.Series:
    return series.map(_date_key).astype("string")


def _label_end_column(frame: pd.DataFrame, cfg: dict) -> Optional[str]:
    explicit = cfg.get("label_end_col")
    if explicit:
        if explicit not in frame.columns:
            raise ValueError(f"oos.label_end_col={explicit!r} not found in OOS source frame")
        return str(explicit)
    for candidate in ("label_end_time", "label_end_date"):
        if candidate in frame.columns and frame[candidate].notna().any():
            return candidate
    return None


def build_split_plan(frame: pd.DataFrame, cfg: dict, *, date_col: Optional[str] = None) -> OOSSplitPlan:
    """Build a deterministic chronological-tail split at decision-date grain."""
    spec = oos_config(cfg)
    chosen_date_col = date_col or spec["date_col"]
    if chosen_date_col not in frame.columns:
        raise ValueError(f"OOS date column {chosen_date_col!r} not found")

    keys = _date_keys(frame[chosen_date_col])
    invalid = int(keys.isna().sum())
    if invalid:
        raise ValueError(f"OOS source contains {invalid} row(s) without a valid decision date")
    dates = sorted(str(value) for value in keys.dropna().unique())

    gap = spec["purge_bars"] + spec["embargo_bars"]
    exportable_dates = len(dates) - gap
    if exportable_dates < 2:
        raise ValueError(
            "OOS split requires at least two exportable decision dates after purge/embargo; "
            f"dates={len(dates)}, purge_bars={spec['purge_bars']}, "
            f"embargo_bars={spec['embargo_bars']}"
        )

    test_count = max(1, int(math.ceil(exportable_dates * spec["test_ratio"])))
    train_count = exportable_dates - test_count
    if train_count < 1:
        raise ValueError(
            "OOS split leaves no Train decision dates; reduce oos.test_ratio or purge/embargo"
        )

    train_dates = list(dates[:train_count])
    cursor = train_count
    purge_dates = list(dates[cursor:cursor + spec["purge_bars"]])
    cursor += spec["purge_bars"]
    embargo_dates = list(dates[cursor:cursor + spec["embargo_bars"]])
    test_dates = list(dates[-test_count:])

    label_end_col = _label_end_column(frame, spec)
    label_purged_dates: list[str] = []
    if label_end_col:
        test_start = pd.Timestamp(test_dates[0])
        label_end = pd.to_datetime(frame[label_end_col], errors="coerce", utc=True)
        test_start_utc = test_start.tz_localize("UTC")
        overlap = label_end.notna() & label_end.ge(test_start_utc) & keys.isin(train_dates)
        label_purged_dates = sorted(str(value) for value in keys.loc[overlap].dropna().unique())
        if label_purged_dates:
            blocked = set(label_purged_dates)
            train_dates = [value for value in train_dates if value not in blocked]
        if not train_dates:
            raise ValueError(
                "OOS label-overlap purge leaves no Train decision dates; "
                f"label_end_col={label_end_col!r}, test_start={test_dates[0]}"
            )

    return OOSSplitPlan(
        target_test_ratio=spec["test_ratio"],
        date_col=chosen_date_col,
        train_dates=tuple(train_dates),
        purge_dates=tuple(purge_dates),
        embargo_dates=tuple(embargo_dates),
        test_dates=tuple(test_dates),
        label_end_col=label_end_col,
        label_purged_dates=tuple(label_purged_dates),
    )


def apply_split_plan(
    frame: pd.DataFrame,
    plan: OOSSplitPlan,
    *,
    date_col: Optional[str] = None,
) -> dict[str, pd.DataFrame]:
    """Apply ``plan`` to any frame sharing the same decision-date namespace."""
    chosen_date_col = date_col or plan.date_col
    if chosen_date_col not in frame.columns:
        raise ValueError(f"OOS date column {chosen_date_col!r} not found")
    keys = _date_keys(frame[chosen_date_col])
    train = frame.loc[keys.isin(plan.train_dates)].copy()
    test = frame.loc[keys.isin(plan.test_dates)].copy()
    excluded = frame.loc[keys.isin(plan.excluded_dates)].copy()
    if train.empty or test.empty:
        raise ValueError(
            f"OOS split produced an empty dataset: train_rows={len(train)}, test_rows={len(test)}"
        )
    return {"train": train, "test_oos": test, "excluded": excluded}


def _rate_source(cfg: dict) -> str:
    summary = (
        cfg.get("rate_summary")
        or ((cfg.get("option_quality") or {}).get("rate_summary"))
        or {}
    )
    requested = str(
        cfg.get("rf_rate_source")
        or ((cfg.get("performance") or {}).get("rf_rate_source"))
        or "constant"
    ).strip().lower()
    if cfg.get("rf_rate") is not None and requested in {"constant", "configured", "scalar", ""}:
        return "explicit_constant"
    return str(summary.get("source_used") or requested or "unknown")


def _build_source_frame(prepared_df: pd.DataFrame, cfg: dict) -> tuple[pd.DataFrame, dict]:
    built = _option_export.build_option_chain_greeks(prepared_df, cfg)
    frame = built["frame"].copy().reset_index(drop=True)
    metadata = built.get("metadata_frame")
    if metadata is None:
        metadata = pd.DataFrame(index=frame.index)
    metadata = metadata.reset_index(drop=True)
    if len(metadata) != len(frame):
        raise ValueError("canonical option export metadata is not aligned with Greek rows")

    for column in (
        "available_at",
        "label_end_time",
        "exchange",
        "underlying_root",
        "option_root",
        "equivalent_option_root_cme",
        "risk_free_rate",
    ):
        if column in metadata.columns:
            frame[column] = metadata[column]
    frame["risk_free_rate_source"] = _rate_source(cfg)

    preferred = [
        "trade_date", "available_at", "label_end_time", "exchange",
        "underlying_root", "option_root", "equivalent_option_root_cme",
        "risk_free_rate", "risk_free_rate_source",
    ]
    order = [column for column in preferred if column in frame.columns]
    order.extend(column for column in frame.columns if column not in order)
    return frame.loc[:, order], built


def build_oos_context(prepared_df: pd.DataFrame, cfg: dict) -> OOSContext:
    """Build canonical Greek rows and freeze their final OOS date boundary."""
    source, built = _build_source_frame(prepared_df, cfg)
    if source.empty:
        raise ValueError("OOS export has no clean option rows after the canonical release gate")
    plan = build_split_plan(source, cfg, date_col="trade_date")
    return OOSContext(
        source_frame=source,
        plan=plan,
        n_input_option_rows=int(built["n_input_option_rows"]),
        n_excluded_option_rows=int(built["n_excluded"]),
        root_provenance=dict(built.get("root_provenance") or {}),
    )


def training_frame(prepared_df: pd.DataFrame, context: OOSContext, *, date_col: str = "as_of_date") -> pd.DataFrame:
    """Return only Train rows for walk-forward folds, tuning, and metrics."""
    return apply_split_plan(prepared_df, context.plan, date_col=date_col)["train"]


def _stamp_roles(parts: dict[str, pd.DataFrame]) -> tuple[pd.DataFrame, pd.DataFrame]:
    train = parts["train"].copy()
    test = parts["test_oos"].copy()
    train.insert(3 if len(train.columns) >= 3 else len(train.columns), "split_role", TRAIN_ROLE)
    test.insert(3 if len(test.columns) >= 3 else len(test.columns), "split_role", TEST_ROLE)
    train.insert(4 if len(train.columns) >= 4 else len(train.columns), "oos_locked", False)
    test.insert(4 if len(test.columns) >= 4 else len(test.columns), "oos_locked", True)
    sort_cols = [column for column in ("trade_date", "option_symbol") if column in train.columns]
    if sort_cols:
        train = train.sort_values(sort_cols, kind="stable").reset_index(drop=True)
        test = test.sort_values(sort_cols, kind="stable").reset_index(drop=True)
    return train, test


def _finite_column(frame: pd.DataFrame, column: str) -> bool:
    if column not in frame.columns or frame.empty:
        return False
    values = pd.to_numeric(frame[column], errors="coerce")
    return bool(values.notna().all() and np.isfinite(values).all())


def _gate(status: bool, actual, expected, note: str) -> dict:
    return {
        "status": "pass" if status else "fail",
        "actual": actual,
        "expected": expected,
        "note": note,
    }


def _integrity_checks(train: pd.DataFrame, test: pd.DataFrame, plan: OOSSplitPlan, cfg: dict) -> dict:
    train_dates = sorted(str(value) for value in train["trade_date"].unique())
    test_dates = sorted(str(value) for value in test["trade_date"].unique())
    overlap = sorted(set(train_dates) & set(test_dates))
    model = str(cfg.get("pricing_model", (cfg.get("pricing") or {}).get("model", "black76")))
    model = _pricing_models.canonical_model_name(model)
    expected_method = _pricing_models.default_greek_method(model)
    methods = sorted(str(value) for value in pd.concat([train["greek_method"], test["greek_method"]]).unique())
    models = sorted(str(value) for value in pd.concat([train["pricing_model"], test["pricing_model"]]).unique())

    all_rows = pd.concat([train, test], ignore_index=True)
    expected_rate = cfg.get("rf_rate")
    rate_ok = _finite_column(all_rows, "risk_free_rate")
    if expected_rate is not None and rate_ok:
        rate_ok = bool(np.allclose(
            pd.to_numeric(all_rows["risk_free_rate"], errors="coerce"),
            float(expected_rate),
            rtol=0.0,
            atol=1e-15,
        ))

    exp = _option_export.export_config(cfg)
    underlying_roots = sorted(str(value) for value in all_rows["underlying_root"].dropna().unique())
    option_roots = sorted(str(value) for value in all_rows["option_root"].dropna().unique())
    greek_finite = all(
        _finite_column(all_rows, greek) for greek in ("delta", "gamma", "vega", "theta", "rho")
    )

    checks = {
        "date_overlap": _gate(not overlap, overlap, [], "Train and locked OOS dates are disjoint"),
        "chronology": _gate(
            max(train_dates) < min(test_dates),
            {"train_end": max(train_dates), "test_start": min(test_dates)},
            "train_end < test_start",
            "Chronological-tail holdout",
        ),
        "test_locked": _gate(
            bool(test["oos_locked"].eq(True).all() and test["split_role"].eq(TEST_ROLE).all()),
            sorted(test["split_role"].unique().tolist()),
            [TEST_ROLE],
            "Test rows cannot enter fitting/tuning",
        ),
        "pricing_model": _gate(models == [model], models, [model], "One canonical pricing model"),
        "greek_method": _gate(
            methods == [expected_method], methods, [expected_method],
            "Greeks use the selected model's registered method",
        ),
        "greeks_finite": _gate(greek_finite, greek_finite, True, "All five Greeks are finite"),
        "risk_free_rate": _gate(
            rate_ok,
            sorted(float(value) for value in pd.to_numeric(all_rows["risk_free_rate"]).unique()),
            float(expected_rate) if expected_rate is not None else "finite row-level rates",
            "Rate used by pricing is exported explicitly",
        ),
        "underlying_root": _gate(
            underlying_roots == [str(exp["underlying_root"])],
            underlying_roots,
            [str(exp["underlying_root"])],
            "Source-native underlying identity",
        ),
        "option_root": _gate(
            option_roots == [str(exp["option_root"])],
            option_roots,
            [str(exp["option_root"])],
            "Source-native option identity",
        ),
    }
    failed = [name for name, result in checks.items() if result["status"] != "pass"]
    if failed:
        raise ValueError("OOS integrity gate failed: " + ", ".join(failed))
    return checks


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_frame(frame: pd.DataFrame, path: Path, output_format: str) -> None:
    if output_format == "parquet":
        frame.to_parquet(path, index=False)
    else:
        frame.to_csv(path, index=False)


def write_oos_export(
    context: OOSContext,
    cfg: dict,
    readiness: Optional[dict],
    run_dir,
) -> dict:
    """Write exactly two primary datasets plus a content-pinned split manifest."""
    gate = (readiness or {}).get("status", "not_checked")
    if gate == "blocked":
        return {
            "status": "blocked",
            "reason": "option-market readiness is blocked; locked OOS export withheld",
            "readiness_reasons": (readiness or {}).get("reasons", []),
        }

    spec = oos_config(cfg)
    parts = apply_split_plan(context.source_frame, context.plan, date_col="trade_date")
    train, test = _stamp_roles(parts)
    checks = _integrity_checks(train, test, context.plan, cfg)

    out_dir = Path(run_dir) / "exports" / "oos"
    out_dir.mkdir(parents=True, exist_ok=True)
    suffix = ".parquet" if spec["output_format"] == "parquet" else ".csv"
    train_path = out_dir / f"train{suffix}"
    test_path = out_dir / f"test_oos{suffix}"
    _write_frame(train, train_path, spec["output_format"])
    _write_frame(test, test_path, spec["output_format"])

    train_dates = sorted(str(value) for value in train["trade_date"].unique())
    test_dates = sorted(str(value) for value in test["trade_date"].unique())
    exported_dates = len(train_dates) + len(test_dates)
    exported_rows = len(train) + len(test)
    exp = _option_export.export_config(cfg)
    model = str(train["pricing_model"].iloc[0])
    greek_method = str(train["greek_method"].iloc[0])
    rates = sorted(float(value) for value in pd.to_numeric(
        pd.concat([train["risk_free_rate"], test["risk_free_rate"]]), errors="coerce"
    ).dropna().unique())
    equivalent_root = exp.get("equivalent_option_root_cme")

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "status": gate,
        "split_method": "chronological_tail_holdout",
        "oos_locked": True,
        "ratios": {
            "target_train": 1.0 - context.plan.target_test_ratio,
            "target_test_oos": context.plan.target_test_ratio,
            "actual_train_dates": len(train_dates) / exported_dates,
            "actual_test_oos_dates": len(test_dates) / exported_dates,
            "actual_train_rows": len(train) / exported_rows,
            "actual_test_oos_rows": len(test) / exported_rows,
        },
        "decision_dates": {
            "train": train_dates,
            "purge": list(context.plan.purge_dates),
            "label_overlap_purge": list(context.plan.label_purged_dates),
            "embargo": list(context.plan.embargo_dates),
            "test_oos": test_dates,
        },
        "boundaries": {
            "train_start": train_dates[0],
            "train_end": train_dates[-1],
            "test_start": test_dates[0],
            "test_end": test_dates[-1],
        },
        "rows": {
            "input_option_rows": context.n_input_option_rows,
            "canonical_excluded_rows": context.n_excluded_option_rows,
            "train": len(train),
            "test_oos": len(test),
            "split_excluded": len(parts["excluded"]),
        },
        "leakage_controls": {
            "date_grain": "decision_date",
            "label_end_col": context.plan.label_end_col,
            "purge_bars": spec["purge_bars"],
            "embargo_bars": spec["embargo_bars"],
            "inner_validation_scope": TRAIN_ROLE,
            "test_role": TEST_ROLE,
        },
        "rate_policy": {
            "source": _rate_source(cfg),
            "values": rates,
            "convention": "continuously_compounded_act365",
            "fallback_rows": int(
                (((cfg.get("option_quality") or {}).get("rate_summary") or {}).get("fallback_rows", 0))
            ),
        },
        "pricing": {
            "model": model,
            "greek_method": greek_method,
            "greeks": ["delta", "gamma", "vega", "theta", "rho"],
        },
        "product_identity": {
            "exchange": exp["exchange"],
            "underlying_root": exp["underlying_root"],
            "option_root": exp["option_root"],
            "equivalent_option_root_cme": equivalent_root,
            "root_provenance": context.root_provenance,
        },
        "checks": checks,
        "files": {
            "train": {
                "path": train_path.name,
                "format": spec["output_format"],
                "rows": len(train),
                "sha256": _sha256(train_path),
            },
            "test_oos": {
                "path": test_path.name,
                "format": spec["output_format"],
                "rows": len(test),
                "sha256": _sha256(test_path),
            },
        },
    }
    manifest_path = out_dir / "split_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, default=str), encoding="utf-8")

    return {
        "status": gate,
        "train": str(train_path),
        "test_oos": str(test_path),
        "split_manifest": str(manifest_path),
        "format": spec["output_format"],
        "train_rows": len(train),
        "test_oos_rows": len(test),
        "train_dates": len(train_dates),
        "test_oos_dates": len(test_dates),
        "target_test_ratio": context.plan.target_test_ratio,
        "actual_test_ratio": len(test_dates) / exported_dates,
        "oos_locked": True,
        "pricing_model": model,
        "greek_method": greek_method,
    }
