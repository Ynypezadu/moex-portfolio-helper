"""Клиент публичного ISS MOEX API: котировки + купоны/амортизации."""
from __future__ import annotations

import math
import re
import ssl
import time
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import certifi
import httpx

BASE_URL = "https://iss.moex.com/iss"
MOEX_ISS_HOST = "iss.moex.com"
MOEX_ISS_ORIGIN = f"https://{MOEX_ISS_HOST}"
RUSSIAN_TRUSTED_CA_PATH = Path(__file__).resolve().parent / "data" / "russian_trusted_ca.pem"
TIMEZONE = ZoneInfo("Asia/Yekaterinburg")

_MOEX_CA_STATUS = "не инициализирован"


def _load_ca_file(ctx: ssl.SSLContext, path: Path) -> int:
    """Проверяет PEM-файл в пустом контексте и добавляет сертификаты в ctx без ошибки дублей."""
    if not path.is_file():
        raise FileNotFoundError(str(path))
    scratch = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    scratch.load_verify_locations(cafile=str(path))
    ders = scratch.get_ca_certs(binary_form=True)
    if not ders:
        raise ssl.SSLError(f"В файле нет сертификатов CA: {path}")
    pem = "\n".join(ssl.DER_cert_to_PEM_cert(der) for der in ders)
    ctx.load_verify_locations(cadata=pem)
    return len(ders)


def _build_moex_ssl_context(ca_path: Path | None = None) -> tuple[ssl.SSLContext, str]:
    """SSL-контекст строго для iss.moex.com: стандартные CA, SSL_CERT_FILE и data/russian_trusted_ca.pem."""
    # OpenSSL сам учитывает SSL_CERT_FILE и SSL_CERT_DIR. Остальные хосты оставляем HTTPX.
    ctx = ssl.create_default_context()
    ctx.load_verify_locations(cafile=certifi.where())

    target_ca = RUSSIAN_TRUSTED_CA_PATH if ca_path is None else Path(ca_path)
    if not target_ca.exists():
        status = f"файл не найден ({target_ca.name})"
        print(f"[moex_client] дополнительный CA для {MOEX_ISS_HOST} не найден: {target_ca}")
        return ctx, status
    if not target_ca.is_file():
        status = f"не файл ({target_ca.name})"
        print(f"[moex_client] дополнительный CA для {MOEX_ISS_HOST} не является файлом: {target_ca}")
        return ctx, status
    try:
        count = _load_ca_file(ctx, target_ca)
        return ctx, f"загружен ({count} серт.)"
    except (OSError, ssl.SSLError, ValueError) as exc:
        status = f"неверный PEM ({type(exc).__name__})"
        print(f"[moex_client] не удалось загрузить дополнительный CA {target_ca}: {exc}")
        return ctx, status


def _build_http_client(ca_path: Path | None = None) -> httpx.Client:
    """Переиспользуемый HTTP-клиент с доверием к российскому CA строго для https://iss.moex.com."""
    global _MOEX_CA_STATUS
    moex_ssl_ctx, ca_status = _build_moex_ssl_context(ca_path=ca_path)
    if ca_path is None:
        _MOEX_CA_STATUS = ca_status
    return httpx.Client(
        timeout=20.0,
        follow_redirects=True,
        mounts={
            MOEX_ISS_ORIGIN: httpx.HTTPTransport(verify=moex_ssl_ctx),
        },
    )


# Переиспользуемый HTTP-клиент: не открываем новое TLS на каждый из 120 запросов.
# Доверие к data/russian_trusted_ca.pem изолировано только на https://iss.moex.com.
_HTTP_CLIENT = _build_http_client()


class MoexError(httpx.HTTPError):
    pass


def _iter_exception_chain(exc: BaseException) -> Iterator[BaseException]:
    """Обходит цепочку исключений (__cause__, __context__, аргументы-исключения) без зацикливания."""
    stack: list[BaseException] = [exc]
    seen: set[int] = set()
    while stack:
        cur = stack.pop()
        obj_id = id(cur)
        if obj_id in seen:
            continue
        seen.add(obj_id)
        yield cur
        if cur.__cause__ is not None:
            stack.append(cur.__cause__)
        if cur.__context__ is not None:
            stack.append(cur.__context__)
        for arg in getattr(cur, "args", ()):
            if isinstance(arg, BaseException):
                stack.append(arg)


def _is_cert_verify_error(exc: BaseException) -> bool:
    """True, если сбой вызван отказом проверки TLS-сертификата (CERTIFICATE_VERIFY_FAILED)."""
    for cur in _iter_exception_chain(exc):
        if isinstance(cur, ssl.SSLCertVerificationError):
            return True
        if isinstance(cur, ssl.SSLError):
            reason = str(getattr(cur, "reason", "") or "").upper()
            if "CERTIFICATE_VERIFY_FAILED" in reason:
                return True
        text = str(cur).upper()
        if "CERTIFICATE_VERIFY_FAILED" in text or "CERTIFICATE VERIFY FAILED" in text:
            return True
    return False


def _cert_verify_detail(exc: BaseException) -> str:
    """Короткая причина сбоя проверки сертификата из цепочки исключений."""
    for cur in _iter_exception_chain(exc):
        if isinstance(cur, ssl.SSLCertVerificationError):
            return getattr(cur, "verify_message", None) or str(cur)
    for cur in _iter_exception_chain(exc):
        if isinstance(cur, ssl.SSLError):
            return str(cur)
    return str(exc) or type(exc).__name__


def _tls_error_message(url: str, exc: BaseException) -> str:
    """Понятная диагностика ошибки проверки TLS-сертификата без повторов."""
    detail = _cert_verify_detail(exc)
    host = (urlsplit(url).hostname or "").lower()
    if host == MOEX_ISS_HOST:
        return (
            f"Ошибка проверки TLS-сертификата (CERTIFICATE_VERIFY_FAILED) для {url}: {detail}. "
            f"Для {MOEX_ISS_HOST} используется data/russian_trusted_ca.pem ({_MOEX_CA_STATUS}), "
            "стандартные CA и SSL_CERT_FILE."
        )
    return (
        f"Ошибка проверки TLS-сертификата (CERTIFICATE_VERIFY_FAILED) для {url}: {detail}. "
        f"Для хоста {host or url} используются только стандартные CA и SSL_CERT_FILE "
        f"(data/russian_trusted_ca.pem применяется только к {MOEX_ISS_HOST})."
    )


_RETRY_STATUSES = {429, 500, 502, 503, 504}
CBR_ATTEMPTS, CBR_RETRY_PAUSE = 2, 3.0   # ЦБ зовут редко: одиночный сбой подтверждаем повтором


def _guard(source: str, kind: str, why: str = "", key: str | None = None) -> None:
    """Отметка сторожу данных (data_guard); сбой сторожа не мешает работе."""
    try:
        import data_guard
        args: list[Any] = [source] + ([why] if kind != "ok" else [])
        getattr(data_guard, kind)(*args, **({"key": key} if key else {}))
    except Exception:  # noqa: BLE001
        pass


def _get_json(url: str, params: dict[str, Any] | None = None, timeout: float = 60.0, retries: int = 3) -> dict[str, Any]:
    """GET с повторами через переиспользуемый клиент."""
    last_exc: Exception | None = None
    for attempt in range(retries):
        try:
            r = _HTTP_CLIENT.get(url, params=params, timeout=timeout)
            if r.status_code in _RETRY_STATUSES and attempt < retries - 1:
                last_exc = MoexError(f"MOEX ответил {r.status_code}: {url}")
                time.sleep(1.0 + attempt)  # временный отказ — повторяем как обрыв связи
                continue
            try:
                r.raise_for_status()
            except httpx.HTTPStatusError:
                # 4xx (кроме 429) по одной бумаге — источник жив; сбой — 429 и 5xx
                if r.status_code == 429 or r.status_code >= 500:
                    _guard("iss", "fail", f"HTTP {r.status_code}")
                else:
                    _guard("iss", "ok")
                raise
            try:
                payload = r.json()
            except ValueError as exc:  # 200, но не JSON (страница обслуживания)
                _guard("iss", "fail", "ответ не JSON")
                raise MoexError(f"MOEX вернул не JSON: {url}") from exc
            _guard("iss", "ok")
            return payload
        except (httpx.TransportError, ssl.SSLError) as exc:  # обрыв соединения / таймаут / TLS
            if _is_cert_verify_error(exc):
                _guard("iss", "fail", "ошибка проверки TLS-сертификата")
                raise MoexError(_tls_error_message(url, exc)) from exc
            if not isinstance(exc, httpx.TransportError):
                raise
            last_exc = exc
            if attempt < retries - 1:
                time.sleep(1.0 + attempt)  # пауза перед повтором
    _guard("iss", "fail", f"нет ответа после {retries} попыток")
    raise MoexError(f"MOEX не ответил после {retries} попыток: {url}") from last_exc


