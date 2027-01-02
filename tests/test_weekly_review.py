"""Тесты еженедельного обзора V4 Pro (weekly_review.py), таблиц БД, досье, экспорта и UI."""
from __future__ import annotations

import importlib.util
import json
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

import agent_brain
import db
import dossier
import learning
import llm_usage
import moex_client
import weekly_review as wr

MONDAY = date(2026, 11, 23)
TUESDAY = date(2026, 11, 24)
WEDNESDAY = date(2026, 11, 25)


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "wr.db")
    raw_path = tmp_path / "wr_news_raw.db"
    monkeypatch.setattr(db, "raw_news_path", lambda: raw_path)
    db.init_db()

    def _no_llm():
        raise RuntimeError("в тестах настоящая нейросеть запрещена")

    monkeypatch.setattr(agent_brain, "_client", _no_llm)
    monkeypatch.setattr(learning, "regime_snapshot", lambda: {"key_rate": 16.0, "imoex_trend": "ниже средней 50 дн."})
    yield tmp_path


def _seed_portfolio():
    db.save_portfolio([
        {
            "isin": "RU0009029540",
            "secid": "SBER",
            "name": "Сбербанк",
            "sec_type": "stock",
            "quantity": 10,
            "currency": "RUB",
            "report_price": 250.0,
            "live_price": 255.0,
            "value_rub": 2550.0,
        },
        {
            "isin": "RU000A105AA1",
            "secid": "RU000A105AA1",
            "name": "ЕвроТранс БО-001Р-01",
            "sec_type": "bond",
            "quantity": 5,
            "currency": "RUB",
            "report_price": 95.0,
            "live_price": 94.0,
            "value_rub": 4700.0,
        },
    ])


def _seed_raw_news(title: str = "Сбербанк отчитался по РСБУ", published: str = "2026-11-20", **kw: Any):
    pub = published if "T" in published else f"{published}T10:00:00+03:00"
    db.save_raw_news([{
        "source": kw.get("source", "Интерфакс"),
        "title": title,
        "link": kw.get("link", f"https://example.com/{title}/{published}"),
        "published": pub,
        "description": kw.get("description", "Текст"),
    }])


def _raw_news_id(title: str) -> str:
    with sqlite3.connect(db.raw_news_path()) as conn:
        row = conn.execute(
            "SELECT id FROM news_raw WHERE title = ? ORDER BY id DESC LIMIT 1",
            (title,),
        ).fetchone()
    return str(row[0])


def test_parse_facts_computes_in_portfolio_by_code_and_filters_noise():
    _seed_portfolio()
    portfolio = db.get_portfolio()
    raw_facts = [
        # Модель поставила in_portfolio=False для Сбера, но код должен поставить True
        {
            "category": "дивиденды",
            "importance": "важно",
            "issuer": "ПАО Сбербанк",
            "ticker": "SBER",
            "summary": "Набсовет подтвердил дивидендную политику.",
            "in_portfolio": False,
        },
        # Модель поставила in_portfolio=True для Лукойла, которого в портфеле нет -> False
        {
            "category": "санкции",
            "importance": "заметно",
            "issuer": "ЛУКОЙЛ",
            "ticker": "LKOH",
            "summary": "Лицензия продлена до декабря.",
            "in_portfolio": True,
        },
        # Эмитент облигации портфеля по названию без тикера -> True
        {
            "category": "рейтинг",
            "importance": "важно",
            "issuer": "ЕвроТранс",
            "ticker": "",
            "summary": "АКРА подтвердило рейтинг A-(RU).",
            "in_portfolio": False,
        },
        # Шум (importance='фон') должен отсеиваться
        {
            "category": "регулирование",
            "importance": "фон",
            "issuer": "Минфин",
            "ticker": "",
            "summary": "Общий комментарий.",
        },
        # Категория вне разрешённых -> отсев
        {
            "category": "прочее",
            "importance": "важно",
            "issuer": "Сбербанк",
            "ticker": "SBER",
            "summary": "Прочее событие.",
        },
    ]
    facts = wr.parse_facts(raw_facts, portfolio)
    assert len(facts) == 3
    by_issuer = {f["issuer"]: f for f in facts}
    assert by_issuer["ПАО Сбербанк"]["in_portfolio"] is True
    assert by_issuer["ЛУКОЙЛ"]["in_portfolio"] is False
    assert by_issuer["ЕвроТранс"]["in_portfolio"] is True


def test_parse_facts_drops_deep_defaulted_bond(monkeypatch):
    position = {
        "name": "ВЕРАТЕК БО-01",
        "sec_type": "bond",
        "isin": "RU000A10A0H8",
        "secid": "RU000A10A0H8",
    }
    monkeypatch.setattr(db, "is_defaulted_bond", lambda isin: True)

    facts = wr.parse_facts([{
        "category": "неплатёж",
        "importance": "важно",
        "issuer": "ВЕРАТЕК",
        "ticker": "RU000A10A0H8",
        "summary": "Очередной неплатёж по выпуску.",
    }], [position])

    assert facts == []


def test_parse_facts_keeps_healthy_bond(monkeypatch):
    position = {
        "name": "ЕвроТранс БО-001Р-01",
        "sec_type": "bond",
        "isin": "RU000A105AA1",
        "secid": "RU000A105AA1",
    }
    monkeypatch.setattr(db, "is_defaulted_bond", lambda isin: False)

    facts = wr.parse_facts([{
        "category": "неплатёж",
        "importance": "важно",
        "issuer": "ЕвроТранс",
        "ticker": "RU000A105AA1",
        "summary": "Задержка платежа по выпуску.",
    }], [position])

    assert len(facts) == 1
    assert facts[0]["in_portfolio"] is True


def test_parse_facts_never_treats_stock_as_deep_default(monkeypatch):
    position = {
        "name": "Сбербанк",
        "sec_type": "stock",
        "isin": "RU0009029540",
        "secid": "SBER",
    }
    calls: list[str] = []

    def fake_is_defaulted_bond(isin):
        calls.append(isin)
        return True

    monkeypatch.setattr(db, "is_defaulted_bond", fake_is_defaulted_bond)

    facts = wr.parse_facts([{
        "category": "неплатёж",
        "importance": "важно",
        "issuer": "Сбербанк",
        "ticker": "SBER",
        "summary": "Факт по акции с низкой ценой.",
    }], [position])

    assert len(facts) == 1
    assert facts[0]["in_portfolio"] is True
    assert calls == []


def test_parse_facts_keeps_issuer_with_defaulted_and_healthy_bonds(monkeypatch):
    portfolio = [
        {
            "name": "ВЕРАТЕК БО-01",
            "sec_type": "bond",
            "isin": "RU000A10A0H8",
            "secid": "RU000A10A0H8",
        },
        {
            "name": "ВЕРАТЕК БО-02",
            "sec_type": "bond",
            "isin": "RU000A105AA1",
            "secid": "RU000A105AA1",
        },
    ]
    monkeypatch.setattr(
        db,
        "is_defaulted_bond",
        lambda isin: isin == "RU000A10A0H8",
    )

    facts = wr.parse_facts([{
        "category": "неплатёж",
        "importance": "важно",
        "issuer": "ВЕРАТЕК",
        "ticker": "",
        "summary": "Неплатёж по одному из выпусков эмитента.",
    }], portfolio)

    assert len(facts) == 1
    assert facts[0]["in_portfolio"] is True


def test_parse_facts_keeps_bond_without_isin(monkeypatch):
    position = {
        "name": "Облигация без ISIN",
        "sec_type": "bond",
        "isin": "",
        "secid": "RU000A000000",
    }
    calls: list[str] = []

    def fake_is_defaulted_bond(isin):
        calls.append(isin)
        return True

    monkeypatch.setattr(db, "is_defaulted_bond", fake_is_defaulted_bond)

    facts = wr.parse_facts([{
        "category": "неплатёж",
        "importance": "важно",
        "issuer": "Эмитент без ISIN",
        "ticker": "RU000A000000",
        "summary": "Факт по облигации без ISIN.",
    }], [position])

    assert len(facts) == 1
    assert facts[0]["in_portfolio"] is True
    assert calls == []


def test_weekly_review_exact_issuer_flags_respect_instrument_code():
    portfolio = [
        {"name": "ЕвроТранс БО-001Р-01", "sec_type": "bond", "isin": "RU000A105AA1"},
        {"name": "Альфа Капитал", "sec_type": "stock", "secid": "ALFA"},
    ]
    facts = wr.parse_facts([
        {"category": "суд", "importance": "важно", "summary": "свой выпуск", "issuer": "ПАО ЕвроТранс", "ticker": "RU000A105AA1"},
        {"category": "суд", "importance": "важно", "summary": "акция того же эмитента", "issuer": "ЕвроТранс", "ticker": "EUTR"},
        {"category": "суд", "importance": "важно", "summary": "эмитент без инструмента", "issuer": "ПАО «ЕвроТранс»"},
        {"category": "суд", "importance": "важно", "summary": "только префикс", "issuer": "ЕвроТрансЛогистика"},
        {"category": "суд", "importance": "важно", "summary": "только первое слово", "issuer": "Альфа Лизинг"},
        {"category": "суд", "importance": "важно", "summary": "точная фраза", "issuer": "АО «Альфа Капитал»"},
    ], portfolio)
    assert [f["in_portfolio"] for f in facts] == [True, False, True, False, False, True]


