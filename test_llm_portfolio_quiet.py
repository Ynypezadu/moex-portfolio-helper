"""2026-11-19: советы нейросети по портфелю — тихо, пока живые итоги не доказали пользу."""
import pytest

import agent_brain
import learning
import news_forms


def _idea(**kw):
    base = {"signal_type": "llm_portfolio", "probability": 0.9, "action": "Продать", "source_type": "portfolio_alert"}
    base.update(kw)
    return base


def test_llm_portfolio_hidden_until_proven(monkeypatch):
    monkeypatch.setattr(learning, "signal_status", lambda s: learning.STATUS_TESTING)
    assert not learning.should_show(_idea())
    monkeypatch.setattr(learning, "signal_status", lambda s: learning.STATUS_WORKS)
    assert learning.should_show(_idea())
    assert not learning.should_show(_idea(probability=0.3))


def test_protective_signals_still_shown(monkeypatch):
    monkeypatch.setattr(learning, "signal_status", lambda s: learning.STATUS_TESTING)
    for sig in ("bond_credit_stress", "bond_offer", "issuer_news", "bond_exchange_flag"):
        assert learning.should_show({"signal_type": sig})
    assert learning.should_show({"source_type": "portfolio_alert", "action": "Продать: дефолт"})


def test_llm_portfolio_disabled_by_default(monkeypatch):
    assert agent_brain.LLM_PORTFOLIO_ENABLED is False
    calls = []
    monkeypatch.setattr(agent_brain.db, "get_state", lambda k: None)
    monkeypatch.setattr(agent_brain.db, "set_state", lambda k, v: None)
    monkeypatch.setattr(agent_brain, "_portfolio_context", lambda: ([], {}, [], [], []))
    monkeypatch.setattr(agent_brain, "_llm_available", lambda: True)
    monkeypatch.setattr(agent_brain, "_call_llm_json", lambda *a, **k: calls.append(1) or [])
    monkeypatch.setattr(agent_brain, "_fallback_health", lambda *a: [{"signal_type": "bond_credit_stress", "action": "x"}])
    monkeypatch.setattr(agent_brain, "_attach_entry_prices", lambda adv, *a: adv)
    out = agent_brain.analyze_portfolio_health()
    assert calls == []
    assert [a["signal_type"] for a in out["advice"]] == ["bond_credit_stress"]


@pytest.mark.parametrize("status, paused", [("проверяем", False), ("работает", True)])
def test_health_saves_llm_advice_quietly_and_keeps_fallback(monkeypatch, status, paused):
    saved = []
    monkeypatch.setattr(agent_brain, "LLM_PORTFOLIO_ENABLED", True)
    monkeypatch.setattr(agent_brain.db, "get_state", lambda k: None)
    monkeypatch.setattr(agent_brain.db, "set_state", lambda k, v: None)
    monkeypatch.setattr(agent_brain, "_portfolio_context", lambda: ([], {}, [], [], []))
    monkeypatch.setattr(agent_brain, "_llm_available", lambda: True)
    monkeypatch.setattr(agent_brain, "_build_health_prompt", lambda *a: "p")
    monkeypatch.setattr(agent_brain, "_call_llm_json", lambda *a, **k: [
        {"action": "Продать", "ticker_or_isin": "X", "probability": 0.9, "horizon_days": 10}])
    monkeypatch.setattr(agent_brain, "_link_news", lambda *a: None)
    monkeypatch.setattr(agent_brain, "_save_quiet_advice", lambda adv, *a: saved.extend(adv))
    monkeypatch.setattr(agent_brain, "_second_check", lambda *a: (_ for _ in ()).throw(AssertionError("critic called")))
    monkeypatch.setattr(agent_brain, "_fallback_health", lambda *a: [{"signal_type": "bond_credit_stress", "action": "x"}])
    monkeypatch.setattr(agent_brain, "_attach_entry_prices", lambda adv, *a: adv)
    monkeypatch.setattr(learning, "signal_status", lambda s: status)
    monkeypatch.setattr(learning, "breaker_status", lambda s: {"paused": paused})
    out = agent_brain.analyze_portfolio_health()
    assert len(saved) == 1 and saved[0]["signal_type"] == "llm_portfolio"
    assert [a["signal_type"] for a in out["advice"]] == ["bond_credit_stress"]


def test_news_forms_no_geopolitics_pool():
    assert not hasattr(news_forms, "fetch_geopolitics_and_macro")
