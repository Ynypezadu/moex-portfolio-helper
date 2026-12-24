"""Тесты учёта 3-летней ЛДВ (ldv.py), интеграции с bond_swap, tax_december и сайтом."""
from __future__ import annotations

from datetime import date
from fastapi.testclient import TestClient
import pytest

import app as app_module
import bond_swap as bs
import db
import ldv
import tax_december as td
from test_bond_swap import GOOD_CARD, TOTAL, facts, hold, pick, prow, run_eval, swapped


@pytest.fixture(autouse=True)
def _tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "ldv.db")
    db.init_db()
    monkeypatch.setattr(app_module, "auth_dependency", lambda request: None)
    import tg_notifier
    monkeypatch.setattr(tg_notifier, "TG_BOT_TOKEN", "")


def test_fifo_lots_idempotent_wash_sale_and_reconcile():
    ofz = "SU26238RMFS4"
    port_100 = [{"isin": ofz, "secid": ofz, "name": "ОФЗ 26238", "sec_type": "bond", "quantity": 100.0}]

    # 1) Первая покупка 60 шт. + повторная загрузка того же отчёта -> не удваивается
    rep1 = {
        "report_date": "2026-12-01",
        "trades": [{"isin": ofz, "kind": "buy", "qty": 60.0, "price": 50.0, "date": "2024-02-29"}],
    }
    res1 = ldv.record_report_trades(rep1, port_100)
    assert res1["applied_trades"] == 1
    assert ldv.load_state()["lots"][ofz] == [{"date": "2024-02-29", "qty": 60.0, "source": "vtb_trade"}]
    assert ldv.record_report_trades(rep1, port_100)["applied_trades"] == 0

    # 2) Вторая покупка 40 шт. + ещё одна в тот же день чуть позже -> догружается инкрементально
    rep2 = {
        "report_date": "2026-12-02",
        "trades": [
            {"isin": ofz, "kind": "buy", "qty": 20.0, "price": 51.0, "date": "2026-12-02"},
        ],
    }
    ldv.record_report_trades(rep2, port_100)
    rep2b = {
        "report_date": "2026-12-02",
        "trades": [
            {"isin": ofz, "kind": "buy", "qty": 20.0, "price": 51.0, "date": "2026-12-02"},
            {"isin": ofz, "kind": "buy", "qty": 20.0, "price": 51.0, "date": "2026-12-02"},
        ],
    }
    assert ldv.record_report_trades(rep2b, port_100)["applied_trades"] == 1
    assert ldv.load_state()["lots"][ofz] == [
        {"date": "2024-02-29", "qty": 60.0, "source": "vtb_trade"},
        {"date": "2026-12-02", "qty": 40.0, "source": "vtb_trade"},
    ]

    # 3) Однодневный wash-sale (продали 100 и купили 100 в один день): sell перед buy сбрасывает старые лоты
    rep_wash = {
        "report_date": "2026-12-07",
        "trades": [
            {"isin": ofz, "kind": "buy", "qty": 100.0, "price": 50.2, "date": "2026-12-07"},
            {"isin": ofz, "kind": "sell", "qty": 100.0, "price": 50.1, "date": "2026-12-07"},
        ],
    }
    ldv.record_report_trades(rep_wash, port_100)
    assert ldv.load_state()["lots"][ofz] == [{"date": "2026-12-07", "qty": 100.0, "source": "vtb_trade"}]

    # 4) Частичное списание по фактическому портфелю (60 осталось, хотя в лотах 100) -> урезается FIFO
    port_60 = [{"isin": ofz, "secid": ofz, "name": "ОФЗ 26238", "sec_type": "bond", "quantity": 60.0}]
    ldv.record_report_trades({"report_date": "2026-12-08", "trades": []}, port_60)
    assert ldv.load_state()["lots"][ofz] == [{"date": "2026-12-07", "qty": 60.0, "source": "vtb_trade"}]

    # 5) Исчезновение позиции из портфеля полностью очищает её лоты
    ldv.record_report_trades({"report_date": "2026-12-09", "trades": []}, [])
    assert ofz not in ldv.load_state()["lots"]