@pytest.mark.parametrize("name, issuer", [
    ("Газпнф БО-01", "ПАО «Газпром нефть»"),
    ("Сегежа 001Р-03", "Сегежа Групп"),
    ("ГМКНорник", "ГМК Норильский никель"),
    ("Норникель", "ГМКНорник"),
])
def test_weekly_review_full_names_match_registered_abbreviations(name, issuer):
    position = {"name": name, "sec_type": "bond"}
    assert wr.matching_positions("", issuer, [position]) == [position]


def test_weekly_review_preserves_distinct_issuers_and_ofz_issues():
    portfolio = [
        {"name": "Газпром", "sec_type": "stock"},
        {"name": "Газпнф БО-01", "sec_type": "bond"},
        {"name": "ОФЗ 26238", "sec_type": "bond"},
        {"name": "ОФЗ 26240", "sec_type": "bond"},
        {"name": "Альфа Капитал", "sec_type": "stock"},
    ]
    assert wr.matching_positions("", "Газпром нефть", portfolio) == [portfolio[1]]
    assert wr.matching_positions("", "Газпром", portfolio) == [portfolio[0]]
    assert wr.matching_positions("", "ОФЗ 26238", portfolio) == [portfolio[2]]
    assert wr.matching_positions("", "ОФЗ", portfolio) == []
    assert wr.matching_positions("", "Капитал", portfolio) == []


@pytest.mark.parametrize("code", ["ISSUE.01", "ISSUE_01-XS12345"])
def test_weekly_review_exact_nonstandard_code_wins_over_other_position_name(code):
    coded = {"name": "ЕвроТранс БО-01", "sec_type": "bond", "secid": code}
    other = {"name": "Газпром", "sec_type": "stock", "secid": "GAZP"}
    assert wr.matching_positions(code, "Газпром", [other, coded]) == [coded]


@pytest.mark.parametrize("code, placeholder", [
    ("ВЫПУСК01", None),
    ("ISSUE_01", "N/A"),
    ("ISSUE000000001", "НЕТ"),
    ("ISSUE_02", "—"),
])
def test_dossier_foreign_nonstandard_code_never_falls_back_to_name(code, placeholder):
    coded = {"name": "ЕвроТранс БО-01", "sec_type": "bond", "secid": code}
    other = {"name": "Газпром", "sec_type": "stock", "secid": "GAZP"}
    db.save_weekly_review(MONDAY.isoformat(), facts=[
        {"ticker": code, "issuer": "Газпром", "category": "суд", "importance": "важно", "summary": "код выпуска"},
        {"ticker": placeholder, "issuer": "Газпром", "category": "суд", "importance": "важно", "summary": "факт по имени"},
    ])

    code_lines = dossier.weekly_review_lines(coded, MONDAY)
    other_lines = dossier.weekly_review_lines(other, MONDAY)
    assert len(code_lines) == 1 and code_lines[0].endswith("код выпуска")
    assert len(other_lines) == 1 and other_lines[0].endswith("факт по имени")


def test_weekly_review_readers_match_canonical_position_instead_of_saved_flag():
    import default_risk as dr

    sber = {"name": "Сбербанк", "sec_type": "stock", "secid": "SBER", "isin": "RU0009029540"}
    gazp = {"name": "Газпром", "sec_type": "stock", "secid": "GAZP", "isin": "RU0007661625"}
    gazpn = {"name": "Газпнф БО-01", "sec_type": "bond", "secid": "RU000A10ZZZ1", "isin": "RU000A10ZZZ1"}
    db.save_portfolio([dict(p, quantity=1, currency="RUR") for p in (sber, gazp, gazpn)])
    facts = [
        {"ticker": "FOREIGN", "issuer": "Газпром", "summary": "старое ложное совпадение", "in_portfolio": True},
        {"ticker": "SBER", "issuer": "Газпром", "summary": "правильный код", "in_portfolio": False},
        {"ticker": "", "issuer": "Газпром нефть", "summary": "точный алиас", "in_portfolio": False},
    ]
    db.save_weekly_review(MONDAY.isoformat(), facts=[dict(f, category="суд", importance="важно") for f in facts])

    tainted = dr.tainted_issuers(MONDAY)
    assert tainted["secids"] >= {"SBER", gazpn["secid"]}
    assert tainted["isins"] >= {sber["isin"], gazpn["isin"]}
    assert tainted["secids"].isdisjoint({"FOREIGN", "GAZP"})
    assert dr.tainted_reason(gazp, tainted) is None
    assert "правильный код" in dr.tainted_reason(sber, tainted)
    assert "точный алиас" in dr.tainted_reason(gazpn, tainted)
    assert "правильный код" in dossier.weekly_review_lines(sber, MONDAY)[0]
    assert "точный алиас" in dossier.weekly_review_lines(gazpn, MONDAY)[0]
    assert dossier.weekly_review_lines(gazp, MONDAY) == []
    assert [f["in_portfolio"] for f in db.get_weekly_reviews()[0]["facts"]] == [True, False, False]


def test_parse_dates_filters_vague_past_and_beyond_95_days():
    _seed_portfolio()
    portfolio = db.get_portfolio()
    raw_dates = [
        {"date": (MONDAY + timedelta(days=10)).isoformat(), "issuer": "Сбербанк", "ticker": "SBER", "event": "День инвестора"},
        {"date": (MONDAY + timedelta(days=95)).isoformat(), "issuer": "ЦБ РФ", "ticker": "", "event": "Граница 95 дней"},
        {"date": (MONDAY + timedelta(days=96)).isoformat(), "issuer": "ЦБ РФ", "ticker": "", "event": "Слишком далеко"},
        {"date": (MONDAY - timedelta(days=1)).isoformat(), "issuer": "Газпром", "ticker": "GAZP", "event": "Вчера"},
        {"date": "ориентировочно январь 2027", "issuer": "Сбербанк", "ticker": "SBER", "event": "Суд"},
        {"date": (MONDAY + timedelta(days=20)).isoformat(), "issuer": "Роснефть", "event": "Заседание", "certainty": "ориентировочно"},
    ]
    dates = wr.parse_dates(raw_dates, MONDAY, portfolio)
    assert len(dates) == 2
    assert dates[0]["event"] == "День инвестора" and dates[0]["in_portfolio"] is True
    assert dates[1]["event"] == "Граница 95 дней" and dates[1]["in_portfolio"] is False


