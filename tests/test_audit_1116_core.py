"""Тесты исправлений аудита 16.11.2026 (ядро): Telegram, цепочка, цены, календарь, MOEX. Без сети."""
from __future__ import annotations

import threading
from datetime import datetime, timezone

import httpx
import pytest

import db
import moex_client
import tg_notifier


@pytest.fixture(autouse=True)
def _tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "x.db")
    monkeypatch.setattr(tg_notifier, "TG_BOT_TOKEN", "")
    monkeypatch.setattr(moex_client.time, "sleep", lambda *_: None)
    yield


def _item(isin="RU000A0TEST1", price=95.0, change=1.5):
    return {"isin": isin, "name": isin, "sec_type": "bond", "quantity": 10, "live_price": price,
            "price_change_pct": change, "secid": isin}


def _portfolio_rows():
    with db.get_conn() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM portfolio")]


def _insert_portfolio(isin, updated_at, price=95.0, change=1.5):
    db.init_db()
    with db.get_conn() as conn:
        conn.execute("INSERT INTO portfolio (isin, name, sec_type, currency, quantity, live_price, price_change_pct, updated_at) "
                     "VALUES (?, ?, 'bond', 'RUB', 10, ?, ?, ?)", (isin, isin, price, change, updated_at))
        conn.commit()


# 1. ключ бота не попадает в журнал
def test_token_not_in_log(monkeypatch, capsys):
    token = "123456:ABC-secret_KEY"
    monkeypatch.delenv("AUTEMN_TG_DRY", raising=False)
    monkeypatch.setattr(tg_notifier, "TG_BOT_TOKEN", token)
    monkeypatch.setattr(tg_notifier, "TG_CHAT_ID", "42")
    url = f"https://api.telegram.org/bot{token}/sendMessage"

    class Client:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def post(self, u, json=None):
            return httpx.Response(400, request=httpx.Request("POST", url))

    monkeypatch.setattr(tg_notifier.httpx, "Client", Client)
    assert tg_notifier.send_telegram_text("привет") is False
    out = capsys.readouterr().out
    assert "send failed" in out and token not in out and "ABC-secret" not in out


def test_scrub_token_pattern():
    assert "999:zzz" not in tg_notifier._scrub_token("x https://a/bot999:zzz/send", "")


# 2. длинный блок и битая карточка
def test_long_queue_text_is_clipped_and_removed(monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(tg_notifier, "DAILY_DIGEST_ENABLED", True)
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda t: sent.append(t) or True)
    tg_notifier.queue_text("я" * 6000)
    ok, _ = tg_notifier.send_daily([])
    assert ok and len(sent) == 1 and len(sent[0]) <= 4096 and "сообщение сокращено" in sent[0]
    assert db.get_state(tg_notifier.QUEUE_KEY) == []


def test_digest_long_card_clipped(monkeypatch):
    monkeypatch.setattr(tg_notifier, "format_idea_message", lambda i: "я" * 6000)
    chunks = tg_notifier.build_digest([{"name": "A"}, {"name": "B"}])
    assert chunks and all(len(t) <= 4096 for t, _ in chunks)


def test_broken_card_does_not_block_daily(monkeypatch):
    real = tg_notifier.format_idea_message

    def fmt(idea):
        if idea.get("name") == "Битая":
            raise RuntimeError("boom")
        return real(idea)

    monkeypatch.setattr(tg_notifier, "format_idea_message", fmt)
    cards = [{"action": "КУПИТЬ", "name": "Первая"}, {"name": "Битая"}, {"action": "КУПИТЬ", "name": "Третья"}]
    sent: list[str] = []
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda t: sent.append(t) or True)
    ok, went = tg_notifier.send_daily(cards)
    assert ok and len(went) == 3 and len(sent) == 1
    assert "Первая" in sent[0] and "Третья" in sent[0] and "Битая — подробности на сайте" in sent[0]
    digest = tg_notifier.build_digest(cards)
    assert sum(len(b) for _, b in digest) == 3
    assert "Третья" in tg_notifier.build_daily(cards, ["текст"])[0]


