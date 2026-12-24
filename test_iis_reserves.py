"""Регрессионные тесты исправления январского плана и декабрьского резерва БС→ИИС (janfix)."""
from __future__ import annotations

from datetime import date

import pytest

import bond_picker as bp
import db
import iis_signals
import target_portfolio as tp


def _setup_pair(
    *,
    bs_id: str = "DEMOBS",
    iis_id: str = "DEMOIS2",
    bs_report_date: str = "2026-12-20",
    iis_report_date: str = "2026-12-20",
    iis_period_from: str = "2026-01-01",
    iis_opened_at: str = "2025-04-12",
    bs_cash_only: float | None = None,
) -> None:
    bs_row = {
        "account_id": bs_id,
        "account_type": "broker",
        "label": "БС",
        "report_date": bs_report_date,
        "period_from": bs_report_date[:4] + "-01-01",
    }
    if bs_cash_only is not None:
        bs_row["cash_rub"] = bs_cash_only
        bs_row["cash_rub_only"] = bs_cash_only
    db.upsert_account(bs_row)
    db.upsert_account({
        "account_id": iis_id,
        "account_type": "iis3",
        "label": "ИИС-3",
        "opened_at": iis_opened_at,
        "report_date": iis_report_date,
        "period_from": iis_period_from,
    })


def _accs(
    bs_cash: float,
    iis_cash: float = 0.0,
    *,
    bs_age: int = 0,
    iis_age: int = 0,
    bs_forced: float = 0.0,
    bs_id: str = "DEMOBS",
    iis_id: str = "DEMOIS2",
) -> list[dict]:
    return [
        {
            "account_id": bs_id,
            "account_type": "broker",
            "label": "БС",
            "cash_rub": bs_cash,
            "short_value_rub": 0.0,
            "report_age_days": bs_age,
            "forced_sell_net_rub": bs_forced,
        },
        {
            "account_id": iis_id,
            "account_type": "iis3",
            "label": "ИИС-3",
            "cash_rub": iis_cash,
            "short_value_rub": 0.0,
            "report_age_days": iis_age,
            "forced_sell_net_rub": 0.0,
        },
    ]


def _val(p: dict) -> float:
    return float(p["val"])


def test_december_to_january_bear_market_reserve_preserved():
    """Декабрьская копилка не засчитывает 10% медвежий резерв LQDT в готовые к переводу деньги."""
    dec_day = date(2026, 12, 20)
    jan_day = date(2027, 1, 11)
    _setup_pair(bs_report_date=dec_day.isoformat(), iis_report_date=dec_day.isoformat())
    db.record_iis_contributions_from_report("DEMOIS2", [{"date": "2026-02-10", "amount": 400_000.0}])
    db.set_state("market_regime", {"regime": "bear", "date": dec_day.isoformat()})

    # 2 млн портфель: 10% медвежий резерв = 200k (весь LQDT БС), свободных рублей 300k.
    port_dec = [
        {"account_id": "DEMOBS", "account_type": "broker", "secid": "SU26243", "isin": "O1", "sec_type": "bond", "duration_days": 2000, "val": 1_100_000.0},
        {"account_id": "DEMOBS", "account_type": "broker", "secid": "LQDT", "isin": "LQDT", "sec_type": "etf", "quantity": 100_000, "val": 200_000.0},
        {"account_id": "DEMOIS2", "account_type": "iis3", "secid": "CORP1", "isin": "C1", "sec_type": "bond", "duration_days": 600, "val": 400_000.0},
    ]
    piggy = iis_signals.december_iis_piggybank(port_dec, _val, today=dec_day, cash_rub=300_000.0, regime="bear")
    assert piggy is not None
    assert piggy["lqdt_reserve_rub"] == pytest.approx(200_000.0)
    assert piggy["lqdt_free_rub"] == 0.0
    assert piggy["ready_rub"] == pytest.approx(300_000.0)
    assert piggy["remaining_rub"] == pytest.approx(100_000.0)

    b_dec = tp.account_rebalance_budgets(
        port_dec, [_val(p) for p in port_dec], _accs(300_000.0),
        regime="bear", today=dec_day, iis_piggybank_rub=piggy["target_rub"],
    )["accounts"]["DEMOBS"]
    assert b_dec["piggybank_need_rub"] == pytest.approx(300_000.0)
    assert b_dec["cash_avail_rub"] == 0.0
    assert b_dec["total_avail_rub"] == 0.0

    # В декабре купили LQDT на все 300k (итого 500k LQDT: 200k резерв + 300k копилка).
    _setup_pair(bs_report_date=jan_day.isoformat(), iis_report_date=jan_day.isoformat(), iis_period_from="2027-01-01")
    port_jan = [
        {"account_id": "DEMOBS", "account_type": "broker", "secid": "SU26243", "isin": "O1", "sec_type": "bond", "duration_days": 2000, "val": 1_100_000.0},
        {"account_id": "DEMOBS", "account_type": "broker", "secid": "LQDT", "isin": "LQDT", "sec_type": "etf", "quantity": 250_000, "val": 500_000.0},
        {"account_id": "DEMOIS2", "account_type": "iis3", "secid": "CORP1", "isin": "C1", "sec_type": "bond", "duration_days": 600, "val": 400_000.0},
    ]
    bs_jan = tp.account_rebalance_budgets(
        port_jan, [_val(p) for p in port_jan], _accs(0.0), regime="bear", today=jan_day,
    )["accounts"]["DEMOBS"]
    hint_jan = iis_signals.transfer_hint(
        port_jan, _val, today=jan_day, budget=bs_jan, snapshot_pnl={"DEMOBS|LQDT": 0.0},
    )
    assert bs_jan["target_lqdt_rub"] == pytest.approx(200_000.0)
    assert bs_jan["iis_lqdt_excess_gross_rub"] == pytest.approx(260_000.0)
    assert bs_jan["total_avail_rub"] == 0.0
    assert hint_jan["target_transfer_rub"] == pytest.approx(260_000.0)
    assert hint_jan["net_rub"] == pytest.approx(259_610.0, abs=10.0)
    assert bs_jan["iis_lqdt_excess_net_rub"] == pytest.approx(259_610.0, abs=0.05)
    assert hint_jan["net_rub"] == pytest.approx(bs_jan["iis_lqdt_excess_net_rub"], abs=1.0)

    # При 400k кэша в декабре (+200k резерва LQDT) -> в январе 600k LQDT и полный перевод 400k без дефицита
    b_dec_full = tp.account_rebalance_budgets(
        port_dec, [_val(p) for p in port_dec], _accs(450_000.0),
        regime="bear", today=dec_day, iis_piggybank_rub=400_000.0,
    )["accounts"]["DEMOBS"]
    # pie_base=2_150_000 -> 10% bear reserve=215k; LQDT=200k (<8%? нет, 9.3% >= 8%, res_need=0), floor=200k, piggy=400k, свободны 50k
    assert b_dec_full["piggybank_need_rub"] == pytest.approx(400_000.0)
    assert b_dec_full["cash_avail_rub"] == pytest.approx(50_000.0)


