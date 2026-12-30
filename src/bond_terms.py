"""Контроль изменений условий купленных облигаций (ISS) и слепых зон по бумаге."""
from __future__ import annotations

import math
import re
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import db
from bond_yields import is_floater_row
import offer_evidence

STATE_KEY = "bond_terms"
FORGET_DAYS, CHANGE_KEEP_DAYS, DISCLOSURE_DAYS, STALE_ISS_DAYS = 30, 60, 60, 5
_RUB = {"SUR", "RUB", "RUR"}
_ISIN_RE = offer_evidence._ISIN
_PARTICIPANT_RE = re.compile(r"участника торгов(?: в системе торгов пао московская биржа)?:?\s+(?:MC|EC)\d{10}\b", re.I)
_OSVO_RE = re.compile(r"\bосво\b|обще\w+\s+собрани\w+\s+владельц\w*\s+облигац|изменени\w*\s+услови\w*\s+(?:выпуск|обращени|облигац)|реструктуризац")
_CALL_RE = re.compile(r"досрочн\w+\s+погашени|по\s+(?:инициативе|усмотрению)\s+эмитента|\b(?:колл|call)[ -]?оферт")


def _iso(val: Any) -> str | None:
    s = str(val or "").strip()[:10]
    try:
        return None if len(s) != 10 or s == "0000-00-00" else date.fromisoformat(s).isoformat()
    except ValueError:
        return None


def _num(val: Any) -> float | None:
    if val is None or isinstance(val, bool) or not (s := str(val).strip().replace(" ", "").replace(",", ".")):
        return None
    try:
        return x if math.isfinite(x := float(s)) else None
    except ValueError:
        return None


def _fmt_d(v: str | None) -> str:
    return f"{d[8:10]}.{d[5:7]}.{d[:4]}" if (d := _iso(v)) else "—"


def _fmt_n(x: float) -> str:
    return f"{x:,.2f}".replace(",", " ").replace(".", ",").rstrip("0").rstrip(",")


def _price(item: dict[str, Any]) -> float | None:
    return next((v for k in ("live_price", "report_price") if (v := _num(item.get(k))) and v > 0), None)


def _old_default(item: dict[str, Any], held: set[str]) -> bool:
    from learning import DEFAULT_PRICE_MIN
    p = _price(item)
    return str(item.get("isin") or "").strip().upper() in held or (p is not None and p < DEFAULT_PRICE_MIN)


def _extract(card: dict[str, Any]) -> dict[str, Any]:
    offer = _iso(card.get("PUTOPTIONDATE")) or _iso(card.get("OFFERDATE"))
    return {"matdate": _iso(card.get("MATDATE")), "offer_date": offer,
            "buyback": _iso(card.get("BUYBACKDATE")), "coupon_date": _iso(card.get("COUPONDATE")),
            "coupon_value": _num(card.get("COUPONVALUE")), "faceunit": str(card.get("FACEUNIT") or "").strip().upper() or None}


