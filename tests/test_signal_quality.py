from datetime import date
from types import SimpleNamespace
import pytest

import benefit_book as book
import db
import listing_decisions as listing
import pit_store
import signal_guard


def test_history_with_coupons_exact_fund_and_no_double_count(tmp_path):
    base = tmp_path / "test.db"
    with db.get_conn(base) as conn:
        conn.executemany("INSERT INTO daily_bars (secid, trade_date, close, tr) VALUES ('TEST', ?, ?, ?)",
                         [("2026-10-01", 100, 98), ("2026-10-02", 99, 100), ("2026-10-31", 98, 102)])
    pit_store.log_decision("bond_pick_shown", ts="2026-10-01T10:00:00+00:00",
                           subject_isin="XX", subject_secid="TEST", quantity=1, rule_version="v",
                           details={"run_id": "r", "account_id": "B"}, db_path=base)
    pit_store.outcome_sweep(today=date(2026, 11, 2), db_path=base)
    history = pit_store.pick_history(base)
    picks = [dict(isin="XX", run_id="r", account_id="B", kind="pick", details={"kind": "corp"})]
    fund = [("2026-10-02", 100), ("2026-10-31", 101)]
    g, h, k = book.quality([], picks, history * 2, fund, "2026-11-02")
    assert g["n"] == g["wins"] == 1
    assert g["mean"] == g["median"] == round(1 - 2 * book.BOND_COMMISSION_PCT, 2)
    assert h["pending"] == k["pending"] == 1
    assert book.quality([], picks, history, fund[:1], "2026-11-02")[0]["missing"] == 1
    assert not book.quality([], [dict(picks[0], kind="showcase")], history, fund, "2026-11-02")
    assert not book.quality([], [dict(picks[0], details={"kind":"fx"})], history, fund, "2026-11-02")


def test_ideas_separate_source_version_and_horizon():
    i = dict(source_type="market_idea", signal_type="div_rally", rule_rev="v1", horizon_days=19,
             bench_return_pct=1, direction=1, entry_date="2026-11-02", eval_date="2026-11-11", excess_pct=0)
    rows = [i, dict(i, excess_pct=3), dict(i, excess_pct=-1), dict(i, source_type="shadow_hypothesis"),
            dict(i, rule_rev="v2"), dict(i, horizon_days=10), dict(i, source_type="portfolio_alert")]
    groups = book.quality(rows, [], [], [("2026-11-02", 100), ("2026-11-11", 101)], "2026-11-11")
    assert len(groups) == 4
    g = groups[0]
    assert (g["n"], g["wins"], g["ties"], g["median"], g["mean"]) == (3, 1, 1, 0, 0.67)


def feed(day="03.12.2026"):
    return f"""<rss><channel><item><title>{listing.TITLE}</title><link>https://www.moex.com/n123</link>
    <encoded><![CDATA[<p>1. Исключить с <!-- -->торгового дня 03.12.2026:</p>
    <td>ISIN код</td><td>RU000A10DWP4</td><p>2. Прекратить с торгового дня {day}
    торги в ПАО Московская Биржа ценными бумагами, указанными в пункте 1.</p>]]></encoded>
    </item></channel></rss>""".encode()


