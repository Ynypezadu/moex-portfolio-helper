"""Проверки опциональной плитки Bybit без сети и без ключей пользователя."""

import hashlib
import hmac
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

import bybit_balance
import db


@pytest.fixture
def bybit(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "agent.db")
    db.init_db()
    monkeypatch.setenv("BYBIT_BALANCE_ENABLED", "1")
    monkeypatch.setenv("BYBIT_API_KEY", "fake-bybit-key")
    monkeypatch.setenv("BYBIT_SECRET", "fake-bybit-secret")
    monkeypatch.setenv("AUTEMN_OFFLINE", "0")
    return datetime(2026, 12, 2, 20, 7, tzinfo=ZoneInfo("Asia/Yekaterinburg"))


def test_daily_snapshot_reads_signed_quote_only(bybit, monkeypatch):
    seen = []
    client = httpx.Client

    def reply(request):
        seen.append((request.url.path, request.url.query))
        assert request.method == "GET" and request.url.host == "api.bybit.com"
        headers = request.headers
        payload = (headers["x-bapi-timestamp"] + "fake-bybit-key" + "5000").encode() + request.url.query
        assert headers["x-bapi-sign"] == hmac.new(b"fake-bybit-secret", payload, hashlib.sha256).hexdigest()
        if request.url.path == "/v5/user/query-api":
            data = {"isMaster": True, "readOnly": 1}
        elif request.url.path == "/v5/asset/transfer/query-account-coins-balance":
            data = {"balance": [{"coin": "USD", "walletBalance": "100.100", "transferBalance": "90"},
                                {"coin": "BOME", "walletBalance": "0.0003"},
                                {"coin": "USDT", "walletBalance": "0"}]}
        else:
            data = {"stat": 0, "quoteTotal": "0", "total": "987", "list": [{"stat": 0, "uid": 42}]}
        return httpx.Response(200, json={"retCode": 0, "result": data})

    monkeypatch.setattr(httpx, "Client", lambda **kw: client(**kw, transport=httpx.MockTransport(reply)))
    bybit_balance.refresh_if_due(bybit)
    bybit_balance.refresh_if_due(bybit.replace(hour=21))
    view = bybit_balance.site_view()
    assert view["amount"] == "0" and view["checked_at"] == bybit.isoformat() and not view["failed"]
    assert view["funding"] == [{"amount": "100.1", "currency": "USD"}]
    assert not view["funding_failed"]
    assert seen == [("/v5/user/query-api", b""), ("/v5/asset/total-members-assets", b"coin=USDT"),
                    ("/v5/asset/transfer/query-account-coins-balance", b"accountType=FUND")]
    assert "fake-bybit" not in str(db.get_state("bybit_balance"))


def test_partial_balance_preserves_last_good_snapshot(bybit, monkeypatch):
    def reply(client, key, secret, path, **params):
        if path == "/v5/user/query-api":
            return {"isMaster": True, "readOnly": 1}
        if path == "/v5/asset/transfer/query-account-coins-balance":
            if wallet_error:
                raise httpx.TimeoutException("Funding timeout")
            return {"balance": []}
        return {"stat": 0, "quoteTotal": "52", "list": [{"stat": 0, "items": [{"stat": int(partial)}]}]}

    monkeypatch.setattr(bybit_balance, "_get", reply)
    partial = False
    wallet_error = False
    bybit_balance.refresh_if_due(bybit)
    first = bybit_balance.site_view()
    partial = True
    with pytest.raises(RuntimeError, match="неполную оценку"):
        bybit_balance.refresh_if_due(bybit.replace(day=3))
    view = bybit_balance.site_view()
    assert view["amount"] == first["amount"] and view["checked_at"] == first["checked_at"] and view["failed"]
    assert view["funding"] == []
    bybit_balance.refresh_if_due(bybit.replace(day=3))
    partial, wallet_error = False, True
    with pytest.raises(RuntimeError, match="кошелёк: TimeoutException"):
        bybit_balance.refresh_if_due(bybit.replace(day=4))
    view = bybit_balance.site_view()
    assert view["checked_at"] == bybit.replace(day=4).isoformat() and not view["failed"]
    assert view["funding"] == [] and view["funding_failed"]
    monkeypatch.setenv("BYBIT_API_KEY", "other-account")
    assert bybit_balance.site_view()["amount"] is None


