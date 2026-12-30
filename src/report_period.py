"""Напоминание в Telegram о загрузке отчёта ВТБ за период с пробелами."""
from __future__ import annotations

import threading
from datetime import date, timedelta
from typing import Any, Callable

import calendar_utils
import db

STATE_KEY = "vtb_report_period_remind"
SUPPRESS_DAYS = 14
MAX_LOOKBACK_DAYS = 366
_LOCK = threading.Lock()


def _parse_date(raw: Any) -> date | None:
    try:
        return date.fromisoformat(str(raw).strip()[:10]) if raw else None
    except ValueError:
        return None


def _intervals(rows: list[dict[str, Any]], today: date) -> list[tuple[date, date]]:
    raw: list[tuple[date, date]] = []
    for row in rows:
        end = _parse_date(row.get("report_date"))
        p_from = str(row.get("period_from") or "").strip()
        start = _parse_date(p_from) if p_from else end
        if end and end <= today and start and start <= end:
            raw.append((start, end))
    merged: list[tuple[date, date]] = []
    for start, end in sorted(raw):
        if merged and start <= merged[-1][1] + timedelta(days=1):
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _first_gap(start: date, end: date, covered: list[tuple[date, date]]) -> date | None:
    idx, day = 0, start
    while day <= end:
        if calendar_utils.is_trading_day(day):
            while idx < len(covered) and covered[idx][1] < day:
                idx += 1
            if idx >= len(covered) or day < covered[idx][0]:
                return day
        day += timedelta(days=1)
    return None


def _format_message(items: list[tuple[str, date, date]], total: int) -> str:
    fmt = lambda d: calendar_utils.ddmm(d, year=True)
    if len({(s, e) for _, s, e in items}) == 1:
        _, start, end = items[0]
        kinds = " и ".join(dict.fromkeys(k for k, _, _ in items))
        suffix = f" ({kinds})" if total > 1 else ""
        return f"📄 Загрузите в агент отчёт ВТБ за период с {fmt(start)} по {fmt(end)}{suffix}."
    lines = [f"• {k}: с {fmt(s)} по {fmt(e)}" for k, s, e in items]
    return "📄 Загрузите в агент отчёт ВТБ за период\n" + "\n".join(lines)


def remind(today: date, send: Callable[[str], bool]) -> bool:
    """True, если периодное напоминание уже заменяет обычное уведомление о возрасте отчёта."""
    if not calendar_utils.is_trading_day(today):
        return False
    with _LOCK:
        accounts = db.get_accounts() or []
        if not accounts:
            return False
        prev_end = today.replace(day=1) - timedelta(days=1)
        prev_start = prev_end.replace(day=1)
        prev_key, yesterday = prev_start.strftime("%Y-%m"), today - timedelta(days=1)
        raw_state = db.get_state(STATE_KEY)
        state = dict(raw_state) if isinstance(raw_state, dict) else {}
        old_gaps = state.get("open_gaps") if isinstance(state.get("open_gaps"), dict) else {}
        new_gaps: dict[str, str] = {}
        items: list[tuple[str, date, date]] = []
        for acc in accounts:
            acc_id = str(acc.get("account_id") or "")
            covered = _intervals(db.get_report_imports(acc_id) or [], today) if acc_id else []
            if not covered:
                continue
            acc_rep, opened = _parse_date(acc.get("report_date")), _parse_date(acc.get("opened_at"))
            last_import = max(covered[-1][1], acc_rep) if acc_rep and acc_rep <= today else covered[-1][1]
            # Когда известна дата открытия, запоздалый первый дневной отчёт не закрывает начало месяца.
            floor = opened if opened and opened <= today else covered[0][0]
            scan_from = max(prev_start, floor)
            saved = _parse_date(old_gaps.get(acc_id))
            if saved and saved <= prev_end:
                scan_from = min(scan_from, max(saved, floor))
            elif last_import < prev_start:
                cutoff = prev_start - timedelta(days=MAX_LOOKBACK_DAYS)
                scan_from = min(scan_from, max(last_import + timedelta(days=1), cutoff, floor))
            gap = _first_gap(scan_from, prev_end, covered)
            if gap:
                new_gaps[acc_id] = gap.isoformat()
                kind = "ИИС-3" if acc.get("account_type") == "iis3" else "БС"
                items.append((kind, gap, max(yesterday, last_import)))
        if new_gaps != old_gaps:
            state["open_gaps"] = new_gaps
            db.set_state(STATE_KEY, state)
        sent_at = _parse_date(state.get("sent_at"))
        if not items:
            return sent_at == today
        if sent_at and (state.get("sent_month") == prev_key or (today - sent_at).days < 27):
            return 0 <= (today - sent_at).days < SUPPRESS_DAYS
        if send(_format_message(items, len(accounts))):
            state.update({"sent_at": today.isoformat(), "sent_month": prev_key, "open_gaps": new_gaps})
            db.set_state(STATE_KEY, state)
        return True
