"""SQLite-хранилище агента. Использует только встроенный sqlite3."""
from __future__ import annotations

import gzip
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import zlib
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Generator, Iterable
from zoneinfo import ZoneInfo

DB_PATH = Path(__file__).with_name("agent.db")
DEFAULT_ACCOUNT_ID = "default_broker"
_LOCAL_TZ = ZoneInfo("Asia/Yekaterinburg")
_MSK_TZ = ZoneInfo("Europe/Moscow")
_INITIALIZED_PATHS: set[Path] = set()
_INIT_LOCK = threading.RLock()


@dataclass(frozen=True)
class AccountContext:
    """Контекст счёта, в рамках которого считаются портфель, налоги и сделки."""

    account_id: str
    account_type: str = "broker"  # 'broker' | 'iis3'
    as_of: str | None = None
    label: str = "БС"


def iis_lock_until(opened_at: str | None) -> str | None:
    """Минимальный срок владения ИИС-3 по НК РФ в зависимости от года открытия (5..10 лет)."""
    if not opened_at:
        return None
    try:
        d = date.fromisoformat(str(opened_at).strip()[:10])
    except ValueError:
        return None
    if d.year <= 2026:
        years = 5
    elif d.year == 2027:
        years = 6
    elif d.year == 2028:
        years = 7
    elif d.year == 2029:
        years = 8
    elif d.year == 2030:
        years = 9
    else:
        years = 10
    try:
        return d.replace(year=d.year + years).isoformat()
    except ValueError:
        return d.replace(year=d.year + years, day=28).isoformat()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _invalidate_caches() -> None:
    dr = sys.modules.get("default_risk")
    if dr is not None:
        dr.invalidate_tainted_cache()
    fd = sys.modules.get("fns_debt")
    if fd is not None:
        fd.invalidate_inn_cache()


def _local_month() -> str:
    return datetime.now(_LOCAL_TZ).strftime("%Y-%m")


# Файл знаний (knowledge.py): подаренная живая статистика и реестр закрытых идей.
# gifted_stats НЕ читают verdict / pool / should_show — это только справка.
KNOWLEDGE_DDL = """
CREATE TABLE IF NOT EXISTS gifted_stats (
    signal_id TEXT NOT NULL,
    rule_rev TEXT NOT NULL,
    eval_rev TEXT NOT NULL,
    n INTEGER NOT NULL,
    hits INTEGER NOT NULL,
    mean REAL,
    sd REAL,
    period_from TEXT,
    period_to TEXT,
    as_of TEXT NOT NULL,
    PRIMARY KEY (signal_id, rule_rev, as_of)
);
CREATE TABLE IF NOT EXISTS research_registry (
    hypothesis TEXT PRIMARY KEY,
    conclusion TEXT,
    report TEXT,
    reopen_if TEXT
);
"""


def init_db(db_path: Path | str | None = None) -> None:
    with _INIT_LOCK:
        _init_db(db_path)


def _init_db(db_path: Path | str | None = None) -> None:
    """Создаёт таблицы, если их ещё нет. Вызывается один раз для каждого пути."""
    path = Path(db_path) if db_path else DB_PATH
    if path in _INITIALIZED_PATHS:
        return
    with closing(sqlite3.connect(path, timeout=30.0)) as conn, conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS accounts (
                account_id TEXT PRIMARY KEY,
                account_type TEXT NOT NULL CHECK(account_type IN ('broker','iis3')),
                label TEXT NOT NULL,
                subaccount_id TEXT,
                owner_hash TEXT,
                opened_at TEXT,
                opened_at_manual INTEGER NOT NULL DEFAULT 0,
                lock_until TEXT,
                cash_rub REAL,
                cash_rub_only REAL,
                cash_by_currency_json TEXT,
                report_date TEXT,
                period_from TEXT,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS report_imports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id TEXT NOT NULL,
                report_date TEXT,
                period_from TEXT,
                file_hash TEXT NOT NULL,
                imported_at TEXT NOT NULL,
                UNIQUE (account_id, report_date, file_hash)
            );

            CREATE TABLE IF NOT EXISTS iis_contributions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id TEXT NOT NULL,
                op_date TEXT NOT NULL,
                amount_rub REAL NOT NULL CHECK(amount_rub > 0),
                source TEXT NOT NULL CHECK(source IN ('report','manual')),
                comment TEXT NOT NULL DEFAULT '',
                dedup_key TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_iis_contrib_acc_date ON iis_contributions(account_id, op_date);

            CREATE TABLE IF NOT EXISTS portfolio (
                account_id TEXT NOT NULL DEFAULT 'default_broker',
                isin TEXT NOT NULL,
                name TEXT NOT NULL,
                sec_type TEXT NOT NULL CHECK(sec_type IN ('stock','bond','eurobond')),
                quantity REAL NOT NULL,
                currency TEXT NOT NULL,
                report_price REAL,
                nominal REAL,
                aci REAL,
                coupon_date TEXT,
                coupon_rate REAL,
                value_rub REAL,
                secid TEXT,
                ytm REAL,
                offer_date TEXT,
                faceunit TEXT,
                duration_days REAL,
                live_price REAL,
                price_change_pct REAL,
                updated_at TEXT,
                PRIMARY KEY (account_id, isin)
            );

            CREATE TABLE IF NOT EXISTS sent_ideas (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker_or_isin TEXT NOT NULL,
                action TEXT,
                horizon TEXT,
                target TEXT,
                reason TEXT,
                source_type TEXT NOT NULL CHECK(source_type IN ('portfolio_alert','market_idea','shadow_hypothesis')),
                entry_price REAL,
                eval_price REAL,
                return_pct REAL,
                outcome TEXT CHECK(outcome IN ('pending','win','loss','neutral')),
                evaluated_at TEXT,
                name TEXT,
                isin TEXT,
                sec_type TEXT,
                secid TEXT,
                user_decision TEXT DEFAULT 'pending',
                sale_applied INTEGER NOT NULL DEFAULT 0,
                is_hidden INTEGER DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_sent_ideas_ticker
                ON sent_ideas(ticker_or_isin, created_at);

            CREATE TABLE IF NOT EXISTS agent_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                rule_text TEXT NOT NULL,
                based_on TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS monthly_cashflows (
                account_id TEXT NOT NULL DEFAULT 'default_broker',
                isin TEXT NOT NULL,
                name TEXT,
                pay_date TEXT NOT NULL,
                coupon_rub REAL DEFAULT 0,
                amort_rub REAL DEFAULT 0,
                PRIMARY KEY (account_id, isin, pay_date)
            );

            -- Кэш дневной истории MOEX: акции, индексы, облигации.
            -- tr — индекс полной доходности (для облигаций с купонами и амортизацией, для акций = close).
            CREATE TABLE IF NOT EXISTS daily_bars (
                secid TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                close REAL,
                value_rub REAL,
                accint REAL,
                facevalue REAL,
                couponvalue REAL,
                yield_pct REAL,
                tr REAL,
                PRIMARY KEY (secid, trade_date)
            );

            -- Мои сделки: идеи, которые пользователь принял и по которым вошёл в рынок.
            -- Сумма не важна — всё считается в процентах от цены входа.
            CREATE TABLE IF NOT EXISTS user_trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id TEXT NOT NULL DEFAULT 'default_broker',
                idea_id INTEGER UNIQUE,
                isin TEXT,
                secid TEXT,
                sec_type TEXT,
                name TEXT,
                direction INTEGER NOT NULL,
                entry_price REAL NOT NULL,
                benchmark TEXT,
                bench_entry REAL,
                target_pct REAL,
                horizon_days INTEGER,
                opened_at TEXT NOT NULL,
                last_price REAL,
                last_bench REAL,
                updated_at TEXT,
                alerts_sent TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','closed')),
                exit_price REAL,
                closed_at TEXT
            );

            -- Кредитные рейтинги облигаций (самый низкий из рейтингов агентств).
            CREATE TABLE IF NOT EXISTS bond_ratings (
                isin TEXT PRIMARY KEY,
                rating TEXT,
                details TEXT,
                updated_at TEXT NOT NULL
            );

            -- Подтверждённые наблюдения рейтинга, включая явный отзыв.
            CREATE TABLE IF NOT EXISTS bond_rating_observations (
                isin TEXT NOT NULL,
                observed_at TEXT NOT NULL,
                status TEXT NOT NULL,
                PRIMARY KEY (isin, observed_at)
            );

            -- История понижений рейтинга облигаций (с 15.11.2026): строка — когда агент впервые увидел, что у одного из
            -- агентств рейтинг стал ниже прежнего. Нужна знаку «З» «рейтинг понижен за 12 месяцев»; раньше записей нет.
            CREATE TABLE IF NOT EXISTS bond_rating_changes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                isin TEXT NOT NULL,
                old_rating TEXT,
                new_rating TEXT,
                changed_at TEXT NOT NULL,
                alerted INTEGER DEFAULT 0,
                old_details TEXT,
                new_details TEXT
            );

            -- «Чёрный ящик»: сбои задач расписания и пойманные сбои цепочки (хранится 90 дней, см. log_task)
            CREATE TABLE IF NOT EXISTS task_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task TEXT NOT NULL,
                at TEXT NOT NULL,
                ok INTEGER NOT NULL,
                text TEXT
            );

            -- Снимок счёта при каждой загрузке отчёта ВТБ (с 17.11.2026): для сравнения счёта с «всё в фонде денежного рынка»
            -- (account_compare). total_rub — «Оценка активов» из отчёта; deposits/withdrawals — внешние потоки за период отчёта;
            -- flows_known=0, если в отчёте нет раздела «Движение денежных средств»; details — JSON (доли, потоки с датами, выплаты, акции)
            CREATE TABLE IF NOT EXISTS account_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id TEXT NOT NULL DEFAULT 'default_broker',
                report_date TEXT NOT NULL,
                period_from TEXT,
                total_rub REAL,
                securities_rub REAL,
                cash_rub REAL,
                deposits_rub REAL,
                withdrawals_rub REAL,
                flows_known INTEGER NOT NULL DEFAULT 0,
                details TEXT,
                created_at TEXT NOT NULL,
                UNIQUE (account_id, report_date)
            );

            -- Анкеты новостей: тихо копятся для сверки типов новостей с реакцией цены.
            CREATE TABLE IF NOT EXISTS news_forms (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                news_key TEXT NOT NULL UNIQUE,
                source TEXT,
                title TEXT,
                body TEXT,
                link TEXT,
                published TEXT,
                kind TEXT,
                event TEXT,
                area TEXT,
                who TEXT,
                direct TEXT,
                indirect TEXT,
                effect TEXT,
                bond_issuer TEXT,
                llm_model TEXT,
                created_at TEXT NOT NULL
            );

            -- Недельный взгляд на мир: что изменилось и какие отрасли выигрывают (outlook.py)
            CREATE TABLE IF NOT EXISTS outlook_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                changes TEXT,
                sectors TEXT,
                ideas INTEGER,
                llm_model TEXT,
                created_at TEXT NOT NULL
            );

            -- Проверяемые прогнозы взгляда на мир: ставка ЦБ, доллар, индексы. Оцениваются один раз
            CREATE TABLE IF NOT EXISTS outlook_forecasts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER,
                target TEXT NOT NULL,
                direction TEXT NOT NULL,
                horizon_days INTEGER NOT NULL,
                probability REAL,
                why TEXT,
                start_value REAL,
                end_value REAL,
                start_date TEXT,
                end_date TEXT,
                hit INTEGER,
                evaluated_at TEXT,
                created_at TEXT NOT NULL
            );

            -- Служебное состояние агента: последний запуск, деньги на счёте из отчёта.
            CREATE TABLE IF NOT EXISTS tg_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sent_at TEXT NOT NULL,
                text TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS agent_state (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at TEXT NOT NULL
            );

            -- Короткие позиции из отчёта ВТБ. Цена входа и отправленные подсказки переживают новые отчёты.
            CREATE TABLE IF NOT EXISTS short_positions (
                isin TEXT PRIMARY KEY,
                secid TEXT,
                name TEXT,
                quantity REAL NOT NULL,
                report_price REAL,
                entry_price REAL,
                live_price REAL,
                alerts_sent TEXT DEFAULT '',
                updated_at TEXT NOT NULL
            );

            -- Сколько брокер списал за перенос шортов (по дням, из отчётов).
            CREATE TABLE IF NOT EXISTS short_fees (
                fee_date TEXT PRIMARY KEY,
                amount_rub REAL NOT NULL
            );

            -- Расходы на нейросети по дням и моделям.
            CREATE TABLE IF NOT EXISTS llm_usage (
                day TEXT NOT NULL,
                model TEXT NOT NULL,
                calls INTEGER NOT NULL DEFAULT 0,
                cost_rub REAL NOT NULL DEFAULT 0,
                PRIMARY KEY (day, model)
            );

            -- Те же расходы по задачам (какая функция агента позвала нейросеть), с токенами — с 2026-11-09.
            CREATE TABLE IF NOT EXISTS llm_usage_task (
                day TEXT NOT NULL,
                task TEXT NOT NULL,
                model TEXT NOT NULL,
                calls INTEGER NOT NULL DEFAULT 0,
                cost_rub REAL NOT NULL DEFAULT 0,
                tokens_in INTEGER NOT NULL DEFAULT 0,
                tokens_out INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (day, task, model)
            );

            CREATE TABLE IF NOT EXISTS perplexity_charges (
                id INTEGER PRIMARY KEY,
                key_hash TEXT NOT NULL,
                response_id TEXT NOT NULL,
                cost_usd TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                UNIQUE (key_hash, response_id)
            );

            -- Образцы заданий нейросетям (этап 7, с 2026-11-13): вход и ответ, не больше 50 последних на задачу —
            -- чтобы сравнивать старое и новое задание на одних и тех же настоящих входах.
            CREATE TABLE IF NOT EXISTS llm_samples (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                task TEXT NOT NULL,
                model TEXT NOT NULL,
                served_model TEXT,
                temperature REAL,
                prompt_hash TEXT,
                system TEXT,
                user TEXT,
                response TEXT,
                status TEXT,
                truncated INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_llm_samples_task ON llm_samples(task, id);

            -- Разведка по эмитентам (поисковая нейросеть): что нашлось за неделю.
            CREATE TABLE IF NOT EXISTS issuer_reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                issuer TEXT NOT NULL,
                isins TEXT,
                severity TEXT,
                summary TEXT,
                events TEXT,
                created_at TEXT NOT NULL
            );

            -- Подбор облигаций (bond_picker): ночной список кандидатов (шаг А) с причиной отсева.
            CREATE TABLE IF NOT EXISTS bond_universe (
                secid TEXT PRIMARY KEY,
                isin TEXT,
                board TEXT,
                name TEXT,
                kind TEXT,              -- corp | ofz
                emitter_id TEXT,
                horizon_date TEXT,      -- погашение или ближайшая пут-оферта
                rating TEXT,
                rating_details TEXT,
                avg_value_rub REAL,
                days_with_trades INTEGER,
                tr30_pct REAL,          -- полная доходность бумаги за 30 дней
                bench_tr30_pct REAL,    -- то же у индекса RUCBTRNS
                reject_rule TEXT,       -- NULL — прошла правила шага А
                reject_note TEXT,
                updated_at TEXT NOT NULL
            );

            -- Карточки бумаг ISS (признаки «для квалов», дефолта, EMITTER_ID) — кэш 30 дней. И для бумаг портфеля.
            CREATE TABLE IF NOT EXISTS bond_cards (
                secid TEXT PRIMARY KEY,
                isin TEXT,
                emitter_id TEXT,
                emitter_title TEXT,
                card TEXT,
                fetched_at TEXT NOT NULL
            );

            -- Каждый подбор (строка на бумагу) и нажатия пользователя.
            CREATE TABLE IF NOT EXISTS bond_picks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id TEXT NOT NULL DEFAULT 'default_broker',
                account_generation INTEGER,
                run_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                kind TEXT NOT NULL,     -- pick | none | notice
                isin TEXT,
                secid TEXT,
                name TEXT,
                emitter_id TEXT,
                quantity INTEGER,
                price_limit REAL,
                cost_rub REAL,
                yield_pct REAL,         -- показанная (с запасом)
                premium_pp REAL,
                rating TEXT,
                mmf_rate REAL,          -- ставка денежного рынка на момент подбора (ключевая ставка ЦБ)
                free_rub REAL,
                text TEXT,
                details TEXT,
                status TEXT NOT NULL DEFAULT 'shown',  -- shown | bought | cancelled | muted
                bought_qty REAL,
                bought_price REAL,
                bought_at TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_bond_picks_kind_created ON bond_picks(kind, created_at);
            CREATE INDEX IF NOT EXISTS idx_bond_picks_status ON bond_picks(status);

            -- «Не надо»: бумага счёта не предлагается до даты (PK как у bond_swap_keeps).
            CREATE TABLE IF NOT EXISTS bond_pick_mutes (
                account_id TEXT NOT NULL DEFAULT 'default_broker',
                isin TEXT NOT NULL,
                until TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (account_id, isin)
            );

            -- «Первые на вылет» (раздел 9.2): «Оставляю» — бумагу счёта не предлагать продать до даты.
            CREATE TABLE IF NOT EXISTS bond_swap_keeps (
                account_id TEXT NOT NULL DEFAULT 'default_broker',
                isin TEXT NOT NULL,
                until TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (account_id, isin)
            );

            -- Ручная таблица групп: несколько эмитентов = один риск (банк и его ипотечный агент).
            CREATE TABLE IF NOT EXISTS issuer_groups (
                emitter_id TEXT PRIMARY KEY,
                group_name TEXT NOT NULL
            );

            -- Книга тезисов недели (weekly_thesis.py): ВСЕ тезисы — показанные и отсечённые фильтром, критиком, поиском.
            CREATE TABLE IF NOT EXISTS weekly_theses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                week TEXT NOT NULL,          -- понедельник недели, ГГГГ-ММ-ДД
                created_at TEXT NOT NULL,
                llm_model TEXT,
                mode TEXT NOT NULL,          -- dry | live
                status TEXT NOT NULL,        -- filtered | critic_rejected | stale | passed | shown
                cut_by TEXT,                 -- кто отсёк и почему (простыми словами)
                title TEXT, theme TEXT, ticker TEXT, secid TEXT, name TEXT, sec_type TEXT,
                horizon_days INTEGER,
                p_win REAL,
                expected_excess_pct REAL,
                raw TEXT,                    -- тезис как прислал автор (JSON)
                critic TEXT,                 -- ответ критика (JSON)
                fresh TEXT,                  -- ответ поиска свежести (JSON)
                idea_id INTEGER,             -- карточка в sent_ideas (у показанных)
                entry_date TEXT, entry_price REAL,
                stop_pct REAL,
                refute_state TEXT,           -- NULL | fired | passed | unknown
                refute_value REAL, refute_date TEXT,
                author_state TEXT,           -- последняя оценка автора: жив | причина ослабла | причина исчезла
                sell_sent TEXT DEFAULT '',   -- какие «продать» уже ушли пользователю
                hold_ret_pct REAL, hold_bench_pct REAL, hold_excess_pct REAL,
                rules_ret_pct REAL, rules_excess_pct REAL, rules_exit TEXT, rules_exit_date TEXT,
                cash_pct REAL,
                now_ret_pct REAL, now_excess_pct REAL,   -- результат на сегодня у ещё открытых
                closed_at TEXT,
                rules_exit_basis TEXT,       -- stop_order (по цене стоп-заявки) | close (по закрытию: внутридневных данных нет)
                rules_exit_price REAL,       -- цена выхода по правилам
                refute_seen TEXT,            -- день, когда код впервые увидел данные для опровержения
                event_exit TEXT, event_exit_date TEXT,  -- срок / опровержение независимо от виртуального стопа
                stop_note TEXT               -- «дивиденды неизвестны» и т.п.
            );
            CREATE INDEX IF NOT EXISTS idx_weekly_theses_week ON weekly_theses(week, llm_model);

            -- Статистика сигналов: что показала история и живая проверка.
            CREATE TABLE IF NOT EXISTS signal_stats (
                signal_type TEXT NOT NULL,
                source TEXT NOT NULL CHECK(source IN ('backtest_train','backtest_test','live')),
                n INTEGER NOT NULL,
                hits INTEGER NOT NULL,
                mean_excess REAL,
                std_excess REAL,
                period_from TEXT,
                period_to TEXT,
                updated_at TEXT NOT NULL,
                ties INTEGER NOT NULL DEFAULT 0,       -- «ничьи»: |превышение| внутри нейтральной полосы (с 18.11.2026)
                rule_rev TEXT NOT NULL DEFAULT '',     -- версия правила (knowledge.rule_rev); старые версии остаются для истории
                eval_method INTEGER,                   -- метод оценки (knowledge.EVAL_METHOD); NULL — посчитано до 18.11.2026, в файл знаний не идёт
                PRIMARY KEY (signal_type, source, rule_rev)
            );

            -- Налоговая недоимка ФНС по ИНН наших эмитентов (набор 7707329152-debtam).
            CREATE TABLE IF NOT EXISTS fns_debts (
                inn TEXT PRIMARY KEY,
                debt_rub REAL NOT NULL,
                as_of TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            -- Дневные замеры премии к ОФЗ и цены облигаций (для тихого радара №9 и №5).
            CREATE TABLE IF NOT EXISTS bond_daily_metrics (
                secid TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                prem_pp REAL,
                price REAL,
                PRIMARY KEY (secid, trade_date)
            );
            CREATE INDEX IF NOT EXISTS idx_bond_daily_metrics_date ON bond_daily_metrics(trade_date);

            -- Еженедельный обзор V4 Pro (weekly_review.py): факты, даты, идеи, бэклог.
            CREATE TABLE IF NOT EXISTS weekly_reviews (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                week TEXT UNIQUE NOT NULL,
                created_at TEXT NOT NULL,
                llm_model TEXT,
                facts_json TEXT,
                dates_json TEXT,
                ideas_json TEXT,
                backlog_json TEXT,
                raw_json TEXT
            );

            -- Бэклог «что нужно построить» из обзора недели (новые источники и правила).
            CREATE TABLE IF NOT EXISTS build_backlog (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                week TEXT NOT NULL,
                title TEXT NOT NULL,
                description TEXT,
                needed_data TEXT,
                status TEXT NOT NULL DEFAULT 'new'
            );
            CREATE INDEX IF NOT EXISTS idx_build_backlog_week ON build_backlog(week, status);
            """
        )
        conn.executescript(KNOWLEDGE_DDL)

        _migrate_signal_stats(conn)

        # Безопасная миграция: добавляем колонки в sent_ideas, если их ещё нет
        existing_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(sent_ideas)")
        }
        migrations = [
            ("entry_price", "REAL"),
            ("eval_price", "REAL"),
            ("return_pct", "REAL"),
            ("outcome", "TEXT"),  # CHECK добавлен только в CREATE TABLE выше
            ("evaluated_at", "TEXT"),
            ("name", "TEXT"),
            ("isin", "TEXT"),
            ("sec_type", "TEXT"),
            ("secid", "TEXT"),
            ("user_decision", "TEXT DEFAULT 'pending'"),
            ("is_hidden", "INTEGER DEFAULT 0"),
            # Журнал прогнозов. Старые идеи получают in_stats=0: они созданы кодом с багами
            # и не должны попадать в статистику обучения.
            ("signal_type", "TEXT"),
            ("direction", "INTEGER"),
            ("horizon_days", "INTEGER"),
            ("benchmark", "TEXT"),
            ("probability", "REAL"),
            ("regime", "TEXT"),
            ("entry_date", "TEXT"),
            ("eval_date", "TEXT"),
            ("eval_quality", "TEXT"),
            ("bench_return_pct", "REAL"),
            ("excess_pct", "REAL"),
            ("in_stats", "INTEGER DEFAULT 0"),
            ("llm_model", "TEXT"),
            ("news_event", "TEXT"),
            ("news_area", "TEXT"),
            ("news_refs", "TEXT"),
            # Версия правила сигнала на момент идеи (с 18.11.2026). У старых идей NULL — наследие:
            # считаются относящимися к текущей версии (learning.refresh_live_stats)
            ("rule_rev", "TEXT"),
            # Издержки (%), с которыми посчитан excess_pct. NULL — посчитано до 18.11.2026 вечером (0,1% за круг);
            # однократная миграция _migrate_idea_cost_pct приводит такие идеи к 0,4%
            ("cost_pct", "REAL"),
        ]
        for col, col_type in migrations:
            if col not in existing_cols:
                conn.execute(f"ALTER TABLE sent_ideas ADD COLUMN {col} {col_type}")
        if "sale_applied" not in existing_cols:
            conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            if not any(row[1] == "sale_applied" for row in conn.execute("PRAGMA table_info(sent_ideas)")):
                conn.execute("ALTER TABLE sent_ideas ADD COLUMN sale_applied INTEGER NOT NULL DEFAULT 0")
                # Маркер читается только при подтверждении продажи. Старое принятие тревоги
                # могло уже изменить портфель, поэтому повтор такого запроса ничего не списывает.
                conn.execute("UPDATE sent_ideas SET sale_applied = 1 "
                             "WHERE user_decision = 'accepted' AND source_type = 'portfolio_alert'")
            conn.commit()

        # Миграция: добавляем колонки в portfolio, если их ещё нет
        portfolio_cols = {row[1] for row in conn.execute("PRAGMA table_info(portfolio)")}
        portfolio_migrations = [
            ("secid", "TEXT"),
            ("ytm", "REAL"),
            ("offer_date", "TEXT"),
            ("faceunit", "TEXT"),
            ("duration_days", "REAL"),
        ]
        for col, col_type in portfolio_migrations:
            if col not in portfolio_cols:
                conn.execute(f"ALTER TABLE portfolio ADD COLUMN {col} {col_type}")

        _migrate_portfolio_multi_account(conn)
        _migrate_account_snapshots_multi_account(conn)
        _migrate_monthly_cashflows_multi_account(conn)
        short_cols = {r[1] for r in conn.execute("PRAGMA table_info(short_positions)")}
        for col, kind in (("sec_type", "TEXT"), ("nominal", "REAL"), ("currency", "TEXT"),
                          ("aci", "REAL"), ("manual_entry", "INTEGER NOT NULL DEFAULT 0")):
            if col not in short_cols:
                conn.execute(f"ALTER TABLE short_positions ADD COLUMN {col} {kind}")
                if col == "manual_entry":
                    conn.execute("UPDATE short_positions SET manual_entry=1 WHERE entry_price IS NOT NULL")
        flow_cols = {r[1] for r in conn.execute("PRAGMA table_info(monthly_cashflows)")}
        # У старых строк происхождение неизвестно. До пересчёта их нельзя тратить.
        for col, kind in (("confirmed_coupon", "REAL"), ("confirmed_amort", "REAL"),
                          ("currency", "TEXT"), ("estimated", "INTEGER NOT NULL DEFAULT 1")):
            if col not in flow_cols:
                conn.execute(f"ALTER TABLE monthly_cashflows ADD COLUMN {col} {kind}")
        _migrate_bond_swap_keeps_multi_account(conn)
        _migrate_bond_pick_mutes_multi_account(conn)
        acc_cols = {row[1] for row in conn.execute("PRAGMA table_info(accounts)")}
        if acc_cols and "opened_at_manual" not in acc_cols:
            conn.execute("ALTER TABLE accounts ADD COLUMN opened_at_manual INTEGER NOT NULL DEFAULT 0")
        for col in ("subaccount_id", "owner_hash"):
            if acc_cols and col not in acc_cols:
                conn.execute(f"ALTER TABLE accounts ADD COLUMN {col} TEXT")
        imp_cols = {row[1] for row in conn.execute("PRAGMA table_info(report_imports)")}
        if imp_cols and "period_from" not in imp_cols:
            conn.execute("ALTER TABLE report_imports ADD COLUMN period_from TEXT")
        pick_cols = {row[1] for row in conn.execute("PRAGMA table_info(bond_picks)")}
        if pick_cols and "account_id" not in pick_cols:
            conn.execute("ALTER TABLE bond_picks ADD COLUMN account_id TEXT NOT NULL DEFAULT 'default_broker'")
        if pick_cols and "account_generation" not in pick_cols:
            conn.execute("ALTER TABLE bond_picks ADD COLUMN account_generation INTEGER")
        _seed_default_broker_account(conn)

        # Миграция: средний оборот облигации
        rating_cols = {row[1] for row in conn.execute("PRAGMA table_info(bond_ratings)")}
        if "avg_turnover_rub" not in rating_cols:
            conn.execute("ALTER TABLE bond_ratings ADD COLUMN avg_turnover_rub REAL")

        if "turnover_at" not in rating_cols:  # когда оборот проверяли в последний раз (рейтинг ночью обновляется чаще)
            conn.execute("ALTER TABLE bond_ratings ADD COLUMN turnover_at TEXT")
            conn.execute("UPDATE bond_ratings SET turnover_at = updated_at WHERE avg_turnover_rub IS NOT NULL")

        # Миграция: история понижений — отметка «тревога по записи создана» (17.11: тревога не теряется при сбое)
        change_cols = {row[1] for row in conn.execute("PRAGMA table_info(bond_rating_changes)")}
        if change_cols and "alerted" not in change_cols:
            conn.execute("ALTER TABLE bond_rating_changes ADD COLUMN alerted INTEGER DEFAULT 0")
            conn.execute("UPDATE bond_rating_changes SET alerted = 1")  # старые записи уже прошли прежний путь
        for col in ("old_details", "new_details"):
            if change_cols and col not in change_cols:
                conn.execute(f"ALTER TABLE bond_rating_changes ADD COLUMN {col} TEXT")

        # Миграция: сколько бумаг и на какую сумму в сделке
        trade_cols = {row[1] for row in conn.execute("PRAGMA table_info(user_trades)")}
        # stop_pct — свой стоп сделки (тезис недели: −8% вместо обычных −5%); пусто — обычный
        for col in ("quantity", "amount_rub", "stop_pct"):
            if col not in trade_cols:
                conn.execute(f"ALTER TABLE user_trades ADD COLUMN {col} REAL")
        # Сделки по умолчанию (docs/protocols/assumed-trades.md): основание входа и выхода.
        # Старые сделки пользователь отмечал руками — они остаются настоящими (basis = 'manual')
        for col, col_type in (("basis", "TEXT NOT NULL DEFAULT 'manual'"), ("exit_basis", "TEXT"), ("base_qty", "REAL"),
                              ("advised_qty", "REAL"), ("price_src", "TEXT"), ("exit_price_src", "TEXT"),
                              ("note", "TEXT"), ("account_id", "TEXT NOT NULL DEFAULT 'default_broker'")):
            if col not in trade_cols:
                conn.execute(f"ALTER TABLE user_trades ADD COLUMN {col} {col_type}")

        # Миграция: книга тезисов недели получила колонки после первой выкладки
        wt_cols = {row[1] for row in conn.execute("PRAGMA table_info(weekly_theses)")}
        for col, col_type in (("rules_exit_basis", "TEXT"), ("rules_exit_price", "REAL"), ("refute_seen", "TEXT"),
                              ("event_exit", "TEXT"), ("event_exit_date", "TEXT"), ("stop_note", "TEXT")):
            if wt_cols and col not in wt_cols:
                conn.execute(f"ALTER TABLE weekly_theses ADD COLUMN {col} {col_type}")

        # Индексы, зависящие от новых колонок, создаём после миграции
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sent_ideas_outcome ON sent_ideas(outcome)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sent_ideas_visible "
            "ON sent_ideas(created_at DESC) WHERE COALESCE(is_hidden, 0) = 0"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_task_log_fail_at ON task_log(ok, at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_bond_rating_changes_at ON bond_rating_changes(alerted, changed_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_agent_rules_created ON agent_rules(created_at DESC)")

        # Миграция CHECK constraint source_type: добавляем 'shadow_hypothesis'
        _migrate_source_type_check(conn)

        # Миграция: tg_sent
        if "tg_sent" not in existing_cols:
            conn.execute("ALTER TABLE sent_ideas ADD COLUMN tg_sent INTEGER DEFAULT 0")

        _migrate_idea_rule_rev(conn)
        _migrate_idea_cost_pct(conn)
        _migrate_unseen_bond_picks(conn)

        conn.commit()
        listing = conn.execute("SELECT value FROM agent_state WHERE key=?", (LISTING_KEY,)).fetchone()
        try:
            _load_listing(path, json.loads(listing[0]) if listing else {})
        except (ValueError, TypeError, AttributeError, KeyError) as exc:
            print(f"[db] ошибка реестра листинга: {type(exc).__name__}")
            _load_listing(path, {})
    _INITIALIZED_PATHS.add(path)


UNSEEN_BOND_PICKS_KEY = "migration:unseen_bond_picks"


def _migrate_unseen_bond_picks(conn: sqlite3.Connection) -> None:
    """Фиксирует прежние исключения из автосверки, сохраняя исходные строки и состояния."""
    if conn.execute("SELECT 1 FROM agent_state WHERE key = ?", (UNSEEN_BOND_PICKS_KEY,)).fetchone():
        return
    msk = ZoneInfo("Europe/Moscow")
    cutoff = datetime.now(msk)

    def timestamp(value: Any, date_offset: int = 0) -> datetime | None:
        raw = str(value or "").strip()
        try:
            if len(raw) <= 10:
                return datetime.fromisoformat(raw).replace(tzinfo=msk) + timedelta(hours=date_offset)
            stamp = datetime.fromisoformat(raw)
            return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
        except (ValueError, OverflowError):
            return None

    previous = {}
    for key, raw in conn.execute(
        "SELECT key, value FROM agent_state WHERE key IN ('vacation_periods', 'vacation_since', 'vacation_until')"
    ):
        try:
            previous[key] = json.loads(raw)
        except (ValueError, TypeError):
            continue

    intervals: list[tuple[datetime, datetime]] = []
    periods = previous.get("vacation_periods")
    if isinstance(periods, list):
        for period in periods:
            if not isinstance(period, dict):
                continue
            start = timestamp(period.get("from"))
            end = cutoff if period.get("pending") else timestamp(period.get("to"), date_offset=24)
            if start and end:
                intervals.append((start, min(end, cutoff)))

    start = timestamp(previous.get("vacation_since"))
    end = timestamp(str(previous.get("vacation_until") or "")[:10], date_offset=24)
    if start and end:
        # Просроченное окно без отметки о возвращении оставалось открытым.
        intervals.append((start, cutoff))

    ids: list[int] = []
    if intervals:
        for pick_id, created_at in conn.execute(
            "SELECT id, created_at FROM bond_picks WHERE kind IN ('pick', 'week', 'swap') AND isin <> '' ORDER BY id"
        ):
            moment = timestamp(created_at, date_offset=12)
            if moment and any(start <= moment < end for start, end in intervals):
                ids.append(pick_id)
    conn.execute(
        "INSERT OR IGNORE INTO agent_state (key, value, updated_at) VALUES (?, ?, ?)",
        (UNSEEN_BOND_PICKS_KEY, json.dumps(ids), cutoff.isoformat(timespec="seconds")),
    )


def _migrate_signal_stats(conn: sqlite3.Connection) -> None:
    """Старая signal_stats (PK без версии правила, без ties) пересоздаётся с копированием;
    старым строкам проставляется текущая версия правила своего сигнала."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(signal_stats)")}
    if not cols:
        return
    if "rule_rev" in cols:
        if "eval_method" not in cols:  # с 18.11.2026: каким методом посчитана строка; у прежних строк NULL
            conn.execute("ALTER TABLE signal_stats ADD COLUMN eval_method INTEGER")
        return
    import learning  # поздний импорт: learning импортирует db
    old = conn.execute(
        "SELECT signal_type, source, n, hits, mean_excess, std_excess, period_from, period_to, updated_at "
        "FROM signal_stats"
    ).fetchall()
    conn.execute("ALTER TABLE signal_stats RENAME TO signal_stats_old")
    conn.execute(
        """
        CREATE TABLE signal_stats (
            signal_type TEXT NOT NULL,
            source TEXT NOT NULL CHECK(source IN ('backtest_train','backtest_test','live')),
            n INTEGER NOT NULL,
            hits INTEGER NOT NULL,
            mean_excess REAL,
            std_excess REAL,
            period_from TEXT,
            period_to TEXT,
            updated_at TEXT NOT NULL,
            ties INTEGER NOT NULL DEFAULT 0,
            rule_rev TEXT NOT NULL DEFAULT '',
            eval_method INTEGER,
            PRIMARY KEY (signal_type, source, rule_rev)
        )
        """
    )
    conn.executemany(
        "INSERT INTO signal_stats (signal_type, source, n, hits, mean_excess, std_excess, period_from, period_to, "
        "updated_at, ties, rule_rev) VALUES (?,?,?,?,?,?,?,?,?,0,?)",
        [(*row, learning.current_rule_rev(row[0])) for row in old],
    )
    conn.execute("DROP TABLE signal_stats_old")


