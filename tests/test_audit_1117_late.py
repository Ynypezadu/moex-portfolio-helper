"""Просроченные срочные карточки: одно сообщение «не дошло вовремя». Без сети."""
from __future__ import annotations

import pytest

import db
import tg_notifier


@pytest.fixture(autouse=True)
def _tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "x.db")
    monkeypatch.setattr(tg_notifier, "TG_BOT_TOKEN", "")
    yield


@pytest.fixture
def appmod(monkeypatch):
    import app
    monkeypatch.setattr(app.learning, "quiet_visible_cards", lambda *a, **k: None)
    return app


def _card(signal, action, name, created="2026-01-05 10:00:00"):
    db.init_db()
    with db.get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO sent_ideas (source_type, signal_type, action, name, ticker_or_isin, created_at, tg_sent) "
            "VALUES ('market_idea', ?, ?, ?, 'TST', ?, 0)", (signal, action, name, created))
        conn.commit()
        return cur.lastrowid


def _state(i):
    with db.get_conn() as conn:
        return conn.execute("SELECT tg_sent FROM sent_ideas WHERE id=?", (i,)).fetchone()[0]


def test_urgent_stale_sends_one_message_and_expires(appmod, monkeypatch):
    sent = []
    monkeypatch.setattr(appmod, "send_telegram_text", lambda t, **kw: sent.append(t) or True)
    i = _card("div_rally", "Купить", "Лукойл")
    assert appmod._send_unsent_to_telegram_locked(False)
    assert len(sent) == 1 and "Лукойл" in sent[0] and "05.01" in sent[0] and "Подробности на сайте" in sent[0]
    assert _state(i) == 2


def test_urgent_stale_send_failed_not_marked(appmod, monkeypatch):
    monkeypatch.setattr(appmod, "send_telegram_text", lambda t, **kw: False)
    i = _card("div_rally", "Купить", "Лукойл")
    assert appmod._send_unsent_to_telegram_locked(False) is False
    assert _state(i) == 0


def test_nonurgent_stale_silent(appmod, monkeypatch):
    sent = []
    monkeypatch.setattr(appmod, "send_telegram_text", lambda t, **kw: sent.append(t) or True)
    i = _card("some_idea", "Присмотреться", "Сбер")
    appmod._send_unsent_to_telegram_locked(False)
    assert sent == [] and _state(i) == 2


def test_chain_with_problems_logs_partial_not_success(tmp_path, monkeypatch):
    import app as app_mod
    import db
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "x.db")
    db.init_db()
    monkeypatch.setattr(app_mod, "_run_full_chain", lambda *a, **k: {"problems": ["оферты", "шорты"], "updated_prices": 0,
                                                                     "saved_cashflows": 0, "health_alerts": 0, "market_ideas": 0})
    app_mod._scheduled_job()
    assert not db.get_state("task_ok:daily_agent_run")
