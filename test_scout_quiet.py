"""2026-11-19 («сузить, без шума»): карточка разведки — только событие о деньгах самого эмитента, без повторов."""
from datetime import date, datetime, timedelta, timezone

import pytest

import db
import scout


@pytest.fixture(autouse=True)
def _tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "sq.db")
    db.init_db()
    yield

NOISE = [
    {"type": "court", "text": "Суд отказал в иске о компенсации морального вреда к компании"},
    {"type": "court", "text": "Эмитент выступает третьим лицом в деле о банкротстве ООО Ромашка"},
    {"type": "court", "text": "Обзор: у компании 7 арбитражных дел по данным РСБУ"},
    {"type": "rating", "text": "Эксперт РА: рейтинг BBB, прогноз стабильный"},
    {"type": "rating", "text": "АКРА подтвердило рейтинг A(RU)"},
    {"type": "issuance", "text": "Компания разместила новый выпуск облигаций"},
    {"type": "reporting", "text": "Опубликована отчётность по РСБУ за 9 месяцев"},
]
MONEY = [
    {"type": "rating", "text": "АКРА понизило кредитный рейтинг до BBB+(RU)"},
    {"type": "rating", "text": "Эксперт РА изменило прогноз на негативный"},
    {"type": "rating", "text": "НКР отозвало рейтинг"},
    {"type": "default", "text": "Эмитент допустил технический дефолт по купону"},
    {"type": "bankruptcy", "text": "Суд принял заявление о банкротстве эмитента"},
    {"type": "restructuring", "text": "Эмитент объявил реструктуризацию долга"},
]


@pytest.mark.parametrize("event", NOISE)
def test_noise_is_quiet(event):
    assert not scout._is_serious(event)


@pytest.mark.parametrize("event", MONEY)
def test_money_events_are_serious(event):
    assert scout._is_serious(event)


def test_frequency_constants():
    assert scout.RISKY_EVERY_DAYS == 5 and scout.NORMAL_EVERY_DAYS == 7 and scout.WATCH_EVERY_DAYS == 2


def _run(monkeypatch, ask_result, portfolio):
    queue = [{**e, "key": k} for k, e in scout.issuers(portfolio).items()]
    monkeypatch.setattr(scout, "watch_queue", lambda *a, **k: queue)
    monkeypatch.setattr(scout, "due_queue", lambda *a, **k: [])
    monkeypatch.setattr(scout, "ask", lambda issuer, day: ask_result)
    monkeypatch.setattr(scout, "verify_event", lambda e, i, d: "ok")
    monkeypatch.setattr(scout, "_llm_available", lambda *args: True)
    return scout.run_scout(portfolio, force=True)


def test_urals_downgrade_card_and_polyplast_not_repeated(monkeypatch):
    day = (date.today() - timedelta(days=2)).isoformat()
    db.set_state(scout.CARDED_KEY, {})
    portfolio = [{"isin": "QUIET00001", "name": "Полипл2Б11", "sec_type": "bond", "value_rub": 5000, "live_price": 95.0}]
    ev = {"date": day, "type": "rating", "text": "НКР понизило рейтинг Полипласт до BBB+", "url": "https://example.org"}
    res = {"severity": "warning", "summary": "Понижение.", "events": [ev]}
    assert _run(monkeypatch, res, portfolio) == 1
    # то же событие при следующей проверке — карточки нет, даже если прошла неделя
    assert _run(monkeypatch, res, portfolio) == 0
    assert scout._event_id("ПОЛИПЛАСТ", ev) in db.get_state(scout.CARDED_KEY)
    # новое событие (другая дата) — снова карточка
    ev2 = {**ev, "date": (date.today() - timedelta(days=1)).isoformat(), "text": "АКРА понизило рейтинг Полипласт до BB"}
    # …но тот же вид события с другой датой в течение 10 дней — повтор (источники путают даты)
    assert _run(monkeypatch, {**res, "events": [ev2]}, portfolio) == 0


# ---------------------------------------------------------------------------
# Carbon P1.3, п.3: ограничение роста agent_state (scout_carded_events, scout_any:*)
# ---------------------------------------------------------------------------