IDEA_REV_MIGRATION = "migration:idea_rule_rev"


def _migrate_idea_rule_rev(conn: sqlite3.Connection) -> None:
    """ОДИН РАЗ (отметка в agent_state): идеям без версии правила (NULL, созданы до 18.11.2026) проставляем текущую
    версию правила их сигнала. Иначе после первой же смены порога такие идеи задним числом перешли бы в новую
    версию (learning.refresh_live_stats читало NULL как «текущая») — аудит 18.11, С3."""
    if conn.execute("SELECT 1 FROM agent_state WHERE key = ?", (IDEA_REV_MIGRATION,)).fetchone():
        return
    import learning  # поздний импорт: learning импортирует db
    for (signal_type,) in conn.execute(
            "SELECT DISTINCT signal_type FROM sent_ideas WHERE rule_rev IS NULL AND signal_type IS NOT NULL").fetchall():
        rev = learning.current_rule_rev(signal_type)
        if rev:  # неизвестный сигнал — версии нет, остаётся NULL
            conn.execute("UPDATE sent_ideas SET rule_rev = ? WHERE rule_rev IS NULL AND signal_type = ?", (rev, signal_type))
    conn.execute("INSERT INTO agent_state (key, value, updated_at) VALUES (?, ?, ?)",
                 (IDEA_REV_MIGRATION, json.dumps(True), _now()))


IDEA_COST_MIGRATION = "migration:idea_cost_pct"
OLD_COMMISSION_PCT = 0.1   # издержки круга «купил и продал» до 18.11.2026 вечером
# С этого момента (UTC, формат evaluated_at в базе) сервер уже считает с 0,4%: рестарт первой выкладки 18.11 завершился 09:04:40 UTC.
# Идеи, оценённые раньше, посчитаны с 0,1% — им нужен сдвиг; оценённые позже — уже с 0,4%, им только проставляется cost_pct.
COST_SWITCH_AT = "2026-11-18T09:04:40+00:00"


def _migrate_idea_cost_pct(conn: sqlite3.Connection) -> None:
    """ОДИН РАЗ (отметка в agent_state): идеи, оценённые со старой комиссией 0,1% (cost_pct IS NULL), приводятся к тарифу ВТБ
    0,4%: из excess_pct вычитается разница, исход пересчитывается, cost_pct проставляется. Идеи с собственными издержками
    сигнала (div_rally и др.) разницы не получают — у них cost_pct просто фиксируется. Повторный запуск ничего не делает
    (флаг; плюс условие cost_pct IS NULL — новые оценки уже пишут cost_pct)."""
    if conn.execute("SELECT 1 FROM agent_state WHERE key = ?", (IDEA_COST_MIGRATION,)).fetchone():
        return
    import learning  # поздний импорт: learning импортирует db
    delta = learning.COMMISSION_PCT - OLD_COMMISSION_PCT
    rows = conn.execute(
        "SELECT id, signal_type, direction, horizon_days, excess_pct, evaluated_at FROM sent_ideas "
        "WHERE COALESCE(in_stats, 0) = 1 AND evaluated_at IS NOT NULL AND excess_pct IS NOT NULL AND cost_pct IS NULL").fetchall()
    changed = 0
    for idea_id, signal_type, direction, horizon, excess, evaluated_at in rows:
        signal = learning.SIGNALS.get(signal_type or "")
        try:
            new_cost = learning.trade_costs_pct(signal, int(horizon or 0), int(direction or 0))
        except (TypeError, ValueError):
            continue
        old_eval = str(evaluated_at).replace(" ", "T") < COST_SWITCH_AT[:19]   # посчитана до перехода на 0,4%
        shift = delta if (old_eval and (signal is None or signal.cost_pct is None)) else 0.0
        new_excess = round(float(excess) - shift, 2)
        conn.execute("UPDATE sent_ideas SET excess_pct = ?, outcome = ?, cost_pct = ? WHERE id = ?",
                     (new_excess, learning.outcome_for(new_excess), round(new_cost, 4), idea_id))
        changed += 1
    conn.execute("INSERT INTO agent_state (key, value, updated_at) VALUES (?, ?, ?)",
                 (IDEA_COST_MIGRATION, json.dumps({"ideas": changed, "delta_pp": delta}), _now()))
    if changed:
        print(f"[db] миграция издержек: {changed} идей приведены к комиссии {learning.COMMISSION_PCT}% (−{delta:.1f} п.п.)")


