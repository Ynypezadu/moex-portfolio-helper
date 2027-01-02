"""Одностраничный веб-дашборд инвестиционного агента (FastAPI)."""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import os
import re
import secrets
import threading
import time
import traceback
from contextlib import asynccontextmanager, nullcontext
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from dotenv import load_dotenv
from fastapi import Body, FastAPI, File, Form, HTTPException, Request, Response, UploadFile, status
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.security import HTTPBasicCredentials
from fastapi.templating import Jinja2Templates
from jinja2 import Environment, FileSystemLoader, select_autoescape

load_dotenv()

import agent_schedule
import portfolio_watch
import report_period
import assumed
import backtest
import benefit_book
import bond_picker
import bond_swap
import bybit_balance
import calendar_utils
import index_curve
import default_risk
import exchange_flags
import signal_guard
import fns_debt
import db
from db import AccountContext
import disclosure_feed
import div_rally
import iis_signals
import ldv
import imoex_rebalance
import tax_december
import target_portfolio
import plain_text
import account_compare
import fees as fees_cfg
import health
import learning
import llm_balances
import llm_usage
import market_regime
import outlook
import offers
import pit_store
import ratings
import risk
import scout
import shorts
import system_graph
import trades
import weekly_review
import weekly_thesis
from ratings import is_junk
from vtb_parser import _clean_float as vtb_clean_float
from agent_brain import (
    _is_safe_discount_bond,
    analyze_portfolio_health,
    generate_market_ideas,
)
import moex_client
import portfolio_summary
from moex_client import (
    get_key_rate,
    _clean_float,
    calculate_cashflows,
    calculate_current_month_cashflows,
    enrich_portfolio,
    fetch_board,
    get_moex_index_change,
    payment_schedule_scope,
    missing_fx_bond_value,
    is_unvalued_position as _is_unvalued_position,
    position_value,
)
from tg_notifier import configured as tg_configured, is_urgent_card, send_daily, send_telegram_digest, send_telegram_text, tg_allowed
from vtb_parser import is_recognized_empty_report, parse_vtb_report, report_coverage, validate_items

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
BACKUP_DIR = BASE_DIR / "backups"
BACKUPS_KEEP = 14  # две недели ночных копий
DASHBOARD_PASSWORD = (os.getenv("DASHBOARD_PASSWORD") or "").strip()
WEAK_PASSWORDS = {
    "", "changeme", "password", "123456", "12345678", "123456789", "1234567890",
    "qwerty", "qwerty123", "admin", "admin123", "letmein", "welcome", "iloveyou",
    "monkey", "dragon", "master", "login", "passw0rd", "password1", "abc123",
    "111111", "000000", "1q2w3e4r", "secret", "default",
}

TASK_LOCK = threading.Lock()
TG_SEND_LOCK = threading.Lock()  # две одновременные отправки не должны слать одну карточку дважды
# Проверка сигналов на истории идёт минуты: у неё своя блокировка, чтобы не занимать кнопки дашборда
BACKTEST_LOCK = threading.Lock()
# «Лучшие облигации сейчас»: ежедневный прогон 15:40 и пересчёт после загрузки отчёта не идут одновременно
BOND_SWAP_LOCK = threading.Lock()
_CHAIN_RUN_CTX = threading.local()
_TASK_RUNS_LOCK = threading.Lock()
_MSK_TZ = ZoneInfo("Europe/Moscow")
_SAME_DAY_TRADING_SIGNALS = frozenset({"div_rally", "imoex_inclusion", "imoex_exclusion_short"})
STALE_MARKET_IDEA_DAYS = 2
STALE_WEEKLY_IDEA_DAYS = 7
STALE_ALERT_DAYS = 14


def _parse_idea_dt(raw: Any) -> datetime | None:
    if not raw:
        return None
    text = str(raw).strip().replace(" ", "T").replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        try:
            dt = datetime.fromisoformat(text[:10])
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_stale_tg_card(idea: dict[str, Any], *, now_utc: datetime | None = None) -> bool:
    """Единое правило устаревания карточки для очереди Telegram (старше 2 дн. или внутридневной сигнал за прошлый день)."""
    now = now_utc or datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=STALE_MARKET_IDEA_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    raw = idea.get("created_at")
    if not raw:
        return False
    norm = str(raw).replace("T", " ")[:19]
    if norm < cutoff:
        return True
    if idea.get("signal_type") in _SAME_DAY_TRADING_SIGNALS:
        created_dt = _parse_idea_dt(raw)
        if created_dt and created_dt.astimezone(_MSK_TZ).date() < now.astimezone(_MSK_TZ).date():
            return True
    return False


def _is_actionable_idea(idea: dict[str, Any]) -> bool:
    """Карточка с исполнимым действием (вход/шорт или продажа/сокращение/замена), а не информационная заметка."""
    source_type = idea.get("source_type")
    action = (idea.get("action") or "").upper()
    if source_type == "market_idea":
        return (
            learning.direction_from_action(idea.get("action")) != 0
            or any(token in action for token in ("КУПИТЬ", "УСРЕДН", "ШОРТ", "ПРОДА"))
        )
    if source_type == "portfolio_alert":
        return (
            idea.get("signal_type") in db.SELL_ALERT_SIGNALS
            or learning.direction_from_action(idea.get("action")) < 0
            or any(token in action for token in ("ПРОДА", "ЗАМЕНИТЬ", "СОКРАТ"))
        )
    return False


def _idea_stale_reason(
    idea: dict[str, Any],
    *,
    now_utc: datetime | None = None,
    offer_positions: dict[str, date | None] | None = None,
    offer_conflicts: set[str] | None = None,
) -> str | None:
    """Возвращает причину устаревания карточки сигнала для показа и исполнения, либо None если карточка актуальна."""
    now = now_utc or datetime.now(timezone.utc)
    today_msk_day = now.astimezone(_MSK_TZ).date()
    signal_type = idea.get("signal_type")
    source_type = idea.get("source_type")

    if signal_type == "bond_offer":
        if offer_positions is None or offer_conflicts is None:
            offer_portfolio = db.get_portfolio()
            offer_positions = offers.offer_positions(offer_portfolio)
            offer_conflicts = {c["isin"] for c in offers.offer_conflicts(offer_portfolio)}
        if offers.offer_card_status(idea, offer_positions, today_msk_day, conflicts=offer_conflicts) != "current":
            return "Срок оферты прошёл или бумага отсутствует в портфеле — карточка устарела."
        return None

    if idea.get("tg_sent") == 2:
        return "Сигнал устарел и снят с исполнения."
    if idea.get("evaluated_at"):
        return "Срок сигнала уже завершён."

    created_dt = _parse_idea_dt(idea.get("created_at"))
    if created_dt is None:
        return None
    age_days = (now - created_dt).total_seconds() / 86400.0

    if source_type == "market_idea":
        if signal_type in _SAME_DAY_TRADING_SIGNALS and created_dt.astimezone(_MSK_TZ).date() < today_msk_day:
            return "Торговый сигнал за прошлый день устарел."
        max_days = STALE_WEEKLY_IDEA_DAYS if signal_type == "weekly_thesis" else STALE_MARKET_IDEA_DAYS
        if age_days > max_days:
            return "Идея рынка устарела — действие заблокировано."
    elif source_type == "portfolio_alert":
        if age_days > STALE_ALERT_DAYS:
            return "Тревога по портфелю устарела — проверьте актуальный отчёт."
    return None
# Фоновые пересчёты после загрузки ВТБ, по идентификатору каждого отчёта.
_UPLOAD_RECALC_LOCK = threading.Lock()
_UPLOAD_RECALC_RUNNING: set[str] = set()
_UPLOAD_RECALC_DONE: dict[str, str] = {}
_UPLOAD_RECALC_LATEST: str | None = None


def _register_upload_recalc() -> str:
    global _UPLOAD_RECALC_LATEST
    recalc_id = secrets.token_hex(16)
    with _UPLOAD_RECALC_LOCK:
        _UPLOAD_RECALC_LATEST = recalc_id
        _UPLOAD_RECALC_RUNNING.add(recalc_id)
    return recalc_id


def _finish_upload_recalc(recalc_id: str, result: str) -> None:
    with _UPLOAD_RECALC_LOCK:
        _UPLOAD_RECALC_RUNNING.discard(recalc_id)
        if result == "succeeded" and recalc_id != _UPLOAD_RECALC_LATEST:
            result = "superseded"
        _UPLOAD_RECALC_DONE[recalc_id] = result
        if len(_UPLOAD_RECALC_DONE) > 64:
            del _UPLOAD_RECALC_DONE[next(iter(_UPLOAD_RECALC_DONE))]

# Workaround для Python 3.14: отключаем встроенный LRU-кэш Jinja2 (tuple/dict key conflict),
# но кэшируем скомпилированные шаблоны в простом dict, чтобы не перекомпилировать index.html на каждый GET /.
class _SimpleCacheEnv(Environment):
    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._simple_cache: dict[str, Any] = {}

    def get_template(self, name: Any, parent: Any = None, globals: Any = None):  # noqa: A002
        if parent is None and globals is None and isinstance(name, str):
            tpl = self._simple_cache.get(name)
            if tpl is None:
                tpl = super().get_template(name)
                self._simple_cache[name] = tpl
            return tpl
        return super().get_template(name, parent=parent, globals=globals)


templates = Jinja2Templates(
    env=_SimpleCacheEnv(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=select_autoescape(),
        cache_size=0,
    )
)



def _money(value: Any, digits: int = 0) -> str:
    """1171802.4 → '1 171 802' с неразрывными пробелами, чтобы сумма не переносилась."""
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        return "—"
    return f"{number:,.{digits}f}".replace(",", "\u00a0").replace("-", "−")


def _signed(value: Any, digits: int = 2) -> str:
    """+0.36 / −1.20 с типографским минусом."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    return f"{number:+.{digits}f}".replace("-", "−")


templates.env.filters["money"] = _money
templates.env.filters["human"] = plain_text.human_reason  # простой язык в карточках (11.11)
templates.env.filters["signed"] = _signed
templates.env.globals["side_fee_text"] = f"{fees_cfg.SIDE_FEE_PCT:g}".replace(".", ",")  # комиссия за сторону для подсказок
templates.env.globals["broker_tax_pct_label"] = fees_cfg.broker_tax_pct_label


def _is_weak_password() -> bool:
    return DASHBOARD_PASSWORD.lower() in WEAK_PASSWORDS


_LOCAL_CLIENTS = {"127.0.0.1", "::1", "localhost", "testclient"}
_PROXY_HEADERS = ("x-forwarded-for", "forwarded", "x-real-ip")


def _is_local_client(request: Request) -> bool:
    if any(request.headers.get(h) for h in _PROXY_HEADERS):
        return False
    return bool(request.client and request.client.host in _LOCAL_CLIENTS)


def _client_ip(request: Request) -> str:
    """Реальный клиентский IP: за nginx берём X-Real-IP / первый X-Forwarded-For, иначе peer."""
    peer = (request.client.host if request.client else "") or ""
    # Заголовки прокси доверяем только если TCP-peer — loopback (uvicorn за nginx).
    if peer in _LOCAL_CLIENTS:
        xri = (request.headers.get("x-real-ip") or "").strip()
        if xri:
            return xri.split(",")[0].strip() or peer
        xff = (request.headers.get("x-forwarded-for") or "").strip()
        if xff:
            return xff.split(",")[0].strip() or peer
        fwd = (request.headers.get("forwarded") or "").strip()
        if fwd:
            for part in fwd.split(";"):
                part = part.strip()
                if part.lower().startswith("for="):
                    val = part[4:].strip().strip('"')
                    if val.startswith("[") and "]" in val:
                        val = val[1:val.index("]")]
                    elif ":" in val and val.count(":") == 1:
                        val = val.split(":")[0]
                    return val or peer
    return peer


def _authorize(credentials: HTTPBasicCredentials | None) -> bool:
    """Возвращает True, если пароль верный. Без надёжного пароля снаружи не пускаем никого."""
    if _is_weak_password() or not credentials:
        return False
    return secrets.compare_digest(credentials.password.encode(), DASHBOARD_PASSWORD.encode())


def _is_cross_site(request: Request) -> bool:
    """Запрос на изменение пришёл с чужой страницы (браузер сам приложил бы пароль) — CSRF."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return False
    if request.headers.get("x-requested-with", "") != "XMLHttpRequest":
        return True
    if request.headers.get("sec-fetch-site", "") == "cross-site":
        return True
    origin = request.headers.get("origin") or request.headers.get("referer")
    if not origin or origin == "null":
        return origin == "null"
    return (urlparse(origin).netloc or "").lower() != (request.headers.get("host") or "").lower()


def _auth_required_response() -> Response:
    return Response(
        status_code=status.HTTP_401_UNAUTHORIZED,
        headers={"WWW-Authenticate": "Basic"},
        content='{"detail":"Требуется авторизация"}',
    )


def _parse_basic_auth(request: Request) -> HTTPBasicCredentials | None:
    auth = request.headers.get("Authorization", "")
    if not auth.lower().startswith("basic "):
        return None
    try:
        decoded = base64.b64decode(auth[6:]).decode("utf-8", errors="ignore")
        username, password = decoded.split(":", 1)
        return HTTPBasicCredentials(username=username, password=password)
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return None


_AUTH_FAILURE_LIMIT = 8
_AUTH_WINDOW_SEC = 60
_AUTH_FAILURES: dict[str, tuple[int, float]] = {}
_AUTH_LOCK = threading.Lock()


def _reject_basic_attempt(request: Request, authorized: bool) -> Response | None:
    if request.client is None or not request.headers.get("authorization", "").lower().startswith("basic "):
        return None if authorized else _auth_required_response()
    ip = _client_ip(request) or (request.client.host if request.client else "unknown")
    now = time.monotonic()
    with _AUTH_LOCK:
        count, deadline = _AUTH_FAILURES.get(ip, (0, now + _AUTH_WINDOW_SEC))
        if now >= deadline:
            count, deadline = 0, now + _AUTH_WINDOW_SEC
        if count >= _AUTH_FAILURE_LIMIT:
            return Response(status_code=429, headers={"Retry-After": str(max(1, round(deadline - now)))},
                            content="Слишком много попыток. Повторите через минуту.")
        if authorized:
            _AUTH_FAILURES.pop(ip, None)
            return None
        if ip not in _AUTH_FAILURES and len(_AUTH_FAILURES) >= 2048:
            for peer, (_, expires) in list(_AUTH_FAILURES.items()):
                if expires <= now:
                    _AUTH_FAILURES.pop(peer)
            if len(_AUTH_FAILURES) >= 2048:
                return Response(status_code=429, headers={"Retry-After": str(_AUTH_WINDOW_SEC)})
        _AUTH_FAILURES[ip] = count + 1, deadline
    return _auth_required_response()


def auth_dependency(request: Request) -> Response | None:
    """Зависимость, которая либо пропускает, либо возвращает 401/403."""
    if _is_cross_site(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN, content="Запрос с чужого сайта отклонён")
    if _is_weak_password() and _is_local_client(request):
        return None
    credentials = _parse_basic_auth(request)
    return _reject_basic_attempt(request, _authorize(credentials))


# ---------------------------------------------------------------------------
# Кэшированный индекс МосБиржи (не гоняем сетевой запрос на каждый GET /)
# ---------------------------------------------------------------------------

_moex_index_cache: dict[str, Any] = {"value": None, "at": datetime.min.replace(tzinfo=timezone.utc)}


def _get_cached_moex_index_change(max_age_seconds: float = 900, *, refresh: bool = True) -> float | None:
    """Изменение IMOEX для страницы читается из памяти, обновляется фоновыми задачами."""
    now = datetime.now(timezone.utc)
    age = (now - _moex_index_cache["at"]).total_seconds()
    if not refresh:
        return _moex_index_cache["value"] if age < max_age_seconds else None
    if age < max_age_seconds:
        return _moex_index_cache["value"]
    value = get_moex_index_change()
    if value is not None:
        _moex_index_cache.update(value=value, at=datetime.now(timezone.utc))
    return value


# ---------------------------------------------------------------------------
# Фоновый планировщик
# ---------------------------------------------------------------------------


def _save_health_alerts(health: dict[str, Any]) -> list[dict[str, Any]]:
    """Сохраняет советы по портфелю из analyze_portfolio_health в БД, избегая дублей по (isin, event_category) за 30 дней.
    Возвращает список только что сохраненных новых карточек."""
    portfolio = db.get_portfolio()
    portfolio_by_isin = {
        (item.get("isin") or "").upper(): item
        for item in portfolio
        if item.get("isin")
    }
    recent_pairs = db.get_recent_pairs(days=30)
    recent_protective = db.get_recent_protective_pairs(days=30)

    new_alerts: list[dict[str, Any]] = []
    for idea in health.get("advice", []):
        try:
            ticker = (idea.get("ticker_or_isin") or "").upper()
            action = idea.get("action") or ""
            isin = (idea.get("isin") or ticker).upper()
            category = db._event_category(action)
            pair = (isin, category)
            # Защитную тревогу не глушим мягким советом той же бумаги — только повтором такой же тревоги
            protective_pair = (isin, idea.get("signal_type"))
            if idea.get("signal_type") in learning.PROTECTIVE_SIGNALS:
                if protective_pair in recent_protective:
                    continue
            elif pair in recent_pairs:
                continue

            item = portfolio_by_isin.get(isin) or portfolio_by_isin.get(ticker) or {}
            idea["name"] = idea.get("name") or item.get("name")
            idea["isin"] = item.get("isin") or idea.get("isin")
            idea["sec_type"] = item.get("sec_type") or idea.get("sec_type")
            idea["secid"] = item.get("secid") or idea.get("secid")
            if not learning.should_show(idea):
                # Дневные колебания и прочие неподтверждённые сигналы — в тихую проверку
                learning.save_idea(idea, "shadow_hypothesis")
                continue
            saved_id = learning.save_idea(idea, "portfolio_alert")
            if saved_id:
                new_alerts.append(idea)
                recent_pairs.add(pair)
                recent_protective.add(protective_pair)
        except Exception as exc:  # noqa: BLE001
            print(f"[app] save portfolio_alert failed: {exc}")
    return new_alerts


def _cleanup_invalid_alerts_data(portfolio: list[dict[str, Any]]) -> int:
    """Определяет дефолтные / safe-discount облигации и запускает очистку некорректных алертов."""
    default_bonds: set[str] = set()
    safe_discount_bonds: set[str] = set()

    for item in portfolio:
        if item.get("sec_type") not in ("bond", "eurobond"):
            continue
        isin = (item.get("isin") or "").upper()
        if not isin:
            continue
        price = _clean_float(item.get("live_price") or item.get("report_price"))
        if price is not None and price < 25.0:
            default_bonds.add(isin)
        elif _is_safe_discount_bond(item):
            safe_discount_bonds.add(isin)

    return db.cleanup_invalid_alerts(portfolio, default_bonds, safe_discount_bonds)


def _send_unsent_to_telegram(daily: bool = False) -> bool:
    with TG_SEND_LOCK:
        return _send_unsent_to_telegram_locked(daily)


def _send_unsent_to_telegram_locked(daily: bool = False) -> bool:
    """Запуски агента шлют сразу только срочные карточки (tg_notifier.is_urgent_card), остальные ждут
    сводки дня (daily=True, 16:00 МСК) и уходят вместе с накопленными сообщениями.
    Прежнее описание: отправляет в Telegram одной сводкой все видимые карточки, которые ещё не ушли.
    Новые карточки к этому моменту уже сохранены в БД, поэтому отдельно их не передаём —
    иначе каждая новая идея уходила бы дважды."""
    # Сначала тихий режим: карточка, которую по нынешним правилам показывать нельзя (например, идея
    # нейросети по рынку до аудита 2026-11-11), уходит в тихую проверку и в Telegram не попадает
    try:
        learning.quiet_visible_cards()
    except Exception as exc:  # noqa: BLE001
        print(f"[app] тихий режим перед отправкой не сработал: {exc}")
    unsent = db.get_unsent_telegram_ideas()
    if any(idea.get("signal_type") == "bond_offer" for idea in unsent):
        from calendar_utils import today_msk

        offer_portfolio = db.get_portfolio()
        positions = offers.offer_positions(offer_portfolio)
        conflicts = {c["isin"] for c in offers.offer_conflicts(offer_portfolio)}
        today = today_msk()
        unsent = [idea for idea in unsent if idea.get("signal_type") != "bond_offer"
                  or offers.offer_card_status(idea, positions, today, conflicts=conflicts) == "current"]
    # Карточки старше 2 дней уже не актуальны: не шлём, но закрываем, чтобы не висели
    # created_at в БД — UTC, «ГГГГ-ММ-ДД ЧЧ:ММ:СС» (бывает и с «T»)
    now_utc = datetime.now(timezone.utc)
    _is_stale_card = lambda idea: _is_stale_tg_card(idea, now_utc=now_utc)

    delivery_guard_ok = True
    if signal_guard.snapshot and any(i.get("source_type") == "market_idea" for i in unsent):
        try:
            allowed = signal_guard.snapshot().cards(unsent)
            blocked_ids = [r["id"] for r in unsent if r not in allowed and r.get("id")]
            if blocked_ids:
                db.mark_ideas_site_only(blocked_ids)
            unsent = allowed
        except Exception as exc:
            print(f"[app] не удалось сверить входы Telegram: {type(exc).__name__}")
            delivery_guard_ok = False
            unsent = [i for i in unsent if i.get("source_type") != "market_idea"]
    stale = [i for i in unsent if _is_stale_card(i)]
    held = db.get_held_bonds()
    stale_delivery_ok = True
    if stale:
        # Срочные (неплатёж, оферта, ралли, индекс) не гасим молча: одно короткое сообщение «не дошло вовремя»
        late = [i for i in stale if is_urgent_card(i) and tg_allowed(i) and not (
            i.get("source_type") == "portfolio_alert" and i.get("signal_type") != "bond_offer"
            and (i.get("isin") or i.get("ticker_or_isin") or "").upper() in held)]
        notified = True
        if late:
            lines = []
            for i in late[:10]:
                d = str(i.get("created_at") or "").replace("T", " ")[:10]
                dd = f"{d[8:10]}.{d[5:7]}" if len(d) == 10 else "?"
                lines.append(f"• {i.get('action') or ''} — {i.get('name') or i.get('ticker_or_isin') or i.get('isin') or ''} (от {dd})")
            if len(late) > 10:
                lines.append(f"и ещё {len(late) - 10}")
            text = ("⚠️ Из-за сбоя связи не дошло вовремя:\n" + "\n".join(lines)
                    + "\nПодробности на сайте; сроки могли пройти.")
            try:
                notified = bool(send_telegram_text(text))
            except Exception as exc:  # noqa: BLE001
                print(f"[app] сообщение о просроченных срочных не ушло: {exc}")
                notified = False
            stale_delivery_ok = notified
        late_ids = {id(i) for i in late}
        to_expire = [i for i in stale if notified or id(i) not in late_ids]
        db.mark_ideas_expired([i["id"] for i in to_expire if i.get("id")])
        unsent = [i for i in unsent if i not in stale]
    # Только для сайта (кредитный стресс, облигации без конкретного действия): закрываем, чтобы не висели
    # Бумаги «держу после дефолта» («Оставить»): ранее сохранённые тревоги по ним тоже не шлём (кроме оферты)
    site_only = [i for i in unsent if not tg_allowed(i) or (
        i.get("source_type") == "portfolio_alert" and i.get("signal_type") != "bond_offer"
        and (i.get("isin") or i.get("ticker_or_isin") or "").upper() in held)]
    if site_only:
        db.mark_ideas_site_only([i["id"] for i in site_only if i.get("id")])
        unsent = [i for i in unsent if i not in site_only]
    if not daily:
        unsent = [i for i in unsent if is_urgent_card(i)]
        if not unsent:
            return stale_delivery_ok and delivery_guard_ok
    try:
        ok, sent = send_daily(unsent) if daily else send_telegram_digest(unsent)
        # Помечаем всё, что реально ушло, даже если часть сообщений не доставлена
        db.mark_ideas_tg_sent([i["id"] for i in sent if i.get("id")])
        return stale_delivery_ok and delivery_guard_ok and bool(ok)
    except Exception as exc:  # noqa: BLE001
        print(f"[app] send_telegram_digest failed: {exc}")
        return False


VTB_REMIND_DAYS = 14
VTB_REMIND_STATE_KEY = "vtb_report_reminded_at"


def _remind_stale_vtb_report(today: date | None = None) -> bool:
    """В торговые дни проверяет возраст отчёта ВТБ: если >=14 дн. и не напоминали >=14 дн., шлёт в Telegram."""
    import calendar_utils as cu
    today = today or cu.today_msk()
    if not cu.is_trading_day(today):
        return False
    accounts = db.get_accounts()
    if any(a.get("account_type") == "iis3" for a in accounts):
        raw_state = db.get_state(VTB_REMIND_STATE_KEY)
        state_map = raw_state if isinstance(raw_state, dict) and not raw_state.get("sent_at") else {}
        stale_parts: list[str] = []
        updates: dict[str, dict[str, str]] = dict(state_map)
        for acc in accounts:
            acc_id = acc["account_id"]
            report_raw = acc.get("report_date")
            if not report_raw:
                continue
            try:
                report_dt = date.fromisoformat(str(report_raw)[:10])
            except ValueError:
                continue
            days = (today - report_dt).days
            if days < VTB_REMIND_DAYS:
                continue
            prev = state_map.get(acc_id) if isinstance(state_map.get(acc_id), dict) else {}
            reminded_raw = prev.get("sent_at") if prev.get("report_date") == report_dt.isoformat() else None
            if reminded_raw:
                try:
                    if (today - date.fromisoformat(str(reminded_raw)[:10])).days < VTB_REMIND_DAYS:
                        continue
                except ValueError:
                    pass
            label = acc.get("label") or ("ИИС-3" if acc.get("account_type") == "iis3" else "БС")
            stale_parts.append(f"{label} ({days} дн.)")
            updates[acc_id] = {"report_date": report_dt.isoformat(), "sent_at": today.isoformat()}
        if not stale_parts:
            return False
        text = (
            f"📄 Отчёт ВТБ ({stale_parts[0]}) не обновлялся — загрузите свежий."
            if len(stale_parts) == 1
            else "📄 Отчёты ВТБ не обновлялись: " + ", ".join(stale_parts) + " — загрузите свежие."
        )
        if send_telegram_text(text):
            db.set_state(VTB_REMIND_STATE_KEY, updates)
            return True
        return False

    account = db.get_state("account") or {}
    report_raw = account.get("report_date")
    if not report_raw:
        broker = next((a for a in accounts if a.get("account_type") == "broker" and a.get("report_date")), None)
        report_raw = broker.get("report_date") if broker else None
    if not report_raw:
        return False
    try:
        report_dt = date.fromisoformat(str(report_raw)[:10])
    except ValueError:
        return False
    days = (today - report_dt).days
    if days < VTB_REMIND_DAYS:
        return False
    reminded_raw = db.get_state(VTB_REMIND_STATE_KEY)
    if isinstance(reminded_raw, dict):
        reminded_raw = reminded_raw.get("sent_at") if reminded_raw.get("report_date") == report_dt.isoformat() else None
    if reminded_raw:
        try:
            if (today - date.fromisoformat(str(reminded_raw)[:10])).days < VTB_REMIND_DAYS:
                return False
        except ValueError:
            pass
    if send_telegram_text(f"📄 Отчёт ВТБ не обновлялся {days} дн. — загрузите свежий, если были сделки или выплаты."):
        db.set_state(VTB_REMIND_STATE_KEY, {"report_date": report_dt.isoformat(), "sent_at": today.isoformat()})
        return True
    return False


def _refresh_trade_watch(problems: list[str]) -> None:
    for label, refresh in (
        ("сделки", trades.refresh_open_trades),
        ("старые ручные сделки", trades.close_stale_manual_trades),
        ("шорты", shorts.refresh),
    ):
        try:
            refresh()
        except Exception as exc:  # noqa: BLE001
            print(db.scrub_secrets(f"[app] {label}: {exc}"))
            problems.append(label)
    try:
        if report_period.remind(calendar_utils.today_msk(), send_telegram_text):
            return
    except Exception as exc:
        print(db.scrub_secrets(f"[app] report_period failed: {exc}"))
    try:
        _remind_stale_vtb_report()
    except Exception as exc:  # noqa: BLE001
        print(db.scrub_secrets(f"[app] _remind_stale_vtb_report failed: {exc}"))


def _parse_iso_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _quote_coverage(enriched: list[dict[str, Any]]) -> dict[str, Any]:
    """Покрытие живых котировок биржи по уникальным ISIN (J03)."""
    by_isin: dict[str, bool] = {}
    exchange_failed: set[str] = set()
    ended: dict[str, str] = {}
    unpriced: set[str] = set()
    for item in enriched:
        isin = str(item.get("isin") or "").strip().upper()
        if not isin:
            continue
        if item.get("listing_ended"):
            ended[isin] = item["listing_ended"]
            if not _positive(moex_client.position_value(item, allow_net=False)):
                unpriced.add(isin)
            continue
        ok = bool(item.get("exchange_ok", True) and _positive(item.get("live_price")))
        by_isin[isin] = by_isin.get(isin, False) or ok
        if item.get("exchange_ok") is False:
            exchange_failed.add(isin)
    # При разных ответах по двум договорам приоритет имеет обычная проверка.
    for isin in by_isin:
        ended.pop(isin, None)
    missing = sorted(i for i, ok in by_isin.items() if not ok)
    unpriced.intersection_update(ended)
    return {
        "fresh": len(by_isin) - len(missing),
        "total": len(by_isin),
        "stale": len(missing),
        "exchange_failed": len(exchange_failed.intersection(missing)),
        "complete": not missing,
        **({"ended": ended} if ended else {}),
        **({"unpriced": sorted(unpriced)} if unpriced else {}),
        **({"missing": missing} if missing else {}),
    }


