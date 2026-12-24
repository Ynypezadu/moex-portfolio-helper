"""Тесты div_rally («дивидендное ралли»): разбор dohod.ru, день продажи, кандидаты покупки, тексты, ежедневный прогон.
Без сети и Telegram: dohod.ru, биржа и Telegram подменены."""
from __future__ import annotations

from datetime import date, timedelta

import pytest

import db
import div_rally as dr
import market_history as mh
import tg_notifier


@pytest.fixture(autouse=True)
def _tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "dr.db")
    monkeypatch.setattr(tg_notifier, "TG_BOT_TOKEN", "")
    monkeypatch.setattr(dr.time, "sleep", lambda s: None)
    yield


def _page(rows, head=("Дата объявления дивиденда", "Дата закрытия реестра", "Дивиденд")):
    def tr(cells, tag="td"):
        return "<tr>" + "".join(f"<{tag}>{c}</{tag}>" for c in cells) + "</tr>"
    return ('<html><table class="content-table">' + tr(head, "th") + "".join(tr(r) for r in rows) + "</table></html>")


# ---------- parse_dohod ----------

def test_parse_dohod_basic_sorted_and_amount_formats():
    page = _page([
        ["10.05.2026", "20.07.2026", "35,5"],
        ["01.03.2026", "10.05.2026 <b>(прогноз)</b>", "9"],           # прогноз — отбрасываем
        ["01.02.2026", "15.03.2026", "1\xa0200,25"],
    ])
    assert dr.parse_dohod(page) == [
        {"announced": "2026-02-01", "record_date": "2026-03-15", "amount": 1200.25},
        {"announced": "2026-05-10", "record_date": "2026-07-20", "amount": 35.5},
    ]


def test_parse_dohod_unannounced_na_kept_with_none():
    (d,) = dr.parse_dohod(_page([["n/a", "20.07.2026", "5"]]))
    assert d["announced"] is None and d["record_date"] == "2026-07-20"


def test_parse_dohod_skips_zero_bad_amount_and_impossible_dates():
    page = _page([
        ["01.01.2026", "10.02.2026", "0"],
        ["01.01.2026", "11.02.2026", "—"],
        ["31.02.2026", "12.02.2026", "3"],
        ["01.01.2026", "31.02.2026", "3"],
        ["01.01.2026", "13.02.2026", "3"],
    ])
    assert [d["record_date"] for d in dr.parse_dohod(page)] == ["2026-02-13"]


def test_parse_dohod_duplicate_record_date_takes_earliest_announcement():
    page = _page([["05.03.2026", "10.04.2026", "7"], ["01.03.2026", "10.04.2026", "7"], ["n/a", "10.04.2026", "7"]])
    (d,) = dr.parse_dohod(page)
    assert d["announced"] == "2026-03-01"


def test_parse_dohod_no_table_returns_none_and_summary_only_empty():
    assert dr.parse_dohod("<html>ошибка вёрстки</html>") is None
    summary = '<table class="content-table"><tr><th>Год</th><th>Дивиденд (руб.)</th></tr><tr><td>2026</td><td>0</td></tr></table>'
    assert dr.parse_dohod(summary) == []


def test_parse_dohod_nbsp_thousands_separator():
    page = _page([["01.02.2026", "15.03.2026&nbsp;", "1&nbsp;000"]])
    # &nbsp; (тысячный разделитель на сайте) → число читается
    assert dr.parse_dohod(page)[0]["amount"] == 1000.0


# ---------- fetch_dividends ----------

class _Resp:
    def __init__(self, code, text=""):
        self.status_code, self.text = code, text


def test_fetch_dividends_statuses(monkeypatch):
    monkeypatch.setattr(dr.httpx, "get", lambda *a, **k: _Resp(404))
    assert dr.fetch_dividends("SBER") == []
    monkeypatch.setattr(dr.httpx, "get", lambda *a, **k: _Resp(500))
    assert dr.fetch_dividends("SBER") is None
    monkeypatch.setattr(dr.httpx, "get", lambda *a, **k: _Resp(200, _page([["01.02.2026", "15.03.2026", "5"]])))
    assert dr.fetch_dividends("SBER")[0]["amount"] == 5.0

    def boom(*a, **k):
        raise dr.httpx.ConnectError("x")

    monkeypatch.setattr(dr.httpx, "get", boom)
    assert dr.fetch_dividends("SBER") is None


def test_fetch_dividends_uses_lowercase_secid_in_url(monkeypatch):
    seen = []
    monkeypatch.setattr(dr.httpx, "get", lambda url, **k: seen.append(url) or _Resp(404))
    dr.fetch_dividends("LKOH")
    assert seen == ["https://www.dohod.ru/ik/analytics/dividend/lkoh"]