def test_carded_events_pruned_by_age_keeps_fresh(monkeypatch):
    """Ключ карточки старше CARDED_TTL_DAYS исчезает из кэша, свежие (и только что добавленные) остаются."""
    old_day = (date.today() - timedelta(days=scout.CARDED_TTL_DAYS + 10)).isoformat()
    fresh_day = (date.today() - timedelta(days=2)).isoformat()
    db.set_state(scout.CARDED_KEY, {
        f"ИКС|downgrade|{old_day}": old_day,
        f"ИКС|downgrade|{fresh_day}": fresh_day,
    })
    portfolio = [{"isin": "QUIET00003", "name": "Полипл2Б11", "sec_type": "bond", "value_rub": 5000, "live_price": 95.0}]
    ev = {"date": fresh_day, "type": "rating", "text": "НКР понизило рейтинг Полипласт до BBB+", "url": "https://example.org"}
    res = {"severity": "warning", "summary": "Понижение.", "events": [ev]}
    assert _run(monkeypatch, res, portfolio) == 1
    saved = db.get_state(scout.CARDED_KEY)
    assert f"ИКС|downgrade|{old_day}" not in saved
    assert f"ИКС|downgrade|{fresh_day}" in saved
    assert scout._event_id("ПОЛИПЛАСТ", ev) in saved


def test_carded_events_trimmed_even_without_new_card(monkeypatch):
    """Без нового события старые ключи кэша всё равно вычищаются (ленивое сжатие agent_state)."""
    old_day = (date.today() - timedelta(days=scout.CARDED_TTL_DAYS + 10)).isoformat()
    fresh_day = (date.today() - timedelta(days=2)).isoformat()
    ev = {"date": fresh_day, "type": "rating", "text": "НКР понизило рейтинг Полипласт до BBB+", "url": "https://example.org"}
    eid = scout._event_id("ПОЛИПЛАСТ", ev)
    db.set_state(scout.CARDED_KEY, {f"СТАРЫЙ|downgrade|{old_day}": old_day, eid: fresh_day})
    portfolio = [{"isin": "QUIET00003", "name": "Полипл2Б11", "sec_type": "bond", "value_rub": 5000, "live_price": 95.0}]
    res = {"severity": "warning", "summary": "Понижение.", "events": [ev]}
    assert _run(monkeypatch, res, portfolio) == 0   # событие уже в кэше → карточки нет
    saved = db.get_state(scout.CARDED_KEY)
    assert f"СТАРЫЙ|downgrade|{old_day}" not in saved   # старый ключ вычищен даже без новой карточки
    assert eid in saved


def test_scout_any_old_key_pruned_new_kept(monkeypatch):
    """check_issuer удаляет старые scout_any:* (по updated_at), свежие ключи не теряет."""
    import llm_usage

    today = date.today()
    old_ts = (datetime.now(timezone.utc) - timedelta(days=scout.ANY_ISSUER_PRUNE_DAYS + 10)).isoformat(timespec="seconds")
    orig_now = db._now
    monkeypatch.setattr(db, "_now", lambda: old_ts)
    db.set_state("scout_any:OLD", {"checked": (today - timedelta(days=40)).isoformat(), "result": {"red": True, "flags": [], "summary": ""}})
    monkeypatch.setattr(db, "_now", orig_now)
    db.set_state("scout_any:NEW", {"checked": today.isoformat(), "result": {"red": False, "flags": [], "summary": ""}})

    monkeypatch.setattr(scout, "_llm_available", lambda *args: True)
    monkeypatch.setattr(llm_usage, "skip_if_budget_exceeded", lambda: False)
    monkeypatch.setattr(scout, "_call_llm_json", lambda *args, **kwargs: {"flags": [], "summary": ""})

    result = scout.check_issuer("НОВЫЙ")
    assert result == {"red": False, "flags": [], "summary": ""}
    assert db.get_state("scout_any:OLD") is None
    assert db.get_state("scout_any:NEW") is not None
    assert db.get_state("scout_any:НОВЫЙ") is not None  # новый ключ check_issuer записан


