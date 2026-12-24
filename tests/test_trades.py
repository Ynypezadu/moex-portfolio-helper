"""Тесты trades («Мои сделки»): стоп, количество, safety_lines, view, подсказки. Без сети и Telegram."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

import db
import tg_notifier
import trades


@pytest.fixture(autouse=True)
def _tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "tr.db")
    monkeypatch.setattr(tg_notifier, "TG_BOT_TOKEN", "")
    monkeypatch.setattr(trades, "get_index_value", lambda b: 3000.0)
    monkeypatch.setattr(trades, "get_market_data", lambda *a, **k: {})
    yield


# ---------- чистые функции ----------

def test_stop_price_long_and_short_default_and_custom():
    assert trades.stop_price(100, 1) == pytest.approx(95.0)
    assert trades.stop_price(100, -1) == pytest.approx(105.0)
    assert trades.stop_price(200, 1, 10) == pytest.approx(180.0)
    assert trades.stop_price(200, -1, 2) == pytest.approx(204.0)


def test_experiment_quantity_rounds_lots_and_min_one_lot():
    assert trades.experiment_quantity(250.0) == 40          # 10000/250
    assert trades.experiment_quantity(250.0, 10) == 40      # 4 лота
    assert trades.experiment_quantity(3000.0, 10) == 10     # 0,33 лота → минимум 1 лот
    assert trades.experiment_quantity(0, 10) == 10          # цена 0 → один лот
    assert trades.experiment_quantity(700.0) == 14          # 14,28 → 14


def test_unit_cost_bond_in_percent_of_nominal():
    assert trades.unit_cost("bond", 95.0, 1000) == pytest.approx(950.0)
    assert trades.unit_cost("bond", 100.0, None) == pytest.approx(1000.0)   # номинал по умолчанию
    assert trades.unit_cost("eurobond", 50.0, 2000) == pytest.approx(1000.0)
    assert trades.unit_cost("stock", 250.5, 1000) == 250.5


def test_fmt_price_digits():
    assert trades._fmt_price(0.5) == "0,5"
    assert trades._fmt_price(5.25) == "5,25"
    assert trades._fmt_price(250.0) == "250"
    assert trades._fmt_price(1234.56) == "1234,6"
    assert trades._fmt_price(94.05, 0.01) == "94,05"


def test_target_pct_parses_signs_and_commas():
    assert trades._target_pct("108 ₽ (−7,5%)") == 7.5
    assert trades._target_pct("цена (+3%)") == 3.0
    assert trades._target_pct("без процента") is None
    assert trades._target_pct(None) is None


# ---------- safety_lines ----------

def test_safety_lines_stock_with_lot_and_step(monkeypatch):
    import moex_client
    monkeypatch.setattr(moex_client, "get_lot_info", lambda secid, st: {"lot": 10, "step": 0.5})
    a, b = trades.safety_lines(250.0, 1, "stock", secid="SBER")
    # 10000/(250*10)=4 лота = 40 шт., 10 000 ₽
    assert a == "💵 На 10 тыс. ₽: 40 шт. (≈10 000 ₽)"
    # стоп 237,5; исполнение на 1% ниже = 235,125 → по шагу 0,5 = 235
    assert b == "🛡 Стоп-заявка: 237,5 ₽ (исполнить не ниже 235)"


def test_safety_lines_short_goes_above(monkeypatch):
    import moex_client
    monkeypatch.setattr(moex_client, "get_lot_info", lambda s, t: {"lot": 1, "step": 0.01})
    a, b = trades.safety_lines(100.0, -1, "stock", secid="X")
    assert "100 шт." in a
    assert "105 ₽" in b and "не выше 106,05" in b


def test_safety_lines_exchange_failure_asks_to_check_lot(monkeypatch):
    import moex_client

    def boom(*a):
        raise RuntimeError("нет сети")

    monkeypatch.setattr(moex_client, "get_lot_info", boom)
    a, b = trades.safety_lines(200.0, 1, "stock", secid="ZZZ")
    assert "50 шт." in a and "проверьте лот" in a
    assert "190 ₽" in b


def test_safety_lines_bond_uses_nominal_and_percent_units():
    a, b = trades.safety_lines(95.0, 1, "bond", nominal=1000)
    # 950 ₽ за штуку → 10000/950 = 10,5 → 11 шт.; лот проверять не просят
    assert a == "💵 На 10 тыс. ₽: 11 шт. (≈10 450 ₽)"
    assert "% номинала" in b and "90,25" in b


# ---------- view ----------

def _trade(**kw):
    t = {"id": 1, "entry_price": 100.0, "direction": 1, "sec_type": "stock", "name": "Т", "status": "open",
         "opened_at": (datetime.now(timezone.utc) - timedelta(days=10)).isoformat(),
         "closed_at": None, "last_price": None, "exit_price": None, "amount_rub": None,
         "bench_entry": None, "last_bench": None, "horizon_days": None}
    t.update(kw)
    return t


def test_view_long_result_and_rub():
    v = trades.view(_trade(last_price=110.0, amount_rub=10_000))
    assert v["result_pct"] == pytest.approx(9.8)
    assert v["result_rub"] == pytest.approx(980.0)
    assert v["days"] == 10 and v["price_now"] == 110.0


def test_view_exit_price_beats_last_price():
    v = trades.view(_trade(last_price=110.0, exit_price=90.0, status="closed",
                           closed_at=datetime.now(timezone.utc).isoformat()))
    assert v["result_pct"] == pytest.approx(-10.2)


def test_view_short_stock_pays_borrow_fee():
    v = trades.view(_trade(direction=-1, last_price=90.0))
    # +10% минус 20% годовых за 10 дней = 10 − 0,5479
    assert v["result_pct"] == pytest.approx(9.8 - 20.0 * 10 / 365)


def test_view_short_non_stock_has_no_fee():
    v = trades.view(_trade(direction=-1, last_price=90.0, sec_type="bond"))
    assert v["result_pct"] == pytest.approx(9.8)


def test_view_market_bonds_and_days_left(monkeypatch):
    from datetime import date
    holiday = date(2026, 12, 31)
    monkeypatch.setattr(trades.cu, "is_trading_day", lambda day: day.weekday() < 5 and day != holiday)
    v = trades.view(_trade(last_price=100.0, bench_entry=3000.0, last_bench=3150.0, horizon_days=3,
                           opened_at="2026-12-29T12:00:00+00:00", closed_at="2026-12-31T12:00:00+00:00"),
                    annual_yield_pct=18.25)
    assert v["market_pct"] == pytest.approx(5.0)
    assert v["bonds_pct"] == pytest.approx(0.1)  # 18,25 × 2/365
    assert v["days_left"] == 4  # сессии 30.12, 01.01 и 04.01 в заданном календаре


def test_view_no_bench_no_horizon():
    v = trades.view(_trade())
    assert v["market_pct"] is None and v["bonds_pct"] is None and v["days_left"] is None
    assert v["result_pct"] == 0 and v["result_rub"] is None


# ---------- summary ----------

def _closed(res, bonds, basis="manual", exit_basis=None):
    return {"status": "closed", "basis": basis, "exit_basis": exit_basis, "result_pct": res, "bonds_pct": bonds}


def test_summary_counts_only_real_closed():
    views = [_closed(10, 1), _closed(-4, 1, exit_basis="manual"), _closed(50, 1, basis="assumed"),
             _closed(30, 1, exit_basis="assumed"), {"status": "open", "basis": "manual", "result_pct": 9}]
    s = trades.summary(views)
    assert s["closed"] == 2 and s["wins"] == 1
    assert s["avg_result_pct"] == pytest.approx(3.0)
    assert s["avg_bonds_pct"] == pytest.approx(1.0)


def test_summary_empty():
    assert trades.summary([]) == {"closed": 0}


# ---------- _alerts_for ----------

def _v(**kw):
    v = {"name": "Бумага", "result_pct": 0.0, "direction": 1, "basis": "manual", "stop_pct": None,
         "target_pct": None, "days_left": None, "horizon_days": None}
    v.update(kw)
    return v


def test_alerts_stop_at_threshold_and_custom_stop():
    assert [k for k, _ in trades._alerts_for(_v(result_pct=-5.0))] == ["stop"]
    assert trades._alerts_for(_v(result_pct=-4.9)) == []
    assert trades._alerts_for(_v(result_pct=-5.0, stop_pct=8.0)) == []
    assert [k for k, _ in trades._alerts_for(_v(result_pct=-8.0, stop_pct=8.0))] == ["stop"]


def test_alerts_target_and_horizon():
    keys = [k for k, _ in trades._alerts_for(_v(result_pct=7.5, target_pct=7.5, days_left=0, horizon_days=5))]
    assert keys == ["target", "horizon"]
    assert trades._alerts_for(_v(days_left=0, horizon_days=None)) == []


def test_alerts_assumed_name_marked():
    (_, text), = trades._alerts_for(_v(result_pct=-6.0, basis="assumed"))
    assert "(если купили по сигналу)" in text
    (_, text2), = trades._alerts_for(_v(result_pct=-6.0, basis="assumed", direction=-1))
    assert "(если открыли шорт)" in text2


# ---------- refresh_open_trades ----------

def _open(**kw):
    t = {"idea_id": None, "isin": "RU000A", "secid": "AAA", "sec_type": "stock", "name": "Акция", "direction": 1,
         "entry_price": 100.0, "benchmark": "IMOEX", "bench_entry": 3000.0, "basis": "manual"}
    t.update(kw)
    return db.open_trade(t)


def test_refresh_stop_long_goes_directly_once(monkeypatch):
    tid = _open()
    monkeypatch.setattr(trades, "_live_price", lambda item: 90.0)
    sent = []
    monkeypatch.setattr(trades, "send_telegram_text", lambda t, **kw: sent.append(t) or True)
    assert trades.refresh_open_trades() == 1
    assert len(sent) == 1 and "ушла против вас на -10.0%" in sent[0]
    assert not db.get_state(tg_notifier.QUEUE_KEY)
    t = db.get_trade(tid)
    assert t["last_price"] == 90.0 and "stop" in t["alerts_sent"]
    assert trades.refresh_open_trades() == 0            # повторно не шлём
    assert len(sent) == 1


def test_refresh_short_stop_is_sent_immediately(monkeypatch):
    _open(direction=-1)
    monkeypatch.setattr(trades, "_live_price", lambda item: 112.0)
    sent = []
    monkeypatch.setattr(trades, "send_telegram_text", lambda t, **kw: sent.append(t) or True)
    assert trades.refresh_open_trades() == 1
    assert len(sent) == 1 and "ушла против" in sent[0]
    assert not db.get_state(tg_notifier.QUEUE_KEY)


def test_refresh_send_failure_retries_without_queue(monkeypatch):
    tid = _open(direction=-1)
    monkeypatch.setattr(trades, "_live_price", lambda item: 112.0)
    monkeypatch.setattr(trades, "send_telegram_text", lambda t, **kw: False)
    assert trades.refresh_open_trades() == 0
    assert "stop" not in (db.get_trade(tid)["alerts_sent"] or "")
    assert not db.get_state(tg_notifier.QUEUE_KEY)
    sent = []
    monkeypatch.setattr(trades, "send_telegram_text", lambda t, **kw: sent.append(t) or True)
    assert trades.refresh_open_trades() == 1
    assert len(sent) == 1


def test_refresh_no_price_or_error_skips_trade(monkeypatch):
    tid = _open()
    monkeypatch.setattr(trades, "_live_price", lambda item: None)
    assert trades.refresh_open_trades() == 0
    assert db.get_trade(tid)["last_price"] == 100.0

    def boom(item):
        raise RuntimeError("биржа молчит")

    monkeypatch.setattr(trades, "_live_price", boom)
    assert trades.refresh_open_trades() == 0


def test_refresh_no_alert_when_calm_but_mark_updated(monkeypatch):
    tid = _open()
    monkeypatch.setattr(trades, "_live_price", lambda item: 103.0)
    assert trades.refresh_open_trades() == 0
    t = db.get_trade(tid)
    assert t["last_price"] == 103.0 and t["last_bench"] == 3000.0


def test_refresh_ignores_closed_trades(monkeypatch):
    tid = _open()
    db.close_trade(tid, 100.0, 3000.0)
    monkeypatch.setattr(trades, "_live_price", lambda item: 1.0)
    assert trades.refresh_open_trades() == 0


# ---------- close / decline / not_sold ----------

def test_close_with_price_is_manual(monkeypatch):
    tid = _open()
    v = trades.close(tid, 120.0)
    assert v["status"] == "closed" and v["result_pct"] == pytest.approx(19.8)
    assert db.get_trade(tid)["exit_basis"] == "manual"
    assert trades.close(tid, 130.0) is None            # повторно не закрывается


def test_close_without_price_uses_last_price_when_exchange_silent(monkeypatch):
    tid = _open()
    db.update_trade_mark(tid, 97.0, 3000.0, "")
    monkeypatch.setattr(trades, "_live_price", lambda item: None)
    v = trades.close(tid)
    assert v["price_now"] == 97.0


def test_decline_assumed_closes_without_message():
    tid = _open(basis="assumed")
    assert trades.decline(tid) is True
    t = db.get_trade(tid)
    assert t["basis"] == "declined" and t["status"] == "closed"


def test_decline_manual_is_refused():
    tid = _open(basis="manual")
    assert trades.decline(tid) is False
    assert db.get_trade(tid)["status"] == "open"


def test_set_size_manual_computes_amount_for_stock():
    tid = _open(basis="assumed")
    v = trades.set_size(tid, 5)
    assert v["quantity"] == 5 and v["amount_rub"] == 500.0
    assert db.get_trade(tid)["basis"] == "manual"
    assert trades.set_size(9999, 1) is None


def test_stale_manual_trade_closes_after_30_days():
    from datetime import datetime, timedelta, timezone
    old = _open(basis="manual")
    fresh = _open(isin="RU000B", secid="BBB", name="Свежая", basis="manual")
    assumed_id = _open(isin="RU000C", secid="CCC", name="Предположение", basis="assumed")
    moment = datetime.now(timezone.utc)
    with db.get_conn() as conn:
        conn.execute("UPDATE user_trades SET opened_at = ? WHERE id = ?",
                     ((moment - timedelta(days=31)).isoformat(), old))
        conn.execute("UPDATE user_trades SET opened_at = ? WHERE id = ?",
                     ((moment - timedelta(days=15)).isoformat(), fresh))
        conn.execute("UPDATE user_trades SET opened_at = ? WHERE id = ?",
                     ((moment - timedelta(days=31)).isoformat(), assumed_id))
        conn.commit()
    assert trades.close_stale_manual_trades(moment) == 1
    assert db.get_trade(old)["status"] == "closed"
    assert db.get_trade(old)["exit_basis"] == "manual"
    assert db.get_trade(fresh)["status"] == "open"
    assert db.get_trade(assumed_id)["status"] == "open"


def test_stale_manual_close_marks_entry_fallback_and_market_price():
    moment = datetime.now(timezone.utc)
    opened = (moment - timedelta(days=31)).isoformat()
    fallback_id = _open(isin="RU000D", secid="DDD", name="Без рынка", basis="manual")
    market_id = _open(isin="RU000E", secid="EEE", name="С рынком", basis="manual")
    # open_trade кладёт цену входа в last_price; для отката её нужно убрать.
    db.set_trade_fields(fallback_id, last_price=None)
    db.update_trade_mark(market_id, 111.0, 3100.0, "")
    with db.get_conn() as conn:
        conn.execute(
            "UPDATE user_trades SET opened_at = ? WHERE id IN (?, ?)",
            (opened, fallback_id, market_id),
        )
        conn.commit()
    assert trades.close_stale_manual_trades(moment) == 2
    fallback = db.get_trade(fallback_id)
    market = db.get_trade(market_id)
    assert fallback["status"] == "closed" and fallback["exit_price"] == pytest.approx(100.0)
    assert fallback["exit_basis"] == "manual" and fallback["exit_price_src"] == "entry"
    assert market["exit_price"] == pytest.approx(111.0) and market["exit_price_src"] == "market"
