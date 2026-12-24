"""Контур обучения агента.

Каждая идея — это прогноз, записанный до результата: тип сигнала, направление, срок
в торговых днях и индекс, с которым её сравнивают. Когда срок выходит, идея оценивается
один раз по дневным закрытиям MOEX: результат бумаги минус результат индекса минус издержки.
Из таких оценок (живых и исторических) складывается статистика сигналов.
"""
from __future__ import annotations

import json
import re
import time
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from datetime import time as dtime
from typing import Any, Callable

import calendar_utils as cu
import db
import fees
import market_history as mh
from moex_client import get_key_rate, get_security_info

# ---------------------------------------------------------------------------
# Пороги сигналов. Одни и те же значения используются при живой генерации идей
# (agent_brain) и при проверке на истории (backtest), иначе статистика будет не про те сигналы.
# ---------------------------------------------------------------------------

SPIKE_PCT = 4.0                 # акция 1-го эшелона выросла за день → шорт
DIP_PCT = -3.5                  # акция 1-го эшелона упала за день → покупка на отскок
OFZ_MIN_YIELD = 11.0            # ОФЗ с доходностью не ниже → покупка
ANOMALY_MOVE_PCT = 3.0          # аномальное движение за день…
ANOMALY_VS_INDEX_PCT = 2.5      # …и настолько сильнее/слабее индекса
PORTFOLIO_STOCK_MOVE_PCT = 5.0  # сильное дневное движение акции из портфеля
BOND_DROP_PCT = -2.0            # дневное падение облигации
STRESS_PRICE_MAX = 80.0         # облигация ниже 80% номинала…
STRESS_YTM_MIN = 26.0           # …с доходностью выше 26% — кредитный стресс
DEFAULT_PRICE_MIN = 25.0        # ниже — уже случившийся дефолт, сигналы не даём
TOP_LIQUID_STOCKS = 15          # «топ ликвидных» акций по обороту дня
BIG_MOVE_PCT = 7.0              # очень резкое движение акции за день
MOMENTUM_LOOKBACK = 126         # импульс: рост за ~полгода…
MOMENTUM_SKIP = 21              # …без последнего месяца (он часто откатывается)
MOMENTUM_TOP = 5                # сколько лидеров покупаем
YIELD_JUMP_PP = 3.0             # доходность облигации выросла на столько п.п.…
YIELD_JUMP_DAYS = 5             # …за столько торговых дней
YIELD_JUMP_FROM_MAX = 30.0      # и до этого была «здоровой» (ниже 30%)

# ---------------------------------------------------------------------------
# Издержки: без них почти любой краткосрочный сигнал выглядит лучше, чем есть.
# ---------------------------------------------------------------------------

# Журнал сигналов считается с запасом: 0,4% за круг «купил и продал» — число из прежнего тарифа (0,2% × 2), оно ЗАФИКСИРОВАНО
# литералом и не следует за fees.SIDE_FEE_PCT: db._migrate_idea_cost_pct один раз привела 123 идеи к 0,4%, и смена цифры
# смешала бы издержки внутри статистики. Тариф живых советов — fees.SIDE_FEE_PCT (с 19.11.2026: 0,1% за сторону).
COMMISSION_PCT = 0.4
SHORT_BORROW_ANNUAL_PCT = 20.0  # плата за перенос шорта (≈ ключевая ставка + маржа брокера)
NEUTRAL_BAND_PCT = 0.3          # |превышение| меньше — считаем «ничья»

# Пользователю показываем только сильные идеи нейросети; остальные агент проверяет тихо
LLM_MIN_CONFIDENCE = 0.65         # советы по портфелю: это ваши деньги, порог прежний
# 2026-11-09 (решение пользователя): идеи рынка — 0.60, готов рисковать малыми суммами (с пометкой «эксперимент»)
LLM_MARKET_MIN_CONFIDENCE = 0.60
SHORT_CONFIDENCE_EXTRA = 0.01  # шорт показываем при уверенности на 1 п.п. выше порога


def min_confidence(idea: dict[str, Any]) -> float:
    """Порог уверенности для идеи. Шорт рискованнее покупки, поэтому к нему требования выше."""
    is_short = "ШОРТ" in (idea.get("action") or "").upper()
    base = LLM_MARKET_MIN_CONFIDENCE if idea.get("signal_type") == "llm_market" else LLM_MIN_CONFIDENCE
    return round(base + (SHORT_CONFIDENCE_EXTRA if is_short else 0), 4)


# Журнал прогнозов ведётся с этого дня. Проверка на истории берёт события только ДО него,
# иначе одно и то же движение считалось бы дважды: и в истории, и вживую (аудит 2026-11-11)
LIVE_SINCE = "2026-10-27"


def market_ideas_proven() -> bool:
    """Идеи нейросети по рынку показываем, только когда её живые результаты это заслужили
    (решение пользователя после аудита 2026-11-11). До тех пор она учится тихо: раз в день в журнал."""
    return signal_status("llm_market") == STATUS_WORKS


def portfolio_advice_proven() -> bool:
    """Советы нейросети по портфелю (llm_portfolio) показываем и шлём в Telegram, только когда живые итоги
    доказали пользу (решение пользователя 2026-11-19). До тех пор — тихая проверка, итог считается."""
    return signal_status("llm_portfolio") == STATUS_WORKS


def is_confident(idea: dict[str, Any]) -> bool:
    """Нейросеть уверена в идее не меньше порога (для шорта порог выше)."""
    try:
        return float(idea.get("probability")) >= min_confidence(idea)
    except (TypeError, ValueError):
        return False


@dataclass(frozen=True)
class Signal:
    key: str
    title: str
    direction: int          # +1 покупка, -1 продажа/шорт, 0 — берётся из текста идеи
    horizon_days: int       # срок в торговых днях
    benchmark: str          # IMOEX для акций, RGBITR (индекс ОФЗ) для облигаций
    short: bool = False     # шорт: платим за перенос позиции
    backtest: bool = False  # проверяется на истории MOEX
    tradeable: bool = True  # торговая идея (а не информационное предупреждение)
    cost_pct: float | None = None  # издержки за круг, если не обычная комиссия (спред, проскальзывание)
    borrow_annual_pct: float | None = None  # свой перенос шорта в % годовых, если не общий SHORT_BORROW_ANNUAL_PCT