def _record_price_sync(enriched: list[dict[str, Any]], *, source: str) -> dict[str, Any]:
    """Сохраняет отдельное время котировок и их покрытие в agent_state['price_sync'] (J03)."""
    cov = _quote_coverage(enriched)
    now_iso = datetime.now(timezone.utc).isoformat()
    prev = {}
    try:
        raw_prev = db.get_state("price_sync")
        if isinstance(raw_prev, dict):
            prev = raw_prev
    except Exception:  # noqa: BLE001
        prev = {}
    quotes_at = now_iso if cov["fresh"] > 0 else prev.get("quotes_at")
    full_quotes_at = now_iso if (cov["total"] > 0 and cov["complete"]) else prev.get("full_quotes_at")
    payload = {
        "checked_at": now_iso,
        "quotes_at": quotes_at,
        "full_quotes_at": full_quotes_at,
        "coverage": cov,
        "source": source,
    }
    try:
        db.set_state("price_sync", payload)
    except Exception:  # noqa: BLE001
        pass
    return payload


def _record_task_run(
    task_id: str,
    *,
    status: str,
    source: str,
    planned_at: str | None = None,
    started_at: str | None = None,
    finished_at: str | None = None,
    duration_sec: float | None = None,
    detail: str = "",
) -> None:
    """Пишет метаданные запуска задачи (planned_at, started_at, finished_at, длительность, источник, итог) (J04/J05)."""
    try:
        with _TASK_RUNS_LOCK:
            runs = db.get_state("task_runs")
            data = dict(runs) if isinstance(runs, dict) else {}
            prev = dict(data.get(task_id)) if isinstance(data.get(task_id), dict) else {}
            now_iso = finished_at or datetime.now(timezone.utc).isoformat()
            clean_detail = " ".join(db.scrub_secrets(str(detail or "")).split())[:300]
            entry = {
                **prev,
                "status": status,
                "source": source,
                "planned_at": planned_at if planned_at is not None else prev.get("planned_at"),
                "started_at": started_at or now_iso,
                "finished_at": now_iso,
                "duration_sec": duration_sec,
                "detail": clean_detail,
            }
            if status == "ok":
                entry["last_ok_at"] = now_iso
                if planned_at:
                    entry["last_ok_planned_at"] = planned_at
            elif status == "missed" and planned_at:
                entry["last_missed_planned_at"] = planned_at
            data[task_id] = entry
            db.set_state("task_runs", data)
    except Exception:  # noqa: BLE001 — не роняем задачи и тесты с урезанной БД
        pass


def _latest_planned_slot(task_id: str, now: datetime | None = None) -> datetime | None:
    """Последний плановый слот CronTrigger <= now для задачи из scheduler."""
    job = scheduler.get_job(task_id)
    if job is None or not isinstance(job.trigger, CronTrigger):
        return None
    tz = getattr(job.trigger, "timezone", None) or _LOCAL_TZ
    ref = (now or datetime.now(timezone.utc)).astimezone(tz)
    lookback = timedelta(days=35) if task_id in ("restore_check", "fns_debt_refresh") else timedelta(days=8)
    # Для частых задач достаточно короткого окна. Расширяем, только если в нём нет запуска.
    for delta in (timedelta(hours=1), timedelta(days=1), lookback):
        cursor = ref - delta
        candidate = job.trigger.get_next_fire_time(None, cursor)
        if candidate and candidate <= ref:
            break
    last_fire: datetime | None = None
    prev: datetime | None = None
    while True:
        nxt = job.trigger.get_next_fire_time(prev, cursor)
        if nxt is None or nxt > ref:
            break
        last_fire = nxt
        prev = nxt
        cursor = nxt + timedelta(seconds=1)
    return last_fire


def _record_chain_status(
    problems: list[str],
    *,
    source: str = "manual",
    planned_at: str | None = None,
    started_at: str | None = None,
    finished_at: str | None = None,
    price_coverage: dict[str, Any] | None = None,
    prices_at: str | None = None,
) -> None:
    finished_dt = _parse_iso_dt(finished_at) or datetime.now(timezone.utc)
    started_dt = _parse_iso_dt(started_at) or finished_dt
    finished_iso = finished_dt.isoformat()
    started_iso = started_dt.isoformat()
    duration_sec = round(max(0.0, (finished_dt - started_dt).total_seconds()), 2)

    prev = db.get_state("last_run")
    prev = prev if isinstance(prev, dict) else {}
    if "scheduled_at" in prev:
        prev_scheduled_at = prev.get("scheduled_at")
    elif prev.get("source") in (None, "scheduled"):
        prev_scheduled_at = prev.get("at")
    else:
        prev_scheduled_at = None

    outcome = "partial" if problems else "ok"
    record: dict[str, Any] = {
        "at": finished_iso,
        "source": source,
        "planned_at": planned_at,
        "started_at": started_iso,
        "finished_at": finished_iso,
        "duration_sec": duration_sec,
        "status": outcome,
        "errors": list(problems),
        "prices_at": prices_at,
        "price_coverage": price_coverage,
        "first_seen_at": prev.get("first_seen_at") or prev.get("at") or started_iso,
        "scheduled_at": finished_iso if source == "scheduled" else prev_scheduled_at,
        "scheduled_planned_at": planned_at if source == "scheduled" else prev.get("scheduled_planned_at"),
    }
    if source != "scheduled" and prev.get("skipped_at"):
        record["skipped_at"] = prev.get("skipped_at")
        record["skipped_reason"] = prev.get("skipped_reason")
    db.set_state("last_run", record)

    detail = ("частично: " + ", ".join(problems)) if problems else ""
    if source == "scheduled":
        if problems:
            db.log_task("daily_agent_run", False, detail)
        _record_task_run(
            "daily_agent_run",
            status=outcome,
            source=source,
            planned_at=planned_at,
            started_at=started_iso,
            finished_at=finished_iso,
            duration_sec=duration_sec,
            detail=detail,
        )
    elif source == "startup":
        if problems:
            db.log_task("agent_chain_startup", False, detail)
        _record_task_run(
            "agent_chain_startup",
            status=outcome,
            source=source,
            planned_at=planned_at,
            started_at=started_iso,
            finished_at=finished_iso,
            duration_sec=duration_sec,
            detail=detail,
        )
    elif source == "upload_recalc":
        _record_task_run(
            "upload_recalc",
            status=outcome,
            source=source,
            planned_at=None,
            started_at=started_iso,
            finished_at=finished_iso,
            duration_sec=duration_sec,
            detail=detail,
        )