def test_run_full_flow_saves_review_quiet_ideas_and_backlog(tmp_path, monkeypatch):
    _seed_portfolio()
    _seed_raw_news("ЛУКОЙЛ просит продлить лицензию OFAC", published="2026-11-21")
    kpath = tmp_path / "knowledge.json"
    kpath.write_text(json.dumps({
        "research": [{"hypothesis": "Закрытие дивидендного гэпа", "conclusion": "не работает"}],
        "signals": [{"title": "Дивидендное ралли", "status_asof": {"status": "работает"}}],
    }, ensure_ascii=False), encoding="utf-8")

    captured_prompt: dict[str, str] = {}
    news_id = _raw_news_id("ЛУКОЙЛ просит продлить лицензию OFAC")
    llm_payload = {
        "facts": [
            {"category": "санкции", "importance": "важно", "issuer": "ЛУКОЙЛ", "ticker": "LKOH", "summary": "Продление лицензии.", "in_portfolio": True, "ids": [news_id]},
            {"category": "дивиденды", "importance": "заметно", "issuer": "Сбербанк", "ticker": "SBER", "summary": "Подтверждение выплат.", "in_portfolio": False, "ids": [news_id]},
        ],
        "dates": [
            {"date": "2026-12-19", "issuer": "ЛУКОЙЛ", "ticker": "LKOH", "event": "Срок лицензии OFAC"},
            {"date": "2027-06-01", "issuer": "Минфин", "ticker": "", "event": "Далеко"},
        ],
        "server_ideas": [
            {"ticker": "LKOH", "direction": "short", "horizon_days": 10, "reason": "Давление санкций", "hypothesis": "Откат после санкционной новости"},
            {"ticker": "FAKE999", "direction": "buy", "horizon_days": 10, "reason": "Несуществующий тикер", "hypothesis": "Отсеется"},
            {"ticker": "SBER", "direction": "buy", "horizon_days": 2, "reason": "Слишком короткий срок", "hypothesis": "Отсеется"},
            {"ticker": "SBER", "direction": "buy", "horizon_days": 90, "reason": "Слишком длинный срок", "hypothesis": "Отсеется"},
        ],
        "build_backlog": [
            {"title": "Мониторинг лицензий OFAC", "description": "Отслеживать сроки санкционных лицензий", "needed_data": "Реестр OFAC"},
        ],
    }

    def fake_llm(system, user, model, temperature=0.0, max_tokens=None, **kwargs):
        captured_prompt["user"] = user
        captured_prompt["model"] = model
        return {"status": "ok", "data": llm_payload, "model": "deepseek-v4-pro"}

    def fake_resolve(ticker, portfolio):
        if ticker == "LKOH":
            return {"ticker_or_isin": "RU0009024277", "secid": "LKOH", "isin": "RU0009024277", "name": "ЛУКОЙЛ", "sec_type": "stock", "entry_price": 7100.0}
        return None

    monkeypatch.setattr(agent_brain, "_call_llm_json_ex", fake_llm)

    monkeypatch.setattr(learning, "signal_status", lambda signal: learning.STATUS_WORKS)
    res = wr.run(MONDAY, knowledge_path=kpath, resolve_fn=fake_resolve)
    assert res["status"] == "ok"
    assert res["news_source"] == "news_raw"
    assert res["facts"] == 2
    assert res["dates"] == 1
    assert res["ideas_saved"] == 0
    assert res["backlog_saved"] == 0
    assert "Сбербанк (SBER" in captured_prompt["user"]

    # Свободные рыночные идеи и бэклог разработки больше не сохраняются из обзора недели
    with db.get_conn() as conn:
        ideas = conn.execute("SELECT * FROM sent_ideas").fetchall()
        backlog_rows = conn.execute("SELECT * FROM build_backlog").fetchall()
    assert ideas == []
    assert backlog_rows == []

    # Повторный запуск во вторник той же недели не дёргает LLM повторно
    monkeypatch.setattr(agent_brain, "_call_llm_json_ex", lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not call")))
    res_tue = wr.run(TUESDAY, knowledge_path=kpath, resolve_fn=fake_resolve)
    assert res_tue["status"] == "already_done"


def test_build_backlog_dedup_90_days():
    added1 = db.save_build_backlog_items(
        "2026-08-03",
        [{"title": "  Мониторинг   OFAC ", "description": "Первое", "needed_data": "OFAC"}],
        today=date(2026, 8, 3),
    )
    assert added1 == 1

    # Через 30 дней такой же заголовок (другой регистр/пробелы) не добавляется
    added2 = db.save_build_backlog_items(
        "2026-09-02",
        [{"title": "мониторинг ofac", "description": "Дубль", "needed_data": "OFAC"}],
        today=date(2026, 9, 2),
    )
    assert added2 == 0

    # Через 91 день (> 90 дней) может быть добавлен снова
    added3 = db.save_build_backlog_items(
        "2026-11-02",
        [{"title": "Мониторинг OFAC", "description": "Повтор после 90 дн.", "needed_data": "OFAC"}],
        today=date(2026, 11, 2),
    )
    assert added3 == 1
    assert len(db.get_build_backlog()) == 2


def test_safe_exit_on_empty_news_budget_limit_and_llm_failure(monkeypatch):
    # Среда — не день запуска
    assert wr.run(WEDNESDAY)["status"] == "not_run_day"

    # Нет новостей в news_raw и раскрытиях -> безопасный выход без LLM
    monkeypatch.setattr(agent_brain, "_call_llm_json_ex", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no llm")))
    assert wr.run(MONDAY)["status"] == "no_news"

    # Лимит LLM превышен -> безопасный выход
    _seed_raw_news("ЦБ сохранил ключевую ставку", published="2026-11-22")
    monkeypatch.setattr(llm_usage, "budget_exceeded", lambda *a, **k: True)
    assert wr.run(MONDAY)["status"] == "budget_exceeded"
    assert not db.has_weekly_review("2026-11-23")

    # Сбой LLM -> запись не создаётся, во вторник возможен повтор
    monkeypatch.setattr(llm_usage, "budget_exceeded", lambda *a, **k: False)
    monkeypatch.setattr(agent_brain, "_call_llm_json_ex", lambda *a, **k: {"status": "failed", "data": None, "model": "m"})
    assert wr.run(MONDAY)["status"] == "failed"
    assert not db.has_weekly_review("2026-11-23")

    # Валидный JSON, но не объект ([]) — «обзор вышел» говорить нельзя: в базу ничего не попало
    monkeypatch.setattr(agent_brain, "_call_llm_json_ex", lambda *a, **k: {"status": "ok", "data": [], "model": "m"})
    assert wr.run(TUESDAY)["status"] == "broken"
    assert not db.has_weekly_review("2026-11-23")

    # Во вторник LLM отвечает -> сохраняется
    monkeypatch.setattr(agent_brain, "_call_llm_json_ex", lambda *a, **k: {"status": "ok", "data": {"facts": [], "dates": [], "server_ideas": [], "build_backlog": []}, "model": "m"})
    assert wr.run(TUESDAY)["status"] == "ok"
    assert db.has_weekly_review("2026-11-23")


def test_weekly_review_reads_news_raw(monkeypatch):
    db.save_raw_news([{
        "source": "Ведомости",
        "title": "ЦБ обсуждает новые правила для облигаций",
        "link": "https://example.com/1",
        "published": "2026-11-22T10:00:00+03:00",
        "description": "Подробности",
    }])
    seen: list[str] = []
    monkeypatch.setattr(
        agent_brain,
        "_call_llm_json_ex",
        lambda s, u, m, **kw: seen.append(u) or {"status": "ok", "data": {"facts": [], "dates": [], "server_ideas": [], "build_backlog": []}, "model": "m"},
    )
    res = wr.run(MONDAY)
    assert res["status"] == "ok" and res["news_source"] == "news_raw"
    assert "ЦБ обсуждает новые правила для облигаций" in seen[0]


def test_weekly_review_idea_should_show_and_breaker(monkeypatch):
    monkeypatch.setattr(learning, "_imoex_trading_days", lambda: None)
    # Мало данных -> не показывать
    monkeypatch.setattr(db, "get_signal_stats", lambda: [])
    assert learning.should_show("weekly_review_idea") is False

    # Даже достаточная статистика оставляет идеи обзора в тихом исследовании.
    monkeypatch.setattr(db, "get_signal_stats", lambda: [{
        "signal_type": "weekly_review_idea",
        "source": "live",
        "n": 35,
        "hits": 25,
        "ties": 0,
        "mean_excess": 2.5,
        "std_excess": 3.0,
        "rule_rev": "",
    }])
    monkeypatch.setattr(db, "get_live_results", lambda: [
        {"signal_type": "weekly_review_idea", "excess_pct": 1.0, "entry_date": f"2026-11-{i + 1:02d}", "horizon_days": 10}
        for i in range(4)
    ])
    assert learning.signal_status("weekly_review_idea") == learning.STATUS_WORKS
    assert learning.should_show("weekly_review_idea") is False

    # Если рубильник сработал (4 подряд < 0 при >= 8 независимых случаях) -> should_show становится False
    monkeypatch.setattr(db, "get_live_results", lambda: [
        {"signal_type": "weekly_review_idea", "excess_pct": x}
        for x in [2.0, 2.0, 2.0, 2.0, -1.0, -1.0, -1.0, -1.0]
    ])
    assert learning.breaker_status("weekly_review_idea")["paused"] is True
    assert learning.should_show("weekly_review_idea") is False


def test_dossier_pulls_recent_weekly_review_facts():
    db.save_weekly_review(
        week=date.today().isoformat(),
        llm_model="deepseek-v4-pro",
        facts=[
            {"category": "суд", "importance": "важно", "issuer": "Сбербанк", "ticker": "SBER", "summary": "Суд удовлетворил иск к дочерней структуре.", "in_portfolio": True},
            {"category": "дивиденды", "importance": "заметно", "issuer": "Газпром", "ticker": "GAZP", "summary": "Дивиденды не планируются.", "in_portfolio": False},
        ],
    )
    lines = dossier.build({"secid": "SBER", "isin": "RU0009029540", "name": "Сбербанк", "sec_type": "stock"}, parts=("weekly_review",))
    assert len(lines) == 1
    assert "Обзор недели" in lines[0] and "[суд]" in lines[0] and "Суд удовлетворил иск" in lines[0]


def test_app_renders_weekly_review_block_and_scheduler(monkeypatch):
    from fastapi.testclient import TestClient
    import app as app_module
    import market_history
    import weekly_review

    monkeypatch.setattr(market_history, "_fetch_dividends", lambda secid: [])
    monkeypatch.setattr(moex_client, "get_lot_info", lambda *a, **k: {"lot": None, "step": None})
    monkeypatch.setattr(app_module, "get_key_rate", lambda *a, **k: None)

    # Расписание: weekly_review и weekly_thesis_track есть, weekly_thesis_run и publish убраны
    job_ids = {j.id for j in app_module.scheduler.get_jobs()}
    assert "weekly_review" in job_ids
    assert "weekly_thesis_track" in job_ids
    assert "weekly_thesis_run" not in job_ids
    assert "weekly_thesis_publish" not in job_ids

    client = TestClient(app_module.app, raise_server_exceptions=True)

    # Когда пусто — блока «Обзор недели» и старого модального окна на главной странице нет
    html_empty = client.get("/").text
    assert 'id="weekly-review"' not in html_empty
    assert 'id="weekly-review-dialog"' not in html_empty
    assert 'id="risk"' not in html_empty

    # Фоновый обзор по-прежнему собирается и хранится в weekly_review.site_view() для карантина и досье,
    # а главная страница не раздувается новостной колонкой
    future_date = (date.today() + timedelta(days=15)).isoformat()
    db.save_weekly_review(
        week="2026-11-23",
        llm_model="deepseek-v4-pro",
        facts=[
            {"category": "рейтинг", "importance": "важно", "issuer": "Сбербанк", "ticker": "SBER", "summary": "Рейтинг подтверждён.", "in_portfolio": True},
            {"category": "санкции", "importance": "заметно", "issuer": "ЛУКОЙЛ", "ticker": "LKOH", "summary": "Продлена лицензия.", "in_portfolio": False},
        ],
        dates=[{"date": future_date, "issuer": "Сбербанк", "ticker": "SBER", "event": "Совет директоров", "in_portfolio": True}],
    )
    db.save_build_backlog_items("2026-11-23", [{"title": "Индекс нефти", "description": "Добавить фьючерс", "needed_data": "FORTS BR"}])
    with db.get_conn() as conn:
        conn.execute(
            "INSERT INTO weekly_theses (week, created_at, llm_model, mode, status, title, ticker) "
            "VALUES ('2026-11-16', '2026-11-16T10:00:00', 'deepseek-v4-pro', 'dry', 'passed', 'Старый тезис', 'SBER')"
        )

    sv = weekly_review.site_view()
    assert sv and sv["latest"] and sv["latest"]["facts"]
    html = client.get("/").text
    assert 'id="weekly-review"' not in html
    assert 'id="weekly-review-dialog"' not in html
    assert "Архив прошлых тезисов недели" not in html
    assert "Старый тезис" not in html


def test_short_borrow_cost_and_knowledge_scope():
    import knowledge
    sig = learning.SIGNALS["weekly_review_idea"]
    buy_cost = learning.trade_costs_pct(sig, 20, 1)
    short_cost = learning.trade_costs_pct(sig, 20, -1)
    expected_borrow = learning.SHORT_BORROW_ANNUAL_PCT * (20 * 7 / 5) / 365
    assert abs(buy_cost - learning.COMMISSION_PCT) < 1e-9
    assert abs(short_cost - (learning.COMMISSION_PCT + expected_borrow)) < 1e-9
    assert knowledge.scope_of("weekly_review_idea") == "llm"


def test_db_helpers_without_prior_init_and_malformed_json(tmp_path):
    fresh = tmp_path / "uninitialized.db"
    assert db.has_weekly_review("2026-11-23", db_path=fresh) is False
    assert db.get_weekly_reviews(db_path=fresh) == []
    assert db.get_build_backlog(db_path=fresh) == []
    assert db.save_build_backlog_items("2026-11-23", [{"title": "Тест"}], db_path=fresh) == 1
    assert db.save_weekly_review("2026-11-23", facts={"not": "a list"}, dates=["bad", 1], db_path=fresh) > 0

    # Проверка устойчивости site_view и dossier при битом/не-списочном JSON в БД
    db.save_weekly_review(
        week=date.today().isoformat(),
        facts='{"broken": true}',
        dates='["not_a_dict"]',
        ideas='"oops"',
        backlog='123',
    )
    sv = wr.site_view()
    assert sv["latest"]["facts"] == []
    assert sv["latest"]["dates"] == []
    assert sv["latest"]["ideas"] == []
    assert sv["latest"]["backlog"] == []
    assert dossier.build({"secid": "SBER", "name": "Сбербанк", "sec_type": "stock"}, parts=("weekly_review",)) == []


def test_weekly_review_rolls_back_review_and_backlog_then_retries_tuesday(tmp_path, monkeypatch):
    _seed_raw_news("Сбербанк: событие суда", published="2026-11-21")
    news_id = _raw_news_id("Сбербанк: событие суда")
    db.save_build_backlog_items("2026-11-16", [{"title": "Уже в бэклоге"}], today=MONDAY - timedelta(days=7))
    monkeypatch.setattr(agent_brain, "_call_llm_json_ex", lambda *a, **k: {
        "status": "ok", "model": "deepseek-v4-pro",
        "data": {"facts": [{"category": "суд", "importance": "важно", "issuer": "SBER", "ticker": "SBER", "summary": "Факт", "in_portfolio": True, "ids": [news_id]}], "dates": []},
    })
    with db.get_conn() as conn:
        conn.execute("""
            CREATE TRIGGER fail_weekly_review BEFORE INSERT ON weekly_reviews
            BEGIN SELECT RAISE(ABORT, 'disk err'); END
        """)
    knowledge_path = tmp_path / "absent.json"
    assert wr.run(MONDAY, knowledge_path=knowledge_path)["status"] == "error"
    assert not db.has_weekly_review(MONDAY.isoformat())
    assert [r["title"] for r in db.get_build_backlog()] == ["Уже в бэклоге"]

    with db.get_conn() as conn:
        conn.execute("DROP TRIGGER fail_weekly_review")
    res = wr.run(TUESDAY, knowledge_path=knowledge_path)
    assert res["status"] == "ok" and res["facts"] == 1 and res["backlog_saved"] == 0
    assert wr.run(TUESDAY, knowledge_path=knowledge_path)["status"] == "already_done"
    assert [r["title"] for r in db.get_build_backlog()] == ["Уже в бэклоге"]
    assert db.save_weekly_review_and_backlog(
        MONDAY.isoformat(), "other", [], [], [{"title": "Дубль выпуска"}], {}, TUESDAY,
    ) is None
    assert len(db.get_build_backlog()) == 1


def test_weekly_review_idempotent_on_post_save_failure_closed_cap_and_tainted(tmp_path, monkeypatch):
    import default_risk as dr
    _seed_portfolio()
    _seed_raw_news("ЕвроТранс попал под иск", published="2026-11-21")

    # 1. Облигация получает benchmark='RGBITR'
    ideas_bond = wr._process_server_ideas(
        [{"ticker": "RU000A105AA1", "direction": "buy", "horizon_days": 20, "reason": "Рост", "hypothesis": "Облигация"}],
        db.get_portfolio(),
        "deepseek-v4-pro",
    )
    assert len(ideas_bond) == 1
    with db.get_conn() as conn:
        row = dict(conn.execute("SELECT benchmark, direction, in_stats, rule_rev FROM sent_ideas WHERE id = ?", (ideas_bond[0]["id"],)).fetchone())
    assert row["benchmark"] == "RGBITR" and row["direction"] == 1 and row["in_stats"] == 1
    assert row["rule_rev"] == learning.current_rule_rev(wr.SIGNAL)

    # 2. _closed_block ограничен MAX_CLOSED_CHARS
    big_k = tmp_path / "big_knowledge.json"
    big_k.write_text(json.dumps({
        "research": [{"hypothesis": f"Гипотеза {i} " + ("х" * 300), "conclusion": "закрыто"} for i in range(100)],
    }, ensure_ascii=False), encoding="utf-8")
    closed_text = wr._closed_block(big_k)
    assert len(closed_text) <= wr.MAX_CLOSED_CHARS

    # 3. Запуск понедельника не пишет build_backlog/sent_ideas и идемпотентен во вторник.
    monkeypatch.setattr(agent_brain, "_call_llm_json_ex", lambda *a, **k: {
        "status": "ok",
        "model": "deepseek-v4-pro",
        "data": {"facts": [], "dates": [], "server_ideas": [], "build_backlog": [{"title": "Идея"}]},
    })
    res_mon = wr.run(MONDAY, knowledge_path=big_k)
    assert res_mon["status"] == "ok" and res_mon["ideas_saved"] == 0 and res_mon["backlog_saved"] == 0
    assert db.has_weekly_review("2026-11-23") is True
    assert db.get_build_backlog() == []
    assert wr.run(TUESDAY, knowledge_path=big_k)["status"] == "already_done"

    # 4. Важные факты weekly_reviews по портфелю попадают в default_risk.tainted_issuers (за 20 дней)
    db.save_weekly_review(
        week=MONDAY.isoformat(),
        facts=[
            {"category": "суд", "importance": "важно", "issuer": "ЕвроТранс", "ticker": "", "summary": "Иск на 1 млрд", "in_portfolio": True},
            {"category": "дивиденды", "importance": "важно", "issuer": "Сбербанк", "ticker": "SBER", "summary": "Дивиденды", "in_portfolio": True},
            {"category": "санкции", "importance": "важно", "issuer": "ЛУКОЙЛ", "ticker": "LKOH", "summary": "Вне портфеля", "in_portfolio": False},
        ],
    )
    t = dr.tainted_issuers(MONDAY + timedelta(days=5))
    assert "RU000A105AA1" in t["isins"]
    assert "SBER" not in t["secids"] and "LKOH" not in t["secids"]
    # Старше 20 дней — уже не блокирует
    t_old = dr.tainted_issuers(MONDAY + timedelta(days=25))
    assert "RU000A105AA1" not in t_old["isins"]

    # 5. db.get_weekly_reviews / db.get_build_backlog не зовут init_db и ловят OperationalError
    empty_sqlite = tmp_path / "empty_no_tables.db"
    with sqlite3.connect(empty_sqlite) as c:
        c.execute("CREATE TABLE dummy (x INT)")
    monkeypatch.setattr(db, "init_db", lambda *a, **k: (_ for _ in ()).throw(AssertionError("init_db must not be called")))
    assert db.get_weekly_reviews(db_path=empty_sqlite) == []
    assert db.get_build_backlog(db_path=empty_sqlite) == []


def test_closed_context_reads_only_reviewed_hypotheses(tmp_path):
    queue = tmp_path / "hypotheses-queue.md"
    queue.write_text(
        "| 1 | Проверена | условие | бумаги | В | 5 | 20 | обзор | не прошло — [отчёт](x) |\n"
        "| 2 | На очереди | условие | бумаги | В | 5 | 20 | обзор | в очереди |\n",
        encoding="utf-8",
    )
    text = wr._closed_block(tmp_path / "knowledge.json", queue_path=queue)
    assert "очередь №1: Проверена (не прошло)" in text
    assert "На очереди" not in text


def test_weekly_review_reads_filtered_raw_and_disclosures_with_heartbeat(tmp_path, monkeypatch):
    import disclosure_feed as df

    recent_mon = date.today() - timedelta(days=date.today().weekday())
    recent_sat = (recent_mon - timedelta(days=2)).isoformat()
    portfolio = [
        {"name": "Сбербанк", "secid": "SBER", "isin": "RU0009029540", "sec_type": "stock"},
        {"name": "Банк ВТБ", "secid": "VTBR", "isin": "RU000A0JP5V6", "sec_type": "stock"},
        {"name": "ГК Самолет БО-П13", "secid": "RU000A107RZ0", "isin": "RU000A107RZ0", "sec_type": "bond"},
    ]

    raw_path = tmp_path / "raw.db"
    monkeypatch.setattr(db, "raw_news_path", lambda: raw_path)
    db.save_raw_news([
        {"source": "ТАСС", "title": "Ставка ЦБ в фокусе ТАСС", "link": "https://t/1", "published": recent_sat},
        {"source": "РИА Новости", "title": "ОФЗ в фокусе РИА", "link": "https://t/2", "published": recent_sat},
        {"source": "Smart-Lab", "title": "Мнение с форума про Сбербанк", "link": "https://t/3", "published": recent_sat},
        {"source": "РБК", "title": "Светская хроника без финансов", "link": "https://t/4", "published": recent_sat},
        {"source": "Интерфакс", "title": "Сбербанк утвердил новую программу", "link": "https://t/5", "published": recent_sat},
        {"source": "Прайм", "title": "АКРА повысило рейтинг облигаций", "link": "https://t/6", "published": recent_sat},
        {"source": "ЦБ РФ", "title": "Информационное сообщение", "link": "https://t/7", "published": recent_sat},
        {"source": "Интерфакс", "title": "ВТБ обновил прогноз", "link": "https://t/8", "published": recent_sat},
        {"source": "РБК", "title": "Девелопер Самолёт перенёс встречу", "link": "https://t/9", "published": recent_sat},
    ], raw_path)
    df.save([
        {"msg_id": 10, "published": f"{recent_sat}T10:00:00+00:00", "org": "Сбербанк", "inn": "7707083893",
         "title": "Выплаченные доходы по эмиссионным ценным бумагам эмитента", "event_date": None, "url": "https://d/10"},
        {"msg_id": 11, "published": f"{recent_sat}T11:00:00+00:00", "org": "ВИМ Ликвидность", "inn": "7707083893",
         "title": "Стоимость чистых активов и расчетная стоимость инвестиционного пая", "event_date": None, "url": "https://d/11"},
        {"msg_id": 12, "published": f"{recent_sat}T12:00:00+00:00", "org": "Сбербанк", "inn": "7707083893",
         "title": "Неисполнение обязательств перед владельцами облигаций", "event_date": None, "url": "https://d/12"},
        {"msg_id": 13, "published": f"{recent_sat}T13:00:00+00:00", "org": "Эмитент", "inn": "7707083893",
         "title": "Завершение размещения срочное", "event_date": None, "url": "https://d/13"},
    ], {"7707083893": "SBER"}, {"7707083893"}, raw_path)
    with sqlite3.connect(raw_path) as rconn, rconn:
        rconn.execute("UPDATE disclosures SET tg_kind = 'urgent' WHERE msg_id = 13")

    lines, src = wr._load_news(recent_mon, portfolio)
    assert src == "news_raw"
    joined = "\n".join(lines)
    assert "Сбербанк утвердил новую программу" in joined
    assert "ВТБ обновил прогноз" in joined
    assert "Девелопер Самолёт перенёс встречу" in joined
    assert "АКРА повысило рейтинг облигаций" in joined
    assert "ЦБ РФ | Информационное сообщение" in joined
    assert "АЗИПИ" in joined and "Неисполнение обязательств" in joined
    assert "Завершение размещения срочное" in joined
    assert "Ставка ЦБ в фокусе ТАСС" not in joined
    assert "ОФЗ в фокусе РИА" not in joined
    assert "Мнение с форума" not in joined
    assert "Светская хроника" not in joined
    assert "Выплаченные доходы" not in joined
    assert "Стоимость чистых активов" not in joined

    db.save_weekly_review(
        week=recent_mon.isoformat(),
        facts=[{"category": "рынок", "importance": "заметно", "issuer": "Индекс", "ticker": "", "summary": "Общий фон", "in_portfolio": False}],
        dates=[],
    )
    view = wr.site_view(today=recent_mon)
    assert view["quiet_portfolio_week"] is True
    assert len(view["sources"]) == 4
    assert {s["name"] for s in view["sources"]} == {"Биржа", "АЗИПИ", "Рейтинги", "ФНС"}

    # Промпт для не-брокера: фокус на портфеле, лимит на события вне портфеля и ids, защита от путаницы тикеров
    assert "не брокера" in wr.SYSTEM
    assert "простым человеческим языком" in wr.SYSTEM
    assert "Не путай похожие названия" in wr.SYSTEM
    assert "до 15" not in wr.SYSTEM and "до 10" not in wr.SYSTEM
    assert "объедини до 5 ids повторных публикаций" in wr.SYSTEM
    assert "не более 6 самых главных" in wr.SYSTEM
    assert "не более 5 id на один факт" in wr.SYSTEM
    assert "не генерируй списки и последовательности подряд идущих номеров" in wr.SYSTEM
    assert wr._RAW_KEYWORDS_RE.search("Минфин утвердил бюджет РФ и нефтяные пошлины")
    assert wr._RAW_KEYWORDS_RE.search("Газпром нарастил добычу") and not wr._RAW_KEYWORDS_RE.search("Открылся новый магазин техники")
    long_summary = "Ставка выросла. " + ("Пояснение для держателя облигаций. " * 12)
    parsed = wr.parse_facts([
        {"category": "рынок", "importance": "важно", "issuer": "ЦБ", "ticker": "", "summary": long_summary},
    ], [])
    assert len(parsed) == 1 and parsed[0]["category"] == "рынок" and 400 < len(parsed[0]["summary"]) <= 600
    grounded = wr.parse_facts([
        {"category": "рынок", "importance": "важно", "issuer": "ЦБ", "ticker": "", "summary": "Ставка", "ids": ["n1"]},
        {"category": "рынок", "importance": "важно", "issuer": "ЦБ", "ticker": "", "summary": "Выдумка", "ids": ["нет"]},
        {"category": "рынок", "importance": "важно", "issuer": "ЦБ", "ticker": "", "summary": "Без ссылки"},
    ], [], known_ids={"n1"})
    assert [f["summary"] for f in grounded] == ["Ставка"]
    assert "NEWS:" in wr._build_prompt(date(2026, 12, 7), "2026-12-07", ["n1 | 2026-12-07 | ЦБ | Ставка"], [])


def test_load_news_bad_published_falls_back_to_first_seen_at(tmp_path, monkeypatch):
    raw_path = tmp_path / "raw_bad_pub.db"
    monkeypatch.setattr(db, "raw_news_path", lambda: raw_path)
    today = date(2026, 12, 14)
    seen = "2026-12-12T09:00:00+00:00"
    db.save_raw_news([{
        "source": "Интерфакс",
        "title": "АКРА понизило рейтинг эмитента",
        "link": "https://example.com/bad-pub",
        "published": "not-a-date",
        "description": "тест",
    }], raw_path)
    with sqlite3.connect(raw_path) as rconn, rconn:
        rconn.execute("UPDATE news_raw SET first_seen_at = ?", (seen,))

    lines, src = wr._load_news(today, [])
    assert src == "news_raw"
    assert len(lines) == 1
    assert "| 2026-12-12 | Интерфакс | АКРА понизило рейтинг эмитента" in lines[0]


def test_load_news_disclosures_survive_broken_news_raw_and_keep_source_label(tmp_path, monkeypatch):
    import disclosure_feed as df

    raw_path = tmp_path / "raw_disc_only.db"
    monkeypatch.setattr(db, "raw_news_path", lambda: raw_path)
    today = date(2026, 12, 14)
    recent = "2026-12-12T10:00:00+00:00"
    portfolio = [{"secid": "SBER", "isin": "RU0009029540", "name": "Сбербанк", "sec_type": "stock"}]
    df.save([{
        "msg_id": 42, "published": recent, "org": "Сбербанк", "inn": "7707083893",
        "title": "Неисполнение обязательств по облигациям", "event_date": None, "url": "https://d/42",
    }], {"7707083893": "SBER"}, {"7707083893"}, raw_path)
    with sqlite3.connect(raw_path) as rconn, rconn:
        # Имитируем сломанную схему news_raw (нет нужной колонки first_seen_at).
        rconn.execute("CREATE TABLE news_raw (id INTEGER PRIMARY KEY, title TEXT)")

    lines, src = wr._load_news(today, portfolio)
    assert src == "disclosures"
    assert len(lines) == 1
    assert "АЗИПИ" in lines[0] and "Неисполнение обязательств" in lines[0]


def test_weekly_review_sends_tg_alert_only_on_critical_portfolio_risk(tmp_path, monkeypatch):
    import tg_notifier

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "wr-alert.db")
    db.init_db()
    db.save_portfolio([
        {"isin": "RU000A10RISK", "secid": "RISK1", "name": "РискЭмитент", "sec_type": "bond", "currency": "RUB", "quantity": 10},
    ])
    sent: list[str] = []
    monkeypatch.setattr(tg_notifier, "configured", lambda: True)
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda text, **k: sent.append(text) or True)
    monkeypatch.setattr(wr, "_load_news", lambda today, port: (["n1 | 2026-12-14 | ЦБ | Проблема", "n2 | 2026-12-14 | РБК | Фон"], "news_raw"))

    # 1) Незначительная/рыночная новость без риска по портфелю -> Telegram молчит
    monkeypatch.setattr(
        wr.agent_brain,
        "_call_llm_json_ex",
        lambda *a, **k: {
            "status": "ok",
            "model": "deepseek-flash",
            "data": {
                "facts": [{"category": "рынок", "importance": "заметно", "issuer": "Индекс", "ticker": "", "summary": "Фон", "ids": ["n2"]}],
                "dates": [],
            },
        },
    )
    res_quiet = wr.run(today=date(2026, 12, 14))
    assert res_quiet["status"] == "ok" and res_quiet["tg_alerted"] is False and sent == []

    # 2) Критический риск по бумаге портфеля -> отправляет 1 краткий сигнал
    monkeypatch.setattr(
        wr.agent_brain,
        "_call_llm_json_ex",
        lambda *a, **k: {
            "status": "ok",
            "model": "deepseek-flash",
            "data": {
                "facts": [{"category": "неплатёж", "importance": "важно", "issuer": "РискЭмитент", "ticker": "RISK1", "summary": "Задержка купона.", "ids": ["n1"]}],
                "dates": [],
            },
        },
    )
    res_alert = wr.run(today=date(2026, 12, 21))
    assert res_alert["status"] == "ok" and res_alert["tg_alerted"] is True
    assert len(sent) == 1 and "РискЭмитент" in sent[0] and "неплатёж" in sent[0]
    assert db.get_state(wr.TG_PENDING_KEY) is None

    # 3) Сбой доставки в понедельник -> во вторник сигнал повторяется без повторного вызова LLM
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda text, **k: False)
    res_fail = wr.run(today=date(2026, 12, 28))
    assert res_fail["status"] == "ok" and res_fail["tg_alerted"] is False
    assert db.get_state(wr.TG_PENDING_KEY)["week"] == "2026-12-28"

    sent_retry: list[str] = []
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda text, **k: sent_retry.append(text) or True)
    monkeypatch.setattr(wr.agent_brain, "_call_llm_json_ex", lambda *a, **k: (_ for _ in ()).throw(AssertionError("LLM must not rerun")))
    res_retry = wr.run(today=date(2026, 12, 29))  # вторник той же недели
    assert res_retry["status"] == "already_done" and res_retry["tg_alerted"] is True
    assert len(sent_retry) == 1 and "РискЭмитент" in sent_retry[0]
    assert db.get_state(wr.TG_PENDING_KEY) is None

    # 4) F4: если сбой случился и во вторник, отложенный сигнал досылается в среду без вызова LLM
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda text, **k: False)
    db.set_state(wr.TG_PENDING_KEY, {"week": "2026-12-28", "risks": [{"issuer": "РискЭмитент", "category": "неплатёж", "summary": "Задержка."}]})
    sent_wed: list[str] = []
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda text, **k: sent_wed.append(text) or True)
    res_wed = wr.run(today=date(2026, 12, 30))  # среда той же недели
    assert res_wed["status"] == "already_done" and res_wed["tg_alerted"] is True
    assert len(sent_wed) == 1 and "РискЭмитент" in sent_wed[0]
    assert db.get_state(wr.TG_PENDING_KEY) is None

    # Устаревший pending прошлой недели очищается в новой неделе без отправки
    db.set_state(wr.TG_PENDING_KEY, {"week": "2026-12-21", "risks": [{"issuer": "Старый", "category": "суд", "summary": "Старое."}]})
    sent_stale: list[str] = []
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda text, **k: sent_stale.append(text) or True)
    res_stale = wr.run(today=date(2027, 1, 6))  # среда новой недели
    assert res_stale["status"] == "not_run_day"
    assert sent_stale == []
    assert db.get_state(wr.TG_PENDING_KEY) is None



