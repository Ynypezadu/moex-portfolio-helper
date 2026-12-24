"""Сырой архив новостей Интерфакса — отдельно от любой разметки.
По аудитам docs/audits/history-archive-audit.md и docs/audits/history-archive-audit-2.md.

Что сохраняем и почему:
- каждый HTTP-запрос (attempts): время, статус, ошибка, Retry-After, длительность. Реальное число запросов видно;
- оглавления дней целиком (gzip) с кодировкой и нужными заголовками. Итог дня: ok (новости разобраны и их
  число совпало с числом блоков на странице), empty (сайт прямо пишет «Новостей за указанную дату нет»),
  error (всё прочее: сбой, незнакомая вёрстка, разобрано не всё). Каждое появление новости в оглавлении — listings;
- каждое скачивание статьи (fetches) с HTML, кодировкой и заголовками. Страница принимается, только если
  после перенаправлений это тот же сайт, тот же адрес и та же новость (mainEntityOfPage);
- разбор (parses) — неизменяемая запись на пару «скачанный HTML + версия разбора», с отдельным временем
  разбора. Повторный разбор ничего не переписывает, только добавляет записи новой версии;
- текст целиком: абзацы, подзаголовки, списки; таблицы отдельно. Вырезается только блок «Есть обновление»
  (aside.textMUpdate — ссылка на более позднюю новость, подсказка из будущего) и врезки «по теме» (related).
  Прочие aside сохраняются отдельно (other_asides). first_version_confirmed нет вовсе: архив НЕ доказывает,
  что это текст в момент публикации — при анализе считать все версии неподтверждёнными;
- карта сайта (sitemaps) — независимый список адресов, по нему проверяем, не пропущены ли новости.

Безопасность запуска: один загрузчик за раз (lock-файл), остановка при 429 (сайт просит притормозить),
при серии сбоев и при нехватке места на диске. Остановка — код выхода 2 и строка «ИТОГ: ОСТАНОВЛЕНО»,
завершение — код 0 и «ИТОГ: ЗАВЕРШЕНО». Каждый запуск записан в runs.

Запуск на Mac (база ~/Autemn-research/news_archive.db, можно прервать и продолжить):
    .venv/bin/python news_archive.py pilot                   # выборка дней 2019–2026 + отчёт
    .venv/bin/python news_archive.py scrape 2019-01-01 2019-12-31
    .venv/bin/python news_archive.py retry                   # статьи без успешного разбора
    .venv/bin/python news_archive.py reparse                 # разобрать сохранённый HTML заново, без интернета
    .venv/bin/python news_archive.py sitemap                 # скачать карту сайта (23 файла)
    .venv/bin/python news_archive.py sitemap-fill            # докачать новости из карты сайта, которых нет в оглавлениях
    .venv/bin/python news_archive.py report 2019-01-01 2019-12-31   # отчёт по КАЖДОЙ дате диапазона
    .venv/bin/python news_archive.py check                   # целостность базы
    .venv/bin/python news_archive.py backup ПУТЬ             # копия базы + проверка копии
"""
from __future__ import annotations

import fcntl
import gzip
import hashlib
import html
import json
import os
import random
import re
import shutil
import signal
import sqlite3
import sys
import time
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit

import httpx