def test_december_unfinished_current_year_no_double_reserve():
    """В декабре при незавершённом текущем годе копилка следующего года не накладывается на funding_need."""
    dec_day = date(2026, 12, 20)
    _setup_pair(bs_report_date=dec_day.isoformat(), iis_report_date=dec_day.isoformat())
    db.add_manual_iis_contribution("DEMOIS2", "2026-05-01", 100_000.0)

    port = [
        {"account_id": "DEMOBS", "account_type": "broker", "secid": "SU26243", "isin": "O1", "sec_type": "bond", "duration_days": 2000, "val": 1_000_000.0},
        {"account_id": "DEMOIS2", "account_type": "iis3", "secid": "CORP1", "isin": "C1", "sec_type": "bond", "duration_days": 600, "val": 500_000.0},
    ]
    assert iis_signals.december_iis_piggybank(port, _val, today=dec_day, cash_rub=500_000.0) is None

    # Даже если iis_piggybank_rub=400_000 передан принудительно, двойного резерва 400k + 100k = 500k нет.
    bs = tp.account_rebalance_budgets(
        port, [_val(p) for p in port], _accs(500_000.0),
        regime="bull", today=dec_day, iis_piggybank_rub=400_000.0,
    )["accounts"]["DEMOBS"]
    assert bs["piggybank_need_rub"] == 0.0
    assert bs["iis_reserved_rub"] == pytest.approx(300_000.0)
    assert bs["iis_cash_avail_rub"] == pytest.approx(300_000.0)
    assert bs["cash_avail_rub"] == pytest.approx(200_000.0)
    assert bs["total_avail_rub"] == pytest.approx(200_000.0)

    buys = tp.target_buy_suggestions(
        port, _val, None, regime="bull", accounts_info=_accs(500_000.0),
        iis_piggybank_rub=400_000.0, piggybank_next_year=2027, today=dec_day,
    )
    assert not any(b.get("tag") == "копилка ИИС" for b in buys)


def test_january_tax_priority_forced_sell_submin_lqdt_tail_and_single_bs():
    """Январский налог: раньше bear-резерва, удерживается с forced_sell, обнуляет хвост LQDT < 5000, работает на 1 БС."""
    jan11 = date(2027, 1, 11)
    _setup_pair(bs_report_date=jan11.isoformat(), iis_report_date=jan11.isoformat(), iis_period_from="2027-01-01")
    db.record_iis_contributions_from_report("DEMOIS2", [{"date": "2027-01-11", "amount": 400_000.0}])

    # Case A: due=80k, cash=20k, excess LQDT≈30k, forced_sell=50k -> tax_hold=80k, forced_sell=19.97k
    db.set_state("tax_report", {"2026": {"tax_to_pay_rub": 80_000.0}})
    port_a = [
        {"account_id": "DEMOBS", "account_type": "broker", "secid": "O1", "isin": "O1", "sec_type": "bond", "duration_days": 2000, "val": 450_000.0},
        {"account_id": "DEMOBS", "account_type": "broker", "secid": "LQDT", "isin": "LQDT", "sec_type": "etf", "quantity": 65_000, "val": 130_000.0},
        {"account_id": "DEMOIS2", "account_type": "iis3", "secid": "C1", "isin": "C1", "sec_type": "bond", "duration_days": 600, "val": 400_000.0},
    ]
    bs_a = tp.account_rebalance_budgets(
        port_a, [_val(p) for p in port_a], _accs(20_000.0, bs_forced=50_000.0),
        regime="bear", today=jan11,
    )["accounts"]["DEMOBS"]
    assert bs_a["tax_hold_rub"] == pytest.approx(79_990.0, abs=10.0)
    assert bs_a["tax_shortfall_rub"] == pytest.approx(10.0, abs=10.0)
    assert bs_a["cash_avail_rub"] == 0.0
    assert bs_a["lqdt_excess_gross_rub"] == 0.0
    assert bs_a["total_avail_rub"] == 0.0

    # Если forced_sell не хватает (10k) -> tax_shortfall_rub > 0 и total_avail_rub == 0
    bs_a_short = tp.account_rebalance_budgets(
        port_a, [_val(p) for p in port_a], _accs(20_000.0, bs_forced=10_000.0),
        regime="bear", today=jan11,
    )["accounts"]["DEMOBS"]
    assert bs_a_short["tax_shortfall_rub"] > 20_000.0
    assert bs_a_short["total_avail_rub"] == 0.0

    # Case B: due=27k, cash=10k, excess LQDT=20k -> остаток ~2.98k < 5000 обнуляется (нет фантомного бюджета)
    db.set_state("tax_report", {"2026": {"tax_to_pay_rub": 27_000.0}})
    port_b = [
        {"account_id": "DEMOBS", "account_type": "broker", "secid": "O1", "isin": "O1", "sec_type": "bond", "duration_days": 2000, "val": 470_000.0},
        {"account_id": "DEMOBS", "account_type": "broker", "secid": "LQDT", "isin": "LQDT", "sec_type": "etf", "quantity": 60_000, "val": 120_000.0},
        {"account_id": "DEMOIS2", "account_type": "iis3", "secid": "C1", "isin": "C1", "sec_type": "bond", "duration_days": 600, "val": 400_000.0},
    ]
    b_b = tp.account_rebalance_budgets(
        port_b, [_val(p) for p in port_b], _accs(10_000.0), regime="bear", today=jan11,
    )
    bs_b = b_b["accounts"]["DEMOBS"]
    assert bs_b["tax_hold_rub"] == pytest.approx(10_000.0)
    assert bs_b["lqdt_excess_gross_rub"] == 0.0
    assert bs_b["lqdt_excess_net_rub"] == 0.0
    assert bs_b["total_avail_rub"] == 0.0
    assert tp.excess_lqdt_funding_sells(
        port_b, _val, None, 0.0, regime="bear", key_rate=14.0, today=jan11,
        accounts_info=_accs(10_000.0), planned_buys_by_account={"DEMOBS": 2_900.0},
        budgets_override=b_b,
    ) == []

    # Case C: налог 30k удерживается РАНЬШЕ добора bear-резерва (40k) из кэша 50k -> tax=30k, res_need=20k
    db.set_state("tax_report", {"2026": {"tax_to_pay_rub": 30_000.0}})
    port_c = [
        {"account_id": "DEMOBS", "account_type": "broker", "secid": "O1", "isin": "O1", "sec_type": "bond", "duration_days": 2000, "val": 490_000.0},
        {"account_id": "DEMOBS", "account_type": "broker", "secid": "LQDT", "isin": "LQDT", "sec_type": "etf", "quantity": 30_000, "val": 60_000.0},
        {"account_id": "DEMOIS2", "account_type": "iis3", "secid": "C1", "isin": "C1", "sec_type": "bond", "duration_days": 600, "val": 400_000.0},
    ]
    bs_c = tp.account_rebalance_budgets(
        port_c, [_val(p) for p in port_c], _accs(50_000.0), regime="bear", today=jan11,
    )["accounts"]["DEMOBS"]
    assert bs_c["tax_hold_rub"] == pytest.approx(30_000.0)
    assert bs_c["reserve_need_from_cash_rub"] == pytest.approx(20_000.0)
    assert bs_c["cash_avail_rub"] == 0.0
    assert bs_c["total_avail_rub"] == 0.0

    # Одиночный БС без ИИС-3: налог 45k работает и в rebalance_budget, и в account_rebalance_budgets
    with db.get_conn() as conn:
        conn.execute("DELETE FROM accounts")
    db.upsert_account({"account_id": "BS1", "account_type": "broker", "label": "БС", "report_date": jan11.isoformat()})
    db.set_state("tax_report", {"2026": {"tax_to_pay_rub": 45_000.0}})
    port_1bs = [{"account_id": "BS1", "account_type": "broker", "secid": "LQDT", "isin": "LQDT", "sec_type": "etf", "quantity": 100_000, "val": 200_000.0}]
    acc_1bs = [{"account_id": "BS1", "account_type": "broker", "label": "БС", "cash_rub": 100_000.0, "short_value_rub": 0.0, "report_age_days": 0}]
    b_multi_1bs = tp.account_rebalance_budgets(port_1bs, [200_000.0], acc_1bs, regime="bull", today=jan11)["accounts"]["BS1"]
    b_single_1bs = tp.rebalance_budget(port_1bs, [200_000.0], 100_000.0, 0.0, regime="bull", today=jan11)
    assert b_multi_1bs["tax_hold_rub"] == pytest.approx(45_000.0)
    assert b_single_1bs["tax_hold_rub"] == pytest.approx(45_000.0)
    assert b_multi_1bs["cash_avail_rub"] == pytest.approx(55_000.0)
    assert b_single_1bs["cash_avail_rub"] == pytest.approx(55_000.0)
    assert b_multi_1bs["total_avail_rub"] == pytest.approx(b_single_1bs["total_avail_rub"])
    # На одиночном ИИС-3 налог БС не удерживается
    b_single_iis = tp.rebalance_budget(
        [{"account_id": "IIS1", "account_type": "iis3", "secid": "LQDT", "sec_type": "etf", "val": 200_000.0}],
        [200_000.0], 100_000.0, 0.0, regime="bull", today=jan11, account_type="iis3",
    )
    assert "tax_hold_rub" not in b_single_iis
    assert b_single_iis["cash_avail_rub"] == pytest.approx(100_000.0)


