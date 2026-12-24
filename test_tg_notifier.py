"""Тесты tg_notifier (разбор карточек, срочность, сводка дня). Без сети, нейросетей и настоящего Telegram."""
from __future__ import annotations

import pytest

import db
import tg_notifier as tg


@pytest.fixture(autouse=True)
def _tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "tg.db")
    monkeypatch.setattr(tg, "TG_BOT_TOKEN", "")
    monkeypatch.setattr(tg, "TG_CHAT_ID", "")
    monkeypatch.setattr(tg, "DAILY_DIGEST_ENABLED", True)
    yield


# ---------- _cut / short_reason ----------

def test_cut_keeps_short_and_cuts_at_word_with_ellipsis():
    assert tg._cut("  коротко  ", 20) == "коротко"
    out = tg._cut("один два три четыре пять", 14)
    assert out == "один два три…"
    assert len(out) <= 14


def test_short_reason_strips_urls_and_source_mark():
    why, todo = tg.short_reason("Компания выплатила купон. Источник: https://e-disclosure.ru/x?id=1")
    assert why == "Компания выплатила купон."
    assert "http" not in why and todo == ""


def test_short_reason_splits_todo_and_capitalizes():
    why, todo = tg.short_reason("Рейтинг снизили. Что делать: проверить лимиты по бумаге. Потом ничего.")
    assert why == "Рейтинг снизили."
    assert todo == "Проверить лимиты по бумаге. Потом ничего."


def test_short_reason_cuts_background_and_own_papers_and_explanation():
    why, _ = tg.short_reason("Факт один. Что это значит: длинное пояснение. Фон: сырой заголовок")
    assert why == "Факт один."
    why2, _ = tg.short_reason("Факт два. Твои бумаги этого эмитента: ABC (1 шт.)")
    assert why2 == "Факт два."
    why3, _ = tg.short_reason("Ваши бумаги этого эмитента: ABC")
    assert why3 == ""


def test_short_reason_empty_and_none():
    assert tg.short_reason("") == ("", "")
    assert tg.short_reason(None) == ("", "")


def test_short_reason_takes_one_sentence_and_limits_length():
    why, _ = tg.short_reason("Первая фраза. Вторая фраза. Третья.")
    assert why == "Первая фраза."
    long = "слово " * 100
    why2, _ = tg.short_reason(long)
    assert len(why2) <= tg.MAX_WHY + 1 and why2.endswith("…")


def test_short_reason_joins_short_first_sentence_with_next():
    why, _ = tg.short_reason("Вторая производная. Цена падает уже третий день подряд.")
    assert why == "Вторая производная."  # n=1 для «почему»: берётся одна фраза


# ---------- format_idea_message ----------

def test_format_idea_message_basic_lines_for_market_idea_without_entry():
    idea = {"action": "🟢 КУПИТЬ", "name": "ОФЗ 26253", "reason": "Высокая доходность. Что делать: докупить 1 шт.",
            "source_type": "market_idea", "horizon": "до 3 месяцев", "target": "16.7"}
    text = tg.format_idea_message(idea)
    assert text.split("\n") == ["🟢 КУПИТЬ — ОФЗ 26253", "Высокая доходность.", "👉 Докупить 1 шт.",
                                "⏳ до 3 месяцев · 🎯 цель 16.7"]


def test_format_idea_message_action_already_has_name_not_repeated():
    idea = {"action": "Купить Сбербанк", "name": "Сбербанк", "reason": "Факт."}
    assert tg.format_idea_message(idea).split("\n")[0] == "Купить Сбербанк"


def test_format_idea_message_no_action_uses_name_or_ticker():
    assert tg.format_idea_message({"ticker_or_isin": "SBER"}) == "SBER"


def test_format_idea_message_skips_test_anomaly_target():
    idea = {"action": "A", "name": "N", "source_type": "market_idea", "target": "Тест аномалии"}
    assert tg.format_idea_message(idea) == "A — N"


def test_format_idea_message_target_text_cut_to_80():
    idea = {"action": "A", "name": "N", "source_type": "market_idea", "target": "слово " * 40}
    last = tg.format_idea_message(idea).split("\n")[-1]
    assert last.startswith("🎯") and len(last) <= 82


