"""Комиссия 0,1%×2 (Привилегия с 19.11.2026), налог 13% и правило «минимальный смысл сделки» (fees.py, 18.11.2026)."""
from __future__ import annotations

import math
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

import benefit_book
import bond_picker as bp
import db
import fees


def test_constants_match_vtb_tariff_and_other_modules():
    assert fees.SIDE_FEE_PCT == 0.1 and fees.TAX_RATE == 0.13
    assert bp.COMMISSION == pytest.approx(0.001)                       # 18.11 было 0,002, до этого 0,001
    assert benefit_book.USER_COMMISSION_SIDE_PCT == fees.SIDE_FEE_PCT   # одна цифра на весь проект
    assert benefit_book.TAX == fees.TAX_RATE
    assert bp.COUPON_TAX_KEEP == pytest.approx(0.87)


def test_net_yield_after_tax_and_buy_commission():
    # 15% к погашению через 2 года: 15 × 0,87 − 0,1 / 2 = 13,0
    assert fees.net_yield(15.0, 2.0) == pytest.approx(13.0)
    # короткая бумага: комиссия размазывается на четверть года, не на 10 дней
    assert fees.net_yield(15.0, 0.03) == pytest.approx(15 * 0.87 - 0.1 / 0.25)


def test_swap_costs_include_both_fees_and_half_spreads():
    assert fees.swap_costs(10_000) == pytest.approx(20.0)
    assert fees.swap_costs(10_000, 0.3, 0.5) == pytest.approx(20.0 + 10_000 * 0.8 / 2 / 100)


def test_worth_it_needs_both_200_rub_and_1_5_costs():
    assert fees.worth_it(200.0, 100.0)
    assert not fees.worth_it(199.0, 10.0)        # меньше 200 ₽
    assert not fees.worth_it(300.0, 250.0)       # меньше 1,5 × издержки
    assert fees.worth_it(375.0, 250.0)           # ровно 1,5 ×


def test_swap_net_benefit_is_after_tax_and_costs():
    net, costs = fees.swap_net_benefit(10_000, 3.0, 1.0)
    assert costs == pytest.approx(20.0)
    assert net == pytest.approx(10_000 * 0.03 * 0.87 - 20.0)   # 241 ₽
    assert fees.worth_it(net, costs)
    net, costs = fees.swap_net_benefit(10_000, 2.0, 1.0)       # 174 − 20 = 154 ₽ < 200
    assert not fees.worth_it(net, costs)
    assert "154" in fees.why_not(net, costs) or "15" in fees.why_not(net, costs)


def test_size_drops_purchase_without_net_benefit(monkeypatch):
    monkeypatch.setattr(bp, "fund_rate", lambda: 8.0)
    base = {"offer": 100.0, "accrued": 0.0, "room_rub": float("inf"), "offer_qty": 100, "duration_days": 365.0}
    ok = bp.size({**base, "shown_yield": 15.0}, 10_040)
    assert ok is not None and ok["net_yield"] == pytest.approx(fees.net_yield(15.0, 1.0))
    # доходность ~0: после налога и комиссии покупки пользы нет — покупку не предлагаем
    assert bp.size({**base, "shown_yield": 0.3}, 10_000) is None


def test_ofz_fee_is_much_lower_than_corporate():
    assert fees.OFZ_SIDE_FEE_PCT == 0.005
    ofz, corp = fees.net_yield(15.0, 1.0, ofz=True), fees.net_yield(15.0, 1.0)
    assert ofz == pytest.approx(15 * 0.87 - 0.005) and corp == pytest.approx(15 * 0.87 - 0.1)
    assert fees.swap_costs(10_000, sell_ofz=True, buy_ofz=True) == pytest.approx(1.0)
    assert fees.swap_costs(10_000, sell_ofz=True) == pytest.approx(10_000 * 0.105 / 100)


def test_is_ofz_by_board_kind_secid_and_name():
    assert fees.is_ofz({"kind": "ofz"}) and fees.is_ofz({"board": "TQOB"}) and fees.is_ofz({"secid": "SU26238RMFS2"})
    assert fees.is_ofz({"name": "ОФЗ 26238"})
    assert not fees.is_ofz({"kind": "corp", "board": "TQCB", "secid": "RU000A10ABC1"})


