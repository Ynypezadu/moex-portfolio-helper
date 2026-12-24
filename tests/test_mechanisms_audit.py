"""Регрессионные тесты по итогам большого аудита механизмов (06.12.2026)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

import backup_check
import db
import disclosure_feed as df
import market_regime
import pit_store
import scout
import target_portfolio as tp
import tax_december as td
import trades
import vtb_parser as vp


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "audit.db"
    monkeypatch.setattr(db, "DB_PATH", db_file)
    db.init_db(db_file)
    yield


def test_scout_verify_event_respects_90d_lookback(monkeypatch):
    today = date(2026, 12, 6)
    d30 = (today - timedelta(days=30)).isoformat()
    monkeypatch.setattr(scout, "_page_text", lambda url: "Эмитент получил понижение рейтинга до B-.")
    monkeypatch.setattr(scout, "_call_llm_json", lambda *a, **k: {"published": d30})
    ev = {"date": None, "text": "понижение рейтинга", "url": "https://example.com/news/1"}
    assert scout.verify_event(ev, "Тест", today) == "stale"
    assert scout.verify_event(ev, "Тест", today, lookback_days=scout.ANY_ISSUER_LOOKBACK_DAYS) == "ok"


def test_scout_run_not_blocked_by_detective_issuer_report(monkeypatch):
    # Детектив записал issuer_reports 2 часа назад, но SCOUT_LAST_RUN_KEY пуст → run_scout не должен пропускаться
    db.save_issuer_report("detective_em", ["RU000DET01"], "info", "детектив", [])
    db.save_portfolio([{
        "isin": "RU000SCOUT1", "secid": "RU000SCOUT1", "name": "ТестОблиг 01", "sec_type": "bond",
        "quantity": 10, "currency": "RUB", "live_price": 95.0, "report_price": 95.0, "value_rub": 9500.0,
    }])
    called = []
    monkeypatch.setattr(scout, "_llm_available", lambda *a, **k: True)
    monkeypatch.setattr(scout.llm_usage, "skip_if_budget_exceeded", lambda: False)
    monkeypatch.setattr(scout, "ask_merged", lambda issuer, today, att: called.append(issuer) or {"severity": "none", "summary": "ок", "events": []})
    scout.run_scout()
    assert len(called) == 1
    assert db.get_state(scout.SCOUT_LAST_RUN_KEY) is not None


def test_disclosure_feed_negation_and_non_greedy_parser():
    assert df.tg_kind("Отчёт ПВО", "Случаев неисполнения обязательств не выявлено, просрочка отсутствует.", is_bond=True) is None
    assert df.tg_kind("О неисполнении обязательств", "Эмитент допустил технический дефолт по купону.", is_bond=True) == "неисполнение обязательств"
    assert df.tg_kind("Отчёт", "Случаев неисполнения обязательств не выявлено. Однако дефолт по выпуску 01 допущен.", is_bond=True) == "неисполнение обязательств"

    html = (
        '<div class="messages-subjects">'
        '<div class="date">06.12.2026 10:00:00</div>'
        '<a href="/messages/101/a">Сообщение без даты события</a>'
        'Организация: <b>ООО Первая</b> ИНН организации: <b>7700000001</b>'
        '<div class="date">06.12.2026 11:00:00</div>'
        '<a href="/messages/102/b">Сообщение с датой события</a>'
        'Организация: <b>ООО Вторая</b> ИНН организации: <b>7700000002</b>'
        'Дата события: <b>06.12.2026</b>'
        '</div>'
    )
    rows = df.parse_day(html)
    assert [r["msg_id"] for r in rows] == [101, 102]
    assert rows[0]["event_date"] is None and rows[1]["event_date"] == "06.12.2026"


def test_vtb_validate_items_accounts_for_cash_and_shorts():
    items = [{"name": "ОФЗ 26238", "isin": "SU26238RMFS4", "sec_type": "bond", "currency": "RUB", "value_rub": 600_000.0}]
    # Без cash_rub (40% кэша) старая проверка ругается, а с cash_rub=400_000 всё сходится к 1_000_000
    assert vp.validate_items(items, 1_000_000.0)
    assert vp.validate_items(items, 1_000_000.0, cash_rub=400_000.0) == []


def test_target_portfolio_eqmx_exempt_from_issuer_limit():
    portfolio = [
        {"isin": "RU000A101NK4", "secid": "EQMX", "name": "ВИМ - Индекс МосБиржи", "sec_type": "etf", "quantity": 1000, "currency": "RUB", "value_rub": 150_000.0},
        {"isin": "SU26238RMFS4", "secid": "SU26238RMFS4", "name": "ОФЗ 26238", "sec_type": "bond", "quantity": 1000, "currency": "RUB", "value_rub": 850_000.0},
    ]
    values = [150_000.0, 850_000.0]
    assert tp._issuer_limit(portfolio, values, 1_000_000.0, {}, {}) is None


def test_tax_december_uses_live_position_value_and_skips_ytd_plan(monkeypatch):
    # Имитируем докупку через add_bought_bond: quantity=20, но value_rub остался старый 10_000; текущая оценка 20_000 -> убытка нет!
    db.save_portfolio([{
        "isin": "RU000TAX01", "secid": "RU000TAX01", "name": "ТестОблиг", "sec_type": "bond",
        "quantity": 20.0, "currency": "RUB", "live_price": 100.0, "nominal": 1000.0, "aci": 0.0,
        "report_price": 100.0, "value_rub": 10_000.0,
    }])
    db.set_state(td.ENTRY_SNAPSHOT_KEY, {
        "as_of": "2026-12-01",
        "positions": [{"isin": "RU000TAX01", "secid": "RU000TAX01", "qty": 20.0, "cost_rub": 20_000.0, "avg_price_rub": 1000.0}],
    })
    res = td.losers_from_snapshot(2026)
    assert res is not None and res[0] == []

    # При source='ytd' план продажи не строится (список только справочный)
    db.set_state(td.ENTRY_SNAPSHOT_KEY, None)
    db.set_state(td.STATE_KEY, {"2026": {"source": "ytd", "losers": [{"name": "SBER", "secid": "SBER", "pct": -20.0, "loss_rub": 5000.0, "quantity": 10, "sec_type": "stock"}]}})
    db.set_state(td.TAX_REPORT_KEY, {"2026": {"taxable_base_rub": 100_000.0, "tax_accrued_rub": 13_000.0, "tax_paid_rub": 0.0}})
    p = td.panel(date(2026, 12, 10))
    assert p is not None and p["plan"]["items"] == []


def test_pit_site_view_includes_imoex_signals(tmp_path):
    db_file = tmp_path / "m.db"
    db.init_db(db_file)
    pit_store.init_pit_db(db_file)
    sv = pit_store.site_view(db_path=db_file)
    sig_types = {s["signal_type"] for s in sv["live_signals"]}
    assert {"div_rally", "imoex_inclusion", "imoex_exclusion_short", "broker_idea"} <= sig_types


def test_fns_debt_get_state_respects_custom_db_path(tmp_path, monkeypatch):
    import fns_debt
    custom = tmp_path / "custom_fns.db"
    db.init_db(custom)
    db.set_state(fns_debt.STATE_KEY, {"last_checked": "2026-12-06"}, db_path=custom)
    monkeypatch.setattr(fns_debt, "load_seed_if_empty", lambda **k: None)
    monkeypatch.setattr(fns_debt, "refresh", lambda **k: (_ for _ in ()).throw(AssertionError("should be fresh")))
    res = fns_debt.refresh_if_due(today=date(2026, 12, 6), db_path=custom)
    assert res["status"] == "fresh"


def test_trades_assume_exit_updates_not_seen(monkeypatch):
    idea_id = db.save_idea("SBER", "🟢 КУПИТЬ", "10", "10", "тест", source_type="market_idea", entry_price=300.0, isin="RU0009029540", sec_type="stock")
    tid = db.open_trade({
        "idea_id": idea_id, "isin": "RU0009029540", "secid": "SBER", "name": "Сбер",
        "sec_type": "stock", "direction": 1, "entry_price": 300.0,
        "benchmark": "IMOEX", "bench_entry": 2500.0, "horizon_days": 10, "basis": "assumed",
    })
    db.set_trade_fields(tid, basis="not_seen", status="closed", exit_price=300.0, closed_at="2026-11-01T00:00:00+00:00")
    monkeypatch.setattr(trades, "_live_price", lambda t: 325.0)
    monkeypatch.setattr(trades, "get_index_value", lambda b="IMOEX": 2600.0)
    assert trades.assume_exit(idea_id) is True
    t = db.get_trade(tid)
    assert t["exit_price"] == 325.0 and t["closed_at"] > "2026-11-01" and t["exit_basis"] == "assumed"


def test_market_regime_retries_pending_notify(monkeypatch):
    today = date.today()
    bars = [
        {"trade_date": (today - timedelta(days=60 - i)).isoformat(), "close": 2800.0}
        for i in range(55)
    ]
    bars.append({"trade_date": (today - timedelta(days=2)).isoformat(), "close": 2400.0})
    prev_day = (today - timedelta(days=3)).isoformat()
    db.set_state(market_regime.STATE_KEY, {
        "regime": "bull", "date": prev_day, "close": 2800.0, "sma50": 2800.0, "diff_pct": 0.0, "changed_at": prev_day,
    })
    import market_history as mh
    monkeypatch.setattr(mh, "get_series", lambda *a, **k: bars)
    monkeypatch.setattr(mh, "last_closed_day", lambda: (today - timedelta(days=2)).isoformat())
    monkeypatch.setattr(market_regime, "send_telegram_text", lambda text: False)
    st1 = market_regime.refresh(notify=True, refresh_bars=False)
    assert st1["regime"] == "bear" and st1.get("pending_notify") is True

    sent = []
    monkeypatch.setattr(market_regime, "send_telegram_text", lambda text: sent.append(text) or True)
    st2 = market_regime.refresh(notify=True, refresh_bars=False)
    assert len(sent) == 1 and not st2.get("pending_notify")


def test_backup_check_verify_pit(tmp_path):
    pit = tmp_path / f"agent_pit-{date.today():%Y%m%d}.db"
    pit.write_bytes(b"not a sqlite database")
    res = backup_check.verify_pit(tmp_path)
    assert res is not None and res["ok"] is False