def test_format_idea_message_safety_lines_only_for_buy_and_short(monkeypatch):
    import trades
    calls = []
    monkeypatch.setattr(trades, "safety_lines", lambda price, d, st, secid=None: calls.append((price, d, st, secid)) or ["SAFE"])
    base = {"name": "N", "source_type": "market_idea", "entry_price": 100.0, "sec_type": "stock", "secid": "SBER"}
    t = tg.format_idea_message(dict(base, action="🟢 КУПИТЬ", direction=1))
    assert t.endswith("SAFE") and calls == [(100.0, 1, "stock", "SBER")]
    assert "SAFE" not in tg.format_idea_message(dict(base, action="🔴 ПРОДАТЬ", direction=-1))
    assert "SAFE" not in tg.format_idea_message(dict(base, action="🟢 КУПИТЬ", direction=1, source_type="portfolio_alert"))
    assert "SAFE" not in tg.format_idea_message(dict(base, action="🟢 КУПИТЬ", direction=1, entry_price=None))
    assert tg.format_idea_message(dict(base, action="ШОРТ", direction=-1)).endswith("SAFE")


def test_format_idea_message_direction_from_action_when_missing(monkeypatch):
    import learning
    import trades
    seen = []
    monkeypatch.setattr(trades, "safety_lines", lambda price, d, st, secid=None: seen.append(d) or ["S"])
    idea = {"action": "🟢 КУПИТЬ", "name": "N", "source_type": "market_idea", "entry_price": 50, "ticker_or_isin": "X"}
    tg.format_idea_message(idea)
    assert seen == [learning.direction_from_action("🟢 КУПИТЬ")]


# ---------- is_urgent_card / tg_allowed ----------

@pytest.mark.parametrize("sig", ["bond_offer", "div_rally", "imoex_inclusion", "imoex_exclusion_short"])
def test_urgent_signals(sig):
    assert tg.is_urgent_card({"signal_type": sig})


def test_urgent_by_default_mark_and_not_urgent_otherwise():
    assert tg.is_urgent_card({"signal_type": "issuer_news", "reason": "Эмитент не платит вовремя по купону"})
    assert tg.is_urgent_card({"signal_type": "issuer_news", "reason": f"Понизили: {tg.SHARP_MARK}"})
    assert tg.is_urgent_card({"signal_type": "rating_revoked", "reason": "Отозван. Других рейтингов нет — не докупать."})
    assert not tg.is_urgent_card({"signal_type": "rating_revoked", "reason": "Отозван. У другого агентства рейтинг остаётся."})
    assert not tg.is_urgent_card({"signal_type": "issuer_news", "reason": "Просто новость"})
    assert not tg.is_urgent_card({})


@pytest.mark.parametrize("sig", ["bond_credit_stress", "bond_exchange_flag"])
def test_site_only_signals_not_allowed(sig):
    assert not tg.tg_allowed({"signal_type": sig, "source_type": "market_idea"})


def test_tg_allowed_portfolio_bond_rules():
    base = {"source_type": "portfolio_alert", "sec_type": "bond"}
    assert tg.tg_allowed(dict(base, signal_type="bond_offer", action="Другое"))
    assert tg.tg_allowed(dict(base, signal_type="issuer_news", reason="Эмитент не платит вовремя"))
    assert tg.tg_allowed(dict(base, signal_type="issuer_news", reason="Рейтинг снизили резко: рейтинг снизили резко"))
    assert not tg.tg_allowed(dict(base, signal_type="issuer_news", reason="Обычная новость"))
    assert not tg.tg_allowed(dict(base, signal_type="bond_drop", reason="Упала"))
    assert not tg.tg_allowed(dict(base, sec_type="eurobond", signal_type="advice"))


def test_tg_allowed_non_bond_or_non_portfolio_passes():
    assert tg.tg_allowed({"source_type": "portfolio_alert", "sec_type": "stock", "signal_type": "advice"})
    assert tg.tg_allowed({"source_type": "market_idea", "sec_type": "bond", "signal_type": "advice"})


