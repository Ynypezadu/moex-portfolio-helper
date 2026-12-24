"""Юани не рубли (19.11.2026): парсер отдаёт рубли отдельно, free_money тратит только рубли. Синтетический отчёт, без личных данных."""
from __future__ import annotations

import re
import zipfile
from datetime import date

import pytest

import bond_picker as bp
import vtb_parser

TODAY = date(2026, 11, 12)


def _cash_rows(with_cny: bool = True, with_rur: bool = True) -> list[tuple]:
    pad = lambda *cells: tuple(cells)  # noqa: E731
    header = [None, "Валюта", "Входящий остаток денежных средств"] + [None] * 31 + ["Плановый\nисходящий остаток"]
    sub = [None] * 35

    def line(label, incoming, planned):
        r = [None] * 35
        r[1], r[2], r[10], r[34] = label, incoming, incoming, planned
        return tuple(r)

    total = [None] * 35
    total[1], total[2], total[34] = "Сумма денежных средств\n(в рублях РФ по Курсу)", 24413.5375, 4453.6375
    rows = [pad(None, "Отчёт об остатках денежных средств"), tuple(header), tuple(sub)]
    if with_rur:
        rows.append(line("RUR", 20040.63, 80.73))
    if with_cny:
        rows.append(line("CNY", 355.16, 355.16))
    rows += [tuple(total), (), pad(None, "Движение денежных средств")]
    return rows


def test_parser_returns_total_rubles_only_and_by_currency():
    rows = _cash_rows()
    assert vtb_parser._extract_cash(rows) == pytest.approx(4453.6375)          # итог как был (стоимость счёта)
    assert vtb_parser._extract_cash_rub_only(rows) == pytest.approx(80.73)
    assert vtb_parser._extract_cash_by_currency(rows) == {"RUR": 80.73, "CNY": 355.16}


def test_parser_only_currency_means_zero_rubles_and_missing_table_means_none():
    rows = _cash_rows(with_rur=False)
    assert vtb_parser._extract_cash_rub_only(rows) == 0.0
    assert vtb_parser._extract_cash_rub_only([(None, "Что-то другое")]) is None
    assert vtb_parser._extract_cash_by_currency([(None, "Что-то другое")]) == {}


def test_parse_vtb_report_keys(monkeypatch, tmp_path):
    monkeypatch.setattr(vtb_parser, "_parse_securities", lambda rows: ([], []))
    monkeypatch.setattr(vtb_parser, "_check_report_size", lambda p: None)
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "brokerage_report"
    for r in _cash_rows():
        ws.append(list(r))
    path = tmp_path / "r.xlsx"
    wb.save(path)
    res = vtb_parser.parse_vtb_report(path)
    assert res["cash_rub"] == pytest.approx(4453.6375)
    assert res["cash_rub_only"] == pytest.approx(80.73)
    assert res["cash_by_currency"] == {"RUR": 80.73, "CNY": 355.16}


def test_vtb_ignores_wrong_dimensions_and_closes_workbook(monkeypatch, tmp_path):
    from openpyxl import Workbook

    original = tmp_path / "original.xlsx"
    path = tmp_path / "bad-dimensions.xlsx"
    wb = Workbook()
    wb.active.title = "brokerage_report"
    for row in _cash_rows():
        wb.active.append(row)
    wb.save(original)
    wb.close()

    with zipfile.ZipFile(original) as src, zipfile.ZipFile(path, "w") as out:
        for name in src.namelist():
            content = src.read(name)
            if name == "xl/worksheets/sheet1.xml":
                content, replacements = re.subn(rb'<dimension ref="[^"]+"', b'<dimension ref="A1:A1"', content)
                assert replacements == 1
            out.writestr(name, content)

    closed = []
    open_workbook = vtb_parser.load_workbook

    def open_and_watch(*args, **kwargs):
        assert kwargs["read_only"]
        book = open_workbook(*args, **kwargs)
        close = book.close

        def record_close():
            closed.append(True)
            close()

        book.close = record_close
        return book

    monkeypatch.setattr(vtb_parser, "load_workbook", open_and_watch)
    monkeypatch.setattr(vtb_parser, "_parse_securities", lambda rows: ([], []))
    assert vtb_parser.parse_vtb_report(path)["cash_by_currency"] == {"RUR": 80.73, "CNY": 355.16}
    assert closed == [True]
    monkeypatch.setattr(vtb_parser, "MAX_ROWS", 2)
    with pytest.raises(ValueError, match="слишком много строк"):
        vtb_parser.parse_vtb_report(path)
    assert closed == [True, True]


def test_vtb_trades_with_missing_trailing_cells(tmp_path):
    from openpyxl import Workbook, load_workbook

    path = tmp_path / "short-rows.xlsx"
    wb = Workbook()
    sheet = wb.active
    sheet.title = "brokerage_report"
    security = "Сбербанк, RU0009029540"
    rows = [
        (None, "Отчёт об остатках ценных бумаг"),
        (None, "Наименование ценной бумаги", "Валюта", "Исходящий остаток шт",
         "Оценка исходящего остатка в рублях", "Дата выплаты купона"),
        (None, "АКЦИЯ"),
        (None, security, "RUR", 2, 500),
        (None, "ИТОГО"),
        (None, "Наименование ценной бумаги", "Количество", "Цена", "Вид сделки", "Дата", "№ сделки"),
        (None, security, 1, 100),  # цена и количество есть, ячейка вида сделки отсутствует в XML
        (None, security, 2, 250, "Покупка"),  # отсутствуют дата и номер
        (None, security, 3, 251, "Продажа", "   "),
        (None, security, 4, 252, "Продажа", "26.11.2026 12:00", "007"),
        (None, security, 4, 252, "Продажа", "26.11.2026 12:00", "007"),
    ]
    for row in rows:
        sheet.append(row)
    wb.save(path)
    wb.close()

    streamed = load_workbook(path, read_only=True, data_only=True)
    try:
        streamed.active.reset_dimensions()
        lengths = [len(row) for row in streamed.active.values]
        assert lengths[6:9] == [4, 5, 6]
    finally:
        streamed.close()

    result = vtb_parser.parse_vtb_report(path)
    assert len(result["items"]) == 1 and result["items"][0]["coupon_date"] is None
    assert result["trades"] == [
        {"isin": "RU0009029540", "kind": "buy", "qty": 2.0, "price": 250.0, "date": None},
        {"isin": "RU0009029540", "kind": "sell", "qty": 3.0, "price": 251.0, "date": None},
        {"isin": "RU0009029540", "kind": "sell", "qty": 4.0, "price": 252.0, "date": "2026-11-26"},
    ]


def test_free_money_uses_rubles_only_when_present():
    acc = {"cash_rub": 4453.64, "cash_rub_only": 80.73, "report_date": "2026-11-10"}
    assert bp.free_money(acc, [], TODAY)["cash_rub"] == pytest.approx(80.73)
    zero = {"cash_rub": 4453.64, "cash_rub_only": 0.0, "report_date": "2026-11-10"}   # 0 — это «рублей нет», не «ключа нет»
    assert bp.free_money(zero, [], TODAY)["cash_rub"] == 0.0


def test_free_money_old_account_state_without_new_key_still_works():
    acc = {"cash_rub": 50_000, "report_date": "2026-11-10"}
    assert bp.free_money(acc, [], TODAY)["cash_rub"] == 50_000
    assert bp.free_money({"cash_rub": 50_000, "cash_rub_only": None, "report_date": "2026-11-10"}, [], TODAY)["cash_rub"] == 50_000
