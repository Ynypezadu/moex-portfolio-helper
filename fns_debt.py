"""Налоговая недоимка ФНС (набор 7707329152-debtam) — тихий карандаш «не докупать» (`tainted`).

Порог включения (решение по итогам исследования A1/C1):
  - рейтинг A− и выше (или рейтинг неизвестен) → недоимка >= 1 000 000 ₽ ИЛИ >= 0,1% от биржевого долга;
  - рейтинг ниже A− → недоимка >= 100 000 ₽.

При недоступности сайта ФНС безопасно молчит; при старте загружает компактный срез `data/fns_debts_seed.json`,
если таблица `fns_debts` пуста.
"""
from __future__ import annotations

import csv
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable

import httpx

import db
import default_risk

SEED_PATH = Path(__file__).parent / "data" / "fns_debts_seed.json"
OPENDATA_URLS = (
    "https://www.nalog.gov.ru/opendata/7707329152-debtam/",
    "https://data.nalog.ru/opendata/7707329152-debtam/",
)
STATE_KEY = "fns_debt:state"
REFRESH_INTERVAL_DAYS = 30
RETRY_AFTER_FAIL_DAYS = 1
STALE_DAYS = 135

THR_HIGH_RUB = 1_000_000.0
THR_LOW_RUB = 100_000.0
THR_DEBT_SHARE = 0.001  # 0,1% от биржевого долга эмитента
MIN_FREE_DISK_BYTES = 500 * 1024 * 1024
MAX_ZIP_BYTES = 350 * 1024 * 1024
MAX_UNPACKED_BYTES = 4 * 1024 * 1024 * 1024  # zip-бомба: распакованный объём (реальный архив ~ в 5–10 раз больше сжатого)
INN_CACHE_TTL_SEC = 30.0


class UnpackedTooLargeError(ValueError):
    """Распакованный объём архива ФНС превысил MAX_UNPACKED_BYTES."""
_INN_CACHE: dict[tuple[str, str], tuple[float, dict[str, dict[str, str]]]] = {}
_LAST_GOOD_TAINTED: dict[str, dict[str, Any]] = {}


def clear_tainted_cache() -> None:
    """Сбрасывает модульный кэш меток и ИНН ФНС (для тестов и перезагрузки)."""
    _LAST_GOOD_TAINTED.clear()
    _INN_CACHE.clear()

_ZIP_RE = re.compile(r'(https?://[^"\'\s<>]+/7707329152-debtam/data-(\d{8})-structure-[^"\'\s<>]+\.zip)', re.I)


def _money(x: float) -> str:
    return f"{round(x):,.0f}".replace(",", " ")


def _format_as_of(as_of: str | None) -> str:
    s = str(as_of or "").strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        return f"{s[8:10]}.{s[5:7]}.{s[:4]}"
    return s or "—"


def _parse_date_ddmmyyyy(raw: str | None) -> str:
    s = str(raw or "").strip()
    m = re.match(r"^(\d{2})\.(\d{2})\.(\d{4})$", s)
    if m:
        return f"{m.group(3)}-{m.group(2)}-{m.group(1)}"
    return s[:10]


def is_above_threshold(debt_rub: float | None, rating: str | None = None,
                       exchange_debt_bn: float | None = None) -> bool:
    """Превышает ли недоимка порог включения в тихий карандаш `tainted`."""
    if debt_rub is None or debt_rub <= 0:
        return False
    from ratings import is_low
    norm_rating = (rating or "").replace("−", "-").strip() or None
    if norm_rating and is_low(norm_rating):
        return debt_rub >= THR_LOW_RUB
    if debt_rub >= THR_HIGH_RUB:
        return True
    if exchange_debt_bn is not None and exchange_debt_bn > 0:
        return debt_rub >= THR_DEBT_SHARE * (exchange_debt_bn * 1e9)
    return False


