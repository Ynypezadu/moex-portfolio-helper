"""Лента официальных раскрытий компаний (существенные факты) — ещё один источник новостей агента.

Источник — «Сообщения за дату» АЗИПИ (e-disclosure.azipi.ru): с декабря 2022 там общая лента всех компаний
рынка, с ИНН и временем публикации до секунды. e-disclosure.ru (Интерфакс) закрыт для программ капчей —
его не трогаем. Бережно: robots.txt АЗИПИ просит не чаще 1 запроса в 15 секунд; при 429/403 — пауза на 6 часов.

Что делает опрос (раз в 10 минут):
1. Сохраняет все новые сообщения сырыми (таблица disclosures в файле сырых новостей): время, ИНН, эмитент, заголовок.
2. Отмечает сообщения по бумагам портфеля и идей агента (ИНН → бумага через справочник ISS Мосбиржи)
   и скачивает их текст — такие попадают в общий пул новостей агента (news_radar.fetch_russian_market_news):
   оттуда в анкеты, разбор портфеля и идеи.
3. В Telegram — коротко и только существенное по бумагам портфеля: дивиденды, допэмиссия, сделки, отчётность,
   для облигаций ещё неисполнение обязательств. Не больше TG_PER_DAY в сутки.
"""
from __future__ import annotations

import gzip
import html
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

import db
from learning import DEFAULT_PRICE_MIN
from moex_client import _clean_float
from plain_text import bond_default_todo

SOURCE = "Раскрытия"
HOST = "https://e-disclosure.azipi.ru"
UA = {"User-Agent": "Mozilla/5.0 (compatible; AutemnAgent/1.0; personal investor research)"}
PAUSE = 15.0               # Crawl-delay из robots.txt АЗИПИ
MAX_PAGES = 10             # за один опрос: 10 страниц по 10 сообщений
MAX_BODIES = 8             # текстов за один опрос (только по нашим бумагам)
BACKOFF_HOURS = 6          # сайт попросил притормозить — молчим столько
TG_PER_DAY = 5
INN_TTL_DAYS = 30
DISCLOSURE_TTL_DAYS = 90
FRESH_HOURS = 48           # сколько часов раскрытие живёт в пуле новостей агента
MSK = ZoneInfo("Europe/Moscow")

_paused_until: datetime | None = None

_SCHEMA = """
CREATE TABLE IF NOT EXISTS disclosures (
    msg_id INTEGER PRIMARY KEY,
    published TEXT NOT NULL,
    org TEXT,
    inn TEXT,
    title TEXT NOT NULL,
    event_date TEXT,
    url TEXT NOT NULL,
    secid TEXT,
    interest INTEGER NOT NULL DEFAULT 0,
    holding INTEGER NOT NULL DEFAULT 0,
    body_gz BLOB,
    tg_kind TEXT,
    tg_sent INTEGER NOT NULL DEFAULT 0,
    first_seen_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_disclosures_inn ON disclosures(inn, published);
CREATE INDEX IF NOT EXISTS idx_disclosures_interest ON disclosures(interest, published);
CREATE INDEX IF NOT EXISTS idx_disclosures_first_seen ON disclosures(first_seen_at);
CREATE TABLE IF NOT EXISTS disclosure_body_retry (
    msg_id INTEGER PRIMARY KEY,
    retry_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS disclosure_scan_pending (
    day TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS issuer_inn (
    code TEXT PRIMARY KEY,
    inn TEXT,
    checked_at TEXT NOT NULL
);
"""

_schema_done: dict[str, tuple[int, int] | None] = {}  # путь -> (st_dev, st_ino): повторно DDL при замене файла по тому же пути

ITEM = re.compile(
    r'<div class="date">\s*(\d\d\.\d\d\.\d{4} \d\d:\d\d:\d\d)\s*</div>.*?<a href="(/messages/(\d+)/[^"]*)"[^>]*>(.*?)</a>'
    r'.*?Организация:\s*<b>(.*?)</b>.*?ИНН организации:\s*<b>(\d*)</b>'
    r'(?:(?:(?!<div class="date">).)*?Дата события:\s*<b>([\d.]*)</b>)?',
    re.S)


def _path(path: Path | str | None = None) -> Path:
    return Path(path) if path else db.raw_news_path()


