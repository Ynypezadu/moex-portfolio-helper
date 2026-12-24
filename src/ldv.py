"""Учёт 3-летней льготы долгого владения (ЛДВ): FIFO-даты покупки из отчётов ВТБ + ручные базовые даты."""
from __future__ import annotations

import math
from collections import Counter
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import calendar_utils as cu
import db
import target_portfolio as tp

STATE_KEY = "ldv_lots"
LDV_YEARS = 3
LDV_PROTECT_DAYS = 183              # защита от добровольных замен и откупа, когда до 3 лет <= 6 мес.
LDV_BOND_DISCOUNT_MAX_PRICE = 90.0  # не-ОФЗ облигации у номинала не захламляют таблицу метками ЛДВ
_MAX_SEEN_DAYS = 400
_MIN_MANUAL_DATE = date(1990, 1, 1)


def _f(val: Any) -> float | None:
    try:
        x = float(val)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _parse_date(val: Any) -> date | None:
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    if not val:
        return None
    text = str(val).strip()[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def add_years(d: date, years: int = LDV_YEARS) -> date:
    """Прибавляет целое число лет к дате (29.02 -> 28.02 в невисокосном году)."""
    try:
        return d.replace(year=d.year + years)
    except ValueError:
        return d.replace(year=d.year + years, day=28)


def is_ldv_relevant(item: dict[str, Any]) -> bool:
    """Имеет ли смысл показывать ЛДВ: акции/фонды, ОФЗ и дисконтные корпоративные облигации (<90%)."""
    if not tp.is_bond(item):
        return True
    if tp.is_ofz(item):
        return True
    px = _f(item.get("live_price")) or _f(item.get("report_price"))
    return px is not None and 0.0 < px < LDV_BOND_DISCOUNT_MAX_PRICE


def _empty_state() -> dict[str, Any]:
    return {"lots": {}, "seen_day_trades": {}, "seen_before_day": None, "updated_at": None}


def load_state() -> dict[str, Any]:
    raw = db.get_state(STATE_KEY)
    if not isinstance(raw, dict):
        return _empty_state()
    lots = raw.get("lots")
    seen = raw.get("seen_day_trades")
    return {
        "lots": dict(lots) if isinstance(lots, dict) else {},
        "seen_day_trades": dict(seen) if isinstance(seen, dict) else {},
        "seen_before_day": raw.get("seen_before_day"),
        "updated_at": raw.get("updated_at"),
    }


def _merge_lots(lots: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Объединяет лоты с одинаковыми (date, source), сортирует по дате от старых к новым."""
    merged: dict[tuple[str, str], float] = {}
    for lot in lots or []:
        if not isinstance(lot, dict):
            continue
        day = _parse_date(lot.get("date"))
        qty = _f(lot.get("qty"))
        if day is None or qty is None or qty <= 1e-6:
            continue
        src = str(lot.get("source") or "vtb_trade")
        key = (day.isoformat(), src)
        merged[key] = merged.get(key, 0.0) + qty
    out = [
        {"date": d, "qty": round(q, 6), "source": s}
        for (d, s), q in sorted(merged.items(), key=lambda kv: kv[0])
    ]
    return out


def _consume_fifo(lots: list[dict[str, Any]], sell_qty: float) -> list[dict[str, Any]]:
    """Списывает sell_qty по FIFO со старых лотов."""
    rem = sell_qty
    out: list[dict[str, Any]] = []
    for lot in _merge_lots(lots):
        if rem <= 1e-6:
            out.append(lot)
            continue
        q = float(lot["qty"])
        if q <= rem + 1e-6:
            rem -= q
        else:
            out.append({**lot, "qty": round(q - rem, 6)})
            rem = 0.0
    return out


def _trade_sig(t: dict[str, Any]) -> str:
    isin = str(t.get("isin") or "").strip().upper()
    kind = str(t.get("kind") or "").strip().lower()
    qty = _f(t.get("qty")) or 0.0
    price = _f(t.get("price")) or 0.0
    return f"{isin}|{kind}|{qty:.6g}|{price:.6g}"


def _now_iso() -> str:
    return datetime.now(ZoneInfo("Europe/Moscow")).isoformat(timespec="seconds")


def record_report_trades(
    report: dict[str, Any],
    portfolio: list[dict[str, Any]],
) -> dict[str, Any]:
    """Идемпотентно обновляет FIFO-лоты по сделкам отчёта ВТБ (строго только БС) и сверяет остатки с текущим портфелем БС."""
    if (report.get("account_type") or "broker") != "broker":
        return {"applied_trades": 0, "tracked_isins": len(load_state().get("lots") or {}), "skipped": "non_broker"}
    broker_portfolio = [p for p in (portfolio or []) if (p.get("account_type") or "broker") == "broker"]
    fallback_day = _parse_date(report.get("report_date")) or cu.today_msk()
    raw_trades = report.get("trades") or []

    # Группируем сделки отчёта по дате и считаем мультимножество подписей
    report_by_day: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    counts_by_day: dict[str, Counter[str]] = {}
    for t in raw_trades:
        if not isinstance(t, dict):
            continue
        isin = str(t.get("isin") or "").strip().upper()
        kind = str(t.get("kind") or "").strip().lower()
        qty = _f(t.get("qty"))
        if not isin or kind not in ("buy", "sell") or qty is None or qty <= 0:
            continue
        day = (_parse_date(t.get("date")) or fallback_day).isoformat()
        sig = _trade_sig(t)
        report_by_day.setdefault(day, []).append((sig, {**t, "isin": isin, "kind": kind, "qty": qty, "date": day}))
        counts_by_day.setdefault(day, Counter())[sig] += 1

    # Текущие остатки в портфеле БС по ISIN
    cur_qty_by_isin: dict[str, float] = {}
    for item in broker_portfolio:
        isin = str(item.get("isin") or "").strip().upper()
        qty = _f(item.get("quantity"))
        if isin and qty is not None and qty > 1e-6:
            cur_qty_by_isin[isin] = cur_qty_by_isin.get(isin, 0.0) + qty

    result_holder: dict[str, int] = {"applied_trades": 0, "tracked_isins": 0}

    def _updater(cur: Any) -> tuple[dict[str, Any], bool]:
        st = dict(cur) if isinstance(cur, dict) else _empty_state()
        lots_map: dict[str, list[dict[str, Any]]] = {
            str(k).upper(): _merge_lots(v)
            for k, v in (st.get("lots") or {}).items()
            if isinstance(v, list)
        }
        seen_raw = st.get("seen_day_trades")
        seen_map: dict[str, dict[str, int]] = {
            str(d): dict(c)
            for d, c in (seen_raw.items() if isinstance(seen_raw, dict) else [])
            if isinstance(c, dict)
        }
        seen_before_day = str(st.get("seen_before_day") or "") or None

        delta_trades: list[dict[str, Any]] = []
        for day, entries in sorted(report_by_day.items()):
            if seen_before_day and day < seen_before_day:
                continue
            prev_counts = Counter({k: int(v) for k, v in (seen_map.get(day) or {}).items()})
            needed = Counter(counts_by_day[day]) - prev_counts
            for sig, tr in entries:
                if needed[sig] > 0:
                    delta_trades.append(tr)
                    needed[sig] -= 1
            merged_day = prev_counts | counts_by_day[day]
            seen_map[day] = dict(merged_day)

        # Внутри одного дня сначала списываем sell (FIFO), потом добавляем buy
        delta_trades.sort(key=lambda tr: (tr["date"], 0 if tr["kind"] == "sell" else 1))
        for tr in delta_trades:
            isin = tr["isin"]
            if tr["kind"] == "sell":
                if isin in lots_map:
                    lots_map[isin] = _consume_fifo(lots_map[isin], tr["qty"])
            else:
                lots_map[isin] = _merge_lots([
                    *lots_map.get(isin, []),
                    {"date": tr["date"], "qty": tr["qty"], "source": "vtb_trade"},
                ])

        # Сверяем лоты с актуальным портфелем (закрывшиеся бумаги убираем, лишнее подрезаем FIFO)
        cleaned: dict[str, list[dict[str, Any]]] = {}
        for isin, lots in lots_map.items():
            cur_q = cur_qty_by_isin.get(isin, 0.0)
            if cur_q <= 1e-6:
                continue
            merged = _merge_lots(lots)
            if not merged:
                continue
            total_q = sum(float(l["qty"]) for l in merged)
            if total_q > cur_q + 1e-6:
                merged = _consume_fifo(merged, total_q - cur_q)
            if merged:
                cleaned[isin] = merged

        # Храним историю подписей за последние _MAX_SEEN_DAYS дат и сдвигаем границу отсечки,
        # чтобы старые дни после обрезки никогда не применялись повторно
        if len(seen_map) > _MAX_SEEN_DAYS:
            keep_days = sorted(seen_map)[-_MAX_SEEN_DAYS:]
            seen_before_day = keep_days[0]
            seen_map = {d: seen_map[d] for d in keep_days}

        result_holder["applied_trades"] = len(delta_trades)
        result_holder["tracked_isins"] = len(cleaned)
        return {
            "lots": cleaned,
            "seen_day_trades": seen_map,
            "seen_before_day": seen_before_day,
            "updated_at": _now_iso(),
        }, True

    db.update_state(STATE_KEY, _updater)
    return result_holder


def set_manual_date(
    isin: str,
    buy_date: str,
    qty: float | None = None,
    *,
    today: date | None = None,
    card: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Вручную задаёт (перезаписывает) дату покупки бумаги для отсчёта 3-летней ЛДВ."""
    norm_isin = str(isin or "").strip().upper()
    if not norm_isin:
        raise ValueError("Не указан ISIN")
    parsed = _parse_date(buy_date)
    if parsed is None:
        raise ValueError("Укажите дату в формате ГГГГ-ММ-ДД")
    ref_today = today or cu.today_msk()
    if parsed < _MIN_MANUAL_DATE:
        raise ValueError("Дата слишком ранняя")
    if parsed > ref_today:
        raise ValueError("Дата покупки не может быть в будущем")
    if isinstance(card, dict):
        mat_date = _parse_date(card.get("MATDATE"))
        ldv_date = add_years(parsed, LDV_YEARS)
        if mat_date is not None and mat_date < ldv_date:
            raise ValueError(f"Бумага гасится {mat_date.strftime('%d.%m.%Y')} — раньше 3 лет от этой даты")
    lot_qty = round(max(_f(qty) or 1.0, 1e-6), 6)

    def _updater(cur: Any) -> tuple[dict[str, Any], bool]:
        st = dict(cur) if isinstance(cur, dict) else _empty_state()
        lots_map = dict(st.get("lots") or {})
        lots_map[norm_isin] = [{"date": parsed.isoformat(), "qty": lot_qty, "source": "manual"}]
        st["lots"] = lots_map
        st.setdefault("seen_day_trades", {})
        st["updated_at"] = _now_iso()
        return st, True

    db.update_state(STATE_KEY, _updater)
    return {"isin": norm_isin, "buy_date": parsed.isoformat(), "qty": lot_qty}


def clear_date(isin: str) -> bool:
    """Удаляет сохранённую дату ЛДВ по ISIN."""
    norm_isin = str(isin or "").strip().upper()
    if not norm_isin:
        return False
    removed = {"ok": False}

    def _updater(cur: Any) -> tuple[dict[str, Any], bool]:
        if not isinstance(cur, dict):
            return _empty_state(), False
        lots_map = dict(cur.get("lots") or {})
        if norm_isin not in lots_map:
            return cur, False
        lots_map.pop(norm_isin, None)
        st = dict(cur)
        st["lots"] = lots_map
        st["updated_at"] = _now_iso()
        removed["ok"] = True
        return st, True

    db.update_state(STATE_KEY, _updater)
    return removed["ok"]


def position_status(
    item: dict[str, Any],
    *,
    today: date | None = None,
    state: dict[str, Any] | None = None,
    card: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Рассчитывает статус ЛДВ позиции или None (нет даты / неактуально / гасится до 3 лет / не БС)."""
    if (item.get("account_type") or "broker") != "broker":
        return None
    st = state if state is not None else load_state()
    lots_map = st.get("lots") or {}
    isin = str(item.get("isin") or "").strip().upper()
    secid = str(item.get("secid") or "").strip().upper()
    raw_lots = lots_map.get(isin) or (lots_map.get(secid) if secid else None)
    lots = _merge_lots(raw_lots) if isinstance(raw_lots, list) else []
    if not lots:
        return None

    has_manual = any(l.get("source") == "manual" for l in lots)
    if not is_ldv_relevant(item) and not has_manual:
        return None

    ref_today = today or cu.today_msk()
    dated = [(l, _parse_date(l["date"])) for l in lots]
    dated = [(l, d) for l, d in dated if d is not None]
    if not dated:
        return None
    pairs = [(l, d, add_years(d, LDV_YEARS)) for l, d in dated]
    # Ближайшая будущая дата ЛДВ (или самая поздняя, если все лоты уже прошли 3 года) —
    # иначе самый старый лот маскировал бы молодой транш с близкой ЛДВ.
    future = [(l, d, ld) for l, d, ld in pairs if (ld - ref_today).days > 0]
    pick = min(future, key=lambda x: (x[2] - ref_today).days) if future else max(pairs, key=lambda x: x[2])
    buy_date, ldv_date = pick[1], pick[2]
    all_days = [(ld - ref_today).days for _, _, ld in pairs]

    min_ldv_date = min(ld for _, _, ld in pairs)
    if isinstance(card, dict):
        mat_date = _parse_date(card.get("MATDATE"))
        if mat_date is not None and mat_date < min_ldv_date:
            return None

    days_left = (ldv_date - ref_today).days
    # Защита — по любому лоту в окне ≤183 дн.: частичный транш с близкой ЛДВ тоже нельзя продавать.
    protected = any(0 < dl <= LDV_PROTECT_DAYS for dl in all_days)
    buy_ddmm = buy_date.strftime("%d.%m.%Y")
    ldv_ddmm = ldv_date.strftime("%d.%m.%Y")
    mm_yyyy = ldv_date.strftime("%m.%Y")

    if not future:
        status = "active"
        label = "ЛДВ ✓"
        tooltip = f"Куплено {buy_ddmm} · 3 года ЛДВ пройдены (с {ldv_ddmm}) — рост тела без НДФЛ"
    elif days_left <= LDV_PROTECT_DAYS:
        status = "soon"
        label = f"ЛДВ с {mm_yyyy}"
        tooltip = (
            f"Куплено {buy_ddmm} · до 3-летней ЛДВ {days_left} дн. (с {ldv_ddmm}) — "
            "добровольные замены и откуп заблокированы"
        )
    else:
        status = "counting"
        label = f"ЛДВ с {mm_yyyy}"
        months = max(1, round(days_left / 30.4))
        tooltip = f"Куплено {buy_ddmm} · ЛДВ с {ldv_ddmm} (осталось ~{months} мес.)"

    if len(lots) > 1:
        tranches = ", ".join(
            f"{_parse_date(l['date']).strftime('%d.%m.%y')} ({float(l['qty']):g} шт.)"
            for l in lots[:4] if _parse_date(l["date"]) is not None
        )
        if len(lots) > 4:
            tranches += f" и ещё {len(lots) - 4}"
        if tranches:
            tooltip += f" · транши: {tranches}"

    return {
        "isin": isin or secid,
        "buy_date": buy_date.isoformat(),
        "ldv_date": ldv_date.isoformat(),
        "ldv_ddmm": ldv_ddmm,
        "days_left": days_left,
        "status": status,
        "label": label,
        "protected": protected,
        "tooltip": tooltip,
        "source": lots[0].get("source") or "vtb_trade",
    }


def portfolio_marks(
    portfolio: list[dict[str, Any]],
    *,
    today: date | None = None,
    cards: dict[str, dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Карта {ISIN_UPPER: статус ЛДВ} по всем позициям портфеля, у которых есть дата."""
    if not portfolio:
        return {}
    st = load_state()
    ref_today = today or cu.today_msk()
    out: dict[str, dict[str, Any]] = {}
    for item in portfolio:
        if (item.get("account_type") or "broker") != "broker":
            continue
        isin = str(item.get("isin") or "").strip().upper()
        if not isin:
            continue
        card = tp._card_for(item, cards) if cards else None
        status = position_status(item, today=ref_today, state=st, card=card)
        if status is not None:
            out[isin] = status
    return out


def protected_isins(
    portfolio: list[dict[str, Any]],
    *,
    today: date | None = None,
    cards: dict[str, dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Позиции, которым до 3-летней ЛДВ осталось <= 6 мес. (1..183 дн.) — блокировка добровольной продажи."""
    return {
        isin: info
        for isin, info in portfolio_marks(portfolio, today=today, cards=cards).items()
        if info.get("protected")
    }
