"""Первичные документы по спорной оферте. Даты брокера и эмитента независимы."""
from __future__ import annotations

import gzip
import io
import re
import sqlite3
import time
import zlib
from contextlib import closing
from datetime import date, timedelta
from html import unescape

import httpx

import db
import disclosure_feed

_MAX_TEXT = 250 * 1024
_MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
_DATE = r"(?:\d{1,2}\.\d{2}\.\d{4}|\d{4}-\d{2}-\d{2}|«?\d{1,2}»? (?:" + "|".join(_MONTHS) + r") \d{4})\b"
_ISIN = re.compile(r"\b[A-Z]{2}[A-Z0-9]{9}\d\b")
_EVENT = re.compile(
    r"(?:(?:дата|срок) (?:планируемого |проведения |исполнения )?(?:приобретения|выкупа|оферты)"
    r"(?: (?:биржевых )?облигаций)?(?: по требованию (?:их )?владельцев)? *[:—–(-]? *"
    r"(?:\d{1,2}-й \([а-я]+\) рабочий день с даты окончания периода предъявления [—–-] )?"
    r"|(?:выкуп|приобретение|оферта) (?:облигаций )?"
    r"(?:состоится|пройдет|назначен[ао]? на) )(" + _DATE + r")")
_PUT = re.compile(r"по требовани\w+ (?:их )?владельц|прав\w+ владельц\w+ требовать (?:приобретения|выкупа)"
                  r"|предъявлен\w* (?:облигаци\w* )?к выкупу|\b(?:bput|put|пут)[ -]?оферт|\bbput\b")
_NEG_CANCEL = re.compile(
    r"\bне (?:был[аои]? )?(?:отмен\w*|аннулир\w*)"
    r"|\b(?:отменен\w*|аннулирован\w*) не был[аои]?\b"
    r"|\bбез отмен\w*"
)
_CANCEL = re.compile(r"отмен\w* (?:ранее объявленн\w* )?(?:оферт|приобретен|выкуп)|отзыв\w* оферт"
                     r"|(?:оферт\w+|приобретени\w+|выкуп\w*)[^.;]{0,60}(?:отменен|аннулирован|не состоится)")
_CONFLICT = re.compile(r"по (?:инициативе|усмотрению) эмитента|\b(?:колл|call|mcal)\b|"
                       r"по соглашению с (?:их )?владельц|перенос\w* (?:дат|срок)|перенес\w*|измен\w* дат|новая дата|отмен|аннулирован|досрочное погашение")
_PERIOD = re.compile(
    r"(?:(?:период|срок) (?:предъявления|направления|подачи|приема)"
    r"(?: (?:требований|уведомлений|заявок|(?:биржевых )?облигаций к приобретению))?"
    r"|по требованию (?:их )?владельцев,? (?:заявленным )?в период)"
    r" *[:—–-]? *(?:с )?(" + _DATE + r")(?: г(?:ода|\.)?)? (?:по|до|[—–-]) (" + _DATE + r")")
_VTB = re.compile(r"https://www\.vtb\.ru/(?:personal/investicii|about/press|krupnyj-biznes/depozitarij|news)/[\w/-]+(?:\.html)?", re.ASCII)
_ISSUER = re.compile(re.escape(disclosure_feed.HOST) + r"/messages/\d+(?:/[\w-]+)?/?", re.ASCII)


def _date(text: str) -> date | None:
    try:
        if "." in text:
            d, m, y = text.split(".")
            return date(int(y), int(m), int(d))
        if " " in text:
            d, month, y = text.split()
            return date(int(y), _MONTHS.index(month) + 1, int(d.strip("«»")))
        return date.fromisoformat(text)
    except ValueError:
        return None


def _match(text: str, isin: str, event: date) -> str:
    # Регистрационный код участника биржи в реквизитах может выглядеть как ISIN.
    text = re.sub(r"участника торгов(?: в системе торгов пао московская биржа)?:?\s+(?:MC|EC)\d{10}\b",
                  "", text, flags=re.I)
    if not _ISIN.fullmatch(isin) or set(_ISIN.findall(text.upper())) != {isin}:
        return ""
    text = " ".join(text.lower().replace("ё", "е").split())
    if {_date(raw) for raw in _EVENT.findall(text)} != {event}:
        return ""
    return text


