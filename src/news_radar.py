"""Сборщик лидеров рынка РФ и финансовых новостей."""
from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from typing import Any

import httpx

from moex_client import (
    BASE_URL,
    MoexError,
    _as_list,
    _clean_float,
    _get_json,
    get_currency_rate,
    get_moex_index_change,
)

SHARES_BOARD_URL = f"{BASE_URL}/engines/stock/markets/shares/boards/TQBR/securities.json"
BONDS_BOARD_URL = f"{BASE_URL}/engines/stock/markets/bonds/boards/TQOB/securities.json"

RSS_SOURCES = [
    ("ЦБ РФ", "https://cbr.ru/rss/eventrss"),
    ("Финам Компании", "https://www.finam.ru/analysis/conews/rsspoint/"),
    ("Smart-Lab", "https://smart-lab.ru/rss/"),
    ("Интерфакс", "https://www.interfax.ru/rss.asp"),
    ("Ведомости", "https://www.vedomosti.ru/rss/rubric/finance"),
    ("Коммерсант Финансы", "https://www.kommersant.ru/RSS/section-economics.xml"),
    ("РБК", "https://rssexport.rbc.ru/rbcnews/news/30/full.rss"),
    # Новости компаний и сырья — то, из чего получаются косвенные идеи (отбор 2026-11-04)
    ("Коммерсант Бизнес", "https://www.kommersant.ru/RSS/section-business.xml"),
    ("Ведомости Бизнес", "https://www.vedomosti.ru/rss/rubric/business"),
    ("Прайм", "https://1prime.ru/export/rss2/index.xml"),
]

GEOPOLITICS_RSS_SOURCES = [
    ("Коммерсант Мир", "https://www.kommersant.ru/RSS/section-world.xml"),
    ("Коммерсант Политика", "https://www.kommersant.ru/RSS/section-politics.xml"),
    ("ТАСС", "https://tass.ru/rss/v2.xml"),
    ("РИА Новости", "https://ria.ru/export/rss2/archive/index.xml"),
]

# Ленты, которые и так целиком про экономику и рынки — их не фильтруем по теме
FINANCE_ONLY_SOURCES = {"ЦБ РФ", "Финам Компании", "Smart-Lab", "Ведомости"}

# Сколько часов новость считается свежей. ЦБ публикует реже, но его события важнее
MAX_AGE_HOURS = 48
MAX_AGE_HOURS_BY_SOURCE = {"ЦБ РФ": 96}

# Признаки экономической новости (начала слов)
FINANCE_KEYWORDS = (
    "ставк", "цб ", "банк", "акци", "облигац", "дивиденд", "бирж", "рынок", "рынк", "инфляц", "ввп", "бюджет",
    "налог", "нефт", "газ", "рубл", "курс", "выручк", "прибыл", "убыт", "отчетн", "мсфо", "рсбу", "кредит",
    "ипотек", "экспорт", "импорт", "санкц", "пошлин", "долг", "дефолт", "рейтинг", "инвест", "капитал",
    "размещен", "купон", "оферт", "сделк", "слияни", "поглощ", "ipo", "spo", "минфин", "офз", "экономик",
    "производств", "добыч", "цен ", "цены", "тариф", "валют", "доллар", "юан", "золот", "металл", "уголь",
    "зерн", "урожа", "компани", "холдинг", "госкорпорац", "росатом", "сбер", "втб", "газпром", "лукойл",
)
# Явно не про экономику — даже если случайно встретилось подходящее слово
NOT_FINANCE_KEYWORDS = (
    "убийств", "убил", "задержан", "приговор", "дтп", "пожар", "футбол", "хоккей", "матч", "олимпи",
    "фильм", "концерт", "актер", "актрис", "певиц", "погод", "снегопад", "потрошител",
)

# Геополитика: только конкретные маркеры. Общие слова («рост», «россия», «встреча») убраны —
# с ними фильтр пропускал почти любую новость
GEOPOLITICAL_KEYWORDS = {
    "escalation": [
        "санкци", "эскалаци", "войн", "удар", "обстрел", "ракет", "дрон", "беспилотн", "теракт", "мобилизац",
    ],
    "deescalation": [
        "переговор", "перемири", "мирн", "разрядк", "урегулир", "посредни",
    ],
    "macro": [
        "ставк", "цб", "бюджет", "налог", "пошлин", "инфляци", "дефолт", "кризис", "рецесси",
    ],
    "commodities": [
        "нефт", "газов", "газпром", "газопровод", "спг", "опек", "opec", "сырьев", "уран", "металлург",
    ],
}

