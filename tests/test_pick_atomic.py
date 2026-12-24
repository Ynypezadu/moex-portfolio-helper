from concurrent.futures import ThreadPoolExecutor
from datetime import date
import json
from threading import Barrier, Event

from fastapi.testclient import TestClient
import pytest

import app
import assumed
import bond_picker
import db
import pit_store

_REAL_LOG_DECISION = pit_store.log_decision


REPORT_DAY = "2026-12-14"
STAMP = f"{REPORT_DAY}T09:00:00+00:00"
BS = "TEST_BS"
IIS = "TEST_IIS"
BOND = {"isin": "TESTBOND", "name": "Тест", "sec_type": "bond", "currency": "RUB"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "pick.db")
    monkeypatch.setattr(db, "_now", lambda: STAMP)
    monkeypatch.setattr(app, "auth_dependency", lambda request: None)
    monkeypatch.setattr(app.pit_store, "log_decision", lambda *args, **kwargs: None)
    return TestClient(app.app, raise_server_exceptions=False)


def position(quantity, account_id=BS, **fields):
    db.save_portfolio([{**BOND, "quantity": quantity, "value_rub": quantity * 1000, **fields}], account_id=account_id)


def pick(pick_kind="pick", **details):
    return db.save_bond_picks([{
        **BOND, "run_id": "test", "secid": BOND["isin"], "account_id": BS,
        "kind": pick_kind, "quantity": 3, "price_limit": 100.0, "details": details,
    }])[0]


def action(client, pick_id, name, **payload):
    return client.post(f"/api/bond-picks/{pick_id}/{name}", json=payload)


def holding():
    return db.get_portfolio(account_id=BS)[0]


def test_stale_cancel_and_cash_are_scoped_by_account_generation(client):
    position(10)
    first, second = pick(), pick()
    assert action(client, first, "bought", quantity=2).status_code == 200
    assert bond_picker.bought_since_report(REPORT_DAY, account_id=BS) == pytest.approx(2000 * (1 + bond_picker.COMMISSION))
    position(12)
    assert bond_picker.bought_since_report(REPORT_DAY, account_id=BS) == 0
    assert action(client, second, "bought").status_code == 409
    second = pick()
    assert action(client, second, "bought").status_code == 200
    position(1, account_id=IIS)
    assert bond_picker.bought_since_report(REPORT_DAY, account_id=BS) == pytest.approx(3000 * (1 + bond_picker.COMMISSION))
    cancelled = action(client, first, "cancel")
    assert cancelled.json() == {"ok": True, "portfolio_changed": False, "already_in_report": True}
    assert (holding()["quantity"], holding()["value_rub"]) == (15, 15000)


@pytest.mark.parametrize("reverse", [False, True])
def test_cancel_two_purchases_with_same_generation(client, reverse):
    position(4)
    first, second = pick(), pick()
    assert action(client, first, "bought", quantity=2).status_code == 200
    assert action(client, second, "bought").status_code == 200
    assert (holding()["quantity"], holding()["value_rub"]) == (9, 9000)
    for pick_id in ([second, first] if reverse else [first, second]):
        assert action(client, pick_id, "cancel").json()["portfolio_changed"]
    assert (holding()["quantity"], holding()["value_rub"]) == (4, 4000)