SIGNALS: dict[str, Signal] = {s.key: s for s in (
    Signal("stock_spike_short", f"Акция 1-го эшелона выросла ≥{SPIKE_PCT:g}% за день → шорт", -1, 10, "IMOEX", short=True, backtest=True),
    Signal("stock_dip_buy", f"Акция 1-го эшелона упала ≥{abs(DIP_PCT):g}% за день → покупка на отскок", 1, 20, "IMOEX", backtest=True),
    Signal("ofz_yield_buy", f"Ликвидная ОФЗ с доходностью ≥{OFZ_MIN_YIELD:g}% → покупка", 1, 60, "RGBITR"),
    Signal("anomaly_up_short", f"Рост ≥{ANOMALY_MOVE_PCT:g}% сильнее индекса → откат за 2 дня", -1, 2, "IMOEX", short=True, backtest=True),
    Signal("anomaly_down_buy", f"Падение ≥{ANOMALY_MOVE_PCT:g}% сильнее индекса → отскок за 2 дня", 1, 2, "IMOEX", backtest=True),
    Signal("geo_sector_short", "Сектор под давлением по геосрезу → шорт", -1, 5, "IMOEX", short=True),
    Signal("geo_sector_buy", "Сектор в выигрыше по геосрезу → покупка", 1, 5, "IMOEX"),
    Signal("geo_ofz_buy", "ОФЗ как защита при эскалации", 1, 60, "RGBITR"),
    Signal("stock_peak", f"Акция портфеля выросла ≥{PORTFOLIO_STOCK_MOVE_PCT:g}% за день → продать на пике", -1, 10, "IMOEX", backtest=True),
    Signal("stock_drop_watch", f"Акция портфеля упала ≥{PORTFOLIO_STOCK_MOVE_PCT:g}% за день → наблюдать, не докупать", 1, 10, "IMOEX", backtest=True),
    # Гипотеза «продолжит падать» закрыта 19.11.2026 (docs/results/bond-daily-drop-results.md): ни продолжения, ни отскока,
    # после издержек минус. Тип остаётся для карточки-справки по своей бумаге и старых записей в базе, прогноза нет
    Signal("bond_daily_drop", "Облигация портфеля резко упала за день (справка, прогноза нет)", 0, 0, "RGBITR", tradeable=False),
    # Защитные признаки №9 и №5 (24.11.2026, docs/results/c14-thresholds-2026-11.md): 97% ложных тревог,
    # поэтому работают только как тихий карандаш (tainted + детектив просадки), без карточки «продать».
    Signal("bond_radar_9", "Премия к ОФЗ выросла ≥+3 п.п. за 20 торг. дней при спокойном рынке (тихий радар)", -1, 20, "RGBITR", tradeable=False),
    Signal("bond_radar_5", "Флоатер ниже 97% при спокойном рынке флоатеров (тихий радар)", -1, 20, "RGBITR", tradeable=False),
    Signal("offer_below_98", "Цена <98% за ≤30 дн. до пут-оферты (признак №13, тихая запись)", -1, 20, "RGBITR", tradeable=False),
    Signal("bond_credit_stress", f"Облигация ниже {STRESS_PRICE_MAX:g}% с доходностью >{STRESS_YTM_MIN:g}% → присмотреться (тихо проверяем «продать»)", -1, 20, "RGBITR", backtest=True),
    Signal("bond_offer", "Скоро оферта", 0, 0, "RGBITR", tradeable=False),
    # Тревога разведки (Perplexity) — тоже прогноз: бумага эмитента в ближайший месяц хуже индекса ОФЗ.
    # Так можно измерить, по делу ли предупреждает поисковая нейросеть
    Signal("rating_downgrade", "Рейтинг бумаги портфеля снизили (ночная проверка рейтингов)", 0, 0, "RGBITR", tradeable=False),
    Signal("rating_revoked", "Рейтинг бумаги портфеля отозван (ночная проверка рейтингов)", 0, 0, "RGBITR", tradeable=False),
    Signal("issuer_news", "Тревога разведки об эмитенте → бумага хуже индекса ОФЗ", -1, 20, "RGBITR"),
    # Идеи из исследований — пока только проверка на истории (вживую агент их не генерирует)
    Signal("big_up_short", f"Акция выросла ≥{BIG_MOVE_PCT:g}% за день → откат за неделю", -1, 5, "IMOEX", short=True, backtest=True),
    Signal("big_down_buy", f"Акция упала ≥{BIG_MOVE_PCT:g}% за день → отскок за неделю", 1, 5, "IMOEX", backtest=True),
    Signal("momentum_buy", f"Лидеры роста за полгода (топ-{MOMENTUM_TOP} индекса) → покупка на месяц", 1, 21, "IMOEX", backtest=True),
    Signal("bond_yield_jump", f"Доходность облигации выросла на ≥{YIELD_JUMP_PP:g} п.п. за неделю (тихое наблюдение)", -1, 20, "RGBITR", backtest=True),
    # Для ОФЗ после решения ЦБ сравнение не с индексом ОФЗ (это и есть сам инструмент), а с деньгами под ключевую ставку
    Signal("ofz_after_cut", "ОФЗ после снижения ключевой ставки → рост дальше", 1, 10, "CASH", backtest=True),
    Signal("ofz_after_hike", "ОФЗ после повышения ключевой ставки → падение дальше", -1, 10, "CASH", backtest=True),
    # Правило из исследования на истории (div_rally.py): 2019–2026 +1,6% за сделку против MCFTR после 0,5%
    # издержек, на 2014–2018 не подтвердилось. Пользователь решил торговать им малыми суммами — показываем всегда
    Signal("div_rally", "Дивидендное ралли: купить за 19 торг. дн. до последнего дня с дивидендом, продать до гэпа",
           1, 19, "IMOEX", cost_pct=0.5),
    # Тихая проверка (09.11.2026): после отсечки акции с крупным дивидендом отстают от рынка почти всё
    # в первые 5 дней (research/gap_recovery_probe.py: 2019–2023 −2%, 2024–2026 −1,1% за 20 дн.). Срок и порог
    # выбраны уже после взгляда на все годы — поэтому только журнал на новых данных, пользователю не показываем
    Signal("div_gap_short", "После отсечки с дивидендом ≥5% → шорт на 5 дней", -1, 5, "IMOEX", short=True,
           cost_pct=0.4, borrow_annual_pct=13.0),  # издержки круга 0,4% (прежний тариф 0,2% ×2), перенос 13% годовых
    # Пересмотр индекса Мосбиржи (imoex_rebalance.py, docs/results/imoex-rebalance-results.md): включение +3…4% к MCFTR
    # от конца окна публикации до E−1, t 2,57 < 2,8 — не подтверждено; исключение — шорт до E+5, событий мало.
    # Пользователь 09.11.2026 решил торговать обоими малой суммой. Срок у каждой сделки свой (horizon_days идеи)
    Signal("imoex_inclusion", "Включение в индекс Мосбиржи: купить в конце окна публикации, продать накануне вступления",
           1, 9, "IMOEX", cost_pct=0.5),
    Signal("imoex_exclusion_short", "Исключение из индекса Мосбиржи: шорт до 5-го дня после вступления",
           -1, 15, "IMOEX", short=True, cost_pct=0.5),
    # Тезис недели (weekly_thesis.py, docs/protocols/weekly-thesis.md): раз в неделю 0–3 идеи на 20 или 60 торговых
    # дней. Пользователь 11–12.11.2026 решил видеть их без доказанной пользы, суммой 10 тыс. ₽ — показываем всегда
    Signal("weekly_thesis", "Тезис недели: медленный сдвиг на 1–3 месяца (эксперимент)", 0, 60, "", cost_pct=0.5),
    # Идеи недельного обзора V4 Pro (weekly_review.py): тихая проверка до набора статистики «работает»
    Signal("weekly_review_idea", "Идея недельного обзора (тихая проверка)", 0, 20, ""),
    Signal("broker_idea", "Идея топ-инвестдомов (тихая проверка)", 1, 60, "MCFTR"),
    Signal("llm_market", "Идея LLM по рынку", 0, 10, ""),
    Signal("llm_portfolio", "Совет LLM по портфелю", 0, 10, ""),
    # Разбор портфеля сильной моделью: только тихая проверка. Задание отключено 2026-11-08, оцениваются уже записанные идеи
    Signal("llm_portfolio_pro", "Совет Pro по портфелю (раз в неделю, тихо; задание отключено, оцениваются уже записанные идеи)", 0, 10, ""),
    # Стратегическая идея из недельного взгляда на мир: только тихая проверка, срок 20–60 дней. Задание отключено 2026-11-09
    Signal("llm_outlook", "Стратегическая идея по картине мира (раз в неделю, тихо; задание отключено, оцениваются уже записанные идеи)", 0, 60, ""),
)}


def is_first_echelon(name: str | None) -> bool:
    name_up = (name or "").upper()
    return any(token in name_up for token in _FIRST_ECHELON_TOKENS)


_FIRST_ECHELON_TOKENS = {
    "СБЕР", "ГАЗПРОМ", "ЛУКОЙЛ", "РОСНЕФТ", "НОВАТЭК", "ЯНДЕКС", "ТАТНЕФТ",
    "ВТБ", "ПОЛЮС", "НЛМК", "СЕВЕРСТАЛ", "МАГНИТ", "МТС", "МЕГАФОН", "АФК",
    "АЭРОФЛОТ", "РЖД", "НОРНИК", "НОРНИКЕЛ", "АЛРОСА", "ММК", "ФСК", "ИНТЕР РАО",
    "ГМК", "САМОЛЕТ",
}


def direction_from_action(action: str | None) -> int:
    """Направление идеи по тексту действия: +1 рост, -1 падение, 0 — информационная."""
    a = (action or "").upper()
    if any(t in a for t in ("ШОРТ", "ПРОДАТЬ", "ЗАМЕНИТЬ", "СОКРАТИТЬ", "ПИКЕ", "СНИЗИТЬ")):
        return -1
    if any(t in a for t in ("КУПИТЬ", "УСРЕДН", "НАРАСТИТЬ")):
        return 1
    return 0


def parse_horizon_days(horizon: Any) -> int:
    """Переводит горизонт идеи в торговые дни: число, «1–2 недели», «3–6 мес.», «немедленно»."""
    if isinstance(horizon, (int, float)) and horizon > 0:
        return int(horizon)
    text = str(horizon or "").lower().strip()
    if text.isdigit() and int(text) > 0:
        return int(text)
    numbers = [int(n) for n in re.findall(r"\d+", text)]
    top = max(numbers) if numbers else 1
    if "мес" in text:
        return 21 * top
    if "недел" in text:
        return 5 * top
    if "дн" in text or "день" in text:
        return top
    if "немедлен" in text:
        return 5
    return 10


# ---------------------------------------------------------------------------
# Рыночный режим: снимок условий в момент прогноза (для анализа «где сигнал работает»)
# ---------------------------------------------------------------------------

_REGIME_CACHE: dict[str, Any] = {"at": 0.0, "value": None}


def regime_snapshot() -> dict[str, Any]:
    """Ключевая ставка ЦБ и положение IMOEX относительно средней за 50 дней. Кэш на час."""
    if _REGIME_CACHE["value"] is not None and time.time() - _REGIME_CACHE["at"] < 3600:
        return _REGIME_CACHE["value"]
    snapshot: dict[str, Any] = {"key_rate": None, "imoex_trend": None}
    try:
        snapshot["key_rate"] = get_key_rate()
    except Exception as exc:  # noqa: BLE001
        print(f"[learning] key rate failed: {exc}")
    try:
        bars = mh.get_series("IMOEX", "index", start=mh.days_ago(120))
        closes = [b["close"] for b in bars if b["trade_date"] <= mh.last_closed_day()]
        if len(closes) >= 50:
            sma50 = sum(closes[-50:]) / 50
            snapshot["imoex_trend"] = "выше средней 50 дн." if closes[-1] >= sma50 else "ниже средней 50 дн."
    except Exception as exc:  # noqa: BLE001
        print(f"[learning] IMOEX trend failed: {exc}")
    _REGIME_CACHE.update(at=time.time(), value=snapshot)
    return snapshot


