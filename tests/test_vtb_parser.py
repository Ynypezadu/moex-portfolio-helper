"""Тесты парсера ВТБ (vtb_parser.py): БС vs ИИС-3, дата открытия, отказ на субсчёт с '/', 1-дневные и периодные отчёты."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from openpyxl import Workbook
import pytest

from vtb_parser import parse_vtb_report, validate_items


def _write_vtb_xlsx(
    path: Path,
    *,
    header: str = "Отчет Банка ВТБ (ПАО) за период с 01.12.2026 по 07.12.2026 о сделках, операциях и состоянии счетов Клиента",
    agreement_id: str = "DEMOBS",
    agreement_desc: str = "о предоставлении услуг на финансовых рынках",
    opened_at: object = "12.04.2025",
    subaccount_id: str = "DEMOBS",
    cash_rur: float = 1_000.0,
) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = "brokerage_report"
    ws.append([None, header])
    ws.append([])
    ws.append([None, "Клиент:", "Иванов И. И."])
    ws.append([])
    ws.append([None, "№ и дата Соглашения", agreement_id])
    ws.append([])
    ws.append([None, agreement_desc, opened_at])
    ws.append([None, "№ субсчета:", subaccount_id])
    ws.append([None, "Дата формирования отчета", datetime(2026, 12, 8, 0, 0)])
    ws.append([])
    ws.append([None, "Отчёт об остатках денежных средств"])
    ws.append([None, "Валюта", "Входящий остаток денежных средств", None, None, "Исходящий остаток денежных средств"])
    ws.append([None, None, "Основной рынок", "Срочный рынок", "Внебирж. рынок", "Итого", "Основной рынок", "Срочный рынок", "Внебирж. рынок", "Итого"])
    ws.append([None, "RUR", cash_rur, 0.0, 0.0, cash_rur, cash_rur, 0.0, 0.0, cash_rur])
    ws.append([None, "Сумма денежных средств (в рублях РФ по Курсу)", cash_rur, 0.0, 0.0, cash_rur, cash_rur, 0.0, 0.0, cash_rur])
    ws.append([])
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
    ws.append([None, "АКЦИЯ"])
    ws.append([None, "Сбербанк ао, 10301481B, RU0009029540", "Фондовый рынок ПАО «Московская биржа»", 10.0, 0.0, 10.0, 10.0, "RUR", 300.0, 0.0, 3_000.0])
    ws.append([None, "ОБЛИГАЦИЯ"])
    ws.append([None, "ВИС Ф БП09, 4B02-09-00554-R-001P, RU000A10C634", "Фондовый рынок ПАО «Московская биржа»", 5.0, 0.0, 5.0, 5.0, "RUR", 100.0, 10.0, 5_050.0])
    wb.save(path)
    return path


def test_parse_broker_vs_iis3_and_rejects_slash_subaccount(tmp_path):
    bs_path = _write_vtb_xlsx(tmp_path / "bs.xlsx")
    rep_bs = parse_vtb_report(bs_path)
    assert rep_bs["account_id"] == "DEMOBS"
    assert rep_bs["subaccount_id"] == "DEMOBS"
    assert rep_bs["account_type"] == "broker"
    assert rep_bs["opened_at"] == "2025-04-12"
    assert rep_bs["period_from"] == "2026-12-01"
    assert rep_bs["report_date"] == "2026-12-07"
    assert rep_bs["cash_rub"] == pytest.approx(1_000.0)
    assert len(rep_bs["items"]) == 2
    assert validate_items(rep_bs["items"], rep_bs.get("total_value_rub"), cash_rub=rep_bs["cash_rub"]) == []

    iis_path = _write_vtb_xlsx(
        tmp_path / "iis.xlsx",
        header="Отчет Банка ВТБ (ПАО) за 07.12.2026 (на ведение ИИС)",
        agreement_id="DEMOIS",
        agreement_desc="Договор на ведение индивидуального инвестиционного счета",
        opened_at=datetime(2026, 2, 10, 0, 0),
        subaccount_id="DEMOIS",
        cash_rur=25_000.0,
    )
    rep_iis = parse_vtb_report(iis_path)
    assert rep_iis["account_id"] == "DEMOIS"
    assert rep_iis["subaccount_id"] == "DEMOIS"
    assert rep_iis["account_type"] == "iis3"
    assert rep_iis["opened_at"] == "2026-02-10"
    assert rep_iis["period_from"] == "2026-12-07"
    assert rep_iis["report_date"] == "2026-12-07"
    assert rep_iis["cash_rub"] == pytest.approx(25_000.0)

    slash_sub_path = _write_vtb_xlsx(tmp_path / "slash_sub.xlsx", subaccount_id="DEMOBS/DEMOIS")
    with pytest.raises(ValueError, match="не поддерживается"):
        parse_vtb_report(slash_sub_path)

    slash_agr_path = _write_vtb_xlsx(tmp_path / "slash_agr.xlsx", agreement_id="DEMOBS/01", subaccount_id="DEMOBS")
    with pytest.raises(ValueError, match="не поддерживается"):
        parse_vtb_report(slash_agr_path)


def test_parse_demo_vtb_reports():
    examples = Path(__file__).resolve().parent.parent / "examples"
    for fname, acc_id, acc_type in [
        ("demo_vtb_bs.xlsx", "DEMOBS", "broker"),
        ("demo_vtb_iis.xlsx", "DEMOIS", "iis3"),
    ]:
        sample = examples / fname
        assert sample.exists(), f"Missing {sample}"
        rep = parse_vtb_report(sample)
        assert rep["account_id"] == acc_id
        assert rep["account_type"] == acc_type
        assert validate_items(rep["items"], rep.get("total_value_rub"), cash_rub=rep.get("cash_rub"), shorts=rep.get("shorts")) == []


def test_parse_cash_movements_extracts_comment_currency_and_skips_internal(tmp_path):
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.append([None, "Отчет Банка ВТБ (ПАО) за период с 01.01.2026 по 06.12.2026 о сделках, операциях и состоянии счетов Клиента"])
    ws.append([None, "№ и дата Соглашения", "DEMOIS2"])
    ws.append([None, "Договор на ведение индивидуального инвестиционного счета", "12.04.2025"])
    ws.append([None, "Движение денежных средств"])
    ws.append(["10.02.2026", 400_000.0, "RUR", "Зачисление денежных средств", "Пополнение ИИС"])
    ws.append(["12.03.2026", 2_000.0, "RUR", "Пополнение ИИС"])
    ws.append(["13.03.2026", 10_000.0, "RUR", "Перевод ДС между площадками"])
    ws.append(["14.03.2026", 50_000.0, "RUR", "Поступление ДС при погашении облигаций"])
    ws.append([None, "Отчёт об остатках ценных бумаг"])
    ws.append([None, "Наименование ценной бумаги, № гос. регистрации, ISIN", "Площадка", "Входящий остаток (шт)", "Изменение за период", "Исходящий остаток (шт)", "Плановый исходящий остаток (шт)", "Валюта", "Цена закрытия на конец периода", "НКД", "Оценка исходящего остатка (руб.)"])
    p = tmp_path / "cm.xlsx"
    wb.save(p)
    rep = parse_vtb_report(p)
    ext = rep["cash_movements"]["external"]
    assert len(ext) == 2
    assert ext[0] == {"date": "2026-02-10", "amount": 400_000.0, "currency": "RUR", "comment": "Зачисление денежных средств Пополнение ИИС"}
    assert ext[1] == {"date": "2026-03-12", "amount": 2_000.0, "currency": "RUR", "comment": "Пополнение ИИС"}