def _run_full_chain(portfolio_items: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """
    Полная цепочка агента:
    enrich -> cleanup -> cashflows -> оценка созревших прогнозов -> health -> ideas -> telegram.
    Каждая идея оценивается один раз, когда выходит её срок.
    """
    ctx = getattr(_CHAIN_RUN_CTX, "meta", None) or {}
    source = str(ctx.get("source") or "manual")
    planned_at = ctx.get("planned_at")
    started_at = datetime.now(timezone.utc).isoformat()
    portfolio = portfolio_items if portfolio_items is not None else db.get_portfolio()
    problems: list[str] = []
    if not portfolio:
        _refresh_trade_watch(problems)
        _record_chain_status(
            problems,
            source=source,
            planned_at=planned_at,
            started_at=started_at,
            price_coverage={"fresh": 0, "total": 0, "stale": 0, "exchange_failed": 0, "complete": True},
        )
        return {"problems": problems, "updated_prices": 0, "saved_cashflows": 0, "health_alerts": 0, "market_ideas": 0}

    llm_usage.start_run()

    enriched = enrich_portfolio(portfolio)
    updated = db.update_live_prices(enriched)
    price_info = _record_price_sync(enriched, source=source)
    coverage = price_info["coverage"]
    if coverage["fresh"] * 2 < coverage["total"]:
        problems.append("биржа не отдала цены")

    # Очистка ложных/устаревших алертов и старых правил
    cleaned_alerts = _cleanup_invalid_alerts_data(enriched)
    if cleaned_alerts:
        print(f"[app] cleanup_invalid_alerts скрыл {cleaned_alerts} карточек")

    flows: dict[str, Any] = {}
    saved_flows = 0
    try:
        flows = calculate_current_month_cashflows(enriched)
        saved_flows = db.save_monthly_cashflows(flows.get("flows", []), keep_isins=flows.get("failed_isins"))
    except Exception as exc:  # noqa: BLE001
        print(f"[app] календарь выплат не посчитан: {exc}")
        problems.append("календарь выплат")
        flows, saved_flows = {}, 0

    try:
        learning.run_learning_cycle()
    except Exception as exc:  # noqa: BLE001
        print(f"[app] run_learning_cycle failed: {exc}")
    try:
        outlook.evaluate_forecasts()
    except Exception as exc:  # noqa: BLE001
        print(f"[app] outlook.evaluate_forecasts failed: {exc}")

    new_alerts: list[dict[str, Any]] = []
    try:
        health = analyze_portfolio_health()
        new_alerts = _save_health_alerts(health)
    except Exception as exc:  # noqa: BLE001
        print(f"[app] analyze_portfolio_health/_save_health_alerts failed: {exc}")
        problems.append("анализ портфеля")

    # Советник по офертам: держать бумагу после оферты или выйти — и как проще выйти
    try:
        offers.run_offer_advisor()
    except Exception as exc:  # noqa: BLE001
        print(f"[app] run_offer_advisor failed: {exc}")
        problems.append("оферты")

    # Разведка по эмитентам через поисковую нейросеть (раз в день, до 5 эмитентов)
    try:
        scout.run_scout()
    except Exception as exc:  # noqa: BLE001
        print(f"[app] run_scout failed: {exc}")

    ideas: list[dict[str, Any]] = []
    try:
        ideas = generate_market_ideas()
    except Exception as exc:  # noqa: BLE001
        print(f"[app] generate_market_ideas failed: {exc}")
        problems.append("идеи по рынку")

    try:
        learning.quiet_visible_cards()
    except Exception as exc:  # noqa: BLE001
        print(f"[app] quiet_visible_cards failed: {exc}")
    if not _send_unsent_to_telegram():
        problems.append("Telegram")

    # «Мои сделки» и шорты: свежие цены и подсказки «пора выходить»
    _refresh_trade_watch(problems)

    if llm_usage.all_failed():
        problems.append("нейросеть не отвечает")
    if llm_usage.accounting_failed():
        problems.append("расход нейросети не подтверждён")
    _record_chain_status(
        problems,
        source=source,
        planned_at=planned_at,
        started_at=started_at,
        price_coverage=price_info["coverage"],
        prices_at=price_info["quotes_at"],
    )

    _refresh_dashboard_market()

    try:
        market_regime.refresh()
    except Exception as exc:  # noqa: BLE001
        print(f"[app] market_regime.refresh failed: {exc}")

    return {
        "problems": problems,
        "updated_prices": updated,
        "saved_cashflows": saved_flows,
        "health_alerts": len(new_alerts),
        "market_ideas": len(ideas),
        "cashflows": {
            "coupons": flows.get("total_coupons_rub"),
            "amort": flows.get("total_amort_rub"),
        },
    }


def _cleanup_old_uploads() -> None:
    """Удаляет временные файлы upload_*.xlsx, оставшиеся от предыдущих загрузок."""
    for p in BASE_DIR.glob("upload_*.xlsx"):
        try:
            p.unlink()
            print(f"[app] удалён старый временный файл: {p.name}")
        except OSError as exc:
            print(f"[app] не удалось удалить {p}: {exc}")


def _maybe_run_startup_chain() -> None:
    """При старте приложения запускает цепочку, если данные анализа/котировок старше 4 часов или неполные."""
    if not TASK_LOCK.acquire(blocking=False):
        print("[startup] Предыдущая задача ещё выполняется, пропускаем.")
        return
    try:
        portfolio = db.get_portfolio()
        if not portfolio:
            print("[startup] Портфель пуст, авто-запуск не нужен.")
            return

        now = datetime.now(timezone.utc)
        last_run = db.get_state("last_run")
        price_sync = db.get_state("price_sync")
        fresh_enough = False
        full_dt = None
        if isinstance(last_run, dict) and last_run.get("at") and not last_run.get("errors"):
            run_dt = _parse_iso_dt(last_run.get("at"))
            if run_dt is not None and (now - run_dt).total_seconds() < 4 * 3600:
                if isinstance(price_sync, dict):
                    cov = price_sync.get("coverage") or {}
                    only_ended = cov.get("total") == 0 and cov.get("ended")
                    full_dt = _parse_iso_dt(price_sync.get("checked_at" if only_ended else "full_quotes_at"))
                    if cov.get("complete") and full_dt is not None and (now - full_dt).total_seconds() < 4 * 3600:
                        fresh_enough = True
                else:
                    cov = last_run.get("price_coverage")
                    if not isinstance(cov, dict) or cov.get("complete", True):
                        fresh_enough = True
        imported = _parse_iso_dt(db.get_state("portfolio_import_at"))
        if imported and fresh_enough:
            fresh_enough = run_dt >= imported and full_dt is not None and full_dt >= imported
        if fresh_enough:
            print("[startup] Анализ и котировки свежие (<4 ч), авто-запуск не нужен.")
            return

        print(f"[startup] Авто-запуск цепочки в {now.isoformat()}")
        prev_ctx = getattr(_CHAIN_RUN_CTX, "meta", None)
        _CHAIN_RUN_CTX.meta = {"source": "startup", "planned_at": None}
        try:
            result = _run_full_chain(portfolio)
        finally:
            _CHAIN_RUN_CTX.meta = prev_ctx
        print(
            f"[startup] Завершён. Обновлено цен: {result['updated_prices']}, "
            f"выплат сохранено: {result['saved_cashflows']}, алертов: {result['health_alerts']}, "
            f"идей рынка: {result['market_ideas']}"
        )
    finally:
        TASK_LOCK.release()


def _task_failures_view(task_runs: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Сбои задач за 7 дней для строки «Сбоев за неделю» (время — местное, Екатеринбург, как на сайте)."""
    labels = {
        "girbo_cache_refresh": "Отчётность эмитентов",
        "weekly_review": "Обзор недели",
        "agent_chain_startup": "Анализ при запуске",
        "daily_agent_run": "Плановый анализ",
        "daily_backup": "Резервная копия",
        "moex_dailytable_refresh": "Календарь торгов Мосбиржи",
        "daily_ratings": "Рейтинги",
    }
    out = []
    last_ok = {}
    if task_runs is None:
        task_runs = db.get_state("task_runs")
    for f in db.get_task_failures(7):
        try:
            when = datetime.fromisoformat(f["at"]).astimezone(_LOCAL_TZ).strftime("%d.%m %H:%M")
        except (TypeError, ValueError):
            when = f["at"]
        task = f["task"]
        if task == "vacation_return":
            continue
        if task not in last_ok:
            # Стартовый анализ и пересчёт после загрузки пишут успех только в task_runs.
            entry = task_runs.get(task) if isinstance(task_runs, dict) else None
            stamp = _parse_iso_dt(entry.get("last_ok_at")) if isinstance(entry, dict) else None
            last_ok[task] = stamp or _parse_iso_dt(db.get_state(f"task_ok:{task}"))
        failure = _parse_iso_dt(f["at"])
        success = last_ok[task]
        text = f["text"] or ""
        if task == "weekly_review" and text.endswith("Обзор не сохранён: truncated"):
            text = "Ответ модели оборвался. Обзор не сохранён."
        elif task == "girbo_cache_refresh" and "PermissionError" in text:
            text = "Не хватило прав на запись отчётности."
        out.append({"task": labels.get(task, task), "when": when, "text": text,
                    "recovered": success.astimezone(_LOCAL_TZ).strftime("%d.%m %H:%M")
                    if failure and success and success > failure else None})
    return out


def _scheduled_job() -> None:
    """Фоновая задача: обновить цены, проанализировать портфель, отправить идеи."""
    planned = _latest_planned_slot("daily_agent_run")
    planned_iso = planned.isoformat() if planned else None
    if not TASK_LOCK.acquire(blocking=False):
        print("[scheduler] Предыдущая задача ещё выполняется, пропускаем.")
        skip_reason = "слот пропущен: предыдущая задача ещё выполняется"
        now_iso = datetime.now(timezone.utc).isoformat()
        try:
            prev = db.get_state("last_run")
            if isinstance(prev, dict):
                db.set_state("last_run", {**prev, "skipped_at": now_iso, "skipped_reason": skip_reason})
            _record_task_run(
                "daily_agent_run",
                status="skipped",
                source="scheduled",
                planned_at=planned_iso,
                started_at=now_iso,
                finished_at=now_iso,
                duration_sec=0.0,
                detail=skip_reason,
            )
            # пропуск слота — тоже сбой расписания: иначе в task_log его не видно вовсе
            db.log_task("daily_agent_run", False, skip_reason)
        except Exception as exc:  # noqa: BLE001
            print(f"[scheduler] пропуск не записан в task_log: {exc}")
        return
    started_dt = datetime.now(timezone.utc)
    try:
        print(f"[scheduler] Запуск в {started_dt.isoformat()}")
        prev_ctx = getattr(_CHAIN_RUN_CTX, "meta", None)
        _CHAIN_RUN_CTX.meta = {"source": "scheduled", "planned_at": planned_iso}
        try:
            result = _run_full_chain()
        finally:
            _CHAIN_RUN_CTX.meta = prev_ctx
        print(
            f"[scheduler] Завершён. Обновлено цен: {result['updated_prices']}, "
            f"выплат сохранено: {result['saved_cashflows']}, алертов: {result['health_alerts']}, "
            f"идей рынка: {result['market_ideas']}"
        )
        if not result.get("problems"):  # с проблемами «частично» уже записано в цепочке — успеха нет
            db.log_task("daily_agent_run", True)
    except Exception as exc:  # noqa: BLE001
        finished_dt = datetime.now(timezone.utc)
        print(db.scrub_secrets(f"[scheduler] Ошибка: {exc}"))
        _record_task_run(
            "daily_agent_run",
            status="error",
            source="scheduled",
            planned_at=planned_iso,
            started_at=started_dt.isoformat(),
            finished_at=finished_dt.isoformat(),
            duration_sec=round(max(0.0, (finished_dt - started_dt).total_seconds()), 2),
            detail=f"{type(exc).__name__}: {exc}",
        )
        db.log_task("daily_agent_run", False, str(exc))
    finally:
        TASK_LOCK.release()


def _run_backtest_job(only_if_missing: bool = False) -> None:
    """Перепроверка сигналов на истории MOEX (раз в месяц и при первом запуске)."""
    if only_if_missing and any(r["source"] != "live" for r in db.get_signal_stats()):
        return
    if not BACKTEST_LOCK.acquire(blocking=False):
        print("[backtest] уже выполняется, пропускаем.")
        return
    try:
        backtest.run_backtest()
    except Exception as exc:  # noqa: BLE001
        print(f"[backtest] Ошибка: {exc}")
    finally:
        BACKTEST_LOCK.release()


def _backup_db_job() -> None:
    """Ночная копия базы на сервере: журнал обучения и сделки не восстановить из отчёта ВТБ."""
    BACKUP_DIR.mkdir(exist_ok=True)
    stamp = datetime.now(_LOCAL_TZ).strftime("%Y%m%d")
    copy = BACKUP_DIR / f"agent-{stamp}.db"
    db.backup_to(copy)
    local_errors = []
    try:
        db.backup_raw_news_to(BACKUP_DIR / f"agent_news_raw-{stamp}.db")
    except Exception as exc:  # noqa: BLE001
        local_errors.append(exc)
    pit_copy = BACKUP_DIR / f"agent_pit-{stamp}.db"
    pit_saved = False
    try:
        pit_saved = bool(pit_store.backup_pit_to(pit_copy))
    except Exception as exc:  # noqa: BLE001
        local_errors.append(exc)

    for family in ("agent", "agent_news_raw", "agent_pit"):
        try:
            db.rotate_backups(BACKUP_DIR, family, BACKUPS_KEEP)
        except Exception as exc:  # noqa: BLE001
            local_errors.append(RuntimeError(f"ротация {family}: {exc}"))

    # Основная копия проверена. Сбой raw или ротации не лишает её облачного дубля.
    try:
        import cloud_backup

        cloud = cloud_backup.upload_latest(copy)
        if cloud == "error":
            db.log_task("cloud_backup", False, "Ошибка отправки; подробности в журнале облака")
        elif cloud == "ok":
            db.log_task("cloud_backup", True)
        if pit_saved and pit_copy.is_file():
            try:
                cloud_pit = cloud_backup.upload_pit(pit_copy)
                if cloud_pit == "error":
                    db.log_task("cloud_backup_pit", False, "Ошибка отправки PIT; подробности в журнале облака")
                elif cloud_pit == "ok":
                    db.log_task("cloud_backup_pit", True)
            except Exception as exc:  # noqa: BLE001
                print(f"[cloud_backup] Ошибка PIT: {exc}")
                db.log_task("cloud_backup_pit", False, f"{type(exc).__name__}: {exc}")
    except Exception as exc:  # noqa: BLE001
        print(f"[cloud_backup] Ошибка: {exc}")
        db.log_task("cloud_backup", False, f"{type(exc).__name__}: {exc}")

    if len(local_errors) == 1:
        raise local_errors[0]
    if local_errors:
        raise RuntimeError(" | ".join(str(exc) for exc in local_errors)) from local_errors[0]


def _restore_check_job() -> None:
    """Раз в месяц: последняя ночная копия открывается во временной папке и проверяется (backup_check). Замок цепочки не берёт."""
    import backup_check
    res = backup_check.run(BACKUP_DIR)
    if not res["ok"]:   # обёртка _logged запишет сбой в task_log и не отметит задачу удачной
        raise RuntimeError(f"{res.get('file')}: " + "; ".join(res["problems"]))


scheduler = BackgroundScheduler()
# Будни Asia/Yekaterinburg: 12:30 и 17:30 — это 10:30 и 15:30 МСК, когда основные торги уже идут
# и цены живые (раньше утренний запуск был до открытия, по вчерашним ценам)
scheduler.add_job(
    _scheduled_job,
    trigger=CronTrigger(day_of_week="mon-fri", hour="12,17", minute="30", timezone="Asia/Yekaterinburg"),
    id="daily_agent_run",
    replace_existing=True,
    misfire_grace_time=600,
    coalesce=True,
)
# 2026-12-05: monthly_backtest и news_forms убраны из расписания — прогнозирование по дневным барам и платная
# потоковая разметка новостей отключены; взамен ведётся ночной PIT-срез рейтингов и сверка исходов решений.
def _pit_maintenance_job() -> None:
    pit_store.snapshot_ratings_weekly(db.get_ratings())
    res = pit_store.outcome_sweep(fetch_missing=True)
    print(f"[pit_store] sweep: measured={res['measured']} no_data={res['no_data']}")


scheduler.add_job(
    _pit_maintenance_job,
    trigger=CronTrigger(hour="4", minute="30", timezone="Asia/Yekaterinburg"),
    id="pit_maintenance",
    replace_existing=True,
    misfire_grace_time=6 * 3600,
    coalesce=True,
)
def _daily_ratings_job() -> None:
    errors: list[str] = []
    try:
        ratings.refresh()
    except Exception as exc:  # noqa: BLE001
        print(f"[ratings] обновление не удалось: {exc}")
        errors.append(f"ratings.refresh: {type(exc).__name__}: {exc}")
    try:
        if not _send_unsent_to_telegram():
            errors.append("Telegram: не все сообщения отправлены")
    except Exception as exc:  # noqa: BLE001
        print(f"[ratings] срочные сообщения не проверены: {exc}")
        errors.append(f"Telegram: {type(exc).__name__}: {exc}")
    if errors:
        raise RuntimeError("; ".join(errors))


# Рейтинги меняются редко: каждую ночь обновляем только устаревшие и новые бумаги
scheduler.add_job(
    _daily_ratings_job,
    trigger=CronTrigger(hour="5", minute="15", timezone="Asia/Yekaterinburg"),
    id="daily_ratings",
    replace_existing=True,
    misfire_grace_time=6 * 3600,
    coalesce=True,
)
# 2026-11-09 (решение пользователя после панели 10 моделей): недельный «взгляд на мир» отключён из расписания;
# новые прогнозы не создаются, оценка прежних идёт отдельно (outlook.evaluate_forecasts)
# Отдельный прогон перед утренним запуском убран 2026-11-19: он нужен был идеям нейросети по акциям (выключены);
# досье и разведке хватает разметки в 09:00 и 21:00 (екб.)
# Дивидендное ралли: в 10:05 МСК — сигналы «купить/продать сегодня до закрытия», в 15:05 — повтор
# на случай сбоя утром (повторный запуск ничего не дублирует)
scheduler.add_job(
    div_rally.run,
    trigger=CronTrigger(day_of_week="mon-fri", hour="12,17", minute="5", timezone="Asia/Yekaterinburg"),
    id="div_rally",
    replace_existing=True,
    misfire_grace_time=1800,
    coalesce=True,
)
# Пересмотр индекса Мосбиржи: ищем объявление нового состава, в конце окна публикации — «купить/шорт»,
# накануне вступления — «продать», на 5-й день после — «откупить». Вечерний запуск — для поздних объявлений
scheduler.add_job(
    imoex_rebalance.run,
    trigger=CronTrigger(day_of_week="mon-fri", hour="12,17,21", minute="7", timezone="Asia/Yekaterinburg"),
    id="imoex_rebalance",
    replace_existing=True,
    misfire_grace_time=1800,
    coalesce=True,
)
# Налоги брокерского счёта: в декабре два коротких напоминания о зачёте убытков (10:10 МСК, будни)
scheduler.add_job(
    tax_december.run,
    trigger=CronTrigger(month="12", day_of_week="mon-fri", hour="12", minute="10", timezone="Asia/Yekaterinburg"),
    id="tax_december",
    replace_existing=True,
    misfire_grace_time=1800,
    coalesce=True,
)
# Календарные сигналы ИИС-3: январский перевод, вычет ФНС (~15 марта), окно пополнения (декабрь), срок lock_until (за 30 дн.)
scheduler.add_job(
    iis_signals.run,
    trigger=CronTrigger(day_of_week="mon-fri", hour="12", minute="15", timezone="Asia/Yekaterinburg"),
    id="iis_signals",
    replace_existing=True,
    misfire_grace_time=3600,
    coalesce=True,
)
# Подбор облигаций «куда вложить свободные деньги» (bond_picker). Оба запуска ничего не делают,
# пока не включён выключатель BOND_PICKER_ENABLED=1 в .env.
def _bond_picker_nightly_job() -> None:
    errors: list[str] = []
    try:
        summary = bond_picker.nightly()
        if summary and (summary.get("invalid") or summary.get("ratings_coverage", 1) < bond_picker.RATINGS_COVERAGE_MIN):
            errors.append("Ночной список облигаций не прошёл проверку полноты")
    except Exception as exc:  # noqa: BLE001
        print(f"[bond_picker] ночной запуск не удался: {exc}")
        errors.append(f"bond_picker.nightly: {type(exc).__name__}: {exc}")
    try:
        if not _send_unsent_to_telegram():
            errors.append("Telegram: не все сообщения отправлены")
    except Exception as exc:  # noqa: BLE001
        print(f"[bond_picker] срочные сообщения не проверены: {exc}")
        errors.append(f"Telegram: {type(exc).__name__}: {exc}")
    if errors:
        raise RuntimeError("; ".join(errors))


# Ночью (04:15 по Екатеринбургу = 02:15 МСК) — список кандидатов: карточки, обороты, рейтинги (не больше 300 страниц за ночь)
scheduler.add_job(
    _bond_picker_nightly_job,
    trigger=CronTrigger(hour="4", minute="15", timezone="Asia/Yekaterinburg"),
    id="bond_picker_nightly",
    replace_existing=True,
    misfire_grace_time=4 * 3600,
    coalesce=True,
)


def _bond_pick_job() -> None:
    errors: list[str] = []
    with BOND_SWAP_LOCK:
        swaps: dict[str, Any] = {"status": "off"}
        try:
            swaps = bond_swap.run(defer_publish=True)
            if swaps.get("assembly_error"):
                exc = swaps["assembly_error"]
                errors.append(f"bond_swap.run: {type(exc).__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            print(f"[bond_swap] не удалось: {exc}")
            errors.append(f"bond_swap.run: {type(exc).__name__}: {exc}")
            swaps = {"status": "protection_failed"}
        try:
            if swaps["status"] == "off":
                result = bond_picker.run()
            elif swaps["status"] == "ok" and bond_swap.has_income_swaps(
                (swaps.get("evaluation") or {}).get("swaps", [])
            ):
                result = {"status": "rotation_first", "decision": {"why": "сначала замены в портфеле"}}
            else:
                # При неполной проверке защиты свежие покупки ждут следующего прогона.
                prepared = swaps.get("prepared") or {"status": swaps["status"]}
                result = bond_picker.run(prepared=prepared)
            if result.get("status") not in ("off", None):
                print(f"[bond_picker] {result.get('status')}: {(result.get('decision') or {}).get('why', '')}")
        except Exception as exc:  # noqa: BLE001
            print(f"[bond_picker] подбор не удался: {exc}")
            errors.append(f"bond_picker.run: {type(exc).__name__}: {exc}")
        try:
            bond_swap.publish(swaps)
            if swaps.get("status") not in ("off", None):
                print(f"[bond_swap] {swaps.get('status')}{' — отправлено' if swaps.get('sent') else ''}")
        except Exception as exc:  # noqa: BLE001
            print(f"[bond_swap] публикация не удалась: {exc}")
            errors.append(f"bond_swap.publish: {type(exc).__name__}: {exc}")
    try:
        if not _send_unsent_to_telegram():
            errors.append("Telegram: не все сообщения отправлены")
    except Exception as exc:  # noqa: BLE001
        print(f"[bond_picker] срочные сообщения не проверены: {exc}")
        errors.append(f"Telegram: {type(exc).__name__}: {exc}")
    if errors:
        raise RuntimeError("; ".join(errors))



_DASHBOARD_REFRESH_LOCK = threading.Lock()


def _refresh_dashboard_market() -> None:
    if not _DASHBOARD_REFRESH_LOCK.acquire(blocking=False):
        return
    try:
        try:
            now_msk = datetime.now(calendar_utils.MSK)
            quiet_window = (not calendar_utils.is_settlement_day(now_msk.date())) or (now_msk.hour < 7)
            idx_ttl = 6 * 3600 if (quiet_window and _moex_index_cache["value"] is not None) else 900
            _get_cached_moex_index_change(max_age_seconds=idx_ttl)
        except Exception as exc:  # noqa: BLE001
            print(f"[app] background moex index update failed: {exc}")
        try:
            index_curve.ensure_extras_warmed()
        except Exception as exc:  # noqa: BLE001
            print(f"[app] background extra index curves warmup failed: {exc}")
        _site_key_rate(None)
        try:
            seen_fx: set[str] = set()
            if bybit_balance.enabled():
                moex_client.fx_rate("USD")
                seen_fx.add("USD")
            for item in db.get_portfolio():
                if item.get("sec_type") in ("bond", "eurobond"):
                    cur = moex_client._norm_currency(item.get("faceunit") or item.get("currency"))
                    if cur != "RUB" and cur not in seen_fx:
                        seen_fx.add(cur)
                        moex_client.fx_rate(cur)
        except Exception as exc:  # noqa: BLE001
            print(f"[app] background fx warmup failed: {exc}")
    finally:
        _DASHBOARD_REFRESH_LOCK.release()

scheduler.add_job(
    _refresh_dashboard_market, "interval", minutes=10, id="dashboard_market",
    replace_existing=True, max_instances=1, coalesce=True, next_run_time=datetime.now(timezone.utc),
)


BOND_SWAP_LOCK_TIMEOUT = 120
# Сколько раз ещё актуальный пересчёт ждёт BOND_SWAP_LOCK (каждая попытка — до таймаута выше).
MAX_LOCK_WAIT = 10


_PICK_AFTER_UPLOAD_OK = frozenset({"ok", "off", "skip", "showcase", "fund_reserve", "not_trading_now", "not_trading_day"})


def _bond_swap_after_upload(wait: bool = False, recalc_id: str | None = None) -> str:
    """Пересчёт замен и единого подбора облигаций по свежему отчёту: в любой день и час, по последним ценам
    биржи, без отправки в Telegram. При wait=True ждёт освобождения BOND_SWAP_LOCK до BOND_SWAP_LOCK_TIMEOUT с.
    Если recalc_id уже не актуален, возвращает superseded и подбор не запускает."""
    acquired = BOND_SWAP_LOCK.acquire(timeout=BOND_SWAP_LOCK_TIMEOUT) if wait else BOND_SWAP_LOCK.acquire(blocking=False)
    if not acquired:
        if recalc_id is not None:
            with _UPLOAD_RECALC_LOCK:
                if recalc_id != _UPLOAD_RECALC_LATEST:
                    return "superseded"
        if wait:
            print("[bond_swap] после отчёта пропущен: таймаут ожидания BOND_SWAP_LOCK")
        return "busy"
    try:
        if recalc_id is not None:
            with _UPLOAD_RECALC_LOCK:
                if recalc_id != _UPLOAD_RECALC_LATEST:
                    return "superseded"
        result = bond_swap.run(ignore_trading_hours=True, queue_week=False)
        swap_status = result["status"]
        print(f"[bond_swap] после отчёта: {swap_status}")
        try:
            pick_res = bond_picker.run(ignore_trading_hours=True, send_tg=False)
            pick_status = pick_res.get("status", "unknown")
            print(f"[bond_picker] после отчёта: {pick_status}")
            if swap_status in ("ok", "off", "no_universe", "not_trading_now", "not_trading_day") and pick_status not in _PICK_AFTER_UPLOAD_OK:
                return pick_status
        except Exception as exc:  # noqa: BLE001
            print(f"[bond_picker] после отчёта ошибка: {exc}")
            if swap_status in ("ok", "off", "no_universe", "not_trading_now", "not_trading_day"):
                return f"picker_error:{type(exc).__name__}"
        return swap_status
    finally:
        BOND_SWAP_LOCK.release()


def _upload_recalc_worker(recalc_id: str) -> None:
    with payment_schedule_scope():
        _recalculate_upload(recalc_id)


def _recalculate_upload(recalc_id: str) -> None:
    """Дорассчитать сохранённый отчёт и отдельно зафиксировать результат."""
    problems = []
    outcome = "failed"
    try:
        # HTTP-запрос держит TASK_LOCK до сохранения отчёта и отправки ответа.
        if TASK_LOCK.acquire(timeout=900):
            try:
                with _UPLOAD_RECALC_LOCK:
                    superseded = recalc_id != _UPLOAD_RECALC_LATEST
                if superseded:
                    outcome = "superseded"
                    return
                prev_ctx = getattr(_CHAIN_RUN_CTX, "meta", None)
                _CHAIN_RUN_CTX.meta = {"source": "upload_recalc", "planned_at": None}
                try:
                    result = _run_full_chain()
                finally:
                    _CHAIN_RUN_CTX.meta = prev_ctx
                if result.get("problems"):
                    problems.append("Цепочка завершилась частично: " + ", ".join(result["problems"]))
            except Exception as exc:  # noqa: BLE001
                problems.append(f"Цепочка: {type(exc).__name__}: {exc}")
            finally:
                TASK_LOCK.release()
        else:
            problems.append("Пересчёт не запустился: задача не освободила блокировку за 900 с")
        # «Лучшие облигации сейчас» — по свежему портфелю, даже если цепочка не отработала.
        # Пока этот recalc_id актуален, ждём замок дольше прежних трёх попыток; устаревший выходим сразу.
        try:
            swap_status = "busy"
            for _ in range(MAX_LOCK_WAIT):
                with _UPLOAD_RECALC_LOCK:
                    if recalc_id != _UPLOAD_RECALC_LATEST:
                        outcome = "superseded"
                        return
                swap_status = _bond_swap_after_upload(wait=True, recalc_id=recalc_id)
                if swap_status == "superseded":
                    outcome = "superseded"
                    return
                if swap_status != "busy":
                    break
            with _UPLOAD_RECALC_LOCK:
                if recalc_id != _UPLOAD_RECALC_LATEST:
                    outcome = "superseded"
                    return
            pending = swap_status == "no_universe" and bond_picker.waiting_for_universe()
            if not pending and swap_status not in ("ok", "off", "not_trading_now", "not_trading_day"):
                problems.append(f"Подбор облигаций: {swap_status}")
        except Exception as exc:  # noqa: BLE001
            problems.append(f"Подбор облигаций: {type(exc).__name__}: {exc}")
        if problems:
            detail = db.scrub_secrets("; ".join(problems))
            print(f"[upload_recalc] {detail}")
            db.log_task("upload_recalc", False, detail)
        else:
            outcome = "succeeded"
    finally:
        _finish_upload_recalc(recalc_id, outcome)


def _default_risk_job() -> None:
    """Долги эмитентов и класс риска дефолта для бумаг портфеля и списка кандидатов (default_risk)."""
    errors: list[str] = []
    skip_fetch = False
    try:
        today_m = calendar_utils.today_msk()
        if not calendar_utils.is_settlement_day(today_m):
            st = default_risk.load_state()
            st_date = st.get("date")
            if st_date and not st.get("failed"):
                age = (today_m - date.fromisoformat(str(st_date)[:10])).days
                if 0 <= age <= 2:
                    skip_fetch = True
    except Exception:  # noqa: BLE001
        skip_fetch = False
    if skip_fetch:
        print("[default_risk] неторговый день, свежий кэш — пропуск загрузки досок")
    else:
        try:
            rows = fetch_board("TQCB") + fetch_board("TQOB")
            result = default_risk.refresh(rows)
            print(f"[default_risk] {result.get('status')}")
            if result.get("status") == "no_board":
                errors.append("default_risk.refresh: нет данных TQCB")
        except Exception as exc:  # noqa: BLE001
            print(f"[default_risk] обновление не удалось: {exc}")
            errors.append(f"default_risk.refresh: {type(exc).__name__}: {exc}")
    try:
        if not _send_unsent_to_telegram():
            errors.append("Telegram: не все сообщения отправлены")
    except Exception as exc:  # noqa: BLE001
        print(f"[default_risk] срочные сообщения не проверены: {exc}")
        errors.append(f"Telegram: {type(exc).__name__}: {exc}")
    if errors:
        raise RuntimeError("; ".join(errors))


# Риск дефолта: раз в день в 03:45 МСК, после ночного списка кандидатов (02:15); без выключателя — это защита
scheduler.add_job(
    _default_risk_job,
    trigger=CronTrigger(hour="5", minute="45", timezone="Asia/Yekaterinburg"),
    id="default_risk_daily",
    replace_existing=True,
    misfire_grace_time=4 * 3600,
    coalesce=True,
)


def _exchange_flags_job() -> None:
    errors = []
    res = exchange_flags.run()
    if res is None:
        raise RuntimeError("Не удалось проверить отметки биржи")
    if res.get("listing_error"):
        errors.append(res["listing_error"])
    if res["failed"]:
        errors.append(f"Не проверены отметки по бумагам: {len(res['failed'])}")
    if res["urgent"] and not _send_unsent_to_telegram():
        errors.append("Telegram: не все срочные сообщения отправлены")
    if errors:
        raise RuntimeError("; ".join(errors))


# Отметки биржи о дефолте у облигаций портфеля: каждое утро в 07:30 МСК (до торгов), без выключателя — это защита
scheduler.add_job(
    _exchange_flags_job,
    trigger=CronTrigger(hour="9", minute="30", timezone="Asia/Yekaterinburg"),
    id="exchange_flags",
    replace_existing=True,
    misfire_grace_time=3 * 3600,
    coalesce=True,
)


# В 15:40 МСК — подбор на живых ценах; текст встаёт в сводку дня 16:00
scheduler.add_job(
    _bond_pick_job,
    trigger=CronTrigger(day_of_week="mon-fri", hour="17", minute="40", timezone="Asia/Yekaterinburg"),
    id="bond_picker_run",
    replace_existing=True,
    misfire_grace_time=900,
    coalesce=True,
)


def _safe(name: str, fn: Any) -> Any:
    def job() -> Any:
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            print(db.scrub_secrets(f"[{name}] не удалось: {exc}\n{traceback.format_exc()}"))
            raise
    return job


# Тезис недели (архив): новые тезисы больше не создаются, оставлен только дорасчёт открытых записей (10:45 МСК).
scheduler.add_job(
    _safe("weekly_thesis", weekly_thesis.track),
    trigger=CronTrigger(day_of_week="mon-fri", hour="12", minute="45", timezone="Asia/Yekaterinburg"),
    id="weekly_thesis_track",
    replace_existing=True,
    misfire_grace_time=1800,
    coalesce=True,
)
# Еженедельный осмотр портфеля и рисков (DeepSeek Flash): пн–вт 11:00 МСК (13:00 Екб);
# в ср–пт без вызовов LLM, только досылка отложенной критической тревоги (weekly_review:tg_pending).
scheduler.add_job(
    _safe("weekly_review", weekly_review.run),
    trigger=CronTrigger(day_of_week="mon-fri", hour="13", minute="0", timezone="Asia/Yekaterinburg"),
    id="weekly_review",
    replace_existing=True,
    misfire_grace_time=1800,
    coalesce=True,
)
# Книга пользы: раз в неделю (суббота, 06:00) пересчитать, что принесло каждое направление против фонда
# денежного рынка. Только сайт, в Telegram ничего не идёт
scheduler.add_job(
    _safe("benefit_book", benefit_book.refresh),
    trigger=CronTrigger(day_of_week="sat", hour="6", minute="0", timezone="Asia/Yekaterinburg"),
    id="weekly_benefit_book",
    replace_existing=True,
    misfire_grace_time=6 * 3600,
    coalesce=True,
)
# Сводка дня в 16:00 МСК отключена по умолчанию (этап C2.5: всё на сайте, в Telegram — только срочное)
TG_DAILY_DIGEST_ENABLED = False
if TG_DAILY_DIGEST_ENABLED:
    scheduler.add_job(
        lambda: _send_unsent_to_telegram(daily=True),
        trigger=CronTrigger(hour="18", minute="0", timezone="Asia/Yekaterinburg"),
        id="tg_daily",
        replace_existing=True,
        misfire_grace_time=3600,
        coalesce=True,
    )
# Лента официальных раскрытий (АЗИПИ, все компании рынка): раз в 10 минут, бережно (1 запрос в 15 с)
scheduler.add_job(
    disclosure_feed.run,
    trigger=CronTrigger(minute="*/10", timezone="Asia/Yekaterinburg"),
    id="disclosure_feed",
    replace_existing=True,
    max_instances=1,
    misfire_grace_time=300,
    coalesce=True,
)
def _moex_dailytable_job() -> dict[str, str]:
    """Тихое обновление календаря торгов MOEX (dailytable); внутри сам держит TTL 7 дней."""
    import market_history
    res = market_history.refresh_dailytable()
    if res is None:
        print("[moex_dailytable] fallback")
        return {
            "task_status": "error",
            "task_detail": "Не удалось обновить календарь MOEX (действуют ручные списки)",
        }
    payload = db.get_state(market_history.DAILYTABLE_KEY)
    fetched = market_history._fetched_at(payload) if isinstance(payload, dict) else None
    if fetched is None or datetime.now(timezone.utc) - fetched >= market_history.DAILYTABLE_TTL:
        print("[moex_dailytable] stale")
        return {
            "task_status": "error",
            "task_detail": "Календарь MOEX не обновился (используется прошлый кэш)",
        }
    print(f"[moex_dailytable] days={len(res)}")
    return {"task_status": "ok"}


# 03:15 ЕКБ, до daily_backup (03:30): TTL 7 дней внутри refresh_dailytable —
# ближайшая ночь до открытия, шесть дней кэша без сети, повтор на следующую ночь при сбое.
scheduler.add_job(
    _moex_dailytable_job,
    trigger=CronTrigger(hour="3", minute="15", timezone="Asia/Yekaterinburg"),
    id="moex_dailytable_refresh",
    replace_existing=True,
    misfire_grace_time=6 * 3600,
    coalesce=True,
    max_instances=1,
)
scheduler.add_job(
    _backup_db_job,
    trigger=CronTrigger(hour="3", minute="30", timezone="Asia/Yekaterinburg"),
    id="daily_backup",
    replace_existing=True,
    misfire_grace_time=6 * 3600,
    coalesce=True,
)

# 1-го числа в 03:50 Екб (01:50 МСК): после ночной копии (03:30) и ДО обслуживания PIT (04:30)
scheduler.add_job(
    _restore_check_job,
    trigger=CronTrigger(day="1", hour="3", minute="50", timezone="Asia/Yekaterinburg"),
    id="restore_check",
    replace_existing=True,
    misfire_grace_time=24 * 3600,
    coalesce=True,
)


def _fns_debt_job() -> None:
    """Редкая фоновая проверка недоимки ФНС (набор 7707329152-debtam); при недоступности nalog.gov.ru безопасно молчит."""
    res = fns_debt.refresh_if_due()
    print(f"[fns_debt] {res.get('status')}")


# 2-го числа каждого месяца в 02:30 Екб (00:30 МСК): тихое обновление налоговой недоимки ФНС (сам модуль держит интервал 30 дн.)
scheduler.add_job(
    _fns_debt_job,
    trigger=CronTrigger(day="2", hour="2", minute="30", timezone="Asia/Yekaterinburg"),
    id="fns_debt_refresh",
    replace_existing=True,
    misfire_grace_time=24 * 3600,
    coalesce=True,
)


def _girbo_refresh_job() -> dict[str, str]:
    """Тихая еженедельная докачка кэша ГИРБО (bo.nalog.gov.ru) малыми порциями для N064."""
    import dossier
    res = dossier.refresh_girbo_cache(limit=15)
    print(f"[girbo] fetched={res['fetched']} notfound={res['notfound']} errors={res['errors']}")
    if res["errors"]:
        done = res["fetched"] + res["notfound"]
        return {"task_status": "partial" if done else "error",
                "task_detail": f"Не удалось проверить {res['errors']} из {done + res['errors']} эмитентов"}
    return {"task_status": "ok"}


scheduler.add_job(
    _girbo_refresh_job,
    trigger=CronTrigger(day_of_week="sun", hour="4", minute="5", timezone="Asia/Yekaterinburg"),
    id="girbo_cache_refresh",
    replace_existing=True,
    misfire_grace_time=24 * 3600,
    coalesce=True,
    max_instances=1,
)


def _broker_ideas_job() -> None:
    """Тихий сбор свежих идей топ-4 инвестдомов с invest-idei.ru в shadow_hypothesis."""
    import broker_ideas
    res = broker_ideas.run()
    print(f"[broker_ideas] fetched={res['fetched']} saved={res['saved']} skipped={res['skipped']}")


scheduler.add_job(
    _broker_ideas_job,
    trigger=CronTrigger(day_of_week="mon-fri", hour="12", minute="0", timezone="Asia/Yekaterinburg"),
    id="broker_ideas_refresh",
    replace_existing=True,
    misfire_grace_time=3600,
    coalesce=True,
    max_instances=1,
)

if llm_usage.monthly_alert_limit():
    scheduler.add_job(
        llm_usage.notify_monthly_spend,
        trigger=CronTrigger(hour="9", minute="0", timezone="Asia/Yekaterinburg"),
        id="llm_monthly_spend_alert",
        replace_existing=True,
        misfire_grace_time=600,
        coalesce=True,
    )

if llm_balances.enabled():
    scheduler.add_job(
        llm_balances.refresh_if_due,
        trigger=CronTrigger(hour="7", minute="10", timezone="Asia/Yekaterinburg"),
        id="llm_balances_refresh",
        replace_existing=True,
        misfire_grace_time=6 * 3600,
        coalesce=True,
    )
    if llm_balances.routerai_enabled():
        scheduler.add_job(
            llm_balances.remind_routerai_token,
            trigger=CronTrigger(hour="9-23", minute=0, timezone="Asia/Yekaterinburg"),
            id="routerai_mcp_reminder",
            replace_existing=True,
            misfire_grace_time=3600,
            coalesce=True,
        )

if bybit_balance.enabled():
    scheduler.add_job(
        bybit_balance.refresh_if_due,
        trigger=CronTrigger(hour="7,19", minute="20", timezone="Asia/Yekaterinburg"),
        id="bybit_balance_refresh",
        replace_existing=True,
        misfire_grace_time=6 * 3600,
        coalesce=True,
    )


# Плановый запуск и восстановление после простоя используют один замок конкретной задачи.
_SLOT_GUARDS: dict[str, Any] = {}
_RECOVERED_SLOTS: dict[str, str] = {}


def _logged(
    task_id: str,
    fn: Any,
    *,
    source: str = "scheduled",
    planned_at: str | None = None,
) -> Any:
    """Обёртка задачи расписания («чёрный ящик»): сбой — в task_log, успех — время в agent_state['task_ok:<id>']."""
    guard = _SLOT_GUARDS.setdefault(task_id, threading.RLock())

    def job() -> Any:
        with guard:
            return run_locked()

    def run_locked() -> Any:
        started_dt = datetime.now(timezone.utc)
        slot_iso = planned_at
        if slot_iso is None and source == "scheduled":
            slot = _latest_planned_slot(task_id, started_dt)
            slot_iso = slot.isoformat() if slot else None
            # До самой задачи не требуем исправности БД. Иначе при повреждении
            # файла не запустится даже обработчик ошибки резервного копирования.
            if slot_iso and _RECOVERED_SLOTS.get(task_id) == slot_iso:
                return {"task_status": "skip", "task_detail": "Слот уже восстановлен"}
        try:
            with llm_usage.run_context():
                result = fn()
        except Exception as exc:  # noqa: BLE001
            finished_dt = datetime.now(timezone.utc)
            detail = f"{type(exc).__name__}: {exc}"
            print(db.scrub_secrets(f"[{task_id}] Ошибка: {exc}"))
            if task_id != "daily_agent_run":
                _record_task_run(
                    task_id,
                    status="error",
                    source=source,
                    planned_at=slot_iso,
                    started_at=started_dt.isoformat(),
                    finished_at=finished_dt.isoformat(),
                    duration_sec=round(max(0.0, (finished_dt - started_dt).total_seconds()), 2),
                    detail=detail,
                )
            db.log_task(task_id, False, detail)
            return {"task_status": "error"}
        if task_id == "daily_agent_run":  # у основной цепочки своя отметка (_scheduled_job)
            return result
        finished_dt = datetime.now(timezone.utc)
        duration_sec = round(max(0.0, (finished_dt - started_dt).total_seconds()), 2)
        status = result.get("task_status") if isinstance(result, dict) else None
        if result is False:
            status = "error"
            result = {"task_status": status, "task_detail": "Задача вернула False"}
        if status in {"partial", "retry", "error"}:
            detail = f"{status}: {result.get('task_detail') or ''}"
            _record_task_run(
                task_id,
                status=status,
                source=source,
                planned_at=slot_iso,
                started_at=started_dt.isoformat(),
                finished_at=finished_dt.isoformat(),
                duration_sec=duration_sec,
                detail=detail,
            )
            db.log_task(task_id, False, detail)
        elif status == "skip":
            _record_task_run(
                task_id,
                status="skip",
                source=source,
                planned_at=slot_iso,
                started_at=started_dt.isoformat(),
                finished_at=finished_dt.isoformat(),
                duration_sec=duration_sec,
                detail=str(result.get("task_detail") or ""),
            )
        elif status == "ok" or (status is None and result is not False):
            _record_task_run(
                task_id,
                status="ok",
                source=source,
                planned_at=slot_iso,
                started_at=started_dt.isoformat(),
                finished_at=finished_dt.isoformat(),
                duration_sec=duration_sec,
            )
            db.log_task(task_id, True)
        return result
    return job


scheduler.add_job(
    portfolio_watch.watch_prices,
    trigger=CronTrigger(day_of_week="mon-fri", hour="12-20", minute="0,30", timezone="Asia/Yekaterinburg"),
    id="portfolio_price_watch", replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=180,
)
scheduler.add_job(
    portfolio_watch.observe,
    trigger=CronTrigger(hour="20", minute="40", timezone="Asia/Yekaterinburg"),
    id="portfolio_observe", replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=3600,
)


for _job in scheduler.get_jobs():
    scheduler.modify_job(_job.id, func=_logged(_job.id, _job.func))


# J05: политика догоняющего запуска после простоя (только безопасные задачи без новых LLM-вызовов;
# пропущенные вне окна или торговые/LLM слоты отдельно фиксируются как missed в task_runs и task_log).
DOWNTIME_RECOVERY_POLICY: dict[str, dict[str, Any]] = {
    "moex_dailytable_refresh": {"window": timedelta(hours=12), "catchup": True, "fn": lambda: _moex_dailytable_job()},
    "daily_backup": {"window": timedelta(hours=20), "catchup": True, "fn": lambda: _backup_db_job()},
    "restore_check": {"window": timedelta(hours=72), "catchup": True, "fn": lambda: _restore_check_job()},
    "exchange_flags": {"window": timedelta(hours=12), "catchup": True, "fn": lambda: _exchange_flags_job()},
    **{key: {"catchup": False} for key in (
        "default_risk_daily", "tax_december", "iis_signals", "daily_ratings",
        "daily_agent_run", "div_rally", "imoex_rebalance", "bond_picker_run",
    )},
}


def _recover_missed_jobs(now: datetime | None = None) -> dict[str, list[str]]:
    """При старте проверяет слоты, пропущенные во время простоя: догоняет разрешённые в окне и фиксирует пропуски."""
    ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    outcome: dict[str, list[str]] = {"ran": [], "missed": []}
    for task_id, cfg in DOWNTIME_RECOVERY_POLICY.items():
        planned = _latest_planned_slot(task_id, ref_now)
        if planned is None:
            continue
        guard = _SLOT_GUARDS.setdefault(task_id, threading.RLock())
        if not guard.acquire(blocking=False):
            continue  # уже выполняется по расписанию
        try:
            raw_runs = db.get_state("task_runs")
            task_runs = raw_runs if isinstance(raw_runs, dict) else {}
            entry = task_runs.get(task_id) if isinstance(task_runs.get(task_id), dict) else {}
            last_ok = _parse_iso_dt(entry.get("last_ok_at"))
            if last_ok is None:
                continue  # новая база без истории запусков — не фабрикуем пропуск
            planned_iso = planned.isoformat()
            if entry.get("planned_at") == planned_iso or last_ok >= planned.astimezone(timezone.utc):
                continue
            age = ref_now - planned.astimezone(timezone.utc)
            if cfg["catchup"] and timedelta(0) <= age <= cfg["window"]:
                runner = _logged(task_id, cfg["fn"], source="recovery", planned_at=planned_iso)
                result = runner()
                if not isinstance(result, dict) or result.get("task_status", "ok") == "ok":
                    _RECOVERED_SLOTS[task_id] = planned_iso
                outcome["ran"].append(task_id)
            else:
                if entry.get("last_missed_planned_at") != planned_iso:
                    detail = f"слот пропущен во время простоя ({planned.strftime('%d.%m %H:%M')})"
                    _record_task_run(
                        task_id,
                        status="missed",
                        source="recovery",
                        planned_at=planned_iso,
                        started_at=ref_now.isoformat(),
                        finished_at=ref_now.isoformat(),
                        duration_sec=0.0,
                        detail=detail,
                    )
                    db.log_task(task_id, False, detail)
                outcome["missed"].append(task_id)
        finally:
            guard.release()
    return outcome


def _startup_sequence() -> None:
    def ensure_benefit_book() -> None:
        book = benefit_book.site_view()
        if not book or (isinstance(book, dict) and "quality" not in book):
            _logged("benefit_book_startup", benefit_book.refresh)()

    ratings_ok = False
    for task_id, fn in (
        ("pit_bootstrap_startup", pit_store.bootstrap_from_live),
        ("agent_chain_startup", _maybe_run_startup_chain),
        ("ratings_startup", ratings.refresh),
        ("benefit_book_startup", ensure_benefit_book),
    ):
        try:
            fn()
            if task_id == "ratings_startup":
                ratings_ok = True
        except Exception as exc:  # noqa: BLE001
            print(db.scrub_secrets(f"[{task_id}] Ошибка: {exc}"))
            detail = f"{type(exc).__name__}: {exc}"
            if task_id == "agent_chain_startup":
                _record_task_run(task_id, status="error", source="startup", detail=detail)
            db.log_task(task_id, False, detail)
    # Стартовое обновление рейтингов могло создать срочные карточки (понижение). Штатная задача 05:15
    # отправляет их сразу; при старте иначе они ждали бы следующей плановой отправки до 04:15.
    tg_ok = False
    try:
        tg_ok = bool(_send_unsent_to_telegram())
    except Exception as exc:  # noqa: BLE001
        print(db.scrub_secrets(f"[ratings_startup] отправка карточек не удалась: {exc}"))
    if ratings_ok and tg_ok:
        slot = _latest_planned_slot("daily_ratings")
        _record_task_run(
            "daily_ratings",
            status="ok",
            source="startup",
            planned_at=slot.isoformat() if slot else None,
        )
    try:
        _recover_missed_jobs()
    except Exception as exc:  # noqa: BLE001
        print(db.scrub_secrets(f"[startup_recovery] Ошибка: {exc}"))


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    import data_guard
    data_guard.mark_observed()
    try:
        fns_debt.load_seed_if_empty()
    except Exception as exc:  # noqa: BLE001
        print(f"[fns_debt] стартовая загрузка не удалась: {exc}")
    import knowledge
    knowledge.import_knowledge_if_present()
    _cleanup_old_uploads()
    signal_guard.snapshot = _signal_snapshot
    scheduler.start()
    threading.Thread(target=_startup_sequence, daemon=True).start()
    if llm_balances.enabled():
        threading.Thread(target=_logged("llm_balances_startup", llm_balances.refresh_if_due), daemon=True).start()
        if llm_balances.routerai_enabled():
            threading.Thread(target=_logged("routerai_reminder_startup", llm_balances.remind_routerai_token),
                             daemon=True).start()
    if bybit_balance.enabled():
        threading.Thread(target=_logged("bybit_balance_startup", bybit_balance.refresh_if_due), daemon=True).start()
    yield
    scheduler.shutdown(wait=False)
    signal_guard.snapshot = None


app = FastAPI(
    title="MOEX Portfolio Helper",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
app.add_middleware(GZipMiddleware, minimum_size=1024)


# ---------------------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------------------


_ORIG_MOEX_POSITION_VALUE = moex_client.position_value
_position_value = position_value  # прежнее имя — для тестов и вызовов внутри app


def _site_position_value(item: dict[str, Any]) -> float:
    """Оценка позиции для рендера GET /: без сетевых запросов FX при холодном кэше."""
    if _position_value is not _ORIG_MOEX_POSITION_VALUE:
        return _position_value(item)
    if position_value is not _ORIG_MOEX_POSITION_VALUE:
        return position_value(item)
    return moex_client.position_value(item, allow_net=False)


def _portfolio_summary(
    portfolio: list[dict[str, Any]],
    value_fn: Any = None,
) -> dict[str, Any]:
    return portfolio_summary.summarize(portfolio, value_fn or _position_value)


def _load_ideas(now_utc: datetime | None = None) -> dict[str, list[dict[str, Any]]]:
    """Возвращает видимые актуальные идеи из БД, дедуплицируя по (isin, action) отдельно для alerts и market."""
    with db.get_conn() as conn:
        rows = conn.execute(
            """
            SELECT *
            FROM sent_ideas
            WHERE COALESCE(is_hidden, 0) = 0
              AND source_type IN ('portfolio_alert', 'market_idea')
            ORDER BY created_at DESC
            LIMIT 200
            """
        ).fetchall()

    now = now_utc or datetime.now(timezone.utc)
    raw_ideas = [dict(row) for row in rows]
    offer_positions: dict[str, date | None] | None = None
    offer_conflicts: set[str] | None = None
    if any(i.get("signal_type") == "bond_offer" for i in raw_ideas):
        offer_portfolio = db.get_portfolio()
        offer_positions = offers.offer_positions(offer_portfolio)
        offer_conflicts = {c["isin"] for c in offers.offer_conflicts(offer_portfolio)}

    alerts: list[dict[str, Any]] = []
    market: list[dict[str, Any]] = []
    seen_alerts: set[str] = set()
    seen_market: set[str] = set()

    for idea in raw_ideas:
        if db.archived_instrument(idea):
            continue
        if _idea_stale_reason(
            idea, now_utc=now, offer_positions=offer_positions, offer_conflicts=offer_conflicts,
        ):
            continue
        source_type = idea.get("source_type")
        key_isin = (idea.get("isin") or idea.get("ticker_or_isin") or "").upper()

        if source_type == "portfolio_alert":
            # По одной бумаге — одна, самая свежая карточка (разные формулировки одного совета не дублируем)
            if key_isin in seen_alerts:
                continue
            seen_alerts.add(key_isin)
            alerts.append(idea)
        elif source_type == "market_idea":
            if key_isin in seen_market:
                continue
            seen_market.add(key_isin)
            market.append(idea)

    return {"alerts": alerts, "market": market}


def _calendar_days(
    cashflows: list[dict[str, Any]], year: int | None = None, month: int | None = None,
) -> tuple[list[dict[str, Any] | None], int, int]:
    """Строит список ячеек календаря месяца с выплатами (по умолчанию — текущего)."""
    if year is None or month is None:
        today = datetime.now(ZoneInfo("Asia/Yekaterinburg")).date()
        year, month = today.year, today.month

    first = date(year, month, 1)
    start_weekday = first.weekday()  # Пн=0
    if month == 12:
        days_in_month = (date(year + 1, 1, 1) - first).days
    else:
        days_in_month = (date(year, month + 1, 1) - first).days

    flows_by_date: dict[str, dict[str, Any]] = {}
    for f in cashflows:
        d = f.get("pay_date")
        if not d or not str(d).startswith(f"{year}-{month:02d}"):
            continue
        bucket = flows_by_date.setdefault(d, {"coupon_total": 0.0, "amort_total": 0.0, "flows": []})
        coupon = float(f.get("coupon_rub") or 0)
        amort = float(f.get("amort_rub") or 0)
        bucket["coupon_total"] += coupon
        bucket["amort_total"] += amort
        bucket["flows"].append(f)

    days: list[dict[str, Any] | None] = []
    for _ in range(start_weekday):
        days.append(None)
    for day_num in range(1, days_in_month + 1):
        d = date(year, month, day_num).isoformat()
        info = flows_by_date.get(d)
        days.append({
            "date": d,
            "day": day_num,
            "coupon_total": round(info["coupon_total"], 2) if info else 0.0,
            "amort_total": round(info["amort_total"], 2) if info else 0.0,
            "flows": info["flows"] if info else [],
        })
    return days, year, month


_MONTHS_RU = (
    "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
    "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
)
_MONTHS_RU_GENITIVE = (
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)
_WEEKDAYS_RU = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
_LOCAL_TZ = ZoneInfo("Asia/Yekaterinburg")


# Выплаты всех месяцев считаются по расписанию биржи для текущего состава портфеля.
CALENDAR_MONTHS_BACK, CALENDAR_MONTHS_AHEAD = 6, 12
_CALENDAR_LOCK = threading.Lock()
_CALENDAR_INPUTS = (
    "account_id", "account_type", "account_label", "sec_type", "name", "secid",
    "quantity", "faceunit", "currency", "nominal", "coupon_rate", "coupon_date",
)


def _shift_month(year: int, month: int, delta: int) -> str:
    index = year * 12 + (month - 1) + delta
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


def _calendar_months(today: date) -> list[str]:
    return [_shift_month(today.year, today.month, d) for d in range(-CALENDAR_MONTHS_BACK, CALENDAR_MONTHS_AHEAD + 1)]


def _calendar_digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _schedule_flows(
    today: date, *, refresh: bool = True,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, Any]]:
    """Хранит успешные оценки отдельно по выпускам и повторяет только пропуски."""
    requested_months = set(_calendar_months(today))
    day = today.isoformat()
    with _CALENDAR_LOCK if refresh else nullcontext():
        positions: dict[str, list[dict[str, Any]]] = {}
        for item in db.get_portfolio():
            if (item.get("sec_type") in ("bond", "eurobond")
                    and item.get("isin") and float(item.get("quantity") or 0) > 0):
                positions.setdefault(item["isin"], []).append(item)
        signatures = {
            isin: _calendar_digest([
                [p.get(key) for key in _CALENDAR_INPUTS]
                for p in sorted(items, key=lambda p: p.get("account_id") or "")
            ])
            for isin, items in positions.items()
        }
        generation = _calendar_digest(signatures)
        prior = (db.get_state("calendar_schedule") or {}).get("securities", {})
        securities = {
            isin: entry for isin, entry in prior.items()
            if entry["signature"] == signatures.get(isin)
        }
        pending = {
            isin for isin in positions
            if (securities.get(isin) or {}).get("data_date") != day
        }
        if refresh and pending:
            result = calculate_cashflows(
                [item for isin, items in positions.items() if isin in pending for item in items],
                requested_months,
            )
            successful = pending.difference(result.get("failed_isins", []))
            merged: dict[tuple[str, str, str], dict[str, Any]] = {}
            for f in result.get("flows", []):
                isin = f.get("isin")
                if isin not in successful:
                    continue
                acc_id = f.get("account_id") or ""
                acc_type = f.get("account_type") or "broker"
                key = (acc_id, isin, f.get("pay_date") or "")
                row = merged.setdefault(key, {
                    "account_type": acc_type,
                    "account_label": f.get("account_label") or ("ИИС-3" if acc_type == "iis3" else "БС"),
                    "name": f.get("name"),
                    "pay_date": f.get("pay_date"),
                    "coupon_rub": 0.0,
                    "amort_rub": 0.0,
                })
                row["coupon_rub"] = round(row["coupon_rub"] + float(f.get("coupon_rub") or 0), 2)
                row["amort_rub"] = round(row["amort_rub"] + float(f.get("amort_rub") or 0), 2)
            flows_by_isin: dict[str, list[dict[str, Any]]] = {isin: [] for isin in successful}
            for (_, isin, _), row in merged.items():
                flows_by_isin[isin].append(row)
            for isin, rows in flows_by_isin.items():
                securities[isin] = {"signature": signatures[isin], "data_date": day, "flows": rows}
            db.set_state("calendar_schedule", {"securities": securities})
            pending.difference_update(successful)
        by_month: dict[str, list[dict[str, Any]]] = {}
        for entry in securities.values():
            for row in entry["flows"]:
                by_month.setdefault(str(row["pay_date"])[:7], []).append(row)
        data_date = min((entry["data_date"] for entry in securities.values()), default=None)
        return by_month, {
            "portfolio_generation": generation,
            "data_date": data_date if positions else day,
            "complete": not pending,
            "missing_count": len(pending),
        }


def _calendar_payload(month: str | None = None, *, refresh: bool = True) -> dict[str, Any]:
    """Данные календаря одного месяца для сайта: ячейки, итоги, соседние месяцы для стрелок."""
    today = datetime.now(_LOCAL_TZ).date()
    current = f"{today:%Y-%m}"
    months = _calendar_months(today)
    month = month or current
    if month not in months:
        raise HTTPException(status_code=400, detail="Такого месяца в календаре нет")
    year, mon = int(month[:4]), int(month[5:7])
    schedule, metadata = _schedule_flows(today, refresh=refresh)
    flows = schedule.get(month, [])
    has_iis = db.has_iis3()
    days, _, _ = _calendar_days(flows, year, mon)
    for d in days:
        if d:
            formatted = []
            for f in d["flows"]:
                item = {
                    "name": f.get("name"),
                    "coupon_rub": float(f.get("coupon_rub") or 0),
                    "amort_rub": float(f.get("amort_rub") or 0),
                }
                if has_iis:
                    acc_type = f.get("account_type") or "broker"
                    item["account_label"] = f.get("account_label") or ("ИИС-3" if acc_type == "iis3" else "БС")
                formatted.append(item)
            d["flows"] = formatted
    position = months.index(month)
    return {
        **metadata,
        "month": month,
        "title": f"{_MONTHS_RU[mon - 1]} {year}",
        "genitive": _MONTHS_RU_GENITIVE[mon - 1],
        "is_current": month == current,
        "today": today.isoformat(),
        "days": days,
        "coupons": round(sum(d["coupon_total"] for d in days if d), 2),
        "amort": round(sum(d["amort_total"] for d in days if d), 2),
        "max": max((d["coupon_total"] + d["amort_total"] for d in days if d), default=0.0),
        "prev": months[position - 1] if position > 0 else None,
        "next": months[position + 1] if position + 1 < len(months) else None,
    }


def _report_age_days(report_date: str | None, today: date | None = None) -> int | None:
    """Сколько дней прошло с даты отчёта ВТБ ('2026-10-27'). today — для тестов (по умолчанию сегодня)."""
    try:
        base = today or datetime.now(_LOCAL_TZ).date()
        return (base - date.fromisoformat(str(report_date)[:10])).days
    except (TypeError, ValueError):
        return None


def _format_local_time(value: str | None) -> str | None:
    """'2026-10-27T09:22:58+00:00' → '27.10 в 14:22' по местному времени."""
    if not value:
        return None
    try:
        local = datetime.fromisoformat(str(value)).astimezone(_LOCAL_TZ)
    except ValueError:
        return None
    return local.strftime("%d.%m в %H:%M")


def _report_upload_hint(accounts: list[dict[str, Any]]) -> str:
    """Дата отчёта и время его загрузки могут отличаться."""
    imports = {}
    for entry in db.get_report_imports():  # последние первыми
        imports.setdefault((entry["account_id"], entry["report_date"]), entry["imported_at"])
    lines = []
    for kind, label in (("broker", "БС"), ("iis3", "ИИС-3")):
        matches = [a for a in accounts if a.get("account_type") == kind]
        for acc in matches or [{}]:
            day = acc.get("report_date")
            when = _format_local_time(imports.get((acc.get("account_id"), day)))
            note = f"отчёт за {_format_short_date(day)}" if day else "нет отчёта"
            if when:
                note += f", загружен {when} (ЕКБ)"
            elif day:
                note += ", время загрузки неизвестно"
            lines.append(f"{label} · {note}")
    return "\n".join(lines)


def _format_short_date(value: str | None) -> str | None:
    """'2026-10-27' → '27.10'."""
    return f"{value[8:10]}.{value[5:7]}" if value else None


def _next_run_text() -> str | None:
    job = scheduler.get_job("daily_agent_run")
    run_at = getattr(job, "next_run_time", None) if job else None
    if not run_at:
        return None
    local = run_at.astimezone(_LOCAL_TZ)
    return f"{_WEEKDAYS_RU[local.weekday()]} {local.strftime('%H:%M')}"


# ---------------------------------------------------------------------------
# Эндпоинты
# ---------------------------------------------------------------------------


FAVICON_SVG = (BASE_DIR / "static" / "favicon.svg").read_bytes()



PROJECT_JOURNAL = Path(__file__).with_name("project_journal.md")
_JOURNAL_CACHE: tuple[float, str] | None = None


def _project_journal() -> str:
    """История изменений проекта, включая записи каждой выкладки."""
    global _JOURNAL_CACHE
    try:
        mtime = PROJECT_JOURNAL.stat().st_mtime
        if _JOURNAL_CACHE is not None and _JOURNAL_CACHE[0] == mtime:
            return _JOURNAL_CACHE[1]
        text = PROJECT_JOURNAL.read_text(encoding="utf-8")
        _JOURNAL_CACHE = (mtime, text)
        return text
    except OSError:
        return ""

PROJECT_PLAN = Path(__file__).with_name("project_plan.md")
_PLAN_LINE = __import__("re").compile(r"^\s*[-*]\s*(\d{4}-\d{2}-\d{2})\s*[—–-]\s*(.+?)\s*[—–-]\s*\(([^()]*)\)\s*$")
_WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")


def _plan_items(today: date | None = None, path: Path | None = None, months: int = 2) -> dict[str, Any]:
    """План для кнопки «План»: будущие пункты по дате, прошедшие за 7 дней отдельно. Дни покупок
    добавляются сами на `months` месяца вперёд (без дублей с файлом). Битая строка — пропуск."""
    import calendar_utils as cu
    today = today or cu.today_msk()
    items: list[tuple[date, str, str]] = []
    try:
        text = (path or PROJECT_PLAN).read_text(encoding="utf-8")
    except OSError:
        text = ""
    for line in text.splitlines():
        m = _PLAN_LINE.match(line)
        if not m:
            continue
        try:
            day = date.fromisoformat(m.group(1))
        except ValueError:
            continue
        items.append((day, m.group(2).strip(), m.group(3).strip()))
    try:
        have = {d for d, what, _ in items if "день покупок" in what.lower()}
        end = today + timedelta(days=months * 31)
        day = today - timedelta(days=7)
        while day <= end:
            if cu.is_buy_day(day) and day not in have:
                items.append((day, "день покупок", "само"))
            day += timedelta(days=1)
    except Exception as exc:  # noqa: BLE001
        print(f"[plan] дни покупок: {exc}")
    try:
        for d_iis, what_iis, who_iis in iis_signals.plan_items(today=today, months=months):
            items.append((d_iis, what_iis, who_iis))
    except Exception as exc:  # noqa: BLE001
        print(f"[plan] сигналы ИИС-3: {exc}")
    items.sort(key=lambda t: t[0])

    def row(d: date, what: str, who: str) -> dict[str, Any]:
        detail = ""
        if what.startswith("день покупок"):
            detail = "Агент проверит свободные деньги и подберёт бумаги по счетам. Если решите купить, заявку отправляете вы."
        elif what.startswith("заседание ЦБ"):
            detail = "При следующем расчёте агент учтёт обновлённую ставку. Проверьте, как изменилась доходность предложенных бумаг."
        elif what.startswith("налоги"):
            detail = "Сверьте налоговый отчёт ВТБ и цены покупки на БС. Если есть подходящие бумаги, агент оценит экономию с учётом комиссий."
        elif what.startswith("уточнить комиссии"):
            detail = "Сравните фактическое списание за сделку с тарифом. Резерв автоматически не меняется."
        elif what.startswith("проверка совпадений признаков риска"):
            detail = ("Сравните, как часто за 30 дней биржа отмечала дефолт или техдефолт "
                      "после одного признака и после совпадения нескольких. На советы проверка не влияет.")
            if today >= d:
                try:
                    groups = portfolio_watch.review(today)["by_kind"]
                    for group, label in (("convergence", "Совпадения"), ("single", "Один признак")):
                        stats = groups[group]
                        done = stats["event"] + stats["no_event"]
                        detail += (f" {label} — {stats['event']} из {done} с известным итогом, "
                                   f"без данных {stats['unknown']}, ждём {stats['pending']}.")
                except Exception:
                    detail += " Итоги пока недоступны."
        elif what.startswith("проверка целей портфеля"):
            detail = "Сравните фактические доли с целевыми и сделки с фондом LQDT. Решите, какие правила сохранить."
        elif who == "ИИС-3":
            if "вычет" in what:
                detail = "Сверьте пополнения за прошлый год с данными в личном кабинете ФНС. Заявление подаёте вы."
            elif "пополнения" in what:
                detail = "Проверьте взносы по последнему отчёту ВТБ и решите, сколько внести до конца года."
            else:
                detail = "Сверьте дату договора и условия у брокера. Счёт останется открытым."
        return {"date": d.isoformat(), "ddmm": d.strftime("%d.%m"), "weekday": _WEEKDAYS[d.weekday()],
                "what": what, "who": who, "detail": detail}
    upcoming = [row(*t) for t in items if t[0] >= today]
    past = [row(*t) for t in items if today - timedelta(days=7) <= t[0] < today]
    return {"upcoming": upcoming, "past": past}


@app.get("/favicon.svg", include_in_schema=False)
def favicon():
    # Иконка без пароля: в ней нет данных, а браузер просит её отдельно
    return Response(content=FAVICON_SVG, media_type="image/svg+xml",
                    headers={"Cache-Control": "public, max-age=86400"})


RISK_PRICE_BELOW = 80.0       # цена ниже (% номинала) — «дёшево» только вместе с низким рейтингом
RISK_DEFAULT_PRICE = 25.0     # цена ниже — бумага уже «после дефолта», в «Риск» не входит
RISK_TIERS = {1: "двойной риск (мелкий эмитент и очень высокая премия)", 2: "высокая премия к ОФЗ",
              3: "рейтинг понижен за последние 12 месяцев", 4: "рейтинг BB+ и ниже",
              5: "цена ниже 80% и рейтинг ниже A− или нет"}
# Ступень 3 (консилиум 16.11.2026, «да» пользователя): понижение считается, только если сейчас рейтинг ниже A− или его нет;
# история понижений ведётся с 15.11.2026 (db.get_rating_downgrades), срок — как у знака «З» (bond_swap.RATING_DOWNGRADE_DAYS)
# Одно лишь «без рейтинга» в «Риск» не входит (консилиум 16.11.2026: неизвестность — не доказанная опасность, шум)


def _risk_ranks(portfolio: list[dict[str, Any]], marks_rows: dict[str, dict[str, Any]],
                ratings: dict[str, dict[str, Any]], now: datetime | None = None,
                is_defaulted: Any = None, held: set[str] | None = None,
                downgrades: Any = None) -> dict[str, dict[str, Any]]:
    """Бумаги для фильтра «Риск» в «Составе портфеля»: ISIN (верхний регистр) → {'tier', 'order', 'why'}.
    Без сети. ОФЗ и бумаги «после дефолта» не входят; уровень 1 — самый опасный; order — сквозной номер от
    самой рискованной. Внутри уровня: премия к ОФЗ по убыванию, цена по возрастанию, имя."""
    now = now or datetime.now(timezone.utc)
    if is_defaulted is None:
        defaulted_set = db.get_defaulted_isins(portfolio)
        is_defaulted = defaulted_set.__contains__
    held = db.get_held_bonds() if held is None else held
    if downgrades is None:
        downgrades = db.get_rating_downgrades((now - timedelta(days=bond_swap.RATING_DOWNGRADE_DAYS)).isoformat())
    downgraded = {str(i).upper() for i in downgrades}
    found: list[tuple[tuple, str, int, str]] = []
    for p in portfolio:
        if not target_portfolio.is_bond(p) or target_portfolio.is_ofz(p):
            continue
        isin = (p.get("isin") or "").upper()
        if not isin or isin in held or is_defaulted(isin):
            continue
        price = p.get("live_price") or p.get("report_price")
        try:
            price = float(price) if price not in (None, "") else None
        except (TypeError, ValueError):
            price = None
        if price is not None and price < RISK_DEFAULT_PRICE:
            continue
        mk = marks_rows.get(isin) or {}
        risk = mk.get("risk") or {}
        low = mk.get("low")
        _, rating = target_portfolio._rating_state(ratings.get(p.get("isin")), now)
        cheap = price is not None and price < RISK_PRICE_BELOW
        if risk.get("code") == default_risk.CODE_DOUBLE:
            tier = 1
        elif risk.get("code") == default_risk.CODE_HIGH:
            tier = 2
        elif low and isin in downgraded:
            tier = 3
        elif rating and is_junk(rating):
            tier = 4
        elif cheap and low:
            tier = 5
        else:
            continue
        prem = risk.get("premium")
        key = (tier, -(prem if isinstance(prem, (int, float)) else float("-inf")),
               price if price is not None else 1e9, (p.get("name") or "").lower())
        found.append((key, isin, tier, RISK_TIERS[tier]))
    found.sort(key=lambda t: t[0])
    return {isin: {"tier": tier, "order": n, "why": why} for n, (_, isin, tier, why) in enumerate(found, 1)}


def _bond_marks(portfolio: list[dict[str, Any]], ratings: dict[str, dict[str, Any]],
                swap_view: dict[str, Any] | None,
                cards: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Метки облигаций в «Составе портфеля» (9.2б): «на вылет», «ниже A−» / «без рейтинга» и 3-летняя ЛДВ.
    Ошибка — без меток: сайт не должен падать."""
    rows: dict[str, dict[str, Any]] = {}
    by_account: dict[str, dict[str, Any]] = {}

    def _blank() -> dict[str, Any]:
        return {"low": None, "swap": None, "risk": None, "ldv": None, "ldv_editable": False}

    try:
        swaps_by_acc = bond_swap.portfolio_marks_by_account(swap_view)
        swaps_by_isin = bond_swap.portfolio_marks(swap_view)
        for p in portfolio:
            isin = (p.get("isin") or "").upper()
            if not isin:
                continue
            acc_id = p.get("account_id") or db.DEFAULT_ACCOUNT_ID
            low = target_portfolio.rating_mark(p, ratings.get(p.get("isin")))
            swap = swaps_by_acc.get((acc_id, isin)) if target_portfolio.is_bond(p) else None
            if swap is None and target_portfolio.is_bond(p) and not swaps_by_acc:
                swap = swaps_by_isin.get(isin)
            if low or swap:
                by_account[f"{acc_id}:{isin}"] = {
                    "low": low, "swap": swap, "risk": None, "ldv": None, "ldv_editable": False,
                }
                if isin not in rows:
                    rows[isin] = {"low": low, "swap": swap, "risk": None, "ldv": None, "ldv_editable": False}
    except Exception as exc:  # noqa: BLE001
        print(f"[bond_marks] {exc}")
        rows = {}
        by_account = {}
    try:  # метка «риск дефолта» из дневного кэша default_risk (без сети); сбой — без метки
        def_marks = default_risk.portfolio_marks(portfolio)
        for p in portfolio:
            isin = (p.get("isin") or "").upper()
            mark = def_marks.get(isin)
            if not mark:
                continue
            acc_id = p.get("account_id") or db.DEFAULT_ACCOUNT_ID
            rows.setdefault(isin, _blank())["risk"] = mark
            by_account.setdefault(f"{acc_id}:{isin}", _blank())["risk"] = mark
    except Exception as exc:  # noqa: BLE001
        print(f"[bond_marks] риск дефолта: {exc}")
    try:
        resolved_cards = db.get_bond_cards() if cards is None else cards
        ldv_marks = ldv.portfolio_marks(portfolio, cards=resolved_cards)
        for p in portfolio:
            if (p.get("account_type") or "broker") != "broker":
                continue
            isin = (p.get("isin") or "").strip().upper()
            if not isin:
                continue
            acc_id = p.get("account_id") or db.DEFAULT_ACCOUNT_ID
            mark = ldv_marks.get(isin)
            editable = bool(mark is not None or ldv.is_ldv_relevant(p))
            if mark is not None or editable:
                entry = rows.setdefault(isin, _blank())
                entry["ldv"] = mark
                entry["ldv_editable"] = editable
                acc_entry = by_account.setdefault(f"{acc_id}:{isin}", _blank())
                acc_entry["ldv"] = mark
                acc_entry["ldv_editable"] = editable
    except Exception as exc:  # noqa: BLE001
        print(f"[bond_marks] ЛДВ: {exc}")
    try:
        risk_rows = _risk_ranks(portfolio, rows, ratings)
    except Exception as exc:  # noqa: BLE001
        print(f"[bond_marks] список «Риск»: {exc}")
        risk_rows = {}
    return {
        "rows": rows,
        "by_account": by_account,
        "risk_rows": risk_rows,
        "swap_n": sum(1 for m in by_account.values() if m["swap"]),
        "low_n": sum(1 for m in by_account.values() if m["low"]),
        "risk_n": sum(1 for m in by_account.values() if m["risk"]),
    }


def _bond_sells(portfolio: list[dict[str, Any]], swap_view: dict[str, Any] | None,
                bond_marks: dict[str, Any], ratings: dict[str, dict[str, Any]],
                regime_sell: dict[str, Any] | None = None,
                equity_sells: list[dict[str, Any]] | None = None,
                ofz_sells: list[dict[str, Any]] | None = None,
                lqdt_sells: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Список бумаг к продаже: облигации «на вылет» / замены, продажи акций и избыточных ОФЗ."""
    swaps_by_id = {r["id"]: r for r in (swap_view or {}).get("swaps") or [] if r.get("id") is not None}
    by_account_marks = (bond_marks or {}).get("by_account") or {}
    marks_rows = (bond_marks or {}).get("rows") or {}
    fixed_signs = set(getattr(bond_swap, "FIXED", ("Е", "Ж", "З", "И")))
    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    acc_meta_by_isin: dict[str, tuple[str, str, str]] = {}
    acc_type_by_id: dict[str, str] = {}
    for p in portfolio:
        p_isin = (p.get("isin") or "").upper()
        p_acc_id = p.get("account_id") or db.DEFAULT_ACCOUNT_ID
        p_acc_type = p.get("account_type") or "broker"
        p_acc_label = p.get("account_label") or ("ИИС-3" if p_acc_type == "iis3" else "БС")
        acc_type_by_id[p_acc_id] = p_acc_type
        if p_isin and p_isin not in acc_meta_by_isin:
            acc_meta_by_isin[p_isin] = (p_acc_id, p_acc_type, p_acc_label)

    for p in portfolio:
        isin = (p.get("isin") or "").upper()
        acc_id = p.get("account_id") or db.DEFAULT_ACCOUNT_ID
        acc_type = p.get("account_type") or "broker"
        acc_label = p.get("account_label") or ("ИИС-3" if acc_type == "iis3" else "БС")
        if not isin or (acc_id, isin) in seen:
            continue
        mark_entry = by_account_marks.get(f"{acc_id}:{isin}")
        if mark_entry is None and not by_account_marks:
            mark_entry = marks_rows.get(isin)
        sw = (mark_entry or {}).get("swap")
        if not sw:
            continue
        seen.add((acc_id, isin))
        raw = swaps_by_id.get(sw["id"]) or {}
        if raw.get("account_id") and raw["account_id"] != acc_id:
            continue
        rate = (ratings.get(p.get("isin")) or {}).get("rating") or raw.get("rating")
        sign = sw.get("sign") or raw.get("sign") or (raw.get("details") or {}).get("sign")
        is_partial_rem = bool(sw.get("partial_remainder"))
        items.append({
            "id": None if is_partial_rem else sw["id"],
            "account_id": acc_id,
            "account_type": acc_type,
            "account_label": acc_label,
            "urgent": bool(sign in fixed_signs),
            **({"kind": "partial_protective_remainder"} if is_partial_rem else {}),
            "order": sw.get("order", 999),
            "isin": p.get("isin") or raw.get("isin") or isin,
            "name": p.get("name") or raw.get("name") or isin,
            "reason": sw.get("reason") or "",
            "quantity": sw.get("quantity") if sw.get("quantity") is not None else raw.get("quantity"),
            "price_limit": sw.get("price_limit") if sw.get("price_limit") is not None else raw.get("price_limit"),
            "replacement": None if is_partial_rem else sw.get("replacement"),
            "keep_days": None if is_partial_rem else sw.get("keep_days"),
            "cost_rub": raw.get("cost_rub"),
            "yield_pct": raw.get("yield_pct"),
            "rating": rate,
        })

    def _append_sell(src: dict[str, Any], default_kind: str, default_order: int, *,
                     include_bond_metrics: bool = False) -> None:
        r_isin = (src.get("isin") or src.get("secid") or "").upper()
        if not r_isin:
            return
        fallback_acc = acc_meta_by_isin.get(r_isin, (db.DEFAULT_ACCOUNT_ID, "broker", "БС"))
        r_acc_id = src.get("account_id") or fallback_acc[0]
        r_acc_type = src.get("account_type") or acc_type_by_id.get(r_acc_id, fallback_acc[1])
        r_acc_label = src.get("account_label") or ("ИИС-3" if r_acc_type == "iis3" else "БС")
        if (r_acc_id, r_isin) in seen:
            return
        seen.add((r_acc_id, r_isin))
        items.append({
            "id": None,
            "account_id": r_acc_id,
            "account_type": r_acc_type,
            "account_label": r_acc_label,
            "urgent": False,
            "kind": src.get("kind") or default_kind,
            "order": src.get("order", default_order),
            "isin": src.get("isin") or r_isin,
            "name": src.get("name") or src.get("secid") or r_isin,
            "reason": src.get("reason") or "",
            "quantity": src.get("quantity"),
            "price_limit": None,
            "replacement": src.get("replacement"),
            "keep_days": None,
            "cost_rub": src.get("value_rub"),
            "yield_pct": src.get("yield_pct") if include_bond_metrics else None,
            "rating": src.get("rating") if include_bond_metrics else None,
        })

    for eq in equity_sells or ():
        _append_sell(eq, "strict_equity", 55)
    for ofz in ofz_sells or ():
        _append_sell(ofz, "excess_ofz", 60, include_bond_metrics=True)
    for lq in lqdt_sells or ():
        _append_sell(lq, "bull_lqdt_switch", 51)
    if regime_sell:
        _append_sell(regime_sell, "regime_eqmx", 50)
    items.sort(key=lambda item: (item["order"], -(item.get("cost_rub") or 0.0), (item["name"] or "").lower()))
    return items


def _site_key_rate(fallback: float | None, *, refresh: bool = True) -> float | None:
    """Ключевая ставка ЦБ для плитки доходности: из ЦБ раз в сутки (кэш в agent_state), при сбое — прежний источник."""
    try:
        now = datetime.now(timezone.utc)
        cached = db.get_state("key_rate_cbr") or {}
        if cached.get("rate") and cached.get("at") and \
                timedelta(0) <= now - datetime.fromisoformat(cached["at"]) < timedelta(days=1):
            return cached["rate"]
        if not refresh:
            return cached.get("rate") or fallback
        retry_at = db.get_state("key_rate_cbr_retry_at")
        if isinstance(retry_at, str) and now.isoformat() < retry_at:
            return cached.get("rate") or fallback
        rate = get_key_rate()
        now = datetime.now(timezone.utc)
        if rate:
            db.set_state("key_rate_cbr", {"rate": rate, "at": now.isoformat()})
            return rate
        # сбой: повторить через час, а не на каждой загрузке страницы
        db.set_state("key_rate_cbr_retry_at", (now + timedelta(hours=1)).isoformat())
        return cached.get("rate") or fallback
    except Exception as exc:  # noqa: BLE001
        print(f"[app] key rate failed: {exc}")
    return fallback


CRYPTO_TARGET_PCT = 5.0


def _build_crypto_core(
    bybit_view: dict[str, Any] | None,
    broker_pie: float,
    *,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Ядро крипты (5% Вариант А) поверх 7 брокерских корзин. При устаревших или неполных данных
    оставляет ориентир без суммы пополнения и явно помечает возраст баланса Bybit и курса USD."""
    if not bybit_view or bybit_view.get("amount") is None:
        return None
    amt_usdt = float(bybit_view["amount"])
    now_dt = datetime.now(timezone.utc) if now is None else (
        now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
    )

    bybit_failed = bool(bybit_view.get("failed"))
    bybit_age_hours = bybit_view.get("age_hours")
    if "stale" in bybit_view:
        bybit_stale = bool(bybit_view["stale"])
    elif "checked_at" in bybit_view:
        raw_at = bybit_view.get("checked_at")
        try:
            dt = datetime.fromisoformat(str(raw_at)) if raw_at else None
            dt = (
                dt.astimezone(timezone.utc)
                if (dt and dt.tzinfo)
                else (dt.replace(tzinfo=timezone.utc) if dt else None)
            )
        except ValueError:
            dt = None
        bybit_age_hours = round(max(0.0, (now_dt - dt).total_seconds() / 3600.0), 1) if dt else None
        bybit_stale = bool(bybit_age_hours is None or bybit_age_hours > bybit_balance.MAX_AGE_HOURS)
    else:
        bybit_stale = False

    funding_failed = bool(bybit_view.get("funding_failed"))
    funding_stale = bool(bybit_view.get("funding_stale"))
    partial_update = bool(bybit_view.get("partial_update")) or (bybit_failed != funding_failed)

    fresh_usd = moex_client.cached_fx_rate("USD")
    stale_usd = None if (fresh_usd and fresh_usd > 0) else moex_client.stale_fx_rate("USD")
    usd_rate = fresh_usd if (fresh_usd and fresh_usd > 0) else (stale_usd if (stale_usd and stale_usd > 0) else None)
    fx_stale = bool(usd_rate is not None and not (fresh_usd and fresh_usd > 0))
    fx_source = "fresh" if (fresh_usd and fresh_usd > 0) else ("stale" if fx_stale else "missing")
    fx_note = None
    if fx_stale:
        note_fn = getattr(moex_client, "stale_fx_note", None)
        if callable(note_fn):
            try:
                fx_note = note_fn("USD")
            except Exception:  # noqa: BLE001
                fx_note = None

    incomplete_reasons: list[str] = []
    if bybit_failed:
        incomplete_reasons.append("сбой обновления Bybit")
    if bybit_stale:
        if bybit_age_hours is not None:
            incomplete_reasons.append(f"баланс Bybit устарел ({bybit_age_hours:g} ч)")
        else:
            incomplete_reasons.append("время обновления Bybit неизвестно")
    if funding_failed or funding_stale:
        incomplete_reasons.append("кошелёк Bybit не обновился")
    if usd_rate is None:
        incomplete_reasons.append("нет курса USD")
    elif fx_stale:
        incomplete_reasons.append(f"резервный курс USD ({fx_note})" if fx_note else "резервный курс USD")

    data_incomplete = bool(incomplete_reasons)
    base_meta = {
        "name": "Крипта (Bybit)",
        "amount_usdt": round(amt_usdt, 2),
        "target": CRYPTO_TARGET_PCT,
        "checked_at": bybit_view.get("checked_at"),
        "checked_label": bybit_view.get("checked_label") or "",
        "bybit_age_hours": bybit_age_hours,
        "bybit_stale": bybit_stale,
        "bybit_failed": bybit_failed,
        "funding_label": bybit_view.get("funding_label") or "",
        "funding_age_hours": bybit_view.get("funding_age_hours"),
        "funding_failed": funding_failed,
        "funding_stale": funding_stale,
        "partial_update": partial_update,
        "fx_source": fx_source,
        "fx_stale": fx_stale,
        "fx_note": fx_note,
        "fx_rate": round(float(usd_rate), 4) if usd_rate else None,
        "data_incomplete": data_incomplete,
        "is_estimate": data_incomplete,
        "incomplete_reasons": incomplete_reasons,
        "stale_note": "; ".join(incomplete_reasons) if incomplete_reasons else None,
    }
    if usd_rate and usd_rate > 0 and broker_pie > 0:
        val_rub = amt_usdt * float(usd_rate)
        total_cap = broker_pie + val_rub
        fact_pct = round(val_rub / total_cap * 100.0, 1)
        w = CRYPTO_TARGET_PCT / 100.0
        gap_rub = max(0.0, (w / (1.0 - w)) * broker_pie - val_rub)
        return {
            **base_meta,
            "value_rub": round(val_rub, 0),
            "fact": fact_pct,
            "gap_rub": None if data_incomplete else round(gap_rub, 0),
        }
    return {
        **base_meta,
        "value_rub": None,
        "fact": None,
        "gap_rub": None,
    }


def _render_index(request: Request) -> HTMLResponse:

    # Снимок живёт один синхронный рендер, сеть и запись здесь не нужны.
    with db.atomic(readonly=True):
        return _render_snapshot(request)


def _signal_snapshot(*, before_tax=False) -> signal_guard.Guard:
    with db.atomic(readonly=True):
        return _render_snapshot(None, signals_only="before_tax" if before_tax else "all")


def _render_snapshot(request: Request | None, *, signals_only=False) -> HTMLResponse | signal_guard.Guard:
    portfolio = db.get_portfolio()
    accounts = db.get_accounts()
    account_state = db.get_state("account") or {}
    short_info = shorts.overview()
    broker_acc = next((a for a in accounts if a.get("account_type") == "broker"), None)
    if accounts and (not broker_acc or account_state.get("account_id") not in (None, broker_acc["account_id"])):
        account_state = {}
    broker_report_date = (broker_acc or {}).get("report_date") or account_state.get("report_date")
    broker_cash_raw = (
        broker_acc.get("cash_rub")
        if broker_acc and broker_acc.get("cash_rub") is not None
        else account_state.get("cash_rub")
    )
    # «Купил» в подборе облигаций уже добавил бумагу в портфель — те же деньги вычитаем из остатка отчёта
    def _bought_since(rep_date: str | None, acc_id: str) -> float:
        return bond_picker.bought_since_report(rep_date, account_id=acc_id)

    broker_acc_id = (broker_acc or {}).get("account_id") or db.DEFAULT_ACCOUNT_ID
    iis3_accounts = [a for a in accounts if a.get("account_type") == "iis3"]
    has_iis3 = bool(iis3_accounts)
    unsupported_accounts = len(accounts) - len(iis3_accounts) > 1 or len(iis3_accounts) > 1
    # Неизвестный остаток нельзя считать нулём и вычитать из него покупки другого счёта.
    cash_by_account = {}
    for acc in accounts or [{"account_id": broker_acc_id}]:
        aid = acc["account_id"]
        primary = not accounts or acc == broker_acc
        raw = broker_cash_raw if primary else acc.get("cash_rub")
        day = broker_report_date if primary else acc.get("report_date")
        cash_by_account[aid] = None if raw is None else float(raw) - _bought_since(day, aid)
    cash_unknown = any(value is None for value in cash_by_account.values())
    cash = sum(v for v in cash_by_account.values() if v is not None)
    if has_iis3:
        portfolio = sorted(
            portfolio,
            key=lambda p: (0 if (p.get("account_type") or "broker") != "iis3" else 1, p.get("account_id") or ""),
        )
    summary = _portfolio_summary(portfolio, value_fn=_site_position_value)
    valuation_incomplete = bool(
        summary.get("missing_fx_values")
        or summary.get("unvalued_count")
        or not summary.get("valuation_complete", True)
    )
    bond_ratings = db.get_ratings()
    bond_cards = db.get_bond_cards()
    account = {
        "cash_rub": broker_cash_raw,
        "report_date": broker_report_date or max((a.get("report_date") for a in accounts if a.get("report_date")), default=None),
    }
    # Активный портфель без делистинга + деньги − стоимость возврата шортов.
    net_total = summary["total_value_rub"] + cash - short_info["value_rub"]
    exact_net_total = None if valuation_incomplete or cash_unknown else net_total
    if valuation_incomplete:
        if summary.get("valued_count") is not None and summary.get("total_securities") and summary["valued_count"] < summary["total_securities"]:
            valuation_warning = (
                f"Оценено {summary['valued_count']} из {summary['total_securities']} позиций "
                f"({summary.get('valuation_coverage_pct', 0):.0f}%) — точный итог и доли недоступны до переоценки."
            )
        else:
            valuation_warning = "Не все позиции оценены — точный итог и доли недоступны до переоценки."
    elif cash_unknown and (portfolio or account["report_date"]):
        valuation_warning = "Нет данных об остатке денег. Обновите отчёт ВТБ для расчёта итога."
    else:
        valuation_warning = None
    offer_conflicts = offers.offer_conflicts(portfolio)
    ideas = _load_ideas()
    # «Сократить…»: в поле «штук» — половина бумаги из портфеля (целое вниз, не меньше 1).
    # При ИИС-3 — список счетов с позицией для кнопки «Продал» (аудит 11.12 F1).
    held_by_key: dict[str, list[dict[str, Any]]] = {}
    acc_labels = {
        a["account_id"]: ("ИИС-3" if a.get("account_type") == "iis3" else "БС")
        for a in accounts
    }
    for p in portfolio:
        k = (p.get("isin") or p.get("secid") or "").upper()
        if not k:
            continue
        acc_id = p.get("account_id") or db.DEFAULT_ACCOUNT_ID
        held_by_key.setdefault(k, []).append({
            "account_id": acc_id,
            "account_type": p.get("account_type") or "broker",
            "label": acc_labels.get(acc_id) or ("ИИС-3" if (p.get("account_type") or "broker") == "iis3" else "БС"),
            "quantity": float(p.get("quantity") or 0),
        })
    for idea in ideas["alerts"]:
        key = (idea.get("isin") or idea.get("ticker_or_isin") or "").upper()
        rows = held_by_key.get(key) or []
        if rows:
            reduce = "СОКРАТ" in (idea.get("action") or "").upper()
            idea["sell_accounts"] = [
                dict(r, half_qty=max(1, int(r["quantity"] // 2)) if reduce else None)
                for r in rows
            ]
    # «Не покупал» и «не видно в портфеле» показываем неделю (вдруг ошибка), потом убираем из списка
    week_ago = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    all_trades = [t for t in db.get_trades() if not db.archived_instrument(t)]
    trade_views = [trades.view(t, summary["annual_yield_pct"]) for t in all_trades
                   if t.get("basis") not in ("declined", "not_seen") or (t.get("updated_at") or "") >= week_ago]
    calendar = _calendar_payload(refresh=False)
    pick_today = bond_picker.today_msk()
    report_age_days = _report_age_days(account.get("report_date"), pick_today)
    regime = db.get_latest_regime()
    site_key_rate = _site_key_rate(regime.get("key_rate"), refresh=False)
    target_cash = None if cash_unknown else max(0.0, cash)
    target_shorts = None if any((p.get("value_rub") or 0) <= 0 for p in short_info["positions"]) else short_info["value_rub"]
    purchase_blocked = bond_swap.site_purchase_blocker(pick_today)
    swap_view = bond_swap.reconcile_site_view(bond_swap.site_view(blocked=purchase_blocked), portfolio)
    marks = _bond_marks(portfolio, bond_ratings, swap_view, cards=bond_cards)
    ldv_marks_for_sells = {
        isin_k: row["ldv"]
        for isin_k, row in (marks.get("rows") or {}).items()
        if isinstance(row.get("ldv"), dict)
    }
    snap_pnl = target_portfolio._snapshot_pnl_map(
        portfolio, _site_position_value, db.get_state("entry_prices_snapshot"),
    )
    equity_sells = target_portfolio.strict_equity_sells(
        portfolio,
        _site_position_value,
        active_div_rally=target_portfolio._active_div_rally_map(),
        ldv_marks=ldv_marks_for_sells,
        snapshot_pnl=snap_pnl,
    )
    accounts_view: list[dict[str, Any]] = []
    accounts_info: list[dict[str, Any]] | None = None
    sell_groups: list[dict[str, Any]] = []
    buy_groups: list[dict[str, Any]] = []
    unknown_budgets = set()
    unconfirmed_cash = 0.0
    budget_warning = None
    if has_iis3:
        accounts_info = []
        forced_by_acc = target_portfolio.forced_equity_sell_proceeds_by_account(equity_sells, today=pick_today)
        ordered_accounts = sorted(
            accounts,
            key=lambda a: (0 if a.get("account_type") != "iis3" else 1, a.get("account_id") or ""),
        )
        for acc in ordered_accounts:
            acc_id = acc["account_id"]
            acc_type = acc.get("account_type") or "broker"
            sec_val = 0.0
            acc_unvalued = 0
            for p in portfolio:
                if (p.get("account_id") or db.DEFAULT_ACCOUNT_ID) == acc_id:
                    pv = _site_position_value(p)
                    sec_val += pv
                    if _is_unvalued_position(p, pv):
                        acc_unvalued += 1
            acc_cash = cash_by_account[acc_id]
            complete = acc_unvalued == 0 and acc_cash is not None
            acc_shorts = short_info["value_rub"] if acc_type == "broker" else 0.0
            acc_date = acc.get("report_date") or (broker_report_date if acc_type == "broker" else None)
            age = _report_age_days(acc_date, pick_today)
            freshness = "stale" if (age is None or age > 14) else ("warn" if age > 7 else "ok")
            short_label = "ИИС-3" if acc_type == "iis3" else "БС"
            accounts_view.append({
                "account_id": acc_id,
                "account_type": acc_type,
                "label": acc.get("label") or short_label,
                "short_label": short_label,
                "total_rub": sec_val + acc_cash - acc_shorts if complete else None,
                "exact_total_rub": sec_val + acc_cash - acc_shorts if complete else None,
                "unvalued_count": acc_unvalued,
                "valuation_complete": complete,
                "cash_rub": acc_cash,
                "report_date": acc_date,
                "date_short": _format_short_date(acc_date),
                "age_days": age,
                "freshness": freshness,
                "stale": freshness == "stale",
                "opened_at": acc.get("opened_at"),
                "lock_until": acc.get("lock_until"),
            })
            # Бюджеты ребаланса / «доступно» — та же free_money, что у dual-подбора (купоны, запас шортов, 3 000 ₽)
            acc_like = dict(acc)
            if acc_type == "broker" and acc_like.get("cash_rub") is None and account_state:
                acc_like.update({
                    k: account_state.get(k)
                    for k in ("cash_rub", "cash_rub_only", "cash_by_currency", "report_date")
                    if account_state.get(k) is not None
                })
            try:
                mon_inp = bond_picker.money_inputs(
                    pick_today, portfolio, acc_like, account_id=acc_id, account_type=acc_type,
                    allow_net=False,
                )
                mon = bond_picker.free_money(
                    acc_like, mon_inp["flows"], pick_today,
                    purchases_rub=mon_inp["purchases_rub"],
                    shorts_value_rub=mon_inp["shorts_value_rub"],
                    excluded_isins=mon_inp["excluded"],
                    account_type=acc_type,
                )
                if acc_type == "broker":
                    # После отчёта это расчётные поступления. Для перевода нужны подтверждённые рубли.
                    unconfirmed_cash = float(mon.get("redemptions_rub") or 0) + float(mon.get("coupons_net_rub") or 0)
                has_cash_field = (
                    acc_like.get("cash_rub_only") is not None or acc_like.get("cash_rub") is not None
                )
                budget_cash = (
                    (mon["free_rub"] + mon_inp["shorts_value_rub"])
                    if (has_cash_field and not mon_inp.get("unknown_purchases"))
                    else None
                )
                budget_shorts = mon_inp["shorts_value_rub"]
            except Exception:  # noqa: BLE001
                budget_cash = None
                budget_shorts = acc_shorts
            if budget_cash is None:
                unknown_budgets.add(acc_id)
            accounts_info.append({
                "account_id": acc_id,
                "account_type": acc_type,
                "label": short_label,
                "cash_rub": budget_cash,
                "short_value_rub": budget_shorts,
                "report_age_days": age,
                "forced_sell_net_rub": forced_by_acc.get(acc_id, 0.0),
            })
    effective_age_days = report_age_days
    if accounts_view:
        ages = [av["age_days"] for av in accounts_view]
        effective_age_days = None if None in ages else max(ages)
    tp_extra = {"accounts_info": accounts_info} if accounts_info is not None else {}

    iis_piggybank = None
    if has_iis3 and not valuation_incomplete:
        broker_free_cash = 0.0
        if accounts_info:
            for a_inf in accounts_info:
                if a_inf["account_type"] == "broker" and a_inf.get("cash_rub") is not None:
                    broker_free_cash += max(0.0, float(a_inf["cash_rub"]) - float(a_inf.get("short_value_rub") or 0.0))
        else:
            broker_free_cash = max(0.0, float(cash or 0.0) - float(short_info.get("value_rub") or 0.0))
        try:
            iis_piggybank = iis_signals.december_iis_piggybank(
                portfolio, _site_position_value, cash_rub=broker_free_cash,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[app] iis_signals.december_iis_piggybank: {exc}")
    piggy_rub = float(iis_piggybank["target_rub"]) if iis_piggybank else 0.0
    piggy_year = iis_piggybank.get("next_year") if iis_piggybank else None

    def _actionable_pick(row):
        return (row.get("status") == "shown" and row.get("kind") != "showcase"
                and not row.get("only_ceiling") and not row.get("is_showcase"))

    try:
        ofz_sells = [] if valuation_incomplete else target_portfolio.site_excess_long_ofz_sells(
            portfolio,
            _site_position_value,
            target_cash,
            short_value_rub=target_shorts,
            report_age_days=effective_age_days,
            cards=bond_cards,
            key_rate=site_key_rate,
            **tp_extra,
        )
    except Exception as exc:
        print(f"[app] ofz_sells: {type(exc).__name__}")
        ofz_sells = []
        budget_warning = budget_warning or "Не удалось проверить план продаж."
    ofz_sell_isins = {
        str(item.get(k) or "").strip().upper()
        for item in ofz_sells
        if (item.get("account_type") or "broker") == "broker"
        for k in ("isin", "secid")
        if str(item.get(k) or "").strip()
    }
    def sale_guard():
        check = signal_guard.Guard(portfolio)
        check.register(_bond_sells(portfolio, swap_view, marks, bond_ratings,
                                   equity_sells=equity_sells, ofz_sells=ofz_sells), -1)
        check.register(short_info["positions"], -1)
        for card in ideas["alerts"]:
            if signal_guard.direction(card) == -1 and not card.get("sale_applied"):
                check.register([card], -1)
        return check

    guard = sale_guard()
    if signals_only == "before_tax":
        return guard
    try:
        tax_panel = tax_december.panel(cards=bond_cards, excess_ofz_isins=ofz_sell_isins,
                                       buy_blocked=guard.blocked)
    except Exception as exc:  # noqa: BLE001
        print(f"[app] tax_december.panel: {exc}")
        tax_panel = None
    tax_sales = ((tax_panel or {}).get("plan") or {}).get("items") or []
    guard.register(tax_sales, -1, broker_acc_id)
    issuer_blocked = purchase_blocked

    def purchase_blocked(row, **kwargs):
        return issuer_blocked(row, **kwargs) or guard.blocked(row)

    if swap_view:
        swap_view = bond_swap.reconcile_site_view(bond_swap.site_view(blocked=purchase_blocked), portfolio)
        marks = _bond_marks(portfolio, bond_ratings, swap_view, cards=bond_cards)
        # Условная замена могла исчезнуть вместе с заблокированной парой.
        updated = sale_guard()
        updated.conflicts.update(guard.conflicts)
        updated.register(tax_sales, -1, broker_acc_id)
        guard = updated

    # 1. Сначала собираем покупки (единый подбор облигаций + фонды целевого портфеля) и группы по счетам.
    bond_pick_view = None
    if not valuation_incomplete:
        try:
            bond_pick_view = bond_swap.merged_view(swap_view=swap_view, blocked=purchase_blocked)
        except Exception as exc:
            print(f"[app] Не удалось собрать подбор: {type(exc).__name__}")
            budget_warning = "Не удалось проверить подбор."
    try:
        target_buys = [] if valuation_incomplete else target_portfolio.site_buy_suggestions(
            portfolio,
            _site_position_value,
            target_cash,
            short_value_rub=target_shorts,
            report_age_days=effective_age_days,
            iis_piggybank_rub=piggy_rub,
            piggybank_next_year=piggy_year,
            **tp_extra,
        )
    except Exception as exc:
        print(f"[app] Не удалось проверить цели покупок: {type(exc).__name__}")
        target_buys = []
        budget_warning = "Не удалось проверить план покупок."
        unknown_budgets.update(a["account_id"] for a in accounts)
        if bond_pick_view:
            bond_pick_view = dict(bond_pick_view, rows=[r for r in bond_pick_view.get("rows", [])
                                                      if not _actionable_pick(r)], funding_note=None, note=None)

    target_buys = [r for r in target_buys if not guard.blocked(r, default=broker_acc_id)]
    if bond_pick_view:
        filtered = [r for r in bond_pick_view.get("rows", []) if not _actionable_pick(r) or not guard.blocked(r)]
        if len(filtered) != len(bond_pick_view.get("rows", [])):
            bond_pick_view = dict(bond_pick_view, rows=filtered, funding_note=None, note=None)

    def _finite(val: Any) -> float | None:
        if isinstance(val, bool):
            return None
        x = _clean_float(val)
        return x if x is not None and math.isfinite(x) else None

    def _tb_cost(rows) -> float | None:
        total = 0.0
        for tb in rows:
            if str(tb.get("secid") or "").upper() in target_portfolio.MONEY_FUNDS:
                continue
            raw_need = tb.get("need_rub")
            if raw_need is None or raw_need == "":
                continue
            need = _finite(raw_need)
            if need is None or need < 0:
                return None
            total += need
        return total

    def _pick_account(row):
        return row.get("account_id") or (row.get("details") or {}).get("account_id")

    def _pick_cost(rows):
        total, seen = 0.0, set()
        for row in rows:
            if _actionable_pick(row):
                raw_cost, raw_qty = row.get("cost_rub"), row.get("quantity")
                raw_lot = (row.get("details") or {}).get("lot_size")
                if isinstance(raw_cost, bool) or isinstance(raw_qty, bool) or isinstance(raw_lot, bool):
                    return None
                cost, qty = _positive(raw_cost), _positive(raw_qty)
                lot_f = 1.0 if raw_lot is None else _finite(raw_lot)
                code = str(row.get("isin") or row.get("secid") or "").upper()
                key = (_pick_account(row), code)
                if (
                    cost is None or qty is None or qty != int(qty)
                    or lot_f is None or lot_f < 1 or lot_f != int(lot_f) or int(qty) % int(lot_f)
                    or key in seen
                ):
                    return None
                seen.add(key)
                total += cost
        return total

    known_ids = {a["account_id"] for a in accounts}
    if bond_pick_view:
        rows = bond_pick_view.get("rows") or []
        if any(_actionable_pick(r) and (not known_ids or
               (_pick_account(r) and _pick_account(r) not in known_ids)) for r in rows):
            budget_warning = "Не удалось определить счёт подбора."
            bond_pick_view = dict(bond_pick_view, funding_note=None, note=None, rows=[
                r for r in rows if not _actionable_pick(r) or _pick_account(r) in known_ids
            ])

    budget_calc = None
    single_rebal = None
    single_lqdt_cash = target_cash
    single_lqdt_shorts = target_shorts
    planned_buys_by_acc: dict[str, float] | None = None
    planned_buy_total: float | None = None
    if has_iis3 and accounts_info and not valuation_incomplete:
        values_for_tp = [_site_position_value(p) for p in portfolio]
        rev_watch = market_regime.is_reversal_watch()
        try:
            budget_calc = target_portfolio.account_rebalance_budgets(
                portfolio, values_for_tp, accounts_info, regime=target_portfolio._current_regime(),
                today=bond_picker.today_msk(), iis_piggybank_rub=piggy_rub,
                reversal_watch=rev_watch,
            )
        except Exception as exc:
            print(f"[app] Не удалось проверить бюджет счетов: {type(exc).__name__}")
            budget_calc = {"accounts": {}}
            unknown_budgets.update(a["account_id"] for a in accounts)
        bud_accounts = budget_calc.get("accounts") or {}
        fee_pct = _finite(budget_calc.get("lqdt_fee_pct") or 0.0) or 0.0
        dual_list = (bond_pick_view or {}).get("dual_summary") or []
        dual_by_acc = {d["account_id"]: d for d in dual_list if isinstance(d, dict) and d.get("account_id")}
        all_bond_rows = (bond_pick_view or {}).get("rows") or []
        primary_broker_aid = next(
            (av["account_id"] for av in accounts_view if av["account_type"] == "broker"),
            accounts_view[0]["account_id"],
        )
        has_broker_acc = any(av["account_type"] == "broker" for av in accounts_view)
        planned_buys_by_acc = {}
        for av in accounts_view:
            aid = av["account_id"]
            b_rows = [
                r for r in all_bond_rows
                if (_pick_account(r) or primary_broker_aid) == aid
            ]
            tb_rows = [
                tb for tb in target_buys
                if (tb.get("account_id") or primary_broker_aid) == aid
            ]
            d_entry = dual_by_acc.get(aid) or {}
            b_entry = bud_accounts.get(aid) or {}
            if b_entry.get("tax_unknown"):
                unknown_budgets.add(aid)
            live_avail = _finite(b_entry.get("total_avail_rub"))
            unknown = aid in unknown_budgets or live_avail is None or live_avail < 0
            avail_rub = 0.0 if unknown else float(live_avail)
            warning = "Не удалось проверить доступную сумму." if unknown else None
            # В декабрьскую копилку ИИС-3 на БС витрина не нужна.
            if (iis_piggybank or b_entry.get("iis_reserved_rub")) and av["account_type"] == "broker":
                b_rows = [r for r in b_rows if r.get("status") != "shown" or _actionable_pick(r)]
            # При наличии БС фиксированные ОФЗ (даже < 3 лет) не относятся к ИИС-3 — скрываем устаревшие кэш-строки сразу.
            if has_broker_acc and av["account_type"] == "iis3":
                b_rows = [
                    r for r in b_rows
                    if not (
                        r.get("status") == "shown"
                        and (r.get("details") or {}).get("kind") == "ofz"
                        and not (r.get("details") or {}).get("is_floater")
                    )
                ]
            min_free = bond_picker.IIS_MIN_BUY_RUB if av["account_type"] == "iis3" else bond_picker.MIN_FREE_RUB
            if avail_rub < min_free and any(_actionable_pick(r) for r in b_rows):
                warning = warning or "Свободных денег недостаточно для подбора."
                b_rows = [r for r in b_rows if not _actionable_pick(r)]
            if avail_rub < 1_000.0:
                reserve_need = (
                    (_finite((b_entry or {}).get("reserve_need_from_cash_rub") or 0.0) or 0.0)
                    + (_finite((b_entry or {}).get("piggybank_need_rub") or 0.0) or 0.0)
                )
                if reserve_need >= target_portfolio.INDEX_FUND_MIN_RUB:
                    tb_rows = [
                        tb for tb in tb_rows
                        if str(tb.get("secid") or "").upper() in target_portfolio.MONEY_FUNDS
                    ]
                else:
                    tb_rows = []
            bond_buy_sum = _pick_cost(b_rows)
            if bond_buy_sum is None:
                unknown = True
                warning = "Не удалось проверить стоимость подбора."
                bond_buy_sum = 0.0
            tb_buy_sum = _tb_cost(tb_rows)
            if tb_buy_sum is None:
                unknown = True
                warning = "Не удалось проверить стоимость подбора."
                tb_buy_sum = 0.0
            planned_total_a = round(bond_buy_sum + tb_buy_sum, 2)
            # «До цели» — ориентир, на него можно направить только остаток бюджета.
            planned_total_a = min(planned_total_a, round(avail_rub, 2))
            over_budget = (
                bond_buy_sum > round(avail_rub, 2)
                or (bond_buy_sum > 0 and round(bond_buy_sum + tb_buy_sum, 2) > round(avail_rub, 2))
            )
            if unknown or over_budget:
                warning = warning or "На весь подбор уже не хватает денег."
                b_rows = [r for r in b_rows if not _actionable_pick(r)]
                tb_rows = [] if unknown else [t for t in tb_rows if str(t.get("secid") or "").upper() in target_portfolio.MONEY_FUNDS]
                planned_total_a = 0.0
            if av["account_type"] == "iis3":
                has_shown_actionable = any(r.get("status") == "shown" and _actionable_pick(r) for r in b_rows)
                kept_rows: list[dict[str, Any]] = []
                shown_sh = 0
                for r in b_rows:
                    if r.get("status") == "shown" and not _actionable_pick(r):
                        target = (r.get("details") or {}).get("coupon_target")
                        if (has_shown_actionable and not target) or shown_sh >= bond_picker.IIS_COUPON_SHOWCASE_MAX_PICKS:
                            continue
                        shown_sh += 1
                    kept_rows.append(r)
                b_rows = sorted(kept_rows, key=lambda r: not (r.get("details") or {}).get("coupon_target"))
            planned_buys_by_acc[aid] = planned_total_a
            f_note = None
            if planned_total_a >= 1_000.0 and b_entry:
                f_note = bond_picker._dual_funding_note(av["short_label"], b_entry, planned_total_a, fee_pct)
            elif planned_total_a >= 1_000.0:
                f_note = d_entry.get("funding_note")
            buy_groups.append({
                "account_id": aid,
                "account_type": av["account_type"],
                "label": av["label"],
                "short_label": av["short_label"],
                "available_rub": None if unknown else round(avail_rub, 2),
                "budget_warning": warning,
                "funding_note": f_note,
                "bond_rows": b_rows,
                "target_buys": tb_rows,
            })
    elif not valuation_incomplete:
        bond_buy_sum = _pick_cost((bond_pick_view or {}).get("rows") or [])
        if bond_buy_sum is None:
            budget_warning = "Не удалось проверить стоимость подбора."
            unknown_budgets.add(broker_acc_id)
            bond_buy_sum = 0.0
        tb_buy_sum = _tb_cost(target_buys)
        if tb_buy_sum is None:
            budget_warning = "Не удалось проверить стоимость подбора."
            unknown_budgets.add(broker_acc_id)
            tb_buy_sum = 0.0
        planned_buy_total = round(bond_buy_sum + tb_buy_sum, 2)
        needs_money_check = bool(bond_buy_sum or target_buys)
        money_account = broker_acc
        if broker_acc_id == db.DEFAULT_ACCOUNT_ID and broker_cash_raw is not None:
            # Старые отчёты оставляют остаток в состоянии основного счёта.
            money_account = {**(broker_acc or {}), "cash_rub": broker_cash_raw, "report_date": broker_report_date}
        if needs_money_check and (not money_account or (
            money_account.get("cash_rub") is None and money_account.get("cash_rub_only") is None
        )):
            budget_warning = budget_warning or "Не удалось проверить доступную сумму."
            unknown_budgets.add(broker_acc_id)
        if needs_money_check and not budget_warning:
            try:
                today = bond_picker.today_msk()
                inp = bond_picker.money_inputs(today, portfolio, money_account, account_id=broker_acc_id, allow_net=False)
                if inp.get("unknown_purchases"):
                    budget_warning = "Не удалось проверить доступную сумму."
                    unknown_budgets.add(broker_acc_id)
                else:
                    free = bond_picker.free_money(
                        money_account, inp["flows"], today, purchases_rub=inp["purchases_rub"],
                        shorts_value_rub=inp["shorts_value_rub"], excluded_isins=inp["excluded"],
                    )["free_rub"]
                    single_lqdt_cash = free + inp["shorts_value_rub"]
                    single_lqdt_shorts = inp["shorts_value_rub"]
                    single_rebal = target_portfolio.rebalance_budget(
                        portfolio, [_site_position_value(p) for p in portfolio], single_lqdt_cash,
                        single_lqdt_shorts, regime=target_portfolio._current_regime(),
                        report_age_days=report_age_days, today=today, reversal_watch=market_regime.is_reversal_watch(),
                    )
                    if single_rebal.get("tax_unknown"):
                        raise ValueError("Неизвестен налог")
                    available = _finite(single_rebal.get("total_avail_rub"))
                    if available is None or available < 0:
                        raise ValueError("Некорректный бюджет")
                    planned_buy_total = min(planned_buy_total, round(available, 2))
                    min_free_single = bond_picker.IIS_MIN_BUY_RUB if (broker_acc or {}).get("account_type") == "iis3" else bond_picker.MIN_FREE_RUB
                    if (
                        bond_buy_sum > round(available, 2)
                        or (bond_buy_sum > 0 and round(bond_buy_sum + tb_buy_sum, 2) > round(available, 2))
                    ):
                        budget_warning = "На весь подбор уже не хватает денег."
                    elif bond_buy_sum and available < min_free_single:
                        budget_warning = "Свободных денег недостаточно для подбора."
            except Exception:
                budget_warning = "Не удалось проверить доступную сумму."
                unknown_budgets.add(broker_acc_id)
        if budget_warning:
            if bond_pick_view:
                bond_pick_view = dict(bond_pick_view, funding_note=None, note=None, rows=[
                    r for r in bond_pick_view.get("rows", []) if not _actionable_pick(r)
                ])
            if broker_acc_id in unknown_budgets:
                target_buys = []
            else:
                target_buys = [
                    tb for tb in target_buys
                    if str(tb.get("secid") or "").upper() in target_portfolio.MONEY_FUNDS
                ]
            planned_buy_total = 0.0

    if unsupported_accounts:
        bond_pick_view, buy_groups, target_buys = None, [], []
        planned_buys_by_acc, planned_buy_total = {}, 0.0
        budget_warning = "Найден лишний договор. Поддерживается один БС и один ИИС-3."

    # 2. Продажи LQDT — строго под реальные покупки того же счёта (инвариант: нет покупок → нет продажи LQDT).
    lqdt_extra = dict(tp_extra)
    if planned_buys_by_acc is not None:
        lqdt_extra["planned_buys_by_account"] = planned_buys_by_acc
        if budget_calc is not None:
            lqdt_extra["budgets_override"] = budget_calc
    elif planned_buy_total is not None:
        lqdt_extra["planned_buy_total_rub"] = planned_buy_total
    skip_lqdt = bool(valuation_incomplete or unsupported_accounts)
    if not skip_lqdt:
        if planned_buys_by_acc is not None:
            skip_lqdt = not any(v > 0 for v in planned_buys_by_acc.values())
        else:
            skip_lqdt = bool(unknown_budgets)
    lqdt_cash_arg = single_lqdt_cash if (not has_iis3 and single_rebal is not None) else target_cash
    lqdt_shorts_arg = single_lqdt_shorts if (not has_iis3 and single_rebal is not None) else target_shorts
    try:
        lqdt_sells = [] if skip_lqdt else target_portfolio.site_excess_lqdt_sells(
            portfolio,
            _site_position_value,
            lqdt_cash_arg,
            short_value_rub=lqdt_shorts_arg,
            report_age_days=effective_age_days,
            cards=bond_cards,
            key_rate=site_key_rate,
            **lqdt_extra,
        )
    except Exception as exc:
        print(f"[app] lqdt_sells: {type(exc).__name__}")
        lqdt_sells = []
        budget_warning = budget_warning or "Не удалось проверить план продаж."
    if lqdt_sells and unknown_budgets:
        lqdt_sells = [s for s in lqdt_sells if (s.get("account_id") or broker_acc_id) not in unknown_budgets]

    def _funding_shortfall(planned, cash, forced, fee, sells):
        """Сопоставляем покупки с фактической продажей LQDT на том же счёте после комиссии."""
        threshold = target_portfolio.INDEX_FUND_MIN_SELL_RUB
        if planned < threshold:
            return False
        cash, forced, fee = (_finite(v if v is not None else 0.0) for v in (cash, forced, fee))
        amounts = [_finite(row.get("value_rub")) for row in sells]
        if (cash is None or forced is None or fee is None or not 0 <= fee < 100
                or any(v is None or v < 0 for v in amounts)):
            return True
        proceeds = sum(amounts) * (1.0 - fee / 100.0)
        return planned - cash - forced - proceeds >= threshold

    if has_iis3 and buy_groups and budget_calc:
        bud_acc = budget_calc.get("accounts") or {}
        for grp in buy_groups:
            aid = grp["account_id"]
            b_entry = bud_acc.get(aid) or {}
            acc_sells = [s for s in lqdt_sells if (s.get("account_id") or broker_acc_id) == aid]
            if _funding_shortfall((planned_buys_by_acc or {}).get(aid, 0.0), b_entry.get("cash_avail_rub"),
                                  b_entry.get("forced_sell_net_rub"), budget_calc.get("lqdt_fee_pct"), acc_sells):
                grp["budget_warning"] = grp["budget_warning"] or "Продажа LQDT не покрывает план покупок."
                grp["bond_rows"] = [r for r in grp["bond_rows"] if not _actionable_pick(r)]
                grp["target_buys"] = [
                    t for t in grp["target_buys"]
                    if str(t.get("secid") or "").upper() in target_portfolio.MONEY_FUNDS
                ]
                grp["funding_note"] = None
                planned_buys_by_acc[aid] = 0.0
                lqdt_sells = [s for s in lqdt_sells if (s.get("account_id") or broker_acc_id) != aid]
    elif not has_iis3 and single_rebal and planned_buy_total and not budget_warning:
        if _funding_shortfall(planned_buy_total, single_rebal.get("cash_avail_rub"), 0.0,
                              single_rebal.get("lqdt_fee_pct"), lqdt_sells):
            budget_warning = "Продажа LQDT не покрывает план покупок."
            if bond_pick_view:
                bond_pick_view = dict(bond_pick_view, funding_note=None, note=None, rows=[
                    r for r in bond_pick_view.get("rows", []) if not _actionable_pick(r)
                ])
            target_buys = [
                tb for tb in target_buys
                if str(tb.get("secid") or "").upper() in target_portfolio.MONEY_FUNDS
            ]
            planned_buy_total = 0.0
            lqdt_sells = []
    if bond_pick_view and bond_pick_view.get("sources"):
        if has_iis3 and buy_groups:
            live_buy_keys = {
                (str(grp["account_id"]), str(r.get("isin") or "").strip().upper())
                for grp in buy_groups
                for r in grp.get("bond_rows") or []
                if _actionable_pick(r) and r.get("isin")
            }
            kept_sources = []
            for src in bond_pick_view["sources"]:
                if not live_buy_keys:
                    continue
                det = src.get("details") or {}
                s_acc = str(src.get("account_id") or det.get("account_id") or broker_acc_id)
                p_isin = str((det.get("pair") or {}).get("isin") or "").strip().upper()
                if p_isin:
                    if (s_acc, p_isin) in live_buy_keys:
                        kept_sources.append(src)
                elif any(acc == s_acc for acc, _ in live_buy_keys):
                    kept_sources.append(src)
            bond_pick_view = dict(bond_pick_view, sources=kept_sources)
        else:
            live_buy_isins = {
                str(r.get("isin") or "").strip().upper()
                for r in bond_pick_view.get("rows") or []
                if _actionable_pick(r) and r.get("isin")
            }
            if not live_buy_isins:
                bond_pick_view = dict(bond_pick_view, sources=[])
            else:
                kept_sources = [
                    src for src in bond_pick_view["sources"]
                    if not (p_isin := str(((src.get("details") or {}).get("pair") or {}).get("isin") or "").strip().upper())
                    or p_isin in live_buy_isins
                ]
                bond_pick_view = dict(bond_pick_view, sources=kept_sources)
    sell_items = _bond_sells(
        portfolio,
        swap_view,
        marks,
        bond_ratings,
        equity_sells=equity_sells,
        ofz_sells=ofz_sells,
        lqdt_sells=lqdt_sells,
    )
    if has_iis3:
        for av in accounts_view:
            grp_items = [s for s in sell_items if (s.get("account_id") or db.DEFAULT_ACCOUNT_ID) == av["account_id"]]
            if grp_items:
                sell_groups.append({
                    "account_id": av["account_id"],
                    "account_type": av["account_type"],
                    "label": av["label"],
                    "short_label": av["short_label"],
                    "items": grp_items,
                })
    price_sync = db.get_state("price_sync")
    last_quotes_at = price_sync.get("quotes_at") if isinstance(price_sync, dict) else None
    cov = price_sync.get("coverage") if isinstance(price_sync, dict) else None
    if not isinstance(cov, dict):
        cov = {}
    last_update_label = _format_local_time(last_quotes_at)
    if last_update_label and isinstance(cov.get("total"), int) and isinstance(cov.get("fresh"), int):
        if cov["total"] > 0 and cov["fresh"] < cov["total"]:
            last_update_label = f"{last_update_label} ({cov['fresh']}/{cov['total']})"
    market_bench = {
        "key_rate": site_key_rate,
        "imoex_trend": regime.get("imoex_trend"),
        "moex_index_change_pct": _get_cached_moex_index_change(max_age_seconds=900, refresh=False),
    }
    try:
        iis_limit = iis_signals.site_summary(today=pick_today)
    except Exception as exc:  # noqa: BLE001
        print(f"[app] iis_signals.site_summary: {exc}")
        iis_limit = None
    try:
        ldv_hint_marks = ldv.portfolio_marks(portfolio, cards=bond_cards)
    except Exception:  # noqa: BLE001
        ldv_hint_marks = {}
    try:
        snap_pnl_hint = target_portfolio._snapshot_pnl_map(
            portfolio, _site_position_value, db.get_state("entry_prices_snapshot"),
        )
    except Exception:  # noqa: BLE001
        snap_pnl_hint = {}
    try:
        broker_budget = ((budget_calc or {}).get("accounts") or {}).get(broker_acc_id)
        # Продажа излишка LQDT под покупки уже учтена в planned_buys_by_acc.
        # Ограничиваем и количество по каждому фонду, если их несколько.
        fund_sales = {str(r["isin"]).upper(): float(r["quantity"]) for r in lqdt_sells
                      if (r.get("account_id") or broker_acc_id) == broker_acc_id and r.get("quantity")}
        conflicts = [s for s in sell_items if (s.get("account_id") or broker_acc_id) == broker_acc_id
                     and not (s.get("kind") in ("bull_lqdt_switch", "excess_lqdt_funding")
                              and str(s.get("isin")).upper() in fund_sales)]
        conflicts.extend(((tax_panel or {}).get("plan") or {}).get("items") or [])
        for group in buy_groups:
            if group["account_id"] == broker_acc_id:
                if group.get("available_rub") is None or group.get("budget_warning"):
                    broker_budget = None
                conflicts.extend(r for r in group["bond_rows"] if _actionable_pick(r))
                conflicts.extend(group["target_buys"])
        blocked_codes = {str(r[k]).upper() for r in conflicts for k in ("isin", "secid") if r.get(k)}
        if broker_budget and unconfirmed_cash > 0:
            # Пересчитываем карманы из подтверждённых денег до удержаний.
            confirmed_accounts = [
                dict(a, cash_rub=max(0.0, float(a["cash_rub"]) - unconfirmed_cash))
                if a["account_id"] == broker_acc_id and a.get("cash_rub") is not None else a
                for a in accounts_info
            ]
            confirmed_budgets = target_portfolio.account_rebalance_budgets(
                portfolio, [_site_position_value(p) for p in portfolio], confirmed_accounts,
                regime=target_portfolio._current_regime(), today=pick_today,
                iis_piggybank_rub=piggy_rub, reversal_watch=market_regime.is_reversal_watch(),
            )
            broker_budget = (confirmed_budgets.get("accounts") or {}).get(broker_acc_id)
        schedule, meta = None, {}
        if iis_limit and not iis_limit["limit_reached"] and not signals_only:
            try:
                schedule, meta = _schedule_flows(pick_today, refresh=False)
            except Exception as exc:
                print(f"[app] Не удалось оценить будущие выплаты: {type(exc).__name__}")
        if valuation_incomplete or unknown_budgets or budget_warning:
            broker_budget = None
        iis_transfer_hint = iis_signals.transfer_hint(
            portfolio, _site_position_value, today=pick_today, schedule=schedule,
            schedule_complete=meta.get("complete", False),
            ldv_marks=ldv_hint_marks, snapshot_pnl=snap_pnl_hint, budget=broker_budget,
            planned_rub=(planned_buys_by_acc or {}).get(broker_acc_id, 0), blocked=blocked_codes, fund_sales=fund_sales,
        ) if iis_limit and not unsupported_accounts and not iis_limit["limit_reached"] else None
    except Exception as exc:  # noqa: BLE001
        print(f"[app] iis_signals.transfer_hint: {exc}")
        iis_transfer_hint = None

    guard.register(sell_items, -1)
    guard.register((iis_transfer_hint or {}).get("sell_candidates") or [], -1, broker_acc_id)
    history = (bond_pick_view or {}).get("previous_coupon_orientation")
    if has_iis3:
        for group in buy_groups:
            aid = group["account_id"]
            if history and history["account_id"] == aid and not guard.blocked(history, default=aid):
                group["previous_coupon_orientation"] = history
            group["target_buys"] = [t for t in group["target_buys"] if not guard.blocked(t, default=aid)]
            group["bond_rows"] = [r for r in group["bond_rows"] if r.get("status") != "shown"
                                  or not guard.blocked(r, default=aid)]
            guard.register(group["target_buys"], 1, aid)
            guard.register([r for r in group["bond_rows"] if _actionable_pick(r)], 1, aid)
    else:
        target_buys = [t for t in target_buys if not guard.blocked(t, default=broker_acc_id)]
        guard.register(target_buys, 1, broker_acc_id)
        guard.register([r for r in (bond_pick_view or {}).get("rows", []) if _actionable_pick(r)], 1, broker_acc_id)
    # Приоритет действующего плана над новыми рыночными входами.
    ideas["market"] = guard.cards(ideas["market"])
    for card in ideas["market"]:
        side = signal_guard.direction(card)
        if side in (1, -1) and not card.get("evaluated_at") and not card.get("sale_applied"):
            guard.register([card], side)
    if signals_only:
        return guard
    ideas["market"] = guard.cards(ideas["market"])

    bybit_view = bybit_balance.site_view()
    target_card = None if valuation_incomplete else target_portfolio.site_card(
        portfolio,
        _site_position_value,
        target_cash,
        short_value_rub=target_shorts,
        ratings=bond_ratings,
        report_age_days=effective_age_days,
        cards=bond_cards,
        key_rate=site_key_rate,
    )
    if target_card and bybit_view and bybit_view.get("amount") is not None:
        try:
            broker_pie = float(target_card.get("pie_base_rub") or 0.0)
            core = _build_crypto_core(bybit_view, broker_pie)
            if core is not None:
                target_card["crypto_core"] = core
        except Exception as exc:  # noqa: BLE001
            print(f"[app] crypto_core: {exc}")
    cur_regime = market_regime.current()
    reversal_watch_note: str | None = None
    if market_regime.is_reversal_watch():
        diff_v = (cur_regime or {}).get("diff_pct")
        diff_txt = f"{diff_v:+.1f}".replace(".", ",") if isinstance(diff_v, (int, float)) else ""
        reversal_watch_note = (
            f"Индекс у средней 50 дн. ({diff_txt}%) — признаки разворота, временная пауза на продажу LQDT (резерв 15%)."
            if diff_txt
            else "Индекс у средней 50 дн. — признаки разворота, временная пауза на продажу LQDT (резерв 15%)."
        )
    task_runs = db.get_state("task_runs") or {}
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "portfolio": portfolio,
            "quote_coverage": cov,
            "summary": summary,
            "net_total": net_total,
            "exact_net_total": exact_net_total,
            "valuation_warning": valuation_warning,
            "offer_conflicts": offer_conflicts,
            "signal_conflicts": sorted(guard.conflicts),
            "unsupported_accounts": unsupported_accounts,
            "first_universe_pending": bond_picker.waiting_for_universe(),
            "has_report": bool(portfolio or account.get("report_date") or short_info["positions"]),
            "active_pick_mutes": db.active_pick_mutes(bond_picker.today_msk().isoformat()),
            "cash_rub": None if cash_unknown else cash,
            "account_date": _format_short_date(account.get("report_date")),
            "report_age_days": report_age_days,
            # Отчёт старше двух недель (или его не было) — кнопка загрузки тихо краснеет
            "report_stale": any(av["stale"] for av in accounts_view) if has_iis3 else (report_age_days is None or report_age_days > 14),
            "has_iis3": has_iis3,
            "accounts_view": accounts_view,
            "report_hint": _report_upload_hint(accounts),
            "sell_groups": sell_groups,
            "buy_groups": buy_groups,
            "budget_warning": budget_warning,
            "iis_limit": iis_limit,
            "iis_piggybank": iis_piggybank,
            "iis_transfer_hint": iis_transfer_hint,
            "shorts": short_info,
            "short_fee_date": _format_short_date((short_info["fee_last"] or {}).get("fee_date")),
            "risk": risk.overview(
                portfolio, _site_position_value, bond_ratings,
                today=bond_picker.today_msk(),
                revoked_isins=db.get_revoked_rating_isins(),
                defaulted_isins=db.get_defaulted_isins(portfolio),
            ),
            "tax": tax_panel,
            "target_card": target_card,
            "target_buys": target_buys,
            "bond_pick": bond_pick_view,
            "bond_blocked": bond_picker.blocked_line(),
            "bond_swap": swap_view,
            "bond_sells": sell_items,
            "imoex_curve": index_curve.site_points(),
            "imoex_day_curve": index_curve.site_day_points(),
            "extra_index_curves": index_curve.site_extra_curves(),
            "bond_marks": marks,
            "benefit": benefit_book.site_view(),
            "project_journal": _project_journal(),
            "project_plan": _plan_items(),
            "agent_schedule": agent_schedule.build_schedule(scheduler, has_iis3=has_iis3),
            "ratings": bond_ratings,
            "rating_scale": ratings.SCALE,
            "tg_configured": tg_configured(),
            "health": health.status(db.get_state("last_run"), last_quotes_at, price_sync=price_sync, task_runs=task_runs),
            "task_failures": _task_failures_view(task_runs),
            "account_compare": account_compare.site_view(),
            "llm_cost": llm_usage.summary(),
            "llm_balances": llm_balances.site_view(),
            "bybit": bybit_view,
            "alerts": ideas["alerts"],
            "market_ideas": ideas["market"],
            "trades": trade_views,
            "assumed": assumed.site_view(),
            "auto_signals": trades.AUTO_SIGNALS,
            "auto_trade_ideas": {t["idea_id"] for t in all_trades if t.get("status") == "open" and t.get("basis") == "assumed"},
            "trade_summary": trades.summary(trade_views),
            "weak_password": _is_weak_password(),
            "calendar": calendar,
            "month_name": _MONTHS_RU[datetime.now(_LOCAL_TZ).month - 1],
            "market_bench": market_bench,
            "market_regime": cur_regime,
            "reversal_watch_note": reversal_watch_note,
            "last_update": last_update_label,
            "data_guard_line": _data_guard_line(),
            "next_run": _next_run_text(),
        },
    )


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    auth_resp = auth_dependency(request)
    if auth_resp:
        return auth_resp
    return _render_index(request)


@app.get("/internal/health")
def internal_health(request: Request):
    """Внутренняя проверка сайта: только loopback без прокси-заголовков; HTML и данные наружу не отдаются."""
    if not _is_local_client(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN, content="Forbidden")
    stage = "db"
    try:
        db.get_accounts()
        db.get_portfolio()
        db.get_state("last_run")
        stage = "render"
        resp = _render_index(request)
        body = bytes(getattr(resp, "body", b"") or b"")
        if getattr(resp, "status_code", 500) != 200 or not body:
            return JSONResponse({"ok": False, "stage": "render", "error": "EmptyRender"}, status_code=503)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "stage": stage, "error": type(exc).__name__}, status_code=503)
    return {"ok": True, "db": "ok", "render": "ok"}


def _data_guard_line() -> str | None:
    """Строка шапки про источники, молчащие дольше порога (data_guard); None — всё в порядке."""
    try:
        import data_guard
        return data_guard.site_line()
    except Exception:  # noqa: BLE001
        return None


@app.get("/api/calendar")
def calendar_month(request: Request, month: str | None = None):
    """Календарь выплат другого месяца: стрелки на сайте."""
    auth_resp = auth_dependency(request)
    if auth_resp:
        return auth_resp
    try:
        return JSONResponse(_calendar_payload(month), headers={"Cache-Control": "no-store"})
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        print(f"[app] calendar {month} failed: {exc}")
        raise HTTPException(status_code=502, detail="Биржа не отдала расписание выплат, попробуйте позже") from exc


def _older_report_problem(report: dict[str, Any], account: dict[str, Any]) -> str | None:
    """Не заменять датированный снимок более старым или нераспознанным."""
    new, old = (report.get("report_date") or "")[:10], (account.get("report_date") or "")[:10]
    if old and not new:
        return "Не распознана дата отчёта. Портфель не изменён."
    if new:
        try:
            end = date.fromisoformat(new)
            if report.get("period_from") and date.fromisoformat(report["period_from"][:10]) > end:
                return "Начало периода позже даты отчёта. Портфель не изменён."
        except ValueError:
            return "Некорректная дата отчёта. Портфель не изменён."
    if not new or not old or new >= old:
        return None
    fmt = lambda d: f"{d[8:10]}.{d[5:7]}.{d[:4]}"  # noqa: E731
    return (f"Этот отчёт (по {fmt(new)}) старее уже загруженного (по {fmt(old)}) — портфель не изменён. "
            "Загрузите отчёт за более поздний день.")


@app.post("/api/upload-report")
def upload_report(
    request: Request,
    file: list[UploadFile] | None = File(default=None),
    files: list[UploadFile] | None = File(default=None),
    confirm_empty: bool = Form(default=False),
    confirm_identity: bool = Form(default=False),
):
    auth_resp = auth_dependency(request)
    if auth_resp:
        return auth_resp

    if not TASK_LOCK.acquire(blocking=False):
        return JSONResponse({"ok": False, "error": "Другая задача уже выполняется"}, status_code=409)

    tmp_paths: list[Path] = []
    try:
        uploads = [u for u in (*(file or []), *(files or [])) if u is not None and (u.filename or u.file is not None)]
        if len(uploads) > 2:
            raise HTTPException(400, "Загрузите не более двух отчётов — один БС и один ИИС-3.")
        if not uploads:
            raise HTTPException(status_code=400, detail="Выберите хотя бы один файл .xlsx")

        stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
        parsed_batch: list[dict[str, Any]] = []
        seen_accounts: set[str] = set()
        seen_subaccounts: set[str] = set()
        saved_accounts = db.get_accounts()
        existing_owner_hashes = {
            str(a["owner_hash"]).strip().lower()
            for a in saved_accounts
            if a.get("owner_hash")
        }
        batch_owner_hashes: set[str] = set()
        seen_types: set[str] = set()
        previous_account_state = db.get_state("account") or {}
        empty_confirm_accounts: list[dict[str, Any]] = []

        # Сначала полностью проверяем все файлы до записи в БД
        for idx, up in enumerate(uploads):
            suffix = Path(up.filename or "report.xlsx").suffix.lower()
            if suffix != ".xlsx":
                raise HTTPException(status_code=400, detail="Ожидается файл .xlsx")
            content = up.file.read(10 * 1024 * 1024 + 1)
            if len(content) > 10 * 1024 * 1024:
                raise HTTPException(status_code=400, detail="Файл слишком большой (максимум 10 МБ)")
            file_hash = hashlib.sha256(content).hexdigest()
            tmp_path = BASE_DIR / f"upload_{stamp}_{idx}.xlsx"
            tmp_path.write_bytes(content)
            tmp_paths.append(tmp_path)
            del content

            try:
                report = parse_vtb_report(tmp_path)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            items = report.get("items", [])
            empty_report = False
            if not items or len(items) < 1:
                if not is_recognized_empty_report(report):
                    raise HTTPException(status_code=400, detail="Не удалось распознать портфель в отчёте")
                empty_report = True
            for short in report.get("shorts") or []:
                if (short.get("currency") or "RUB").upper() not in ("RUB", "RUR") or (
                    short.get("sec_type") in ("bond", "eurobond") and not (short.get("nominal") or 0) > 0
                ):
                    raise HTTPException(400, "Не удалось оценить валютный шорт или облигацию без номинала в рублях. Портфель не изменён.")
            problems = validate_items(
                items,
                report.get("total_value_rub"),
                cash_rub=report.get("cash_rub"),
                shorts=report.get("shorts"),
            )
            if problems:
                print(f"[app] отчёт отклонён: {problems}")
                raise HTTPException(
                    status_code=400,
                    detail="Отчёт прочитан с ошибками, портфель не изменён: " + "; ".join(problems)
                    + ". Возможно, ВТБ поменял формат отчёта.",
                )

            acc_type = report.get("account_type") or "broker"
            if acc_type == "iis3" and not (report.get("account_id") or "").strip():
                raise HTTPException(status_code=400, detail="Не удалось определить номер счёта ИИС-3 в отчёте")
            acc_id = (report.get("account_id") or db.DEFAULT_ACCOUNT_ID).strip()
            if "/" in acc_id:
                raise HTTPException(
                    status_code=400,
                    detail=f"Отчёт по субсчёту «{acc_id}» (автоследование) не поддерживается — "
                    "загрузите отчёт по основному счёту БС или ИИС.",
                )
            if acc_id in seen_accounts:
                raise HTTPException(status_code=400, detail=f"Нельзя загрузить два отчёта по одному счёту ({acc_id})")
            seen_accounts.add(acc_id)

            existing_acc = db.get_account(acc_id)
            if existing_acc and existing_acc["account_type"] != acc_type:
                raise HTTPException(400, "Тип счёта в отчёте изменился. Проверьте номер договора и вид отчёта.")
            if acc_type in seen_types or any(
                a["account_type"] == acc_type and a["account_id"] != acc_id
                and not (acc_type == "broker" and a["account_id"] == db.DEFAULT_ACCOUNT_ID)
                for a in saved_accounts
            ):
                raise HTTPException(400, "Поддерживается один БС и один ИИС-3. Проверьте номер договора. Портфель не изменён.")
            seen_types.add(acc_type)

            owner_hash = str(report.get("owner_hash") or "").strip().lower() or None
            if owner_hash:
                if any(h != owner_hash for h in existing_owner_hashes):
                    raise HTTPException(
                        400,
                        "Отчёт относится к другому владельцу — в одной установке нельзя смешивать счета разных клиентов. Портфель не изменён.",
                    )
                if any(h != owner_hash for h in batch_owner_hashes):
                    raise HTTPException(
                        400,
                        "Отчёты в пакете относятся к разным владельцам. Загрузите отчёты одного клиента. Портфель не изменён.",
                    )
                batch_owner_hashes.add(owner_hash)

            subaccount_id = str(report.get("subaccount_id") or "").strip().upper() or None
            if subaccount_id and "/" in subaccount_id:
                raise HTTPException(
                    400,
                    f"Отчёт по субсчёту «{subaccount_id}» (автоследование) не поддерживается — "
                    "загрузите отчёт по основному счёту БС или ИИС.",
                )
            adopt_source = (
                next(
                    (a for a in saved_accounts if a["account_id"] == db.DEFAULT_ACCOUNT_ID and a["account_type"] == "broker"),
                    None,
                )
                if (existing_acc is None and acc_type == "broker")
                else None
            )
            compare_acc = existing_acc or adopt_source
            if subaccount_id:
                existing_sub = str((compare_acc or {}).get("subaccount_id") or "").strip().upper() or None
                if existing_sub and existing_sub != subaccount_id:
                    raise HTTPException(
                        400,
                        "Сменился номер субсчёта для этого договора — проверьте выбранный счёт. Портфель не изменён.",
                    )
                if subaccount_id in seen_subaccounts:
                    raise HTTPException(
                        400,
                        "В пакете совпадает номер субсчёта у разных отчётов. Портфель не изменён.",
                    )
                if any(
                    str(a.get("subaccount_id") or "").strip().upper() == subaccount_id
                    and a["account_id"] != acc_id
                    and not (adopt_source and a["account_id"] == db.DEFAULT_ACCOUNT_ID)
                    for a in saved_accounts
                ):
                    raise HTTPException(
                        400,
                        "Этот номер субсчёта уже привязан к другому счёту. Портфель не изменён.",
                    )
                seen_subaccounts.add(subaccount_id)
            if existing_acc is not None and existing_acc.get("report_date"):
                prev_for_stale = existing_acc
            elif acc_type == "broker":
                prev_for_stale = previous_account_state
            else:
                prev_for_stale = {}
            stale = _older_report_problem(report, prev_for_stale)
            if stale:
                raise HTTPException(status_code=400, detail=stale)

            cov = report_coverage(
                items,
                report.get("total_value_rub"),
                cash_rub=report.get("cash_rub"),
                shorts=report.get("shorts"),
            )
            if empty_report and not confirm_empty:
                same_file = any(r["file_hash"] == file_hash for r in db.get_report_imports(acc_id))
                if not same_file:
                    existing_items = db.get_portfolio(account_id=acc_id, include_delisted=True)
                    if not existing_items and acc_type == "broker" and existing_acc is None:
                        existing_items = db.get_portfolio(account_id=db.DEFAULT_ACCOUNT_ID, include_delisted=True)
                    if existing_items:
                        empty_confirm_accounts.append({
                            "account_id": acc_id,
                            "account_type": acc_type,
                            "cash_rub": report.get("cash_rub"),
                            "total_value_rub": report.get("total_value_rub"),
                            "positions_count": len(existing_items),
                        })

            parsed_batch.append({
                "account_id": acc_id,
                "account_type": acc_type,
                "file_hash": file_hash,
                "report": report,
                "items": items,
                "coverage": cov,
            })

        # При объединении непроверенных договоров требуется явное подтверждение.
        incoming = {e["account_id"]: e["report"].get("owner_hash") for e in parsed_batch}
        identity_uncertain = False
        def has_account_history(aid: str) -> bool:
            with db.get_conn() as conn:
                return any(
                    conn.execute(f"SELECT 1 FROM {table} WHERE account_id=? LIMIT 1", (aid,)).fetchone()
                    for table in ("portfolio", "user_trades", "bond_picks", "account_snapshots",
                                  "monthly_cashflows", "report_imports", "bond_swap_keeps", "bond_pick_mutes")
                )
        for entry in parsed_batch:
            aid = entry["account_id"]
            if any(a["account_id"] == aid for a in saved_accounts):
                continue
            for other in saved_accounts:
                if other["account_type"] == entry["account_type"]:
                    continue
                other_hash = incoming.get(other["account_id"]) or other.get("owner_hash")
                if (not other_hash or not incoming.get(aid)) and has_account_history(other["account_id"]):
                    identity_uncertain = True
            if entry["account_type"] == "broker" and aid != db.DEFAULT_ACCOUNT_ID:
                legacy = next((a for a in saved_accounts if a["account_id"] == db.DEFAULT_ACCOUNT_ID), None)
                if legacy and not legacy.get("owner_hash"):
                    if has_account_history(db.DEFAULT_ACCOUNT_ID) or legacy.get("report_date"):
                        identity_uncertain = True
        if len(parsed_batch) > 1 and not all(incoming.values()):
            identity_uncertain = True
        if identity_uncertain and not confirm_identity:
            return JSONResponse({
                "ok": False, "confirm_identity_required": True,
                "detail": "Не удалось сверить владельца всех счетов. Загрузите оба отчёта с полем «Клиент» или подтвердите, что счета и старая история принадлежат вам.",
            }, status_code=409)

        if empty_confirm_accounts:
            acc_desc = ", ".join(
                (
                    f"{'ИИС-3' if a['account_type'] == 'iis3' else 'БС'} {a['account_id']} "
                    f"(деньги {float(a.get('cash_rub') or 0):,.0f} ₽, итог {float(a.get('total_value_rub') or 0):,.0f} ₽)"
                ).replace(",", " ")
                for a in empty_confirm_accounts
            )
            return JSONResponse(
                {
                    "ok": False,
                    "confirm_empty_required": True,
                    "detail": f"В отчёте нет длинных позиций по: {acc_desc}. Подтвердить обнуление портфеля?",
                    "accounts": empty_confirm_accounts,
                },
                status_code=409,
            )

        total_counts: dict[str, int] = {}
        total_value_rub = 0.0
        broker_shorts: list[dict[str, Any]] = []
        total_checked = 0
        uploaded_accounts: list[dict[str, Any]] = []

        with bond_picker.REPORT_SNAPSHOT_LOCK, db.atomic():
            for entry in parsed_batch:
                acc_id = entry["account_id"]
                acc_type = entry["account_type"]
                report = entry["report"]
                items = entry["items"]
                if acc_type == "broker":
                    db.adopt_default_broker_account(acc_id)
                if any(r["file_hash"] == entry["file_hash"] for r in db.get_report_imports(acc_id)):
                    # Повтор того же файла не должен снимать ручные изменения после загрузки,
                    # но незавершённую после сбоя сверку assumed.reconcile нужно повторить без повторного импорта.
                    from collections import Counter
                    counts = dict(Counter(item.get("sec_type") for item in items))
                    saved_acc = db.get_account(acc_id)
                    if saved_acc and (report.get("owner_hash") or report.get("subaccount_id")):
                        saved_acc = db.upsert_account({
                            **saved_acc,
                            "owner_hash": report.get("owner_hash") or saved_acc.get("owner_hash"),
                            "subaccount_id": report.get("subaccount_id") or saved_acc.get("subaccount_id"),
                        })
                    retry_before = None
                    try:
                        retry_before = assumed.pending_for_retry(
                            account_id=acc_id,
                            file_hash=entry["file_hash"],
                            report_date=report.get("report_date"),
                        )
                    except Exception as exc:  # noqa: BLE001
                        print(f"[app] проверка незавершённой сверки не удалась: {exc}")
                    entry.update(unchanged=True, before=retry_before, counts=counts, saved_acc=db.get_account(acc_id))
                    continue
                before = assumed.begin_upload(
                    account_id=acc_id,
                    account_type=acc_type,
                    file_hash=entry["file_hash"],
                    report_date=report.get("report_date"),
                )

                saved_acc = db.upsert_account({
                    "account_id": acc_id,
                    "account_type": acc_type,
                    "subaccount_id": report.get("subaccount_id"),
                    "owner_hash": report.get("owner_hash"),
                    "opened_at": report.get("opened_at"),
                    "cash_rub": report.get("cash_rub"),
                    "cash_rub_only": report.get("cash_rub_only"),
                    "cash_by_currency": report.get("cash_by_currency") or {},
                    "report_date": report.get("report_date"),
                    "period_from": report.get("period_from"),
                })
                counts = db.save_portfolio(items, account_id=acc_id)
                db.record_report_import(
                    acc_id,
                    report.get("report_date") or "",
                    entry["file_hash"],
                    period_from=report.get("period_from"),
                )
                if acc_type == "iis3":
                    db.record_iis_contributions_from_report(
                        acc_id,
                        (report.get("cash_movements") or {}).get("external") or [],
                    )
                if acc_type == "broker":
                    broker_shorts = report.get("shorts", [])
                    shorts.sync_report_shorts(
                        broker_shorts,
                        report_date=report.get("report_date"),
                        trades=report.get("trades"),
                        previous_report_date=previous_account_state.get("report_date"),
                    )
                    db.save_short_fees(report.get("short_fees", {}))
                    db.set_state("account", {
                        "cash_rub": report.get("cash_rub"),
                        "report_date": report.get("report_date"),
                        "cash_rub_only": report.get("cash_rub_only"),
                        "cash_by_currency": report.get("cash_by_currency") or {},
                        "account_id": acc_id,
                    })
                    # ВТБ-отчёт не содержит цен входа: снимаем устаревший ручной снимок,
                    # чтобы tax/target не читали то, что больше никто не пишет (аудит 11.12 F3).
                    db.set_state("entry_prices_snapshot", None)
                    tax_december.drop_cached_entry_losers()
                    if report.get("report_date") != previous_account_state.get("report_date") and not db.has_iis3():
                        db.set_state(VTB_REMIND_STATE_KEY, None)
                if db.has_iis3():
                    remind_state = db.get_state(VTB_REMIND_STATE_KEY)
                    if isinstance(remind_state, dict) and acc_id in remind_state:
                        remind_state.pop(acc_id, None)
                        db.set_state(VTB_REMIND_STATE_KEY, remind_state or None)

                if acc_type == "broker":
                    ldv.record_report_trades(report, items)
                entry.update(before=before, counts=counts, saved_acc=saved_acc)
            if any(not entry.get("unchanged") for entry in parsed_batch):
                db.set_state("portfolio_import_at", datetime.now(timezone.utc).isoformat())
                db.set_state("price_sync", {"coverage": {"complete": False}, "source": "import"})

        # Сверка сделок может обращаться к бирже. Не удерживать блокировку на время сети.
        for entry in parsed_batch:
            acc_id, acc_type = entry["account_id"], entry["account_type"]
            report, items = entry["report"], entry["items"]
            saved_acc, counts, before = entry["saved_acc"], entry["counts"], entry["before"]
            if not entry.get("unchanged"):
                account_compare.record(report, account_id=acc_id, account_type=acc_type)
            checked: dict[str, Any] = {}
            if before is not None:
                try:
                    checked = assumed.reconcile(before, report, account_id=acc_id)
                except Exception as exc:  # noqa: BLE001
                    print(f"[app] сверка сделок с отчётом не удалась: {exc}")

            for k, v in (counts or {}).items():
                total_counts[k] = total_counts.get(k, 0) + int(v or 0)
            total_value_rub += float(report.get("total_value_rub") or 0.0)
            total_checked += len(checked.get("events") or [])
            uploaded_accounts.append({
                "account_id": acc_id,
                "account_type": acc_type,
                "label": saved_acc.get("label"),
                "report_date": report.get("report_date"),
                "counts": counts,
                "total_value_rub": report.get("total_value_rub"),
                "coverage": entry["coverage"],
            })

        recalc_id, recalc_status = _start_report_recalc()
        return {
            "ok": True,
            "counts": total_counts,
            "unchanged": [entry["account_id"] for entry in parsed_batch if entry.get("unchanged")],
            "shorts": [f"{x['name']} ({x['quantity']:g} шт.)" for x in broker_shorts],
            "total_value_rub": total_value_rub,
            "checked": total_checked,
            "accounts": uploaded_accounts,
            "coverage": [
                {"account_id": a["account_id"], **a["coverage"]}
                for a in uploaded_accounts
            ],
            "recalc_id": recalc_id,
            "recalc_status": recalc_status,
            "recalculating": recalc_status == "running",
        }
    except db.ContributionConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    finally:
        for tmp_path in tmp_paths:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        TASK_LOCK.release()


@app.post("/api/accounts/{account_id}/opened-at")
def set_account_opened_at_endpoint(request: Request, account_id: str, payload: dict[str, Any] = Body(...)):
    """Ручное указание или обновление даты открытия счёта (актуально для ИИС-3)."""
    auth_resp = auth_dependency(request)
    if auth_resp:
        return auth_resp
    if db.get_account(account_id) is None:
        raise HTTPException(status_code=404, detail="Счёт не найден")
    raw_date = str(payload.get("opened_at") or "").strip()
    if not raw_date:
        raise HTTPException(status_code=400, detail="Укажите дату открытия счёта")
    parsed_iso: str | None = None
    for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            parsed_iso = datetime.strptime(raw_date[:10], fmt).date().isoformat()
            break
        except ValueError:
            continue
    if not parsed_iso:
        raise HTTPException(status_code=400, detail="Неверный формат даты (нужно ДД.ММ.ГГГГ или ГГГГ-ММ-ДД)")
    updated = db.set_account_opened_at(account_id, parsed_iso)
    return {"ok": True, "account": updated}


@app.post("/api/iis/contributions")
def add_iis_contribution_endpoint(request: Request, payload: dict[str, Any] = Body(...)):
    """Ручное добавление пополнения ИИС-3 (со сверкой без дублей при загрузке периодного отчёта)."""
    auth_resp = auth_dependency(request)
    if auth_resp:
        return auth_resp
    acc_id = str(payload.get("account_id") or "").strip()
    raw_date = str(payload.get("op_date") or "").strip()
    parsed_iso: str | None = None
    for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            parsed_iso = datetime.strptime(raw_date[:10], fmt).date().isoformat()
            break
        except ValueError:
            continue
    if not parsed_iso:
        raise HTTPException(status_code=400, detail="Неверный формат даты (нужно ДД.ММ.ГГГГ или ГГГГ-ММ-ДД)")
    try:
        amount = float(payload.get("amount_rub"))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Укажите корректную сумму пополнения") from exc
    comment = str(payload.get("comment") or "").strip()
    try:
        item = db.add_manual_iis_contribution(acc_id, parsed_iso, amount, comment=comment)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "contribution": item}


@app.delete("/api/iis/contributions/{contrib_id}")
def delete_iis_contribution_endpoint(request: Request, contrib_id: int):
    """Удаление ручной отметки пополнения ИИС-3 (строки из отчёта ВТБ не удаляются)."""
    auth_resp = auth_dependency(request)
    if auth_resp:
        return auth_resp
    if not db.delete_manual_iis_contribution(contrib_id):
        raise HTTPException(status_code=404, detail="Запись не найдена или загружена из отчёта ВТБ")
    return {"ok": True}


@app.post("/api/tax/wash-done")
def tax_wash_done_endpoint(request: Request, payload: dict[str, Any] = Body(...)):
    """Отметка выполнения «Продать и купить обратно» для налогового плана декабря."""
    auth_resp = auth_dependency(request)
    if auth_resp:
        return auth_resp
    key = str(payload.get("key") or "").strip()[:32]
    if not key:
        raise HTTPException(status_code=400, detail="Укажите бумагу (ISIN/SECID)")
    try:
        year = int(payload.get("year") or datetime.now(_MSK_TZ).year)
        raw_done = payload.get("done", True)
        done = (
            str(raw_done).strip().lower() not in ("false", "0", "no", "off", "")
            if isinstance(raw_done, str)
            else bool(raw_done)
        )
        name = str(payload.get("name") or "").strip()[:120]
        if done and not tax_december.is_versioned_wash_key(key):
            raise HTTPException(409, "План изменился. Обновите страницу и проверьте строку.")
        with db.atomic():
            res = tax_december.mark_wash_done(
                year, key, done=done, name=name, loss_rub=payload.get("loss_rub", 0.0),
                applied_loss_rub=payload.get("applied_loss_rub"),
            )
    except tax_december.StaleWashPlanError as exc:
        raise HTTPException(409, str(exc)) from exc
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, **res}


@app.post("/api/upload-tax-report")
def upload_tax_report(request: Request, file: UploadFile = File(...)):
    auth_resp = auth_dependency(request)
    if auth_resp:
        return auth_resp

    suffix = Path(file.filename or "tax_report.xlsx").suffix.lower()
    if suffix != ".xlsx":
        raise HTTPException(status_code=400, detail="Ожидается файл .xlsx")

    content = file.file.read(10 * 1024 * 1024 + 1)
    if len(content) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Файл слишком большой (максимум 10 МБ)")

    tmp_path = BASE_DIR / f"upload_tax_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}_{secrets.token_hex(4)}.xlsx"
    try:
        tmp_path.write_bytes(content)
        del content
        try:
            report = tax_december.import_tax_report(tmp_path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "report": report}
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def _start_report_recalc() -> tuple[str, str]:
    recalc_id = _register_upload_recalc()
    recalc_status = "running"
    try:
        threading.Thread(target=_upload_recalc_worker, args=(recalc_id,), daemon=True).start()
    except Exception as exc:  # noqa: BLE001
        recalc_status = "failed"
        _finish_upload_recalc(recalc_id, recalc_status)
        db.log_task("upload_recalc", False, f"Запуск потока: {type(exc).__name__}: {exc}")

    return recalc_id, recalc_status


@app.post("/api/recalculate-report")
def recalculate_report(request: Request):
    auth_resp = auth_dependency(request)
    if auth_resp:
        return auth_resp
    if not TASK_LOCK.acquire(blocking=False):
        raise HTTPException(409, "Сейчас идёт другое обновление. Повторите чуть позже.")
    try:
        with _UPLOAD_RECALC_LOCK:
            if _UPLOAD_RECALC_RUNNING:
                raise HTTPException(409, "Пересчёт уже запущен.")
        recalc_id, status = _start_report_recalc()
        return {"ok": status == "running", "recalc_id": recalc_id, "recalc_status": status}
    finally:
        TASK_LOCK.release()


@app.post("/api/recalculate-purchases")
def recalculate_purchases(request: Request):
    auth_resp = auth_dependency(request)
    if auth_resp:
        return auth_resp
    if not TASK_LOCK.acquire(blocking=False):
        raise HTTPException(409, "Сейчас идёт другое обновление. Повторите чуть позже.")
    try:
        with payment_schedule_scope():
            status = _bond_swap_after_upload()
        if status == "busy":
            raise HTTPException(409, "Подбор уже обновляется.")
        if status == "no_universe" and bond_picker.waiting_for_universe():
            raise HTTPException(409, "Список облигаций ещё не готов. Первый сбор в 04:15 по Екатеринбургу.")
        if status not in _PICK_AFTER_UPLOAD_OK:
            raise HTTPException(502, "Не удалось обновить подбор. Повторите позже.")
        return {"ok": True}
    finally:
        TASK_LOCK.release()


@app.get("/api/upload-status")
def upload_status(request: Request, recalc_id: str | None = None):
    """Статус фонового пересчёта портфеля и подбора после загрузки отчёта ВТБ."""
    auth_resp = auth_dependency(request)
    if auth_resp:
        return auth_resp
    task_busy, bond_swap_busy = TASK_LOCK.locked(), BOND_SWAP_LOCK.locked()
    with _UPLOAD_RECALC_LOCK:
        if recalc_id is not None:
            result = "running" if recalc_id in _UPLOAD_RECALC_RUNNING else _UPLOAD_RECALC_DONE.get(recalc_id, "unknown")
            return {"ok": True, "recalc_status": result, "recalculating": result == "running",
                    "task_busy": task_busy, "bond_swap_busy": bond_swap_busy}
        running = bool(_UPLOAD_RECALC_RUNNING)
    return {
        "ok": True,
        "recalculating": running or task_busy or bond_swap_busy,
        "task_busy": task_busy,
        "bond_swap_busy": bond_swap_busy,
    }


@app.post("/api/refresh-market")
def refresh_market(request: Request):
    auth_resp = auth_dependency(request)
    if auth_resp:
        return auth_resp

    if not TASK_LOCK.acquire(blocking=False):
        return JSONResponse({"ok": False, "error": "Другая задача уже выполняется"}, status_code=409)

    try:
        portfolio = db.get_portfolio()
        if not portfolio:
            return JSONResponse({"ok": False, "error": "Портфель пуст"}, status_code=400)
        enriched = enrich_portfolio(portfolio)
        updated = db.update_live_prices(enriched)
        _record_price_sync(enriched, source="refresh_market")
        flows = calculate_current_month_cashflows(enriched)
        saved_flows = db.save_monthly_cashflows(flows.get("flows", []), keep_isins=flows.get("failed_isins"))
        try:
            shorts.refresh()
        except Exception as exc:  # noqa: BLE001
            print(f"[app] shorts refresh failed: {exc}")
        return {
            "ok": True,
            "updated_prices": updated,
            "saved_cashflows": saved_flows,
            "cashflows": {
                "coupons": flows.get("total_coupons_rub"),
                "amort": flows.get("total_amort_rub"),
            },
        }
    finally:
        TASK_LOCK.release()


@app.post("/api/run-agent")
def run_agent(request: Request):
    auth_resp = auth_dependency(request)
    if auth_resp:
        return auth_resp

    if not TASK_LOCK.acquire(blocking=False):
        return JSONResponse({"ok": False, "error": "Другая задача уже выполняется"}, status_code=409)

    try:
        steps = {}
        try:
            health = analyze_portfolio_health()
            steps["portfolio"] = {"status": "ok", "count": len(_save_health_alerts(health))}
        except Exception as exc:  # noqa: BLE001
            print(db.scrub_secrets(f"[app] анализ портфеля: {exc}"))
            steps["portfolio"] = {"status": "error", "count": None}

        try:
            steps["market"] = {"status": "ok", "count": len(generate_market_ideas())}
        except Exception as exc:  # noqa: BLE001
            print(db.scrub_secrets(f"[app] анализ рынка: {exc}"))
            steps["market"] = {"status": "error", "count": None}

        try:
            delivered = _send_unsent_to_telegram()
        except Exception as exc:  # noqa: BLE001
            print(db.scrub_secrets(f"[app] доставка Telegram: {exc}"))
            delivered = False
        steps["telegram"] = {"status": "ok" if delivered else "error"}

        analysis_ok = sum(steps[step]["status"] == "ok" for step in ("portfolio", "market"))
        result = "error" if not analysis_ok else "ok" if analysis_ok == 2 and delivered else "partial"
        return {
            "ok": result == "ok",
            "status": result,
            "steps": steps,
            "alerts_count": steps["portfolio"]["count"],
            "ideas_count": steps["market"]["count"],
        }
    finally:
        TASK_LOCK.release()


@app.get("/api/system-graph")
def get_system_graph(request: Request):
    """Живая схема устройства и связей агента (без сетевых запросов)."""
    auth_resp = auth_dependency(request)
    if auth_resp:
        return auth_resp
    with db.atomic(readonly=True):
        payload = system_graph.build_graph(scheduler)
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@app.get("/api/dossier")
def get_dossier(request: Request, isin: str = "", secid: str = ""):
    """Локальная структурированная карточка эмитента по клику (без LLM и сетевых запросов)."""
    auth_resp = auth_dependency(request)
    if auth_resp:
        return auth_resp

    import dossier

    q_isin = (isin or "").strip().upper()
    q_secid = (secid or "").strip().upper()
    if not q_isin and not q_secid:
        raise HTTPException(status_code=400, detail="Укажите isin или secid")

    portfolio = db.get_portfolio()
    item = next(
        (
            p for p in portfolio
            if (q_isin and str(p.get("isin") or "").upper() == q_isin)
            or (q_secid and str(p.get("secid") or "").upper() == q_secid)
        ),
        None,
    )
    if item is None:
        is_bond = (
            q_isin.startswith(("RU000A", "SU"))
            or q_secid.startswith(("RU000A", "SU"))
            or db.has_bond_card(q_isin, q_secid)
        )
        item = {"isin": q_isin or None, "secid": q_secid or q_isin, "sec_type": "bond" if is_bond else "stock"}
    else:
        item = dict(item)
        # Карточка одна на выпуск. Если он есть на двух счетах, считаем эффект по общему остатку.
        if item.get("isin") and item.get("sec_type") in ("bond", "eurobond"):
            item["quantity"] = sum(float(p.get("quantity") or 0) for p in portfolio
                                   if p.get("isin") == item["isin"] and (p.get("quantity") or 0) > 0)
        if not item.get("emitter_id"):
            emitter_ids = db.get_emitter_ids()
            eid = emitter_ids.get(str(item.get("secid") or "").upper()) or emitter_ids.get(str(item.get("isin") or "").upper())
            if eid:
                item["emitter_id"] = eid
    return {"ok": True, **dossier.structured_view(item, allow_net=False)}


@app.post("/api/evaluate-ideas")
def evaluate_ideas(request: Request):
    auth_resp = auth_dependency(request)
    if auth_resp:
        return auth_resp

    if not TASK_LOCK.acquire(blocking=False):
        return JSONResponse({"ok": False, "error": "Другая задача уже выполняется"}, status_code=409)

    try:
        result = learning.run_learning_cycle()
        return {"ok": True, **result}
    finally:
        TASK_LOCK.release()


@app.delete("/api/ideas/{idea_id}")
def delete_idea(request: Request, idea_id: int):
    auth_resp = auth_dependency(request)
    if auth_resp:
        return auth_resp

    with db.get_conn() as conn:
        cur = conn.execute("UPDATE sent_ideas SET is_hidden = 1 WHERE id = ?", (idea_id,))
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Идея не найдена")
    return {"ok": True, "hidden": idea_id}


def _positive(value: Any) -> float | None:
    """Число из поля ввода: пусто, ноль и мусор — «не указано»."""
    number = _clean_float(value)
    return number if number is not None and math.isfinite(number) and number > 0 else None


@app.post("/api/ideas/{idea_id}/decision")
def idea_decision(request: Request, idea_id: int, payload: dict[str, Any] = Body(...)):
    auth_resp = auth_dependency(request)
    if auth_resp:
        return auth_resp

    decision = (payload.get("decision") or "").strip().lower()
    if decision not in ("accepted", "rejected"):
        raise HTTPException(
            status_code=400,
            detail="Поле decision должно быть 'accepted' или 'rejected'",
        )

    quantity = _positive(payload.get("quantity"))
    expected = _positive(payload.get("expected_holding"))
    if decision == "accepted" and (
        ("quantity" in payload and (quantity is None or isinstance(payload["quantity"], bool)))
        or ("expected_holding" in payload and expected is None)
    ):
        raise HTTPException(status_code=400, detail="Проверьте количество бумаг.")
    account_id = (payload.get("account_id") or "").strip() or None
    if decision == "accepted":
        idea_row = db.get_idea(idea_id)
        if idea_row and _is_actionable_idea(idea_row):
            is_legacy_ack = idea_row.get("signal_type") == "issuer_news" and payload.get("sold_confirmed") is not True
            if not is_legacy_ack and not idea_row.get("sale_applied"):
                stale_reason = _idea_stale_reason(idea_row)
                if stale_reason:
                    raise HTTPException(status_code=409, detail=stale_reason)
    try:
        result = db.record_decision(
            idea_id, decision, sold_quantity=quantity,
            sold_confirmed=payload.get("sold_confirmed") is True,
            expected_holding=expected,
            account_id=account_id,
        )
    except db.SaleConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    if result.get("already_decided"):
        return {"ok": True, **result, "trade_id": None, "trade_status": "not_applicable"}
    if result.get("need_account"):
        raise HTTPException(
            status_code=400,
            detail="Бумага есть на нескольких счетах — укажите account_id (БС или ИИС-3)",
        )

    # Принял идею «купить» или «шорт» — агент начинает вести её в «Моих сделках» (без цифр — как предположение)
    trade_id = None
    trade_warning = None
    trade_status = "not_applicable"
    try:
        if decision == "accepted" and not result.get("already_decided"):
            trade_id = trades.open_from_idea(idea_id, quantity)
            if trade_id is not None:
                trade_status = "created"
        elif decision == "rejected" and not result.get("already_decided"):
            if trades.decline_by_idea(idea_id):  # «Не покупал» на сигнале, по которому сделка открылась сама
                trade_status = "declined"
    except Exception as exc:  # noqa: BLE001
        trade_status = "failed"
        trade_warning = "Решение сохранено, но обновить «Мои сделки» не удалось. Проверьте список сделок."
        db.log_task("idea_trade", False, f"idea_id={idea_id} {type(exc).__name__}")
        print(f"[app] trade for idea {idea_id} failed: {exc}")
    try:
        idea_row = db.get_idea(idea_id)
        if idea_row:
            pit_store.log_decision(
                f"idea_{decision}",
                subject_isin=idea_row.get("isin"),
                subject_secid=idea_row.get("secid") or idea_row.get("ticker_or_isin"),
                subject_name=idea_row.get("name"),
                rule_version=str(idea_row.get("signal_type") or ""),
                agent_action=str(idea_row.get("action") or ""),
                human_action=decision,
                ref_price=idea_row.get("entry_price"),
                quantity=quantity,
                details={
                    "idea_id": idea_id,
                    "sold_confirmed": payload.get("sold_confirmed") is True,
                    "account_id": account_id,
                },
            )
    except Exception as exc:  # noqa: BLE001
        print(f"[pit_store] idea_decision skipped: {exc}")
    resp_payload: dict[str, Any] = {
        "ok": True,
        **result,
        "trade_id": trade_id,
        "trade_status": trade_status,
        "trade_warning": trade_warning,
    }
    if trade_status == "failed":
        resp_payload.update({
            "trade_retry_idea_id": idea_id,
            "trade_action": decision,
            "trade_quantity": quantity,
        })
    return resp_payload


@app.post("/api/ideas/{idea_id}/retry-trade")
def retry_idea_trade(request: Request, idea_id: int, payload: dict[str, Any] | None = Body(None)):
    """Повторная запись сделки в «Мои сделки» после сбоя (без повторного изменения портфеля)."""
    auth_resp = auth_dependency(request)
    if auth_resp:
        return auth_resp

    idea = db.get_idea(idea_id)
    if not idea:
        raise HTTPException(status_code=404, detail="Идея не найдена")
    decision = (idea.get("user_decision") or "").strip().lower()
    if decision not in ("accepted", "rejected"):
        raise HTTPException(status_code=400, detail="Решение по идее ещё не принято")

    body = payload if isinstance(payload, dict) else {}
    qty_raw = body.get("quantity")
    quantity = _positive(qty_raw)
    if "quantity" in body and qty_raw not in (None, "") and (quantity is None or isinstance(qty_raw, bool)):
        raise HTTPException(status_code=400, detail="Проверьте количество бумаг.")

    try:
        trade_id = None
        if decision == "accepted":
            trade_id = trades.open_from_idea(idea_id, quantity)
            trade_status = "created" if trade_id is not None else "not_applicable"
        else:
            declined = trades.decline_by_idea(idea_id)
            trade_status = "declined" if declined else "not_applicable"
        db.log_task("idea_trade", True, f"idea_id={idea_id} retry")
        return {"ok": True, "idea_id": idea_id, "trade_id": trade_id, "trade_status": trade_status}
    except Exception as exc:  # noqa: BLE001
        db.log_task("idea_trade", False, f"idea_id={idea_id} retry {type(exc).__name__}")
        return JSONResponse(
            {"ok": False, "trade_status": "failed", "detail": "Не удалось записать сделку. Попробуйте ещё раз."},
            status_code=500,
        )


def _user_price(value: Any) -> float | None:
    """Цена, вписанная руками: «1 234,5», «123,45 ₽». Пусто — None; не число, ноль, бесконечность — ошибка 400,
    чтобы не подменить цену пользователя биржевой."""
    if value is None or str(value).strip() == "":
        return None
    number = vtb_clean_float(str(value).replace("₽", "").replace("руб", "").strip())
    if number is None or not math.isfinite(number) or number <= 0:
        raise HTTPException(status_code=400, detail=f"Не понял цену «{value}» — впишите число, например 123,45")
    return number


@app.post("/api/trades/{trade_id}/close")
def close_trade(request: Request, trade_id: int, payload: dict[str, Any] | None = Body(None)):
    auth_resp = auth_dependency(request)
    if auth_resp:
        return auth_resp
    closed = trades.close(trade_id, _user_price((payload or {}).get("exit_price")))
    if not closed:
        raise HTTPException(status_code=404, detail="Открытая сделка не найдена")
    return {"ok": True, "result_pct": round(closed["result_pct"], 2)}


@app.post("/api/trades/{trade_id}/decline")
def trade_decline(request: Request, trade_id: int):
    """«Не покупал»: сделка была предположением агента."""
    auth_resp = auth_dependency(request)
    if auth_resp:
        return auth_resp
    if not trades.decline(trade_id):
        raise HTTPException(status_code=404, detail="Сделка-предположение не найдена")
    return {"ok": True}


@app.post("/api/trades/{trade_id}/not-sold")
def trade_not_sold(request: Request, trade_id: int):
    """«Не продавал»: выход был предположением агента — сделка снова открыта."""
    auth_resp = auth_dependency(request)
    if auth_resp:
        return auth_resp
    if not trades.not_sold(trade_id):
        raise HTTPException(status_code=404, detail="Сделка с предполагаемым выходом не найдена")
    return {"ok": True}


@app.post("/api/trades/{trade_id}/size")
def trade_size(request: Request, trade_id: int, payload: dict[str, Any] = Body(...)):
    auth_resp = auth_dependency(request)
    if auth_resp:
        return auth_resp
    quantity = _positive(payload.get("quantity"))
    if quantity is None:
        raise HTTPException(status_code=400, detail="Впишите число бумаг больше нуля")
    updated = trades.set_size(trade_id, quantity)
    if not updated:
        raise HTTPException(status_code=404, detail="Сделка не найдена")
    return {"ok": True}


@app.post("/api/trades/{trade_id}/price")
def trade_price(request: Request, trade_id: int, payload: dict[str, Any] = Body(...)):
    """Настоящая цена из ВТБ: entry_price — покупки, exit_price — продажи (у закрытой сделки)."""
    auth_resp = auth_dependency(request)
    if auth_resp:
        return auth_resp
    entry, exit_ = _user_price(payload.get("entry_price")), _user_price(payload.get("exit_price"))
    if bool(entry) == bool(exit_):
        raise HTTPException(status_code=400, detail="Укажите одну цену: покупки или продажи")
    if entry and not trades.set_entry(trade_id, entry):
        raise HTTPException(status_code=404, detail="Сделка не найдена")
    if exit_ and not trades.set_exit(trade_id, exit_):
        raise HTTPException(status_code=404, detail="Закрытая сделка не найдена")
    return {"ok": True}


@app.post("/api/shorts/{isin}/entry")
def short_entry(request: Request, isin: str, payload: dict[str, Any] = Body(...)):
    auth_resp = auth_dependency(request)
    if auth_resp:
        return auth_resp
    price = _user_price(payload.get("entry_price"))  # «290,5» с телефона — тоже цена
    if not price:
        raise HTTPException(status_code=400, detail="Укажите цену продажи")
    with db.atomic():
        if not db.set_short_entry(isin, price):
            raise HTTPException(status_code=404, detail="Шорт не найден")
        shorts.record_manual_entry(isin, price)
    return {"ok": True}


@app.post("/api/ldv/{isin}")
def set_ldv_date(request: Request, isin: str, payload: dict[str, Any] = Body(...)):
    """Задаёт или очищает дату покупки позиции для расчёта 3-летней ЛДВ."""
    auth_resp = auth_dependency(request)
    if auth_resp:
        return auth_resp
    norm_isin = isin.strip().upper()
    if not norm_isin:
        raise HTTPException(status_code=400, detail="Не указан ISIN")
    portfolio = db.get_portfolio(account_type="broker")
    item = next((p for p in portfolio if (p.get("isin") or "").strip().upper() == norm_isin), None)
    if item is None:
        raise HTTPException(status_code=404, detail="Бумага на основном брокерском счёте не найдена")
    raw_date = payload.get("buy_date")
    text = "" if raw_date is None else str(raw_date).strip()
    if not text:
        ldv.clear_date(norm_isin)
        return {"ok": True, "ldv": None}
    cards = db.get_bond_cards()
    card = target_portfolio._card_for(item, cards)
    try:
        ldv.set_manual_date(norm_isin, text, qty=item.get("quantity"), card=card)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "ldv": ldv.position_status(item, card=card)}


