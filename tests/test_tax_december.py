"""Тесты декабрьского зачёта убытков (tax_december.py) и подключения снимка цен входа."""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

from openpyxl import Workbook
import pytest
from fastapi.testclient import TestClient

import app as app_module
import db
import tax_december as td


@pytest.fixture(autouse=True)
def _tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "tax.db")
    import tg_notifier
    monkeypatch.setattr(tg_notifier, "TG_BOT_TOKEN", "")


def _seed_snapshot_and_portfolio():
    db.save_portfolio([
        {"isin": "RU000A1", "secid": "PLZL", "name": "Полюс", "sec_type": "stock",
         "quantity": 10, "currency": "RUR", "value_rub": 12_000.0},
        {"isin": "RU000A2", "secid": "SBER", "name": "Сбербанк", "sec_type": "stock",
         "quantity": 5, "currency": "RUR", "value_rub": 1_000.0},
        {"isin": "RU000A3", "secid": "LKOH", "name": "Лукойл", "sec_type": "stock",
         "quantity": 10, "currency": "RUR", "value_rub": 75_000.0},
    ])
    db.set_state(td.ENTRY_SNAPSHOT_KEY, {
        "as_of": "2026-12-04",
        "source": "vtb_app_screenshots",
        "positions": [
            # Совпадение по isin, qty совпало: 12 000 vs 20 000 -> -40%, убыток 8 000
            {"isin": "RU000A1", "secid": "PLZL", "qty": 10, "cost_rub": 20_000.0, "avg_price_rub": 2_000.0},
            # Fallback по secid, qty изменилось (было 10, стало 5): cost = 5 * 300 = 1 500 -> -33.3%, убыток 500
            {"isin": "RU_OLD_ISIN", "secid": "SBER", "qty": 10, "cost_rub": 3_000.0, "avg_price_rub": 300.0},
            # В плюсе -> не попадает
            {"isin": "RU000A3", "secid": "LKOH", "qty": 10, "cost_rub": 70_000.0, "avg_price_rub": 7_000.0},
            # Проданной бумаги нет в текущем портфеле -> игнорируется
            {"isin": "RU000GONE", "secid": "GONE", "qty": 5, "cost_rub": 10_000.0, "avg_price_rub": 2_000.0},
        ],
    })


def test_losers_from_snapshot_matches_scales_and_sorts():
    assert td.losers_from_snapshot(2026) is None
    _seed_snapshot_and_portfolio()
    assert td.losers_from_snapshot(2025) is None  # другой год снимка — молчим

    res = td.losers_from_snapshot(2026)
    assert res is not None
    losers, as_of = res
    assert as_of == "2026-12-04"
    assert [r["secid"] for r in losers] == ["PLZL", "SBER"]
    assert losers[0]["loss_rub"] == pytest.approx(8_000.0)
    assert losers[0]["pct"] == pytest.approx(-40.0)
    assert losers[1]["loss_rub"] == pytest.approx(500.0)
    assert losers[1]["pct"] == pytest.approx((1000.0 / 1500.0 - 1) * 100)


def test_panel_shows_snapshot_immediately_before_dec8_and_renders_caption(monkeypatch):
    assert td.panel(date(2026, 11, 30)) is None
    _seed_snapshot_and_portfolio()
    # До первого запуска run() 8 декабря STATE_KEY пуст, но карточка уже видит снимок без сети
    p = td.panel(date(2026, 12, 4))
    assert p is not None
    assert p["source"] == "snapshot"
    assert p["snapshot_date"] == "04.12"
    assert [r["secid"] for r in p["losers"]] == ["PLZL", "SBER"]

    monkeypatch.setattr(app_module, "auth_dependency", lambda request: None)
    monkeypatch.setattr(app_module.tax_december, "panel", lambda **kwargs: p)
    client = TestClient(app_module.app)
    html = client.get("/").text
    assert "В минусе от цены входа (снимок 04.12, по облигациям без учёта купонов):" in html
    assert "Полюс" in html


def test_run_prefers_snapshot_over_ytd_and_falls_back(monkeypatch):
    _seed_snapshot_and_portfolio()
    sent: list[str] = []
    monkeypatch.setattr(td, "send_telegram_text", lambda t, **kw: sent.append(t) or True)
    monkeypatch.setattr(td, "losers_since_new_year", lambda y: (_ for _ in ()).throw(AssertionError("не должны звать YTD")))

    res = td.run(date(2026, 12, 8))
    assert res["sent"] == ["first"]
    assert len(sent) == 1
    assert "В минусе от цены входа (снимок 04.12):" in sent[0]
    assert "Полюс -40% (≈8 000 ₽)" in sent[0]
    st = db.get_state(td.STATE_KEY)["2026"]
    assert st["source"] == "snapshot" and st["snapshot_date"] == "2026-12-04"

    # Без снимка — прежний YTD путь
    db.set_state(td.ENTRY_SNAPSHOT_KEY, None)
    db.set_state(td.STATE_KEY, None)
    sent.clear()
    monkeypatch.setattr(td, "losers_since_new_year", lambda y: [{"name": "Газпром", "secid": "GAZP", "pct": -15.0, "loss_rub": 4000.0}])
    res2 = td.run(date(2026, 12, 8))
    assert res2["sent"] == ["first"]
    assert "Сильнее всего подешевели с начала года: Газпром" in sent[0]
    st2 = db.get_state(td.STATE_KEY)["2026"]
    assert st2["source"] == "ytd" and "snapshot_date" not in st2


