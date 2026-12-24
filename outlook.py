"""Оценка прежних прогнозов «взгляда на мир».

Недельный «взгляд на мир» отключён (решение 2026-11-09), новые прогнозы не создаются. Здесь остаётся только
проверка уже записанных прогнозов про ставку ЦБ, доллар и индексы (evaluate_forecasts): её зовёт app.py
при ежедневном прогоне. Идеи по бумагам этого типа живут в журнале как llm_outlook и оцениваются там же.
"""
from __future__ import annotations

import re
from datetime import date
from typing import Any

import httpx

import db
import market_history as mh
from moex_client import cbr_history, get_key_rate_history, value_on_or_before

# ---------------------------------------------------------------------------
# Значения, с которыми сверяются прогнозы
# ---------------------------------------------------------------------------

def usd_history(start: str, end: str) -> list[tuple[str, float]]:
    """Официальный курс доллара ЦБ по дням: [(YYYY-MM-DD, курс)] по возрастанию."""
    return cbr_history("R01235", start, end)


_last_on_or_before = value_on_or_before


# ---------------------------------------------------------------------------
# Проверка прогнозов
# ---------------------------------------------------------------------------

def _value_on(target: str, day: str, cache: dict[str, Any]) -> float | None:
    if target in ("imoex", "rgbitr"):
        bars = cache.setdefault(target, mh.get_series(target.upper(), "index", mh.days_ago(400)))
        i = mh.bar_on_or_before(bars, day)
        return bars[i]["tr"] if i is not None else None
    if target == "key_rate":
        series = cache.setdefault(target, get_key_rate_history(mh.days_ago(400)))
    else:
        series = cache.setdefault(target, usd_history(mh.days_ago(400), date.today().isoformat()))
    return _last_on_or_before(series, day)


def evaluate_forecasts() -> int:
    """Оценивает прогнозы, у которых вышел срок. Срок считается по торговым дням МосБиржи."""
    pending = db.get_outlook_forecasts(pending_only=True)
    if not pending:
        return 0
    closed = mh.last_closed_day()
    calendar = [b for b in mh.get_series("IMOEX", "index", mh.days_ago(400)) if b["trade_date"] <= closed]
    cache: dict[str, Any] = {}
    done = 0
    for f in pending:
        # Первый торговый день не раньше дня входа: если вход выпал на праздник, это следующий рабочий день
        i0 = next((i for i, b in enumerate(calendar) if b["trade_date"] >= f["start_date"]), None)
        if i0 is None or i0 + f["horizon_days"] >= len(calendar):
            continue
        d0, d1 = calendar[i0]["trade_date"], calendar[i0 + f["horizon_days"]]["trade_date"]
        try:
            v0, v1 = _value_on(f["target"], d0, cache), _value_on(f["target"], d1, cache)
        except httpx.HTTPError as exc:
            print(f"[outlook] нет данных для проверки {f['target']}: {exc}")
            continue
        if v0 is None or v1 is None:
            continue
        hit = {"up": v1 > v0, "down": v1 < v0, "same": abs(v1 - v0) < 1e-9}[f["direction"]]
        done += db.save_outlook_evaluation(f["id"], v0, v1, d1, hit)
    if done:
        print(f"[outlook] проверено прогнозов: {done}")
    return done

