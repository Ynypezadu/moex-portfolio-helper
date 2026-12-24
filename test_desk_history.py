"""Короткие тесты для L07, L09–L13 (история, обучение и книга пользы). Без сети и реальной БД."""
from __future__ import annotations

import pytest

import benefit_book as bb
import db
import learning

FUND = [("2026-11-09", 100.00), ("2026-11-10", 100.04), ("2026-11-11", 100.08),
        ("2026-11-12", 100.12), ("2026-11-13", 100.16)]
TODAY = "2026-11-13"


def _trade(**kw):
    base = {"id": 1, "name": "ЛУКОЙЛ", "secid": "LKOH", "sec_type": "stock", "direction": 1,
            "entry_price": 100.0, "last_price": 105.0, "exit_price": 105.0,
            "opened_at": "2026-10-02T08:00:00+00:00", "updated_at": "2026-10-12T18:00:00+00:00",
            "closed_at": "2026-10-12T18:00:00+00:00", "status": "closed", "amount_rub": 10_000.0,
            "signal_type": "div_rally"}
    return {**base, **kw}


def test_l11_historical_rate_no_current_substitution():
    # Текущая ставка без даты не подставляется, отсутствие расчёта не заменяется нулём
    book = bb.build({"trades": [_trade()], "fund": [], "rate_pct": 16.0}, "2026-12-14")
    row = book["real"][0]
    assert row["n"] == 0 and row["skipped"] == 1
    assert row["result_rub"] is None and row["fund_rub"] is None and row["diff_rub"] is None

    # Исторический ряд: смена будущей/текущей ставки не меняет прошлый период
    b1 = bb.build({"trades": [_trade()], "fund": [], "rate_series": [("2026-10-01", 21.0), ("2026-12-01", 14.0)]}, "2026-12-14")
    b2 = bb.build({"trades": [_trade()], "fund": [], "rate_series": [("2026-10-01", 21.0), ("2026-12-01", 8.0)]}, "2026-12-14")
    assert b1["real"][0]["fund_rub"] == b2["real"][0]["fund_rub"] == pytest.approx(10_000 * 21.0 * 10 / 365 / 100, abs=0.02)
    assert bb.fund_pct([], "2026-10-02", "2026-10-12", rate_series=[("2026-12-01", 14.0)]) == (None, "none")

    # Смена ставки внутри периода интегрируется по дням
    pct, basis = bb.fund_pct([], "2026-10-01", "2026-10-11", rate_series=[("2026-10-01", 20.0), ("2026-10-06", 16.0)])
    assert basis == "rate" and pct == pytest.approx((20.0 * 5 + 16.0 * 5) / 365)


def test_l11_gather_keeps_old_period_when_latest_regime_changes(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "l11.db")
    idea1 = db.save_idea("LKOH", "🟢 КУПИТЬ", "19 дн.", "", "", source_type="market_idea", entry_price=100.0,
                         name="ЛУКОЙЛ", sec_type="stock", secid="LKOH", signal_type="div_rally", direction=1,
                         horizon_days=19, benchmark="IMOEX", in_stats=1, regime='{"key_rate": 21.0}')
    tid = db.open_trade({"idea_id": idea1, "isin": "LKOH", "secid": "LKOH", "sec_type": "stock", "name": "ЛУКОЙЛ",
                         "direction": 1, "entry_price": 100.0, "benchmark": "IMOEX", "bench_entry": 2500.0,
                         "target_pct": None, "horizon_days": 19, "quantity": 100, "amount_rub": 10_000.0, "stop_pct": None})
    with db.get_conn() as conn:
        conn.execute("UPDATE sent_ideas SET created_at = ? WHERE id = ?", ("2026-10-01T10:00:00+00:00", idea1))
        conn.execute("UPDATE user_trades SET opened_at = ?, closed_at = ?, status = 'closed', exit_price = 105.0 WHERE id = ?",
                     ("2026-10-02T10:00:00+00:00", "2026-10-12T10:00:00+00:00", tid))

    b1 = bb.build(bb.gather("2026-12-14", refresh_bars=False), "2026-12-14")
    idea2 = db.save_idea("SBER", "🟢 КУПИТЬ", "19 дн.", "", "", source_type="market_idea", entry_price=250.0,
                         name="Сбер", sec_type="stock", secid="SBER", signal_type="div_rally", direction=1,
                         horizon_days=19, benchmark="IMOEX", in_stats=1, regime='{"key_rate": 12.0}')
    with db.get_conn() as conn:
        conn.execute("UPDATE sent_ideas SET created_at = ? WHERE id = ?", ("2026-12-14T10:00:00+00:00", idea2))

    assert db.get_latest_regime()["key_rate"] == 12.0
    b2 = bb.build(bb.gather("2026-12-14", refresh_bars=False), "2026-12-14")
    assert b1["real"][0]["fund_rub"] == b2["real"][0]["fund_rub"] == pytest.approx(57.53, abs=0.02)