def _conn(path: Path | str | None = None) -> sqlite3.Connection:
    p = _path(path)
    c = sqlite3.connect(p, timeout=30.0)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA busy_timeout=30000")
    key = str(p)
    try:
        st = p.stat()
        ident: tuple[int, int] | None = (st.st_dev, st.st_ino)
    except OSError:
        ident = None
    if _schema_done.get(key) != ident:
        c.executescript(_SCHEMA)
        _schema_done[key] = ident
    return c


def _clean(s: str | None) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def parse_day(page: str) -> list[dict[str, Any]]:
    """Сообщения со страницы «Сообщения за дату» (новые сверху)."""
    out = []
    for ts, href, mid, title, org, inn, ev in ITEM.findall(page.split('class="messages-subjects"', 1)[-1]):
        t = datetime.strptime(ts, "%d.%m.%Y %H:%M:%S").replace(tzinfo=MSK)
        out.append({"msg_id": int(mid), "published": t.astimezone(timezone.utc).isoformat(), "title": _clean(title), "org": _clean(org),
                    "inn": inn or None, "event_date": ev or None, "url": HOST + html.unescape(href)})
    return out


def parse_body(page: str) -> str:
    """Текст сообщения: от заголовка до подвала сайта."""
    m = re.search(r"<h1>(.*)", page, re.S)
    text = m.group(1) if m else page
    text = re.split(r"©\s*20\d\d|<div class=\"footer|id=\"footer", text, maxsplit=1)[0]
    return _clean(re.sub(r"<br\s*/?>", "\n", text))[:20000]


def snippet(body: str, limit: int = 400) -> str:
    """Суть сообщения: раздел «Содержание сообщения», без шапки с реквизитами."""
    m = re.search(r"2\.\s*Содержание сообщения\.?\s*(.*)", body, re.S | re.I) or re.search(r"\b2\.1\.?\s*(.*)", body, re.S)
    text = (m.group(1) if m else body).strip()
    return text[:limit]


# ---------- что считается существенным для Telegram ----------

_NEGATED_DEFAULT_RE = re.compile(
    r"(?:случа\w*\s+неисполнени\w*[^.!?\n]{0,40}(?:не\s+выявлен|отсутству|нет)"
    r"|(?:неисполнени\w*|дефолт\w*|просрочк\w*)[^.!?\n]{0,40}(?:отсутству\w*|не\s+допущен\w*|не\s+выявлен\w*|не\s+зафиксирован\w*|нет\b)"
    r"|(?:отсутстви\w*|не\s+допущен\w*|нет)\s+(?:случа\w*\s+)?(?:неисполнени\w*|дефолт\w*|просрочк\w*)"
    r"|обязательств\w*[^.!?\n]{0,40}исполнен\w*\s+в\s+полном\s+объ[её]ме)"
)


def tg_kind(title: str, body: str, is_bond: bool = False) -> str | None:
    t, b = title.lower(), body.lower()
    hay = t + " " + b[:3000]
    m = re.search(r"неисполнени|дефолт|просрочк", hay)
    if m and (is_bond or "обязательств" in t):
        # Не шлём ложную срочную тревогу, если все упоминания — в отрицательном контексте в пределах того же предложения
        has_real = False
        for hit in re.finditer(r"неисполнени|дефолт|просрочк", hay):
            left = hay.rfind(".", max(0, hit.start() - 120), hit.start())
            left = max(left, hay.rfind("\n", max(0, hit.start() - 120), hit.start()))
            right_dot = hay.find(".", hit.end(), min(len(hay), hit.end() + 120))
            right_nl = hay.find("\n", hit.end(), min(len(hay), hit.end() + 120))
            ends = [p for p in (right_dot, right_nl) if p >= 0]
            right = min(ends) if ends else min(len(hay), hit.end() + 120)
            sentence = hay[left + 1: right]
            if not _NEGATED_DEFAULT_RE.search(sentence):
                has_real = True
                break
        if has_real:
            return "неисполнение обязательств"
    if "облигац" in t:
        return None
    if re.search(r"(определ|фиксац)\w* лиц|лица, имеющие право|лиц, имеющих право", t) and "дивиденд" in b:
        return "дивиденды"
    if re.search(r"решения? (совета директоров|наблюдательного совета|общих собраний|единственного акционера)", t) \
            and re.search(r"дивиденд", b):
        return "дивиденды"
    # Только по заголовку: в теле любых сообщений (например, о рейтинге) бывает «номер дополнительного выпуска»
    if re.search(r"дополнительн\w* (выпуск|акци)|преимущественного права|решения о размещении|размещени\w* (акци|ценных)", t) \
            and not is_bond and "облигац" not in t and "рейтинг" not in t:
        return "допэмиссия"
    if re.search(r"существенной сделки|заинтересованност|приобретение голосующих акций другого|"
                 r"собственных голосующих акций|обязательного предложения|добровольного предложения", t):
        return "сделка"
    if re.search(r"финансовые результаты|операционные результаты", t) or \
            (re.search(r"раскрытие в (сети )?интернет", t) and re.search(r"бухгалтерск|консолидированн|мсфо|отчет", b)):
        return "отчётность"
    return None