def test_repeated_facts_merge_verified_sources_and_preserve_distinct_issues():
    fact = dict(category="суд", importance="заметно", issuer="Тест", ticker="RU0000000001",
                summary="Подан иск", ids=["n1"])
    facts = wr.parse_facts([fact] * 36 + [
        dict(fact, ids=["n2"], importance="важно"), dict(fact, ids=["fake"]),
        dict(fact, ticker="RU0000000002"), dict(fact, summary="Второе событие")
    ], [], known_ids={"n1", "n2"})
    assert len(facts) == 3 and facts[0]["ids"] == ["n1", "n2"]
    assert facts[0]["importance"] == "важно"
    merged = wr.parse_facts([fact, dict(fact, ids=["n2"])], [])
    assert merged[0]["ids"] == ["n1", "n2"]
    assert fact["ids"] == ["n1"]
    event = dict(fact, date=TUESDAY.isoformat(), event="Слушание")
    assert len(wr.parse_dates([event, event, dict(event, ticker="RU0000000002")], MONDAY, [])) == 2


def test_truncated_weekly_response_not_published_or_retried_in_same_run(monkeypatch):
    calls = []
    def incomplete(*args, **kwargs):
        calls.append(kwargs["max_tokens"])
        return dict(status="truncated", data={"facts": [], "dates": []})
    monkeypatch.setattr(wr, "_load_news", lambda *args: (["n1 | Новость"], "test"))
    monkeypatch.setattr(llm_usage, "budget_exceeded", lambda: False)
    monkeypatch.setattr(agent_brain, "_call_llm_json_ex", incomplete)
    assert wr.run(MONDAY)["task_status"] == "error"
    assert calls == [24000] and not db.has_weekly_review(MONDAY.isoformat())


