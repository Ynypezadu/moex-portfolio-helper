"""Регрессии T02–T04 для декабрьского налогового плана."""
from datetime import date, datetime

import pytest

import tax_december as td


REPORT = {
    "period_end": "2026-12-08",
    "taxable_base_rub": 50_000,
    "tax_accrued_rub": 6_500,
}
POSITION = {
    "isin": "RU000BOND",
    "secid": "BOND",
    "sec_type": "bond",
    "account_id": "broker1",
    "quantity": 100,
    "value_rub": 10_000,
    "loss_rub": 10_000,
    "pct": -50,
}
NOW = datetime(2026, 12, 10, 15, 0)


@pytest.fixture
def state(monkeypatch):
    state = {}

    def update_state(key, change, default=None):
        value, changed = change(state.get(key, default))
        if changed:
            state[key] = value

    monkeypatch.setattr(td.db, "update_state", update_state)
    return state


def test_rounding_to_one_paper_recalculates_threshold():
    report = {**REPORT, "taxable_base_rub": 1_000, "tax_accrued_rub": 130}
    position = {**POSITION, "quantity": 1, "value_rub": 500_000, "loss_rub": 100_000}
    assert td.build_action_plan(report, [position])["items"] == []


def test_rounding_to_full_lots_uses_actual_turnover():
    report = {**REPORT, "taxable_base_rub": 1_100, "tax_accrued_rub": 143}
    row, = td.build_action_plan(report, [{**POSITION, "lot_size": 10}])["items"]
    assert row["sell_qty"] == 20
    assert row["fee_rub"] == pytest.approx(4.0)
    assert row["executed_loss_rub"] == 2_000
    assert row["applied_loss_rub"] == 1_100


def test_rounded_quantity_never_exceeds_full_lots_held():
    row, = td.build_action_plan(REPORT, [{**POSITION, "quantity": 12, "lot_size": 10}])["items"]
    assert row["sell_qty"] == 10
    assert row["applied_loss_rub"] == pytest.approx(8_333.33)


def test_confirmed_loss_survives_without_candidate_and_other_account_is_independent(state, monkeypatch):
    row, = td.build_action_plan(REPORT, [POSITION])["items"]
    monkeypatch.setattr(td, "panel", lambda today: {"plan": {"items": [row]}})
    done = td.mark_wash_done(2026, row["key"], now=NOW)["done_wash"]
    assert td.build_action_plan(REPORT, [], done_wash=done)["tax_after_rub"] == 5_200

    changed = {**POSITION, "loss_rub": 1_000, "pct": -80}
    other = {**POSITION, "account_id": "broker2"}
    plan = td.build_action_plan(REPORT, [changed, other], done_wash=done)
    assert len(plan["done_items"]) == 1
    assert plan["done_applied_loss_rub"] == 10_000
    assert [row["account_id"] for row in plan["items"]] == ["broker2"]

    fresh = {**REPORT, "period_end": NOW.date().isoformat()}
    assert td.build_action_plan(fresh, [], done_wash=done)["tax_after_rub"] == 6_500


def test_legacy_record_is_clamped_and_counted_once():
    done = {"RU000BOND": {"loss_rub": 49_000, "applied_loss_rub": 49_000, "done_at": NOW.isoformat()}}
    other = {**POSITION, "account_id": "broker2"}
    plan = td.build_action_plan(REPORT, [POSITION, other], done_wash=done)
    assert plan["done_applied_loss_rub"] == 10_000
    assert len(plan["done_items"]) == 1
    assert len(plan["items"]) == 1


@pytest.mark.parametrize(("loss", "applied", "expected"), [(10, None, 10), (10, 0, 0), (0, 10, 0)])
def test_missing_applied_amount_differs_from_zero(state, loss, applied, expected):
    result = td.mark_wash_done(2026, "BOND", loss_rub=loss, applied_loss_rub=applied, now=NOW)
    assert result["done_wash"]["BOND"]["applied_loss_rub"] == expected


@pytest.mark.parametrize("value", ["не число", float("inf"), float("nan"), -1, True])
def test_bad_amount_rejected_before_writing(state, value):
    with pytest.raises(ValueError):
        td.mark_wash_done(2026, "BOND", loss_rub=10, applied_loss_rub=value, now=NOW)
    assert state == {}


def test_confirmation_rejects_stale_version_and_retry_preserves_booking(state, monkeypatch):
    old, = td.build_action_plan(REPORT, [POSITION])["items"]
    latest, = td.build_action_plan({**REPORT, "uploaded_at": "2026-12-09"}, [POSITION])["items"]
    monkeypatch.setattr(td, "panel", lambda today: {"plan": {"items": [latest]}})
    with pytest.raises(td.StaleWashPlanError):
        td.mark_wash_done(2026, old["key"], now=NOW)
    result = td.mark_wash_done(2026, latest["key"], applied_loss_rub=0, now=NOW)
    assert result["done_wash"][latest["key"]]["applied_loss_rub"] == 0
    monkeypatch.setattr(td, "panel", lambda today: {"plan": {"items": []}})
    repeated = td.mark_wash_done(2026, latest["key"], now=datetime(2026, 12, 11))
    assert repeated == result


def test_panel_keeps_confirmed_loss_when_snapshot_is_removed(state, monkeypatch):
    row, = td.build_action_plan(REPORT, [POSITION])["items"]
    with monkeypatch.context() as patch:
        patch.setattr(td, "panel", lambda today: {"plan": {"items": [row]}})
        td.mark_wash_done(2026, row["key"], now=NOW)
    state[td.TAX_REPORT_KEY] = {"2026": REPORT}
    monkeypatch.setattr(td.db, "get_state", state.get)
    monkeypatch.setattr(td, "_plan_context", lambda *args, **kwargs: (None, {}, {}, set()))
    plan = td.panel(date(2026, 12, 11))["plan"]
    assert plan["cost_unknown"] is True
    assert plan["tax_after_rub"] == 5_200


def test_exact_lot_is_not_rounded_up_due_to_float_error():
    report = {**REPORT, "taxable_base_rub": 2_800, "tax_accrued_rub": 364}
    row, = td.build_action_plan(report, [POSITION])["items"]
    assert row["sell_qty"] == 28
