"""Регрессионные тесты аудита benefit_book (тихие/показанные, статусы сделок, бары облигаций, граничные случаи)."""
from __future__ import annotations

from typing import Any

import pytest

import benefit_book as bb
import db
import learning

FUND = [
    ("2026-11-09", 100.00),
    ("2026-11-10", 100.04),
    ("2026-11-11", 100.08),
    ("2026-11-12", 100.12),
    ("2026-11-13", 100.16),
]
TODAY = "2026-11-13"


def _trade(**kw: Any) -> dict[str, Any]:
    base = {
        "id": 1,
        "name": "ЛУКОЙЛ",
        "secid": "LKOH",
        "sec_type": "stock",
        "direction": 1,
        "entry_price": 100.0,
        "last_price": 103.0,
        "exit_price": None,
        "opened_at": "2026-11-11T07:46:31+00:00",
        "updated_at": "2026-11-12T19:34:35+00:00",
        "closed_at": None,
        "status": "open",
        "amount_rub": 10_000.0,
        "signal_type": "div_rally",
        "basis": "confirmed",
    }
    return {**base, **kw}


def _idea(**kw: Any) -> dict[str, Any]:
    base = {
        "name": "Сбербанк",
        "signal_type": "llm_market",
        "source_type": "shadow_hypothesis",
        "direction": 1,
        "entry_date": "2026-11-10",
        "eval_date": "2026-11-12",
        "bench_return_pct": 1.0,
        "excess_pct": 0.5,
    }
    return {**base, **kw}


def test_portfolio_alert_excluded_from_paper_build_and_gather(tmp_path, monkeypatch):
    alerts = [
        _idea(name="Тревога LLM", source_type="portfolio_alert", signal_type="llm_portfolio", direction=-1),
        _idea(name="Пик акции", source_type="portfolio_alert", signal_type="stock_peak", direction=-1),
    ]
    market = [
        _idea(name="Показанная", source_type="market_idea", signal_type="llm_market", excess_pct=1.0),
        _idea(name="Тихая", source_type="shadow_hypothesis", signal_type="llm_market", excess_pct=0.5),
    ]
    book = bb.build({"ideas": alerts + market, "fund": FUND}, TODAY)
    by_key = {r["key"]: r for r in book["paper"]}
    assert set(by_key) == {"llm:shown", "llm:quiet"}
    assert by_key["llm:shown"]["n"] == 1
    assert by_key["llm:shown"]["items"][0]["name"] == "Показанная"
    assert by_key["llm:quiet"]["n"] == 1

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "book15.db")
    alert_id = db.save_idea(
        "SBER", "🔴 ПРОДАТЬ", "10 дн.", "", "", source_type="portfolio_alert", entry_price=300.0,
        name="Сбер", sec_type="stock", secid="SBER", signal_type="llm_portfolio", direction=-1,
        horizon_days=10, benchmark="IMOEX", in_stats=1,
    )
    assert alert_id is not None
    db.save_journal_evaluation(alert_id, "2026-11-10", "2026-11-12", 295.0, -1.67, 1.0, 2.27, "win", 0.4, eval_quality="complete")

    mkt_id = db.save_idea(
        "LKOH", "🟢 КУПИТЬ", "10 дн.", "", "", source_type="market_idea", entry_price=100.0,
        name="ЛУКОЙЛ", sec_type="stock", secid="LKOH", signal_type="llm_market", direction=1,
        horizon_days=10, benchmark="IMOEX", in_stats=1,
    )
    assert mkt_id is not None
    db.save_journal_evaluation(mkt_id, "2026-11-10", "2026-11-12", 103.0, 3.0, 1.0, 1.6, "win", 0.4, eval_quality="complete")

    sh_id = db.save_idea(
        "GAZP", "🟢 КУПИТЬ", "10 дн.", "", "", source_type="shadow_hypothesis", entry_price=100.0,
        name="Газпром", sec_type="stock", secid="GAZP", signal_type="llm_market", direction=1,
        horizon_days=10, benchmark="IMOEX", in_stats=1,
    )
    assert sh_id is not None
    db.save_journal_evaluation(sh_id, "2026-11-10", "2026-11-12", 102.0, 2.0, 1.0, 0.6, "win", 0.4, eval_quality="complete")

    db.upsert_bars(bb.FUND, [{"trade_date": d, "close": c, "value_rub": 1.0, "tr": c} for d, c in FUND])
    gathered = bb.gather(TODAY, refresh_bars=False)
    assert {i["source_type"] for i in gathered["ideas"]} == {"market_idea", "shadow_hypothesis"}
    assert len(gathered["ideas"]) == 2
    built = bb.build(gathered, TODAY)
    keys = {r["key"]: r for r in built["paper"]}
    assert set(keys) == {"llm:shown", "llm:quiet"}
    assert keys["llm:shown"]["n"] == 1 and keys["llm:quiet"]["n"] == 1


