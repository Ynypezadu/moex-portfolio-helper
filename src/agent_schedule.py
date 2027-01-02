"""Человекочитаемое расписание активных задач агента для диалога «План»."""
from __future__ import annotations

import calendar
from functools import lru_cache
import re
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

LOCAL_TZ = ZoneInfo("Asia/Yekaterinburg")
TIMEZONE_SHORT = "ЕКБ · МСК+2"
TIMEZONE_NOTE = "Время Екатеринбурга. Для Москвы вычтите два часа."

_WD_S = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
_WD_F = ("Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье")
_MONTHS = (
    "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
    "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
)
_CYR_RE = re.compile(r"[А-Яа-яЁё]")
_SECTIONS = (
    ("intervals", "В течение дня", "intervals"),
    ("daily", "Цикл дня", "timeline"),
    ("weekly", "Каждую неделю", "list"),
    ("monthly", "Каждый месяц", "list"),
    ("yearly", "По годам и сезонам", "list"),
    ("conditional", "По ситуации", "list"),
    ("events", "При запуске и после ВТБ", "list"),
)

# (раздел, порядок, флаг_доступа, акцент, заголовок, описание)
_SPECS: dict[str, tuple[str, int, str | None, bool, str, str]] = {
    "dashboard_market": (
        "intervals", 1, None, False, "Индекс, ставка и валюты",
        "Проверяет данные на главной. Ночью и в выходные реже запрашивает индекс.",
    ),
    "disclosure_feed": (
        "intervals", 2, None, False, "Лента раскрытий компаний",
        "Ищет важные сообщения по вашим бумагам. При ограничении со стороны АЗИПИ делает паузу на 6 часов.",
    ),
    "portfolio_price_watch": (
        "intervals", 3, None, True, "Проверка цен портфеля",
        "Отмечает заметные падения в досье бумаги без пересчёта подбора. Только в торговые дни.",
    ),
    "moex_dailytable_refresh": (
        "daily", 0, None, False, "Календарь торгов Мосбиржи",
        "Раз в неделю обновляет календарь рабочих и праздничных дней с биржи; в остальные дни берёт кэш без сети.",
    ),
    "daily_backup": (
        "daily", 1, None, False, "Резервная копия баз",
        "Сохраняет проверенные снимки за 14 дней.",
    ),
    "bond_picker_nightly": (
        "daily", 2, "bonds", False, "Ночная подготовка облигаций",
        "Собирает список выпусков, обороты и карточки для дневного подбора и замен.",
    ),
    "pit_maintenance": (
        "daily", 3, None, False, "Сверка прошлых решений",
        "Проверяет результаты идей и подбора через 30, 90 и 180 дней.",
    ),
    "daily_ratings": (
        "daily", 4, None, False, "Кредитные рейтинги облигаций",
        "Ночью обновляет рейтинги бумаг портфеля. Резкое снижение или отзыв сразу идут в Telegram.",
    ),
    "default_risk_daily": (
        "daily", 5, None, False, "Оценка риска дефолта",
        "Обновляет долговую нагрузку и риск эмитентов. В выходные при свежем кэше загрузку пропускает.",
    ),
    "llm_balances_refresh": (
        "daily", 6, "llm_balances", False, "Остатки на счетах нейросетей",
        "Раз в сутки обновляет балансы подключённых провайдеров.",
    ),
    "bybit_balance_refresh": (
        "daily", 7, "bybit", False, "Оценка активов Bybit",
        "Обновляет итоговую оценку и остатки подключённого аккаунта.",
    ),
    "exchange_flags": (
        "daily", 8, None, True, "Условия и статус облигаций",
        "Проверяет условия выпусков по карточкам биржи, листинг и отметки о дефолте.",
    ),
    "broker_ideas_refresh": (
        "daily", 9, None, False, "Сбор идей инвестдомов",
        "Тихо сохраняет свежие идеи брокеров для внутренней проверки.",
    ),
    "div_rally": (
        "daily", 10, None, False, "Дивидендное ралли",
        "Проверяет сигналы входа и выхода по дивидендным акциям. Второй запуск — повтор на случай сбоя.",
    ),
    "imoex_rebalance": (
        "daily", 11, None, False, "Пересмотр индекса Мосбиржи",
        "Ищет объявления о новом составе индекса и подсказывает сроки сделок.",
    ),
    "daily_agent_run": (
        "daily", 12, None, True, "Основной анализ портфеля",
        "Цены, выплаты, риски, оферты, сделки и шорты. Срочные сигналы сразу идут в Telegram.",
    ),
    "weekly_thesis_track": (
        "daily", 13, None, False, "Контроль открытых тезисов",
        "Проверяет условия выхода по ранее открытым идеям.",
    ),
    "bond_picker_run": (
        "daily", 14, "bonds", True, "Подбор и замены облигаций",
        "Каждый торговый день проверяет защиты и витрину. В дни покупок собирает план на свободные деньги.",
    ),
    "tg_daily": (
        "daily", 15, None, False, "Вечерняя сводка в Telegram",
        "Отправляет накопленные за день сообщения одной сводкой.",
    ),
    "portfolio_observe": (
        "daily", 16, None, False, "Сверка наблюдений",
        "Проверяет исходы прошлых наблюдений. В торговые дни добавляет новые. Без уведомлений.",
    ),
    "weekly_review": (
        "weekly", 0, None, False, "Обзор портфеля и рисков недели",
        "Разбирает новости и раскрытия за 7 дней. В ср–пт нейросеть не запускается — только досылка отложенной тревоги.",
    ),
    "weekly_benefit_book": (
        "weekly", 5, None, False, "Пересчёт «Книги пользы»",
        "Сравнивает ваши сделки и идеи с фондом денежного рынка (только на сайте, без уведомлений).",
    ),
    "girbo_cache_refresh": (
        "weekly", 6, None, False, "Отчётность эмитентов",
        "Тихо докачивает бухгалтерскую отчётность компаний из госреестра малыми порциями.",
    ),
    "restore_check": (
        "monthly", 1, None, False, "Проверка восстановления копии",
        "Пробно открывает свежую копию и проверяет сохранность всех таблиц.",
    ),
    "fns_debt_refresh": (
        "monthly", 2, None, False, "Налоговые недоимки ФНС",
        "Обновляет сведения о долгах перед налоговой, если с последней проверки прошло 30 дней.",
    ),
    "iis_signals": (
        "yearly", 1, "has_iis3", False, "Календарь ИИС-3",
        "Январь — сверка и перевод. Около 15 марта — вычет ФНС за прошлый год. Декабрь — пополнение до 400 тыс. ₽. За 30 дней до конца срока — правила закрытия.",
    ),
    "tax_december": (
        "yearly", 12, None, False, "Налоги брокерского счёта",
        "Два напоминания в декабре (с 8 декабря и перед последним днём продаж) о зачёте убытков по отчёту ВТБ.",
    ),
    "llm_monthly_spend_alert": (
        "conditional", 1, "llm_alert", False, "Лимит расходов на нейросети",
        "Одно предупреждение в Telegram за месяц, если расходы превысили заданный порог.",
    ),
    "routerai_mcp_reminder": (
        "conditional", 2, "routerai", False, "Продление ключа RouterAI",
        "Одно напоминание в Telegram в день окончания срока ключа. При сбое повторяет в следующие часы.",
    ),
}
KNOWN_JOB_IDS: frozenset[str] = frozenset(_SPECS)