def test_size_ofz_uses_ofz_fee(monkeypatch):
    monkeypatch.setattr(bp, "fund_rate", lambda: 8.0)
    base = {"offer": 100.0, "accrued": 0.0, "room_rub": float("inf"), "offer_qty": 1000, "duration_days": 365.0,
            "shown_yield": 15.0}
    o = bp.size({**base, "kind": "ofz"}, 10_040)
    c = bp.size({**base, "kind": "corp"}, 10_040)
    assert o["net_yield"] == pytest.approx(fees.net_yield(15.0, 1.0, ofz=True)) and o["net_yield"] > c["net_yield"]
    assert o["quantity"] == 10 and o["cost_rub"] == pytest.approx(o["unit_rub"] * 10 * 1.00005)
    # 10 000 ₽ на бумагу по 1 000 ₽: у корпоративной с комиссией 0,1% влезает только 9 штук, у ОФЗ — 10
    assert c["quantity"] == 9


def test_fund_side_fee_zero_until_2026_and_standard_from_2027(monkeypatch):
    assert fees.fund_side_fee_pct(date(2026, 12, 31)) == 0.0
    assert fees.fund_side_fee_pct(date(2027, 1, 1)) == fees.SIDE_FEE_PCT
    assert fees.side_fee_pct(fund=True, today=date(2026, 12, 31)) == 0.0
    assert fees.side_fee_pct(fund=True, today=date(2027, 1, 1)) == fees.SIDE_FEE_PCT

    monkeypatch.setattr(fees, "FUND_SIDE_FEE_PCT", 0.05)
    assert fees.fund_side_fee_pct(date(2027, 5, 1)) == 0.05
    monkeypatch.setattr(fees, "FUND_SIDE_FEE_PCT", None)

    # Сравнение с фондом в bond_picker.size учитывает комиссию фонда с 2027 года:
    # бумага 18% (после налога и 0,1% комиссии = 15,56%), фонд 17,9%:
    # при комиссии фонда 0% (2026): net_rub ~ 10 000*(15,66 - 15,573)% - 10 = -1,3 < 200 (и nety 15,56 <= 15,573) -> None
    # при комиссии фонда 0,1%×2 (2027): база фонда 15,573 - 0,2 = 15,373%; бумага 15,56% > 15,373%, но для 100 000 ₽:
    # net_rub = 100 000*(0,287% - 0,1%) = 187? Проверим явный порог на 300 000 ₽:
    monkeypatch.setattr(bp, "fund_rate", lambda: 17.9)
    cand = {"offer": 100.0, "accrued": 0.0, "room_rub": float("inf"), "offer_qty": 1000, "duration_days": 365.0,
            "shown_yield": 18.0}
    monkeypatch.setattr(fees, "fund_side_fee_pct", lambda today=None: 0.0)
    assert bp.size(cand, 300_000) is None
    monkeypatch.setattr(fees, "fund_side_fee_pct", lambda today=None: 0.1)
    assert bp.size(cand, 300_000) is not None


