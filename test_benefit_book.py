"""Тесты книги пользы (benefit_book). Без сети, без нейросетей, без Telegram."""
from __future__ import annotations

from typing import Any

import pytest

import benefit_book as bb
import db

# Пай фонда растёт на 0,04% в день (≈14,6% годовых); 21.11 — будущая точка, её видеть нельзя
FUND = [("2026-11-09", 100.00), ("2026-11-10", 100.04), ("2026-11-11", 100.08), ("2026-11-12", 100.12),
        ("2026-11-13", 100.16), ("2026-11-21", 150.0)]
TODAY = "2026-11-13"


def trade(**kw: Any) -> dict[str, Any]:
    base = {"id": 1, "name": "ЛУКОЙЛ", "secid": "LKOH", "sec_type": "stock", "direction": 1, "entry_price": 100.0,
            "last_price": 103.0, "exit_price": None, "opened_at": "2026-11-11T07:46:31+00:00",
            "updated_at": "2026-11-12T19:34:35+00:00", "closed_at": None, "status": "open", "amount_rub": 10_000.0,
            "signal_type": "div_rally"}
    return {**base, **kw}


def idea(**kw: Any) -> dict[str, Any]:
    base = {"name": "Сбербанк", "signal_type": "llm_market", "source_type": "shadow_hypothesis", "direction": 1,
            "entry_date": "2026-11-10", "eval_date": "2026-11-12", "bench_return_pct": 1.0, "excess_pct": 0.5}
    return {**base, **kw}


def test_fund_pct_uses_price_and_never_looks_ahead():
    pct, basis = bb.fund_pct(FUND, "2026-11-11", "2026-11-13")
    assert basis == "fund" and pct == pytest.approx((100.16 / 100.08 - 1) * 100)
    # выходной: берём последнюю цену до даты, а не будущую
    pct, _ = bb.fund_pct(FUND, "2026-11-13", "2026-11-15")
    assert pct == pytest.approx(0.0)


def test_fund_pct_falls_back_to_key_rate_and_to_none():
    pct, basis = bb.fund_pct([], "2026-11-01", "2026-11-11", rate_pct=14.6)
    assert basis == "rate" and pct == pytest.approx(14.6 * 10 / 365)
    assert bb.fund_pct([], "2026-11-01", "2026-11-11") == (None, "none")
    # цена фонда слишком старая для нужной даты — по ставке
    assert bb.fund_pct([("2026-10-01", 100.0)], "2026-11-01", "2026-11-11", rate_pct=14.6)[1] == "rate"


def test_after_tax_only_on_profit():
    assert bb.after_tax(100.0) == pytest.approx(87.0)
    assert bb.after_tax(-100.0) == -100.0


def test_open_trade_is_marked_by_last_saved_price_day():
    book = bb.build({"trades": [trade()], "fund": FUND}, TODAY)
    row = book["real"][0]
    assert row["key"] == "div_rally" and row["n"] == 1 and row["open_n"] == 1
    assert row["result_rub"] == pytest.approx(10_000 * (3.0 - 0.2) / 100)      # +3% минус комиссия 0,2% (0,1% за сторону, тариф Привилегия)
    assert row["fund_rub"] == pytest.approx(10_000 * (100.12 / 100.08 - 1), abs=0.01)   # до 12.11, не до «сегодня»
    assert row["items"][0]["to"] == "2026-11-12"
    assert book["total"]["diff_rub"] == row["diff_rub"]


def test_closed_trade_uses_exit_price_and_tax():
    t = trade(status="closed", exit_price=98.0, last_price=120.0, closed_at="2026-11-13T12:00:00+00:00")
    row = bb.build({"trades": [t], "fund": FUND}, TODAY)["real"][0]
    assert row["open_n"] == 0
    assert row["result_rub"] == pytest.approx(-220.0)
    fund_rub = 10_000 * (100.16 / 100.08 - 1)
    assert row["diff_net_rub"] == pytest.approx(-220.0 - fund_rub * 0.87, abs=0.01)   # убыток без налога, фонд — после


def test_short_pays_borrow_fee():
    t = trade(direction=-1, last_price=97.0, signal_type="llm_market")
    row = bb.build({"trades": [t], "fund": FUND}, TODAY)["real"][0]
    assert row["key"] == "llm"
    assert row["result_rub"] == pytest.approx(10_000 * (3.0 - 0.2 - 20.0 * 1 / 365) / 100, abs=0.01)


def test_trade_without_amount_is_not_counted_in_rubles():
    book = bb.build({"trades": [trade(amount_rub=None)], "fund": FUND}, TODAY)
    assert book["real"][0]["n"] == 0 and book["real"][0]["skipped"] == 1
    assert book["total"]["n"] == 0 and book["total"]["diff_rub"] == 0


def test_paper_ideas_are_separate_from_real_money():
    data = {"trades": [trade()], "fund": FUND,
            "ideas": [idea(), idea(direction=-1, signal_type="anomaly_up_short", excess_pct=-1.14, bench_return_pct=0.68),
                      idea(source_type="market_idea"), idea(signal_type="weekly_thesis")]}
    book = bb.build(data, TODAY)
    keys = {r["key"]: r for r in book["paper"]}
    assert set(keys) == {"llm:quiet", "rules:quiet", "llm:shown"}      # тезис недели берётся из своей книги
    assert keys["llm:quiet"]["result_rub"] == pytest.approx(150.0)     # 0,5 + 1,0 = +1,5% на 10 тыс.
    assert keys["rules:quiet"]["result_rub"] == pytest.approx(-182.0)  # −1,14 − 0,68 = −1,82%
    assert book["total"]["n"] == 1 and book["total"]["invested_rub"] == 10_000   # бумажные идеи в итог не попали


