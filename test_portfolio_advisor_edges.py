def _bond():
    pick = dict(
        account_id="i",
        account_type="iis3",
        secid="SU26247RMFS5",
        isin="RU123",
        kind="ofz",
        quantity=15,
        lot_size=1,
        cost_rub=15000.0,
        shown_yield=20,
        net_yield=15,
        duration_days=365,
        is_floater=False,
        horizon_date="2026-12-01",
    )
    ctx = {
        "portfolio_total": 100000.0,
        "port": [
            dict(
                secid="SU26243RMFS4",
                sec_type="bond",
                currency="RUB",
                name="ОФЗ 26243",
                duration_days=2190,
                ytm=20,
                value=58666.66667,
            )
        ],
        "cards": {},
    }
    return pick, ctx


def test_shadow_iis_optimum_benefit_gap():
    from datetime import date

    import portfolio_advisor

    pick, ctx = _bond()
    got = portfolio_advisor.evaluate([pick], ctx, 14.0, date(2026, 1, 1), {"i": "2026-01-01"})
    # При восьми лотах на изломе выгоднее первый разрешённый объём справа.
    assert got[0]["alt_qty"] == 10
    # При шести лотах на изломе выгоднее последний разрешённый объём слева.
    ctx["port"][0]["value"] = 59000
    got = portfolio_advisor.evaluate([pick], ctx, 14.0, date(2026, 1, 1), {"i": "2026-01-01"})
    assert got[0]["alt_qty"] == 4


def test_shadow_log_invisible_to_card_and_site(tmp_path, monkeypatch):
    import pit_store

    path = tmp_path / "pit.db"
    import db

    monkeypatch.setattr(db, "DB_PATH", path)
    pit_store.log_decision("advisor_shadow_pick", subject_secid="XX", db_path=path)
    assert not pit_store.decisions_for_security(secid="XX", db_path=path)
    assert pit_store.site_view(db_path=path)["counts"]["decisions"] == 0


def test_same_day_unknown_then_reliable(tmp_path, monkeypatch):
    from datetime import date

    import advisor_outcomes
    import pit_store
    import portfolio_advisor

    monkeypatch.setattr(pit_store, "_now", lambda: "2026-01-01T10:00:00+00:00")
    path = tmp_path / "pit.db"
    import db

    monkeypatch.setattr(db, "DB_PATH", path)
    pick, ctx = _bond()
    today = date(2026, 1, 1)
    portfolio_advisor.log_batch([pick], ctx, 14.0, today, {"i": "2025-11-30"}, "run-old", db_path=path)
    portfolio_advisor.log_batch([pick], ctx, 14.0, today, {"i": "2026-01-01"}, "run-new", db_path=path)
    summary = advisor_outcomes.summary(90, db_path=path)
    assert summary["decisions"] == 1 and summary["unknown"] == 0


def test_summary_normalizes_int_and_str_account_id(tmp_path, monkeypatch):
    from datetime import date

    import advisor_outcomes
    import db
    import pit_store
    import portfolio_advisor

    path = tmp_path / "pit_int_str.db"
    monkeypatch.setattr(db, "DB_PATH", path)
    monkeypatch.setattr(pit_store, "_now", lambda: "2026-02-03T09:00:00+00:00")
    pick, ctx = _bond()
    p_int = {**pick, "account_id": 1}
    p_str = {**pick, "account_id": "1"}
    portfolio_advisor.log_batch([p_int], ctx, 14.0, date(2026, 2, 3), {1: "2026-01-01"}, "u", db_path=path)
    portfolio_advisor.log_batch([p_str], ctx, 14.0, date(2026, 2, 3), {"1": "2026-02-02"}, "r", db_path=path)
    summary = advisor_outcomes.summary(90, db_path=path)
    assert summary["decisions"] == 1 and summary["unknown"] == 0


