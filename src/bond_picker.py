"""Подбор облигаций «куда вложить свободные деньги» (этап 3).

Источник истины — docs/protocols/bond-picker-rules.md: числа и правила оттуда, номера правил в коде те же.
Нейросеть в отборе не участвует (только разведка новичков, раздел 4). Принцип при любой неясности:
сомневаешься — исключи бумагу; сомневаешься в деньгах — считай, что их меньше.

Три шага:
  А (ночью)            build_universe(): доска целиком → правила 1–6, карточка (8–9), ликвидность (10),
                       рейтинги (11), история для правила 13 → таблица bond_universe.
  Б (в момент подбора)  select(): свежие цены → правило 7 на живых заявках, 12–16, сортировка.
  В (перед показом)     assemble(): разведка новичков, правило ОФЗ, штуки, текст.

Выключатель: переменная окружения BOND_PICKER_ENABLED=1. По умолчанию выключено — ничего не запускается
по расписанию и ничего не уходит в Telegram. Сухой прогон: run(dry=True) — без записи и без отправки.
"""
from __future__ import annotations

import functools
import json
import math
import os
import re
import statistics
import threading
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from bond_yields import (
    ALLOWED_BONDTYPE, ALLOWED_YIELDDATETYPE, FLOATER_BONDTYPE, OFZ_FLOATER_PREFIX, OFZ_PREFIX,
    PRICE_PAD_PP, YIELD_RESERVE_PP_YEARS, _d, _f, _shown_yield_exact, exchange_yield,
    horizon_date, is_floater_row, ofz_curve, ofz_yield_at, premium_pp, shown_yield,
)
import calendar_utils as cu
import db
import signal_guard
import default_risk
import fees

MSK = ZoneInfo("Europe/Moscow")

# --- 1. Свободные деньги ---------------------------------------------------------------------------
COUPON_TAX_KEEP = fees.TAX_KEEP  # купоны — за вычетом налога
SHORT_RESERVE = 0.5           # 50% стоимости открытых шортов — под обеспечение
FEE_RESERVE_RUB = 3_000       # запас на комиссии и ошибки (БС)
IIS_FEE_RESERVE_RUB = 0       # на ИИС-3 комиссия процентная и нет шортов — запас 3 000 ₽ не держим
SPEND_SHARE = 0.9             # предлагаем не больше 90% от «свободно»
MIN_FREE_RUB = 5_000
IIS_MIN_BUY_RUB = 1           # рубли на ИИС-3: реальный минимум — целый лот с НКД и комиссией в size()
SHOWCASE_MAX_PICKS = 2        # справочный ориентир лучших бумаг, когда свободных денег < 5 000 ₽
IIS_COUPON_SHOWCASE_MAX_PICKS = 1  # на ИИС-3 всегда держим 1 ориентир под купоны, когда нет реальной покупки
SHOWCASE_REF_RUB = 10_000.0   # условная сумма для проверки ликвидности и доходности справочных бумаг
LQDT_DEPLOY_MIN_SPREAD_PP = 1.5  # при перекладке из LQDT чистая доходность должна превышать LQDT минимум на +1,5 п.п. (комиссия, спред и потеря ликвидности)
REPORT_MAX_AGE_DAYS = 14
BIG_PAYMENT_RUB = 10_000
BIG_PAYMENT_LOOKBACK_DAYS = 7
NOTICE_TRADING_DAYS = 3
REPEAT_DAYS = 7

# --- 3. Жёсткий отбор ------------------------------------------------------------------------------
# Разрешённые значения — из живого ответа ISS 12.11.2026 (доски TQCB, TQOB). Незнакомое = исключить.
ALLOWED_COUPON_DETAILS = {"Фиксированный с известными купонами"}
ALLOWED_FLOATER_COUPON_DETAILS = {
    "Ключевая ставка",
    "Ставка RUONIA",
    "Индекс RUONIA",
    "Срочная ставка RUONIA 3m",
    "Срочная ставка RUONIA 6m",
}
ALLOWED_SUBTYPE = {"До погашения", "До оферты (put)", "До оферты (call)"}   # «Бессрочные» — нет
ALLOWED_FACEVALUE_TYPE = {"Фиксированный"}                                 # «Индексированный» — линкеры
ALLOWED_SECTYPE = {"TQCB": {"6", "8"}, "TQOB": {"3"}}  # 6 — корпоративная, 8 — биржевая, 3 — ОФЗ (4 — регионы, C — муниц.)
ALLOWED_CARD_TYPE = {"exchange_bond", "corporate_bond", "ofz_bond"}
FLOATER_PRICE_MAX = 105.0
BAD_NAME_WORDS = ["СУБ", "ИПОТЕЧНЫЙ АГЕНТ", "ИА ", "СФО", "СЕКЬЮРИТИЗАЦИЯ", "КОНВЕРТ"]  # пополняемый

MIN_HORIZON_MONTHS = 6
MAX_HORIZON_MONTHS = 36
CALL_PRICE_MAX = 100.5
SPREAD_MAX_PP = 0.7
LIQ_DAYS = 10
LIQ_MIN_AVG_RUB = 1_000_000
LIQ_MIN_DAYS = 8
RATING_FLOOR = "A-"
BEAR_RATING_FLOOR = "AA-"
RATINGS_COVERAGE_MIN = 0.7
PREMIUM_OVER_MEDIAN_PP = 1.5   # было 2,0; изменено 12.11 по сухому прогону (см. конец описания)
PREMIUM_STEP_MIN_COUNT = 5
PREMIUM_MAX_PP = 8.0
BELOW_OFZ_MAX_PP = 1.5
FALLING_DAYS = 30
FALLING_MAX_PP = 3.0
CORP_INDEX = "RUCBTRNS"
SHARP_DROP_PP = 3.0            # правило 13б (18.11.2026, R-Vision 3: −7% за час без новостей): за день или за 5 торговых дней хуже индекса на столько
SHARP_DROP_DAYS = 5            # окно «за 5 торговых дней» (по закрытым барам, ночью)
SHARP_DROP_MIN_VALTODAY_RUB = 1_000_000   # 19.11.2026 (Роснфт2P6: оборот ~87 тыс. ₽, один блок 45 тыс. дал −3,8% и закрыл весь выпуск Роснефти): «за день» считаем только при обороте бумаги за сегодня на доске не меньше
SHARP_DROP_BLOCK_DAYS = 5      # столько торговых дней с дня падения бумагу и её эмитента не предлагаем
NEWS_DAYS = 30
ISSUER_LIMIT_SHARE = 0.05      # общий предел на эмитента (акции и облигации вместе); он же потолок для AAA
# 13.11 / 24.11 (решение пользователя): потолок на эмитента по надёжности — умеренный риск; покупаем и докупаем до него
SECTOR_CAP_SHARE = 0.15       # облигации одной отрасли (без ОФЗ) — не больше этой доли облигационной части портфеля
ISSUER_CAP_BY_RATING = (("AAA", 0.05), ("AA-", 0.03), ("A", 0.015), ("A-", 0.01))
LOW_RATING_CAP_SHARE = 0.30    # корпоративные облигации ниже AA− (A+ и ниже, без ОФЗ) — не больше этой доли облигационной части (М3, 17.11)
SMALL_DEBT_CAP_FACTOR = 0.5    # долг эмитента на бирже < 1 млрд ₽ (данные default_risk): потолок на эмитента/группу вдвое меньше; долг неизвестен — без изменений
HELD_PENALTY_PP = 1.0          # запасной штраф при отсутствии размера потолка
HELD_PENALTY_MIN_PP = 0.5      # минимальный штраф, если эмитент уже есть в портфеле (0% потолка)
HELD_PENALTY_SPAN_PP = 0.7     # доплата к штрафу по мере заполнения потолка на эмитента (до −1,20 п.п.)
SECTOR_HEAVY_SHARE = 0.10      # доля отрасли в облигационной части, с которой включается мягкий штраф
SECTOR_HEAVY_PENALTY_PP = 0.20 # штраф при заполненности отрасли > 10% (при потолке 15%)
NEW_ISSUE_DAYS = 30            # свежие размещения (~20 торговых сессий от начала торгов/выпуска, N011)
NEW_ISSUE_BONUS_PP = 0.0       # убрано из скора по итогам консилиума 05.12 (оставлено инфо-меткой)
GIRBO_WC_PENALTY_PP = 0.0      # убрано из живого скора по итогам консилиума 05.12 (оставлено инфо-меткой до OOS)
RATING_PENALTY_PP = {          # выпуклая шкала штрафа за ступень рейтинга (М3+ + консилиум 05.12)
    "AAA": 0.0, "AA+": -0.10, "AA": -0.15, "AA-": -0.25,
    "A+": -0.60, "A": -0.90, "A-": -1.25,
}
DEBT_LARGE_BN = 20.0           # крупный долг (>20 млрд ₽): 0 дефолтов на истории
DEBT_LARGE_BONUS_PP = 0.10
DEBT_MID_BN = 5.0
DEBT_MID_PENALTY_PP = 0.20     # 1–5 млрд ₽
DEBT_SMALL_BN = 1.0
DEBT_SMALL_PENALTY_PP = 0.45   # <1 млрд ₽
LIQ_BONUS_HIGH_RUB = 50_000_000.0
LIQ_BONUS_HIGH_PP = 0.15
LIQ_BONUS_MID_RUB = 10_000_000.0
LIQ_BONUS_MID_PP = 0.10
SPREAD_PENALTY_START_PP = 0.30
SPREAD_PENALTY_MAX_PP = 0.15
SINGLE_AGENCY_PENALTY_PP = 0.10
PUT_PENALTY_PP = 0.15
MIN_POSITION_RUB = 5_000
MUTE_DAYS = 30
CARD_TTL_DAYS = 30
UNIVERSE_MAX_AGE_DAYS = 2
MIN_BOARD_ROWS = {"TQCB": 1000, "TQOB": 20}  # 12.11 было 3032 и 61; меньше — сбой ответа биржи
MIN_UNIVERSE_CORP = 10          # меньше корпоративных после шага А — скорее сбой данных, чем рынок

# --- 3–5. Доходность, сортировка, штуки ------------------------------------------------------------
TIE_PP = 0.3
MAX_PICKS = 3
MAX_PICKS_EXPANDED = 8
OFZ_PREMIUM_MIN_PP = 1.5
COMMISSION = fees.SIDE_FEE_PCT / 100   # тариф ВТБ «Мой Онлайн Привилегия» с 19.11.2026: 0,1% за сторону (худший уровень Изумруд; до 19.11 — 0,2%, до 18.11 — 0,1%)
FIRST_WEEKS_CAP_RUB = 50_000
FIRST_WEEKS_DAYS = 28
SCOUT_MAX = 6

# Валютные облигации (решение пользователя 18.11.2026; docs/results/currency-bonds-results.md): страховка от падения рубля.
FX_UNITS = {"CNY", "USD", "EUR"}
FX_RATING_FLOOR = "AA-"        # допускаются только AAA…AA−
FX_RATE_PAD = 0.01             # запас 1% на курс ЦБ дня сделки (в штуках и деньгах покупаем чуть меньше)
FX_SCOUT_MAX = 2             # запросов разведки на валютные новички (отдельно от общих SCOUT_MAX)
FX_CASH_PRECHECK = {"CNY": 900, "USD": 90, "EUR": 90}   # дешёвая отсечка: меньше этой суммы валюты на счёте — совет не считаем (19.11, решение пользователя: копить до одной бумаги)
STATE_FX_CASH = "bond_picker:fx_cash"   # {date, report_date, items}: на какую валютную бумагу хватает валюты на счёте
STATE_FX_CASH_SENT = "bond_picker:fx_cash_sent"   # ключи «report_date|валюта|isin», по которым уже ушло в Telegram (последние 200)
STATE_LAST = "bond_picker:last"
STATE_LOW = "bond_picker:low"  # {date, free_rub, report_date, why}: последний пропуск из-за малых денег (сайт не должен показывать старый список как предложение)
STATE_TG_SENT = "bond_picker:tg_sent"  # день последней отправки в Telegram (второй раз за день не шлём)
STATE_PENDING_TG = "bond_picker:pending_tg"  # подбор посчитан не в день покупок — в Telegram уйдёт 11-го/26-го
STATE_NOTICES = "bond_picker:notices"
STATE_FIRST_LIVE = "bond_picker:first_live"
STATE_UNIVERSE = "bond_picker:universe"
STATE_SITE_NOTE = "bond_picker:site_note"
STATE_DROP_BLOCKS = "bond_picker:drop_blocks"   # {secid: {from, until, kind, pct, name, isin, emitter_id}} — блокировки правила 13б
STATE_DUAL_MARKET_WAIT = "bond_picker:dual_market_wait"
DUAL_MARKET_WAIT_TEXT = "Подбор облигаций отложен: нет активных двусторонних заявок на доске корпоративных облигаций."
COUPON_HISTORY_DAYS = 3
STATE_DUAL_SUMMARY = "bond_picker:dual_summary"  # сводка раздельных бюджетов БС/ИИС-3 для UI «Купить»


def enabled() -> bool:
    return os.getenv("BOND_PICKER_ENABLED", "").strip() == "1"


# ---------------------------------------------------------------------------------------------------
# Мелочи
# ---------------------------------------------------------------------------------------------------

def _msk_day(stamp: str | None) -> str:
    """Дата по Москве для отметки времени из базы (UTC)."""
    if not stamp:
        return ""
    try:
        t = datetime.fromisoformat(str(stamp).split("#")[0].replace("Z", "+00:00"))
    except ValueError:
        return str(stamp)[:10]
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.astimezone(MSK).date().isoformat()


def _add_months(day: date, months: int) -> date:
    y, m = divmod(day.month - 1 + months, 12)
    year, month = day.year + y, m + 1
    for d in (day.day, 30, 29, 28):
        try:
            return date(year, month, d)
        except ValueError:
            continue
    return date(year, month, 28)


ISSUERS_PATH = Path(__file__).parent / "data" / "issuers.json"
_ISSUERS_CACHE: dict[str, Any] = {"key": None, "data": {}}


def _issuers_failed(exc: Exception) -> None:
    """Потолки отрасли и группы без файла не работают — раз в день пишем в «чёрный ящик» (task_log)."""
    try:
        today = datetime.now(timezone.utc).date().isoformat()
        if db.get_state("issuers_json:fail_logged") == today:
            return
        db.set_state("issuers_json:fail_logged", today)
        db.log_task("issuers_json", False, f"data/issuers.json не загрузился: {exc} — потолки отрасли и группы не работают")
    except Exception as err:  # noqa: BLE001
        print(f"[bond_picker] issuers.json: {err}")


def load_issuers() -> dict[str, dict[str, Any]]:
    """data/issuers.json: {"<EMITTER_ID>": {"name", "group" | null, "sector" | null}} (файл пишет окно исследований).
    Нет файла или он битый — пусто, без падения. Перечитывается, когда файл изменился."""
    try:
        st = ISSUERS_PATH.stat()
        key = (str(ISSUERS_PATH), st.st_mtime_ns, st.st_size)
    except OSError as exc:
        _issuers_failed(exc)
        return {}
    if _ISSUERS_CACHE["key"] == key:
        if _ISSUERS_CACHE.get("failed"):
            _issuers_failed(_ISSUERS_CACHE["failed"])
        return _ISSUERS_CACHE["data"]
    failed = None
    try:
        raw = json.loads(ISSUERS_PATH.read_text(encoding="utf-8"))
        data = {str(k): v for k, v in raw.items() if isinstance(v, dict)} if isinstance(raw, dict) else {}
    except (OSError, ValueError) as exc:
        _issuers_failed(exc)
        failed, data = exc, {}
    _ISSUERS_CACHE.update(key=key, data=data, failed=failed)
    return data


def _issuer_field(field: str) -> dict[str, str]:
    return {k: str(v[field]).strip() for k, v in load_issuers().items() if isinstance(v.get(field), str) and v[field].strip()}


def issuer_groups_from_file() -> dict[str, str]:
    """EMITTER_ID → название группы (db.get_issuer_groups добавляет их к таблице issuer_groups)."""
    return _issuer_field("group")


def issuer_sectors() -> dict[str, str]:
    """EMITTER_ID → отрасль."""
    return _issuer_field("sector")


SECTOR_MIN_BASE_RUB = 100_000  # корпоративных облигаций меньше — доли отраслей случайны, потолок отрасли не применяем


def sector_state(port: list[dict[str, Any]], sector: str,
                 sectors: dict[str, str] | None = None) -> tuple[float, float, float]:
    """(стоимость облигаций отрасли без ОФЗ, вся облигационная часть, облигационная часть без ОФЗ)
    по бумагам портфеля с полями emitter_id и value."""
    sectors = issuer_sectors() if sectors is None else sectors
    bonds = [p for p in port if p.get("sec_type") in ("bond", "eurobond")]
    mine = sum(p["value"] for p in bonds
               if "ОФЗ" not in (p.get("name") or "").upper() and sectors.get(str(p.get("emitter_id") or "")) == sector)
    return mine, sum(p["value"] for p in bonds), sum(p["value"] for p in bonds if "ОФЗ" not in (p.get("name") or "").upper())


def sector_room_rub(held: float, bond_total: float) -> float:
    """Сколько ещё можно купить, чтобы отрасль осталась ≤15% облигаций (покупка растёт и в отрасли, и в целом)."""
    return (SECTOR_CAP_SHARE * bond_total - held) / (1 - SECTOR_CAP_SHARE)


def issuer_cap(rating: str | None) -> float:
    """Доля портфеля, выше которой на эмитента не покупаем: AAA — 5%, AA+…AA− — 3%, A+…A — 1,5%, A− — 1%."""
    ri = _rating_index((rating or "").replace("−", "-") or None)
    for floor, share in ISSUER_CAP_BY_RATING:
        if ri <= _rating_index(floor):
            return share
    return 0.0


def _rating_index(rating: str | None) -> int:
    from ratings import SCALE
    return SCALE.index(rating) if rating in SCALE else len(SCALE)


def _money(x: float) -> str:
    return f"{x:,.0f}".replace(",", " ")


def _pct(x: float, digits: int = 1) -> str:
    return f"{x:.{digits}f}".replace(".", ",")


_ddmm = cu.ddmm
today_msk = cu.today_msk


# ---------------------------------------------------------------------------------------------------
# Раздел 1. Свободные деньги и когда срабатывает
# ---------------------------------------------------------------------------------------------------

def free_money(
    account: dict[str, Any],
    flows: list[dict[str, Any]],
    today: date,
    *,
    purchases_rub: float = 0.0,
    shorts_value_rub: float = 0.0,
    excluded_isins: set[str] | None = None,
    account_type: str = "broker",
) -> dict[str, Any]:
    """«Свободно» по слагаемым. flows — купоны/погашения из календаря (moex_client.calculate_cashflows).
    Выплата засчитывается, только если дата строго после отчёта и не позже вчерашнего дня, сумма объявлена
    (не оценка) и бумага не в excluded_isins (тревога, «держу после дефолта», дефолт биржи, штуки менялись)."""
    excluded = {i.upper() for i in (excluded_isins or set())}
    report = _d(account.get("report_date"))
    # Тратить на покупки можно только рубли: итог отчёта «cash_rub» включает юани/доллары по курсу отчёта (19.11.2026).
    # Старые снимки счёта без cash_rub_only читаются по cash_rub.
    only = _f(account.get("cash_rub_only"))
    cash = (only if only is not None else _f(account.get("cash_rub"))) or 0.0
    yesterday = today - timedelta(days=1)
    redemptions = coupons = 0.0
    counted, skipped = [], []
    for fl in flows:
        day = _d(fl.get("pay_date"))
        if not report or not day or not (report < day <= yesterday):
            continue
        isin = (fl.get("isin") or "").upper()
        why = ("валютная выплата — рублей она не добавляет" if (fl.get("currency") or "RUB") != "RUB"
               else "сумма не объявлена" if fl.get("estimated")
               else "бумага под тревогой или менялась после отчёта" if isin in excluded else None)
        if why:
            skipped.append({**fl, "why": why})
            continue
        # Ставка года выплаты: декабрьский купон в январе не берёт ещё не вышедший отчёт.
        tax_day = day or today
        amort = _f(fl.get("amort_rub")) or 0.0
        gain_t = fees.tax_rate(account_type, "capital_gain", tax_day)
        redemptions += amort - fees.amort_discount_tax_rub(amort, fl.get("entry_price_pct"), gain_t)
        coupons += (_f(fl.get("coupon_rub")) or 0.0) * fees.tax_keep(account_type, "coupon", tax_day)
        counted.append(fl)
    shorts_reserve = SHORT_RESERVE * max(shorts_value_rub, 0.0)
    fee_reserve = IIS_FEE_RESERVE_RUB if account_type == "iis3" else FEE_RESERVE_RUB
    free = cash + redemptions + coupons - purchases_rub - shorts_reserve - fee_reserve
    return {
        "report_date": report.isoformat() if report else None,
        "cash_rub": round(cash, 2),
        "redemptions_rub": round(redemptions, 2),
        "coupons_net_rub": round(coupons, 2),
        "purchases_rub": round(purchases_rub, 2),
        "shorts_reserve_rub": round(shorts_reserve, 2),
        "fee_reserve_rub": fee_reserve,
        "free_rub": round(max(free, 0.0), 2),  # отрицательное человеку не показываем (порог MIN_FREE_RUB > 0 всё равно не пройден)
        "counted": counted,
        "skipped": skipped,
    }


def big_payments(flows: list[dict[str, Any]], since: date, till: date, excluded_isins: set[str] | None = None,
                 redemptions_only: bool = True, *,
                 account_type: str = "broker", today: date | None = None) -> list[dict[str, Any]]:
    """Крупные выплаты (≥ 10 000 ₽ одной выплатой) с датой в [since, till]."""
    excluded = {i.upper() for i in (excluded_isins or set())}
    out = []
    for fl in flows:
        day = _d(fl.get("pay_date"))
        if (not day or not (since <= day <= till) or fl.get("estimated") or (fl.get("isin") or "").upper() in excluded
                or (fl.get("currency") or "RUB") != "RUB"):
            continue
        row_type = str(fl.get("account_type") or account_type or "broker")
        amort = _f(fl.get("amort_rub")) or 0.0
        amort -= fees.amort_discount_tax_rub(amort, fl.get("entry_price_pct"), fees.tax_rate(row_type, "capital_gain", today))
        coupon = 0.0 if redemptions_only else (_f(fl.get("coupon_rub")) or 0.0) * fees.tax_keep(row_type, "coupon", today)
        amount = amort + coupon
        if amount >= BIG_PAYMENT_RUB:
            out.append({**fl, "amount_rub": amount})
    return sorted(out, key=lambda x: (x["pay_date"], -x["amount_rub"]))


def decide(today: date, money: dict[str, Any], flows: list[dict[str, Any]], last: dict[str, Any] | None,
           excluded_isins: set[str] | None = None) -> dict[str, Any]:
    """Срабатывать ли подбор сегодня. {'run': bool, 'amount_rub', 'basis', 'why'}."""
    report = _d(money.get("report_date"))
    age = (today - report).days if report else None
    yesterday = today - timedelta(days=1)
    payment_key = None
    if not report:
        return {"run": False, "low": True, "why": "отчёта ВТБ нет — ни остатка, ни покупок не знаем"}
    if report and age is not None and age < 0:
        return {"run": False, "why": f"дата отчёта {report} в будущем — ошибка данных"}
    if report and age is not None and age <= REPORT_MAX_AGE_DAYS:
        if money["free_rub"] < MIN_FREE_RUB:
            return {"run": False, "low": True, "why": f"свободно {money['free_rub']:.0f} ₽ < {MIN_FREE_RUB}"}
        amount = min(float(money["free_rub"]), max(float(MIN_POSITION_RUB), float(money["free_rub"]) * SPEND_SHARE))
        basis = "report"
    else:
        used = set((last or {}).get("payments") or [])
        recent = [p for p in big_payments(flows, today - timedelta(days=BIG_PAYMENT_LOOKBACK_DAYS), yesterday, excluded_isins, today=today)
                  if f"{p.get('isin')}|{p.get('pay_date')}" not in used]  # на эту выплату подбор уже был
        if not recent:
            return {"run": False, "low": True, "why": "отчёт старше 14 дней (или его нет), крупных погашений за неделю нет"}
        best = max(recent, key=lambda x: x["amount_rub"])
        # Деньги могли уже уйти: вычитаем покупки после отчёта и запас под шорты (консилиум 13.11)
        left = best["amount_rub"] - money["purchases_rub"] - money["shorts_reserve_rub"]
        if left < BIG_PAYMENT_RUB:
            return {"run": False, "low": True, "why": f"после погашения уже потрачено: осталось {left:.0f} ₽"}
        amount, basis = left * SPEND_SHARE, "payment"
        payment_key = f"{best.get('isin')}|{best.get('pay_date')}"
    last_day = _d((last or {}).get("date"))  # испорченная запись состояния — как будто подбора не было
    if last_day:
        if (today - last_day).days < REPEAT_DAYS:
            new_report = (money.get("report_date") or "") != (last.get("report_date") or "")
            new_pay = big_payments(flows, last_day, yesterday, excluded_isins, redemptions_only=False, today=today)
            new_pay = [p for p in new_pay if _d(p["pay_date"]) and _d(p["pay_date"]) >= last_day
                       and f"{p.get('isin')}|{p.get('pay_date')}" not in set(last.get("payments") or [])]
            if not new_report and not new_pay:
                return {"run": False, "why": f"подбор уже был {last['date']}, нового отчёта и выплат нет"}
    return {"run": True, "amount_rub": amount, "basis": basis, "why": "", "payment_key": payment_key}


def notice_lines(today: date, flows: list[dict[str, Any]], trading_days_ahead: list[str], sent: set[str],
                 excluded_isins: set[str] | None = None) -> list[tuple[str, str]]:
    """За 3 торговых дня до погашения ≥ 10 000 ₽ — одна строка, без вариантов. [(ключ, текст)]."""
    if not trading_days_ahead:
        return []
    horizon = date.fromisoformat(trading_days_ahead[min(NOTICE_TRADING_DAYS, len(trading_days_ahead)) - 1])
    out = []
    for p in big_payments(flows, today + timedelta(days=1), horizon, excluded_isins, today=today):
        key = f"{p.get('isin')}|{p['pay_date']}"
        if key in sent:
            continue
        out.append((key, f"💰 {_ddmm(p['pay_date'])} придут ~{_money(round(p['amount_rub'], -2))} ₽ "
                         f"(погашение {p.get('name') or p.get('isin')}), варианты пришлю на следующий день после выплаты."))
    return out


# ---------------------------------------------------------------------------------------------------
# Раздел 3. Правила по одной бумаге. Каждое возвращает (номер правила, пояснение) или None
# ---------------------------------------------------------------------------------------------------

def static_reject(row: dict[str, Any], today: date, live: bool = False, allow_fx: bool = False,
                  allow_floaters: bool = False) -> tuple[str, str] | None:
    """Правила 1–7 по общей таблице доски. Правило 7 (заявки) — только на живых ценах (live=True).
    allow_fx=True — валютные облигации; allow_floaters=True — чистые флоатеры с привязкой к КС/RUONIA."""
    if db.trading_ended(row.get("ISIN") or row.get("SECID"), today):
        return "2", "Торги выпуском прекращены"
    board = row.get("BOARDID") or ""
    name = f"{row.get('SHORTNAME') or ''} {row.get('SECNAME') or ''}".upper().replace("Ё", "Е")
    fx = allow_fx and is_fx_row(row)
    is_fl = not fx and allow_floaters and is_floater_row(row)
    # 1. Рубли (или валютный номинал с расчётами в рублях — отдельный путь «страховка от рубля»)
    if not fx and (row.get("FACEUNIT") != "SUR" or row.get("CURRENCYID") != "SUR"):
        return "1", f"номинал {row.get('FACEUNIT')}"
    # 2. Тип
    allowed_bt = {FLOATER_BONDTYPE} if is_fl else (ALLOWED_BONDTYPE | ({"Валютная облигация"} if fx else set()))
    allowed_cd = ALLOWED_FLOATER_COUPON_DETAILS if is_fl else ALLOWED_COUPON_DETAILS
    for field, allowed in (("BONDTYPE", allowed_bt),
                           ("COUPON_DETAILS", allowed_cd),
                           ("BONDSUBTYPE", ALLOWED_SUBTYPE), ("FACEVALUE_TYPE", ALLOWED_FACEVALUE_TYPE)):
        if row.get(field) not in allowed:
            return "2", f"{field}={row.get(field)}"
    if str(row.get("SECTYPE")) not in ALLOWED_SECTYPE.get(board, set()):
        return "2", f"SECTYPE={row.get('SECTYPE')} на {board}"
    if board == "TQOB":
        secname = str(row.get("SECNAME") or "")
        if is_fl:
            if not (secname.startswith(OFZ_PREFIX) or secname.startswith(OFZ_FLOATER_PREFIX)):
                return "2", "не ОФЗ-ПД/ОФЗ-ПК"
        elif not secname.startswith(OFZ_PREFIX):
            return "2", "не ОФЗ-ПД"
    if row.get("Y_YIELDDATETYPE") is not None and row.get("Y_YIELDDATETYPE") not in ALLOWED_YIELDDATETYPE:
        return "2", f"доходность к {row.get('Y_YIELDDATETYPE')}"
    # 2а. Структурные ноты: купон меньше 1% (пустой купон НЕ отсекаем — у флоатеров он бывает пуст)
    cp = _f(row.get("COUPONPERCENT"))
    if cp is not None and cp < 1:
        return "2", "купон меньше 1% — структурная нота"
    # 3. Слова в названии
    for word in BAD_NAME_WORDS:
        if word in name + " ":
            return "3", f"«{word.strip()}» в названии"
    # 4. Лот и номинал (у валютных номинал в валюте — 100, 1000, 10 000: цену в рублях считает size по курсу)
    if fx:
        if _f(row.get("LOTSIZE")) != 1 or not (_f(row.get("FACEVALUE")) or 0) > 0:
            return "4", f"лот {row.get('LOTSIZE')}, номинал {row.get('FACEVALUE')}"
    elif _f(row.get("LOTSIZE")) != 1 or _f(row.get("FACEVALUE")) != 1000:
        return "4", f"лот {row.get('LOTSIZE')}, номинал {row.get('FACEVALUE')}"
    # 5. Срок
    horizon, has_put = horizon_date(row)
    if row.get("BONDSUBTYPE") == "До оферты (put)" and not has_put:
        return "5", "пут-оферта без даты"
    if fx and not (horizon and _add_months(today, MIN_HORIZON_MONTHS) <= horizon <= _add_months(today, MAX_HORIZON_MONTHS)):
        # валютные — на всех досках (в том числе ОФЗ в юанях на TQOB): срок до погашения/оферты 0,5–3 года явным фильтром
        return "5", f"валютная: срок до {horizon} вне 0,5–3 лет"
    if horizon and board != "TQOB" and horizon > _add_months(today, MAX_HORIZON_MONTHS):
        # М3, 17.11: длинный срок корпоративной бумаги в среднем не окупается и глубже просаживается (ОФЗ правило не меняет)
        return "5", (f"до погашения или оферты {horizon:%d.%m.%Y} — больше 3 лет: длинные корпоративные облигации "
                     "в среднем не окупают риск (исследование 17.11)")
    if not horizon or horizon < _add_months(today, MIN_HORIZON_MONTHS):
        return "5", f"срок до {horizon}"
    # 6. Колл и цена флоатера
    price = _f(row.get("OFFER")) if live else None
    price = price or _f(row.get("LAST")) or _f(row.get("PREVPRICE"))
    if is_fl and (price is None or price > FLOATER_PRICE_MAX):
        return "6", f"флоатер, цена {price}"
    is_call = bool(_d(row.get("CALLOPTIONDATE"))) or row.get("BONDSUBTYPE") == "До оферты (call)"
    # цена, по которой человек может купить: лучшая продажа + 0,3 п.п. (не только OFFER)
    if is_call and (price is None or price + (PRICE_PAD_PP if live else 0.0) > CALL_PRICE_MAX):
        return "6", f"колл, цена {price}"
    if row.get("BONDSUBTYPE") == "До оферты (call)" and (_d(row.get("OFFERDATE")) or _d(row.get("BUYBACKDATE"))):
        return "6", "у колл-бумаги есть дата выкупа — не понять, чья это оферта"
    # 7. Заявки
    if live:
        offer, bid = _f(row.get("OFFER")), _f(row.get("BID"))
        if not offer or offer <= 0:
            return "7", "нет заявок на продажу"
        if bid is None or bid <= 0 or bid > offer or offer - bid > SPREAD_MAX_PP + 1e-9:  # 0,7 ровно — проходит
            return "7", f"разница цен {None if bid is None else round(offer - bid, 2)}"
    return None