def test_bought_bond_uses_total_return_and_commission():
    pick = {"kind": "week", "status": "bought", "secid": "RU000A1", "name": "Облигация", "bought_qty": 10,
            "bought_price": 99.0, "bought_at": "2026-11-10T09:00:00+00:00", "details": {"accrued": 10.0}}
    tr = {"RU000A1": [("2026-11-10", 200.0), ("2026-11-13", 201.0), ("2026-11-20", 300.0)]}
    row = bb.build({"picks": [pick], "bond_tr": tr, "fund": FUND}, TODAY)["real"][0]
    assert row["key"] == "bond_picks" and row["invested_rub"] == 10_000.0
    assert row["result_rub"] == pytest.approx(10_000 * (0.5 - 0.1) / 100)
    assert row["items"][0]["to"] == "2026-11-13"
    assert any("без номинала (1)" in note for note in row["notes"])

    pick["details"]["face_rub"] = 500
    row = bb.build({"picks": [pick], "bond_tr": tr, "fund": FUND}, TODAY)["real"][0]
    assert row["invested_rub"] == 5050.0
    assert not any("номинал" in note for note in row["notes"])


def test_swap_is_estimate_and_not_in_total():
    swap = {"kind": "swap", "status": "sold", "name": "Старая", "bought_qty": 10, "bought_price": 100.0,
            "bought_at": "2025-11-13T09:00:00+00:00", "details": {"gain_pp": 2.0}}
    risk_swap = {**swap, "details": {"sign": "А"}}
    book = bb.build({"picks": [swap, risk_swap], "fund": FUND}, TODAY)
    row = book["real"][0]
    assert row["estimate"] and row["n"] == 1 and row["skipped"] == 1
    assert row["diff_rub"] == pytest.approx(200.0)       # 10 000 ₽ × 2 п.п. × год
    assert any("без номинала (1)" in note for note in row["notes"])
    assert book["total"]["n"] == 0 and book["total"]["diff_rub"] == 0


def test_theses_only_passed_and_finished():
    base = {"llm_model": "astra", "mode": "dry", "name": "Сбербанк", "entry_date": "2026-11-10",
            "rules_exit_date": "2026-11-13", "rules_ret_pct": 2.1, "status": "passed"}
    open_t = {**base, "rules_exit_date": None, "rules_ret_pct": None}
    book = bb.build({"theses": [base, {**base, "status": "filtered"}, open_t], "fund": FUND}, TODAY)
    row = book["paper"][0]
    assert row["key"] == "weekly_thesis:dry" and row["n"] == 1
    assert row["result_rub"] == pytest.approx(160.0)   # 2,1% − 0,5% на 10 тыс. ₽ (как в weekly_thesis)
    assert any("ещё идёт срок: 1" in n for n in row["notes"])


def test_waiting_list_and_llm_costs():
    book = bb.build({"trades": [trade()], "fund": FUND, "llm": {"cost_rub": 341.33, "since": "2026-10-31"}}, TODAY)
    titles = {w["title"] for w in book["waiting"]}
    assert titles == {"Подбор облигаций", "Замены облигаций", "Тезис недели", "Идеи нейросети"}
    assert book["total"]["with_costs_rub"] == pytest.approx(book["total"]["diff_net_rub"] - 341.33)


def test_refresh_reads_db_and_saves_state(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "bb.db")
    idea_id = db.save_idea("LKOH", "🟢 КУПИТЬ", "19 дн.", "", "", source_type="market_idea", entry_price=100.0,
                           name="ЛУКОЙЛ", sec_type="stock", secid="LKOH", signal_type="div_rally", direction=1,
                           horizon_days=19, benchmark="IMOEX", in_stats=1)
    trade_id = db.open_trade({"idea_id": idea_id, "isin": "LKOH", "secid": "LKOH", "sec_type": "stock", "name": "ЛУКОЙЛ",
                              "direction": 1, "entry_price": 100.0, "benchmark": "IMOEX", "bench_entry": 2500.0,
                              "target_pct": None, "horizon_days": 19, "quantity": 100, "amount_rub": 10_000.0,
                              "stop_pct": None})
    db.update_trade_mark(trade_id, 103.0, 2510.0, "")
    db.upsert_bars(bb.FUND, [{"trade_date": d, "close": c, "value_rub": 1.0, "tr": c} for d, c in FUND[:5]])
    assert bb.site_view() is None
    book = bb.refresh(refresh_bars=False)   # без сети: только то, что уже в базе
    assert book["real"][0]["key"] == "div_rally" and book["real"][0]["n"] == 1
    assert bb.site_view()["total"]["n"] == 1


def test_retired_llm_sources_are_archived_even_from_cache():
    from benefit_book import _annotate_quality_status
    groups = [{"key": k} for k in ("llm_outlook", "weekly_review_idea")]
    assert all(g["archived"] for g in _annotate_quality_status(groups))
    assert all("archived" not in g for g in groups)