def test_unified_pockets_funding_note_forced_sell_unconfirmed_and_profit_grossup():
    """Единая модель карманов: iis_reserved вычитается из cash/LQDT, forced_sell и unconfirmed не ломают перевод,
    прибыль LQDT добирается из свободного остатка LQDT без ложного дефицита."""
    jan12 = date(2027, 1, 12)
    _setup_pair(bs_report_date=jan12.isoformat(), iis_report_date=jan12.isoformat(), iis_period_from="2027-01-01")
    db.record_iis_contributions_from_report("DEMOIS2", [{"date": "2027-01-11", "amount": 200_000.0}])  # осталось 200k

    # Case A: cash=50k, LQDT=150k (bull, EQMX<10%), forced_sell=100k -> IIS забирает 50k кэш + 150k LQDT, БС остаётся 100k forced_sell
    port_a = [
        {"account_id": "DEMOBS", "account_type": "broker", "secid": "O1", "isin": "O1", "sec_type": "bond", "duration_days": 2000, "val": 500_000.0},
        {"account_id": "DEMOBS", "account_type": "broker", "secid": "LQDT", "isin": "LQDT", "sec_type": "etf", "quantity": 75_000, "val": 150_000.0},
        {"account_id": "DEMOIS2", "account_type": "iis3", "secid": "C1", "isin": "C1", "sec_type": "bond", "duration_days": 600, "val": 300_000.0},
    ]
    b_a = tp.account_rebalance_budgets(
        port_a, [_val(p) for p in port_a], _accs(50_000.0, bs_forced=100_000.0), regime="bull", today=jan12,
    )
    bs_a = b_a["accounts"]["DEMOBS"]
    # Жёсткий инвариант бюджета покупок БС
    assert bs_a["cash_avail_rub"] == 0.0
    assert bs_a["lqdt_excess_gross_rub"] == 0.0
    assert bs_a["forced_sell_net_rub"] == pytest.approx(100_000.0)
    assert bs_a["total_avail_rub"] == pytest.approx(
        bs_a["cash_avail_rub"] + bs_a["forced_sell_net_rub"] + bs_a["lqdt_excess_net_rub"]
    )
    # Подпись источника БС больше не врёт про «кэш»
    note_a = bp._dual_funding_note("БС", bs_a, bs_a["total_avail_rub"], b_a["lqdt_fee_pct"])
    assert note_a is not None and "продажа акций" in note_a and "кэш" not in note_a

    # transfer_hint при planned_rub=100k (оплачено forced_sell!) сохраняет весь перевод 200k
    h_a = iis_signals.transfer_hint(
        port_a, _val, today=jan12, budget=bs_a, planned_rub=100_000.0, snapshot_pnl={"DEMOBS|LQDT": 0.0},
    )
    assert h_a["cash_rub"] == pytest.approx(50_000.0)
    assert h_a["target_transfer_rub"] == pytest.approx(200_000.0)
    assert h_a["shortfall_rub"] < 500.0

    # Case B: unconfirmed_cash=30k вычтен из cash_avail (как в app.py), fund_sales продал только 20k из 50k LQDT -> 30k LQDT доступно!
    budget_b = {
        "account_id": "DEMOBS", "fresh": True,
        "cash_avail_rub": 50_000.0,
        "lqdt_excess_gross_rub": 50_000.0, "lqdt_excess_net_rub": 49_875.0,
    }
    port_b = [
        {"account_id": "DEMOBS", "account_type": "broker", "secid": "LQDT", "isin": "LQDT", "sec_type": "etf", "quantity": 25_000, "val": 50_000.0},
    ]
    h_b = iis_signals.transfer_hint(
        port_b, _val, today=jan12, budget=budget_b, planned_rub=100_000.0,
        fund_sales={"LQDT": 10_000.0}, snapshot_pnl={"DEMOBS|LQDT": 0.0},
    )
    assert h_b["target_transfer_rub"] == pytest.approx(30_000.0)
    assert len(h_b["sell_candidates"]) == 1 and h_b["sell_candidates"][0]["sell_rub"] == pytest.approx(30_000.0)

    # Case B2: если на счёте в БД подтверждённый остаток 20k, а в accounts_info попали 50k (30k расчётных купонов),
    # transfer_hint не отдаёт неподтверждённые рубли в cash_rub
    _setup_pair(
        bs_report_date=jan12.isoformat(), iis_report_date=jan12.isoformat(),
        iis_period_from="2027-01-01", bs_cash_only=20_000.0,
    )
    h_b2 = iis_signals.transfer_hint(
        port_a, _val, today=jan12, budget=bs_a, planned_rub=100_000.0, snapshot_pnl={"DEMOBS|LQDT": 0.0},
    )
    assert h_b2["cash_rub"] == pytest.approx(20_000.0)

    # Case C: избыток LQDT 500k (прибыль 100k -> НДФЛ 13%), нужно 200k -> добирает gross ~205.7k, shortfall=0!
    port_c = [
        {"account_id": "DEMOBS", "account_type": "broker", "secid": "LQDT", "isin": "LQDT", "sec_type": "etf", "quantity": 250_000, "val": 500_000.0},
    ]
    budget_c = {"account_id": "DEMOBS", "fresh": True, "cash_avail_rub": 0.0, "lqdt_excess_gross_rub": 500_000.0, "lqdt_excess_net_rub": 498_750.0}
    h_c = iis_signals.transfer_hint(
        port_c, _val, today=jan12, budget=budget_c, snapshot_pnl={"DEMOBS|LQDT": 100_000.0},
    )
    assert h_c["net_rub"] >= 200_000.0
    assert h_c["shortfall_rub"] == 0.0
    assert h_c["sale_tax_rub"] > 5_200.0
    assert h_c["est_deduction_rub"] == pytest.approx(26_000.0)

    # И через единый budget из account_rebalance_budgets (где 200k в Pocket 1, 300k в Pocket 2, БС ничего не покупает)
    b_c = tp.account_rebalance_budgets(
        port_c, [500_000.0], _accs(0.0), regime="bull", today=jan12,
    )["accounts"]["DEMOBS"]
    h_c_unified = iis_signals.transfer_hint(
        port_c, _val, today=jan12, budget=b_c, planned_rub=0.0, snapshot_pnl={"DEMOBS|LQDT": 100_000.0},
    )
    assert h_c_unified["net_rub"] >= 200_000.0
    assert h_c_unified["shortfall_rub"] == 0.0