def card_reject(card: dict[str, Any], price: float | None, fx: bool = False,
                allow_floaters: bool = False) -> tuple[str, str] | None:
    """Правила 8–9 по карточке бумаги ISS. Поля отсутствуют — исключаем."""
    if not card:
        return "8", "нет карточки"
    if str(card.get("TYPE")) not in ALLOWED_CARD_TYPE:
        return "2", f"TYPE={card.get('TYPE')}"
    allowed_bt = ALLOWED_BONDTYPE | ({"Валютная облигация"} if fx else set()) | ({FLOATER_BONDTYPE} if (not fx and allow_floaters) else set())
    if card.get("BOND_TYPE") not in allowed_bt:  # поле есть у всех облигаций (проверено 12.11)
        return "2", f"BOND_TYPE={card.get('BOND_TYPE')}"
    if str(card.get("AMORTBOND") or "0") != "0":
        return "2", "амортизация"
    if str(card.get("ISQUALIFIEDINVESTORS")) != "0":
        return "8", "для квалов"
    if str(card.get("HASDEFAULT")) != "0" or str(card.get("HASTECHNICALDEFAULT")) != "0":
        return "8", "признак дефолта"
    if str(card.get("HIGHRISK") or "0") != "0":
        return "8", "биржа: повышенный риск"
    if str(card.get("EARLYREPAYMENT") or "0") != "0" and (price is None or price > CALL_PRICE_MAX):
        return "6", f"досрочное погашение, цена {price}"
    if not card.get("EMITTER_ID"):
        return "9", "эмитент не определён"
    return None


def fx_card_reject(card: dict[str, Any], sovereign: bool) -> tuple[str, str] | None:
    """Валютная бумага: без проспекта в карточке ISS условия выплат (в рублях по курсу ЦБ или в валюте) не проверить —
    исключаем (проверка 18.11: так отпали «замещающие» ГазКЗ и ЭНплГ1РС10). Госбумаге проспект не нужен."""
    if not sovereign and str(card.get("HASPROSPECTUS") or "0") != "1":
        return "2", "валютная бумага без проспекта в карточке — условия выплат не проверить"
    return None


def liquidity_reject(liq: dict[str, Any] | None) -> tuple[str, str] | None:
    if not liq or liq.get("avg_value_rub") is None:
        return "10", "нет истории торгов"
    if liq["avg_value_rub"] < LIQ_MIN_AVG_RUB or liq["days_with_trades"] < LIQ_MIN_DAYS:
        return "10", f"оборот {liq['avg_value_rub'] / 1e6:.2f} млн, дней со сделками {liq['days_with_trades']}"
    return None


def rating_reject(kind: str, rating_row: dict[str, Any] | None, floor: str | None = None,
                  sovereign: bool = False) -> tuple[str, str] | None:
    if kind == "ofz" or (kind == "fx" and sovereign):
        return None
    floor = FX_RATING_FLOOR if kind == "fx" else (floor or RATING_FLOOR)
    if rating_row is None:
        return "11", "рейтинг ещё не собран"
    rating = rating_row.get("rating")
    if not rating:
        return "11", "рейтинга нет"
    if _rating_index(rating) > _rating_index(floor):
        return "11", f"рейтинг {rating}"
    return None


def tr30(bars: list[dict[str, Any]], today: date) -> float | None:
    """Полная доходность за 30 календарных дней по цепочке tr (market_history), %."""
    if not bars:
        return None
    from market_history import bar_on_or_before
    i = bar_on_or_before(bars, (today - timedelta(days=FALLING_DAYS)).isoformat())
    if i is None or not bars[i].get("tr") or not bars[-1].get("tr"):
        return None
    if (today - date.fromisoformat(bars[-1]["trade_date"])).days > 7:
        return None  # история оборвалась — не знаем, что с ценой сейчас
    return (bars[-1]["tr"] / bars[i]["tr"] - 1) * 100


# ---------------------------------------------------------------------------------------------------
# Правило 13б — резкое падение (блокировки хранятся в agent_state и переживают перезапуск)
# ---------------------------------------------------------------------------------------------------

def tr_last_n(bars: list[dict[str, Any]], today: date, n: int = SHARP_DROP_DAYS) -> float | None:
    """Полная доходность за последние n торговых баров (по цепочке tr), %. Как tr30, но окно в барах."""
    if len(bars) <= n or not bars[-1].get("tr") or not bars[-1 - n].get("tr"):
        return None
    if (today - date.fromisoformat(bars[-1]["trade_date"])).days > 7:
        return None  # история оборвалась
    return (bars[-1]["tr"] / bars[-1 - n]["tr"] - 1) * 100


def drop_block_until(day: date) -> date:
    return cu.add_trading_days(day, SHARP_DROP_BLOCK_DAYS)


def load_drop_blocks(today: date) -> dict[str, dict[str, Any]]:
    """Действующие блокировки (последний день блокировки включительно ≥ сегодня)."""
    raw = db.get_state(STATE_DROP_BLOCKS) or {}
    return {k: v for k, v in raw.items() if isinstance(v, dict) and v.get("until") and v["until"] >= today.isoformat()}


def add_drop_blocks(new: list[dict[str, Any]], today: date) -> None:
    """Записывает новые блокировки; уже действующая по той же бумаге не продлевается (срок — от первого падения)."""
    if not new:
        return
    blocks = load_drop_blocks(today)
    for b in new:
        blocks.setdefault(b["secid"], {k: v for k, v in b.items() if k != "secid"})
    db.set_state(STATE_DROP_BLOCKS, blocks)
    default_risk.invalidate_tainted_cache()


def drop_phrase(b: dict[str, Any]) -> str:
    when = "за день" if b.get("kind") == "day" else f"за {SHARP_DROP_DAYS} торговых дней"
    return f"{b.get('name') or b.get('isin')} — резкое падение −{abs(b.get('pct') or 0):.0f}% {when}, причина неизвестна"


def drop_blocked_view(today: date | None = None) -> list[dict[str, Any]]:
    """Для сайта: [{secid, isin, emitter_id, until (ДД.ММ), text}] по действующим блокировкам."""
    today = today or today_msk()
    out = []
    for secid, b in sorted(load_drop_blocks(today).items(), key=lambda kv: kv[1]["from"]):
        out.append({"secid": secid, "isin": b.get("isin"), "emitter_id": b.get("emitter_id"), "from": b["from"],
                    "until": cu.ddmm(date.fromisoformat(b["until"])), "text": drop_phrase(b)})
    return out


# ---------------------------------------------------------------------------------------------------
# Шаг А — ночью: список кандидатов
# ---------------------------------------------------------------------------------------------------

def is_fx_row(row: dict[str, Any]) -> bool:
    """Номинал в валюте (USD/CNY/EUR), торги за рубли."""
    return row.get("FACEUNIT") in FX_UNITS and row.get("CURRENCYID") == "SUR"


def _kind(row: dict[str, Any]) -> str:
    if is_fx_row(row):
        return "fx"
    return "ofz" if row.get("BOARDID") == "TQOB" else "corp"


def ensure_cards(secids: list[tuple[str, str | None]], pause: float = 0.2, log: Callable[[str], None] = print) -> dict[str, dict[str, Any]]:
    """Карточки ISS из кэша (30 дней), недостающие — с паузой. Возвращает {secid: card}."""
    from moex_client import get_security_card
    cached = db.get_bond_cards()
    now = datetime.now(timezone.utc)
    out = {}
    fetched = 0
    for secid, isin in secids:
        row = cached.get(secid)
        if row and now - datetime.fromisoformat(row["fetched_at"]) < timedelta(days=CARD_TTL_DAYS):
            out[secid] = row["card"]
            continue
        try:
            if fetched:
                time.sleep(pause)
            card = get_security_card(secid)
            fetched += 1
        except Exception as exc:  # noqa: BLE001
            log(f"[bond_picker] карточка {secid}: {exc}")
            continue
        db.save_bond_card(secid, isin, card)
        out[secid] = card
    return out


def portfolio_cards(portfolio: list[dict[str, Any]], log: Callable[[str], None] = print) -> None:
    """EMITTER_ID для бумаг портфеля (лимит на эмитента считается по нему)."""
    ids = [((p.get("secid") or p.get("isin")), p.get("isin")) for p in portfolio if p.get("secid") or p.get("isin")]
    ensure_cards(ids, log=log)


def build_universe(today: date | None = None, *, rating_pages: int | None = None, pause: float = 0.2,
                   log: Callable[[str], None] = print) -> dict[str, Any]:
    """Шаг А. Продолжаемо: карточки, рейтинги и история кэшируются, повторный запуск докачивает недостающее."""
    import market_history
    import ratings
    from moex_client import fetch_board, get_bond_liquidity, get_trading_days

    today = today or today_msk()
    rows = fetch_board("TQCB") + fetch_board("TQOB")
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        horizon, _ = horizon_date(r)
        out[r["SECID"]] = {"secid": r["SECID"], "isin": r.get("ISIN"), "board": r.get("BOARDID"), "name": r.get("SHORTNAME"),
                           "kind": _kind(r), "horizon_date": horizon.isoformat() if horizon else None,
                           "reject_rule": None, "reject_note": None}
        rej = static_reject(r, today, allow_fx=True, allow_floaters=True)
        if rej:
            out[r["SECID"]].update(reject_rule=rej[0], reject_note=rej[1])
    by_secid = {r["SECID"]: r for r in rows}

    def alive() -> list[str]:
        return [s for s, u in out.items() if u["reject_rule"] is None]

    log(f"[bond_picker] шаг А: {len(rows)} бумаг на досках, после правил 1–6: {len(alive())}")
    cards = ensure_cards([(s, out[s]["isin"]) for s in alive()], pause=pause, log=log)
    for s in alive():
        price = _f(by_secid[s].get("LAST")) or _f(by_secid[s].get("PREVPRICE"))
        rej = card_reject(cards.get(s) or {}, price, fx=out[s]["kind"] == "fx", allow_floaters=True)
        if not rej and out[s]["kind"] == "fx":
            rej = fx_card_reject(cards.get(s) or {}, out[s]["board"] == "TQOB")
        out[s]["emitter_id"] = str((cards.get(s) or {}).get("EMITTER_ID") or "") or None
        out[s]["issue_date"] = (cards.get(s) or {}).get("STARTDATEMOEX") or (cards.get(s) or {}).get("ISSUEDATE") or None
        if rej:
            out[s].update(reject_rule=rej[0], reject_note=rej[1])
    try:
        portfolio_cards(db.get_portfolio(), log=log)
    except Exception as exc:  # noqa: BLE001
        log(f"[bond_picker] карточки портфеля: {exc}")
    log(f"[bond_picker] после правил 8–9: {len(alive())}")

    # 11. Рейтинги — для всех выживших 1–9 (до ликвидности: правилу 13а нужны и неликвидные выпуски эмитента)
    corp = [out[s]["isin"] for s in alive() if out[s]["isin"]
            and (out[s]["kind"] == "corp" or (out[s]["kind"] == "fx" and out[s]["board"] != "TQOB"))]
    pages = ratings.refresh_for(corp, max_pages=rating_pages if rating_pages is not None else ratings.CANDIDATE_PAGES_PER_RUN)
    fresh = ratings.fresh_for(corp)
    corp_only = [out[s]["isin"] for s in alive() if out[s]["kind"] == "corp" and out[s]["isin"]]
    coverage = (sum(1 for i in corp_only if i in fresh) / len(corp_only)) if corp_only else 1.0   # охват — по рублёвым: валютные без рейтинга подбор не выключают
    for s in alive():
        u = out[s]
        row = fresh.get(u["isin"])
        if row:
            u["rating"], u["rating_details"] = row.get("rating"), row.get("details")
        rej = rating_reject(u["kind"], row, sovereign=u["board"] == "TQOB")
        if rej:
            u.update(reject_rule=rej[0], reject_note=rej[1])
    log(f"[bond_picker] рейтинги: запрошено {pages} страниц, собрано {coverage:.0%}; после правила 11: {len(alive())}")

    # 10. Ликвидность. Отсечённые только ею (reject_rule='10', рейтинг есть) остаются «тенью» для правила 13а
    days = get_trading_days(LIQ_DAYS, today)
    if len(days) < LIQ_DAYS:
        raise RuntimeError(f"календарь биржи: {len(days)} дней вместо {LIQ_DAYS} — список кандидатов не обновляем")
    liq_failed = 0
    liq_checked = len(alive())
    for n, s in enumerate(alive()):
        if n:
            time.sleep(pause)
        try:
            liq = get_bond_liquidity(s, out[s]["board"], days)
        except Exception as exc:  # noqa: BLE001
            log(f"[bond_picker] ликвидность {s}: {exc}")
            liq = None
            liq_failed += 1
        out[s]["avg_value_rub"] = liq.get("avg_value_rub") if liq else None
        out[s]["days_with_trades"] = liq.get("days_with_trades") if liq else None
        rej = liquidity_reject(liq)
        if rej:
            out[s].update(reject_rule=rej[0], reject_note=rej[1])
    log(f"[bond_picker] после правила 10: {len(alive())}")

    # История для правила 13 (полная доходность за 30 дней): прошедшие и «тень» правила 13а
    start = (today - timedelta(days=FALLING_DAYS + 30)).isoformat()
    try:
        bench_bars = market_history.get_series(CORP_INDEX, "index", start=start)
        bench = tr30(bench_bars, today)
    except Exception as exc:  # noqa: BLE001
        log(f"[bond_picker] индекс {CORP_INDEX}: {exc}")
        bench_bars, bench = [], None
    bench5 = tr_last_n(bench_bars, today)
    if bench5 is None:
        log(f"[bond_picker] 13б: нет индекса {CORP_INDEX} за {SHARP_DROP_DAYS} торговых дней — ночной признак не считаю")
    new_blocks: list[dict[str, Any]] = []
    shadow = [x for x, u in out.items() if u["reject_rule"] == "10" and u["kind"] == "corp" and u.get("rating")]
    for n, s in enumerate([x for x in alive() if out[x]["kind"] == "corp" or (out[x]["kind"] == "fx" and out[x]["board"] != "TQOB")] + shadow):
        if n:
            time.sleep(pause)
        bars: list[dict[str, Any]] = []
        try:
            bars = market_history.get_series(s, "bond", start=start)
            out[s]["tr30_pct"] = tr30(bars, today)
        except Exception as exc:  # noqa: BLE001
            log(f"[bond_picker] история {s}: {exc}")
            out[s]["tr30_pct"] = None
        fx = out[s]["kind"] == "fx"
        out[s]["bench_tr30_pct"] = None if fx else bench
        # 13б: за 5 торговых дней хуже индекса на 3 п.п. и более — блокировка от дня последнего бара (ОФЗ и суверенные сюда не попадают)
        tr5 = tr_last_n(bars, today)
        benchmark = 0.0 if fx else bench5
        if tr5 is not None and benchmark is not None and tr5 - benchmark <= -SHARP_DROP_PP:
            first = date.fromisoformat(bars[-1]["trade_date"])
            if drop_block_until(first) >= today:
                new_blocks.append({"secid": s, "isin": out[s]["isin"], "emitter_id": out[s].get("emitter_id"), "name": out[s]["name"],
                                   "kind": "5d", "pct": round(tr5 - benchmark, 2), "from": first.isoformat(),
                                   "until": drop_block_until(first).isoformat()})
                comparison = " в валюте номинала" if fx else f" против индекса {benchmark:+.2f}%"
                log(f"[bond_picker] 13б: {s} за {SHARP_DROP_DAYS} торговых дней {tr5:+.2f}%{comparison}")
    add_drop_blocks(new_blocks, today)
    if new_blocks:
        try:
            import scout
            scout.run_drop_detective(new_blocks, db.get_portfolio(), today=today)
        except Exception as exc:  # noqa: BLE001
            log(f"[bond_picker] детектив просадки: {exc}")

    db.replace_bond_universe(out.values())
    counts: dict[str, int] = {}
    for u in out.values():
        counts[u["reject_rule"] or "прошли"] = counts.get(u["reject_rule"] or "прошли", 0) + 1
    summary = {"date": today.isoformat(), "total": len(rows), "passed": len(alive()), "counts": counts,
               "ratings_coverage": round(coverage, 3), "ratings_pages": pages}
    corp_passed = sum(1 for s in alive() if out[s]["kind"] == "corp")
    if liq_failed > 0.2 * max(liq_checked, 1) or corp_passed < MIN_UNIVERSE_CORP:
        # история торгов не отвечала или выжило подозрительно мало — не выдаём «подходящих нет» по сбою
        summary["invalid"] = True
        log(f"[bond_picker] список кандидатов недействителен: прошло {corp_passed}, сбоев истории {liq_failed}")
        db.set_state(STATE_UNIVERSE, {**summary, "date": None})
        return summary
    db.set_state(STATE_UNIVERSE, summary)
    log(f"[bond_picker] шаг А готов: прошли {len(alive())} из {len(rows)}")
    return summary


# ---------------------------------------------------------------------------------------------------
# Шаг Б — в момент подбора
# ---------------------------------------------------------------------------------------------------

def _median_steps(cands: list[dict[str, Any]]) -> dict[str, tuple[float, int]]:
    by: dict[str, list[float]] = {}
    for c in cands:
        if c["kind"] == "corp" and c.get("premium") is not None:
            by.setdefault(c["rating"], []).append(c["premium"])
    return {k: (statistics.median(v), len(v)) for k, v in by.items()}


def _reference_median(rating: str, steps: dict[str, tuple[float, int]]) -> tuple[float, str] | None:
    """Медиана своей ступени; в ступени меньше 5 бумаг — соседняя ступень ниже (для A− — ступень A).
    Дальше по шкале не идём (описание): нет — бумагу исключаем."""
    from ratings import SCALE
    floor = SCALE.index(RATING_FLOOR)
    i = SCALE.index(rating)
    order = [i, i + 1 if i < floor else i - 1]
    for j in order:
        med = steps.get(SCALE[j])
        if med and med[1] >= PREMIUM_STEP_MIN_COUNT:
            return med[0], SCALE[j]
    return None