# 3. замок очереди
def test_queue_text_threads(monkeypatch):
    monkeypatch.setattr(tg_notifier, "DAILY_DIGEST_ENABLED", True)
    threads = [threading.Thread(target=tg_notifier.queue_text, args=(f"t{i}",)) for i in range(20)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(db.get_state(tg_notifier.QUEUE_KEY)) == 20


# 6–7, 9: цены, отметка #bp, выплаты
def test_enrich_marks_exchange_failure(monkeypatch):
    def boom(*a, **k):
        raise httpx.ConnectError("нет связи")

    monkeypatch.setattr(moex_client, "get_market_data", boom)
    out = moex_client.enrich_portfolio([_item()])
    assert out[0]["exchange_ok"] is False and out[0]["price_change_pct"] is None and out[0]["live_price"] == 95.0
    monkeypatch.setattr(moex_client, "get_market_data", lambda *a, **k: {})
    assert moex_client.enrich_portfolio([_item()])[0]["exchange_ok"] is False
    monkeypatch.setattr(moex_client, "get_market_data", lambda *a, **k: {"live_price": 99.0, "price_change_pct": 0.3})
    got = moex_client.enrich_portfolio([_item()])[0]
    assert got["exchange_ok"] is True and got["live_price"] == 99.0


def test_update_live_prices_skips_failed():
    _insert_portfolio("RU000A0TEST1", "2026-01-01T00:00:00+00:00")
    n = db.update_live_prices([{**_item(), "exchange_ok": False, "price_change_pct": None, "live_price": 1.0}])
    row = _portfolio_rows()[0]
    assert n == 0 and row["updated_at"] == "2026-01-01T00:00:00+00:00" and row["live_price"] == 95.0
    assert row["price_change_pct"] is None
    # без ключа — как раньше
    assert db.update_live_prices([{**_item(), "live_price": 97.0}]) == 1
    assert _portfolio_rows()[0]["live_price"] == 97.0


def test_last_update_ignores_bp_tail():
    _insert_portfolio("A", "2026-11-16T10:00:00+00:00")
    _insert_portfolio("B", "2026-11-16T10:00:00+00:00#bp")
    last = db.get_last_portfolio_update()
    assert last and "#bp" not in last
    datetime.fromisoformat(last)


def test_save_cashflows_keeps_failed_isins():
    month = "2026-11"
    db.save_monthly_cashflows([
        {"isin": "A", "name": "A", "pay_date": "2026-11-10", "coupon_rub": 100.0, "amort_rub": 0.0},
        {"isin": "B", "name": "B", "pay_date": "2026-11-12", "coupon_rub": 50.0, "amort_rub": 0.0}], month=month)
    db.save_monthly_cashflows([{"isin": "B", "name": "B", "pay_date": "2026-11-12", "coupon_rub": 70.0, "amort_rub": 0.0}],
                              month=month, keep_isins=["A"])
    rows = {r["isin"]: r for r in db.get_monthly_cashflows(month)}
    assert rows["A"]["coupon_rub"] == 100.0 and rows["B"]["coupon_rub"] == 70.0


def test_calculate_cashflows_reports_failed(monkeypatch):
    def fail(*a, **k):
        raise moex_client.MoexError("x")

    monkeypatch.setattr(moex_client, "_get_json", fail)
    monkeypatch.setattr(moex_client, "get_currency_rate", lambda c: 1.0)
    res = moex_client.calculate_cashflows([_item()], {"2026-11"})
    assert res["failed_isins"] == ["RU000A0TEST1"] and res["flows"] == []


# 10. _get_json
class _Resp:
    def __init__(self, code, payload=None, bad_json=False):
        self.status_code, self._p, self._bad = code, payload, bad_json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("err", request=httpx.Request("GET", "http://x"), response=httpx.Response(self.status_code))

    def json(self):
        if self._bad:
            raise ValueError("not json")
        return self._p


def test_get_json_not_json(monkeypatch):
    monkeypatch.setattr(moex_client._HTTP_CLIENT, "get", lambda *a, **k: _Resp(200, bad_json=True))
    with pytest.raises(moex_client.MoexError):
        moex_client._get_json("http://x")


def test_get_json_retries_503(monkeypatch):
    seq = [_Resp(503), _Resp(503), _Resp(200, {"ok": 1})]
    calls = []
    monkeypatch.setattr(moex_client._HTTP_CLIENT, "get", lambda *a, **k: calls.append(1) or seq.pop(0))
    assert moex_client._get_json("http://x") == {"ok": 1} and len(calls) == 3


# 4, 5, 6, 8, 11: приложение
@pytest.fixture
def appmod(monkeypatch):
    import app
    return app


def _stub_chain(app, monkeypatch):
    for mod, name in [(app.learning, "run_learning_cycle"), (app.learning, "quiet_visible_cards"),
                      (app.outlook, "evaluate_forecasts"), (app.offers, "run_offer_advisor"), (app.scout, "run_scout"),
                      (app.trades, "refresh_open_trades"), (app.shorts, "refresh")]:
        monkeypatch.setattr(mod, name, lambda *a, **k: None)
    monkeypatch.setattr(app, "analyze_portfolio_health", lambda: [])
    monkeypatch.setattr(app, "_save_health_alerts", lambda h: [])
    monkeypatch.setattr(app, "generate_market_ideas", lambda: [])
    monkeypatch.setattr(app, "_send_unsent_to_telegram", lambda daily=False: True)
    monkeypatch.setattr(app, "_cleanup_invalid_alerts_data", lambda e: 0)
    monkeypatch.setattr(app, "_get_cached_moex_index_change", lambda **k: None)
    monkeypatch.setattr(app, "get_key_rate", lambda *a, **k: None)
    monkeypatch.setattr(app.market_regime, "refresh", lambda *a, **k: None)
    monkeypatch.setattr(app, "calculate_current_month_cashflows", lambda e: {"flows": [], "failed_isins": []})
    monkeypatch.setattr(app.llm_usage, "all_failed", lambda: False)
    monkeypatch.setattr(app, "enrich_portfolio", lambda p: [{**i, "exchange_ok": True} for i in p])


def test_chain_trades_failure_does_not_block_shorts(appmod, monkeypatch):
    _stub_chain(appmod, monkeypatch)
    called = []

    def boom():
        raise RuntimeError("сделки")

    monkeypatch.setattr(appmod.trades, "refresh_open_trades", boom)
    monkeypatch.setattr(appmod.shorts, "refresh", lambda: called.append(1))
    appmod._run_full_chain([_item()])
    assert called == [1] and "сделки" in db.get_state("last_run")["errors"]


def test_chain_without_long_positions_keeps_trade_and_short_protection(appmod, monkeypatch):
    calls = []
    monkeypatch.setattr(appmod.trades, "refresh_open_trades", lambda: calls.append("trades"))
    monkeypatch.setattr(appmod.shorts, "refresh", lambda: calls.append("shorts"))
    monkeypatch.setattr(appmod, "_remind_stale_vtb_report", lambda: calls.append("report"))
    assert appmod._run_full_chain([])["problems"] == []
    assert calls == ["trades", "shorts", "report"]
    assert db.get_state("last_run")["errors"] == []


def test_chain_offers_and_shorts_failures_visible(appmod, monkeypatch):
    _stub_chain(appmod, monkeypatch)

    def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(appmod.offers, "run_offer_advisor", boom)
    monkeypatch.setattr(appmod.shorts, "refresh", boom)
    appmod._run_full_chain([_item()])
    errs = db.get_state("last_run")["errors"]
    assert "оферты" in errs and "шорты" in errs


def test_chain_cashflow_failure_continues(appmod, monkeypatch):
    _stub_chain(appmod, monkeypatch)
    reached = []

    def boom(e):
        raise RuntimeError("выплаты")

    monkeypatch.setattr(appmod, "calculate_current_month_cashflows", boom)
    monkeypatch.setattr(appmod.shorts, "refresh", lambda: reached.append(1))
    res = appmod._run_full_chain([_item()])
    assert reached == [1] and res["saved_cashflows"] == 0 and "календарь выплат" in db.get_state("last_run")["errors"]


def test_chain_exchange_down(appmod, monkeypatch):
    _stub_chain(appmod, monkeypatch)
    monkeypatch.setattr(appmod, "enrich_portfolio", moex_client.enrich_portfolio)

    def boom(*a, **k):
        raise httpx.ConnectError("нет связи")

    monkeypatch.setattr(moex_client, "get_market_data", boom)
    _insert_portfolio("RU000A0TEST1", "2026-01-01T00:00:00+00:00")
    appmod._run_full_chain([_item()])
    assert "биржа не отдала цены" in db.get_state("last_run")["errors"]
    assert _portfolio_rows()[0]["updated_at"] == "2026-01-01T00:00:00+00:00"


def test_send_unsent_lock_not_reentrant_and_works(appmod, monkeypatch):
    monkeypatch.setattr(appmod.learning, "quiet_visible_cards", lambda: None)
    assert appmod._send_unsent_to_telegram() is True
    assert appmod._send_unsent_to_telegram(daily=True) is True
    assert not appmod.TG_SEND_LOCK.locked()


def test_send_unsent_runs_under_lock(appmod, monkeypatch):
    seen: list[bool] = []
    monkeypatch.setattr(appmod, "_send_unsent_to_telegram_locked",
                        lambda daily=False: seen.append(appmod.TG_SEND_LOCK.locked()) or True)
    assert appmod._send_unsent_to_telegram(daily=True) is True
    assert seen == [True] and not appmod.TG_SEND_LOCK.locked()  # тело идёт под замком, после — замок свободен


def test_calendar_current_month_falls_back_to_schedule(appmod, monkeypatch):
    today = datetime.now(appmod._LOCAL_TZ).date()
    month = f"{today:%Y-%m}"
    flow = {"name": "Бумага Z", "pay_date": f"{month}-15", "coupon_rub": 123.0, "amort_rub": 0.0, "isin": "Z"}
    monkeypatch.setattr(appmod, "_schedule_flows", lambda t, **kw: ({month: [flow]}, {"complete": True}))
    payload = appmod._calendar_payload()
    assert payload["coupons"] == 123.0


def test_trade_size_empty_rejected(appmod, monkeypatch):
    from fastapi import HTTPException
    called = []
    monkeypatch.setattr(appmod, "auth_dependency", lambda r: None)
    monkeypatch.setattr(appmod.trades, "set_size", lambda *a: called.append(a) or {"x": 1})
    for bad in (None, "", 0, "abc"):
        with pytest.raises(HTTPException) as e:
            appmod.trade_size(None, 1, {"quantity": bad})
        assert e.value.status_code == 400
    assert called == []
    assert appmod.trade_size(None, 1, {"quantity": 5}) == {"ok": True} and called