def test_bond_after_tax_yield_modified_duration_and_scenario_score():
    # ОФЗ 26238: глубокий дисконт 50.2% и низкий купон 7.1% дают эффективную ставку выше gross * 0.87
    md = fees.modified_duration(2557.0, 16.68)
    assert md == pytest.approx(6.00, abs=0.03)
    ny_simple = fees.net_yield(16.68, 2557.0 / 365.0, ofz=True)
    ny_exact = fees.net_yield(16.68, 2557.0 / 365.0, ofz=True, price_pct=50.2, coupon_pct=7.10)
    ny_ldv = fees.net_yield(16.68, 2557.0 / 365.0, ofz=True, price_pct=50.2, coupon_pct=7.10, ldv=True)
    assert ny_exact == pytest.approx(14.74, abs=0.05)
    assert ny_ldv == pytest.approx(15.00, abs=0.05)
    assert ny_exact > ny_simple

    # Премия ≥100%: зачёт убытка к погашению поднимает «после налога» (F4)
    ny_prem_old_style = fees.net_yield(14.0, 2.0, price_pct=105.0, coupon_pct=12.0)
    # Без зачёта убытка redemption был бы 100 → ниже; с зачётом — выше простой gross*0.87 без цены
    assert ny_prem_old_style > fees.net_yield(14.0, 2.0) - 0.5
    ny_prem_no_fee = fees.net_yield(14.0, 2.0, price_pct=105.0, coupon_pct=12.0, buy_fee=False)
    ny_buy = fees.net_yield(16.0, 2.0, price_pct=99.0, coupon_pct=12.0)
    # Одна шкала «после налога» у продаваемой (buy_fee=False) и покупаемой ноги
    assert math.isfinite(ny_prem_no_fee) and math.isfinite(ny_buy)
    assert ny_prem_no_fee > fees.after_tax_pp(14.0) - 1.0  # не хуже грубой шкалы сильно

    # При отсутствии цены/купона поведение net_yield полностью обратно совместимо
    assert fees.net_yield(15.0, 2.0, price_pct=None, coupon_pct=None) == pytest.approx(13.0)

    # Сценарный скор ниже при стрессе вверх у длинной 26238 vs средней 26243
    stress_up_38 = fees.ofz_stress_return_1y(16.68, 2557.0, 2.0, price_pct=50.2, coupon_pct=7.10)
    stress_up_43 = fees.ofz_stress_return_1y(17.06, 2226.0, 2.0, price_pct=66.4, coupon_pct=9.80)
    assert stress_up_43 > stress_up_38
    assert fees.ofz_scenario_score(17.06, 2226.0, price_pct=66.4, coupon_pct=9.80) > fees.ofz_scenario_score(16.68, 2557.0, price_pct=50.2, coupon_pct=7.10)

    # Граничные случаи: NaN years, None/NaN duration_days/ytm_pct, и несогласованные (price=100, coupon!=YTM)
    assert math.isfinite(fees.net_yield(15.0, float("nan")))
    assert fees.bond_after_tax_yield(18.0, 2.0, price_pct=100.0, coupon_pct=5.0) == pytest.approx(fees.net_yield(18.0, 2.0))
    assert fees.ofz_stress_return_1y(16.0, None, 2.0, price_pct=80.0, coupon_pct=10.0) == pytest.approx(16.0 * fees.TAX_KEEP)
    assert fees.ofz_stress_return_1y(float("nan"), 1000.0, 2.0, price_pct=80.0, coupon_pct=10.0) == 0.0


def test_broker_rate_is_15_when_tax_report_has_that_base(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "fees.db")
    db.init_db()
    year = str(datetime.now(ZoneInfo("Europe/Moscow")).year)
    assert fees.tax_rate("broker") == pytest.approx(0.13)
    assert fees.tax_phrase() == "после налога 13%"
    db.set_state("tax_report", {year: {"rate_15_base_rub": 1_000.0}})
    assert fees.broker_income_rate() == pytest.approx(0.15)
    assert fees.tax_rate("broker", "coupon") == pytest.approx(0.15)
    assert fees.tax_rate("iis3", "coupon") == 0.0
    assert fees.tax_phrase() == "после налога 15%"
    assert fees.tax_phrase("iis3") == "без НДФЛ"