def test_only_confirmed_listing_survives_restart(monkeypatch, tmp_path):
    assert not listing.decisions(feed("02.12.2026"))
    assert not listing.decisions(feed().replace("Прекратить".encode(), "Приостановить".encode()))
    monkeypatch.setattr(db, "DB_PATH", tmp_path/"listing.db")
    row = dict(isin="RU000A10DWP4", quantity=4, name="Test", sec_type="bond", currency="RUB")
    db.save_portfolio([row])
    response = SimpleNamespace(content=feed(), raise_for_status=lambda: None)
    monkeypatch.setattr(listing.moex_client._HTTP_CLIENT, "get", lambda *a, **k: response)
    monkeypatch.setattr(listing.moex_client, "_last_listing_day", lambda *a: None)
    assert listing.refresh(date(2026,12,2)) == 0
    assert listing.refresh(date(2026,12,3)) == 0
    assert db.get_portfolio()
    response.content = b"<rss><channel><item/></channel></rss>"
    monkeypatch.setattr(listing.moex_client, "_last_listing_day", lambda *a: "2026-12-02")
    assert listing.refresh(date(2026,12,3)) == 1
    db._listing_by_path.pop(db.DB_PATH)
    db._INITIALIZED_PATHS.discard(db.DB_PATH)
    db.init_db()
    assert not db.trading_ended(row["isin"], date(2026,12,2))
    assert db.trading_ended(row["isin"], date(2026,12,3))
    assert db.get_portfolio(include_delisted=True)[0]["quantity"] == 4
    assert not db.trading_ended(row["isin"], date(2026,12,3), db_path=tmp_path/"other.db")


def test_guard_account_alias_and_urgent(monkeypatch):
    guard = signal_guard.Guard([dict(isin="RU000A10DWP4", secid="BOND")])
    guard.register([dict(isin="RU000A10DWP4", account_id="B")], -1)
    monkeypatch.setattr(signal_guard, "snapshot", lambda: guard)
    item = dict(secid="bond", account_id="B", direction=1)
    urgent = dict(item, source_type="portfolio_alert", direction=-1)
    assert not signal_guard.allow([item])
    assert not signal_guard.allow([dict(ticker="BOND")])
    assert signal_guard.allow([dict(item, account_id="I")])
    assert guard.cards([item, urgent]) == [urgent]
    assert signal_guard.allow([item], -1)
    guard.register([dict(secid="STOCK")], 1)
    assert not signal_guard.allow([dict(secid="STOCK")], -1)
    assert not signal_guard.allow([dict(isin="RU000A10A0H8")])


def test_tax_repurchase_is_not_offered_against_sale():
    import tax_december
    report = {"taxable_base_rub": 5000, "tax_accrued_rub": 650, "tax_paid_rub": 0}
    row = dict(name="Выпуск", secid="BOND", isin="XX", account_id="B", sec_type="bond", quantity=20,
               pct=-30, value_rub=12000, loss_rub=5000)
    guard = signal_guard.Guard([row])
    assert tax_december.build_action_plan(report, [row])["items"][0]["action"] == "wash"
    guard.register([dict(secid="BOND", account_id="B")], -1)
    assert not tax_december.build_action_plan(report, [row], buy_blocked=guard.blocked)["items"]


def test_pending_on_holiday_and_blank_revisions():
    history = [dict(day="2026-09-01", isin="X", account="B", run="r", rev=v, returns={}) for v in ("", None)]
    picks = [dict(isin="X", run_id="r", account_id="B", kind="pick", details={"kind": "corp"})]
    g, *_ = book.quality([], picks, history, [], "2026-10-02")
    assert g["pending"] == 1 and not g["missing"]
    g, *_ = book.quality([], picks, history, [], "2026-10-10")
    assert not g["pending"] and g["missing"] == 1


def test_conflicting_card_not_reissued_as_late(monkeypatch, tmp_path):
    import app
    monkeypatch.setattr(db, "DB_PATH", tmp_path/"signals.db")
    monkeypatch.setattr(app.learning, "quiet_visible_cards", lambda: None)
    card = dict(id=5, secid="X", direction=1, source_type="market_idea", signal_type="div_rally",
                created_at="2025-01-03T00:00:00Z")
    monkeypatch.setattr(db, "get_unsent_telegram_ideas", lambda: [card])
    marked = []
    monkeypatch.setattr(db, "mark_ideas_site_only", marked.extend)
    monkeypatch.setattr(app, "send_telegram_text", lambda *a, **k: pytest.fail("late delivery"))
    guard = signal_guard.Guard([])
    guard.register([dict(secid="X")], -1)
    monkeypatch.setattr(signal_guard, "snapshot", lambda: guard)
    assert app._send_unsent_to_telegram_locked()
    assert marked == [5]
    monkeypatch.setattr(signal_guard, "snapshot", lambda: 1/0)
    assert not app._send_unsent_to_telegram_locked()