def _as_list(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Преобразует ответ ISS {'columns': [...], 'data': [[...], ...]} в список словарей."""
    cols = data.get("columns", [])
    return [dict(zip(cols, row)) for row in data.get("data", [])]


def _group_to_engine_market(group: str | None) -> tuple[str, str]:
    mapping = {
        "stock_shares": ("stock", "shares"),
        "stock_bonds": ("stock", "bonds"),
        "stock_etf": ("stock", "shares"),
        "stock_index": ("stock", "index"),
    }
    return mapping.get(group or "", ("stock", "bonds"))


def _norm_currency(cur: str | None) -> str:
    if not cur:
        return "RUB"
    cur = str(cur).strip().upper()
    if cur in ("SUR", "RUR"):
        return "RUB"
    return cur


def get_security_info(query: str, exact_only: bool = False) -> dict[str, Any] | None:
    """Ищет активный инструмент по ISIN/secid/ticker с точным совпадением.
    exact_only: без точного совпадения ISIN/secid вернуть None, а не первую похожую бумагу из поиска
    (иначе выдуманный нейросетью тикер превращался в чужую бумагу — аудит 2026-11-08)."""
    url = f"{BASE_URL}/securities.json"
    data = _get_json(url, params={"q": query, "iss.meta": "off"})
    rows = _as_list(data.get("securities", {}))

    # Точное совпадение по ISIN или secid (чтобы SBER не превратился в облигацию Сбера)
    query_up = (query or "").upper()
    exact = [
        r for r in rows
        if (r.get("isin") or "").upper() == query_up
        or (r.get("secid") or "").upper() == query_up
    ]
    if exact_only and not exact:
        return None
    candidates = exact or rows

    active = [r for r in candidates if r.get("is_traded")] or candidates
    if not active:
        return None
    row = active[0]
    return {
        "secid": row.get("secid"),
        "group": row.get("group"),
        "primary_boardid": row.get("primary_boardid"),
        "shortname": row.get("shortname"),
        "name": row.get("name"),
        "isin": row.get("isin"),
    }


def get_market_data(
    query: str,
    cached_secid: str | None = None,
    sec_type: str | None = None,
    exact_only: bool = False,
) -> dict[str, Any] | None:
    """
    Возвращает текущие рыночные данные строго по основной доске инструмента.
    Если cached_secid передан, используем его и пропускаем get_security_info.
    sec_type гарантирует правильный рынок (акции vs облигации).
    """
    secid = cached_secid
    info: dict[str, Any] | None = None
    if not secid:
        info = get_security_info(query, exact_only=exact_only)
        if not info or not info.get("secid"):
            return None
        secid = info["secid"]

    # Определяем рынок по sec_type (если известен) или по group из MOEX
    if sec_type == "stock":
        engine, market = "stock", "shares"
        primary_boardid = "TQBR"
    elif sec_type in ("bond", "eurobond"):
        engine, market = "stock", "bonds"
        primary_boardid = None
    else:
        engine, market = _group_to_engine_market(info.get("group") if info else None)
        primary_boardid = info.get("primary_boardid") if info else None

    url = f"{BASE_URL}/engines/{engine}/markets/{market}/securities/{secid}.json"
    data = _get_json(url, params={"iss.meta": "off"})

    sec_rows = _as_list(data.get("securities", {}))
    md_rows = _as_list(data.get("marketdata", {}))
    if not sec_rows:
        return None

    # Fallback доски, если primary_boardid отсутствует
    fallback_boards = {
        "stock_shares": ("TQBR",),
        "stock_bonds": ("TQCB", "TQOB", "TQIR", "TQOD"),
        "stock_etf": ("TQBR",),
        "stock_index": ("SNDX",),
    }
    group = info.get("group") if info else ("stock_shares" if sec_type == "stock" else "stock_bonds")
    preferred_boards = (primary_boardid,) if primary_boardid else fallback_boards.get(group, ())

    def _match_board(row: dict[str, Any]) -> bool:
        if not preferred_boards:
            return True
        bid = (row.get("BOARDID") or "").upper()
        return bid in preferred_boards

    sec = next((r for r in sec_rows if _match_board(r)), sec_rows[0])
    md = next((r for r in md_rows if _match_board(r)), md_rows[0] if md_rows else {})

    boardid = (sec.get("BOARDID") or md.get("BOARDID") or primary_boardid or "").upper()

    prev_price = md.get("PREVPRICE") or sec.get("PREVPRICE")
    last = md.get("LAST") or sec.get("LAST")
    market_price = md.get("MARKETPRICE")

    live_price = last or market_price or prev_price

    # Приоритет: готовое дневное изменение по основной доске
    change_pct = md.get("LASTTOPREVPRICE")
    if change_pct is None and live_price and prev_price:
        try:
            change_pct = (float(live_price) / float(prev_price) - 1) * 100
        except (TypeError, ValueError, ZeroDivisionError):
            change_pct = None

    offer_date = md.get("OFFERDATE") or sec.get("OFFERDATE")
    if offer_date and str(offer_date).startswith("0000"):
        offer_date = None

    ytm = _clean_float(md.get("YIELD") or sec.get("YIELD"))
    faceunit = _norm_currency(sec.get("FACEUNIT") or md.get("FACEUNIT"))
    facevalue = _clean_float(sec.get("FACEVALUE"))
    accruedint = _clean_float(sec.get("ACCRUEDINT"))

    return {
        "secid": secid,
        "isin": query,
        "boardid": boardid,
        "live_price": _clean_float(live_price),
        "price_change_pct": _clean_float(change_pct),
        "currency": _norm_currency(sec.get("CURRENCYID") or md.get("CURRENCYID")),
        "facevalue": facevalue,
        "faceunit": faceunit,
        "ytm": ytm,
        "duration_days": _clean_float(md.get("DURATION")),
        "offer_date": _parse_moex_date(offer_date),
        "accruedint": accruedint,
        "prev_price": _clean_float(prev_price),
        "engine": engine,
        "market": market,
    }


_LOT_CACHE: dict[str, dict[str, float | None]] = {}


def get_lot_info(secid: str, sec_type: str | None = "stock") -> dict[str, float | None]:
    """Лот (сколько бумаг в одном лоте: 1, 10, 100…) и шаг цены. None в поле — биржа не ответила."""
    if not secid:
        return {"lot": None, "step": None}
    if secid in _LOT_CACHE:
        return _LOT_CACHE[secid]
    market = "bonds" if sec_type in ("bond", "eurobond") else "shares"
    try:
        data = _get_json(f"{BASE_URL}/engines/stock/markets/{market}/securities/{secid}.json",
                         params={"iss.meta": "off", "iss.only": "securities",
                                 "securities.columns": "SECID,BOARDID,LOTSIZE,MINSTEP"}, timeout=15.0, retries=2)
    except Exception as exc:  # noqa: BLE001
        print(f"[moex] lot size failed for {secid}: {exc}")
        return {"lot": None, "step": None}
    rows = _as_list(data.get("securities", {}))
    row = next((r for r in rows if r.get("BOARDID") in ("TQBR", "TQCB", "TQOB")), rows[0] if rows else {})
    lot, step = _clean_float(row.get("LOTSIZE")), _clean_float(row.get("MINSTEP"))
    _LOT_CACHE[secid] = {"lot": lot if lot and lot >= 1 else None, "step": step if step and step > 0 else None}
    return _LOT_CACHE[secid]


def _clean_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


CURRENCY_TICKERS = {
    "USD": "USD000UTSTOM",
    "CNY": "CNYRUB_TOM",
    "EUR": "EURRUB_TOM",
}


_FX_CACHE: dict[str, tuple[float, float]] = {}   # валюта → (курс, время записи)
FX_CACHE_TTL_SEC = 6 * 3600
FX_STALE_MAX_SEC = 3 * 24 * 3600   # биржа и ЦБ молчат — берём последний известный курс не старше трёх суток
FX_RETRY_SEC = 120
_FX_FAIL: dict[str, float] = {}
_FX_SRC: dict[str, str] = {}      # валюта → источник последнего удачного get_currency_rate (кладётся внутри, читает fx_rate)
_FX_META: dict[str, str] = {}     # валюта → источник курса, лежащего в _FX_CACHE


def remember_fx_rate(currency: str, rate: float | None, source: str | None = None) -> None:
    """Запоминает курс в памяти процесса вместе с источником: position_value и подбор берут курс отсюда."""
    cur = _norm_currency(currency)
    if rate and rate > 0 and cur != "RUB":
        _FX_CACHE[cur] = (float(rate), time.time())
        _FX_META[cur] = source or "биржа"


def fx_rate_info(currency: str) -> dict[str, Any] | None:
    """Последний известный курс с источником и датой (по Москве): {'rate', 'source', 'date'}; None — курса в памяти нет."""
    cur = _norm_currency(currency)
    hit = _FX_CACHE.get(cur)
    if not hit:
        return None
    return {"rate": hit[0], "source": _FX_META.get(cur, "биржа"),
            "date": datetime.fromtimestamp(hit[1], ZoneInfo("Europe/Moscow")).date().isoformat()}


def cached_fx_rate(currency: str) -> float | None:
    """Курс из памяти (не старше 6 часов) или None — без обращения к бирже."""
    hit = _FX_CACHE.get(_norm_currency(currency))
    return hit[0] if hit and time.time() - hit[1] <= FX_CACHE_TTL_SEC else None


def stale_fx_rate(currency: str) -> float | None:
    """Запасной путь сторожа данных: последний известный курс (старше TTL, но не старше FX_STALE_MAX_SEC)."""
    hit = _FX_CACHE.get(_norm_currency(currency))
    return hit[0] if hit and time.time() - hit[1] <= FX_STALE_MAX_SEC else None


def fx_rate_age_days(currency: str) -> float | None:
    """Возраст последнего известного курса в сутках (None — курса в памяти нет)."""
    hit = _FX_CACHE.get(_norm_currency(currency))
    return (time.time() - hit[1]) / 86400 if hit else None


def stale_fx_note(currency: str) -> str | None:
    """«курс от 16.11», если курс из памяти старше суток (запасной путь сторожа данных); иначе None."""
    age = fx_rate_age_days(currency)
    if age is None or age < 1:
        return None
    return f"курс от {datetime.fromtimestamp(_FX_CACHE[_norm_currency(currency)][1]):%d.%m}"


def fx_rate(currency: str) -> float | None:
    """Курс валюты к рублю: из памяти, иначе с биржи (и запоминаем)."""
    cur = _norm_currency(currency)
    if cur == "RUB":
        return 1.0
    hit = cached_fx_rate(cur)
    if hit is not None:
        return hit
    if time.time() - _FX_FAIL.get(cur, 0.0) < FX_RETRY_SEC:
        return stale_fx_rate(cur)   # недавно не ответили — повторяем не чаще раза в две минуты (position_value зовут часто)
    _FX_SRC.pop(cur, None)
    rate = get_currency_rate(cur)
    if rate:
        remember_fx_rate(cur, rate, _FX_SRC.pop(cur, None))
    else:
        _FX_FAIL[cur] = time.time()
        return stale_fx_rate(cur)
    return rate


def get_currency_rate(currency: str) -> float | None:
    """Текущий курс валюты к рублю по MOEX (для USD/CNY/EUR)."""
    currency = _norm_currency(currency)
    if currency == "RUB":
        return 1.0
    ticker = CURRENCY_TICKERS.get(currency)
    if not ticker:
        return None
    url = (
        f"{BASE_URL}/engines/currency/markets/selt/securities/{ticker}.json"
    )
    try:
        data = _get_json(url, params={"iss.meta": "off", "marketdata.columns": "LAST"})
    except (httpx.HTTPError, MoexError):
        return None
    md_rows = _as_list(data.get("marketdata", {}))
    for row in md_rows:
        if row.get("LAST"):
            _FX_SRC[currency] = "биржа (последняя сделка)"
            return _clean_float(row["LAST"])
    sec_rows = _as_list(data.get("securities", {}))
    if sec_rows and _clean_float(sec_rows[0].get("PREVPRICE")):
        _FX_SRC[currency] = "биржа (закрытие вчера)"
        return _clean_float(sec_rows[0].get("PREVPRICE"))
    rate = _cbr_rate(currency)
    if rate:
        _FX_SRC[currency] = "ЦБ"
    return rate


def parse_cbr_daily(content: bytes, currency: str) -> float | None:
    """Курс за 1 единицу валюты из XML ЦБ (XML_daily.asp): разбор по блокам Valute, а не регуляркой через блоки.
    Нет такой валюты или нет числа — None."""
    root = ET.fromstring(content)   # кодировка windows-1251 берётся из объявления самого XML
    for block in root.iter("Valute"):
        if (block.findtext("CharCode") or "").strip().upper() != currency.upper():
            continue
        text = (block.findtext("VunitRate") or "").strip()
        if text:
            return _clean_float(text.replace(",", "."))
        value, nominal = _clean_float((block.findtext("Value") or "").replace(",", ".")), _clean_float(block.findtext("Nominal"))
        return value / nominal if value and nominal else None
    return None


def _cbr_rate(currency: str) -> float | None:
    """Запасной курс — официальный курс ЦБ (cbr.ru, XML за день: доллар, евро, юань), затем ISS (доллар, евро):
    у EURRUB_TOM на бирже бывает пустой ответ (18.11.2026)."""
    for attempt in range(CBR_ATTEMPTS):   # сбой ЦБ засчитывается сторожу, только если повтор тоже не удался
        try:
            r = httpx.get("https://www.cbr.ru/scripts/XML_daily.asp", timeout=15.0)
            r.raise_for_status()
            rate = parse_cbr_daily(r.content, currency)
            _guard("cbr", "ok")
            if rate:
                return rate
            break   # ЦБ ответил, но этой валюты нет — это не сбой источника
        except Exception as exc:  # noqa: BLE001
            if _is_cert_verify_error(exc):
                _guard("cbr", "fail", "ошибка проверки TLS-сертификата")
                print(f"[moex_client] {_tls_error_message('https://www.cbr.ru/scripts/XML_daily.asp', exc)}")
                break
            if attempt == CBR_ATTEMPTS - 1:
                _guard("cbr", "fail", type(exc).__name__)
            else:
                time.sleep(CBR_RETRY_PAUSE)
    key = {"USD": "CBRF_USD_LAST", "EUR": "CBRF_EUR_LAST"}.get(currency)
    if not key:
        return None
    try:
        data = _get_json(f"{BASE_URL}/statistics/engines/currency/markets/selt/rates.json", params={"iss.meta": "off"})
    except (httpx.HTTPError, MoexError):
        return None
    rows = _as_list(data.get("cbrf", {}))
    return _clean_float(rows[0].get(key)) if rows else None


def _current_month() -> str:
    return datetime.now(TIMEZONE).strftime("%Y-%m")


def _parse_moex_date(value: Any) -> date | None:
    if value is None:
        return None
    s = str(value)[:10]
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        return None


def _estimate_coupon_per_bond(
    item: dict[str, Any],
    row: dict[str, Any],
    rate: float | None,
    currency: str,
) -> float:
    """Оценочный купон, если MOEX не вернул value/value_rub (флоатеры / будущие купоны)."""
    rate_pct = item.get("coupon_rate") or row.get("valueprc") or 21.0
    rate_pct = _clean_float(rate_pct) or 21.0

    nom = row.get("facevalue") or item.get("nominal") or 1000.0
    nom = _clean_float(nom) or 1000.0

    start = _parse_moex_date(row.get("startdate"))
    end = _parse_moex_date(row.get("coupondate"))
    if start and end:
        days = (end - start).days
        if days <= 0:
            days = 30
    else:
        days = 30

    per_bond = nom * (rate_pct / 100.0) * (days / 365.0)
    if currency != "RUB" and rate is not None:
        per_bond *= rate
    return per_bond


def _per_bond_rub(
    row: dict[str, Any],
    rate: float | None,
    currency: str,
) -> float | None:
    """Возвращает сумму выплаты на одну бумагу в рублях, если возможно."""
    value_rub = _clean_float(row.get("value_rub"))
    if value_rub is not None:
        return value_rub

    value = _clean_float(row.get("value"))
    if value is not None:
        if currency != "RUB" and rate is not None:
            return value * rate
        return value

    return None


_payment_schedule_cache: ContextVar[dict[str, dict[str, Any]] | None] = ContextVar(
    "payment_schedule_cache", default=None)


@contextmanager
def payment_schedule_scope() -> Iterator[None]:
    """Переиспользует успешный ответ ISS между расчётами одной загрузки отчёта."""
    token = _payment_schedule_cache.set({})
    try:
        yield
    finally:
        _payment_schedule_cache.reset(token)


def _payment_schedule(secid: str) -> dict[str, Any]:
    cache = _payment_schedule_cache.get()
    if cache is not None and secid in cache:
        return cache[secid]
    url = f"{BASE_URL}/securities/{secid}/bondization.json"
    data = _get_json(url, params={"iss.meta": "off", "limit": "unlimited"})
    for key, date_column in (("coupons", "coupondate"), ("amortizations", "amortdate")):
        block = data.get(key) if isinstance(data, dict) else None
        columns = block.get("columns") if isinstance(block, dict) else None
        rows = block.get("data") if isinstance(block, dict) else None
        if not isinstance(columns, list) or not isinstance(rows, list) or (rows and date_column not in columns):
            raise MoexError(f"MOEX не вернул таблицу {key} для {secid}")
    if cache is not None:
        cache[secid] = {key: data[key] for key in ("coupons", "amortizations")}
    return data


def calculate_current_month_cashflows(
    portfolio_items: list[dict[str, Any]],
) -> dict[str, Any]:
    """
    Считает купоны и амортизации/погашения по облигациям портфеля
    на текущий календарный месяц.
    """
    month = _current_month()
    return {"month": month, **calculate_cashflows(portfolio_items, {month})}


def calculate_cashflows(
    portfolio_items: list[dict[str, Any]],
    months: set[str],
) -> dict[str, Any]:
    """Купоны и амортизации/погашения по облигациям портфеля за указанные месяцы (YYYY-MM).
    Один запрос расписания на бумагу, сколько бы месяцев ни спросили (для листания календаря на сайте)."""
    total_coupons = 0.0
    total_amort = 0.0
    flows: list[dict[str, Any]] = []
    failed_isins: list[str] = []  # бумаги, по которым расписание не получили (их старые выплаты не стираем)

    # кэшируем курсы и расписания выплат внутри одного прогона (если бумага на двух счетах)
    rates: dict[str, float | None] = {"RUB": 1.0}
    schedules: dict[str, dict[str, Any]] = {}

    for item in portfolio_items:
        sec_type = item.get("sec_type")
        if sec_type not in ("bond", "eurobond"):
            continue
        isin = item.get("isin")
        name = item.get("name")
        if not isin:
            continue
        qty = float(item.get("quantity") or 0)
        if qty <= 0:
            continue

        time.sleep(0.05)  # бережём CPU VPS и не давим на ISS MOEX

        # Валюта номинала приоритетно из MOEX (faceunit), чтобы USD/CNY облигации считались верно
        currency = _norm_currency(item.get("faceunit") or item.get("currency"))
        if currency not in rates:
            rates[currency] = get_currency_rate(currency)
        rate = rates[currency]
        rate_stale = False

        # Нет свежего курса — берём последний запомненный. Константу (85/12/92) не подставляем.
        if rate is None and currency not in ("RUB", "RUR"):
            remembered = fx_rate(currency)
            if remembered is None or not math.isfinite(remembered) or remembered <= 0:
                print(f"[moex_client] нет курса для {currency}, пропускаем {isin}")
                failed_isins.append(isin)  # расчёт не удался — прежние выплаты бумаги не стираем
                continue
            rate = remembered
            age = fx_rate_age_days(currency)
            rate_stale = age is None or age >= 1

        # Для ОФЗ bondization.json по ISIN часто пуст — используем secid из portfolio, если сохранён
        secid = item.get("secid") or isin
        if not item.get("secid"):
            try:
                info = get_security_info(isin)
                if info and info.get("secid"):
                    secid = info["secid"]
            except Exception as exc:  # noqa: BLE001
                print(f"[moex_client] get_security_info failed for {isin}: {exc}")

        try:
            if secid not in schedules:
                schedules[secid] = _payment_schedule(secid)
            data = schedules[secid]
        except (httpx.HTTPError, MoexError) as exc:
            print(f"[moex_client] bondization failed for {isin} ({secid}): {exc}")
            failed_isins.append(isin)
            continue

        coupons = _as_list(data.get("coupons", {}))
        amortizations = _as_list(data.get("amortizations", {}))

        # Deduplicate по isin + date, чтобы не дублировать выплату, если MOEX и отчёт ВТБ совпадают
        seen_coupon_keys: set[tuple[str, str]] = set()

        for row in coupons:
            pay_date = row.get("coupondate")
            if not pay_date or str(pay_date)[:7] not in months:
                continue
            pay_date_str = str(pay_date)
            key = (isin, pay_date_str)
            if key in seen_coupon_keys:
                continue
            seen_coupon_keys.add(key)

            per_bond = _per_bond_rub(row, rate, currency)
            estimated = per_bond is None
            if per_bond is None:
                per_bond = _estimate_coupon_per_bond(item, row, rate, currency)

            coupon_rub = per_bond * qty
            total_coupons += coupon_rub
            flows.append({
                "account_id": item.get("account_id"),
                "account_type": item.get("account_type") or "broker",
                "account_label": item.get("account_label") or "БС",
                "isin": isin,
                "name": name,
                "pay_date": pay_date_str,
                "coupon_rub": round(coupon_rub, 2),
                "amort_rub": 0.0,
                "currency": currency,
                "rate": rate,
                "rate_stale": rate_stale,
                "quantity": qty,
                "estimated": estimated,  # сумма купона ещё не объявлена — посчитана по ставке
            })

        for row in amortizations:
            pay_date = row.get("amortdate")
            if not pay_date or str(pay_date)[:7] not in months:
                continue
            per_bond = _per_bond_rub(row, rate, currency)
            amort_estimated = per_bond is None
            if per_bond is None:
                # fallback: valueprc от номинала
                valueprc = _clean_float(row.get("valueprc")) or 0.0
                facevalue = _clean_float(row.get("facevalue")) or _clean_float(item.get("nominal")) or 1000.0
                per_bond = facevalue * (valueprc / 100.0)
                if currency != "RUB" and rate is not None:
                    per_bond *= rate

            amort_rub = per_bond * qty
            total_amort += amort_rub
            flows.append({
                "account_id": item.get("account_id"),
                "account_type": item.get("account_type") or "broker",
                "account_label": item.get("account_label") or "БС",
                "isin": isin,
                "name": name,
                "pay_date": str(pay_date),
                "coupon_rub": 0.0,
                "amort_rub": round(amort_rub, 2),
                "currency": currency,
                "rate": rate,
                "rate_stale": rate_stale,
                "quantity": qty,
                "estimated": amort_estimated,
            })

        # Если в отчёте ВТБ указана coupon_date в текущем месяце, а MOEX не вернул — добавляем оценку
        report_coupon_date = item.get("coupon_date")
        report_key = (isin, str(report_coupon_date)) if report_coupon_date else None
        if (
            report_coupon_date
            and str(report_coupon_date)[:7] in months
            and report_key not in seen_coupon_keys
        ):
            rate_pct = item.get("coupon_rate") or 21.0
            rate_pct = _clean_float(rate_pct) or 21.0
            nom = _clean_float(item.get("nominal")) or 1000.0
            per_bond = nom * (rate_pct / 100.0) * (30.0 / 365.0)
            if currency != "RUB" and rate is not None:
                per_bond *= rate
            coupon_rub = per_bond * qty
            total_coupons += coupon_rub
            flows.append({
                "account_id": item.get("account_id"),
                "account_type": item.get("account_type") or "broker",
                "account_label": item.get("account_label") or ("ИИС-3" if item.get("account_type") == "iis3" else "БС"),
                "isin": isin,
                "name": name,
                "pay_date": str(report_coupon_date),
                "coupon_rub": round(coupon_rub, 2),
                "amort_rub": 0.0,
                "currency": currency,
                "rate": rate,
                "rate_stale": rate_stale,
                "quantity": qty,
                "estimated": True,  # дата из отчёта ВТБ, сумма — оценка
            })

    flows.sort(key=lambda x: (x["pay_date"], x["name"] or ""))
    return {
        "total_coupons_rub": round(total_coupons, 2),
        "total_amort_rub": round(total_amort, 2),
        "flows": flows,
        "failed_isins": failed_isins,
    }


def _last_listing_day(isin: str, today: date, *, secid: str | None = None) -> str | None:
    """Дата окончания допуска, только если ISS явно закрыл все режимы этого выпуска.

    Ошибки запроса и битого ответа ISS пробрасываются, чтобы вызывающий код не путал сбой с открытыми торгами.
    """
    key = secid or isin
    if not re.fullmatch(r"[A-Z0-9._-]+", key):
        return None
    data = _get_json(f"{BASE_URL}/securities/{key}.json",
                     params={"iss.meta": "off", "iss.only": "boards,description" if secid else "boards"},
                     timeout=4.0, retries=1)
    if not isinstance(data, dict) or "boards" not in data:
        raise MoexError(f"некорректный ответ boards для {key}")
    boards = _as_list(data["boards"])
    if secid:
        if "description" not in data:
            raise MoexError(f"некорректный ответ description для {key}")
        card = {r["name"]: r["value"] for r in _as_list(data["description"])}
        if card.get("ISIN") != isin or card.get("SECID") != secid:
            return None
    if not any((secid or r.get("market") == "bonds") and r.get("is_primary") == 1 for r in boards):
        return None
    dates = []
    for row in boards:
        if row.get("secid") != key or row.get("is_traded") != 0:
            return None
        raw_end = row.get("listed_till")
        if not isinstance(raw_end, str) or not raw_end.strip():
            return None
        try:
            end = date.fromisoformat(raw_end.strip()[:10])
        except ValueError:
            return None
        if end >= today:
            return None
        dates.append(end)
    return max(dates).isoformat()


def enrich_portfolio(portfolio_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Добавляет live_price, price_change_pct, ytm, secid, offer_date, faceunit, facevalue, accruedint к элементам портфеля.
    Каждая бумага обёрнута в try/except, чтобы сбой по одной не ронял обновление всего портфеля."""
    enriched = []
    listing_days: dict[str, str | None] = {}
    today = datetime.now(ZoneInfo("Europe/Moscow")).date()
    cache: dict[tuple[str, str | None], dict[str, Any] | None] = {}
    for item in portfolio_items:
        isin = item.get("isin")
        if not isin:
            enriched.append(item)
            continue
        if "listing_ended" in item:
            item = dict(item)
            item.pop("listing_ended")
        cache_key = (str(isin).upper(), item.get("sec_type"))
        ok = False
        try:
            if cache_key in cache:
                md = cache[cache_key]
            else:
                time.sleep(0.05)  # бережём CPU VPS и не давим на ISS MOEX
                md = get_market_data(isin, cached_secid=item.get("secid"), sec_type=item.get("sec_type"))
                cache[cache_key] = md
            if md:
                ok = True
                item = dict(item)
                item["live_price"] = md.get("live_price")
                item["price_change_pct"] = md.get("price_change_pct")
                item["secid"] = md.get("secid") or item.get("secid")
                item["ytm"] = md.get("ytm")
                item["duration_days"] = md.get("duration_days")
                item["offer_date"] = md.get("offer_date")
                item["faceunit"] = md.get("faceunit")
                item["facevalue"] = md.get("facevalue")
                item["accruedint"] = md.get("accruedint")
                if (md.get("faceunit") or "RUB") != "RUB":
                    fx_rate(md["faceunit"])   # курс — в память для position_value (валютные облигации)
        except Exception as exc:  # noqa: BLE001
            print(f"[moex_client] enrich failed for {isin}: {exc}")
        # При недоступности рынка не умножаем таймауты на весь портфель.
        code = cache_key[0]
        if (cache_key in cache and item.get("sec_type") in ("bond", "eurobond")
                and (not ok or not item.get("live_price")) and re.fullmatch(r"[A-Z]{2}[A-Z0-9]{9}[0-9]", code)):
            if code not in listing_days and len(listing_days) < 4:
                try:
                    listing_days[code] = _last_listing_day(code, today)
                except Exception as exc:  # noqa: BLE001
                    print(f"[moex_client] не подтверждён срок обращения {code}: {type(exc).__name__}")
                    listing_days[code] = None
            if listing_days.get(code):
                # Прежняя биржевая цена не должна перевешивать отчёт ВТБ.
                item = dict(item, listing_ended=listing_days[code], live_price=None,
                            price_change_pct=None, ytm=None, duration_days=None)
                ok = False
        if not ok:
            # биржа не ответила: старое дневное изменение уже не сегодняшнее, цену оставляем (для оценки стоимости)
            item = dict(item)
            item["price_change_pct"] = None
        item["exchange_ok"] = ok
        enriched.append(item)
    return enriched


def get_moex_index_change() -> float | None:
    """Изменение индекса МосБиржи (IMOEX) за день в процентах с fallback."""
    try:
        url = f"{BASE_URL}/engines/stock/markets/index/securities/IMOEX.json"
        data = _get_json(url, params={"iss.meta": "off"})
        md_rows = _as_list(data.get("marketdata", {}))
        sec_rows = _as_list(data.get("securities", {}))
        md = md_rows[0] if md_rows else {}
        sec = sec_rows[0] if sec_rows else {}

        # Основной вариант: готовое изменение к предыдущему закрытию.
        # У индексов ISS отдаёт его в LASTCHANGEPRC (поля LASTTOPREVPRICE там нет).
        change = _clean_float(md.get("LASTCHANGEPRC") or md.get("LASTTOPREVPRICE"))
        if change is not None:
            return change

        # Fallback: считаем от текущего значения и открытия/последнего
        current = _clean_float(md.get("CURRENTVALUE") or md.get("LAST"))
        base = _clean_float(md.get("OPENVALUE") or md.get("LASTVALUE") or sec.get("PREVPRICE"))
        if current is not None and base and base != 0:
            return round((current / base - 1) * 100, 2)
        return None
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# Дневная история (для оценки прогнозов и проверки сигналов на прошлом)
# ---------------------------------------------------------------------------

def get_index_change(index: str) -> float | None:
    """Живое изменение индекса за день к предыдущему закрытию, % (LASTCHANGEPRC ISS). Нет данных — None."""
    try:
        data = _get_json(f"{BASE_URL}/engines/stock/markets/index/securities/{index}.json", params={"iss.meta": "off"})
        md_rows = _as_list(data.get("marketdata", {}))
        return _clean_float((md_rows[0] if md_rows else {}).get("LASTCHANGEPRC"))
    except Exception:  # noqa: BLE001
        return None


def get_index_value(index: str = "IMOEX") -> float | None:
    """Текущее значение индекса (IMOEX, RGBITR)."""
    try:
        url = f"{BASE_URL}/engines/stock/markets/index/securities/{index}.json"
        data = _get_json(url, params={"iss.meta": "off"})
        md_rows = _as_list(data.get("marketdata", {}))
        md = md_rows[0] if md_rows else {}
        return _clean_float(md.get("CURRENTVALUE") or md.get("LASTVALUE"))
    except Exception:  # noqa: BLE001
        return None


MAX_HISTORY_PAGES = 200
MAX_CANDLE_PAGES = 100
MAX_INTRADAY_PAGES = 20
_HISTORY_LIMIT = 100
_CANDLE_LIMIT = 500


def _workday_flag(raw_date: Any, raw_flag: Any) -> tuple[str, bool] | None:
    """Пара (YYYY-MM-DD, рабочий день) или None, если строка dailytable битая."""
    text = str(raw_date).strip() if raw_date is not None else ""
    iso = text[:10]
    if len(iso) != 10:
        return None
    try:
        if date.fromisoformat(iso).isoformat() != iso:
            return None
    except ValueError:
        return None
    flag: Any = raw_flag.strip() if isinstance(raw_flag, str) else raw_flag
    if isinstance(flag, bool):
        return iso, flag
    if isinstance(flag, (int, float)) and flag in (0, 1):
        return iso, flag == 1
    if flag in ("0", "1"):
        return iso, flag == "1"
    return None


def fetch_dailytable() -> dict[str, bool] | None:
    """Календарь фондового рынка MOEX: {YYYY-MM-DD: is_work_day == 1}.

    Пустой ответ и ошибка — None. start_time не читаем: доп. сессия выходного
    приходит как is_work_day=0 с непустым start_time.
    """
    url = f"{BASE_URL}/engines/stock.json"
    try:
        data = _get_json(
            url, params={"iss.meta": "off", "iss.only": "dailytable"}, timeout=60.0, retries=3,
        )
    except Exception:  # noqa: BLE001 — сбой календаря не должен ронять вызывающего
        return None
    block = data.get("dailytable") if isinstance(data, dict) else None
    if not isinstance(block, dict):
        return None
    out: dict[str, bool] = {}
    for row in _as_list(block):
        parsed = _workday_flag(row.get("date"), row.get("is_work_day"))
        if parsed is not None:
            out[parsed[0]] = parsed[1]
    return out or None


def _history_cursor(data: dict[str, Any], start: int, total_seen: int | None) -> tuple[int, int]:
    """Ровно одна строка history.cursor: INDEX == start, PAGESIZE > 0, TOTAL не скачет.

    Возвращает (pagesize, total)."""
    block = data.get("history.cursor") if isinstance(data, dict) else None
    rows = _as_list(block or {})
    if len(rows) != 1:
        raise MoexError("MOEX history.cursor: нужна ровно одна строка")
    row = rows[0]
    try:
        index = int(row["INDEX"])
        pagesize = int(row["PAGESIZE"])
        total = int(row["TOTAL"])
    except (KeyError, TypeError, ValueError) as exc:
        raise MoexError("MOEX history.cursor: нет целых INDEX, PAGESIZE и TOTAL") from exc
    if index != start:
        raise MoexError(f"MOEX history.cursor: INDEX {index} не равен start {start}")
    if pagesize <= 0:
        raise MoexError("MOEX history.cursor: PAGESIZE должен быть больше нуля")
    if total < 0:
        raise MoexError("MOEX history.cursor: TOTAL отрицательный")
    if total_seen is not None and total != total_seen:
        raise MoexError(f"MOEX history.cursor: TOTAL изменился с {total_seen} на {total}")
    return pagesize, total


def _fetch_candles(path: str, start: str) -> list[dict[str, Any]]:
    """Дневные свечи ISS: явный limit=500, без курсора. Потолок страниц — MoexError, не урезанный ряд."""
    url = f"{BASE_URL}/{path}/candles.json"
    bars: list[dict[str, Any]] = []
    offset = 0
    for _page in range(MAX_CANDLE_PAGES):
        data = _get_json(url, params={
            "interval": 24, "from": start, "start": offset, "limit": _CANDLE_LIMIT, "iss.meta": "off",
        })
        rows = _as_list(data.get("candles", {}))
        for r in rows:
            close = _clean_float(r.get("close"))
            if close is None:
                continue
            bars.append({
                "trade_date": str(r.get("begin"))[:10],
                "close": close,
                "value_rub": _clean_float(r.get("value")),
            })
        if len(rows) < _CANDLE_LIMIT:
            return bars
        offset += len(rows)
        time.sleep(0.05)
    raise MoexError(f"MOEX candles: превышен потолок страниц ({MAX_CANDLE_PAGES})")


def fetch_share_history(secid: str, start: str) -> list[dict[str, Any]]:
    """Дневные закрытия акции на основной доске TQBR начиная с start (YYYY-MM-DD)."""
    return _fetch_candles(f"engines/stock/markets/shares/boards/TQBR/securities/{secid}", start)


def fetch_index_history(index: str, start: str) -> list[dict[str, Any]]:
    """Дневные значения индекса (IMOEX, RGBITR) начиная с start."""
    return _fetch_candles(f"engines/stock/markets/index/securities/{index}", start)


def fetch_index_intraday(index: str, start: str, interval: int = 10) -> list[dict[str, Any]]:
    """Внутридневные свечи индекса (по умолчанию 10-минутные) начиная с start (YYYY-MM-DD)."""
    url = f"{BASE_URL}/engines/stock/markets/index/securities/{index}/candles.json"
    bars: list[dict[str, Any]] = []
    offset = 0
    for _page in range(MAX_INTRADAY_PAGES):
        data = _get_json(url, params={
            "interval": interval, "from": start, "start": offset, "limit": _CANDLE_LIMIT, "iss.meta": "off",
        })
        rows = _as_list(data.get("candles", {}))
        for r in rows:
            close = _clean_float(r.get("close"))
            begin = str(r.get("begin") or "")[:16]
            if close is None or len(begin) < 16:
                continue
            bars.append({"begin": begin, "close": close})
        if len(rows) < _CANDLE_LIMIT:
            return bars
        offset += len(rows)
        time.sleep(0.05)
    raise MoexError(f"MOEX candles: превышен потолок внутридневных страниц ({MAX_INTRADAY_PAGES})")


_BOND_HISTORY_COLUMNS = "BOARDID,TRADEDATE,CLOSE,LEGALCLOSEPRICE,WAPRICE,ACCINT,FACEVALUE,COUPONVALUE,YIELDCLOSE,VALUE,FACEUNIT,CURRENCYID"


def fetch_bond_history(secid: str, start: str) -> list[dict[str, Any]]:
    """Дневная история облигации с НКД, номиналом, купоном и доходностью.
    Если бумага торгуется на нескольких досках, на каждую дату берём самую ликвидную.
    Валютная бумага (номинал USD/CNY/EUR, торгуется в рублях на TQCB): ISS отдаёт FACEVALUE и COUPONVALUE в валюте
    номинала, а ACCINT на рублёвой доске — в рублях. НКД такой бумаги берём со строки той же даты, где валюта
    расчётов равна валюте номинала (TQOD); такой строки нет — accint=None (рублёвый НКД не используем никогда).
    Страницы сверяются с history.cursor (limit=100). Битый курсор, скачущий TOTAL или потолок страниц —
    MoexError, урезанный ряд не возвращается."""
    url = f"{BASE_URL}/history/engines/stock/markets/bonds/securities/{secid}.json"
    by_date: dict[str, dict[str, Any]] = {}
    fx_accint: dict[str, dict[str, float | None]] = {}   # дата → {валюта: НКД в этой валюте}
    offset = 0
    total_seen: int | None = None
    finished = False
    for _page in range(MAX_HISTORY_PAGES):
        data = _get_json(url, params={
            "from": start, "start": offset, "limit": _HISTORY_LIMIT,
            "iss.meta": "off", "iss.only": "history,history.cursor",
            "history.columns": _BOND_HISTORY_COLUMNS,
        })
        pagesize, total = _history_cursor(data, offset, total_seen)
        total_seen = total
        rows = _as_list(data.get("history", {}))
        expected = min(pagesize, max(0, total - offset))
        if len(rows) != expected:
            raise MoexError(
                f"MOEX history: страница {len(rows)} строк вместо {expected} (start {offset}, total {total})"
            )
        for r in rows:
            trade_date = str(r.get("TRADEDATE"))[:10]
            cur = str(r.get("CURRENCYID") or "").upper()
            if cur and cur not in ("RUB", "SUR"):
                # строка в валюте (TQOD): нужна только ради НКД в валюте номинала
                fx_accint.setdefault(trade_date, {})[cur] = _clean_float(r.get("ACCINT"))
            close = _clean_float(r.get("CLOSE") or r.get("LEGALCLOSEPRICE") or r.get("WAPRICE"))
            if close is None:
                continue
            value = _clean_float(r.get("VALUE")) or 0.0
            prev = by_date.get(trade_date)
            if prev and (prev["value_rub"] or 0.0) >= value:
                continue
            by_date[trade_date] = {
                "trade_date": trade_date,
                "close": close,
                "value_rub": value,
                "accint": _clean_float(r.get("ACCINT")),
                "facevalue": _clean_float(r.get("FACEVALUE")),
                "couponvalue": _clean_float(r.get("COUPONVALUE")),
                "yield_pct": _clean_float(r.get("YIELDCLOSE")),
                "faceunit": str(r.get("FACEUNIT") or "").upper() or None,   # в daily_bars не пишется (upsert берёт свои поля)
            }
        offset += len(rows)
        if offset >= total:
            finished = True
            break
        time.sleep(0.05)
    if not finished:
        raise MoexError(f"MOEX history: превышен потолок страниц ({MAX_HISTORY_PAGES})")
    for d, bar in by_date.items():
        unit = bar.get("faceunit")
        if unit and unit not in ("RUB", "SUR"):
            bar["accint"] = (fx_accint.get(d) or {}).get(unit)
    return [by_date[d] for d in sorted(by_date)]


def get_bond_turnover(isin: str, days: int = 10) -> float | None:
    """Средний оборот облигации в рублях за последние торговые дни (дни без сделок считаются нулём)."""
    start = (date.today() - timedelta(days=days * 3)).isoformat()
    url = f"{BASE_URL}/history/engines/stock/markets/bonds/securities/{isin}.json"
    data = _get_json(url, params={"iss.meta": "off", "from": start, "history.columns": "TRADEDATE,VALUE"})
    by_day: dict[str, float] = {}
    for row in _as_list(data.get("history", {})):
        day = row.get("TRADEDATE")
        by_day[day] = by_day.get(day, 0.0) + (_clean_float(row.get("VALUE")) or 0.0)
    if not by_day:
        return None
    return sum(by_day[d] for d in sorted(by_day)[-days:]) / days


def get_index_constituents(index: str = "IMOEX", on_date: str | None = None) -> list[dict[str, Any]]:
    """Состав индекса на дату (по умолчанию текущий): secid, название, вес."""
    url = f"{BASE_URL}/statistics/engines/stock/markets/index/analytics/{index}.json"
    params = {"iss.meta": "off", "limit": 100}
    if on_date:
        params["date"] = on_date
    data = _get_json(url, params=params)
    return [
        {"secid": r.get("secids") or r.get("ticker"), "name": r.get("shortnames"), "weight": _clean_float(r.get("weight"))}
        for r in _as_list(data.get("analytics", {}))
    ]


def get_key_rate_history(start: str) -> list[tuple[str, float]]:
    """Ключевая ставка ЦБ по дням с даты start (по возрастанию): [(YYYY-MM-DD, ставка)]."""
    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<soap12:Envelope xmlns:soap12="http://www.w3.org/2003/05/soap-envelope"><soap12:Body>'
        '<KeyRateXML xmlns="http://web.cbr.ru/">'
        f"<fromDate>{start}</fromDate><ToDate>{date.today().isoformat()}</ToDate>"
        "</KeyRateXML></soap12:Body></soap12:Envelope>"
    )
    r = _HTTP_CLIENT.post(
        "https://www.cbr.ru/DailyInfoWebServ/DailyInfo.asmx",
        content=body,
        headers={"Content-Type": "application/soap+xml; charset=utf-8"},
        timeout=30.0,
    )
    r.raise_for_status()
    import re

    pairs = re.findall(r"<DT>([^<]{10})[^<]*</DT><Rate>([^<]+)</Rate>", r.text)
    return sorted((d, float(v)) for d, v in pairs)


