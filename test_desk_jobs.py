"""Регрессионные тесты правок J03, J04, J05, J07, J10. Без сети, реального Telegram и реальной БД."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest

import app
import db
import health
import tg_notifier

EKB = ZoneInfo("Asia/Yekaterinburg")


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path, monkeypatch):
    db_path = tmp_path / "desk_jobs.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    db._INITIALIZED_PATHS.discard(db_path)
    db.init_db()
    monkeypatch.delenv("AUTEMN_TG_DRY", raising=False)
    monkeypatch.setattr(tg_notifier, "_log_sent", lambda text: None)
    yield


def _insert_card(
    signal: str,
    action: str,
    name: str,
    *,
    reason: str = "",
    source: str = "portfolio_alert",
    created: str = "2026-11-20 06:00:00",
    sec_type: str = "bond",
) -> int:
    with db.get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO sent_ideas "
            "(source_type, signal_type, action, name, ticker_or_isin, reason, sec_type, created_at, tg_sent) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)",
            (source, signal, action, name, name, reason, sec_type, created),
        )
        conn.commit()
        return int(cur.lastrowid)


# ---------------------------------------------------------------------------
# J03: разделение импорта, котировок, покрытия цен и статуса анализа
# ---------------------------------------------------------------------------

def test_j03_health_warns_without_last_run_even_with_fresh_portfolio_update():
    db.save_portfolio([{
        "isin": "RU000A100001",
        "name": "Облигация 1",
        "sec_type": "bond",
        "quantity": 10,
        "currency": "RUB",
        "report_price": 100.0,
        "value_rub": 10000.0,
    }])
    now = datetime(2026, 12, 14, 9, 0, tzinfo=timezone.utc)
    db.set_state("portfolio_import_at", now.isoformat())

    fresh_portfolio_ts = db.get_last_portfolio_update()
    assert fresh_portfolio_ts is not None
    res = health.status(None, fresh_portfolio_ts, now=now)
    assert res["level"] == "warn"
    assert "не запускался" in (res["text"] or "")


def test_j03_partial_quote_coverage_warns_and_separates_timestamps():
    partial = app._record_price_sync(
        [
            {"isin": "RU000A100001", "live_price": 99.5, "exchange_ok": True},
            {"isin": "RU000A100002", "live_price": None, "exchange_ok": False},
        ],
        source="scheduled",
    )
    assert partial["coverage"] == {
        "fresh": 1,
        "total": 2,
        "stale": 1,
        "missing": ["RU000A100002"],
        "exchange_failed": 1,
        "complete": False,
    }
    assert partial["quotes_at"] is not None
    assert partial["full_quotes_at"] is None

    now = datetime(2026, 12, 14, 7, 35, tzinfo=timezone.utc)
    run_iso = datetime(2026, 12, 14, 7, 31, tzinfo=timezone.utc).isoformat()
    warn_res = health.status(
        {"at": run_iso, "scheduled_at": run_iso, "errors": [], "price_coverage": partial["coverage"]},
        partial["quotes_at"],
        now=now,
    )
    assert warn_res["level"] == "warn"
    assert "1 из 2" in (warn_res["text"] or "")

    complete = app._record_price_sync(
        [
            {"isin": "RU000A100001", "live_price": 99.5, "exchange_ok": True},
            {"isin": "RU000A100002", "live_price": 101.2, "exchange_ok": True},
        ],
        source="scheduled",
    )
    assert complete["coverage"]["complete"] is True
    assert complete["full_quotes_at"] is not None
    ok_res = health.status(
        {"at": run_iso, "scheduled_at": run_iso, "errors": [], "price_coverage": complete["coverage"]},
        complete["quotes_at"],
        now=now,
    )
    assert ok_res == {"level": "good", "text": None}


def test_j03_startup_chain_runs_when_price_coverage_incomplete(monkeypatch):
    db.save_portfolio([{
        "isin": "RU000A100001",
        "name": "Облигация 1",
        "sec_type": "bond",
        "quantity": 1,
        "currency": "RUB",
        "report_price": 100.0,
        "value_rub": 1000.0,
    }])
    recent_iso = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()
    db.set_state("last_run", {"at": recent_iso, "errors": [], "price_coverage": {"fresh": 1, "total": 2, "complete": False}})
    db.set_state("price_sync", {
        "checked_at": recent_iso,
        "quotes_at": recent_iso,
        "full_quotes_at": None,
        "coverage": {"fresh": 1, "total": 2, "stale": 1, "exchange_failed": 1, "complete": False},
        "source": "scheduled",
    })

    calls: list[dict] = []

    def fake_chain(portfolio_items=None):
        calls.append(dict(getattr(app._CHAIN_RUN_CTX, "meta", None) or {}))
        return {"updated_prices": 2, "saved_cashflows": 0, "health_alerts": 0, "market_ideas": 0}

    monkeypatch.setattr(app, "_run_full_chain", fake_chain)
    app._maybe_run_startup_chain()
    assert calls == [{"source": "startup", "planned_at": None}]

    db.set_state("price_sync", {
        "checked_at": recent_iso,
        "quotes_at": recent_iso,
        "full_quotes_at": recent_iso,
        "coverage": {"fresh": 2, "total": 2, "stale": 0, "exchange_failed": 0, "complete": True},
        "source": "scheduled",
    })
    app._maybe_run_startup_chain()
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# J04: источник запуска, пропуск по занятому замку и контроль важных задач
# ---------------------------------------------------------------------------

def test_j04_startup_and_upload_recalc_do_not_hide_missed_scheduled_slot():
    app._record_chain_status(
        [],
        source="scheduled",
        planned_at="2026-12-14T12:30:00+05:00",
        started_at="2026-12-14T07:30:00+00:00",
        finished_at="2026-12-14T07:32:00+00:00",
        price_coverage={"fresh": 2, "total": 2, "stale": 0, "exchange_failed": 0, "complete": True},
        prices_at="2026-12-14T07:31:00+00:00",
    )
    first = db.get_state("last_run")
    assert first["source"] == "scheduled"
    assert first["duration_sec"] == 120.0
    assert first["scheduled_at"] == "2026-12-14T07:32:00+00:00"

    # Слот 17:30 ЕКБ (12:30 UTC) пропущен, в 18:10 ЕКБ (13:10 UTC) прошёл пересчёт после загрузки отчёта.
    app._record_chain_status(
        [],
        source="upload_recalc",
        started_at="2026-12-14T13:09:00+00:00",
        finished_at="2026-12-14T13:10:00+00:00",
        price_coverage={"fresh": 2, "total": 2, "stale": 0, "exchange_failed": 0, "complete": True},
        prices_at="2026-12-14T13:09:30+00:00",
    )
    after = db.get_state("last_run")
    assert after["source"] == "upload_recalc"
    assert after["at"] == "2026-12-14T13:10:00+00:00"
    assert after["scheduled_at"] == "2026-12-14T07:32:00+00:00"

    res = health.status(after, after["prices_at"], now=datetime(2026, 12, 14, 13, 15, tzinfo=timezone.utc))
    assert res["level"] == "warn"
    assert "пропустил" in (res["text"] or "").lower()

    runs = db.get_state("task_runs")
    assert runs["daily_agent_run"]["status"] == "ok"
    assert runs["daily_agent_run"]["duration_sec"] == 120.0
    assert runs["upload_recalc"]["status"] == "ok"
    assert runs["upload_recalc"]["duration_sec"] == 60.0


def test_j04_busy_lock_skip_persists_across_upload_recalc_and_shows_in_health():
    ref_now = datetime.now(timezone.utc)
    sched_iso = (ref_now - timedelta(seconds=10)).isoformat()
    app._record_chain_status(
        [],
        source="scheduled",
        started_at=(ref_now - timedelta(seconds=20)).isoformat(),
        finished_at=sched_iso,
    )

    assert app.TASK_LOCK.acquire(blocking=False)
    try:
        app._scheduled_job()
    finally:
        app.TASK_LOCK.release()

    skipped_state = db.get_state("last_run")
    assert skipped_state.get("skipped_at")
    assert skipped_state.get("skipped_reason")
    assert db.get_state("task_runs")["daily_agent_run"]["status"] == "skipped"
    assert any(row["task"] == "daily_agent_run" for row in db.get_task_failures(7))

    # Завершение upload_recalc после пропуска не должно затирать отметку skipped_at.
    recalc_iso = datetime.now(timezone.utc).isoformat()
    app._record_chain_status([], source="upload_recalc", started_at=recalc_iso, finished_at=recalc_iso)
    after = db.get_state("last_run")
    assert after.get("skipped_at") == skipped_state["skipped_at"]

    check_now = datetime.fromisoformat(after["skipped_at"]) + timedelta(seconds=1)
    res = health.status(after, None, now=check_now)
    assert res["level"] == "warn"
    assert "Пропущен плановый запуск" in (res["text"] or "")


def test_j04_important_task_problems_detect_missed_failed_and_stale_tasks():
    now = datetime(2026, 12, 14, 7, 35, tzinfo=timezone.utc)
    run_iso = datetime(2026, 12, 14, 7, 31, tzinfo=timezone.utc).isoformat()
    last_run = {"at": run_iso, "scheduled_at": run_iso, "errors": []}

    missed = health.status(last_run, None, now=now, task_runs={"daily_backup": {"status": "missed"}})
    assert missed["level"] == "warn" and "резервная копия" in (missed["text"] or "")

    failed = health.status(last_run, None, now=now, task_runs={"exchange_flags": {"status": "error"}})
    assert failed["level"] == "warn" and "отметки биржи" in (failed["text"] or "")

    stale = health.status(
        last_run,
        None,
        now=now,
        task_runs={"daily_ratings": {"status": "ok", "last_ok_at": (now - timedelta(hours=31)).isoformat()}},
    )
    assert stale["level"] == "warn" and "рейтинги" in (stale["text"] or "")

    quiet_skip = health.status(last_run, None, now=now, task_runs={"daily_backup": {"status": "skip"}})
    assert quiet_skip == {"level": "good", "text": None}


# ---------------------------------------------------------------------------
# J05: догоняющее восстановление после простоя и актуальность торговых карточек
# ---------------------------------------------------------------------------

def test_j05_recover_missed_jobs_before_slot_in_window_and_after_window(monkeypatch):
    backup_calls: list[int] = []
    rally_calls: list[int] = []
    monkeypatch.setattr(app, "_backup_db_job", lambda: backup_calls.append(1))
    monkeypatch.setattr(app.div_rally, "run", lambda: rally_calls.append(1))

    db.set_state("task_runs", {
        "daily_backup": {"status": "ok", "last_ok_at": datetime(2026, 12, 13, 3, 31, tzinfo=EKB).isoformat()},
        "div_rally": {"status": "ok", "last_ok_at": datetime(2026, 12, 11, 17, 6, tzinfo=EKB).isoformat()},
    })

    # 1) Перезапуск ДО слота 03:30 ЕКБ — ничего не догоняем и не помечаем пропуском.
    before = app._recover_missed_jobs(now=datetime(2026, 12, 14, 3, 0, tzinfo=EKB))
    assert before == {"ran": [], "missed": []}
    assert backup_calls == [] and rally_calls == []

    # 2) Перезапуск ПОСЛЕ слота 03:30 ЕКБ в пределах окна 20 ч — daily_backup догоняется один раз.
    in_window = app._recover_missed_jobs(now=datetime(2026, 12, 14, 6, 0, tzinfo=EKB))
    assert in_window == {"ran": ["daily_backup"], "missed": []}
    assert len(backup_calls) == 1
    runs = db.get_state("task_runs")
    assert runs["daily_backup"]["source"] == "recovery"
    assert runs["daily_backup"]["status"] == "ok"
    assert runs["daily_backup"]["last_ok_planned_at"] == datetime(2026, 12, 14, 3, 30, tzinfo=EKB).isoformat()

    again = app._recover_missed_jobs(now=datetime(2026, 12, 14, 6, 5, tzinfo=EKB))
    assert again == {"ran": [], "missed": []}
    assert len(backup_calls) == 1

    # 3) После слота 12:05 ЕКБ для div_rally (catchup=False) — фиксируется пропуск без дублей.
    after_trade = app._recover_missed_jobs(now=datetime(2026, 12, 14, 12, 20, tzinfo=EKB))
    assert after_trade == {"ran": [], "missed": ["div_rally"]}
    assert rally_calls == []
    assert db.get_state("task_runs")["div_rally"]["status"] == "missed"
    failures_first = [row for row in db.get_task_failures(7) if row["task"] == "div_rally"]
    assert len(failures_first) == 1

    app._recover_missed_jobs(now=datetime(2026, 12, 14, 12, 25, tzinfo=EKB))
    failures_second = [row for row in db.get_task_failures(7) if row["task"] == "div_rally"]
    assert len(failures_second) == 1

    # 4) Просроченное окно (>20 ч) для daily_backup — не запускается, фиксируется missed.
    db.set_state("task_runs", {
        "daily_backup": {"status": "ok", "last_ok_at": datetime(2026, 12, 13, 3, 31, tzinfo=EKB).isoformat()},
    })
    expired = app._recover_missed_jobs(now=datetime(2026, 12, 15, 0, 0, tzinfo=EKB))
    assert expired == {"ran": [], "missed": ["daily_backup"]}
    assert len(backup_calls) == 1
    assert db.get_state("task_runs")["daily_backup"]["status"] == "missed"


def test_j05_stale_same_day_trading_signal_not_sent_as_fresh_buy(monkeypatch):
    monkeypatch.setattr(app.learning, "quiet_visible_cards", lambda *a, **k: None)
    late_texts: list[str] = []
    digest_ids: list[int] = []

    monkeypatch.setattr(app, "send_telegram_text", lambda text, **kw: late_texts.append(text) or True)

    def fake_digest(ideas):
        digest_ids.extend(i["id"] for i in ideas)
        return True, list(ideas)

    monkeypatch.setattr(app, "send_telegram_digest", fake_digest)

    now_utc = datetime.now(timezone.utc)
    yesterday_str = (now_utc - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    today_str = now_utc.strftime("%Y-%m-%d %H:%M:%S")

    stale_id = _insert_card(
        "div_rally", "🟢 КУПИТЬ", "СтароеРалли",
        reason="вчерашний сигнал", source="market_idea", created=yesterday_str, sec_type="stock",
    )
    fresh_id = _insert_card(
        "div_rally", "🟢 КУПИТЬ", "СвежееРалли",
        reason="сегодняшний сигнал", source="market_idea", created=today_str, sec_type="stock",
    )

    assert app._send_unsent_to_telegram_locked(daily=False) is True
    assert digest_ids == [fresh_id]
    assert len(late_texts) == 1
    assert "не дошло вовремя" in late_texts[0]
    assert "СтароеРалли" in late_texts[0]
    assert "СвежееРалли" not in late_texts[0]
    assert db.get_idea(stale_id)["tg_sent"] != 0
    assert db.get_idea(fresh_id)["tg_sent"] == 1


# ---------------------------------------------------------------------------
# J07: структурированный итог доставки (unknown / rate_limited / transport / config)
# ---------------------------------------------------------------------------

def test_digest_and_daily_compare_cards_by_id_not_by_dict(monkeypatch):
    """Две карточки с одинаковым содержимым — разные: срочная не прячет обычную и наоборот."""
    base = {"action": "🔴 ПРОДАТЬ", "name": "X", "reason": f"{tg_notifier.DEFAULT_MARK}", "ticker_or_isin": "X",
            "signal_type": "issuer_news", "source_type": "portfolio_alert"}
    urgent = {**base, "id": 1}
    twin = {**base, "id": 2, "reason": "обычная", "signal_type": "div_rally"}
    twin2 = {k: v for k, v in twin.items() if k != "id"}   # то же содержимое, но другая карточка (без id)
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda text: True)
    ok, handled = tg_notifier.send_daily([urgent, twin, twin2])
    ids = [i.get("id") for i in handled]
    assert len(handled) == 3 and ids == [1, 2, None]


def test_digest_second_batch_header_is_continuation(monkeypatch):
    sent = []
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda text: sent.append(text) or True)
    monkeypatch.setattr(tg_notifier, "TG_MESSAGE_LIMIT", 400)
    ideas = [{"id": n, "action": "🟢 КУПИТЬ", "name": f"Бумага{n}", "reason": "x" * 150, "ticker_or_isin": f"B{n}",
              "signal_type": "div_rally"} for n in range(1, 6)]
    tg_notifier.send_telegram_digest(ideas)
    assert len(sent) >= 2
    assert sent[0].startswith("🤖 Агент: 5") and sent[1].startswith("🤖 Агент (продолжение)")   # одиночная карточка — без шапки


def test_j07_delivery_result_distinguishes_unknown_rate_limit_transport_and_config(monkeypatch):
    token = "123456:SECRET-token"
    monkeypatch.setattr(tg_notifier, "TG_BOT_TOKEN", token)
    monkeypatch.setattr(tg_notifier, "TG_CHAT_ID", "42")

    req = httpx.Request("POST", f"https://api.telegram.org/bot{token}/sendMessage")
    outcomes = iter([
        httpx.ReadTimeout(f"timeout {req.url}", request=req),
        httpx.Response(429, headers={"Retry-After": "45"}, request=req),
        httpx.Response(401, request=req),
        httpx.ConnectError("connection refused", request=req),
    ])

    class _Client:
        def __init__(self, *a, **k): ...
        def __enter__(self): return self
        def __exit__(self, *a): return False

        def post(self, url, json=None):
            nxt = next(outcomes)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt

    monkeypatch.setattr(tg_notifier.httpx, "Client", _Client)

    res_unknown = tg_notifier.send_telegram_result("таймаут", event_id="ev-unknown", ttl_seconds=300)
    assert res_unknown["event_id"] == "ev-unknown"
    assert res_unknown["status"] == "unknown"
    assert res_unknown["ok"] is False
    assert res_unknown["uncertain"] is True
    assert res_unknown["retryable"] is False
    assert res_unknown["next_retry_at"] is None
    assert res_unknown["expires_at"] is not None
    assert "SECRET" not in (res_unknown["detail"] or "")
    assert tg_notifier.send_telegram_result("таймаут", event_id="ev-unknown") == res_unknown

    res_429 = tg_notifier.send_telegram_result("лимит", event_id="ev-429")
    assert res_429["status"] == "rate_limited"
    assert res_429["ok"] is False
    assert res_429["uncertain"] is False
    assert res_429["retryable"] is True
    assert res_429["http_status"] == 429
    assert res_429["next_retry_at"] is not None
    assert tg_notifier.send_telegram_result("лимит", event_id="ev-429") == res_429

    res_401 = tg_notifier.send_telegram_result("ключ", event_id="ev-401")
    assert res_401["status"] == "config_error"
    assert res_401["uncertain"] is False
    assert res_401["retryable"] is False
    assert res_401["http_status"] == 401
    assert res_401["next_retry_at"] is None

    res_net = tg_notifier.send_telegram_result("сеть", event_id="ev-net")
    assert res_net["status"] == "transport_error"
    assert res_net["uncertain"] is False
    assert res_net["retryable"] is True
    assert res_net["next_retry_at"] is not None

    monkeypatch.setattr(tg_notifier, "TG_BOT_TOKEN", "")
    res_unconf = tg_notifier.send_telegram_result("без ключей", event_id="ev-unconf")
    assert res_unconf["status"] == "not_configured"
    assert res_unconf["ok"] is False

    log = tg_notifier.delivery_log()
    assert [row["status"] for row in log] == [
        "unknown", "rate_limited", "config_error", "transport_error", "not_configured",
    ]
    assert all("SECRET" not in (row.get("detail") or "") for row in log)


# ---------------------------------------------------------------------------
# J10: срок жизни очереди при выключенной сводке дня и безопасная реактивация
# ---------------------------------------------------------------------------

def test_j10_stale_queue_pruned_before_reactivation_without_sending(monkeypatch):
    ref_now = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)
    old_at = (ref_now - timedelta(hours=72)).isoformat(timespec="seconds")
    fresh_at = (ref_now - timedelta(hours=12)).isoformat(timespec="seconds")

    # 1) Накопление до выключения, затем выключение сводки.
    db.set_state(tg_notifier.QUEUE_KEY, [{"at": old_at, "text": "старое событие до паузы"}])
    monkeypatch.setattr(tg_notifier, "DAILY_DIGEST_ENABLED", False)
    assert tg_notifier.queue_text("во время выключенной сводки") is False
    assert len(db.get_state(tg_notifier.QUEUE_KEY)) == 1

    # 2) Обратное включение: просроченная очередь чистится и НЕ уходит в Telegram.
    monkeypatch.setattr(tg_notifier, "DAILY_DIGEST_ENABLED", True)
    sent: list[str] = []
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda text, **kw: sent.append(text) or True)

    ok, cards = tg_notifier.send_daily([], now=ref_now)
    assert (ok, cards) == (True, [])
    assert sent == []
    assert db.get_state(tg_notifier.QUEUE_KEY) == []
    assert any(row["status"] == "expired" for row in tg_notifier.delivery_log())

    # 3) Смесь старого и свежего: уходит только свежее, просроченное отсеивается.
    db.set_state(tg_notifier.QUEUE_KEY, [
        {"at": old_at, "text": "просроченное"},
        {"at": fresh_at, "text": "актуальное"},
    ])
    ok2, _ = tg_notifier.send_daily([], now=ref_now)
    assert ok2 is True
    assert len(sent) == 1
    assert "актуальное" in sent[0]
    assert "просроченное" not in sent[0]
    assert db.get_state(tg_notifier.QUEUE_KEY) == []


def test_j03_closed_listing_distinct_from_failed_quote(monkeypatch):
    from fastapi.testclient import TestClient
    import moex_client as moex

    ended, trading, missing = "RU000A100001", "RU000A100002", "RU000A100003"
    rows = [dict(isin=code, name=code, sec_type="bond", quantity=1, nominal=1000,
                 currency="RUB", report_price=2.35) for code in (ended, trading, missing)]
    lookups = []

    def boards(url, **kwargs):
        code = url.split("/")[-1].split(".")[0]
        lookups.append(code)
        return {"boards": {"columns": ["secid", "market", "is_primary", "is_traded", "listed_till"],
                           "data": [[code, "bonds", 1, int(code == missing), "2025-12-02"]]}}

    monkeypatch.setattr(moex, "_get_json", boards)
    monkeypatch.setattr(moex, "get_market_data", lambda q, **k: {"live_price": 99} if q == trading else None)
    enriched = moex.enrich_portfolio(rows + rows[:1])
    assert lookups == [ended, missing]
    assert moex.position_value(enriched[0]) == pytest.approx(23.50)
    cov = app._quote_coverage(enriched)
    assert cov["fresh"] == 1 and cov["total"] == 2 and cov["missing"] == [missing]
    assert cov["ended"] == {ended: "2025-12-02"}
    assert cov["exchange_failed"] == 1 and not cov["complete"]
    now = datetime.now(timezone.utc)
    last = {"at": (now - timedelta(seconds=2)).isoformat(), "price_coverage": cov}
    assert missing in health.status(last, None, now=now)["text"]
    sync = app._record_price_sync(enriched[:2], source="refresh_market")
    assert sync["coverage"]["total"] == 1 and sync["coverage"]["complete"]
    assert health.status(last, None, now=now, price_sync=sync)["level"] == "good"
    assert health.status(dict(last, errors=["ошибка"]), None, now=now, price_sync=sync)["level"] == "warn"
    db.save_portfolio(rows[:2])
    monkeypatch.setattr(app, "auth_dependency", lambda request: None)
    client = TestClient(app.app)
    for view in ("classic", "desk"):
        assert "Торги завершены · оценка из отчёта" in client.get("/?view=" + view).text


@pytest.mark.parametrize("other", [
    ["RU000A100001", "bonds", 0, 1, "2024-01-01"],
    ["RU000A100001", "bonds", 0, 0, None],
    ["RU000A100001", "bonds", 0, 0, "2026-12-15"],
    ["RU000A100001", "bonds", 0, 0, "2026-12-16"],
    ["OTHER", "bonds", 0, 0, "2024-01-01"],
    ["RU000A100001", "bonds", 0, None, "2024-01-01"],
])
def test_j03_no_exclusion_without_evidence_from_all_boards(monkeypatch, other):
    import moex_client as moex
    code = "RU000A100001"
    data = {"boards": {"columns": ["secid", "market", "is_primary", "is_traded", "listed_till"],
                       "data": [[code, "bonds", 1, 0, "2024-01-01"], other]}}
    monkeypatch.setattr(moex, "_get_json", lambda *a, **k: data)
    assert moex._last_listing_day(code, date(2026, 12, 15)) is None


def test_j03_only_closed_no_fake_fresh_price_and_recheck(monkeypatch):
    import moex_client as moex

    row = dict(isin="RU000A100001", name="Выпуск", sec_type="bond", quantity=1, currency="RUB",
               report_price=2.35, nominal=1000, exchange_ok=False, listing_ended="2025-12-02")
    db.save_portfolio([row])
    now = datetime.now(timezone.utc)
    db.set_state("portfolio_import_at", (now - timedelta(minutes=5)).isoformat())
    sync = app._record_price_sync([row], source="scheduled")
    assert sync["quotes_at"] is None and sync["full_quotes_at"] is None
    assert sync["coverage"]["total"] == 0 and sync["coverage"]["complete"]
    db.set_state("last_run", {"at": now.isoformat(), "errors": [], "price_coverage": sync["coverage"]})
    monkeypatch.setattr(app, "_run_full_chain", lambda *a: pytest.fail("Лишний повтор расчёта"))
    app._maybe_run_startup_chain()
    monkeypatch.setattr(moex, "get_market_data", lambda *a, **k: {"live_price": 88})
    again = moex.enrich_portfolio([row])
    assert app._quote_coverage(again)["fresh"] == 1
    monkeypatch.setattr(moex, "get_market_data", lambda *a, **k: None)
    monkeypatch.setattr(moex, "_get_json", lambda *a, **k: (_ for _ in ()).throw(TimeoutError()))
    failed = moex.enrich_portfolio([row])
    assert app._quote_coverage(failed)["missing"] == [row["isin"]]


def test_j03_closed_listing_removes_stale_quote_and_warns_without_valuation(monkeypatch):
    import moex_client as moex

    row = dict(isin="RU000A100001", name="Выпуск", sec_type="bond", quantity=1, currency="RUB",
               report_price=2.35, nominal=1000)
    db.save_portfolio([row])
    db.update_live_prices([dict(row, live_price=80, ytm=15, duration_days=200, exchange_ok=True)])
    old = db.get_portfolio()[0]
    assert old["live_price"] == 80
    monkeypatch.setattr(moex, "get_market_data", lambda *a, **k: None)
    monkeypatch.setattr(moex, "_last_listing_day", lambda *a: "2025-12-02")
    result = moex.enrich_portfolio([old])
    assert db.update_live_prices(result) == 0
    current = db.get_portfolio()[0]
    assert current["live_price"] is None and current["ytm"] is None and current["duration_days"] is None
    assert current["updated_at"] == old["updated_at"]
    assert moex.position_value(current) == pytest.approx(23.5)
    no_value = dict(result[0], report_price=None, value_rub=None)
    assert moex.position_value(no_value) == 0
    assert moex.position_value(dict(no_value, value_rub=23.5)) == 23.5
    cov = app._quote_coverage([result[0], no_value])
    now = datetime.now(timezone.utc)
    warning = health.status({"at": now.isoformat(), "price_coverage": cov}, None, now=now)
    assert "нет оценки" in warning["text"] and row["isin"] in warning["text"]


def test_agent_crash_during_grace_period_and_recovery():
    now = datetime(2026, 12, 18, 12, 35, tzinfo=EKB)
    prev = "2026-12-17T17:31:00+05:00"
    last = dict(at=prev, scheduled_at=prev, errors=[])
    run = dict(status="error", finished_at="2026-12-18T12:30:12+05:00")
    runs = {"daily_agent_run": run}
    assert health.status(None, None, now, task_runs=runs)["text"] == "Ошибка планового анализа"
    assert health.status(last, None, now, task_runs=runs)["level"] == "warn"
    # Пересчёт загрузки не закрывает сбой расписания.
    last["at"] = now.isoformat()
    assert health.status(last, None, now, task_runs=runs)["level"] == "warn"
    last["scheduled_at"] = now.isoformat()
    assert health.status(last, None, now, task_runs=runs)["level"] == "good"


def test_failed_startup_chain_is_logged_once_and_releases_lock(monkeypatch):
    def fail(_):
        raise RuntimeError("сбой проверки")
    monkeypatch.setattr(db, "get_portfolio", lambda: [{"isin": "X"}])
    monkeypatch.setattr(app, "_run_full_chain", fail)
    monkeypatch.setattr(app.pit_store, "bootstrap_from_live", lambda: None)
    monkeypatch.setattr(app.ratings, "refresh", lambda: None)
    monkeypatch.setattr(app.benefit_book, "site_view", lambda: True)
    monkeypatch.setattr(app, "_send_unsent_to_telegram", lambda: False)
    monkeypatch.setattr(app, "_recover_missed_jobs", lambda: None)
    app._startup_sequence()
    assert not app.TASK_LOCK.locked()
    assert [f["task"] for f in db.get_task_failures()] == ["agent_chain_startup"]
    runs = db.get_state("task_runs")
    assert runs["agent_chain_startup"]["status"] == "error"
    failed = datetime.fromisoformat(runs["agent_chain_startup"]["finished_at"])
    assert health.status(None, None, failed, task_runs=runs)["text"] == "Ошибка анализа при запуске"
    last = {"at": (failed - timedelta(seconds=5)).isoformat()}
    assert health.status(last, None, failed, task_runs=runs)["level"] == "warn"
    assert health.status({"at": failed.isoformat()}, None, failed, task_runs=runs)["level"] == "good"
    assert app._task_failures_view()[0]["recovered"] is None
    recovered = failed + timedelta(minutes=2)
    app._record_chain_status([], source="startup", finished_at=recovered.isoformat())
    assert app._task_failures_view()[0]["recovered"] == recovered.astimezone(EKB).strftime("%d.%m %H:%M")
    assert health.status(db.get_state("last_run"), None, recovered, task_runs=db.get_state("task_runs"))["level"] == "good"


@pytest.mark.parametrize("done,errors,status", [(0, 3, "error"), (2, 1, "partial"), (3, 0, "ok")])
def test_girbo_job_reports_incomplete_cache(monkeypatch, done, errors, status):
    import dossier
    monkeypatch.setattr(dossier, 'refresh_girbo_cache', lambda limit: dict(
        fetched=done, skipped=1, notfound=0, errors=errors))
    key = "girbo_cache_refresh"
    app._logged(key, app._girbo_refresh_job)()
    assert db.get_state("task_runs")[key]["status"] == status
    assert bool(db.get_state("task_ok:" + key)) == (status == "ok")
    assert bool(db.get_task_failures()) == (status != "ok")


def test_failure_followed_by_success_only_marks_older_error(monkeypatch):
    recent = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=3)
    stamps = iter((recent + timedelta(minutes=i)).isoformat() for i in range(3))
    success = recent + timedelta(minutes=1)
    monkeypatch.setattr(db, "_now", lambda: next(stamps))
    task = "girbo_cache_refresh"
    db.log_task(task, False, "PermissionError: test")
    db.set_state("task_ok:" + task, success.isoformat())
    db.log_task(task, False, "Новый сбой")
    new, old = app._task_failures_view()
    assert new["recovered"] is None
    assert old["recovered"] == success.astimezone(EKB).strftime("%d.%m %H:%M")
    assert "PermissionError" not in old["text"]