# ---------------------------------------------------------------------------
# Журнал прогнозов: что записываем вместе с идеей
# ---------------------------------------------------------------------------

LLM_HORIZONS = (5, 10, 20, 60)
MIN_BOND_HORIZON = 20  # за неделю облигация двигается меньше издержек — такой прогноз ничего не проверяет
MIN_OUTLOOK_HORIZON = 20  # стратегическая идея по картине мира не бывает короче месяца


def llm_horizon(days: int, sec_type: str | None) -> int:
    """Срок идеи нейросети — ближайший из разрешённых, чтобы результаты складывались в сравнимые группы."""
    horizon = min(LLM_HORIZONS, key=lambda h: (abs(h - days), h))
    if sec_type in ("bond", "eurobond"):
        horizon = max(horizon, MIN_BOND_HORIZON)
    return horizon


EVAL_QUALITY_COMPLETE = "complete"
EVAL_QUALITY_MISSING_DIVS = "missing_dividends"
EVAL_QUALITY_UNKNOWN_CURRENCY = "unknown_currency"
DEGRADED_EVAL_QUALITIES = (EVAL_QUALITY_MISSING_DIVS, EVAL_QUALITY_UNKNOWN_CURRENCY)


def _bond_currency(item: dict[str, Any]) -> str | None:
    """Валюта номинала облигации без подстановки RUB по умолчанию."""
    for key in ("faceunit", "FACEUNIT", "currency"):
        raw = item.get(key)
        if raw is not None and str(raw).strip():
            return str(raw).strip().upper()
    regime = item.get("regime")
    if isinstance(regime, str) and regime.strip():
        try:
            regime = json.loads(regime)
        except (TypeError, ValueError):
            regime = None
    if isinstance(regime, dict):
        raw = regime.get("faceunit") or regime.get("FACEUNIT") or regime.get("currency")
        if raw is not None and str(raw).strip():
            return str(raw).strip().upper()
    return None


def _foreign_bond(item: dict[str, Any]) -> bool:
    if item.get("sec_type") not in ("bond", "eurobond"):
        return False
    currency = _bond_currency(item)
    if currency is None:
        return item.get("sec_type") == "eurobond"
    return currency not in ("RUB", "RUR", "SUR")


def _bond_currency_unknown(item: dict[str, Any]) -> bool:
    return item.get("sec_type") == "bond" and _bond_currency(item) is None


def _set_eval_quality(idea_id: int, quality: str) -> None:
    with db.get_conn() as conn:
        conn.execute("UPDATE sent_ideas SET eval_quality = ?, evaluated_at = datetime('now') WHERE id = ?", (quality, idea_id))
        conn.commit()


def is_complete_quality(quality: str | None) -> bool:
    return quality not in DEGRADED_EVAL_QUALITIES


def eval_qualities() -> dict[int, str | None]:
    try:
        with db.get_conn() as conn:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(sent_ideas)")}
            if "eval_quality" not in cols:
                return {}
            rows = conn.execute("SELECT id, eval_quality FROM sent_ideas WHERE evaluated_at IS NOT NULL").fetchall()
            return {int(row[0]): row[1] for row in rows}
    except Exception:  # noqa: BLE001
        return {}


