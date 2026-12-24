"""Проверки снимков баланса без сети и рабочей базы."""

from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest

import db
import llm_balances
import llm_providers
import llm_usage
import tg_notifier


@pytest.fixture
def accounts(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "balances.db")
    db.init_db()
    monkeypatch.setenv("AUTEMN_OFFLINE", "0")
    monkeypatch.setenv("LLM_BALANCES_ENABLED", "1")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-deepseek")
    monkeypatch.setenv("KIMI_API_KEY", "fake-kimi")
    monkeypatch.delenv("ROUTERAI_MCP_TOKEN", raising=False)
    monkeypatch.delenv("ROUTERAI_MCP_EXPIRES_ON", raising=False)
    monkeypatch.delenv("GLM_BALANCE_API_KEY", raising=False)
    monkeypatch.delenv("PERPLEXITY_API_KEY", raising=False)
    return datetime(2026, 12, 2, 19, 30, tzinfo=ZoneInfo("Asia/Yekaterinburg"))


def test_perplexity_balance_counts_reported_cost_once(accounts, monkeypatch):
    key = "test-perplexity"
    monkeypatch.setenv("PERPLEXITY_API_KEY", key)
    monkeypatch.setenv("LLM_USD_RUB", "100")
    monkeypatch.setenv("LLM_DAILY_LIMIT_RUB", "100")
    monkeypatch.setattr(httpx, "get", lambda *a, **k: pytest.fail("Запрос баланса Perplexity"))

    def request(response_id, amount, *, usable=True):
        response = {
            "id": response_id, "status": "completed", "usage": {
                "input_tokens": 10, "output_tokens": 20,
                "cost": {"total_cost": amount} if amount is not None else {},
            },
            "output": [{"type": "search_results"}] if usable else [],
        }
        client = SimpleNamespace(api_key=key, post=lambda *args, **kwargs: response)
        return llm_usage.complete(lambda: client, llm_providers.PERPLEXITY,
                                  model=llm_providers.PERPLEXITY_SEARCH_EFFORT,
                                  task="balance-test", messages=[], temperature=0)

    def balance():
        return next(row for row in llm_balances.site_view(accounts) if row["label"] == "Perplexity")

    assert request("before-anchor", "0.013").id == "before-anchor"
    assert all(row["label"] != "Perplexity" for row in llm_balances.site_view(accounts))
    llm_balances.set_perplexity_balance("19.92")
    assert balance()["estimated"] is True
    assert balance()["amounts"] == [{"amount": "19.92", "currency": "USD"}]
    request("before-anchor", "0.013")
    request("new", "0.015")
    request("new", "0.015")
    assert request("billed-but-unusable", "0.003", usable=False).failure
    request("only-estimate", None)
    assert balance()["amounts"] == [{"amount": "19.902", "currency": "USD"}]
    assert db.sum_llm_usage(llm_usage._today())["calls"] == 6
    assert balance()["checked_at"].endswith("+05:00")

    llm_balances.set_perplexity_balance("25")
    request("new", "0.015")
    assert balance()["amounts"] == [{"amount": "25", "currency": "USD"}]
    monkeypatch.setenv("PERPLEXITY_API_KEY", "rotated")
    assert all(row["label"] != "Perplexity" for row in llm_balances.site_view(accounts))
    llm_balances.set_perplexity_balance("11")
    request("old-key-still-in-use", "0.001")
    assert balance()["amounts"] == [{"amount": "11", "currency": "USD"}]


@pytest.mark.parametrize("value", ["not-a-number", "-1", "NaN", "Infinity"])
def test_perplexity_anchor_rejects_bad_amount(accounts, monkeypatch, value):
    monkeypatch.setenv("PERPLEXITY_API_KEY", "test-perplexity")
    with pytest.raises(ValueError):
        llm_balances.set_perplexity_balance(value)


def test_daily_refresh_uses_exact_accounts_and_cached_view(accounts, monkeypatch):
    requests_seen = []

    def get(url, **options):
        requests_seen.append((url, options))
        if "deepseek" in url:
            return httpx.Response(200, json={"is_available": False, "balance_infos": [
                {"total_balance": "0", "currency": "CNY"},
            ]})
        else:
            return httpx.Response(200, json={"code": 0, "status": True,
                                             "data": {"available_balance": 12.34, "cash_balance": 1}})

    monkeypatch.setattr(httpx, "get", get)
    llm_balances.refresh_if_due(accounts)
    llm_balances.refresh_if_due(accounts.replace(hour=21))
    rows = llm_balances.site_view()
    assert [row["amounts"] for row in rows] == [
        [{"amount": "0", "currency": "CNY"}], [{"amount": "12.34", "currency": "USD"}],
    ]
    assert [row["checked_label"] for row in rows] == ["02.12 19:30", "02.12 19:30"]
    assert len(requests_seen) == 2
    assert requests_seen[0][0] == "https://api.deepseek.com/user/balance"
    assert requests_seen[1][0] == "https://api.moonshot.ai/v1/users/me/balance"
    assert requests_seen[1][1]["headers"] == {"Authorization": "Bearer fake-kimi"}
    assert all(not options["follow_redirects"] for _, options in requests_seen)