def test_prune_state_escapes_underscore_and_percent(monkeypatch):
    """`_`/`%` в префиксе — литералы, а не wildcard LIKE: scoutXany: не должен матчить scout_any:."""
    old_ts = (datetime.now(timezone.utc) - timedelta(days=100)).isoformat(timespec="seconds")
    monkeypatch.setattr(db, "_now", lambda: old_ts)
    db.set_state("scoutXany:FAKE", {"checked": "2020-01-01"})
    db.set_state("scout_any:REAL", {"checked": "2020-01-01"})
    cutoff = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
    db.prune_state("scout_any:", cutoff)
    assert db.get_state("scoutXany:FAKE") is not None   # префикс не совпадает — не удалён
    assert db.get_state("scout_any:REAL") is None       # совпал — удалён


def test_noise_event_makes_no_card(monkeypatch):
    day = (date.today() - timedelta(days=1)).isoformat()
    portfolio = [{"isin": "QUIET00002", "name": "Ромашка П01", "sec_type": "bond", "value_rub": 5000, "live_price": 99.0}]
    db.set_state(scout.CARDED_KEY, {})
    res = {"severity": "warning", "summary": "Шум.", "events": [{**NOISE[2], "date": day}]}
    assert _run(monkeypatch, res, portfolio) == 0


@pytest.mark.parametrize("text,typ", [
    ("Эмитент не выплатил купон по выпуску с поручительством", "other"),
    ("Купон не был выплачен в срок", "other"),
    ("Эмитент не исполнил обязательства по оферте", "default"),
    ("Контрагент подал заявление о банкротстве эмитента", "court"),
    ("Введено конкурсное производство", "court"),
    ("АКРА поставило рейтинг на пересмотр", "rating"),
    ("Эмитент объявил о технической просрочке выплаты", "other"),
])
def test_real_trouble_not_lost(text, typ):
    assert scout._is_serious({"type": typ, "text": text})


@pytest.mark.parametrize("text,typ", [
    ("АКРА подтвердило рейтинг, несмотря на снижение выручки", "rating"),
    ("Неисполнения обязательств не выявлено, отсутствует просрочка", "other"),
    ("Заявление о банкротстве дочерней компании", "court"),
])
def test_more_noise(text, typ):
    assert not scout._is_serious({"type": typ, "text": text})


def test_unpaid_coupon_is_urgent_in_hint():
    hint = scout.plain_hint({"type": "other", "text": "Компания не выплатила купон"}, 80.0)
    assert scout.DEFAULT_MARK in hint
    hint2 = scout.plain_hint({"type": "restructuring", "text": "Реструктуризация после дефолта по купону"}, 80.0)
    assert scout.DEFAULT_MARK in hint2


def test_rating_review_hint_is_neutral():
    for text in (
        "АКРА поставило рейтинг на пересмотр",
        "Эксперт РА изменило прогноз на негативный",
        "АКРА снизило прогноз по рейтингу BB+ до негативного",
    ):
        hint = scout.plain_hint({"type": "rating", "text": text})
        assert "менее надёжной" not in hint
        assert "назначен пересмотр рейтинга" in hint
    down = scout.plain_hint({"type": "rating", "text": "НКР понизило рейтинг до A"})
    assert "агентство считает компанию менее надёжной" in down
    down_and_outlook = scout.plain_hint({"type": "rating", "text": "Снижение кредитного рейтинга и негативный прогноз"})
    assert "агентство считает компанию менее надёжной" in down_and_outlook