def select(board_rows: list[dict[str, Any]], universe: list[dict[str, Any]], ctx: dict[str, Any],
           log: Callable[[str], None] = print, *, rotation: bool = False,
           apply_mutes: bool = True) -> dict[str, Any]:
    """Шаг Б: правила 7, 12–16 на живых ценах. ctx — см. build_context(). Возвращает
    {'ranked': [...корпоративные по порядку], 'ofz': [...], 'rejected': [{..., 'rule', 'note'}], 'counts': {...}}."""
    today: date = ctx["today"]
    live = {r["SECID"]: r for r in board_rows}
    curve = ofz_curve(board_rows)
    rejected: list[dict[str, Any]] = []
    counts: dict[str, int] = {}

    raw_tainted = ctx.get("tainted")
    if raw_tainted is None:
        raw_tainted = default_risk.tainted_issuers(today=today)
    unified_tainted = {
        "isins": set(raw_tainted.get("isins") or set()),
        "secids": set(raw_tainted.get("secids") or set()),
        "emitter_ids": set(raw_tainted.get("emitter_ids") or set()),
        "inns": set(raw_tainted.get("inns") or set()),
        "issuer_keys": set(raw_tainted.get("issuer_keys") or set()),
        "reasons": dict(raw_tainted.get("reasons") or {}),
    }
    for u in universe:
        if u.get("emitter_id") and default_risk.tainted_reason(u, unified_tainted, today=today):
            eid = str(u["emitter_id"])
            unified_tainted["emitter_ids"].add(eid)
            unified_tainted["reasons"].setdefault(f"e:{eid}", "эмитент в тихом карандаше")

    def reject(c: dict[str, Any], rule: str, note: str) -> None:
        counts[rule] = counts.get(rule, 0) + 1
        rejected.append({**c, "rule": rule, "note": note})

    def prepare(u: dict[str, Any], silent: bool) -> dict[str, Any] | None:
        """Живые цены и правила 1–9 на них. silent — «тень» правила 13а: отсев не считаем."""
        drop = (lambda *_: None) if silent else reject
        row = live.get(u["secid"])
        c = {**u, "shadow": silent}
        if not row:
            drop(c, "7", "нет на доске сейчас")
            return None
        c["row"] = row
        rej = static_reject(row, today, live=True, allow_fx=True, allow_floaters=True)
        if rej:
            drop(c, *rej)
            return None
        y, why = exchange_yield(row)
        if y is None:
            drop(c, "2", why)
            return None
        fx = c.get("kind") == "fx" or is_fx_row(row)
        is_fl = not fx and is_floater_row(row)
        c["kind"] = "fx" if fx else c.get("kind")
        c["is_floater"] = is_fl
        c["sovereign"] = fx and (row.get("BOARDID") == "TQOB")
        # У валютной бумаги доходность — в валюте: «премии к ОФЗ» нет (рублёвая кривая ей не пара)
        c.update(yield_pct=y, shown_yield=shown_yield(row), shown_yield_exact=_shown_yield_exact(row),
                 premium=None if fx else premium_pp(row, curve),
                 duration_days=_f(row.get("Y_DURATION")), offer=_f(row.get("OFFER")), bid=_f(row.get("BID")),
                 price_pct=_f(row.get("OFFER")) or _f(row.get("Y_PRICE")),
                 coupon_pct=_f(row.get("COUPONPERCENT")),
                 accrued=_f(row.get("ACCRUEDINT")),
                 offer_qty=_f(row.get("OFFERDEPTH")) or _f(row.get("OFFERDEPTHT")),
                 has_put=horizon_date(row)[1])
        if c["shown_yield"] is None:
            drop(c, "2", "нет дюрации")
            return None
        if is_fl and c["shown_yield"] <= 0:
            drop(c, "2", "доходность флоатера ≤ 0")
            return None
        if fx:
            rate = (ctx.get("fx_rates") or {}).get(row.get("FACEUNIT"))
            if not rate or rate <= 0:
                drop(c, "2", f"нет курса {row.get('FACEUNIT')}")
                return None
            info = (ctx.get("fx_rate_info") or {}).get(row.get("FACEUNIT")) or {}
            c.update(fx_rate=rate, fx_unit=row.get("FACEUNIT"), face_value=_f(row.get("FACEVALUE")),
                     fx_rate_source=info.get("source"), fx_rate_date=info.get("date"),
                     face_rub=(_f(row.get("FACEVALUE")) or 0.0) * rate * (1 + FX_RATE_PAD))
        if c["accrued"] is None or c["accrued"] < 0:
            drop(c, "2", "НКД неизвестен")
            return None
        if "cards" in ctx:
            card = ctx["cards"].get(c["secid"])
            if card and card.get("fetched_at") and (datetime.now(timezone.utc) - datetime.fromisoformat(
                    card["fetched_at"])).days > CARD_TTL_DAYS:
                card = None  # карточка старше 30 дней (шаг А её не обновил) — признаки дефолта могли устареть
            rej = card_reject(card["card"] if card else {}, c["offer"] + PRICE_PAD_PP, fx=fx, allow_floaters=not fx)
            if not rej and fx:
                rej = fx_card_reject(card["card"] if card else {}, c["sovereign"])
            if not c.get("issue_date") and card and isinstance(card.get("card"), dict):
                c["issue_date"] = card["card"].get("STARTDATEMOEX") or card["card"].get("ISSUEDATE") or None
        else:
            rej = None
        if rej:
            drop(c, *rej)
            return None
        return c

    cands = [c for c in (prepare(u, False) for u in universe if not u.get("reject_rule")) if c]
    # «Тень»: корпоративные, отсечённые только ликвидностью (прошли 1–9 и 11) — для правила 13а
    shadow = [c for c in (prepare(u, True) for u in universe
                          if u.get("reject_rule") == "10" and u.get("kind") == "corp" and u.get("rating")) if c]

    # 12. Подозрительно доходные (медиана ступени — среди прошедших 1–11, без явных ошибок данных; отдельно фикс и флоатеры)
    steps = _median_steps([c for c in cands if not c.get("is_floater") and c["premium"] is not None
                           and -BELOW_OFZ_MAX_PP <= c["premium"] <= PREMIUM_MAX_PP])
    floater_steps = _median_steps([c for c in cands if c.get("is_floater") and c["premium"] is not None
                                   and -BELOW_OFZ_MAX_PP <= c["premium"] <= PREMIUM_MAX_PP])

    def rule_12_13(c: dict[str, Any]) -> tuple[str, str, bool] | None:
        """(правило, пояснение, бросает ли тень на весь эмитент). Нехватка данных и цена ниже ОФЗ (сбой котировки)
        исключают саму бумагу, но эмитента целиком не исключают."""
        if c["kind"] == "fx":
            # У валютной бумаги проверяем собственную доходность в валюте номинала.
            tr = c.get("tr30_pct")
            if not c.get("sovereign") and tr is not None and tr < -FALLING_MAX_PP:
                return "13", f"за 30 дней {tr:+.2f}% в валюте номинала", False   # эмитента целиком не гасим
            return None
        is_fl = bool(c.get("is_floater"))
        if c["premium"] is None and not is_fl:
            return "12", "премия к ОФЗ неизвестна", False
        if c["kind"] != "corp":
            return None
        if c["premium"] is not None:
            if c["premium"] < -BELOW_OFZ_MAX_PP:
                log(f"[bond_picker] возможная ошибка данных: {c['secid']} премия {c['premium']:.2f} п.п.")
                return "12", f"премия {c['premium']:.2f} п.п. — ниже ОФЗ больше чем на 1,5 (ошибка данных?)", False
            if c["premium"] > PREMIUM_MAX_PP:
                log(f"[bond_picker] высокая премия — кредитный риск: {c['secid']} премия {c['premium']:.2f} п.п.")
                return "12", f"премия {c['premium']:.2f} п.п. > 8 — высокая премия, кредитный риск", True
            ref = _reference_median(c["rating"], floater_steps if is_fl else steps)
            if ref is None:
                if not is_fl:
                    return "12", "мало бумаг для сравнения", False
            else:
                c["median_pp"], c["median_step"] = ref
                if c["premium"] > ref[0] + PREMIUM_OVER_MEDIAN_PP:
                    return "12", f"премия {c['premium']:.2f} > медиана {ref[1]} {ref[0]:.2f} + {_pct(PREMIUM_OVER_MEDIAN_PP)}", True
        tr, bench = c.get("tr30_pct"), c.get("bench_tr30_pct")
        if tr is None or bench is None:
            return "13", "нет истории за 30 дней", False
        if tr - bench < -FALLING_MAX_PP:
            return "13", f"за 30 дней {tr:+.2f}% против индекса {bench:+.2f}%", True
        return None

    tainted: dict[str, dict[str, Any]] = {}   # группа эмитента → выпуск, из-за которого исключён целиком
    # 13б. Резкое падение: действующие блокировки (в т.ч. по выпускам, которых сейчас нет на доске — эмитент всё равно закрыт)
    blocks = ctx.get("drop_blocks") or {}
    for b in blocks.values():
        g = ctx["group_of"]({"emitter_id": b.get("emitter_id"), "name": b.get("name")})
        tainted.setdefault(g, {"name": b.get("name"), "rule": "13б", "note": drop_phrase(b)})
    idx_change = ctx.get("index_change_pct")
    if idx_change is None:
        idx_change = 0.0
        log("[bond_picker] 13б: живого изменения индекса нет — считаю индекс 0")
    new_drops: list[dict[str, Any]] = []
    valtoday_missing_logged: list[bool] = []   # «нет VALTODAY» пишем в лог один раз за прогон

    def rule_13b(c: dict[str, Any]) -> tuple[str, str, bool] | None:
        if c["kind"] not in ("corp", "fx") or c.get("sovereign"):
            return None
        b = blocks.get(c["secid"])
        if b:
            return "13б", drop_phrase(b), True
        row = c.get("row") or {}
        last, prev = _f(row.get("LAST")) or _f(row.get("WAPRICE")), _f(row.get("PREVPRICE"))
        if not last or not prev:
            return None   # живой цены нет — за день правило не применяется
        valtoday = _f(row.get("VALTODAY"))
        if valtoday is None:
            if not valtoday_missing_logged:
                valtoday_missing_logged.append(True)
                log("[bond_picker] 13б: в строках доски нет оборота за сегодня (VALTODAY) — проверку «за день» пропускаю")
            return None
        if valtoday < SHARP_DROP_MIN_VALTODAY_RUB:
            return None   # тонкий выпуск: одна сделка двигает цену, это не сигнал
        # Цена в % от номинала без НКД: купон на ней не виден, при амортизации обе цены считаются от своего номинала
        fx = c["kind"] == "fx"
        change = (last / prev - 1) * 100 - (0.0 if fx else idx_change)
        if change > -SHARP_DROP_PP:
            return None
        nb = {"secid": c["secid"], "isin": c.get("isin"), "emitter_id": c.get("emitter_id"), "name": c.get("name"),
              "kind": "day", "pct": round(change, 2), "from": today.isoformat(), "until": drop_block_until(today).isoformat()}
        new_drops.append(nb)   # и «тень» (отсечённая только ликвидностью) блокирует: эмитент тот же
        units = "% в валюте номинала" if fx else " п.п. к индексу"
        log(f"[bond_picker] 13б: {c['secid']} за день {change:+.2f}{units} (цена {last} против {prev})")
        return "13б", drop_phrase(nb), True

    passed = []
    for c in cands + shadow:
        verdict = rule_13b(c) or rule_12_13(c)
        if c["kind"] == "corp" and not (verdict and verdict[2]):
            tr, bench = c.get("tr30_pct"), c.get("bench_tr30_pct")   # падение видно и без премии
            if tr is not None and bench is not None and tr - bench < -FALLING_MAX_PP:
                verdict = ("13", f"за 30 дней {tr:+.2f}% против индекса {bench:+.2f}%", True)
        if verdict and verdict[2]:
            tainted.setdefault(ctx["group_of"](c), {**c, "rule": verdict[0], "note": verdict[1]})
        if c["shadow"]:
            continue
        if verdict:
            reject(c, verdict[0], verdict[1])
            continue
        passed.append(c)

    # 13а. Эмитент целиком
    cands, passed = passed, []
    for c in cands:
        bad = tainted.get(ctx["group_of"](c)) if c["kind"] in ("corp", "fx") and not c.get("sovereign") else None
        if bad:
            reject(c, "13а", f"выпуск {bad.get('name')} отсечён правилом {bad['rule']}: {bad['note']}")
            continue
        passed.append(c)

    # 17. Риск дефолта (15.11, docs/results/bond-default-classes-results.md): «двойной риск» и «высокая премия» не
    # предлагаем — и бумагам с рейтингом A− и выше. Одиночный «мелкий эмитент» — не запрет (решение 16.11.2026: исследованием
    # не доказан). Нет данных о долге — по долгу не отсекаем.
    debts = ctx.get("debts") or {}
    cands, passed = passed, []
    for c in cands:
        cls = None
        if c["kind"] == "corp":
            debt = debts.get(str(c.get("emitter_id") or ""))
            cls = default_risk.classify(debt, c["premium"])
        if cls:
            c["risk_class"] = cls["code"]
            reject(c, "17", f"{cls['reason']} (долг {debt if debt is not None else 'нет данных'} млрд ₽, "
                            f"премия {c['premium'] if c['premium'] is not None else 'нет данных'} п.п.)")
            continue
        passed.append(c)

    # 14–16
    cands, passed = passed, []
    has_tainted_inns = bool(unified_tainted.get("inns"))
    for c in cands:
        # Общая доска БС+ИИС. Дешёвый лот может поместиться в остаток лимита.
        min_room = MIN_POSITION_RUB
        if ctx.get("iis_coupon_lots") and not rotation and (c["kind"] == "corp" or c.get("is_floater")):
            min_room = _rub_lot_cost(c)
        if c["kind"] == "corp" or (c["kind"] == "fx" and not c.get("sovereign")):
            problem = ctx["issuer_problem"](c)
            if problem:
                reject(c, "14", problem)
                continue
            if has_tainted_inns:
                import fns_debt
                c_inn = c.get("inn") or fns_debt.inn_for_item(c)
            else:
                c_inn = c.get("inn")
            taint_why = default_risk.tainted_reason(c, unified_tainted, today=today, inn=c_inn)
            if taint_why:
                reject(c, "14", taint_why)
                continue
            c["group"] = ctx["group_of"](c)
            cap = issuer_cap(c.get("rating"))
            debt = debts.get(str(c.get("emitter_id") or ""))
            small_debt = debt is not None and debt < default_risk.SMALL_DEBT_BN   # мелкий эмитент: предел вдвое меньше (М3, 17.11)
            if small_debt:
                cap *= SMALL_DEBT_CAP_FACTOR
            c["held_rub"] = ctx["group_value"](c["group"], c)
            c["issuer_debt_bn"] = debt
            c["issuer_cap_rub"] = cap * ctx["portfolio_total"]
            room = cap * ctx["portfolio_total"] - c["held_rub"]
            c["room_rub"] = c["issuer_room_rub"] = room
            if room < min_room:
                reject(c, "15", f"до потолка {cap * 100:g}% на эмитента осталось {room:.0f} ₽"
                       + (" (у эмитента мелкий долг на бирже — предел вдвое меньше)" if small_debt else ""))
                continue
            sector = ctx["sector_of"](c) if ctx.get("sector_of") else None
            if sector and not rotation:  # потолок отрасли: не больше 15% облигационной части (ОФЗ не считаются)
                held_sec, bonds_total, corp_total = ctx["sector_state"](sector)
                sec_room = sector_room_rub(held_sec, bonds_total)
                if corp_total >= SECTOR_MIN_BASE_RUB and sec_room < min_room:
                    share = held_sec / bonds_total * 100 if bonds_total else 0.0
                    reject(c, "15", f"отрасль «{sector}» уже {share:.0f}% облигаций, больше 15% в одну отрасль не кладём")
                    continue
                if corp_total >= SECTOR_MIN_BASE_RUB:
                    c["sector"], c["sector_room_rub"] = sector, sec_room   # общий остаток отрасли на всю выдачу (assemble)
                    if bonds_total > 0:
                        c["sector_share"] = held_sec / bonds_total
                    c["room_rub"] = min(room, sec_room)
            if ctx.get("bear_regime") and c.get("kind") == "corp" and _rating_index(c.get("rating")) > _rating_index(BEAR_RATING_FLOOR):
                reject(c, "11", f"медвежий режим: берём не ниже {BEAR_RATING_FLOOR} (рейтинг {c.get('rating')})")
                continue
            low_state = ctx.get("low_state")
            if low_state and not rotation and _below_aa_minus(c.get("rating")):  # общий потолок: ниже AA− — не больше 30% облигационной части
                low_held, bonds_total, corp_total = low_state
                low_room = (LOW_RATING_CAP_SHARE * bonds_total - low_held) / (1 - LOW_RATING_CAP_SHARE)
                if corp_total >= SECTOR_MIN_BASE_RUB:
                    if low_room < min_room:
                        share = low_held / bonds_total * 100 if bonds_total else 0.0
                        reject(c, "15", f"облигации с рейтингом ниже AA− уже {share:.0f}% облигаций, больше 30% не кладём "
                                        "(исследование 17.11: этот риск не окупается)")
                        continue
                    c["low_room_rub"] = low_room
                    c["room_rub"] = min(c["room_rub"], low_room)
        else:
            # У государства потолка нет, но сумму на одну ОФЗ держим в тех же 5% (докупка — с учётом уже купленного)
            same = sum(p["value"] for p in ctx.get("port", []) if (p.get("isin") or "").upper() == (c.get("isin") or "").upper())
            c["group"], c["room_rub"] = f"ofz:{c['secid']}", ISSUER_LIMIT_SHARE * ctx["portfolio_total"] - same
            c["held_rub"] = 0.0
            c["issuer_cap_rub"] = ISSUER_LIMIT_SHARE * ctx["portfolio_total"]
            if c["room_rub"] < min_room:
                reject(c, "15", f"ОФЗ уже на {same:.0f} ₽ — больше 5% портфеля в один выпуск не кладём")
                continue
        # Эта же бумага уже есть — «Докупить» (на сайте и в Telegram)
        isin = (c.get("isin") or "").upper()
        c["held_same"] = bool(isin) and any((p.get("isin") or "").upper() == isin for p in ctx.get("port", []))
        if apply_mutes and isin in ctx["mutes"]:
            reject(c, "16", "«Не надо»")
            continue
        # Единая система приоритетов (priority_score v2): база — непрерывный net_yield,
        # разделение на intrinsic_score (качество/ликвидность/оферта) и portfolio_penalty (held, отрасль).
        iss_d = _d(c.get("issue_date"))
        is_new = c.get("kind") == "corp" and iss_d is not None and 0 <= (today - iss_d).days <= NEW_ISSUE_DAYS
        c["new_issue"] = is_new
        c["intrinsic_score"], c["portfolio_penalty"], c["rank_yield"], c["rank_factors"] = priority_breakdown(
            c, today, girbo_cache=ctx.setdefault("_girbo_cache", {})
        )
        passed.append(c)

    corp = sorted([c for c in passed if c["kind"] == "corp"], key=_corp_key)
    ofz = sorted([c for c in passed if c["kind"] == "ofz"], key=lambda c: c.get("horizon_date") or "9999")
    fx = sorted([c for c in passed if c["kind"] == "fx"], key=_fx_key)
    return {"ranked": corp, "ofz": ofz, "fx": fx, "rejected": rejected, "counts": counts, "steps": steps,
            "tainted": tainted, "shadow_checked": len(shadow), "new_drops": new_drops}


def priority_breakdown(
    c: dict[str, Any],
    today: date,
    *,
    girbo_dir: Path | None = None,
    girbo_cache: dict[str, bool] | None = None,
    account_type: str = "broker",
) -> tuple[float, float, float, list[str]]:
    """Единая шкала приоритетов облигации (v2): (intrinsic_score, portfolio_penalty, total_score, factors)."""
    gross = float(c["shown_yield_exact"]) if c.get("shown_yield_exact") is not None else float(c["shown_yield"])
    years = (c.get("duration_days") or 365.0) / 365.0
    kind = c.get("kind")
    if kind == "fx":
        intrinsic = gross - fees.side_fee_pct(bool(c.get("sovereign"))) / max(years, fees.MIN_YEARS)
    else:
        intrinsic = fees.net_yield(
            gross, years, fees.is_ofz(c),
            price_pct=c.get("price_pct"), coupon_pct=c.get("coupon_pct"),
            account_type=account_type,
        )
    factors: list[str] = []

    if kind == "corp" or (kind == "fx" and not c.get("sovereign")):
        norm_rating = (c.get("rating") or "").replace("−", "-").strip()
        r_pen = RATING_PENALTY_PP.get(norm_rating)
        if r_pen:
            intrinsic += r_pen
            factors.append(f"rating({norm_rating}):{r_pen:+.2f}")

    if kind == "corp":
        debt = c.get("issuer_debt_bn")
        if debt is not None:
            if debt >= DEBT_LARGE_BN:
                intrinsic += DEBT_LARGE_BONUS_PP
                factors.append(f"debt:>20bn:+{DEBT_LARGE_BONUS_PP:.2f}")
            elif debt < DEBT_SMALL_BN:
                intrinsic -= DEBT_SMALL_PENALTY_PP
                factors.append(f"debt:<1bn:-{DEBT_SMALL_PENALTY_PP:.2f}")
            elif debt < DEBT_MID_BN:
                intrinsic -= DEBT_MID_PENALTY_PP
                factors.append(f"debt:1-5bn:-{DEBT_MID_PENALTY_PP:.2f}")

    avg_val = c.get("avg_value_rub")
    if avg_val is not None:
        if avg_val >= LIQ_BONUS_HIGH_RUB:
            intrinsic += LIQ_BONUS_HIGH_PP
            factors.append(f"liq:+{LIQ_BONUS_HIGH_PP:.2f}")
        elif avg_val >= LIQ_BONUS_MID_RUB:
            intrinsic += LIQ_BONUS_MID_PP
            factors.append(f"liq:+{LIQ_BONUS_MID_PP:.2f}")

    offer, bid = _f(c.get("offer")), _f(c.get("bid"))
    if offer and bid and offer > bid:
        spread = offer - bid
        if spread > SPREAD_PENALTY_START_PP:
            denom = max(SPREAD_MAX_PP - SPREAD_PENALTY_START_PP, 1e-6)
            s_pen = -SPREAD_PENALTY_MAX_PP * min((spread - SPREAD_PENALTY_START_PP) / denom, 1.0)
            intrinsic += s_pen
            factors.append(f"spread:{s_pen:.2f}")

    if kind == "corp" or (kind == "fx" and not c.get("sovereign")):
        r_details = c.get("rating_details")
        if r_details and len(db._agency_ratings(r_details)) == 1:
            intrinsic -= SINGLE_AGENCY_PENALTY_PP
            factors.append(f"1_agency:-{SINGLE_AGENCY_PENALTY_PP:.2f}")

    if c.get("has_put"):
        intrinsic -= PUT_PENALTY_PP
        factors.append(f"put:-{PUT_PENALTY_PP:.2f}")

    if c.get("new_issue"):
        if NEW_ISSUE_BONUS_PP:
            intrinsic += NEW_ISSUE_BONUS_PP
            factors.append(f"new_issue:+{NEW_ISSUE_BONUS_PP:.2f}")
        else:
            factors.append("new_issue:info")

    if kind == "corp":
        import dossier, fns_debt
        inn = c.get("inn") or fns_debt.inn_for_item(c)
        if inn:
            has_wc_gap = girbo_cache.get(inn) if girbo_cache is not None else None
            if has_wc_gap is None:
                has_wc_gap = bool(dossier.girbo_wc_gap({"inn": inn}, today, girbo_dir=girbo_dir, allow_net=False))
                if girbo_cache is not None:
                    girbo_cache[inn] = has_wc_gap
            if has_wc_gap:
                if GIRBO_WC_PENALTY_PP:
                    intrinsic -= GIRBO_WC_PENALTY_PP
                    factors.append(f"girbo_wc:-{GIRBO_WC_PENALTY_PP:.2f}")
                else:
                    factors.append("girbo_wc:info")

    portfolio = 0.0
    if (c.get("held_rub") or 0) > 0 or c.get("held_same"):
        held_rub = float(c.get("held_rub") or 0.0)
        cap_rub = float(c.get("issuer_cap_rub") or 0.0)
        if held_rub > 0 and cap_rub > 0:
            ratio = min(max(held_rub / cap_rub, 0.0), 1.0)
            h_pen = -(HELD_PENALTY_MIN_PP + HELD_PENALTY_SPAN_PP * ratio)
        else:
            h_pen = -HELD_PENALTY_PP
        portfolio += h_pen
        factors.append(f"held:{h_pen:.2f}")

    sector_share = c.get("sector_share")
    if sector_share is not None and sector_share > SECTOR_HEAVY_SHARE:
        portfolio -= SECTOR_HEAVY_PENALTY_PP
        factors.append(f"sector:-{SECTOR_HEAVY_PENALTY_PP:.2f}")

    return intrinsic, portfolio, intrinsic + portfolio, factors


def priority_score(
    c: dict[str, Any],
    today: date,
    *,
    girbo_dir: Path | None = None,
    girbo_cache: dict[str, bool] | None = None,
) -> tuple[float, list[str]]:
    """Единая шкала приоритетов облигации для ранжирования (итог поверх net_yield)."""
    _, _, total, factors = priority_breakdown(c, today, girbo_dir=girbo_dir, girbo_cache=girbo_cache)
    return total, factors


def _rank_val(c: dict[str, Any]) -> float:
    val = c.get("rank_yield")
    return float(val if val is not None else c["shown_yield"])


def _intrinsic_val(c: dict[str, Any]) -> float:
    val = c.get("intrinsic_score")
    return float(val) if val is not None else _rank_val(c)


FX_BALANCE_UNITS = ("USD", "CNY")


def fx_pair_lag(unit: str | None, held: dict[str, float]) -> int:
    """0 — доллар или юань, которого в портфеле не больше, чем другого. 1 — тот, которого больше. 2 — прочие валюты."""
    u = str(unit or "").upper()
    if u not in FX_BALANCE_UNITS:
        return 2
    other = "CNY" if u == "USD" else "USD"
    return 0 if float(held.get(u) or 0.0) <= float(held.get(other) or 0.0) else 1


def _fx_key(c: dict[str, Any]) -> tuple:
    """Валютные бумаги в одну сортировку с рублёвыми не ставим: сначала новый эмитент,
    затем лучший рейтинг (госбумага выше всех), внутри рейтинга — лучший скор/доходность, затем оборот."""
    held = 1 if (c.get("held_rub") or 0) > 0 or c.get("held_same") else 0
    rating = -1 if c.get("sovereign") else _rating_index(c.get("rating"))
    return (held, rating, -_rank_val(c), -(_f(c.get("avg_value_rub")) or 0.0), c.get("secid") or "")


def _corp_key(c: dict[str, Any]) -> tuple:
    """Строго транзитивный ключ сортировки корпоративных облигаций и флоатеров по убыванию скора."""
    r_idx = _rating_index("AAA") if c.get("kind") == "ofz" else _rating_index(c.get("rating"))
    return (-_rank_val(c), r_idx, -(_f(c.get("avg_value_rub")) or 0.0), c.get("secid") or "")


def _compare(a: dict[str, Any], b: dict[str, Any]) -> int:
    """Совместимый компаратор поверх строго транзитивного `_corp_key`."""
    ka, kb = _corp_key(a), _corp_key(b)
    return -1 if ka < kb else (1 if ka > kb else 0)


# ---------------------------------------------------------------------------------------------------
# Шаг В — разведка, правило ОФЗ, штуки, текст
# ---------------------------------------------------------------------------------------------------

def fx_need_rub(ctx: dict[str, Any]) -> float:
    """Сколько рублей валютных облигаций можно докупить до цели 10% всего портфеля (покупка растёт и в валютной
    части, и в портфеле: x = (0,10·P − F) / 0,90). 0 — доля уже ≥ 9% или данных нет. Продавать ради цели не советуем."""
    state = ctx.get("fx_state")
    if not state:
        return 0.0
    import target_portfolio as tp
    fx_v, bonds_total = state
    pt = ctx.get("portfolio_total")
    base = pt if pt is not None else bonds_total
    if base <= 0 or fx_v / base * 100 >= tp.FX_BUY_BELOW_PCT:
        return 0.0
    share = tp.FX_TARGET_PCT / 100
    return max((share * base - fx_v) / (1 - share), 0.0)


FUND_RATE_DISCOUNT_PP = 0.5   # LQDT платит чуть меньше ключевой ставки (своя комиссия фонда): оценка — ключевая минус 0,5 п.п.


FUND_RATE_UNAVAILABLE = "Нет актуальной ключевой ставки ЦБ для сравнения с фондом денежного рынка."
FUND_RATE_CBR_REFRESH = timedelta(days=1)
FUND_RATE_CBR_MAX_AGE = timedelta(days=7)


def fund_rate() -> float | None:
    """Доходность LQDT, % годовых до налога: ключевая ставка ЦБ минус расходы фонда."""
    from moex_client import get_key_rate

    now = datetime.now(timezone.utc)
    try:
        cached = db.get_state("key_rate_cbr") or {}
    except Exception:  # noqa: BLE001
        cached = {}
    cached_rate = _f(cached.get("rate"))
    valid_cached_rate = cached_rate is not None and math.isfinite(cached_rate) and cached_rate > 0
    try:
        age = now - datetime.fromisoformat(cached["at"])
    except (KeyError, ValueError, TypeError):
        age = timedelta.max
    if valid_cached_rate and timedelta(0) <= age < FUND_RATE_CBR_REFRESH:
        return cached_rate - FUND_RATE_DISCOUNT_PP

    try:
        rate = _f(get_key_rate())
    except Exception:  # noqa: BLE001
        rate = None
    if rate is not None and math.isfinite(rate) and rate > 0:
        try:
            db.set_state("key_rate_cbr", {"rate": rate, "at": now.isoformat()})
        except Exception:  # noqa: BLE001
            pass
        return rate - FUND_RATE_DISCOUNT_PP

    # Снимок ЦБ может служить запасным источником после срока обновления.
    if valid_cached_rate and timedelta(0) <= age < FUND_RATE_CBR_MAX_AGE:
        return cached_rate - FUND_RATE_DISCOUNT_PP
    if valid_cached_rate and age != timedelta.max:
        return None
    try:
        fallback = _f(db.get_latest_regime(not_before=now - FUND_RATE_CBR_MAX_AGE).get("key_rate"))
        if fallback is not None and math.isfinite(fallback) and fallback > 0:
            return fallback - FUND_RATE_DISCOUNT_PP
    except Exception:  # noqa: BLE001
        pass
    return None


def _price_limit(c: dict[str, Any]) -> float:
    """Цена «не дороже» в % от номинала: лучшая заявка на продажу + запас PRICE_PAD_PP, вниз до сотых."""
    return math.floor((c["offer"] + PRICE_PAD_PP) * 100 + 1e-6) / 100


def _is_incomplete_valuation(item: dict[str, Any], raw_value: Any) -> bool:
    """Позиция без положительной конечной оценки в рублях (None/NaN/<=0 или unvalued по moex_client)."""
    val = _f(raw_value)
    if val is None or val <= 0.0:
        return True
    from moex_client import is_unvalued_position
    return bool(is_unvalued_position(item, val))


def _rub_lot_cost(c: dict[str, Any]) -> float:
    """Рублёвая доска прошла правило 4 (лот 1, номинал 1 000). Как в size(), без округления вниз."""
    unit = _price_limit(c) * 1000 / 100 + (c.get("accrued") or 0.0)
    lot_sz = max(1, int(c.get("lot_size") or 1))
    return lot_sz * unit * (1 + fees.side_fee_pct(fees.is_ofz(c)) / 100)


def size(c: dict[str, Any], per_bond_rub: float, *,
         get_fund_rate: Callable[[], float | None] | None = None, lot_size: int = 1,
         account_type: str = "broker",
         min_spread_over_fund_pp: float = 0.0,
         min_position_rub: float = MIN_POSITION_RUB,
         today: date | None = None) -> dict[str, Any] | None:
    """Штуки по разделу 5. None — бумага не проходит (меньше min_position_rub после ограничений)."""
    price_limit = _price_limit(c)
    fx = c.get("kind") == "fx"
    if fx and not c.get("face_rub"):
        return None  # курс неизвестен — сомневаемся
    # номинал в рублях: 1000 ₽; у валютной — номинал в валюте × курс (с запасом 1%); НКД биржи — в рублях
    unit = price_limit * (c["face_rub"] if fx else 1000) / 100 + (c.get("accrued") or 0.0)
    budget = min(per_bond_rub, c.get("room_rub", float("inf")))
    if unit <= 0 or budget <= 0:
        return None
    comm = fees.side_fee_pct(fees.is_ofz(c)) / 100   # ОФЗ — 0,005%, остальные — COMMISSION (0,1%)
    qty = math.floor(budget / (unit * (1 + comm)))
    if c.get("offer_qty") is not None:
        qty = min(qty, int(c["offer_qty"]))
    else:
        return None  # объём заявок на продажу неизвестен — сомневаемся
    qty -= qty % lot_size
    while qty > 0 and round(qty * unit * (1 + comm), 2) > budget:
        qty -= lot_size
    cost = qty * unit * (1 + comm)
    if qty <= 0 or cost < min_position_rub:
        return None
    sy = c.get("shown_yield")
    nety = None
    if sy is not None:
        years = (c.get("duration_days") or 365) / 365
        # у валютной показываем доходность в валюте ДО налога (консилиум 18.11, п.8)
        nety = None if fx else fees.net_yield(
            sy, years, fees.is_ofz(c),
            price_pct=c.get("price_pct"), coupon_pct=c.get("coupon_pct"),
            account_type=account_type,
            today=today,
        )
        # «минимальный смысл»: доходность после налога (0% на ИИС-3) за срок минус комиссия покупки.
        if not fx:
            fund = (get_fund_rate or fund_rate)()
            if fund is None:
                return None
            y = max(years, fees.MIN_YEARS)
            start = today or today_msk()
            exit_day = _d(c.get("horizon_date")) or start + timedelta(days=round(years * 365))
            base = fees.fund_after_tax_yield(
                fund, y, account_type=account_type, today=start, exit_day=exit_day,
            )
            net_rub = cost * ((nety - base) / 100) * y
            if nety <= base + min_spread_over_fund_pp:
                return None
            if min_position_rub < MIN_POSITION_RUB and cost < MIN_POSITION_RUB:
                buy_fee = cost * comm
                min_small_net = max(cost * fees.MIN_NET_POS_RATIO, fees.MIN_NET_RATIO * buy_fee)
                if net_rub < min_small_net - 1e-9:
                    return None
            elif not fees.worth_it(net_rub, cost * comm, proceeds_rub=cost):
                return None
    return {**c, **({"net_yield": nety} if nety is not None else {}), "quantity": qty, "price_limit": price_limit, "unit_rub": unit, "lot_size": lot_size, "cost_rub": round(cost, 2)}


def _below_aa_minus(rating: str | None) -> bool:
    from target_portfolio import is_below_aa_minus
    return is_below_aa_minus((rating or "").replace("−", "-") or None)


def size_all(picks: list[dict[str, Any]], per_bond_rub: float, left: dict[str, float] | None = None, *,
             get_fund_rate: Callable[[], float | None] | None = None,
             account_type: str = "broker",
             min_spread_over_fund_pp: float = 0.0,
             min_position_rub: float = MIN_POSITION_RUB,
             today: date | None = None) -> list[dict[str, Any]]:
    """Штуки по списку бумаг с ОБЩИМ остатком потолка отрасли и группы: несколько бумаг одной отрасли (группы) вместе
    не превышают предел (покупка X ₽ уменьшает остаток ровно на X). Бумага, не влезшая в остаток, пропускается."""
    left = {} if left is None else left   # общий остаток потолков: можно передать из предыдущего вызова (валютная бумага — первой)
    out: list[dict[str, Any]] = []
    for p in picks:
        keys = [k for k in (f"s:{p['sector']}" if p.get("sector") else None, f"g:{p['group']}" if p.get("group") else None,
                            "r:low" if p.get("low_room_rub") is not None else None) if k]
        for k in keys:
            left.setdefault(k, p["sector_room_rub"] if k.startswith("s:") else
                            p["low_room_rub"] if k == "r:low" else p.get("room_rub", float("inf")))
        room = min([left[k] for k in keys] + [p.get("room_rub", float("inf"))])
        s_ = size(
            {**p, "room_rub": room}, p.get("budget_rub", per_bond_rub),
            get_fund_rate=get_fund_rate, account_type=account_type,
            min_spread_over_fund_pp=min_spread_over_fund_pp,
            min_position_rub=min_position_rub,
            today=today,
        )
        if not s_:
            continue
        for k in keys:
            left[k] -= s_["cost_rub"]
        out.append(s_)
    return out


def best_ofz(candidates: list[dict[str, Any]], per_bond_rub: float, *,
             get_fund_rate: Callable[[], float | None] | None = None,
             key_rate: float | None = None,
             band: str | None = None,
             account_type: str = "broker",
             min_spread_over_fund_pp: float = 0.0,
             min_position_rub: float = MIN_POSITION_RUB,
             today: date | None = None) -> dict[str, Any] | None:
    """Лучшая ОФЗ по доходности после налога и комиссии с жёстким потолком и контролем ModD среди проходящих size()."""
    # Порог дюрации — по удержанной ступени ставки с гистерезисом (не по «сырой» КС): цель длинных ОФЗ
    # и подбор должны жить в одной зоне. Нет ступени — старое правило по ключевой ставке.
    cap_mod_d = 3.0 if (band == "low" or (band is None and key_rate is not None and key_rate < 9.0)) else 5.0
    max_mod_d = cap_mod_d + 1.0  # жёсткий потолок: отсекает сверхдлинные (ModD > 6.0 / 4.0)

    def _mod_d(c: dict[str, Any]) -> float | None:
        sy = c.get("shown_yield_exact") if c.get("shown_yield_exact") is not None else c.get("shown_yield")
        if sy is None:
            return None
        return fees.modified_duration(c.get("duration_days"), sy)

    def key(c: dict[str, Any]) -> tuple:
        sy = c.get("shown_yield_exact") if c.get("shown_yield_exact") is not None else c.get("shown_yield")
        if sy is None:
            return (float("inf"), -(c.get("avg_value_rub") or 0), c.get("secid") or "")
        dur_days = c.get("duration_days")
        ny = fees.net_yield(
            sy, (dur_days or 365) / 365, fees.is_ofz(c),
            price_pct=c.get("price_pct"), coupon_pct=c.get("coupon_pct"),
            account_type=account_type,
        )
        mod_d = fees.modified_duration(dur_days, sy)
        rank = ny - max(0.0, mod_d - cap_mod_d) * 0.4 if mod_d is not None else ny
        return (-rank, -(c.get("avg_value_rub") or 0), c.get("secid") or "")

    eligible = [c for c in candidates if (_mod_d(c) is None or _mod_d(c) <= max_mod_d)]
    for c in sorted(eligible, key=key):
        if size(
            {**c, "room_rub": c.get("room_rub", float("inf"))}, per_bond_rub,
            get_fund_rate=get_fund_rate, account_type=account_type,
            min_spread_over_fund_pp=min_spread_over_fund_pp,
            min_position_rub=min_position_rub,
            today=today,
        ) is not None:
            return c
    return None


