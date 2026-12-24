"""Кэш дневной истории MOEX в SQLite и индекс полной доходности.

Для акций tr учитывает дивиденды (реинвестируем в день гэпа), а сравниваются они с индексом
полной доходности MCFTR — так покупка через отсечку не выглядит убытком, а шорт через неё —
прибылью (на деле дивиденд спишут с шортиста). Для облигаций tr учитывает НКД, выплаченные купоны
и амортизацию — их сравниваем с индексом ОФЗ RGBITR. У ценовых индексов (IMOEX) tr = закрытие.
"""
from __future__ import annotations

import html
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx

import db
from moex_client import fetch_bond_history, fetch_dailytable, fetch_index_history, fetch_share_history

DEFAULT_START = "2019-01-01"
MOSCOW_TZ = ZoneInfo("Europe/Moscow")
INDEXES = {"IMOEX", "RGBITR", "MCFTR", "RUCBTRNS"}  # RUCBTRNS — корпоративные облигации, полная доходность
# Отраслевые индексы Мосбиржи — для «тезиса недели»: что уже в цене по отраслям (13.11.2026)
SECTOR_INDEXES = {
    "MOEXOG": "нефть и газ", "MOEXFN": "банки и финансы", "MOEXMM": "металлы и добыча", "MOEXEU": "энергетика",
    "MOEXCN": "торговля и потребление", "MOEXCH": "химия и удобрения", "MOEXTL": "связь",
    "MOEXTN": "транспорт", "MOEXRE": "строительство", "MOEXIT": "информационные технологии",
}
INDEXES |= set(SECTOR_INDEXES)
# Индекс для сравнения с акцией, у которой учтены дивиденды: тот же IMOEX, но с реинвестированием
TOTAL_RETURN_BENCHMARK = {"IMOEX": "MCFTR"}
# С 31.07.2023 расчёты T+1, раньше T+2: от этого зависит день дивидендного гэпа
T1_SINCE = "2023-07-31"
DIVIDENDS_TTL = timedelta(days=7)


def _bond_value(bar: dict[str, Any]) -> float | None:
    """Стоимость одной облигации в рублях: цена в % от номинала + НКД."""
    close, face = bar.get("close"), bar.get("facevalue")
    if close is None or not face:
        return None
    return close / 100.0 * face + (bar.get("accint") or 0.0)


def _price_only_value(bar: dict[str, Any]) -> float | None:
    """Цена без НКД — для шагов, где НКД одной из дат неизвестен (валютная бумага без строки TQOD)."""
    close, face = bar.get("close"), bar.get("facevalue")
    if close is None or not face:
        return None
    return close / 100.0 * face