def test_long_review_reuses_only_verified_part(monkeypatch):
    lines = ["n1 | Первая", "n2 | Вторая"]
    monkeypatch.setattr(wr, "SPLIT_NEWS_CHARS", 8)
    monkeypatch.setattr(wr, "_load_news", lambda *a: (lines, "test"))
    monkeypatch.setattr(llm_usage, "budget_exceeded", lambda: False)
    calls = []
    def reply(system, prompt, model, **kw):
        calls.append((prompt, kw["max_tokens"]))
        if len(calls) == 2:
            return {"status": "truncated"}
        fact = dict(category="суд", importance="заметно", issuer="Тест", summary="Событие", ids=["n1"])
        return dict(status="ok", data=dict(facts=[fact, dict(fact, ids=["n2"], summary="Второе")], dates=[]))
    monkeypatch.setattr(agent_brain, "_call_llm_json_ex", reply)
    assert wr.run(MONDAY)["status"] == "truncated"
    assert not db.has_weekly_review(MONDAY.isoformat())
    assert db.get_state(wr.PART_KEY)
    lines[1] += " + новая информация"
    result = wr.run(TUESDAY)
    assert result["facts"] == 2 and result["status"] == "ok"
    assert len(calls) == 3 and all(n == 12000 for _, n in calls)
    assert "новая информация" in calls[-1][0] and "n1 |" not in calls[-1][0]
    assert not db.get_state(wr.PART_KEY)