# ---------- build_digest ----------

def _card(n, reason="Факт."):
    return {"action": "A", "name": f"N{n}", "reason": reason, "signal_type": "x"}


def test_build_digest_headers_plural_and_footer():
    (text, batch), = tg.build_digest([_card(1), _card(2)])
    assert text.startswith("🤖 Агент: 2 новых карточек")
    assert text.endswith("Подробно — на сайте.") and len(batch) == 2
    (t1, _), = tg.build_digest([_card(1)])
    assert t1.startswith("🤖 Агент: 1 новая карточка")


def test_build_digest_single_urgent_has_no_header_but_footer():
    (text, _), = tg.build_digest([dict(_card(1), signal_type="div_rally")])
    assert text == "A — N1\nФакт.\n\nПодробно — на сайте."


def test_build_digest_splits_by_limit(monkeypatch):
    monkeypatch.setattr(tg, "TG_MESSAGE_LIMIT", 60)
    chunks = tg.build_digest([_card(i) for i in range(6)])
    assert len(chunks) > 1
    assert chunks[1][0].startswith("🤖 Агент (продолжение)")
    assert sum(len(b) for _, b in chunks) == 6
    assert chunks[-1][0].endswith("Подробно — на сайте.")
    assert not chunks[0][0].endswith("Подробно — на сайте.")


def test_build_digest_empty():
    assert tg.build_digest([]) == []


def test_clip_block_long_is_cut_with_note():
    out = tg._clip_block("я" * 5000)
    assert out.endswith("…\n(сообщение сокращено)") and len(out) < 3700


def test_safe_card_survives_formatter_failure(monkeypatch):
    monkeypatch.setattr(tg, "format_idea_message", lambda i: 1 / 0)
    assert tg._safe_card({"name": "Бумага"}) == "Бумага — подробности на сайте."
    assert tg._safe_card({}) == "Карточка — подробности на сайте."


# ---------- _pack_daily / build_daily ----------

def test_pack_daily_empty_and_single():
    assert tg._pack_daily([]) == []
    (text, idx), = tg._pack_daily(["один", "два"])
    assert text == "🗞 Сводка дня\n\nодин\n\nдва\n\nПодробно — на сайте." and idx == [0, 1]


def test_pack_daily_splits_and_keeps_indexes(monkeypatch):
    monkeypatch.setattr(tg, "TG_MESSAGE_LIMIT", 100)
    blocks = ["а" * 40, "б" * 40, "в" * 40]
    out = tg._pack_daily(blocks)
    assert [i for _, i in out] == [[0, 1], [2]]
    assert out[1][0].startswith("🗞 Сводка дня (продолжение)")
    assert out[1][0].endswith("Подробно — на сайте.") and not out[0][0].endswith("Подробно — на сайте.")


def test_pack_daily_oversized_single_block_still_sent(monkeypatch):
    monkeypatch.setattr(tg, "TG_MESSAGE_LIMIT", 100)
    out = tg._pack_daily(["я" * 300])
    assert len(out) == 1 and out[0][1] == [0]


def test_build_daily_cards_then_texts():
    msgs = tg.build_daily([_card(1)], ["Текст из очереди"])
    assert len(msgs) == 1
    assert msgs[0].index("N1") < msgs[0].index("Текст из очереди")


# ---------- очередь и send_daily ----------

def test_queue_text_saves_and_strips():
    assert tg.queue_text("  привет  ")
    q = db.get_state(tg.QUEUE_KEY)
    assert len(q) == 1 and q[0]["text"] == "привет" and "at" in q[0]


def test_queue_text_does_not_claim_success_when_digest_is_disabled(monkeypatch):
    monkeypatch.setattr(tg, "DAILY_DIGEST_ENABLED", False)
    assert tg.queue_text("действие") is False
    assert db.get_state(tg.QUEUE_KEY) is None


def test_send_daily_nothing_to_send():
    assert tg.send_daily([]) == (True, [])


