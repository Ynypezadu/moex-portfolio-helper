from datetime import date, datetime, timedelta

import bond_picker
import calendar_utils as cu
import db
import dossier
import exchange_flags
import fns_debt
import learning
import moex_client
import portfolio_watch as pw

D0 = date(2026, 3, 2)
D1, WK = D0 + timedelta(days=1), D0 + timedelta(days=5)
D29, DUE = D0 + timedelta(days=29), D0 + timedelta(days=30)
M, G, LOW, SU = "XX000M", "XX000G", "XX000L", "SU000T"
IM, IG = "XX000M000001", "XX000G000001"
VAL = bond_picker.SHARP_DROP_MIN_VALTODAY_RUB
DROP, GAP = learning.BOND_DROP_PCT, dossier.GIRBO_WC_GAP_PP
HARD, SOFT, WORSE = round(DROP - 1.2, 2), round(DROP + 1.6, 2), round(DROP - 7.5, 2)


def _at(day, hm):
    h, mi = (int(x) for x in hm.split(":"))
    return datetime(day.year, day.month, day.day, h, mi, tzinfo=cu.MSK)


def _q(secid, day, hm, chg, val):
    return {
        "SECID": secid, "TRADINGSTATUS": "T", "LAST": 97.5, "LASTTOPREVPRICE": chg, "VALTODAY": val,
        "SYSTIME": f"{day.isoformat()}T{hm}:00", "TIME": f"{hm}:00",
    }


def _pos(secid, isin, name):
    return {"secid": secid, "isin": isin, "quantity": 5, "sec_type": "bond", "name": name}


def _flag(seen):
    return {"seen": seen, "HASDEFAULT": "0", "HASTECHNICALDEFAULT": "0"}


def _cases(path):
    return db.get_state(pw.STATE_OBSERVE, {}, db_path=path)["cases"]


