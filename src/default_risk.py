"""Риск дефолта корпоративной облигации по размеру долга эмитента и премии к ОФЗ.

Основание — docs/results/bond-default-classes-results.md (15.11.2026): отрасль дефолты не предсказывает; риск растёт у
мелких эмитентов (долг на бирже < 1 млрд ₽) и при премии доходности к ОФЗ того же срока ≥ 6 п.п. (особенно ≥ 10);
оба признака вместе — единственная группа, прошедшая строгую проверку (12% дефолтов в год).

Что здесь есть:
  • debt_bn()        — долг эмитента на бирже (сумма остатков размещённых торгующихся выпусков), млрд ₽;
  • classify()       — класс риска: «двойной риск» / «высокая премия» / None (одиночный «мелкий эмитент» классом не считается: исследование этого не доказало, решение пользователя 16.11.2026);
  • refresh()        — раз в день считает долги и классы по эмитентам портфеля и списка кандидатов, кладёт в базу;
  • portfolio_marks()— метки для «Состава портфеля» на сайте (из базы, без сети).
Метки только информируют: советов «продать» отсюда нет. Бумаги «после дефолта» не помечаем.
Нет данных (сбой биржи, неизвестный эмитент) — признак «нет данных», а не ложная метка и не ошибка.
"""
from __future__ import annotations

import math
import re
import sqlite3
import statistics
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

import db

# Пороги — из docs/results/bond-default-classes-results.md (разделы «долг на бирже» и «пары»)
SMALL_DEBT_BN = 1.0        # долг эмитента < 1 млрд ₽: дефолтов 1,7–2,3 раза чаще среднего
DOUBLE_PREMIUM_PP = 6.0    # премия ≥ 6 п.п. вместе с малым долгом: 12 из 100 за год («опасная» группа протокола)
HIGH_PREMIUM_PP = 10.0     # премия ≥ 10 п.п.: 2,3 раза чаще среднего на проверке (мало наблюдений)

# Устойчивость знаков «Ж» и «З» (чтобы бумага не мигала на границе): включаем при премии ≥ порога, выключаем только
# когда она упала ниже порога минус 1 п.п. (15.11.2026, решение пользователя)
PREMIUM_OFF_GAP_PP = 1.0

STATE_KEY = "default_risk:state"
RADAR_STATE_KEY = "tainted:radar"
RADAR_CLOSED_DAY_KEY = "default_risk:radar_closed_day"
RADAR_FIRST_CLOSED_DAY_KEY = "default_risk:radar_first_closed_day"
DETECTIVE_STATE_KEY = "tainted:detective"
RADAR_TTL_DAYS = 20        # сколько дней сработавший признак №9/№5/№13/детектив держит эмитента в тихом карандаше
STATE_MAX_AGE_DAYS = 3     # старше — метки на сайте не показываем (данные устарели)
RUB = ("SUR", "RUR", "RUB")
DEBT_METHOD = 2
DEBT_CARD_LIMIT = 3

# Защитные признаки №9, №5, №13 (docs/results/c14-thresholds-2026-11.md): тихий карандаш (без карточки «продать»)
RADAR9_MIN_PRICE = 80.0
RADAR9_MAX_OLD_PREM_PP = 6.0
RADAR9_JUMP_PP = 3.0
RADAR9_CALM_MEDIAN_PP = 0.5
RADAR9_LOOKBACK_TD = 20
RADAR9_MIN_MARKET = 5

RADAR5_PRICE_MAX = 97.0
RADAR5_MIN_PRICE = 75.0
RADAR5_CALM_MEDIAN = 99.0
RADAR5_AA_FLOOR = "AA"
RADAR5_MIN_AA = 3

RADAR13_DAYS = 30
RADAR13_PRICE_MAX = 98.0
RADAR13_MIN_PRICE = 75.0
RADAR_MIN_VALTODAY_RUB = 100_000.0
METRICS_KEEP_DAYS = 120
_RE_STRUCT = re.compile(r"структур|индекс", re.I)
_RE_SBER_IOS = re.compile(r"^СберИОС(?:\s*\d|\s+001Р)", re.I)
_RE_STRUCT_CS = re.compile(r"(?<![А-Яа-яЁё])КИБ(?![А-Яа-яЁё])|\bCIB\b")
# ВТБ Б-1-333: сообщение MOEX n99418 и раскрытие ВТБ отождествляют выпуск и подтверждают структурный доход.
_CONFIRMED_STRUCTURAL_ISINS = frozenset({"RU000A10EFR3"})

CODE_DOUBLE, CODE_HIGH = "double", "high_premium"
REASONS = {
    CODE_DOUBLE: "мелкий эмитент и очень высокая доходность — в прошлом 12 из 100 таких за год не платили",
    CODE_HIGH: "доходность намного выше ОФЗ — в прошлом такие подводили чаще других",
}


def _f(v: Any) -> float | None:
    try:
        return None if v in (None, "") else float(v)
    except (TypeError, ValueError):
        return None


def classify(debt_bn_value: float | None, premium_pp: float | None) -> dict[str, str] | None:
    """Класс риска или None (всё спокойно ИЛИ данных не хватает). Нет долга — работает только правило по премии;
    нет премии — класса нет (мелкий долг сам по себе не повод)."""
    small = debt_bn_value is not None and debt_bn_value < SMALL_DEBT_BN
    prem = premium_pp
    if small and prem is not None and prem >= DOUBLE_PREMIUM_PP:
        return {"code": CODE_DOUBLE, "reason": REASONS[CODE_DOUBLE]}
    if prem is not None and prem >= HIGH_PREMIUM_PP:
        return {"code": CODE_HIGH, "reason": REASONS[CODE_HIGH]}
    return None


def hysteresis(prev: bool, premium: float | None, on_pp: float, gap_pp: float = PREMIUM_OFF_GAP_PP) -> bool:
    """Включено при премии ≥ on_pp; уже включённое гаснет только при премии < on_pp − gap_pp. Нет премии — выключено."""
    if premium is None:
        return False
    if premium >= on_pp:
        return True
    return bool(prev) and premium >= on_pp - gap_pp


def is_structural(*names: Any) -> bool:
    txt = " | ".join(str(n or "") for n in names)
    return bool(_RE_STRUCT.search(txt) or _RE_STRUCT_CS.search(txt))


def _structural_debt_issue(*names: Any) -> bool:
    return is_structural(*names) or any(_RE_SBER_IOS.match(str(name or "")) for name in names)


def _positive(value: Any) -> float | None:
    number = _f(value)
    return number if number is not None and math.isfinite(number) and number > 0 else None


def _debt_terms(issue: dict[str, Any], row: dict[str, Any]) -> tuple[float, float, str] | None:
    size = _positive(row.get("ISSUESIZEPLACED"))
    planned = _positive(row.get("ISSUESIZE"))
    face = _positive(row.get("FACEVALUE"))
    issue_unit = str(issue.get("FACEUNIT") or "").strip().upper()
    board_unit = str(row.get("FACEUNIT") or "").strip().upper()
    issue_unit = "RUB" if issue_unit in RUB else issue_unit
    board_unit = "RUB" if board_unit in RUB else board_unit
    if (size is None or face is None or (planned is not None and size > planned)
            or (issue_unit and board_unit and issue_unit != board_unit)):
        return None
    unit = board_unit or issue_unit
    return (size, face, unit) if unit else None


