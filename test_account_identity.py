"""Регрессионные тесты прототипа защиты импорта (владелец, субсчёт, комментарии) и запрета отметки устаревших покупок.

Только синтетические LAB-данные, без сети, секретов, .env и боевых баз.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from io import BytesIO
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook

_REAL_READ = Path.read_bytes


def _safe_read(self: Path) -> bytes:
    if self.name == "favicon.svg" and not self.exists():
        return b"<svg/>"
    return _REAL_READ(self)


with patch("dotenv.load_dotenv", return_value=False), patch.object(Path, "read_bytes", _safe_read):
    import app as web
import assumed
import bond_picker
import db
import iis_signals
import ldv
import vtb_parser

REAL_START_RECALC = web._start_report_recalc
BS_A, BS_B, IIS_A, IIS_B = "LAB-BS-A", "LAB-BS-B", "LAB-IIS-A", "LAB-IIS-B"
ISIN_1, ISIN_2 = "RU000A10LAB1", "RU000A10LAB2"
OWNER_A = "ЛАБ-ФЁДОРОВ И. И."
OWNER_A_ALT = "  лаб-федоров\xa0и.и. "
OWNER_B = "ЛАБ-ПЕТРОВ П. П."
HEADERS = {"X-Requested-With": "XMLHttpRequest"}
MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def make_workbook(
    account: str | None = BS_A,
    day: int = 7,
    *,
    iis: bool = False,
    owner: str | None = OWNER_A,
    owner_single_cell: bool = False,
    subaccount: str | None = "AUTO",
    cash: float = 5_000.0,
    qty: float = 10.0,
    price: float = 100.0,
    isin: str = ISIN_1,
    movements: tuple[tuple[float, str], ...] = (),
) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "brokerage_report"
    suffix = " (на ведение ИИС)" if iis else ""
    ws.append([None, f"Отчет Банка ВТБ (ПАО) за период с 01.12.2026 по {day:02d}.12.2026{suffix}"])
    if owner is not None:
        if owner_single_cell:
            ws.append([None, f"Клиент: {owner}"])
        else:
            ws.append([None, "Клиент:", owner])
    if account is not None:
        ws.append([None, "№ и дата Соглашения", account])
        ws.append([
            None,
            "Договор на ведение индивидуального инвестиционного счета"
            if iis
            else "о предоставлении услуг на финансовых рынках",
            "12.04.2025",
        ])
    sub_val = account if subaccount == "AUTO" else subaccount
    if sub_val is not None:
        ws.append([None, "№ субсчета:", sub_val])
    if movements:
        ws.append([None, "Движение денежных средств"])
        for amount, comment in movements:
            ws.append(["02.12.2026", amount, "RUR", comment])
    ws.append([None, "Отчёт об остатках денежных средств"])
    ws.append([None, "Валюта", "Входящий остаток денежных средств", None, None, "Исходящий остаток денежных средств"])
    ws.append([
        None, None, "Основной рынок", "Срочный рынок", "Внебирж. рынок", "Итого",
        "Основной рынок", "Срочный рынок", "Внебирж. рынок", "Итого",
    ])
    ws.append([None, "RUR", cash, 0.0, 0.0, cash, cash, 0.0, 0.0, cash])
    ws.append([None, "Сумма денежных средств (в рублях РФ по Курсу)", cash, 0.0, 0.0, cash, cash, 0.0, 0.0, cash])
    ws.append([None, "ОЦЕНКА активов по Курсу", cash + qty * price * 10.0])
    ws.append([None, "Отчёт об остатках ценных бумаг"])
    ws.append([
        None,
        "Наименование ценной бумаги, № гос. регистрации, ISIN",
        "Площадка",
        "Входящий остаток (шт)",
        "Изменение за период",
        "Исходящий остаток (шт)",
        "Плановый исходящий остаток (шт)",
        "Валюта",
        "Цена закрытия на конец периода",
        "НКД",
        "Оценка исходящего остатка (руб.)",
    ])
    if qty:
        ws.append([None, "ОБЛИГАЦИЯ"])
        ws.append([
            None,
            f"ЛабОблиг, 4B02-01, {isin}",
            "Фондовый рынок ПАО «Московская биржа»",
            qty, 0.0, qty, qty, "RUR", price, 0.0, qty * price * 10.0,
        ])
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(web, "BASE_DIR", tmp_path)
    monkeypatch.setattr(web, "DASHBOARD_PASSWORD", "")
    monkeypatch.setattr(web, "_start_report_recalc", lambda: ("lab-recalc", "succeeded"))
    monkeypatch.setattr(web, "_UPLOAD_RECALC_RUNNING", set())
    monkeypatch.setattr(web, "_UPLOAD_RECALC_DONE", {})
    monkeypatch.setattr(web, "_UPLOAD_RECALC_LATEST", None)
    monkeypatch.setattr(assumed, "_network_isin", lambda code: None)
    monkeypatch.setattr(web.pit_store, "log_decision", lambda *a, **kw: None)
    c = TestClient(web.app, raise_server_exceptions=False)
    yield c
    assert list(tmp_path.glob("upload_*.xlsx")) == []


def upload(client: TestClient, *reports: bytes, confirm: bool = False, identity: bool = False):
    return client.post(
        "/api/upload-report",
        headers=HEADERS,
        files=[("files", (f"lab-{i}.xlsx", data, MIME)) for i, data in enumerate(reports)],
        data={"confirm_empty": str(confirm).lower(), "confirm_identity": str(identity).lower()},
    )


def db_snapshot() -> dict:
    return {
        "accounts": db.get_accounts(),
        "holdings": db.get_portfolio(include_delisted=True),
        "trades": db.get_trades(),
        "imports": db.get_report_imports(),
        "iis": db.get_iis_contributions(),
        "snapshots": db.get_account_snapshots(),
        "ldv": ldv.load_state(),
    }


def make_pick(account_id: str = BS_A, *, isin: str = ISIN_2, status: str = "shown",
              details: dict | None = None, account_generation: int | None = None) -> int:
    row = {
        "account_id": account_id,
        "run_id": "lab-run",
        "kind": "pick",
        "isin": isin,
        "secid": isin,
        "name": "ЛабКандидат",
        "quantity": 3,
        "price_limit": 99.0,
        "free_rub": 50_000.0,
        "cost_rub": 2_970.0,
        "yield_pct": 15.0,
        "details": details or {},
    }
    if account_generation is not None:
        row["account_generation"] = account_generation
    (pid,) = db.save_bond_picks([row])
    if status != "shown":
        assert db.set_bond_pick_status(pid, status)
    return pid


# ---------------------------------------------------------------------------
# 1. Отпечаток владельца без хранения и логирования ФИО
# ---------------------------------------------------------------------------


def test_owner_fingerprint_normalizes_and_never_exposes_fio(tmp_path, capsys):
    p1 = tmp_path / "a1.xlsx"
    p2 = tmp_path / "a2.xlsx"
    p3 = tmp_path / "b.xlsx"
    p4 = tmp_path / "no_owner.xlsx"
    p1.write_bytes(make_workbook(BS_A, owner=OWNER_A))
    p2.write_bytes(make_workbook(BS_A, owner=OWNER_A_ALT, owner_single_cell=True))
    p3.write_bytes(make_workbook(BS_A, owner=OWNER_B))
    p4.write_bytes(make_workbook(BS_A, owner=None))

    r1 = vtb_parser.parse_vtb_report(p1)
    r2 = vtb_parser.parse_vtb_report(p2)
    r3 = vtb_parser.parse_vtb_report(p3)
    r4 = vtb_parser.parse_vtb_report(p4)

    assert r1["owner_hash"] and len(r1["owner_hash"]) == 64
    assert r1["owner_hash"] == r2["owner_hash"]
    assert r1["owner_hash"] != r3["owner_hash"]
    assert r4["owner_hash"] is None
    assert "client" not in r1 and "owner" not in r1
    assert OWNER_A not in str(r1) and OWNER_B not in str(r3)
    captured = capsys.readouterr()
    assert OWNER_A not in captured.out + captured.err
    assert OWNER_B not in captured.out + captured.err


# ---------------------------------------------------------------------------
# 2. Защита от смешивания владельцев, чужих договоров и смены субсчёта
# ---------------------------------------------------------------------------


def test_single_and_batch_owner_mixing_rejected_before_write(client, capsys):
    # Пакет на пустой БД с разными владельцами БС и ИИС отклоняется целиком
    before_empty = db_snapshot()
    r_batch_empty = upload(
        client,
        make_workbook(BS_A, day=7, owner=OWNER_A),
        make_workbook(IIS_A, day=7, iis=True, owner=OWNER_B, movements=[(2_000.0, "Пополнение ИИС")]),
    )
    assert r_batch_empty.status_code == 400
    assert OWNER_A not in r_batch_empty.text and OWNER_B not in r_batch_empty.text
    assert db_snapshot() == before_empty

    # Успешная загрузка БС владельца А
    assert upload(client, make_workbook(BS_A, day=7, owner=OWNER_A, cash=10_000.0)).status_code == 200
    acc = db.get_account(BS_A)
    assert acc["owner_hash"] and len(acc["owner_hash"]) == 64
    assert acc["subaccount_id"] == BS_A
    assert OWNER_A not in str(acc)
    before = db_snapshot()

    # Одиночная загрузка ИИС другого владельца отклоняется до записи
    r_iis = upload(
        client,
        make_workbook(IIS_A, day=8, iis=True, owner=OWNER_B, movements=[(5_000.0, "Пополнение ИИС")]),
    )
    assert r_iis.status_code == 400
    assert OWNER_B not in r_iis.text
    assert iis_signals.year_coverage(2026, today=date(2026, 12, 8))["total_rub"] == 0.0
    assert db_snapshot() == before

    # Смена владельца при том же номере договора БС отклоняется
    r_same_acc = upload(client, make_workbook(BS_A, day=8, owner=OWNER_B, cash=90_000.0, qty=50.0))
    assert r_same_acc.status_code == 400
    assert OWNER_B not in r_same_acc.text
    assert db_snapshot() == before

    # Пакет: валидный БС А + чужой ИИС Б -> откат/отказ до записи, БС тоже не обновлён
    r_batch_mixed = upload(
        client,
        make_workbook(BS_A, day=8, owner=OWNER_A, cash=77_000.0),
        make_workbook(IIS_A, day=8, iis=True, owner=OWNER_B),
    )
    assert r_batch_mixed.status_code == 400
    assert db_snapshot() == before

    # Чужой договор БС того же владельца отклоняется
    r_extra_bs = upload(client, make_workbook(BS_B, day=8, owner=OWNER_A))
    assert r_extra_bs.status_code == 400
    assert db_snapshot() == before

    # Ни одно ФИО не попало в логи
    captured = capsys.readouterr()
    assert OWNER_A not in captured.out + captured.err
    assert OWNER_B not in captured.out + captured.err


def test_reverse_owner_mixing_iis_first_then_foreign_bs(client):
    assert upload(client, make_workbook(IIS_A, day=7, iis=True, owner=OWNER_A)).status_code == 200
    before = db_snapshot()
    r = upload(client, make_workbook(BS_A, day=8, owner=OWNER_B))
    assert r.status_code == 400
    assert db_snapshot() == before


def test_foreign_named_report_cannot_adopt_default_broker_with_owner(client):
    assert upload(client, make_workbook(None, day=7, owner=OWNER_A, subaccount=None)).status_code == 200
    tid = db.open_trade({
        "account_id": db.DEFAULT_ACCOUNT_ID, "isin": ISIN_1, "secid": ISIN_1, "sec_type": "bond",
        "name": "ЛабСделка", "direction": 1, "entry_price": 99.0, "quantity": 1, "basis": "manual",
    })
    db.mute_bond(ISIN_1, "2036-01-01", account_id=db.DEFAULT_ACCOUNT_ID)
    before = db_snapshot()

    r_foreign = upload(client, make_workbook(BS_B, day=8, owner=OWNER_B))
    assert r_foreign.status_code == 400
    assert db.get_trade(tid)["account_id"] == db.DEFAULT_ACCOUNT_ID
    assert db.get_bond_mutes("2026-12-08", account_id=BS_B) == set()
    assert db_snapshot() == before

    # А свой владелец (с иной нормализацией ФИО) усыновляет default_broker штатно
    r_own = upload(client, make_workbook(BS_A, day=8, owner=OWNER_A_ALT))
    assert r_own.status_code == 200, r_own.text
    assert db.get_account(db.DEFAULT_ACCOUNT_ID) is None
    assert db.get_trade(tid)["account_id"] == BS_A
    assert db.get_bond_mutes("2026-12-08", account_id=BS_A) == {ISIN_1}


def test_subaccount_change_and_duplicate_rejected_single_and_batch(client):
    assert upload(client, make_workbook(BS_A, day=7, owner=OWNER_A, subaccount=BS_A)).status_code == 200
    before = db_snapshot()

    # Смена субсчёта без '/' при том же договоре и владельце -> 400
    r_sub = upload(client, make_workbook(BS_A, day=8, owner=OWNER_A, subaccount="LAB-SUB-99", qty=25.0))
    assert r_sub.status_code == 400
    assert db_snapshot() == before

    # Субсчёт со '/' -> 400
    r_slash = upload(client, make_workbook(BS_A, day=8, owner=OWNER_A, subaccount=f"{BS_A}/01"))
    assert r_slash.status_code == 400
    assert db_snapshot() == before

    # ИИС с тем же субсчётом, что уже занят БС -> 400
    r_dup_sub = upload(client, make_workbook(IIS_A, day=8, iis=True, owner=OWNER_A, subaccount=BS_A))
    assert r_dup_sub.status_code == 400
    assert db_snapshot() == before

    # Пакет: валидный БС + ИИС с чужим субсчётом после привязки ИИС -> отказ целиком до записи
    assert upload(client, make_workbook(IIS_A, day=7, iis=True, owner=OWNER_A, subaccount=IIS_A)).status_code == 200
    before_dual = db_snapshot()
    r_batch_sub = upload(
        client,
        make_workbook(BS_A, day=8, owner=OWNER_A, subaccount=BS_A, cash=99_000.0),
        make_workbook(IIS_A, day=8, iis=True, owner=OWNER_A, subaccount="LAB-IIS-ALT"),
    )
    assert r_batch_sub.status_code == 400
    assert db_snapshot() == before_dual


def test_compatibility_old_reports_without_fio_and_legacy_db_without_identifiers(client):
    # 1. Старая БД без owner_hash и subaccount_id (legacy default_broker)
    db.upsert_account({
        "account_id": db.DEFAULT_ACCOUNT_ID, "account_type": "broker",
        "cash_rub": 5_000.0, "report_date": "2026-12-01",
    })
    db.save_portfolio([{
        "isin": ISIN_1, "name": "ЛабОблиг", "sec_type": "bond", "quantity": 5.0,
        "currency": "RUB", "value_rub": 5_000.0,
    }], account_id=db.DEFAULT_ACCOUNT_ID)
    assert db.get_account(db.DEFAULT_ACCOUNT_ID)["owner_hash"] is None
    assert db.get_account(db.DEFAULT_ACCOUNT_ID)["subaccount_id"] is None

    # Первый именованный отчёт с ФИО принимается, переносит legacy-счёт и фиксирует отпечаток и субсчёт
    book = make_workbook(BS_A, day=7, owner=OWNER_A, subaccount=BS_A)
    prompt = upload(client, book)
    assert prompt.status_code == 409 and prompt.json()["confirm_identity_required"]
    r1 = upload(client, book, identity=True)
    assert r1.status_code == 200, r1.text
    saved = db.get_account(BS_A)
    assert saved["owner_hash"] and saved["subaccount_id"] == BS_A

    # 2. Старый отчёт без ФИО и без строки субсчёта принимается и не затирает сохранённые идентификаторы
    r2 = upload(client, make_workbook(BS_A, day=8, owner=None, subaccount=None, cash=12_000.0))
    assert r2.status_code == 200, r2.text
    after_old = db.get_account(BS_A)
    assert after_old["cash_rub"] == 12_000.0
    assert after_old["owner_hash"] == saved["owner_hash"]
    assert after_old["subaccount_id"] == BS_A

    # После этого чужой владелец всё равно заблокирован
    assert upload(client, make_workbook(BS_A, day=9, owner=OWNER_B)).status_code == 400


def test_successful_dual_batch_upload_same_owner(client):
    r = upload(
        client,
        make_workbook(BS_A, day=7, owner=OWNER_A, subaccount=BS_A, cash=15_000.0),
        make_workbook(
            IIS_A, day=7, iis=True, owner=OWNER_A_ALT, subaccount=IIS_A, cash=25_000.0,
            movements=[(10_000.0, "Пополнение ИИС")],
        ),
    )
    assert r.status_code == 200, r.text
    bs = db.get_account(BS_A)
    iis = db.get_account(IIS_A)
    assert bs["owner_hash"] == iis["owner_hash"]
    assert (bs["subaccount_id"], iis["subaccount_id"]) == (BS_A, IIS_A)
    assert iis_signals.year_coverage(2026, today=date(2026, 12, 8))["total_rub"] == 10_000.0


# ---------------------------------------------------------------------------
# 3. Очистка персональных комментариев переводов
# ---------------------------------------------------------------------------


def test_personal_transfer_comments_not_saved_in_db_or_snapshots(client, capsys):
    marker_dep = "ЛАБ_ФИО_ИВАНОВ ПАСПОРТ_0000_111111 СЧЕТ_40817"
    marker_wd = "ЛАБ_КАРТА_4276_0000 ПОЛУЧАТЕЛЬ_ПЕТРОВ"
    r = upload(
        client,
        make_workbook(
            BS_A, day=8, owner=OWNER_A,
            movements=[(-1_500.0, f"Вывод денежных средств с брокерского счета {marker_wd}")],
        ),
        make_workbook(
            IIS_A, day=8, iis=True, owner=OWNER_A,
            movements=[(2_000.0, f"Пополнение ИИС {marker_dep}")],
        ),
    )
    assert r.status_code == 200, r.text
    assert marker_dep not in r.text and marker_wd not in r.text

    (contrib,) = db.get_iis_contributions(account_id=IIS_A)
    (snap_iis,) = db.get_account_snapshots(account_id=IIS_A)
    (snap_bs,) = db.get_account_snapshots(account_id=BS_A)
    assert contrib["amount_rub"] == 2_000.0
    assert snap_iis["deposits_rub"] == 2_000.0
    assert snap_bs["withdrawals_rub"] == 1_500.0
    assert marker_dep not in contrib["comment"]
    assert marker_dep not in snap_iis["details"]["external"][0]["comment"]
    assert marker_wd not in snap_bs["details"]["external"][0]["comment"]
    assert contrib["comment"] == "Пополнение ИИС"

    # Защита работает и при прямом вызове db-слоя с произвольным комментарием
    db.record_iis_contributions_from_report(
        IIS_A,
        [{"date": "2026-12-03", "amount": 3_000.0, "currency": "RUR", "comment": f"Перевод от {marker_dep}"}],
    )
    comments = [row["comment"] for row in db.get_iis_contributions(account_id=IIS_A)]
    assert all(marker_dep not in c for c in comments)

    captured = capsys.readouterr()
    assert marker_dep not in captured.out + captured.err
    assert marker_wd not in captured.out + captured.err


# ---------------------------------------------------------------------------
# 4. Запрет отметки устаревших / отменённых покупок и легитимная отметка
# ---------------------------------------------------------------------------


def test_legitimate_buy_cancel_rebuy_and_repeat_rejected(client):
    assert upload(client, make_workbook(BS_A, day=7, cash=50_000.0)).status_code == 200
    pid = make_pick(BS_A, details={"report_date": "2026-12-07"})

    # Легитимная отметка покупки
    r1 = client.post(f"/api/bond-picks/{pid}/bought", headers=HEADERS, json={})
    assert r1.status_code == 200, r1.text
    assert db.get_holdings(account_id=BS_A)[ISIN_2] == 3.0

    # Повторный POST по уже отмеченной покупке -> 409
    r_dup = client.post(f"/api/bond-picks/{pid}/bought", headers=HEADERS, json={})
    assert r_dup.status_code == 409
    assert db.get_holdings(account_id=BS_A)[ISIN_2] == 3.0

    # Отмена и повторная легитимная отметка в том же поколении -> 200
    assert client.post(f"/api/bond-picks/{pid}/cancel", headers=HEADERS).status_code == 200
    assert db.get_holdings(account_id=BS_A).get(ISIN_2, 0) == 0
    assert client.post(f"/api/bond-picks/{pid}/bought", headers=HEADERS, json={"quantity": 2}).status_code == 200
    assert db.get_holdings(account_id=BS_A)[ISIN_2] == 2.0


def test_cancelled_and_stale_after_fresh_report_blocked_while_other_account_stays_valid(client):
    assert upload(
        client,
        make_workbook(BS_A, day=7, cash=50_000.0),
        make_workbook(IIS_A, day=7, iis=True, cash=50_000.0),
    ).status_code == 200
    pid_bs_shown = make_pick(BS_A, isin=ISIN_2, status="shown", details={"report_date": "2026-12-07"})
    pid_bs_cancelled = make_pick(BS_A, isin="RU000A10LAB3", status="cancelled", details={"report_date": "2026-12-07"})
    pid_iis_shown = make_pick(IIS_A, isin=ISIN_2, status="shown", details={"report_date": "2026-12-07"})

    # Отменённый подбор запрещено отмечать даже до загрузки нового отчёта
    r_cancel = client.post(f"/api/bond-picks/{pid_bs_cancelled}/bought", headers=HEADERS, json={})
    assert r_cancel.status_code == 409
    assert db.get_holdings(account_id=BS_A).get("RU000A10LAB3", 0) == 0

    # Загружаем свежий отчёт только по БС (пересчёт завершён, поколение БС выросло)
    assert upload(client, make_workbook(BS_A, day=8, cash=1_000.0)).status_code == 200
    assert db.get_account_portfolio_generation(BS_A) == 2
    assert db.get_account_portfolio_generation(IIS_A) == 1

    # Старый подбор БС (generation 1 != 2) отклоняется прямым POST -> 409
    r_stale = client.post(f"/api/bond-picks/{pid_bs_shown}/bought", headers=HEADERS, json={})
    assert r_stale.status_code == 409
    assert db.get_holdings(account_id=BS_A).get(ISIN_2, 0) == 0

    # Незатронутый подбор ИИС (generation 1 == 1) остаётся легитимным -> 200
    r_iis = client.post(f"/api/bond-picks/{pid_iis_shown}/bought", headers=HEADERS, json={})
    assert r_iis.status_code == 200, r_iis.text
    assert db.get_holdings(account_id=IIS_A)[ISIN_2] == 3.0

    # Новый подбор БС в поколении 2 легитимно отмечается -> 200
    pid_bs_fresh = make_pick(BS_A, isin=ISIN_2, status="shown", details={"report_date": "2026-12-08"})
    r_fresh = client.post(f"/api/bond-picks/{pid_bs_fresh}/bought", headers=HEADERS, json={})
    assert r_fresh.status_code == 200, r_fresh.text
    assert db.get_holdings(account_id=BS_A)[ISIN_2] == 3.0


def test_legacy_pick_without_account_generation_blocked_after_newer_report(client):
    assert upload(client, make_workbook(BS_A, day=7, cash=50_000.0)).status_code == 200
    pid = make_pick(BS_A, isin=ISIN_2, details={"report_date": "2026-12-07"})
    with db.get_conn() as conn:
        conn.execute("UPDATE bond_picks SET account_generation = NULL WHERE id = ?", (pid,))

    # Свежий отчёт следующего дня -> legacy-подбор без account_generation всё равно отклоняется (409)
    assert upload(client, make_workbook(BS_A, day=8, cash=1_000.0)).status_code == 200
    r = client.post(f"/api/bond-picks/{pid}/bought", headers=HEADERS, json={})
    assert r.status_code == 409
    assert db.get_holdings(account_id=BS_A).get(ISIN_2, 0) == 0


@pytest.mark.parametrize("pick_status", ["shown", "cancelled"])
def test_direct_post_blocked_during_active_recalculation_and_locks(client, monkeypatch, pick_status):
    assert upload(client, make_workbook(BS_A, day=7, cash=65_000.0)).status_code == 200
    pid = make_pick(BS_A, isin=ISIN_2, status=pick_status, details={"report_date": "2026-12-07"})

    # Активный фоновый пересчёт после загрузки отчёта
    gate, release, completed = Event(), Event(), Event()
    monkeypatch.setattr(web, "_start_report_recalc", REAL_START_RECALC)
    monkeypatch.setattr(web, "_run_full_chain", lambda: {"problems": []})
    real_finish = web._finish_upload_recalc

    def hold_worker(*, wait, recalc_id=None):
        gate.set()
        assert release.wait(5)
        return "ok"

    def finish(*args):
        real_finish(*args)
        completed.set()

    monkeypatch.setattr(web, "_bond_swap_after_upload", hold_worker)
    monkeypatch.setattr(web, "_finish_upload_recalc", finish)

    up = upload(client, make_workbook(BS_A, day=8, cash=1.0))
    assert up.status_code == 200, up.text
    try:
        assert gate.wait(5)
        r = client.post(f"/api/bond-picks/{pid}/bought", headers=HEADERS, json={})
        assert r.status_code == 409
        assert db.get_holdings(account_id=BS_A).get(ISIN_2, 0) == 0
    finally:
        release.set()
        assert completed.wait(5)

    # Даже свежий подбор в текущем поколении блокируется, пока держится BOND_SWAP_LOCK или TASK_LOCK
    fresh_pid = make_pick(BS_A, isin=ISIN_2, status="shown", details={"report_date": "2026-12-08"})
    with web.BOND_SWAP_LOCK:
        assert client.post(f"/api/bond-picks/{fresh_pid}/bought", headers=HEADERS, json={}).status_code == 409
    with web.TASK_LOCK:
        assert client.post(f"/api/bond-picks/{fresh_pid}/bought", headers=HEADERS, json={}).status_code == 409
    assert db.get_holdings(account_id=BS_A).get(ISIN_2, 0) == 0

    # После освобождения блокировок свежий подбор отмечается штатно
    assert client.post(f"/api/bond-picks/{fresh_pid}/bought", headers=HEADERS, json={}).status_code == 200
    assert db.get_holdings(account_id=BS_A)[ISIN_2] == 3.0


def test_concurrent_double_buy_and_upload_race(client):
    assert upload(client, make_workbook(BS_A, day=7, cash=50_000.0)).status_code == 200

    # 1. Гонка двух параллельных POST /bought на один валидный подбор -> ровно один 200 и один 409
    pid1 = make_pick(BS_A, isin=ISIN_2)
    barrier = Barrier(2)

    def buy_once(qty_payload: dict):
        barrier.wait(timeout=5)
        return client.post(f"/api/bond-picks/{pid1}/bought", headers=HEADERS, json=qty_payload).status_code

    with ThreadPoolExecutor(2) as pool:
        statuses = sorted(pool.map(buy_once, ({}, {"quantity": 5})))
    assert statuses == [200, 409]
    saved = db.get_bond_pick(pid1)
    assert db.get_holdings(account_id=BS_A)[ISIN_2] == saved["bought_qty"]

    # 2. Гонка: сохранение нового отчёта под REPORT_SNAPSHOT_LOCK против POST /bought старого подбора -> 409
    pid2 = make_pick(BS_A, isin="RU000A10LAB4")
    started = Event()

    def try_buy_old():
        started.set()
        return client.post(f"/api/bond-picks/{pid2}/bought", headers=HEADERS, json={}).status_code

    with ThreadPoolExecutor(1) as pool:
        with bond_picker.REPORT_SNAPSHOT_LOCK, db.atomic():
            fut = pool.submit(try_buy_old)
            assert started.wait(timeout=5)
            db.save_portfolio([{
                "isin": ISIN_1, "name": "ЛабОблиг", "sec_type": "bond",
                "quantity": 12.0, "currency": "RUB", "value_rub": 12_000.0,
            }], account_id=BS_A)
        assert fut.result(timeout=5) == 409
    assert db.get_holdings(account_id=BS_A).get("RU000A10LAB4", 0) == 0
    assert db.get_holdings(account_id=BS_A)[ISIN_1] == 12.0


def test_new_run_blocks_old_pick_in_same_generation(client):
    assert upload(client, make_workbook(BS_A, day=7, cash=50_000.0)).status_code == 200
    old = make_pick(BS_A, details={"report_date": "2026-12-07"})
    row = db.get_bond_pick(old)
    fresh = db.save_bond_picks([{
        "account_id": BS_A, "run_id": "replacement", "kind": "pick",
        "isin": ISIN_2, "secid": ISIN_2, "name": "ЛабОблиг",
        "quantity": 3, "price_limit": 100, "details": {"report_date": "2026-12-07"},
    }])[0]
    assert db.get_bond_pick(fresh)["account_generation"] == row["account_generation"]
    assert client.post(f"/api/bond-picks/{old}/bought", headers=HEADERS, json={}).status_code == 409
    assert client.post(f"/api/bond-picks/{fresh}/bought", headers=HEADERS, json={}).status_code == 200


def test_legacy_schema_migrates_without_losing_accounts_or_picks(tmp_path):
    import sqlite3
    path = tmp_path / "legacy.db"
    db.init_db(path)
    db.upsert_account({"account_id": BS_A, "account_type": "broker"}, db_path=path)
    db.save_bond_picks([{"account_id": BS_A, "run_id": "legacy", "kind": "pick"}], db_path=path)
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE accounts DROP COLUMN owner_hash")
        conn.execute("ALTER TABLE accounts DROP COLUMN subaccount_id")
        conn.execute("ALTER TABLE bond_picks DROP COLUMN account_generation")
    db._INITIALIZED_PATHS.discard(path)  # имитация нового процесса
    db.init_db(path)
    db.init_db(path)
    assert db.get_account(BS_A, db_path=path)["owner_hash"] is None
    assert db.get_bond_picks(db_path=path)[0]["account_generation"] is None


def test_repeated_import_binds_legacy_identity_without_replacing_positions(client):
    book = make_workbook(IIS_A, day=7, iis=True, owner=OWNER_A, subaccount=IIS_A)
    assert upload(client, book).status_code == 200
    generation = db.get_account_portfolio_generation(IIS_A)
    with db.get_conn() as conn:
        conn.execute("UPDATE accounts SET owner_hash=NULL, subaccount_id=NULL WHERE account_id=?", (IIS_A,))
    response = upload(client, book)
    assert response.status_code == 200, response.text
    assert db.get_account(IIS_A)["owner_hash"]
    assert db.get_account(IIS_A)["subaccount_id"] == IIS_A
    assert db.get_account_portfolio_generation(IIS_A) == generation


@pytest.mark.parametrize("first_iis", [False, True])
def test_new_contract_requires_known_legacy_owner_or_paired_reports(client, first_iis):
    first = make_workbook(IIS_A if first_iis else BS_A, day=7, iis=first_iis, owner=None)
    assert upload(client, first).status_code == 200
    other = make_workbook(BS_A if first_iis else IIS_A, day=7, iis=not first_iis, owner=OWNER_A)
    response = upload(client, other)
    assert response.status_code == 409 and response.json()["confirm_identity_required"]
    assert "Клиент" in response.text
    assert upload(client, other, make_workbook(
        IIS_A if first_iis else BS_A, day=7, iis=first_iis, owner=OWNER_A
    )).status_code == 200


def test_identity_confirmation_cannot_override_known_foreign_owner(client):
    assert upload(client, make_workbook(BS_A, day=7, owner=OWNER_A)).status_code == 200
    before = db_snapshot()
    response = upload(client, make_workbook(IIS_A, day=8, iis=True, owner=OWNER_B), identity=True)
    assert response.status_code == 400
    assert db_snapshot() == before