def assemble(sel: dict[str, Any], invest_rub: float, ctx: dict[str, Any],
             scout_fn: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
             log: Callable[[str], None] = print, per_bond_rub: float | None = None,
             with_fx: bool = True, *,
             account_type: str = "broker",
             bucket_alloc: dict[str, float] | None = None,
             shared_left: dict[str, float] | None = None,
             defer_isins: set[str] | None = None,
             max_picks: int | None = None,
             min_spread_over_fund_pp: float = 0.0,
             allow_long_ofz: bool = True,
             coupon_showcase: bool = False,
             min_position_rub: float = MIN_POSITION_RUB,
             today: date | None = None) -> dict[str, Any]:
    """Единый подбор облигаций: до max_picks (по умолчанию 3; в справочном режиме — 2) бумаг разных эмитентов,
    при крупной свободной сумме — динамический добор до MAX_PICKS_EXPANDED, разведка новичков (≤ 6 запросов),
    правило ОФЗ, штуки. per_bond_rub — условная сумма на бумагу в справочном режиме."""
    pick_limit = MAX_PICKS if max_picks is None else max(1, int(max_picks))
    min_pos = float(min_position_rub)
    cap = ctx.get("per_bond_cap", float("inf"))
    # Ориентир и реальный подбор одного счёта делят лимит запросов и красные флаги.
    checks = ctx.get("_account_checks", {})
    scout_counts = checks.setdefault("counts", {"fx": 0, "rub": 0})
    scout_cache: dict[tuple[bool, str], bool] = checks.setdefault("cache", {})
    scouted: list[dict[str, Any]] = []
    chosen: list[dict[str, Any]] = []
    groups: set[str] = set()
    red_groups: set[str] = checks.setdefault("red", set())
    defer = {str(x).strip().upper() for x in (defer_isins or ()) if str(x).strip()}

    def _fresh_first(cands: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not defer:
            return list(cands)
        fresh = [c for c in cands if str(c.get("isin") or "").upper() not in defer]
        later = [c for c in cands if str(c.get("isin") or "").upper() in defer]
        return fresh + later

    def _allow_candidate(c: dict[str, Any], *, is_fx: bool) -> bool:
        if (is_fx and c.get("sovereign")) or c.get("kind") == "ofz" or ctx["in_portfolio"](c):
            return True
        key = (is_fx, c["secid"])
        if key in scout_cache:
            return scout_cache[key]
        kind_key = "fx" if is_fx else "rub"
        limit = FX_SCOUT_MAX if is_fx else SCOUT_MAX
        if scout_fn is None or scout_counts[kind_key] >= limit:
            scouted.append({**c, "scout": "лимит разведки — пропущена"})
            scout_cache[key] = False
            return False
        scout_counts[kind_key] += 1
        answer = scout_fn(c)
        if answer is None:
            scouted.append({**c, "scout": "разведка не ответила — пропущена"})
            scout_cache[key] = False
            return False
        if answer.get("red"):
            red_groups.add(c["group"])
            scouted.append({**c, "scout": "красный флаг: " + "; ".join(str(f.get("text") or f.get("type")) for f in answer["flags"][:2])})
            scout_cache[key] = False
            return False
        scouted.append({**c, "scout": "чисто"})
        scout_cache[key] = True
        return True

    # Валютная бумага — вперёд рублёвых, пока доля валютных ниже 9% всего портфеля (цель 10%).
    # Доллар и юань поровну: сначала валюта, которой в портфеле меньше. Евро — после них.
    # При per_bond_rub is not None берём ровно 1 бумагу; при реальных деньгах добираем, пока fx_need не закрыт.
    fx_sized: list[dict[str, Any]] = []
    left: dict[str, float] = shared_left if shared_left is not None else {}   # общий остаток потолков отрасли/группы
    fx_need = fx_need_rub(ctx) if with_fx else 0.0   # «Облигации недели» валютных не предлагают — только «куда вложить»
    if bucket_alloc is not None:
        fx_need = min(fx_need, float(bucket_alloc.get("fx") or 0.0))
    fx_need_rem = fx_need
    fx_held = {"USD": 0.0, "CNY": 0.0}
    for held_p in ctx.get("port") or []:
        held_unit = str(held_p.get("faceunit") or "").upper()
        if held_unit in fx_held:
            fx_held[held_unit] += float(held_p.get("value") or 0.0)
    fx_pending = _fresh_first(list(sel.get("fx") or []))
    def _room_for(c: dict[str, Any], pool_left: dict[str, float]) -> float:
        keys = [
            k for k in (
                f"s:{c['sector']}" if c.get("sector") else None,
                f"g:{c['group']}" if c.get("group") else None,
                "r:low" if c.get("low_room_rub") is not None else None,
            ) if k and k in pool_left
        ]
        return min([pool_left[k] for k in keys] + [c.get("room_rub", float("inf"))])

    if fx_need_rem >= MIN_POSITION_RUB:
        while fx_pending:
            if fx_need_rem < MIN_POSITION_RUB:
                break
            fx_pending.sort(key=lambda c: (
                fx_pair_lag(c.get("fx_unit"), fx_held),
                1 if str(c.get("isin") or "").upper() in defer else 0,
                *_fx_key(c),
            ))
            c = fx_pending.pop(0)
            if per_bond_rub is None and (invest_rub < MIN_POSITION_RUB or len(fx_sized) >= MAX_PICKS_EXPANDED):
                break
            if c["group"] in groups or c["group"] in red_groups:
                continue
            # Сначала: влезает ли хоть один лот в нужную сумму (лоты бывают 8–90 тыс. ₽) — разведку на невлезающую бумагу не тратим
            room_c = _room_for(c, left)
            cap_rub = min(fx_need_rem, room_c, cap, per_bond_rub if per_bond_rub is not None else invest_rub)
            if size({**c, "room_rub": cap_rub}, cap_rub, account_type=account_type) is None:
                continue
            if not _allow_candidate(c, is_fx=True):
                continue
            fx_cand = {**c, "room_rub": cap_rub, "fx_target": True}
            added_fx = size_all([fx_cand], cap_rub, left, account_type=account_type)
            if not added_fx:
                if per_bond_rub is not None:
                    break
                continue
            fx_sized.extend(added_fx)
            groups.add(c["group"])
            bought_unit = str(c.get("fx_unit") or "").upper()
            if bought_unit in fx_held:
                fx_held[bought_unit] += float(added_fx[0]["cost_rub"])
            if per_bond_rub is not None:
                break
            invest_rub = max(invest_rub - added_fx[0]["cost_rub"], 0.0)
            fx_need_rem = max(fx_need - sum(p["cost_rub"] for p in fx_sized), 0.0)

    has_rub_candidates = bool(sel["ranked"] or sel["ofz"])
    fund = fund_rate() if has_rub_candidates else None

    def get_fund_rate() -> float | None:
        return fund

    def __best_ofz(cands: list[dict[str, Any]], budget: float, **_ignored: Any) -> dict[str, Any] | None:
        kwargs = dict(
            get_fund_rate=get_fund_rate,
            key_rate=ctx.get("key_rate"),
            band=ctx.get("rate_band"),
            account_type=account_type,
            min_spread_over_fund_pp=min_spread_over_fund_pp,
            min_position_rub=min_pos,
            today=today,
        )
        if not defer:
            return best_ofz(cands, budget, **kwargs)
        fresh = [c for c in cands if str(c.get("isin") or "").upper() not in defer]
        pick = best_ofz(fresh, budget, **kwargs) if fresh else None
        if pick is not None:
            return pick
        return best_ofz(cands, budget, **kwargs)

    ranked_gaps = ctx.get("ranked_gaps") or []
    gap_scores = {str(g.get("id")): float(g.get("score") or 0.0) for g in ranked_gaps}
    gap_rubs = {str(g.get("id")): float(g.get("gap_rub") or 0.0) for g in ranked_gaps}
    bucket_gaps = ctx.get("bucket_gaps") or {}
    long_ofz_gap = gap_rubs.get("long_ofz", float(bucket_gaps.get("long_ofz") or 0.0))
    corp_gap = gap_rubs.get("corp", float(bucket_gaps.get("corp") or 0.0))
    short_gap = gap_rubs.get("short", float(bucket_gaps.get("short") or 0.0))

    def _cand_bucket(c: dict[str, Any]) -> str:
        """Корзина Asset Location для кандидата (fx / long_ofz / short / corp)."""
        if c.get("kind") == "fx" or c.get("fx_target"):
            return "fx"
        if c.get("is_floater"):
            return "short"
        if c.get("kind") == "ofz":
            return "long_ofz" if (c.get("duration_days") or 0) >= 1095 else "short"
        if (c.get("duration_days") or 9999) < 365:
            return "short"
        return "corp"

    # Запрет конфликта «купить длинную ОФЗ при перевесе/норме корзины long_ofz» в single-account режиме
    # + Asset Location: фиксированные ОФЗ-ПД держим на БС (под ЛДВ), а на ИИС-3 не покупаем/не показываем в showcase.
    has_bucket_ctx = bool(bucket_gaps or ranked_gaps)
    long_ofz_allowed = allow_long_ofz and (
        bucket_alloc is not None or not has_bucket_ctx or long_ofz_gap >= min_pos
    )
    fixed_ofz_allowed = (account_type != "iis3") or (
        bucket_alloc is not None and float(bucket_alloc.get("long_ofz") or 0.0) >= min_pos
    )
    ofz_all_cands = [
        o for o in sel["ofz"]
        if fixed_ofz_allowed and not o.get("is_floater") and (long_ofz_allowed or (o.get("duration_days") or 0) < 1095)
    ]
    long_ofz_cands = [o for o in ofz_all_cands if (o.get("duration_days") or 0) >= 1095]
    ofz_floaters = [o for o in sel["ofz"] if o.get("is_floater")]
    ofz_a = short_a = corp_a = 0.0
    if bucket_alloc is not None:
        ofz_a = float(bucket_alloc.get("long_ofz") or 0.0)
        short_a = float(bucket_alloc.get("short") or 0.0)
        corp_a = float(bucket_alloc.get("corp") or 0.0)
        prefer_long_ofz = ofz_a >= min_pos and bool(long_ofz_cands) and ofz_a >= max(corp_a, short_a)
        prefer_short_corp = short_a >= min_pos and short_a > corp_a and not prefer_long_ofz
    elif ranked_gaps:
        corp_score = gap_scores.get("corp", 0.0)
        long_ofz_score = gap_scores.get("long_ofz", 0.0)
        short_score = gap_scores.get("short", 0.0)
        long_eligible = long_ofz_gap >= min_pos and bool(long_ofz_cands) and long_ofz_score > corp_score
        short_eligible = short_gap >= min_pos and short_score > corp_score
        prefer_long_ofz = long_eligible and (not short_eligible or long_ofz_score >= short_score)
        prefer_short_corp = short_eligible and not prefer_long_ofz
    else:
        prefer_long_ofz = long_ofz_gap >= min_pos and bool(long_ofz_cands) and long_ofz_gap > max(0.0, corp_gap)
        prefer_short_corp = short_gap >= min_pos and short_gap > max(0.0, corp_gap) and not prefer_long_ofz

    ranked_pool = list(sel["ranked"])
    if prefer_short_corp:
        short_cands = [c for c in ranked_pool if _cand_bucket(c) == "short"] + ofz_floaters
        short_cands.sort(key=_corp_key)
        ranked_pool = short_cands + [c for c in ranked_pool if _cand_bucket(c) != "short"]
    elif bucket_alloc is not None:
        if short_a >= min_pos and ofz_floaters:
            ranked_pool = ranked_pool + ofz_floaters
        if corp_a >= min_pos and corp_a >= max(ofz_a, short_a):
            # Бюджет счёта — корпораты: длинные выпуски раньше коротких, чтобы не съесть corp-корзину флоатерами
            ranked_pool = [c for c in ranked_pool if _cand_bucket(c) == "corp"] + [
                c for c in ranked_pool if _cand_bucket(c) != "corp"
            ]
    elif short_gap >= min_pos and ofz_floaters:
        ranked_pool = ranked_pool + ofz_floaters
    if coupon_showcase:
        ranked_pool.sort(key=lambda c: {"short": short_gap, "corp": corp_gap}.get(_cand_bucket(c), 0) <= 0)
    ranked_pool = _fresh_first(ranked_pool)

    room_left = max(pick_limit - len(fx_sized), 0)
    for c in ranked_pool if (fund is not None and room_left > 0) else []:
        if len(chosen) >= room_left:
            break
        if c["group"] in groups or c["group"] in red_groups:
            continue  # эмитент уже выбран или разведка нашла у него красный флаг — второй раз не спрашиваем
        if bucket_alloc is not None:
            bid = _cand_bucket(c)
            # Не берём бумагу корзины, на которую аллокатор не дал денег (иначе равный split ломает Asset Location)
            if float(bucket_alloc.get(bid) or 0.0) < min_pos:
                continue
        if coupon_showcase:
            # Лидер не зависит от денег на счёте. Лимиты и стакан проверяем до разведки.
            bid = _cand_bucket(c)
            gap = {"corp": corp_gap, "short": short_gap}.get(bid, 0.0)
            watch = gap <= 0
            lot_probe = max(_rub_lot_cost(c), round(_rub_lot_cost(c), 2))
            limit = min(cap, lot_probe if watch else gap)
            probe = {**c, "budget_rub": limit}
            trial = size_all([probe], limit, dict(left), get_fund_rate=get_fund_rate,
                             account_type=account_type, min_position_rub=min_pos, today=today)
            if not trial:
                continue
            c = {**probe, "coupon_target": {
                "bucket": bid, "gap_rub": round(max(gap, 0), 2),
                "quantity": 0 if watch else trial[0]["quantity"],
                "cost_rub": 0 if watch else trial[0]["cost_rub"],
                "known": has_bucket_ctx,
            }}
        elif min_pos < MIN_POSITION_RUB and bucket_alloc is not None:
            avail_c = min(
                cap,
                float(bucket_alloc.get(bid) or 0.0),
                invest_rub if per_bond_rub is None else float("inf"),
                _room_for(c, left),
            )
            if max(_rub_lot_cost(c), round(_rub_lot_cost(c), 2)) > avail_c:
                continue
        if not _allow_candidate(c, is_fx=False):
            continue
        chosen.append(c)
        groups.add(c["group"])

    top_intrinsic = max(chosen, key=_intrinsic_val) if chosen else None
    use_long_ofz = prefer_long_ofz and bool(long_ofz_cands)
    # Правило «премия < 1,5 → ОФЗ первой» только если на ОФЗ реально выделен бюджет счёта
    premium_ofz = top_intrinsic is not None and (top_intrinsic.get("premium") or 0.0) < OFZ_PREMIUM_MIN_PP
    if bucket_alloc is not None:
        ofz_first = use_long_ofz or (premium_ofz and ofz_a >= min_pos)
    else:
        ofz_first = use_long_ofz or premium_ofz
    picks = list(chosen)
    # ОФЗ: лучшая по доходности после налога и комиссии из тех, что проходят size(); при пустом длинном пуле — откат к общему
    ofz_pick: dict[str, Any] | None = None
    if room_left > 0 and fund is not None and (bucket_alloc is None or ofz_a >= min_pos or use_long_ofz):
        if bucket_alloc is not None:
            ofz_budget = min(per_bond_rub if per_bond_rub is not None else min(max(ofz_a, 0.0), max(0.0, float(invest_rub))), cap)
        else:
            ofz_budget = min(per_bond_rub if per_bond_rub is not None else invest_rub / max(len(chosen), 1), cap)
        if ofz_budget >= min_pos:
            if use_long_ofz:
                ofz_pick = __best_ofz(long_ofz_cands, ofz_budget)
            if ofz_pick is None and bucket_alloc is None:
                ofz_pick = __best_ofz(ofz_all_cands, ofz_budget)
                if use_long_ofz and ranked_gaps and short_gap >= min_pos and gap_scores.get("short", 0.0) > gap_scores.get("corp", 0.0):
                    # Если подходящей длинной ОФЗ не нашлось в size(), а short тоже опережает corp — поднимаем короткие выпуски в chosen
                    short_chosen = [c for c in sel["ranked"] if (c.get("duration_days") or 9999) < 365 and c["group"] not in red_groups]
                    if short_chosen and _allow_candidate(short_chosen[0], is_fx=False) and short_chosen[0]["group"] not in groups:
                        chosen = [short_chosen[0]] + [x for x in chosen if x["secid"] != short_chosen[0]["secid"]][:room_left - 1]
            elif ofz_pick is None and bucket_alloc is not None and ofz_a >= min_pos:
                ofz_pick = __best_ofz(long_ofz_cands, ofz_budget)
    if ofz_pick:
        if ofz_first or not chosen:
            picks = [ofz_pick] + chosen[:room_left - 1]
        elif len(chosen) < room_left:
            picks = chosen + [ofz_pick]
    else:
        ofz_first = False
    # Деньги на бумагу; меньше 5 000 ₽ — показываем меньше бумаг
    sized: list[dict[str, Any]] = []
    used_left = dict(left)
    rem_total = max(0.0, float(invest_rub))
    if bucket_alloc is not None and per_bond_rub is None:
        # Тратим строго по корзинам аллокатора и в пределах общего бюджета invest_rub
        rem_b = {
            "long_ofz": ofz_a,
            "corp": corp_a,
            "short": short_a,
            "fx": float(bucket_alloc.get("fx") or 0.0),
        }
        for p in fx_sized:
            rem_b["fx"] = max(0.0, rem_b["fx"] - float(p.get("cost_rub") or 0.0))
        trial_left = dict(left)
        for p in picks:
            bid = _cand_bucket(p)
            room_b = min(rem_b.get(bid, 0.0), rem_total)
            if room_b < min_pos:
                continue
            added = size_all(
                [{**p, "budget_rub": min(room_b, cap)}],
                min(room_b, cap),
                trial_left,
                get_fund_rate=get_fund_rate,
                account_type=account_type,
                min_spread_over_fund_pp=min_spread_over_fund_pp,
                min_position_rub=min_pos,
                today=today,
            )
            if not added:
                continue
            sized.extend(added)
            cost = float(added[0]["cost_rub"])
            rem_b[bid] = max(0.0, rem_b.get(bid, 0.0) - cost)
            rem_total = max(0.0, rem_total - cost)
            if added[0].get("group"):
                groups.add(added[0]["group"])
        used_left = trial_left
    else:
        for n in range(len(picks), 0, -1):
            per = min(per_bond_rub if per_bond_rub is not None else invest_rub / n, cap)
            if per < min_pos:
                continue
            trial_left = dict(left)
            sized = size_all(
                picks[:n], per, trial_left,
                get_fund_rate=get_fund_rate, account_type=account_type,
                min_spread_over_fund_pp=min_spread_over_fund_pp,
                min_position_rub=min_pos,
                today=today,
            )
            if sized:
                used_left = trial_left
                break

    # Динамический добор сверх MAX_PICKS при крупной свободной сумме (только per_bond_rub is None)
    if per_bond_rub is None and fund is not None:
        groups = {p["group"] for p in fx_sized + sized if p.get("group")}
        used_isins = {p.get("isin") for p in fx_sized + sized if p.get("isin")}
        rem_total = max(0.0, float(invest_rub) - sum(float(p["cost_rub"]) for p in sized))
        if bucket_alloc is not None:
            rem_b = {
                "long_ofz": max(0.0, ofz_a - sum(float(p["cost_rub"]) for p in sized if _cand_bucket(p) == "long_ofz")),
                "corp": max(0.0, corp_a - sum(float(p["cost_rub"]) for p in sized if _cand_bucket(p) == "corp")),
                "short": max(0.0, short_a - sum(float(p["cost_rub"]) for p in sized if _cand_bucket(p) == "short")),
                "fx": max(0.0, float(bucket_alloc.get("fx") or 0.0) - sum(float(p["cost_rub"]) for p in fx_sized)),
            }
            rem = min(rem_total, rem_b["long_ofz"] + rem_b["corp"] + rem_b["short"])
        else:
            rem_b = {}
            rem = rem_total
        pre_approved: set[str] = set()
        if room_left == 0 and rem >= min_pos and len(fx_sized) + len(sized) < MAX_PICKS_EXPANDED:
            avail_corp = [
                c for c in sel["ranked"]
                if c.get("isin") not in used_isins and c["group"] not in groups and c["group"] not in red_groups
                and (bucket_alloc is None or min(rem_b.get(_cand_bucket(c), 0.0), rem_total) >= min_pos)
            ]
            by_intrinsic = sorted(
                avail_corp,
                key=lambda c: (-_intrinsic_val(c),
                               _rating_index(c.get("rating")), -(_f(c.get("avg_value_rub")) or 0.0), c.get("secid") or ""),
            )
            first_corp = next((c for c in by_intrinsic if _allow_candidate(c, is_fx=False)), None)
            if first_corp is not None and first_corp.get("isin"):
                pre_approved.add(first_corp["isin"])
            allow_extra_ofz = bucket_alloc is None or min(rem_b.get("long_ofz", 0.0), rem_total) >= min_pos
            if allow_extra_ofz and (first_corp is None or (first_corp.get("premium") or 0.0) < OFZ_PREMIUM_MIN_PP):
                ofz_pool = long_ofz_cands if bucket_alloc is not None else ofz_all_cands
                ofz_cands = [o for o in ofz_pool if o.get("isin") not in used_isins]
                ofz_room = min(rem_total, cap) if bucket_alloc is None else min(rem_b.get("long_ofz", 0.0), rem_total, cap)
                extra_ofz = __best_ofz(ofz_cands, ofz_room)
                if extra_ofz:
                    added_ofz = size_all(
                        [extra_ofz], ofz_room, used_left,
                        get_fund_rate=get_fund_rate, account_type=account_type,
                        min_spread_over_fund_pp=min_spread_over_fund_pp,
                        min_position_rub=min_pos,
                        today=today,
                    )
                    if added_ofz:
                        sized.extend(added_ofz)
                        if added_ofz[0].get("isin"):
                            used_isins.add(added_ofz[0]["isin"])
                        cost = float(added_ofz[0]["cost_rub"])
                        rem_total = max(0.0, rem_total - cost)
                        if rem_b:
                            rem_b["long_ofz"] = max(0.0, rem_b.get("long_ofz", 0.0) - cost)
                        rem = rem_total if bucket_alloc is None else min(rem_total, rem_b["long_ofz"] + rem_b["corp"] + rem_b["short"])
                        if first_corp is not None:
                            ofz_pick = extra_ofz
                            ofz_first = True
        for c in ranked_pool:
            if rem < min_pos or len(fx_sized) + len(sized) >= MAX_PICKS_EXPANDED:
                break
            if c.get("isin") in used_isins or c["group"] in groups or c["group"] in red_groups:
                continue
            bid = _cand_bucket(c)
            room_b = rem_total if bucket_alloc is None else min(rem_b.get(bid, 0.0), rem_total)
            if room_b < min_pos:
                continue
            if min_pos < MIN_POSITION_RUB and max(_rub_lot_cost(c), round(_rub_lot_cost(c), 2)) > min(room_b, cap, _room_for(c, used_left)):
                continue
            if c.get("isin") not in pre_approved and not _allow_candidate(c, is_fx=False):
                continue
            added = size_all(
                [c], min(room_b, cap), used_left,
                get_fund_rate=get_fund_rate, account_type=account_type,
                min_spread_over_fund_pp=min_spread_over_fund_pp,
                min_position_rub=min_pos,
            )
            if not added:
                continue
            sized.extend(added)
            groups.add(c["group"])
            if added[0].get("isin"):
                used_isins.add(added[0]["isin"])
            cost = float(added[0]["cost_rub"])
            rem_total = max(0.0, rem_total - cost)
            if rem_b:
                rem_b[bid] = max(0.0, rem_b.get(bid, 0.0) - cost)
            rem = rem_total if bucket_alloc is None else min(rem_total, rem_b["long_ofz"] + rem_b["corp"] + rem_b["short"])
        while rem >= min_pos and len(fx_sized) + len(sized) < MAX_PICKS_EXPANDED:
            ofz_room = rem_total if bucket_alloc is None else min(rem_b.get("long_ofz", 0.0), rem_total)
            if ofz_room < min_pos:
                break
            ofz_pool = long_ofz_cands if bucket_alloc is not None else ofz_all_cands
            ofz_cands = [o for o in ofz_pool if o.get("isin") not in used_isins]
            extra_ofz = __best_ofz(ofz_cands, min(ofz_room, cap))
            if not extra_ofz:
                break
            added_ofz = size_all(
                [extra_ofz], min(ofz_room, cap), used_left,
                get_fund_rate=get_fund_rate, account_type=account_type,
                min_spread_over_fund_pp=min_spread_over_fund_pp,
                min_position_rub=min_pos,
            )
            if not added_ofz:
                break
            sized.extend(added_ofz)
            if added_ofz[0].get("isin"):
                used_isins.add(added_ofz[0]["isin"])
            cost = float(added_ofz[0]["cost_rub"])
            rem_total = max(0.0, rem_total - cost)
            if rem_b:
                rem_b["long_ofz"] = max(0.0, rem_b.get("long_ofz", 0.0) - cost)
            rem = rem_total if bucket_alloc is None else min(rem_total, rem_b["long_ofz"] + rem_b["corp"] + rem_b["short"])

    if shared_left is not None:
        shared_left.clear()
        shared_left.update(used_left)
    sized = fx_sized + sized
    for s in sized:
        s["share_after"] = ctx["share_after"](s) if s["kind"] in ("corp", "fx") and not s.get("sovereign") else None
        if str(s.get("isin") or "").upper() in defer:
            s["cross_account_note"] = "ещё к ИИС"
    return {"picks": sized, "ofz_first": ofz_first and bool(ofz_pick), "scouted": scouted,
            "scout_used": scout_counts["rub"] + scout_counts["fx"],
            "fund_rate": fund, "fund_rate_unavailable": has_rub_candidates and fund is None}


def _filter_sel_for_account(
    sel: dict[str, Any],
    today: date,
    account_id: str | None,
    account_type: str,
    girbo_cache: dict[str, bool] | None = None,
) -> dict[str, Any]:
    """Применяет per-account mute («Не предлагать · БС/ИИС-3») и пересчитывает priority_breakdown под налог счёта."""
    mutes = db.get_bond_mutes(today.isoformat(), account_id=account_id) if account_id else set()
    def _keep(c: dict[str, Any]) -> bool:
        if account_type != "iis3" and float(c.get("room_rub", float("inf"))) < MIN_POSITION_RUB:
            return False
        isin = str(c.get("isin") or "").upper()
        return not (isin and isin in mutes)

    ranked_raw = [dict(c) for c in (sel.get("ranked") or []) if _keep(c)]
    ofz_raw = [dict(c) for c in (sel.get("ofz") or []) if _keep(c)]
    if account_type == "iis3":
        cache = girbo_cache if girbo_cache is not None else {}
        for c in ranked_raw:
            c["intrinsic_score"], c["portfolio_penalty"], c["rank_yield"], c["rank_factors"] = priority_breakdown(
                c, today, girbo_cache=cache, account_type="iis3",
            )
        ranked_raw.sort(key=_corp_key)
        for o in ofz_raw:
            if o.get("is_floater"):
                o["intrinsic_score"], o["portfolio_penalty"], o["rank_yield"], o["rank_factors"] = priority_breakdown(
                    o, today, girbo_cache=cache, account_type="iis3",
                )
    return {
        **sel,
        "ranked": ranked_raw,
        "ofz": ofz_raw,
        "fx": [dict(c) for c in (sel.get("fx") or []) if _keep(c)],
    }


def _assemble_showcase(
    sel: dict[str, Any],
    ctx: dict[str, Any],
    scout_fn: Callable[[dict[str, Any]], dict[str, Any] | None] | None,
    *,
    log: Callable[[str], None] = print,
    account_type: str = "broker",
    defer_isins: set[str] | None = None,
    allow_long_ofz: bool = True,
    max_picks: int = SHOWCASE_MAX_PICKS,
) -> dict[str, Any]:
    """Справочный ориентир лучших 1–2 бумаг из того же единого подбора, когда свободных денег < порога."""
    limit = max(1, int(max_picks))
    return assemble(
        sel, SHOWCASE_REF_RUB * limit, ctx, scout_fn,
        log=log, per_bond_rub=SHOWCASE_REF_RUB, with_fx=False,
        account_type=account_type, defer_isins=defer_isins,
        max_picks=limit, allow_long_ofz=allow_long_ofz, coupon_showcase=account_type == "iis3",
        min_position_rub=IIS_MIN_BUY_RUB if account_type == "iis3" else MIN_POSITION_RUB,
    )


def format_text(money_basis: dict[str, Any], picks: list[dict[str, Any]], amount_rub: float) -> str:
    """Короткое сообщение в Telegram (подробности — на сайте). Без «присмотритесь», только действие."""
    if not picks:
        return "Подходящих облигаций сейчас нет — деньги можно держать в фонде денежного рынка."
    if money_basis.get("budget_label_rub") is not None:
        head_rub = _money(round(float(money_basis["budget_label_rub"]), -2))
    else:
        head_rub = _money(round(amount_rub / SPEND_SHARE, -2))
    if money_basis.get("basis") == "payment":
        head = f"💰 Пришло погашение, свободно около {head_rub} ₽. Куда вложить:"
    else:
        head = f"💰 Свободно около {head_rub} ₽ (по отчёту от {_ddmm(money_basis.get('report_date'))}). Куда вложить:"
    lines = [head]
    for n, p in enumerate(picks, 1):
        till = (f"до оферты {_ddmm(p['horizon_date'], year=True)}" if p.get("has_put")
                else f"до {_ddmm(p['horizon_date'], year=True)}")
        tail = "госбумага" if p["kind"] == "ofz" or p.get("sovereign") else f"рейтинг {p.get('rating', '').replace('-', '−')}"
        offer_note = " Об оферте напомню." if p.get("has_put") else ""
        if p["kind"] == "fx":
            cur = {"CNY": "юанях", "USD": "долларах", "EUR": "евро"}.get(p.get("fx_unit"), "валюте")
            try:   # курс из запасного пути сторожа данных (биржа и ЦБ молчали) — сумма примерная, говорим об этом
                import moex_client
                note = moex_client.stale_fx_note(p.get("fx_unit"))
            except Exception:  # noqa: BLE001
                note = None
            fx_stale = f" Сумма по {note}, он не свежий." if note else ""
            lines.append(f"{n}. {'Докупить' if p.get('held_same') else 'Купить'} {p['quantity']} шт. «{p.get('name')}» не дороже "
                         f"{_pct(p['price_limit'], 2).rstrip('0').rstrip(',')}% (≈{_money(round(p['cost_rub'], -2))} ₽). "
                         f"≈{_pct(p.get('net_yield', p['shown_yield']))}% в {cur} до налога {till}, {tail}. "
                         f"Страховка от падения рубля; курсовая прибыль облагается {fees.broker_tax_pct_label()}.{fx_stale}{offer_note}")
            continue
        lines.append(f"{n}. {'Докупить' if p.get('held_same') else 'Купить'} {p['quantity']} шт. «{p.get('name')}» не дороже {_pct(p['price_limit'], 2).rstrip('0').rstrip(',')}% "
                     f"(≈{_money(round(p['cost_rub'], -2))} ₽). Около {_pct(p.get('net_yield', p['shown_yield']))}% годовых {fees.tax_phrase()} {till}, {tail}.{offer_note}")
    if any(p.get("kind") == "ofz" for p in picks):
        lines.append(fees.OFZ_HINT)
    lines.append("За ней буду следить сам." if len(picks) == 1 else
                 ("За обеими буду следить сам." if len(picks) == 2 else "За всеми буду следить сам."))
    return "\n".join(lines)


# ---------------------------------------------------------------------------------------------------
# Контекст из базы (портфель, эмитенты, тревоги) и запуск
# ---------------------------------------------------------------------------------------------------

from functools import lru_cache


@lru_cache(maxsize=2048)
def _issuer_key(name: str | None) -> str | None:
    from agent_brain import issuer_aliases
    a = issuer_aliases(name)
    return a[0] if a else None


def build_context(today: date, portfolio: list[dict[str, Any]], account: dict[str, Any],
                  value_fn: Callable[[dict[str, Any]], float], fx_rates: dict[str, float] | None = None,
                  fx_rate_info: dict[str, dict[str, Any]] | None = None,
                  *, free_rub: float | None = None) -> dict[str, Any]:
    """Всё, что нужно правилам 14–16 и лимиту, без сети (кроме уже закэшированных карточек)."""
    import moex_client
    from agent_brain import issuer_aliases
    fx_rates = dict(fx_rates or {})   # только свежие курсы (для подбора); память для position_value заполняет moex_client.fx_rate
    emitters = db.get_emitter_ids()
    groups = db.get_issuer_groups()
    held = db.get_held_bonds()
    since30 = (datetime.now(timezone.utc) - timedelta(days=NEWS_DAYS)).isoformat()
    alert_isins = {(c.get("isin") or c.get("ticker_or_isin") or "").upper()
                   for c in db.get_visible_cards() if c.get("source_type") == "portfolio_alert"}
    reports = [r for r in db.get_issuer_reports(since30) if r.get("severity") in ("warning", "critical")]
    report_isins: set[str] = set()
    for r in reports:
        report_isins |= {i.strip().upper() for i in str(r.get("isins") or "").split(",") if i.strip()}
    report_keys = {(r.get("issuer") or "").upper() for r in reports}
    import shorts
    only_cash = _f(account.get("cash_rub_only"))
    base_cash_raw = only_cash if only_cash is not None else _f(account.get("cash_rub"))
    cash = (base_cash_raw or 0.0) - bought_since_report(account.get("report_date"), account_id=account.get("account_id"))
    short_value = sum(shorts.view(p)["value_rub"] for p in db.get_shorts())
    # F7: при двух счетах числитель (позиции) — весь портфель; знаменатель — кэш всех счетов, не только БС
    if free_rub is not None:
        cash = float(free_rub)
        base_cash_raw = cash
    else:
        acc_ids = {(p.get("account_id") or db.DEFAULT_ACCOUNT_ID) for p in portfolio}
        if len(acc_ids) > 1:
            cash = 0.0
            for aid in acc_ids:
                a = db.get_account(aid) or {}
                only_a = _f(a.get("cash_rub_only"))
                raw_a = only_a if only_a is not None else _f(a.get("cash_rub"))
                cash += (raw_a or 0.0) - bought_since_report(a.get("report_date"), account_id=aid)
            base_cash_raw = cash

    def group_key(emitter: str | None, name: str | None) -> str:
        if emitter:
            return f"g:{groups[emitter]}" if emitter in groups else f"e:{emitter}"
        return f"n:{_issuer_key(name) or name}"

    port = []
    for p in portfolio:
        e = emitters.get((p.get("isin") or "").upper()) or emitters.get((p.get("secid") or "").upper())
        aliases = issuer_aliases(p.get("name"))
        raw_val = value_fn(p)
        clean_val = _f(raw_val)
        port.append({**p, "emitter_id": e, "group": group_key(e, p.get("name")), "issuer_key": aliases[0] if aliases else None,
                     "issuer_aliases": set(aliases),
                     "value": clean_val if (clean_val is not None and clean_val > 0.0) else 0.0,
                     "_unvalued": _is_incomplete_valuation(p, raw_val)})
    total = max(0.0, sum(p["value"] for p in port) + cash - short_value)

    def same_issuer(p: dict[str, Any], c: dict[str, Any]) -> bool:
        if p["emitter_id"] and c.get("emitter_id"):
            return p["group"] == group_key(c["emitter_id"], c.get("name"))
        key = _issuer_key(c.get("name"))
        return bool(key) and p["issuer_key"] == key  # у бумаги портфеля нет EMITTER_ID — сверяем по названию

    def bad_groups(isin_set: set[str]) -> set[str]:
        return {group_key(emitters[i], None) for i in isin_set if i in emitters}

    alert_groups, held_groups = bad_groups(alert_isins), bad_groups(held)

    def issuer_problem(c: dict[str, Any]) -> str | None:
        mine = [p for p in port if same_issuer(p, c)]
        isins = {(c.get("isin") or "").upper()} | {(p.get("isin") or "").upper() for p in mine}
        g = group_key(c.get("emitter_id"), c.get("name")) if c.get("emitter_id") else None
        if g and g in alert_groups:
            return "открыта карточка тревоги по другому выпуску эмитента"
        if g and g in held_groups:
            return "другой выпуск эмитента в списке «держу после дефолта»"
        if isins & alert_isins:
            return "открыта карточка тревоги по эмитенту"
        if isins & held:
            return "эмитент в списке «держу после дефолта»"
        if any(db.is_defaulted_bond(i) for i in isins if i):
            return "бумага эмитента в дефолте"
        key = _issuer_key(c.get("name"))
        if (isins & report_isins) or (key and key in report_keys):
            return "разведка нашла тревогу за 30 дней"
        if any(p["issuer_aliases"] & report_keys for p in mine):
            return "разведка нашла тревогу за 30 дней"
        return None

    def group_value(group: str, c: dict[str, Any]) -> float:
        return sum(p["value"] for p in port if same_issuer(p, c))

    def share_after(s: dict[str, Any]) -> float | None:
        if not total:
            return None
        return (group_value(s["group"], s) + s["cost_rub"]) / total

    first_live = db.get_state(STATE_FIRST_LIVE)
    capped = not first_live or (today - date.fromisoformat(first_live)).days < FIRST_WEEKS_DAYS
    sectors = issuer_sectors()
    import target_portfolio
    low_state = target_portfolio.below_aa_state(port, [p["value"] for p in port], db.get_ratings(),
                                                datetime.now(timezone.utc), unknown_as_low=True)
    fx_state = target_portfolio.fx_state(port, [p["value"] for p in port])
    current_regime: str | None = target_portfolio._current_regime()
    try:
        import market_regime
        bear_regime = bool(market_regime.is_bear())
        if bear_regime and current_regime is None:
            current_regime = "bear"
    except Exception:  # noqa: BLE001
        bear_regime = current_regime == "bear"
    cards = db.get_bond_cards()
    resolved_rate = target_portfolio._current_key_rate()
    rate_band = target_portfolio._resolve_rate_band(resolved_rate)
    reversal_watch = target_portfolio._current_reversal_watch() if current_regime == "bear" else False
    bucket_gaps = target_portfolio.bond_bucket_gaps(
        port, [p["value"] for p in port], max(0.0, cash), short_value,
        regime=current_regime, key_rate=resolved_rate, cards=cards, prev_band=rate_band,
        reversal_watch=reversal_watch,
    )
    rep_d = _d(account.get("report_date"))
    rep_age = (today - rep_d).days if rep_d else None
    cash_for_target = (
        max(0.0, float(free_rub) + short_value)
        if free_rub is not None
        else (max(0.0, cash) if base_cash_raw is not None else None)
    )
    rebal_budget = target_portfolio.rebalance_budget(
        port, [p["value"] for p in port], cash_for_target, short_value,
        regime=current_regime, report_age_days=rep_age, today=today, reversal_watch=reversal_watch,
        account_type=(account.get("account_type") or "broker"),
    )
    ranked_gaps = target_portfolio.ranked_bucket_gaps(
        port, [p["value"] for p in port], max(0.0, cash) if free_rub is None else max(0.0, float(free_rub) + short_value), short_value,
        regime=current_regime, key_rate=resolved_rate, cards=cards, prev_band=rate_band, report_age_days=rep_age,
        reversal_watch=reversal_watch,
    )
    fund_reserve = target_portfolio.target_fund_reserve_rub(
        port, lambda p: p["value"], cash_for_target,
        short_value, report_age_days=rep_age, regime=current_regime, reversal_watch=reversal_watch,
    )
    non_lqdt_reserve = target_portfolio.non_lqdt_fund_reserve_rub(
        port, lambda p: p["value"], cash_for_target,
        short_value, report_age_days=rep_age, regime=current_regime, with_lqdt_cover=True, reversal_watch=reversal_watch,
    )
    gross_non_lqdt_reserve = target_portfolio.non_lqdt_fund_reserve_rub(
        port, lambda p: p["value"], cash_for_target,
        short_value, report_age_days=rep_age, regime=current_regime, with_lqdt_cover=False, reversal_watch=reversal_watch,
    )
    return {
        "fx_rates": fx_rates,
        "fx_rate_info": dict(fx_rate_info or {}),   # валюта → {rate, source, date}: источник и дата курса хранятся рядом с расчётом
        "fx_state": fx_state,     # (валютные облигации, вся облигационная часть) — цель 10% всего портфеля (assemble → fx_need_rub)
        "low_state": low_state,   # (ниже AA− или рейтинг неизвестен, облигационная часть, без ОФЗ): общий потолок 30%
        "bear_regime": bear_regime,
        "key_rate": resolved_rate,
        "rate_band": rate_band,
        "bucket_gaps": bucket_gaps,
        "ranked_gaps": ranked_gaps,
        "rebalance_budget": rebal_budget,
        "target_fund_reserve_rub": fund_reserve,
        "non_lqdt_fund_reserve_rub": non_lqdt_reserve,
        "gross_non_lqdt_fund_reserve_rub": gross_non_lqdt_reserve,
        "sector_of": lambda c: sectors.get(str(c.get("emitter_id") or "")),
        "sector_state": lambda sector: sector_state(port, sector, sectors),
        "today": today,
        "cards": cards,
        "portfolio_total": total,
        "mutes": db.get_bond_mutes(today.isoformat(), account_id=account.get("account_id")),
        "issuer_problem": issuer_problem,
        "group_of": lambda c: group_key(c.get("emitter_id"), c.get("name")),
        "group_value": group_value,
        "share_after": share_after,
        "in_portfolio": lambda c: any(same_issuer(p, c) for p in port if p.get("sec_type") in ("bond", "eurobond", "stock")),
        "per_bond_cap": FIRST_WEEKS_CAP_RUB if capped else float("inf"),
        "debts": default_risk.candidate_debts(),   # долг эмитентов из дневного кэша (правило 17), без сети
        "tainted": default_risk.tainted_issuers(today=today),
        "port": port,              # бумаги портфеля с эмитентом, группой и стоимостью (раздел 9.2)
        "group_key": group_key,
        "issuer_data": (emitters, groups),
    }


def _manual_trade_spend_rub(
    trade: dict[str, Any],
    scoped_port: list[dict[str, Any]],
    cards: dict[str, dict[str, Any]],
    *,
    allow_net: bool = True,
) -> tuple[float | None, bool]:
    """Расход в рублях по ручной сделке; без amount_rub берёт реальный номинал и валюту."""
    if trade.get("amount_rub") is not None:
        return float(trade["amount_rub"]), False
    qty = _f(trade.get("quantity"))
    price = _f(trade.get("entry_price"))
    if not qty or not price or qty <= 0 or price <= 0:
        return 0.0, False
    if trade.get("sec_type") not in ("bond", "eurobond"):
        return qty * price * (1 + COMMISSION), False

    isin_u = str(trade.get("isin") or "").strip().upper()
    secid_u = str(trade.get("secid") or "").strip().upper()
    card_row = cards.get(secid_u) or (
        next((v for v in cards.values() if str(v.get("isin") or "").strip().upper() == isin_u), None)
        if isin_u else None
    )
    card = (card_row or {}).get("card") or {}
    port_row = next(
        (
            p for p in scoped_port
            if (isin_u and str(p.get("isin") or "").strip().upper() == isin_u)
            or (secid_u and str(p.get("secid") or "").strip().upper() == secid_u)
        ),
        None,
    )
    nominal = _f(card.get("FACEVALUE")) or _f((port_row or {}).get("nominal"))
    raw_ccy = (
        card.get("FACEUNIT")
        or (port_row or {}).get("faceunit")
        or (port_row or {}).get("currency")
    )
    if (nominal is None or nominal <= 0 or not raw_ccy) and allow_net and (isin_u or secid_u):
        import moex_client
        try:
            md = moex_client.get_market_data(isin_u, cached_secid=secid_u or None, sec_type=trade.get("sec_type")) or {}
        except Exception:  # noqa: BLE001
            md = {}
        if nominal is None or nominal <= 0:
            nominal = _f(md.get("facevalue"))
        if not raw_ccy:
            raw_ccy = md.get("faceunit") or md.get("currency")
    if nominal is None or nominal <= 0:
        return None, True

    ccy = str(raw_ccy or "RUB").strip().upper()
    fee_rate = fees.side_fee_pct(fees.is_ofz({
        "secid": secid_u, "isin": isin_u,
        "name": (port_row or {}).get("name") or trade.get("name"),
        "kind": trade.get("kind"),
        "board": (port_row or {}).get("board"),
    })) / 100.0
    if ccy in ("", "RUR", "SUR", "RUB"):
        return qty * (price / 100.0) * nominal * (1 + fee_rate), False

    import moex_client
    if allow_net:
        rate = moex_client.fx_rate(ccy)
    else:
        rate = moex_client.cached_fx_rate(ccy) or moex_client.stale_fx_rate(ccy)
    if not rate or rate <= 0:
        return None, True
    return qty * (price / 100.0) * nominal * float(rate) * (1 + fee_rate), False


def money_inputs(today: date, portfolio: list[dict[str, Any]], account: dict[str, Any], *,
                 account_id: str | None = None, account_type: str = "broker",
                 allow_net: bool = True) -> dict[str, Any]:
    """Слагаемые для «свободно» из базы и календаря выплат (при allow_net=False только кэш БД без сети)."""
    import shorts
    from moex_client import calculate_cashflows
    report = _d(account.get("report_date"))
    months = set()
    start = report or today - timedelta(days=REPORT_MAX_AGE_DAYS + BIG_PAYMENT_LOOKBACK_DAYS)
    start = min(start, today - timedelta(days=BIG_PAYMENT_LOOKBACK_DAYS + 1))
    d = start.replace(day=1)
    while d <= today + timedelta(days=10):
        months.add(d.strftime("%Y-%m"))
        d = _add_months(d, 1)
    scoped_port = [
        p for p in portfolio
        if not account_id or (p.get("account_id") or db.DEFAULT_ACCOUNT_ID) == account_id
    ]
    bonds = [p for p in scoped_port if p.get("sec_type") in ("bond", "eurobond")]
    if allow_net:
        flows = calculate_cashflows(bonds, months)["flows"]
    else:
        bond_curr: dict[str, str] = {}
        for p in bonds:
            isin_u = (p.get("isin") or "").upper()
            if not isin_u:
                continue
            raw_curr = (p.get("faceunit") or p.get("currency") or "RUB").strip().upper()
            bond_curr[isin_u] = "RUB" if raw_curr in ("", "RUR", "SUR") else raw_curr
        flows = []
        for m in sorted(months):
            for fl in db.get_monthly_cashflows(m):
                isin_u = (fl.get("isin") or "").upper()
                if isin_u not in bond_curr:
                    continue
                row = dict(fl)
                # Календарь хранит полный прогноз, для бюджета берём только объявленную часть.
                if row.get("estimated"):
                    row.update(coupon_rub=row.get("confirmed_coupon") or 0,
                               amort_rub=row.get("confirmed_amort") or 0)
                    if not (row["coupon_rub"] or row["amort_rub"]):
                        continue
                    row["estimated"] = False
                saved_ccy = str(row.get("currency") or "RUB").upper()
                row["currency"] = bond_curr[isin_u] if saved_ccy in ("RUB", "RUR", "SUR") else saved_ccy
                flows.append(row)
    if account_id:
        flows = [fl for fl in flows if (fl.get("account_id") or db.DEFAULT_ACCOUNT_ID) == account_id]

    report_iso = report.isoformat() if report else "9999"
    # покупки после отчёта: «Купил» в подборе и лонги в «Моих сделках»
    purchases = bought_since_report(report.isoformat() if report else None, account_id=account_id)
    # день отчёта считаем «после»: попала ли сделка этого дня в отчёт — неизвестно, денег считаем меньше
    picks_src = db.get_bond_picks(account_id=account_id) if account_id else db.get_bond_picks()
    changed: set[str] = {(p.get("isin") or "").upper() for p in picks_src
                         if p["status"] == "bought" and _msk_day(p.get("bought_at")) >= report_iso
                         and not _in_report(p, report_iso)}
    cards = db.get_bond_cards()
    unknown_purchases = False
    trades_src = db.get_trades(account_id=account_id) if account_id else db.get_trades()
    for t in trades_src:
        if t.get("basis") in ("declined", "not_seen"):
            continue   # не покупал (кнопка или портфель) — денег не тратил
        if t.get("closed_at") and _msk_day(t["closed_at"]) >= report_iso:
            changed.add((t.get("isin") or "").upper())  # продажа после отчёта — купоны по ней не наши
        if _msk_day(t.get("opened_at")) < report_iso:
            continue
        changed.add((t.get("isin") or "").upper())
        if t.get("direction") == 1:
            amount, is_unknown = _manual_trade_spend_rub(t, scoped_port, cards, allow_net=allow_net)
            if is_unknown:
                unknown_purchases = True
            else:
                purchases += amount or 0.0
    alert_isins = {(c.get("isin") or c.get("ticker_or_isin") or "").upper()
                   for c in db.get_visible_cards() if c.get("source_type") == "portfolio_alert"}
    exch_default = {(row.get("isin") or "").upper() for row in cards.values()
                    if str(row["card"].get("HASDEFAULT")) == "1" or str(row["card"].get("HASTECHNICALDEFAULT")) == "1"}
    excluded = alert_isins | db.get_held_bonds() | exch_default | changed
    excluded |= {(p.get("isin") or "").upper() for p in bonds if db.is_defaulted_bond(p.get("isin") or "")}
    shorts_val = 0.0 if account_type == "iis3" else shorts.overview()["value_rub"]
    return {"flows": flows, "purchases_rub": purchases, "shorts_value_rub": shorts_val,
            "excluded": excluded, "unknown_purchases": unknown_purchases}


# ---------------------------------------------------------------------------------------------------
# Валюта на счёте (19.11): копим юани/доллары, пока не хватит на ОДНУ валютную облигацию, — тогда совет «купить за валюту»
# ---------------------------------------------------------------------------------------------------

FX_SYMBOL = {"CNY": "¥", "USD": "$", "EUR": "€"}
FX_NAME = {"CNY": "Юани", "USD": "Доллары", "EUR": "Евро"}      # «Юани: 1 050 ¥ …»
FX_IN = {"CNY": "юанях", "USD": "долларах", "EUR": "евро"}      # «в юанях»
FX_FOR = {"CNY": "юани", "USD": "доллары", "EUR": "евро"}       # «за юани»
FX_CASH_BOARD = "TQOY"  # расчёты за юани


def fx_cash_amounts(account: dict[str, Any] | None) -> dict[str, float]:
    """Валюта на счёте по отчёту ВТБ (без рублей), которой уже может хватить на одну бумагу: {валюта: сумма}."""
    out: dict[str, float] = {}
    for cur, amount in ((account or {}).get("cash_by_currency") or {}).items():
        cur = str(cur).upper()
        v = _f(amount)
        if cur == "CNY" and v is not None and v >= FX_CASH_PRECHECK[cur]:
            out[cur] = v
    return out


def fx_cash_advice(today: date, account: dict[str, Any] | None, sel: dict[str, Any], ctx: dict[str, Any],
                   log: Callable[[str], None] = print,
                   scout_fn: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None) -> list[dict[str, Any]]:
    """Первая подходящая бумага, которую можно купить с юаневого остатка по заявке TQOY."""
    from moex_client import fetch_board

    amount = fx_cash_amounts(account).get("CNY")
    candidates = [c for c in sel.get("fx", []) if c.get("fx_unit") == "CNY" and c.get("fx_rate")]
    if amount is None or not candidates:
        return []
    board = {r["SECID"]: r for r in fetch_board(FX_CASH_BOARD)
             if r.get("BOARDID") == FX_CASH_BOARD and r.get("FACEUNIT") == r.get("CURRENCYID") == "CNY"
             and r.get("TRADINGSTATUS") == "T"}
    mutes = ctx.get("mutes") or set()
    tainted = ctx.get("tainted")
    scout_used = 0
    red_groups: set[str] = set()
    for c in candidates:
        row = board.get(c.get("secid"))
        if not row or not c.get("isin") or row.get("ISIN") != c["isin"]:
            continue
        if c["isin"].upper() in mutes or default_risk.tainted_reason(c, tainted, today=today):
            continue
        offer = _f(row.get("OFFER"))
        bid = _f(row.get("BID"))
        depth = _f(row.get("OFFERDEPTH")) or _f(row.get("OFFERDEPTHT"))
        face, accrued = _f(row.get("FACEVALUE")), _f(row.get("ACCRUEDINT"))
        if not offer or not bid or not (0 < bid <= offer <= bid + SPREAD_MAX_PP + 1e-9):
            continue
        if (not depth or not math.isfinite(depth) or depth < 1 or not face or not math.isfinite(face)
                or face <= 0 or accrued is None or not math.isfinite(accrued) or accrued < 0
                or _f(row.get("LOTSIZE")) != 1):
            continue
        if (_d(row.get("CALLOPTIONDATE")) or row.get("BONDSUBTYPE") == "До оферты (call)") and offer + PRICE_PAD_PP > CALL_PRICE_MAX:
            continue
        y, horizon = shown_yield(row), horizon_date(row)
        if y is None or horizon[0] is None or horizon[0].isoformat() != c.get("horizon_date"):
            continue
        rate = float(c["fx_rate"])
        price_limit = _price_limit({"offer": offer})
        unit = price_limit * face / 100 + accrued
        unit_fee = unit * (1 + fees.side_fee_pct(fees.is_ofz(c)) / 100)
        qty = min(math.floor(amount / unit_fee), int(depth))
        if c.get("room_rub") is not None:
            qty = min(qty, math.floor(c["room_rub"] / rate / unit))
        if qty < 1 or c.get("group") in red_groups:
            continue
        if not c.get("sovereign") and not ctx["in_portfolio"](c):
            if scout_fn is None or scout_used >= FX_SCOUT_MAX:
                log(f"[bond_picker] валюта на счёте: {c.get('secid')} — лимит разведки или её нет, пропущена")
                continue
            scout_used += 1
            answer = scout_fn(c)
            if answer is None:
                log(f"[bond_picker] валюта на счёте: разведка по {c.get('secid')} не ответила — пропущена")
                continue
            if answer.get("red"):
                red_groups.add(c.get("group"))
                log(f"[bond_picker] валюта на счёте: у {c.get('secid')} красный флаг разведки — пропущена")
                continue
        return [{"currency": "CNY", "amount": round(amount, 2), "name": c.get("name"), "isin": c["isin"],
                 "secid": c["secid"], "emitter_id": c.get("emitter_id"), "group": c.get("group"), "qty": qty, "price_limit": price_limit,
                 "cost_ccy": round(qty * unit_fee, 2), "yield_pct": y, "rating": c.get("rating"),
                 "horizon_date": horizon[0].isoformat(), "has_put": horizon[1], "sovereign": bool(c.get("sovereign")),
                 "board": FX_CASH_BOARD, "quote_board": FX_CASH_BOARD}]
    return []


def _fx_cash_tail(it: dict[str, Any]) -> str:
    """«6,4% в юанях до 03.12.2027» — без слов вокруг; рейтинг или «госбумага» отдельно."""
    cur = it["currency"]
    till = f"до оферты {_ddmm(it.get('horizon_date'), year=True)}" if it.get("has_put") else f"до {_ddmm(it.get('horizon_date'), year=True)}"
    y = it.get("yield_pct")
    return (f"{_pct(y)}% в {FX_IN[cur]} {till}" if y is not None else till)


def _fx_cash_rating(it: dict[str, Any]) -> str:
    return "госбумага" if it.get("sovereign") else f"рейтинг {(it.get('rating') or '').replace('-', '−')}"


def _fx_cash_buy_hint(it: dict[str, Any]) -> str:
    cur = it["currency"]
    return f"Покупать за {FX_FOR[cur]}." if it.get("board") else f"Покупать за {FX_FOR[cur]}, если в ВТБ есть такие торги."


def fx_cash_telegram_text(it: dict[str, Any]) -> str:
    cur = it["currency"]
    price = _pct(it["price_limit"], 2).rstrip("0").rstrip(",")
    return (f"💱 {FX_NAME[cur]}: {_money(it['amount'])} {FX_SYMBOL[cur]} хватает на {it['qty']} шт. «{it.get('name')}» не дороже {price}%. "
            f"Около {_fx_cash_tail(it)}, {_fx_cash_rating(it)}. {_fx_cash_buy_hint(it)}")


def fx_cash_site_line(it: dict[str, Any]) -> str:
    cur = it["currency"]
    price = _pct(it["price_limit"], 2).rstrip("0").rstrip(",")
    return (f"На счёте {_money(it['amount'])} {FX_SYMBOL[cur]} — хватает на {it['qty']} шт. «{it.get('name')}» не дороже {price}% "
            f"({(_fx_cash_rating(it)).replace('рейтинг ', '')}, ≈{_fx_cash_tail(it)}, курсовая прибыль облагается {fees.broker_tax_pct_label()}). {_fx_cash_buy_hint(it)}")


def fx_cash_store(today: date, account: dict[str, Any] | None, items: list[dict[str, Any]],
                  log: Callable[[str], None] = print, *, send_tg: bool = True) -> None:
    """Пишет совет в состояние (для сайта) и один раз на (отчёт, валюта, ISIN) ставит сообщение в Telegram."""
    report_date = (account or {}).get("report_date")
    db.set_state(STATE_FX_CASH, {"date": today.isoformat(), "report_date": report_date, "items": items})
    if not send_tg or not is_buy_day(today):
        return
    sent = list(db.get_state(STATE_FX_CASH_SENT) or [])
    fresh = [it for it in items if it.get("quote_board") == FX_CASH_BOARD and it.get("currency") == "CNY"
             and f"{report_date}|{it['currency']}|{it.get('isin')}" not in sent]
    for it in fresh:
        from tg_notifier import send_telegram_text
        key = f"{report_date}|{it['currency']}|{it.get('isin')}"
        if signal_guard.allow([it]) and send_telegram_text(fx_cash_telegram_text(it)):   # сначала отправка: сбой не должен оставить «отправлено» без сообщения
            sent.append(key)
            db.set_state(STATE_FX_CASH_SENT, sent[-200:])
            log(f"[bond_picker] валюта на счёте: {it['currency']} {it['amount']} → {it.get('secid')} {it['qty']} шт. (Telegram)")


def purchase_blocker(today: date, sales: list[dict[str, Any]], *,
                     tainted: dict[str, Any] | None = None,
                     issuer_data: tuple[dict[str, str], dict[str, str]] | None = None,
                     with_db: bool = True) -> Callable[..., bool]:
    """Ограничения для покупок по коду выпуска, эмитенту и связанной группе."""
    emitters, groups = issuer_data or ((db.get_emitter_ids(), db.get_issuer_groups()) if with_db else ({}, {}))
    tainted = tainted if tainted is not None else default_risk.tainted_issuers(today)
    inns: dict[str, dict[str, str]] = {}
    if with_db:
        import fns_debt
        inns = fns_debt.inn_map()
    inns_by_id, inns_by_code = inns.get("by_eid", {}), inns.get("by_code", {})

    def identity(item: dict[str, Any]) -> tuple[set[str], str | None, str | None]:
        codes = {str(item[key]).strip().upper() for key in ("isin", "secid") if item.get(key)}
        if default_risk._is_sovereign(item):
            return {f"code:{code}" for code in codes}, None, None
        ids = {str(item["emitter_id"])} if item.get("emitter_id") else set()
        ids.update(str(emitters[code]) for code in codes if emitters.get(code))
        keys = {f"id:{eid}" for eid in ids} | {f"code:{code}" for code in codes}
        keys.update(f"group:{groups[eid]}" for eid in ids if eid in groups)
        group = item.get("group") or (item.get("details") or {}).get("group")
        if group and group.startswith("g:"):
            keys.add(f"group:{group[2:]}")
        if group and group.startswith("e:"):
            keys.add(f"id:{group[2:]}")
        inn = item.get("inn")
        verified_inns = ({inn} if inn else set()) | {inns_by_id[eid] for eid in ids if eid in inns_by_id}
        verified_inns.update(inns_by_code[code] for code in codes if code in inns_by_code)
        keys.update(f"inn:{v}" for v in verified_inns)
        name = default_risk._safe_issuer_key(item.get("name"))
        return keys, name, inn

    def strong(keys: set[str]) -> bool:
        return any(key.startswith(("id:", "inn:", "group:")) for key in keys)

    sale_keys: set[str] = set()
    sale_names: set[str] = set()
    unknown_names: set[str] = set()
    for sale in sales:
        keys, name, _ = identity(sale)
        sale_keys.update(keys)
        if name and not default_risk._is_sovereign(sale):
            sale_names.add(name)
            if not strong(keys):
                unknown_names.add(name)

    def blocked(item: dict[str, Any], *, against: dict[str, Any] | None = None) -> bool:
        det = item.get("details") or {}
        item = {**det, **item, "kind": det.get("kind") or item.get("kind")}
        keys, name, inn = identity(item)
        if against is not None:
            other_keys, other_name, _ = identity(against)
            if keys & other_keys:
                return True
            if (name and name == other_name and not default_risk._is_sovereign(item)
                    and not default_risk._is_sovereign(against)
                    and not (strong(keys) and strong(other_keys))):
                return True
        if sale_keys & keys:
            return True
        if not default_risk._is_sovereign(item) and (name in unknown_names or
                (name in sale_names and not strong(keys))):
            return True
        if not tainted:
            return False
        return bool(default_risk.tainted_reason(item, tainted, today=today, inn=inn) or
                    any(key[3:] in (tainted.get("emitter_ids") or set()) for key in keys if key.startswith("id:")) or
                    any(key[4:] in (tainted.get("inns") or set()) for key in keys if key.startswith("inn:")))

    return blocked


def restrict_selection(sel: dict[str, Any], blocked: Callable[[dict[str, Any]], bool]) -> dict[str, Any]:
    return {**sel, **{key: [c for c in sel[key] if not blocked(c)]
                      for key in ("ranked", "ofz", "fx") if key in sel}}


def fx_cash_lines(now: datetime | None = None, *,
                  blocked: Callable[[dict[str, Any]], bool] | None = None) -> list[str]:
    """Строки для сайта: совет не старше 7 дней и только по тому же отчёту, что сейчас в агенте (иначе валюта могла уйти).
    Эмитенты и ISIN из тихого карандаша `tainted` молча исключаются."""
    state = db.get_state(STATE_FX_CASH) or {}
    try:
        today = today_msk(now)
        age = (today - date.fromisoformat(str(state.get("date"))[:10])).days
    except ValueError:
        return []
    account = db.get_state("account") or {}
    if age > REPEAT_DAYS or age < 0 or not state.get("report_date") or state.get("report_date") != account.get("report_date"):
        return []
    if blocked is None:
        from bond_swap import site_purchase_blocker
        blocked = site_purchase_blocker(today)
    lines: list[str] = []
    for it in state.get("items") or []:
        mutes = db.get_bond_mutes(today.isoformat(), account_id=it.get("account_id"))
        if it.get("quote_board") != FX_CASH_BOARD or it.get("currency") != "CNY" or str(it.get("isin") or "").upper() in mutes:
            continue
        if blocked(it):
            continue
        lines.append(fx_cash_site_line(it))
    return lines



def _live_book(row: dict[str, Any]) -> bool:
    return row.get("TRADINGSTATUS") == "T" and all((_f(row.get(side)) or 0) > 0 for side in ("BID", "OFFER"))


def has_live_corporate_market(board_rows: list[dict[str, Any]]) -> bool:
    return any(row.get("BOARDID") == "TQCB" and _live_book(row) for row in board_rows)


def _trading_now(board_rows: list[dict[str, Any]]) -> bool:
    statuses = [r.get("TRADINGSTATUS") for r in board_rows]
    return bool(statuses) and sum(1 for s in statuses if s == "T") > len(statuses) / 2


is_trading_day = cu.is_trading_day


def next_buy_day(day: date) -> date:
    """Ближайший день покупок не раньше day."""
    d = day
    for _ in range(40):
        if is_buy_day(d):
            return d
        d += timedelta(days=1)
    return day


def _pending_due(pending: dict[str, Any] | None, today: date) -> bool:
    """Отложенный совет созрел: день покупок уже наступил (даже если в сам день подбор не вышел)."""
    due = _d((pending or {}).get("due")) if isinstance(pending, dict) else None
    return bool(due and today >= due)


def is_buy_day(day: date) -> bool:
    """11-е и 26-е число (выходной → следующий торговый день): только тогда подбор и «Облигации недели» уходят в Telegram."""
    return cu.is_buy_day(day, is_trading_day)


REPORT_SNAPSHOT_LOCK = threading.Lock()


def report_snapshot() -> tuple[Any, list[dict[str, Any]], dict[str, Any]]:
    with REPORT_SNAPSHOT_LOCK:
        return db.get_state("portfolio_generation"), db.get_portfolio(), db.get_state("account") or {}


def portfolio_changed(run: dict[str, Any]) -> bool:
    return "generation" in run and db.get_state("portfolio_generation") != run["generation"]


def _fx_cash_after_prepare(today: date, account: dict[str, Any], prep: dict[str, Any],
                           log: Callable[[str], None] = print, dry: bool = False,
                           scout_fn: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
                           *, send_tg: bool = True) -> list[dict[str, Any]] | None:
    """Совет по валюте на счёте на готовом prepare(). prepare не «ok» (не торги, доска неполная…) — прежний совет не трогаем.
    dry — ничего не пишем и не шлём, только возвращаем. Сбой совета не должен ломать рублёвый подбор."""
    if prep.get("status") != "ok":
        return None
    try:
        items = fx_cash_advice(today, account, prep["sel"], prep["ctx"], log, scout_fn)
        if not dry and not portfolio_changed(prep):
            fx_cash_store(today, account, items, log, send_tg=send_tg)
        return items
    except Exception as exc:  # noqa: BLE001
        log(f"[bond_picker] совет по валюте на счёте не посчитан: {exc}")
        return None


def _dual_funding_note(
    short_label: str,
    info: dict[str, Any],
    spent_rub: float,
    fee_pct: float,
) -> str | None:
    """Честная строка источника финансирования подбора строго для одного счёта."""
    cash_a = float(info.get("cash_avail_rub") or 0.0)
    forced_a = float(info.get("forced_sell_net_rub") or 0.0)
    lqdt_net_a = float(info.get("lqdt_excess_net_rub") or 0.0)
    parts: list[str] = []
    used_cash = min(cash_a, spent_rub)
    rem = max(0.0, spent_rub - used_cash)
    used_forced = min(forced_a, rem)
    rem = max(0.0, rem - used_forced)
    used_lqdt = min(lqdt_net_a, rem)
    if used_cash >= 1_000.0 or (cash_a >= 1_000.0 and not (used_forced or used_lqdt)):
        parts.append(f"кэш ≈{_money(used_cash if used_cash >= 1_000.0 else cash_a)} ₽")
    if used_forced >= 1_000.0 or (forced_a >= 1_000.0 and spent_rub > cash_a):
        parts.append(f"продажа акций ≈{_money(used_forced if used_forced >= 1_000.0 else forced_a)} ₽")
    if used_lqdt >= 1_000.0:
        parts.append(f"лишний LQDT ≈{_money(used_lqdt)} ₽" + (f" (−{fee_pct:g}%)" if fee_pct > 0 else ""))
    if not parts:
        return None
    return f"Источник {short_label}: " + " + ".join(parts)


def _format_dual_text(per_acc_blocks: list[dict[str, Any]]) -> str:
    """Текст сводного подбора по БС и ИИС-3 для истории / Telegram."""
    all_lines: list[str] = []
    for blk in per_acc_blocks:
        picks = blk.get("picks") or []
        if not picks:
            continue
        label = blk["short_label"]
        avail = _money(round(blk["available_rub"], -2))
        all_lines.append(f"🏦 {label} (доступно ≈{avail} ₽):")
        for n, p in enumerate(picks, 1):
            till = (f"до оферты {_ddmm(p['horizon_date'], year=True)}" if p.get("has_put")
                    else f"до {_ddmm(p['horizon_date'], year=True)}")
            tail = "госбумага" if p["kind"] == "ofz" or p.get("sovereign") else f"рейтинг {p.get('rating', '').replace('-', '−')}"
            tax_tag = fees.tax_phrase(blk.get("account_type") or "broker")
            verb = "Ещё к ИИС" if p.get("cross_account_note") else ("Докупить" if p.get("held_same") else "Купить")
            if p["kind"] == "fx":
                cur = {"CNY": "юанях", "USD": "долларах", "EUR": "евро"}.get(p.get("fx_unit"), "валюте")
                all_lines.append(
                    f"{n}. {verb} {p['quantity']} шт. «{p.get('name')}» "
                    f"не дороже {_pct(p['price_limit'], 2).rstrip('0').rstrip(',')}% (≈{_money(round(p['cost_rub'], -2))} ₽) — "
                    f"≈{_pct(p.get('net_yield', p['shown_yield']))}% в {cur} {till}, {tail}."
                )
            else:
                all_lines.append(
                    f"{n}. {verb} {p['quantity']} шт. «{p.get('name')}» "
                    f"не дороже {_pct(p['price_limit'], 2).rstrip('0').rstrip(',')}% (≈{_money(round(p['cost_rub'], -2))} ₽) — "
                    f"≈{_pct(p.get('net_yield', p['shown_yield']))}% годовых {tax_tag} {till}, {tail}."
                )
    return "\n".join(all_lines) if all_lines else "Подходящих облигаций сейчас нет — деньги можно держать в фонде денежного рынка."


def _requires_lqdt_spread(account: dict[str, Any], planned_rub: float) -> bool:
    """На ИИС проверяем весь план, даже если собственных рублей уже больше 5 000."""
    cash = float(account.get("cash_avail_rub") or 0) + float(account.get("forced_sell_net_rub") or 0)
    excess = float(account.get("lqdt_excess_net_rub") or 0)
    if account.get("account_type") == "iis3":
        # Порог продажи уже применён к сумме до комиссии в account_rebalance_budgets.
        return excess > 0 and round(planned_rub, 2) > round(cash, 2)
    return cash < MIN_POSITION_RUB and excess >= MIN_POSITION_RUB


def _check_budget_picks(
    picks: list[dict[str, Any]], *, max_bond_rub: float, max_total_rub: float,
    fund_spent_rub: float = 0.0, cash_cover_rub: float | None = None,
    allow_lqdt: bool = True, account_id: str | None = None,
) -> str | None:
    """Финальная сверка собранных покупок счёта: лоты, дубли, бюджет облигаций и общий лимит с фондами."""
    if not picks:
        return None
    for lim_name, lim_val in (
        ("max_bond_rub", max_bond_rub),
        ("max_total_rub", max_total_rub),
        ("fund_spent_rub", fund_spent_rub),
    ):
        if isinstance(lim_val, bool) or _f(lim_val) is None or float(lim_val) < 0:
            return f"некорректный лимит бюджета ({lim_name})"
    if cash_cover_rub is not None and (
        isinstance(cash_cover_rub, bool) or _f(cash_cover_rub) is None or float(cash_cover_rub) < 0
    ):
        return "некорректный лимит бюджета (cash_cover_rub)"
    seen: set[str] = set()
    total = 0.0
    for p in picks:
        if account_id is not None and p.get("account_id") not in (None, account_id):
            return f"чужой счёт у {p.get('secid') or p.get('isin')}"
        raw_cost, raw_qty, raw_lot = p.get("cost_rub"), p.get("quantity"), p.get("lot_size")
        if isinstance(raw_cost, bool) or isinstance(raw_qty, bool) or isinstance(raw_lot, bool):
            return f"битый лот/сумма у {p.get('secid') or p.get('isin')}"
        cost, qty = _f(raw_cost), _f(raw_qty)
        lot_f = 1.0 if raw_lot is None else _f(raw_lot)
        if (
            not cost or cost <= 0 or not qty or qty <= 0 or qty != int(qty)
            or lot_f is None or lot_f < 1 or lot_f != int(lot_f) or int(qty) % int(lot_f)
        ):
            return f"битый лот/сумма у {p.get('secid') or p.get('isin')}"
        code = str(p.get("isin") or p.get("secid") or "").upper()
        if not code or code in seen:
            return f"дубль выпуска {code or '?'}"
        seen.add(code)
        total += cost
    if not math.isfinite(total):
        return "некорректная сумма покупок"
    if round(total, 2) > round(max_bond_rub, 2) + 1e-6 or round(total + fund_spent_rub, 2) > round(max_total_rub, 2) + 1e-6:
        return f"перерасход бюджета: {total + fund_spent_rub:.2f} > {max_total_rub:.2f}"
    if not allow_lqdt and cash_cover_rub is not None and round(total + fund_spent_rub, 2) > round(cash_cover_rub, 2) + 1e-6:
        return "использован LQDT без проверки спреда"
    return None


def _abort_budget_check(today: date, account_ids: list[str], note: str) -> None:
    """Перекрывает прошлую выдачу строкой kind='none' по каждому счёту и снимает отложенную отправку."""
    rid = uuid.uuid4().hex[:12]
    rows = [
        {"run_id": rid, "kind": "none", "account_id": aid, "free_rub": 0.0, "text": note,
         "details": {"market_checked": True, "budget_check_failed": True}}
        for aid in account_ids
    ]
    with db.atomic():
        db.save_bond_picks(rows)
        db.set_state(STATE_SITE_NOTE, {"date": today.isoformat(), "text": note})
        db.set_state(STATE_PENDING_TG, None)
        db.set_state(STATE_DUAL_MARKET_WAIT, None)


def _run_dual_accounts(*, dry: bool, today: date, value_fn: Callable[[dict[str, Any]], float],
                       scout_fn: Callable[[dict[str, Any]], dict[str, Any] | None] | None, scout: bool,
                       ignore_trading_hours: bool, log: Callable[[str], None],
                       prepared: dict[str, Any] | None,
                       send_tg: bool = True) -> dict[str, Any]:
    """Двухсчётный единый подбор: раздельные бюджеты B_bs и B_iis + Asset Location от V_total.
    При нехватке денег — справочный подбор. ИИС-3 проверяет доступность одного лота."""
    import target_portfolio

    accounts = sorted(
        db.get_accounts(),
        key=lambda a: (0 if a.get("account_type") != "iis3" else 1, a.get("account_id") or ""),
    )
    all_portfolio = db.get_portfolio()
    account_state = db.get_state("account") or {}
    try:
        import ldv as _ldv
        ldv_marks = _ldv.portfolio_marks(all_portfolio)
    except Exception:  # noqa: BLE001
        ldv_marks = None
    try:
        snap_pnl = target_portfolio._snapshot_pnl_map(
            all_portfolio, value_fn, db.get_state("entry_prices_snapshot"),
        )
        eq_sells = target_portfolio.strict_equity_sells(
            all_portfolio,
            value_fn,
            active_div_rally=target_portfolio._active_div_rally_map(),
            ldv_marks=ldv_marks,
            snapshot_pnl=snap_pnl,
        )
    except Exception:  # noqa: BLE001
        eq_sells = []
    forced_by_acc = target_portfolio.forced_equity_sell_proceeds_by_account(eq_sells, today=today)

    per_acc_inputs: dict[str, dict[str, Any]] = {}
    per_acc_money: dict[str, dict[str, Any]] = {}
    accounts_info: list[dict[str, Any]] = []
    primary_account_dict = dict(account_state)
    for acc in accounts:
        acc_id = acc["account_id"]
        acc_type = acc.get("account_type") or "broker"
        acc_like = dict(acc)
        if acc_type == "broker" and acc_like.get("cash_rub") is None and account_state:
            acc_like.update({
                k: account_state.get(k)
                for k in ("cash_rub", "cash_rub_only", "cash_by_currency", "report_date")
                if account_state.get(k) is not None
            })
        if acc_type == "broker" and not primary_account_dict:
            primary_account_dict = acc_like
        inp = money_inputs(today, all_portfolio, acc_like, account_id=acc_id, account_type=acc_type)
        mon = free_money(
            acc_like, inp["flows"], today,
            purchases_rub=inp["purchases_rub"], shorts_value_rub=inp["shorts_value_rub"],
            excluded_isins=inp["excluded"], account_type=acc_type,
        )
        per_acc_inputs[acc_id] = inp
        per_acc_money[acc_id] = mon
        rep_d = _d(acc_like.get("report_date"))
        rep_age = (today - rep_d).days if rep_d else None
        has_cash_field = acc_like.get("cash_rub_only") is not None or acc_like.get("cash_rub") is not None
        accounts_info.append({
            "account_id": acc_id,
            "account_type": acc_type,
            "label": "ИИС-3" if acc_type == "iis3" else "БС",
            "cash_rub": (mon["free_rub"] + inp["shorts_value_rub"]) if (has_cash_field and not inp.get("unknown_purchases")) else None,
            "short_value_rub": inp["shorts_value_rub"],
            "report_age_days": rep_age,
            "forced_sell_net_rub": forced_by_acc.get(acc_id, 0.0),
        })

    values = [value_fn(p) for p in all_portfolio]
    regime = target_portfolio._current_regime()
    reversal_watch = target_portfolio._current_reversal_watch() if regime == "bear" else False
    key_rate = target_portfolio._current_key_rate()
    prev_band = target_portfolio._resolve_rate_band(key_rate)
    cards = db.get_bond_cards()
    broker_free = sum(
        max(0.0, float(a["cash_rub"]) - float(a.get("short_value_rub") or 0.0))
        for a in accounts_info
        if a["account_type"] == "broker" and a.get("cash_rub") is not None
    )
    try:
        import iis_signals
        piggy = iis_signals.december_iis_piggybank(
            all_portfolio, value_fn, today=today, cash_rub=broker_free,
            regime=regime, reversal_watch=reversal_watch,
        )
    except Exception:  # noqa: BLE001
        piggy = None
    piggy_rub = float(piggy["target_rub"]) if piggy else 0.0
    account_budgets = target_portfolio.account_rebalance_budgets(
        all_portfolio, values, accounts_info, regime=regime, today=today,
        iis_piggybank_rub=piggy_rub, reversal_watch=reversal_watch,
    )
    allocation = target_portfolio.allocate_buckets_asset_location(
        all_portfolio, values, account_budgets,
        regime=regime, key_rate=key_rate, cards=cards, prev_band=prev_band,
        reversal_watch=reversal_watch,
    )
    acc_map = account_budgets.get("accounts") or {}
    ordered_ids = account_budgets.get("ordered_ids") or [a["account_id"] for a in accounts_info]
    bond_budgets = allocation.get("bond_budgets") or {}
    alloc_by_acc = allocation.get("allocations") or {}
    fund_by_acc = allocation.get("fund_allocations") or {}
    fee_pct = float(account_budgets.get("lqdt_fee_pct") or 0.0)

    def _build_summary(spent_map: dict[str, float] | None = None, notes_map: dict[str, str | None] | None = None) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for aid in ordered_ids:
            inf = acc_map.get(aid) or {}
            acc_t = inf.get("account_type") or "broker"
            short_l = inf.get("label") or ("ИИС-3" if acc_t == "iis3" else "БС")
            avail = float(inf.get("total_avail_rub") or 0.0)
            note = (notes_map or {}).get(aid)
            if note is None and spent_map is None:
                note = _dual_funding_note(short_l, inf, avail, fee_pct)
            out.append({
                "account_id": aid,
                "account_type": acc_t,
                "label": short_l,
                "fresh": bool(inf.get("fresh")),
                "available_rub": round(avail, 2),
                "bond_budget_rub": round(float(bond_budgets.get(aid) or 0.0), 2),
                "cash_avail_rub": round(float(inf.get("cash_avail_rub") or 0.0), 2),
                "forced_sell_net_rub": round(float(inf.get("forced_sell_net_rub") or 0.0), 2),
                "lqdt_excess_net_rub": round(float(inf.get("lqdt_excess_net_rub") or 0.0), 2),
                "funding_note": note,
            })
        return out

    primary_id = next((a["account_id"] for a in accounts_info if a["account_type"] == "broker"), ordered_ids[0])
    primary_money = per_acc_money[primary_id]
    total_bond_budget = sum(float(bond_budgets.get(aid) or 0.0) for aid in ordered_ids)
    any_actionable_budget = any(
        float(bond_budgets.get(aid) or 0.0) >= (
            IIS_MIN_BUY_RUB if (acc_map.get(aid) or {}).get("account_type") == "iis3" else MIN_POSITION_RUB
        )
        for aid in ordered_ids
    )
    result: dict[str, Any] = {
        "money": primary_money,
        "today": today.isoformat(),
        "account_budgets": account_budgets,
        "allocation": allocation,
    }

    has_fund_reserve = any(float((acc_map.get(aid) or {}).get("reserve_need_from_cash_rub") or 0.0) > 0 for aid in ordered_ids) or any(
        sum((fund_by_acc.get(aid) or {}).values()) >= MIN_POSITION_RUB for aid in ordered_ids
    )

    valuation_incomplete = any(_is_incomplete_valuation(p, v) for p, v in zip(all_portfolio, values))
    if prepared is not None and portfolio_changed(prepared):
        return {**result, "status": "portfolio_changed"}
    try:
        prep = prepared if prepared is not None else prepare(
            today, all_portfolio, primary_account_dict, value_fn,
            dry=dry, ignore_trading_hours=ignore_trading_hours, free_rub=None,
            log=log, apply_mutes=False,
        )
    except Exception as exc:  # noqa: BLE001
        if not any_actionable_budget and not valuation_incomplete:
            summary_rows = _build_summary()
            if not dry:
                db.set_state(STATE_DUAL_SUMMARY, {"date": today.isoformat(), "accounts": summary_rows})
                db.set_state(STATE_LOW, None)
            return {**result, "status": "fund_reserve" if has_fund_reserve else "skip", "amount_rub": 0.0, "dual_summary": summary_rows}
        raise exc
    result["universe"] = prep.get("universe")
    if prep.get("status") == "portfolio_incomplete" or (prep.get("status") == "ok" and valuation_incomplete):
        return {**result, **{k: v for k, v in prep.items() if k in ("status", "unknown")}, "status": "portfolio_incomplete"}
    board_rows = prep.get("board_rows")
    if board_rows is not None and not has_live_corporate_market(board_rows):
        log(f"[bond_picker] {DUAL_MARKET_WAIT_TEXT}")
        if not dry:
            db.set_state(STATE_DUAL_MARKET_WAIT, {"date": today.isoformat(), "at": db._now()})
        return {**result, "status": "not_trading_now"}
    if prep.get("status") != "ok":
        if not any_actionable_budget and not valuation_incomplete:
            summary_rows = _build_summary()
            if not dry:
                db.set_state(STATE_DUAL_SUMMARY, {"date": today.isoformat(), "accounts": summary_rows})
                db.set_state(STATE_LOW, None)
            return {**result, "status": "fund_reserve" if has_fund_reserve else "skip", "amount_rub": 0.0, "dual_summary": summary_rows}
        return {**result, **{k: v for k, v in prep.items() if k in ("status", "unknown")}}
    ctx, sel = prep["ctx"], prep["sel"]
    if board_rows is not None:
        live_codes = {r.get("SECID") for r in board_rows if r.get("SECID") and _live_book(r)}
        sel = restrict_selection(sel, lambda c: c["secid"] not in live_codes)

    # Сначала подбираем на ИИС-3 (налоговая экономия 13% на корпоратах/коротких/валюте), затем на БС — строго из раздельных бюджетов
    assemble_order = sorted(ordered_ids, key=lambda aid: (0 if (acc_map.get(aid) or {}).get("account_type") == "iis3" else 1, aid))
    scout_impl = (scout_fn or functools.partial(default_scout, log=log)) if scout else None
    shared_left: dict[str, float] = {}
    picks_by_acc: dict[str, dict[str, Any]] = {}
    showcase_by_acc: dict[str, dict[str, Any]] = {}
    notes_by_acc: dict[str, str | None] = {}
    spent_by_acc: dict[str, float] = {}
    all_scouted: list[dict[str, Any]] = []
    combined_picks: list[dict[str, Any]] = []
    shadow_minimums: dict[str, float] = {}
    combined_showcase: list[dict[str, Any]] = []
    picked_isins: set[str] = set()
    missing_fund = False
    girbo_cache = ctx.setdefault("_girbo_cache", {})
    long_ofz_gap_global = float((ctx.get("bucket_gaps") or {}).get("long_ofz") or 0.0)

    for aid in assemble_order:
        b_budget = float(bond_budgets.get(aid) or 0.0)
        inf = acc_map.get(aid) or {}
        if not inf.get("fresh"):
            continue
        acc_t = inf.get("account_type") or "broker"
        short_l = inf.get("label") or ("ИИС-3" if acc_t == "iis3" else "БС")
        # Mute строго по счёту и рейтинг доходности с учётом налога счёта (0% на ИИС-3)
        sel_a = _filter_sel_for_account(sel, today, aid, acc_t, girbo_cache=girbo_cache)
        fund_spent_a = sum(float(v) for k, v in (fund_by_acc.get(aid) or {}).items() if k != "money")
        avail_a = float(inf.get("total_avail_rub") or 0.0)
        b_budget = min(b_budget, max(0.0, round(avail_a - fund_spent_a, 2)))
        uses_lqdt = _requires_lqdt_spread(inf, b_budget + fund_spent_a)
        min_pos_a = IIS_MIN_BUY_RUB if (acc_t == "iis3" and not uses_lqdt) else MIN_POSITION_RUB

        shadow_minimums[aid] = min_pos_a
        leader = None
        ctx_a = ctx
        if acc_t == "iis3":
            ctx_a = {**ctx, "_account_checks": {}}
            gaps = allocation.get("initial_gaps") or {}
            target_ctx = ctx_a
            if "short" in gaps and "corp" in gaps:
                target_ctx = {**ctx_a, "bucket_gaps": gaps, "ranked_gaps": []}
            fin_target = _assemble_showcase(
                sel_a, target_ctx, scout_impl, log=log, account_type=acc_t,
                allow_long_ofz=False, max_picks=IIS_COUPON_SHOWCASE_MAX_PICKS,
            )
            all_scouted.extend(fin_target.get("scouted") or [])
            missing_fund |= bool(fin_target.get("fund_rate_unavailable"))
            leader = next(iter(fin_target.get("picks") or ()), None)

        if b_budget >= min_pos_a:
            min_spread = LQDT_DEPLOY_MIN_SPREAD_PP if uses_lqdt else 0.0
            fin_a = assemble(
                sel_a, b_budget, ctx_a, scout_impl, log=log,
                account_type=acc_t, bucket_alloc=alloc_by_acc.get(aid), shared_left=shared_left,
                defer_isins=set(picked_isins), min_spread_over_fund_pp=min_spread,
                min_position_rub=min_pos_a,
                today=today,
            )
            all_scouted.extend(fin_a.get("scouted") or [])
            if fin_a.get("fund_rate_unavailable") and not fin_a.get("picks"):
                missing_fund = True
            picks_a = fin_a.get("picks") or []
            if leader and picks_a and not leader["coupon_target"]["quantity"]:
                leader = None
            if leader:
                for pick in picks_a:
                    if pick["secid"] == leader["secid"] and leader["coupon_target"]["quantity"]:
                        pick["coupon_target"] = leader["coupon_target"]
                        leader = None  # одна строка с двумя количествами
                        break
            cost_a = sum(float(p.get("cost_rub") or 0.0) for p in picks_a)
            spent_by_acc[aid] = cost_a + fund_spent_a
            note_a = _dual_funding_note(short_l, inf, spent_by_acc[aid], fee_pct) if spent_by_acc[aid] >= 1_000.0 else None
            notes_by_acc[aid] = note_a
            if picks_a:
                picks_by_acc[aid] = {
                    "account_id": aid,
                    "account_type": acc_t,
                    "short_label": short_l,
                    "available_rub": float(inf.get("total_avail_rub") or 0.0),
                    "bond_budget_rub": b_budget,
                    "uses_lqdt": uses_lqdt,
                    "picks": picks_a,
                    "fund_rate": fin_a.get("fund_rate"),
                    "funding_note": note_a,
                }
                for p in picks_a:
                    isin_u = str(p.get("isin") or "").strip().upper()
                    if isin_u:
                        picked_isins.add(isin_u)
                    combined_picks.append({**p, "account_id": aid, "account_type": acc_t, "account_label": short_l})
                if not leader:
                    continue
            # Если источник был только LQDT и ни одна бумага не превзошла порог перекладки — даём справочный ориентир (без продажи LQDT)
            if not uses_lqdt and acc_t != "iis3":
                picks_by_acc[aid] = {
                    "account_id": aid,
                    "account_type": acc_t,
                    "short_label": short_l,
                    "available_rub": float(inf.get("total_avail_rub") or 0.0),
                    "bond_budget_rub": b_budget,
                    "picks": [],
                    "fund_rate": fin_a.get("fund_rate"),
                    "funding_note": None,
                }
                continue

        # Бюджет меньше порога (или на ИИС-3 не прошла ни одна покупка / LQDT-перекладка не прошла порог спреда):
        # даём справочный ориентир; в декабре при активной копилке ИИС-3 на БС справочные облигации не показываем.
        if acc_t == "broker" and (piggy or inf.get("iis_reserved_rub")):
            spent_by_acc.setdefault(aid, sum(float(v) for k, v in (fund_by_acc.get(aid) or {}).items() if k != "money"))
            notes_by_acc[aid] = None
            continue
        if acc_t == "iis3":
            fin_sh = fin_target
            sh_picks = [leader] if leader else []
        else:
            fin_sh = _assemble_showcase(
                sel_a, ctx, scout_impl, log=log, account_type=acc_t,
                defer_isins=set(picked_isins), allow_long_ofz=long_ofz_gap_global >= MIN_POSITION_RUB,
            )
            missing_fund |= bool(fin_sh.get("fund_rate_unavailable"))
            all_scouted.extend(fin_sh.get("scouted") or [])
            sh_picks = fin_sh.get("picks") or []
        spent_by_acc.setdefault(aid, fund_spent_a)
        notes_by_acc.setdefault(aid, None)
        if sh_picks:
            showcase_by_acc[aid] = {
                "account_id": aid,
                "account_type": acc_t,
                "short_label": short_l,
                "available_rub": float(inf.get("total_avail_rub") or 0.0),
                "bond_budget_rub": b_budget,
                "picks": sh_picks,
                "fund_rate": fin_sh.get("fund_rate"),
                "funding_note": None,
            }
            for p in sh_picks:
                combined_showcase.append({**p, "account_id": aid, "account_type": acc_t, "account_label": short_l})

    summary_rows = _build_summary(spent_by_acc, notes_by_acc)
    blocks_ordered = [picks_by_acc[aid] for aid in ordered_ids if aid in picks_by_acc]
    showcase_ordered = [showcase_by_acc[aid] for aid in ordered_ids if aid in showcase_by_acc]
    text = FUND_RATE_UNAVAILABLE if (missing_fund and not combined_picks) else _format_dual_text(blocks_ordered)
    mmf = next((b["fund_rate"] for b in blocks_ordered + showcase_ordered if b.get("fund_rate") is not None), None)
    status_out = "ok"
    if not any_actionable_budget:
        status_out = "fund_reserve" if has_fund_reserve else ("showcase" if combined_showcase else "skip")
    result.update(
        status=status_out,
        select=sel,
        final={"picks": combined_picks, "showcase": combined_showcase, "scouted": all_scouted,
               "fund_rate": mmf, "fund_rate_unavailable": missing_fund},
        text=text,
        amount_rub=total_bond_budget,
        dual_summary=summary_rows,
    )
    budget_errors: list[str] = []
    for aid, blk in picks_by_acc.items():
        inf = acc_map.get(aid) or {}
        fund_a = sum(float(v) for k, v in (fund_by_acc.get(aid) or {}).items() if k != "money")
        cash_a = float(inf.get("cash_avail_rub") or 0.0) + float(inf.get("forced_sell_net_rub") or 0.0)
        err = _check_budget_picks(
            blk.get("picks") or [],
            max_bond_rub=float(blk["bond_budget_rub"]),
            max_total_rub=float(inf.get("total_avail_rub") or 0.0),
            fund_spent_rub=fund_a,
            cash_cover_rub=cash_a,
            allow_lqdt=(blk["account_type"] != "iis3") or bool(blk.get("uses_lqdt")),
            account_id=aid,
        )
        if err:
            budget_errors.append(f"{blk['short_label']}: {err}")
    if budget_errors:
        note = "Подбор облигаций отложен: не пройдена проверка бюджета счетов."
        log(f"[bond_picker] budget check failed: {'; '.join(budget_errors)}")
        if not dry:
            if portfolio_changed(prep):
                return {**result, "status": "portfolio_changed"}
            _abort_budget_check(today, list(ordered_ids), note)
            db.set_state(
                STATE_DUAL_SUMMARY,
                {"date": today.isoformat(), "accounts": _build_summary(
                    {aid: 0.0 for aid in ordered_ids}, {aid: None for aid in ordered_ids}
                )},
            )
        return {**result, "status": "budget_check_failed", "budget_errors": budget_errors}
    if dry:
        return result
    if portfolio_changed(prep):
        return {**result, "status": "portfolio_changed"}
    if missing_fund and not combined_picks and not combined_showcase:
        db.set_state(STATE_SITE_NOTE, {"date": today.isoformat(), "text": FUND_RATE_UNAVAILABLE})
        return {**result, "status": "no_fund_rate"}
    if not combined_picks and not combined_showcase and any("не ответила" in s_["scout"] or "лимит" in s_["scout"] for s_ in all_scouted):
        log("[bond_picker] ничего не выбрано из-за сбоя или лимита разведки — «подходящих нет» не пишем")
        return {**result, "status": "scout_failed"}

    run_id = uuid.uuid4().hex[:12]

    def _make_pick_row(p: dict[str, Any], *, kind_str: str, blk: dict[str, Any], idx: int) -> dict[str, Any]:
        aid = blk["account_id"]
        acc_t = blk["account_type"]
        note_a = blk["funding_note"] if kind_str == "pick" else None
        avail_a = blk["available_rub"]
        rep_date_a = (per_acc_money.get(aid) or {}).get("report_date")
        room_val = p.get("room_rub")
        ceiling_rub = round(min(float(room_val), float(ctx.get("per_bond_cap", float("inf")))), 2) if room_val is not None and math.isfinite(float(room_val)) else p["cost_rub"]
        return {
            "run_id": run_id, "kind": kind_str, "account_id": aid,
            "isin": p.get("isin"), "secid": p["secid"], "name": p.get("name"),
            "emitter_id": p.get("emitter_id"), "quantity": p["quantity"], "price_limit": p["price_limit"],
            "cost_rub": p["cost_rub"], "yield_pct": p.get("net_yield", p["shown_yield"]), "premium_pp": p.get("premium"),
            "rating": p.get("rating"), "mmf_rate": blk.get("fund_rate"), "free_rub": avail_a, "text": text,
            "details": {
                "account_id": aid, "account_type": acc_t, "account_available_rub": round(avail_a, 2),
                "exchange_yield": p["yield_pct"], "gross_yield": p["shown_yield"], "accrued": p.get("accrued"),
                "avg_value_rub": p.get("avg_value_rub"), "rating_details": p.get("rating_details"),
                "share_after": p.get("share_after"), "held_same": p.get("held_same"), "held_rub": p.get("held_rub"),
                **({"cross_account_note": p["cross_account_note"]} if p.get("cross_account_note") else {}),
                **({"showcase": True, "ceiling_rub": ceiling_rub} if kind_str == "showcase" else {}),
                **({"coupon_target": p["coupon_target"]} if p.get("coupon_target") else {}),
                **({"unit_rub": round(float(p["unit_rub"]), 2), "lot_size": int(p.get("lot_size") or 1),
                    "lot_rub": round(p["cost_rub"] * int(p.get("lot_size") or 1) / p["quantity"], 2)} if p.get("unit_rub") else {}),
                "horizon_date": p.get("horizon_date"), "has_put": p.get("has_put"), "kind": p["kind"],
                **({"is_floater": True} if p.get("is_floater") else {}),
                "report_date": rep_date_a, "group": p.get("group"),
                **({"funding_note": note_a} if (idx == 0 and note_a) else {}),
                "intrinsic_score": round(p["intrinsic_score"], 2) if p.get("intrinsic_score") is not None else None,
                "rank_yield": round(p["rank_yield"], 2) if p.get("rank_yield") is not None else None,
                "rank_factors": list(p.get("rank_factors") or []),
                **({"fx_unit": p.get("fx_unit"), "fx_rate": p.get("fx_rate"), "face_rub": p.get("face_rub"),
                    "sovereign": bool(p.get("sovereign")), "insurance": True, "facevalue": p.get("face_value"),
                    "fx_rate_source": p.get("fx_rate_source"), "fx_rate_date": p.get("fx_rate_date")} if p["kind"] == "fx" else {}),
            },
        }

    rows = []
    for blk in blocks_ordered:
        for idx, p in enumerate(blk["picks"]):
            rows.append(_make_pick_row(p, kind_str="pick", blk=blk, idx=idx))
    for blk in showcase_ordered:
        for idx, p in enumerate(blk["picks"]):
            rows.append(_make_pick_row(p, kind_str="showcase", blk=blk, idx=idx))
    if not rows:
        rows = [{"run_id": run_id, "kind": "none", "account_id": primary_id, "mmf_rate": mmf,
                 "free_rub": total_bond_budget, "text": text, "details": {"market_checked": True}}]
    with db.atomic():
        db.save_bond_picks(rows)
        db.set_state(STATE_DUAL_SUMMARY, {"date": today.isoformat(), "accounts": summary_rows})
        db.set_state(STATE_DUAL_MARKET_WAIT, None)
        db.set_state(STATE_SITE_NOTE, None)
    if combined_picks:
        try:
            import pit_store
            board_rows = prep.get("board_rows") or []
            if board_rows:
                tracked = {str(p.get("secid") or p.get("isin") or "").upper() for p in all_portfolio if p.get("sec_type") in ("bond", "eurobond")}
                tracked.update(str(p.get("secid") or "").upper() for p in combined_picks if p.get("secid"))
                quote_rows = [r for r in board_rows if str(r.get("SECID") or "").upper() in tracked]
                if quote_rows:
                    pit_store.snapshot_quotes(quote_rows, context="pick", as_of=today.isoformat())
            for p in combined_picks:
                pit_store.log_decision(
                    "bond_pick_shown",
                    subject_isin=p.get("isin"),
                    subject_secid=p.get("secid"),
                    subject_name=p.get("name"),
                    rule_version="priority_v2",
                    agent_action="pick",
                    bid_price=p.get("bid"),
                    ask_price=p.get("offer"),
                    ref_price=p.get("price_limit"),
                    quantity=p.get("quantity"),
                    details={
                        "run_id": run_id,
                        "rating": p.get("rating"),
                        "net_yield": p.get("net_yield", p.get("shown_yield")),
                        "intrinsic_score": p.get("intrinsic_score"),
                        "account_id": p.get("account_id"),
                        "account_type": p.get("account_type"),
                    },
                )
        except Exception as exc:  # noqa: BLE001
            log(f"[pit_store] dual pick log skipped: {exc}")
        try:
            import portfolio_advisor
            reports = {aid: m.get("report_date") for aid, m in per_acc_money.items()}
            proposals = [{**p, "_min_position_rub": shadow_minimums[p["account_id"]]} for p in combined_picks]
            funding = {}
            for aid, spent in spent_by_acc.items():
                info = acc_map[aid]
                available = (info.get("cash_avail_rub") or 0) + (info.get("forced_sell_net_rub") or 0)
                bond_cost_a = sum(float(p.get("cost_rub") or 0.0) for p in combined_picks if p.get("account_id") == aid)
                fund_spent_a = max(0.0, spent - bond_cost_a)
                cash_for_bonds = max(0.0, available - fund_spent_a)
                lqdt_left_for_bonds = max(0.0, (info.get("lqdt_excess_net_rub") or 0) - max(0.0, fund_spent_a - available))
                funding[aid] = min(lqdt_left_for_bonds, max(0.0, bond_cost_a - cash_for_bonds))
            portfolio_advisor.log_batch(proposals, {**ctx, "funding": funding}, mmf, today, reports, run_id)
        except Exception as exc:
            log(f"[portfolio_advisor] расчёт пропущен: {exc}")
    if send_tg:
        pending = db.get_state(STATE_PENDING_TG) or None
        send_day = is_buy_day(today) or _pending_due(pending, today)
        if combined_picks and not send_day:
            db.set_state(STATE_PENDING_TG, {"date": today.isoformat(), "due": next_buy_day(today).isoformat()})
            log("[bond_picker] двухсчётный подбор готов, в Telegram уйдёт в день покупок (11-го/26-го)")
        elif combined_picks and db.get_state(STATE_TG_SENT) == today.isoformat():
            log("[bond_picker] в Telegram сегодня уже поставлено — второй раз не ставим")
        elif combined_picks:
            from tg_notifier import send_telegram_text
            if signal_guard.allow(combined_picks) and send_telegram_text(text):
                db.set_state(STATE_TG_SENT, today.isoformat())
                db.set_state(STATE_PENDING_TG, None)
                try:
                    import bond_swap
                    bond_swap.mark_sent_today(today)
                except Exception as exc:  # noqa: BLE001
                    log(f"[bond_picker] не удалось отметить «Облигации недели»: {exc}")
        else:
            log(f"[bond_picker] {text} (в Telegram не шлём)")
        if combined_picks or any_actionable_budget:
            last = db.get_state(STATE_LAST) or {}
            counted_keys = {f"{f.get('isin')}|{f.get('pay_date')}" for m in per_acc_money.values() for f in (m.get("counted") or [])}
            db.set_state(STATE_LAST, {
                "date": today.isoformat(),
                "report_date": primary_money.get("report_date"),
                "payments": sorted(counted_keys | set(last.get("payments") or []))[-200:],
            })
    db.set_state(STATE_LOW, None)
    if combined_picks and not db.get_state(STATE_FIRST_LIVE):
        db.set_state(STATE_FIRST_LIVE, today.isoformat())
    return result


def run(*, dry: bool = False, now: datetime | None = None, today: date | None = None, value_fn: Callable[[dict[str, Any]], float] | None = None,
        scout_fn: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None, scout: bool = True,
        amount_override: float | None = None, ignore_trading_hours: bool = False,
        log: Callable[[str], None] = print, prepared: dict[str, Any] | None = None,
        send_tg: bool = True) -> dict[str, Any]:
    """Подбор к сводке 16:00 МСК и при загрузке отчёта. dry=True — ничего не отправляет и не пишет подбор
    (кэши разведки и названий эмитентов пишутся — они общие).
    send_tg=False — обновить витрину/подбор на сайте без отправки в Telegram и без блокировки дневного прогона.
    Без выключателя (BOND_PICKER_ENABLED=1) настоящий запуск ничего не делает."""
    if not dry and not enabled():
        return {"status": "off"}
    today = today or today_msk(now)
    if not is_trading_day(today) and not ignore_trading_hours:
        return {"status": "not_trading_day"}
    if value_fn is None:
        from moex_client import position_value as value_fn  # noqa: N813  то же значение, что на сайте
    if amount_override is None and db.has_iis3():
        return _run_dual_accounts(
            dry=dry, today=today, value_fn=value_fn,
            scout_fn=scout_fn, scout=scout,
            ignore_trading_hours=ignore_trading_hours, log=log, prepared=prepared,
            send_tg=send_tg,
        )
    shared_inputs = prepared.get("picker_inputs") if prepared else None
    if shared_inputs is None:
        portfolio = db.get_portfolio()
        account = db.get_state("account") or {}
        inputs = money_inputs(today, portfolio, account)
        money = free_money(account, inputs["flows"], today, purchases_rub=inputs["purchases_rub"],
                           shorts_value_rub=inputs["shorts_value_rub"], excluded_isins=inputs["excluded"],
                           account_type=(account.get("account_type") or "broker"))
    else:
        portfolio, account, inputs, money = shared_inputs
    result: dict[str, Any] = {"money": money, "today": today.isoformat()}

    # Заранее: погашение ≥ 10 000 ₽ в ближайшие 3 торговых дня
    ahead = [d.isoformat() for d in (today + timedelta(days=k) for k in range(1, 10)) if is_trading_day(d)]
    sent_notices = set(db.get_state(STATE_NOTICES) or [])
    notices = notice_lines(today, inputs["flows"], ahead, sent_notices, inputs["excluded"])
    result["notices"] = [t for _, t in notices]
    if notices and not dry:
        for key, text in notices:
            log(f"[bond_picker] {text}")  # в Telegram не шлём (аудит 13.11): «Куда вложить» придёт после выплаты
            sent_notices.add(key)
        db.set_state(STATE_NOTICES, sorted(sent_notices)[-200:])

    last = db.get_state(STATE_LAST)
    early_lqdt_excess = 0.0
    early_tax_cash = 0.0
    tax_unknown = False
    try:
        import target_portfolio
        rep_d = _d(account.get("report_date"))
        rep_age = (today - rep_d).days if rep_d else None
        if rep_age is not None and rep_age <= REPORT_MAX_AGE_DAYS and portfolio:
            early_cash = money["free_rub"] + inputs["shorts_value_rub"]
            early_reg = target_portfolio._current_regime()
            early_rev = target_portfolio._current_reversal_watch() if early_reg == "bear" else False
            early_rebal = target_portfolio.rebalance_budget(
                portfolio, [value_fn(p) for p in portfolio], early_cash,
                inputs["shorts_value_rub"], regime=early_reg,
                report_age_days=rep_age, today=today, reversal_watch=early_rev,
                account_type=(account.get("account_type") or "broker"),
            )
            early_lqdt_excess = float(early_rebal.get("lqdt_excess_net_rub") or 0.0)
            early_tax_cash = float(early_rebal.get("tax_hold_cash_rub") or 0.0)
            tax_unknown = bool(early_rebal.get("tax_unknown"))
    except Exception:  # noqa: BLE001
        early_lqdt_excess = 0.0
        early_tax_cash = 0.0
    free_after_tax = max(0.0, float(money["free_rub"]) - early_tax_cash)
    money_for_decide = (
        {**money, "free_rub": round(free_after_tax + early_lqdt_excess, 2)}
        if early_lqdt_excess >= MIN_POSITION_RUB
        else ({**money, "free_rub": round(free_after_tax, 2)} if early_tax_cash > 0 else money)
    )
    if tax_unknown:
        decision = {"run": False, "low": False, "why": "Не удалось проверить январский налог"}
        return {**result, "decision": decision, "status": "skip"}
    if amount_override is None and inputs.get("unknown_purchases"):
        decision = {"run": False, "low": False, "why": "не удалось оценить расход по ручной сделке (неизвестен номинал или курс)"}
    else:
        decision = decide(today, money_for_decide, inputs["flows"], None if dry else last, inputs["excluded"])
    fx_amounts = fx_cash_amounts(account)   # валюта на счёте от порога FX_CASH_PRECHECK
    fx_scout_fn = (scout_fn or functools.partial(default_scout, log=log)) if scout else None   # та же разведка, что у assemble
    pending = db.get_state(STATE_PENDING_TG) or None
    send_day = is_buy_day(today) or _pending_due(pending, today)
    if not dry and not decision["run"] and not inputs.get("unknown_purchases") and send_day and db.get_state(STATE_TG_SENT) != today.isoformat():
        # День покупок (или ждавший совет созрел, а в сам день не вышло): «подбор уже был» не глушит — пересчитываем
        # на живых ценах заново и отправляем, если есть кандидаты
        again = decide(today, money_for_decide, inputs["flows"], None, inputs["excluded"])
        if again["run"]:
            decision = again
        elif pending:
            db.set_state(STATE_PENDING_TG, None)
    result["decision"] = decision
    if prepared and portfolio_changed(prepared):
        return {**result, "status": "portfolio_changed"}
    if dry and amount_override is None and not decision["run"] and early_tax_cash > 0:
        return {**result, "status": "skip"}
    if not decision["run"] and not dry:
        low_prep = None
        if decision.get("low"):   # денег мало по свежему отчёту — старый список на сайте заменяем на 1–2 справочные лучшие бумаги
            db.set_state(STATE_LOW, {"date": today.isoformat(), "free_rub": money["free_rub"],
                                     "report_date": money["report_date"], "why": decision.get("why")})
            try:
                low_prep = prepared if prepared is not None else prepare(
                    today, portfolio, account, value_fn, dry=dry,
                    ignore_trading_hours=ignore_trading_hours, site_note=False, log=log,
                )
            except Exception as exc:  # noqa: BLE001
                log(f"[bond_picker] справочный подбор при малом кэше пропущен: {exc}")
                low_prep = None
            if low_prep and low_prep.get("status") == "ok" and not portfolio_changed(low_prep):
                sh_ctx, sh_sel = low_prep["ctx"], low_prep["sel"]
                long_gap = float((sh_ctx.get("bucket_gaps") or {}).get("long_ofz") or 0.0)
                sh_fin = _assemble_showcase(
                    sh_sel, sh_ctx, fx_scout_fn, log=log,
                    account_type=(account.get("account_type") or "broker"),
                    allow_long_ofz=(long_gap >= MIN_POSITION_RUB),
                )
                sh_picks = sh_fin.get("picks") or []
                if sh_picks:
                    sh_run_id = uuid.uuid4().hex[:12]
                    sh_mmf = sh_fin.get("fund_rate")
                    sh_rows = []
                    for p in sh_picks:
                        room_v = p.get("room_rub")
                        ceil_rub = round(min(float(room_v), float(sh_ctx.get("per_bond_cap", float("inf")))), 2) if room_v is not None and math.isfinite(float(room_v)) else p["cost_rub"]
                        sh_rows.append({
                            "run_id": sh_run_id, "kind": "showcase", "isin": p.get("isin"), "secid": p["secid"],
                            "name": p.get("name"), "emitter_id": p.get("emitter_id"), "quantity": p["quantity"],
                            "price_limit": p["price_limit"], "cost_rub": p["cost_rub"],
                            "yield_pct": p.get("net_yield", p["shown_yield"]), "premium_pp": p.get("premium"),
                            "rating": p.get("rating"), "mmf_rate": sh_mmf, "free_rub": money["free_rub"], "text": "",
                            "details": {
                                "exchange_yield": p["yield_pct"], "gross_yield": p["shown_yield"], "accrued": p.get("accrued"),
                                "avg_value_rub": p.get("avg_value_rub"), "rating_details": p.get("rating_details"),
                                "share_after": p.get("share_after"), "held_same": p.get("held_same"), "held_rub": p.get("held_rub"),
                                "horizon_date": p.get("horizon_date"), "has_put": p.get("has_put"), "kind": p["kind"],
                **({"is_floater": True} if p.get("is_floater") else {}),
                                "report_date": money["report_date"], "group": p.get("group"),
                                "showcase": True, "ceiling_rub": ceil_rub,
                                "intrinsic_score": round(p["intrinsic_score"], 2) if p.get("intrinsic_score") is not None else None,
                                "rank_yield": round(p["rank_yield"], 2) if p.get("rank_yield") is not None else None,
                                "rank_factors": list(p.get("rank_factors") or []),
                            },
                        })
                    db.save_bond_picks(sh_rows)
                    db.set_state(STATE_DUAL_MARKET_WAIT, None)
                    result["showcase"] = sh_picks
        if fx_amounts:   # рублей мало, а валюты может хватить на одну бумагу — советуем отдельно (19.11)
            fx_prep = low_prep if low_prep is not None else (
                prepared if prepared is not None else prepare(today, portfolio, account, value_fn, dry=dry, ignore_trading_hours=ignore_trading_hours, log=log)
            )
            _fx_cash_after_prepare(today, account, fx_prep, log, scout_fn=fx_scout_fn, send_tg=send_tg)
        return {**result, "status": "skip"}
    amount = amount_override if amount_override is not None else (decision.get("amount_rub") or money["free_rub"] * SPEND_SHARE)

    if prepared is not None:
        prep = prepared
    else:
        try:
            prep = prepare(today, portfolio, account, value_fn, dry=dry,
                           ignore_trading_hours=ignore_trading_hours, free_rub=money["free_rub"], log=log)
        except TypeError:
            prep = prepare(today, portfolio, account, value_fn, dry=dry,
                           ignore_trading_hours=ignore_trading_hours, log=log)
    result["universe"] = prep.get("universe")
    if prep["status"] != "ok":
        return {**result, **{k: v for k, v in prep.items() if k in ("status", "unknown")}}
    ctx, sel = prep["ctx"], prep["sel"]
    if fx_amounts:   # доску второй раз не качаем: совет по валюте считается на том же prepare
        result["fx_cash"] = _fx_cash_after_prepare(today, account, prep, log, dry=dry, scout_fn=fx_scout_fn, send_tg=send_tg)

    rebal = ctx.get("rebalance_budget") or {}
    lqdt_excess_net = float(rebal.get("lqdt_excess_net_rub") or 0.0)
    reserve_from_cash = float(rebal.get("reserve_need_from_cash_rub") or 0.0)
    tax_hold_cash = float(rebal.get("tax_hold_cash_rub") or 0.0)
    cash_avail = max(0.0, float(money["free_rub"]) - tax_hold_cash - reserve_from_cash)
    budget_label_rub: float | None = None
    lqdt_funding = lqdt_excess_net   # сколько LQDT реально идёт в дело (продажа = эта же сумма)
    if amount_override is not None:
        fund_reserve = 0.0
    elif decision.get("basis") == "report" and lqdt_excess_net >= MIN_POSITION_RUB:
        raw_non_lqdt = float(ctx.get("gross_non_lqdt_fund_reserve_rub") or 0.0)
        fund_reserve = raw_non_lqdt
        # Продаём LQDT ровно под недовес после кэша — та же база, что у строки «Продать LQDT» в кокпите
        # (иначе «Продать» и «Купить» показывают разные суммы одного источника).
        underweight = sum(float(g.get("gap_rub") or 0.0) for g in (ctx.get("ranked_gaps") or []))
        lqdt_funding = min(lqdt_excess_net, max(0.0, underweight - cash_avail))
        amount = max(0.0, cash_avail * SPEND_SHARE + lqdt_funding - raw_non_lqdt)
        budget_label_rub = max(0.0, cash_avail + lqdt_funding - raw_non_lqdt)
    elif decision.get("basis") == "report" and reserve_from_cash > 0:
        non_lqdt_res = float(ctx.get("non_lqdt_fund_reserve_rub") or 0.0)
        fund_reserve = reserve_from_cash + non_lqdt_res
        amount = max(0.0, cash_avail * SPEND_SHARE - non_lqdt_res)
        budget_label_rub = max(0.0, cash_avail - non_lqdt_res)
    else:
        non_lqdt_res = float(ctx.get("non_lqdt_fund_reserve_rub") or 0.0) if lqdt_excess_net == 0 else float(ctx.get("target_fund_reserve_rub") or 0.0)
        # Если в bull есть непродаваемый хвост LQDT 1000..4999 ₽, не уменьшаем резерв под EQMX на непродаваемый LQDT
        fund_reserve = float(ctx.get("gross_non_lqdt_fund_reserve_rub") if (lqdt_excess_net == 0 and rebal.get("target_lqdt_rub", 0) == 0 and "gross_non_lqdt_fund_reserve_rub" in ctx) else (ctx.get("target_fund_reserve_rub") or 0.0))
        if tax_hold_cash > 0:
            amount = max(0.0, min(amount, cash_avail * SPEND_SHARE))
        if fund_reserve > 0:
            amount = max(0.0, amount - fund_reserve)
    result["fund_reserve_rub"] = round(fund_reserve, 2)
    result["lqdt_excess_net_rub"] = round(lqdt_excess_net, 2)
    if fund_reserve > 0 and amount < MIN_POSITION_RUB:
        log(f"[bond_picker] свободные рубли зарезервированы под целевые фонды ({_money(fund_reserve)} ₽) — подбор облигаций пропущен")
        return {**result, "status": "fund_reserve", "amount_rub": round(amount, 2)}
    lqdt_only = amount_override is None and cash_avail < MIN_POSITION_RUB and lqdt_funding >= MIN_POSITION_RUB
    scout_callable = (scout_fn or functools.partial(default_scout, log=log)) if scout else None
    fin = assemble(
        sel, amount, ctx, scout_callable, log=log,
        min_spread_over_fund_pp=(LQDT_DEPLOY_MIN_SPREAD_PP if lqdt_only else 0.0),
        today=today,
    )
    if lqdt_only and not fin["picks"]:
        # Источник только LQDT, и ни одна бумага не дала нужного преимущества над фондом:
        # показываем 1–2 лучшие справочно, без продажи LQDT и без сообщения в Telegram.
        sh_fin = _assemble_showcase(
            sel, ctx, scout_callable, log=log,
            account_type=(account.get("account_type") or "broker"),
            allow_long_ofz=(float((ctx.get("bucket_gaps") or {}).get("long_ofz") or 0.0) >= MIN_POSITION_RUB),
        )
        sh_picks = sh_fin.get("picks") or []
        if sh_picks:
            result["showcase"] = sh_picks
            if dry:
                return {**result, "status": "showcase"}
            if portfolio_changed(prep):
                return {**result, "status": "portfolio_changed"}
            sh_run_id = uuid.uuid4().hex[:12]
            sh_mmf = sh_fin.get("fund_rate")
            sh_rows = []
            for p in sh_picks:
                room_v = p.get("room_rub")
                ceil_rub = (
                    round(min(float(room_v), float(ctx.get("per_bond_cap", float("inf")))), 2)
                    if room_v is not None and math.isfinite(float(room_v)) else p["cost_rub"]
                )
                sh_rows.append({
                    "run_id": sh_run_id, "kind": "showcase", "isin": p.get("isin"), "secid": p["secid"],
                    "name": p.get("name"), "emitter_id": p.get("emitter_id"), "quantity": p["quantity"],
                    "price_limit": p["price_limit"], "cost_rub": p["cost_rub"],
                    "yield_pct": p.get("net_yield", p["shown_yield"]), "premium_pp": p.get("premium"),
                    "rating": p.get("rating"), "mmf_rate": sh_mmf, "free_rub": money["free_rub"], "text": "",
                    "details": {
                        "exchange_yield": p["yield_pct"], "gross_yield": p["shown_yield"], "accrued": p.get("accrued"),
                        "avg_value_rub": p.get("avg_value_rub"), "rating_details": p.get("rating_details"),
                        "share_after": p.get("share_after"), "held_same": p.get("held_same"), "held_rub": p.get("held_rub"),
                        "horizon_date": p.get("horizon_date"), "has_put": p.get("has_put"), "kind": p["kind"],
                **({"is_floater": True} if p.get("is_floater") else {}),
                        "report_date": money["report_date"], "group": p.get("group"),
                        "showcase": True, "ceiling_rub": ceil_rub,
                        "intrinsic_score": round(p["intrinsic_score"], 2) if p.get("intrinsic_score") is not None else None,
                        "rank_yield": round(p["rank_yield"], 2) if p.get("rank_yield") is not None else None,
                        "rank_factors": list(p.get("rank_factors") or []),
                    },
                })
            db.save_bond_picks(sh_rows)
            db.set_state(STATE_DUAL_MARKET_WAIT, None)
            return {**result, "status": "showcase"}
    picks_cost = sum(float(p.get("cost_rub") or 0.0) for p in fin["picks"])
    raw_non_lqdt_used = float(ctx.get("gross_non_lqdt_fund_reserve_rub") or 0.0) if amount_override is None else 0.0
    lqdt_used_rub = (
        min(lqdt_funding, max(0.0, round(picks_cost + raw_non_lqdt_used - cash_avail, 2)))
        if (amount_override is None and lqdt_funding >= MIN_POSITION_RUB and fin["picks"]) else 0.0
    )
    funding_note = None
    if lqdt_used_rub >= 1_000.0:
        if cash_avail >= 1_000.0:
            funding_note = f"Источник: кэш ≈{_money(cash_avail)} ₽ + лишний LQDT ≈{_money(lqdt_used_rub)} ₽"
        else:
            funding_note = f"Источник: лишний LQDT ≈{_money(lqdt_used_rub)} ₽ (сверх резерва)"
    result["lqdt_used_rub"] = round(lqdt_used_rub, 2)
    result["funding_note"] = funding_note
    missing_fund = fin.get("fund_rate_unavailable") and not fin["picks"]
    fmt_basis = {**decision, "report_date": money["report_date"], **({"budget_label_rub": budget_label_rub} if budget_label_rub is not None else {})}
    text = FUND_RATE_UNAVAILABLE if missing_fund else format_text(fmt_basis, fin["picks"], amount)
    result.update(status="ok", select=sel, final=fin, text=text, amount_rub=amount)
    if fin["picks"]:
        cap_total = amount if (amount_override is not None or decision.get("basis") != "report") else (
            cash_avail + (lqdt_funding if lqdt_excess_net >= MIN_POSITION_RUB else 0.0)
        )
        eff_fund = 0.0 if (amount_override is not None or decision.get("basis") != "report") else (
            raw_non_lqdt_used if lqdt_excess_net >= MIN_POSITION_RUB else (
                float(ctx.get("non_lqdt_fund_reserve_rub") or 0.0) if reserve_from_cash > 0 else fund_reserve
            )
        )
        err = _check_budget_picks(
            fin["picks"], max_bond_rub=amount, max_total_rub=cap_total, fund_spent_rub=eff_fund,
            account_id=account.get("account_id"),
        )
        if err:
            log(f"[bond_picker] budget check failed: {err}")
            if not dry:
                if portfolio_changed(prep):
                    return {**result, "status": "portfolio_changed"}
                _abort_budget_check(
                    today,
                    [account.get("account_id") or db.DEFAULT_ACCOUNT_ID],
                    "Подбор облигаций отложен: не пройдена проверка бюджета.",
                )
            return {**result, "status": "budget_check_failed", "budget_errors": [err]}
    if dry:
        return result
    if portfolio_changed(prep):
        return {**result, "status": "portfolio_changed"}
    if missing_fund:
        db.set_state(STATE_SITE_NOTE, {"date": today.isoformat(), "text": FUND_RATE_UNAVAILABLE})
        return {**result, "status": "no_fund_rate"}
    if not fin["picks"] and any("не ответила" in s_["scout"] or "лимит" in s_["scout"] for s_ in fin["scouted"]):
        log("[bond_picker] ничего не выбрано из-за сбоя или лимита разведки — «подходящих нет» не пишем")
        return {**result, "status": "scout_failed"}

    run_id = uuid.uuid4().hex[:12]
    mmf = fin.get("fund_rate")
    rows = [{"run_id": run_id, "kind": "pick", "isin": p.get("isin"), "secid": p["secid"], "name": p.get("name"),
             "emitter_id": p.get("emitter_id"), "quantity": p["quantity"], "price_limit": p["price_limit"],
             "cost_rub": p["cost_rub"], "yield_pct": p.get("net_yield", p["shown_yield"]), "premium_pp": p.get("premium"),
             "rating": p.get("rating"), "mmf_rate": mmf, "free_rub": money["free_rub"], "text": text,
             "details": {"exchange_yield": p["yield_pct"], "gross_yield": p["shown_yield"], "accrued": p.get("accrued"), "avg_value_rub": p.get("avg_value_rub"),
                         "rating_details": p.get("rating_details"), "share_after": p.get("share_after"),
                         "held_same": p.get("held_same"), "held_rub": p.get("held_rub"),
                         "horizon_date": p.get("horizon_date"), "has_put": p.get("has_put"), "kind": p["kind"],
                **({"is_floater": True} if p.get("is_floater") else {}),
                         "report_date": money["report_date"], "group": p.get("group"),
                         **({"funding_note": funding_note} if (idx == 0 and funding_note) else {}),
                         "intrinsic_score": round(p["intrinsic_score"], 2) if p.get("intrinsic_score") is not None else None,
                         "rank_yield": round(p["rank_yield"], 2) if p.get("rank_yield") is not None else None,
                         "rank_factors": list(p.get("rank_factors") or []),
                         **({"fx_unit": p.get("fx_unit"), "fx_rate": p.get("fx_rate"), "face_rub": p.get("face_rub"),
                             "sovereign": bool(p.get("sovereign")), "insurance": True, "facevalue": p.get("face_value"),
                             "fx_rate_source": p.get("fx_rate_source"), "fx_rate_date": p.get("fx_rate_date")} if p["kind"] == "fx" else {})}}
            for idx, p in enumerate(fin["picks"])]
    if not rows:
        rows = [{"run_id": run_id, "kind": "none", "mmf_rate": mmf, "free_rub": money["free_rub"], "text": text}]
    db.save_bond_picks(rows)
    db.set_state(STATE_DUAL_MARKET_WAIT, None)
    db.set_state(STATE_SITE_NOTE, None)
    try:
        import pit_store
        board_rows = prep.get("board_rows") or []
        if board_rows:
            tracked = {str(p.get("secid") or p.get("isin") or "").upper() for p in portfolio if p.get("sec_type") in ("bond", "eurobond")}
            tracked.update(str(p.get("secid") or "").upper() for p in fin["picks"] if p.get("secid"))
            quote_rows = [r for r in board_rows if str(r.get("SECID") or "").upper() in tracked]
            if quote_rows:
                pit_store.snapshot_quotes(quote_rows, context="pick", as_of=today.isoformat())
        for p in fin["picks"]:
            pit_store.log_decision(
                "bond_pick_shown",
                subject_isin=p.get("isin"),
                subject_secid=p.get("secid"),
                subject_name=p.get("name"),
                rule_version="priority_v2",
                agent_action="pick",
                bid_price=p.get("bid"),
                ask_price=p.get("offer"),
                ref_price=p.get("price_limit"),
                quantity=p.get("quantity"),
                details={"run_id": run_id, "rating": p.get("rating"),
                         "net_yield": p.get("net_yield", p.get("shown_yield")),
                         "intrinsic_score": p.get("intrinsic_score")},
            )
    except Exception as exc:  # noqa: BLE001
        log(f"[pit_store] pick log skipped: {exc}")
    if fin["picks"] and amount_override is None:
        try:
            import portfolio_advisor
            aid = account.get("account_id") or db.DEFAULT_ACCOUNT_ID
            atype = account.get("account_type") or "broker"
            picks = [{**p, "account_id": aid, "account_type": atype} for p in fin["picks"]]
            reports = {aid: money.get("report_date")}
            portfolio_advisor.log_batch(picks, {**ctx, "funding": {aid: lqdt_used_rub}}, mmf, today, reports, run_id)
        except Exception as exc:
            log(f"[portfolio_advisor] расчёт пропущен: {exc}")
    if send_tg:
        if fin["picks"] and not send_day:
            # на сайте уже есть, в Telegram — в день покупок (11-го/26-го) или при первом удачном прогоне после него
            db.set_state(STATE_PENDING_TG, {"date": today.isoformat(), "due": next_buy_day(today).isoformat()})
            log("[bond_picker] подбор готов, в Telegram уйдёт в день покупок (11-го/26-го)")
        elif fin["picks"] and db.get_state(STATE_TG_SENT) == today.isoformat():
            log("[bond_picker] в Telegram сегодня уже поставлено — второй раз не ставим")
        elif fin["picks"]:
            from tg_notifier import send_telegram_text
            if signal_guard.allow(fin["picks"]) and send_telegram_text(text):  # сначала отправка: сбой не должен оставить «отправлено» без сообщения
                db.set_state(STATE_TG_SENT, today.isoformat())
                db.set_state(STATE_PENDING_TG, None)
                try:  # «Облигации недели» в тот же день не шлём: один блок про облигации (аудит 13.11, п. 7)
                    import bond_swap
                    bond_swap.mark_sent_today(today)
                except Exception as exc:  # noqa: BLE001
                    log(f"[bond_picker] не удалось отметить «Облигации недели»: {exc}")
        else:
            log(f"[bond_picker] {text} (в Telegram не шлём)")
        db.set_state(STATE_LAST, {"date": today.isoformat(), "report_date": money["report_date"],
                                  "payments": sorted({f"{f.get('isin')}|{f.get('pay_date')}" for f in money["counted"]}
                                                     | set((last or {}).get("payments") or [])
                                                     | ({decision["payment_key"]} if decision.get("payment_key") else set()))[-200:]})
    db.set_state(STATE_LOW, None)
    if fin["picks"] and not db.get_state(STATE_FIRST_LIVE):
        db.set_state(STATE_FIRST_LIVE, today.isoformat())
    return result


def fresh_fx_rates(today: date, log: Callable[[str], None] = print) -> tuple[dict[str, float], dict[str, dict[str, Any]]]:
    """Курсы для подбора: не старше прошлого торгового дня (консилиум 18.11, п.9), иначе валюты в подборе нет.
    ({валюта: курс}, {валюта: {rate, source, date}}). Стоимость позиций портфеля считается и по более старому курсу — с пометкой."""
    import moex_client
    rates: dict[str, float] = {}
    infos: dict[str, dict[str, Any]] = {}
    prev_day = cu.previous_trading_day(today).isoformat()
    for cur in sorted(FX_UNITS):
        try:
            rate = moex_client.fx_rate(cur)
            info = moex_client.fx_rate_info(cur)
        except Exception as exc:  # noqa: BLE001
            log(f"[bond_picker] курс {cur}: {exc}")
            continue
        if not (rate and info):
            continue
        if info["date"] < prev_day:
            log(f"[bond_picker] курс {cur} устарел ({info['source']}, от {info['date']}) — валютные в {cur} не предлагаю")
            continue
        rates[cur] = rate
        infos[cur] = info
    return rates, infos


def waiting_for_universe() -> bool:
    """Чистая установка до первого ночного запуска. Ошибку или потерю кэша не маскируем."""
    if not (enabled() or os.getenv("BOND_SWAP_ENABLED", "").strip() == "1"):
        return False
    if db.get_state(STATE_UNIVERSE) is not None:
        return False
    runs = db.get_state("task_runs") or {}
    if "bond_picker_nightly" in runs or db.get_state("task_ok:bond_picker_nightly"):
        return False
    import bond_swap
    if db.get_state(bond_swap.STATE_VIEW):
        return False
    with db.get_conn() as conn:
        return not any(conn.execute(sql).fetchone() for sql in (
            "SELECT 1 FROM bond_universe LIMIT 1", "SELECT 1 FROM bond_picks LIMIT 1",
            "SELECT 1 FROM task_log WHERE task='bond_picker_nightly' LIMIT 1",
        ))


def prepare(today: date, portfolio: list[dict[str, Any]], account: dict[str, Any],
            value_fn: Callable[[dict[str, Any]], float], *, dry: bool = False, ignore_trading_hours: bool = False,
            site_note: bool = True, free_rub: float | None = None, log: Callable[[str], None] = print,
            apply_mutes: bool = True) -> dict[str, Any]:
    """Общая часть подбора (и «пришли деньги», и «Облигации недели»): свежесть списка кандидатов, рейтинги,
    живая доска, торги идут, эмитенты портфеля известны → контекст и шаг Б. {'status': 'ok', 'ctx', 'sel',
    'board_rows', 'universe'} или {'status': причина}."""
    from moex_client import fetch_board

    universe_state = db.get_state(STATE_UNIVERSE) or {}
    out: dict[str, Any] = {"universe": universe_state}
    day = _d(universe_state.get("date")) if isinstance(universe_state, dict) else None
    if not day or universe_state.get("invalid") or not 0 <= (today - day).days <= UNIVERSE_MAX_AGE_DAYS:
        log("[bond_picker] список кандидатов устарел — подбор не выдаём")
        return {**out, "status": "no_universe"}
    if universe_state.get("ratings_coverage", 0) < RATINGS_COVERAGE_MIN:
        log(f"[bond_picker] рейтинги собраны для {universe_state.get('ratings_coverage', 0):.0%} (< 70%) — подбор не выдаём")
        return {**out, "status": "ratings_incomplete"}

    tqcb, tqob = fetch_board("TQCB"), fetch_board("TQOB")
    if len(tqcb) < MIN_BOARD_ROWS["TQCB"] or len(tqob) < MIN_BOARD_ROWS["TQOB"]:
        log(f"[bond_picker] доска неполная (TQCB {len(tqcb)}, TQOB {len(tqob)}) — подбор не выдаём")
        return {**out, "status": "board_incomplete"}
    board_rows = tqcb + tqob
    # Для плана переноса берём лоты из уже полученных досок. На сайте сети нет.
    if not dry and db.has_iis3():
        held = {str(p.get(k)).upper() for p in portfolio for k in ("isin", "secid") if p.get(k)}
        lots = {}
        for row in board_rows:
            size = _f(row.get("LOTSIZE"))
            if size and size >= 1 and float(size).is_integer():
                for key in ("ISIN", "SECID"):
                    code = str(row.get(key) or "").upper()
                    if code in held:
                        lots[code] = int(size)
        if lots:
            db.set_state("iis_signals:lots", {"day": today.isoformat(), "sizes": lots})
    if not _trading_now(board_rows) and not ignore_trading_hours:
        return {**out, "status": "not_trading_now"}
    unknown = portfolio_emitters_unknown(portfolio, log=log)
    if unknown:
        note = ("Подбор облигаций сегодня не сделан: данные портфеля неполные — не знаю эмитента у "
                + ", ".join(unknown[:3]) + (" и др." if len(unknown) > 3 else "") + ".")
        log(f"[bond_picker] {note}")
        if not dry and site_note:
            db.set_state(STATE_SITE_NOTE, {"date": today.isoformat(), "text": note})
        return {**out, "status": "portfolio_incomplete", "unknown": unknown}
    if not dry and site_note:
        db.set_state(STATE_SITE_NOTE, None)
    fx_rates: dict[str, float] = {}
    fx_info: dict[str, dict[str, Any]] = {}
    need = {r.get("FACEUNIT") for r in board_rows if is_fx_row(r)} | {
        str(p.get("faceunit") or "").upper() for p in portfolio if p.get("sec_type") in ("bond", "eurobond")}
    if need & FX_UNITS:   # без валютных бумаг на доске и в портфеле курсы не нужны (и сети не касаемся)
        fx_rates, fx_info = fresh_fx_rates(today, log)
    ctx = build_context(today, portfolio, account, value_fn, fx_rates, fx_info, free_rub=free_rub)
    incomplete = any(p.get("_unvalued") or _is_incomplete_valuation(p, p["value"]) for p in ctx["port"])
    if incomplete:
        note = "Для части портфеля нет рублёвой оценки. Обновите данные и пересчитайте подбор."
        log(f"[bond_picker] {note}")
        if not dry and site_note:
            db.set_state(STATE_SITE_NOTE, {"date": today.isoformat(), "text": note})
        return {**out, "status": "portfolio_incomplete"}
    ctx["drop_blocks"] = load_drop_blocks(today)
    try:
        from moex_client import get_index_change
        ctx["index_change_pct"] = get_index_change(CORP_INDEX)
    except Exception as exc:  # noqa: BLE001
        log(f"[bond_picker] изменение индекса {CORP_INDEX}: {exc}")
        ctx["index_change_pct"] = None
    universe = db.get_bond_universe()
    ctx["iis_coupon_lots"] = not apply_mutes and db.has_iis3()
    sel = select(board_rows, universe, ctx, log=log, apply_mutes=apply_mutes)
    if sel.get("new_drops") and not dry:
        add_drop_blocks(sel["new_drops"], today)   # переживает перезапуск; следующие запуски (в т.ч. «Облигации недели») уже видят
        try:
            import scout
            scout.run_drop_detective(sel["new_drops"], portfolio, today=today)
        except Exception as exc:  # noqa: BLE001
            log(f"[bond_picker] детектив просадки: {exc}")
    if sel.get("new_drops"):
        if not dry:
            ctx["tainted"] = default_risk.tainted_issuers(today)
        blocked = purchase_blocker(today, sel["new_drops"], tainted=ctx.get("tainted"),
                                   issuer_data=ctx.get("issuer_data"))
        sel = restrict_selection(sel, blocked)
    # Сайт прячет покупку выпуска, который уже в списке продаж. Не предлагаем её, иначе сумма
    # уходит в невидимую строку и не закрывается другой бумагой.
    from bond_swap import site_purchase_blocker
    sel = restrict_selection(sel, site_purchase_blocker(today))
    return {**out, "status": "ok", "ctx": ctx, "sel": sel, "board_rows": board_rows,
            "rotation_universe": universe}


def default_scout(c: dict[str, Any], log: Callable[[str], None] = print) -> dict[str, Any] | None:
    """Разведка новичка (раздел 4): название эмитента из кэша или с биржи, затем scout.check_issuer (кэш 7 дней)."""
    import scout as scout_mod
    from moex_client import get_emitter_title
    title = db.get_emitter_title(c["secid"])
    if not title:
        try:
            title = get_emitter_title(c["secid"])
            if title:
                db.set_emitter_title(c["secid"], title)
        except Exception as exc:  # noqa: BLE001
            log(f"[bond_picker] эмитент {c['secid']}: {exc}")
    return scout_mod.check_issuer(title or c.get("name") or c["secid"])


def nightly() -> dict[str, Any] | None:
    """Ночная задача шага А (под выключателем подбора или выключателем «Облигаций недели»).
    Сбой не глушим: иначе задача в task_log выглядит успешной, а список молча остаётся старым."""
    if not enabled() and os.getenv("BOND_SWAP_ENABLED", "").strip() != "1":
        return None
    return build_universe()


def portfolio_emitters_unknown(portfolio: list[dict[str, Any]], log: Callable[[str], None] = print) -> list[str]:
    """Облигации портфеля, у которых эмитент неизвестен (нет EMITTER_ID) даже после запроса карточки сейчас.
    Без эмитента нельзя посчитать лимит 5% (его доля была бы 0 — ошибка в опасную сторону; консилиум 13.11, Astra 7)."""
    excluded = db.get_held_bonds()

    def missing() -> list[dict[str, Any]]:
        known = db.get_emitter_ids()
        return [p for p in portfolio if p.get("sec_type") in ("bond", "eurobond") and not fees.is_ofz(p)
                and (p.get("isin") or "").upper() not in excluded
                and not known.get((p.get("isin") or "").upper()) and not known.get((p.get("secid") or "").upper())
                and (not p.get("isin") or not db.is_defaulted_bond(p["isin"]))]

    todo = missing()
    if todo:
        cached = db.get_bond_cards()
        for p in todo:  # кэш карточки без EMITTER_ID не помогает — спрашиваем биржу заново
            key = p.get("secid") or p.get("isin")
            if key in cached and not cached[key].get("emitter_id"):
                with db.get_conn() as conn:
                    conn.execute("DELETE FROM bond_cards WHERE secid = ?", (key,))
        ensure_cards([((p.get("secid") or p.get("isin")), p.get("isin")) for p in todo if p.get("secid") or p.get("isin")], log=log)
    return [p.get("name") or p.get("isin") or "?" for p in missing()]


def site_view(now: datetime | None = None, *,
              blocked: Callable[..., bool] | None = None) -> dict[str, Any] | None:
    """Карточка на сайте: последний единый подбор за 7 дней (pick + справочные showcase + none)."""
    today = today_msk(now)
    note = db.get_state(STATE_SITE_NOTE)
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(days=REPEAT_DAYS)).isoformat()
    picks = db.get_bond_picks(since=since, kinds=("pick", "showcase", "none"))
    if note and note.get("date") == today.isoformat():
        run_id = picks[-1]["run_id"] if picks else None
        marked = [p for p in picks if p["run_id"] == run_id and p["kind"] == "pick"
                  and p["status"] != "shown" and not db.archived_instrument(p)]
        return {"created_at": note["date"], "text": note["text"], "free_rub": None, "items": marked, "none": True}
    has_iis = db.has_iis3()
    market_wait = _active_dual_market_wait(today) if has_iis else None
    low, last = db.get_state(STATE_LOW) or {}, db.get_state(STATE_LAST) or {}
    low_report = low.get("report_date")
    if not picks:
        if market_wait:
            return {"created_at": market_wait, "text": DUAL_MARKET_WAIT_TEXT, "free_rub": None,
                    "items": [], "none": True}
        if low_report and low.get("date"):
            try:
                low_age = (today - date.fromisoformat(str(low["date"])[:10])).days
            except ValueError:
                low_age = 999
            if 0 <= low_age <= REPEAT_DAYS and (not last.get("report_date") or str(low_report) > str(last["report_date"])):
                free_rub = low.get("free_rub")
                low_note = (f"По отчёту от {_ddmm(low_report)} свободно около {_money(max(free_rub or 0, 0))} ₽ — "
                            f"меньше {_money(MIN_FREE_RUB)} ₽, новых покупок не предлагаю.")
                return {"created_at": low["date"], "text": "", "free_rub": free_rub,
                        "items": [], "none": False, "low_note": low_note}
        return None
    run_id = picks[-1]["run_id"]
    rows = [p for p in picks if p["run_id"] == run_id]
    if blocked is None:
        from bond_swap import site_purchase_blocker
        blocked = site_purchase_blocker(today)
    mutes = db.get_bond_mutes(today.isoformat())
    mutes_by_acc = db.get_bond_mutes_by_account(today.isoformat())

    def _is_muted_row(r: dict[str, Any]) -> bool:
        isin_u = str(r.get("isin") or "").upper()
        if not isin_u:
            return False
        aid = r.get("account_id") or (r.get("details") or {}).get("account_id")
        if aid and has_iis:
            return (str(aid), isin_u) in mutes_by_acc
        return isin_u in mutes

    market_wait = _active_dual_market_wait(today, rows[0]["created_at"]) if has_iis else None
    history = None
    if has_iis and rows[0]["kind"] == "none" and not (rows[0].get("details") or {}).get("market_checked"):
        # Старые пустые выдачи не различали отсутствие стакана и отсутствие кандидатов.
        previous = [r for r in picks if r["run_id"] != run_id]
        if previous:
            rows_for_history = [r for r in previous if r["run_id"] == previous[-1]["run_id"]]
            history = _previous_coupon_orientation(rows_for_history, now, blocked, _is_muted_row)
    elif market_wait:
        history = _previous_coupon_orientation(rows, now, blocked, _is_muted_row)

    items = [] if market_wait else [
        r for r in rows
        if r["kind"] in ("pick", "showcase")
        and not db.archived_instrument(r)
        and (r["status"] != "shown" or (not blocked(r) and not _is_muted_row(r)))
    ]
    free_rub, low_note = rows[0]["free_rub"], None
    if not market_wait and low_report and (not last.get("report_date") or str(low_report) > str(last["report_date"])):
        # свежий отчёт показал мало денег уже после этого списка: «показанные» pick — не предложение,
        # а справочные showcase (лучшие 1–2 бумаги) и уже купленные строки остаются на экране
        items = [r for r in items if r["status"] != "shown" or r["kind"] == "showcase"]
        free_rub = low.get("free_rub")
        low_note = (f"По отчёту от {_ddmm(low_report)} свободно около {_money(max(free_rub or 0, 0))} ₽ — "
                    f"меньше {_money(MIN_FREE_RUB)} ₽, новых покупок не предлагаю.")
    funding_note = next(
        ((r.get("details") or {}).get("funding_note") for r in rows
         if r["kind"] == "pick" and (r.get("details") or {}).get("funding_note")),
        None,
    )
    dual_summary = None
    if has_iis:
        ds = db.get_state(STATE_DUAL_SUMMARY) or {}
        try:
            ds_age = (today - date.fromisoformat(str(ds.get("date"))[:10])).days
        except ValueError:
            ds_age = -1
        if 0 <= ds_age <= REPEAT_DAYS:
            dual_summary = ds.get("accounts")
    try:
        fns_warning = (default_risk.tainted_issuers(today) or {}).get("fns_warning")
    except Exception:  # noqa: BLE001
        fns_warning = None
    return {"created_at": rows[0]["created_at"], "text": DUAL_MARKET_WAIT_TEXT if market_wait else rows[0]["text"],
            "free_rub": None if market_wait else free_rub,
            "items": items, "none": bool(market_wait or rows[0]["kind"] == "none"), "low_note": low_note,
            "previous_coupon_orientation": history,
            "funding_note": funding_note, "dual_summary": dual_summary, "fns_warning": fns_warning}


