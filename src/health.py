"""Здоровье агента для фонарика в шапке: вовремя ли был анализ и всё ли в нём прошло."""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

_LOCAL_TZ = ZoneInfo("Asia/Yekaterinburg")
RUN_TIMES = (time(12, 30), time(17, 30))  # совпадает с расписанием в app.py
GRACE = timedelta(minutes=30)             # анализ идёт несколько минут — не тревожим раньше времени
IMPORTANT_TASKS: dict[str, tuple[str, timedelta | None]] = {
    "daily_backup": ("резервная копия", timedelta(hours=30)),
    "daily_ratings": ("рейтинги", timedelta(hours=30)),
    "exchange_flags": ("отметки биржи", timedelta(hours=30)),
    "default_risk_daily": ("риск дефолта", timedelta(hours=30)),
}


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        return None
    return dt


def missed_runs(last_run: datetime, now: datetime) -> int:
    """Сколько запусков по расписанию должно было пройти после last_run и не прошло."""
    now_local = now.astimezone(_LOCAL_TZ)
    day = last_run.astimezone(_LOCAL_TZ).date()
    missed = 0
    while day <= now_local.date():
        if day.weekday() < 5:
            for run_time in RUN_TIMES:
                planned = datetime.combine(day, run_time, _LOCAL_TZ)
                if last_run < planned and planned + GRACE <= now_local:
                    missed += 1
        day += timedelta(days=1)
    return missed


def important_task_problems(task_runs: dict[str, Any] | None, now: datetime | None = None) -> list[str]:
    """Проверяет важные фоновые задачи по журналу последних слотов и итогов (без тревог на пустой базе)."""
    if not isinstance(task_runs, dict) or not task_runs:
        return []
    ref = now or datetime.now(timezone.utc)
    problems: list[str] = []
    for task_id, (label, max_age) in IMPORTANT_TASKS.items():
        entry = task_runs.get(task_id)
        if not isinstance(entry, dict):
            continue
        state = entry.get("status")
        if state in ("missed", "skipped"):
            problems.append(f"пропущена задача: {label}")
            continue
        if state in ("error", "partial", "retry"):
            problems.append(f"сбой задачи: {label}")
            continue
        if max_age is not None:
            last_ok = _parse_dt(entry.get("last_ok_at"))
            if last_ok is not None and (ref - last_ok) > max_age:
                problems.append(f"давно не выполнялась задача: {label}")
    return problems


def _analysis_failure(
    task_runs: dict[str, Any] | None,
    scheduled: datetime | None = None,
    last: datetime | None = None,
) -> str | None:
    """Исключение могло произойти до записи last_run, в том числе при первом запуске."""
    if not isinstance(task_runs, dict):
        return None
    for task, reference, label in (
        ("daily_agent_run", scheduled, "Ошибка планового анализа"),
        ("agent_chain_startup", last, "Ошибка анализа при запуске"),
    ):
        run = task_runs.get(task)
        if isinstance(run, dict) and run.get("status") == "error":
            failed_at = _parse_dt(run.get("finished_at")) or _parse_dt(run.get("started_at"))
            if failed_at and (reference is None or failed_at > reference):
                return label
    return None


def status(
    last_run: dict[str, Any] | None,
    last_update: str | None,
    now: datetime | None = None,
    *,
    task_runs: dict[str, Any] | None = None,
    price_sync: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Уровень фонарика (good / warn / bad) и короткое объяснение, если что-то не так."""
    now = now or datetime.now(timezone.utc)
    if not isinstance(last_run, dict) or not last_run.get("at"):
        return {"level": "warn", "text": _analysis_failure(task_runs) or "Анализ ещё не запускался"}
    last = _parse_dt(last_run.get("at"))
    if last is None:
        return {"level": "warn", "text": "Не удалось проверить время обновления"}

    # J04: старт или пересчёт после загрузки не должны скрывать пропущенный плановый слот.
    has_sched_key = "scheduled_at" in last_run
    if has_sched_key and last_run["scheduled_at"] is not None:
        sched_ref = _parse_dt(last_run["scheduled_at"])
        if sched_ref is None:
            return {"level": "warn", "text": "Не удалось проверить время обновления"}
    else:
        sched_ref = (_parse_dt(last_run.get("first_seen_at")) if has_sched_key else None) or last

    missed = missed_runs(sched_ref, now)
    if missed >= 2:
        return {"level": "bad", "text": f"Агент пропустил запуски: {missed}"}
    if missed == 1:
        return {"level": "warn", "text": "Агент пропустил последний запуск"}

    # Не ждём конца льготного окна, если сбой уже известен.
    failure = _analysis_failure(task_runs, sched_ref, last)
    if failure:
        return {"level": "warn", "text": failure}

    skipped_at = _parse_dt(last_run.get("skipped_at"))
    if skipped_at is not None and (not has_sched_key or last_run.get("scheduled_at") is None or skipped_at > sched_ref):
        reason = str(last_run.get("skipped_reason") or "").strip()
        return {
            "level": "warn",
            "text": f"Пропущен плановый запуск: {reason}" if reason else "Агент пропустил последний запуск",
        }

    errors = (last_run or {}).get("errors") or []
    if not isinstance(errors, (list, tuple)) or not all(isinstance(item, str) for item in errors):
        return {"level": "warn", "text": "Не удалось прочитать результат анализа"}
    if errors:
        return {"level": "warn", "text": "Сбой: " + ", ".join(errors)}

    # J03: один свежий ISIN не делает зелёным неполное обновление котировок.
    cov = last_run.get("price_coverage")
    if isinstance(price_sync, dict) and price_sync.get("source") == "refresh_market":
        checked = _parse_dt(price_sync.get("checked_at"))
        current = price_sync.get("coverage")
        if checked and checked > last and isinstance(current, dict) and "total" in current and "fresh" in current:
            cov = current
    if isinstance(cov, dict):
        total = cov.get("total")
        fresh = cov.get("fresh")
        if isinstance(total, int) and isinstance(fresh, int) and total > 0 and fresh < total:
            missing = cov.get("missing")
            detail = ""
            if isinstance(missing, list) and len(missing) == 1 and isinstance(missing[0], str):
                detail = f" ({missing[0]})"
            return {"level": "warn", "text": f"Обновлены не все цены: {fresh} из {total}{detail}"}

        unpriced = cov.get("unpriced")
        if isinstance(unpriced, list) and unpriced:
            return {"level": "warn", "text": f"Торги завершены, нет оценки в отчёте ({unpriced[0]})"}
    task_problems = important_task_problems(task_runs, now)
    if task_problems:
        return {"level": "warn", "text": "; ".join(task_problems[:3])}
    return {"level": "good", "text": None}