def _make_vtb_tax_xlsx(
    path: Path,
    *,
    sheet_title: str = "Сводный налоговый отчет",
    period_start: object = datetime(2026, 1, 1),
    period_end: object = datetime(2026, 12, 4),
    base_13: float = 100_000.0,
    accrued_13: float = 13_000.0,
    paid_13: float = 15_000.0,
    base_15: float = 0.0,
    accrued_15: float = 0.0,
    paid_15: float = 0.0,
    div_paid: float = 1_200.0,
) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = sheet_title
    ws.append([None, "Отчет о расчете налогооблагаемой базы физического лица"])
    ws.append([None, "Клиент: Иванов Иван Иванович, лицевой счет 30601810999999999999"])
    ws.append([None, "Паспорт: 65 10, №123456"])
    ws.append([None, "Налоговый период", "с", period_start, "по", period_end])
    ws.append([None, "Информация по Брокеру"])
    ws.append([None, "Налогооблагаемый доход, руб.:", round(base_13 + base_15, 2)])
    ws.append([None, "по ставке", "13%"])
    ws.append([None, "Общая налогооблагаемая база:", base_13])
    ws.append([None, "Начисленный налог, руб.:", accrued_13])
    ws.append([None, "Уплаченный налог, руб.:", paid_13])
    if paid_13 >= accrued_13:
        ws.append([None, "Налог к возврату, руб.:", round(paid_13 - accrued_13, 2)])
    else:
        ws.append([None, "Налог к уплате, руб.:", round(accrued_13 - paid_13, 2)])
    ws.append([None, "по ставке", "15%"])
    ws.append([None, "Общая налогооблагаемая база:", base_15])
    ws.append([None, "Начисленный налог, руб.:", accrued_15])
    ws.append([None, "Уплаченный налог, руб.:", paid_15])
    ws.append([None, "Налог к уплате, руб.:", round(max(0.0, accrued_15 - paid_15), 2)])
    ws.append([None, "Сводная информация Депозитария"])
    ws.append([None, "Информация по Депозитарию"])
    ws.append([None, "Начисленный налог, руб.:", div_paid + 5.0])
    ws.append([None, "Уплаченный налог, руб.:", div_paid])
    ws.append([None, "Расчет финансового результата (FIFO)"])
    wb.save(path)
    return path


def test_parse_tax_report_synthetic_and_privacy(tmp_path):
    p = _make_vtb_tax_xlsx(tmp_path / "tax.xlsx", period_start="01.01.2026", period_end="2026-12-04",
                           base_13=100_000.0, accrued_13=13_000.0, paid_13=15_000.0,
                           base_15=50_000.0, accrued_15=7_500.0, paid_15=0.0, div_paid=1_200.0)
    parsed = td.parse_tax_report(p)
    assert parsed["year"] == 2026
    assert parsed["period_start"] == "2026-01-01"
    assert parsed["period_end"] == "2026-12-04"
    assert parsed["taxable_base_rub"] == pytest.approx(150_000.0)
    assert parsed["tax_accrued_rub"] == pytest.approx(20_500.0)
    assert parsed["tax_paid_rub"] == pytest.approx(15_000.0)
    assert parsed["tax_to_refund_rub"] == pytest.approx(2_000.0)
    assert parsed["tax_to_pay_rub"] == pytest.approx(7_500.0)
    assert parsed["rate_15_base_rub"] == pytest.approx(50_000.0)
    assert parsed["dividends_tax_rub"] == pytest.approx(1_200.0)
    serialized = str(parsed)
    for pii in ("Иванов", "30601810", "123456", "Паспорт"):
        assert pii not in serialized

    # Поддержка Excel serial dates и определение по заголовку без имени листа
    p_serial = _make_vtb_tax_xlsx(tmp_path / "tax_serial.xlsx", sheet_title="Лист1", period_start=46023, period_end=46360)
    parsed_serial = td.parse_tax_report(p_serial)
    assert parsed_serial["period_start"] == "2026-01-01"
    assert parsed_serial["period_end"] == "2026-12-04"


def test_reject_non_tax_and_older_report(tmp_path):
    bad = tmp_path / "not_tax.xlsx"
    wb = Workbook()
    wb.active.append(["Брокерский отчёт", "Остатки"])
    wb.save(bad)
    with pytest.raises(ValueError):
        td.parse_tax_report(bad)

    newer = _make_vtb_tax_xlsx(tmp_path / "new.xlsx", period_end=datetime(2026, 12, 10))
    older = _make_vtb_tax_xlsx(tmp_path / "old.xlsx", period_end=datetime(2026, 12, 4))
    saved = td.import_tax_report(newer)
    assert saved["period_end"] == "2026-12-10"
    assert "uploaded_at" in saved
    with pytest.raises(ValueError):
        td.import_tax_report(older)


