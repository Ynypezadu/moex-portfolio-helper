"""Тезис недели (этап 5, описание — docs/protocols/weekly-thesis.md).

Раз в неделю умная модель ищет медленные сдвиги на 1–3 месяца и выдаёт 0–3 идеи «купить». Код:
  • собирает вход (цифры рынка, новости недели, портфель, прошлые тезисы) — build_input;
  • отсекает слабое без нейросети (filter_thesis), потом критик другого производителя и поиск свежести;
  • ведёт книгу ВСЕХ тезисов (таблица weekly_theses) и сам считает результат — track;
  • в боевом режиме в 15:50 МСК пересчитывает цену, штуки и стоп и ставит текст в сводку 16:00 — publish;
  • «продать» шлёт только по открытой сделке пользователя: условие опровержения сработало или вышел срок.

Выключатель WEEKLY_THESIS_MODE в .env: off (по умолчанию) | dry | live.
  dry  — сухой режим: все авторы из WEEKLY_THESIS_AUTHORS работают на одном входе, тезисы только в книгу и на сайт.
  live — один автор, показ пользователю.
"""
from __future__ import annotations

import json
import os
import re
import threading
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

import httpx

import db
import signal_guard
import llm_providers as providers
import calendar_utils as cu
import market_history as mh
from moex_client import cbr_history, value_on_or_before

MSK = mh.MOSCOW_TZ
SIGNAL = "weekly_thesis"
_SELL_MESSAGES_LOCK = threading.Lock()
STATE_RUNS = "weekly_thesis:runs"        # {неделя: {модель: {'status': 'ok'|'failed', 'attempts': N, ...}}}
STATE_INPUT = "weekly_thesis:input"      # {неделя: {модель: текст входа}}, последние 8 недель
STATE_NOTE = "weekly_thesis:note"        # дата последнего «тезисов за месяц не было» / начала боевого режима
STATE_LESSONS = "weekly_thesis:lessons"  # правила-уроки (пишутся руками после 10 закрытых тезисов по теме)

HORIZONS = (20, 60)
P_WIN_MIN = 0.60
MIN_EXCESS_STOCK, MIN_EXCESS_OFZ = 5.0, 2.0
STOP_STOCK, STOP_OFZ = 8.0, 4.0
MAX_LOT_RUB = 15_000
MAX_SHOWN = 3
MAX_NEWS_LINES = 40
MAX_INPUT_CHARS = 36_000        # ≈ 12 000 токенов русского текста
# 32000: DeepSeek V4 Pro — думающая модель, рассуждение съедало весь предел и ответ обрывался (16 и 17.11)
AUTHOR_TEMPERATURE, AUTHOR_MAX_TOKENS = 0.3, 32000
COSTS_PCT = 0.5
SAME_THEME_WEEKS = 8
CLOSED_IN_INPUT = 12
CALIBRATION_MIN = 20
KEY_RATE_LAG_DAYS = 4           # решение ЦБ в пятницу действует с понедельника — ставку сверяем позже даты
INDEX_JUMP_MAX = 0.35           # отраслевой индекс изменился за месяц сильнее — данным не верим
REFUTE_WAIT_DAYS = 7            # столько ждём значение измерителя, потом «не удалось проверить»
PUBLISH_DAYS = 3                # прошедший проверки тезис ждёт цены не дольше
# Заседания Банка России по ключевой ставке. Вносятся РУКАМИ: на 2027 год календарь добавить, когда ЦБ его
# опубликует (дат, которых здесь нет, во входе модели не будет — не выдумываем).
CB_MEETINGS = ("2026-12-18",)

# Авторы тезиса — из .env (MODEL_THESIS_A / MODEL_THESIS_B). У этих двух моделей в routerai нет алиаса «~…-latest»
# (общие «~openai/gpt-latest» и «~google/gemini-pro-latest» ведут на другие, младшие модели: Sol и Carbon),
# поэтому по умолчанию — точные последние имена на 18.11.2026; пересмотр моделей — по списку https://routerai.ru/api/v1/models.
def astra() -> str:
    """Имя читается при каждом вызове (а не при импорте): .env подхватывается и после перезагрузки настроек."""
    return os.getenv("MODEL_THESIS_A", "").strip() or "openai/gpt-6.2-astra"


def argon() -> str:
    return os.getenv("MODEL_THESIS_B", "").strip() or "google/gemini-4-argon"


def __getattr__(name: str) -> str:   # прежние имена weekly_thesis.ASTRA / ARGON (тесты, внешний код) — тоже при обращении
    if name == "ASTRA":
        return astra()
    if name == "ARGON":
        return argon()
    raise AttributeError(name)
OPS: dict[str, Callable[[float, float], bool]] = {
    ">": lambda a, b: a > b, "<": lambda a, b: a < b, ">=": lambda a, b: a >= b, "<=": lambda a, b: a <= b,
}
_LOCK = threading.Lock()  # свой замок: ежедневный запуск агента (TASK_LOCK) идёт в то же время

AUTHOR_SYSTEM = """Ты — осторожный аналитик российского рынка. Раз в неделю ты ищешь медленные сдвиги,
которые рынок ещё не до конца учёл, на срок от 1 до 3 месяцев. Ты пишешь для частного
инвестора, который вложит в идею около 10 000 рублей и не будет ничего проверять сам.

Новость дня рынок учитывает за минуты — на ней не заработать. Ищи только то, что
разворачивается неделями: решения и ожидания по ставке, устойчивый сдвиг курса, законы
и пошлины с известной датой вступления, санкции и их смягчение, урожай и сезон,
изменения спроса и цен в отрасли.

Работай по шагам:
1. Выпиши до 5 медленных сдвигов, которые видишь во входных данных. У каждого — номера
   новостей или названия цифр рынка, на которые опираешься. Нет опоры во входе — сдвига нет.
   Не используй знания о событиях, которых нет во входе.
2. Для каждого сдвига: что рынок уже учёл. Смотри на цифры: если отрасль за месяц уже
   выросла на эту тему, идея опоздала — отбрось.
3. Для оставшихся построй цепочку «сдвиг → кому меняет выручку или издержки → бумага».
   Не больше 3 звеньев; последнее звено — про бизнес компании, а не «акция вырастет».
   У каждого звена — твоя честная вероятность от 0 до 1.
4. Отдельно оцени p_win — вероятность, что бумага за срок обгонит индекс. Это НЕ произведение
   звеньев: учти, что часть уже в цене и что рынок может пойти иначе. Обычная бумага обгоняет
   индекс в половине случаев; 0.6 — уже сильное утверждение. p_win не может быть выше самого
   слабого звена. Не завышай: посмотри в «Уроках», как сбывались прежние оценки.
5. Назови условие опровержения — только через разрешённый измеритель: что, больше или меньше,
   какое число, к какой дате (не позже конца срока). Например: ключевая ставка на 18.12 не ниже
   нынешней. Плюс та же мысль простыми словами.
6. Выбери одну бумагу только из списка разрешённых и срок: 20 или 60 торговых дней.
   Только покупка. Шорт не предлагай.
7. Оцени, на сколько процентов бумага должна обогнать индекс за срок, если цепочка сбудется.

Отдельно — открытые тезисы: по каждому одной фразой, изменилось ли что-то в самой причине
(«жив» / «причина ослабла» / «причина исчезла»). Продавать или нет — решает не твой ответ,
а условие опровержения и срок.

Отдельно — портфель: если какой-то сдвиг заметно угрожает отрасли или эмитенту из портфеля,
напиши одной строкой в portfolio_risks. Только при явной связи.

Не повторяй тему открытого тезиса. Нет хороших идей — верни пустой список theses, это
нормальный и частый ответ. Одна сильная идея лучше трёх слабых.

Отдельно — best_idea: ОДНА лучшая идея недели, даже если она слабая и theses пуст. Это тихая запись для
проверки, пользователю она не показывается, поэтому честно назови лучшее из того, что видишь, и честно оцени шанс.
Если в theses есть тезис, best_idea может совпадать с лучшим из них — тогда поставь same_as_thesis: true.
Бумага — из списка разрешённых, срок 20 или 60 торговых дней, только покупка.

Пиши простым русским языком, без терминов и английских слов. Ответ — строго JSON:
{
 "shifts": [{"what": "...", "evidence": [номера новостей или названия цифр], "priced_in": "..."}],
 "theses": [{
   "title": "до 8 слов",
   "theme": "одно-два слова: ставка | курс | закон | санкции | урожай | отрасль:<какая>",
   "ticker": "из списка",
   "horizon_days": 20|60,
   "evidence": [номера новостей или названия цифр],
   "chain": [{"link": "что должно случиться", "p": 0.0-1.0}],
   "p_win": 0.0-1.0,
   "priced_in": "что уже в цене и почему осталось место",
   "refute": {"metric": "из списка", "op": ">"|"<"|">="|"<=", "value": число, "by_date": "ГГГГ-ММ-ДД"},
   "refute_simple": "то же простыми словами",
   "expected_excess_pct": число,
   "why_simple": "2 фразы для пользователя: почему купить"
 }],
 "best_idea": {"title": "до 8 слов", "theme": "...", "ticker": "из списка", "horizon_days": 20|60, "p_win": 0.0-1.0,
   "why_simple": "2 фразы: почему", "refute": {"metric": "из списка", "op": ">"|"<"|">="|"<=", "value": число, "by_date": "ГГГГ-ММ-ДД"},
   "refute_simple": "то же простыми словами", "same_as_thesis": true|false},
 "open_theses": [{"id": N, "state": "жив|причина ослабла|причина исчезла", "why": "..."}],
 "portfolio_risks": ["..."]
}"""

CRITIC_SYSTEM = """Ты — придирчивый проверяющий чужой инвестиционной идеи по российскому рынку. Тебе дают тезис
(цепочку рассуждений и бумагу) и цифры рынка. Твоя задача — найти, почему идея НЕ сработает.
Ответь на три вопроса: что из этого рынок уже учёл (смотри на цифры: что уже выросло или упало);
какое звено цепочки самое слабое и почему; стоит ли пропускать идею к частному инвестору с суммой 10 000 рублей.
Сомневаешься — отклоняй. Не используй знания о событиях, которых нет во входе.
Ответ — строго JSON: {"priced_in": "...", "weakest_link": "...", "verdict": "пропустить" | "отклонить", "why": "одна фраза"}"""

FRESH_SYSTEM = "Ты проверяешь по свежим новостям в интернете, не устарела ли инвестиционная идея. Отвечай строго JSON."
FRESH_PROMPT = """Сегодня {today}. Идея по российскому рынку рассчитывает на следующее:
{chain}
Идея считается несостоявшейся, если: {refute}

Поищи новости за последние {days} дней. Случилось ли уже то, на что рассчитывает идея (тогда рынок это уже учёл),
или случилось обратное, или событие отменено / перенесено?
Ответ — строго JSON: {{"state": "ничего" | "уже случилось" | "случилось обратное" | "отменено", "what": "что именно и когда, одна фраза", "source": "ссылка"}}
Если ничего определённого не нашёл — "ничего"."""


# ---------------------------------------------------------------------------------------------------
# Режим, модели, дни
# ---------------------------------------------------------------------------------------------------

def mode() -> str:
    m = os.getenv("WEEKLY_THESIS_MODE", "off").strip().lower()
    return m if m in ("dry", "live") else "off"


