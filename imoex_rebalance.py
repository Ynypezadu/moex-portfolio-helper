"""Пересмотр состава индекса Мосбиржи вживую: сигналы «купить включаемую» и «шорт исключаемой».

Основание — проверка на истории docs/results/imoex-rebalance-results.md (research/imoex_rebalance_probe.py):
- ВКЛЮЧЕНИЕ: покупка на закрытии последнего дня окна публикации новых баз (по календарю Мосбиржи),
  продажа на закрытии последнего дня ДО вступления (E−1, когда индексные фонды докупают).
  2019–2023 +3,9%, 2024–2026 +3,0% к MCFTR за сделку после издержек, 77–82% сделок в плюс, но t 2,57
  ниже нашей планки 2,8 — НЕ подтверждено. Пользователь 09.11.2026 решил торговать малой суммой.
- ИСКЛЮЧЕНИЕ: шорт с того же дня, откуп на закрытии 5-го торгового дня после вступления (E+5).
  На истории исключённые отстают от индекса от решения до вступления (−2,8%) и ещё 1–2% после.
  Срок: на событиях до 2024 года E+10 чуть лучше E+5 (−1,9% против −1,2% после вступления),
  но выбран E+5: короче шорт (плата ~0,2 ₽/день на 1000 ₽) и декабрьский пересмотр не тянется
  через новогодние каникулы. Событий мало (14–17 в периоде) — эксперимент, малой суммой.

Как узнаём состав: Мосбиржа объявляет пересмотр в конце месяца перед окном публикации (29.11.2024,
28.02.2025, 27.02.2026), в ленте ISS этих сообщений нет. Берём новость Интерфакса («Мосбиржа включит в
базу расчета индексов…»), Flash выписывает изменения ИМЕННО индекса МосБиржи (не голубых фишек, не листа
ожидания), результат сверяется с текущим составом IMOEX: исключаемая должна быть в индексе,
включаемая — торговаться на TQBR и не быть в индексе.

Каждая сделка пишется в журнал прогнозов (imoex_inclusion / imoex_exclusion_short), оценка против MCFTR.
"""
from __future__ import annotations

import html
import re
from datetime import date, datetime, timedelta
from typing import Any

import httpx

import db
import signal_guard
import market_history as mh
import calendar_utils as cu
from div_rally import is_trading_day, previous_trading_day, trading_days_after
from moex_client import get_index_constituents
from tg_notifier import send_telegram_text