# ---------- наши бумаги: ИНН через ISS ----------

def _iss_inn(code: str) -> str | None:
    base = "https://iss.moex.com/iss"
    d = httpx.get(f"{base}/securities/{code}.json", params={"iss.only": "description"}, timeout=20).json()
    m = {r[0]: r[2] for r in d["description"]["data"]}
    if not m.get("EMITTER_ID"):
        return None
    e = httpx.get(f"{base}/emitters/{m['EMITTER_ID']}.json", timeout=20).json()["emitter"]
    row = dict(zip(e["columns"], e["data"][0])) if e["data"] else {}
    return row.get("INN") or None


def interest_map(path: Path | str | None = None) -> tuple[dict[str, str], set[str], set[str]]:
    """ИНН → бумага для портфеля и идей агента за 30 дней; множества ИНН держателя и ИНН облигаций."""
    portfolio = db.get_portfolio()
    held_bonds = db.get_held_bonds()
    codes: dict[str, tuple[str, bool, bool, int]] = {}   # код → (подпись, держим ли, облигация ли, приоритет)
    for p in portfolio:
        is_bond = p.get("sec_type") != "stock"
        code = p.get("secid") if not is_bond and p.get("secid") else p.get("isin")
        if code:
            price = _clean_float(p.get("live_price") or p.get("report_price"))
            dead_bond = is_bond and ((p.get("isin") or "").upper() in held_bonds or (price is not None and price < DEFAULT_PRICE_MIN))
            # Приоритет для by_inn: живая облигация (3) > акция в портфеле (2) > дефолтная облигация (1) > тикер из идей (0)
            prio = 3 if (is_bond and not dead_bond) else (2 if not is_bond else 1)
            prev = codes.get(code)
            if prev is None or prio > prev[3]:
                codes[code] = (p.get("secid") or p.get("name") or code, True, is_bond, prio)
    for code in db.get_recent_tickers(days=30):
        codes.setdefault(code, (code, False, False, 0))
    now = datetime.now(timezone.utc)
    inn_of: dict[str, str] = {}
    with closing(_conn(path)) as c:
        cache = {r["code"]: r for r in c.execute("SELECT * FROM issuer_inn")}
    updates = []
    for code in codes:
        row = cache.get(code)
        if row and row["inn"]:
            inn_of[code] = row["inn"]
        # Отрицательный ответ (ИНН не нашёлся) держим не 30 дней, а сутки: иначе одна неудачная попытка
        # на месяц отключает срочные раскрытия эмитента.
        ttl_days = INN_TTL_DAYS if (row and row["inn"]) else 1
        if row and (now - datetime.fromisoformat(row["checked_at"])).days < ttl_days:
            continue
        try:
            inn = _iss_inn(code)
        except Exception as exc:  # noqa: BLE001
            print(f"[disclosure] ИНН {code} не получен: {exc}")
            continue
        updates.append((code, inn, now.isoformat()))
        if inn:
            inn_of[code] = inn
        else:
            inn_of.pop(code, None)
    if updates:
        with closing(_conn(path)) as c, c:
            c.executemany("INSERT OR REPLACE INTO issuer_inn (code, inn, checked_at) VALUES (?,?,?)", updates)
    by_inn: dict[str, str] = {}
    by_inn_prio: dict[str, int] = {}
    held, bonds = set(), set()
    for code, inn in inn_of.items():
        label, hold, bond, prio = codes[code]
        if inn not in by_inn or prio > by_inn_prio[inn]:
            by_inn[inn] = label
            by_inn_prio[inn] = prio
        if hold:
            held.add(inn)
        if bond:
            bonds.add(inn)
    return by_inn, held, bonds


