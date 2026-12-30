"""Советник по пут-офертам облигаций портфеля."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from html import unescape
from math import isfinite
from threading import Lock
from typing import Any

import httpx

import calendar_utils as cu
import db
import learning
from moex_client import BASE_URL, _as_list, _clean_float, _get_json

LOOKAHEAD_DAYS = 30        # за сколько дней до оферты начинаем следить
KEEP_PREMIUM_PP = 2.0      # новый купон выше ОФЗ на столько п.п. — держать
WINDOW_BUFFER_TRADING_DAYS = 3  # запас до подтверждённого конца приёма заявок
UNKNOWN_WINDOW_BUFFER_DAYS = 10
SEARCH_DAILY_LIMIT = 3
SEARCH_STATE_KEY = "offers:search"
MOEX_STATE_KEY = "offers:moex"
DISPUTED_KEY = "offers:disputed"
MOEX_TERMS_MAX_AGE = 3
PUT_MIN_ADVANTAGE_PP = 0.2  # небольшой запас на различие издержек и скорость расчётов
SEARCH_RETRY_DAYS = 3
_RUN_LOCK = Lock()
PUT_RISK_PRICE_MAX = 98.0  # признак №13: цена ниже 98% за <= 30 дн. до пут-оферты (риск невыплаты 8-11x)
PUT_RISK_PRICE_MIN = 75.0
PUT_TYPES = {"оферта", "оферта (состоялось)", "оферта (дефолт)", "оферта (технический дефолт)"}
CALL_TYPES = {"call", "call option", "call-опцион", "колл-оферта", "досрочное погашение"}
NON_PUT_TYPES = {
    "оферта (отменено)",
    "оферта/погашение",
    "оферта/погашение(отменено)",
    "оферта/погашение (отменено)",
}
RUB = {"RUB", "SUR", "RUR"}
LOW_RUB_COUPON = 5.0

STAGE_WAIT = "⏳ Оферта: ждём новый купон"
STAGE_KEEP = "✅ Оферта: оставить"
STAGE_SELL = "🔴 Оферта: продать на бирже"
STAGE_PUT = "🔴 Оферта: предъявить к выкупу"
STAGE_DEADLINE = "⚠️ Спорная оферта: проверьте уведомление ВТБ сегодня"
STAGE_DISPUTED = "⚠️ Оферта: противоречивые данные биржи"
STAGE_CONFLICT = "⚠️ Оферта: расхождение дат"
LEGACY_CHOOSE = "🟡 Оферта: решай сам"


_fmt = cu.ddmm


def offer_info(isin: str, offer_date: str) -> dict[str, Any]:
    """Окно подачи заявок и новый купон после оферты (None, пока эмитент его не объявил)."""
    data = _get_json(
        f"{BASE_URL}/securities/{isin}/bondization.json",
        params={"iss.meta": "off", "limit": "unlimited"},
        timeout=8.0, retries=1,
    )
    offers = _as_list(data.get("offers", {}))
    matching = [o for o in offers if o.get("offerdate") == offer_date
                and str(o.get("isin") or isin).upper() == isin.upper()]
    offer_types = {str(o.get("offertype") or "").strip().lower() for o in matching}
    is_put = bool(offer_types & PUT_TYPES) and offer_types <= PUT_TYPES
    is_call = bool(offer_types) and offer_types <= CALL_TYPES
    is_non_put = bool(offer_types) and not is_call and offer_types <= (CALL_TYPES | NON_PUT_TYPES)
    offer = matching[0] if is_put and all(row == matching[0] for row in matching) else {}
    next_put_dates = [
        o["offerdate"] for o in offers
        if str(o.get("isin") or isin).upper() == isin.upper()
        and str(o.get("offerdate") or "") > offer_date
        and str(o.get("offertype") or "").strip().lower() in PUT_TYPES
    ]
    after = [c for c in _as_list(data.get("coupons", {}))
             if str(c.get("isin") or isin).upper() == isin.upper()
             and _day(c.get("coupondate")) and c["coupondate"] > offer_date]
    after.sort(key=lambda c: c["coupondate"])
    first = after[0] if after else {}
    same_payment = [row for row in after if row["coupondate"] == first.get("coupondate")]
    if any(row != first for row in same_payment):
        first = {}
    start = _day(first.get("startdate"))
    event = date.fromisoformat(offer_date)
    new_rate = (_clean_float(first.get("valueprc"))
                if start and event <= start < date.fromisoformat(first["coupondate"]) else None)
    return {
        "kind": "put" if is_put else "call" if is_call else "non_put" if is_non_put else None,
        "conflict": bool(offer_types & PUT_TYPES and offer_types & (CALL_TYPES | NON_PUT_TYPES)),
        "authoritative_absence": not matching and any(row.get("isin") == isin and _day(row.get("offerdate"))
                                                       for row in offers),
        "faceunit": offer.get("faceunit"),
        "board": offer.get("primary_boardid"),
        "put_price": _positive(offer.get("price")),
        "next_put_date": min(next_put_dates, default=None),
        "window_start": offer.get("offerdatestart"),
        "window_end": offer.get("offerdateend"),
        "new_rate": new_rate,
    }


def _offer_below_98(item: dict[str, Any], today: date | None = None) -> tuple[bool, float | None, int | None]:
    """Признак №13: до пут-оферты <= 30 дней и 75.0 <= live_price < 98.0 (без fallback на report_price)."""
    today = today or cu.today_msk()
    offer = item.get("offer_date")
    if not offer:
        return False, None, None
    try:
        days = (date.fromisoformat(str(offer)[:10]) - today).days
    except ValueError:
        return False, None, None
    price = _clean_float(item.get("live_price"))
    if 0 <= days <= LOOKAHEAD_DAYS and price is not None and PUT_RISK_PRICE_MIN <= price < PUT_RISK_PRICE_MAX:
        return True, price, days
    return False, price, days


def _day(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


def _positive(value: Any) -> float | None:
    amount = _clean_float(value)
    return amount if amount is not None and isfinite(amount) and amount > 0 else None


def _window(info: dict[str, Any], event: date) -> tuple[date | None, date | None]:
    start, end = _day(info.get("window_start")), _day(info.get("window_end"))
    if not end or end > event or (start and start > end):
        return None, None
    return start, end


def _window_text(start: date | None, end: date | None, today: date, source: str) -> str:
    if end is None:
        return "Окно заявок не подтверждено."
    dates = f"{_fmt(start.isoformat())}–{_fmt(end.isoformat())}" if start else f"до {_fmt(end.isoformat())}"
    status = ("закрыто" if today > end else "последний день"
              if today == end else "ещё не началось" if start and today < start
              else "идёт" if start else "начало не подтверждено")
    return f"Окно заявок по данным {source} {dates} ({status})."


def _moex_put_date(isin: str, event: date) -> dict[str, Any]:
    """Резервный источник типа put и цены только для той же даты выкупа."""
    if not re.fullmatch(r"[A-Z]{2}[A-Z0-9]{9}[0-9]", isin):
        return {}
    data = _get_json(
        f"{BASE_URL}/engines/stock/markets/bonds/securities/{isin}.json",
        params={"iss.meta": "off", "iss.only": "securities",
                "securities.columns": "SECID,ISIN,BOARDID,PUTOPTIONDATE,BUYBACKPRICE,BUYBACKDATE"},
        timeout=8.0, retries=1,
    )
    matches = [row for row in _as_list(data.get("securities", {}))
               if row.get("SECID") == row.get("ISIN") == isin and _day(row.get("PUTOPTIONDATE")) == event]
    if not matches:
        return {}
    boards = {row.get("BOARDID") for row in matches}
    prices = {_positive(row.get("BUYBACKPRICE")) for row in matches if _day(row.get("BUYBACKDATE")) == event}
    return {"kind": "put", "board": next(iter(boards)) if len(boards) == 1 else None,
            "put_price": next(iter(prices)) if len(prices) == 1 else None}


def _market_bid(isin: str, board: str, quantity: float | None) -> float | None:
    """Лучший покупатель основной доски в текущей торговой сессии."""
    if not re.fullmatch(r"[A-Z0-9]{12}", isin) or not re.fullmatch(r"[A-Z0-9]{4}", board):
        return None
    data = _get_json(
        f"{BASE_URL}/engines/stock/markets/bonds/boards/{board}/securities/{isin}.json",
        params={"iss.meta": "off", "iss.only": "securities,marketdata",
                "securities.columns": "SECID,BOARDID,LOTSIZE",
                "marketdata.columns": "SECID,BOARDID,BID,BIDDEPTH,BIDDEPTHT,TRADINGSTATUS,SYSTIME"},
        timeout=8.0, retries=1,
    )
    lot_size = next((_positive(row.get("LOTSIZE")) for row in _as_list(data.get("securities", {}))
                     if row.get("SECID") == isin and row.get("BOARDID") == board), None)
    now = datetime.now(cu.MSK)
    for row in _as_list(data.get("marketdata", {})):
        depth = _positive(row.get("BIDDEPTH")) or _positive(row.get("BIDDEPTHT"))
        if (row.get("SECID") != isin or row.get("BOARDID") != board or row.get("TRADINGSTATUS") != "T"
                or not depth or (quantity and (not lot_size or lot_size * depth < quantity))):
            continue
        try:
            quote_time = datetime.fromisoformat(row["SYSTIME"]).replace(tzinfo=cu.MSK)
        except (KeyError, TypeError, ValueError):
            continue
        if timedelta(0) <= now - quote_time <= timedelta(minutes=20):
            return _positive(row.get("BID"))
    return None


def _exit_route(start: date | None, end: date | None, today: date,
                put_price: float | None, bid: float | None, source: str, credit_risk: bool) -> tuple[str, str]:
    # В последний день время прекращения приёма из даты не следует.
    cutoff = f" Окно по данным {source} до {_fmt(end, year=True)}." if end and today <= end else ""
    available = bool(start and end and start <= today < end and put_price)
    # Риск №13: даже без утренней заявки не отдаём бумагу в очередь выкупа эмитента.
    if available and not credit_risk and (bid is None or put_price >= bid + PUT_MIN_ADVANTAGE_PP):
        comparison = (f"Выкуп по {put_price:.2f}% от номинала. Заявка покупателя на весь объём не подтверждена."
                      if bid is None else
                      f"Цена выкупа {put_price:.2f}% выше биржевой заявки {bid:.2f}% от номинала (до комиссий).")
        return STAGE_PUT, (f"Что делать: подать брокеру поручение на выкуп сейчас.{cutoff}\n"
                           f"Срок ВТБ не подтверждён. {comparison}")
    reason = f"Что делать: выставить заявку на продажу на бирже.{cutoff}"
    if bid is None:
        reason += " Актуальная заявка покупателя на весь объём не подтверждена."
    elif available:
        reason += f" Биржевая заявка на покупку {bid:.2f}%, цена выкупа {put_price:.2f}% (до комиссий)."
    if not start or not end or not put_price:
        reason += " Условия выкупа через брокера подтверждены не полностью."
    return STAGE_SELL, reason


def advise(item: dict[str, Any], info: dict[str, Any], ofz_yield: float | None) -> dict[str, Any]:
    """Карточка-совет по подтверждённой пут-оферте."""
    offer_date = item["offer_date"]
    event = date.fromisoformat(offer_date)
    price = _clean_float(item.get("live_price"))
    today = cu.today_msk()
    start, end = _window(info, event)
    if end:
        decision_day = end
        for _ in range(WINDOW_BUFFER_TRADING_DAYS):
            decision_day = cu.previous_trading_day(decision_day)
    else:
        decision_day = event - timedelta(days=UNKNOWN_WINDOW_BUFFER_DAYS)
        if not cu.is_trading_day(decision_day):
            decision_day = cu.previous_trading_day(decision_day)
    new_rate = _clean_float(info.get("new_rate"))
    if new_rate is not None and (not isfinite(new_rate) or new_rate < 0):
        new_rate = None
    currency = _coupon_currency(item, info)
    premium = new_rate - ofz_yield if new_rate is not None and ofz_yield is not None and currency in RUB else None
    source = info.get("window_source", "Мосбиржи")
    coupon = f"Новый купон {new_rate:.2f}%." if new_rate is not None else "Новый купон не подтверждён."
    if premium is not None:
        coupon = f"Новый купон {new_rate:.2f}% против {ofz_yield:.15g}% у ОФЗ ({premium:+.2f} п. п.)."
    elif new_rate is not None:
        coupon += " Сопоставимый ориентир доходности недоступен."

    risk13, risk_price, _ = _offer_below_98(item, today)
    if risk13 and risk_price is not None:
        stage = STAGE_SELL
        price_str = f"{risk_price:.2f}".rstrip("0").rstrip(".")
        recommendation = (f"Цена ниже 98% (сейчас {price_str}%) за ≤30 дн. до пут-оферты — "
                          "рынок опасается невыплаты (риск дефолта в 8–11× выше нормы).")
    elif premium is not None and premium >= KEEP_PREMIUM_PP:
        stage = STAGE_KEEP
        recommendation = "Премия к ОФЗ достаточная. Держать, заявку на выкуп не подавать."
    elif premium is None and today < decision_day and not (
            new_rate is not None and currency in RUB and new_rate < LOW_RUB_COUPON):
        stage = STAGE_WAIT
        recommendation = f"Агент следит за условиями. Дата пересмотра — {_fmt(decision_day.isoformat())}."
    else:
        stage = STAGE_SELL
        if premium is not None:
            recommendation = "Премия к ОФЗ недостаточная. Выходить."
        elif new_rate is not None and currency in RUB and new_rate < LOW_RUB_COUPON:
            recommendation = f"Рублёвый купон ниже {LOW_RUB_COUPON:g}%. Выходить."
        else:
            recommendation = "Запас времени для ожидания исчерпан. Выходить."

    route = ""
    if stage == STAGE_SELL:
        stage, route = _exit_route(start, end, today, _positive(info.get("put_price")),
                                  _positive(info.get("market_bid")), source, risk13)
    accounts_line = _accounts_line(item.get("accounts"))
    return {
        "ticker_or_isin": item["isin"],
        "isin": item["isin"],
        "secid": item.get("secid"),
        "sec_type": "bond",
        "name": item.get("name"),
        "action": stage,
        "horizon": f"до {_fmt(offer_date)}",
        "target": f"купон после оферты {new_rate:.2f}%" if new_rate is not None else "новый купон не подтверждён",
        "reason": "\n".join(filter(None, (
            recommendation, coupon, _window_text(start, end, today, source), route, accounts_line,
        ))),
        "entry_price": price,
        "signal_type": "bond_offer",
    }


def upcoming(portfolio: list[dict[str, Any]], today: date | None = None) -> list[dict[str, Any]]:
    """Облигации портфеля с офертой в ближайшие LOOKAHEAD_DAYS дней."""
    today = today or cu.today_msk()
    soon = []
    for item in portfolio:
        offer = item.get("offer_date")
        if item.get("sec_type") not in ("bond", "eurobond") or not offer:
            continue
        try:
            days = (date.fromisoformat(str(offer)[:10]) - today).days
        except ValueError:
            continue
        if 0 <= days <= LOOKAHEAD_DAYS:
            soon.append({**item, "offer_date": str(offer)[:10]})
    return soon


def _coupon_currency(item: dict[str, Any], info: dict[str, Any]) -> str:
    return str(info.get("faceunit") or item.get("faceunit") or item.get("currency") or "").strip().upper()


def _ofz_curve() -> list[tuple[float, float]]:
    import bond_picker as bp
    from moex_client import fetch_board

    return bp.ofz_curve([
        row for row in fetch_board("TQOB")
        if row.get("FACEUNIT") in RUB and row.get("CURRENCYID") in RUB
    ])


def _ofz_yield(item: dict[str, Any], info: dict[str, Any], curve: list[tuple[float, float]]) -> float | None:
    import bond_picker as bp

    if _coupon_currency(item, info) not in RUB:
        return None
    offer = bp._d(item["offer_date"])
    if not curve or offer is None or info.get("new_rate") is None:
        return None
    maturity = bp._d(item.get("mat_date"))
    if maturity is None:
        from moex_client import get_security_card

        try:
            maturity = bp._d(get_security_card(item.get("secid") or item["isin"]).get("MATDATE"))
        except Exception as exc:  # noqa: BLE001
            print(f"[offers] срок погашения {item['isin']} недоступен: {exc}")
    horizons = [day for day in (bp._d(info.get("next_put_date")), maturity) if day and day > offer]
    return bp.ofz_yield_at(curve, (min(horizons) - offer).days) if horizons else None


def _record_offer_risk13(item: dict[str, Any], price: float, days: int, today: date) -> None:
    """Тихо записывает признак №13 в журнал (`offer_below_98`), кладёт в tainted и зовёт разведку раз в сутки."""
    isin = str(item.get("isin") or "").upper()
    action_q = "🔎 Тихое наблюдение: оферта <98%"
    since_30d = (today - timedelta(days=LOOKAHEAD_DAYS)).isoformat()
    if not (isin and db.has_card(isin, action_q, since_30d)):
        learning.save_idea({
            "ticker_or_isin": isin,
            "isin": isin,
            "secid": item.get("secid"),
            "sec_type": item.get("sec_type") or "bond",
            "name": item.get("name"),
            "action": action_q,
            "horizon": "1 мес",
            "horizon_days": 20,
            "reason": f"Признак №13: цена {price:.1f}% < 98% за {days} дн. до пут-оферты",
            "entry_price": price,
            "signal_type": "offer_below_98",
        }, "shadow_hypothesis")
    try:
        import default_risk
        eid = item.get("emitter_id") or (db.get_emitter_ids().get(isin) if isin else None)
        default_risk.save_radar_hits([{
            "secid": item.get("secid") or isin,
            "isin": isin,
            "emitter_id": str(eid) if eid else None,
            "name": item.get("name") or isin,
            "rule": "13",
            "price": round(price, 2),
            "offer_date": item.get("offer_date"),
            "reason": f"признак №13: цена {price:.1f}% < 98% за {days} дн. до пут-оферты",
        }], today)
    except Exception as exc:  # noqa: BLE001
        print(f"[offers] tainted №13 {isin}: {exc}")
    try:
        import llm_usage
        import scout
        key = scout._detective_key(item)
        if key and not scout.was_checked_today(key, today) and not llm_usage.budget_exceeded():
            scout.check_issuer(scout._detective_query(item), today=today, force=True)
            scout.mark_checked_today(key, today)
    except Exception as exc:  # noqa: BLE001
        print(f"[offers] scout {isin}: {exc}")


_PSB_NOTICE = re.compile(r"https://www\.psbank\.ru/bank/press/depositary/\d{4}/\d{2}/\d{1,2}-\d{1,4}")
_PSB_TABLE = re.compile(r'<table\b[^>]*\bclass="depnews"[^>]*>(.*?)</table>', re.S)
_MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня",
           "июля", "августа", "сентября", "октября", "ноября", "декабря")


def _psb_date(text: str) -> date | None:
    match = re.fullmatch(r"(\d{1,2}) ([а-я]+) (\d{4})(?: г\.)?", text)
    if not match:
        return None
    day, month, year = match.groups()
    try:
        return date(int(year), _MONTHS.index(month) + 1, int(day))
    except ValueError:
        return None


def _psb_window(page: str, isin: str, event: date) -> tuple[date, date] | None:
    """Распознаёт только извещение ПСБ с одним корпоративным действием и одним ISIN."""
    tables = _PSB_TABLE.findall(page)
    if len(tables) != 3:
        return None
    rows = [
        [
            [" ".join(unescape(re.sub(r"<[^>]*>", "", cell)).split())
             for cell in re.findall(r"<td\b[^>]*>(.*?)</td>", row, re.S)]
            for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", table, re.S)
        ]
        for table in tables
    ]
    event_rows, securities, details = rows
    if (not event_rows or event_rows[0] != ["Реквизиты корпоративного действия"]
            or not details or details[0] != ["Детали корпоративного действия"]
            or len(securities) != 3 or securities[0] != ["Информация о ценных бумагах"]
            or len(securities[1]) != len(securities[2])
            or dict(zip(securities[1], securities[2])).get("ISIN") != isin):
        return None
    types = [row[1] for row in event_rows if len(row) == 2 and row[0] == "Код типа корпоративного действия"]
    days = [row[1] for row in event_rows if len(row) == 2 and row[0] == "Дата КД (план.)"]
    periods = [row[1] for row in details if len(row) == 2 and row[0] == "Период действия предложения"]
    if types != ["BPUT"] or len(days) != 1 or _psb_date(days[0]) != event or len(periods) != 1:
        return None
    match = re.fullmatch(r"с (.+) по (.+)", periods[0])
    if match:
        start, end = map(_psb_date, match.groups())
        if start and end and start <= end <= event:
            return start, end
    return None


def _verified_notice(url: Any, isin: str, event: date) -> tuple[date, date] | None:
    if not isinstance(url, str) or not _PSB_NOTICE.fullmatch(url):
        return None
    try:
        with httpx.stream("GET", url, timeout=8.0, follow_redirects=False) as response:
            if response.status_code != 200 or "text/html" not in response.headers.get("content-type", ""):
                return None
            page = bytearray()
            for chunk in response.iter_bytes(chunk_size=65536):
                page.extend(chunk)
                if len(page) > 2_000_000:
                    return None
        return _psb_window(page.decode("utf-8"), isin, event)
    except (httpx.HTTPError, UnicodeDecodeError):
        return None


def _now_msk() -> datetime:
    now = datetime.now(cu.MSK)
    today = cu.today_msk()
    return now if now.date() == today else datetime.combine(today, now.timetz())


def _reserve_search(key: str, today: date) -> dict[str, Any] | None:
    """Общий дневной лимит для обычного поиска и расследования спора."""
    import llm_providers as providers
    import llm_usage
    state = db.get_state(SEARCH_STATE_KEY, {}) or {}
    record = state.get(key, {})
    checked = _day(record.get("checked"))
    if (checked and (today - checked).days < SEARCH_RETRY_DAYS
            or sum(entry.get("checked") == today.isoformat() for entry in state.values()) >= SEARCH_DAILY_LIMIT
            or not providers.available(providers.PERPLEXITY) or llm_usage.budget_exceeded()):
        return None
    state = {k: v for k, v in state.items()
             if (_day(k.rsplit(":", 1)[-1]) or date.min) >= today}
    prev_verified = record.get("verified", {})
    prev_verified_at = record.get("verified_at") or (record.get("checked") if prev_verified else None)
    entry: dict[str, Any] = {"checked": today.isoformat(), "verified": prev_verified}
    if prev_verified_at:
        entry["verified_at"] = prev_verified_at
    state[key] = entry
    db.set_state(SEARCH_STATE_KEY, state)
    return state


def _disputed_sources(isin: str, event: date, today: date) -> dict:
    """Извещения дают справку по спору, но не разрешение на операцию."""
    import offer_evidence as evidence
    import llm_providers as providers
    from agent_brain import _call_llm_json_ex

    if not re.fullmatch(r"[A-Z]{2}[A-Z0-9]{9}[0-9]", isin):
        return {}
    issuer = evidence.issuer_evidence(isin, event, today)
    key = f"dispute:{isin}:{event.isoformat()}"
    record: dict[str, Any] = {}
    try:
        state = _reserve_search(key, today)
        if state is not None:
            record = state[key]
            response = _call_llm_json_ex(
                "Найди оригинал сообщения эмитента о выкупе облигаций по требованию владельцев или отмене "
                "и отдельное извещение ВТБ о сроке приёма поручений клиентов для этого выпуска и даты выкупа. "
                "Ищи только на e-disclosure.azipi.ru и www.vtb.ru. Верни JSON с полем urls, "
                "списком до четырёх прямых адресов страниц. Не пересказывай условия.",
                f"ISIN {isin}, дата выкупа {event:%d.%m.%Y}",
                providers.PERPLEXITY_SEARCH_EFFORT, temperature=0.0, max_tokens=350, provider=providers.PERPLEXITY,
            )
            data = response.get("data") if isinstance(response, dict) and response.get("status") == "ok" else None
            urls = data.get("urls") if isinstance(data, dict) else None
            if isinstance(urls, list):
                record["verified"] = evidence.verify_notices(urls[:4], isin, event)
                record["verified_at"] = today.isoformat()
                db.set_state(SEARCH_STATE_KEY, state)
        else:
            record = (db.get_state(SEARCH_STATE_KEY, {}) or {}).get(key, {}) or {}
    except Exception as exc:
        print(f"[offers] поиск документов {isin}: {type(exc).__name__}")
        record = (db.get_state(SEARCH_STATE_KEY, {}) or {}).get(key, {}) or record
    verified_at = _day(record.get("verified_at") or record.get("checked"))
    verified = record.get("verified") if verified_at and 0 <= (today - verified_at).days < SEARCH_RETRY_DAYS else {}
    return evidence.combine(issuer, verified or {})


def _find_offer_notice(isin: str, event: date, today: date) -> dict[str, Any]:
    """ИИ даёт адрес извещения. Условие берётся только из независимо полученного документа."""
    import llm_providers as providers
    from agent_brain import _call_llm_json_ex

    if not re.fullmatch(r"[A-Z]{2}[A-Z0-9]{9}[0-9]", isin):
        return {}
    key = f"{isin}:{event.isoformat()}"
    state = _reserve_search(key, today)
    if state is None:
        return ((db.get_state(SEARCH_STATE_KEY, {}) or {}).get(key) or {}).get("verified", {})
    record = state[key]
    result = _call_llm_json_ex(
        "Найди опубликованный период действия пут-оферты по точному выпуску и дате. "
        "Ищи извещение депозитария www.psbank.ru/bank/press/depositary. "
        'Верни JSON {"isin":"...","event_date":"YYYY-MM-DD","urls":["..."]} с адресами извещений.',
        f"site:psbank.ru/bank/press/depositary {isin} {event.isoformat()} "
        f"({event.day} {_MONTHS[event.month - 1]} {event.year})",
        providers.PERPLEXITY_SEARCH_EFFORT, temperature=0.0, max_tokens=350, provider=providers.PERPLEXITY,
    )
    found = result.get("data")
    if (result.get("status") == "ok" and isinstance(found, dict)
            and found.get("isin") == isin and found.get("event_date") == event.isoformat()
            and isinstance(found.get("urls"), list)):
        windows = {_verified_notice(url, isin, event) for url in found["urls"][:3]} - {None}
        if len(windows) == 1:
            start, end = windows.pop()
            record["verified"] = {"kind": "put", "window_start": start.isoformat(),
                                  "window_end": end.isoformat(), "window_source": "депозитария ПСБ"}
        elif len(windows) > 1:
            record["verified"] = {}
        db.set_state(SEARCH_STATE_KEY, state)
    return record["verified"]


def _disputed_card(item: dict, event: date, today: date, evidence: dict) -> dict:
    """Событие, а не день публикации, связывает источники и одно предупреждение."""
    issuer = evidence.get("issuer") or {}
    broker = evidence.get("broker") or {}
    day = event.isoformat()
    isin = item["isin"].upper()
    lines = [f"На {_fmt(day, year=True)} биржа одновременно указала выкуп и отмену или другое событие. "
             "Прежняя рекомендация снята."]
    status = issuer.get("status")
    start, end = _window(issuer, event)
    if status == "put":
        lines.append("В раскрытии эмитента указан выкуп по требованию владельца.")
        if start and end:
            lines.append(f"Срок предъявления эмитенту с {_fmt(start.isoformat())} по {_fmt(end.isoformat())}.")
    elif status == "cancelled":
        lines.append("Найдено раскрытие об отмене выкупа.")
    elif status == "conflict":
        lines.append("В раскрытиях есть расхождения.")
    else:
        lines.append("Однозначного раскрытия эмитента пока нет.")
    cutoff = _day(broker.get("deadline"))
    cutoff_time: str | None = None
    raw_time = str(broker.get("time") or "").strip()
    tm = re.fullmatch(r"(\d{2}):(\d{2})", raw_time)
    if tm and int(tm[1]) <= 23 and int(tm[2]) <= 59:
        cutoff_time = raw_time
    if broker.get("conflict") or (end and cutoff and cutoff > end):
        lines.append("Сроки расходятся. Приём поручений ВТБ не подтверждён.")
        cutoff = None
        cutoff_time = None
    elif cutoff:
        clock = f" до {cutoff_time} МСК" if cutoff_time else ""
        lines.insert(0, f"Срок приёма поручений ВТБ — {_fmt(cutoff.isoformat(), year=True)}{clock}.")
    else:
        lines.append("Отдельный срок приёма поручений ВТБ не подтверждён.")
        cutoff_time = None
    # При неизвестном сроке брокера ориентир нужен только для раннего предупреждения.
    # Не подставляем его в качестве срока ВТБ и не подтверждаем действительность оферты.
    limit = cutoff or end or event
    deadline_time = cutoff_time if cutoff else None
    before_deadline = today < limit
    if not before_deadline and today == limit and deadline_time:
        h, m = map(int, deadline_time.split(":"))
        now = _now_msk()
        now_on_day = now if now.date() == today else datetime.combine(today, now.timetz())
        before_deadline = now_on_day < datetime(limit.year, limit.month, limit.day, h, m, tzinfo=cu.MSK)
    urgent = False
    if _positive(item.get("quantity")) and status != "cancelled" and before_deadline:
        if cutoff or end:
            remind = limit
            for _ in range(WINDOW_BUFFER_TRADING_DAYS):
                remind = cu.previous_trading_day(remind)
        else:
            remind = event - timedelta(days=UNKNOWN_WINDOW_BUFFER_DAYS)
        urgent = today >= remind
    for source in (issuer, broker):
        if source.get("source"):
            lines.append(source["source"])
    if urgent:
        if not cutoff and end:
            lines.insert(0, f"Срок эмитента заканчивается {_fmt(end.isoformat(), year=True)}.")
        elif not cutoff:
            lines.insert(0, "Сроки не подтверждены. Есть риск пропустить приём поручений.")
        lines.append("Что делать: откройте уведомление ВТБ. Не подавайте поручение по прежней рекомендации.")
    else:
        lines.append("Агент продолжает сверку.")
    target = (
        f"контроль до {limit.isoformat()} {deadline_time} МСК"
        if urgent and deadline_time
        else f"контроль до {limit.isoformat()}" if urgent else "дождаться уточнения"
    )
    return {
        "ticker_or_isin": isin, "isin": isin, "secid": item.get("secid"),
        "sec_type": "bond", "name": item.get("name"), "signal_type": "bond_offer",
        "action": STAGE_DEADLINE if urgent else STAGE_DISPUTED, "horizon": f"до {_fmt(day)}",
        "target": target,
        "reason": "\n".join(lines),
    }


def deadline_alert_allowed(card: dict) -> bool:
    """Проверяем срок ещё раз при отправке. Учитываем и старые скрытые карточки этого события."""
    match = re.fullmatch(r"контроль до (\d{4}-\d\d-\d\d)(?: (\d\d):(\d\d) МСК)?", card.get("target") or "")
    day = _day(match[1]) if match else None
    now = _now_msk()
    today = now.date()
    if not day:
        return False
    if match[2] is not None:
        h, m = int(match[2]), int(match[3])
        if h > 23 or m > 59 or now >= datetime(day.year, day.month, day.day, h, m, tzinfo=cu.MSK):
            return False
    elif today >= day:
        return False
    with db.get_conn() as conn:
        return not conn.execute(
            "SELECT 1 FROM sent_ideas WHERE signal_type='bond_offer' AND action=? AND UPPER(isin)=? "
            "AND horizon=? AND tg_sent=1 AND created_at>=? LIMIT 1",
            (STAGE_DEADLINE, str(card.get("isin") or card.get("ticker_or_isin") or "").upper(), card.get("horizon"),
             (today - timedelta(days=60)).isoformat()),
        ).fetchone()


def _event_cards(isin: str, horizon: str, since: str, visible: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cards = [card for card in visible if card.get("horizon") == horizon and card["created_at"] >= since]
    if not cards:
        with db.get_conn() as conn:
            row = conn.execute(
                "SELECT * FROM sent_ideas WHERE UPPER(isin) = ? AND signal_type = 'bond_offer' AND horizon = ? "
                "AND created_at >= ? AND user_decision <> 'pending' ORDER BY id DESC LIMIT 1",
                (isin, horizon, since),
            ).fetchone()
        if row:
            cards.append(dict(row))
    return cards


def _last_comparison(info: dict[str, Any], prior: list[dict[str, Any]]) -> float | None:
    rate = _clean_float(info.get("new_rate"))
    if rate is not None:
        target = f"купон после оферты {rate:.2f}%"
        for old in sorted(prior, key=lambda card: card["id"], reverse=True):
            if old["target"] != target:
                continue
            text = old.get("reason") or ""
            match = re.search(r"против ([-\d.]+)% у ОФЗ|годности ОФЗ \(([-\d.]+)%\)", text)
            if match:
                return _clean_float(match.group(1) or match.group(2))
    return None


def _card_state(card: dict[str, Any]) -> tuple[Any, ...]:
    text = card.get("reason") or ""
    if card.get("action") == STAGE_CONFLICT:
        return card["action"], card["target"], text
    window = next((line for line in text.splitlines() if line.startswith("Окно заявок")), None)
    accounts_line = next((line for line in text.splitlines() if line.startswith("По счетам:")), None)
    return card["action"], card["target"], "риск дефолта в 8–11×" in text, window, accounts_line


def _card_event(card: dict[str, Any]) -> date | None:
    created = _day((card.get("created_at") or "")[:10])
    match = re.fullmatch(r"до (\d{2})\.(\d{2})", card.get("horizon") or "")
    if created and match:
        day, month = map(int, match.groups())
        for year in (created.year, created.year + 1):
            event = _day(f"{year:04d}-{month:02d}-{day:02d}")
            if event and 0 <= (event - created).days <= LOOKAHEAD_DAYS + 1:
                return event
    return None


def _fmt_qty(value: float | None) -> str:
    if value is None:
        return "?"
    return f"{int(round(value))}" if abs(value - round(value)) < 1e-6 else f"{value:g}"


def _account_label(item: dict[str, Any]) -> str:
    label = str(item.get("account_label") or "").strip()
    if label:
        return label
    return "ИИС-3" if (item.get("account_type") or "broker") == "iis3" else "БС"


def _accounts_line(accounts: list[dict[str, Any]] | None) -> str:
    if not accounts or len(accounts) < 2:
        return ""
    parts = [f"{acc['label']} — {_fmt_qty(acc.get('quantity'))} шт." for acc in accounts]
    total = sum(acc["quantity"] for acc in accounts if acc.get("quantity") is not None)
    suffix = f" (всего {_fmt_qty(total)} шт.)." if total > 0 else "."
    return "По счетам: " + ", ".join(parts) + suffix


def _reconcile_issues(portfolio: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Согласует данные выпуска по всем счетам независимо от порядка строк портфеля."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in portfolio:
        if item.get("isin") and item.get("sec_type") in ("bond", "eurobond"):
            grouped.setdefault(str(item["isin"]).upper(), []).append(item)

    reconciled: dict[str, dict[str, Any]] = {}
    for isin, rows in sorted(grouped.items()):
        ordered = sorted(
            rows,
            key=lambda r: (
                0 if (r.get("account_type") or "broker") != "iis3" else 1,
                str(r.get("account_id") or ""),
                str(r.get("offer_date") or ""),
            ),
        )
        known_dates: set[date] = set()
        accounts: list[dict[str, Any]] = []
        live_prices: list[float] = []
        report_prices: list[float] = []
        total_qty = 0.0
        has_qty = False

        for row in ordered:
            event = _day(str(row.get("offer_date"))[:10])
            if event:
                known_dates.add(event)
            qty = _positive(row.get("quantity"))
            if qty is not None:
                total_qty += qty
                has_qty = True
            lp = _positive(row.get("live_price"))
            if lp is not None:
                live_prices.append(lp)
            rp = _positive(row.get("report_price"))
            if rp is not None:
                report_prices.append(rp)
            accounts.append({
                "account_id": str(row.get("account_id") or ""),
                "account_type": row.get("account_type") or "broker",
                "label": _account_label(row),
                "quantity": qty,
                "offer_date": event.isoformat() if event else None,
            })

        dates_sorted = sorted(known_dates)
        agreed_date = dates_sorted[0] if len(dates_sorted) == 1 else None
        conflict_dates = dates_sorted if len(dates_sorted) > 1 else []
        first = ordered[0]
        merged = {
            **first,
            "isin": isin,
            "secid": next((r.get("secid") for r in ordered if r.get("secid")), first.get("secid")),
            "name": next((r.get("name") for r in ordered if r.get("name")), first.get("name")),
            "faceunit": next((r.get("faceunit") for r in ordered if r.get("faceunit")), first.get("faceunit")),
            "currency": next((r.get("currency") for r in ordered if r.get("currency")), first.get("currency")),
            "mat_date": next((r.get("mat_date") for r in ordered if r.get("mat_date")), first.get("mat_date")),
            "emitter_id": next((r.get("emitter_id") for r in ordered if r.get("emitter_id")), first.get("emitter_id")),
            "offer_date": agreed_date.isoformat() if agreed_date else None,
            "live_price": min(live_prices) if live_prices else None,
            "report_price": min(report_prices) if report_prices else None,
            "quantity": total_qty if has_qty else first.get("quantity"),
            "accounts": accounts,
        }
        reconciled[isin] = {
            "isin": isin,
            "item": merged,
            "agreed_date": agreed_date,
            "conflict_dates": conflict_dates,
            "accounts": accounts,
        }
    return reconciled


def offer_positions(portfolio: list[dict[str, Any]]) -> dict[str, date | None]:
    return {isin: rec["agreed_date"] for isin, rec in _reconcile_issues(portfolio).items()}


def offer_conflicts(portfolio: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Выпуски портфеля с разными датами оферты на разных счетах."""
    out: list[dict[str, Any]] = []
    for isin, rec in _reconcile_issues(portfolio).items():
        if not rec["conflict_dates"]:
            continue
        item = rec["item"]
        out.append({
            "isin": isin,
            "name": item.get("name") or isin,
            "dates": [d.isoformat() for d in rec["conflict_dates"]],
            "dates_labels": [_fmt(d, year=True) for d in rec["conflict_dates"]],
            "accounts": rec["accounts"],
        })
    return out