INC_SIGNAL = "imoex_inclusion"
EXC_SIGNAL = "imoex_exclusion_short"
STATE_KEY = "imoex_rebalance"
COVER_AFTER = 5          # откуп шорта: 5-й торговый день после вступления
WATCH_DAYS = 40          # искать объявление за столько дней до вступления
UNKNOWN = "?"            # _dividend_in_short: не удалось проверить
EVENING_HOUR = 18        # с 18:00 МСК вход не шлём: «сегодня до закрытия» уже не успеть
UA = {"User-Agent": "Mozilla/5.0 (Autemn personal agent)"}
_MONTHS = {"января": 1, "февраля": 2, "марта": 3, "апреля": 4, "мая": 5, "июня": 6, "июля": 7, "августа": 8,
           "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12}
TITLE_RE = re.compile(r"баз\w*\s+расч[её]та.*индекс|индекс\w*.*баз\w*\s+расч[её]та", re.I)


# ---------------------------------------------------------------- календарь
def next_trading_day(day: date) -> date:
    return cu.next_trading_day(day, is_trading_day)


def _third_friday(year: int, month: int) -> date:
    d = date(year, month, 15)
    return d + timedelta(days=(4 - d.weekday()) % 7)


def parse_calendar(page: str) -> list[tuple[date, date]]:
    """Календарь moex.com/ru/factsheet/rebalance: [(последний день окна публикации, вступление)]."""
    text = html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", page)))
    # На странице несколько календарей; нужен первый — индексов акций (дальше идут облигации)
    start = text.lower().find("календарь ребалансировок индексов акций")
    if start < 0:
        return []
    end = text.lower().find("календарь ребалансировок", start + 10)
    text = text[start:end if end > 0 else None]
    out = []
    pat = r"(\d{1,2})\s*[-–]\s*(\d{1,2})\s+([а-я]+)\s+(\d{4})\s*г\.?\s+(\d{1,2})\s+([а-я]+)\s+(\d{4})"
    for _d1, d2, m1, y1, e, m2, y2 in re.findall(pat, text):
        if m1 in _MONTHS and m2 in _MONTHS:
            wend, eff = date(int(y1), _MONTHS[m1], int(d2)), date(int(y2), _MONTHS[m2], int(e))
            if eff.month in (3, 6, 9, 12) and 7 <= (eff - wend).days <= 25:
                out.append((wend, eff))
    return out


def review_for(today: date, calendar: list[tuple[date, date]] | None = None) -> dict[str, str]:
    """Ближайший плановый пересмотр, у которого ещё не прошёл откуп шорта: E — вступление,
    D — день покупки (последний торговый день окна публикации), sell — E−1, cover — E+5."""
    cands: list[tuple[date, date]] = list(calendar or [])
    for y in (today.year, today.year + 1):
        for m in (3, 6, 9, 12):
            e = _third_friday(y, m)
            # Запасная дата — только если на этот месяц в календаре нет никакой записи (консилиум 12.11 №6):
            # иначе при вступлении не в третью пятницу у квартала были бы две даты
            if not any((c[1].year, c[1].month) == (y, m) for c in cands):
                cands.append((e - timedelta(days=14), e))  # по календарю окно кончается за 2 недели
    for wend, e in sorted(cands, key=lambda c: c[1]):
        cover = e
        for _ in range(COVER_AFTER):
            cover = next_trading_day(cover)
        if cover < today:
            continue
        d = wend if is_trading_day(wend) else previous_trading_day(wend)
        return {"E": e.isoformat(), "D": d.isoformat(), "sell": previous_trading_day(e).isoformat(),
                "cover": cover.isoformat()}
    raise RuntimeError("нет пересмотра в календаре")


def fetch_calendar() -> list[tuple[date, date]]:
    try:
        r = httpx.get("https://www.moex.com/ru/factsheet/rebalance", headers=UA, timeout=30, follow_redirects=True)
        cal = parse_calendar(r.text)
        if cal:
            db.set_state("imoex_rebalance:calendar", [[a.isoformat(), b.isoformat()] for a, b in cal])
            return cal
        print("[imoex_rebalance] календарь Мосбиржи: пустой ответ — берём сохранённый")
    except Exception as exc:  # noqa: BLE001  есть запасное правило: третья пятница
        print(f"[imoex_rebalance] календарь Мосбиржи: {exc}")
    # сбой или пусто — последний удачный календарь из agent_state
    try:
        return [(date.fromisoformat(a), date.fromisoformat(b)) for a, b in (db.get_state("imoex_rebalance:calendar") or [])]
    except Exception as exc:  # noqa: BLE001
        print(f"[imoex_rebalance] сохранённый календарь не прочитан: {exc}")
        return []


# ---------------------------------------------------------------- объявление
def moex_articles(client: httpx.Client) -> list[dict[str, str]]:
    """Лента Мосбиржи «Индексы» (RSS, ~5 недель): «Об изменении баз расчета индексов акций» (объявление)
    и «Новые базы расчета индексов Московской биржи» (в конце окна публикации)."""
    page = client.get("https://www.moex.com/export/news.aspx?cat=108").text
    out = []
    for it in re.findall(r"<item>(.*?)</item>", page, re.S):
        m = re.search(r"<title>(.*?)</title>", it, re.S)
        title = html.unescape(re.sub(r"<!\[CDATA\[|\]\]>", "", m[1] if m else "")).strip()
        link = re.search(r"/n(\d+)", it)
        # Основной пересмотр: «Об изменении баз расчета индексов акций», «Новые базы расчета индексов Московской биржи»
        if link and _relevant(title) and re.search(r"индексов\s+(акций|Московской биржи)", title, re.I):
            out.append({"id": f"moex:{link[1]}", "title": title, "url": f"https://www.moex.com/n{link[1]}"})
    return out


def _relevant(title: str) -> bool:
    return bool(TITLE_RE.search(title)) and not re.search(r"облигац|значени\w+ индексов|кривой", title, re.I)


def interfax_articles(day: date, client: httpx.Client) -> list[dict[str, str]]:
    """Запасной источник: новости Интерфакса за день («Мосбиржа включит в базу расчета индексов…»)."""
    import news_archive as na
    page = client.get(f"https://www.interfax.ru/business/news/{day:%Y/%m/%d}/").text
    _status, items, _n, _err = na.parse_day(page)
    out = []
    for item_id, _hhmm, path, title in items:
        if _relevant(title) and re.search(r"мосбирж|московская биржа", title, re.I):
            url = na._article_url(path)
            if url:
                out.append({"id": f"ifx:{item_id}", "title": title, "url": url})
    return out


def article_text(a: dict[str, str], client: httpx.Client) -> str:
    if a["id"].startswith("moex:"):
        nid = a["id"].split(":", 1)[1]
        rows = client.get(f"https://iss.moex.com/iss/sitenews/{nid}.json", params={"iss.meta": "off"}).json()["content"]["data"]
        if not rows:
            return ""
        body = re.sub(r"<(?:/p|br|/li|/tr)[^>]*>", "\n", rows[0][3])
        body = html.unescape(re.sub(r"[ \t\r]+", " ", re.sub(r"<[^>]+>", " ", body)))
        return (rows[0][1] + "\n" + re.sub(r"\n\s*\n+", "\n", body))[:6000]
    import news_archive as na
    art = na.parse_article(client.get(a["url"]).text) or {}
    return "\n".join(x for x in (art.get("title"), art.get("lead"), art.get("body")) if x)[:6000]


_SYSTEM = (
    "Ты разбираешь новость о пересмотре баз расчёта индексов Московской биржи. Нужны изменения ТОЛЬКО "
    "основного индекса МосБиржи (IMOEX, он же «индексы МосБиржи и РТС»). НЕ бери индекс голубых фишек, "
    "индекс средней и малой капитализации, широкого рынка, отраслевые индексы и лист ожидания. "
    "Тикеры выбирай только из присланных списков. Ответ — JSON: "
    '{"imoex_review": true/false, "effective_date": "YYYY-MM-DD" или null, '
    '"include": ["SECID", ...], "exclude": ["SECID", ...]}. '
    "Если в новости нет изменений основного индекса — imoex_review false и пустые списки."
)


def build_user(text: str, members: dict[str, str], tqbr: dict[str, str]) -> str:
    """Запрос к нейросети; тем же текстом пользуется сравнение заданий (research/prompt_eval.py)."""
    candidates = {s: n for s, n in tqbr.items() if s not in members}
    return (f"НОВОСТЬ:\n{text}\n\nСЕЙЧАС В ИНДЕКСЕ (кандидаты на исключение):\n"
            + "\n".join(f"{s} — {n}" for s, n in sorted(members.items()))
            + "\n\nОСТАЛЬНЫЕ АКЦИИ TQBR (кандидаты на включение):\n"
            + "\n".join(f"{s} — {n}" for s, n in sorted(candidates.items())))


def fix_year(eff: date, anchor: date) -> date:
    """В новостях дата часто без года («с 20 марта») — Flash иногда ставит не тот год (этап 7, 13.11:
    «Лента» 27.02.2026 → 2025-03-20). Берём год, при котором дата ближе всего к ожидаемому пересмотру."""
    options = []
    for y in (anchor.year - 1, anchor.year, anchor.year + 1):
        try:
            options.append(eff.replace(year=y))
        except ValueError:  # 29 февраля
            pass
    return min(options, key=lambda d: abs((d - anchor).days)) if options else eff


def extract(text: str, members: dict[str, str], tqbr: dict[str, str]) -> dict[str, Any] | None:
    from agent_brain import MODEL_FLASH, _call_llm_json
    candidates = {s: n for s, n in tqbr.items() if s not in members}
    res = _call_llm_json(_SYSTEM, build_user(text, members, tqbr), MODEL_FLASH, temperature=0.0)
    if not isinstance(res, dict):
        return None
    inc = [s for s in res.get("include") or [] if isinstance(s, str) and s in candidates]
    exc = [s for s in res.get("exclude") or [] if isinstance(s, str) and s in members]
    dropped = [s for s in (res.get("include") or []) + (res.get("exclude") or []) if s not in inc + exc]
    return {"imoex_review": res.get("imoex_review") is True, "effective_date": res.get("effective_date"),
            "include": inc, "exclude": exc, "dropped": dropped}


def tqbr_shares() -> dict[str, str]:
    r = httpx.get("https://iss.moex.com/iss/engines/stock/markets/shares/boards/TQBR/securities.json",
                  params={"iss.meta": "off", "iss.only": "securities", "securities.columns": "SECID,SHORTNAME"},
                  timeout=30).json()["securities"]
    return {s: n for s, n in r["data"]}


# ---------------------------------------------------------------- тексты
def _note(text: str) -> bool:
    """Справочное «ℹ️» — в Telegram не шлём (аудит 13.11): только в журнал; считается «сказано»."""
    print(f"[imoex_rebalance] {text}")
    return True


def _fmt(day: str) -> str:
    return date.fromisoformat(day).strftime("%d.%m.%Y")


def _names(secids: list[str], names: dict[str, str]) -> str:
    return ", ".join(f"{names.get(s, s)} ({s})" for s in secids) or "нет"


def _safety(secid: str, price: float | None, direction: int) -> str:
    """Штук на 10 тыс. ₽ и стоп-заявка: −5% для покупки, +5% для шорта (trades.safety_lines)."""
    if not price:
        return ("🛡 Поставьте стоп-заявку в ВТБ на 5% " + ("ниже" if direction > 0 else "выше")
                + " цены " + ("покупки." if direction > 0 else "продажи в шорт."))
    import trades  # здесь: trades тянет learning и биржу
    return "\n".join(trades.safety_lines(price, direction, "stock", secid=secid))


def _buy_text(secid: str, name: str, rv: dict[str, str], price: float | None = None) -> str:
    return (f"📈 КУПИТЬ {name} ({secid}) сегодня до закрытия\n"
            f"Продать {_fmt(rv['sell'])} до закрытия: {name} входит в индекс Мосбиржи, фонды докупают её перед этим.\n"
            f"{_safety(secid, price, 1)}\n"
            "Эксперимент, малая сумма. Не купили — «Не покупал» на сайте.")


def _short_text(secid: str, name: str, rv: dict[str, str], price: float | None = None) -> str:
    return (f"📉 ШОРТ {name} ({secid}) сегодня до закрытия\n"
            f"Откупить {_fmt(rv['cover'])} до закрытия: бумагу исключают из индекса Мосбиржи.\n"
            "Шорт — вы продаёте бумагу, которой не владеете (убыток при росте цены не ограничен). "
            "Если ВТБ не даёт — пропустите.\n"
            f"{_safety(secid, price, -1)}\n"
            "Открыли шорт — нажмите «Принял» на сайте.")


def _exit_caveat(typ: str, entry: str | None) -> str:
    """Оговорка в сигнале выхода, пока портфель вход не подтвердил: не пугаем сделкой, которой может не быть.
    Шорт без нажатия «Принял» (entry None) — тоже с оговоркой: сам он не открывается."""
    unsure = entry in ("assumed", "not_seen", "unclear")
    if typ == "exc":
        return "\n(Если открывали шорт.)" if unsure or entry is None else ""
    return "\n(Если покупали по сигналу.)" if unsure else ""


def _last_price(secid: str) -> float | None:
    try:
        bars = mh.get_series(secid, "share", (date.today() - timedelta(days=14)).isoformat())
        return bars[-1]["close"] if bars else None
    except Exception:  # noqa: BLE001
        return None


def evening_last_try(now: datetime, today: date) -> bool:
    """Последний запуск, когда ещё шлём вход (15:05 МСК): после него до вечера входов нет."""
    return now.date() != today or now.hour >= 15


def _dividend_in_short(secid: str, start: date, cover: date) -> str | None:
    """Последний день с дивидендом попадает в срок шорта [вход, откуп): шортист заплатит дивиденд.
    Возвращает причину текстом; UNKNOWN — сайт дивидендов не открылся (попробуем на следующем запуске)."""
    from div_rally import fetch_dividends  # здесь: dohod.ru нужен только шорту
    items = fetch_dividends(secid)
    if items is None:
        return UNKNOWN
    for d in items:
        try:
            cum = date.fromisoformat(mh._last_cum_day(d["record_date"]))
        except (KeyError, TypeError, ValueError):
            continue
        if start <= cum < cover:
            amount = f" {d['amount']:g} ₽" if isinstance(d.get("amount"), (int, float)) else ""
            return f"последний день с дивидендом{amount} — {_fmt(cum.isoformat())}, внутри срока шорта"
    return None


def _use_article(a: dict[str, str], rec: dict[str, Any], E: date, members: dict[str, str], tqbr: dict[str, str],
                 client: httpx.Client, today: date, result: dict[str, Any]) -> int:
    """Разбирает одну новость; 1 — в ней изменения основного индекса для этого пересмотра."""
    text = article_text(a, client)
    got = extract(text, members, tqbr)
    if got is None:
        result["errors"].append(f"Flash не разобрал {a['url']}")  # попробуем на следующем запуске
        return 0
    try:
        eff = date.fromisoformat(got["effective_date"]) if got.get("effective_date") else None
    except (TypeError, ValueError):
        eff = None
    if eff and str(eff.year) not in text:  # год в тексте не назван — его придумала модель; названный год не трогаем
        eff = fix_year(eff, E)
    # Новость о другом пересмотре (прошлом) не берём
    if not got["imoex_review"] or (eff and abs((eff - E).days) > 7):
        rec["articles"][a["id"]] = {"url": a["url"], "title": a["title"], "used": False}
        return 0
    # Без даты вступления торговый сигнал не даём: просим проверить руками (консилиум 12.11 №8)
    if eff is None:
        # Запоминаем новость, только если сообщение ушло (или слать нечего) — иначе повторим на следующем запуске
        if not (got["include"] or got["exclude"]) or _note(
                f"ℹ️ Индекс Мосбиржи: нашёл новость о составе без даты вступления — проверьте вручную: {a['url']}"):
            rec["articles"][a["id"]] = {"url": a["url"], "title": a["title"], "used": False, "no_date": True}
        return 0
    rec["articles"][a["id"]] = {"url": a["url"], "title": a["title"], "used": True,
                                "dropped": got["dropped"], "seen": today.isoformat()}
    names = rec["names"]
    for key, src in (("include", tqbr), ("exclude", members)):
        for s in got[key]:
            if s not in rec[key]:
                rec[key].append(s)
                names[s] = src.get(s, s)
    return 1


# ---------------------------------------------------------------- ежедневный запуск
def run(today: date | None = None) -> dict[str, Any]:
    """Будни 10:05 и 15:05 МСК (как ралли) плюс 19:05 для вечерних объявлений. Повтор ничего не дублирует."""
    today = today or datetime.now(mh.MOSCOW_TZ).date()
    state = db.get_state(STATE_KEY) or {}
    result: dict[str, Any] = {"found": 0, "buys": 0, "shorts": 0, "closes": 0, "errors": []}
    rv = review_for(today, fetch_calendar())
    E, D = date.fromisoformat(rv["E"]), date.fromisoformat(rv["D"])
    rec: dict[str, Any] = state.setdefault("reviews", {}).setdefault(rv["E"], {**rv, "include": [], "exclude": [],
                                                                         "articles": {}, "positions": {}})
    rec.update(rv)
    names: dict[str, str] = rec.setdefault("names", {})

    # 1) Ищем объявление: от E−40 дней до последнего дня, когда ещё можно купить (E−3 торговых дня)
    last_buy = previous_trading_day(previous_trading_day(previous_trading_day(E)))
    if (E - timedelta(days=WATCH_DAYS)) <= today <= last_buy:
        try:
            members = {r["secid"]: r.get("name") or r["secid"] for r in get_index_constituents("IMOEX") if r.get("secid")}
            tqbr = None
            with httpx.Client(headers=UA, timeout=30, follow_redirects=True) as client:
                found: list[dict[str, str]] = []
                for src in [lambda: moex_articles(client)] + [
                        (lambda b=b: interfax_articles(today - timedelta(days=b), client)) for b in range(3)]:
                    try:
                        found += src()
                    except Exception as exc:  # noqa: BLE001  один источник упал — второй работает
                        result["errors"].append(f"лента: {exc}")
                for a in found:
                    if a["id"] not in rec["articles"]:
                        tqbr = tqbr or tqbr_shares()
                        try:
                            result["found"] += _use_article(a, rec, E, members, tqbr, client, today, result)
                        except Exception as exc:  # noqa: BLE001  одна новость не мешает другим
                            result["errors"].append(f"{a['url']}: {exc}")
        except Exception as exc:  # noqa: BLE001
            result["errors"].append(f"поиск объявления: {exc}")
        db.set_state(STATE_KEY, state)
        if result["found"] and not rec.get("told"):
            buy_day = max(D, today)
            if buy_day == today and datetime.now(mh.MOSCOW_TZ).date() == today \
                    and datetime.now(mh.MOSCOW_TZ).hour >= EVENING_HOUR:
                buy_day = next_trading_day(today)
            when = (f"Сигналы «купить / шорт» пришлю {_fmt(buy_day.isoformat())} — так правило проверялось на истории."
                    if buy_day <= last_buy else
                    "Входить уже поздно — до вступления меньше 3 торговых дней, сигналов не будет.")
            if _note(
                f"ℹ️ Мосбиржа объявила новый состав индекса (вступает {_fmt(rv['E'])}).\n"
                f"Войдут: {_names(rec['include'], names)}\nВыйдут: {_names(rec['exclude'], names)}\n" + when
            ):
                rec["told"] = today.isoformat()

    trading = is_trading_day(today)
    positions: dict[str, dict[str, Any]] = rec["positions"]
    now = datetime.now(mh.MOSCOW_TZ)
    # Вечерний запуск (19:05) — основная сессия уже закрыта: вход переносим на следующий торговый день
    # (если он ещё не позже E−3), правило проверялось по цене закрытия (консилиум 12.11 №5)
    evening = now.date() == today and now.hour >= EVENING_HOUR

    # 2) Вход: в день D (или позже, если объявление нашли поздно, но не позже E−3)
    if trading and D <= today <= last_buy and not evening:
        for typ, secids in (("inc", rec["include"]), ("exc", rec["exclude"])):
            for s in secids:
                key = f"{typ}:{s}"
                if key in positions:
                    continue
                inc = typ == "inc"
                exit_day = rv["sell"] if inc else rv["cover"]
                if not inc:
                    # Дивидендная отсечка в сроке шорта: дивиденд спишут с шортиста — шорт не предлагаем
                    # (консилиум 12.11 №3)
                    cut = _dividend_in_short(s, today, date.fromisoformat(exit_day))
                    if cut == UNKNOWN:
                        result["errors"].append(f"dohod.ru {s}: шорт отложен до следующего запуска")
                        # Последний день входа, а сайт так и не открылся — говорим один раз, что шорта не будет
                        if today == last_buy and evening_last_try(now, today) and _note(
                            f"ℹ️ Индекс Мосбиржи: шорт {names.get(s, s)} ({s}) пропускаю — не смог проверить "
                            "дивиденды на dohod.ru (вдруг отсечка в сроке шорта)."
                        ):
                            positions[key] = {"secid": s, "name": names.get(s, s), "type": typ,
                                              "entry": today.isoformat(), "exit": exit_day,
                                              "skipped": "no_dividend_check", "closed": True}
                            db.set_state(STATE_KEY, state)
                        continue
                    if cut:
                        if _note(
                            f"ℹ️ Индекс Мосбиржи: {names.get(s, s)} ({s}) исключают из индекса, но шорт не предлагаю — "
                            f"{cut}, дивиденд спишут с продавца в шорт."
                        ):
                            positions[key] = {"secid": s, "name": names.get(s, s), "type": typ, "entry": today.isoformat(),
                                              "exit": exit_day, "skipped": "dividend", "closed": True}
                            db.set_state(STATE_KEY, state)
                        continue
                price = _last_price(s)
                sig = INC_SIGNAL if inc else EXC_SIGNAL
                import learning
                br = learning.breaker_status(sig)
                horizon = trading_days_after(today, date.fromisoformat(exit_day))
                reason_text = (
                    (f"Акцию включают в индекс Мосбиржи с {_fmt(rv['E'])}: индексные фонды докупают её перед "
                     "вступлением (история 2019–2026: +3…4% к индексу, но событий мало). "
                     if inc else
                     f"Акцию исключают из индекса Мосбиржи с {_fmt(rv['E'])}: фонды продают, на истории такие "
                     "бумаги отставали от индекса на 3–4% до 5-го дня после выхода. Эксперимент. ")
                    + _safety(s, price, 1 if inc else -1).replace("\n", " ")
                )
                if br["paused"]:
                    idea_id = db.save_idea(
                        s,
                        "🟢 КУПИТЬ (включение в индекс)" if inc else "🔴 ШОРТ (исключение из индекса)",
                        f"до {_fmt(exit_day)}, " + ("продать до закрытия" if inc else "откупить до закрытия"),
                        "обогнать MCFTR" if inc else "отстать от MCFTR",
                        reason_text + " [пауза рубильника: тихая проверка]",
                        source_type="shadow_hypothesis", entry_price=price, name=names.get(s, s), sec_type="stock", secid=s,
                        **learning.calendar_journal(s, sig, price, horizon),
                    )
                    positions[key] = {"secid": s, "name": names.get(s, s), "type": typ, "entry": today.isoformat(),
                                      "exit": exit_day, "idea_id": idea_id, "skipped": "paused", "closed": True}
                    db.set_state(STATE_KEY, state)
                    continue
                if not signal_guard.allow([{"secid": s}], 1 if inc else -1):
                    continue
                idea_id = db.save_idea(
                    s,
                    "🟢 КУПИТЬ (включение в индекс)" if inc else "🔴 ШОРТ (исключение из индекса)",
                    f"до {_fmt(exit_day)}, " + ("продать до закрытия" if inc else "откупить до закрытия"),
                    "обогнать MCFTR" if inc else "отстать от MCFTR",
                    reason_text,
                    source_type="market_idea", entry_price=price, name=names.get(s, s), sec_type="stock", secid=s,
                    **learning.calendar_journal(s, sig, price, horizon),
                )
                positions[key] = {"secid": s, "name": names.get(s, s), "type": typ, "entry": today.isoformat(),
                                  "exit": exit_day, "idea_id": idea_id}
                db.set_state(STATE_KEY, state)
                import trades  # здесь: trades тянет learning и биржу
                trades.assume_from_signal(idea_id, price)  # покупка — сделка-предположение; шорт — только по «Принял»
                text = _buy_text(s, names.get(s, s), rv, price) if inc else _short_text(s, names.get(s, s), rv, price)
                if send_telegram_text(text):
                    db.mark_ideas_tg_sent([idea_id])
                result["buys" if inc else "shorts"] += 1

    # 3) Выход — по позициям ВСЕХ пересмотров: если в день откупа сообщение не ушло, а назавтра текущим стал
    # следующий квартал, напоминание всё равно придёт (консилиум 12.11 №2)
    if trading:
        for p in [p for r in state["reviews"].values() for p in r.get("positions", {}).values()]:
            if p.get("closed") or p["exit"] > today.isoformat():
                continue
            late = p["exit"] < today.isoformat()
            import trades  # здесь: trades тянет learning и биржу
            entry = trades.entry_state(p.get("idea_id")) if p.get("idea_id") else "none"
            if entry == "declined":
                # «Не покупал» нажал сам пользователь — напоминать не о чем
                p["closed"] = True
                db.set_state(STATE_KEY, state)
                continue
            # Нет лонга / шорта в портфеле — сигнал выхода не шлём (как div_rally / PHOR 11.12)
            holdings = db.get_holdings()
            qty = float(holdings.get((p.get("secid") or "").upper()) or 0)
            still_open = qty > 0 if p["type"] == "inc" else qty < 0
            if not still_open:
                p["closed"] = True
                db.set_state(STATE_KEY, state)
                try:
                    trades.assume_exit(p.get("idea_id"))
                except Exception as exc:  # noqa: BLE001
                    print(f"[imoex_rebalance] выход по {p['secid']} не записан: {exc}")
                continue
            what = "ПРОДАТЬ" if p["type"] == "inc" else "ОТКУПИТЬ шорт"
            text = (f"🔔 Индекс Мосбиржи: {what} {p['name']} ({p['secid']}) сегодня до закрытия."
                    + ("" if p["type"] == "inc" and not late else
                       f"\nСрок сделки (сигнал от {_fmt(p['entry'])}) закончился.")
                    + ("\n(Напоминание: день выхода был " + _fmt(p["exit"]) + ", сигнал вовремя не ушёл.)" if late else "")
                    + _exit_caveat(p["type"], entry))
            if send_telegram_text(text):
                p["closed"] = True
                result["closes"] += 1
                db.set_state(STATE_KEY, state)   # сначала пометка: сбой ниже не пошлёт «продать» второй раз
                try:  # считаем, что вышел; портфель подтвердит или вернёт сделку
                    trades.assume_exit(p.get("idea_id"))
                except Exception as exc:  # noqa: BLE001  сбой записи не должен обрывать прогон
                    print(f"[imoex_rebalance] выход по {p['secid']} не записан: {exc}")

    # 4) Последний запуск дня D без объявления — предупреждаем один раз
    if trading and today == D and now.date() == today and now.hour >= 18 \
            and not rec["include"] and not rec["exclude"] and not rec.get("none_told"):
        if _note(
            f"ℹ️ Индекс Мосбиржи: сегодня последний день окна публикации нового состава (вступает {_fmt(rv['E'])}), "
            "но новость о включениях/исключениях я не нашёл. Возможно, состав не меняют. Сигналов не будет."
            + (f" Ошибки: {'; '.join(result['errors'][:3])}" if result["errors"] else "")
        ):
            rec["none_told"] = today.isoformat()

    # Старые пересмотры храним полгода, а с незакрытыми позициями — пока не закроются
    cutoff = (today - timedelta(days=180)).isoformat()
    state["reviews"] = {k: v for k, v in state["reviews"].items()
                        if k >= cutoff or any(not p.get("closed") for p in v.get("positions", {}).values())}
    state["last_run"] = {"at": now.isoformat(), "errors": result["errors"][:10]}
    db.set_state(STATE_KEY, state)
    print(f"[imoex_rebalance] {today}: пересмотр {rv['E']}, найдено {result['found']}, "
          f"покупок {result['buys']}, шортов {result['shorts']}, закрытий {result['closes']}, ошибок {len(result['errors'])}")
    return result


if __name__ == "__main__":
    print(review_for(date.today(), fetch_calendar()))