def test_ldv_status_leap_year_maturity_and_protection_window():
    item_ofz = {"isin": "SU26238RMFS4", "secid": "SU26238RMFS4", "name": "ОФЗ 26238", "sec_type": "bond", "live_price": 50.2}
    ldv.set_manual_date("SU26238RMFS4", "2024-02-29", qty=100, today=date(2026, 12, 7))

    # 2024-02-29 + 3 года -> 2027-02-28 (на 2026-12-07 осталось 83 дн. <= 183 -> soon & protected)
    st_soon = ldv.position_status(item_ofz, today=date(2026, 12, 7), card={"MATDATE": "2041-05-15"})
    assert st_soon is not None
    assert st_soon["ldv_date"] == "2027-02-28"
    assert st_soon["days_left"] == 83
    assert st_soon["status"] == "soon" and st_soon["protected"] is True
    assert st_soon["label"] == "ЛДВ с 02.2027"

    # На 2027-02-28 -> active (уже пройдены 3 года -> protected=False)
    st_active = ldv.position_status(item_ofz, today=date(2027, 2, 28), card={"MATDATE": "2041-05-15"})
    assert st_active is not None
    assert st_active["status"] == "active" and st_active["label"] == "ЛДВ ✓" and st_active["protected"] is False

    # Если бумага гасится раньше 3 лет (2026-12-31 < 2027-02-28) -> ЛДВ недостижима -> None
    assert ldv.position_status(item_ofz, today=date(2026, 12, 7), card={"MATDATE": "2026-12-31"}) is None

    # Обычная корп. облигация у номинала без ручной даты (только trade) не показывается
    corp_par = {"isin": "RU000CORP", "secid": "RU000CORP", "name": "Корп 1Р1", "sec_type": "bond", "live_price": 99.5}
    ldv.record_report_trades(
        {"report_date": "2026-12-07", "trades": [{"isin": "RU000CORP", "kind": "buy", "qty": 10, "price": 99.5, "date": "2024-03-01"}]},
        [{**corp_par, "quantity": 10.0}],
    )
    assert ldv.position_status(corp_par, today=date(2026, 12, 7)) is None
    assert ldv.is_ldv_relevant(corp_par) is False
    assert ldv.is_ldv_relevant(item_ofz) is True


def test_bond_swap_protects_near_ldv_only_on_voluntary_swaps(monkeypatch):
    # Позиция с близкой ЛДВ (<=6 мес.) блокирует добровольный знак Г, но НЕ блокирует рисковые Е/Б
    sell_r = prow("P1", BID=99.8, OFFER=100.0, Y_PRICE=99.8, BIDDEPTH=50, OFFERDEPTH=50, Y_GSPREADBP=200, Y_EFFECTIVEYIELD=15.0, Y_DURATION=500)
    buy_pk = {**pick("NEW1", rating="AA", y=18.5), "bid": 99.8, "offer": 100.0, "duration_days": 550, "best_offer_qty": 50, "buy_lot_size": 1}
    f_prot = facts(
        ratings={"P1": "AA"},
        cards={"P1": GOOD_CARD},
        ldv_protected={"P1": {"days_left": 90, "ldv_ddmm": "07.03.2027", "label": "ЛДВ с 03.2027", "protected": True}},
    )
    ev_g = bs.evaluate(
        date(2026, 12, 7), [hold("P1", qty=30, value=30_000.0)], [sell_r], {}, [], TOTAL, lambda *_: 0,
        f_prot, lambda *_: 1_000_000, rotation_ctx={"rotation_fund_rate": lambda: 10.0}, income_picks=[buy_pk],
    )
    assert swapped(ev_g) == {}
    assert "до 3-летней ЛДВ осталось 90 дн." in ev_g["rows"][0]["pair_why"]

    # Знак Б (риск) при близкой ЛДВ по-прежнему выводится к замене
    ev_b = run_eval([hold("P1")], [prow("P1", Y_GSPREADBP=50)], [pick("NEW1", rating="AA", y=16.0)],
                    ratings={"P1": "A"}, ldv_protected={"P1": {"days_left": 90, "ldv_ddmm": "07.03.2027"}})
    assert swapped(ev_b) == {"P1": "Б"}