def test_split_review_stops_at_budget_and_rejects_missing_dates(monkeypatch):
    lines = ["n1 | Первая", "n2 | Вторая"]
    monkeypatch.setattr(wr, "SPLIT_NEWS_CHARS", 8)
    monkeypatch.setattr(wr, "_load_news", lambda *a: (lines, "test"))
    checks = iter([False, True, False, False])
    monkeypatch.setattr(llm_usage, "budget_exceeded", lambda: next(checks))
    replies = iter([dict(facts=[], dates=[]), dict(facts=[])])
    monkeypatch.setattr(agent_brain, "_call_llm_json_ex", lambda *a, **k: dict(status="ok", data=next(replies)))
    assert wr.run(MONDAY)["task_status"] == "partial"
    assert not db.has_weekly_review(MONDAY.isoformat())
    assert wr.run(TUESDAY)["status"] == "broken"
    assert not db.has_weekly_review(MONDAY.isoformat())


def test_large_week_shortlists_once_preserves_risk_sources_and_budget(monkeypatch):
    _seed_portfolio()
    lines = [f"n{i} | 2026-12-01 | Пресса | Событие {i}" for i in range(466)]
    lines.append("d901 | 2026-12-01 | АЗИПИ | Важное неисполнение обязательства")
    monkeypatch.setattr(wr, "_load_news", lambda *args: (lines, "test"))
    monkeypatch.setattr(llm_usage, "budget_exceeded", lambda: False)
    tokens, used = [], []

    def reply(system, prompt, model, **kwargs):
        tokens.append(kwargs["max_tokens"])
        if system == wr.SELECT_SYSTEM:
            # 149 строк с 61 уникальным источником. Дубли отсекаются до написания пояснений.
            return dict(status="ok", data=dict(ids=[f"n{i % 61}" for i in range(149)]))
        batch = prompt.split("\nNEWS:\n")[1].split("\nEND NEWS")[0].splitlines()
        assert 1 <= len(batch) <= wr.BATCH_ROWS
        ids = [row.split()[0] for row in batch]
        used.extend(ids)
        facts = [dict(category="суд", importance="заметно", issuer="Сбербанк", ticker="SBER",
                      summary=f"Событие {i}", ids=[i]) for i in ids]
        return dict(status="ok", data=dict(facts=facts + facts, dates=[]))

    monkeypatch.setattr(agent_brain, "_call_llm_json_ex", reply)
    result = wr.run(MONDAY)
    assert result["facts"] == 62
    assert used == ["d901"] + [f"n{i}" for i in range(61)]
    assert sum(tokens) <= 24_000 and len(tokens) == 4
    assert db.get_state(wr.PART_KEY) is None