# ---------- последний день с дивидендом ----------

def test_last_cum_day_examples_from_docstring():
    assert mh._last_cum_day("2026-05-04") == "2026-04-30"   # гэп 01.05 — праздник, торговый гэп 04.05? последний день — 30.04
    assert mh._last_cum_day("2023-12-17") == "2023-12-14"   # реестр в воскресенье


def test_last_cum_day_t_plus_one_vs_two():
    assert mh._last_cum_day("2026-07-22") == "2026-07-21"   # среда, T+1
    assert mh._last_cum_day("2023-07-26") == "2023-07-24"   # до 31.07.2023 T+2: среда → понедельник


# ---------- торговые дни ----------

def test_trading_day_helpers():
    assert dr.is_trading_day(date(2026, 11, 17)) is True
    assert dr.is_trading_day(date(2026, 11, 14)) is False       # суббота
    assert dr.is_trading_day(date(2026, 5, 1)) is False         # праздник
    assert dr.trading_days_after(date(2026, 11, 13), date(2026, 11, 17)) == 2   # пт → вт: пн, вт
    assert dr.previous_trading_day(date(2026, 11, 16)) == date(2026, 11, 13)


# ---------- buy_candidates ----------

def _today_for(cum: date) -> date:
    d = cum
    for _ in range(dr.HOLD_DAYS):
        d = dr.previous_trading_day(d)
    return d


def test_buy_candidates_exactly_19_trading_days_before_cum_day():
    record = "2026-07-22"
    cum = date.fromisoformat(mh._last_cum_day(record))   # 2026-07-21
    today = _today_for(cum)
    divs = {"SBER": [{"announced": "2026-01-10", "record_date": record, "amount": 30.0}]}
    (c,) = dr.buy_candidates(today, divs)
    assert c["secid"] == "SBER" and c["sell_day"] == cum.isoformat() and c["amount"] == 30.0
    assert dr.buy_candidates(today + timedelta(days=1), divs) == []   # на день позже — 18 торговых дней
    assert dr.buy_candidates(dr.previous_trading_day(today), divs) == []


def test_buy_candidates_needs_announcement_before_decision_day():
    record = "2026-07-22"
    today = _today_for(date.fromisoformat(mh._last_cum_day(record)))
    decision = dr.previous_trading_day(today)
    mk = lambda ann: {"S": [{"announced": ann, "record_date": record, "amount": 1.0}]}
    assert dr.buy_candidates(today, mk(decision.isoformat())) == []                          # в день решения — поздно
    assert len(dr.buy_candidates(today, mk((decision - timedelta(days=1)).isoformat()))) == 1
    assert dr.buy_candidates(today, mk(None)) == []


def test_buy_candidates_not_on_weekend():
    assert dr.buy_candidates(date(2026, 11, 14), {"S": [{"announced": "2026-01-01", "record_date": "2026-12-20", "amount": 1}]}) == []


# ---------- тексты ----------

def test_fmt_and_announced_text():
    assert dr._fmt("2026-07-21") == "21.07.2026"
    assert dr._announced_txt({"announced": "2026-03-01"}) == "объявлен 01.03.2026"
    assert dr._announced_txt({"announced": "2026-03-01", "announced_by": "first_seen"}) == \
        "на dohod.ru с 01.03.2026 (дату объявления сайт не указал)"


def test_buy_text_lines(monkeypatch):
    monkeypatch.setattr(dr, "_safety", lambda secid, price: ["SAFE"])
    text = dr._buy_text({"secid": "LKOH", "sell_day": "2026-07-21", "amount": 514.0}, "Лукойл", 7000.0)
    assert text.split("\n") == [
        "💰 КУПИТЬ Лукойл (LKOH) сегодня до закрытия",
        "Продать 21.07.2026 до закрытия — до даты, когда дивиденд (514 ₽) отрезается от цены.",
        "SAFE",
        "Отмечать не нужно. Не купили — «Не покупал» на сайте.",
    ]


def test_safety_without_price_is_generic():
    (line,) = dr._safety("SBER", None)
    assert "5% ниже" in line


def test_sell_text_maybe_variant():
    p = {"name": "Лукойл", "secid": "LKOH"}
    assert dr._sell_text(p).endswith("отсечка дивиденда.")
    assert dr._sell_text(p, maybe=True).endswith("(если покупали по сигналу).")


# ---------- pause_reason ----------

def _live(monkeypatch, excess):
    monkeypatch.setattr(db, "get_live_results", lambda: [{"signal_type": dr.SIGNAL, "excess_pct": x} for x in excess])