def test_tax_december_skips_protected_ldv_and_shows_label_for_counting():
    rep = {"taxable_base_rub": 30_000.0, "tax_accrued_rub": 3_900.0, "tax_paid_rub": 0.0, "rate_15_base_rub": 0.0}
    losers = [
        {"name": "ОФЗ 26238", "isin": "SU26238RMFS4", "secid": "SU26238RMFS4", "sec_type": "bond",
         "quantity": 100, "pct": -15.0, "value_rub": 50_200.0, "loss_rub": 9_000.0, "price_pct": 50.2},
        {"name": "ОФЗ 26243", "isin": "SU26243RMFS4", "secid": "SU26243RMFS4", "sec_type": "bond",
         "quantity": 55, "pct": -10.0, "value_rub": 36_500.0, "loss_rub": 4_000.0, "price_pct": 66.4},
    ]
    marks = {
        "SU26238RMFS4": {"status": "soon", "label": "ЛДВ с 02.2027", "days_left": 83, "protected": True},
        "SU26243RMFS4": {"status": "counting", "label": "ЛДВ с 12.2029", "days_left": 1095, "protected": False},
    }
    plan = td.build_action_plan(rep, losers, ldv_marks=marks)
    assert [i["secid"] for i in plan["items"]] == ["SU26243RMFS4"]
    assert "ЛДВ с 12.2029 (откуп сдвинет срок)" in plan["items"][0]["note"]
    assert "дисконт 34%" in plan["items"][0]["note"]
    assert len(plan["skipped_ldv"]) == 1 and plan["skipped_ldv"][0]["secid"] == "SU26238RMFS4"