def get_key_rate() -> float | None:
    """Текущая ключевая ставка ЦБ РФ (веб-сервис cbr.ru)."""
    today = date.today()
    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<soap12:Envelope xmlns:soap12="http://www.w3.org/2003/05/soap-envelope"><soap12:Body>'
        '<KeyRateXML xmlns="http://web.cbr.ru/">'
        f"<fromDate>{(today - timedelta(days=30)).isoformat()}</fromDate><ToDate>{today.isoformat()}</ToDate>"
        "</KeyRateXML></soap12:Body></soap12:Envelope>"
    )
    r = None
    cert_err: Exception | None = None
    for attempt in range(CBR_ATTEMPTS):
        try:
            r = _HTTP_CLIENT.post(
                "https://www.cbr.ru/DailyInfoWebServ/DailyInfo.asmx",
                content=body,
                headers={"Content-Type": "application/soap+xml; charset=utf-8"},
                timeout=20.0,
            )
            r.raise_for_status()
            break
        except (httpx.HTTPError, ssl.SSLError) as exc:
            r = None
            if _is_cert_verify_error(exc):
                cert_err = exc
                print(f"[moex_client] {_tls_error_message('https://www.cbr.ru/DailyInfoWebServ/DailyInfo.asmx', exc)}")
                break
            if not isinstance(exc, httpx.HTTPError):
                raise
            if attempt < CBR_ATTEMPTS - 1:
                time.sleep(CBR_RETRY_PAUSE)
    if r is None:
        _guard("cbr", "fail", "ставка: ошибка проверки TLS-сертификата" if cert_err else "ставка: нет ответа")
        return None
    # Ответ отсортирован от свежих дат к старым: берём первую ставку
    marker = r.text.find("<Rate>")
    if marker < 0:
        _guard("cbr", "suspect", "ставка: в ответе нет значения", key="key_rate")
        return None
    _guard("cbr", "ok", key="key_rate")
    end = r.text.find("</Rate>", marker)
    return _clean_float(r.text[marker + len("<Rate>"):end])


