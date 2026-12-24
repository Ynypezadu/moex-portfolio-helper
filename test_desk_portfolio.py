"""Короткие тесты на исправления C05, C06, C07, C09 (шорты, оферты, частичная оценка, Bybit)."""
from __future__ import annotations

import hashlib
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import app
import bybit_balance
import db
import offers
import shorts


@pytest.fixture(autouse=True)
def _iso_db(tmp_path, monkeypatch):
    path = tmp_path / "desk_portfolio.db"
    monkeypatch.setattr(db, "DB_PATH", path)
    db.init_db(path)
    return path


def test_c05_report_entry_updates_and_resets_live_price():
    t1 = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
    shorts.sync_report_shorts(
        [{"isin": "RU000A0JR4A1", "name": "Test", "quantity": 10, "entry_price": 95.0, "report_price": 94.0}],
        report_date="2026-12-10",
        now=t1,
    )
    shorts.sync_report_shorts(
        [{"isin": "RU000A0JR4A1", "name": "Test", "quantity": 10, "entry_price": 80.0, "report_price": 75.0}],
        report_date="2026-12-11",
        now=t2,
    )
    pos = shorts.overview(now=t2)["positions"][0]
    assert pos["entry_price"] == 80.0
    assert pos["report_price"] == 75.0
    assert pos["price_now"] == 75.0
    assert pos["entry_source"] == "report"
    assert pos["entry_updated_at"] == t2.isoformat(timespec="seconds")
    assert pos["price_source"] == "report"
    assert pos["entry_needs_review"] is False


def test_c05_manual_entry_mismatch_increase_and_reopen():
    t1 = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
    t3 = datetime(2026, 12, 12, 14, 0, tzinfo=timezone.utc)
    shorts.sync_report_shorts(
        [{"isin": "RU000A0JR4A1", "name": "Test", "quantity": 10, "entry_price": 95.0, "report_price": 94.0}],
        report_date="2026-12-10",
        now=t1,
    )
    assert db.set_short_entry("RU000A0JR4A1", 95.0)
    shorts.record_manual_entry("RU000A0JR4A1", 95.0, now=t1)

    shorts.sync_report_shorts(
        [{"isin": "RU000A0JR4A1", "name": "Test", "quantity": 15, "entry_price": 80.0, "report_price": 75.0}],
        report_date="2026-12-11",
        now=t2,
    )
    ov2 = shorts.overview(now=t2)
    pos2 = ov2["positions"][0]
    assert pos2["entry_price"] == 95.0
    assert pos2["price_now"] == 75.0
    assert pos2["entry_source"] == "manual"
    assert pos2["report_entry_price"] == 80.0
    assert pos2["entry_mismatch"] is True
    assert pos2["qty_changed"] is True
    assert pos2["qty_change_kind"] == "increased"
    assert pos2["entry_needs_review"] is True
    assert ov2["has_entry_warnings"] is True

    trades = [
        {"isin": "RU000A0JR4A1", "side": "buy", "quantity": 15, "datetime": "2026-12-12T10:00:00"},
        {"isin": "RU000A0JR4A1", "side": "sell", "quantity": 12, "datetime": "2026-12-12T12:00:00"},
    ]
    shorts.sync_report_shorts(
        [{"isin": "RU000A0JR4A1", "name": "Test", "quantity": 12, "entry_price": 70.0, "report_price": 68.0}],
        report_date="2026-12-12",
        trades=trades,
        now=t3,
    )
    pos3 = shorts.overview(now=t3)["positions"][0]
    assert pos3["reopened"] is True
    assert pos3["entry_price"] == 70.0
    assert pos3["entry_source"] == "report"
    assert pos3["entry_needs_review"] is True
    assert not pos3["manual_entry"]


def test_c05_refresh_marks_live_failure_and_skips_stale_alert(monkeypatch):
    t1 = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)
    shorts.sync_report_shorts(
        [{"isin": "RU000A0JR4A1", "name": "Test", "quantity": 10, "entry_price": 80.0, "report_price": 95.0}],
        report_date="2026-12-10",
        now=t1,
    )
    tg_calls: list[tuple] = []
    monkeypatch.setattr(shorts, "get_market_data", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("moex down")))
    monkeypatch.setattr(shorts, "send_telegram_text", lambda *a, **k: tg_calls.append(a) or True)

    assert shorts.refresh(now=t2) == 0
    assert tg_calls == []
    ov = shorts.overview(now=t2)
    pos = ov["positions"][0]
    assert ov["has_stale_prices"] is True
    assert pos["live_failed"] is True
    assert pos["price_stale"] is True


