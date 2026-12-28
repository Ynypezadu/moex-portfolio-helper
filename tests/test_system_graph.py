"""Тесты живой схемы устройства агента (system_graph.py, /api/system-graph, кнопка, логотип)."""
from pathlib import Path
import sqlite3

from fastapi.testclient import TestClient
import pytest

import app
import db
import system_graph


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "sg.db")
    monkeypatch.setattr(app, "DASHBOARD_PASSWORD", "sg-test-pass")
    db.init_db()
    c = TestClient(app.app)
    c.auth = ("admin", "sg-test-pass")
    return c


def test_system_graph_static_integrity():
    col_ids = [c["id"] for c in system_graph.COLUMNS]
    assert len(col_ids) == len(set(col_ids)) == 4
    node_ids = [n["id"] for n in system_graph.NODES]
    assert len(node_ids) == len(set(node_ids)) >= 18
    id_set = set(node_ids)

    root = Path(__file__).resolve().parent.parent / "src"
    for n in system_graph.NODES:
        assert n["column"] in col_ids
        for field in ("title", "short", "how", "schedule"):
            assert isinstance(n.get(field), str) and n[field].strip()
        assert isinstance(n.get("modules"), list) and n["modules"]
        for mod in n["modules"]:
            assert (root / mod).exists(), f"missing module path in {n['id']}: {mod}"
        assert callable(n.get("probe"))

    for src, dst, label in system_graph.EDGES:
        assert src in id_set and dst in id_set
        assert src != dst
        assert isinstance(label, str) and label.strip()


def test_normalize_graph_self_heals_broken_inputs():
    cols = [{"id": "sources", "title": "Источники"}, {"id": "core", "title": "Ядро"}, {"id": "core", "title": "Дубль"}]
    nodes = [
        {"id": "a", "column": "unknown_col", "title": "", "state": "bogus", "fact": ""},
        {"id": "a", "column": "sources", "title": "Дубль ID", "state": "active"},
        {"id": "", "column": "sources", "title": "Без ID"},
        {"id": "b", "column": "core", "title": "Узел B", "state": "disabled"},
    ]
    edges = [
        ("a", "b", "связь"),
        ("a", "a", "петля"),
        ("a", "missing", "битое ребро"),
        ("a", "b", "связь"),
    ]
    norm = system_graph.normalize_graph(cols, nodes, edges)
    assert [c["id"] for c in norm["columns"]] == ["sources", "core"]
    assert [n["id"] for n in norm["nodes"]] == ["a", "b"]
    assert norm["nodes"][0]["column"] == "core"
    assert norm["nodes"][0]["state"] == "warn"
    assert norm["nodes"][0]["title"] == "a"
    assert norm["edges"] == [{"from": "a", "to": "b", "label": "связь"}]


def test_build_graph_reflects_live_flags(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "sg-live.db")
    db.init_db()
    monkeypatch.delenv("LLM_MARKET_IDEAS_ENABLED", raising=False)
    monkeypatch.delenv("BYBIT_BALANCE_ENABLED", raising=False)
    monkeypatch.delenv("BYBIT_API_KEY", raising=False)
    monkeypatch.delenv("BYBIT_SECRET", raising=False)

    g1 = system_graph.build_graph()
    by_id1 = {n["id"]: n for n in g1["nodes"]}
    assert by_id1["llm_market"]["state"] == "disabled"
    assert by_id1["iis_signals"]["state"] == "optional_off"
    assert by_id1["bybit"]["state"] == "optional_off"

    monkeypatch.setenv("LLM_MARKET_IDEAS_ENABLED", "1")
    db.upsert_account({"account_id": "IIS1", "account_type": "iis3", "label": "ИИС-3", "report_date": "2026-12-18"})
    monkeypatch.setenv("BYBIT_BALANCE_ENABLED", "1")
    monkeypatch.setenv("BYBIT_API_KEY", "k")
    monkeypatch.setenv("BYBIT_SECRET", "s")
    g2 = system_graph.build_graph()
    by_id2 = {n["id"]: n for n in g2["nodes"]}
    assert by_id2["llm_market"]["state"] == "active"
    assert by_id2["iis_signals"]["state"] == "active"
    assert by_id2["bybit"]["state"] in ("active", "warn")


