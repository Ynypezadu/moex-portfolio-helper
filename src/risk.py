"""Риск всего портфеля простыми словами: один эмитент, ненадёжные бумаги, рост ставок."""
from __future__ import annotations

from datetime import date
from typing import Any, Callable

from agent_brain import LOW_TURNOVER_RUB, is_foreign_currency, issuer_aliases
from moex_client import _clean_float
from ratings import is_low
from scout import _is_risky

# Пороги: (внимание, много), в процентах от стоимости бумаг
ISSUER_LEVELS = (10.0, 20.0)
RISKY_LEVELS = (15.0, 30.0)
RATE_LEVELS = (3.0, 6.0)
LOW_RATED_LEVELS = (25.0, 50.0)
ILLIQUID_LEVELS = (15.0, 30.0)
RATING_STALE_DAYS = 45
_ORDER = {"good": 0, "warn": 1, "bad": 2}


def _rub(value: float) -> str:
    return f"{value:,.0f}".replace(",", "\u00a0")


def _level(value: float, levels: tuple[float, float]) -> str:
    return "bad" if value >= levels[1] else ("warn" if value >= levels[0] else "good")


def _is_fund(item: dict[str, Any]) -> bool:
    """Денежный/золотой/индексный фонд — не «эмитент-заёмщик» для кредитной концентрации."""
    if str(item.get("sec_type") or "") != "stock":
        return False
    name = str(item.get("name") or "").upper()
    secid = str(item.get("secid") or "").upper()
    return "ETF" in name or "ПИФ" in name or "ФОНД" in name or secid in {"LQDT", "EQMX", "GOLD"}