def advise_conflict(issue: dict[str, Any]) -> dict[str, Any]:
    """Карточка предупреждения при расхождении дат оферты одного выпуска между счетами."""
    item = issue["item"]
    dates_text = ", ".join(_fmt(d, year=True) for d in issue["conflict_dates"])
    acc_parts = [
        f"{acc['label']} — {_fmt_qty(acc.get('quantity'))} шт. "
        f"({_fmt(_day(acc['offer_date']), year=True) if _day(acc.get('offer_date')) else 'дата не указана'})"
        for acc in issue["accounts"]
    ]
    return {
        "ticker_or_isin": item["isin"],
        "isin": item["isin"],
        "secid": item.get("secid"),
        "sec_type": "bond",
        "name": item.get("name"),
        "action": STAGE_CONFLICT,
        "horizon": "расхождение дат",
        "target": "проверить дату оферты",
        "reason": (
            f"В счетах указаны разные даты оферты ({dates_text}) — проверьте отчёты и условия на бирже.\n"
            f"По счетам: {'; '.join(acc_parts)}."
        ),
        "entry_price": _clean_float(item.get("live_price")),
        "signal_type": "bond_offer",
    }


def offer_card_status(
    card: dict[str, Any],
    positions: dict[str, date | None],
    today: date,
    *,
    full_portfolio: bool = True,
    conflicts: set[str] | None = None,
) -> str:
    """Текущая карточка, устаревшая карточка или временно неизвестная дата."""
    isin = str(card.get("isin") or card.get("ticker_or_isin") or "").upper()
    if card.get("action") == STAGE_CONFLICT:
        if conflicts is not None:
            if isin in conflicts:
                return "current"
            return "stale" if (full_portfolio or isin in positions) else "unknown"
        if isin not in positions:
            return "stale" if full_portfolio else "unknown"
        return "stale" if positions[isin] is not None else "unknown"
    if conflicts is not None and isin in conflicts:
        return "stale"
    event = _card_event(card)
    if event and event < today:
        return "stale"
    if isin not in positions:
        return "stale" if full_portfolio else "unknown"
    current = positions[isin]
    if current is None:
        return "unknown"
    if current < today or card.get("horizon") != f"до {_fmt(current)}" or (event and event != current):
        return "stale"
    return "current"