def _flag(override: bool | None, mod: str, attr: str) -> bool:
    if override is not None:
        return bool(override)
    try:
        return bool(getattr(__import__(mod), attr)())
    except Exception:  # noqa: BLE001
        return False


def _join(*parts: str) -> str:
    return " · ".join(p for p in parts if p)


def _plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(int(n))
    if 11 <= n % 100 <= 14:
        return many
    return one if n % 10 == 1 else few if n % 10 in (2, 3, 4) else many


def _fmt_interval(sec: int) -> str:
    sec = max(1, int(sec))
    for div, single, adj1, forms in (
        (86400, "Раз в день", "Каждый", ("день", "дня", "дней")),
        (3600, "Каждый час", "Каждый", ("час", "часа", "часов")),
        (60, "Каждую минуту", "Каждую", ("минуту", "минуты", "минут")),
        (1, "Каждую секунду", "Каждую", ("секунду", "секунды", "секунд")),
    ):
        if sec % div == 0:
            n = sec // div
            if n == 1:
                return single
            adj = adj1 if (n % 10 == 1 and n % 100 != 11) else "Каждые"
            return f"{adj} {n} {_plural(n, *forms)}"
    return "По расписанию"


def _fmt_weekdays(wd: list[int] | None, *, full: bool = False) -> str:
    if not wd or len(wd) == 7:
        return "ежедневно"
    if wd == [0, 1, 2, 3, 4]:
        return "пн–пт"
    if wd == [5, 6]:
        return "сб–вс"
    if len(wd) == 1:
        return (_WD_F if full else _WD_S)[wd[0]]
    if len(wd) >= 3 and wd == list(range(wd[0], wd[-1] + 1)):
        return f"{_WD_S[wd[0]]}–{_WD_S[wd[-1]]}"
    return ", ".join(_WD_S[i] for i in wd)