def test_c06_offer_order_independent_and_accounts_split(monkeypatch):
    today = date(2026, 12, 14)
    monkeypatch.setattr(offers.cu, "today_msk", lambda: today)
    row_bs = {
        "account_id": "bs1", "account_type": "broker", "account_label": "БС",
        "isin": "RU000A10TEST", "sec_type": "bond", "name": "Обл Тест",
        "quantity": 10, "offer_date": "2026-12-29", "live_price": 99.5,
    }
    row_iis = {
        "account_id": "iis1", "account_type": "iis3", "account_label": "ИИС-3",
        "isin": "RU000A10TEST", "sec_type": "bond", "name": "Обл Тест",
        "quantity": 5, "offer_date": None, "live_price": 100.0,
    }
    p1 = offers.offer_positions([row_bs, row_iis])
    p2 = offers.offer_positions([row_iis, row_bs])
    assert p1 == p2 == {"RU000A10TEST": date(2026, 12, 29)}
    assert offers.offer_conflicts([row_iis, row_bs]) == []

    rec = offers._reconcile_issues([row_iis, row_bs])["RU000A10TEST"]
    assert rec["item"]["quantity"] == 15
    card = offers.advise(rec["item"], {"kind": "put", "new_rate": None}, None)
    assert "По счетам: БС — 10 шт., ИИС-3 — 5 шт. (всего 15 шт.)." in card["reason"]
    assert offers.offer_card_status({**card, "created_at": "2026-12-14T10:00:00"}, p2, today) == "current"


def test_c06_offer_date_conflict_card_and_status(monkeypatch):
    today = date(2026, 12, 14)
    monkeypatch.setattr(offers.cu, "today_msk", lambda: today)
    row_bs = {
        "account_id": "bs1", "account_type": "broker", "account_label": "БС",
        "isin": "RU000A10CONF", "sec_type": "bond", "name": "Обл Конфликт",
        "quantity": 10, "offer_date": "2026-12-29", "live_price": 99.0,
    }
    row_iis = {
        "account_id": "iis1", "account_type": "iis3", "account_label": "ИИС-3",
        "isin": "RU000A10CONF", "sec_type": "bond", "name": "Обл Конфликт",
        "quantity": 7, "offer_date": "2027-01-10", "live_price": 99.5,
    }
    conflicts = offers.offer_conflicts([row_iis, row_bs])
    assert len(conflicts) == 1
    assert conflicts[0]["dates"] == ["2026-12-29", "2027-01-10"]
    assert offers.offer_positions([row_iis, row_bs]) == {"RU000A10CONF": None}

    assert offers.run_offer_advisor([row_iis, row_bs]) == 1
    cards = [c for c in db.get_visible_cards() if c.get("isin") == "RU000A10CONF"]
    assert len(cards) == 1
    assert cards[0]["action"] == offers.STAGE_CONFLICT
    assert "БС — 10 шт." in cards[0]["reason"] and "ИИС-3 — 7 шт." in cards[0]["reason"]
    assert offers.offer_card_status(cards[0], {"RU000A10CONF": None}, today, conflicts={"RU000A10CONF"}) == "current"
    old_card = {"isin": "RU000A10CONF", "action": offers.STAGE_WAIT, "horizon": "до 29.12", "created_at": "2026-12-14T09:00:00"}
    assert offers.offer_card_status(old_card, {"RU000A10CONF": None}, today, conflicts={"RU000A10CONF"}) == "stale"


def test_c07_partial_merged_rows_and_portfolio_coverage():
    db.save_portfolio(
        [
            {
                "isin": "RU000A10FX01", "name": "FX Bond", "sec_type": "eurobond",
                "quantity": 10, "currency": "USD", "faceunit": "USD", "nominal": 1000.0, "value_rub": 950_000.0,
            },
            {
                "isin": "RU000A10FX01", "name": "FX Bond", "sec_type": "eurobond",
                "quantity": 20, "currency": "USD", "faceunit": "USD", "nominal": 1000.0, "value_rub": None,
            },
            {
                "isin": "RU000A10OK01", "name": "RUB Bond", "sec_type": "bond",
                "quantity": 10, "currency": "RUB", "faceunit": "RUB", "nominal": 1000.0,
                "report_price": 100.0, "value_rub": 10_000.0, "ytm": 18.0,
            },
        ],
        account_id="bs1",
    )
    portfolio = db.get_portfolio(account_id="bs1")
    fx = next(p for p in portfolio if p["isin"] == "RU000A10FX01")
    assert fx["quantity"] == 30
    assert fx["value_rub"] is None
    assert app._is_unvalued_position(fx, 0.0) is True

    summary = app._portfolio_summary(
        portfolio,
        value_fn=lambda p: 10_000.0 if p["isin"] == "RU000A10OK01" else 0.0,
    )
    assert summary["valuation_complete"] is False
    assert summary["valued_count"] == 1
    assert summary["unvalued_count"] == 1
    assert summary["valuation_coverage_pct"] == 50.0
    assert summary["unvalued_isins"] == ["RU000A10FX01"]
    assert summary["exact_total_rub"] is None
    assert summary["bond_pct"] is None
    assert summary["annual_yield_pct"] is None
    assert summary["yield_coverage"] == 0.0
    assert summary["yield_coverage_complete"] is False


