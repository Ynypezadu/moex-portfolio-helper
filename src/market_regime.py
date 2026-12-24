"""Режим рынка «бык/медведь» по правилу R1b (IMOEX против 50-дневной средней с гистерезисом ±2%).

Источник решения — docs/results/index-trend-2026-11.md (R1b) и docs/v1-spec.md (C2.1).
Без нейросетей. При нехватке данных или сбое биржи — безопасный отказ: запись в agent_state сохраняется для гистерезиса, а наружу доступен только свежий режим.
"""
from __future__ import annotations

import math
import os
from datetime import date
from typing import Any

import calendar_utils as cu
import db
import market_history as mh
from tg_notifier import send_telegram_text

STATE_KEY = "market_regime"
SMA_WINDOW = 50
HYSTERESIS_BAND = 0.02  # ±2% вокруг SMA50
REVERSAL_WATCH_ON_PCT = -1.0   # в медвежьем режиме: подход к SMA50 (≥ −1% … +2%) — придерживаем LQDT под возможный bull
REVERSAL_WATCH_OFF_PCT = -2.0  # гистерезис выхода: снимаем паузу ниже −2% к SMA50
LOOKBACK_DAYS = 150
MAX_AGE_DAYS = 10


def _bar_day(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _fresh(day: date | None, today: date) -> bool:
    return day is not None and 0 <= (today - day).days <= MAX_AGE_DAYS


def _visible(state: Any, today: date) -> dict[str, Any] | None:
    if (isinstance(state, dict) and state.get("regime") in ("bull", "bear")
            and _fresh(_bar_day(state.get("date")), today)):
        return state
    return None


def current(today: date | None = None) -> dict[str, Any] | None:
    """Свежий режим из сохранённой записи (без сети)."""
    return _visible(db.get_state(STATE_KEY), today or cu.today_msk())


def is_bear(today: date | None = None) -> bool:
    cur = current(today)
    return bool(cur and cur["regime"] == "bear")


def is_bull(today: date | None = None) -> bool:
    cur = current(today)
    return bool(cur and cur["regime"] == "bull")


def _classify_reversal_watch(regime: str | None, diff_pct: float | None, prev_watch: bool) -> bool:
    if regime != "bear" or diff_pct is None:
        return False
    if diff_pct >= REVERSAL_WATCH_ON_PCT:
        return True
    if diff_pct < REVERSAL_WATCH_OFF_PCT:
        return False
    return bool(prev_watch)


def is_reversal_watch(today: date | None = None) -> bool:
    """True, когда рынок в медвежьем режиме подошёл вплотную к SMA50 (≥ −1% … +2%) — пауза перекладки LQDT."""
    cur = current(today)
    if not cur or cur.get("regime") != "bear":
        return False
    if "reversal_watch" in cur:
        return bool(cur["reversal_watch"])
    raw_diff = cur.get("diff_pct")
    if raw_diff is None:
        return False
    try:
        return float(raw_diff) >= REVERSAL_WATCH_ON_PCT
    except (TypeError, ValueError):
        return False


def _classify(close: float, sma50: float, prev_regime: str | None) -> str | None:
    if close < sma50 * (1.0 - HYSTERESIS_BAND):
        return "bear"
    if close > sma50 * (1.0 + HYSTERESIS_BAND):
        return "bull"
    if prev_regime in ("bull", "bear"):
        return prev_regime
    return None


def _transition_message(
    regime: str,
    close: float,
    diff_pct: float,
    eqmx_sell: dict[str, Any] | None = None,
) -> str:
    if regime == "bear":
        if eqmx_sell:
            qty = eqmx_sell.get("quantity")
            qty_str = f"{qty:g} шт., " if qty else ""
            val_str = f"{round(float(eqmx_sell['value_rub'])):,}".replace(",", " ")
            return (
                f"🐻 Режим рынка: медвежий (IMOEX {close:.0f}, {diff_pct:+.1f}% к средней 50 дн.). "
                f"Акции и EQMX не докупаем. Продайте EQMX ({qty_str}≈{val_str} ₽) в LQDT или облигации "
                "(GOLD и денежные фонды не трогаем)."
            )
        return (
            f"🐻 Режим рынка: медвежий (IMOEX {close:.0f}, {diff_pct:+.1f}% к средней 50 дн.). "
            "Акции и EQMX не докупаем, новые деньги — в облигации."
        )
    return (
        f"🐂 Режим рынка: бычий (IMOEX {close:.0f}, {diff_pct:+.1f}% к средней 50 дн.). "
        "Можно докупать индексный фонд EQMX по цели портфеля."
    )


def refresh(notify: bool = True, refresh_bars: bool | None = None) -> dict[str, Any]:
    """Пересчитывает режим рынка по закрытиям IMOEX и обновляет agent_state['market_regime'].
    При смене режима (bull <-> bear) и notify=True отправляет одно короткое сообщение в Telegram.
    """
    today = cu.today_msk()
    saved = db.get_state(STATE_KEY)
    visible = _visible(saved, today)
    prev = saved if isinstance(saved, dict) else {}
    prev_day = _bar_day(prev.get("date"))
    if prev_day and prev_day > today:
        prev, prev_day = {}, None
    need_refresh = (os.getenv("AUTEMN_OFFLINE") != "1") if refresh_bars is None else refresh_bars
    try:
        raw_bars = mh.get_series("IMOEX", "index", start=mh.days_ago(LOOKBACK_DAYS), refresh=need_refresh)
    except Exception as exc:  # noqa: BLE001
        print(f"[market_regime] IMOEX load failed: {exc}")
        return visible or {}

    closed_day = _bar_day(mh.last_closed_day())
    closes: dict[date, float] = {}
    for bar in raw_bars:
        day = _bar_day(bar.get("trade_date"))
        if day is None or closed_day is None or day > closed_day or day > today:
            continue
        try:
            price = float(bar["close"])
        except (KeyError, TypeError, ValueError):
            continue
        if price > 0 and math.isfinite(price):
            closes[day] = price

    days = sorted(closes)
    if len(days) < SMA_WINDOW or not _fresh(days[-1], today):
        return visible or {}
    if prev_day and days[-1] <= prev_day:
        if prev.get("pending_notify") and notify and prev.get("regime") in ("bull", "bear"):
            eqmx_sell = None
            if prev["regime"] == "bear":
                try:
                    import moex_client
                    import target_portfolio
                    eqmx_sell = target_portfolio.bear_eqmx_sell(
                        db.get_portfolio(), moex_client.position_value, regime="bear"
                    )
                except Exception:  # noqa: BLE001
                    eqmx_sell = None
            if send_telegram_text(_transition_message(
                prev["regime"], float(prev.get("close") or 0), float(prev.get("diff_pct") or 0), eqmx_sell=eqmx_sell
            )):
                updated = dict(prev)
                updated.pop("pending_notify", None)
                db.set_state(STATE_KEY, updated)
                return _visible(updated, today) or {}
        return visible or {}

    window = days[-SMA_WINDOW:]
    close = closes[window[-1]]
    bar_date = window[-1].isoformat()
    sma50 = sum(closes[day] for day in window) / SMA_WINDOW
    if sma50 <= 0:
        return visible or {}
    diff_pct = (close / sma50 - 1.0) * 100.0

    prev_regime = prev.get("regime") if prev else None
    regime = _classify(close, sma50, prev_regime)
    reversal_watch = _classify_reversal_watch(
        regime, diff_pct, bool(prev.get("reversal_watch")) if prev else False,
    )
    changed = prev_regime in ("bull", "bear") and regime != prev_regime
    changed_at = bar_date if regime != prev_regime or not prev.get("changed_at") else prev["changed_at"]

    need_notify = bool((changed and prev_day) or (prev.get("pending_notify") and regime == prev_regime))
    state = {
        "regime": regime,
        "date": bar_date,
        "close": round(close, 2),
        "sma50": round(sma50, 2),
        "diff_pct": round(diff_pct, 2),
        "reversal_watch": reversal_watch,
        "changed_at": changed_at,
    }
    if need_notify:
        state["pending_notify"] = True
    db.set_state(STATE_KEY, state)

    if need_notify and notify:
        eqmx_sell = None
        if regime == "bear":
            try:
                import moex_client
                import target_portfolio
                eqmx_sell = target_portfolio.bear_eqmx_sell(
                    db.get_portfolio(), moex_client.position_value, regime="bear"
                )
            except Exception:  # noqa: BLE001
                eqmx_sell = None
        if send_telegram_text(_transition_message(regime, close, diff_pct, eqmx_sell=eqmx_sell)):
            state.pop("pending_notify", None)
            db.set_state(STATE_KEY, state)
    return state
