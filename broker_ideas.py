"""Тихий сбор идей топ-инвестдомов (SberCIB, ВТБ, Синара, БКС) с invest-idei.ru.

Идеи не публикуются на сайте и в Telegram и не подмешиваются в weekly_review:
сохраняются как shadow_hypothesis (`signal_type='broker_idea'`, горизонт 60 сессий,
бенчмарк MCFTR) для честной проверки на наших данных до контрольной даты REVIEW_DATE.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

import httpx

import calendar_utils as cu
import db
import learning

TOP_BROKERS = frozenset({"SberCIB", "ВТБ (Моя Аналитика)", "Синара Инвестбанк", "БКС"})
API_URL = "https://invest-idei.ru/api/ideas/filter"
SIGNAL_TYPE = "broker_idea"
HORIZON_DAYS = 60
REVIEW_DATE = "2027-06-05"
STATE_SEEN = "broker_ideas:seen"
STATE_RECENT = "broker_ideas:recent"
MAX_SEEN = 500
MAX_RECENT_DAYS = 14


def _parse_ru_date(raw: Any) -> date | None:
    if not raw:
        return None
    try:
        d_s, m_s, y_s = str(raw).strip().split(".")
        return date(int(y_s), int(m_s), int(d_s))
    except Exception:  # noqa: BLE001
        return None


def _extract_ticker(item: dict[str, Any]) -> tuple[str | None, str]:
    for tk in item.get("tickers") or []:
        if not isinstance(tk, dict):
            continue
        code = str(tk.get("ticker_ticker") or tk.get("ticker") or "").strip().upper()
        direction = str(tk.get("type") or "long").strip().lower()
        if code:
            return code, direction
    return None, "long"


def fetch_recent_ideas(pages: int = 2, client: httpx.Client | None = None) -> list[dict[str, Any]]:
    """Забирает свежие идеи с invest-idei.ru/api/ideas/filter; при сбое сети возвращает []."""
    own = client is None
    cli = client or httpx.Client(timeout=15.0, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"})
    out: list[dict[str, Any]] = []
    try:
        for page in range(1, pages + 1):
            resp = cli.get(API_URL, params={"page": page})
            if resp.status_code != 200:
                break
            data = resp.json()
            batch = ((data.get("data") or {}).get("ideas") or []) if isinstance(data, dict) else []
            if not batch:
                break
            out.extend(batch)
    except Exception:  # noqa: BLE001
        return out
    finally:
        if own:
            cli.close()
    return out


def _pot_text(pot: Any) -> str:
    try:
        return f" (цель {float(pot):+.1f}%)" if pot is not None else ""
    except (TypeError, ValueError):
        return ""


def run(
    today: date | None = None,
    *,
    items: list[dict[str, Any]] | None = None,
    pages: int = 2,
) -> dict[str, int]:
    """Сохраняет новые длинные рублёвые идеи топ-4 домов в shadow_hypothesis и кэш weekly_review."""
    if today is None:
        today = cu.today_msk()
    elif isinstance(today, datetime):
        today = today.date()

    raw_items = items if items is not None else fetch_recent_ideas(pages=pages)
    if not raw_items:
        return {"fetched": 0, "saved": 0, "skipped": 0}

    seen_raw = db.get_state(STATE_SEEN) or []
    seen = [int(x) for x in seen_raw if isinstance(x, (int, str)) and str(x).isdigit()] if isinstance(seen_raw, list) else []
    seen_set = set(seen)

    recent_raw = db.get_state(STATE_RECENT) or []
    cutoff = (today - timedelta(days=MAX_RECENT_DAYS)).isoformat()
    recent = (
        [r for r in recent_raw if isinstance(r, dict) and str(r.get("date") or "") >= cutoff]
        if isinstance(recent_raw, list) else []
    )

    min_pub = today - timedelta(days=3)
    saved = skipped = 0
    seen_dirty = False
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        try:
            iid_int = int(item.get("id"))
        except (TypeError, ValueError):
            skipped += 1
            continue
        if iid_int in seen_set:
            skipped += 1
            continue
        broker_obj = item.get("broker")
        broker = str(broker_obj.get("name") or "").strip() if isinstance(broker_obj, dict) else ""
        if broker not in TOP_BROKERS:
            continue
        if item.get("is_bonds") or str(item.get("currency_code") or "").upper() not in ("RUB", "RUR", "SUR"):
            continue
        if str(item.get("type") or "") == "without_target":
            continue
        pub_dt = _parse_ru_date(item.get("date_start"))
        if pub_dt is None or pub_dt < min_pub or pub_dt > today:
            continue
        ticker, direction = _extract_ticker(item)
        if not ticker or direction != "long":
            continue

        start_price = item.get("start_price")
        try:
            entry_px = float(start_price) if start_price is not None and float(start_price) > 0 else None
        except (TypeError, ValueError):
            entry_px = None
        pot = item.get("potential_yield") or item.get("real_yield")
        pot_txt = _pot_text(pot)

        idea = {
            "ticker_or_isin": ticker,
            "secid": ticker,
            "sec_type": "stock",
            "action": "ПОКУПКА",
            "horizon": f"{HORIZON_DAYS} торговых дней",
            "horizon_days": HORIZON_DAYS,
            "benchmark": "MCFTR",
            "signal_type": SIGNAL_TYPE,
            "entry_price": entry_px,
            "name": ticker,
            "reason": f"Идея {broker} от {pub_dt.isoformat()}{pot_txt} [тихое наблюдение]",
        }
        idea_id = learning.save_idea(idea, "shadow_hypothesis")
        seen.append(iid_int)
        seen_set.add(iid_int)
        seen_dirty = True
        if idea_id:
            db.hide_idea(idea_id)
            recent.append({
                "id": iid_int,
                "date": pub_dt.isoformat(),
                "broker": broker,
                "ticker": ticker,
                "potential": pot,
            })
            saved += 1

    if saved or seen_dirty:
        db.set_state(STATE_SEEN, seen[-MAX_SEEN:])
        db.set_state(STATE_RECENT, recent[-50:])
    return {"fetched": len(raw_items), "saved": saved, "skipped": skipped}


def weekly_context(today: date | None = None, days: int = 7, limit: int = 10) -> list[str]:
    """Возвращает до limit компактных строк свежих идей топ-4 инвестдомов для weekly_review."""
    if today is None:
        today = cu.today_msk()
    cutoff = (today - timedelta(days=days)).isoformat()
    recent = db.get_state(STATE_RECENT) or []
    if not isinstance(recent, list):
        return []
    out: list[str] = []
    for r in reversed(recent):
        if not isinstance(r, dict):
            continue
        d = str(r.get("date") or "")
        if d < cutoff or d > today.isoformat():
            continue
        out.append(f"[{d}] {r.get('broker')}: {r.get('ticker')}{_pot_text(r.get('potential'))}")
        if len(out) >= limit:
            break
    return out
