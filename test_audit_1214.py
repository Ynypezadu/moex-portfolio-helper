"""Сценарии аудита на временной базе без реальных торговых данных."""
from datetime import date
import pytest
from fastapi.testclient import TestClient

import app
import bond_picker
import db
import offers
import shorts

DAY = "2026-12-14"
BOND = dict(isin="RU0000000001", secid="TEST01", name="Тест", currency="RUB", quantity=10,
            sec_type="bond", nominal=1000, report_price=100, value_rub=10000)


def account(key="A", cash=10000):
    db.upsert_account(dict(account_id=key, account_type="iis3" if key == "I" else "broker",
                           cash_rub=cash, cash_rub_only=cash, report_date=DAY, opened_at="2025-01-01"))
    db.save_portfolio([BOND], account_id=key)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "audit.db")
    monkeypatch.setattr(app, "BASE_DIR", tmp_path)
    monkeypatch.setattr(app, "auth_dependency", lambda request: None)
    monkeypatch.setattr(bond_picker, "today_msk", lambda now=None: date.fromisoformat(DAY))
    monkeypatch.setattr(app.market_regime.cu, "today_msk", lambda now=None: date.fromisoformat(DAY))
    account()
    return TestClient(app.app, client=("127.0.0.1", 50123), raise_server_exceptions=True,
                      headers={"X-Requested-With": "XMLHttpRequest"})


def report(key):
    return dict(account_id=key, account_type="iis3" if key == "I" else "broker",
                owner_hash="synthetic-owner-a", items=[dict(BOND, quantity=20, value_rub=20000)], cash_rub=5000,
                report_date=DAY, total_value_rub=25000)


def test_failed_second_report_rolls_back_first(client, monkeypatch):
    account("I")
    db.record_iis_contributions_from_report("I", [dict(date=DAY, amount=10000)])
    new = dict(report("I"), cash_movements={"external": [dict(date=DAY, amount=12000)]})
    pair = iter([report("A"), new])
    monkeypatch.setattr(app, "parse_vtb_report", lambda path: next(pair))
    generation = db.get_account_portfolio_generation("A")
    result = client.post("/api/upload-report", files=[("files", ("a.xlsx", b"1")), ("files", ("b.xlsx", b"2"))])
    assert result.status_code == 409 and "Взносы ИИС" in result.text
    assert db.get_account_portfolio_generation("A") == generation
    assert db.get_account("A")["cash_rub"] == 10000 and not db.get_report_imports()
    assert db.get_portfolio(account_id="A")[0]["quantity"] == 10
    assert [r["amount_rub"] for r in db.get_iis_contributions()] == [10000]
    db.record_iis_contributions_from_report("I", [dict(date=DAY, amount=n) for n in (10000, 12000)])
    assert sum(r["amount_rub"] for r in db.get_iis_contributions()) == 22000


@pytest.mark.parametrize("extra", [report("B"), dict(report("A"), account_type="iis3"), dict(report("A"), report_date=None)])
def test_wrong_contract_or_missing_date(client, monkeypatch, extra):
    monkeypatch.setattr(app, "parse_vtb_report", lambda path: extra)
    assert client.post("/api/upload-report", files={"file": ("x.xlsx", b"1")}).status_code == 400
    assert len(db.get_accounts()) == 1 and not db.get_report_imports()


@pytest.mark.parametrize("quantity,key,status", [(0, "A", 400), (0.5, "A", 409), (11, "A", 409), (1, "Z", 409)])
def test_invalid_reduction_preserves_card_and_holding(client, quantity, key, status):
    idea = db.save_idea(BOND["isin"], "Сократить позицию", None, None, "test",
                        source_type="portfolio_alert", isin=BOND["isin"], sec_type="bond")
    result = client.post(f"/api/ideas/{idea}/decision",
                         json=dict(decision="accepted", sold_confirmed=True, account_id=key, quantity=quantity))
    assert result.status_code == status
    assert not db.get_idea(idea)["is_hidden"] and db.get_portfolio()[0]["quantity"] == 10


