"""Один блок сайта «Куда вложить свободные деньги»: подбор + «Лучшие облигации» (слито 18.11)."""
from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

import bond_picker as bp
import bond_swap as bs
import db

NOW = datetime(2026, 11, 18, 13, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "mb.db")
    db.init_db()


def _row(kind, run, isin, cost, em="1", name=None):
    return {"run_id": run, "kind": kind, "isin": isin, "secid": isin, "name": name or isin, "emitter_id": em, "quantity": 10,
            "price_limit": 95.0, "cost_rub": cost, "yield_pct": 17.0, "text": "t", "free_rub": 30000.0, "details": {}}


def _save(picks, showcase):
    rows = [_row("pick", "p1", *a) for a in picks] + [
        {**_row("showcase", "p1", *a), "details": {"showcase": True, "ceiling_rub": a[1]}}
        for a in showcase
    ]
    if rows:
        db.save_bond_picks(rows)


def test_duplicate_isin_shown_once_with_ceiling():
    # Единый подбор: pick и showcase в одном прогоне; дубль ISIN показывается один раз; week из bond_swap игнорируется
    _save([("A", 9000.0, "1"), ("B", 9000.0, "2")], [("A", 18000.0, "1"), ("C", 11000.0, "3")])
    db.save_bond_picks([_row("week", "w1", "W_OLD", 15000.0, "9")])
    db.set_state(bs.STATE_VIEW, {"date": "2026-11-18", "run_id": "w1", "content": ""})
    v = bs.merged_view(NOW)
    assert [r["isin"] for r in v["rows"]] == ["A", "B", "C"]
    a, b, c = v["rows"]
    assert not a.get("only_ceiling") and a["kind"] == "pick"
    assert "ceiling_rub" not in b
    assert c["only_ceiling"] and c["is_showcase"] and c["ceiling_rub"] == 11000.0 and c["kind"] == "showcase"
    assert v["free_rub"] == 30000.0


def test_only_best_without_pick():
    _save([], [("C", 11000.0, "3")])
    v = bs.merged_view(NOW)
    assert [r["isin"] for r in v["rows"]] == ["C"] and v["rows"][0]["only_ceiling"] and v["rows"][0]["is_showcase"]


def test_only_pick_without_best():
    db.save_bond_picks([_row("pick", "p1", "A", 9000.0)])
    v = bs.merged_view(NOW)
    assert [r["isin"] for r in v["rows"]] == ["A"] and "ceiling_rub" not in v["rows"][0]


def test_nothing_gives_none():
    assert bs.merged_view(NOW) is None


def test_sharp_drop_hides_both_parts():
    _save([("A", 9000.0, "1"), ("B", 9000.0, "2")], [("C", 11000.0, "3"), ("D", 5000.0, "4")])
    fell = date(2026, 11, 18)
    bp.add_drop_blocks([{"secid": "A", "isin": "A", "emitter_id": "1", "name": "A", "kind": "day", "pct": -7.0,
                         "from": fell.isoformat(), "until": bp.drop_block_until(fell).isoformat()},
                        {"secid": "C", "isin": "C", "emitter_id": "3", "name": "C", "kind": "day", "pct": -7.0,
                         "from": fell.isoformat(), "until": bp.drop_block_until(fell).isoformat()}], fell)
    v = bs.merged_view(NOW)
    assert [r["isin"] for r in v["rows"]] == ["B", "D"]


def test_mute_hides_in_both_parts():
    _save([("A", 9000.0, "1")], [("C", 11000.0, "3")])
    pick_id = next(p["id"] for p in db.get_bond_picks() if p["kind"] == "pick")
    db.set_bond_pick_status(pick_id, "muted", expect=("shown",))
    db.mute_bond("A", "2026-12-18")
    assert [r["isin"] for r in bs.merged_view(NOW)["rows"]] == ["C"]


def test_mute_by_isin_hides_pick_row_too():
    _save([("A", 9000.0, "1"), ("B", 9000.0, "2")], [])
    db.mute_bond("A", "2026-12-18")                      # отказ дан через другую (старую) строку
    assert [r["isin"] for r in bs.merged_view(NOW)["rows"]] == ["B"]


# --- 19.11: новый отчёт показал мало денег — старый список не предложение ---