def run_offer_advisor(portfolio: list[dict[str, Any]] | None = None) -> int:
    """Обновляет одну карточку на выпуск при изменении совета, купона или статуса окна."""
    with _RUN_LOCK:
        return _run_offer_advisor(portfolio)


def _run_offer_advisor(portfolio: list[dict[str, Any]] | None) -> int:
    today = cu.today_msk()
    full = portfolio is None
    portfolio = db.get_portfolio() if full else portfolio
    issues = _reconcile_issues(portfolio)
    positions = {isin: rec["agreed_date"] for isin, rec in issues.items()}
    active_conflicts = {
        isin for isin, rec in issues.items()
        if rec["conflict_dates"] and any(0 <= (d - today).days <= LOOKAHEAD_DAYS for d in rec["conflict_dates"])
    }
    agreed_soon = [
        rec["item"] for rec in issues.values()
        if rec["agreed_date"] and 0 <= (rec["agreed_date"] - today).days <= LOOKAHEAD_DAYS
    ]
    visible = []
    for card in db.get_visible_cards():
        if card.get("signal_type") != "bond_offer":
            continue
        status = offer_card_status(
            card, positions, today, full_portfolio=full, conflicts=active_conflicts,
        )
        isin = str(card.get("isin") or card.get("ticker_or_isin") or "").upper()
        missing_date = isin in positions and positions[isin] is None and isin not in active_conflicts
        if status == "stale" or (missing_date and card.get("action") not in (STAGE_WAIT, STAGE_KEEP, LEGACY_CHOOSE)):
            db.hide_idea(card["id"])
        else:
            visible.append(card)
    if not agreed_soon and not active_conflicts:
        return 0
    created = 0
    for isin in sorted(active_conflicts):
        issue = issues[isin]
        item = issue["item"]
        price = _positive(item.get("live_price")) or _positive(item.get("report_price"))
        if (price is not None and price < learning.DEFAULT_PRICE_MIN) or db.is_defaulted_bond(isin):
            continue
        previous = [card for card in visible if str(card.get("isin") or "").upper() == isin]
        card = advise_conflict(issue)
        since = (today - timedelta(days=60)).isoformat()
        prior = _event_cards(isin, card["horizon"], since, previous)
        if any(_card_state(old) == _card_state(card) for old in prior):
            continue
        if learning.save_idea(card, "portfolio_alert"):
            for old in previous:
                db.hide_idea(old["id"])
            created += 1
    if not agreed_soon:
        return created
    curve = None
    saved_moex = db.get_state(MOEX_STATE_KEY, {}) or {}
    saved_disputes = db.get_state(DISPUTED_KEY, {}) or {}
    disputes = {key: day for key, day in saved_disputes.items() if (_day(day) or date.min) >= today}
    moex_cache = {key: entry for key, entry in saved_moex.items()
                  if (_day(key.rsplit(":", 1)[-1]) or date.min) >= today}
    for item in sorted(agreed_soon, key=lambda bond: (bond["offer_date"], bond["isin"])):
        isin = str(item.get("isin") or "").upper()
        price = _positive(item.get("live_price")) or _positive(item.get("report_price"))
        if not isin or (price is not None and price < learning.DEFAULT_PRICE_MIN) or db.is_defaulted_bond(isin):
            continue
        event = date.fromisoformat(item["offer_date"])
        previous = [card for card in visible if str(card.get("isin") or "").upper() == isin]
        since = (event - timedelta(days=60)).isoformat()
        event_horizon = f"до {_fmt(item['offer_date'])}"
        event_key = f"{isin}:{event.isoformat()}"
        prior = _event_cards(isin, event_horizon, since, previous)
        try:
            try:
                info = offer_info(isin, item["offer_date"])
            except Exception as exc:  # noqa: BLE001
                print(f"[offers] Мосбиржа {isin}: {type(exc).__name__}")
                info = None
            # После противоречия безусловный put из резервной таблицы не снимает запрет.
            # Даже при временной недоступности ISS ждём прямого уточнения этой же даты.
            if info and info.get("conflict"):
                disputes[event_key] = event.isoformat()
            elif info and info.get("kind"):
                disputes.pop(event_key, None)
            if event_key in disputes:
                moex_cache.pop(event_key, None)
                # Сохраняем запрет до потенциально долгого поиска документов или перезапуска.
                if event_key not in saved_disputes:
                    db.set_state(DISPUTED_KEY, disputes)
                # Сначала убираем прежний совет, даже если сеть недоступна.
                for old in prior:
                    if old["action"] not in (STAGE_DISPUTED, STAGE_DEADLINE):
                        db.hide_idea(old["id"])
                try:
                    evidence = _disputed_sources(isin, event, today)
                except Exception as exc:
                    print(f"[offers] источники спора {isin}: {type(exc).__name__}")
                    evidence = {}
                warning = _disputed_card(item, event, today, evidence)
                if not any((old["action"], old["target"], old["reason"])
                           == (warning["action"], warning["target"], warning["reason"])
                           for old in prior):
                    if learning.save_idea(warning, "portfolio_alert"):
                        for old in prior:
                            db.hide_idea(old["id"])
                        created += 1
                continue
            if info and info.get("kind") in ("call", "non_put"):
                moex_cache.pop(event_key, None)
                for old in prior:
                    db.hide_idea(old["id"])
                continue
            if info is None and event_key in moex_cache:
                cached = moex_cache[event_key]
                last_seen = _day(cached.get("seen"))
                cached_info = cached.get("info") or {}
                if last_seen and (today - last_seen).days <= MOEX_TERMS_MAX_AGE:
                    info = cached_info
                else:
                    info = {key: cached_info[key] for key in
                            ("kind", "window_start", "window_end", "put_price", "board", "faceunit")
                            if cached_info.get(key) not in (None, "")}
                    info["kind"] = info.get("kind") or "put"
            elif info is not None and info.get("kind") == "put":
                moex_cache[event_key] = {"seen": today.isoformat(), "info": info}
            else:
                if info is not None:
                    moex_cache.pop(event_key, None)
                    if info.get("authoritative_absence"):
                        for old in prior:
                            db.hide_idea(old["id"])
                        continue
                try:
                    info = _moex_put_date(isin, event)
                except Exception as exc:  # noqa: BLE001
                    print(f"[offers] резервный источник Мосбиржи {isin}: {type(exc).__name__}")
            info = info or {}
            start, end = _window(info, event)
            if (info.get("kind") != "put" or not start or not end
                    or not info.get("put_price") or info.get("new_rate") is None):
                notice = _find_offer_notice(isin, event, today)
                if notice and (not start or not end):
                    psb_start, psb_end = _window(notice, event)
                    if (not start or start == psb_start) and (not end or end == psb_end):
                        info = {**info, **notice}
            if info.get("kind") != "put":
                continue
            if curve is None and _coupon_currency(item, info) in RUB and info.get("new_rate") is not None:
                try:
                    curve = _ofz_curve()
                except Exception as exc:  # noqa: BLE001
                    print(f"[offers] кривая ОФЗ недоступна: {type(exc).__name__}")
                    curve = []
            ofz_yield = _ofz_yield(item, info, curve or [])
            if ofz_yield is None and _coupon_currency(item, info) in RUB:
                ofz_yield = _last_comparison(info, prior)
            card = advise(item, info, ofz_yield)
            start, end = _window(info, event)
            if (card["action"] in (STAGE_SELL, STAGE_PUT) and info.get("board")
                    and start and end and start <= today < end):
                try:
                    info = {**info, "market_bid": _market_bid(isin, info["board"], _positive(item.get("quantity")))}
                    card = advise(item, info, ofz_yield)
                except Exception as exc:  # noqa: BLE001
                    print(f"[offers] заявка на покупку {isin}: {type(exc).__name__}")
        except Exception as exc:  # noqa: BLE001
            print(f"[offers] {isin}: {type(exc).__name__}")
            continue
        risk13, risk_price, risk_days = _offer_below_98(item, today)
        if risk13 and risk_price is not None and risk_days is not None:
            _record_offer_risk13(item, risk_price, risk_days, today)
        if any(_card_state(old) == _card_state(card) for old in prior):
            continue
        if learning.save_idea(card, "portfolio_alert"):
            for old in previous:
                db.hide_idea(old["id"])
            created += 1
    if disputes != saved_disputes:
        db.set_state(DISPUTED_KEY, disputes)
    if moex_cache != saved_moex:
        db.set_state(MOEX_STATE_KEY, moex_cache)
    return created