DB = Path(os.environ.get("NEWS_ARCHIVE_DB", Path(__file__).resolve().parent / "Autemn-research" / "news_archive.db"))
SOURCE = "interfax"
HOST = "www.interfax.ru"
BASE = f"https://{HOST}"
PARSER_VER = "5"
STATUS_UNVERIFIED = "unverified"
UNVERIFIED_ERR = "идентичность не подтверждена: на странице нет page_item_id"
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/605.1.15 Safari/605.1.15"}
PAUSE = 0.3          # секунд между запросами — не нагружаем сайт; один поток
TRIES = 3            # запросов на один адрес за один заход (повтор только при сбое сети и 5xx)
MAX_REQUESTS = 6     # всего HTTP-запросов на статью за все запуски, дальше считаем потерянной
BACKOFF = (2, 8)
STOP_AFTER = 20      # столько неудач подряд — похоже на блокировку, останавливаемся
FRESH_DAYS = 2       # оглавления последних дней ещё дополняются — их перекачиваем
MIN_FREE_GB = 3.0    # меньше свободного места — останавливаемся
EMPTY_MARK = "Новостей за указанную дату нет"
KEEP_HEADERS = ("content-type", "content-length", "date", "last-modified", "etag", "retry-after", "cache-control")

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, cmd TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT,
    status TEXT, requests INTEGER, note TEXT
);
CREATE TABLE IF NOT EXISTS attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER, source TEXT NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL,
    url TEXT NOT NULL, at TEXT NOT NULL, http_status INTEGER, final_url TEXT, error TEXT, retry_after TEXT, ms INTEGER
);
CREATE INDEX IF NOT EXISTS attempts_key ON attempts(source, kind, key);
CREATE TABLE IF NOT EXISTS day_pages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL, day TEXT NOT NULL, url TEXT NOT NULL, fetched_at TEXT NOT NULL,
    http_status INTEGER, final_url TEXT, status TEXT NOT NULL, error TEXT,
    n_items INTEGER, sha256 TEXT, raw_gz BLOB, parser_ver TEXT
);
CREATE INDEX IF NOT EXISTS day_pages_day ON day_pages(source, day);
CREATE TABLE IF NOT EXISTS day_parses (
    day_page_id INTEGER NOT NULL REFERENCES day_pages(id), parser_ver TEXT NOT NULL, parsed_at TEXT NOT NULL,
    status TEXT NOT NULL, n_items INTEGER, n_blocks INTEGER, error TEXT,
    PRIMARY KEY (day_page_id, parser_ver)
);
CREATE TABLE IF NOT EXISTS items (
    source TEXT NOT NULL, item_id TEXT NOT NULL, day TEXT NOT NULL, list_time TEXT, path TEXT NOT NULL,
    list_title TEXT, first_listed_at TEXT NOT NULL,
    PRIMARY KEY (source, item_id)
);
CREATE TABLE IF NOT EXISTS listings (
    day_page_id INTEGER NOT NULL REFERENCES day_pages(id), parser_ver TEXT NOT NULL, item_id TEXT NOT NULL,
    list_time TEXT, path TEXT, title TEXT,
    PRIMARY KEY (day_page_id, parser_ver, item_id)
);
CREATE TABLE IF NOT EXISTS fetches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL, item_id TEXT NOT NULL, url TEXT NOT NULL, fetched_at TEXT NOT NULL,
    http_status INTEGER, final_url TEXT, status TEXT NOT NULL, error TEXT,
    sha256 TEXT, raw_gz BLOB, parser_ver TEXT
);
CREATE INDEX IF NOT EXISTS fetches_item ON fetches(source, item_id);
CREATE TABLE IF NOT EXISTS parses (
    fetch_id INTEGER NOT NULL REFERENCES fetches(id), parser_ver TEXT NOT NULL, parsed_at TEXT NOT NULL,
    source TEXT NOT NULL, item_id TEXT NOT NULL, status TEXT NOT NULL, error TEXT,
    text_sha256 TEXT, published_at TEXT, modified_at TEXT, section TEXT, page_item_id TEXT,
    title TEXT, lead TEXT, body TEXT,
    quote_tickers TEXT, tags TEXT, update_links TEXT, related TEXT, other_asides TEXT, tables TEXT, outside_p INTEGER,
    PRIMARY KEY (fetch_id, parser_ver)
);
CREATE INDEX IF NOT EXISTS parses_item ON parses(source, item_id, status);
CREATE TABLE IF NOT EXISTS sitemaps (
    url TEXT NOT NULL, fetched_at TEXT NOT NULL, http_status INTEGER, sha256 TEXT, raw_gz BLOB
);
-- Новости из карты сайта, которых нет ни в одном оглавлении дня (сайт их туда не вывел). Текст — в fetches/parses
CREATE TABLE IF NOT EXISTS extra_items (
    source TEXT NOT NULL, item_id TEXT NOT NULL, path TEXT NOT NULL, found_via TEXT NOT NULL, found_at TEXT NOT NULL,
    PRIMARY KEY (source, item_id)
);
-- Старая таблица версий (разбор v3). Больше не пишется: заменена parses, оставлена как была
CREATE TABLE IF NOT EXISTS versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL, item_id TEXT NOT NULL, fetch_id INTEGER NOT NULL REFERENCES fetches(id),
    text_sha256 TEXT NOT NULL, first_seen_at TEXT NOT NULL,
    published_at TEXT, modified_at TEXT, section TEXT,
    title TEXT, lead TEXT, body TEXT NOT NULL,
    quote_tickers TEXT, tags TEXT, update_links TEXT, outside_p INTEGER, tables TEXT,
    parser_ver TEXT NOT NULL, first_version_confirmed INTEGER NOT NULL DEFAULT 0,
    UNIQUE (source, item_id, text_sha256)
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    DB.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    for table in ("day_pages", "fetches"):
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for col in ("encoding", "headers"):
            if col not in cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(versions)")}
    for col, typ in (("outside_p", "INTEGER"), ("tables", "TEXT")):
        if col not in cols:
            conn.execute(f"ALTER TABLE versions ADD COLUMN {col} {typ}")
    conn.commit()
    return conn


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s))).strip()


def _headers(r: httpx.Response) -> str:
    return json.dumps({k: r.headers[k] for k in KEEP_HEADERS if k in r.headers}, ensure_ascii=False)


def _decode(raw: bytes, encoding: str | None) -> str:
    return raw.decode(encoding or "utf-8", "replace")


# ---------------------------------------------------------------- остановки
class Stop(Exception):
    """Причина остановить весь запуск: блокировка, просьба притормозить, нет места."""


class _Streak:
    """Неудачи подряд. Много подряд — сайт, скорее всего, нас не пускает: дальше качать бессмысленно."""
    def __init__(self) -> None:
        self.bad = 0

    def __call__(self, ok: bool) -> None:
        self.bad = 0 if ok else self.bad + 1
        if self.bad >= STOP_AFTER:
            raise Stop(f"{STOP_AFTER} неудач подряд — похоже на блокировку. Проверьте сайт вручную и запустите позже")


def _check_disk() -> None:
    free = shutil.disk_usage(DB.parent).free / 1e9
    if free < MIN_FREE_GB:
        raise Stop(f"свободно {free:.1f} ГБ < {MIN_FREE_GB} ГБ — освободите место")


class Session:
    """Запуск: HTTP-клиент, журнал каждого запроса, счётчик запросов, запись в runs."""
    def __init__(self, conn: sqlite3.Connection, cmd: str) -> None:
        self.conn, self.requests = conn, 0
        self.client = httpx.Client(headers=UA, follow_redirects=True)
        self.run_id = conn.execute("INSERT INTO runs (cmd, started_at) VALUES (?, ?)", (cmd, _now())).lastrowid
        conn.commit()

    def get(self, kind: str, key: str, url: str) -> tuple[httpx.Response | None, str | None]:
        """Повторяет при сетевой ошибке и 5xx. 429 — сразу остановка всего запуска (уважаем просьбу сайта).
        Каждый запрос пишется в attempts."""
        err = None
        for k in range(TRIES):
            t0, r = time.monotonic(), None
            try:
                r = self.client.get(url, timeout=30)
                err = f"HTTP {r.status_code}" if r.status_code == 429 or r.status_code >= 500 else None
            except Exception as e:  # noqa: BLE001
                err = f"{type(e).__name__}: {e}"
            self.requests += 1
            self.conn.execute(
                "INSERT INTO attempts (run_id, source, kind, key, url, at, http_status, final_url, error, retry_after, ms)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (self.run_id, SOURCE, kind, key, url, _now(), r.status_code if r is not None else None,
                 str(r.url) if r is not None else None, err, r.headers.get("retry-after") if r is not None else None,
                 int((time.monotonic() - t0) * 1000)))
            self.conn.commit()
            if r is not None and r.status_code == 429:
                raise Stop(f"сайт ответил 429 (Retry-After: {r.headers.get('retry-after') or 'не указан'}) — "
                           "просит притормозить. Запустите позже; при повторе увеличьте PAUSE")
            if err is None:
                return r, None
            if k < TRIES - 1:
                time.sleep(BACKOFF[min(k, len(BACKOFF) - 1)])
        return None, err

    def finish(self, status: str, note: str = "") -> None:
        self.client.close()
        self.conn.execute("UPDATE runs SET finished_at=?, status=?, requests=?, note=? WHERE id=?",
                          (_now(), status, self.requests, note, self.run_id))
        self.conn.commit()