def _pick_with_report(report):
    db.save_bond_picks([_row("pick", "p1", "A", 9000.0, "1"), _row("pick", "p1", "B", 9000.0, "2")])
    ids = [p["id"] for p in db.get_bond_picks()]
    db.set_bond_pick_status(ids[1], "bought", 9, 95.0)
    db.set_state(bp.STATE_LAST, {"date": "2026-11-18", "report_date": report, "payments": []})


def test_low_money_newer_report_hides_shown_rows():
    _pick_with_report("2026-11-17")
    # Справочные showcase-строки в том же прогоне сохраняются даже при low_note
    db.save_bond_picks([{**_row("showcase", "p1", "C", 11000.0, "3"), "details": {"showcase": True, "ceiling_rub": 11000.0}}])
    db.set_state(bp.STATE_LOW, {"date": "2026-11-19", "free_rub": 1454.0, "report_date": "2026-11-18", "why": "x"})
    v = bs.merged_view(NOW)
    assert v["free_rub"] == 1454.0
    assert v["note"] == "По отчёту от 18.11 свободно около 1 454 ₽ — меньше 5 000 ₽, новых покупок не предлагаю."
    picks = [r for r in v["rows"] if r["kind"] == "pick"]
    assert all(r["status"] != "shown" for r in picks)       # показанная A скрыта
    assert [r["isin"] for r in picks] == []                  # купленная B в merged_view не показывается (только shown/cancelled)
    assert [r["isin"] for r in v["rows"] if r["kind"] == "showcase"] == ["C"]  # справочные showcase живут
    view = bp.site_view(NOW)
    assert any(r["isin"] == "B" and r["status"] == "bought" for r in view["items"])
    assert view["free_rub"] == 1454.0


def test_low_money_same_report_changes_nothing():
    _pick_with_report("2026-11-18")
    before = bp.site_view(NOW)
    db.set_state(bp.STATE_LOW, {"date": "2026-11-19", "free_rub": 1454.0, "report_date": "2026-11-18", "why": "x"})
    after = bp.site_view(NOW)
    assert after == {**before, "low_note": None} and after["free_rub"] == 30000.0
    assert [r["isin"] for r in after["items"] if r["status"] == "shown"] == ["A"]


def _run_setup(monkeypatch, cash):
    import tg_notifier
    monkeypatch.setattr(bp, "enabled", lambda: True)
    monkeypatch.setattr(bp, "money_inputs", lambda *a: {"flows": [], "purchases_rub": 0, "shorts_value_rub": 0, "excluded": set()})
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda t, **kw: True)
    pick = {"secid": "X1", "isin": "X1", "name": "Икс", "quantity": 5, "price_limit": 100.0, "cost_rub": 5000.0,
            "shown_yield": 15.0, "yield_pct": 15.0, "kind": "pick"}
    monkeypatch.setattr(bp, "prepare", lambda *a, **k: {"status": "ok", "ctx": {}, "sel": {}, "universe": {}})
    monkeypatch.setattr(bp, "assemble", lambda *a, **k: {"picks": [pick], "scouted": []})
    monkeypatch.setattr(bp, "format_text", lambda *a, **k: "ТЕКСТ ПОДБОРА")
    db.set_state("account", {"cash_rub": cash, "report_date": "2026-11-10"})


def test_low_decision_writes_low_state_and_good_run_clears_it(monkeypatch):
    _run_setup(monkeypatch, 1454)
    thu = datetime(2026, 11, 12, 12, 0, tzinfo=timezone.utc)
    res = bp.run(now=thu, value_fn=lambda p: 0, scout=False, dry=True)      # dry ничего не пишет
    assert res["decision"]["low"] and db.get_state(bp.STATE_LOW) is None
    assert bp.run(now=thu, value_fn=lambda p: 0, scout=False)["status"] == "skip"
    low = db.get_state(bp.STATE_LOW)
    assert low["date"] == "2026-11-12" and low["report_date"] == "2026-11-10" and low["free_rub"] == res["money"]["free_rub"] < bp.MIN_FREE_RUB
    db.set_state("account", {"cash_rub": 100_000, "report_date": "2026-11-11"})
    assert bp.run(now=thu, value_fn=lambda p: 0, scout=False)["status"] == "ok"
    assert db.get_state(bp.STATE_LOW) is None


