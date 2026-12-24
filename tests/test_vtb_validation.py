"""Регрессионные тесты исправлений парсера ВТБ (vtb_parser.py) против тихой потери позиций
на синтетических книгах openpyxl.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from openpyxl import Workbook
import pytest

import db
from vtb_parser import (
    _extract_cash,
    _extract_cash_by_currency,
    _extract_cash_rub_only,
    is_recognized_empty_report,
    parse_vtb_report,
    validate_items,
)

SBER_ISIN = "RU0009029540"
BOND1_ISIN = "RU000A10C634"
BOND2_ISIN = "RU000A10B111"
FX_BOND_ISIN = "RU000A10FX01"
ETF_ISIN = "RU000A1014L8"
USD_STOCK_ISIN = "US0378331005"

DEFAULT_SEC_HEADER = [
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
]


def _load_app_module():
    import sys

    if "app" in sys.modules:
        return sys.modules["app"]
    orig_read_bytes = Path.read_bytes

    def _safe_read_bytes(self: Path) -> bytes:
        if self.name == "favicon.svg" and not self.exists():
            return b"<svg/>"
        return orig_read_bytes(self)

    Path.read_bytes = _safe_read_bytes  # type: ignore[method-assign]
    try:
        import app as loaded_app
        return loaded_app
    finally:
        Path.read_bytes = orig_read_bytes  # type: ignore[method-assign]


def _sec_row(
    label: str,
    *,
    qty_in: float | None = 10.0,
    qty_chg: float | None = 0.0,
    qty_out: float | None = 10.0,
    qty_planned: float | None = 10.0,
    currency: str | None = "RUR",
    price: float | None = 300.0,
    aci: float | None = 0.0,
    value_rub: float | None = 3_000.0,
    board: str = "Фондовый рынок ПАО «Московская биржа»",
) -> list[Any]:
    return [None, label, board, qty_in, qty_chg, qty_out, qty_planned, currency, price, aci, value_rub]


def _build_xlsx(
    path: Path,
    *,
    sheet_title: str = "brokerage_report",
    extra_first_sheet: str | None = None,
    leading_blank_rows: int = 0,
    header_text: str = "Отчет Банка ВТБ (ПАО) за период с 01.12.2026 по 10.12.2026 о сделках, операциях и состоянии счетов Клиента",
    agreement_id: str | None = "LAB-BS-1",
    agreement_desc: str = "о предоставлении услуг на финансовых рынках",
    opened_at: Any = "12.04.2025",
    subaccount_id: str | None = "LAB-BS-1",
    total_value_label: str | None = "ОЦЕНКА активов по Курсу",
    total_value_cells: list[Any] | None = None,
    total_value_col: int = 1,
    include_cash_table: bool = True,
    cash_has_planned_header: bool = True,
    cash_subheader: list[Any] | None = None,
    cash_rows: list[tuple[str, float]] | None = None,
    cash_total_rub: float | None = 10_000.0,
    cash_col_offset: int = 1,
    sec_title: str = "Отчёт об остатках ценных бумаг",
    sec_title_col: int = 1,
    sec_blank_before_header: int = 0,
    sec_header: list[Any] | None = None,
    sec_body: list[list[Any]] | None = None,
    include_itogo: bool = True,
    trade_rows: list[list[Any]] | None = None,
) -> Path:
    wb = Workbook()
    if extra_first_sheet:
        cover = wb.active
        cover.title = extra_first_sheet
        cover.append(["Служебная обложка"])
        ws = wb.create_sheet(title=sheet_title)
    else:
        ws = wb.active
        ws.title = sheet_title

    for _ in range(leading_blank_rows):
        ws.append([])

    if header_text:
        ws.append([None, header_text])
    ws.append([])
    ws.append([None, "Клиент:", "ЛАБ-КЛИЕНТ-А"])
    ws.append([])
    if agreement_id is not None:
        ws.append([None, "№ и дата Соглашения", agreement_id])
    ws.append([None, agreement_desc, opened_at])
    if subaccount_id is not None:
        ws.append([None, "№ субсчета:", subaccount_id])
    ws.append([None, "Дата формирования отчета", datetime(2026, 12, 11, 0, 0)])

    if total_value_label is not None and total_value_cells is not None:
        ws.append([None] * total_value_col + [total_value_label, *total_value_cells])
    ws.append([])

    if include_cash_table:
        pad = [None] * cash_col_offset
        ws.append(pad + ["Отчёт об остатках денежных средств"])
        if cash_has_planned_header:
            ws.append(pad + [
                "Валюта",
                "Входящий остаток денежных средств",
                "Исходящий остаток денежных средств",
                "Плановый исходящий остаток денежных средств",
            ])
        else:
            ws.append(pad + [
                "Валюта",
                "Входящий остаток денежных средств",
                None,
                "Исходящий остаток денежных средств",
            ])
        if cash_subheader is not None:
            ws.append(cash_subheader)
        for ccy, amt in (cash_rows if cash_rows is not None else [("RUR", cash_total_rub or 0.0)]):
            ws.append(pad + [ccy, amt, amt, amt])
        if cash_total_rub is not None:
            ws.append(pad + ["Сумма денежных средств (в рублях РФ по Курсу)", cash_total_rub, cash_total_rub, cash_total_rub])
        ws.append([])

    ws.append([None] * sec_title_col + [sec_title])
    for _ in range(sec_blank_before_header):
        ws.append([])
    ws.append(sec_header if sec_header is not None else list(DEFAULT_SEC_HEADER))

    default_body = [
        [None, "АКЦИЯ"],
        _sec_row(f"Сбербанк ао, 10301481B, {SBER_ISIN}", qty_in=100, qty_out=100, qty_planned=100, price=300.0, value_rub=30_000.0),
        [None, "ОБЛИГАЦИЯ"],
        _sec_row(f"ВИС Ф БП09, 4B02-09-00554-R-001P, {BOND1_ISIN}", qty_in=60, qty_out=60, qty_planned=60, price=100.0, aci=10.0, value_rub=60_000.0),
    ]
    for r in (sec_body if sec_body is not None else default_body):
        ws.append(r)
    if include_itogo:
        ws.append([None, "ИТОГО", None, None, None, None, None, None, None, None, None])

    if trade_rows is not None:
        ws.append([])
        ws.append([None, "Заключенные в отчетном периоде сделки с ценными бумагами"])
        ws.append([None, "Наименование, ISIN", "Дата сделки", "Вид сделки", "Количество", "Цена", "№ сделки"])
        for tr in trade_rows:
            ws.append(tr)

    wb.save(path)
    return path


def _make_client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    app_module = _load_app_module()
    monkeypatch.setattr(app_module, "DASHBOARD_PASSWORD", "")
    monkeypatch.setattr(app_module, "BASE_DIR", tmp_path)
    monkeypatch.setattr(app_module, "_start_report_recalc", lambda: ("lab-recalc", "skipped"))
    return TestClient(app_module.app)


def _upload(client: TestClient, xlsx_path: Path, *, confirm_empty: bool = False) -> Any:
    data = {"confirm_empty": "true"} if confirm_empty else {}
    with xlsx_path.open("rb") as fh:
        return client.post(
            "/api/upload-report",
            headers={"X-Requested-With": "XMLHttpRequest"},
            files={"file": (xlsx_path.name, fh.read(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            data=data,
        )


def _seed_initial_bs(client: TestClient, tmp_path: Path) -> None:
    p_init = _build_xlsx(
        tmp_path / "seed_init.xlsx",
        header_text="Отчет Банка ВТБ (ПАО) за период с 01.12.2026 по 09.12.2026 о сделках, операциях и состоянии счетов Клиента",
        total_value_cells=[100_000.0],
        cash_total_rub=10_000.0,
    )
    resp = _upload(client, p_init)
    assert resp.status_code == 200
    assert sorted(r["isin"] for r in db.get_portfolio(account_id="LAB-BS-1")) == sorted([SBER_ISIN, BOND1_ISIN])


# ---------------------------------------------------------------------------
# 1. Обычный отчёт и совместимые варианты формата
# ---------------------------------------------------------------------------


def test_standard_reordered_zero_qty_and_multi_venue_compatible(tmp_path, monkeypatch):
    client = _make_client(monkeypatch, tmp_path)

    # Стандартный отчёт: 2 позиции + 10k денег = 100k
    p_std = _build_xlsx(tmp_path / "std.xlsx", total_value_cells=[100_000.0], cash_total_rub=10_000.0)
    rep = parse_vtb_report(p_std)
    assert rep["account_id"] == "LAB-BS-1"
    assert rep["account_type"] == "broker"
    assert "client" not in rep and "client_name" not in rep
    assert len(rep["items"]) == 2
    assert rep["cash_rub_only"] == pytest.approx(10_000.0)
    assert validate_items(rep["items"], rep["total_value_rub"], cash_rub=rep["cash_rub"]) == []
    assert _upload(client, p_std).status_code == 200

    # Переставленные столбцы (при том что «ИТОГО» в другой колонке)
    reordered_header = [
        "Валюта",
        "Оценка исходящего остатка (руб.)",
        "Наименование ценной бумаги, № гос. регистрации, ISIN",
        "Плановый исходящий остаток (шт)",
        "Исходящий остаток (шт)",
        "Цена закрытия на конец периода",
    ]
    reordered_body = [
        [None, None, "АКЦИЯ", None, None, None],
        ["RUR", 30_000.0, f"Сбербанк ао, 10301481B, {SBER_ISIN}", 100.0, 100.0, 300.0],
        [None, None, "ОБЛИГАЦИЯ", None, None, None],
        ["RUR", 60_000.0, f"ВИС Ф БП09, 4B02-09-00554-R-001P, {BOND1_ISIN}", 60.0, 60.0, 100.0],
    ]
    p_reord = _build_xlsx(
        tmp_path / "reordered.xlsx",
        total_value_cells=[100_000.0],
        cash_total_rub=10_000.0,
        sec_header=reordered_header,
        sec_body=reordered_body,
    )
    rep_r = parse_vtb_report(p_reord)
    assert len(rep_r["items"]) == 2
    assert validate_items(rep_r["items"], rep_r["total_value_rub"], cash_rub=rep_r["cash_rub"]) == []

    # Один ISIN с активной и нулевой строкой + бумага-призрак (qty>0, price=0, nominal=None, value=0.0)
    # + один ISIN на двух РАЗНЫХ площадках
    body_compat = [
        [None, "АКЦИЯ"],
        _sec_row(f"Сбербанк ао, 10301481B, {SBER_ISIN}", qty_out=60, qty_planned=60, price=300.0, value_rub=18_000.0, board="Фондовый рынок"),
        _sec_row(f"Сбербанк ао, 10301481B, {SBER_ISIN}", qty_out=40, qty_planned=40, price=300.0, value_rub=12_000.0, board="Внебиржевой рынок"),
        _sec_row(f"Сбербанк ао, 10301481B, {SBER_ISIN}", qty_out=0, qty_planned=0, price=300.0, value_rub=0.0, board="Фондовый рынок"),
        _sec_row(f"Призрак, 999, {ETF_ISIN}", qty_out=10, qty_planned=10, price=0.0, value_rub=0.0, board="Фондовый рынок"),
        [None, "ОБЛИГАЦИЯ"],
        _sec_row(f"ВИС Ф БП09, 1, {BOND1_ISIN}", qty_out=20, qty_planned=0, price=100.0, value_rub=20_000.0),
        _sec_row(f"ВИС Ф БП09, 1, {BOND1_ISIN}", qty_out=60, qty_planned=60, price=100.0, value_rub=60_000.0),
    ]
    p_compat = _build_xlsx(
        tmp_path / "compat.xlsx",
        header_text="Отчет Банка ВТБ (ПАО) за 11.12.2026 о сделках, операциях и состоянии счетов Клиента",
        total_value_cells=[100_000.0],
        cash_total_rub=10_000.0,
        sec_body=body_compat,
    )
    rep_c = parse_vtb_report(p_compat)
    assert len(rep_c["items"]) == 3  # 2 площадки SBER + 1 BOND1 (призрак и нулевые пропущены)
    assert validate_items(rep_c["items"], rep_c["total_value_rub"], cash_rub=rep_c["cash_rub"]) == []
    resp_c = _upload(client, p_compat)
    assert resp_c.status_code == 200
    saved = {r["isin"]: r["quantity"] for r in db.get_portfolio(account_id="LAB-BS-1")}
    assert saved == {SBER_ISIN: 100.0, BOND1_ISIN: 60.0}


# ---------------------------------------------------------------------------
# 2. Подытоги внутри раздела и остановка до таблицы сделок без «ИТОГО»
# ---------------------------------------------------------------------------


def test_section_subtotals_and_inner_subtotals_do_not_truncate(tmp_path, monkeypatch):
    client = _make_client(monkeypatch, tmp_path)
    body = [
        [None, "АКЦИЯ"],
        _sec_row(f"Сбербанк ао, 10301481B, {SBER_ISIN}", qty_out=250, qty_planned=250, price=300.0, value_rub=75_000.0),
        [None, "Итого по разделу АКЦИЯ", None, None, None, None, None, None, None, None, 75_000.0],
        [None, "ОБЛИГАЦИЯ"],
        _sec_row(f"ВИС Ф БП09, 1, {BOND1_ISIN}", qty_out=10, qty_planned=10, price=100.0, value_rub=10_000.0),
        [None, "Итого по валюте RUR", None, None, None, None, None, None, None, None, 10_000.0],
        _sec_row(f"Вторая облигация, 2, {BOND2_ISIN}", qty_out=5, qty_planned=5, price=100.0, value_rub=5_000.0),
    ]
    trades = [
        [None, f"Сбербанк ао, {SBER_ISIN}", "10.12.2026", "Покупка", 999, 300.0, "T-1"],
    ]
    p = _build_xlsx(
        tmp_path / "subtotals.xlsx",
        total_value_cells=[100_000.0],
        cash_total_rub=10_000.0,
        sec_body=body,
        include_itogo=False,  # проверка остановки на заголовке сделок без «ИТОГО»
        trade_rows=trades,
    )
    rep = parse_vtb_report(p)
    assert [i["isin"] for i in rep["items"]] == [SBER_ISIN, BOND1_ISIN, BOND2_ISIN]
    assert [i["sec_type"] for i in rep["items"]] == ["stock", "bond", "bond"]
    assert len(rep["trades"]) == 1
    assert validate_items(rep["items"], rep["total_value_rub"], cash_rub=rep["cash_rub"]) == []
    assert _upload(client, p).status_code == 200
    assert sorted(r["isin"] for r in db.get_portfolio(account_id="LAB-BS-1")) == sorted([SBER_ISIN, BOND1_ISIN, BOND2_ISIN])


# ---------------------------------------------------------------------------
# 3. Неизвестный раздел, неизвестная строка, пропущенные валюта/оценка/кол-во
# ---------------------------------------------------------------------------


def test_unknown_section_mid_text_missing_isin_and_missing_cells_rejected(tmp_path, monkeypatch):
    client = _make_client(monkeypatch, tmp_path)
    _seed_initial_bs(client, tmp_path)

    # 3a) Незнакомый раздел «БПИФ» на 15% (и даже на 2%!) -> ошибка загрузки, БД не тронута
    body_bpif = [
        [None, "ОБЛИГАЦИЯ"],
        _sec_row(f"ВИС Ф БП09, 1, {BOND1_ISIN}", qty_out=88, qty_planned=88, price=100.0, value_rub=88_000.0),
        [None, "БПИФ"],
        _sec_row(f"ВИМ Ликвидность, 2, {ETF_ISIN}", qty_out=100, qty_planned=100, price=20.0, value_rub=2_000.0),
    ]
    p_bpif = _build_xlsx(tmp_path / "bpif.xlsx", total_value_cells=[100_000.0], sec_body=body_bpif)
    with pytest.raises(ValueError, match="БПИФ"):
        parse_vtb_report(p_bpif)
    assert _upload(client, p_bpif).status_code == 400

    # 3b) Неизвестная текстовая строка «Основной рынок» внутри раздела перед облигацией
    body_mid = [
        [None, "ОБЛИГАЦИЯ"],
        _sec_row(f"ВИС Ф БП09, 1, {BOND1_ISIN}", qty_out=75, qty_planned=75, price=100.0, value_rub=75_000.0),
        [None, "Основной рынок"],
        _sec_row(f"Вторая облигация, 2, {BOND2_ISIN}", qty_out=15, qty_planned=15, price=100.0, value_rub=15_000.0),
    ]
    p_mid = _build_xlsx(tmp_path / "mid_text.xlsx", total_value_cells=[100_000.0], sec_body=body_mid)
    with pytest.raises(ValueError, match="Основной рынок"):
        parse_vtb_report(p_mid)
    assert _upload(client, p_mid).status_code == 400

    # 3c) Строка с ненулевым остатком без ISIN
    body_no_isin = [
        [None, "ОБЛИГАЦИЯ"],
        _sec_row("Странная бумага без кода", qty_out=10, qty_planned=10, price=100.0, value_rub=10_000.0),
        _sec_row(f"ВИС Ф БП09, 1, {BOND1_ISIN}", qty_out=80, qty_planned=80, price=100.0, value_rub=80_000.0),
    ]
    p_no_isin = _build_xlsx(tmp_path / "no_isin.xlsx", total_value_cells=[100_000.0], sec_body=body_no_isin)
    with pytest.raises(ValueError, match="без ISIN"):
        parse_vtb_report(p_no_isin)
    assert _upload(client, p_no_isin).status_code == 400

    # 3d) Строка с ISIN, но без распознанного количества при ненулевой оценке
    body_no_qty = [
        [None, "ОБЛИГАЦИЯ"],
        _sec_row(f"ВИС Ф БП09, 1, {BOND1_ISIN}", qty_out=None, qty_planned=None, price=100.0, value_rub=90_000.0),
    ]
    p_no_qty = _build_xlsx(tmp_path / "no_qty.xlsx", total_value_cells=[100_000.0], sec_body=body_no_qty)
    with pytest.raises(ValueError, match="не распознано количество"):
        parse_vtb_report(p_no_qty)
    assert _upload(client, p_no_qty).status_code == 400

    # 3e) Пустая валюта при наличии колонки совместима с RUR
    body_no_ccy = [
        [None, "ОБЛИГАЦИЯ"],
        _sec_row(f"Юаневая бумага без валюты, 1, {FX_BOND_ISIN}", qty_out=90, qty_planned=90, currency=None, price=100.0, value_rub=90_000.0),
    ]
    p_no_ccy = _build_xlsx(tmp_path / "no_ccy.xlsx", total_value_cells=[100_000.0], sec_body=body_no_ccy)
    rep_no_ccy = parse_vtb_report(p_no_ccy)
    assert rep_no_ccy["items"][0]["currency"] == "RUR"
    assert not any("валюта" in m for m in validate_items(rep_no_ccy["items"], rep_no_ccy["total_value_rub"], cash_rub=rep_no_ccy["cash_rub"]))
    assert any("валюта" in m for m in validate_items([{**rep_no_ccy["items"][0], "currency": "???"}], None))

    # 3f) Пустая оценка value_rub=None у акции -> НЕ пропадает как призрак, отклоняется даже при total_value=None
    body_no_val = [
        [None, "АКЦИЯ"],
        _sec_row(f"Сбербанк ао, 10301481B, {SBER_ISIN}", qty_out=50, qty_planned=50, currency="RUR", price=300.0, value_rub=None),
        [None, "ОБЛИГАЦИЯ"],
        _sec_row(f"ВИС Ф БП09, 1, {BOND1_ISIN}", qty_out=75, qty_planned=75, currency="RUR", price=100.0, value_rub=75_000.0),
    ]
    p_no_val = _build_xlsx(tmp_path / "no_val.xlsx", total_value_cells=None, sec_body=body_no_val)
    rep_no_val = parse_vtb_report(p_no_val)
    assert len(rep_no_val["items"]) == 2
    assert any("не распознана оценка" in m for m in validate_items(rep_no_val["items"], None, cash_rub=rep_no_val["cash_rub"]))
    assert _upload(client, p_no_val).status_code == 400

    # 3g) Позиция без заголовка раздела вообще -> ValueError / HTTP 400
    body_no_sec = [
        _sec_row(f"Сбербанк ао, 10301481B, {SBER_ISIN}", qty_out=100, qty_planned=100, price=300.0, value_rub=30_000.0),
    ]
    p_no_sec = _build_xlsx(tmp_path / "no_sec.xlsx", total_value_cells=[40_000.0], sec_body=body_no_sec)
    with pytest.raises(ValueError, match="без заголовка раздела"):
        parse_vtb_report(p_no_sec)
    assert _upload(client, p_no_sec).status_code == 400

    # Портфель в БД остался нетронутым
    assert sorted(r["isin"] for r in db.get_portfolio(account_id="LAB-BS-1")) == sorted([SBER_ISIN, BOND1_ISIN])
    assert _upload(client, p_no_ccy).status_code == 200


# ---------------------------------------------------------------------------
# 4. Дубли (точные, на одной площадке, короткие, лонг+шорт, противоречивые)
# ---------------------------------------------------------------------------


def test_duplicate_rows_and_long_short_same_isin_rejected(tmp_path, monkeypatch):
    client = _make_client(monkeypatch, tmp_path)
    _seed_initial_bs(client, tmp_path)

    # 4a) Точный дубль на +20% (раньше проходил коридор 1.25 и удваивался в БД)
    body_dup20 = [
        [None, "АКЦИЯ"],
        _sec_row(f"Сбербанк ао, 10301481B, {SBER_ISIN}", qty_out=60, qty_planned=60, price=333.33, value_rub=20_000.0),
        _sec_row(f"Сбербанк ао, 10301481B, {SBER_ISIN}", qty_out=60, qty_planned=60, price=333.33, value_rub=20_000.0),
        [None, "ОБЛИГАЦИЯ"],
        _sec_row(f"ВИС Ф БП09, 1, {BOND1_ISIN}", qty_out=70, qty_planned=70, price=100.0, value_rub=70_000.0),
    ]
    p_dup20 = _build_xlsx(tmp_path / "dup20.xlsx", total_value_cells=[100_000.0], sec_body=body_dup20)
    with pytest.raises(ValueError, match="дубль"):
        parse_vtb_report(p_dup20)
    assert _upload(client, p_dup20).status_code == 400

    # 4b) Точный дубль даже на +2% (внутри ±5% коридора) -> всё равно отклонён
    body_dup2 = [
        [None, "АКЦИЯ"],
        _sec_row(f"Сбербанк ао, 10301481B, {SBER_ISIN}", qty_out=6, qty_planned=6, price=333.33, value_rub=2_000.0),
        _sec_row(f"Сбербанк ао, 10301481B, {SBER_ISIN}", qty_out=6, qty_planned=6, price=333.33, value_rub=2_000.0),
        [None, "ОБЛИГАЦИЯ"],
        _sec_row(f"ВИС Ф БП09, 1, {BOND1_ISIN}", qty_out=88, qty_planned=88, price=100.0, value_rub=88_000.0),
    ]
    p_dup2 = _build_xlsx(tmp_path / "dup2.xlsx", total_value_cells=[100_000.0], sec_body=body_dup2)
    with pytest.raises(ValueError, match="дубль"):
        parse_vtb_report(p_dup2)
    assert _upload(client, p_dup2).status_code == 400

    # 4c) Два разных остатка одного ISIN на одной и той же площадке -> отклонено
    body_same_board = [
        [None, "АКЦИЯ"],
        _sec_row(f"Сбербанк ао, 10301481B, {SBER_ISIN}", qty_out=50, qty_planned=50, price=300.0, value_rub=15_000.0, board="Фондовый рынок"),
        _sec_row(f"Сбербанк ао, 10301481B, {SBER_ISIN}", qty_out=40, qty_planned=40, price=300.0, value_rub=12_000.0, board="Фондовый рынок"),
        [None, "ОБЛИГАЦИЯ"],
        _sec_row(f"ВИС Ф БП09, 1, {BOND1_ISIN}", qty_out=63, qty_planned=63, price=100.0, value_rub=63_000.0),
    ]
    p_sb = _build_xlsx(tmp_path / "same_board.xlsx", total_value_cells=[100_000.0], sec_body=body_same_board)
    with pytest.raises(ValueError, match="дубль позиции"):
        parse_vtb_report(p_sb)
    assert _upload(client, p_sb).status_code == 400

    # 4d) Одновременно лонг +100 и шорт -100 по одному ISIN -> отклонено
    body_ls = [
        [None, "АКЦИЯ"],
        _sec_row(f"Сбербанк ао, 10301481B, {SBER_ISIN}", qty_out=100, qty_planned=100, price=300.0, value_rub=30_000.0),
        _sec_row(f"Сбербанк ао, 10301481B, {SBER_ISIN}", qty_out=-100, qty_planned=-100, price=300.0, value_rub=-30_000.0),
        [None, "ОБЛИГАЦИЯ"],
        _sec_row(f"ВИС Ф БП09, 1, {BOND1_ISIN}", qty_out=90, qty_planned=90, price=100.0, value_rub=90_000.0),
    ]
    p_ls = _build_xlsx(tmp_path / "long_short_same.xlsx", total_value_cells=[100_000.0], sec_body=body_ls)
    with pytest.raises(ValueError, match="одновременно в длинной и короткой"):
        parse_vtb_report(p_ls)
    assert _upload(client, p_ls).status_code == 400
    assert any("одновременно" in m for m in validate_items(
        [{"isin": SBER_ISIN, "currency": "RUR", "value_rub": 30_000.0}],
        None,
        shorts=[{"isin": SBER_ISIN, "currency": "RUR", "value_rub": -30_000.0}],
    ))

    # 4e) Дубль короткой позиции -> отклонено
    body_dup_short = [
        [None, "АКЦИЯ"],
        _sec_row(f"Сбербанк ао, 10301481B, {SBER_ISIN}", qty_out=-10, qty_planned=-10, price=300.0, value_rub=-3_000.0),
        _sec_row(f"Сбербанк ао, 10301481B, {SBER_ISIN}", qty_out=-10, qty_planned=-10, price=300.0, value_rub=-3_000.0),
        [None, "ОБЛИГАЦИЯ"],
        _sec_row(f"ВИС Ф БП09, 1, {BOND1_ISIN}", qty_out=96, qty_planned=96, price=100.0, value_rub=96_000.0),
    ]
    p_ds = _build_xlsx(tmp_path / "dup_short.xlsx", total_value_cells=[100_000.0], sec_body=body_dup_short)
    with pytest.raises(ValueError, match="дубль"):
        parse_vtb_report(p_ds)

    # 4f) Противоречивый дубль валютной облигации (разные площадки, у одной есть value_rub, у другой None) -> отклонено
    hdr_fx_dup = list(DEFAULT_SEC_HEADER) + ["Номинал"]
    body_mixed_dup = [
        [None, "ОБЛИГАЦИЯ"],
        _sec_row(f"FX Bond, 1, {FX_BOND_ISIN}", qty_out=5, qty_planned=5, currency="USD", price=100.0, value_rub=45_000.0, board="Фондовый рынок") + [1000.0],
        _sec_row(f"FX Bond, 1, {FX_BOND_ISIN}", qty_out=2, qty_planned=2, currency="USD", price=100.0, value_rub=None, board="Внебиржевой рынок") + [1000.0],
    ]
    p_mixed = _build_xlsx(tmp_path / "mixed_dup.xlsx", total_value_cells=[75_000.0], sec_header=hdr_fx_dup, sec_body=body_mixed_dup)
    with pytest.raises(ValueError, match="противоречивая оценка"):
        parse_vtb_report(p_mixed)
    assert _upload(client, p_mixed).status_code == 400

    # БД не испортилась
    sber = next(r for r in db.get_portfolio(account_id="LAB-BS-1") if r["isin"] == SBER_ISIN)
    assert sber["quantity"] == pytest.approx(100.0)


# ---------------------------------------------------------------------------
# 5. Смещение шапки, заголовков и многолистовая книга
# ---------------------------------------------------------------------------


def test_shifted_header_title_col_blank_rows_and_cover_sheet(tmp_path):
    # 5a) 25 пустых строк сверху на ИИС-3: сохраняет account_id, account_type='iis3', report_date
    p_iis_shifted = _build_xlsx(
        tmp_path / "iis_shifted.xlsx",
        leading_blank_rows=25,
        header_text="Отчет Банка ВТБ (ПАО) за 10.12.2026 (на ведение ИИС)",
        agreement_id="LAB-IIS-1",
        agreement_desc="Договор на ведение индивидуального инвестиционного счета",
        subaccount_id="LAB-IIS-1",
        total_value_cells=[100_000.0],
        cash_total_rub=10_000.0,
    )
    rep = parse_vtb_report(p_iis_shifted)
    assert rep["account_id"] == "LAB-IIS-1"
    assert rep["account_type"] == "iis3"
    assert rep["report_date"] == "2026-12-10"
    assert rep["opened_at"] == "2025-04-12"
    assert len(rep["items"]) == 2
    assert validate_items(rep["items"], rep["total_value_rub"], cash_rub=rep["cash_rub"]) == []

    # 5b) Заголовок таблицы бумаг в колонке A (idx=0) + 3 пустые строки до шапки колонок + чужой 1-й лист Cover
    p_shift_all = _build_xlsx(
        tmp_path / "shift_all.xlsx",
        sheet_title="vtb_2026",
        extra_first_sheet="Cover",
        sec_title_col=0,
        sec_blank_before_header=3,
        total_value_col=0,
        total_value_cells=[100_000.0],
        cash_col_offset=0,
        cash_total_rub=10_000.0,
    )
    rep_s = parse_vtb_report(p_shift_all)
    assert len(rep_s["items"]) == 2
    assert rep_s["total_value_rub"] == pytest.approx(100_000.0)
    assert rep_s["cash_rub"] == pytest.approx(10_000.0)
    assert rep_s["cash_rub_only"] == pytest.approx(10_000.0)
    assert validate_items(rep_s["items"], rep_s["total_value_rub"], cash_rub=rep_s["cash_rub"]) == []


# ---------------------------------------------------------------------------
# 6. Итоговая оценка: 0.0, пропуск значения, изменённый регистр, 2 колонки, коридор
# ---------------------------------------------------------------------------


def test_total_value_case_two_cols_zero_missing_and_gap(tmp_path, monkeypatch):
    client = _make_client(monkeypatch, tmp_path)
    _seed_initial_bs(client, tmp_path)

    # 6a) Изменённый регистр «Оценка активов по курсу» при 5x расхождении -> распознаётся и отклоняется!
    p_case = _build_xlsx(
        tmp_path / "case_total.xlsx",
        total_value_label="Оценка активов по курсу",
        total_value_cells=[500_000.0],
        cash_total_rub=10_000.0,
    )
    rep_case = parse_vtb_report(p_case)
    assert rep_case["total_value_rub"] == pytest.approx(500_000.0)
    probs = validate_items(rep_case["items"], rep_case["total_value_rub"], cash_rub=rep_case["cash_rub"])
    assert probs and "не сходится" in probs[0]
    assert _upload(client, p_case).status_code == 400

    # 6b) Две колонки (входящая 500k, исходящая 100k) -> берёт последнюю 100k
    p_two = _build_xlsx(
        tmp_path / "two_totals.xlsx",
        total_value_cells=[500_000.0, 100_000.0],
        cash_total_rub=10_000.0,
    )
    rep_two = parse_vtb_report(p_two)
    assert rep_two["total_value_rub"] == pytest.approx(100_000.0)
    assert validate_items(rep_two["items"], rep_two["total_value_rub"], cash_rub=rep_two["cash_rub"]) == []

    # 6c) Строка «ОЦЕНКА активов по Курсу» присутствует, но значение пропущено -> ValueError / HTTP 400
    p_missing_num = _build_xlsx(
        tmp_path / "missing_total_num.xlsx",
        total_value_label="ОЦЕНКА активов по Курсу",
        total_value_cells=[None, "—"],
        cash_total_rub=10_000.0,
    )
    with pytest.raises(ValueError, match="итоговая сумма"):
        parse_vtb_report(p_missing_num)
    assert _upload(client, p_missing_num).status_code == 400

    # 6d) Пустой отчёт с зазором 15% (cash=85k, total=100k, items=[]) -> отклонён HTTP 400
    p_empty_gap = _build_xlsx(
        tmp_path / "empty_gap15.xlsx",
        header_text="Отчет Банка ВТБ (ПАО) за 11.12.2026 о сделках, операциях и состоянии счетов Клиента",
        total_value_cells=[100_000.0],
        cash_total_rub=85_000.0,
        sec_body=[],
    )
    assert _upload(client, p_empty_gap, confirm_empty=True).status_code == 400

    # 6e) Нулевой итог 0.0 и нулевые деньги 0.0 -> распознанный пустой отчёт: 409 -> confirm_empty=true -> 200
    p_zero = _build_xlsx(
        tmp_path / "zero_total.xlsx",
        header_text="Отчет Банка ВТБ (ПАО) за 12.12.2026 о сделках, операциях и состоянии счетов Клиента",
        total_value_cells=[0.0],
        cash_rows=[("RUR", 0.0)],
        cash_total_rub=0.0,
        sec_body=[],
    )
    rep_zero = parse_vtb_report(p_zero)
    assert rep_zero["total_value_rub"] == 0.0
    assert rep_zero["cash_rub"] == 0.0
    assert rep_zero["cash_rub_only"] == 0.0
    assert is_recognized_empty_report(rep_zero) is True
    assert validate_items(rep_zero["items"], rep_zero["total_value_rub"], cash_rub=rep_zero["cash_rub"]) == []

    r409 = _upload(client, p_zero, confirm_empty=False)
    assert r409.status_code == 409
    assert r409.json()["confirm_empty_required"] is True
    assert len(db.get_portfolio(account_id="LAB-BS-1")) == 2

    r200 = _upload(client, p_zero, confirm_empty=True)
    assert r200.status_code == 200
    assert db.get_portfolio(account_id="LAB-BS-1") == []


# ---------------------------------------------------------------------------
# 7. План без оценки, коллизии префиксов, иностранная акция без value_rub
# ---------------------------------------------------------------------------


def test_planned_qty_without_planned_value_and_prefix_collisions(tmp_path, monkeypatch):
    client = _make_client(monkeypatch, tmp_path)
    _seed_initial_bs(client, tmp_path)

    # 7a) Нет колонки qty_out, только qty_planned + value_rub -> обе бумаги сохраняются (не исчезают!)
    hdr_only_planned = [
        None,
        "Наименование ценной бумаги, № гос. регистрации, ISIN",
        "Плановый исходящий остаток (шт)",
        "Валюта",
        "Цена закрытия на конец периода",
        "Оценка исходящего остатка (руб.)",
    ]
    body_only_planned = [
        [None, "АКЦИЯ"],
        [None, f"Сбербанк ао, 10301481B, {SBER_ISIN}", 100.0, "RUR", 300.0, 30_000.0],
        [None, "ОБЛИГАЦИЯ"],
        [None, f"ВИС Ф БП09, 4B02-09-00554-R-001P, {BOND1_ISIN}", 60.0, "RUR", 100.0, 60_000.0],
    ]
    p_only_p = _build_xlsx(
        tmp_path / "only_planned.xlsx",
        total_value_cells=[100_000.0],
        cash_total_rub=10_000.0,
        sec_header=hdr_only_planned,
        sec_body=body_only_planned,
    )
    rep_p = parse_vtb_report(p_only_p)
    assert len(rep_p["items"]) == 2
    assert validate_items(rep_p["items"], rep_p["total_value_rub"], cash_rub=rep_p["cash_rub"]) == []

    # 7b) Частичная сделка T+1 (qty_out=40, qty_planned=50) БЕЗ value_planned -> безопасная ошибка (400), не потеря!
    body_t1_no_vp = [
        [None, "АКЦИЯ"],
        _sec_row(f"Сбербанк ао, 10301481B, {SBER_ISIN}", qty_out=40.0, qty_planned=50.0, price=300.0, value_rub=12_000.0),
        [None, "ОБЛИГАЦИЯ"],
        _sec_row(f"ВИС Ф БП09, 1, {BOND1_ISIN}", qty_out=75.0, qty_planned=75.0, price=100.0, value_rub=75_000.0),
    ]
    p_t1_err = _build_xlsx(tmp_path / "t1_no_vp.xlsx", total_value_cells=[100_000.0], sec_body=body_t1_no_vp)
    with pytest.raises(ValueError, match="оценки планового остатка"):
        parse_vtb_report(p_t1_err)
    assert _upload(client, p_t1_err).status_code == 400
    assert sorted(r["isin"] for r in db.get_portfolio(account_id="LAB-BS-1")) == sorted([SBER_ISIN, BOND1_ISIN])

    # 7c) Покупка с нуля (qty_out=0, qty_planned=50) БЕЗ value_planned -> ошибка, не потеря!
    body_t1_zero_out = [
        [None, "АКЦИЯ"],
        _sec_row(f"Сбербанк ао, 10301481B, {SBER_ISIN}", qty_out=0.0, qty_planned=50.0, price=300.0, value_rub=0.0),
        [None, "ОБЛИГАЦИЯ"],
        _sec_row(f"ВИС Ф БП09, 1, {BOND1_ISIN}", qty_out=75.0, qty_planned=75.0, price=100.0, value_rub=75_000.0),
    ]
    p_t1_z = _build_xlsx(tmp_path / "t1_zero_out.xlsx", total_value_cells=[100_000.0], sec_body=body_t1_zero_out)
    with pytest.raises(ValueError, match="оценки планового остатка"):
        parse_vtb_report(p_t1_z)
    assert _upload(client, p_t1_z).status_code == 400

    # 7d) Сделка T+1 С колонкой «Оценка планового исходящего остатка (руб.)» -> работает штатно!
    hdr_with_vp = list(DEFAULT_SEC_HEADER) + ["Оценка планового исходящего остатка (руб.)"]
    body_t1_ok = [
        [None, "АКЦИЯ"],
        _sec_row(f"Сбербанк ао, 10301481B, {SBER_ISIN}", qty_out=40.0, qty_planned=50.0, price=300.0, value_rub=12_000.0) + [15_000.0],
        [None, "ОБЛИГАЦИЯ"],
        _sec_row(f"ВИС Ф БП09, 1, {BOND1_ISIN}", qty_out=75.0, qty_planned=75.0, price=100.0, value_rub=75_000.0) + [75_000.0],
    ]
    p_t1_ok = _build_xlsx(
        tmp_path / "t1_with_vp.xlsx",
        header_text="Отчет Банка ВТБ (ПАО) за 10.12.2026 о сделках, операциях и состоянии счетов Клиента",
        total_value_cells=[100_000.0],
        sec_header=hdr_with_vp,
        sec_body=body_t1_ok,
    )
    rep_ok = parse_vtb_report(p_t1_ok)
    sber = next(i for i in rep_ok["items"] if i["isin"] == SBER_ISIN)
    assert sber["quantity"] == 50.0 and sber["value_rub"] == pytest.approx(15_000.0)
    assert validate_items(rep_ok["items"], rep_ok["total_value_rub"], cash_rub=rep_ok["cash_rub"]) == []
    assert _upload(client, p_t1_ok).status_code == 200

    # 7e) Коллизия префиксов: «Валюта расчётов» побеждает «Валюту номинала», «Цена закрытия» побеждает «Цену приобретения»
    hdr_prefix = [
        None,
        "Наименование ценной бумаги, № гос. регистрации, ISIN",
        "Исходящий остаток (шт)",
        "Плановый исходящий остаток (шт)",
        "Валюта номинала",
        "Валюта расчётов",
        "Цена приобретения",
        "Цена закрытия на конец периода",
        "Оценка исходящего остатка (в валюте)",
    ]
    body_prefix = [
        [None, "АКЦИЯ"],
        [None, f"RU Stock, 001, {SBER_ISIN}", 10.0, 10.0, "USD", "RUR", 150.0, 220.0, 2_200.0],
    ]
    p_pref = _build_xlsx(
        tmp_path / "prefix_ok.xlsx",
        total_value_cells=[12_200.0],
        cash_total_rub=10_000.0,
        sec_header=hdr_prefix,
        sec_body=body_prefix,
    )
    rep_pref = parse_vtb_report(p_pref)
    assert rep_pref["items"][0]["currency"] == "RUR"
    assert rep_pref["items"][0]["report_price"] == pytest.approx(220.0)
    assert rep_pref["items"][0]["value_rub"] == pytest.approx(2_200.0)

    # 7f) Иностранная акция (USD) только с value_ccy -> НЕ записывает USD как RUB, отклоняется validate_items!
    hdr_fx_stock = [
        None,
        "Наименование ценной бумаги, № гос. регистрации, ISIN",
        "Исходящий остаток (шт)",
        "Плановый исходящий остаток (шт)",
        "Валюта расчётов",
        "Цена закрытия на конец периода",
        "Оценка исходящего остатка (в валюте)",
    ]
    body_fx_stock = [
        [None, "АКЦИЯ"],
        [None, f"USD Stock, 001, {USD_STOCK_ISIN}", 10.0, 10.0, "USD", 220.0, 2_200.0],
    ]
    p_fx = _build_xlsx(
        tmp_path / "fx_stock_no_rub.xlsx",
        total_value_cells=[12_200.0],
        cash_total_rub=10_000.0,
        sec_header=hdr_fx_stock,
        sec_body=body_fx_stock,
    )
    rep_fx = parse_vtb_report(p_fx)
    assert rep_fx["items"][0]["value_rub"] is None
    assert any("не распознана оценка" in m for m in validate_items(rep_fx["items"], rep_fx["total_value_rub"], cash_rub=rep_fx["cash_rub"]))
    assert _upload(client, p_fx).status_code == 400


# ---------------------------------------------------------------------------
# 8. Денежный остаток: без «Плановый», с подшапкой «Итого», без известной колонки
# ---------------------------------------------------------------------------


def test_cash_table_without_planned_subheader_and_unknown_column(tmp_path):
    # 8a) Без «Плановый», без подшапки -> берёт «Исходящий остаток денежных средств» (не 0.0!)
    p_no_planned = _build_xlsx(
        tmp_path / "cash_no_planned.xlsx",
        total_value_cells=[100_000.0],
        cash_has_planned_header=False,
        cash_rows=[("RUR", 10_000.0)],
        cash_total_rub=10_000.0,
    )
    rep = parse_vtb_report(p_no_planned)
    assert rep["cash_rub"] == pytest.approx(10_000.0)
    assert rep["cash_by_currency"] == {"RUR": 10_000.0}
    assert rep["cash_rub_only"] == pytest.approx(10_000.0)

    # 8b) Без «Плановый», с многоколоночной подшапкой (как в test_vtb_parser.py) -> берёт правое «Итого»
    rows_sub = [
        (None, "Отчёт об остатках денежных средств"),
        (None, "Валюта", "Входящий остаток денежных средств", None, None, "Исходящий остаток денежных средств"),
        (None, None, "Основной рынок", "Срочный рынок", "Внебирж. рынок", "Итого", "Основной рынок", "Срочный рынок", "Внебирж. рынок", "Итого"),
        (None, "RUR", 500.0, 0.0, 0.0, 500.0, 1_500.0, 0.0, 0.0, 1_500.0),
        (None, "CNY", 100.0, 0.0, 0.0, 100.0, 200.0, 0.0, 0.0, 200.0),
        (None, "Сумма денежных средств (в рублях РФ по Курсу)", 1_700.0, 0.0, 0.0, 1_700.0, 3_900.0, 0.0, 0.0, 3_900.0),
    ]
    assert _extract_cash(rows_sub) == pytest.approx(3_900.0)
    assert _extract_cash_rub_only(rows_sub) == pytest.approx(1_500.0)
    assert _extract_cash_by_currency(rows_sub) == {"RUR": 1_500.0, "CNY": 200.0}

    # 8c) Таблица есть, но нет ни «Плановый», ни «Исходящий» -> cash_rub_only = None (НЕ ложный 0.0!)
    rows_unknown_col = [
        (None, "Отчёт об остатках денежных средств"),
        (None, "Валюта", "Входящий остаток денежных средств", "Непонятная колонка"),
        (None, "RUR", 10_000.0, 10_000.0),
        (None, "Сумма денежных средств (в рублях РФ по Курсу)", 10_000.0, 10_000.0),
    ]
    assert _extract_cash(rows_unknown_col) == pytest.approx(10_000.0)
    assert _extract_cash_rub_only(rows_unknown_col) is None

    # 8d) Только валюта CNY без строки RUR -> по-прежнему 0.0 (рублей действительно нет)
    rows_only_cny = [
        (None, "Отчёт об остатках денежных средств"),
        (None, "Валюта", "Входящий остаток денежных средств", "Плановый исходящий остаток"),
        (None, "CNY", 355.16, 355.16),
        (None, "Сумма денежных средств (в рублях РФ по Курсу)", 4_400.0, 4_400.0),
    ]
    assert _extract_cash_rub_only(rows_only_cny) == 0.0