def _active_dual_market_wait(today: date, latest_pick_at: str | None = None) -> str | None:
    """Действующая пауза двухсчётного подбора без двустороннего стакана: не дольше REPEAT_DAYS и до более свежего подбора."""
    raw = db.get_state(STATE_DUAL_MARKET_WAIT)
    if not raw:
        return None
    if isinstance(raw, dict):
        wait_date_s = str(raw.get("date") or "")[:10]
        wait_at = str(raw.get("at") or "") or None
    else:
        wait_date_s = str(raw)[:10]
        wait_at = str(raw) if "T" in str(raw) else None
    wait_date = _d(wait_date_s)
    if wait_date is None or not (0 <= (today - wait_date).days <= REPEAT_DAYS):
        return None
    if latest_pick_at:
        if wait_at and latest_pick_at > wait_at:
            return None
        if not wait_at and _msk_day(latest_pick_at) > wait_date_s:
            return None
    return wait_date_s


def _previous_coupon_orientation(
    rows: list[dict[str, Any]], now: datetime, blocked: Callable[..., bool],
    muted: Callable[[dict[str, Any]], bool],
) -> dict[str, Any] | None:
    """Только имя и дата последнего справочного ориентира ИИС-3 по этому же отчёту."""
    accounts = db.get_accounts(account_type="iis3")
    if len(accounts) != 1:
        return None
    account, = accounts
    aid = account["account_id"]
    upload = _last_upload_stamp(aid)
    since = (now - timedelta(days=COUPON_HISTORY_DAYS)).isoformat()
    for row in rows:
        details = row.get("details") or {}
        created = row["created_at"]
        if (row["kind"] != "showcase" or row["status"] != "shown" or row["account_id"] != aid
                or not row["name"] or not since <= created <= now.isoformat()
                or not account.get("report_date") or details.get("report_date") != account["report_date"]
                or (upload and upload > created)
                or (details.get("kind") == "ofz" and not details.get("is_floater"))
                or db.archived_instrument(row) or muted(row) or blocked(row)):
            continue
        return {key: row[key] for key in ("account_id", "isin", "secid", "name")} | {
            "date_label": _ddmm(_msk_day(created)),
        }
    return None


