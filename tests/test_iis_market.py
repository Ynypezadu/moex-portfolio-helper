"""Регрессии двухсчётного подбора ИИС-3, паузы без двусторонних заявок и показа на странице.
Только синтетическая доска и временный SQLite — без сети, .env и реальных уведомлений."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import re

from fastapi.testclient import TestClient
import pytest

import bond_picker as bp
import bond_swap
import db
import signal_guard
from test_bond_picker import GOOD_CARD, ctx, market, ofz_row, uni

FRIDAY = date(2026, 12, 18)
SUNDAY = date(2026, 12, 20)
MONDAY = date(2026, 12, 21)
KINDS = ("pick", "showcase", "none")


class Scenario:
    day = FRIDAY
    coupon = 0

    def now(self) -> datetime:
        return datetime(self.day.year, self.day.month, self.day.day, 12, tzinfo=timezone.utc)

    def report(self, *, cash: float = 0, day: date = FRIDAY - timedelta(days=3), account_id: str = "iis",
               account_type: str = "iis3") -> None:
        acc = {
            "account_id": account_id, "account_type": account_type,
            "cash_rub": cash, "cash_rub_only": cash, "report_date": day.isoformat(),
        }
        if account_type == "iis3":
            acc["opened_at"] = "2026-01-15"
        db.upsert_account(acc)

    def recalc(self, manual: bool = False, prepared: dict | None = None) -> dict:
        db.set_state(bp.STATE_UNIVERSE, {"date": self.day.isoformat(), "ratings_coverage": 1.0})
        return bp.run(now=self.now(), ignore_trading_hours=manual, send_tg=False, prepared=prepared)

    def picks(self) -> list[dict]:
        return db.get_bond_picks(kinds=KINDS)

    def items(self, account_id: str = "iis") -> list[dict]:
        return [r for r in (bp.site_view(self.now()) or {}).get("items", []) if r["account_id"] == account_id]

    def empty_books(self, status: str = "N", retain_prices: bool = False) -> None:
        for row in self.rows:
            row["TRADINGSTATUS"] = status
            if not retain_prices:
                row.update(BID=None, OFFER=None, OFFERDEPTHT=None)

    def render(self, monkeypatch, html: bool = False):
        import app

        merged_view = bond_swap.merged_view
        swap_view = bond_swap.site_view
        with monkeypatch.context() as patch:
            patch.setattr(bond_swap, "merged_view", lambda now=None, **kw: merged_view(now or self.now(), **kw))
            patch.setattr(bond_swap, "site_view", lambda now=None, **kw: swap_view(now or self.now(), **kw))
            patch.setattr(app, "_site_position_value", _value)
            if html:
                patch.setattr(app, "auth_dependency", lambda request: None)
                response = TestClient(app.app).get("/")
                assert response.status_code == 200
                return response.text
            patch.setattr(app.templates, "TemplateResponse", lambda request, name, data: data)
            return app._render_index(None)


def _value(position: dict, **kwargs) -> float:
    return float(position.get("value_rub") or 0)


def _iis_section(html: str) -> str:
    return html.split('data-acc-group="iis3"', 1)[1].split("</section>", 1)[0]


@pytest.fixture
def market_env(monkeypatch):
    import dotenv
    import moex_client
    import tg_notifier

    def forbidden(*args, **kwargs):
        pytest.fail("Запрещён выход в сеть, разведку или Telegram")

    monkeypatch.setattr(dotenv, "load_dotenv", lambda *args, **kwargs: False)
    real_read_bytes = Path.read_bytes
    monkeypatch.setattr(
        Path, "read_bytes",
        lambda path: b"<svg/>" if path.name == "favicon.svg" and not path.exists() else real_read_bytes(path),
    )
    monkeypatch.setattr(tg_notifier, "send_telegram_text", forbidden)
    monkeypatch.setattr(tg_notifier, "queue_text", forbidden)

    s = Scenario()
    monkeypatch.setattr(db, "_now", lambda: s.now().isoformat())
    s.report(cash=0, day=FRIDAY, account_id="bs", account_type="broker")
    s.report()
    db.save_portfolio([
        {"isin": "RU000LQDT", "secid": "LQDT", "name": "LQDT", "sec_type": "stock",
         "quantity": 100, "currency": "RUB", "value_rub": 85_000},
        {"isin": "SU26243", "secid": "SU26243", "name": "ОФЗ 26243", "sec_type": "bond",
         "quantity": 350, "currency": "RUB", "duration_days": 2_000, "value_rub": 350_000},
    ], account_id="bs")
    db.save_portfolio([
        {"isin": "RU000HELD", "secid": "HELD1", "name": "Корп ИИС", "sec_type": "bond",
         "quantity": 400, "currency": "RUB", "duration_days": 200, "value_rub": 400_000},
    ], account_id="iis")
    db.set_state("market_regime", {"regime": "bear", "date": FRIDAY.isoformat(), "close": 2350, "sma50": 2450, "diff_pct": -4.08})
    db.set_state("key_rate_cbr", {"rate": 14.0, "at": s.now().isoformat()})
    db.set_state(bp.STATE_UNIVERSE, {"date": FRIDAY.isoformat(), "ratings_coverage": 1.0})

    rows, universe = market(6, base_gs=340)
    for row in rows:
        row.update(OFFER=95.0, BID=94.8, LAST=95.0, PREVPRICE=95.0, Y_PRICE=95.0)
    ofz = ofz_row(
        "SU26248", Y_DURATION=900, Y_EFFECTIVEYIELD=16.5, OFFER=75.0,
        BID=74.9, Y_PRICE=75.0, MATDATE="2030-04-10",
    )
    rows.append(ofz)
    universe.append(uni(ofz, None))
    s.rows, s.universe = rows, universe
    for row in rows:
        db.save_bond_card(row["SECID"], row["ISIN"], {**GOOD_CARD, "EMITTER_ID": row["SECID"]})

    monkeypatch.setattr(db, "get_bond_universe", lambda: s.universe)
    monkeypatch.setattr(bp, "MIN_BOARD_ROWS", {"TQCB": 1, "TQOB": 1})
    monkeypatch.setattr(bp, "enabled", lambda: True)
    monkeypatch.setattr(bond_swap, "enabled", lambda: True)
    monkeypatch.setattr(bp, "is_trading_day", lambda day: day.weekday() < 5)
    monkeypatch.setattr(bp, "today_msk", lambda now=None: now.date() if now else s.day)
    monkeypatch.setattr(bp, "portfolio_emitters_unknown", lambda *args, **kwargs: [])
    monkeypatch.setattr(bp, "fund_rate", lambda: 13.0)
    monkeypatch.setattr(bp, "default_scout", lambda *args, **kwargs: {"red": False})
    monkeypatch.setattr("pit_store.log_decision", lambda *args, **kwargs: None)
    monkeypatch.setattr("pit_store.snapshot_quotes", lambda *args, **kwargs: None)
    monkeypatch.setattr(moex_client, "fetch_board", lambda board: [r for r in s.rows if r["BOARDID"] == board])
    monkeypatch.setattr(moex_client, "get_index_change", lambda *args, **kwargs: 0.0)
    monkeypatch.setattr(moex_client, "get_key_rate", lambda *args, **kwargs: 14.0)
    monkeypatch.setattr(moex_client, "position_value", _value)
    monkeypatch.setattr(moex_client, "calculate_cashflows", lambda *args, **kwargs: {"flows": [
        {"account_id": "iis", "isin": "RU000HELD", "pay_date": (FRIDAY - timedelta(days=1)).isoformat(),
         "coupon_rub": s.coupon, "currency": "RUB"},
    ]})
    monkeypatch.setattr(bond_swap, "default_liquidity", lambda day: lambda *_: 5_000_000)
    return s


def _seed_showcase(s: Scenario) -> dict:
    s.coupon = 836
    s.recalc()
    only, = s.items()
    assert only["kind"] == "showcase"
    return only


def _seed_legacy_none(s: Scenario) -> dict:
    old = _seed_showcase(s)
    db.set_bond_pick_detail(old["id"], "coupon_target", None)
    s.day = SUNDAY
    db.save_bond_picks([{
        "run_id": "legacy-none", "kind": "none", "account_id": "bs",
        "text": "Подходящих облигаций сейчас нет — деньги можно держать в фонде денежного рынка.",
    }])
    return old


def test_scheduled_sunday_preserves_orientation(market_env):
    old = _seed_showcase(market_env)
    market_env.day = SUNDAY
    market_env.empty_books()
    assert market_env.recalc()["status"] == "not_trading_day"
    assert market_env.items() == [old]


@pytest.mark.parametrize("status, retain_prices", [("N", False), ("T", False), ("N", True)])
def test_manual_sunday_without_live_books_preserves_history_and_renders_reason(market_env, monkeypatch, status, retain_prices):
    from app import _bond_swap_after_upload

    old = _seed_showcase(market_env)
    history = market_env.picks()
    market_env.day = SUNDAY
    market_env.empty_books(status, retain_prices)
    assert _bond_swap_after_upload() == "not_trading_now"
    assert market_env.picks() == history
    assert market_env.items() == []

    visible = market_env.render(monkeypatch)
    assert bp.DUAL_MARKET_WAIT_TEXT == visible["bond_pick"]["note"]
    iis_grp, = [g for g in visible["buy_groups"] if g["account_id"] == "iis"]
    assert iis_grp["previous_coupon_orientation"] == {
        "account_id": "iis", "isin": old["isin"], "secid": old["secid"],
        "date_label": "18.12", "name": old["name"],
    }

    html = market_env.render(monkeypatch, html=True)
    account_plan = html.split('<div id="account-plan">', 1)[1].split('<div class="accounts-grid">', 1)[0]
    assert f'<p class="section-sub">{bp.DUAL_MARKET_WAIT_TEXT}</p>' in account_plan
    iis_html = _iis_section(html)
    assert f"Прошлый ориентир от 18.12 · {old['name']}." in iis_html
    assert html.count(old["name"]) == 1
    assert 'data-action-row="bond-' not in iis_html
    assert "до потолка" not in iis_html and "не дороже" not in iis_html


def test_empty_history_market_wait_still_renders_reason_on_page(market_env, monkeypatch):
    market_env.day = SUNDAY
    market_env.empty_books()
    assert market_env.recalc(manual=True)["status"] == "not_trading_now"
    html = market_env.render(monkeypatch, html=True)
    assert bp.DUAL_MARKET_WAIT_TEXT in html
    assert "Прошлый ориентир от" not in html


def test_short_board_differs_from_full_board_without_quotes(market_env):
    old = _seed_showcase(market_env)
    market_env.day = SUNDAY
    market_env.rows[:] = [r for r in market_env.rows if r["BOARDID"] != "TQCB"]
    assert bp.prepare(market_env.day, db.get_portfolio(), {}, _value, ignore_trading_hours=True)["status"] == "board_incomplete"
    market_env.recalc(manual=True)
    assert market_env.items() == [old]


def test_fresh_trading_session_checked_none_blocks_historical_orientation(market_env):
    _seed_showcase(market_env)
    market_env.day = MONDAY
    for row in market_env.rows:
        row["COUPONPERCENT"] = 0
    result = market_env.recalc()
    assert market_env.picks()[-1]["kind"] == "none"
    assert market_env.picks()[-1]["details"].get("market_checked") is True
    assert not market_env.items()
    assert all(r["rule"] == "2" for r in result["select"]["rejected"])
    assert bp.site_view(market_env.now())["none"]

    market_env.empty_books()
    market_env.recalc(manual=True)
    assert not market_env.items()
    assert not bp.site_view(market_env.now()).get("previous_coupon_orientation")


def test_new_report_supersedes_historical_orientation(market_env, monkeypatch):
    old = _seed_showcase(market_env)
    market_env.day = SUNDAY
    market_env.report(cash=0, day=SUNDAY)
    market_env.empty_books()
    market_env.recalc(manual=True)
    assert not market_env.items()
    assert old["name"] not in market_env.render(monkeypatch, html=True)


def test_fresh_session_clears_market_wait_and_status_does_not_hang_forever(market_env, monkeypatch):
    old = _seed_showcase(market_env)
    good_rows = [dict(r) for r in market_env.rows]
    market_env.day = SUNDAY
    market_env.empty_books()
    market_env.recalc(manual=True)
    assert bp.site_view(market_env.now())["text"] == bp.DUAL_MARKET_WAIT_TEXT

    # Через REPEAT_DAYS + 1 дней пауза истекает сама и не висит навсегда.
    market_env.day = SUNDAY + timedelta(days=bp.REPEAT_DAYS + 1)
    assert bp.site_view(market_env.now()) is None
    assert bp.DUAL_MARKET_WAIT_TEXT not in market_env.render(monkeypatch, html=True)

    # Старый строковый формат состояния тоже истекает по сроку.
    db.set_state(bp.STATE_DUAL_MARKET_WAIT, SUNDAY.isoformat())
    assert bp.site_view(market_env.now()) is None

    # Новая торговая сессия сбрасывает паузу сразу и заменяет диагностику.
    market_env.day = MONDAY
    db.set_state(bp.STATE_DUAL_MARKET_WAIT, SUNDAY.isoformat())
    market_env.rows[:] = good_rows
    market_env.recalc()
    assert db.get_state(bp.STATE_DUAL_MARKET_WAIT) is None
    assert market_env.items()[0]["run_id"] != old["run_id"]
    assert not market_env.render(monkeypatch)["bond_pick"]["note"]


def test_newer_bond_picks_supersedes_stale_market_wait(market_env):
    market_env.day = SUNDAY
    db.set_state(bp.STATE_DUAL_MARKET_WAIT, {"date": SUNDAY.isoformat(), "at": "2026-12-20T09:00:00+00:00"})
    market_env.day = MONDAY
    old = _seed_showcase(market_env)
    # Даже если флаг не был очищен внешним кодом, более свежий подбор перекрывает паузу.
    db.set_state(bp.STATE_DUAL_MARKET_WAIT, {"date": SUNDAY.isoformat(), "at": "2026-12-20T09:00:00+00:00"})
    view = bp.site_view(market_env.now())
    assert market_env.items() == [old]
    assert view["text"] != bp.DUAL_MARKET_WAIT_TEXT


@pytest.mark.parametrize("coupon, offer, kind", [
    (836, 95, "showcase"), (836, 80, "pick"), (2500, 95, "pick"),
])
def test_iis_affordability_is_actual_lot_cost(market_env, monkeypatch, coupon, offer, kind):
    for row in market_env.rows:
        if row["BOARDID"] == "TQCB":
            row.update(OFFER=offer, BID=offer - 0.2, LAST=offer, PREVPRICE=offer, Y_PRICE=offer)
    market_env.coupon = coupon
    out = market_env.recalc()
    item, = market_env.items()
    goal = item["details"]["coupon_target"]
    assert item["kind"] == kind
    assert goal["quantity"] > 0
    assert goal["cost_rub"] <= goal["gap_rub"]
    if kind == "showcase":
        assert item["details"]["lot_rub"] > coupon
        assert not out["final"]["picks"]
    else:
        assert item["cost_rub"] <= coupon
        assert item["quantity"] < goal["quantity"]
    market_env.report(cash=coupon, day=FRIDAY)
    page = market_env.render(monkeypatch)
    iis, = [g for g in page["buy_groups"] if g["account_id"] == "iis"]
    assert [r["kind"] for r in iis["bond_rows"]] == [kind]


def test_closed_buckets_are_watch_only(monkeypatch):
    monkeypatch.setattr(bp, "fund_rate", lambda: 12.0)
    candidate = {
        "secid": "WATCH", "isin": "WATCH", "kind": "corp", "offer": 95.0, "accrued": 9.0,
        "offer_qty": 3, "shown_yield": 20.0, "duration_days": 365, "group": "e:WATCH",
        "room_rub": 2500.0, "premium": 2.0,
    }
    selected = bp._assemble_showcase(
        {"ranked": [candidate], "ofz": [], "fx": []},
        ctx(bucket_gaps={"corp": 0.0, "short": 0.0}, _fund_rate=12.0),
        None, account_type="iis3", max_picks=1,
    )
    only, = selected["picks"]
    assert only["coupon_target"] == {"bucket": "corp", "gap_rub": 0.0, "quantity": 0, "cost_rub": 0, "known": True}


def test_sale_and_rotation_hide_orientation_without_rewriting_run(market_env):
    old = _seed_showcase(market_env)
    guard = signal_guard.Guard([])
    guard.register([{"secid": old["secid"], "account_id": "bs"}], -1)
    assert old["id"] in [r["id"] for r in bond_swap.merged_view(market_env.now(), blocked=guard.blocked)["rows"]]
    guard.register([{"secid": old["secid"], "account_id": "iis"}], -1)
    assert all(r["id"] != old["id"] for r in (bond_swap.merged_view(market_env.now(), blocked=guard.blocked) or {}).get("rows", []))
    assert market_env.items() == [old]

    rotation = bond_swap.merged_view(market_env.now(), swap_view={"rotation": {"found": True}})
    assert not rotation["rows"]
    assert "Сначала проверьте предложенные замены" in rotation["note"]
    assert market_env.items() == [old]


def test_legacy_none_renders_orientation_inside_iis_without_quotes(market_env, monkeypatch):
    old = _seed_legacy_none(market_env)
    html = market_env.render(monkeypatch, html=True)
    iis = _iis_section(html)
    assert "Подходящих облигаций сейчас нет" in html
    assert "двусторонних" not in html
    assert f"Прошлый ориентир от 18.12 · {old['name']}." in iis
    assert html.count(old["name"]) == 1
    assert 'data-action-row="bond-' not in iis
    assert "до потолка" not in iis and "не дороже" not in iis


@pytest.mark.parametrize("reason", ["mute", "archive", "sale", "rotation", "same_report_reload", "age"])
def test_historical_orientation_respects_current_protection(market_env, monkeypatch, reason):
    old = _seed_legacy_none(market_env)
    if reason == "mute":
        db.mute_bond(old["isin"], "2027-01-01", account_id="iis")
    elif reason == "archive":
        monkeypatch.setitem(db._TRADING_ENDED, old["isin"], SUNDAY)
    elif reason == "sale":
        db.set_state(bond_swap.STATE_PROTECTION, {"date": SUNDAY.isoformat(), "sales": [
            {"isin": old["isin"], "observed_on": SUNDAY.isoformat()},
        ]})
    elif reason == "rotation":
        monkeypatch.setattr(bond_swap, "site_view", lambda *args, **kwargs: {"rotation": {"found": True}})
    elif reason == "same_report_reload":
        db.save_portfolio(db.get_portfolio(account_id="iis"), account_id="iis")
    else:
        market_env.day = MONDAY + timedelta(days=1)
    html = market_env.render(monkeypatch, html=True)
    assert "Прошлый ориентир от" not in html


def test_individual_inactive_quote_never_replaces_live_orientation(market_env):
    old = _seed_showcase(market_env)
    candidate = next(r for r in market_env.rows if r["SECID"] == old["secid"])
    candidate["TRADINGSTATUS"] = "N"
    market_env.day = SUNDAY
    market_env.recalc(manual=True)
    only, = market_env.items()
    assert only["secid"] != old["secid"]


def test_normal_trading_and_swap_pipeline_intact(market_env):
    # Обычный торговый день: БС и ИИС с бюджетами, замены и подбор работают без ложной паузы.
    market_env.report(cash=30_000, day=FRIDAY, account_id="bs", account_type="broker")
    market_env.report(cash=5_000, day=FRIDAY, account_id="iis", account_type="iis3")
    swaps = bond_swap.run(now=market_env.now(), defer_publish=True, scout=False)
    assert swaps["status"] == "ok"
    bond_swap.publish(swaps, queue_week=False)
    res = market_env.recalc(prepared=swaps["prepared"])
    assert res["status"] == "ok"
    assert db.get_state(bp.STATE_DUAL_MARKET_WAIT) is None
    assert any(r["kind"] == "pick" for r in market_env.items("bs"))
    assert any(r["kind"] == "pick" for r in market_env.items("iis"))

    # В будний день без двусторонних заявок связка bond_swap(defer_publish) + bond_picker
    # не перетирает ни замены, ни подбор и фиксирует паузу.
    prev_picks = market_env.picks()
    prev_swap_view = db.get_state(bond_swap.STATE_VIEW)
    market_env.day = MONDAY
    db.set_state(bp.STATE_UNIVERSE, {"date": MONDAY.isoformat(), "ratings_coverage": 1.0})
    market_env.empty_books(status="T", retain_prices=False)
    swaps_closed = bond_swap.run(now=market_env.now(), defer_publish=True, scout=False)
    assert swaps_closed["status"] == "not_trading_now"
    res_closed = market_env.recalc(prepared=swaps_closed["prepared"])
    assert res_closed["status"] == "not_trading_now"
    bond_swap.publish(swaps_closed, queue_week=False)
    assert market_env.picks() == prev_picks
    assert db.get_state(bond_swap.STATE_VIEW) == prev_swap_view
    assert bp.site_view(market_env.now())["text"] == bp.DUAL_MARKET_WAIT_TEXT
    assert re.search(r"двусторонн", bp.site_view(market_env.now())["text"])
