"""Даты и торговые дни — одно место вместо копий в разных модулях.

Календарь праздников — market_history._NO_SETTLEMENT (в дни переносов биржа торгует).
Свежий кэш MOEX dailytable накладывается в market_history._is_settlement_day; отсюда в сеть не ходим."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Callable
from zoneinfo import ZoneInfo

import market_history as mh

MSK = ZoneInfo("Europe/Moscow")


def today_msk(now: datetime | None = None) -> date:
    return (now or datetime.now(timezone.utc)).astimezone(MSK).date()


def is_trading_day(day: date) -> bool:
    """Будний день, когда биржа торгует (не праздник из market_history._NO_SETTLEMENT
    и не будний is_work_day=0 из свежего кэша dailytable).
    Рабочие субботы не включаем: бэктест div_rally их пропускает (используй is_settlement_day для расчётов/опросов)."""
    return day.weekday() < 5 and mh._is_settlement_day(day)


def is_settlement_day(day: date) -> bool:
    """День с биржевыми расчётами, включая рабочие субботы из market_history._WORKING_SATURDAYS."""
    return mh._is_settlement_day(day)


def previous_trading_day(day: date, is_trading: Callable[[date], bool] | None = None) -> date:
    is_trading = is_trading or is_trading_day
    day -= timedelta(days=1)
    while not is_trading(day):
        day -= timedelta(days=1)
    return day


def next_trading_day(day: date, is_trading: Callable[[date], bool] | None = None) -> date:
    is_trading = is_trading or is_trading_day
    day += timedelta(days=1)
    while not is_trading(day):
        day += timedelta(days=1)
    return day


def add_trading_days(day: date, n: int, is_trading: Callable[[date], bool] | None = None) -> date:
    is_trading = is_trading or is_trading_day
    while n > 0:
        day += timedelta(days=1)
        if is_trading(day):
            n -= 1
    return day


def trading_days_after(start: date, end: date, is_trading: Callable[[date], bool] | None = None) -> int:
    """Сколько торговых дней в промежутке (start, end]."""
    is_trading = is_trading or is_trading_day
    n, day = 0, start
    while day < end:
        day += timedelta(days=1)
        if is_trading(day):
            n += 1
    return n


BUY_DAYS = (11, 26)  # зарплата 10 и 25 числа: сообщения «куда вложить» уходят в Telegram на следующий день


def is_buy_day(day: date, is_trading: Callable[[date], bool] | None = None) -> bool:
    """День покупок: 11-е и 26-е число; если это выходной или праздник — ближайший следующий торговый день."""
    is_trading = is_trading or is_trading_day
    if not is_trading(day):
        return False
    for d in BUY_DAYS:
        target = date(day.year, day.month, d)
        if not is_trading(target):
            target = next_trading_day(target, is_trading)
        if day == target:
            return True
    return False


def ddmm(day: date | str | None, year: bool = False) -> str:
    """Дата для сообщений: 15.11 или 15.11.2026; «—», если даты нет."""
    if isinstance(day, str):
        try:
            day = date.fromisoformat(day[:10])
        except ValueError:
            day = None
    if not day:
        return "—"
    return day.strftime("%d.%m.%Y" if year else "%d.%m")