def _fmt_days(days: list[int] | None) -> str:
    if not days or len(days) >= 28:
        return ""
    if len(days) == 1:
        return f"{days[0]}-е число"
    if len(days) == 2:
        return f"{days[0]} и {days[1]} числа"
    return ", ".join(map(str, days)) + " числа"


def _fmt_months(months: list[int] | None) -> str:
    if not months or len(months) == 12:
        return ""
    if len(months) == 1:
        return _MONTHS[months[0] - 1]
    return ", ".join(_MONTHS[m - 1].lower() for m in months)


@lru_cache(maxsize=128)
def _sample_trigger(trigger: Any, get_next: Any, year: int) -> dict[str, Any] | None:
    subs = list(getattr(trigger, "triggers", None) or [trigger])
    fmaps = [{f.name: str(f).strip() for f in getattr(s, "fields", ())} for s in subs]
    if not any(fmaps):
        return None
    has_month = any(fm.get("month", "*") != "*" for fm in fmaps)
    has_day = any(fm.get("day", "*") != "*" for fm in fmaps)
    has_dow = any(fm.get("day_of_week", "*") != "*" for fm in fmaps)

    sd = getattr(trigger, "start_date", None)
    year = max(year, sd.astimezone(LOCAL_TZ).year) if isinstance(sd, datetime) else year
    months: list[int] | None = None
    if has_month:
        months = [
            m for m in range(1, 13)
            if (nxt := get_next(None, datetime(year, m, 1, 0, 0, tzinfo=LOCAL_TZ))) is not None
            and (loc := nxt.astimezone(LOCAL_TZ)).year == year and loc.month == m
        ]
        if not months:
            return None

    ref = get_next(None, datetime(year, 1, 1, tzinfo=LOCAL_TZ))
    if ref is None:
        return None
    local_ref = ref.astimezone(LOCAL_TZ)
    year, ref_month = local_ref.year, local_ref.month
    days_hit: list[int] = []
    wds_hit: set[int] = set()
    sample_day: date | None = None
    if not has_day and not has_dow:
        nxt = get_next(None, datetime(year, ref_month, 1, 0, 0, tzinfo=LOCAL_TZ))
        sample_day = nxt.astimezone(LOCAL_TZ).date() if nxt is not None else None
    else:
        n_days = calendar.monthrange(year, ref_month)[1] if has_day else 7
        for d in range(1, n_days + 1):
            first = 1 if has_day else local_ref.day
            ds = datetime(year, ref_month, first, 0, 0, tzinfo=LOCAL_TZ) + timedelta(days=d - 1)
            nxt = get_next(None, ds)
            if nxt is not None and nxt.astimezone(LOCAL_TZ).date() == ds.date():
                days_hit.append(d)
                wds_hit.add(ds.weekday())
                sample_day = sample_day or ds.date()
    if sample_day is None:
        return None

    day_start = datetime(sample_day.year, sample_day.month, sample_day.day, 0, 0, tzinfo=LOCAL_TZ)
    day_end = day_start + timedelta(days=1)
    fires, cur = [], day_start
    while len(fires) < 300:
        nxt = get_next(None, cur)
        if nxt is None or (loc := nxt.astimezone(LOCAL_TZ)) >= day_end:
            break
        fires.append(loc)
        cur = loc + timedelta(seconds=1)
    if not fires:
        return None

    slots = sorted({dt.hour * 60 + dt.minute for dt in fires})
    clocks = [f"{m // 60:02d}:{m % 60:02d}" for m in slots]
    kind, interval_sec, window = "clock", None, ""
    if len(fires) == 300:
        interval_sec = max(1, int(round((fires[1] - fires[0]).total_seconds())))
        kind, time_label = "interval", _fmt_interval(interval_sec)
    elif len(slots) >= 4 and len({slots[i + 1] - slots[i] for i in range(len(slots) - 1)}) == 1:
        step = slots[1] - slots[0]
        interval_sec = step * 60
        if (slots[0] + 1440 - slots[-1]) == step:
            kind, time_label = "interval", _fmt_interval(interval_sec)
        else:
            window = f"{clocks[0]}–{clocks[-1]}"
            kind = "interval" if step < 60 else "hourly_window"
            time_label = window if step == 60 else _fmt_interval(interval_sec)
    else:
        time_label = ", ".join(clocks) if len(clocks) <= 6 else f"{clocks[0]}–{clocks[-1]}"

    wd = sorted(wds_hit) if has_dow else None
    days = days_hit if has_day else None
    return {
        "kind": kind, "time_label": time_label, "window_label": window, "sort_minute": slots[0],
        "interval_sec": interval_sec, "days_label": _fmt_weekdays(wd), "weekday_full": _fmt_weekdays(wd, full=True),
        "weekdays": wd, "dom_label": _fmt_days(days), "days": days, "month_label": _fmt_months(months), "months": months,
    }