def test_pause_reason_streak_sum_and_none(monkeypatch):
    _live(monkeypatch, [5, 1, 1, 1, -1, -1, -1, -1])  # порог C2: >= 8 живых случаев
    assert dr.pause_reason() == 4
    _live(monkeypatch, [-1, -1, -1, -1])  # меньше 8 случаев — рубильник не срабатывает
    assert dr.pause_reason() is None
    _live(monkeypatch, [5, 1, 1, 1, -1, -1, 2, -1])
    assert dr.pause_reason() is None
    _live(monkeypatch, [1, -4, 2, -4, 1, -4, 2, -3])    # сумма −11, серии нет
    assert dr.pause_reason() == -8
    _live(monkeypatch, [])
    assert dr.pause_reason() is None


# ---------- run ----------

TODAY = date(2026, 7, 6)   # понедельник


def _setup_run(monkeypatch, divs, members=({"secid": "SBER", "name": "Сбербанк"},)):
    monkeypatch.setattr(dr, "get_index_constituents", lambda idx: list(members))
    monkeypatch.setattr(dr, "fetch_dividends", lambda secid: divs.get(secid))
    monkeypatch.setattr(dr, "_last_price", lambda secid: 300.0)
    sent = []
    monkeypatch.setattr(dr, "send_telegram_text", lambda t: sent.append(t) or True)
    import trades
    monkeypatch.setattr(trades, "safety_lines", lambda *a, **k: ["SAFE"])
    monkeypatch.setattr(trades, "get_index_value", lambda b: 3000.0)
    monkeypatch.setattr(trades, "get_market_data", lambda *a, **k: {})
    monkeypatch.setattr(trades, "advised_quantity", lambda idea, price: 33.0)
    monkeypatch.setattr(dr, "_log_gap_shorts", lambda *a, **k: 0)
    return sent


def _buy_day_for(record):
    return _today_for(date.fromisoformat(mh._last_cum_day(record)))


def test_run_buys_once_and_writes_idea_state_and_message(monkeypatch):
    record = "2026-09-22"
    today = _buy_day_for(record)
    sent = _setup_run(monkeypatch, {"SBER": [{"announced": "2026-01-10", "record_date": record, "amount": 30.0}]})
    r = dr.run(today)
    assert r["buys"] == 1 and r["errors"] == []
    assert len(sent) == 1 and sent[0].startswith("💰 КУПИТЬ Сбербанк (SBER)")
    state = db.get_state(dr.STATE_KEY)
    (pos,) = state["positions"].values()
    assert pos["sell_day"] == mh._last_cum_day(record) and pos["buy_day"] == today.isoformat()
    idea = db.get_idea(pos["idea_id"])
    assert idea["signal_type"] == dr.SIGNAL and idea["horizon_days"] == 19 and idea["entry_price"] == 300.0
    # повторный запуск в тот же день ничего не дублирует
    r2 = dr.run(today)
    assert r2["buys"] == 0 and len(sent) == 1


def _hold_secid(secid="SBER", name="Сбербанк", qty=10.0):
    db.save_portfolio([{
        "isin": f"ISIN-{secid}", "secid": secid, "name": name, "sec_type": "stock",
        "quantity": qty, "currency": "RUR", "value_rub": 1000.0,
    }])


def test_run_sells_on_sell_day_and_marks_sold(monkeypatch):
    record = "2026-09-22"
    today = _buy_day_for(record)
    sent = _setup_run(monkeypatch, {"SBER": [{"announced": "2026-01-10", "record_date": record, "amount": 30.0}]})
    dr.run(today)
    _hold_secid()
    sell_day = date.fromisoformat(mh._last_cum_day(record))
    sent.clear()
    r = dr.run(sell_day)
    assert r["sells"] == 1 and len(sent) == 1 and sent[0].startswith("🔔 ПРОДАТЬ Сбербанк (SBER) сегодня")
    assert "(если покупали по сигналу)" in sent[0]         # сделка — предположение
    (pos,) = db.get_state(dr.STATE_KEY)["positions"].values()
    assert pos["sold"] is True
    assert dr.run(sell_day)["sells"] == 0


def test_run_no_sell_tg_when_not_in_portfolio(monkeypatch):
    """Продали по отчёту — в Telegram «ПРОДАТЬ» не шлём (баг PHOR)."""
    record = "2026-09-22"
    today = _buy_day_for(record)
    sent = _setup_run(monkeypatch, {"SBER": [{"announced": "2026-01-10", "record_date": record, "amount": 30.0}]})
    dr.run(today)
    sent.clear()
    sell_day = date.fromisoformat(mh._last_cum_day(record))
    r = dr.run(sell_day)
    assert r["sells"] == 0 and sent == []
    (pos,) = db.get_state(dr.STATE_KEY)["positions"].values()
    assert pos["sold"] is True