def test_ldv_api_and_html_badges(monkeypatch):
    monkeypatch.setattr(app_module.bond_picker, "today_msk", lambda now=None: date(2026, 12, 7))
    monkeypatch.setattr(ldv.cu, "today_msk", lambda now=None: date(2026, 12, 7))
    db.save_portfolio([
        {"isin": "SU26238RMFS4", "secid": "SU26238RMFS4", "name": "ОФЗ 26238", "sec_type": "bond",
         "quantity": 100, "currency": "RUB", "live_price": 50.2, "report_price": 50.2, "value_rub": 55_000.0},
        {"isin": "RU000GOLD", "secid": "GOLD", "name": "ВИМ Золото", "sec_type": "stock",
         "quantity": 500, "currency": "RUB", "live_price": 2.1, "report_price": 2.1, "value_rub": 1_050.0},
    ])
    client = TestClient(app_module.app)

    # Несуществующий ISIN -> 404, кривая дата -> 400
    assert client.post("/api/ldv/NOPE", json={"buy_date": "2026-12-07"}).status_code == 404
    assert client.post("/api/ldv/SU26238RMFS4", json={"buy_date": "not-a-date"}).status_code == 400
    assert client.post("/api/ldv/SU26238RMFS4", json={"buy_date": "2099-01-01"}).status_code == 400

    # Установка даты и проверка отображения в HTML (у 26238 метка ЛДВ с 12.2029, у GOLD — + ЛДВ)
    ok = client.post("/api/ldv/SU26238RMFS4", json={"buy_date": "2026-12-07"})
    assert ok.status_code == 200 and ok.json()["ldv"]["label"] == "ЛДВ с 12.2029"

    html = client.get("/").text
    assert "ЛДВ с 12.2029" in html
    assert "+ ЛДВ" in html
    assert 'data-isin="SU26238RMFS4"' in html

    # В декабрьском блоке #tax отображается строка пропущенных ради ЛДВ (<6 мес.)
    monkeypatch.setattr(app_module.tax_december, "panel", lambda **kwargs: {
        "year": 2026,
        "last_sale": "29.12",
        "losers": [],
        "source": "snapshot",
        "snapshot_date": "07.12",
        "report": {
            "year": 2026, "period_start": "2026-01-01", "period_end": "2026-12-07",
            "period_end_ddmm": "07.12", "taxable_base_rub": 30_000.0,
            "tax_accrued_rub": 3_900.0, "tax_paid_rub": 0.0,
            "tax_to_refund_rub": 0.0, "tax_to_pay_rub": 3_900.0,
        },
        "plan": {
            "needed": True, "rate": 0.13, "tax_accrued_rub": 3_900.0,
            "items": [{
                "name": "ОФЗ 26243", "secid": "SU26243RMFS4", "sec_type": "bond",
                "quantity": 55, "sell_qty": 55, "pct": -10.0,
                "value_rub": 36_500.0, "loss_rub": 4_000.0, "applied_loss_rub": 4_000.0,
                "action": "wash", "note": "дисконт 34% · ЛДВ с 12.2029 (откуп сдвинет срок)",
                "fee_rub": 73.0, "tax_save_rub": 520.0, "net_save_rub": 447.0, "partial": False,
            }],
            "skipped_ldv": [{"name": "ОФЗ 26238", "secid": "SU26238RMFS4", "isin": "SU26238RMFS4", "label": "ЛДВ с 02.2027", "days_left": 83}],
            "covered_loss_rub": 4_000.0, "remaining_base_rub": 26_000.0,
            "est_tax_save_rub": 520.0, "est_fee_rub": 73.0, "est_net_save_rub": 447.0,
            "tax_after_rub": 3_380.0, "refund_after_rub": 0.0, "pay_after_rub": 3_380.0,
        },
    })
    html_tax = client.get("/").text
    assert "Пропущено ради ЛДВ (&lt;6 мес.): <b>ОФЗ 26238</b> (ЛДВ с 02.2027)." in html_tax

    # Даже если items пустой (все кандидаты wash защищены ЛДВ), строка skipped_ldv всё равно видна в #tax
    monkeypatch.setattr(app_module.tax_december, "panel", lambda **kwargs: {
        "year": 2026, "last_sale": "29.12", "losers": [], "source": "snapshot", "snapshot_date": "07.12",
        "report": {"year": 2026, "period_start": "2026-01-01", "period_end": "2026-12-07",
                   "period_end_ddmm": "07.12", "taxable_base_rub": 30_000.0,
                   "tax_accrued_rub": 3_900.0, "tax_paid_rub": 0.0, "tax_to_refund_rub": 0.0, "tax_to_pay_rub": 3_900.0},
        "plan": {
            "needed": True, "rate": 0.13, "tax_accrued_rub": 3_900.0,
            "items": [], "skipped_ldv": [{"name": "ОФЗ 26238", "secid": "SU26238RMFS4", "isin": "SU26238RMFS4", "label": "ЛДВ с 02.2027", "days_left": 83}],
            "covered_loss_rub": 0.0, "remaining_base_rub": 30_000.0,
            "est_tax_save_rub": 0.0, "est_fee_rub": 0.0, "est_net_save_rub": 0.0,
            "tax_after_rub": 3_900.0, "refund_after_rub": 0.0, "pay_after_rub": 3_900.0,
        },
    })
    html_only_skipped = client.get("/").text
    assert "Пропущено ради ЛДВ (&lt;6 мес.): <b>ОФЗ 26238</b> (ЛДВ с 02.2027)." in html_only_skipped

    # Обрезка seen_day_trades сохраняет seen_before_day, поэтому старые даты не применяются повторно
    st_old = {
        "lots": {"SU26238RMFS4": [{"date": "2026-12-07", "qty": 100.0, "source": "vtb_trade"}]},
        "seen_day_trades": {f"2026-01-{i:02d}": {} for i in range(1, 20)},
        "seen_before_day": "2026-12-01",
    }
    db.set_state(ldv.STATE_KEY, st_old)
    res_old = ldv.record_report_trades(
        {"report_date": "2026-12-07", "trades": [{"isin": "SU26238RMFS4", "kind": "sell", "qty": 100.0, "price": 50.0, "date": "2026-11-15"}]},
        [{"isin": "SU26238RMFS4", "secid": "SU26238RMFS4", "name": "ОФЗ 26238", "sec_type": "bond", "quantity": 100.0}],
    )
    assert res_old["applied_trades"] == 0
    assert ldv.load_state()["lots"]["SU26238RMFS4"][0]["qty"] == 100.0

    # Сброс даты
    cleared = client.post("/api/ldv/SU26238RMFS4", json={"buy_date": ""})
    assert cleared.status_code == 200 and cleared.json() == {"ok": True, "ldv": None}


