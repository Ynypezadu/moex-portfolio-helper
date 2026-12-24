"""Шорты из отчёта ВТБ: сколько стоят сейчас, результат, плата брокеру и подсказка, когда выходить."""
from __future__ import annotations

from datetime import datetime, timezone
from math import isfinite
from typing import Any, Iterable
from zoneinfo import ZoneInfo

import db
import learning
from moex_client import get_market_data
from tg_notifier import send_telegram_text

# Шорт ушёл против нас на столько процентов — подсказываем выйти. Убыток в шорте не ограничен сверху.
ALERT_LEVELS = ((10.0, "stop10"), (5.0, "stop5"))
META_KEY = "shorts:meta"
PRICE_STALE_HOURS = 24.0
_LOCAL_TZ = ZoneInfo("Asia/Yekaterinburg")

_ENTRY_SOURCE_LABELS = {
    "manual": "ручной",
    "report": "отчёт ВТБ",
    "missing": "не указан",
}
_PRICE_SOURCE_LABELS = {
    "live": "биржа",
    "report": "отчёт ВТБ",
    "missing": "нет цены",
}


def _now_dt(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    return now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _fmt_label(value: Any) -> str:
    dt = _parse_dt(value)
    return dt.astimezone(_LOCAL_TZ).strftime("%d.%m %H:%M") if dt else ""


def _positive_float(value: Any) -> float | None:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if isfinite(num) and num > 0 else None


def _load_meta() -> dict[str, dict[str, Any]]:
    raw = db.get_state(META_KEY, {})
    return {
        str(k).upper(): dict(v)
        for k, v in raw.items()
        if isinstance(v, dict)
    } if isinstance(raw, dict) else {}


def _save_meta(meta: dict[str, dict[str, Any]]) -> None:
    db.set_state(META_KEY, meta)


def _detect_reopen(
    isin: str, prev_qty: float, new_qty: float, trades: Iterable[dict[str, Any]] | None,
    previous_date: str | None, report_date: str | None,
) -> bool | None:
    """True — доказано закрытие между отчётами, None — порядок/полнота сделок неясны."""
    if not trades or prev_qty <= 0 or not previous_date or not report_date:
        return False
    # ВТБ может прислать перекрывающиеся периоды и не указывает порядок внутри дня.
    # Группируем сделки с одинаковым временем, не выводим очередность из порядка строк.
    groups: dict[str, list[float]] = {}
    for tr in trades:
        if str(tr.get("isin") or "").upper() != isin:
            continue
        stamp = str(tr.get("datetime") or tr.get("date") or tr.get("trade_date") or "")
        try:
            datetime.fromisoformat(stamp)
        except ValueError:
            return None
        if not previous_date[:10] < stamp[:10] <= report_date[:10]:
            continue
        side = tr.get("kind") or tr.get("side")
        qty = _positive_float(tr.get("qty", tr.get("quantity")))
        if not qty or side not in ("buy", "sell"):
            return None
        groups.setdefault(stamp, []).append(qty if side == "buy" else -qty)
    balance = -prev_qty
    confirmed = possible = False
    for stamp in sorted(groups):
        deltas = groups[stamp]
        possible |= balance + sum(x for x in deltas if x > 0) >= -1e-9
        balance += sum(deltas)
        confirmed |= balance >= -1e-9
    if not possible:
        return False
    return True if confirmed and new_qty > 0 and abs(balance + new_qty) < 1e-9 else None


def sync_report_shorts(
    report_shorts: Iterable[dict[str, Any]],
    *,
    report_date: str | None = None,
    previous_report_date: str | None = None,
    trades: Iterable[dict[str, Any]] | None = None,
    now: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """Сохраняет шорты из отчёта ВТБ вместе с источниками/временем цен, проверкой докупки и переоткрытия."""
    items = [dict(s) for s in report_shorts]
    now_iso = _now_dt(now).isoformat(timespec="seconds")
    before = {
        str(p["isin"]).upper(): p
        for p in db.get_shorts()
        if p.get("isin")
    }
    prev_meta = _load_meta()
    reopened_isins: set[str] = set()
    new_meta: dict[str, dict[str, Any]] = {}

    for s in items:
        isin = str(s.get("isin") or "").upper()
        if not isin:
            continue
        prev = before.get(isin)
        old_m = prev_meta.get(isin) or {}
        new_qty = abs(float(s.get("quantity") or 0.0))
        rep_entry = _positive_float(s.get("entry_price"))
        rep_price = _positive_float(s.get("report_price"))
        price_src = "report" if rep_price is not None else "missing"
        price_at = now_iso if rep_price is not None else None

        if prev is None:
            new_meta[isin] = {
                "entry_source": "report" if rep_entry is not None else "missing",
                "entry_updated_at": now_iso if rep_entry is not None else None,
                "report_entry_price": rep_entry,
                "report_date": report_date,
                "price_source": price_src,
                "price_updated_at": price_at,
                "live_failed": False,
                "live_failed_at": None,
                "reopened": False,
                "qty_changed": False,
                "qty_change_kind": None,
                "prev_quantity": None,
                "entry_mismatch": False,
                "entry_needs_review": False,
                "entry_warning": None,
            }
            continue

        prev_qty = abs(float(prev.get("quantity") or 0.0))
        prev_manual = bool(prev.get("manual_entry"))
        prev_entry = _positive_float(prev.get("entry_price"))
        reopened = _detect_reopen(
            isin,
            prev_qty, new_qty, trades, previous_report_date or old_m.get("report_date"), report_date,
        )
        if reopened:
            reopened_isins.add(isin)
            entry_source = "report" if rep_entry is not None else "missing"
            entry_updated_at = now_iso if rep_entry is not None else None
            warning = (
                "Шорт переоткрыт между отчётами: прежняя цена входа сброшена, взята цена из отчёта."
                if rep_entry is not None
                else "Шорт переоткрыт между отчётами: прежняя цена входа сброшена — укажите новую цену входа."
            )
            new_meta[isin] = {
                "entry_source": entry_source,
                "entry_updated_at": entry_updated_at,
                "report_entry_price": rep_entry,
                "report_date": report_date,
                "price_source": price_src,
                "price_updated_at": price_at,
                "live_failed": False,
                "live_failed_at": None,
                "reopened": True,
                "qty_changed": abs(new_qty - prev_qty) > 1e-9,
                "qty_change_kind": (
                    "increased" if new_qty > prev_qty else "reduced"
                ) if abs(new_qty - prev_qty) > 1e-9 else None,
                "prev_quantity": prev_qty,
                "entry_mismatch": False,
                "entry_needs_review": True,
                "entry_warning": warning,
            }
            continue

        qty_changed = abs(new_qty - prev_qty) > 1e-9
        qty_change_kind = ("increased" if new_qty > prev_qty else "reduced") if qty_changed else None
        entry_mismatch = False
        entry_needs_review = False
        entry_warning: str | None = None

        if prev_manual:
            entry_source = "manual"
            entry_updated_at = old_m.get("entry_updated_at") or prev.get("updated_at")
            entry_mismatch = bool(
                rep_entry is not None and prev_entry is not None and abs(rep_entry - prev_entry) > 1e-6
            )
            parts: list[str] = []
            if entry_mismatch and prev_entry is not None and rep_entry is not None:
                parts.append(f"Ручной вход ({prev_entry:g}) отличается от отчёта ({rep_entry:g})")
            if qty_change_kind == "increased":
                parts.append(f"объём шорта вырос ({prev_qty:g} → {new_qty:g} шт.)")
            elif qty_change_kind == "reduced":
                parts.append(f"объём шорта уменьшился ({prev_qty:g} → {new_qty:g} шт.)")
            entry_needs_review = bool(entry_mismatch or qty_change_kind == "increased")
            if entry_needs_review:
                entry_warning = "; ".join(parts) + " — проверьте цену входа."
            elif parts:
                entry_warning = parts[0] + "."
        elif rep_entry is not None:
            entry_source = "report"
            changed_val = prev_entry is None or abs(rep_entry - prev_entry) > 1e-6
            entry_updated_at = now_iso if changed_val else (old_m.get("entry_updated_at") or prev.get("updated_at"))
        else:
            entry_source = old_m.get("entry_source") or ("report" if prev_entry is not None else "missing")
            entry_updated_at = old_m.get("entry_updated_at") or (prev.get("updated_at") if prev_entry is not None else None)
            if qty_change_kind == "increased" and prev_entry is not None:
                entry_needs_review = True
                entry_warning = (
                    f"Объём шорта вырос ({prev_qty:g} → {new_qty:g} шт.), "
                    "а цена входа в отчёте не указана — проверьте цену входа."
                )

        if old_m.get("entry_needs_review") and not entry_needs_review and (prev_manual or rep_entry is None):
            entry_needs_review = True
            entry_warning = old_m.get("entry_warning") or "Сверьте цену входа со сделками ВТБ."
        if reopened is None:
            entry_needs_review = True
            entry_warning = "Возможно переоткрытие шорта. Сверьте цену входа со сделками ВТБ."
        new_meta[isin] = {
            "entry_source": entry_source,
            "entry_updated_at": entry_updated_at,
            "report_entry_price": rep_entry,
            "report_date": report_date,
            "price_source": price_src,
            "price_updated_at": price_at,
            "live_failed": False,
            "live_failed_at": None,
            "reopened": False,
            "qty_changed": qty_changed,
            "qty_change_kind": qty_change_kind,
            "prev_quantity": prev_qty if qty_changed else old_m.get("prev_quantity"),
            "entry_mismatch": entry_mismatch,
            "entry_needs_review": entry_needs_review,
            "entry_warning": entry_warning,
        }

    if reopened_isins:
        marks = ", ".join("?" * len(reopened_isins))
        with db.get_conn() as conn:
            conn.execute(f"DELETE FROM short_positions WHERE UPPER(isin) IN ({marks})", sorted(reopened_isins))
    db.save_shorts(items)
    _save_meta(new_meta)
    return new_meta


def record_manual_entry(
    isin: str,
    entry_price: float,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Фиксирует ручной ввод цены входа шорта и снимает прежние флаги расхождения."""
    key = str(isin or "").upper()
    now_iso = _now_dt(now).isoformat(timespec="seconds")
    meta = _load_meta()
    item = dict(meta.get(key) or {})
    item.update({
        "entry_source": "manual",
        "entry_updated_at": now_iso,
        "entry_mismatch": False,
        "reopened": False,
        "qty_changed": False,
        "qty_change_kind": None,
        "entry_needs_review": False,
        "entry_warning": None,
        "manual_entry_price": _positive_float(entry_price),
    })
    meta[key] = item
    _save_meta(meta)
    return item


def view(
    position: dict[str, Any],
    *,
    meta: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    qty = abs(position["quantity"])
    price = position.get("live_price") or position.get("report_price") or 0.0
    entry = position.get("entry_price")
    bond = position.get("sec_type") in ("bond", "eurobond")
    factor = position["nominal"] / 100 if bond and position.get("nominal") else 1.0
    accrued = (position.get("aci") or 0) if bond else 0
    result_rub = (entry - price) * factor * qty if entry else None

    m = meta if isinstance(meta, dict) else {}
    now_dt = _now_dt(now)
    entry_source = m.get("entry_source") or (
        "manual" if position.get("manual_entry") else ("report" if entry else "missing")
    )
    entry_updated_at = m.get("entry_updated_at") or (position.get("updated_at") if entry else None)

    price_source = m.get("price_source")
    if not price_source:
        live = _positive_float(position.get("live_price"))
        rep = _positive_float(position.get("report_price"))
        if live is None and rep is None:
            price_source = "missing"
        elif live is None or (rep is not None and abs(live - rep) < 1e-9):
            price_source = "report"
        else:
            price_source = "live"
    price_updated_at = m.get("price_updated_at") or (position.get("updated_at") if price else None)
    price_dt = _parse_dt(price_updated_at)
    price_age_hours = (
        round(max(0.0, (now_dt - price_dt).total_seconds() / 3600.0), 1)
        if price_dt else None
    )
    live_failed = bool(m.get("live_failed"))
    price_stale = bool(
        live_failed
        or price_source != "live"
        or (price_age_hours is not None and price_age_hours > PRICE_STALE_HOURS)
    )
    return {
        **position,
        "qty": qty,
        "price_now": price,
        "value_rub": (price * factor + accrued) * qty,
        "result_rub": result_rub,
        "result_pct": (entry - price) / entry * 100 if entry else None,
        "entry_source": entry_source,
        "entry_source_label": _ENTRY_SOURCE_LABELS.get(entry_source, entry_source),
        "entry_updated_at": entry_updated_at,
        "entry_label": _fmt_label(entry_updated_at),
        "report_entry_price": m.get("report_entry_price"),
        "entry_mismatch": bool(m.get("entry_mismatch")),
        "reopened": bool(m.get("reopened")),
        "qty_changed": bool(m.get("qty_changed")),
        "qty_change_kind": m.get("qty_change_kind"),
        "prev_quantity": m.get("prev_quantity"),
        "entry_needs_review": bool(m.get("entry_needs_review")),
        "entry_warning": m.get("entry_warning"),
        "price_source": price_source,
        "price_source_label": _PRICE_SOURCE_LABELS.get(price_source, price_source),
        "price_updated_at": price_updated_at,
        "price_label": _fmt_label(price_updated_at),
        "price_age_hours": price_age_hours,
        "live_failed": live_failed,
        "price_stale": price_stale,
    }


def overview(now: datetime | None = None) -> dict[str, Any]:
    """Шорты и плата за них. Факт — из отчётов; оценка на день — сверху, по ставке из расчётов агента."""
    meta_map = _load_meta()
    positions = [
        view(p, meta=meta_map.get(str(p.get("isin") or "").upper()), now=now)
        for p in db.get_shorts()
    ]
    fees = db.get_short_fees()
    value = sum(p["value_rub"] for p in positions)
    return {
        "positions": positions,
        "value_rub": value,
        "fee_last": fees[0] if fees else None,
        "fee_total": sum(f["amount_rub"] for f in fees),
        "fee_day_estimate": value * learning.SHORT_BORROW_ANNUAL_PCT / 100 / 365,
        "has_entry_warnings": any(p["entry_needs_review"] for p in positions),
        "has_stale_prices": any(p["price_stale"] for p in positions),
    }


REMINDED_KEY = "short_entry_reminded"   # бумаги, про которые уже напомнили «впишите цену входа»


def _remind_entry_price(positions: list[dict[str, Any]]) -> None:
    """Шорт без цены входа: убыток не посчитать, предупреждения «выйти» не будет. Напоминаем один раз на бумагу
    в Telegram; отметка снимается, когда цена появилась или шорт закрыт."""
    try:
        missing = {p["isin"]: p for p in positions if not p.get("entry_price")}
        reminded = list(db.get_state(REMINDED_KEY) or [])
        sent_ok: list[str] = []
        for isin in missing:
            if isin not in reminded:
                name = missing[isin].get("name") or isin
                if send_telegram_text(f"Шорт {name}: впишите цену входа на сайте — без неё агент не предупредит об убытке."):
                    sent_ok.append(isin)
        keep = [i for i in reminded if i in missing] + sent_ok
        if sorted(keep) != sorted(reminded):
            db.set_state(REMINDED_KEY, keep)
    except Exception as exc:  # noqa: BLE001
        print(f"[shorts] напоминание о цене входа: {exc}")


def refresh(now: datetime | None = None) -> int:
    """Обновляет цены шортов и подсказывает в Telegram, если пора выходить. Возвращает число подсказок."""
    sent_count = 0
    now_dt = _now_dt(now)
    now_iso = now_dt.isoformat(timespec="seconds")
    positions = db.get_shorts()
    _remind_entry_price(positions)
    meta_map = _load_meta()
    changed: set[str] = set()
    for position in positions:
        isin = str(position.get("isin") or "").upper()
        item_meta = dict(meta_map.get(isin) or {})
        try:
            md = get_market_data(
                position["isin"],
                cached_secid=position.get("secid"),
                sec_type=position.get("sec_type") or "stock",
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[shorts] live price failed for {position['isin']}: {exc}")
            item_meta["live_failed"] = True
            item_meta["live_failed_at"] = now_iso
            meta_map[isin] = item_meta
            changed.add(isin)
            continue
        price = md.get("live_price") if md else None
        if not price:
            item_meta["live_failed"] = True
            item_meta["live_failed_at"] = now_iso
            meta_map[isin] = item_meta
            changed.add(isin)
            continue
        position["live_price"] = price
        item_meta["price_source"] = "live"
        item_meta["price_updated_at"] = now_iso
        item_meta["live_failed"] = False
        item_meta["live_failed_at"] = None
        meta_map[isin] = item_meta
        changed.add(isin)
        v = view(position, meta=item_meta, now=now_dt)
        sent = set(filter(None, (position.get("alerts_sent") or "").split(",")))
        if v["result_pct"] is not None:
            for level, key in ALERT_LEVELS:
                if v["result_pct"] <= -level and key not in sent:
                    rub = f"{v['result_rub']:+,.0f}".replace(",", " ")
                    note = " (цена входа требует сверки с отчётом)" if v.get("entry_needs_review") else ""
                    text = (
                        f"⚠️ Шорт {v['name']}: цена выросла, убыток {v['result_pct']:+.1f}% "
                        f"({rub} ₽){note}. Подумайте о выходе: в шорте убыток ничем не ограничен."
                    )
                    if send_telegram_text(text):
                        sent.update(k for lvl, k in ALERT_LEVELS if lvl <= level)
                        sent_count += 1
                    break
        db.update_short_mark(position["isin"], md.get("secid"), price, ",".join(sorted(sent)))
    if changed:
        # Пока шёл запрос, пользователь мог уточнить вход. Обновляем только поля котировки.
        def merge_marks(raw):
            current = dict(raw or {})
            for key in changed:
                saved = dict(current.get(key) or {})
                if saved.get("report_date") != meta_map[key].get("report_date"):
                    continue
                for field in ("price_source", "price_updated_at", "live_failed", "live_failed_at"):
                    if field in meta_map[key]:
                        saved[field] = meta_map[key][field]
                current[key] = saved
            return current, True
        db.update_state(META_KEY, merge_marks, default={})
    return sent_count