def test_run_late_sell_text_when_day_missed(monkeypatch):
    record = "2026-09-22"
    sent = _setup_run(monkeypatch, {"SBER": [{"announced": "2026-01-10", "record_date": record, "amount": 30.0}]})
    dr.run(_buy_day_for(record))
    _hold_secid()
    sent.clear()
    late = date.fromisoformat(mh._last_cum_day(record)) + timedelta(days=1)
    dr.run(late)
    assert sent and sent[0].startswith("🔔 Продайте Сбербанк") and "сигнал не дошёл" in sent[0]


def test_run_no_signals_on_weekend(monkeypatch):
    sent = _setup_run(monkeypatch, {"SBER": [{"announced": "2026-01-10", "record_date": "2026-09-22", "amount": 30.0}]})
    r = dr.run(date(2026, 11, 14))
    assert r["buys"] == 0 and sent == []


def test_run_first_seen_announcement_blocks_same_day_buy(monkeypatch):
    """Выплата без даты объявления: датой считается день, когда агент её впервые увидел — покупать в этот же день нельзя."""
    record = "2026-09-22"
    today = _buy_day_for(record)
    sent = _setup_run(monkeypatch, {"SBER": [{"announced": None, "record_date": record, "amount": 30.0}]})
    r = dr.run(today)
    assert r["buys"] == 0 and sent == []
    assert db.get_state(dr.STATE_KEY)["first_seen"][f"SBER:{record}"] == today.isoformat()


def test_run_site_down_uses_yesterdays_table(monkeypatch):
    record = "2026-09-22"
    today = _buy_day_for(record)
    divs = {"SBER": [{"announced": "2026-01-10", "record_date": record, "amount": 30.0}]}
    sent = _setup_run(monkeypatch, divs)
    # вчерашний запуск (в выходной ничего не покупает, но запоминает таблицу)
    yesterday = today - timedelta(days=1)
    dr.run(date(2026, 9, 5) if False else yesterday)
    sent.clear()
    db.set_state(dr.STATE_KEY, {"positions": {}, "last_good": {"SBER": {"day": yesterday.isoformat(), "items": divs["SBER"]}}})
    monkeypatch.setattr(dr, "fetch_dividends", lambda secid: None)
    r = dr.run(today)
    assert r["stale"] == ["SBER"] and r["buys"] == 1 and r["errors"] == []


def test_run_site_down_without_history_is_error_not_buy(monkeypatch):
    sent = _setup_run(monkeypatch, {})
    r = dr.run(TODAY)
    assert r["buys"] == 0 and r["errors"] == ["dohod.ru SBER"]


def test_run_paused_does_not_buy(monkeypatch):
    record = "2026-09-22"
    sent = _setup_run(monkeypatch, {"SBER": [{"announced": "2026-01-10", "record_date": record, "amount": 30.0}]})
    _live(monkeypatch, [1, 1, 1, 1, -1, -1, -1, -1])
    r = dr.run(_buy_day_for(record))
    assert r["buys"] == 0 and sent == []
    # В паузе сигнал тихо пишется в журнал (shadow_hypothesis), не попадает в открытые позиции и карточки
    with db.get_conn() as c:
        rows = c.execute("SELECT source_type, in_stats, signal_type FROM sent_ideas").fetchall()
    assert len(rows) == 1 and tuple(rows[0]) == ("shadow_hypothesis", 1, dr.SIGNAL)
    assert db.get_state(dr.STATE_KEY)["positions"] == {}


def test_run_moved_record_date_moves_sell_day(monkeypatch):
    record = "2026-09-22"
    divs = {"SBER": [{"announced": "2026-01-10", "record_date": record, "amount": 30.0}]}
    sent = _setup_run(monkeypatch, divs)
    today = _buy_day_for(record)
    dr.run(today)
    _hold_secid()
    sent.clear()
    new_record = "2026-09-15"
    divs["SBER"] = [{"announced": "2026-01-10", "record_date": new_record, "amount": 30.0}]
    nxt = dr.previous_trading_day(today) if False else today + timedelta(days=1)
    while not dr.is_trading_day(nxt):
        nxt += timedelta(days=1)
    r = dr.run(nxt)
    assert r["warnings"] == 1 and "сдвинули на 15.09.2026" in sent[0]
    (pos,) = db.get_state(dr.STATE_KEY)["positions"].values()
    assert pos["record_date"] == new_record and pos["sell_day"] == mh._last_cum_day(new_record)