def test_failure_keeps_success_and_other_provider_updates(accounts, monkeypatch):
    def read(provider, url, key):
        if provider == "deepseek" and fail:
            raise httpx.TimeoutException("private data")
        return [{"amount": "4", "currency": "USD"}]

    monkeypatch.setattr(llm_balances, "_read_balance", read)
    fail = False
    llm_balances.refresh_if_due(accounts)
    first, _ = llm_balances.site_view()
    fail = True
    with pytest.raises(RuntimeError, match="^Не удалось обновить баланс API: DeepSeek$"):
        llm_balances.refresh_if_due(accounts.replace(day=3))
    failed, kimi = llm_balances.site_view()
    assert failed == {**first, "failed": True}
    assert kimi["checked_label"] == "03.12 19:30"
    llm_balances.refresh_if_due(accounts.replace(day=3))
    monkeypatch.delenv("DEEPSEEK_API_KEY")
    assert llm_balances.site_view() == [kimi]


def test_balances_are_off_by_default_even_with_api_keys(accounts, monkeypatch):
    monkeypatch.delenv("LLM_BALANCES_ENABLED")
    monkeypatch.setattr(httpx, "get", lambda *a, **k: pytest.fail("Запрос при выключенной интеграции"))
    db.set_state("llm_balance:deepseek", {"amounts": [{"amount": "4", "currency": "USD"}]})
    llm_balances.refresh_if_due(accounts)
    assert llm_balances.site_view() == []


def test_glm_reads_international_balance_with_separate_key(accounts, monkeypatch):
    for key in ("DEEPSEEK_API_KEY", "KIMI_API_KEY"):
        monkeypatch.delenv(key)
    monkeypatch.setenv("GLM_API_KEY", "fake-model-key")
    assert llm_balances.site_view(accounts) == []

    requests_seen = []

    def get(url, **opts):
        requests_seen.append(opts["headers"]["Authorization"])
        assert url == "https://api.z.ai/api/biz/account/query-customer-account-report"
        assert not opts["follow_redirects"]
        if provider_down or opts["headers"]["Authorization"] == "Bearer fake-rotated-key":
            return httpx.Response(200, json={"code": 1001, "success": False})
        return httpx.Response(200, json={"code": 200, "success": True, "data": {"availableBalance": "5.00"}})

    monkeypatch.setattr(httpx, "get", get)
    monkeypatch.setenv("GLM_BALANCE_API_KEY", "fake-balance-key")
    provider_down = False
    llm_balances.refresh_if_due(accounts)
    llm_balances.refresh_if_due(accounts.replace(hour=21))
    row, = llm_balances.site_view(accounts)
    assert row["label"] == "GLM" and row["checked_label"] == "02.12 19:30"
    assert row["amounts"] == [{"amount": "5.00", "currency": "USD"}]
    assert requests_seen == ["Bearer fake-balance-key"]

    provider_down = True
    next_day = accounts + timedelta(days=1)
    with pytest.raises(RuntimeError, match="Не удалось обновить баланс API: GLM"):
        llm_balances.refresh_if_due(next_day)
    failed, = llm_balances.site_view(next_day)
    assert failed == {**row, "failed": True}
    provider_down = False

    monkeypatch.setenv("GLM_BALANCE_API_KEY", "fake-rotated-key")
    with pytest.raises(RuntimeError, match="Не удалось обновить баланс API: GLM"):
        llm_balances.refresh_if_due(next_day)
    row, = llm_balances.site_view(next_day)
    assert row["amounts"] == [] and row["failed"]
    assert requests_seen[-1] == "Bearer fake-rotated-key"