def test_funding_refreshes_after_upgrade_without_requerying_total(bybit, monkeypatch):
    key_hash, _ = bybit_balance._snapshot("fake-bybit-key")
    db.set_state("bybit_balance", {"key_hash": key_hash, "amount": "14", "failed": False,
                                   "checked_at": bybit.isoformat(), "attempt_date": bybit.date().isoformat()})

    def reply(client, key, secret, path, **params):
        if path == "/v5/user/query-api":
            return {"isMaster": True, "readOnly": 1}
        assert path == "/v5/asset/transfer/query-account-coins-balance"
        return {"balance": [{"coin": "USD", "walletBalance": "1000.000"}]}

    monkeypatch.setattr(bybit_balance, "_get", reply)
    bybit_balance.refresh_if_due(bybit.replace(hour=21))
    view = bybit_balance.site_view()
    assert view["amount"] == "14" and view["checked_at"] == bybit.isoformat()
    assert view["funding"] == [{"amount": "1000", "currency": "USD"}]
    assert view["checked_label"] == "02.12 20:07"
    assert view["funding_label"] == "02.12 21:07"


def test_read_write_key_is_stopped_before_balance_query(bybit, monkeypatch):
    def reply(client, key, secret, path, **params):
        assert path == "/v5/user/query-api"
        return {"isMaster": True, "readOnly": 0}

    monkeypatch.setattr(bybit_balance, "_get", reply)
    with pytest.raises(RuntimeError, match="только на чтение"):
        bybit_balance.refresh_if_due(bybit)
    assert bybit_balance.site_view()["failed"]


def test_integration_hidden_until_separately_enabled_with_both_keys(bybit, monkeypatch):
    monkeypatch.setattr(bybit_balance, "_read_total", lambda *a: pytest.fail("Запрос без конфигурации"))
    monkeypatch.delenv("BYBIT_BALANCE_ENABLED")
    assert bybit_balance.site_view() is None
    bybit_balance.refresh_if_due(bybit)
    monkeypatch.setenv("BYBIT_BALANCE_ENABLED", "1")
    monkeypatch.delenv("BYBIT_SECRET")
    assert bybit_balance.site_view() is None
    bybit_balance.refresh_if_due(bybit)


def test_twice_daily_slots_and_account_breakdown(bybit, monkeypatch):
    """Bybit обновляется 2 раза в сутки (утро <19:00 и вечер >=19:00 ЕКБ) и отдаёт разбивку по корзинам аккаунта."""
    calls = 0

    def reply(client, key, secret, path, **params):
        nonlocal calls
        if path == "/v5/user/query-api":
            return {"isMaster": True, "readOnly": 1}
        if path == "/v5/asset/transfer/query-account-coins-balance":
            return {"balance": []}
        calls += 1
        return {
            "stat": 0,
            "quoteTotal": "68.2381" if calls == 2 else "65.10",
            "list": [{
                "stat": 0,
                "items": [
                    {"stat": 0, "type": "ACCOUNT_TYPE_BOT", "quoteb": "49.68"},
                    {"stat": 0, "type": "ACCOUNT_TYPE_INVESTMENT", "quoteb": "17.8901"},
                    {"stat": 0, "type": "ACCOUNT_TYPE_UNIFIED", "quoteb": "0.6627"},
                    {"stat": 0, "type": "ACCOUNT_TYPE_FUND", "quoteb": "0.005"},
                ],
            }],
        }

    monkeypatch.setattr(bybit_balance, "_get", reply)
    am_early = bybit.replace(hour=7, minute=20)
    am_noon = bybit.replace(hour=12, minute=0)
    pm_evening = bybit.replace(hour=19, minute=20)
    pm_late = bybit.replace(hour=22, minute=10)

    bybit_balance.refresh_if_due(am_early)
    bybit_balance.refresh_if_due(am_noon)   # тот же утренний слот — не ходим в сеть
    assert calls == 1

    bybit_balance.refresh_if_due(pm_evening)  # вечерний слот >=19:00 — обновляем повторно
    bybit_balance.refresh_if_due(pm_late)     # тот же вечерний слот — кэш
    assert calls == 2

    view = bybit_balance.site_view()
    assert view["amount"] == "68.2381"
    assert view["breakdown"] == {"bot": "49.68", "investment": "17.89", "unified": "0.66"}