def test_drop_detective_dangerous_cause_creates_sell_card_and_respects_daily_budget(monkeypatch):
    import default_risk as dr
    import dossier
    import llm_usage
    today = date(2026, 11, 25)
    item = {"isin": "DET001", "secid": "DET001", "name": "Полипл2Б11", "sec_type": "bond",
            "live_price": 86.0, "emitter_id": "EDET1"}
    monkeypatch.setattr(llm_usage, "budget_exceeded", lambda: False)
    calls = []

    def fake_check(issuer, today=None, force=False):
        calls.append(issuer)
        return {
            "red": True,
            "flags": [{"type": "nonpayment", "date": "2026-11-24", "text": "Эмитент не выплатил купон по выпуску", "url": "https://example.org/n1"}],
            "summary": "Неплатёж по купону.",
        }

    verify_calls = []
    # Пункт 5 (P1.3 фаза B): перед карточкой «Продать» источник проверяется через verify_event.
    monkeypatch.setattr(scout, "verify_event", lambda *a, **k: verify_calls.append(a) or "ok")
    monkeypatch.setattr(scout, "check_issuer", fake_check)
    res = scout.investigate_drop(item, "признак №9", today=today)
    assert res["status"] == "sell_card" and res["created"] is True
    # verify_event спросили ровно один раз — про главный флаг и с его URL/фактом
    assert verify_calls == [(
        {"date": "2026-11-24", "text": "Эмитент не выплатил купон по выпуску", "url": "https://example.org/n1"},
        scout._detective_query(item),
        today,
    )]
    vis = [c for c in db.get_visible_cards() if c["isin"] == "DET001"]
    assert len(vis) == 1 and vis[0]["action"] == scout.ACTION_DETECTIVE_SELL
    assert "не выплатил купон" in vis[0]["reason"]

    # Эмитент с подтверждённой опасной причиной тоже в тихом карандаше: другие выпуски
    # того же эмитента не должны попадать в новые покупки (пункт 4, P1.3 фаза B).
    t = dr.tainted_issuers(today)
    assert "DET001" in t["isins"] and "EDET1" in t["emitter_ids"]
    # В деле эмитента нет противоречия: причина подтверждена, а не «не найдено».
    lines = dossier.build(item, parts=("detective",), today=today)
    assert len(lines) == 1 and "подтверждена опасная причина" in lines[0]

    # Повторно в те же сутки не зовёт check_issuer
    assert scout.investigate_drop(item, "правило 13б", today=today)["status"] == "cooldown"
    assert len(calls) == 1
    # cooldown доходит до выхода раньше проверки источника
    assert len(verify_calls) == 1

    # Превышен суточный бюджет нейросетей — не зовёт check_issuer
    monkeypatch.setattr(llm_usage, "budget_exceeded", lambda: True)
    item2 = {"isin": "DET002", "secid": "DET002", "name": "Эталон 1Р", "sec_type": "bond", "live_price": 88.0}
    assert scout.investigate_drop(item2, "признак №5", today=today)["status"] == "budget_exceeded"
    assert len(calls) == 1
    # budget_exceeded тоже выходит до verify_event
    assert len(verify_calls) == 1
    assert dr.tainted_issuers(today)["isins"] == set() or "DET002" not in dr.tainted_issuers(today)["isins"]


def test_drop_detective_unverified_stale_source_does_not_create_sell_card(monkeypatch):
    """Пункт 5 (P1.3 фаза B), негативный A: источник не подтвердил факт (stale) — «Продать» не создаём."""
    import default_risk as dr
    import llm_usage

    today = date(2026, 11, 25)
    monkeypatch.setattr(llm_usage, "budget_exceeded", lambda: False)
    item = {"isin": "DETSTALE01", "secid": "DETSTALE01", "name": "Старая новость 1Р",
            "sec_type": "bond", "live_price": 87.0, "emitter_id": "ESTALE1"}
    monkeypatch.setattr(scout, "check_issuer", lambda *a, **k: {
        "red": True,
        "flags": [{"type": "nonpayment", "date": "2026-11-24",
                   "text": "Эмитент не выплатил купон по выпуску", "url": "https://example.org/old"}],
        "summary": "Неплатёж по купону.",
    })
    calls = []
    monkeypatch.setattr(scout, "verify_event", lambda e, i, d: calls.append((e, i, d)) or "stale")

    res = scout.investigate_drop(item, "признак №9", today=today)

    assert res["status"] == "unverified_tainted" and res["status"] != "sell_card"
    assert res["summary"] == "Эмитент не выплатил купон по выпуску"
    # verify_event вызван про главный флаг — с его датой, фактом и URL источника
    assert calls == [(
        {"date": "2026-11-24", "text": "Эмитент не выплатил купон по выпуску",
         "url": "https://example.org/old"},
        scout._detective_query(item),
        today,
    )]
    # Карточки «Продать» нет в видимых карточках
    assert [c for c in db.get_visible_cards() if c["isin"] == "DETSTALE01"] == []
    # Эмитент всё равно в тихом карандаше — новые покупки его выпусков заблокированы
    t = dr.tainted_issuers(today)
    assert "DETSTALE01" in t["isins"] and "ESTALE1" in t["emitter_ids"]