def test_build_action_plan_rules():
    losers = [
        {"name": "ВЭБ-лиз1Р", "secid": "VEB1", "sec_type": "bond", "quantity": 10, "pct": -95.0,
         "value_rub": 500.0, "loss_rub": 9_500.0},
        {"name": "ОФЗ 26238", "secid": "SU26238", "sec_type": "bond", "quantity": 20, "pct": -30.0,
         "value_rub": 12_000.0, "loss_rub": 5_000.0},
        {"name": "Мелочь", "secid": "TINY", "sec_type": "stock", "quantity": 1, "pct": -20.0,
         "value_rub": 2_000.0, "loss_rub": 500.0},  # 500*0.13=65 - 2.4 = 62.6 < 100 -> отсекается
        {"name": "Газпром", "secid": "GAZP", "sec_type": "stock", "quantity": 100, "pct": -40.0,
         "value_rub": 12_000.0, "loss_rub": 8_000.0},
    ]

    # Нулевой налог
    zero_plan = td.build_action_plan({"taxable_base_rub": 0.0, "tax_accrued_rub": 0.0, "tax_paid_rub": 0.0}, losers)
    assert zero_plan["needed"] is False
    assert zero_plan["items"] == []
    assert zero_plan["est_net_save_rub"] == 0.0

    # Ограниченная база: 12 000 ₽ -> берём sell_only VEB1 (9 500), затем sell_only GAZP (2 500 из 8 000)
    rep = {"taxable_base_rub": 12_000.0, "tax_accrued_rub": 1_560.0, "tax_paid_rub": 2_000.0, "rate_15_base_rub": 0.0}
    plan = td.build_action_plan(rep, losers)
    assert plan["needed"] is True
    assert [i["secid"] for i in plan["items"]] == ["VEB1", "GAZP"]
    assert plan["items"][0]["action"] == "sell_only"
    assert plan["items"][0]["note"] == ""
    assert plan["items"][0]["fee_rub"] == pytest.approx(500.0 * 0.001)
    assert plan["items"][1]["action"] == "sell_only"
    assert plan["items"][1]["note"] == "ядро акций — только EQMX"
    assert plan["items"][1]["applied_loss_rub"] == pytest.approx(2_500.0)
    assert plan["items"][1]["partial"] is True
    assert plan["items"][1]["fee_rub"] == pytest.approx(12_000.0 * (32 / 100) * 0.001)
    assert plan["items"][1]["sell_qty"] == pytest.approx(32.0)
    assert plan["covered_loss_rub"] == pytest.approx(12_000.0)
    assert plan["remaining_base_rub"] == pytest.approx(0.0)
    assert plan["est_tax_save_rub"] == pytest.approx(1_560.0)
    assert plan["tax_after_rub"] == pytest.approx(0.0)
    assert plan["refund_after_rub"] == pytest.approx(2_000.0)

    # База 20 000 ₽ -> после sell_only (9 500 + 8 000) частично добираем wash ОФЗ (2 500 из 5 000) с комиссией 0.2%
    rep_mid = {"taxable_base_rub": 20_000.0, "tax_accrued_rub": 2_600.0, "tax_paid_rub": 0.0, "rate_15_base_rub": 0.0}
    plan_mid = td.build_action_plan(rep_mid, losers)
    assert [i["secid"] for i in plan_mid["items"]] == ["VEB1", "GAZP", "SU26238"]
    assert plan_mid["items"][2]["action"] == "wash"
    assert plan_mid["items"][2]["note"] == ""
    assert plan_mid["items"][2]["partial"] is True
    assert plan_mid["items"][2]["fee_rub"] == pytest.approx(12_000.0 * 0.5 * 0.0001)  # ОФЗ 0,005% × 2
    assert plan_mid["items"][2]["sell_qty"] == pytest.approx(10.0)

    # Большая база: доходят все подходящие, но Мелочь с net_save < 100 отсекается
    rep_big = {"taxable_base_rub": 50_000.0, "tax_accrued_rub": 6_500.0, "tax_paid_rub": 0.0, "rate_15_base_rub": 0.0}
    plan_big = td.build_action_plan(rep_big, losers)
    assert [i["secid"] for i in plan_big["items"]] == ["VEB1", "GAZP", "SU26238"]


@pytest.mark.parametrize("day, fee", [(date(2026, 12, 31), 0.0), (date(2027, 1, 1), 12.0)])
def test_build_action_plan_strict_equity_and_div_rally(monkeypatch, day, fee):
    class FeeClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(day.year, day.month, day.day, 12, tzinfo=tz)

    monkeypatch.setattr(td.fees, "datetime", FeeClock)
    monkeypatch.setattr(td.fees, "FUND_SIDE_FEE_PCT", None)
    rep = {"taxable_base_rub": 100_000.0, "tax_accrued_rub": 13_000.0, "tax_paid_rub": 0.0, "rate_15_base_rub": 0.0}
    losers = [
        {"name": "EQMX фонд", "secid": "EQMX", "sec_type": "stock", "quantity": 100, "pct": -15.0,
         "value_rub": 12_000.0, "loss_rub": 2_000.0},
        {"name": "ИКС 5", "secid": "X5", "sec_type": "stock", "quantity": 5, "pct": -10.0,
         "value_rub": 15_000.0, "loss_rub": 2_000.0},
        {"name": "Сбербанк", "secid": "SBER", "sec_type": "stock", "quantity": 40, "pct": -20.0,
         "value_rub": 10_000.0, "loss_rub": 2_500.0},
        {"name": "ВИМ Золото", "secid": "GOLD", "sec_type": "etf", "quantity": 1000, "pct": -10.0,
         "value_rub": 9_000.0, "loss_rub": 1_500.0},
        {"name": "ОФЗ 26238", "secid": "SU26238", "sec_type": "bond", "quantity": 20, "pct": -25.0,
         "value_rub": 12_000.0, "loss_rub": 4_000.0},
    ]

    bear_plan = td.build_action_plan(rep, losers, regime="bear", active_div_rally={"X5": "2026-12-10"})
    by_secid_bear = {i["secid"]: i for i in bear_plan["items"]}
    assert by_secid_bear["EQMX"]["action"] == "sell_only"
    assert by_secid_bear["EQMX"]["note"] == "медвежий режим (P2), без откупа"
    assert by_secid_bear["EQMX"]["fee_rub"] == pytest.approx(fee)
    assert by_secid_bear["X5"]["action"] == "sell_only"
    assert by_secid_bear["X5"]["note"] == "до гэпа 10.12"
    assert by_secid_bear["SBER"]["action"] == "sell_only"
    assert by_secid_bear["SBER"]["note"] == "ядро акций — только EQMX"
    assert by_secid_bear["GOLD"]["action"] == "wash"
    assert by_secid_bear["GOLD"]["note"] == ""
    assert by_secid_bear["SU26238"]["action"] == "wash"
    assert by_secid_bear["SU26238"]["fee_rub"] == pytest.approx(12_000.0 * 0.0001)

    bull_plan = td.build_action_plan(rep, losers, regime="bull", active_div_rally={"X5": "2026-12-10"})
    by_secid_bull = {i["secid"]: i for i in bull_plan["items"]}
    assert by_secid_bull["EQMX"]["action"] == "wash"
    assert by_secid_bull["EQMX"]["note"] == ""
    assert by_secid_bull["EQMX"]["fee_rub"] == pytest.approx(2 * fee)
    assert by_secid_bull["X5"]["action"] == "sell_only"
    assert by_secid_bull["X5"]["note"] == "до гэпа 10.12"
    assert by_secid_bull["SBER"]["action"] == "sell_only"
    assert by_secid_bull["SBER"]["note"] == "ядро акций — только EQMX"


