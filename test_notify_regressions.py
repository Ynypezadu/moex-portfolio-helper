from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

import app
import db
import iis_signals
import tg_notifier
import weekly_review


@pytest.fixture(autouse=True)
def isolated_db(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "notify.db")
    db.init_db()


def test_iis_partial_and_empty_runs(monkeypatch):
    today = date(2026, 12, 14)
    monkeypatch.setattr(db, "has_iis3", lambda *args: True)
    monkeypatch.setattr(iis_signals, "build_signals", lambda **kwargs: [
        {"key": "ok", "text": "ok"}, {"key": "retry", "text": "retry"},
    ])
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda text: text == "ok")
    result = app._logged("iis_signals", lambda: iis_signals.run(today))()
    assert result["status"] == "partial"
    assert result["sent"] == ["ok"] and result["pending"] == ["retry"]
    assert db.get_state("task_ok:iis_signals") is None
    assert db.get_task_failures()[0]["task"] == "iis_signals"

    monkeypatch.setattr(iis_signals, "build_signals", lambda **kwargs: [])
    assert app._logged("iis_signals", lambda: iis_signals.run(today))()["task_status"] == "skip"
    assert db.get_state("task_ok:iis_signals") is None
    assert len(db.get_task_failures()) == 1


def test_weekly_stale_alert_leaves_delivery_record(monkeypatch):
    monkeypatch.setattr(weekly_review, "_send_critical_alert", lambda *args: pytest.fail("stale send"))
    db.set_state(weekly_review.TG_PENDING_KEY, {"week": "2026-12-07", "risks": [{"issuer": "Тест"}]})
    current = date(2026, 12, 16)
    assert weekly_review.run(current)["task_status"] == "skip"
    assert db.get_state(weekly_review.TG_PENDING_KEY) is None
    assert db.get_state(weekly_review.TG_EXPIRED_KEY) == {
        "week": "2026-12-07", "status": "expired_undelivered", "risk_count": 1,
    }
    weekly_review.run(current)
    assert len(db.get_task_failures()) == 1


def test_weekly_returned_error_is_logged(monkeypatch):
    def fail():
        raise RuntimeError("сбор новостей недоступен")

    monkeypatch.setattr(weekly_review.llm_usage, "budget_exceeded", lambda: False)
    monkeypatch.setattr(weekly_review, "_load_news", lambda *_: fail())
    result = app._logged("weekly_review", lambda: weekly_review.run(date(2026, 12, 14)))()
    assert result["status"] == "error"
    assert db.get_task_failures()[0]["text"].endswith("сбор новостей недоступен")
    assert db.get_state("task_ok:weekly_review") is None


@pytest.mark.parametrize(("portfolio_ok", "market_ok", "tg_ok", "status"), [
    (True, True, True, "ok"),
    (True, False, True, "partial"),
    (True, True, False, "partial"),
    (False, False, False, "error"),
])
def test_manual_agent_step_status(monkeypatch, portfolio_ok, market_ok, tg_ok, status):
    def step(ok, value):
        if not ok:
            raise RuntimeError("недоступно")
        return value

    monkeypatch.setattr(app, "auth_dependency", lambda _: None)
    monkeypatch.setattr(app, "analyze_portfolio_health", lambda: step(portfolio_ok, {"advice": []}))
    monkeypatch.setattr(app, "generate_market_ideas", lambda: step(market_ok, []))
    monkeypatch.setattr(app, "_send_unsent_to_telegram", lambda: tg_ok)
    response = TestClient(app.app).post("/api/run-agent")
    assert response.status_code == 200
    assert response.json() == {
        "ok": status == "ok",
        "status": status,
        "steps": {
            "portfolio": {"status": "ok" if portfolio_ok else "error", "count": 0 if portfolio_ok else None},
            "market": {"status": "ok" if market_ok else "error", "count": 0 if market_ok else None},
            "telegram": {"status": "ok" if tg_ok else "error"},
        },
        "alerts_count": 0 if portfolio_ok else None,
        "ideas_count": 0 if market_ok else None,
    }
