"""Тесты БД (db.py): миграция схемы на (account_id, isin), изоляция счетов БС/ИИС-3, отказ от перезаписи ISIN."""
from __future__ import annotations

from datetime import datetime
import sqlite3

import pytest

import db


@pytest.mark.parametrize("until", ["2030-01-01", "2026-11-25", None])
def test_legacy_unseen_bond_picks_are_migrated_once_without_rewriting_history(monkeypatch, until):
    import assumed

    now = datetime.fromisoformat("2026-11-30T14:00:00+03:00")

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(db, "datetime", FixedClock)
    periods = [{"from": "2026-11-20T14:00:00+03:00", "to": "2026-11-22"}]
    if not until:
        periods.append({"from": "2026-11-24T11:00:00+00:00", "to": "2026-11-25", "pending": True})
    db.set_state("vacation_periods", periods)
    db.set_state("vacation_since", "2026-11-24T11:00:00+00:00")
    db.set_state("vacation_until", until)
    pending = {"text": "Старая незавершённая сводка"}
    db.set_state("vacation_return_pending", pending if not until else None)
    with db.get_conn() as conn:
        conn.execute("DELETE FROM agent_state WHERE key = ?", (db.UNSEEN_BOND_PICKS_KEY,))

    stamps = ["2026-11-20 10:59:59", "2026-11-20 11:00:00", "2026-11-22", "2026-11-23T00:00:00+03:00",
              "2026-11-29T12:01:00+03:00", "2026-11-30T14:00:00+03:00"]
    before, first, last, gap, unseen, after = db.save_bond_picks(
        {"run_id": "test", "kind": "pick", "isin": "BOND", "created_at": stamp} for stamp in stamps
    )
    db.set_bond_pick_status(last, "bought", qty=1)
    rows = db.get_bond_picks()

    def reopen():
        db._INITIALIZED_PATHS.discard(db.DB_PATH)
        db.init_db()

    reopen()
    assert set(db.get_state(db.UNSEEN_BOND_PICKS_KEY)) == {first, last, unseen}
    assert db.get_bond_picks() == rows
    assert db.get_state("vacation_periods") == periods
    assert db.get_state("vacation_until") == until
    assert db.get_state("vacation_return_pending") == (pending if not until else None)

    reconciled = []
    monkeypatch.setattr(assumed, "_check_bond", lambda isin, visible, *args: reconciled.extend(visible) or [])
    assumed._reconcile_bonds({"report_date": "2026-11-29"}, {"BOND": 1}, {}, "2026-11-30", "2026-11-30")
    assert [row["id"] for row in reconciled] == [before, last, gap, after]

    now = datetime.fromisoformat("2026-12-01T14:00:00+03:00")
    reopen()
    assert set(db.get_state(db.UNSEEN_BOND_PICKS_KEY)) == {first, last, unseen}
    assert db.get_bond_picks() == rows