def debt_bn(issues: list[dict[str, Any]], board_by_secid: dict[str, dict[str, Any]], *,
            fx: Callable[[str], float | None] = lambda _: None,
            fallback: Callable[[str], dict[str, Any]] = lambda _: {}) -> float | None:
    """Полная сумма текущих номиналов размещённых торгующихся выпусков в млрд ₽."""
    total, _ = _debt_amounts(issues, board_by_secid, fx, fallback, lambda *_: False)
    return total


def _debt_amounts(issues: list[dict[str, Any]], board_by_secid: dict[str, dict[str, Any]],
                  fx: Callable[[str], float | None],
                  fallback: Callable[[str], dict[str, Any]],
                  excluded: Callable[[str, bool], bool]) -> tuple[float | None, float | None]:
    """Полная сумма и нижняя оценка при известных отдельных выпусках, млрд ₽."""
    issues_by_id: dict[str, float] = {}
    incomplete = False
    for issue in issues:
        if issue.get("MARKET") != "bonds" or issue.get("IS_TRADED") in (0, "0"):
            continue
        if issue.get("IS_TRADED") not in (1, "1"):
            incomplete = True
            continue
        secid = str(issue.get("SECID") or "").strip().upper()
        row = board_by_secid.get(secid, {})
        identifiers = (secid, issue.get("ISIN"), row.get("ISIN"))
        if _CONFIRMED_STRUCTURAL_ISINS.intersection(str(value or "").strip().upper() for value in identifiers):
            continue
        names = (issue.get("NAME"), issue.get("SHORTNAME"), row.get("SHORTNAME"), row.get("SECNAME"))
        if _structural_debt_issue(*names):
            continue
        if not secid:
            incomplete = True
            continue
        terms = _debt_terms(issue, row)
        if terms is None:
            row = fallback(secid)
            if _structural_debt_issue(row.get("SHORTNAME"), row.get("SECNAME")):
                continue
            terms = _debt_terms(issue, row)
        if terms is None:
            if not excluded(secid, not row):
                incomplete = True
            continue
        size, face, unit = terms
        rate = 1.0 if unit == "RUB" else _positive(fx(unit))
        if rate is None:
            incomplete = True
            continue
        amount = size * face * rate
        key = str(issue.get("ISIN") or row.get("ISIN") or secid).strip().upper()
        if not math.isfinite(amount) or (key in issues_by_id and issues_by_id[key] != amount):
            return None, None
        issues_by_id[key] = amount
    total = sum(issues_by_id.values()) / 1e9
    if not issues_by_id or not math.isfinite(total):
        return None, None
    return (None, total) if incomplete else (total, None)


def fetch_emitter_issues(emitter_id: str) -> list[dict[str, Any]]:
    """Полный список ISS. При несовпадении страниц с курсором расчёт невозможен."""
    from moex_client import BASE_URL, MoexError, _as_list, _get_json

    url = f"{BASE_URL}/emitters/{emitter_id}/securities.json"
    issues: list[dict[str, Any]] = []
    previous_keys: set[tuple[str, str]] = set()
    expected_total = None
    while True:
        start = len(issues)
        data = _get_json(url, params={"iss.meta": "off", "start": start}, timeout=20.0, retries=2)
        try:
            cursor, = _as_list(data["securities.cursor"])
            index, total, page_size = (cursor[k] for k in ("INDEX", "TOTAL", "PAGESIZE"))
            securities = data["securities"]
            rows = securities["data"]
            columns = securities["columns"]
            if not {"SECID", "MARKET", "IS_TRADED"} <= set(columns) or any(len(row) != len(columns) for row in rows):
                raise ValueError
            page = _as_list(securities)
            page_keys = {(str(row["MARKET"]), str(row["SECID"]).strip().upper()) for row in page}
            if any(not row.get("SECID") or not row.get("MARKET") for row in page):
                raise ValueError
        except (KeyError, TypeError, ValueError) as exc:
            raise MoexError("ISS: некорректный ответ со списком бумаг эмитента") from exc
        if (any(type(value) is not int for value in (index, total, page_size))
                or index != start or total < start or page_size < 0 or (total > 0 and page_size == 0)
                or (expected_total is not None and total != expected_total)
                or previous_keys.intersection(page_keys)):
            raise MoexError("ISS: курсор не подтверждает полноту списка бумаг эмитента")
        # Для некоторых эмитентов ISS отдаёт целый список, а TOTAL отстаёт на несколько строк.
        if start == 0 and page_size >= total and len(page_keys) >= total:
            return page
        if len(rows) != min(page_size, total - start) or len(page_keys) != len(rows):
            raise MoexError("ISS: число строк не совпало с курсором списка бумаг эмитента")
        issues.extend(page)
        if len(issues) == total:
            return issues
        expected_total = total
        previous_keys.update(page_keys)


def fetch_debt_terms() -> dict[str, dict[str, Any]]:
    """Поля облигаций с общей доски ISS для выпусков вне основных досок."""
    from moex_client import BASE_URL, _as_list, _get_json

    data = _get_json(f"{BASE_URL}/engines/stock/markets/bonds/securities.json",
                     params={"iss.meta": "off", "iss.only": "securities"}, timeout=30.0, retries=2)
    by_secid: dict[str, dict[str, Any]] = {}
    conflicts: set[str] = set()
    for row in _as_list(data.get("securities", {})):
        secid = row.get("SECID")
        if not secid or secid in conflicts:
            continue
        previous = _debt_terms({}, by_secid.get(secid, {}))
        current = _debt_terms({}, row)
        if previous is None:
            by_secid[secid] = row
        elif current is not None and previous != current:
            conflicts.add(secid)
            del by_secid[secid]
    return by_secid


def fetch_debt_fx_rates(today: date) -> dict[str, float]:
    """Официальный курс ЦБ с датой публикации и номиналом валюты."""
    import xml.etree.ElementTree as ET

    import httpx

    from calendar_utils import previous_trading_day
    from moex_client import parse_cbr_daily

    response = httpx.get("https://www.cbr.ru/scripts/XML_daily.asp",
                         params={"date_req": today.strftime("%d/%m/%Y")}, timeout=15.0)
    response.raise_for_status()
    root = ET.fromstring(response.content)
    as_of = datetime.strptime(root.attrib["Date"], "%d.%m.%Y").date()
    if not previous_trading_day(today) <= as_of <= today:
        return {}
    rates = {}
    for node in root.iterfind("./Valute/CharCode"):
        unit = (node.text or "").strip()
        rate = _positive(parse_cbr_daily(response.content, unit))
        if rate is not None:
            rates[unit] = rate
    return rates


def _skip_bond(isin: str, held: set[str]) -> bool:
    """После дефолта (список «держу после дефолта» или дефолт биржи) — не трогаем."""
    return isin in held or bool(db.is_defaulted_bond(isin))