def observe(portfolio: list[dict[str, Any]], fetched: dict[str, tuple[dict[str, Any], dict[str, str]]],
            today: str | date | None = None, *, db_path: Any = None) -> dict[str, Any]:
    """Сверяет свежие карточки ISS с последним успешным снимком в agent_state[bond_terms]."""
    day = today.isoformat() if isinstance(today, date) else (_iso(today) or date.today().isoformat())
    day_d, held = date.fromisoformat(day), db.get_held_bonds(db_path)
    state: dict[str, dict[str, Any]] = dict(db.get_state(STATE_KEY, {}, db_path=db_path) or {})
    fmap = {str(k).strip().upper(): v for k, v in (fetched or {}).items() if k}
    bonds: dict[str, dict[str, Any]] = {}
    for p in portfolio or ():
        isin = str(p.get("isin") or "").strip().upper()
        if p.get("sec_type") in ("bond", "eurobond") and isin and not db.trading_ended(isin, day_d, db_path=db_path):
            if isin not in bonds or (_price(p) or 0) > (_price(bonds[isin]) or 0):
                bonds[isin] = p
    out: dict[str, Any] = {"checked": 0, "changed": [], "failed": []}
    keep_since = (day_d - timedelta(days=CHANGE_KEEP_DAYS)).isoformat()
    held |= db.get_defaulted_isins(list(bonds.values()), db_path)
    for isin, p in bonds.items():
        if _old_default(p, held):
            continue
        out["checked"] += 1
        rec = dict(state.get(isin) or {})
        if rec.get("last_attempt", "") > day:
            continue
        entry = fmap.get(isin)
        card = entry[0] if isinstance(entry, tuple) and entry else None
        cur = _extract(card) if isinstance(card, dict) and card else None
        card_isin = str(card.get("ISIN") or "").strip().upper() if isinstance(card, dict) else ""
        err = ("нет ответа ISS" if not cur else "не совпал ISIN" if card_isin and card_isin != isin
               else "нет полей условий" if cur["matdate"] is None and cur["offer_date"] is None and cur["buyback"] is None and cur["coupon_value"] is None else None)
        if err:
            n = max(1, int(rec.get("fail_streak") or 0) + (rec.get("last_attempt") != day))
            state[isin] = {**rec, "seen": day, "last_attempt": day, "fail_streak": n, "last_error": err}
            out["failed"].append(isin)
            continue
        old = rec.get("terms") if isinstance(rec.get("terms"), dict) else None
        changes = [c for c in (rec.get("changes") or []) if isinstance(c, dict) and (c.get("detected") or "") >= keep_since]
        merged, found = (cur, []) if old is None else (dict(old), [])
        if old is not None:
            matured = bool(old.get("matdate") and old["matdate"] <= day)
            for f in ("matdate", "offer_date", "buyback"):
                old_v, new_v = old.get(f), cur[f]
                if f != "matdate" and old_v and old_v <= day:
                    merged[f] = new_v
                elif new_v:
                    if old_v and not matured and new_v != old_v:
                        found.append({"field": f, "before": old_v, "after": new_v, "detected": day})
                    merged[f] = new_v
            old_cd, new_cd = old.get("coupon_date"), cur["coupon_date"]
            old_cv, new_cv, old_u, new_u = _num(old.get("coupon_value")), cur["coupon_value"], old.get("faceunit"), cur["faceunit"]
            code = str(p.get("secid") or isin).upper()
            details = " ".join(str(card.get(k) or "").lower() for k in ("COUPON_DETAILS", "BOND_TYPE", "FACEVALUE_TYPE"))
            variable = (is_floater_row({**card, "SECID": code}) or code.startswith("SU52")
                        or any(t in details for t in ("плавающ", "индексир", "переменн", "ruonia")))
            if new_cd and (not old_cd or new_cd >= old_cd):
                if old_cd and new_cd == old_cd:
                    if (not variable and not matured and new_cd >= day and old_cv and new_cv
                            and min(old_cv, new_cv) > 0 and abs(new_cv - old_cv) > 1e-4
                            and (not old_u or not new_u or old_u == new_u or {old_u, new_u} <= _RUB)):
                        u = new_u or old_u or str(p.get("faceunit") or "").strip().upper() or None
                        found.append({"field": "coupon_value", "before": old_cv, "after": new_cv, "period": new_cd, "unit": u, "detected": day})
                    merged.update(coupon_value=new_cv if new_cv is not None else old_cv, faceunit=new_u or old_u)
                else:
                    merged.update(coupon_date=new_cd, coupon_value=new_cv, faceunit=new_u or old_u)
            changes.extend(found)
            if found:
                out["changed"].append(isin)
        # Два последовательных успешных снимка без ожидаемой даты — пробел, а не отмена выкупа.
        missing = {}
        for field in ("offer_date", "buyback"):
            if (merged.get(field) or "") > day and not cur[field]:
                previous = rec.get("missing_dates", {}).get(field, {})
                count = previous.get("days", 0) + int(previous.get("day") != day)
                missing[field] = {"days": count, "day": day}
        state[isin] = {"seen": day, "last_ok": day, "last_attempt": day, "fail_streak": 0,
                       "last_error": None, "terms": merged, "changes": changes[-5:], "missing_dates": missing}
    state = {k: v for k, v in state.items() if k in bonds or (v.get("seen") or "") >= (day_d - timedelta(days=FORGET_DAYS)).isoformat()}
    db.set_state(STATE_KEY, state, db_path=db_path)
    return out


def _azipi_scan(isin: str, secid: str | None, today: date, raw_path: Any = None) -> tuple[bool, str | None, str | None, str | None]:
    path = Path(raw_path) if raw_path else db.raw_news_path()
    if not path.is_file():
        return False, None, "база раскрытий недоступна", None
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
            inns = {str(r[0]).strip() for r in conn.execute(
                "SELECT inn FROM issuer_inn WHERE UPPER(code) IN (?, ?) AND TRIM(COALESCE(inn, '')) != ''",
                (isin, secid or isin))}
            if len(inns) > 1:
                return True, None, "у выпуска противоречивые данные об ИНН", None
            inn = next(iter(inns), None)
            pend = conn.execute("SELECT MIN(day) FROM disclosure_scan_pending WHERE day < ?", (today.isoformat(),)).fetchone()
            issue = f"незавершённый скан за {_fmt_d(pend[0])}" if pend and pend[0] else None
            if inn and not issue and conn.execute("SELECT 1 FROM disclosures d JOIN disclosure_body_retry r ON r.msg_id=d.msg_id WHERE d.inn=? AND d.interest=1 AND d.body_gz IS NULL AND d.first_seen_at>=? LIMIT 1", (inn, (today - timedelta(days=2)).isoformat())).fetchone():
                issue = "не скачан текст свежего раскрытия"
            hint = None
            if not inn:
                return True, None, issue, None
            for pub, title, blob in conn.execute(
                "SELECT published, title, body_gz FROM disclosures WHERE inn=? AND published>=? AND published<? "
                "AND length(body_gz) BETWEEN 1 AND ? ORDER BY published DESC",
                (inn, (today - timedelta(days=DISCLOSURE_DAYS)).isoformat(),
                 (today + timedelta(days=1)).isoformat(), offer_evidence._MAX_TEXT)):
                body = offer_evidence.local_body(blob)
                if not body:
                    continue
                full = _PARTICIPANT_RE.sub("", f"{title} {body}")
                if set(_ISIN_RE.findall(full.upper())) != {isin}:
                    continue
                low = full.lower().replace("ё", "е")
                tags = [lbl for rx, lbl in ((_OSVO_RE, "ОСВО / изменение условий"), (_CALL_RE, "досрочное погашение / call")) if rx.search(low)]
                if tags:
                    hint = f"Раскрытие АЗИПИ {_fmt_d(pub[:10])} упоминает {', '.join(tags)}. Проверьте условия в оригинале."
                    break
        return True, inn, issue, hint
    except (OSError, sqlite3.Error):
        return False, None, "база раскрытий не готова", None


