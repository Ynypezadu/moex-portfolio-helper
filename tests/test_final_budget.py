"""Финальные проверки бюджета счетов, замен и частичного исполнения продаж (пункт 5)."""
from __future__ import annotations

import base64
import json
from datetime import date, datetime, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient

import app as app_mod
import bond_picker as bp
import bond_swap as bs
import db
import market_history
import market_regime
import moex_client
import target_portfolio as tp
import trades


TODAY = date(2026, 12, 14)
NOW_UTC = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)


def _auth_headers() -> dict[str, str]:
    pw = app_mod.DASHBOARD_PASSWORD
    if not pw or pw.lower() == "changeme":
        return {"X-Requested-With": "XMLHttpRequest"}
    token = base64.b64encode(f"admin:{pw}".encode()).decode()
    return {"Authorization": f"Basic {token}", "X-Requested-With": "XMLHttpRequest"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(market_history, "_fetch_dividends", lambda secid: [])
    monkeypatch.setattr(moex_client, "get_lot_info", lambda *a, **k: {"lot": None, "step": None})
    monkeypatch.setattr(app_mod, "get_key_rate", lambda *a, **k: None)
    monkeypatch.setattr(trades, "get_index_value", lambda *a, **k: None)
    monkeypatch.setattr(app_mod, "_get_cached_moex_index_change", lambda *a, **k: None)
    monkeypatch.setattr(app_mod, "_calendar_payload", lambda *a, **k: {"events": [], "total_30d": 0})
    monkeypatch.setattr(app_mod, "_is_recalc_active", lambda: False)
    monkeypatch.setattr(bp, "today_msk", lambda now=None: TODAY)
    monkeypatch.setattr(market_regime, "is_reversal_watch", lambda: False)
    return TestClient(app_mod.app, raise_server_exceptions=True)


def _seed_dual_accounts(bs_cash: float = 15_000.0, iis_cash: float = 20_000.0) -> tuple[str, str]:
    db.upsert_account({"account_id": "bs1", "account_type": "broker", "label": "БС",
                       "cash_rub": bs_cash, "cash_rub_only": bs_cash, "report_date": TODAY.isoformat()})
    db.upsert_account({"account_id": "iis1", "account_type": "iis3", "label": "ИИС-3",
                       "cash_rub": iis_cash, "cash_rub_only": iis_cash, "report_date": TODAY.isoformat()})
    db.set_state("account", {"cash_rub": bs_cash, "cash_rub_only": bs_cash, "report_date": TODAY.isoformat()})
    db.save_portfolio([
        {"account_id": "bs1", "isin": "RU000BSBOND1", "secid": "BSB1", "name": "Обл БС",
         "sec_type": "bond", "quantity": 100, "value_rub": 100_000.0, "currency": "RUB"},
        {"account_id": "bs1", "isin": "RU000LQDTBS", "secid": "LQDT", "name": "ВИМ Ликвидность",
         "sec_type": "stock", "quantity": 20_000, "value_rub": 30_000.0, "currency": "RUB"},
    ], account_id="bs1")
    db.save_portfolio([
        {"account_id": "iis1", "isin": "RU000IISBND1", "secid": "IISB1", "name": "Обл ИИС",
         "sec_type": "bond", "quantity": 100, "value_rub": 100_000.0, "currency": "RUB"},
    ], account_id="iis1")
    db.set_state("market_regime", {"regime": "bull", "date": TODAY.isoformat(), "key_rate": 14.0, "imoex_trend": "up"})
    return "bs1", "iis1"


def _seed_single_account(cash: float = 12_000.0, lqdt_val: float = 0.0) -> str:
    acc_id = db.DEFAULT_ACCOUNT_ID
    db.upsert_account({"account_id": acc_id, "account_type": "broker", "label": "БС",
                       "cash_rub": cash, "cash_rub_only": cash, "report_date": TODAY.isoformat()})
    db.set_state("account", {"cash_rub": cash, "cash_rub_only": cash, "report_date": TODAY.isoformat()})
    rows = [
        {"account_id": acc_id, "isin": "RU000BSBOND1", "secid": "BSB1", "name": "Обл БС",
         "sec_type": "bond", "quantity": 100, "value_rub": 100_000.0, "currency": "RUB"},
    ]
    if lqdt_val > 0:
        rows.append({
            "account_id": acc_id, "isin": "RU000LQDTBS", "secid": "LQDT", "name": "ВИМ Ликвидность",
            "sec_type": "stock", "quantity": int(lqdt_val), "value_rub": lqdt_val, "currency": "RUB",
        })
    db.save_portfolio(rows, account_id=acc_id)
    db.set_state("market_regime", {"regime": "bull", "date": TODAY.isoformat(), "key_rate": 14.0, "imoex_trend": "up"})
    return acc_id


def _stub_snapshot_deps(monkeypatch, *, merged_rows=None, target_buys=None, budgets=None,
                        rebal=None, lqdt_sells=None):
    monkeypatch.setattr(app_mod, "_get_cached_moex_index_change", lambda *a, **k: None)
    monkeypatch.setattr(app_mod, "_calendar_payload", lambda *a, **k: {"events": [], "total_30d": 0})
    monkeypatch.setattr(app_mod, "get_key_rate", lambda *a, **k: 14.0)
    monkeypatch.setattr(app_mod, "_site_position_value", lambda p: float(p.get("value_rub") or 0.0))
    monkeypatch.setattr(bp, "today_msk", lambda now=None: TODAY)
    monkeypatch.setattr(bp, "money_inputs", lambda *a, **k: {
        "flows": [], "purchases_rub": 0.0, "shorts_value_rub": 0.0,
        "excluded": set(), "unknown_purchases": False,
    })
    monkeypatch.setattr(bp, "free_money", lambda acc, *a, **k: {
        "free_rub": float(acc.get("cash_rub") or 0.0), "report_date": acc.get("report_date"),
        "redemptions_rub": 0.0, "coupons_net_rub": 0.0,
    })
    monkeypatch.setattr(market_regime, "is_reversal_watch", lambda: False)
    monkeypatch.setattr(tp, "strict_equity_sells", lambda *a, **k: [])
    monkeypatch.setattr(tp, "site_excess_long_ofz_sells", lambda *a, **k: [])
    monkeypatch.setattr(app_mod.tax_december, "panel", lambda *a, **k: None)
    monkeypatch.setattr(app_mod.iis_signals, "december_iis_piggybank", lambda *a, **k: None)
    monkeypatch.setattr(app_mod.iis_signals, "site_summary", lambda *a, **k: None)
    monkeypatch.setattr(app_mod.templates, "TemplateResponse", lambda request, name, context, *a, **k: context)
    if merged_rows is not None:
        monkeypatch.setattr(bs, "merged_view", lambda *a, **k: {"rows": merged_rows, "sources": []})
    if target_buys is not None:
        monkeypatch.setattr(tp, "site_buy_suggestions", lambda *a, **k: list(target_buys))
    if budgets is not None:
        monkeypatch.setattr(tp, "account_rebalance_budgets", lambda *a, **k: budgets)
    if rebal is not None:
        monkeypatch.setattr(tp, "rebalance_budget", lambda *a, **k: rebal)
    if lqdt_sells is not None:
        monkeypatch.setattr(tp, "site_excess_lqdt_sells", lqdt_sells)


def _snap() -> dict[str, Any]:
    return app_mod._render_snapshot(None)


# ---------------------------------------------------------------------------
# 1. БС + ИИС-3 совокупный бюджет на сайте (app.py)
# ---------------------------------------------------------------------------

def test_dual_site_joint_bond_and_fund_overbudget_blocks_only_bs(monkeypatch):
    bs_id, iis_id = _seed_dual_accounts(bs_cash=15_000.0, iis_cash=20_000.0)
    captured_lqdt: dict[str, Any] = {}

    def fake_lqdt(*args, **kwargs):
        captured_lqdt["planned"] = dict(kwargs.get("planned_buys_by_account") or {})
        return []

    _stub_snapshot_deps(
        monkeypatch,
        merged_rows=[
            {"id": 1, "kind": "pick", "status": "shown", "account_id": bs_id,
             "isin": "RU000PICKBS1", "secid": "PKBS1", "quantity": 10, "cost_rub": 10_000.0,
             "details": {"account_id": bs_id, "lot_size": 1}},
            {"id": 2, "kind": "pick", "status": "shown", "account_id": iis_id,
             "isin": "RU000PICKIS1", "secid": "PKIS1", "quantity": 10, "cost_rub": 10_000.0,
             "details": {"account_id": iis_id, "lot_size": 1}},
        ],
        target_buys=[
            {"account_id": bs_id, "secid": "EQMX", "name": "EQMX", "need_rub": 10_000},
        ],
        budgets={
            "lqdt_fee_pct": 0.3,
            "ordered_ids": [bs_id, iis_id],
            "accounts": {
                bs_id: {"account_id": bs_id, "account_type": "broker", "fresh": True,
                        "cash_avail_rub": 15_000.0, "forced_sell_net_rub": 0.0,
                        "lqdt_excess_net_rub": 0.0, "total_avail_rub": 15_000.0},
                iis_id: {"account_id": iis_id, "account_type": "iis3", "fresh": True,
                         "cash_avail_rub": 20_000.0, "forced_sell_net_rub": 0.0,
                         "lqdt_excess_net_rub": 0.0, "total_avail_rub": 20_000.0},
            },
        },
        lqdt_sells=fake_lqdt,
    )

    snap = _snap()
    by_acc = {g["account_id"]: g for g in snap["buy_groups"]}
    # БС: 10 000 облигации + 10 000 EQMX = 20 000 > 15 000 -> заблокирован, planned=0
    assert by_acc[bs_id]["budget_warning"]
    assert by_acc[bs_id]["bond_rows"] == []
    assert by_acc[bs_id]["target_buys"] == []
    assert captured_lqdt["planned"][bs_id] == 0.0
    # ИИС-3: валидные 10 000 <= 20 000 -> не задеты
    assert by_acc[iis_id]["budget_warning"] is None
    assert len(by_acc[iis_id]["bond_rows"]) == 1
    assert captured_lqdt["planned"][iis_id] == 10_000.0


def test_dual_site_showcase_and_money_fund_do_not_trigger_overbudget(monkeypatch):
    bs_id, iis_id = _seed_dual_accounts(bs_cash=15_000.0, iis_cash=20_000.0)
    _stub_snapshot_deps(
        monkeypatch,
        merged_rows=[
            {"id": 1, "kind": "pick", "status": "shown", "account_id": bs_id,
             "isin": "RU000PICKBS1", "secid": "PKBS1", "quantity": 12, "cost_rub": 12_000.0,
             "details": {"account_id": bs_id, "lot_size": 1}},
            {"id": 2, "kind": "showcase", "status": "shown", "account_id": bs_id,
             "only_ceiling": True, "is_showcase": True,
             "isin": "RU000SHOW01", "secid": "SH1", "quantity": 50, "cost_rub": 50_000.0,
             "details": {"account_id": bs_id, "showcase": True}},
        ],
        target_buys=[
            {"account_id": bs_id, "secid": "LQDT", "name": "LQDT", "need_rub": 20_000},
        ],
        budgets={
            "lqdt_fee_pct": 0.3,
            "ordered_ids": [bs_id, iis_id],
            "accounts": {
                bs_id: {"account_id": bs_id, "account_type": "broker", "fresh": True,
                        "cash_avail_rub": 15_000.0, "forced_sell_net_rub": 0.0,
                        "lqdt_excess_net_rub": 0.0, "total_avail_rub": 15_000.0,
                        "reserve_need_from_cash_rub": 20_000.0},
                iis_id: {"account_id": iis_id, "account_type": "iis3", "fresh": True,
                         "cash_avail_rub": 20_000.0, "forced_sell_net_rub": 0.0,
                         "lqdt_excess_net_rub": 0.0, "total_avail_rub": 20_000.0},
            },
        },
        lqdt_sells=lambda *a, **k: [],
    )
    snap = _snap()
    bs_grp = next(g for g in snap["buy_groups"] if g["account_id"] == bs_id)
    assert bs_grp["budget_warning"] is None
    assert len(bs_grp["bond_rows"]) == 2
    assert len(bs_grp["target_buys"]) == 1


def test_dual_site_tax_unknown_hides_buys_and_lqdt_sells(monkeypatch):
    bs_id, iis_id = _seed_dual_accounts(bs_cash=15_000.0, iis_cash=20_000.0)
    lqdt_called = {"n": 0}

    def fake_lqdt(*a, **k):
        lqdt_called["n"] += 1
        return []

    _stub_snapshot_deps(
        monkeypatch,
        merged_rows=[
            {"id": 1, "kind": "pick", "status": "shown", "account_id": bs_id,
             "isin": "RU000PICKBS1", "secid": "PKBS1", "quantity": 10, "cost_rub": 10_000.0,
             "details": {"account_id": bs_id, "lot_size": 1}},
        ],
        target_buys=[
            {"account_id": bs_id, "secid": "EQMX", "name": "EQMX", "need_rub": 5_000},
            {"account_id": bs_id, "secid": "LQDT", "name": "LQDT", "need_rub": 5_000},
        ],
        budgets={
            "lqdt_fee_pct": 0.3,
            "ordered_ids": [bs_id, iis_id],
            "accounts": {
                bs_id: {"account_id": bs_id, "account_type": "broker", "fresh": False,
                        "tax_unknown": True, "cash_avail_rub": 0.0, "forced_sell_net_rub": 0.0,
                        "lqdt_excess_net_rub": 0.0, "total_avail_rub": 0.0},
                iis_id: {"account_id": iis_id, "account_type": "iis3", "fresh": True,
                         "cash_avail_rub": 20_000.0, "forced_sell_net_rub": 0.0,
                         "lqdt_excess_net_rub": 0.0, "total_avail_rub": 20_000.0},
            },
        },
        lqdt_sells=fake_lqdt,
    )
    snap = _snap()
    bs_grp = next(g for g in snap["buy_groups"] if g["account_id"] == bs_id)
    assert bs_grp["available_rub"] is None
    assert bs_grp["budget_warning"]
    assert bs_grp["bond_rows"] == []
    assert bs_grp["target_buys"] == []
    assert lqdt_called["n"] == 0


@pytest.mark.parametrize("bad_rows", [
    # некратный lot_size
    [{"id": 1, "kind": "pick", "status": "shown", "account_id": "bs1",
      "isin": "RU000PICKBS1", "secid": "PKBS1", "quantity": 3, "cost_rub": 3_000.0,
      "details": {"account_id": "bs1", "lot_size": 2}}],
    # bool вместо quantity
    [{"id": 1, "kind": "pick", "status": "shown", "account_id": "bs1",
      "isin": "RU000PICKBS1", "secid": "PKBS1", "quantity": True, "cost_rub": 1_000.0,
      "details": {"account_id": "bs1", "lot_size": 1}}],
    # дубль ISIN на одном счёте
    [{"id": 1, "kind": "pick", "status": "shown", "account_id": "bs1",
      "isin": "RU000PICKBS1", "secid": "PKBS1", "quantity": 5, "cost_rub": 5_000.0,
      "details": {"account_id": "bs1", "lot_size": 1}},
     {"id": 2, "kind": "pick", "status": "shown", "account_id": "bs1",
      "isin": "RU000PICKBS1", "secid": "PKBS1", "quantity": 5, "cost_rub": 5_000.0,
      "details": {"account_id": "bs1", "lot_size": 1}}],
])
def test_dual_site_pick_cost_rejects_bad_lot_bool_and_duplicate(monkeypatch, bad_rows):
    bs_id, iis_id = _seed_dual_accounts(bs_cash=20_000.0, iis_cash=20_000.0)
    _stub_snapshot_deps(
        monkeypatch,
        merged_rows=bad_rows,
        target_buys=[],
        budgets={
            "lqdt_fee_pct": 0.3,
            "ordered_ids": [bs_id, iis_id],
            "accounts": {
                bs_id: {"account_id": bs_id, "account_type": "broker", "fresh": True,
                        "cash_avail_rub": 20_000.0, "forced_sell_net_rub": 0.0,
                        "lqdt_excess_net_rub": 0.0, "total_avail_rub": 20_000.0},
                iis_id: {"account_id": iis_id, "account_type": "iis3", "fresh": True,
                         "cash_avail_rub": 20_000.0, "forced_sell_net_rub": 0.0,
                         "lqdt_excess_net_rub": 0.0, "total_avail_rub": 20_000.0},
            },
        },
        lqdt_sells=lambda *a, **k: [],
    )
    snap = _snap()
    bs_grp = next(g for g in snap["buy_groups"] if g["account_id"] == bs_id)
    assert bs_grp["budget_warning"] == "Не удалось проверить стоимость подбора."
    assert bs_grp["bond_rows"] == []


# ---------------------------------------------------------------------------
# 2. Одиночный счёт + ориентир «до цели» (app.py)
# ---------------------------------------------------------------------------

def test_single_site_orientation_not_blocked_when_no_bonds_but_blocked_with_bonds(monkeypatch):
    _seed_single_account(cash=12_000.0)
    rebal = {"cash_avail_rub": 12_000.0, "lqdt_excess_net_rub": 0.0, "total_avail_rub": 12_000.0, "lqdt_fee_pct": 0.3}

    # bond_buy_sum == 0, EQMX ориентир 40 000 > 12 000 -> ложной блокировки нет
    _stub_snapshot_deps(
        monkeypatch,
        merged_rows=[],
        target_buys=[{"secid": "EQMX", "name": "EQMX", "need_rub": 40_000}],
        rebal=rebal,
        lqdt_sells=lambda *a, **k: [],
    )
    snap1 = _snap()
    assert snap1["budget_warning"] is None
    assert len(snap1["target_buys"]) == 1

    # bond_buy_sum == 8 000, EQMX 10 000 -> 18 000 > 12 000 -> блокировка и скрытие кэша облигаций
    _stub_snapshot_deps(
        monkeypatch,
        merged_rows=[
            {"id": 1, "kind": "pick", "status": "shown", "isin": "RU000PK1", "secid": "PK1",
             "quantity": 8, "cost_rub": 8_000.0, "details": {"lot_size": 1}},
        ],
        target_buys=[{"secid": "EQMX", "name": "EQMX", "need_rub": 10_000}],
        rebal=rebal,
        lqdt_sells=lambda *a, **k: [],
    )
    snap2 = _snap()
    assert snap2["budget_warning"] == "На весь подбор уже не хватает денег."
    assert snap2["bond_pick"]["rows"] == []
    assert snap2["target_buys"] == []

    # tax_unknown=True в single rebalance_budget -> блокировка
    _stub_snapshot_deps(
        monkeypatch,
        merged_rows=[
            {"id": 1, "kind": "pick", "status": "shown", "isin": "RU000PK1", "secid": "PK1",
             "quantity": 5, "cost_rub": 5_000.0, "details": {"lot_size": 1}},
        ],
        target_buys=[],
        rebal={"cash_avail_rub": 0.0, "lqdt_excess_net_rub": 0.0, "total_avail_rub": 0.0, "tax_unknown": True},
        lqdt_sells=lambda *a, **k: [],
    )
    snap3 = _snap()
    assert snap3["budget_warning"] == "Не удалось проверить доступную сумму."
    assert snap3["bond_pick"]["rows"] == []


# ---------------------------------------------------------------------------
# 3. Пост-проверка условного LQDT на сайте (app.py)
# ---------------------------------------------------------------------------

def test_dual_site_conditional_lqdt_uncovered_blocks_and_removes_partial_lqdt_sell(monkeypatch):
    bs_id, iis_id = _seed_dual_accounts(bs_cash=2_000.0, iis_cash=20_000.0)
    # Возвращаем частичную продажу LQDT 5 000 при потребности 13 000 (дефицит 8 000 >= 1 000)
    _stub_snapshot_deps(
        monkeypatch,
        merged_rows=[
            {"id": 1, "kind": "pick", "status": "shown", "account_id": bs_id,
             "isin": "RU000PICKBS1", "secid": "PKBS1", "quantity": 15, "cost_rub": 15_000.0,
             "details": {"account_id": bs_id, "lot_size": 1}},
        ],
        target_buys=[],
        budgets={
            "lqdt_fee_pct": 0.0,
            "ordered_ids": [bs_id, iis_id],
            "accounts": {
                bs_id: {"account_id": bs_id, "account_type": "broker", "fresh": True,
                        "cash_avail_rub": 2_000.0, "forced_sell_net_rub": 0.0,
                        "lqdt_excess_net_rub": 15_000.0, "total_avail_rub": 17_000.0},
                iis_id: {"account_id": iis_id, "account_type": "iis3", "fresh": True,
                         "cash_avail_rub": 20_000.0, "forced_sell_net_rub": 0.0,
                         "lqdt_excess_net_rub": 0.0, "total_avail_rub": 20_000.0},
            },
        },
        lqdt_sells=lambda *a, **k: [
            {"account_id": bs_id, "isin": "RU000LQDTBS", "secid": "LQDT", "name": "LQDT",
             "quantity": 3000, "value_rub": 5_000.0, "kind": "excess_lqdt_funding", "order": 53},
        ],
    )
    snap = _snap()
    bs_grp = next(g for g in snap["buy_groups"] if g["account_id"] == bs_id)
    assert bs_grp["budget_warning"] == "Продажа LQDT не покрывает план покупок."
    assert bs_grp["bond_rows"] == []
    assert bs_grp["funding_note"] is None
    # Инвариант: нет покупок -> частичная продажа LQDT тоже убрана из bond_sells
    assert not any(s.get("kind") == "excess_lqdt_funding" for s in snap["bond_sells"])


def test_dual_site_conditional_lqdt_small_gap_under_1000_no_false_block(monkeypatch):
    bs_id, iis_id = _seed_dual_accounts(bs_cash=9_400.0, iis_cash=20_000.0)
    _stub_snapshot_deps(
        monkeypatch,
        merged_rows=[
            {"id": 1, "kind": "pick", "status": "shown", "account_id": bs_id,
             "isin": "RU000PICKBS1", "secid": "PKBS1", "quantity": 10, "cost_rub": 10_000.0,
             "details": {"account_id": bs_id, "lot_size": 1}},
        ],
        target_buys=[],
        budgets={
            "lqdt_fee_pct": 0.0,
            "ordered_ids": [bs_id, iis_id],
            "accounts": {
                bs_id: {"account_id": bs_id, "account_type": "broker", "fresh": True,
                        "cash_avail_rub": 9_400.0, "forced_sell_net_rub": 0.0,
                        "lqdt_excess_net_rub": 5_000.0, "total_avail_rub": 14_400.0},
                iis_id: {"account_id": iis_id, "account_type": "iis3", "fresh": True,
                         "cash_avail_rub": 20_000.0, "forced_sell_net_rub": 0.0,
                         "lqdt_excess_net_rub": 0.0, "total_avail_rub": 20_000.0},
            },
        },
        lqdt_sells=lambda *a, **k: [],  # need_lqdt = 600 < 1000 -> порог лота
    )
    snap = _snap()
    bs_grp = next(g for g in snap["buy_groups"] if g["account_id"] == bs_id)
    assert bs_grp["budget_warning"] is None
    assert len(bs_grp["bond_rows"]) == 1


def test_single_site_conditional_lqdt_uncovered_blocks_buys(monkeypatch):
    _seed_single_account(cash=2_000.0, lqdt_val=20_000.0)
    _stub_snapshot_deps(
        monkeypatch,
        merged_rows=[
            {"id": 1, "kind": "pick", "status": "shown", "isin": "RU000PK1", "secid": "PK1",
             "quantity": 15, "cost_rub": 15_000.0, "details": {"lot_size": 1}},
        ],
        target_buys=[],
        rebal={"cash_avail_rub": 2_000.0, "lqdt_excess_net_rub": 15_000.0,
               "total_avail_rub": 17_000.0, "lqdt_fee_pct": 0.0},
        lqdt_sells=lambda *a, **k: [],
    )
    snap = _snap()
    assert snap["budget_warning"] == "Продажа LQDT не покрывает план покупок."
    assert snap["bond_pick"]["rows"] == []


# ---------------------------------------------------------------------------
# 4. Финальная сверка в bond_picker._run_dual_accounts и bond_picker.run
# ---------------------------------------------------------------------------

def _fake_pick(secid: str, *, cost_rub: float, quantity: int = 10, lot_size: int = 1,
               account_id: str | None = None) -> dict[str, Any]:
    p = {
        "secid": secid, "isin": f"RU000{secid}", "name": f"Обл {secid}",
        "emitter_id": f"E_{secid}", "group": f"e:E_{secid}", "kind": "corp",
        "quantity": quantity, "lot_size": lot_size, "price_limit": 100.0,
        "cost_rub": cost_rub, "yield_pct": 18.0, "shown_yield": 18.0,
        "net_yield": 15.6, "premium": 3.0, "rating": "AA",
        "horizon_date": "2028-06-15",
    }
    if account_id is not None:
        p["account_id"] = account_id
    return p


def test_bond_picker_check_budget_picks_rules():
    # БС: cash=10 000 + lqdt_excess=20 000 (allow_lqdt=True) -> 25 000 проходит
    assert bp._check_budget_picks(
        [_fake_pick("A1", cost_rub=25_000.0, quantity=25)],
        max_bond_rub=30_000.0, max_total_rub=30_000.0,
        cash_cover_rub=10_000.0, allow_lqdt=True, account_id="bs1",
    ) is None
    # ИИС-3: cash=2 000, allow_lqdt=False, cost=5 000 -> блокируется
    err = bp._check_budget_picks(
        [_fake_pick("A2", cost_rub=5_000.0, quantity=5)],
        max_bond_rub=10_000.0, max_total_rub=10_000.0,
        cash_cover_rub=2_000.0, allow_lqdt=False, account_id="iis1",
    )
    assert err and "LQDT" in err
    # Некратный лот
    assert bp._check_budget_picks(
        [_fake_pick("A3", cost_rub=3_000.0, quantity=3, lot_size=2)],
        max_bond_rub=10_000.0, max_total_rub=10_000.0,
    ) is not None
    # Дубль ISIN
    assert bp._check_budget_picks(
        [_fake_pick("A4", cost_rub=4_000.0, quantity=4),
         _fake_pick("A4", cost_rub=4_000.0, quantity=4)],
        max_bond_rub=10_000.0, max_total_rub=10_000.0,
    ) is not None
    # Чужой account_id
    assert bp._check_budget_picks(
        [_fake_pick("A5", cost_rub=4_000.0, quantity=4, account_id="iis1")],
        max_bond_rub=10_000.0, max_total_rub=10_000.0, account_id="bs1",
    ) is not None


def test_dual_bond_picker_budget_failure_clears_old_picks_and_blocks_bought(monkeypatch, client):
    bs_id, iis_id = _seed_dual_accounts(bs_cash=15_000.0, iis_cash=20_000.0)
    # Старый подбор, который не должен остаться активным после провала проверки
    old_ids = db.save_bond_picks([
        {"account_id": bs_id, "run_id": "oldrun", "kind": "pick", "isin": "RU000OLD1",
         "secid": "OLD1", "name": "Старая", "quantity": 10, "price_limit": 99.0,
         "cost_rub": 10_000.0, "details": {"report_date": TODAY.isoformat()}},
    ])
    db.set_state(bp.STATE_PENDING_TG, {"date": TODAY.isoformat(), "due": TODAY.isoformat()})

    tg_sent = {"n": 0}
    monkeypatch.setattr("tg_notifier.send_telegram_text", lambda *a, **k: tg_sent.__setitem__("n", tg_sent["n"] + 1) or True)
    monkeypatch.setattr(bp, "portfolio_changed", lambda prep: False)
    monkeypatch.setattr(bp, "money_inputs", lambda *a, **k: {
        "flows": [], "purchases_rub": 0.0, "shorts_value_rub": 0.0,
        "excluded": set(), "unknown_purchases": False,
    })
    monkeypatch.setattr(bp, "free_money", lambda acc, *a, **k: {
        "free_rub": float(acc.get("cash_rub") or 0.0), "report_date": TODAY.isoformat(),
        "counted": [], "skipped": [],
    })
    monkeypatch.setattr(tp, "strict_equity_sells", lambda *a, **k: [])
    monkeypatch.setattr(tp, "account_rebalance_budgets", lambda *a, **k: {
        "lqdt_fee_pct": 0.3,
        "ordered_ids": [bs_id, iis_id],
        "accounts": {
            bs_id: {"account_id": bs_id, "account_type": "broker", "label": "БС", "fresh": True,
                    "cash_avail_rub": 15_000.0, "forced_sell_net_rub": 0.0,
                    "lqdt_excess_net_rub": 0.0, "total_avail_rub": 15_000.0},
            iis_id: {"account_id": iis_id, "account_type": "iis3", "label": "ИИС-3", "fresh": True,
                     "cash_avail_rub": 20_000.0, "forced_sell_net_rub": 0.0,
                     "lqdt_excess_net_rub": 0.0, "total_avail_rub": 20_000.0},
        },
    })
    monkeypatch.setattr(tp, "allocate_buckets_asset_location", lambda *a, **k: {
        "bond_budgets": {bs_id: 10_000.0, iis_id: 15_000.0},
        "allocations": {bs_id: {}, iis_id: {}},
        "fund_allocations": {bs_id: {"stocks": 5_000.0}, iis_id: {}},
        "initial_gaps": {},
    })
    monkeypatch.setattr(bp, "_filter_sel_for_account", lambda sel, *a, **k: sel)
    monkeypatch.setattr(bp, "_assemble_showcase", lambda *a, **k: {"picks": [], "scouted": []})
    # Подменяем assemble так, чтобы на БС вышел перерасход (12 000 облигации + 5 000 фонд > 15 000)
    def bad_assemble(sel, budget, ctx, scout_fn, **kwargs):
        if kwargs.get("account_type") == "broker":
            return {"picks": [_fake_pick("BAD1", cost_rub=12_000.0, quantity=12)], "scouted": [], "fund_rate": 14.0}
        return {"picks": [_fake_pick("OK1", cost_rub=10_000.0, quantity=10)], "scouted": [], "fund_rate": 14.0}

    monkeypatch.setattr(bp, "assemble", bad_assemble)

    prep = {"status": "ok", "ctx": {"bucket_gaps": {}, "per_bond_cap": 100_000.0},
            "sel": {"ranked": [], "ofz": []}, "board_rows": None}
    res = bp._run_dual_accounts(
        dry=False, today=TODAY, value_fn=lambda p: float(p.get("value_rub") or 0.0),
        scout_fn=None, scout=False, ignore_trading_hours=True, log=lambda m: None,
        prepared=prep, send_tg=True,
    )
    assert res["status"] == "budget_check_failed"
    assert tg_sent["n"] == 0
    assert db.get_state(bp.STATE_PENDING_TG) is None
    # site_view не показывает старый подбор
    sv = bp.site_view(NOW_UTC)
    assert sv is not None and sv["none"] is True and sv["items"] == []
    # /bought на старом подборе -> 409 (перекрыт новым kind="none" run_id)
    r = client.post(f"/api/bond-picks/{old_ids[0]}/bought", json={}, headers=_auth_headers())
    assert r.status_code == 409


def test_single_bond_picker_budget_failure_clears_old_picks_and_blocks_bought(monkeypatch, client):
    monkeypatch.setenv("BOND_PICKER_ENABLED", "1")
    acc_id = _seed_single_account(cash=15_000.0)
    old_ids = db.save_bond_picks([
        {"account_id": acc_id, "run_id": "oldsingle", "kind": "pick", "isin": "RU000OLD2",
         "secid": "OLD2", "name": "Старая", "quantity": 10, "price_limit": 99.0,
         "cost_rub": 10_000.0, "details": {"report_date": TODAY.isoformat()}},
    ])
    db.set_state(bp.STATE_PENDING_TG, {"date": TODAY.isoformat(), "due": TODAY.isoformat()})

    tg_sent = {"n": 0}
    monkeypatch.setattr("tg_notifier.send_telegram_text", lambda *a, **k: tg_sent.__setitem__("n", tg_sent["n"] + 1) or True)
    monkeypatch.setattr(bp, "portfolio_changed", lambda prep: False)
    monkeypatch.setattr(bp, "money_inputs", lambda *a, **k: {
        "flows": [], "purchases_rub": 0.0, "shorts_value_rub": 0.0,
        "excluded": set(), "unknown_purchases": False,
    })
    monkeypatch.setattr(bp, "free_money", lambda acc, *a, **k: {
        "free_rub": 15_000.0, "report_date": TODAY.isoformat(), "counted": [], "skipped": [],
    })
    monkeypatch.setattr(bp, "decide", lambda *a, **k: {"run": True, "basis": "report", "amount_rub": 15_000.0})
    monkeypatch.setattr(bp, "assemble", lambda *a, **k: {
        "picks": [_fake_pick("OVER1", cost_rub=18_000.0, quantity=18)], "scouted": [], "fund_rate": 14.0,
    })
    prep = {
        "status": "ok",
        "ctx": {"rebalance_budget": {"lqdt_excess_net_rub": 0.0, "reserve_need_from_cash_rub": 0.0,
                                     "tax_hold_cash_rub": 0.0}, "target_fund_reserve_rub": 0.0},
        "sel": {"ranked": [], "ofz": []},
    }
    res = bp.run(
        dry=False, today=TODAY, value_fn=lambda p: float(p.get("value_rub") or 0.0),
        scout=False, ignore_trading_hours=True, log=lambda m: None, prepared=prep, send_tg=True,
    )
    assert res["status"] == "budget_check_failed"
    assert tg_sent["n"] == 0
    assert db.get_state(bp.STATE_PENDING_TG) is None
    sv = bp.site_view(NOW_UTC)
    assert sv is not None and sv["none"] is True and sv["items"] == []
    r = client.post(f"/api/bond-picks/{old_ids[0]}/bought", json={}, headers=_auth_headers())
    assert r.status_code == 409


# ---------------------------------------------------------------------------
# 5. Итоговые пары замены (bond_swap.py)
# ---------------------------------------------------------------------------

def test_verify_swap_plan_and_portfolio_marks_reference_pair_exceeds_proceeds():
    holdings = [
        {"account_id": "bs1", "sec_type": "bond", "isin": "RU000SELL1", "quantity": 20},
        {"account_id": "bs1", "sec_type": "bond", "isin": "RU000SELL2", "quantity": 10},
        {"account_id": "bs1", "sec_type": "bond", "isin": "RU000SELL3", "quantity": 10},
        {"account_id": "bs1", "sec_type": "bond", "isin": "RU000SRC1", "quantity": 30},
        {"account_id": "bs1", "sec_type": "bond", "isin": "RU000SRC2", "quantity": 30},
    ]
    picks = [{"isin": "RU000TOP1", "secid": "TOP1", "cost_rub": 50_000.0}]
    ev = {
        "swaps": [
            # Знак А на 12 000 ₽ со ссылочной парой №1 «до потолка» на 50 шт. / 50 000 ₽
            {"account_id": "bs1", "isin": "RU000SELL1", "secid": "S1", "name": "Обл1",
             "sign": "А", "sell_qty": 12, "qty": 20, "proceeds": 12_000.0, "sell_limit": 99.0,
             "pair": {"no": 1, "isin": "RU000TOP1", "secid": "TOP1", "name": "Топ1",
                      "quantity": 50, "cost_rub": 50_000.0, "price_limit": 98.5}},
            # Повторная трата того же RU000SELL1 сверх остатка (осталось 8, просит 12) -> отсекается
            {"account_id": "bs1", "isin": "RU000SELL1", "secid": "S1", "name": "Обл1",
             "sign": "Б", "sell_qty": 12, "qty": 20, "proceeds": 12_000.0, "sell_limit": 99.0,
             "pair": {"no": None, "isin": "RU000BUY2", "secid": "B2", "name": "Куп2",
                      "quantity": 10, "cost_rub": 10_000.0, "price_limit": 99.0}},
            # Явная пара у Г с cost_rub > proceeds -> строка Г удаляется целиком
            {"account_id": "bs1", "isin": "RU000SELL2", "secid": "S2", "name": "Обл2",
             "sign": "Г", "sell_qty": 10, "qty": 10, "proceeds": 10_000.0, "sell_limit": 99.0,
             "pair": {"no": None, "isin": "RU000BUY3", "secid": "B3", "name": "Куп3",
                      "quantity": 12, "cost_rub": 12_500.0, "price_limit": 99.0}},
            # Явная пара у Е с чужим account_id -> продажа Е остаётся, пара снимается
            {"account_id": "bs1", "isin": "RU000SELL3", "secid": "S3", "name": "Обл3",
             "sign": "Е", "sell_qty": 10, "qty": 10, "proceeds": 10_000.0, "sell_limit": 99.0,
             "pair": {"no": None, "account_id": "iis1", "isin": "RU000BUY4", "secid": "B4",
                      "name": "Куп4", "quantity": 9, "cost_rub": 9_000.0, "price_limit": 99.0}},
            # Позиция отсутствует на счёте bs1 -> удаляется
            {"account_id": "bs1", "isin": "RU000GHOST", "secid": "GH", "name": "Призрак",
             "sign": "Е", "sell_qty": 5, "qty": 5, "proceeds": 5_000.0, "sell_limit": 99.0, "pair": None},
        ],
        "sources": [
            # Первый источник закрывает оставшиеся 38 000 ₽ на TOP1 (12 000 уже покрыто знаком А)
            {"account_id": "bs1", "isin": "RU000SRC1", "secid": "SRC1", "name": "Ист1",
             "sign": "Д", "sell_qty": 30, "qty": 30, "proceeds": 39_000.0, "sell_limit": 99.0,
             "pair": {"no": 1, "isin": "RU000TOP1", "secid": "TOP1", "name": "Топ1",
                      "quantity": 50, "cost_rub": 50_000.0, "price_limit": 98.5}},
            # Второй источник на уже закрытый TOP1 -> отсекается
            {"account_id": "bs1", "isin": "RU000SRC2", "secid": "SRC2", "name": "Ист2",
             "sign": "Д", "sell_qty": 10, "qty": 30, "proceeds": 10_000.0, "sell_limit": 99.0,
             "pair": {"no": 1, "isin": "RU000TOP1", "secid": "TOP1", "name": "Топ1",
                      "quantity": 50, "cost_rub": 50_000.0, "price_limit": 98.5}},
        ],
    }

    bs.verify_swap_plan(ev, holdings, picks)

    assert [v["isin"] for v in ev["swaps"]] == ["RU000SELL1", "RU000SELL3"]
    assert ev["swaps"][0]["pair"]["no"] == 1
    assert ev["swaps"][0]["pair"]["quantity"] is None  # не 50 шт.!
    assert ev["swaps"][1]["pair"] is None  # Е осталась, пара снята
    assert [v["isin"] for v in ev["sources"]] == ["RU000SRC1"]

    # portfolio_marks_by_account не пишет «50 шт.», а пишет «на сумму продажи»
    marks = bs.portfolio_marks_by_account({
        "swaps": [{
            "id": 10, "account_id": "bs1", "isin": "RU000SELL1", "status": "shown",
            "quantity": 12, "cost_rub": 12_000.0, "price_limit": 99.0,
            "details": {
                "sign": "А", "account_id": "bs1",
                "pair": {"no": 1, "name": "Топ1", "quantity": 50, "cost_rub": 50_000.0, "price_limit": 98.5},
            },
        }]
    })
    repl = marks[("bs1", "RU000SELL1")]["replacement"]
    assert repl is not None
    assert "50 шт." not in repl
    assert "на сумму продажи" in repl


def test_merged_view_isolates_source_visibility_by_account(monkeypatch):
    bs_id, iis_id = _seed_dual_accounts()
    # Покупка RU000TOP1 показана только на bs1
    db.save_bond_picks([
        {"account_id": bs_id, "run_id": "r1", "kind": "pick", "isin": "RU000TOP1",
         "secid": "TOP1", "name": "Топ1", "quantity": 10, "price_limit": 99.0,
         "cost_rub": 10_000.0, "details": {"account_id": bs_id}},
    ])
    swap_view = {
        "date": TODAY.isoformat(),
        "swaps": [
            {"id": 1, "account_id": iis_id, "isin": "RU000IISBND1", "status": "shown",
             "details": {"sign": "Д", "account_id": iis_id, "pair": {"isin": "RU000TOP1"}}},
            {"id": 2, "account_id": bs_id, "isin": "RU000BSBOND1", "status": "shown",
             "details": {"sign": "Д", "account_id": bs_id, "pair": {"isin": "RU000TOP1"}}},
        ],
    }
    mv = bs.merged_view(NOW_UTC, swap_view=swap_view, blocked=lambda *a, **k: False)
    assert [s["account_id"] for s in mv["sources"]] == [bs_id]


def test_reconcile_site_view_after_external_partial_sale():
    portfolio = [
        {"account_id": "bs1", "sec_type": "bond", "isin": "RU000ROT1", "quantity": 4},
        {"account_id": "bs1", "sec_type": "bond", "isin": "RU000FIX1", "quantity": 4},
    ]
    view = {
        "date": TODAY.isoformat(),
        "rotation": {"buys": 1, "missing_positions": 0, "found": True},
        "swaps": [
            # Г просила продать 10, осталось 4 -> строка убирается, rotation.found -> False
            {"id": 1, "account_id": "bs1", "isin": "RU000ROT1", "status": "shown",
             "quantity": 10, "cost_rub": 10_000.0, "price_limit": 99.0,
             "details": {"sign": "Г", "account_id": "bs1", "net_benefit_rub": 650.0,
                         "pair": {"no": None, "isin": "RU000BUY1", "quantity": 10, "cost_rub": 9_800.0}}},
            # Е просила продать 10, осталось 4 -> остаётся продажа на 4 шт., но пара снята
            {"id": 2, "account_id": "bs1", "isin": "RU000FIX1", "status": "shown",
             "quantity": 10, "cost_rub": 10_000.0, "price_limit": 99.0,
             "details": {"sign": "Е", "account_id": "bs1", "gain_pp": 1.2,
                         "line": "• «Обл» (10 шт.): продать; на эти деньги купить №1.",
                         "pair": {"no": 1, "isin": "RU000BUY1", "quantity": 10, "cost_rub": 9_800.0}}},
        ],
    }
    rec = bs.reconcile_site_view(view, portfolio)
    assert len(rec["swaps"]) == 1
    row = rec["swaps"][0]
    assert row["isin"] == "RU000FIX1"
    assert row["quantity"] == 4
    assert row["cost_rub"] == 4_000.0
    assert row["details"]["pair"] is None
    assert row["details"]["gain_pp"] is None
    assert "купить" not in row["details"]["line"]
    assert rec["rotation"]["found"] is False


# ---------------------------------------------------------------------------
# 6. Частичный ввод продажи /sold и восстановление при /cancel (app.py)
# ---------------------------------------------------------------------------

def _seed_swap_pick(account_id: str, *, run_id: str = "swaprun1", qty: int = 10) -> int:
    orig_pair = {
        "secid": "BUY1", "isin": "RU000BUY1", "account_id": account_id, "account_type": "broker",
        "name": "Новая 1Р1", "no": None, "quantity": 10, "cost_rub": 9_800.0, "lot_size": 1,
        "price_limit": 98.0,
    }
    ids = db.save_bond_picks([{
        "account_id": account_id, "run_id": run_id, "kind": "swap",
        "isin": "RU000BSBOND1", "secid": "BSB1", "name": "Обл БС",
        "quantity": qty, "price_limit": 99.0, "cost_rub": 9_900.0,
        "details": {
            "account_id": account_id, "account_type": "broker", "sign": "Г",
            "line": "• «Обл БС» (10 шт.). Продать не дешевле 99% и купить «Новая 1Р1», 10 шт.",
            "gain_pp": 1.8, "net_benefit_rub": 720.0, "pair": orig_pair,
        },
    }])
    db.set_state(bs.STATE_VIEW, {"date": TODAY.isoformat(), "run_id": run_id, "content": [["swap", "RU000BSBOND1"]]})
    return ids[0]


def test_bond_swap_sold_guards_and_partial_sale_cancel_restores_pair(monkeypatch, client):
    acc_id = _seed_single_account(cash=10_000.0)
    db.save_portfolio([
        {"account_id": acc_id, "isin": "RU000BSBOND1", "secid": "BSB1", "name": "Обл БС",
         "sec_type": "bond", "quantity": 10, "value_rub": 10_000.0, "currency": "RUB"},
    ])
    pick_id = _seed_swap_pick(acc_id, run_id="swaprun1", qty=10)

    # 1) Рекалк активен -> 409
    monkeypatch.setattr(app_mod, "_is_recalc_active", lambda: True)
    r_recalc = client.post(f"/api/bond-picks/{pick_id}/sold", json={"quantity": 4}, headers=_auth_headers())
    assert r_recalc.status_code == 409
    monkeypatch.setattr(app_mod, "_is_recalc_active", lambda: False)

    # 2) bool в quantity -> 400
    r_bool = client.post(f"/api/bond-picks/{pick_id}/sold", json={"quantity": True}, headers=_auth_headers())
    assert r_bool.status_code == 400

    # 3) Устаревший STATE_VIEW["run_id"] -> 409 (в т.ч. run_id=None)
    db.set_state(bs.STATE_VIEW, {"date": TODAY.isoformat(), "run_id": None, "content": []})
    r_stale = client.post(f"/api/bond-picks/{pick_id}/sold", json={"quantity": 4}, headers=_auth_headers())
    assert r_stale.status_code == 409
    db.set_state(bs.STATE_VIEW, {"date": TODAY.isoformat(), "run_id": "swaprun1", "content": [["swap", "RU000BSBOND1"]]})

    # 4) Частичная продажа (4 из 10) -> 200, pair снята, в портфеле 6 шт.
    r_part = client.post(f"/api/bond-picks/{pick_id}/sold", json={"quantity": 4, "price": 99.5}, headers=_auth_headers())
    assert r_part.status_code == 200
    body = r_part.json()
    assert body["partial_sale"] is True
    assert body["pair_cleared"] is True

    row_after = db.get_bond_pick(pick_id)
    det_after = json.loads(row_after["details"])
    assert row_after["status"] == "sold"
    assert det_after["pair"] is None
    assert det_after["gain_pp"] is None
    assert det_after["net_benefit_rub"] is None
    assert det_after["partial_sale"] in (True, 1)
    assert "купить" not in det_after["line"]

    port_after = db.get_portfolio()
    assert port_after[0]["quantity"] == 6

    # 5) Отмена -> 200, 10 шт. восстановлены и исходная pair полностью вернулась
    r_cancel = client.post(f"/api/bond-picks/{pick_id}/cancel", headers=_auth_headers())
    assert r_cancel.status_code == 200
    assert r_cancel.json()["portfolio_changed"] is True

    row_restored = db.get_bond_pick(pick_id)
    det_restored = json.loads(row_restored["details"])
    assert row_restored["status"] == "shown"
    assert det_restored["pair"]["secid"] == "BUY1"
    assert det_restored["pair"]["quantity"] == 10
    assert det_restored["gain_pp"] == 1.8
    assert det_restored["net_benefit_rub"] == 720.0
    assert "купить «Новая 1Р1»" in det_restored["line"]
    assert det_restored["partial_sale"] is None
    assert db.get_portfolio()[0]["quantity"] == 10


def test_verify_swap_plan_best_offer_qty_and_lot_size_checks():
    holdings = [
        {"account_id": "bs1", "sec_type": "bond", "isin": "RU000S1", "quantity": 10},
        {"account_id": "bs1", "sec_type": "bond", "isin": "RU000S2", "quantity": 10},
        {"account_id": "bs1", "sec_type": "bond", "isin": "RU000S3", "quantity": 10},
    ]
    ev = {
        "swaps": [
            # Первая замена берёт 6 шт. из best_offer_qty=8 -> проходит
            {"account_id": "bs1", "isin": "RU000S1", "secid": "S1", "name": "S1",
             "sign": "Г", "sell_qty": 10, "qty": 10, "proceeds": 10_000.0, "sell_limit": 99.0,
             "pair": {"no": None, "isin": "RU000BUY", "secid": "BUY", "name": "BUY",
                      "quantity": 6, "buy_lot_size": 2, "cost_rub": 6_000.0, "best_offer_qty": 8}},
            # Вторая замена просит ещё 4 шт. того же RU000BUY (6 + 4 = 10 > 8) -> отсекается
            {"account_id": "bs1", "isin": "RU000S2", "secid": "S2", "name": "S2",
             "sign": "Г", "sell_qty": 10, "qty": 10, "proceeds": 10_000.0, "sell_limit": 99.0,
             "pair": {"no": None, "isin": "RU000BUY", "secid": "BUY", "name": "BUY",
                      "quantity": 4, "buy_lot_size": 2, "cost_rub": 4_000.0, "best_offer_qty": 8}},
            # Третья замена с некратным buy_lot_size (3 % 2 != 0) -> отсекается
            {"account_id": "bs1", "isin": "RU000S3", "secid": "S3", "name": "S3",
             "sign": "В", "sell_qty": 10, "qty": 10, "proceeds": 10_000.0, "sell_limit": 99.0,
             "pair": {"no": None, "isin": "RU000BUY2", "secid": "BUY2", "name": "BUY2",
                      "quantity": 3, "buy_lot_size": 2, "cost_rub": 3_000.0, "best_offer_qty": 10}},
        ],
        "sources": [],
    }
    bs.verify_swap_plan(ev, holdings, [])
    assert [v["isin"] for v in ev["swaps"]] == ["RU000S1"]


def test_site_render_reconciles_swap_view_after_external_partial_sale(monkeypatch):
    acc_id = _seed_single_account(cash=10_000.0)
    # В портфеле осталось только 4 шт., а сохранённая замена Г требует 10 шт.
    db.save_portfolio([
        {"account_id": acc_id, "isin": "RU000BSBOND1", "secid": "BSB1", "name": "Обл БС",
         "sec_type": "bond", "quantity": 4, "value_rub": 4_000.0, "currency": "RUB"},
    ], account_id=acc_id)
    _seed_swap_pick(acc_id, run_id="swaprun2", qty=10)
    db.set_state(bs.STATE_VIEW, {
        "date": TODAY.isoformat(), "run_id": "swaprun2",
        "content": [["swap", "RU000BSBOND1"]],
        "rotation": {"buys": 1, "missing_positions": 0},
    })
    _stub_snapshot_deps(
        monkeypatch,
        target_buys=[],
        rebal={"cash_avail_rub": 10_000.0, "lqdt_excess_net_rub": 0.0,
               "total_avail_rub": 10_000.0, "lqdt_fee_pct": 0.0},
        lqdt_sells=lambda *a, **k: [],
    )
    snap = _snap()
    assert snap["bond_sells"] == []
    assert snap["bond_swap"]["rotation"]["found"] is False


# ---------------------------------------------------------------------------
# 7. Регрессии по аудиту (п.5) и защита от nan/inf
# ---------------------------------------------------------------------------

def test_single_site_cash_plus_lqdt_uses_free_money_base_no_false_block(monkeypatch):
    _seed_single_account(cash=20_000.0, lqdt_val=40_000.0)
    seen_lqdt_args: dict[str, Any] = {}

    def fake_lqdt(portfolio, value_fn, cash_rub, short_value_rub=0.0, **kwargs):
        seen_lqdt_args["cash_rub"] = cash_rub
        seen_lqdt_args["short_value_rub"] = short_value_rub
        seen_lqdt_args["planned"] = kwargs.get("planned_buy_total_rub")
        # Продажа LQDT покрывает потребность сверх free_money (35 000 - 17 000 = 18 000)
        need_net = max(0.0, float(kwargs["planned_buy_total_rub"]) - float(cash_rub))
        return [{
            "isin": "RU000LQDTBS", "secid": "LQDT", "name": "ВИМ Ликвидность",
            "quantity": int(need_net), "value_rub": round(need_net, 2),
            "kind": "excess_lqdt_funding", "order": 53,
        }]

    _stub_snapshot_deps(
        monkeypatch,
        merged_rows=[
            {"id": 1, "kind": "pick", "status": "shown", "isin": "RU000PK1", "secid": "PK1",
             "quantity": 35, "cost_rub": 35_000.0, "details": {"lot_size": 1}},
        ],
        target_buys=[],
        rebal={"cash_avail_rub": 17_000.0, "lqdt_excess_net_rub": 35_000.0,
               "total_avail_rub": 52_000.0, "lqdt_fee_pct": 0.0},
        lqdt_sells=fake_lqdt,
    )
    # Имитируем вычет FEE_RESERVE_RUB = 3 000 в free_money (20 000 -> 17 000)
    monkeypatch.setattr(bp, "free_money", lambda acc, *a, **k: {
        "free_rub": 17_000.0, "report_date": TODAY.isoformat(),
        "redemptions_rub": 0.0, "coupons_net_rub": 0.0,
    })

    snap = _snap()
    assert seen_lqdt_args["cash_rub"] == pytest.approx(17_000.0)
    assert seen_lqdt_args["planned"] == pytest.approx(35_000.0)
    assert snap["budget_warning"] is None
    assert len(snap["bond_pick"]["rows"]) == 1
    assert any(s.get("kind") == "excess_lqdt_funding" for s in snap["bond_sells"])


def test_weekly_text_income_swap_with_ref_pair_has_no_none_qty():
    holdings = [
        {"account_id": "bs1", "sec_type": "bond", "isin": "RU000SELLB", "quantity": 30},
        {"account_id": "bs1", "sec_type": "bond", "isin": "RU000SELLG", "quantity": 10},
    ]
    ev = {
        "swaps": [
            {"account_id": "bs1", "account_type": "broker", "isin": "RU000SELLB", "secid": "SB",
             "name": "Обл Б", "sign": "Б", "sell_qty": 30, "qty": 30, "proceeds": 30_000.0,
             "sell_limit": 99.0, "net_yield": 13.5, "gain": 2.0, "gain_is_net": True,
             "pair": {"no": 1, "isin": "RU000TOP1", "secid": "TOP1", "name": "Топ 1",
                      "quantity": 150, "cost_rub": 150_000.0, "price_limit": 98.5, "net_yield": 15.5}},
            {"account_id": "bs1", "account_type": "broker", "isin": "RU000SELLG", "secid": "SG",
             "name": "Обл Г", "sign": "Г", "sell_qty": 10, "qty": 10, "proceeds": 10_000.0,
             "sell_limit": 99.0, "net_yield": 13.0, "gain": 2.5, "gain_is_net": True,
             "pair": {"no": None, "isin": "RU000BUY2", "secid": "B2", "name": "Новая 2",
                      "quantity": 9, "cost_rub": 9_000.0, "price_limit": 99.0,
                      "net_yield": 15.5, "net_benefit_rub": 600.0}},
        ],
        "sources": [],
    }
    bs.verify_swap_plan(ev, holdings, [{"isin": "RU000TOP1", "cost_rub": 150_000.0}])
    assert ev["swaps"][0]["pair"]["quantity"] is None
    txt = bs.weekly_text([], ev["swaps"], [])
    assert "None шт." not in txt
    assert "«Топ 1» на сумму продажи (не дороже 98,5%)" in txt


def test_dual_site_bs_tax_unknown_keeps_iis_lqdt_funded_buys(monkeypatch):
    bs_id, iis_id = _seed_dual_accounts(bs_cash=0.0, iis_cash=0.0)
    seen: dict[str, Any] = {}

    def fake_lqdt(*a, **k):
        seen["planned"] = dict(k.get("planned_buys_by_account") or {})
        return [
            {"account_id": iis_id, "isin": "RU000LQDTIIS", "secid": "LQDT", "name": "LQDT",
             "quantity": 45_000, "value_rub": 45_000.0, "kind": "excess_lqdt_funding", "order": 53},
        ]

    _stub_snapshot_deps(
        monkeypatch,
        merged_rows=[
            {"id": 1, "kind": "pick", "status": "shown", "account_id": bs_id,
             "isin": "RU000PICKBS1", "secid": "PKBS1", "quantity": 10, "cost_rub": 10_000.0,
             "details": {"account_id": bs_id, "lot_size": 1}},
            {"id": 2, "kind": "pick", "status": "shown", "account_id": iis_id,
             "isin": "RU000PICKIS1", "secid": "PKIS1", "quantity": 45, "cost_rub": 45_000.0,
             "details": {"account_id": iis_id, "lot_size": 1}},
        ],
        target_buys=[],
        budgets={
            "lqdt_fee_pct": 0.0,
            "ordered_ids": [bs_id, iis_id],
            "accounts": {
                bs_id: {"account_id": bs_id, "account_type": "broker", "fresh": False,
                        "tax_unknown": True, "cash_avail_rub": 0.0, "forced_sell_net_rub": 0.0,
                        "lqdt_excess_net_rub": 0.0, "total_avail_rub": 0.0},
                iis_id: {"account_id": iis_id, "account_type": "iis3", "fresh": True,
                         "cash_avail_rub": 0.0, "forced_sell_net_rub": 0.0,
                         "lqdt_excess_net_rub": 50_000.0, "total_avail_rub": 50_000.0},
            },
        },
        lqdt_sells=fake_lqdt,
    )
    snap = _snap()
    by_acc = {g["account_id"]: g for g in snap["buy_groups"]}
    assert by_acc[bs_id]["budget_warning"]
    assert by_acc[bs_id]["bond_rows"] == []
    assert by_acc[iis_id]["budget_warning"] is None
    assert len(by_acc[iis_id]["bond_rows"]) == 1
    assert seen["planned"][bs_id] == 0.0
    assert seen["planned"][iis_id] == 45_000.0
    assert any(s.get("account_id") == iis_id and s.get("kind") == "excess_lqdt_funding" for s in snap["bond_sells"])


def test_reconcile_held_qty_and_protective_partial_sale_remainder(monkeypatch, client):
    # 1) held_qty сверка: устаревшая Г скрывается, А уменьшается на уже проданное
    view = {
        "date": TODAY.isoformat(),
        "rotation": {"buys": 1, "missing_positions": 0, "found": True},
        "swaps": [
            {"id": 1, "account_id": "bs1", "isin": "RU000ROT50", "status": "shown",
             "quantity": 20, "cost_rub": 20_000.0, "price_limit": 99.0,
             "details": {"sign": "Г", "account_id": "bs1", "held_qty": 50, "net_benefit_rub": 800.0,
                         "pair": {"no": None, "isin": "RU000BUY1", "quantity": 20, "cost_rub": 19_500.0}}},
            {"id": 2, "account_id": "bs1", "isin": "RU000CAP30", "status": "shown",
             "quantity": 18, "cost_rub": 18_000.0, "price_limit": 99.0,
             "details": {"sign": "А", "account_id": "bs1", "held_qty": 30, "gain_pp": 1.2,
                         "line": "• «А»: продать 18 шт. и купить №1.",
                         "pair": {"no": 1, "isin": "RU000BUY1", "quantity": 18, "cost_rub": 17_500.0}}},
        ],
    }
    rec = bs.reconcile_site_view(view, [
        {"account_id": "bs1", "sec_type": "bond", "isin": "RU000ROT50", "quantity": 30},
        {"account_id": "bs1", "sec_type": "bond", "isin": "RU000CAP30", "quantity": 20},
    ])
    assert [r["isin"] for r in rec["swaps"]] == ["RU000CAP30"]
    assert rec["swaps"][0]["quantity"] == 8
    assert rec["swaps"][0]["details"]["pair"] is None
    assert rec["rotation"]["found"] is False
    # Когда А уже сокращена до предела (avail=12 <= 30-18) — исчезает
    rec_done = bs.reconcile_site_view(view, [
        {"account_id": "bs1", "sec_type": "bond", "isin": "RU000CAP30", "quantity": 12},
    ])
    assert rec_done["swaps"] == []

    # 2) Защитная продажа Е: 1-клик /sold после внешнего сокращения (12 из 20) не падает с 409
    acc_id = _seed_single_account(cash=10_000.0)
    db.save_portfolio([
        {"account_id": acc_id, "isin": "RU000FIX20", "secid": "FX20", "name": "Фикс 20",
         "sec_type": "bond", "quantity": 12, "value_rub": 12_000.0, "currency": "RUB"},
    ], account_id=acc_id)
    (pid_oneclick,) = db.save_bond_picks([{
        "account_id": acc_id, "run_id": "rfix1", "kind": "swap",
        "isin": "RU000FIX20", "secid": "FX20", "name": "Фикс 20",
        "quantity": 20, "price_limit": 99.0, "cost_rub": 20_000.0,
        "details": {"account_id": acc_id, "sign": "Е", "held_qty": 20, "reason": "решение 15.11"},
    }])
    db.set_state(bs.STATE_VIEW, {"date": TODAY.isoformat(), "run_id": "rfix1", "content": [["swap", "RU000FIX20"]]})
    r_one = client.post(f"/api/bond-picks/{pid_oneclick}/sold", json={}, headers=_auth_headers())
    assert r_one.status_code == 200
    assert db.get_portfolio() == []

    # 3) Частичная продажа защитной Е (10 из 20): сохраняет остаток на сайте, отмену и блокирует дубль
    db.save_portfolio([
        {"account_id": acc_id, "isin": "RU000FIX20", "secid": "FX20", "name": "Фикс 20",
         "sec_type": "bond", "quantity": 20, "value_rub": 20_000.0, "currency": "RUB"},
    ], account_id=acc_id)
    (pid_part,) = db.save_bond_picks([{
        "account_id": acc_id, "run_id": "rfix2", "kind": "swap",
        "isin": "RU000FIX20", "secid": "FX20", "name": "Фикс 20",
        "quantity": 20, "price_limit": 99.0, "cost_rub": 20_000.0,
        "details": {"account_id": acc_id, "sign": "Е", "held_qty": 20, "reason": "решение 15.11",
                    "pair": {"no": 1, "isin": "RU000BUY1", "name": "Куп1", "quantity": 20, "price_limit": 99.0}},
    }])
    db.set_state(bs.STATE_VIEW, {"date": TODAY.isoformat(), "run_id": "rfix2", "content": [["swap", "RU000FIX20"]]})

    r_part = client.post(f"/api/bond-picks/{pid_part}/sold", json={"quantity": 10}, headers=_auth_headers())
    assert r_part.status_code == 200
    assert r_part.json()["partial_sale"] is True
    assert r_part.json()["remaining_qty"] == 10
    # Дублирующая продажа запрещена
    assert client.post(f"/api/bond-picks/{pid_part}/sold", json={"quantity": 10}, headers=_auth_headers()).status_code == 409

    _stub_snapshot_deps(
        monkeypatch,
        merged_rows=[],
        target_buys=[],
        rebal={"cash_avail_rub": 10_000.0, "lqdt_excess_net_rub": 0.0, "total_avail_rub": 10_000.0, "lqdt_fee_pct": 0.0},
        lqdt_sells=lambda *a, **k: [],
    )
    snap = _snap()
    assert len(snap["bond_sells"]) == 1
    sell = snap["bond_sells"][0]
    assert sell["id"] is None
    assert sell["urgent"] is True
    assert sell["quantity"] == 10
    assert sell["cost_rub"] == pytest.approx(10_000.0)
    assert "продано 10 шт., осталось продать 10 шт." in sell["reason"]

    # Отмена полностью восстанавливает 20 шт. и статус shown
    r_cancel = client.post(f"/api/bond-picks/{pid_part}/cancel", headers=_auth_headers())
    assert r_cancel.status_code == 200
    assert db.get_portfolio()[0]["quantity"] == 20
    restored = db.get_bond_pick(pid_part)
    assert restored["status"] == "shown"
    assert json.loads(restored["details"])["remaining_qty"] is None


def test_site_clears_stale_sources_d_on_budget_block_single(monkeypatch):
    _seed_single_account(cash=5_000.0)
    _stub_snapshot_deps(
        monkeypatch,
        target_buys=[],
        rebal={"cash_avail_rub": 5_000.0, "lqdt_excess_net_rub": 0.0,
               "total_avail_rub": 5_000.0, "lqdt_fee_pct": 0.0},
        lqdt_sells=lambda *a, **k: [],
    )
    monkeypatch.setattr(bs, "merged_view", lambda *a, **k: {
        "rows": [{"id": 1, "kind": "pick", "status": "shown", "isin": "RU000PK1", "secid": "PK1",
                  "quantity": 10, "cost_rub": 10_000.0, "details": {"lot_size": 1}}],
        "sources": [{"id": 9, "isin": "RU000SRC1", "status": "shown",
                     "details": {"sign": "Д", "pair": {"isin": "RU000PK1"}}}],
    })
    snap_single = _snap()
    assert snap_single["budget_warning"]
    assert snap_single["bond_pick"]["rows"] == []
    assert snap_single["bond_pick"]["sources"] == []


def test_site_clears_stale_sources_d_on_budget_block_dual(monkeypatch):
    bs_id, iis_id = _seed_dual_accounts(bs_cash=5_000.0, iis_cash=20_000.0)
    _stub_snapshot_deps(
        monkeypatch,
        target_buys=[],
        budgets={
            "lqdt_fee_pct": 0.0,
            "ordered_ids": [bs_id, iis_id],
            "accounts": {
                bs_id: {"account_id": bs_id, "account_type": "broker", "fresh": True,
                        "cash_avail_rub": 5_000.0, "forced_sell_net_rub": 0.0,
                        "lqdt_excess_net_rub": 0.0, "total_avail_rub": 5_000.0},
                iis_id: {"account_id": iis_id, "account_type": "iis3", "fresh": True,
                         "cash_avail_rub": 20_000.0, "forced_sell_net_rub": 0.0,
                         "lqdt_excess_net_rub": 0.0, "total_avail_rub": 20_000.0},
            },
        },
        lqdt_sells=lambda *a, **k: [],
    )
    monkeypatch.setattr(bs, "merged_view", lambda *a, **k: {
        "rows": [
            {"id": 1, "kind": "pick", "status": "shown", "account_id": bs_id,
             "isin": "RU000PKBS", "secid": "PKBS", "quantity": 10, "cost_rub": 10_000.0,
             "details": {"account_id": bs_id, "lot_size": 1}},
            {"id": 2, "kind": "pick", "status": "shown", "account_id": iis_id,
             "isin": "RU000PKIS", "secid": "PKIS", "quantity": 10, "cost_rub": 10_000.0,
             "details": {"account_id": iis_id, "lot_size": 1}},
        ],
        "sources": [
            {"id": 11, "account_id": bs_id, "isin": "RU000BSBOND1", "status": "shown",
             "details": {"sign": "Д", "account_id": bs_id, "pair": {"isin": "RU000PKBS"}}},
            {"id": 12, "account_id": iis_id, "isin": "RU000IISBND1", "status": "shown",
             "details": {"sign": "Д", "account_id": iis_id, "pair": {"isin": "RU000PKIS"}}},
        ],
    })
    snap_dual = _snap()
    assert [s["account_id"] for s in snap_dual["bond_pick"]["sources"]] == [iis_id]


def test_nan_inf_inputs_fail_closed(monkeypatch):
    # bond_picker._check_budget_picks не пропускает nan/inf в лимитах
    pk = _fake_pick("N1", cost_rub=5_000.0, quantity=5)
    assert bp._check_budget_picks([pk], max_bond_rub=float("nan"), max_total_rub=10_000.0) is not None
    assert bp._check_budget_picks([pk], max_bond_rub=10_000.0, max_total_rub=float("inf")) is not None
    assert bp._check_budget_picks([pk], max_bond_rub=10_000.0, max_total_rub=10_000.0, fund_spent_rub=float("nan")) is not None
    assert bp._check_budget_picks([pk], max_bond_rub=10_000.0, max_total_rub=10_000.0,
                                  cash_cover_rub=float("nan"), allow_lqdt=False) is not None

    # verify_swap_plan и reconcile_site_view отсекают nan/inf в остатках и цене пары
    ev = {
        "swaps": [
            {"account_id": "bs1", "isin": "RU000S1", "secid": "S1", "name": "S1",
             "sign": "Г", "sell_qty": 10, "qty": 10, "proceeds": 10_000.0, "sell_limit": 99.0,
             "pair": {"no": None, "isin": "RU000BUY1", "quantity": 10, "cost_rub": float("nan")}},
            {"account_id": "bs1", "isin": "RU000S2", "secid": "S2", "name": "S2",
             "sign": "Г", "sell_qty": 10, "qty": 10, "proceeds": 10_000.0, "sell_limit": 99.0,
             "pair": {"no": None, "isin": "RU000BUY2", "quantity": 10, "cost_rub": 9_000.0}},
        ],
        "sources": [],
    }
    bs.verify_swap_plan(ev, [
        {"account_id": "bs1", "sec_type": "bond", "isin": "RU000S1", "quantity": 10},
        {"account_id": "bs1", "sec_type": "bond", "isin": "RU000S2", "quantity": float("inf")},
    ], [])
    assert ev["swaps"] == []

    rec = bs.reconcile_site_view(
        {"swaps": [{"id": 1, "account_id": "bs1", "isin": "RU000S2", "status": "shown",
                    "quantity": 10, "cost_rub": 10_000.0,
                    "details": {"sign": "Г", "account_id": "bs1",
                                "pair": {"no": None, "isin": "RU000B", "quantity": 10, "cost_rub": float("nan")}}}]},
        [{"account_id": "bs1", "sec_type": "bond", "isin": "RU000S2", "quantity": float("nan")}],
    )
    assert rec["swaps"] == []

    # app._render_snapshot не падает на lot_size=inf и не пропускает need_rub=nan / value_rub=nan
    _seed_single_account(cash=20_000.0, lqdt_val=20_000.0)
    _stub_snapshot_deps(
        monkeypatch,
        merged_rows=[{"id": 1, "kind": "pick", "status": "shown", "isin": "RU000PK1", "secid": "PK1",
                      "quantity": 10, "cost_rub": 10_000.0, "details": {"lot_size": float("inf")}}],
        target_buys=[],
        rebal={"cash_avail_rub": 20_000.0, "lqdt_excess_net_rub": 0.0, "total_avail_rub": 20_000.0, "lqdt_fee_pct": 0.0},
        lqdt_sells=lambda *a, **k: [],
    )
    snap_inf = _snap()
    assert snap_inf["budget_warning"] == "Не удалось проверить стоимость подбора."
    assert snap_inf["bond_pick"]["rows"] == []

    _stub_snapshot_deps(
        monkeypatch,
        merged_rows=[{"id": 1, "kind": "pick", "status": "shown", "isin": "RU000PK1", "secid": "PK1",
                      "quantity": 15, "cost_rub": 15_000.0, "details": {"lot_size": 1}}],
        target_buys=[],
        rebal={"cash_avail_rub": 2_000.0, "lqdt_excess_net_rub": 15_000.0, "total_avail_rub": 17_000.0, "lqdt_fee_pct": 0.0},
        lqdt_sells=lambda *a, **k: [{"isin": "RU000LQDTBS", "secid": "LQDT", "value_rub": float("nan"), "kind": "excess_lqdt_funding"}],
    )
    snap_nan_lqdt = _snap()
    assert snap_nan_lqdt["budget_warning"] == "Продажа LQDT не покрывает план покупок."
    assert snap_nan_lqdt["bond_pick"]["rows"] == []


def test_reconcile_site_view_rotation_flag_without_and_with_empty_swaps():
    # Краткое состояние без ключа swaps сохраняет переданный признак rotation.found
    rec_short = bs.reconcile_site_view({"rotation": {"found": True}}, [])
    assert rec_short["rotation"]["found"] is True

    # Явно переданный пустой список swaps пересчитывает rotation.found по очищенным строкам
    rec_empty = bs.reconcile_site_view({"rotation": {"found": True}, "swaps": []}, [])
    assert rec_empty["swaps"] == []
    assert rec_empty["rotation"]["found"] is False
