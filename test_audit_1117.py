"""Тесты точечных исправлений 17.11: порог токенов, free_rub, купон < 1%, закрытое окно оферты,
сохранённый календарь ребалансировки, оферта у идей-облигаций."""
from __future__ import annotations

from datetime import date

import pytest

import db
from test_bond_picker import TODAY, row


@pytest.fixture(autouse=True)
def _tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "x.db")
    yield


def test_author_max_tokens_for_thinking_model():
    import weekly_thesis
    assert weekly_thesis.AUTHOR_MAX_TOKENS >= 32000


def test_free_rub_never_negative():
    import bond_picker as bp
    money = bp.free_money({"report_date": TODAY.isoformat(), "cash_rub": 1000}, [], TODAY, purchases_rub=5000)
    assert money["free_rub"] == 0.0


def test_structural_note_rejected_by_coupon():
    import bond_picker as bp
    assert bp.static_reject(row(COUPONPERCENT=0.01), TODAY) == ("2", "купон меньше 1% — структурная нота")
    assert bp.static_reject(row(COUPONPERCENT=14.5), TODAY) is None
    assert bp.static_reject(row(COUPONPERCENT=None), TODAY) is None  # пустой купон не отсекаем


def _advise(monkeypatch, window_end, today):
    import calendar_utils as cu
    import offers
    monkeypatch.setattr(cu, "today_msk", lambda now=None: today)
    item = {"offer_date": "2026-12-01", "isin": "RU000A1", "live_price": 99.5, "faceunit": "SUR"}
    return offers.advise(item, {"window_start": "2026-11-01", "window_end": window_end, "new_rate": 15.0}, 14.0)


def test_offer_window_closed_text(monkeypatch):
    card = _advise(monkeypatch, "2026-11-10", date(2026, 11, 17))
    assert "(закрыто)" in card["reason"]
    assert "выставить заявку на продажу на бирже" in card["reason"]


def test_offer_window_open_text(monkeypatch):
    card = _advise(monkeypatch, "2026-11-25", date(2026, 11, 17))
    assert "выставить заявку на продажу на бирже" in card["reason"]
    assert "Окно по данным Мосбиржи до 25.11.2026" in card["reason"] and "закрыто" not in card["reason"]


def test_imoex_calendar_saved_and_reused(monkeypatch):
    import imoex_rebalance as ir

    class R:
        text = "x"

    cal = [(date(2026, 12, 4), date(2026, 12, 18))]
    monkeypatch.setattr(ir.httpx, "get", lambda *a, **k: R())
    monkeypatch.setattr(ir, "parse_calendar", lambda page: cal)
    assert ir.fetch_calendar() == cal
    monkeypatch.setattr(ir, "parse_calendar", lambda page: [])
    assert ir.fetch_calendar() == cal  # пусто — сохранённый

    def boom(*a, **k):
        raise RuntimeError("сеть")
    monkeypatch.setattr(ir.httpx, "get", boom)
    assert ir.fetch_calendar() == cal  # сбой — сохранённый


def test_imoex_calendar_nothing_saved(monkeypatch):
    import imoex_rebalance as ir
    monkeypatch.setattr(ir.httpx, "get", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    assert ir.fetch_calendar() == []


def _idea(**kw):
    return {"ticker_or_isin": "RU000A1", "isin": "RU000A1", "secid": "RU000A1", "sec_type": "bond",
            "entry_price": 99.0, "name": "Б", **kw}


def _patch_brain(monkeypatch, md):
    import agent_brain as ab
    monkeypatch.setattr(ab, "_enrich_ideas_meta", lambda i, p, m: i)
    monkeypatch.setattr(ab, "_attach_entry_prices", lambda i, p, m: i)
    monkeypatch.setattr(ab, "_idea_instrument_exists", lambda i, m: True)
    monkeypatch.setattr(ab, "get_market_data", md)
    return ab


def test_validate_ideas_drops_bond_with_offer_from_market(monkeypatch):
    ab = _patch_brain(monkeypatch, lambda *a, **k: {"offer_date": "2099-01-01"})
    assert ab._validate_ideas([_idea()], [], {}) == []


def test_validate_ideas_drops_bond_with_offer_from_portfolio(monkeypatch):
    def no_call(*a, **k):
        raise AssertionError("в портфеле дата есть — запрос не нужен")
    ab = _patch_brain(monkeypatch, no_call)
    pf = [{"isin": "RU000A1", "offer_date": "2099-01-01"}]
    assert ab._validate_ideas([_idea()], pf, {}) == []


def test_validate_ideas_keeps_bond_without_offer_but_drops_on_check_failure(monkeypatch):
    ab = _patch_brain(monkeypatch, lambda *a, **k: {"offer_date": None})
    assert len(ab._validate_ideas([_idea()], [], {})) == 1

    def boom(*a, **k):
        raise RuntimeError("сеть")
    ab = _patch_brain(monkeypatch, boom)
    assert ab._validate_ideas([_idea()], [], {}) == []   # сбой проверки оферты — идею отбрасываем (консилиум 17.11)


def test_offer_no_window_estimated_date_passed_is_not_closed(monkeypatch):
    card = _advise(monkeypatch, None, date(2026, 11, 30))
    assert "Окно заявок не подтверждено" in card["reason"]
    assert "выставить заявку на продажу на бирже" in card["reason"] and "закрыто" not in card["reason"]