def test_drop_detective_unverified_unknown_source_does_not_create_sell_card(monkeypatch):
    """Пункт 5 (P1.3 фаза B), негативный B: source unknown / нет URL — «Продать» не создаём."""
    import default_risk as dr
    import llm_usage

    today = date(2026, 11, 25)
    monkeypatch.setattr(llm_usage, "budget_exceeded", lambda: False)

    # B1: URL есть, но страницу/дату подтвердить не удалось
    item = {"isin": "DETUNK01", "secid": "DETUNK01", "name": "Неизвестный источник 1Р",
            "sec_type": "bond", "live_price": 85.0, "emitter_id": "EUNK1"}
    monkeypatch.setattr(scout, "check_issuer", lambda *a, **k: {
        "red": True,
        "flags": [{"type": "nonpayment", "date": "2026-11-24",
                   "text": "Эмитент не выплатил купон по выпуску", "url": "https://example.org/broken"}],
        "summary": "Неплатёж по купону.",
    })
    monkeypatch.setattr(scout, "verify_event", lambda *a, **k: "unknown")

    res = scout.investigate_drop(item, "признак №5", today=today)
    assert res["status"] == "unverified_tainted" and res["status"] != "sell_card"
    assert [c for c in db.get_visible_cards() if c["isin"] == "DETUNK01"] == []
    t = dr.tainted_issuers(today)
    assert "DETUNK01" in t["isins"] and "EUNK1" in t["emitter_ids"]

    # B2: у флага вообще нет URL — verify_event даже не зовём, источник считается неподтверждённым
    seen = []
    monkeypatch.setattr(scout, "verify_event", lambda *a, **k: seen.append(a) or "ok")
    item2 = {"isin": "DETNOURL01", "secid": "DETNOURL01", "name": "Без URL 1Р",
             "sec_type": "bond", "live_price": 89.0, "emitter_id": "ENOURL1"}
    monkeypatch.setattr(scout, "check_issuer", lambda *a, **k: {
        "red": True,
        "flags": [{"type": "downgrade", "date": "2026-11-24",
                   "text": "АКРА понизило рейтинг до BB"}],
        "summary": "Понижение рейтинга.",
    })

    res2 = scout.investigate_drop(item2, "признак №9", today=today)
    assert res2["status"] == "unverified_tainted" and res2["status"] != "sell_card"
    assert seen == []
    assert [c for c in db.get_visible_cards() if c["isin"] == "DETNOURL01"] == []
    t2 = dr.tainted_issuers(today)
    assert "DETNOURL01" in t2["isins"] and "ENOURL1" in t2["emitter_ids"]


def test_drop_detective_no_danger_stays_quiet_in_tainted_and_dossier(monkeypatch):
    import default_risk as dr
    import dossier
    import llm_usage

    today = date(2026, 11, 25)
    monkeypatch.setattr(llm_usage, "budget_exceeded", lambda: False)
    db.save_rating("DET003", "A", "АКРА A, НКР A")
    item = {"isin": "DET003", "secid": "DET003", "name": "Сибирь 1Р", "sec_type": "bond", "live_price": 91.0, "emitter_id": "EDET3"}

    # Отзыв рейтинга при наличии второго действующего рейтинга (АКРА A остаётся) — не опасная причина
    monkeypatch.setattr(scout, "check_issuer", lambda *a, **k: {
        "red": True,
        "flags": [{"type": "rating", "date": "2026-11-24", "text": "НКР отозвало рейтинг по инициативе эмитента"}],
        "summary": "НКР отозвало второй рейтинг, АКРА A сохраняется.",
    })
    res = scout.investigate_drop(item, "признак №9", today=today)
    assert res["status"] == "quiet_tainted"
    # Карточку пользователю не шлём
    assert [c for c in db.get_visible_cards() if c["isin"] == "DET003"] == []
    # Эмитент остаётся в тихом карандаше tainted и в деле эмитента
    t = dr.tainted_issuers(today)
    assert "EDET3" in t["emitter_ids"] and "DET003" in t["isins"]
    lines = dossier.build(item, parts=("detective",), today=today)
    assert len(lines) == 1 and "Детектив просадки" in lines[0] and "тихий карандаш" in lines[0]