def test_l12_versions_and_short_borrow_explicitly_labeled(monkeypatch):
    monkeypatch.setattr(learning, "current_rule_rev", lambda _sig: "v2")
    i1 = {"name": "ЛУКОЙЛ", "signal_type": "div_gap_short", "source_type": "shadow_hypothesis",
          "direction": -1, "rule_rev": "v1", "entry_date": "2026-11-10", "eval_date": "2026-11-12",
          "bench_return_pct": 1.0, "excess_pct": 0.5}
    i2 = {**i1, "name": "Сбер", "rule_rev": "v2"}

    all_b = bb.build({"ideas": [i1, i2], "fund": FUND}, TODAY)
    row_all = all_b["paper"][0]
    assert all_b["versions_scope"] == "all_versions" and row_all["n"] == 2
    assert row_all["rule_revs"] == ["v1", "v2"] and row_all["scope"] == "all_versions"
    assert any("все версии правил: v1, v2" in n for n in row_all["notes"])
    assert any("13%" in n for n in row_all["notes"])

    cur_b = bb.build({"ideas": [i1, i2], "fund": FUND}, TODAY, current_only=True)
    row_cur = cur_b["paper"][0]
    assert cur_b["versions_scope"] == "current_rule" and row_cur["n"] == 1
    assert row_cur["rule_revs"] == ["v2"] and any("текущее правило: v2" in n for n in row_cur["notes"])

    real_short = _trade(direction=-1, exit_price=97.0, last_price=97.0, opened_at="2026-11-11T08:00:00+00:00",
                        closed_at="2026-11-12T18:00:00+00:00", signal_type="llm_market", rule_rev="v2")
    real_row = bb.build({"trades": [real_short], "fund": FUND}, TODAY)["real"][0]
    assert real_row["rule_revs"] == ["v2"] and any("20%" in n for n in real_row["notes"])


def test_l13_thesis_costs_and_unfinished_not_open_or_zero():
    done = {"llm_model": "astra", "mode": "dry", "name": "Сбер", "entry_date": "2026-11-10",
            "rules_exit_date": "2026-11-13", "rules_ret_pct": 2.5, "status": "passed"}
    still_open = {**done, "rules_exit_date": None, "rules_ret_pct": None}
    unfinished = {**done, "mode": "live", "status": "shown", "rules_ret_pct": None}

    book = bb.build({"theses": [done, still_open, unfinished], "fund": FUND}, TODAY)
    by_key = {r["key"]: r for r in book["paper"]}

    dry = by_key["weekly_thesis:dry"]
    assert dry["n"] == 1 and dry["result_rub"] == pytest.approx(200.0)   # 2,5% − 0,5% (как weekly_thesis.COSTS_PCT)
    assert any("ещё идёт срок: 1" in n for n in dry["notes"])
    assert any("0.5 п.п." in n for n in dry["notes"])

    live = by_key["weekly_thesis:live"]
    assert live["n"] == 0 and live["skipped"] == 1
    assert live["result_rub"] is None and live["fund_rub"] is None and live["diff_rub"] is None
    assert any("незавершённый расчёт" in n for n in live["notes"])
    assert not any("ещё идёт срок" in n for n in live["notes"])


def test_l07_l09_l10_learning_guards():
    days = ["2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05", "2026-11-06"]
    events = [("2026-11-02", 1.0), ("2026-11-05", 3.0)]
    assert learning.cluster_cases(events, 9, days, event_horizons=[1, 1]) == [1.0, 3.0]
    assert learning.cluster_cases(events, 9, days, event_horizons=[20, 20]) == [2.0]

    entry, exit_ = {"trade_date": "2026-11-02", "tr": 100.0}, {"trade_date": "2026-11-05", "tr": 105.0}
    assert learning.check_eval_window(entry, exit_, [{"trade_date": "2026-11-02", "tr": 10.0}], 2) == (None, "benchmark_date_mismatch")
    assert learning.check_eval_window(entry, {"trade_date": "2026-12-30", "tr": 105.0},
                                      [{"trade_date": "2026-11-02", "tr": 10.0}, {"trade_date": "2026-12-30", "tr": 11.0}], 2) == (None, "calendar_gap")

    assert learning._bond_currency_unknown({"sec_type": "bond"}) is True
    clean, degraded = learning.live_results_clean([
        {"id": 1, "eval_quality": learning.EVAL_QUALITY_COMPLETE},
        {"id": 2, "eval_quality": learning.EVAL_QUALITY_MISSING_DIVS},
    ])
    assert len(clean) == 1 and len(degraded) == 1