def test_non_low_skip_keeps_low_state(monkeypatch):
    _run_setup(monkeypatch, 100_000)
    thu = datetime(2026, 11, 12, 12, 0, tzinfo=timezone.utc)
    assert bp.run(now=thu, value_fn=lambda p: 0, scout=False)["status"] == "ok"
    db.set_state(bp.STATE_LOW, {"date": "2026-11-12", "free_rub": 5.0, "report_date": "2026-11-09", "why": "x"})
    res = bp.run(now=thu, value_fn=lambda p: 0, scout=False)                 # «подбор уже был» — не low
    assert res["status"] == "skip" and not res["decision"].get("low")
    assert db.get_state(bp.STATE_LOW)["free_rub"] == 5.0


def test_low_money_without_prior_picks_still_shows_swap_picks_and_sources_and_note():
    # Свободных денег < 5 000 ₽: справочная showcase-бумага видна, но знак «Д» (продажа ради замены)
    # НЕ показывается без реального боевого pick (инвариант: showcase не провоцирует продажи).
    db.set_state(bp.STATE_LOW, {"date": "2026-11-18", "free_rub": 2500.0, "report_date": "2026-11-18", "why": "мало"})
    db.save_bond_picks([{**_row("showcase", "sh1", "W1", 10_000.0, "1", name="Лучшая W1"),
                         "details": {"showcase": True, "ceiling_rub": 10_000.0}}])
    bs.save_view(
        date(2026, 11, 18),
        [],
        [{"isin": "S1", "secid": "S1", "name": "Слабая S1", "sign": "Д", "qty": 10, "sell_qty": 10, "sell_limit": 98.5,
          "proceeds": 9_900.0, "sell_yield": 14.0, "worth_it": False, "pair": {"secid": "W1", "isin": "W1", "name": "Лучшая W1", "no": 1},
          "gain": 5.0}],
        "текст",
        {"free_rub": 2500.0},
    )
    v = bs.merged_view(NOW)
    assert v is not None
    assert "меньше 5 000 ₽" in v["note"]
    assert [r["isin"] for r in v["rows"]] == ["W1"] and v["rows"][0]["is_showcase"]
    assert v["sources"] == []

    # Когда есть реальный боевой pick (kind='pick'), знак «Д» показывается, а «Оставляю» скрывает его
    db.set_state(bp.STATE_LOW, None)
    db.save_bond_picks([_row("pick", "p2", "W1", 10_000.0, "1", name="Лучшая W1")])
    v_pick = bs.merged_view(NOW)
    assert [s["isin"] for s in v_pick["sources"]] == ["S1"]
    assert "продавать ради замены невыгодно из-за комиссии — только если всё равно нужны деньги" in v_pick["sources"][0]["details"]["line"]
    db.keep_swap_bond("S1", "2026-12-31")
    v2 = bs.merged_view(NOW)
    assert v2["sources"] == []


def test_empty_market_shows_one_clear_why_line():
    bs.save_view(date(2026, 11, 18), [], [], "текст", {"free_rub": 0.0},
                 empty_reason="Подходящих облигаций по правилам сейчас нет: тестируем причину.")
    v = bs.merged_view(NOW)
    assert v is not None and v["rows"] == [] and v["sources"] == []
    assert "Подходящих облигаций по правилам сейчас нет" in v["note"]


