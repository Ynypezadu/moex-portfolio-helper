import json
import sqlite3
from dataclasses import replace

import pytest

import db
import knowledge
import learning


@pytest.fixture()
def src(tmp_path):
    path = tmp_path / "src.db"
    db.init_db(path)
    conn = sqlite3.connect(path)
    rows = []
    for key, sig in learning.SIGNALS.items():
        if not sig.tradeable:
            continue
        for source, n, mean in (("backtest_train", 100, 0.5), ("backtest_test", 80, 0.9), ("live", 12, 0.4)):
            rows.append((key, source, n, n * 6 // 10, mean, 2.0, "2020-01-01", "2026-10-30", "2026-11-17T03:00:00",
                         knowledge.EVAL_METHOD))
    conn.executemany("INSERT INTO signal_stats (signal_type, source, n, hits, mean_excess, std_excess, period_from, "
                     "period_to, updated_at, eval_method) VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    yield conn
    conn.close()


def _empty(tmp_path, name="dst.db"):
    path = tmp_path / name
    db.init_db(path)
    return sqlite3.connect(path)


def _statuses(conn, keys):
    conn.row_factory = sqlite3.Row
    per = {}
    for r in conn.execute("SELECT * FROM signal_stats"):
        per.setdefault(r["signal_type"], {})[r["source"]] = dict(r)
    return {k: learning.verdict(per.get(k, {}))["status"] for k in keys}


def _counts(conn):
    return {tuple(r[:2]): r[2] for r in conn.execute("SELECT signal_type, source, n FROM signal_stats")}


def test_scope_classification_fixed():
    assert knowledge.SCOPE_PORTFOLIO == {
        "llm_portfolio", "llm_portfolio_pro", "stock_peak", "stock_drop_watch", "bond_daily_drop",
        "bond_credit_stress", "issuer_news", "geo_sector_short", "geo_sector_buy", "geo_ofz_buy"}
    assert knowledge.SCOPE_LLM == {"llm_market", "llm_outlook", "weekly_thesis", "weekly_review_idea"}
    assert knowledge.scope_of("stock_dip_buy") == "market"


def test_roundtrip_same_market_statuses(src, tmp_path):
    data = knowledge.export_knowledge(src)
    dst = _empty(tmp_path)
    knowledge.import_knowledge(dst, data)
    market = [s["signal_id"] for s in data["signals"] if s["portable"]]
    assert market
    # в пустой базе нет live: статус по истории = статус у источника без live
    expected = {}
    for k in market:
        per = {"backtest_train": dict(zip(("n", "hits", "mean_excess", "std_excess"), (100, 60, 0.5, 2.0))),
               "backtest_test": dict(zip(("n", "hits", "mean_excess", "std_excess"), (80, 48, 0.9, 2.0)))}
        expected[k] = learning.verdict(per)["status"]
    assert _statuses(dst, market) == expected
    assert not any(src_ == "live" for (_, src_) in _counts(dst))


def test_reimport_and_back_to_source_keep_n(src, tmp_path):
    data = knowledge.export_knowledge(src)
    dst = _empty(tmp_path)
    knowledge.import_knowledge(dst, data)
    before = _counts(dst)
    knowledge.import_knowledge(dst, data)
    assert _counts(dst) == before
    src_before = _counts(src)
    knowledge.import_knowledge(src, data)
    assert _counts(src) == src_before
    assert dst.execute("SELECT COUNT(*) FROM gifted_stats").fetchone()[0] == \
        dst.execute("SELECT COUNT(DISTINCT signal_id) FROM gifted_stats").fetchone()[0]


def test_changed_threshold_blocks_backtest(src, tmp_path, monkeypatch):
    data = knowledge.export_knowledge(src)
    sig = learning.SIGNALS["stock_dip_buy"]
    monkeypatch.setitem(learning.SIGNALS, "stock_dip_buy", replace(sig, horizon_days=sig.horizon_days + 1))
    dst = _empty(tmp_path)
    knowledge.import_knowledge(dst, data)
    assert not [k for k in _counts(dst) if k[0] == "stock_dip_buy"]
    assert [k for k in _counts(dst) if k[0] == "stock_spike_short"]


def test_threshold_constant_changes_rev(monkeypatch):
    before = knowledge.rule_rev(learning.SIGNALS["stock_dip_buy"])
    monkeypatch.setattr(learning, "DIP_PCT", -4.0)
    assert knowledge.rule_rev(learning.SIGNALS["stock_dip_buy"]) != before


def test_portfolio_live_not_exported_and_no_personal(src):
    src.execute("CREATE TABLE IF NOT EXISTS portfolio_secret (x)")
    src.execute(
        "INSERT INTO portfolio (isin, name, sec_type, quantity, currency, value_rub, secid, updated_at) "
        "VALUES ('RU000SECRET1', 'Секретная бумага', 'stock', 100, 'RUB', 250000.0, 'SBER', '2026-12-07')"
    )
    data = knowledge.export_knowledge(src)
    for s in data["signals"]:
        if s["scope"] == "portfolio":
            assert "live" not in s["blocks"], s["signal_id"]
            assert s["portable"] is False
    text = json.dumps(data, ensure_ascii=False)
    assert "₽" not in text
    forbidden = {"portfolio", "trades", "amount", "secid", "isin", "price", "positions", "sum", "balance"}

    def walk(o):
        if isinstance(o, dict):
            for k, v in o.items():
                assert k.lower() not in forbidden, k
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(data)


def test_deterministic_file(src, tmp_path):
    p = tmp_path / "k.json"
    knowledge.write_knowledge(p, src)
    a = p.read_bytes()
    knowledge.write_knowledge(p, src)
    assert p.read_bytes() == a


def test_gifted_does_not_affect_should_show(src, tmp_path, monkeypatch):
    path = tmp_path / "show.db"
    monkeypatch.setattr(db, "DB_PATH", path)
    db.init_db(path)
    conn = sqlite3.connect(path)
    data = knowledge.export_knowledge(src)
    knowledge.import_knowledge(conn, data)
    # убираем подаренную историю: остаётся только gifted_stats
    conn.execute("DELETE FROM signal_stats")
    conn.commit()
    conn.close()
    assert learning.should_show({"signal_type": "stock_dip_buy"}) is False
    assert learning.signal_status("stock_dip_buy") == learning.STATUS_TESTING


def test_bad_schema_rejected(tmp_path):
    with pytest.raises(ValueError):
        knowledge.import_knowledge(_empty(tmp_path), {"schema_version": 99})


def test_bond_daily_drop_is_info_only(src):
    """Гипотеза закрыта 19.11.2026: сигнал — справка, не прогноз и не проверяется на истории."""
    import inspect

    import backtest
    sig = learning.SIGNALS["bond_daily_drop"]
    assert not sig.tradeable and not sig.backtest and sig.direction == 0 and sig.horizon_days == 0
    assert "bond_daily_drop" not in {s["signal_id"] for s in knowledge.export_knowledge(src)["signals"]}
    assert "bond_daily_drop" not in inspect.getsource(backtest.backtest_bonds)