# ---------------------------------------------------------------------------
# Подбор облигаций (bond_picker): доска целиком, карточка бумаги, ликвидность по календарю биржи
# ---------------------------------------------------------------------------

def fetch_board(board: str) -> list[dict[str, Any]]:
    """Все бумаги доски (TQCB, TQOB) одним запросом: securities + marketdata + marketdata_yields,
    склеено по SECID. Поля доходностей — с приставкой Y_ (их имена совпадают с marketdata)."""
    data = _get_json(f"{BASE_URL}/engines/stock/markets/bonds/boards/{board}/securities.json",
                     params={"iss.meta": "off", "iss.only": "securities,marketdata,marketdata_yields"}, timeout=90.0)
    rows: dict[str, dict[str, Any]] = {}
    for r in _as_list(data.get("securities", {})):
        rows[r["SECID"]] = dict(r)
    for r in _as_list(data.get("marketdata", {})):
        if r.get("SECID") in rows:
            rows[r["SECID"]].update({k: v for k, v in r.items() if k not in ("SECID", "BOARDID")})
            rows[r["SECID"]]["MD_BOARDID"] = r.get("BOARDID")
    for r in _as_list(data.get("marketdata_yields", {})):
        if r.get("SECID") in rows:
            rows[r["SECID"]].update({f"Y_{k}": v for k, v in r.items() if k not in ("SECID", "BOARDID")})
    try:
        import data_guard
        sane = data_guard.check_size(f"board:{board}", len(rows))
    except Exception:  # noqa: BLE001
        sane = True
    if not sane:  # пустая или резко меньшая доска — как сбой, а не как «бумаг нет»
        raise MoexError(f"доска {board}: подозрительно мало бумаг ({len(rows)})")
    return list(rows.values())


