import copy
import json
import sqlite3
from contextlib import closing
from datetime import date

import advisor_outcomes
import db
import pit_store
import portfolio_advisor as pa

DAY, BOND = date(2026, 2, 2), "SU26247RMFS5"
UNK = {"account_id", "secid", "action", "reason", "reliable"}


def held(**kw):
    row = dict(
        sec_type="bond",
        secid="SU26243RMFS4",
        isin="SU26243RMFS4",
        name="ОФЗ 26243",
        currency="RUB",
        faceunit="RUB",
        value=590000,
        ytm=20,
        duration_days=2190,
    )
    row.update(kw)
    return row


def ctx(port=None):
    return {"portfolio_total": 1e6, "port": [held()] if port is None else port, "cards": {}}


def pick(**kw):
    row = dict(
        account_id="iis",
        account_type="iis3",
        kind="ofz",
        isin=BOND,
        secid=BOND,
        quantity=20,
        lot_size=1,
        price_limit=100,
        cost_rub=20000.0,
        shown_yield=20,
        net_yield=16,
        duration_days=2190,
        is_floater=False,
    )
    row.update(kw)
    return row


def run(picks, port=None, fund=14, today=DAY, reports=None):
    reps = reports if reports is not None else {p["account_id"]: "2026-02-01" for p in picks}
    return pa.evaluate(copy.deepcopy(picks), ctx(port), fund, today, reps)


def test_shadow_resize_keep_skip_immutable():
    assert pa.KIND == "advisor_shadow_pick" and pa.VERSION == "rates_v2"
    # При y=6 лет (rates_v2) годовой спред 2 п.п. (400 ₽/год) превышает нормированный штраф (166.67 ₽/год) -> keep.
    c, ps = ctx(), [pick()]
    snap = copy.deepcopy((c, ps))
    out = pa.evaluate(ps, c, 14, DAY, {"iis": "2026-02-01"})
    assert (c, ps) == snap and len(out) == 1
    d = out[0]
    assert (d["action"], d["base_qty"], d["alt_qty"], d["account_type"]) == ("keep", 20, 20, "iis3")
    assert d["account_id"] == "iis" and d["secid"] == BOND and d["reliable"] is True and d["reason"]
    assert isinstance(d["alt_qty"], int) and d["fee_pct"] > 0
    assert (d["base_cost"], d["alt_cost"]) == (20000, 20000)
    assert 2 <= d["spread_pp"] < 2.1 and abs(d["mod_duration"] - 5) < 1e-9
    # При меньшем спреде (0.5 п.п., 100 ₽/год < 166.67 ₽/год) срабатывает resize до 10 лотов.
    rs = run([pick(net_yield=14.5)])[0]
    assert (rs["action"], rs["alt_qty"], rs["alt_cost"]) == ("resize", 10, 10000)
    assert (rs["loss_1pp_before_pct"], rs["loss_1pp_after_pct"]) == (2.95, 3.0)
    keep = run([pick()], port=[])[0]
    assert (keep["action"], keep["alt_qty"]) == ("keep", 20) and abs(keep["alt_cost"] - keep["base_cost"]) < 0.02
    skip = run([pick(net_yield=13)])[0]
    assert (skip["action"], skip["alt_qty"], skip["alt_cost"]) == ("skip", 0, 0) and skip["base_cost"] > skip[
        "alt_cost"
    ]