def test_portfolio_watch(tmp_path, monkeypatch):
    path = tmp_path / "pw.db"
    db.init_db(path)
    gaps, rows = {}, {}
    portfolio = [_pos(M, IM, "M"), _pos(G, IG, "G"), _pos(LOW, LOW, "L"), _pos(SU, SU, "S")]
    cards = {
        M: {"isin": IM, "emitter_id": "em", "card": {"TYPE": "corporate_bond"}},
        G: {"isin": IG, "emitter_id": "eg", "card": {"TYPE": "exchange_bond"}},
    }

    def fetch(_market, board):
        if board == "TQOB":
            raise RuntimeError("board down")
        return rows.get(board, [])

    def gap(item, ref, girbo_dir=None, allow_net=False, include_below_threshold=True):
        return gaps.get((item["secid"], ref))

    monkeypatch.setattr(cu, "is_trading_day", lambda day: day in (D0, D1))
    monkeypatch.setattr(db, "get_portfolio", lambda db_path=None: portfolio)
    monkeypatch.setattr(db, "get_bond_cards", lambda db_path=None: cards)
    monkeypatch.setattr(moex_client, "fetch_marketdata", fetch)
    monkeypatch.setattr(dossier, "girbo_wc_gap", gap)
    monkeypatch.setattr(
        fns_debt, "tainted_issuers",
        lambda db_path=None, today=None: {"status": "down", "as_of": "", "stale": True},
    )
    monkeypatch.setattr(fns_debt, "inn_for_item", lambda item, db_path=None: "0000000000")
    db.set_state(
        exchange_flags.STATE_FLAGS,
        {IM: _flag(D0.isoformat()), IG: _flag(D0.isoformat())},
        db_path=path,
    )
    rows["TQCB"] = [
        _q(M, D0, "12:00", HARD, VAL),
        _q(G, D0, "12:00", SOFT, VAL),
        _q(LOW, D0, "12:00", HARD, VAL - 1),
    ]
    first = pw.watch_prices(_at(D0, "12:00"), db_path=path)
    assert first["task_status"] == "partial" and first["failed_boards"] == ["TQOB"]
    assert first["drops"] == 1 and first["checked"] == 3
    rows["TQCB"] = [_q(M, D0, "11:50", WORSE, VAL)]
    assert pw.watch_prices(_at(D0, "12:30"), db_path=path)["drops"] == 1
    saved = db.get_state(pw.STATE_WATCH, {}, db_path=path)["days"][D0.isoformat()]
    drop = saved["drops"][M]
    assert drop["worst_pct"] == drop["last_pct"] == HARD
    assert drop["worst_at"] == drop["last_at"] == "12:00" and list(saved["drops"]) == [M]
    assert saved["seen"] == sorted((M, G))
    kept = db.get_state(pw.STATE_WATCH, {}, db_path=path)["days"]
    assert pw.watch_prices(_at(WK, "12:00"), db_path=path)["status"] == "skipped"
    assert db.get_state(pw.STATE_WATCH, {}, db_path=path)["days"] == kept
    gaps[(M, D0)] = ("2024", GAP - 15)
    gaps[(G, D0)] = gaps[(G, D1)] = ("2024", GAP + 5)
    opened = pw.observe(D0, db_path=path)
    assert opened["recorded"] == 2 and opened["updated"] == 0 and opened["evaluated"] == 0
    replay = pw.observe(D1, db_path=path)
    assert replay["recorded"] == 0 and replay["updated"] == 1 and replay["evaluated"] == 0
    by = {c["secid"]: c for c in _cases(path)}
    assert by[M]["groups"] == ["market"] and set(by[M]["evidence"]) == {"market"} and by[M]["repeat_days"] == 1
    assert by[G]["groups"] == ["girbo"] and set(by[G]["evidence"]) == {"girbo"} and by[G]["repeat_days"] == 2
    assert set(by[M]["unknown"]) == set(by[G]["unknown"]) == {"fns"}
    assert by[M]["kind"] == by[G]["kind"] == "single" and by[G]["due_day"] == DUE.isoformat()
    assert by[G]["baseline"]["known"] and by[M]["baseline"]["flags"] == {
        "HASDEFAULT": False, "HASTECHNICALDEFAULT": False,
    }
    gaps.clear()
    weekend = pw.observe(WK, db_path=path)
    assert weekend["recorded"] == weekend["updated"] == weekend["evaluated"] == 0
    assert pw.observe(D29, db_path=path)["evaluated"] == 0
    assert all(c["outcome"] is None for c in _cases(path))
    db.set_state(
        exchange_flags.STATE_FLAGS,
        {IM: _flag(D0.isoformat()), IG: _flag(DUE.isoformat())},
        db_path=path,
    )
    assert pw.watch_prices(_at(DUE, "12:00"), db_path=path)["status"] == "skipped"
    done = pw.observe(DUE, db_path=path)
    assert done["recorded"] == 0 and done["evaluated"] == 2 and done["total"] == 2
    by = {c["secid"]: c for c in _cases(path)}
    assert by[G]["outcome"] == "no_event" and by[G]["eval_at"] == by[G]["last_check"] == DUE.isoformat()
    assert by[G]["events"] == [] and by[G]["groups"] == ["girbo"]
    assert by[M]["outcome"] == "unknown" and by[M]["baseline"]["known"] and not by[M].get("last_check")
    report = pw.review(DUE, db_path=path)
    assert report["by_kind"]["single"] == {"total": 2, "event": 0, "no_event": 1, "unknown": 1, "pending": 0}
    assert report["by_groups"]["market"]["unknown"] == 1 and report["by_groups"]["girbo"]["no_event"] == 1
    assert report["unknown_sources"] == {"market": 0, "fns": 2, "girbo": 0}
    assert report["by_kind"]["convergence"]["total"] == 0 and report["watch_drops_today"] == 0