def fetch_marketdata(market: str, board: str) -> list[dict[str, Any]]:
    """Строки marketdata одной доски (market: shares/bonds). Ошибка сети — исключение (вызывающий молчит)."""
    data = _get_json(f"{BASE_URL}/engines/stock/markets/{market}/boards/{board}/securities.json",
                     params={"iss.meta": "off", "iss.only": "marketdata"}, timeout=60.0)
    return _as_list(data.get("marketdata", {}))


def get_security_card(secid: str) -> dict[str, Any]:
    """Карточка бумаги (блок description ISS): {'ISQUALIFIEDINVESTORS': '0', 'EMITTER_ID': '11776', ...}.
    Значения — как отдаёт биржа (строки). Пустой словарь — карточки нет."""
    data = _get_json(f"{BASE_URL}/securities/{secid}.json",
                     params={"iss.meta": "off", "iss.only": "description"}, timeout=20.0, retries=2)
    return {r.get("name"): r.get("value") for r in _as_list(data.get("description", {})) if r.get("name")}


def get_emitter_title(secid: str) -> str | None:
    """Название эмитента (поиск ISS отдаёт emitent_title)."""
    data = _get_json(f"{BASE_URL}/securities.json", params={"q": secid, "iss.meta": "off"}, timeout=20.0, retries=2)
    for r in _as_list(data.get("securities", {})):
        if (r.get("secid") or "").upper() == secid.upper() and r.get("emitent_title"):
            return str(r["emitent_title"])
    return None