def _local_name(tag: str) -> str:
    """Убирает XML-пространство имён из тега."""
    if tag.startswith("{"):
        return tag.split("}", 1)[1]
    return tag


def _merge_board_data(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Сшивает securities и marketdata из ответа ISS по SECID."""
    securities = _as_list(data.get("securities", {}))
    marketdata = _as_list(data.get("marketdata", {}))
    md_by_secid = {row.get("SECID"): row for row in marketdata if row.get("SECID")}
    merged: list[dict[str, Any]] = []
    for sec in securities:
        secid = sec.get("SECID")
        if not secid:
            continue
        md = md_by_secid.get(secid, {})
        merged.append({**sec, **md})
    return merged


def _safe_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def fetch_market_movers(
    stocks_limit: int = 15, bonds_limit: int = 10
) -> dict[str, list[dict[str, Any]]]:
    """
    Возвращает топ ликвидных акций РФ (TQBR), ОФЗ (TQOB) и аномалии рынка.
    """
    result: dict[str, list[dict[str, Any]]] = {"top_stocks": [], "top_bonds": [], "anomalies": []}

    # --- акции ---
    try:
        data = _get_json(SHARES_BOARD_URL, params={"iss.meta": "off"})
        rows = _merge_board_data(data)
    except (httpx.HTTPError, MoexError) as exc:
        print(f"[news_radar] MOEX TQBR request failed: {exc}")
        rows = []

    stocks: list[dict[str, Any]] = []
    for row in rows:
        secid = row.get("SECID")
        shortname = row.get("SHORTNAME") or row.get("SECNAME") or secid
        if not secid or "ETF" in shortname.upper():
            continue
        isin = row.get("ISIN") or secid
        last = _clean_float(row.get("LAST")) or _clean_float(row.get("MARKETPRICE"))
        change_pct = _clean_float(row.get("LASTTOPREVPRICE"))
        volume = _safe_float(row.get("VALTODAY"))
        if last is None or not volume:
            continue
        stocks.append({
            "secid": secid,
            "isin": isin,
            "name": shortname,
            "sec_type": "stock",
            "price": round(last, 4),
            "price_change_pct": round(change_pct, 2) if change_pct is not None else None,
            "volume_rub": round(volume, 2),
        })

    stocks.sort(key=lambda x: x["volume_rub"] or 0, reverse=True)
    result["top_stocks"] = stocks[:stocks_limit]

    # --- ОФЗ ---
    try:
        data = _get_json(BONDS_BOARD_URL, params={"iss.meta": "off"})
        rows = _merge_board_data(data)
    except (httpx.HTTPError, MoexError) as exc:
        print(f"[news_radar] MOEX TQOB request failed: {exc}")
        rows = []

    bonds: list[dict[str, Any]] = []
    for row in rows:
        secid = row.get("SECID")
        shortname = row.get("SHORTNAME") or row.get("SECNAME") or secid
        isin = row.get("ISIN") or secid
        offer_date = row.get("OFFERDATE")
        if offer_date and str(offer_date).startswith("0000"):
            offer_date = None
        if not secid:
            continue
        if not _is_ofz(shortname, isin):
            continue
        if offer_date:
            continue
        last = _clean_float(row.get("LAST")) or _clean_float(row.get("MARKETPRICE"))
        if last is None:
            continue
        coupon_value = _clean_float(row.get("COUPONVALUE"))
        coupon_percent = _clean_float(row.get("COUPONPERCENT"))
        yield_pct = _clean_float(row.get("YIELD"))
        volume = _safe_float(row.get("VALTODAY"))
        bonds.append({
            "secid": secid,
            "isin": isin,
            "name": shortname,
            "sec_type": "bond",
            "price": round(last, 4),
            "coupon_value": round(coupon_value, 2) if coupon_value is not None else None,
            "coupon_percent": round(coupon_percent, 2) if coupon_percent is not None else None,
            "yield_pct": round(yield_pct, 2) if yield_pct is not None else None,
            "volume_rub": round(volume, 2) if volume else 0.0,
        })

    bonds.sort(key=lambda x: x["volume_rub"] or 0, reverse=True)
    result["top_bonds"] = bonds[:bonds_limit]

    # --- Аномалии рынка ---
    # Аномалии ищем среди 50 самых ликвидных акций — это примерно состав индекса МосБиржи,
    # на котором сигнал проверяется на истории; неликвид третьего эшелона не берём
    result["anomalies"] = _detect_market_anomalies(stocks[:50])

    return result


def _detect_market_anomalies(stocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Ищет акции, которые сильно противоречат индексу или идут с аномальным оборотом."""
    if not stocks:
        return []

    index_change = get_moex_index_change()  # None, если биржа не ответила: тогда сравнения с индексом нет
    avg_volume = sum(s["volume_rub"] for s in stocks) / len(stocks)
    anomalies: list[dict[str, Any]] = []

    for s in stocks:
        change = s.get("price_change_pct")
        volume = s.get("volume_rub") or 0
        if change is None:
            continue

        # Бумага идёт сильно против индекса
        against_index = index_change is not None and abs(change - index_change) >= 2.5
        # Или оборот заметно выше среднего
        high_volume = avg_volume > 0 and volume > avg_volume * 1.5

        if against_index or high_volume:
            anomalies.append({
                "secid": s["secid"],
                "isin": s["isin"],
                "name": s["name"],
                "sec_type": "stock",
                "price": s.get("price"),
                "price_change_pct": change,
                "volume_rub": volume,
                "index_change_pct": index_change,
                "signal": "against_index" if against_index else "high_volume",
            })

    # Ограничиваем 10 самыми яркими
    anomalies.sort(key=lambda x: abs(x["price_change_pct"] - (x["index_change_pct"] or 0)), reverse=True)
    return anomalies[:10]


def _is_ofz(shortname: str | None, isin: str | None) -> bool:
    """Проверяет, что бумага — ОФЗ."""
    name = f"{shortname or ''} {isin or ''}".upper()
    return "ОФЗ" in name or "OFZ" in name


def _parse_rss_date(text: str | None) -> str | None:
    if not text:
        return None
    text = text.strip()
    for fmt in ("%a, %d %b %Y %H:%M:%S %z", "%d %b %Y %H:%M:%S %z", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).isoformat()
        except ValueError:
            continue
    # Если часовой пояс в виде +0000 без двоеточия
    if len(text) >= 5 and text[-5] in "+-" and text[-4:].isdigit():
        text = text[:-2] + ":" + text[-2:]
        for fmt in ("%a, %d %b %Y %H:%M:%S %z", "%d %b %Y %H:%M:%S %z", "%Y-%m-%dT%H:%M:%S%z"):
            try:
                return datetime.strptime(text, fmt).isoformat()
            except ValueError:
                continue
    try:  # «Mon, 16 Nov 2026 10:00:00 GMT» и прочие обычные RSS-даты
        from email.utils import parsedate_to_datetime
        return parsedate_to_datetime(text).isoformat()
    except Exception:  # noqa: BLE001
        return None


RSS_PARSER_VER = "2"
RSS_DIAG_MAX_LEN = 200
RSS_STATUS_STATE_KEY = "news_radar:rss_status"
_VALID_FEED_ROOTS = frozenset({"rss", "feed", "rdf"})
_LAST_COLLECT_STATUS: dict[str, dict[str, Any]] = {}


def _clip_diag(msg: str) -> str:
    return re.sub(r"\s+", " ", str(msg or "")).strip()[:RSS_DIAG_MAX_LEN]


def _declared_xml_encoding(content: bytes) -> str | None:
    head = content.lstrip(b"\xef\xbb\xbf \t\r\n")[:256].decode("ascii", errors="ignore")
    if not head.startswith("<?xml"):
        return None
    m = re.search(r'encoding\s*=\s*["\']([A-Za-z0-9._-]+)["\']', head, re.I)
    return m.group(1) if m else None


def _looks_like_html(content: bytes) -> bool:
    head = content.lstrip(b"\xef\xbb\xbf \t\r\n")[:512].decode("latin-1", errors="ignore").lower()
    return any(mark in head for mark in ("<!doctype html", "<html", "<head", "<body"))


def _diagnose_parse_error(content: bytes, exc: Exception) -> str:
    if _looks_like_html(content):
        return _clip_diag(f"html_instead_of_xml: {exc}")
    enc = _declared_xml_encoding(content) or "utf-8"
    try:
        content.decode(enc)
    except LookupError:
        return _clip_diag(f"invalid_encoding ({enc}): unknown encoding")
    except UnicodeDecodeError as dec_exc:
        return _clip_diag(f"invalid_encoding ({enc}): {dec_exc}")
    return _clip_diag(f"xml_parse_error: {exc}")


def parse_rss_feed(
    content: bytes,
    source: str,
    max_per_source: int,
    raw: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Парсит один RSS/Atom-фид и возвращает статус, число строк, версию и ограниченную диагностику.
    Статусы: ok (есть записи), empty (валидный пустой канал), error (битый XML/HTML/кодировка/пустой ответ)."""
    items: list[dict[str, Any]] = []
    if not isinstance(content, (bytes, bytearray)) or not bytes(content).strip():
        return {
            "source": source,
            "status": "error",
            "item_count": 0,
            "picked_count": 0,
            "parser_ver": RSS_PARSER_VER,
            "diagnostic": "empty_payload",
            "items": items,
        }
    payload = bytes(content)
    try:
        root = ET.fromstring(payload)
    except (ET.ParseError, LookupError, ValueError) as exc:
        return {
            "source": source,
            "status": "error",
            "item_count": 0,
            "picked_count": 0,
            "parser_ver": RSS_PARSER_VER,
            "diagnostic": _diagnose_parse_error(payload, exc),
            "items": items,
        }

    root_tag = _local_name(root.tag).lower()
    if root_tag == "html":
        return {
            "source": source,
            "status": "error",
            "item_count": 0,
            "picked_count": 0,
            "parser_ver": RSS_PARSER_VER,
            "diagnostic": _clip_diag("html_instead_of_xml: root=<html>"),
            "items": items,
        }
    if root_tag not in _VALID_FEED_ROOTS:
        return {
            "source": source,
            "status": "error",
            "item_count": 0,
            "picked_count": 0,
            "parser_ver": RSS_PARSER_VER,
            "diagnostic": _clip_diag(f"unexpected_xml_root: <{root_tag}>"),
            "items": items,
        }

    # RSS 2.0: <channel><item>...  Atom: <feed><entry>...
    candidates: list[ET.Element] = []
    for elem in root.iter():
        tag = _local_name(elem.tag)
        if tag in ("item", "entry"):
            candidates.append(elem)

    parsed_count = 0
    for elem in candidates:
        data: dict[str, str] = {}
        for child in elem:
            tag = _local_name(child.tag)
            if child.text and child.text.strip():
                data[tag] = child.text.strip()
            elif tag == "link" and child.attrib.get("href"):
                data[tag] = child.attrib["href"].strip()
            else:
                data.setdefault(tag, "")

        title = data.get("title", "")
        description = data.get("description") or data.get("summary") or ""
        link = data.get("link") or data.get("id") or ""
        pub = data.get("pubDate") or data.get("published") or data.get("updated") or ""

        if not title:
            continue
        parsed_count += 1
        parsed_date = _parse_rss_date(pub)
        if raw is not None:
            raw.append({"source": source, "title": title, "link": link, "guid": data.get("guid") or data.get("id"),
                        "category": data.get("category"), "published_raw": pub,
                        "published": parsed_date, "description": description})
        if len(items) >= max_per_source:
            continue
        items.append({
            "title": title,
            "description": description[:500].replace("\n", " ") if description else "",
            "link": link,
            "source": source,
            "published": parsed_date,
        })

    if parsed_count > 0:
        status, diag = "ok", None
    elif not candidates:
        status, diag = "empty", None
    else:
        status, diag = "error", _clip_diag(f"items_without_title: {len(candidates)}")
    return {
        "source": source,
        "status": status,
        "item_count": parsed_count,
        "picked_count": len(items),
        "parser_ver": RSS_PARSER_VER,
        "diagnostic": diag,
        "items": items,
    }


def _extract_rss_items(content: bytes, source: str, max_per_source: int,
                       raw: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Парсит один RSS/Atom-фид. В raw (если передан) кладёт ВСЕ записи фида как есть — для сырого архива."""
    parsed = parse_rss_feed(content, source, max_per_source, raw)
    if parsed["status"] == "error":
        print(f"[news_radar] RSS parse error for {source} (v{parsed['parser_ver']}): {parsed['diagnostic']}")
    return parsed["items"]


def _text(item: dict[str, Any]) -> str:
    return f" {item.get('title', '')} {item.get('description', '')} ".lower().replace("ё", "е")


def is_finance_news(item: dict[str, Any]) -> bool:
    """Новость про экономику и рынки (а не криминал, спорт, культуру)."""
    text = _text(item)
    if any(k in text for k in NOT_FINANCE_KEYWORDS):
        return False
    return any(k in text for k in FINANCE_KEYWORDS)


def _is_fresh(item: dict[str, Any], now: datetime) -> bool:
    published = item.get("published")
    if not published:
        return True  # без даты не выбрасываем — ленты без дат редки
    try:
        moment = datetime.fromisoformat(published)
        if moment.tzinfo is None:
            moment = moment.astimezone()  # дата без пояса — считаем местным временем
        age = now - moment
    except (ValueError, TypeError):
        return True
    return age.total_seconds() <= MAX_AGE_HOURS_BY_SOURCE.get(item["source"], MAX_AGE_HOURS) * 3600


def _norm_pub_day(published: str | None) -> str:
    if not published:
        return ""
    s = str(published).strip()
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        parsed = _parse_rss_date(s)
        if not parsed:
            return ""
        dt = datetime.fromisoformat(parsed)
    return (dt.astimezone(timezone.utc) if dt.tzinfo else dt).date().isoformat()


def _dedupe(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Одна и та же новость из разных лент — один раз, но без склейки событий разных дат."""
    seen_links: set[str] = set()
    seen_by_title: dict[str, list[tuple[str, date | None]]] = {}
    out: list[dict[str, Any]] = []
    for item in items:
        title_key = " ".join(_text({"title": item.get("title")}).split())
        link = (item.get("link") or "").strip()
        if not title_key:
            if not link or link in seen_links:
                continue
            seen_links.add(link)
            out.append(item)
            continue
        src = clean_text(str(item.get("source") or "")).lower()
        day_str = _norm_pub_day(item.get("published"))
        pub_day = date.fromisoformat(day_str) if day_str else None
        is_dup = False
        for prev_src, prev_day in seen_by_title.get(title_key, ()):
            if pub_day is None or prev_day is None or pub_day == prev_day:
                is_dup = True
                break
            if prev_src and src and prev_src != src and abs((pub_day - prev_day).days) <= 1:
                is_dup = True
                break
        if is_dup:
            continue
        seen_by_title.setdefault(title_key, []).append((src, pub_day))
        out.append(item)
    return out


def balanced_pick(items: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """Берёт новости по кругу из разных источников (свежие первыми), а не просто самые свежие.
    Иначе лента, которая пишет чаще всех, вытесняет остальные — и важное (например, ЦБ) теряется."""
    by_source: dict[str, list[dict[str, Any]]] = {}
    for item in sorted(items, key=lambda x: x.get("published") or "", reverse=True):
        by_source.setdefault(item["source"], []).append(item)
    picked: list[dict[str, Any]] = []
    while len(picked) < limit and any(by_source.values()):
        for source in list(by_source):
            if by_source[source] and len(picked) < limit:
                picked.append(by_source[source].pop(0))
    return picked


def get_last_collect_status() -> dict[str, dict[str, Any]]:
    """Последний статус разбора RSS по источникам (из памяти текущего процесса)."""
    return {k: dict(v) for k, v in _LAST_COLLECT_STATUS.items()}


def _save_collect_status(statuses: list[dict[str, Any]]) -> None:
    if not statuses:
        return
    for st in statuses:
        _LAST_COLLECT_STATUS[st["source"]] = dict(st)
    try:
        import db

        def _merge(raw_state: Any) -> tuple[dict[str, Any], bool]:
            state = dict(raw_state) if isinstance(raw_state, dict) else {}
            for st in statuses:
                state[st["source"]] = dict(st)
            return state, True

        db.update_state(RSS_STATUS_STATE_KEY, _merge, default={})
    except Exception:  # noqa: BLE001
        pass


def _collect(
    sources: list[tuple[str, str]],
    per_source: int,
    *,
    report: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    raw: list[dict[str, Any]] = []
    statuses: list[dict[str, Any]] = []
    with httpx.Client(timeout=20.0, follow_redirects=True) as client:
        for source, url in sources:
            checked_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            try:
                r = client.get(url)
                r.raise_for_status()
                parsed = parse_rss_feed(r.content, source, per_source, raw)
                if parsed["status"] == "error":
                    print(f"[news_radar] RSS parse error for {source} (v{parsed['parser_ver']}): {parsed['diagnostic']}")
                items.extend(parsed["items"])
                statuses.append({
                    "source": source,
                    "status": parsed["status"],
                    "item_count": parsed["item_count"],
                    "picked_count": parsed["picked_count"],
                    "parser_ver": parsed["parser_ver"],
                    "diagnostic": parsed["diagnostic"],
                    "checked_at": checked_at,
                })
            except Exception as exc:  # noqa: BLE001
                diag = _clip_diag(f"fetch_error: {type(exc).__name__}: {exc}")
                print(f"[news_radar] source {source} ({url}) unavailable: {exc}")
                statuses.append({
                    "source": source,
                    "status": "error",
                    "item_count": 0,
                    "picked_count": 0,
                    "parser_ver": RSS_PARSER_VER,
                    "diagnostic": diag,
                    "checked_at": checked_at,
                })
    if report is not None:
        report.extend(statuses)
    _save_collect_status(statuses)
    try:
        # Сырой архив до всех фильтров и нейросети: время, когда агент впервые увидел новость
        import db
        db.save_raw_news(raw)
    except Exception as exc:  # noqa: BLE001
        print(f"[news_radar] сырой архив не сохранён: {exc}")
    return items


def clean_text(text: str | None) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text or ""))).strip()


def news_key(
    title: str | None,
    *,
    source: str | None = None,
    published: str | None = None,
    item_id: str | int | None = None,
) -> str:
    """Ключ новости: связывает идею из журнала с анкетой этой новости.
    Без source/published/item_id сохраняет прежний формат по заголовку;
    при передаче метаданных разделяет одинаковые заголовки разных дат, источников и ID."""
    base = clean_text(title).lower()
    parts: list[str] = []
    if source is not None and str(source).strip():
        parts.append(f"src={clean_text(str(source)).lower()}")
    if published is not None and str(published).strip():
        day = _norm_pub_day(published)
        parts.append(f"date={day or clean_text(str(published)).lower()[:32]}")
    if item_id is not None and str(item_id).strip():
        parts.append(f"id={clean_text(str(item_id)).lower()}")
    if not parts:
        return base
    return f"{base} | {' | '.join(parts)}"


def fetch_russian_market_news(limit: int = 30) -> list[dict[str, Any]]:
    """Финансовые новости РФ: свежие, по теме, без повторов, понемногу из каждого источника."""
    now = datetime.now().astimezone()
    items = [
        i for i in _collect(RSS_SOURCES, per_source=60)
        if _is_fresh(i, now) and (i["source"] in FINANCE_ONLY_SOURCES or is_finance_news(i))
    ]
    try:
        # Официальные раскрытия по бумагам портфеля и идей (собирает disclosure_feed раз в 10 минут, здесь без сети)
        import disclosure_feed
        items += disclosure_feed.news_items()
    except Exception as exc:  # noqa: BLE001
        print(f"[news_radar] раскрытия не добавлены: {exc}")
    return balanced_pick(_dedupe(items), limit)


def fetch_geopolitics_and_macro(limit: int = 25) -> dict[str, Any]:
    """
    Радар геополитики, макро и сырья.
    Возвращает отфильтрованные новости + снимок валют и индекса МосБиржи.
    """
    now = datetime.now().astimezone()
    items = [i for i in _collect(GEOPOLITICS_RSS_SOURCES, per_source=80) if _is_fresh(i, now) and _is_geopolitical(i)]

    # Макро-снимок
    macro = {
        "usdrub": get_currency_rate("USD"),
        "cnyrub": get_currency_rate("CNY"),
        "imoex_change_pct": get_moex_index_change(),
    }

    return {
        "news": balanced_pick(_dedupe(items), limit),
        "macro": macro,
    }


def _is_geopolitical(item: dict[str, Any]) -> bool:
    """True, если новость содержит конкретные геополитические/макро/сырьевые маркеры.
    Сравниваем с началом слов: иначе «газ» совпадал бы с «газетой»."""
    text = _text(item)
    if any(k in text for k in NOT_FINANCE_KEYWORDS):
        return False
    words = re.findall(r"[a-zа-я0-9+]+", text)
    return any(
        w.startswith(kw)
        for group in GEOPOLITICAL_KEYWORDS.values()
        for kw in group
        for w in words
    )


if __name__ == "__main__":
    print("=== Market movers ===")
    print(fetch_market_movers())
    print("\n=== Russian market news ===")
    for n in fetch_russian_market_news(limit=10):
        print(f"[{n['source']}] {n['title']}")
    print("\n=== Geopolitics & macro ===")
    geo = fetch_geopolitics_and_macro(limit=10)
    print("Macro:", geo["macro"])
    for n in geo["news"]:
        print(f"[{n['source']}] {n['title']}")
