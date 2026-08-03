"""Final chronological OOS Train/Test export and lock semantics."""

from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from core import final_oos
from core.greeks import single_leg_greeks
from core.pricing import price


_DATES = pd.to_datetime([
    "2024-09-02", "2024-09-03", "2024-09-04", "2024-09-05",
    "2024-09-06", "2024-09-09", "2024-09-10", "2024-09-11",
    "2024-09-12", "2024-09-13", "2024-09-16",
])


def _cfg(output_format="csv"):
    return {
        "family": "futures_options",
        "pricing_model": "black76_baw",
        "rf_rate": 0.0,
        "rf_rate_source": "constant",
        "exchange_tz": "Europe/London",
        "exchange_calendar": "ICE",
        "settlement_release_time": "19:30",
        "symbol": {"product_id": 425, "contract_root": "T", "hub": "WTI"},
        "export": {
            "product": "WTI",
            "underlying_root": "T",
            "option_root": "T",
            "exchange": "ICE",
            "currency": "USD",
            "price_unit": "USD_per_barrel",
            "contract_unit": "1000_barrels",
            "price_tick": 0.01,
            "equivalent_option_root_cme": "LO",
        },
        "option_quality": {
            "rate_summary": {
                "source_used": "configured_rf_rate",
                "configured_rate": 0.0,
                "configured_rows": len(_DATES) * 4,
                "fallback_rows": 0,
            },
        },
        "oos": {
            "enabled": True,
            "test_ratio": 0.30,
            "purge_bars": 0,
            "embargo_bars": 1,
            "output_format": output_format,
        },
    }


def _prepared_frame():
    rows = []
    expiry = pd.Timestamp("2024-10-17")
    for offset, trade_date in enumerate(_DATES):
        forward = 70.0 + (offset * 0.20)
        dte = int((expiry - trade_date).days)
        T = dte / 365.0
        for strike in (68.0, 72.0):
            for right in ("C", "P"):
                premium = price("black76_baw", forward, strike, T, 0.0, 0.30, right)
                rows.append({
                    "as_of_date": trade_date,
                    "available_at": trade_date + pd.Timedelta(hours=19, minutes=30),
                    "label_end_time": trade_date + pd.Timedelta(days=1, hours=19, minutes=30),
                    "instrument_type": "option",
                    "product_id": 425,
                    "hub": "WTI",
                    "contract_root": "T",
                    "source_option_root": "T",
                    "underlying_root": "T",
                    "equivalent_option_root_cme": "LO",
                    "delivery_month": pd.Timestamp("2024-11-01"),
                    "expiry": expiry,
                    "right": right,
                    "strike": strike,
                    "price": premium,
                    "option_price": premium,
                    "underlying_price": forward,
                    "iv": 0.30,
                    "T": T,
                    "dte_days": dte,
                    "r": 0.0,
                    "product_family": "futures_options",
                    "option_underlying_type": "future",
                    "exercise_style": "american",
                    "pricing_model_target": "black76_baw",
                    "pricing_model_source": "explicit",
                    "pricing_model_contract_match": True,
                    "pricing_model_contract_reason": "match",
                    "is_model_approximation": True,
                    "pricing_domain_valid": True,
                    "_premium_quality_flag": False,
                    "_delta_quality_flag": False,
                    "_pcp_flag": False,
                    "_underlying_map_flag": False,
                })
    return pd.DataFrame(rows)


def test_chronological_ratio_and_embargo_are_date_grain():
    context = final_oos.build_oos_context(_prepared_frame(), _cfg())
    plan = context.plan

    assert list(plan.train_dates) == [
        "2024-09-02", "2024-09-03", "2024-09-04", "2024-09-05",
        "2024-09-06", "2024-09-09", "2024-09-10",
    ]
    assert list(plan.embargo_dates) == ["2024-09-11"]
    assert list(plan.test_dates) == ["2024-09-12", "2024-09-13", "2024-09-16"]

    parts = final_oos.apply_split_plan(context.source_frame, plan)
    assert len(parts["train"]) == 28
    assert len(parts["test_oos"]) == 12
    assert len(parts["excluded"]) == 4


def test_locked_test_is_removed_before_walk_forward_analysis():
    prepared = _prepared_frame()
    context = final_oos.build_oos_context(prepared, _cfg())
    analysis = final_oos.training_frame(prepared, context)

    analysis_dates = set(analysis["as_of_date"].dt.strftime("%Y-%m-%d"))
    assert analysis_dates == set(context.plan.train_dates)
    assert analysis_dates.isdisjoint(context.plan.test_dates)
    assert analysis_dates.isdisjoint(context.plan.embargo_dates)


