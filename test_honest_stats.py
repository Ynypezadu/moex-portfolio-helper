"""Честность статистики сигналов (консилиум 18.11, пункты 1–5)."""
import sqlite3
from datetime import date, timedelta

import backtest
import db
import knowledge
import learning


# --- 1. зависимые случаи ---------------------------------------------------
def test_cluster_same_day_averaged_and_blocks_by_horizon():
    days = [f"2025-01-{d:02d}" for d in range(1, 31)]
    ev = [("2025-01-01", 2.0), ("2025-01-01", 4.0), ("2025-01-02", 6.0), ("2025-01-03", 0.0),
          ("2025-01-10", 1.0)]
    # горизонт 3: блок открыт 01.01, в него 02.01 (расстояние 1); 03.01 — расстояние 2 (<3) тоже; 10.01 — новый блок
    out = learning.cluster_cases(ev, 3, days)
    assert len(out) == 2
    assert abs(out[0] - (3.0 + 6.0 + 0.0) / 3) < 1e-9 and out[1] == 1.0
    # горизонт 1: каждый день — свой блок (после усреднения дня)
    assert learning.cluster_cases(ev, 1, days) == [3.0, 6.0, 0.0, 1.0]
    assert learning.cluster_cases([(*e, object()) for e in ev], 1, days) == [3.0, 6.0, 0.0, 1.0]
    # горизонт 0 → 1; события без даты — отдельные блоки
    assert sorted(learning.cluster_cases([("", 1.0), ("", 2.0)], 0, days)) == [1.0, 2.0]


def test_cluster_calendar_fallback_without_bars():
    ev = [("2025-01-01", 1.0), ("2025-01-02", 3.0), ("2025-01-08", 5.0)]
    # без баров торговые дни ≈ будни: 01.01.2025 — среда; 08.01 — 5 будней спустя → при горизонте 5 новый блок
    assert learning.cluster_cases(ev, 5, []) == [2.0, 5.0]


def test_overlapping_history_shrinks_n():
    days = [f"2025-02-{d:02d}" for d in range(1, 29)]
    ev = [(d, 1.0, d) for d in days[:10]]
    train, test = backtest._split_stats({"anomaly_up_short": ev}, days)
    assert test[0]["n"] < 10


# --- 2. нейтральная полоса -------------------------------------------------
def test_neutral_band_ties():
    b = learning.NEUTRAL_BAND_PCT
    s = learning.summarize([b + 0.01, b, -b, -b - 0.01, 0.0])
    assert s["n"] == 5 and s["hits"] == 1 and s["ties"] == 3
    assert abs(s["mean_excess"] - 0.0) < 1e-3
    p = learning.pool(s, s)
    assert p["ties"] == 6 and p["hits"] == 2


