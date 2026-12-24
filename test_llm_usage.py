"""Тесты суточного предохранителя расходов на нейросети (llm_usage.budget_exceeded)."""
from __future__ import annotations

from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

import agent_brain
import db
import disclosure_feed
import llm_usage
import news_forms
import scout
import vtb_parser
import weekly_thesis


@pytest.fixture(autouse=True)
def _tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "llm.db")
    db.init_db()
    monkeypatch.setattr(llm_usage, "DAILY_LIMIT_RUB", 100.0)
    yield


def test_budget_exceeded_thresholds(monkeypatch):
    assert llm_usage.DAILY_LIMIT_RUB == 100.0
    assert not llm_usage.budget_exceeded()
    today = llm_usage._today()
    db.add_llm_usage("2026-01-01", "m", 500.0)
    assert not llm_usage.budget_exceeded()

    db.add_llm_usage(today, "m", 99.5)
    assert not llm_usage.budget_exceeded()

    db.add_llm_usage(today, "m", 0.5)
    assert llm_usage.budget_exceeded()

    monkeypatch.setattr(llm_usage, "DAILY_LIMIT_RUB", 0.0)
    assert not llm_usage.budget_exceeded()

    # Пустая переменная окружения не ломает разбор, а установленная позже подхватывается _limit_rub()
    monkeypatch.setattr(llm_usage, "DAILY_LIMIT_RUB", llm_usage._DEFAULT_DAILY_LIMIT_RUB)
    monkeypatch.setenv("LLM_DAILY_LIMIT_RUB", "")
    assert llm_usage._limit_rub() == 100.0
    monkeypatch.setenv("LLM_DAILY_LIMIT_RUB", "50")
    assert llm_usage._limit_rub() == 50.0 and llm_usage.budget_exceeded()


def test_llm_wrappers_skip_when_budget_exceeded(monkeypatch, capsys):
    db.add_llm_usage(llm_usage._today(), "m", 100.0)
    llm_usage.start_run()

    def boom():
        raise AssertionError("HTTP-запрос к LLM не должен выполняться при превышении лимита")

    monkeypatch.setattr(agent_brain, "_llm_available", lambda *args: True)
    monkeypatch.setattr(agent_brain, "_client", boom)

    assert agent_brain._call_llm_json("s", "u", "m") is None
    assert agent_brain._call_llm_json_ex("s", "u", "m") == {"status": "unavailable", "data": None, "model": "m"}
    assert agent_brain._call_llm_chat([{"role": "user", "content": "hi"}], "m") == (None, None)
    assert not llm_usage.all_failed()

    out = capsys.readouterr().out
    assert "[llm_usage] дневной лимит 100 ₽ исчерпан — пропуск" in out


def test_modules_skip_gracefully_when_budget_exceeded(monkeypatch):
    db.add_llm_usage(llm_usage._today(), "m", 120.0)

    def boom(*a, **k):
        raise AssertionError("LLM не должен вызываться")

    monkeypatch.setattr(agent_brain, "_llm_available", lambda *args: True)
    monkeypatch.setattr(agent_brain, "_client", boom)
    monkeypatch.setattr(scout, "_llm_available", lambda *args: True)
    monkeypatch.setattr(scout, "_call_llm_json", boom)
    monkeypatch.setattr(news_forms, "_llm_available", lambda: True)
    monkeypatch.setattr(news_forms, "_call_llm_json", boom)

    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    assert vtb_parser._llm_map_columns(("Бумага", "Кол-во")) == {}

    assert scout.run_scout([{"isin": "RU1", "name": "Тест", "sec_type": "bond", "value_rub": 1000}], force=True) == 0
    assert scout.check_issuer("Тест") is None
    assert news_forms.collect() == 0
    assert disclosure_feed._plain("Орг", "Бумага", "облигация", "сделка", "Заголовок", "Текст") is None

    monkeypatch.setenv("WEEKLY_THESIS_MODE", "live")
    monkeypatch.setenv("WEEKLY_THESIS_AUTHORS", agent_brain.MODEL_PRO)
    monkeypatch.setattr(weekly_thesis, "live_gate", lambda: "")
    monkeypatch.setattr(
        weekly_thesis,
        "shared_input",
        lambda today, now, log=print: {"allowed": {"SBER": {"secid": "SBER", "sec_type": "stock"}}, "market": ["x"], "news": [], "news_dates": []},
    )
    monkeypatch.setattr(weekly_thesis, "build_input", lambda *a, **k: ("prompt", {"too_long": False}))
    res = weekly_thesis.run(now=datetime(2026, 11, 16, 8, 0, tzinfo=timezone.utc), log=lambda *_: None)
    assert res["models"][agent_brain.MODEL_PRO]["status"] == "failed"
    assert res["models"][agent_brain.MODEL_PRO]["why"] == "unavailable"
    assert not res["models"][agent_brain.MODEL_PRO].get("no_retry")