def test_daily_queue_observes_account_and_side(monkeypatch, tmp_path):
    import tg_notifier as tg
    monkeypatch.setattr(db, "DB_PATH", tmp_path/"queue.db")
    monkeypatch.setattr(tg, "DAILY_DIGEST_ENABLED", True)
    sent = []
    monkeypatch.setattr(tg, "send_telegram_text", lambda text: sent.append(text) or True)
    guard = signal_guard.Guard([])
    guard.register([dict(secid="X", account_id="B")], -1)
    monkeypatch.setattr(signal_guard, "snapshot", lambda: guard)
    tg.queue_text("blocked", secid="X", account_id="B", side=1)
    tg.queue_text("allowed", secid="X", account_id="I", side=1)
    tg.queue_text("exit", secid="X", account_id="B", side=-1)
    assert tg.send_daily([])[0]
    assert "allowed" in sent[0] and "exit" in sent[0] and "blocked" not in sent[0]


def test_listing_correction_and_technical_board(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path/"date.db")
    row = dict(isin="RU000A10DWP4", quantity=1, name="Test", sec_type="bond", currency="RUB")
    db.save_portfolio([row])
    response = SimpleNamespace(content=feed(), raise_for_status=lambda: None)
    monkeypatch.setattr(listing.moex_client._HTTP_CLIENT, "get", lambda *a, **k: response)
    monkeypatch.setattr(listing.moex_client, "_last_listing_day", lambda *a: "2026-12-04")
    assert listing.refresh(date(2026,12,5)) == 1
    assert not db.trading_ended(row["isin"], date(2026,12,4))
    assert db.trading_ended(row["isin"], date(2026,12,5))
    response.content = feed().replace(b"n123", b"n125").replace(b"03.12", b"20.12")
    assert listing.refresh(date(2026,12,6)) == 0
    assert not db.trading_ended(row["isin"], date(2026,12,6))


def test_ticker_requires_matching_isin_and_all_boards_closed(monkeypatch):
    import moex_client
    data = {"boards": {"columns": ["secid", "is_primary", "is_traded", "listed_till"],
                       "data": [["TST", 1, 0, "2026-12-03"], ["TST", 0, 0, "2026-12-04"]]},
            "description": {"columns": ["name", "value"], "data": [["ISIN", "XX"], ["SECID", "TST"]]}}
    monkeypatch.setattr(moex_client, "_get_json", lambda *a, **kw: data)
    check = moex_client._last_listing_day
    assert check("OTHER", date(2026,12,5), secid="TST") is None
    assert check("XX", date(2026,12,5), secid="TST") == "2026-12-04"
    data["boards"]["data"][1][2] = 1
    assert check("XX", date(2026,12,5), secid="TST") is None


def test_one_listing_failure_still_confirms_the_rest(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import pytest
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "listing.db")
    rows = [dict(isin=isin, quantity=1, name="Test", sec_type="bond", currency="RUB")
            for isin in ("RU000A0ZZZZ1", "RU000A0ZZZZ2")]
    db.save_portfolio(rows)
    db.set_state(db.LISTING_KEY, {"pending": {
        isin: {"from": "2026-12-01", "url": f"https://www.moex.com/n{i}"}
        for i, isin in enumerate(("RU000A0ZZZZ1", "RU000A0ZZZZ2"), start=1)
    }, "confirmed": {}})
    response = SimpleNamespace(
        content="<rss><channel><item><title>Другое</title><link>https://www.moex.com/n9</link></item></channel></rss>".encode(),
        raise_for_status=lambda: None,
    )
    monkeypatch.setattr(listing.moex_client._HTTP_CLIENT, "get", lambda *a, **k: response)

    def last(isin, today, secid=None):
        if isin == "RU000A0ZZZZ1":
            raise RuntimeError("битый режим")
        return "2026-12-02"

    monkeypatch.setattr(listing.moex_client, "_last_listing_day", last)
    with pytest.raises(RuntimeError, match="RU000A0ZZZZ1"):
        listing.refresh(date(2026, 12, 5))
    state = db.get_state(db.LISTING_KEY)
    assert "RU000A0ZZZZ2" in state["confirmed"]
    assert "RU000A0ZZZZ1" in state["pending"]
    assert "RU000A0ZZZZ1" not in state["confirmed"]