def test_hidden_observation_window_ends_on_sunday(tmp_path, monkeypatch):
    from datetime import date, timedelta
    import pytest
    import portfolio_watch as pw
    import db

    path = tmp_path / "weekend.db"
    db.init_db(path)
    issue = "RU000TEST888"
    start = date(2026, 6, 5)
    due = start + timedelta(days=30)
    assert due.weekday() == 6
    clean = {"HASDEFAULT": "0", "HASTECHNICALDEFAULT": "0"}
    position = {"isin": issue, "secid": issue, "sec_type": "bond", "quantity": 5, "live_price": 99}
    monkeypatch.setattr(pw.cu, "is_trading_day", lambda d: d.weekday() < 5)
    monkeypatch.setattr(db, "get_portfolio", lambda *a, **k: [position])
    db.save_bond_card(issue, issue, {"TYPE": "corporate_bond"}, db_path=path)
    db.set_state(pw.exchange_flags.STATE_FLAGS, {issue: {**clean, "seen": start.isoformat()}}, path)
    monkeypatch.setattr(pw.fns_debt, "inn_for_item", lambda *a, **kw: "1000000001")
    monkeypatch.setattr(pw.fns_debt, "tainted_issuers", lambda **kw: {
        "status": "ok", "as_of": start.isoformat(), "reasons": {"inn:1000000001": "недоимка"}})
    monkeypatch.setattr(db, "get_fns_debt", lambda *a, **kw: {"as_of": "2026-06-02", "debt_rub": 1500000})
    def local_gap(*args, **kw):
        assert kw["allow_net"] is False
        return (2025, 28.0)
    monkeypatch.setattr(pw.dossier, "girbo_wc_gap", local_gap)
    assert pw.observe(start, db_path=path)["recorded"] == 1
    case = db.get_state(pw.STATE_OBSERVE, db_path=path)["cases"][0]
    assert case["kind"] == "convergence" and case["evidence"]["fns"]["as_of"] == "2026-06-02"
    assert case["unknown"] == {"market": "no_watch_quote"}
    monkeypatch.setattr(pw.fns_debt, "tainted_issuers", lambda **kw: pytest.fail("нет торгов"))
    weekend_flags = {**clean, "seen": due.isoformat(), "HASTECHNICALDEFAULT": "1"}
    db.set_state(pw.exchange_flags.STATE_FLAGS, {issue: weekend_flags}, path)
    assert pw.observe(due, db_path=path)["evaluated"] == 1
    assert pw.observe(due, db_path=path)["recorded"] == 0
    assert pw.review(due, db_path=path)["by_kind"]["convergence"]["event"] == 1

    # Если на контрольный день снимка нет, понедельник уже за пределами окна.
    for seen in [due - timedelta(days=2), due + timedelta(days=1)]:
        db.set_state(pw.STATE_OBSERVE, {"cases": [case]}, path)
        flags = {**(clean if seen < due else weekend_flags), "seen": seen.isoformat()}
        db.set_state(pw.exchange_flags.STATE_FLAGS, {issue: flags}, path)
        pw.observe(due, db_path=path)
        assert pw.review(due, db_path=path)["by_kind"]["convergence"]["unknown"] == 1

def test_current_quotes_only_and_recovery(tmp_path, monkeypatch):
    path = tmp_path / "live.db"
    db.init_db(path)
    monkeypatch.setattr(cu, "is_trading_day", lambda d: True)
    p = _pos(M, IM, "Один выпуск")
    monkeypatch.setattr(db, "get_portfolio", lambda *a: [p, p.copy()])
    calls, rows = [], []
    def fetch(market, board):
        calls.append(board)
        return rows
    monkeypatch.setattr(moex_client, "fetch_marketdata", fetch)
    assert pw.watch_prices(_at(D0, "09:59"), db_path=path)["status"] == "skipped"
    assert pw.watch_prices(_at(D0, "18:31"), db_path=path)["status"] == "skipped"
    assert not calls
    row = _q(M, D0, "11:55", HARD, VAL)
    rows[:] = [{**row, "TRADINGSTATUS": "N"}, {**row, "LAST": float("nan")},
               {**row, "TIME": "10:00:00"}, {**row, "SYSTIME": "2026-03-01 11:58:00"}]
    assert pw.watch_prices(_at(D0, "12:00"), db_path=path)["drops"] == 0
    assert not pw.price_note(p, D0, db_path=path)
    rows[:] = [row]
    assert pw.watch_prices(_at(D0, "12:00"), db_path=path)["drops"] == 1
    rows[:] = [_q(M, D0, "12:23", SOFT, VAL)]
    pw.watch_prices(_at(D0, "12:30"), db_path=path)
    note = pw.price_note(p, D0, db_path=path)
    assert "11:55" in note and "12:23" in note and "восстановилась" in note
    assert not pw.price_note(p, D1, db_path=path)
    assert not pw.price_note({**p, "isin": IG}, D0, db_path=path)
    assert calls == ["TQCB"] * 3