def known_issuer_inns(db_path: Path | str | None = None, raw_path: Path | str | None = None) -> set[str]:
    """Множество ИНН наших эмитентов (из карточек бумаг, кэша issuer_inn, seed-файла и cohort.csv)."""
    inns: set[str] = set()
    try:
        for row in db.get_bond_cards(db_path).values():
            card = row.get("card") or {}
            inn = str(card.get("EMITENT_INN") or card.get("INN") or "").strip()
            if inn.isdigit():
                inns.add(inn)
    except sqlite3.Error:
        pass
    try:
        rpath = Path(raw_path) if raw_path else db.raw_news_path()
        if rpath.exists():
            with closing(sqlite3.connect(rpath, timeout=10.0)) as conn:
                has = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='issuer_inn'").fetchone()
                if has:
                    for (inn,) in conn.execute("SELECT DISTINCT inn FROM issuer_inn WHERE inn IS NOT NULL").fetchall():
                        s = str(inn).strip()
                        if s.isdigit():
                            inns.add(s)
    except sqlite3.Error:
        pass
    if SEED_PATH.exists():
        try:
            data = json.loads(SEED_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                inns.update(k for k in data if str(k).isdigit())
        except (OSError, ValueError):
            pass
    cohort = Path(__file__).resolve().parent / "Autemn-research" / "altdata" / "cohort.csv"
    if cohort.exists():
        try:
            with cohort.open(encoding="utf-8") as f:
                for row in csv.DictReader(f):
                    k = str(row.get("key") or "").strip()
                    if k.isdigit():
                        inns.add(k)
        except OSError:
            pass
    return inns


def load_seed_if_empty(seed_path: Path | str | None = None, db_path: Path | str | None = None) -> int:
    """Если таблица fns_debts пуста, подгружает компактный срез из data/fns_debts_seed.json."""
    try:
        if db.count_fns_debts(db_path) > 0:
            return 0
    except sqlite3.Error:
        return 0
    path = Path(seed_path) if seed_path else SEED_PATH
    if not path.exists():
        return 0
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    if not isinstance(raw, dict):
        return 0
    rows = []
    for inn, val in raw.items():
        if not str(inn).isdigit() or not isinstance(val, dict):
            continue
        debt = val.get("debt_rub")
        as_of = val.get("as_of")
        if debt is not None and as_of:
            rows.append({"inn": str(inn), "debt_rub": float(debt), "as_of": str(as_of)})
    return db.upsert_fns_debts(rows, db_path)


def _to_float(val: Any) -> float:
    """Безопасное преобразование в float; пустая строка/None/пробелы → 0.0."""
    s = str(val or "").strip()
    return float(s) if s else 0.0


def _extract_doc_debt(elem: ET.Element) -> tuple[str | None, float, str]:
    as_of = _parse_date_ddmmyyyy(elem.attrib.get("ДатаСост"))
    inn = None
    total = 0.0
    for child in elem:
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "СведНП":
            cand = str(child.attrib.get("ИННЮЛ") or "").strip()
            if cand:
                inn = cand
        elif tag == "СведНедоим":
            val = child.attrib.get("ОбщСумНедоим")
            if val is not None and str(val).strip():
                total += _to_float(val)
            else:
                total += (_to_float(child.attrib.get("СумНедНалог"))
                          + _to_float(child.attrib.get("СумПени"))
                          + _to_float(child.attrib.get("СумШтраф")))
    return inn, round(total, 2), as_of


def parse_xml_stream(stream: Any, target_inns: set[str], out: dict[str, tuple[float, str]]) -> str | None:
    """Потоково читает один XML-поток ФНС через ElementTree.iterparse без удержания дерева в памяти.

    Отдельные документы одного ИНН (разные `ИдДок`) суммируются; повтор того же `ИдДок`
    не удваивает сумму (защита от дублей в выгрузке).
    """
    last_as_of: str | None = None
    root: ET.Element | None = None
    seen_docs: set[tuple[str, str]] = set()
    for event, elem in ET.iterparse(stream, events=("start", "end")):
        if event == "start":
            if root is None:
                root = elem
            continue
        tag = elem.tag.rsplit("}", 1)[-1]
        if tag == "Документ":
            inn, total, as_of = _extract_doc_debt(elem)
            if as_of:
                last_as_of = as_of
            if inn and (not target_inns or inn in target_inns):
                docid = str(elem.attrib.get("ИдДок") or "").strip()
                is_dup = bool(docid) and (inn, docid) in seen_docs
                if not is_dup:
                    if docid:
                        seen_docs.add((inn, docid))
                    prev = out.get(inn)
                    if prev is None:
                        out[inn] = (total, as_of or last_as_of or "")
                    else:
                        out[inn] = (round(prev[0] + total, 2), as_of or last_as_of or prev[1])
            elem.clear()
            if root is not None:
                root.clear()
    return last_as_of


def parse_zip_stream(zip_path: Path | str, target_inns: set[str]) -> tuple[dict[str, tuple[float, str]], str | None]:
    """Потоково разбирает каждый XML внутри ZIP-архива ФНС без распаковки на диск."""
    found: dict[str, tuple[float, str]] = {}
    as_of: str | None = None
    with zipfile.ZipFile(zip_path, "r") as zf:
        if sum(info.file_size for info in zf.infolist()) > MAX_UNPACKED_BYTES:
            raise UnpackedTooLargeError("архив ФНС слишком большой в распакованном виде")
        for name in zf.namelist():
            if not name.lower().endswith(".xml"):
                continue
            with zf.open(name, "r") as stream:
                seen_date = parse_xml_stream(stream, target_inns, found)
                if seen_date:
                    as_of = seen_date
    return found, as_of


def discover_zip_url(html_text: str) -> tuple[str | None, str | None]:
    """Извлекает URL последнего квартального ZIP-архива 7707329152-debtam и дату из имени файла."""
    matches = _ZIP_RE.findall(html_text or "")
    if not matches:
        return None, None
    url, stamp = max(matches, key=lambda item: item[1])
    return url, f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}"


