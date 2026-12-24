"""Точечные исправления аудита 16.11.2026 (модули ratings, bond_swap, div_rally, scout, weekly_thesis,
market_history, vtb_parser, agent_brain, news_radar). Без сети, нейросетей и Telegram."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

import data_guard
import db
import market_history as mh


@pytest.fixture(autouse=True)
def _tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "audit.db")
    db.init_db()
    data_guard.reset_memory()
    mh._DIVIDENDS_FAILED.clear()
    yield
    data_guard.reset_memory()
    mh._DIVIDENDS_FAILED.clear()


# --- 1. ratings -------------------------------------------------------------

def _fake_http(monkeypatch, page, status=200):
    import httpx

    class Resp:
        status_code = status
        text = page

    class Client:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def get(self, url): return Resp()

    monkeypatch.setattr(httpx, "Client", Client)


def _seed_rating(days_old: int):
    db.save_rating("RU1", "A", "АКРА A(RU)")
    old = (datetime.now(timezone.utc) - timedelta(days=days_old)).isoformat()
    with db.get_conn(db.DB_PATH) as conn:
        conn.execute("UPDATE bond_ratings SET updated_at = ? WHERE isin = 'RU1'", (old,))
    return old


NO_BLOCK = "<html><body>Страница временно недоступна</body></html>"


def test_ratings_refresh_for_keeps_known_rating_when_block_vanished(monkeypatch):
    import ratings
    old = _seed_rating(16)
    _fake_http(monkeypatch, NO_BLOCK)
    assert ratings.refresh_for(["RU1"], pause=0) == 0
    row = db.get_ratings()["RU1"]
    assert row["rating"] == "A" and row["updated_at"] == old


def test_ratings_refresh_keeps_known_rating_when_block_vanished(monkeypatch):
    import ratings
    old = _seed_rating(16)
    with db.get_conn(db.DB_PATH) as conn:
        conn.execute("UPDATE bond_ratings SET avg_turnover_rub = NULL WHERE isin = 'RU1'")
    db.save_portfolio([{"isin": "RU1", "name": "Тест", "sec_type": "bond", "quantity": 1, "currency": "RUB"}])
    with db.get_conn(db.DB_PATH) as conn:
        conn.execute("UPDATE bond_ratings SET updated_at = ? WHERE isin = 'RU1'", (old,))
    monkeypatch.setattr(ratings, "get_bond_turnover", lambda isin: 1000.0)
    monkeypatch.setattr(ratings.time, "sleep", lambda s: None)
    _fake_http(monkeypatch, NO_BLOCK)
    assert ratings.refresh() == 0
    row = db.get_ratings()["RU1"]
    assert row["rating"] == "A" and row["updated_at"] == old


def test_ratings_old_row_is_overwritten_even_without_block(monkeypatch):
    import ratings
    _seed_rating(30)
    db.save_rating("RU2", "A", "АКРА A")   # контрольная бумага подтверждает, что вёрстка жива
    import httpx

    class Resp:
        status_code = 200
        def __init__(self, text): self.text = text

    class Client:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def get(self, url): return Resp(NO_BLOCK if url.endswith("RU1") else "<p>Кредитный рейтинг АКРА A(RU)</p>")

    monkeypatch.setattr(httpx, "Client", Client)
    monkeypatch.setattr(ratings.time, "sleep", lambda s: None)
    assert ratings.refresh_for(["RU1"], pause=0) == 1
    assert db.get_ratings()["RU1"]["rating"] is None


def test_ratings_explicit_no_rating_is_saved(monkeypatch):
    """Явное «рейтинга нет» при прежнем рейтинге (18.11): сохраняется, только если вёрстка жива — другая страница
    прогона разобрана с рейтингом (иначе это мог быть сбой разбора, см. test_audit_1118)."""
    import ratings
    _seed_rating(16)
    db.save_rating("RU2", "A", "АКРА A")
    old = (datetime.now(timezone.utc) - timedelta(days=16)).isoformat()
    with db.get_conn(db.DB_PATH) as conn:
        conn.execute("UPDATE bond_ratings SET updated_at = ? WHERE isin = 'RU2'", (old,))
    import httpx

    class Resp:
        status_code = 200

        def __init__(self, text): self.text = text

    class Client:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def get(self, url): return Resp("<p>Кредитный рейтинг — нет</p>" if url.endswith("RU1") else "<p>Кредитный рейтинг АКРА A(RU)</p>")

    monkeypatch.setattr(httpx, "Client", Client)
    assert ratings.refresh_for(["RU1", "RU2"], pause=0) == 2
    assert db.get_ratings()["RU1"]["rating"] is None


def test_ratings_unknown_isin_without_block_saved_as_before(monkeypatch):
    import ratings
    _fake_http(monkeypatch, NO_BLOCK)
    assert ratings.refresh_for(["RU1"], pause=0) == 1
    assert "RU1" in db.get_ratings() and db.get_ratings()["RU1"]["rating"] is None


# --- 2. bond_swap -----------------------------------------------------------

def test_papers_forms():
    import bond_swap as bs
    assert [bs._papers(n) for n in (1, 3, 12, 21, 22, 5, 11, 111, 101)] == [
        "1 бумага", "3 бумаги", "12 бумаг", "21 бумага", "22 бумаги", "5 бумаг", "11 бумаг", "111 бумаг", "101 бумага"]


def test_weekly_text_shows_pick_that_swap_line_refers_to():
    import bond_swap as bs
    picks = [{"kind": "bond", "name": f"Бумага{n}", "quantity": 10, "price_limit": 99.0, "shown_yield": 18.0,
              "horizon_date": "2029-01-01", "rating": "A"} for n in (1, 2, 3)]
    swap = {"sign": "Б", "name": "Продаваемая", "sell_qty": 5, "proceeds": 5000.0, "sell_yield": 15.0, "sell_limit": 98.0,
            "isin": "RU1", "pair": {"no": 3}, "gain": 3.0}
    text = bs.weekly_text(picks, [swap])
    assert "купить №3" in text and "3. «Бумага3»" in text
    assert "Ещё" not in text
    short = bs.weekly_text(picks, [])
    assert "3. «Бумага3»" not in short and "Ещё 1 — на сайте." in short


# --- 3. div_rally -----------------------------------------------------------

def test_div_rally_sell_text_no_tomorrow():
    import div_rally
    assert "завтра" not in div_rally._sell_text({"name": "Лукойл", "secid": "LKOH"}).lower()
    assert "завтра" not in div_rally._sell_text({"name": "Лукойл", "secid": "LKOH"}, maybe=True).lower()


def test_div_rally_empty_index_is_error(monkeypatch):
    import div_rally
    monkeypatch.setattr(div_rally, "send_telegram_text", lambda t: True)
    monkeypatch.setattr(div_rally, "get_index_constituents", lambda idx: [])
    monkeypatch.setattr(div_rally, "fetch_dividends", lambda s: [])
    monkeypatch.setattr(div_rally.time, "sleep", lambda s: None)
    db.set_state(div_rally.STATE_KEY, None)
    result = div_rally.run(date(2026, 11, 10))
    assert "состав IMOEX пуст" in result["errors"]


# --- 4. scout ---------------------------------------------------------------

def _rating_event(text):
    return {"type": "rating", "text": text}


@pytest.mark.parametrize("text,serious", [
    ("НКР повысило рейтинг с BBB до A", False),
    ("АКРА подтвердило рейтинг A(RU) с прогнозом стабильный", False),
    ("Эксперт РА присвоило рейтинг ruCCC", True),
    ("Агентство: рейтинг снижен до C", True),
    ("Рейтинг компании ССС", True),
])
def test_scout_rating_serious(text, serious):
    import scout
    assert scout._is_serious(_rating_event(text)) is serious


def test_scout_confirm_serious_critical_without_events_is_info():
    import scout
    sev, kept = scout.confirm_serious({"severity": "critical", "events": []}, "Тест", date(2026, 11, 16))
    assert sev == "info" and kept == []


def test_scout_run_continues_after_failure(monkeypatch):
    import scout
    queue = [{"issuer": "Первый", "key": "p", "bonds": [{"isin": "A"}], "risky": False},
             {"issuer": "Второй", "key": "v", "bonds": [{"isin": "B"}], "risky": False}]
    monkeypatch.setattr(scout, "_llm_available", lambda *args: True)
    monkeypatch.setattr(scout, "watch_queue", lambda *a, **k: queue)
    monkeypatch.setattr(scout, "due_queue", lambda *a, **k: [])
    seen = []

    def fake_ask(issuer, today, attempts):
        seen.append(issuer)
        if issuer == "Первый":
            raise RuntimeError("сбой")
        return {"severity": "none", "events": [], "summary": "тихо"}

    monkeypatch.setattr(scout, "ask_merged", fake_ask)
    assert scout.run_scout([], force=True) == 0
    assert seen == ["Первый", "Второй"]
    assert db.get_issuer_last_checked()  # второй эмитент сохранён


# --- 5. дивиденды в стопе тезиса -------------------------------------------

def test_stop_info_not_ok_when_dividends_not_loaded(monkeypatch):
    import weekly_thesis as wt
    monkeypatch.setattr(mh, "_fetch_dividends", lambda secid: None)
    start = date(2026, 11, 16)
    assert wt._stop_info("stock", "SBER", 300.0, start, 10)[1] is False          # запаса нет
    db.set_state("dividends:GAZP", {"fetched_at": (datetime.now(timezone.utc) - timedelta(days=9)).isoformat(),
                                     "items": []})
    assert wt._stop_info("stock", "GAZP", 300.0, start, 10)[1] is False          # запас старше недели


def test_stop_info_ok_when_dividends_loaded_or_fresh(monkeypatch):
    import weekly_thesis as wt
    start = date(2026, 11, 16)
    monkeypatch.setattr(mh, "_fetch_dividends", lambda secid: [])
    assert wt._stop_info("stock", "SBER", 300.0, start, 10)[1] is True           # удачная пустая загрузка
    monkeypatch.setattr(mh, "_fetch_dividends", lambda secid: None)
    assert wt._stop_info("stock", "SBER", 300.0, start, 10)[1] is True           # свежий запас, сеть не нужна
    assert mh.dividends_failed("SBER") is False


def test_stop_info_passed_dividends_fn_unchanged(monkeypatch):
    import weekly_thesis as wt
    mh._DIVIDENDS_FAILED.add("SBER")
    assert wt._stop_info("stock", "SBER", 300.0, date(2026, 11, 16), 10, dividends_fn=lambda s: [])[1] is True


# --- 6. vtb_parser ----------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("2,278.5", 2278.5), ("1.234,56", 1234.56), ("1 234,56", 1234.56), ("100,125", 100.125),
    ("1,234,567.89", 1234567.89), ("1.234.567,89", 1234567.89), (5, 5.0), (2.5, 2.5), (None, None),
])
def test_vtb_clean_float(raw, expected):
    from vtb_parser import _clean_float
    assert _clean_float(raw) == pytest.approx(expected) if expected is not None else _clean_float(raw) is None


# --- 7. agent_brain: выдуманный тикер ---------------------------------------

def test_invented_ticker_is_rejected_and_has_no_price(monkeypatch):
    import agent_brain
    import moex_client
    calls = []

    def fake_info(query, exact_only=False):
        calls.append(exact_only)
        return None if exact_only else {"secid": "RU000A0ZZZZ", "group": "stock_bonds", "primary_boardid": "TQCB"}

    monkeypatch.setattr(moex_client, "get_security_info", fake_info)
    monkeypatch.setattr(agent_brain, "get_security_info", fake_info)
    idea = {"ticker_or_isin": "SBER2", "name": "Выдуманная"}
    assert agent_brain._validate_ideas([idea], [], {}) == []
    assert "entry_price" not in idea
    assert calls and all(calls)


# --- 8. news_radar ----------------------------------------------------------

def test_parse_rss_date_gmt():
    import news_radar
    assert news_radar._parse_rss_date("Mon, 16 Nov 2026 10:00:00 GMT") == "2026-11-16T10:00:00+00:00"
    assert news_radar._parse_rss_date("Mon, 16 Nov 2026 10:00:00 +0300") == "2026-11-16T10:00:00+03:00"
    assert news_radar._parse_rss_date("не дата") is None