def refresh(board_rows: list[dict[str, Any]], today: date | None = None, *,
            fetch_issues: Callable[[str], list[dict[str, Any]]] = fetch_emitter_issues,
            fetch_terms: Callable[[], dict[str, dict[str, Any]]] = fetch_debt_terms,
            fetch_rates: Callable[[date], dict[str, float]] = fetch_debt_fx_rates,
            fetch_card: Callable[[str], dict[str, Any]] | None = None, pause: float = 0.2,
            log: Callable[[str], None] = print) -> dict[str, Any]:
    """Раз в день: долги эмитентов портфеля и списка кандидатов + класс каждой их корпоративной бумаги.
    board_rows — доска TQCB (и TQOB) целиком. Сбой по эмитенту даёт «нет данных».
    Пустая доска — ничего не трогаем."""
    import bond_picker as bp
    from moex_client import get_security_card

    today = today or bp.today_msk()
    fetch_card = fetch_card or get_security_card
    corp = [r for r in board_rows if r.get("BOARDID") == "TQCB"]
    if not corp:
        log("[default_risk] доска пуста — признаки не обновляем")
        return {"status": "no_board"}
    by_secid = {r["SECID"]: r for r in board_rows}
    curve = bp.ofz_curve(board_rows)
    old = db.get_state(STATE_KEY) or {}
    emitters = db.get_emitter_ids()
    wanted: set[str] = set()
    for p in db.get_portfolio():
        e = emitters.get((p.get("isin") or "").upper()) or emitters.get((p.get("secid") or "").upper())
        if e and p.get("sec_type") in ("bond", "eurobond"):
            wanted.add(str(e))
    for u in db.get_bond_universe():
        corporate = u.get("kind") == "corp" or (u.get("kind") == "fx" and u.get("board") != "TQOB")
        if corporate and u.get("emitter_id"):
            wanted.add(str(u["emitter_id"]))
    fx_rates: dict[str, float] | None = None
    aggregate: dict[str, dict[str, Any]] | None = None

    def fresh_rate(unit: str) -> float | None:
        nonlocal fx_rates
        if fx_rates is None:
            try:
                fx_rates = fetch_rates(today)
            except Exception as exc:  # noqa: BLE001
                log(f"[default_risk] курсы ЦБ: {exc}")
                fx_rates = {}
        return fx_rates.get(unit)

    def fallback(secid: str) -> dict[str, Any]:
        nonlocal aggregate
        if aggregate is None:
            try:
                aggregate = fetch_terms()
            except Exception as exc:  # noqa: BLE001
                log(f"[default_risk] общая доска облигаций: {exc}")
                aggregate = {}
        return aggregate.get(secid, {})

    cards: dict[str, dict[str, Any]] | None = None
    live_cards: dict[str, dict[str, Any]] = {}

    def excluded_by_card(secid: str, lookup: bool) -> bool:
        nonlocal cards
        if cards is None:
            cards = db.get_bond_cards()
        card = (cards.get(secid) or {}).get("card") or {}
        if not card and lookup and secid not in live_cards and len(live_cards) < DEBT_CARD_LIMIT:
            live_cards[secid] = {}
            try:
                live_cards[secid] = fetch_card(secid)
            except Exception as exc:  # noqa: BLE001
                log(f"[default_risk] карточка {secid}: {exc}")
        card = card or live_cards.get(secid, {})
        launch = _parse_iso_date(card.get("ISSUEDATE"))
        return is_structural(card.get("ISSUENAME")) or bool(launch and launch > today)

    debt: dict[str, float | None] = {}
    debt_lower: dict[str, float] = {}
    secid_emitter: dict[str, str] = {k: str(v) for k, v in emitters.items()}   # из карточек; ответ биржи дополнит
    failed = 0
    for n, e in enumerate(sorted(wanted)):
        if n:
            time.sleep(pause)
        try:
            issues = fetch_issues(e)
        except Exception as exc:  # noqa: BLE001
            log(f"[default_risk] эмитент {e}: {exc}")
            failed += 1
            debt[e] = None
            continue
        for s in issues:
            if s.get("SECID"):
                secid_emitter[str(s["SECID"])] = e
        debt[e], lower = _debt_amounts(issues, by_secid, fresh_rate, fallback, excluded_by_card)
        if lower is not None:
            debt_lower[e] = lower
    held = set(db.get_held_bonds())
    marks: dict[str, dict[str, Any]] = {}
    flags: dict[str, dict[str, Any]] = {}    # премия ≥6 / ≥10 с гистерезисом — для знаков «Ж» и «З» в «на вылет»
    try:   # прошлые флаги нужны для гистерезиса, только пока они свежие (не старше 3 дней)
        old_fresh = (today - date.fromisoformat(old["date"])).days <= STATE_MAX_AGE_DAYS
    except (KeyError, ValueError, TypeError):
        old_fresh = False
    old_flags: dict[str, Any] = (old.get("flags") or {}) if old_fresh else {}
    for r in corp:
        e = secid_emitter.get(r["SECID"])
        if not e:
            continue
        isin = (r.get("ISIN") or "").upper()
        try:
            if not isin or _skip_bond(isin, held):
                continue
        except Exception as exc:  # noqa: BLE001  одна бумага не должна валить расчёт — без метки
            log(f"[default_risk] {isin}: {exc}")
            continue
        prem = bp.premium_pp(r, curve)
        pf = old_flags.get(isin) or {}
        p6 = hysteresis(pf.get("p6"), prem, DOUBLE_PREMIUM_PP)
        p10 = hysteresis(pf.get("p10"), prem, HIGH_PREMIUM_PP)
        if p6 or p10:
            flags[isin] = {"p6": p6, "p10": p10, "debt_bn": debt.get(e), "premium": None if prem is None else round(prem, 2)}
        cls = classify(debt.get(e), prem)
        if cls:
            marks[isin] = {**cls, "debt_bn": debt.get(e), "premium": None if prem is None else round(prem, 2)}
    state = {"date": today.isoformat(), "debt_method": DEBT_METHOD, "debt": debt, "debt_lower": debt_lower,
             "marks": marks, "flags": flags, "failed": failed}
    db.set_state(STATE_KEY, state)
    radar_hits: list[dict[str, Any]] = []
    try:
        radar_hits, complete_day = _closed_day_radar(board_rows, today, secid_emitter, log)
        save_radar_hits(radar_hits, today)
        portfolio = db.get_portfolio()
        record_portfolio_radar(radar_hits, portfolio, today)
        radar_detective = [h for h in radar_hits if h.get("rule") in ("9", "5")]
        if radar_detective:
            import scout

            scout.run_drop_detective(radar_detective, portfolio, today=today)
        if complete_day:
            db.set_state(RADAR_CLOSED_DAY_KEY, complete_day)
    except Exception as exc:  # noqa: BLE001
        log(f"[default_risk] радар №9/№5/№13: {exc}")
    log(f"[default_risk] эмитентов {len(wanted)}, без данных по долгу {sum(1 for v in debt.values() if v is None)}, "
        f"меток {len(marks)}, радар {len(radar_hits)}")
    return {"status": "ok", **state, "radar_hits": radar_hits}