def test_routerai_balance_and_token_rotation(accounts, monkeypatch):
    for env_key in ("DEEPSEEK_API_KEY", "KIMI_API_KEY"):
        monkeypatch.delenv(env_key)
    monkeypatch.setenv("ROUTERAI_API_KEY", "model-key")
    assert llm_balances.site_view() == []
    monkeypatch.setenv("ROUTERAI_MCP_TOKEN", "rmcp_first")
    monkeypatch.setenv("ROUTERAI_MCP_EXPIRES_ON", "2027-03-02")
    calls = []

    def handle(request):
        assert request.url.host == "routerai.ru"
        assert b'"name":"get_balance"' in request.content
        calls.append(request.headers["Authorization"])
        if calls[-1] == "Bearer rmcp_second":
            return httpx.Response(401)
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              text='data: {"id":1,"result":{"structuredContent":{"balance_rub":12.34}}}\n\n')

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(httpx, "stream", client.stream)
        llm_balances.refresh_if_due(accounts)
        llm_balances.refresh_if_due(accounts)
        row, = llm_balances.site_view(accounts)
        assert row["amounts"] == [{"amount": "12.34", "currency": "₽"}]
        assert row["token_days"] == 90
        expiry = accounts.replace(year=2027, month=3)
        assert llm_balances.site_view(expiry)[0]["renew_token"]
        assert llm_balances.site_view(expiry + timedelta(days=1))[0]["amounts"] == []
        monkeypatch.setenv("ROUTERAI_MCP_TOKEN", "rmcp_second")
        assert llm_balances.site_view(accounts)[0]["amounts"] == []
        with pytest.raises(RuntimeError, match="RouterAI$"):
            llm_balances.refresh_if_due(accounts)
        assert llm_balances.site_view(accounts)[0]["failed"]
        assert llm_balances.site_view(accounts)[0]["renew_token"]
    assert calls == ["Bearer rmcp_first", "Bearer rmcp_second"]


def test_routerai_reminder_follows_the_token_across_rotation(accounts, monkeypatch):
    day = accounts.replace(year=2027, month=3, hour=9)
    for env_key in ("DEEPSEEK_API_KEY", "KIMI_API_KEY"):
        monkeypatch.delenv(env_key)
    monkeypatch.setenv("ROUTERAI_MCP_TOKEN", "rmcp_first")
    monkeypatch.setenv("ROUTERAI_MCP_EXPIRES_ON", day.date().isoformat())
    monkeypatch.setattr(llm_balances, "_routerai_amount", lambda url, key: "42")
    sent = []

    def send(text):
        sent.append(text)
        return len(sent) >= 2

    monkeypatch.setattr(tg_notifier, "send_telegram_text", send)
    llm_balances.refresh_if_due(accounts)
    llm_balances.remind_routerai_token(accounts)
    llm_balances.remind_routerai_token(day.replace(hour=8))
    assert not sent
    with pytest.raises(RuntimeError, match="отправить напоминание"):
        llm_balances.remind_routerai_token(day)
    llm_balances.remind_routerai_token(day.replace(hour=10))
    llm_balances.remind_routerai_token(day.replace(hour=11))
    assert len(sent) == 2
    assert llm_balances.site_view(day)[0]["renew_token"]

    monkeypatch.setenv("ROUTERAI_MCP_TOKEN", "rmcp_replacement")
    llm_balances.remind_routerai_token(day)
    llm_balances.refresh_if_due(day)
    replacement, = llm_balances.site_view(day)
    assert not replacement["renew_token"] and replacement["token_days"] == 90
    llm_balances.remind_routerai_token(day)
    llm_balances.remind_routerai_token(day + timedelta(days=89))
    assert len(sent) == 2
    llm_balances.remind_routerai_token(day + timedelta(days=90))
    llm_balances.remind_routerai_token(day + timedelta(days=91))
    assert len(sent) == 3


def test_routerai_rotated_token_transient_error_does_not_mark_renew(accounts, monkeypatch):
    for env_key in ("DEEPSEEK_API_KEY", "KIMI_API_KEY"):
        monkeypatch.delenv(env_key)
    monkeypatch.setenv("ROUTERAI_MCP_TOKEN", "rmcp_old")
    monkeypatch.setenv("ROUTERAI_MCP_EXPIRES_ON", accounts.date().isoformat())
    db.set_state("llm_balance:routerai", {
        "token_hash": "old-hash",
        "expires_on": (accounts.date() - timedelta(days=1)).isoformat(),
        "token_rejected": True,
    })
    monkeypatch.setenv("ROUTERAI_MCP_TOKEN", "rmcp_new")
    monkeypatch.delenv("ROUTERAI_MCP_EXPIRES_ON", raising=False)
    monkeypatch.setattr(llm_balances, "_routerai_amount", lambda url, key: (_ for _ in ()).throw(httpx.ConnectError("temp")))
    with pytest.raises(RuntimeError, match="RouterAI$"):
        llm_balances.refresh_if_due(accounts)
    row, = llm_balances.site_view(accounts)
    assert row["failed"] is True
    assert row["renew_token"] is False

