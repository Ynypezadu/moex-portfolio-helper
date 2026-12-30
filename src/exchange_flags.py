"""Слежка за отметками биржи о дефолте у облигаций портфеля (решение пользователя 13.11).

Каждое утро свежая карточка бумаги ISS (поля HASDEFAULT — «Допущен дефолт», HASTECHNICALDEFAULT — «Допущен
технический дефолт») для каждой облигации портфеля; сравнение со вчерашним днём (состояние в agent_state):
  • отметка стоит, а бумагу видим впервые (в том числе первый запуск) — карточка только на сайте, без Telegram;
  • отметка ПОЯВИЛАСЬ (вчера не было) — карточка «не платит вовремя» (уходит в Telegram сразу, по правилам
    сообщений об облигациях, этап 0), эмитент — под строгий присмотр разведки (scout.watch_queue);
  • отметку сняли — карточки этой слежки по бумаге убираются, но только когда «0» подтверждён на 3 разных торговых
    днях подряд ПО КАЖДОМУ ПОЛЮ отдельно (защита от «мигания» данных ISS 15–16.11.2026: нули сразу у всех бумаг);
  • бумаги из «держу после дефолта» и с ценой ниже 25% — молчим, как везде.
Сбой запроса по бумаге — её прежнее состояние не трогаем (сомневаемся — не шумим).
Массовое исчезновение отметок (≥3 бумаг за проверку; не более 5 торговых дней подряд, дальше — как обычно) — день не засчитывается; массовое появление
(новые отметки у ≥3 РАЗНЫХ эмитентов среди не тихих бумаг; с 18.11) — состояние бумаг не продвигается, на сайте карточка «возможно, сбой», срочное в Telegram и слежка — если на следующем торговом дне отметки держатся. Возврат поля в течение 10 торговых дней после подтверждённого снятия —
продолжение старой истории (сайт, без Telegram). Переход «техдефолт → дефолт» — всегда срочно.
Состояние бумаги: {HASDEFAULT, HASTECHNICALDEFAULT (эффективные значения), seen, f: {поле: {last_set, zero_days,
last_zero, cleared}}}; старый формат без «f» читается как есть.
"""
from __future__ import annotations

import time
from typing import Any, Callable

import db

STATE_FLAGS = "exchange_flags"            # {isin: {"HASDEFAULT": "0"|"1", "HASTECHNICALDEFAULT": "0"|"1", "seen", "f": {...}}}
STATE_WATCH = "exchange_flags_watch"      # ISIN под строгим присмотром разведки (отметка появилась)
SIGNAL_SITE = "bond_exchange_flag"        # только сайт (tg_notifier.SITE_ONLY_SIGNALS)
MARK = "отметка биржи"                    # по этой фразе карточки слежки находятся при снятии отметки
MASS_MARK = "возможно, сбой данных биржи"  # текст массовой карточки — прячем именно её при разрешении массового появления
FIELDS = (("HASDEFAULT", "дефолт"), ("HASTECHNICALDEFAULT", "технический дефолт"))


def _price(p: dict[str, Any]) -> float | None:
    from moex_client import _clean_float
    for key in ("live_price", "report_price"):
        v = _clean_float(p.get(key))
        if v is not None and v > 0:
            return v
    return None


def _flags(card: dict[str, Any]) -> dict[str, str]:
    """'1' — отметка стоит; '0' — нет. Пустое или незнакомое значение — '?' (не знаем — ничего не делаем)."""
    out = {}
    for field, _ in FIELDS:
        v = str(card.get(field) if card.get(field) is not None else "").strip()
        out[field] = v if v in ("0", "1") else "?"
    return out


def _what(flags: dict[str, str]) -> str:
    return "дефолт" if flags.get("HASDEFAULT") == "1" else "технический дефолт"


_SITE_NOTE = {
    "first": f"{MARK} стояла уже при первой проверке",
    "returned": f"{MARK}: биржа вернула отметку после снятия",
    "mass": f"{MARK}: отметка появилась одновременно у нескольких бумаг — возможно, сбой данных биржи, проверяем",
}