def test_build_action_plan_progressive_15_and_eurobond():
    # База 100 000: 20 000 по 15% + 80 000 по 13%, но начисленный налог ограничен 10 000 ₽
    rep = {
        "taxable_base_rub": 100_000.0,
        "tax_accrued_rub": 10_000.0,
        "tax_paid_rub": 0.0,
        "rate_15_base_rub": 20_000.0,
    }
    losers = [
        {"name": "Еврообл", "secid": "XS1", "sec_type": "eurobond", "quantity": 10, "pct": -80.0,
         "value_rub": -500.0, "loss_rub": 30_000.0},  # отрицательная value_rub -> 0 комиссии, eurobond -> sell_only
        {"name": "Акция", "secid": "LKOH", "sec_type": "stock", "quantity": 100, "pct": -30.0,
         "value_rub": 200_000.0, "loss_rub": 60_000.0},
    ]
    plan = td.build_action_plan(rep, losers)
    assert [i["secid"] for i in plan["items"]] == ["LKOH", "XS1"]
    assert plan["items"][0]["action"] == "sell_only"
    assert plan["items"][0]["fee_rub"] == pytest.approx(200_000.0 * 0.001)
    # 20 000 * 0.15 + 40 000 * 0.13 = 3000 + 5200 = 8200
    assert plan["items"][0]["tax_save_rub"] == pytest.approx(8_200.0)
    assert plan["items"][1]["action"] == "sell_only"
    assert plan["items"][1]["fee_rub"] == 0.0
    # Оставшиеся 30 000 * 0.13 = 3900, но cap по remaining_accrued = 10000 - 8200 = 1800
    assert plan["items"][1]["tax_save_rub"] == pytest.approx(1_800.0)
    assert plan["est_tax_save_rub"] == pytest.approx(10_000.0)
    assert plan["tax_after_rub"] == pytest.approx(0.0)


