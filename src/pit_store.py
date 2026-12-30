"""Незатираемый append-only архив point-in-time (PIT) данных и журнал решений Autemn.

Хранится в отдельном SQLite-файле рядом с основной базой (`agent_pit.db`), чтобы:
- ночная перезапись рабочих таблиц (`bond_universe`, `fns_debts`, `bond_ratings`, `bond_cards`)
  никогда не уничтожала историю рынка на момент принятия решения;
- `capture_runs` отделял сбой загрузки от исчезновения бумаг/долгов;
- `decision_log` + `decision_outcomes` измеряли реальное исполнение (ВТБ vs сигнал),
  точность правил `tainted`, скоринг `priority_score` и споры «агент vs человек».
"""
from __future__ import annotations

import gzip
import hashlib
import json
import math
import os
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

import calendar_utils as cu
import db

_APPEND_ONLY_TABLES = (
    "snap_universe",
    "snap_ratings",
    "snap_fns",
    "snap_card_versions",
    "snap_quotes",
    "decision_log",
)

_CARD_VERSION_KEYS = (
    "OFFERDATE", "PUTOPTIONDATE", "MATDATE", "COUPONVALUE", "COUPONPERCENT",
    "COUPONPERIOD", "FACEVALUE", "FACEUNIT", "HASDEFAULT", "HASTECHNICALDEFAULT",
    "EMITTER_ID", "BUYBACKDATE", "BUYBACKPRICE",
)