def site_card(p: dict[str, Any], flags: dict[str, str], price: float | None, kind: str = "first") -> dict[str, Any]:
    if price is not None and price >= 90:
        market = f"цена {price:.1f}% — рынок неплатежа пока не ждёт".replace(".", ",")
    elif price is not None:
        market = f"цена {price:.1f}% номинала".replace(".", ",")
    else:
        market = "цены нет"
    reason = (f"Биржа отмечает {_what(flags)} по «{p.get('name') or p['isin']}» ({_SITE_NOTE[kind]}); "
              f"{market}. Что делать: не докупать, пока биржа не снимет отметку.")
    return {"ticker_or_isin": p["isin"], "isin": p["isin"], "secid": p.get("secid"), "sec_type": "bond",
            "name": p.get("name"), "action": "🔎 Отметка биржи о дефолте", "reason": reason,
            "entry_price": price, "signal_type": SIGNAL_SITE}


def urgent_card(p: dict[str, Any], flags: dict[str, str], price: float | None) -> dict[str, Any]:
    from plain_text import bond_default_todo
    from scout import ACTION_CRITICAL
    from tg_notifier import DEFAULT_MARK
    reason = (f"Новая {MARK}: {_what(flags)} по «{p.get('name') or p['isin']}» — эмитент {DEFAULT_MARK}. "
              f"{bond_default_todo(price)}")
    return {"ticker_or_isin": p["isin"], "isin": p["isin"], "secid": p.get("secid"), "sec_type": "bond",
            "name": p.get("name"), "action": ACTION_CRITICAL, "reason": reason, "entry_price": price,
            "signal_type": "issuer_news"}


def hide_cards(isin: str, marker: str = MARK) -> int:
    with db.get_conn() as conn:
        cur = conn.execute("UPDATE sent_ideas SET is_hidden = 1 WHERE UPPER(isin) = ? AND COALESCE(is_hidden, 0) = 0 "
                           "AND source_type = 'portfolio_alert' AND instr(reason, ?) > 0", (isin.upper(), marker))
        return cur.rowcount


FORGET_DAYS = 30  # бумаги нет в портфеле столько дней — забываем её отметки (пустой/неполный отчёт не стирает память)


def _already_urgent(isin: str, today: str | None = None, days: int = 7) -> bool:
    """Карточка «не платит вовремя» по бумаге уже была за неделю (разведка или эта слежка) — второй раз не шлём.
    Неделя считается от даты проверки, а не от стенных часов."""
    from datetime import date, timedelta
    from tg_notifier import DEFAULT_MARK
    base = date.fromisoformat(today) if today else date.today()
    since = (base - timedelta(days=days)).isoformat()
    with db.get_conn() as conn:
        return conn.execute("SELECT 1 FROM sent_ideas WHERE UPPER(isin) = ? AND created_at >= ? AND instr(reason, ?) > 0 "
                            "LIMIT 1", (isin.upper(), since, DEFAULT_MARK)).fetchone() is not None


CONFIRM_DAYS = 3      # «0» на стольких РАЗНЫХ торговых днях подряд — снятие подтверждено
RETURN_DAYS = 10      # возврат в течение стольких торговых дней после снятия — продолжение старой истории
MASS_N = 3            # массовый сбой: столько бумаг за одну проверку
MASS_ZERO_MAX_DAYS = 5  # «массовое исчезновение» не засчитывается не более стольких торговых дней подряд (дальше — как обычный день)
STATE_MASS = "exchange_flags_mass"  # {"zero_streak": N, "zero_last": дата}: сколько торговых дней подряд день признавали массовым


def _trading_days_between(a: str, b: str) -> int:
    """Торговых дней в (a, b]."""
    from datetime import date, timedelta
    from calendar_utils import is_trading_day
    d, end, n = date.fromisoformat(a), date.fromisoformat(b), 0
    while d < end:
        d += timedelta(days=1)
        n += is_trading_day(d)
    return n


def _emitter_key(card: dict[str, Any], isin: str) -> str:
    """Эмитент бумаги по карточке ISS; неизвестен — сама бумага (выпуск считается отдельным)."""
    e = str(card.get("EMITTER_ID") or "").strip()
    return f"e:{e}" if e else f"i:{isin}"