def test_unclear_exit_excluded_from_real_and_counted_once_in_pending():
    unclear_exit = _trade(
        id=1, status="closed", exit_price=100.0, closed_at="2026-11-13T12:00:00+00:00", exit_basis="unclear",
    )
    assumed_exit = _trade(
        id=2, name="Роснефть", status="closed", exit_price=104.0, closed_at="2026-11-13T12:00:00+00:00",
        exit_basis="assumed",
    )
    skipped_assumed_exit = _trade(
        id=3, name="Без суммы", signal_type="llm_market", status="closed", exit_price=104.0,
        closed_at="2026-11-13T12:00:00+00:00", exit_basis="assumed", amount_rub=None,
    )
    picks = [
        {"kind": "pick", "status": "cancelled", "name": "Облигация-неясно", "details": {"basis": "unclear"}},
        {"kind": "pick", "status": "bought", "name": "Валютная", "bought_qty": 1, "bought_price": 100.0,
         "details": {"kind": "fx", "basis": "assumed"}},
    ]

    book = bb.build({"trades": [unclear_exit, assumed_exit, skipped_assumed_exit], "picks": picks, "fund": FUND}, TODAY)
    by_key = {r["key"]: r for r in book["real"]}

    assert by_key["div_rally"]["n"] == 1
    assert by_key["div_rally"]["open_n"] == 1
    assert by_key["div_rally"]["items"][0]["name"] == "Роснефть"
    assert any("выход ждёт подтверждения портфелем" in n for n in by_key["div_rally"]["notes"])

    assert by_key["llm"]["n"] == 0 and by_key["llm"]["skipped"] == 1
    assert not any("выход ждёт подтверждения портфелем" in n for n in by_key["llm"]["notes"])

    assert book["total"]["n"] == 1
    assert book["pending"]["n"] == 0          # валютная fx в pending не попадает
    assert book["pending"]["unclear_n"] == 2  # unclear_exit + unclear bond pick


def test_bought_bond_rejects_stale_or_missing_post_buy_bars_and_aligns_fund_period():
    stale_pick = {
        "kind": "pick", "status": "bought", "secid": "B_STALE", "name": "Старый бар",
        "bought_qty": 10, "bought_price": 100.0, "bought_at": "2026-11-10T09:00:00+00:00",
        "details": {"face_rub": 1000.0},
    }
    no_post_pick = {
        "kind": "pick", "status": "bought", "secid": "B_OLD", "name": "Нет бара после покупки",
        "bought_qty": 10, "bought_price": 100.0, "bought_at": "2026-11-11T09:00:00+00:00",
        "details": {"face_rub": 1000.0},
    }
    aligned_pick = {
        "kind": "pick", "status": "bought", "secid": "B_ALIGN", "name": "Синхронный период",
        "bought_qty": 10, "bought_price": 100.0, "bought_at": "2026-11-11T09:00:00+00:00",
        "details": {"face_rub": 1000.0},
    }
    future_swap = {
        "kind": "swap", "status": "sold", "name": "Будущая замена",
        "bought_qty": 10, "bought_price": 100.0, "bought_at": "2026-11-20T09:00:00+00:00",
        "details": {"gain_pp": 2.0, "face_rub": 1000.0},
    }
    bond_tr = {
        "B_STALE": [("2026-09-01", 190.0), ("2026-11-13", 201.0)],
        "B_OLD": [("2026-11-10", 200.0)],
        "B_ALIGN": [("2026-11-13", 202.0), ("2026-11-09", 200.0)],  # намеренно несортировано
    }

    book = bb.build({"picks": [stale_pick, no_post_pick, aligned_pick, future_swap], "bond_tr": bond_tr, "fund": FUND}, TODAY)
    by_key = {r["key"]: r for r in book["real"]}

    picks_row = by_key["bond_picks"]
    assert picks_row["n"] == 1 and picks_row["skipped"] == 2
    assert picks_row["result_rub"] == pytest.approx(90.0)   # (202/200 - 1)*100 - 0.1 = 0.9% от 10 000 ₽
    assert picks_row["fund_rub"] == pytest.approx(16.0)     # фонд строго за 09.11–13.11: 100.16/100.00 - 1 = 0.16%
    assert picks_row["items"][0]["from"] == "2026-11-09"
    assert picks_row["items"][0]["to"] == "2026-11-13"

    swaps_row = by_key["bond_swaps"]
    assert swaps_row["n"] == 0 and swaps_row["skipped"] == 1