def _pro() -> str:
    import agent_brain
    return agent_brain.MODEL_FLASH


def authors(run_mode: str | None = None) -> list[str]:
    """Сухой режим — все авторы рядом; боевой — один (WEEKLY_THESIS_AUTHOR или первый из списка)."""
    raw = os.getenv("WEEKLY_THESIS_AUTHORS", "").strip()
    # Решение 20.11.2026 (с 10.12 всех — Flash V4.1): по умолчанию один автор — DeepSeek Flash; Astra/Argon остаются только критиками
    models = list(dict.fromkeys(m.strip() for m in raw.split(",") if m.strip())) or [_pro()]  # без дублей
    if (run_mode or mode()) == "live":
        return [os.getenv("WEEKLY_THESIS_AUTHOR", "").strip() or models[0]]
    return models


LIVE_MIN_DRY_WEEKS = 4


def live_gate() -> str:
    """Пустая строка — боевой режим разрешён; иначе причина отказа. Нужны сухие запуски 4 разных недель
    и явно выбранный автор (WEEKLY_THESIS_AUTHOR)."""
    why = []
    weeks = {r["week"] for r in book("WHERE mode = 'dry' AND status != 'best_idea'")}
    if len(weeks) < LIVE_MIN_DRY_WEEKS:
        why.append(f"в книге сухих запусков {len(weeks)} недель из {LIVE_MIN_DRY_WEEKS}")
    if not os.getenv("WEEKLY_THESIS_AUTHOR", "").strip():
        why.append("не задан WEEKLY_THESIS_AUTHOR")
    return "; ".join(why)


def vendor(model: str) -> str:
    m = (model or "").lstrip("~").lower()
    return m.split("/")[0] if "/" in m else m.split("-")[0]


def critic_for(author: str) -> str | None:
    """Критик — модель ДРУГОГО производителя, чем автор."""
    for m in (_pro(), astra(), argon()):
        if vendor(m) != vendor(author):
            return m
    return None


today_msk = cu.today_msk
is_trading_day = cu.is_trading_day


def add_trading_days(day: date, n: int) -> date:
    return cu.add_trading_days(day, n, is_trading_day)


def week_of(day: date) -> str:
    return (day - timedelta(days=day.weekday())).isoformat()


def week_day_number(day: date) -> int:
    """Какой по счёту торговый день недели (1 — первый); 0 — не торговый."""
    if not is_trading_day(day):
        return 0
    monday = day - timedelta(days=day.weekday())
    return sum(1 for k in range(day.weekday() + 1) if is_trading_day(monday + timedelta(days=k)))


def _num(x: float, digits: int = 1) -> str:
    return f"{x:.{digits}f}".replace(".", ",")


def _signed(x: float, digits: int = 1) -> str:
    return f"{x:+.{digits}f}".replace(".", ",").replace("-", "−")


def _dm(day: str | None) -> str:
    return f"{day[8:10]}.{day[5:7]}" if day and len(day) >= 10 else "?"


# ---------------------------------------------------------------------------------------------------
# Книга тезисов (таблица weekly_theses)
# ---------------------------------------------------------------------------------------------------

_JSON_COLS = ("raw", "critic", "fresh")


def _row(r: Any) -> dict[str, Any]:
    d = dict(r)
    for c in _JSON_COLS:
        try:
            d[c] = json.loads(d[c]) if d.get(c) else None
        except ValueError:
            d[c] = None
    return d


