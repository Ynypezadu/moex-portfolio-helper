"""Регрессии изоляции тестового окружения (R10) и локального отказа расчёта покупок (R09)."""
from __future__ import annotations

import os
import urllib.request
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient


def test_r10_importing_test_app_does_not_pollute_shared_modules():
    """Импорт test_app.py не подменяет общие функции на уровне модуля."""
    import agent_brain
    import app as app_module
    import market_history
    import moex_client
    import test_app
    import trades

    assert agent_brain._client is not test_app._no_real_llm
    for fn in (
        market_history._fetch_dividends,
        moex_client.get_lot_info,
        app_module.get_key_rate,
        trades.get_index_value,
        agent_brain._client,
    ):
        assert getattr(fn, "__name__", "") != "<lambda>"
        assert getattr(fn, "__module__", "") != "test_app"


def test_r10_database_isolation_first():
    """Каждый тест стартует на чистой временной БД, а не на общей базе сессии или рабочей agent.db."""
    import db

    prod_db = Path(db.__file__).resolve().with_name("agent.db")
    assert Path(db.DB_PATH).resolve() != prod_db
    assert db.get_state("desk_qa_isolation_sentinel") is None
    assert db.get_portfolio() == []

    db.set_state("desk_qa_isolation_sentinel", {"from": "first"})
    db.save_portfolio([{
        "isin": "RU000R10ISO1",
        "name": "Изоляция 1",
        "sec_type": "stock",
        "quantity": 1,
        "currency": "RUB",
        "value_rub": 100.0,
    }])
    assert db.get_state("desk_qa_isolation_sentinel") == {"from": "first"}


def test_r10_database_isolation_second():
    """Изменения из соседнего теста не протекают в другой тест независимо от порядка запуска."""
    import db

    prod_db = Path(db.__file__).resolve().with_name("agent.db")
    assert Path(db.DB_PATH).resolve() != prod_db
    assert db.get_state("desk_qa_isolation_sentinel") is None
    assert db.get_portfolio() == []

    db.set_state("desk_qa_isolation_sentinel", {"from": "second"})
    assert db.get_state("desk_qa_isolation_sentinel") == {"from": "second"}


def test_r10_external_network_blocked_while_mock_and_testclient_work(monkeypatch):
    """Сеть заблокирована в conftest.py, при этом MockTransport и TestClient работают."""
    import app as app_module

    assert os.environ.get("AUTEMN_TG_DRY") == "1"
    assert os.environ.get("AUTEMN_OFFLINE") == "1"
    assert os.environ.get("BYBIT_BALANCE_ENABLED") == "0"

    with pytest.raises(RuntimeError, match="запрещён"):
        httpx.get("https://example.com/")

    with pytest.raises(RuntimeError, match="запрещён"):
        urllib.request.urlopen("https://example.com/")

    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, text="ok"))) as mock_client:
        resp = mock_client.get("https://example.com/")
        assert resp.status_code == 200 and resp.text == "ok"

    monkeypatch.setattr(app_module, "auth_dependency", lambda request: None)
    client = TestClient(app_module.app, raise_server_exceptions=True)
    page = client.get("/")
    assert page.status_code == 200


def test_r09_internal_type_error_in_site_buy_suggestions_fails_closed_without_retry(monkeypatch):
    """Внутренний TypeError в site_buy_suggestions не повторяет упрощённый вызов и скрывает исполнимые покупки."""
    import app as app_module
    import db

    monkeypatch.setattr(app_module, "auth_dependency", lambda request: None)
    db.upsert_account({
        "account_id": db.DEFAULT_ACCOUNT_ID,
        "account_type": "broker",
        "label": "БС",
        "cash_rub": 50_000.0,
        "cash_rub_only": 50_000.0,
        "report_date": "2026-12-14",
    })
    db.set_state("account", {"cash_rub": 50_000.0, "report_date": "2026-12-14"})
    db.save_portfolio([{
        "isin": "SU26238RMFS4",
        "secid": "SU26238RMFS4",
        "name": "ОФЗ 26238",
        "sec_type": "bond",
        "quantity": 100,
        "currency": "RUB",
        "report_price": 100.0,
        "live_price": 100.0,
        "value_rub": 100_000.0,
    }])

    monkeypatch.setattr(
        app_module.bond_swap,
        "merged_view",
        lambda **kw: {
            "rows": [{
                "id": 1,
                "status": "shown",
                "kind": "pick",
                "isin": "RU000R09HIDE",
                "secid": "R09HIDE",
                "name": "СкрытаяОблигацияR09",
                "quantity": 10,
                "price_limit": 100.0,
                "cost_rub": 10_000.0,
                "yield_pct": 18.0,
                "rating": "AA",
                "details": {"kind": "corp", "no": 1},
            }],
            "sources": [],
            "fx_cash_lines": [],
            "note": None,
        },
    )

    calls: list[int] = []

    def broken_buy_suggestions(*args, **kwargs):
        calls.append(1)
        raise TypeError("internal calculation error")

    monkeypatch.setattr(app_module.target_portfolio, "site_buy_suggestions", broken_buy_suggestions)

    client = TestClient(app_module.app, raise_server_exceptions=True)
    resp = client.get("/")
    assert resp.status_code == 200
    assert calls == [1]
    assert "Не удалось проверить план покупок." in resp.text
    assert "СкрытаяОблигацияR09" not in resp.text