def _capture_context(monkeypatch):
    context = {}
    original = app.templates.TemplateResponse

    def capture(*args, **kwargs):
        context.update(kwargs["context"] if "context" in kwargs else args[2])
        return original(*args, **kwargs)

    monkeypatch.setattr(app.templates, "TemplateResponse", capture)
    return context


def test_over_budget_and_calculation_failure(client, monkeypatch):
    account("I")
    context = _capture_context(monkeypatch)
    pick, = db.save_bond_picks([dict(BOND, account_id="I", run_id="test", price_limit=100,
                                    quantity=55, kind="pick", status="shown", cost_rub=55000, rating="AA",
                                    yield_pct=18, free_rub=60000, details={"kind": "corp"})])
    page = client.get("/")
    assert "На весь подбор уже не хватает денег" in page.text
    assert all(not g["bond_rows"] for g in context["buy_groups"])
    def broken(*args, **kwargs):
        raise RuntimeError("offline")
    monkeypatch.setattr(bond_picker, "money_inputs", broken)
    page = client.get("/")
    assert "Не удалось проверить доступную сумму" in page.text
    assert all(g["available_rub"] is None and not g["bond_rows"] for g in context["buy_groups"])
    assert client.post(f"/api/bond-picks/{pick}/mute", json={}).is_success
    assert 'id="pick-mutes"' in client.get("/").text
    assert context["active_pick_mutes"][0]["id"] == pick
    assert client.post(f"/api/bond-picks/{pick}/cancel", json={}).is_success
    assert not db.active_pick_mutes(DAY)


def test_mixed_flows(client):
    flow = dict(account_id="A", isin=BOND["isin"], pay_date="2026-12-13", currency="RUB", name="Тест")
    db.save_monthly_cashflows([dict(flow, coupon_rub=10000, estimated=True), dict(flow, amort_rub=100)],
                              month="2026-12")
    row, = db.get_monthly_cashflows(month="2026-12")
    assert row["confirmed_coupon"] == 0 and row["confirmed_amort"] == 100
    assert row["estimated"] and row["coupon_rub"] == 10000


def test_short_units_price_and_manual_override(client):
    short = dict(BOND, quantity=-10, report_price=94, entry_price=95)
    db.save_shorts([short])
    assert shorts.overview()["value_rub"] == 9400
    db.save_shorts([dict(short, report_price=75, entry_price=80)])
    assert shorts.overview()["positions"][0]["result_rub"] == 500
    db.set_short_entry(short["isin"], 81)
    db.save_shorts([short])
    assert db.get_shorts()[0]["entry_price"] == 81


def test_offer_dates_and_partial_value():
    known = dict(BOND, offer_date=DAY)
    for pair in ([known, BOND], [BOND, known]):
        assert offers.offer_positions(pair)[BOND["isin"]] == date.fromisoformat(DAY)
    assert offers.offer_positions([known, dict(BOND, offer_date="2027-01-01")])[BOND["isin"]] is None
    merged, = db._merge_duplicate_isins([BOND, dict(BOND, value_rub=None)])
    assert merged["quantity"] == 20 and merged["value_rub"] is None


def test_retry_existing_report(client, monkeypatch):
    monkeypatch.setattr(app, "_UPLOAD_RECALC_RUNNING", set())
    monkeypatch.setattr(app, "_UPLOAD_RECALC_DONE", {})
    monkeypatch.setattr(app, "_UPLOAD_RECALC_LATEST", "")
    monkeypatch.setattr(app, "_start_report_recalc", lambda: ("retry", "running"))
    result = client.post("/api/recalculate-report")
    assert result.json() == {"ok": True, "recalc_id": "retry", "recalc_status": "running"}
    app._UPLOAD_RECALC_RUNNING.add("retry")
    assert client.post("/api/recalculate-report").status_code == 409


