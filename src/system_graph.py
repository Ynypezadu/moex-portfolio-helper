"""Живая декларативная схема устройства и связей агента Autemn.

Не делает сетевых запросов и не импортирует app.py.
Каждая проверка (probe) изолирована в try/except: сбой одного модуля не ломает схему.
Граф автоматически раскладывается на фронтенде по 4 колонкам без ручных координат.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from typing import Any, Callable

import agent_brain
import benefit_book
import bond_picker
import bond_swap
import bybit_balance
import data_guard
import db
import health
import llm_usage
import market_regime
import music
import target_portfolio
import tg_notifier
import weekly_review

VALID_STATES = frozenset({"active", "disabled", "optional_off", "warn"})

COLUMNS: list[dict[str, str]] = [
    {"id": "sources", "title": "Источники", "subtitle": "Откуда приходят данные"},
    {"id": "core", "title": "Правила и контроль", "subtitle": "Фильтры, режим, лимиты"},
    {"id": "engines", "title": "Механизмы", "subtitle": "Подбор, сигналы, обзоры"},
    {"id": "outputs", "title": "Выход", "subtitle": "Сайт, Telegram, история"},
]


def _fmt_date(raw: str | None) -> str:
    s = str(raw or "").strip()[:10]
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        return f"{s[8:10]}.{s[5:7]}.{s[:4]}"
    return s


def _probe_vtb_reports() -> tuple[str, str]:
    accounts = db.get_accounts() or [db.get_state("account") or {}]
    parts = []
    state = "active"
    today = bond_picker.today_msk()
    for acc in accounts:
        label = "ИИС-3" if acc.get("account_type") == "iis3" else "БС"
        raw = str(acc.get("report_date") or "")[:10]
        try:
            age = (today - datetime.fromisoformat(raw).date()).days
        except ValueError:
            state = "warn"
            parts.append(f"{label} — нет даты отчёта")
            continue
        stale = age > target_portfolio.REPORT_MAX_AGE_DAYS
        if stale or age < 0:
            state = "warn"
        note = " (устарел)" if stale else " (будущая дата)" if age < 0 else ""
        parts.append(f"{label} · {_fmt_date(raw)}{note}")
    return state, ", ".join(parts)


def _probe_moex_iss() -> tuple[str, str]:
    ps = db.get_state("price_sync") or {}
    curve = db.get_state("index_curve:IMOEX") or {}
    cov = ps.get("coverage") or {}
    total, fresh = cov.get("total"), cov.get("fresh")
    has_curve = bool(curve.get("points"))
    if cov.get("exchange_failed"):
        return "warn", "Биржа не ответила при обновлении цен"
    if isinstance(total, int) and isinstance(fresh, int) and fresh < total:
        return "warn", f"Обновлены цены {fresh} из {total}"
    if ps.get("quotes_at"):
        return "active", f"Цены обновлены {_fmt_date(ps['quotes_at'])}"
    if has_curve:
        return "active", "Кривая IMOEX в кэше, ждём синхронизации цен"
    return "warn", "Синхронизация с ISS ещё не выполнялась"


def _probe_cbr_rate() -> tuple[str, str]:
    kr = db.get_state("key_rate_cbr") or {}
    rate = kr.get("rate")
    if rate is None:
        reg = market_regime.current() or {}
        rate = reg.get("key_rate")
    if rate is not None:
        rate_str = f"{float(rate):g}".replace(".", ",")
        return "active", f"Ключевая ставка {rate_str}%"
    return "warn", "Ставка ЦБ ещё не загружена"


def _probe_ratings_girbo() -> tuple[str, str]:
    line = data_guard.site_line()
    if line:
        return "warn", str(line)
    return "active", "Рейтинги и данные ФНС (ГИР БО) в норме"


def _probe_news_llm() -> tuple[str, str]:
    s = llm_usage.summary()
    spent_today = float((s.get("today") or {}).get("cost_rub") or 0.0)
    spent_month = float((s.get("month") or {}).get("cost_rub") or 0.0)
    if s.get("limit_reached") or s.get("paused"):
        reason = s.get("block_reason") or "пауза лимита"
        return "warn", f"Пауза ({reason}) · месяц {spent_month:.0f} ₽"
    return "active", f"Сегодня {spent_today:.0f} ₽ · месяц {spent_month:.0f} ₽"


def _probe_bybit() -> tuple[str, str]:
    if not bybit_balance.enabled():
        return "optional_off", "Не подключён (опционально)"
    view = bybit_balance.site_view()
    if not view:
        return "warn", "Ключи заданы, снимка баланса ещё нет"
    if any(view.get(k) for k in ("stale", "failed", "funding_stale", "funding_failed")):
        return "warn", "Подключён, данные устарели или сбой"
    return "active", "Подключён, баланс в сводке"


def _probe_music() -> tuple[str, str]:
    tracks = music.list_tracks()
    if not tracks:
        return "optional_off", "Треков нет (кнопка скрыта)"
    return "active", f"Треков в библиотеке: {len(tracks)}"


def _probe_market_regime() -> tuple[str, str]:
    reg = market_regime.current()
    if not reg:
        return "warn", "Режим рынка не рассчитан"
    name = "Бычий" if reg.get("regime") == "bull" else "Медвежий"
    diff = reg.get("diff_pct")
    diff_txt = f" ({float(diff):+.1f}% к SMA50)" if diff is not None else ""
    watch = " · на границе разворота" if market_regime.is_reversal_watch() else ""
    return "active", f"{name}{diff_txt}{watch}"


def _probe_risk_guard() -> tuple[str, str]:
    pf = db.get_portfolio()
    defaulted = len(db.get_defaulted_isins(pf)) if pf else 0
    alerts = sum(1 for c in db.get_visible_cards() if c.get("source_type") == "portfolio_alert")
    ended_state = db.get_state("moex:listing_decisions") or {}
    ended_count = len((ended_state.get("ended") or {}) if isinstance(ended_state, dict) else {})
    if defaulted or alerts:
        return "warn", f"Тревоги: {alerts}, признаки дефолта: {defaulted}"
    suffix = f" · архив делистинга: {ended_count}" if ended_count else ""
    return "active", f"Острых тревог нет{suffix}"


def _probe_target_portfolio() -> tuple[str, str]:
    iis = "БС + ИИС-3 (Asset Location)" if db.has_iis3() else "Один БС"
    return "active", f"{iis}, ядро акций EQMX"


def _probe_signal_guard() -> tuple[str, str]:
    return "active", "Снимает встречные покупки до показа и Telegram"


def _probe_bond_picker() -> tuple[str, str]:
    if not bond_picker.enabled():
        return "disabled", "Отключён (BOND_PICKER_ENABLED=0)"
    if bond_picker.waiting_for_universe():
        return "active", "Первая подготовка списка в 04:15 ЕКБ"
    state = db.get_state(bond_picker.STATE_UNIVERSE)
    run = (db.get_state("task_runs") or {}).get("bond_picker_nightly") or {}
    day = bond_picker._d(state.get("date")) if isinstance(state, dict) else None
    stamp = _fmt_date(day.isoformat() if day else run.get("last_ok_at")) or "ещё не было"
    last = f"Последний готовый список · {stamp}"
    if not day or state.get("invalid"):
        return "warn", f"{last} · нет подтверждённого списка"
    if not 0 <= (bond_picker.today_msk() - day).days <= bond_picker.UNIVERSE_MAX_AGE_DAYS:
        return "warn", f"{last} · проверьте дату обновления"
    if state.get("ratings_coverage", 0) < bond_picker.RATINGS_COVERAGE_MIN:
        return "warn", f"{last} · недостаточно рейтингов"
    if run.get("status") in {"error", "missed", "partial"}:
        return "warn", f"{last} · ночное обновление не завершено"
    scope = "БС и ИИС-3" if db.has_iis3() else "БС от 5 000 ₽"
    return "active", f"{scope} · список от {stamp}"


def _probe_bond_swap() -> tuple[str, str]:
    if not bond_swap.enabled():
        return "disabled", "Отключён (BOND_SWAP_ENABLED=0)"
    return "active", "Включён: замены строго внутри каждого счёта"


def _probe_iis_signals() -> tuple[str, str]:
    if not db.has_iis3():
        return "optional_off", "ИИС-3 не подключён (ждёт отчёт)"
    return "active", "Активен: взносы, вычет, январский перевод"


def _probe_tax_december() -> tuple[str, str]:
    raw = db.get_state("tax_report")
    if isinstance(raw, dict) and raw:
        years = sorted(str(k) for k in raw.keys())
        return "active", f"Отчёт ВТБ загружен ({', '.join(years)}), только БС"
    return "active", "Готов к отчёту ВТБ по налогу (только БС)"


def _probe_weekly_review(now: datetime | None = None) -> tuple[str, str]:
    local = (now or datetime.now(timezone.utc)).astimezone(timezone(timedelta(hours=3)))
    monday = local.date() - timedelta(days=local.weekday())
    reviews = db.get_weekly_reviews(limit=1)
    last = reviews[0] if reviews else {}
    week = last.get("week")
    label = f"Последний выпуск · {_fmt_date(last['created_at'])}" if last else "Ещё нет выпусков"
    if not agent_brain._llm_available():
        return "optional_off", f"{label} · нет ключа DeepSeek"
    if week == monday.isoformat():
        return "active", label
    # Среда–пятница — только досылка. Такие пропуски не отменяют причину провала понедельника.
    started = local.weekday() > 0 or (local.hour, local.minute) >= (11, 0)
    due = monday if started else monday - timedelta(days=7)
    if week == due.isoformat():
        return "active", label
    run = (db.get_state("task_runs") or {}).get("weekly_review") or {}
    detail = run.get("detail") or ""
    if not detail:
        detail = next((r["text"] for r in db.get_task_failures(14)
                       if r["task"] == "weekly_review" and r["at"][:10] >= due.isoformat()), "")
    reasons = (
        ("truncated", "ответ модели оборвался"), ("лимит", "лимит расходов"),
        ("broken", "неверный ответ модели"), ("структур", "неверный ответ модели"),
        ("источник", "не удалось проверить источники"), ("нет новостей", "нет новостей"),
        ("unavailable", "модель недоступна"), ("пропущен", "запуск пропущен"),
    )
    if detail:
        cause = next((reason for word, reason in reasons if word in detail.lower()), "ошибка подготовки")
        return "warn", f"{label} · {cause}"
    if not week and not started:
        return "active", "Первый выпуск в понедельник в 13:00 ЕКБ"
    return "warn", f"{label} · выпуск за {_fmt_date(due.isoformat())} не сохранён"


def _probe_div_thesis() -> tuple[str, str]:
    return "active", "Дивиденды и индекс · тезис в архиве"


def _probe_llm_market() -> tuple[str, str]:
    if agent_brain.llm_market_ideas_enabled():
        return "active", "Включён (LLM_MARKET_IDEAS_ENABLED=1)"
    return "disabled", "Отключено с 19.11, само не включится"


def _probe_formal_signals() -> tuple[str, str]:
    if agent_brain.formal_price_signals_enabled():
        return "active", "Включены (FORMAL_PRICE_SIGNALS_ENABLED=1)"
    return "disabled", "Отключено, само не включится"


def _probe_benefit_book() -> tuple[str, str]:
    book = benefit_book.site_view()
    if isinstance(book, dict) and book.get("updated"):
        n = int((book.get("total") or {}).get("n") or 0)
        return "active", f"Обновлена {_fmt_date(book.get('updated'))} · сделок: {n}"
    return "active", "Пересчёт по субботам, сравнение с LQDT"


def _probe_web_desk() -> tuple[str, str]:
    return "active", "Веб-интерфейс, приватность сумм, все диалоги"


def _probe_telegram() -> tuple[str, str]:
    if not tg_notifier.configured():
        return "optional_off", "Ключи бота не заданы"
    if (os.getenv("AUTEMN_TG_DRY") or "").strip() == "1":
        return "warn", "Режим AUTEMN_TG_DRY=1 (только печать)"
    return "active", "Настроен, учитывает фильтр противоречий"


def _probe_health_backup() -> tuple[str, str]:
    sync = db.get_state("price_sync") or {}
    st = health.status(
        db.get_state("last_run"),
        sync.get("quotes_at"),
        task_runs=db.get_state("task_runs"),
        price_sync=sync,
    )
    level = st.get("level")
    state = "active" if level == "good" else "warn"
    return state, str(st.get("text") or ("Проверки пройдены" if state == "active" else "Статус неизвестен"))


NODES: list[dict[str, Any]] = [
    # --- 1. Источники ---
    {
        "id": "vtb_reports",
        "column": "sources",
        "title": "Отчёты ВТБ",
        "short": "Остатки, деньги, сделки и даты счетов БС и ИИС-3 из .xlsx.",
        "how": "Парсер читает один или два отчёта ВТБ, разделяет БС и ИИС-3, отсекает субсчета с '/' и обновляет рабочие остатки без смешивания счетов.",
        "schedule": "По загрузке на сайте",
        "modules": ["vtb_parser.py", "db.py"],
        "optional": False,
        "toggle_hint": None,
        "probe": _probe_vtb_reports,
    },
    {
        "id": "moex_iss",
        "column": "sources",
        "title": "МосБиржа (ISS)",
        "short": "Котировки, стаканы, купоны, индекс IMOEX и новости листинга.",
        "how": "Регулярно тянет цены акций/облигаций, доски TQCB/TQOB, календарь выплат, свечи IMOEX и проверяет прекращение торгов по ленте листинга.",
        "schedule": "Котировки портфеля по будням, индекс отдельно",
        "modules": ["moex_client.py", "index_curve.py", "market_history.py"],
        "optional": False,
        "toggle_hint": None,
        "probe": _probe_moex_iss,
    },
    {
        "id": "cbr_rate",
        "column": "sources",
        "title": "ЦБ РФ (ставка и курсы)",
        "short": "Ключевая ставка ЦБ и курсы валют для рублёвой оценки.",
        "how": "Берёт ключевую ставку для расчёта целевой доли длинных ОФЗ и защитных порогов, а курсы — для валютных облигаций и резервных оценок.",
        "schedule": "Обновление данных панели",
        "modules": ["moex_client.py", "app.py"],
        "optional": False,
        "toggle_hint": None,
        "probe": _probe_cbr_rate,
    },
    {
        "id": "ratings_girbo",
        "column": "sources",
        "title": "Рейтинги и ФНС (ГИР БО)",
        "short": "Кредитные рейтинги, долги перед ФНС и отчётность эмитентов.",
        "how": "Собирает рейтинги и признаки их отзыва/снижения, проверяет задолженности перед ФНС и финансовый профиль; сторож данных сигналит при сбоях.",
        "schedule": "Ночью и по расписанию проверок",
        "modules": ["ratings.py", "fns_debt.py", "data_guard.py"],
        "optional": False,
        "toggle_hint": None,
        "probe": _probe_ratings_girbo,
    },
    {
        "id": "news_llm",
        "column": "sources",
        "title": "Новости и нейросети",
        "short": "Новости по эмитентам, разведка новичков и учёт расходов на LLM.",
        "how": "Собирает ленты новостей и раскрытий, ходит в модели через llm_providers со стримом и жёстко останавливает платные вызовы при дневном пороге.",
        "schedule": "Днём и по событиям, сброс лимита в полночь ЕКБ",
        "modules": ["news_radar.py", "news_archive.py", "llm_providers.py", "llm_usage.py"],
        "optional": False,
        "toggle_hint": "LLM_DAILY_LIMIT_RUB",
        "probe": _probe_news_llm,
    },
    {
        "id": "bybit",
        "column": "sources",
        "title": "Bybit (опционально)",
        "short": "Оценка криптокошелька и карты в сводке отдельно от рублёвых корзин.",
        "how": "Если заданы ключи API, показывает баланс и свежесть в шапке рядом с рублёвым итогом. В торговых советах и целевых долях не участвует.",
        "schedule": "При подключённом кошельке",
        "modules": ["bybit_balance.py"],
        "optional": True,
        "toggle_hint": "BYBIT_BALANCE_ENABLED=1 + BYBIT_API_KEY / BYBIT_SECRET",
        "probe": _probe_bybit,
    },
    {
        "id": "music",
        "column": "sources",
        "title": "Фоновая музыка (опционально)",
        "short": "Тихая кнопка-плеер в шапке, если в папке music/ есть аудиофайлы.",
        "how": "При наличии треков добавляет кнопку вкл/выкл в шапку; при пустой папке кнопка полностью скрыта.",
        "schedule": "По запросу на сайте",
        "modules": ["music.py"],
        "optional": True,
        "toggle_hint": "Файлы в папке music/",
        "probe": _probe_music,
    },
    # --- 2. Правила и контроль ---
    {
        "id": "market_regime",
        "column": "core",
        "title": "Режим рынка",
        "short": "Бычий или медвежий режим IMOEX относительно SMA50.",
        "how": "Определяет целевые доли акций (EQMX 15% в бычьем / 0% в медвежьем), резерва LQDT (10–15%) и ужесточает фильтр рейтинга облигаций в медвежьем режиме.",
        "schedule": "Каждый торговый день после закрытия / в анализе",
        "modules": ["market_regime.py"],
        "optional": False,
        "toggle_hint": None,
        "probe": _probe_market_regime,
    },
    {
        "id": "risk_guard",
        "column": "core",
        "title": "Риски, дефолты и делистинг",
        "short": "Авто-исключение делистинга, признаки дефолта, оферты и тревоги.",
        "how": "Отслеживает прекращение торгов по ленте MOEX, падения/дефолтные цены, скорые пут-оферты и новости эмитентов, выводя предупреждения и блокируя покупки.",
        "schedule": "Утром, днём и при загрузке отчёта",
        "modules": ["risk.py", "default_risk.py", "exchange_flags.py", "listing_decisions.py", "offers.py"],
        "optional": False,
        "toggle_hint": None,
        "probe": _probe_risk_guard,
    },
    {
        "id": "target_portfolio",
        "column": "core",
        "title": "Целевой портфель",
        "short": "Целевые доли корзин, БС + ИИС-3 (Asset Location) и ядро EQMX.",
        "how": "Считает бюджеты счетов, направляет EQMX, корпоративные и короткие облигации на ИИС-3 (0% НДФЛ), а длинные ОФЗ и золото — на БС; хранит декабрьскую копилку ИИС-3.",
        "schedule": "При рендере панели и в подборе",
        "modules": ["target_portfolio.py", "templates/allocation.js"],
        "optional": False,
        "toggle_hint": None,
        "probe": _probe_target_portfolio,
    },
    {
        "id": "signal_guard",
        "column": "core",
        "title": "Фильтр противоречий",
        "short": "Снимает встречную покупку, если бумага уже стоит к продаже.",
        "how": "Сверяет код и ISIN с учётом счёта перед показом на панели и перед отправкой в Telegram; предупреждения и продажи всегда остаются главнее.",
        "schedule": "При каждом показе и отправке в Telegram",
        "modules": ["signal_guard.py"],
        "optional": False,
        "toggle_hint": None,
        "probe": _probe_signal_guard,
    },
    # --- 3. Механизмы ---
    {
        "id": "bond_picker",
        "column": "engines",
        "title": "Подбор облигаций",
        "short": "Выбор бумаг под свободные деньги: БС ≥5 000 ₽, ИИС-3 от 1 лота + 1 ориентир на купоны.",
        "how": "Проверяет ликвидность, спред, рейтинг, лимиты эмитента/отрасли и минимальный смысл над LQDT. На ИИС-3 показывает максимум до цели в лотах независимо от остатка. Доступную сейчас покупку считает отдельно.",
        "schedule": "После загрузки отчёта ВТБ и по будням",
        "modules": ["bond_picker.py", "fees.py", "scout.py"],
        "optional": False,
        "toggle_hint": "BOND_PICKER_ENABLED",
        "probe": _probe_bond_picker,
    },
    {
        "id": "bond_swap",
        "column": "engines",
        "title": "Замены облигаций",
        "short": "Поиск «слабая бумага → лучшая замена» строго внутри каждого счёта.",
        "how": "Проверяет бумаги портфеля по спреду, риску и доходу к погашению; оценивает доходную замену после налога на доходность, комиссий и спреда. О новой паре сообщает в торговый день.",
        "schedule": "После загрузки отчёта ВТБ и по будням",
        "modules": ["bond_swap.py", "fees.py"],
        "optional": False,
        "toggle_hint": "BOND_SWAP_ENABLED",
        "probe": _probe_bond_swap,
    },
    {
        "id": "iis_signals",
        "column": "engines",
        "title": "План ИИС-3",
        "short": "Годовой лимит взносов 400 тыс. ₽, вычет ФНС, копилка и январский перевод.",
        "how": "Включается при загрузке отчёта ИИС-3: показывает заполнение лимита, напоминает о вычете в марте и отделяет свободные рубли и избыток LQDT от прогноза поступлений на БС.",
        "schedule": "По будням и при открытии панели",
        "modules": ["iis_signals.py"],
        "optional": True,
        "toggle_hint": "Подключается отчётом ИИС-3",
        "probe": _probe_iis_signals,
    },
    {
        "id": "tax_december",
        "column": "engines",
        "title": "Декабрьский налог (БС)",
        "short": "Оптимизация НДФЛ в конце года: зачёт убытков и защита ЛДВ.",
        "how": "Работает строго по брокерскому счёту (на ИИС-3 налог на купоны/сделки 0%). Считает отчёт ВТБ, отсекает бумаги с ЛДВ и предлагает продажи с откупом или без.",
        "schedule": "В декабре по будням и при загрузке отчёта",
        "modules": ["tax_december.py", "ldv.py"],
        "optional": False,
        "toggle_hint": None,
        "probe": _probe_tax_december,
    },
    {
        "id": "weekly_review",
        "column": "engines",
        "title": "Недельный обзор",
        "short": "Еженедельный разбор новостей по портфелю и рынку с проверкой фактов.",
        "how": "Режет длинную ленту свыше 80 тыс. символов на две части, перепроверяет факты/цифры, собирает досье эмитентов и календарь событий.",
        "schedule": "Пн–вт — обзор, ср–пт — только досылка тревог",
        "modules": ["weekly_review.py", "dossier.py"],
        "optional": False,
        "toggle_hint": None,
        "probe": _probe_weekly_review,
    },
    {
        "id": "div_thesis",
        "column": "engines",
        "title": "Дивиденды, тезис и индекс",
        "short": "Дивидендное ралли и пересмотр индекса МосБиржи.",
        "how": "Агент учитывает даты отсечек и изменения состава IMOEX. По тезису недели завершается оценка старых записей, новые тезисы не создаются.",
        "schedule": "По торговому календарю",
        "modules": ["div_rally.py", "weekly_thesis.py", "imoex_rebalance.py"],
        "optional": False,
        "toggle_hint": None,
        "probe": _probe_div_thesis,
    },
    {
        "id": "llm_market",
        "column": "engines",
        "title": "Идеи LLM по рынку",
        "short": "Идеи нейросети по акциям.",
        "how": "В «Книге» результат сравнивается с фондом через 5, 10 и 20 торговых дней. Оценка старых записей продолжается и при выключенном модуле.",
        "schedule": "При анализе рынка, если включено",
        "modules": ["agent_brain.py"],
        "optional": False,
        "toggle_hint": "LLM_MARKET_IDEAS_ENABLED",
        "probe": _probe_llm_market,
    },
    {
        "id": "formal_signals",
        "column": "engines",
        "title": "Формальные сигналы акций",
        "short": "Автоматические импульсы, скачки и аномалии (отключены по умолчанию).",
        "how": "Правила по резким дневным движениям акций (spike short / dip buy / anomaly). Включаются только явной переменной среды.",
        "schedule": "При анализе акций, если включено",
        "modules": ["agent_brain.py", "broker_ideas.py"],
        "optional": False,
        "toggle_hint": "FORMAL_PRICE_SIGNALS_ENABLED",
        "probe": _probe_formal_signals,
    },
    {
        "id": "benefit_book",
        "column": "engines",
        "title": "Обучение и Книга пользы",
        "short": "Честная сверка сделок, подбора и идей против LQDT после комиссий и налога.",
        "how": "Разделяет реальные сделки и бумажные проверки, считает по ценам закрытия и паям LQDT за одинаковые даты; помечает отключённые модули как архив.",
        "schedule": "Пересчёт по субботам",
        "modules": ["benefit_book.py", "learning.py", "pit_store.py", "trades.py", "assumed.py"],
        "optional": False,
        "toggle_hint": None,
        "probe": _probe_benefit_book,
    },
    # --- 4. Выход ---
    {
        "id": "web_desk",
        "column": "outputs",
        "title": "Главная панель",
        "short": "Веб-страница со сводкой, покупками/продажами, календарём, книгой и схемой.",
        "how": "Собирает один снимок SQLite на запрос, скрывает суммы до наведения, показывает карточки рисков, досье, налоговый план и графики.",
        "schedule": "В реальном времени по открытию страницы",
        "modules": ["app.py", "templates/index.html", "templates/desk.html", "templates/desk.js"],
        "optional": False,
        "toggle_hint": None,
        "probe": _probe_web_desk,
    },
    {
        "id": "telegram",
        "column": "outputs",
        "title": "Telegram-уведомления",
        "short": "Короткие сигналы к действию в Telegram (подробности всегда на сайте).",
        "how": "Отправляет срочные риски и дневные сигналы после фильтра противоречий (или только печатает при AUTEMN_TG_DRY=1).",
        "schedule": "По событиям и дням покупок",
        "modules": ["tg_notifier.py"],
        "optional": True,
        "toggle_hint": "TG_BOT_TOKEN / TG_CHAT_ID / AUTEMN_TG_DRY",
        "probe": _probe_telegram,
    },
    {
        "id": "health_backup",
        "column": "outputs",
        "title": "Здоровье и бэкапы",
        "short": "Диагностика сбоев за неделю, сторож сервиса и ночные резервные копии.",
        "how": "Следит за пропусками слотов, качеством котировок и полнотой ночных SQLite/облачных бэкапов; выводит статус в меню инструментов.",
        "schedule": "Постоянно + ночной бэкап",
        "modules": ["health.py", "watchdog.py", "backup_check.py", "cloud_backup.py"],
        "optional": False,
        "toggle_hint": None,
        "probe": _probe_health_backup,
    },
]

EDGES: list[tuple[str, str, str]] = [
    ("vtb_reports", "risk_guard", "позиции и остатки"),
    ("vtb_reports", "target_portfolio", "балансы БС и ИИС-3"),
    ("vtb_reports", "bond_picker", "кэш, купоны, сроки"),
    ("vtb_reports", "bond_swap", "бумаги портфеля"),
    ("vtb_reports", "iis_signals", "взносы и дата ИИС-3"),
    ("vtb_reports", "tax_december", "налоговая база БС"),
    ("vtb_reports", "benefit_book", "подтверждение сделок"),
    ("moex_iss", "market_regime", "IMOEX и SMA50"),
    ("moex_iss", "risk_guard", "котировки, оферты, делистинг"),
    ("moex_iss", "bond_picker", "доски TQCB/TQOB и стакан"),
    ("moex_iss", "bond_swap", "доходности и спреды"),
    ("moex_iss", "benefit_book", "цены акций и LQDT"),
    ("moex_iss", "web_desk", "кривая индекса и календарь"),
    ("cbr_rate", "target_portfolio", "доля длинных ОФЗ"),
    ("cbr_rate", "bond_picker", "дюрация и ставка"),
    ("cbr_rate", "benefit_book", "запасная ставка"),
    ("ratings_girbo", "risk_guard", "снижения, отзывы, ФНС"),
    ("ratings_girbo", "bond_picker", "порог рейтинга и потолки"),
    ("ratings_girbo", "bond_swap", "качество эмитентов"),
    ("news_llm", "risk_guard", "новости и тревоги"),
    ("news_llm", "weekly_review", "разбор ленты и досье"),
    ("news_llm", "llm_market", "вызовы моделей (если вкл.)"),
    ("bybit", "web_desk", "оценка в сводке"),
    ("music", "web_desk", "кнопка плеера"),
    ("market_regime", "target_portfolio", "доля EQMX и резерв LQDT"),
    ("market_regime", "bond_picker", "планка рейтинга AA−/A−"),
    ("risk_guard", "bond_picker", "блокировка слабых бумаг"),
    ("risk_guard", "bond_swap", "продажи на вылет"),
    ("risk_guard", "signal_guard", "запрет встречных входов"),
    ("risk_guard", "web_desk", "блок рисков"),
    ("risk_guard", "telegram", "срочные тревоги"),
    ("target_portfolio", "bond_picker", "бюджеты и корзины счетов"),
    ("target_portfolio", "web_desk", "кольцо цели и покупки фондов"),
    ("bond_picker", "signal_guard", "кандидаты на покупку"),
    ("bond_picker", "benefit_book", "история показов подбора"),
    ("bond_swap", "signal_guard", "продажи и замены"),
    ("iis_signals", "target_portfolio", "копилка ИИС-3"),
    ("iis_signals", "web_desk", "индикатор и план перевода"),
    ("iis_signals", "telegram", "напоминания по ИИС-3"),
    ("tax_december", "signal_guard", "налоговые продажи"),
    ("tax_december", "web_desk", "налоговый блок БС"),
    ("weekly_review", "web_desk", "обзор и досье эмитентов"),
    ("weekly_review", "telegram", "сигналы недели"),
    ("div_thesis", "signal_guard", "тактические входы"),
    ("div_thesis", "benefit_book", "результаты стратегий"),
    ("llm_market", "benefit_book", "дооценка старых идей"),
    ("formal_signals", "signal_guard", "ценовые сигналы (если вкл.)"),
    ("signal_guard", "web_desk", "очищенные сигналы"),
    ("signal_guard", "telegram", "очищенные сигналы"),
    ("benefit_book", "web_desk", "диалог «Книга»"),
    ("web_desk", "health_backup", "контроль рендера и сбоев"),
    ("telegram", "health_backup", "журнал доставки"),
]


def _clean_text(value: Any, fallback: str) -> str:
    txt = str(value or "").strip()
    return txt or fallback


def normalize_graph(
    columns: list[dict[str, Any]],
    nodes: list[dict[str, Any]],
    edges: list[tuple[str, str, str] | dict[str, Any]],
) -> dict[str, Any]:
    """Самовосстанавливающаяся нормализация графа: чинит дубликаты, колонки и битые рёбра."""
    clean_cols: list[dict[str, str]] = []
    seen_cols: set[str] = set()
    for col in columns or ():
        if not isinstance(col, dict):
            continue
        cid = str(col.get("id") or "").strip()
        if not cid or cid in seen_cols:
            continue
        seen_cols.add(cid)
        clean_cols.append({
            "id": cid,
            "title": _clean_text(col.get("title"), cid),
            "subtitle": _clean_text(col.get("subtitle"), ""),
        })
    if not clean_cols:
        clean_cols = [{"id": "core", "title": "Механизмы", "subtitle": ""}]
        seen_cols = {"core"}
    fallback_col = "core" if "core" in seen_cols else clean_cols[0]["id"]

    clean_nodes: list[dict[str, Any]] = []
    seen_nodes: set[str] = set()
    for node in nodes or ():
        if not isinstance(node, dict):
            continue
        nid = str(node.get("id") or "").strip()
        if not nid or nid in seen_nodes:
            continue
        seen_nodes.add(nid)
        col_id = str(node.get("column") or "").strip()
        if col_id not in seen_cols:
            col_id = fallback_col
        state = str(node.get("state") or "warn").strip()
        if state not in VALID_STATES:
            state = "warn"
        raw_mods = node.get("modules")
        if isinstance(raw_mods, str):
            raw_mods = [raw_mods]
        mods = [m.strip() for m in raw_mods if isinstance(m, str) and m.strip()] if isinstance(raw_mods, (list, tuple)) else []
        clean_nodes.append({
            "id": nid,
            "column": col_id,
            "title": _clean_text(node.get("title"), nid),
            "short": _clean_text(node.get("short"), "Механизм агента"),
            "how": _clean_text(node.get("how"), "Описание не заполнено."),
            "schedule": _clean_text(node.get("schedule"), "По мере необходимости"),
            "modules": mods,
            "optional": bool(node.get("optional")),
            "toggle_hint": str(node.get("toggle_hint")).strip() if node.get("toggle_hint") else None,
            "state": state,
            "fact": _clean_text(node.get("fact"), "Статус неизвестен"),
        })

    clean_edges: list[dict[str, str]] = []
    seen_edges: set[tuple[str, str, str]] = set()
    for edge in edges or ():
        if isinstance(edge, (tuple, list)) and len(edge) >= 2:
            src, dst = str(edge[0] or "").strip(), str(edge[1] or "").strip()
            lbl = str(edge[2] if len(edge) > 2 else "").strip()
        elif isinstance(edge, dict):
            src = str(edge.get("from") or edge.get("src") or "").strip()
            dst = str(edge.get("to") or edge.get("dst") or "").strip()
            lbl = str(edge.get("label") or "").strip()
        else:
            continue
        if not src or not dst or src == dst:
            continue
        if src not in seen_nodes or dst not in seen_nodes:
            continue
        key = (src, dst, lbl)
        if key in seen_edges:
            continue
        seen_edges.add(key)
        clean_edges.append({"from": src, "to": dst, "label": lbl})

    summary = {s: 0 for s in ("active", "disabled", "optional_off", "warn")}
    for n in clean_nodes:
        summary[n["state"]] = summary.get(n["state"], 0) + 1

    return {
        "columns": clean_cols,
        "nodes": clean_nodes,
        "edges": clean_edges,
        "summary": summary,
    }


# Время читаем из заданий приложения, без повторного запуска планировщика.
_JOBS = {
    "moex_iss": (("Цены", "daily_agent_run"), ("Индекс", "dashboard_market")),
    "cbr_rate": (("Панель", "dashboard_market"),),
    "bybit": (("Баланс", "bybit_balance_refresh"),),
    "bond_picker": (("Подбор", "bond_picker_run"), ("Подготовка", "bond_picker_nightly")),
    "bond_swap": (("Проверка", "bond_picker_run"),),
    "weekly_review": (("Проверка", "weekly_review"),),
    "iis_signals": (("План", "iis_signals"),),
    "tax_december": (("Проверка", "tax_december"),),
    "benefit_book": (("Книга", "weekly_benefit_book"),),
    "health_backup": (("Копия", "daily_backup"),),
}


def _schedule(spec, scheduler):
    parts = [spec["schedule"]]
    if scheduler is None:
        return parts[0]
    for label, job_id in _JOBS.get(spec["id"], ()):
        job = scheduler.get_job(job_id)
        if not job:
            continue
        trigger = job.trigger
        if hasattr(trigger, "interval"):
            when = f"каждые {int(trigger.interval.total_seconds() // 60)} мин"
        else:
            fields = {f.name: str(f) for f in trigger.fields}
            hours, minutes = fields["hour"].split(","), fields["minute"].split(",")
            if not all(v.isdigit() for v in hours + minutes):
                parts.append(f"{label} — {trigger}")
                continue
            clocks = [f"{int(h):02d}:{int(m):02d}" for h in hours for m in minutes]
            zone = str(trigger.timezone)
            when = ", ".join(clocks) + " " + ("ЕКБ" if zone == "Asia/Yekaterinburg" else zone)
        parts.append(f"{label} — {when}")
    return " · ".join(parts)


def build_graph(scheduler=None) -> dict[str, Any]:
    """Собирает живой снимок графа для /api/system-graph без сетевых запросов."""
    probed_nodes: list[dict[str, Any]] = []
    for spec in NODES:
        if not isinstance(spec, dict):
            continue
        probe_fn: Callable[[], tuple[str, str]] | None = spec.get("probe")
        try:
            state, fact = probe_fn() if callable(probe_fn) else ("warn", "Проверка не задана")
        except Exception as exc:  # noqa: BLE001
            state, fact = "warn", f"Ошибка проверки: {type(exc).__name__}"
        try:
            schedule = _schedule(spec, scheduler)
        except (KeyError, AttributeError, ValueError, TypeError):
            schedule = spec.get("schedule")
        probed_nodes.append({
            **{k: v for k, v in spec.items() if k != "probe"},
            "state": state,
            "fact": fact,
            "schedule": schedule,
        })
    normalized = normalize_graph(COLUMNS, probed_nodes, EDGES)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        **normalized,
    }