# ---------- опрос ----------

class Blocked(Exception):
    pass


def _get(client: httpx.Client, url: str) -> str:
    r = client.get(url)
    if r.status_code in (403, 429):
        raise Blocked(f"HTTP {r.status_code} ({r.headers.get('retry-after') or 'без Retry-After'})")
    r.raise_for_status()
    return r.text


def save(items: list[dict[str, Any]], by_inn: dict[str, str], held: set[str],
         path: Path | str | None = None, *, bonds: set[str] | None = None,
         observed_at: datetime | None = None) -> list[dict[str, Any]]:
    """Пишет новые сообщения как есть. Возвращает только новые."""
    observed_at = observed_at or datetime.now(timezone.utc)
    now = observed_at.isoformat(timespec="seconds")
    min_published = (observed_at - timedelta(days=DISCLOSURE_TTL_DAYS)).isoformat(timespec="seconds")
    new = []
    with closing(_conn(path)) as c, c:
        for it in items:
            if (it.get("published") or "") < min_published:
                continue  # старше 90-дневного окна приёма — не вставляем
            sec = by_inn.get(it["inn"] or "")
            cur = c.execute(
                "INSERT OR IGNORE INTO disclosures (msg_id, published, org, inn, title, event_date, url, secid, interest,"
                " holding, first_seen_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (it["msg_id"], it["published"], it["org"], it["inn"], it["title"], it["event_date"], it["url"],
                 sec, int(sec is not None), int((it["inn"] or "") in held), now))
            if cur.rowcount:
                new.append({**it, "secid": sec, "holding": (it["inn"] or "") in held})
            elif sec:
                # Сообщение уже сохранено, когда ИНН эмитента ещё не был известен (interest=0). Теперь знаем —
                # поднимаем метку, иначе срочное раскрытие по новой бумаге не уйдёт ни в Telegram, ни в обзор.
                changed = c.execute(
                    "UPDATE disclosures SET secid = CASE WHEN holding = 0 AND ? = 1 THEN ? ELSE COALESCE(secid, ?) END, interest = 1,"
                    " holding = CASE WHEN ? = 1 THEN 1 ELSE holding END"
                    " WHERE msg_id = ? AND (interest = 0 OR secid IS NULL OR holding = 0)",
                    (int(it["inn"] in held), sec, sec, int(it["inn"] in held), it["msg_id"]),
                )
                if changed.rowcount and it["inn"] in held:
                    cached = c.execute("SELECT body_gz FROM disclosures WHERE msg_id=? AND tg_sent=0",
                                       (it["msg_id"],)).fetchone()
                    if cached and cached[0]:
                        from offer_evidence import local_body
                        body = local_body(cached[0])
                        if not body:
                            continue
                        kind = tg_kind(it["title"], body, it["inn"] in (bonds or set()))
                        c.execute("UPDATE disclosures SET tg_kind=? WHERE msg_id=?", (kind, it["msg_id"]))
        # Тексты раскрытий АЗИПИ (body_gz) для бумаг портфеля/интереса весят ~3,3 МБ/мес и содержат цифры оферт и исков,
        # поэтому не обнуляются по TTL (в отличие от RSS news_raw.description_gz).
    return new


def relink_recent(by_inn: dict[str, str], held: set[str], path: Path | str | None = None,
                  *, hours: int = FRESH_HOURS, now: datetime | None = None, bonds: set[str] | None = None) -> int:
    """Если ИНН стал известен позже, найти пропущенные страницы в локальной ленте за 48 часов."""
    inns = [inn for inn in by_inn if str(inn).isdigit() and len(str(inn)) in (10, 12)]
    if not inns:
        return 0
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    since = (now - timedelta(hours=hours)).isoformat()
    with closing(_conn(path)) as c:
        marks = ",".join("?" for _ in inns)
        rows = [dict(r) for r in c.execute(
            "SELECT msg_id, published, org, inn, title, event_date, url, secid, interest, holding "
            f"FROM disclosures WHERE inn IN ({marks}) AND first_seen_at>=? AND published BETWEEN ? AND ? "
            "AND (interest=0 OR secid IS NULL OR holding=0)", (*inns, since, since, now.isoformat()))
            if not r["interest"] or r["secid"] is None or r["inn"] in held]
    if rows:
        # Используем тот же путь, что при повторном получении страницы, включая дедуп срочных сообщений.
        save(rows, by_inn, held, path, bonds=bonds, observed_at=now)
    return len(rows)


