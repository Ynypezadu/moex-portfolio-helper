"""Регрессии простоя 15/45/90 дней, повтора упавшей сверки и блокировки устаревших сигналов.

Только синтетические данные и временная БД из conftest.py, без сети, .env и боевых данных.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook

import assumed
import bond_picker
import db
import ldv
import trades

_real_read_bytes = Path.read_bytes


def _read_bytes(path: Path) -> bytes:
    if path == Path(__file__).parent / "static" / "favicon.svg" and not path.exists():
        return b"<svg/>"
    return _real_read_bytes(path)


with patch("dotenv.load_dotenv", return_value=False), patch.object(Path, "read_bytes", _read_bytes):
    import app as web


BS_ACC = "LAB-BS-1"
IIS_ACC = "LAB-IIS-1"
D0 = date(2026, 3, 3)
D0_UTC = datetime(2026, 3, 3, 10, 0, tzinfo=timezone.utc)
HEADERS = {"X-Requested-With": "XMLHttpRequest"}
MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _workbook(
    account: str = BS_ACC,
    report_day: date = D0,
    *,
    period_from: date | None = None,
    iis: bool = False,
    cash: float = 10_000.0,
    items: list[tuple[str, str, float, float]] = (),
    deals: list[tuple[str, str, str, float, float, str]] = (),
    deposits: list[tuple[float, str]] = (),
) -> bytes:
    """Синтетический отчёт ВТБ .xlsx. items=(isin, name, qty, price_pct); deals=(dd.mm.yyyy, isin, kind_ru, qty, price, deal_no)."""
    wb = Workbook()
    ws = wb.active
    ws.title = "brokerage_report"
    p_from = (period_from or report_day.replace(day=1)).strftime("%d.%m.%Y")
    p_to = report_day.strftime("%d.%m.%Y")
    suffix = " (на ведение ИИС)" if iis else ""
    ws.append([None, f"Отчет Банка ВТБ (ПАО) за период с {p_from} по {p_to}{suffix}"])
    ws.append([None, "Клиент:", "ЛАБ-КЛИЕНТ"])
    ws.append([None, "№ и дата Соглашения", account])
    ws.append([
        None,
        "Договор на ведение индивидуального инвестиционного счета"
        if iis
        else "о предоставлении услуг на финансовых рынках",
        "12.04.2025",
    ])
    ws.append([None, "№ субсчета:", account])
    if deposits:
        ws.append([None, "Движение денежных средств"])
        for amount, comment in deposits:
            ws.append([p_to, amount, "RUR", comment])
    ws.append([None, "Отчёт об остатках денежных средств"])
    ws.append([None, "Валюта", "Входящий остаток денежных средств", None, None, "Исходящий остаток денежных средств"])
    ws.append([
        None, None, "Основной рынок", "Срочный рынок", "Внебирж. рынок", "Итого",
        "Основной рынок", "Срочный рынок", "Внебирж. рынок", "Итого",
    ])
    ws.append([None, "RUR", cash, 0, 0, cash, cash, 0, 0, cash])
    ws.append([None, "Сумма денежных средств (в рублях РФ по Курсу)", cash, 0, 0, cash, cash, 0, 0, cash])
    total_sec = sum(qty * price * 10.0 for _, _, qty, price in items)
    ws.append([None, "ОЦЕНКА активов по Курсу", cash + total_sec])
    ws.append([None, "Отчёт об остатках ценных бумаг"])
    ws.append([
        None, "Наименование ценной бумаги, № гос. регистрации, ISIN", "Площадка",
        "Входящий остаток (шт)", "Изменение за период", "Исходящий остаток (шт)",
        "Плановый исходящий остаток (шт)", "Валюта", "Цена закрытия на конец периода",
        "НКД", "Оценка исходящего остатка (руб.)",
    ])
    if items:
        ws.append([None, "ОБЛИГАЦИЯ"])
        for isin, name, qty, price in items:
            ws.append([
                None, f"{name}, 4B02-01, {isin}", "Фондовый рынок ПАО «Московская биржа»",
                qty, 0, qty, qty, "RUR", price, 0, qty * price * 10.0,
            ])
    if deals:
        ws.append(["Дата сделки", "Бумага", "Вид сделки", "Количество", "Цена", "№ сделки"])
        for d_str, isin, kind_ru, qty, price, deal_no in deals:
            ws.append([d_str, f"ЛабБумага, 4B02-01, {isin}", kind_ru, qty, price, deal_no])
    out = BytesIO()
    wb.save(out)
    return out.getvalue()


def _seed_account(acc_id: str, acc_type: str = "broker", rep_date: date = D0, cash: float = 10_000.0) -> None:
    db.upsert_account({
        "account_id": acc_id,
        "account_type": acc_type,
        "cash_rub": cash,
        "cash_rub_only": cash,
        "report_date": rep_date.isoformat(),
    })
    if acc_type == "broker":
        db.set_state("account", {"account_id": acc_id, "report_date": rep_date.isoformat(), "cash_rub": cash})


def _bond_item(isin: str, qty: float, price: float = 100.0, name: str = "ЛабОблиг") -> dict[str, Any]:
    return {
        "isin": isin, "secid": isin, "name": name, "sec_type": "bond",
        "quantity": qty, "currency": "RUB", "nominal": 1000.0,
        "report_price": price, "value_rub": qty * price * 10.0,
    }


def _insert_trade(
    acc_id: str,
    isin: str,
    *,
    basis: str = "assumed",
    status: str = "open",
    qty: float = 5.0,
    advised_qty: float = 5.0,
    base_qty: float = 0.0,
    entry_price: float = 100.0,
    opened_at: str = D0_UTC.isoformat(),
    closed_at: str | None = None,
    exit_basis: str | None = None,
    exit_price: float | None = None,
    exit_price_src: str | None = None,
) -> int:
    with db.get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO user_trades (
                account_id, isin, secid, sec_type, name, direction, entry_price,
                opened_at, status, quantity, amount_rub, basis, base_qty, advised_qty,
                closed_at, exit_basis, exit_price, exit_price_src
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                acc_id, isin, isin, "bond", isin, 1, entry_price,
                opened_at, status, qty, qty * entry_price * 10.0, basis, base_qty, advised_qty,
                closed_at, exit_basis, exit_price, exit_price_src,
            ),
        )
        conn.commit()
        return int(cur.lastrowid)


def _insert_pick(
    acc_id: str,
    isin: str,
    *,
    kind: str = "pick",
    status: str = "bought",
    qty: float = 5.0,
    bought_qty: float | None = 5.0,
    price: float = 100.0,
    created_at: str = D0_UTC.isoformat(),
    bought_at: str | None = D0_UTC.isoformat(),
    details: dict[str, Any] | None = None,
) -> int:
    import json
    with db.get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO bond_picks (
                account_id, run_id, created_at, kind, isin, secid, name,
                quantity, price_limit, cost_rub, yield_pct, free_rub, text,
                details, status, bought_qty, bought_price, bought_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                acc_id, "r-lab", created_at, kind, isin, isin, isin,
                int(qty), price, qty * price * 10.0, 15.0, 50_000.0, "",
                json.dumps(details or {"basis": "assumed"}), status,
                bought_qty, price if bought_qty is not None else None,
                bought_at if status in ("bought", "sold") else None,
            ),
        )
        conn.commit()
        return int(cur.lastrowid)


@pytest.fixture
def lab_client(monkeypatch, tmp_path):
    monkeypatch.setattr(web, "BASE_DIR", tmp_path)
    monkeypatch.setattr(web, "DASHBOARD_PASSWORD", "")
    monkeypatch.setattr(web, "auth_dependency", lambda request: None)
    monkeypatch.setattr(web, "_start_report_recalc", lambda: ("lab-recalc", "running"))
    monkeypatch.setattr(assumed, "_network_isin", lambda code: None)
    monkeypatch.setattr(trades, "_live_price", lambda item: None)
    monkeypatch.setattr(trades, "get_index_value", lambda name: 100.0)
    monkeypatch.setattr(web.pit_store, "log_decision", lambda *a, **kw: None)
    client = TestClient(web.app, raise_server_exceptions=False)
    yield client
    assert list(tmp_path.glob("upload_*.xlsx")) == []


def _post_reports(client: TestClient, *payloads: bytes):
    return client.post(
        "/api/upload-report",
        headers=HEADERS,
        files=[("files", (f"rep-{i}.xlsx", data, MIME)) for i, data in enumerate(payloads)],
        data={"confirm_empty": "false"},
    )


# ---------------------------------------------------------------------------
# 1. Простой 15 / 45 / 90 дней: отметки «Купил» по облигациям и сделки
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("days", [15, 45, 90])
def test_bond_pick_bought_resolves_after_15_45_90_days_without_hang_or_double_deduct(days: int):
    _seed_account(BS_ACC, "broker", D0)
    db.save_portfolio([_bond_item("RU000A100000", 10.0)], account_id=BS_ACC)
    gen0 = db.get_account_portfolio_generation(BS_ACC)
    # 1) Подтверждённая полностью (5 из 5)
    p_full = _insert_pick(BS_ACC, "RU000A100007", details={"basis": "assumed", "added_generation": gen0, "added_account": BS_ACC})
    # 2) Частично исполненная (3 из 5)
    p_part = _insert_pick(BS_ACC, "RU000A100020", details={"basis": "assumed", "added_generation": gen0, "added_account": BS_ACC})
    # 3) Отсутствует в покрывающем отчёте -> not_seen, история сохранена
    p_miss = _insert_pick(BS_ACC, "RU000A100013", details={"basis": "assumed", "added_generation": gen0, "added_account": BS_ACC})
    # 4) Ручная отметка (manual), которой уже нет в отчёте -> цифры сохраняются, checked_report ставится
    p_man = _insert_pick(BS_ACC, "RU000A100010", details={"basis": "manual"})
    # 5) Старая невыбранная строка shown -> на 45/90 дн. не должна придумывать покупку
    p_old_shown = _insert_pick(BS_ACC, "RU000A100023", status="shown", bought_qty=None, bought_at=None, details={"kind": "corp"})

    # Имитируем нажатие «Купил» в портфеле (#bp) до нового отчёта
    db.add_bought_bond({"isin": "RU000A100007", "secid": "RU000A100007", "name": "Full", "price": 100.0}, 5, account_id=BS_ACC)
    db.add_bought_bond({"isin": "RU000A100020", "secid": "RU000A100020", "name": "Part", "price": 100.0}, 5, account_id=BS_ACC)
    db.add_bought_bond({"isin": "RU000A100013", "secid": "RU000A100013", "name": "Miss", "price": 100.0}, 5, account_id=BS_ACC)

    ret_day = D0 + timedelta(days=days)
    ret_now = D0_UTC + timedelta(days=days)
    assert assumed.site_view(now=ret_now)["waiting"] == 3

    before = assumed.begin_upload(today=ret_day, account_id=BS_ACC, account_type="broker")
    new_items = [
        _bond_item("RU000A100000", 10.0),
        _bond_item("RU000A100007", 5.0),
        _bond_item("RU000A100020", 3.0),
        _bond_item("RU000A100023", 4.0),
    ]
    db.save_portfolio(new_items, account_id=BS_ACC)
    report = {
        "account_id": BS_ACC,
        "report_date": ret_day.isoformat(),
        "period_from": D0.isoformat(),
        "items": new_items,
        "trades": [
            {"isin": "RU000A100007", "kind": "buy", "qty": 5.0, "price": 98.5, "date": (D0 + timedelta(days=1)).isoformat()},
        ],
    }
    assumed.reconcile(before, report, resolve=lambda _: None, today=ret_day, account_id=BS_ACC)

    picks = {p["id"]: p for p in db.get_bond_picks(account_id=BS_ACC)}
    assert picks[p_full]["status"] == "bought" and picks[p_full]["details"]["basis"] == "confirmed"
    assert picks[p_full]["bought_qty"] == 5.0 and picks[p_full]["bought_price"] == 98.5
    assert picks[p_full]["details"]["checked_report"] == ret_day.isoformat()

    assert picks[p_part]["status"] == "bought" and picks[p_part]["details"]["basis"] == "confirmed"
    assert picks[p_part]["bought_qty"] == 3.0 and picks[p_part]["details"]["checked_report"] == ret_day.isoformat()

    assert picks[p_miss]["status"] == "cancelled" and picks[p_miss]["details"]["basis"] == "not_seen"
    assert picks[p_miss]["bought_qty"] == 5.0 and picks[p_miss]["bought_price"] == 100.0  # история не удалена
    assert picks[p_miss]["details"]["checked_report"] == ret_day.isoformat()

    assert picks[p_man]["status"] == "bought" and picks[p_man]["details"]["basis"] == "manual"
    assert picks[p_man]["bought_qty"] == 5.0 and picks[p_man]["details"]["checked_report"] == ret_day.isoformat()

    if days <= assumed.PICK_LOOKBACK_DAYS:
        assert picks[p_old_shown]["status"] == "bought"
    else:
        assert picks[p_old_shown]["status"] == "shown"

    sv = assumed.site_view(now=ret_now)
    assert sv["waiting"] == 0 and not sv["nag"]
    # Без повторного списания после сверки
    assert bond_picker.bought_since_report(ret_day.isoformat(), account_id=BS_ACC) == 0.0

    # Повторная сверка тем же отчётом идемпотентна
    before2 = assumed.snapshot(account_id=BS_ACC, account_type="broker")
    assumed.reconcile(before2, report, resolve=lambda _: None, today=ret_day, account_id=BS_ACC)
    picks2 = {p["id"]: p for p in db.get_bond_picks(account_id=BS_ACC)}
    assert picks2[p_full]["bought_qty"] == 5.0 and picks2[p_part]["bought_qty"] == 3.0
    assert picks2[p_miss]["status"] == "cancelled"


@pytest.mark.parametrize("days", [45, 90])
def test_uncovered_report_gap_marks_honest_unclear_without_fabricating(days: int):
    """После простоя 45/90 дн. короткий отчёт с разрывом (period_from позже даты сигнала/отметки) даёт честный unclear."""
    _seed_account(BS_ACC, "broker", D0)
    db.save_portfolio([_bond_item("RU000A100000", 10.0)], account_id=BS_ACC)
    t_gap = _insert_trade(BS_ACC, "RU000A100025", basis="assumed", status="open", qty=5.0, advised_qty=5.0)
    p_gap = _insert_pick(BS_ACC, "RU000A100021", details={"basis": "assumed"})

    ret_day = D0 + timedelta(days=days)
    gap_from = ret_day - timedelta(days=14)
    before = assumed.begin_upload(today=ret_day, account_id=BS_ACC, account_type="broker")
    report = {
        "account_id": BS_ACC,
        "report_date": ret_day.isoformat(),
        "period_from": gap_from.isoformat(),
        "items": [_bond_item("RU000A100000", 10.0)],
        "trades": [],
    }
    assumed.reconcile(before, report, resolve=lambda _: None, today=ret_day, account_id=BS_ACC)

    tr = db.get_trade(t_gap)
    assert tr["basis"] == "unclear" and tr["status"] == "closed"
    assert gap_from.isoformat() in (tr["note"] or "")
    pk = db.get_bond_pick(p_gap)
    import json
    pk_det = json.loads(pk["details"])
    assert pk["status"] == "cancelled" and pk_det["basis"] == "unclear"
    assert pk_det["checked_report"] == ret_day.isoformat()
    assert pk["bought_qty"] == 5.0  # история сохранена
    assert assumed.site_view(now=D0_UTC + timedelta(days=days))["waiting"] == 0


@pytest.mark.parametrize("days", [45, 90])
def test_late_not_seen_and_topup_require_dated_evidence_within_signal_window(days: int):
    """После 30 дней not_seen и докупка подтверждаются только при датированной сделке в окне 30 дн. этого счёта."""
    _seed_account(BS_ACC, "broker", D0)
    db.save_portfolio([_bond_item("RU000A100000", 10.0)], account_id=BS_ACC)
    t_ns_proof = _insert_trade(BS_ACC, "RU000A100016", basis="not_seen", status="closed", qty=5.0, advised_qty=5.0)
    t_ns_bare = _insert_trade(BS_ACC, "RU000A100014", basis="not_seen", status="closed", qty=5.0, advised_qty=5.0)
    t_ns_late = _insert_trade(BS_ACC, "RU000A100015", basis="not_seen", status="closed", qty=5.0, advised_qty=5.0)
    t_top_proof = _insert_trade(BS_ACC, "RU000A100027", basis="confirmed", status="open", qty=2.0, advised_qty=5.0, entry_price=100.0)
    t_top_bare = _insert_trade(BS_ACC, "RU000A100026", basis="confirmed", status="open", qty=2.0, advised_qty=5.0, entry_price=100.0)

    ret_day = D0 + timedelta(days=days)
    before = assumed.begin_upload(today=ret_day, account_id=BS_ACC, account_type="broker")
    items = [
        _bond_item("RU000A100000", 10.0),
        _bond_item("RU000A100016", 5.0),
        _bond_item("RU000A100014", 5.0),
        _bond_item("RU000A100015", 5.0),
        _bond_item("RU000A100027", 5.0),
        _bond_item("RU000A100026", 5.0),
    ]
    db.save_portfolio(items, account_id=BS_ACC)
    report = {
        "account_id": BS_ACC,
        "report_date": ret_day.isoformat(),
        "period_from": (D0 + timedelta(days=1)).isoformat(),
        "items": items,
        "trades": [
            {"isin": "RU000A100016", "kind": "buy", "qty": 5.0, "price": 99.0, "date": (D0 + timedelta(days=4)).isoformat()},
            {"isin": "RU000A100015", "kind": "buy", "qty": 5.0, "price": 99.0, "date": (D0 + timedelta(days=40)).isoformat()},
            {"isin": "RU000A100027", "kind": "buy", "qty": 3.0, "price": 105.0, "date": (D0 + timedelta(days=5)).isoformat()},
        ],
    }
    assumed.reconcile(before, report, resolve=lambda _: None, today=ret_day, account_id=BS_ACC)

    # С датированной сделкой в окне 30 дн. -> подтверждено
    tr_nsp = db.get_trade(t_ns_proof)
    assert tr_nsp["basis"] == "confirmed" and tr_nsp["status"] == "open" and tr_nsp["price_src"] == "report"
    # Без сделки (только остаток) и со сделкой вне окна (>30 дн.) -> не выдумываем
    assert db.get_trade(t_ns_bare)["basis"] == "not_seen"
    assert db.get_trade(t_ns_late)["basis"] == "not_seen"

    # Докупка с датированной сделкой в окне -> 2+3=5 со средней ценой 103.0; без сделки -> осталась 2
    tr_tpp = db.get_trade(t_top_proof)
    assert tr_tpp["quantity"] == 5.0 and tr_tpp["entry_price"] == pytest.approx(103.0) and tr_tpp["price_src"] == "report"
    assert db.get_trade(t_top_bare)["quantity"] == 2.0


@pytest.mark.parametrize("days", [15, 45, 90])
def test_estimated_manual_exit_does_not_hang_on_partial_or_remaining_holding(days: int):
    """Закрытая по сигналу ручная сделка (estimated) не зависает в exit_basis=assumed после отсрочки."""
    _seed_account(BS_ACC, "broker", D0)
    db.save_portfolio([_bond_item("RU000A100004", 5.0), _bond_item("RU000A100005", 5.0)], account_id=BS_ACC)
    t_partial_deal = _insert_trade(
        BS_ACC, "RU000A100004", basis="manual", status="closed", qty=5.0,
        closed_at=D0_UTC.isoformat(), exit_basis="assumed", exit_price=101.0, exit_price_src="estimated",
    )
    t_still_held = _insert_trade(
        BS_ACC, "RU000A100005", basis="manual", status="closed", qty=5.0,
        closed_at=D0_UTC.isoformat(), exit_basis="assumed", exit_price=101.0, exit_price_src="estimated",
    )
    ret_day = D0 + timedelta(days=days)
    before = assumed.begin_upload(today=ret_day, account_id=BS_ACC, account_type="broker")
    db.save_portfolio([_bond_item("RU000A100005", 5.0)], account_id=BS_ACC)
    report = {
        "account_id": BS_ACC,
        "report_date": ret_day.isoformat(),
        "period_from": D0.isoformat(),
        "trades": [
            # Неполная продажа (2 из 5) при нулевом остатке -> не придумываем цену, но снимаем зависание в unclear
            {"isin": "RU000A100004", "kind": "sell", "qty": 2.0, "price": 95.0, "date": (D0 + timedelta(days=1)).isoformat()},
        ],
    }
    assumed.reconcile(before, report, resolve=lambda _: None, today=ret_day, account_id=BS_ACC)

    tr1 = db.get_trade(t_partial_deal)
    tr2 = db.get_trade(t_still_held)
    assert tr1["exit_basis"] == "unclear" and tr1["exit_price"] == 101.0 and tr1["status"] == "closed"
    assert tr2["exit_basis"] == "unclear" and tr2["exit_price"] == 101.0 and tr2["status"] == "closed"
    assert assumed.site_view(now=D0_UTC + timedelta(days=days))["waiting"] == 0


def test_account_isolation_and_old_closed_records_untouched():
    """Сверка БС на 90-й день не трогает ИИС-3 и старые закрытые записи."""
    _seed_account(BS_ACC, "broker", D0)
    _seed_account(IIS_ACC, "iis3", D0)
    db.save_portfolio([_bond_item("RU000A100022", 5.0)], account_id=BS_ACC)
    db.save_portfolio([_bond_item("RU000A100022", 5.0)], account_id=IIS_ACC)

    p_bs = _insert_pick(BS_ACC, "RU000A100022", details={"basis": "assumed"})
    p_iis = _insert_pick(IIS_ACC, "RU000A100022", details={"basis": "assumed"})
    t_iis = _insert_trade(IIS_ACC, "RU000A100022", basis="assumed", status="open", qty=5.0, advised_qty=5.0)
    t_closed_old = _insert_trade(
        BS_ACC, "RU000A100019", basis="manual", status="closed", qty=4.0,
        closed_at=D0_UTC.isoformat(), exit_basis="manual", exit_price=102.5, exit_price_src="manual",
    )
    closed_before = db.get_trade(t_closed_old)

    ret_day = D0 + timedelta(days=90)
    before_bs = assumed.begin_upload(today=ret_day, account_id=BS_ACC, account_type="broker")
    db.save_portfolio([], account_id=BS_ACC)
    assumed.reconcile(
        before_bs,
        {"account_id": BS_ACC, "report_date": ret_day.isoformat(), "period_from": D0.isoformat(), "items": [], "trades": []},
        resolve=lambda _: None,
        today=ret_day,
        account_id=BS_ACC,
    )

    # БС закрыт, ИИС-3 не затронут, старая закрытая запись БС не затронута
    assert db.get_bond_pick(p_bs)["status"] == "cancelled"
    assert db.get_bond_pick(p_iis)["status"] == "bought"
    assert db.get_trade(t_iis)["basis"] == "assumed" and db.get_trade(t_iis)["status"] == "open"
    assert db.get_trade(t_closed_old) == closed_before


def test_two_bought_picks_same_isin_partial_increase_no_hang():
    """Две отметки «Купил» по одному ISIN при прибавке только на одну не оставляют вторую зависшей."""
    _seed_account(BS_ACC, "broker", D0)
    db.save_portfolio([_bond_item("RU000A100000", 10.0)], account_id=BS_ACC)
    p1 = _insert_pick(BS_ACC, "RU000A100003", qty=5, bought_qty=5.0, details={"basis": "assumed"})
    p2 = _insert_pick(BS_ACC, "RU000A100003", qty=5, bought_qty=5.0, details={"basis": "assumed"})
    ret_day = D0 + timedelta(days=45)
    before = assumed.begin_upload(today=ret_day, account_id=BS_ACC, account_type="broker")
    items = [_bond_item("RU000A100000", 10.0), _bond_item("RU000A100003", 5.0)]
    db.save_portfolio(items, account_id=BS_ACC)
    assumed.reconcile(
        before,
        {"account_id": BS_ACC, "report_date": ret_day.isoformat(), "period_from": D0.isoformat(), "items": items, "trades": []},
        resolve=lambda _: None,
        today=ret_day,
        account_id=BS_ACC,
    )
    import json
    r1, r2 = db.get_bond_pick(p1), db.get_bond_pick(p2)
    assert r1["status"] == "bought" and json.loads(r1["details"])["basis"] == "confirmed"
    assert r2["status"] == "cancelled" and json.loads(r2["details"])["basis"] == "not_seen"
    assert assumed.site_view(now=D0_UTC + timedelta(days=45))["waiting"] == 0


# ---------------------------------------------------------------------------
# 2. Повтор идентичного отчёта после сбоя assumed.reconcile (без повторного импорта / удвоения)
# ---------------------------------------------------------------------------

def test_identical_report_retries_failed_reconcile_without_reimport_or_doubling(lab_client, monkeypatch):
    rep1 = _workbook(BS_ACC, D0, items=[("RU000A100000", "База", 10, 100)])
    assert _post_reports(lab_client, rep1).status_code == 200

    # Создаём две ожидающие записи: сделку и отметку «Купил» по облигации
    t_id = _insert_trade(BS_ACC, "RU000A100028", basis="assumed", status="open", qty=5.0, advised_qty=5.0)
    p_id = _insert_pick(BS_ACC, "RU000A100001", qty=5, bought_qty=5.0, details={"basis": "assumed"})

    d2 = D0 + timedelta(days=45)
    rep2 = _workbook(
        BS_ACC, d2, period_from=D0,
        items=[("RU000A100000", "База", 10, 100), ("RU000A100028", "Сделка", 5, 100), ("RU000A100001", "Облиг", 5, 100)],
        deals=[( (D0 + timedelta(days=1)).strftime("%d.%m.%Y"), "RU000A100028", "Покупка", 5, 99.5, "D-1")],
    )
    real_reconcile = assumed.reconcile

    def boom(*a, **kw):
        raise RuntimeError("синтетический сбой reconcile")

    monkeypatch.setattr(assumed, "reconcile", boom)
    r_fail = _post_reports(lab_client, rep2)
    assert r_fail.status_code == 200
    gen_after_import = db.get_account_portfolio_generation(BS_ACC)
    imports_count = len(db.get_report_imports(BS_ACC))
    snaps_count = len(db.get_account_snapshots(account_id=BS_ACC))
    ldv_before = ldv.load_state()
    assert db.get_state(assumed._pending_key(BS_ACC)) is not None
    assert db.get_trade(t_id)["basis"] == "assumed"

    # Ручная правка портфеля между попытками должна сохраниться при повторе тех же байтов
    db.sell_portfolio_bond("RU000A100000", 2, account_id=BS_ACC)

    # Повтор идентичного файла после восстановления reconcile
    monkeypatch.setattr(assumed, "reconcile", real_reconcile)
    r_retry = _post_reports(lab_client, rep2)
    assert r_retry.status_code == 200
    assert r_retry.json()["unchanged"] == [BS_ACC]
    assert r_retry.json()["checked"] >= 2
    assert db.get_account_portfolio_generation(BS_ACC) == gen_after_import
    assert len(db.get_report_imports(BS_ACC)) == imports_count
    assert len(db.get_account_snapshots(account_id=BS_ACC)) == snaps_count
    assert ldv.load_state() == ldv_before
    assert db.get_holdings(account_id=BS_ACC)["RU000A100000"] == 8.0
    assert db.get_state(assumed._pending_key(BS_ACC)) is None
    assert db.get_trade(t_id)["basis"] == "confirmed" and db.get_trade(t_id)["entry_price"] == 99.5
    import json
    pk = db.get_bond_pick(p_id)
    assert pk["status"] == "bought" and json.loads(pk["details"])["basis"] == "confirmed"

    # Третий повтор того же файла — чистый no-op (reconcile больше не вызывается)
    called = []
    monkeypatch.setattr(assumed, "reconcile", lambda *a, **kw: called.append(1) or {})
    r_noop = _post_reports(lab_client, rep2)
    assert r_noop.status_code == 200 and r_noop.json()["unchanged"] == [BS_ACC]
    assert called == []


def test_partial_crash_mid_reconcile_retry_does_not_double_bond_picks(lab_client, monkeypatch):
    """Сбой после сверки первой строки подбора: повтор идентичного отчёта не удваивает её и не отдаёт её штуки второй."""
    rep1 = _workbook(BS_ACC, D0, items=[("RU000A100000", "База", 10, 100)])
    assert _post_reports(lab_client, rep1).status_code == 200

    p1 = _insert_pick(BS_ACC, "RU000A100011", qty=5, bought_qty=5.0, details={"basis": "assumed"})
    p2 = _insert_pick(BS_ACC, "RU000A100011", status="shown", qty=5, bought_qty=None, bought_at=None, details={"kind": "corp"})
    p_other = _insert_pick(BS_ACC, "RU000A100012", qty=4, bought_qty=4.0, details={"basis": "assumed"})

    d2 = D0 + timedelta(days=15)
    rep2 = _workbook(
        BS_ACC, d2, period_from=D0,
        items=[("RU000A100000", "База", 10, 100), ("RU000A100011", "Мид1", 5, 100), ("RU000A100012", "Мид2", 4, 100)],
    )
    real_check = assumed._check_bond
    real_reconcile = assumed.reconcile

    def crash_after_first(before, report, **kwargs):
        after = db.get_holdings(account_id=BS_ACC)
        assumed._reconcile_trades(before, after, report, report.get("report_date"), lambda _: None, d2.isoformat())
        # Подтверждаем только p1, затем падаем до очистки pending
        real_check("RU000A100011", [p for p in db.get_bond_picks(account_id=BS_ACC) if p["isin"] == "RU000A100011"],
                   before, {i["isin"]: i["quantity"] for i in report["items"]}, report, report["report_date"], before["holdings"])
        raise RuntimeError("обрыв после первой бумаги")

    monkeypatch.setattr(assumed, "reconcile", crash_after_first)
    assert _post_reports(lab_client, rep2).status_code == 200
    assert db.get_bond_pick(p1)["status"] == "bought"
    assert db.get_state(assumed._pending_key(BS_ACC)) is not None

    # Повтор тем же файлом
    monkeypatch.setattr(assumed, "reconcile", real_reconcile)

    assert _post_reports(lab_client, rep2).status_code == 200
    import json
    assert db.get_state(assumed._pending_key(BS_ACC)) is None
    assert db.get_bond_pick(p1)["status"] == "bought" and json.loads(db.get_bond_pick(p1)["details"])["basis"] == "confirmed"
    # Вторая показанная строка по тому же ISIN НЕ получила те же 5 шт. повторно
    assert db.get_bond_pick(p2)["status"] == "shown"
    # Вторая бумага дошла до подтверждения
    assert db.get_bond_pick(p_other)["status"] == "bought" and json.loads(db.get_bond_pick(p_other)["details"])["basis"] == "confirmed"


def test_batch_retry_only_reconciles_failed_account(lab_client, monkeypatch):
    """В пакете БС + ИИС-3 повтор доводит только упавший счёт и не трогает уже сверенный."""
    bs1 = _workbook(BS_ACC, D0, items=[("RU000A100000", "База", 10, 100)])
    iis1 = _workbook(IIS_ACC, D0, iis=True, items=[("RU000A100009", "ИИС0", 5, 100)], deposits=[(2000, "Пополнение ИИС")])
    assert _post_reports(lab_client, bs1, iis1).status_code == 200

    p_bs = _insert_pick(BS_ACC, "RU000A100002", qty=3, bought_qty=3.0, details={"basis": "assumed"})
    p_iis = _insert_pick(IIS_ACC, "RU000A100008", qty=3, bought_qty=3.0, details={"basis": "assumed"})

    d2 = D0 + timedelta(days=45)
    bs2 = _workbook(BS_ACC, d2, period_from=D0, items=[("RU000A100000", "База", 10, 100), ("RU000A100002", "БС99", 3, 100)])
    iis2 = _workbook(IIS_ACC, d2, period_from=D0, iis=True,
                     items=[("RU000A100009", "ИИС0", 5, 100), ("RU000A100008", "ИИС99", 3, 100)],
                     deposits=[(2000, "Пополнение ИИС")])

    real_reconcile = assumed.reconcile

    def fail_bs_only(before, report, *, account_id=None, **kw):
        if account_id == BS_ACC:
            raise RuntimeError("сбой только на БС")
        return real_reconcile(before, report, account_id=account_id, **kw)

    monkeypatch.setattr(assumed, "reconcile", fail_bs_only)
    assert _post_reports(lab_client, bs2, iis2).status_code == 200
    assert db.get_state(assumed._pending_key(BS_ACC)) is not None
    assert db.get_state(assumed._pending_key(IIS_ACC)) is None
    iis_contribs_before = db.get_iis_contributions(account_id=IIS_ACC)

    called_accounts: list[str | None] = []

    def spy_reconcile(before, report, *, account_id=None, **kw):
        called_accounts.append(account_id)
        return real_reconcile(before, report, account_id=account_id, **kw)

    monkeypatch.setattr(assumed, "reconcile", spy_reconcile)
    r_retry = _post_reports(lab_client, bs2, iis2)
    assert r_retry.status_code == 200
    assert called_accounts == [BS_ACC]
    assert db.get_state(assumed._pending_key(BS_ACC)) is None
    assert db.get_iis_contributions(account_id=IIS_ACC) == iis_contribs_before
    import json
    assert json.loads(db.get_bond_pick(p_bs)["details"])["basis"] == "confirmed"
    assert json.loads(db.get_bond_pick(p_iis)["details"])["basis"] == "confirmed"


# ---------------------------------------------------------------------------
# 3. Устаревшие сигналы после отсутствия: не оставляем исполнимых старых карточек, не ломаем актуальные
# ---------------------------------------------------------------------------

def test_stale_cards_hidden_and_blocked_while_current_cards_stay_executable(lab_client):
    now = datetime.now(timezone.utc)
    today_msk = now.astimezone(web._MSK_TZ).date()

    _seed_account(BS_ACC, "broker", today_msk)
    db.save_portfolio([
        _bond_item("RU000A100024", 10.0, name="СтараяТревога"),
        _bond_item("RU000A100006", 10.0, name="СвежаяТревога"),
        {**_bond_item("RU000A100018", 10.0, name="СвежаяОферта"), "offer_date": (today_msk + timedelta(days=10)).isoformat()},
        {**_bond_item("RU000A100017", 10.0, name="ПрошлаяОферта"), "offer_date": (today_msk - timedelta(days=5)).isoformat()},
    ], account_id=BS_ACC)

    def set_age(idea_id: int, days_ago: int, *, tg_sent: int = 1, evaluated_at: str | None = None) -> None:
        ts = (now - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE sent_ideas SET created_at = ?, tg_sent = ?, evaluated_at = ? WHERE id = ?",
                (ts, tg_sent, evaluated_at, idea_id),
            )
            conn.commit()

    # Устаревшие карточки после отсутствия
    old_rally = db.save_idea("OLD_RALLY", "🟢 КУПИТЬ", "1 мес", "—", "ралли", source_type="market_idea",
                             entry_price=100.0, name="СтароеРалли", sec_type="stock", secid="OLD_RALLY",
                             signal_type="div_rally")
    set_age(old_rally, 1)  # внутридневной сигнал за прошлый день

    old_market_45 = db.save_idea("OLD_MKT45", "🟢 КУПИТЬ", "1 мес", "—", "идея", source_type="market_idea",
                                 entry_price=200.0, name="Идея45Дней", sec_type="stock", secid="OLD_MKT45")
    set_age(old_market_45, 45)

    old_weekly_90 = db.save_idea("OLD_WK90", "🟢 КУПИТЬ", "1 нед", "—", "тезис", source_type="market_idea",
                                 entry_price=300.0, name="Тезис90Дней", sec_type="stock", secid="OLD_WK90",
                                 signal_type="weekly_thesis")
    set_age(old_weekly_90, 90)

    expired_tg = db.save_idea("OLD_EXP2", "🟢 КУПИТЬ", "1 мес", "—", "просрочено", source_type="market_idea",
                              entry_price=150.0, name="ПросроченоТГ", sec_type="stock", secid="OLD_EXP2")
    set_age(expired_tg, 0, tg_sent=2)

    old_alert_45 = db.save_idea("RU000A100024", "🔴 Продать", "—", None, "старый риск", source_type="portfolio_alert",
                                isin="RU000A100024", name="СтараяТревога", sec_type="bond", signal_type="rating_downgrade")
    set_age(old_alert_45, 45)

    old_offer = db.save_idea("RU000A100017", "🔴 Продать до оферты", f"до {(today_msk - timedelta(days=5)).strftime('%d.%m')}",
                             None, "оферта прошла", source_type="portfolio_alert", isin="RU000A100017",
                             name="ПрошлаяОферта", sec_type="bond", signal_type="bond_offer")
    set_age(old_offer, 20)

    # Актуальные карточки
    fresh_rally = db.save_idea("NEW_RALLY", "🟢 КУПИТЬ", "1 мес", "—", "свежее ралли", source_type="market_idea",
                               entry_price=120.0, name="СвежееРалли", sec_type="stock", secid="NEW_RALLY",
                               signal_type="div_rally")
    fresh_weekly = db.save_idea("NEW_WK3", "🟢 КУПИТЬ", "1 нед", "—", "свежий тезис", source_type="market_idea",
                                entry_price=220.0, name="СвежийТезис", sec_type="stock", secid="NEW_WK3",
                                signal_type="weekly_thesis")
    set_age(fresh_weekly, 3, tg_sent=3)

    fresh_alert = db.save_idea("RU000A100006", "🔴 Продать", "—", None, "свежий риск", source_type="portfolio_alert",
                               isin="RU000A100006", name="СвежаяТревога", sec_type="bond", signal_type="rating_downgrade")
    set_age(fresh_alert, 3)

    fresh_offer = db.save_idea("RU000A100018", "🔴 Продать до оферты", f"до {(today_msk + timedelta(days=10)).strftime('%d.%m')}",
                               None, "оферта скоро", source_type="portfolio_alert", isin="RU000A100018",
                               name="СвежаяОферта", sec_type="bond", signal_type="bond_offer")
    set_age(fresh_offer, 10)

    loaded = web._load_ideas(now_utc=now)
    market_ids = {i["id"] for i in loaded["market"]}
    alert_ids = {i["id"] for i in loaded["alerts"]}

    assert market_ids == {fresh_rally, fresh_weekly}
    assert alert_ids == {fresh_alert, fresh_offer}

    # На главной странице нет исполнимых старых карточек, но есть актуальные
    html = lab_client.get("/").text
    for hidden_name in ("СтароеРалли", "Идея45Дней", "Тезис90Дней", "ПросроченоТГ"):
        assert hidden_name not in html
    assert f"makeDecision({old_alert_45}, 'accepted'" not in html
    assert f"makeDecision({old_offer}, 'accepted'" not in html
    for live_name in ("СвежееРалли", "СвежийТезис", "СвежаяТревога", "СвежаяОферта"):
        assert live_name in html

    # Серверная блокировка исполнения устаревших карточек (409 без мутации портфеля/сделок и без удаления истории)
    for stale_id in (old_rally, old_market_45, old_weekly_90, expired_tg):
        resp = lab_client.post(f"/api/ideas/{stale_id}/decision", headers=HEADERS, json={"decision": "accepted"})
        assert resp.status_code == 409, (stale_id, resp.text)
        assert db.get_idea(stale_id) is not None  # история сохранена
    assert db.get_trades() == []

    for stale_alert_id in (old_alert_45, old_offer):
        resp = lab_client.post(
            f"/api/ideas/{stale_alert_id}/decision",
            headers=HEADERS,
            json={"decision": "accepted", "sold_confirmed": True, "account_id": BS_ACC},
        )
        assert resp.status_code == 409, (stale_alert_id, resp.text)
    assert db.get_holdings(account_id=BS_ACC)["RU000A100024"] == 10.0

    # Безопасное отклонение (rejected) на устаревшей карточке по-прежнему разрешено и не открывает сделку
    r_rej = lab_client.post(f"/api/ideas/{old_market_45}/decision", headers=HEADERS, json={"decision": "rejected"})
    assert r_rej.status_code == 200
    assert db.get_trades() == []

    # После rejected повторный accepted на устаревшей карточке всё равно заблокирован (409)
    r_reacc = lab_client.post(f"/api/ideas/{old_market_45}/decision", headers=HEADERS, json={"decision": "accepted"})
    assert r_reacc.status_code == 409
    assert db.get_trades() == []

    # Актуальные карточки исполняются штатно (200)
    r_buy = lab_client.post(f"/api/ideas/{fresh_rally}/decision", headers=HEADERS, json={"decision": "accepted"})
    assert r_buy.status_code == 200 and r_buy.json()["trade_status"] == "created"

    r_sell = lab_client.post(
        f"/api/ideas/{fresh_alert}/decision",
        headers=HEADERS,
        json={"decision": "accepted", "sold_confirmed": True, "account_id": BS_ACC},
    )
    assert r_sell.status_code == 200
    assert "RU000A100006" not in db.get_holdings(account_id=BS_ACC)


def test_reconcile_transaction_rolls_back_explicit_inner_commits(monkeypatch):
    before = assumed.begin_upload(today=D0, account_id=BS_ACC, file_hash="r1", report_date=D0.isoformat())

    def fail_after_write(*args, **kwargs):
        db.set_state("test:partial", 1)
        raise RuntimeError("сбой после записи")

    monkeypatch.setattr(assumed, "_reconcile_bonds", fail_after_write)
    with pytest.raises(RuntimeError, match="сбой после записи"):
        assumed.reconcile(before, {"report_date": D0.isoformat()}, resolve=lambda _: None, today=D0, account_id=BS_ACC)
    assert db.get_state("test:partial") is None
    assert db.get_state(assumed._pending_key(BS_ACC)) is not None


def test_pending_never_reuses_other_report_or_expired_snapshot():
    assumed.begin_upload(today=D0, account_id=BS_ACC, file_hash="r1", report_date=D0.isoformat())
    assert assumed.pending_for_retry(BS_ACC, file_hash="r2", report_date=D0.isoformat(), today=D0) is None
    assert assumed.pending_for_retry(BS_ACC, file_hash="r1", report_date=D0.isoformat(),
                                     today=D0 + timedelta(days=assumed.PENDING_DAYS + 1)) is None
    newer = assumed.begin_upload(today=D0, account_id=BS_ACC, file_hash="r2", report_date=D0.isoformat())
    assert not newer.get("retry")
    assert db.get_state(assumed._pending_key(BS_ACC) + ":archived")["file_hash"] == "r1"


def test_begin_upload_and_ldv_failure_roll_back_the_import(lab_client, monkeypatch):
    import account_compare

    rep = _workbook(BS_ACC, D0, items=[("RU000A100000", "База", 10, 100)])
    real_begin = assumed.begin_upload
    real_ldv = ldv.record_report_trades
    real_compare = account_compare.record

    def fail_snapshot(*args, **kwargs):
        raise RuntimeError("snapshot failed")

    monkeypatch.setattr(assumed, "begin_upload", fail_snapshot)
    failed = _post_reports(lab_client, rep)
    assert failed.status_code == 500
    assert db.get_report_imports(BS_ACC) == []
    assert db.get_portfolio(account_id=BS_ACC) == []

    monkeypatch.setattr(assumed, "begin_upload", real_begin)

    def fail_ldv(*args, **kwargs):
        raise RuntimeError("ldv failed")

    monkeypatch.setattr(ldv, "record_report_trades", fail_ldv)
    failed_ldv = _post_reports(lab_client, rep)
    assert failed_ldv.status_code == 500
    assert db.get_report_imports(BS_ACC) == []

    seen = {"inside": None}

    def watch_ldv(*args, **kwargs):
        seen["inside"] = getattr(db._transaction, "current", None) is not None
        return real_ldv(*args, **kwargs)

    def watch_compare(*args, **kwargs):
        assert getattr(db._transaction, "current", None) is None
        return real_compare(*args, **kwargs)

    monkeypatch.setattr(ldv, "record_report_trades", watch_ldv)
    monkeypatch.setattr(account_compare, "record", watch_compare)
    assert _post_reports(lab_client, rep).status_code == 200
    assert seen["inside"] is True
    before = ldv.load_state()
    assert _post_reports(lab_client, rep).json()["unchanged"] == [BS_ACC]
    assert ldv.load_state() == before