def test_system_graph_endpoint_and_ui_hooks(client, monkeypatch):
    import benefit_book as book
    db.set_state(book.STATE_KEY, book.build({}, "2026-12-18"))
    anon = TestClient(app.app)
    assert anon.get("/api/system-graph").status_code == 401

    resp = client.get("/api/system-graph")
    assert resp.status_code == 200
    payload = resp.json()
    assert len(payload["columns"]) == 4 and len(payload["nodes"]) >= 18

    opened = []
    real_connect = sqlite3.connect

    def tracked_connect(*args, **kwargs):
        opened.append(str(args[0]))
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", tracked_connect)
    html = client.get("/").text
    assert opened.count(str(db.DB_PATH)) == 1
    assert 'aria-label="Схема"' in html and "openSchemeDialog()" in html
    assert html.index('aria-label="Книга"') < html.index('aria-label="Схема"')
    assert 'id="scheme-dialog"' in html
    assert 'class="brand-stag"' in html
    assert 'var(--brand)' in html and 'var(--crit)' in html and 'var(--lilac)' in html


def test_graph_uses_live_sync_health_and_job_times(client, monkeypatch):
    stamp = "2026-12-18T12:40:00+00:00"
    db.set_state("price_sync", {"quotes_at": stamp, "coverage": {"fresh": 4, "total": 4}})
    seen = []
    def healthy(last_run, quotes_at, **kwargs):
        seen.append(quotes_at)
        return {"level": "good", "text": None}
    monkeypatch.setattr(system_graph.health, "status", healthy)
    nodes = {n["id"]: n for n in client.get("/api/system-graph").json()["nodes"]}
    assert seen == [stamp]
    assert nodes["health_backup"]["fact"] == "Проверки пройдены"
    assert "18.12.2026" in nodes["moex_iss"]["fact"]
    assert "17:40 ЕКБ" in nodes["bond_picker"]["schedule"]
    assert "17:40 ЕКБ" in nodes["bond_swap"]["schedule"]
    assert "13:00 ЕКБ" in nodes["weekly_review"]["schedule"]
    assert "10 мин" in nodes["moex_iss"]["schedule"]
    db.set_state("price_sync", {"quotes_at": stamp, "coverage": {"fresh": 3, "total": 4}})
    assert system_graph._probe_moex_iss()[0] == "warn"


def test_default_filter_ignores_fund_prices(client):
    items = [
        {"sec_type": "stock", "isin": "FUND", "live_price": 2.16},
        {"sec_type": "stock", "isin": "ETF", "live_price": 2.52},
        {"sec_type": "bond", "isin": "BOND", "live_price": 2.52},
        {"sec_type": "eurobond", "isin": "EURO", "live_price": 5},
    ]
    db.save_portfolio([dict(item, name=item["isin"], quantity=1, currency="RUB") for item in items])
    assert db.get_defaulted_isins(items) == {"BOND", "EURO"}
    assert not db.is_defaulted_bond("ETF")
    assert db.is_defaulted_bond("BOND")


def test_bad_graph_metadata_does_not_break_other_nodes(monkeypatch):
    monkeypatch.setattr(system_graph, "NODES", [None, {"id": "test", "modules": "one.py"}])
    monkeypatch.setattr(system_graph, "COLUMNS", [42, "oops"])
    node, = system_graph.build_graph(app.scheduler)["nodes"]
    assert node["column"] == "core" and node["modules"] == ["one.py"]


def test_vtb_probe_avoids_legacy_date_when_iis_has_no_report(monkeypatch):
    monkeypatch.setattr(db, "get_state", lambda key: {"report_date": "2026-12-01"})
    account = {"account_type": "iis3"}
    monkeypatch.setattr(db, "get_accounts", lambda: [account])
    state, fact = system_graph._probe_vtb_reports()
    assert state == "warn" and "ИИС-3" in fact and "БС" not in fact
    account["report_date"] = "2020-01-01"
    assert "устарел" in system_graph._probe_vtb_reports()[1]