def _closed_day_radar(board_rows: list[dict[str, Any]], today: date, secid_emitter: dict[str, str],
                      log: Callable[[str], None]) -> tuple[list[dict[str, Any]], str | None]:
    """Ночной расчёт и дата, которую можно отметить после сохранения результатов."""
    import bond_picker as bp
    from moex_client import get_bond_liquidity, get_trading_days

    if bp._trading_now(board_rows):
        # Пропущенный ночной запуск может догнаться после открытия сессии.
        return [], None
    days = get_trading_days(METRICS_KEEP_DAYS, today)
    if not days:
        return [], None
    trading_date = days[-1]
    if (db.get_state(RADAR_CLOSED_DAY_KEY) or "") >= trading_date:
        return [], None

    closed_rows = []
    for row in board_rows:
        if str(row.get("PREVDATE") or "")[:10] != trading_date:
            continue
        # PREVDATE датирует цену закрытия, TRADEMOMENT из marketdata_yields — сделку для расчёта доходности.
        if str(row.get("Y_TRADEMOMENT") or "")[:10] != trading_date:
            row = {k: v for k, v in row.items() if not k.startswith("Y_")}
        closed_rows.append({**row, "LAST": None, "WAPRICE": None, "VALTODAY": None,
                            "PREVPRICE": _f(row.get("PREVLEGALCLOSEPRICE")) or _f(row.get("PREVPRICE"))})
    corp = [r for r in closed_rows if r.get("BOARDID") == "TQCB" and _row_price(r) is not None]
    if not corp:
        log(f"[default_risk] нет цен закрытия TQCB за {trading_date}")
        return [], None
    curve = bp.ofz_curve(closed_rows)
    closed = date.fromisoformat(trading_date)
    cutoff = (closed - timedelta(days=METRICS_KEEP_DAYS)).isoformat()
    snapshot = [(r["SECID"], bp.premium_pp(r, curve) if _is_fixed_corp(r) else None, _row_price(r)) for r in corp]
    db.save_bond_daily_metrics(trading_date, snapshot, cutoff_date=cutoff)
    first = db.get_state(RADAR_FIRST_CLOSED_DAY_KEY)
    if not first:
        first = trading_date
        db.set_state(RADAR_FIRST_CLOSED_DAY_KEY, first)
    trading_days = set(days)
    metrics = [m if m["trade_date"] >= first else {**m, "prem_pp": None}
               for m in db.get_bond_daily_metrics(cutoff) if m["trade_date"] in trading_days]
    have_turnover_failure = False

    def turnover(secid: str) -> float | None:
        nonlocal have_turnover_failure
        try:
            return get_bond_liquidity(secid, "TQCB", [trading_date]).get("avg_value_rub")
        except Exception as exc:  # noqa: BLE001
            log(f"[default_risk] нет оборота {secid} за {trading_date}: {exc}")
            have_turnover_failure = True
            return None

    hits = detect_radar_signs(closed_rows, today, ratings=db.get_ratings(), metrics_history=metrics,
                              secid_emitter=secid_emitter, metrics_day=closed, trading_days=days, turnover=turnover)
    return [{**hit, "observed_date": trading_date} for hit in hits], None if have_turnover_failure else trading_date


def _row_price(r: dict[str, Any]) -> float | None:
    return _f(r.get("LAST")) or _f(r.get("WAPRICE")) or _f(r.get("PREVPRICE"))


def _is_rub_non_structural(r: dict[str, Any]) -> bool:
    unit = str(r.get("FACEUNIT") or "").strip().upper()
    if unit not in {"RUB", "SUR", ""}:
        return False
    return not is_structural(r.get("SECNAME"), r.get("SHORTNAME"), r.get("NAME"), r.get("BONDTYPE"), r.get("FACEVALUE_TYPE"))


def _is_floater(r: dict[str, Any]) -> bool:
    return (r.get("BOARDID") == "TQCB"
            and "плавающим" in str(r.get("BONDTYPE") or "").lower()
            and _is_rub_non_structural(r))


def _is_fixed_corp(r: dict[str, Any]) -> bool:
    import bond_picker as bp
    cp = _f(r.get("COUPONPERCENT"))
    if cp is not None and cp < 1:
        return False
    return (r.get("BOARDID") == "TQCB"
            and r.get("BONDTYPE") in bp.ALLOWED_BONDTYPE
            and _is_rub_non_structural(r))