def test_failed_purchase_does_not_change_status_or_undo_another_purchase(client, monkeypatch):
    position(10)
    first, second = pick(), pick()
    assert action(client, first, "bought", quantity=2).status_code == 200
    original = db.add_bought_bond

    def fail_after_writing(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("test rollback")

    with monkeypatch.context() as patch:
        patch.setattr(db, "add_bought_bond", fail_after_writing)
        assert action(client, second, "bought").status_code == 500
    row = db.get_bond_pick(second)
    assert row["status"] == "shown" and json.loads(row["details"]) == {}
    assert action(client, second, "cancel").status_code == 409
    assert holding()["quantity"] == 12
    assert action(client, second, "bought").status_code == 200
    assert holding()["quantity"] == 15


def test_concurrent_quick_manual_and_failing_pit(client, monkeypatch):
    position(10)
    pick_id = pick()
    barrier = Barrier(2)

    def fail_pit(*args, **kwargs):
        assert db.get_bond_pick(pick_id)["status"] == "bought"
        raise RuntimeError("PIT unavailable")

    monkeypatch.setattr(app.pit_store, "log_decision", fail_pit)

    def confirm(payload):
        barrier.wait(timeout=5)
        return action(client, pick_id, "bought", **payload).status_code

    with ThreadPoolExecutor(2) as workers:
        assert sorted(workers.map(confirm, ({}, {"quantity": 5}))) == [200, 409]
    saved = db.get_bond_pick(pick_id)
    assert holding()["quantity"] == 10 + saved["bought_qty"]
    assert json.loads(saved["details"])["basis"] == ("manual" if saved["bought_qty"] == 5 else "assumed")


def test_report_and_purchase_serialize_and_later_click_is_not_reconciled(client):
    position(10)
    db.set_state("account", {"report_date": REPORT_DAY})
    pick_id = pick()
    started = Event()
    before = assumed.snapshot(BS)

    def confirm():
        started.set()
        return action(client, pick_id, "bought").status_code

    with ThreadPoolExecutor(1) as workers:
        with bond_picker.REPORT_SNAPSHOT_LOCK, db.atomic():
            result = workers.submit(confirm)
            assert started.wait(timeout=5)
            position(12)
        assert result.result(timeout=5) == 409

    pick_id = pick()
    assert action(client, pick_id, "bought").status_code == 200
    report = {"report_date": REPORT_DAY, "items": [{**BOND, "quantity": 12}], "trades": []}
    assumed.reconcile(before, report, today=date.fromisoformat(REPORT_DAY), resolve=lambda secid: None, account_id=BS)
    assert holding()["quantity"] == 15
    assert json.loads(db.get_bond_pick(pick_id)["details"])["checked_report"] is None
    assert bond_picker.bought_since_report(REPORT_DAY, account_id=BS) > 0


@pytest.mark.parametrize("available", [0, 3])
def test_cannot_sell_more_than_available(client, available):
    if available:
        position(available)
    pick_id = pick("swap")
    assert action(client, pick_id, "sold", quantity=4).status_code == 409
    row = db.get_bond_pick(pick_id)
    assert row["status"] == "shown" and json.loads(row["details"]) == {}
    assert sum(row["quantity"] for row in db.get_portfolio(account_id=BS)) == available


def test_currency_position_without_rate_keeps_unknown_fallback(client):
    pick_id = pick(kind="fx", fx_unit="USD", facevalue=100)
    assert action(client, pick_id, "bought").status_code == 200
    assert holding()["faceunit"] == "USD"
    assert holding()["nominal"] == 100
    assert holding()["value_rub"] is None


def test_unavailable_quantity_keeps_purchase_on_cancel(client):
    position(10)
    key = pick()
    assert action(client, key, "bought").is_success
    with db.get_conn() as conn:
        conn.execute("UPDATE portfolio SET quantity=1 WHERE account_id=?", (BS,))
    assert action(client, key, "cancel").status_code == 409
    assert db.get_bond_pick(key)["status"] == "bought"
    assert holding()["quantity"] == 1


def test_bought_keeps_ok_and_replays_pit_after_lock(client, monkeypatch):
    import sqlite3
    position(10)
    pick_id = pick()
    calls = {"n": 0}

    def fail_once(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            assert db.get_bond_pick(pick_id)["status"] == "bought"
            raise sqlite3.OperationalError("database is locked")
        return _REAL_LOG_DECISION(*args, **kwargs)

    monkeypatch.setattr(app.pit_store, "log_decision", fail_once)
    response = action(client, pick_id, "bought")
    assert response.status_code == 200 and response.json() == {"ok": True}
    assert db.get_state(f"pit_outbox:bond_pick_bought:{pick_id}")
    pit_store.replay_decision_outbox("bond_pick_bought", pick_id)
    assert db.get_state(f"pit_outbox:bond_pick_bought:{pick_id}") is None
    rows = pit_store.decisions_for_security(isin="TESTBOND")
    assert [row["kind"] for row in rows] == ["bond_pick_bought"]
    pit_store.replay_decision_outbox("bond_pick_bought", pick_id)
    assert [row["kind"] for row in pit_store.decisions_for_security(isin="TESTBOND")] == ["bond_pick_bought"]