def live_results_clean(
    results: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Разделяет живые оценки на полные и неполные (без дивидендов / неизвестная валюта номинала)."""
    rows = db.get_live_results() if results is None else results
    need_lookup = any("eval_quality" not in row and row.get("id") is not None for row in rows)
    qualities = eval_qualities() if need_lookup else {}
    clean: list[dict[str, Any]] = []
    degraded: list[dict[str, Any]] = []
    for row in rows:
        quality = row.get("eval_quality")
        if quality is None and "eval_quality" not in row and row.get("id") is not None:
            quality = qualities.get(int(row["id"]))
        enriched = {**row, "eval_quality": quality} if "eval_quality" not in row else row
        if is_complete_quality(quality):
            clean.append(enriched)
        else:
            degraded.append(enriched)
    return clean, degraded


def journal_fields(idea: dict[str, Any], *, market_snapshot: Callable[[], dict[str, Any]] | None = None) -> dict[str, Any]:
    """Поля журнала для идеи с заполненным idea['signal_type'].
    Идеи без типа сигнала, без направления или без цены входа в статистику не попадают."""
    signal = SIGNALS.get(idea.get("signal_type") or "")
    if not signal:
        return {"in_stats": 0}
    explicit_dir = idea.get("direction")
    direction = (
        int(explicit_dir)
        if signal.direction == 0 and explicit_dir in (1, -1) and not isinstance(explicit_dir, bool)
        else (signal.direction or direction_from_action(idea.get("action")))
    )
    # Нейросеть может написать срок словами («5 дней») — приводим к целому числу торговых дней
    # У простых сигналов срок фиксирован (как в проверке на истории), у идей нейросети — её собственный
    raw_horizon = idea.get("horizon_days")
    if signal.direction != 0 and signal.key not in CALENDAR_SIGNALS:
        horizon = signal.horizon_days
    elif raw_horizon:
        horizon = parse_horizon_days(raw_horizon)
    elif idea.get("horizon"):
        horizon = parse_horizon_days(idea.get("horizon"))
    else:
        horizon = signal.horizon_days
    horizon = min(max(int(horizon), 1), 130)
    if signal.direction == 0:
        horizon = llm_horizon(horizon, idea.get("sec_type"))
    if signal.key == "llm_outlook":
        horizon = max(horizon, MIN_OUTLOOK_HORIZON)
    benchmark = (
        str(idea["benchmark"]).strip()
        if idea.get("benchmark")
        else (signal.benchmark or ("RGBITR" if idea.get("sec_type") in ("bond", "eurobond") else "IMOEX"))
    )
    probability = idea.get("probability")
    try:
        probability = min(max(float(probability), 0.0), 1.0) if probability is not None else None
    except (TypeError, ValueError):
        probability = None
    base_in_stats = int(signal.tradeable and direction != 0 and horizon > 0
                        and bool(idea.get("entry_price")) and not _foreign_bond(idea))
    in_stats = (
        int(bool(idea["in_stats"]))
        if idea.get("in_stats") is not None and base_in_stats
        else base_in_stats
    )
    rule_rev = str(idea["rule_rev"]) if idea.get("rule_rev") is not None else current_rule_rev(signal.key)
    regime_val = None
    if in_stats:
        snap = dict((market_snapshot or regime_snapshot)() or {})
        if idea.get("sec_type") in ("bond", "eurobond"):
            bond_cur = _bond_currency(idea)
            if bond_cur:
                snap["faceunit"] = bond_cur
        regime_val = json.dumps(snap, ensure_ascii=False)
    return {
        "signal_type": signal.key,
        "direction": direction,
        "horizon_days": int(horizon),
        "benchmark": benchmark,
        "probability": probability,
        "regime": regime_val,
        "in_stats": in_stats,
        "llm_model": idea.get("llm_model"),
        "news_refs": idea.get("news_refs") if isinstance(idea.get("news_refs"), str) else None,
        # Версия правила на момент идеи. У идей до 18.11.2026 колонка пустая (NULL) — это наследие,
        # такие идеи считаются относящимися к текущей версии (current_rule_rev)
        "rule_rev": rule_rev,
    }


def calendar_journal(secid: str, signal_type: str, entry_price: float | None, horizon_days: int) -> dict[str, Any]:
    """Поля оценки календарного события. Сами события и доставка учитываются календарным модулем."""
    return journal_fields({"signal_type": signal_type, "entry_price": entry_price,
                           "horizon_days": horizon_days, "benchmark": "IMOEX", "sec_type": "stock"},
                          market_snapshot=db.get_latest_regime)


def save_idea(idea: dict[str, Any], source_type: str) -> int | None:
    """Сохраняет идею вместе с полями журнала и проставляет ей id.
    Если такой же прогноз по этой бумаге ещё ждёт проверки, второй раз его не считаем:
    тихую гипотезу не сохраняем вовсе, а карточку для пользователя — без учёта в статистике.
    Иначе одно и то же движение засчиталось бы несколько раз.
    Тревоги по облигации из списка «держу после дефолта» (кнопка «Оставить» по бумаге в дефолте) не сохраняем
    вовсе — кроме оферты: там нужно действие с датой. После «Оставить» по ещё платящей бумаге не повторяем
    только эту же тревогу."""
    if idea.get("signal_type") in ALWAYS_HIDDEN_SIGNALS and source_type != "shadow_hypothesis":
        source_type = "shadow_hypothesis"
    if source_type == "portfolio_alert" and idea.get("signal_type") != "bond_offer":
        key = (idea.get("isin") or idea.get("ticker_or_isin") or "").upper()
        if key and key in db.get_held_bonds():
            return None
        # «Оставить» по ещё платящей бумаге: не повторяем именно эту тревогу, но неплатёж и резкое
        # снижение рейтинга приходят всегда (консилиум 12.11)
        from tg_notifier import DEFAULT_MARK, SHARP_MARK
        reason = idea.get("reason") or ""
        if (key and f"{key}|{idea.get('signal_type')}".upper() in db.get_kept_alerts()
                and DEFAULT_MARK not in reason and SHARP_MARK not in reason):
            return None
    journal = journal_fields(idea)
    idea_id = db.save_idea(
        ticker_or_isin=idea.get("ticker_or_isin", ""),
        action=idea.get("action"),
        horizon=idea.get("horizon"),
        target=idea.get("target"),
        reason=idea.get("reason"),
        source_type=source_type,
        entry_price=idea.get("entry_price"),
        name=idea.get("name"),
        isin=idea.get("isin"),
        sec_type=idea.get("sec_type"),
        secid=idea.get("secid"),
        skip_open_duplicate=source_type == "shadow_hypothesis",
        **journal,
    )
    if idea_id is not None:
        idea["id"] = idea_id
    return idea_id


# ---------------------------------------------------------------------------
# Оценка: результат бумаги против индекса за срок идеи, за вычетом издержек
# ---------------------------------------------------------------------------

def short_borrow_annual_pct(signal_type: str | None) -> float:
    """Ставка переноса шорта (% годовых) для модели сигнала."""
    signal = SIGNALS.get(signal_type or "")
    if signal is not None and signal.borrow_annual_pct is not None:
        return float(signal.borrow_annual_pct)
    return SHORT_BORROW_ANNUAL_PCT


def trade_costs_pct(signal: Signal | None, horizon_days: int, direction: int) -> float:
    cost = signal.cost_pct if signal is not None and signal.cost_pct is not None else COMMISSION_PCT
    # Идея рынка или недельного обзора «шорт» от нейросети — это шорт: бумаги в портфеле нет, перенос оплачивается
    is_short = signal is not None and (signal.short or signal.key in ("llm_market", "weekly_review_idea"))
    if is_short and direction < 0:
        calendar_days = horizon_days * 7 / 5
        borrow = short_borrow_annual_pct(signal.key)
        cost += borrow * calendar_days / 365
    return cost


def excess_return_pct(direction: int, ret: float, bench_ret: float, costs_pct: float) -> float:
    """Превышение над индексом в процентах с учётом направления и издержек.
    ret и bench_ret — доли (0.05 = +5%)."""
    return direction * (ret - bench_ret) * 100 - costs_pct


def outcome_for(excess_pct: float) -> str:
    """Удача — строго больше полосы, неудача — строго меньше минус полосы, внутри (включая границу) — ничья
    (как `summarize`: аудит 18.11, С3)."""
    if excess_pct > NEUTRAL_BAND_PCT:
        return "win"
    if excess_pct < -NEUTRAL_BAND_PCT:
        return "loss"
    return "neutral"


MAIN_SESSION_CLOSE = dtime(18, 50)  # МСК: после закрытия основных торгов цена закрытия дня уже известна


def _entry_day(created_at: str) -> str:
    """Торговый день, по закрытию которого считается вход. Идея, появившаяся до открытия основных торгов,
    уже видела ночные новости, поэтому вчерашнее закрытие для неё недоступно: вход — закрытие этого же дня.
    Идея, появившаяся вечером (перезапуск, загрузка отчёта), уже знает закрытие дня: вход — следующий день."""
    created = datetime.fromisoformat(created_at)
    if created.tzinfo is None:  # SQLite datetime('now') хранит UTC без смещения
        created = created.replace(tzinfo=timezone.utc)
    created = created.astimezone(mh.MOSCOW_TZ)
    if created.weekday() < 5 and created.time() >= MAIN_SESSION_CLOSE:
        created += timedelta(days=1)
    if created.weekday() >= 5:
        # У биржи нет дневных итогов за выходные. Считать от пятницы нельзя: прогноз уже видел торги
        # выходных, и результат вышел бы лучше настоящего. Поэтому вход — по закрытию понедельника
        return (created.date() + timedelta(days=7 - created.weekday())).isoformat()
    return created.date().isoformat()


def _resolve_secid(idea: dict[str, Any]) -> str | None:
    if idea.get("secid"):
        return idea["secid"]
    info = get_security_info(idea.get("isin") or idea.get("ticker_or_isin") or "", exact_only=True)
    return info.get("secid") if info else None


def max_horizon_calendar_days(horizon_days: int) -> int:
    """Максимальный допустимый календарный разрыв между входом и выходом для горизонта."""
    return int(horizon_days) * 3 + 10


def check_eval_window(
    entry: dict[str, Any],
    exit_: dict[str, Any],
    bench: list[dict[str, Any]],
    horizon_days: int,
    *,
    entry_day: str | None = None,
) -> tuple[tuple[int, int] | None, str | None]:
    """Общие критерии полноты окна оценки для истории (backtest) и живого журнала (learning).
    Возвращает ((j0, j1), None) при успехе или (None, причина выбытия)."""
    if not entry.get("tr") or exit_.get("tr") is None:
        return None, "missing_security_tr"
    gap = (date.fromisoformat(exit_["trade_date"]) - date.fromisoformat(entry["trade_date"])).days
    if gap > max_horizon_calendar_days(horizon_days):
        return None, "calendar_gap"
    j0 = mh.bar_on_or_before(bench, entry["trade_date"])
    j1 = mh.bar_on_or_before(bench, exit_["trade_date"])
    if j0 is None or j1 is None:
        return None, "missing_benchmark"
    if bench[j0]["trade_date"] != entry["trade_date"] or bench[j1]["trade_date"] != exit_["trade_date"]:
        return None, "benchmark_date_mismatch"
    if not bench[j0].get("tr") or bench[j1].get("tr") is None:
        return None, "missing_benchmark_tr"
    # Индекс торговался раньше, хотя у бумаги за этот день пока нет цены.
    # Подставлять закрытие следующей сессии означало бы сдвинуть вход задним числом.
    if entry_day and j0 > 0 and bench[j0 - 1]["trade_date"] >= entry_day:
        return None, "entry_shifted"
    return (j0, j1), None


def _record_drop(drop_reasons: dict[str, int] | None, reason: str | None) -> None:
    if drop_reasons is not None and reason:
        drop_reasons[reason] = drop_reasons.get(reason, 0) + 1


def _resolve_bond_currency(idea: dict[str, Any], nominal: dict[str, str]) -> str | None:
    cur = _bond_currency(idea)
    if cur:
        return cur
    for raw in (idea.get("isin"), idea.get("secid"), idea.get("ticker_or_isin")):
        code = str(raw or "").strip().upper()
        if code and nominal.get(code):
            return str(nominal[code]).strip().upper()
    code = str(idea.get("isin") or idea.get("secid") or idea.get("ticker_or_isin") or "").strip()
    if code:
        try:
            info = get_security_info(code, exact_only=True) or {}
            info_cur = _bond_currency(info)
            if info_cur:
                return info_cur
        except Exception:  # noqa: BLE001
            pass
    return None


def evaluate_idea(
    idea: dict[str, Any],
    closed_day: str,
    bench_cache: dict[str, list[dict[str, Any]]],
    *,
    drop_reasons: dict[str, int] | None = None,
) -> dict[str, Any] | None:
    """Итог одной идеи или None, если срок ещё не вышел или данных пока нет."""
    if _foreign_bond(idea):
        _record_drop(drop_reasons, "foreign_bond")
        return None
    horizon = int(idea["horizon_days"])
    entry_day = _entry_day(idea["created_at"])
    # Торговых дней не больше, чем календарных: раньше срока не тратим запросы к MOEX
    if (datetime.fromisoformat(closed_day) - datetime.fromisoformat(entry_day)).days < horizon:
        _record_drop(drop_reasons, "not_matured")
        return None
    secid = _resolve_secid(idea)
    if not secid:
        _record_drop(drop_reasons, "no_secid")
        return None
    start = (datetime.fromisoformat(entry_day) - timedelta(days=20)).date().isoformat()

    kind = mh.kind_for(idea.get("sec_type"))
    bars = [b for b in mh.get_series(secid, kind, start) if b["trade_date"] <= closed_day]
    # Первый торговый день не раньше дня входа: в праздник биржа закрыта, а идея уже видела его новости
    i0 = next((i for i, b in enumerate(bars) if b["trade_date"] >= entry_day), None)
    if i0 is None or i0 + horizon >= len(bars):
        _record_drop(drop_reasons, "insufficient_bars")
        return None
    entry, exit_ = bars[i0], bars[i0 + horizon]
    eval_quality = EVAL_QUALITY_COMPLETE
    if kind == "share" and (not mh.dividends_loaded(secid) or mh.dividends_failed(secid)):
        # Сайт дивидендов не ответил: ждём до двух недель после срока, затем помечаем исход неполным
        # (в чистую выборку не попадает и пересчитывается, когда дивиденды загрузятся)
        if (datetime.fromisoformat(closed_day) - datetime.fromisoformat(exit_["trade_date"])).days < 14:
            _record_drop(drop_reasons, "dividends_pending")
            return None
        eval_quality = EVAL_QUALITY_MISSING_DIVS
        print(f"[learning] {secid}: дивиденды так и не загрузились — помечаю исход как неполный")
    elif _bond_currency_unknown(idea):
        eval_quality = EVAL_QUALITY_UNKNOWN_CURRENCY

    benchmark = idea.get("benchmark") or "IMOEX"
    if kind == "share":  # у акции учтены дивиденды — сравниваем с индексом полной доходности
        benchmark = mh.total_return_benchmark(benchmark)
    cached = bench_cache.get(benchmark)
    if not cached or cached[0]["trade_date"] > start:
        bench_cache[benchmark] = [
            b for b in mh.get_series(benchmark, "index", start) if b["trade_date"] <= closed_day
        ]
    bench = bench_cache[benchmark]
    idx_pair, reason = check_eval_window(entry, exit_, bench, horizon, entry_day=entry_day)
    if idx_pair is None:
        _record_drop(drop_reasons, reason)
        return None
    j0, j1 = idx_pair

    ret = exit_["tr"] / entry["tr"] - 1
    bench_ret = bench[j1]["tr"] / bench[j0]["tr"] - 1
    direction = int(idea["direction"])
    signal = SIGNALS.get(idea.get("signal_type") or "")
    costs = trade_costs_pct(signal, horizon, direction)
    excess = excess_return_pct(direction, ret, bench_ret, costs)
    return {
        "entry_date": entry["trade_date"],
        "eval_date": exit_["trade_date"],
        "eval_price": exit_["close"],
        "return_pct": round(ret * 100, 2),
        "bench_return_pct": round(bench_ret * 100, 2),
        "excess_pct": round(excess, 2),
        "outcome": outcome_for(excess),
        "cost_pct": round(costs, 4),   # издержки, с которыми посчитан результат (до 18.11.2026 вечером — 0,1% за круг)
        "eval_quality": eval_quality,
    }


def _recheck_degraded_evaluations(
    closed_day: str,
    bench_cache: dict[str, list[dict[str, Any]]],
    nominal: dict[str, str],
    drop_reasons: dict[str, int],
) -> int:
    """Досчитывает только ранее помеченные неполными исходы, когда появились дивиденды или валюта номинала."""
    with db.get_conn() as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(sent_ideas)")}
        if "eval_quality" not in cols:
            return 0
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM sent_ideas WHERE COALESCE(in_stats, 0) = 1 AND evaluated_at IS NOT NULL "
            "AND eval_quality IN (?, ?) ORDER BY id ASC",
            DEGRADED_EVAL_QUALITIES,
        ).fetchall()]
    upgraded = 0
    for idea in rows:
        quality = idea.get("eval_quality")
        try:
            if quality == EVAL_QUALITY_MISSING_DIVS:
                secid = _resolve_secid(idea)
                if not secid:
                    continue
                res = evaluate_idea(idea, closed_day, bench_cache, drop_reasons=drop_reasons)
                if not res or res.get("eval_quality") != EVAL_QUALITY_COMPLETE:
                    continue
                with db.get_conn() as conn:
                    conn.execute(
                        "UPDATE sent_ideas SET entry_date = ?, eval_date = ?, eval_price = ?, return_pct = ?, "
                        "bench_return_pct = ?, excess_pct = ?, outcome = ?, cost_pct = ?, eval_quality = ?, evaluated_at = datetime('now') WHERE id = ?",
                        (res["entry_date"], res["eval_date"], res["eval_price"], res["return_pct"],
                         res["bench_return_pct"], res["excess_pct"], res["outcome"], res["cost_pct"],
                         EVAL_QUALITY_COMPLETE, idea["id"]),
                    )
                    conn.commit()
                upgraded += 1
            elif quality == EVAL_QUALITY_UNKNOWN_CURRENCY:
                cur = _resolve_bond_currency(idea, nominal)
                if not cur:
                    continue
                if _foreign_bond({**idea, "faceunit": cur}):
                    db.exclude_from_stats(idea["id"])
                    _set_eval_quality(idea["id"], "excluded_foreign")
                    _record_drop(drop_reasons, "foreign_bond")
                else:
                    _set_eval_quality(idea["id"], EVAL_QUALITY_COMPLETE)
                    upgraded += 1
        except Exception as exc:  # noqa: BLE001
            print(f"[learning] recheck degraded idea {idea['id']} failed: {exc}")
    return upgraded


def evaluate_matured_ideas() -> dict[str, Any]:
    """Оценивает идеи журнала, у которых вышел срок. Неполные исходы помечаются и перепроверяются при появлении данных."""
    closed_day = mh.last_closed_day()
    bench_cache: dict[str, list[dict[str, Any]]] = {}
    drop_reasons: dict[str, int] = {}
    evaluated = waiting = failed = 0
    ideas = db.get_journal_ideas_to_evaluate()
    nominal: dict[str, str] = {}
    has_degraded_bonds = False
    with db.get_conn() as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(sent_ideas)")}
        if "eval_quality" in cols:
            has_degraded_bonds = conn.execute(
                "SELECT 1 FROM sent_ideas WHERE COALESCE(in_stats, 0) = 1 AND eval_quality = ? LIMIT 1",
                (EVAL_QUALITY_UNKNOWN_CURRENCY,),
            ).fetchone() is not None
    bonds = [i for i in ideas if i.get("sec_type") in ("bond", "eurobond")]
    if bonds or has_degraded_bonds:
        for row in db.get_bond_cards().values():
            card = row.get("card") or {}
            for code in (row.get("secid"), row.get("isin")):
                if code and card.get("FACEUNIT"):
                    nominal[code.upper()] = card["FACEUNIT"]
        for item in db.get_portfolio():
            for code in (item.get("secid"), item.get("isin")):
                if code and (item.get("faceunit") or code.upper() not in nominal):
                    cur = item.get("faceunit") or item.get("currency")
                    if cur:
                        nominal[code.upper()] = cur
    for idea in ideas:
        try:
            if idea.get("sec_type") in ("bond", "eurobond"):
                cur = _resolve_bond_currency(idea, nominal)
                if cur:
                    idea = {**idea, "faceunit": cur}
                if _foreign_bond(idea):
                    db.exclude_from_stats(idea["id"])
                    _record_drop(drop_reasons, "foreign_bond")
                    continue
            result = evaluate_idea(idea, closed_day, bench_cache, drop_reasons=drop_reasons)
        except Exception as exc:  # noqa: BLE001
            print(f"[learning] evaluate idea {idea['id']} failed: {exc}")
            failed += 1
            continue
        if result is None:
            # Бумагу так и не удалось оценить (сняли с торгов, нет сделок) — снимаем с учёта
            age_days = (datetime.fromisoformat(closed_day) - datetime.fromisoformat(_entry_day(idea["created_at"]))).days
            if age_days > int(idea["horizon_days"]) * 3 + 60:
                db.exclude_from_stats(idea["id"])
                _record_drop(drop_reasons, "expired_excluded")
                failed += 1
            else:
                waiting += 1
            continue
        if db.save_journal_evaluation(idea["id"], **result):
            evaluated += 1
        time.sleep(0.05)
    upgraded = _recheck_degraded_evaluations(closed_day, bench_cache, nominal, drop_reasons)
    return {"evaluated": evaluated, "waiting": waiting, "failed": failed, "upgraded": upgraded, "dropped": drop_reasons}


# ---------------------------------------------------------------------------
# Статистика сигналов и выводы из неё
# ---------------------------------------------------------------------------

STATUS_WORKS = "работает"
STATUS_NO_EDGE = "нет эффекта"
STATUS_FAILS = "не работает"
STATUS_TESTING = "проверяется"

MIN_SAMPLE = 30   # меньше случаев — вывод делать рано
# Насколько уверенно сигнал должен обыгрывать индекс, чтобы ему доверять. Сигналов больше двадцати,
# и при обычных 2,0 какой-нибудь из них прошёл бы порог случайно. 2,8 — это 5% на все сигналы сразу
T_WORKS = 2.8
T_FAILED_IN_TRAIN = 2.0  # насколько уверенно сигнал проигрывал в обучающем периоде
T_FAILS = -1.0    # насколько уверенно он проигрывает индексу, чтобы его отключить


def current_rule_rev(signal_type: str) -> str:
    """Текущая версия правила сигнала (knowledge.rule_rev). Неизвестный сигнал — пустая строка."""
    signal = SIGNALS.get(signal_type)
    if signal is None:
        return ""
    import knowledge  # поздний импорт: knowledge сам импортирует learning
    return knowledge.rule_rev(signal)


def summarize(excesses: list[float]) -> dict[str, Any]:
    """Удача — превышение больше нейтральной полосы, ничья — внутри полосы (|x| <= NEUTRAL_BAND_PCT).
    Среднее и разброс считаются по всем значениям, полоса на них не влияет."""
    n = len(excesses)
    if n == 0:
        return {"n": 0, "hits": 0, "ties": 0, "mean_excess": None, "std_excess": None}
    mean = sum(excesses) / n
    var = sum((x - mean) ** 2 for x in excesses) / (n - 1) if n > 1 else 0.0
    return {
        "n": n,
        "hits": sum(1 for x in excesses if x > NEUTRAL_BAND_PCT),
        "ties": sum(1 for x in excesses if abs(x) <= NEUTRAL_BAND_PCT),
        "mean_excess": round(mean, 4),
        "std_excess": round(var ** 0.5, 4),
    }


def _imoex_trading_days() -> list[str] | None:
    """Дни закрытий IMOEX по тем же правилам, что у оценок и проверки на истории."""
    try:
        days = [b["trade_date"] for b in mh.get_series("IMOEX", "index", start="0000-00-00", refresh=False)
                if b["trade_date"] <= mh.last_closed_day()]
    except Exception:  # noqa: BLE001
        return None
    return days or None


def cluster_cases(
    events: list[tuple],
    horizon_days: int,
    trading_days: list[str] | None = None,
    *,
    event_horizons: list[int | None] | None = None,
) -> list[float]:
    """Независимые случаи из зависимых (консилиум 18.11, пункт 1). events — (день входа, превышение, …).
    1) случаи одного дня входа усредняются в один;
    2) дни по возрастанию складываются в непересекающиеся блоки: блок открывает первый день, в него входят
       дни, отстоящие от него меньше чем на horizon_days торговых дней (или фактический горизонт дня входа при
       event_horizons); значение блока — среднее его дней.
    Случай без даты входа — отдельный блок. За границами кэша и без кэша расстояние приближено буднями.
    Одна функция и для истории, и для живой статистики."""
    return [value for _, value, _ in _case_blocks(events, horizon_days, trading_days, event_horizons=event_horizons)]


def _case_blocks(
    events: list[tuple],
    horizon_days: int,
    trading_days: list[str] | None,
    *,
    replay: bool = False,
    event_horizons: list[int | None] | None = None,
) -> list[tuple[str, float, str]]:
    """Первый вход, среднее дней блока, последняя известность исхода (при replay)."""
    default_horizon = max(int(horizon_days or 1), 1)
    per_day: dict[str, list[float]] = {}
    availability: dict[str, str] = {}
    day_horizon: dict[str, int] = {}
    out: list[tuple[str, float, str]] = []
    for idx, event in enumerate(events):
        entry, value = event[:2]
        available = event[2] if replay else ""
        if entry:
            per_day.setdefault(entry, []).append(value)
            if event_horizons is not None and idx < len(event_horizons) and event_horizons[idx]:
                h = max(int(event_horizons[idx]), 1)
                day_horizon[entry] = max(day_horizon.get(entry, 0), h)
            if replay:
                availability[entry] = max(availability.get(entry, ""), available)
        else:
            out.append(("", value, available))
    if trading_days is None:
        trading_days = _imoex_trading_days()

    def weekdays(first: str, day: str) -> int:
        d0 = datetime.fromisoformat(first)
        weeks, rest = divmod((datetime.fromisoformat(day) - d0).days, 7)
        return weeks * 5 + sum(1 for k in range(1, rest + 1) if (d0.weekday() + k) % 7 < 5)

    def distance(first: str, day: str) -> int:
        if not trading_days:
            return weekdays(first, day)
        # В доступном интервале используем бары, за его краями — приближение буднями.
        covered_first = max(first, trading_days[0])
        covered_last = min(day, trading_days[-1])
        if covered_first > covered_last:
            return weekdays(first, day)
        exact = bisect_right(trading_days, covered_last) - bisect_right(trading_days, covered_first)
        return weekdays(first, covered_first) + exact + weekdays(covered_last, day)

    block: list[float] = []
    first = last_available = ""
    block_horizon = default_horizon
    for day in sorted(per_day):
        value = sum(per_day[day]) / len(per_day[day])
        if block and distance(first, day) < block_horizon:
            block.append(value)
            last_available = max(last_available, availability.get(day, ""))
            continue
        if block:
            out.append((first, sum(block) / len(block), last_available))
        block, first, last_available = [value], day, availability.get(day, "")
        block_horizon = day_horizon.get(day, default_horizon)
    if block:
        out.append((first, sum(block) / len(block), last_available))
    return out


def pool(*parts: dict[str, Any] | None) -> dict[str, Any]:
    """Объединяет статистику нескольких выборок (например, проверка на истории + живые результаты)."""
    parts = tuple(p for p in parts if p and p.get("n"))
    n = sum(p["n"] for p in parts)
    if n == 0:
        return {"n": 0, "hits": 0, "ties": 0, "mean_excess": None, "std_excess": None}
    mean = sum(p["n"] * p["mean_excess"] for p in parts) / n
    sum_sq = sum((p["n"] - 1) * (p["std_excess"] or 0.0) ** 2 + p["n"] * p["mean_excess"] ** 2 for p in parts)
    var = (sum_sq - n * mean ** 2) / (n - 1) if n > 1 else 0.0
    return {
        "n": n,
        "hits": sum(p["hits"] for p in parts),
        "ties": sum(p.get("ties") or 0 for p in parts),
        "mean_excess": mean,
        "std_excess": max(var, 0.0) ** 0.5,
    }


def t_stat(s: dict[str, Any]) -> float:
    if not s.get("n") or s["n"] < 2 or not s.get("std_excess"):
        return 0.0
    return s["mean_excess"] / (s["std_excess"] / s["n"] ** 0.5)


def _stats_by_signal() -> dict[str, dict[str, dict[str, Any]]]:
    """Только строки текущей версии правила; старые версии остаются в базе для истории.
    Строка без версии (пусто) — наследие, считается текущей."""
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for row in db.get_signal_stats():
        rev = row.get("rule_rev")
        if rev and rev != current_rule_rev(row["signal_type"]):
            continue
        out.setdefault(row["signal_type"], {})[row["source"]] = row
    return out


def verdict(per_source: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Вывод по сигналу. Решают только данные вне обучающего периода: проверка на истории
    после 2024 года и живые результаты. Обучающий период лишь подтверждает направление."""
    train = per_source.get("backtest_train")
    oos = pool(per_source.get("backtest_test"), per_source.get("live"))
    t = t_stat(oos)
    # Сигнал уверенно проигрывал в обучающем периоде и не стал лучше потом — тоже «не работает»
    failed_in_train = bool(train and (train["mean_excess"] or 0) < 0 and t_stat(train) <= -T_FAILED_IN_TRAIN)
    if oos["n"] < MIN_SAMPLE:
        status = STATUS_TESTING
    elif oos["mean_excess"] > 0 and t >= T_WORKS and (not train or (train["mean_excess"] or 0) > 0):
        status = STATUS_WORKS
    elif oos["mean_excess"] < 0 and (t <= T_FAILS or failed_in_train):
        status = STATUS_FAILS
    else:
        status = STATUS_NO_EDGE
    return {"status": status, "oos": oos, "train": train, "live": per_source.get("live"), "t": round(t, 2)}