@app.post("/api/clear-ideas")
def clear_ideas(request: Request, source_type: str | None = None):
    auth_resp = auth_dependency(request)
    if auth_resp:
        return auth_resp

    hidden = db.hide_all_ideas(source_type)
    return {"ok": True, "cleared": True, "hidden": hidden}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app:app", host="0.0.0.0", port=8000, workers=1)


# ---------------------------------------------------------------------------
# Подбор облигаций: «Купил» (с отменой) и «Не надо»
# ---------------------------------------------------------------------------


def _bond_pick_or_404(pick_id: int, kinds: tuple[str, ...] = ("pick", "week")) -> dict[str, Any]:
    pick = db.get_bond_pick(pick_id)
    if not pick or pick.get("kind") not in kinds or (pick.get("status") == "shown" and db.archived_instrument(pick)):
        raise HTTPException(status_code=404, detail="Строка подбора не найдена")
    return pick


def _is_recalc_active() -> bool:
    with _UPLOAD_RECALC_LOCK:
        running = bool(_UPLOAD_RECALC_RUNNING)
    return running or TASK_LOCK.locked() or BOND_SWAP_LOCK.locked()


def _bond_pick_buy_block_reason(pick: dict[str, Any], details: dict[str, Any], account_id: str) -> str | None:
    """Причина запрета отметки «Купил» (пересчёт, отменённый/уже отмеченный или устаревший подбор)."""
    if _is_recalc_active():
        return "Идёт пересчёт портфеля и подбора — дождитесь завершения."
    status = pick.get("status")
    if status == "cancelled":
        return "Отменённый подбор нельзя отметить как покупку."
    if status != "shown":
        return "Уже отмечено — сначала «Отменить»"
    if pick.get("kind") == "pick":
        latest = db.get_bond_picks(kinds=("pick", "none"), account_id=account_id)
        if latest and latest[-1]["run_id"] != pick.get("run_id"):
            return "Подбор заменён новым. Используйте свежую рекомендацию."
    current_gen = db.get_account_portfolio_generation(account_id)
    pick_gen = pick.get("account_generation")
    if pick_gen is not None:
        if int(pick_gen) != int(current_gen):
            return "Подбор устарел после загрузки нового отчёта. Дождитесь нового подбора."
    else:
        uploaded = bond_picker._last_upload_stamp(account_id)
        created = str(pick.get("created_at") or "").split("#")[0]
        if uploaded and created:
            try:
                def parse_stamp(value: str) -> datetime:
                    if re.fullmatch(r"\d{20}", value):
                        return datetime.strptime(value, "%Y%m%d%H%M%S%f").replace(tzinfo=timezone.utc)
                    parsed = datetime.fromisoformat(value)
                    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
                stale_by_time = parse_stamp(uploaded) > parse_stamp(created)
            except (ValueError, TypeError):
                return "Не удалось проверить дату подбора. Дождитесь нового подбора."
            if stale_by_time:
                return "Подбор устарел после загрузки нового отчёта. Дождитесь нового подбора."
    pick_report_date = str(details.get("report_date") or "")[:10]
    acc = db.get_account(account_id)
    acc_report_date = str((acc or {}).get("report_date") or "")[:10]
    if pick_report_date and acc_report_date and acc_report_date > pick_report_date:
        return "Подбор устарел после загрузки нового отчёта. Дождитесь нового подбора."
    return None