def _guard(kind: str, why: str = "") -> None:
    """Отметка сторожу данных (data_guard); его сбой опросу не мешает."""
    try:
        import data_guard
        getattr(data_guard, kind)("azipi", *([why] if why else []))
    except Exception:  # noqa: BLE001
        pass


def _send_pending(path: Path | str | None) -> None:
    try:
        send_telegram(path)
    except Exception as exc:  # noqa: BLE001
        print(f"[disclosure] Telegram: {db.scrub_secrets(str(exc))}")


def poll(client: httpx.Client | None = None, path: Path | str | None = None,
         maps: tuple[dict[str, str], set[str], set[str]] | None = None) -> int:
    """Один опрос ленты. Возвращает число новых сообщений."""
    global _paused_until
    now = datetime.now(timezone.utc)
    if _paused_until and now < _paused_until:
        _send_pending(path)
        return 0
    by_inn, held, bonds = maps if maps is not None else interest_map(path)
    own = client is None
    client = client or httpx.Client(timeout=40.0, headers=UA, follow_redirects=True)
    total = 0
    parsed = 0
    date_marks = 0
    try:
        today = now.astimezone(MSK)
        yesterday = today - timedelta(days=1)
        with closing(_conn(path)) as c, c:
            c.execute("DELETE FROM disclosure_scan_pending WHERE day < ?", (yesterday.date().isoformat(),))
            pending = {row["day"] for row in c.execute("SELECT day FROM disclosure_scan_pending")}
        days = [today]
        if today.hour < 1 or yesterday.date().isoformat() in pending:
            days.append(yesterday)
        for d in days:
            day = d.date().isoformat()
            with closing(_conn(path)) as c, c:
                c.execute("INSERT OR IGNORE INTO disclosure_scan_pending(day) VALUES(?)", (day,))
            for page in range(1, MAX_PAGES + 1):
                q = f"?MESSAGE_BY_DAY={d:%d.%m.%Y}&PAGEN_2={page}" if page > 1 else ""
                page_html = _get(client, f"{HOST}/messages/list/day-{d:%d.%m.%Y}/{q}")
                date_marks += page_html.count('class="date"')
                items = parse_day(page_html)
                parsed += len(items)
                new = save(items, by_inn, held, path, bonds=bonds)
                total += len(new)
                # После обрыва уже сохранённые строки не доказывают, что более старые страницы тоже прочитаны.
                if len(items) < 10 or (day not in pending and len(new) < len(items)):
                    break
                time.sleep(PAUSE)
            with closing(_conn(path)) as c, c:
                c.execute("DELETE FROM disclosure_scan_pending WHERE day = ?", (day,))
            time.sleep(PAUSE)
        relink_recent(by_inn, held, path, now=now, bonds=bonds)
        fill_bodies(client, path, bonds)
        if date_marks and not parsed:
            # 200 OK, даты сообщений на странице есть, а разобрать не удалось ни одного: сменилась вёрстка.
            # Пустой день (выходной) даёт 0 марок — это «новых нет», а не мёртвая лента.
            _guard("suspect", "на странице есть сообщения, но ни одно не разобрано — возможно, сменилась вёрстка")
        else:
            _guard("ok")
    except Blocked as exc:
        _guard("fail", f"сайт просит притормозить: {exc}")
        _paused_until = now + timedelta(hours=BACKOFF_HOURS)
        scanned = now.astimezone(MSK).date()
        catchup_end = (datetime.combine(scanned + timedelta(days=1), datetime.min.time(), tzinfo=MSK)
                       + timedelta(hours=1))
        if _paused_until.astimezone(MSK) >= catchup_end:
            with closing(_conn(path)) as c, c:
                c.execute("INSERT OR IGNORE INTO disclosure_scan_pending(day) VALUES(?)",
                          (scanned.isoformat(),))
        print(f"[disclosure] сайт попросил притормозить: {exc}; пауза до {_paused_until:%H:%M} UTC")
    except Exception as exc:  # noqa: BLE001
        _guard("fail", f"опрос не удался: {type(exc).__name__}")
        print(f"[disclosure] опрос не удался: {exc}")
    finally:
        if own:
            client.close()
    if total:
        print(f"[disclosure] новых сообщений: {total}")
    _send_pending(path)
    return total


