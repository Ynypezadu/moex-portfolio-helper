"""Целевой портфель (этап 4): одна тихая строка на сайте и только при настоящем отклонении.
Описание — docs/protocols/target-portfolio.md. Без нейросетей и без Telegram. Данных не хватает — молчим."""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

from agent_brain import issuer_aliases
from ratings import SCALE, is_low

ISSUER_LIMIT_PCT = 5.0
SECTOR_MIN_BOND_RUB = 100_000  # корпоративных облигаций меньше — доли отраслей случайны, правило молчит
SECTOR_LIMIT_PCT = 15.0  # облигации одной отрасли (без ОФЗ) — доля облигационной части
BELOW_AA_LIMIT_PCT = 30.0  # корпоративные облигации ниже AA− (A+ и ниже, без рейтинга; без ОФЗ) — доля облигационной части (М3, 17.11)
ACTIVE_RANGE_PCT = (10.0, 20.0)
ACTIVE_TARGET_PCT = 15.0   # к этой доле возвращаем активную часть
INDEX_FUND = "EQMX"        # индексный фонд МосБиржи: новые деньги для акций — сюда, свои акции не продаём (решение 18.11.2026)
INDEX_FUND_MIN_RUB = 5_000
INDEX_FUND_MIN_SELL_RUB = 1_000
STRICT_EQUITY_MIN_SELL_RUB = 500
RATING_MAX_AGE = timedelta(days=30)
REPORT_MAX_AGE_DAYS = 14  # отчёт старше — доли неточны, правила 1 и 3 молчат
FX_UNITS = {"USD", "CNY", "EUR"}   # валюты номинала облигаций, которые считаем «валютными» (решение 18.11.2026)
FX_TARGET_PCT = 10.0      # цель: валютные облигации — доля всего портфеля
FX_BUY_BELOW_PCT = 9.0    # ниже этой доли подбор предлагает валютную бумагу вперёд рублёвых
FX_LINE_BELOW_PCT = 7.0   # строка «Цель портфеля» говорит о валюте только ниже этой доли
MONEY_FUNDS = {"LQDT", "SBMM", "AKMM", "TMON", "AMNR"}
LQDT_FUND = "LQDT"
LQDT_BEAR_TARGET_PCT = 10.0
LQDT_BEAR_BELOW_PCT = 8.0
LQDT_BEAR_REVERSAL_TARGET_PCT = ACTIVE_TARGET_PCT
LQDT_BEAR_REVERSAL_BELOW_PCT = 13.0
LQDT_BEAR_BUFFER_PP = 2.0   # гибкий запас сверх 10% резерва на БС в bear (мягкий коридор 10–12%)
LQDT_BULL_BUFFER_PCT = 5.0  # гибкий запас возможностей в bull, когда EQMX уже в норме (≥10%)
_MONEY_WORDS = ("ЛИКВИДНОСТ", "ДЕНЕЖНОГО РЫНКА", "ДЕНЕЖНЫЙ РЫНОК")
GOLD_FUNDS = {"GOLD", "TGLD", "AKGD", "SBGD", "GLDRUB_TOM"}
_GOLD_WORDS = ("ЗОЛОТ",)
GOLD_TARGET_PCT = 5.0
GOLD_LINE_BELOW_PCT = 3.0
GOLD_BUY_BELOW_PCT = 4.0
LONG_OFZ_MIN_DAYS = 1095
LONG_OFZ_RATE_LOW = 9.0
LONG_OFZ_RATE_HIGH = 16.0
LONG_OFZ_RATE_HYST = 0.5
KEY_RATE_BAND_STATE = "target_portfolio:key_rate_band"
LONG_OFZ_LOW_RATE_PCT = 10.0
LONG_OFZ_LIMIT_PCT = 25.0
LONG_OFZ_HIGH_RATE_PCT = 35.0
CORP_TARGET_PCT = 30.0
LONG_OFZ_SELL_HARD_OVER_PP = 10.0
LONG_OFZ_SELL_LOSS_OVER_PP = 5.0
LONG_OFZ_MIN_SELL_RUB = 5_000
LONG_OFZ_MAX_MOD_DUR = 5.0
DEFENSIVE_SHORT_MIN_PCT = 15.0
SHORT_BOND_MAX_DAYS = 365
EXCESS_LQDT_MIN_SELL_RUB = INDEX_FUND_MIN_RUB
BUCKET_PRIORITY: dict[str, dict[str, float]] = {
    "bull": {"corp": 1.20, "stocks": 1.15, "long_ofz": 1.10, "short": 1.00, "gold": 1.00, "fx": 0.95},
    "bear": {"corp": 1.20, "long_ofz": 1.15, "gold": 1.10, "short": 1.00, "fx": 0.95},
}
_BUCKET_LABELS: dict[str, str] = {
    "stocks": "EQMX",
    "long_ofz": "длинные ОФЗ",
    "corp": "корп. облигации",
    "short": "короткие и флоатеры",
    "fx": "валютные облигации",
    "gold": "GOLD",
    "money": "резерв LQDT",
}
ASSET_LOCATION_LAMBDA = 0.025
# Эти корзины сначала забирают бюджет ИИС целиком. На брокерский счёт попадает только
# то, что на ИИС не влезло: человек смотрит ИИС первым и выполняет сигналы, пока там есть деньги.
IIS_FIRST_BUCKETS = ("corp", "short", "fx")
# ОФЗ и золото живут на брокерском счёте. Пока брокерский счёт есть, на ИИС их не покупаем:
# деньги на покупку берутся продажей LQDT с того же счёта.
BROKER_ONLY_BUCKETS = ("long_ofz", "gold")
ASSET_LOCATION_BONUS: dict[tuple[str, str], float] = {
    ("iis3", "corp"): 2.4,
    ("iis3", "short"): 2.2,
    ("iis3", "fx"): 2.0,
    ("iis3", "long_ofz"): 0.0,
    ("iis3", "stocks"): 1.4,
    ("iis3", "gold"): 0.0,
    ("iis3", "money"): 0.0,
    ("broker", "money"): 1.4,
    ("broker", "gold"): 1.0,
    ("broker", "long_ofz"): 1.0,
    ("broker", "stocks"): 0.5,
    ("broker", "fx"): 0.0,
    ("broker", "short"): 0.0,
    ("broker", "corp"): 0.0,
}


def _f(x: Any) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def money_target_pct(regime: str | None = None, *, reversal_watch: bool = False) -> float:
    """Целевая доля резерва LQDT + кэш: 10% в bear (15% у разворота SMA50), 0% в bull."""
    if regime != "bear":
        return 0.0
    return LQDT_BEAR_REVERSAL_TARGET_PCT if reversal_watch else LQDT_BEAR_TARGET_PCT


def money_below_pct(regime: str | None = None, *, reversal_watch: bool = False) -> float:
    """Порог добора резерва LQDT в медвежьем режиме: 8% (13% у разворота SMA50)."""
    if regime != "bear":
        return 0.0
    return LQDT_BEAR_REVERSAL_BELOW_PCT if reversal_watch else LQDT_BEAR_BELOW_PCT


def short_target_pct(
    regime: str | None = None,
    key_rate: float | None = None,
    *,
    prev_band: str | None = None,
    reversal_watch: bool = False,
) -> float:
    """Целевая доля коротких облигаций и флоатеров как дополнение остальных 6 корзин до 100%."""
    stocks = 0.0 if regime == "bear" else ACTIVE_TARGET_PCT
    money = money_target_pct(regime, reversal_watch=reversal_watch)
    ofz = long_ofz_target_pct(key_rate, prev_band=prev_band)
    return round(100.0 - stocks - money - ofz - CORP_TARGET_PCT - FX_TARGET_PCT - GOLD_TARGET_PCT, 1)


def long_ofz_rate_band(key_rate: float | None = None, prev_band: str | None = None) -> str:
    """Ступень КС для длинных ОФЗ с гистерезисом ±0,5 п.п. (low / mid / high)."""
    rate = _f(key_rate)
    valid_prev = prev_band if prev_band in ("low", "mid", "high") else None
    if rate is None:
        return valid_prev or "mid"
    if valid_prev is None:
        if rate < LONG_OFZ_RATE_LOW:
            return "low"
        if rate > LONG_OFZ_RATE_HIGH:
            return "high"
        return "mid"
    h = LONG_OFZ_RATE_HYST
    if valid_prev == "low":
        if rate > LONG_OFZ_RATE_HIGH + h:
            return "high"
        if rate >= LONG_OFZ_RATE_LOW + h:
            return "mid"
        return "low"
    if valid_prev == "high":
        if rate < LONG_OFZ_RATE_LOW - h:
            return "low"
        if rate <= LONG_OFZ_RATE_HIGH - h:
            return "mid"
        return "high"
    # valid_prev == "mid"
    if rate < LONG_OFZ_RATE_LOW - h:
        return "low"
    if rate > LONG_OFZ_RATE_HIGH + h:
        return "high"
    return "mid"


def long_ofz_target_pct(key_rate: float | None = None, *, prev_band: str | None = None) -> float:
    """3-ступенчатая цель длинных фикс-ОФЗ от ключевой ставки ЦБ: <9% → 10%, 9–16% → 25%, >16% → 35% (с гистерезисом ±0,5 п.п.)."""
    band = long_ofz_rate_band(key_rate, prev_band=prev_band)
    if band == "low":
        return LONG_OFZ_LOW_RATE_PCT
    if band == "high":
        return LONG_OFZ_HIGH_RATE_PCT
    return LONG_OFZ_LIMIT_PCT


def _resolve_rate_band(key_rate: float | None) -> str | None:
    """Читает/обновляет сохранённую ступень КС в agent_state для гистерезиса ±0,5 п.п."""
    try:
        import db
        raw_prev = db.get_state(KEY_RATE_BAND_STATE)
        prev = raw_prev if raw_prev in ("low", "mid", "high") else None
        if key_rate is None:
            return prev
        new_band = long_ofz_rate_band(key_rate, prev_band=prev)
        if new_band != prev:
            db.set_state(KEY_RATE_BAND_STATE, new_band)
        return new_band
    except Exception:  # noqa: BLE001
        return None


def _current_key_rate() -> float | None:
    """Читает актуальную ключевую ставку ЦБ из agent_state или последнего режима рынка."""
    try:
        import db
        cached = db.get_state("key_rate_cbr")
        if isinstance(cached, dict):
            rate = _f(cached.get("rate"))
            if rate is not None:
                return rate
        regime = db.get_latest_regime()
        if isinstance(regime, dict):
            rate = _f(regime.get("key_rate"))
            if rate is not None:
                return rate
    except Exception:  # noqa: BLE001
        return None
    return None


def is_bond(item: dict[str, Any]) -> bool:
    return item.get("sec_type") in ("bond", "eurobond")


def is_index_fund(item: dict[str, Any]) -> bool:
    """Индексный фонд МосБиржи (EQMX): используется для тактической доли акций и политики P2."""
    return not is_bond(item) and (item.get("secid") or "").strip().upper() == INDEX_FUND


def is_ofz(item: dict[str, Any]) -> bool:
    if not is_bond(item):
        return False
    return ((item.get("name") or "").upper().replace(" ", "").startswith("ОФЗ")
            or _ofz_prefix(item, "SU"))


def is_fx_bond(item: dict[str, Any]) -> bool:
    """Облигация с номиналом в валюте (валюта с биржи важнее валюты отчёта — у замещающих в отчёте бывает RUB)."""
    return is_bond(item) and str(item.get("faceunit") or item.get("currency") or "").strip().upper() in FX_UNITS


def fx_state(portfolio: list[dict[str, Any]], values: list[float]) -> tuple[float, float]:
    """(стоимость валютных облигаций в рублях, вся облигационная часть)."""
    fx = total = 0.0
    for p, v in zip(portfolio, values):
        if not is_bond(p):
            continue
        total += v
        if is_fx_bond(p):
            fx += v
    return fx, total


def is_money_fund(item: dict[str, Any]) -> bool:
    if is_bond(item):
        return False
    if (item.get("secid") or "").upper() in MONEY_FUNDS:
        return True
    name = (item.get("name") or "").upper()
    return any(w in name for w in _MONEY_WORDS)


_GOLD_FUND_MARKERS = ("ETF", "БПИФ", "ФОНД", "ВИМ")


def is_gold(item: dict[str, Any]) -> bool:
    if is_bond(item) or is_money_fund(item):
        return False
    if (item.get("secid") or "").upper() in GOLD_FUNDS:
        return True
    name = (item.get("name") or "").upper()
    return any(w in name for w in _GOLD_WORDS) and any(m in name for m in _GOLD_FUND_MARKERS)


def _ofz_prefix(item: dict[str, Any], prefix: str) -> bool:
    return any((item.get(k) or "").strip().upper().startswith(prefix) for k in ("secid", "isin"))


def is_ofz_floater(item: dict[str, Any]) -> bool:
    return is_ofz(item) and _ofz_prefix(item, "SU29")


def _unwrap_card(entry: Any) -> dict[str, Any] | None:
    if not isinstance(entry, dict):
        return None
    inner = entry.get("card")
    if isinstance(inner, dict) and "BOND_TYPE" not in entry:
        return inner
    return entry


def _card_for(item: dict[str, Any], cards: dict[str, dict[str, Any]] | None) -> dict[str, Any] | None:
    """Находит карточку бумаги по secid или isin в словаре cards (формат db.get_bond_cards() или плоский)."""
    if not cards:
        return None
    secid = str(item.get("secid") or "").strip()
    isin = str(item.get("isin") or "").strip()
    for key in (secid, isin):
        if not key:
            continue
        for cand_key in (key, key.upper()):
            if cand_key in cards:
                return _unwrap_card(cards[cand_key])
    secid_up, isin_up = secid.upper(), isin.upper()
    if secid_up or isin_up:
        for row in cards.values():
            if not isinstance(row, dict):
                continue
            r_secid = str(row.get("secid") or row.get("SECID") or "").strip().upper()
            r_isin = str(row.get("isin") or row.get("ISIN") or "").strip().upper()
            if (secid_up and r_secid == secid_up) or (isin_up and r_isin == isin_up):
                return _unwrap_card(row)
    return None


def is_bond_floater(item: dict[str, Any], card: dict[str, Any] | None = None) -> bool:
    """Рублёвый флоатер: ОФЗ-ПК (SU29) или рублёвая облигация с плавающим купоном по карточке MOEX ISS."""
    if is_ofz_floater(item):
        return True
    if is_bond(item) and not is_fx_bond(item) and isinstance(card, dict):
        raw = _unwrap_card(card) or {}
        bt = str(raw.get("BOND_TYPE") or "").lower()
        return "плавающ" in bt or "флоатер" in bt
    return False


def is_long_ofz_fixed(item: dict[str, Any], card: dict[str, Any] | None = None) -> bool:
    if not is_ofz(item) or is_fx_bond(item) or is_bond_floater(item, card) or _ofz_prefix(item, "SU52"):
        return False
    dur = _f(item.get("duration_days"))
    return dur is not None and dur >= LONG_OFZ_MIN_DAYS


def is_defensive_short(item: dict[str, Any], card: dict[str, Any] | None = None) -> bool:
    if is_money_fund(item) or is_bond_floater(item, card):
        return True
    if not is_bond(item) or is_fx_bond(item):
        return False
    dur = _f(item.get("duration_days"))
    return dur is not None and 0 < dur < SHORT_BOND_MAX_DAYS


def is_short_bond(item: dict[str, Any], card: dict[str, Any] | None = None) -> bool:
    """Короткие рублёвые облигации (<365 д.) и рублёвые флоатеры (без фондов денежного рынка и валютных)."""
    return is_bond(item) and not is_fx_bond(item) and is_defensive_short(item, card)


def is_ofz_other(item: dict[str, Any], card: dict[str, Any] | None = None) -> bool:
    """Прочие рублёвые ОФЗ (линкеры ОФЗ-ИН, среднесрочные фикс-ОФЗ 1–3 г.), не входящие в длинные ОФЗ и короткие/флоатеры."""
    return (
        is_ofz(item)
        and not is_fx_bond(item)
        and not is_long_ofz_fixed(item, card)
        and not is_short_bond(item, card)
    )


def _corp_bond_volume(
    portfolio: list[dict[str, Any]],
    values: list[float],
    cards: dict[str, dict[str, Any]] | None,
    has_bond_durations: bool,
) -> float:
    """Объём корпоративных рублёвых облигаций (без ОФЗ, валютных и коротких/флоатеров)."""
    total = 0.0
    for p, v in zip(portfolio, values):
        if not is_bond(p) or is_ofz(p) or is_fx_bond(p):
            continue
        if has_bond_durations and is_short_bond(p, _card_for(p, cards)):
            continue
        total += v
    return total


def _short_bucket_volume(
    portfolio: list[dict[str, Any]],
    values: list[float],
    cards: dict[str, dict[str, Any]] | None,
    has_bond_durations: bool,
) -> float:
    """Объём защитной корзины: короткие рублёвые облигации, флоатеры и прочие не-длинные рублёвые ОФЗ (включая ОФЗ-ИН)."""
    total = 0.0
    for p, v in zip(portfolio, values):
        card = _card_for(p, cards)
        if is_short_bond(p, card) or (has_bond_durations and is_ofz_other(p, card)):
            total += v
    return total


def _fresh_rating(row: dict[str, Any] | None, now: datetime) -> str | None:
    """Рейтинг, которому можно верить: есть, из шкалы и не старше 30 дней. Иначе — None (молчим)."""
    if not row or not row.get("rating"):
        return None
    try:
        updated = datetime.fromisoformat(str(row.get("updated_at")))
    except ValueError:
        return None
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=timezone.utc)
    return row["rating"] if now - updated <= RATING_MAX_AGE else None


def _rating_state(row: dict[str, Any] | None, now: datetime) -> tuple[bool, str | None]:
    """(есть свежая строка, рейтинг). Строка свежая, но рейтинг пустой — «рейтинга нет» (как в bond_swap).
    Строки нет или она старше 30 дней — (False, None): по бумаге молчим."""
    if not row:
        return False, None
    try:
        updated = datetime.fromisoformat(str(row.get("updated_at")))
    except ValueError:
        return False, None
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=timezone.utc)
    if now - updated > RATING_MAX_AGE:
        return False, None
    return True, (row.get("rating") or None)


def rating_mark(item: dict[str, Any], row: dict[str, Any] | None, now: datetime | None = None) -> str | None:
    """Метка корпоративной облигации: «ниже A−», «без рейтинга» или None (не облигация, ОФЗ, рейтинг высокий,
    не распознан, строки нет или она старше 30 дней). Используется в таблице портфеля на сайте."""
    if not is_bond(item) or is_ofz(item):
        return None
    known, r = _rating_state(row, now or datetime.now(timezone.utc))
    if not known:
        return None
    if r is None:
        return "без рейтинга"
    return "ниже A−" if is_low(r) else None


def is_below_aa_minus(rating: str | None) -> bool:
    """Ниже AA− (A+ и ниже) или без рейтинга."""
    return rating is None or (rating in SCALE and SCALE.index(rating) > SCALE.index("AA-"))


def below_aa_state(portfolio: list[dict[str, Any]], values: list[float], ratings: dict[str, dict[str, Any]],
                   now: datetime | None = None, unknown_as_low: bool = False) -> tuple[float, float, float]:
    """(стоимость корпоративных облигаций ниже AA− / без рейтинга, вся облигационная часть, облигационная часть без ОФЗ).
    Рейтинг неизвестен (строки нет или она старше 30 дней): unknown_as_low=True — считаем «ниже» (подбор осторожничает),
    False — не считаем (строка «Цель портфеля» молчит)."""
    now = now or datetime.now(timezone.utc)
    low = total = corp = 0.0
    for p, v in zip(portfolio, values):
        if not is_bond(p):
            continue
        total += v
        if is_ofz(p):
            continue
        corp += v
        known, r = _rating_state(ratings.get(p.get("isin")), now)
        if (known and is_below_aa_minus(r)) or (not known and unknown_as_low):
            low += v
    return low, total, corp


