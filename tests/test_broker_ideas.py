"""Тесты тихого сбора идей топ-инвестдомов (broker_ideas.py)."""
from datetime import date

import broker_ideas
import db
import learning


def test_run_saves_only_fresh_long_rub_from_top_brokers_as_shadow(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test_broker.db")
    db.init_db()
    monkeypatch.setattr(learning, "_REGIME_CACHE", {})
    monkeypatch.setattr(learning, "regime_snapshot", lambda *a, **k: {})
    today = date(2026, 12, 5)
    sample = [
        {
            "id": 101,
            "broker": {"name": "SberCIB"},
            "tickers": [{"ticker_ticker": "SBER", "type": "long"}],
            "currency_code": "RUB",
            "is_bonds": False,
            "type": "common",
            "date_start": "05.12.2026",
            "start_price": 260.0,
            "potential_yield": 18.5,
        },
        {
            "id": 102,
            "broker": {"name": "Финам - спекулятивный портфель"},
            "tickers": [{"ticker_ticker": "OZON", "type": "long"}],
            "currency_code": "RUB",
            "is_bonds": False,
            "type": "common",
            "date_start": "05.12.2026",
            "start_price": 3300.0,
        },
        {
            "id": 103,
            "broker": {"name": "БКС"},
            "tickers": [{"ticker_ticker": "GAZP", "type": "short"}],
            "currency_code": "RUB",
            "is_bonds": False,
            "type": "common",
            "date_start": "05.12.2026",
            "start_price": 130.0,
        },
        {
            "id": 104,
            "broker": {"name": "ВТБ (Моя Аналитика)"},
            "tickers": [{"ticker_ticker": "LKOH", "type": "long"}],
            "currency_code": "RUB",
            "is_bonds": False,
            "type": "common",
            "date_start": "01.11.2026",  # слишком старая (> 3 дн.)
            "start_price": 7000.0,
        },
    ]

    res1 = broker_ideas.run(today=today, items=sample)
    assert res1 == {"fetched": 4, "saved": 1, "skipped": 0}

    # Повторный запуск не дублирует
    res2 = broker_ideas.run(today=today, items=sample)
    assert res2 == {"fetched": 4, "saved": 0, "skipped": 1}

    with db.get_conn() as conn:
        rows = conn.execute("SELECT ticker_or_isin, source_type, signal_type, benchmark, COALESCE(is_hidden, 0) FROM sent_ideas").fetchall()
    assert len(rows) == 1
    assert tuple(rows[0]) == ("SBER", "shadow_hypothesis", "broker_idea", "MCFTR", 1)
    assert learning.should_show({"signal_type": "broker_idea"}) is False

    # Битые элементы не роняют прогон
    malformed = ["bad", {"id": "abc", "broker": "str"}, {"id": 999, "broker": {"name": "SberCIB"}, "tickers": [{"ticker_ticker": "VTBR", "type": "long"}], "currency_code": "RUB", "is_bonds": False, "date_start": "05.12.2026", "potential_yield": "н/д"}]
    res3 = broker_ideas.run(today=today, items=malformed)
    assert res3["saved"] == 1

    ctx = broker_ideas.weekly_context(today=today)
    assert ctx == ["[2026-12-05] SberCIB: VTBR", "[2026-12-05] SberCIB: SBER (цель +18.5%)"]