def _tmp_dir() -> Path:
    """Каталог для временного ZIP на диске (не /tmp: на VPS /tmp — tmpfs, риск OOM при файле до 350 МБ)."""
    d = Path(__file__).resolve().parent / "Autemn-research"
    d.mkdir(parents=True, exist_ok=True)
    return d


def download_and_parse(
    zip_url: str,
    target_inns: set[str],
    *,
    client: httpx.Client | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Скачивает ZIP-файл ФНС во временный файл, потоково парсит нужные ИНН и гарантированно удаляет файл."""
    tmp_dir = _tmp_dir()
    if shutil.disk_usage(tmp_dir).free < MIN_FREE_DISK_BYTES:
        return {"ok": False, "status": "low_disk", "matched": 0, "as_of": None}

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(prefix="fns_debt_", suffix=".zip", delete=False, dir=tmp_dir) as tmp:
            tmp_path = Path(tmp.name)

        def _fetch(cl: httpx.Client) -> str | None:
            with cl.stream("GET", zip_url) as resp:
                resp.raise_for_status()
                cl_raw = str(resp.headers.get("Content-Length") or "").strip()
                if cl_raw.isdigit() and int(cl_raw) > MAX_ZIP_BYTES:
                    return "too_large"
                downloaded = 0
                with tmp_path.open("wb") as f:
                    for chunk in resp.iter_bytes(chunk_size=1024 * 1024):
                        downloaded += len(chunk)
                        if downloaded > MAX_ZIP_BYTES:
                            return "too_large"
                        f.write(chunk)
            return None

        if client is not None:
            err = _fetch(client)
        else:
            timeout = httpx.Timeout(connect=30.0, read=600.0, write=30.0, pool=30.0)
            with httpx.Client(timeout=timeout, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"}) as cl:
                err = _fetch(cl)
        if err:
            return {"ok": False, "status": err, "matched": 0, "as_of": None}

        try:
            found, as_of = parse_zip_stream(tmp_path, target_inns)
        except UnpackedTooLargeError:
            return {"ok": False, "status": "too_large_unpacked", "matched": 0, "as_of": None}
        rows = [{"inn": inn, "debt_rub": debt, "as_of": dt or as_of or date.today().isoformat()}
                for inn, (debt, dt) in found.items()]
        if not rows:
            return {"ok": False, "status": "empty_parse", "matched": 0, "as_of": as_of}
        saved = db.replace_fns_debts(rows, db_path)
        return {"ok": True, "status": "ok", "matched": saved, "as_of": as_of}
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def refresh(
    *,
    force: bool = False,
    today: date | None = None,
    db_path: Path | str | None = None,
    client: httpx.Client | None = None,
    log: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Скачивает и сохраняет свежий квартальный срез недоимки ФНС, если он обновился."""
    today = today or date.today()
    target_inns = known_issuer_inns(db_path)
    if not target_inns:
        return {"status": "no_inns"}
    state = db.get_state(STATE_KEY, db_path=db_path) or {}
    html_text = None

    def _get_page(cl: httpx.Client) -> str | None:
        for url in OPENDATA_URLS:
            try:
                r = cl.get(url)
                if r.status_code == 200:
                    return r.text
            except httpx.HTTPError:
                continue
        return None

    try:
        if client is not None:
            html_text = _get_page(client)
        else:
            with httpx.Client(timeout=30.0, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"}) as cl:
                html_text = _get_page(cl)
    except Exception as exc:  # noqa: BLE001
        log(f"[fns_debt] сайт ФНС недоступен: {exc}")
        db.set_state(STATE_KEY, {**state, "last_attempt": today.isoformat(), "last_error": str(exc)[:120]}, db_path)
        return {"status": "unavailable"}

    if not html_text:
        db.set_state(STATE_KEY, {**state, "last_attempt": today.isoformat(), "last_error": "no_page"}, db_path)
        return {"status": "unavailable"}

    zip_url, release_date = discover_zip_url(html_text)
    if not zip_url:
        db.set_state(STATE_KEY, {**state, "last_attempt": today.isoformat(), "last_error": "no_zip_link"}, db_path)
        return {"status": "unavailable"}

    if not force and state.get("zip_url") == zip_url and db.count_fns_debts(db_path) > 0:
        db.set_state(STATE_KEY, {**state, "last_checked": today.isoformat(), "last_attempt": today.isoformat()}, db_path)
        return {"status": "unchanged", "zip_url": zip_url, "release_date": release_date}

    try:
        res = download_and_parse(zip_url, target_inns, client=client, db_path=db_path)
    except Exception as exc:  # noqa: BLE001
        log(f"[fns_debt] не удалось скачать/разобрать архив ФНС: {exc}")
        db.set_state(STATE_KEY, {**state, "last_attempt": today.isoformat(), "last_error": str(exc)[:120]}, db_path)
        return {"status": "unavailable"}

    if not res.get("ok", True):
        log(f"[fns_debt] пустой разбор архива ФНС ({res.get('status')}): прежние данные сохранены")
        db.set_state(STATE_KEY, {**state, "last_attempt": today.isoformat(), "last_error": str(res.get("status") or "empty_parse")}, db_path)
        return {**res, "status": "unavailable", "zip_url": zip_url}

    db.set_state(STATE_KEY, {
        "last_checked": today.isoformat(),
        "last_attempt": today.isoformat(),
        "zip_url": zip_url,
        "release_date": release_date,
        "as_of": res.get("as_of"),
        "matched": res.get("matched", 0),
    }, db_path)
    log(f"[fns_debt] обновлено: {res.get('matched', 0)} эмитентов на {res.get('as_of')}")
    return {**res, "zip_url": zip_url}


def refresh_if_due(
    *,
    today: date | None = None,
    db_path: Path | str | None = None,
    client: httpx.Client | None = None,
    log: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Безопасное фоновое обновление ФНС: стартовый seed при пустой БД + проверка раз в 30 дней."""
    today = today or date.today()
    load_seed_if_empty(db_path=db_path)
    state = db.get_state(STATE_KEY, db_path=db_path) or {}
    last_checked = state.get("last_checked")
    if last_checked:
        try:
            if (today - date.fromisoformat(str(last_checked)[:10])).days < REFRESH_INTERVAL_DAYS:
                return {"status": "fresh"}
        except ValueError:
            pass
    last_attempt = state.get("last_attempt")
    if last_attempt:
        try:
            if (today - date.fromisoformat(str(last_attempt)[:10])).days < RETRY_AFTER_FAIL_DAYS:
                return {"status": "cooldown"}
        except ValueError:
            pass
    return refresh(today=today, db_path=db_path, client=client, log=log)


def _card_inn(card: dict[str, Any] | None) -> str:
    c = card or {}
    return str(c.get("EMITENT_INN") or c.get("INN") or "").strip()


def _inn_links(db_path: Path | str | None = None, raw_path: Path | str | None = None) -> dict[str, dict[str, set[str]]]:
    """Сопоставление ИНН -> {emitter_ids, isins, secids} из bond_cards и кэша issuer_inn."""
    links: dict[str, dict[str, set[str]]] = {}
    code_to_eid: dict[str, str] = {}
    eid_to_codes: dict[str, tuple[set[str], set[str]]] = {}

    def _slot(inn: str) -> dict[str, set[str]]:
        return links.setdefault(inn, {"emitter_ids": set(), "isins": set(), "secids": set()})

    try:
        for secid, row in db.get_bond_cards(db_path).items():
            sec_u = secid.upper()
            isin_u = str(row.get("isin") or "").upper()
            eid = str(row.get("emitter_id") or "").strip()
            if eid:
                code_to_eid[sec_u] = eid
                if isin_u:
                    code_to_eid[isin_u] = eid
                bucket = eid_to_codes.setdefault(eid, (set(), set()))
                bucket[0].add(sec_u)
                if isin_u:
                    bucket[1].add(isin_u)
            inn = _card_inn(row.get("card"))
            if not inn:
                continue
            s = _slot(inn)
            s["secids"].add(sec_u)
            if isin_u:
                s["isins"].add(isin_u)
            if eid:
                s["emitter_ids"].add(eid)
    except sqlite3.Error:
        pass
    try:
        rpath = Path(raw_path) if raw_path else db.raw_news_path()
        if rpath.exists():
            with closing(sqlite3.connect(rpath, timeout=10.0)) as conn:
                has = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='issuer_inn'").fetchone()
                if has:
                    for code, inn in conn.execute("SELECT code, inn FROM issuer_inn WHERE inn IS NOT NULL").fetchall():
                        inn_s = str(inn).strip()
                        if inn_s:
                            code_u = str(code).strip().upper()
                            s = _slot(inn_s)
                            s["isins"].add(code_u)
                            s["secids"].add(code_u)
                            eid = code_to_eid.get(code_u)
                            if eid:
                                s["emitter_ids"].add(eid)
                                sec_set, isin_set = eid_to_codes.get(eid, (set(), set()))
                                s["secids"].update(sec_set)
                                s["isins"].update(isin_set)
    except sqlite3.Error:
        pass
    return links


def invalidate_inn_cache() -> None:
    """Сбрасывает in-memory кэш индекса ИНН."""
    _INN_CACHE.clear()


def inn_map(db_path: Path | str | None = None, raw_path: Path | str | None = None) -> dict[str, dict[str, str]]:
    """Кэшируемый индекс ИНН за один проход по bond_cards и issuer_inn."""
    db_key = str(Path(db_path) if db_path else db.DB_PATH)
    rpath = Path(raw_path) if raw_path else db.raw_news_path()
    cache_key = (db_key, str(rpath))
    now_ts = time.monotonic()
    cached = _INN_CACHE.get(cache_key)
    if cached is not None and (now_ts - cached[0]) < INN_CACHE_TTL_SEC:
        return cached[1]

    by_eid: dict[str, str] = {}
    by_code: dict[str, str] = {}
    code_to_eid: dict[str, str] = {}
    eid_codes: dict[str, set[str]] = {}
    try:
        for secid, row in db.get_bond_cards(db_path).items():
            sec_u = secid.upper()
            isin_u = str(row.get("isin") or "").upper()
            eid = str(row.get("emitter_id") or "").strip()
            if eid:
                code_to_eid[sec_u] = eid
                if isin_u:
                    code_to_eid[isin_u] = eid
                bucket = eid_codes.setdefault(eid, set())
                bucket.add(sec_u)
                if isin_u:
                    bucket.add(isin_u)
            inn = _card_inn(row.get("card"))
            if inn:
                by_code.setdefault(sec_u, inn)
                if isin_u:
                    by_code.setdefault(isin_u, inn)
                if eid:
                    by_eid.setdefault(eid, inn)
    except sqlite3.Error:
        pass
    try:
        if rpath.exists():
            with closing(sqlite3.connect(rpath, timeout=10.0)) as conn:
                has = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='issuer_inn'").fetchone()
                if has:
                    for code, inn in conn.execute("SELECT code, inn FROM issuer_inn WHERE inn IS NOT NULL").fetchall():
                        inn_s = str(inn).strip()
                        code_u = str(code or "").strip().upper()
                        if not inn_s or not code_u:
                            continue
                        by_code.setdefault(code_u, inn_s)
                        eid = code_to_eid.get(code_u)
                        if eid:
                            by_eid.setdefault(eid, inn_s)
                            for sib in eid_codes.get(eid, ()):
                                by_code.setdefault(sib, inn_s)
    except sqlite3.Error:
        pass

    result = {"by_eid": by_eid, "by_code": by_code}
    _INN_CACHE[cache_key] = (now_ts, result)
    return result


def inn_for_item(item: dict[str, Any], db_path: Path | str | None = None, raw_path: Path | str | None = None) -> str | None:
    """ИНН бумаги/эмитента без сетевых запросов: из item или кэшируемого индекса inn_map."""
    if item.get("inn"):
        return str(item["inn"]).strip()
    idx = inn_map(db_path, raw_path)
    eid = str(item.get("emitter_id") or "").strip()
    if eid and eid in idx["by_eid"]:
        return idx["by_eid"][eid]
    for k in ("isin", "secid"):
        code = str(item.get(k) or "").strip().upper()
        if code and code in idx["by_code"]:
            return idx["by_code"][code]
    return None


def _worst_rating(isins: set[str], ratings: dict[str, dict[str, Any]]) -> str | None:
    from ratings import SCALE
    by_upper = {k.upper(): (v.get("rating") or None) for k, v in ratings.items()}
    found = [by_upper[i] for i in isins if by_upper.get(i) in SCALE]
    return max(found, key=SCALE.index) if found else None


def _cache_db_key(db_path: Path | str | None = None) -> str:
    return str(Path(db_path) if db_path else db.DB_PATH)


def _copy_tainted(data: dict[str, Any]) -> dict[str, Any]:
    return {
        k: (set(v) if isinstance(v, set) else dict(v) if isinstance(v, dict) else v)
        for k, v in data.items()
    }


def _max_as_of(debts: dict[str, dict[str, Any]], state: dict[str, Any]) -> str | None:
    dates = [
        str(row.get("as_of") or "")[:10]
        for row in debts.values()
        if str(row.get("as_of") or "")[:10]
    ]
    if dates:
        return max(dates)
    st_as_of = str(state.get("as_of") or "")[:10]
    return st_as_of or None


def source_status(today: date | None = None, db_path: Path | str | None = None) -> dict[str, Any]:
    """Состояние источника ФНС: 'ok' | 'stale' | 'empty' | 'error'."""
    ref = today or date.today()
    try:
        debts = db.get_fns_debts(db_path)
        state = db.get_state(STATE_KEY, db_path=db_path) or {}
    except sqlite3.Error as exc:
        return {
            "status": "error",
            "as_of": None,
            "last_checked": None,
            "last_attempt": None,
            "last_error": type(exc).__name__,
            "rows": 0,
            "age_days": None,
            "note": "Проверка ФНС не выполнена (ошибка чтения БД)",
        }
    as_of = _max_as_of(debts, state)
    age_days: int | None = None
    if as_of:
        try:
            age_days = (ref - date.fromisoformat(as_of)).days
        except ValueError:
            age_days = None
    last_checked = state.get("last_checked")
    rows = len(debts)
    is_stale = age_days is not None and age_days > STALE_DAYS
    if rows == 0:
        status = "stale" if (last_checked and is_stale) else ("ok" if last_checked else "empty")
    else:
        status = "stale" if is_stale else "ok"
    note = None
    if status == "stale":
        note = f"Данные ФНС устарели (срез на {_format_as_of(as_of)}, {age_days} дн. назад)"
    elif status == "empty":
        note = "База ФНС ещё не загружена"
    return {
        "status": status,
        "as_of": as_of,
        "last_checked": last_checked,
        "last_attempt": state.get("last_attempt"),
        "last_error": state.get("last_error"),
        "rows": rows,
        "age_days": age_days,
        "note": note,
    }


def tainted_issuers(
    db_path: Path | str | None = None,
    raw_path: Path | str | None = None,
    *,
    today: date | None = None,
) -> dict[str, Any]:
    """Все эмитенты/бумаги с недоимкой ФНС выше порога (для тихого карандаша `tainted`)."""
    ref = today or date.today()
    key = _cache_db_key(db_path)
    out: dict[str, Any] = {
        "inns": set(), "emitter_ids": set(), "isins": set(), "secids": set(), "reasons": {},
        "status": "empty", "as_of": None, "last_checked": None, "error": None,
        "stale": False, "used_fallback": False,
    }
    try:
        debts = db.get_fns_debts(db_path)
        state = db.get_state(STATE_KEY, db_path=db_path) or {}
    except sqlite3.Error as exc:
        err_name = type(exc).__name__
        print(f"[fns_debt] ошибка чтения БД ФНС: {err_name}")
        try:
            db.log_task("fns_debt_read", False, err_name, db_path=db_path)
        except Exception:  # noqa: BLE001
            pass
        cached = _LAST_GOOD_TAINTED.get(key)
        if cached:
            restored = _copy_tainted(cached)
            restored.update(status="error", error=err_name, used_fallback=True)
            return restored
        out.update(status="error", error=err_name)
        return out

    as_of = _max_as_of(debts, state)
    age_days: int | None = None
    if as_of:
        try:
            age_days = (ref - date.fromisoformat(as_of)).days
        except ValueError:
            age_days = None
    is_stale = bool(debts and age_days is not None and age_days > STALE_DAYS)
    if not debts:
        out.update(
            status="ok" if state.get("last_checked") else "empty",
            as_of=as_of,
            last_checked=state.get("last_checked"),
            stale=False,
        )
        _LAST_GOOD_TAINTED[key] = _copy_tainted(out)
        return out

    links = _inn_links(db_path, raw_path)
    try:
        ratings = db.get_ratings(db_path)
    except sqlite3.Error:
        ratings = {}
    try:
        ex_debts = default_risk.candidate_debts()
    except Exception:  # noqa: BLE001
        ex_debts = {}

    for inn, row in debts.items():
        lk = links.get(inn) or {"emitter_ids": set(), "isins": set(), "secids": set()}
        rating = _worst_rating(lk["isins"] | lk["secids"], ratings)
        ex_vals = [ex_debts[e] for e in lk["emitter_ids"] if ex_debts.get(e) is not None]
        ex_bn = max(ex_vals) if ex_vals else None
        if not is_above_threshold(row.get("debt_rub"), rating, ex_bn):
            continue
        reason = f"недоимка ФНС на {_format_as_of(row.get('as_of'))}: ≈{_money(row['debt_rub'])} ₽"
        out["inns"].add(inn)
        out["reasons"][f"inn:{inn}"] = reason
        for eid in lk["emitter_ids"]:
            out["emitter_ids"].add(eid)
            out["reasons"][f"e:{eid}"] = reason
        for isin in lk["isins"]:
            out["isins"].add(isin)
            out["reasons"][f"i:{isin}"] = reason
        for secid in lk["secids"]:
            out["secids"].add(secid)
            out["reasons"][f"s:{secid}"] = reason
    out.update(
        status="stale" if is_stale else "ok",
        as_of=as_of,
        last_checked=state.get("last_checked"),
        stale=is_stale,
    )
    _LAST_GOOD_TAINTED[key] = _copy_tainted(out)
    return out


def dossier_line(
    item: dict[str, Any],
    db_path: Path | str | None = None,
    raw_path: Path | str | None = None,
    *,
    today: date | None = None,
) -> str | None:
    """Справочная строка для «Дела эмитента», если у эмитента есть недоимка ФНС выше порога."""
    st = source_status(today=today, db_path=db_path)
    if st["status"] == "error":
        return "ФНС: проверка недоступна (ошибка чтения БД)."
    inn = inn_for_item(item, db_path, raw_path)
    if not inn:
        return None
    try:
        row = db.get_fns_debt(inn, db_path)
    except sqlite3.Error:
        return "ФНС: проверка недоступна (ошибка чтения БД)."
    if not row:
        return None
    rating = item.get("rating")
    if not rating and item.get("isin"):
        try:
            r = db.get_ratings(db_path).get(item["isin"]) or {}
            rating = r.get("rating")
        except sqlite3.Error:
            rating = None
    ex_bn = None
    eid = str(item.get("emitter_id") or "").strip()
    if not eid:
        try:
            eid = db.find_bond_emitter_id(item.get("isin"), item.get("secid"), db_path)
        except sqlite3.Error:
            eid = None
    if eid:
        try:
            ex_bn = default_risk.candidate_debts().get(eid)
        except Exception:  # noqa: BLE001
            ex_bn = None
    if not is_above_threshold(row.get("debt_rub"), rating, ex_bn):
        return None
    stale_mark = " (данные устарели)" if st["status"] == "stale" else ""
    return f"Налоговая недоимка ФНС на {_format_as_of(row.get('as_of'))}{stale_mark}: ≈{_money(row['debt_rub'])} ₽ — агент не предлагает докупать."