def signal_status(signal_type: str) -> str:
    return verdict(_stats_by_signal().get(signal_type, {}))["status"]


def plural(n: int, one: str, few: str, many: str) -> str:
    """Склонение по числу: 1 случай, 2 случая, 5 случаев."""
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def _fmt_sample(s: dict[str, Any] | None, label: str) -> str | None:
    if not s or not s.get("n"):
        return None
    hit_rate = s["hits"] / s["n"] * 100
    unit = "сл. (независимые блоки дней входа)"
    return f"{label}: {s['n']} {unit}, лучше индекса в {hit_rate:.0f}%, в среднем {s['mean_excess']:+.2f}%"


def evidence_text(signal_type: str) -> str:
    """Короткое обоснование для карточки: что сигнал показал вне обучающего периода."""
    signal = SIGNALS.get(signal_type)
    v = verdict(_stats_by_signal().get(signal_type, {}))
    oos = v["oos"]
    if not oos["n"]:
        return "📊 Сигнал пока проверяется — статистики нет."
    hit_rate = oos["hits"] / oos["n"] * 100
    horizon = f" за {signal.horizon_days} торг. дн." if signal and signal.horizon_days else ""
    return (
        f"📊 Проверка на MOEX: {oos['n']} {plural(oos['n'], 'случай', 'случая', 'случаев')}, лучше индекса в {hit_rate:.0f}%, "
        f"в среднем {oos['mean_excess']:+.2f}%{horizon} после издержек — {v['status']}."
    )


