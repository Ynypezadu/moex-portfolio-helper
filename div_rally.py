"""Дивидендное ралли вживую: сигналы в Telegram «купить сегодня» и «продать сегодня».

Правило ровно как в проверке на истории (research/probe_recheck.py div, docs/protocols/div-rally-protocol-2014-2018.md):
- бумага в составе IMOEX (берём нынешний состав);
- дивиденд объявлен (дата объявления на dohod.ru) строго раньше дня решения — торгового дня накануне покупки;
- покупка по закрытию за 19 торговых дней до последнего дня с дивидендом;
- продажа по закрытию последнего дня с дивидендом, до гэпа (сам дивиденд не получаем);
- оценка против MCFTR, издержки 0,5% за круг (learning.SIGNALS["div_rally"]).

Каждая покупка пишется в журнал прогнозов (signal_type div_rally) и оценивается как все идеи:
вход — закрытие дня сигнала, выход — через 19 торговых дней, то есть в день продажи.
2019–2026: +1,6% за сделку против MCFTR; 2014–2018 не подтвердилось. Поэтому — малыми суммами.
"""
from __future__ import annotations

import html
import re
import time
from datetime import date, datetime, timedelta
from typing import Any

import httpx

import db
import signal_guard
import calendar_utils as cu
import market_history as mh
from moex_client import get_index_constituents
from tg_notifier import send_telegram_text

SIGNAL = "div_rally"
HOLD_DAYS = 19          # торговых дней от покупки до последнего дня с дивидендом
STATE_KEY = "div_rally"
MOVE_MAX_DAYS = 45  # реестр сдвинули не дальше — иначе считаем выплату отменённой
LAST_GOOD_MAX_DAYS = 5  # сбой страницы dohod.ru: берём таблицу не старше стольких дней (выходные + день)
RETRY_MAX = 5  # сайт лежит целиком — дальше не ждём повторов на каждой бумаге
RETRY_PAUSE_SEC = 5
# 2026-11-09 (решение пользователя после панели 10 моделей): «рубильник» — новые покупки останавливаются,
# если правило перестало работать вживую (единый рубильник learning.breaker_status: >=8 живых случаев,
# последние 4 подряд хуже индекса или сумма последних 8 <= -8 п.п.). Продажи открытых позиций идут как обычно.
PAUSE_LOSING_STREAK = 4
PAUSE_WINDOW = 8
PAUSE_SUM_PCT = -8.0


def pause_reason() -> int | None:
    """Сколько последних сделок хуже индекса, если покупки пора остановить; иначе None."""
    import learning
    st = learning.breaker_status(SIGNAL)
    if not st["paused"]:
        return None
    reason = st.get("reason") or ""
    if "сумма" in reason:
        return -PAUSE_WINDOW  # минус — сработало условие по сумме, а не серия
    return PAUSE_LOSING_STREAK


def is_trading_day(day: date) -> bool:
    """Будний день, когда биржа торгует. С 2023 года биржа закрыта только в сами праздники из
    market_history._NO_SETTLEMENT (в дни переносов торгует) — сверено по IMOEX 2023-06…2026-11.
    Выходные не считаем: в истории их нет, и правило на них не проверялось."""
    return cu.is_trading_day(day)


def trading_days_after(start: date, end: date) -> int:
    """Сколько торговых дней в промежутке (start, end]."""
    return cu.trading_days_after(start, end, is_trading_day)


def previous_trading_day(day: date) -> date:
    return cu.previous_trading_day(day, is_trading_day)