def _parse_trigger(trigger: Any, next_run_time: Any = None) -> dict[str, Any]:
    base: dict[str, Any] = {
        "kind": "fallback", "time_label": "По расписанию", "window_label": "", "sort_minute": 1440,
        "interval_sec": None, "days_label": "", "weekday_full": "", "weekdays": None,
        "dom_label": "", "days": None, "month_label": "", "months": None,
    }
    if trigger is None:
        return base
    if isinstance(interval := getattr(trigger, "interval", None), timedelta):
        sec = max(1, int(round(interval.total_seconds())))
        return {**base, "kind": "interval", "time_label": _fmt_interval(sec), "sort_minute": 0, "interval_sec": sec}
    if isinstance(run_date := getattr(trigger, "run_date", None), datetime):
        loc = run_date.astimezone(LOCAL_TZ) if run_date.tzinfo else run_date.replace(tzinfo=LOCAL_TZ)
        return {**base, "kind": "date", "time_label": loc.strftime("%d.%m.%Y в %H:%M"), "sort_minute": loc.hour * 60 + loc.minute}
    if callable(get_next := getattr(trigger, "get_next_fire_time", None)):
        try:
            if (sampled := _sample_trigger(trigger, get_next, datetime.now(LOCAL_TZ).year)) is not None:
                return sampled
        except Exception:  # noqa: BLE001
            pass
    if isinstance(next_run_time, datetime):
        loc = next_run_time.astimezone(LOCAL_TZ) if next_run_time.tzinfo else next_run_time.replace(tzinfo=LOCAL_TZ)
        return {**base, "time_label": f"Ближайший запуск {loc.strftime('%d.%m в %H:%M')}"}
    return base


def _build_known(job_id: str, p: dict[str, Any], f: dict[str, bool]) -> tuple[str, dict[str, Any], tuple[int, int]] | None:
    sec, order, req, emph, title, detail = _SPECS[job_id]
    if req and not f[req]:
        return None
    time_s, days_s, win_s, sort_m = p["time_label"], p["days_label"], p["window_label"], p["sort_minute"]
    check_s = f"{days_s} в {time_s}" if days_s else time_s

    if job_id == "daily_backup" and f["cloud_backup"]:
        detail = "Сохраняет проверенные снимки за 14 дней и отправляет зашифрованную копию в облако."
    elif job_id == "restore_check" and f["cloud_backup"]:
        detail = f"{detail} Проверяет и последнюю облачную копию."
    elif job_id == "bond_picker_nightly" and not (f["bond_picker"] and f["bond_swap"]):
        purpose = "дневного подбора" if f["bond_picker"] else "проверки замен"
        detail = f"Собирает список выпусков, обороты и карточки для {purpose}."
    elif job_id == "bond_picker_run" and not (f["bond_picker"] and f["bond_swap"]):
        if f["bond_picker"]:
            title = "Подбор облигаций"
            detail = "Каждый торговый день проверяет условия и витрину. В дни покупок собирает план на свободные деньги."
        else:
            title = "Проверка замен облигаций"
            detail = "Каждый торговый день проверяет защиты портфеля и витрину лучших выпусков."

    if sec == "intervals":
        sub_days = days_s if days_s not in ("", "ежедневно") else ("пн–пт" if job_id == "portfolio_price_watch" else "")
        sub_win = win_s or ("12:00–20:30" if job_id == "portfolio_price_watch" else "")
        when, sub, sk = time_s, _join(sub_days, sub_win), (p["interval_sec"] or 600, order)
    elif sec == "daily":
        when, sub, sk = time_s, days_s, (sort_m, order)
    elif job_id == "weekly_review":
        when, sub, sk = "Понедельник", f"повтор вт · проверка {check_s}", (0, sort_m)
    elif sec == "weekly":
        when, sub, sk = p["weekday_full"] or _WD_F[order], time_s, (p["weekdays"][0] if p["weekdays"] else order, sort_m)
    elif sec == "monthly":
        when, sub, sk = p["dom_label"] or f"{order}-е число", time_s, (p["days"][0] if p["days"] else order, sort_m)
    elif sec == "yearly":
        when = "Янв, мар, дек" if job_id == "iis_signals" else (p["month_label"] or "Декабрь")
        sub, sk = f"проверка {check_s}", (p["months"][0] if p["months"] else order, sort_m)
    elif job_id == "llm_monthly_spend_alert":
        when, sub, sk = "При превышении", f"сверка {check_s}", (order, sort_m)
    else:
        when, sub, sk = "В день окончания", f"проверка {time_s}", (order, sort_m)

    return sec, {"when": when, "sub": sub, "title": title, "detail": detail, "emphasis": emph}, sk