def test_cost_migration_shifts_old_ideas_once_and_is_idempotent(tmp_path, monkeypatch):
    """Идеи, оценённые со старой комиссией 0,1%, один раз приводятся к 0,4%; повторный запуск и новые оценки не трогаются."""
    import learning
    path = tmp_path / "mig.db"
    monkeypatch.setattr(db, "DB_PATH", path)
    db._INITIALIZED_PATHS.discard(path)
    db.init_db()
    with db.get_conn() as conn:
        conn.execute("DELETE FROM agent_state WHERE key = ?", (db.IDEA_COST_MIGRATION,))
        for sig, ex in (("stock_dip_buy", 1.0), ("div_rally", 1.0)):
            conn.execute(
                "INSERT INTO sent_ideas (source_type, signal_type, action, name, ticker_or_isin, direction, horizon_days, in_stats, "
                "evaluated_at, excess_pct, outcome, cost_pct) VALUES ('market_idea', ?, 'x', ?, ?, 1, 20, 1, '2026-11-01', ?, 'win', NULL)",
                (sig, sig, sig, ex))
        for stamp in ("2026-11-18T09:04:39+00:00", "2026-11-18T09:04:40+00:00"):   # по обе стороны границы
            conn.execute(
                "INSERT INTO sent_ideas (source_type, signal_type, action, name, ticker_or_isin, direction, horizon_days, in_stats, "
                "evaluated_at, excess_pct, outcome, cost_pct) VALUES ('market_idea', 'stock_dip_buy', 'x', ?, ?, 1, 20, 1, ?, 1.0, 'win', NULL)",
                ("edge_" + stamp[-14:-6], "e", stamp))
        conn.execute(  # уже оценена новым кодом — cost_pct есть
            "INSERT INTO sent_ideas (source_type, signal_type, action, name, ticker_or_isin, direction, horizon_days, in_stats, "
            "evaluated_at, excess_pct, outcome, cost_pct) VALUES ('market_idea', 'stock_dip_buy', 'x', 'new', 'new', 1, 20, 1, "
            "'2026-11-19', 1.0, 'win', 0.4)")
        conn.commit()
    with db.get_conn() as conn:
        db._migrate_idea_cost_pct(conn)
        conn.commit()
        rows = {r[0]: (r[1], r[2], r[3]) for r in conn.execute("SELECT name, excess_pct, outcome, cost_pct FROM sent_ideas")}
        delta = learning.COMMISSION_PCT - db.OLD_COMMISSION_PCT
        assert rows["stock_dip_buy"][0] == pytest.approx(1.0 - delta) and rows["stock_dip_buy"][2] == pytest.approx(0.4)
        sig = learning.SIGNALS["div_rally"]
        assert rows["div_rally"][0] == pytest.approx(1.0 if sig.cost_pct is not None else 1.0 - delta)
        assert rows["new"] == (1.0, "win", 0.4)
        assert rows["edge_09:04:39"][0] == pytest.approx(1.0 - delta)          # до границы — со сдвигом
        assert rows["edge_09:04:40"][0] == 1.0 and rows["edge_09:04:40"][2] == pytest.approx(0.4)   # с границы — уже 0,4%, без сдвига
        db._migrate_idea_cost_pct(conn)          # второй запуск — флаг, ничего не меняется
        again = {r[0]: r[1] for r in conn.execute("SELECT name, excess_pct FROM sent_ideas")}
        assert again["stock_dip_buy"] == rows["stock_dip_buy"][0]