def parse_dohod(page: str) -> list[dict[str, Any]] | None:
    """Строки таблицы dohod.ru: дата объявления, дата реестра, сумма. Прогнозы («(прогноз)» в дате реестра)
    отбрасываем. У свежих выплат сайт часто ещё не проставил дату объявления («n/a») — такие строки
    оставляем с announced=None: дату заменит день, когда агент впервые увидел выплату (см. run).
    None — таблицы нет (сайт поменял вёрстку)."""
    for table in re.findall(r'<table class="content-table"[^>]*>.*?</table>', page, re.S):
        rows = [
            [html.unescape(re.sub(r"<[^>]+>", "", c)).strip() for c in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", row, re.S)]
            for row in re.findall(r"<tr.*?</tr>", table, re.S)
        ]
        if not rows or "Дата объявления дивиденда" not in rows[0]:
            continue
        head = rows[0]
        col_a, col_r, col_amt = head.index("Дата объявления дивиденда"), head.index("Дата закрытия реестра"), head.index("Дивиденд")
        by_record: dict[str, dict[str, Any]] = {}
        for row in rows[1:]:
            if len(row) <= max(col_a, col_r, col_amt):
                continue
            a = re.match(r"(\d\d)\.(\d\d)\.(\d{4})$", row[col_a])
            r = re.match(r"(\d\d)\.(\d\d)\.(\d{4})", row[col_r])
            try:
                amount = float(row[col_amt].replace(",", ".").replace(" ", ""))
            except ValueError:
                continue
            if not r or amount <= 0 or "прогноз" in row[col_r]:
                continue
            try:
                date(int(r[3]), int(r[2]), int(r[1]))
                if a:
                    date(int(a[3]), int(a[2]), int(a[1]))
            except ValueError:
                continue  # невозможная дата вроде 31.02
            item = {"announced": f"{a[3]}-{a[2]}-{a[1]}" if a else None,
                    "record_date": f"{r[3]}-{r[2]}-{r[1]}", "amount": amount}
            # Одна дата реестра = одна выплата: дубли схлопываем, берём самую раннюю дату объявления
            old = by_record.get(item["record_date"])
            if old is None or (item["announced"] or "9999") < (old["announced"] or "9999"):
                by_record[item["record_date"]] = item
        return sorted(by_record.values(), key=lambda d: d["record_date"])
    if _only_summary(page):
        return []  # компания дивидендов не платила (UGLD): на странице только сводка «прогноз 0», таблицы выплат нет
    return None


def _only_summary(page: str) -> bool:
    """На странице одна сводная таблица по годам («Год», «Дивиденд (руб.)») и нет таблицы выплат."""
    tables = re.findall(r'<table class="content-table"[^>]*>.*?</table>', page, re.S)
    return bool(tables) and all("Дата закрытия реестра" not in t for t in tables) and any(
        re.search(r"<t[hd][^>]*>\s*Год\s*</t[hd]>", t) for t in tables)


def fetch_dividends(secid: str) -> list[dict[str, Any]] | None:
    """Свежая таблица дивидендов с dohod.ru. None — не удалось загрузить."""
    try:
        r = httpx.get(f"https://www.dohod.ru/ik/analytics/dividend/{secid.lower()}",
                      timeout=20.0, headers={"User-Agent": "Mozilla/5.0"})
    except httpx.HTTPError:
        return None
    if r.status_code == 404:
        return []
    if r.status_code != 200:
        return None
    try:
        return parse_dohod(r.text)
    except Exception as exc:  # noqa: BLE001  вёрстка сайта поменялась — не роняем весь запуск
        print(f"[div_rally] dohod.ru {secid}: не разобрать страницу ({exc})")
        return None


def buy_candidates(today: date, dividends: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Покупки на сегодня: до последнего дня с дивидендом ровно 19 торговых дней,
    и дивиденд объявлен раньше дня решения (вчерашнего торгового дня)."""
    if not is_trading_day(today):
        return []
    decision = previous_trading_day(today).isoformat()
    out = []
    for secid, items in dividends.items():
        for d in items:
            cum = date.fromisoformat(mh._last_cum_day(d["record_date"]))
            # Последний день с дивидендом в рабочую субботу: в проверке таких сделок не было
            # (субботних свечей в истории нет), и в выходные агент не запускается — пропускаем
            if cum <= today or not is_trading_day(cum) or trading_days_after(today, cum) != HOLD_DAYS:
                continue
            if not d.get("announced") or not d["announced"] < decision:
                continue
            out.append({"secid": secid, **d, "sell_day": cum.isoformat()})
    return out


def _fmt(day: str) -> str:
    return date.fromisoformat(day).strftime("%d.%m.%Y")


def _safety(secid: str, price: float | None) -> list[str]:
    """Штук на 10 тыс. ₽ и стоп-заявка −5% (trades.safety_lines). Без цены посчитать нечего."""
    if not price:
        return ["🛡 Стоп-заявка: на 5% ниже цены покупки (исполнить на 1% ниже)."]
    import trades  # здесь: trades тянет learning и биржу
    return trades.safety_lines(price, 1, "stock", secid=secid)


def _buy_text(c: dict[str, Any], name: str, price: float | None) -> str:
    return "\n".join([
        f"💰 КУПИТЬ {name} ({c['secid']}) сегодня до закрытия",
        f"Продать {_fmt(c['sell_day'])} до закрытия — до даты, когда дивиденд ({c['amount']:g} ₽) отрезается от цены.",
        *_safety(c["secid"], price),
        "Отмечать не нужно. Не купили — «Не покупал» на сайте.",
    ])


def _announced_txt(c: dict[str, Any]) -> str:
    if c.get("announced_by") == "first_seen":
        return f"на dohod.ru с {_fmt(c['announced'])} (дату объявления сайт не указал)"
    return f"объявлен {_fmt(c['announced'])}"


def _sell_text(p: dict[str, Any], maybe: bool = False) -> str:
    """maybe — покупку портфель ещё не подтвердил: не пугаем продажей бумаги, которой может не быть."""
    return (
        f"🔔 ПРОДАТЬ {p['name']} ({p['secid']}) сегодня до закрытия — в следующий торговый день отсечка дивиденда"
        + (" (если покупали по сигналу)." if maybe else ".")
    )


def _still_held(p: dict[str, Any]) -> bool:
    """Есть ли бумага в текущем портфеле (все счета). Без позиции «ПРОДАТЬ» в Telegram не шлём."""
    holdings = db.get_holdings()
    for key in ((p.get("secid") or "").upper(), (p.get("isin") or "").upper()):
        if key and float(holdings.get(key) or 0) > 0:
            return True
    return False


def _close_signal_position(p: dict[str, Any], state: dict[str, Any]) -> None:
    """Тихо закрыть позицию сигнала (бумаги уже нет / пользователь отказался)."""
    p["sold"] = True
    db.set_state(STATE_KEY, state)
    try:
        import trades
        trades.assume_exit(p.get("idea_id"))
    except Exception as exc:  # noqa: BLE001
        print(f"[div_rally] выход по {p.get('secid')} не записан: {exc}")


def _last_price(secid: str) -> float | None:
    try:
        bars = mh.get_series(secid, "share", (date.today() - timedelta(days=14)).isoformat())
        return bars[-1]["close"] if bars else None
    except Exception:  # noqa: BLE001
        return None


def run(today: date | None = None) -> dict[str, Any]:
    """Ежедневная проверка (будни, утром и днём на случай сбоя). Повторный запуск в тот же день
    ничего не дублирует: покупка и продажа по каждой выплате отмечаются в agent_state."""
    today = today or datetime.now(mh.MOSCOW_TZ).date()
    state = db.get_state(STATE_KEY) or {"positions": {}}
    positions: dict[str, dict[str, Any]] = state["positions"]
    result = {"buys": 0, "sells": 0, "warnings": 0, "errors": []}
    trading = is_trading_day(today)

    try:
        members = [r for r in get_index_constituents("IMOEX") if r.get("secid")]
    except Exception as exc:  # noqa: BLE001
        members = []
        result["errors"].append(f"состав IMOEX: {exc}")
    if not members and not result["errors"]:  # пустой ответ без исключения: покупки по индексу не проверены
        result["errors"].append("состав IMOEX пуст")
    names = {r["secid"]: r.get("name") or r["secid"] for r in members}

    # Дивиденды по бумагам индекса и по открытым позициям (бумага могла выйти из индекса)
    open_secids = {p["secid"] for p in positions.values() if not p.get("sold")}
    dividends: dict[str, list[dict[str, Any]]] = {}
    # Последняя удачно прочитанная таблица по бумаге: сайт иногда не отвечает на одну страницу,
    # а выплаты за день почти не меняются — тогда берём вчерашнюю, и сигнал покупки не теряется
    last_good: dict[str, dict[str, Any]] = state.setdefault("last_good", {})
    stale_from = (today - timedelta(days=LAST_GOOD_MAX_DAYS)).isoformat()
    retries = 0
    for secid in sorted(set(names) | open_secids):
        items = fetch_dividends(secid)
        if items is None and retries < RETRY_MAX:
            retries += 1
            time.sleep(RETRY_PAUSE_SEC)
            items = fetch_dividends(secid)
        if items is not None:
            last_good[secid] = {"day": today.isoformat(),
                                "items": [d for d in items if d["record_date"] >= (today - timedelta(days=10)).isoformat()]}
            dividends[secid] = items
        elif last_good.get(secid, {}).get("day", "") >= stale_from:
            dividends[secid] = [dict(d) for d in last_good[secid]["items"]]
            result.setdefault("stale", []).append(secid)
        else:
            result["errors"].append(f"dohod.ru {secid}")
        time.sleep(0.3)
    state["last_good"] = {s: v for s, v in last_good.items() if v["day"] >= stale_from}

    # Дата объявления, которой на сайте ещё нет: день, когда агент впервые увидел выплату.
    # Это не раньше настоящего объявления, так что в будущее не подглядываем (в худшем случае опоздаем)
    # Запоминаем только будущие выплаты без даты объявления
    seen: dict[str, str] = state.setdefault("first_seen", {})
    for secid, items in dividends.items():
        for d in items:
            if d.get("announced") or d["record_date"] < today.isoformat():
                continue
            key = f"{secid}:{d['record_date']}"
            seen.setdefault(key, today.isoformat())
            d["announced"] = seen[key]
            d["announced_by"] = "first_seen"
    old = (today - timedelta(days=30)).isoformat()
    state["first_seen"] = {k: v for k, v in seen.items() if k.split(":", 1)[1] >= old}
    if not trading:
        # В выходные только запоминаем, что увидели на сайте: сигналов нет
        db.set_state(STATE_KEY, state)
        return result

    # 1) Продажи и проверка открытых позиций
    import trades  # здесь: trades тянет learning и биржу
    for key, p in positions.items():
        if p.get("sold"):
            continue
        entry = trades.entry_state(p.get("idea_id"))
        if entry == "declined":
            # «Не покупал» нажал сам пользователь — продавать нечего, сообщений не шлём
            _close_signal_position(p, state)
            continue
        # Отчёт ВТБ уже без бумаги — «ПРОДАТЬ» не нужен (аудит/баг PHOR 11.12)
        if not _still_held(p):
            _close_signal_position(p, state)
            continue
        items = dividends.get(p["secid"])
        if items is not None and not p.get("warned"):
            same = [d for d in items if d["record_date"] == p["record_date"]]
            if not same:
                # Дату реестра сдвинули или дивиденд отменили. Если на сайте есть новая будущая выплата —
                # переносим день продажи на её последний день с дивидендом (консилиум 12.11 №4):
                # продажа по старой дате при сдвиге раньше пришлась бы после гэпа
                # Сдвиг — только близкая дата (±45 дней); дальняя — это уже следующая выплата, а эту отменили
                old = date.fromisoformat(p["record_date"])
                moved = sorted((d for d in items if d["record_date"] > p["buy_day"]
                                and abs((date.fromisoformat(d["record_date"]) - old).days) <= MOVE_MAX_DAYS
                                and mh._last_cum_day(d["record_date"]) >= today.isoformat()),
                               key=lambda d: d["record_date"])
                if moved:
                    new_sell = mh._last_cum_day(moved[0]["record_date"])
                    if send_telegram_text(
                        f"⚠️ {p['name']}: дату дивиденда сдвинули на {_fmt(moved[0]['record_date'])}. "
                        f"Новый день продажи — {_fmt(new_sell)} до закрытия."
                    ):
                        p["record_date"], p["sell_day"] = moved[0]["record_date"], new_sell
                        result["warnings"] += 1
                        db.set_state(STATE_KEY, state)
                elif send_telegram_text(
                    f"⚠️ {p['name']}: дивиденд {_fmt(p['record_date'])} на сайте больше не показан "
                    "(сдвинут или отменён). Безопаснее продать сегодня."
                ):
                    # Не ушло — повторим на следующем запуске (консилиум 12.11 №4).
                    # Если ушло — считаем позицию закрытой, чтобы в старый sell_day не пришло повторное «ПРОДАТЬ перед отсечкой».
                    p["warned"] = True
                    result["warnings"] += 1
                    _close_signal_position(p, state)
                    continue
        if p["sell_day"] == today.isoformat() or p["sell_day"] < today.isoformat():
            late = p["sell_day"] < today.isoformat()
            maybe = entry in ("assumed", "not_seen", "unclear")   # портфель покупку не подтвердил
            text = _sell_text(p, maybe=maybe) if not late else (
                f"🔔 Продайте {p['name']}: день продажи был {_fmt(p['sell_day'])}, сигнал не дошёл"
                + (" (если покупали по сигналу)." if maybe else ".")
            )
            # sold — сигнал продажи отправлен; сделку закрываем предположением (assume_exit), правду даст портфель
            if send_telegram_text(text):
                result["sells"] += 1
                _close_signal_position(p, state)

    # 2) Покупки на сегодня (только бумаги индекса)
    in_index = {s: v for s, v in dividends.items() if s in names}
    paused = pause_reason()
    if paused:
        if not state.get("pause_told"):
            why = (f"{paused} последние сделки подряд хуже индекса" if paused > 0 else
                   f"последние {-paused} сделок вместе хуже индекса больше чем на {abs(PAUSE_SUM_PCT):g}%")
            print(f"[div_rally] ралли на паузе: {why}. Новые покупки остановлены до разбора.")  # в Telegram не шлём
            state["pause_told"] = today.isoformat()
    else:
        state.pop("pause_told", None)
    try:
        import market_regime
        bear_regime = bool(market_regime.is_bear(today))
    except Exception:  # noqa: BLE001
        bear_regime = False
    import learning
    paused_logged: list[str] = state.setdefault("paused_logged", [])
    for c in buy_candidates(today, in_index):
        key = f"{c['secid']}:{c['record_date']}"
        # Одна открытая позиция на бумагу (если сайт сдвинул дату реестра — не открываем вторую)
        if key in positions or c["secid"] in {p["secid"] for p in positions.values() if not p.get("sold")}:
            continue
        name = names.get(c["secid"], c["secid"])
        price = _last_price(c["secid"])
        if paused or bear_regime:
            if key not in paused_logged and (c["secid"], SIGNAL) not in db.get_open_signal_keys():
                if paused:
                    action = "🟢 КУПИТЬ (дивидендное ралли, пауза)"
                    why_text = "Сигнал на паузе рубильника — тихая проверка."
                    if bear_regime:
                        why_text += " Медвежий режим рынка — тихая проверка без покупок."
                else:
                    action = "🟢 КУПИТЬ (дивидендное ралли, медведь)"
                    why_text = "Медвежий режим рынка — тихая проверка без покупок."
                db.save_idea(
                    c["secid"],
                    action,
                    f"до {_fmt(c['sell_day'])}, продать до закрытия",
                    f"обогнать MCFTR; дивиденд {c['amount']:g} ₽, реестр {_fmt(c['record_date'])}",
                    f"Дивиденд {_announced_txt(c)}. {why_text}",
                    source_type="shadow_hypothesis",
                    entry_price=price,
                    name=name,
                    sec_type="stock",
                    secid=c["secid"],
                    **learning.calendar_journal(c["secid"], SIGNAL, price, HOLD_DAYS),
                )
                paused_logged.append(key)
                state["paused_logged"] = paused_logged[-200:]
            continue
        if not signal_guard.allow([c]):
            continue
        idea_id = db.save_idea(
            c["secid"],
            "🟢 КУПИТЬ (дивидендное ралли)",
            f"до {_fmt(c['sell_day'])}, продать до закрытия",
            f"обогнать MCFTR; дивиденд {c['amount']:g} ₽, реестр {_fmt(c['record_date'])}",
            f"Дивиденд {_announced_txt(c)}. Перед отсечкой бумаги обычно растут сильнее индекса "
            "(история 2019–2026: +1,6% к индексу за сделку после комиссии, до налога 13%; 2014–2018 — не подтвердилось). "
            "Продать в последний день с дивидендом, до гэпа.\n" + "\n".join(_safety(c["secid"], price)),
            source_type="market_idea",
            entry_price=price,
            name=name,
            sec_type="stock",
            secid=c["secid"],
            **learning.calendar_journal(c["secid"], SIGNAL, price, HOLD_DAYS),
        )
        positions[key] = {"secid": c["secid"], "name": name, "record_date": c["record_date"],
                          "buy_day": today.isoformat(), "sell_day": c["sell_day"], "idea_id": idea_id}
        db.set_state(STATE_KEY, state)  # до отправки: перезапуск не создаст вторую идею
        trades.assume_from_signal(idea_id, price)  # сделка-предположение: вбивать ничего не нужно
        # Не ушло в Telegram — карточку отправит обычная сводка агента
        if send_telegram_text(_buy_text(c, name, price)):
            db.mark_ideas_tg_sent([idea_id])
        result["buys"] += 1

    # 2б) Тихая проверка: шорт на 5 дней после отсечки с крупным дивидендом (в журнал, без Telegram)
    try:
        result["gap_shorts"] = _log_gap_shorts(today, in_index, names, state)
    except Exception as exc:  # noqa: BLE001  тихая проверка не должна мешать ралли
        print(f"[div_rally] тихий шорт после отсечки: {exc}")

    # 3) Последний запуск дня (15:05 МСК) со сбоями: покупку сегодня можно было пропустить — говорим об этом
    now = datetime.now(mh.MOSCOW_TZ)
    if result["errors"] and now.date() == today and now.hour >= 14 and state.get("error_told") != today.isoformat():
        print("[div_rally] сегодня не удалось проверить " + ", ".join(result["errors"][:5])
              + ". Сигнал покупки на сегодня мог потеряться.")  # в Telegram не шлём
        state["error_told"] = today.isoformat()

    # Старые закрытые позиции дольше 60 дней не храним
    cutoff = (today - timedelta(days=60)).isoformat()
    state["positions"] = {k: p for k, p in positions.items() if not (p.get("sold") and p["sell_day"] < cutoff)}
    state["last_run"] = {"at": datetime.now(mh.MOSCOW_TZ).isoformat(), "errors": result["errors"][:10]}
    db.set_state(STATE_KEY, state)
    print(f"[div_rally] {today}: покупок {result['buys']}, продаж {result['sells']}, ошибок {len(result['errors'])}, "
          f"по вчерашней таблице {len(result.get('stale', []))}")
    return result


GAP_SHORT_SIGNAL = "div_gap_short"
GAP_SHORT_MIN_YIELD = 0.05


def _log_gap_shorts(today: date, dividends: dict[str, list[dict[str, Any]]], names: dict[str, str],
                    state: dict[str, Any]) -> int:
    """Сегодня первый день без дивиденда, дивиденд ≥5% цены → тихая гипотеза «шорт на 5 дней».
    Доля считается к цене до гэпа: сегодняшняя цена + дивиденд."""
    import learning
    done: list[str] = state.setdefault("gap_shorts", [])
    yesterday = previous_trading_day(today).isoformat()
    saved = 0
    for secid, items in dividends.items():
        for d in items:
            key = f"{secid}:{d['record_date']}"
            if key in done or mh._last_cum_day(d["record_date"]) != yesterday:
                continue
            # Днём свеча сегодняшнего дня ещё не закрыта: последняя свеча — вчерашняя, до гэпа
            try:
                bars = mh.get_series(secid, "share", (today - timedelta(days=14)).isoformat())
            except Exception:  # noqa: BLE001
                bars = []
            if not bars:
                continue
            last = bars[-1]
            if last["trade_date"] == yesterday:
                before_gap = last["close"]
            elif last["trade_date"] == today.isoformat():
                before_gap = last["close"] + d["amount"]
            else:
                continue
            if not before_gap or d["amount"] / before_gap < GAP_SHORT_MIN_YIELD:
                continue
            # Цена входа здесь — для карточки; журнал считает вход по закрытию сегодняшнего дня
            price = round(before_gap - d["amount"], 4)
            idea = {
                "ticker_or_isin": secid, "secid": secid, "name": names.get(secid, secid), "sec_type": "stock",
                "action": "🔴 ШОРТ (после отсечки, тихо)", "horizon": "5 торговых дней", "horizon_days": 5,
                "target": "отстать от MCFTR", "entry_price": price, "signal_type": GAP_SHORT_SIGNAL,
                "reason": f"Первый день без дивиденда {d['amount']:g} ₽ (реестр {_fmt(d['record_date'])}). "
                          "Тихая проверка: после крупной отсечки акции обычно отстают от рынка неделю.",
            }
            if learning.save_idea(idea, "shadow_hypothesis"):
                saved += 1
                done.append(key)
    state["gap_shorts"] = done[-200:]
    return saved


def upcoming(today: date | None = None, days: int = 45) -> list[dict[str, Any]]:
    """Ближайшие сигналы покупки (для ручной проверки): бумага, день покупки, день продажи."""
    today = today or datetime.now(mh.MOSCOW_TZ).date()
    names = {r["secid"]: r.get("name") for r in get_index_constituents("IMOEX") if r.get("secid")}
    out = []
    for secid in sorted(names):
        items = fetch_dividends(secid) or []
        time.sleep(0.3)
        for d in items:
            cum = date.fromisoformat(mh._last_cum_day(d["record_date"]))
            if cum <= today:
                continue
            buy = cum
            for _ in range(HOLD_DAYS):
                buy = previous_trading_day(buy)
            if (buy - today).days <= days:
                out.append({"secid": secid, "buy_day": buy.isoformat(), "sell_day": cum.isoformat(),
                            "announced": d["announced"] or "n/a (на сайте без даты)", "amount": d["amount"]})
    return sorted(out, key=lambda x: x["buy_day"])


if __name__ == "__main__":
    for row in upcoming():
        print(row)