@app.post("/api/bond-picks/{pick_id}/bought")
def bond_pick_bought(request: Request, pick_id: int, payload: dict[str, Any] = Body(...)):
    auth_resp = auth_dependency(request)
    if auth_resp:
        return auth_resp
    with bond_picker.REPORT_SNAPSHOT_LOCK, db.atomic():
        pick = _bond_pick_or_404(pick_id)
        # Без цифр — одно нажатие: штуки и цена из совета, запись-предположение (портфель подтвердит или отменит)
        typed = payload.get("quantity") not in (None, "")
        qty = _positive(payload.get("quantity")) if typed else pick.get("quantity")
        if qty is None or not math.isfinite(qty) or qty <= 0 or qty != int(qty):
            raise HTTPException(status_code=400, detail="Сколько штук купили — целое число")
        reported_price = _user_price(payload.get("price"))
        price = reported_price or pick["price_limit"]
        if price is None or not 20 <= price <= 200:
            raise HTTPException(status_code=400, detail="Цена облигации — в процентах от номинала, например 98,5")
        details = json.loads(pick.get("details") or "{}")
        account_id = pick.get("account_id") or db.get_primary_broker_account_id()
        block_reason = _bond_pick_buy_block_reason(pick, details, account_id)
        if block_reason:
            raise HTTPException(status_code=409, detail=block_reason)
        for key, value in (("basis", "manual" if typed else "assumed"), ("price_src", None),
                           ("checked_report", None), ("execution", None)):
            db.set_bond_pick_detail(pick_id, key, value)
        if not db.set_bond_pick_status(pick_id, "bought", qty, price, expect=("shown",)):
            raise HTTPException(status_code=409, detail="Уже отмечено — сначала «Отменить»")
        offer_date = details.get("horizon_date") if details.get("has_put") else None  # оферта — под offers.py с первого дня
        item = {"isin": pick["isin"], "secid": pick["secid"], "name": pick["name"], "price": price, "offer_date": offer_date}
        if details.get("kind") == "fx":
            face, rate = details.get("facevalue"), details.get("fx_rate")
            item.update(faceunit=details.get("fx_unit"), nominal=face, face_rub=face * rate if face and rate else None)
        generation = db.get_account_portfolio_generation(account_id)
        stamp = db.add_bought_bond(item, qty, account_id=account_id)
        db.set_bond_pick_detail(pick_id, "added_stamp", stamp)
        db.set_bond_pick_detail(pick_id, "added_generation", generation)
        db.set_bond_pick_detail(pick_id, "added_account", account_id)
        pit_kwargs = {
            "subject_isin": pick.get("isin"),
            "subject_secid": pick.get("secid"),
            "subject_name": pick.get("name"),
            "rule_version": "priority_v2",
            "agent_action": "pick",
            "human_action": "bought",
            "ref_price": pick.get("price_limit"),
            "exec_price": reported_price,
            "exec_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "quantity": qty,
            "details": {"pick_id": pick_id, "manual_input": typed, "account_id": pick.get("account_id")},
        }
        pit_store.enqueue_decision_outbox("bond_pick_bought", pick_id, pit_kwargs)
    try:
        pit_store.replay_decision_outbox("bond_pick_bought", pick_id)
    except Exception as exc:  # noqa: BLE001
        print(f"[pit_store] bond_pick_bought skipped: {exc}")
    return {"ok": True}