def test_signals_threshold_dedup_year_boundary_and_refund_not_available(monkeypatch):
    """Порог 10 000 ₽, обратная дедупликация jan_plan -> jan_transfer, граница года и невключение возврата в доступное."""
    jan11 = date(2027, 1, 11)
    jan26 = date(2027, 1, 26)
    _setup_pair(bs_report_date=jan11.isoformat(), iis_report_date=jan11.isoformat(), iis_period_from="2027-01-01")
    db.add_manual_iis_contribution("DEMOIS2", "2026-12-31", 400_000.0)
    # Сверка не пересекает Новый год
    st = db.record_iis_contributions_from_report("DEMOIS2", [
        {"date": "2027-01-02", "amount": 390_001.0, "currency": "RUR", "comment": "Взнос"},
    ])
    assert st == {"inserted": 1, "reconciled": 0, "skipped": 0}
    # Остаток 9 999 ₽ < 10 000 ₽ -> сигнал молчит
    assert iis_signals.build_signals(today=jan11) == []

    # Остаток ровно 10 000 ₽ -> сигнал формируется
    with db.get_conn() as conn:
        conn.execute("DELETE FROM iis_contributions WHERE op_date LIKE '2027-%'")
    db.add_manual_iis_contribution("DEMOIS2", "2027-01-02", 390_000.0)
    assert [s["key"] for s in iis_signals.build_signals(today=jan11)] == ["jan_plan:2027"]

    sent: list[str] = []
    monkeypatch.setattr("tg_notifier.send_telegram_text", lambda txt, **kw: sent.append(txt) or True)
    r1 = iis_signals.run(today=jan11)
    assert r1["sent"] == ["jan_plan:2027"]
    # Через 15 дней отчёт БС устарел -> build_signals видит jan_transfer:2027, но run() не шлёт дубль после jan_plan:2027!
    r2 = iis_signals.run(today=jan26)
    assert r2["sent"] == [] and r2["pending"] == []
    assert len(sent) == 1

    # Прогноз возврата (50 000 ₽ в янв–мар) и будущие купоны НЕ входят в доступный net_rub / target_transfer_rub / gap_rub
    with db.get_conn() as conn:
        conn.execute("DELETE FROM iis_contributions WHERE op_date LIKE '2027-%'")
    port = [{"account_id": "DEMOBS", "account_type": "broker", "secid": "LQDT", "isin": "LQDT", "sec_type": "etf", "quantity": 50_000, "val": 100_000.0}]
    bs = tp.account_rebalance_budgets(port, [100_000.0], _accs(0.0), regime="bull", today=jan11)["accounts"]["DEMOBS"]
    sched = {"2027-03": [{"account_type": "broker", "pay_date": "2027-03-10", "coupon_rub": 10_000.0, "amort_rub": 0.0}]}
    h = iis_signals.transfer_hint(port, _val, today=jan11, budget=bs, schedule=sched, snapshot_pnl={"DEMOBS|LQDT": 0.0})
    assert h["refund_rub"] == pytest.approx(50_000.0)
    assert h["target_transfer_rub"] == pytest.approx(100_000.0)
    assert h["net_rub"] < 100_000.0
    assert h["shortfall_rub"] == pytest.approx(400_000.0 - h["net_rub"])
    assert h["gap_rub"] == pytest.approx(h["shortfall_rub"] - h["future_rub"])