def _chain_bond_tr(bars: list[dict[str, Any]], prev: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Достраивает индекс полной доходности облигации по дням.
    Падение НКД означает выплату купона (прибавляем купон), снижение номинала — амортизацию/погашение."""
    out: list[dict[str, Any]] = []
    for bar in bars:
        face = bar.get("facevalue")
        # Полное погашение: числовой номинал == 0 при живой предыдущей строке — учитываем возврат тела.
        if (
            face is not None
            and not isinstance(face, bool)
            and float(face) == 0.0
            and prev is not None
            and (prev.get("facevalue") or 0.0) > 0
            and prev.get("tr") is not None
        ):
            prev_value = _bond_value(prev)
            paid = float(prev["facevalue"])
            if (
                bar.get("accint") is not None
                and prev.get("accint") is not None
                and (bar.get("accint") or 0.0) + 1e-9 < (prev.get("accint") or 0.0)
            ):
                paid += prev.get("couponvalue") or 0.0
            bar["tr"] = prev["tr"] * paid / prev_value if prev_value else prev["tr"]
            out.append(bar)
            continue
        value = _bond_value(bar)
        if value is None or value <= 0:
            continue
        if prev is None or prev.get("tr") is None:
            bar["tr"] = 100.0
        elif bar.get("accint") is None or prev.get("accint") is None:
            # НКД неизвестен (валютная бумага без строки в валюте на эту дату): цена против цены, купон не ищем
            v, pv = _price_only_value(bar), _price_only_value(prev)
            bar["tr"] = prev["tr"] * v / pv if v and pv else prev["tr"]
        else:
            prev_value = _bond_value(prev)
            paid = 0.0
            if (bar.get("accint") or 0.0) + 1e-9 < (prev.get("accint") or 0.0):
                paid += prev.get("couponvalue") or 0.0
            if prev.get("facevalue") and bar.get("facevalue") and bar["facevalue"] < prev["facevalue"]:
                paid += prev["facevalue"] - bar["facevalue"]
            bar["tr"] = prev["tr"] * (value + paid) / prev_value if prev_value else prev["tr"]
        out.append(bar)
        prev = bar
    return out


def ensure_bars(secid: str, kind: str, start: str = DEFAULT_START) -> None:
    """Догружает в кэш недостающие дни. kind: 'share' | 'bond' | 'index'.
    Последний закэшированный день всегда перезагружается: днём MOEX отдаёт незакрытую свечу."""
    last = db.get_last_bar(secid)
    fetch_from = last["trade_date"] if last else start
    # Если раньше история грузилась с более поздней даты, а теперь нужна старше — догружаем целиком
    # (только акции и индексы: у облигаций индекс полной доходности считается цепочкой от начала)
    first = db.get_first_bar_date(secid)
    if kind != "bond" and first and first > (date.fromisoformat(start) + timedelta(days=10)).isoformat():
        fetch_from = start

    if kind == "bond":
        prev = db.get_prev_bar(secid, last["trade_date"]) if last else None
        bars = _chain_bond_tr(fetch_bond_history(secid, fetch_from), prev)
    else:
        fetch = fetch_index_history if kind == "index" else fetch_share_history
        bars = fetch(secid, fetch_from)
        for b in bars:
            b["tr"] = b["close"]
    db.upsert_bars(secid, bars)


def _guard_ok(good: bool, why: str = "", suspect: bool = False, secid: str = "") -> None:
    """Отметка сторожу данных по dohod.ru; сбой сторожа не мешает. «Таблицы нет» — подозрение по этой бумаге
    (источник подозрителен, когда таких бумаг ≥ suspect_min); удачный ответ по бумаге снимает её подозрение."""
    try:
        import data_guard
        if good:
            data_guard.ok("dohod", key=f"page:{secid}" if secid else "main")
        elif suspect:
            data_guard.suspect("dohod", why, key=f"page:{secid}" if secid else "main")
        else:
            data_guard.fail("dohod", why)
    except Exception:  # noqa: BLE001
        pass


def _fetch_dividends(secid: str) -> list[dict[str, Any]] | None:
    """История дивидендов с dohod.ru: дата закрытия реестра и сумма на акцию в рублях.
    None — сайт не ответил (тогда берём прошлую загрузку), [] — дивидендов не было."""
    try:
        r = httpx.get(f"https://www.dohod.ru/ik/analytics/dividend/{secid.lower()}",
                      timeout=20.0, headers={"User-Agent": "Mozilla/5.0"})
    except httpx.HTTPError:
        _guard_ok(False, "нет ответа")
        return None
    if r.status_code == 404:
        _guard_ok(True, secid=secid)
        return []
    if r.status_code != 200:
        # 4xx по одной бумаге — сайт жив; сбой — 429 и 5xx
        _guard_ok(r.status_code < 500 and r.status_code != 429, f"HTTP {r.status_code}")
        return None
    for table in re.findall(r'<table class="content-table"[^>]*>.*?</table>', r.text, re.S):
        rows = [
            [html.unescape(re.sub(r"<[^>]+>", "", c)).strip() for c in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", row, re.S)]
            for row in re.findall(r"<tr.*?</tr>", table, re.S)
        ]
        if not rows or "Дата закрытия реестра" not in rows[0]:
            continue
        col_date, col_amount = rows[0].index("Дата закрытия реестра"), rows[0].index("Дивиденд")
        out = []
        for row in rows[1:]:
            if len(row) <= max(col_date, col_amount) or "прогноз" in row[col_date]:
                continue
            m = re.match(r"(\d{2})\.(\d{2})\.(\d{4})$", row[col_date])
            try:
                amount = float(row[col_amount].replace(",", ".").replace("\u00a0", ""))
            except ValueError:
                continue
            if m and amount > 0:
                out.append({"record_date": f"{m[3]}-{m[2]}-{m[1]}", "amount": amount})
        _guard_ok(True, secid=secid)
        return sorted(out, key=lambda d: d["record_date"])
    from div_rally import _only_summary
    if _only_summary(r.text):
        _guard_ok(True, secid=secid)
        return []  # дивидендов не было: только сводка «прогноз 0»
    _guard_ok(False, f"{secid}: на странице нет таблицы (вёрстка?)", suspect=True, secid=secid)
    return None  # страница есть, а таблицы нет: сайт поменял вёрстку


def dividends_loaded(secid: str) -> bool:
    """Загружались ли дивиденды хоть раз (в том числе «дивидендов нет»). Иначе оценка акции занизит её доход."""
    return db.get_state(f"dividends:{secid}") is not None


def dividends_fresh(secid: str) -> bool:
    """Кэш дивидендов моложе недели — сеть не нужна."""
    cached = db.get_state(f"dividends:{secid}")
    return bool(cached) and datetime.now(timezone.utc) - datetime.fromisoformat(cached["fetched_at"]) < DIVIDENDS_TTL


_DIVIDENDS_FAILED: set[str] = set()  # тикеры, по которым последняя попытка обновить дивиденды не удалась


def dividends_failed(secid: str) -> bool:
    """Последнее обновление дивидендов по тикеру не удалось: календарь может быть неполным или устаревшим."""
    return secid in _DIVIDENDS_FAILED


def get_dividends(secid: str) -> list[dict[str, Any]]:
    """Дивиденды акции из кэша, раз в неделю обновляем. Если сайт недоступен — последняя удачная загрузка."""
    key = f"dividends:{secid}"
    cached = db.get_state(key)
    now = datetime.now(timezone.utc)
    if cached and now - datetime.fromisoformat(cached["fetched_at"]) < DIVIDENDS_TTL:
        _DIVIDENDS_FAILED.discard(secid)
        return cached["items"]
    fresh = _fetch_dividends(secid)
    if fresh is None:
        _DIVIDENDS_FAILED.add(secid)
        if not cached:
            print(f"[market_history] дивиденды {secid} не загружены — считаем без них")
        return cached["items"] if cached else []
    _DIVIDENDS_FAILED.discard(secid)
    db.set_state(key, {"fetched_at": now.isoformat(), "items": fresh})
    return fresh


# Праздники, когда биржа может торговать, но расчётов нет (так было с гэпом Лукойла 01.05.2026).
# Со 3 по 8 января расчёты идут (гэпы Татнефти 09.01.2024 и X5 06.01.2026). 31 декабря биржа закрыта с 2014 года.
_NO_SETTLEMENT = {"01-01", "01-02", "01-07", "02-23", "03-08", "05-01", "05-09", "06-12", "11-04", "12-31"}
# Будни, когда биржа была закрыта сверх списка выше (переносы выходных). Взято из дней, когда не было
# ни IMOEX, ни MCFTR (2014-01 … 2026-10). С 2023 года биржа торгует в дни переносов. Закрытие рынка
# 28.02–23.03.2022 сюда не входит: торгов не было, а старое правило там ближе к правде (гэп AKRN 28.03.2022).
# Новые переносы (если биржа закроется) дописывать сюда; 31 декабря тоже проверять, если правило изменится.
_CLOSED_WEEKDAYS = frozenset("""
2014-01-03 2014-03-10 2014-06-13 2015-03-09 2015-05-04 2015-05-11 2016-01-08 2016-05-02 2016-05-03 2016-06-13
2017-05-08 2017-11-06 2018-01-08 2018-11-05 2020-02-24 2020-03-09 2020-05-11 2020-06-24 2020-07-01 2021-05-03
2022-05-02 2022-05-03 2022-05-10 2022-06-13
""".split())
# Рабочие субботы: биржа торговала с расчётами
_WORKING_SATURDAYS = frozenset("""
2016-02-20 2018-04-28 2018-06-09 2018-12-29 2021-02-20 2024-04-27 2024-11-02 2024-12-28 2025-11-01
""".split())
# Кэш dailytable не переписывает историю до последней ручной рабочей субботы включительно.
_DAILYTABLE_AFTER = max(_WORKING_SATURDAYS)
DAILYTABLE_KEY = "moex:dailytable"
DAILYTABLE_TTL = timedelta(days=7)
_dailytable_mem: dict[str, bool] | None = None
_dailytable_path: str | None = None


class _DailytableUnread:
    """get_state упал: не путать с честным отсутствием ключа."""


_DAILYTABLE_UNREAD = _DailytableUnread()


def _reset_dailytable_cache() -> None:
    global _dailytable_mem, _dailytable_path
    _dailytable_mem = None
    _dailytable_path = None


def _coerce_workday(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return value == 1
    if isinstance(value, str) and value.strip() in ("0", "1"):
        return value.strip() == "1"
    return None


def _days_from_payload(payload: Any) -> dict[str, bool]:
    if not isinstance(payload, dict) or not isinstance(payload.get("days"), dict):
        return {}
    out: dict[str, bool] = {}
    for key, value in payload["days"].items():
        if not isinstance(key, str):
            continue
        try:
            if date.fromisoformat(key).isoformat() != key:
                continue
        except ValueError:
            continue
        flag = _coerce_workday(value)
        if flag is not None:
            out[key] = flag
    return out


def _fetched_at(payload: Any) -> datetime | None:
    if not isinstance(payload, dict) or not isinstance(payload.get("fetched_at"), str):
        return None
    try:
        parsed = datetime.fromisoformat(payload["fetched_at"])
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _read_dailytable_payload() -> Any:
    try:
        return db.get_state(DAILYTABLE_KEY)
    except Exception:  # noqa: BLE001 — нет базы: живут ручные списки
        return _DAILYTABLE_UNREAD


def _remember_dailytable(days: dict[str, bool]) -> None:
    global _dailytable_mem, _dailytable_path
    try:
        path = str(db.DB_PATH)
    except Exception:  # noqa: BLE001
        path = None
    _dailytable_mem = dict(days)
    _dailytable_path = path


def _dailytable_overlay() -> dict[str, bool]:
    """Кэш dailytable из памяти или agent_state. Сеть не вызывает."""
    try:
        path = str(db.DB_PATH)
    except Exception:  # noqa: BLE001
        return {}
    if _dailytable_mem is not None and _dailytable_path == path:
        return _dailytable_mem
    payload = _read_dailytable_payload()
    if payload is _DAILYTABLE_UNREAD:
        return {}
    days = _days_from_payload(payload)
    _remember_dailytable(days)
    return days


def refresh_dailytable() -> dict[str, bool] | None:
    """Явно обновляет moex:dailytable. Не чаще раза в неделю. Сбой сети или БД не роняет вызывающего.

    Пустой ответ не затирает уже сохранённые дни. None — календаря нет, работают ручные списки.
    """
    now = datetime.now(timezone.utc)
    payload = _read_dailytable_payload()
    saved = {} if payload is _DAILYTABLE_UNREAD else _days_from_payload(payload)
    fetched = None if payload is _DAILYTABLE_UNREAD else _fetched_at(payload)
    if saved and fetched is not None and now - fetched < DAILYTABLE_TTL:
        _remember_dailytable(saved)
        return saved
    try:
        fresh = fetch_dailytable()
    except Exception:  # noqa: BLE001
        fresh = None
    if not fresh:
        if saved:
            _remember_dailytable(saved)
            return saved
        return None
    try:
        db.set_state(DAILYTABLE_KEY, {"fetched_at": now.isoformat(), "days": fresh})
    except Exception:  # noqa: BLE001
        pass
    _remember_dailytable(fresh)
    return fresh


def _is_settlement_day(day: date) -> bool:
    """Расчётный день. Ручные списки — база; dailytable только новее последней рабочей субботы.

    is_work_day=1 добавляет расчётный день (новая рабочая суббота). is_work_day=0 у будня —
    выходной. Суббота и воскресенье с is_work_day=0 остаются нерасчётными, даже если у доп. сессии
    заполнен start_time. В сеть отсюда не ходим.
    """
    iso = day.isoformat()
    if iso in _WORKING_SATURDAYS:
        return True
    if day.strftime("%m-%d") in _NO_SETTLEMENT or iso in _CLOSED_WEEKDAYS:
        return False
    if iso > _DAILYTABLE_AFTER:
        flag = _dailytable_overlay().get(iso)
        if flag is True:
            return True
        if flag is False and day.weekday() < 5:
            return False
    return day.weekday() < 5


def _last_cum_day(record_date: str) -> str:
    """Последний день, когда покупка ещё даёт дивиденд: сделка должна рассчитаться к дате реестра
    (T+1 с 31.07.2023, раньше T+2). Реестр 04.05.2026 → последний день 30.04, гэп 01.05;
    реестр в воскресенье 17.12.2023 → последний день 14.12, гэп 15.12."""
    day = date.fromisoformat(record_date)
    while not _is_settlement_day(day):  # реестр в выходной: последний расчёт — в пятницу
        day -= timedelta(days=1)
    lag = 1 if record_date >= T1_SINCE else 2
    while lag:
        day -= timedelta(days=1)
        if _is_settlement_day(day):
            lag -= 1
    return day.isoformat()


def with_dividends(bars: list[dict[str, Any]], dividends: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """tr акции с реинвестированием дивидендов: в день гэпа к цене прибавляем выплату."""
    by_day: dict[str, float] = {}
    cum_days = sorted((_last_cum_day(d["record_date"]), d["amount"]) for d in dividends)
    k = 0
    for bar in bars:
        while k < len(cum_days) and cum_days[k][0] < bar["trade_date"]:
            if cum_days[k][0] >= bars[0]["trade_date"]:
                by_day[bar["trade_date"]] = by_day.get(bar["trade_date"], 0.0) + cum_days[k][1]
            k += 1
    out: list[dict[str, Any]] = []
    prev = None
    for bar in bars:
        tr = 100.0 if prev is None or not prev["close"] else prev["tr"] * (bar["close"] + by_day.get(bar["trade_date"], 0.0)) / prev["close"]
        prev = {**bar, "tr": tr}
        out.append(prev)
    return out


def total_return_benchmark(benchmark: str) -> str:
    return TOTAL_RETURN_BENCHMARK.get(benchmark, benchmark)


def last_closed_day() -> str:
    """Последний день, чьё закрытие уже известно: всё до сегодняшней даты по Москве."""
    return (datetime.now(MOSCOW_TZ).date() - timedelta(days=1)).isoformat()


def get_series(secid: str, kind: str, start: str = DEFAULT_START, refresh: bool = True) -> list[dict[str, Any]]:
    """Дневная история бумаги из кэша (при refresh — с догрузкой свежих дней), только будни.
    С осени 2026 биржа отдаёт итоги и субботних/воскресных торгов. В истории их почти нет, поэтому
    срок «5 торговых дней» с ними становился короче, чем на проверке по истории. Выходные выбрасываем:
    их движение попадает в закрытие понедельника, а у облигаций купоны остаются в цепочке tr."""
    if refresh:
        ensure_bars(secid, kind, start)
    bars = [
        b for b in db.get_bars(secid, start)
        if db.valid_trade_date(b.get("trade_date")) and date.fromisoformat(b["trade_date"]).weekday() < 5
    ]
    if kind == "share" and bars:
        bars = with_dividends(bars, get_dividends(secid))
    return bars


def kind_for(sec_type: str | None, secid: str | None = None) -> str:
    if secid in INDEXES:
        return "index"
    return "bond" if sec_type in ("bond", "eurobond") else "share"


def bar_on_or_before(bars: list[dict[str, Any]], day: str) -> int | None:
    """Индекс последнего бара с датой <= day (bars отсортированы по дате)."""
    lo, hi, found = 0, len(bars) - 1, None
    while lo <= hi:
        mid = (lo + hi) // 2
        if bars[mid]["trade_date"] <= day:
            found, lo = mid, mid + 1
        else:
            hi = mid - 1
    return found


def days_ago(n: int) -> str:
    return (date.today() - timedelta(days=n)).isoformat()