def detect_radar_signs(
    board_rows: list[dict[str, Any]],
    today: date,
    *,
    ratings: dict[str, Any] | None = None,
    metrics_history: list[dict[str, Any]] | None = None,
    secid_emitter: dict[str, str] | None = None,
    metrics_day: date | None = None,
    trading_days: list[str] | None = None,
    turnover: Callable[[str], float | None] | None = None,
) -> list[dict[str, Any]]:
    """Вычисляет защитные признаки №9 (скачок премии к ОФЗ) и №5 (просадка флоатера) на живой доске.
    Возвращает список срабатываний [{secid, isin, emitter_id, name, rule, reason, price, ...}]."""
    import bond_picker as bp
    from ratings import SCALE

    corp = [r for r in board_rows if r.get("BOARDID") == "TQCB"]
    if not corp:
        return []
    curve = bp.ofz_curve(board_rows)
    secid_emitter = secid_emitter or {}
    ratings = ratings or {}
    by_upper_rat: dict[str, str | None] = {}
    for k, v in ratings.items():
        r_val = v.get("rating") if isinstance(v, dict) else v
        by_upper_rat[str(k).upper()] = (str(r_val).replace("−", "-") if r_val else None)

    def liquid(r: dict[str, Any]) -> bool:
        value = turnover(str(r["SECID"])) if turnover is not None else _f(r.get("VALTODAY"))
        return value is not None and value >= RADAR_MIN_VALTODAY_RUB

    history = list(metrics_history or [])
    day = (metrics_day or today).isoformat()
    observed_days = trading_days if trading_days is not None else [str(m["trade_date"])[:10] for m in history]
    prior_dates = sorted({d for d in observed_days if d < day})
    hits: list[dict[str, Any]] = []

    # --- Признак №9: рост премии к ОФЗ за 20 торг. дней >= +3 п.п. при спокойном рынке (< +0.5 п.п.) ---
    if len(prior_dates) >= RADAR9_LOOKBACK_TD:
        ref_day = prior_dates[-RADAR9_LOOKBACK_TD]
        old_by_secid = {m["secid"]: m for m in history if str(m.get("trade_date") or "")[:10] == ref_day}
        deltas: list[float] = []
        candidates_9: list[tuple[dict[str, Any], float, float, float, float]] = []
        for r in corp:
            if not _is_fixed_corp(r):
                continue
            secid = str(r.get("SECID") or "")
            price_now = _row_price(r)
            prem_now = bp.premium_pp(r, curve)
            old = old_by_secid.get(secid)
            if not old or price_now is None or prem_now is None:
                continue
            old_price = _f(old.get("price"))
            old_prem = _f(old.get("prem_pp"))
            if old_price is None or old_prem is None or price_now < RADAR9_MIN_PRICE or old_price < RADAR9_MIN_PRICE:
                continue
            delta = prem_now - old_prem
            deltas.append(delta)
            if old_prem <= RADAR9_MAX_OLD_PREM_PP and delta >= RADAR9_JUMP_PP:
                candidates_9.append((r, price_now, old_prem, prem_now, delta))
        if len(deltas) >= RADAR9_MIN_MARKET and statistics.median(deltas) < RADAR9_CALM_MEDIAN_PP:
            for r, price_now, old_prem, prem_now, delta in candidates_9:
                if not liquid(r):
                    continue
                secid = str(r.get("SECID") or "")
                isin = str(r.get("ISIN") or secid).upper()
                hits.append({
                    "secid": secid,
                    "isin": isin,
                    "emitter_id": secid_emitter.get(secid) or secid_emitter.get(isin),
                    "name": r.get("SHORTNAME") or r.get("SECNAME") or secid,
                    "rule": "9",
                    "price": round(price_now, 2),
                    "old_prem": round(old_prem, 2),
                    "prem_now": round(prem_now, 2),
                    "delta": round(delta, 2),
                    "reason": f"признак №9: премия к ОФЗ выросла на +{delta:.1f} п.п. за 20 дн. при спокойном рынке",
                })

    # --- Признак №5: флоатер < 97% (не падал < 75%) при спокойном рынке флоатеров (медиана AA+ >= 99%) ---
    aa_idx = SCALE.index(RADAR5_AA_FLOOR)
    aa_prices: list[float] = []
    floaters: list[tuple[dict[str, Any], float]] = []
    for r in corp:
        if not _is_floater(r):
            continue
        p = _row_price(r)
        if p is None:
            continue
        floaters.append((r, p))
        isin = str(r.get("ISIN") or r.get("SECID") or "").upper()
        rat = by_upper_rat.get(isin)
        if rat in SCALE and SCALE.index(rat) <= aa_idx:
            aa_prices.append(p)
    if len(aa_prices) >= RADAR5_MIN_AA and statistics.median(aa_prices) >= RADAR5_CALM_MEDIAN:
        min_hist: dict[str, float] = {}
        for m in history:
            mp = _f(m.get("price"))
            if mp is not None:
                s = m["secid"]
                min_hist[s] = min(min_hist.get(s, mp), mp)
        for r, p in floaters:
            secid = str(r.get("SECID") or "")
            if p < RADAR5_MIN_PRICE or p >= RADAR5_PRICE_MAX:
                continue
            if min_hist.get(secid, p) < RADAR5_MIN_PRICE or not liquid(r):
                continue
            isin = str(r.get("ISIN") or secid).upper()
            hits.append({
                "secid": secid,
                "isin": isin,
                "emitter_id": secid_emitter.get(secid) or secid_emitter.get(isin),
                "name": r.get("SHORTNAME") or r.get("SECNAME") or secid,
                "rule": "5",
                "price": round(p, 2),
                "reason": f"признак №5: цена флоатера {p:.1f}% < 97% при спокойном рынке флоатеров",
            })

    # --- Признак №13: пут-оферта <= 30 дней и цена 75% <= p < 98% ---
    for r in corp:
        hdate, has_put = bp.horizon_date(r)
        if not has_put or hdate is None:
            continue
        days = (hdate - today).days
        if not (0 <= days <= RADAR13_DAYS):
            continue
        p = _row_price(r)
        if p is None or p < RADAR13_MIN_PRICE or p >= RADAR13_PRICE_MAX:
            continue
        secid = str(r.get("SECID") or "")
        isin = str(r.get("ISIN") or secid).upper()
        hits.append({
            "secid": secid,
            "isin": isin,
            "emitter_id": secid_emitter.get(secid) or secid_emitter.get(isin),
            "name": r.get("SHORTNAME") or r.get("SECNAME") or secid,
            "rule": "13",
            "price": round(p, 2),
            "offer_date": hdate.isoformat(),
            "reason": f"признак №13: цена {p:.1f}% < 98% за {days} дн. до пут-оферты",
        })

    return hits


def load_radar_tainted(today: date | None = None) -> dict[str, dict[str, Any]]:
    """Активные срабатывания №9/№5/№13 (до даты until)."""
    today_iso = (today or date.today()).isoformat()
    try:
        raw = db.get_state(RADAR_STATE_KEY) or {}
    except sqlite3.Error:
        return {}
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if isinstance(v, dict) and str(v.get("until") or "") >= today_iso}


def save_radar_hits(hits: list[dict[str, Any]], today: date | None = None) -> None:
    """Сохраняет срабатывания №9/№5/№13 в тихий карандаш."""
    if not hits:
        return
    today = today or date.today()
    cur = load_radar_tainted(today)
    until = (today + timedelta(days=RADAR_TTL_DAYS)).isoformat()
    changed = False
    for h in hits:
        key = f"{h['rule']}:{h.get('isin') or h.get('secid')}"
        observed = h.get("observed_date")
        if observed and observed <= (cur.get(key, {}).get("observed_date") or ""):
            continue
        cur[key] = {**h, "date": today.isoformat(), "until": until}
        changed = True
    if not changed:
        return
    db.set_state(RADAR_STATE_KEY, cur)
    invalidate_tainted_cache()


def load_detective_tainted(today: date | None = None) -> dict[str, dict[str, Any]]:
    """Активные записи детектива просадки (тихий карандаш; с подтверждённой опасной причиной или без неё)."""
    today_iso = (today or date.today()).isoformat()
    try:
        raw = db.get_state(DETECTIVE_STATE_KEY) or {}
    except sqlite3.Error:
        return {}
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if isinstance(v, dict) and str(v.get("until") or "") >= today_iso}


def save_detective_tainted(entry: dict[str, Any], today: date | None = None) -> None:
    """Добавляет или обновляет эмитента в тихом карандаше детектива просадки."""
    today = today or date.today()
    cur = load_detective_tainted(today)
    until = (today + timedelta(days=RADAR_TTL_DAYS)).isoformat()
    key = str(entry.get("key") or entry.get("emitter_id") or entry.get("isin") or entry.get("secid") or "").upper()
    if not key:
        return
    cur[key] = {**entry, "key": key, "date": today.isoformat(), "until": until}
    db.set_state(DETECTIVE_STATE_KEY, cur)
    invalidate_tainted_cache()


def record_portfolio_radar(hits: list[dict[str, Any]], portfolio: list[dict[str, Any]], today: date) -> int:
    """Записывает срабатывания №9 и №5 по бумагам портфеля в тихий журнал (learning.py) без показа пользователю."""
    if not hits or not portfolio:
        return 0
    import learning
    by_isin = {(p.get("isin") or "").upper(): p for p in portfolio if p.get("sec_type") in ("bond", "eurobond")}
    by_secid = {(p.get("secid") or "").upper(): p for p in portfolio if p.get("sec_type") in ("bond", "eurobond")}
    since_20d = (today - timedelta(days=20)).isoformat()
    saved = 0
    for h in hits:
        if h.get("rule") not in ("9", "5"):
            continue
        isin = (h.get("isin") or "").upper()
        secid = (h.get("secid") or "").upper()
        item = by_isin.get(isin) or by_secid.get(secid)
        if not item:
            continue
        sig_type = "bond_radar_9" if h.get("rule") == "9" else "bond_radar_5"
        action = "🔎 Тихое наблюдение"
        item_isin = (item.get("isin") or isin).upper()
        if item_isin and db.has_card(item_isin, action, since_20d):
            continue
        idea = {
            "ticker_or_isin": item_isin or secid,
            "isin": item_isin or None,
            "secid": item.get("secid") or secid,
            "sec_type": item.get("sec_type") or "bond",
            "name": item.get("name") or h.get("name"),
            "action": action,
            "horizon": "1 мес",
            "horizon_days": 20,
            "reason": h.get("reason"),
            "entry_price": h.get("price") or item.get("live_price") or item.get("report_price"),
            "signal_type": sig_type,
        }
        if learning.save_idea(idea, "shadow_hypothesis"):
            saved += 1
    return saved