def test_ldv_strictly_ignores_iis3_accounts_and_trades(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "ldv-iso.db")
    db.init_db()
    db.upsert_account({"account_id": "DEMOBS", "account_type": "broker"})
    db.upsert_account({"account_id": "DEMOIS", "account_type": "iis3"})

    same_isin = "RU000SHARED1"
    iis_only = "RU000IISONLY"
    db.save_portfolio([
        {"isin": same_isin, "secid": same_isin, "name": "Бумага БС", "sec_type": "bond", "quantity": 10.0, "currency": "RUR", "value_rub": 10_000.0},
    ], account_id="DEMOBS")
    db.save_portfolio([
        {"isin": same_isin, "secid": same_isin, "name": "Бумага ИИС", "sec_type": "bond", "quantity": 20.0, "currency": "RUR", "value_rub": 20_000.0},
        {"isin": iis_only, "secid": iis_only, "name": "Только ИИС", "sec_type": "bond", "quantity": 15.0, "currency": "RUR", "value_rub": 15_000.0},
    ], account_id="DEMOIS")

    # Заданная на БС дата ЛДВ не протекает на ИИС-3
    ldv.set_manual_date(same_isin, "2024-01-10", qty=10.0)
    # Отчёт ИИС-3 с покупкой same_isin и iis_only не должен трогать лоты БС или добавлять iis_only
    res = ldv.record_report_trades(
        {
            "account_id": "DEMOIS",
            "account_type": "iis3",
            "report_date": "2026-12-07",
            "trades": [
                {"isin": same_isin, "kind": "buy", "qty": 20.0, "price": 100.0, "date": "2026-12-01"},
                {"isin": iis_only, "kind": "buy", "qty": 15.0, "price": 100.0, "date": "2026-12-01"},
            ],
        },
        db.get_portfolio(account_id="DEMOIS"),
    )
    assert res["applied_trades"] == 0
    assert res["skipped"] == "non_broker"
    assert ldv.load_state()["lots"][same_isin] == [{"date": "2024-01-10", "qty": 10.0, "source": "manual"}]
    assert iis_only not in ldv.load_state()["lots"]

    # position_status и portfolio_marks отклоняют iis3 позиции
    iis_item = next(p for p in db.get_portfolio(account_id="DEMOIS") if p["isin"] == same_isin)
    assert ldv.position_status(iis_item) is None
    assert ldv.portfolio_marks(db.get_portfolio(account_id="DEMOIS")) == {}

    # API /api/ldv/{isin} недоступен для бумаги, которая есть только на ИИС-3
    resp = TestClient(app_module.app).post(f"/api/ldv/{iis_only}", json={"buy_date": "2025-01-15"})
    assert resp.status_code == 404


def test_ldv_protection_uses_all_lots_not_only_oldest():
    """Самый старый лот уже прошёл 3 года, но молодой транш — в 56 днях до ЛДВ: продавать нельзя."""
    isin = "SU26238RMFS4"
    port = [{"isin": isin, "secid": isin, "name": "ОФЗ 26238", "sec_type": "bond", "quantity": 100.0}]
    rep = {"report_date": "2026-12-01", "trades": [
        {"isin": isin, "kind": "buy", "qty": 60.0, "price": 50.0, "date": "2023-11-01"},
        {"isin": isin, "kind": "buy", "qty": 40.0, "price": 50.0, "date": "2024-02-01"},
    ]}
    ldv.record_report_trades(rep, port)
    item = {"isin": isin, "secid": isin, "name": "ОФЗ 26238", "sec_type": "bond", "live_price": 50.2}
    st = ldv.position_status(item, today=date(2026, 12, 7), card={"MATDATE": "2041-05-15"})
    assert st is not None
    assert st["protected"] is True           # раньше смотрели только на старейший лот -> False
    assert st["status"] == "soon"
    assert st["ldv_date"] == "2027-02-01"    # ближайшая будущая дата ЛДВ (молодой транш)