def _pct(x: float) -> str:
    return f"{x:.1f}".replace(".", ",")


def _bear_eqmx_sell_from_values(
    portfolio: list[dict[str, Any]],
    values: list[float],
    regime: str | None = None,
) -> dict[str, Any] | None:
    """Возвращает параметры продажи всего доступного EQMX в медвежьем режиме (политика P2) или None."""
    if regime is None:
        try:
            import market_regime
            if not market_regime.is_bear():
                return None
        except Exception:  # noqa: BLE001
            return None
    elif regime != "bear":
        return None

    total_val = 0.0
    total_qty = 0.0
    first: dict[str, Any] | None = None
    for p, val in zip(portfolio, values):
        if not is_index_fund(p):
            continue
        v = _f(val)
        if v is None or v <= 0:
            continue
        if first is None:
            first = p
        total_val += v
        qty = _f(p.get("quantity"))
        if qty is not None and qty > 0:
            total_qty += qty

    if first is None or total_val < INDEX_FUND_MIN_SELL_RUB:
        return None
    return {
        "secid": INDEX_FUND,
        "isin": first.get("isin") or INDEX_FUND,
        "name": first.get("name") or f"Фонд {INDEX_FUND}",
        "quantity": round(total_qty, 4) if total_qty > 0 else None,
        "value_rub": round(total_val, 2),
        "sell_rub": int(total_val // 1000) * 1000,
        "reason": "медвежий режим (P2): перевести EQMX в LQDT / короткие облигации до возврата бычьего режима",
        "replacement": "LQDT или короткие облигации",
    }


def bear_eqmx_sell(
    portfolio: list[dict[str, Any]],
    value_fn: Callable[[dict[str, Any]], float],
    regime: str | None = None,
) -> dict[str, Any] | None:
    """Публичная обёртка P2: возвращает данные о продаже EQMX в медвежьем режиме или None."""
    if not portfolio:
        return None
    try:
        values = [value_fn(p) if is_index_fund(p) else 0.0 for p in portfolio]
    except Exception:  # noqa: BLE001
        return None
    return _bear_eqmx_sell_from_values(portfolio, values, regime=regime)


def _index_fund_advice(portfolio: list[dict[str, Any]], values: list[float], active: float,
                      base: float, below: bool) -> str | None:
    """Совет вернуть активную часть к цели через фонд INDEX_FUND (EQMX входит в активную часть).
    В медвежьем режиме (политика P2) продаётся весь доступный EQMX, а новые покупки подавляются
    (в LQDT или облигации; для P2-выхода из EQMX отдельные акции не продаём);
    в бычьем при недовесе докупается EQMX, при перевесе — продаётся избыток к цели."""
    try:
        import market_regime
        bear = market_regime.is_bear()
        bull = market_regime.is_bull()
    except Exception:  # noqa: BLE001
        bear = False
        bull = False

    held = sum(v for p, v in zip(portfolio, values) if is_index_fund(p) and (_f(v) or 0) > 0)
    sell_all = int(held // 1000) * 1000
    if bear:
        if sell_all >= INDEX_FUND_MIN_SELL_RUB:
            return f"медвежий режим (P2): продать доступный {INDEX_FUND} примерно на {sell_all:,} ₽ (в LQDT или облигации; для P2-выхода из EQMX отдельные акции не продаём)".replace(",", " ")
        if below:
            return "режим рынка медвежий: акции и EQMX не докупаем, новые деньги направляем в облигации"
        return None

    delta = ACTIVE_TARGET_PCT / 100 * base - active
    if below:
        if not bull:
            return None
        n = max(INDEX_FUND_MIN_RUB, round(delta / 1000) * 1000)
        return f"докупить фонд {INDEX_FUND} (индекс МосБиржи) примерно на {n:,} ₽ — до {ACTIVE_TARGET_PCT:.0f}%".replace(",", " ")
    n = round(-delta / 1000) * 1000
    if n < 1000:
        return None
    sell = min(n, sell_all)
    if sell < 1000:  # фонда нет (или меньше 1 000 ₽) — для коррекции доли отдельные акции не продаём, совета нет
        return None
    if sell < n:
        return f"долю акций снизить продажей доступного {INDEX_FUND} примерно на {sell:,} ₽ (для коррекции доли 10–20% отдельные акции не продаём — только EQMX)".replace(",", " ")
    return f"долю акций снизить продажей {INDEX_FUND} примерно на {n:,} ₽ — до {ACTIVE_TARGET_PCT:.0f}%".replace(",", " ")


def _issuer_limit(
    portfolio: list[dict[str, Any]],
    values: list[float],
    base: float,
    emitters: dict[str, str],
    groups: dict[str, str],
) -> str | None:
    """Лимит 5% от всего счёта на эмитента (группу) — акции и облигации вместе, без ОФЗ, фондов денежного рынка и золота."""
    by_name_key: dict[str, set[str]] = {}  # имя эмитента → ключи по EMITTER_ID (чтобы акция попала к облигациям)
    keyed: list[tuple[str | None, str, str, float, bool]] = []
    for p, v in zip(portfolio, values):
        if is_ofz(p) or is_money_fund(p) or is_gold(p) or is_index_fund(p):
            continue
        aliases = issuer_aliases(p.get("name"))
        name_key = aliases[0] if aliases else ((p.get("name") or "").strip().upper() or (p.get("isin") or "?"))
        e = emitters.get((p.get("isin") or "").upper()) or emitters.get((p.get("secid") or "").upper())
        key = (f"g:{groups[e]}" if e in groups else f"e:{e}") if e else None
        if key:
            by_name_key.setdefault(name_key, set()).add(key)
        keyed.append((key, name_key, (p.get("name") or "?").split()[0], v, not is_bond(p)))
    totals: dict[str, float] = {}
    stocks: dict[str, float] = {}
    titles: dict[str, tuple[float, str]] = {}
    for key, name_key, short_name, v, stock in keyed:
        # Бумага без EMITTER_ID (акция) идёт к облигациям, только если эмитент с таким именем один:
        # «Газпром» не приклеиваем ни к «Газпром нефти», ни к «Газпром капиталу» — лучше промолчать
        same = by_name_key.get(name_key, set())
        k = key or (next(iter(same)) if len(same) == 1 else f"n:{name_key}")
        totals[k] = totals.get(k, 0.0) + v
        if stock:
            stocks[k] = stocks.get(k, 0.0) + v
        title = k[2:] if k.startswith("g:") else short_name
        if v > titles.get(k, (-1.0, ""))[0]:
            titles[k] = (v, title)
    # Сравниваем то же число, что покажем: «5,0% при пределе 5%» не пишем
    over = sorted(((round(v / base * 100, 1), titles[k][1], stocks.get(k, 0.0) * 2 > v) for k, v in totals.items()
                   if round(v / base * 100, 1) > ISSUER_LIMIT_PCT), reverse=True)
    if not over:
        return None
    text = ", ".join(f"{name} {_pct(share)}%" + (" (в основном акции)" if mostly and len(over) > 1 else "")
                     for share, name, mostly in over[:2])
    if len(over) > 2:
        text += f" и ещё {len(over) - 2}"
    text += f" при пределе {ISSUER_LIMIT_PCT:.0f}% от всего счёта"
    if len(over) == 1 and over[0][2]:
        text += " (в основном акции)"
    return text


def _sector_limits(
    portfolio: list[dict[str, Any]],
    values: list[float],
    emitters: dict[str, str],
    sectors: dict[str, str],
) -> list[str]:
    """Лимит 15% на отрасль корпоративных облигаций (без ОФЗ) от облигационной части."""
    if not sectors:
        return []
    bonds = [(p, v) for p, v in zip(portfolio, values) if is_bond(p)]
    bond_total = sum(v for _, v in bonds)
    corp_total = sum(v for p, v in bonds if not is_ofz(p))
    if not (bonds and all((_f(v) or 0) > 0 for _, v in bonds) and bond_total > 0 and corp_total >= SECTOR_MIN_BOND_RUB):
        return []
    by_sector: dict[str, float] = {}
    for p, v in bonds:
        e = emitters.get((p.get("isin") or "").upper()) or emitters.get((p.get("secid") or "").upper())
        sector = sectors.get(str(e)) if e else None
        if sector and not is_ofz(p):
            by_sector[sector] = by_sector.get(sector, 0.0) + v
    out: list[str] = []
    for share, sector in sorted(((round(v / bond_total * 100, 1), k) for k, v in by_sector.items()), reverse=True):
        if share > SECTOR_LIMIT_PCT:
            out.append(f"отрасль {sector}: {_pct(share)}% облигаций при пределе {SECTOR_LIMIT_PCT:.0f}%")
    return out


def _below_aa_limit(
    portfolio: list[dict[str, Any]],
    values: list[float],
    ratings: dict[str, dict[str, Any]],
    now: datetime,
) -> str | None:
    """Лимит 30% на корпоративные облигации ниже AA− / без рейтинга от облигационной части."""
    bond_vals = [v for p, v in zip(portfolio, values) if is_bond(p)]
    low_v, bond_total, corp_total = below_aa_state(portfolio, values, ratings, now)
    if not (bond_vals and all((_f(v) or 0) > 0 for v in bond_vals) and bond_total > 0 and corp_total >= SECTOR_MIN_BOND_RUB):
        return None
    share = round(low_v / bond_total * 100, 1)
    if share <= BELOW_AA_LIMIT_PCT:
        return None
    return f"облигации ниже AA−: {_pct(share)}% облигационной части при пределе {BELOW_AA_LIMIT_PCT:.0f}%"


def _priority_labels(
    regime: str | None,
    *,
    active_share: float | None,
    defensive_share: float | None,
    defensive_target: float = DEFENSIVE_SHORT_MIN_PCT,
    money_share: float | None = None,
    money_target: float = LQDT_BEAR_TARGET_PCT,
    money_below: float = LQDT_BEAR_BELOW_PCT,
    fx_share: float | None,
    gold_share: float | None,
    base: float,
    title_case: bool = False,
) -> list[str]:
    """Короткие метки приоритета новых денег при подтверждённом режиме рынка."""
    if regime not in ("bear", "bull"):
        return []
    labels = {
        "short": "Короткие/флоатеры" if title_case else "короткие/флоатеры",
        "money": "Резерв LQDT" if title_case else "резерв LQDT",
        "fx": "Валюта" if title_case else "валюта",
        "gold": "Золото" if title_case else "золото",
        "stocks": "Акции/EQMX" if title_case else "акции/EQMX",
    }
    defensive_under: list[tuple[float, str]] = []
    if defensive_share is not None and defensive_share < defensive_target:
        defensive_under.append((defensive_target - defensive_share, labels["short"]))
    if regime == "bear" and money_share is not None and base >= SECTOR_MIN_BOND_RUB and money_share < money_below:
        defensive_under.append((money_target - money_share, labels["money"]))
    if fx_share is not None and fx_share < FX_LINE_BELOW_PCT:
        defensive_under.append((FX_TARGET_PCT - fx_share, labels["fx"]))
    if gold_share is not None and base >= SECTOR_MIN_BOND_RUB and gold_share < GOLD_LINE_BELOW_PCT:
        defensive_under.append((GOLD_TARGET_PCT - gold_share, labels["gold"]))
    defensive_under.sort(key=lambda item: -item[0])
    ordered = [label for _, label in defensive_under]
    if regime == "bull" and active_share is not None and active_share < ACTIVE_RANGE_PCT[0]:
        ordered = [labels["stocks"], *ordered]
    return ordered


def violations(
    portfolio: list[dict[str, Any]],
    value_fn: Callable[[dict[str, Any]], float],
    cash_rub: float | None,
    short_value_rub: float | None = 0.0,
    ratings: dict[str, dict[str, Any]] | None = None,
    emitters: dict[str, str] | None = None,
    groups: dict[str, str] | None = None,
    now: datetime | None = None,
    report_age_days: int | None = 0,
    sectors: dict[str, str] | None = None,
    *,
    cash_rub_only: float | None = None,
    cards: dict[str, dict[str, Any]] | None = None,
    key_rate: float | None = None,
    reversal_watch: bool | None = None,
) -> list[str]:
    """Тексты частей строки (пустой список — отклонений нет или данных не хватает).
    short_value_rub=None — у шорта нет цены; report_age_days=None — отчёта нет: правила 1 и 3 молчат."""
    if not portfolio:
        return []
    now = now or datetime.now(timezone.utc)
    ratings, emitters, groups = ratings or {}, emitters or {}, groups or {}
    raw_values = [value_fn(p) for p in portfolio]
    clean_values = [_f(v) for v in raw_values]
    cash = _f(cash_rub)
    shorts = _f(short_value_rub)
    base_known = (cash is not None and cash >= 0 and shorts is not None
                  and report_age_days is not None and report_age_days <= REPORT_MAX_AGE_DAYS
                  and all(v is not None and v > 0 for v in clean_values))
    bonds_known = all(v is not None and v > 0 for p, v in zip(portfolio, clean_values) if is_bond(p))
    values = [v if (v is not None and v > 0) else 0.0 for v in clean_values]
    base = (sum(values) + (cash or 0.0) - (shorts or 0.0)) if base_known else 0.0
    out: list[str] = []

    # 1. Эмитент (группа) больше 5% — акции и облигации вместе, без ОФЗ и фондов денежного рынка
    if base_known and base > 0:
        issuer_text = _issuer_limit(portfolio, values, base, emitters, groups)
        if issuer_text:
            out.append(issuer_text)

    # 2б. Отрасль: облигации одной отрасли (без ОФЗ) больше 15% облигационной части
    if sectors and bonds_known and report_age_days is not None and report_age_days <= REPORT_MAX_AGE_DAYS:
        out.extend(_sector_limits(portfolio, values, emitters, sectors))

    # 2в. Облигации ниже AA− (A+ и ниже, без рейтинга; без ОФЗ) больше 30% облигационной части
    if bonds_known and report_age_days is not None and report_age_days <= REPORT_MAX_AGE_DAYS:
        below_aa_text = _below_aa_limit(portfolio, values, ratings, now)
        if below_aa_text:
            out.append(f"{below_aa_text} (исследование 17.11: рейтинг ниже AA− риск не окупает) — новые такие не покупаю")

    # 2г. Валютные облигации: меньше 7% всего портфеля (цель 10%) — одна фраза
    fx_share: float | None = None
    if base_known and base >= SECTOR_MIN_BOND_RUB:
        fx_v, _ = fx_state(portfolio, values)
        fx_share = round(fx_v / base * 100, 1)
        if fx_share < FX_LINE_BELOW_PCT:
            out.append(f"валютных облигаций {_pct(fx_share)}% портфеля при цели {FX_TARGET_PCT:.0f}% "
                       "(страховка от рубля) — подбор предложит докупить")

    # Режим рынка считываем до расчёта короткой подушки и приоритетов
    regime: str | None = None
    if base_known and base > 0:
        regime = _current_regime()
    effective_reversal = (
        bool(reversal_watch)
        if reversal_watch is not None
        else (_current_reversal_watch() if regime == "bear" else False)
    )

    # 2д. Длинные фикс-ОФЗ, короткие/флоатеры, резерв LQDT (+ кэш) и золото
    has_bond_durations = any(is_bond(p) and (_f(p.get("duration_days")) or 0) > 0 for p in portfolio)
    defensive_share: float | None = None
    money_share: float | None = None
    gold_share: float | None = None
    ofz_limit = long_ofz_target_pct(key_rate)
    short_limit = short_target_pct(regime, key_rate, reversal_watch=effective_reversal)
    money_t = money_target_pct(regime, reversal_watch=effective_reversal)
    money_b = money_below_pct(regime, reversal_watch=effective_reversal)
    if base_known and base > 0:
        free_cash = max(0.0, (cash or 0.0) - (shorts or 0.0))
        money_v = sum(v for p, v in zip(portfolio, values) if is_money_fund(p)) + free_cash
        money_share = round(money_v / base * 100, 1)
        if has_bond_durations:
            long_ofz_v = sum(v for p, v in zip(portfolio, values) if is_long_ofz_fixed(p, _card_for(p, cards)))
            long_ofz_share = round(long_ofz_v / base * 100, 1)
            if long_ofz_share > ofz_limit:
                out.append(f"длинные ОФЗ {_pct(long_ofz_share)}% при пределе {ofz_limit:.0f}% — новые деньги в них не направляем")
            short_bond_v = _short_bucket_volume(portfolio, values, cards, True)
            defensive_share = round(short_bond_v / base * 100, 1)
            if defensive_share < short_limit:
                out.append(f"короткие и флоатеры {_pct(defensive_share)}% при минимуме {short_limit:.0f}%")
        if regime == "bear" and base >= SECTOR_MIN_BOND_RUB and money_share < money_b:
            out.append(f"резерв LQDT {_pct(money_share)}% при цели {money_t:.0f}% (под вход в EQMX)")
        gold_v = sum(v for p, v in zip(portfolio, values) if is_gold(p))
        gold_share = round(gold_v / base * 100, 1)
        if base >= SECTOR_MIN_BOND_RUB and gold_share < GOLD_LINE_BELOW_PCT:
            out.append(f"золото {_pct(gold_share)}% при цели {GOLD_TARGET_PCT:.0f}%")

    # 3. Активная часть (длинные акции и EQMX, без фондов денежного рынка и золота) вне 10–20%
    active_share: float | None = None
    if base_known and base > 0:
        active = sum(v for p, v in zip(portfolio, values) if not is_bond(p) and not is_money_fund(p) and not is_gold(p))
        active_share = round(active / base * 100, 1)
        lo, hi = ACTIVE_RANGE_PCT
        if (active_share < lo or active_share > hi) and not (regime == "bear" and active_share == 0):
            text = f"активная часть {_pct(active_share)}% при цели {lo:.0f}–{hi:.0f}%"
            advice = _index_fund_advice(portfolio, values, active, base, active_share < lo)
            out.append(f"{text} — {advice}" if advice else text)
        else:
            bear_sell = _bear_eqmx_sell_from_values(portfolio, values, None)
            if bear_sell:
                out.append(
                    f"медвежий режим (P2): продать доступный {INDEX_FUND} примерно на {bear_sell['sell_rub']:,} ₽ "
                    "(в LQDT или облигации; для P2-выхода из EQMX отдельные акции не продаём)".replace(",", " ")
                )

    # 4. Мягкий режимный приоритет новых денег (только при подтверждённом режиме IMOEX)
    if base_known and base > 0:
        ordered = _priority_labels(
            regime,
            active_share=active_share,
            defensive_share=defensive_share,
            defensive_target=short_limit,
            money_share=money_share,
            money_target=money_t,
            money_below=money_b,
            fx_share=fx_share,
            gold_share=gold_share,
            base=base,
            title_case=False,
        )
        if regime == "bear" and ordered:
            out.append("приоритет новых денег (медвежий режим): " + ", ".join(ordered))
        elif regime == "bull" and ordered:
            out.append("приоритет новых денег (бычий режим): " + ", ".join(ordered))
    return out


def card_data(
    portfolio: list[dict[str, Any]],
    value_fn: Callable[[dict[str, Any]], float],
    cash_rub: float | None,
    short_value_rub: float | None = 0.0,
    ratings: dict[str, dict[str, Any]] | None = None,
    emitters: dict[str, str] | None = None,
    groups: dict[str, str] | None = None,
    now: datetime | None = None,
    report_age_days: int | None = 0,
    sectors: dict[str, str] | None = None,
    regime: str | None = None,
    cards: dict[str, dict[str, Any]] | None = None,
    key_rate: float | None = None,
    prev_band: str | None = None,
    reversal_watch: bool = False,
) -> dict[str, Any] | None:
    """Чистый расчёт данных карточки «Целевой портфель» без обращения к БД; None при неполной/неточной базе."""
    if not portfolio:
        return None
    now = now or datetime.now(timezone.utc)
    ratings, emitters, groups, sectors = ratings or {}, emitters or {}, groups or {}, sectors or {}
    raw_values = [value_fn(p) for p in portfolio]
    clean_values = [_f(v) for v in raw_values]
    cash = _f(cash_rub)
    shorts = _f(short_value_rub)
    base_known = (
        cash is not None and cash >= 0 and shorts is not None
        and report_age_days is not None and report_age_days <= REPORT_MAX_AGE_DAYS
        and all(v is not None and v > 0 for v in clean_values)
    )
    if not base_known:
        return None
    values = [v for v in clean_values if v is not None]
    base = sum(values) + cash - shorts
    if base <= 0:
        return None

    has_bond_durations = any(is_bond(p) and (_f(p.get("duration_days")) or 0) > 0 for p in portfolio)

    import fees

    stocks_v = sum(v for p, v in zip(portfolio, values) if not is_bond(p) and not is_money_fund(p) and not is_gold(p))
    long_ofz_pairs = [
        (p, v) for p, v in zip(portfolio, values)
        if has_bond_durations and is_long_ofz_fixed(p, _card_for(p, cards))
    ]
    long_ofz_v = sum(v for _, v in long_ofz_pairs)
    fx_v, bond_total = fx_state(portfolio, values)
    short_v = _short_bucket_volume(portfolio, values, cards, has_bond_durations)
    has_ofz_other = has_bond_durations and any(
        v > 0 and is_ofz_other(p, _card_for(p, cards)) for p, v in zip(portfolio, values)
    )
    corp_v = _corp_bond_volume(portfolio, values, cards, has_bond_durations)
    free_cash = max(0.0, (cash or 0.0) - (shorts or 0.0))
    money_v = sum(v for p, v in zip(portfolio, values) if is_money_fund(p)) + free_cash
    gold_v = sum(v for p, v in zip(portfolio, values) if is_gold(p))
    # Знаменатель для долей круга: совпадает с base при shorts <= cash и держит сумму долей = 100% при shorts > cash
    pie_base = sum(values) + free_cash
    if pie_base <= 0:
        return None

    stocks_fact = round(stocks_v / pie_base * 100, 1)
    long_ofz_fact = round(long_ofz_v / pie_base * 100, 1)
    corp_fact = round(corp_v / pie_base * 100, 1)
    short_fact = round(short_v / pie_base * 100, 1)
    money_fact = round(money_v / pie_base * 100, 1)
    fx_fact = round(fx_v / pie_base * 100, 1)
    gold_fact = round(gold_v / pie_base * 100, 1)

    clean_regime = regime if regime in ("bear", "bull") else None
    effective_reversal = clean_regime == "bear" and bool(reversal_watch)
    stocks_target = 0.0 if clean_regime == "bear" else ACTIVE_TARGET_PCT
    ofz_target = long_ofz_target_pct(key_rate, prev_band=prev_band)
    corp_target = CORP_TARGET_PCT
    fx_target = FX_TARGET_PCT
    gold_target = GOLD_TARGET_PCT
    money_target = money_target_pct(clean_regime, reversal_watch=effective_reversal)
    money_below = money_below_pct(clean_regime, reversal_watch=effective_reversal)
    short_target = short_target_pct(clean_regime, key_rate, prev_band=prev_band, reversal_watch=effective_reversal)

    fx_bond_share = round(fx_v / bond_total * 100, 1) if bond_total > 0 else 0.0
    if stocks_fact > ACTIVE_RANGE_PCT[1]:
        stocks_status = "over"
    elif stocks_fact < ACTIVE_RANGE_PCT[0] and clean_regime != "bear":
        stocks_status = "under"
    else:
        stocks_status = "ok"
    long_ofz_status = "over" if has_bond_durations and long_ofz_fact > ofz_target else "ok"
    if has_bond_durations and short_fact < short_target:
        short_status = "under_mild" if short_fact >= short_target - 1.0 else "under"
    else:
        short_status = "ok"
    # Корп. AA− — целевая доля 30%: недовес должен ломать «баланс» (nirvana), а не маскироваться статусом ok
    if has_bond_durations and corp_fact < corp_target:
        corp_status = "under_mild" if corp_fact >= corp_target - 1.0 else "under"
    else:
        corp_status = "ok"
    money_status = "under" if (clean_regime == "bear" and base >= SECTOR_MIN_BOND_RUB and money_fact < money_below) else "ok"
    fx_status = "under" if (base >= SECTOR_MIN_BOND_RUB and fx_fact < FX_LINE_BELOW_PCT) else "ok"
    if base >= SECTOR_MIN_BOND_RUB and gold_fact < GOLD_LINE_BELOW_PCT:
        gold_status = "under"
    elif base >= SECTOR_MIN_BOND_RUB and gold_fact < GOLD_BUY_BELOW_PCT:
        gold_status = "under_mild"
    else:
        gold_status = "ok"

    long_ofz_mod_dur: float | None = None
    if long_ofz_v > 0:
        md_num = 0.0
        md_den = 0.0
        for p, v in long_ofz_pairs:
            md = fees.modified_duration(_f(p.get("duration_days")), _f(p.get("ytm")))
            if md is not None and v > 0:
                md_num += md * v
                md_den += v
        if md_den > 0:
            long_ofz_mod_dur = md_num / md_den

    fx_bucket: dict[str, Any] = {
        "id": "fx",
        "name": "Валютные обл.",
        "fact": fx_fact,
        "target": fx_target,
        "target_text": f"{fx_target:.0f}%",
        "color": "#5FA8A0",
        "status": fx_status,
        "fx_bond_share": fx_bond_share,
    }

    stocks_bucket: dict[str, Any] = {
        "id": "stocks",
        "name": "Акции + EQMX",
        "fact": stocks_fact,
        "target": stocks_target,
        "target_text": "0%" if clean_regime == "bear" else "15%",
        "color": "#6F9FDB",
        "status": stocks_status,
    }
    if clean_regime == "bear":
        stocks_bucket["center_note"] = "bear: EQMX → 0%"
        stocks_bucket["tooltip_target"] = "в медвежьем цель 0% (EQMX → LQDT/короткие)"

    long_ofz_bucket: dict[str, Any] = {
        "id": "long_ofz",
        "name": "Длинные ОФЗ",
        "fact": long_ofz_fact,
        "target": ofz_target,
        "target_text": f"≤{ofz_target:.0f}%",
        "color": "#4E6E9E",
        "status": long_ofz_status,
    }
    rate_val = _f(key_rate)
    if rate_val is not None:
        tip = f"КС {rate_val:g}% → цель {ofz_target:.0f}% (<9%: 10%, 9–16%: 25%, >16%: 35%)"
        if long_ofz_mod_dur is not None:
            tip += f" · ModD {long_ofz_mod_dur:.1f} (порог ≤{LONG_OFZ_MAX_MOD_DUR:g})"
        long_ofz_bucket["tooltip_target"] = tip
    elif long_ofz_mod_dur is not None:
        long_ofz_bucket["tooltip_target"] = f"цель ≤{ofz_target:.0f}% · ModD {long_ofz_mod_dur:.1f} (порог ≤{LONG_OFZ_MAX_MOD_DUR:g})"

    short_bucket: dict[str, Any] = {
        "id": "short",
        "name": "Короткие / флоатеры",
        "fact": short_fact,
        "target": short_target,
        "target_text": f"≥{short_target:.0f}%",
        "color": "#A9A29B",
        "status": short_status,
    }
    if rate_val is not None:
        tip = f"КС {rate_val:g}% → цель {short_target:.0f}% (короткие <1 г. и флоатеры)"
        if has_ofz_other:
            tip += ", включая ОФЗ-ИН / прочие ОФЗ"
        short_bucket["tooltip_target"] = tip
    elif has_ofz_other:
        short_bucket["tooltip_target"] = f"цель ≥{short_target:.0f}% (включая ОФЗ-ИН / прочие ОФЗ)"

    money_bucket: dict[str, Any] = {
        "id": "money",
        "name": "Резерв LQDT",
        "fact": money_fact,
        "target": money_target,
        "target_text": f"{money_target:.0f}% (bear)" if clean_regime == "bear" else f"0–{LQDT_BULL_BUFFER_PCT:.0f}%",
        "color": "#7EB88A",
        "status": money_status,
    }
    money_bucket["tooltip_target"] = (
        f"в медвежьем резерв {money_target:.0f}% под вход в EQMX: сначала на БС, чтобы ИИС-3 работал под 0% НДФЛ в облигациях"
        if clean_regime == "bear"
        else f"в бычьем до {LQDT_BULL_BUFFER_PCT:.0f}% гибкий запас под идеи; при входе в EQMX используется целиком"
    )

    buckets: list[dict[str, Any]] = [
        stocks_bucket,
        long_ofz_bucket,
        {"id": "corp", "name": "Корп. AA−", "fact": corp_fact, "target": corp_target,
         "target_text": f"{corp_target:.0f}%", "color": "#C9A26B", "status": corp_status},
        short_bucket,
        money_bucket,
        fx_bucket,
        {"id": "gold", "name": "Золото", "fact": gold_fact, "target": gold_target,
         "target_text": f"{gold_target:.0f}%", "color": "#D3A957", "status": gold_status},
    ]

    # Подсветка на панели учитывает границы, суммарный показатель остаётся прежним.
    for bucket in buckets:
        gap = bucket["fact"] - bucket["target"]
        if bucket["id"] == "long_ofz":
            gap = max(0, gap)
        elif bucket["id"] == "short":
            gap = min(0, gap)
        elif bucket["id"] == "money" and clean_regime != "bear":
            gap = max(0, bucket["fact"] - LQDT_BULL_BUFFER_PCT)
        bucket["gap_pp"] = round(gap, 1)
    imbalance_pp = round(sum(abs(b["fact"] - b["target"]) for b in buckets) / 2.0, 1)
    priority = _priority_labels(
        clean_regime,
        active_share=stocks_fact,
        defensive_share=short_fact if has_bond_durations else None,
        defensive_target=short_target,
        money_share=money_fact,
        money_target=money_target,
        money_below=money_below,
        fx_share=fx_fact if base >= SECTOR_MIN_BOND_RUB else None,
        gold_share=gold_fact,
        base=base,
        title_case=True,
    )
    if clean_regime == "bear":
        priority_hint = "акции и длинные ОФЗ на стопе" if long_ofz_status == "over" else "акции на стопе"
    elif clean_regime == "bull":
        priority_hint = "длинные ОФЗ выше предела — не докупаем" if long_ofz_status == "over" else ""
    else:
        priority_hint = ""

    limits: list[str] = []
    issuer_text = _issuer_limit(portfolio, values, base, emitters, groups)
    if issuer_text:
        limits.append(issuer_text)
    limits.extend(_sector_limits(portfolio, values, emitters, sectors))
    below_aa_text = _below_aa_limit(portfolio, values, ratings, now)
    if below_aa_text:
        limits.append(below_aa_text)

    eqmx_sell = _bear_eqmx_sell_from_values(portfolio, values, clean_regime) if clean_regime == "bear" else None
    has_strict_equity = False
    if clean_regime in ("bear", "bull"):
        has_strict_equity = any(
            not is_bond(p) and not is_money_fund(p) and not is_gold(p) and not is_index_fund(p)
            and (_f(v) or 0.0) >= STRICT_EQUITY_MIN_SELL_RUB
            for p, v in zip(portfolio, values)
        )
    bear_needs_lqdt = (
        clean_regime == "bear"
        and base >= SECTOR_MIN_BOND_RUB
        and round(sum(v for p, v in zip(portfolio, values) if is_money_fund(p)) / base * 100, 1) < money_below
    )
    balanced = bool(
        all(b["status"] == "ok" for b in buckets)
        and not limits
        and eqmx_sell is None
        and not has_strict_equity
        and not bear_needs_lqdt
    )
    return {
        "buckets": buckets,
        "pie_base_rub": round(pie_base, 2),
        "imbalance_pp": imbalance_pp,
        "balanced": balanced,
        "regime": clean_regime,
        "priority": priority,
        "priority_hint": priority_hint,
        "limits": limits,
        "eqmx_sell": eqmx_sell,
    }


def _current_regime() -> str | None:
    try:
        import market_regime
        cur = market_regime.current()
        if cur and cur.get("regime") in ("bear", "bull"):
            return cur["regime"]
    except Exception:  # noqa: BLE001
        return None
    return None


def _current_reversal_watch() -> bool:
    try:
        import market_regime
        return bool(market_regime.is_reversal_watch())
    except Exception:  # noqa: BLE001
        return False


def _active_div_rally_map(today_iso: str | None = None) -> dict[str, str]:
    """Безопасно читает div_rally из БД и возвращает {SECID: sell_day} для активных позиций."""
    try:
        import calendar_utils as cu
        import db
        st = db.get_state("div_rally")
    except Exception:  # noqa: BLE001
        return {}
    if not isinstance(st, dict):
        return {}
    positions = st.get("positions")
    if not isinstance(positions, dict):
        return {}
    cutoff = today_iso or cu.today_msk().isoformat()
    out: dict[str, str] = {}
    for p in positions.values():
        if not isinstance(p, dict) or p.get("sold"):
            continue
        secid = str(p.get("secid") or "").strip().upper()
        sell_day = str(p.get("sell_day") or "").strip()[:10]
        if secid and len(sell_day) == 10 and sell_day >= cutoff:
            prev = out.get(secid)
            if prev is None or sell_day < prev:
                out[secid] = sell_day
    return out


def strict_equity_sells(
    portfolio: list[dict[str, Any]],
    value_fn: Callable[[dict[str, Any]], float],
    regime: str | None = None,
    active_div_rally: dict[str, str] | None = None,
    *,
    ldv_marks: dict[str, dict[str, Any]] | None = None,
    snapshot_pnl: dict[str, float] | None = None,
) -> list[dict[str, Any]]:
    """Твёрдый режим по акциям: ядро акций — только EQMX; в bear EQMX тоже к продаже.
    Учитывает защиту 3-летней ЛДВ: прибыльные отдельные акции с ≤ 6 мес. до ЛДВ не режет,
    а для EQMX в bear и бумаг без цены входа добавляет явное предупреждение."""
    if not portfolio:
        return []
    if regime is None:
        regime = _current_regime()
    if regime not in ("bear", "bull"):
        return []

    import calendar_utils as cu
    rally_map = {
        str(k).strip().upper(): str(v)
        for k, v in (active_div_rally or {}).items()
        if k and v
    }
    ldv_map = {
        str(k).strip().upper(): v
        for k, v in (ldv_marks or {}).items()
        if k and isinstance(v, dict)
    }
    out: list[dict[str, Any]] = []
    for p in portfolio:
        if is_bond(p) or is_money_fund(p) or is_gold(p):
            continue
        try:
            val = _f(value_fn(p))
        except Exception:  # noqa: BLE001
            val = None
        if val is None or val < STRICT_EQUITY_MIN_SELL_RUB:
            continue

        secid = (p.get("secid") or "").strip().upper()
        isin = p.get("isin") or secid or (INDEX_FUND if is_index_fund(p) else "")
        isin_u = str(isin).strip().upper()
        name = p.get("name") or secid or isin
        qty = _f(p.get("quantity"))
        quantity = round(qty, 4) if qty is not None and qty > 0 else None
        value_rub = round(val, 2)
        is_broker = (p.get("account_type") or "broker") == "broker"
        ldv_info = ((ldv_map.get(isin_u) if isin_u else None) or (ldv_map.get(secid) if secid else None)) if is_broker else None
        ldv_protected = bool(ldv_info and ldv_info.get("protected"))
        ldv_label = str(ldv_info.get("label") or "") if ldv_info else ""
        pnl = _pnl_for_position(snapshot_pnl, p) if is_broker else None

        if is_index_fund(p):
            if regime == "bear" and val >= INDEX_FUND_MIN_SELL_RUB:
                reason = "медвежий режим (P2): продать EQMX до бычьего режима"
                if ldv_protected and (pnl is None or pnl > 0):
                    reason += f" · ⚠️ {ldv_label or 'скоро ЛДВ'}: продажа сожжёт 3-летнюю ЛДВ"
                out.append({
                    "account_id": p.get("account_id"),
                    "account_type": p.get("account_type") or "broker",
                    "account_label": p.get("account_label") or "БС",
                    "isin": isin or INDEX_FUND,
                    "secid": INDEX_FUND,
                    "name": name or f"Фонд {INDEX_FUND}",
                    "quantity": quantity,
                    "value_rub": value_rub,
                    "reason": reason,
                    "replacement": "LQDT или защитные корзины",
                    "order": 50,
                    "kind": "regime_eqmx",
                })
            continue

        rally_day = rally_map.get(secid) if secid else None
        if not rally_day and ldv_protected and (pnl is None or pnl > 0):
            # Прибыль или неизвестная цена входа в ≤ 6 мес. до ЛДВ: добровольную продажу не показываем.
            # Убыток (pnl < 0) режем. Срочный выход div_rally ниже не блокируем.
            continue
        if rally_day:
            reason = f"дивидендное ралли: продать {cu.ddmm(rally_day)} до гэпа, обратно не брать"
            order = 52
            replacement = "LQDT / защитные корзины" if regime == "bear" else "EQMX"
        elif regime == "bear":
            reason = "медвежий режим · ядро акций только EQMX"
            order = 55
            replacement = "LQDT / GOLD / валютные облигации (в бычьем — в EQMX)"
        else:
            reason = "ядро акций — только EQMX (без налога на дивиденды и одиночного риска)"
            order = 55
            replacement = "EQMX"
        if rally_day and ldv_protected:
            reason += f" · ⚠️ {ldv_label or 'скоро ЛДВ'}: продажа сожжёт 3-летнюю ЛДВ"

        out.append({
            "account_id": p.get("account_id"),
            "account_type": p.get("account_type") or "broker",
            "account_label": p.get("account_label") or "БС",
            "isin": isin,
            "secid": secid,
            "name": name,
            "quantity": quantity,
            "value_rub": value_rub,
            "reason": reason,
            "replacement": replacement,
            "order": order,
            "kind": "strict_equity",
        })

    out.sort(key=lambda item: (item["order"], -item["value_rub"]))
    return out


def _lqdt_sell_row(
    p: dict[str, Any],
    val: float,
    sell_target: float,
    *,
    kind: str,
    order: int,
    reason: str,
    replacement: str,
    exact: bool = False,
) -> dict[str, Any] | None:
    """Формирует строку продажи паёв денежного фонда на нужную сумму (без дробления лота < 1 шт.).
    exact=True — жёсткий предел: не продавать больше sell_target (продажа ровно под запланированные покупки)."""
    secid = (p.get("secid") or "").strip().upper()
    isin = p.get("isin") or secid or LQDT_FUND
    name = p.get("name") or secid or isin
    qty_raw = _f(p.get("quantity"))
    if exact:
        # Округляем штуки вниз, чтобы сумма продажи не превысила потребность покупок.
        if qty_raw is not None and qty_raw > 0:
            unit_val = val / qty_raw
            max_int = math.floor(qty_raw)
            if max_int < 1 or unit_val <= 0:
                return None
            sell_qty_int = min(max_int, math.floor(sell_target / unit_val + 1e-9))
            if sell_qty_int < 1:
                return None
            sell_qty: int | float | None = sell_qty_int
            sell_val = sell_qty_int * unit_val
        else:
            sell_val = min(val, sell_target)
            sell_qty = None
    elif val - sell_target < INDEX_FUND_MIN_SELL_RUB:
        sell_val = val
        sell_qty = _clean_qty(qty_raw) if (qty_raw is not None and qty_raw > 0) else None
    elif qty_raw is not None and qty_raw > 0:
        unit_val = val / qty_raw
        max_int = math.floor(qty_raw)
        if max_int < 1 or unit_val <= 0:
            return None
        sell_qty_int = max(1, min(max_int, round(sell_target / unit_val)))
        sell_qty = sell_qty_int
        sell_val = sell_qty_int * unit_val
    else:
        sell_val = sell_target
        sell_qty = None
    if sell_val < INDEX_FUND_MIN_SELL_RUB:
        return None
    return {
        "account_id": p.get("account_id"),
        "account_type": p.get("account_type") or "broker",
        "account_label": p.get("account_label") or "БС",
        "kind": kind,
        "order": order,
        "isin": isin,
        "secid": secid or LQDT_FUND,
        "name": name,
        "quantity": sell_qty,
        "value_rub": round(sell_val, 2),
        "reason": reason,
        "replacement": replacement,
    }


def bull_lqdt_switch_sells(
    portfolio: list[dict[str, Any]],
    value_fn: Callable[[dict[str, Any]], float],
    cash_rub: float | None,
    short_value_rub: float | None = 0.0,
    *,
    report_age_days: int | None = 0,
    regime: str | None = None,
) -> list[dict[str, Any]]:
    """Обратный ход bear → bull: в бычьем режиме при недовесе акций предлагает переложить резерв LQDT в EQMX."""
    if not portfolio:
        return []
    if regime is None:
        regime = _current_regime()
    if regime != "bull":
        return []
    values = [value_fn(p) for p in portfolio]
    cash = _f(cash_rub)
    shorts = _f(short_value_rub)
    if (
        cash is None or cash < 0 or shorts is None
        or report_age_days is None or report_age_days > REPORT_MAX_AGE_DAYS
        or any((_f(v) or 0) <= 0 for v in values)
    ):
        return []
    base = sum(values) + cash - shorts
    if base <= 0:
        return []

    stocks_v = sum(v for p, v in zip(portfolio, values) if not is_bond(p) and not is_money_fund(p) and not is_gold(p))
    stocks_need = ACTIVE_TARGET_PCT / 100.0 * base - stocks_v
    if stocks_need < INDEX_FUND_MIN_SELL_RUB:
        return []

    remaining = stocks_need
    out: list[dict[str, Any]] = []
    money_pairs = [
        (p, _f(v) or 0.0) for p, v in zip(portfolio, values)
        if is_money_fund(p) and (_f(v) or 0.0) >= INDEX_FUND_MIN_SELL_RUB
    ]
    money_pairs.sort(key=lambda pair: -pair[1])
    for p, val in money_pairs:
        if remaining < INDEX_FUND_MIN_SELL_RUB:
            break
        secid = (p.get("secid") or "").strip().upper() or LQDT_FUND
        row = _lqdt_sell_row(
            p, val, remaining,
            kind="bull_lqdt_switch", order=51,
            reason=f"бычий режим: переложить резерв {secid} в {INDEX_FUND} до цели {ACTIVE_TARGET_PCT:.0f}%",
            replacement=f"{INDEX_FUND} (бычий режим)",
        )
        if not row:
            continue
        out.append(row)
        remaining -= row["value_rub"]
    return out


def _january_tax_due(day: date, db_path: Any = None) -> float | None:
    """Резерв налога на БС.
    Январь — прошлогодний отчёт (ключ year - 1); отчёт есть, а сумма не читается — None.
    Декабрь — известный tax_to_pay_rub этого года, как копилка; нет ключа или сумма неположительная — 0.
    Другие месяцы — 0. Ошибка чтения — None (бюджет БС недоступен). ИИС-3 в вызывающих функциях остаётся 0."""
    if day.month not in (1, 12):
        return 0.0
    try:
        import db
        report = db.get_state("tax_report", db_path=db_path)
        if day.month == 1:
            prior = (report or {}).get(str(day.year - 1)) or {}
            amount = _f(prior.get("tax_to_pay_rub"))
            if prior and amount is None:
                return None
            return max(0.0, amount or 0.0)
        current = report.get(str(day.year)) if isinstance(report, dict) else None
        if not isinstance(current, dict) or "tax_to_pay_rub" not in current:
            return 0.0
        amount = _f(current.get("tax_to_pay_rub"))
        if amount is None:
            return 0.0
        return max(0.0, amount)
    except Exception:  # noqa: BLE001
        return None


def _apply_broker_reserves(
    *,
    free_cash: float,
    lqdt_excess_gross: float,
    forced_sell_net: float = 0.0,
    fee_pct: float = 0.0,
    tax_due: float = 0.0,
    market_reserve_shortfall: float = 0.0,
    iis_funding_need: float = 0.0,
    piggybank_target_rub: float = 0.0,
    sellable_lqdt_for_piggy: float = 0.0,
    lqdt_pnl_rub: float | None = None,
    lqdt_value_rub: float | None = None,
    income_tax_rate: float | None = None,
) -> dict[str, float]:
    """Единый расчёт резервов БС и разделения денег на налог, рыночный резерв, перевод ИИС / копилку и покупки БС.
    Гарантирует:
      1) налог (январь — прошлый год, декабрь — известный налог этого года) удерживается раньше добора резерва LQDT, копилки и перевода (включая forced_sell);
      2) текущий взнос ИИС и декабрьская копилка следующего года взаимоисключающие (без двойного резерва);
      3) резерв ИИС вычитается из cash_avail_rub и lqdt_excess_*, непродаваемый хвост LQDT < 5 000 ₽ обнуляется;
      4) total_avail_rub == cash_avail_rub + forced_sell_net_rub + lqdt_excess_net_rub.
    Выручка продажи LQDT под налог и перевод ИИС уменьшается на fees.LQDT_SELL_SPREAD_RATE — тот же 0,05% вала, что в transfer_hint.
    Чистая сумма покупок БС по-прежнему только комиссия фонда и налог на прибыль пая."""
    gain_frac = 0.0
    if (
        lqdt_pnl_rub is not None and lqdt_value_rub is not None and income_tax_rate is not None
        and math.isfinite(lqdt_pnl_rub) and math.isfinite(lqdt_value_rub) and math.isfinite(income_tax_rate)
        and lqdt_pnl_rub > 0.0 and lqdt_value_rub > 0.0 and income_tax_rate > 0.0
    ):
        gain_frac = min(income_tax_rate, lqdt_pnl_rub / lqdt_value_rub * income_tax_rate)
    import fees
    divisor = 1.0 - fee_pct / 100.0 - gain_frac
    # Спред только у продажи под налог и перевод: бюджет покупок БС остаётся на комиссии и налоге пая.
    sale_divisor = divisor - fees.LQDT_SELL_SPREAD_RATE
    if sale_divisor <= 1e-12:
        sale_divisor = divisor if divisor > 1e-12 else 1.0
    lqdt_gross = max(0.0, float(lqdt_excess_gross))
    if lqdt_gross < EXCESS_LQDT_MIN_SELL_RUB:
        lqdt_gross = 0.0
    lqdt_net = lqdt_gross * divisor if divisor > 0 else lqdt_gross
    cash = max(0.0, float(free_cash))
    forced = max(0.0, float(forced_sell_net))

    # 1. Налог (кэш -> продаваемый избыток LQDT со спредом -> forced_sell).
    due = max(0.0, float(tax_due))
    tax_cash = min(cash, due)
    cash = max(0.0, cash - tax_cash)
    rem_tax = max(0.0, due - tax_cash)

    joint_tax_iis_gross = 0.0
    pre_tax_lqdt_gross = lqdt_gross
    sale_net = lqdt_gross * sale_divisor if sale_divisor > 0 else lqdt_gross
    tax_lqdt_net = min(sale_net, rem_tax)
    if tax_lqdt_net > 0:
        sale_net = max(0.0, sale_net - tax_lqdt_net)
        lqdt_gross = (sale_net / sale_divisor) if sale_divisor > 0 else sale_net
        if lqdt_gross < EXCESS_LQDT_MIN_SELL_RUB:
            if lqdt_gross > 1e-8:
                joint_tax_iis_gross = pre_tax_lqdt_gross
            lqdt_gross = 0.0
            lqdt_net = 0.0
        else:
            lqdt_net = lqdt_gross * divisor if divisor > 0 else lqdt_gross
    rem_tax = max(0.0, rem_tax - tax_lqdt_net)

    tax_forced = min(forced, rem_tax)
    forced = max(0.0, forced - tax_forced)
    rem_tax = max(0.0, rem_tax - tax_forced)

    tax_hold = round(tax_cash + tax_lqdt_net + tax_forced, 2)
    tax_shortfall = round(rem_tax, 2)

    # 2. Добор неснижаемого рыночного резерва LQDT из оставшихся рублей.
    res_need = min(max(0.0, float(market_reserve_shortfall)), cash)
    cash = max(0.0, cash - res_need)

    # 3. Резерв ИИС текущего года ИЛИ декабрьская копилка следующего года (никогда одновременно).
    need_cur = max(0.0, float(iis_funding_need))
    piggy_need = 0.0
    piggy_lqdt_protect = 0.0
    iis_cash = 0.0
    iis_lqdt_net = 0.0
    iis_lqdt_gross = 0.0
    iis_lqdt_pool_gross = lqdt_gross

    if need_cur > 0:
        iis_cash = min(cash, need_cur)
        cash = max(0.0, cash - iis_cash)
        rem_iis = max(0.0, need_cur - iis_cash)
        iis_sale_net = lqdt_gross * sale_divisor if sale_divisor > 0 else lqdt_gross
        iis_lqdt_net = min(iis_sale_net, rem_iis)
        if iis_lqdt_net > 0:
            if iis_lqdt_net >= iis_sale_net - 1e-9:
                iis_lqdt_gross = lqdt_gross
                lqdt_gross = 0.0
                lqdt_net = 0.0
            else:
                iis_lqdt_gross = (iis_lqdt_net / sale_divisor) if sale_divisor > 0 else iis_lqdt_net
                lqdt_gross = max(0.0, lqdt_gross - iis_lqdt_gross)
                if lqdt_gross < EXCESS_LQDT_MIN_SELL_RUB:
                    lqdt_gross = 0.0
                    lqdt_net = 0.0
                else:
                    lqdt_net = lqdt_gross * divisor if divisor > 0 else lqdt_gross
    elif piggybank_target_rub > 0:
        sellable_above_market = max(0.0, float(sellable_lqdt_for_piggy))
        piggy_lqdt_protect = min(sellable_above_market, float(piggybank_target_rub))
        piggy_cash_rem = max(0.0, float(piggybank_target_rub) - piggy_lqdt_protect)
        piggy_need = min(cash, piggy_cash_rem)
        cash = max(0.0, cash - piggy_need)
        if piggy_lqdt_protect > 0 and lqdt_gross > 0:
            lqdt_gross = max(0.0, lqdt_gross - piggy_lqdt_protect)
            if lqdt_gross < EXCESS_LQDT_MIN_SELL_RUB:
                lqdt_gross = 0.0
            lqdt_net = lqdt_gross * divisor if divisor > 0 else lqdt_gross
        iis_lqdt_pool_gross = lqdt_gross

    iis_reserved = round(iis_cash + iis_lqdt_net, 2)
    cash_avail = round(cash, 2)
    forced_avail = round(forced, 2)
    lqdt_gross_out = round(lqdt_gross, 2)
    lqdt_net_out = round(lqdt_net, 2)
    total_avail = round(cash_avail + forced_avail + lqdt_net_out, 2)
    return {
        "tax_due_rub": round(due, 2),
        "tax_hold_rub": tax_hold,
        "tax_hold_cash_rub": round(tax_cash, 2),
        "tax_shortfall_rub": tax_shortfall,
        "reserve_need_from_cash_rub": round(res_need, 2),
        "piggybank_need_rub": round(piggy_need, 2),
        "piggybank_lqdt_protect_rub": round(piggy_lqdt_protect, 2),
        "iis_reserved_rub": iis_reserved,
        "iis_cash_avail_rub": round(iis_cash, 2),
        "iis_lqdt_excess_gross_rub": round(iis_lqdt_gross, 2),
        "iis_lqdt_excess_net_rub": round(iis_lqdt_net, 2),
        "iis_lqdt_pool_gross_rub": round(iis_lqdt_pool_gross, 2),
        "joint_tax_iis_gross_rub": round(joint_tax_iis_gross, 2),
        "bs_cash_avail_rub": cash_avail,
        "cash_avail_rub": cash_avail,
        "forced_sell_net_rub": forced_avail,
        "lqdt_excess_gross_rub": lqdt_gross_out,
        "lqdt_excess_net_rub": lqdt_net_out,
        "total_avail_rub": total_avail,
    }


def _market_lqdt_state(
    per_acc_raw: list[dict[str, Any]],
    stocks_val: float,
    pie_base: float,
    *,
    regime: str | None,
    reversal_watch: bool = False,
) -> dict[str, Any]:
    """Единый расчёт неснижаемого рыночного резерва LQDT и порогов продажи по счетам (до копилки и перевода ИИС)."""
    clean_regime = regime if regime in ("bear", "bull") else None
    effective_reversal = clean_regime == "bear" and bool(reversal_watch)
    total_lqdt = sum(info["lqdt_val_rub"] for info in per_acc_raw)
    stocks_share_pct = round(stocks_val / pie_base * 100.0, 1) if pie_base > 0 else 0.0
    target_lqdt_total = money_target_pct(clean_regime, reversal_watch=effective_reversal) / 100.0 * pie_base
    lqdt_share_pct = round(total_lqdt / pie_base * 100.0, 1) if pie_base > 0 else 0.0
    below_pct = money_below_pct(clean_regime, reversal_watch=effective_reversal)
    needs_reserve = clean_regime == "bear" and pie_base >= SECTOR_MIN_BOND_RUB and lqdt_share_pct < below_pct

    rem_reserve = target_lqdt_total
    if clean_regime is None or effective_reversal:
        global_excess_rem = 0.0
    elif clean_regime == "bull" and stocks_share_pct >= ACTIVE_RANGE_PCT[0]:
        bull_buf_total = LQDT_BULL_BUFFER_PCT / 100.0 * pie_base
        global_excess_rem = max(0.0, total_lqdt - bull_buf_total)
    else:
        cushion = (LQDT_BEAR_BUFFER_PP / 100.0 * pie_base) if clean_regime == "bear" else 0.0
        global_excess_rem = max(0.0, total_lqdt - target_lqdt_total - cushion)
    global_shortfall_rem = (
        max(0.0, target_lqdt_total - total_lqdt) if needs_reserve else 0.0
    )

    r_targets: dict[str, float] = {}
    reserve_order = sorted(
        per_acc_raw,
        key=lambda info: (0 if info["account_type"] == "broker" else 1, info["account_id"]),
    )
    for info in reserve_order:
        aid = info["account_id"]
        if info["fresh"]:
            room = min(info["v_acc"], info["lqdt_val_rub"])
            r_targets[aid] = min(rem_reserve, room)
            rem_reserve = max(0.0, rem_reserve - r_targets[aid])
        else:
            r_targets[aid] = 0.0

    sell_floors: dict[str, float] = {}
    if clean_regime is None or effective_reversal:
        for info in per_acc_raw:
            sell_floors[info["account_id"]] = info["lqdt_val_rub"]
    elif clean_regime == "bear":
        buf_rem = LQDT_BEAR_BUFFER_PP / 100.0 * pie_base
        for info in reserve_order:
            aid = info["account_id"]
            base = r_targets.get(aid, 0.0)
            extra = min(buf_rem, max(0.0, info["v_acc"] - base)) if info["fresh"] else 0.0
            buf_rem -= extra
            sell_floors[aid] = base + extra
    elif stocks_share_pct >= ACTIVE_RANGE_PCT[0]:
        rem_bull_buf = LQDT_BULL_BUFFER_PCT / 100.0 * pie_base
        for info in reserve_order:
            aid = info["account_id"]
            if info["fresh"] and rem_bull_buf > 0:
                take_b = min(rem_bull_buf, info["v_acc"])
                sell_floors[aid] = take_b
                rem_bull_buf = max(0.0, rem_bull_buf - take_b)
            else:
                sell_floors[aid] = 0.0
    else:
        for info in per_acc_raw:
            sell_floors[info["account_id"]] = 0.0

    return {
        "clean_regime": clean_regime,
        "effective_reversal": effective_reversal,
        "target_lqdt_total": target_lqdt_total,
        "needs_reserve": needs_reserve,
        "global_excess_rem": global_excess_rem,
        "global_shortfall_rem": global_shortfall_rem,
        "r_targets": r_targets,
        "sell_floors": sell_floors,
        "reserve_order": reserve_order,
    }


def broker_piggybank_readiness(
    portfolio: list[dict[str, Any]],
    value_fn: Callable[[dict[str, Any]], Any],
    *,
    cash_rub: float = 0.0,
    regime: str | None = None,
    reversal_watch: bool = False,
) -> dict[str, float]:
    """Готовность БС к декабрьской копилке ИИС-3 на базе единого расчёта неснижаемого рыночного резерва LQDT."""
    free_cash = max(0.0, _f(cash_rub) or 0.0)
    by_type: dict[str, dict[str, float]] = {
        "broker": {"sec": 0.0, "lqdt": 0.0},
        "iis3": {"sec": 0.0, "lqdt": 0.0},
    }
    stocks_val = 0.0
    for p in portfolio:
        v = _f(value_fn(p)) or 0.0
        if v <= 0:
            continue
        acc_t = "iis3" if (p.get("account_type") or "broker") == "iis3" else "broker"
        by_type[acc_t]["sec"] += v
        if is_money_fund(p):
            by_type[acc_t]["lqdt"] += v
        elif not is_bond(p) and not is_gold(p):
            stocks_val += v

    lqdt_bs = by_type["broker"]["lqdt"]
    pie_base = by_type["broker"]["sec"] + by_type["iis3"]["sec"] + free_cash
    clean_regime = regime if regime in ("bear", "bull") else None
    if pie_base <= 0:
        return {
            "lqdt_bs_rub": round(lqdt_bs, 2),
            "lqdt_reserve_rub": 0.0,
            "lqdt_free_rub": round(lqdt_bs, 2),
            "reserve_need_from_cash_rub": 0.0,
            "cash_after_reserve_rub": round(free_cash, 2),
            "ready_rub": round(lqdt_bs + free_cash, 2),
        }

    per_acc_raw: list[dict[str, Any]] = [
        {
            "account_id": "__broker__",
            "account_type": "broker",
            "v_acc": by_type["broker"]["sec"] + free_cash,
            "lqdt_val_rub": lqdt_bs,
            "free_cash_rub": free_cash,
            "fresh": True,
        },
    ]
    if by_type["iis3"]["sec"] > 0:
        per_acc_raw.append({
            "account_id": "__iis3__",
            "account_type": "iis3",
            "v_acc": by_type["iis3"]["sec"],
            "lqdt_val_rub": by_type["iis3"]["lqdt"],
            "free_cash_rub": 0.0,
            "fresh": True,
        })
    mkt = _market_lqdt_state(
        per_acc_raw, stocks_val, pie_base, regime=clean_regime, reversal_watch=reversal_watch,
    )
    floor_bs = mkt["sell_floors"].get("__broker__", 0.0)
    res_need_bs = min(mkt["global_shortfall_rem"], free_cash)
    lqdt_reserve = min(lqdt_bs, floor_bs)
    lqdt_free = max(0.0, lqdt_bs - floor_bs)
    cash_after_res = max(0.0, free_cash - res_need_bs)
    return {
        "lqdt_bs_rub": round(lqdt_bs, 2),
        "lqdt_reserve_rub": round(lqdt_reserve, 2),
        "lqdt_free_rub": round(lqdt_free, 2),
        "reserve_need_from_cash_rub": round(res_need_bs, 2),
        "cash_after_reserve_rub": round(cash_after_res, 2),
        "ready_rub": round(lqdt_free + cash_after_res, 2),
    }


def _money_fund_pnl_pair(
    portfolio: list[dict[str, Any]],
    values: list[float],
    snapshot_pnl: dict[str, float] | None,
    *,
    account_id: str | None = None,
) -> tuple[float | None, float | None]:
    if not snapshot_pnl:
        return None, None
    pnl_sum = 0.0
    val_sum = 0.0
    found = False
    for p, v in zip(portfolio, values):
        if account_id is not None and p.get("account_id") != account_id:
            continue
        if not is_money_fund(p):
            continue
        pnl = _pnl_for_position(snapshot_pnl, p)
        if pnl is not None and math.isfinite(pnl) and pnl > 0.0:
            pnl_sum += pnl
            val_sum += max(0.0, float(v))
            found = True
    return (pnl_sum, val_sum) if found and val_sum > 0.0 else (None, None)


def rebalance_budget(
    portfolio: list[dict[str, Any]],
    values: list[float],
    cash_rub: float | None,
    short_value_rub: float | None = 0.0,
    *,
    regime: str | None = None,
    report_age_days: int | None = 0,
    today: date | None = None,
    reversal_watch: bool = False,
    account_type: str | None = None,
    snapshot_pnl: dict[str, float] | None = None,
) -> dict[str, float]:
    """Единый бюджет ребаланса от баланса портфеля (свободный кэш + избыточный LQDT сверх целевого резерва).
    Гарантирует отсутствие двойного счёта кэша и паёв LQDT и учитывает налог на одиночном БС
    (в январе — прошлый год, в декабре — известный налог этого года)."""
    zero = {
        "pie_base": 0.0,
        "target_lqdt_rub": 0.0,
        "lqdt_val_rub": 0.0,
        "reserve_need_from_cash_rub": 0.0,
        "cash_avail_rub": 0.0,
        "lqdt_excess_gross_rub": 0.0,
        "lqdt_excess_net_rub": 0.0,
        "lqdt_fee_pct": 0.0,
        "total_avail_rub": 0.0,
    }
    if not portfolio or len(portfolio) != len(values):
        return zero
    cash = _f(cash_rub)
    shorts = _f(short_value_rub)
    if (
        cash is None or cash < 0 or shorts is None
        or report_age_days is None or report_age_days > REPORT_MAX_AGE_DAYS
        or any((_f(v) or 0) <= 0 for v in values)
    ):
        return zero
    base = sum(values) + cash - shorts
    free_cash = max(0.0, cash - shorts)
    pie_base = sum(values) + free_cash
    if base <= 0 or pie_base <= 0:
        return zero

    lqdt_val = sum(v for p, v in zip(portfolio, values) if is_money_fund(p))
    stocks_val = sum(v for p, v in zip(portfolio, values) if not is_bond(p) and not is_money_fund(p) and not is_gold(p))
    stocks_share_pct = round(stocks_val / pie_base * 100.0, 1) if pie_base > 0 else 0.0
    clean_regime = regime if regime in ("bear", "bull") else None
    effective_reversal = clean_regime == "bear" and bool(reversal_watch)
    target_lqdt = money_target_pct(clean_regime, reversal_watch=effective_reversal) / 100.0 * pie_base
    lqdt_share_pct = round(lqdt_val / pie_base * 100.0, 1) if pie_base > 0 else 0.0
    below_pct = money_below_pct(clean_regime, reversal_watch=effective_reversal)
    needs_reserve = clean_regime == "bear" and base >= SECTOR_MIN_BOND_RUB and lqdt_share_pct < below_pct
    reserve_shortfall = max(0.0, target_lqdt - lqdt_val) if needs_reserve else 0.0

    # Гибкий буфер LQDT (пол резерва target_lqdt не трогаем — меняем только порог продажи излишка):
    # • при неизвестном режиме или развороте у SMA50 в bear не продаём LQDT;
    # • в bear держим 10% резерв под EQMX + 2% гибкий запас под идеи (продаём только сверх 12%);
    # • в bull при недовесе EQMX (<10%) доступен весь LQDT; когда EQMX в норме — оставляем 5% под идеи.
    if clean_regime is None or effective_reversal:
        sell_floor = lqdt_val
    elif clean_regime == "bear":
        sell_floor = (LQDT_BEAR_TARGET_PCT + LQDT_BEAR_BUFFER_PP) / 100.0 * pie_base
    elif stocks_share_pct < ACTIVE_RANGE_PCT[0]:
        sell_floor = 0.0
    else:
        sell_floor = LQDT_BULL_BUFFER_PCT / 100.0 * pie_base

    raw_excess = max(0.0, lqdt_val - sell_floor)
    lqdt_excess_gross = raw_excess if raw_excess >= EXCESS_LQDT_MIN_SELL_RUB else 0.0

    import calendar_utils as cu
    import fees

    fee_pct = float(fees.fund_side_fee_pct(today))
    day = today or cu.today_msk()
    inferred_type = account_type or (
        "iis3" if all((p.get("account_type") or "broker") == "iis3" for p in portfolio) else "broker"
    )
    tax_due = _january_tax_due(day) if inferred_type != "iis3" else 0.0
    if tax_due is None:
        return {**zero, "tax_unknown": True}
    lqdt_pnl, lqdt_pnl_val = (
        _money_fund_pnl_pair(portfolio, values, snapshot_pnl)
        if inferred_type != "iis3"
        else (None, None)
    )
    res = _apply_broker_reserves(
        free_cash=free_cash,
        lqdt_excess_gross=lqdt_excess_gross,
        fee_pct=fee_pct,
        tax_due=tax_due,
        market_reserve_shortfall=reserve_shortfall,
        lqdt_pnl_rub=lqdt_pnl,
        lqdt_value_rub=lqdt_pnl_val,
        income_tax_rate=fees.broker_income_rate(day) if lqdt_pnl is not None else None,
    )
    out: dict[str, float] = {
        "pie_base": round(pie_base, 2),
        "target_lqdt_rub": round(target_lqdt, 2),
        "lqdt_sell_floor_rub": round(sell_floor, 2),
        "lqdt_val_rub": round(lqdt_val, 2),
        "reserve_need_from_cash_rub": res["reserve_need_from_cash_rub"],
        "cash_avail_rub": res["cash_avail_rub"],
        "lqdt_excess_gross_rub": res["lqdt_excess_gross_rub"],
        "lqdt_excess_net_rub": res["lqdt_excess_net_rub"],
        "lqdt_fee_pct": fee_pct,
        "total_avail_rub": res["total_avail_rub"],
    }
    if tax_due > 0:
        out["tax_due_rub"] = res["tax_due_rub"]
        out["tax_hold_rub"] = res["tax_hold_rub"]
        out["tax_hold_cash_rub"] = res["tax_hold_cash_rub"]
        out["tax_shortfall_rub"] = res["tax_shortfall_rub"]
    return out


def _portfolio_account_id(p: dict[str, Any], acc_ids: set[str], primary_broker_id: str) -> str:
    raw = str(p.get("account_id") or "").strip()
    if raw and raw in acc_ids:
        return raw
    acc_type = str(p.get("account_type") or "").strip().lower()
    if acc_type == "broker" and primary_broker_id in acc_ids:
        return primary_broker_id
    return raw or primary_broker_id


def forced_equity_sell_proceeds_by_account(
    equity_sells: list[dict[str, Any]] | None,
    *,
    today: date | None = None,
) -> dict[str, float]:
    """Чистая ожидаемая выручка от обязательных продаж акций/не-EQMX фондов по счетам.
    Для биржевых фондов (EQMX, GOLD, LQDT, БПИФ/ETF) используем календарную ставку fees.fund_side_fee_pct(today)."""
    import db
    import fees

    stock_comm = fees.SIDE_FEE_PCT / 100.0
    fund_comm = fees.fund_side_fee_pct(today) / 100.0
    out: dict[str, float] = {}
    for row in equity_sells or ():
        acc_id = str(row.get("account_id") or "").strip() or db.DEFAULT_ACCOUNT_ID
        val = _f(row.get("value_rub")) or 0.0
        if val > 0:
            secid_u = str(row.get("secid") or "").upper()
            name_u = str(row.get("name") or "").upper()
            is_etf = secid_u in {"EQMX", "GOLD", "LQDT"} or "ПИФ" in name_u or "ETF" in name_u or "ФОНД" in name_u
            comm = fund_comm if is_etf else stock_comm
            out[acc_id] = round(out.get(acc_id, 0.0) + val * (1.0 - comm), 2)
    return out


def _global_bucket_volumes(
    portfolio: list[dict[str, Any]],
    values: list[float],
    cards: dict[str, dict[str, Any]] | None,
) -> tuple[dict[str, float], bool]:
    has_bond_durations = any(is_bond(p) and (_f(p.get("duration_days")) or 0) > 0 for p in portfolio)
    stocks_v = sum(v for p, v in zip(portfolio, values) if not is_bond(p) and not is_money_fund(p) and not is_gold(p))
    money_v = sum(v for p, v in zip(portfolio, values) if is_money_fund(p))
    gold_v = sum(v for p, v in zip(portfolio, values) if is_gold(p))
    fx_v, bond_total = fx_state(portfolio, values)
    long_ofz_v = (
        sum(v for p, v in zip(portfolio, values) if is_long_ofz_fixed(p, _card_for(p, cards)))
        if has_bond_durations else 0.0
    )
    short_v = _short_bucket_volume(portfolio, values, cards, True) if has_bond_durations else 0.0
    corp_v = _corp_bond_volume(portfolio, values, cards, has_bond_durations)
    return {
        "stocks": stocks_v,
        "long_ofz": long_ofz_v,
        "corp": corp_v,
        "short": short_v,
        "fx": fx_v,
        "gold": gold_v,
        "money": money_v,
    }, has_bond_durations


def account_rebalance_budgets(
    portfolio: list[dict[str, Any]],
    values: list[float],
    accounts_info: list[dict[str, Any]],
    *,
    regime: str | None = None,
    today: date | None = None,
    iis_piggybank_rub: float = 0.0,
    reversal_watch: bool = False,
    snapshot_pnl: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Раздельные бюджеты ребаланса счетов (B_bs и B_iis никогда не смешиваются):
    общий резерв R* = w_LQDT * V сначала садится на брокерский счёт (чтобы ИИС-3 оставался в безналоговых облигациях),
    остаток резерва — на ИИС-3. Избыток сверх R* продаётся на том счёте, где он лежит."""
    import fees

    fee_pct = float(fees.fund_side_fee_pct(today))
    ordered = sorted(
        [dict(a) for a in accounts_info if a.get("account_id")],
        key=lambda a: (0 if (a.get("account_type") or "broker") != "iis3" else 1, str(a.get("account_id"))),
    )
    empty = {"pie_base": 0.0, "target_lqdt_rub": 0.0, "lqdt_fee_pct": fee_pct, "accounts": {}, "ordered_ids": []}
    if not ordered or not portfolio or len(portfolio) != len(values) or any((_f(v) or 0) <= 0 for v in values):
        return empty

    acc_ids = {str(a["account_id"]) for a in ordered}
    primary_broker_id = next(
        (str(a["account_id"]) for a in ordered if (a.get("account_type") or "broker") == "broker"),
        str(ordered[0]["account_id"]),
    )
    sec_by_acc: dict[str, float] = {aid: 0.0 for aid in acc_ids}
    lqdt_by_acc: dict[str, float] = {aid: 0.0 for aid in acc_ids}
    for p, val in zip(portfolio, values):
        aid = _portfolio_account_id(p, acc_ids, primary_broker_id)
        sec_by_acc[aid] = sec_by_acc.get(aid, 0.0) + float(val)
        if is_money_fund(p):
            lqdt_by_acc[aid] = lqdt_by_acc.get(aid, 0.0) + float(val)

    per_acc_raw: list[dict[str, Any]] = []
    pie_base = 0.0
    total_lqdt = sum(lqdt_by_acc.values())
    for a in ordered:
        aid = str(a["account_id"])
        acc_type = "iis3" if a.get("account_type") == "iis3" else "broker"
        label = str(a.get("label") or ("ИИС-3" if acc_type == "iis3" else "БС"))
        raw_cash = _f(a.get("cash_rub"))
        raw_shorts = _f(a.get("short_value_rub")) if acc_type == "broker" else 0.0
        age = a.get("report_age_days")
        forced_net = max(0.0, _f(a.get("forced_sell_net_rub")) or 0.0)
        fresh = (
            raw_cash is not None and raw_cash >= 0
            and raw_shorts is not None and raw_shorts >= 0
            and age is not None and age <= REPORT_MAX_AGE_DAYS
        )
        free_cash = max(0.0, (raw_cash or 0.0) - (raw_shorts or 0.0)) if (raw_cash is not None and raw_shorts is not None) else 0.0
        v_acc = sec_by_acc.get(aid, 0.0) + free_cash
        pie_base += v_acc
        per_acc_raw.append({
            "account_id": aid,
            "account_type": acc_type,
            "label": label,
            "v_acc": v_acc,
            "sec_val_rub": sec_by_acc.get(aid, 0.0),
            "lqdt_val_rub": lqdt_by_acc.get(aid, 0.0),
            "free_cash_rub": free_cash,
            "forced_sell_net_rub": forced_net if fresh else 0.0,
            "fresh": fresh,
            "report_age_days": age,
        })

    if pie_base <= 0:
        return empty

    stocks_val = sum(v for p, v in zip(portfolio, values) if not is_bond(p) and not is_money_fund(p) and not is_gold(p))
    mkt = _market_lqdt_state(
        per_acc_raw, stocks_val, pie_base, regime=regime, reversal_watch=reversal_watch,
    )
    target_lqdt_total = mkt["target_lqdt_total"]
    needs_reserve = mkt["needs_reserve"]
    global_excess_rem = mkt["global_excess_rem"]
    global_shortfall_rem = mkt["global_shortfall_rem"]
    r_targets = mkt["r_targets"]
    sell_floors = dict(mkt["sell_floors"])

    import calendar_utils as cu
    day = today or cu.today_msk()

    brokers_raw = [info for info in per_acc_raw if info["account_type"] == "broker"]
    iis_raw = [info for info in per_acc_raw if info["account_type"] == "iis3"]
    single_broker_id = brokers_raw[0]["account_id"] if len(brokers_raw) == 1 else None
    has_iis_pair = single_broker_id is not None and len(iis_raw) >= 1

    iis_need_cur = 0.0
    if has_iis_pair:
        import iis_signals
        iis_need_cur = iis_signals.funding_need(day)
    # Текущий год ИИС не завершён -> копилка на следующий год не включается (без двойного резерва).
    eff_piggybank_rub = 0.0 if iis_need_cur > 0 else max(0.0, float(iis_piggybank_rub or 0.0))

    draft: list[dict[str, Any]] = []
    ordered_ids: list[str] = []
    for info in per_acc_raw:
        aid = info["account_id"]
        ordered_ids.append(aid)
        lqdt_a = info["lqdt_val_rub"]
        r_target_a = r_targets.get(aid, 0.0)
        market_floor_a = sell_floors.get(aid, r_target_a)
        sell_floor_a = market_floor_a
        if not info["fresh"]:
            draft.append({
                "account_id": aid,
                "account_type": info["account_type"],
                "label": info["label"],
                "fresh": False,
                "report_age_days": info["report_age_days"],
                "v_acc_rub": round(info["v_acc"], 2),
                "sec_val_rub": round(info["sec_val_rub"], 2),
                "target_lqdt_rub": round(r_target_a, 2),
                "lqdt_sell_floor_rub": round(sell_floor_a, 2),
                "lqdt_val_rub": round(lqdt_a, 2),
                "free_cash_rub": round(info["free_cash_rub"], 2),
                "reserve_need_from_cash_rub": 0.0,
                "piggybank_need_rub": 0.0,
                "cash_avail_rub": 0.0,
                "forced_sell_net_rub": 0.0,
                "lqdt_excess_gross_rub": 0.0,
                "lqdt_excess_net_rub": 0.0,
                "total_avail_rub": 0.0,
            })
            continue

        raw_above_market = max(0.0, lqdt_a - market_floor_a)
        take_excess = min(raw_above_market, global_excess_rem)
        global_excess_rem = max(0.0, global_excess_rem - take_excess)

        is_single_broker = aid == single_broker_id
        tax_due_a = _january_tax_due(day) if is_single_broker else 0.0
        if tax_due_a is None:
            draft.append({
                "account_id": aid, "account_type": info["account_type"], "label": info["label"],
                "fresh": False, "tax_unknown": True, "report_age_days": info["report_age_days"],
                "v_acc_rub": round(info["v_acc"], 2), "sec_val_rub": round(info["sec_val_rub"], 2),
                "target_lqdt_rub": round(r_target_a, 2), "lqdt_sell_floor_rub": round(sell_floor_a, 2),
                "lqdt_val_rub": round(lqdt_a, 2), "free_cash_rub": round(info["free_cash_rub"], 2),
                "reserve_need_from_cash_rub": 0.0, "piggybank_need_rub": 0.0, "cash_avail_rub": 0.0,
                "forced_sell_net_rub": 0.0, "lqdt_excess_gross_rub": 0.0,
                "lqdt_excess_net_rub": 0.0, "total_avail_rub": 0.0,
            })
            continue
        iis_need_a = iis_need_cur if (is_single_broker and has_iis_pair) else 0.0
        piggy_target_a = eff_piggybank_rub if info["account_type"] == "broker" else 0.0

        lqdt_pnl_a, lqdt_pnl_val_a = (
            _money_fund_pnl_pair(portfolio, values, snapshot_pnl, account_id=aid)
            if info["account_type"] == "broker"
            else (None, None)
        )
        res = _apply_broker_reserves(
            free_cash=info["free_cash_rub"],
            lqdt_excess_gross=take_excess,
            forced_sell_net=info["forced_sell_net_rub"],
            fee_pct=fee_pct,
            tax_due=tax_due_a,
            market_reserve_shortfall=global_shortfall_rem,
            iis_funding_need=iis_need_a,
            piggybank_target_rub=piggy_target_a,
            sellable_lqdt_for_piggy=raw_above_market,
            lqdt_pnl_rub=lqdt_pnl_a,
            lqdt_value_rub=lqdt_pnl_val_a,
            income_tax_rate=fees.broker_income_rate(day) if lqdt_pnl_a is not None else None,
        )
        global_shortfall_rem = max(0.0, global_shortfall_rem - res["reserve_need_from_cash_rub"])
        if res["piggybank_lqdt_protect_rub"] > 0:
            sell_floor_a = min(lqdt_a, market_floor_a + res["piggybank_lqdt_protect_rub"])
            eff_piggybank_rub = max(0.0, eff_piggybank_rub - res["piggybank_lqdt_protect_rub"] - res["piggybank_need_rub"])
        elif res["piggybank_need_rub"] > 0:
            eff_piggybank_rub = max(0.0, eff_piggybank_rub - res["piggybank_need_rub"])

        row: dict[str, Any] = {
            "account_id": aid,
            "account_type": info["account_type"],
            "label": info["label"],
            "fresh": True,
            "report_age_days": info["report_age_days"],
            "v_acc_rub": round(info["v_acc"], 2),
            "sec_val_rub": round(info["sec_val_rub"], 2),
            "target_lqdt_rub": round(r_target_a, 2),
            "lqdt_sell_floor_rub": round(sell_floor_a, 2),
            "lqdt_val_rub": round(lqdt_a, 2),
            "free_cash_rub": round(info["free_cash_rub"], 2),
            "reserve_need_from_cash_rub": res["reserve_need_from_cash_rub"],
            "piggybank_need_rub": res["piggybank_need_rub"],
            "cash_avail_rub": res["cash_avail_rub"],
            "forced_sell_net_rub": res["forced_sell_net_rub"],
            "lqdt_excess_gross_rub": res["lqdt_excess_gross_rub"],
            "lqdt_excess_net_rub": res["lqdt_excess_net_rub"],
            "total_avail_rub": res["total_avail_rub"],
        }
        if is_single_broker:
            row["bs_cash_avail_rub"] = res["bs_cash_avail_rub"]
            row["iis_cash_avail_rub"] = res["iis_cash_avail_rub"]
            row["iis_lqdt_excess_gross_rub"] = res["iis_lqdt_excess_gross_rub"]
            row["iis_lqdt_excess_net_rub"] = res["iis_lqdt_excess_net_rub"]
            row["iis_lqdt_pool_gross_rub"] = res["iis_lqdt_pool_gross_rub"]
        if tax_due_a > 0:
            row["joint_tax_iis_gross_rub"] = res["joint_tax_iis_gross_rub"]
            row["tax_due_rub"] = res["tax_due_rub"]
            row["tax_hold_rub"] = res["tax_hold_rub"]
            row["tax_hold_cash_rub"] = res["tax_hold_cash_rub"]
            row["tax_shortfall_rub"] = res["tax_shortfall_rub"]
        if res["iis_reserved_rub"] > 0:
            row["iis_reserved_rub"] = res["iis_reserved_rub"]
        draft.append(row)

    out_accounts = {row["account_id"]: row for row in draft}

    return {
        "pie_base": round(pie_base, 2),
        "target_lqdt_rub": round(target_lqdt_total, 2),
        "lqdt_fee_pct": fee_pct,
        "needs_reserve": needs_reserve,
        "accounts": out_accounts,
        "ordered_ids": ordered_ids,
    }


def allocate_buckets_asset_location(
    portfolio: list[dict[str, Any]],
    values: list[float],
    account_budgets: dict[str, Any],
    *,
    regime: str | None = None,
    key_rate: float | None = None,
    cards: dict[str, dict[str, Any]] | None = None,
    prev_band: str | None = None,
    step_rub: float = 5_000.0,
    reversal_watch: bool = False,
) -> dict[str, Any]:
    """Пошаговое распределение 7 корзин от общего V = V_bs + V_iis с раздельными бюджетами счетов.
    Сначала корп/короткие/валюта забирают бюджет ИИС. Затем остаток — пара (счёт, корзина)
    с max(score_k + λ · Δtax_{a,k})."""
    pie_base = float(account_budgets.get("pie_base") or 0.0)
    accounts = account_budgets.get("accounts") or {}
    ordered_ids = list(account_budgets.get("ordered_ids") or accounts.keys())
    empty = {
        "allocations": {aid: {} for aid in ordered_ids},
        "fund_allocations": {aid: {} for aid in ordered_ids},
        "bond_budgets": {aid: 0.0 for aid in ordered_ids},
        "remaining_gaps": {},
        "initial_gaps": {},
        "actionable_buckets": [],
    }
    if pie_base <= 0 or not ordered_ids or not portfolio or len(portfolio) != len(values):
        return empty

    # Неизвестный режим ≠ bull: EQMX не резервируем (как в target_buy_suggestions), иначе бюджет «съедается» без строки покупки
    clean_regime = regime if regime in ("bear", "bull") else None
    weights = BUCKET_PRIORITY[clean_regime or "bull"]
    vols, has_bond_durations = _global_bucket_volumes(portfolio, values, cards)
    ofz_t = long_ofz_target_pct(key_rate, prev_band=prev_band)
    short_t = short_target_pct(clean_regime, key_rate, prev_band=prev_band, reversal_watch=reversal_watch)
    stocks_t = 0.0 if clean_regime == "bear" else ACTIVE_TARGET_PCT

    stocks_share = round(vols["stocks"] / pie_base * 100.0, 1) if pie_base > 0 else 0.0
    gold_share = round(vols["gold"] / pie_base * 100.0, 1) if pie_base > 0 else 0.0

    initial_gaps: dict[str, float] = {
        "stocks": max(0.0, stocks_t / 100.0 * pie_base - vols["stocks"]) if (clean_regime == "bull" and stocks_share < ACTIVE_RANGE_PCT[0]) else 0.0,
        "fx": max(0.0, FX_TARGET_PCT / 100.0 * pie_base - vols["fx"]),
        "gold": max(0.0, GOLD_TARGET_PCT / 100.0 * pie_base - vols["gold"]) if (pie_base >= SECTOR_MIN_BOND_RUB and gold_share < GOLD_BUY_BELOW_PCT) else 0.0,
    }
    if has_bond_durations:
        initial_gaps.update({
            "long_ofz": max(0.0, ofz_t / 100.0 * pie_base - vols["long_ofz"]),
            "corp": max(0.0, CORP_TARGET_PCT / 100.0 * pie_base - vols["corp"]),
            "short": max(0.0, short_t / 100.0 * pie_base - vols["short"]),
        })

    gaps = {k: v for k, v in initial_gaps.items() if v >= (1 if k in ("short", "corp") else 1_000)}
    alloc: dict[str, dict[str, float]] = {aid: {} for aid in ordered_ids}
    fund_alloc: dict[str, dict[str, float]] = {aid: {} for aid in ordered_ids}
    for aid in ordered_ids:
        res_need = float((accounts[aid] or {}).get("reserve_need_from_cash_rub") or 0.0)
        if res_need > 0:
            fund_alloc[aid]["money"] = round(res_need, 2)

    rem_budget: dict[str, float] = {
        aid: float((accounts[aid] or {}).get("total_avail_rub") or 0.0)
        for aid in ordered_ids
    }
    lot_step = max(1_000.0, float(step_rub or 5_000.0))

    def _take(aid: str, bid: str) -> bool:
        chunk = math.floor(min(lot_step, rem_budget[aid], gaps[bid]) * 100.0 + 1e-9) / 100.0
        if chunk <= 0:
            return False
        rem_budget[aid] = round(rem_budget[aid] - chunk, 2)
        gaps[bid] = max(0.0, gaps[bid] - chunk)
        alloc[aid][bid] = round(alloc[aid].get(bid, 0.0) + chunk, 2)
        if bid in ("stocks", "gold"):
            fund_alloc[aid][bid] = round(fund_alloc[aid].get(bid, 0.0) + chunk, 2)
        return True

    iis_ids = [
        aid for aid in ordered_ids
        if (accounts[aid] or {}).get("account_type") == "iis3"
    ]
    has_broker = any((accounts[aid] or {}).get("account_type") == "broker" for aid in ordered_ids)
    # Фаза 1а: в бычьем режиме EQMX приоритетно забирает бюджет ИИС (резерв LQDT держали там под вход в акции).
    while clean_regime == "bull" and iis_ids and gaps.get("stocks", 0.0) >= INDEX_FUND_MIN_RUB:
        picked_stocks = False
        for aid in iis_ids:
            if rem_budget.get(aid, 0.0) < INDEX_FUND_MIN_RUB or gaps.get("stocks", 0.0) < INDEX_FUND_MIN_RUB:
                continue
            if _take(aid, "stocks"):
                picked_stocks = True
                break
        if not picked_stocks:
            break

    # Фаза 1б: пока на ИИС есть бюджет, корп/короткие/валюта не уходят на брокерский счёт.
    while iis_ids:
        best_score = -1.0
        best_pair: tuple[str, str] | None = None
        for aid in iis_ids:
            if rem_budget.get(aid, 0.0) < 1_000.0:
                continue
            for bid in IIS_FIRST_BUCKETS:
                gap_rub = gaps.get(bid, 0.0)
                # Меньше минимальной позиции подбор всё равно не возьмёт — не занимаем дырку крошками.
                if rem_budget.get(aid, 0.0) < INDEX_FUND_MIN_RUB or gap_rub < INDEX_FUND_MIN_RUB:
                    continue
                prio = weights.get(bid, 0.0)
                if prio <= 0:
                    continue
                score = (gap_rub / pie_base) * prio
                if score > best_score:
                    best_score = score
                    best_pair = (aid, bid)
        if best_pair is None:
            break
        if not _take(*best_pair):
            break

    while True:
        best_score = -1.0
        best_pair = None
        for aid in ordered_ids:
            if rem_budget.get(aid, 0.0) < 1_000.0:
                continue
            acc_type = (accounts[aid] or {}).get("account_type") or "broker"
            for bid, gap_rub in gaps.items():
                if gap_rub < 1_000.0:
                    continue
                prio = weights.get(bid, 0.0)
                if prio <= 0:
                    continue
                if (
                    acc_type == "iis3"
                    and bid in IIS_FIRST_BUCKETS
                    and rem_budget.get(aid, 0.0) < INDEX_FUND_MIN_RUB
                ):
                    continue
                # ОФЗ и золото — на брокерский счёт. Не занимаем ими бюджет ИИС.
                if acc_type == "iis3" and bid in BROKER_ONLY_BUCKETS and has_broker:
                    continue
                # Открытие новой корзины на счёте требует >= 5 000 ₽; добор < 5 000 ₽ допустим только в уже открытую корзину.
                if alloc[aid].get(bid, 0.0) < INDEX_FUND_MIN_RUB:
                    if rem_budget.get(aid, 0.0) < INDEX_FUND_MIN_RUB or gap_rub < INDEX_FUND_MIN_RUB:
                        continue
                bonus = ASSET_LOCATION_BONUS.get((acc_type, bid), 0.0)
                score = (gap_rub / pie_base) * prio + ASSET_LOCATION_LAMBDA * bonus
                if score > best_score:
                    best_score = score
                    best_pair = (aid, bid)
        if best_pair is None:
            break
        if not _take(*best_pair):
            break

    # На ИИС-3 живые рубли/купоны (от одного лота) не ждут накопления до 5 000 ₽:
    # докладываем остаток кэша в лучшую допустимую облигационную корзину (без продажи LQDT).
    iis_small_buckets = ("corp", "short") if has_broker else ("corp", "short", "long_ofz")
    for aid in iis_ids:
        acc_info = accounts[aid] or {}
        live_cash = float(acc_info.get("cash_avail_rub") or 0.0) + float(acc_info.get("forced_sell_net_rub") or 0.0)
        spent_so_far = sum(alloc[aid].values())
        live_rem = min(rem_budget.get(aid, 0.0), max(0.0, live_cash - spent_so_far))
        live_rem = math.floor(live_rem * 100.0 + 1e-9) / 100.0
        while live_rem >= 1.0 and has_bond_durations:
            best_bid = None
            best_score = -1.0
            for bid in iis_small_buckets:
                gap_rub = gaps.get(bid, 0.0)
                prio = weights.get(bid, 0.0)
                if gap_rub < 1.0 or prio <= 0:
                    continue
                score = (gap_rub / pie_base) * prio + ASSET_LOCATION_LAMBDA * ASSET_LOCATION_BONUS.get(("iis3", bid), 0.0)
                if score > best_score:
                    best_score = score
                    best_bid = bid
            if best_bid is None:
                break
            take = math.floor(min(live_rem, gaps[best_bid]) * 100.0 + 1e-9) / 100.0
            if take < 1.0:
                break
            rem_budget[aid] = round(rem_budget[aid] - take, 2)
            gaps[best_bid] = max(0.0, gaps[best_bid] - take)
            alloc[aid][best_bid] = round(alloc[aid].get(best_bid, 0.0) + take, 2)
            live_rem = round(live_rem - take, 2)
        if not has_bond_durations and live_rem >= 1.0:
            fallback_bid = "corp"
            rem_budget[aid] = round(rem_budget[aid] - live_rem, 2)
            if fallback_bid in gaps:
                gaps[fallback_bid] = max(0.0, gaps[fallback_bid] - live_rem)
            alloc[aid][fallback_bid] = round(alloc[aid].get(fallback_bid, 0.0) + live_rem, 2)

    bond_budgets = {
        aid: round(sum(alloc[aid].get(b, 0.0) for b in ("long_ofz", "corp", "short", "fx")), 2)
        for aid in ordered_ids
    }
    return {
        "allocations": alloc,
        "fund_allocations": fund_alloc,
        "bond_budgets": bond_budgets,
        "remaining_gaps": {k: round(v, 2) for k, v in gaps.items()},
        "initial_gaps": {k: round(v, 2) for k, v in initial_gaps.items()},
        "actionable_buckets": sorted((k for k, v in initial_gaps.items() if v >= 1_000.0), key=lambda k: -initial_gaps[k]),
    }


def ranked_bucket_gaps(
    portfolio: list[dict[str, Any]],
    values: list[float],
    cash_rub: float | None,
    short_value_rub: float | None = 0.0,
    *,
    regime: str | None = None,
    key_rate: float | None = None,
    cards: dict[str, dict[str, Any]] | None = None,
    prev_band: str | None = None,
    report_age_days: int | None = 0,
    reversal_watch: bool = False,
) -> list[dict[str, Any]]:
    """Гибридный рейтинг недовешенных корзин: score = (недовес / портфель) × приоритет_корзины(режим)."""
    if not portfolio or len(portfolio) != len(values):
        return []
    cash = _f(cash_rub)
    shorts = _f(short_value_rub)
    if (
        cash is None or cash < 0 or shorts is None
        or report_age_days is None or report_age_days > REPORT_MAX_AGE_DAYS
        or any((_f(v) or 0) <= 0 for v in values)
    ):
        return []
    free_cash = max(0.0, cash - shorts)
    pie_base = sum(values) + free_cash
    if pie_base <= 0:
        return []

    # Как в allocate: неизвестный режим ≠ bull — gap акций не раздувает underweight подбора
    clean_regime = regime if regime in ("bear", "bull") else None
    weights = BUCKET_PRIORITY[clean_regime or "bull"]
    has_bond_durations = any(is_bond(p) and (_f(p.get("duration_days")) or 0) > 0 for p in portfolio)

    stocks_v = sum(v for p, v in zip(portfolio, values) if not is_bond(p) and not is_money_fund(p) and not is_gold(p))
    long_ofz_v = (
        sum(v for p, v in zip(portfolio, values) if is_long_ofz_fixed(p, _card_for(p, cards)))
        if has_bond_durations else 0.0
    )
    fx_v, bond_total = fx_state(portfolio, values)
    short_v = _short_bucket_volume(portfolio, values, cards, True) if has_bond_durations else 0.0
    corp_v = _corp_bond_volume(portfolio, values, cards, has_bond_durations)
    gold_v = sum(v for p, v in zip(portfolio, values) if is_gold(p))

    ofz_t = long_ofz_target_pct(key_rate, prev_band=prev_band)
    short_t = short_target_pct(clean_regime, key_rate, prev_band=prev_band, reversal_watch=reversal_watch)
    stocks_t = ACTIVE_TARGET_PCT if clean_regime == "bull" else 0.0

    candidates: list[tuple[str, float, float]] = [
        ("stocks", stocks_t, stocks_v),
        ("fx", FX_TARGET_PCT, fx_v),
        ("gold", GOLD_TARGET_PCT, gold_v),
    ]
    if has_bond_durations:
        candidates.extend([
            ("long_ofz", ofz_t, long_ofz_v),
            ("corp", CORP_TARGET_PCT, corp_v),
            ("short", short_t, short_v),
        ])

    ranked: list[dict[str, Any]] = []
    for bid, target_pct, fact_v in candidates:
        prio = weights.get(bid)
        if not prio or target_pct <= 0:
            continue
        gap_rub = target_pct / 100.0 * pie_base - fact_v
        if gap_rub < 1_000.0:
            continue
        gap_pct = gap_rub / pie_base * 100.0
        score = (gap_rub / pie_base) * prio
        ranked.append({
            "id": bid,
            "name": _BUCKET_LABELS[bid],
            "gap_rub": round(gap_rub, 2),
            "gap_pct": round(gap_pct, 2),
            "priority": prio,
            "score": round(score, 6),
        })
    ranked.sort(key=lambda r: (-r["score"], -r["gap_rub"], r["id"]))
    return ranked


def excess_lqdt_funding_sells(
    portfolio: list[dict[str, Any]],
    value_fn: Callable[[dict[str, Any]], float],
    cash_rub: float | None,
    short_value_rub: float | None = 0.0,
    *,
    report_age_days: int | None = 0,
    regime: str | None = None,
    key_rate: float | None = None,
    cards: dict[str, dict[str, Any]] | None = None,
    prev_band: str | None = None,
    today: date | None = None,
    accounts_info: list[dict[str, Any]] | None = None,
    planned_buys_by_account: dict[str, float] | None = None,
    planned_buy_total_rub: float | None = None,
    budgets_override: dict[str, Any] | None = None,
    reversal_watch: bool = False,
) -> list[dict[str, Any]]:
    """Единая строка продажи избыточного LQDT в «Продать».
    В bear резерв 10% сначала на БС, остаток на ИИС; продаём только сверх него (на развороте SMA50 — пауза).
    В bull 5% буфер при EQMX в норме и 0% при входе в EQMX.
    Если передан planned_buys_by_account / planned_buy_total_rub — жёсткий инвариант:
    продажу LQDT показываем ТОЛЬКО под реальные покупки того же счёта и ровно на недостающую сумму."""
    if not portfolio:
        return []
    if regime is None:
        regime = _current_regime()
    if regime not in ("bear", "bull"):
        return []
    effective_reversal = regime == "bear" and bool(reversal_watch)
    values = [value_fn(p) for p in portfolio]
    if accounts_info is not None:
        budgets = budgets_override if budgets_override is not None else account_rebalance_budgets(
            portfolio, values, accounts_info, regime=regime, today=today,
            reversal_watch=effective_reversal,
        )
        alloc = allocate_buckets_asset_location(
            portfolio, values, budgets, regime=regime, key_rate=key_rate, cards=cards, prev_band=prev_band,
            reversal_watch=effective_reversal,
        )
        fee_pct = float(budgets.get("lqdt_fee_pct") or 0.0)
        fee_tail = f" (комиссия ~{fee_pct:g}%)" if fee_pct > 0 else ""
        acc_map = budgets.get("accounts") or {}
        if not acc_map:
            return []
        acc_ids = set(acc_map.keys())
        primary_broker_id = next(
            (aid for aid, inf in acc_map.items() if inf.get("account_type") == "broker"),
            next(iter(acc_map)),
        )
        out: list[dict[str, Any]] = []
        for aid in budgets.get("ordered_ids") or []:
            info = acc_map[aid]
            if not info.get("fresh"):
                continue
            lqdt_excess_gross = float(info.get("lqdt_excess_gross_rub") or 0.0)
            if lqdt_excess_gross < EXCESS_LQDT_MIN_SELL_RUB:
                continue
            acc_alloc = (alloc.get("allocations") or {}).get(aid) or {}
            spent = sum(float(v) for v in acc_alloc.values())
            cash_cover = float(info.get("cash_avail_rub") or 0.0) + float(info.get("forced_sell_net_rub") or 0.0)
            divisor = 1.0 - fee_pct / 100.0
            if planned_buys_by_account is not None:
                planned_rub = float(planned_buys_by_account.get(aid) or 0.0)
                if planned_rub < INDEX_FUND_MIN_SELL_RUB:
                    continue
                need_from_lqdt_net = max(0.0, planned_rub - cash_cover)
                min_sell = INDEX_FUND_MIN_SELL_RUB
            else:
                need_from_lqdt_net = max(0.0, spent - cash_cover)
                min_sell = EXCESS_LQDT_MIN_SELL_RUB
            sell_target = min(lqdt_excess_gross, need_from_lqdt_net / divisor if divisor > 0 else need_from_lqdt_net)
            if sell_target < min_sell:
                continue
            top_bids = sorted((k for k, v in acc_alloc.items() if v >= 1_000.0), key=lambda k: -acc_alloc[k])
            top_names = [_BUCKET_LABELS[k] for k in top_bids[:2] if k in _BUCKET_LABELS]
            replacement_text = " и ".join(top_names) if top_names else "покупки по плану"
            if regime == "bull" and acc_alloc.get("stocks", 0.0) >= 1_000.0:
                kind = "bull_lqdt_switch"
                order = 51
                if len(top_bids) == 1 or sell_target <= acc_alloc.get("stocks", 0.0) + 1_000.0:
                    reason = f"бычий режим: переложить резерв LQDT в {INDEX_FUND} до цели {ACTIVE_TARGET_PCT:.0f}%{fee_tail}"
                else:
                    reason = f"бычий режим: переложить LQDT в {replacement_text}{fee_tail}"
            else:
                kind = "excess_lqdt_funding"
                order = 53
                reason = f"избыток LQDT сверх резерва: пополнить {replacement_text}{fee_tail}"
            money_pairs = [
                (p, _f(v) or 0.0) for p, v in zip(portfolio, values)
                if is_money_fund(p)
                and _portfolio_account_id(p, acc_ids, primary_broker_id) == aid
                and (_f(v) or 0.0) >= INDEX_FUND_MIN_SELL_RUB
            ]
            money_pairs.sort(key=lambda pair: -pair[1])
            remaining = sell_target
            for p, val in money_pairs:
                if remaining < INDEX_FUND_MIN_SELL_RUB:
                    break
                row = _lqdt_sell_row(
                    p, val, remaining, kind=kind, order=order, reason=reason,
                    replacement=replacement_text, exact=planned_buys_by_account is not None,
                )
                if not row:
                    continue
                row["account_id"] = aid
                row["account_type"] = info.get("account_type") or "broker"
                out.append(row)
                remaining -= row["value_rub"]
        return out

    budget = rebalance_budget(
        portfolio, values, cash_rub, short_value_rub,
        regime=regime, report_age_days=report_age_days, today=today,
        reversal_watch=effective_reversal,
    )
    lqdt_excess = budget["lqdt_excess_gross_rub"]
    if lqdt_excess < EXCESS_LQDT_MIN_SELL_RUB:
        return []

    gaps = ranked_bucket_gaps(
        portfolio, values, cash_rub, short_value_rub,
        regime=regime, key_rate=key_rate, cards=cards, prev_band=prev_band,
        report_age_days=report_age_days,
        reversal_watch=effective_reversal,
    )
    pie_base = budget["pie_base"]
    stocks_v = sum(v for p, v in zip(portfolio, values) if not is_bond(p) and not is_money_fund(p) and not is_gold(p))
    gold_v = sum(v for p, v in zip(portfolio, values) if is_gold(p))
    stocks_share = round(stocks_v / pie_base * 100.0, 1) if pie_base > 0 else 0.0
    gold_share = round(gold_v / pie_base * 100.0, 1) if pie_base > 0 else 0.0
    # В bull фонды EQMX/GOLD покупаются верхним блоком только ниже допусков (< 10% и < 3%);
    # внутри допуска (10–15% и 3–5%) bond_picker направляет деньги в недовешенные облигации — синхронизируем текст.
    actionable_gaps = [
        g for g in gaps
        if not (g["id"] == "stocks" and (regime != "bull" or stocks_share >= ACTIVE_RANGE_PCT[0]))
        and not (g["id"] == "gold" and gold_share >= GOLD_BUY_BELOW_PCT and any(x["id"] not in ("stocks", "gold") for x in gaps))
    ]
    eff_gaps = actionable_gaps or gaps
    total_underweight = sum(g["gap_rub"] for g in eff_gaps)
    fee_pct = float(budget.get("lqdt_fee_pct") or 0.0)
    divisor = 1.0 - fee_pct / 100.0
    if planned_buy_total_rub is not None:
        if planned_buy_total_rub < INDEX_FUND_MIN_SELL_RUB:
            return []
        need_after_cash_net = max(0.0, float(planned_buy_total_rub) - budget["cash_avail_rub"])
        need_after_cash = need_after_cash_net / divisor if divisor > 0 else need_after_cash_net
        min_sell = INDEX_FUND_MIN_SELL_RUB
    else:
        need_after_cash = max(0.0, total_underweight - budget["cash_avail_rub"])
        min_sell = EXCESS_LQDT_MIN_SELL_RUB
    sell_target = min(lqdt_excess, need_after_cash)
    if sell_target < min_sell:
        return []

    top_names = [g["name"] for g in eff_gaps[:2]]
    replacement_text = " и ".join(top_names) if top_names else "покупки по плану"
    fee_tail = f" (комиссия ~{budget['lqdt_fee_pct']:g}%)" if budget["lqdt_fee_pct"] > 0 else ""

    if regime == "bull" and any(g["id"] == "stocks" for g in eff_gaps):
        kind = "bull_lqdt_switch"
        order = 51
        stocks_gap = next(g["gap_rub"] for g in eff_gaps if g["id"] == "stocks")
        if len(eff_gaps) == 1 or sell_target <= stocks_gap + 1_000.0:
            reason = f"бычий режим: переложить резерв LQDT в {INDEX_FUND} до цели {ACTIVE_TARGET_PCT:.0f}%{fee_tail}"
        else:
            reason = f"бычий режим: переложить LQDT в {replacement_text}{fee_tail}"
    else:
        kind = "excess_lqdt_funding"
        order = 53
        reason = f"избыток LQDT сверх резерва: пополнить {replacement_text}{fee_tail}"

    money_pairs = [
        (p, _f(v) or 0.0) for p, v in zip(portfolio, values)
        if is_money_fund(p) and (_f(v) or 0.0) >= INDEX_FUND_MIN_SELL_RUB
    ]
    money_pairs.sort(key=lambda pair: -pair[1])
    remaining = sell_target
    out: list[dict[str, Any]] = []
    for p, val in money_pairs:
        if remaining < INDEX_FUND_MIN_SELL_RUB:
            break
        row = _lqdt_sell_row(
            p, val, remaining, kind=kind, order=order, reason=reason,
            replacement=replacement_text, exact=planned_buy_total_rub is not None,
        )
        if not row:
            continue
        out.append(row)
        remaining -= row["value_rub"]
    return out


def site_excess_lqdt_sells(
    portfolio: list[dict[str, Any]],
    value_fn: Callable[[dict[str, Any]], float],
    cash_rub: float | None,
    short_value_rub: float | None = 0.0,
    *,
    report_age_days: int | None = 0,
    key_rate: float | None = None,
    cards: dict[str, dict[str, Any]] | None = None,
    accounts_info: list[dict[str, Any]] | None = None,
    planned_buys_by_account: dict[str, float] | None = None,
    planned_buy_total_rub: float | None = None,
    budgets_override: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Безопасная обёртка excess_lqdt_funding_sells для сайта; при ошибке возвращает []."""
    try:
        import db
        if cards is None:
            try:
                cards = db.get_bond_cards()
            except Exception:  # noqa: BLE001
                cards = {}
        resolved_rate = _current_key_rate() if key_rate is None else key_rate
        rate_band = _resolve_rate_band(resolved_rate)
        reg = _current_regime()
        return excess_lqdt_funding_sells(
            portfolio,
            value_fn,
            cash_rub,
            short_value_rub=short_value_rub,
            report_age_days=report_age_days,
            regime=reg,
            key_rate=resolved_rate,
            cards=cards,
            prev_band=rate_band,
            accounts_info=accounts_info,
            planned_buys_by_account=planned_buys_by_account,
            planned_buy_total_rub=planned_buy_total_rub,
            budgets_override=budgets_override,
            reversal_watch=_current_reversal_watch() if reg == "bear" else False,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[target_portfolio] site_excess_lqdt_sells: {exc}")
        return []


def bond_bucket_gaps(
    portfolio: list[dict[str, Any]],
    values: list[float],
    cash_rub: float | None,
    short_value_rub: float | None = 0.0,
    *,
    regime: str | None = None,
    key_rate: float | None = None,
    cards: dict[str, dict[str, Any]] | None = None,
    prev_band: str | None = None,
    reversal_watch: bool = False,
) -> dict[str, float]:
    """Разрывы «цель − факт» в рублях по 4 облигационным корзинам (>0 недовес, <0 перевес).
    Пустой словарь, если данных недостаточно (нет длительностей или невалидная база)."""
    if not portfolio or len(portfolio) != len(values):
        return {}
    cash = _f(cash_rub)
    shorts = _f(short_value_rub)
    if cash is None or cash < 0 or shorts is None or any((_f(v) or 0) <= 0 for v in values):
        return {}
    free_cash = max(0.0, cash - shorts)
    pie_base = sum(values) + free_cash
    if pie_base <= 0:
        return {}
    has_bond_durations = any(is_bond(p) and (_f(p.get("duration_days")) or 0) > 0 for p in portfolio)
    if not has_bond_durations:
        return {}
    long_ofz_v = sum(v for p, v in zip(portfolio, values) if is_long_ofz_fixed(p, _card_for(p, cards)))
    fx_v, bond_total = fx_state(portfolio, values)
    short_v = _short_bucket_volume(portfolio, values, cards, True)
    corp_v = _corp_bond_volume(portfolio, values, cards, True)
    clean_regime = regime if regime in ("bear", "bull") else None
    effective_reversal = clean_regime == "bear" and bool(reversal_watch)
    ofz_t = long_ofz_target_pct(key_rate, prev_band=prev_band)
    short_t = short_target_pct(clean_regime, key_rate, prev_band=prev_band, reversal_watch=effective_reversal)
    return {
        "long_ofz": round(ofz_t / 100.0 * pie_base - long_ofz_v, 2),
        "corp": round(CORP_TARGET_PCT / 100.0 * pie_base - corp_v, 2),
        "short": round(short_t / 100.0 * pie_base - short_v, 2),
        "fx": round(FX_TARGET_PCT / 100.0 * pie_base - fx_v, 2),
    }


def target_buy_suggestions(
    portfolio: list[dict[str, Any]],
    value_fn: Callable[[dict[str, Any]], float],
    cash_rub: float | None,
    short_value_rub: float | None = 0.0,
    report_age_days: int | None = 0,
    regime: str | None = None,
    *,
    accounts_info: list[dict[str, Any]] | None = None,
    iis_piggybank_rub: float = 0.0,
    piggybank_next_year: int | None = None,
    reversal_watch: bool = False,
    today: date | None = None,
) -> list[dict[str, Any]]:
    """Компактные рекомендации докупки EQMX (в бычьем режиме), LQDT (в медвежьем/копилке) и GOLD для блока «Купить»."""
    if not portfolio:
        return []
    if regime is None:
        regime = _current_regime()
    effective_reversal = regime == "bear" and bool(reversal_watch)
    values = [value_fn(p) for p in portfolio]
    if accounts_info is not None:
        import calendar_utils as cu
        budgets = account_rebalance_budgets(
            portfolio, values, accounts_info, regime=regime, today=today or cu.today_msk(),
            iis_piggybank_rub=iis_piggybank_rub,
            reversal_watch=effective_reversal,
        )
        base = float(budgets.get("pie_base") or 0.0)
        acc_map = budgets.get("accounts") or {}
        ordered_ids = budgets.get("ordered_ids") or []
        if base <= 0 or not ordered_ids or all(not acc_map[aid].get("fresh") for aid in ordered_ids):
            return []
        key_r = _current_key_rate()
        try:
            import db
            cards_map = db.get_bond_cards()
        except Exception:  # noqa: BLE001
            cards_map = {}
        alloc = allocate_buckets_asset_location(
            portfolio, values, budgets, regime=regime, key_rate=key_r, cards=cards_map, prev_band=_resolve_rate_band(key_r),
            reversal_watch=effective_reversal,
        )
        fund_alloc = alloc.get("fund_allocations") or {}
    else:
        budgets = None
        acc_map = {}
        ordered_ids = []
        fund_alloc = {}
        cash = _f(cash_rub)
        shorts = _f(short_value_rub)
        if (
            cash is None or cash < 0 or shorts is None
            or report_age_days is None or report_age_days > REPORT_MAX_AGE_DAYS
            or any((_f(v) or 0) <= 0 for v in values)
        ):
            return []
        base = sum(values) + cash - shorts
        if base <= 0:
            return []

    active_v = sum(v for p, v in zip(portfolio, values) if not is_bond(p) and not is_money_fund(p) and not is_gold(p))
    gold_v = sum(v for p, v in zip(portfolio, values) if is_gold(p))
    money_v = sum(v for p, v in zip(portfolio, values) if is_money_fund(p))
    active_share = round(active_v / base * 100, 1)
    gold_share = round(gold_v / base * 100, 1)
    money_share = round(money_v / base * 100, 1)

    global_needs: list[dict[str, Any]] = []
    if regime == "bull" and active_share < ACTIVE_RANGE_PCT[0]:
        delta_stocks = max(0.0, ACTIVE_TARGET_PCT / 100 * base - active_v)
        need_rub = max(INDEX_FUND_MIN_RUB, int(math.floor((delta_stocks + 1e-9) / 1000.0)) * 1000)
        global_needs.append({
            "bucket": "stocks",
            "secid": INDEX_FUND,
            "name": f"ВИМ — Индекс МосБиржи ({INDEX_FUND})",
            "tag": "цель · акции",
            "need_rub": int(need_rub),
            "current_pct": active_share,
            "target_pct": ACTIVE_TARGET_PCT,
            "reason": f"акции {_pct(active_share)}% при цели {ACTIVE_TARGET_PCT:.0f}% (бычий режим)",
        })
    money_t = money_target_pct(regime, reversal_watch=effective_reversal)
    money_b = money_below_pct(regime, reversal_watch=effective_reversal)
    if regime == "bear" and base >= SECTOR_MIN_BOND_RUB and money_share < money_b:
        delta_money = max(0.0, money_t / 100 * base - money_v)
        need_rub = max(INDEX_FUND_MIN_RUB, int(math.floor((delta_money + 1e-9) / 1000.0)) * 1000)
        global_needs.append({
            "bucket": "money",
            "secid": LQDT_FUND,
            "name": f"ВИМ — Ликвидность ({LQDT_FUND})",
            "tag": "резерв под EQMX",
            "need_rub": int(need_rub),
            "current_pct": money_share,
            "target_pct": money_t,
            "reason": f"денежный фонд {_pct(money_share)}% при резерве {money_t:.0f}% под вход в EQMX",
        })
    if base >= SECTOR_MIN_BOND_RUB and gold_share < GOLD_BUY_BELOW_PCT:
        delta_gold = max(0.0, GOLD_TARGET_PCT / 100 * base - gold_v)
        need_rub = max(INDEX_FUND_MIN_RUB, int(math.floor((delta_gold + 1e-9) / 1000.0)) * 1000)
        global_needs.append({
            "bucket": "gold",
            "secid": "GOLD",
            "name": "ВИМ — Золото (GOLD)",
            "tag": "страховка",
            "need_rub": int(need_rub),
            "current_pct": gold_share,
            "target_pct": GOLD_TARGET_PCT,
            "reason": f"золото {_pct(gold_share)}% при цели {GOLD_TARGET_PCT:.0f}%",
        })

    if accounts_info is None:
        return [{k: v for k, v in item.items() if k != "bucket"} for item in global_needs]

    out: list[dict[str, Any]] = []
    for item in global_needs:
        bid = item["bucket"]
        allocated_rows = [
            (aid, float((fund_alloc.get(aid) or {}).get(bid) or 0.0))
            for aid in ordered_ids
            if float((fund_alloc.get(aid) or {}).get(bid) or 0.0) >= INDEX_FUND_MIN_RUB
        ]
        # Без строки аллокатора не подставляем полный глобальный недовес на БС поверх облигационного бюджета —
        # иначе «Купить» просит EQMX/GOLD и облигации на одни и те же рубли.
        for aid, amt in allocated_rows:
            info = acc_map[aid]
            row = {k: v for k, v in item.items() if k != "bucket"}
            row["need_rub"] = int(max(INDEX_FUND_MIN_RUB, int(math.floor((amt + 1e-9) / 1000.0)) * 1000))
            row["account_id"] = aid
            row["account_type"] = info["account_type"]
            row["account_label"] = info["label"]
            out.append(row)

    if iis_piggybank_rub > 0:
        for aid in ordered_ids:
            info = acc_map[aid]
            piggy_need = float(info.get("piggybank_need_rub") or 0.0)
            if info.get("account_type") != "broker" or not info.get("fresh") or piggy_need < INDEX_FUND_MIN_RUB:
                continue
            existing_lqdt = next(
                (r for r in out if r.get("account_id") == aid and str(r.get("secid") or "").upper() == LQDT_FUND),
                None,
            )
            add_rub = int(max(INDEX_FUND_MIN_RUB, int(math.floor((piggy_need + 1e-9) / 1000.0)) * 1000))
            yr_txt = f" {piggybank_next_year}" if piggybank_next_year else ""
            if existing_lqdt is not None:
                existing_lqdt["need_rub"] = int(existing_lqdt.get("need_rub") or 0) + add_rub
                existing_lqdt["tag"] = "копилка ИИС"
                existing_lqdt["reason"] = f"резерв + копилка ИИС-3{yr_txt}: свободные рубли БС держим в LQDT до января"
            else:
                out.append({
                    "secid": LQDT_FUND,
                    "name": f"ВИМ — Ликвидность ({LQDT_FUND})",
                    "tag": "копилка ИИС",
                    "need_rub": add_rub,
                    "current_pct": money_share,
                    "target_pct": None,
                    "reason": f"в копилку ИИС-3{yr_txt}: свободные рубли и купоны держим в LQDT до января",
                    "account_id": aid,
                    "account_type": info["account_type"],
                    "account_label": info["label"],
                })
    return out


def site_buy_suggestions(
    portfolio: list[dict[str, Any]],
    value_fn: Callable[[dict[str, Any]], float],
    cash_rub: float | None,
    short_value_rub: float | None = 0.0,
    report_age_days: int | None = 0,
    *,
    accounts_info: list[dict[str, Any]] | None = None,
    iis_piggybank_rub: float = 0.0,
    piggybank_next_year: int | None = None,
) -> list[dict[str, Any]]:
    """Безопасная обёртка target_buy_suggestions для сайта; при ошибке возвращает []."""
    try:
        reg = _current_regime()
        return target_buy_suggestions(
            portfolio,
            value_fn,
            cash_rub,
            short_value_rub=short_value_rub,
            report_age_days=report_age_days,
            regime=reg,
            accounts_info=accounts_info,
            iis_piggybank_rub=iis_piggybank_rub,
            piggybank_next_year=piggybank_next_year,
            reversal_watch=_current_reversal_watch() if reg == "bear" else False,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[target_portfolio] site_buy_suggestions: {exc}")
        return []


def _clean_qty(qty: float) -> int | float:
    rounded = round(qty, 4)
    if abs(rounded - round(rounded)) < 1e-9:
        return int(round(rounded))
    return rounded


def _pnl_lookup_key(account_id: str | None, code: str) -> str:
    """Ключ PnL с изоляцией счёта: 'account_id|ISIN', чтобы БС и ИИС с одним ISIN не затирали друг друга."""
    return f"{(account_id or '').strip()}|{(code or '').strip().upper()}"


def _snapshot_pnl_map(
    portfolio: list[dict[str, Any]],
    value_fn: Callable[[dict[str, Any]], float],
    snap: dict[str, Any] | None,
) -> dict[str, float]:
    """Считает нереализованный PnL по позициям портфеля из entry_prices_snapshot.
    Ключи — `account_id|ISIN` и `account_id|SECID` (и для снимков без account_id — запасной `|ISIN`)."""
    if not isinstance(snap, dict):
        return {}
    positions = snap.get("positions")
    if not isinstance(positions, list) or not positions:
        return {}

    by_acc_isin: dict[tuple[str, str], dict[str, Any]] = {}
    by_acc_secid: dict[tuple[str, str], dict[str, Any]] = {}
    by_isin: dict[str, dict[str, Any]] = {}
    by_secid: dict[str, dict[str, Any]] = {}
    for pos in positions:
        if not isinstance(pos, dict):
            continue
        p_isin = str(pos.get("isin") or "").strip().upper()
        p_secid = str(pos.get("secid") or "").strip().upper()
        p_acc = str(pos.get("account_id") or "").strip()
        if p_isin:
            if p_acc:
                by_acc_isin[(p_acc, p_isin)] = pos
            else:
                by_isin[p_isin] = pos
        if p_secid:
            if p_acc:
                by_acc_secid[(p_acc, p_secid)] = pos
            else:
                by_secid[p_secid] = pos

    out: dict[str, float] = {}
    for item in portfolio:
        isin = str(item.get("isin") or "").strip().upper()
        secid = str(item.get("secid") or "").strip().upper()
        acc_id = str(item.get("account_id") or "").strip()
        pos = None
        if acc_id:
            pos = (by_acc_isin.get((acc_id, isin)) if isin else None) or (
                by_acc_secid.get((acc_id, secid)) if secid else None
            )
        if pos is None:
            # Снимок без account_id (legacy): берём общую строку, но пишем ключ уже с account_id позиции
            pos = (by_isin.get(isin) if isin else None) or (by_secid.get(secid) if secid else None)
        if not pos:
            continue
        cur_val = _f(value_fn(item))
        cur_qty = _f(item.get("quantity"))
        snap_qty = _f(pos.get("qty"))
        cost_rub = _f(pos.get("cost_rub"))
        if cost_rub is None and pos.get("avg_price_rub") is not None and snap_qty is not None:
            avg_p = _f(pos.get("avg_price_rub"))
            cost_rub = avg_p * snap_qty if avg_p is not None else None
        if (
            cur_val is None or cur_val <= 0
            or cur_qty is None or cur_qty <= 0
            or snap_qty is None or snap_qty <= 0
            or cost_rub is None or cost_rub <= 0
        ):
            continue
        ratio = cur_qty / snap_qty
        if not (0.2 <= ratio <= 5.0):
            continue
        pnl = cur_val - cost_rub * ratio
        if isin:
            out[_pnl_lookup_key(acc_id, isin)] = pnl
            if not acc_id:
                out[isin] = pnl  # legacy-снимки / тесты без account_id
        if secid:
            out[_pnl_lookup_key(acc_id, secid)] = pnl
            if not acc_id:
                out[secid] = pnl
    return out


def _pnl_for_position(
    pnl_map: dict[str, float] | None,
    item: dict[str, Any],
) -> float | None:
    """Достаёт PnL позиции по account_id|ISIN с запасным поиском по голому ISIN (старые карты)."""
    if not pnl_map:
        return None
    acc_id = str(item.get("account_id") or "").strip()
    isin = str(item.get("isin") or "").strip().upper()
    secid = str(item.get("secid") or "").strip().upper()
    for code in (isin, secid):
        if not code:
            continue
        keyed = _pnl_lookup_key(acc_id, code)
        if keyed in pnl_map:
            return pnl_map[keyed]
        if code in pnl_map:
            return pnl_map[code]
    return None


def excess_long_ofz_sells(
    portfolio: list[dict[str, Any]],
    value_fn: Callable[[dict[str, Any]], float],
    cash_rub: float | None,
    short_value_rub: float | None = 0.0,
    *,
    report_age_days: int | None = 0,
    key_rate: float | None = None,
    cards: dict[str, dict[str, Any]] | None = None,
    snapshot_pnl: dict[str, float] | None = None,
    prev_band: str | None = None,
    ldv_marks: dict[str, dict[str, Any]] | None = None,
    accounts_info: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Налогово-умный вывод лишних длинных ОФЗ на панель «Продать» (с защитой 3-летней ЛДВ).
    При accounts_info продаём только со свежих счетов: устаревший ИИС не глушит продажу на свежем БС."""
    if not portfolio:
        return []
    values = [value_fn(p) for p in portfolio]
    fresh_ids: set[str] | None = None
    if accounts_info is not None:
        budgets = account_rebalance_budgets(
            portfolio, values, accounts_info, regime=_current_regime(), today=date.today(),
        )
        pie_base = float(budgets.get("pie_base") or 0.0)
        acc_map = budgets.get("accounts") or {}
        fresh_ids = {aid for aid, inf in acc_map.items() if inf.get("fresh")}
        if pie_base <= 0 or not fresh_ids:
            return []
        if any((_f(v) or 0) <= 0 for v in values):
            return []
    else:
        cash = _f(cash_rub)
        shorts = _f(short_value_rub)
        if (
            cash is None or cash < 0 or shorts is None
            or report_age_days is None or report_age_days > REPORT_MAX_AGE_DAYS
            or any((_f(v) or 0) <= 0 for v in values)
        ):
            return []
        if sum(values) + cash - shorts <= 0:
            return []
        pie_base = sum(values) + max(0.0, cash - shorts)
        if pie_base <= 0:
            return []
    has_bond_durations = any(is_bond(p) and (_f(p.get("duration_days")) or 0) > 0 for p in portfolio)
    if not has_bond_durations:
        return []

    import fees

    ofz_target = long_ofz_target_pct(key_rate, prev_band=prev_band)
    ldv_map = {
        str(k).strip().upper(): v
        for k, v in (ldv_marks or {}).items()
        if k and isinstance(v, dict)
    }
    acc_ids_known = {str(a.get("account_id") or "") for a in (accounts_info or []) if a.get("account_id")}
    primary_broker_id = next(
        (str(a["account_id"]) for a in (accounts_info or []) if (a.get("account_type") or "broker") == "broker"),
        "",
    )

    long_candidates: list[dict[str, Any]] = []
    long_ofz_v = 0.0  # для порога: при accounts_info — только свежие (устаревший перевес не режет соседа)
    for p, v in zip(portfolio, values):
        val = _f(v)
        if val is None or val <= 0 or not is_long_ofz_fixed(p, _card_for(p, cards)):
            continue
        aid = _portfolio_account_id(p, acc_ids_known, primary_broker_id) if acc_ids_known else str(p.get("account_id") or "")
        if fresh_ids is not None and aid not in fresh_ids:
            continue
        long_ofz_v += val
        isin = str(p.get("isin") or "").strip().upper()
        secid = str(p.get("secid") or "").strip().upper()
        is_broker = (p.get("account_type") or "broker") == "broker"
        pnl = _pnl_for_position(snapshot_pnl, p) if is_broker else None
        is_loss = pnl is not None and pnl < 0
        ldv_info = ((ldv_map.get(isin) if isin else None) or (ldv_map.get(secid) if secid else None)) if is_broker else None
        ldv_protected = bool(ldv_info and ldv_info.get("protected"))
        ytm = _f(p.get("ytm"))
        dur = _f(p.get("duration_days"))
        price_pct = _f(p.get("live_price")) or _f(p.get("report_price"))
        coupon_pct = _f(p.get("coupon_rate"))
        mod_dur = fees.modified_duration(dur, ytm)
        acc_type = p.get("account_type") or "broker"
        ldv_active = bool(ldv_info and ldv_info.get("status") == "active")
        net_ytm = (
            fees.net_yield(
                ytm, (dur or 365.0) / 365.0, ofz=True, price_pct=price_pct, coupon_pct=coupon_pct,
                ldv=ldv_active, account_type=acc_type,
            )
            if ytm is not None else None
        )
        score = (
            fees.ofz_scenario_score(ytm, dur, price_pct=price_pct, coupon_pct=coupon_pct, account_type=acc_type)
            if (ytm is not None and dur is not None and dur > 0)
            else net_ytm
        )
        name = str(p.get("name") or secid or isin)
        long_candidates.append({
            "account_id": p.get("account_id") or aid or None,
            "account_type": p.get("account_type") or "broker",
            "account_label": p.get("account_label") or "БС",
            "isin": p.get("isin") or secid,
            "secid": secid or isin,
            "name": name,
            "val": val,
            "rem_val": val,
            "qty": _f(p.get("quantity")),
            "ytm": ytm,
            "dur": dur,
            "mod_dur": mod_dur,
            "net_ytm": net_ytm,
            "score": score,
            "is_loss": is_loss,
            "ldv_protected": ldv_protected,
            "done": False,
        })

    if long_ofz_v <= 0:
        return []
    long_ofz_pct = round(long_ofz_v / pie_base * 100, 1)
    over_pp = round(long_ofz_pct - ofz_target, 1)
    if over_pp <= LONG_OFZ_SELL_LOSS_OVER_PP:
        return []
    excess_rub = long_ofz_v - (ofz_target / 100.0) * pie_base
    if excess_rub < LONG_OFZ_MIN_SELL_RUB:
        return []

    loss_only = over_pp <= LONG_OFZ_SELL_HARD_OVER_PP
    if loss_only and not any(c["is_loss"] for c in long_candidates):
        return []

    remaining_rub = excess_rub
    out: list[dict[str, Any]] = []
    rate_val = _f(key_rate)
    low_rate_mode = long_ofz_rate_band(key_rate, prev_band=prev_band) == "low"

    def _current_mod_dur() -> float | None:
        num = 0.0
        den = 0.0
        for item in long_candidates:
            if item["rem_val"] > 0 and item["mod_dur"] is not None:
                num += item["mod_dur"] * item["rem_val"]
                den += item["rem_val"]
        return num / den if den > 0 else None

    while remaining_rub >= 1_000:
        pool = [
            c for c in long_candidates
            if not c["done"] and (not loss_only or c["is_loss"]) and not (c["ldv_protected"] and not c["is_loss"])
        ]
        if not pool:
            break
        cur_mod_d = _current_mod_dur()
        dur_over_cap = cur_mod_d is not None and cur_mod_d > LONG_OFZ_MAX_MOD_DUR + 1e-9
        cut_longest = low_rate_mode or dur_over_cap

        if cut_longest:
            pool.sort(key=lambda c: (
                0 if c["is_loss"] else 1,
                -(c["mod_dur"] if c["mod_dur"] is not None else -1.0),
                c["score"] if c["score"] is not None else 999.0,
                c["name"].lower(),
            ))
        else:
            pool.sort(key=lambda c: (
                0 if c["is_loss"] else 1,
                c["score"] if c["score"] is not None else 999.0,
                -(c["mod_dur"] if c["mod_dur"] is not None else -1.0),
                c["name"].lower(),
            ))

        c = pool[0]
        c["done"] = True
        val = c["val"]
        qty_raw = c["qty"]
        if qty_raw is not None and qty_raw > 0:
            unit_val = val / qty_raw
            if not (remaining_rub >= 1_000 and remaining_rub >= unit_val * 0.5):
                continue
            if val > remaining_rub + 0.015 * pie_base:
                max_int = math.floor(qty_raw)
                if max_int < 1:
                    continue
                sell_qty_int = max(1, min(max_int, round(remaining_rub / unit_val)))
                if sell_qty_int == max_int and abs(qty_raw - max_int) < 1e-6:
                    sell_qty: int | float | None = _clean_qty(qty_raw)
                    sell_val = val
                else:
                    sell_qty = sell_qty_int
                    sell_val = sell_qty_int * unit_val
            else:
                sell_qty = _clean_qty(qty_raw)
                sell_val = val
        else:
            if remaining_rub < 1_000 or val > remaining_rub + 0.015 * pie_base:
                continue
            sell_qty = None
            sell_val = val

        reason = f"перевес ОФЗ {_pct(long_ofz_pct)}% при цели {ofz_target:.0f}%"
        if rate_val is not None:
            reason += f" (КС {rate_val:g}%)"
        if low_rate_mode:
            reason += ", низкая КС — режем длинную дюрацию"
        elif dur_over_cap:
            reason += f", длинная дюрация (ModD > {LONG_OFZ_MAX_MOD_DUR:g})"
        if c["is_loss"]:
            reason += ", в минусе (без НДФЛ)"

        out.append({
            "account_id": c.get("account_id"),
            "account_type": c.get("account_type") or "broker",
            "account_label": c.get("account_label") or "БС",
            "kind": "excess_ofz",
            "order": 60,
            "isin": c["isin"],
            "secid": c["secid"],
            "name": c["name"],
            "quantity": sell_qty,
            "value_rub": round(sell_val, 2),
            "yield_pct": round(c["ytm"], 2) if c["ytm"] is not None else None,
            "net_yield_pct": round(c["net_ytm"], 2) if c["net_ytm"] is not None else None,
            "mod_dur": round(c["mod_dur"], 2) if c["mod_dur"] is not None else None,
            "rating": "ОФЗ",
            "replacement": "LQDT или другие корзины с недобором",
            "reason": reason,
        })
        c["rem_val"] = max(0.0, c["rem_val"] - sell_val)
        remaining_rub -= sell_val
    return out


def site_excess_long_ofz_sells(
    portfolio: list[dict[str, Any]],
    value_fn: Callable[[dict[str, Any]], float],
    cash_rub: float | None,
    short_value_rub: float | None = 0.0,
    *,
    report_age_days: int | None = 0,
    key_rate: float | None = None,
    cards: dict[str, dict[str, Any]] | None = None,
    accounts_info: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Безопасная обёртка excess_long_ofz_sells для сайта; при ошибке возвращает []."""
    try:
        import db
        if cards is None:
            try:
                cards = db.get_bond_cards()
            except Exception:  # noqa: BLE001
                cards = {}
        resolved_rate = _current_key_rate() if key_rate is None else key_rate
        rate_band = _resolve_rate_band(resolved_rate)
        snap_pnl = _snapshot_pnl_map(portfolio, value_fn, db.get_state("entry_prices_snapshot"))
        ldv_marks: dict[str, dict[str, Any]] = {}
        try:
            import ldv
            ldv_marks = ldv.portfolio_marks(portfolio, cards=cards)
        except Exception:  # noqa: BLE001
            ldv_marks = {}
        return excess_long_ofz_sells(
            portfolio,
            value_fn,
            cash_rub,
            short_value_rub=short_value_rub,
            report_age_days=report_age_days,
            key_rate=resolved_rate,
            cards=cards,
            snapshot_pnl=snap_pnl,
            prev_band=rate_band,
            ldv_marks=ldv_marks,
            accounts_info=accounts_info,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[target_portfolio] site_excess_long_ofz_sells: {exc}")
        return []


def site_bull_lqdt_switch_sells(
    portfolio: list[dict[str, Any]],
    value_fn: Callable[[dict[str, Any]], float],
    cash_rub: float | None,
    short_value_rub: float | None = 0.0,
    *,
    report_age_days: int | None = 0,
) -> list[dict[str, Any]]:
    """Безопасная обёртка bull_lqdt_switch_sells для сайта; при ошибке возвращает []."""
    try:
        return bull_lqdt_switch_sells(
            portfolio,
            value_fn,
            cash_rub,
            short_value_rub=short_value_rub,
            report_age_days=report_age_days,
            regime=_current_regime(),
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[target_portfolio] site_bull_lqdt_switch_sells: {exc}")
        return []


def non_lqdt_fund_reserve_rub(
    portfolio: list[dict[str, Any]],
    value_fn: Callable[[dict[str, Any]], float],
    cash_rub: float | None,
    short_value_rub: float | None = 0.0,
    *,
    report_age_days: int | None = 0,
    regime: str | None = None,
    with_lqdt_cover: bool = True,
    reversal_watch: bool = False,
) -> float:
    """Резерв рублей только под целевые покупки EQMX и GOLD (без LQDT).
    При with_lqdt_cover=False возвращает полную потребность EQMX+GOLD без вычета перекладки из LQDT
    (используется, когда избыток LQDT уже сложен в единый бюджет rebalance_budget)."""
    buys = [
        b for b in target_buy_suggestions(
            portfolio,
            value_fn,
            cash_rub,
            short_value_rub=short_value_rub,
            report_age_days=report_age_days,
            regime=regime,
            reversal_watch=reversal_watch,
        )
        if b.get("secid") != LQDT_FUND
    ]
    if not buys:
        return 0.0
    lqdt_cover = 0.0
    if with_lqdt_cover:
        switches = bull_lqdt_switch_sells(
            portfolio,
            value_fn,
            cash_rub,
            short_value_rub=short_value_rub,
            report_age_days=report_age_days,
            regime=regime,
        )
        lqdt_cover = sum(float(s.get("value_rub") or 0.0) for s in switches)
    total = 0.0
    for b in buys:
        need = float(b.get("need_rub") or 0.0)
        if b.get("secid") == INDEX_FUND and lqdt_cover > 0:
            used = min(need, lqdt_cover)
            need -= used
            lqdt_cover -= used
        total += max(0.0, need)
    return round(total, 2)


def target_fund_reserve_rub(
    portfolio: list[dict[str, Any]],
    value_fn: Callable[[dict[str, Any]], float],
    cash_rub: float | None,
    short_value_rub: float | None = 0.0,
    *,
    report_age_days: int | None = 0,
    regime: str | None = None,
    reversal_watch: bool = False,
) -> float:
    """Сколько свободных рублей нужно зарезервировать под целевые покупки фондов (EQMX, GOLD, LQDT),
    за вычетом той части EQMX, которая в бычьем режиме закрывается перекладкой из LQDT."""
    buys = target_buy_suggestions(
        portfolio,
        value_fn,
        cash_rub,
        short_value_rub=short_value_rub,
        report_age_days=report_age_days,
        regime=regime,
        reversal_watch=reversal_watch,
    )
    if not buys:
        return 0.0
    switches = bull_lqdt_switch_sells(
        portfolio,
        value_fn,
        cash_rub,
        short_value_rub=short_value_rub,
        report_age_days=report_age_days,
        regime=regime,
    )
    lqdt_cover = sum(float(s.get("value_rub") or 0.0) for s in switches)
    total = 0.0
    for b in buys:
        need = float(b.get("need_rub") or 0.0)
        if b.get("secid") == INDEX_FUND and lqdt_cover > 0:
            used = min(need, lqdt_cover)
            need -= used
            lqdt_cover -= used
        total += max(0.0, need)
    return round(total, 2)


def site_card(
    portfolio: list[dict[str, Any]],
    value_fn: Callable[[dict[str, Any]], float],
    cash_rub: float | None,
    short_value_rub: float | None = 0.0,
    ratings: dict[str, dict[str, Any]] | None = None,
    report_age_days: int | None = 0,
    cards: dict[str, dict[str, Any]] | None = None,
    key_rate: float | None = None,
) -> dict[str, Any] | None:
    """Данные карточки «Целевой портфель» для сайта или None при неполной базе / ошибке."""
    try:
        import bond_picker
        import db
        if cards is None:
            try:
                cards = db.get_bond_cards()
            except Exception:  # noqa: BLE001
                cards = {}
        regime = _current_regime()
        rev_watch = _current_reversal_watch() if regime == "bear" else False
        resolved_rate = _current_key_rate() if key_rate is None else key_rate
        rate_band = _resolve_rate_band(resolved_rate)
        return card_data(
            portfolio,
            value_fn,
            cash_rub,
            short_value_rub,
            ratings=ratings if ratings is not None else db.get_ratings(),
            emitters=db.get_emitter_ids(),
            groups=db.get_issuer_groups(),
            report_age_days=report_age_days,
            sectors=bond_picker.issuer_sectors(),
            regime=regime,
            cards=cards,
            key_rate=resolved_rate,
            prev_band=rate_band,
            reversal_watch=rev_watch,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[target_portfolio] site_card: {exc}")
        return None


def site_line(
    portfolio: list[dict[str, Any]],
    value_fn: Callable[[dict[str, Any]], float],
    cash_rub: float | None,
    short_value_rub: float | None = 0.0,
    ratings: dict[str, dict[str, Any]] | None = None,
    report_age_days: int | None = 0,
    *,
    cash_rub_only: float | None = None,
    cards: dict[str, dict[str, Any]] | None = None,
    key_rate: float | None = None,
) -> str | None:
    """Строка для сайта или None. Любая ошибка — None: сайт не должен падать из-за подсказки."""
    try:
        import bond_picker
        import db
        if cards is None:
            try:
                cards = db.get_bond_cards()
            except Exception:  # noqa: BLE001
                cards = {}
        resolved_rate = _current_key_rate() if key_rate is None else key_rate
        found = violations(portfolio, value_fn, cash_rub, short_value_rub,
                           ratings if ratings is not None else db.get_ratings(),
                           db.get_emitter_ids(), db.get_issuer_groups(), report_age_days=report_age_days,
                           sectors=bond_picker.issuer_sectors(), cash_rub_only=cash_rub_only, cards=cards,
                           key_rate=resolved_rate)
    except Exception as exc:  # noqa: BLE001
        print(f"[target_portfolio] {exc}")
        return None
    if not found:
        return None
    text = "; ".join(found)
    return f"Цель портфеля: {text}."