def load_state(now: datetime | None = None) -> dict[str, Any]:
    """Состояние из базы; устарело или пусто — пустое («нет данных», меток нет)."""
    st = db.get_state(STATE_KEY) or {}
    try:
        age = ((now or datetime.now(timezone.utc)).date() - date.fromisoformat(st["date"])).days
    except (KeyError, ValueError, TypeError):
        return {"debt": {}, "marks": {}}
    if age > STATE_MAX_AGE_DAYS:
        return {"debt": {}, "marks": {}}
    if st.get("debt_method") == DEBT_METHOD:
        return st
    # В старом кэше долг считался по ISSUESIZE. Сохраняем самостоятельный сигнал премии.
    marks = {}
    for isin, mark in (st.get("marks") or {}).items():
        if mark.get("code") != CODE_DOUBLE:
            marks[isin] = mark
        elif cls := classify(None, mark.get("premium")):
            marks[isin] = {**mark, **cls, "debt_bn": None}
    return {**st, "debt": {}, "marks": marks,
            "flags": {isin: {**flag, "debt_bn": None} for isin, flag in (st.get("flags") or {}).items()}}


def portfolio_marks(portfolio: list[dict[str, Any]], now: datetime | None = None) -> dict[str, dict[str, Any]]:
    """ISIN (верхний регистр) → {'code', 'reason'} для бумаг портфеля. Без сети. «После дефолта» — без метки."""
    marks = load_state(now).get("marks") or {}
    out: dict[str, dict[str, Any]] = {}
    try:
        held = set(db.get_held_bonds())
        for p in portfolio:
            isin = (p.get("isin") or "").upper()
            # старый кэш (до 16.11) может хранить код «small_issuer» — такой метки больше нет, не показываем
            if isin in marks and p.get("sec_type") == "bond" and marks[isin].get("code") in REASONS \
                    and not _skip_bond(isin, held):
                out[isin] = {"code": marks[isin]["code"], "reason": marks[isin]["reason"]}
                if marks[isin].get("premium") is not None:
                    out[isin]["premium"] = marks[isin]["premium"]
    except Exception as exc:  # noqa: BLE001
        print(f"[default_risk] метки: {exc}")
        return {}
    return out


def auto_flags(now: datetime | None = None) -> dict[str, dict[str, Any]]:
    """ISIN → {'p6', 'p10', 'debt_bn', 'premium'} из дневного расчёта, только если он свежий (не старше 3 дней).
    Устарел или нет — пусто: знаки «Ж» и «З» не ставятся (нет данных — нет знака)."""
    return dict(load_state(now).get("flags") or {})


def candidate_debts() -> dict[str, float | None]:
    """Долг по эмитентам из кэша (для подбора, без сети)."""
    return {k: v for k, v in (load_state().get("debt") or {}).items()}


TAINTED_SWAP_SIGNS = {"Е", "Ж", "З", "И", "А", "Б"}
USER_SELL_TTL_DAYS = 30
USER_SELL_DEFAULT_DATE = date(2026, 11, 15)
WEEKLY_REVIEW_TAINTED_CATEGORIES = frozenset({"суд", "неплатёж", "рейтинг", "санкции"})
WEEKLY_REVIEW_TAINTED_DAYS = 20
TAINTED_CACHE_TTL_SEC = 30.0
_TAINTED_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}


_LAST_GOOD_FNS: dict[str, dict[str, Any]] = {}


def invalidate_tainted_cache() -> None:
    """Сбрасывает in-memory кэш tainted_issuers."""
    _TAINTED_CACHE.clear()


def _copy_tainted(val: dict[str, Any]) -> dict[str, Any]:
    return {
        "isins": set(val["isins"]),
        "secids": set(val["secids"]),
        "emitter_ids": set(val["emitter_ids"]),
        "inns": set(val["inns"]),
        "issuer_keys": set(val["issuer_keys"]),
        "reasons": dict(val["reasons"]),
        "fns_status": val.get("fns_status"),
        "fns_warning": val.get("fns_warning"),
        "fns_as_of": val.get("fns_as_of"),
    }


def _parse_iso_date(raw: Any) -> date | None:
    if not raw:
        return None
    try:
        return date.fromisoformat(str(raw)[:10])
    except ValueError:
        return None


def _user_sell_state_date(key: str) -> date:
    try:
        with db.get_conn() as conn:
            row = conn.execute("SELECT updated_at FROM agent_state WHERE key = ?", (key,)).fetchone()
        if row and row[0]:
            parsed = _parse_iso_date(row[0])
            if parsed is not None:
                return parsed
    except sqlite3.Error:
        pass
    return USER_SELL_DEFAULT_DATE


def _safe_issuer_key(name: str | None) -> str | None:
    if not name:
        return None
    try:
        from agent_brain import issuer_aliases
        a = issuer_aliases(name)
        return a[0] if a else None
    except Exception:  # noqa: BLE001
        return None


def _is_sovereign(item: dict[str, Any]) -> bool:
    name = str(item.get("name") or item.get("SECNAME") or "").upper()
    isin = str(item.get("isin") or item.get("ISIN") or "").upper()
    secid = str(item.get("secid") or item.get("SECID") or "").upper()
    board = str(item.get("board") or item.get("BOARDID") or "").upper()
    return bool(
        item.get("kind") == "ofz"
        or item.get("sovereign")
        or board == "TQOB"
        or isin.startswith("SU")
        or (secid.startswith("SU") and "RMFS" in secid)
        or name.startswith("ОФЗ")
    )


