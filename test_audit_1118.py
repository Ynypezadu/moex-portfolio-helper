"""Исправления аудита 18.11.2026 (docs/audits/audit-1118-summary.md): рейтинги (О1), отметки биржи (И1, И2),
честная статистика (С1–С3), пересчёт облигаций после отчёта (О2), сторож диска. Без сети, нейросетей и Telegram."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

import data_guard
import db
import ratings


@pytest.fixture(autouse=True)
def _tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "a1118.db")
    db.init_db()
    data_guard.reset_memory()
    yield
    data_guard.reset_memory()


# --- О1. Сбой разбора страницы рейтингов не должен превращаться в «отзыв» и «продать» -----------------------

GOOD = "<div>Кредитный рейтинг АКРА A(RU) </div>"
LAYOUT_CHANGED = "<div>Кредитный рейтинг <img src='badge.png'> смотрите на картинке</div>"  # заголовок остался, оценок нет
ODD = "<div>Кредитный рейтинг АКРА Zz </div>"                                                  # оценка не из шкалы
REVOKED = "<div>Кредитный рейтинг: отсутствует</div>"


def _portfolio(*isins):
    db.save_portfolio([{"isin": i, "secid": i, "name": f"Тест {i}", "sec_type": "bond", "quantity": 10,
                        "currency": "SUR", "live_price": 98.0, "report_price": 98.0} for i in isins])


def _seed(isin, rating="A", details="АКРА A", hours=20):
    """Прежний рейтинг (старше 12 ч — ночь его перечитает, оборот свежий — за ним не ходим)."""
    db.save_rating(isin, rating, details, 5e6)
    old = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    with db.get_conn() as conn:
        conn.execute("UPDATE bond_ratings SET updated_at = ? WHERE isin = ?", (old, isin))
        conn.commit()


def _fake_site(monkeypatch, pages: dict[str, str]):
    asked: list[str] = []

    class Resp:
        status_code = 200

        def __init__(self, text): self.text = text

    class Client:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False

        def get(self, url):
            isin = url.rsplit("/", 1)[-1]
            asked.append(isin)
            return Resp(pages[isin])

    monkeypatch.setattr(ratings.httpx, "Client", Client)
    monkeypatch.setattr(ratings.time, "sleep", lambda s: None)
    monkeypatch.setattr(ratings, "get_bond_turnover", lambda i: pytest.fail("оборот свежий, ходить за ним не нужно"))
    return asked


def _cards():
    with db.get_conn() as conn:
        return [dict(r)["signal_type"] for r in conn.execute("SELECT signal_type FROM sent_ideas").fetchall()]


def _sign_i(isin):
    """Знак «И» так, как его считает bond_swap по текущему состоянию bond_ratings (рейтинг ниже A−/нет — «продать»)."""
    import bond_swap as bs
    v = {"isin": isin, "emitter_id": "E1", "horizon": "2029-01-01", "signs": []}
    return bs.sign_i(v, {"debts": {"E1": 5.0}, "rating_state": bs.rating_states()}, date.today())


@pytest.mark.parametrize("n_changed", [1, 4])
def test_layout_change_on_1_or_4_bonds_keeps_rating_and_gives_no_sign_I(monkeypatch, capsys, n_changed):
    isins = [f"RU{n}" for n in range(n_changed)]
    _portfolio(*isins)
    for i in isins:
        _seed(i, "AA", "АКРА AA")
    _fake_site(monkeypatch, {i: LAYOUT_CHANGED for i in isins})
    ratings.refresh()
    for i in isins:
        assert db.get_ratings()[i]["rating"] == "AA"
        assert _sign_i(i) is None
    assert _cards() == []
    assert db.get_unalerted_rating_changes("2000-01-01") == []
    if n_changed >= ratings.SUSPECT_MASS:
        assert "сменил вёрстку" in capsys.readouterr().out


def test_unrecognized_marks_on_portfolio_bonds_are_not_a_revocation(monkeypatch):
    isins = ["RU0", "RU1", "RU2"]
    _portfolio(*isins)
    for i in isins:
        _seed(i)
    _fake_site(monkeypatch, {i: ODD for i in isins})
    ratings.refresh()
    assert all(db.get_ratings()[i]["rating"] == "A" for i in isins)
    assert all(_sign_i(i) is None for i in isins) and _cards() == []


def test_real_revocation_of_one_bond_is_saved_when_other_pages_parse(monkeypatch):
    _portfolio("RU0", "RU1", "RU2")
    for i in ("RU0", "RU1", "RU2"):
        _seed(i)
    _fake_site(monkeypatch, {"RU0": REVOKED, "RU1": GOOD, "RU2": GOOD})
    ratings.refresh()
    assert db.get_ratings()["RU0"]["rating"] is None
    assert _cards() == ["rating_revoked"]
    assert _sign_i("RU0") == ("И", bs_reason())            # настоящий отзыв — знак «И» есть
    assert _sign_i("RU1") is None                           # у разобранных рейтинг A− и выше


def bs_reason():
    import bond_swap as bs
    return bs.I_REASON


def test_single_suspect_without_live_page_asks_control_page(monkeypatch):
    _portfolio("RU0")
    _seed("RU0")
    _seed("CTRL")                                           # не в портфеле, рейтинг свежий — подходит для проверки
    asked = _fake_site(monkeypatch, {"RU0": REVOKED, "CTRL": GOOD})
    ratings.refresh()
    assert asked == ["RU0", "CTRL"]                         # одна контрольная страница, вёрстка жива → отзыв подтверждён
    assert db.get_ratings()["RU0"]["rating"] is None and _cards() == ["rating_revoked"]


def test_single_suspect_with_dead_control_page_keeps_rating(monkeypatch, capsys):
    _portfolio("RU0")
    _seed("RU0")
    _seed("CTRL")
    _fake_site(monkeypatch, {"RU0": REVOKED, "CTRL": LAYOUT_CHANGED})
    ratings.refresh()
    assert db.get_ratings()["RU0"]["rating"] == "A" and _sign_i("RU0") is None and _cards() == []
    assert "сменил вёрстку" in capsys.readouterr().out


def test_single_suspect_without_any_control_candidate_keeps_rating(monkeypatch):
    _portfolio("RU0")
    _seed("RU0")
    _fake_site(monkeypatch, {"RU0": REVOKED})
    ratings.refresh()
    assert db.get_ratings()["RU0"]["rating"] == "A" and _cards() == []


def test_bond_without_previous_rating_is_saved_as_before(monkeypatch):
    _portfolio("RU0")
    db.save_rating("RU0", None, None, 5e6)
    with db.get_conn() as conn:
        conn.execute("UPDATE bond_ratings SET updated_at = ?", ((datetime.now(timezone.utc) - timedelta(hours=20)).isoformat(),))
        conn.commit()
    _fake_site(monkeypatch, {"RU0": REVOKED})
    assert ratings.refresh() == 1
    assert _cards() == []                                   # защищать нечего: рейтинга и не было


def _stale_candidates(*isins):
    for i in isins:
        db.save_rating(i, "A", "АКРА A")
        old = (datetime.now(timezone.utc) - timedelta(days=15)).isoformat()
        with db.get_conn() as conn:
            conn.execute("UPDATE bond_ratings SET updated_at = ? WHERE isin = ?", (old, i))
            conn.commit()


@pytest.mark.parametrize("n_changed", [1, 4])
def test_refresh_for_layout_change_keeps_rating(monkeypatch, n_changed):
    isins = [f"RU{n}" for n in range(n_changed)]
    _stale_candidates(*isins)
    _fake_site(monkeypatch, {i: LAYOUT_CHANGED for i in isins})
    assert ratings.refresh_for(isins, pause=0) == 0
    assert all(db.get_ratings()[i]["rating"] == "A" for i in isins)


def test_refresh_for_odd_marks_with_previous_rating_not_saved_en_masse(monkeypatch):
    isins = ["RU0", "RU1", "RU2"]
    _stale_candidates(*isins)
    _fake_site(monkeypatch, {i: ODD for i in isins})
    assert ratings.refresh_for(isins, pause=0) == 0
    assert all(db.get_ratings()[i]["rating"] == "A" for i in isins)


def test_refresh_for_unavailable_page_does_not_remove_existing_rating(monkeypatch):
    import httpx

    isin = "RU0"
    _stale_candidates(isin)
    original = db.get_ratings()[isin]
    client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(404)))
    monkeypatch.setattr(ratings.httpx, "Client", lambda **kwargs: client)
    assert ratings.refresh_for([isin], pause=0) == 0
    assert db.get_ratings()[isin] == original


def test_ratings_frozen_after_21_days_when_corpbonds_bad_or_mass_missing(monkeypatch):
    import data_guard as dg
    dg.reset_memory()
    no_block = "<html><body>Заглушка без блока</body></html>"
    isins = ["RU0", "RU1", "RU2"]
    _portfolio(*isins)
    old_25d = (datetime.now(timezone.utc) - timedelta(days=25)).isoformat()
    for i in isins:
        db.save_rating(i, "A", "АКРА A", 5e6)
        with db.get_conn() as conn:
            conn.execute("UPDATE bond_ratings SET updated_at = ? WHERE isin = ?", (old_25d, i))
            conn.commit()
    # 1. Массовое пропадание блока (>= 3) даже для записей старше SUSPECT_MAX_AGE (21 дн.) — не обнуляем!
    _fake_site(monkeypatch, {i: no_block for i in isins})
    assert ratings.refresh() == 0
    assert all(db.get_ratings()[i]["rating"] == "A" for i in isins)
    assert dg.is_bad("corpbonds")

    # 2. Последующий прогон даже по 1 бумаге при активном подозрении/сбое в data_guard — рейтинг тоже заморожен
    _portfolio("RU0")
    assert ratings.refresh() == 0
    assert db.get_ratings()["RU0"]["rating"] == "A"
    assert ratings.refresh_for(["RU1"], pause=0) == 0
    assert db.get_ratings()["RU1"]["rating"] == "A"

    # 3. Когда corpbonds восстановился (хорошая страница снимает mass-подозрение), источник снова обновляет
    _fake_site(monkeypatch, {"RU0": GOOD})
    assert ratings.refresh() == 1
    assert not dg.is_bad("corpbonds")
    dg.reset_memory()


def test_ratings_mixed_suspect_and_dead_layout_freeze_old_ratings(monkeypatch):
    import data_guard as dg
    dg.reset_memory()
    no_block = "<html><body>Заглушка без блока</body></html>"
    old_25d = (datetime.now(timezone.utc) - timedelta(days=25)).isoformat()
    # 1. Смешанный сбой: 2 suspect (ODD) + 1 expired_no_block = 3 >= SUSPECT_MASS -> всё заморожено
    _portfolio("RU0", "RU1", "RU2")
    for i in ("RU0", "RU1", "RU2"):
        db.save_rating(i, "A", "АКРА A", 5e6)
        with db.get_conn() as conn:
            conn.execute("UPDATE bond_ratings SET updated_at = ? WHERE isin = ?", (old_25d, i))
            conn.commit()
    _fake_site(monkeypatch, {"RU0": ODD, "RU1": ODD, "RU2": no_block})
    assert ratings.refresh() == 0
    assert all(db.get_ratings()[i]["rating"] == "A" for i in ("RU0", "RU1", "RU2"))
    assert dg.is_bad("corpbonds")
    dg.reset_memory()
    db.set_state(dg.STATE_KEY, {})

    # 2. Одна старая бумага без блока (< SUSPECT_MASS) при мёртвой контрольной странице -> не обнуляем
    _portfolio("RU0")
    _seed("CTRL")
    _fake_site(monkeypatch, {"RU0": no_block, "CTRL": no_block})
    assert ratings.refresh() == 0
    assert db.get_ratings()["RU0"]["rating"] == "A"
    dg.reset_memory()


def test_refresh_for_real_revocation_saved_when_other_page_parses(monkeypatch):
    _stale_candidates("RU0", "RU1")
    _fake_site(monkeypatch, {"RU0": REVOKED, "RU1": GOOD})
    assert ratings.refresh_for(["RU0", "RU1"], pause=0) == 2
    assert db.get_ratings()["RU0"]["rating"] is None and db.get_ratings()["RU1"]["rating"] == "A"


# --- С1–С3. Честная статистика: метод оценки в строке, версия правила у старых идей, граница «ничьей» -------------

def _stat(**kw):
    base = {"signal_type": "anomaly_up_short", "n": 262, "hits": 120, "ties": 20, "mean_excess": 0.5, "std_excess": 3.0,
            "period_from": "2020-01-01", "period_to": "2026-10-01"}
    base.update(kw)
    return base


def test_signal_stats_has_eval_method_old_rows_null(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript("""CREATE TABLE signal_stats (signal_type TEXT NOT NULL, source TEXT NOT NULL,
        n INTEGER NOT NULL, hits INTEGER NOT NULL, mean_excess REAL, std_excess REAL, period_from TEXT,
        period_to TEXT, updated_at TEXT NOT NULL, ties INTEGER NOT NULL DEFAULT 0, rule_rev TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (signal_type, source, rule_rev));
        INSERT INTO signal_stats VALUES ('anomaly_up_short','backtest_test',1301,500,0.5,2.0,'a','b','t',0,'r1');""")
    conn.commit(); conn.close()
    db.init_db(path)
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT n, eval_method FROM signal_stats").fetchall() == [(1301, None)]
    conn.close()
    # и совсем старая схема (без rule_rev) тоже получает колонку; строки — NULL
    path2 = tmp_path / "older.db"
    conn = sqlite3.connect(path2)
    conn.executescript("""CREATE TABLE signal_stats (signal_type TEXT NOT NULL, source TEXT NOT NULL,
        n INTEGER NOT NULL, hits INTEGER NOT NULL, mean_excess REAL, std_excess REAL, period_from TEXT,
        period_to TEXT, updated_at TEXT NOT NULL, PRIMARY KEY (signal_type, source));
        INSERT INTO signal_stats VALUES ('stock_dip_buy','backtest_test',50,20,0.5,2.0,'a','b','t');""")
    conn.commit(); conn.close()
    db.init_db(path2)
    conn = sqlite3.connect(path2)
    assert conn.execute("SELECT n, eval_method FROM signal_stats").fetchall() == [(50, None)]
    conn.close()


def test_backtest_and_live_write_current_eval_method(monkeypatch):
    import backtest
    import knowledge
    import learning
    # история
    train, test = backtest._split_stats({"stock_dip_buy": [("2021-03-01", 1.0, "2021-03-30"), ("2025-03-03", 2.0, "2025-04-01")]})
    assert [s["eval_method"] for s in train + test] == [knowledge.EVAL_METHOD] * len(train + test) and train + test
    db.replace_signal_stats("backtest_test", test)
    # живая
    rows = [{"signal_type": "stock_dip_buy", "excess_pct": 1.0, "entry_date": "2026-11-02", "horizon_days": 20,
             "rule_rev": None}]
    monkeypatch.setattr(learning.db, "get_live_results", lambda: rows)
    monkeypatch.setattr(learning, "_imoex_trading_days", lambda: None)
    learning.refresh_live_stats()
    methods = {(r["source"]): r["eval_method"] for r in db.get_signal_stats() if r["signal_type"] == "stock_dip_buy"}
    assert methods == {"backtest_test": knowledge.EVAL_METHOD, "live": knowledge.EVAL_METHOD}


def test_export_takes_only_current_method_rows():
    import sqlite3
    import knowledge
    import learning
    sig = learning.current_rule_rev("anomaly_up_short")
    with db.get_conn() as conn:
        conn.execute("INSERT INTO signal_stats (signal_type, source, n, hits, ties, mean_excess, std_excess, updated_at, rule_rev, eval_method) "
                     "VALUES ('anomaly_up_short','backtest_test',1301,500,0,0.5,2.0,'2026-11-16T03:00:00',?,NULL)", (sig,))   # старый метод
        conn.execute("INSERT INTO signal_stats (signal_type, source, n, hits, ties, mean_excess, std_excess, updated_at, rule_rev, eval_method) "
                     "VALUES ('anomaly_down_buy','backtest_test',224,100,10,0.5,2.0,'2026-11-18T03:00:00',?,?)",
                     (learning.current_rule_rev("anomaly_down_buy"), knowledge.EVAL_METHOD))
        conn.commit()
    conn = sqlite3.connect(db.DB_PATH)
    data = knowledge.export_knowledge(conn)
    conn.close()
    by = {s["signal_id"]: s for s in data["signals"]}
    assert by["anomaly_up_short"]["blocks"] == {}                     # n=1301 старого метода в файл не попал
    assert by["anomaly_down_buy"]["blocks"]["backtest_test"]["n"] == 224


def test_export_from_db_copy_without_eval_method_column_gives_no_stats(tmp_path):
    """Копия боевой базы до выкладки (колонки ещё нет): все строки — старого метода, в файл не идут."""
    import sqlite3
    import knowledge
    path = tmp_path / "copy.db"
    conn = sqlite3.connect(path)
    conn.executescript("""CREATE TABLE signal_stats (signal_type TEXT NOT NULL, source TEXT NOT NULL,
        n INTEGER NOT NULL, hits INTEGER NOT NULL, mean_excess REAL, std_excess REAL, period_from TEXT,
        period_to TEXT, updated_at TEXT NOT NULL, ties INTEGER NOT NULL DEFAULT 0, rule_rev TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (signal_type, source, rule_rev));
        INSERT INTO signal_stats VALUES ('anomaly_up_short','backtest_test',1301,500,0.5,2.0,'a','b','t',0,'');""")
    conn.commit()
    assert all(s["blocks"] == {} for s in knowledge.export_knowledge(conn)["signals"])
    conn.close()


def test_import_marks_rows_with_eval_method(tmp_path):
    import sqlite3
    import knowledge
    import learning
    src = tmp_path / "src.db"
    db.init_db(src)
    sc = sqlite3.connect(src)
    sc.execute("INSERT INTO signal_stats (signal_type, source, n, hits, ties, mean_excess, std_excess, updated_at, rule_rev, eval_method) "
               "VALUES ('stock_dip_buy','backtest_test',80,40,5,0.9,2.0,'2026-11-18T03:00:00',?,?)",
               (learning.current_rule_rev("stock_dip_buy"), knowledge.EVAL_METHOD))
    sc.commit()
    data = knowledge.export_knowledge(sc)
    sc.close()
    dst = sqlite3.connect(tmp_path / "dst.db")
    dst.close()
    db.init_db(tmp_path / "dst.db")
    dc = sqlite3.connect(tmp_path / "dst.db")
    knowledge.import_knowledge(dc, data)
    assert dc.execute("SELECT n, eval_method FROM signal_stats WHERE signal_type='stock_dip_buy'").fetchall() == [(80, knowledge.EVAL_METHOD)]
    dc.close()


def _idea(conn, signal_type, rule_rev=None):
    conn.execute("INSERT INTO sent_ideas (ticker_or_isin, action, reason, source_type, signal_type, rule_rev) "
                 "VALUES ('SBER','КУПИТЬ','x','shadow_hypothesis',?,?)", (signal_type, rule_rev))


def test_old_ideas_get_current_rule_rev_once():
    import learning
    with db.get_conn() as conn:
        conn.execute("DELETE FROM agent_state WHERE key = ?", (db.IDEA_REV_MIGRATION,))
        _idea(conn, "stock_dip_buy")                       # наследие: версии нет
        _idea(conn, "stock_dip_buy", "keepme")             # уже с версией — не трогаем
        _idea(conn, "bond_exchange_flag")                  # не сигнал агента: версии нет и не будет
        _idea(conn, None)
        db._migrate_idea_rule_rev(conn)
        conn.commit()
        revs = [r[0] for r in conn.execute("SELECT rule_rev FROM sent_ideas ORDER BY id")]
    assert revs == [learning.current_rule_rev("stock_dip_buy"), "keepme", None, None]
    # второй запуск ничего не меняет: идея, добавленная позже без версии, не получает «новую текущую»
    with db.get_conn() as conn:
        _idea(conn, "stock_dip_buy")
        db._migrate_idea_rule_rev(conn)
        conn.commit()
        assert conn.execute("SELECT rule_rev FROM sent_ideas ORDER BY id DESC LIMIT 1").fetchone()[0] is None


def test_idea_rule_rev_migration_runs_on_init_of_old_db(tmp_path):
    import sqlite3
    import learning
    path = tmp_path / "pre.db"
    db.init_db(path)
    conn = sqlite3.connect(path)
    conn.execute("DELETE FROM agent_state WHERE key = ?", (db.IDEA_REV_MIGRATION,))
    _idea(conn, "stock_dip_buy")
    conn.commit(); conn.close()
    db._INITIALIZED_PATHS.discard(path)                    # как перезапуск приложения
    db.init_db(path)
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT rule_rev FROM sent_ideas").fetchone()[0] == learning.current_rule_rev("stock_dip_buy")
    conn.close()


def test_outcome_for_matches_summarize_band():
    import learning
    band = learning.NEUTRAL_BAND_PCT
    xs = [band, -band, band + 0.01, -band - 0.01, 0.0]
    assert [learning.outcome_for(x) for x in xs] == ["neutral", "neutral", "win", "loss", "neutral"]
    s = learning.summarize(xs)                             # та же граница: 1 удача, 1 неудача (не ничья), 3 ничьи
    assert s["hits"] == 1 and s["ties"] == 3 and s["n"] == 5
    assert sum(learning.outcome_for(x) == "win" for x in xs) == s["hits"]
    assert sum(learning.outcome_for(x) == "neutral" for x in xs) == s["ties"]


def test_mixed_rating_outage_does_not_clear_guard_or_revoke_ratings(monkeypatch):
    import data_guard

    data_guard.reset_memory()
    old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    _portfolio("RU0", "RU1", "RU2", "GOOD")
    for isin in ("RU0", "RU1", "RU2"):
        db.save_rating(isin, "A", "АКРА A", 5e6)
        with db.get_conn() as conn:
            conn.execute("UPDATE bond_ratings SET updated_at=? WHERE isin=?", (old, isin))
    _fake_site(monkeypatch, {"RU0": ODD, "RU1": ODD, "RU2": "<p>Нет блока</p>", "GOOD": GOOD})
    monkeypatch.setattr(ratings, "get_bond_turnover", lambda _: 5e6)
    assert ratings.refresh() == 1
    assert all(db.get_ratings()[isin]["rating"] == "A" for isin in ("RU0", "RU1", "RU2"))
    assert data_guard.is_bad("corpbonds")
    data_guard.reset_memory()