@pytest.mark.parametrize("selection", [
    {"status": "truncated", "data": {"ids": ["n1"]}},
    {"status": "ok", "data": {"ids": ["n1", "unknown"]}},
    {"status": "ok", "data": {"ids": "n1"}},
    {"status": "ok", "data": {"ids": []}},
])
def test_bad_shortlist_never_published(monkeypatch, selection):
    lines = [f"n{i} | Новость" for i in range(80)]
    monkeypatch.setattr(wr, "_load_news", lambda *a: (lines, "test"))
    monkeypatch.setattr(llm_usage, "budget_exceeded", lambda: False)
    monkeypatch.setattr(agent_brain, "_call_llm_json_ex", lambda *a, **k: selection)
    assert wr.run(MONDAY)["status"] in ("truncated", "broken")
    assert not db.has_weekly_review(MONDAY.isoformat()) and not db.get_state(wr.PART_KEY)


def test_large_review_retries_only_missing_summary(monkeypatch):
    lines = [f"n{i} | Новость" for i in range(80)]
    monkeypatch.setattr(wr, "_load_news", lambda *a: (lines, "test"))
    monkeypatch.setattr(llm_usage, "budget_exceeded", lambda: False)
    calls = []

    def reply(system, prompt, model, **kwargs):
        calls.append(system)
        if system == wr.SELECT_SYSTEM:
            return dict(status="ok", data=dict(ids=["n1"]))
        if len(calls) == 2:
            return dict(status="truncated", data=dict(facts=[], dates=[]))
        return dict(status="ok", data=dict(facts=[], dates=[]))

    monkeypatch.setattr(agent_brain, "_call_llm_json_ex", reply)
    assert wr.run(MONDAY)["status"] == "truncated"
    assert not db.has_weekly_review(MONDAY.isoformat())
    assert wr.run(TUESDAY)["status"] == "ok"
    assert calls == [wr.SELECT_SYSTEM, wr.SYSTEM, wr.SYSTEM]


def test_clipped_json_cannot_be_recovered_from_embedded_object():
    from types import SimpleNamespace
    msg = SimpleNamespace(content='{"partial":[{"facts":[],"dates":[]},')
    resp = SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", message=msg)])
    assert agent_brain._parse_json_ex(resp, "test", strict_json=True)["status"] == "broken"


def test_shortlist_bound_preserves_risks_and_ignores_source_name():
    lines = [f"n{i} | 2026-12-01 | Пресса | Рынок {i}" for i in range(150)]
    lines += ["d911 | 2026-12-01 | АЗИПИ | Невыплата купона", "d912 | дата | Дефолт | Новая ставка"]
    picked = wr._selected_lines([f"n{i}" for i in range(150)], lines, [])
    assert len(picked) == wr.MAX_SELECTED and picked[0] == lines[-2] and lines[-1] not in picked
    assert len(wr._summary_batches(picked)) == 4


_RISK_POS = {"isin": "RU000A10RISK", "secid": "RISK1", "name": "РискЭмитент", "sec_type": "bond", "currency": "RUB", "quantity": 10}


def _run_rating_review(monkeypatch, day, headline, summary, importance="важно", issuer="РискЭмитент", ticker="RISK1"):
    import tg_notifier

    sent: list[str] = []
    monkeypatch.setattr(tg_notifier, "configured", lambda: True)
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda text, **k: sent.append(text) or True)
    monkeypatch.setattr(llm_usage, "budget_exceeded", lambda: False)
    news = [f"n1 | {day.isoformat()} | АКРА | {headline}", f"n2 | {day.isoformat()} | РБК | Рынок без событий по портфелю"]
    fact = {"category": "рейтинг", "importance": importance, "issuer": issuer, "ticker": ticker, "summary": summary, "ids": ["n1"]}
    monkeypatch.setattr(wr, "_load_news", lambda today, port: (news, "news_raw"))
    monkeypatch.setattr(wr.agent_brain, "_call_llm_json_ex", lambda *a, **k: {"status": "ok", "model": "deepseek-flash", "data": {"facts": [fact], "dates": []}})
    db.save_portfolio([_RISK_POS])
    return wr.run(today=day), sent


@pytest.mark.parametrize("kind,headline,summary,importance,issuer,ticker", [
    ("quiet", "АКРА подтвердило рейтинг РискЭмитент на уровне A-(RU), прогноз стабильный", "Подтверждение рейтинга, прогноз стабильный", "важно", "РискЭмитент", "RISK1"),
    ("quiet", "АКРА повысило рейтинг РискЭмитент до A(RU), прогноз стабильный", "Повышение рейтинга без ухудшения", "важно", "РискЭмитент", "RISK1"),
    ("alert", "АКРА понизило рейтинг РискЭмитент до BB+(RU)", "Понижение рейтинга", "важно", "РискЭмитент", "RISK1"),
    ("alert", "АКРА отозвало кредитный рейтинг РискЭмитент", "Отзыв рейтинга", "важно", "РискЭмитент", "RISK1"),
    ("alert", "АКРА подтвердило рейтинг РискЭмитент на уровне BBB+(RU) и ухудшило прогноз до негативного", "Рейтинг без изменения, прогноз негативный", "заметно", "РискЭмитент", "RISK1"),
    ("foreign", "АКРА понизило рейтинг ЧужойЭмитент до CCC(RU)", "Понижен рейтинг", "важно", "ЧужойЭмитент", "RISK1"),
    ("contradict", "АКРА снизило рейтинг РискЭмитент до B+(RU)", "АКРА подтвердило рейтинг и повысило прогноз", "заметно", "РискЭмитент", "RISK1"),
    ("doubt", "АКРА подтвердило рейтинг РискЭмитент на уровне BBB(RU), прогноз стабильный", "АКРА понизило рейтинг РискЭмитент", "важно", "РискЭмитент", "RISK1"),
])
def test_rating_original_drives_alert_quarantine_and_pending(monkeypatch, kind, headline, summary, importance, issuer, ticker):
    import default_risk

    day = date(2026, 12, 14)
    res, sent = _run_rating_review(monkeypatch, day, headline, summary, importance, issuer, ticker)
    alert = kind in ("alert", "contradict")
    assert res["status"] == "ok" and res["tg_alerted"] is alert and bool(sent) is alert
    if alert:
        assert len(sent) == 1 and "РискЭмитент" in sent[0]
    assert db.get_state(wr.TG_PENDING_KEY) is None
    default_risk.invalidate_tainted_cache()
    assert ("RISK1" in default_risk.tainted_issuers(day)["secids"]) is alert
    lines = dossier.weekly_review_lines(_RISK_POS, day)
    if kind == "doubt":
        assert any("требует проверки" in line.lower() for line in lines)
    if kind == "foreign":
        assert lines and "не подтверждает" in lines[0] and "ЧужойЭмитент" not in lines[0]


def test_stale_rating_review_stays_in_dossier_and_repeat_is_silent(monkeypatch):
    import default_risk

    day = date(2026, 11, 2)
    res, sent = _run_rating_review(monkeypatch, day, "АКРА понизило рейтинг РискЭмитент до BB(RU)", "Понижение рейтинга")
    assert res["tg_alerted"] is True and len(sent) == 1 and db.get_state(wr.TG_PENDING_KEY) is None
    monkeypatch.setattr(wr.agent_brain, "_call_llm_json_ex", lambda *a, **k: (_ for _ in ()).throw(AssertionError("повтор")))
    assert wr.run(today=day)["status"] == "already_done" and len(sent) == 1
    later = date(2026, 11, 23)
    default_risk.invalidate_tainted_cache()
    assert "RISK1" in default_risk.tainted_issuers(day)["secids"]
    assert "RISK1" not in default_risk.tainted_issuers(later)["secids"]
    assert dossier.weekly_review_lines(_RISK_POS, later)
    assert dossier.weekly_review_lines(_RISK_POS, day + timedelta(days=31)) == []


@pytest.mark.parametrize("headline,expected", [
    ("АКРА подтвердило рейтинг и отозвало его", "threat"),
    ("Прогноз по рейтингу изменён с негативного на стабильный", "benign"),
    ("Рейтинг не был понижен", "uncertain"),
    ("Риска снижения рейтинга нет", "uncertain"),
    ("Рейтинг подтверждён, прогноз изменён на негативный", "threat"),
    ("АКРА подтвердило кредитный рейтинг ПАО «Газпром» на уровне ruAAA, прогноз развивающийся", "benign"),
    ("АКРА изменило прогноз по рейтингу со стабильного на развивающийся", "threat"),
    ("АКРА не стало понижать рейтинг компании", "uncertain"),
    ("АКРА подтвердило рейтинг и не будет понижать его", "benign"),
    ("АКРА вывело рейтинг компании из-под наблюдения", "benign"),
])
def test_rating_phrasing(headline, expected):
    assert wr._classify_rating(headline) == expected