def test_frozen_fund_fee_and_weekend_filter(tmp_path, monkeypatch):
    import json
    from datetime import date

    import advisor_outcomes
    import db
    import fees
    import portfolio_advisor

    path = tmp_path / "frozen.db"
    monkeypatch.setattr(db, "DB_PATH", path)
    db.init_db()
    with db.get_conn(path) as conn:
        conn.executemany(
            "INSERT INTO daily_bars (secid, trade_date, close, tr) VALUES (?,?,?,?)",
            [
                ("B1", "2026-12-21", 100.0, 100.0),
                ("LQDT", "2026-12-21", 100.0, 100.0),
                ("B1", "2027-01-20", 100.0, 100.0),
                ("LQDT", "2027-01-20", 100.0, 100.0),
                ("B1", "2027-01-23", 50.0, 50.0),   # суббота — должна отброситься
                ("LQDT", "2027-01-23", 50.0, 50.0),
            ],
        )
        conn.commit()
    details = dict(
        account_id="bs", account_type="broker", secid="B1", action="skip", reliable=True,
        base_qty=10, alt_qty=0, base_cost=10000.0, alt_cost=0.0, fee_pct=0.1,
        fund_retained_rub=0.0, fund_fee_in_pct=0.1, fund_fee_frozen=True, day="2026-12-20",
    )
    dec = {
        "id": 1, "ts": "2026-12-20T10:00:00+00:00", "kind": portfolio_advisor.KIND,
        "rule_version": portfolio_advisor.VERSION, "subject_secid": "B1",
        "details_json": json.dumps(details),
    }
    monkeypatch.setattr(fees, "FUND_SIDE_FEE_PCT", 0.5)
    out = []
    with db.get_conn(path) as conn:
        bars = advisor_outcomes._bars(conn, "B1", date(2027, 1, 19), date(2027, 1, 25))
        assert date(2027, 1, 23) not in bars
        advisor_outcomes.measure(dec, conn, date(2027, 2, 1), {}, lambda *a: out.append(a))
    # Обе стороны заморожены на 0.1% -> на ровных ценах с корп. комиссией 0.1% дельта ровно 0.00.
    assert out == [(1, 30, advisor_outcomes.METRIC, 0.0, "2026-12-21→2027-01-20")]


def test_keep_action_measured_separately(tmp_path, monkeypatch):
    from datetime import date

    import advisor_outcomes
    import db
    import pit_store
    import portfolio_advisor

    path = tmp_path / "keep.db"
    monkeypatch.setattr(db, "DB_PATH", path)
    monkeypatch.setattr(pit_store, "_now", lambda: "2026-02-02T10:00:00+00:00")
    db.init_db()
    pit_store.init_pit_db(path)
    pick, ctx = _bond()
    ctx["port"] = []
    portfolio_advisor.log_batch([pick], ctx, 14.0, date(2026, 2, 2), {"i": "2026-02-01"}, "rk", db_path=path)
    with db.get_conn(path) as conn:
        conn.executemany(
            "INSERT INTO daily_bars (secid, trade_date, close, tr) VALUES (?,?,?,?)",
            [
                ("SU26247RMFS5", "2026-02-03", 100.0, 100.0),
                ("LQDT", "2026-02-03", 100.0, 100.0),
                ("SU26247RMFS5", "2026-05-04", 100.0, 102.0),
                ("LQDT", "2026-05-04", 105.0, 105.0),
            ],
        )
        conn.commit()
    pit_store.outcome_sweep(today=date(2026, 5, 10), db_path=path)
    s = advisor_outcomes.summary(90, db_path=path)
    assert s["changed"] == 0 and s["measured"] == 0
    assert s["keep_measured"] == 1 and s["keep_mean"] > 0


def test_rates_v2_funding_consumed_on_keep_and_gain_aligned_2027():
    from datetime import date

    import portfolio_advisor as pa

    p1 = dict(
        account_id="bs", account_type="broker", kind="corp", secid="RU000A1B1", isin="RU000A1B1",
        quantity=10, lot_size=1, cost_rub=10000.0, shown_yield=15, net_yield=12.10, duration_days=365,
        is_floater=False, group="g:1", held_rub=0, issuer_cap_rub=100000, horizon_date="2028-01-15",
    )
    p2 = dict(p1, secid="RU000A1B2", isin="RU000A1B2", group="g:2")
    ctx_f = {"portfolio_total": 1_000_000.0, "port": [], "cards": {}, "funding": {"bs": 10000.0}}
    res = pa.evaluate([p1, p2], ctx_f, 14.0, date(2027, 1, 15), {"bs": "2027-01-14"})
    # Первый выпуск (skip) забрал пул 10 000 ₽ -> второй не видит те же паи и остаётся keep!
    assert res[0]["action"] == "skip" and res[1]["action"] == "keep"
    # Теперь оба keep: первый тоже списывает пул 10 000 ₽.
    p1k = dict(p1, net_yield=16.0)
    p2k = dict(p2, net_yield=12.10)
    res_k = pa.evaluate([p1k, p2k], ctx_f, 14.0, date(2027, 1, 15), {"bs": "2027-01-14"})
    assert [r["action"] for r in res_k] == ["keep", "keep"]
    assert res_k[1]["spread_pp"] > res_k[0]["spread_pp"] - 4.0 and res_k[1]["spread_pp"] > 0


