"""Регрессионные тесты оптимизаций (аудит 06.12.2026)."""
from __future__ import annotations

from fastapi.testclient import TestClient
import pytest

import agent_brain
import app
import db
import learning
import ratings
from tg_notifier import DEFAULT_MARK


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "opt.db")
    db.init_db()


def test_knowledge_rows_signal_filter_matches_full():
    full = {r["signal_type"]: r for r in learning.knowledge_rows()}
    keep = {"div_rally", "imoex_rebalance", "broker_idea"}
    filtered = {r["signal_type"]: r for r in learning.knowledge_rows(signal_types=keep)}
    assert set(filtered) <= keep
    for k, row in filtered.items():
        assert row == full[k]


def test_get_defaulted_isins_matches_single_checks():
    items = [
        {"isin": "RU000DEF0001", "name": "Глубокий дефолт", "sec_type": "bond", "quantity": 1, "currency": "RUB", "live_price": 15.0, "report_price": 15.0},
        {"isin": "RU000DEF0002", "name": "Дефолт с карточкой", "sec_type": "bond", "quantity": 1, "currency": "RUB", "live_price": 45.0, "report_price": 45.0},
        {"isin": "RU000DEF0003", "name": "Просадка без карточки", "sec_type": "bond", "quantity": 1, "currency": "RUB", "live_price": 45.0, "report_price": 45.0},
        {"isin": "RU000DEF0004", "name": "Нормальная", "sec_type": "bond", "quantity": 1, "currency": "RUB", "live_price": 95.0, "report_price": 95.0},
    ]
    db.save_portfolio(items)
    db.save_idea("RU000DEF0002", "🔴 Продать", "10", "10", f"Эмитент {DEFAULT_MARK}", source_type="portfolio_alert", isin="RU000DEF0002")

    batch = db.get_defaulted_isins(items)
    assert batch == {"RU000DEF0001", "RU000DEF0002"}
    for it in items:
        assert (it["isin"] in batch) == db.is_defaulted_bond(it["isin"])


def test_has_bond_card_and_emitter_title():
    assert not db.has_bond_card("RU000CARD001", "CARD001")
    assert db.get_emitter_title("CARD001") is None
    db.save_bond_card("CARD001", "RU000CARD001", {"SECID": "CARD001"}, emitter_title="ООО Ромашка")
    assert db.has_bond_card("RU000CARD001", None)
    assert db.has_bond_card(None, "CARD001")
    assert db.get_emitter_title("CARD001") == "ООО Ромашка"


def test_jinja_template_cached_and_gzip_enabled(monkeypatch):
    t1 = app.templates.env.get_template("index.html")
    t2 = app.templates.env.get_template("index.html")
    assert t1 is t2

    monkeypatch.setattr(app, "DASHBOARD_PASSWORD", "")
    client = TestClient(app.app)
    r = client.get("/", headers={"Accept-Encoding": "gzip"})
    assert r.status_code == 200
    assert r.headers.get("content-encoding") == "gzip"


def test_generate_market_ideas_early_exit_no_network(monkeypatch):
    monkeypatch.setattr(agent_brain, "llm_market_ideas_enabled", lambda: False)
    monkeypatch.setattr(agent_brain, "formal_price_signals_enabled", lambda: False)
    monkeypatch.setattr(agent_brain, "fetch_market_movers", lambda: (_ for _ in ()).throw(AssertionError("network call")))
    monkeypatch.setattr(agent_brain, "fetch_russian_market_news", lambda *a, **k: (_ for _ in ()).throw(AssertionError("network call")))
    assert agent_brain.generate_market_ideas() == []


def test_ratings_plain_text_equivalence():
    html_page = "<div><h1>Кредитный рейтинг</h1><p>АКРА ruAA- &nbsp; Эксперт РА ruA+</p></div>"
    plain = ratings._plain(html_page)
    assert ratings.parse(html_page) == ratings.parse(html_page, text=plain) == {"АКРА": "AA-", "Эксперт РА": "A+"}
    assert ratings.has_block(html_page) == ratings.has_block(html_page, text=plain) is True
    assert ratings.unrecognized(html_page) == ratings.unrecognized(html_page, text=plain) == []
    assert ratings._alive(html_page) == ratings._alive(html_page, text=plain) is True


def test_merged_view_with_precomputed_swap_and_blocker_matches_default():
    import bond_picker as bp
    import bond_swap as bs

    today = bp.today_msk()
    today_iso = today.isoformat()
    db.save_bond_picks([{
        "run_id": today_iso, "kind": "pick", "isin": "RU000OPT0001", "secid": "OPT1",
        "name": "Тест Облигация 1", "quantity": 5, "price_limit": 100.0,
        "cost_rub": 5_000.0, "yield_pct": 18.5, "details": {"kind": "corp", "rating": "AA"},
    }])
    db.set_state(bs.STATE_VIEW, {
        "as_of": today_iso,
        "swaps": [],
        "sells": [],
        "kept": [],
    })
    blocked = bs.site_purchase_blocker(today)
    sv = bs.site_view(blocked=blocked)
    merged_pre = bs.merged_view(swap_view=sv, blocked=blocked)
    merged_def = bs.merged_view()
    assert merged_pre is not None and merged_pre.get("rows")
    assert merged_pre == merged_def