_PIT_SCHEMA = """
CREATE TABLE IF NOT EXISTS capture_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    row_count INTEGER NOT NULL DEFAULT 0,
    release_date TEXT,
    checksum TEXT,
    note TEXT
);
CREATE INDEX IF NOT EXISTS idx_capture_runs_source ON capture_runs(source, id DESC);

CREATE TABLE IF NOT EXISTS snap_universe (
    as_of TEXT NOT NULL,
    secid TEXT NOT NULL,
    isin TEXT,
    kind TEXT,
    emitter_id TEXT,
    horizon_date TEXT,
    rating TEXT,
    avg_value_rub REAL,
    days_with_trades INTEGER,
    tr30_pct REAL,
    bench_tr30_pct REAL,
    reject_rule TEXT,
    capture_run_id INTEGER,
    first_seen_at TEXT NOT NULL,
    PRIMARY KEY (as_of, secid)
);
CREATE INDEX IF NOT EXISTS idx_snap_universe_isin ON snap_universe(isin, as_of);

CREATE TABLE IF NOT EXISTS snap_ratings (
    as_of TEXT NOT NULL,
    isin TEXT NOT NULL,
    rating TEXT,
    details TEXT,
    avg_turnover_rub REAL,
    capture_run_id INTEGER,
    first_seen_at TEXT NOT NULL,
    PRIMARY KEY (as_of, isin)
);
CREATE INDEX IF NOT EXISTS idx_snap_ratings_isin ON snap_ratings(isin, as_of);

CREATE TABLE IF NOT EXISTS snap_fns (
    as_of TEXT NOT NULL,
    inn TEXT NOT NULL,
    debt_rub REAL NOT NULL,
    capture_run_id INTEGER,
    first_seen_at TEXT NOT NULL,
    PRIMARY KEY (as_of, inn)
);
CREATE INDEX IF NOT EXISTS idx_snap_fns_inn ON snap_fns(inn, as_of);

CREATE TABLE IF NOT EXISTS snap_card_versions (
    secid TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    isin TEXT,
    emitter_id TEXT,
    offer_date TEXT,
    put_option_date TEXT,
    mat_date TEXT,
    coupon_value REAL,
    default_flag INTEGER,
    tech_default_flag INTEGER,
    card_gz BLOB,
    capture_run_id INTEGER,
    first_seen_at TEXT NOT NULL,
    PRIMARY KEY (secid, payload_hash)
);
CREATE INDEX IF NOT EXISTS idx_snap_cards_isin ON snap_card_versions(isin, first_seen_at);

CREATE TABLE IF NOT EXISTS snap_quotes (
    as_of TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    secid TEXT NOT NULL,
    isin TEXT,
    board TEXT,
    bid REAL,
    ask REAL,
    bid_depth REAL,
    offer_depth REAL,
    last REAL,
    ytm REAL,
    spread_pp REAL,
    context TEXT NOT NULL DEFAULT 'daily',
    capture_run_id INTEGER,
    PRIMARY KEY (as_of, secid, context)
);
CREATE INDEX IF NOT EXISTS idx_snap_quotes_isin ON snap_quotes(isin, as_of);

CREATE TABLE IF NOT EXISTS decision_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    subject_isin TEXT,
    subject_secid TEXT,
    subject_name TEXT,
    rule_version TEXT,
    agent_action TEXT,
    human_action TEXT,
    human_reason TEXT,
    bid_price REAL,
    ask_price REAL,
    ref_price REAL,
    quantity REAL,
    alt_isin TEXT,
    alt_price REAL,
    exec_price REAL,
    exec_at TEXT,
    details_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_decision_log_subject ON decision_log(subject_isin, subject_secid, ts);
CREATE INDEX IF NOT EXISTS idx_decision_log_kind ON decision_log(kind, ts);

CREATE TABLE IF NOT EXISTS decision_outcomes (
    decision_id INTEGER NOT NULL,
    horizon_days INTEGER NOT NULL,
    measured_at TEXT NOT NULL,
    metric TEXT NOT NULL,
    value REAL,
    status TEXT NOT NULL,
    note TEXT,
    PRIMARY KEY (decision_id, horizon_days, metric)
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _today_iso(today: date | None = None) -> str:
    return (today or cu.today_msk()).isoformat()


def _clean_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool) or val == "":
        return None
    try:
        num = float(str(val).replace(",", ".").strip())
    except (TypeError, ValueError):
        return None
    return num if num == num else None


def _clean_int_flag(val: Any) -> int | None:
    if val is None or val == "":
        return None
    if isinstance(val, bool):
        return int(val)
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return None


def _checksum(rows: list[Any]) -> str:
    raw = json.dumps(rows, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def pit_path(db_path: Path | str | None = None) -> Path:
    """Путь к базе PIT-архива рядом с основной БД."""
    base = Path(db_path) if db_path else Path(db.DB_PATH)
    return base.with_name(base.stem + "_pit.db")


def _conn(db_path: Path | str | None = None) -> sqlite3.Connection:
    path = pit_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_pit_db(db_path: Path | str | None = None) -> Path:
    """Создаёт схему и append-only триггеры защиты истории от перезаписи/удаления."""
    path = pit_path(db_path)
    with closing(_conn(db_path)) as conn, conn:
        conn.executescript(_PIT_SCHEMA)
        for tbl in _APPEND_ONLY_TABLES:
            for op in ("UPDATE", "DELETE"):
                trig = f"trg_{tbl}_no_{op.lower()}"
                conn.execute(
                    f"CREATE TRIGGER IF NOT EXISTS {trig} BEFORE {op} ON {tbl} "
                    f"BEGIN SELECT RAISE(ABORT, 'pit_store: append-only table'); END;"
                )
    return path


def _start_run(conn: sqlite3.Connection, source: str, scope: str = "",
               release_date: str | None = None, note: str = "") -> int:
    cur = conn.execute(
        "INSERT INTO capture_runs (source, scope, started_at, status, release_date, note) "
        "VALUES (?, ?, ?, 'running', ?, ?)",
        (source, scope, _now(), release_date, note),
    )
    return int(cur.lastrowid)


def _finish_run(conn: sqlite3.Connection, run_id: int, status: str, row_count: int,
                checksum: str = "", note: str | None = None) -> None:
    if note is None:
        conn.execute(
            "UPDATE capture_runs SET finished_at = ?, status = ?, row_count = ?, checksum = ? WHERE id = ?",
            (_now(), status, row_count, checksum, run_id),
        )
    else:
        conn.execute(
            "UPDATE capture_runs SET finished_at = ?, status = ?, row_count = ?, checksum = ?, note = ? WHERE id = ?",
            (_now(), status, row_count, checksum, note, run_id),
        )


def start_capture(source: str, scope: str = "", release_date: str | None = None,
                  note: str = "", db_path: Path | str | None = None) -> int:
    init_pit_db(db_path)
    with closing(_conn(db_path)) as conn, conn:
        return _start_run(conn, source, scope=scope, release_date=release_date, note=note)


def finish_capture(run_id: int, status: str, row_count: int = 0, checksum: str = "",
                   note: str | None = None, db_path: Path | str | None = None) -> None:
    init_pit_db(db_path)
    with closing(_conn(db_path)) as conn, conn:
        _finish_run(conn, run_id, status, row_count, checksum, note)


def snapshot_universe(rows: Iterable[dict[str, Any]], *, as_of: str | None = None,
                      note: str = "", db_path: Path | str | None = None) -> int:
    """Сохраняет неизменяемый дневной срез bond_universe до перезаписи рабочей таблицы."""
    items = [dict(r) for r in rows if r.get("secid")]
    if not items:
        return 0
    day = as_of or _today_iso()
    now = _now()
    init_pit_db(db_path)
    with closing(_conn(db_path)) as conn, conn:
        run_id = _start_run(conn, "bond_universe", scope="all", release_date=day, note=note)
        before = conn.total_changes
        conn.executemany(
            "INSERT OR IGNORE INTO snap_universe "
            "(as_of, secid, isin, kind, emitter_id, horizon_date, rating, avg_value_rub, "
            "days_with_trades, tr30_pct, bench_tr30_pct, reject_rule, capture_run_id, first_seen_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(day, r.get("secid"), r.get("isin"), r.get("kind"), r.get("emitter_id"),
              r.get("horizon_date"), r.get("rating"), _clean_float(r.get("avg_value_rub")),
              r.get("days_with_trades"), _clean_float(r.get("tr30_pct")),
              _clean_float(r.get("bench_tr30_pct")), r.get("reject_rule"), run_id, now)
             for r in items],
        )
        inserted = conn.total_changes - before
        _finish_run(conn, run_id, "complete", len(items), _checksum([r.get("secid") for r in items]))
        return inserted


def snapshot_fns(rows: Iterable[dict[str, Any]], *, as_of: str | None = None,
                 note: str = "", db_path: Path | str | None = None) -> int:
    """Сохраняет каждый релиз недоимки ФНС по дате as_of без затирания прошлых релизов."""
    items = [dict(r) for r in rows if r.get("inn") and r.get("debt_rub") is not None]
    if not items:
        return 0
    fallback_day = as_of or _today_iso()
    now = _now()
    init_pit_db(db_path)
    with closing(_conn(db_path)) as conn, conn:
        rel_date = str(items[0].get("as_of") or fallback_day)
        run_id = _start_run(conn, "fns_debt", scope="debtam", release_date=rel_date, note=note)
        before = conn.total_changes
        conn.executemany(
            "INSERT OR IGNORE INTO snap_fns (as_of, inn, debt_rub, capture_run_id, first_seen_at) "
            "VALUES (?, ?, ?, ?, ?)",
            [(str(r.get("as_of") or fallback_day), str(r["inn"]).strip(), float(r["debt_rub"]), run_id, now)
             for r in items],
        )
        inserted = conn.total_changes - before
        _finish_run(conn, run_id, "complete", len(items), _checksum([r.get("inn") for r in items]))
        return inserted


def _card_default_flags(card: dict[str, Any]) -> tuple[int | None, int | None]:
    raw_def = card.get("HASDEFAULT")
    if raw_def is None:
        raw_def = card.get("ISDEFAULT")
    raw_tech = card.get("HASTECHNICALDEFAULT")
    if raw_tech is None:
        raw_tech = card.get("ISTECHDEFAULT")
    return _clean_int_flag(raw_def), _clean_int_flag(raw_tech)


def _card_payload_hash(card: dict[str, Any]) -> str:
    d_flag, td_flag = _card_default_flags(card)
    canonical = {k: card.get(k) for k in _CARD_VERSION_KEYS}
    canonical["HASDEFAULT"] = d_flag
    canonical["HASTECHNICALDEFAULT"] = td_flag
    raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _card_version_row(secid: str, isin: str | None, card: dict[str, Any],
                      capture_run_id: int | None, now: str) -> tuple[Any, ...]:
    d_flag, td_flag = _card_default_flags(card)
    emitter = card.get("EMITTER_ID")
    card_gz = gzip.compress(json.dumps(card, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    return (
        secid,
        _card_payload_hash(card),
        isin or card.get("ISIN"),
        str(emitter) if emitter not in (None, "") else None,
        card.get("OFFERDATE") or None,
        card.get("PUTOPTIONDATE") or None,
        card.get("MATDATE") or None,
        _clean_float(card.get("COUPONVALUE")),
        d_flag,
        td_flag,
        card_gz,
        capture_run_id,
        now,
    )


def snapshot_card_version(secid: str, isin: str | None, card: dict[str, Any], *,
                          capture_run_id: int | None = None, db_path: Path | str | None = None) -> bool:
    """Записывает новую версию карточки ISS, только если изменились её ключевые параметры."""
    if not secid or not isinstance(card, dict):
        return False
    row = _card_version_row(secid, isin, card, capture_run_id, _now())
    init_pit_db(db_path)
    with closing(_conn(db_path)) as conn, conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO snap_card_versions "
            "(secid, payload_hash, isin, emitter_id, offer_date, put_option_date, mat_date, "
            "coupon_value, default_flag, tech_default_flag, card_gz, capture_run_id, first_seen_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            row,
        )
        return cur.rowcount > 0


def snapshot_ratings_weekly(ratings_dict: dict[str, dict[str, Any]], *, today: date | None = None,
                            note: str = "", db_path: Path | str | None = None) -> int:
    """Раз в неделю фиксирует полный срез рейтингов corpbonds для survival-анализа."""
    if not ratings_dict:
        return 0
    ref_day = today or cu.today_msk()
    week_monday = (ref_day - timedelta(days=ref_day.weekday())).isoformat()
    init_pit_db(db_path)
    with closing(_conn(db_path)) as conn, conn:
        if conn.execute("SELECT 1 FROM snap_ratings WHERE as_of = ? LIMIT 1", (week_monday,)).fetchone():
            return 0
        run_id = _start_run(conn, "ratings_weekly", scope="bond_ratings", release_date=week_monday, note=note)
        now = _now()
        rows = [
            (
                week_monday,
                isin,
                info.get("rating"),
                info.get("details"),
                _clean_float(info.get("avg_turnover_rub")),
                run_id,
                now,
            )
            for isin, info in sorted(ratings_dict.items())
            if isin
        ]
        conn.executemany(
            "INSERT OR IGNORE INTO snap_ratings "
            "(as_of, isin, rating, details, avg_turnover_rub, capture_run_id, first_seen_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        _finish_run(conn, run_id, "complete", len(rows), _checksum([(r[1], r[2]) for r in rows]))
        return len(rows)


def snapshot_quotes(rows: Iterable[dict[str, Any]], *, context: str = "daily",
                    as_of: str | None = None, db_path: Path | str | None = None) -> int:
    """Сохраняет исполнимые bid/ask, глубину и доходность из уже загруженной доски MOEX."""
    items = [dict(r) for r in rows if r.get("secid") or r.get("SECID")]
    if not items:
        return 0
    day = as_of or _today_iso()
    now = _now()
    init_pit_db(db_path)
    with closing(_conn(db_path)) as conn, conn:
        run_id = _start_run(conn, f"quotes:{context}", scope=context, release_date=day)
        before = conn.total_changes
        payload = []
        for r in items:
            secid = r.get("secid") or r.get("SECID")
            bid = _clean_float(r.get("bid") if "bid" in r else r.get("BID"))
            ask = _clean_float(r.get("ask") if "ask" in r else r.get("OFFER"))
            bid_depth = _clean_float(r.get("bid_depth") if "bid_depth" in r else (r.get("BIDDEPTH") or r.get("BIDDEPTHT")))
            offer_depth = _clean_float(r.get("offer_depth") if "offer_depth" in r else (r.get("OFFERDEPTH") or r.get("OFFERDEPTHT")))
            last = _clean_float(r.get("last") if "last" in r else r.get("LAST"))
            ytm = _clean_float(r.get("ytm") if "ytm" in r else (r.get("YIELD") or r.get("EFFECTIVEYIELD")))
            spread_pp = round(ask - bid, 4) if (bid is not None and ask is not None and bid > 0 and ask >= bid) else None
            payload.append((
                day, now, secid, r.get("isin") or r.get("ISIN"),
                r.get("board") or r.get("BOARDID"), bid, ask, bid_depth, offer_depth,
                last, ytm, spread_pp, context, run_id,
            ))
        conn.executemany(
            "INSERT OR IGNORE INTO snap_quotes "
            "(as_of, captured_at, secid, isin, board, bid, ask, bid_depth, offer_depth, "
            "last, ytm, spread_pp, context, capture_run_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            payload,
        )
        inserted = conn.total_changes - before
        _finish_run(conn, run_id, "complete", len(payload), _checksum([p[2] for p in payload]))
        return inserted


def log_decision(
    kind: str,
    *,
    subject_isin: str | None = None,
    subject_secid: str | None = None,
    subject_name: str | None = None,
    rule_version: str = "",
    agent_action: str = "",
    human_action: str = "",
    human_reason: str = "",
    bid_price: float | None = None,
    ask_price: float | None = None,
    ref_price: float | None = None,
    quantity: float | None = None,
    alt_isin: str | None = None,
    alt_price: float | None = None,
    exec_price: float | None = None,
    exec_at: str | None = None,
    details: dict[str, Any] | None = None,
    ts: str | None = None,
    db_path: Path | str | None = None,
) -> int:
    """Фиксирует рекомендацию агента или решение пользователя в append-only журнале."""
    init_pit_db(db_path)
    details_json = json.dumps(details, ensure_ascii=False, sort_keys=True) if details else None
    with closing(_conn(db_path)) as conn, conn:
        cur = conn.execute(
            "INSERT INTO decision_log "
            "(ts, kind, subject_isin, subject_secid, subject_name, rule_version, "
            "agent_action, human_action, human_reason, bid_price, ask_price, ref_price, "
            "quantity, alt_isin, alt_price, exec_price, exec_at, details_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                ts or _now(), kind,
                subject_isin.upper() if subject_isin else None,
                subject_secid.upper() if subject_secid else None,
                subject_name, rule_version, agent_action, human_action, human_reason,
                _clean_float(bid_price), _clean_float(ask_price), _clean_float(ref_price),
                _clean_float(quantity), alt_isin.upper() if alt_isin else None,
                _clean_float(alt_price), _clean_float(exec_price), exec_at, details_json,
            ),
        )
        return int(cur.lastrowid)


def decisions_for_security(isin: str | None = None, secid: str | None = None, *,
                           limit: int = 10, db_path: Path | str | None = None) -> list[dict[str, Any]]:
    """Недавние решения и исходы по бумаге для карточки «Дело эмитента»."""
    path = pit_path(db_path)
    if not path.exists():
        return []
    keys = [k.strip().upper() for k in (isin, secid) if k and k.strip()]
    if not keys:
        return []
    marks = ",".join("?" * len(keys))
    try:
        with closing(_conn(db_path)) as conn:
            rows = conn.execute(
                f"SELECT id, ts, kind, subject_isin, subject_secid, rule_version, "
                f"agent_action, human_action, ref_price, exec_price, quantity "
                f"FROM decision_log "
                f"WHERE kind != 'advisor_shadow_pick' AND (UPPER(COALESCE(subject_isin, '')) IN ({marks}) "
                f"   OR UPPER(COALESCE(subject_secid, '')) IN ({marks})) "
                f"ORDER BY id DESC LIMIT ?",
                [*keys, *keys, limit],
            ).fetchall()
            return [dict(r) for r in rows]
    except sqlite3.Error:
        return []


def bootstrap_from_live(db_path: Path | str | None = None) -> dict[str, int]:
    """Однократный перенос текущих рабочих таблиц, если PIT-архив ещё пуст."""
    init_pit_db(db_path)
    copied = {"universe": 0, "ratings": 0, "fns": 0, "cards": 0}
    with closing(_conn(db_path)) as conn:
        has_u = conn.execute("SELECT 1 FROM snap_universe LIMIT 1").fetchone() is not None
        has_r = conn.execute("SELECT 1 FROM snap_ratings LIMIT 1").fetchone() is not None
        has_f = conn.execute("SELECT 1 FROM snap_fns LIMIT 1").fetchone() is not None
        has_c = conn.execute("SELECT 1 FROM snap_card_versions LIMIT 1").fetchone() is not None

    if not has_u:
        try:
            u_rows = db.get_bond_universe(db_path=db_path)
            if u_rows:
                copied["universe"] = snapshot_universe(u_rows, note="bootstrap_first_capture", db_path=db_path)
        except Exception as exc:  # noqa: BLE001
            print(f"[pit_store] bootstrap universe: {exc}")

    if not has_r:
        try:
            r_dict = db.get_ratings(db_path=db_path)
            if r_dict:
                copied["ratings"] = snapshot_ratings_weekly(r_dict, note="bootstrap_first_capture", db_path=db_path)
        except Exception as exc:  # noqa: BLE001
            print(f"[pit_store] bootstrap ratings: {exc}")

    if not has_f:
        try:
            f_dict = db.get_fns_debts(db_path=db_path)
            if f_dict:
                copied["fns"] = snapshot_fns(f_dict.values(), note="bootstrap_first_capture", db_path=db_path)
        except Exception as exc:  # noqa: BLE001
            print(f"[pit_store] bootstrap fns: {exc}")

    if not has_c:
        try:
            cards = db.get_bond_cards(db_path=db_path)
            if cards:
                now = _now()
                rows = [
                    _card_version_row(secid, info.get("isin"), info.get("card") or {}, None, now)
                    for secid, info in cards.items()
                    if secid and isinstance(info.get("card"), dict)
                ]
                if rows:
                    init_pit_db(db_path)
                    with closing(_conn(db_path)) as conn, conn:
                        before = conn.total_changes
                        conn.executemany(
                            "INSERT OR IGNORE INTO snap_card_versions "
                            "(secid, payload_hash, isin, emitter_id, offer_date, put_option_date, mat_date, "
                            "coupon_value, default_flag, tech_default_flag, card_gz, capture_run_id, first_seen_at) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            rows,
                        )
                        copied["cards"] = conn.total_changes - before
        except Exception as exc:  # noqa: BLE001
            print(f"[pit_store] bootstrap cards: {exc}")

    return copied


def _extract_pick_id(details_json: str | None) -> int | None:
    if not details_json:
        return None
    try:
        parsed = json.loads(details_json)
    except (TypeError, ValueError):
        return None
    pid = parsed.get("pick_id") if isinstance(parsed, dict) else None
    return pid if isinstance(pid, int) and not isinstance(pid, bool) else None


def _cancelled_decision_ids(conn: sqlite3.Connection) -> set[int]:
    """ID решений (bought/muted/sold/kept), которые были позже отменены через bond_pick_cancelled по тому же pick_id."""
    rows = conn.execute(
        "SELECT id, kind, details_json FROM decision_log "
        "WHERE kind IN ('bond_pick_bought', 'bond_pick_muted', 'bond_swap_sold', 'bond_swap_kept', 'bond_pick_cancelled') "
        "ORDER BY id"
    ).fetchall()
    cancel_after: dict[int, int] = {}
    candidates: list[tuple[int, int]] = []
    for r in rows:
        pid = _extract_pick_id(r["details_json"])
        if pid is None:
            continue
        if r["kind"] == "bond_pick_cancelled":
            cancel_after[pid] = int(r["id"])
        else:
            candidates.append((int(r["id"]), pid))
    return {did for did, pid in candidates if did < cancel_after.get(pid, -1)}


def _closed_bar(
    conn: sqlite3.Connection, secid: str, target: date, today: date,
) -> sqlite3.Row | None:
    end = min(target + timedelta(days=7), today - timedelta(days=1))
    return conn.execute(
        "SELECT trade_date, close, tr FROM daily_bars "
        "WHERE secid = ? AND trade_date BETWEEN ? AND ? AND close > 0 ORDER BY trade_date LIMIT 1",
        (secid, target.isoformat(), end.isoformat()),
    ).fetchone()


def _decision_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(cu.MSK)


def _instrument_kind(conn: sqlite3.Connection, dec: dict, secid: str) -> str:
    import market_history as mh

    details = json.loads(dec["details_json"] or "{}")
    sec_type = details.get("sec_type") if isinstance(details, dict) else None
    if sec_type or secid in mh.INDEXES:
        return mh.kind_for(sec_type, secid)
    known_bond = conn.execute(
        "SELECT 1 FROM snap_universe WHERE (secid = ? OR isin = ?) "
        "AND as_of <= ? AND julianday(first_seen_at) <= julianday(?) LIMIT 1",
        (secid, dec["subject_isin"], _decision_time(dec["ts"]).date().isoformat(), dec["ts"]),
    ).fetchone()
    return "bond" if known_bond or dec["kind"].startswith("bond_") else "share"


def _rating_downgrade(
    conn: sqlite3.Connection, isin: str, start: datetime, end: datetime,
) -> tuple[float | None, str]:
    start_iso, end_iso = start.isoformat(), end.isoformat()
    changes = conn.execute(
        "SELECT changed_at, new_rating FROM bond_rating_changes WHERE UPPER(isin) = ? "
        "AND julianday(changed_at) > julianday(?) AND julianday(changed_at) <= julianday(?)",
        (isin, start_iso, end_iso),
    ).fetchall()
    notes = []
    revoked = [r["changed_at"] for r in changes if not r["new_rating"]]
    if revoked:
        notes.append(f"отзыв: {min(revoked, key=_decision_time)}")
    dropped = [r["changed_at"] for r in changes if r["new_rating"]]
    if dropped:
        notes.append(f"понижение: {min(dropped, key=_decision_time)}")
        return 1.0, "; ".join(notes)
    if revoked:
        return None, "; ".join(notes)

    # Рейтинги портфеля опрашиваются ежедневно. Допускаем до двух суток между наблюдениями.
    max_gap = timedelta(days=2)
    observations = conn.execute(
        "SELECT observed_at, status FROM bond_rating_observations WHERE isin = ? "
        "AND julianday(observed_at) BETWEEN julianday(?) AND julianday(?) ORDER BY julianday(observed_at)",
        (isin, (start - max_gap).isoformat(), (end + max_gap).isoformat()),
    ).fetchall()
    if not observations:
        return None, "нет подтверждённых наблюдений рейтинга"
    known_at = None
    for row in observations:
        observed_at = _decision_time(row["observed_at"])
        if observed_at <= start:
            known_at = observed_at if row["status"] == "rated" else None
            continue
        if known_at is None or observed_at - known_at > max_gap:
            return None, "пробел наблюдений рейтинга"
        if row["status"] == "revoked":
            return None, f"отзыв: {row['observed_at']}"
        if observed_at >= end:
            return 0.0, "понижение не зарегистрировано при подтверждённом покрытии"
        known_at = observed_at
    return None, "нет подтверждения рейтинга на конце периода"


OUTBOX_PREFIX = "pit_outbox:"


def enqueue_decision_outbox(kind: str, pick_id: int | str, kwargs: dict[str, Any]) -> str:
    """Ставит запись решения в очередь agent_state внутри транзакции основной базы."""
    import uuid
    key = f"{OUTBOX_PREFIX}{kind}:{pick_id}"
    outbox_id = uuid.uuid4().hex
    saved_kwargs = dict(kwargs)
    details = dict(saved_kwargs.get("details") or {})
    details["outbox_id"] = outbox_id
    saved_kwargs["details"] = details
    db.set_state(key, {"kind": kind, "pick_id": pick_id, "outbox_id": outbox_id, "kwargs": saved_kwargs})
    return key


def _decision_logged(
    kind: str,
    pick_id: int | str,
    *,
    outbox_id: str | None = None,
    db_path: Path | str | None = None,
) -> bool:
    path = pit_path(db_path)
    if not path.exists():
        return False
    with closing(_conn(db_path)) as conn:
        rows = conn.execute(
            "SELECT details_json FROM decision_log WHERE kind = ?",
            (kind,),
        ).fetchall()
    for row in rows:
        raw = row["details_json"]
        if not raw:
            continue
        try:
            details = json.loads(raw)
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(details, dict):
            continue
        if outbox_id is not None:
            if details.get("outbox_id") == outbox_id:
                return True
        elif details.get("pick_id") == pick_id:
            return True
    return False


def _delete_outbox_key(
    key: str,
    *,
    expected_outbox_id: str | None = None,
    db_path: Path | str | None = None,
) -> None:
    """Снимает ключ очереди, только если в строке всё ещё тот же outbox_id.

    None допустим лишь для старой записи без поля: строка удаляется, только если
    в текущем значении outbox_id тоже нет. Чужую новую запись не затираем.
    """
    with db.get_conn(db_path) as conn:
        # db.atomic уже открыл BEGIN IMMEDIATE. Иначе sqlite3/get_conn мог начать
        # пустую отложенную транзакцию на PRAGMA — закрываем её и берём запись до чтения.
        shared = getattr(db._transaction, "current", None)
        if not (shared is not None and shared[1] is conn):
            if conn.in_transaction:
                conn.commit()
            conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT value FROM agent_state WHERE key = ?", (key,)).fetchone()
        if row is None:
            return
        try:
            current = json.loads(row["value"])
        except (json.JSONDecodeError, TypeError, ValueError):
            return
        if not isinstance(current, dict) or current.get("outbox_id") != expected_outbox_id:
            return
        conn.execute("DELETE FROM agent_state WHERE key = ?", (key,))


def _replay_outbox_payload(
    key: str,
    kind: str,
    pick_id: int | str,
    payload: dict[str, Any],
    *,
    expected_outbox_id: str | None,
    db_path: Path | str | None = None,
) -> int:
    if _decision_logged(kind, pick_id, outbox_id=expected_outbox_id, db_path=db_path):
        _delete_outbox_key(key, expected_outbox_id=expected_outbox_id, db_path=db_path)
        return 0
    kwargs = dict(payload.get("kwargs") or {})
    if db_path is not None:
        log_decision(kind, **kwargs, db_path=db_path)
    else:
        log_decision(kind, **kwargs)
    _delete_outbox_key(key, expected_outbox_id=expected_outbox_id, db_path=db_path)
    return 1


def replay_decision_outbox(
    kind: str | None = None,
    pick_id: int | str | None = None,
    *,
    db_path: Path | str | None = None,
) -> int:
    """Повторяет отложенные записи decision_log без дублей и удаляет ключ, только если outbox_id тот же."""
    if kind is not None and pick_id is not None:
        key = f"{OUTBOX_PREFIX}{kind}:{pick_id}"
        payload = db.get_state(key, db_path=db_path)
        if not isinstance(payload, dict):
            return 0
        return _replay_outbox_payload(
            key, kind, pick_id, payload,
            expected_outbox_id=payload.get("outbox_id"), db_path=db_path,
        )

    with db.get_conn(db_path) as conn:
        keys = [
            row["key"]
            for row in conn.execute(
                "SELECT key FROM agent_state WHERE key LIKE ? ORDER BY key",
                (OUTBOX_PREFIX + "%",),
            ).fetchall()
        ]
    replayed = 0
    for key in keys:
        try:
            payload = db.get_state(key, db_path=db_path)
            if not isinstance(payload, dict):
                continue
            k = payload.get("kind")
            pid = payload.get("pick_id")
            if k is None or pid is None:
                continue
            replayed += _replay_outbox_payload(
                key, str(k), pid, payload,
                expected_outbox_id=payload.get("outbox_id"), db_path=db_path,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[pit_store] outbox replay failed ({key}): {exc}")
    return replayed


def _slippage_bps(limit: float, price: float, selling: bool) -> float:
    # Положительное отклонение — фактическая цена хуже лимита.
    return round((limit - price if selling else price - limit) / limit * 10000, 2)


def confirmed_execution(pick: dict) -> dict | None:
    """Цена и объём привязаны к одной строке отчёта либо к её однозначным частям."""
    selling = pick.get("kind") == "swap"
    if pick.get("kind") not in ("swap", "pick", "week") or pick.get("status") != ("sold" if selling else "bought"):
        return None
    details = pick.get("details") or {}
    fill = details.get("execution") if isinstance(details, dict) else None
    if (not isinstance(fill, dict) or details.get("basis") not in ("confirmed", "manual")
            or not fill.get("report") or fill["report"] != details.get("checked_report")):
        return None
    price, limit, qty, suggested = map(_clean_float, (
        fill.get("price"), pick.get("price_limit"), fill.get("quantity"), pick.get("quantity")))
    if (not all(x and math.isfinite(x) and x > 0 for x in (price, limit, qty, suggested))
            or qty != pick.get("bought_qty")):
        return None
    return {"quantity": qty, "suggested": suggested, "price": price, "limit": limit,
            "bps": _slippage_bps(limit, price, selling), "selling": selling}


def _execution_outcome(dec: dict, conn: sqlite3.Connection) -> tuple[float | None, str]:
    selling = dec["kind"] == "bond_swap_sold"
    try:
        meta = json.loads(dec.get("details_json") or "{}")
    except (ValueError, TypeError):
        return None, "invalid decision"
    if not isinstance(meta, dict):
        return None, "invalid decision"
    ref = _clean_float(dec.get("ref_price"))
    if not ref or not math.isfinite(ref) or ref <= 0:
        return None, "missing limit"
    # Прямые записи log_decision с явной ценой не являются отметками из приложения.
    # На сайте с первого выпуска у обоих видов отметки присутствует manual_input.
    if "manual_input" not in meta:
        price = _clean_float(dec.get("exec_price"))
        if price and math.isfinite(price) and price > 0:
            return _slippage_bps(ref, price, selling), f"ref={ref}, exec={price}"
        return None, "missing execution"
    pid = _extract_pick_id(dec["details_json"])
    row = conn.execute("SELECT * FROM bond_picks WHERE id=?", (pid,)).fetchone() if pid else None
    if (not row or row["isin"] != dec["subject_isin"] or row["price_limit"] != ref
            or (meta.get("account_id") and row["account_id"] != meta["account_id"])):
        return None, "unmatched pick"
    try:
        details = json.loads(row["details"] or "{}")
    except (TypeError, ValueError):
        return None, "invalid pick"
    fill = confirmed_execution({**dict(row), "details": details})
    if not fill or fill["selling"] != selling:
        return None, "no verified VTB execution"
    return fill["bps"], f"VTB ref={ref}, exec={fill['price']}, qty={fill['quantity']}/{fill['suggested']}"


def outcome_sweep(
    today: date | None = None,
    db_path: Path | str | None = None,
    *,
    fetch_missing: bool = False,
) -> dict[str, int]:
    """Ночной пересчёт исходов решений: проскальзывание исполнения и 30/90/180-дневные исходы."""
    init_pit_db(db_path)
    try:
        replay_decision_outbox(db_path=db_path)
    except Exception as exc:  # noqa: BLE001
        print(f"[pit_store] outbox sweep skipped: {exc}")
    today_dt = today or cu.today_msk()
    now = _now()
    measured = 0
    no_data = 0
    fetched_secids: set[str] = set()
    shadow_fetched_secids: set[str] = set()
    regular_kinds = (
        "bond_pick_shown",
        "bond_swap_kept",
        "bond_pick_muted",
        "tainted_flag",
        "imoex_inclusion",
        "imoex_exclusion_short",
    )

    # 1. Читаем решения и закрываем соединение к PIT до любых сетевых запросов.
    with closing(_conn(db_path)) as pconn:
        cancelled_ids = _cancelled_decision_ids(pconn)
        decisions = [dict(r) for r in pconn.execute("SELECT * FROM decision_log ORDER BY id").fetchall()]
        existing = {
            (r["decision_id"], r["horizon_days"], r["metric"]): r["status"]
            for r in pconn.execute("SELECT decision_id, horizon_days, metric, status FROM decision_outcomes")
        }
        instruments: dict[int, str | None] = {}
        for dec in decisions:
            did = dec["id"]
            if did in cancelled_ids or dec["kind"] not in regular_kinds:
                continue
            secid = dec.get("subject_secid") or dec.get("subject_isin")
            instruments[did] = _instrument_kind(pconn, dec, secid) if secid else None

    # 2. Догружаем недостающие бары без открытой пишущей транзакции PIT.
    if fetch_missing and db_path is None:
        with db.get_conn(db_path) as mconn:
            for dec in decisions:
                did = dec["id"]
                if did in cancelled_ids:
                    continue
                kind = dec["kind"]
                if kind == "advisor_shadow_pick":
                    try:
                        import advisor_outcomes
                        dec_d = json.loads(dec.get("details_json") or "{}")
                        if dec_d.get("reliable") is not True or dec_d.get("action") not in ("skip", "resize", "keep"):
                            continue
                        m_name = advisor_outcomes.KEEP_METRIC if dec_d.get("action") == "keep" else advisor_outcomes.METRIC
                        if all(existing.get((did, h, m_name)) == "measured" for h in advisor_outcomes.HORIZONS):
                            continue
                        terms = advisor_outcomes._terms(dec_d)
                        if isinstance(terms, str):
                            continue
                        sig = _decision_time(dec.get("ts")).date()
                        if today_dt <= sig + timedelta(days=advisor_outcomes.HORIZONS[0]):
                            continue
                        secid, _, _, metric = terms
                        last = min(sig + timedelta(days=advisor_outcomes.HORIZONS[-1] + advisor_outcomes.TOL),
                                   today_dt - timedelta(days=1))
                        bond = advisor_outcomes._bars(mconn, secid, sig, last)
                        fund = advisor_outcomes._bars(mconn, advisor_outcomes.LQDT, sig, last)
                        due = [
                            sig + timedelta(days=h)
                            for h in advisor_outcomes.HORIZONS
                            if sig + timedelta(days=h) < today_dt
                            and existing.get((did, h, metric)) != "measured"
                            and ((did, h, metric) not in existing
                                 or today_dt <= sig + timedelta(days=h + 2 * advisor_outcomes.TOL))
                        ]
                        yesterday = today_dt - timedelta(days=1)
                        for code, bar_kind, bars in ((secid, "bond", bond), (advisor_outcomes.LQDT, "share", fund)):
                            if not due or code in shadow_fetched_secids:
                                continue
                            if not ((not bars or max(bars) < max(due)) or max(due) == yesterday):
                                continue
                            shadow_fetched_secids.add(code)
                            try:
                                import market_history as mh
                                mh.ensure_bars(code, bar_kind, (sig + timedelta(days=1)).isoformat())
                            except Exception as exc:  # noqa: BLE001
                                print(f"[advisor] История {code} пока недоступна: {exc}")
                    except Exception as exc:  # noqa: BLE001
                        print("advisor_outcomes.prefetch failed:", exc)
                    continue
                if kind not in regular_kinds:
                    continue
                try:
                    decided_at = _decision_time(dec["ts"])
                except (TypeError, ValueError):
                    continue
                start = decided_at.date()
                age_days = (today_dt - start).days
                if age_days < 30:
                    continue
                secid = dec.get("subject_secid") or dec.get("subject_isin")
                instrument = instruments.get(did)
                if not secid or secid in fetched_secids:
                    continue
                entry_day = start + timedelta(days=1)
                price_metrics = {"price_change_pct": "close"}
                if instrument == "bond":
                    price_metrics["total_return_pct"] = "tr"
                for horizon in (30, 90, 180):
                    if age_days <= horizon or secid in fetched_secids:
                        continue
                    target = start + timedelta(days=horizon)
                    if not any(existing.get((did, horizon, metric)) in (None, "no_data") for metric in price_metrics):
                        continue
                    p0 = _closed_bar(mconn, secid, entry_day, today_dt)
                    p1 = _closed_bar(mconn, secid, target, today_dt)
                    missing_tr = instrument == "bond" and p0 and p1 and not (p0["tr"] and p1["tr"])
                    if not p0 or not p1 or missing_tr:
                        fetched_secids.add(secid)
                        try:
                            import market_history as mh
                            mh.ensure_bars(secid, instrument, entry_day.isoformat())
                        except Exception:  # noqa: BLE001
                            pass

    # 3. Записываем все исходы без сетевых вызовов внутри транзакции PIT.
    with closing(_conn(db_path)) as pconn, pconn:
        def record(did: int, horizon: int, metric: str, value: float | None, note: str) -> None:
            nonlocal measured, no_data
            status = "measured" if value is not None else "no_data"
            result = pconn.execute(
                "INSERT INTO decision_outcomes "
                "(decision_id, horizon_days, measured_at, metric, value, status, note) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(decision_id, horizon_days, metric) DO UPDATE SET "
                "measured_at = CASE WHEN excluded.status = 'measured' THEN excluded.measured_at "
                "ELSE decision_outcomes.measured_at END, value = excluded.value, "
                "status = excluded.status, note = excluded.note "
                "WHERE decision_outcomes.status = 'no_data' "
                "AND (excluded.status = 'measured' OR excluded.note IS NOT decision_outcomes.note)",
                (did, horizon, now, metric, value, status, note),
            )
            if value is None:
                no_data += int(result.rowcount and (did, horizon, metric) not in existing)
            else:
                measured += result.rowcount

        with db.get_conn(db_path) as mconn:
            for dec in decisions:
                did = dec["id"]
                if did in cancelled_ids:
                    continue
                kind = dec["kind"]
                if kind == "advisor_shadow_pick":
                    try:
                        import advisor_outcomes
                        # Быстрый выход: не дёргаем сеть и daily_bars, если все применимые горизонты уже measured.
                        dec_d = json.loads(dec.get("details_json") or "{}")
                        m_name = advisor_outcomes.KEEP_METRIC if dec_d.get("action") == "keep" else advisor_outcomes.METRIC
                        if dec_d.get("reliable") is True and all(
                            existing.get((did, h, m_name)) == "measured" for h in advisor_outcomes.HORIZONS
                        ):
                            continue
                        advisor_outcomes.measure(dec, mconn, today_dt, existing, record, fetched=None)
                    except Exception as e:
                        print("advisor_outcomes.measure failed:", e)
                    continue
                # До сверки цена отметки могла совпасть с лимитом по умолчанию.
                # Пересчитываем и старые измерения, не меняя исходный decision_log.
                if kind in ("bond_pick_bought", "bond_swap_sold"):
                    value, note = _execution_outcome(dec, mconn)
                    result = pconn.execute(
                        "INSERT INTO decision_outcomes "
                        "(decision_id, horizon_days, measured_at, metric, value, status, note) "
                        "VALUES (?, 0, ?, 'slippage_bps', ?, ?, ?) "
                        "ON CONFLICT(decision_id,horizon_days,metric) DO UPDATE SET "
                        "measured_at=excluded.measured_at, value=excluded.value, status=excluded.status, note=excluded.note "
                        "WHERE value IS NOT excluded.value OR status IS NOT excluded.status OR note IS NOT excluded.note",
                        (did, now, value, "measured" if value is not None else "no_data", note),
                    )
                    measured += int(value is not None and result.rowcount)
                    no_data += int(value is None and result.rowcount)

                # Закрытия после решения: дневные бары не содержат времени возможного исполнения.
                if kind not in regular_kinds:
                    continue
                try:
                    decided_at = _decision_time(dec["ts"])
                except (TypeError, ValueError):
                    continue
                start = decided_at.date()
                age_days = (today_dt - start).days
                if age_days < 30:
                    continue
                secid = dec.get("subject_secid") or dec.get("subject_isin")
                isin = dec.get("subject_isin")
                instrument = instruments.get(did)
                entry_day = start + timedelta(days=1)
                price_metrics = {"price_change_pct": "close"}
                if instrument == "bond":
                    price_metrics["total_return_pct"] = "tr"

                for horizon in (30, 90, 180):
                    if age_days <= horizon:
                        continue
                    target = start + timedelta(days=horizon)

                    if secid and any(existing.get((did, horizon, metric)) in (None, "no_data")
                                     for metric in price_metrics):
                        p0 = _closed_bar(mconn, secid, entry_day, today_dt)
                        p1 = _closed_bar(mconn, secid, target, today_dt)
                        for metric, field in price_metrics.items():
                            if existing.get((did, horizon, metric)) not in (None, "no_data"):
                                continue
                            v0 = p0[field] if p0 else None
                            v1 = p1[field] if p1 else None
                            note = {
                                "decision_at": decided_at.isoformat(),
                                "timezone": cu.MSK.key,
                                "horizon_unit": "calendar_days",
                                "entry_basis": "first_close_after_decision_day",
                                "target_basis": "first_close_on_or_after_target_day",
                                "price_type": field,
                                "entry_date": p0["trade_date"] if p0 else None,
                                "exit_date": p1["trade_date"] if p1 else None,
                                "entry_value": v0,
                                "exit_value": v1,
                            }
                            if v0 and v1 and v0 > 0 and v1 > 0:
                                record(did, horizon, metric, round((v1 / v0 - 1) * 100, 3), json.dumps(note))
                            elif age_days > horizon + 7:
                                record(did, horizon, metric, None, json.dumps(note))

                    if (isin and instrument == "bond"
                            and existing.get((did, horizon, "rating_downgrade")) in (None, "no_data")):
                        value, note = _rating_downgrade(mconn, isin.upper(), decided_at,
                                                        decided_at + timedelta(days=horizon))
                        record(did, horizon, "rating_downgrade", value, note)

    return {"measured": measured, "no_data": no_data}


PIT_BACKUP_STATE_KEY = "pit_backup_state"


def _env_truthy(name: str) -> bool:
    return str(os.getenv(name) or "").strip().lower() in ("1", "true", "yes", "on")


def _env_falsy(name: str) -> bool:
    raw = os.getenv(name)
    return raw is not None and str(raw).strip().lower() in ("0", "false", "no", "off")


def _safe_main_state(key: str, db_path: Path | str | None = None) -> Any:
    base = Path(db_path) if db_path else Path(db.DB_PATH)
    if not base.exists():
        return None
    try:
        with closing(sqlite3.connect(base.resolve().as_uri() + "?mode=ro", uri=True, timeout=10.0)) as conn:
            row = conn.execute("SELECT value FROM agent_state WHERE key = ?", (key,)).fetchone()
            return json.loads(row[0]) if row and row[0] is not None else None
    except (sqlite3.Error, ValueError, OSError):
        return None


def _record_pit_backup_seen(dest: Path, db_path: Path | str | None = None) -> None:
    base = Path(db_path) if db_path else Path(db.DB_PATH)
    if not base.exists():
        return
    try:
        db.set_state(
            PIT_BACKUP_STATE_KEY,
            {"seen": True, "last_backup_at": _now(), "file": dest.name},
            db_path=base,
        )
    except (sqlite3.Error, OSError):
        pass


def _pit_backup_disabled(db_path: Path | str | None = None) -> bool:
    if _env_truthy("PIT_BACKUP_DISABLED") or _env_falsy("PIT_BACKUP_ENABLED"):
        return True
    return bool(_safe_main_state("pit_backup_disabled", db_path))


def _pit_was_expected(dest: Path, db_path: Path | str | None = None) -> bool:
    state = _safe_main_state(PIT_BACKUP_STATE_KEY, db_path)
    if isinstance(state, dict) and state.get("seen"):
        return True
    if _safe_main_state("task_ok:cloud_backup_pit", db_path):
        return True
    prev_check = _safe_main_state("restore_check", db_path)
    if isinstance(prev_check, dict) and isinstance(prev_check.get("pit"), dict):
        if prev_check["pit"].get("ok") is True or prev_check["pit"].get("file"):
            return True
    parent = dest.parent
    if parent.exists():
        for candidate in parent.glob("agent_pit-*.db*"):
            if candidate.is_file() and candidate != dest:
                return True
    return False


def backup_pit_to(dest: Path | str, db_path: Path | str | None = None) -> bool:
    """Атомарная проверяемая копия базы PIT-архива.
    На чистой установке (файла ещё не было и копии не велись) возвращает False.
    Если исходная база исчезла после прошлых успешных копий и PIT не отключён явно,
    бросает FileNotFoundError."""
    dest_path = Path(dest)
    path = pit_path(db_path)
    if not path.exists():
        if _pit_backup_disabled(db_path):
            return False
        if _pit_was_expected(dest_path, db_path):
            raise FileNotFoundError(
                f"исчезла исходная база PIT ({path}), хотя ранее резервные копии создавались"
            )
        return False
    db._sqlite_snapshot(path, dest_path)
    _record_pit_backup_seen(dest_path, db_path)
    return True


def site_view(today: date | None = None, db_path: Path | str | None = None) -> dict[str, Any]:
    """Сводка состояния «живой памяти» и 3 оставшихся живых экспериментов для сайта."""
    counts = {
        "universe_days": 0,
        "universe_rows": 0,
        "ratings_weeks": 0,
        "fns_releases": 0,
        "card_versions": 0,
        "quote_rows": 0,
        "decisions": 0,
        "outcomes_measured": 0,
    }
    capture_runs: list[dict[str, Any]] = []
    outcomes_summary: list[dict[str, Any]] = []

    path = pit_path(db_path)
    if path.exists():
        try:
            with closing(_conn(db_path)) as conn:
                counts["universe_days"] = conn.execute("SELECT COUNT(DISTINCT as_of) FROM snap_universe").fetchone()[0]
                counts["universe_rows"] = conn.execute("SELECT COUNT(*) FROM snap_universe").fetchone()[0]
                counts["ratings_weeks"] = conn.execute("SELECT COUNT(DISTINCT as_of) FROM snap_ratings").fetchone()[0]
                counts["fns_releases"] = conn.execute("SELECT COUNT(DISTINCT as_of) FROM snap_fns").fetchone()[0]
                counts["card_versions"] = conn.execute("SELECT COUNT(*) FROM snap_card_versions").fetchone()[0]
                counts["quote_rows"] = conn.execute("SELECT COUNT(*) FROM snap_quotes").fetchone()[0]
                counts["decisions"] = conn.execute("SELECT COUNT(*) FROM decision_log WHERE kind != 'advisor_shadow_pick'").fetchone()[0]
                cancelled_ids = _cancelled_decision_ids(conn)
                measured_rows = conn.execute(
                    "SELECT o.decision_id, d.kind, o.horizon_days, o.metric, o.value "
                    "FROM decision_outcomes o JOIN decision_log d ON d.id = o.decision_id "
                    "WHERE o.status = 'measured' AND d.kind != 'advisor_shadow_pick'"
                ).fetchall()
                active_measured = [r for r in measured_rows if int(r["decision_id"]) not in cancelled_ids]
                counts["outcomes_measured"] = len(active_measured)
                capture_runs = [
                    dict(r) for r in conn.execute(
                        "SELECT source, status, row_count, release_date, finished_at "
                        "FROM capture_runs ORDER BY id DESC LIMIT 4"
                    ).fetchall()
                ]
                grouped: dict[tuple[str, int, str], list[float]] = {}
                for r in active_measured:
                    if r["value"] is not None:
                        grouped.setdefault((r["kind"], int(r["horizon_days"]), r["metric"]), []).append(float(r["value"]))
                outcomes_summary = [
                    {
                        "kind": k,
                        "horizon_days": h,
                        "metric": m,
                        "n": len(vals),
                        "avg_val": round(sum(vals) / len(vals), 2),
                    }
                    for (k, h, m), vals in sorted(grouped.items())
                ]
        except sqlite3.Error:
            pass

    live_signals: list[dict[str, Any]] = []
    try:
        import learning
        keep = {"div_rally", "imoex_inclusion", "imoex_exclusion_short", "broker_idea"}
        review_dates = {
            "div_rally": "2027-06-01",
            "imoex_inclusion": "2027-06-01",
            "imoex_exclusion_short": "2027-06-01",
            "broker_idea": "2027-06-05",
        }
        try:
            k_rows = learning.knowledge_rows(signal_types=keep)
        except TypeError:
            k_rows = learning.knowledge_rows()
        for row in k_rows:
            if row["signal_type"] in keep:
                live_signals.append({**row, "review_date": review_dates.get(row["signal_type"])})
    except Exception:  # noqa: BLE001
        pass

    return {
        "counts": counts,
        "capture_runs": capture_runs,
        "outcomes_summary": outcomes_summary,
        "live_signals": live_signals,
    }


def pick_history(db_path: Path | str | None = None) -> list[dict]:
    """Исходы показов, включая ещё не созревшие. Отменённые решения исключены."""
    if not pit_path(db_path).exists():
        return []
    with closing(_conn(db_path)) as conn:
        cancelled = _cancelled_decision_ids(conn)
        rows = conn.execute("""
            SELECT d.id,d.ts,d.subject_isin,d.details_json,d.rule_version,
                   o.horizon_days,o.value,o.note
            FROM decision_log d LEFT JOIN decision_outcomes o ON d.id=o.decision_id
              AND o.metric='total_return_pct' AND o.status='measured'
            WHERE d.kind='bond_pick_shown' AND d.quantity>0 ORDER BY d.id
        """)
        picks = {}
        for r in rows:
            if r["id"] in cancelled:
                continue
            try:
                meta = json.loads(r["details_json"] or "{}")
                if not isinstance(meta, dict):
                    continue
                day = _decision_time(r["ts"]).date().isoformat()
            except (TypeError, ValueError):
                continue
            item = picks.setdefault(r["id"], dict(day=day,
                isin=r["subject_isin"], account=meta.get("account_id"), run=meta.get("run_id"),
                rev=r["rule_version"], returns={}))
            if r["value"] is not None:
                try:
                    note = json.loads(r["note"] or "{}")
                except (TypeError, ValueError):
                    continue
                if not isinstance(note, dict):
                    continue
                item["returns"][r["horizon_days"]] = (note.get("entry_date"), note.get("exit_date"), r["value"])
        return list(picks.values())