def get_trading_days(n: int, before: date | None = None, index: str = "RGBITR") -> list[str]:
    """Последние n торговых дней биржи (будни, когда считался индекс ОФЗ) строго до даты before.
    Это календарь биржи, а не «дни, когда по бумаге были сделки»."""
    before = before or date.today()
    start = (before - timedelta(days=n * 3 + 10)).isoformat()
    days = sorted({b["trade_date"] for b in _fetch_candles(f"engines/stock/markets/index/securities/{index}", start)
                   if b["trade_date"] < before.isoformat() and date.fromisoformat(b["trade_date"]).weekday() < 5})
    return days[-n:]


def get_bond_liquidity(secid: str, board: str, days: list[str]) -> dict[str, Any]:
    """Ликвидность на основной доске за заданные торговые дни: средний оборот в рублях (дни без сделок — ноль)
    и в скольких днях были сделки. Другие доски и дни вне календаря не считаются."""
    if not days:
        return {"avg_value_rub": None, "days_with_trades": 0}
    url = f"{BASE_URL}/history/engines/stock/markets/bonds/boards/{board}/securities/{secid}.json"
    data = _get_json(url, params={"iss.meta": "off", "from": days[0], "till": days[-1],
                                  "history.columns": "TRADEDATE,VALUE,NUMTRADES"}, timeout=20.0, retries=2)
    wanted = set(days)
    value: dict[str, float] = {}
    traded: set[str] = set()
    for r in _as_list(data.get("history", {})):
        day = str(r.get("TRADEDATE"))[:10]
        if day not in wanted:
            continue
        value[day] = value.get(day, 0.0) + (_clean_float(r.get("VALUE")) or 0.0)
        if (_clean_float(r.get("NUMTRADES")) or 0) > 0:
            traded.add(day)
    return {"avg_value_rub": sum(value.values()) / len(days), "days_with_trades": len(traded)}