def test_lots_two_accounts_and_caps():
    # При y=6 лет (rates_v2) для проверки сжатия над 3% берём малый спред 0.5 п.п.
    lots = run([pick(quantity=18, lot_size=6, cost_rub=18000.0, net_yield=14.5)])[0]["alt_qty"]
    frac = run([pick(net_yield=14.5)], port=[held(value=589400)])[0]["alt_qty"]
    assert lots == 6 and frac == 10 and isinstance(lots, int) and isinstance(frac, int)
    thin = [held(value=596000)]
    assert run([pick(net_yield=14.5)], port=thin)[0]["alt_qty"] == 4
    bs = dict(account_id="bs", account_type="broker", net_yield=12)
    low = run([pick(**bs)], port=thin, fund=10)[0]
    # На спреде 3.3 п.п./год > нормированного штрафа 1.67 п.п./год (y=6 лет) -> keep 20.
    assert low["alt_qty"] == 20
    # На спреде 0.5 п.п. над 10*0.87=8.7% -> net_yield=9.2%: 4 лота ниже пола 5000 ₽, 5 лотов проходят.
    bs_low = dict(account_id="bs", account_type="broker", net_yield=9.2)
    assert run([pick(**bs_low)], port=thin, fund=10)[0]["alt_qty"] == 5
    assert run([pick(**bs_low)], port=[held(value=598000)], fund=10)[0]["action"] == "skip"
    five = run([pick(**bs_low)], port=[held(value=595000)], fund=10)[0]
    assert five["action"] == "resize" and five["alt_qty"] == 5
    assert five["alt_cost"] == 5000
    assert run([pick(**bs_low)], fund=10)[0]["alt_qty"] == 10
    pair = run([pick(net_yield=10.5), pick(**bs_low)], fund=10)
    assert [(x["account_id"], x["action"], x["alt_qty"]) for x in pair] == [
        ("iis", "resize", 10),
        ("bs", "skip", 0),
    ]
    hard = run([pick(net_yield=40)], port=[held(value=700000, duration_days=4380)], fund=5)[0]
    assert hard["action"] == "skip" and hard["alt_qty"] == 0 and hard["reliable"] is True


def test_stale_empty_nan_fx_floater():
    samples = (
        ([pick()], None, {"iis": "2026-01-01"}),
        ([pick()], None, {"iis": ""}),
        ([pick()], None, {}),
        ([pick(net_yield=float("nan"))], None, None),
        ([pick(duration_days=None)], None, None),
        ([pick()], [held(ytm=float("nan"))], None),
        ([pick(is_floater=True)], None, None),
        ([pick(currency="USD")], None, None),
    )
    for ps, port, reps in samples:
        d = run(ps, port=port, reports=reps)[0]
        assert d["action"] == "unknown" and d["reliable"] is False and set(d) == UNK
        assert d["account_id"] == ps[0]["account_id"] and d["secid"] == ps[0]["secid"] and d["reason"]
    assert run([pick()], port=[held(currency="USD", faceunit="USD")])[0]["action"] == "keep"
    assert run([pick()], port=[held(is_floater=True)])[0]["alt_qty"] == 20