def tainted_issuers(today: date | None = None) -> dict[str, Any]:
    """Единый тихий карандаш: эмитенты, ISIN, SECID и ИНН, которых нельзя предлагать в новые покупки.
    Включает: 13б (резкое падение), №9, №5, №13, недоимку ФНС, знаки «на вылет» (Е, Ж, З, И, А, Б),
    метки «двойной риск»/«высокая премия», важные тревоги обзора недели по портфелю и детектива просадки."""
    today = today or date.today()
    today_iso = today.isoformat()
    cache_key = (str(db.DB_PATH), today_iso)
    now_mono = time.monotonic()
    cached = _TAINTED_CACHE.get(cache_key)
    if cached is not None and (now_mono - cached[0]) < TAINTED_CACHE_TTL_SEC:
        return _copy_tainted(cached[1])

    out: dict[str, Any] = {
        "isins": set(),
        "secids": set(),
        "emitter_ids": set(),
        "inns": set(),
        "issuer_keys": set(),
        "reasons": {},
        "fns_status": "empty",
        "fns_warning": None,
        "fns_as_of": None,
    }

    def _add(*, isin: str | None = None, secid: str | None = None, emitter_id: Any = None,
             inn: str | None = None, name: str | None = None, reason: str = "") -> None:
        eid = str(emitter_id).strip() if emitter_id not in (None, "") else ""
        if isin:
            iu = str(isin).strip().upper()
            if iu:
                out["isins"].add(iu)
                if reason:
                    out["reasons"].setdefault(f"i:{iu}", reason)
        if secid:
            su = str(secid).strip().upper()
            if su:
                out["secids"].add(su)
                if reason:
                    out["reasons"].setdefault(f"s:{su}", reason)
        if eid:
            out["emitter_ids"].add(eid)
            if reason:
                out["reasons"].setdefault(f"e:{eid}", reason)
        if name:
            ikey = _safe_issuer_key(name)
            if ikey:
                out["issuer_keys"].add(ikey)
                if reason:
                    out["reasons"].setdefault(f"k:{ikey}", reason)
        if inn:
            inn_s = str(inn).strip()
            if inn_s:
                out["inns"].add(inn_s)
                if reason:
                    out["reasons"].setdefault(f"inn:{inn_s}", reason)

    # 1. Правило 13б (резкое дневное / 5-дневное падение)
    try:
        drops = db.get_state("bond_picker:drop_blocks") or {}
        if isinstance(drops, dict):
            for secid, b in drops.items():
                if isinstance(b, dict) and str(b.get("until") or "") >= today_iso:
                    _add(isin=b.get("isin"), secid=secid, emitter_id=b.get("emitter_id"),
                         name=b.get("name"), reason=f"13б: резкое падение ({b.get('pct', '')}%)")
    except sqlite3.Error:
        pass

    # 2. Тихий радар (признаки №9, №5, №13)
    for h in load_radar_tainted(today).values():
        _add(isin=h.get("isin"), secid=h.get("secid"), emitter_id=h.get("emitter_id"),
             name=h.get("name"), reason=str(h.get("reason") or f"признак №{h.get('rule')}"))

    # 3. Детектив просадки (тихий карандаш; с подтверждённой опасной причиной или без неё)
    for d in load_detective_tainted(today).values():
        _add(isin=d.get("isin"), secid=d.get("secid"), emitter_id=d.get("emitter_id"),
             name=d.get("name"), reason=str(d.get("reason") or "детектив просадки: тихий карандаш"))
        if d.get("issuer_key"):
            ik = str(d["issuer_key"]).upper()
            out["issuer_keys"].add(ik)
            out["reasons"].setdefault(f"k:{ik}", str(d.get("reason") or "детектив просадки: тихий карандаш"))

    # 4. Недоимка ФНС
    db_key = str(db.DB_PATH)
    try:
        import fns_debt
        fns = fns_debt.tainted_issuers(today=today)
        fns_status = fns.get("status") or "ok"
        if fns_status == "error":
            fallback = fns if fns.get("used_fallback") else (_LAST_GOOD_FNS.get(db_key) or {})
            for k, set_name in (("inns", "inns"), ("emitter_ids", "emitter_ids"), ("isins", "isins"), ("secids", "secids")):
                out[set_name].update(fallback.get(k) or set())
            for k, r in (fallback.get("reasons") or {}).items():
                out["reasons"].setdefault(k, r)
            out["fns_status"] = "error"
            out["fns_warning"] = "Проверка ФНС не выполнена (ошибка чтения БД)"
        else:
            for k, set_name in (("inns", "inns"), ("emitter_ids", "emitter_ids"), ("isins", "isins"), ("secids", "secids")):
                out[set_name].update(fns.get(k) or set())
            for k, r in (fns.get("reasons") or {}).items():
                out["reasons"].setdefault(k, r)
            out["fns_status"] = fns_status
            out["fns_as_of"] = fns.get("as_of")
            if fns_status == "stale":
                out["fns_warning"] = f"Данные ФНС устарели (срез на {fns_debt._format_as_of(fns.get('as_of'))})"
            if fns_status in ("ok", "stale"):
                _LAST_GOOD_FNS[db_key] = {
                    k: (set(v) if isinstance(v, set) else dict(v) if isinstance(v, dict) else v)
                    for k, v in fns.items()
                }
    except Exception:  # noqa: BLE001
        fallback = _LAST_GOOD_FNS.get(db_key) or {}
        for k, set_name in (("inns", "inns"), ("emitter_ids", "emitter_ids"), ("isins", "isins"), ("secids", "secids")):
            out[set_name].update(fallback.get(k) or set())
        for k, r in (fallback.get("reasons") or {}).items():
            out["reasons"].setdefault(k, r)
        out["fns_status"] = "error"
        out["fns_warning"] = "Проверка ФНС не выполнена (ошибка чтения БД)"

    # 5. Знаки риска «на вылет» (Е, Ж, З, И, А, Б); для user_sell («Е») — срок действия 30 дней
    try:
        import bond_swap as bs
        raw_user_sell = db.get_state(bs.USER_SELL_KEY)
        base_sell_date = _user_sell_state_date(bs.USER_SELL_KEY) if isinstance(raw_user_sell, list) else USER_SELL_DEFAULT_DATE
        expired_user_sell: set[str] = set()
        active_user_sell: set[str] = set()
        for isin, info in bs.user_sell_list().items():
            iu = str(isin).strip().upper()
            item_date = _parse_iso_date(info.get("date") or info.get("added_at") or info.get("since")) or base_sell_date
            if (today - item_date).days <= USER_SELL_TTL_DAYS:
                active_user_sell.add(iu)
                _add(isin=iu, name=info.get("name"),
                     reason=f"знак «Е»: {info.get('reason') or 'решение пользователя'}")
            else:
                expired_user_sell.add(iu)
        sw_state = db.get_state(bs.STATE_VIEW) or {}
        run_id = sw_state.get("run_id")
        if run_id and sw_state.get("date"):
            try:
                age = (today - date.fromisoformat(str(sw_state["date"])[:10])).days
            except ValueError:
                age = 999
            if age <= bs.SITE_STALE_DAYS:
                since = (today - timedelta(days=90)).isoformat()
                for row in db.get_bond_picks(since=since):
                    if row.get("run_id") != run_id or row.get("kind") != "swap" or row.get("status") != "shown":
                        continue
                    sign = (row.get("details") or {}).get("sign")
                    if sign not in TAINTED_SWAP_SIGNS:
                        continue
                    row_isin = str(row.get("isin") or "").strip().upper()
                    if sign == "Е":
                        if row_isin in expired_user_sell:
                            continue
                        if row_isin not in active_user_sell:
                            row_dt = _parse_iso_date(row.get("created_at"))
                            if row_dt is not None and (today - row_dt).days > USER_SELL_TTL_DAYS:
                                continue
                    _add(isin=row.get("isin"), secid=row.get("secid"), emitter_id=row.get("emitter_id"),
                         name=row.get("name"), reason=f"знак «{sign}»: {bs.SIGN_TITLE.get(sign, 'на вылет')}")
    except Exception:  # noqa: BLE001
        pass

    # «Оставляю» в списке «на вылет»: знак риска, оставлено до даты → эмитент в тихий карандаш
    try:
        emap = db.get_emitter_ids()
        for isin in db.get_swap_keeps(today_iso):
            _add(isin=isin, emitter_id=emap.get(str(isin).strip().upper()),
                 reason="«Оставляю»: знак риска, оставлено до даты")
    except Exception:  # noqa: BLE001
        pass

    # 6. Риск дефолта из дневного расчёта (marks: double / high_premium)
    try:
        now_dt = datetime(today.year, today.month, today.day, tzinfo=timezone.utc)
        for isin, mk in (load_state(now_dt).get("marks") or {}).items():
            if mk.get("code") in REASONS:
                _add(isin=isin, reason=str(mk.get("reason") or REASONS[mk["code"]]))
    except Exception:  # noqa: BLE001
        pass

    # 7. Важные факты еженедельного обзора (weekly_reviews) по бумагам портфеля за 20 дней
    try:
        from weekly_review import matching_positions, rating_fact_status

        since_wr = (today - timedelta(days=WEEKLY_REVIEW_TAINTED_DAYS)).isoformat()
        reviews = db.get_weekly_reviews(limit=6)
        portfolio_cache: list[dict[str, Any]] | None = None
        for rev in reviews:
            rev_day = str(rev.get("week") or rev.get("created_at") or "")[:10]
            if not rev_day or rev_day < since_wr:
                continue
            raw_facts = rev.get("facts")
            if not isinstance(raw_facts, list):
                continue
            for f in raw_facts:
                if not isinstance(f, dict):
                    continue
                cat = str(f.get("category") or "").strip().lower()
                imp = str(f.get("importance") or "").strip().lower()
                if cat not in WEEKLY_REVIEW_TAINTED_CATEGORIES or imp != "важно":
                    continue
                if rating_fact_status(f) not in ("other", "threat"):
                    continue
                if portfolio_cache is None:
                    portfolio_cache = db.get_portfolio()
                summary = str(f.get("summary") or "").strip()[:120]
                reason = f"обзор недели ({cat}): {summary}" if summary else f"обзор недели ({cat})"
                for p in matching_positions(f.get("ticker"), f.get("issuer"), portfolio_cache):
                    # Ключ по первому слову имени мог бы распространить факт на другого эмитента.
                    _add(isin=p.get("isin"), secid=p.get("secid"), emitter_id=p.get("emitter_id"), reason=reason)
    except Exception:  # noqa: BLE001
        pass

    # 8. Отметки биржи (дефолт/техдефолт) из bond_cards
    try:
        for secid, row in db.get_bond_cards().items():
            card = row.get("card") or {}
            if str(card.get("HASDEFAULT")) == "1" or str(card.get("HASTECHNICALDEFAULT")) == "1":
                what = "дефолт" if str(card.get("HASDEFAULT")) == "1" else "технический дефолт"
                _add(isin=row.get("isin"), secid=secid, emitter_id=row.get("emitter_id"),
                     reason=f"биржа: {what}")
    except Exception:  # noqa: BLE001
        pass
    try:  # ISIN под строгим присмотром разведки (отметка только появилась)
        for iu in (db.get_state("exchange_flags_watch") or []):
            _add(isin=iu, reason="биржа: новая отметка дефолта/техдефолта")
    except Exception:  # noqa: BLE001
        pass

    # 9. Понижение рейтинга за последние 12 месяцев (та же история, что знак «З»)
    try:
        import bond_swap as bs
        since_dn = (today - timedelta(days=bs.RATING_DOWNGRADE_DAYS)).isoformat()
        for isin, d in db.get_rating_downgrades(since_dn).items():
            _add(isin=isin, reason=f"рейтинг понижен ({str(d)[:10]})")
    except Exception:  # noqa: BLE001
        pass

    # 10. Отзыв рейтинга (new_rating IS NULL в bond_rating_changes)
    try:
        import ratings
        since_rv = (today - ratings.ALERT_LOOKBACK).isoformat()
        for isin, d in db.get_rating_revocations(since_rv).items():
            _add(isin=isin, reason=f"рейтинг отозван ({str(d)[:10]})")
    except Exception:  # noqa: BLE001
        pass

    # Дополняем emitter_id и группы по известным карточкам бумаг и таблице групп
    try:
        emitters = db.get_emitter_ids()
        for code in list(out["isins"] | out["secids"]):
            eid = emitters.get(code)
            if eid:
                eid_s = str(eid)
                out["emitter_ids"].add(eid_s)
                r = out["reasons"].get(f"i:{code}") or out["reasons"].get(f"s:{code}")
                if r:
                    out["reasons"].setdefault(f"e:{eid_s}", r)
        groups = db.get_issuer_groups()
        try:
            import bond_picker as bp
            file_groups = bp.issuer_groups_from_file()
            merged_groups = {**file_groups, **groups}
        except Exception:  # noqa: BLE001
            merged_groups = groups
        tainted_groups = {merged_groups[e]: out["reasons"].get(f"e:{e}", "группа эмитента в тихом карандаше")
                          for e in out["emitter_ids"] if e in merged_groups}
        if tainted_groups:
            for e, g in merged_groups.items():
                if g in tainted_groups:
                    out["emitter_ids"].add(str(e))
                    out["reasons"].setdefault(f"e:{e}", tainted_groups[g])
    except sqlite3.Error:
        pass

    _TAINTED_CACHE[cache_key] = (now_mono, _copy_tainted(out))
    return out