def test_topologies_and_missing_history_consistency():
    """Согласованность при 1 ИИС без БС, 1 БС + 2 ИИС, 2 БС + 1 ИИС, отсутствии истории и дыре в отчётах."""
    jan12 = date(2027, 1, 12)
    port_3 = [
        {"account_id": "BS1", "account_type": "broker", "secid": "LQDT", "isin": "LQDT", "sec_type": "etf", "quantity": 100_000, "val": 200_000.0},
        {"account_id": "IIS1", "account_type": "iis3", "secid": "C1", "isin": "C1", "sec_type": "bond", "duration_days": 600, "val": 300_000.0},
        {"account_id": "IIS2", "account_type": "iis3", "secid": "C2", "isin": "C2", "sec_type": "bond", "duration_days": 600, "val": 200_000.0},
    ]

    # 1) Только 1 ИИС без БС -> transfer_hint is None, build_signals == []
    db.upsert_account({"account_id": "IIS1", "account_type": "iis3", "label": "ИИС-3", "opened_at": "2025-04-12", "report_date": jan12.isoformat(), "period_from": "2027-01-01"})
    assert iis_signals.transfer_hint([], _val, today=jan12) is None
    assert iis_signals.build_signals(today=jan12) == []

    # 2) 1 БС + 2 ИИС -> бюджет БС резервирует и налог, и ИИС (без двойного расхода с transfer_hint!)
    db.upsert_account({"account_id": "BS1", "account_type": "broker", "label": "БС", "report_date": jan12.isoformat(), "period_from": "2027-01-01"})
    db.upsert_account({"account_id": "IIS2", "account_type": "iis3", "label": "ИИС-3 №2", "opened_at": "2026-02-01", "report_date": jan12.isoformat(), "period_from": "2027-01-01"})
    db.record_iis_contributions_from_report("IIS1", [{"date": "2026-05-01", "amount": 400_000.0}])
    db.set_state("tax_report", {"2026": {"tax_to_pay_rub": 45_000.0}})
    acc_3 = [
        {"account_id": "BS1", "account_type": "broker", "label": "БС", "cash_rub": 100_000.0, "short_value_rub": 0.0, "report_age_days": 0},
        {"account_id": "IIS1", "account_type": "iis3", "label": "ИИС-3", "cash_rub": 0.0, "short_value_rub": 0.0, "report_age_days": 0},
        {"account_id": "IIS2", "account_type": "iis3", "label": "ИИС-3 №2", "cash_rub": 0.0, "short_value_rub": 0.0, "report_age_days": 0},
    ]
    bs_3 = tp.account_rebalance_budgets(port_3, [_val(p) for p in port_3], acc_3, regime="bull", today=jan12)["accounts"]["BS1"]
    h_3 = iis_signals.transfer_hint(port_3, _val, today=jan12, budget=bs_3, snapshot_pnl={"BS1|LQDT": 0.0})
    assert bs_3["tax_hold_rub"] == pytest.approx(45_000.0)
    assert bs_3["iis_reserved_rub"] > 250_000.0
    assert bs_3["total_avail_rub"] == 0.0
    assert h_3["cash_rub"] == pytest.approx(55_000.0)
    assert h_3["target_transfer_rub"] == pytest.approx(255_000.0)

    # 3) 2 БС + 1 ИИС -> неоднозначный источник БС: transfer_hint is None и нет ложного jan_transfer
    with db.get_conn() as conn:
        conn.execute("DELETE FROM accounts WHERE account_id = 'IIS2'")
    db.upsert_account({"account_id": "BS2", "account_type": "broker", "label": "БС №2", "report_date": jan12.isoformat(), "period_from": "2027-01-01"})
    assert iis_signals.transfer_hint(port_3[:2], _val, today=jan12, budget=bs_3) is None
    assert iis_signals.build_signals(today=jan12) == []

    # 4) Отсутствие истории взносов (0 в 2026 и 0 в 2027): БС не морозится, но transfer_hint вычитает planned_rub БС
    with db.get_conn() as conn:
        conn.execute("DELETE FROM accounts WHERE account_id = 'BS2'")
        conn.execute("DELETE FROM iis_contributions")
    db.set_state("tax_report", {})
    acc_2 = acc_3[:2]
    bs_nohist = tp.account_rebalance_budgets(port_3[:2], [_val(p) for p in port_3[:2]], acc_2, regime="bull", today=jan12)["accounts"]["BS1"]
    assert "iis_reserved_rub" not in bs_nohist
    assert bs_nohist["total_avail_rub"] > 290_000.0
    # Если БС тратит 200k на покупки (100k кэш + 100k LQDT), transfer_hint показывает только остаток ~100k (без двойного расхода)
    h_nohist = iis_signals.transfer_hint(
        port_3[:2], _val, today=jan12, budget=bs_nohist, planned_rub=200_000.0, snapshot_pnl={"BS1|LQDT": 0.0},
    )
    assert h_nohist["cash_rub"] == 0.0
    assert h_nohist["target_transfer_rub"] < 101_000.0


def test_single_bs_bond_picker_respects_january_tax_hold(monkeypatch):
    """Одиночный БС в bond_picker.run удерживает январский налог раньше принятия решения и сборки подбора."""
    jan11 = date(2027, 1, 11)
    db.upsert_account({
        "account_id": "BS1", "account_type": "broker", "label": "БС",
        "cash_rub": 50_000.0, "cash_rub_only": 50_000.0, "report_date": jan11.isoformat(),
    })
    db.set_state("account", {
        "cash_rub": 50_000.0, "cash_rub_only": 50_000.0, "report_date": jan11.isoformat(),
    })
    db.set_state("tax_report", {"2026": {"tax_to_pay_rub": 45_000.0}})
    db.set_state("market_regime", {"regime": "bull", "date": jan11.isoformat()})
    db.save_portfolio([
        {"account_id": "BS1", "account_type": "broker", "isin": "SU26243RMFS4", "secid": "SU26243RMFS4",
         "name": "ОФЗ 26243", "sec_type": "bond", "currency": "RUB", "quantity": 500, "live_price": 100.0,
         "facevalue": 1_000.0, "value_rub": 500_000.0, "duration_days": 2000},
    ], account_id="BS1")
    monkeypatch.setattr(bp, "today_msk", lambda now=None: jan11)
    monkeypatch.setattr("moex_client.calculate_cashflows", lambda *args, **kwargs: {"flows": []})
    res = bp.run(dry=True, today=jan11, value_fn=lambda p: float(p.get("value_rub") or 0.0), send_tg=False)
    # 50k - 3k fee_reserve = 47k, минус 45k налог = 2k < 5k -> подбор не запускается!
    assert res["decision"]["run"] is False
    assert res["status"] == "skip"