def knowledge_rows(signal_types: set[str] | tuple[str, ...] | list[str] | None = None) -> list[dict[str, Any]]:
    """Таблица «Чему научился агент»: по каждому сигналу история, живая проверка и вывод."""
    wanted = set(signal_types) if signal_types is not None else None
    by_signal = _stats_by_signal()
    last_ideas = {}
    try:
        with db.get_conn() as conn:
            for row in conn.execute("SELECT signal_type, MAX(created_at) FROM sent_ideas WHERE signal_type IS NOT NULL GROUP BY signal_type").fetchall():
                if row[0]:
                    last_ideas[row[0]] = row[1]
    except Exception:
        pass
    live_results, degraded_results = live_results_clean()
    trading_days = _imoex_trading_days() or []
    rows: list[dict[str, Any]] = []
    for key, signal in SIGNALS.items():
        if not signal.tradeable:
            continue
        if wanted is not None and key not in wanted:
            continue
        per_source = by_signal.get(key, {})
        v = verdict(per_source)
        cur_rev = current_rule_rev(key)
        br = breaker_status(
            key,
            live_results=live_results,
            stats_by_signal=by_signal,
            trading_days=trading_days,
        )
        live_hs = [
            int(r["horizon_days"]) for r in live_results
            if r.get("signal_type") == key and r.get("horizon_days")
            and (not r.get("rule_rev") or r.get("rule_rev") == cur_rev)
        ]
        incomplete_n = sum(
            1 for r in degraded_results
            if r.get("signal_type") == key and (not r.get("rule_rev") or r.get("rule_rev") == cur_rev)
        )
        dt = last_ideas.get(key)
        rows.append({
            "signal_type": key,
            "title": signal.title,
            "horizon_days": signal.horizon_days or None,
            "cluster_horizon_days": _live_horizon(key, live_hs) if (key in CALENDAR_SIGNALS or signal.direction == 0) else (signal.horizon_days or None),
            "live_horizons": sorted(set(live_hs)),
            "rule_rev": cur_rev,
            "borrow_annual_pct": short_borrow_annual_pct(key) if (signal.short or key in ("llm_market", "weekly_review_idea")) else None,
            "backtest": signal.backtest,
            "train": per_source.get("backtest_train"),
            "test": per_source.get("test") if "test" in per_source else per_source.get("backtest_test"),
            "live": per_source.get("live"),
            "incomplete_n": incomplete_n,
            "oos": v["oos"],
            "status": v["status"],
            "paused": br["paused"],
            "pause_reason": br["reason"],
            "last_idea_at": dt[:10] if dt else None,
        })
    order = {STATUS_WORKS: 0, STATUS_FAILS: 1, STATUS_NO_EDGE: 2, STATUS_TESTING: 3}
    rows.sort(key=lambda r: (order[r["status"]], -(r["oos"]["n"] or 0)))
    return rows