def _classify_unknown(job: Any, p: dict[str, Any]) -> tuple[str, dict[str, Any], tuple[int, int]]:
    name = str(getattr(job, "name", "") or "").strip()
    title = name if (name and _CYR_RE.search(name) and "_" not in name and ":" not in name) else "Дополнительная задача агента"
    if p["kind"] == "interval":
        sec, when, sub, sk = "intervals", p["time_label"], _join("" if p["days_label"] == "ежедневно" else p["days_label"], p["window_label"]), (p["interval_sec"] or 0, p["sort_minute"])
    elif p["months"]:
        sec, when, sub, sk = "yearly", p["month_label"], _join(p["dom_label"], p["days_label"] if p["weekdays"] else "", p["time_label"]), (p["months"][0], p["sort_minute"])
    elif p["days"]:
        sec, when, sub, sk = "monthly", p["dom_label"], p["time_label"], (p["days"][0], p["sort_minute"])
    elif p["weekdays"] and len(p["weekdays"]) <= 2:
        sec, when, sub, sk = "weekly", p["weekday_full"], p["time_label"], (p["weekdays"][0], p["sort_minute"])
    elif p["kind"] == "date":
        sec, when, sub, sk = "conditional", p["time_label"], "разовый запуск", (50, p["sort_minute"])
    elif p["kind"] == "fallback":
        sec, when, sub, sk = "conditional", p["time_label"], "", (90, 0)
    else:
        sec, when, sub, sk = "daily", p["time_label"], p["days_label"], (p["sort_minute"], 0)
    return sec, {"when": when, "sub": sub, "title": title, "detail": "Фоновая задача по расписанию.", "emphasis": False}, sk