def test_real_last_listing_day_propagates_iss_error_in_refresh(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import pytest
    import moex_client
    import listing_decisions as listing

    rows = [dict(isin=isin, quantity=1, name="Test", sec_type="bond", currency="RUB")
            for isin in ("RU000A0ZZZZ1", "RU000A0ZZZZ2")]
    db.save_portfolio(rows)
    db.set_state(db.LISTING_KEY, {"pending": {
        isin: {"from": "2026-12-01", "url": f"https://www.moex.com/n{i}"}
        for i, isin in enumerate(("RU000A0ZZZZ1", "RU000A0ZZZZ2"), start=1)
    }, "confirmed": {}})
    response = SimpleNamespace(
        content="<rss><channel><item><title>Другое</title><link>https://www.moex.com/n9</link></item></channel></rss>".encode(),
        raise_for_status=lambda: None,
    )
    monkeypatch.setattr(listing.moex_client._HTTP_CLIENT, "get", lambda *a, **k: response)

    def fake_get_json(url, **kw):
        if "RU000A0ZZZZ1" in url:
            raise moex_client.MoexError("net")
        return {"boards": {"columns": ["secid", "market", "is_primary", "is_traded", "listed_till"],
                           "data": [["RU000A0ZZZZ2", "bonds", 1, 0, "2026-12-02"]]}}

    monkeypatch.setattr(moex_client, "_get_json", fake_get_json)
    with pytest.raises(RuntimeError, match="RU000A0ZZZZ1"):
        listing.refresh(date(2026, 12, 5))
    state = db.get_state(db.LISTING_KEY)
    assert "RU000A0ZZZZ2" in state["confirmed"]
    assert "RU000A0ZZZZ1" in state["pending"]
    assert "RU000A0ZZZZ1" not in state["confirmed"]


def _mismatch(isin, exclude="20.12.2026", stop="21.12.2026"):
    return f"""<item><title>{listing.TITLE}</title><link>https://www.moex.com/n200</link>
    <encoded><![CDATA[<p>1. Исключить с торгового дня {exclude}: ISIN код {isin}</p>
    <p>2. Прекратить с торгового дня {stop} торги в ПАО Московская Биржа ценными бумагами, указанными в пункте 1.</p>]]></encoded>
    </item>""".encode()


def test_date_mismatch_is_one_shot_for_portfolio_only(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import pytest
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "listing.db")
    own = "RU000A0ZZZZ1"
    db.save_portfolio([dict(isin=own, quantity=1, name="Test", sec_type="bond", currency="RUB")])
    foreign = b"<rss><channel>" + _mismatch("RU000A0ZZZZ9") + b"</channel></rss>"
    response = SimpleNamespace(content=foreign, raise_for_status=lambda: None)
    monkeypatch.setattr(listing.moex_client._HTTP_CLIENT, "get", lambda *a, **k: response)
    monkeypatch.setattr(listing.moex_client, "_last_listing_day", lambda *a, **k: None)
    assert listing.decisions(foreign) == {}
    assert listing.refresh(date(2026, 12, 22)) == 0

    response.content = b"<rss><channel>" + _mismatch(own) + b"</channel></rss>"
    with pytest.raises(ValueError, match="RU000A0ZZZZ1"):
        listing.refresh(date(2026, 12, 22))
    state = db.get_state(db.LISTING_KEY)
    assert own not in state.get("pending", {}) and own not in state.get("confirmed", {})
    assert listing.refresh(date(2026, 12, 23)) == 0