LLM_SIGNALS = ("llm_market", "llm_portfolio", "llm_portfolio_pro", "llm_outlook", "weekly_thesis", "weekly_review_idea")
# Порог 65% решает, что показать пользователю, только у этих двух: по ним и считаем честность вероятностей
SHOWN_LLM_SIGNALS = ("llm_market", "llm_portfolio")


def knowledge_for_prompt(own_signal: str) -> list[str]:
    """Статистика простых сигналов и отдельно — итог собственных прошлых идей модели этого типа.
    Идеи нейросети не идут в общий список со статусом «не работает»: модель прочла бы это как
    «не предлагай идей» и тихо перестала бы их давать."""
    rows = [
        r for r in knowledge_rows()
        if r["signal_type"] not in LLM_SIGNALS and (r["oos"]["n"] or (r["train"] and r["train"]["n"]))
    ]
    lines: list[str] = []
    for r in rows:
        parts = [
            _fmt_sample(r["train"], "история до 2024"),
            _fmt_sample(r["test"], "история с 2024"),
            _fmt_sample(r["live"], "вживую"),
        ]
        lines.append(f"- {r['title']}: " + "; ".join(p for p in parts if p) + f" → {r['status']}.")
    if not lines:
        lines.append("- Статистики пока нет: проверка сигналов на истории ещё не проводилась.")
    own = [r for r in live_results_clean()[0] if r["signal_type"] == own_signal]
    calib = llm_calibration((own_signal,))
    if own:
        mean = sum(r["excess_pct"] for r in own) / len(own)
        line = (
            f"- Твои прошлые идеи этого типа: оценено {len(own)}, в среднем {mean:+.2f}% к индексу после издержек"
        )
        if calib["n"]:
            line += (
                f"; средняя заявленная вероятность {calib['avg_probability']:.0%}, фактически сбылось "
                f"{calib['hit_rate']:.0%} (Brier {calib['brier']:.3f}; 0.250 — уровень монетки)"
            )
        lines.append(line + ". Учитывай это, когда ставишь вероятность.")
    return lines