@contextmanager
def _lock() -> Iterator[None]:
    """Один загрузчик за раз: второй запуск сразу выходит."""
    DB.parent.mkdir(parents=True, exist_ok=True)
    with open(DB.with_suffix(".lock"), "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("ИТОГ: ОСТАНОВЛЕНО — уже работает другой загрузчик этой базы", flush=True)
            sys.exit(2)
        yield


def _run(cmd: str, body) -> None:  # type: ignore[no-untyped-def]
    """Общая обёртка: lock, запись запуска, явный итог и код выхода."""
    def _term(*_: Any) -> None:
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _term)  # kill и выключение Mac — как Ctrl+C: запуск помечается прерванным
    with _lock(), closing(connect()) as conn:
        s = Session(conn, cmd)
        try:
            body(conn, s)
        except Stop as e:
            conn.rollback()  # незаконченный шаг не сохраняем
            s.finish("stopped", str(e))
            print(f"ИТОГ: ОСТАНОВЛЕНО — {e}. HTTP-запросов: {s.requests}", flush=True)
            sys.exit(2)
        except KeyboardInterrupt:
            conn.rollback()
            s.finish("interrupted")
            print(f"ИТОГ: ПРЕРВАНО вручную. HTTP-запросов: {s.requests}. Запустите ту же команду — продолжит", flush=True)
            sys.exit(130)
        s.finish("done")
        print(f"ИТОГ: ЗАВЕРШЕНО. HTTP-запросов: {s.requests}", flush=True)


# ---------------------------------------------------------------- разбор
ITEM_RE = re.compile(r'<div data-id="(\d+)">\s*<span>(\d\d:\d\d)</span>\s*<a href="([^"]+)">\s*<h3>(.*?)</h3>', re.S)
BLOCK_RE = re.compile(r'<div data-id="\d+">')


def parse_day(page: str) -> tuple[str, list[tuple[str, str, str, str]], int, str | None]:
    """(статус, новости, число блоков новостей на странице, ошибка). Блоков больше, чем разобрано, —
    вёрстка поменялась, день считаем ошибкой, а не успехом."""
    found = [(nid, hhmm, path, _clean(title)) for nid, hhmm, path, title in ITEM_RE.findall(page)]
    blocks = len(BLOCK_RE.findall(page))
    if found and len(found) == blocks:
        return "ok", found, blocks, None
    if not found and not blocks and EMPTY_MARK in page:
        return "empty", [], 0, None
    if found:
        return "error", found, blocks, f"разобрано {len(found)} из {blocks} блоков"
    return "error", [], blocks, "нет новостей и нет надписи о пустом дне — незнакомая страница"


def _meta(page: str, attr: str, name: str) -> str | None:
    m = re.search(rf'<meta[^>]+{attr}="{re.escape(name)}"[^>]+content="([^"]*)"', page)
    return html.unescape(m.group(1)) if m else None


_BODY_RE = re.compile(r"<(p|h[2-4]|li)(?=[\s>])([^>]*)>(.*?)</\1>", re.S)