def test_upload_tax_report_endpoint_and_index_render(tmp_path, monkeypatch):
    _seed_snapshot_and_portfolio()
    # Добавим просевшую облигацию в портфель и снимок, чтобы план после загрузки был непустой
    db.save_portfolio([
        {"isin": "RU000A1", "secid": "PLZL", "name": "Полюс", "sec_type": "stock",
         "quantity": 10, "currency": "RUR", "value_rub": 12_000.0},
        {"isin": "RU000B1", "secid": "VEB1", "name": "ВЭБ-лиз1Р", "sec_type": "bond",
         "quantity": 10, "currency": "RUR", "value_rub": 500.0},
        {"isin": "SU26238RMFS4", "secid": "SU26238RMFS4", "name": "ОФЗ 26238", "sec_type": "bond",
         "quantity": 20, "currency": "RUR", "value_rub": 14_000.0},
    ])
    db.set_state(td.ENTRY_SNAPSHOT_KEY, {
        "as_of": "2026-12-04",
        "source": "vtb_app_screenshots",
        "positions": [
            {"isin": "RU000A1", "secid": "PLZL", "qty": 10, "cost_rub": 20_000.0, "avg_price_rub": 2_000.0},
            {"isin": "RU000B1", "secid": "VEB1", "qty": 10, "cost_rub": 10_000.0, "avg_price_rub": 1_000.0},
            {"isin": "SU26238RMFS4", "secid": "SU26238RMFS4", "qty": 20, "cost_rub": 20_000.0, "avg_price_rub": 1_000.0},
        ],
    })
    db.set_state("div_rally", {"positions": {"PLZL:2026-12-11": {"secid": "PLZL", "sell_day": "2026-12-10"}}})

    orig_panel = td.panel
    monkeypatch.setattr(app_module, "auth_dependency", lambda request: None)
    monkeypatch.setattr(app_module.tax_december, "panel", lambda **kwargs: orig_panel(date(2026, 12, 4)))
    client = TestClient(app_module.app)

    bad_ext = client.post("/api/upload-tax-report", files={"file": ("tax.txt", b"hello", "text/plain")})
    assert bad_ext.status_code == 400
    bad_zip = client.post("/api/upload-tax-report", files={"file": ("tax.xlsx", b"not a zip", "application/octet-stream")})
    assert bad_zip.status_code == 400

    html_before = client.get("/").text
    assert "Загрузить налоговый отчёт ВТБ" in html_before
    assert "Дивиденды и купоны налог платят отдельно" not in html_before
    assert "купоны по облигациям входят в общую базу" in html_before

    xlsx_path = _make_vtb_tax_xlsx(tmp_path / "upload_tax.xlsx")
    before_tmp = set(app_module.BASE_DIR.glob("upload_tax_*.xlsx"))
    resp = client.post(
        "/api/upload-tax-report",
        files={"file": ("tax.xlsx", xlsx_path.read_bytes(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert resp.status_code == 200
    assert set(app_module.BASE_DIR.glob("upload_tax_*.xlsx")) == before_tmp
    payload = resp.json()
    assert payload["ok"] is True
    assert payload["report"]["taxable_base_rub"] == pytest.approx(100_000.0)

    # Повторная загрузка более старого отчёта через API -> 400
    older_xlsx = _make_vtb_tax_xlsx(tmp_path / "older_tax.xlsx", period_end=datetime(2026, 12, 1))
    resp_old = client.post(
        "/api/upload-tax-report",
        files={"file": ("tax_old.xlsx", older_xlsx.read_bytes(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert resp_old.status_code == 400

    html_after = client.get("/").text
    assert "Обновить налоговый отчёт" in html_after
    assert "Продать без откупа" in html_after
    assert "Продать и купить обратно" in html_after
    assert "ВЭБ-лиз1Р" in html_after
    assert "Полюс" in html_after
    assert "до гэпа 10.12" in html_after
    assert "ОФЗ 26238" in html_after
    assert "продать 20 и купить те же 20" in html_after
    assert "Комиссия ~0,2% с круга (0,1% за сторону)" in html_after
    assert "Дивиденды и купоны налог платят отдельно" not in html_after

    # Одновременный возврат по 13% и доплата по 15% + частичная продажа + миллион штук без 1e+06
    mixed_xlsx = _make_vtb_tax_xlsx(
        tmp_path / "mixed_tax.xlsx",
        period_end=datetime(2026, 12, 5),
        base_13=10_000.0, accrued_13=1_300.0, paid_13=2_000.0,
        base_15=5_000.0, accrued_15=750.0, paid_15=0.0,
    )
    resp_mix = client.post(
        "/api/upload-tax-report",
        files={"file": ("mixed.xlsx", mixed_xlsx.read_bytes(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert resp_mix.status_code == 200
    db.save_portfolio([
        {"isin": "RU000A1", "secid": "PLZL", "name": "Полюс", "sec_type": "stock",
         "quantity": 1_500_000, "currency": "RUR", "value_rub": 15_000.0},
    ])
    db.set_state(td.ENTRY_SNAPSHOT_KEY, {
        "as_of": "2026-12-04",
        "source": "vtb_app_screenshots",
        "positions": [
            {"isin": "RU000A1", "secid": "PLZL", "qty": 1_500_000, "cost_rub": 45_000.0, "avg_price_rub": 0.03},
        ],
    })
    html_mix = client.get("/").text
    assert "к возврату" in html_mix and "к уплате" in html_mix
    assert "1e+" not in html_mix
    assert "продать 750\u00a0000 из 1\u00a0500\u00a0000, без откупа" in html_mix


def test_telegram_texts_with_and_without_report(monkeypatch):
    _seed_snapshot_and_portfolio()
    sent: list[str] = []
    monkeypatch.setattr(td, "send_telegram_text", lambda t, **kw: sent.append(t) or True)

    res = td.run(date(2026, 12, 8))
    assert res["sent"] == ["first"]
    assert "Загрузите сводный налоговый отчёт ВТБ (.xlsx)" in sent[0]
    assert "Загрузите сводный налоговый отчёт ВТБ (.xlsx)" in td.deadline_text(2026)

    plan_zero = td.build_action_plan({"taxable_base_rub": 0.0, "tax_accrued_rub": 0.0, "tax_paid_rub": 0.0}, [])
    assert "уже 0 ₽" in td.deadline_text(2026, has_report=True, plan=plan_zero)

    rep_pos = {"taxable_base_rub": 20_000.0, "tax_accrued_rub": 2_600.0, "tax_paid_rub": 0.0}
    plan_empty = td.build_action_plan(rep_pos, [])
    assert plan_empty["needed"] is True and plan_empty["items"] == []
    ft_empty = td.first_text(2026, [], report=rep_pos, plan=plan_empty)
    assert "подходящих бумаг в минусе для зачёта сейчас нет" in ft_empty
    plan_unknown = {**plan_empty, "cost_unknown": True}
    assert "план зачёта не строю" in td.first_text(2026, [], report=rep_pos, plan=plan_unknown)
    assert "план зачёта не строю" in td.deadline_text(2026, has_report=True, plan=plan_unknown, report=rep_pos)
    assert "экономия ≈0" not in ft_empty
    dl_empty = td.deadline_text(2026, has_report=True, plan=plan_empty, report=rep_pos)
    assert "подходящих бумаг в минусе не найдено" in dl_empty
    assert "Загрузите" not in dl_empty

    plan_save = td.build_action_plan(
        rep_pos,
        [{"name": "Полюс", "secid": "PLZL", "sec_type": "stock", "quantity": 10, "pct": -40.0,
          "value_rub": 12_000.0, "loss_rub": 8_000.0}],
    )
    dl = td.deadline_text(2026, has_report=True, plan=plan_save)
    assert "экономии" in dl and "29.12" in dl


def test_build_action_plan_warns_ldv_reset_on_deep_discount_bonds():
    rep = {"taxable_base_rub": 30_000.0, "tax_accrued_rub": 3_900.0, "tax_paid_rub": 0.0, "rate_15_base_rub": 0.0}
    losers = [
        {"name": "ОФЗ 26238", "secid": "SU26238RMFS4", "sec_type": "bond", "quantity": 100,
         "pct": -15.0, "value_rub": 50_200.0, "loss_rub": 9_000.0, "price_pct": 50.2},
        {"name": "ОФЗ 26252", "secid": "SU26252RMFS5", "sec_type": "bond", "quantity": 50,
         "pct": -8.0, "value_rub": 46_000.0, "loss_rub": 4_000.0, "price_pct": 92.0},
    ]
    plan = td.build_action_plan(rep, losers)
    by_secid = {i["secid"]: i for i in plan["items"]}
    assert by_secid["SU26238RMFS4"]["action"] == "wash"
    assert "дисконт 50%: откуп обнулит 3-летнюю ЛДВ на рост тела" == by_secid["SU26238RMFS4"]["note"]
    assert by_secid["SU26252RMFS5"]["note"] == ""


def test_skipped_ldv_only_records_candidates_that_would_enter_plan():
    report = {"taxable_base_rub": 5_000.0, "tax_accrued_rub": 650.0, "tax_paid_rub": 0.0}
    losers = [
        {"name": "ОФЗ 26243", "isin": "RU000A001", "secid": "SU26243", "sec_type": "bond",
         "quantity": 20, "pct": -15.0, "value_rub": 15_000.0, "loss_rub": 10_000.0},
        {"name": "ОФЗ 26238", "isin": "RU000A002", "secid": "SU26238", "sec_type": "bond",
         "quantity": 10, "pct": -10.0, "value_rub": 10_000.0, "loss_rub": 3_000.0},
    ]
    ldv_marks = {
        "RU000A002": {"protected": True, "label": "ЛДВ с 03.2027", "days_left": 90, "status": "soon"},
    }
    plan_covered = td.build_action_plan(report, losers, ldv_marks=ldv_marks)
    assert len(plan_covered["items"]) == 1 and plan_covered["skipped_ldv"] == []

    tiny_losers = [
        {"name": "ОФЗ 26238", "isin": "RU000A002", "secid": "SU26238", "sec_type": "bond",
         "quantity": 1, "pct": -5.0, "value_rub": 1_000.0, "loss_rub": 300.0},
    ]
    plan_tiny = td.build_action_plan(report, tiny_losers, ldv_marks=ldv_marks)
    assert plan_tiny["items"] == [] and plan_tiny["skipped_ldv"] == []

    real_losers = [
        {"name": "ОФЗ 26238", "isin": "RU000A002", "secid": "SU26238", "sec_type": "bond",
         "quantity": 10, "pct": -15.0, "value_rub": 15_000.0, "loss_rub": 6_000.0},
        {"name": "ОФЗ 26243", "isin": "RU000A001", "secid": "SU26243", "sec_type": "bond",
         "quantity": 20, "pct": -10.0, "value_rub": 20_000.0, "loss_rub": 5_000.0},
    ]
    plan_real = td.build_action_plan(report, real_losers, ldv_marks=ldv_marks)
    assert len(plan_real["skipped_ldv"]) == 1 and plan_real["skipped_ldv"][0]["isin"] == "RU000A002"
    assert len(plan_real["items"]) == 1 and plan_real["items"][0]["secid"] == "SU26243"
    assert plan_real["covered_loss_rub"] == pytest.approx(5_000.0)


def test_excess_long_ofz_in_tax_plan_is_sell_only():
    report = {"taxable_base_rub": 30_000.0, "tax_accrued_rub": 3_900.0, "tax_paid_rub": 0.0}
    losers = [
        {"name": "ОФЗ 26238", "isin": "RU000A26238", "secid": "SU26238RMFS4", "sec_type": "bond",
         "quantity": 100, "pct": -15.0, "value_rub": 50_000.0, "loss_rub": 9_000.0},
        {"name": "ОФЗ 26252", "isin": "RU000A26252", "secid": "SU26252RMFS5", "sec_type": "bond",
         "quantity": 50, "pct": -8.0, "value_rub": 46_000.0, "loss_rub": 4_000.0},
    ]
    plan = td.build_action_plan(report, losers, excess_ofz_isins={"RU000A26238"})
    by_secid = {i["secid"]: i for i in plan["items"]}
    assert by_secid["SU26238RMFS4"]["action"] == "sell_only"
    assert "перевес длинных ОФЗ" in by_secid["SU26238RMFS4"]["note"]
    assert by_secid["SU26252RMFS5"]["action"] == "wash"


def test_tax_december_excludes_iis3_positions_strictly():
    db.upsert_account({"account_id": "DEMOBS", "account_type": "broker"})
    db.upsert_account({"account_id": "DEMOIS", "account_type": "iis3"})
    db.save_portfolio([
        {"isin": "RU000BSLOSS", "secid": "PLZL", "name": "Полюс БС", "sec_type": "stock",
         "quantity": 10, "currency": "RUR", "value_rub": 12_000.0},
    ], account_id="DEMOBS")
    db.save_portfolio([
        {"isin": "RU000IISLOSS", "secid": "YDEX", "name": "Яндекс ИИС", "sec_type": "stock",
         "quantity": 10, "currency": "RUR", "value_rub": 5_000.0},
    ], account_id="DEMOIS")
    db.set_state(td.ENTRY_SNAPSHOT_KEY, {
        "as_of": "2026-12-04",
        "source": "vtb_app_screenshots",
        "positions": [
            {"isin": "RU000BSLOSS", "secid": "PLZL", "qty": 10, "cost_rub": 20_000.0, "avg_price_rub": 2_000.0},
            {"isin": "RU000IISLOSS", "secid": "YDEX", "qty": 10, "cost_rub": 50_000.0, "avg_price_rub": 5_000.0},
        ],
    })
    res = td.losers_from_snapshot(2026)
    assert res is not None
    losers, _ = res
    assert [l["isin"] for l in losers] == ["RU000BSLOSS"]

    plan = td.build_action_plan(
        {"taxable_base_rub": 30_000.0, "tax_accrued_rub": 3_900.0, "tax_paid_rub": 0.0},
        losers + [{"name": "Яндекс ИИС", "isin": "RU000IISLOSS", "secid": "YDEX", "sec_type": "stock",
                   "account_type": "iis3", "quantity": 10, "pct": -90.0, "value_rub": 5_000.0, "loss_rub": 45_000.0}],
    )
    assert all(i["secid"] != "YDEX" for i in plan["items"])


def test_panel_drops_plan_when_snapshot_cache_is_stale():
    """Загрузка отчёта снимает снимок, но утренний кэш ещё source=snapshot — план по нему не строим."""
    db.set_state(td.STATE_KEY, {"2026": {
        "losers": [{
            "name": "ОФЗ 26247", "secid": "SU26247RMFS5", "isin": "SU26247RMFS5",
            "sec_type": "bond", "quantity": 100, "pct": -22.0, "value_rub": 40_000.0,
            "loss_rub": 11_762.0, "price_pct": 78.0,
        }],
        "source": "snapshot",
        "snapshot_date": "2026-12-04",
        "sent": ["first"],
    }})
    db.set_state(td.ENTRY_SNAPSHOT_KEY, None)
    db.set_state(td.TAX_REPORT_KEY, {"2026": {
        "period_end": "2026-12-10",
        "taxable_base_rub": 7_770.0,
        "tax_accrued_rub": 1_010.0,
        "tax_paid_rub": 21_875.0,
        "tax_to_refund_rub": 20_865.0,
        "tax_to_pay_rub": 0.0,
    }})
    view = td.panel(date(2026, 12, 11))
    assert view is not None
    assert view["source"] == "cleared"
    assert view["losers"] == []
    assert view["plan"]["items"] == []

    td.drop_cached_entry_losers(2026)
    cached = db.get_state(td.STATE_KEY)["2026"]
    assert cached["source"] == "cleared"
    assert "losers" not in cached
    assert cached["sent"] == ["first"]


def test_mark_wash_done_excludes_and_recalculates_remaining_tax():
    """Отметка «Сделал» убирает бумагу из активного плана и вычитает убыток до загрузки нового отчёта ВТБ."""
    db.set_state(td.TAX_REPORT_KEY, {"2026": {
        "period_end": "2026-12-08",
        "taxable_base_rub": 15_000.0,
        "tax_accrued_rub": 1_950.0,
        "tax_paid_rub": 0.0,
    }})
    losers = [
        {"name": "ОФЗ 26247", "isin": "SU26247RMFS5", "secid": "SU26247RMFS5", "sec_type": "bond",
         "quantity": 100, "pct": -22.0, "value_rub": 78_000.0, "loss_rub": 11_762.0},
        {"name": "ОФЗ 26248", "isin": "SU26248RMFS3", "secid": "SU26248RMFS3", "sec_type": "bond",
         "quantity": 55, "pct": -23.0, "value_rub": 42_000.0, "loss_rub": 6_740.0},
    ]
    res_mark = td.mark_wash_done(
        2026, "SU26247RMFS5", done=True, name="ОФЗ 26247", loss_rub=11_762.0, applied_loss_rub=11_762.0,
        now=datetime(2026, 12, 10, 15, 0),
    )
    assert "SU26247RMFS5" in res_mark["done_wash"]
    plan = td.build_action_plan(
        db.get_state(td.TAX_REPORT_KEY)["2026"], losers,
        done_wash=db.get_state(td.STATE_KEY)["2026"]["done_wash"],
    )
    assert [i["isin"] for i in plan["items"]] == ["SU26248RMFS3"]
    assert plan["items"][0]["applied_loss_rub"] == pytest.approx(3_238.0)
    assert plan["tax_after_rub"] == pytest.approx(0.0)
    assert [d["isin"] for d in plan["done_items"]] == ["SU26247RMFS5"]

    # Сделанный откуп уменьшает tax_after_rub / pay_after_rub даже без других активных строк
    plan_partial_done = td.build_action_plan(
        db.get_state(td.TAX_REPORT_KEY)["2026"], [losers[0]],
        done_wash=db.get_state(td.STATE_KEY)["2026"]["done_wash"],
    )
    assert plan_partial_done["tax_after_rub"] == pytest.approx(round(3_238.0 * 0.13, 2), abs=0.02)
    assert plan_partial_done["pay_after_rub"] == pytest.approx(round(3_238.0 * 0.13, 2), abs=0.02)

    # Если пришёл более свежий отчёт (period_end >= done_at), повторно убыток не вычитаем, но бумагу не предлагаем
    newer_report = {"period_end": "2026-12-11", "taxable_base_rub": 6_000.0, "tax_accrued_rub": 780.0, "tax_paid_rub": 0.0}
    plan_new = td.build_action_plan(newer_report, losers, done_wash=res_mark["done_wash"])
    assert [i["isin"] for i in plan_new["items"]] == ["SU26248RMFS3"]
    assert plan_new["items"][0]["applied_loss_rub"] == pytest.approx(6_000.0)

    # Снятие отметки возвращает бумагу в план
    res_undo = td.mark_wash_done(2026, "SU26247RMFS5", done=False)
    assert "SU26247RMFS5" not in res_undo["done_wash"]


def test_mark_wash_done_clamps_applied_loss_and_tracks_post_wash_summary():
    """F1/F2/F12: done_applied_loss_rub/done_tax_save_rub, after_report=False и ограничение по loss_rub."""
    report = {
        "period_end": "2026-12-08",
        "taxable_base_rub": 50_000.0,
        "tax_accrued_rub": 6_500.0,
        "tax_paid_rub": 0.0,
    }
    losers = [
        {"name": "ОФЗ 26247", "isin": "SU26247RMFS5", "secid": "SU26247RMFS5", "sec_type": "bond",
         "quantity": 100, "pct": -22.0, "value_rub": 78_000.0, "loss_rub": 11_762.0},
    ]
    # F12: завышенный applied_loss_rub ограничивается фактическим loss_rub
    res_clamped = td.mark_wash_done(
        2026, "SU26247RMFS5", done=True, name="ОФЗ 26247", loss_rub=11_762.0, applied_loss_rub=49_000.0,
        now=datetime(2026, 12, 10, 15, 0),
    )
    assert res_clamped["done_wash"]["SU26247RMFS5"]["applied_loss_rub"] == pytest.approx(11_762.0)

    # Даже если в БД лежит завышенное значение, build_action_plan ограничивает его cand["loss_rub"]
    tampered = {"SU26247RMFS5": {"name": "ОФЗ 26247", "loss_rub": 49_000.0, "applied_loss_rub": 49_000.0, "done_at": "2026-12-10T15:00:00"}}
    plan_after = td.build_action_plan(report, losers, done_wash=tampered)
    assert plan_after["items"] == []
    assert plan_after["done_applied_loss_rub"] == pytest.approx(11_762.0)
    assert plan_after["done_tax_save_rub"] == pytest.approx(round(11_762.0 * 0.13, 2))
    assert plan_after["done_items"][0]["after_report"] is True
    assert plan_after["done_items"][0]["effective_applied_loss_rub"] == pytest.approx(11_762.0)

    # Если done_at <= period_end (уже учтено в отчёте ВТБ) — дополнительный зачёт = 0
    old_done = {"SU26247RMFS5": {"name": "ОФЗ 26247", "loss_rub": 11_762.0, "applied_loss_rub": 11_762.0, "done_at": "2026-12-08T18:00:00"}}
    plan_in_rep = td.build_action_plan(report, losers, done_wash=old_done)
    assert plan_in_rep["done_applied_loss_rub"] == 0.0
    assert plan_in_rep["done_tax_save_rub"] == 0.0
    assert plan_in_rep["done_items"][0]["after_report"] is False
    assert plan_in_rep["done_items"][0]["effective_applied_loss_rub"] == 0.0

    # first_text и deadline_text при всех выполненных wash-бумагах не говорят «подходящих бумаг в минусе нет»
    t1 = td.first_text(2026, losers, "2026-12-09", report=report, plan=plan_after)
    assert "после отмеченных продаж" in t1 and "подходящих бумаг в минусе" not in t1
    t2 = td.deadline_text(2026, has_report=True, plan=plan_after, report=report)
    assert "После отмеченных продаж" in t2 and "не найдено" not in t2


def test_parse_tax_report_rejects_malformed_amounts_and_accepts_blank_dashes(tmp_path):
    import openpyxl

    def _mutate(name: str, label_substr: str, value) -> Path:
        p = _make_vtb_tax_xlsx(tmp_path / name, base_15=50_000.0, accrued_15=7_500.0, paid_15=0.0)
        wb = openpyxl.load_workbook(p)
        ws = wb.active
        changed = False
        for row in ws.iter_rows():
            lbl = str(row[1].value or "").strip().lower()
            if label_substr in lbl:
                row[2].value = value
                changed = True
        assert changed, label_substr
        wb.save(p)
        wb.close()
        return p

    bad_tax = _mutate("bad_tax.xlsx", "начисленный налог", "xxx")
    with pytest.raises(ValueError, match="Начисленный налог"):
        td.parse_tax_report(bad_tax)

    bad_base = _mutate("bad_base.xlsx", "общая налогооблагаемая база", "н/д")
    with pytest.raises(ValueError, match="Общая налогооблагаемая база"):
        td.parse_tax_report(bad_base)

    dash_path = _mutate("dash.xlsx", "налог к возврату", "—")
    wb = openpyxl.load_workbook(dash_path)
    ws = wb.active
    for row in ws.iter_rows():
        if "налог к уплате" in str(row[1].value or "").strip().lower():
            row[2].value = None
    wb.save(dash_path)
    wb.close()
    parsed = td.parse_tax_report(dash_path)
    assert parsed["tax_to_refund_rub"] == 0.0
    assert parsed["tax_to_pay_rub"] == 0.0