def test_budget_serializes_admission_and_charges_before_next_request(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    db.add_llm_usage(llm_usage._today(), "m", 99.5)
    entered, finish, second_started = Event(), Event(), Event()
    requests = []

    def provider(*args, **kwargs):
        requests.append(1)
        entered.set()
        assert finish.wait(5)
        return SimpleNamespace(usage={"cost": 0.5})

    def call():
        return llm_usage.complete(lambda: object(), llm_usage.providers.ROUTERAI, model="m", task="test")

    def second():
        second_started.set()
        return call()

    monkeypatch.setattr(llm_usage.providers, "complete", provider)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(call)
        assert entered.wait(5)
        other = pool.submit(second)
        assert second_started.wait(5)
        finish.set()
        assert first.result(timeout=5) is not None
        assert other.result(timeout=5) is None
    assert requests == [1]
    assert db.sum_llm_usage(llm_usage._today()) == {"cost_rub": 100.0, "calls": 2}


def test_budget_closes_on_failed_read_and_failed_atomic_charge(monkeypatch):
    from unittest.mock import Mock

    transport = Mock(return_value=SimpleNamespace(usage={"cost": 0.5}))
    monkeypatch.setattr(llm_usage.providers, "complete", transport)

    def call():
        return llm_usage.complete(lambda: object(), llm_usage.providers.ROUTERAI, model="m", task="test")

    with monkeypatch.context() as broken:
        broken.setattr(db, "sum_llm_usage", Mock(side_effect=OSError))
        assert llm_usage.budget_exceeded()
        assert call() is None
        transport.assert_not_called()
    monkeypatch.setattr(db, "_add_llm_usage_task", Mock(side_effect=OSError))
    assert call() is not None
    assert db.sum_llm_usage(llm_usage._today()) == {"cost_rub": 0.0, "calls": 0}
    assert call() is None
    transport.assert_called_once()


def test_local_invalid_model_preserves_budget_for_valid_requests(monkeypatch):
    from unittest.mock import Mock

    transport = Mock(return_value=SimpleNamespace(usage={"cost": 0.5}))
    api = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=transport)))
    with pytest.raises(llm_usage.providers.RouteError):
        llm_usage.complete(lambda: api, llm_usage.providers.ROUTERAI, model="bad", task="test")
    transport.assert_not_called()
    assert llm_usage.complete(lambda: api, llm_usage.providers.ROUTERAI,
                              model="provider/model", task="test") is not None
    transport.assert_called_once()


def test_routerai_missing_cost_is_not_recorded_as_zero(monkeypatch):
    from unittest.mock import Mock

    transport = Mock(return_value=SimpleNamespace(usage={"prompt_tokens": 1, "completion_tokens": 1}))
    monkeypatch.setattr(llm_usage.providers, "complete", transport)

    def call():
        return llm_usage.complete(lambda: object(), llm_usage.providers.ROUTERAI, model="m", task="test")

    assert call() is not None
    assert db.sum_llm_usage(llm_usage._today()) == {"cost_rub": 0.0, "calls": 0}
    assert call() is None
    transport.assert_called_once()


@pytest.mark.parametrize("provider", [llm_usage.providers.DEEPSEEK, llm_usage.providers.KIMI, llm_usage.providers.GLM])
@pytest.mark.parametrize("usage", [{}, {"prompt_tokens": 10}])
def test_direct_chat_missing_token_counts_keeps_admission_closed(monkeypatch, provider, usage):
    from unittest.mock import Mock

    transport = Mock(return_value=SimpleNamespace(usage=usage))
    monkeypatch.setattr(llm_usage.providers, "complete", transport)

    def call():
        return llm_usage.complete(lambda: object(), provider, model="m", task="test")

    assert call() is not None
    assert db.sum_llm_usage(llm_usage._today()) == {"cost_rub": 0.0, "calls": 0}
    assert call() is None
    transport.assert_called_once()


