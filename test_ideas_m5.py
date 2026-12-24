"""М5: сообщения «куда вложить» и «Облигации недели» уходят в Telegram только 11-го и 26-го."""
from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

import bond_picker as bp
import calendar_utils as cu
import db


@pytest.fixture(autouse=True)
def _tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "x.db")
    yield


def test_buy_days_plain_and_weekend():
    # 11.11.2026 — среда, 26.11 — четверг
    assert cu.is_buy_day(date(2026, 11, 11)) and cu.is_buy_day(date(2026, 11, 26))
    assert not cu.is_buy_day(date(2026, 11, 12)) and not cu.is_buy_day(date(2026, 11, 10))
    # 11.10.2026 — воскресенье → понедельник 12.10; 26.07.2026 — воскресенье → 27.07
    assert not cu.is_buy_day(date(2026, 10, 11)) and cu.is_buy_day(date(2026, 10, 12))
    assert cu.is_buy_day(date(2026, 7, 27)) and not cu.is_buy_day(date(2026, 7, 26))


def test_buy_day_holiday_moves_forward(monkeypatch):
    monkeypatch.setattr(bp, "is_trading_day", lambda d: d.weekday() < 5 and d != date(2026, 11, 26))
    assert bp.is_buy_day(date(2026, 11, 27)) and not bp.is_buy_day(date(2026, 11, 26))


def _setup(monkeypatch):
    import moex_client
    import tg_notifier
    monkeypatch.setattr(bp, "enabled", lambda: True)
    monkeypatch.setattr(bp, "money_inputs", lambda *a: {"flows": [], "purchases_rub": 0, "shorts_value_rub": 0, "excluded": set()})
    sent = []
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda t, **kw: sent.append(t) or True)
    pick = {"secid": "X1", "isin": "X1", "name": "Икс", "quantity": 5, "price_limit": 100.0, "cost_rub": 5000.0,
            "shown_yield": 15.0, "yield_pct": 15.0, "kind": "pick"}
    monkeypatch.setattr(bp, "prepare", lambda *a, **k: {"status": "ok", "ctx": {}, "sel": {}, "universe": {}})
    monkeypatch.setattr(bp, "assemble", lambda *a, **k: {"picks": [pick], "scouted": []})
    monkeypatch.setattr(bp, "format_text", lambda *a, **k: "ТЕКСТ ПОДБОРА")
    db.set_state("account", {"cash_rub": 100_000, "report_date": "2026-11-10"})
    return sent


def _now(day):
    return datetime(day.year, day.month, day.day, 12, 0, tzinfo=timezone.utc)


def test_picker_holds_telegram_until_buy_day(monkeypatch):
    sent = _setup(monkeypatch)
    res = bp.run(now=_now(date(2026, 11, 12)), value_fn=lambda p: 0, scout=False)   # четверг, не день покупок
    assert res["status"] == "ok" and sent == []
    assert db.get_state(bp.STATE_PENDING_TG)
    assert bp.site_view(_now(date(2026, 11, 12))) is not None       # на сайте подбор есть
    # 26-го отчёт свежий (загружен позже): подбор не повторяется «по правилу», но ждавший текст уходит с пересчётом
    db.set_state("account", {"cash_rub": 100_000, "report_date": "2026-11-24"})
    res = bp.run(now=_now(date(2026, 11, 26)), value_fn=lambda p: 0, scout=False)
    assert sent == ["ТЕКСТ ПОДБОРА"] and not db.get_state(bp.STATE_PENDING_TG)


def test_picker_sends_straight_on_buy_day(monkeypatch):
    sent = _setup(monkeypatch)
    bp.run(now=_now(date(2026, 11, 11)), value_fn=lambda p: 0, scout=False)
    assert sent == ["ТЕКСТ ПОДБОРА"] and not db.get_state(bp.STATE_PENDING_TG)


def test_pending_goes_out_on_first_good_run_after_buy_day(monkeypatch):
    sent = _setup(monkeypatch)
    bp.run(now=_now(date(2026, 11, 12)), value_fn=lambda p: 0, scout=False)
    assert sent == [] and db.get_state(bp.STATE_PENDING_TG)["due"] == "2026-11-26"
    db.set_state("account", {"cash_rub": 100_000, "report_date": "2026-11-24"})
    bp.run(now=_now(date(2026, 11, 27)), value_fn=lambda p: 0, scout=False)   # 26-го не вышло — первый удачный прогон
    assert sent == ["ТЕКСТ ПОДБОРА"] and not db.get_state(bp.STATE_PENDING_TG)


def test_buy_day_not_silenced_by_earlier_run_and_sent_once(monkeypatch):
    sent = _setup(monkeypatch)
    db.set_state("account", {"cash_rub": 100_000, "report_date": "2026-11-12"})   # тот же отчёт и 12-го, и 26-го
    monkeypatch.setattr(bp, "assemble", lambda *a, **k: {"picks": [], "scouted": []})   # 12-го кандидатов нет
    bp.run(now=_now(date(2026, 11, 12)), value_fn=lambda p: 0, scout=False)
    assert sent == [] and not db.get_state(bp.STATE_PENDING_TG)
    pick = {"secid": "X1", "isin": "X1", "name": "Икс", "quantity": 5, "price_limit": 100.0, "cost_rub": 5000.0,
            "shown_yield": 15.0, "yield_pct": 15.0, "kind": "pick"}
    monkeypatch.setattr(bp, "assemble", lambda *a, **k: {"picks": [pick], "scouted": []})
    bp.run(now=_now(date(2026, 11, 26)), value_fn=lambda p: 0, scout=False)   # «уже был» не глушит день покупок
    assert sent == ["ТЕКСТ ПОДБОРА"]
    bp.run(now=_now(date(2026, 11, 26)), value_fn=lambda p: 0, scout=False)   # второй прогон в тот же день — молчим
    assert sent == ["ТЕКСТ ПОДБОРА"]


def test_queue_failure_leaves_not_sent_state(monkeypatch):
    import tg_notifier
    _setup(monkeypatch)
    monkeypatch.setattr(tg_notifier, "send_telegram_text", lambda t, **kw: (_ for _ in ()).throw(RuntimeError("база занята")))
    with pytest.raises(RuntimeError):
        bp.run(now=_now(date(2026, 11, 11)), value_fn=lambda p: 0, scout=False)
    assert db.get_state(bp.STATE_TG_SENT) != "2026-11-11"      # «отправлено» не записано без сообщения


def test_not_queued_twice_same_day(monkeypatch):
    sent = _setup(monkeypatch)
    db.set_state(bp.STATE_TG_SENT, "2026-11-11")
    bp.run(now=_now(date(2026, 11, 11)), value_fn=lambda p: 0, scout=False)
    assert sent == []