def parse_article(page: str) -> dict[str, Any] | None:
    """Текст статьи целиком. None — на странице нет статьи."""
    m = re.search(r"<article[^>]*>(.*?)</article>", page, re.S)
    if not m:
        return None
    art = m.group(1)
    upd_blocks = re.findall(r'<aside class="textMUpdate"[^>]*>.*?</aside>', art, re.S)
    updates = [{"path": p, "title": _clean(t), "note": _clean(a)[:200]}
               for a in upd_blocks for p, t in re.findall(r'<a href="([^"]+)"[^>]*>(.*?)</a>', a, re.S)]
    a2 = re.sub(r'<aside class="textMUpdate"[^>]*>.*?</aside>', " ", art, flags=re.S)
    other_asides = [_clean(a) for a in re.findall(r"<aside[^>]*>.*?</aside>", a2, re.S)]
    a2 = re.sub(r"<aside[^>]*>.*?</aside>", " ", a2, flags=re.S)
    # Врезки «по теме»: ссылки на другие новости, не текст статьи
    related = [{"id": i, "path": p, "title": _clean(t)} for i, p, t in re.findall(
        r'<div class="wg_news[^"]*" data-id="(\d+)">.*?<a class="e_text" href="([^"]+)"><span>(.*?)</span>', a2, re.S)]
    a2 = re.sub(r'<div class="wg_news[^"]*"[^>]*>.*?</a></div>', " ", a2, flags=re.S)
    a2 = re.sub(r"<figure[^>]*>.*?</figure>|<script[^>]*>.*?</script>", " ", a2, flags=re.S)
    tables = [[[_clean(td) for td in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S)]
               for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", t, re.S)]
              for t in re.findall(r"<table[^>]*>(.*?)</table>", a2, re.S)]
    a2 = re.sub(r"<table[^>]*>.*?</table>", " ", a2, flags=re.S)
    h1 = re.search(r"<h1[^>]*>(.*?)</h1>", a2, re.S)
    lead = re.search(r'<p class="in"[^>]*>(.*?)</p>', a2, re.S)
    parts = []
    for tag, attrs, inner in _BODY_RE.findall(a2):
        if tag == "p" and 'class="in"' in attrs:
            continue
        text = _clean(inner)
        if text:
            parts.append(("• " if tag == "li" else "## " if tag.startswith("h") else "") + text)
    # Служебные блоки schema.org (meta, link, div itemprop) — не текст
    rest = re.sub(r"<h1[^>]*>.*?</h1>", " ", _BODY_RE.sub(" ", a2), flags=re.S)
    rest = re.sub(r'<div itemprop="[^"]*"[^>]*>.*?</div>', " ", rest, flags=re.S)
    tags_block = re.search(r'class="textMTags"[^>]*>(.*?)</div>', page, re.S)
    page_id = (
        re.search(r'itemprop="mainEntityOfPage"[^>]*content="[^"]*?/(\d+)"', page)
        or re.search(r'content="[^"]*?/(\d+)"[^>]*itemprop="mainEntityOfPage"', page)
    )
    return {
        "title": _clean(h1.group(1)) if h1 else _meta(page, "property", "og:title"),
        "lead": _clean(lead.group(1)) if lead else None,
        "body": "\n".join(parts),
        "published_at": _meta(page, "itemprop", "datePublished") or _meta(page, "property", "article:published_time"),
        "modified_at": _meta(page, "itemprop", "dateModified"),
        "section": _meta(page, "property", "article:section"),
        "page_item_id": page_id.group(1) if page_id else None,
        "quote_tickers": sorted(set(re.findall(r'/quote/([A-Z0-9]{2,8})["/?]', a2))),
        "tags": [_clean(t) for t in re.findall(r"<a[^>]*>(.*?)</a>", tags_block.group(1), re.S)] if tags_block else [],
        "update_links": updates,
        "related": related,
        "other_asides": other_asides,
        "tables": tables,
        # Сколько текста осталось вне разобранных блоков: большое число — разбор что-то упустил
        "outside_p": len(_clean(rest)),
    }


def _article_url(path: str) -> str | None:
    """Адрес статьи на нашем сайте. Ссылки на другие сайты не качаем."""
    if path.startswith("/"):
        return BASE + path
    u = urlsplit(path)
    return path if u.scheme in ("http", "https") and u.netloc == HOST else None


def _article_identity_status(item_id: str, art: dict[str, Any] | None) -> tuple[str, str | None]:
    """Вердикт по разобранной статье: ok только при непустом тексте и совпавшем page_item_id."""
    if art is None or not art["body"]:
        return "empty", None
    page_item_id = art.get("page_item_id")
    if not page_item_id:
        return STATUS_UNVERIFIED, UNVERIFIED_ERR
    if page_item_id != item_id:
        return "error", f"на странице другая новость: {page_item_id}"
    return "ok", None


def _same_article(url: str, final: str, item_id: str, art: dict[str, Any] | None) -> str | None:
    """Ошибка, если после перенаправлений открылась не та страница или не подтверждён ID статьи."""
    u, f = urlsplit(url), urlsplit(final)
    if f.netloc != HOST:
        return f"чужой сайт: {final}"
    if f.path.rstrip("/") != u.path.rstrip("/"):
        return f"перенаправление на другой адрес: {final}"
    if art is not None:
        if not art.get("page_item_id"):
            return UNVERIFIED_ERR
        if art["page_item_id"] != item_id:
            return f"на странице другая новость: {art['page_item_id']}"
    return None


def _save_parse(conn: sqlite3.Connection, fetch_id: int, item_id: str, page: str | None, fetch_err: str | None) -> str:
    """Неизменяемая запись разбора для пары (скачивание, версия разбора).
    Возвращает статус: ok / empty / unverified / error."""
    art = parse_article(page) if page is not None else None
    err = fetch_err
    if err is not None:
        status = "error"
    else:
        status, err = _article_identity_status(item_id, art)
    text_sha = _sha(json.dumps([art["title"], art["lead"], art["body"]], ensure_ascii=False).encode()) if art else None
    j = (lambda k: json.dumps(art[k], ensure_ascii=False)) if art else (lambda k: None)
    conn.execute(
        "INSERT OR IGNORE INTO parses (fetch_id, parser_ver, parsed_at, source, item_id, status, error, text_sha256,"
        " published_at, modified_at, section, page_item_id, title, lead, body, quote_tickers, tags, update_links,"
        " related, other_asides, tables, outside_p) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (fetch_id, PARSER_VER, _now(), SOURCE, item_id, status, err, text_sha,
         *((art[k] for k in ("published_at", "modified_at", "section", "page_item_id", "title", "lead", "body"))
           if art else (None,) * 7),
         j("quote_tickers"), j("tags"), j("update_links"), j("related"), j("other_asides"), j("tables"),
         art["outside_p"] if art else None))
    return status


def _save_day_parse(conn: sqlite3.Connection, page_id: int, day: str, page: str) -> tuple[str, list, str | None]:
    status, found, blocks, err = parse_day(page)
    conn.execute("INSERT OR IGNORE INTO day_parses (day_page_id, parser_ver, parsed_at, status, n_items, n_blocks, error)"
                 " VALUES (?,?,?,?,?,?,?)", (page_id, PARSER_VER, _now(), status, len(found), blocks, err))
    for nid, hhmm, path, title in found:
        conn.execute("INSERT OR IGNORE INTO listings (day_page_id, parser_ver, item_id, list_time, path, title)"
                     " VALUES (?,?,?,?,?,?)", (page_id, PARSER_VER, nid, hhmm, path, title))
        conn.execute("INSERT OR IGNORE INTO items (source, item_id, day, list_time, path, list_title, first_listed_at)"
                     " VALUES (?,?,?,?,?,?,?)", (SOURCE, nid, day, hhmm, path, title, _now()))
    return status, found, err