def overview(
    portfolio: list[dict[str, Any]],
    position_value: Callable[[dict[str, Any]], float],
    bond_ratings: dict[str, dict[str, Any]] | None = None,
    *,
    today: date | None = None,
    stale_days: int = RATING_STALE_DAYS,
    revoked_isins: set[str] | None = None,
    defaulted_isins: set[str] | None = None,
) -> dict[str, Any] | None:
    """position_value — стоимость позиции в рублях. Без бумаг считать нечего."""
    total = sum(position_value(i) for i in portfolio)
    if total <= 0:
        return None

    ref_day = today or date.today()
    by_issuer: dict[str, float] = {}
    risky = rate_loss = low_rated = unrated = illiquid = stale_rated = revoked_val = 0.0
    bond_ratings = bond_ratings or {}
    defaulted_names = []
    defaulted_val = 0.0
    revoked_names = []
    revoked_set = {str(x).strip().upper() for x in (revoked_isins or set()) if x}
    from target_portfolio import is_bond_floater, is_ofz  # локально: модуль тяжёлый и тянет fees/ratings, цикла нет

    def issuer_name(item: dict[str, Any]) -> str | None:
        if _is_fund(item):
            return None
        aliases = issuer_aliases(item.get("name"))
        if aliases:
            return aliases[0]
        # Короткие имена («ТД РКС 2Р5», «ИА ДОМ 1Р1») не дают алиаса — берём первые два слова, иначе
        # кредитная концентрация и метки риска у таких бумаг молча пропадают.
        if item.get("sec_type") not in ("bond", "eurobond") or is_ofz(item):
            return None
        words = str(item.get("name") or "").split()
        return " ".join(words[:2]).upper() or None

    for item in portfolio:
        value = position_value(item)
        key = issuer_name(item)
        if key:  # ОФЗ — государство; фонды (LQDT/EQMX/GOLD) — не эмитент
            by_issuer[key] = by_issuer.get(key, 0.0) + value
        if item.get("sec_type") not in ("bond", "eurobond"):
            continue
        is_ofz_item = is_ofz(item)
        if not is_ofz_item and _is_risky(item):
            risky += value
        known = bond_ratings.get(item.get("isin")) or {}
        rating = known.get("rating")
        turnover = known.get("avg_turnover_rub")
        if turnover is not None and turnover < LOW_TURNOVER_RUB:
            illiquid += value
        isin_u = str(item.get("isin") or "").strip().upper()
        if is_ofz_item:
            pass  # государство: рейтинг ниже A− и «нет рейтинга» к ОФЗ не применяем
        elif defaulted_isins and isin_u in defaulted_isins:
            defaulted_val += value
            qty = item.get("quantity")
            name = item.get("name") or isin_u
            account = "ИИС-3" if item.get("account_type") == "iis3" else "БС"
            defaulted_names.append(f"{account} · {name}" + (f" · {float(qty):g} шт." if qty else ""))
        elif rating and is_low(rating):
            low_rated += value
        elif not rating and isin_u in revoked_set:
            revoked_val += value
            revoked_names.append(item.get("name") or isin_u)
        elif not rating:
            unrated += value
        if not is_ofz_item and rating and known.get("updated_at"):
            try:
                age = (ref_day - date.fromisoformat(str(known["updated_at"])[:10])).days
            except ValueError:
                age = None
            if age is not None and age > stale_days:
                stale_rated += value
        duration = _clean_float(item.get("duration_days"))
        ytm_val = _clean_float(item.get("ytm"))
        secid_u = str(item.get("secid") or "").upper()
        is_linker = secid_u.startswith("SU52") or isin_u.startswith("SU52")
        is_fl = item.get("is_floater") is True or secid_u.startswith("SU29") or isin_u.startswith("SU29") or is_bond_floater(item, None)
        if duration and ytm_val is not None and ytm_val > -95.0 and not is_foreign_currency(item) and not is_linker and not is_fl:
            # рублёвые фиксированные ставки влияют на рублёвые фиксированные бумаги (без замены пустого ytm на 0)
            rate_loss += value * (duration / 365) / (1 + ytm_val / 100) * 0.01  # изменение цены при ставке +1 п.п.

    risky_pct = risky / total * 100
    low_pct = low_rated / total * 100 if bond_ratings else 0.0
    illiquid_pct = illiquid / total * 100 if any(r.get("avg_turnover_rub") is not None for r in bond_ratings.values()) else 0.0

    rows: list[dict[str, Any]] = []
    if by_issuer:  # без «эмитентов» (например, только фонды) строку не показываем
        top_name, top_value = max(by_issuer.items(), key=lambda kv: kv[1])
        top_pct = top_value / total * 100
        rows.append({
            "title": "Крупнейший эмитент",
            "value": f"{top_pct:.1f}%",
            "basis": "от стоимости бумаг",
            "note": f"{top_name.title()} · {_rub(top_value)} ₽",
            "level": _level(top_pct, ISSUER_LEVELS),
        })
    risky_lvl = _level(risky_pct, RISKY_LEVELS)
    if risky_lvl != "good":
        rows.append({
            "title": "Рискованные облигации",
            "value": f"{risky_pct:.0f}%",
            "note": "Рынок сомневается: доходность выше 22% или цена ниже 75%",
            "level": risky_lvl,
        })
    if defaulted_names:
        pct = defaulted_val / total * 100
        rows.append({
            "title": "Признаки дефолта",
            "value": "<0,1%" if 0 < pct < 0.1 else f"{pct:.1f}%".replace(".", ","),
            "note": f"{', '.join(defaulted_names)} · оценка {_rub(defaulted_val)} ₽. Сверьте остаток с отчётом ВТБ.",
            "level": "bad",
        })
    if bond_ratings or revoked_val > 0:
        if bond_ratings:
            low_lvl = _level(low_pct, LOW_RATED_LEVELS)
            if low_lvl != "good":
                rows.append({
                    "title": "Рейтинг ниже A−",
                    "value": f"{low_pct:.0f}%",
                    "note": f"Выше шанс дефолта. Рейтинга нет у бумаг на {_rub(unrated)} ₽",
                    "level": low_lvl,
                })
        if revoked_val > 0:
            rev_pct = revoked_val / total * 100
            rows.append({
                "title": "Рейтинг отозван",
                "value": "<0,1%" if rev_pct < 0.1 else f"{rev_pct:.1f}%".replace(".", ","),
                "note": f"{', '.join(dict.fromkeys(revoked_names))} · {_rub(revoked_val)} ₽ в портфеле",
                "level": "bad",
            })
        if stale_rated > 0:
            stale_pct = stale_rated / total * 100
            rows.append({
                "title": "Устаревшие рейтинги",
                "value": f"{stale_pct:.0f}%",
                "note": f"Рейтинг не обновлялся дольше {stale_days} дн. у бумаг на {_rub(stale_rated)} ₽",
                "level": "warn",
            })
    if any(r.get("avg_turnover_rub") is not None for r in bond_ratings.values()):
        ill_lvl = _level(illiquid_pct, ILLIQUID_LEVELS)
        if ill_lvl != "good":
            rows.append({
                "title": "Трудно продать",
                "value": f"{illiquid_pct:.0f}%",
                "note": f"Оборот меньше {_rub(LOW_TURNOVER_RUB)} ₽ в день: цена на экране может быть недостижима",
                "level": ill_lvl,
            })
    rate_pct = rate_loss / total * 100
    rate_lvl = _level(rate_pct, RATE_LEVELS)
    if rate_lvl != "good":  # долгие рублёвые бумаги дешевеют при росте ставки
        rows.append({
            "title": "Рост ставок",
            "value": f"{rate_pct:.0f}%",
            "note": f"При ставке +1 п.п. портфель подешевеет примерно на {_rub(rate_loss)} ₽",
            "level": rate_lvl,
        })
    worst = max((r["level"] for r in rows), key=_ORDER.get) if rows else "good"
    return {"rows": rows, "level": worst, "label": {"good": "спокойно", "warn": "есть на что смотреть", "bad": "высокий"}[worst]}