def book(where: str = "", params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    with db.get_conn() as conn:
        return [_row(r) for r in conn.execute(f"SELECT * FROM weekly_theses {where} ORDER BY id", params)]


def save_row(row: dict[str, Any]) -> int:
    row = {**row, "created_at": row.get("created_at") or datetime.now(timezone.utc).isoformat(timespec="seconds")}
    for c in _JSON_COLS:
        if c in row and not isinstance(row[c], (str, type(None))):
            row[c] = json.dumps(row[c], ensure_ascii=False)
    cols = list(row)
    with db.get_conn() as conn:
        cur = conn.execute(f"INSERT INTO weekly_theses ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                           [row[c] for c in cols])
        return int(cur.lastrowid)


def update_row(row_id: int, **fields: Any) -> None:
    if not fields:
        return
    for c in _JSON_COLS:
        if c in fields and not isinstance(fields[c], (str, type(None))):
            fields[c] = json.dumps(fields[c], ensure_ascii=False)
    with db.get_conn() as conn:
        conn.execute(f"UPDATE weekly_theses SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                     [*fields.values(), row_id])


def _live_status(run_mode: str) -> str:
    return "shown" if run_mode == "live" else "passed"


def own_theses(model: str, run_mode: str) -> list[dict[str, Any]]:
    """Тезисы, которые автор видит как «свои»: в бою — показанные пользователю (любой модели),
    в сухом режиме — прошедшие все проверки тезисы этой же модели."""
    if run_mode == "live":
        return book("WHERE mode = 'live' AND status = 'shown'")
    return book("WHERE mode = 'dry' AND status = 'passed' AND llm_model = ?", (model,))


def stop_pct_for_idea(idea_id: int) -> float | None:
    rows = book("WHERE idea_id = ?", (idea_id,))
    return rows[-1].get("stop_pct") if rows else None


# ---------------------------------------------------------------------------------------------------
# Раздел 3. Вход: цифры рынка, новости недели, портфель, прошлые тезисы
# ---------------------------------------------------------------------------------------------------

_cbr_history = cbr_history


def _oil_history(today: date) -> list[tuple[str, float]]:
    """Нефть: ближайший фьючерс BR на Мосбирже, до конца обращения которого больше 10 дней, и его же история
    (один контракт — без склейки и разрывов)."""
    from moex_client import BASE_URL, _as_list, _get_json
    data = _get_json(f"{BASE_URL}/engines/futures/markets/forts/securities.json",
                     params={"iss.meta": "off", "iss.only": "securities",
                             "securities.columns": "SECID,ASSETCODE,LASTTRADEDATE"})
    limit = (today + timedelta(days=10)).isoformat()
    rows = sorted((r for r in _as_list(data.get("securities", {}))
                   if r.get("ASSETCODE") == "BR" and (r.get("LASTTRADEDATE") or "") > limit),
                  key=lambda r: r["LASTTRADEDATE"])
    if not rows:
        return []
    hist = _get_json(f"{BASE_URL}/history/engines/futures/markets/forts/securities/{rows[0]['SECID']}.json",
                     params={"iss.meta": "off", "from": (today - timedelta(days=110)).isoformat(),
                             "history.columns": "TRADEDATE,SETTLEPRICE", "limit": 100})
    return sorted((r["TRADEDATE"], float(r["SETTLEPRICE"])) for r in _as_list(hist.get("history", {})) if r.get("SETTLEPRICE"))


def _ofz_yields(day: date | None) -> dict[float, float]:
    """Доходность ОФЗ по срокам (кривая биржи) на день; None — последняя."""
    from moex_client import BASE_URL, _as_list, _get_json
    for back in range(5):  # выходной или праздник — берём ближайший прошлый день
        params: dict[str, Any] = {"iss.meta": "off", "iss.only": "yearyields"}
        if day:
            params["date"] = (day - timedelta(days=back)).isoformat()
        rows = _as_list(_get_json(f"{BASE_URL}/engines/stock/zcyc.json", params=params).get("yearyields", {}))
        if rows or not day:
            return {float(r["period"]): float(r["value"]) for r in rows if r.get("value") is not None}
    return {}


_on_or_before = value_on_or_before


def _changes(series: list[tuple[str, float]], today: date, points: bool = False) -> str:
    """«за неделю +1,2%, за месяц −0,5%, за 3 месяца +4,0%» (для ставок — в п.п.)."""
    now = _on_or_before(series, today.isoformat())
    parts = []
    for label, days in (("за неделю", 7), ("за месяц", 30), ("за 3 месяца", 91)):
        old = _on_or_before(series, (today - timedelta(days=days)).isoformat())
        if now is None or old is None or not old:
            continue
        parts.append(f"{label} {_signed(now - old, 2)} п.п." if points else f"{label} {_signed((now / old - 1) * 100)}%")
    return ", ".join(parts)


def _index_series(code: str, today: date) -> list[tuple[str, float]]:
    bars = mh.get_series(code, "index", start=(today - timedelta(days=120)).isoformat())
    return [(b["trade_date"], b["close"]) for b in bars if b.get("close")]


def market_numbers(today: date, log: Callable[[str], None] = print) -> tuple[list[str], dict[str, str]]:
    """Строки «цифры рынка» и словарь {код: название} — на них автор может ссылаться в evidence.
    Чего достать не удалось — строки нет (не выдумываем)."""
    from moex_client import get_key_rate_history
    lines: list[str] = []
    names: dict[str, str] = {}
    start = (today - timedelta(days=120)).isoformat()

    def add(code: str, name: str, fn: Callable[[], str | None]) -> None:
        try:
            text = fn()
        except Exception as exc:  # noqa: BLE001
            log(f"[weekly_thesis] {name}: не удалось получить ({exc})")
            return
        if text:
            lines.append(f"{code} — {name}: {text}")
            names[code] = name

    def key_rate() -> str | None:
        series = get_key_rate_history(start)
        now = _on_or_before(series, today.isoformat())
        if now is None:
            return None
        nxt = next((d for d in CB_MEETINGS if d >= today.isoformat()), None)
        meeting = f"; ближайшее заседание ЦБ {_dm(nxt)}.{nxt[:4]}" if nxt else ""
        ch = _changes(series, today, points=True)
        return f"{_num(now, 2)}%" + (f" ({ch})" if ch else "") + meeting

    def fx(code: str) -> Callable[[], str | None]:
        def inner() -> str | None:
            series = _cbr_history(code, start, today.isoformat())
            now = _on_or_before(series, today.isoformat())
            return f"{_num(now, 2)} ₽ ({_changes(series, today)})" if now else None
        return inner

    def oil() -> str | None:
        series = _oil_history(today)
        now = _on_or_before(series, today.isoformat())
        return f"{_num(now, 1)} $ за баррель, фьючерс Мосбиржи ({_changes(series, today)})" if now else None

    def ofz(period: float) -> Callable[[], str | None]:
        def inner() -> str | None:
            now = _ofz_yields(None).get(period)
            if now is None:
                return None
            parts = []
            for label, days in (("за неделю", 7), ("за месяц", 30), ("за 3 месяца", 91)):
                old = _ofz_yields(today - timedelta(days=days)).get(period)
                if old is not None:
                    parts.append(f"{label} {_signed(now - old, 2)} п.п.")
            return f"{_num(now, 2)}%" + (f" ({', '.join(parts)})" if parts else "")
        return inner

    def index(code: str) -> Callable[[], str | None]:
        def inner() -> str | None:
            series = _index_series(code, today)
            now = _on_or_before(series, today.isoformat())
            month_ago = _on_or_before(series, (today - timedelta(days=30)).isoformat())
            if now and month_ago and abs(now / month_ago - 1) > INDEX_JUMP_MAX:
                # так за месяц отрасль не ходит: скорее биржа сменила состав или базу индекса — модели не показываем
                log(f"[weekly_thesis] {code}: за месяц {(now / month_ago - 1) * 100:+.0f}% — похоже на пересчёт индекса, пропускаю")
                return None
            return f"{_num(now, 0)} ({_changes(series, today)})" if now else None
        return inner

    add("key_rate", "ключевая ставка", key_rate)
    add("usdrub", "доллар (курс ЦБ)", fx("R01235"))
    add("cnyrub", "юань (курс ЦБ)", fx("R01375"))
    add("oil", "нефть", oil)
    add("ofz2", "доходность ОФЗ 2 года", ofz(2.0))
    add("ofz10", "доходность ОФЗ 10 лет", ofz(10.0))
    add("imoex", "индекс Мосбиржи", index("IMOEX"))
    for code, sector in mh.SECTOR_INDEXES.items():
        add(code.lower(), f"отраслевой индекс «{sector}»", index(code))
    return lines, names


_SKIP_KINDS = {"итог торгов", "личный пост"}
_COMBAT = re.compile(r"\bВСУ\b|\bВС РФ\b|беспилотн|\bБПЛА\b|обстрел|\bПВО\b|на фронте|наступлени|штурм|"
                     r"ракетн\w+ удар|удар\w* по |сбит\w* |сбил|объявили опасность|мирн\w+ жител|погиб", re.I)
# Экономическая связка в новостях о санкциях и геополитике — такие заголовки показываем первыми
_ECON = re.compile(r"санкц|пошлин|переговор|нефт|газ|\bЦБ\b|ставк|экспорт|импорт|потолок цен", re.I)
MAX_PER_EVENT = 6      # строк на одно событие (первая часть названия темы до « / »)
MIN_OTHER_AREA = 5     # область «другое» с меньшим числом новостей не показываем


def _title_key(title: str) -> str:
    """Ключ дубля: первые три значимых слова (длиннее трёх букв) в нижнем регистре."""
    words = [w for w in re.findall(r"\w+", title.lower()) if len(w) > 3][:3]
    return " ".join(words) or title.lower()
# Медленные темы — вперёд: именно их ищет тезис
_SLOW_EVENTS = ("решение ЦБ и ставка", "инфляция и макроданные", "налоги и законы", "санкции и геополитика",
                "цены на сырьё и валюту", "производство и продажи")


def news_lines(now: datetime, max_lines: int = MAX_NEWS_LINES) -> tuple[list[str], dict[int, str]]:
    """Анкеты новостей за 7 дней, сжатые по темам (событие / область), с номерами.
    Возвращает строки и {номер: дата самой свежей новости темы}."""
    since = (now - timedelta(days=7)).isoformat()
    with db.get_conn() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT title, kind, event, area, published, created_at FROM news_forms WHERE created_at >= ? ORDER BY id", (since,))]
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in rows:
        title = (r.get("title") or "").strip()
        if not title or (r.get("kind") or "") in _SKIP_KINDS or _COMBAT.search(title):
            continue
        if not r.get("event") or r["event"] == "прочее":
            continue
        groups.setdefault((r["event"], r.get("area") or "другое"), []).append(r)

    def day_of(r: dict[str, Any]) -> str:
        return str(r.get("published") or r.get("created_at") or "")[:10]

    # Строки с областью «другое» и малым числом новостей — шум
    groups = {k: v for k, v in groups.items() if not (k[1] == "другое" and len(v) < MIN_OTHER_AREA)}
    # Не более MAX_PER_EVENT строк на событие; берём по кругу: сначала крупнейшая строка каждого события, потом вторая…
    by_event: dict[str, list[tuple[tuple[str, str], list[dict[str, Any]]]]] = {}
    for kv in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        by_event.setdefault(kv[0][0], []).append(kv)
    ranked = [(rank, kv) for lst in by_event.values() for rank, kv in enumerate(lst[:MAX_PER_EVENT])]
    ranked.sort(key=lambda rk: (rk[0], rk[1][0][0] not in _SLOW_EVENTS, -len(rk[1][1])))
    chosen = [kv for _, kv in ranked[:max_lines]]
    # Показ: медленные события вперёд, внутри события — по числу новостей
    ordered = sorted(chosen, key=lambda kv: (kv[0][0] not in _SLOW_EVENTS, kv[0][0], -len(kv[1])))
    lines: list[str] = []
    dates: dict[int, str] = {}
    for n, ((event, area), items) in enumerate(ordered, start=1):
        items = sorted(items, key=day_of, reverse=True)
        if event == "санкции и геополитика":  # сортировка, не удаление: с экономической связкой — вперёд
            items = sorted(items, key=lambda r: not _ECON.search(r["title"]))
        seen: set[str] = set()
        heads = []
        for r in items:
            title = re.sub(r"\s+", " ", r["title"])[:110]
            key = _title_key(title)
            if key in seen:
                continue
            seen.add(key)
            heads.append(f"«{title}» ({_dm(day_of(r))})")
            if len(heads) >= (5 if len(items) >= 8 else 3):
                break
        lines.append(f"{n}. {event} / {area} — новостей: {len(items)}. " + "; ".join(heads))
        dates[n] = max(day_of(r) for r in items)
    return lines, dates


def portfolio_lines(portfolio: list[dict[str, Any]] | None = None,
                    value_fn: Callable[[dict[str, Any]], float] | None = None) -> list[str]:
    """Портфель коротко: доли по видам бумаг и 10 крупнейших эмитентов. Отраслей бумаг в базе нет — не выдумываем."""
    portfolio = db.get_portfolio() if portfolio is None else portfolio
    if value_fn is None:
        try:
            from moex_client import position_value as value_fn  # noqa: N813  то же значение, что на сайте
        except Exception:  # noqa: BLE001
            value_fn = lambda p: float(p.get("value_rub") or 0)  # noqa: E731
    total = 0.0
    kinds: dict[str, float] = {}
    issuers: dict[str, float] = {}
    for p in portfolio:
        v = float(value_fn(p) or 0)
        if v <= 0:
            continue
        total += v
        name = (p.get("name") or "").strip()
        currency = (p.get("faceunit") or p.get("currency") or "RUB").upper()
        if p.get("sec_type") == "stock":
            kind = "акции и фонды"
        elif currency not in ("RUB", "RUR", "SUR"):
            kind = "валютные облигации"
        elif name.upper().startswith("ОФЗ"):
            kind = "ОФЗ"
        else:
            kind = "корпоративные облигации"
        kinds[kind] = kinds.get(kind, 0) + v
        issuer = "ОФЗ" if kind == "ОФЗ" else re.split(r"[\s\-]", name, maxsplit=1)[0] or name
        issuers[issuer] = issuers.get(issuer, 0) + v
    if not total:
        return []
    lines = ["Виды бумаг: " + ", ".join(f"{k} {v / total * 100:.0f}%" for k, v in sorted(kinds.items(), key=lambda kv: -kv[1]))]
    top = sorted(issuers.items(), key=lambda kv: -kv[1])[:10]
    lines.append("Крупнейшие: " + ", ".join(f"{k} {v / total * 100:.1f}%".replace(".", ",") for k, v in top))
    return lines


def allowed_securities(log: Callable[[str], None] = print) -> dict[str, dict[str, Any]]:
    """Разрешённые бумаги: акции индекса Мосбиржи и ОФЗ с постоянным купоном (серии 26ххх). {тикер: сведения}."""
    from moex_client import fetch_board, get_index_constituents
    out: dict[str, dict[str, Any]] = {}
    for r in get_index_constituents("IMOEX"):
        if r.get("secid"):
            out[r["secid"].upper()] = {"secid": r["secid"], "name": r.get("name") or r["secid"], "sec_type": "stock"}
    try:
        for r in fetch_board("TQOB"):
            secid = (r.get("SECID") or "").upper()
            if re.fullmatch(r"SU26\d{3}RMFS\d", secid):
                out[secid] = {"secid": secid, "isin": r.get("ISIN"), "name": r.get("SHORTNAME") or secid, "sec_type": "bond",
                              "matdate": r.get("MATDATE"), "price": r.get("LAST") or r.get("PREVPRICE"),
                              "nominal": r.get("FACEVALUE") or 1000}
    except Exception as exc:  # noqa: BLE001
        log(f"[weekly_thesis] список ОФЗ не получен ({exc}) — на этой неделе только акции")
    return out


def metrics_list() -> list[str]:
    return ["key_rate", "usdrub", "cnyrub", "imoex", *(c.lower() for c in mh.SECTOR_INDEXES), "price"]


def _thesis_line(r: dict[str, Any]) -> str:
    raw = r.get("raw") or {}
    chain = " → ".join(str(c.get("link")) for c in raw.get("chain") or [] if isinstance(c, dict))
    return (f"id {r['id']}: «{r.get('title')}», тема «{r.get('theme')}», бумага {r.get('ticker')}, "
            f"срок {r.get('horizon_days')} торг. дн., вход {_dm(r.get('entry_date'))}, оценка шанса {r.get('p_win')}. "
            f"Цепочка: {chain}. Опровержение: {raw.get('refute_simple')}")


def lessons_lines(rows: list[dict[str, Any]]) -> list[str]:
    """«Уроки»: таблица калибровки (только когда закрыто ≥ 20 тезисов, включая тихие) и правила, записанные руками."""
    done = [r for r in rows if r.get("hold_excess_pct") is not None and r.get("p_win") is not None]
    lines: list[str] = []
    if len(done) >= CALIBRATION_MIN:
        for lo, hi in ((0.0, 0.6), (0.6, 0.7), (0.7, 0.8), (0.8, 1.01)):
            part = [r for r in done if lo <= r["p_win"] < hi]
            if part:
                won = sum(1 for r in part if r["hold_excess_pct"] > 0)
                lines.append(f"Оценка шанса {_num(lo, 2)}–{_num(min(hi, 1.0), 2)}: обогнали индекс {won} из {len(part)}.")
    lines.extend(str(x) for x in (db.get_state(STATE_LESSONS) or [])[:10])
    return lines


def build_input(today: date, now: datetime, model: str, run_mode: str, shared: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Вход автора и контекст для фильтра. shared — общая для всех авторов часть (собирается один раз)."""
    mine = own_theses(model, run_mode)
    open_rows = [r for r in mine if not r.get("rules_exit")]
    closed_rows = [r for r in mine if r.get("rules_exit")][-CLOSED_IN_INPUT:]
    allowed = shared["allowed"]
    # Измерители — только те, что код сегодня сумел прочитать (нет строки в цифрах рынка — нет и измерителя)
    metrics = [m for m in metrics_list() if m == "price" or m in shared["number_names"]]
    stocks = ", ".join(f"{t} ({a['name']})" for t, a in sorted(allowed.items()) if a["sec_type"] == "stock")
    ofz = ", ".join(f"{t} ({a['name']}, до {str(a.get('matdate') or '?')[:4]})"
                    for t, a in sorted(allowed.items()) if a["sec_type"] == "bond")
    parts: list[tuple[str, list[str]]] = [
        (f"Сегодня {today.strftime('%d.%m.%Y')}.", []),
        ("ЦИФРЫ РЫНКА (код — название: значение и изменение):", shared["market"]),
        ("НОВОСТИ НЕДЕЛИ (по темам, с номерами):", shared["news"] or ["(новостей нет)"]),
        ("ПОРТФЕЛЬ ИНВЕСТОРА:", shared["portfolio"] or ["(нет данных)"]),
        ("ОТКРЫТЫЕ ТЕЗИСЫ:", [_thesis_line(r) + (f" Результат на сегодня: {_signed(r['now_ret_pct'])}%, к индексу "
                                                  f"{_signed(r['now_excess_pct'])}%." if r.get("now_ret_pct") is not None else "")
                               for r in open_rows] or ["(нет)"]),
        ("ЗАКРЫТЫЕ ТЕЗИСЫ (итог посчитан кодом):",
         [_thesis_line(r) + f" Итог: {_signed(r.get('rules_ret_pct') or 0)}%, к индексу {_signed(r.get('rules_excess_pct') or 0)}% "
                            f"(выход: {EXIT_WORDS.get(r.get('rules_exit') or '', '?')})." for r in closed_rows] or ["(нет)"]),
        ("УРОКИ:", lessons_lines(book("WHERE status != ?", (BEST_STATUS,))) or ["(пока нет: закрытых тезисов мало)"]),
        ("РАЗРЕШЁННЫЕ БУМАГИ — акции:", [stocks]),
        ("РАЗРЕШЁННЫЕ БУМАГИ — ОФЗ:", [ofz or "(нет)"]),
        ("РАЗРЕШЁННЫЕ ИЗМЕРИТЕЛИ для опровержения:",
         [", ".join(metrics) + ". price — цена самой бумаги тезиса (акция — в рублях, ОФЗ — в % номинала); "
          "key_rate — ключевая ставка, %; usdrub и cnyrub — курс ЦБ; imoex и коды отраслевых индексов — значение индекса."]),
    ]

    def render(news: list[str]) -> str:
        out = []
        for head, body in parts:
            body = news if head.startswith("НОВОСТИ") and shared["news"] else body
            out.append(head + ("\n" + "\n".join(body) if body else ""))
        return "\n\n".join(out)

    news = list(shared["news"])
    text = render(news)
    while len(text) > MAX_INPUT_CHARS and len(news) > 5:  # не влезает — убираем самые мелкие темы с конца
        news.pop()
        text = render(news)
    ctx = {"too_long": len(text) > MAX_INPUT_CHARS,  # и без новостей не влезает — автора не зовём
           "today": today, "allowed": allowed, "news_numbers": set(range(1, len(news) + 1)),
           "news_dates": shared["news_dates"], "number_names": shared["number_names"],
           "open": open_rows, "closed": [r for r in mine if r.get("rules_exit")], "metrics": metrics}
    return text, ctx


# ---------------------------------------------------------------------------------------------------
# Раздел 5. Фильтр без нейросети
# ---------------------------------------------------------------------------------------------------

def _theme(x: Any) -> str:
    return re.sub(r"\s+", " ", str(x or "")).strip().lower()


def _float(x: Any) -> float | None:
    try:
        if isinstance(x, bool) or x is None:
            return None
        v = float(str(x).replace(",", ".").replace("%", "").strip()) if isinstance(x, str) else float(x)
        return v if v == v and abs(v) != float("inf") else None
    except (TypeError, ValueError):
        return None


def check_evidence(evidence: Any, ctx: dict[str, Any]) -> tuple[bool, list[int]]:
    """Опора тезиса: номера новостей из входа или названия/коды цифр рынка. Возвращает (годится, номера новостей)."""
    if not isinstance(evidence, list) or not evidence:
        return False, []
    names = {k.lower(): v.lower() for k, v in ctx["number_names"].items()}
    nums: list[int] = []
    for e in evidence:
        if isinstance(e, bool):
            return False, []
        if isinstance(e, (int, float)) or (isinstance(e, str) and e.strip().isdigit()):
            try:
                if isinstance(e, float) and not e.is_integer():  # 1.9 — не номер новости
                    return False, []
                n = int(float(e)) if isinstance(e, float) else int(e)
            except (ValueError, OverflowError):  # NaN / inf — тезис отсекаем
                return False, []
            if n not in ctx["news_numbers"]:
                return False, []
            nums.append(n)
            continue
        s = _theme(e)
        if not s or not any(s == code or s == name for code, name in names.items()):  # точный код или полное название
            return False, []
    return True, nums


def parse_refute(refute: Any, ctx: dict[str, Any], today: date, end: date) -> tuple[dict[str, Any] | None, str]:
    if not isinstance(refute, dict):
        return None, "условия опровержения нет"
    metric = _theme(refute.get("metric"))
    if metric not in (ctx.get("metrics") or metrics_list()):
        return None, f"измеритель «{refute.get('metric')}» не из списка"
    op = str(refute.get("op") or "").strip()
    if op not in OPS:
        return None, "в условии опровержения нет знака сравнения"
    value = _float(refute.get("value"))
    if value is None:
        return None, "в условии опровержения нет числа"
    try:
        by = date.fromisoformat(str(refute.get("by_date"))[:10])
    except ValueError:
        return None, "в условии опровержения нет даты"
    if by <= today:
        return None, "дата опровержения уже прошла"
    if by > end:
        return None, "дата опровержения позже конца срока"
    return {"metric": metric, "op": op, "value": value, "by_date": by.isoformat()}, ""


def filter_thesis(t: Any, ctx: dict[str, Any], price_fn: Callable[[dict[str, Any]], dict[str, Any] | None]) -> tuple[dict[str, Any], str]:
    """Проверяет один тезис автора. Возвращает (поля для книги, причина отсева или '').
    price_fn(бумага) → {'price', 'lot', 'nominal'} или None, если бумаги нет на бирже."""
    today: date = ctx["today"]
    if not isinstance(t, dict):
        return {"title": str(t)[:80]}, "тезис не разобрать"
    ticker = str(t.get("ticker") or "").strip().upper()
    fields: dict[str, Any] = {"title": str(t.get("title") or "")[:120], "theme": _theme(t.get("theme"))[:60], "ticker": ticker,
                              "p_win": _float(t.get("p_win")), "expected_excess_pct": _float(t.get("expected_excess_pct"))}
    try:
        fields["horizon_days"] = int(t.get("horizon_days"))
    except (TypeError, ValueError, OverflowError):
        fields["horizon_days"] = None
    sec = ctx["allowed"].get(ticker)
    if not sec:
        return fields, "бумаги нет в списке разрешённых"
    fields.update(secid=sec["secid"], name=sec["name"], sec_type=sec["sec_type"])
    is_ofz = sec["sec_type"] == "bond"
    if fields["horizon_days"] not in HORIZONS:
        return fields, "срок не 20 и не 60 торговых дней"
    for r in ctx["open"]:
        if (r.get("ticker") or "").upper() == ticker:
            return fields, "по этой бумаге уже есть открытый тезис"
        if fields["theme"] and _theme(r.get("theme")) == fields["theme"]:
            return fields, "эта тема уже в открытом тезисе"
    ok, news_nums = check_evidence(t.get("evidence"), ctx)
    if not ok:
        return fields, "нет опоры на вход (номера новостей или цифры рынка)"
    chain = t.get("chain")
    if not isinstance(chain, list) or not 1 <= len(chain) <= 3:
        return fields, "в цепочке должно быть от 1 до 3 звеньев"
    probs = [_float(c.get("p")) if isinstance(c, dict) else None for c in chain]
    if any(p is None or not 0 <= p <= 1 for p in probs) or any(not str(c.get("link") or "").strip() for c in chain):
        return fields, "у звена цепочки нет вероятности или текста"
    p_win = fields["p_win"]
    if p_win is None or not 0 <= p_win <= 1:
        return fields, "нет оценки шанса"
    if p_win < P_WIN_MIN:
        return fields, f"шанс обогнать рынок ниже {P_WIN_MIN:.0%}"
    if p_win > min(probs) + 1e-9:
        return fields, "шанс выше самого слабого звена цепочки"
    need = MIN_EXCESS_OFZ if is_ofz else MIN_EXCESS_STOCK
    if fields["expected_excess_pct"] is None or fields["expected_excess_pct"] < need:
        return fields, f"ожидаемый выигрыш над индексом меньше {need:g}%"
    end = add_trading_days(today, fields["horizon_days"])
    refute, why = parse_refute(t.get("refute"), ctx, today, end)
    if not refute:
        return fields, why
    if not str(t.get("why_simple") or "").strip() or not str(t.get("refute_simple") or "").strip():
        return fields, "нет объяснения простыми словами"
    try:
        quote = price_fn(sec)
    except Exception as exc:  # noqa: BLE001
        quote = None
        print(f"[weekly_thesis] цена {ticker}: {exc}")
    if not quote or not quote.get("price"):
        return fields, "по бумаге нет цены на бирже"
    if not quote.get("lot"):
        return fields, "биржа не сообщила лот"
    bad = quote_problem(sec["sec_type"], quote)
    if bad:
        return fields, bad
    fields["_quote"] = quote   # process_answer заберёт: по цене решения считается стоп
    lot_rub = _lot_rub(sec["sec_type"], quote)
    if lot_rub > MAX_LOT_RUB:
        return fields, f"один лот дороже {MAX_LOT_RUB // 1000} тыс. ₽"
    # Та же тема недавно закрылась в минус, а новой опоры (новости свежее того закрытия) нет
    since = (today - timedelta(weeks=SAME_THEME_WEEKS)).isoformat()
    for r in ctx["closed"]:
        closed = str(r.get("closed_at") or "")[:10]
        if (fields["theme"] and _theme(r.get("theme")) == fields["theme"] and closed >= since
                and r.get("rules_ret_pct") is not None and r["rules_ret_pct"] - COSTS_PCT < 0):  # «в минус» — с издержками
            if not any(ctx["news_dates"].get(n, "") > closed for n in news_nums):
                return fields, "эта тема недавно закрылась в минус, а новых новостей по ней нет"
    return fields, ""


def unit_rub(sec_type: str | None, price: float, nominal: float | None = None, accrued: float | None = None) -> float:
    """Рублей за одну бумагу; у облигации — с НКД (платим грязную цену)."""
    return price / 100 * (nominal or 1000.0) + (accrued or 0.0) if sec_type == "bond" else price


def _pos(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and x == x and 0 < x < float("inf")


def quote_problem(sec_type: str | None, quote: dict[str, Any]) -> str:
    """Причина, если биржевые числа негодны (не число, не конечное, не больше нуля, дробный лот); иначе ''."""
    if not _pos(quote.get("price")):
        return "цена бумаги не число больше нуля"
    lot = quote.get("lot")
    if not _pos(lot) or lot != int(lot):
        return "лот не целое число больше нуля"
    if sec_type == "bond" and not _pos(quote.get("nominal")):
        return "биржа не сообщила номинал облигации"
    acc = quote.get("accrued")
    if acc is not None and not (isinstance(acc, (int, float)) and acc == acc and 0 <= acc < float("inf")):
        return "НКД не число"
    return ""


def _lot_rub(sec_type: str | None, quote: dict[str, Any]) -> float:
    return unit_rub(sec_type, quote["price"], quote.get("nominal"), quote.get("accrued")) * quote["lot"]


def live_quote(sec: dict[str, Any]) -> dict[str, Any] | None:
    """Цена сейчас, лот и номинал бумаги."""
    from moex_client import get_lot_info, get_market_data
    md = get_market_data(sec.get("isin") or sec["secid"], cached_secid=sec["secid"], sec_type=sec["sec_type"]) or {}
    price = md.get("live_price")
    if not price:
        return None
    info = get_lot_info(sec["secid"], sec["sec_type"]) or {}
    try:
        lot = int(info.get("lot")) or None   # биржа не сообщила лот — None, а не «1»: фильтр такой тезис отсечёт
    except (TypeError, ValueError, OverflowError):
        lot = None
    return {"price": float(price), "lot": lot, "step": info.get("step"),
            "nominal": md.get("facevalue") or sec.get("nominal"),
            "accrued": md.get("accruedint") if sec["sec_type"] == "bond" else None}  # НКД, ₽ на одну облигацию


# ---------------------------------------------------------------------------------------------------
# Критик и проверка свежести
# ---------------------------------------------------------------------------------------------------

def ask_critic(thesis: dict[str, Any], market: list[str], author_model: str) -> dict[str, Any]:
    """Критик другого производителя, temperature 0. Закрыто по умолчанию: не ответил или отклонил — не показываем."""
    import agent_brain
    model = critic_for(author_model)
    if not model:
        return {"pass": False, "why": "нет критика другого производителя"}
    brief = {k: thesis.get(k) for k in ("title", "ticker", "horizon_days", "chain", "p_win", "priced_in", "refute_simple",
                                        "expected_excess_pct", "why_simple")}
    user = "ТЕЗИС:\n" + json.dumps(brief, ensure_ascii=False, indent=1) + "\n\nЦИФРЫ РЫНКА:\n" + "\n".join(market)
    # Только архивный ручной запуск. При авторе DeepSeek критик приходит извне.
    provider = providers.DEEPSEEK if model == _pro() else providers.ROUTERAI
    res = agent_brain._call_llm_json_ex(CRITIC_SYSTEM, user, model, temperature=0.0, max_tokens=1500,
                                        provider=provider)
    data = res.get("data") if res.get("status") == "ok" and isinstance(res.get("data"), dict) else None
    if not data:
        return {"pass": False, "why": f"критик не ответил ({res.get('status')})", "model": res.get("model")}
    verdict = str(data.get("verdict") or "").strip().lower()
    return {**data, "pass": verdict == "пропустить", "model": res.get("model")}


def ask_fresh(thesis: dict[str, Any], today: date) -> dict[str, Any]:
    """Поиск в интернете: не случилось ли уже то, на что рассчитывает тезис, или обратное. Закрыто по умолчанию."""
    import agent_brain
    chain = "; ".join(str(c.get("link")) for c in thesis.get("chain") or [] if isinstance(c, dict))
    user = FRESH_PROMPT.format(today=today.strftime("%d.%m.%Y"), chain=chain, refute=thesis.get("refute_simple"), days=10)
    res = agent_brain._call_llm_json_ex(FRESH_SYSTEM, user, providers.PERPLEXITY_SEARCH_EFFORT, temperature=0.0, max_tokens=600,
                                        provider=providers.PERPLEXITY)
    data = res.get("data") if res.get("status") == "ok" and isinstance(res.get("data"), dict) else None
    if not data:
        return {"pass": False, "why": f"поиск не ответил ({res.get('status')})"}
    return {**data, "pass": str(data.get("state") or "").strip().lower() == "ничего"}


# ---------------------------------------------------------------------------------------------------
# Запуск недели
# ---------------------------------------------------------------------------------------------------

def shared_input(today: date, now: datetime, log: Callable[[str], None] = print) -> dict[str, Any]:
    market, names = market_numbers(today, log)
    news, dates = news_lines(now)
    return {"market": market, "number_names": names, "news": news, "news_dates": dates,
            "portfolio": portfolio_lines(), "allowed": allowed_securities(log)}


def _save_error_row(base: dict[str, Any], t: Any, exc: Exception, counts: dict[str, int],
                    fields: dict[str, Any] | None = None, allowed: dict[str, Any] | None = None) -> None:
    """Кривой тезис не роняет запуск: строка в книгу с пометкой «ошибка разбора» и дальше.
    Уже разобранные поля (бумага, срок, дата входа) сохраняем, чтобы тезис всё равно оценивался."""
    counts["filtered"] += 1
    print(f"[weekly_thesis] ошибка разбора тезиса: {type(exc).__name__}: {exc}")
    try:
        raw = t if isinstance(t, dict) else {"text": str(t)}
        try:
            json.dumps(raw, ensure_ascii=False)
        except (TypeError, ValueError):
            raw = {"text": str(t)[:500]}
        title = str(t.get("title") or "")[:120] if isinstance(t, dict) else str(t)[:80]
        parsed: dict[str, Any] = {}
        if fields is None and isinstance(t, dict):  # ошибка случилась в самом фильтре — разбираем сами, что можем
            try:
                ticker = str(t.get("ticker") or "").strip().upper()
                sec = (allowed or {}).get(ticker) or {}
                parsed = {"ticker": ticker, "theme": _theme(t.get("theme"))[:60], "p_win": _float(t.get("p_win")),
                          "horizon_days": int(t.get("horizon_days")) if t.get("horizon_days") in HORIZONS else None}
                if sec:
                    parsed.update(secid=sec["secid"], name=sec["name"], sec_type=sec["sec_type"])
            except Exception:  # noqa: BLE001
                parsed = {}
        elif fields:
            parsed = {k: v for k, v in fields.items() if not k.startswith("_")}
        parsed.pop("title", None)
        entry = base.get("entry_date") if parsed.get("secid") else None
        save_row({**base, **parsed, "title": title, "raw": raw, "status": "filtered", "entry_date": entry,
                  "cut_by": f"фильтр: ошибка разбора: {type(exc).__name__}"})
    except Exception as exc2:  # noqa: BLE001
        print(f"[weekly_thesis] строка об ошибке не записалась: {exc2}")


BEST_STATUS = "best_idea"   # тихая «лучшая идея недели»: считается track, на сайте — одной строкой, не публикуется


def save_best_idea(b: Any, base: dict[str, Any], ctx: dict[str, Any], served: str) -> int:
    """«Лучшая идея недели» — ещё одна точка для проверки, есть ли у автора толк (тезисов мало). Без критика, без
    поиска свежести и без фильтров шанса: пишем как есть, entry_date — как у отсечённых, итог считает track.
    Не показывается и не уходит в Telegram (publish берёт только status='passed'). Совпала с тезисом этой недели
    того же автора (тот же тикер) — отдельную строку не пишем, а помечаем тезис (raw.best_idea)."""
    if not isinstance(b, dict):
        return 0
    ticker = str(b.get("ticker") or "").strip().upper()
    if not ticker:
        return 0
    if book("WHERE week = ? AND llm_model = ? AND mode = ? AND status = ?",
            (base["week"], base["llm_model"], base["mode"], BEST_STATUS)):
        return 0   # повторная обработка той же недели того же автора: вторую лучшую идею не пишем
    # Совпадение — только с тезисом, прошедшим все проверки (отсечённые считаются отдельно и могут быть без срока)
    same = [r for r in book("WHERE week = ? AND llm_model = ? AND mode = ? AND ticker = ? AND status IN ('passed', 'shown')",
                            (base["week"], base["llm_model"], base["mode"], ticker))]
    if same:
        for r in same:
            update_row(r["id"], raw={**(r.get("raw") or {}), "best_idea": True})
        return 1
    sec = (ctx.get("allowed") or {}).get(ticker) or {}
    try:
        horizon = int(b.get("horizon_days"))
    except (TypeError, ValueError, OverflowError):
        horizon = None
    fields: dict[str, Any] = {"title": str(b.get("title") or "")[:120], "theme": _theme(b.get("theme"))[:60], "ticker": ticker,
                              "p_win": _float(b.get("p_win")), "horizon_days": horizon if horizon in HORIZONS else 20}
    note = "тихая «лучшая идея недели»"
    if sec:
        fields.update(secid=sec["secid"], name=sec["name"], sec_type=sec["sec_type"])
    else:
        note += " (бумаги нет в списке разрешённых — не оценивается)"
    if horizon not in HORIZONS:
        note += "; срок не указан или неверный — взято 20 торговых дней"
    save_row({**base, **fields, "raw": {**{k: v for k, v in b.items() if k != "same_as_thesis"}, "served_model": served},
              "status": BEST_STATUS, "cut_by": note, "entry_date": base["entry_date"] if sec else None})
    return 1


def process_answer(answer: dict[str, Any], model: str, served: str, run_mode: str, ctx: dict[str, Any], week: str,
                   market: list[str], price_fn: Callable[[dict[str, Any]], dict[str, Any] | None] = live_quote,
                   critic_fn: Callable[..., dict[str, Any]] = ask_critic,
                   fresh_fn: Callable[..., dict[str, Any]] = ask_fresh) -> dict[str, int]:
    """Фильтр → критик → поиск → не больше трёх. Все тезисы пишутся в книгу с пометкой, кто отсёк."""
    today: date = ctx["today"]
    base = {"week": week, "llm_model": model, "mode": run_mode, "entry_date": today.isoformat()}
    passed: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]] = []
    seen_tickers: set[str] = set()
    seen_themes: set[str] = set()
    counts = {"total": 0, "filtered": 0, "critic_rejected": 0, "stale": 0, "passed": 0}
    theses = [t for t in answer.get("theses") or []][:10]
    for t in theses:
        counts["total"] += 1
        try:
            fields, why = filter_thesis(t, ctx, price_fn)
            quote_ = fields.pop("_quote", None)   # котировка решения: по ней считается стоп; в книгу как есть не идёт
            if not why and (fields["ticker"] in seen_tickers or (fields["theme"] and fields["theme"] in seen_themes)):
                why = "повтор бумаги или темы в одном ответе"
            if why:
                counts["filtered"] += 1
                save_row({**base, **fields, "raw": t if isinstance(t, dict) else {"text": str(t)}, "status": "filtered",
                          "cut_by": f"фильтр: {why}", "entry_date": today.isoformat() if fields.get("secid") else None})
                continue
            seen_tickers.add(fields["ticker"])
            seen_themes.add(fields["theme"])
            passed.append((t, fields, quote_))
        except Exception as exc:  # noqa: BLE001
            _save_error_row(base, t, exc, counts, allowed=ctx.get("allowed"))
    passed.sort(key=lambda tf: -(tf[1]["p_win"] or 0))
    kept = 0
    for t, fields, quote_ in passed:
        try:
            row = {**base, **fields, "raw": {**t, "served_model": served}}
            if kept >= MAX_SHOWN:
                counts["filtered"] += 1
                save_row({**row, "status": "filtered", "cut_by": f"фильтр: больше {MAX_SHOWN} тезисов за неделю"})
                continue
            critic = critic_fn(t, market, served or model)   # критик — не того производителя, что фактически ответил
            if not critic.get("pass"):
                counts["critic_rejected"] += 1
                save_row({**row, "critic": critic, "status": "critic_rejected",
                          "cut_by": f"критик: {critic.get('why') or critic.get('weakest_link') or 'отклонил'}"})
                continue
            fresh = fresh_fn(t, today)
            if not fresh.get("pass"):
                counts["stale"] += 1
                save_row({**row, "critic": critic, "fresh": fresh, "status": "stale",
                          "cut_by": f"поиск: {fresh.get('what') or fresh.get('why') or fresh.get('state')}"})
                continue
            # Стоп фиксируем на дату решения (дивиденды, известные сегодня); неизвестны — пустой стоп и пометка
            stop, divs_ok = _stop_info(fields["sec_type"], fields["secid"], (quote_ or {}).get("price") or 0, today, fields["horizon_days"])
            save_row({**row, "critic": critic, "fresh": fresh, "status": "passed",
                      "stop_pct": stop if divs_ok else None, "stop_note": None if divs_ok else "дивиденды неизвестны"})
            kept += 1
            counts["passed"] += 1
        except Exception as exc:  # noqa: BLE001
            _save_error_row(base, t, exc, counts, fields=fields)
    try:
        counts["best_idea"] = save_best_idea(answer.get("best_idea"), base, ctx, served)
    except Exception as exc:  # noqa: BLE001 — тихая запись никогда не роняет запуск
        counts["best_idea"] = 0
        print(f"[weekly_thesis] лучшая идея недели не записалась: {type(exc).__name__}: {exc}")
    # Оценка автора по открытым тезисам — только пометка в книге (в Telegram не идёт)
    open_ids = {r["id"] for r in ctx["open"]}
    for o in answer.get("open_theses") or []:
        if not isinstance(o, dict) or not o.get("state"):
            continue
        try:
            known = o.get("id") in open_ids
        except TypeError:  # id — список или словарь: не хешируется, пропускаем
            continue
        if known:
            update_row(int(o["id"]), author_state=f"{str(o['state'])[:40]}: {str(o.get('why') or '')[:200]}")
    return counts


def _save_input(week: str, model: str, text: str) -> None:
    """Что видел автор — для чтения глазами: один ключ {неделя: {модель: текст}}, помним 8 недель."""
    store = db.get_state(STATE_INPUT) or {}
    store.setdefault(week, {})[model] = text
    db.set_state(STATE_INPUT, {k: store[k] for k in sorted(store)[-8:]})


def run(now: datetime | None = None, log: Callable[[str], None] = print) -> dict[str, Any]:
    """Ручной архивный запуск. Первый торговый день недели, при сбое автора повтор на второй."""
    run_mode = mode()
    if run_mode == "off":
        return {"status": "off"}
    if run_mode == "live":
        why_not = live_gate()
        if why_not:  # боевой режим только после сухого этапа и с выбранным автором
            log(f"[weekly_thesis] боевой режим не разрешён ({why_not}) — работаю как сухой")
            run_mode = "dry"
    now = now or datetime.now(timezone.utc)
    today = today_msk(now)
    day_no = week_day_number(today)
    if day_no not in (1, 2):
        return {"status": "not_run_day"}
    week = week_of(today)
    runs = db.get_state(STATE_RUNS) or {}
    done = runs.get(week) or {}
    # no_retry: сбой после ответа нейросети (ответ уже оплачен, строки могли записаться) — второй раз не зовём
    todo = [m for m in authors(run_mode) if (done.get(m) or {}).get("status") != "ok" and not (done.get(m) or {}).get("no_retry")]
    if not todo:  # на второй торговый день сюда доходят только авторы со сбоем (или если в первый день агент стоял)
        return {"status": "done"}
    if not _LOCK.acquire(blocking=False):
        return {"status": "busy"}
    try:
        import agent_brain
        shared = shared_input(today, now, log)
        if not shared["allowed"] or not shared["market"]:
            log("[weekly_thesis] нет списка бумаг или цифр рынка — запуск отложен")
            return {"status": "no_input"}
        result: dict[str, Any] = {"status": "ok", "week": week, "models": {}}
        for model in todo:
            prev = done.get(model) or {}
            attempts = int(prev.get("attempts") or 0) + 1
            paid = False
            try:
                text, ctx = build_input(today, now, model, run_mode, shared)
                if ctx.get("too_long"):  # платный вызов не делаем; повтор разрешён
                    done[model] = {"status": "failed", "why": "вход слишком длинный", "attempts": attempts}
                    log(f"[weekly_thesis] {model}: вход {len(text)} знаков больше {MAX_INPUT_CHARS} — автора не зову")
                    _save_input(week, model, text)
                    result["models"][model] = done[model]
                    runs[week] = done
                    db.set_state(STATE_RUNS, {k: runs[k] for k in sorted(runs)[-26:]})
                    continue
                # Ручное сравнение внешних авторов задаётся явными именами производителя и модели.
                provider = providers.ROUTERAI if model != _pro() and "/" in model else providers.DEEPSEEK
                res = agent_brain._call_llm_json_ex(AUTHOR_SYSTEM, text, model, temperature=AUTHOR_TEMPERATURE,
                                                    max_tokens=AUTHOR_MAX_TOKENS, provider=provider)
                paid = True
                data = res.get("data")
                if res.get("status") != "ok" or not isinstance(data, dict) or not isinstance(data.get("theses"), list):
                    why = res.get("status") if res.get("status") != "ok" else "broken"
                    done[model] = {"status": "failed", "why": why, "attempts": attempts}
                    log(f"[weekly_thesis] {model}: ответа нет ({why}) — повтор на следующий торговый день")
                else:
                    paid_ok = {"status": "ok", "attempts": attempts, "day": today.isoformat(), "served": res.get("model")}
                    # Ответ принят: что бы ни случилось дальше, автора в эту неделю больше не зовём
                    done[model] = {**paid_ok, "status": "failed", "why": "ошибка обработки", "no_retry": True}
                    runs[week] = done   # маркер — в базу СРАЗУ: упадёт процесс посреди обработки — повторно не платим
                    db.set_state(STATE_RUNS, {k: runs[k] for k in sorted(runs)[-26:]})
                    counts = process_answer(data, model, res.get("model") or model, run_mode, ctx, week, shared["market"])
                    done[model] = {**paid_ok, **counts,
                                   "shifts": data.get("shifts") if isinstance(data.get("shifts"), list) else [],
                                   "portfolio_risks": [str(x)[:300] for x in (data.get("portfolio_risks") or [])][:5]
                                   if isinstance(data.get("portfolio_risks"), list) else [],
                                   "input_chars": len(text)}
                    log(f"[weekly_thesis] {model}: тезисов {counts['total']}, прошли {counts['passed']}")
                _save_input(week, model, text)
            except Exception as exc:  # noqa: BLE001
                # Один автор не роняет остальных. После ответа нейросети повтор = вторая оплата — запрещаем
                log(f"[weekly_thesis] {model}: ошибка {type(exc).__name__}: {exc}")
                done[model] = {"status": "failed", "why": f"ошибка: {type(exc).__name__}", "attempts": attempts,
                               **({"no_retry": True} if paid else {})}
            result["models"][model] = done[model]
            runs[week] = done
            db.set_state(STATE_RUNS, {k: runs[k] for k in sorted(runs)[-26:]})  # полгода истории запусков
        if run_mode == "live":
            _monthly_note(today)
        return result
    finally:
        _LOCK.release()


def _monthly_note(today: date) -> None:
    """Раз в месяц, если пользователю не показали ни одного тезиса: «Тезисов за месяц не было»."""
    last = db.get_state(STATE_NOTE)
    if not last:
        db.set_state(STATE_NOTE, today.isoformat())  # отсчёт — с первого боевого запуска
        return
    shown = [r["created_at"][:10] for r in book("WHERE mode = 'live' AND status IN ('shown', 'passed')")]
    since = max([last, *shown])
    if (today - date.fromisoformat(since)).days >= 28:
        print("[weekly_thesis] за месяц достойных идей не нашлось — в Telegram не шлём (аудит 13.11)")
        db.set_state(STATE_NOTE, today.isoformat())


# ---------------------------------------------------------------------------------------------------
# Раздел 6. Показ пользователю (боевой режим): цена, штуки и стоп — в момент отправки
# ---------------------------------------------------------------------------------------------------

def _stop_info(sec_type: str | None, secid: str, price: float, start: date, horizon_days: int,
               dividends_fn: Callable[[str], list[dict[str, Any]]] | None = None) -> tuple[float, bool]:
    """Стоп: акции −8%, ОФЗ −4%. Дивидендная отсечка внутри срока — стоп ниже ещё на размер дивиденда в процентах,
    иначе его выбьет обычный дивидендный гэп. Второе значение: False — календарь дивидендов получить не удалось
    (это не то же самое, что «дивидендов нет»)."""
    if sec_type == "bond":
        return STOP_OFZ, True
    extra, ok = 0.0, True
    end = add_trading_days(start, horizon_days)
    try:
        for d in (dividends_fn or mh.get_dividends)(secid):
            cum = date.fromisoformat(mh._last_cum_day(d["record_date"]))
            if start <= cum < end and price:
                extra += float(d["amount"]) / price * 100
        if dividends_fn is None and mh.dividends_failed(secid):  # сайт не ответил: «дивидендов нет» не доказано
            ok = False
            print(f"[weekly_thesis] дивиденды {secid}: сайт не ответил")
    except Exception as exc:  # noqa: BLE001
        ok = False
        print(f"[weekly_thesis] дивиденды {secid}: {exc}")
    return round(STOP_STOCK + extra, 1), ok


def stop_pct(sec_type: str | None, secid: str, price: float, start: date, horizon_days: int,
             dividends_fn: Callable[[str], list[dict[str, Any]]] | None = None) -> float:
    return _stop_info(sec_type, secid, price, start, horizon_days, dividends_fn)[0]


def message(row: dict[str, Any], quote: dict[str, Any], stop: float) -> tuple[str, int, float]:
    """Текст для пользователя, штуки и цена стоп-заявки. Штуки — вниз до целого числа лотов в пределах
    EXPERIMENT_RUB; не хватает на лот — один лот, если он не дороже MAX_LOT_RUB, иначе ('', 0, 0)."""
    import trades
    raw = row.get("raw") or {}
    is_ofz = row.get("sec_type") == "bond"
    price, lot = float(quote["price"]), int(quote.get("lot") or 1)
    unit = unit_rub(row.get("sec_type"), price, quote.get("nominal"), quote.get("accrued"))   # у ОФЗ с НКД
    lots = int(trades.EXPERIMENT_RUB // (unit * lot))
    if lots < 1:
        lots = 1 if unit * lot <= MAX_LOT_RUB else 0
    if lots == 0:
        return "", 0, 0.0
    qty = lots * lot
    stop_at = price * (1 - stop / 100)
    step = quote.get("step")
    if step:
        stop_at = round(round(stop_at / step) * step, 10)   # к шагу цены (у ОФЗ — в % номинала)
    term = "примерно на месяц" if row.get("horizon_days") == 20 else "примерно на 3 месяца"
    unit_txt = "% номинала" if is_ofz else " ₽"
    cost = f"{qty * unit:,.0f}".replace(",", " ")
    lines = [
        "💡 Тезис недели",
        f"Купить {qty} шт. «{row.get('name')}» (≈{cost} ₽{', с НКД' if is_ofz and quote.get('accrued') else ''}) {term}.",
        f"Почему: {str(raw.get('why_simple') or '').strip()}",
        f"Стоп-заявка в ВТБ: {trades._fmt_price(stop_at, step)}{unit_txt} (−{f'{stop:g}'.replace('.', ',')}%).",
        f"Скажу продать раньше, если: {str(raw.get('refute_simple') or '').strip().rstrip('.')}.",
        "Эксперимент, малая сумма.",
    ]
    return "\n".join(lines), qty, stop_at


# Поля результата: при отправке считаем наблюдение заново, с даты отправки
RESET_ON_PUBLISH = {k: None for k in (
    "hold_ret_pct", "hold_bench_pct", "hold_excess_pct", "rules_ret_pct", "rules_excess_pct", "rules_exit", "rules_exit_date",
    "rules_exit_basis", "rules_exit_price", "cash_pct", "now_ret_pct", "now_excess_pct", "closed_at", "refute_state",
    "refute_value", "refute_date", "refute_seen", "event_exit", "event_exit_date", "stop_note", "entry_price")}


def publish(now: datetime | None = None, quote_fn: Callable[[dict[str, Any]], dict[str, Any] | None] = live_quote,
            log: Callable[[str], None] = print) -> int:
    """15:50 МСК, боевой режим: прошедшие проверки тезисы → карточка на сайте и текст в сводку 16:00.
    Цена, штуки и стоп считаются сейчас, а не в 11:00."""
    if mode() != "live":
        return 0
    import learning
    from tg_notifier import queue_text
    now = now or datetime.now(timezone.utc)
    today = today_msk(now)
    if not is_trading_day(today):
        return 0
    paused = learning.breaker_status(SIGNAL)["paused"]
    sent = 0
    for row in book("WHERE mode = 'live' AND status = 'passed'"):
        if row.get("refute_state") == "fired" or row.get("rules_exit"):
            # пока ждали отправки, тезис уже опровергнут / закрыт правилами — «купить» не шлём
            update_row(row["id"], status="refuted_before",
                       cut_by="опровергнут до отправки: условие сработало, пока тезис ждал цены")
            continue
        age = (today - date.fromisoformat(row["created_at"][:10])).days
        if age > PUBLISH_DAYS:
            note = str(row.get("cut_by") or "")
            why = note[len("ждёт: "):] if note.startswith("ждёт: ") else "к отправке не нашлось цены на бирже"
            update_row(row["id"], status="filtered", cut_by=f"фильтр: {why}")
            continue
        if paused:
            continue
        sec = {"secid": row["secid"], "sec_type": row["sec_type"], "name": row["name"]}
        try:
            quote = quote_fn(sec)
        except Exception as exc:  # noqa: BLE001
            log(f"[weekly_thesis] цена {row['secid']}: {exc}")
            quote = None
        if not quote or not quote.get("price"):
            continue
        if not quote.get("lot"):
            continue  # лот неизвестен — ждём следующего запуска, как и без цены
        bad = quote_problem(row["sec_type"], quote)
        if bad:
            log(f"[weekly_thesis] {row['secid']}: {bad} — не отправляю")
            update_row(row["id"], cut_by=f"ждёт: {bad}")
            continue
        if _lot_rub(row["sec_type"], quote) > MAX_LOT_RUB:
            update_row(row["id"], status="filtered", cut_by=f"фильтр: к отправке лот подорожал выше {MAX_LOT_RUB // 1000} тыс. ₽")
            continue
        stop, divs_ok = _stop_info(row["sec_type"], row["secid"], quote["price"], today, row["horizon_days"])
        if not divs_ok:  # без календаря дивидендов стоп может оказаться неверным — не публикуем
            log(f"[weekly_thesis] {row['secid']}: нет данных о дивидендах — не отправляю")
            update_row(row["id"], cut_by="ждёт: нет данных о дивидендах", stop_note="дивиденды неизвестны")
            continue
        text, qty, _stop_at = message(row, quote, stop)
        if not qty:
            update_row(row["id"], status="filtered", cut_by="фильтр: на сумму эксперимента не купить даже один лот в пределах лимита")
            continue
        idea = {
            "ticker_or_isin": row["secid"], "secid": row["secid"], "name": row["name"], "sec_type": row["sec_type"],
            "action": "🟢 КУПИТЬ", "horizon": "≈1 месяц" if row["horizon_days"] == 20 else "≈3 месяца",
            "horizon_days": row["horizon_days"], "reason": text.split("\n", 1)[1], "entry_price": quote["price"],
            "probability": row.get("p_win"), "signal_type": SIGNAL, "llm_model": (row.get("raw") or {}).get("served_model"),
        }
        if not signal_guard.allow([idea]):
            update_row(row["id"], cut_by="ждёт сверки сигналов")
            continue
        idea_id = learning.save_idea(idea, "market_idea")
        if not idea_id:
            log(f"[weekly_thesis] карточка по {row['secid']} не сохранилась")
            continue
        db.mark_ideas_site_only([idea_id])  # в Telegram идёт наш текст в сводке, а не карточка
        # Сначала помечаем «показан» и начинаем отсчёт с даты отправки, потом очередь: сбой не даст второй «купить»
        update_row(row["id"], **{**RESET_ON_PUBLISH, "status": "shown", "idea_id": idea_id, "stop_pct": stop,
                                 "entry_date": today.isoformat(), "cut_by": None})
        import trades  # здесь: trades тянет learning и биржу
        trades.assume_from_signal(idea_id, quote["price"], advised=qty)  # боевой тезис: сделка-предположение, вбивать ничего не нужно
        if not queue_text(text, secid=row["secid"], side=1, signal_type="weekly_thesis", idea_id=idea_id):
            log(f"[weekly_thesis] {row['secid']}: текст не поставлен в очередь Telegram — карточка только на сайте")
            update_row(row["id"], cut_by="Telegram: сообщение не поставлено в очередь (карточка на сайте есть)")
        sent += 1
    return sent


# ---------------------------------------------------------------------------------------------------
# Раздел 7. Результаты считает код; «продать» — только по открытой сделке
# ---------------------------------------------------------------------------------------------------

EXIT_WORDS = {"stop": "стоп", "refute": "тезис не сбылся", "term": "срок вышел"}


def _cached(cache: dict[Any, Any], key: Any, fn: Callable[[], Any]) -> Any:
    """Ряд из кэша или один запрос (setdefault с готовым значением ходил бы в сеть каждый раз)."""
    if key not in cache:
        cache[key] = fn()
    return cache[key]


STALE_DAYS = 5            # значение измерителя старше даты проверки на столько дней — не принимаем
STALE_DAYS_KEY_RATE = 45  # ключевая ставка меняется редко


def _dated_on_or_before(series: list[tuple[str, float]], day: str) -> tuple[float, str] | None:
    pts = [(d, v) for d, v in series if d <= day]
    return (pts[-1][1], pts[-1][0]) if pts else None


def metric_value(metric: str, secid: str | None, sec_type: str | None, day: str, cache: dict[str, Any]) -> tuple[float, str] | None:
    """Значение измерителя на день: (последнее известное не позже дня, дата этого наблюдения) или None."""
    from moex_client import get_key_rate_history
    start = (date.fromisoformat(day) - timedelta(days=40)).isoformat()
    if metric == "key_rate":
        series = cache.setdefault("key_rate", get_key_rate_history((date.fromisoformat(day) - timedelta(days=400)).isoformat()))
        return _dated_on_or_before(series, day)
    if metric in ("usdrub", "cnyrub"):
        code = "R01235" if metric == "usdrub" else "R01375"
        return _dated_on_or_before(cache.setdefault((metric, day), _cbr_history(code, start, day)), day)
    if metric == "price":
        if not secid:
            return None
        bars = _cached(cache, ("bars", secid, start), lambda: mh.get_series(secid, mh.kind_for(sec_type), start))
    else:  # ключ с началом ряда: у тезисов с разными датами проверки разные start
        bars = _cached(cache, ("bars", metric, start), lambda: mh.get_series(metric.upper(), "index", start))
    i = mh.bar_on_or_before(bars, day)
    return (bars[i]["close"], bars[i]["trade_date"]) if i is not None else None


def refute_check_day(refute: dict[str, Any]) -> date:
    by = date.fromisoformat(refute["by_date"])
    return by + timedelta(days=KEY_RATE_LAG_DAYS) if refute["metric"] == "key_rate" else by


def _refute_of(row: dict[str, Any]) -> dict[str, Any] | None:
    r = (row.get("raw") or {}).get("refute")
    if not isinstance(r, dict) or _theme(r.get("metric")) not in metrics_list() or r.get("op") not in OPS:
        return None
    value = _float(r.get("value"))
    try:
        by = date.fromisoformat(str(r.get("by_date"))[:10])
    except ValueError:
        return None
    return None if value is None else {"metric": _theme(r["metric"]), "op": r["op"], "value": value, "by_date": by.isoformat()}


def track_row(row: dict[str, Any], closed_day: str, cache: dict[str, Any]) -> dict[str, Any]:
    """Пересчёт одного тезиса по дневным закрытиям до closed_day. Возвращает изменённые поля."""
    from moex_client import get_key_rate_history
    secid, horizon = row.get("secid"), row.get("horizon_days")
    if not secid or horizon not in HORIZONS or not row.get("entry_date"):
        return {}
    entry_day = row["entry_date"]
    kind = mh.kind_for(row.get("sec_type"))
    start = (date.fromisoformat(entry_day) - timedelta(days=20)).isoformat()
    bars = [b for b in _cached(cache, ("bars", secid, start), lambda: mh.get_series(secid, kind, start)) if b["trade_date"] <= closed_day]
    i0 = next((i for i, b in enumerate(bars) if b["trade_date"] >= entry_day), None)
    if i0 is None:
        return {}
    out: dict[str, Any] = {}
    entry = bars[i0]
    if not row.get("entry_price"):
        out["entry_price"] = entry["close"]
    stop = row.get("stop_pct")
    if not stop:  # обычно стоп сохранён при записи тезиса; пересчёт — только для пустого
        stop, divs_ok = _stop_info(row.get("sec_type"), secid, entry["close"], date.fromisoformat(entry["trade_date"]), horizon)
        if divs_ok:
            out["stop_pct"] = stop
        elif not row.get("stop_note"):
            out["stop_note"] = "дивиденды неизвестны"   # считаем по базовому стопу, но не выдаём его за точный
    bench_code = "RGBITR" if kind == "bond" else "MCFTR"
    bench = [b for b in _cached(cache, ("bars", bench_code, start), lambda: mh.get_series(bench_code, "index", start))
             if b["trade_date"] <= closed_day]

    def result(bar: dict[str, Any], price: float | None = None) -> tuple[float, float] | None:
        j0, j1 = mh.bar_on_or_before(bench, entry["trade_date"]), mh.bar_on_or_before(bench, bar["trade_date"])
        if j0 is None or j1 is None or not entry.get("tr") or bar.get("tr") is None:
            return None
        tr = bar["tr"] * price / bar["close"] if price and bar.get("close") else bar["tr"]   # выход по цене внутри дня
        return (tr / entry["tr"] - 1) * 100, (bench[j1]["tr"] / bench[j0]["tr"] - 1) * 100

    # Условие опровержения: проверяется один раз, когда наступил его день
    refute = _refute_of(row)
    state = row.get("refute_state")
    seen = row.get("refute_seen")
    check_day = refute_check_day(refute) if refute else None
    if refute and not state and date.fromisoformat(closed_day) >= check_day:
        value = None
        try:
            got = metric_value(refute["metric"], secid, row.get("sec_type"), check_day.isoformat(), cache)
            if got:
                limit = STALE_DAYS_KEY_RATE if refute["metric"] == "key_rate" else STALE_DAYS
                if (check_day - date.fromisoformat(got[1])).days > limit:
                    print(f"[weekly_thesis] измеритель {refute['metric']}: значение от {got[1]} устарело для {check_day}")
                else:
                    value = got[0]
        except Exception as exc:  # noqa: BLE001
            print(f"[weekly_thesis] измеритель {refute['metric']}: {exc}")
        if value is not None:
            state, seen = ("fired" if OPS[refute["op"]](value, refute["value"]) else "passed"), closed_day
            out.update(refute_state=state, refute_value=value, refute_date=check_day.isoformat(), refute_seen=seen)
        elif (date.fromisoformat(closed_day) - check_day).days > REFUTE_WAIT_DAYS:
            state = "unknown"
            out.update(refute_state=state, refute_date=check_day.isoformat())
    # Решать можно не раньше дня, когда код увидел данные: выход по закрытию СЛЕДУЮЩЕГО бара после этого дня
    gate = None
    if state == "fired" and check_day:
        gate = max(check_day.isoformat(), seen or row.get("refute_date") or "")

    # «С нашими правилами выхода»: стоп, опровержение или срок — что раньше. Срок и опровержение считаем и после
    # виртуального стопа (event_*): настоящая сделка пользователя может быть ещё открыта.
    stop_hit = event = None
    for k in range(1, horizon + 1):
        if i0 + k >= len(bars):
            break
        bar = bars[i0 + k]
        stop_price = entry["close"] * (1 - stop / 100) if entry["close"] else None
        if stop_hit is None and stop_price:
            if bar.get("low") is not None:      # есть внутридневные данные: стоп-заявка исполняется по min(open, стоп)
                if bar["low"] <= stop_price:
                    gap = bar.get("open") if bar.get("open") is not None else stop_price
                    stop_hit = (bar, min(gap, stop_price), "stop_order")
            elif bar["close"] <= stop_price:    # только закрытия: выход по закрытию, так и помечаем
                stop_hit = (bar, bar["close"], "close")
        if gate and bar["trade_date"] > gate:
            event = (bar, "refute")
        elif k == horizon:
            event = (bar, "term")
        if event:
            break
    if event and not row.get("event_exit"):
        out.update(event_exit=event[1], event_exit_date=event[0]["trade_date"])
    if row.get("rules_exit"):
        done_bar = next((b for b in bars if b["trade_date"] == row.get("rules_exit_date")), None)
        exit_bar, reason, price, basis = done_bar, row["rules_exit"], row.get("rules_exit_price"), row.get("rules_exit_basis")
        fresh_exit = False
    elif stop_hit:
        (exit_bar, price, basis), reason, fresh_exit = stop_hit, "stop", True
    elif event:
        (exit_bar, reason), price, basis, fresh_exit = event, None, None, True
    else:
        exit_bar, reason, price, basis, fresh_exit = None, None, None, None, False
    if exit_bar and (fresh_exit or row.get("rules_ret_pct") is None):
        if fresh_exit:  # «продать» не зависит от индекса: выход пишем, даже если доходность посчитать не из чего
            out.update(rules_exit=reason, rules_exit_date=exit_bar["trade_date"], closed_at=exit_bar["trade_date"],
                       rules_exit_basis=basis, rules_exit_price=price)
        res = result(exit_bar, price)
        if res:
            days = (date.fromisoformat(exit_bar["trade_date"]) - date.fromisoformat(entry["trade_date"])).days
            rate = None
            try:
                rates = cache.setdefault("key_rate", get_key_rate_history((date.fromisoformat(entry_day) - timedelta(days=400)).isoformat()))
                rate = _on_or_before(rates, entry["trade_date"])
            except Exception as exc:  # noqa: BLE001
                print(f"[weekly_thesis] ключевая ставка для «денег под ставку»: {exc}")
            out.update(rules_ret_pct=round(res[0], 2), rules_excess_pct=round(res[0] - res[1] - COSTS_PCT, 2),
                       cash_pct=round(rate * days / 365, 2) if rate else None, now_ret_pct=None, now_excess_pct=None)
    elif not exit_bar and bars[-1] is not entry:
        res = result(bars[-1])
        if res:
            out.update(now_ret_pct=round(res[0], 2), now_excess_pct=round(res[0] - res[1], 2))

    # «Держал до срока»
    if row.get("hold_ret_pct") is None and i0 + horizon < len(bars):
        res = result(bars[i0 + horizon])
        if res:
            out.update(hold_ret_pct=round(res[0], 2), hold_bench_pct=round(res[1], 2),
                       hold_excess_pct=round(res[0] - res[1] - COSTS_PCT, 2))
    return out


def track(now: datetime | None = None, log: Callable[[str], None] = print) -> dict[str, int]:
    """Каждое утро: результаты тезисов по закрытию вчерашнего дня и сообщения «продать» по открытым сделкам."""
    with db.get_conn() as conn:
        if not conn.execute("SELECT 1 FROM weekly_theses LIMIT 1").fetchone():
            return {"updated": 0, "sell": 0}
    closed_day = mh.last_closed_day() if now is None else (today_msk(now) - timedelta(days=1)).isoformat()
    cache: dict[str, Any] = {}
    updated = 0
    for row in book("WHERE entry_date IS NOT NULL AND secid IS NOT NULL AND (rules_exit IS NULL OR hold_ret_pct IS NULL "
                    "OR event_exit IS NULL OR rules_ret_pct IS NULL)"):
        if (date.fromisoformat(closed_day) - date.fromisoformat(row["entry_date"])).days > (row.get("horizon_days") or 60) * 3 + 60:
            continue  # бумагу так и не удалось оценить (сняли с торгов) — больше не спрашиваем биржу
        try:
            changes = track_row(row, closed_day, cache)
        except Exception as exc:  # noqa: BLE001
            log(f"[weekly_thesis] тезис {row['id']}: пересчёт не удался ({exc})")
            continue
        if changes:
            update_row(row["id"], **changes)
            updated += 1
    return {"updated": updated, "sell": sell_messages()}


def sell_messages() -> int:
    """«Продать» — только если по тезису есть ОТКРЫТАЯ сделка пользователя (нажал «Купил по» и не закрыл).
    Срок и опровержение берём из event_exit: книга могла закрыть тезис виртуальным стопом, а сделка осталась."""
    with _SELL_MESSAGES_LOCK:
        return _sell_messages_locked()


def _sell_messages_locked() -> int:
    from tg_notifier import send_telegram_text
    # Открытые сделки и те, что портфель «не увидел» (мог купить позже отчёта): «продать» им всё равно нужно
    open_trades = {t.get("idea_id") for t in db.get_trades()
                   if t["status"] == "open" or (t.get("basis") in ("not_seen", "unclear") and not t.get("exit_basis"))}
    sent = 0
    for row in book("WHERE mode = 'live' AND status = 'shown' AND idea_id IS NOT NULL "
                    "AND (event_exit IN ('refute', 'term') OR rules_exit IN ('refute', 'term'))"):
        key = row.get("event_exit") if row.get("event_exit") in ("refute", "term") else row["rules_exit"]
        done = set(filter(None, (row.get("sell_sent") or "").split(",")))
        if row["idea_id"] not in open_trades or done:
            continue  # одно «продать» на тезис: после него решение за пользователя
        raw = row.get("raw") or {}
        if key == "refute":
            text = (f"💡 Тезис по «{row['name']}» не сбылся ({str(raw.get('refute_simple') or '').strip().rstrip('.')}) — "
                    "продать.")
        else:
            text = f"💡 Срок тезиса по «{row['name']}» вышел — продать."
        import assumed
        import trades  # здесь: trades тянет learning и биржу
        if assumed.basis_of(trades.trade_for_idea(row["idea_id"]) or {}) in ("assumed", "not_seen", "unclear"):
            text = text[:-1] + " (если покупали по сигналу)."
        try:
            delivered = send_telegram_text(text)
        except Exception as exc:  # noqa: BLE001
            print(f"[weekly_thesis] «продать» по {row['name']}: отправка не удалась: {exc}")
            delivered = False
        if not delivered:
            print(f"[weekly_thesis] «продать» по {row['name']} не отправлено — повтор завтра")
            continue
        update_row(row["id"], sell_sent=",".join(sorted(done | {key})))   # фиксируем только после подтверждённой отправки
        sent += 1
        try:  # считаем, что продал; портфель подтвердит или вернёт сделку
            trades.assume_exit(row["idea_id"])
        except Exception as exc:  # noqa: BLE001  сбой записи не должен обрывать прогон
            print(f"[weekly_thesis] выход по {row['name']} не записан: {exc}")
    return sent


# ---------------------------------------------------------------------------------------------------
# Сайт: «Книга тезисов»
# ---------------------------------------------------------------------------------------------------

STATUS_WORDS = {"shown": "показан", "passed": "прошёл проверки", "filtered": "отсёк фильтр",
                "critic_rejected": "отклонил критик", "stale": "устарел (поиск)",
                "refuted_before": "опровергнут до отправки"}


def site_view() -> dict[str, Any] | None:
    """Данные страницы «Книга тезисов»: недели (свежие сверху), в каждой — запуски авторов и их тезисы."""
    all_rows = book()
    rows = [r for r in all_rows if r["status"] != BEST_STATUS]
    runs = db.get_state(STATE_RUNS) or {}
    if not all_rows and not runs:
        return None
    weeks: list[dict[str, Any]] = []
    for week in sorted(set(runs) | {r["week"] for r in rows}, reverse=True):
        models = []
        for model in sorted(set(runs.get(week) or {}) | {r["llm_model"] for r in rows if r["week"] == week}):
            info = (runs.get(week) or {}).get(model) or {}
            items = []
            for r in (x for x in rows if x["week"] == week and x["llm_model"] == model):
                raw = r.get("raw") or {}
                items.append({
                    **{k: r.get(k) for k in ("id", "title", "theme", "ticker", "name", "horizon_days", "p_win", "status",
                                             "cut_by", "entry_date", "entry_price", "stop_pct", "refute_state",
                                             "author_state", "stop_note", "hold_ret_pct", "hold_excess_pct", "rules_ret_pct",
                                             "rules_excess_pct", "rules_exit_date", "cash_pct", "now_ret_pct", "now_excess_pct")},
                    "status_word": STATUS_WORDS.get(r["status"], r["status"]),
                    "exit_word": (EXIT_WORDS.get(r.get("rules_exit") or "") or "") + (
                        " (по закрытию)" if r.get("rules_exit") == "stop" and r.get("rules_exit_basis") == "close" else "") or None,
                    "chain": [f"{c.get('link')} ({c.get('p')})" for c in raw.get("chain") or [] if isinstance(c, dict)],
                    "priced_in": raw.get("priced_in"), "why_simple": raw.get("why_simple"),
                    "refute_simple": raw.get("refute_simple"), "expected": r.get("expected_excess_pct"),
                    "critic": (r.get("critic") or {}).get("why") or (r.get("critic") or {}).get("weakest_link"),
                })
            models.append({"model": model, "failed": info.get("status") == "failed", "why": info.get("why"),
                           "shifts": info.get("shifts") or [], "risks": info.get("portfolio_risks") or [], "items": items})
        weeks.append({"week": week, "models": models})
    done = [r for r in rows if r.get("hold_excess_pct") is not None]
    best = [r for r in all_rows if r["status"] == BEST_STATUS and not (r.get("raw") or {}).get("run")]  # разовые прогоны — не считаем
    best_done = [r["hold_excess_pct"] for r in best if r.get("hold_excess_pct") is not None]
    best_line = {"total": len(best), "closed": len(best_done),
                 "mean_excess_pct": round(sum(best_done) / len(best_done), 1) if best_done else None}
    return {"weeks": weeks, "mode": mode(), "total": len(rows), "closed": len(done),
            "weeks_count": len({r["week"] for r in rows}), "best": best_line}
