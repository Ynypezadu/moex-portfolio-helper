"""Внутридневной мониторинг падений портфеля и скрытая сверка признаков корпоративных облигаций."""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import bond_picker
import calendar_utils as cu
import db
import dossier
import exchange_flags
import fns_debt
import learning
import moex_client

STATE_WATCH = "portfolio_watch:prices"
STATE_OBSERVE = "portfolio_watch:observe"
WATCH_KEEP_DAYS, OBSERVE_WINDOW_DAYS, MAX_CASES = 2, 30, 500
FLAGS = ("HASDEFAULT", "HASTECHNICALDEFAULT")


def _fnum(val: Any) -> float | None:
    v = moex_client._clean_float(val)
    return v if v is not None and math.isfinite(v) else None


def _msk_dt(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(cu.MSK)
    return now.replace(tzinfo=cu.MSK) if now.tzinfo is None else now.astimezone(cu.MSK)


def _as_date(today: date | datetime | str | None) -> date:
    if isinstance(today, datetime):
        return _msk_dt(today).date()
    if isinstance(today, date):
        return today
    return date.fromisoformat(str(today)[:10]) if today else cu.today_msk()


def _active_positions(db_path: Path | str | None = None) -> dict[str, dict[str, Any]]:
    portfolio = db.get_portfolio(db_path)
    skip = db.get_held_bonds(db_path) | db.get_defaulted_isins(portfolio, db_path)
    out: dict[str, dict[str, Any]] = {}
    for p in portfolio:
        secid = str(p.get("secid") or "").strip().upper()
        isin = str(p.get("isin") or "").strip().upper()
        qty = _fnum(p.get("quantity")) or 0.0
        if not secid or qty <= 0 or (isin and isin in skip):
            continue
        if secid not in out:
            out[secid] = {**p, "secid": secid, "isin": isin, "quantity": qty}
        else:
            out[secid]["quantity"] += qty
    return out


def _valid_quote(row: dict[str, Any], now: datetime) -> dict[str, Any] | None:
    if row.get("TRADINGSTATUS") != "T":
        return None
    try:
        system = datetime.fromisoformat(str(row.get("SYSTIME")))
        if system.tzinfo is None:
            system = system.replace(tzinfo=cu.MSK)
        trade = datetime.fromisoformat(f"{now.date()}T{row['TIME']}").replace(tzinfo=cu.MSK)
    except (ValueError, KeyError):
        return None
    if system.astimezone(cu.MSK).date() != now.date() or not (
        now - timedelta(minutes=45) <= trade <= system <= now + timedelta(seconds=60)
    ):
        return None
    last, chg = _fnum(row.get("LAST")), _fnum(row.get("LASTTOPREVPRICE"))
    val = _fnum(row.get("VALTODAY"))
    if val is None:
        val = _fnum(row.get("VALTODAY_RUR"))
    if last is None or last <= 0 or chg is None or val is None or val <= 0:
        return None
    return {"last": last, "chg": round(chg, 2), "val": round(val, 2), "time": trade.strftime("%H:%M")}


def watch_prices(now: datetime | None = None, *, db_path: Path | str | None = None) -> dict[str, Any]:
    dt = _msk_dt(now)
    day, day_iso = dt.date(), dt.date().isoformat()
    if not (cu.is_trading_day(day) and (10, 0) <= (dt.hour, dt.minute) <= (18, 30)):
        return {"task_status": "skip", "status": "skipped", "date": day_iso}
    positions = _active_positions(db_path)
    if not positions:
        return {"task_status": "skip", "status": "empty", "date": day_iso, "drops": 0, "failed_boards": []}

    bond_ids = {s for s, p in positions.items() if p.get("sec_type") in ("bond", "eurobond")}
    stock_ids = {s for s, p in positions.items() if p.get("sec_type") == "stock"}
    boards = [b for cond, b in (
        (any(not s.startswith("SU") for s in bond_ids), ("bonds", "TQCB")),
        (any(s.startswith("SU") for s in bond_ids), ("bonds", "TQOB")),
        (bool(stock_ids), ("shares", "TQBR")),
    ) if cond]
    quotes: dict[str, tuple[str, dict[str, Any]]] = {}
    failed: list[str] = []
    listed: set[str] = set()

    def _pull(market: str, board: str, targets: set[str]) -> None:
        try:
            rows = moex_client.fetch_marketdata(market, board)
            if not rows:
                failed.append(board)
                return
        except Exception:  # noqa: BLE001
            failed.append(board)
            return
        for row in rows or ():
            if not isinstance(row, dict):
                continue
            secid = str(row.get("SECID") or "").strip().upper()
            if secid in targets and secid not in quotes:
                listed.add(secid)
                q = _valid_quote(row, dt)
                if q:
                    quotes[secid] = (board, q)

    for market, board in boards:
        _pull(market, board, bond_ids if market == "bonds" else stock_ids)
    if stock_ids - listed:
        _pull("shares", "TQTF", stock_ids - listed)

    state = db.get_state(STATE_WATCH, {}, db_path=db_path) or {}
    cutoff = (day - timedelta(days=WATCH_KEEP_DAYS)).isoformat()
    days = {d: v for d, v in (state.get("days") or {}).items() if d >= cutoff}
    rec_day = dict(days.get(day_iso) or {})
    drops = dict(rec_day.get("drops") or {})
    seen = set(rec_day.get("seen") or ())
    changed = False

    for secid, (board, q) in quotes.items():
        p = positions[secid]
        is_bond = p.get("sec_type") in ("bond", "eurobond")
        if is_bond and q["val"] < bond_picker.SHARP_DROP_MIN_VALTODAY_RUB:
            continue
        if secid not in seen:
            seen.add(secid)
            changed = True
        thr = float(learning.BOND_DROP_PCT) if is_bond else -abs(float(learning.PORTFOLIO_STOCK_MOVE_PCT))
        prev = drops.get(secid)
        if prev and q["time"] < prev["last_at"]:
            continue
        if q["chg"] <= thr:
            upd = dict(prev) if prev else {
                "secid": secid, "isin": p["isin"], "name": p.get("name") or secid,
                "sec_type": p.get("sec_type"), "board": board,
                "worst_pct": q["chg"], "worst_price": q["last"], "worst_at": q["time"], "worst_valtoday": q["val"],
            }
            if prev and q["chg"] < float(upd["worst_pct"]):
                upd.update(worst_pct=q["chg"], worst_price=q["last"], worst_at=q["time"], worst_valtoday=q["val"])
            upd.update(last_pct=q["chg"], last_price=q["last"], last_at=q["time"], recovered=False, recovered_at=None)
        elif prev is not None:
            upd = {**prev, "last_pct": q["chg"], "last_price": q["last"], "last_at": q["time"],
                   "recovered": True, "recovered_at": prev.get("recovered_at") or q["time"]}
        else:
            continue
        if upd != prev:
            drops[secid] = upd
            changed = True

    if changed or (quotes and day_iso not in days):
        days[day_iso] = {"drops": drops, "seen": sorted(seen), "last_run": dt.strftime("%H:%M")}
        db.set_state(STATE_WATCH, {"days": days, "last_run": dt.isoformat(timespec="minutes")}, db_path=db_path)
    return {"task_status": "partial" if failed else "ok", "task_detail": ", ".join(failed),
            "status": "partial" if failed else "ok", "date": day_iso, "checked": len(quotes),
            "drops": len(drops), "failed_boards": failed}


def price_note(item: dict[str, Any], today: date | str | None = None, *, db_path: Path | str | None = None) -> str | None:
    day = _as_date(today)
    drops = (((db.get_state(STATE_WATCH, {}, db_path=db_path) or {}).get("days") or {}).get(day.isoformat()) or {}).get("drops") or {}
    secid, isin = str(item.get("secid") or "").strip().upper(), str(item.get("isin") or "").strip().upper()
    rec = drops.get(secid) if secid else None
    if rec and isin and rec.get("isin") and rec["isin"] != isin:
        return None
    if rec is None and isin:
        rec = next((v for v in drops.values() if str(v.get("isin") or "").upper() == isin), None)
    if not rec:
        return None
    fmt = lambda x: f"{float(x):+.2f}%".replace(".", ",")
    msg = f"Сегодня в {rec['worst_at']} МСК цена была {fmt(rec['worst_pct'])} к предыдущему закрытию."
    if rec['last_at'] != rec['worst_at'] and rec['last_pct'] != rec['worst_pct']:
        msg += f" К {rec['last_at']} МСК {'восстановилась до ' if rec['recovered'] else ''}{fmt(rec['last_pct'])}."
    return msg


def _eval_sources(item: dict[str, Any], ref_day: date, watch_day: dict[str, Any], fns_data: dict[str, Any],
                  eid: str | None, girbo_dir: Path | None, db_path: Path | str | None) -> tuple[dict[str, Any], dict[str, str]]:
    secid = item["secid"]
    hits: dict[str, Any] = {}
    unknown: dict[str, str] = {}
    if secid in (watch_day.get("drops") or {}):
        d = watch_day["drops"][secid]
        hits["market"] = {"worst_pct": d["worst_pct"], "worst_at": d["worst_at"], "worst_price": d["worst_price"],
                          "valtoday": d["worst_valtoday"], "recovered": bool(d.get("recovered"))}
    elif secid not in set(watch_day.get("seen") or ()):
        unknown["market"] = "no_watch_quote"

    inn = fns_debt.inn_for_item({**item, "emitter_id": eid}, db_path=db_path)
    fns_as_of = str(fns_data.get("as_of") or "")[:10]
    try:
        age = (ref_day - date.fromisoformat(fns_as_of)).days
    except ValueError:
        age = -1
    if (fns_data.get("status") != "ok" or fns_data.get("stale") or fns_data.get("used_fallback")
            or not 0 <= age <= fns_debt.STALE_DAYS):
        unknown["fns"] = "no_fresh_data"
    elif not inn:
        unknown["fns"] = "no_inn"
    elif reason := (fns_data.get("reasons") or {}).get(f"inn:{inn}"):
        row = db.get_fns_debt(inn, db_path)
        row_date = str((row or {}).get("as_of") or "")[:10]
        try:
            row_age = (ref_day - date.fromisoformat(row_date)).days
        except ValueError:
            row_age = -1
        if row and 0 <= row_age <= fns_debt.STALE_DAYS:
            hits["fns"] = {"as_of": row_date, "debt_rub": row.get("debt_rub"), "reason": reason}
        else:
            unknown["fns"] = "no_matching_row"

    gap = dossier.girbo_wc_gap({**item, "inn": inn}, ref_day, girbo_dir=girbo_dir, allow_net=False,
                               include_below_threshold=True)
    if gap is None:
        unknown["girbo"] = "no_local_report"
    elif gap[1] > dossier.GIRBO_WC_GAP_PP:
        hits["girbo"] = {"period": gap[0], "diff_pp": round(gap[1], 1)}
    return hits, unknown


def _deep_local_check(item: dict[str, Any], ref_day: date, flags_state: dict[str, Any], db_path: Path | str | None) -> dict[str, Any]:
    day_iso, secid, isin = ref_day.isoformat(), item["secid"], item["isin"]
    since_year = (ref_day - timedelta(days=365)).isoformat()
    fl = flags_state.get(isin) or {}
    ex_flags = [f for f in ("HASDEFAULT", "HASTECHNICALDEFAULT")
                if fl.get(f) == "1" and str(((fl.get("f") or {}).get(f) or {}).get("last_set") or "")[:10] <= day_iso]
    with db.get_conn(db_path) as conn:
        rchg = conn.execute(
            "SELECT old_rating, new_rating, substr(changed_at,1,10) AS d FROM bond_rating_changes "
            "WHERE UPPER(isin) = ? AND substr(changed_at,1,10) >= ? AND substr(changed_at,1,10) <= ? ORDER BY d DESC LIMIT 1",
            (isin, since_year, day_iso),
        ).fetchone()
        bars = conn.execute(
            "SELECT trade_date, close, yield_pct FROM daily_bars WHERE secid = ? AND trade_date <= ? AND close > 0 "
            "ORDER BY trade_date DESC LIMIT 6", (secid, day_iso),
        ).fetchall()
    mkt: dict[str, Any] = {}
    if bars:
        c0, y0 = float(bars[0]["close"]), _fnum(bars[0]["yield_pct"])
        mkt = {"bar_date": bars[0]["trade_date"], "close": round(c0, 2), "ytm": round(y0, 2) if y0 is not None else None,
               "credit_stress": bool(c0 < learning.STRESS_PRICE_MAX and y0 is not None and y0 > learning.STRESS_YTM_MIN)}
        if len(bars) >= 6:
            mkt["ret_5d_pct"] = round((c0 / float(bars[-1]["close"]) - 1.0) * 100.0, 2)
    return {
        "exchange_flags": ex_flags,
        "rating_change": dict(rchg) if rchg else None,
        "market_extra": mkt or None,
    }


def _follow_up(case: dict[str, Any], day: str, flags: dict[str, Any]) -> None:
    """Событие — новая отметка биржи, зафиксированная в окне. Не восстанавливаем пробелы задним числом."""
    if case["outcome"] or day <= case["obs_day"]:
        return
    seen = flags.get("seen") or ""
    if case["obs_day"] < seen <= min(day, case["due_day"]) and not flags.get("mass_new"):
        for field in FLAGS:
            if (flags.get(field) == "1" and not case["baseline"]["flags"][field]
                    and not any(ev["type"] == field for ev in case["events"])):
                case["events"].append({"type": field, "date": seen})
        if flags.get("HASDEFAULT") in ("0", "1") and flags.get("HASTECHNICALDEFAULT") in ("0", "1"):
            case["last_check"] = seen
    if day >= case["due_day"]:
        # Нет финального снимка (например, после продажи) — не засчитываем отсутствие события.
        complete = case.get("last_check") == case["due_day"] and case["baseline"]["known"]
        case["outcome"] = "event" if case["events"] and case["baseline"]["known"] else (
            "no_event" if complete else "unknown")
        case["eval_at"] = day


def observe(today: date | str | None = None, *, db_path: Path | str | None = None, girbo_dir: Path | None = None) -> dict[str, Any]:
    ref_day = _as_date(today)
    day_iso = ref_day.isoformat()
    state = db.get_state(STATE_OBSERVE, {}, db_path=db_path) or {}
    cases: list[dict[str, Any]] = [dict(c) for c in (state.get("cases") or [])]
    flags_state = db.get_state(exchange_flags.STATE_FLAGS, {}, db_path=db_path) or {}
    evaluated = 0
    for c in cases:
        if c.get("outcome") is None:
            _follow_up(c, day_iso, flags_state.get(c["isin"]) or {})
            evaluated += int(c["outcome"] is not None)

    # Отметки биржи поступают и в выходные. Новые сравнения — только в дни торгов.
    if not cu.is_trading_day(ref_day):
        db.set_state(STATE_OBSERVE, {"cases": cases, "last_day": day_iso}, db_path=db_path)
        return {"date": day_iso, "recorded": 0, "updated": 0, "evaluated": evaluated, "total": len(cases)}
    watch_day = ((db.get_state(STATE_WATCH, {}, db_path=db_path) or {}).get("days") or {}).get(day_iso) or {}
    fns_data = fns_debt.tainted_issuers(db_path=db_path, today=ref_day)
    cards = db.get_bond_cards(db_path)
    recorded = updated = 0

    for secid, p in _active_positions(db_path).items():
        card_row = cards.get(secid) or {}
        card = card_row.get("card") or {}
        if (p.get("sec_type") not in ("bond", "eurobond") or not p["isin"]
                or card.get("TYPE") not in ("corporate_bond", "exchange_bond")
                or (card_row.get("isin") and card_row["isin"] != p["isin"])):
            continue
        fl = flags_state.get(p["isin"]) or {}
        if any(fl.get(f) == "1" for f in FLAGS) or fl.get("mass_new"):
            continue
        hits, unknown = _eval_sources(p, ref_day, watch_day, fns_data, card_row.get("emitter_id"), girbo_dir, db_path)
        if not hits:
            continue
        kind = "convergence" if len(hits) >= 2 else "single"
        same_day = next((c for c in reversed(cases) if c["isin"] == p["isin"] and c["obs_day"] == day_iso), None)
        if same_day is not None:
            same_day["evidence"] = {**(same_day.get("evidence") or {}), **hits}
            same_day["groups"] = sorted(same_day["evidence"])
            same_day["kind"] = "convergence" if len(same_day["groups"]) >= 2 else "single"
            same_day["unknown"] = {k: v for k, v in unknown.items() if k not in same_day["evidence"]}
            if same_day["kind"] == "convergence":
                same_day["deep_check"] = _deep_local_check(p, ref_day, flags_state, db_path)
            updated += 1
            continue
        active = next((c for c in reversed(cases) if c["isin"] == p["isin"] and not c["outcome"] and c["obs_day"] < day_iso < c["due_day"]), None)
        if active is not None and not (active["kind"] == "single" and kind == "convergence"):
            if active.get("last_seen") != day_iso:
                active["last_seen"] = day_iso
                active["repeat_days"] = int(active.get("repeat_days") or 1) + 1
            for g in hits:
                if g not in active["groups"]:
                    active.setdefault("later_groups", {}).setdefault(g, day_iso)
            updated += 1
            continue
        if active is not None:
            if active["events"]:
                continue  # уже состоявшееся событие нельзя исключать задним числом
            active["outcome"] = "superseded"  # один выпуск не должен попасть в обе сравниваемые группы
        base = {"flags": {f: fl.get(f) == "1" for f in FLAGS},
                "known": fl.get("seen") == day_iso and all(fl.get(f) == "0" for f in FLAGS)}
        cases.append({
            "obs_day": day_iso, "due_day": (ref_day + timedelta(days=OBSERVE_WINDOW_DAYS)).isoformat(),
            "secid": secid, "isin": p["isin"], "name": p.get("name") or secid,
            "kind": kind, "groups": sorted(hits), "evidence": hits, "unknown": unknown,
            "deep_check": _deep_local_check(p, ref_day, flags_state, db_path) if kind == "convergence" else None,
            "baseline": base, "last_seen": day_iso, "repeat_days": 1, "outcome": None, "events": [],
        })
        recorded += 1

    if len(cases) > MAX_CASES:
        pending = [c for c in cases if c.get("outcome") is None]
        done = [c for c in cases if c.get("outcome") is not None]
        cases = (done[-(MAX_CASES - len(pending)):] + pending) if len(pending) < MAX_CASES else pending[-MAX_CASES:]
    db.set_state(STATE_OBSERVE, {"cases": cases, "last_day": day_iso}, db_path=db_path)
    return {"date": day_iso, "recorded": recorded, "updated": updated, "evaluated": evaluated, "total": len(cases)}


def review(today: date | str | None = None, *, db_path: Path | str | None = None) -> dict[str, Any]:
    day_iso = _as_date(today).isoformat()
    cases = (db.get_state(STATE_OBSERVE, {}, db_path=db_path) or {}).get("cases") or []
    watch_day = ((db.get_state(STATE_WATCH, {}, db_path=db_path) or {}).get("days") or {}).get(day_iso) or {}
    by_kind = {k: {"total": 0, "event": 0, "no_event": 0, "unknown": 0, "pending": 0} for k in ("convergence", "single")}
    by_groups: dict[str, dict[str, int]] = {}
    unk_src: dict[str, int] = {"market": 0, "fns": 0, "girbo": 0}
    cases = [c for c in cases if c["obs_day"] <= day_iso and c.get("outcome") != "superseded"]
    for c in cases:
        st = c.get("outcome") or "pending"
        bucket = by_kind[c.get("kind") or "single"]
        bucket["total"] += 1
        bucket[st] = bucket.get(st, 0) + 1
        gkey = "+".join(c.get("groups") or ())
        gb = by_groups.setdefault(gkey, {"total": 0, "event": 0, "no_event": 0, "unknown": 0, "pending": 0})
        gb["total"] += 1
        gb[st] = gb.get(st, 0) + 1
        for src in (c.get("unknown") or {}):
            if src in unk_src:
                unk_src[src] += 1
    recent = [{k: c.get(k) for k in ("obs_day", "secid", "isin", "name", "kind", "groups", "unknown", "outcome", "events", "repeat_days")}
              for c in cases[-20:]]
    return {"as_of": day_iso, "total": len(cases), "watch_drops_today": len(watch_day.get("drops") or {}),
            "by_kind": by_kind, "by_groups": by_groups, "unknown_sources": unk_src, "recent": recent}