def test_log_batch_and_outcomes(tmp_path, monkeypatch):
    db_file = tmp_path / "a.db"
    monkeypatch.setattr(db, "DB_PATH", db_file)
    monkeypatch.setattr(db, "raw_news_path", lambda: tmp_path / "raw.db")
    db.init_db()
    pit_store.init_pit_db(db_file)
    monkeypatch.setattr(pit_store, "_now", lambda: "2026-02-02T10:00:00+00:00")
    ps, c = [pick(net_yield=14.5)], ctx()
    snap = copy.deepcopy((ps, c))
    pa.log_batch(ps, c, 14, DAY, {"iis": "2026-02-01"}, "run-iis", db_path=db_file)
    assert (ps, c) == snap
    monkeypatch.setattr(pit_store, "_now", lambda: "2026-02-03T10:00:00+00:00")
    pa.log_batch(
        [pick(account_id="bs", account_type="broker", net_yield=10)],
        ctx(),
        14,
        date(2026, 2, 3),
        {"bs": "2026-02-02"},
        "run-bs",
        db_path=db_file,
    )
    with closing(pit_store._conn(db_file)) as conn:
        conn.row_factory = sqlite3.Row
        logs = list(conn.execute("SELECT id, kind, details_json FROM decision_log ORDER BY id"))
    assert len(logs) == 2
    got = {}
    for row in logs:
        assert row["kind"] == "advisor_shadow_pick"
        got[json.loads(row["details_json"])["run_id"]] = json.loads(row["details_json"])
    assert (
        got["run-iis"]["day"] == "2026-02-02"
        and got["run-iis"]["action"] == "resize"
        and got["run-iis"]["alt_qty"] == 10
    )
    assert (
        got["run-bs"]["day"] == "2026-02-03" and got["run-bs"]["action"] == "skip" and got["run-bs"]["alt_qty"] == 0
    )

    def outcomes():
        with closing(pit_store._conn(db_file)) as conn:
            conn.row_factory = sqlite3.Row
            sql = "SELECT decision_id, metric, horizon_days, value, status FROM decision_outcomes ORDER BY decision_id"
            return [dict(r) for r in conn.execute(sql)]

    pit_store.outcome_sweep(today=date(2026, 3, 20), db_path=db_file)
    bad = outcomes()
    assert advisor_outcomes.summary(30, db_file)["no_data"] == 2
    assert [r["decision_id"] for r in bad] == [row["id"] for row in logs]
    assert {r["metric"] for r in bad} == {"advisor_delta_rub"} and {r["horizon_days"] for r in bad} == {30}
    assert {r["status"] for r in bad} == {"no_data"}
    start = [
        (s, t, px, tr) for s, px, tr in (("LQDT", 100, 80), (BOND, 100, 100)) for t in ("2026-02-03", "2026-02-04")
    ]
    end = [
        (s, t, px, tr) for s, px, tr in (("LQDT", 130, 40), (BOND, 200, 80)) for t in ("2026-03-04", "2026-03-05")
    ]
    with db.get_conn(db_file) as conn:
        conn.executemany("INSERT INTO daily_bars (secid, trade_date, close, tr) VALUES (?,?,?,?)", start + end)
        conn.commit()
    pit_store.outcome_sweep(today=date(2026, 3, 20), db_path=db_file)
    good = outcomes()
    assert len(good) == 2 and all(r["status"] != "no_data" and r["value"] > 0 for r in good)
    pit_store.outcome_sweep(today=date(2026, 3, 20), db_path=db_file)
    assert outcomes() == good
    summary = advisor_outcomes.summary(30, db_file)
    assert (summary["measured"], summary["no_data"], summary["win_share"]) == (2, 0, 1)
    assert advisor_outcomes.summary(90, db_file)["waiting"] == 2
    assert advisor_outcomes.summary(180, db_file)["waiting"] == 2
    # Второй и третий горизонты. Рост облигации должен дать минус для пропуска.
    with db.get_conn(db_file) as conn:
        conn.executemany(
            "INSERT INTO daily_bars (secid, trade_date, close, tr) VALUES (?,?,?,?)",
            [
                (secid, day, 100, tr)
                for day in ("2026-05-05", "2026-08-03")
                for secid, tr in (("LQDT", 1), (BOND, 110))
            ],
        )
        conn.commit()
    pit_store.outcome_sweep(today=date(2026, 8, 10), db_path=db_file)
    for h in (90, 180):
        later = advisor_outcomes.summary(h, db_file)
        assert later["measured"] == 2 and later["win_share"] == 0
        fee = got["run-bs"]["fee_pct"] / 100
        assert later["worst"] == round(20000 * (1 - 1.1 * (1 - fee) / (1 + fee)), 2)
    assert advisor_outcomes.summary(30, db_file) == summary


def test_corporate_group_and_retained_fund():
    corp = pick(
        kind="corp", secid="RU0000000001", group="g:1", held_rub=80000, issuer_cap_rub=100000, net_yield=14.5
    )
    assert run([dict(corp, held_rub=0)], port=[])[0]["action"] == "keep"
    c = dict(ctx([]), funding={"iis": 12500})
    d = pa.evaluate([corp], c, 14, DAY, {"iis": "2026-02-01"})[0]
    assert d["action"] == "skip" and d["reason"] == "group_penalty"
    assert d["group_fill_before"] == d["group_fill_after"] == 0.8
    assert d["fund_retained_rub"] == 12500 and d["lqdt_shift_rub"] == 20000
    assert c["funding"] == {"iis": 12500}