def blocked_line(now: datetime | None = None) -> str | None:
    """Строка под списком «Куда вложить»: «Не предлагаю до ДД.ММ: …» (по датам окончания). Нет блокировок — None."""
    blocked = drop_blocked_view(today_msk(now))
    if not blocked:
        return None
    by_until: dict[str, list[str]] = {}
    for b in blocked:
        by_until.setdefault(b["until"], []).append(b["text"])
    return " · ".join(f"Не предлагаю до {u}: " + "; ".join(t) for u, t in by_until.items())


def _in_report(pick: dict[str, Any], report_date: str) -> bool:
    """Покупка уже сверена с этим (или более новым) отчётом — значит, сидит в его остатках и деньгах."""
    checked = (pick.get("details") or {}).get("checked_report")
    return bool(checked and checked >= report_date[:10])


def _last_upload_stamp(account_id: str | None = None) -> str | None:
    """Когда портфель последний раз перезаписан отчётом ВТБ (UTC) — по счёту, если он известен.
    None — отчёты ещё не загружались."""
    keys = [f"portfolio_generation:{account_id}"] if account_id else []
    keys.append("portfolio_generation")
    with db.get_conn() as conn:
        for key in keys:
            row = conn.execute("SELECT updated_at FROM agent_state WHERE key = ?", (key,)).fetchone()
            if row and row[0]:
                return row[0]
    return None