def fill_bodies(client: httpx.Client, path: Path | str | None, bonds: set[str]) -> int:
    """Тексты сообщений по нашим бумагам (новые сверху) и пометка «существенное для Telegram»."""
    now = datetime.now(timezone.utc)
    since = (now - timedelta(hours=FRESH_HOURS)).isoformat()
    with closing(_conn(path)) as c, c:
        c.execute("DELETE FROM disclosure_body_retry WHERE retry_at <= ?", (now.isoformat(),))
        rows = [dict(r) for r in c.execute(
            "SELECT d.msg_id, d.url, d.title, d.inn, d.holding FROM disclosures d "
            "LEFT JOIN disclosure_body_retry r ON r.msg_id = d.msg_id "
            "WHERE d.interest=1 AND d.body_gz IS NULL AND r.msg_id IS NULL "
            "AND d.first_seen_at >= ? ORDER BY d.published DESC LIMIT ?", (since, MAX_BODIES))]
    done = 0
    for r in rows:
        time.sleep(PAUSE)
        try:
            body = parse_body(_get(client, r["url"]))
        except httpx.HTTPError as exc:
            print(f"[disclosure] текст {r['msg_id']} не получен: {type(exc).__name__}")
            retry_at = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
            with closing(_conn(path)) as c, c:
                c.execute("INSERT OR REPLACE INTO disclosure_body_retry VALUES (?, ?)", (r["msg_id"], retry_at))
            continue
        kind = tg_kind(r["title"], body, r["inn"] in bonds) if r["holding"] else None
        with closing(_conn(path)) as c, c:
            c.execute("UPDATE disclosures SET body_gz=?, tg_kind=? WHERE msg_id=?",
                      (gzip.compress(body.encode()), kind, r["msg_id"]))
        done += 1
    return done


# Простыми словами: что значит сообщение и нужно ли что-то делать
PLAIN = {
    "дивиденды": "Решение о дивидендах. Если держите акцию на дату отсечки, дивиденд придёт сам — делать ничего не нужно.",
    "допэмиссия": "Компания выпускает новые акции: доля каждого акционера уменьшается, цена после такого часто падает. "
                  "Стоит посмотреть, не продать ли.",
    "сделка": "Компания сообщила о крупной сделке (кредит, покупка, продажа, договор со «своими» компаниями). "
              "Обычно ничего делать не нужно — сообщение для сведения.",
    "отчётность": "Вышла отчётность компании. Делать ничего не нужно.",
    "неисполнение обязательств": "⚠️ Компания не заплатила вовремя по своим долгам. Для облигаций это серьёзно — "
                                 "проверьте позицию и не докупайте.",
}
# Где действие может понадобиться даже без пересказа нейросети
ACT_KINDS = {"допэмиссия", "неисполнение обязательств"}
# Держателю облигации важны только неплатежи; сделки и отчёты эмитента облигаций — шум
BOND_KINDS = {"неисполнение обязательств"}


