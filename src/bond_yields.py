"""Горизонт облигации, кривая ОФЗ и сопоставимая доходность по полям ISS."""
from __future__ import annotations

import math
import re
from datetime import date
from typing import Any

ALLOWED_BONDTYPE = {"Облигация с фиксированным (известным) купоном"}
FLOATER_BONDTYPE = "Облигация с плавающим купоном"
ALLOWED_YIELDDATETYPE = {"MATDATE", "OFFER"}           # «MBS» — ипотечные
OFZ_PREFIX = "ОФЗ-ПД"                                  # ОФЗ-ИН, -АД — нет
OFZ_FLOATER_PREFIX = "ОФЗ-ПК"
YIELD_RESERVE_PP_YEARS = 0.3  # показанная = биржевая − 0,3 / дюрация (лет)
PRICE_PAD_PP = 0.3


def _f(value: Any) -> float | None:
    """Число или None. NaN и бесконечность — None (сомневаемся — значит, данных нет)."""
    try:
        x = None if value is None or value == "" else float(value)
    except (TypeError, ValueError):
        return None
    return x if x is None or math.isfinite(x) else None


def _d(value: Any) -> date | None:
    s = str(value or "")[:10]
    if not re.match(r"\d{4}-\d{2}-\d{2}$", s) or s.startswith("0000"):
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def horizon_date(row: dict[str, Any]) -> tuple[date | None, bool]:
    """(дата погашения или ближайшей пут-оферты, есть ли пут-оферта)."""
    mat = _d(row.get("MATDATE"))
    put = _d(row.get("PUTOPTIONDATE"))
    if not put and row.get("BONDSUBTYPE") == "До оферты (put)":  # OFFERDATE/BUYBACKDATE — пут, только если подвид «пут»
        dates = [d for d in (_d(row.get("OFFERDATE")), _d(row.get("BUYBACKDATE"))) if d]
        put = min(dates) if dates else None
    if put and (not mat or put < mat):
        return put, True
    return mat, False


def is_floater_row(row: dict[str, Any]) -> bool:
    """Чистый рублёвый флоатер: плавающий купон или ОФЗ-ПК (SU29*)."""
    bt = str(row.get("BONDTYPE") or row.get("BOND_TYPE") or "")
    secname = str(row.get("SECNAME") or "")
    secid = str(row.get("SECID") or "")
    return bt == FLOATER_BONDTYPE or secname.startswith(OFZ_FLOATER_PREFIX) or secid.startswith("SU29")


def ofz_curve(board_rows: list[dict[str, Any]]) -> list[tuple[float, float]]:
    """Кривая ОФЗ-ПД: (дюрация в днях, доходность) по живым данным доски TQOB."""
    pts = []
    for r in board_rows:
        if r.get("BOARDID") != "TQOB" or is_floater_row(r) or not str(r.get("SECNAME") or "").startswith(OFZ_PREFIX):
            continue
        if r.get("BONDTYPE") not in ALLOWED_BONDTYPE:
            continue
        dur, y = _f(r.get("Y_DURATION")), _f(r.get("Y_EFFECTIVEYIELD"))
        if dur and y:
            pts.append((dur, y))
    return sorted(pts)


def ofz_yield_at(curve: list[tuple[float, float]], duration_days: float) -> float | None:
    """Доходность ОФЗ линейно между ближайшими по сроку."""
    if not curve:
        return None
    if duration_days <= curve[0][0]:
        return curve[0][1]
    if duration_days >= curve[-1][0]:
        return curve[-1][1]
    for (d1, y1), (d2, y2) in zip(curve, curve[1:]):
        if d1 <= duration_days <= d2:
            return y1 + (y2 - y1) * (duration_days - d1) / (d2 - d1) if d2 > d1 else y1
    return None


def premium_pp(row: dict[str, Any], curve: list[tuple[float, float]]) -> float | None:
    """Премия к госбумагам, п.п.: готовое поле биржи GSPREADBP, иначе — доходность минус кривая ОФЗ."""
    kind = row.get("Y_YIELDDATETYPE")
    _, has_put = horizon_date(row)
    if kind != ("OFFER" if has_put else "MATDATE"):
        return None
    g = _f(row.get("Y_GSPREADBP"))
    if g is not None:
        return g / 100
    y, dur = _f(row.get("Y_EFFECTIVEYIELD")), _f(row.get("Y_DURATION"))
    base = ofz_yield_at(curve, dur) if dur else None
    return None if y is None or base is None else y - base


def exchange_yield(row: dict[str, Any]) -> tuple[float | None, str | None]:
    """Доходность биржи к оферте (если есть пут-оферта) или к погашению. (None, причина) — непонятно, к чему."""
    y = _f(row.get("Y_EFFECTIVEYIELD"))
    kind = row.get("Y_YIELDDATETYPE")
    _, has_put = horizon_date(row)
    if y is None or kind not in ALLOWED_YIELDDATETYPE:
        return None, "нет доходности биржи"
    if has_put and kind != "OFFER":
        return None, "у бумаги оферта, а доходность биржи — к погашению"
    if not has_put and kind != "MATDATE":
        return None, "доходность биржи к оферте, а пут-оферты у бумаги нет"
    return y, None


def _shown_yield_exact(row: dict[str, Any]) -> float | None:
    """Точная показанная доходность до округления вниз до 0,1 п.п."""
    y, _ = exchange_yield(row)
    dur = _f(row.get("Y_DURATION"))
    if y is None or not dur or dur <= 0:
        return None
    years = dur / 365
    pad = PRICE_PAD_PP
    offer, base_price = _f(row.get("OFFER")), _f(row.get("Y_PRICE"))
    if not base_price:
        return None  # неизвестно, по какой цене биржа считала доходность
    if offer and offer + PRICE_PAD_PP - base_price > pad:
        pad = offer + PRICE_PAD_PP - base_price
    reserve = YIELD_RESERVE_PP_YEARS if pad == PRICE_PAD_PP else pad
    return y - reserve / years


def shown_yield(row: dict[str, Any]) -> float | None:
    """Показанная доходность = биржевая − 0,3 / дюрация в годах, вниз до 0,1.
    Если лучшая цена продажи выше цены, по которой биржа считала доходность, больше чем на 0,3 п.п.,
    запас берём на эту разницу + 0,3 (иначе цифра «около» оказалась бы завышенной)."""
    exact = _shown_yield_exact(row)
    if exact is None:
        return None
    return math.floor(exact * 10 + 1e-9) / 10