def test_rating_subject_multi_isin_and_subsidiary_guards():
    bond = {"isin": "RU000A105VG3", "secid": "RU000A105VG3", "name": "Газпром Капитал", "sec_type": "bond"}
    gazp = {"isin": "RU0007661625", "secid": "GAZP", "name": "Газпром", "sec_type": "stock"}
    sber = {"isin": "RU0009029540", "secid": "SBER", "name": "Сбербанк", "sec_type": "stock"}
    assert wr._rating_subject("АКРА понизило рейтинг ПАО «Газпром», выпуски RU000A105VG3 и RU000A0JX0J2", [bond])
    assert not wr._rating_subject("АКРА понизило рейтинг Газпром энергохолдинга", [gazp])
    assert not wr._rating_subject("Понижен рейтинг ООО «Вектор»; бумаги SBER", [sber])
    assert wr._rating_subject("АКРА понизило рейтинг SBER до AA(RU)", [sber])


def test_pre_verification_rating_does_not_repeat_or_block(monkeypatch):
    import default_risk

    db.save_portfolio([_RISK_POS])
    old = dict(category="рейтинг", ticker="RISK1", importance="важно", in_portfolio=True,
               summary="Рейтинг подтверждён без изменений, прогноз стабильный.")
    db.save_weekly_review(MONDAY.isoformat(), facts=[old])
    db.set_state(wr.TG_PENDING_KEY, {"week": MONDAY.isoformat(), "risks": [old]})
    monkeypatch.setattr(wr, "_send_critical_alert", lambda *a: pytest.fail("Ложное уведомление"))
    assert not wr.run(TUESDAY)["tg_alerted"]
    assert db.get_state(wr.TG_PENDING_KEY) is None
    assert "RISK1" not in default_risk.tainted_issuers(TUESDAY)["secids"]


@pytest.mark.parametrize("headline,sber_exp,gazp_exp", [
    ("АКРА подтвердило рейтинг Сбербанка; понизило рейтинг Газпрома", "benign", "threat"),
    ("АКРА подтвердило рейтинг Сбербанка, а рейтинг Газпрома понизило", "benign", "threat"),
    ("АКРА подтвердило рейтинг Сбербанка и понизило рейтинг Газпрома", "benign", "threat"),
    ("АКРА понизило рейтинг Газпрома; подтвердило рейтинг Сбербанка", "benign", "threat"),
    ("АКРА подтвердило рейтинг Сбербанка; по Газпрому — рейтинг понижен", "benign", "threat"),
    ("АКРА подтвердило рейтинг RU0009029540; понизило рейтинг RU0007661625", "benign", "threat"),
    ("АКРА подтвердило рейтинг SBER, а рейтинг GAZP понизило", "benign", "threat"),
    ("SBER — рейтинг подтверждён; GAZP — рейтинг понижен", "benign", "threat"),
    ("АКРА подтвердило рейтинг Сбербанка; прогноз по рейтингу Газпрома негативный", "benign", "threat"),
    ("АКРА подтвердило рейтинг Сбербанка, а рейтинг Газпрома понизило; прогноз негативный", "benign", "threat"),
    ("Сбербанк и Газпром: АКРА подтвердило один рейтинг, а другой рейтинг понизило", "uncertain", "uncertain"),
    ("АКРА понизило рейтинги Сбербанка и Газпрома", "threat", "threat"),
])
def test_verify_ratings_binds_action_and_issuer_per_clause(headline, sber_exp, gazp_exp):
    import default_risk

    sber = {"isin": "RU0009029540", "secid": "SBER", "name": "Сбербанк", "sec_type": "stock", "quantity": 10, "currency": "RUB"}
    gazp = {"isin": "RU0007661625", "secid": "GAZP", "name": "Газпром", "sec_type": "stock", "quantity": 10, "currency": "RUB"}
    portfolio = [sber, gazp]
    db.save_portfolio(portfolio)
    facts = [
        {"category": "рейтинг", "importance": "важно", "issuer": "Сбербанк", "ticker": "SBER",
         "summary": headline, "in_portfolio": True, "ids": ["n1"]},
        {"category": "рейтинг", "importance": "заметно", "issuer": "Газпром", "ticker": "GAZP",
         "summary": headline, "in_portfolio": True, "ids": ["n1"]},
    ]
    wr.verify_ratings(facts, [f"n1 | 2026-12-30 | АКРА | {headline}"], portfolio)
    assert [f["rating_check"] for f in facts] == [sber_exp, gazp_exp]
    assert [f["importance"] for f in facts] == [
        "важно" if sber_exp == "threat" else "заметно",
        "важно" if gazp_exp == "threat" else "заметно",
    ]
    db.save_weekly_review(MONDAY.isoformat(), facts=facts)
    default_risk.invalidate_tainted_cache()
    tainted = default_risk.tainted_issuers(MONDAY)["secids"]
    assert ("SBER" in tainted) is (sber_exp == "threat")
    assert ("GAZP" in tainted) is (gazp_exp == "threat")


@pytest.mark.parametrize("headline,expected", [
    ("АКРА подтвердило рейтинг Сбербанка, снизило прогноз прибыли на 2027 год", "benign"),
    ("АКРА подтвердило рейтинг Сбербанка, ухудшило прогноз выручки на 2027 год", "benign"),
    ("АКРА подтвердило рейтинг Сбербанка, снизило прогноз ВВП на 2027 год", "benign"),
    ("АКРА подтвердило рейтинг Сбербанка; прогноз прибыли на 2027 год снижен", "benign"),
    ("АКРА снизило прогноз прибыли Сбербанка на 2027 год", "uncertain"),
    ("АКРА подтвердило рейтинг Сбербанка, снизило прогноз ВВП и ухудшило прогноз по рейтингу до негативного", "threat"),
    ("АКРА подтвердило рейтинг Сбербанка, прогноз изменён на негативный", "threat"),
    ("АКРА подтвердило рейтинг Сбербанка; прогноз негативный", "threat"),
    ("АКРА подтвердило рейтинг Сбербанка; понизило рейтинг", "uncertain"),
    ("АКРА подтвердило рейтинг Сбербанка; понизило рейтинг облигаций", "uncertain"),
    ("АКРА подтвердило рейтинг Сбербанка и отозвало его", "threat"),
    ("Подтверждён рейтинг Сбербанка, прогноз по рейтингу изменён со стабильного на негативный", "threat"),
    ("Подтверждён рейтинг Сбербанка, прогноз по рейтингу изменён с негативного на стабильный", "benign"),
])
def test_verify_ratings_financial_forecast_and_outlook_distinction(headline, expected):
    sber = {"isin": "RU0009029540", "secid": "SBER", "name": "Сбербанк", "sec_type": "stock"}
    fact = {"category": "рейтинг", "importance": "важно", "issuer": "Сбербанк", "ticker": "SBER",
            "summary": headline, "in_portfolio": True, "ids": ["n1"]}
    wr.verify_ratings([fact], [f"n1 | 2026-12-30 | АКРА | {headline}"], [sber])
    assert fact["rating_check"] == expected
    assert fact["importance"] == ("важно" if expected == "threat" else "заметно")


def test_verify_ratings_multi_isin_split_and_joint_downgrade():
    sber = {"isin": "RU0009029540", "secid": "SBER", "name": "Сбербанк", "sec_type": "stock"}
    bond1 = {"isin": "RU000A105VG3", "secid": "RU000A105VG3", "name": "Газпром Капитал", "sec_type": "bond"}
    bond2 = {"isin": "RU000A0JX0J2", "secid": "RU000A0JX0J2", "name": "Газпром Капитал БО-02", "sec_type": "bond"}
    portfolio = [sber, bond1, bond2]

    split_line = "n1 | 2026-12-30 | АКРА | АКРА подтвердило рейтинг Сбербанка; понизило рейтинг выпуска RU000A105VG3"
    split_facts = [
        {"category": "рейтинг", "importance": "важно", "issuer": "Сбербанк", "ticker": "SBER",
         "summary": "Подтверждение", "in_portfolio": True, "ids": ["n1"]},
        {"category": "рейтинг", "importance": "заметно", "issuer": "Газпром Капитал", "ticker": "RU000A105VG3",
         "summary": "Понижение", "in_portfolio": True, "ids": ["n1"]},
    ]
    wr.verify_ratings(split_facts, [split_line], portfolio)
    assert [f["rating_check"] for f in split_facts] == ["benign", "threat"]

    joint_line = "n2 | 2026-12-30 | АКРА | АКРА понизило рейтинг ПАО «Газпром», выпуски RU000A105VG3 и RU000A0JX0J2"
    joint_facts = [
        {"category": "рейтинг", "importance": "заметно", "issuer": "Газпром Капитал", "ticker": "RU000A105VG3",
         "summary": "Понижение", "in_portfolio": True, "ids": ["n2"]},
        {"category": "рейтинг", "importance": "заметно", "issuer": "Газпром Капитал БО-02", "ticker": "RU000A0JX0J2",
         "summary": "Понижение", "in_portfolio": True, "ids": ["n2"]},
    ]
    wr.verify_ratings(joint_facts, [joint_line], portfolio)
    assert [f["rating_check"] for f in joint_facts] == ["threat", "threat"]
