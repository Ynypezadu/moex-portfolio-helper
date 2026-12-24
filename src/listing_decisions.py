"""Архивирование выпусков по решению о прекращении торгов и закрытию режимов ISS."""
from datetime import date, datetime, timedelta
import html
import re
from xml.etree import ElementTree

import calendar_utils as cu
import db
import moex_client

FEED = "https://www.moex.com/export/news.aspx?cat=104"
TITLE = "Об исключении ценных бумаг из Списка ценных бумаг, допущенных к торгам, и о прекращении торгов ценными бумагами"


def decisions(xml: bytes, conflicts: list | None = None) -> dict:
    items = ElementTree.fromstring(xml).findall("./channel/item")
    if not items:
        raise ValueError("Пустая лента листинга")
    out = {}
    for item in items:
        link = item.findtext("link", "").strip()
        if not re.fullmatch(r"https://www\.moex\.com/n\d+", link) or item.findtext("title", "").strip() != TITLE:
            continue
        body = re.sub(r"<!--.*?-->", "", item.findtext("{*}encoded", ""), flags=re.S)
        text = " ".join(html.unescape(re.sub(r"<[^>]*>", " ", body)).split())
        start = re.findall(r"1\. Исключить с торгового дня (\d{2}\.\d{2}\.\d{4})", text)
        stop = re.findall(r"2\. Прекратить с торгового дня (\d{2}\.\d{2}\.\d{4}) торги в ПАО Московская Биржа ценными бумагами, указанными в пункте 1\.", text)
        if (len(start) != 1 or len(stop) != 1 or text.count("Исключить с") != 1
                or text.count("Прекратить с") != 1):
            continue
        if start != stop:
            if conflicts is not None:
                section = text.split("1. Исключить с", 1)[1].split("2. Прекратить с", 1)[0]
                conflicts.append({
                    "url": link,
                    "exclude": start[0],
                    "stop": stop[0],
                    "isins": re.findall(r"\bISIN код ([A-Z]{2}[A-Z0-9]{9}\d)\b", section),
                })
            continue
        try:
            day = datetime.strptime(start[0], "%d.%m.%Y").date()
        except ValueError:
            continue
        section = text.split("1. Исключить с", 1)[1].split("2. Прекратить с", 1)[0]
        for isin in re.findall(r"\bISIN код ([A-Z]{2}[A-Z0-9]{9}\d)\b", section):
            if isin not in out or int(link.split("/n")[-1]) > int(out[isin]["url"].split("/n")[-1]):
                out[isin] = {"from": day.isoformat(), "url": link}
    return out


def refresh(today: date | None = None) -> int:
    today = today or datetime.now(cu.MSK).date()
    state = db.get_state(db.LISTING_KEY) or {}
    pending = dict(state.get("pending", {}))
    confirmed = dict(state.get("confirmed", {}))
    noted = set(state.get("noted") or [])
    conflicts: list = []
    error = None
    try:
        response = moex_client._HTTP_CLIENT.get(FEED, timeout=15)
        response.raise_for_status()
        for isin, rec in decisions(response.content, conflicts=conflicts).items():
            old = confirmed.get(isin) or pending.get(isin)
            if old and int(old["url"].split("/n")[-1]) >= int(rec["url"].split("/n")[-1]):
                continue
            confirmed.pop(isin, None)
            pending[isin] = rec
    except Exception as exc:
        error = exc  # ранее полученные решения всё равно проверяем
    held = {str(p.get("isin") or "").upper(): p for p in db.get_portfolio(include_delisted=True)}
    new_conflicts = []
    for conflict in conflicts:
        url = conflict.get("url")
        matched = sorted(set(conflict.get("isins") or []) & held.keys())
        if matched and url not in noted:
            noted.add(url)
            new_conflicts.append((matched, conflict["exclude"], conflict["stop"], url))
    iss_failed = []
    for isin in sorted(held.keys() & pending.keys()):
        rec = pending[isin]
        if rec["from"] > today.isoformat() or isin in confirmed:
            continue
        secid = str(held[isin].get("secid") or isin).strip().upper()
        try:
            last = (moex_client._last_listing_day(isin, today) if secid == isin else
                    moex_client._last_listing_day(isin, today, secid=secid))
        except Exception as exc:  # noqa: BLE001
            iss_failed.append(f"{isin}: {type(exc).__name__}")
            continue
        if last and last < today.isoformat():
            # Не исключаем задним числом за период действующего технического режима.
            effective = max(rec["from"], (date.fromisoformat(last) + timedelta(days=1)).isoformat())
            confirmed[isin] = {**rec, "from": effective, "decision_from": rec["from"],
                               "listed_till": last, "checked": today.isoformat()}
    db.set_state(db.LISTING_KEY, {
        "confirmed": confirmed,
        "pending": {k: v for k, v in pending.items() if k not in confirmed},
        "noted": sorted(noted),
    })
    if error:
        raise error
    if iss_failed:
        raise RuntimeError("ISS листинга: " + ", ".join(iss_failed))
    if new_conflicts:
        parts = [f"{','.join(isins)} ({exc_d} ≠ {stop_d})" for isins, exc_d, stop_d, _ in new_conflicts]
        raise ValueError("Расхождение дат листинга: " + "; ".join(parts))
    return len(confirmed)