def _migrate_source_type_check(conn: sqlite3.Connection) -> None:
    """Расширяет CHECK source_type, добавляя 'shadow_hypothesis' для старых БД."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='sent_ideas'"
    ).fetchone()
    if not row or not row[0]:
        return
    create_sql = row[0]
    if "'shadow_hypothesis'" in create_sql or '"shadow_hypothesis"' in create_sql:
        return

    columns = [r[1] for r in conn.execute("PRAGMA table_info(sent_ideas)")]
    col_list = ", ".join(columns)
    # Берём текущую схему целиком (SQLite хранит в ней и колонки, добавленные через ALTER)
    # и меняем только CHECK, чтобы не потерять ни одной колонки.
    new_sql = create_sql.replace(
        "'portfolio_alert','market_idea')",
        "'portfolio_alert','market_idea','shadow_hypothesis')",
    )
    if new_sql == create_sql:
        return

    conn.execute("ALTER TABLE sent_ideas RENAME TO sent_ideas_old")
    conn.executescript(
        f"""
        {new_sql};
        INSERT INTO sent_ideas ({col_list}) SELECT {col_list} FROM sent_ideas_old;
        DROP TABLE sent_ideas_old;
        CREATE INDEX IF NOT EXISTS idx_sent_ideas_ticker ON sent_ideas(ticker_or_isin, created_at);
        CREATE INDEX IF NOT EXISTS idx_sent_ideas_outcome ON sent_ideas(outcome);
        """
    )
    conn.commit()


def _migrate_portfolio_multi_account(conn: sqlite3.Connection) -> None:
    """Переводит portfolio на композитный ключ (account_id, isin) без потери текущих позиций."""
    info = conn.execute("PRAGMA table_info(portfolio)").fetchall()
    if not info:
        return
    cols = [r[1] for r in info]
    pk_cols = {r[1] for r in info if r[5] > 0}
    if "account_id" in cols and pk_cols == {"account_id", "isin"}:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_portfolio_isin ON portfolio(isin)")
        return
    select_exprs = [("COALESCE(account_id, 'default_broker')" if "account_id" in cols else "'default_broker'") if c == "account_id"
                    else (c if c in cols else "NULL") for c in _PORTFOLIO_COLS]
    conn.execute("ALTER TABLE portfolio RENAME TO portfolio_old")
    conn.executescript(
        f"""
        CREATE TABLE portfolio (
            account_id TEXT NOT NULL DEFAULT 'default_broker',
            isin TEXT NOT NULL,
            name TEXT NOT NULL,
            sec_type TEXT NOT NULL CHECK(sec_type IN ('stock','bond','eurobond')),
            quantity REAL NOT NULL,
            currency TEXT NOT NULL,
            report_price REAL,
            nominal REAL,
            aci REAL,
            coupon_date TEXT,
            coupon_rate REAL,
            value_rub REAL,
            secid TEXT,
            ytm REAL,
            offer_date TEXT,
            faceunit TEXT,
            duration_days REAL,
            live_price REAL,
            price_change_pct REAL,
            updated_at TEXT,
            PRIMARY KEY (account_id, isin)
        );
        INSERT INTO portfolio ({', '.join(_PORTFOLIO_COLS)})
        SELECT {', '.join(select_exprs)} FROM portfolio_old;
        DROP TABLE portfolio_old;
        CREATE INDEX IF NOT EXISTS idx_portfolio_isin ON portfolio(isin);
        """
    )


def _migrate_account_snapshots_multi_account(conn: sqlite3.Connection) -> None:
    """Переводит account_snapshots на UNIQUE(account_id, report_date)."""
    cols = [r[1] for r in conn.execute("PRAGMA table_info(account_snapshots)").fetchall()]
    if not cols or "account_id" in cols:
        return
    copy_cols = ("report_date", "period_from", "total_rub", "securities_rub", "cash_rub",
                 "deposits_rub", "withdrawals_rub", "flows_known", "details", "created_at")
    col_set = set(cols)
    present = [c for c in copy_cols if c in col_set]
    conn.execute("ALTER TABLE account_snapshots RENAME TO account_snapshots_old")
    conn.executescript(
        f"""
        CREATE TABLE account_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id TEXT NOT NULL DEFAULT 'default_broker',
            report_date TEXT NOT NULL,
            period_from TEXT,
            total_rub REAL,
            securities_rub REAL,
            cash_rub REAL,
            deposits_rub REAL,
            withdrawals_rub REAL,
            flows_known INTEGER NOT NULL DEFAULT 0,
            details TEXT,
            created_at TEXT NOT NULL,
            UNIQUE (account_id, report_date)
        );
        INSERT INTO account_snapshots (account_id, {', '.join(present)})
        SELECT 'default_broker', {', '.join(present)} FROM account_snapshots_old;
        DROP TABLE account_snapshots_old;
        """
    )


def _migrate_monthly_cashflows_multi_account(conn: sqlite3.Connection) -> None:
    """Переводит monthly_cashflows на PRIMARY KEY (account_id, isin, pay_date)."""
    info = conn.execute("PRAGMA table_info(monthly_cashflows)").fetchall()
    if not info:
        return
    cols = [r[1] for r in info]
    pk_cols = {r[1] for r in info if r[5] > 0}
    if "account_id" in cols and pk_cols == {"account_id", "isin", "pay_date"}:
        return
    conn.execute("ALTER TABLE monthly_cashflows RENAME TO monthly_cashflows_old")
    conn.executescript(
        """
        CREATE TABLE monthly_cashflows (
            account_id TEXT NOT NULL DEFAULT 'default_broker',
            isin TEXT NOT NULL,
            name TEXT,
            pay_date TEXT NOT NULL,
            coupon_rub REAL DEFAULT 0,
            amort_rub REAL DEFAULT 0,
            PRIMARY KEY (account_id, isin, pay_date)
        );
        INSERT INTO monthly_cashflows (account_id, isin, name, pay_date, coupon_rub, amort_rub)
        SELECT 'default_broker', isin, name, pay_date, coupon_rub, amort_rub FROM monthly_cashflows_old;
        DROP TABLE monthly_cashflows_old;
        """
    )


def _migrate_bond_swap_keeps_multi_account(conn: sqlite3.Connection) -> None:
    """Переводит bond_swap_keeps на PRIMARY KEY (account_id, isin)."""
    info = conn.execute("PRAGMA table_info(bond_swap_keeps)").fetchall()
    if not info:
        return
    cols = [r[1] for r in info]
    pk_cols = {r[1] for r in info if r[5] > 0}
    if "account_id" in cols and pk_cols == {"account_id", "isin"}:
        return
    conn.execute("ALTER TABLE bond_swap_keeps RENAME TO bond_swap_keeps_old")
    conn.executescript(
        """
        CREATE TABLE bond_swap_keeps (
            account_id TEXT NOT NULL DEFAULT 'default_broker',
            isin TEXT NOT NULL,
            until TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (account_id, isin)
        );
        INSERT INTO bond_swap_keeps (account_id, isin, until, created_at)
        SELECT 'default_broker', isin, until, created_at FROM bond_swap_keeps_old;
        DROP TABLE bond_swap_keeps_old;
        """
    )


def _migrate_bond_pick_mutes_multi_account(conn: sqlite3.Connection) -> None:
    """Переводит bond_pick_mutes на PRIMARY KEY (account_id, isin) — симметрия с bond_swap_keeps."""
    info = conn.execute("PRAGMA table_info(bond_pick_mutes)").fetchall()
    if not info:
        return
    cols = [r[1] for r in info]
    pk_cols = {r[1] for r in info if r[5] > 0}
    if "account_id" in cols and pk_cols == {"account_id", "isin"}:
        return
    conn.execute("ALTER TABLE bond_pick_mutes RENAME TO bond_pick_mutes_old")
    conn.executescript(
        """
        CREATE TABLE bond_pick_mutes (
            account_id TEXT NOT NULL DEFAULT 'default_broker',
            isin TEXT NOT NULL,
            until TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (account_id, isin)
        );
        INSERT INTO bond_pick_mutes (account_id, isin, until, created_at)
        SELECT 'default_broker', isin, until, created_at FROM bond_pick_mutes_old;
        DROP TABLE bond_pick_mutes_old;
        """
    )


def _seed_default_broker_account(conn: sqlite3.Connection) -> None:
    """Создаёт запись базового БС из существующего состояния, если accounts ещё пуста."""
    if conn.execute("SELECT 1 FROM accounts WHERE account_type = 'broker' LIMIT 1").fetchone():
        return
    has_port = conn.execute("SELECT 1 FROM portfolio LIMIT 1").fetchone() is not None
    row = conn.execute("SELECT value FROM agent_state WHERE key = 'account'").fetchone()
    if not has_port and not row:
        return
    acc_state: dict[str, Any] = {}
    if row and row[0]:
        try:
            parsed = json.loads(row[0])
            if isinstance(parsed, dict):
                acc_state = parsed
        except ValueError:
            acc_state = {}
    acc_id = str(acc_state.get("account_id") or "").strip() or DEFAULT_ACCOUNT_ID
    conn.execute(
        """
        INSERT OR IGNORE INTO accounts (
            account_id, account_type, label, opened_at, opened_at_manual, lock_until,
            cash_rub, cash_rub_only, cash_by_currency_json, report_date, period_from, updated_at
        ) VALUES (?, 'broker', 'БС', NULL, 0, NULL, ?, ?, ?, ?, NULL, ?)
        """,
        (
            acc_id,
            acc_state.get("cash_rub"),
            acc_state.get("cash_rub_only"),
            json.dumps(acc_state.get("cash_by_currency") or {}, ensure_ascii=False),
            acc_state.get("report_date"),
            _now(),
        ),
    )


_PORTFOLIO_COLS = (
    "account_id", "isin", "name", "sec_type", "quantity", "currency", "report_price",
    "nominal", "aci", "coupon_date", "coupon_rate", "value_rub", "secid", "ytm",
    "offer_date", "faceunit", "duration_days", "live_price", "price_change_pct", "updated_at",
)


_transaction = threading.local()


@contextmanager
def atomic(db_path: Path | str | None = None, *, readonly: bool = False):
    """Единый снимок для синхронных вызовов get_conn в текущем потоке."""
    path = Path(db_path) if db_path else DB_PATH
    if getattr(_transaction, "current", None) is not None:
        raise RuntimeError("Вложенный atomic не поддерживается")
    with get_conn(path) as conn:
        if readonly:
            conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN" if readonly else "BEGIN IMMEDIATE")
        _transaction.current = (path, conn)
        try:
            yield conn
        finally:
            del _transaction.current


class _AtomicConnection(sqlite3.Connection):
    def commit(self):
        current = getattr(_transaction, "current", None)
        if current and current[1] is self:
            return
        super().commit()


@contextmanager
def get_conn(db_path: Path | str | None = None) -> Generator[sqlite3.Connection, None, None]:
    """Контекстный менеджер SQLite: фиксирует изменения при успехе, откатывает при ошибке и всегда закрывает соединение."""
    path = Path(db_path) if db_path else DB_PATH
    current = getattr(_transaction, "current", None)
    if current and current[0] == path:
        yield current[1]
        return
    init_db(path)
    conn = sqlite3.connect(path, timeout=30.0, factory=_AtomicConnection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# accounts & report_imports
# ---------------------------------------------------------------------------


def _account_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    raw_ccy = d.get("cash_by_currency_json")
    try:
        d["cash_by_currency"] = json.loads(raw_ccy) if raw_ccy else {}
    except ValueError:
        d["cash_by_currency"] = {}
    return d


def _primary_broker_account_id(conn: sqlite3.Connection) -> str:
    row = conn.execute(
        "SELECT account_id FROM accounts WHERE account_type = 'broker' "
        "ORDER BY CASE WHEN account_id = ? THEN 1 ELSE 0 END, COALESCE(opened_at, '9999-99-99'), account_id LIMIT 1",
        (DEFAULT_ACCOUNT_ID,),
    ).fetchone()
    return row[0] if row else DEFAULT_ACCOUNT_ID


def get_primary_broker_account_id(db_path: Path | str | None = None) -> str:
    with get_conn(db_path) as conn:
        return _primary_broker_account_id(conn)


def _portfolio_generation(conn: sqlite3.Connection, account_id: str | None = None) -> int:
    """Номер перезаписи портфеля. По счёту — если он записан; иначе глобальный (старые записи/один счёт)."""
    key = f"portfolio_generation:{account_id}" if account_id else "portfolio_generation"
    row = conn.execute("SELECT value FROM agent_state WHERE key = ?", (key,)).fetchone()
    if row is None and account_id:
        row = conn.execute("SELECT value FROM agent_state WHERE key = 'portfolio_generation'").fetchone()
    return json.loads(row[0]) if row else 0


def _account_portfolio_generation(conn: sqlite3.Connection, account_id: str) -> int:
    row = conn.execute("SELECT value FROM agent_state WHERE key = ?", (f"portfolio_generation:{account_id}",)).fetchone()
    return json.loads(row[0]) if row else 0


def get_account_portfolio_generation(account_id: str | None = None, db_path: Path | str | None = None) -> int:
    """Номер перезаписи одного счёта. Ноль — отчётов этого счёта ещё не загружали."""
    with get_conn(db_path) as conn:
        return _account_portfolio_generation(conn, account_id or _primary_broker_account_id(conn))


def get_accounts(account_type: str | None = None, db_path: Path | str | None = None) -> list[dict[str, Any]]:
    sql = "SELECT * FROM accounts"
    params: list[Any] = []
    if account_type:
        sql += " WHERE account_type = ?"
        params.append(account_type)
    sql += " ORDER BY CASE account_type WHEN 'broker' THEN 0 ELSE 1 END, COALESCE(opened_at, '9999-99-99'), account_id"
    with get_conn(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()
    return [_account_row_to_dict(r) for r in rows]


def get_account(account_id: str, db_path: Path | str | None = None) -> dict[str, Any] | None:
    if not account_id:
        return None
    with get_conn(db_path) as conn:
        row = conn.execute("SELECT * FROM accounts WHERE account_id = ?", (account_id,)).fetchone()
    return _account_row_to_dict(row) if row else None


def has_iis3(db_path: Path | str | None = None) -> bool:
    with get_conn(db_path) as conn:
        row = conn.execute("SELECT 1 FROM accounts WHERE account_type = 'iis3' LIMIT 1").fetchone()
    return row is not None


def upsert_account(account: dict[str, Any], db_path: Path | str | None = None) -> dict[str, Any]:
    acc_id = str(account.get("account_id") or "").strip()
    if not acc_id:
        raise ValueError("account_id обязателен")
    acc_type = str(account.get("account_type") or "broker").strip()
    if acc_type not in ("broker", "iis3"):
        raise ValueError(f"Неизвестный тип счёта: {acc_type}")
    label = str(account.get("label") or ("ИИС-3" if acc_type == "iis3" else "БС")).strip()
    manual = bool(account.get("manual"))
    with get_conn(db_path) as conn:
        existing = conn.execute("SELECT * FROM accounts WHERE account_id = ?", (acc_id,)).fetchone()
        existing_d = dict(existing) if existing else {}
        if existing_d.get("opened_at_manual") and not manual:
            opened_at = existing_d.get("opened_at")
            opened_manual = 1
            lock_until = existing_d.get("lock_until") or (iis_lock_until(opened_at) if acc_type == "iis3" else None)
        else:
            opened_at = account.get("opened_at") or existing_d.get("opened_at")
            opened_manual = 1 if manual else int(existing_d.get("opened_at_manual") or 0)
            lock_until = (
                account.get("lock_until")
                or (iis_lock_until(opened_at) if acc_type == "iis3" else None)
            )
        ccy_json = json.dumps(account.get("cash_by_currency") or {}, ensure_ascii=False)
        raw_sub = account.get("subaccount_id")
        subaccount_id = str(raw_sub).strip().upper() if raw_sub not in (None, "") else existing_d.get("subaccount_id")
        raw_owner = account.get("owner_hash")
        owner_hash = str(raw_owner).strip().lower() if raw_owner not in (None, "") else existing_d.get("owner_hash")
        now = _now()
        conn.execute(
            """
            INSERT INTO accounts (
                account_id, account_type, label, subaccount_id, owner_hash,
                opened_at, opened_at_manual, lock_until,
                cash_rub, cash_rub_only, cash_by_currency_json, report_date, period_from, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id) DO UPDATE SET
                account_type = excluded.account_type,
                label = excluded.label,
                subaccount_id = excluded.subaccount_id,
                owner_hash = excluded.owner_hash,
                opened_at = excluded.opened_at,
                opened_at_manual = excluded.opened_at_manual,
                lock_until = excluded.lock_until,
                cash_rub = excluded.cash_rub,
                cash_rub_only = excluded.cash_rub_only,
                cash_by_currency_json = excluded.cash_by_currency_json,
                report_date = excluded.report_date,
                period_from = excluded.period_from,
                updated_at = excluded.updated_at
            """,
            (
                acc_id, acc_type, label, subaccount_id, owner_hash,
                opened_at, opened_manual, lock_until,
                account.get("cash_rub"), account.get("cash_rub_only"), ccy_json,
                account.get("report_date"), account.get("period_from"), now,
            ),
        )
        row = conn.execute("SELECT * FROM accounts WHERE account_id = ?", (acc_id,)).fetchone()
    return _account_row_to_dict(row)


def set_account_opened_at(account_id: str, opened_at: str, db_path: Path | str | None = None) -> dict[str, Any] | None:
    """Ручная правка даты открытия счёта (например, при переносе ИИС от другого брокера)."""
    with get_conn(db_path) as conn:
        row = conn.execute("SELECT * FROM accounts WHERE account_id = ?", (account_id,)).fetchone()
        if not row:
            return None
        acc_type = row["account_type"]
        lock_until = iis_lock_until(opened_at) if acc_type == "iis3" else None
        conn.execute(
            "UPDATE accounts SET opened_at = ?, opened_at_manual = 1, lock_until = ?, updated_at = ? WHERE account_id = ?",
            (opened_at, lock_until, _now(), account_id),
        )
        updated = conn.execute("SELECT * FROM accounts WHERE account_id = ?", (account_id,)).fetchone()
    return _account_row_to_dict(updated)


def adopt_default_broker_account(new_account_id: str, db_path: Path | str | None = None) -> bool:
    """Переносит записи с legacy DEFAULT_ACCOUNT_ID на реальный номер договора БС при первой загрузке."""
    target = str(new_account_id or "").strip()
    if not target or target == DEFAULT_ACCOUNT_ID:
        return False
    with get_conn(db_path) as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM accounts WHERE account_id = ?", (target,)).fetchone():
            return False
        def_acc = conn.execute("SELECT account_type FROM accounts WHERE account_id = ?", (DEFAULT_ACCOUNT_ID,)).fetchone()
        if def_acc is not None and def_acc[0] != "broker":
            return False
        has_default = (
            def_acc is not None
            or conn.execute("SELECT 1 FROM portfolio WHERE account_id = ? LIMIT 1", (DEFAULT_ACCOUNT_ID,)).fetchone() is not None
        )
        if not has_default:
            return False
        for table in ("accounts", "portfolio", "user_trades", "bond_picks", "account_snapshots", "monthly_cashflows", "report_imports", "bond_swap_keeps", "bond_pick_mutes"):
            conn.execute(f"UPDATE {table} SET account_id = ? WHERE account_id = ?", (target, DEFAULT_ACCOUNT_ID))
        old_gen = _account_portfolio_generation(conn, DEFAULT_ACCOUNT_ID)
        if old_gen:
            cur_gen = _account_portfolio_generation(conn, target)
            if old_gen > cur_gen:
                conn.execute(
                    "INSERT INTO agent_state (key, value, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                    (f"portfolio_generation:{target}", json.dumps(old_gen), _now()),
                )
            conn.execute("DELETE FROM agent_state WHERE key = ?", (f"portfolio_generation:{DEFAULT_ACCOUNT_ID}",))
        return True


def record_report_import(account_id: str, report_date: str | None, file_hash: str,
                         db_path: Path | str | None = None, *, period_from: str | None = None) -> bool:
    with get_conn(db_path) as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO report_imports (account_id, report_date, period_from, file_hash, imported_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (account_id, report_date, period_from, file_hash, _now()),
        )
        inserted = cur.rowcount > 0
        if period_from:
            conn.execute(
                "UPDATE report_imports SET period_from = ? "
                "WHERE account_id = ? AND report_date IS ? AND file_hash = ? AND period_from IS NULL",
                (period_from, account_id, report_date, file_hash),
            )
        return inserted


def get_report_imports(account_id: str | None = None, db_path: Path | str | None = None) -> list[dict[str, Any]]:
    with get_conn(db_path) as conn:
        if account_id:
            rows = conn.execute(
                "SELECT * FROM report_imports WHERE account_id = ? ORDER BY id DESC", (account_id,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM report_imports ORDER BY id DESC").fetchall()
    return [dict(r) for r in rows]


_SAFE_DEPOSIT_PHRASE_RE = re.compile(
    r"\b(?:ввод|зачисление|пополнение|поступление)\s+(?:денежных\s+средств|дс|иис)\b",
    re.I,
)
_SAFE_WITHDRAW_PHRASE_RE = re.compile(
    r"\bвывод\s+денежных\s+средств(?:\s+с\s+брокерск\w*(?:\s+сч[её]т\w*)?)?\b",
    re.I,
)


def _safe_report_movement_comment(comment: str | None, *, amount: float = 1.0) -> str:
    """Оставляет только типовые формулировки операции из отчёта ВТБ без персональных комментариев."""
    raw = " ".join(str(comment or "").strip().split())
    if not raw:
        return ""
    rx = _SAFE_WITHDRAW_PHRASE_RE if amount < 0 else _SAFE_DEPOSIT_PHRASE_RE
    phrases: list[str] = []
    seen: set[str] = set()
    for m in rx.finditer(raw):
        phrase = m.group(0).strip()
        key = phrase.lower().replace("ё", "е")
        if key and key not in seen:
            seen.add(key)
            phrases.append(phrase)
    if phrases:
        return " ".join(phrases)[:240]
    return "Вывод денежных средств" if amount < 0 else "Пополнение"


def _iis_contrib_norm_comment(comment: str | None) -> str:
    return " ".join(str(comment or "").strip().lower().split())[:240]


def _iis_contrib_dedup_key(
    account_id: str,
    op_date: str,
    amount_rub: float,
    comment: str | None = "",
    occ: int = 1,
    prefix: str = "rep",
) -> str:
    base = f"{prefix}|{account_id}|{op_date[:10]}|{round(float(amount_rub), 2):.2f}|{int(occ)}"
    if prefix == "rep":
        return base
    return f"{base}|{_iis_contrib_norm_comment(comment)}"


class ContributionConflict(ValueError):
    """За один день в двух отчётах разные наборы взносов."""


def record_iis_contributions_from_report(
    account_id: str,
    external_movements: list[dict[str, Any]] | None,
    db_path: Path | str | None = None,
) -> dict[str, int]:
    """Сохраняет пополнения ИИС из отчёта ВТБ без дублей (в т.ч. перекрывающихся отчётов) и со сверкой ручных отметок."""
    stats = {"inserted": 0, "reconciled": 0, "skipped": 0}
    if not account_id or not external_movements:
        return stats

    deposits: list[tuple[str, float, str, str]] = []
    for item in external_movements:
        try:
            amt = float(item.get("amount") or 0.0)
        except (TypeError, ValueError):
            continue
        if amt <= 0:
            continue
        ccy = str(item.get("currency") or "RUR").strip().upper()
        if ccy not in ("", "RUR", "RUB"):
            continue
        op_date = str(item.get("date") or "").strip()[:10]
        if not op_date:
            continue
        try:
            datetime.strptime(op_date, "%Y-%m-%d")
        except ValueError:
            continue
        raw_comment = _safe_report_movement_comment(item.get("comment"), amount=amt)
        deposits.append((op_date, round(amt, 2), _iis_contrib_norm_comment(raw_comment), raw_comment))

    if not deposits:
        return stats
    deposits.sort(key=lambda x: (x[0], x[1], x[2]))

    path = Path(db_path) if db_path else DB_PATH
    init_db(path)
    with get_conn(path) as conn:
        acc_row = conn.execute(
            "SELECT account_type FROM accounts WHERE account_id = ?", (account_id,),
        ).fetchone()
        if not acc_row or acc_row["account_type"] != "iis3":
            return stats

        from collections import Counter
        incoming = Counter((day, amt) for day, amt, _, _ in deposits)
        previous = Counter(
            (row[0], round(row[1], 2)) for row in conn.execute(
                "SELECT op_date, amount_rub FROM iis_contributions WHERE account_id=? "
                "AND source='report' AND op_date BETWEEN ? AND ?", (account_id, deposits[0][0], deposits[-1][0])
            )
        )
        removed_days = {day for day, _ in previous - incoming}
        added_days = {day for day, _ in incoming - previous}
        if removed_days & added_days:
            day = min(removed_days & added_days)
            raise ContributionConflict(f"Взносы ИИС за {day} расходятся с прошлым отчётом. "
                                       "Сверьте суммы и загрузите отчёт со всеми взносами за день. Портфель не изменён.")
        occ_counts: dict[tuple[str, float], int] = {}
        existing_counts_cache: dict[tuple[str, float], int] = {}
        now = _now()
        for op_date, amt, _norm_c, clean_comment in deposits:
            sig = (op_date, amt)
            occ = occ_counts.get(sig, 0) + 1
            occ_counts[sig] = occ
            if sig not in existing_counts_cache:
                cnt_row = conn.execute(
                    "SELECT COUNT(*) FROM iis_contributions "
                    "WHERE account_id = ? AND source = 'report' AND op_date = ? AND ABS(amount_rub - ?) <= 0.01",
                    (account_id, op_date, amt),
                ).fetchone()
                existing_counts_cache[sig] = int(cnt_row[0] or 0) if cnt_row else 0
            if occ <= existing_counts_cache[sig]:
                stats["skipped"] += 1
                continue

            dkey = _iis_contrib_dedup_key(account_id, op_date, amt, occ=occ, prefix="rep")
            while conn.execute("SELECT 1 FROM iis_contributions WHERE dedup_key = ?", (dkey,)).fetchone():
                occ += 1
                occ_counts[sig] = occ
                dkey = _iis_contrib_dedup_key(account_id, op_date, amt, occ=occ, prefix="rep")

            manual_match = conn.execute(
                """
                SELECT id FROM iis_contributions
                WHERE account_id = ? AND source = 'manual'
                  AND substr(op_date, 1, 4) = substr(?, 1, 4)
                  AND ABS(amount_rub - ?) <= 0.01
                  AND ABS(julianday(op_date) - julianday(?)) <= 3.0
                ORDER BY ABS(julianday(op_date) - julianday(?)), id
                LIMIT 1
                """,
                (account_id, op_date, amt, op_date, op_date),
            ).fetchone()
            if manual_match:
                conn.execute(
                    """
                    UPDATE iis_contributions
                    SET op_date = ?, amount_rub = ?, source = 'report', comment = ?, dedup_key = ?
                    WHERE id = ?
                    """,
                    (op_date, amt, clean_comment, dkey, manual_match["id"]),
                )
                stats["reconciled"] += 1
            else:
                conn.execute(
                    """
                    INSERT INTO iis_contributions
                        (account_id, op_date, amount_rub, source, comment, dedup_key, created_at)
                    VALUES (?, ?, ?, 'report', ?, ?, ?)
                    """,
                    (account_id, op_date, amt, clean_comment, dkey, now),
                )
                stats["inserted"] += 1
    return stats


def add_manual_iis_contribution(
    account_id: str,
    op_date: str,
    amount_rub: float,
    comment: str = "",
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Ручное добавление пополнения ИИС-3 с защитой от дубля по уже загруженному отчёту ВТБ."""
    acc_id = str(account_id or "").strip()
    if not acc_id:
        raise ValueError("Укажите счёт ИИС-3")
    clean_date = str(op_date or "").strip()[:10]
    try:
        datetime.strptime(clean_date, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError("Неверная дата (нужно ГГГГ-ММ-ДД)") from exc
    try:
        amt = round(float(amount_rub), 2)
    except (TypeError, ValueError) as exc:
        raise ValueError("Неверная сумма") from exc
    if amt <= 0 or amt > 100_000_000:
        raise ValueError("Сумма пополнения должна быть больше 0 и не больше 100 000 000 ₽")
    clean_comment = " ".join(str(comment or "").strip().split())[:240]

    path = Path(db_path) if db_path else DB_PATH
    init_db(path)
    with get_conn(path) as conn:
        acc_row = conn.execute(
            "SELECT account_type FROM accounts WHERE account_id = ?", (acc_id,),
        ).fetchone()
        if not acc_row or acc_row["account_type"] != "iis3":
            raise ValueError("Счёт не найден или не является ИИС-3")

        rep_match = conn.execute(
            """
            SELECT id FROM iis_contributions
            WHERE account_id = ? AND source = 'report'
              AND substr(op_date, 1, 4) = substr(?, 1, 4)
              AND ABS(amount_rub - ?) <= 0.01
              AND ABS(julianday(op_date) - julianday(?)) <= 3.0
            LIMIT 1
            """,
            (acc_id, clean_date, amt, clean_date),
        ).fetchone()
        if rep_match:
            raise ValueError("Такое пополнение уже учтено из отчёта ВТБ")

        occ = 1
        while True:
            dkey = _iis_contrib_dedup_key(acc_id, clean_date, amt, clean_comment, occ=occ, prefix="man")
            if not conn.execute("SELECT 1 FROM iis_contributions WHERE dedup_key = ?", (dkey,)).fetchone():
                break
            occ += 1

        now = _now()
        cur = conn.execute(
            """
            INSERT INTO iis_contributions
                (account_id, op_date, amount_rub, source, comment, dedup_key, created_at)
            VALUES (?, ?, ?, 'manual', ?, ?, ?)
            """,
            (acc_id, clean_date, amt, clean_comment, dkey, now),
        )
        row = conn.execute("SELECT * FROM iis_contributions WHERE id = ?", (cur.lastrowid,)).fetchone()
    return dict(row)


def delete_manual_iis_contribution(contrib_id: int, db_path: Path | str | None = None) -> bool:
    """Удаляет только ручную отметку пополнения ИИС; записи из отчётов ВТБ не удаляет."""
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        cur = conn.execute(
            "DELETE FROM iis_contributions WHERE id = ? AND source = 'manual'", (int(contrib_id),),
        )
        return cur.rowcount > 0


def get_iis_contributions(
    year: int | None = None,
    account_id: str | None = None,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Список пополнений по ИИС-3 (с опциональным фильтром по календарному году и account_id)."""
    clauses = ["a.account_type = 'iis3'"]
    params: list[Any] = []
    if year is not None:
        clauses.append("c.op_date >= ? AND c.op_date <= ?")
        params.extend([f"{int(year):04d}-01-01", f"{int(year):04d}-12-31"])
    if account_id:
        clauses.append("c.account_id = ?")
        params.append(account_id)
    sql = (
        "SELECT c.*, a.label AS account_label FROM iis_contributions c "
        "JOIN accounts a ON a.account_id = c.account_id "
        f"WHERE {' AND '.join(clauses)} "
        "ORDER BY c.op_date DESC, c.id DESC"
    )
    with get_conn(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# portfolio
# ---------------------------------------------------------------------------


def _merge_duplicate_isins(items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Одна бумага может встретиться в отчёте ВТБ несколько раз (разные разделы одного счёта).
    Склеиваем такие строки: количество и стоимость складываем, остальное берём из первой."""
    merged: dict[str, dict[str, Any]] = {}
    for item in items:
        key = (item.get("isin") or "").upper()
        if key not in merged:
            merged[key] = dict(item)
            continue
        base = merged[key]
        base["quantity"] = (base.get("quantity") or 0) + (item.get("quantity") or 0)
        base["value_rub"] = (base["value_rub"] + item["value_rub"]
                             if base.get("value_rub") is not None and item.get("value_rub") is not None else None)
    return list(merged.values())


def save_portfolio(
    items: Iterable[dict[str, Any]],
    db_path: Path | str | None = None,
    *,
    account_id: str | None = None,
) -> dict[str, int]:
    """Перезаписывает позиции конкретного счёта в таблице portfolio. Возвращает счётчики по типам."""
    path = Path(db_path) if db_path else DB_PATH
    init_db(path)
    counts: dict[str, int] = {}
    with get_conn(path) as conn:
        target_acc = account_id or _primary_broker_account_id(conn)
        conn.execute(
            "INSERT OR IGNORE INTO accounts (account_id, account_type, label, opened_at_manual, updated_at) "
            "VALUES (?, 'broker', 'БС', 0, ?)",
            (target_acc, _now()),
        )
        conn.execute("DELETE FROM portfolio WHERE account_id = ?", (target_acc,))
        for item in _merge_duplicate_isins(items):
            sec_type = item.get("sec_type")
            counts[sec_type] = counts.get(sec_type, 0) + 1
            conn.execute(
                """
                INSERT INTO portfolio (
                    account_id, isin, name, sec_type, quantity, currency, report_price,
                    nominal, aci, coupon_date, coupon_rate, value_rub,
                    secid, ytm, offer_date, faceunit, duration_days,
                    live_price, price_change_pct, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    target_acc,
                    item.get("isin"),
                    item.get("name"),
                    sec_type,
                    item.get("quantity"),
                    item.get("currency"),
                    item.get("report_price"),
                    item.get("nominal"),
                    item.get("aci"),
                    item.get("coupon_date"),
                    item.get("coupon_rate"),
                    item.get("value_rub"),
                    item.get("secid"),
                    item.get("ytm"),
                    item.get("offer_date"),
                    item.get("faceunit"),
                    item.get("duration_days"),
                    item.get("live_price"),
                    item.get("price_change_pct"),
                    item.get("updated_at") or _now(),
                ),
            )
        # Номер загрузки отчёта: «Отменить» после «Продал» в подборе возвращает штуки, только пока номер тот же
        row = conn.execute("SELECT value FROM agent_state WHERE key = 'portfolio_generation'").fetchone()
        gen = (json.loads(row[0]) if row else 0) + 1
        conn.execute("INSERT INTO agent_state (key, value, updated_at) VALUES ('portfolio_generation', ?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                     (json.dumps(gen), _now()))
        # Поколение по счёту: «Купил после отчёта» вычитается только против отчёта ЭТОГО счёта
        # (отчёт второго счёта не должен снимать вычет с первого — иначе двойной счёт кэша).
        acc_key = f"portfolio_generation:{target_acc}"
        row = conn.execute("SELECT value FROM agent_state WHERE key = ?", (acc_key,)).fetchone()
        acc_gen = (json.loads(row[0]) if row else 0) + 1
        conn.execute("INSERT INTO agent_state (key, value, updated_at) VALUES (?, ?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                     (acc_key, json.dumps(acc_gen), _now()))
    return counts


# Только подтверждённое прекращение торгов по конкретному выпуску.
# Цена, отсутствие котировки и временная приостановка сюда не относятся.
_TRADING_ENDED = {
    "RU000A10A0H8": date(2026, 12, 3),  # https://www.moex.com/n103913?nt=104
}


LISTING_KEY = "moex:listing_decisions"
_listing_by_path: dict[Path, dict[str, date]] = {}


def _load_listing(path: Path, state: dict | None) -> None:
    confirmed = (state or {}).get("confirmed") or {}
    dates = {}
    for isin, rec in confirmed.items():
        try:
            dates[isin] = date.fromisoformat(rec["from"])
        except (ValueError, KeyError, TypeError):
            print("[db] пропущена повреждённая запись листинга")
    _listing_by_path[path] = dates


def trading_ended(isin: str | None, today: date | None = None, *, db_path=None) -> bool:
    code = str(isin or "").strip().upper()
    end = _TRADING_ENDED.get(code) or _listing_by_path.get(Path(db_path or DB_PATH), {}).get(code)
    return end is not None and end <= (today or datetime.now(ZoneInfo("Europe/Moscow")).date())


def archived_instrument(item: dict[str, Any], *, db_path=None) -> bool:
    return any(trading_ended(item.get(k), db_path=db_path) for k in ("isin", "secid", "ticker_or_isin"))


def get_portfolio(
    db_path: Path | str | None = None,
    *,
    account_id: str | None = None,
    account_type: str | None = None,
    include_delisted: bool = False,
) -> list[dict[str, Any]]:
    """Рабочие позиции. Для сверки с отчётом хранится и доступен полный остаток."""
    path = Path(db_path) if db_path else DB_PATH
    init_db(path)
    clauses: list[str] = []
    params: list[Any] = []
    if account_id:
        clauses.append("p.account_id = ?")
        params.append(account_id)
    if account_type:
        clauses.append("COALESCE(a.account_type, 'broker') = ?")
        params.append(account_type)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    with get_conn(path) as conn:
        rows = conn.execute(
            f"""
            SELECT p.*,
                   COALESCE(a.account_type, 'broker') AS account_type,
                   COALESCE(a.label, 'БС') AS account_label
            FROM portfolio p
            LEFT JOIN accounts a ON a.account_id = p.account_id
            {where}
            ORDER BY CASE COALESCE(a.account_type, 'broker') WHEN 'broker' THEN 0 ELSE 1 END,
                     p.account_id, p.sec_type, p.name
            """,
            params,
        ).fetchall()
        return [dict(row) for row in rows if include_delisted or not trading_ended(row["isin"], db_path=path)]


def update_live_prices(
    updates: Iterable[dict[str, Any]], db_path: Path | str | None = None
) -> int:
    """Обновляет рыночные поля (одинаковые для всех счетов: live_price, ytm, secid, и т.д.) по ISIN или (account_id, ISIN)."""
    path = Path(db_path) if db_path else DB_PATH
    init_db(path)
    updated = 0
    with get_conn(path) as conn:
        for u in updates:
            if not u.get("isin"):
                continue
            acc_id = u.get("account_id")
            where = "WHERE account_id = ? AND isin = ?" if acc_id else "WHERE isin = ?"
            identity = (acc_id, u["isin"]) if acc_id else (u["isin"],)
            if u.get("exchange_ok") is False:
                # Только подтверждённое окончание торгов отменяет старую биржевую оценку.
                fields = "price_change_pct = NULL"
                if u.get("listing_ended"):
                    fields += ", live_price = NULL, ytm = NULL, duration_days = NULL"
                conn.execute(f"UPDATE portfolio SET {fields} {where}", identity)
                continue
            params = (
                u.get("live_price"),
                u.get("price_change_pct"),
                u.get("secid"),
                u.get("ytm"),
                u.get("offer_date"),
                u.get("faceunit"),
                u.get("facevalue"),
                u.get("accruedint"),
                u.get("duration_days"),
                _now(),
                *((acc_id, u["isin"]) if acc_id else (u["isin"],)),
            )
            cur = conn.execute(
                f"""
                UPDATE portfolio
                SET live_price = ?,
                    price_change_pct = ?,
                    secid = COALESCE(?, secid),
                    ytm = COALESCE(?, ytm),
                    offer_date = COALESCE(?, offer_date),
                    faceunit = COALESCE(?, faceunit),
                    nominal = COALESCE(?, nominal),
                    aci = COALESCE(?, aci),
                    duration_days = COALESCE(?, duration_days),
                    updated_at = ? || CASE WHEN updated_at LIKE '%#bp' THEN '#bp' ELSE '' END
                {where}
                """,
                params,
            )
            updated += cur.rowcount
        conn.commit()
    return updated


# ---------------------------------------------------------------------------
# sent_ideas
# ---------------------------------------------------------------------------

def save_idea(
    ticker_or_isin: str,
    action: str | None,
    horizon: str | None,
    target: str | None,
    reason: str | None,
    source_type: str = "market_idea",
    entry_price: float | None = None,
    name: str | None = None,
    isin: str | None = None,
    sec_type: str | None = None,
    secid: str | None = None,
    db_path: Path | str | None = None,
    *,
    skip_open_duplicate: bool = False,
    **journal: Any,
) -> int | None:
    """Сохраняет идею. journal — поля журнала прогнозов (signal_type, direction, horizon_days,
    benchmark, probability, regime, in_stats)."""
    path = Path(db_path) if db_path else DB_PATH
    init_db(path)
    unknown = set(journal) - _JOURNAL_FIELDS
    if unknown:
        raise ValueError(f"Неизвестные поля журнала: {sorted(unknown)}")
    journal_cols = sorted(journal)
    columns = [
        "ticker_or_isin", "action", "horizon", "target", "reason", "source_type",
        "entry_price", "outcome", "name", "isin", "sec_type", "secid", "created_at",
        *journal_cols,
    ]
    values = [
        ticker_or_isin, action, horizon, target, reason, source_type,
        entry_price, "pending", name, isin, sec_type, secid, _now(),
        *(journal[c] for c in journal_cols),
    ]
    with get_conn(path) as conn:
        if journal.get("in_stats") and journal.get("signal_type"):
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            duplicate = conn.execute(
                f"SELECT 1 FROM sent_ideas WHERE {_OPEN_SIGNAL_WHERE} "
                f"AND {_SIGNAL_SECURITY_SQL} = {_SIGNAL_SECURITY_INPUT_SQL} AND signal_type = ? LIMIT 1",
                (isin, ticker_or_isin, journal["signal_type"]),
            ).fetchone()
            if duplicate:
                if skip_open_duplicate:
                    return None
                values[columns.index("in_stats")] = 0
                if "regime" in journal:
                    values[columns.index("regime")] = None
        cur = conn.execute(
            f"INSERT INTO sent_ideas ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
            values,
        )
        conn.commit()
        return cur.lastrowid  # type: ignore[return-value]


_JOURNAL_FIELDS = {
    "signal_type", "direction", "horizon_days", "benchmark", "probability", "regime", "in_stats", "llm_model", "news_refs",
    "rule_rev",
}


def get_recent_tickers(days: int = 30, db_path: Path | str | None = None) -> list[str]:
    """Возвращает ticker_or_isin, по которым уже были реальные идеи за последние N дней (shadow_hypothesis не учитываются)."""
    path = Path(db_path) if db_path else DB_PATH
    init_db(path)
    with get_conn(path) as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT ticker_or_isin
            FROM sent_ideas
            WHERE created_at >= strftime('%Y-%m-%dT%H:%M:%S', 'now', '-{} days')
              AND source_type != 'shadow_hypothesis'
            ORDER BY ticker_or_isin
            """.format(days)
        ).fetchall()
        return [row[0] for row in rows]


def _event_category(action: str | None) -> str:
    """Нормализует action в категорию события для дедупликации."""
    text = (action or "").upper()
    if any(k in text for k in ("ОФЕРТ", "OFFER")):
        return "offer"
    if any(k in text for k in ("ПРОДАТЬ", "ЗАМЕНИТЬ", "СОКРАТИТЬ", "ДЕФОЛТ", "СТРЕСС")):
        return "sell_risk"
    if any(k in text for k in ("ПАДЕНИЕ", "ОБВАЛ", "УПАЛ")):
        return "drop_warning"
    if any(k in text for k in ("ПРИСМОТРЕТЬСЯ", "ПИК", "РОСТ")):
        return "stock_peak"
    return "other"


def get_recent_pairs(
    days: int = 30,
    db_path: Path | str | None = None,
) -> set[tuple[str, str]]:
    """Возвращает пары (isin, event_category), по которым уже были идеи за последние N дней.
    Разные типы событий по одной бумаге не блокируют друг друга."""
    path = Path(db_path) if db_path else DB_PATH
    init_db(path)
    with get_conn(path) as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT COALESCE(UPPER(isin), UPPER(ticker_or_isin)), action
            FROM sent_ideas
            WHERE created_at >= strftime('%Y-%m-%dT%H:%M:%S', 'now', '-{} days')
              AND source_type != 'shadow_hypothesis'
            """.format(days)
        ).fetchall()
        return {(row[0] or "", _event_category(row[1])) for row in rows}


def _protective_signals() -> set[str]:
    """Защитные сигналы из learning (импорт здесь: learning сам импортирует db)."""
    import learning
    return set(learning.PROTECTIVE_SIGNALS)


def get_recent_protective_pairs(
    days: int = 30,
    db_path: Path | str | None = None,
) -> set[tuple[str, str]]:
    """Пары (isin, signal_type) защитных тревог за N дней: повтор той же тревоги глушим, мягкий совет — нет."""
    path = Path(db_path) if db_path else DB_PATH
    init_db(path)
    protective = sorted(_protective_signals())
    with get_conn(path) as conn:
        rows = conn.execute(
            f"""
            SELECT DISTINCT COALESCE(UPPER(isin), UPPER(ticker_or_isin)), signal_type
            FROM sent_ideas
            WHERE julianday(created_at) >= julianday('now', '-{int(days)} days')  -- даты бывают с «T» и с пробелом
              AND source_type != 'shadow_hypothesis'
              AND COALESCE(tg_sent, 0) != 2  -- просроченная недоставленная тревога не мешает новой
              AND signal_type IN ({",".join("?" * len(protective))})
            """,
            protective,
        ).fetchall()
        return {(row[0] or "", row[1]) for row in rows}


def cleanup_invalid_alerts(
    portfolio_items: list[dict[str, Any]],
    default_bonds: set[str] | None = None,
    safe_discount_bonds: set[str] | None = None,
    db_path: Path | str | None = None,
) -> int:
    """
    Скрывает некорректные/устаревшие portfolio_alert:
      - с ложными текстами от старого бага MOEX;
      - для дефолтных облигаций (<25%) и надежных дисконтных бумаг;
      - для бумаг, которых больше нет в портфеле.
    """
    path = Path(db_path) if db_path else DB_PATH
    init_db(path)

    portfolio_isins = {(p.get("isin") or "").upper() for p in portfolio_items if p.get("isin")}
    default_bonds = default_bonds or set()
    safe_discount_bonds = safe_discount_bonds or set()

    bad_text_patterns = (
        "Зафиксировать прибыль",
        "резко выросла на 25",
        "14.71%",
        "9.99%",
    )

    hidden = 0
    with get_conn(path) as conn:
        rows = conn.execute(
            """
            SELECT id, action, reason, ticker_or_isin, isin, signal_type
            FROM sent_ideas
            WHERE source_type = 'portfolio_alert' AND COALESCE(is_hidden, 0) = 0
            """
        ).fetchall()

        for row in rows:
            idea_id = row[0]
            action = (row[1] or "").upper()
            reason = (row[2] or "").upper()
            ticker = (row[3] or "").upper()
            isin = (row[4] or "").upper()
            key = isin or ticker

            text = action + " " + reason
            if any(pattern.upper() in text for pattern in bad_text_patterns):
                conn.execute("UPDATE sent_ideas SET is_hidden = 1 WHERE id = ?", (idea_id,))
                hidden += 1
                continue

            # Совет нейросети уже прошёл порог уверенности: молча убирать его нельзя, иначе он исчезает
            # после того, как ушёл в Telegram
            if row[5] != "llm_portfolio" and (key in default_bonds or key in safe_discount_bonds):
                # Не скрываем реальные тревоги: оферта или резкое дневное падение
                text = action + " " + reason
                if "ОФЕРТ" in text or "ПАДЕНИЕ" in text or "ОБВАЛ" in text:
                    continue
                # Защитные карточки (новость эмитента, кредитный стресс, оферта) не скрываем никогда
                if row[5] in _protective_signals():
                    continue
                conn.execute("UPDATE sent_ideas SET is_hidden = 1 WHERE id = ?", (idea_id,))
                hidden += 1
                continue

            if key not in portfolio_isins:
                conn.execute("UPDATE sent_ideas SET is_hidden = 1 WHERE id = ?", (idea_id,))
                hidden += 1

        conn.commit()
    return hidden


class SaleConflict(ValueError):
    """Продажа по устаревшей карточке или неверному количеству."""


def record_decision(
    idea_id: int,
    decision: str,
    db_path: Path | str | None = None,
    sold_quantity: float | None = None,
    sold_confirmed: bool = False,
    account_id: str | None = None,
    expected_holding: float | None = None,
) -> dict[str, Any]:
    """
    Сохраняет решение пользователя (accepted/rejected) и скрывает карточку.
    При accepted обновляет портфель только для явных сигналов:
      - ПРОДАТЬ / ЗАМЕНИТЬ → удалить позицию из portfolio;
      - КУПИТЬ по рыночной идее → только записать решение, НЕ добавлять фейковую позицию;
      - «Продал» на тревоге портфеля (продать / сократить / заменить): позиция удаляется из portfolio,
        а при указанном sold_quantity меньше имеющегося — количество уменьшается;
      - для карточки детектива `issuer_news` обновление портфеля требует отдельного `sold_confirmed=True`,
        чтобы старое «accepted» от кнопки «Понял» не считалось подтверждением продажи;
      - ВНИМАНИЕ / СЛЕДИТЬ и прочее → только скрыть карточку.
    """
    path = Path(db_path) if db_path else DB_PATH
    init_db(path)
    decision = (decision or "").strip().lower()
    if decision not in ("accepted", "rejected"):
        raise ValueError("decision must be 'accepted' or 'rejected'")

    with get_conn(path) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT id, ticker_or_isin, action, source_type, entry_price, name, isin, sec_type, secid, signal_type, user_decision, sale_applied "
            "FROM sent_ideas WHERE id = ?",
            (idea_id,),
        ).fetchone()
        if not row:
            raise ValueError(f"Idea {idea_id} not found")

        idea = dict(row)
        portfolio_changed: dict[str, Any] | None = None
        if decision == "accepted":
            action = (idea.get("action") or "").upper()
            source_type = idea.get("source_type")

            # «Продал» на тревоге «продать / сократить / заменить» убирает бумагу из портфеля;
            # если указано, что продана часть, — уменьшает количество
            # По типу сигнала и тому же правилу направления, по которому сайт рисует кнопку «Продал»
            # (learning.direction_from_action), а не по слову: «к продаже на пике» не содержит «продать» (12.11)
            import learning  # здесь: learning импортирует db
            is_sell_action = source_type == "portfolio_alert" and (
                idea.get("signal_type") in SELL_ALERT_SIGNALS
                or learning.direction_from_action(idea.get("action")) < 0
                or any(token in action for token in ("ПРОДА", "ЗАМЕНИТЬ", "СОКРАТ"))
            )
            is_buy_action = "КУПИТЬ" in action

            key = (idea.get("isin") or idea.get("ticker_or_isin") or "").upper()

            needs_explicit_sale = idea.get("signal_type") == "issuer_news" and is_sell_action
            sale_requested = bool(is_sell_action and key and (sold_confirmed or not needs_explicit_sale))
            if sale_requested and bool(idea.get("sale_applied")):
                return {"idea_id": idea_id, "decision": idea["user_decision"], "already_decided": True,
                        "portfolio_changed": None, "held_muted": None}

            # До скрытия карточки: один ISIN на двух счетах без account_id — отказ, карточка остаётся.
            held = None
            if sale_requested:
                held_rows = conn.execute(
                    "SELECT p.account_id, p.quantity, COALESCE(a.account_type, 'broker') AS account_type "
                    "FROM portfolio p LEFT JOIN accounts a ON a.account_id = p.account_id "
                    "WHERE UPPER(p.isin) = ? OR UPPER(p.secid) = ? "
                    "ORDER BY CASE COALESCE(a.account_type, 'broker') WHEN 'broker' THEN 0 ELSE 1 END, p.account_id",
                    (key, key),
                ).fetchall()
                if account_id:
                    held = next((r for r in held_rows if r[0] == account_id), None)
                elif len(held_rows) > 1:
                    return {
                        "ok": False, "decision": decision, "already_decided": False,
                        "portfolio_changed": None, "held_muted": None, "kept_muted": None,
                        "need_account": True,
                        "accounts": [
                            {"account_id": r[0], "account_type": r[2], "quantity": float(r[1] or 0)}
                            for r in held_rows
                        ],
                    }
                else:
                    held = held_rows[0] if held_rows else None
                if held is None and (account_id or sold_quantity is not None or expected_holding is not None):
                    raise SaleConflict("На выбранном счёте нет этой позиции. Обновите страницу.")
                if held:
                    available = float(held[1] or 0)
                    if expected_holding is not None and available != expected_holding:
                        raise SaleConflict("Остаток изменился. Обновите страницу и проверьте количество.")
                    if sold_quantity is not None and not (
                        0 < sold_quantity <= available and float(sold_quantity).is_integer()
                    ):
                        raise SaleConflict(f"Укажите целое количество от 1 до {available:g} шт.")
                    if "СОКРАТ" in action and sold_quantity is None:
                        raise SaleConflict("Укажите количество проданных бумаг.")

        conn.execute(
            "UPDATE sent_ideas SET user_decision = ?, is_hidden = 1 WHERE id = ?",
            (decision, idea_id),
        )

        if decision == "accepted":
            if sale_requested:
                # A deliberate sale intent is consumed once, even if the portfolio row is already absent.
                # This protects against a retried request after the user has since bought the paper again.
                conn.execute("UPDATE sent_ideas SET sale_applied = 1 WHERE id = ?", (idea_id,))
                has_multi = bool(account_id) or conn.execute(
                    "SELECT 1 FROM accounts WHERE account_type = 'iis3' LIMIT 1"
                ).fetchone() is not None
                trade_acc = held[0] if held else account_id
                if held and sold_quantity and sold_quantity < float(held[1] or 0):
                    left = float(held[1]) - sold_quantity
                    conn.execute(
                        "UPDATE portfolio SET quantity = ?, value_rub = value_rub * ? / ? WHERE account_id = ? AND (UPPER(isin) = ? OR UPPER(secid) = ?)",
                        (left, left, float(held[1]), held[0], key, key),
                    )
                    portfolio_changed = {"operation": "reduced", "isin": key, "quantity": left}
                    if has_multi:
                        portfolio_changed["account_id"] = held[0]
                    if trade_acc or not has_multi:
                        rem = float(sold_quantity)
                        now_ts = _now()
                        where_acc = "AND account_id = ?" if trade_acc else ""
                        params_q: list[Any] = ([trade_acc] if trade_acc else []) + [key, key]
                        open_trades = conn.execute(
                            f"SELECT * FROM user_trades "
                            f"WHERE status = 'open' AND direction > 0 {where_acc} "
                            f"AND (UPPER(isin) = ? OR UPPER(secid) = ?) ORDER BY opened_at ASC, id ASC",
                            tuple(params_q),
                        ).fetchall()
                        for tr in open_trades:
                            if rem <= 1e-9:
                                break
                            tr_id = tr["id"]
                            t_qty = tr["quantity"]
                            if t_qty is None or float(t_qty) <= 0:
                                conn.execute(
                                    "UPDATE user_trades SET updated_at = ?, "
                                    "note = 'продано частично по сигналу (оценка до отчёта)' WHERE id = ?",
                                    (now_ts, tr_id),
                                )
                                continue
                            t_qty_f = float(t_qty)
                            if rem >= t_qty_f - 1e-9:
                                conn.execute(
                                    "UPDATE user_trades SET status = 'closed', exit_price = COALESCE(last_price, entry_price), "
                                    "closed_at = ?, updated_at = ?, exit_basis = 'assumed', exit_price_src = 'estimated', "
                                    "note = 'оценка до отчёта (продано по сигналу)' WHERE id = ?",
                                    (now_ts, now_ts, tr_id),
                                )
                                rem -= t_qty_f
                            else:
                                sold_part = round(rem, 6)
                                if float(sold_part).is_integer():
                                    sold_part = int(sold_part)
                                new_qty = round(t_qty_f - rem, 6)
                                if float(new_qty).is_integer():
                                    new_qty = int(new_qty)
                                orig_amt = float(tr["amount_rub"]) if tr["amount_rub"] is not None else None
                                new_amt = (orig_amt * new_qty / t_qty_f) if orig_amt is not None else None
                                sold_amt = (orig_amt * sold_part / t_qty_f) if orig_amt is not None else None
                                note_txt = f"продано частично по сигналу: осталось {new_qty:g} шт. (оценка до отчёта)"
                                conn.execute(
                                    "UPDATE user_trades SET quantity = ?, amount_rub = ?, updated_at = ?, note = ? WHERE id = ?",
                                    (new_qty, new_amt, now_ts, note_txt, tr_id),
                                )
                                est_exit = tr["last_price"] if tr["last_price"] is not None else tr["entry_price"]
                                conn.execute(
                                    "INSERT INTO user_trades ("
                                    "account_id, idea_id, isin, secid, sec_type, name, direction, "
                                    "entry_price, benchmark, bench_entry, target_pct, horizon_days, opened_at, "
                                    "last_price, last_bench, updated_at, alerts_sent, status, exit_price, closed_at, "
                                    "quantity, amount_rub, stop_pct, basis, exit_basis, price_src, exit_price_src, note"
                                    ") VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', 'closed', ?, ?, ?, ?, ?, 'manual', 'assumed', ?, 'estimated', ?)",
                                    (
                                        tr["account_id"], tr["isin"], tr["secid"], tr["sec_type"], tr["name"], tr["direction"],
                                        tr["entry_price"], tr["benchmark"], tr["bench_entry"], tr["target_pct"], tr["horizon_days"], tr["opened_at"],
                                        tr["last_price"], tr["last_bench"], now_ts, est_exit, now_ts,
                                        sold_part, sold_amt, tr["stop_pct"], tr["price_src"],
                                        "оценка до отчёта (частичная продажа по сигналу)",
                                    ),
                                )
                                rem = 0.0
                elif held:
                    conn.execute("DELETE FROM portfolio WHERE account_id = ? AND (UPPER(isin) = ? OR UPPER(secid) = ?)", (held[0], key, key))
                    portfolio_changed = {"operation": "sold", "isin": key}
                    if has_multi:
                        portfolio_changed["account_id"] = held[0]
                    # Продажа закрывает открытые сделки по этой бумаге на том же счёте с пометкой оценки до отчёта
                    # (без account_id — только если бумага была на одном счёте; иначе чужой счёт не трогаем).
                    if trade_acc:
                        conn.execute(
                            "UPDATE user_trades SET status = 'closed', exit_price = COALESCE(last_price, entry_price), "
                            "closed_at = ?, updated_at = ?, exit_basis = 'assumed', exit_price_src = 'estimated', "
                            "note = 'оценка до отчёта (продано по сигналу)' "
                            "WHERE status = 'open' AND direction > 0 AND account_id = ? "
                            "AND (UPPER(isin) = ? OR UPPER(secid) = ?)",
                            (_now(), _now(), trade_acc, key, key),
                        )
                    elif not has_multi:
                        conn.execute(
                            "UPDATE user_trades SET status = 'closed', exit_price = COALESCE(last_price, entry_price), "
                            "closed_at = ?, updated_at = ?, exit_basis = 'assumed', exit_price_src = 'estimated', "
                            "note = 'оценка до отчёта (продано по сигналу)' "
                            "WHERE status = 'open' AND direction > 0 AND (UPPER(isin) = ? OR UPPER(secid) = ?)",
                            (_now(), _now(), key, key),
                        )

            elif is_buy_action and source_type == "market_idea" and key:
                # Принято решение купить — фиксируем, но НЕ добавляем позицию в portfolio
                # (чтобы не портить точную стоимость отчёта ВТБ до загрузки нового отчёта)
                portfolio_changed = {
                    "operation": "accepted_buy_decision",
                    "isin": key,
                    "entry_price": idea.get("entry_price"),
                }

        conn.commit()
    # «Оставить» на тревоге по облигации (решение пользователя 11.11, уточнено консилиумом 12.11):
    #  - бумага уже в дефолте (цена ниже 25% или была карточка о неплатеже) — её держат ради выплат,
    #    больше не тревожить вовсе (список «держу после дефолта», снимается только руками — unmute_held_bond);
    #  - бумага ещё платит (кредитный стресс, новость разведки) — не повторять именно эту тревогу по этой бумаге;
    #    неплатёж и резкое снижение рейтинга по ней всё равно придут (learning.save_idea);
    #  - совет нейросети — только скрыть карточку.
    held = kept = None
    signal = idea.get("signal_type")
    if (decision == "rejected" and idea.get("source_type") == "portfolio_alert"
            and signal != "bond_offer"  # «не подавать на оферту» — не «держу после дефолта»
            and (signal in HELD_MUTED_SIGNALS or idea.get("sec_type") in ("bond", "eurobond"))):
        key = (idea.get("isin") or idea.get("ticker_or_isin") or "").upper() or None
        if key and is_defaulted_bond(key, db_path=path):
            held = key
            add_held_bond(key, db_path=path)
        elif key and signal in HELD_MUTED_SIGNALS:
            kept = key
            add_kept_alert(key, signal, db_path=path)
    return {"ok": True, "decision": decision, "already_decided": False,
            "portfolio_changed": portfolio_changed, "held_muted": held,
            "kept_muted": kept}


# ---------------------------------------------------------------------------
# Список «держу после дефолта»: isin облигаций УЖЕ в дефолте, по которым пользователь нажал «Оставить».
# По ним агент не шлёт тревог (кредитный стресс, разведка, раскрытия) и не тратит запросы разведки.
# ---------------------------------------------------------------------------
HELD_BONDS_KEY = "held_after_default"
HELD_MUTED_SIGNALS = {"bond_credit_stress", "issuer_news"}
SELL_ALERT_SIGNALS = {"stock_peak", "bond_credit_stress"}  # тревоги, где «Продал» = бумага продана


def get_held_bonds(db_path: Path | str | None = None) -> set[str]:
    return {str(i).upper() for i in (get_state(HELD_BONDS_KEY, [], db_path=db_path) or [])}


def add_held_bond(isin: str, db_path: Path | str | None = None) -> None:
    held = get_held_bonds(db_path)
    held.add(isin.upper())
    set_state(HELD_BONDS_KEY, sorted(held), db_path=db_path)


def is_defaulted_bond(isin: str, db_path: Path | str | None = None) -> bool:
    """Бумага уже в дефолте: цена в портфеле ниже 25% номинала, или была карточка «не платит вовремя»
    и рынок с ней согласен (цена ниже 60%). Сама карточка — не доказательство: разведка ставит эту фразу
    и на иски о банкротстве от кредиторов (ложная тревога «Полипласт» 09.11)."""
    from learning import DEFAULT_PRICE_MIN  # здесь: learning импортирует db
    from tg_notifier import DEFAULT_MARK
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        row = conn.execute(
            "SELECT live_price, report_price FROM portfolio WHERE UPPER(isin) = ? AND sec_type IN ('bond', 'eurobond')",
            (isin.upper(),),
        ).fetchone()
        price = next((float(v) for v in (row or ()) if v not in (None, "") and float(v) > 0), None)
        if price is None or price >= DEFAULT_CARD_PRICE_MAX:
            return False
        if price < DEFAULT_PRICE_MIN:
            return True
        return conn.execute("SELECT 1 FROM sent_ideas WHERE UPPER(isin) = ? AND instr(reason, ?) > 0 LIMIT 1",
                            (isin.upper(), DEFAULT_MARK)).fetchone() is not None


def get_defaulted_isins(portfolio: list[dict[str, Any]], db_path: Path | str | None = None) -> set[str]:
    """Пакетная версия is_defaulted_bond для списка позиций портфеля: 0 или 1 запрос к sent_ideas."""
    from learning import DEFAULT_PRICE_MIN
    from tg_notifier import DEFAULT_MARK

    defaulted: set[str] = set()
    need_card_check: set[str] = set()
    for p in portfolio:
        # У фондов и акций цена в рублях, у облигаций — процент номинала.
        if p.get("sec_type") and p["sec_type"] not in ("bond", "eurobond"):
            continue
        isin = str(p.get("isin") or "").strip().upper()
        if not isin:
            continue
        price = None
        for key in ("live_price", "report_price"):
            v = p.get(key)
            if v not in (None, ""):
                try:
                    fv = float(v)
                    if fv > 0:
                        price = fv
                        break
                except (TypeError, ValueError):
                    pass
        if price is None or price >= DEFAULT_CARD_PRICE_MAX:
            continue
        if price < DEFAULT_PRICE_MIN:
            defaulted.add(isin)
        else:
            need_card_check.add(isin)
    if need_card_check:
        path = Path(db_path) if db_path else DB_PATH
        placeholders = ",".join("?" for _ in need_card_check)
        with get_conn(path) as conn:
            rows = conn.execute(
                f"SELECT DISTINCT UPPER(isin) FROM sent_ideas WHERE UPPER(isin) IN ({placeholders}) AND instr(reason, ?) > 0",
                (*sorted(need_card_check), DEFAULT_MARK),
            ).fetchall()
            defaulted.update(r[0] for r in rows if r and r[0])
    return defaulted


DEFAULT_CARD_PRICE_MAX = 60.0  # карточка о неплатеже считается дефолтом, только если цена ниже
KEPT_ALERTS_KEY = "kept_bond_alerts"  # «ISIN|signal_type»: «Оставить» на тревоге по ещё платящей облигации


def get_kept_alerts(db_path: Path | str | None = None) -> set[str]:
    return {str(i).upper() for i in (get_state(KEPT_ALERTS_KEY, [], db_path=db_path) or [])}


def add_kept_alert(isin: str, signal_type: str, db_path: Path | str | None = None) -> None:
    kept = get_kept_alerts(db_path)
    kept.add(f"{isin}|{signal_type}".upper())
    set_state(KEPT_ALERTS_KEY, sorted(kept), db_path=db_path)


def unmute_held_bond(isin: str, db_path: Path | str | None = None) -> bool:
    """Снять глушение руками: python -c "import db; db.unmute_held_bond('RU000...')". True — было в списке."""
    held = get_held_bonds(db_path)
    if isin.upper() not in held:
        return False
    held.discard(isin.upper())
    set_state(HELD_BONDS_KEY, sorted(held), db_path=db_path)
    return True


def unmute_kept_alerts(isin: str, db_path: Path | str | None = None) -> bool:
    """Снять «не повторять» по бумаге руками. True — что-то было."""
    kept = get_kept_alerts(db_path)
    left = {k for k in kept if not k.startswith(isin.upper() + "|")}
    if left == kept:
        return False
    set_state(KEPT_ALERTS_KEY, sorted(left), db_path=db_path)
    return True


def hide_all_ideas(
    source_type: str | None = None,
    db_path: Path | str | None = None,
) -> int:
    """Скрывает идеи (is_hidden=1) вместо удаления. Возвращает число скрытых строк."""
    path = Path(db_path) if db_path else DB_PATH
    init_db(path)
    with get_conn(path) as conn:
        if source_type:
            cur = conn.execute(
                "UPDATE sent_ideas SET is_hidden = 1 WHERE source_type = ?",
                (source_type,),
            )
        else:
            cur = conn.execute("UPDATE sent_ideas SET is_hidden = 1")
        conn.commit()
        return cur.rowcount


def get_journal_ideas_to_evaluate(db_path: Path | str | None = None) -> list[dict[str, Any]]:
    """Идеи журнала прогнозов, которые ещё ждут итоговой оценки."""
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM sent_ideas
            WHERE COALESCE(in_stats, 0) = 1
              AND evaluated_at IS NULL
              AND signal_type IS NOT NULL
            ORDER BY created_at ASC, id ASC
            """
        ).fetchall()
        return [dict(row) for row in rows]


def save_journal_evaluation(
    idea_id: int,
    entry_date: str,
    eval_date: str,
    eval_price: float | None,
    return_pct: float,
    bench_return_pct: float,
    excess_pct: float,
    outcome: str,
    cost_pct: float | None = None,
    db_path: Path | str | None = None,
    *, eval_quality: str | None = None,
) -> bool:
    """Записывает итог идеи один раз: повторная оценка той же идеи невозможна."""
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        cur = conn.execute(
            """
            UPDATE sent_ideas
            SET entry_date = ?, eval_date = ?, eval_price = ?, return_pct = ?,
                bench_return_pct = ?, excess_pct = ?, outcome = ?, evaluated_at = ?, cost_pct = ?, eval_quality = ?
            WHERE id = ? AND evaluated_at IS NULL
            """,
            (entry_date, eval_date, eval_price, return_pct, bench_return_pct,
             excess_pct, outcome, _now(), cost_pct, eval_quality, idea_id),
        )
        conn.commit()
        return cur.rowcount > 0


def get_latest_regime(db_path: Path | str | None = None, *, not_before: datetime | None = None) -> dict[str, Any]:
    """Последний сохранённый снимок рынка (ключевая ставка, тренд IMOEX) — без сетевых запросов."""
    import json

    path = Path(db_path) if db_path else DB_PATH
    cutoff = not_before.isoformat() if not_before else None
    with get_conn(path) as conn:
        row = conn.execute(
            "SELECT regime FROM sent_ideas WHERE regime IS NOT NULL "
            "AND (? IS NULL OR datetime(created_at) >= datetime(?)) ORDER BY id DESC LIMIT 1",
            (cutoff, cutoff),
        ).fetchone()
    try:
        return json.loads(row[0]) if row else {}
    except (TypeError, ValueError):
        return {}


def get_last_portfolio_update(db_path: Path | str | None = None) -> str | None:
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        row = conn.execute("SELECT MAX(REPLACE(updated_at, '#bp', '')) FROM portfolio").fetchone()
    return row[0] if row else None


def get_visible_cards(db_path: Path | str | None = None) -> list[dict[str, Any]]:
    """Карточки, которые сейчас видит пользователь."""
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM sent_ideas
            WHERE COALESCE(is_hidden, 0) = 0 AND source_type IN ('portfolio_alert', 'market_idea')
            """
        ).fetchall()
        return [item for item in map(dict, rows) if not archived_instrument(item, db_path=path)]


def move_to_shadow(idea_id: int, db_path: Path | str | None = None) -> None:
    """Убирает карточку с глаз, но оставляет прогноз в журнале — его итог всё равно посчитается."""
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        conn.execute("UPDATE sent_ideas SET source_type = 'shadow_hypothesis' WHERE id = ?", (idea_id,))
        conn.commit()


def hide_idea(idea_id: int, db_path: Path | str | None = None) -> None:
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        conn.execute("UPDATE sent_ideas SET is_hidden = 1 WHERE id = ?", (idea_id,))
        conn.commit()


def has_card(isin: str, action: str, since: str, db_path: Path | str | None = None) -> bool:
    """Была ли уже такая карточка по бумаге (в том числе скрытая пользователем) начиная с даты."""
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        row = conn.execute(
            "SELECT 1 FROM sent_ideas WHERE UPPER(isin) = UPPER(?) AND action = ? AND created_at >= ? LIMIT 1",
            (isin, action, since),
        ).fetchone()
        return row is not None


def hide_offer_cards(isin: str, db_path: Path | str | None = None) -> int:
    """Скрывает прежние карточки об оферте по бумаге — на виду остаётся только актуальный совет."""
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        cur = conn.execute(
            """
            UPDATE sent_ideas SET is_hidden = 1
            WHERE UPPER(isin) = UPPER(?) AND source_type = 'portfolio_alert'
              AND (action LIKE '%Оферта%' OR reason LIKE '%оферт%')
            """,
            (isin,),
        )
        conn.commit()
        return cur.rowcount


def save_issuer_report(
    issuer: str,
    isins: list[str],
    severity: str,
    summary: str,
    events: list[dict[str, Any]],
    db_path: Path | str | None = None,
) -> None:
    import json

    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        conn.execute(
            "INSERT INTO issuer_reports (issuer, isins, severity, summary, events, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (issuer, ",".join(isins), severity, summary, json.dumps(events, ensure_ascii=False), _now()),
        )
        conn.commit()


def get_last_issuer_report_time(db_path: Path | str | None = None) -> str | None:
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        row = conn.execute("SELECT MAX(created_at) FROM issuer_reports").fetchone()
        return row[0] if row else None


def get_issuer_last_checked(db_path: Path | str | None = None) -> dict[str, str]:
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        rows = conn.execute("SELECT issuer, MAX(created_at) FROM issuer_reports GROUP BY issuer").fetchall()
        return {r[0]: r[1] for r in rows}


def get_issuer_reports(since: str, db_path: Path | str | None = None) -> list[dict[str, Any]]:
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        rows = conn.execute(
            "SELECT * FROM issuer_reports WHERE created_at >= ? ORDER BY created_at DESC", (since,)
        ).fetchall()
        return [dict(r) for r in rows]


def exclude_from_stats(idea_id: int, db_path: Path | str | None = None) -> None:
    """Снимает прогноз с учёта, если его невозможно оценить."""
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        conn.execute("UPDATE sent_ideas SET in_stats = 0 WHERE id = ?", (idea_id,))
        conn.commit()


_SIGNAL_SECURITY_EXPR = "COALESCE(NULLIF(UPPER(TRIM({isin})), ''), UPPER(TRIM(COALESCE({ticker}, ''))))"
_SIGNAL_SECURITY_SQL = _SIGNAL_SECURITY_EXPR.format(isin="isin", ticker="ticker_or_isin")
_SIGNAL_SECURITY_INPUT_SQL = _SIGNAL_SECURITY_EXPR.format(isin="?", ticker="?")
_OPEN_SIGNAL_WHERE = "COALESCE(in_stats, 0) = 1 AND evaluated_at IS NULL AND signal_type IS NOT NULL"


def get_open_signal_keys(db_path: Path | str | None = None) -> set[tuple[str, str]]:
    """Пары (бумага, сигнал), по которым прогноз ещё не оценён — чтобы не открывать такой же повторно
    и не засчитывать одно движение рынка несколько раз."""
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        rows = conn.execute(
            f"SELECT DISTINCT {_SIGNAL_SECURITY_SQL}, signal_type FROM sent_ideas WHERE {_OPEN_SIGNAL_WHERE}"
        ).fetchall()
        return {(row[0] or "", row[1]) for row in rows}


def count_open_journal(db_path: Path | str | None = None) -> int:
    """Сколько прогнозов журнала ещё ждут своего срока."""
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM sent_ideas WHERE COALESCE(in_stats, 0) = 1 AND evaluated_at IS NULL"
        ).fetchone()[0]


def get_live_results(db_path: Path | str | None = None) -> list[dict[str, Any]]:
    """Оценённые идеи журнала (живая проверка) — сырьё для статистики сигналов."""
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        rows = conn.execute(
            """
            SELECT id, signal_type, source_type, probability, excess_pct, entry_date, eval_date,
                   evaluated_at, horizon_days, rule_rev, eval_quality
            FROM sent_ideas
            WHERE COALESCE(in_stats, 0) = 1
              AND evaluated_at IS NOT NULL
              AND excess_pct IS NOT NULL
            ORDER BY eval_date ASC, id ASC
            """
        ).fetchall()
        return [dict(row) for row in rows]


# ---------------------------------------------------------------------------
# daily_bars — кэш дневной истории MOEX
# ---------------------------------------------------------------------------

_BAR_FIELDS = ("close", "value_rub", "accint", "facevalue", "couponvalue", "yield_pct", "tr")


def valid_trade_date(value: Any) -> bool:
    """Дата бара: строго YYYY-MM-DD, день существует и не дальше завтра по Москве.

    Завтра допустим — незакрытая свеча сегодняшнего дня и сдвиг поясов относительно UTC.
    Дальше (в том числе 2099-12-31) — нет. Московский день считается здесь, без calendar_utils:
    тот модуль тянет market_history, а market_history уже импортирует db.
    """
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return False
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return False
    if parsed.isoformat() != value:
        return False
    today = datetime.now(timezone.utc).astimezone(_MSK_TZ).date()
    return parsed <= today + timedelta(days=1)


def upsert_bars(secid: str, bars: Iterable[dict[str, Any]], db_path: Path | str | None = None) -> int:
    path = Path(db_path) if db_path else DB_PATH
    rows = [
        (secid, b["trade_date"], *(b.get(f) for f in _BAR_FIELDS))
        for b in bars
        if valid_trade_date(b.get("trade_date"))
    ]
    if not rows:
        return 0
    with get_conn(path) as conn:
        conn.executemany(
            f"""
            INSERT OR REPLACE INTO daily_bars (secid, trade_date, {', '.join(_BAR_FIELDS)})
            VALUES (?, ?, {', '.join('?' * len(_BAR_FIELDS))})
            """,
            rows,
        )
        conn.commit()
    return len(rows)


def get_bars(
    secid: str,
    start: str | None = None,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Дневные бары бумаги по возрастанию даты (start — включительно, 'YYYY-MM-DD')."""
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        rows = conn.execute(
            "SELECT * FROM daily_bars WHERE secid = ? AND trade_date >= ? ORDER BY trade_date ASC",
            (secid, start or "0000-00-00"),
        ).fetchall()
        return [dict(row) for row in rows if valid_trade_date(row["trade_date"])]


def get_first_bar_date(secid: str, db_path: Path | str | None = None) -> str | None:
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        rows = conn.execute(
            "SELECT trade_date FROM daily_bars WHERE secid = ? ORDER BY trade_date ASC",
            (secid,),
        ).fetchall()
        for row in rows:
            if valid_trade_date(row[0]):
                return row[0]
        return None


def get_last_bar(secid: str, db_path: Path | str | None = None) -> dict[str, Any] | None:
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        rows = conn.execute(
            "SELECT * FROM daily_bars WHERE secid = ? ORDER BY trade_date DESC",
            (secid,),
        ).fetchall()
        for row in rows:
            if valid_trade_date(row["trade_date"]):
                return dict(row)
        return None


def get_prev_bar(secid: str, before_date: str, db_path: Path | str | None = None) -> dict[str, Any] | None:
    """Последний бар строго раньше before_date с известным индексом tr."""
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        rows = conn.execute(
            "SELECT * FROM daily_bars WHERE secid = ? AND trade_date < ? AND tr IS NOT NULL "
            "ORDER BY trade_date DESC",
            (secid, before_date),
        ).fetchall()
        for row in rows:
            if valid_trade_date(row["trade_date"]):
                return dict(row)
        return None


# ---------------------------------------------------------------------------
# signal_stats — что агент знает о своих сигналах
# ---------------------------------------------------------------------------

def replace_signal_stats(
    source: str,
    stats: Iterable[dict[str, Any]],
    db_path: Path | str | None = None,
) -> None:
    """Заменяет статистику одного источника (backtest_train / backtest_test / live) для текущих версий правил.
    Строки старых версий правила остаются в базе для истории. Каждая строка stats несёт свой rule_rev
    (нет — берётся текущий)."""
    import learning  # поздний импорт: learning импортирует db
    path = Path(db_path) if db_path else DB_PATH
    now = _now()
    stats = [{**s, "rule_rev": s.get("rule_rev") or learning.current_rule_rev(s["signal_type"])} for s in stats]
    with get_conn(path) as conn:
        for row in conn.execute("SELECT signal_type, rule_rev FROM signal_stats WHERE source = ?", (source,)).fetchall():
            if row[1] == learning.current_rule_rev(row[0]):
                conn.execute("DELETE FROM signal_stats WHERE source = ? AND signal_type = ? AND rule_rev = ?",
                             (source, row[0], row[1]))
        conn.executemany(
            """
            INSERT OR REPLACE INTO signal_stats (
                signal_type, source, n, hits, ties, mean_excess, std_excess, period_from, period_to, updated_at, rule_rev,
                eval_method
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (s["signal_type"], source, s["n"], s["hits"], s.get("ties", 0), s.get("mean_excess"),
                 s.get("std_excess"), s.get("period_from"), s.get("period_to"), now, s["rule_rev"], s.get("eval_method"))
                for s in stats
            ],
        )
        conn.commit()


def get_signal_stats(db_path: Path | str | None = None) -> list[dict[str, Any]]:
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        rows = conn.execute("SELECT * FROM signal_stats ORDER BY signal_type, source").fetchall()
        return [dict(row) for row in rows]


# ---------------------------------------------------------------------------
# user_trades — «Мои сделки»
# ---------------------------------------------------------------------------

def open_trade(trade: dict[str, Any], db_path: Path | str | None = None) -> int | None:
    """Открывает сделку по идее. Повторное «Принял» по той же идее новую сделку не создаёт."""
    path = Path(db_path) if db_path else DB_PATH
    fields = ("account_id", "idea_id", "isin", "secid", "sec_type", "name", "direction", "entry_price",
              "benchmark", "bench_entry", "target_pct", "horizon_days", "quantity", "amount_rub", "stop_pct",
              "basis", "base_qty", "advised_qty", "price_src")
    with get_conn(path) as conn:
        acc_id = trade.get("account_id") or _primary_broker_account_id(conn)
        trade_row = {**trade, "account_id": acc_id, "basis": trade.get("basis") or "manual"}
        cur = conn.execute(
            f"""
            INSERT OR IGNORE INTO user_trades ({', '.join(fields)}, opened_at, last_price, last_bench, updated_at)
            VALUES ({', '.join('?' * len(fields))}, ?, ?, ?, ?)
            """,
            (*(trade_row.get(f) for f in fields), _now(), trade_row["entry_price"], trade_row.get("bench_entry"), _now()),
        )
        conn.commit()
        return cur.lastrowid if cur.rowcount else None


def get_trades(
    status: str | None = None,
    db_path: Path | str | None = None,
    *,
    account_id: str | None = None,
    account_type: str | None = None,
) -> list[dict[str, Any]]:
    path = Path(db_path) if db_path else DB_PATH
    clauses: list[str] = []
    params: list[Any] = []
    if status:
        clauses.append("t.status = ?")
        params.append(status)
    if account_id:
        clauses.append("t.account_id = ?")
        params.append(account_id)
    if account_type:
        clauses.append("COALESCE(a.account_type, 'broker') = ?")
        params.append(account_type)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    order = "t.opened_at DESC" if status else "t.status = 'closed', t.opened_at DESC"
    with get_conn(path) as conn:
        rows = conn.execute(
            f"""
            SELECT t.*, COALESCE(a.account_type, 'broker') AS account_type, COALESCE(a.label, 'БС') AS account_label
            FROM user_trades t
            LEFT JOIN accounts a ON a.account_id = t.account_id
            {where}
            ORDER BY {order}
            """,
            params,
        ).fetchall()
        return [dict(r) for r in rows]


def get_trade(trade_id: int, db_path: Path | str | None = None) -> dict[str, Any] | None:
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        row = conn.execute("SELECT * FROM user_trades WHERE id = ?", (trade_id,)).fetchone()
        return dict(row) if row else None


def update_trade_mark(
    trade_id: int,
    last_price: float,
    last_bench: float | None,
    alerts_sent: str | None = None,
    db_path: Path | str | None = None,
) -> None:
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        conn.execute(
            """
            UPDATE user_trades
            SET last_price = ?, last_bench = COALESCE(?, last_bench), updated_at = ?,
                alerts_sent = COALESCE(?, alerts_sent)
            WHERE id = ?
            """,
            (last_price, last_bench, _now(), alerts_sent, trade_id),
        )
        conn.commit()


def set_trade_entry(
    trade_id: int,
    entry_price: float,
    amount_rub: float | None,
    db_path: Path | str | None = None,
) -> bool:
    """Настоящая цена покупки из ВТБ вместо биржевой на момент «Принял»."""
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        cur = conn.execute(
            "UPDATE user_trades SET entry_price = ?, amount_rub = ?, updated_at = ? WHERE id = ?",
            (entry_price, amount_rub, _now(), trade_id),
        )
        conn.commit()
        return cur.rowcount > 0


def set_trade_exit(trade_id: int, exit_price: float, db_path: Path | str | None = None) -> bool:
    """Настоящая цена продажи у закрытой сделки."""
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        cur = conn.execute(
            "UPDATE user_trades SET exit_price = ?, last_price = ?, updated_at = ? WHERE id = ? AND status = 'closed'",
            (exit_price, exit_price, _now(), trade_id),
        )
        conn.commit()
        return cur.rowcount > 0


def close_trade(
    trade_id: int,
    exit_price: float,
    last_bench: float | None,
    db_path: Path | str | None = None,
) -> bool:
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        cur = conn.execute(
            """
            UPDATE user_trades
            SET status = 'closed', exit_price = ?, last_price = ?, last_bench = COALESCE(?, last_bench),
                closed_at = ?, updated_at = ?
            WHERE id = ? AND status = 'open'
            """,
            (exit_price, exit_price, last_bench, _now(), _now(), trade_id),
        )
        conn.commit()
        return cur.rowcount > 0


def set_trade_size(
    trade_id: int,
    quantity: float | None,
    amount_rub: float | None,
    db_path: Path | str | None = None,
) -> bool:
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        cur = conn.execute(
            "UPDATE user_trades SET quantity = ?, amount_rub = ?, updated_at = ? WHERE id = ?",
            (quantity, amount_rub, _now(), trade_id),
        )
        conn.commit()
        return cur.rowcount > 0


_TRADE_EDITABLE = ("status", "entry_price", "exit_price", "last_price", "closed_at", "quantity", "amount_rub",
                   "basis", "exit_basis", "base_qty", "advised_qty", "price_src", "exit_price_src", "note", "alerts_sent")


def set_trade_fields(trade_id: int, db_path: Path | str | None = None, **fields: Any) -> bool:
    """Правит перечисленные поля сделки (сверка с портфелем, «Не покупал», «Не продавал»)."""
    bad = set(fields) - set(_TRADE_EDITABLE)
    if bad or not fields:
        raise ValueError(f"нельзя править поля сделки: {sorted(bad)}")
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        cur = conn.execute(
            f"UPDATE user_trades SET {', '.join(f'{k} = ?' for k in fields)}, updated_at = ? WHERE id = ?",
            (*fields.values(), _now(), trade_id),
        )
        conn.commit()
        return cur.rowcount > 0


def set_trade_fields_if(trade_id: int, expect: dict[str, Any], db_path: Path | str | None = None, **fields: Any) -> bool:
    """Как set_trade_fields, но только если поля expect в базе не изменились с момента чтения записи.
    Сверка с отчётом идёт долго; за это время кнопка или сигнал могли изменить запись — тогда False."""
    bad = set(fields) - set(_TRADE_EDITABLE)
    if bad or not fields:
        raise ValueError(f"нельзя править поля сделки: {sorted(bad)}")
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        cur = conn.execute(
            f"UPDATE user_trades SET {', '.join(f'{k} = ?' for k in fields)}, updated_at = ? WHERE id = ?"
            + "".join(f" AND {k} IS ?" for k in expect),
            (*fields.values(), _now(), trade_id, *expect.values()),
        )
        conn.commit()
        return cur.rowcount > 0


def get_holdings(db_path: Path | str | None = None, *, account_id: str | None = None) -> dict[str, float]:
    """Сколько каждой бумаги на счёте (или по всем счетам) со знаком (шорт — минус). Ключи — ISIN и тикер, заглавными."""
    path = Path(db_path) if db_path else DB_PATH
    out: dict[str, float] = {}
    with get_conn(path) as conn:
        if account_id:
            rows = list(conn.execute("SELECT isin, secid, quantity FROM portfolio WHERE account_id = ?", (account_id,)))
            acc_row = conn.execute("SELECT account_type FROM accounts WHERE account_id = ?", (account_id,)).fetchone()
            if not acc_row or acc_row[0] == "broker":
                rows += list(conn.execute("SELECT isin, secid, quantity FROM short_positions"))
        else:
            rows = list(conn.execute("SELECT isin, secid, quantity FROM portfolio")) \
                + list(conn.execute("SELECT isin, secid, quantity FROM short_positions"))
    for isin, secid, qty in rows:
        for key in {(isin or "").upper(), (secid or "").upper()} - {""}:
            out[key] = out.get(key, 0.0) + float(qty or 0)
    return out


# ---------------------------------------------------------------------------
# agent_state — служебные значения; short_positions, short_fees — шорты из отчёта
# ---------------------------------------------------------------------------


def set_state(key: str, value: Any, db_path: Path | str | None = None) -> None:
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        conn.execute(
            """
            INSERT INTO agent_state (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, json.dumps(value, ensure_ascii=False), _now()),
        )
    if key == LISTING_KEY:
        _load_listing(path, value)
    _invalidate_caches()


def get_state(key: str, default: Any = None, db_path: Path | str | None = None) -> Any:
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        row = conn.execute("SELECT value FROM agent_state WHERE key = ?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def prune_state(prefix: str, before_iso: str, db_path: Path | str | None = None) -> int:
    """Удаляет ключи agent_state с префиксом prefix, не обновлявшиеся раньше before_iso."""
    path = Path(db_path) if db_path else DB_PATH
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    with get_conn(path) as conn:
        cur = conn.execute("DELETE FROM agent_state WHERE key LIKE ? ESCAPE '\\' AND updated_at < ?",
                           (escaped + "%", before_iso))
        conn.commit()
        return cur.rowcount


def update_state(
    key: str,
    fn: Callable[[Any], tuple[Any, bool]],
    default: Any = None,
    db_path: Path | str | None = None,
) -> Any:
    """Атомарное чтение-изменение-запись ключа agent_state (BEGIN IMMEDIATE в SQLite)."""
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT value FROM agent_state WHERE key = ?", (key,)).fetchone()
        cur = json.loads(row[0]) if row else default
        new_val, changed = fn(cur)
        if changed:
            conn.execute(
                """
                INSERT INTO agent_state (key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, json.dumps(new_val, ensure_ascii=False), _now()),
            )
    if changed:
        if key == LISTING_KEY:
            _load_listing(path, new_val)
        _invalidate_caches()
    return new_val


TASK_LOG_KEEP_DAYS = 90
# Имя переменной окружения с секретом: слово целиком между подчёркиваниями или на краю имени,
# иначе MONKEY/TOKENIZERS_* попадали бы под очистку и портили обычный текст.
_SECRET_NAME_RE = re.compile(
    r"(?:^|_)(?:KEY|TOKEN|PASSWORD|PASSWD|PASS|PASSPHRASE|SECRET|CREDENTIAL)(?:_|$)", re.IGNORECASE)


def scrub_secrets(text: str) -> str:
    """Вырезает из текста ключ бота и значения всех переменных окружения, похожих на секреты.

    Сначала применяется tg_notifier._scrub_token (шаблон ключа бота «bot<id>:…»), затем значения
    всех переменных, у которых имя содержит отдельным словом KEY/TOKEN/PASSWORD/PASSWD/PASS/
    PASSPHRASE/SECRET/CREDENTIAL (без учёта регистра), а значение непустое и не короче 6 символов:
    короткие значения не вырезаются, иначе посыпался бы обычный текст. Длинные значения заменяются
    раньше коротких, чтобы секрет, содержащий другой секрет, не оставлял хвоста. Сама не падает:
    любой сбой очистки возвращает то, что успели вырезать.
    """
    from tg_notifier import _scrub_token
    clean = _scrub_token(str(text or ""))
    try:
        secrets = []
        for name, value in os.environ.items():
            if not _SECRET_NAME_RE.search(name):
                continue
            value = str(value or "").strip()
            if len(value) >= 6:
                secrets.append(value)
        for value in sorted(set(secrets), key=len, reverse=True):
            clean = clean.replace(value, "***")
    except Exception as exc:  # noqa: BLE001 — очистка лога не должна ронять задачу
        print(f"[db] scrub_secrets: {exc}")
    return clean


def log_task(task: str, ok: bool, text: str = "", db_path: Path | str | None = None) -> None:
    """Строка «чёрного ящика»: задача, время UTC, ok/err, короткий текст (≤300 знаков, без ключей).
    Удачный запуск не пишет строку, а только время в agent_state['task_ok:<task>']. Сам не падает."""
    try:
        from datetime import timedelta
        if ok:
            set_state(f"task_ok:{task}", _now(), db_path)
            return
        clean = scrub_secrets(str(text or ""))
        clean = " ".join(clean.split())[:300]
        cutoff = (datetime.now(timezone.utc) - timedelta(days=TASK_LOG_KEEP_DAYS)).isoformat()
        with get_conn(db_path) as conn:
            conn.execute("INSERT INTO task_log (task, at, ok, text) VALUES (?, ?, 0, ?)", (task, _now(), clean))
            conn.execute("DELETE FROM task_log WHERE at < ?", (cutoff,))
            conn.commit()
    except Exception as exc:  # noqa: BLE001
        print(f"[db] task_log: {exc}")


def get_task_failures(days: int = 7, db_path: Path | str | None = None) -> list[dict[str, Any]]:
    """Сбои за последние days дней, свежие сверху."""
    from datetime import timedelta
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    with get_conn(db_path) as conn:
        rows = conn.execute("SELECT task, at, text FROM task_log WHERE ok = 0 AND at >= ? ORDER BY id DESC", (cutoff,)).fetchall()
    return [dict(r) for r in rows]


def save_account_snapshot(
    snap: dict[str, Any], db_path: Path | str | None = None, *, account_id: str | None = None
) -> None:
    """Снимок счёта по паре (account_id, report_date)."""
    details = snap.get("details") or {}
    if isinstance(details, dict) and isinstance(details.get("external"), list):
        clean_ext = []
        for row in details["external"]:
            if isinstance(row, dict) and "comment" in row:
                try:
                    amt = float(row.get("amount") or 0.0)
                except (TypeError, ValueError):
                    amt = 1.0
                clean_ext.append({**row, "comment": _safe_report_movement_comment(row.get("comment"), amount=amt)})
            else:
                clean_ext.append(row)
        details = {**details, "external": clean_ext}
    with get_conn(db_path) as conn:
        acc_id = account_id or snap.get("account_id") or _primary_broker_account_id(conn)
        conn.execute(
            """
            INSERT INTO account_snapshots (account_id, report_date, period_from, total_rub, securities_rub, cash_rub,
                                           deposits_rub, withdrawals_rub, flows_known, details, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id, report_date) DO UPDATE SET period_from = excluded.period_from,
                total_rub = excluded.total_rub, securities_rub = excluded.securities_rub, cash_rub = excluded.cash_rub,
                deposits_rub = excluded.deposits_rub, withdrawals_rub = excluded.withdrawals_rub,
                flows_known = excluded.flows_known, details = excluded.details, created_at = excluded.created_at
            """,
            (acc_id, snap["report_date"], snap.get("period_from"), snap.get("total_rub"), snap.get("securities_rub"),
             snap.get("cash_rub"), snap.get("deposits_rub"), snap.get("withdrawals_rub"), int(bool(snap.get("flows_known"))),
             json.dumps(details, ensure_ascii=False), _now()),
        )
        conn.commit()


def get_account_snapshots(
    db_path: Path | str | None = None, *, account_id: str | None = None, account_type: str | None = None
) -> list[dict[str, Any]]:
    """Снимки счёта по возрастанию даты отчёта; details — словарь."""
    clauses: list[str] = []
    params: list[Any] = []
    if account_id:
        clauses.append("s.account_id = ?")
        params.append(account_id)
    if account_type:
        clauses.append("COALESCE(a.account_type, 'broker') = ?")
        params.append(account_type)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    with get_conn(db_path) as conn:
        rows = conn.execute(
            f"SELECT s.* FROM account_snapshots s LEFT JOIN accounts a ON a.account_id = s.account_id "
            f"{where} ORDER BY s.report_date, s.account_id",
            params,
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["details"] = json.loads(d["details"]) if d.get("details") else {}
        out.append(d)
    return out


def log_tg(text: str, db_path: Path | str | None = None) -> None:
    """Журнал отправленного в Telegram (время, текст) — для аудитов по фактам."""
    with get_conn(db_path) as conn:
        conn.execute("INSERT INTO tg_log (sent_at, text) VALUES (?, ?)", (_now(), text))
        conn.commit()


def save_shorts(shorts: Iterable[dict[str, Any]], db_path: Path | str | None = None) -> None:
    """Приводит шорты к отчёту: закрытые убирает, цену входа и подсказки у оставшихся сохраняет."""
    path = Path(db_path) if db_path else DB_PATH
    shorts = list(shorts)
    with get_conn(path) as conn:
        isins = [s["isin"] for s in shorts]
        marks = ", ".join("?" * len(isins))
        conn.execute(f"DELETE FROM short_positions WHERE isin NOT IN ({marks})", isins)
        for s in shorts:
            conn.execute(
                """
                INSERT INTO short_positions (isin, name, quantity, report_price, entry_price, live_price, updated_at,
                                             sec_type, nominal, currency, aci)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(isin) DO UPDATE SET
                    name = excluded.name,
                    quantity = excluded.quantity,
                    report_price = excluded.report_price,
                    live_price = excluded.report_price,
                    sec_type = excluded.sec_type, nominal = excluded.nominal,
                    currency = excluded.currency, aci = excluded.aci,
                    entry_price = CASE WHEN short_positions.manual_entry THEN short_positions.entry_price
                                       ELSE COALESCE(excluded.entry_price, short_positions.entry_price) END,
                    alerts_sent = CASE WHEN NOT short_positions.manual_entry AND excluded.entry_price IS NOT NULL
                                       AND excluded.entry_price IS NOT short_positions.entry_price THEN ''
                                       ELSE short_positions.alerts_sent END,
                    updated_at = excluded.updated_at
                """,
                (s["isin"], s.get("name"), s["quantity"], s.get("report_price"), s.get("entry_price"),
                 s.get("report_price"), _now(), s.get("sec_type"), s.get("nominal"), s.get("currency"), s.get("aci")),
            )


def get_shorts(db_path: Path | str | None = None) -> list[dict[str, Any]]:
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        rows = conn.execute("SELECT * FROM short_positions ORDER BY name").fetchall()
    return [dict(r) for r in rows]


def update_short_mark(
    isin: str,
    secid: str | None,
    live_price: float,
    alerts_sent: str,
    db_path: Path | str | None = None,
) -> None:
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        conn.execute(
            "UPDATE short_positions SET secid = COALESCE(?, secid), live_price = ?, alerts_sent = ?, updated_at = ? WHERE isin = ?",
            (secid, live_price, alerts_sent, _now(), isin),
        )
        conn.commit()


def set_short_entry(isin: str, entry_price: float, db_path: Path | str | None = None) -> bool:
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        cur = conn.execute(
            "UPDATE short_positions SET entry_price = ?, manual_entry = 1, alerts_sent = '', updated_at = ? WHERE isin = ?",
            (entry_price, _now(), isin),
        )
        conn.commit()
        return cur.rowcount > 0


def save_short_fees(fees: dict[str, float], db_path: Path | str | None = None) -> None:
    """Повторная загрузка того же отчёта не удваивает плату: одна запись на день."""
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        conn.executemany(
            """
            INSERT INTO short_fees (fee_date, amount_rub) VALUES (?, ?)
            ON CONFLICT(fee_date) DO UPDATE SET amount_rub = excluded.amount_rub
            """,
            list(fees.items()),
        )


def get_short_fees(db_path: Path | str | None = None) -> list[dict[str, Any]]:
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        rows = conn.execute("SELECT fee_date, amount_rub FROM short_fees ORDER BY fee_date DESC").fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# llm_usage — расходы на нейросети
# ---------------------------------------------------------------------------


def _add_llm_usage(conn: sqlite3.Connection, day: str, model: str, cost_rub: float) -> None:
    conn.execute(
        """
        INSERT INTO llm_usage (day, model, calls, cost_rub) VALUES (?, ?, 1, ?)
        ON CONFLICT(day, model) DO UPDATE SET calls = calls + 1, cost_rub = cost_rub + excluded.cost_rub
        """,
        (day, model, cost_rub),
    )


def add_llm_usage(day: str, model: str, cost_rub: float,
                   db_path: Path | str | None = None) -> None:
    with get_conn(db_path) as conn:
        _add_llm_usage(conn, day, model, cost_rub)


def _add_llm_usage_task(conn: sqlite3.Connection, day: str, task: str, model: str, cost_rub: float, tokens_in: int, tokens_out: int) -> None:
    conn.execute(
        """
        INSERT INTO llm_usage_task (day, task, model, calls, cost_rub, tokens_in, tokens_out) VALUES (?, ?, ?, 1, ?, ?, ?)
        ON CONFLICT(day, task, model) DO UPDATE SET calls = calls + 1, cost_rub = cost_rub + excluded.cost_rub,
            tokens_in = tokens_in + excluded.tokens_in, tokens_out = tokens_out + excluded.tokens_out
        """,
        (day, task, model, cost_rub, tokens_in, tokens_out),
    )


def add_llm_usage_task(day: str, task: str, model: str, cost_rub: float, tokens_in: int, tokens_out: int,
                       db_path: Path | str | None = None) -> None:
    with get_conn(db_path) as conn:
        _add_llm_usage_task(conn, day, task, model, cost_rub, tokens_in, tokens_out)

LLM_PENDING = "llm_usage:pending"
_PERPLEXITY_ANCHOR = "llm_balance:perplexity"


def settle_llm_usage(day: str, task: str, model: str, cost_rub: float, tokens_in: int, tokens_out: int,
                     *, perplexity_charge: tuple[str, str, str] | None = None) -> None:
    with get_conn() as conn:
        if perplexity_charge is not None:
            conn.execute(
                """INSERT INTO perplexity_charges (key_hash, response_id, cost_usd, recorded_at)
                   VALUES (?, ?, ?, ?) ON CONFLICT(key_hash, response_id) DO NOTHING""",
                (*perplexity_charge, _now()),
            )
        _add_llm_usage(conn, day, model, cost_rub)
        _add_llm_usage_task(conn, day, task, model, cost_rub, tokens_in, tokens_out)
        conn.execute("DELETE FROM agent_state WHERE key = ?", (LLM_PENDING,))


def set_perplexity_anchor(key_hash: str, amount_usd: str) -> None:
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        last_charge_id = conn.execute("SELECT COALESCE(MAX(id), 0) FROM perplexity_charges").fetchone()[0]
        now = _now()
        anchor = {"key_hash": key_hash, "amount_usd": amount_usd,
                  "last_charge_id": last_charge_id, "checked_at": now}
        conn.execute(
            """INSERT INTO agent_state (key, value, updated_at) VALUES (?, ?, ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at""",
            (_PERPLEXITY_ANCHOR, json.dumps(anchor), now),
        )


def get_perplexity_balance_parts(key_hash: str) -> tuple[dict, list[sqlite3.Row]] | None:
    with get_conn() as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN")
        row = conn.execute("SELECT value FROM agent_state WHERE key = ?", (_PERPLEXITY_ANCHOR,)).fetchone()
        if row is None:
            return None
        anchor = json.loads(row[0])
        if anchor["key_hash"] != key_hash:
            return None
        costs = conn.execute(
            """SELECT cost_usd, recorded_at FROM perplexity_charges
               WHERE key_hash = ? AND id > ? ORDER BY id""",
            (key_hash, anchor["last_charge_id"]),
        ).fetchall()
    return anchor, costs


def sum_llm_usage(day_prefix: str, db_path: Path | str | None = None) -> dict[str, float]:
    """Расходы за день ('2026-10-31') или месяц ('2026-10')."""
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(calls), 0), COALESCE(SUM(cost_rub), 0) FROM llm_usage WHERE day LIKE ?",
            (f"{day_prefix}%",),
        ).fetchone()
    return {"calls": row[0], "cost_rub": row[1]}


LLM_SAMPLES_KEEP = 50
LLM_SAMPLE_MAX_CHARS = 60_000


def add_llm_sample(task: str, model: str, system: str | None, user: str | None, response: str | None,
                   status: str, served_model: str | None = None, temperature: float | None = None,
                   prompt_hash: str | None = None, db_path: Path | str | None = None) -> None:
    """Сохраняет вход и ответ нейросети; по задаче остаются только LLM_SAMPLES_KEEP последних."""
    cut = False

    def clip(text: str | None) -> str | None:
        nonlocal cut
        if text is not None and len(text) > LLM_SAMPLE_MAX_CHARS:
            cut = True
            return text[:LLM_SAMPLE_MAX_CHARS]
        return text

    row = (_now(), task, model, served_model, temperature, prompt_hash, clip(system), clip(user), clip(response), status)
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        conn.execute(
            "INSERT INTO llm_samples (created_at, task, model, served_model, temperature, prompt_hash, system, user,"
            " response, status, truncated) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (*row, 1 if cut else 0),
        )
        conn.execute(
            "DELETE FROM llm_samples WHERE task = ? AND id NOT IN "
            "(SELECT id FROM llm_samples WHERE task = ? ORDER BY id DESC LIMIT ?)",
            (task, task, LLM_SAMPLES_KEEP),
        )
        conn.commit()


def list_llm_samples(task: str | None = None, db_path: Path | str | None = None) -> list[dict[str, Any]]:
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        if task:
            rows = conn.execute("SELECT * FROM llm_samples WHERE task = ? ORDER BY id", (task,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM llm_samples ORDER BY id").fetchall()
    return [dict(r) for r in rows]


def _agency_ratings(details: str | None) -> dict[str, str]:
    """«АКРА A, Эксперт РА BBB+» → {'АКРА': 'A', 'Эксперт РА': 'BBB+'} (как пишет ratings.refresh)."""
    out: dict[str, str] = {}
    for part in str(details or "").split(","):
        part = part.strip()
        if " " in part and not part.startswith("не распознано"):
            agency, _, rating = part.rpartition(" ")
            out[agency] = rating
    return out


def rating_downgraded(old_details: str | None, new_details: str | None) -> bool:
    """У какого-то агентства, названного в обеих записях, рейтинг стал хуже. Агентство, пропавшее или появившееся
    в записи (сбой разбора страницы), понижением не считается."""
    from ratings import SCALE
    old, new = _agency_ratings(old_details), _agency_ratings(new_details)
    return any(a in new and old[a] in SCALE and new[a] in SCALE and SCALE.index(new[a]) > SCALE.index(old[a]) for a in old)


def get_rating_downgrades(since_iso: str, db_path: Path | str | None = None) -> dict[str, str]:
    """ISIN → дата последнего понижения рейтинга не раньше since_iso (история ведётся с 15.11.2026)."""
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        rows = conn.execute("SELECT isin, MAX(changed_at) AS d FROM bond_rating_changes "
                            "WHERE changed_at >= ? AND new_rating IS NOT NULL GROUP BY isin",
                            (since_iso,)).fetchall()
    return {r["isin"]: r["d"] for r in rows}


def get_rating_revocations(since_iso: str, db_path: Path | str | None = None) -> dict[str, str]:
    """ISIN → дата последнего отзыва рейтинга (new_rating IS NULL) не раньше since_iso."""
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        rows = conn.execute("SELECT isin, MAX(changed_at) AS d FROM bond_rating_changes "
                            "WHERE changed_at >= ? AND new_rating IS NULL GROUP BY isin",
                            (since_iso,)).fetchall()
    return {r["isin"]: r["d"] for r in rows}


def save_rating(
    isin: str,
    rating: str | None,
    details: str | None,
    avg_turnover_rub: float | None = None,
    db_path: Path | str | None = None,
    revoked: bool = False,
) -> None:
    """revoked=True: блок «Кредитный рейтинг» на странице есть, рейтингов в нём нет, а прежний был — запись
    об отзыве в историю (new_rating пусто; тревога строится из истории, см. ratings.alert_pending)."""
    path = Path(db_path) if db_path else DB_PATH
    now = _now()
    with get_conn(path) as conn:
        try:  # понижение рейтинга у любого агентства — в историю; сбой записи истории не мешает сохранить рейтинг
            prev = conn.execute("SELECT rating, details FROM bond_ratings WHERE isin = ?", (isin,)).fetchone()
            if prev and (rating_downgraded(prev["details"], details) or (revoked and prev["rating"] and not rating)):
                conn.execute("INSERT INTO bond_rating_changes (isin, old_rating, new_rating, changed_at, alerted, old_details, new_details) "
                             "VALUES (?, ?, ?, ?, 0, ?, ?)",
                             (isin, prev["rating"], rating, now, prev["details"], details))
        except Exception as exc:  # noqa: BLE001
            print(f"[db] история рейтинга {isin}: {exc}")
        conn.execute(
            """
            INSERT INTO bond_ratings (isin, rating, details, avg_turnover_rub, updated_at, turnover_at) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(isin) DO UPDATE SET rating = excluded.rating, details = excluded.details,
                avg_turnover_rub = COALESCE(excluded.avg_turnover_rub, bond_ratings.avg_turnover_rub),
                turnover_at = COALESCE(excluded.turnover_at, bond_ratings.turnover_at),
                updated_at = excluded.updated_at
            """,
            (isin, rating, details, avg_turnover_rub, now, now if avg_turnover_rub is not None else None),
        )
        if rating or revoked:
            conn.execute(
                "INSERT OR REPLACE INTO bond_rating_observations (isin, observed_at, status) VALUES (?, ?, ?)",
                (isin.strip().upper(), now, "rated" if rating else "revoked"),
            )
        conn.commit()
    _invalidate_caches()


def get_unalerted_rating_changes(since_iso: str, db_path: Path | str | None = None) -> list[dict[str, Any]]:
    """Записи истории рейтингов, по которым тревога ещё не создана (старше since_iso не берём)."""
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        rows = conn.execute("SELECT * FROM bond_rating_changes WHERE alerted = 0 AND changed_at >= ? ORDER BY id",
                            (since_iso,)).fetchall()
    return [dict(r) for r in rows]


def mark_rating_change_alerted(change_id: int, db_path: Path | str | None = None) -> None:
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        conn.execute("UPDATE bond_rating_changes SET alerted = 1 WHERE id = ?", (change_id,))
        conn.commit()


def get_ratings(db_path: Path | str | None = None) -> dict[str, dict[str, Any]]:
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        rows = conn.execute("SELECT * FROM bond_ratings").fetchall()
    return {r["isin"]: dict(r) for r in rows}


def get_latest_rating_observation(isin: str, db_path: Path | str | None = None) -> dict[str, Any] | None:
    """Последняя запись наблюдения рейтинга (включая отзыв) для ISIN."""
    code = str(isin or "").strip().upper()
    if not code:
        return None
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        row = conn.execute(
            "SELECT isin, observed_at, status FROM bond_rating_observations "
            "WHERE UPPER(isin) = ? ORDER BY observed_at DESC LIMIT 1",
            (code,),
        ).fetchone()
    return dict(row) if row else None


def get_revoked_rating_isins(db_path: Path | str | None = None) -> set[str]:
    """ISIN облигаций, у которых последнее наблюдение рейтинга — отзыв (и нет активного рейтинга)."""
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        rows = conn.execute(
            """
            SELECT UPPER(o.isin) AS isin
            FROM bond_rating_observations o
            WHERE o.observed_at = (
                SELECT MAX(o2.observed_at) FROM bond_rating_observations o2 WHERE UPPER(o2.isin) = UPPER(o.isin)
            )
            AND o.status = 'revoked'
            AND NOT EXISTS (
                SELECT 1 FROM bond_ratings r WHERE UPPER(r.isin) = UPPER(o.isin) AND COALESCE(r.rating, '') != ''
            )
            """
        ).fetchall()
    return {str(r["isin"]) for r in rows if r["isin"]}


RAW_NEWS_TTL_DAYS = 90

_RAW_SCHEMA = """
CREATE TABLE IF NOT EXISTS news_raw (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    title TEXT NOT NULL,
    link TEXT NOT NULL,
    guid TEXT,
    category TEXT,
    published_raw TEXT,
    published TEXT,
    description_gz BLOB,
    desc_sha TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    UNIQUE (source, link, title, desc_sha)
);
CREATE INDEX IF NOT EXISTS idx_news_raw_first_seen ON news_raw(first_seen_at);
"""


def raw_news_path() -> Path:
    """Сырые новости — в отдельном файле рядом с базой (растёт отдельно; ночная копия делается для него отдельным
    файлом agent_news_raw-ДАТА.db, см. backup_raw_news_to)."""
    return DB_PATH.with_name(DB_PATH.stem + "_news_raw.db")


def save_raw_news(items: list[dict[str, Any]], db_path: Path | str | None = None) -> int:
    """Сохраняет записи RSS как есть, до фильтров и нейросети (по аудиту docs/audits/history-archive-audit.md).
    Та же версия повторно не пишется; изменилось описание — новая строка. Возвращает число новых."""
    if not items:
        return 0
    import gzip
    import hashlib
    path = Path(db_path) if db_path else raw_news_path()
    now = _now()
    with closing(sqlite3.connect(path, timeout=30.0)) as conn, conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(_RAW_SCHEMA)
        before = conn.total_changes
        conn.executemany(
            "INSERT OR IGNORE INTO news_raw (source, title, link, guid, category, published_raw, published,"
            " description_gz, desc_sha, first_seen_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            [(i.get("source") or "", i.get("title") or "", i.get("link") or "", i.get("guid"), i.get("category"),
              i.get("published_raw"), i.get("published"), gzip.compress((i.get("description") or "").encode()),
              hashlib.sha256((i.get("description") or "").encode()).hexdigest(), now) for i in items])
        inserted = conn.total_changes - before
        cutoff = (datetime.now(timezone.utc) - timedelta(days=RAW_NEWS_TTL_DAYS)).isoformat(timespec="seconds")
        conn.execute(
            "UPDATE news_raw SET description_gz = NULL WHERE first_seen_at < ? AND description_gz IS NOT NULL",
            (cutoff,),
        )
        return inserted


def get_news_form_keys(db_path: Path | str | None = None) -> set[str]:
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        return {r[0] for r in conn.execute("SELECT news_key FROM news_forms")}


def save_news_form(form: dict[str, Any], db_path: Path | str | None = None) -> int:
    """Сохраняет анкету. Возвращает 1, если новость новая, иначе 0."""
    path = Path(db_path) if db_path else DB_PATH
    fields = ("news_key", "source", "title", "body", "link", "published", "kind", "event", "area",
              "who", "direct", "indirect", "effect", "bond_issuer", "llm_model")
    with get_conn(path) as conn:
        cur = conn.execute(
            f"INSERT OR IGNORE INTO news_forms ({', '.join(fields)}, created_at) "
            f"VALUES ({', '.join('?' * len(fields))}, ?)",
            (*(form.get(f) for f in fields), _now()),
        )
        conn.commit()
        return cur.rowcount


def _sync_backup_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _sqlite_snapshot(src_path: Path, dest: Path) -> None:
    src_uri = src_path.resolve().as_uri() + "?mode=ro"
    with tempfile.TemporaryDirectory(prefix=f".{dest.name}.", dir=dest.parent) as stage:
        part = Path(stage) / dest.name
        with closing(sqlite3.connect(src_uri, uri=True, timeout=30.0)) as src:
            with closing(sqlite3.connect(part)) as out:
                src.backup(out)
                mode, = out.execute("PRAGMA journal_mode=DELETE").fetchone()
                if mode != "delete":
                    raise sqlite3.DatabaseError(f"{dest.name}: журнал SQLite не закрыт ({mode})")
        with closing(sqlite3.connect(part.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as check:
            result = check.execute("PRAGMA integrity_check").fetchall()
        if result != [("ok",)]:
            raise sqlite3.DatabaseError(f"{dest.name}: integrity_check: {result[0][0] if result else 'нет результата'}")
        with part.open("rb") as snapshot:
            os.fsync(snapshot.fileno())
        part.replace(dest)
        _sync_backup_directory(dest.parent)


def backup_to(dest: Path | str, db_path: Path | str | None = None) -> None:
    """Проверенная атомарная SQLite-копия, включая подтверждённые транзакции в WAL."""
    _sqlite_snapshot(Path(db_path) if db_path else DB_PATH, Path(dest))


def backup_raw_news_to(dest: Path | str, db_path: Path | str | None = None) -> bool:
    """Копия файла сырых новостей и раскрытий. False — файла ещё нет."""
    path = Path(db_path) if db_path else raw_news_path()
    if not path.exists():
        return False
    _sqlite_snapshot(path, Path(dest))
    return True


_BACKUP_CHUNK = 128 * 1024


def _gzip_matches(src: Path, archive: Path) -> bool:
    try:
        with src.open("rb") as original, gzip.open(archive, "rb") as compressed:
            while True:
                chunk = original.read(_BACKUP_CHUNK)
                if chunk != compressed.read(_BACKUP_CHUNK):
                    return False
                if not chunk:
                    return True   # достигнут конец gzip, CRC и длина проверены
    except (gzip.BadGzipFile, EOFError, zlib.error):
        return False


def _compress_backup(src: Path, archive: Path) -> None:
    # Перезапуск после публикации gzip, но до удаления исходника.
    if archive.exists() and _gzip_matches(src, archive):
        _sync_backup_directory(archive.parent)
        src.unlink()
        return
    with tempfile.TemporaryDirectory(prefix=f".{archive.name}.", dir=src.parent) as stage:
        part = Path(stage) / archive.name
        with src.open("rb") as original, gzip.open(part, "wb", compresslevel=1) as compressed:
            shutil.copyfileobj(original, compressed, _BACKUP_CHUNK)
        if not _gzip_matches(src, part):
            raise OSError(f"{archive.name}: проверка gzip не прошла")
        with part.open("rb") as compressed:
            os.fsync(compressed.fileno())
        part.replace(archive)
        _sync_backup_directory(archive.parent)
        src.unlink()


def rotate_backups(directory: Path, family: str, keep: int) -> None:
    """Хранит keep дат. Две последние несжатые копии доступны читателям .db."""
    pattern = re.compile(rf"{re.escape(family)}-(\d{{8}})\.db(?:\.gz)?")
    dates: dict[str, set[Path]] = {}
    for path in directory.glob(f"{family}-*.db*"):
        match = pattern.fullmatch(path.name)
        if match and path.is_file():
            dates.setdefault(match[1], set()).add(path)
    days = sorted(dates, reverse=True)
    for day in days[keep:]:
        for path in dates[day]:
            path.unlink()
    flat = [directory / f"{family}-{day}.db" for day in days[:keep]]
    for index, src in enumerate(path for path in flat if path.exists()):
        archive = src.with_suffix(".db.gz")
        if index >= 2:
            _compress_backup(src, archive)
        elif archive.exists() and _gzip_matches(src, archive):
            archive.unlink()


def get_idea(idea_id: int, db_path: Path | str | None = None) -> dict[str, Any] | None:
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        row = conn.execute("SELECT * FROM sent_ideas WHERE id = ?", (idea_id,)).fetchone()
        return dict(row) if row else None


def mark_ideas_expired(idea_ids: Iterable[int], db_path: Path | str | None = None) -> int:
    """tg_sent=2: карточка устарела и в Telegram не ушла (не путать с доставленной, tg_sent=1)."""
    ids = [int(i) for i in idea_ids if i]
    if not ids:
        return 0
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        cur = conn.execute(f"UPDATE sent_ideas SET tg_sent = 2 WHERE id IN ({','.join('?' * len(ids))})", ids)
        return cur.rowcount


def mark_ideas_site_only(idea_ids: Iterable[int], db_path: Path | str | None = None) -> int:
    """tg_sent=3: карточка только для сайта, в Telegram сознательно не шлём (например, кредитный стресс).
    Повтор такой же тревоги она глушит, как отправленная (get_recent_protective_pairs)."""
    ids = [int(i) for i in idea_ids if i]
    if not ids:
        return 0
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        cur = conn.execute(f"UPDATE sent_ideas SET tg_sent = 3 WHERE id IN ({','.join('?' * len(ids))})", ids)
        return cur.rowcount


def mark_ideas_tg_sent(idea_ids: Iterable[int], db_path: Path | str | None = None) -> int:
    """Помечает переданные идеи как отправленные в Telegram."""
    path = Path(db_path) if db_path else DB_PATH
    init_db(path)
    ids = [int(i) for i in idea_ids]
    if not ids:
        return 0
    placeholders = ",".join("?" * len(ids))
    with get_conn(path) as conn:
        cur = conn.execute(
            f"UPDATE sent_ideas SET tg_sent = 1 WHERE id IN ({placeholders})",
            ids,
        )
        conn.commit()
        return cur.rowcount


def get_unsent_telegram_ideas(
    source_types: tuple[str, ...] = ("portfolio_alert", "market_idea"),
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Возвращает видимые карточки, которые ещё не были отправлены в Telegram."""
    path = Path(db_path) if db_path else DB_PATH
    init_db(path)
    with get_conn(path) as conn:
        placeholders = ",".join("?" * len(source_types))
        rows = conn.execute(
            f"""
            SELECT * FROM sent_ideas
            WHERE COALESCE(is_hidden, 0) = 0
              AND COALESCE(tg_sent, 0) = 0
              AND source_type IN ({placeholders})
            ORDER BY created_at ASC, id ASC
            """,
            source_types,
        ).fetchall()
        return [item for item in map(dict, rows) if not archived_instrument(item, db_path=path)]


# ---------------------------------------------------------------------------
# monthly_cashflows
# ---------------------------------------------------------------------------

def save_monthly_cashflows(
    flows: Iterable[dict[str, Any]], month: str | None = None, db_path: Path | str | None = None,
    keep_isins: Iterable[str] | None = None, *, account_id: str | None = None,
) -> int:
    """Сохраняет выплаты за указанный месяц (YYYY-MM), агрегируя купоны и амортизации
    по (account_id, isin, pay_date). Месяц определяется по Asia/Yekaterinburg."""
    path = Path(db_path) if db_path else DB_PATH
    init_db(path)
    target_month = month or _local_month()
    flows_list = list(flows)

    with get_conn(path) as conn:
        default_acc = account_id or _primary_broker_account_id(conn)
        aggregated: dict[tuple[str, str, str], dict[str, Any]] = {}
        for f in flows_list:
            acc = str(account_id or f.get("account_id") or default_acc)
            key = (acc, f.get("isin"), f.get("pay_date"))
            if key not in aggregated:
                aggregated[key] = {
                    "account_id": acc,
                    "isin": f.get("isin"),
                    "name": f.get("name"),
                    "pay_date": f.get("pay_date"),
                    "coupon_rub": 0.0,
                    "amort_rub": 0.0,
                    "confirmed_coupon": 0.0, "confirmed_amort": 0.0,
                    "currency": f.get("currency"), "estimated": False,
                }
            row = aggregated[key]
            if f.get("currency") and row["currency"] != f["currency"]:
                row["currency"] = "UNKNOWN"
            if f.get("estimated"):
                row["estimated"] = True
            else:
                row["confirmed_coupon"] += float(f.get("coupon_rub") or 0)
                row["confirmed_amort"] += float(f.get("amort_rub") or 0)
            aggregated[key]["coupon_rub"] += float(f.get("coupon_rub") or 0)
            aggregated[key]["amort_rub"] += float(f.get("amort_rub") or 0)

        keep = [i for i in (keep_isins or []) if i]  # бумаги, по которым расчёт не удался: старые строки целы
        del_sql = "DELETE FROM monthly_cashflows WHERE strftime('%Y-%m', pay_date) = ?"
        del_params: list[Any] = [target_month]
        if account_id:
            del_sql += " AND account_id = ?"
            del_params.append(account_id)
        if keep:
            del_sql += f" AND isin NOT IN ({','.join('?' * len(keep))})"
            del_params.extend(keep)
        conn.execute(del_sql, del_params)
        for f in aggregated.values():
            conn.execute(
                """
                INSERT INTO monthly_cashflows (account_id, isin, name, pay_date, coupon_rub, amort_rub,
                                               confirmed_coupon, confirmed_amort, currency, estimated)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id, isin, pay_date) DO UPDATE SET
                    name=excluded.name,
                    coupon_rub=excluded.coupon_rub,
                    amort_rub=excluded.amort_rub,
                    confirmed_coupon=excluded.confirmed_coupon, confirmed_amort=excluded.confirmed_amort,
                    currency=excluded.currency, estimated=excluded.estimated
                """,
                (
                    f["account_id"],
                    f["isin"],
                    f["name"],
                    f["pay_date"],
                    round(f["coupon_rub"], 2),
                    round(f["amort_rub"], 2),
                    round(f["confirmed_coupon"], 2), round(f["confirmed_amort"], 2),
                    f["currency"], int(f["estimated"]),
                ),
            )
        conn.commit()
    return len(aggregated)


def get_monthly_cashflows(month: str | None = None, db_path: Path | str | None = None) -> list[dict[str, Any]]:
    path = Path(db_path) if db_path else DB_PATH
    init_db(path)
    target_month = month or _local_month()
    with get_conn(path) as conn:
        rows = conn.execute(
            """
            SELECT m.*, COALESCE(a.account_type, 'broker') AS account_type, COALESCE(a.label, 'БС') AS account_label
            FROM monthly_cashflows m
            LEFT JOIN accounts a ON a.account_id = m.account_id
            WHERE strftime('%Y-%m', m.pay_date) = ?
            ORDER BY m.pay_date, m.name, m.account_id
            """,
            (target_month,),
        ).fetchall()
        return [dict(row) for row in rows
                if not trading_ended(row["isin"], date.fromisoformat(row["pay_date"][:10]), db_path=path)]


def sum_monthly_cashflows(month: str | None = None, db_path: Path | str | None = None) -> dict[str, float]:
    flows = get_monthly_cashflows(month, db_path)
    return {"coupons": sum(f["coupon_rub"] or 0 for f in flows),
            "amort": sum(f["amort_rub"] or 0 for f in flows)}


if __name__ == "__main__":
    init_db()
    print(f"База инициализирована: {DB_PATH}")


# ---------------------------------------------------------------------------
# outlook_runs, outlook_forecasts — прежние прогнозы «взгляда на мир» (новые не создаются, оценка идёт в outlook.py)
# ---------------------------------------------------------------------------


def get_outlook_forecasts(pending_only: bool = False, db_path: Path | str | None = None) -> list[dict[str, Any]]:
    path = Path(db_path) if db_path else DB_PATH
    where, args = [], []
    if pending_only:
        where.append("evaluated_at IS NULL")
    sql = "SELECT * FROM outlook_forecasts" + (f" WHERE {' AND '.join(where)}" if where else "") + " ORDER BY id"
    with get_conn(path) as conn:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]


def save_outlook_evaluation(forecast_id: int, start_value: float, end_value: float, end_date: str, hit: bool,
                            db_path: Path | str | None = None) -> bool:
    """Итог прогноза записывается один раз, как и у идей журнала."""
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        cur = conn.execute(
            "UPDATE outlook_forecasts SET start_value = ?, end_value = ?, end_date = ?, hit = ?, evaluated_at = ? "
            "WHERE id = ? AND evaluated_at IS NULL",
            (start_value, end_value, end_date, int(hit), _now(), forecast_id),
        )
        conn.commit()
        return cur.rowcount > 0



# ---------------------------------------------------------------------------
# Подбор облигаций: bond_universe, bond_cards, bond_picks, bond_pick_mutes, issuer_groups
# ---------------------------------------------------------------------------

_UNIVERSE_FIELDS = ("secid", "isin", "board", "name", "kind", "emitter_id", "horizon_date", "rating", "rating_details",
                    "avg_value_rub", "days_with_trades", "tr30_pct", "bench_tr30_pct", "reject_rule", "reject_note")


def replace_bond_universe(rows: Iterable[dict[str, Any]], db_path: Path | str | None = None) -> int:
    """Перезаписывает ночной список кандидатов целиком (с причинами отсева), сохраняя PIT-срез до удаления."""
    path = Path(db_path) if db_path else DB_PATH
    rows = list(rows)
    try:
        import pit_store
        pit_store.snapshot_universe(rows, db_path=path)
    except Exception as exc:  # noqa: BLE001
        print(f"[pit_store] universe snapshot skipped: {exc}")
    with get_conn(path) as conn:
        conn.execute("DELETE FROM bond_universe")
        conn.executemany(
            f"INSERT OR REPLACE INTO bond_universe ({', '.join(_UNIVERSE_FIELDS)}, updated_at) "
            f"VALUES ({', '.join('?' * len(_UNIVERSE_FIELDS))}, ?)",
            [(*(r.get(f) for f in _UNIVERSE_FIELDS), _now()) for r in rows],
        )
    return len(rows)


def get_bond_universe(passed_only: bool = False, db_path: Path | str | None = None) -> list[dict[str, Any]]:
    path = Path(db_path) if db_path else DB_PATH
    sql = "SELECT * FROM bond_universe" + (" WHERE reject_rule IS NULL" if passed_only else "")
    with get_conn(path) as conn:
        return [dict(r) for r in conn.execute(sql).fetchall()]


def save_bond_card(secid: str, isin: str | None, card: dict[str, Any], emitter_title: str | None = None,
                   db_path: Path | str | None = None) -> None:
    path = Path(db_path) if db_path else DB_PATH
    emitter = card.get("EMITTER_ID")
    with get_conn(path) as conn:
        conn.execute(
            """INSERT INTO bond_cards (secid, isin, emitter_id, emitter_title, card, fetched_at) VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(secid) DO UPDATE SET isin = excluded.isin, emitter_id = excluded.emitter_id,
                 emitter_title = COALESCE(excluded.emitter_title, bond_cards.emitter_title),
                 card = excluded.card, fetched_at = excluded.fetched_at""",
            (secid, isin, str(emitter) if emitter not in (None, "") else None, emitter_title,
             json.dumps(card, ensure_ascii=False), _now()),
        )
    try:
        import pit_store
        pit_store.snapshot_card_version(secid, isin, card, db_path=path)
    except Exception as exc:  # noqa: BLE001
        print(f"[pit_store] card snapshot skipped: {exc}")
    _invalidate_caches()


def get_emitter_title(secid: str, db_path: Path | str | None = None) -> str | None:
    """Кэшированное название эмитента из bond_cards (без сети)."""
    q = str(secid or "").strip().upper()
    if not q:
        return None
    with get_conn(db_path) as conn:
        row = conn.execute("SELECT emitter_title FROM bond_cards WHERE UPPER(secid) = ? LIMIT 1", (q,)).fetchone()
    val = (row["emitter_title"] or "").strip() if row else ""
    return val or None


def set_emitter_title(secid: str, title: str, db_path: Path | str | None = None) -> None:
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        conn.execute("UPDATE bond_cards SET emitter_title = ? WHERE secid = ?", (title, secid))


def get_bond_cards(db_path: Path | str | None = None) -> dict[str, dict[str, Any]]:
    """Кэш карточек по secid: {'secid': {..., 'card': {...}}}."""
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        rows = conn.execute("SELECT * FROM bond_cards").fetchall()
    out = {}
    for r in rows:
        d = dict(r)
        d["card"] = json.loads(d["card"] or "{}")
        out[d["secid"]] = d
    return out


def get_emitter_ids(db_path: Path | str | None = None) -> dict[str, str]:
    """EMITTER_ID по ISIN и по secid — для бумаг портфеля и кандидатов (лимит на эмитента считается по нему)."""
    out: dict[str, str] = {}
    with get_conn(db_path) as conn:
        for secid, isin, emitter_id in conn.execute(
            "SELECT secid, isin, emitter_id FROM bond_cards WHERE emitter_id IS NOT NULL AND emitter_id != ''"
        ):
            eid = str(emitter_id)
            out[str(secid).upper()] = eid
            if isin:
                out[str(isin).upper()] = eid
    return out


def has_bond_card(isin: str | None, secid: str | None, db_path: Path | str | None = None) -> bool:
    """Точечная проверка наличия карточки в bond_cards без чтения и парсинга всей таблицы."""
    q_isin = str(isin or "").strip().upper()
    q_secid = str(secid or "").strip().upper()
    if not (q_isin or q_secid):
        return False
    with get_conn(db_path) as conn:
        row = conn.execute(
            "SELECT 1 FROM bond_cards WHERE UPPER(secid) = ? OR UPPER(isin) = ? LIMIT 1",
            (q_secid or None, q_isin or None),
        ).fetchone()
    return row is not None


def find_bond_emitter_id(isin: str | None, secid: str | None, db_path: Path | str | None = None) -> str | None:
    """Однозначный локальный EMITTER_ID по точному коду выпуска, без разбора карточек."""
    isin = str(isin or "").strip().upper()
    secid = str(secid or "").strip().upper()
    if not (isin or secid):
        return None
    with get_conn(db_path) as conn:
        rows = conn.execute(
            """SELECT isin, emitter_id FROM bond_cards
               WHERE UPPER(isin) = ? OR UPPER(secid) = ?""",
            (isin or None, secid or None),
        ).fetchall()
    emitter_ids = set()
    for row in rows:
        cached_isin = str(row["isin"] or "").strip().upper()
        if isin and cached_isin and cached_isin != isin:
            return None
        emitter_id = str(row["emitter_id"] or "").strip()
        if emitter_id:
            emitter_ids.add(emitter_id)
    return next(iter(emitter_ids)) if len(emitter_ids) == 1 else None


def get_issuer_groups(db_path: Path | str | None = None) -> dict[str, str]:
    path = Path(db_path) if db_path else DB_PATH
    try:  # группы из data/issuers.json (пишет окно исследований); руками записанные в таблицу главнее
        from bond_picker import issuer_groups_from_file
        out = dict(issuer_groups_from_file())
    except Exception as exc:  # noqa: BLE001
        print(f"[db] группы эмитентов из файла: {exc}")
        out = {}
    with get_conn(path) as conn:
        out.update({r["emitter_id"]: r["group_name"] for r in conn.execute("SELECT * FROM issuer_groups").fetchall()})
    return out


def set_issuer_group(emitter_id: str, group_name: str, db_path: Path | str | None = None) -> None:
    """Руками: python -c "import db; db.set_issuer_group('1234', 'Банк X')"."""
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        conn.execute("INSERT OR REPLACE INTO issuer_groups (emitter_id, group_name) VALUES (?, ?)", (str(emitter_id), group_name))
    _invalidate_caches()


_PICK_FIELDS = ("account_id", "account_generation", "run_id", "kind", "isin", "secid", "name", "emitter_id", "quantity",
                "price_limit", "cost_rub", "yield_pct", "premium_pp", "rating", "mmf_rate", "free_rub",
                "text", "details")


def save_bond_picks(rows: Iterable[dict[str, Any]], db_path: Path | str | None = None) -> list[int]:
    path = Path(db_path) if db_path else DB_PATH
    ids = []
    with get_conn(path) as conn:
        default_acc = _primary_broker_account_id(conn)
        gen_cache: dict[str, int] = {}
        for r in rows:
            row_acc = r.get("account_id") or (r.get("details") or {}).get("account_id") or default_acc
            if row_acc not in gen_cache:
                gen_cache[row_acc] = _account_portfolio_generation(conn, row_acc)
            row_gen = r.get("account_generation")
            if row_gen is None:
                row_gen = gen_cache[row_acc]
            vals = []
            for f in _PICK_FIELDS:
                if f == "account_id":
                    vals.append(row_acc)
                elif f == "account_generation":
                    vals.append(row_gen)
                elif f == "details" and r.get(f) is not None:
                    vals.append(json.dumps(r[f], ensure_ascii=False))
                else:
                    vals.append(r.get(f))
            cur = conn.execute(
                f"INSERT INTO bond_picks ({', '.join(_PICK_FIELDS)}, created_at) VALUES ({', '.join('?' * len(_PICK_FIELDS))}, ?)",
                (*vals, r.get("created_at") or _now()),
            )
            ids.append(cur.lastrowid)
    _invalidate_caches()
    return ids


def get_bond_picks(since: str | None = None, db_path: Path | str | None = None, *,
                   kinds: tuple[str, ...] = (), statuses: tuple[str, ...] = (),
                   account_id: str | None = None) -> list[dict[str, Any]]:
    clauses, params = ["created_at >= ?"], [since or ""]
    for column, values in (("kind", kinds), ("status", statuses)):
        if values:
            clauses.append(f"{column} IN ({','.join('?' for _ in values)})")
            params.extend(values)
    if account_id:
        clauses.append("account_id = ?")
        params.append(account_id)
    with get_conn(path := (Path(db_path) if db_path else DB_PATH)) as conn:
        rows = conn.execute(f"SELECT * FROM bond_picks WHERE {' AND '.join(clauses)} ORDER BY id", params).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["details"] = json.loads(d["details"]) if d.get("details") else {}
        out.append(d)
    return out


def get_bond_pick(pick_id: int, db_path: Path | str | None = None) -> dict[str, Any] | None:
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        row = conn.execute("SELECT * FROM bond_picks WHERE id = ?", (pick_id,)).fetchone()
    return dict(row) if row else None


def set_bond_pick_status(pick_id: int, status: str, qty: float | None = None, price: float | None = None,
                         expect: Iterable[str] | None = None, db_path: Path | str | None = None,
                         at: str | None = None) -> bool:
    """Меняет статус строки подбора. expect — из каких статусов можно (защита от двойного нажатия).
    Строки «на вылет» (kind='swap'): статусы shown | sold | kept; bought_qty/bought_price — проданные штуки и цена."""
    path = Path(db_path) if db_path else DB_PATH
    expect = list(expect or ("shown", "bought", "muted", "cancelled"))
    with get_conn(path) as conn:
        cur = conn.execute(
            f"UPDATE bond_picks SET status = ?, bought_qty = ?, bought_price = ?, bought_at = ? "
            f"WHERE id = ? AND kind IN ('pick', 'week', 'showcase', 'swap') AND status IN ({', '.join('?' * len(expect))})",
            (status, qty, price, (at or _now()) if status in ("bought", "sold") else None, pick_id, *expect),
        )
        changed = cur.rowcount > 0
    if changed:
        _invalidate_caches()
    return changed


def set_bond_pick_detail(pick_id: int, key: str, value: Any, db_path: Path | str | None = None) -> None:
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        conn.execute("UPDATE bond_picks SET details = json_set(COALESCE(details, '{}'), ?, ?) WHERE id = ?",
                     (f"$.{key}", value, pick_id))


def set_bond_pick_reconciled(
    pick_id: int,
    status: str,
    qty: float | None,
    price: float | None,
    at: str | None,
    details: dict[str, Any],
    *,
    expect_status: str | None = None,
    db_path: Path | str | None = None,
) -> bool:
    """Атомарно обновляет статус и поля details строки подбора при сверке с отчётом."""
    path = Path(db_path) if db_path else DB_PATH
    bought_at = (at or _now()) if status in ("bought", "sold") else None
    with get_conn(path) as conn:
        if expect_status is not None:
            cur = conn.execute(
                "UPDATE bond_picks SET status = ?, bought_qty = ?, bought_price = ?, bought_at = ? "
                "WHERE id = ? AND status = ?",
                (status, qty, price, bought_at, pick_id, expect_status),
            )
        else:
            cur = conn.execute(
                "UPDATE bond_picks SET status = ?, bought_qty = ?, bought_price = ?, bought_at = ? WHERE id = ?",
                (status, qty, price, bought_at, pick_id),
            )
        if cur.rowcount == 0:
            return False
        for k, v in details.items():
            conn.execute(
                "UPDATE bond_picks SET details = json_set(COALESCE(details, '{}'), ?, ?) WHERE id = ?",
                (f"$.{k}", v, pick_id),
            )
        conn.commit()
    _invalidate_caches()
    return True


def active_pick_mutes(today: str) -> list[dict[str, Any]]:
    """Действующие отказы, включая выпуски, уже исчезнувшие из последнего подбора."""
    with get_conn() as conn:
        return [dict(row) for row in conn.execute("""
            SELECT p.id, m.isin, COALESCE(NULLIF(p.name,''),m.isin) AS name,
                   COALESCE(NULLIF(a.label,''), CASE WHEN a.account_type='iis3' THEN 'ИИС-3' ELSE 'БС' END)
                       AS account_label, m.until
            FROM bond_pick_mutes m
            LEFT JOIN accounts a ON a.account_id=m.account_id
            JOIN bond_picks p ON p.id=(
                SELECT MAX(q.id) FROM bond_picks q WHERE q.isin=m.isin
                  AND q.account_id=m.account_id AND q.status='muted')
            WHERE m.until>? ORDER BY m.until,p.id
        """, (today,)) if not trading_ended(row["isin"])]


def mute_bond(
    isin: str, until: str, db_path: Path | str | None = None, *, account_id: str | None = None
) -> None:
    """«Не предлагать»: глушит бумагу только на указанном счёте (как keep_swap_bond)."""
    path = Path(db_path) if db_path else DB_PATH
    init_db(path)
    with get_conn(path) as conn:
        target_acc = account_id or _primary_broker_account_id(conn)
        conn.execute(
            "INSERT OR REPLACE INTO bond_pick_mutes (account_id, isin, until, created_at) VALUES (?, ?, ?, ?)",
            (target_acc, isin.upper(), until, _now()),
        )


def unmute_bond(isin: str, db_path: Path | str | None = None, *, account_id: str | None = None) -> None:
    path = Path(db_path) if db_path else DB_PATH
    init_db(path)
    with get_conn(path) as conn:
        if account_id:
            conn.execute(
                "DELETE FROM bond_pick_mutes WHERE account_id = ? AND isin = ?",
                (account_id, isin.upper()),
            )
        else:
            conn.execute(
                "DELETE FROM bond_pick_mutes WHERE account_id = ? AND isin = ?",
                (_primary_broker_account_id(conn), isin.upper()),
            )


def get_bond_mutes(today: str, db_path: Path | str | None = None, *, account_id: str | None = None) -> set[str]:
    path = Path(db_path) if db_path else DB_PATH
    init_db(path)
    with get_conn(path) as conn:
        if account_id:
            return {r[0] for r in conn.execute(
                "SELECT isin FROM bond_pick_mutes WHERE account_id = ? AND until > ?", (account_id, today)
            ).fetchall()}
        return {r[0] for r in conn.execute(
            "SELECT DISTINCT isin FROM bond_pick_mutes WHERE until > ?", (today,)
        ).fetchall()}


def get_bond_mutes_by_account(today: str, db_path: Path | str | None = None) -> set[tuple[str, str]]:
    path = Path(db_path) if db_path else DB_PATH
    init_db(path)
    with get_conn(path) as conn:
        return {(r[0], r[1]) for r in conn.execute(
            "SELECT account_id, isin FROM bond_pick_mutes WHERE until > ?", (today,)
        ).fetchall()}


def add_bought_bond(
    item: dict[str, Any], qty: float, db_path: Path | str | None = None, *, account_id: str | None = None
) -> str:
    """«Купил» в подборе: бумага сразу в портфеле (и под всеми тревогами). Если уже есть — прибавляем штуки.
    Новый отчёт ВТБ перезапишет портфель счёта. Возвращает отметку применения покупки."""
    path = Path(db_path) if db_path else DB_PATH
    stamp = _now() + "#bp"
    with get_conn(path) as conn:
        target_acc = account_id or item.get("account_id") or _primary_broker_account_id(conn)
        conn.execute(
            "INSERT OR IGNORE INTO accounts (account_id, account_type, label, opened_at_manual, updated_at) "
            "VALUES (?, 'broker', 'БС', 0, ?)",
            (target_acc, _now()),
        )
        row = conn.execute(
            "SELECT quantity FROM portfolio WHERE account_id = ? AND UPPER(isin) = ?",
            (target_acc, item["isin"].upper()),
        ).fetchone()
        if row:
            conn.execute(
                "UPDATE portfolio SET quantity = quantity + ?, "
                "value_rub = value_rub * (quantity + ?) / NULLIF(quantity, 0), updated_at = ? "
                "WHERE account_id = ? AND UPPER(isin) = ?",
                (qty, qty, stamp, target_acc, item["isin"].upper()),
            )
        else:
            # Валютная бумага (подбор, kind=fx): номинал и валюта — настоящие, стоимость — по номиналу в рублях на день подбора
            # (face_rub), иначе до ближайшего обновления цен позиция занижена в 8–80 раз
            faceunit = item.get("faceunit") or "RUB"
            nominal = item.get("nominal", 1000.0 if faceunit in ("RUB", "RUR") else None)
            face_rub = item.get("face_rub", nominal if faceunit in ("RUB", "RUR") else None)
            value_rub = (item.get("price") or 100.0) * face_rub / 100 * qty if face_rub is not None else None
            conn.execute(
                """INSERT INTO portfolio (account_id, isin, name, sec_type, quantity, currency, report_price, nominal, secid,
                   faceunit, live_price, value_rub, offer_date, updated_at) VALUES (?, ?, ?, 'bond', ?, 'RUB', ?, ?, ?, ?, ?, ?, ?, ?)""",
                (target_acc, item["isin"], item.get("name") or item["isin"], qty, item.get("price"), nominal, item.get("secid"),
                 faceunit, item.get("price"), value_rub, item.get("offer_date"), stamp),
            )
    return stamp


def remove_bought_bond(
    isin: str, qty: float, stamp: str | None = None, db_path: Path | str | None = None, *,
    account_id: str | None = None, generation: int | None = None,
) -> bool:
    """Убирает применённую покупку, пока отчёт этого счёта не перезаписал остаток."""
    if not stamp or not stamp.endswith("#bp") or not qty > 0:
        return False
    with get_conn(db_path) as conn:
        target_acc = account_id or _primary_broker_account_id(conn)
        if generation is not None:
            if generation != _account_portfolio_generation(conn, target_acc):
                return False
        else:
            # Старые операции не хранят поколение. Если порядок в пределах секунды неизвестен,
            # безопасно снять отметку покупки, не меняя портфель.
            upload = conn.execute(
                "SELECT updated_at FROM agent_state WHERE key IN (?, 'portfolio_generation') "
                "ORDER BY (key = ?) DESC LIMIT 1",
                (f"portfolio_generation:{target_acc}", f"portfolio_generation:{target_acc}"),
            ).fetchone()
            if upload and stamp.removesuffix("#bp") <= upload[0]:
                return False
        cur = conn.execute(
            "UPDATE portfolio SET quantity = quantity - ?, "
            "value_rub = value_rub * (quantity - ?) / quantity, updated_at = ? "
            "WHERE account_id = ? AND UPPER(isin) = ? AND updated_at LIKE '%#bp' AND quantity >= ?",
            (qty, qty, _now() + "#bp", target_acc, isin.upper(), qty),
        )
        if not cur.rowcount:
            return False
        conn.execute(
            "DELETE FROM portfolio WHERE account_id = ? AND UPPER(isin) = ? AND quantity <= 0",
            (target_acc, isin.upper()),
        )
    return True


def keep_swap_bond(isin: str, until: str, db_path: Path | str | None = None, *, account_id: str | None = None) -> None:
    """«Оставляю» в списке «первые на вылет»: бумагу указанного счёта не предлагать продать до даты."""
    path = Path(db_path) if db_path else DB_PATH
    init_db(path)
    with get_conn(path) as conn:
        target_acc = account_id or _primary_broker_account_id(conn)
        conn.execute("INSERT OR REPLACE INTO bond_swap_keeps (account_id, isin, until, created_at) VALUES (?, ?, ?, ?)",
                     (target_acc, isin.upper(), until, _now()))
    _invalidate_caches()


def unkeep_swap_bond(isin: str, db_path: Path | str | None = None, *, account_id: str | None = None) -> None:
    path = Path(db_path) if db_path else DB_PATH
    init_db(path)
    with get_conn(path) as conn:
        if account_id:
            conn.execute("DELETE FROM bond_swap_keeps WHERE account_id = ? AND isin = ?", (account_id, isin.upper()))
        else:
            conn.execute("DELETE FROM bond_swap_keeps WHERE account_id = ? AND isin = ?",
                         (_primary_broker_account_id(conn), isin.upper()))
    _invalidate_caches()


def get_swap_keeps(today: str, db_path: Path | str | None = None, *, account_id: str | None = None) -> set[str]:
    path = Path(db_path) if db_path else DB_PATH
    init_db(path)
    with get_conn(path) as conn:
        if account_id:
            return {r[0] for r in conn.execute(
                "SELECT isin FROM bond_swap_keeps WHERE account_id = ? AND until > ?", (account_id, today)
            ).fetchall()}
        return {r[0] for r in conn.execute("SELECT DISTINCT isin FROM bond_swap_keeps WHERE until > ?", (today,)).fetchall()}


def get_swap_keeps_by_account(today: str, db_path: Path | str | None = None) -> set[tuple[str, str]]:
    path = Path(db_path) if db_path else DB_PATH
    init_db(path)
    with get_conn(path) as conn:
        return {(r[0], r[1]) for r in conn.execute(
            "SELECT account_id, isin FROM bond_swap_keeps WHERE until > ?", (today,)
        ).fetchall()}


def sell_portfolio_bond(
    isin: str, qty: float, db_path: Path | str | None = None, *, account_id: str | None = None
) -> dict[str, Any] | None:
    """«Продал» в списке «первые на вылет»: убираем проданные штуки из портфеля (строку — если продано всё).
    Возвращает {'generation', 'row'} для отмены или None, если остатка для продажи недостаточно."""
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        target_acc = account_id or _primary_broker_account_id(conn)
        row = conn.execute(
            "SELECT * FROM portfolio WHERE account_id = ? AND UPPER(isin) = ?",
            (target_acc, isin.upper()),
        ).fetchone()
        if not row:
            return None
        row = dict(row)
        held = float(row.get("quantity") or 0)
        if not 0 < qty <= held:
            return None
        if qty == held:
            conn.execute("DELETE FROM portfolio WHERE account_id = ? AND UPPER(isin) = ?", (target_acc, isin.upper()))
        else:
            conn.execute(
                "UPDATE portfolio SET quantity = ?, value_rub = value_rub * ? / ? WHERE account_id = ? AND UPPER(isin) = ?",
                (held - qty, held - qty, held, target_acc, isin.upper()),
            )
        gen = _account_portfolio_generation(conn, target_acc)
    return {"generation": gen, "generation_scope": "account", "strict_account_generation": True, "row": row, "sold": qty}


def unsell_portfolio_bond(undo: dict[str, Any] | None, db_path: Path | str | None = None) -> bool:
    """Отмена «Продал»: возвращаем штуки, только если отчёт ВТБ с тех пор не загружали (номер загрузки тот же).
    False — портфель не трогали."""
    if not undo or not undo.get("row"):
        return False
    path = Path(db_path) if db_path else DB_PATH
    row = undo["row"]
    with get_conn(path) as conn:
        target_acc = row.get("account_id") or _primary_broker_account_id(conn)
        # Новые отметки помнят поколение своего счёта: отчёт другого счёта отмену не снимает.
        scope = undo.get("generation_scope")
        if undo.get("strict_account_generation"):
            gen = _account_portfolio_generation(conn, target_acc)
        else:
            gen = _portfolio_generation(conn, target_acc if scope == "account" else None)
        if gen != undo.get("generation"):
            return False
        cur = conn.execute(
            "SELECT quantity FROM portfolio WHERE account_id = ? AND UPPER(isin) = ?",
            (target_acc, row["isin"].upper()),
        ).fetchone()
        if cur:
            now_qty = float(cur[0] or 0)
            back = now_qty + float(undo.get("sold") or 0)
            conn.execute(
                "UPDATE portfolio SET quantity = ?, value_rub = value_rub * ? / ? WHERE account_id = ? AND UPPER(isin) = ?",
                (back, back, now_qty or 1, target_acc, row["isin"].upper()),
            )
        else:
            # строки нет — возвращаем только проданные этой отметкой штуки (другая «Продал» могла убрать остальное)
            sold, held = float(undo.get("sold") or 0), float(row.get("quantity") or 0) or 1.0
            back = {
                **row,
                "account_id": target_acc,
                "quantity": sold,
                "value_rub": (row.get("value_rub") or 0) * sold / held if row.get("value_rub") is not None else None,
            }
            cols = [c for c in _PORTFOLIO_COLS if c in back]
            conn.execute(f"INSERT INTO portfolio ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                         [back[c] for c in cols])
    return True


def upsert_fns_debts(rows: Iterable[dict[str, Any]], db_path: Path | str | None = None) -> int:
    """Сохраняет или обновляет недоимку ФНС по ИНН."""
    path = Path(db_path) if db_path else DB_PATH
    now = _now()
    rows_list = [dict(r) for r in rows]
    items = [(str(r["inn"]).strip(), float(r["debt_rub"]), str(r["as_of"]), now)
             for r in rows_list if r.get("inn") and r.get("debt_rub") is not None and r.get("as_of")]
    if not items:
        return 0
    try:
        import pit_store
        pit_store.snapshot_fns(rows_list, db_path=path)
    except Exception as exc:  # noqa: BLE001
        print(f"[pit_store] fns snapshot skipped: {exc}")
    with get_conn(path) as conn:
        conn.executemany(
            "INSERT INTO fns_debts (inn, debt_rub, as_of, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(inn) DO UPDATE SET debt_rub = excluded.debt_rub, as_of = excluded.as_of, updated_at = excluded.updated_at",
            items,
        )
    _invalidate_caches()
    return len(items)


def replace_fns_debts(rows: Iterable[dict[str, Any]], db_path: Path | str | None = None) -> int:
    """Полностью заменяет таблицу недоимок ФНС свежим квартальным срезом, сохраняя историю релиза в PIT."""
    path = Path(db_path) if db_path else DB_PATH
    now = _now()
    rows_list = [dict(r) for r in rows]
    items = [(str(r["inn"]).strip(), float(r["debt_rub"]), str(r["as_of"]), now)
             for r in rows_list if r.get("inn") and r.get("debt_rub") is not None and r.get("as_of")]
    try:
        import pit_store
        if rows_list:
            pit_store.snapshot_fns(rows_list, db_path=path)
    except Exception as exc:  # noqa: BLE001
        print(f"[pit_store] fns snapshot skipped: {exc}")
    with get_conn(path) as conn:
        conn.execute("DELETE FROM fns_debts")
        if items:
            conn.executemany(
                "INSERT INTO fns_debts (inn, debt_rub, as_of, updated_at) VALUES (?, ?, ?, ?)",
                items,
            )
    _invalidate_caches()
    return len(items)


def get_fns_debts(db_path: Path | str | None = None) -> dict[str, dict[str, Any]]:
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        rows = conn.execute("SELECT inn, debt_rub, as_of, updated_at FROM fns_debts").fetchall()
    return {r["inn"]: dict(r) for r in rows}


def get_fns_debt(inn: str, db_path: Path | str | None = None) -> dict[str, Any] | None:
    if not inn:
        return None
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        row = conn.execute("SELECT inn, debt_rub, as_of, updated_at FROM fns_debts WHERE inn = ?", (str(inn).strip(),)).fetchone()
    return dict(row) if row else None


def count_fns_debts(db_path: Path | str | None = None) -> int:
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        row = conn.execute("SELECT COUNT(*) FROM fns_debts").fetchone()
    return int(row[0]) if row else 0


def save_bond_daily_metrics(trade_date: str, rows: Iterable[tuple[str, float | None, float | None]],
                            cutoff_date: str | None = None, db_path: Path | str | None = None) -> int:
    """Сохраняет дневной срез (secid, prem_pp, price) на trade_date и при наличии cutoff_date чистит старые."""
    path = Path(db_path) if db_path else DB_PATH
    items = [(secid, trade_date, prem_pp, price) for secid, prem_pp, price in rows if secid]
    with get_conn(path) as conn:
        if items:
            conn.executemany(
                "INSERT INTO bond_daily_metrics (secid, trade_date, prem_pp, price) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(secid, trade_date) DO UPDATE SET prem_pp = excluded.prem_pp, price = excluded.price",
                items,
            )
        if cutoff_date:
            conn.execute("DELETE FROM bond_daily_metrics WHERE trade_date < ?", (cutoff_date,))
    return len(items)


def get_bond_daily_metrics(since_date: str, db_path: Path | str | None = None) -> list[dict[str, Any]]:
    path = Path(db_path) if db_path else DB_PATH
    with get_conn(path) as conn:
        rows = conn.execute(
            "SELECT secid, trade_date, prem_pp, price FROM bond_daily_metrics WHERE trade_date >= ? ORDER BY trade_date",
            (since_date,),
        ).fetchall()
    return [dict(r) for r in rows]


def _dump_json(val: Any) -> str | None:
    if val is None or isinstance(val, str):
        return val
    return json.dumps(val, ensure_ascii=False)


def _load_json(val: str | None, default: Any) -> Any:
    if not val:
        return default
    try:
        return json.loads(val)
    except ValueError:
        return default


def save_weekly_review(
    week: str,
    llm_model: str | None = None,
    facts: Any = None,
    dates: Any = None,
    ideas: Any = None,
    backlog: Any = None,
    raw: Any = None,
    created_at: str | None = None,
    db_path: Path | str | None = None,
) -> int:
    """Сохраняет (или обновляет по week) запись недельного обзора."""
    with get_conn(db_path) as conn:
        review_id = _write_weekly_review(conn, week, llm_model, facts, dates, ideas, backlog, raw, created_at or _now())
    _invalidate_caches()
    return review_id


def _write_weekly_review(
    conn: sqlite3.Connection, week: str, llm_model: str | None, facts: Any, dates: Any,
    ideas: Any, backlog: Any, raw: Any, created_at: str,
) -> int:
    conn.execute(
        """
        INSERT INTO weekly_reviews (week, created_at, llm_model, facts_json, dates_json, ideas_json, backlog_json, raw_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(week) DO UPDATE SET
            created_at = excluded.created_at,
            llm_model = excluded.llm_model,
            facts_json = excluded.facts_json,
            dates_json = excluded.dates_json,
            ideas_json = excluded.ideas_json,
            backlog_json = excluded.backlog_json,
            raw_json = excluded.raw_json
        """,
        (
            week,
            created_at,
            llm_model,
            _dump_json(facts),
            _dump_json(dates),
            _dump_json(ideas),
            _dump_json(backlog),
            _dump_json(raw),
        ),
    )
    row = conn.execute("SELECT id FROM weekly_reviews WHERE week = ?", (week,)).fetchone()
    return int(row[0]) if row else 0


def save_weekly_review_and_backlog(
    week: str, llm_model: str, facts: list[dict[str, Any]], dates: list[dict[str, Any]],
    backlog: list[dict[str, Any]], raw: dict[str, Any], today: date, dedup_days: int = 90,
    db_path: Path | str | None = None,
) -> tuple[int, int] | None:
    """Первый обзор недели и бэклог записываются вместе. None — обзор уже записан."""
    with get_conn(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM weekly_reviews WHERE week = ?", (week,)).fetchone():
            return None
        review_id = _write_weekly_review(conn, week, llm_model, facts, dates, [], backlog, raw, _now())
        backlog_saved = _write_build_backlog_items(conn, week, backlog, dedup_days, today, None)
    _invalidate_caches()
    return review_id, backlog_saved


def set_weekly_review_ideas(review_id: int, ideas: list[dict[str, Any]],
                            db_path: Path | str | None = None) -> None:
    with get_conn(db_path) as conn:
        conn.execute("UPDATE weekly_reviews SET ideas_json = ? WHERE id = ?", (_dump_json(ideas), review_id))


def has_weekly_review(week: str, db_path: Path | str | None = None) -> bool:
    path = Path(db_path) if db_path else DB_PATH
    init_db(path)
    with get_conn(path) as conn:
        row = conn.execute("SELECT 1 FROM weekly_reviews WHERE week = ? LIMIT 1", (week,)).fetchone()
    return row is not None


def get_weekly_reviews(limit: int = 4, db_path: Path | str | None = None) -> list[dict[str, Any]]:
    """Возвращает последние недельные обзоры (свежие сверху) с распарсенными полями."""
    path = Path(db_path) if db_path else DB_PATH
    if not path.exists():
        return []
    try:
        # При рендере нужен тот же снимок, что и у портфеля. Чтение отдельной архивной
        # копии по-прежнему не должно запускать на ней миграции.
        active = getattr(_transaction, "current", None)
        use_snapshot = active and active[0] == path
        with (get_conn(path) if use_snapshot else closing(sqlite3.connect(path, timeout=30.0))) as conn:
            conn.row_factory = sqlite3.Row
            if limit and limit > 0:
                rows = conn.execute("SELECT * FROM weekly_reviews ORDER BY week DESC, id DESC LIMIT ?", (limit,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM weekly_reviews ORDER BY week DESC, id DESC").fetchall()
    except sqlite3.OperationalError:
        return []
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        d["facts"] = _load_json(d.get("facts_json"), [])
        d["dates"] = _load_json(d.get("dates_json"), [])
        d["ideas"] = _load_json(d.get("ideas_json"), [])
        d["backlog"] = _load_json(d.get("backlog_json"), [])
        d["raw"] = _load_json(d.get("raw_json"), None)
        out.append(d)
    return out


def _norm_title(title: str | None) -> str:
    return re.sub(r"\s+", " ", (title or "").strip().lower())


def save_build_backlog_items(
    week: str,
    items: Iterable[dict[str, Any]],
    dedup_days: int = 90,
    today: date | str | None = None,
    created_at: str | None = None,
    db_path: Path | str | None = None,
) -> int:
    """Сохраняет новые идеи бэклога с дедупликацией по title за последние dedup_days дней."""
    with get_conn(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        return _write_build_backlog_items(conn, week, items, dedup_days, today, created_at)


def _write_build_backlog_items(
    conn: sqlite3.Connection, week: str, items: Iterable[dict[str, Any]], dedup_days: int,
    today: date | str | None, created_at: str | None,
) -> int:
    if isinstance(today, date):
        ref_date = today
    elif isinstance(today, str) and len(today) >= 10:
        ref_date = date.fromisoformat(today[:10])
    else:
        ref_date = datetime.now(timezone.utc).date()
    cutoff = (ref_date - timedelta(days=dedup_days)).isoformat()
    ts = created_at or (f"{ref_date.isoformat()}T00:00:00+00:00" if today is not None else _now())

    existing = conn.execute(
        "SELECT title FROM build_backlog WHERE substr(created_at, 1, 10) >= ?",
        (cutoff,),
    ).fetchall()
    seen = {_norm_title(r[0]) for r in existing if _norm_title(r[0])}
    inserted = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        norm = _norm_title(title)
        if not norm or norm in seen:
            continue
        seen.add(norm)
        desc = str(item.get("description") or "").strip() or None
        needed = str(item.get("needed_data") or "").strip() or None
        status = str(item.get("status") or "new").strip() or "new"
        conn.execute(
            "INSERT INTO build_backlog (created_at, week, title, description, needed_data, status) VALUES (?, ?, ?, ?, ?, ?)",
            (ts, week, title[:300], desc, needed, status),
        )
        inserted += 1
    return inserted


def get_build_backlog(
    status: str | None = None,
    limit: int = 100,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    path = Path(db_path) if db_path else DB_PATH
    if not path.exists():
        return []
    try:
        with closing(sqlite3.connect(path, timeout=30.0)) as conn:
            conn.row_factory = sqlite3.Row
            sql = "SELECT * FROM build_backlog"
            params: list[Any] = []
            if status is not None:
                sql += " WHERE status = ?"
                params.append(status)
            sql += " ORDER BY created_at DESC, id DESC"
            if limit and limit > 0:
                sql += " LIMIT ?"
                params.append(limit)
            rows = conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError:
        return []
    return [dict(r) for r in rows]
