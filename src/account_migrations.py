"""Переход старой базы на несколько брокерских счетов и ИИС."""
from __future__ import annotations

import sqlite3

_PORTFOLIO_COLS = (
    "account_id", "isin", "name", "sec_type", "quantity", "currency", "report_price",
    "nominal", "aci", "coupon_date", "coupon_rate", "value_rub", "secid", "ytm",
    "offer_date", "faceunit", "duration_days", "live_price", "price_change_pct", "updated_at",
)


def _migrate_portfolio_multi_account(conn: sqlite3.Connection) -> None:
    """Переводит portfolio на композитный ключ (account_id, isin) без потери текущих позиций."""
    info = conn.execute("PRAGMA table_info(portfolio)").fetchall()
    if not info:
        return
    cols = [r[1] for r in info]
    pk_cols = {r[1] for r in info if r[5] > 0}
    if "account_id" in cols and pk_cols == {"account_id", "isin"}:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_portfolio_isin ON portfolio(isin)")
        return
    select_exprs = [("COALESCE(account_id, 'default_broker')" if "account_id" in cols else "'default_broker'") if c == "account_id"
                    else (c if c in cols else "NULL") for c in _PORTFOLIO_COLS]
    conn.execute("ALTER TABLE portfolio RENAME TO portfolio_old")
    conn.executescript(
        f"""
        CREATE TABLE portfolio (
            account_id TEXT NOT NULL DEFAULT 'default_broker',
            isin TEXT NOT NULL,
            name TEXT NOT NULL,
            sec_type TEXT NOT NULL CHECK(sec_type IN ('stock','bond','eurobond')),
            quantity REAL NOT NULL,
            currency TEXT NOT NULL,
            report_price REAL,
            nominal REAL,
            aci REAL,
            coupon_date TEXT,
            coupon_rate REAL,
            value_rub REAL,
            secid TEXT,
            ytm REAL,
            offer_date TEXT,
            faceunit TEXT,
            duration_days REAL,
            live_price REAL,
            price_change_pct REAL,
            updated_at TEXT,
            PRIMARY KEY (account_id, isin)
        );
        INSERT INTO portfolio ({', '.join(_PORTFOLIO_COLS)})
        SELECT {', '.join(select_exprs)} FROM portfolio_old;
        DROP TABLE portfolio_old;
        CREATE INDEX IF NOT EXISTS idx_portfolio_isin ON portfolio(isin);
        """
    )


def _migrate_account_snapshots_multi_account(conn: sqlite3.Connection) -> None:
    """Переводит account_snapshots на UNIQUE(account_id, report_date)."""
    cols = [r[1] for r in conn.execute("PRAGMA table_info(account_snapshots)").fetchall()]
    if not cols or "account_id" in cols:
        return
    copy_cols = ("report_date", "period_from", "total_rub", "securities_rub", "cash_rub",
                 "deposits_rub", "withdrawals_rub", "flows_known", "details", "created_at")
    col_set = set(cols)
    present = [c for c in copy_cols if c in col_set]
    conn.execute("ALTER TABLE account_snapshots RENAME TO account_snapshots_old")
    conn.executescript(
        f"""
        CREATE TABLE account_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id TEXT NOT NULL DEFAULT 'default_broker',
            report_date TEXT NOT NULL,
            period_from TEXT,
            total_rub REAL,
            securities_rub REAL,
            cash_rub REAL,
            deposits_rub REAL,
            withdrawals_rub REAL,
            flows_known INTEGER NOT NULL DEFAULT 0,
            details TEXT,
            created_at TEXT NOT NULL,
            UNIQUE (account_id, report_date)
        );
        INSERT INTO account_snapshots (account_id, {', '.join(present)})
        SELECT 'default_broker', {', '.join(present)} FROM account_snapshots_old;
        DROP TABLE account_snapshots_old;
        """
    )


def _migrate_monthly_cashflows_multi_account(conn: sqlite3.Connection) -> None:
    """Переводит monthly_cashflows на PRIMARY KEY (account_id, isin, pay_date)."""
    info = conn.execute("PRAGMA table_info(monthly_cashflows)").fetchall()
    if not info:
        return
    cols = [r[1] for r in info]
    pk_cols = {r[1] for r in info if r[5] > 0}
    if "account_id" in cols and pk_cols == {"account_id", "isin", "pay_date"}:
        return
    conn.execute("ALTER TABLE monthly_cashflows RENAME TO monthly_cashflows_old")
    conn.executescript(
        """
        CREATE TABLE monthly_cashflows (
            account_id TEXT NOT NULL DEFAULT 'default_broker',
            isin TEXT NOT NULL,
            name TEXT,
            pay_date TEXT NOT NULL,
            coupon_rub REAL DEFAULT 0,
            amort_rub REAL DEFAULT 0,
            PRIMARY KEY (account_id, isin, pay_date)
        );
        INSERT INTO monthly_cashflows (account_id, isin, name, pay_date, coupon_rub, amort_rub)
        SELECT 'default_broker', isin, name, pay_date, coupon_rub, amort_rub FROM monthly_cashflows_old;
        DROP TABLE monthly_cashflows_old;
        """
    )


def _migrate_bond_swap_keeps_multi_account(conn: sqlite3.Connection) -> None:
    """Переводит bond_swap_keeps на PRIMARY KEY (account_id, isin)."""
    info = conn.execute("PRAGMA table_info(bond_swap_keeps)").fetchall()
    if not info:
        return
    cols = [r[1] for r in info]
    pk_cols = {r[1] for r in info if r[5] > 0}
    if "account_id" in cols and pk_cols == {"account_id", "isin"}:
        return
    conn.execute("ALTER TABLE bond_swap_keeps RENAME TO bond_swap_keeps_old")
    conn.executescript(
        """
        CREATE TABLE bond_swap_keeps (
            account_id TEXT NOT NULL DEFAULT 'default_broker',
            isin TEXT NOT NULL,
            until TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (account_id, isin)
        );
        INSERT INTO bond_swap_keeps (account_id, isin, until, created_at)
        SELECT 'default_broker', isin, until, created_at FROM bond_swap_keeps_old;
        DROP TABLE bond_swap_keeps_old;
        """
    )


def _migrate_bond_pick_mutes_multi_account(conn: sqlite3.Connection) -> None:
    """Переводит bond_pick_mutes на PRIMARY KEY (account_id, isin) — симметрия с bond_swap_keeps."""
    info = conn.execute("PRAGMA table_info(bond_pick_mutes)").fetchall()
    if not info:
        return
    cols = [r[1] for r in info]
    pk_cols = {r[1] for r in info if r[5] > 0}
    if "account_id" in cols and pk_cols == {"account_id", "isin"}:
        return
    conn.execute("ALTER TABLE bond_pick_mutes RENAME TO bond_pick_mutes_old")
    conn.executescript(
        """
        CREATE TABLE bond_pick_mutes (
            account_id TEXT NOT NULL DEFAULT 'default_broker',
            isin TEXT NOT NULL,
            until TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (account_id, isin)
        );
        INSERT INTO bond_pick_mutes (account_id, isin, until, created_at)
        SELECT 'default_broker', isin, until, created_at FROM bond_pick_mutes_old;
        DROP TABLE bond_pick_mutes_old;
        """
    )