def _mass_zero_day(today: str, detected: bool, observed: bool, log: Callable[[str], None]) -> bool:
    """True — день надо считать массовым сбоем (нули не засчитываются). detected — нулей ≥ MASS_N; observed — в этот
    день биржа что-то внятно ответила по отмеченным бумагам (на «пустом» дне счётчик подряд идущих дней не сбрасываем).
    Не более MASS_ZERO_MAX_DAYS торговых дней подряд: настоящее массовое снятие биржей иначе не подтвердилось бы никогда.
    Повторная проверка в тот же день решения не меняет."""
    from datetime import date
    from calendar_utils import is_trading_day
    if not is_trading_day(date.fromisoformat(today)):
        return detected                      # выходной: нули и так не засчитываются, счётчик не двигаем
    st = db.get_state(STATE_MASS) or {}
    n = int(st.get("zero_streak") or 0)
    if not detected:
        if observed and n:
            db.set_state(STATE_MASS, {"zero_streak": 0, "zero_last": None})
        return False
    if st.get("zero_last") != today:
        n += 1
        db.set_state(STATE_MASS, {"zero_streak": n, "zero_last": today})
    if n > MASS_ZERO_MAX_DAYS:
        log(f"[exchange_flags] массовое исчезновение держится {n} торговых дней подряд — дальше считаем как обычно")
        return False
    return True


def _advance(old: dict[str, Any] | None, raw: dict[str, str], today: str, count_zero: bool) -> tuple[dict[str, Any], dict[str, Any]]:
    """Новое состояние бумаги и события по ПОЛЯМ. raw — сегодняшние '0'/'1' (без '?')."""
    from datetime import date
    from calendar_utils import is_trading_day
    trading = is_trading_day(date.fromisoformat(today))
    ev: dict[str, Any] = {"escalation": False, "new": [], "returned": []}
    rec: dict[str, Any] = {"seen": today, "f": {}}
    if old is None:
        for f, _ in FIELDS:
            rec[f] = raw[f]
            rec["f"][f] = {"last_set": today if raw[f] == "1" else None, "zero_days": 0, "last_zero": None, "cleared": None}
        return rec, ev
    before = {f: "1" if old.get(f) == "1" else "0" for f, _ in FIELDS}
    for f, _ in FIELDS:
        e = before[f]
        st = {"last_set": None, "zero_days": 0, "last_zero": None, "cleared": None, **((old.get("f") or {}).get(f) or {})}
        if raw[f] == "1":
            if e == "0":
                if st["cleared"] and _trading_days_between(st["cleared"], today) <= RETURN_DAYS:
                    ev["returned"].append(f)
                else:
                    ev["new"].append(f)
            e = "1"
            st.update(last_set=today, zero_days=0, last_zero=None, cleared=None)
        elif e == "1" and count_zero and trading and st["last_zero"] != today:
            st["zero_days"] = int(st["zero_days"] or 0) + 1
            st["last_zero"] = today
            if st["zero_days"] >= CONFIRM_DAYS:
                e = "0"
                st.update(zero_days=0, last_zero=None, cleared=today)
        rec[f] = e
        rec["f"][f] = st
    if before["HASDEFAULT"] == "0" and rec["HASDEFAULT"] == "1" and before["HASTECHNICALDEFAULT"] == "1":
        ev["escalation"] = True
        for k in ("new", "returned"):
            if "HASDEFAULT" in ev[k]:
                ev[k].remove("HASDEFAULT")
    return rec, ev


def _effective_card(card: dict[str, Any], rec: dict[str, Any] | None) -> dict[str, Any]:
    """Копия карточки с ЭФФЕКТИВНЫМИ отметками: подбор и замена бумаг читают кэш и не должны видеть «мигание» ISS."""
    if rec is None:
        return card
    return {**card, **{f: rec[f] for f, _ in FIELDS if f in rec}}