def _live_horizon(signal_type: str, horizons: list[int]) -> int:
    """Горизонт для склейки случаев: у простых сигналов фиксированный, у календарных и идей нейросети — по факту."""
    signal = SIGNALS.get(signal_type)
    if signal is not None and signal.direction != 0 and signal.key not in CALENDAR_SIGNALS and signal.horizon_days:
        return signal.horizon_days
    hs = sorted(h for h in horizons if h)
    return int(hs[len(hs) // 2]) if hs else (signal.horizon_days if signal and signal.key in CALENDAR_SIGNALS and signal.horizon_days else 1)


def refresh_live_stats() -> int:
    """Пересчитывает живую статистику по всем полным оценённым идеям журнала.
    Случай — блок дней входа: идеи одного дня и дни внутри одного горизонта зависимы (один рынок, одни новости),
    см. cluster_cases (аудит 2026-11-11, консилиум 18.11). Группировка по (сигнал, версия правила)."""
    clean_results, _ = live_results_clean()
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in clean_results:
        rev = r.get("rule_rev") or current_rule_rev(r["signal_type"])  # NULL — наследие, текущая версия
        groups.setdefault((r["signal_type"], rev), []).append(r)
    trading_days = _imoex_trading_days()
    stats = []
    for (key, rev), rows in groups.items():
        horizon = _live_horizon(key, [int(r["horizon_days"]) for r in rows if r.get("horizon_days")])
        events = [(r["entry_date"] or "", r["excess_pct"]) for r in rows]
        event_horizons = (
            [int(r["horizon_days"]) if r.get("horizon_days") else None for r in rows]
            if key in CALENDAR_SIGNALS
            else None
        )
        d = sorted(e[0] for e in events if e[0])
        stats.append({
            "signal_type": key,
            "rule_rev": rev,
            **summarize(cluster_cases(events, horizon, trading_days, event_horizons=event_horizons)),
            "period_from": d[0] if d else None,
            "period_to": d[-1] if d else None,
        })
    import knowledge  # поздний импорт: knowledge импортирует learning
    db.replace_signal_stats("live", [{**s, "eval_method": knowledge.EVAL_METHOD} for s in stats])
    return len(stats)


def llm_calibration(signal_types: tuple[str, ...] = SHOWN_LLM_SIGNALS) -> dict[str, Any]:
    """Насколько вероятности LLM совпадают с фактом (Brier score: 0 — идеально, 0.25 — монетка).
    По умолчанию — только идеи, которые порог уверенности показывает пользователю: тихие разборы Pro
    и стратегические идеи на 60 дней — другие модели и сроки, они смазали бы пересмотр порога."""
    rows = [
        r for r in live_results_clean()[0]
        if r["probability"] is not None and r["signal_type"] in signal_types
    ]
    n = len(rows)
    if not n:
        return {"n": 0, "brier": None, "avg_probability": None, "hit_rate": None, "buckets": []}
    hits = [1.0 if r["excess_pct"] > 0 else 0.0 for r in rows]
    probs = [r["probability"] for r in rows]
    buckets = []
    for lo, hi in ((0.0, 0.5), (0.5, 0.6), (0.6, 0.7), (0.7, 0.8), (0.8, 1.01)):
        idx = [i for i, p in enumerate(probs) if lo <= p < hi]
        if idx:
            buckets.append({
                "range": f"{lo:.0%}–{min(hi, 1.0):.0%}",
                "n": len(idx),
                "avg_probability": sum(probs[i] for i in idx) / len(idx),
                "hit_rate": sum(hits[i] for i in idx) / len(idx),
            })
    return {
        "n": n,
        "brier": sum((p - h) ** 2 for p, h in zip(probs, hits)) / n,
        "avg_probability": sum(probs) / n,
        "hit_rate": sum(hits) / n,
        "buckets": buckets,
    }


def run_learning_cycle() -> dict[str, Any]:
    """Оценить созревшие идеи и обновить живую статистику сигналов."""
    result = evaluate_matured_ideas()
    result["live_signals"] = refresh_live_stats()
    return result


def journal_summary() -> dict[str, Any]:
    """Сводка живой проверки для дашборда."""
    clean, degraded = live_results_clean()
    results = clean + degraded
    shown = [r["excess_pct"] for r in clean if r["source_type"] != "shadow_hypothesis"]
    rows = knowledge_rows()
    return {
        "all": summarize([r["excess_pct"] for r in results]),
        "complete": summarize([r["excess_pct"] for r in clean]),
        "incomplete_n": len(degraded),
        "shown": summarize(shown),
        "pending": db.count_open_journal(),
        "signals_works": sum(1 for r in rows if r["status"] == STATUS_WORKS),
        "signals_fails": sum(1 for r in rows if r["status"] in (STATUS_FAILS, STATUS_NO_EDGE)),
        "signals_total": len(rows),
    }


# ---------------------------------------------------------------------------
# Тихий режим: что показывать пользователю, а что проверять без него
# ---------------------------------------------------------------------------

# Защитные тревоги по портфелю показываем всегда: риск дефолта и оферта — это деньги
PROTECTIVE_SIGNALS = {"bond_credit_stress", "bond_offer", "issuer_news", "bond_exchange_flag", "rating_downgrade", "rating_revoked"}  # + отметка биржи (13.11)
# Правила, которые пользователь сознательно включил, хотя живой статистики по ним ещё нет
ALWAYS_SHOWN_SIGNALS = {"div_rally", "imoex_inclusion", "imoex_exclusion_short", "weekly_thesis"}
# Сигналы, которые всегда работают только в режиме тихого наблюдения (в карточки «продать» не выходят)
ALWAYS_HIDDEN_SIGNALS = {"bond_yield_jump", "bond_radar_9", "bond_radar_5", "offer_below_98", "weekly_review_idea", "broker_idea"}
ALWAYS_HIDDEN = ALWAYS_HIDDEN_SIGNALS

# Единый рубильник (этап C2): защитные сигналы не выключаются; редкие календарные
# восстанавливаются по скользящему окну (живые + хвост проверки из signal_stats).
BREAKER_EXEMPT_SIGNALS = PROTECTIVE_SIGNALS | {"offer_below_98"}
CALENDAR_SIGNALS = {"div_rally", "imoex_inclusion", "imoex_exclusion_short"}
BREAKER_MIN_LIVE = 8
BREAKER_STREAK = 4
BREAKER_SUM_WINDOW = 8
BREAKER_SUM_MAX = -8.0
BREAKER_CALENDAR_WINDOW = 20
BREAKER_CALENDAR_MIN_AFTER = 3
BREAKER_REENABLE_LIVE = 15
BREAKER_REENABLE_T = 2.0


def _trip_reason(cases: list[float]) -> str | None:
    if len(cases) < BREAKER_MIN_LIVE:
        return None
    if all(x < 0 for x in cases[-BREAKER_STREAK:]):
        return f"{BREAKER_STREAK} подряд хуже индекса"
    last_sum = sum(cases[-BREAKER_SUM_WINDOW:])
    if last_sum <= BREAKER_SUM_MAX:
        return f"сумма {BREAKER_SUM_WINDOW} случаев {last_sum:+.1f}% ≤ {BREAKER_SUM_MAX:g}%"
    return None


def _has_recovery_edge(s: dict[str, Any]) -> bool:
    if not s.get("n") or s["n"] < 2 or not (s.get("mean_excess") is not None and s["mean_excess"] > 0):
        return False
    return t_stat(s) >= BREAKER_REENABLE_T


def _calendar_can_reenable(prefix: list[float], bt_test: dict[str, Any] | None) -> bool:
    if _trip_reason(prefix) is not None:
        return False
    live_tail = prefix[-BREAKER_CALENDAR_WINDOW:]
    parts: list[dict[str, Any]] = []
    need_bt = BREAKER_CALENDAR_WINDOW - len(live_tail)
    if need_bt > 0 and bt_test and bt_test.get("n") and bt_test.get("mean_excess") is not None:
        k_bt = min(need_bt, int(bt_test["n"]))
        parts.append({
            "n": k_bt,
            "hits": 0,
            "ties": 0,
            "mean_excess": float(bt_test["mean_excess"]),
            "std_excess": float(bt_test.get("std_excess") or 0.0),
        })
    parts.append(summarize(live_tail))
    return _has_recovery_edge(pool(*parts))


def _case_iso_day(value: Any) -> str:
    try:
        return date.fromisoformat(str(value)[:10]).isoformat()
    except ValueError:
        return ""


def _available_day(row: dict[str, Any]) -> str:
    eval_day = _case_iso_day(row.get("eval_date"))
    try:
        stamp = datetime.fromisoformat(str(row.get("evaluated_at")))
    except ValueError:
        return eval_day
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return max(eval_day, stamp.astimezone(cu.MSK).date().isoformat())


def _breaker_replay(
    signal_type: str, rows: list[dict[str, Any]], trading_days: list[str],
    bt_test: dict[str, Any] | None,
) -> tuple[str | None, int, str | None]:
    by_day: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_day.setdefault(_available_day(row), []).append(row)

    def blocks(known: list[tuple[dict[str, Any], str]], days: list[str]) -> list[tuple[str, float, str]]:
        horizon = _live_horizon(signal_type, [int(r["horizon_days"]) for r, _ in known if r.get("horizon_days")])
        events = [(_case_iso_day(r.get("entry_date")), float(r["excess_pct"]), day) for r, day in known]
        event_horizons = (
            [int(r["horizon_days"]) if r.get("horizon_days") else None for r, _ in known]
            if signal_type in CALENDAR_SIGNALS
            else None
        )
        return _case_blocks(events, horizon, days, replay=True, event_horizons=event_horizons)

    legacy = by_day.pop("", [])
    if not by_day:
        # Старые результаты без даты не доказывают, что появлялись после какой-либо паузы.
        cases = [value for _, value, _ in blocks([(row, "") for row in legacy], trading_days)]
        for k in range(BREAKER_MIN_LIVE, len(cases) + 1):
            if reason := _trip_reason(cases[:k]):
                return reason, len(cases), None
        return None, len(cases), None

    # Без даты доступности нельзя положить результат в исторический префикс.
    known: list[tuple[dict[str, Any], str]] = []
    paused_at: str | None = None
    reason: str | None = None
    live_n = 0
    for day in sorted(by_day):
        known.extend((row, day) for row in by_day[day])   # одна дата становится видна целиком
        cases = blocks(known, trading_days[:bisect_right(trading_days, day)])
        cases.sort(key=lambda case: (case[2], case[0]))
        live_n = len(cases)
        values = [value for _, value, _ in cases]
        if paused_at is None:
            if why := _trip_reason(values):
                reason, paused_at = why, day
            continue

        # Блок начинается с минимального дня его входов. Пустой или ранний вход не засчитывается.
        after = [value for entry, value, _ in cases if entry > paused_at]
        if signal_type in CALENDAR_SIGNALS:
            recovered = (len(after) >= BREAKER_CALENDAR_MIN_AFTER
                         and sum(after) / len(after) > 0
                         and _calendar_can_reenable(values, bt_test))
        else:
            recovered = (len(after) >= BREAKER_REENABLE_LIVE
                         and _has_recovery_edge(summarize(after))
                         and _trip_reason(values) is None)
        if recovered:
            reason, paused_at = None, None
    return reason, live_n, paused_at


def breaker_status(
    signal_type: str,
    *,
    live_results: list[dict[str, Any]] | None = None,
    stats_by_signal: dict[str, dict[str, Any]] | None = None,
    trading_days: list[str] | None = None,
) -> dict[str, Any]:
    """Единый рубильник для торговых сигналов: {'paused': bool, 'reason': str | None, 'live_n': int}."""
    if not signal_type or signal_type in BREAKER_EXEMPT_SIGNALS:
        return {"paused": False, "reason": None, "live_n": 0}
    sig = SIGNALS.get(signal_type)
    if sig is not None and not sig.tradeable:
        return {"paused": False, "reason": None, "live_n": 0}

    cur_rev = current_rule_rev(signal_type)
    all_live, _ = live_results_clean(live_results)
    rows = [
        r for r in all_live
        if r.get("signal_type") == signal_type
        and r.get("excess_pct") is not None
        and (not r.get("rule_rev") or r.get("rule_rev") == cur_rev)
    ]
    by_sig = _stats_by_signal() if stats_by_signal is None else stats_by_signal
    bt_test = by_sig.get(signal_type, {}).get("backtest_test") if signal_type in CALENDAR_SIGNALS else None
    days = (_imoex_trading_days() or []) if trading_days is None else trading_days
    reason, live_n, _ = _breaker_replay(signal_type, rows, days, bt_test)
    return {"paused": reason is not None, "reason": reason, "live_n": live_n}


def _legacy_is_protective(idea: dict[str, Any]) -> bool:
    """Карточки до журнала прогнозов: защитные ли они (риск дефолта, оферта) — по тексту."""
    text = f"{idea.get('action') or ''} {idea.get('reason') or ''}".upper()
    return "ОФЕРТ" in text or "КРЕДИТН" in text or "ДЕФОЛТ" in text


def should_show(idea: dict[str, Any] | str) -> bool:
    """Показывать ли идею пользователю. Всё остальное агент проверяет тихо."""
    if isinstance(idea, str):
        signal_type = idea
        idea_dict: dict[str, Any] = {}
    else:
        signal_type = idea.get("signal_type")
        idea_dict = idea
    if signal_type in ALWAYS_HIDDEN_SIGNALS:
        return False
    if signal_type in PROTECTIVE_SIGNALS:
        return True
    if signal_type and breaker_status(signal_type)["paused"]:
        return False
    if signal_type in ALWAYS_SHOWN_SIGNALS:
        return True
    if signal_type == "llm_market":
        return is_confident(idea_dict) and market_ideas_proven()
    if signal_type == "llm_portfolio":
        return is_confident(idea_dict) and portfolio_advice_proven()
    if signal_type:
        return signal_status(signal_type) == STATUS_WORKS
    return idea_dict.get("source_type") == "portfolio_alert" and _legacy_is_protective(idea_dict)


def quiet_visible_cards() -> dict[str, int]:
    """Применяет тихий режим к уже висящим карточкам: слабые идеи журнала уходят в тихую
    проверку (их итог всё равно посчитается), старые слабые карточки скрываются."""
    moved = hidden = 0
    for card in db.get_visible_cards():
        if should_show(card):
            continue
        if card.get("in_stats"):
            db.move_to_shadow(card["id"])
            moved += 1
        else:
            db.hide_idea(card["id"])
            hidden += 1
    return {"moved_to_quiet": moved, "hidden": hidden}
