"""Риск дефолта по долгу эмитента и премии (default_risk.py, правило 17 подбора, метки на сайте). Без сети и нейросетей."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

import bond_picker as bp
import db
import default_risk as dr
from test_bond_picker import TODAY, ctx, market, ofz_row, row, uni


@pytest.fixture(autouse=True)
def _tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "dr.db")
    db.init_db()
    yield


@pytest.mark.parametrize("debt, prem, code", [
    (0.5, 6.0, "double"), (0.999, 7.0, "double"), (0.5, 12.0, "double"),
    (1.0, 6.0, None), (5.0, 8.0, None),
    (5.0, 10.0, "high_premium"), (None, 10.0, "high_premium"), (20.0, 15.0, "high_premium"),
    (0.5, 5.99, None), (0.5, None, None), (0.5, 2.0, None),   # одиночный «мелкий эмитент» — не метка
    (None, 6.0, None), (None, None, None), (30.0, 3.0, None),
])
def test_classify_thresholds(debt, prem, code):
    cls = dr.classify(debt, prem)
    assert (cls["code"] if cls else None) == code
    if cls:
        assert cls["reason"]


def test_double_risk_reason_is_plain():
    assert "12 из 100" in dr.classify(0.3, 7.0)["reason"]


def _issue(secid, unit="RUB", traded=1, name="Компания 001Р-01", market="bonds"):
    return {"SECID": secid, "FACEUNIT": unit, "IS_TRADED": traded, "NAME": name, "SHORTNAME": name, "MARKET": market}


def _board(**sizes):
    return {s: {"SECID": s, "ISSUESIZE": n + 1_000_000, "ISSUESIZEPLACED": n, "FACEVALUE": f} for s, (n, f) in sizes.items()}


def test_debt_sums_traded_rub_issues_only():
    issues = [_issue("A"), _issue("B"), _issue("N", traded=0), _issue("SHARE", market="shares")]
    board = _board(A=(300_000, 1000), B=(200_000, 1000))   # непроданная N и акция (нет на доске облигаций) не мешают
    assert dr.debt_bn(issues, board) == 0.5


def test_debt_currency_and_duplicate_issue():
    issues = [_issue("A"), _issue("U", unit="CNY"), _issue("A")]
    board = _board(A=(100_000, 1000), U=(200_000, 100))
    assert dr.debt_bn(issues, board, fx=lambda cur: 10 if cur == "CNY" else None) == 0.3
    assert dr.debt_bn(issues, board) is None


def _issues_reply(rows, total, page_size, start=0):
    columns = list(_issue("A"))
    return {"securities": {"columns": columns, "data": [[r.get(c) for c in columns] for r in rows]},
            "securities.cursor": {"columns": ["INDEX", "TOTAL", "PAGESIZE"], "data": [[start, total, page_size]]}}


@pytest.mark.parametrize("cursor_total", [129, 131])
def test_fetch_all_emitter_issues_beyond_100(monkeypatch, cursor_total):
    import moex_client as moex

    issues = [_issue(f"A{i}", traded=0) for i in range(130)] + [_issue("B")]
    monkeypatch.setattr(moex, "_get_json", lambda *a, **k: _issues_reply(issues, cursor_total, cursor_total))
    assert dr.debt_bn(dr.fetch_emitter_issues("E"), _board(B=(100_000, 1000))) == 0.1


def test_fetch_empty_emitter_issues(monkeypatch):
    import moex_client as moex

    monkeypatch.setattr(moex, "_get_json", lambda *a, **k: _issues_reply([], 0, 0))
    assert dr.fetch_emitter_issues("E") == []


@pytest.mark.parametrize("failure", [None, "network", "repeat", "gap", "truncate"])
def test_fetch_emitter_issues_pages(monkeypatch, failure):
    import moex_client as moex

    rows = [_issue(c) for c in "ABC"]
    starts = []

    def fetch(url, *, params, **kwargs):
        start = params["start"]
        starts.append(start)
        if start == 0:
            return _issues_reply(rows[:2], 3, 2)
        if failure == "network":
            raise moex.MoexError("нет связи")
        if failure == "repeat":
            return _issues_reply([_issue("A", name="Переименованная бумага")], 3, 2, start)
        if failure == "gap":
            return _issues_reply(rows[2:], 3, 2, start + 1)
        if failure == "truncate":
            return _issues_reply([], 3, 2, start)
        return _issues_reply(rows[2:], 3, 2, start)

    monkeypatch.setattr(moex, "_get_json", fetch)
    if failure:
        with pytest.raises(moex.MoexError):
            dr.fetch_emitter_issues("E")
    else:
        assert dr.fetch_emitter_issues("E") == rows
    assert starts == [0, 2]


def test_debt_skips_structural_but_unknown_size_means_no_data():
    board = _board(A=(100_000, 1000))
    assert dr.debt_bn([_issue("A"), _issue("S", name="Структурная облигация")], board) == 0.1
    assert dr.debt_bn([_issue("A"), _issue("MISSING")], board) is None       # нет размера — «нет данных», не «мало»
    assert dr.debt_bn([_issue("A"), _issue("S", name="СберИОС829")], board) == 0.1
    assert dr.debt_bn([_issue("A"), _issue("S", traded=None)], board) is None
    assert dr.debt_bn([_issue("A", unit="RUR")], board) == 0.1
    assert dr.debt_bn([_issue("A")], {"A": {**board["A"], "ISSUESIZE": 99_999}}) is None
    assert dr.debt_bn([], board) is None
    assert dr.debt_bn([_issue("A")], {"A": {"ISSUESIZE": None, "FACEVALUE": 1000}}) is None


def test_debt_skips_verified_vtb_b1_issue_only():
    structured = "RU000A10EFR3"
    ordinary = "OTHER"
    issues = [_issue(structured, name="ВТБ Б-1-333"), _issue(ordinary, name="ВТБ Б-1-222")]
    board = _board(**{structured: (300_000, 1000), ordinary: (200_000, 1000)})
    for row in board.values():
        row.update({"COUPONPERCENT": 0.01})
    assert dr.debt_bn(issues, board) == 0.2


def _board_rows(prem_bp=700):
    return [row("C0", Y_GSPREADBP=prem_bp, ISSUESIZEPLACED=300_000), ofz_row("SU1", ISSUESIZEPLACED=1)]


def test_refresh_marks_and_failure_invalidates_previous(monkeypatch):
    db.save_bond_card("C0", "C0", {"EMITTER_ID": "E1"})
    db.save_bond_card("C1", "C1", {"EMITTER_ID": "E2"})
    monkeypatch.setattr(db, "get_portfolio", lambda *a, **k: [
        {"isin": "C0", "secid": "C0", "sec_type": "bond"}, {"isin": "C1", "secid": "C1", "sec_type": "bond"}])
    db.set_state(dr.STATE_KEY, {"date": "2026-11-12", "debt": {"E2": 0.4}, "marks": {}})
    rows = [row("C0", Y_GSPREADBP=700, ISSUESIZEPLACED=300_000), row("C1", Y_GSPREADBP=100, ISSUESIZEPLACED=1), ofz_row("SU1")]

    def fetch(e):
        if e == "E2":
            raise RuntimeError("биржа не ответила")
        return [_issue("C0")]

    out = dr.refresh(rows, TODAY, fetch_issues=fetch, pause=0, log=lambda *_: None)
    assert out["status"] == "ok" and out["failed"] == 1
    assert out["debt"] == {"E1": 0.3, "E2": None}
    assert out["marks"]["C0"]["code"] == "double"           # 0,3 млрд и премия 7 п.п.
    assert "C1" not in out["marks"]


def test_refresh_partial_debt_is_diagnostic_only(monkeypatch):
    db.save_bond_card("C0", "C0", {"EMITTER_ID": "E1"})
    monkeypatch.setattr(db, "get_portfolio", lambda: [{"isin": "C0", "secid": "C0", "sec_type": "bond"}])
    monkeypatch.setattr(dr, "_closed_day_radar", lambda *a: ([], None))

    def fetch_terms():
        return {"FX": {**_board(FX=(10_000, 100))["FX"], "FACEUNIT": "USD"},
                "MISSING": {"SECID": "MISSING", "FACEVALUE": 1000, "ISSUESIZE": 100_000}}

    out = dr.refresh(_board_rows(), date.today(),
                     fetch_issues=lambda e: [_issue("C0"), _issue("FX", unit="USD"), _issue("MISSING"), _issue("FUTURE")],
                     fetch_terms=fetch_terms, fetch_rates=lambda _: {"USD": 80.0},
                     fetch_card=lambda _: {"ISSUEDATE": (date.today() + timedelta(days=1)).isoformat()},
                     pause=0, log=lambda *_: None)
    assert out["debt_lower"] == {"E1": 0.38}
    assert out["debt"] == {"E1": None}
    assert out["flags"]["C0"]["debt_bn"] is None
    assert out["marks"] == {}
    assert dr.candidate_debts() == {"E1": None}


def test_fetch_debt_terms_keeps_complete_row(monkeypatch):
    import moex_client as moex

    columns = ["SECID", "FACEUNIT", "FACEVALUE", "ISSUESIZE", "ISSUESIZEPLACED"]
    rows = [["A", "RUB", 1000, 300, 200], ["A", "RUB", 1000, 300, None],
            ["B", "RUB", 1000, 300, 200], ["B", "RUB", 1000, 300, 100]]
    monkeypatch.setattr(moex, "_get_json",
                        lambda *a, **k: {"securities": {"columns": columns, "data": rows}})
    assert dr.fetch_debt_terms() == {"A": dict(zip(columns, rows[0]))}


@pytest.mark.parametrize("as_of, expected", [("28.11.2026", {"CNY": 13.5}), ("26.11.2026", {}), ("30.11.2026", {})])
def test_debt_fx_checks_cbr_quote_date_and_nominal(monkeypatch, as_of, expected):
    import httpx

    def fetch(url, *, params, **kwargs):
        assert params == {"date_req": "29/11/2026"}
        xml = (f'<ValCurs Date="{as_of}"><Valute><CharCode>CNY</CharCode>'
               '<Nominal>10</Nominal><Value>135,00</Value></Valute></ValCurs>')
        return httpx.Response(200, text=xml, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", fetch)
    assert dr.fetch_debt_fx_rates(date(2026, 11, 29)) == expected


def test_legacy_debt_retires_dependent_flags_but_keeps_premium():
    db.set_state(dr.STATE_KEY, {"date": date.today().isoformat(), "debt": {"E1": 0.3},
                                "marks": {"LOW": {"code": "double", "premium": 6.5},
                                          "HIGH": {"code": "double", "premium": 10.5}},
                                "flags": {"LOW": {"p6": True, "debt_bn": 0.3}}})
    assert dr.candidate_debts() == {}
    assert dr.auto_flags() == {"LOW": {"p6": True, "debt_bn": None}}
    assert dr.load_state()["marks"]["HIGH"]["code"] == dr.CODE_HIGH
    assert "LOW" not in dr.load_state()["marks"]


def test_refresh_failure_without_history_is_no_data_not_label(monkeypatch):
    db.save_bond_card("C0", "C0", {"EMITTER_ID": "E1"})
    monkeypatch.setattr(db, "get_portfolio", lambda *a, **k: [{"isin": "C0", "secid": "C0", "sec_type": "bond"}])

    def boom(e):
        raise RuntimeError("нет связи")

    out = dr.refresh([row("C0", Y_GSPREADBP=300)], TODAY, fetch_issues=boom, pause=0, log=lambda *_: None)
    assert out["debt"] == {"E1": None} and out["marks"] == {}


def test_refresh_empty_board_changes_nothing():
    db.set_state(dr.STATE_KEY, {"date": "2026-11-12", "debt": {"E1": 0.3}, "marks": {"C0": {"code": "high_premium"}}})
    assert dr.refresh([], TODAY, log=lambda *_: None)["status"] == "no_board"
    assert db.get_state(dr.STATE_KEY)["debt"] == {"E1": 0.3}


def test_held_after_default_bond_gets_no_mark(monkeypatch):
    db.save_bond_card("C0", "C0", {"EMITTER_ID": "E1"})
    pf = [{"isin": "C0", "secid": "C0", "sec_type": "bond"}]
    monkeypatch.setattr(db, "get_portfolio", lambda *a, **k: pf)
    db.add_held_bond("C0")
    out = dr.refresh([row("C0", Y_GSPREADBP=700, ISSUESIZEPLACED=300_000)], TODAY,
                     fetch_issues=lambda e: [_issue("C0")], pause=0,
                     log=lambda *_: None)
    assert out["marks"] == {}
    # и на сайте: даже если метка уже лежала в кэше
    db.set_state(dr.STATE_KEY, {"date": TODAY.isoformat(), "debt_method": dr.DEBT_METHOD, "debt": {}, "marks": {"C0": {"code": "double", "reason": "x"}}})
    assert dr.portfolio_marks(pf, datetime(2026, 11, 12, tzinfo=timezone.utc)) == {}


def test_portfolio_marks_from_cache_and_stale_state():
    pf = [{"isin": "c0", "sec_type": "bond"}, {"isin": "S1", "sec_type": "stock"}]
    marks = {"C0": {"code": "high_premium", "reason": "r"}, "S1": {"code": "double", "reason": "r"}}
    db.set_state(dr.STATE_KEY, {"date": "2026-11-12", "debt": {}, "marks": marks})
    now = datetime(2026, 11, 13, tzinfo=timezone.utc)
    assert dr.portfolio_marks(pf, now) == {"C0": {"code": "high_premium", "reason": "r"}}   # акция — без метки
    assert dr.portfolio_marks(pf, datetime(2026, 11, 20, tzinfo=timezone.utc)) == {}        # данные устарели
    assert dr.portfolio_marks([], now) == {}


def test_site_marks_filter_and_no_crash(monkeypatch):
    import app
    pf = [{"isin": "C0", "sec_type": "bond", "name": "X"}]
    monkeypatch.setattr(dr, "portfolio_marks", lambda p, now=None: {"C0": {"code": "double", "reason": "причина"}})
    m = app._bond_marks(pf, {}, None)
    assert m["risk_n"] == 1 and m["rows"]["C0"]["risk"]["reason"] == "причина" and m["swap_n"] == 0

    def broken(p, now=None):
        raise RuntimeError("сбой")

    monkeypatch.setattr(dr, "portfolio_marks", broken)
    assert app._bond_marks(pf, {}, None)["risk_n"] == 0


# ------------------------------------------------------------------ подбор: правило 17

@pytest.mark.parametrize("rating", ["AA", "A", "A-"])
def test_rule_17_double_risk_excluded_for_any_rating(rating):
    rows, u = market(rating=rating, base_gs=620)
    sel = bp.select(rows, u, ctx(debts={"C0": 0.5}), log=lambda *_: None)
    rej = {r["secid"]: r for r in sel["rejected"]}
    assert rej["C0"]["rule"] == "17" and "12 из 100" in rej["C0"]["note"]
    assert "C0" not in {c["secid"] for c in sel["ranked"]}
    assert "C1" in {c["secid"] for c in sel["ranked"]}      # у других эмитентов — всё как раньше


def test_rule_17_lone_small_issuer_is_allowed_again():
    rows, u = market(base_gs=300)       # премия ~3 п.п.: мелкий долг сам по себе больше не запрет (решение 16.11.2026)
    sel = bp.select(rows, u, ctx(debts={"C0": 0.4, "C1": None, "C2": 7.0}), log=lambda *_: None)
    assert "17" not in {r["rule"] for r in sel["rejected"]}
    assert {"C0", "C1", "C2"} <= {c["secid"] for c in sel["ranked"]}


def test_rule_17_off_without_cache():
    rows, u = market()
    sel = bp.select(rows, u, ctx(), log=lambda *_: None)
    assert "17" not in {r["rule"] for r in sel["rejected"]}


def test_build_context_has_cached_debts():
    db.set_state(dr.STATE_KEY, {"date": date.today().isoformat(), "debt_method": dr.DEBT_METHOD, "debt": {"E1": 0.3}, "marks": {}})
    assert dr.candidate_debts() == {"E1": 0.3}


# ------------------------------------------------------------------ устойчивость и флаги для «Ж» и «З»

@pytest.mark.parametrize("prev, prem, on, expect", [
    (False, 6.0, 6.0, True), (False, 5.9, 6.0, False), (True, 5.0, 6.0, True), (True, 4.99, 6.0, False),
    (True, None, 6.0, False), (False, 10.0, 10.0, True), (True, 9.0, 10.0, True), (True, 8.99, 10.0, False),
])
def test_hysteresis(prev, prem, on, expect):
    assert dr.hysteresis(prev, prem, on) is expect


def test_refresh_flags_hold_between_runs_and_stale_state_is_empty(monkeypatch):
    db.save_bond_card("C0", "C0", {"EMITTER_ID": "E1"})
    monkeypatch.setattr(db, "get_portfolio", lambda *a, **k: [{"isin": "C0", "secid": "C0", "sec_type": "bond"}])
    fetch = lambda e: [_issue("C0")]  # noqa: E731
    out = dr.refresh([row("C0", Y_GSPREADBP=620, ISSUESIZEPLACED=300_000)], TODAY, fetch_issues=fetch, pause=0, log=lambda *_: None)
    assert out["flags"]["C0"]["p6"] is True and out["flags"]["C0"]["debt_bn"] == 0.3
    out = dr.refresh([row("C0", Y_GSPREADBP=540, ISSUESIZEPLACED=300_000)], TODAY, fetch_issues=fetch, pause=0, log=lambda *_: None)
    assert out["flags"]["C0"]["p6"] is True              # 5,4 п.п. — ещё держится (снимается только ниже 5,0)
    out = dr.refresh([row("C0", Y_GSPREADBP=480, ISSUESIZEPLACED=300_000)], TODAY, fetch_issues=fetch, pause=0, log=lambda *_: None)
    assert "C0" not in out["flags"]
    dr.refresh([row("C0", Y_GSPREADBP=700, ISSUESIZEPLACED=300_000)], TODAY, fetch_issues=fetch, pause=0, log=lambda *_: None)
    now = datetime(2026, 11, 12, tzinfo=timezone.utc)
    assert "C0" in dr.auto_flags(now)
    assert dr.auto_flags(datetime(2026, 11, 20, tzinfo=timezone.utc)) == {}     # расчёт старше 3 дней — флагов нет


def test_held_after_default_gets_no_flags(monkeypatch):
    db.save_bond_card("C0", "C0", {"EMITTER_ID": "E1"})
    monkeypatch.setattr(db, "get_portfolio", lambda *a, **k: [{"isin": "C0", "secid": "C0", "sec_type": "bond"}])
    db.add_held_bond("C0")
    out = dr.refresh([row("C0", Y_GSPREADBP=900, ISSUESIZEPLACED=1)], TODAY, fetch_issues=lambda e: [_issue("C0")], pause=0,
                     log=lambda *_: None)
    assert out["flags"] == {}


def test_rating_downgrade_history_per_agency(tmp_path):
    db.save_rating("I1", "BBB", "АКРА A-, Эксперт РА BBB")
    assert db.get_rating_downgrades("2000-01-01") == {}
    db.save_rating("I1", "BBB", "АКРА A-")                      # агентство пропало — сбой разбора, не понижение
    db.save_rating("I1", "BBB", "АКРА A-, Эксперт РА BBB")
    assert db.get_rating_downgrades("2000-01-01") == {}
    db.save_rating("I1", "BBB+", "АКРА BBB+, Эксперт РА BBB")   # АКРА A- → BBB+: понижение
    assert "I1" in db.get_rating_downgrades("2000-01-01")
    assert db.get_rating_downgrades("2999-01-01") == {}
    db.save_rating("I2", None, "не распознано: АКРА")            # без разбора — не падает
    db.save_rating("I2", "A", "АКРА A")
    assert "I2" not in db.get_rating_downgrades("2000-01-01")


def test_tainted_issuers_reads_exchange_flags_and_rating_signals():
    # 8. дефолт/техдефолт биржи из bond_cards
    db.save_bond_card("X1", "X1ISIN", {"HASDEFAULT": "1", "HASTECHNICALDEFAULT": "0", "EMITTER_ID": "EX"})
    db.save_bond_card("X2", "X2ISIN", {"HASDEFAULT": "0", "HASTECHNICALDEFAULT": "1", "EMITTER_ID": "EX2"})
    # ISIN под строгим присмотром разведки (exchange_flags_watch)
    db.set_state("exchange_flags_watch", ["W1ISIN"])
    # 9. понижение рейтинга (АКРА A- → BBB+)
    db.save_rating("Y1", "BBB", "АКРА A-, Эксперт РА BBB")
    db.save_rating("Y1", "BBB+", "АКРА BBB+, Эксперт РА BBB")
    # 10. отзыв рейтинга (new_rating IS NULL)
    db.save_rating("Y2", "A", "АКРА A")
    db.save_rating("Y2", None, None, revoked=True)

    t = dr.tainted_issuers(TODAY)
    assert "X1ISIN" in t["isins"] and "X1" in t["secids"] and "EX" in t["emitter_ids"]
    assert t["reasons"]["i:X1ISIN"] == "биржа: дефолт"
    assert "X2ISIN" in t["isins"] and "EX2" in t["emitter_ids"]
    assert t["reasons"]["i:X2ISIN"] == "биржа: технический дефолт"
    assert "W1ISIN" in t["isins"]
    assert t["reasons"]["i:W1ISIN"] == "биржа: новая отметка дефолта/техдефолта"
    assert "Y1" in t["isins"] and "рейтинг понижен" in t["reasons"]["i:Y1"]
    assert "Y2" in t["isins"] and "рейтинг отозван" in t["reasons"]["i:Y2"]


def test_tainted_issuers_ignores_clean_cards_and_empty_flags():
    # HASDEFAULT/HASTECHNICALDEFAULT == "0" — не дефолт
    db.save_bond_card("C1", "C1ISIN", {"HASDEFAULT": "0", "HASTECHNICALDEFAULT": "0", "EMITTER_ID": "EC1"})
    # пустое/None поле не считается дефолтом
    db.save_bond_card("C2", "C2ISIN", {"HASDEFAULT": None, "HASTECHNICALDEFAULT": "", "EMITTER_ID": "EC2"})
    # рейтинг без понижений/отзывов — не в карандаше
    db.save_rating("C3", "A", "АКРА A")

    t = dr.tainted_issuers(TODAY)
    assert "C1ISIN" not in t["isins"] and "EC1" not in t["emitter_ids"]
    assert "C2ISIN" not in t["isins"] and "EC2" not in t["emitter_ids"]
    assert "C3" not in t["isins"]


def test_tainted_issuers_includes_active_swap_keep_and_emitter():
    db.save_bond_card("K1", "K1ISIN", {"EMITTER_ID": "EK1"})
    db.keep_swap_bond("K1ISIN", (TODAY + timedelta(days=30)).isoformat())

    t = dr.tainted_issuers(TODAY)
    assert "K1ISIN" in t["isins"]
    assert "EK1" in t["emitter_ids"]
    assert "Оставляю" in t["reasons"]["i:K1ISIN"]


def test_tainted_issuers_ignores_expired_swap_keep():
    db.keep_swap_bond("K2ISIN", (TODAY - timedelta(days=1)).isoformat())
    db.keep_swap_bond("K3ISIN", TODAY.isoformat())  # граница: until == today → истёк

    t = dr.tainted_issuers(TODAY)
    assert "K2ISIN" not in t["isins"]
    assert "K3ISIN" not in t["isins"]


def test_get_emitter_ids_maps_isin_and_secid_without_empty_emitter():
    db.save_bond_card("S1", "I1ISIN", {"EMITTER_ID": "E1"})
    db.save_bond_card("S2", None, {"EMITTER_ID": ""})       # пустой emitter → не в маппинге
    db.save_bond_card("S3", "I3ISIN", {"EMITTER_ID": "E3"})

    assert db.get_emitter_ids() == {"S1": "E1", "I1ISIN": "E1", "S3": "E3", "I3ISIN": "E3"}


def test_save_rating_invalidates_tainted_cache(monkeypatch):
    calls: list[int] = []
    monkeypatch.setattr(dr, "invalidate_tainted_cache", lambda: calls.append(1))
    db.save_rating("I1", "A", "АКРА A")
    assert calls == [1]


def test_keep_and_unkeep_invalidate_tainted_cache(monkeypatch):
    calls: list[int] = []
    monkeypatch.setattr(dr, "invalidate_tainted_cache", lambda: calls.append(1))
    db.keep_swap_bond("K1ISIN", "2999-12-31")
    db.unkeep_swap_bond("K1ISIN")
    assert calls == [1, 1]


def test_hysteresis_ignores_stale_previous_flags(monkeypatch):
    db.save_bond_card("C0", "C0", {"EMITTER_ID": "E1"})
    monkeypatch.setattr(db, "get_portfolio", lambda *a, **k: [{"isin": "C0", "secid": "C0", "sec_type": "bond"}])
    db.set_state(dr.STATE_KEY, {"date": "2026-11-01", "debt": {}, "marks": {}, "flags": {"C0": {"p6": True, "p10": False}}})
    out = dr.refresh([row("C0", Y_GSPREADBP=550, ISSUESIZEPLACED=300_000)], TODAY, fetch_issues=lambda e: [_issue("C0")], pause=0,
                     log=lambda *_: None)
    assert "C0" not in out["flags"]      # прошлый флаг старше 3 дней: 5,5 п.п. сами по себе знака не включают


def test_portfolio_marks_ignores_old_small_issuer_code():
    from datetime import datetime, timezone
    import db
    import default_risk as dr
    pf = [{"isin": "S9", "sec_type": "bond"}]
    db.set_state(dr.STATE_KEY, {"date": "2026-11-12", "debt": {},
                                "marks": {"S9": {"code": "small_issuer", "reason": "старый кэш"}}})
    assert dr.portfolio_marks(pf, datetime(2026, 11, 13, tzinfo=timezone.utc)) == {}


def test_detect_radar_signs_rule_9_5_13_and_unified_tainted():
    from datetime import timedelta
    # История за 20 торговых дней до TODAY: спокойный рынок (+0.1 п.п.), у R9 скачок премии +3.5 п.п., у FL5 цена <97%
    base_rows = [row(f"M{i}", Y_GSPREADBP=200, LAST=99.0, PREVPRICE=99.0) for i in range(6)]
    floater_aa = [row(f"FAA{i}", BONDTYPE="Облигация с плавающим купоном", LAST=99.5, PREVPRICE=99.5) for i in range(3)]
    floater_bad = row("FL5", BONDTYPE="Облигация с плавающим купоном", LAST=95.5, PREVPRICE=96.0, VALTODAY=500_000)
    put_bad = row("PUT13", BONDSUBTYPE="До оферты (put)", PUTOPTIONDATE=(TODAY + timedelta(days=15)).isoformat(), LAST=94.0, PREVPRICE=94.0)
    r9_now = row("R9", Y_GSPREADBP=600, LAST=95.0, PREVPRICE=95.0, VALTODAY=500_000)
    board = base_rows + floater_aa + [floater_bad, put_bad, r9_now, ofz_row("SU1")]

    # Заполняем 20 предыдущих дат
    history = []
    for k in range(20, 0, -1):
        d = (TODAY - timedelta(days=k)).isoformat()
        for i in range(6):
            history.append({"secid": f"M{i}", "trade_date": d, "prem_pp": 2.0, "price": 99.0})
        history.append({"secid": "R9", "trade_date": d, "prem_pp": 2.5, "price": 98.0})
        history.append({"secid": "FL5", "trade_date": d, "prem_pp": None, "price": 96.0})

    ratings = {f"FAA{i}": {"rating": "AA+"} for i in range(3)}
    hits = dr.detect_radar_signs(board, TODAY, ratings=ratings, metrics_history=history,
                                 secid_emitter={"R9": "E9", "FL5": "E5", "PUT13": "E13"})
    by_rule = {h["rule"]: h for h in hits}
    assert by_rule["9"]["secid"] == "R9"
    assert by_rule["5"]["secid"] == "FL5"
    assert by_rule["13"]["secid"] == "PUT13"

    dr.save_radar_hits(hits, TODAY)
    t = dr.tainted_issuers(TODAY)
    assert {"E9", "E5", "E13"} <= t["emitter_ids"]
    assert dr.tainted_reason({"isin": "ANY", "emitter_id": "E13"}, t, today=TODAY) is not None
    assert dr.tainted_reason({"isin": "SU1", "kind": "ofz", "emitter_id": "E13"}, t, today=TODAY) is None


def test_unified_tainted_excludes_from_bond_picker_select():
    rows, u = market()
    # Положим эмитента C0 в тихий карандаш (№9) и проверим тихое исключение из bond_picker.select
    dr.save_radar_hits([{"secid": "C0", "isin": "C0", "emitter_id": "C0", "name": "Компания C0", "rule": "9", "reason": "признак №9"}], TODAY)
    sel = bp.select(rows, u, ctx(), log=lambda *_: None)
    assert "C0" not in {c["secid"] for c in sel["ranked"]}
    rej = {r["secid"]: r for r in sel["rejected"]}
    assert rej["C0"]["rule"] == "14" and "признак №9" in rej["C0"]["note"]

    # То же для знака «Е» из user_sell
    db.set_state("bond_swap:user_sell", [{"isin": "C1", "name": "Компания C1", "reason": "выход"}])
    sel2 = bp.select(rows, u, ctx(), log=lambda *_: None)
    assert "C1" not in {c["secid"] for c in sel2["ranked"]}


def test_radar_5_and_9_ignore_structural_fx_and_illiquid():
    from datetime import timedelta
    base_rows = [row(f"M{i}", Y_GSPREADBP=200, LAST=99.0, PREVPRICE=99.0, VALTODAY=500_000) for i in range(6)]
    floater_aa = [row(f"FAA{i}", BONDTYPE="Облигация с плавающим купоном", LAST=99.5, PREVPRICE=99.5, VALTODAY=500_000) for i in range(3)]
    bad_rows = [
        # Структурные / индексные / низкий купон
        row("STR9", SHORTNAME="Банк КИБ-01", Y_GSPREADBP=700, LAST=92.0, PREVPRICE=92.0, VALTODAY=500_000),
        row("IDX9", FACEVALUE_TYPE="Индексированный", Y_GSPREADBP=700, LAST=92.0, PREVPRICE=92.0, VALTODAY=500_000),
        row("CP09", COUPONPERCENT=0.05, Y_GSPREADBP=700, LAST=92.0, PREVPRICE=92.0, VALTODAY=500_000),
        row("STR5", BONDTYPE="Облигация с плавающим купоном", SHORTNAME="Структурная ФЛ", LAST=90.0, PREVPRICE=90.0, VALTODAY=500_000),
        # Валютные
        row("USD9", FACEUNIT="USD", Y_GSPREADBP=700, LAST=92.0, PREVPRICE=92.0, VALTODAY=500_000),
        row("CNY5", BONDTYPE="Облигация с плавающим купоном", FACEUNIT="CNY", LAST=90.0, PREVPRICE=90.0, VALTODAY=500_000),
        # Низкий оборот (< 100 000 ₽) или без оборота
        row("THIN9", Y_GSPREADBP=700, LAST=92.0, PREVPRICE=92.0, VALTODAY=99_999),
        row("ZERO9", Y_GSPREADBP=700, LAST=92.0, PREVPRICE=92.0),
        row("THIN5", BONDTYPE="Облигация с плавающим купоном", LAST=90.0, PREVPRICE=90.0, VALTODAY=50_000),
        # Проходят на границе VALTODAY == 100_000
        row("OK9", Y_GSPREADBP=700, LAST=92.0, PREVPRICE=92.0, VALTODAY=100_000),
        row("OK5", BONDTYPE="Облигация с плавающим купоном", LAST=90.0, PREVPRICE=90.0, VALTODAY=100_000),
    ]
    board = base_rows + floater_aa + bad_rows + [ofz_row("SU1")]
    history = []
    for k in range(20, 0, -1):
        d = (TODAY - timedelta(days=k)).isoformat()
        for i in range(6):
            history.append({"secid": f"M{i}", "trade_date": d, "prem_pp": 2.0, "price": 99.0})
        for s in ("STR9", "IDX9", "CP09", "USD9", "THIN9", "ZERO9", "OK9"):
            history.append({"secid": s, "trade_date": d, "prem_pp": 2.0, "price": 98.0})
    ratings = {f"FAA{i}": {"rating": "AA+"} for i in range(3)}
    hits = dr.detect_radar_signs(board, TODAY, ratings=ratings, metrics_history=history)
    assert {(h["rule"], h["secid"]) for h in hits} == {("9", "OK9"), ("5", "OK5")}


def test_tainted_reason_checks_issuer_keys_with_emitter_id_and_ignores_non_shown_swaps():
    db.set_state("bond_swap:user_sell", [{"isin": "OLD1", "name": "Ромашка 1Р", "reason": "решение"}])
    db.save_bond_picks([
        {"run_id": "sw1", "kind": "swap", "isin": "SW_CANCEL", "secid": "SW_CANCEL", "name": "Отменена 1Р",
         "emitter_id": "ECANC", "quantity": 1, "price_limit": 99.0, "cost_rub": 1000.0, "yield_pct": 15.0,
         "text": "t", "free_rub": 0.0, "details": {"sign": "А"}},
        {"run_id": "sw1", "kind": "swap", "isin": "SW_SHOWN", "secid": "SW_SHOWN", "name": "Показана 1Р",
         "emitter_id": "ESHOW", "quantity": 1, "price_limit": 99.0, "cost_rub": 1000.0, "yield_pct": 15.0,
         "text": "t", "free_rub": 0.0, "details": {"sign": "А"}},
    ])
    canc_id = next(p["id"] for p in db.get_bond_picks() if p["isin"] == "SW_CANCEL")
    db.set_bond_pick_status(canc_id, "cancelled", expect=("shown",))
    db.set_state("bond_swap:view", {"date": TODAY.isoformat(), "run_id": "sw1", "content": ""})

    t = dr.tainted_issuers(TODAY)
    # Бумага того же эмитента с заполненным emitter_id всё равно ловится по issuer_keys
    assert dr.tainted_reason({"isin": "NEW2", "emitter_id": "E_OTHER", "name": "Ромашка 2Р"}, t, today=TODAY) is not None
    # Статус cancelled в bond_swap:view не пятнает, shown — пятнает
    assert "ECANC" not in t["emitter_ids"] and "SW_CANCEL" not in t["isins"]
    assert "ESHOW" in t["emitter_ids"] and "SW_SHOWN" in t["isins"]


def test_sign_V_excluded_user_sell_30d_ttl_and_tainted_cache(monkeypatch, tmp_path):
    from datetime import timedelta

    # 1. Знак «В» больше не входит в TAINTED_SWAP_SIGNS
    assert "В" not in dr.TAINTED_SWAP_SIGNS
    db.save_bond_picks([
        {"run_id": "sw_v", "kind": "swap", "isin": "SW_V", "secid": "SW_V", "name": "Знак В 1Р",
         "emitter_id": "EV1", "quantity": 1, "price_limit": 99.0, "cost_rub": 1000.0, "yield_pct": 15.0,
         "text": "t", "free_rub": 0.0, "details": {"sign": "В"}},
    ])
    db.set_state("bond_swap:view", {"date": TODAY.isoformat(), "run_id": "sw_v", "content": ""})
    t = dr.tainted_issuers(TODAY)
    assert "EV1" not in t["emitter_ids"] and "SW_V" not in t["isins"]

    # 2. user_sell («Е») действует 30 дней, затем истекает
    db.set_state("bond_swap:user_sell", [{"isin": "E_OLD", "name": "Старая Е 1Р", "reason": "выход", "date": "2026-10-01"},
                                         {"isin": "E_FRESH", "name": "Свежая Е 1Р", "reason": "выход", "date": "2026-11-10"}])
    t2 = dr.tainted_issuers(TODAY)
    assert "E_OLD" not in t2["isins"] and "E_FRESH" in t2["isins"]
    assert "E_FRESH" not in dr.tainted_issuers(TODAY + timedelta(days=35))["isins"]

    # 3. TTL-кэш: повторный вызов без записи в БД не пересчитывает, при смене DB_PATH или записи сбрасывается
    calls = 0
    orig_get_state = db.get_state

    def counted_get_state(key, *a, **kw):
        nonlocal calls
        if key == "bond_picker:drop_blocks":
            calls += 1
        return orig_get_state(key, *a, **kw)

    monkeypatch.setattr(db, "get_state", counted_get_state)
    dr.invalidate_tainted_cache()
    dr.tainted_issuers(TODAY)
    dr.tainted_issuers(TODAY)
    dr.tainted_issuers(TODAY)
    assert calls == 1
    db.set_state("bond_picker:drop_blocks", {})
    dr.tainted_issuers(TODAY)
    assert calls == 2
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "other_dr.db")
    db.init_db()
    dr.tainted_issuers(TODAY)
    assert calls == 3



def test_night_radar_records_actual_close_and_fetches_only_candidates(monkeypatch):
    import moex_client

    today = date(2026, 11, 30)
    closed = date(2026, 11, 27)
    days = [(closed - timedelta(days=n)).isoformat() for n in reversed(range(32))
            if (closed - timedelta(days=n)).weekday() < 5]
    previous = days[-21:-1]
    monkeypatch.setattr(moex_client, "get_trading_days", lambda n, before: days if before == today else [])
    calls = []
    monkeypatch.setattr(moex_client, "get_bond_liquidity",
                        lambda secid, board, dates: calls.append((secid, board, dates)) or {"avg_value_rub": 250_000})
    monkeypatch.setattr(db, "get_ratings", lambda: {f"CALM{i}": {"rating": "AA"} for i in range(3)})
    db.set_state(dr.RADAR_FIRST_CLOSED_DAY_KEY, previous[0])
    for d in previous:
        db.save_bond_daily_metrics(d, [(f"FIX{i}", 2.0, 99.0) for i in range(5)] + [("JUMP", 2.0, 95.0)])
    db.save_bond_daily_metrics("2026-11-28", [("FL", 0.0, 10.0)])

    def quote(secid, price=99.5, **kw):
        return row(secid, PREVDATE=closed.isoformat(), Y_TRADEMOMENT=f"{closed} 18:35:00",
                   TRADINGSTATUS="N", PREVPRICE=price, LAST=None, VALTODAY=0, **kw)

    floating = "Облигация с плавающим купоном"
    rows = [quote(f"FIX{i}", Y_GSPREADBP=200) for i in range(5)] + [quote("JUMP", 95.0, Y_GSPREADBP=610)]
    rows += [quote(f"CALM{i}", BONDTYPE=floating) for i in range(3)] + [quote("FL", 95.0, BONDTYPE=floating)]
    rows += [dict(quote("STALE", 93.0, BONDTYPE=floating), PREVDATE="2026-11-26")]
    rows += [dict(quote("WRONG_YIELD", 96.0, Y_GSPREADBP=900), Y_TRADEMOMENT=f"{today} 09:00:00")]
    hits, complete_day = dr._closed_day_radar(rows, today, {}, lambda *_: None)
    assert complete_day == closed.isoformat() and db.get_state(dr.RADAR_CLOSED_DAY_KEY) is None
    assert {(hit["secid"], hit["rule"]) for hit in hits} == {("JUMP", "9"), ("FL", "5")}
    assert calls == [("JUMP", "TQCB", [closed.isoformat()]), ("FL", "TQCB", [closed.isoformat()])]
    snapshot = db.get_bond_daily_metrics(closed.isoformat())
    assert any(r["trade_date"] == closed.isoformat() for r in snapshot)
    assert not any(r["trade_date"] == today.isoformat() or r["secid"] == "STALE" for r in snapshot)
    assert next(r for r in snapshot if r["secid"] == "WRONG_YIELD")["prem_pp"] is None
    db.set_state(dr.RADAR_CLOSED_DAY_KEY, complete_day)
    assert dr._closed_day_radar(rows, today, {}, lambda *_: None) == ([], None)
    assert len(calls) == 2


def test_night_radar_finishes_without_writing_when_closed_date_cannot_be_verified(monkeypatch):
    import moex_client

    monkeypatch.setattr(moex_client, "get_trading_days", lambda *a: ["2026-11-11"])
    rows = [row("C", PREVDATE="2026-11-10", TRADINGSTATUS="N")]
    assert dr._closed_day_radar(rows, TODAY, {}, lambda *_: None) == ([], None)
    assert db.get_bond_daily_metrics("2026-11-01") == []
    assert db.get_state(dr.RADAR_CLOSED_DAY_KEY) is None



def test_close_marker_is_committed_after_persistence_and_detective(monkeypatch):
    import scout

    closed = "2026-11-11"
    hit = {"isin": "B", "secid": "B", "rule": "5", "observed_date": closed}
    monkeypatch.setattr(dr, "_closed_day_radar", lambda *a: ([hit], closed))
    real_save = dr.save_radar_hits

    def must_retry(*a, **kw):
        raise RuntimeError("сбой записи")

    monkeypatch.setattr(dr, "save_radar_hits", must_retry)
    dr.refresh([row("B")], TODAY, log=lambda *_: None)
    assert db.get_state(dr.RADAR_CLOSED_DAY_KEY) is None
    monkeypatch.setattr(dr, "save_radar_hits", real_save)
    monkeypatch.setattr(scout, "run_drop_detective", must_retry)
    dr.refresh([row("B")], TODAY, log=lambda *_: None)
    saved = db.get_state(dr.RADAR_STATE_KEY)["5:B"]
    assert db.get_state(dr.RADAR_CLOSED_DAY_KEY) is None
    monkeypatch.setattr(scout, "run_drop_detective", lambda *a, **kw: [])
    dr.refresh([row("B")], TODAY + timedelta(days=1), log=lambda *_: None)
    assert db.get_state(dr.RADAR_STATE_KEY)["5:B"] == saved
    assert db.get_state(dr.RADAR_CLOSED_DAY_KEY) == closed