def _legacy_schema_db(path):
    """Создаёт старую схему БД без таблицы accounts и с PRIMARY KEY(isin)."""
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE portfolio (
            isin TEXT PRIMARY KEY,
            secid TEXT,
            name TEXT NOT NULL,
            sec_type TEXT NOT NULL,
            quantity REAL NOT NULL,
            currency TEXT NOT NULL DEFAULT 'RUB',
            report_price REAL,
            live_price REAL,
            price_change_pct REAL,
            ytm REAL,
            maturity_date TEXT,
            offer_date TEXT,
            coupon_rate REAL,
            value_rub REAL,
            coupon_freq INTEGER,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE user_trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            idea_id INTEGER UNIQUE,
            isin TEXT,
            secid TEXT,
            sec_type TEXT,
            name TEXT,
            direction INTEGER NOT NULL,
            entry_price REAL NOT NULL,
            benchmark TEXT,
            bench_entry REAL,
            target_pct REAL,
            horizon_days INTEGER,
            opened_at TEXT NOT NULL,
            last_price REAL,
            last_bench REAL,
            updated_at TEXT,
            alerts_sent TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT 'open',
            exit_price REAL,
            closed_at TEXT
        );
        CREATE TABLE account_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            report_date TEXT NOT NULL UNIQUE,
            securities_rub REAL NOT NULL,
            cash_rub REAL NOT NULL,
            total_rub REAL NOT NULL,
            shorts_rub REAL NOT NULL DEFAULT 0,
            key_rate REAL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE monthly_cashflows (
            isin TEXT NOT NULL,
            name TEXT NOT NULL,
            pay_date TEXT NOT NULL,
            coupon_rub REAL NOT NULL DEFAULT 0,
            amort_rub REAL NOT NULL DEFAULT 0,
            synced_at TEXT NOT NULL,
            PRIMARY KEY (isin, pay_date)
        );
        CREATE TABLE bond_picks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'pick',
            isin TEXT NOT NULL,
            secid TEXT,
            name TEXT NOT NULL,
            price_limit REAL,
            quantity INTEGER,
            bought_qty INTEGER,
            bought_price REAL,
            status TEXT NOT NULL DEFAULT 'shown',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE agent_state (
            key TEXT PRIMARY KEY,
            value TEXT,
            updated_at TEXT NOT NULL
        );
        """
    )
    conn.execute(
        "INSERT INTO portfolio (isin, secid, name, sec_type, quantity, currency, value_rub, updated_at) "
        "VALUES ('RU000LQDT', 'LQDT', 'ВИМ Ликвидность', 'stock', 1000, 'RUB', 150000, '2026-12-01T10:00:00Z')"
    )
    conn.execute(
        "INSERT INTO account_snapshots (report_date, securities_rub, cash_rub, total_rub, shorts_rub, created_at) "
        "VALUES ('2026-12-01', 150000, 1000, 151000, 0, '2026-12-01T10:00:00Z')"
    )
    conn.execute(
        "INSERT INTO monthly_cashflows (isin, name, pay_date, coupon_rub, amort_rub, synced_at) "
        "VALUES ('RU000BOND', 'ОФЗ', '2026-12-15', 500, 0, '2026-12-01T10:00:00Z')"
    )
    conn.execute(
        "INSERT INTO bond_picks (run_id, kind, isin, secid, name, status, created_at, updated_at) "
        "VALUES ('run1', 'pick', 'RU000BOND', 'SU26238', 'ОФЗ 26238', 'shown', '2026-12-01', '2026-12-01')"
    )
    conn.execute(
        "INSERT INTO user_trades (isin, secid, sec_type, name, direction, entry_price, opened_at, status) "
        "VALUES ('RU000LQDT', 'LQDT', 'stock', 'ВИМ Ликвидность', 1, 150, '2026-12-01', 'open')"
    )
    conn.commit()
    conn.close()


def test_migrate_legacy_db_and_adopt_real_broker_without_data_loss(tmp_path, monkeypatch):
    legacy_path = tmp_path / "legacy.db"
    _legacy_schema_db(legacy_path)
    monkeypatch.setattr(db, "DB_PATH", legacy_path)
    db.init_db(legacy_path)

    accounts = db.get_accounts()
    assert len(accounts) == 1
    assert accounts[0]["account_id"] == db.DEFAULT_ACCOUNT_ID
    assert accounts[0]["account_type"] == "broker"
    assert db.has_iis3() is False

    portfolio = db.get_portfolio()
    assert len(portfolio) == 1
    assert portfolio[0]["account_id"] == db.DEFAULT_ACCOUNT_ID
    assert portfolio[0]["isin"] == "RU000LQDT"
    assert len(db.get_account_snapshots()) == 1
    assert len(db.get_monthly_cashflows("2026-12")) == 1

    # Реальный отчёт БС (DEMOBS) переносит legacy default_broker без дублей
    assert db.adopt_default_broker_account("DEMOBS") is True
    assert db.get_account(db.DEFAULT_ACCOUNT_ID) is None
    assert db.get_account("DEMOBS")["account_type"] == "broker"
    migrated = db.get_portfolio()
    assert len(migrated) == 1
    assert migrated[0]["account_id"] == "DEMOBS"
    assert db.get_account_snapshots(account_id="DEMOBS")[0]["account_id"] == "DEMOBS"
    assert db.get_monthly_cashflows("2026-12")[0]["account_id"] == "DEMOBS"
    assert db.get_trades()[0]["account_id"] == "DEMOBS"
    assert db.get_bond_picks()[0]["account_id"] == "DEMOBS"


def test_duplicate_isin_across_broker_and_iis3_never_overwrites(tmp_path, monkeypatch):
    db_path = tmp_path / "dual.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    db.init_db(db_path)

    db.upsert_account({"account_id": "DEMOBS", "account_type": "broker", "cash_rub": 5_000.0, "report_date": "2026-12-07"})
    db.upsert_account({"account_id": "DEMOIS", "account_type": "iis3", "opened_at": "2026-02-10", "cash_rub": 20_000.0, "report_date": "2026-12-07"})
    assert db.has_iis3() is True

    db.save_portfolio([
        {"isin": "RU000SAME", "secid": "LQDT", "name": "ВИМ Ликвидность", "sec_type": "stock",
         "quantity": 100.0, "currency": "RUB", "value_rub": 15_000.0},
    ], account_id="DEMOBS")
    db.save_portfolio([
        {"isin": "RU000SAME", "secid": "LQDT", "name": "ВИМ Ликвидность", "sec_type": "stock",
         "quantity": 300.0, "currency": "RUB", "value_rub": 45_000.0},
    ], account_id="DEMOIS")

    all_rows = db.get_portfolio()
    assert len(all_rows) == 2
    by_acc = {r["account_id"]: r for r in all_rows}
    assert by_acc["DEMOBS"]["quantity"] == 100.0 and by_acc["DEMOBS"]["account_type"] == "broker"
    assert by_acc["DEMOIS"]["quantity"] == 300.0 and by_acc["DEMOIS"]["account_type"] == "iis3"

    # Обновление одного счёта (БС) не удаляет и не перезаписывает позицию ИИС-3
    db.save_portfolio([
        {"isin": "RU000NEW", "secid": "NEW", "name": "Новая БС", "sec_type": "bond",
         "quantity": 10.0, "currency": "RUB", "value_rub": 10_000.0},
    ], account_id="DEMOBS")
    iis_rows = db.get_portfolio(account_id="DEMOIS")
    assert len(iis_rows) == 1 and iis_rows[0]["isin"] == "RU000SAME" and iis_rows[0]["quantity"] == 300.0

    # Частичная продажа и откат изолированы внутри выбранного account_id
    db.save_portfolio([
        {"isin": "RU000BOND", "secid": "BOND1", "name": "Облигация БС", "sec_type": "bond", "quantity": 10.0, "currency": "RUB", "value_rub": 10_000.0},
    ], account_id="DEMOBS")
    db.save_portfolio([
        {"isin": "RU000SAME", "secid": "LQDT", "name": "ВИМ Ликвидность", "sec_type": "stock", "quantity": 300.0, "currency": "RUB", "value_rub": 45_000.0},
        {"isin": "RU000BOND", "secid": "BOND1", "name": "Облигация ИИС", "sec_type": "bond", "quantity": 20.0, "currency": "RUB", "value_rub": 20_000.0},
    ], account_id="DEMOIS")

    undo = db.sell_portfolio_bond("RU000BOND", 5, account_id="DEMOIS")
    assert undo and undo["row"]["account_id"] == "DEMOIS"
    assert db.get_portfolio(account_id="DEMOBS")[0]["quantity"] == 10.0
    assert {r["isin"]: r["quantity"] for r in db.get_portfolio(account_id="DEMOIS")}["RU000BOND"] == 15.0
    db.unsell_portfolio_bond(undo)
    assert {r["isin"]: r["quantity"] for r in db.get_portfolio(account_id="DEMOIS")}["RU000BOND"] == 20.0


def test_iis_lock_until_table_and_report_imports(tmp_path, monkeypatch):
    assert db.iis_lock_until("2024-02-29") == "2029-02-28"
    assert db.iis_lock_until("2026-06-15") == "2031-06-15"
    assert db.iis_lock_until("2027-01-10") == "2033-01-10"
    assert db.iis_lock_until("2031-01-10") == "2041-01-10"

    db_path = tmp_path / "imports.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    db.init_db(db_path)
    assert db.record_report_import("DEMOIS", "2026-12-07", "hash123") is True
    assert db.record_report_import("DEMOIS", "2026-12-07", "hash123") is False
    assert len(db.get_report_imports("DEMOIS")) == 1

    # «Оставляю» (bond_swap_keeps) изолировано по счетам
    db.keep_swap_bond("RU000A10SAM0", "2027-01-01", account_id="DEMOBS")
    assert db.get_swap_keeps("2026-12-08", account_id="DEMOBS") == {"RU000A10SAM0"}
    assert db.get_swap_keeps("2026-12-08", account_id="DEMOIS") == set()
    assert db.get_swap_keeps_by_account("2026-12-08") == {("DEMOBS", "RU000A10SAM0")}

    # «Не предлагать» (bond_pick_mutes) — та же изоляция по счёту (F2)
    db.mute_bond("RU000A10MUT0", "2027-01-01", account_id="DEMOBS")
    assert db.get_bond_mutes("2026-12-08", account_id="DEMOBS") == {"RU000A10MUT0"}
    assert db.get_bond_mutes("2026-12-08", account_id="DEMOIS") == set()
    assert db.get_bond_mutes_by_account("2026-12-08") == {("DEMOBS", "RU000A10MUT0")}


def test_sold_decision_isolates_dual_account_isin(tmp_path, monkeypatch):
    """Один ISIN на БС и ИИС: «Продал» без account_id не списывает; с account_id — только свой счёт (F1)."""
    db_path = tmp_path / "sold_dual.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    db.init_db(db_path)
    db.upsert_account({"account_id": "BS1", "account_type": "broker", "cash_rub": 1_000.0, "report_date": "2026-12-06"})
    db.upsert_account({"account_id": "IIS1", "account_type": "iis3", "cash_rub": 2_000.0, "report_date": "2026-12-06"})
    bond = {"isin": "RU000DUAL001", "secid": "DUAL1", "name": "Dual", "sec_type": "bond",
            "quantity": 10.0, "currency": "RUB", "value_rub": 10_000.0}
    db.save_portfolio([bond], account_id="BS1")
    db.save_portfolio([{**bond, "quantity": 5.0, "value_rub": 5_000.0}], account_id="IIS1")
    with db.get_conn() as conn:
        conn.execute(
            "INSERT INTO user_trades (account_id, isin, secid, name, direction, entry_price, opened_at, status) "
            "VALUES ('BS1', 'RU000DUAL001', 'DUAL1', 'Dual', 1, 100, '2026-01-01', 'open')"
        )
        conn.execute(
            "INSERT INTO user_trades (account_id, isin, secid, name, direction, entry_price, opened_at, status) "
            "VALUES ('IIS1', 'RU000DUAL001', 'DUAL1', 'Dual', 1, 100, '2026-01-01', 'open')"
        )
    idea = db.save_idea(
        "RU000DUAL001", "🔴 Продать", "", None, "тест",
        source_type="portfolio_alert", isin="RU000DUAL001", sec_type="bond", signal_type="bond_credit_stress",
    )
    need = db.record_decision(idea, "accepted", sold_confirmed=True)
    assert need.get("need_account") is True
    assert {p["account_id"] for p in db.get_portfolio() if p["isin"] == "RU000DUAL001"} == {"BS1", "IIS1"}

    sold = db.record_decision(idea, "accepted", sold_confirmed=True, account_id="BS1")
    assert sold["portfolio_changed"] == {"operation": "sold", "isin": "RU000DUAL001", "account_id": "BS1"}
    left = {p["account_id"]: p["quantity"] for p in db.get_portfolio() if p["isin"] == "RU000DUAL001"}
    assert left == {"IIS1": 5.0}
    with db.get_conn() as conn:
        statuses = {
            r[0]: r[1]
            for r in conn.execute("SELECT account_id, status FROM user_trades WHERE isin = 'RU000DUAL001'").fetchall()
        }
    assert statuses == {"BS1": "closed", "IIS1": "open"}


def test_portfolio_generation_is_per_account(tmp_path, monkeypatch):
    db_path = tmp_path / "gen.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    db.init_db(db_path)
    db.upsert_account({"account_id": "DEMOBS", "account_type": "broker", "cash_rub": 5_000.0, "report_date": "2026-12-06"})
    db.upsert_account({"account_id": "DEMOIS", "account_type": "iis3", "cash_rub": 20_000.0, "report_date": "2026-12-06"})
    item = [{"isin": "RU000LQDT", "secid": "LQDT", "name": "LQDT", "sec_type": "stock", "quantity": 10.0,
             "currency": "RUB", "value_rub": 1_000.0}]
    db.save_portfolio(item, account_id="DEMOBS")
    broker_gen = db.get_state("portfolio_generation:DEMOBS")
    assert broker_gen is not None
    db.save_portfolio([{**item[0], "quantity": 20.0, "value_rub": 2_000.0}], account_id="DEMOIS")
    # Отчёт ИИС-3 не должен менять поколение БС, иначе «Купил после отчёта» на БС перестаёт вычитаться.
    assert db.get_state("portfolio_generation:DEMOBS") == broker_gen
    assert db.get_state("portfolio_generation:DEMOIS") is not None
    assert db.get_state("portfolio_generation") is not None   # глобальный ключ сохранён для старых читателей


def test_sell_undo_uses_account_generation(tmp_path, monkeypatch):
    db_path = tmp_path / "undo.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    db.init_db(db_path)
    db.upsert_account({"account_id": "DEMOBS", "account_type": "broker", "cash_rub": 5_000.0, "report_date": "2026-12-06"})
    db.upsert_account({"account_id": "DEMOIS", "account_type": "iis3", "cash_rub": 20_000.0, "report_date": "2026-12-06"})
    bond = {"isin": "RU000A10UND1", "secid": "RU000A10UND1", "name": "Тест 1Р1", "sec_type": "bond",
            "quantity": 10.0, "currency": "RUB", "value_rub": 10_000.0}
    db.save_portfolio([bond], account_id="DEMOIS")
    undo = db.sell_portfolio_bond("RU000A10UND1", 4, account_id="DEMOIS")
    assert undo and undo["sold"] == 4 and undo["generation_scope"] == "account"
    # Отчёт другого счёта не должен снимать отмену «Продал» на ИИС-3.
    db.save_portfolio([{**bond, "isin": "SU26243", "secid": "SU26243", "name": "ОФЗ 26243"}], account_id="DEMOBS")
    assert db.unsell_portfolio_bond(undo) is True
    qty = next(p["quantity"] for p in db.get_portfolio() if p["isin"] == "RU000A10UND1" and p["account_id"] == "DEMOIS")
    assert qty == 10.0

    # Отчёт того же счёта отмену закрывает: остатки перезаписаны.
    undo2 = db.sell_portfolio_bond("RU000A10UND1", 3, account_id="DEMOIS")
    assert undo2
    db.save_portfolio([bond], account_id="DEMOIS")
    assert db.unsell_portfolio_bond(undo2) is False
