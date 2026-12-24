"""Тесты append-only PIT-архива (pit_store.py), сохранения метаданных и карточки /api/dossier."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

import db
import pit_store


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    db_file = tmp_path / "pit_test.db"
    monkeypatch.setattr(db, "DB_PATH", db_file)
    monkeypatch.setattr(db, "raw_news_path", lambda: tmp_path / "pit_test_news_raw.db")
    db.init_db()
    pit_store.init_pit_db(db_file)
    yield db_file


def test_append_only_triggers_block_update_and_delete(tmp_path):
    db_file = tmp_path / "pit_test.db"
    pit_store.snapshot_universe([
        {"secid": "RU000A10TEST1", "isin": "RU000A10TEST1", "kind": "corp", "rating": "AA"}
    ], as_of="2026-12-05", db_path=db_file)
    pit_store.snapshot_ratings_weekly({"RU000A10TEST1": {"rating": "AA", "details": "АКРА AA"}},
                                      today=date(2026, 12, 5), db_path=db_file)
    pit_store.snapshot_fns([{"inn": "7700000001", "debt_rub": 1_500_000.0, "as_of": "2026-11-01"}],
                           db_path=db_file)
    pit_store.snapshot_card_version("RU000A10TEST1", "RU000A10TEST1", {"MATDATE": "2028-01-01"},
                                    db_path=db_file)
    pit_store.snapshot_quotes([{"SECID": "RU000A10TEST1", "BID": 99.0, "OFFER": 99.5}],
                              as_of="2026-12-05", db_path=db_file)
    did = pit_store.log_decision("bond_pick_shown", subject_isin="RU000A10TEST1",
                                 subject_secid="RU000A10TEST1", ref_price=99.5, db_path=db_file)
    assert did > 0

    with closing(pit_store._conn(db_file)) as conn:
        for sql in (
            "UPDATE snap_universe SET rating = 'C'",
            "DELETE FROM snap_universe",
            "UPDATE snap_ratings SET rating = 'C'",
            "DELETE FROM snap_ratings",
            "UPDATE snap_fns SET debt_rub = 0",
            "DELETE FROM snap_fns",
            "UPDATE snap_card_versions SET offer_date = '2029-01-01'",
            "DELETE FROM snap_card_versions",
            "UPDATE snap_quotes SET bid = 50.0",
            "DELETE FROM snap_quotes",
            "UPDATE decision_log SET ref_price = 10.0",
            "DELETE FROM decision_log",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                conn.execute(sql)


def test_replace_bond_universe_preserves_prior_days_in_pit(tmp_path):
    db_file = tmp_path / "pit_test.db"
    row_d1 = {"secid": "B1", "isin": "RU000A100001", "board": "TQCB", "name": "Тест 1",
              "kind": "corp", "emitter_id": "10", "horizon_date": "2027-06-01",
              "rating": "AA", "rating_details": "АКРА AA", "avg_value_rub": 5e6,
              "days_with_trades": 20, "tr30_pct": 1.2, "bench_tr30_pct": 1.0,
              "reject_rule": None, "reject_note": None}
    pit_store.snapshot_universe([row_d1], as_of="2026-12-04", db_path=db_file)

    row_d2 = {**row_d1, "rating": "A+", "reject_rule": "13", "reject_note": "дорого"}
    db.replace_bond_universe([row_d2], db_path=db_file)

    with closing(pit_store._conn(db_file)) as conn:
        days = {r["as_of"]: r["rating"] for r in conn.execute("SELECT as_of, rating FROM snap_universe")}
    assert len(days) == 2
    assert days["2026-12-04"] == "AA"


def test_fns_and_card_versions_do_not_overwrite_history(tmp_path):
    db_file = tmp_path / "pit_test.db"
    db.replace_fns_debts([{"inn": "7701234567", "debt_rub": 1_200_000.0, "as_of": "2026-10-01"}], db_path=db_file)
    db.replace_fns_debts([{"inn": "7701234567", "debt_rub": 2_500_000.0, "as_of": "2026-11-01"}], db_path=db_file)

    db.save_bond_card("B2", "RU000A100002", {"OFFERDATE": "2027-03-01", "COUPONVALUE": 45.0, "EMITTER_ID": "99"},
                      db_path=db_file)
    # Повтор той же карточки не создаёт дубль версии
    db.save_bond_card("B2", "RU000A100002", {"OFFERDATE": "2027-03-01", "COUPONVALUE": 45.0, "EMITTER_ID": "99"},
                      db_path=db_file)
    # Изменение оферты создаёт новую версию
    db.save_bond_card("B2", "RU000A100002", {"OFFERDATE": "2027-06-01", "COUPONVALUE": 45.0, "EMITTER_ID": "99"},
                      db_path=db_file)
    # Изменение HASDEFAULT/HASTECHNICALDEFAULT (поля MOEX ISS) тоже создаёт новую версию
    db.save_bond_card("B2", "RU000A100002", {
        "OFFERDATE": "2027-06-01", "COUPONVALUE": 45.0, "EMITTER_ID": "99",
        "HASDEFAULT": 1, "HASTECHNICALDEFAULT": 0,
    }, db_path=db_file)

    with closing(pit_store._conn(db_file)) as conn:
        fns_hist = [(r["as_of"], r["debt_rub"]) for r in conn.execute("SELECT as_of, debt_rub FROM snap_fns ORDER BY as_of")]
        card_vers = conn.execute(
            "SELECT offer_date, default_flag, tech_default_flag FROM snap_card_versions WHERE secid = 'B2' ORDER BY rowid"
        ).fetchall()
    assert fns_hist == [("2026-10-01", 1_200_000.0), ("2026-11-01", 2_500_000.0)]
    assert {r["offer_date"] for r in card_vers} == {"2027-03-01", "2027-06-01"}
    assert len(card_vers) == 3
    assert card_vers[-1]["default_flag"] == 1 and card_vers[-1]["tech_default_flag"] == 0


def test_ratings_weekly_and_bootstrap_are_idempotent(tmp_path):
    db_file = tmp_path / "pit_test.db"
    db.save_rating("RU000A100003", "AA-", "АКРА AA-", 1_000_000.0, db_path=db_file)
    db.upsert_fns_debts([{"inn": "7709999999", "debt_rub": 500_000.0, "as_of": "2026-11-01"}], db_path=db_file)
    # Сбросим PIT, чтобы проверить чистый bootstrap_from_live
    pit_store.pit_path(db_file).unlink(missing_ok=True)
    res1 = pit_store.bootstrap_from_live(db_file)
    res2 = pit_store.bootstrap_from_live(db_file)
    assert res1["ratings"] == 1 and res1["fns"] == 1
    assert res2 == {"universe": 0, "ratings": 0, "fns": 0, "cards": 0}


def test_outcome_sweep_computes_slippage_and_30d_outcomes(tmp_path):
    db_file = tmp_path / "pit_test.db"
    d0 = date(2026, 10, 1)
    d30 = d0 + timedelta(days=30)
    with db.get_conn(db_file) as conn:
        conn.execute(
            "INSERT INTO daily_bars (secid, trade_date, close) VALUES ('BOND1', ?, 100.0)",
            ((d0 + timedelta(days=1)).isoformat(),),
        )
        conn.execute(
            "INSERT INTO daily_bars (secid, trade_date, close) VALUES ('BOND1', ?, 92.0)",
            (d30.isoformat(),),
        )
        conn.execute(
            "INSERT INTO bond_rating_changes (isin, old_rating, new_rating, changed_at) "
            "VALUES ('RU000A10BOND', 'A', 'BBB', ?)",
            ((d0 + timedelta(days=10)).isoformat(),),
        )

    pit_store.log_decision(
        "bond_pick_bought",
        subject_isin="RU000A10BOND",
        subject_secid="BOND1",
        ref_price=100.0,
        exec_price=100.5,
        ts=d0.isoformat() + "T12:00:00+00:00",
        db_path=db_file,
    )
    pit_store.log_decision(
        "bond_swap_kept",
        subject_isin="RU000A10BOND",
        subject_secid="BOND1",
        ref_price=100.0,
        ts=d0.isoformat() + "T12:00:00+00:00",
        db_path=db_file,
    )

    res = pit_store.outcome_sweep(today=d30 + timedelta(days=1), db_path=db_file)
    assert res["measured"] == 3  # slippage_bps + 30d price_change_pct + 30d rating_downgrade

    sv = pit_store.site_view(today=d30 + timedelta(days=1), db_path=db_file)
    assert sv["counts"]["decisions"] == 2
    assert sv["counts"]["outcomes_measured"] == 3
    summary = {(o["kind"], o["horizon_days"], o["metric"]): o for o in sv["outcomes_summary"]}
    assert summary[("bond_pick_bought", 0, "slippage_bps")]["avg_val"] == pytest.approx(50.0)
    assert summary[("bond_swap_kept", 30, "price_change_pct")]["avg_val"] == pytest.approx(-8.0)
    assert summary[("bond_swap_kept", 30, "rating_downgrade")]["avg_val"] == pytest.approx(1.0)


def test_api_dossier_returns_local_structured_view_without_network(tmp_path, monkeypatch):
    import json
    import sqlite3
    import httpx
    import app as app_module
    import disclosure_feed as df
    import dossier
    import moex_client

    monkeypatch.setattr(app_module, "auth_dependency", lambda request: None)

    def forbid(*a, **k):
        raise AssertionError("network forbidden in /api/dossier")

    monkeypatch.setattr(httpx, "get", forbid)
    monkeypatch.setattr(httpx.Client, "get", forbid)
    monkeypatch.setattr(httpx.Client, "send", forbid)
    monkeypatch.setattr(moex_client, "_get_json", forbid)

    raw_path = tmp_path / "raw_dossier.db"
    monkeypatch.setattr(db, "raw_news_path", lambda: raw_path)
    with closing(df._conn(raw_path)) as rconn, rconn:
        rconn.execute(
            "INSERT OR REPLACE INTO issuer_inn (code, inn, checked_at) VALUES (?, ?, ?)",
            ("RU000A10DOSS", "7707083893", "2026-12-05T00:00:00+00:00"),
        )
    girbo_dir = tmp_path / "girbo"
    girbo_dir.mkdir()
    prev_y = date.today().year - 1
    (girbo_dir / "7707083893.json").write_text(json.dumps({
        "status": "ok",
        "reports": [{
            "period": prev_y,
            "actualBfoDate": f"{prev_y}-12-31",
            "published": True,
            "typeCorrections": [{"correction": {
                "balance": {"current1210": 150, "previous1210": 100, "current1230": 150, "previous1230": 100},
                "financialResult": {"current2110": 105, "previous2110": 100},
            }}],
        }],
    }), encoding="utf-8")
    monkeypatch.setattr(dossier, "_girbo_dir", lambda: girbo_dir)

    db.save_portfolio([{
        "isin": "RU000A10DOSS",
        "secid": "RU000A10DOSS",
        "name": "ТестОблигация 1Р1",
        "sec_type": "bond",
        "quantity": 10,
        "currency": "RUB",
        "report_price": 98.0,
        "live_price": 97.5,
        "value_rub": 9750.0,
    }])
    db.save_rating("RU000A10DOSS", "A+", "АКРА A+", 5_000_000.0)
    pit_store.log_decision(
        "bond_pick_bought",
        subject_isin="RU000A10DOSS",
        subject_secid="RU000A10DOSS",
        subject_name="ТестОблигация 1Р1",
        ref_price=97.5,
        exec_price=97.6,
        quantity=10,
    )

    client = TestClient(app_module.app, raise_server_exceptions=True)
    resp = client.get("/api/dossier?isin=RU000A10DOSS")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["ok"] is True
    assert payload["name"] == "ТестОблигация 1Р1"
    assert payload["rating"] == "A+"
    assert any("ГИРБО" in line for line in payload["lines"])
    assert len(payload["decisions"]) == 1
    assert client.get("/api/dossier").status_code == 400


def test_bond_pick_cancel_excludes_prior_decision_and_backup_pit(tmp_path):
    import sqlite3

    db_file = tmp_path / "pit_cancel.db"
    d0 = date(2026, 10, 1)
    pit_store.log_decision(
        "bond_pick_bought",
        subject_isin="RU000A10CAN1",
        subject_secid="CAN1",
        ref_price=100.0,
        exec_price=101.0,
        ts=d0.isoformat() + "T10:00:00+00:00",
        details={"pick_id": 42},
        db_path=db_file,
    )
    pit_store.outcome_sweep(today=d0 + timedelta(days=1), db_path=db_file)
    assert pit_store.site_view(db_path=db_file)["counts"]["outcomes_measured"] == 1

    # Отмена решения по pick_id=42 исключает предыдущую покупку из метрик и outcomes_summary
    pit_store.log_decision(
        "bond_pick_cancelled",
        subject_isin="RU000A10CAN1",
        subject_secid="CAN1",
        human_action="cancelled",
        ts=d0.isoformat() + "T11:00:00+00:00",
        details={"pick_id": 42, "prev_status": "bought"},
        db_path=db_file,
    )
    sv_after_cancel = pit_store.site_view(db_path=db_file)
    assert sv_after_cancel["counts"]["outcomes_measured"] == 0
    assert sv_after_cancel["outcomes_summary"] == []

    # Повторная покупка того же pick_id после отмены снова учитывается
    pit_store.log_decision(
        "bond_pick_bought",
        subject_isin="RU000A10CAN1",
        subject_secid="CAN1",
        ref_price=100.0,
        exec_price=100.2,
        ts=d0.isoformat() + "T12:00:00+00:00",
        details={"pick_id": 42},
        db_path=db_file,
    )
    pit_store.outcome_sweep(today=d0 + timedelta(days=1), db_path=db_file)
    sv_rebought = pit_store.site_view(db_path=db_file)
    assert sv_rebought["counts"]["outcomes_measured"] == 1
    assert sv_rebought["outcomes_summary"][0]["avg_val"] == pytest.approx(20.0)

    copy_path = tmp_path / "agent_pit_copy.db"
    assert pit_store.backup_pit_to(copy_path, db_path=db_file) is True
    with closing(sqlite3.connect(copy_path)) as c:
        assert c.execute("PRAGMA integrity_check").fetchall() == [("ok",)]


def test_outcome_sweep_fetches_bars_without_pit_write_lock(tmp_path, monkeypatch):
    import sqlite3
    from datetime import date, timedelta

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "agent.db")
    db.init_db()
    day = date(2026, 10, 1)
    stamp = day.isoformat() + "T12:00:00+00:00"
    pit_store.log_decision(
        "bond_pick_bought", subject_secid="BOND1", subject_isin="RU000A10BOND",
        ref_price=100.0, exec_price=101.0, ts=stamp,
    )
    pit_store.log_decision(
        "bond_swap_kept", subject_secid="BOND1", subject_isin="RU000A10BOND", ts=stamp,
    )
    blocked = []

    def spy(secid, kind, start="2014-01-01"):
        conn = sqlite3.connect(pit_store.pit_path(), timeout=0.2)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.rollback()
        except sqlite3.OperationalError as exc:
            blocked.append(str(exc))
        finally:
            conn.close()

    monkeypatch.setattr("market_history.ensure_bars", spy)
    pit_store.outcome_sweep(today=day + timedelta(days=40), fetch_missing=True)
    assert blocked == []


def test_replay_keeps_outbox_row_replaced_during_log_decision(monkeypatch, _isolated_db):
    """Пока replay пишет первое решение, тот же ключ может получить новый outbox_id.

    Новая строка остаётся до следующего прохода и только тогда попадает в decision_log.
    """
    import json
    import threading

    db_file = _isolated_db
    key = pit_store.enqueue_decision_outbox(
        "bond_pick_bought", 42,
        {"subject_isin": "RU000A10TEST1", "ref_price": 100.0, "quantity": 1.0},
    )
    assert key == "pit_outbox:bond_pick_bought:42"
    first = db.get_state(key, db_path=db_file)
    first_id = first["outbox_id"]
    second_id = "b" * 32
    entered = threading.Event()
    release = threading.Event()
    real_log = pit_store.log_decision

    def blocking_log(*args, **kwargs):
        entered.set()
        if not release.wait(5):
            raise TimeoutError("второй поток не перезаписал очередь")
        return real_log(*args, **kwargs)

    monkeypatch.setattr(pit_store, "log_decision", blocking_log)
    errors: list[BaseException] = []

    def run_replay():
        try:
            pit_store.replay_decision_outbox("bond_pick_bought", 42, db_path=db_file)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=run_replay, daemon=True)
    thread.start()
    try:
        assert entered.wait(5), "replay не дошёл до log_decision"
        db.set_state(key, {
            "kind": "bond_pick_bought",
            "pick_id": 42,
            "outbox_id": second_id,
            "kwargs": {
                "subject_isin": "RU000A10TEST1",
                "ref_price": 77.5,
                "quantity": 9.0,
                "details": {"outbox_id": second_id},
            },
        }, db_path=db_file)
    finally:
        release.set()
    thread.join(5)
    assert not thread.is_alive()
    assert errors == []

    kept = db.get_state(key, db_path=db_file)
    assert kept["outbox_id"] == second_id
    assert kept["kwargs"]["ref_price"] == 77.5
    assert kept["kwargs"]["quantity"] == 9.0

    with closing(pit_store._conn(db_file)) as conn:
        first_rows = conn.execute(
            "SELECT ref_price, quantity, details_json FROM decision_log WHERE kind = ? ORDER BY id",
            ("bond_pick_bought",),
        ).fetchall()
    assert len(first_rows) == 1
    assert first_rows[0]["ref_price"] == 100.0
    assert json.loads(first_rows[0]["details_json"])["outbox_id"] == first_id

    monkeypatch.setattr(pit_store, "log_decision", real_log)
    assert pit_store.replay_decision_outbox(db_path=db_file) == 1
    assert db.get_state(key, db_path=db_file) is None
    with closing(pit_store._conn(db_file)) as conn:
        rows = conn.execute(
            "SELECT ref_price, quantity, details_json FROM decision_log WHERE kind = ? ORDER BY id",
            ("bond_pick_bought",),
        ).fetchall()
    assert [(row["ref_price"], row["quantity"]) for row in rows] == [(100.0, 1.0), (77.5, 9.0)]
    assert json.loads(rows[1]["details_json"])["outbox_id"] == second_id
    assert pit_store.replay_decision_outbox(db_path=db_file) == 0
