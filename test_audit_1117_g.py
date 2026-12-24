"""Тесты предложений Г (17.11): комиссия по тарифу ВТБ, «Продал» на «Сократить», Telegram не настроен,
шорт без цены входа, ключевая ставка на плитке, текст про цену ниже номинала."""
from __future__ import annotations

import pytest

import db


@pytest.fixture(autouse=True)
def _tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "x.db")
    db.init_db()
    yield


def test_user_commission_follows_fees_journal_stays_04():
    import benefit_book as bb
    import learning
    assert bb.USER_COMMISSION_PCT == pytest.approx(0.2) and bb.BOND_COMMISSION_PCT == pytest.approx(0.1)   # живые сделки — тариф fees (Привилегия, с 19.11)
    assert learning.COMMISSION_PCT == pytest.approx(0.4)   # журнал сигналов: 0,4% за круг зафиксирован литералом, от тарифа не зависит
    t = {"entry_price": 100.0, "last_price": 103.0, "direction": 1, "sec_type": "stock"}
    assert bb.trade_result_pct(t, 1) == pytest.approx(2.8)


def test_tg_configured(monkeypatch):
    import tg_notifier as tg
    for token, chat, ok in (("", "", False), ("123:abc", "", False), ("123:abc", "5", True),
                            ("...", "5", False), ("your_token", "5", False)):
        monkeypatch.setattr(tg, "TG_BOT_TOKEN", token)
        monkeypatch.setattr(tg, "TG_CHAT_ID", chat)
        assert tg.configured() is ok


def test_short_without_entry_price_reminded_once(monkeypatch):
    import shorts
    import tg_notifier as tg
    sent = []
    monkeypatch.setattr(shorts, "send_telegram_text", lambda text: sent.append(text) or True)
    monkeypatch.setattr(shorts, "get_market_data", lambda *a, **k: {})
    db.save_shorts([{"isin": "RU000A0JX0J2", "name": "Тест", "quantity": -10, "report_price": 100.0}])
    shorts.refresh()
    shorts.refresh()
    assert len(sent) == 1 and "Шорт Тест: впишите цену входа" in sent[0]
    assert not db.get_state(tg.QUEUE_KEY)
    # цена появилась — отметка снята
    db.save_shorts([{"isin": "RU000A0JX0J2", "name": "Тест", "quantity": -10, "report_price": 100.0, "entry_price": 90.0}])
    shorts.refresh()
    assert db.get_state(shorts.REMINDED_KEY) == []


def test_site_key_rate_cached(monkeypatch):
    import app
    calls = []
    monkeypatch.setattr(app, "get_key_rate", lambda: calls.append(1) or 16.5)
    assert app._site_key_rate(14.0) == 16.5
    assert app._site_key_rate(14.0) == 16.5 and len(calls) == 1
    db.set_state("key_rate_cbr", {})
    monkeypatch.setattr(app, "get_key_rate", lambda: (_ for _ in ()).throw(RuntimeError("сеть")))
    assert app._site_key_rate(14.0) == 14.0


def test_site_shows_tg_warning_estimate_and_sell_qty(monkeypatch):
    from fastapi.testclient import TestClient
    import app
    from test_app import auth_headers
    import tg_notifier
    monkeypatch.setattr(app, "get_key_rate", lambda: 16.5)
    monkeypatch.setattr(tg_notifier, "TG_BOT_TOKEN", "")
    db.save_portfolio([{"isin": "RU000A0TEST1", "name": "Бумага", "sec_type": "bond", "quantity": 7, "currency": "SUR",
                        "report_price": 100.0, "value_rub": 700.0}])
    idea_id = db.save_idea("RU000A0TEST1", "СОКРАТИТЬ", None, None, "тест", source_type="portfolio_alert",
                           name="Бумага", isin="RU000A0TEST1", sec_type="bond")
    client = TestClient(app.app)
    html = client.get("/", headers=auth_headers()).text
    assert "Telegram не настроен — сообщения не уходят" in html
    assert ">К погашению</p>" in html and "Облигации · годовых" not in html
    assert 'class="sell-qty"' in html and 'value="3"' in html
    # сервер: с количеством позиция уменьшается, не удаляется
    r = client.post(f"/api/ideas/{idea_id}/decision", headers=auth_headers(), json={"decision": "accepted", "quantity": "3"})
    assert r.status_code == 200 and r.json()["portfolio_changed"]["operation"] == "reduced"
    assert db.get_portfolio()[0]["quantity"] == 4


def test_swap_text_says_below_par_not_loss():
    import bond_swap as bs
    text = bs.user_reason({"sign": "Е", "fixed": ("Е", "причина"), "sell_limit": 75.7})
    assert "цена ниже номинала на 24,3%" in text and "убыток" not in text


def test_unconfigured_telegram_is_not_success(monkeypatch):
    import tg_notifier as tg
    monkeypatch.setattr(tg, "TG_BOT_TOKEN", "")
    monkeypatch.setattr(tg, "TG_CHAT_ID", "")
    monkeypatch.delenv("AUTEMN_TG_DRY", raising=False)
    assert tg.send_telegram_text("привет") is False
    monkeypatch.setenv("AUTEMN_TG_DRY", "1")
    assert tg.send_telegram_text("привет") is True