def build_schedule(
    scheduler: Any,
    *,
    has_iis3: bool | None = None,
    bond_picker_enabled: bool | None = None,
    bond_swap_enabled: bool | None = None,
    cloud_backup_enabled: bool | None = None,
    llm_balances_enabled: bool | None = None,
    routerai_enabled: bool | None = None,
    bybit_enabled: bool | None = None,
    llm_alert_enabled: bool | None = None,
) -> dict[str, Any]:
    """Собирает структурированное расписание агента из фактического планировщика."""
    bp = _flag(bond_picker_enabled, "bond_picker", "enabled")
    bs = _flag(bond_swap_enabled, "bond_swap", "enabled")
    llm_bal = _flag(llm_balances_enabled, "llm_balances", "enabled")
    f = {
        "has_iis3": _flag(has_iis3, "db", "has_iis3"),
        "bond_picker": bp,
        "bond_swap": bs,
        "bonds": bp or bs,
        "cloud_backup": _flag(cloud_backup_enabled, "cloud_backup", "enabled"),
        "llm_balances": llm_bal,
        "routerai": llm_bal and _flag(routerai_enabled, "llm_balances", "routerai_enabled"),
        "bybit": _flag(bybit_enabled, "bybit_balance", "enabled"),
        "llm_alert": _flag(llm_alert_enabled, "llm_usage", "monthly_alert_limit"),
    }

    buckets: dict[str, list[tuple[tuple[int, int], dict[str, Any]]]] = {k: [] for k, _, _ in _SECTIONS}
    jobs = list(scheduler.get_jobs()) if scheduler is not None and hasattr(scheduler, "get_jobs") else []
    parsed_by_id: dict[str, dict[str, Any]] = {}
    active_job_count = 0

    for job in jobs:
        job_id = str(getattr(job, "id", "") or "").strip()
        parsed = _parse_trigger(getattr(job, "trigger", None), getattr(job, "next_run_time", None))
        built = _build_known(job_id, parsed, f) if job_id in _SPECS else _classify_unknown(job, parsed)
        if built is None:
            continue
        sec, item, sk = built
        parsed_by_id[job_id] = parsed
        buckets[sec].append((sk, item))
        active_job_count += 1

    night_times = [parsed_by_id[j]["time_label"] for j in ("pit_maintenance", "daily_ratings") if j in parsed_by_id]
    if night_times:
        buckets["weekly"].append(((7, 0), {
            "when": "Раз в неделю", "sub": f"ночью · {', '.join(night_times)}", "emphasis": False,
            "title": "Срез рейтингов и оборотов",
            "detail": "Обновляет недельные обороты облигаций и сохраняет срез рейтингов.",
        }))
    if "bond_picker_run" in parsed_by_id:
        bp_p = parsed_by_id["bond_picker_run"]
        buckets["monthly"].append(((11, bp_p["sort_minute"]), {
            "when": "11 и 26 числа", "sub": _join("рабочий день", bp_p["time_label"]), "emphasis": False,
            "title": "Дни покупок облигаций" if bp else "Дни покупок · обзор недели",
            "detail": (
                "При достаточном остатке собирает план покупок. Если замен нет и денег мало — «Облигации недели». При выходном или празднике — в следующий торговый день."
                if bp else "При нехватке свободных денег готовит «Облигации недели». При выходном или празднике — в следующий торговый день."
            ),
        }))
    if "daily_agent_run" in parsed_by_id:
        da = parsed_by_id["daily_agent_run"]
        buckets["monthly"].append(((28, da["sort_minute"]), {
            "when": "При пропусках", "sub": _join("раз в месяц", da["time_label"]), "emphasis": False,
            "title": "Напоминание об отчёте ВТБ за период",
            "detail": "В торговый день пришлёт в Telegram нужные даты, если за прошлый месяц есть пробелы. О старом отчёте напоминает раз в 14 дней.",
        }))

    buckets["conditional"].extend([
        ((100, 0), {
            "when": "Очередь и тишина", "sub": "Telegram только по делу", "emphasis": False,
            "title": "Срочные сигналы без шума",
            "detail": "В Telegram идут только срочные риски и сигналы к действию, подробности остаются на сайте. Неотправленные важные тревоги ждут в очереди.",
        }),
        ((101, 0), {
            "when": "Выходные и паузы", "sub": "без лишних запусков", "emphasis": False,
            "title": "Неторговые дни и блокировки",
            "detail": "В неторговые дни агент пропускает проверку цен портфеля и подбор.",
        }),
    ])

    extras = [lbl for key, lbl in (("llm_balances", "балансы нейросетей"), ("bybit", "оценка Bybit")) if f[key]]
    extra_s = f", а также {' и '.join(extras)}" if extras else ""
    bond_s = ", подбор и замены облигаций" if f["bonds"] else ""
    buckets["events"].extend([
        ((1, 0), {
            "when": "При запуске", "sub": "в фоне", "emphasis": False,
            "title": "Восстановление после перерыва",
            "detail": f"Обновляет котировки, проверяет рейтинги и «Книгу пользы». После простоя проверяет пропущенные задачи{extra_s}.",
        }),
        ((2, 0), {
            "when": "После отчёта ВТБ", "sub": "в любой день и час", "emphasis": False,
            "title": "Полный пересчёт по новому отчёту",
            "detail": f"Сразу в фоне пересчитывает портфель, календарь выплат{bond_s} по свежим ценам и без лишних сообщений в Telegram.",
        }),
    ])

    sections = [
        {"key": key, "title": title, "layout": layout, "rows": [it for _, it in sorted(buckets[key], key=lambda x: x[0])]}
        for key, title, layout in _SECTIONS if buckets[key]
    ]
    return {
        "timezone_short": TIMEZONE_SHORT,
        "timezone_note": TIMEZONE_NOTE,
        "sections": sections,
        "active_job_count": active_job_count,
    }