def _plain(org: str, paper: str, what: str, kind: str, title: str, body: str) -> str | None:
    """Пересказ раскрытия дешёвой моделью: одна-две фразы и что делать. None — нейросеть не ответила."""
    try:
        import llm_usage
        from agent_brain import MODEL_FLASH, _call_llm_json, _llm_available
        if not _llm_available() or llm_usage.skip_if_budget_exceeded():
            return None
        answer = _call_llm_json(
            "Ты объясняешь начинающему частному инвестору официальное сообщение компании. Пиши по-русски, "
            "просто, без юридических слов. Не выдумывай того, чего нет в тексте. Не советуй покупать или "
            "продавать бумаги — пиши только, нужно ли действие по самому событию (подать заявку, ждать выплату) "
            "или ничего делать не нужно. Ответ строго JSON.",
            f"Компания: {org}. У инвестора есть её {what} {paper}.\nЗаголовок: {title}\n"
            f"Текст (начало): {snippet(body, 1800)}\n\n"
            '{"суть": "1–2 коротких предложения: что произошло, с цифрами, если они важны", '
            '"что_делать": "до 10 слов: нужно ли инвестору что-то делать", '
            '"нужно_действие": true, если инвестору стоит что-то сделать или проверить '
            '(неплатёж по долгам, выпуск новых акций, выкуп или оферта с подачей заявки, отмена дивиденда); '
            'false, если сообщение только для сведения}',
            MODEL_FLASH, temperature=0.0)
        if isinstance(answer, dict) and answer.get("суть"):
            if answer.get("нужно_действие") is False:
                return ""  # только для сведения — в Telegram не шлём (в новостях агента и деле эмитента оно есть)
            return f"{str(answer['суть']).strip()}\n👉 {str(answer.get('что_делать') or '').strip()}".strip()
    except Exception as exc:  # noqa: BLE001
        print(f"[disclosure] пересказ не удался: {exc}")
    return None


def _org(name: str | None) -> str:
    name = re.sub(r"^(Публичное|Непубличное)?\s*акционерное общество|^Общество с ограниченной ответственностью",
                  "", name or "", flags=re.I).strip()
    name = re.sub(r'^"?Нефтяная компания\s*', "", name).replace('"', "").strip(" «»")  # «"НК "Роснефть"» → Роснефть
    return name or "Компания"


def send_telegram(path: Path | str | None = None) -> int:
    """Важное по бумагам портфеля. Несколько одинаковых сообщений одной компании за раз — одно письмо."""
    import tg_notifier
    day_ago = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    fresh = (datetime.now(timezone.utc) - timedelta(hours=FRESH_HOURS)).isoformat()
    with closing(_conn(path)) as c:
        # Неисполнение обязательств в лимит не входит: такое сообщение уходит всегда
        sent_today = c.execute("SELECT COUNT(DISTINCT COALESCE(inn, secid) || tg_kind || substr(published, 1, 13)) "
                               "FROM disclosures WHERE tg_sent=1 AND first_seen_at >= ? "
                               "AND tg_kind != 'неисполнение обязательств'", (day_ago,)).fetchone()[0]
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM disclosures WHERE tg_kind IS NOT NULL AND tg_sent=0 AND first_seen_at >= ? "
            "ORDER BY published", (fresh,))]
        inn_by_code = {r["code"]: r["inn"] for r in c.execute("SELECT code, inn FROM issuer_inn WHERE inn IS NOT NULL")} if rows else {}
    names, stocks = {}, {}
    for p in db.get_portfolio():
        if p.get("sec_type") == "stock":
            inn = inn_by_code.get(p.get("secid") or p.get("isin"))
            if inn:
                stocks[inn] = p
        for k in (p.get("secid"), p.get("isin"), p.get("name")):
            if k:
                names[k] = p
    groups: dict[tuple, list[dict[str, Any]]] = {}
    for r in rows:
        groups.setdefault((r["inn"] or r["secid"], r["tg_kind"]), []).append(r)
    held = db.get_held_bonds()
    sent = total = 0
    for (_, kind), group in groups.items():
        ids = [g["msg_id"] for g in group]
        item = names.get(group[0]["secid"]) or {}
        if kind not in BOND_KINDS:
            item = stocks.get(group[0]["inn"], item)
        is_bond = item.get("sec_type") in ("bond", "eurobond")
        if is_bond and kind not in BOND_KINDS:
            _mark(path, ids, 2)  # 2 — сознательно не отправлено (шум для держателя облигации)
            continue
        price = _clean_float(item.get("live_price") or item.get("report_price"))
        if is_bond and ((item.get("isin") or "").upper() in held or (price is not None and price < DEFAULT_PRICE_MIN)):
            # 4 — бумага уже в дефолте или её держат после дефолта («Оставить»): тревоги не нужны (решение 11.11).
            # Так 11.11 пришло сообщение о неплатеже «Вератека» по другому выпуску, хотя ВЕРАТЕК-01 стоит 2% номинала
            _mark(path, ids, 4)
            continue
        if kind != "неисполнение обязательств" and sent_today + sent >= TG_PER_DAY:
            continue  # не break: дальше в очереди может стоять дефолт, он лимитом не блокируется
        r = group[-1]
        paper = item.get("name") or r["secid"]
        what = "облигация" if is_bond else "акция"
        body = gzip.decompress(r["body_gz"]).decode() if r["body_gz"] else ""
        org = _org(r["org"])
        # Пересказ Flash; если нейросеть не ответила — заготовка по типу сообщения
        plain = _plain(org, paper, what, kind, r["title"], body)
        if plain == "" and kind != "неисполнение обязательств":
            _mark(path, ids, 3)  # 3 — Flash: делать ничего не нужно, не беспокоим
            continue
        if not plain:
            if kind not in ACT_KINDS:
                _mark(path, ids, 3)  # нейросеть не ответила, а по заготовке делать нечего — не шлём
                continue
            plain = f"{r['title']}\n{snippet(body, 250)}\n\n{PLAIN.get(kind, '')}".strip()
        if is_bond and kind == "неисполнение обязательств":
            # По облигации — факт и конкретное действие по цене бумаги, без «проверьте позицию»
            fact = plain.split("\n👉", 1)[0] if "\n👉" in plain else r["title"]
            plain = f"{fact.strip()}\n👉 {bond_default_todo(price).removeprefix('Что делать: ')}"
        # Коротко для телефона (решение пользователя 09.11): без «Фона» из сырых заголовков, ссылка — без превью
        text = f"📄 {org} — ваша {what} {paper}\n{plain}\n{r['url']}"
        urgent = kind == "неисполнение обязательств"
        if urgent:
            if tg_notifier.send_telegram_text(text):
                _mark(path, ids, 1)
                total += 1
        elif _daily_digest_enabled(tg_notifier):
            if tg_notifier.queue_text(text):
                _mark(path, ids, 1)
                total += 1
                sent += 1  # в дневной лимит идут только обычные сообщения
        else:
            _mark(path, ids, 2)  # сводка дня выключена — только на сайт, в мёртвую очередь не копим
    return total