def test_incomplete_data_year_boundary_partial_full_market_floors_and_iis_tail():
    """Неполные данные (отчёт 30.12 на 05.01, дыра 12–24.01), частичный/полный взнос,
    бычий 5% буфер, reversal_watch 15% и хвост LQDT < 5000 после iis_reserved_rub."""
    # 1) Отчёт БС от 30.12 на 05.01: бюджет БС на паузе (fail-closed), transfer_hint просит свежий отчёт
    _setup_pair(bs_report_date="2026-12-30", iis_report_date="2027-01-05", iis_period_from="2027-01-01")
    db.record_iis_contributions_from_report("DEMOIS2", [{"date": "2026-03-01", "amount": 400_000.0}])
    jan5 = date(2027, 1, 5)
    port = [
        {"account_id": "DEMOBS", "account_type": "broker", "secid": "LQDT", "isin": "LQDT", "sec_type": "etf", "quantity": 100_000, "val": 200_000.0},
        {"account_id": "DEMOIS2", "account_type": "iis3", "secid": "C1", "isin": "C1", "sec_type": "bond", "duration_days": 600, "val": 800_000.0},
    ]
    bs_j5 = tp.account_rebalance_budgets(
        port, [_val(p) for p in port], _accs(150_000.0, bs_age=6, iis_age=0), regime="bull", today=jan5,
    )["accounts"]["DEMOBS"]
    h_j5 = iis_signals.transfer_hint(port, _val, today=jan5, budget=bs_j5)
    assert bs_j5["iis_reserved_rub"] > 349_000.0 and bs_j5["total_avail_rub"] == 0.0
    assert h_j5["is_partial"] is True and h_j5["sell_candidates"] == []

    # 2) Дыра в истории 12.01–24.01: 31.01 БС на паузе, 01.02 пауза ограничена январём, transfer_hint — is_partial
    _setup_pair(bs_report_date="2027-01-31", iis_report_date="2027-01-31", iis_period_from="2027-01-25")
    db.record_report_import("DEMOIS2", "2027-01-11", "h1", period_from="2027-01-01")
    db.record_report_import("DEMOIS2", "2027-01-31", "h2", period_from="2027-01-25")
    jan31, feb01 = date(2027, 1, 31), date(2027, 2, 1)
    assert iis_signals.funding_need(jan31) == pytest.approx(400_000.0)
    assert iis_signals.funding_need(feb01) == 0.0
    bs_feb = tp.account_rebalance_budgets(
        port, [_val(p) for p in port], _accs(150_000.0, bs_age=1, iis_age=1), regime="bull", today=feb01,
    )["accounts"]["DEMOBS"]
    assert iis_signals.transfer_hint(port, _val, today=feb01, budget=bs_feb)["is_partial"] is True

    # 3) Частичный взнос 250k -> остаток 150k, хвост LQDT после iis_reserved_rub < 5000 обнуляется для БС,
    #    полный взнос 400k -> снимает резерв и скрывает подсказку и сигналы
    jan12 = date(2027, 1, 12)
    with db.get_conn() as conn:
        conn.execute("DELETE FROM report_imports")
        conn.execute("DELETE FROM iis_contributions")
    _setup_pair(bs_report_date=jan12.isoformat(), iis_report_date=jan12.isoformat(), iis_period_from="2027-01-01")
    db.record_iis_contributions_from_report("DEMOIS2", [{"date": "2027-01-11", "amount": 250_000.0}])
    port_tail = [
        {"account_id": "DEMOBS", "account_type": "broker", "secid": "LQDT", "isin": "LQDT", "sec_type": "etf", "quantity": 76_500, "val": 153_000.0},
        {"account_id": "DEMOIS2", "account_type": "iis3", "secid": "C1", "isin": "C1", "sec_type": "bond", "duration_days": 600, "val": 847_000.0},
    ]
    bs_tail = tp.account_rebalance_budgets(
        port_tail, [_val(p) for p in port_tail], _accs(0.0), regime="bull", today=jan12,
    )["accounts"]["DEMOBS"]
    # Из 153k LQDT ~150.15k уходит в ИИС, хвост ~2.85k < 5000 обнулён для покупок БС
    assert bs_tail["iis_reserved_rub"] == pytest.approx(150_000.0)
    assert bs_tail["lqdt_excess_gross_rub"] == 0.0
    assert bs_tail["total_avail_rub"] == 0.0
    h_tail = iis_signals.transfer_hint(
        port_tail, _val, today=jan12, budget=bs_tail, snapshot_pnl={"DEMOBS|LQDT": 0.0},
    )
    assert h_tail["net_rub"] >= 150_000.0 and h_tail["shortfall_rub"] == 0.0

    # Полный взнос 400k
    db.add_manual_iis_contribution("DEMOIS2", jan12.isoformat(), 150_000.0)
    bs_full = tp.account_rebalance_budgets(
        port_tail, [_val(p) for p in port_tail], _accs(0.0), regime="bull", today=jan12,
    )["accounts"]["DEMOBS"]
    assert "iis_reserved_rub" not in bs_full
    assert bs_full["total_avail_rub"] > 150_000.0
    assert iis_signals.transfer_hint(port_tail, _val, today=jan12, budget=bs_full) is None
    assert iis_signals.build_signals(today=jan12) == []

    # 4) Бычий 5% буфер LQDT при EQMX >= 10% и bear reversal_watch 15% защищены в декабрьской копилке
    dec20 = date(2026, 12, 20)
    _setup_pair(bs_report_date=dec20.isoformat(), iis_report_date=dec20.isoformat(), iis_period_from="2026-01-01")
    db.record_iis_contributions_from_report("DEMOIS2", [{"date": "2026-02-10", "amount": 400_000.0}])
    port_bull = [
        {"account_id": "DEMOBS", "account_type": "broker", "secid": "EQMX", "isin": "EQMX", "sec_type": "etf", "val": 150_000.0},
        {"account_id": "DEMOBS", "account_type": "broker", "secid": "LQDT", "isin": "LQDT", "sec_type": "etf", "quantity": 50_000, "val": 100_000.0},
        {"account_id": "DEMOBS", "account_type": "broker", "secid": "O1", "isin": "O1", "sec_type": "bond", "duration_days": 2000, "val": 450_000.0},
        {"account_id": "DEMOIS2", "account_type": "iis3", "secid": "C1", "isin": "C1", "sec_type": "bond", "duration_days": 600, "val": 300_000.0},
    ]
    # pie=1M, bull + EQMX 15% -> 5% буфер = 50k; из 100k LQDT свободно под копилку только 50k
    piggy_bull = iis_signals.december_iis_piggybank(port_bull, _val, today=dec20, cash_rub=0.0, regime="bull")
    assert piggy_bull["lqdt_reserve_rub"] == pytest.approx(50_000.0)
    assert piggy_bull["ready_rub"] == pytest.approx(50_000.0)
    # На развороте reversal_watch в bear весь LQDT на паузе (lqdt_free_rub == 0)
    piggy_rev = iis_signals.december_iis_piggybank(
        port_bull, _val, today=dec20, cash_rub=40_000.0, regime="bear", reversal_watch=True,
    )
    assert piggy_rev["lqdt_free_rub"] == 0.0
    assert piggy_rev["ready_rub"] == 0.0  # 40k кэш уходит в добор 15% резерва (156k - 100k = 56k > 40k)