@app.post("/api/bond-picks/{pick_id}/cancel")
def bond_pick_cancel(request: Request, pick_id: int):
    auth_resp = auth_dependency(request)
    if auth_resp:
        return auth_resp
    with bond_picker.REPORT_SNAPSHOT_LOCK, db.atomic():
        pick = _bond_pick_or_404(pick_id, ("pick", "week", "showcase", "swap"))
        details = json.loads(pick.get("details") or "{}")
        if not db.set_bond_pick_status(pick_id, "shown", expect=("bought", "muted", "sold", "kept")):
            raise HTTPException(status_code=409, detail="Отменять нечего")
        portfolio_changed = False
        already_in_report = False
        if pick["status"] == "sold":
            undo = json.loads(details["undo"]) if isinstance(details.get("undo"), str) else details.get("undo")
            if not undo or (undo.get("row") or {}).get("account_id") in (None, pick.get("account_id")):
                portfolio_changed = db.unsell_portfolio_bond(undo)
            if isinstance(undo, dict):
                for undo_k, det_k in (
                    ("orig_pair", "pair"),
                    ("orig_gain_pp", "gain_pp"),
                    ("orig_net_benefit_rub", "net_benefit_rub"),
                    ("orig_line", "line"),
                ):
                    if undo_k in undo:
                        db.set_bond_pick_detail(pick_id, det_k, undo[undo_k])
            already_in_report = bool(undo and not portfolio_changed)
        elif pick["status"] == "kept":
            db.unkeep_swap_bond(pick["isin"] or "", account_id=pick.get("account_id"))
        elif pick["status"] == "bought":
            account_id = pick.get("account_id")
            generation = details.get("added_generation")
            already_in_report = bool(details.get("checked_report")) or (
                generation is not None and (details.get("added_account") != account_id
                    or generation != db.get_account_portfolio_generation(account_id))
            )
            if not already_in_report:
                portfolio_changed = db.remove_bought_bond(
                    pick["isin"], pick["bought_qty"] or 0, details.get("added_stamp"),
                    account_id=account_id, generation=generation,
                )
                if not portfolio_changed and generation is not None and details.get("added_stamp"):
                    raise HTTPException(409, "Остаток изменился. Отмена не выполнена, проверьте портфель.")
        else:
            db.unmute_bond(pick["isin"] or "", account_id=pick.get("account_id"))
        for key in ("basis", "price_src", "checked_report", "execution", "added_stamp", "added_generation", "added_account", "undo", "partial_sale", "remaining_qty"):
            db.set_bond_pick_detail(pick_id, key, None)
        pit_kwargs = {
            "subject_isin": pick.get("isin"),
            "subject_secid": pick.get("secid"),
            "subject_name": pick.get("name"),
            "agent_action": str(pick.get("status") or ""),
            "human_action": "cancelled",
            "details": {"pick_id": pick_id, "prev_status": pick.get("status")},
        }
        pit_store.enqueue_decision_outbox("bond_pick_cancelled", pick_id, pit_kwargs)
    try:
        pit_store.replay_decision_outbox("bond_pick_cancelled", pick_id)
    except Exception as exc:  # noqa: BLE001
        print(f"[pit_store] bond_pick_cancelled skipped: {exc}")
    return {"ok": True, "portfolio_changed": portfolio_changed, "already_in_report": already_in_report}