def position_value(item: dict[str, Any], *, allow_net: bool = True) -> float:
    """Стоимость позиции в рублях. Для облигаций live_price — % от номинала, поэтому пересчитываем.
    При allow_net=False (для GET /) берёт только кэш/устаревший курс FX без синхронных сетевых ретраев."""
    sec_type = item.get("sec_type")
    qty = float(item.get("quantity") or 0)
    value_rub = _clean_float(item.get("value_rub"))
    live_price = _clean_float(item.get("live_price"))
    # Валюта номинала с МосБиржи важнее валюты из отчёта: у замещающих облигаций в отчёте бывает RUB
    currency = _norm_currency(item.get("faceunit") or item.get("currency"))
    nominal = _clean_float(item.get("nominal")) or 1000.0

    if sec_type in ("bond", "eurobond"):
        if currency != "RUB":
            # Живая котировка важнее суммы из отчёта и для еврооблигаций: отчёт может быть старше двух недель.
            report_value = value_rub if value_rub is not None and math.isfinite(value_rub) and value_rub > 0 else None
            if report_value is not None and (live_price is None or live_price <= 0):
                return report_value
            face = _clean_float(item.get("facevalue")) or _clean_float(item.get("nominal"))
            price = live_price if live_price is not None and live_price > 0 else _clean_float(item.get("report_price"))
            if not all(x is not None and math.isfinite(x) and x > 0 for x in (face, price)):
                return report_value or 0.0
            rate = fx_rate(currency) if allow_net else (cached_fx_rate(currency) or stale_fx_rate(currency))
            if rate is None or not math.isfinite(rate) or rate <= 0:
                return report_value or 0.0
            # НКД биржи в рублях. Без подтверждённой единицы считаем только чистую цену.
            aci = 0.0
            if live_price is not None and live_price > 0:
                accrued = _clean_float(item.get("accruedint"))
                if accrued is None:
                    accrued = _clean_float(item.get("aci"))
                if accrued is not None and math.isfinite(accrued):
                    aci = accrued
            return (price / 100.0 * face * rate + aci) * qty
        # Если есть свежая live_price и рублёвая валюта — считаем живую стоимость
        if (
            live_price is not None
            and live_price > 0
            and currency in ("RUB", "RUR", "SUR")
            and nominal > 0
        ):
            aci = _clean_float(item.get("aci")) or 0.0
            return (live_price / 100.0) * nominal * qty + aci * qty
        price_pct = _clean_float(item.get("report_price"))
        if price_pct is None or not math.isfinite(price_pct) or price_pct <= 0:
            # Отсутствие цены не означает оценку в 100% номинала.
            return value_rub if value_rub is not None and math.isfinite(value_rub) and value_rub > 0 else 0.0
        if value_rub is not None and value_rub > qty * 50:
            return value_rub
        aci = _clean_float(item.get("aci")) or 0.0
        return (price_pct / 100.0) * nominal * qty + aci * qty
    if sec_type == "stock":
        if live_price is not None and live_price > 0 and currency in ("RUB", "RUR"):
            return live_price * qty
        if value_rub is not None and value_rub > 0:
            return value_rub
        return (_clean_float(item.get("report_price")) or 0.0) * qty
    return value_rub or 0.0