def test_unknown_regime_keeps_money_fund_unavailable():
    port = [
        {"account_id": "BS1", "account_type": "broker", "secid": "LQDT", "isin": "LQDT",
         "sec_type": "etf", "quantity": 100000, "val": 200000.0},
        {"account_id": "BS1", "account_type": "broker", "secid": "O1", "isin": "O1",
         "sec_type": "bond", "val": 500000.0},
    ]
    state = tp.broker_piggybank_readiness(port, _val, cash_rub=100000, regime="unknown")
    assert state["lqdt_free_rub"] == 0
    assert state["ready_rub"] == 100000


def test_tax_read_failure_blocks_broker_budget(monkeypatch):
    original = db.get_state
    def read_state(key, *args, **kwargs):
        if key == "tax_report":
            raise RuntimeError("unavailable")
        return original(key, *args, **kwargs)
    monkeypatch.setattr(db, "get_state", read_state)
    day = date(2027, 1, 12)
    port = [{"account_id": "BS1", "account_type": "broker", "sec_type": "bond", "val": 500000.0}]
    single = tp.rebalance_budget(port, [500000.0], 100000, regime="bull", today=day)
    assert single["tax_unknown"] and single["total_avail_rub"] == 0
    accounts = [{"account_id": "BS1", "account_type": "broker", "cash_rub": 100000,
                 "short_value_rub": 0, "report_age_days": 0}]
    budget = tp.account_rebalance_budgets(port, [500000.0], accounts, regime="bull", today=day)
    assert budget["accounts"]["BS1"]["tax_unknown"]
    assert not budget["accounts"]["BS1"]["fresh"]


def test_transfer_lot_rounding_caps_contribution_and_reserves_incomplete_sales():
    day = date(2027, 1, 12)
    _setup_pair(bs_report_date=day.isoformat(), iis_report_date=day.isoformat(), iis_period_from="2027-01-01")
    db.record_iis_contributions_from_report("DEMOIS2", [{"date": "2027-01-11", "amount": 200000}])
    port = [{"account_id": "DEMOBS", "account_type": "broker", "secid": "LQDT", "isin": "LQDT",
             "sec_type": "etf", "quantity": 300, "lot_size": 10, "val": 300000.0}]
    budget = dict(account_id="DEMOBS", fresh=True, cash_avail_rub=0,
                  lqdt_excess_gross_rub=300000, lqdt_excess_net_rub=299250,
                  iis_lqdt_pool_gross_rub=300000)
    hint = iis_signals.transfer_hint(port, _val, today=day, budget=budget,
                                    planned_rub=50000, fund_sales={}, snapshot_pnl={"DEMOBS|LQDT": 0})
    assert hint["target_transfer_rub"] <= 200000
    assert hint["net_rub"] <= 200000
    assert sum(r["sell_rub"] for r in hint["sell_candidates"]) <= 250000
    assert all(r["qty"] % 10 == 0 for r in hint["sell_candidates"])


@pytest.mark.parametrize("lot,options,expected_sale,remaining", [
    (100, {}, True, 2_000),
    (100, {}, True, 400_000),
    (300, {}, False, 400_000),
    (100, {"planned_rub": 100.0}, False, 400_000),
    (100, {"fund_sales": {"LQDT": 1}}, False, 400_000),
    (100, {"blocked": {"LQDT"}}, False, 400_000),
    (100, {"snapshot_pnl": {}}, False, 400_000),
])
def test_one_january_sale_funds_tax_and_iis(lot, options, expected_sale, remaining):
    day = date(2027, 1, 12)
    _setup_pair(bs_report_date=day.isoformat(), iis_report_date=day.isoformat(), iis_period_from="2027-01-01")
    if remaining < 400_000:
        db.record_iis_contributions_from_report("DEMOIS2", [{"date": "2027-01-11", "amount": 400_000 - remaining}])
    db.set_state("tax_report", {"2026": {"tax_to_pay_rub": 1_000.0}})
    port = [{"account_id": "DEMOBS", "account_type": "broker", "secid": "LQDT", "isin": "LQDT",
             "sec_type": "etf", "quantity": 500, "lot_size": lot, "val": 5_000.0}]
    budget = tp.account_rebalance_budgets(
        port, [_val(p) for p in port], _accs(0.0), regime="bull", today=day,
    )["accounts"]["DEMOBS"]
    assert budget["total_avail_rub"] == 0
    kwargs = {"snapshot_pnl": {"DEMOBS|LQDT": 500.0}, **options}
    hint = iis_signals.transfer_hint(port, _val, today=day, budget=budget, **kwargs)
    assert bool(hint["sell_candidates"]) is expected_sale
    if expected_sale:
        sale, = hint["sell_candidates"]
        assert sale["qty"] == 500
        assert sale["sell_rub"] == 5_000
        assert hint["tax_from_sale_rub"] == 1_000
        assert hint["sale_tax_rub"] > 0 and hint["sale_cost_rub"] > 0
        assert hint["net_rub"] == pytest.approx(min(remaining, 4_000 - hint["sale_tax_rub"] - hint["sale_cost_rub"]))
    else:
        assert hint["net_rub"] == 0


def test_lqdt_profit_tax_only_when_pnl_known():
    gross, pnl, tax, fee = 400_000.0, 20_000.0, 0.13, 0.0
    plain = tp._apply_broker_reserves(free_cash=0.0, lqdt_excess_gross=gross, fee_pct=fee, tax_due=0.0)
    assert plain["lqdt_excess_net_rub"] == pytest.approx(gross)
    loss = tp._apply_broker_reserves(
        free_cash=0.0, lqdt_excess_gross=gross, fee_pct=fee, tax_due=0.0,
        lqdt_pnl_rub=-1_000.0, lqdt_value_rub=gross, income_tax_rate=tax,
    )
    assert loss["lqdt_excess_net_rub"] == pytest.approx(gross)
    unknown = tp._apply_broker_reserves(
        free_cash=0.0, lqdt_excess_gross=gross, fee_pct=fee, tax_due=0.0,
        lqdt_pnl_rub=pnl, lqdt_value_rub=None, income_tax_rate=tax,
    )
    assert unknown["lqdt_excess_net_rub"] == pytest.approx(gross)
    known = tp._apply_broker_reserves(
        free_cash=0.0, lqdt_excess_gross=gross, fee_pct=fee, tax_due=0.0,
        lqdt_pnl_rub=pnl, lqdt_value_rub=gross, income_tax_rate=tax,
    )
    assert known["lqdt_excess_net_rub"] == pytest.approx(397_400.0)