def notes(item: dict[str, Any], today: date, *, db_path: Any = None, raw_path: Any = None) -> list[str]:
    """Компактные строки для досье облигации: изменения условий ISS, подсказка АЗИПИ и свежесть/слепые зоны."""
    isin = str(item.get("isin") or "").strip().upper()
    day_d = today if isinstance(today, date) else date.fromisoformat(str(today)[:10])
    if (item.get("sec_type") not in ("bond", "eurobond") or not isin
            or db.trading_ended(isin, day_d, db_path=db_path)
            or _old_default(item, db.get_held_bonds(db_path) | db.get_defaulted_isins([item], db_path))):
        return []
    rec = (db.get_state(STATE_KEY, {}, db_path=db_path) or {}).get(isin)
    if not rec and not item.get("quantity"):
        return []
    lines, qty, since = [], _num(item.get("quantity")), (day_d - timedelta(days=CHANGE_KEEP_DAYS)).isoformat()
    for field, info in (rec or {}).get("missing_dates", {}).items():
        if info["days"] >= 2:
            label = "оферты" if field == "offer_date" else "выкупа"
            lines.append(f"В карточке биржи больше нет даты {label} {_fmt_d(rec['terms'][field])}. "
                         "Сверьте с документами выпуска.")
    for ev in (rec or {}).get("changes") or []:
        det = _iso(ev.get("detected"))
        if not det or det < since or det > day_d.isoformat():
            continue
        f = ev.get("field")
        if f in ("matdate", "offer_date", "buyback"):
            label = {"matdate": "дата погашения", "offer_date": "дата оферты", "buyback": "дата выкупа"}[f]
            lines.append(f"В карточке биржи от {_fmt_d(det)} изменилась {label} {_fmt_d(ev.get('before'))} → {_fmt_d(ev.get('after'))}.")
        elif f == "coupon_value" and (b := _num(ev.get("before"))) is not None and (a := _num(ev.get("after"))) is not None:
            u = str(ev.get("unit") or "").upper()
            ulbl = " ₽" if u in _RUB else (f" {u}" if u else "")
            imp = f" ({'+' if a > b else '−'}{_fmt_n(abs((a - b) * qty))} ₽ на {_fmt_n(qty)} шт. до налога)" if u in _RUB and qty and qty > 0 else ""
            per = f" на {_fmt_d(ev.get('period'))}" if ev.get("period") else ""
            lines.append(f"В карточке биржи от {_fmt_d(det)} изменился купон{per} {_fmt_n(b)} → {_fmt_n(a)}{ulbl}{imp}.")
    db_ok, inn, issue, hint = _azipi_scan(isin, str(item.get("secid") or "").strip().upper() or None, day_d, raw_path)
    if hint:
        lines.append(hint)
    last_ok, fails = _iso((rec or {}).get("last_ok")), int((rec or {}).get("fail_streak") or 0)
    age = (day_d - date.fromisoformat(last_ok)).days if last_ok else None
    if not rec:
        iss_txt = "Первая сверка с биржей ещё не прошла"
    elif fails:
        iss_txt = f"Сбой ISS ({fails} подряд)"
        iss_txt += f", последние данные от {_fmt_d(last_ok)}" if last_ok else f", {rec['last_error']}"
    elif age is not None and age > STALE_ISS_DAYS:
        iss_txt = f"Данные ISS устарели, последнее обновление {_fmt_d(last_ok)}"
    else:
        iss_txt = f"Сверено с биржей {_fmt_d(last_ok)}"
    if not db_ok or issue:
        az_txt = f"АЗИПИ — {issue}"
    elif not inn:
        az_txt = "Для раскрытий АЗИПИ пока неизвестен ИНН эмитента"
    else:
        az_txt = "Раскрытия АЗИПИ связаны по ИНН"
    return lines + [f"{iss_txt}. {az_txt}."]