def tainted_reason(
    item: dict[str, Any],
    tainted: dict[str, Any] | None = None,
    *,
    today: date | None = None,
    inn: str | None = None,
) -> str | None:
    """Причина исключения бумаги/эмитента в тихом карандаше `tainted` — или None (чисто / госбумага)."""
    if not item or _is_sovereign(item):
        return None
    t = tainted if tainted is not None else tainted_issuers(today)
    reasons = t.get("reasons") or {}
    isin = str(item.get("isin") or item.get("ISIN") or "").strip().upper()
    if isin and isin in (t.get("isins") or set()):
        return reasons.get(f"i:{isin}") or "в тихом карандаше"
    secid = str(item.get("secid") or item.get("SECID") or "").strip().upper()
    if secid and secid in (t.get("secids") or set()):
        return reasons.get(f"s:{secid}") or "в тихом карандаше"
    eid = str(item.get("emitter_id") or item.get("EMITTER_ID") or "").strip()
    if eid and eid in (t.get("emitter_ids") or set()):
        return reasons.get(f"e:{eid}") or "эмитент в тихом карандаше"
    inn_s = str(inn or item.get("inn") or "").strip()
    if inn_s and inn_s in (t.get("inns") or set()):
        return reasons.get(f"inn:{inn_s}") or "ИНН в тихом карандаше"
    ikey = _safe_issuer_key(item.get("name") or item.get("SHORTNAME") or item.get("SECNAME"))
    if ikey and ikey in (t.get("issuer_keys") or set()):
        return reasons.get(f"k:{ikey}") or "эмитент в тихом карандаше"
    return None
