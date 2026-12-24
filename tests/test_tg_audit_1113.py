"""Аудит сообщений Telegram 13.11: пустышки не шлём, журнал tg_log, чистка текста, одиночная срочная карточка."""
from __future__ import annotations

import pytest

import db
import tg_notifier as tg


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "tg1113.db")
    monkeypatch.setenv("TG_BOT_TOKEN", "")
    db.init_db()


def test_short_reason_drops_check_failed_mark_and_date_prefix():
    why, _ = tg.short_reason("06.11: Рейтинг понизили, платежи идут. (не удалось проверить) 31.10: Ещё новость.")
    assert "не удалось проверить" not in why and not why.startswith("06.11") and "Ещё новость" not in why


def test_portfolio_card_has_no_tail_or_confidence():
    idea = {"action": "🔎 Важное", "name": "Бумага", "reason": "Факт.", "source_type": "portfolio_alert",
            "horizon": "проверить сейчас", "target": "бумаги эмитента в портфеле: X", "probability": 0.65}
    text = tg.format_idea_message(idea)
    assert "⏳" not in text and "🎯" not in text and "уверенность" not in text


def test_single_urgent_card_has_no_header():
    idea = {"action": "🔎 Важное", "name": "Бумага", "reason": "Компания не платит вовремя.", "signal_type": "issuer_news",
            "source_type": "portfolio_alert"}
    (text, batch), = tg.build_digest([idea])
    assert "Агент: 1 новая карточка" not in text and len(batch) == 1
    (text2, _), = tg.build_digest([dict(idea, reason="Просто новость.", signal_type="x")])
    assert "Агент: 1 новая карточка" in text2


def test_offer_wait_stage_is_site_only():
    from offers import STAGE_WAIT, STAGE_KEEP
    assert not tg.tg_allowed({"signal_type": "bond_offer", "action": STAGE_WAIT, "source_type": "portfolio_alert", "sec_type": "bond"})
    assert tg.tg_allowed({"signal_type": "bond_offer", "action": STAGE_KEEP, "source_type": "portfolio_alert", "sec_type": "bond"})


def test_empty_text_not_sent_and_log_written(monkeypatch):
    posts = []

    class Resp:
        def raise_for_status(self): pass

    class Client:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def post(self, url, json=None): posts.append(json); return Resp()

    monkeypatch.delenv("AUTEMN_TG_DRY", raising=False)
    monkeypatch.setattr(tg, "TG_BOT_TOKEN", "123:abc")
    monkeypatch.setattr(tg, "TG_CHAT_ID", "1")
    monkeypatch.setattr(tg.httpx, "Client", Client)
    assert tg.send_telegram_text("   ") is True and posts == []
    assert tg.send_telegram_text("Привет, лог") is True and len(posts) == 1
    with db.get_conn() as c:
        rows = c.execute("SELECT text FROM tg_log WHERE text = ?", ("Привет, лог",)).fetchall()
    assert len(rows) == 1


def test_log_failure_does_not_block_send(monkeypatch):
    class Resp:
        def raise_for_status(self): pass

    class Client:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def post(self, url, json=None): return Resp()

    monkeypatch.delenv("AUTEMN_TG_DRY", raising=False)
    monkeypatch.setattr(tg, "TG_BOT_TOKEN", "123:abc")
    monkeypatch.setattr(tg, "TG_CHAT_ID", "1")
    monkeypatch.setattr(tg.httpx, "Client", Client)
    monkeypatch.setattr(db, "log_tg", lambda t: (_ for _ in ()).throw(RuntimeError("disk")))
    assert tg.send_telegram_text("текст") is True


def test_bond_picker_none_not_queued_and_weekly_marked(monkeypatch):
    import bond_swap
    bond_swap_state = {}
    monkeypatch.setattr(bond_swap.db, "get_state", lambda k, *a, **kw: bond_swap_state.get(k))
    monkeypatch.setattr(bond_swap.db, "set_state", lambda k, v, *a, **kw: bond_swap_state.__setitem__(k, v))
    from datetime import date
    bond_swap.mark_sent_today(date(2026, 11, 16))
    sig = {"picks": ["A"], "swaps": []}
    assert bond_swap.should_send(date(2026, 11, 16), sig, bond_swap_state[bond_swap.STATE_SENT]) is False
    assert bond_swap.should_send(date(2026, 11, 23), sig, bond_swap_state[bond_swap.STATE_SENT]) is True