def _issuer(text: str, isin: str, event: date, url: str) -> dict:
    text = _match(text, isin, event)
    if not text:
        return {}
    clean = _NEG_CANCEL.sub(" ", text)
    if _CANCEL.search(clean) or re.search(r"(?:по требованию (?:их )?владельцев|оферта) отменен[аоы]?\b", clean):
        return {"status": "cancelled", "source": url}
    if _CONFLICT.search(clean):
        return {"status": "conflict", "source": url}
    if not _PUT.search(text):
        return {}
    result = {"status": "put", "source": url}
    periods = {(_date(m[1]), _date(m[2])) for m in _PERIOD.finditer(text)
               if not re.search(r"брокер|втб|купонн", m[0])}
    if len(periods) > 1:
        return {"status": "conflict", "source": url}
    if periods:
        start, end = periods.pop()
        if start and end and start <= end <= event and (event - start).days <= 90:
            result.update(window_start=start.isoformat(), window_end=end.isoformat())
    return result


def _merge_issuer(first: dict, second: dict) -> dict:
    if not first or not second:
        return first or second
    if any(first[k] != second[k] for k in ("status", "window_start", "window_end") if k in first and k in second):
        return {"status": "conflict"}
    return first if first.get("window_end") else second


def local_body(blob: bytes) -> str:
    """Читаем сохранённый текст АЗИПИ с общим ограничением размера."""
    if not isinstance(blob, bytes) or len(blob) > _MAX_TEXT:
        return ""
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(blob)) as gz:
            raw = gz.read(_MAX_TEXT + 1)
        return raw.decode() if len(raw) <= _MAX_TEXT else ""
    except (OSError, EOFError, zlib.error, UnicodeError):
        return ""


def issuer_evidence(isin: str, event: date, today: date) -> dict:
    """Читаем сохранённые раскрытия целиком. Код в индексе ленты может относиться к другому выпуску."""
    path = db.raw_news_path()
    if not path.is_file():
        return {}
    result = {}
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
            rows = conn.execute(
                "SELECT title, url, body_gz FROM disclosures WHERE published >= ? AND published < ? "
                "AND length(body_gz) BETWEEN 1 AND ? ORDER BY published DESC",
                ((today - timedelta(days=disclosure_feed.DISCLOSURE_TTL_DAYS)).isoformat(),
                 (today + timedelta(days=1)).isoformat(), _MAX_TEXT))
            for title, url, blob in rows:
                if not _ISSUER.fullmatch(url or "") or not isinstance(blob, bytes):
                    continue
                body = local_body(blob)
                if isin not in body.upper():
                    continue
                item = _issuer(f"{title} {body}", isin, event, url)
                result = _merge_issuer(result, item)
    except (OSError, sqlite3.Error):
        return {}
    return result


_MSK = r"(?:мск|msk|по московскому времени)"
_TIME = re.compile(rf"(?<!\d)(\d{{1,2}}):(\d{{2}}) *(?:\()?{_MSK}\b")
_LIMIT = re.compile(
    r"(?:\bдо |\bпо |не позднее |(?:окончание|крайний срок) приема (?:поручений|заявок)"
    r"(?: (?:брокером |в )?(?:банком )?втб)? *[:—–-] *)"
    rf"(?:(?:до )?\d{{1,2}}:\d{{2}} *\(?{_MSK}\)? )?({_DATE})")