# ---------------------------------------------------------------- скачивание
def _day_status(conn: sqlite3.Connection, d: str) -> tuple[str, str | None] | None:
    """Итог последнего оглавления дня. Если его разобрала текущая версия разбора — её вердикт важнее
    записанного при скачивании (новая версия могла найти, что разобрано не всё)."""
    row = conn.execute("SELECT p.status, p.error, q.status, q.error FROM day_pages p LEFT JOIN day_parses q ON"
                       " q.day_page_id=p.id AND q.parser_ver=? WHERE p.source=? AND p.day=? ORDER BY p.id DESC LIMIT 1",
                       (PARSER_VER, SOURCE, d)).fetchone()
    if not row:
        return None
    if row[0] == "error" and (row[1] or "").startswith(("HTTP", "чужая", "Connect", "Read", "Timeout")) or row[2] is None:
        return row[0], row[1]
    return row[2], row[3]


def _day_done(conn: sqlite3.Connection, d: str) -> bool:
    st = _day_status(conn, d)
    return bool(st and st[0] in ("ok", "empty"))


def fetch_day(conn: sqlite3.Connection, s: Session, day: date, refresh: bool = False) -> str | None:
    """Оглавление дня. Итог: ok / empty / error; None — день уже скачан (ok или empty) и не свежий."""
    d = day.isoformat()
    refresh = refresh or day >= date.today() - timedelta(days=FRESH_DAYS)
    if not refresh and _day_done(conn, d):
        return None
    url = f"{BASE}/business/news/{day:%Y/%m/%d}/"
    r, err = s.get("day", d, url)
    raw = r.content if r is not None else b""
    page = r.text if r is not None else None
    if r is not None and r.status_code != 200:
        err = f"HTTP {r.status_code}"
    elif r is not None:
        canon = re.search(r'<link rel="canonical" href="([^"]+)"', page or "")
        if str(r.url).rstrip("/") != url.rstrip("/") or (canon and canon.group(1).rstrip("/") != url.rstrip("/")):
            err = f"чужая страница: {r.url}"  # сайт перенаправил на другой день — под этой датой не записываем
    cur = conn.execute(
        "INSERT INTO day_pages (source, day, url, fetched_at, http_status, final_url, status, error, n_items, sha256,"
        " raw_gz, parser_ver, encoding, headers) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (SOURCE, d, url, _now(), r.status_code if r is not None else None, str(r.url) if r is not None else None,
         "error", err, 0, _sha(raw) if raw else None, gzip.compress(raw) if raw else None, PARSER_VER,
         r.encoding if r is not None else None, _headers(r) if r is not None else None))
    status = "error"
    if err is None and page is not None:
        status, found, err = _save_day_parse(conn, cur.lastrowid, d, page)
        conn.execute("UPDATE day_pages SET status=?, error=?, n_items=? WHERE id=?", (status, err, len(found), cur.lastrowid))
    conn.commit()
    return status


def fetch_article(conn: sqlite3.Connection, s: Session, item_id: str, url: str) -> str:
    r, err = s.get("article", item_id, url)
    raw = r.content if r is not None else b""
    page = r.text if r is not None and r.status_code == 200 else None
    if r is not None and r.status_code != 200:
        err = f"HTTP {r.status_code}"
    elif r is not None:
        err = _same_article(url, str(r.url), item_id, None)
    cur = conn.execute(
        "INSERT INTO fetches (source, item_id, url, fetched_at, http_status, final_url, status, error, sha256, raw_gz,"
        " parser_ver, encoding, headers) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (SOURCE, item_id, url, _now(), r.status_code if r is not None else None, str(r.url) if r is not None else None,
         "error" if err else "fetched", err, _sha(raw) if raw else None, gzip.compress(raw) if raw else None,
         PARSER_VER, r.encoding if r is not None else None, _headers(r) if r is not None else None))
    status = _save_parse(conn, cur.lastrowid, item_id, page if err is None else None, err)
    # Ошибка разбора принадлежит версии парсера. В fetches остаются только
    # ошибки получения страницы и неверного адреса после перенаправления.
    conn.execute("UPDATE fetches SET status=? WHERE id=?", (status, cur.lastrowid))
    conn.commit()
    return status


# Статья готова: текущая версия разбора дала текст; а если текущей версией её ещё не разбирали — хватит
# прежнего успешного разбора (в т. ч. старой таблицы versions). Где текущая версия сказала «пусто/ошибка» — качаем снова
_DONE_SQL = """(EXISTS (SELECT 1 FROM parses p WHERE p.source=i.source AND p.item_id=i.item_id AND p.status='ok' AND p.parser_ver=?)
         OR (NOT EXISTS (SELECT 1 FROM parses p WHERE p.source=i.source AND p.item_id=i.item_id AND p.parser_ver=?)
             AND (EXISTS (SELECT 1 FROM parses p WHERE p.source=i.source AND p.item_id=i.item_id AND p.status='ok')
                  OR EXISTS (SELECT 1 FROM versions v WHERE v.source=i.source AND v.item_id=i.item_id))))"""


def _todo(conn: sqlite3.Connection, days: list[str] | None = None) -> list[tuple[str, str]]:
    """Статьи нашего сайта без успешного разбора, у которых ещё не кончился лимит HTTP-запросов."""
    q = ("SELECT i.item_id, i.path FROM items i WHERE i.source=? AND NOT " + _DONE_SQL +
         " AND (SELECT COUNT(*) FROM attempts a WHERE a.source=i.source AND a.kind='article' AND a.key=i.item_id) < ?")
    args: list[Any] = [SOURCE, PARSER_VER, PARSER_VER, MAX_REQUESTS]
    if days is not None:
        q += f" AND i.day IN ({','.join('?' * len(days))})"
        args += days
    rows = conn.execute(q + " ORDER BY i.day, i.item_id", args).fetchall()
    return [(i, u) for i, p in rows if (u := _article_url(p))]