def test_rates_v2_gain_matches_spread_in_2027():
    from datetime import date

    import portfolio_advisor as pa

    p = dict(
        account_id="i", account_type="iis3", kind="ofz", secid="SU26247RMFS5", isin="RU000A1TEST",
        quantity=15, lot_size=1, cost_rub=15000.0, shown_yield=15.0, net_yield=14.65,
        duration_days=365, is_floater=False, horizon_date="2028-01-15",
    )
    ctx = {
        "portfolio_total": 100000.0,
        "port": [dict(sec_type="bond", secid="SU26243RMFS4", isin="SU26243RMFS4", name="ОФЗ",
                      currency="RUB", faceunit="RUB", value=58608.695, ytm=20, duration_days=2190)],
        "cards": {}, "funding": {"i": 15000.0},
    }
    d = pa.evaluate([p], ctx, 14.0, date(2027, 1, 15), {"i": "2027-01-14"})[0]
    # При funding=15000 и 2027-01-15 spread_pp=0.65% < 0.8%, поэтому малые лоты (1..4) не разрешены -> skip!
    assert d["spread_pp"] == 0.65 and d["action"] == "skip" and d["alt_qty"] == 0


def test_rates_v2_per_account_stale_report_and_risk_overview_sync():
    from datetime import date

    import portfolio_advisor as pa
    import risk

    port = [
        dict(sec_type="bond", secid="SU26238RMFS4", isin="SU26238RMFS4", name="ОФЗ 26238", currency="RUB", faceunit="RUB", value=400_000, duration_days=2190, ytm=20),
        dict(sec_type="bond", secid="SU52002RMFS1", isin="SU52002RMFS1", name="ОФЗ 52002", currency="RUB", faceunit="RUB", value=50_000, duration_days=2555, ytm=4),
        dict(sec_type="bond", secid="SU29014RMFS7", isin="SU29014RMFS7", name="ОФЗ 29014", currency="RUB", faceunit="RUB", value=80_000, duration_days=1095, ytm=18, is_floater=True),
        dict(sec_type="bond", secid="RU000A1NOYTM", isin="RU000A1NOYTM", name="Без YTM", currency="RUB", faceunit="RUB", value=100_000, duration_days=2190, ytm=None),
        dict(sec_type="stock", secid="LQDT", value=370_000),
    ]
    view = risk.overview(port, lambda p: p["value"])
    assert not any(r["title"] == "Рост ставок" for r in view["rows"])

    p_iis = dict(account_id="iis", account_type="iis3", kind="ofz", secid="SU26247RMFS5", isin="RU1",
                 quantity=20, lot_size=1, cost_rub=20000.0, shown_yield=20, net_yield=16, duration_days=365, is_floater=False)
    p_bs = dict(p_iis, account_id="bs", account_type="broker", secid="SU26248RMFS3", isin="RU2")
    out = pa.evaluate([p_iis, p_bs], {"portfolio_total": 1e6, "port": [], "cards": {}}, 14.0,
                      date(2026, 2, 2), {"iis": "2026-02-01", "bs": "2026-01-01"})
    assert [(d["account_id"], d["reliable"], d.get("reason")) for d in out] == [
        ("iis", True, "ok"), ("bs", False, "stale_report"),
    ]


def test_summary_separates_rates_v1_and_v2(tmp_path, monkeypatch):
    import json
    from contextlib import closing

    import advisor_outcomes
    import db
    import pit_store
    import portfolio_advisor as pa

    path = tmp_path / "vers.db"
    monkeypatch.setattr(db, "DB_PATH", path)
    pit_store.init_pit_db(path)
    with closing(pit_store._conn(path)) as conn, conn:
        for ver, sec in (("rates_v1", "S1"), ("rates_v2", "S2")):
            conn.execute(
                "INSERT INTO decision_log (ts,kind,subject_secid,rule_version,agent_action,details_json) VALUES (?,?,?,?,?,?)",
                ("2026-02-02T10:00:00+00:00", pa.KIND, sec, ver, "skip",
                 json.dumps({"day": "2026-02-02", "account_id": "bs", "secid": sec, "action": "skip", "reliable": True})),
            )
    assert advisor_outcomes.summary(90, db_path=path, version="rates_v1")["decisions"] == 1
    assert advisor_outcomes.summary(90, db_path=path, version="rates_v2")["decisions"] == 1