def test_run_cancelled_dividend_warns_once(monkeypatch):
    record = "2026-09-22"
    divs = {"SBER": [{"announced": "2026-01-10", "record_date": record, "amount": 30.0}]}
    sent = _setup_run(monkeypatch, divs)
    today = _buy_day_for(record)
    dr.run(today)
    _hold_secid()
    sent.clear()
    divs["SBER"] = []
    nxt = today + timedelta(days=1)
    while not dr.is_trading_day(nxt):
        nxt += timedelta(days=1)
    assert dr.run(nxt)["warnings"] == 1
    assert "больше не показан" in sent[0]
    assert dr.run(nxt)["warnings"] == 0     # второй раз не шлём


def test_run_empty_index_reported(monkeypatch):
    _setup_run(monkeypatch, {}, members=())
    assert dr.run(TODAY)["errors"] == ["состав IMOEX пуст"]


def test_run_bear_blocks_buy_logs_shadow_and_keeps_sell(monkeypatch):
    import market_regime
    record_buy = "2026-09-22"
    today = _buy_day_for(record_buy)
    sent = _setup_run(monkeypatch, {"SBER": [{"announced": "2026-01-10", "record_date": record_buy, "amount": 30.0}]})

    # В бычьем режиме покупка проходит как обычно
    monkeypatch.setattr(market_regime, "is_bear", lambda d=None: False)
    r_bull = dr.run(today)
    assert r_bull["buys"] == 1 and len(sent) == 1
    assert len(db.get_trades()) == 1
    assert len(db.get_state(dr.STATE_KEY)["positions"]) == 1
    _hold_secid()  # иначе промежуточные прогоны тихо закроют сигнал без TG

    # Новый кандидат в медвежьем режиме не покупается (ни Telegram, ни positions, ни trades), а пишется тихо в shadow_hypothesis
    sent.clear()
    record_bear = "2026-09-24"
    bear_day = _buy_day_for(record_bear)
    monkeypatch.setattr(
        dr, "fetch_dividends",
        lambda secid: (
            [{"announced": "2026-01-10", "record_date": record_buy, "amount": 30.0}] if secid == "SBER"
            else [{"announced": "2026-01-10", "record_date": record_bear, "amount": 50.0}]
        ),
    )
    monkeypatch.setattr(
        dr, "get_index_constituents",
        lambda idx: [{"secid": "SBER", "name": "Сбербанк"}, {"secid": "GAZP", "name": "Газпром"}],
    )
    monkeypatch.setattr(market_regime, "is_bear", lambda d=None: True)
    r_bear = dr.run(bear_day)
    assert r_bear["buys"] == 0 and sent == []
    assert len(db.get_trades()) == 1
    assert set(db.get_state(dr.STATE_KEY)["positions"].keys()) == {f"SBER:{record_buy}"}
    with db.get_conn() as c:
        shadow = c.execute(
            "SELECT source_type, action, reason, signal_type, secid FROM sent_ideas WHERE source_type = 'shadow_hypothesis'"
        ).fetchall()
    assert len(shadow) == 1
    row = dict(shadow[0])
    assert row["action"] == "🟢 КУПИТЬ (дивидендное ралли, медведь)"
    assert "Медвежий режим рынка — тихая проверка без покупок." in row["reason"]
    assert row["signal_type"] == dr.SIGNAL and row["secid"] == "GAZP"
    # Повторный запуск в медвежьем режиме не дублирует тихую запись
    assert dr.run(bear_day)["buys"] == 0
    with db.get_conn() as c:
        assert c.execute("SELECT COUNT(*) FROM sent_ideas WHERE source_type = 'shadow_hypothesis'").fetchone()[0] == 1

    # Продажа открытой позиции по SBER в медвежьем режиме работает как обычно
    sell_day = date.fromisoformat(mh._last_cum_day(record_buy))
    r_sell = dr.run(sell_day)
    assert r_sell["sells"] == 1 and len(sent) == 1 and sent[0].startswith("🔔 ПРОДАТЬ Сбербанк (SBER) сегодня")


def test_run_market_regime_error_falls_back_to_false(monkeypatch):
    import market_regime
    record = "2026-09-22"
    today = _buy_day_for(record)
    sent = _setup_run(monkeypatch, {"SBER": [{"announced": "2026-01-10", "record_date": record, "amount": 30.0}]})
    monkeypatch.setattr(market_regime, "is_bear", lambda d=None: (_ for _ in ()).throw(RuntimeError("boom")))
    r = dr.run(today)
    assert r["buys"] == 1 and len(sent) == 1
