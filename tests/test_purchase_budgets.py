"""Регрессии точности сумм в target_buy_suggestions и bond_picker (синтетические данные).

Проверяют:
- округление вниз в подсказках фондов (9600 и смежные границы, совместные покупки, копилка+резерв);
- отсутствие двойного использования живых рублей ИИС-3 в фазе 3 и монотонность без длительностей;
- fail-closed обработку неполной оценки (None, 0.0, NaN, -500.0) в card_data, violations, prepare и run;
- учёт расходов, цены лота, общего и покорзинного бюджета без подмены справочного ориентира живым;
- инвариант «итог по каждому счёту не больше доступного» на сетке 80 синтетических конфигураций.
"""
from __future__ import annotations

import random
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import pytest

import bond_picker as bp
import db
import target_portfolio as tp

TODAY = date(2026, 12, 14)
NOW_UTC = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
NOW_MSK = datetime(2026, 12, 14, 15, 40, tzinfo=ZoneInfo("Europe/Moscow"))
FRESH_RATING_AT = (NOW_UTC - timedelta(days=2)).isoformat()
KEY_RATE = 14.0

FLOATER_CARD = {"BOND_TYPE": "Облигация с плавающим купоном"}
GOOD_ISS_CARD = {
    "TYPE": "exchange_bond",
    "BOND_TYPE": "Облигация с фиксированным (известным) купоном",
    "AMORTBOND": "0",
    "ISQUALIFIEDINVESTORS": "0",
    "HASDEFAULT": "0",
    "HASTECHNICALDEFAULT": "0",
    "EMITTER_ID": "100",
}


def _val(p: dict[str, Any]) -> Any:
    return p["value_rub"]