def test_december_tax_to_pay_reserves_broker_budget_and_january_stays_prior_year():
    """В декабре бюджет БС удерживает tax_to_pay_rub этого года. Январь читает year - 1. ИИС-3 — 0."""
    dec = date(2026, 12, 18)
    port = [{
        "account_id": "BS1", "account_type": "broker", "secid": "LQDT", "isin": "LQDT",
        "sec_type": "etf", "val": 200_000.0,
    }]
    values = [200_000.0]
    acc = [{
        "account_id": "BS1", "account_type": "broker", "label": "БС",
        "cash_rub": 80_000.0, "short_value_rub": 0.0, "report_age_days": 0,
    }]

    def budgets(today):
        single = tp.rebalance_budget(port, values, 80_000.0, 0.0, regime="bull", today=today)
        multi = tp.account_rebalance_budgets(port, values, acc, regime="bull", today=today)["accounts"]["BS1"]
        return single, multi

    bare_s, bare_m = budgets(dec)
    assert bare_s.get("tax_hold_rub", 0.0) == 0.0
    assert bare_m.get("tax_hold_rub", 0.0) == 0.0
    assert tp._january_tax_due(dec) == 0.0

    db.set_state("tax_report", {"2025": {"tax_to_pay_rub": 45_000.0}})
    assert tp._january_tax_due(dec) == 0.0
    old_s, old_m = budgets(dec)
    assert old_s.get("tax_hold_rub", 0.0) == 0.0 and old_s["cash_avail_rub"] == pytest.approx(bare_s["cash_avail_rub"])
    assert old_m.get("tax_hold_rub", 0.0) == 0.0 and old_m["cash_avail_rub"] == pytest.approx(bare_m["cash_avail_rub"])

    db.set_state("tax_report", {"2026": {"taxable_base_rub": 1.0}})
    assert tp._january_tax_due(dec) == 0.0
    db.set_state("tax_report", {"2026": {"tax_to_pay_rub": 0.0}})
    assert tp._january_tax_due(dec) == 0.0
    db.set_state("tax_report", {"2026": {"tax_to_pay_rub": -10.0}})
    assert tp._january_tax_due(dec) == 0.0
    zero_s, _zero_m = budgets(dec)
    assert zero_s.get("tax_hold_rub", 0.0) == 0.0
    assert zero_s["cash_avail_rub"] == pytest.approx(bare_s["cash_avail_rub"])

    db.set_state("tax_report", {"2026": {"tax_to_pay_rub": 45_000.0}})
    assert tp._january_tax_due(dec) == pytest.approx(45_000.0)
    held_s, held_m = budgets(dec)
    assert held_s["tax_hold_rub"] == pytest.approx(45_000.0)
    assert held_m["tax_hold_rub"] == pytest.approx(45_000.0)
    assert held_s["cash_avail_rub"] == pytest.approx(bare_s["cash_avail_rub"] - 45_000.0)
    assert held_m["cash_avail_rub"] == pytest.approx(bare_m["cash_avail_rub"] - 45_000.0)
    assert held_s["total_avail_rub"] == pytest.approx(bare_s["total_avail_rub"] - 45_000.0)

    iis_port = [{
        "account_id": "IIS1", "account_type": "iis3", "secid": "LQDT", "isin": "LQDT",
        "sec_type": "etf", "val": 200_000.0,
    }]
    iis_budget = tp.rebalance_budget(
        iis_port, values, 80_000.0, 0.0, regime="bull", today=dec, account_type="iis3",
    )
    assert "tax_hold_rub" not in iis_budget
    assert iis_budget["cash_avail_rub"] == pytest.approx(80_000.0)

    jan = date(2027, 1, 11)
    assert tp._january_tax_due(jan) == pytest.approx(45_000.0)
    jan_s, jan_m = budgets(jan)
    assert jan_s["tax_hold_rub"] == pytest.approx(45_000.0)
    assert jan_m["tax_hold_rub"] == pytest.approx(45_000.0)
    db.set_state("tax_report", {
        "2026": {"tax_to_pay_rub": 45_000.0},
        "2027": {"tax_to_pay_rub": 9_000.0},
    })
    assert tp._january_tax_due(jan) == pytest.approx(45_000.0)
    assert tp.rebalance_budget(port, values, 80_000.0, 0.0, regime="bull", today=jan)["tax_hold_rub"] == pytest.approx(45_000.0)
    dec_next = date(2027, 12, 1)
    assert tp._january_tax_due(dec_next) == pytest.approx(9_000.0)


def test_lqdt_tax_and_iis_sale_use_half_spread_purchase_net_does_not():
    """0,05% вала снимается с продажи под налог и перевод, но не с чистой суммы покупок БС."""
    import fees
    gross = 109_200.0
    purchase = tp._apply_broker_reserves(
        free_cash=0.0, lqdt_excess_gross=gross, fee_pct=0.1, tax_due=0.0,
    )
    assert purchase["lqdt_excess_net_rub"] == pytest.approx(gross * 0.999)

    taxed = tp._apply_broker_reserves(
        free_cash=0.0, lqdt_excess_gross=100_000.0, fee_pct=0.0, tax_due=10_000.0,
    )
    assert taxed["tax_hold_rub"] == pytest.approx(10_000.0)
    assert taxed["lqdt_excess_net_rub"] == pytest.approx(89_995.0, abs=0.02)

    moved = tp._apply_broker_reserves(
        free_cash=0.0, lqdt_excess_gross=120_000.0, fee_pct=0.1, tax_due=0.0,
        iis_funding_need=400_000.0,
    )
    keep = 1.0 - 0.001 - fees.LQDT_SELL_SPREAD_RATE
    assert moved["iis_lqdt_excess_gross_rub"] == pytest.approx(120_000.0)
    assert moved["iis_lqdt_excess_net_rub"] == pytest.approx(120_000.0 * keep, abs=0.02)
    assert moved["lqdt_excess_net_rub"] == 0.0
    assert fees.LQDT_SELL_SPREAD_RATE == pytest.approx(0.0005)
