"""Валюта на счёте (19.11.2026): совет «хватает на одну валютную бумагу — покупать за валюту». Копим, пока не хватит на ОДНУ
бумагу этой валюты; рублёвый подбор от этого не зависит. Без сети, нейросетей и Telegram."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

import bond_picker as bp
import bond_swap as bs
import db
from test_bond_picker import TODAY
from test_currency_picker import RATE, fx_ctx, fx_row, fx_uni

NOW = datetime(2026, 11, 12, 12, 0, tzinfo=timezone.utc)   # TODAY (четверг), торговый день


@pytest.fixture(autouse=True)
def _tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "fxcash.db")
    db.init_db()
    import moex_client
    import tg_notifier

    monkeypatch.setattr(tg_notifier, "TG_BOT_TOKEN", "")
    monkeypatch.setattr(bp, "is_buy_day", lambda day: True)
    monkeypatch.setattr(moex_client, "fetch_board", lambda board: [_cny_quote(fx_row(i, OFFER=price, BID=price - .2))
                       for i, price in (("FX1", 99.6), ("FX", 99.6), ("FXA", 99.6), ("RED", 99.6), ("GOOD", 99.5))])


@pytest.fixture
def sent(monkeypatch):
    import tg_notifier
    out: list[str] = []
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda t, **kw: out.append(t) or True)
    return out


def _sel(*rows):
    """select() на живых строках: валютные бумаги (все AAA) проходят правила."""
    u = [fx_uni(r) for r in rows]
    c = fx_ctx(0.0, 500_000.0)
    return bp.select(list(rows), u, c, log=lambda *_: None), c


def _cny_quote(r):
    return {**r, "BOARDID": "TQOY", "CURRENCYID": "CNY", "ACCRUEDINT": 4.0}


def _advice(cash: dict, *rows):
    sel, c = _sel(*rows)
    return bp.fx_cash_advice(TODAY, {"cash_by_currency": cash, "report_date": "2026-11-10"}, sel, c)


def test_a_355_yuan_is_below_precheck_nothing():
    assert _advice({"RUR": 80.73, "CNY": 355.16}, fx_row(OFFER=99.6, BID=99.4, LAST=99.6)) == []
    assert bp.fx_cash_amounts({"cash_by_currency": {"RUR": 80.73, "CNY": 355.16}}) == {}


def test_b_1050_yuan_uses_price_and_accrued_from_yuan_board(monkeypatch):
    import moex_client

    quote = _cny_quote(fx_row("FXA", OFFER=99.6, BID=99.4, LAST=99.6))
    monkeypatch.setattr(moex_client, "fetch_board", lambda board: [quote] if board == "TQOY" else [])
    items = _advice({"CNY": 1050.0}, fx_row("FXA", OFFER=98.1, BID=97.9, LAST=98.1, ACCRUEDINT=150.0))
    assert len(items) == 1
    it = items[0]
    assert it["currency"] == "CNY" and it["qty"] == 1 and it["secid"] == "FXA" and it["board"] == "TQOY"
    assert it["price_limit"] == 99.9 and it["rating"] == "AAA"
    unit = 99.9 * 1000 / 100 + 4.0
    assert it["cost_ccy"] == pytest.approx(unit * 1.001, abs=0.01)
    assert it["yield_pct"] is not None and it["horizon_date"]
    assert "1 050 ¥" in bp.fx_cash_telegram_text(it) and "1 шт." in bp.fx_cash_telegram_text(it)


def test_c_950_yuan_when_one_bond_costs_1005_yuan_no_item():
    row = fx_row(OFFER=99.6, BID=99.4, LAST=99.6, ACCRUEDINT=62.0)    # 999 + 62/12,34 = 1004,02; с комиссией ≈ 1005,03
    items = _advice({"CNY": 950.0}, row)
    assert items == []
    assert len(_advice({"CNY": 1050.0}, row)) == 1


def test_d_usd_candidate_does_not_match_cny_cash():
    usd = fx_row("USD1", unit="USD", FACEVALUE=100, OFFER=99.6, BID=99.4, LAST=99.6, ACCRUEDINT=5.0)
    assert _advice({"CNY": 5000.0}, usd) == []
    items = _advice({"USD": 120.0, "CNY": 5000.0}, usd)       # а долларов 120 $ при бумаге ≈ 100 $ — хватает
    assert items == []


def test_first_candidate_that_fits_is_taken_in_select_order(monkeypatch):
    big = fx_row("BIG", OFFER=120.0, BID=119.8, LAST=120.0)          # 1203 ¥ — не влезает в 1050
    ok = fx_row("OK", OFFER=99.6, BID=99.4, LAST=99.6)
    import moex_client
    monkeypatch.setattr(moex_client, "fetch_board", lambda board: [_cny_quote(big), _cny_quote(ok)])
    items = _advice({"CNY": 1050.0}, big, ok)
    assert [i["secid"] for i in items] == ["OK"]


def test_issuer_room_caps_quantity():
    sel, c = _sel(fx_row(OFFER=50.0, BID=49.8, LAST=50.0))
    for cand in sel["fx"]:
        cand["room_rub"] = 100.0       # места у эмитента на 100 ₽ — на штуку (≈ 5 000 ₽) не хватает
    assert bp.fx_cash_advice(TODAY, {"cash_by_currency": {"CNY": 5000.0}}, sel, c) == []


def test_e_site_line_hidden_when_report_date_differs_or_old():
    sel, c = _sel(fx_row(OFFER=99.6, BID=99.4, LAST=99.6))
    account = {"cash_by_currency": {"CNY": 1050.0}, "report_date": "2026-11-10"}
    db.set_state("account", account)
    items = bp.fx_cash_advice(TODAY, account, sel, c)
    bp.fx_cash_store(TODAY, account, items, log=lambda *_: None)
    view = bs.merged_view(NOW)                       # только строка валюты, рублёвых подборов нет — блок всё равно есть
    assert view and view["rows"] == [] and len(view["fx_cash_lines"]) == 1
    line = view["fx_cash_lines"][0]
    assert line.startswith("На счёте 1 050 ¥ — хватает на 1 шт. «") and "не дороже 99,9%" in line and "AAA" in line
    assert "курсовая прибыль облагается 13%" in line and line.endswith("Покупать за юани.")
    db.set_state("account", {**account, "report_date": "2026-11-12"})      # загрузили новый отчёт — валюта могла уйти
    assert bp.fx_cash_lines(NOW) == [] and bs.merged_view(NOW) is None
    db.set_state("account", account)
    assert len(bp.fx_cash_lines(datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc))) == 1
    assert bp.fx_cash_lines(datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)) == []   # старше 7 дней


def test_template_renders_fx_line_without_rows():
    html = open("src/templates/index.html", encoding="utf-8").read()
    assert "bond_pick.fx_cash_lines" in html and "{% if bond_pick.rows %}" in html


def test_f_telegram_once_per_report_currency_isin(sent):
    sel, c = _sel(fx_row(OFFER=99.6, BID=99.4, LAST=99.6))
    acc = {"cash_by_currency": {"CNY": 1050.0}, "report_date": "2026-11-10"}
    items = bp.fx_cash_advice(TODAY, acc, sel, c)
    bp.fx_cash_store(TODAY, acc, items, log=lambda *_: None)
    bp.fx_cash_store(TODAY, acc, items, log=lambda *_: None)
    assert len(sent) == 1 and sent[0].startswith("💱 Юани: 1 050 ¥ хватает на 1 шт. «") and "Покупать за юани." in sent[0]
    assert "в юанях до" in sent[0] and "рейтинг AAA" in sent[0]
    acc2 = {**acc, "report_date": "2026-11-13"}                      # новый отчёт — снова можно
    bp.fx_cash_store(TODAY, acc2, items, log=lambda *_: None)
    assert len(sent) == 2
    assert len(db.get_state(bp.STATE_FX_CASH_SENT)) == 2


def _run_setup(monkeypatch, cash: dict, status: str = "ok"):
    monkeypatch.setattr(bp, "enabled", lambda: True)
    monkeypatch.setattr(bp, "money_inputs", lambda *a: {"flows": [], "purchases_rub": 0, "shorts_value_rub": 0, "excluded": set()})
    db.set_state("account", {"cash_rub": 80.73, "cash_by_currency": cash, "report_date": "2026-11-10"})
    sel, c = _sel(fx_row(OFFER=99.6, BID=99.4, LAST=99.6))
    calls: list[int] = []
    monkeypatch.setattr(bp, "prepare", lambda *a, **k: calls.append(1) or (
        {"status": "ok", "ctx": c, "sel": sel, "universe": {}} if status == "ok" else {"status": status, "universe": {}}))
    return calls


def test_run_skip_still_gives_fx_advice_and_telegram_once(monkeypatch, sent):
    calls = _run_setup(monkeypatch, {"RUR": 80.73, "CNY": 1050.0})
    res = bp.run(now=NOW, value_fn=lambda p: 0, log=lambda *_: None)
    assert res["status"] == "skip" and len(calls) == 1
    st = db.get_state(bp.STATE_FX_CASH)
    assert st["report_date"] == "2026-11-10" and st["date"] == TODAY.isoformat() and st["items"][0]["qty"] == 1
    assert len(sent) == 1
    bp.run(now=NOW, value_fn=lambda p: 0, log=lambda *_: None)
    assert len(sent) == 1                                             # тот же отчёт и бумага — второго сообщения нет


def test_run_without_enough_currency_does_not_touch_board(monkeypatch, sent):
    _run_setup(monkeypatch, {"RUR": 80.73, "CNY": 355.16})
    assert bp.run(now=NOW, value_fn=lambda p: 0, log=lambda *_: None)["status"] == "skip"
    # Валютный совет не пишется и в Telegram ничего не уходит (единый подбор может обновить только справочные showcase)
    assert db.get_state(bp.STATE_FX_CASH) is None and sent == []


def test_run_prepare_not_ok_keeps_previous_state(monkeypatch, sent):
    calls = _run_setup(monkeypatch, {"CNY": 1050.0}, status="not_trading_now")
    db.set_state(bp.STATE_FX_CASH, {"date": "2026-11-11", "report_date": "2026-11-10", "items": [{"keep": 1}]})
    assert bp.run(now=NOW, value_fn=lambda p: 0, log=lambda *_: None)["status"] == "skip"
    assert db.get_state(bp.STATE_FX_CASH)["items"] == [{"keep": 1}] and sent == []


def test_g_dry_run_returns_items_but_writes_and_sends_nothing(monkeypatch, sent):
    _run_setup(monkeypatch, {"CNY": 1050.0})
    monkeypatch.setattr(bp, "assemble", lambda *a, **k: {"picks": [], "scouted": [], "scout_used": 0, "ofz_first": False})
    res = bp.run(dry=True, now=NOW, value_fn=lambda p: 0, log=lambda *_: None)
    assert res["fx_cash"] and res["fx_cash"][0]["currency"] == "CNY" and res["fx_cash"][0]["qty"] == 1
    assert db.get_state(bp.STATE_FX_CASH) is None and db.get_state(bp.STATE_FX_CASH_SENT) is None and sent == []


def _new_issuer_sel():
    a = fx_row("RED", OFFER=99.6, BID=99.4, LAST=99.6)
    b = fx_row("GOOD", OFFER=99.5, BID=99.3, LAST=99.5)
    u = [fx_uni(a, emitter_id="E1"), fx_uni(b, emitter_id="E2")]
    c = fx_ctx(0.0, 500_000.0, in_portfolio=lambda c: False)
    return bp.select([a, b], u, c, log=lambda *_: None), c


def test_scout_rejects_first_second_is_chosen():
    sel, c = _new_issuer_sel()
    order = [x["secid"] for x in sel["fx"]]
    asked: list[str] = []
    first = order[0]

    def scout(cand):
        asked.append(cand["secid"])
        return {"red": True, "flags": [{"text": "суд"}]} if cand["secid"] == first else {"red": False, "flags": []}

    items = bp.fx_cash_advice(TODAY, {"cash_by_currency": {"CNY": 1050.0}}, sel, c, scout_fn=scout)
    assert asked == order and [i["secid"] for i in items] == [order[1]]


def test_scout_missing_or_limit_skips_like_assemble():
    sel, c = _new_issuer_sel()
    acc = {"cash_by_currency": {"CNY": 1050.0}}
    assert bp.fx_cash_advice(TODAY, acc, sel, c, scout_fn=None) == []          # разведки нет — как в assemble: новичка пропускаем
    assert bp.fx_cash_advice(TODAY, acc, sel, c, scout_fn=lambda cand: None) == []   # не ответила — пропуск
    calls: list[str] = []
    assert bp.fx_cash_advice(TODAY, acc, sel, c, scout_fn=lambda cand: calls.append(cand["secid"]) or None) == []
    assert len(calls) == bp.FX_SCOUT_MAX == 2


def test_scout_not_spent_on_sovereign_or_portfolio_issuer_or_too_expensive():
    calls: list[str] = []
    sel, c = _sel(fx_row(OFFER=99.6, BID=99.4, LAST=99.6))                     # in_portfolio=True в тестовом ctx
    assert len(bp.fx_cash_advice(TODAY, {"cash_by_currency": {"CNY": 1050.0}}, sel, c, scout_fn=lambda x: calls.append(1))) == 1
    sel2, c2 = _new_issuer_sel()
    bp.fx_cash_advice(TODAY, {"cash_by_currency": {"CNY": 950.0}}, sel2, c2, scout_fn=lambda x: calls.append(2))   # 950 ¥ не хватает
    assert calls == []


def test_run_uses_default_scout_and_scout_false_disables(monkeypatch, sent):
    _run_setup(monkeypatch, {"CNY": 1050.0})
    sel, c = _new_issuer_sel()
    monkeypatch.setattr(bp, "prepare", lambda *a, **k: {"status": "ok", "ctx": c, "sel": sel, "universe": {}})
    asked: list[str] = []
    res = bp.run(now=NOW, value_fn=lambda p: 0, log=lambda *_: None, scout_fn=lambda cand: asked.append(cand["secid"]) or {"red": False})
    assert asked and len(sent) == 1 and res["status"] == "skip"
    db.set_state(bp.STATE_FX_CASH_SENT, [])
    asked.clear()
    sent.clear()
    bp.run(now=NOW, value_fn=lambda p: 0, log=lambda *_: None, scout=False)    # scout=False: как assemble — новичок пропущен
    assert asked == [] and sent == [] and db.get_state(bp.STATE_FX_CASH)["items"] == []


def test_tainted_excluded_from_fx_select_and_fx_cash_lines():
    import default_risk as dr
    r_bad = fx_row("FXBAD", OFFER=99.5, BID=99.3, LAST=99.5)
    r_good = fx_row("FXOK", OFFER=99.6, BID=99.4, LAST=99.6)
    u = [fx_uni(r_bad, emitter_id="EBAD"), fx_uni(r_good, emitter_id="EOK")]
    c = fx_ctx(0.0, 500_000.0)
    dr.save_radar_hits([{"secid": "FXBAD", "isin": "FXBAD", "emitter_id": "EBAD", "name": "FXBAD", "rule": "9", "reason": "признак №9"}], TODAY)
    sel = bp.select([r_bad, r_good], u, c, log=lambda *_: None)
    assert [x["secid"] for x in sel["fx"]] == ["FXOK"]

    # Даже если совет уже был сохранён до срабатывания tainted, fx_cash_lines молча скрывает его
    account = {"cash_by_currency": {"CNY": 1050.0}, "report_date": "2026-11-10"}
    db.set_state("account", account)
    bp.fx_cash_store(TODAY, account, [{"currency": "CNY", "amount": 1050.0, "name": "Облиг EOK", "isin": "FXOK",
                                       "secid": "FXOK", "emitter_id": "EOK", "qty": 1, "price_limit": 99.9, "board": "TQOY", "quote_board": "TQOY",
                                       "yield_pct": 6.4, "rating": "AAA", "horizon_date": "2028-01-01"}], log=lambda *_: None)
    assert len(bp.fx_cash_lines(NOW)) == 1
    dr.save_detective_tainted({"key": "EOK", "isin": "FXOK", "emitter_id": "EOK", "reason": "детектив"}, TODAY)
    assert bp.fx_cash_lines(NOW) == []



def test_site_and_telegram_ignore_legacy_or_muted_advice(monkeypatch, sent):
    account = {"cash_by_currency": {"CNY": 1050.0}, "report_date": "2026-11-10"}
    db.set_state("account", account)
    sel, c = _sel(fx_row(OFFER=99.6, BID=99.4, LAST=99.6))
    current = bp.fx_cash_advice(TODAY, account, sel, c)[0]
    legacy = {k: v for k, v in current.items() if k != "quote_board"}
    bp.fx_cash_store(TODAY, account, [legacy])
    assert not bp.fx_cash_lines(NOW) and not sent
    monkeypatch.setattr(bp, "is_buy_day", lambda day: False)
    bp.fx_cash_store(TODAY, account, [current])
    assert bp.fx_cash_lines(NOW) and not sent
    monkeypatch.setattr(db, "get_bond_mutes", lambda day, account_id=None: {current["isin"]})
    assert not bp.fx_cash_lines(NOW)