def test_current_only_filters_unversioned_and_build_filters_incomplete_eval_quality(monkeypatch):
    monkeypatch.setattr(learning, "current_rule_rev", lambda sig: "v2" if sig == "div_rally" else "")
    ideas = [
        _idea(signal_type="div_rally", rule_rev="v2", name="Актуальная"),
        _idea(signal_type="div_rally", rule_rev="v1", name="Старая"),
        _idea(signal_type="div_rally", rule_rev=None, name="Без версии"),
        _idea(signal_type="div_rally", rule_rev="v2", eval_quality="incomplete", name="Неполная"),
        _idea(signal_type="div_rally", rule_rev="v2", eval_quality="complete", name="Полная"),
    ]
    book = bb.build({"ideas": ideas, "fund": FUND}, TODAY, current_only=True)
    row = book["paper"][0]
    assert row["key"] == "div_rally:quiet"
    assert row["n"] == 2
    assert row["rule_revs"] == ["v2"]
    assert {i["name"] for i in row["items"]} == {"Актуальная", "Полная"}


def test_direction_zero_and_invalid_dates_and_prices_skipped():
    assert bb.idea_net_pct(_idea(direction=0)) is None
    assert bb.trade_result_pct(_trade(direction=0), 1) is None
    assert bb.trade_result_pct(_trade(entry_price=-10.0), 1) is None
    assert bb.trade_result_pct(_trade(last_price=-5.0), 1) is None
    # Открытая сделка игнорирует посторонний exit_price и берёт last_price
    assert bb.trade_result_pct(_trade(status="open", exit_price=50.0, last_price=103.0), 1) == pytest.approx(2.8)
    assert bb.fund_pct(FUND, "2026-11-13", "2026-11-10") == (None, "none")
    assert bb.fund_pct([("2026-11-10", 100.0), ("2026-11-12", 0.0)], "2026-11-10", "2026-11-12") == (None, "none")

    bad_trade_dates = _trade(status="closed", exit_price=105.0, opened_at="2026-11-13T10:00:00+00:00",
                             closed_at="2026-11-10T10:00:00+00:00")
    bad_trade_amt = _trade(id=2, amount_rub=-500.0)
    bad_idea = _idea(entry_date="2026-11-13", eval_date="2026-11-10")
    bad_thesis = {"llm_model": "m", "mode": "dry", "name": "X", "entry_date": "2026-11-13",
                  "rules_exit_date": "2026-11-10", "rules_ret_pct": 1.0, "status": "passed"}

    book = bb.build(
        {"trades": [bad_trade_dates, bad_trade_amt], "ideas": [bad_idea], "theses": [bad_thesis], "fund": FUND},
        TODAY,
    )
    assert book["real"][0]["n"] == 0 and book["real"][0]["skipped"] == 2
    assert {r["key"]: (r["n"], r["skipped"]) for r in book["paper"]} == {
        "llm:quiet": (0, 1),
        "weekly_thesis:dry": (0, 1),
    }


def test_naive_utc_timestamp_and_corrupt_rate_series():
    assert bb._day("2026-11-11 22:30:00") == "2026-11-12"
    assert bb._day("2026-11-11T22:30:00Z") == "2026-11-12"
    assert bb._norm_rates([("2026-11-01", "bad"), ("2026-11-02", float("nan")), ("2026-11-03", 16.0)]) == [
        ("2026-11-03", 16.0),
    ]


def test_shadow_watch_and_future_results_are_not_completed_ideas():
    ideas = [_idea(signal_type=k) for k in ('stock_peak', 'issuer_news', 'bond_daily_drop', 'llm_portfolio')]
    ideas += [_idea(eval_date='2026-11-14'), _idea(name='Проверена')]
    rows = bb.build(dict(ideas=ideas, fund=FUND), TODAY)['paper']
    assert [i['name'] for r in rows for i in r['items']] == ['Проверена']
    assert bb.trade_result_pct(_trade(status='closed', exit_price=None), 3) is None


def test_single_stale_bar_is_not_zero_return_over_trading_week():
    fund = [('2026-11-09', 100.)]
    assert bb.fund_pct(fund, '2026-11-09', '2026-11-13')[1] == 'none'
    assert bb.fund_pct(fund, '2026-11-09', '2026-11-13', rate_pct=14.6)[1] == 'rate'


def test_journal_preserves_incomplete_count_and_sqlite_utc(monkeypatch):
    assert learning._entry_day('2026-11-02 16:00:00') == '2026-11-03'
    rows = [dict(eval_quality=q, excess_pct=1., source_type='market_idea') for q in ['complete', learning.EVAL_QUALITY_MISSING_DIVS]]
    monkeypatch.setattr(db, 'get_live_results', lambda: rows)
    monkeypatch.setattr(db, 'count_open_journal', lambda: 0)
    monkeypatch.setattr(learning, 'knowledge_rows', lambda: [])
    result = learning.journal_summary()
    assert result['incomplete_n'] == result['complete']['n'] == result['shown']['n'] == 1
    assert result['all']['n'] == 2
