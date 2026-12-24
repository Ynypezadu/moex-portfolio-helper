"""Тесты тезиса недели (weekly_thesis). Без сети, без настоящих нейросетей, без Telegram."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

import agent_brain
import db
import learning
import market_history as mh
import trades
import weekly_thesis as wt

REAL_GATE = wt.live_gate   # до подмены в фикстуре
MONDAY = date(2026, 11, 16)
NOW = datetime(2026, 11, 16, 8, 0, tzinfo=timezone.utc)  # 11:00 МСК, понедельник
SBER = {"secid": "SBER", "name": "Сбербанк", "sec_type": "stock"}
OFZ = {"secid": "SU26238RMFS4", "name": "ОФЗ 26238", "sec_type": "bond", "nominal": 1000, "matdate": "2041-05-15"}


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "wt.db")

    def _no_llm():
        raise RuntimeError("в тестах настоящая нейросеть запрещена")

    monkeypatch.setattr(agent_brain, "_client", _no_llm)
    import tg_notifier
    monkeypatch.setattr(tg_notifier, "TG_BOT_TOKEN", "")
    monkeypatch.setattr(tg_notifier, "DAILY_DIGEST_ENABLED", True)
    monkeypatch.setenv("WEEKLY_THESIS_MODE", "live")
    # механику нескольких авторов проверяем на трёх; по умолчанию (с 20.11) автор один — см. тесты ниже
    monkeypatch.setenv("WEEKLY_THESIS_AUTHORS", ",".join([wt.ASTRA, agent_brain.MODEL_PRO, wt.ARGON]))
    monkeypatch.delenv("WEEKLY_THESIS_AUTHOR", raising=False)
    monkeypatch.setattr(learning, "regime_snapshot", lambda: {"key_rate": 14.0, "imoex_trend": None})
    monkeypatch.setattr(trades, "get_index_value", lambda index="IMOEX": 2500.0)
    monkeypatch.setattr(trades, "_live_price", lambda item: None)
    monkeypatch.setattr(mh, "get_dividends", lambda secid: [])
    monkeypatch.setattr(wt, "live_gate", lambda: "")   # боевой режим в тестах открыт; сам замок проверяем отдельно
    monkeypatch.setattr(wt, "shared_input", lambda today, now, log=print: shared())
    yield


def shared() -> dict[str, Any]:
    return {"market": ["key_rate — ключевая ставка: 14,00%", "imoex — индекс Мосбиржи: 2500"],
            "number_names": {"key_rate": "ключевая ставка", "imoex": "индекс Мосбиржи", "usdrub": "доллар (курс ЦБ)"},
            "news": ["1. решение ЦБ и ставка / рынок в целом — новостей: 9. «ЦБ намекнул на снижение» (12.11)",
                     "2. налоги и законы / банки и финансы — новостей: 4. «Закон» (11.11)"],
            "news_dates": {1: "2026-11-12", 2: "2026-11-11"}, "portfolio": ["Виды бумаг: ОФЗ 50%"],
            "allowed": {"SBER": SBER, "SU26238RMFS4": OFZ}}


def ctx(**kw: Any) -> dict[str, Any]:
    sh = shared()
    base = {"today": MONDAY, "allowed": sh["allowed"], "news_numbers": {1, 2}, "news_dates": sh["news_dates"],
            "number_names": sh["number_names"], "open": [], "closed": [], "metrics": ["key_rate", "usdrub", "imoex", "price"]}
    base.update(kw)
    return base


def thesis(**kw: Any) -> dict[str, Any]:
    base = {"title": "Ставку снизят в декабре", "theme": "ставка", "ticker": "SBER", "horizon_days": 60, "evidence": [1, "key_rate"],
            "chain": [{"link": "ЦБ снизит ставку", "p": 0.7}, {"link": "у банка вырастет прибыль", "p": 0.65}],
            "p_win": 0.62, "priced_in": "часть в цене", "expected_excess_pct": 6,
            "refute": {"metric": "key_rate", "op": ">=", "value": 14, "by_date": "2026-12-18"},
            "refute_simple": "ЦБ 18.12 оставит ставку", "why_simple": "Ставку, скорее всего, снизят. Банку это даёт прибыль."}
    base.update(kw)
    return base


def quote(sec: dict[str, Any]) -> dict[str, Any]:
    if sec["sec_type"] == "bond":
        return {"price": 60.0, "lot": 1, "step": None, "nominal": 1000}
    return {"price": 340.0, "lot": 10, "step": 0.01, "nominal": None}


def flt(t: Any, **kw: Any) -> str:
    return wt.filter_thesis(t, ctx(**kw), quote)[1]


# --- Раздел 5: фильтр ---------------------------------------------------------------------------

def test_good_thesis_passes():
    fields, why = wt.filter_thesis(thesis(), ctx(), quote)
    assert why == "" and fields["secid"] == "SBER" and fields["horizon_days"] == 60 and fields["theme"] == "ставка"


@pytest.mark.parametrize("change, part", [
    ({"ticker": "XXXX"}, "нет в списке"),
    ({"horizon_days": 30}, "срок"),
    ({"evidence": []}, "опоры"),
    ({"evidence": [7]}, "опоры"),                    # номера 7 во входе не было
    ({"evidence": ["цена на кофе"]}, "опоры"),
    ({"chain": [{"link": "a", "p": 0.9}] * 4}, "звеньев"),
    ({"chain": [{"link": "a"}]}, "вероятности"),
    ({"p_win": 0.59}, "ниже"),
    ({"p_win": 0.68}, "слабого звена"),              # слабое звено 0,65
    ({"expected_excess_pct": 4.9}, "меньше 5%"),
    ({"refute": {"metric": "gold", "op": ">", "value": 1, "by_date": "2026-12-18"}}, "не из списка"),
    ({"refute": {"metric": "key_rate", "op": "≈", "value": 1, "by_date": "2026-12-18"}}, "знака"),
    ({"refute": {"metric": "key_rate", "op": ">", "value": "много", "by_date": "2026-12-18"}}, "числа"),
    ({"refute": {"metric": "key_rate", "op": ">", "value": 14, "by_date": "2026-11-16"}}, "прошла"),
    ({"refute": {"metric": "key_rate", "op": ">", "value": 14, "by_date": "2027-06-01"}}, "позже конца срока"),
    ({"refute": None}, "опровержения нет"),
    ({"why_simple": ""}, "простыми словами"),
])
def test_filter_rejects(change, part):
    assert part in flt(thesis(**change))


def test_ofz_needs_two_percent_and_expensive_lot_rejected():
    assert flt(thesis(ticker="SU26238RMFS4", expected_excess_pct=2.5)) == ""
    assert "меньше 2%" in flt(thesis(ticker="SU26238RMFS4", expected_excess_pct=1.9))
    dear = lambda sec: {"price": 1600.0, "lot": 10, "nominal": None}  # noqa: E731  лот 16 000 ₽
    assert "лот дороже" in wt.filter_thesis(thesis(), ctx(), dear)[1]
    assert "нет цены" in wt.filter_thesis(thesis(), ctx(), lambda sec: None)[1]


def test_open_ticker_or_theme_blocks():
    assert "уже есть открытый" in flt(thesis(), open=[{"id": 1, "ticker": "SBER", "theme": "курс"}])
    assert "тема уже" in flt(thesis(), open=[{"id": 1, "ticker": "GAZP", "theme": "Ставка "}])


def test_same_theme_closed_in_minus_needs_fresh_news():
    closed = [{"theme": "ставка", "closed_at": "2026-11-11", "rules_ret_pct": -6.0}]
    assert flt(thesis(), closed=closed) == ""                       # новость 1 от 12.11 свежее закрытия
    assert "недавно закрылась" in flt(thesis(evidence=[2]), closed=closed)   # новость 2 от 11.11 — не свежее
    assert "недавно закрылась" in flt(thesis(evidence=["key_rate"]), closed=closed)
    old = [{"theme": "ставка", "closed_at": "2026-09-01", "rules_ret_pct": -6.0}]
    assert flt(thesis(evidence=[2]), closed=old) == ""              # старше 8 недель
    plus = [{"theme": "ставка", "closed_at": "2026-11-11", "rules_ret_pct": 3.0}]
    assert flt(thesis(evidence=[2]), closed=plus) == ""


def test_refute_parsing_and_check_day():
    end = wt.add_trading_days(MONDAY, 60)
    ok, why = wt.parse_refute({"metric": "USDRUB", "op": "<", "value": "80,5", "by_date": "2026-12-01"}, ctx(), MONDAY, end)
    assert why == "" and ok == {"metric": "usdrub", "op": "<", "value": 80.5, "by_date": "2026-12-01"}
    assert wt.refute_check_day(ok) == date(2026, 12, 1)
    # решение ЦБ в пятницу действует с понедельника — ставку сверяем на 4 дня позже
    assert wt.refute_check_day({"metric": "key_rate", "by_date": "2026-12-18"}) == date(2026, 12, 22)
    assert wt.parse_refute({"metric": "moexog", "op": "<", "value": 1, "by_date": "2026-12-01"}, ctx(), MONDAY, end)[0] is None


# --- Запуск: автор, критик, поиск ---------------------------------------------------------------

def llm(answers: dict[str, Any], calls: list[tuple[str, str]] | None = None):
    def fake(system, user, model, temperature=0.2, max_tokens=None, **kwargs):
        role = "author" if system == wt.AUTHOR_SYSTEM else "critic" if system == wt.CRITIC_SYSTEM else "fresh"
        if calls is not None:
            calls.append((role, model))
        a = answers.get(role)
        return a(model) if callable(a) else a
    return fake


def ok(data: Any, model: str = "m") -> dict[str, Any]:
    return {"status": "ok", "data": data, "model": model}


PASS_CRITIC = ok({"verdict": "пропустить", "why": "годится"})
PASS_FRESH = ok({"state": "ничего", "what": ""})


def run_with(monkeypatch, author, critic=PASS_CRITIC, fresh=PASS_FRESH, now=NOW, calls=None):
    monkeypatch.setattr(agent_brain, "_call_llm_json_ex", llm({"author": author, "critic": critic, "fresh": fresh}, calls))
    monkeypatch.setattr(wt, "live_quote", quote)
    monkeypatch.setattr(wt.process_answer, "__defaults__", (quote, wt.ask_critic, wt.ask_fresh))
    return wt.run(now)


def test_run_saves_passed_and_filtered(monkeypatch):
    res = run_with(monkeypatch, ok({"theses": [thesis(), thesis(ticker="XXXX", theme="курс")], "portfolio_risks": ["риск"]}))
    assert res["status"] == "ok"
    rows = wt.book()
    assert [(r["status"], r["ticker"]) for r in rows] == [("filtered", "XXXX"), ("passed", "SBER")]
    assert rows[0]["cut_by"].startswith("фильтр:") and rows[0]["entry_date"] is None
    assert rows[1]["mode"] == "live" and rows[1]["raw"]["served_model"] == "m" and rows[1]["entry_date"] == "2026-11-16"
    state = db.get_state(wt.STATE_RUNS)["2026-11-16"][wt.ASTRA]
    assert state["status"] == "ok" and state["passed"] == 1 and state["portfolio_risks"] == ["риск"]
    assert wt.run(NOW)["status"] == "done"          # второй раз за неделю автор не вызывается


def test_manual_archive_authors_use_configured_provider(monkeypatch):
    import llm_providers as providers

    monkeypatch.setenv("WEEKLY_THESIS_MODE", "dry")
    monkeypatch.setenv("WEEKLY_THESIS_AUTHORS", f"{agent_brain.MODEL_PRO},anthropic/claude-opus")
    monkeypatch.setattr(wt, "build_input", lambda *args: ("условия", {}))
    calls = []

    def answer(system, user, model, *, provider, **kwargs):
        calls.append((model, provider))
        return ok({"theses": []}, model=model)

    monkeypatch.setattr(agent_brain, "_call_llm_json_ex", answer)
    assert wt.run(NOW)["status"] == "ok"
    assert calls == [(agent_brain.MODEL_PRO, providers.DEEPSEEK), ("anthropic/claude-opus", providers.ROUTERAI)]


def test_no_ideas_is_normal_answer(monkeypatch):
    res = run_with(monkeypatch, ok({"theses": []}))
    assert res["models"][wt.ASTRA]["status"] == "ok" and wt.book() == []
    assert wt.run(NOW + timedelta(days=1))["status"] == "done"


@pytest.mark.parametrize("bad", [{"status": "truncated", "data": None, "model": "m"}, {"status": "broken", "data": None, "model": "m"},
                                 {"status": "failed", "data": None, "model": "m"}, ok(["не словарь"]), ok({"theses": "нет"})])
def test_broken_answer_retried_next_day_then_week_skipped(monkeypatch, bad):
    assert run_with(monkeypatch, bad)["models"][wt.ASTRA]["status"] == "failed"
    assert wt.book() == []
    calls: list[tuple[str, str]] = []
    res = run_with(monkeypatch, ok({"theses": [thesis()]}), now=NOW + timedelta(days=1), calls=calls)   # вторник — повтор
    assert res["models"][wt.ASTRA]["status"] == "ok" and res["models"][wt.ASTRA]["attempts"] == 2
    assert [r["status"] for r in wt.book()] == ["passed"]


def test_third_day_does_not_run(monkeypatch):
    assert run_with(monkeypatch, {"status": "failed", "data": None, "model": "m"})["status"] == "ok"
    assert run_with(monkeypatch, {"status": "failed", "data": None, "model": "m"}, now=NOW + timedelta(days=1))["status"] == "ok"
    assert run_with(monkeypatch, ok({"theses": [thesis()]}), now=NOW + timedelta(days=2))["status"] == "not_run_day"
    assert wt.book() == []


@pytest.mark.parametrize("critic", [ok({"verdict": "отклонить", "why": "всё в цене"}), {"status": "failed", "data": None, "model": "m"},
                                    {"status": "truncated", "data": None, "model": "m"}, ok({"verdict": ""}), ok("текст")])
def test_critic_closed_by_default(monkeypatch, critic):
    run_with(monkeypatch, ok({"theses": [thesis()]}), critic=critic)
    row = wt.book()[0]
    assert row["status"] == "critic_rejected" and row["cut_by"].startswith("критик:")


@pytest.mark.parametrize("fresh", [ok({"state": "уже случилось", "what": "ставку снизили вчера"}),
                                   ok({"state": "отменено", "what": "заседание перенесли"}), {"status": "failed", "data": None, "model": "m"}])
def test_stale_thesis_not_shown(monkeypatch, fresh):
    run_with(monkeypatch, ok({"theses": [thesis()]}), fresh=fresh)
    row = wt.book()[0]
    assert row["status"] == "stale" and row["cut_by"].startswith("поиск:")


def test_critic_is_other_vendor(monkeypatch):
    calls: list[tuple[str, str]] = []
    run_with(monkeypatch, ok({"theses": [thesis()]}), calls=calls)
    author, critic = calls[0][1], next(m for role, m in calls if role == "critic")
    assert wt.vendor(author) != wt.vendor(critic)
    assert wt.vendor(wt.critic_for("~deepseek/deepseek-v4-pro-latest")) != "deepseek"


def test_not_more_than_three_and_no_repeats(monkeypatch):
    allowed = {t: {"secid": t, "name": t, "sec_type": "stock"} for t in ("A", "B", "C", "D", "E")}
    monkeypatch.setattr(wt, "shared_input", lambda today, now, log=print: {**shared(), "allowed": allowed})
    many = [thesis(ticker=t, theme=f"тема {t}", p_win=p) for t, p in (("A", 0.61), ("B", 0.65), ("C", 0.63), ("D", 0.62))]
    many.append(thesis(ticker="E", theme="тема A"))             # повтор темы в одном ответе
    run_with(monkeypatch, ok({"theses": many}))
    rows = {r["ticker"]: r for r in wt.book()}
    assert [t for t, r in rows.items() if r["status"] == "passed"] == ["B", "C", "D"]   # по убыванию шанса
    assert "больше 3" in rows["A"]["cut_by"] and "повтор" in rows["E"]["cut_by"]


def test_dry_mode_runs_all_authors_and_never_publishes(monkeypatch):
    monkeypatch.setenv("WEEKLY_THESIS_MODE", "dry")
    monkeypatch.delenv("WEEKLY_THESIS_AUTHORS")                          # по умолчанию
    calls: list[tuple[str, str]] = []
    run_with(monkeypatch, ok({"theses": [thesis()]}), calls=calls)
    assert [m for role, m in calls if role == "author"] == wt.authors("dry") and len(wt.authors("dry")) == 1
    assert wt.authors("dry") == [agent_brain.MODEL_PRO]                  # с 20.11 один автор — V4 Pro
    assert {r["mode"] for r in wt.book()} == {"dry"} and len(wt.book()) == 1
    assert wt.publish(NOW, quote) == 0 and (db.get_state("tg_queue") or []) == []
    assert db.get_visible_cards() == []


def test_off_mode_does_nothing(monkeypatch):
    monkeypatch.setenv("WEEKLY_THESIS_MODE", "off")
    assert wt.run(NOW) == {"status": "off"} and wt.publish(NOW, quote) == 0


def test_weekend_and_holiday_first_day():
    assert wt.week_day_number(date(2026, 11, 14)) == 0             # суббота
    assert wt.week_day_number(date(2026, 11, 4)) == 0              # праздник в среду
    assert wt.week_day_number(date(2026, 11, 5)) == 3
    assert wt.week_day_number(date(2027, 2, 23)) == 0 and wt.week_day_number(date(2027, 2, 24)) == 2


# --- Раздел 6: показ ----------------------------------------------------------------------------

def publish_one(monkeypatch, q=quote, **kw):
    run_with(monkeypatch, ok({"theses": [thesis(**kw)]}))
    return wt.publish(NOW + timedelta(hours=5), q)


def test_publish_recounts_quantity_and_stop_at_send_time(monkeypatch):
    later = lambda sec: {"price": 352.4, "lot": 10, "step": 0.01, "nominal": None}  # noqa: E731  цена к 15:50 ушла
    assert publish_one(monkeypatch, later) == 1
    text = db.get_state("tg_queue")[0]["text"]
    lines = text.split("\n")
    assert lines[0] == "💡 Тезис недели"
    assert lines[1] == "Купить 20 шт. «Сбербанк» (≈7 048 ₽) примерно на 3 месяца."   # вниз до целых лотов в пределах 10 000
    assert lines[3] == "Стоп-заявка в ВТБ: 324,21 ₽ (−8%)."
    assert lines[4] == "Скажу продать раньше, если: ЦБ 18.12 оставит ставку."
    assert lines[5] == "Эксперимент, малая сумма." and "62%" not in text
    row = wt.book()[0]
    assert row["status"] == "shown" and row["stop_pct"] == 8.0 and row["entry_date"] == "2026-11-16"
    idea = db.get_idea(row["idea_id"])
    assert idea["signal_type"] == "weekly_thesis" and idea["source_type"] == "market_idea" and idea["horizon_days"] == 60
    assert idea["entry_price"] == 352.4 and idea["tg_sent"] == 3     # карточка только на сайте, в Telegram — наш текст
    assert learning.should_show(idea)                                 # тихий режим её не прячет
    assert wt.publish(NOW + timedelta(hours=5), later) == 0           # второй раз не шлём


def test_publish_during_breaker_pause_skips_new_quote_and_leaves_pending(monkeypatch):
    run_with(monkeypatch, ok({"theses": [thesis()]}))
    monkeypatch.setattr(learning, "breaker_status", lambda signal: {"paused": signal == wt.SIGNAL})
    calls = []
    assert wt.publish(NOW + timedelta(hours=5), lambda sec: calls.append(sec)) == 0
    assert calls == []
    assert wt.book()[0]["status"] == "passed"
    assert db.get_state("tg_queue") is None


def test_dividend_inside_horizon_widens_stop(monkeypatch):
    monkeypatch.setattr(mh, "get_dividends", lambda secid: [{"record_date": "2026-12-10", "amount": 17.0},
                                                            {"record_date": "2027-07-10", "amount": 30.0}])
    assert publish_one(monkeypatch) == 1
    assert wt.book()[0]["stop_pct"] == 13.0                           # 8% + 17 / 340
    assert "(−13%)" in db.get_state("tg_queue")[0]["text"]
    assert wt.stop_pct("stock", "SBER", 340.0, MONDAY, 20, lambda s: [{"record_date": "2027-01-20", "amount": 17.0}]) == 8.0
    assert wt.stop_pct("bond", "SU26238RMFS4", 60.0, MONDAY, 60) == 4.0


def test_ofz_message(monkeypatch):
    assert publish_one(monkeypatch, ticker="SU26238RMFS4", horizon_days=20, expected_excess_pct=3,
                       refute={"metric": "usdrub", "op": ">", "value": 90, "by_date": "2026-12-01"}) == 1
    lines = db.get_state("tg_queue")[0]["text"].split("\n")
    assert lines[1] == "Купить 16 шт. «ОФЗ 26238» (≈9 600 ₽) примерно на месяц."
    assert lines[3] == "Стоп-заявка в ВТБ: 57,6% номинала (−4%)."


def test_publish_waits_for_price_then_gives_up(monkeypatch):
    assert publish_one(monkeypatch, lambda sec: None) == 0
    assert wt.book()[0]["status"] == "passed"
    wt.update_row(wt.book()[0]["id"], created_at=NOW.isoformat())
    assert wt.publish(NOW + timedelta(days=14, hours=5), lambda sec: None) == 0
    assert wt.book()[0]["status"] == "filtered"


# --- Сделка, стоп и «продать» -------------------------------------------------------------------

def open_trade(monkeypatch, row_id: int) -> int:
    monkeypatch.setattr(trades, "_live_price", lambda item: 340.0)
    monkeypatch.setattr(trades, "get_index_value", lambda index="IMOEX": 2500.0)
    trade_id = trades.open_from_idea(wt.book()[0]["idea_id"], 30)
    assert trade_id
    return trade_id


def test_trade_takes_thesis_stop_and_mutes_generic_horizon(monkeypatch):
    publish_one(monkeypatch)
    trade = db.get_trade(open_trade(monkeypatch, 1))
    assert trade["stop_pct"] == 8.0 and trade["alerts_sent"] == "horizon"
    v = trades.view({**trade, "last_price": 340.0 * 0.93})            # −7%: обычный стоп −5% молчит
    assert trades._alerts_for(v) == []
    v = trades.view({**trade, "last_price": 340.0 * 0.915})
    assert [k for k, _ in trades._alerts_for(v)] == ["stop"]
    plain = trades.view({**trade, "stop_pct": None, "last_price": 340.0 * 0.94})
    assert [k for k, _ in trades._alerts_for(plain)] == ["stop"]     # у обычных сделок стоп прежний, −5%


def test_sell_only_with_open_trade(monkeypatch):
    publish_one(monkeypatch)
    import tg_notifier
    sent = []
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda text, **kw: sent.append(text) or True)
    db.set_state("tg_queue", [])
    wt.update_row(1, rules_exit="refute", refute_state="fired")
    # После публикации сделка открыта сама, как предположение (assumed-trades.md); «Не покупал» — молчим
    assert trades.entry_state(wt.book()[0]["idea_id"]) == "assumed"
    assert trades.decline_by_idea(wt.book()[0]["idea_id"])
    assert wt.sell_messages() == 0 and db.get_state("tg_queue") == []     # пользователь не покупал — молчим
    trade_id = open_trade(monkeypatch, 1)                                  # «Принял» со штуками — настоящая сделка
    assert wt.sell_messages() == 1
    assert sent[-1] == "💡 Тезис по «Сбербанк» не сбылся (ЦБ 18.12 оставит ставку) — продать."
    assert wt.sell_messages() == 0                                         # один раз
    wt.update_row(1, sell_sent="", rules_exit="term")
    trades.close(trade_id, 350.0)
    assert wt.sell_messages() == 0                                         # сделка закрыта — молчим


@pytest.mark.parametrize("basis", ["assumed", "unclear"])
def test_sell_has_caveat_until_portfolio_confirms(monkeypatch, basis):
    # Портфель покупку не подтвердил — «продать» с оговоркой, и выход записан предположением
    publish_one(monkeypatch)
    import tg_notifier
    sent = []
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda text, **kw: sent.append(text) or True)
    db.set_state("tg_queue", [])
    trade = trades.trade_for_idea(wt.book()[0]["idea_id"])
    db.set_trade_fields(trade["id"], basis=basis)
    wt.update_row(1, rules_exit="term")
    assert wt.sell_messages() == 1
    assert sent[-1] == "💡 Срок тезиса по «Сбербанк» вышел — продать (если покупали по сигналу)."


def test_term_message_and_stop_goes_through_trades(monkeypatch):
    publish_one(monkeypatch)
    open_trade(monkeypatch, 1)
    import tg_notifier
    sent = []
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda text, **kw: sent.append(text) or True)
    db.set_state("tg_queue", [])
    wt.update_row(1, rules_exit="stop")
    assert wt.sell_messages() == 0                                         # стоп — подсказка trades.py, не наша
    wt.update_row(1, rules_exit="term")
    assert wt.sell_messages() == 1 and sent[-1] == "💡 Срок тезиса по «Сбербанк» вышел — продать."


# --- Раздел 7: результат считает код ------------------------------------------------------------

def bars(start: date, closes: list[float]) -> list[dict[str, Any]]:
    out, day = [], start
    for c in closes:
        while not wt.is_trading_day(day):
            day += timedelta(days=1)
        out.append({"trade_date": day.isoformat(), "close": c, "tr": c})
        day += timedelta(days=1)
    return out


def tracked(monkeypatch, closes: list[float], bench: list[float] | None = None, key_rate: float = 14.0,
            patch: dict[int, dict[str, float]] | None = None, **row: Any) -> dict[str, Any]:
    series = {"SBER": bars(MONDAY, closes), "MCFTR": bars(MONDAY, bench or [100.0] * len(closes))}
    for i, extra in (patch or {}).items():
        series["SBER"][i].update(extra)
    monkeypatch.setattr(mh, "get_series", lambda secid, kind, start=None, refresh=True: series[secid])
    import moex_client
    monkeypatch.setattr(moex_client, "get_key_rate_history", lambda start: [("2026-01-01", 14.0), ("2026-12-21", key_rate)])
    base = {"id": 1, "secid": "SBER", "sec_type": "stock", "horizon_days": 20, "entry_date": MONDAY.isoformat(),
            "raw": thesis(horizon_days=20)}
    base.update(row)
    return wt.track_row(base, series["SBER"][-1]["trade_date"], {})


def test_track_open_thesis_shows_result_so_far(monkeypatch):
    out = tracked(monkeypatch, [100, 101, 103], bench=[100, 100, 101])
    assert out["entry_price"] == 100 and out["stop_pct"] == 8.0
    assert out["now_ret_pct"] == 3.0 and out["now_excess_pct"] == 2.0 and "rules_exit" not in out


def test_track_stop_exit(monkeypatch):
    out = tracked(monkeypatch, [100, 97, 91.5, 99, 105])
    assert out["rules_exit"] == "stop" and out["rules_ret_pct"] == -8.5 and out["rules_excess_pct"] == -9.0
    assert out["rules_exit_date"] == out["closed_at"] == "2026-11-18" and "hold_ret_pct" not in out


def test_track_term_exit_and_hold_result(monkeypatch):
    closes = [100.0] + [100 + k * 0.5 for k in range(1, 21)]
    out = tracked(monkeypatch, closes, bench=[100.0] * 20 + [104.0])
    assert out["rules_exit"] == "term" and out["rules_ret_pct"] == 10.0
    assert out["hold_ret_pct"] == 10.0 and out["hold_bench_pct"] == 4.0 and out["hold_excess_pct"] == 5.5   # −0,5% издержки
    assert out["cash_pct"] == round(14.0 * 28 / 365, 2)              # «ничего не делать»: деньги под ключевую ставку


def test_track_refute_fires_after_cb_meeting(monkeypatch):
    full = [100.0] * 40
    dates = [b["trade_date"] for b in bars(MONDAY, full)]
    k = dates.index("2026-12-22")
    raw = thesis(horizon_days=60)
    first = tracked(monkeypatch, full[:k + 1], horizon_days=60, raw=raw)     # ставка осталась 14 → «>= 14» сработало
    assert first["refute_state"] == "fired" and first["refute_date"] == "2026-12-22" and first["refute_seen"] == "2026-12-22"
    assert "rules_exit" not in first                                         # решение — не раньше дня, когда увидели данные
    seen = {"refute_state": "fired", "refute_date": "2026-12-22", "refute_seen": "2026-12-22"}
    out = tracked(monkeypatch, full[:k + 3], horizon_days=60, raw=raw, **seen)
    assert out["rules_exit"] == "refute" and out["rules_exit_date"] == dates[k + 1]      # закрытие СЛЕДУЮЩЕГО бара
    late = tracked(monkeypatch, full[:k + 6], horizon_days=60, raw=raw, **{**seen, "refute_seen": dates[k + 3]})
    assert late["rules_exit_date"] == dates[k + 4]                           # данные пришли поздно — выход ещё позже
    out = tracked(monkeypatch, full, key_rate=13.0, horizon_days=60, raw=raw)  # ставку снизили — тезис жив
    assert out["refute_state"] == "passed" and "rules_exit" not in out
    early = tracked(monkeypatch, full[:20], horizon_days=60, raw=raw)        # до 22.12 не проверяем
    assert "refute_state" not in early


def test_track_writes_book_and_lessons_need_twenty(monkeypatch):
    run_with(monkeypatch, ok({"theses": [thesis(horizon_days=20)]}))
    series = {"SBER": bars(MONDAY, [100.0] * 25), "MCFTR": bars(MONDAY, [100.0] * 25)}
    monkeypatch.setattr(mh, "get_series", lambda secid, kind, start=None, refresh=True: series[secid])
    import moex_client
    monkeypatch.setattr(moex_client, "get_key_rate_history", lambda start: [("2026-01-01", 14.0)])
    res = wt.track(datetime(2026, 12, 25, 8, 0, tzinfo=timezone.utc))
    row = wt.book()[0]
    assert res["updated"] == 1 and row["rules_exit"] == "term" and row["hold_excess_pct"] == -0.5
    assert wt.lessons_lines(wt.book()) == []                                # мало закрытых — калибровки нет
    many = [{"p_win": 0.62, "hold_excess_pct": 1.0 if k < 8 else -1.0} for k in range(20)]
    assert wt.lessons_lines(many) == ["Оценка шанса 0,60–0,70: обогнали индекс 8 из 20."]


# --- Вход автора --------------------------------------------------------------------------------

def test_news_lines_grouped_numbered_and_filtered():
    now = datetime(2026, 11, 16, 8, 0, tzinfo=timezone.utc)
    rows = [("ЦБ намекнул на снижение ставки", "новость", "решение ЦБ и ставка", "рынок в целом", "2026-11-12"),
            ("ЦБ: инфляция замедляется", "новость", "решение ЦБ и ставка", "рынок в целом", "2026-11-13"),
            ("Индекс вырос на 1%", "итог торгов", "прочее", "рынок в целом", "2026-11-13"),
            ("Мой портфель за месяц", "личный пост", "отчётность", "другое", "2026-11-13"),
            ("ВСУ нанесли удар по НПЗ", "новость", "санкции и геополитика", "нефть и газ", "2026-11-13"),
            ("Сбер отчитался", "новость", "отчётность", "банки и финансы", "2026-11-13")]
    with db.get_conn() as conn:
        for n, (title, kind, event, area, pub) in enumerate(rows):
            conn.execute("INSERT INTO news_forms (news_key, title, kind, event, area, published, created_at) VALUES (?,?,?,?,?,?,?)",
                         (f"k{n}", title, kind, event, area, pub, "2026-11-13T10:00:00+00:00"))
        conn.execute("INSERT INTO news_forms (news_key, title, kind, event, area, published, created_at) VALUES (?,?,?,?,?,?,?)",
                     ("old", "Старая новость", "новость", "налоги и законы", "другое", "2026-10-01", "2026-10-01T10:00:00+00:00"))
    lines, dates = wt.news_lines(now)
    assert len(lines) == 2 and lines[0].startswith("1. решение ЦБ и ставка / рынок в целом — новостей: 2.")
    assert "«ЦБ: инфляция замедляется» (13.11); «ЦБ намекнул на снижение ставки» (12.11)" in lines[0]
    assert lines[1].startswith("2. отчётность / банки и финансы") and dates == {1: "2026-11-13", 2: "2026-11-13"}
    assert not any("ВСУ" in line or "портфель" in line or "Индекс вырос" in line for line in lines)


def test_build_input_has_all_sections_and_only_readable_metrics(monkeypatch):
    text, c = wt.build_input(MONDAY, NOW, wt.ASTRA, "live", shared())
    for head in ("ЦИФРЫ РЫНКА", "НОВОСТИ НЕДЕЛИ", "ПОРТФЕЛЬ", "ОТКРЫТЫЕ ТЕЗИСЫ", "ЗАКРЫТЫЕ ТЕЗИСЫ", "УРОКИ", "РАЗРЕШЁННЫЕ БУМАГИ — акции",
                 "РАЗРЕШЁННЫЕ БУМАГИ — ОФЗ", "РАЗРЕШЁННЫЕ ИЗМЕРИТЕЛИ"):
        assert head in text
    assert c["metrics"] == ["key_rate", "usdrub", "imoex", "price"]         # cnyrub и отраслевых сегодня прочитать не удалось
    assert "SBER (Сбербанк)" in text and "SU26238RMFS4 (ОФЗ 26238, до 2041)" in text
    monkeypatch.setattr(wt, "MAX_INPUT_CHARS", 100)
    big = {**shared(), "news": [f"{n}. тема — новостей: 1. «x»" for n in range(1, 31)]}
    _, c2 = wt.build_input(MONDAY, NOW, wt.ASTRA, "live", big)
    assert c2["news_numbers"] == set(range(1, 6))                          # обрезанные темы — не опора


def test_author_sees_own_open_theses_and_states_are_saved(monkeypatch):
    publish_one(monkeypatch)
    text, c = wt.build_input(MONDAY + timedelta(days=7), NOW, wt.ASTRA, "live", shared())
    assert "id 1: «Ставку снизят в декабре»" in text and [r["id"] for r in c["open"]] == [1]
    answer = {"theses": [], "open_theses": [{"id": 1, "state": "причина ослабла", "why": "ЦБ ужесточил тон"}, {"id": 99, "state": "жив"}]}
    wt.process_answer(answer, wt.ASTRA, "m", "live", c, "2026-11-23", [], quote)
    assert wt.book()[0]["author_state"] == "причина ослабла: ЦБ ужесточил тон"
    assert (db.get_state("tg_queue") or [{}])[-1].get("text", "").startswith("💡 Тезис недели")   # оценка автора в Telegram не идёт


def test_site_view(monkeypatch):
    assert wt.site_view() is None
    run_with(monkeypatch, ok({"theses": [thesis(), thesis(ticker="XXXX", theme="курс")]}))
    view = wt.site_view()
    items = view["weeks"][0]["models"][0]["items"]
    assert view["total"] == 2 and [i["status_word"] for i in items] == ["отсёк фильтр", "прошёл проверки"]
    assert items[1]["chain"][0] == "ЦБ снизит ставку (0.7)"


# --- Вызов нейросети: обрезанный и сломанный ответ ----------------------------------------------

def fake_client(content: str, finish: str = "stop", seen: dict[str, Any] | None = None):
    def create(**kw):
        if seen is not None:
            seen.update(kw)
        return SimpleNamespace(model="served-1", usage=SimpleNamespace(prompt_tokens=0, completion_tokens=0),
                               choices=[SimpleNamespace(finish_reason=finish, message=SimpleNamespace(content=content))])
    return lambda *args: SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))


def test_call_llm_json_ex_statuses(monkeypatch):
    monkeypatch.setattr(agent_brain, "_llm_available", lambda *args: True)
    seen: dict[str, Any] = {}
    monkeypatch.setattr(agent_brain, "_client", fake_client('```json\n{"theses": []}\n```', seen=seen))
    assert agent_brain._call_llm_json_ex("s", "u", "deepseek-flash", temperature=0.3, max_tokens=8000) == {"status": "ok", "data": {"theses": []}, "model": "served-1"}
    assert seen["max_tokens"] == 8000 and seen["temperature"] == 0.3
    monkeypatch.setattr(agent_brain, "_client", fake_client('{"theses": [{"title": "обор', finish="length"))
    assert agent_brain._call_llm_json_ex("s", "u", "deepseek-flash")["status"] == "truncated"
    monkeypatch.setattr(agent_brain, "_client", fake_client("Извините, не могу"))
    assert agent_brain._call_llm_json_ex("s", "u", "deepseek-flash")["status"] == "broken"

    def boom(*args):
        raise RuntimeError("сеть")
    monkeypatch.setattr(agent_brain, "_client", boom)
    assert agent_brain._call_llm_json_ex("s", "u", "deepseek-flash")["status"] == "failed"
    monkeypatch.setattr(agent_brain, "_llm_available", lambda *args: False)
    assert agent_brain._call_llm_json_ex("s", "u", "deepseek-flash")["status"] == "unavailable"


# --- Исправления после аудита -------------------------------------------------------------------

def test_unknown_lot_cuts_thesis_and_live_quote_gives_none(monkeypatch):
    nolot = lambda sec: {"price": 340.0, "lot": None, "step": None, "nominal": None}  # noqa: E731
    assert "не сообщила лот" in wt.filter_thesis(thesis(), ctx(), nolot)[1]
    import moex_client
    monkeypatch.setattr(moex_client, "get_market_data", lambda *a, **k: {"live_price": 340.0})
    monkeypatch.setattr(moex_client, "get_lot_info", lambda *a, **k: {"lot": None, "step": None})
    q = wt.live_quote(SBER)
    assert q["lot"] is None and q["step"] is None and q["price"] == 340.0


@pytest.mark.parametrize("ev", [[float("nan")], [float("inf")], [float("-inf")]])
def test_nan_inf_evidence_and_horizon_do_not_raise(ev):
    assert wt.check_evidence(ev, ctx()) == (False, [])
    assert "опоры" in flt(thesis(evidence=ev))
    assert "срок" in flt(thesis(horizon_days=float("inf"))) and "срок" in flt(thesis(horizon_days=float("nan")))


def test_bad_open_theses_id_and_broken_thesis_do_not_stop_processing(monkeypatch):
    publish_one(monkeypatch)
    c = ctx(open=wt.book("WHERE status = 'shown'"))
    answer = {"theses": [thesis(ticker="SU26238RMFS4", theme="облигации"), thesis(theme="другая")],
              "open_theses": [{"id": [1], "state": "жив"}, {"id": {"a": 1}, "state": "жив"}, {"id": 1, "state": "ослабла"}]}

    def flaky(t, ctx_, price_fn):
        if t.get("ticker") == "SU26238RMFS4":
            raise KeyError("x")
        return real(t, ctx_, price_fn)
    real = wt.filter_thesis
    monkeypatch.setattr(wt, "filter_thesis", flaky)
    counts = wt.process_answer(answer, wt.ASTRA, "m", "live", c, "2026-11-23", [], quote, lambda *a: {"pass": True}, lambda *a: {"pass": True})
    rows = wt.book("WHERE week = '2026-11-23'")
    assert counts["total"] == 2 and counts["filtered"] >= 1
    assert any(r["status"] == "filtered" and r["cut_by"] == "фильтр: ошибка разбора: KeyError" for r in rows)
    assert wt.book("WHERE id = 1")[0]["author_state"].startswith("ослабла")


def test_author_exception_marks_failed_no_repeat_and_others_continue(monkeypatch):
    monkeypatch.setenv("WEEKLY_THESIS_MODE", "dry")
    first, *rest = wt.authors("dry")
    calls: list[str] = []

    def boom(answer, model, *a, **k):
        if model == first:
            wt.save_row({"week": "2026-11-16", "llm_model": model, "mode": "dry", "title": "частично", "status": "filtered"})
            raise RuntimeError("упало")
        return {"total": 0, "filtered": 0, "critic_rejected": 0, "stale": 0, "passed": 0}
    monkeypatch.setattr(wt, "process_answer", boom)

    def author(system, user, model, **k):
        calls.append(model)
        return ok({"theses": []})
    monkeypatch.setattr(agent_brain, "_call_llm_json_ex", author)
    res = wt.run(NOW)
    state = db.get_state(wt.STATE_RUNS)["2026-11-16"]
    assert res["status"] == "ok" and state[first]["status"] == "failed" and state[first]["no_retry"] and "RuntimeError" in state[first]["why"]
    assert all(state[m]["status"] == "ok" for m in rest)
    wt.run(NOW + timedelta(days=1))                           # вторник: упавшего автора повторно не зовём
    assert calls.count(first) == 1 and len(calls) == len(wt.authors("dry"))


def test_author_failure_before_answer_may_retry(monkeypatch):
    def bad_input(*a, **k):
        raise ValueError("нет входа")
    monkeypatch.setattr(wt, "build_input", bad_input)
    assert wt.run(NOW)["models"][wt.ASTRA]["status"] == "failed"
    assert not db.get_state(wt.STATE_RUNS)["2026-11-16"][wt.ASTRA].get("no_retry")


def test_empty_choices_is_broken(monkeypatch):
    monkeypatch.setattr(agent_brain, "_llm_available", lambda *args: True)
    empty = SimpleNamespace(model="m", usage=SimpleNamespace(prompt_tokens=0, completion_tokens=0), choices=[])
    monkeypatch.setattr(agent_brain, "_client", lambda *args: SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **k: empty))))
    assert agent_brain._call_llm_json_ex("s", "u", "deepseek-flash")["status"] == "broken"


def test_metric_cache_keeps_start_per_thesis(monkeypatch):
    def series(code, kind, start):
        # ряд начинается не раньше start, как у настоящего запроса
        return [{"trade_date": d, "close": float(i)} for i, d in enumerate(
            (date(2026, 10, 1) + timedelta(days=k)).isoformat() for k in range(80)) if d >= start]
    monkeypatch.setattr(mh, "get_series", series)
    cache: dict[Any, Any] = {}
    late = wt.metric_value("imoex", None, None, "2026-12-15", cache)   # start 2026-11-05
    early = wt.metric_value("imoex", None, None, "2026-11-20", cache)  # start 2026-10-11 — раньше первого
    assert late is not None and early is not None
    assert wt.metric_value("price", "SBER", "stock", "2026-12-15", cache) is not None
    assert wt.metric_value("price", "SBER", "stock", "2026-11-20", cache) is not None


def test_input_saved_per_week_and_model_trimmed_to_eight_weeks(monkeypatch):
    monkeypatch.setenv("WEEKLY_THESIS_MODE", "dry")
    run_with(monkeypatch, ok({"theses": []}))
    store = db.get_state(wt.STATE_INPUT)
    assert set(store["2026-11-16"]) == set(wt.authors("dry"))           # авторы не перезаписывают друг друга
    for k in range(10):
        wt._save_input(f"2027-01-{k + 1:02d}", "m", "t")
    store = db.get_state(wt.STATE_INPUT)
    assert len(store) == 8 and "2026-11-16" not in store and store["2027-01-10"] == {"m": "t"}


def _put_news(rows: list[tuple[str, str, str, str]]) -> None:
    with db.get_conn() as conn:
        for n, (title, event, area, pub) in enumerate(rows):
            conn.execute("INSERT INTO news_forms (news_key, title, kind, event, area, published, created_at) VALUES (?,?,?,?,?,?,?)",
                         (f"n{n}", title, "новость", event, area, pub, "2026-11-13T10:00:00+00:00"))


def test_news_quota_other_area_econ_order_dedup_and_combat():
    now = datetime(2026, 11, 16, 8, 0, tzinfo=timezone.utc)
    rows = []
    for k in range(8):                                   # 8 областей одного медленного события — больше квоты
        rows += [(f"Инфляция {k} {j} замедлилась", "инфляция и макроданные", f"область{k}", "2026-11-13") for j in range(3)]
    rows += [("Эмитент перенёс купон", "долг и рейтинг", "банки и финансы", "2026-11-12")]
    rows += [(f"Мелочь номер {j}", "налоги и законы", "другое", "2026-11-12") for j in range(4)]   # «другое» < 5 — шум
    rows += [("Парад на площади", "санкции и геополитика", "рынок в целом", "2026-11-13"),
             ("Новые санкции против экспорта нефти", "санкции и геополитика", "рынок в целом", "2026-11-11"),
             ("Парад на площади", "санкции и геополитика", "рынок в целом", "2026-11-12"),
             ("Парад на ПЛОЩАДИ!", "санкции и геополитика", "рынок в целом", "2026-11-10")]
    rows += [("Беспилотник сбит над областью", "санкции и геополитика", "рынок в целом", "2026-11-13"),
             ("Объявили опасность атаки", "санкции и геополитика", "рынок в целом", "2026-11-13"),
             ("ПВО сбила цели, мирные жители целы", "санкции и геополитика", "рынок в целом", "2026-11-13")]
    _put_news(rows)
    lines, dates = wt.news_lines(now)
    assert sum(1 for ln in lines if " инфляция и макроданные /" in " " + ln.split(". ", 1)[1]) == wt.MAX_PER_EVENT
    assert any("долг и рейтинг" in ln for ln in lines)             # другое событие попало вперёд квоты
    assert not any("Мелочь" in ln for ln in lines)
    sanc = next(ln for ln in lines if "санкции и геополитика" in ln)
    assert "новостей: 4." in sanc and sanc.index("санкции против экспорта") < sanc.index("Парад")
    assert sanc.lower().count("парад") == 1                      # почти одинаковые заголовки схлопнуты
    assert not any("Беспилотник" in ln or "опасность" in ln or "мирные" in ln for ln in lines)
    assert dates[lines.index(sanc) + 1] == "2026-11-13"


# --- Правки после стороннего аудита (13.11) -------------------------------------------------------

def test_stop_uses_intraday_low_gap_and_close_fallback(monkeypatch):
    closes = [100, 101, 103, 104]
    out = tracked(monkeypatch, closes, patch={1: {"low": 90.0, "open": 99.0}})
    assert out["rules_exit"] == "stop" and out["rules_exit_basis"] == "stop_order" and out["rules_exit_price"] == 92.0
    assert out["rules_ret_pct"] == -8.0                                    # tr пересчитан по цене выхода (92), а не по закрытию 101
    gap = tracked(monkeypatch, closes, patch={1: {"low": 84.0, "open": 85.0}})
    assert gap["rules_exit_price"] == 85.0 and gap["rules_ret_pct"] == -15.0   # гэп вниз — выход по открытию
    calm = tracked(monkeypatch, closes, patch={1: {"low": 95.0, "open": 99.0}})
    assert "rules_exit" not in calm                                        # внутри дня до стопа не дошло
    plain = tracked(monkeypatch, [100, 91.5, 99])
    assert plain["rules_exit"] == "stop" and plain["rules_exit_basis"] == "close" and plain["rules_exit_price"] == 91.5


def test_stale_metric_value_is_not_accepted(monkeypatch):
    closes = [100.0] * 40
    old = lambda start: [("2026-10-01", 14.0)]   # noqa: E731  последняя ставка старше 45 дней
    import moex_client
    series = {"SBER": bars(MONDAY, closes), "MCFTR": bars(MONDAY, closes)}
    monkeypatch.setattr(mh, "get_series", lambda secid, kind, start=None, refresh=True: series[secid])
    monkeypatch.setattr(moex_client, "get_key_rate_history", old)
    row = {"id": 1, "secid": "SBER", "sec_type": "stock", "horizon_days": 60, "entry_date": MONDAY.isoformat(), "raw": thesis(horizon_days=60)}
    out = wt.track_row(row, "2026-12-28", {})
    assert "refute_state" not in out                                       # ждём свежего значения
    out = wt.track_row(row, "2027-01-08", {})
    assert out["refute_state"] == "unknown"                                # больше 7 дней ждали


def test_stop_fixed_at_decision_time_and_dividend_failure(monkeypatch):
    monkeypatch.setattr(mh, "get_dividends", lambda secid: [{"record_date": "2026-12-10", "amount": 17.0}])
    run_with(monkeypatch, ok({"theses": [thesis()]}))
    row = wt.book()[0]
    assert row["stop_pct"] == 13.0 and row["stop_note"] is None             # сохранён при записи тезиса
    monkeypatch.setattr(mh, "get_dividends", lambda secid: [])              # позже календарь изменился — стоп прежний
    out = tracked(monkeypatch, [100, 99, 98], stop_pct=13.0)
    assert "stop_pct" not in out

    def boom(secid):
        raise RuntimeError("нет сети")
    monkeypatch.setattr(mh, "get_dividends", boom)
    db.set_state(wt.STATE_RUNS, {})
    run_with(monkeypatch, ok({"theses": [thesis(ticker="SU26238RMFS4", theme="др", horizon_days=20, expected_excess_pct=3,
                                                refute={"metric": "usdrub", "op": ">", "value": 90, "by_date": "2026-12-01"}),
                                         thesis(theme="курс")]}), now=NOW + timedelta(days=1))
    rows = {r["ticker"]: r for r in wt.book()[1:]}
    assert rows["SBER"]["stop_pct"] is None and rows["SBER"]["stop_note"] == "дивиденды неизвестны"
    assert rows["SU26238RMFS4"]["stop_pct"] == 4.0                          # ОФЗ дивидендов не имеют
    out = tracked(monkeypatch, [100, 99, 98])
    assert "stop_pct" not in out and out["stop_note"] == "дивиденды неизвестны"
    assert wt.publish(NOW + timedelta(hours=5), quote) == 1         # SBER не ушёл, ОФЗ ушла
    sber = next(r for r in wt.book() if r["ticker"] == "SBER" and r["status"] != "filtered" and r["week"] == "2026-11-16" and r["theme"] == "курс")
    assert sber["status"] == "passed" and sber["cut_by"] == "ждёт: нет данных о дивидендах"


def test_minus_check_includes_costs():
    closed = [{"theme": "ставка", "closed_at": "2026-11-11", "rules_ret_pct": 0.3}]      # +0,3% − 0,5% издержек = минус
    assert "недавно закрылась" in flt(thesis(evidence=[2]), closed=closed)


def test_error_row_keeps_parsed_fields(monkeypatch):
    def flaky(t, ctx_, price_fn):
        raise KeyError("x")
    monkeypatch.setattr(wt, "filter_thesis", flaky)
    run_with(monkeypatch, ok({"theses": [thesis()]}))
    row = wt.book()[0]
    assert row["status"] == "filtered" and row["secid"] == "SBER" and row["horizon_days"] == 60
    assert row["entry_date"] == "2026-11-16"                                # track такой тезис оценит


def test_lots_rounded_down_and_unaffordable_lot_not_shown():
    row = {"sec_type": "stock", "name": "Х", "horizon_days": 20, "raw": {}}
    text, qty, _ = wt.message(row, {"price": 650.0, "lot": 10, "step": None, "nominal": None}, 8.0)   # лот 6 500 ₽
    assert qty == 10 and "≈6 500 ₽" in text                                  # 2 лота = 13 000 не берём
    _, qty, _ = wt.message(row, {"price": 1200.0, "lot": 10, "step": None, "nominal": None}, 8.0)     # лот 12 000 ≤ лимита
    assert qty == 10
    assert wt.message(row, {"price": 1700.0, "lot": 10, "step": None, "nominal": None}, 8.0) == ("", 0, 0.0)


def test_ofz_accrued_interest_and_stop_step():
    row = {"sec_type": "bond", "name": "ОФЗ", "horizon_days": 20, "raw": {}}
    q = {"price": 60.0, "lot": 1, "step": 0.5, "nominal": 1000, "accrued": 30.0}
    text, qty, stop_at = wt.message(row, q, 4.0)
    assert qty == 15 and "≈9 450 ₽, с НКД" in text                         # 630 ₽ за штуку: 10 000 // 630
    assert stop_at == 57.5 and "57,5% номинала" in text                    # 57,6 → к шагу 0,5
    assert wt.unit_rub("bond", 60.0, 1000, 30.0) == 630.0


@pytest.mark.parametrize("q", [{"price": float("nan"), "lot": 10}, {"price": -1.0, "lot": 10}, {"price": 340.0, "lot": 2.5},
                               {"price": 340.0, "lot": 0}, {"price": float("inf"), "lot": 1}])
def test_bad_quote_numbers_cut(q):
    bad = lambda sec: {"step": 0.01, "nominal": None, **q}   # noqa: E731
    assert wt.filter_thesis(thesis(), ctx(), bad)[1] != ""
    assert wt.quote_problem("bond", {"price": 60.0, "lot": 1, "nominal": None}) == "биржа не сообщила номинал облигации"


def test_publish_skips_refuted_resets_results_and_marks_shown_before_queue(monkeypatch):
    run_with(monkeypatch, ok({"theses": [thesis(), thesis(ticker="SU26238RMFS4", theme="др", horizon_days=20, expected_excess_pct=3,
                                                          refute={"metric": "usdrub", "op": ">", "value": 90, "by_date": "2026-12-01"})]}))
    wt.update_row(1, refute_state="fired")
    wt.update_row(2, rules_exit="term", rules_ret_pct=1.0, hold_ret_pct=2.0, now_ret_pct=0.5, refute_state="passed", closed_at="2026-11-17")
    seen: dict[str, Any] = {}
    import tg_notifier

    def fake_queue(text, *, secid, side, signal_type, idea_id):
        assert secid == "SU26238RMFS4"
        assert side == 1 and signal_type == "weekly_thesis" and idea_id
        seen["status"] = wt.book("WHERE id = 2")[0]["status"]
        return False
    monkeypatch.setattr(tg_notifier, "queue_text", fake_queue)
    rows = wt.book()
    assert [r["id"] for r in rows if r["status"] == "passed"] == [1, 2]
    wt.update_row(2, rules_exit=None)                                       # вторую выпускаем, но результаты остаются
    assert wt.publish(NOW + timedelta(hours=5), quote) == 1
    first, second = wt.book()
    assert first["status"] == "refuted_before" and "опровергнут до отправки" in first["cut_by"]
    assert seen["status"] == "shown"                                        # «показан» стоит ДО очереди
    assert second["rules_ret_pct"] is None and second["hold_ret_pct"] is None and second["refute_state"] is None
    assert second["entry_date"] == "2026-11-16" and "не поставлено в очередь" in second["cut_by"]


def test_sell_marks_only_after_send_and_retries_if_send_failed(monkeypatch):
    publish_one(monkeypatch)
    open_trade(monkeypatch, 1)
    wt.update_row(1, rules_exit="term")
    import tg_notifier
    seen: dict[str, Any] = {}

    def fail(text):
        seen["mark"] = wt.book()[0]["sell_sent"]
        return False
    monkeypatch.setattr(tg_notifier, "send_telegram_text", fail)
    assert wt.sell_messages() == 0
    assert seen["mark"] == "" and wt.book()[0]["sell_sent"] == ""        # неудачная отправка оставляет сигнал на повтор


def test_sell_message_retries_when_transport_raises(monkeypatch):
    publish_one(monkeypatch)
    open_trade(monkeypatch, 1)
    wt.update_row(1, rules_exit="term")
    import tg_notifier
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")))
    assert wt.sell_messages() == 0 and wt.book()[0]["sell_sent"] == ""
    sent = []
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda text, **kw: sent.append(text) or True)
    assert wt.sell_messages() == 1 and "Срок тезиса" in sent[-1]


def test_exit_written_without_index_and_result_filled_later(monkeypatch):
    closes = [100.0] + [100 + k * 0.5 for k in range(1, 21)]
    series = {"SBER": bars(MONDAY, closes), "MCFTR": []}
    monkeypatch.setattr(mh, "get_series", lambda secid, kind, start=None, refresh=True: series[secid])
    import moex_client

    def no_rate(start):
        raise RuntimeError("нет ставки")
    monkeypatch.setattr(moex_client, "get_key_rate_history", no_rate)
    row = {"id": 1, "secid": "SBER", "sec_type": "stock", "horizon_days": 20, "entry_date": MONDAY.isoformat(), "raw": thesis(horizon_days=20)}
    out = wt.track_row(row, closes and series["SBER"][-1]["trade_date"], {})
    assert out["rules_exit"] == "term" and out["event_exit"] == "term" and "rules_ret_pct" not in out   # «продать» есть, цифр нет
    series["MCFTR"] = bars(MONDAY, [100.0] * 21)
    monkeypatch.setattr(moex_client, "get_key_rate_history", lambda start: [("2026-01-01", 14.0)])
    later = wt.track_row({**row, **out}, series["SBER"][-1]["trade_date"], {})
    assert later["rules_ret_pct"] == 10.0 and "rules_exit" not in later


def test_term_event_kept_after_virtual_stop_and_sell_uses_it(monkeypatch):
    out = tracked(monkeypatch, [100, 91] + [95.0] * 20)
    assert out["rules_exit"] == "stop" and out["event_exit"] == "term"
    publish_one(monkeypatch)
    open_trade(monkeypatch, 1)
    import tg_notifier
    sent = []
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda text, **kw: sent.append(text) or True)
    db.set_state("tg_queue", [])
    wt.update_row(1, rules_exit="stop", event_exit="term")
    assert wt.sell_messages() == 1 and "Срок тезиса" in sent[-1]


def test_live_gate_needs_four_dry_weeks_and_author(monkeypatch):
    monkeypatch.setattr(wt, "live_gate", REAL_GATE)                          # настоящий замок вместо открытого из фикстуры
    assert "0 недель из 4" in wt.live_gate() and "WEEKLY_THESIS_AUTHOR" in wt.live_gate()
    for week in ("2026-10-05", "2026-10-12", "2026-10-19", "2026-10-26"):
        wt.save_row({"week": week, "mode": "dry", "status": "passed", "llm_model": "m"})
    assert "WEEKLY_THESIS_AUTHOR" in wt.live_gate() and "недель" not in wt.live_gate()
    monkeypatch.setenv("WEEKLY_THESIS_AUTHOR", "openai/gpt-6-astra")
    assert wt.live_gate() == ""


def test_live_gate_blocks_run_and_authors_deduped(monkeypatch):
    monkeypatch.setattr(wt, "live_gate", lambda: "мало недель")
    monkeypatch.setenv("WEEKLY_THESIS_AUTHORS", "a/x, b/y, a/x")
    assert wt.authors("dry") == ["a/x", "b/y"]
    run_with(monkeypatch, ok({"theses": [thesis()]}))
    assert {r["mode"] for r in wt.book()} == {"dry"}                         # замок закрыт — работает как сухой


def test_critic_exact_verdict_and_vendor_by_served(monkeypatch):
    seen: list[str] = []

    def fake(system, user, model, temperature=0.2, max_tokens=None, **kwargs):
        seen.append(model)
        return ok({"verdict": "пропустить с оговорками"})
    monkeypatch.setattr(agent_brain, "_call_llm_json_ex", fake)
    assert wt.ask_critic(thesis(), [], wt.ASTRA)["pass"] is False             # «пропустить с оговорками» — не пропуск
    monkeypatch.setattr(agent_brain, "_call_llm_json_ex", lambda *a, **k: ok({"verdict": " Пропустить "}))
    assert wt.ask_critic(thesis(), [], wt.ASTRA)["pass"] is True
    monkeypatch.setattr(agent_brain, "_call_llm_json_ex", fake)
    wt.ask_critic(thesis(), [], "~deepseek/deepseek-v4-pro-latest")
    assert wt.vendor(seen[-1]) != "deepseek"


def test_too_long_input_does_not_call_author_and_may_retry(monkeypatch):
    monkeypatch.setattr(wt, "MAX_INPUT_CHARS", 100)
    calls: list[tuple[str, str]] = []
    res = run_with(monkeypatch, ok({"theses": [thesis()]}), calls=calls)
    assert calls == [] and res["models"][wt.ASTRA]["why"] == "вход слишком длинный"
    assert not res["models"][wt.ASTRA].get("no_retry") and wt.book() == []


@pytest.mark.parametrize("ev", [[1.9], ["1.9"], ["ставка"], ["key"], ["ключевая"]])
def test_evidence_integers_and_exact_names_only(ev):
    assert wt.check_evidence(ev, ctx())[0] is False
    assert wt.check_evidence([2, "ключевая ставка", "KEY_RATE"], ctx()) == (True, [2])


def test_no_retry_marker_saved_before_processing(monkeypatch):
    monkeypatch.setattr(agent_brain, "_call_llm_json_ex", llm({"author": ok({"theses": []})}))
    seen: dict[str, Any] = {}

    def crash(*a, **k):
        seen["state"] = db.get_state(wt.STATE_RUNS)["2026-11-16"][wt.ASTRA]
        raise RuntimeError("упал процесс")
    monkeypatch.setattr(wt, "process_answer", crash)
    wt.run(NOW)
    assert seen["state"]["no_retry"] is True                                 # маркер был в базе ещё до обработки


def test_thesis_authors_from_env(monkeypatch):
    """Имена читаются при обращении, а не при импорте: смена .env не требует перезагрузки модуля."""
    monkeypatch.delenv("MODEL_THESIS_A", raising=False)
    monkeypatch.delenv("MODEL_THESIS_B", raising=False)
    assert (wt.ASTRA, wt.ARGON) == ("openai/gpt-6.2-astra", "google/gemini-4-argon")
    monkeypatch.setenv("MODEL_THESIS_A", "openai/test-a")
    monkeypatch.setenv("MODEL_THESIS_B", "  ")
    assert (wt.ASTRA, wt.ARGON) == ("openai/test-a", "google/gemini-4-argon")
    monkeypatch.setenv("WEEKLY_THESIS_AUTHORS", "")
    assert wt.authors("dry") == [agent_brain.MODEL_PRO] and wt.critic_for("deepseek/x") == "openai/test-a"


# --- Тихая «лучшая идея недели» (19.11) ---------------------------------------------------------

def best(**kw: Any) -> dict[str, Any]:
    base = {"title": "Слабая идея", "theme": "отрасль:банки", "ticker": "SBER", "horizon_days": 20, "p_win": 0.52,
            "why_simple": "Слабая, но лучшая.", "refute_simple": "Ставка вырастет", "same_as_thesis": False}
    base.update(kw)
    return base


def test_best_idea_saved_even_without_theses_and_never_published(monkeypatch):
    res = run_with(monkeypatch, ok({"theses": [], "best_idea": best()}))
    assert res["models"][wt.ASTRA]["best_idea"] == 1
    rows = wt.book()
    assert [(r["status"], r["ticker"]) for r in rows] == [("best_idea", "SBER")]
    r = rows[0]
    assert r["entry_date"] == "2026-11-16" and r["secid"] == "SBER" and r["horizon_days"] == 20 and r["p_win"] == 0.52
    wt.publish(NOW)   # публикация берёт только status='passed'
    assert [x["status"] for x in wt.book()] == ["best_idea"]
    # не попадает в «открытые» тезисы автора и в уроки
    assert wt.own_theses(wt.ASTRA, "live") == [] and wt.own_theses(wt.ASTRA, "dry") == []


def test_best_idea_makes_no_critic_or_fresh_calls(monkeypatch):
    calls: list[tuple[str, str]] = []
    run_with(monkeypatch, ok({"theses": [], "best_idea": best()}), calls=calls)
    assert [c[0] for c in calls] == ["author"]


def test_best_idea_same_as_thesis_marks_instead_of_duplicate(monkeypatch):
    run_with(monkeypatch, ok({"theses": [thesis()], "best_idea": best(same_as_thesis=True)}))
    rows = wt.book()
    assert [r["status"] for r in rows] == ["passed"] and rows[0]["raw"]["best_idea"] is True


def test_best_idea_unknown_ticker_not_tracked_and_bad_input_is_harmless(monkeypatch):
    run_with(monkeypatch, ok({"theses": [], "best_idea": best(ticker="XXXX", horizon_days=7)}))
    r = wt.book()[0]
    assert r["status"] == "best_idea" and r["entry_date"] is None and r["secid"] is None and "не оценивается" in r["cut_by"]
    for bad in ("строка", None, {"ticker": ""}, ["x"]):
        assert wt.save_best_idea(bad, {"week": "w", "llm_model": "m", "mode": "dry", "entry_date": "2026-11-16"}, ctx(), "m") == 0


def test_site_view_hides_best_ideas_in_list_but_counts_them(monkeypatch):
    run_with(monkeypatch, ok({"theses": [thesis()], "best_idea": best(ticker="SU26238RMFS4", horizon_days=60)}))
    wt.update_row([r for r in wt.book() if r["status"] == "best_idea"][0]["id"], hold_excess_pct=-2.0)
    view = wt.site_view()
    items = view["weeks"][0]["models"][0]["items"]
    assert [i["status"] for i in items] == ["passed"] and view["total"] == 1
    assert view["best"] == {"total": 1, "closed": 1, "mean_excess_pct": -2.0}


def test_author_prompt_asks_for_best_idea():
    assert '"best_idea"' in wt.AUTHOR_SYSTEM and "same_as_thesis" in wt.AUTHOR_SYSTEM


def test_best_idea_same_only_with_passed_and_not_duplicated(monkeypatch):
    # тезис отсечён (шанс низкий) — лучшая идея с тем же тикером пишется отдельной строкой, а не сливается
    run_with(monkeypatch, ok({"theses": [thesis(p_win=0.3)], "best_idea": best()}))
    assert sorted(r["status"] for r in wt.book()) == ["best_idea", "filtered"]
    # повторная обработка той же недели того же автора не плодит вторую лучшую идею
    ctx_ = ctx()
    base = {"week": "2026-11-16", "llm_model": wt.ASTRA, "mode": "live", "entry_date": "2026-11-16"}
    assert wt.save_best_idea(best(), base, ctx_, "m") == 0
    assert [r["status"] for r in wt.book()].count("best_idea") == 1

