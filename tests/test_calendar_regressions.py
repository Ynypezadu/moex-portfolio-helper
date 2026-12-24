from datetime import datetime

import pytest

import app
import moex_client


def _position(isin, quantity=1):
    return {"isin": isin, "sec_type": "bond", "name": isin, "quantity": quantity}


@pytest.fixture
def calendar(monkeypatch):
    class DateTime(datetime):
        day = "2026-07-31"

        @classmethod
        def now(cls, tz=None):
            return cls.fromisoformat(cls.day).replace(tzinfo=tz)

    positions = [_position("A"), _position("B")]
    state = {"calendar_schedule": {"stamp": "old", "months": {"2026-07": [{"pay_date": "2026-07-02", "coupon_rub": 900}]}}}
    failed = set()
    calls = []

    def calculate(items, months):
        isins = [p["isin"] for p in items]
        calls.append(isins)
        return {
            "flows": [
                {"isin": p["isin"], "name": p["name"], "pay_date": p["pay_date"], "coupon_rub": p["quantity"] * 10}
                for p in items
                if p["isin"] not in failed and p.get("pay_date", "")[:7] in months
            ],
            "failed_isins": failed.intersection(isins),
        }

    monkeypatch.setattr(app, "datetime", DateTime)
    monkeypatch.setattr(app.db, "get_portfolio", lambda: positions)
    monkeypatch.setattr(app.db, "get_state", state.get)
    monkeypatch.setattr(app.db, "set_state", state.__setitem__)
    monkeypatch.setattr(app.db, "has_iis3", lambda: False)
    monkeypatch.setattr(app, "calculate_cashflows", calculate)
    return positions, failed, calls, DateTime


def test_partial_retries_only_missing_and_keeps_previous_estimate(calendar):
    positions, failed, calls, clock = calendar
    positions[0]["pay_date"] = "2026-08-03"
    assert app._calendar_payload("2026-08")["complete"]
    clock.day = "2026-08-01"
    failed.add("A")
    partial = app._calendar_payload()
    assert partial["month"] == "2026-08"
    assert partial["coupons"] == 10 and partial["data_date"] == "2026-07-31"
    assert not partial["complete"] and partial["missing_count"] == 1
    assert calls == [["A", "B"], ["A", "B"]]
    failed.clear()
    complete = app._calendar_payload()
    assert complete["complete"] and complete["data_date"] == "2026-08-01"
    assert complete["portfolio_generation"] == partial["portfolio_generation"]
    assert calls[-1] == ["A"]


def test_cold_cache_and_weekend_portfolio_change(calendar):
    positions, failed, calls, _ = calendar
    positions[0]["pay_date"] = "2026-07-02"
    cold = app._calendar_payload(refresh=False)
    assert not cold["complete"] and cold["data_date"] is None and not calls
    assert cold["coupons"] == 0
    original = app._calendar_payload()
    assert original["coupons"] == 10
    positions[0]["quantity"] = 2
    failed.add("A")
    preview = app._calendar_payload(refresh=False)
    assert preview["portfolio_generation"] != original["portfolio_generation"]
    assert preview["coupons"] == 0 and not preview["complete"]
    assert app._calendar_payload()["coupons"] == 0
    assert calls[-1] == ["A"]
    failed.clear()
    assert app._calendar_payload()["coupons"] == 20
    assert app._calendar_payload("2026-08")["complete"]


def test_missing_iss_table_and_successful_empty_schedule(monkeypatch):
    monkeypatch.setattr(moex_client.time, "sleep", lambda _: None)
    item = _position("A") | {"secid": "A"}
    payload = {"coupons": {"columns": [], "data": []}}
    monkeypatch.setattr(moex_client, "_get_json", lambda *a, **k: payload)
    with moex_client.payment_schedule_scope():
        failed = moex_client.calculate_cashflows([item], {"2026-07"})
        assert failed["failed_isins"] == ["A"]
        payload["amortizations"] = {"columns": [], "data": []}
        complete = moex_client.calculate_cashflows([item], {"2026-07"})
        assert complete["failed_isins"] == [] and complete["flows"] == []