def test_c09_bybit_age_and_partial_update(monkeypatch):
    ekb = ZoneInfo("Asia/Yekaterinburg")
    now = datetime(2026, 12, 14, 15, 0, tzinfo=ekb)
    monkeypatch.setenv("BYBIT_BALANCE_ENABLED", "1")
    monkeypatch.setenv("BYBIT_API_KEY", "test_key")
    monkeypatch.setenv("BYBIT_SECRET", "test_secret")
    key_hash = hashlib.sha256(b"test_key").hexdigest()

    db.set_state(
        "bybit_balance",
        {
            "key_hash": key_hash,
            "amount": "500",
            "failed": False,
            "checked_at": (now - timedelta(hours=2)).isoformat(),
            "funding": {
                "failed": True,
                "checked_at": (now - timedelta(hours=30)).isoformat(),
                "balances": [{"currency": "USD", "amount": "15"}],
            },
        },
    )
    v = bybit_balance.site_view(now=now)
    assert v["fresh"] is True and v["stale"] is False and v["age_hours"] == 2.0
    assert v["funding_failed"] is True and v["funding_stale"] is True and v["funding_age_hours"] == 30.0
    assert v["partial_update"] is True

    db.set_state(
        "bybit_balance",
        {
            "key_hash": key_hash,
            "amount": "500",
            "failed": True,
            "checked_at": (now - timedelta(hours=36)).isoformat(),
            "funding": {
                "failed": False,
                "checked_at": (now - timedelta(hours=1)).isoformat(),
                "balances": [],
            },
        },
    )
    v2 = bybit_balance.site_view(now=now)
    assert v2["fresh"] is False and v2["stale"] is True and v2["age_hours"] == 36.0
    assert v2["funding_stale"] is False and v2["partial_update"] is True


def test_c09_crypto_core_stale_fx_and_bybit_failure(monkeypatch):
    now = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
    fresh_view = {
        "amount": "200", "failed": False, "stale": False, "age_hours": 1.0,
        "checked_at": (now - timedelta(hours=1)).isoformat(), "checked_label": "14.12 14:00",
        "funding_failed": False, "funding_stale": False, "funding_age_hours": 1.0,
        "funding_label": "14.12 14:00", "partial_update": False,
    }

    monkeypatch.setattr(app.moex_client, "cached_fx_rate", lambda c: 100.0 if c == "USD" else None)
    monkeypatch.setattr(app.moex_client, "stale_fx_rate", lambda c: None)
    core_ok = app._build_crypto_core(fresh_view, 1_000_000.0, now=now)
    assert core_ok["data_incomplete"] is False and core_ok["fx_source"] == "fresh"
    assert core_ok["fact"] == 2.0 and core_ok["gap_rub"] > 0

    monkeypatch.setattr(app.moex_client, "cached_fx_rate", lambda c: None)
    monkeypatch.setattr(app.moex_client, "stale_fx_rate", lambda c: 100.0 if c == "USD" else None)
    monkeypatch.setattr(app.moex_client, "stale_fx_note", lambda c: "курс от 10.12", raising=False)
    core_fx = app._build_crypto_core(fresh_view, 1_000_000.0, now=now)
    assert core_fx["fx_stale"] is True and core_fx["fx_source"] == "stale" and core_fx["fx_note"] == "курс от 10.12"
    assert core_fx["data_incomplete"] is True and core_fx["is_estimate"] is True
    assert core_fx["fact"] == 2.0 and core_fx["gap_rub"] is None

    monkeypatch.setattr(app.moex_client, "cached_fx_rate", lambda c: 100.0 if c == "USD" else None)
    failed_view = {**fresh_view, "failed": True, "stale": True, "age_hours": 36.0, "partial_update": True}
    core_bb = app._build_crypto_core(failed_view, 1_000_000.0, now=now)
    assert core_bb["bybit_failed"] is True and core_bb["bybit_stale"] is True and core_bb["bybit_age_hours"] == 36.0
    assert core_bb["partial_update"] is True and core_bb["data_incomplete"] is True
    assert core_bb["fact"] == 2.0 and core_bb["gap_rub"] is None

    monkeypatch.setattr(app.moex_client, "cached_fx_rate", lambda c: None)
    monkeypatch.setattr(app.moex_client, "stale_fx_rate", lambda c: None)
    core_no_fx = app._build_crypto_core(fresh_view, 1_000_000.0, now=now)
    assert core_no_fx["fx_source"] == "missing" and core_no_fx["data_incomplete"] is True
    assert core_no_fx["fact"] is None and core_no_fx["value_rub"] is None and core_no_fx["gap_rub"] is None