@app.post("/api/bond-picks/{pick_id}/mute")
def bond_pick_mute(request: Request, pick_id: int):
    auth_resp = auth_dependency(request)
    if auth_resp:
        return auth_resp
    with bond_picker.REPORT_SNAPSHOT_LOCK, db.atomic():
        pick = _bond_pick_or_404(pick_id, ("pick", "week", "showcase"))
        until = (bond_picker.today_msk() + timedelta(days=bond_picker.MUTE_DAYS)).isoformat()
        if not db.set_bond_pick_status(pick_id, "muted", expect=("shown",)):
            raise HTTPException(status_code=409, detail="Бумага уже отмечена — сначала «Отменить»")
        db.mute_bond(pick["isin"], until, account_id=pick.get("account_id"))
        pit_kwargs = {
            "subject_isin": pick.get("isin"),
            "subject_secid": pick.get("secid"),
            "subject_name": pick.get("name"),
            "agent_action": "pick",
            "human_action": "muted",
            "ref_price": pick.get("price_limit"),
            "details": {"pick_id": pick_id, "until": until},
        }
        pit_store.enqueue_decision_outbox("bond_pick_muted", pick_id, pit_kwargs)
    try:
        pit_store.replay_decision_outbox("bond_pick_muted", pick_id)
    except Exception as exc:  # noqa: BLE001
        print(f"[pit_store] bond_pick_muted skipped: {exc}")
    return {"ok": True, "until": until}