def _daily_digest_enabled(tg_notifier: Any) -> bool:
    import sys
    app_mod = sys.modules.get("app")
    if app_mod is not None and hasattr(app_mod, "TG_DAILY_DIGEST_ENABLED"):
        return bool(app_mod.TG_DAILY_DIGEST_ENABLED)
    return bool(getattr(tg_notifier, "DAILY_DIGEST_ENABLED", False))


def _mark(path: Path | str | None, ids: list[int], value: int) -> None:
    with closing(_conn(path)) as c, c:
        c.executemany("UPDATE disclosures SET tg_sent=? WHERE msg_id=?", [(value, i) for i in ids])


# ---------- для пула новостей агента ----------

def news_items(hours: int = FRESH_HOURS, path: Path | str | None = None) -> list[dict[str, Any]]:
    """Свежие раскрытия по бумагам портфеля и идей — в формате новостей news_radar. Без сети."""
    p = _path(path)
    if not p.exists():
        return []
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    try:
        with closing(_conn(p)) as c:
            rows = [dict(r) for r in c.execute(
                "SELECT * FROM disclosures WHERE interest=1 AND published >= ? ORDER BY published DESC", (since,))]
    except sqlite3.Error as exc:
        print(f"[disclosure] пул не прочитан: {exc}")
        return []
    out = []
    for r in rows:
        body = gzip.decompress(r["body_gz"]).decode() if r["body_gz"] else ""
        t = datetime.fromisoformat(r["published"]).astimezone(MSK)
        # Время в начале заголовка: у одной компании «Решения совета директоров» бывают часто, а заголовок — ключ анкеты
        out.append({"title": f"Раскрытие {t:%d.%m %H:%M} — {r['org']} ({r['secid']}): {r['title']}",
                    "description": snippet(body, 500),
                    "link": r["url"], "source": SOURCE, "published": r["published"]})
    return out


def run() -> None:
    """Плановая задача (раз в 10 минут)."""
    poll()


if __name__ == "__main__":
    print("новых:", poll())