def run_days(days: list[date], cmd: str = "scrape", on_done=None) -> None:  # type: ignore[no-untyped-def]
    def body(conn: sqlite3.Connection, s: Session) -> None:
        streak = _Streak()
        for day in days:
            _check_disk()
            st = fetch_day(conn, s, day)
            if st is not None:
                streak(st != "error")  # пустые выходные за неудачу не считаем
                time.sleep(PAUSE)
            got = {"ok": 0, "empty": 0, STATUS_UNVERIFIED: 0, "error": 0}
            for item_id, url in _todo(conn, [day.isoformat()]):
                a = fetch_article(conn, s, item_id, url)
                got[a] = got.get(a, 0) + 1
                streak(a != "error")  # пустая/неподтверждённая страница с ответом 200 — не блокировка
                time.sleep(PAUSE)
            print(f"{day} оглавление {st or 'уже было'}, статьи {got}, запросов всего {s.requests}", flush=True)
    _run(cmd, body)
    if on_done:
        on_done()


def scrape(start: str, end: str) -> None:
    run_days(date_range(start, end), f"scrape {start} {end}")


def retry() -> None:
    def body(conn: sqlite3.Connection, s: Session) -> None:
        streak = _Streak()
        # Дни с ошибкой оглавления — заново
        bad_days = [r[0] for r in conn.execute("SELECT DISTINCT day FROM day_pages WHERE source=?", (SOURCE,))
                    if not _day_done(conn, r[0])
                    and conn.execute("SELECT COUNT(*) FROM attempts WHERE source=? AND kind='day' AND key=?",
                                     (SOURCE, r[0])).fetchone()[0] < MAX_REQUESTS]
        for d in bad_days:
            st = fetch_day(conn, s, date.fromisoformat(d), refresh=True)
            print(d, "оглавление", st, flush=True)
            streak(st != "error")
            time.sleep(PAUSE)
        todo = _todo(conn)
        print("статей к повтору", len(todo), flush=True)
        for item_id, url in todo:
            _check_disk()
            st = fetch_article(conn, s, item_id, url)
            print(item_id, st, flush=True)
            streak(st != "error")
            time.sleep(PAUSE)
    _run("retry", body)


def reparse(batch: int = 500) -> None:
    """Разбирает сохранённый HTML текущей версией разбора, без интернета, пакетами. Старые записи не трогает.
    Статьи — все скачивания с HTML (и ok, и empty); оглавления — все сохранённые страницы."""
    with _lock(), closing(connect()) as conn:
        n, last = 0, 0
        while True:
            rows = conn.execute(
                "SELECT id, item_id, url, final_url, raw_gz, encoding, error FROM fetches WHERE source=? AND id>? AND"
                " http_status=200 AND raw_gz IS NOT NULL ORDER BY id LIMIT ?",
                (SOURCE, last, batch),
            ).fetchall()
            if not rows:
                break
            for fid, item_id, url, final_url, raw, enc, err in rows:
                page = _decode(gzip.decompress(raw), enc)
                if final_url:
                    err = _same_article(url, final_url, item_id, None)
                # Ошибку адреса (чужая страница/редирект) сохраняем; прочее определит разбор
                _save_parse(conn, fid, item_id, None if err else page, err)
                n, last = n + 1, fid
            conn.commit()
        d, last = 0, 0
        while True:
            rows = conn.execute("SELECT id, day, raw_gz, encoding FROM day_pages WHERE source=? AND id>? AND http_status=200"
                                " AND raw_gz IS NOT NULL AND (error IS NULL OR error NOT LIKE 'чужая страница%')"
                                " ORDER BY id LIMIT ?", (SOURCE, last, batch)).fetchall()
            if not rows:
                break
            for pid, day, raw, enc in rows:
                _save_day_parse(conn, pid, day, _decode(gzip.decompress(raw), enc))
                d, last = d + 1, pid
            conn.commit()
    print(f"разобрано статей {n}, оглавлений {d} (версия разбора {PARSER_VER})")


# ---------------------------------------------------------------- карта сайта и проверки
def sitemap() -> None:
    def body(conn: sqlite3.Connection, s: Session) -> None:
        r, err = s.get("sitemap", "index", f"{BASE}/SEO_SiteMapIndex.xml")
        if r is None or r.status_code != 200:
            raise Stop(f"карта сайта не открылась: {err or r.status_code}")  # type: ignore[union-attr]
        urls = re.findall(r"<loc>([^<]+)</loc>", r.text)
        pages = [(f"{BASE}/SEO_SiteMapIndex.xml", r)]
        for u in urls:
            time.sleep(PAUSE)
            rr, e = s.get("sitemap", u.rsplit("/", 1)[1], u)
            pages.append((u, rr))
            print(u, rr.status_code if rr is not None else e, flush=True)
            if rr is None or rr.status_code != 200:
                raise Stop(f"файл карты сайта {u} не скачался ({e or rr.status_code}) — сверка была бы неполной")
        for u, rr in pages:
            raw = rr.content if rr is not None else b""
            conn.execute("INSERT INTO sitemaps (url, fetched_at, http_status, sha256, raw_gz) VALUES (?,?,?,?,?)",
                         (u, _now(), rr.status_code if rr is not None else None, _sha(raw) if raw else None,
                          gzip.compress(raw) if raw else None))
        conn.commit()
    _run("sitemap", body)


def _sitemap_business_ids(conn: sqlite3.Connection) -> set[int] | None:
    """ID новостей раздела /business/ из последней скачанной карты сайта."""
    rows = conn.execute("SELECT url, raw_gz FROM sitemaps s WHERE http_status=200 AND url NOT LIKE '%Index.xml' AND"
                        " rowid=(SELECT MAX(rowid) FROM sitemaps t WHERE t.url=s.url AND t.http_status=200)").fetchall()
    if not rows:
        return None
    out: set[int] = set()
    for _, raw in rows:
        out |= {int(x) for x in re.findall(r"interfax\.ru/business/(\d+)<", gzip.decompress(raw).decode("utf-8", "replace"))}
    return out