def parse_vtb(text: str, isin: str, event: date) -> dict:
    checked = _match(text, isin, event)
    clean = _NEG_CANCEL.sub(" ", checked)
    if (not _PUT.search(checked) or _CANCEL.search(clean) or _CONFLICT.search(clean)
            or re.search(r"отмен|аннулир|приостанов|не состоится|перенес|не принима", clean)):
        return {}
    deadlines = set()
    for part in re.split(r"[\n;]+|\.\s+(?=[«\"А-ЯЁA-Z])(?!МСК\b|MSK\b)", text):
        clause = " ".join(part.lower().replace("ё", "е").split())
        if (not re.search(r"\bвтб\b", clause) or not re.search(r"поручени|заявк", clause)
                or not re.search(r"прием|принима|подат|подач", clause)
                or re.search(r"депозитар|\bнрд\b|эмитент|регистратор", clause)):
            continue
        limits = {_date(raw) for raw in _LIMIT.findall(clause)}
        if not limits:
            continue
        # Время расчётов или дата публикации не относятся к сроку приёма поручений.
        dates = re.findall(_DATE, clause)
        interval = re.search(rf"\bс ({_DATE}) (?:до|по) ({_DATE})", clause)
        if len(dates) > 1 and not (len(dates) == 2 and interval and _date(interval[1])
                                   and _date(interval[2]) and _date(interval[1]) <= _date(interval[2])):
            return {}
        if re.search(r"расчет|публикац|зачислен|начал[ао] приема", clause):
            return {}
        if (None in limits or len(limits) != 1 or re.search(r"\d:\d|utc|gmt", _TIME.sub("", clause))
                or re.search(_MSK + r" *[+-] *\d", clause)):
            return {}
        day = limits.pop()
        times = set(_TIME.findall(clause))
        if len(times) > 1 or not 0 <= (event - day).days <= 90:
            return {}
        hhmm = None
        if times:
            h, m = map(int, times.pop())
            if h > 23 or m > 59:
                return {}
            hhmm = f"{h:02}:{m:02}"
        deadlines.add((day.isoformat(), hhmm))
    if len(deadlines) != 1:
        return {}
    day, hhmm = deadlines.pop()
    return {"deadline": day, "time": hhmm}


def _document(url: str) -> str:
    try:
        with httpx.stream("GET", url, timeout=6.0, follow_redirects=False) as response:
            if response.status_code != 200 or "text/html" not in response.headers.get("content-type", ""):
                return ""
            page = bytearray()
            for chunk in response.iter_bytes(chunk_size=65536):
                page.extend(chunk)
                if len(page) > 2_000_000:
                    return ""
            html = page.decode("utf-8")
    except (httpx.HTTPError, UnicodeError):
        return ""
    html = re.sub(r"(?is)<!--.*?-->|<(script|style|noscript)\b[^>]*>.*?</\1>", " ", html)
    if _ISSUER.fullmatch(url):
        return disclosure_feed.parse_body(html)
    html = re.sub(r"(?i)<(?:br|/tr|/p|/div)\b[^>]*>", "\n", html)
    return unescape(re.sub(r"<[^>]*>", " ", html))


def verify_notices(urls: list, isin: str, event: date) -> dict:
    """Поисковик только находит URL. Сверяем оригиналы с разрешённых сайтов без редиректов."""
    issuer, broker = {}, {}
    seen = set()
    last_disclosure = None
    for url in urls:
        if not isinstance(url, str) or len(url) > 500 or url in seen:
            continue
        if _ISSUER.fullmatch(url):
            seen.add(url)
            if last_disclosure is not None:
                time.sleep(max(0, disclosure_feed.PAUSE - (time.monotonic() - last_disclosure)))
            issuer = _merge_issuer(issuer, _issuer(_document(url), isin, event, url))
            last_disclosure = time.monotonic()
        elif _VTB.fullmatch(url):
            seen.add(url)
            result = parse_vtb(_document(url), isin, event)
            if result:
                if broker and any(broker.get(k) != v for k, v in result.items()):
                    broker = {"conflict": True}
                else:
                    broker = {**result, "source": url}
    return {"issuer": issuer, "broker": broker}


def combine(local: dict, remote: dict) -> dict:
    return {"issuer": _merge_issuer(local, remote.get("issuer") or {}), "broker": remote.get("broker") or {}}