def missing_fx_bond_value(item: dict[str, Any], value: float) -> bool:
    return (item.get("sec_type") in ("bond", "eurobond")
            and _norm_currency(item.get("faceunit") or item.get("currency")) != "RUB"
            and float(item.get("quantity") or 0) > 0 and value <= 0)


def is_unvalued_position(item: dict[str, Any], pos_value: float) -> bool:
    """Позиция не оценена: валютная облигация без пересчёта или строка с положительным количеством без цены и оценки."""
    if missing_fx_bond_value(item, pos_value):
        return True
    qty = _clean_float(item.get("quantity")) or 0.0
    return qty > 0.0 and pos_value <= 0.0 and item.get("value_rub") is None


def cbr_history(code: str, start: str, end: str) -> list[tuple[str, float]]:
    """Официальный курс ЦБ по дням (R01235 — доллар, R01375 — юань): [(YYYY-MM-DD, курс за 1 единицу)]."""
    fmt = lambda d: f"{d[8:10]}/{d[5:7]}/{d[:4]}"  # noqa: E731
    r = _HTTP_CLIENT.get("https://www.cbr.ru/scripts/XML_dynamic.asp",
                         params={"date_req1": fmt(start), "date_req2": fmt(end), "VAL_NM_RQ": code}, timeout=30.0)
    r.raise_for_status()
    rows = re.findall(r'Date="(\d\d)\.(\d\d)\.(\d{4})".*?<Nominal>(\d+)</Nominal>.*?<Value>([\d,]+)</Value>', r.text, flags=re.S)
    return sorted((f"{y}-{m}-{d}", float(v.replace(",", ".")) / (int(nom) or 1)) for d, m, y, nom, v in rows)


def value_on_or_before(series: list[tuple[str, float]], day: str) -> float | None:
    """Значение ряда [(YYYY-MM-DD, значение)] на дату или ближайшее раньше; None — раньше ничего нет."""
    values = [v for d, v in series if d <= day]
    return values[-1] if values else None