def sitemap_fill() -> None:
    """Докачивает новости /business/ из карты сайта, которых нет ни в одном оглавлении дня, в пределах ID нашего
    архива. Хранятся отдельно (extra_items): в оглавлении их не было, время появления на сайте не подтверждено.
    Ответ 404 — новость удалена, это ответ сайта, а не сбой: повторно не запрашиваем и в серию неудач не считаем."""
    def body(conn: sqlite3.Connection, s: Session) -> None:
        sm = _sitemap_business_ids(conn)
        if sm is None:
            raise Stop("карта сайта не скачана — сначала команда sitemap")
        ours = {int(i) for (i,) in conn.execute("SELECT item_id FROM items WHERE source=?", (SOURCE,))}
        lo, hi = min(ours), max(ours)
        for i in sorted(i for i in sm if lo <= i <= hi and i not in ours):
            conn.execute("INSERT OR IGNORE INTO extra_items VALUES (?,?,?,?,?)",
                         (SOURCE, str(i), f"/business/{i}", "sitemap", _now()))
        conn.commit()
        todo = conn.execute(
            "SELECT i.item_id, i.path FROM extra_items i WHERE i.source=? AND NOT " + _DONE_SQL +
            " AND NOT EXISTS (SELECT 1 FROM fetches f WHERE f.source=i.source AND f.item_id=i.item_id AND f.http_status=404)"
            " AND (SELECT COUNT(*) FROM attempts a WHERE a.source=i.source AND a.kind='article' AND a.key=i.item_id) < ?"
            " ORDER BY CAST(i.item_id AS INTEGER)", (SOURCE, PARSER_VER, PARSER_VER, MAX_REQUESTS)).fetchall()
        print("из карты сайта к докачке", len(todo), flush=True)
        streak, got = _Streak(), {"ok": 0, "empty": 0, STATUS_UNVERIFIED: 0, "error": 0, "404": 0}
        for item_id, path in todo:
            _check_disk()
            st = fetch_article(conn, s, item_id, BASE + path)
            gone = st == "error" and conn.execute(
                "SELECT http_status FROM fetches WHERE source=? AND item_id=? ORDER BY id DESC LIMIT 1",
                (SOURCE, item_id)).fetchone()[0] == 404
            key = "404" if gone else st
            got[key] = got.get(key, 0) + 1
            streak(st != "error" or gone)
            time.sleep(PAUSE)
        print("итог докачки:", got, flush=True)
    _run("sitemap-fill", body)


def date_range(start: str, end: str) -> list[date]:
    d, last, out = date.fromisoformat(start), date.fromisoformat(end), []
    while d <= last:
        out.append(d)
        d += timedelta(days=1)
    return out


def report(days: list[date]) -> str:
    """Отчёт по КАЖДОЙ дате списка, включая не пройденные, и сверка с картой сайта."""
    start, end = days[0].isoformat(), days[-1].isoformat()
    with closing(connect()) as conn:
        last_page = {d: _day_status(conn, d) for (d,) in conn.execute(
            "SELECT DISTINCT day FROM day_pages WHERE source=? AND day BETWEEN ? AND ?", (SOURCE, start, end))}
        items: dict[str, list[tuple[str, str]]] = {}
        times: dict[str, list[str]] = {}
        for i, d, p, t in conn.execute("SELECT item_id, day, path, list_time FROM items WHERE source=? AND day BETWEEN ? AND ?",
                                       (SOURCE, start, end)):
            items.setdefault(d, []).append((i, p))
            times.setdefault(d, []).append(t or "")
        ok_ids = {r[0] for r in conn.execute("SELECT i.item_id FROM items i WHERE i.source=? AND " + _DONE_SQL,
                                             (SOURCE, PARSER_VER, PARSER_VER))}
        last_fetch = dict(conn.execute(
            "SELECT f.item_id, COALESCE(p.status, f.status) FROM fetches f "
            "LEFT JOIN parses p ON p.fetch_id=f.id AND p.parser_ver=? "
            "WHERE f.id IN (SELECT MAX(id) FROM fetches WHERE source=? GROUP BY item_id)",
            (PARSER_VER, SOURCE)).fetchall())
        out = [f"Архив {DB}, {start} — {end}, версия разбора {PARSER_VER}",
               "дата | оглавление | в оглавлении | с текстом | внешние ссылки | пусто | неподтв. | ошибки | ещё не качали | время первой–последней"]
        tot = {"days": 0, "ok": 0, "empty": 0, "error": 0, "missing": 0, "n": 0, "text": 0, "ext": 0, "bad": 0, "todo": 0}
        problems = []
        wanted = {d.isoformat() for d in days}
        items = {k: v for k, v in items.items() if k in wanted}
        for d in days:
            ds = d.isoformat()
            st, err = last_page.get(ds) or ("не скачан", None)
            its = items.get(ds, [])
            text = sum(i in ok_ids for i, _ in its)
            ext = sum(_article_url(p) is None for _, p in its)
            rest = [last_fetch.get(i) for i, p in its if i not in ok_ids and _article_url(p)]
            tot["days"] += 1
            tot["missing" if st == "не скачан" else st] += 1
            tot["n"] += len(its); tot["text"] += text; tot["ext"] += ext
            tot["bad"] += sum(x is not None for x in rest); tot["todo"] += rest.count(None)
            if st not in ("ok", "empty") or any(x is not None for x in rest) or rest.count(None):
                problems.append(f"{ds}: {st}{' (' + err + ')' if err else ''}, без текста {len(rest)}")
            out.append(f"{ds} | {st} | {len(its)} | {text} | {ext} | {rest.count('empty')} | "
                       f"{rest.count(STATUS_UNVERIFIED)} | {rest.count('error')} | "
                       f"{rest.count(None)} | " + (f"{min(times[ds])}–{max(times[ds])}" if its else "-"))
        out.append(f"\nДат {tot['days']}: оглавление ok {tot['ok']}, пустых {tot['empty']}, с ошибкой {tot['error']}, "
                   f"не скачано {tot['missing']}. Новостей в оглавлениях {tot['n']}, с текстом {tot['text']}, "
                   f"ссылок на другие сайты {tot['ext']}, без текста после попыток {tot['bad']}, ещё не качали {tot['todo']}.")
        sm = _sitemap_business_ids(conn)
        if sm is None:
            out.append("Карта сайта не скачана — сверка полноты не сделана (команда sitemap).")
        else:
            ours = {int(i) for its in items.values() for i, _ in its}
            if ours:
                lo, hi = min(ours), max(ours)
                inside = {i for i in sm if lo <= i <= hi}
                miss = sorted(inside - {int(i) for i, in conn.execute("SELECT item_id FROM items WHERE source=?", (SOURCE,))})
                our_biz = {int(i) for its in items.values() for i, p in its if "/business/" in p}
                out.append(f"Карта сайта: новостей /business/ с ID {lo}–{hi}: {len(inside)}; нет ни в одном нашем "
                           f"оглавлении: {len(miss)}" + (f" (первые: {miss[:20]})" if miss else "")
                           + f". У нас /business/ в этих датах: {len(our_biz)}, из них нет в карте сайта: "
                           f"{len(our_biz - sm)} (карта сайта сама неполна — обновлялась до весны 2026)")
                out.append("Важно: если диапазон — выборка дней, а не подряд, «нет в оглавлении» включает новости "
                           "непройденных дней и потому не ошибка.")
            ex = conn.execute(
                "SELECT COUNT(*), SUM(" + _DONE_SQL.replace("?", "'" + PARSER_VER + "'") + "),"
                " SUM(EXISTS (SELECT 1 FROM fetches f WHERE f.source=i.source AND f.item_id=i.item_id AND f.http_status=404))"
                " FROM extra_items i WHERE i.source=?", (SOURCE,)).fetchone()
            if ex[0]:
                out.append(f"Докачано по карте сайта (команда sitemap-fill, вне оглавлений, таблица extra_items): "
                           f"{ex[0]}, с текстом {ex[1] or 0}, удалены с сайта (404) {ex[2] or 0}. "
                           "Даты у них — из самой статьи; часть может быть вне диапазона.")
        if problems:
            out.append("Даты с проблемами:\n" + "\n".join(problems[:500]))
        return "\n".join(out)