def test_iis3_tax_zero_on_coupons_and_deals_but_13pct_on_dividends_and_keeps_broker_fees():
    assert fees.tax_rate("broker", "coupon") == pytest.approx(0.13)
    assert fees.tax_rate("broker", "dividend") == pytest.approx(0.13)
    assert fees.tax_rate("iis3", "coupon") == 0.0
    assert fees.tax_rate("iis3", "deal") == 0.0
    assert fees.tax_rate("iis3", "fund") == 0.0
    assert fees.tax_rate("iis3", "bond") == 0.0
    assert fees.tax_rate("iis3", "capital_gain") == 0.0
    assert fees.tax_rate("iis3", "dividend") == pytest.approx(0.13)
    assert fees.tax_keep("iis3", "dividend") == pytest.approx(0.87)
    assert fees.tax_keep("iis3", "coupon") == pytest.approx(1.0)

    # На ИИС-3 налог 0% на купон/тело, но брокерская комиссия (0,1% × 2) остаётся
    gross = 18.0
    ny_broker = fees.net_yield(gross, 1.0, account_type="broker")
    ny_iis = fees.net_yield(gross, 1.0, account_type="iis3")
    assert ny_iis > ny_broker
    assert ny_iis == pytest.approx(gross - fees.SIDE_FEE_PCT, abs=1e-4)
    # 0 ₽ налога, комиссия с двух сторон не обнуляется
    assert fees.after_tax_pp(gross, account_type="iis3") == pytest.approx(gross)
    net_iis, costs_iis = fees.swap_net_benefit(100_000.0, 3.0, 1.0, account_type="iis3")
    assert costs_iis > 0
    assert net_iis == pytest.approx(100_000.0 * 0.03 - costs_iis, rel=1e-4)


def test_swap_spread_cost_uses_nominal_not_money():
    # Спред задан в п.п. номинала (BID/OFFER), а деньги — это номинал × цена/100.
    # При цене 80% спред 1 п.п. стоит 300 000 × 1 / (2 × 80) = 1 875 ₽, а не 1 500 ₽.
    assert fees.spread_cost_rub(300_000, 1.0, 80.0) == pytest.approx(1_875.0)
    assert fees.spread_cost_rub(300_000, 1.0, 100.0) == pytest.approx(1_500.0)
    assert fees.spread_cost_rub(300_000, 1.0) == pytest.approx(1_500.0)      # без цены — как при 100%
    assert fees.swap_costs(300_000, 1.0, 1.0, sell_price_pct=80.0, buy_price_pct=80.0) == pytest.approx(
        300_000 * 0.2 / 100 + 1_875.0 + 1_875.0
    )
    # Для ОФЗ 26238 (цена ≈50%) тот же спред вдвое дороже старой оценки.
    assert fees.spread_cost_rub(300_000, 1.0, 50.2) == pytest.approx(300_000 / (2 * 50.2))


def test_bond_after_tax_yield_with_amort_schedule():
    # Цена 95%, купон 8%, 50% амортизации через 1 год и 50% через 2 года, ИИС-3 без комиссии.
    y_bullet = fees.bond_after_tax_yield(
        8.0, 2.0, price_pct=95.0, coupon_pct=8.0, maturity_years=2.0, account_type="iis3", buy_fee=False,
    )
    y_amort = fees.bond_after_tax_yield(
        8.0, 2.0, price_pct=95.0, coupon_pct=8.0, maturity_years=2.0, account_type="iis3", buy_fee=False,
        amort_schedule=[(1.0, 50.0), (2.0, 50.0)],
    )
    assert y_bullet == pytest.approx(11.14, abs=0.02)
    assert y_amort == pytest.approx(12.11, abs=0.02)
    assert y_amort == pytest.approx(12.1120, abs=1e-3)
    # Доли в рублях (500+500 > 100% номинала) не входят в XIRR и не дают тихие 100%.
    y_rubles = fees.bond_after_tax_yield(
        8.0, 2.0, price_pct=95.0, coupon_pct=8.0, maturity_years=2.0, account_type="iis3", buy_fee=False,
        amort_schedule=[(1.0, 500.0), (2.0, 500.0)],
    )
    assert y_rubles != pytest.approx(100.0)
    assert y_rubles == pytest.approx(y_bullet)

    # Брокерский счёт: налог 13% на купон и дисконт амортизации ниже XIRR на ИИС-3.
    y_broker = fees.bond_after_tax_yield(
        8.0, 2.0, price_pct=95.0, coupon_pct=8.0, maturity_years=2.0, account_type="broker", buy_fee=False,
        amort_schedule=[(1.0, 50.0), (2.0, 50.0)],
    )
    assert 0.0 < y_broker < y_amort

    # Премиальная амортизация (price > 100) считает налоговый щит/убыток без падения.
    y_premium = fees.bond_after_tax_yield(
        10.0, 2.0, price_pct=105.0, coupon_pct=10.0, maturity_years=2.0, account_type="broker", buy_fee=False,
        amort_schedule=[(1.0, 50.0), (2.0, 50.0)],
    )
    assert 0.0 < y_premium < 10.0

    # Цена вне вилки бисекции откатывается к обычной формуле без графика.
    y_oob_plain = fees.bond_after_tax_yield(
        8.0, 2.0, price_pct=400.0, coupon_pct=8.0, maturity_years=2.0, account_type="iis3", buy_fee=False,
    )
    y_oob_amort = fees.bond_after_tax_yield(
        8.0, 2.0, price_pct=400.0, coupon_pct=8.0, maturity_years=2.0, account_type="iis3", buy_fee=False,
        amort_schedule=[(1.0, 50.0), (2.0, 50.0)],
    )
    assert y_oob_amort == pytest.approx(y_oob_plain)