def pick_face_rub(details: dict[str, Any] | None) -> float:
    """Номинал одной бумаги в рублях на день подбора: 1000 ₽ у рублёвых; у валютных — номинал в валюте × курс БЕЗ запаса:
    запас FX_RATE_PAD нужен только чтобы не купить лишнего, потраченными деньгами он не считается (консилиум 18.11, п.9)."""
    d = details or {}
    if d.get("facevalue") and d.get("fx_rate"):
        return float(d["facevalue"]) * float(d["fx_rate"])
    return float(d.get("face_rub") or 1000.0)


def bought_since_report(report_date: str | None, *, account_id: str | None = None) -> float:
    """Сколько рублей ушло на «Купил» в подборе и ещё не видно в загруженном отчёте.
    Нажатие добавляет бумагу в портфель, а деньги остаются из отчёта — поэтому их вычитаем. Но только пока портфель
    не перезаписан отчётом: после загрузки и бумаги, и деньги взяты из отчёта, нажатия до неё вычитать нельзя
    (отчёт за 13.11 уже содержит покупки 13.11 — иначе они вычитаются дважды)."""
    if not report_date:
        return 0.0
    generations: dict[str | None, int] = {}
    uploads: dict[str | None, str | None] = {}
    total = 0.0
    picks_bought = db.get_bond_picks(statuses=("bought",), account_id=account_id)
    for p in picks_bought:
        if _in_report(p, report_date):
            continue
        pick_account = p.get("account_id") or account_id
        generation = p["details"].get("added_generation")
        if generation is not None:
            if p["details"].get("added_account") != pick_account:
                continue
            if pick_account not in generations:
                generations[pick_account] = db.get_account_portfolio_generation(pick_account)
            if generation != generations[pick_account]:
                continue
        else:
            if pick_account not in uploads:
                uploads[pick_account] = _last_upload_stamp(pick_account)
            uploaded = uploads[pick_account]
            tapped = str(p.get("bought_at") or "").split("#")[0]
            if uploaded and tapped:
                try:
                    after_upload = datetime.fromisoformat(tapped) > datetime.fromisoformat(uploaded)
                except (ValueError, TypeError):
                    after_upload = tapped > uploaded
                if not after_upload:
                    continue
            elif _msk_day(p.get("bought_at")) < report_date[:10]:
                continue
        unit = (p.get("bought_price") or 0) * pick_face_rub(p["details"]) / 100 + (p["details"].get("accrued") or 0)
        fee_rate = fees.side_fee_pct(fees.is_ofz({**p, **(p.get("details") or {})})) / 100.0
        total += (p.get("bought_qty") or 0) * unit * (1 + fee_rate)
    return total