def test_sign_D_room_ceil_fix_and_worth_it_warning_in_html(monkeypatch):
    from fastapi.testclient import TestClient
    import app as app_module
    from test_bond_swap import hold, pick, prow
    import fees

    monkeypatch.setattr(app_module, "auth_dependency", lambda request: None)
    monkeypatch.setattr(bp, "today_msk", lambda now=None: date(2026, 11, 18))
    monkeypatch.setattr(fees, "MIN_NET_RUB", 200.0)
    monkeypatch.setattr(fees, "MIN_NET_RATIO", 1.5)
    # cost_rub почти равен room_rub — ceil на 1 лот не должен ломать знак «Д»
    pk = pick("W1", y=16.5, rating="A", room=20_000.0, cost=19_900.0)
    pk["duration_days"] = 365.0
    h = hold("S1", qty=30, value=30_000.0)
    row_s1 = prow("S1", Y_EFFECTIVEYIELD=15.0, Y_GSPREADBP=100, BID=99.0, OFFER=99.6)
    ev = bs.evaluate(date(2026, 11, 18), [h], [row_s1], {"A-": (4.5, 10)}, [pk], 1_000_000.0,
                     lambda g, c: 0.0,
                     {"held": set(), "defaulted": set(), "alerts": set(), "recent": set(), "keeps": set(),
                      "cards": {"S1": {"EMITTER_ID": "S1", "HASDEFAULT": "0", "HASTECHNICALDEFAULT": "0", "AMORTBOND": "0", "BOND_TYPE": row_s1["BONDTYPE"]}},
                      "ratings": {"S1": "AA"}},
                     lambda s, b: 1_000_000.0)
    assert len(ev["sources"]) == 1
    src = ev["sources"][0]
    assert src["proceeds"] <= 20_000.0 + 1e-6
    assert src["worth_it"] is False

    db.save_bond_picks([_row("pick", "p_html", "W1", 19_900.0, "1", name="W1")])
    bs.save_view(date(2026, 11, 18), [pk], ev["sources"], "текст", {"free_rub": 1000.0})
    client = TestClient(app_module.app)
    html = client.get("/").text
    assert '<h3 class="account-group-title">Купить</h3>' in html and "💰 Куда вложить свободные деньги" not in html
    assert "Откуда взять деньги" not in html
    assert "продавать ради замены невыгодно из-за комиссии — только если всё равно нужны деньги" not in html
    # И при отметке «Оставляю» (keep) бумага не попадает в знак «Д» даже при evaluate
    ev_kept = bs.evaluate(date(2026, 11, 18), [h], [row_s1], {"A-": (4.5, 10)}, [pk], 1_000_000.0,
                          lambda g, c: 0.0,
                          {"held": set(), "defaulted": set(), "alerts": set(), "recent": set(), "keeps": {"S1"},
                           "cards": {"S1": {"EMITTER_ID": "S1", "HASDEFAULT": "0", "HASTECHNICALDEFAULT": "0", "AMORTBOND": "0", "BOND_TYPE": row_s1["BONDTYPE"]}},
                           "ratings": {"S1": "AA"}},
                          lambda s, b: 1_000_000.0)
    assert ev_kept["sources"] == []


def test_sources_hidden_when_only_cancelled_rows_remain():
    db.save_bond_picks([_row("pick", "p1", "A", 9000.0, "1")])
    pick_id = db.get_bond_picks()[0]["id"]
    db.set_bond_pick_status(pick_id, "cancelled", expect=("shown",))
    bs.save_view(
        date(2026, 11, 18),
        [],
        [{"isin": "S1", "secid": "S1", "name": "Слабая S1", "sign": "Д", "qty": 10, "sell_qty": 10, "sell_limit": 98.5,
          "proceeds": 9_900.0, "sell_yield": 14.0, "worth_it": True, "pair": {"secid": "A", "isin": "A", "name": "A", "no": 1},
          "gain": 5.0}],
        "текст",
        {"free_rub": 2500.0},
    )
    v = bs.merged_view(NOW)
    assert v is not None
    assert [r["status"] for r in v["rows"]] == ["cancelled"]
    assert v["sources"] == []


def test_sources_hidden_when_target_pair_isin_is_muted():
    db.save_bond_picks([
        _row("pick", "p_src", "W1", 10_000.0, "1", name="Лучшая W1"),
        _row("pick", "p_src", "W2", 10_000.0, "2", name="Лучшая W2"),
    ])
    bs.save_view(
        date(2026, 11, 18),
        [],
        [
            {"isin": "S1", "secid": "S1", "name": "Слабая S1", "sign": "Д", "qty": 10, "sell_qty": 10, "sell_limit": 98.5,
             "proceeds": 9_900.0, "sell_yield": 14.0, "worth_it": True,
             "pair": {"secid": "W1", "isin": "W1", "name": "Лучшая W1", "no": 1}, "gain": 5.0},
            {"isin": "S2", "secid": "S2", "name": "Слабая S2", "sign": "Д", "qty": 10, "sell_qty": 10, "sell_limit": 98.5,
             "proceeds": 9_900.0, "sell_yield": 14.5, "worth_it": True,
             "pair": {"secid": "W2", "isin": "W2", "name": "Лучшая W2", "no": 2}, "gain": 4.0},
        ],
        "текст",
        {"free_rub": 2500.0},
    )
    db.mute_bond("W1", "2026-12-31")
    v = bs.merged_view(NOW)
    assert [r["isin"] for r in v["rows"]] == ["W2"]
    assert [s["isin"] for s in v["sources"]] == ["S2"]