def test_su52_is_skipped_in_candidate_and_portfolio():
    su52 = pick(kind="ofz", secid="SU52005RMFS4", coupon_type="variable", ytm=2.5, duration_days=1000)
    out = run([su52], port=[{"secid": "SU52005RMFS4", "sec_type": "bond", "value_rub": 50_000, "ytm": 2.5, "duration_days": 1000}])
    assert out[0]["action"] == "unknown"


def test_outcomes_skip_weekends_measure_keep_and_isolate_versions(tmp_path, monkeypatch):
    import advisor_outcomes
    import pit_store

    db_file = tmp_path / "adv_extra.db"
    monkeypatch.setattr(db, "DB_PATH", db_file)
    monkeypatch.setattr(pit_store, "pit_path", lambda *a: db_file)
    db.init_db(db_file)
    pit_store.init_pit_db(db_file)

    keep_d = {
        "day": "2026-02-06", "account_id": 1, "secid": BOND, "action": "keep", "reliable": True,
        "base_qty": 10, "alt_qty": 10, "base_cost": 10_000.0, "alt_cost": 10_000.0, "fee_pct": 0.1,
    }
    dup_d = {**keep_d, "account_id": "1"}
    v1_d = {
        "day": "2026-02-06", "account_id": "bs", "secid": BOND, "action": "skip", "reliable": True,
        "base_qty": 10, "alt_qty": 0, "base_cost": 10_000.0, "alt_cost": 0.0, "fee_pct": 0.1,
    }
    for ver, det in (("rates_v2", keep_d), ("rates_v2", dup_d), ("rates_v1", v1_d)):
        pit_store.log_decision(
            "advisor_shadow_pick",
            rule_version=ver,
            agent_action=det["action"],
            subject_secid=det["secid"],
            details=det,
            ts="2026-02-06T12:00:00+00:00",
            db_path=db_file,
        )

    # Суббота 2026-02-07 и воскресенье 2026-02-08 игнорируются; вход берётся с пн 2026-02-09.
    bars = [
        (s, "2026-02-07", 999, 999) for s in ("LQDT", BOND)
    ] + [
        (s, "2026-02-08", 999, 999) for s in ("LQDT", BOND)
    ] + [
        ("LQDT", "2026-02-09", 100.0, 100.0), (BOND, "2026-02-09", 100.0, 100.0),
        ("LQDT", "2026-03-09", 102.0, 102.0), (BOND, "2026-03-09", 100.0, 105.0),
        ("LQDT", "2026-03-10", 102.0, 102.0), (BOND, "2026-03-10", 100.0, 105.0),
    ]
    with db.get_conn(db_file) as conn:
        conn.executemany("INSERT INTO daily_bars (secid, trade_date, close, tr) VALUES (?,?,?,?)", bars)
        conn.commit()

    pit_store.outcome_sweep(today=date(2026, 3, 20), db_path=db_file)
    s_v2 = advisor_outcomes.summary(30, db_file, version="rates_v2")
    s_v1 = advisor_outcomes.summary(30, db_file, version="rates_v1")
    # account_id 1 и "1" схлопнуты в одно решение keep; v1 и v2 не смешаны.
    assert s_v2["decisions"] == 1 and s_v2["keep_measured"] == 1 and s_v2["measured"] == 0
    assert s_v1["decisions"] == 1 and s_v1["measured"] == 1 and s_v1["keep_measured"] == 0
    with closing(pit_store._conn(db_file)) as conn:
        metrics = {r[0] for r in conn.execute("SELECT DISTINCT metric FROM decision_outcomes")}
    assert advisor_outcomes.KEEP_METRIC in metrics and advisor_outcomes.METRIC in metrics