def test_working_saturday_is_trading_day_and_forced_etf_fee():
    from datetime import date

    import calendar_utils as cu
    import target_portfolio as tp

    assert cu.is_trading_day(date(2025, 11, 1)) is False
    assert cu.is_settlement_day(date(2025, 11, 1)) is True
    assert cu.is_settlement_day(date(2026, 11, 7)) is False
    etf = [{"account_id": "bs", "secid": "EQMX", "name": "ВИМ Индекс", "value_rub": 12_000.0}]
    assert tp.forced_equity_sell_proceeds_by_account(etf, today=date(2026, 12, 15)) == {"bs": 12_000.0}
    assert tp.forced_equity_sell_proceeds_by_account(etf, today=date(2027, 1, 15)) == {"bs": 11_988.0}


def test_fund_after_tax_yield_defers_gain_and_keeps_edges():
    from datetime import date
    import fees
    day = date(2026, 6, 1)  # обе стороны комиссии фонда ещё 0
    # ((0.87 * 1.15**2 + 0.13) ** 0.5 - 1) * 100 = 13.16249; годовая схема дала бы 13.05
    assert fees.fund_after_tax_yield(15.0, 2.0, today=day) == pytest.approx(13.16249, abs=1e-4)
    assert fees.fund_after_tax_yield(15.0, 1.0, today=day) == pytest.approx(15.0 * 0.87)
    assert fees.fund_after_tax_yield(15.0, 2.0, account_type="iis3", today=day) == pytest.approx(15.0)
    assert fees.fund_after_tax_yield(0.0, 2.0, today=day) == pytest.approx(0.0)
    assert fees.fund_after_tax_yield(-10.0, 2.0, today=day) == pytest.approx(-10.0)
    assert fees.fund_after_tax_yield(15.0, 0.0, today=day) == pytest.approx(15.0 * 0.87)
    # комиссии после степени: 0.1% + 0.1% на 2 года = 0.1 п.п.
    assert fees.fund_after_tax_yield(15.0, 2.0, today=date(2027, 1, 1)) == pytest.approx(13.16249 - 0.1, abs=1e-4)


def test_broker_income_rate_uses_explicit_today(tmp_path, monkeypatch):
    from datetime import date
    import calendar_utils as cu
    import db
    import fees
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "fees.db")
    db.init_db()
    db.set_state("tax_report", {"2026": {"rate_15_base_rub": 1_000.0}})
    assert fees.broker_income_rate(date(2026, 12, 31)) == pytest.approx(0.15)
    assert fees.tax_keep("broker", "coupon", date(2026, 12, 31)) == pytest.approx(0.85)
    assert fees.broker_income_rate(date(2027, 1, 1)) == pytest.approx(0.13)
    assert fees.tax_rate("iis3", "fund", date(2026, 12, 31)) == 0.0
    # вызов без даты по-прежнему смотрит на московский день
    year = str(cu.today_msk().year)
    assert fees.broker_income_rate() == pytest.approx(0.15 if year == "2026" else 0.13)