def test_monthly_alert_starts_in_current_month_and_retries_until_sent(monkeypatch):
    import tg_notifier

    day = "2026-12-31"
    monkeypatch.setattr(llm_usage, "_today", lambda: day)
    monkeypatch.setenv("AUTEMN_OFFLINE", "0")
    monkeypatch.setenv("LLM_MONTHLY_ALERT_RUB", "300")
    db.add_llm_usage("2026-11-30", "m", 500.0)
    db.add_llm_usage(day, "m", 300.0)
    messages = []

    def send(text):
        messages.append(text)
        return len(messages) > 1

    monkeypatch.setattr(tg_notifier, "send_telegram_text", send)
    llm_usage.notify_monthly_spend()
    assert messages == []

    db.add_llm_usage(day, "m", 0.01)
    with pytest.raises(RuntimeError, match="Не удалось отправить"):
        llm_usage.notify_monthly_spend()

    day = "2027-01-01"
    llm_usage.notify_monthly_spend()
    llm_usage.notify_monthly_spend()
    assert len(messages) == 2 and messages[0] == messages[1]
    assert "12.2026" in messages[0] and "300,01 ₽" in messages[0]

    db.add_llm_usage(day, "m", 320.0)
    llm_usage.notify_monthly_spend()
    llm_usage.notify_monthly_spend()
    assert len(messages) == 3 and "01.2027" in messages[-1]


def test_monthly_alert_is_opt_in(monkeypatch):
    monkeypatch.delenv("LLM_MONTHLY_ALERT_RUB", raising=False)
    monkeypatch.setenv("AUTEMN_OFFLINE", "0")
    monkeypatch.setattr(db, "sum_llm_usage", lambda *_: pytest.fail("Проверка отключена"))
    llm_usage.notify_monthly_spend()


def test_unknown_flash_model_is_priced_as_flash(monkeypatch):
    monkeypatch.setenv("LLM_USD_RUB", "100")
    usage = {"prompt_tokens": 1_000_000, "completion_tokens": 0,
             "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 1_000_000}
    resp = SimpleNamespace(usage=usage)
    flash = llm_usage.cost_rub(resp, "deepseek-v4.1-flash", provider=llm_usage.providers.DEEPSEEK)
    known = llm_usage.cost_rub(resp, llm_usage.providers.DEEPSEEK_FLASH, provider=llm_usage.providers.DEEPSEEK)
    pro = llm_usage.cost_rub(resp, llm_usage.providers.DEEPSEEK_PRO, provider=llm_usage.providers.DEEPSEEK)
    assert flash == pytest.approx(known)      # $0,30 за 1M ввода → 30 ₽
    assert pro == pytest.approx(132.0)        # $1,32 → 132 ₽


def test_5xx_frees_admission_timeout_keeps_it(monkeypatch):
    class ServerError(Exception):
        status_code = 503

    monkeypatch.setattr(llm_usage.providers, "complete", lambda *a, **k: (_ for _ in ()).throw(ServerError("503")))
    with pytest.raises(ServerError):
        llm_usage.complete(lambda: object(), llm_usage.providers.DEEPSEEK, model="deepseek-flash", task="t")
    assert db.get_state(db.LLM_PENDING) is None   # сервер не ответил — деньги не списаны

    class Timeout(Exception):
        status_code = None

    monkeypatch.setattr(llm_usage.providers, "complete", lambda *a, **k: (_ for _ in ()).throw(Timeout("timeout")))
    with pytest.raises(Timeout):
        llm_usage.complete(lambda: object(), llm_usage.providers.DEEPSEEK, model="deepseek-flash", task="t")
    assert db.get_state(db.LLM_PENDING) == llm_usage._today()  # таймаут мог быть оплачен — ждём до завтра


def test_json_answer_with_prose_around_is_parsed():
    assert agent_brain._loads_json('Вот данные: {"a": 1} — готово') == {"a": 1}
    # Скобки в прозе (markdown-ссылка, сноска) не должны ломать поиск объекта
    assert agent_brain._loads_json('Вот [данные]: {"a": 1}') == {"a": 1}
    assert agent_brain._loads_json('{"a": 1} — см. [источник](https://x)') == {"a": 1}
    assert agent_brain._loads_json('Список: [1, 2] — всё') == [1, 2]
    resp = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content='Шапка\n[{"n": 1}]\nКонец'), finish_reason="stop")],
        model="m",
    )
    parsed = agent_brain._parse_json_ex(resp, "m")
    assert parsed["status"] == "ok" and parsed["data"] == [{"n": 1}]
