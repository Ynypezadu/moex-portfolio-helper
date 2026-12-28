"""Два настоящих XLSX из публичного примера проходят импорт и фоновый пересчёт."""
from __future__ import annotations

import time
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app
import bond_picker as bp
import db
import moex_client as moex


def test_demo_import_and_market_recovery(monkeypatch, tmp_path):
    examples = Path(__file__).resolve().parents[1] / "examples"
    if not (examples / "demo_vtb_bs.xlsx").is_file() and Path(__file__).parent.name != "tests":
        pytest.skip("Демонстрационные книги поставляются с публичной сборкой")
    files = [("files", (name, (examples / name).read_bytes(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"))
             for name in ("demo_vtb_bs.xlsx", "demo_vtb_iis.xlsx")]
    monkeypatch.setattr(app, "BASE_DIR", tmp_path)
    monkeypatch.setattr(app, "DASHBOARD_PASSWORD", "")
    monkeypatch.setattr(bp, "today_msk", lambda now=None: date(2026, 12, 28))
    monkeypatch.setenv("BOND_PICKER_ENABLED", "1")
    monkeypatch.setenv("BOND_SWAP_ENABLED", "1")
    monkeypatch.setattr(app, "analyze_portfolio_health", lambda: {})
    monkeypatch.setattr(app, "generate_market_ideas", lambda: [])
    monkeypatch.setattr(app, "_send_unsent_to_telegram", lambda: True)
    monkeypatch.setattr(app.scout, "run_scout", lambda: None)
    monkeypatch.setattr(app.offers, "run_offer_advisor", lambda: 0)
    monkeypatch.setattr(app, "_refresh_dashboard_market", lambda: None)
    monkeypatch.setattr(app.market_regime, "refresh", lambda: None)
    monkeypatch.setattr(app.learning, "run_learning_cycle", lambda: None)
    monkeypatch.setattr(app.outlook, "evaluate_forecasts", lambda: None)
    online = True

    def prices(items):
        return [dict(row, live_price=100.0 if online else None, exchange_ok=online) for row in items]

    def flows(items, *args, **kwargs):
        return {"flows": [], "failed_isins": [] if online else [p["isin"] for p in items]}

    monkeypatch.setattr(app, "enrich_portfolio", prices)
    monkeypatch.setattr(app, "calculate_current_month_cashflows", flows)
    monkeypatch.setattr(moex, "calculate_cashflows", flows)
    monkeypatch.setattr(app, "calculate_cashflows", flows)
    monkeypatch.setattr(moex, "get_index_change", lambda *a, **k: 0.0)
    monkeypatch.setattr(bp, "portfolio_emitters_unknown", lambda *a, **k: [])
    monkeypatch.setattr(bp, "MIN_BOARD_ROWS", {"TQCB": 1, "TQOB": 1})
    monkeypatch.setattr(moex, "fetch_board", lambda board: [{"BOARDID": board, "SECID": "DUMMY", "TRADINGSTATUS": "T", "BID": 99, "OFFER": 100}])
    client = TestClient(app.app, headers={"X-Requested-With": "XMLHttpRequest"})

    def upload():
        response = client.post("/api/upload-report", files=files)
        assert response.status_code == 200 and response.json()["ok"]
        recalc = response.json()["recalc_id"]
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            status = client.get("/api/upload-status", params={"recalc_id": recalc}).json()
            if not status["recalculating"]:
                assert len(db.get_portfolio()) == 9
                assert {a["account_type"] for a in db.get_accounts()} == {"broker", "iis3"}
                return status["recalc_status"]
            time.sleep(0.05)
        pytest.fail("Пересчёт не завершился")

    assert not db.get_portfolio()
    assert upload() == "succeeded"
    assert 'id="first-universe"' in client.get("/").text
    positions = {(p["account_id"], p["isin"]): p["quantity"] for p in db.get_portfolio()}
    assert len(positions) == 9
    assert upload() == "succeeded"
    assert client.get("/api/calendar").json()["complete"]
    assert client.get("/internal/health").json()["ok"]
    online = False
    assert upload() == "failed"
    assert db.get_state("price_sync")["coverage"]["exchange_failed"] > 0
    online = True
    today = bp.today_msk()
    db.set_state(bp.STATE_UNIVERSE, {"date": (today - timedelta(days=10)).isoformat()})
    assert upload() == "failed"
    assert not db.get_bond_picks(statuses=("shown",))
    db.set_state(bp.STATE_UNIVERSE, {"date": today.isoformat(), "ratings_coverage": 1.0})
    assert upload() == "succeeded"
    assert 'id="first-universe"' not in client.get("/").text
    result = db.get_bond_picks(statuses=("shown",))
    assert result and all(row["kind"] == "none" for row in result)
    assert positions == {(p["account_id"], p["isin"]): p["quantity"] for p in db.get_portfolio()}