def check(portfolio: list[dict[str, Any]], fetch: Callable[[str], dict[str, Any]], pause: float = 0.3,
          log: Callable[[str], None] = print, today: str | None = None) -> dict[str, Any]:
    """Одна проверка. fetch(secid) → карточка ISS. Возвращает {'site': [...], 'urgent': [...], 'cleared': [...], 'failed': [...]}.
    Состояние пишется после каждой бумаги: сбой посреди проверки не теряет уже сделанное."""
    from datetime import date, timedelta
    import learning
    from learning import DEFAULT_PRICE_MIN

    today = today or date.today().isoformat()
    prev: dict[str, dict[str, Any]] = db.get_state(STATE_FLAGS) or {}
    watch: set[str] = set(db.get_state(STATE_WATCH) or [])
    held = {i.upper() for i in db.get_held_bonds()}
    now: dict[str, dict[str, Any]] = dict(prev)
    out: dict[str, list[str]] = {"site": [], "urgent": [], "cleared": [], "failed": []}

    def save() -> None:
        db.set_state(STATE_FLAGS, now)
        db.set_state(STATE_WATCH, sorted(watch))

    bonds = [p for p in portfolio if p.get("sec_type") in ("bond", "eurobond") and p.get("isin")]
    # 1. Запросы (без записи): сбой — бумага пропускается, её состояние не трогаем
    fetched: dict[str, tuple[dict[str, Any], dict[str, str]]] = {}
    for n, p in enumerate(bonds):
        isin = p["isin"].upper()
        key = p.get("secid") or p["isin"]
        if n:
            time.sleep(pause)
        try:
            card = fetch(key)
        except Exception as exc:  # noqa: BLE001
            log(f"[exchange_flags] {key}: {exc}")
            card = None
        if not card:
            out["failed"].append(isin)
            continue
        fetched[isin] = (card, _flags(card))

    # 2. Массовое исчезновение: «0» там, где отметка стоит, сразу у многих — это сбой данных, день не засчитываем
    marked = [i for i, r in prev.items() if i in {p["isin"].upper() for p in bonds}
              and any(r.get(f) == "1" for f, _ in FIELDS)]
    zeros = [i for i in marked if i in fetched and "?" not in fetched[i][1].values()
             and any(prev[i].get(f) == "1" and fetched[i][1][f] == "0" for f, _ in FIELDS)]
    observed = any(i in fetched and "?" not in fetched[i][1].values() for i in marked)
    mass_zero = _mass_zero_day(today, len(zeros) >= MASS_N, observed, log)
    if mass_zero:
        log("[exchange_flags] массовое исчезновение отметок — похоже на сбой данных, день не засчитан")

    # 3. Новое состояние и события по всем бумагам (пока без записи)
    plan: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    for isin, (card, flags) in fetched.items():
        if "?" not in flags.values():
            plan[isin] = _advance(prev.get(isin), flags, today, not mass_zero)
    by_isin = {p["isin"].upper(): p for p in bonds}

    def is_quiet(isin: str) -> bool:
        price = _price(by_isin[isin])
        return isin in held or (price is not None and price < DEFAULT_PRICE_MIN)

    # Массовое появление: новые отметки у ≥3 РАЗНЫХ эмитентов (не выпусков одного эмитента: перекрёстный дефолт — настоящий)
    # среди не тихих бумаг. Состояние таких бумаг не продвигаем и помним дату; если на следующем торговом дне отметки
    # держатся — это обычное «новое» (срочное в Telegram и слежка). Бумага с датой, но ещё не «следующий торговый день» — ждёт.
    from datetime import date as _date
    from calendar_utils import is_trading_day
    today_trading = is_trading_day(_date.fromisoformat(today))
    hold: dict[str, str] = {}                 # isin → дата «массового появления»
    fresh_new: list[str] = []
    for isin, (_rec, ev) in plan.items():
        if not ev["new"] or is_quiet(isin):
            continue
        since = (prev.get(isin) or {}).get("mass_new")
        if since:
            if not (today_trading and since < today):
                hold[isin] = since
        else:
            fresh_new.append(isin)
    if len({_emitter_key(fetched[i][0], i) for i in fresh_new}) >= MASS_N:
        log("[exchange_flags] массовое появление отметок у разных эмитентов — похоже на сбой данных, ждём следующий торговый день")
        hold.update({i: today for i in fresh_new})

    # 4. Действия по каждой бумаге
    for isin, (card, flags) in fetched.items():
        p = by_isin[isin]
        key = p.get("secid") or p["isin"]
        try:
            rec, ev = plan.get(isin, (None, None))
            old = prev.get(isin)
            price = _price(p)

            def site(kind: str, fl: dict[str, str]) -> None:
                c = site_card(p, fl, price, kind)
                # Прямо в базу с типом сигнала (в журнал прогнозов не идёт): по типу карточка только для сайта
                db.save_idea(c["ticker_or_isin"], c["action"], None, None, c["reason"], source_type="portfolio_alert",
                             entry_price=price, name=c["name"], isin=c["isin"], sec_type="bond", secid=c["secid"],
                             signal_type=SIGNAL_SITE, in_stats=0)
                out["site"].append(isin)

            if isin in hold:    # массовое появление: прежнее состояние, дата в записи, на сайте — один раз
                db.save_bond_card(key, p["isin"], _effective_card(card, old))
                if not (old or {}).get("mass_new"):
                    site("mass", flags)
                now[isin] = {**(old or {}), "mass_new": hold[isin]}
                continue
            db.save_bond_card(key, p["isin"], _effective_card(card, rec if rec is not None else old))
            if rec is None:     # '?' в карточке — не «0» и не «1»
                out["failed"].append(isin)
                continue
            now[isin] = rec
            quiet = is_quiet(isin)
            is_set = "1" in (rec[f] for f, _ in FIELDS)
            was_set = old is not None and "1" in (old.get(f) for f, _ in FIELDS)
            was_mass = bool((old or {}).get("mass_new"))
            if was_mass:
                # Массовое появление разрешилось (вышли из hold): прячем именно карточку «возможно, сбой»,
                # не трогая легитимные карточки по оставшимся отметкам (частичное снятие).
                hide_cards(isin, MASS_MARK)

            suppressed = (old or {}).get("quiet_hold")

            if not is_set:
                if was_set or was_mass:
                    hidden = hide_cards(isin)
                    watch.discard(isin)
                    out["cleared"].append(isin)
                    log(f"[exchange_flags] {isin}: биржа сняла отметку (0 на {CONFIRM_DAYS} торговых днях подряд), "
                        f"убрано карточек {hidden}")
            elif quiet:
                _rank = {"first": 1, "returned": 2, "urgent": 3, "escalation": 4}
                new_kind = ("escalation" if ev["escalation"] else
                            "urgent" if ev["new"] else
                            "returned" if ev["returned"] else
                            "first" if old is None else None)
                kind = new_kind if _rank.get(new_kind, 0) >= _rank.get(suppressed, 0) else suppressed
                if kind:
                    rec["quiet_hold"] = kind
            elif ev["escalation"] or ev["new"]:
                # Появилась новая отметка (в том числе дефолт поверх техдефолта) — сразу в Telegram
                watch.add(isin)
                if ev["escalation"] or not _already_urgent(isin, today):
                    learning.save_idea(urgent_card(p, {f: rec[f] for f, _ in FIELDS}, price), "portfolio_alert")
                out["urgent"].append(isin)
            elif suppressed in ("escalation", "urgent"):
                watch.add(isin)
                if suppressed == "escalation" or not _already_urgent(isin, today):
                    learning.save_idea(urgent_card(p, {f: rec[f] for f, _ in FIELDS}, price), "portfolio_alert")
                out["urgent"].append(isin)
            elif ev["returned"] or suppressed == "returned":
                watch.add(isin)
                site("returned", {f: rec[f] for f, _ in FIELDS})
            elif old is None or suppressed == "first":
                site("first", {f: rec[f] for f, _ in FIELDS})
        except Exception as exc:  # noqa: BLE001
            log(f"[exchange_flags] {key}: {exc}")
            out["failed"].append(isin)
            # состояние бумаги — как было: завтра проверка повторит то же (карточка не потеряется)
            if isin in prev:
                now[isin] = prev[isin]
            else:
                now.pop(isin, None)
            continue
        finally:
            save()
    # Проданные бумаги забываем не сразу: отчёт мог прийти пустым или неполным
    held_now = {p["isin"].upper() for p in bonds}
    line = (date.fromisoformat(today) - timedelta(days=FORGET_DAYS)).isoformat()
    for isin in list(now):
        if isin not in held_now and (now[isin].get("seen") or "") < line:
            now.pop(isin)
            watch.discard(isin)
    watch &= set(now)
    save()
    try:
        import bond_terms
        bond_terms.observe(bonds, fetched, today)
    except Exception as exc:
        log(f"[exchange_flags] сверка условий пропущена ({type(exc).__name__})")
    if out["failed"]:
        log(f"[exchange_flags] проверено {len(bonds)}, не удалось {len(out['failed'])}: {', '.join(out['failed'][:5])}")
    return out


def run(log: Callable[[str], None] = print) -> dict[str, Any] | None:
    """Утренняя задача: проверка всех облигаций портфеля."""
    from moex_client import get_security_card
    import listing_decisions
    error = None
    try:
        listing_decisions.refresh()
    except Exception as exc:
        error = f"Лента листинга: {type(exc).__name__}"
    try:
        res = check(db.get_portfolio(), get_security_card, log=log)
    except Exception as exc:  # noqa: BLE001
        log(f"[exchange_flags] проверка не удалась: {exc}")
        return None
    if error:
        res["listing_error"] = error
    if res["site"] or res["urgent"] or res["cleared"]:
        log(f"[exchange_flags] на сайт {len(res['site'])}, срочно {len(res['urgent'])}, снято {len(res['cleared'])}")
    return res


def watched() -> set[str]:
    return set(db.get_state(STATE_WATCH) or [])