# ---------------------------------------------------------------------------
# «Первые на вылет» (раздел 9.2): «Продал» (с отменой) и «Оставляю»
# ---------------------------------------------------------------------------


def _swap_saved_generation(pick: dict[str, Any], details: dict[str, Any]) -> int | None:
    """Положительное поколение карточки: колонка account_generation, иначе то же поле в details.

    Ноль не сравниваем: save_bond_picks пишет его, пока отчёта ещё не было.
    """
    raws: list[Any] = [pick.get("account_generation")]
    if isinstance(details, dict):
        raws.extend(details.get(key) for key in ("account_generation", "report_generation"))
    for raw in raws:
        if raw is None or raw == "":
            continue
        try:
            gen = int(raw)
        except (TypeError, ValueError):
            continue
        if gen > 0:
            return gen
    return None


def _swap_pick_details(pick: dict[str, Any]) -> dict[str, Any]:
    raw = pick.get("details")
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


@app.post("/api/bond-picks/{pick_id}/sold")
def bond_swap_sold(request: Request, pick_id: int, payload: dict[str, Any] = Body(...)):
    auth_resp = auth_dependency(request)
    if auth_resp:
        return auth_resp
    with bond_picker.REPORT_SNAPSHOT_LOCK, db.atomic():
        if _is_recalc_active():
            raise HTTPException(status_code=409, detail="Идёт пересчёт портфеля и подбора — дождитесь завершения.")
        pick = _bond_pick_or_404(pick_id, ("swap",))
        raw_qty = payload.get("quantity")
        if isinstance(raw_qty, bool):
            raise HTTPException(status_code=400, detail="Сколько штук продали — целое число")
        typed = raw_qty not in (None, "")
        raw_planned = pick.get("quantity")
        planned_qty = None if isinstance(raw_planned, bool) else _positive(raw_planned)
        qty = _positive(raw_qty) if typed else planned_qty
        if qty is None or not math.isfinite(qty) or qty <= 0 or qty != int(qty):
            raise HTTPException(status_code=400, detail="Сколько штук продали — целое число")
        reported_price = _user_price(payload.get("price"))
        price = reported_price or pick["price_limit"]
        if price is None or not 20 <= price <= 200:
            raise HTTPException(status_code=400, detail="Цена облигации — в процентах от номинала, например 98,5")
        details = _swap_pick_details(pick)
        sign = details.get("sign")
        view_state = db.get_state(bond_swap.STATE_VIEW) or {}
        if "run_id" in view_state and pick.get("run_id") != view_state.get("run_id"):
            raise HTTPException(status_code=409, detail="Замена обновилась — обновите страницу перед отметкой продажи")
        account_id = pick.get("account_id") or db.get_primary_broker_account_id()
        saved_gen = _swap_saved_generation(pick, details)
        if saved_gen is not None:
            if saved_gen != int(db.get_account_portfolio_generation(account_id)):
                raise HTTPException(
                    status_code=409,
                    detail="Портфель обновился — пересчитайте замены перед отметкой продажи",
                )
        if pick.get("status") != "shown":
            raise HTTPException(status_code=409, detail="Уже отмечено — сначала «Отменить»")
        held_now = sum(
            q for p in db.get_portfolio(account_id=account_id)
            if (p.get("isin") or "").upper() == (pick.get("isin") or "").upper()
            and not isinstance(p.get("quantity"), bool)
            and (q := _positive(p.get("quantity"))) is not None
        )
        if not typed and sign in ("А",) + bond_swap.FIXED and held_now >= 1.0 - 1e-9:
            eff_qty = qty
            raw_held = details.get("held_qty")
            held_orig = None if isinstance(raw_held, bool) else _positive(raw_held)
            if sign == "А" and held_orig is not None and held_now < held_orig - 1e-9:
                need_left = qty - max(0.0, held_orig - held_now)
                eff_qty = min(math.floor(need_left + 1e-9), math.floor(held_now + 1e-9))
            elif held_now < qty - 1e-9:
                eff_qty = math.floor(held_now + 1e-9)
            if eff_qty < 1:
                raise HTTPException(status_code=409, detail="В портфеле этого счёта недостаточно бумаг для продажи")
            qty = float(eff_qty)
        for key, value in (("basis", "manual" if typed else "assumed"),
                           ("checked_report", None), ("execution", None)):
            db.set_bond_pick_detail(pick_id, key, value)
        if not db.set_bond_pick_status(pick_id, "sold", qty, price, expect=("shown",)):
            raise HTTPException(status_code=409, detail="Уже отмечено — сначала «Отменить»")
        partial_sale = bool(planned_qty is not None and qty < planned_qty - 1e-9)
        orig_pair = details.get("pair")
        undo = db.sell_portfolio_bond(pick["isin"] or "", qty, account_id=pick.get("account_id"))
        if undo is None:
            raise HTTPException(status_code=409, detail="В портфеле этого счёта недостаточно бумаг для продажи")
        remaining_qty = 0
        if partial_sale:
            if orig_pair is not None:
                undo["orig_pair"] = orig_pair
                db.set_bond_pick_detail(pick_id, "pair", None)
            if details.get("gain_pp") is not None:
                undo["orig_gain_pp"] = details["gain_pp"]
                db.set_bond_pick_detail(pick_id, "gain_pp", None)
            if details.get("net_benefit_rub") is not None:
                undo["orig_net_benefit_rub"] = details["net_benefit_rub"]
                db.set_bond_pick_detail(pick_id, "net_benefit_rub", None)
            if details.get("line"):
                stripped = bond_swap._strip_pair_line(details["line"])
                if stripped != details["line"]:
                    undo["orig_line"] = details["line"]
                    db.set_bond_pick_detail(pick_id, "line", stripped)
            db.set_bond_pick_detail(pick_id, "partial_sale", True)
            if sign in ("А",) + bond_swap.FIXED and planned_qty is not None:
                held_after = max(0.0, held_now - qty)
                raw_held = details.get("held_qty")
                held_orig = None if isinstance(raw_held, bool) else _positive(raw_held)
                if sign == "А" and held_orig is not None:
                    need_left = planned_qty - max(0.0, held_orig - held_after)
                else:
                    need_left = planned_qty - qty
                remaining_qty = max(0, min(math.floor(need_left + 1e-9), math.floor(held_after + 1e-9)))
                if remaining_qty >= 1:
                    db.set_bond_pick_detail(pick_id, "remaining_qty", remaining_qty)
        db.set_bond_pick_detail(pick_id, "undo", json.dumps(undo, ensure_ascii=False))
        pit_kwargs = {
            "subject_isin": pick.get("isin"),
            "subject_secid": pick.get("secid"),
            "subject_name": pick.get("name"),
            "agent_action": "swap_sell",
            "human_action": "sold",
            "ref_price": pick.get("price_limit"),
            "exec_price": reported_price,
            "exec_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "quantity": qty,
            "details": {"pick_id": pick_id, "manual_input": typed, "account_id": pick.get("account_id"),
                        "partial_sale": partial_sale,
                        **({"remaining_qty": remaining_qty} if remaining_qty >= 1 else {})},
        }
        pit_store.enqueue_decision_outbox("bond_swap_sold", pick_id, pit_kwargs)
    try:
        pit_store.replay_decision_outbox("bond_swap_sold", pick_id)
    except Exception as exc:  # noqa: BLE001
        print(f"[pit_store] bond_swap_sold skipped: {exc}")
    extra: dict[str, Any] = {}
    if partial_sale:
        extra["partial_sale"] = True
        extra["pair_cleared"] = bool(orig_pair)
        if remaining_qty >= 1:
            extra["remaining_qty"] = remaining_qty
    return {"ok": True, **extra}


@app.post("/api/bond-picks/{pick_id}/keep")
def bond_swap_keep(request: Request, pick_id: int):
    auth_resp = auth_dependency(request)
    if auth_resp:
        return auth_resp
    with bond_picker.REPORT_SNAPSHOT_LOCK, db.atomic():
        pick = _bond_pick_or_404(pick_id, ("swap",))
        details = json.loads(pick.get("details") or "{}")
        days = bond_swap.KEEP_DAYS_A if details.get("sign") == "А" else bond_swap.KEEP_DAYS
        until = (bond_picker.today_msk() + timedelta(days=days)).isoformat()
        if not db.set_bond_pick_status(pick_id, "kept", expect=("shown",)):
            raise HTTPException(status_code=409, detail="Бумага уже отмечена — сначала «Отменить»")
        db.keep_swap_bond(pick["isin"] or "", until, account_id=pick.get("account_id"))
        pit_kwargs = {
            "subject_isin": pick.get("isin"),
            "subject_secid": pick.get("secid"),
            "subject_name": pick.get("name"),
            "rule_version": f"swap_{details.get('sign', '')}",
            "agent_action": f"sell:{details.get('sign', '')}",
            "human_action": "kept",
            "ref_price": pick.get("price_limit"),
            "alt_isin": (details.get("pair") or {}).get("isin"),
            "alt_price": (details.get("pair") or {}).get("price_limit"),
            "details": {"pick_id": pick_id, "until": until, "sign": details.get("sign")},
        }
        pit_store.enqueue_decision_outbox("bond_swap_kept", pick_id, pit_kwargs)
    try:
        pit_store.replay_decision_outbox("bond_swap_kept", pick_id)
    except Exception as exc:  # noqa: BLE001
        print(f"[pit_store] bond_swap_kept skipped: {exc}")
    return {"ok": True, "until": until}