def test_send_daily_ok_clears_queue_and_returns_cards(monkeypatch):
    sent = []
    monkeypatch.setattr(tg, "send_telegram_text", lambda t, **kw: sent.append(t) or True)
    tg.queue_text("из очереди")
    ok, cards = tg.send_daily([_card(1)])
    assert ok and len(cards) == 1 and len(sent) == 1
    assert db.get_state(tg.QUEUE_KEY) == []


def test_send_daily_partial_failure_keeps_unsent_queue(monkeypatch):
    monkeypatch.setattr(tg, "TG_MESSAGE_LIMIT", 100)
    results = iter([True, False])
    monkeypatch.setattr(tg, "send_telegram_text", lambda t, **kw: next(results))
    tg.queue_text("а" * 60)   # блок 0 после карточки? карточек нет: блоки = очередь
    tg.queue_text("б" * 60)
    ok, cards = tg.send_daily([])
    assert ok is False and cards == []
    rest = db.get_state(tg.QUEUE_KEY)
    assert [q["text"] for q in rest] == ["б" * 60]


def test_send_daily_failed_card_not_reported_as_sent(monkeypatch):
    monkeypatch.setattr(tg, "send_telegram_text", lambda t, **kw: False)
    tg.queue_text("останется")
    ok, cards = tg.send_daily([_card(1)])
    assert not ok and cards == []
    assert len(db.get_state(tg.QUEUE_KEY)) == 1


# ---------- send_telegram_text / digest ----------

def test_send_text_test_mode_without_token_returns_true():
    assert tg.send_telegram_text("привет") is True


@pytest.mark.parametrize("token", ["...", "your_token", "YOUR-BOT"])
def test_send_text_placeholder_token_is_test_mode(monkeypatch, token):
    monkeypatch.setattr(tg, "TG_BOT_TOKEN", token)
    monkeypatch.setattr(tg, "TG_CHAT_ID", "1")
    monkeypatch.setattr(tg.httpx, "Client", lambda *a, **k: (_ for _ in ()).throw(AssertionError("сеть")))
    assert tg.send_telegram_text("x") is True


def test_send_text_failure_returns_false_and_hides_token(monkeypatch, capsys):
    class Client:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def post(self, url, json=None): raise RuntimeError(f"fail {url}")

    monkeypatch.delenv("AUTEMN_TG_DRY", raising=False)
    monkeypatch.setattr(tg, "TG_BOT_TOKEN", "123456:SECRET-abc")
    monkeypatch.setattr(tg, "TG_CHAT_ID", "1")
    monkeypatch.setattr(tg.httpx, "Client", Client)
    assert tg.send_telegram_text("x") is False
    out = capsys.readouterr().out
    assert "SECRET" not in out and "***" in out


def test_send_text_dry_overrides_real_keys(monkeypatch, capsys):
    """F10: AUTEMN_TG_DRY=1 не ходит в сеть даже при настоящих ключах."""
    monkeypatch.setenv("AUTEMN_TG_DRY", "1")
    monkeypatch.setattr(tg, "TG_BOT_TOKEN", "123456:SECRET-abc")
    monkeypatch.setattr(tg, "TG_CHAT_ID", "42")
    monkeypatch.setattr(tg.httpx, "Client", lambda *a, **k: (_ for _ in ()).throw(AssertionError("сеть")))
    assert tg.send_telegram_text("сухо") is True
    assert "тестовый режим" in capsys.readouterr().out


def test_scrub_token():
    assert tg._scrub_token("url bot123:AbC-d/x", "123:AbC-d") == "url bot***/x"
    assert "AbC" not in tg._scrub_token("https://api/bot123:AbC-d/send", "")
    assert "SEC" not in tg._scrub_token("a SEC b", "SEC")


def test_send_telegram_digest_reports_delivered(monkeypatch):
    monkeypatch.setattr(tg, "TG_MESSAGE_LIMIT", 60)
    results = iter([True, False, True, True, True, True])
    monkeypatch.setattr(tg, "send_telegram_text", lambda t, **kw: next(results))
    ideas = [_card(i) for i in range(5)]
    chunks = tg.build_digest(ideas)
    assert len(chunks) >= 2
    ok, sent = tg.send_telegram_digest(ideas)
    assert ok is False
    assert len(sent) == 5 - len(chunks[1][1])
