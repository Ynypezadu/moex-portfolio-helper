"""Оценка позиций и покрытие портфеля котировками и доходностями."""
from __future__ import annotations

from typing import Any, Callable

import target_portfolio
from moex_client import _clean_float, is_unvalued_position, missing_fx_bond_value


def summarize(
    portfolio: list[dict[str, Any]],
    calc_value: Callable[[dict[str, Any]], float],
) -> dict[str, Any]:
    """
    Считает корректную стоимость портфеля и средневзвешенную годовую доходность.
    Для облигаций live_price — % от номинала, поэтому пересчитываем в рубли.
    БПИФы денежного рынка (LQDT) и золота (GOLD) выделяются отдельно от акций.
    """
    total = 0.0
    equity_value = 0.0
    money_value = 0.0
    gold_value = 0.0
    bond_value = 0.0
    weighted_yield = yield_value = 0.0
    missing_fx_values = 0
    unvalued_count = 0
    unvalued_bonds = 0
    unvalued_isins: list[str] = []
    valued_count = 0
    counts: dict[str, int] = {"equity": 0, "money": 0, "gold": 0, "bond": 0}

    for item in portfolio:
        sec_type = item.get("sec_type")
        is_bond_sec = sec_type in ("bond", "eurobond")
        is_mf = (not is_bond_sec) and target_portfolio.is_money_fund(item)
        is_gd = (not is_bond_sec) and (not is_mf) and target_portfolio.is_gold(item)
        if is_mf:
            counts["money"] += 1
        elif is_gd:
            counts["gold"] += 1
        elif sec_type == "stock":
            counts["equity"] += 1
        elif is_bond_sec:
            counts["bond"] += 1

        live_price = _clean_float(item.get("live_price"))
        pos_value = calc_value(item)
        miss_fx = missing_fx_bond_value(item, pos_value)
        missing_fx_values += miss_fx
        qty = _clean_float(item.get("quantity")) or 0.0
        if is_unvalued_position(item, pos_value):
            unvalued_count += 1
            code = str(item.get("isin") or item.get("secid") or "").upper()
            if code:
                unvalued_isins.append(code)
            if is_bond_sec:
                unvalued_bonds += 1
        else:
            valued_count += 1

        total += pos_value
        if is_mf:
            money_value += pos_value
        elif is_gd:
            gold_value += pos_value
        elif sec_type == "stock":
            equity_value += pos_value
        elif is_bond_sec:
            bond_value += pos_value

        # Учитываем только облигации с наблюдаемой YTM в рабочем диапазоне.
        price_pct = live_price if live_price is not None else _clean_float(item.get("report_price"))
        ytm = _clean_float(item.get("ytm"))
        if is_bond_sec and price_pct is not None and price_pct >= 25 and ytm is not None and 2 < ytm < 45:
            weighted_yield += ytm * pos_value
            yield_value += pos_value

    valuation_incomplete = missing_fx_values > 0 or unvalued_count > 0
    valuation_coverage_pct = round(100.0 * valued_count / len(portfolio), 1) if portfolio else 100.0
    annual_yield_pct = None if unvalued_bonds > 0 else (round(weighted_yield / yield_value, 1) if yield_value > 0 else None)
    yield_coverage = 0.0 if unvalued_bonds > 0 else (round(100 * yield_value / bond_value, 1) if bond_value else 0)

    if valuation_incomplete:
        equity_pct = money_pct = gold_pct = bond_pct = None
    else:
        equity_pct = round(equity_value / total * 100, 1) if total > 0 else 0.0
        money_pct = round(money_value / total * 100, 1) if total > 0 else 0.0
        gold_pct = round(gold_value / total * 100, 1) if total > 0 else 0.0
        bond_pct = round(bond_value / total * 100, 1) if total > 0 else 0.0

    return {
        "total_value_rub": round(total, 2),
        "exact_total_rub": None if valuation_incomplete else round(total, 2),
        "missing_fx_values": missing_fx_values,
        "unvalued_count": unvalued_count,
        "unvalued_isins": unvalued_isins,
        "valued_count": valued_count,
        "valuation_complete": not valuation_incomplete,
        "valuation_coverage_pct": valuation_coverage_pct,
        "stock_count": counts["equity"],
        "money_count": counts["money"],
        "gold_count": counts["gold"],
        "bond_count": counts["bond"],
        "total_securities": len(portfolio),
        "equity_value_rub": round(equity_value, 2),
        "equity_pct": equity_pct,
        "money_value_rub": round(money_value, 2),
        "money_pct": money_pct,
        "gold_value_rub": round(gold_value, 2),
        "gold_pct": gold_pct,
        "stock_value_rub": round(equity_value, 2),
        "bond_value_rub": round(bond_value, 2),
        "stock_pct": equity_pct,
        "bond_pct": bond_pct,
        "annual_yield_pct": annual_yield_pct,
        "yield_coverage": yield_coverage,
        "yield_coverage_complete": unvalued_bonds == 0,
    }