def test_budget_exception_cannot_trigger_simplified_recalculation(client, monkeypatch):
    account("I")
    calls = []

    def broken(*args, **kwargs):
        calls.append(kwargs)
        if "iis_piggybank_rub" in kwargs:
            raise TypeError("internal")
        return []

    monkeypatch.setattr(app.target_portfolio, "site_buy_suggestions", broken)
    page = client.get("/")
    assert len(calls) == 1
    assert "Не удалось проверить план покупок" in page.text


def test_duplicate_report_preserves_user_changes(client, monkeypatch):
    import hashlib
    db.record_report_import("A", DAY, hashlib.sha256(b"same").hexdigest())
    monkeypatch.setattr(app, "parse_vtb_report", lambda path: report("A"))
    monkeypatch.setattr(app, "_start_report_recalc", lambda: ("retry", "running"))
    generation = db.get_account_portfolio_generation("A")
    result = client.post("/api/upload-report", files={"file": ("again.xlsx", b"same")})
    assert result.json()["unchanged"] == ["A"]
    assert db.get_account_portfolio_generation("A") == generation
    assert db.get_portfolio()[0]["quantity"] == 10


@pytest.mark.parametrize("dual", [False, True])
@pytest.mark.parametrize("cost,foreign,notice", [
    (None, False, "Не удалось проверить стоимость подбора"),
    (0, False, "Не удалось проверить стоимость подбора"),
    (1000, True, "Не удалось определить счёт подбора"),
])
def test_unverified_pick_hidden(client, dual, cost, foreign, notice, monkeypatch):
    context = _capture_context(monkeypatch)
    account(cash=100000)
    if dual:
        account("I", cash=100000)
    key = "Z" if foreign else ("I" if dual else "A")
    db.save_bond_picks([dict(BOND, account_id=key, run_id="test", price_limit=100,
                             quantity=1, kind="pick", status="shown", cost_rub=cost, rating="AA",
                             yield_pct=18, free_rub=60000, details={"kind": "corp"})])
    for view in ("desk", "classic"):
        page = client.get("/?view=" + view)
        assert notice in page.text
        assert not any(g["bond_rows"] for g in context["buy_groups"])
        if not dual:
            assert not context["bond_pick"]["rows"]


def test_unpriced_share_stops_background_selection(client, monkeypatch):
    import moex_client
    today = date.fromisoformat(DAY)
    db.set_state(bond_picker.STATE_UNIVERSE, dict(date=DAY, ratings_coverage=1.0))
    monkeypatch.setattr(moex_client, "fetch_board", lambda k: [{}] * bond_picker.MIN_BOARD_ROWS[k])
    monkeypatch.setattr(bond_picker, "select", lambda *a, **k: pytest.fail("Подбор при неполной оценке"))
    item = dict(BOND, sec_type="stock", value_rub=None, report_price=None)
    result = bond_picker.prepare(today, [item], {}, lambda _: 0, ignore_trading_hours=True)
    assert result["status"] == "portfolio_incomplete"
    assert "нет рублёвой оценки" in db.get_state(bond_picker.STATE_SITE_NOTE)["text"]


def test_unknown_money_blocks_reserve_only_plan(client, monkeypatch):
    monkeypatch.setattr(app.target_portfolio, "site_buy_suggestions",
                        lambda *a, **k: [dict(secid="LQDT", need_rub=10000, name="Резерв")])
    monkeypatch.setattr(bond_picker, "money_inputs", lambda *a, **k: {"unknown_purchases": True})
    context = _capture_context(monkeypatch)
    assert "Не удалось проверить доступную сумму" in client.get("/").text
    assert not context["target_buys"]


def test_perplexity_balance_inside_dashboard_snapshot(client, monkeypatch):
    from hashlib import sha256
    token = "local-perplexity-balance-test"
    monkeypatch.setenv("LLM_BALANCES_ENABLED", "1")
    monkeypatch.setenv("PERPLEXITY_API_KEY", token)
    db.set_perplexity_anchor(sha256(token.encode()).hexdigest(), "3.25")
    assert client.get("/internal/health").status_code == 200
    for view in ("desk", "classic"):
        html = client.get("/?view=" + view).text
        assert "Perplexity" in html and "3.25" in html
