from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, date, timedelta, timezone
import json

import db
import learning
import pit_store


def _outcomes(path):
    with closing(pit_store._conn(path)) as conn:
        return {
            (row["decision_id"], row["horizon_days"], row["metric"]): dict(row)
            for row in conn.execute("SELECT * FROM decision_outcomes")
        }


def test_close_uses_moscow_day_and_separate_return_series(tmp_path, monkeypatch):
    path = tmp_path / "main.db"
    did = pit_store.log_decision(
        "bond_pick_shown", subject_isin="RU000A10TEST", subject_secid="BOND",
        ts="2026-01-01T22:30:00+00:00", db_path=path,
    )
    db.upsert_bars("BOND", [
        {"trade_date": "2026-01-01", "close": 60},
        {"trade_date": "2026-01-02", "close": 70},
        {"trade_date": "2026-01-05", "close": 100, "tr": 125},
        {"trade_date": "2026-02-02", "close": 100},
    ], path)
    pit_store.outcome_sweep(today=date(2026, 2, 10), db_path=path)
    rows = _outcomes(path)
    price = rows[did, 30, "price_change_pct"]
    returns = rows[did, 30, "total_return_pct"]
    assert price["value"] == 0
    assert returns["status"] == "no_data"
    note = json.loads(price["note"])
    assert note["decision_at"] == "2026-01-02T01:30:00+03:00"
    assert note["timezone"] == "Europe/Moscow"
    assert (note["entry_date"], note["exit_date"]) == ("2026-01-05", "2026-02-02")
    assert note["horizon_unit"] == "calendar_days"
    late = "2026-02-11T00:00:00+00:00"
    monkeypatch.setattr(pit_store, "_now", lambda: late)
    db.upsert_bars("BOND", [{"trade_date": "2026-02-02", "close": 120, "tr": 137.5}], path)
    pit_store.outcome_sweep(today=date(2026, 2, 11), db_path=path)
    rows = _outcomes(path)
    assert rows[did, 30, "price_change_pct"] == price
    returns = rows[did, 30, "total_return_pct"]
    assert returns["value"] == 10
    assert returns["measured_at"] == late


def test_late_price_and_share_with_isin(tmp_path):
    path = tmp_path / "main.db"
    did = pit_store.log_decision(
        "imoex_inclusion", subject_isin="RU000A10TEST", subject_secid="STOCK",
        ts="2026-01-02T10:00:00+00:00", db_path=path,
    )
    today = date(2026, 2, 10)
    pit_store.outcome_sweep(today=today, db_path=path)
    rows = _outcomes(path)
    assert list(rows) == [(did, 30, "price_change_pct")]
    assert rows[did, 30, "price_change_pct"]["status"] == "no_data"
    db.upsert_bars("STOCK", [
        {"trade_date": "2026-01-05", "close": 100},
        {"trade_date": "2026-02-02", "close": 99},
    ], path)
    pit_store.outcome_sweep(today=today, db_path=path)
    assert _outcomes(path)[did, 30, "price_change_pct"]["value"] == -1


def test_rating_presence_gap_revocation_and_same_day_downgrade(tmp_path, monkeypatch):
    path = tmp_path / "main.db"
    decision = datetime(2026, 1, 2, 9, tzinfo=timezone.utc)
    isins = ("NONE", "COMPLETE", "GAP", "REVOKED", "DOWNGRADED")
    ids = {
        isin: pit_store.log_decision(
            "bond_pick_shown", subject_isin=isin, ts=decision.isoformat(), db_path=path,
        )
        for isin in isins
    }

    def observe(isin, when, rating="AA", revoked=False):
        monkeypatch.setattr(db, "_now", lambda: when.isoformat())
        db.save_rating(isin, rating, f"АКРА {rating}" if rating else None, db_path=path, revoked=revoked)

    for offset in range(31):
        when = decision + timedelta(days=offset)
        observe("COMPLETE", when)
        if offset != 15 and offset != 16:
            observe("GAP", when)
    observe("REVOKED", decision - timedelta(hours=1))
    observe("REVOKED", decision + timedelta(hours=2), rating=None, revoked=True)
    observe("DOWNGRADED", decision - timedelta(hours=2))
    observe("DOWNGRADED", decision - timedelta(hours=1), rating="A")
    observe("DOWNGRADED", decision + timedelta(hours=1), rating="BBB")

    pit_store.outcome_sweep(today=date(2026, 2, 3), db_path=path)
    rows = _outcomes(path)
    ratings = {isin: rows[ids[isin], 30, "rating_downgrade"] for isin in isins}
    assert "нет подтверждённых наблюдений" in ratings["NONE"]["note"]
    assert ratings["NONE"]["status"] == "no_data"
    assert ratings["COMPLETE"]["value"] == 0
    assert "пробел" in ratings["GAP"]["note"]
    assert ratings["GAP"]["status"] == "no_data"
    assert "отзыв" in ratings["REVOKED"]["note"]
    assert ratings["REVOKED"]["status"] == "no_data"
    assert ratings["DOWNGRADED"]["value"] == 1
    assert "2026-01-02T10:00:00" in ratings["DOWNGRADED"]["note"]


def test_weekend_bars_and_holiday_follow_the_evaluation_calendar(tmp_path, monkeypatch):
    path = tmp_path / "main.db"
    monkeypatch.setattr(db, "DB_PATH", path)
    monkeypatch.setattr(learning.mh, "last_closed_day", lambda: "2026-11-02")
    db.upsert_bars("IMOEX", [
        {"trade_date": day, "close": 100}
        for day in ("2026-10-30", "2026-10-31", "2026-11-02", "2026-11-04")
    ], path)
    days = learning._imoex_trading_days()
    assert days == ["2026-10-30", "2026-11-02"]
    assert learning.cluster_cases([("2026-10-30", 1), ("2026-11-02", 3)], 2, days) == [2]
    # Если будний день был праздничным и бара нет, он не прибавляет расстояние.
    assert learning.cluster_cases([("2026-11-02", 1), ("2026-11-04", 3)], 2,
                                  ["2026-11-02", "2026-11-04"]) == [2]


def test_calendar_boundaries_use_equal_approximation_in_live_and_replay():
    dates = ["2026-02-02", "2026-02-03", "2026-02-05"]
    for first, last, calendar in [
        ("2020-01-06", "2022-01-07", dates),
        ("2026-03-02", "2026-03-06", dates),
        ("2026-01-30", "2026-02-06", dates),
        ("2026-03-02", "2026-03-06", []),
    ]:
        events = [(first, 1, first), (last, 3, last)]
        assert learning.cluster_cases(events, 2, calendar) == [1, 3]
        assert [x[1] for x in learning._case_blocks(events, 2, calendar, replay=True)] == [1, 3]


def test_normalized_open_signal_check_and_write_are_atomic(tmp_path):
    path = tmp_path / "main.db"
    db.init_db(path)

    def save(isin, ticker, skip=False):
        return db.save_idea(
            ticker, "buy", None, None, None, isin=isin, db_path=path,
            signal_type="div_rally", in_stats=1, skip_open_duplicate=skip,
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(pool.map(lambda row: save(*row), [(None, "TEST"), ("", "test"), ("  ", " test "),
                                                     (None, "Test")]))
    assert len(set(ids)) == 4
    assert db.get_open_signal_keys(path) == {("TEST", "div_rally")}
    assert save("  ", " test ", skip=True) is None
    with db.get_conn(path) as conn:
        assert conn.execute("SELECT SUM(in_stats) FROM sent_ideas").fetchone()[0] == 1