def test_writer_exports_baw_numerical_greeks_r_zero_and_ice_identity(tmp_path):
    cfg = _cfg("csv")
    context = final_oos.build_oos_context(_prepared_frame(), cfg)
    result = final_oos.write_oos_export(context, cfg, {"status": "ready"}, tmp_path)

    train = pd.read_csv(result["train"])
    test = pd.read_csv(result["test_oos"])
    manifest = json.loads((tmp_path / "exports" / "oos" / "split_manifest.json").read_text())

    assert len(train) == 28
    assert len(test) == 12
    assert train["split_role"].eq(final_oos.TRAIN_ROLE).all()
    assert test["split_role"].eq(final_oos.TEST_ROLE).all()
    assert not train["oos_locked"].all()
    assert test["oos_locked"].all()
    assert np.allclose(pd.concat([train["risk_free_rate"], test["risk_free_rate"]]), 0.0)
    assert set(pd.concat([train["pricing_model"], test["pricing_model"]])) == {"black76_baw"}
    assert set(pd.concat([train["greek_method"], test["greek_method"]])) == {"numerical_bump"}
    assert set(pd.concat([train["exchange"], test["exchange"]])) == {"ICE"}
    assert set(pd.concat([train["underlying_root"], test["underlying_root"]])) == {"T"}
    assert set(pd.concat([train["option_root"], test["option_root"]])) == {"T"}
    assert set(pd.concat([
        train["equivalent_option_root_cme"], test["equivalent_option_root_cme"]
    ])) == {"LO"}

    first = train.iloc[0]
    expected = single_leg_greeks(
        "black76_baw",
        float(first["underlying_settlement_price"]),
        float(first["strike_price"]),
        float(first["dte_days"]) / 365.0,
        0.0,
        float(first["implied_volatility"]),
        "C" if first["option_type"] == "call" else "P",
    )
    for greek in ("delta", "gamma", "vega", "theta", "rho"):
        assert float(first[greek]) == pytest.approx(expected[greek], abs=1e-7)

    assert manifest["ratios"]["actual_test_oos_dates"] == pytest.approx(0.30)
    assert manifest["rate_policy"]["values"] == [0.0]
    assert manifest["pricing"] == {
        "model": "black76_baw",
        "greek_method": "numerical_bump",
        "greeks": ["delta", "gamma", "vega", "theta", "rho"],
    }
    assert all(check["status"] == "pass" for check in manifest["checks"].values())
    assert len(manifest["files"]["train"]["sha256"]) == 64
    assert len(manifest["files"]["test_oos"]["sha256"]) == 64


def test_label_overlap_purges_whole_train_decision_date():
    frame = pd.DataFrame({
        "trade_date": ["2024-01-01", "2024-01-02", "2024-01-03", "2024-01-04"] * 2,
        "label_end_time": [
            "2024-01-02", "2024-01-04", "2024-01-03", "2024-01-05",
        ] * 2,
    })
    cfg = {"oos": {"enabled": True, "test_ratio": 0.25, "embargo_bars": 0}}

    plan = final_oos.build_split_plan(frame, cfg)

    assert plan.test_dates == ("2024-01-04",)
    assert "2024-01-02" in plan.label_purged_dates
    assert "2024-01-02" not in plan.train_dates


@pytest.mark.parametrize("ratio", [0.0, 1.0, -0.1, 1.1, float("nan")])
def test_invalid_oos_ratio_fails_closed(ratio):
    with pytest.raises(ValueError, match="strictly between 0 and 1"):
        final_oos.oos_config({"oos": {"enabled": True, "test_ratio": ratio}})


def test_blocked_readiness_withholds_both_oos_files(tmp_path):
    cfg = _cfg("csv")
    context = final_oos.build_oos_context(_prepared_frame(), cfg)
    result = final_oos.write_oos_export(
        context, cfg, {"status": "blocked", "reasons": ["synthetic"]}, tmp_path
    )

    assert result["status"] == "blocked"
    assert not (tmp_path / "exports" / "oos" / "train.csv").exists()
    assert not (tmp_path / "exports" / "oos" / "test_oos.csv").exists()


def test_parquet_is_the_default_two_file_format(tmp_path):
    cfg = _cfg("parquet")
    context = final_oos.build_oos_context(_prepared_frame(), cfg)

    result = final_oos.write_oos_export(context, cfg, {"status": "ready"}, tmp_path)

    assert result["train"].endswith("train.parquet")
    assert result["test_oos"].endswith("test_oos.parquet")
    assert len(pd.read_parquet(result["train"])) == 28
    assert len(pd.read_parquet(result["test_oos"])) == 12