# --- 3. версия правила -----------------------------------------------------
def test_signal_stats_migration_adds_rule_rev(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript("""CREATE TABLE signal_stats (signal_type TEXT NOT NULL, source TEXT NOT NULL,
        n INTEGER NOT NULL, hits INTEGER NOT NULL, mean_excess REAL, std_excess REAL, period_from TEXT,
        period_to TEXT, updated_at TEXT NOT NULL, PRIMARY KEY (signal_type, source));
        INSERT INTO signal_stats VALUES ('stock_dip_buy','backtest_test',50,20,0.5,2.0,'a','b','t');""")
    conn.commit(); conn.close()
    db.init_db(path)
    conn = sqlite3.connect(path)
    row = conn.execute("SELECT n, ties, rule_rev FROM signal_stats").fetchone()
    assert row == (50, 0, learning.current_rule_rev("stock_dip_buy"))
    assert "rule_rev" in {r[1] for r in conn.execute("PRAGMA table_info(sent_ideas)")}


def test_old_rule_rev_rows_ignored_but_kept(tmp_path, monkeypatch):
    path = tmp_path / "t.db"
    db.init_db(path)
    monkeypatch.setattr(db, "DB_PATH", path)
    cur = learning.current_rule_rev("stock_dip_buy")
    base = {"signal_type": "stock_dip_buy", "n": 100, "hits": 50, "ties": 0, "mean_excess": 1.0,
            "std_excess": 1.0, "period_from": "a", "period_to": "b"}
    db.replace_signal_stats("backtest_test", [{**base, "rule_rev": "oldrev"}, {**base, "n": 40, "rule_rev": cur}])
    per = learning._stats_by_signal()["stock_dip_buy"]
    assert per["backtest_test"]["n"] == 40
    # повторная запись текущей версии не стирает старую
    db.replace_signal_stats("backtest_test", [{**base, "n": 41, "rule_rev": cur}])
    revs = {r["rule_rev"]: r["n"] for r in db.get_signal_stats() if r["signal_type"] == "stock_dip_buy"}
    assert revs == {"oldrev": 100, cur: 41}


def test_save_idea_stores_rule_rev(tmp_path, monkeypatch):
    path = tmp_path / "t.db"
    db.init_db(path)
    monkeypatch.setattr(db, "DB_PATH", path)
    monkeypatch.setattr(learning, "regime_snapshot", lambda: {})
    learning.save_idea({"ticker_or_isin": "SBER", "secid": "SBER", "sec_type": "stock", "action": "КУПИТЬ",
                        "entry_price": 1.0, "signal_type": "stock_dip_buy"}, "shadow_hypothesis")
    with db.get_conn(path) as c:
        assert c.execute("SELECT rule_rev FROM sent_ideas").fetchone()[0] == learning.current_rule_rev("stock_dip_buy")


def test_live_results_keeps_real_evaluation_timestamp(tmp_path, monkeypatch):
    path = tmp_path / "dated.db"
    monkeypatch.setattr(learning, "regime_snapshot", lambda: {})
    monkeypatch.setattr(db, "DB_PATH", path)
    idea = learning.save_idea({"ticker_or_isin": "SBER", "secid": "SBER", "sec_type": "stock", "action": "КУПИТЬ",
                               "entry_price": 1.0, "signal_type": "stock_dip_buy"}, "shadow_hypothesis")
    stamp = "2026-11-23T22:00:00+00:00"
    monkeypatch.setattr(db, "_now", lambda: stamp)
    assert db.save_journal_evaluation(idea, "2026-10-27", "2026-11-20", 1.1, 10.0, 1.0, 8.0, "win")
    (row,) = db.get_live_results()
    assert row["evaluated_at"] == stamp and row["eval_date"] == "2026-11-20"
    assert learning._available_day(row) == "2026-11-24"
    assert learning._available_day({**row, "eval_date": "2026-11-25"}) == "2026-11-25"


def test_live_stats_grouped_by_rule_rev(monkeypatch):
    rows = [{"signal_type": "stock_dip_buy", "excess_pct": 1.0, "entry_date": "2026-11-02", "horizon_days": 20, "rule_rev": "old"},
            {"signal_type": "stock_dip_buy", "excess_pct": 3.0, "entry_date": "2026-11-02", "horizon_days": 20, "rule_rev": None}]
    saved = {}
    monkeypatch.setattr(learning.db, "get_live_results", lambda: rows)
    monkeypatch.setattr(learning.db, "replace_signal_stats", lambda source, stats: saved.update({source: stats}))
    monkeypatch.setattr(learning, "_imoex_trading_days", lambda: None)
    learning.refresh_live_stats()
    revs = {s["rule_rev"] for s in saved["live"]}
    assert revs == {"old", learning.current_rule_rev("stock_dip_buy")}


def test_eval_method_in_eval_rev(monkeypatch):
    sig = learning.SIGNALS["stock_dip_buy"]
    before = knowledge.eval_rev(sig)
    monkeypatch.setattr(knowledge, "EVAL_METHOD", knowledge.EVAL_METHOD + 1)
    assert knowledge.eval_rev(sig) != before


# --- 4. граница истории и жизни --------------------------------------------
def test_history_exit_after_live_since_excluded(monkeypatch):
    monkeypatch.setattr(learning, "_imoex_trading_days", lambda: None)
    live = learning.LIVE_SINCE
    ev = [("2025-05-05", 1.0, "2025-05-07"), ("2026-10-26", 9.0, "2026-10-28"), ("2026-10-23", 2.0, live)]
    _, test = backtest._split_stats({"anomaly_down_buy": ev}, None)
    assert test[0]["period_to"] == "2026-10-23"
    assert test[0]["n"] == 2


# --- 5. единый рубильник (этап C2) ------------------------------------------
def test_breaker_protective_signals_never_pause(monkeypatch):
    monkeypatch.setattr(learning, "_imoex_trading_days", lambda: None)
    for sig in ("bond_offer", "offer_below_98", "bond_credit_stress", "bond_exchange_flag",
                "rating_downgrade", "rating_revoked", "issuer_news"):
        monkeypatch.setattr(db, "get_live_results", lambda s=sig: [{"signal_type": s, "excess_pct": -5.0}] * 10)
        st = learning.breaker_status(sig)
        assert st["paused"] is False and st["reason"] is None


def test_breaker_needs_8_cases_and_triggers_on_streak_or_sum(monkeypatch):
    monkeypatch.setattr(learning, "_imoex_trading_days", lambda: None)
    # 7 случаев (< 8) — не выключается даже при 4 подряд в минус
    monkeypatch.setattr(db, "get_live_results", lambda: [
        {"signal_type": "stock_dip_buy", "excess_pct": x} for x in [2.0, 2.0, 2.0, -1.0, -1.0, -1.0, -1.0]
    ])
    st7 = learning.breaker_status("stock_dip_buy")
    assert st7["paused"] is False and st7["live_n"] == 7

    # 8 случаев, 4 подряд < 0 -> пауза
    monkeypatch.setattr(db, "get_live_results", lambda: [
        {"signal_type": "stock_dip_buy", "excess_pct": x} for x in [2.0, 2.0, 2.0, 2.0, -0.5, -0.5, -0.5, -0.5]
    ])
    st8 = learning.breaker_status("stock_dip_buy")
    assert st8["paused"] is True and st8["live_n"] == 8 and "4 подряд" in st8["reason"]

    # Сумма 8 случаев == -8.0 (граница) без 4 подряд < 0 -> пауза
    monkeypatch.setattr(db, "get_live_results", lambda: [
        {"signal_type": "stock_dip_buy", "excess_pct": x} for x in [1.0, -3.0, 1.0, -3.0, 1.0, -3.0, 1.0, -3.0]
    ])
    st_sum = learning.breaker_status("stock_dip_buy")
    assert st_sum["paused"] is True and "сумма" in st_sum["reason"]

    # Группировка по дням входа (как refresh_live_stats): 10 сделок в 2 дня не дают 8 случаев
    monkeypatch.setattr(db, "get_live_results", lambda: [
        {"signal_type": "stock_dip_buy", "excess_pct": -2.0, "entry_date": "2026-11-02" if i < 5 else "2026-11-03", "horizon_days": 20}
        for i in range(10)
    ])
    assert learning.breaker_status("stock_dip_buy")["live_n"] == 1
    assert learning.breaker_status("stock_dip_buy")["paused"] is False


def _known_breaker_rows(signal, values):
    rows = []
    for i, value in enumerate(values):
        entry = date(2023, 1, 2) + timedelta(days=35 * i)
        rows.append({"signal_type": signal, "excess_pct": value, "entry_date": entry.isoformat(),
                     "eval_date": (entry + timedelta(days=30)).isoformat()})
    return rows


def test_breaker_non_calendar_recovery_after_15_cases(tmp_path, monkeypatch):
    path = tmp_path / "br.db"
    db.init_db(path)
    monkeypatch.setattr(db, "DB_PATH", path)
    monkeypatch.setattr(learning, "_imoex_trading_days", lambda: None)

    cur = learning.current_rule_rev("stock_dip_buy")
    db.replace_signal_stats("backtest_test", [{
        "signal_type": "stock_dip_buy", "n": 40, "hits": 30, "ties": 0,
        "mean_excess": 2.0, "std_excess": 1.0, "period_from": "a", "period_to": "b", "rule_rev": cur,
    }])

    trip = [1.0, 1.0, 1.0, 1.0, -1.0, -1.0, -1.0, -1.0]
    # 14 случаев после срабатывания — ещё на паузе
    monkeypatch.setattr(db, "get_live_results", lambda: _known_breaker_rows("stock_dip_buy", trip + [2.0] * 14))
    assert learning.breaker_status("stock_dip_buy")["paused"] is True
    assert learning.should_show({"signal_type": "stock_dip_buy"}) is False

    # 15 одинаковых положительных случаев с нулевым разбросом паузу не снимают.
    monkeypatch.setattr(db, "get_live_results", lambda: _known_breaker_rows("stock_dip_buy", trip + [2.0] * 15))
    assert learning.breaker_status("stock_dip_buy")["paused"] is True
    assert not learning._has_recovery_edge({"n": 15, "mean_excess": 2.0, "std_excess": None})

    # При достаточном t и положительном разбросе правило снова работает.
    varied = [2.0 + 0.1 * (i % 2) for i in range(15)]
    monkeypatch.setattr(db, "get_live_results", lambda: _known_breaker_rows("stock_dip_buy", trip + varied))
    assert learning.breaker_status("stock_dip_buy")["paused"] is False
    assert learning.should_show({"signal_type": "stock_dip_buy"}) is True

    # Если у 15 случаев после выключения разброс большой и t < 2.0 — остаётся на паузе
    noisy = [0.2 if i % 2 == 0 else -0.1 for i in range(15)]  # mean=0.05, std≈0.155 -> t≈1.25 < 2.0
    monkeypatch.setattr(db, "get_live_results", lambda: _known_breaker_rows("stock_dip_buy", trip + noisy))
    assert learning.breaker_status("stock_dip_buy")["paused"] is True


def test_breaker_calendar_recovery_rolling_20_with_history(tmp_path, monkeypatch):
    path = tmp_path / "cal.db"
    db.init_db(path)
    monkeypatch.setattr(db, "DB_PATH", path)
    monkeypatch.setattr(learning, "_imoex_trading_days", lambda: None)

    cur = learning.current_rule_rev("div_rally")
    db.replace_signal_stats("backtest_test", [{
        "signal_type": "div_rally", "n": 30, "hits": 24, "ties": 0,
        "mean_excess": 2.0, "std_excess": 1.5, "period_from": "a", "period_to": "b", "rule_rev": cur,
    }])

    # 8 случаев: 4 плюса, 4 минуса -> пауза
    trip = [1.0, 1.0, 1.0, 1.0, -1.0, -1.0, -1.0, -1.0]
    monkeypatch.setattr(db, "get_live_results", lambda: _known_breaker_rows("div_rally", trip))
    assert learning.breaker_status("div_rally")["paused"] is True
    assert learning.should_show({"signal_type": "div_rally"}) is False
    row = next(r for r in learning.knowledge_rows() if r["signal_type"] == "div_rally")
    assert row["paused"] is True and row["pause_reason"]

    # 1 и 2 новых случая после выключения (< 3) — ещё на паузе, даже если общий t >= 2
    monkeypatch.setattr(db, "get_live_results", lambda: _known_breaker_rows("div_rally", trip + [2.5]))
    assert learning.breaker_status("div_rally")["paused"] is True
    monkeypatch.setattr(db, "get_live_results", lambda: _known_breaker_rows("div_rally", trip + [2.5, 2.5]))
    assert learning.breaker_status("div_rally")["paused"] is True

    # 3 новых случая, но их среднее <= 0 — остаётся на паузе
    monkeypatch.setattr(db, "get_live_results", lambda: _known_breaker_rows("div_rally", trip + [-1.0, -1.0, 1.5]))
    assert learning.breaker_status("div_rally")["paused"] is True

    # 3 новых положительных случая (mean(after) > 0), последние 4 не все в минусе, сумма 8 > -8, окно 20 (9 из истории + 11 живых) даёт t >= 2 -> включился
    monkeypatch.setattr(db, "get_live_results", lambda: _known_breaker_rows("div_rally", trip + [2.5, 2.5, 2.5]))
    assert learning.breaker_status("div_rally")["paused"] is False
    assert learning.should_show({"signal_type": "div_rally"}) is True

    # Если живые потери перевешивают хвост истории (t < 2) — остаётся на паузе даже после 3 небольших плюсов
    heavy = [0.5, 0.5, 0.5, 0.5, -4.0, -4.0, -4.0, -4.0, 0.1, 0.1, 0.1]
    monkeypatch.setattr(db, "get_live_results", lambda: _known_breaker_rows("div_rally", heavy))
    assert learning.breaker_status("div_rally")["paused"] is True


def test_breaker_replays_late_old_outcomes_without_rewriting_trip(monkeypatch):
    monkeypatch.setattr(learning, "_live_horizon", lambda signal, horizons: 1)
    signal = "stock_dip_buy"
    rows = _known_breaker_rows(signal, [2.0] * 4 + [-1.0] * 4)
    last = rows[-1]
    pause = (date.fromisoformat(last["eval_date"]) + timedelta(days=1)).isoformat()
    last["evaluated_at"] = f"{last['eval_date']}T22:00:00+00:00"
    late_date = (date.fromisoformat(pause) + timedelta(days=2)).isoformat()
    late = {**last, "excess_pct": 9.0, "evaluated_at": f"{late_date}T10:00:00+00:00"}
    reason, count, pause_date = learning._breaker_replay(signal, rows + [late], [], None)
    assert reason and count == 8 and pause_date == pause

    following = []
    for i in range(15):
        entry_day = date.fromisoformat(pause) + timedelta(days=8 + i * 7)
        following.append({"signal_type": signal, "excess_pct": 2.0 + 0.2 * (i % 2),
                          "entry_date": entry_day.isoformat(),
                          "eval_date": (entry_day + timedelta(days=1)).isoformat()})
    pre_pause = {**following[0], "entry_date": (date.fromisoformat(pause) - timedelta(days=1)).isoformat()}
    unknown_entry = {**following[0], "entry_date": None}
    reason, _, pause_date = learning._breaker_replay(signal, rows + [late, pre_pause, unknown_entry] + following[:14], [], None)
    assert reason and pause_date == pause
    assert learning._breaker_replay(signal, rows + [late, pre_pause, unknown_entry] + following, [], None)[0] is None


def test_breaker_waits_for_whole_moscow_day_of_results(monkeypatch):
    monkeypatch.setattr(learning, "_live_horizon", lambda signal, horizons: 1)
    signal = "stock_dip_buy"
    rows = _known_breaker_rows(signal, [2.0] * 4 + [-1.0] * 4 + [2.0])
    for row in rows:
        row["evaluated_at"] = "2024-01-01T22:00:00+00:00"
        assert row["eval_date"] < "2024-01-02"
    assert learning._breaker_replay(signal, rows, [], None) == (None, 9, None)


def test_breaker_recomputes_horizon_and_calendar_only_from_as_of_prefix(monkeypatch):
    original = learning._case_blocks
    snapshots = []

    def inspect_blocks(events, horizon, days, **kwargs):
        snapshots.append((len(events), horizon, days))
        return original(events, horizon, days, **kwargs)

    monkeypatch.setattr(learning, "_case_blocks", inspect_blocks)
    calendar = ["2026-10-26", "2026-10-27", "2026-10-28", "2026-10-29"]
    rows = [
        {"entry_date": "2026-10-26", "excess_pct": 1.0, "horizon_days": 1, "eval_date": "2026-10-27"},
        {"entry_date": "2026-10-27", "excess_pct": 1.0, "horizon_days": 20, "eval_date": "2026-10-28"},
    ]
    learning._breaker_replay("llm_market", rows, calendar, None)
    assert snapshots == [(1, 1, calendar[:2]), (2, 20, calendar[:3])]


def test_breaker_orders_newly_known_blocks_after_newer_entry_dates(monkeypatch):
    monkeypatch.setattr(learning, "_live_horizon", lambda signal, horizons: 1)
    signal = "stock_dip_buy"
    known = _known_breaker_rows(signal, [2.0] * 8)
    older = _known_breaker_rows(signal, [-1.0] * 4)
    for row in older:
        entry = date.fromisoformat(row["entry_date"]) - timedelta(days=365)
        row.update(entry_date=entry.isoformat(), evaluated_at="2024-01-02T12:00:00+00:00")
    reason, count, pause_date = learning._breaker_replay(signal, known + older, [], None)
    assert count == 12 and pause_date == "2024-01-02"
    assert reason == "4 подряд хуже индекса"


def test_breaker_partial_calendar_uses_weekdays_outside_bars(monkeypatch):
    monkeypatch.setattr(learning, "_live_horizon", lambda signal, horizons: 2)
    dates = ["2026-10-05", "2026-10-12", "2026-10-19", "2026-10-26"]
    rows = [{"entry_date": entry, "eval_date": "2026-10-30", "excess_pct": 1.0} for entry in dates]
    partial = ["2026-10-14", "2026-10-15", "2026-10-16"]
    assert learning._breaker_replay("llm_market", rows, partial, None) == (None, 4, None)
