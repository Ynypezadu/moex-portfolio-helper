"""Регрессионные тесты 8 пунктов P2 (I05, I06, C08, D05, D06, G06, N07, R06)."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import app
import assumed
import bond_picker
import db
import default_risk
import dossier
import fns_debt
import moex_client
import risk
import trades
import vtb_parser

DAY = "2026-12-14"
BOND = dict(
    isin="RU0000000001",
    secid="TEST01",
    name="ТестОблиг 1Р1",
    currency="RUB",
    quantity=10,
    sec_type="bond",
    nominal=1000.0,
    report_price=100.0,
    value_rub=10_000.0,
)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "p2_wave1.db")
    monkeypatch.setattr(db, "raw_news_path", lambda: tmp_path / "p2_raw.db")
    monkeypatch.setattr(app, "BASE_DIR", tmp_path)
    monkeypatch.setattr(app, "auth_dependency", lambda request: None)
    monkeypatch.setattr(bond_picker, "today_msk", lambda now=None: date.fromisoformat(DAY))
    monkeypatch.setattr(app.market_regime.cu, "today_msk", lambda now=None: date.fromisoformat(DAY))
    fns_debt.clear_tainted_cache()
    default_risk.invalidate_tainted_cache()
    db.init_db()
    db.upsert_account(dict(
        account_id="A", account_type="broker", cash_rub=10_000.0, cash_rub_only=10_000.0,
        report_date=DAY, opened_at="2025-01-01",
    ))
    db.save_portfolio([BOND], account_id="A")
    return TestClient(
        app.app,
        client=("127.0.0.1", 50123),
        raise_server_exceptions=True,
        headers={"X-Requested-With": "XMLHttpRequest"},
    )


def test_i05_empty_cash_and_shorts_only_reports(client, monkeypatch):
    monkeypatch.setattr(app, "_start_report_recalc", lambda: ("r1", "succeeded"))
    empty_cash_report = {
        "account_id": "A",
        "account_type": "broker",
        "items": [],
        "shorts": [],
        "cash_rub": 25_000.0,
        "cash_rub_only": 25_000.0,
        "cash_by_currency": {"RUR": 25_000.0},
        "total_value_rub": 25_000.0,
        "report_date": DAY,
    }
    monkeypatch.setattr(app, "parse_vtb_report", lambda path: empty_cash_report)

    r1 = client.post("/api/upload-report", files={"files": ("empty.xlsx", b"empty-1")})
    assert r1.status_code == 409
    body1 = r1.json()
    assert body1["confirm_empty_required"] is True
    assert len(db.get_portfolio(account_id="A")) == 1

    r2 = client.post(
        "/api/upload-report",
        files={"files": ("empty.xlsx", b"empty-1")},
        data={"confirm_empty": "1"},
    )
    assert r2.status_code == 200
    body2 = r2.json()
    assert body2["ok"] is True
    assert body2["coverage"][0]["recognized_pct"] == 100.0
    assert db.get_portfolio(account_id="A") == []
    assert db.get_account("A")["cash_rub"] == 25_000.0

    # Отчёт только с шортами (без длинных позиций)
    shorts_report = {
        "account_id": "A",
        "account_type": "broker",
        "items": [],
        "shorts": [{
            "isin": "RU0007288411", "name": "ШортАкция", "sec_type": "stock",
            "quantity": -10, "currency": "RUB", "report_price": 100.0, "value_rub": -1_000.0,
        }],
        "cash_rub": 26_000.0,
        "cash_rub_only": 26_000.0,
        "cash_by_currency": {"RUR": 26_000.0},
        "total_value_rub": 25_000.0,
        "report_date": DAY,
    }
    monkeypatch.setattr(app, "parse_vtb_report", lambda path: shorts_report)
    r3 = client.post("/api/upload-report", files={"files": ("shorts.xlsx", b"shorts-only")})
    assert r3.status_code == 200
    assert len(db.get_shorts()) == 1

    # Расхождение денег и итога в пустом отчёте отклоняется (400)
    bad_cash = dict(empty_cash_report, total_value_rub=50_000.0)
    monkeypatch.setattr(app, "parse_vtb_report", lambda path: bad_cash)
    assert client.post("/api/upload-report", files={"files": ("bad.xlsx", b"bad-cash")}).status_code == 400

    # Нераспознанный пустой отчёт без реквизитов отклоняется (400)
    unrecognized = {"account_id": None, "account_type": "broker", "items": [], "shorts": [],
                    "cash_rub": None, "cash_rub_only": None, "total_value_rub": None, "report_date": None}
    monkeypatch.setattr(app, "parse_vtb_report", lambda path: unrecognized)
    assert client.post("/api/upload-report", files={"files": ("unk.xlsx", b"unk")}).status_code == 400

    # Два пустых отчёта (БС + ИИС-3) с позициями -> 409 перечисляет оба счёта
    db.save_portfolio([BOND], account_id="A")
    db.upsert_account(dict(
        account_id="I", account_type="iis3", cash_rub=5_000.0, cash_rub_only=5_000.0,
        report_date=DAY, opened_at="2025-01-01",
    ))
    db.save_portfolio([BOND], account_id="I")
    pair = iter([
        dict(empty_cash_report, account_id="A", owner_hash="synthetic-owner-a"),
        dict(empty_cash_report, account_id="I", account_type="iis3", owner_hash="synthetic-owner-a"),
    ])
    monkeypatch.setattr(app, "parse_vtb_report", lambda path: next(pair))
    r_two = client.post(
        "/api/upload-report",
        files=[("files", ("a.xlsx", b"empty-a")), ("files", ("i.xlsx", b"empty-i"))],
    )
    assert r_two.json()["confirm_empty_required"] is True
    assert r_two.status_code == 409
    d_two = r_two.json()["detail"]
    assert "БС A" in d_two and "ИИС-3 I" in d_two


def test_i06_foreign_bond_does_not_disable_lower_bound_and_hides_alloc_pct(client):
    usd_bond = {
        "isin": "XS0000000001", "name": "Евробонд USD", "sec_type": "eurobond",
        "currency": "USD", "quantity": 1, "nominal": 1000.0, "report_price": 100.0, "value_rub": None,
    }
    rub_item = {"isin": "RU0001", "name": "ОФЗ", "sec_type": "bond", "currency": "RUB", "value_rub": 10_000.0}
    # Потеряна крупная рублёвая позиция при наличии одной неоценённой валютной бумаги -> отклоняется
    problems = vtb_parser.validate_items([rub_item, usd_bond], 1_000_000.0)
    assert problems and "не сходится" in problems[0]
    # В пределах консервативного потолка валютной бумаги -> проходит
    assert vtb_parser.validate_items([rub_item, usd_bond], 80_000.0) == []
    cov = vtb_parser.report_coverage([rub_item, usd_bond], 80_000.0)
    assert cov["unvalued_items"] == 1 and cov["valued_items"] == 1

    # На главной при missing_fx_values проценты аллокации скрыты
    db.save_portfolio([BOND, usd_bond], account_id="A")
    html = client.get("/").text
    assert "Часть облигаций без рублёвой оценки" in html
    assert "Доли не показаны" in html
    assert "None%" not in html


def test_c08_manual_trade_spend_uses_real_nominal_and_fx_or_marks_unknown(client, monkeypatch):
    # 1. Амортизированная рублёвая облигация с номиналом 500 ₽ (без amount_rub)
    db.save_bond_card("AMORT1", "RU_AMORT_500", {"FACEVALUE": 500.0, "FACEUNIT": "SUR"})
    db.open_trade({
        "account_id": "A", "isin": "RU_AMORT_500", "secid": "AMORT1", "sec_type": "bond",
        "name": "Аморт 1Р1", "direction": 1, "entry_price": 100.0, "quantity": 2,
        "amount_rub": None, "basis": "manual", "opened_at": f"{DAY}T10:00:00+00:00",
    })
    acc = db.get_account("A")
    inp = bond_picker.money_inputs(date.fromisoformat(DAY), db.get_portfolio(account_id="A"), acc, account_id="A", allow_net=False)
    assert inp["unknown_purchases"] is False
    expected = 2 * 1.0 * 500.0 * (1 + bond_picker.COMMISSION)
    assert inp["purchases_rub"] == pytest.approx(expected)

    # 2. Валютная облигация без кэшированного курса -> unknown_purchases=True и скрытие покупок на сайте
    db.save_bond_card("USD01", "XS_USD_1000", {"FACEVALUE": 1000.0, "FACEUNIT": "USD"})
    db.open_trade({
        "account_id": "A", "isin": "XS_USD_1000", "secid": "USD01", "sec_type": "eurobond",
        "name": "USD Bond", "direction": 1, "entry_price": 100.0, "quantity": 1,
        "amount_rub": None, "basis": "manual", "opened_at": f"{DAY}T10:05:00+00:00",
    })
    monkeypatch.setattr(moex_client, "cached_fx_rate", lambda c: None)
    monkeypatch.setattr(moex_client, "stale_fx_rate", lambda c: None)
    inp_unk = bond_picker.money_inputs(date.fromisoformat(DAY), db.get_portfolio(account_id="A"), acc, account_id="A", allow_net=False)
    assert inp_unk["unknown_purchases"] is True

    db.save_bond_picks([dict(
        BOND, account_id="A", run_id="c08", price_limit=100.0, quantity=5,
        kind="pick", status="shown", cost_rub=5000.0, rating="AA", yield_pct=18.0,
        free_rub=10000.0, details={"kind": "corp"},
    )])
    context = {}
    orig_tr = app.templates.TemplateResponse

    def capture(*args, **kwargs):
        context.update(kwargs["context"] if "context" in kwargs else args[2])
        return orig_tr(*args, **kwargs)

    monkeypatch.setattr(app.templates, "TemplateResponse", capture)
    monkeypatch.setattr(app.target_portfolio, "site_buy_suggestions", lambda *a, **k: [
        {"secid": "LQDT", "name": "ВИМ Ликвидность", "tag": "резерв", "reason": "до цели", "need_rub": 2000.0}
    ])
    page = client.get("/")
    assert page.status_code == 200
    assert context["budget_warning"] == "Не удалось проверить доступную сумму."
    assert context["bond_pick"]["rows"] == []
    assert context["target_buys"] == []

    # 3. При известном курсе расход считается по курсу
    monkeypatch.setattr(moex_client, "cached_fx_rate", lambda c: 90.0 if c == "USD" else None)
    inp_fx = bond_picker.money_inputs(date.fromisoformat(DAY), db.get_portfolio(account_id="A"), acc, account_id="A", allow_net=False)
    assert inp_fx["unknown_purchases"] is False
    assert inp_fx["purchases_rub"] == pytest.approx(expected + 1 * 1.0 * 1000.0 * 90.0 * (1 + bond_picker.COMMISSION))


def test_d05_trade_failure_returns_failed_status_and_retry_recovers(client, monkeypatch):
    idea_id = db.save_idea(
        "SBER", "Купить Сбер", None, None, "test",
        source_type="market_idea", isin="RU0009029540", secid="SBER", sec_type="stock", entry_price=300.0,
    )
    calls = {"n": 0}

    def flaky_open(iid, qty=None, price=None, advised=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db busy")
        return 77

    monkeypatch.setattr(trades, "open_from_idea", flaky_open)
    resp = client.post(f"/api/ideas/{idea_id}/decision", json={"decision": "accepted", "quantity": 3})
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["trade_status"] == "failed"
    assert data["trade_retry_idea_id"] == idea_id
    assert data["trade_quantity"] == 3.0
    assert db.get_idea(idea_id)["user_decision"] == "accepted"

    retry_resp = client.post(f"/api/ideas/{idea_id}/retry-trade", json={"quantity": 3})
    assert retry_resp.status_code == 200
    rdata = retry_resp.json()
    assert rdata["ok"] is True and rdata["trade_id"] == 77 and rdata["trade_status"] == "created"
    assert calls["n"] == 2

    # Симметричный сбой и повтор для decline_by_idea
    idea2 = db.save_idea(
        "GAZP", "Купить Газпром", None, None, "test",
        source_type="market_idea", isin="RU0007661625", secid="GAZP", sec_type="stock", entry_price=150.0,
    )
    d_calls = {"n": 0}

    def flaky_decline(iid):
        d_calls["n"] += 1
        if d_calls["n"] == 1:
            raise RuntimeError("boom")
        return True

    monkeypatch.setattr(trades, "decline_by_idea", flaky_decline)
    r_dec = client.post(f"/api/ideas/{idea2}/decision", json={"decision": "rejected"})
    assert r_dec.status_code == 200 and r_dec.json()["trade_status"] == "failed"
    r_ret = client.post(f"/api/ideas/{idea2}/retry-trade", json={})
    assert r_ret.status_code == 200 and r_ret.json()["trade_status"] == "declined"


@pytest.fixture
def decision_clock(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            fixed = datetime.fromisoformat(f"{DAY}T11:00:00+00:00")
            return fixed.astimezone(tz) if tz else fixed.replace(tzinfo=None)
    monkeypatch.setattr(app, "datetime", Clock)


def test_d06_alert_expires_just_after_fourteen_days():
    created = datetime(2026, 12, 14, 10, tzinfo=timezone.utc)
    idea = {"source_type": "portfolio_alert", "created_at": created.isoformat()}
    boundary = created + timedelta(days=14)
    assert app._idea_stale_reason(idea, now_utc=boundary) is None
    assert app._idea_stale_reason(idea, now_utc=boundary + timedelta(seconds=1))


def test_d06_signal_sale_marks_estimated_fifo_and_reconciles_from_report(client, monkeypatch, decision_clock):
    # db.open_trade и record_decision берут время из db._now, поле opened_at в словаре не читается.
    monkeypatch.setattr(db, "_now", lambda: "2026-12-01T10:00:00+00:00")
    # Две открытые сделки по одному ISIN на разных датах (5 + 5 = 10 шт.)
    t1 = db.open_trade({
        "account_id": "A", "isin": BOND["isin"], "secid": BOND["secid"], "sec_type": "bond",
        "name": BOND["name"], "direction": 1, "entry_price": 99.0, "last_price": 101.0,
        "quantity": 5, "amount_rub": 4950.0, "basis": "manual", "opened_at": "2026-12-01T10:00:00+00:00",
    })
    monkeypatch.setattr(db, "_now", lambda: "2026-12-05T10:00:00+00:00")
    t2 = db.open_trade({
        "account_id": "A", "isin": BOND["isin"], "secid": BOND["secid"], "sec_type": "bond",
        "name": BOND["name"], "direction": 1, "entry_price": 100.0, "last_price": 101.0,
        "quantity": 5, "amount_rub": 5000.0, "basis": "manual", "opened_at": "2026-12-05T10:00:00+00:00",
    })
    monkeypatch.setattr(db, "_now", lambda: f"{DAY}T10:00:00+00:00")
    idea_part = db.save_idea(
        BOND["isin"], "Сократить позицию", None, None, "test",
        source_type="portfolio_alert", isin=BOND["isin"], secid=BOND["secid"], sec_type="bond",
    )
    res1 = client.post(
        f"/api/ideas/{idea_part}/decision",
        json={"decision": "accepted", "sold_confirmed": True, "account_id": "A", "quantity": 7},
    )
    assert res1.status_code == 200
    tr1 = db.get_trade(t1)
    tr2 = db.get_trade(t2)
    assert tr1["status"] == "closed" and tr1["exit_basis"] == "assumed" and tr1["exit_price_src"] == "estimated"
    assert tr2["status"] == "open" and tr2["quantity"] == 3 and "оценка до отчёта" in (tr2["note"] or "")
    split_closed = [
        t for t in db.get_trades(account_id="A")
        if t["id"] not in (t1, t2) and t["status"] == "closed" and t["quantity"] == 2
    ]
    assert len(split_closed) == 1
    t_split = split_closed[0]["id"]
    assert split_closed[0]["exit_basis"] == "assumed" and split_closed[0]["exit_price_src"] == "estimated"

    # Ранний отчёт (в тот же день) без сделки продажи при нулевом остатке не блокирует будущую переоценку
    before_early = {"account_id": "A", "report_date": "2026-12-10", "holdings": {BOND["isin"]: 10.0}, "isin_by_secid": {}}
    early_report = {
        "account_id": "A", "account_type": "broker", "report_date": DAY,
        "items": [dict(BOND, quantity=3, value_rub=3000.0)], "trades": [],
    }
    assumed.reconcile(before_early, early_report, account_id="A", resolve=lambda s: BOND["isin"])
    assert db.get_trade(t1)["exit_basis"] == "assumed"
    assert db.get_trade(t_split)["exit_basis"] == "assumed"

    # Отчёт с частичной продажей 7 шт. по 98.5 при остатке 3 шт. (now_pos > 0) переоценивает оба закрытых куска (5 и 2)
    report_part = {
        "account_id": "A", "account_type": "broker", "report_date": "2026-12-15",
        "items": [dict(BOND, quantity=3, value_rub=2955.0)],
        "trades": [{"isin": BOND["isin"], "kind": "sell", "qty": 7, "price": 98.5, "date": DAY}],
    }
    assumed.reconcile(before_early, report_part, account_id="A", resolve=lambda s: BOND["isin"])
    assert db.get_trade(t1)["exit_basis"] == "confirmed" and db.get_trade(t1)["exit_price"] == 98.5
    assert db.get_trade(t_split)["exit_basis"] == "confirmed" and db.get_trade(t_split)["exit_price"] == 98.5
    assert db.get_trade(t2)["status"] == "open" and db.get_trade(t2)["quantity"] == 3

    # Полная продажа остатка (3 шт.)
    monkeypatch.setattr(db, "_now", lambda: "2026-12-16T10:00:00+00:00")
    idea_full = db.save_idea(
        BOND["isin"], "Продать всё", None, None, "test",
        source_type="portfolio_alert", isin=BOND["isin"], secid=BOND["secid"], sec_type="bond",
    )
    res2 = client.post(
        f"/api/ideas/{idea_full}/decision",
        json={"decision": "accepted", "sold_confirmed": True, "account_id": "A"},
    )
    assert res2.status_code == 200
    tr2_closed = db.get_trade(t2)
    assert tr2_closed["status"] == "closed" and tr2_closed["exit_price_src"] == "estimated"
    assert trades.view(tr2_closed)["exit_price_estimated"] is True
    assert "оценка до отчёта" in client.get("/").text

    # Сверка остатка с отчётом ВТБ
    before = {"account_id": "A", "report_date": "2026-12-15", "holdings": {BOND["isin"]: 3.0}, "isin_by_secid": {}}
    report = {
        "account_id": "A", "account_type": "broker", "report_date": "2026-12-16",
        "items": [], "trades": [
            {"isin": BOND["isin"], "kind": "sell", "qty": 3, "price": 99.2, "date": "2026-12-16"},
        ],
    }
    assumed.reconcile(before, report, account_id="A", resolve=lambda s: BOND["isin"])
    tr2_after = db.get_trade(t2)
    assert tr2_after["exit_basis"] == "confirmed"
    assert tr2_after["exit_price_src"] == "report"
    assert tr2_after["exit_price"] == 99.2

    # Ручной ввод цены продажи пользователем остаётся заблокированным от перезаписи отчётом
    t_manual = db.open_trade({
        "account_id": "A", "isin": BOND["isin"], "secid": BOND["secid"], "sec_type": "bond",
        "name": BOND["name"], "direction": 1, "entry_price": 100.0, "last_price": 101.0,
        "quantity": 2, "amount_rub": 2000.0, "basis": "manual", "opened_at": "2026-12-06T10:00:00+00:00",
    })
    trades.close(t_manual)
    trades.set_exit(t_manual, 102.5)
    assert db.get_trade(t_manual)["exit_basis"] == "manual"
    assumed.reconcile(before, report, account_id="A", resolve=lambda s: BOND["isin"])
    t_manual_after = db.get_trade(t_manual)
    assert t_manual_after["exit_basis"] == "manual" and t_manual_after["exit_price"] == 102.5


def test_g06_fns_error_uses_fallback_and_distinguishes_empty_and_stale(client, monkeypatch):
    db.save_bond_card("F1", "RU_FNS_1", {"EMITTER_ID": "E_FNS"})
    with closing(sqlite3.connect(db.raw_news_path())) as c, c:
        c.execute("CREATE TABLE IF NOT EXISTS issuer_inn (code TEXT PRIMARY KEY, inn TEXT, checked_at TEXT)")
        c.execute("INSERT OR REPLACE INTO issuer_inn (code, inn, checked_at) VALUES (?, ?, '2026-11-24')", ("RU_FNS_1", "7700111222"))
    db.upsert_fns_debts([{"inn": "7700111222", "debt_rub": 2_000_000.0, "as_of": "2026-12-01"}])

    t1 = fns_debt.tainted_issuers(today=date(2026, 12, 14))
    assert t1["status"] == "ok" and "7700111222" in t1["inns"]

    # Сбой SQLite при чтении -> не притворяется «чистым», сохраняет прежние метки и даёт предупреждение
    def boom(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as m:
        m.setattr(db, "get_fns_debts", boom)
        default_risk.invalidate_tainted_cache()
        t_err = fns_debt.tainted_issuers(today=date(2026, 12, 14))
        assert t_err["status"] == "error" and t_err["used_fallback"] is True
        assert "7700111222" in t_err["inns"]

        dr_err = default_risk.tainted_issuers(date(2026, 12, 14))
        assert dr_err["fns_status"] == "error" and "ошибка чтения БД" in (dr_err["fns_warning"] or "")
        assert "проверка недоступна" in (fns_debt.dossier_line({"isin": "RU_FNS_1"}) or "")

        db.save_bond_picks([dict(
            BOND, account_id="A", run_id="g06", price_limit=100.0, quantity=5,
            kind="pick", status="shown", cost_rub=5000.0, rating="AA", yield_pct=18.0,
            free_rub=10000.0, details={"kind": "corp"},
        )])
        assert "Проверка ФНС не выполнена" in client.get("/").text

    # Чистая пустая выгрузка с last_checked != ошибка БД
    fns_debt.clear_tainted_cache()
    default_risk.invalidate_tainted_cache()
    with db.get_conn() as conn:
        conn.execute("DELETE FROM fns_debts")
        conn.commit()
    db.set_state(fns_debt.STATE_KEY, {"last_checked": "2026-12-14"})
    st_ok_empty = fns_debt.source_status(today=date(2026, 12, 14))
    assert st_ok_empty["status"] == "ok" and st_ok_empty["rows"] == 0

    # Устаревший срез (>135 дней)
    db.upsert_fns_debts([{"inn": "7700111222", "debt_rub": 2_000_000.0, "as_of": "2026-06-01"}])
    default_risk.invalidate_tainted_cache()
    dr_stale = default_risk.tainted_issuers(date(2026, 12, 14))
    assert dr_stale["fns_status"] == "stale" and "устарели" in (dr_stale["fns_warning"] or "")
    line = fns_debt.dossier_line({"isin": "RU_FNS_1", "emitter_id": "E_FNS"}, today=date(2026, 12, 14))
    assert line and "устарели" in line


def test_n07_dossier_and_risk_show_rating_age_and_revoked(client):
    today = date(2026, 12, 14)
    old_ts = (today - timedelta(days=90)).isoformat() + "T10:00:00+00:00"
    with db.get_conn() as conn:
        conn.execute(
            "INSERT INTO bond_ratings (isin, rating, details, updated_at) VALUES (?, ?, ?, ?)",
            (BOND["isin"], "A+", "АКРА A+", old_ts),
        )
        conn.execute(
            "INSERT INTO bond_rating_observations (isin, observed_at, status) VALUES (?, ?, ?)",
            ("RU_REVOKED", "2026-12-01T10:00:00+00:00", "revoked"),
        )
        conn.commit()

    sv_stale = dossier.structured_view(BOND, today=today)
    assert sv_stale["rating"] == "A+"
    assert sv_stale["rating_updated_at"] == (today - timedelta(days=90)).isoformat()
    assert sv_stale["rating_age_days"] == 90
    assert sv_stale["rating_status"] == "stale"
    assert any("нет свежего" in line for line in sv_stale["lines"])

    sv_rev = dossier.structured_view({"isin": "RU_REVOKED", "sec_type": "bond", "name": "Отозванная"}, today=today)
    assert sv_rev["rating"] is None and sv_rev["rating_status"] == "revoked"
    assert any("отозван" in line for line in sv_rev["lines"])

    sv_none = dossier.structured_view({"isin": "RU_UNRATED", "sec_type": "bond", "name": "БезРейт"}, today=today)
    assert sv_none["rating_status"] == "none"

    rev_item = {"isin": "RU_REVOKED", "sec_type": "bond", "name": "Отозванная", "value_rub": 5000.0}
    ov = risk.overview(
        [BOND, rev_item], lambda x: float(x["value_rub"]), db.get_ratings(),
        today=today, revoked_isins=db.get_revoked_rating_isins(),
    )
    assert ov and any(r["title"] == "Устаревшие рейтинги" for r in ov["rows"])
    rev_row = next((r for r in ov["rows"] if r["title"] == "Рейтинг отозван"), None)
    assert rev_row and rev_row["level"] == "bad"


def test_r06_internal_health_access_ok_and_render_failure(client, monkeypatch):
    ok_resp = client.get("/internal/health")
    assert ok_resp.status_code == 200
    assert ok_resp.json() == {"ok": True, "db": "ok", "render": "ok"}

    fwd_resp = client.get("/internal/health", headers={"X-Forwarded-For": "1.2.3.4"})
    assert fwd_resp.status_code == 403

    monkeypatch.setattr(app, "_render_index", lambda req: (_ for _ in ()).throw(RuntimeError("template boom")))
    fail_resp = client.get("/internal/health")
    assert fail_resp.status_code == 503
    assert fail_resp.json() == {"ok": False, "stage": "render", "error": "RuntimeError"}


@pytest.mark.parametrize('bad_date, bad_qty', [('2026-12-11', 10), (DAY, 1), ('2026-12-18', 10)])
def test_d06_no_exit_price_from_wrong_day_or_incomplete_fill(client, monkeypatch, bad_date, bad_qty, decision_clock):
    monkeypatch.setattr(db, '_now', lambda: '2026-12-01T10:00:00+00:00')
    tid = db.open_trade(dict(BOND, account_id='A', basis='manual', direction=1,
                             amount_rub=10000, entry_price=100))
    monkeypatch.setattr(db, '_now', lambda: f'{DAY}T10:00:00+00:00')
    idea = db.save_idea(BOND['isin'], 'Продать всё', None, None, 'test', source_type='portfolio_alert',
                        isin=BOND['isin'], secid=BOND['secid'], sec_type='bond')
    assert client.post(f'/api/ideas/{idea}/decision', json={
        'decision':'accepted', 'sold_confirmed':True, 'account_id':'A'}).status_code == 200
    before = dict(account_id='A', report_date='2026-12-10', holdings={BOND['isin']:10}, isin_by_secid={})
    sale = dict(isin=BOND['isin'], kind='sell', qty=bad_qty, price=81, date=bad_date)
    report = dict(account_id='A', account_type='broker', report_date='2026-12-15', items=[], trades=[sale])
    assumed.reconcile(before, report, account_id='A', resolve=lambda _: BOND['isin'])
    trade = db.get_trade(tid)
    assert trade['exit_basis'] == 'assumed' and trade['exit_price_src'] == 'estimated'
    report['trades'] = [dict(sale, date=DAY, qty=4, price=99), dict(sale, date=DAY, qty=6, price=100)]
    assumed.reconcile(before, report, account_id='A', resolve=lambda _: BOND['isin'])
    trade = db.get_trade(tid)
    assert trade['exit_basis'] == 'confirmed' and trade['exit_price'] == pytest.approx(99.6)


def test_d06_only_full_exit_consumes_report_sale(monkeypatch):
    sale = dict(isin=BOND["isin"], kind="sell", qty=5, price=91, date=DAY)
    state = dict(after={}, before={BOND["isin"]: 5}, report=dict(trades=[sale]),
                 r_day=DAY, used={}, isin_now={}, isin_of=lambda t: BOND["isin"])
    record = dict(BOND, basis="manual", direction=1, status="closed", exit_basis="assumed",
                  exit_price_src="estimated", opened_at="2026-12-01", closed_at=DAY)
    saved = {}
    monkeypatch.setattr(assumed, "_save", lambda t, **kw: saved.update(kw))
    assert not assumed._check_exit(record, state)
    assert not state["used"]
    assumed._check_exit(dict(record, quantity=5), state)
    assert saved["exit_price"] == 91 and state["used"] == {0: 5}
    state["used"].clear()
    sale["qty"] = 10
    assumed._check_exit(dict(record, status="open", exit_basis=None, closed_at=None), state)
    assert saved["exit_price_src"] == "report" and state["used"] == {0: 10}