def _make_portfolio(
    *,
    long_ofz_bs: float = 250_000.0,
    corp_iis: float = 300_000.0,
    ofz_floater_iis: float = 75_000.0,
    corp_floater_iis: float = 75_000.0,
    fx_iis: float = 100_000.0,
    gold_bs: float = 50_000.0,
    lqdt_bs: float = 0.0,
    lqdt_iis: float = 0.0,
    eqmx_bs: float = 150_000.0,
    with_durations: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    port: list[dict[str, Any]] = []
    if long_ofz_bs > 0:
        row = {
            "account_id": "bs1", "account_type": "broker", "account_label": "БС",
            "isin": "SU26243RMFS4", "secid": "SU26243RMFS4", "name": "ОФЗ 26243",
            "sec_type": "bond", "currency": "RUB",
            "quantity": max(1, round(long_ofz_bs / 1000.0)), "ytm": 14.5,
            "live_price": 75.0, "coupon_rate": 9.8, "value_rub": long_ofz_bs,
        }
        if with_durations:
            row["duration_days"] = 2000.0
        port.append(row)
    if corp_iis > 0:
        each = round(corp_iis / 6.0, 2)
        for i in range(6):
            row = {
                "account_id": "iis1", "account_type": "iis3", "account_label": "ИИС-3",
                "isin": f"RU000CORP00{i}", "secid": f"CORP{i}", "name": f"Корп{chr(1040 + i)} 1Р1",
                "sec_type": "bond", "currency": "RUB",
                "quantity": max(1, round(each / 1000.0)), "value_rub": each,
            }
            if with_durations:
                row["duration_days"] = 650.0
            port.append(row)
    if ofz_floater_iis > 0:
        row = {
            "account_id": "iis1", "account_type": "iis3", "account_label": "ИИС-3",
            "isin": "SU29014RMFS6", "secid": "SU29014RMFS6", "name": "ОФЗ 29014",
            "sec_type": "bond", "currency": "RUB",
            "quantity": max(1, round(ofz_floater_iis / 1000.0)), "value_rub": ofz_floater_iis,
        }
        if with_durations:
            row["duration_days"] = 180.0
        port.append(row)
    if corp_floater_iis > 0:
        each_fl = round(corp_floater_iis / 2.0, 2)
        for i in range(2):
            row = {
                "account_id": "iis1", "account_type": "iis3", "account_label": "ИИС-3",
                "isin": f"RU000FLTR00{i}", "secid": f"FLTR{i}", "name": f"Флоат{chr(1040 + i)} 1Р1",
                "sec_type": "bond", "currency": "RUB",
                "quantity": max(1, round(each_fl / 1000.0)), "value_rub": each_fl,
            }
            if with_durations:
                row["duration_days"] = 900.0
            port.append(row)
    if fx_iis > 0:
        for i, ccy in enumerate(("USD", "CNY")):
            half = round(fx_iis / 2.0, 2)
            row = {
                "account_id": "iis1", "account_type": "iis3", "account_label": "ИИС-3",
                "isin": f"RU000FX000{i}", "secid": f"FX{ccy}", "name": f"Вал{ccy} 1Р1",
                "sec_type": "bond", "currency": ccy, "faceunit": ccy,
                "quantity": max(1, round(half / 1000.0)), "value_rub": half,
            }
            if with_durations:
                row["duration_days"] = 600.0
            port.append(row)
    if gold_bs > 0:
        port.append({
            "account_id": "bs1", "account_type": "broker", "account_label": "БС",
            "isin": "RU000GOLD001", "secid": "GOLD", "name": "ВИМ Золото",
            "sec_type": "stock", "currency": "RUB",
            "quantity": max(1, round(gold_bs / 100.0)), "value_rub": gold_bs,
        })
    if lqdt_bs > 0:
        port.append({
            "account_id": "bs1", "account_type": "broker", "account_label": "БС",
            "isin": "RU000LQDTBS", "secid": "LQDT", "name": "ВИМ Ликвидность",
            "sec_type": "stock", "currency": "RUB",
            "quantity": max(1, round(lqdt_bs)), "value_rub": lqdt_bs,
        })
    if lqdt_iis > 0:
        port.append({
            "account_id": "iis1", "account_type": "iis3", "account_label": "ИИС-3",
            "isin": "RU000LQDTIIS", "secid": "LQDT", "name": "ВИМ Ликвидность",
            "sec_type": "stock", "currency": "RUB",
            "quantity": max(1, round(lqdt_iis)), "value_rub": lqdt_iis,
        })
    if eqmx_bs > 0:
        port.append({
            "account_id": "bs1", "account_type": "broker", "account_label": "БС",
            "isin": "RU000A101EJ5", "secid": "EQMX", "name": "ВИМ Индекс МосБиржи",
            "sec_type": "stock", "currency": "RUB",
            "quantity": max(1, round(eqmx_bs / 120.0)), "value_rub": eqmx_bs,
        })

    cards = {
        "FLTR0": {"secid": "FLTR0", "isin": "RU000FLTR000", "card": FLOATER_CARD},
        "FLTR1": {"secid": "FLTR1", "isin": "RU000FLTR001", "card": FLOATER_CARD},
    }
    ratings = {
        p["isin"]: {"rating": "AA", "updated_at": FRESH_RATING_AT}
        for p in port if tp.is_bond(p)
    }
    return port, cards, ratings


def _make_accs(
    *,
    bs_cash: float | None = 0.0,
    iis_cash: float | None = 0.0,
    bs_age: int | None = 1,
    iis_age: int | None = 1,
    bs_forced: float = 0.0,
    iis_forced: float = 0.0,
) -> list[dict[str, Any]]:
    return [
        {
            "account_id": "bs1", "account_type": "broker", "label": "БС",
            "cash_rub": bs_cash, "short_value_rub": 0.0,
            "report_age_days": bs_age, "forced_sell_net_rub": bs_forced,
        },
        {
            "account_id": "iis1", "account_type": "iis3", "label": "ИИС-3",
            "cash_rub": iis_cash, "short_value_rub": 0.0,
            "report_age_days": iis_age, "forced_sell_net_rub": iis_forced,
        },
    ]


def _seed_cards_and_rate(cards: dict[str, dict[str, Any]], key_rate: float = KEY_RATE) -> None:
    db.set_state("key_rate_cbr", {"rate": key_rate, "at": NOW_UTC.isoformat()})
    for secid, entry in cards.items():
        db.save_bond_card(secid, entry.get("isin") or secid, entry["card"])


def _board_row(
    secid: str,
    *,
    offer: float = 95.0,
    ytm: float = 18.0,
    dur: float = 547.5,
    gspread: int = 320,
    board: str = "TQCB",
    accrued: float = 10.0,
    secname: str | None = None,
) -> dict[str, Any]:
    return {
        "SECID": secid, "ISIN": secid, "BOARDID": board,
        "SHORTNAME": f"Выпуск {secid}", "SECNAME": secname or f"Выпуск {secid}",
        "FACEUNIT": "SUR", "CURRENCYID": "SUR",
        "SECTYPE": "3" if board == "TQOB" else "8",
        "BONDTYPE": "Облигация с фиксированным (известным) купоном",
        "COUPON_DETAILS": "Фиксированный с известными купонами",
        "BONDSUBTYPE": "До погашения", "FACEVALUE_TYPE": "Фиксированный",
        "LOTSIZE": 1, "FACEVALUE": 1000.0,
        "MATDATE": (TODAY + timedelta(days=int(max(dur * 1.2, 400)))).isoformat(),
        "OFFERDATE": None, "PUTOPTIONDATE": None, "BUYBACKDATE": "0000-00-00", "CALLOPTIONDATE": None,
        "OFFER": offer, "BID": round(offer - 0.2, 2), "LAST": offer, "PREVPRICE": offer,
        "ACCRUEDINT": accrued, "OFFERDEPTHT": 1000, "TRADINGSTATUS": "T",
        "Y_EFFECTIVEYIELD": ytm, "Y_YIELDDATETYPE": "MATDATE", "Y_DURATION": dur,
        "Y_GSPREADBP": gspread, "Y_PRICE": offer,
    }


def _cand(
    secid: str,
    *,
    kind: str = "corp",
    offer: float = 95.0,
    accrued: float = 10.0,
    duration_days: float = 600.0,
    shown_yield: float = 18.0,
    room_rub: float = 50_000.0,
    offer_qty: int = 1000,
    sector: str | None = None,
    sector_room_rub: float | None = None,
    low_room_rub: float | None = None,
    is_floater: bool = False,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "secid": secid, "isin": secid, "name": f"Выпуск {secid}", "kind": kind,
        "emitter_id": f"E_{secid}", "group": f"e:E_{secid}", "rating": "AA",
        "offer": offer, "bid": round(offer - 0.2, 2), "accrued": accrued,
        "offer_qty": offer_qty, "shown_yield": shown_yield, "shown_yield_exact": shown_yield,
        "yield_pct": shown_yield + 0.5, "premium": 3.5, "duration_days": duration_days,
        "horizon_date": (TODAY + timedelta(days=int(max(duration_days, 365)))).isoformat(),
        "room_rub": room_rub, "avg_value_rub": 10_000_000.0, "is_floater": is_floater,
    }
    if sector is not None:
        row["sector"] = sector
        row["sector_room_rub"] = sector_room_rub if sector_room_rub is not None else room_rub
    if low_room_rub is not None:
        row["low_room_rub"] = low_room_rub
    return row


# ===========================================================================
# 1. Округление подсказок фондов: 9600 и границы (без перерасхода)
# ===========================================================================

@pytest.mark.parametrize("bs_cash, expected_need", [
    (4_999.0, None),
    (5_000.0, 5_000),
    (5_500.0, 5_000),
    (5_999.99, 5_000),
    (9_499.0, 9_000),
    (9_500.0, 9_000),
    (9_600.0, 9_000),
    (9_999.99, 9_000),
    (10_000.0, 10_000),
    (14_600.0, 14_000),
])
def test_target_buy_suggestions_floor_boundaries_never_overshoot(bs_cash: float, expected_need: int | None):
    """Округление need_rub вниз до 1 000 ₽ на 9600 и всех границах исключает перерасход."""
    port, cards, _ = _make_portfolio(
        gold_bs=20_000.0,
        eqmx_bs=180_000.0 - bs_cash,
    )
    _seed_cards_and_rate(cards)
    accs = _make_accs(bs_cash=bs_cash, iis_cash=0.0)
    budgets = tp.account_rebalance_budgets(port, [_val(p) for p in port], accs, regime="bull", today=TODAY)
    alloc = tp.allocate_buckets_asset_location(port, [_val(p) for p in port], budgets, regime="bull", key_rate=KEY_RATE, cards=cards)
    buys = tp.target_buy_suggestions(port, _val, None, 0.0, regime="bull", accounts_info=accs)
    gold_rows = [b for b in buys if b["secid"] == "GOLD" and b.get("account_id") == "bs1"]
    bs_avail = budgets["accounts"]["bs1"]["total_avail_rub"]

    if expected_need is None:
        assert gold_rows == []
    else:
        assert len(gold_rows) == 1
        assert gold_rows[0]["need_rub"] == expected_need
        assert gold_rows[0]["need_rub"] <= bs_avail
        assert gold_rows[0]["need_rub"] + alloc["bond_budgets"]["bs1"] <= bs_avail


def test_target_buy_suggestions_joint_eqmx_gold_and_bear_reserve_piggybank():
    """Совместные EQMX+GOLD и резерв LQDT+копилка не превышают доступный кэш счёта."""
    # 1) Совместные EQMX + GOLD на одном БС при кэше 11 600 ₽ (каждая корзина < 6 000 ₽ -> 5 000 + 5 000 <= 11 600)
    port_j, cards_j, _ = _make_portfolio(
        long_ofz_bs=350_000.0, corp_iis=350_000.0, ofz_floater_iis=100_000.0,
        corp_floater_iis=50_000.0, fx_iis=100_000.0,
        gold_bs=20_000.0, eqmx_bs=18_400.0,
    )
    _seed_cards_and_rate(cards_j)
    accs_j = _make_accs(bs_cash=11_600.0, iis_cash=0.0)
    b_j = tp.account_rebalance_budgets(port_j, [_val(p) for p in port_j], accs_j, regime="bull", today=TODAY)
    a_j = tp.allocate_buckets_asset_location(port_j, [_val(p) for p in port_j], b_j, regime="bull", key_rate=KEY_RATE, cards=cards_j)
    buys_j = tp.target_buy_suggestions(port_j, _val, None, 0.0, regime="bull", accounts_info=accs_j)
    non_money_sum = sum(b["need_rub"] for b in buys_j if b.get("account_id") == "bs1" and b["secid"] != "LQDT")
    assert non_money_sum >= 5_000
    assert non_money_sum + a_j["bond_budgets"]["bs1"] <= b_j["accounts"]["bs1"]["total_avail_rub"]

    # 2) Медвежий резерв LQDT 9 600 ₽ (без перерасхода: 9 000 <= 9 600)
    port_bear, cards_b, _ = _make_portfolio(
        eqmx_bs=0.0, ofz_floater_iis=125_000.0, corp_floater_iis=125_000.0, lqdt_bs=50_000.0,
    )
    _seed_cards_and_rate(cards_b)
    accs_b = _make_accs(bs_cash=9_600.0, iis_cash=0.0)
    buys_b = tp.target_buy_suggestions(port_bear, _val, None, 0.0, regime="bear", accounts_info=accs_b)
    lqdt_b = [b for b in buys_b if b["secid"] == "LQDT" and b.get("account_id") == "bs1"]
    assert len(lqdt_b) == 1 and lqdt_b[0]["need_rub"] == 9_000

    # 3) Медвежий резерв (5 600) + копилка (5 000) на кэше 10 600 -> 10 000 <= 10 600
    port_p, cards_p, _ = _make_portfolio(
        eqmx_bs=0.0, ofz_floater_iis=125_000.0, corp_floater_iis=125_000.0, lqdt_bs=94_400.0,
    )
    # pie = 250+300+250+100+50+94.4 + 10.6 = 1_055k; подгоним ровно к 1_000k: long_ofz=195k
    port_p, cards_p, _ = _make_portfolio(
        long_ofz_bs=195_000.0, eqmx_bs=0.0, ofz_floater_iis=125_000.0, corp_floater_iis=125_000.0, lqdt_bs=94_400.0,
    )
    _seed_cards_and_rate(cards_p)
    accs_p = _make_accs(bs_cash=10_600.0, iis_cash=0.0)
    buys_p = tp.target_buy_suggestions(
        port_p, _val, None, 0.0, regime="bear", accounts_info=accs_p,
        iis_piggybank_rub=200_000.0, piggybank_next_year=2027,
    )
    lqdt_p = [b for b in buys_p if b["secid"] == "LQDT" and b.get("account_id") == "bs1"]
    assert len(lqdt_p) == 1 and lqdt_p[0]["need_rub"] <= 10_600

    # 4) Односчётный режим: недовес GOLD = 9 600 ₽ не округляется вверх до 10 000 ₽
    port_s = [
        {"name": "ОФЗ 26243", "sec_type": "bond", "isin": "O1", "secid": "SU26243", "duration_days": 2000, "value_rub": 160_000.0},
        {"name": "EQMX", "sec_type": "stock", "isin": "E1", "secid": "EQMX", "value_rub": 30_000.0},
        {"name": "GOLD", "sec_type": "etf", "isin": "G1", "secid": "GOLD", "value_rub": 400.0},
    ]
    buys_s = tp.target_buy_suggestions(port_s, _val, 9_600.0, 0.0, report_age_days=1, regime="bull")
    assert len(buys_s) == 1 and buys_s[0]["secid"] == "GOLD" and buys_s[0]["need_rub"] == 9_000


# ===========================================================================
# 2. Фаза 3 ИИС-3: без двойного использования живых рублей и монотонность
# ===========================================================================

def test_phase3_iis_no_double_spend_of_live_cash_into_lqdt():
    """Фаза 3 вычитает уже потраченные в фазах 1а/1б/2 живые рубли и не тратит LQDT на крошки < 5 000 ₽."""
    # Сценарий из лаборатории: cash=10k, lqdt_excess=10k, corp gap=16k, short gap=3k (< 5k)
    port, cards, _ = _make_portfolio(
        long_ofz_bs=200_000.0, corp_iis=284_000.0,
        ofz_floater_iis=73_500.0, corp_floater_iis=73_500.0,
        fx_iis=100_000.0, gold_bs=50_000.0,
        lqdt_bs=50_000.0, lqdt_iis=10_000.0, eqmx_bs=149_000.0,
    )
    accs = _make_accs(bs_cash=0.0, iis_cash=10_000.0)
    budgets = tp.account_rebalance_budgets(port, [_val(p) for p in port], accs, regime="bull", today=TODAY)
    alloc = tp.allocate_buckets_asset_location(port, [_val(p) for p in port], budgets, regime="bull", key_rate=KEY_RATE, cards=cards)
    iis_alloc = alloc["allocations"]["iis1"]
    assert iis_alloc.get("corp") == pytest.approx(16_000.0)
    assert iis_alloc.get("short", 0.0) == 0.0
    assert alloc["bond_budgets"]["iis1"] == pytest.approx(16_000.0)

    # Контрпример: если фаза 1б/2 потратила 6k из 10k живого кэша, оставшиеся 4k живых рублей ДОЛЖНЫ закрыть short=3k без LQDT!
    port2, cards2, _ = _make_portfolio(
        long_ofz_bs=200_000.0, corp_iis=294_000.0,
        ofz_floater_iis=73_500.0, corp_floater_iis=73_500.0,
        fx_iis=100_000.0, gold_bs=50_000.0,
        lqdt_bs=50_000.0, lqdt_iis=10_000.0, eqmx_bs=139_000.0,
    )
    b2 = tp.account_rebalance_budgets(port2, [_val(p) for p in port2], accs, regime="bull", today=TODAY)
    a2 = tp.allocate_buckets_asset_location(port2, [_val(p) for p in port2], b2, regime="bull", key_rate=KEY_RATE, cards=cards2)
    iis_a2 = a2["allocations"]["iis1"]
    assert iis_a2.get("corp") == pytest.approx(6_000.0)
    assert iis_a2.get("short") == pytest.approx(3_000.0)
    assert sum(iis_a2.values()) <= b2["accounts"]["iis1"]["cash_avail_rub"]
    assert not bp._requires_lqdt_spread(b2["accounts"]["iis1"], sum(iis_a2.values()))


def test_phase3_iis_phase1a_stocks_exhausting_live_cash_blocks_lqdt_crumb():
    """Если фаза 1а (EQMX на ИИС) исчерпала живые рубли + часть LQDT, фаза 3 не добирает крошку из LQDT."""
    port, cards, _ = _make_portfolio(
        long_ofz_bs=300_000.0, corp_iis=297_000.0,  # corp gap = 3 000 (< 5 000)
        ofz_floater_iis=75_000.0, corp_floater_iis=75_000.0,
        fx_iis=100_000.0, gold_bs=50_000.0,
        lqdt_bs=0.0, lqdt_iis=15_000.0, eqmx_bs=78_000.0,  # stocks 7.8% < 10% -> gap 72k
    )
    accs = _make_accs(bs_cash=0.0, iis_cash=10_000.0)
    b = tp.account_rebalance_budgets(port, [_val(p) for p in port], accs, regime="bull", today=TODAY)
    a = tp.allocate_buckets_asset_location(port, [_val(p) for p in port], b, regime="bull", key_rate=KEY_RATE, cards=cards)
    assert a["allocations"]["iis1"].get("stocks", 0.0) >= 20_000.0
    assert a["allocations"]["iis1"].get("corp", 0.0) == 0.0
    assert sum(a["allocations"]["iis1"].values()) <= b["accounts"]["iis1"]["total_avail_rub"]


def test_phase3_iis_without_bond_durations_is_monotonic_and_live_cash_only():
    """При has_bond_durations=False бюджет ИИС-3 монотонен на границе 4999/5000 и не трогает LQDT."""
    port, cards, _ = _make_portfolio(
        corp_iis=250_000.0, eqmx_bs=200_000.0, lqdt_bs=0.0, lqdt_iis=0.0, with_durations=False,
    )
    prev = -1.0
    for cash in (0.0, 980.0, 4_999.0, 5_000.0, 12_000.0):
        accs = _make_accs(bs_cash=0.0, iis_cash=cash)
        b = tp.account_rebalance_budgets(port, [_val(p) for p in port], accs, regime="bull", today=TODAY)
        a = tp.allocate_buckets_asset_location(port, [_val(p) for p in port], b, regime="bull", key_rate=KEY_RATE, cards=cards)
        got = a["bond_budgets"]["iis1"]
        assert got == pytest.approx(cash)
        assert got >= prev
        prev = got

    # Чистый LQDT без живых рублей и без длительностей не утекает в фазу 3
    port_lq, cards_lq, _ = _make_portfolio(
        corp_iis=230_000.0, eqmx_bs=200_000.0, lqdt_bs=50_000.0, lqdt_iis=20_000.0, with_durations=False,
    )
    accs0 = _make_accs(bs_cash=0.0, iis_cash=0.0)
    b0 = tp.account_rebalance_budgets(port_lq, [_val(p) for p in port_lq], accs0, regime="bull", today=TODAY)
    a0 = tp.allocate_buckets_asset_location(port_lq, [_val(p) for p in port_lq], b0, regime="bull", key_rate=KEY_RATE, cards=cards_lq)
    assert a0["bond_budgets"]["iis1"] == 0.0


# ===========================================================================
# 3. Неполная оценка: fail-closed без TypeError, skip и ложного not_trading_now
# ===========================================================================

@pytest.mark.parametrize("bad_val", [None, 0.0, float("nan"), -500.0])
def test_incomplete_valuation_fail_closed_across_target_portfolio_and_bond_picker(bad_val: Any, monkeypatch):
    """Неполная оценка (None/0/NaN/<0) не роняет card_data/violations и останавливает bond_picker с portfolio_incomplete."""
    port, cards, ratings = _make_portfolio()
    sectors = {f"E{i}": "Финансы" for i in range(6)}
    emitters = {f"RU000CORP00{i}": f"E{i}" for i in range(6)}

    # 1) Неоценённая облигация
    bad_bond_port = [dict(p) for p in port]
    bad_bond_port[1]["value_rub"] = bad_val
    assert tp.card_data(bad_bond_port, _val, 50_000.0, 0.0, ratings=ratings, now=NOW_UTC, report_age_days=1, regime="bull", cards=cards, key_rate=KEY_RATE) is None
    assert tp.violations(bad_bond_port, _val, 50_000.0, 0.0, ratings=ratings, emitters=emitters, sectors=sectors, now=NOW_UTC, report_age_days=1, cards=cards, key_rate=KEY_RATE) == []
    assert tp.target_buy_suggestions(bad_bond_port, _val, None, 0.0, regime="bull", accounts_info=_make_accs(bs_cash=50_000.0, iis_cash=50_000.0)) == []

    # 2) Неоценённая акция: card_data/suggestions fail-closed, а облигационные нарушения в violations сохраняются
    bad_stock_port = [dict(p) for p in port]
    eq_idx = next(i for i, p in enumerate(bad_stock_port) if p.get("secid") == "EQMX")
    bad_stock_port[eq_idx]["value_rub"] = bad_val
    low_ratings = {p["isin"]: {"rating": "A", "updated_at": FRESH_RATING_AT} for p in bad_stock_port if tp.is_bond(p)}
    assert tp.card_data(bad_stock_port, _val, 50_000.0, 0.0, ratings=low_ratings, now=NOW_UTC, report_age_days=1, regime="bull", cards=cards, key_rate=KEY_RATE) is None
    viols_stock = tp.violations(bad_stock_port, _val, 50_000.0, 0.0, ratings=low_ratings, emitters=emitters, sectors=sectors, now=NOW_UTC, report_age_days=1, cards=cards, key_rate=KEY_RATE)
    assert any("ниже AA−" in v for v in viols_stock)

    # 3) bond_picker.prepare и dual bond_picker.run возвращают portfolio_incomplete (не TypeError, не skip, не not_trading_now)
    db.upsert_account({"account_id": "bs1", "account_type": "broker", "label": "БС", "cash_rub": 50_000.0, "cash_rub_only": 50_000.0, "report_date": TODAY.isoformat()})
    db.upsert_account({"account_id": "iis1", "account_type": "iis3", "label": "ИИС-3", "cash_rub": 50_000.0, "cash_rub_only": 50_000.0, "report_date": TODAY.isoformat(), "opened_at": "2026-01-15"})
    db.set_state("account", {"cash_rub": 50_000.0, "cash_rub_only": 50_000.0, "report_date": TODAY.isoformat()})
    db.set_state("market_regime", {"regime": "bull", "date": TODAY.isoformat(), "close": 2600.0, "sma50": 2500.0})
    db.set_state("key_rate_cbr", {"rate": KEY_RATE, "at": NOW_UTC.isoformat()})
    db.save_portfolio([p for p in bad_bond_port if p["account_id"] == "bs1"], account_id="bs1")
    db.save_portfolio([p for p in bad_bond_port if p["account_id"] == "iis1"], account_id="iis1")
    db.set_state(bp.STATE_UNIVERSE, {"date": TODAY.isoformat(), "ratings_coverage": 1.0})
    monkeypatch.setattr(bp, "MIN_BOARD_ROWS", {"TQCB": 1, "TQOB": 1})
    monkeypatch.setattr("moex_client.fetch_board", lambda b: [_board_row(f"X_{b}", board=b)])
    monkeypatch.setattr(bp, "portfolio_emitters_unknown", lambda *a, **k: [])
    monkeypatch.setattr(bp, "fresh_fx_rates", lambda *a, **k: ({}, {}))
    monkeypatch.setattr("moex_client.calculate_cashflows", lambda *a, **k: {"flows": []})
    monkeypatch.setattr(bp, "select", lambda *a, **k: pytest.fail("select не должен вызываться при неполной оценке"))

    bad_isin = bad_bond_port[1]["isin"]
    vfn = lambda p: bad_val if p["isin"] == bad_isin else float(p.get("value_rub") or 10_000.0)
    prep = bp.prepare(TODAY, db.get_portfolio(), db.get_state("account") or {}, vfn, dry=True, ignore_trading_hours=True, log=lambda *_: None)
    assert prep["status"] == "portfolio_incomplete"

    res = bp.run(dry=True, now=NOW_MSK, value_fn=vfn, scout=False, ignore_trading_hours=True, log=lambda *_: None)
    assert res["status"] == "portfolio_incomplete"


# ===========================================================================
# 4. Точность size / assemble: расходы, лот, общий и покорзинный бюджет, ориентир
# ===========================================================================

def test_size_respects_lot_cost_fees_and_half_kopeck_boundary(monkeypatch):
    """size() учитывает запас цены, НКД, комиссию и не допускает cost_rub > budget даже на полукопейке."""
    monkeypatch.setattr(bp, "today_msk", lambda now=None: TODAY)
    # offer=95.0 + PRICE_PAD_PP(0.3) => price_limit=95.3 => 953 + accrued(5.997) = 958.997; *1.001 = 959.955997 -> round=959.96
    c = _cand("LOT1", offer=95.0, accrued=5.997, shown_yield=20.0)
    # Бюджет 959.956 < 959.96 (округлённый cost_rub): не проходит
    assert bp.size(c, 959.956, get_fund_rate=lambda: 12.0, account_type="iis3", min_position_rub=bp.IIS_MIN_BUY_RUB) is None
    # Бюджет 959.96 == round(cost, 2): проходит ровно 1 лот
    ok = bp.size(c, 959.96, get_fund_rate=lambda: 12.0, account_type="iis3", min_position_rub=bp.IIS_MIN_BUY_RUB)
    assert ok is not None and ok["quantity"] == 1 and ok["cost_rub"] == 959.96 <= 959.96

    # Режим «наблюдать» (coupon_showcase, gap=0) на этой же бумаге с полукопейкой не срывается
    monkeypatch.setattr(bp, "fund_rate", lambda: 12.0)
    ctx_w = {
        "today": TODAY, "portfolio_total": 1_000_000.0, "per_bond_cap": 50_000.0,
        "fx_state": (100_000.0, 800_000.0), "port": [],
        "in_portfolio": lambda _: True, "share_after": lambda _: 0.01,
        "bucket_gaps": {"corp": 0.0, "short": 0.0},
    }
    sh = bp._assemble_showcase({"ranked": [c], "ofz": [], "fx": []}, ctx_w, None, account_type="iis3", max_picks=1)
    assert len(sh["picks"]) == 1
    assert sh["picks"][0]["coupon_target"]["quantity"] == 0


def test_assemble_enforces_both_overall_and_per_bucket_budget(monkeypatch):
    """assemble() с bucket_alloc держит одновременно и покорзинный, и общий лимит invest_rub (включая добор)."""
    monkeypatch.setattr(bp, "today_msk", lambda now=None: TODAY)
    monkeypatch.setattr(bp, "fund_rate", lambda: 13.0)
    cands = [
        _cand("C1", offer=95.0, accrued=10.0, duration_days=600.0, shown_yield=19.0, room_rub=25_000.0),
        _cand("C2", offer=95.0, accrued=10.0, duration_days=620.0, shown_yield=18.8, room_rub=25_000.0),
        _cand("S1", offer=95.0, accrued=10.0, duration_days=200.0, shown_yield=18.5, room_rub=25_000.0),
        _cand("S2", offer=95.0, accrued=10.0, duration_days=220.0, shown_yield=18.3, room_rub=25_000.0),
    ]
    ctx = {
        "today": TODAY, "portfolio_total": 1_000_000.0, "per_bond_cap": 50_000.0,
        "fx_state": (100_000.0, 800_000.0), "port": [],
        "in_portfolio": lambda _: True, "share_after": lambda _: 0.01,
        "bucket_gaps": {"corp": 40_000.0, "short": 40_000.0, "long_ofz": 0.0, "fx": 0.0},
    }
    # По корзинам 10k + 10k = 20k, но общий бюджет invest_rub только 12 000 ₽
    bucket_alloc = {"corp": 10_000.0, "short": 10_000.0}
    fin = bp.assemble(
        {"ranked": cands, "ofz": [], "fx": []}, 12_000.0, ctx, None,
        account_type="iis3", bucket_alloc=bucket_alloc, min_position_rub=bp.IIS_MIN_BUY_RUB,
    )
    picks = fin["picks"]
    total_cost = sum(p["cost_rub"] for p in picks)
    corp_cost = sum(p["cost_rub"] for p in picks if (p.get("duration_days") or 9999) >= 365)
    short_cost = sum(p["cost_rub"] for p in picks if (p.get("duration_days") or 9999) < 365)
    assert picks and total_cost <= 12_000.0
    assert corp_cost <= 10_000.0
    assert short_cost <= 10_000.0


def test_assemble_small_iis_respects_shared_left_before_scouting(monkeypatch):
    """На малом бюджете ИИС-3 бумага, не влезающая в остаток отрасли shared_left, пропускается до разведки."""
    monkeypatch.setattr(bp, "today_msk", lambda now=None: TODAY)
    monkeypatch.setattr(bp, "fund_rate", lambda: 13.0)
    scout_calls: list[str] = []
    c1 = _cand("SEC_FULL", offer=95.0, accrued=10.0, shown_yield=19.5, sector="Нефть", sector_room_rub=5_000.0)
    c2 = _cand("SEC_FREE", offer=95.0, accrued=10.0, shown_yield=18.5, sector="Телекомы", sector_room_rub=50_000.0)
    ctx = {
        "today": TODAY, "portfolio_total": 1_000_000.0, "per_bond_cap": 50_000.0,
        "fx_state": (100_000.0, 800_000.0), "port": [],
        "in_portfolio": lambda _: False, "share_after": lambda _: 0.01,
        "bucket_gaps": {"corp": 20_000.0, "short": 0.0},
    }
    shared_left = {"s:Нефть": 500.0}  # на 1 лот (≈966 ₽) уже не хватает
    fin = bp.assemble(
        {"ranked": [c1, c2], "ofz": [], "fx": []}, 1_500.0, ctx,
        scout_fn=lambda c: scout_calls.append(c["secid"]) or {"red": False},
        account_type="iis3", bucket_alloc={"corp": 1_500.0}, shared_left=shared_left,
        min_position_rub=bp.IIS_MIN_BUY_RUB,
    )
    assert scout_calls == ["SEC_FREE"]
    assert [p["secid"] for p in fin["picks"]] == ["SEC_FREE"]
    assert fin["picks"][0]["cost_rub"] <= 1_500.0


def test_dual_joint_buys_and_showcase_never_promoted_to_live(monkeypatch):
    """End-to-end БС+ИИС-3: совместные фонды+облигации не превышают бюджет каждого счёта, ориентир не подменяет живую покупку."""
    port, cards, _ = _make_portfolio(
        long_ofz_bs=220_000.0, corp_iis=270_000.0,
        ofz_floater_iis=75_000.0, corp_floater_iis=75_000.0,
        fx_iis=100_000.0, gold_bs=20_000.0,
        lqdt_bs=0.0, lqdt_iis=0.0, eqmx_bs=215_800.0,
    )
    db.upsert_account({"account_id": "bs1", "account_type": "broker", "label": "БС", "cash_rub": 14_600.0, "cash_rub_only": 14_600.0, "report_date": TODAY.isoformat()})
    db.upsert_account({"account_id": "iis1", "account_type": "iis3", "label": "ИИС-3", "cash_rub": 980.0, "cash_rub_only": 980.0, "report_date": TODAY.isoformat(), "opened_at": "2026-01-15"})
    db.set_state("account", {"cash_rub": 14_600.0, "cash_rub_only": 14_600.0, "report_date": TODAY.isoformat()})
    db.set_state("market_regime", {"regime": "bull", "date": TODAY.isoformat(), "close": 2600.0, "sma50": 2500.0})
    db.set_state("key_rate_cbr", {"rate": KEY_RATE, "at": NOW_UTC.isoformat()})
    db.save_portfolio([p for p in port if p["account_id"] == "bs1"], account_id="bs1")
    db.save_portfolio([p for p in port if p["account_id"] == "iis1"], account_id="iis1")
    _seed_cards_and_rate(cards)

    # Лидер BC0 стоит ≈1014 ₽ (> 980 ₽ на ИИС), остальные кандидаты BC1..BC5 стоят ≈944 ₽ (<= 980 ₽)
    rows = [
        _board_row("BC0", offer=100.0, ytm=18.5, gspread=350, accrued=10.0),
        *[_board_row(f"BC{i}", offer=93.0, ytm=18.3 - i * 0.05, gspread=330 - i * 5, accrued=10.0) for i in range(1, 6)],
        _board_row("SU26248", board="TQOB", offer=75.0, ytm=16.5, dur=1900.0, gspread=0, secname="ОФЗ-ПД 26248 01/05/32"),
    ]
    uni_list = [
        {"secid": r["SECID"], "isin": r["ISIN"], "board": r["BOARDID"], "name": r["SHORTNAME"],
         "kind": "ofz" if r["BOARDID"] == "TQOB" else "corp",
         "emitter_id": r["SECID"], "rating": None if r["BOARDID"] == "TQOB" else "AA",
         "avg_value_rub": 15_000_000.0, "horizon_date": r["MATDATE"], "tr30_pct": 1.0,
         "bench_tr30_pct": 1.0, "reject_rule": None}
        for r in rows
    ]
    for r in rows:
        db.save_bond_card(r["SECID"], r["ISIN"], {**GOOD_ISS_CARD, "TYPE": "ofz_bond" if r["BOARDID"] == "TQOB" else "exchange_bond", "EMITTER_ID": r["SECID"]})
    db.set_state(bp.STATE_UNIVERSE, {"date": TODAY.isoformat(), "ratings_coverage": 1.0})
    monkeypatch.setattr(bp, "MIN_BOARD_ROWS", {"TQCB": 1, "TQOB": 1})
    monkeypatch.setattr(db, "get_bond_universe", lambda: uni_list)
    monkeypatch.setattr("moex_client.fetch_board", lambda b: [r for r in rows if r["BOARDID"] == b])
    monkeypatch.setattr(bp, "ensure_cards", lambda *a, **k: None)
    monkeypatch.setattr(bp, "portfolio_emitters_unknown", lambda *a, **k: [])
    monkeypatch.setattr(bp, "fresh_fx_rates", lambda *a, **k: ({}, {}))
    monkeypatch.setattr("moex_client.get_index_change", lambda *a, **k: 0.0)
    monkeypatch.setattr("moex_client.calculate_cashflows", lambda *a, **k: {"flows": []})
    monkeypatch.setattr(bp, "fund_rate", lambda: 13.0)
    monkeypatch.setattr(bp, "today_msk", lambda now=None: TODAY)

    # 1) На ИИС-3 980 ₽: BC0 (>980) остаётся ориентиром showcase, живым pick идёт BC1 (<=980)
    res = bp.run(
        dry=True, now=NOW_MSK, value_fn=lambda p: float(p["value_rub"]),
        scout=True, scout_fn=lambda c: {"red": False},
        ignore_trading_hours=True, log=lambda *_: None,
    )
    assert res["status"] == "ok"
    iis_picks = [p for p in res["final"]["picks"] if p["account_id"] == "iis1"]
    iis_showcase = [p for p in res["final"]["showcase"] if p["account_id"] == "iis1"]
    assert [p["secid"] for p in iis_picks] == ["BC1"]
    assert iis_picks[0]["cost_rub"] <= 980.0
    assert [p["secid"] for p in iis_showcase] == ["BC0"]

    # Совместный итог на каждом счёте (фонды + облигации) <= total_avail_rub
    accs = _make_accs(bs_cash=14_600.0, iis_cash=980.0)
    tb = tp.target_buy_suggestions(port, _val, None, 0.0, regime="bull", accounts_info=accs)
    for aid in ("bs1", "iis1"):
        avail = res["account_budgets"]["accounts"][aid]["total_avail_rub"]
        bond_sum = sum(p["cost_rub"] for p in res["final"]["picks"] if p["account_id"] == aid)
        fund_sum = sum(b["need_rub"] for b in tb if b.get("account_id") == aid and b["secid"] != "LQDT")
        assert bond_sum + fund_sum <= avail

    # 2) На ИИС-3 836 ₽ (дешевле любого лота): живых покупок на ИИС-3 нет, BC0 остаётся только showcase
    db.upsert_account({"account_id": "iis1", "account_type": "iis3", "label": "ИИС-3", "cash_rub": 836.0, "cash_rub_only": 836.0, "report_date": TODAY.isoformat(), "opened_at": "2026-01-15"})
    res_small = bp.run(
        dry=True, now=NOW_MSK, value_fn=lambda p: float(p["value_rub"]),
        scout=True, scout_fn=lambda c: {"red": False},
        ignore_trading_hours=True, log=lambda *_: None,
    )
    assert [p for p in res_small["final"]["picks"] if p["account_id"] == "iis1"] == []
    iis_sh_small = [p for p in res_small["final"]["showcase"] if p["account_id"] == "iis1"]
    assert len(iis_sh_small) == 1 and iis_sh_small[0]["secid"] == "BC0"


# ===========================================================================
# 5. Детерминированный перебор 80 конфигураций: 0 перерасходов и 0 утечек фазы 3
# ===========================================================================

def test_seeded_80_configs_zero_overshoot_and_zero_phase3_lqdt_leak():
    """На всех 80 случайных конфигурациях (seed=20261220) итог по счёту <= доступного и нет утечек фазы 3."""
    rng = random.Random(20261220)
    for _ in range(80):
        regime = rng.choice(["bull", "bear"])
        key_rate = rng.choice([7.5, 14.0, 18.0])
        port, cards, _ = _make_portfolio(
            long_ofz_bs=round(rng.uniform(0, 450_000), 2),
            corp_iis=round(rng.uniform(30_000, 450_000), 2),
            ofz_floater_iis=round(rng.uniform(0, 200_000), 2),
            corp_floater_iis=round(rng.uniform(0, 150_000), 2),
            fx_iis=round(rng.uniform(0, 180_000), 2),
            gold_bs=round(rng.uniform(0, 120_000), 2),
            lqdt_bs=round(rng.uniform(0, 220_000), 2),
            lqdt_iis=round(rng.uniform(0, 140_000), 2),
            eqmx_bs=round(rng.uniform(0, 280_000), 2),
        )
        _seed_cards_and_rate(cards, key_rate=key_rate)
        bs_cash = rng.choice([0.0, 40.0, 980.0, 4_999.0, 5_600.0, 9_600.0, round(rng.uniform(5_000, 180_000), 2)])
        iis_cash = rng.choice([0.0, 40.0, 980.0, 2_500.0, 4_999.0, 9_600.0, round(rng.uniform(5_000, 150_000), 2)])
        bs_age = 25 if rng.random() < 0.08 else 1
        iis_age = 25 if rng.random() < 0.08 else 1
        accs = _make_accs(bs_cash=bs_cash, iis_cash=iis_cash, bs_age=bs_age, iis_age=iis_age)

        budgets = tp.account_rebalance_budgets(port, [_val(p) for p in port], accs, regime=regime, today=TODAY)
        alloc = tp.allocate_buckets_asset_location(port, [_val(p) for p in port], budgets, regime=regime, key_rate=key_rate, cards=cards)
        buys = tp.target_buy_suggestions(port, _val, None, 0.0, regime=regime, accounts_info=accs)

        for aid in budgets["ordered_ids"]:
            inf = budgets["accounts"][aid]
            avail = float(inf["total_avail_rub"])
            alloc_sum = sum(alloc["allocations"][aid].values())
            assert alloc_sum <= avail + 1e-9
            if not inf["fresh"]:
                assert alloc_sum == 0.0
                continue
            fund_non_money = sum(b["need_rub"] for b in buys if b.get("account_id") == aid and b["secid"] != "LQDT")
            bond_b = float(alloc["bond_budgets"].get(aid) or 0.0)
            assert fund_non_money + bond_b <= avail + 1e-9
            lqdt_buy = sum(b["need_rub"] for b in buys if b.get("account_id") == aid and b["secid"] == "LQDT")
            assert lqdt_buy <= float(inf["reserve_need_from_cash_rub"]) + float(inf["piggybank_need_rub"]) + 1e-9

        iis_info = budgets["accounts"]["iis1"]
        iis_alloc = alloc["allocations"]["iis1"]
        iis_live = float(iis_info["cash_avail_rub"]) + float(iis_info["forced_sell_net_rub"])
        if iis_info["fresh"] and float(iis_info["lqdt_excess_net_rub"]) > 0 and sum(iis_alloc.values()) > iis_live + 1e-9:
            assert not any(0.0 < iis_alloc.get(b, 0.0) < tp.INDEX_FUND_MIN_RUB for b in ("corp", "short"))
