"""М7: ночная проверка рейтингов портфеля и срочная карточка при резком понижении."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

import db
import ratings
import tg_notifier


@pytest.fixture(autouse=True)
def _tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "x.db")
    yield


def _bond(isin="RU000A0TEST1", price=98.0):
    item = {"isin": isin, "name": "Тест 1Р", "sec_type": "bond", "quantity": 10, "currency": "SUR", "live_price": price, "report_price": price}
    db.save_portfolio([item])
    return item


def _prev(details, rating):
    return {"rating": rating, "details": details}


def _cards():
    return [i for i in db.get_recent_ideas(50)] if hasattr(db, "get_recent_ideas") else []


def _sent():
    with db.get_conn() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM sent_ideas").fetchall()]


def test_below_a_minus_creates_urgent_card():
    item = _bond()
    assert ratings.alert_downgrade(item, _prev("АКРА A-", "A-"), "BBB+", "АКРА BBB+")
    (card,) = _sent()
    assert card["signal_type"] == "rating_downgrade" and card["source_type"] == "portfolio_alert"
    assert tg_notifier.SHARP_MARK in card["reason"] and "на вылет" in card["reason"] and "A- → BBB+" in card["reason"]
    assert tg_notifier.is_urgent_card(card) and tg_notifier.tg_allowed(card)


def test_two_steps_but_still_ok_says_do_not_buy():
    item = _bond()
    assert ratings.alert_downgrade(item, _prev("АКРА AA", "AA"), "AA-", "АКРА AA-") is False  # одна ступень
    assert ratings.alert_downgrade(item, _prev("АКРА AA", "AA"), "A", "АКРА A")  # AA -> A: две ступени (AA, A+, A)
    (card,) = _sent()
    assert "не докупать" in card["reason"] and "на вылет" not in card["reason"]


def test_one_step_above_a_minus_no_card():
    item = _bond()
    assert not ratings.alert_downgrade(item, _prev("АКРА A+", "A+"), "A", "АКРА A")
    assert _sent() == []


def test_held_and_defaulted_no_card():
    item = _bond()
    db.add_held_bond(item["isin"])
    assert not ratings.alert_downgrade(item, _prev("АКРА A", "A"), "BB", "АКРА BB")
    db.set_state(db.HELD_BONDS_KEY, [])
    item = _bond(price=20.0)
    assert not ratings.alert_downgrade(item, _prev("АКРА A", "A"), "BB", "АКРА BB")
    assert _sent() == []


def test_vanished_agency_is_not_downgrade():
    item = _bond()
    assert not ratings.alert_downgrade(item, _prev("АКРА A, НКР A", "A"), None, None)
    assert _sent() == []


def test_refresh_rereads_portfolio_rating_nightly(monkeypatch):
    _bond()
    old = (datetime.now(timezone.utc) - timedelta(hours=20)).isoformat()
    db.save_rating("RU000A0TEST1", "A", "АКРА A", 5e6)
    with db.get_conn() as conn:
        conn.execute("UPDATE bond_ratings SET updated_at = ?", (old,))
        conn.commit()
    pages = []

    class Resp:
        status_code = 200
        text = "<div>Кредитный рейтинг АКРА BB+ </div>"

    class Client:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def get(self, url):
            pages.append(url)
            return Resp()

    monkeypatch.setattr(ratings.httpx, "Client", Client)
    monkeypatch.setattr(ratings, "get_bond_turnover", lambda i: pytest.fail("обороты раз в неделю"))
    monkeypatch.setattr(ratings.time, "sleep", lambda s: None)
    assert ratings.refresh() == 1
    assert pages and db.get_ratings()["RU000A0TEST1"]["rating"] == "BB+"
    assert db.get_ratings()["RU000A0TEST1"]["avg_turnover_rub"] == 5e6  # прежний оборот цел
    (card,) = _sent()
    assert card["signal_type"] == "rating_downgrade"
    assert ratings.refresh() == 0  # свежая запись — второй раз не читаем, карточка одна
    assert len(_sent()) == 1


def test_worst_rating_unchanged_no_card():
    item = _bond()
    # у одного агентства BBB, у другого A+ → A: худший остался BBB — карточки нет
    assert not ratings.alert_downgrade(item, _prev("АКРА BBB, НКР A+", "BBB"), "BBB", "АКРА BBB, НКР A")
    assert _sent() == []
    # а если худший опустился (BBB → BB+) — карточка с верным «было → стало»
    assert ratings.alert_downgrade(item, _prev("АКРА BBB, НКР A+", "BBB"), "BB+", "АКРА BB+, НКР A+")
    assert "Было BBB → стало BB+" in _sent()[0]["reason"]


# --- 17.11 (консилиум): тревога не теряется, отзыв рейтинга, срок оборота ---

def test_pending_alert_survives_failure_and_marks_only_after_card(monkeypatch):
    _bond()
    db.save_rating("RU000A0TEST1", "A-", "АКРА A-")
    db.save_rating("RU000A0TEST1", "BBB+", "АКРА BBB+")  # запись истории создана, тревоги ещё нет
    import learning
    real = learning.save_idea
    monkeypatch.setattr(learning, "save_idea", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("база занята")))
    assert ratings.alert_pending() == 0
    assert _sent() == []
    monkeypatch.setattr(learning, "save_idea", real)
    assert ratings.alert_pending() == 1       # на следующем проходе тревога создана
    assert ratings.alert_pending() == 0       # и не повторяется
    assert len(_sent()) == 1


def test_pending_ignores_bond_not_in_portfolio():
    db.save_portfolio([])
    db.save_rating("RU000A0TEST1", "A-", "АКРА A-")
    db.save_rating("RU000A0TEST1", "BBB+", "АКРА BBB+")
    assert ratings.alert_pending() == 0 and _sent() == []


def test_revoked_rating_card_not_urgent(monkeypatch):
    _bond()
    db.save_rating("RU000A0TEST1", "A", "АКРА A")
    db.save_rating("RU000A0TEST1", None, None, revoked=True)
    assert ratings.alert_pending() == 1
    (card,) = _sent()
    assert card["signal_type"] == "rating_revoked"
    assert "Других рейтингов нет — не докупать; продать, если отзыв из-за нехватки информации." in card["reason"]
    # C2-А: отзыв единственного рейтинга («Других рейтингов нет») уходит в Telegram срочно (сводка 16:00 выключена)
    assert tg_notifier.is_urgent_card(card) and tg_notifier.tg_allowed(card)


def test_revoked_rating_checks_remaining_agency_and_sibling_bonds():
    _bond()
    # 1. Оставшийся рейтинг в details этого же выпуска (>= A-)
    db.save_rating("RU000A0TEST1", "A", "АКРА A, Эксперт РА A+")
    with db.get_conn() as conn:
        conn.execute("UPDATE bond_ratings SET details = 'Эксперт РА A+' WHERE isin = 'RU000A0TEST1'")
        conn.commit()
    assert ratings.alert_revoked({"isin": "RU000A0TEST1", "name": "Тест БО-1", "live_price": 99.0}, "A", "АКРА A, Эксперт РА A+")
    card1 = _sent()[-1]
    assert "У другого агентства остаётся рейтинг (Эксперт РА A+) — обычно компания отказывается от второго рейтинга ради экономии, делать ничего не нужно." in card1["reason"]

    # 2. Другой выпуск того же эмитента с действующим рейтингом >= A-
    with db.get_conn() as conn:
        conn.execute("DELETE FROM sent_ideas")
        conn.commit()
    db.save_bond_card("S1", "RU000A0TEST1", {"EMITTER_ID": "E100"})
    db.save_bond_card("S2", "RU000A0TEST2", {"EMITTER_ID": "E100"})
    db.save_rating("RU000A0TEST1", "A", "АКРА A")
    db.save_rating("RU000A0TEST1", None, None, revoked=True)
    db.save_rating("RU000A0TEST2", "AA-", "НКР AA-")
    assert ratings.alert_pending() == 1
    card2 = _sent()[-1]
    assert "У другого агентства остаётся рейтинг (НКР AA-) — обычно компания отказывается от второго рейтинга ради экономии, делать ничего не нужно." in card2["reason"]


def test_parse_failure_is_not_revocation():
    _bond()
    db.save_rating("RU000A0TEST1", "A", "АКРА A")
    db.save_rating("RU000A0TEST1", None, None)  # блока на странице нет — revoked не передан
    assert ratings.alert_pending() == 0 and _sent() == []
    assert ratings.has_block("<div>Кредитный рейтинг: нет</div>") and not ratings.has_block("<div>пусто</div>")


def test_refresh_empty_block_means_revoked(monkeypatch):
    """Пустой блок при прежнем рейтинге = отзыв только при живой вёрстке (18.11): контрольная бумага со свежим
    рейтингом разбирается; без неё (или если и она не разобралась) прежний рейтинг остаётся."""
    _bond()
    db.save_rating("RU000A0TEST1", "A", "АКРА A", 5e6)
    db.save_rating("RU000A0CTRL1", "A", "АКРА A", 5e6)  # контрольная: не в портфеле, рейтинг свежий
    with db.get_conn() as conn:
        conn.execute("UPDATE bond_ratings SET updated_at = ? WHERE isin = 'RU000A0TEST1'",
                     ((datetime.now(timezone.utc) - timedelta(hours=20)).isoformat(),))
        conn.commit()

    class Resp:
        status_code = 200

        def __init__(self, text): self.text = text

    class Client:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def get(self, url):
            return Resp("<div>Кредитный рейтинг АКРА A </div>" if url.endswith("CTRL1") else "<div>Кредитный рейтинг: отсутствует</div>")

    monkeypatch.setattr(ratings.httpx, "Client", Client)
    monkeypatch.setattr(ratings.time, "sleep", lambda s: None)
    ratings.refresh()
    assert [c["signal_type"] for c in _sent()] == ["rating_revoked"]


def test_nightly_rating_does_not_postpone_turnover_refresh():
    db.save_rating("RU000A0TEST1", "A", "АКРА A", 5e6)
    old = (datetime.now(timezone.utc) - timedelta(days=9)).isoformat()
    with db.get_conn() as conn:
        conn.execute("UPDATE bond_ratings SET turnover_at = ?", (old,))
        conn.commit()
    db.save_rating("RU000A0TEST1", "A", "АКРА A")  # ночное обновление рейтинга без оборота
    now = datetime.now(timezone.utc)
    assert ratings._needs_update("RU000A0TEST1", db.get_ratings(), now)
    db.save_rating("RU000A0TEST1", "A", "АКРА A", 6e6)
    assert not ratings._needs_update("RU000A0TEST1", db.get_ratings(), now)


def test_revoked_rating_excludes_same_agency_and_stale_records():
    item = _bond()
    db.save_bond_card("S1", "RU000A0TEST1", {"EMITTER_ID": "E200"})
    db.save_bond_card("S2", "RU000A0TEST2", {"EMITTER_ID": "E200"})
    # Соседний выпуск имеет свежий рейтинг ТОГО ЖЕ агентства АКРА — это не «другое агентство»
    db.save_rating("RU000A0TEST1", "A", "АКРА A")
    db.save_rating("RU000A0TEST1", None, None, revoked=True)
    db.save_rating("RU000A0TEST2", "A", "АКРА A")
    assert ratings.alert_pending() == 1
    card = _sent()[-1]
    assert "Других рейтингов нет" in card["reason"]

    # Старая запись (>30 дн.) другого агентства на самом выпуске тоже не засчитывается
    with db.get_conn() as conn:
        conn.execute("DELETE FROM sent_ideas")
        stale = (datetime.now(timezone.utc) - timedelta(days=35)).isoformat()
        conn.execute("UPDATE bond_ratings SET details = 'Эксперт РА A+', updated_at = ? WHERE isin = 'RU000A0TEST1'", (stale,))
        conn.execute("UPDATE bond_ratings SET details = 'НКР A+', updated_at = ? WHERE isin = 'RU000A0TEST2'", (stale,))
        conn.commit()
    assert ratings.alert_revoked(item, "A", "АКРА A, Эксперт РА A+")
    assert "Других рейтингов нет" in _sent()[-1]["reason"]

    # Если в details осталась свежая запись ТОГО ЖЕ агентства АКРА (old_details='АКРА A') — не засчитывается
    with db.get_conn() as conn:
        conn.execute("DELETE FROM sent_ideas")
        fresh = datetime.now(timezone.utc).isoformat()
        conn.execute("UPDATE bond_ratings SET details = 'АКРА A', updated_at = ? WHERE isin = 'RU000A0TEST1'", (fresh,))
        conn.commit()
    assert ratings.alert_revoked(item, "A", "АКРА A")
    assert "Других рейтингов нет" in _sent()[-1]["reason"]
