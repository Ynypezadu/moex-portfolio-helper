"""Регрессионные тесты учёта расходов LLM (M05, M06, M07, M08, M09)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

import agent_brain
import db
import llm_providers as providers
import llm_usage

EKB = ZoneInfo("Asia/Yekaterinburg")
MSK = ZoneInfo("Europe/Moscow")


@pytest.fixture(autouse=True)
def _isolated_usage_env(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "desk_usage.db")
    db.init_db()
    monkeypatch.setattr(llm_usage, "DAILY_LIMIT_RUB", 100.0)
    monkeypatch.delenv("LLM_DAILY_LIMIT_RUB", raising=False)
    monkeypatch.setenv("LLM_USD_RUB", "100")
    llm_usage.start_run()
    yield


# ---------------------------------------------------------------------------
# M05: разделение ответа, распознавания usage, расчёта, списания и приостановки
# ---------------------------------------------------------------------------


def test_m05_response_success_separated_from_accounting_failure(monkeypatch, capsys):
    now = datetime(2026, 12, 14, 15, 30, 0, tzinfo=EKB)
    monkeypatch.setattr(llm_usage, "_now_local", lambda: now)

    transport = Mock(return_value=SimpleNamespace(usage={"cost": 1.25}))
    monkeypatch.setattr(llm_usage.providers, "complete", transport)
    monkeypatch.setattr(db, "_add_llm_usage_task", Mock(side_effect=OSError("disk full")))

    resp = llm_usage.complete(lambda: object(), providers.ROUTERAI, model="p/m", task="test_m05")
    assert resp is not None

    # Успешность ответа провайдера учитывается отдельно от сбоя учёта.
    stats = llm_usage.run_stats()
    assert stats["ok"] == 1
    assert stats["failed"] == 0
    assert not llm_usage.all_failed()
    assert stats["accounting_failed"] == 1
    assert llm_usage.accounting_failed()
    assert stats["accounting_errors"][0]["stage"] == "settle"
    assert "OSError" in stats["accounting_errors"][0]["reason"]

    # Расход не записан, но допуск закрыт на текущий день ЕКБ с временем и причиной.
    assert db.sum_llm_usage("2026-12-14") == {"calls": 0, "cost_rub": 0.0}
    assert db.get_state(db.LLM_PENDING) == "2026-12-14"
    assert llm_usage.budget_exceeded()

    summary = llm_usage.summary()
    assert summary["today"] == {"calls": 0, "cost_rub": 0.0}
    assert summary["paused"] is True
    assert summary["blocked"] is True
    assert summary["block_at"] == "2026-12-14T15:30:00+05:00"
    assert summary["pause"]["day"] == "2026-12-14"
    assert summary["pause"]["stage"] == "settle"
    assert "OSError" in summary["pause"]["reason"]
    assert summary["block_reason"] == summary["pause"]["reason"]

    # Повторный запрос в тот же день ЕКБ отклоняется с указанием времени и причины.
    assert llm_usage.complete(lambda: object(), providers.ROUTERAI, model="p/m", task="test_m05") is None
    transport.assert_called_once()
    out = capsys.readouterr().out
    assert "2026-12-14T15:30:00+05:00" in out
    assert "settle" in out

    # После полуночи по ЕКБ приостановка прошлого дня снимается.
    now = datetime(2026, 12, 15, 0, 5, 0, tzinfo=EKB)
    assert llm_usage.pause_status() is None
    assert not llm_usage.budget_exceeded()
    next_summary = llm_usage.summary()
    assert next_summary["paused"] is False
    assert next_summary["blocked"] is False


def test_m05_timeout_records_pause_details_and_5xx_clears_pause(monkeypatch):
    now = datetime(2026, 12, 14, 16, 45, 0, tzinfo=EKB)
    monkeypatch.setattr(llm_usage, "_now_local", lambda: now)

    class ServerError(Exception):
        status_code = 502

    monkeypatch.setattr(
        llm_usage.providers,
        "complete",
        Mock(side_effect=ServerError("bad gateway")),
    )
    with pytest.raises(ServerError):
        llm_usage.complete(lambda: object(), providers.DEEPSEEK, model=providers.DEEPSEEK_FLASH, task="t_5xx")
    assert db.get_state(db.LLM_PENDING) is None
    assert llm_usage.pause_status() is None
    assert llm_usage.summary()["paused"] is False
    assert not llm_usage.accounting_failed()

    monkeypatch.setattr(
        llm_usage.providers,
        "complete",
        Mock(side_effect=TimeoutError("read timed out")),
    )
    with pytest.raises(TimeoutError):
        llm_usage.complete(lambda: object(), providers.DEEPSEEK, model=providers.DEEPSEEK_FLASH, task="t_timeout")
    assert db.get_state(db.LLM_PENDING) == "2026-12-14"
    pause = llm_usage.pause_status()
    assert pause is not None
    assert pause["stage"] == "provider"
    assert pause["at"] == "2026-12-14T16:45:00+05:00"
    assert "TimeoutError" in pause["reason"]
    assert llm_usage.summary()["paused"] is True
    assert llm_usage.accounting_failed()


def test_m05_broken_json_does_not_double_count_as_transport_failure(monkeypatch):
    fake_resp = SimpleNamespace(
        model=providers.DEEPSEEK_FLASH,
        usage={"prompt_tokens": 100, "completion_tokens": 50},
        choices=[SimpleNamespace(message=SimpleNamespace(content="не json вообще"), finish_reason="stop")],
    )
    monkeypatch.setattr(agent_brain, "_llm_available", lambda *a, **k: True)
    monkeypatch.setattr(agent_brain, "_client", lambda *a, **k: object())
    monkeypatch.setattr(llm_usage.providers, "complete", lambda *a, **k: fake_resp)

    parsed = agent_brain._call_llm_json("sys", "usr", providers.DEEPSEEK_FLASH)
    assert parsed is None
    stats = llm_usage.run_stats()
    assert stats["ok"] == 1
    assert stats["failed"] == 0
    assert stats["accounting_failed"] == 0
    assert not llm_usage.all_failed()


# ---------------------------------------------------------------------------
# M06: порог остановки при оставшейся одной копейке
# ---------------------------------------------------------------------------


def test_m06_stop_threshold_allows_call_with_one_kopeck_left_then_blocks(monkeypatch):
    day = llm_usage._today()
    db.add_llm_usage(day, "p/m", 99.99)

    assert not llm_usage.budget_exceeded()
    before = llm_usage.summary()
    assert before["limit_mode"] == "stop_threshold"
    assert before["limit_reached"] is False
    assert before["blocked"] is False

    transport = Mock(return_value=SimpleNamespace(usage={"cost": 1.50}))
    monkeypatch.setattr(llm_usage.providers, "complete", transport)

    # При остатке 0,01 ₽ последний запрос допускается и может вывести сумму дня выше порога 100 ₽.
    first = llm_usage.complete(lambda: object(), providers.ROUTERAI, model="p/m", task="last_allowed")
    assert first is not None
    assert db.sum_llm_usage(day)["cost_rub"] == pytest.approx(101.49)

    # После списания порог достигнут: следующий запрос отклоняется без обращения к провайдеру.
    assert llm_usage.budget_exceeded()
    after = llm_usage.summary()
    assert after["limit_reached"] is True
    assert after["blocked"] is True
    assert "порог остановки" in (after["block_reason"] or "")

    second = llm_usage.complete(lambda: object(), providers.ROUTERAI, model="p/m", task="blocked_next")
    assert second is None
    transport.assert_called_once()


# ---------------------------------------------------------------------------
# M07: пометка расчётного тарифа, версия тарифов и валидация счётчиков usage
# ---------------------------------------------------------------------------


def test_m07_fictitious_model_ids_marked_as_estimated_with_tariff_version(monkeypatch):
    usage_1m = {"prompt_tokens": 1_000_000, "completion_tokens": 0}
    resp = SimpleNamespace(usage=usage_1m)

    known_glm = llm_usage.estimate_cost(resp, providers.GLM_PRO, provider=providers.GLM)
    fake_glm = llm_usage.estimate_cost(resp, "glm-99-fictitious", provider=providers.GLM)
    assert known_glm["tariff_exact"] is True
    assert known_glm["pricing_source"] == "tariff_table"
    assert known_glm["warning"] is None
    assert known_glm["tariff_version"] == llm_usage.TARIFF_VERSION

    assert fake_glm["tariff_exact"] is False
    assert fake_glm["estimated"] is True
    assert fake_glm["pricing_source"] == "fallback_tariff"
    assert fake_glm["matched_model"] == providers.GLM_PRO
    assert fake_glm["tariff_version"] == llm_usage.TARIFF_VERSION
    assert fake_glm["warning"] and "glm-99-fictitious" in fake_glm["warning"]
    assert fake_glm["cost_rub"] == pytest.approx(known_glm["cost_rub"])

    fake_ds_pro = llm_usage.estimate_cost(resp, "deepseek-mystery-99", provider=providers.DEEPSEEK)
    assert fake_ds_pro["tariff_exact"] is False
    assert fake_ds_pro["pricing_source"] == "fallback_tariff"
    assert fake_ds_pro["matched_model"] == providers.DEEPSEEK_PRO
    assert fake_ds_pro["cost_rub"] == pytest.approx(132.0)

    fake_ds_flash = llm_usage.estimate_cost(resp, "deepseek-v5-flash", provider=providers.DEEPSEEK)
    assert fake_ds_flash["tariff_exact"] is False
    assert fake_ds_flash["matched_model"] == providers.DEEPSEEK_FLASH
    assert fake_ds_flash["cost_rub"] == pytest.approx(30.0)

    pplx_heuristic = llm_usage.estimate_cost(
        SimpleNamespace(usage={"prompt_tokens": 1000, "completion_tokens": 500, "cost": None}),
        providers.PERPLEXITY_SEARCH_EFFORT,
        provider=providers.PERPLEXITY,
    )
    assert pplx_heuristic["tariff_exact"] is False
    assert pplx_heuristic["estimated"] is True
    assert pplx_heuristic["pricing_source"] == "fallback_heuristic"
    assert pplx_heuristic["warning"]

    router_exact = llm_usage.estimate_cost(
        SimpleNamespace(usage={"cost": 2.5}),
        "vendor/model",
        provider=providers.ROUTERAI,
    )
    assert router_exact["tariff_exact"] is True
    assert router_exact["estimated"] is False
    assert router_exact["pricing_source"] == "provider_rub"

    # При реальном complete с фиктивным ID предупреждение попадает в контекст запуска.
    small_resp = SimpleNamespace(usage={"prompt_tokens": 1000, "completion_tokens": 500})
    monkeypatch.setattr(llm_usage.providers, "complete", lambda *a, **k: small_resp)
    assert llm_usage.complete(lambda: object(), providers.GLM, model="glm-99-fictitious", task="test_m07") is small_resp
    stats = llm_usage.run_stats()
    assert stats["estimated_calls"] == 1
    assert any("glm-99-fictitious" in w for w in stats["tariff_warnings"])


@pytest.mark.parametrize(
    ("provider", "model", "bad_usage"),
    [
        # DeepSeek: hit + miss != prompt_tokens
        (
            providers.DEEPSEEK,
            providers.DEEPSEEK_FLASH,
            {
                "prompt_tokens": 100,
                "completion_tokens": 20,
                "prompt_cache_hit_tokens": 80,
                "prompt_cache_miss_tokens": 30,
            },
        ),
        # DeepSeek: hit > prompt_tokens (без miss)
        (
            providers.DEEPSEEK,
            providers.DEEPSEEK_FLASH,
            {"prompt_tokens": 100, "completion_tokens": 20, "prompt_cache_hit_tokens": 120},
        ),
        # DeepSeek: miss > prompt_tokens (без hit)
        (
            providers.DEEPSEEK,
            providers.DEEPSEEK_FLASH,
            {"prompt_tokens": 100, "completion_tokens": 20, "prompt_cache_miss_tokens": 120},
        ),
        # DeepSeek: отрицательный счётчик кэша
        (
            providers.DEEPSEEK,
            providers.DEEPSEEK_FLASH,
            {
                "prompt_tokens": 100,
                "completion_tokens": 20,
                "prompt_cache_hit_tokens": -1,
                "prompt_cache_miss_tokens": 101,
            },
        ),
        # DeepSeek: bool вместо int
        (
            providers.DEEPSEEK,
            providers.DEEPSEEK_FLASH,
            {"prompt_tokens": True, "completion_tokens": 20},
        ),
        # GLM: cached_tokens > prompt_tokens
        (
            providers.GLM,
            providers.GLM_PRO,
            {"prompt_tokens": 100, "completion_tokens": 20, "cached_tokens": 150},
        ),
        # Kimi: противоречивые поля cached_tokens
        (
            providers.KIMI,
            providers.KIMI_PRO,
            {
                "prompt_tokens": 100,
                "completion_tokens": 20,
                "cached_tokens": 30,
                "prompt_tokens_details": {"cached_tokens": 20},
            },
        ),
        # RouterAI: отрицательная стоимость / bool
        (providers.ROUTERAI, "vendor/model", {"cost": -0.5}),
        (providers.ROUTERAI, "vendor/model", {"cost": True}),
    ],
)
def test_m07_contradictory_usage_raises_and_pauses_admission(monkeypatch, provider, model, bad_usage):
    resp = SimpleNamespace(usage=bad_usage)
    with pytest.raises(ValueError):
        llm_usage.estimate_cost(resp, model, provider=provider)

    transport = Mock(return_value=resp)
    monkeypatch.setattr(llm_usage.providers, "complete", transport)

    got = llm_usage.complete(lambda: object(), provider, model=model, task="test_bad_usage")
    assert got is resp
    assert db.sum_llm_usage(llm_usage._today()) == {"calls": 0, "cost_rub": 0.0}

    stats = llm_usage.run_stats()
    assert stats["ok"] == 1
    assert stats["failed"] == 0
    assert stats["accounting_failed"] == 1

    pause = llm_usage.pause_status()
    assert pause is not None
    assert pause["stage"] == "usage"

    assert llm_usage.complete(lambda: object(), provider, model=model, task="test_bad_usage_next") is None
    transport.assert_called_once()


# ---------------------------------------------------------------------------
# M08: изолированный контекст запуска при общем суточном допуске
# ---------------------------------------------------------------------------


def test_m08_concurrent_weekly_review_and_main_chain_isolate_all_failed_but_share_budget(monkeypatch):
    overlap = Barrier(2, timeout=5)
    review_done = Event()

    class ServerError(RuntimeError):
        status_code = 503

    def fake_complete(api, provider, *, model, **payload):
        if model == "review-ok":
            return SimpleNamespace(usage={"cost": 40.0})
        if model == "review-spend-rest":
            return SimpleNamespace(usage={"cost": 60.0})
        raise ServerError("503")

    monkeypatch.setattr(llm_usage.providers, "complete", fake_complete)

    def main_chain_worker():
        llm_usage.start_run()
        overlap.wait()
        try:
            llm_usage.complete(lambda: object(), providers.ROUTERAI, model="chain-fail", task="daily_agent_run")
        except ServerError:
            llm_usage.note_failure()
        assert review_done.wait(5)
        return llm_usage.run_stats()

    def weekly_review_worker():
        with llm_usage.run_context() as ctx:
            overlap.wait()
            resp = llm_usage.complete(lambda: object(), providers.ROUTERAI, model="review-ok", task="weekly_review")
            assert resp is not None
            review_done.set()
            return ctx.snapshot()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_chain = pool.submit(main_chain_worker)
        f_review = pool.submit(weekly_review_worker)
        chain_stats = f_chain.result(timeout=5)
        review_stats = f_review.result(timeout=5)

    # Успех параллельного обзора не скрывает all_failed основной цепочки.
    assert chain_stats["ok"] == 0
    assert chain_stats["failed"] == 1
    assert chain_stats["all_failed"] is True

    assert review_stats["ok"] == 1
    assert review_stats["failed"] == 0
    assert review_stats["all_failed"] is False

    # Обратный случай: параллельный обзор падает, а основная цепочка без LLM-вызовов не получает ложный all_failed.
    b2 = Barrier(2, timeout=5)
    fail_done = Event()

    def idle_chain():
        llm_usage.start_run()
        b2.wait()
        assert fail_done.wait(5)
        return llm_usage.all_failed()

    def failing_review():
        b2.wait()
        llm_usage.note_failure()
        res = llm_usage.all_failed()
        fail_done.set()
        return res

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_idle = pool.submit(idle_chain)
        f_fail = pool.submit(failing_review)
        assert f_idle.result(timeout=5) is False
        assert f_fail.result(timeout=5) is True

    # При этом суточный допуск остаётся общим для всех потоков процесса.
    with llm_usage.run_context():
        assert llm_usage.complete(lambda: object(), providers.ROUTERAI, model="review-spend-rest", task="weekly_review") is not None
    assert db.sum_llm_usage(llm_usage._today())["cost_rub"] == pytest.approx(100.0)
    with llm_usage.run_context():
        assert llm_usage.complete(lambda: object(), providers.ROUTERAI, model="review-ok", task="daily_agent_run") is None


def test_m08_nested_run_context_restores_outer(monkeypatch):
    monkeypatch.setattr(llm_usage.providers, "complete", lambda *a, **k: SimpleNamespace(usage={"cost": 1.0}))
    llm_usage.start_run()
    llm_usage.note_failure()
    assert llm_usage.all_failed()

    with llm_usage.run_context() as inner:
        assert not llm_usage.all_failed()
        assert llm_usage.complete(lambda: object(), providers.ROUTERAI, model="p/m", task="inner") is not None
        assert inner.ok == 1 and inner.failed == 0
        assert not inner.all_failed()

    assert llm_usage.all_failed()
    assert llm_usage.run_stats()["ok"] == 0
    assert llm_usage.run_stats()["failed"] == 1


# ---------------------------------------------------------------------------
# M09: единый календарный день ЕКБ для бюджета и ограничителей agent_brain
# ---------------------------------------------------------------------------


def test_m09_ekb_midnight_rollover_unifies_agent_brain_limiters_and_budget(monkeypatch):
    # 00:30 ЕКБ уже 15 декабря, хотя по Москве ещё 22:30 14 декабря.
    t_before_midnight = datetime(2026, 12, 14, 23, 30, 0, tzinfo=EKB)
    t_still_same_ekb_day = datetime(2026, 12, 14, 23, 55, 0, tzinfo=EKB)
    t_after_ekb_midnight = datetime(2026, 12, 15, 0, 30, 0, tzinfo=EKB)
    assert t_after_ekb_midnight.astimezone(MSK).date().isoformat() == "2026-12-14"
    assert t_after_ekb_midnight.astimezone(EKB).date().isoformat() == "2026-12-15"

    clock = {"now": t_before_midnight}
    monkeypatch.setattr(llm_usage, "_now_local", lambda: clock["now"])
    monkeypatch.setenv("LLM_PORTFOLIO_ENABLED", "1")
    monkeypatch.setenv("LLM_MARKET_IDEAS_ENABLED", "1")
    monkeypatch.delenv("FORMAL_PRICE_SIGNALS_ENABLED", raising=False)
    monkeypatch.setattr(agent_brain, "FORMAL_PRICE_SIGNALS_ENABLED", False)
    monkeypatch.setattr(agent_brain, "_llm_available", lambda *a, **k: True)
    monkeypatch.setattr(agent_brain, "_client", lambda *a, **k: object())
    monkeypatch.setattr(agent_brain, "fetch_market_movers", lambda *a, **k: {})
    monkeypatch.setattr(agent_brain, "fetch_russian_market_news", lambda *a, **k: [])
    monkeypatch.setattr(agent_brain, "fetch_geopolitics_and_macro", lambda *a, **k: {"news": [], "macro": {}})
    monkeypatch.setattr(agent_brain, "_build_health_prompt", lambda *a, **k: "health")
    monkeypatch.setattr(agent_brain, "_build_market_prompt", lambda *a, **k: "market")
    monkeypatch.setattr(agent_brain.learning, "breaker_status", lambda *a, **k: {"paused": True})

    calls: list[str] = []

    def fake_complete(api, provider, *, model, **payload):
        calls.append(llm_usage._today())
        return SimpleNamespace(
            model=model,
            usage={"prompt_tokens": 1000, "completion_tokens": 200},
            choices=[SimpleNamespace(message=SimpleNamespace(content="[]"), finish_reason="stop")],
        )

    monkeypatch.setattr(llm_usage.providers, "complete", fake_complete)

    # 23:30 ЕКБ 14.12 — оба ограничителя срабатывают и фиксируют день ЕКБ 2026-12-14.
    agent_brain.analyze_portfolio_health()
    agent_brain.generate_market_ideas()
    assert len(calls) == 2
    assert db.get_state("health_llm_sig")["day"] == "2026-12-14"
    assert db.get_state("llm_market_day") == "2026-12-14"
    assert db.sum_llm_usage("2026-12-14")["calls"] == 2

    # 23:55 ЕКБ 14.12 — тот же день ЕКБ: повторные вызовы не идут.
    clock["now"] = t_still_same_ekb_day
    agent_brain.analyze_portfolio_health()
    agent_brain.generate_market_ideas()
    assert len(calls) == 2

    # 00:30 ЕКБ 15.12 (в Москве всё ещё 14.12!) — новый день ЕКБ и для бюджета, и для ограничителей.
    clock["now"] = t_after_ekb_midnight
    assert llm_usage._today() == "2026-12-15"
    assert agent_brain._llm_day() == "2026-12-15"

    agent_brain.analyze_portfolio_health()
    agent_brain.generate_market_ideas()
    assert len(calls) == 4
    assert db.get_state("health_llm_sig")["day"] == "2026-12-15"
    assert db.get_state("llm_market_day") == "2026-12-15"
    assert db.sum_llm_usage("2026-12-14")["calls"] == 2
    assert db.sum_llm_usage("2026-12-15")["calls"] == 2