def test_is_dangerous_flag_dismissed_bankruptcy_not_dangerous():
    assert scout.is_dangerous_flag({"type": "bankruptcy_claim", "text": "Суд отказал в иске о банкротстве эмитента"}) == (False, "other")
    assert scout.is_dangerous_flag({"type": "bankruptcy", "text": "Суд прекратил дело о банкротстве"}) == (False, "other")
    assert scout.is_dangerous_flag({"type": "bankruptcy_claim", "text": "Подан иск о банкротстве эмитента"}) == (True, "bankruptcy")
    assert scout.is_dangerous_flag({"type": "account_freeze", "text": "Арест счетов эмитента"}) == (True, "bankruptcy")


def test_is_dangerous_flag_distinguishes_ordinary_claims_from_bankruptcy_and_frozen_accounts():
    assert scout.is_dangerous_flag({"type": "court", "text": "Суд принял иск к эмитенту о взыскании долга"}) == (False, "other")
    assert scout.is_dangerous_flag({"type": "court", "text": "Суд принял иск о банкротстве эмитента"}) == (True, "bankruptcy")
    assert scout.is_dangerous_flag({"type": "court", "text": "Суд одобрил арест банковских счетов эмитента"}) == (True, "bankruptcy")


@pytest.mark.parametrize("text", [
    "Эмитент выступает как истец по делу о взыскании долга",
    "Компания подала иск к подрядчику",
    "Эмитент взыскивает задолженность с контрагента",
    "Эмитент обратился в суд с иском к ООО Должник",
])
def test_is_dangerous_flag_ignores_plaintiff_cases(text):
    assert scout.is_dangerous_flag({"type": "court", "text": text}) == (False, "other")
    assert scout.is_dangerous_flag({"type": "bankruptcy_claim", "text": text}) == (False, "other")


def test_is_dangerous_flag_rating_revoked_requires_negative_reason(monkeypatch):
    import default_risk as dr
    import llm_usage

    assert scout.is_dangerous_flag({"type": "rating_revoked", "text": "НКР отозвало рейтинг по истечении срока"})[0] is False
    assert scout.is_dangerous_flag({"type": "rating_revoked", "text": "НКР отозвало рейтинг из-за недостаточности информации"}) == (True, "rating_revoked")
    assert scout.is_dangerous_flag({"type": "rating_revoked", "text": "АКРА отозвало рейтинг из-за отказа от предоставления данных"}) == (True, "rating_revoked")

    today = date(2026, 11, 25)
    monkeypatch.setattr(llm_usage, "budget_exceeded", lambda: False)
    item = {"isin": "DETREV01", "secid": "DETREV01", "name": "Отзыв 1Р", "sec_type": "bond", "live_price": 90.0, "emitter_id": "EREV1"}
    monkeypatch.setattr(scout, "check_issuer", lambda *a, **k: {
        "red": True,
        "flags": [{"type": "rating_revoked", "date": "2026-11-24", "text": "НКР отозвало рейтинг"}],
        "summary": "НКР отозвало рейтинг без указания негативных причин.",
    })
    res = scout.investigate_drop(item, "признак №9", today=today)
    assert res["status"] == "quiet_tainted"
    assert [c for c in db.get_visible_cards() if c["isin"] == "DETREV01"] == []
    assert "EREV1" in dr.tainted_issuers(today)["emitter_ids"]


def test_date_next_to_fact_handles_missing_or_invalid_date():
    assert scout.date_next_to_fact("Эмитент не выплатил купон", {"text": "не выплатил купон"}) is False
    assert scout.date_next_to_fact("Эмитент не выплатил купон", {"date": None, "text": "не выплатил купон"}) is False
    assert scout.date_next_to_fact("Эмитент не выплатил купон", {"date": "2026-02-30", "text": "не выплатил купон"}) is False