def check() -> None:
    with closing(connect()) as conn:
        print("quick_check:", conn.execute("PRAGMA quick_check").fetchone()[0])
        for t in ("runs", "attempts", "day_pages", "day_parses", "items", "listings", "fetches", "parses", "sitemaps", "extra_items", "versions"):
            print(t, conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
        for r in conn.execute("SELECT id, cmd, started_at, finished_at, status, requests, note FROM runs ORDER BY id DESC LIMIT 5"):
            print("запуск", r if r[4] else (*r[:4], "оборван без итога (процесс убит)", *r[5:]))
    print("размер базы", round(DB.stat().st_size / 1e6, 1), "МБ; свободно на диске",
          round(shutil.disk_usage(DB.parent).free / 1e9, 1), "ГБ")


def backup(dest: str) -> None:
    """Копия через SQLite backup, затем проверка копии. Делать, когда загрузчик не работает:
    иначе число записей может не совпасть просто потому, что база успела вырасти."""
    dst = Path(dest).expanduser()
    with closing(connect()) as src, closing(sqlite3.connect(dst)) as out:
        src.backup(out)
    with closing(sqlite3.connect(DB)) as a, closing(sqlite3.connect(dst)) as b:
        ok = b.execute("PRAGMA quick_check").fetchone()[0]
        same = all(a.execute(f"SELECT COUNT(*) FROM {t}").fetchone() == b.execute(f"SELECT COUNT(*) FROM {t}").fetchone()
                   for t in ("day_pages", "day_parses", "items", "listings", "fetches", "parses", "attempts", "versions"))
    print(f"копия {dst}: quick_check {ok}, число записей совпадает: {same}")
    if ok != "ok" or not same:
        sys.exit(1)


def pilot_days(seed: int = 20261107) -> list[date]:
    """По 4 дня на год 2019–2026: два будних, суббота, воскресенье. Выбор случайный, но воспроизводимый."""
    rnd = random.Random(seed)
    out = []
    for y in range(2019, 2027):
        last = date(y, 10, 31) if y == 2026 else date(y, 12, 31)
        days = [date(y, 1, 1) + timedelta(days=k) for k in range((last - date(y, 1, 1)).days + 1)]
        week = [d for d in days if d.weekday() < 5]
        out += rnd.sample(week, 2) + [rnd.choice([d for d in days if d.weekday() == 5]),
                                      rnd.choice([d for d in days if d.weekday() == 6])]
    return sorted(out)


def pilot() -> None:
    days = pilot_days()
    print("дни пилота:", ", ".join(d.isoformat() for d in days), flush=True)
    def done() -> None:
        text = report(days)
        (DB.parent / "news_archive_pilot.txt").write_text(text)
        print(text)
    run_days(days, "pilot", done)


if __name__ == "__main__":
    cmd, args = sys.argv[1], sys.argv[2:]
    if cmd == "scrape":
        scrape(*args)
    elif cmd == "retry":
        retry()
    elif cmd == "pilot":
        pilot()
    elif cmd == "reparse":
        reparse()
    elif cmd == "sitemap":
        sitemap()
    elif cmd == "sitemap-fill":
        sitemap_fill()
    elif cmd == "report":
        text = report(date_range(*args))
        (DB.parent / f"news_archive_report_{args[0]}_{args[1]}.txt").write_text(text)
        print(text)
    elif cmd == "check":
        check()
    elif cmd == "backup":
        backup(args[0])
    else:
        sys.exit(f"неизвестная команда {cmd}")
