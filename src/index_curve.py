"""Кривые индексов МосБиржи (IMOEX, RGBI, RVI) для шапки сайта (просьба пользователя 18.11.2026, расширено 25.12.2026).

Дневные закрытия за 5 лет и 10-минутные свечи последнего торгового дня лежат в agent_state и обновляются в фоне
не чаще раза в REFRESH_MIN минут: страница сайта никогда не ждёт биржу. Срок кривой (1 д / 1 мес / 1 / 2 / 5 лет)
выбирают кнопками в шапке (templates/index.html, drawIndexCurve).
"""
from __future__ import annotations

import os
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import db

PRIMARY = "IMOEX"
EXTRAS = ("RGBI", "RVI")
SERIES = (PRIMARY, *EXTRAS)
STATE_KEY = f"index_curve:{PRIMARY}"
YEARS = 5  # кнопки 1 д / 1 мес / 1 / 2 / 5 лет над кривой (18.11, +1 мес 25.11, +1 д 04.12)
DAY_LOOKBACK_DAYS = 5  # захватить последний торговый день даже после длинных выходных
REFRESH_MIN = 20
_LOCK = threading.Lock()


def state_key(index: str) -> str:
    return f"index_curve:{index}"


def _fetch(start: str, index: str = PRIMARY) -> list[dict[str, Any]]:
    from moex_client import fetch_index_history
    return fetch_index_history(index, start)


def _fetch_day(start: str, index: str = PRIMARY) -> list[dict[str, Any]]:
    from moex_client import fetch_index_intraday
    return fetch_index_intraday(index, start, interval=10)


def _extract_last_day_points(bars: list[dict[str, Any]]) -> list[list[Any]]:
    pts = [[str(b["begin"])[:16], round(float(b["close"]), 2)] for b in bars
           if b.get("begin") and b.get("close")]
    pts.sort()
    if not pts:
        return []
    last_day = pts[-1][0][:10]
    day_pts = [p for p in pts if p[0][:10] == last_day]
    return day_pts if len(day_pts) >= 2 else []


def refresh(
    now: datetime | None = None,
    fetch: Callable[[str], list[dict[str, Any]]] = _fetch,
    fetch_day: Callable[[str], list[dict[str, Any]]] | None = None,
    *,
    index: str = PRIMARY,
) -> bool:
    """Скачивает историю и внутридневные свечи и пишет в agent_state. Пустой ответ биржи прежние данные не затирает."""
    now = now or datetime.now(timezone.utc)
    start = (now - timedelta(days=365 * YEARS + 7)).date().isoformat()
    bars = fetch(start, index=index) if fetch is _fetch else fetch(start)
    points = [[b["trade_date"], round(float(b["close"]), 2)] for b in bars
              if b.get("trade_date") and b.get("close")]
    points.sort()
    if len(points) < 2:
        return False

    key = state_key(index)
    prev = db.get_state(key) or {}
    day_points = prev.get("day_points") or []
    day_loader = fetch_day if fetch_day is not None else (
        (lambda s: _fetch_day(s, index=index)) if fetch is _fetch and os.getenv("AUTEMN_OFFLINE") != "1" else None
    )
    if day_loader is not None:
        try:
            day_start = (now - timedelta(days=DAY_LOOKBACK_DAYS)).date().isoformat()
            fresh_day = _extract_last_day_points(day_loader(day_start))
            if fresh_day:
                day_points = fresh_day
        except Exception as exc:  # noqa: BLE001  сбой минуток не ломает дневную кривую
            print(f"[index_curve] {index} внутридневная кривая не обновилась: {exc}")

    if day_points and day_points[-1][0][:10] < points[-1][0]:
        day_points = []
    db.set_state(key, {"fetched_at": now.isoformat(), "points": points, "day_points": day_points})
    return True


def refresh_all(now: datetime | None = None) -> dict[str, bool]:
    """Обновляет все индексы шапки (IMOEX, RGBI, RVI). Сбой одного не мешает остальным."""
    now = now or datetime.now(timezone.utc)
    results: dict[str, bool] = {}
    for idx in SERIES:
        try:
            results[idx] = refresh(now=now, index=idx)
        except Exception as exc:  # noqa: BLE001  сбой биржи — останется прошлая кривая
            print(f"[index_curve] {idx} не обновилась: {exc}")
            results[idx] = False
    return results


def ensure_extras_warmed(now: datetime | None = None) -> bool:
    """Догружает отсутствующие в кэше дополнительные индексы (RGBI, RVI) без ожидания 20-минутного окна."""
    if os.getenv("AUTEMN_OFFLINE") == "1":
        return False
    missing = [idx for idx in EXTRAS if len((db.get_state(state_key(idx)) or {}).get("points") or []) < 2]
    if not missing or not _LOCK.acquire(blocking=False):
        return False
    now = now or datetime.now(timezone.utc)
    updated = False
    try:
        for idx in missing:
            try:
                if refresh(now=now, index=idx):
                    updated = True
            except Exception as exc:  # noqa: BLE001  сбой одного индекса не блокирует остальные
                print(f"[index_curve] прогрев {idx} не удался: {exc}")
    finally:
        _LOCK.release()
    return updated


def _worker() -> None:
    try:
        refresh_all()
    except Exception as exc:  # noqa: BLE001  сбой биржи — останется прошлая кривая
        print(f"[index_curve] не обновилась: {exc}")
    finally:
        _LOCK.release()


def site_points(now: datetime | None = None, background: bool = True) -> list[list[Any]]:
    """Точки [дата, значение] для сайта из кэша; устаревший кэш обновляется в фоновом потоке."""
    now = now or datetime.now(timezone.utc)
    state = db.get_state(STATE_KEY) or {}
    fetched = state.get("fetched_at")
    stale = True
    if fetched:
        try:
            stale = now - datetime.fromisoformat(fetched) > timedelta(minutes=REFRESH_MIN)
        except (ValueError, TypeError):
            stale = True
    if os.getenv("AUTEMN_OFFLINE") == "1":  # тесты (conftest.py) в биржу не ходят
        background = False
    if stale and background and _LOCK.acquire(blocking=False):
        threading.Thread(target=_worker, daemon=True).start()
    return state.get("points") or []


def site_day_points() -> list[list[Any]]:
    """Внутридневные точки [YYYY-MM-DD HH:MM, значение] последнего торгового дня из кэша (без сети)."""
    state = db.get_state(STATE_KEY) or {}
    return state.get("day_points") or []


def site_extra_curves() -> dict[str, dict[str, list[list[Any]]]]:
    """Кэшированные кривые дополнительных индексов (RGBI, RVI) для шапки сайта (без сети и потоков)."""
    out: dict[str, dict[str, list[list[Any]]]] = {}
    for idx in EXTRAS:
        state = db.get_state(state_key(idx)) or {}
        out[idx] = {
            "points": state.get("points") or [],
            "day_points": state.get("day_points") or [],
        }
    return out