def test_weekly_probe_checks_result_after_skip_and_hides_provider_detail(monkeypatch):
    from datetime import datetime, timezone

    now = datetime(2026, 12, 30, 11, tzinfo=timezone.utc)
    monkeypatch.setattr(system_graph.agent_brain, "_llm_available", lambda: True)
    reviews = [{"week": "2026-12-07", "created_at": "2026-12-07T08:01:00+00:00"}]
    monkeypatch.setattr(db, "get_weekly_reviews", lambda limit: reviews)
    db.set_state("task_runs", {"weekly_review": {"status": "skip"}})
    monkeypatch.setattr(db, "get_task_failures", lambda days: [
        {"task": "weekly_review", "at": "2026-12-28T08:01:00+00:00", "text": "truncated: private detail"},
    ])
    level, detail = system_graph._probe_weekly_review(now)
    assert level == "warn" and "07.12.2026" in detail and "оборвался" in detail and "private" not in detail
    reviews[0].update(week="2026-12-28", created_at="2026-12-29T08:01:00+00:00")
    level, detail = system_graph._probe_weekly_review(now)
    assert level == "active" and "29.12.2026" in detail
    monkeypatch.setattr(system_graph.agent_brain, "_llm_available", lambda: False)
    assert system_graph._probe_weekly_review(now)[0] == "optional_off"


def test_first_universe_has_no_history_and_no_previous_results(monkeypatch):
    from datetime import date
    bp = system_graph.bond_picker
    monkeypatch.setenv("BOND_PICKER_ENABLED", "1")
    monkeypatch.setattr(bp, "today_msk", lambda: date(2026, 12, 28))
    assert bp.waiting_for_universe()
    assert "04:15" in system_graph._probe_bond_picker()[1]
    db.set_state("task_runs", {"bond_picker_nightly": {"status": "error"}})
    assert not bp.waiting_for_universe()
    assert system_graph._probe_bond_picker()[0] == "warn"
    db.set_state("task_runs", {})
    for state in ({}, {"date": None, "invalid": True}, {"date": "2026-12-15"}, {"date": "2027-01-01"}):
        db.set_state(bp.STATE_UNIVERSE, state)
        assert not bp.waiting_for_universe() and system_graph._probe_bond_picker()[0] == "warn"
    db.set_state(bp.STATE_UNIVERSE, {"date": "2026-12-28", "ratings_coverage": 1})
    assert system_graph._probe_bond_picker()[0] == "active"
    monkeypatch.setenv("BOND_PICKER_ENABLED", "0")
    monkeypatch.setenv("BOND_SWAP_ENABLED", "0")
    assert not bp.waiting_for_universe()
    assert system_graph._probe_bond_picker()[0] == "disabled"


def test_invalid_nightly_build_does_not_count_as_success(monkeypatch):
    monkeypatch.setattr(app.bond_picker, "nightly", lambda: {"invalid": True})
    monkeypatch.setattr(app, "_send_unsent_to_telegram", lambda: True)
    with pytest.raises(RuntimeError, match="проверку полноты"):
        app._bond_picker_nightly_job()


def test_bad_ratings_coverage_blocks_nightly_success(monkeypatch):
    monkeypatch.setattr(app.bond_picker, "nightly", lambda: {"ratings_coverage": 0.1})
    monkeypatch.setattr(app, "_send_unsent_to_telegram", lambda: True)
    with pytest.raises(RuntimeError, match="проверку полноты"):
        app._bond_picker_nightly_job()


def test_picker_error_surfaces_even_when_market_closed(monkeypatch):
    monkeypatch.setattr(app.bond_swap, "run", lambda **kw: {"status": "not_trading_now"})
    monkeypatch.setattr(app.bond_picker, "run", lambda **kw: {"status": "board_incomplete"})
    assert app._bond_swap_after_upload() == "board_incomplete"
    monkeypatch.setattr(app.bond_picker, "run", lambda **kw: 1 / 0)
    assert app._bond_swap_after_upload() == "picker_error:ZeroDivisionError"
