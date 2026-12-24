"""Рейтинги и ликвидность облигаций. Рейтинги — со страницы бумаги на corpbonds.ru (АКРА, Эксперт РА, НКР, НРА):
сайты самих агентств доступны с сервера не все. Если агентства расходятся, берём самый низкий рейтинг.
Средний оборот — с Московской биржи."""
from __future__ import annotations

import html
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from functools import partial, wraps
from typing import Any

import httpx

import db
from moex_client import get_bond_turnover

BOND_PAGE = "https://corpbonds.ru/bond/{isin}"
MAX_AGE = timedelta(days=7)
PAUSE_SECONDS = 1.5  # чужой сайт: не торопимся
AGENCIES = ("АКРА", "Эксперт РА", "НКР", "НРА")
SCALE = ("AAA", "AA+", "AA", "AA-", "A+", "A", "A-", "BBB+", "BBB", "BBB-", "BB+", "BB", "BB-",
         "B+", "B", "B-", "CCC", "CC", "C", "RD", "D")
_RATING_RE = re.compile(rf"({'|'.join(AGENCIES)})\s+(?:ru)?([A-DR]{{1,3}}[+\-−]?)(?![A-Za-z])")


def is_low(rating: str) -> bool:
    """Ниже A−: заметно выше шанс дефолта."""
    return rating in SCALE and SCALE.index(rating) > SCALE.index("A-")


def is_junk(rating: str) -> bool:
    """BB+ и ниже (спекулятивная шкала)."""
    return rating in SCALE and SCALE.index(rating) >= SCALE.index("BB+")


def _plain(page: str) -> str:
    """Единократная очистка HTML-страницы для всех проверок рейтинга."""
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", page)))


def parse(page: str, *, text: str | None = None) -> dict[str, str]:
    """Рейтинги по агентствам из блока «Кредитный рейтинг» страницы бумаги."""
    text = _plain(page) if text is None else text
    start = text.find("Кредитный рейтинг")
    if start < 0:
        return {}
    block = text[start:start + 500]
    found = {}
    for match in _RATING_RE.finditer(block):
        agency, raw_rating = match.groups()
        rating = raw_rating.replace("−", "-")
        status = block[match.end():]
        if rating in SCALE and not re.match(r"\s*[:(—-]?\s*(?:отозван|снят)\b", status, re.I):
            found.setdefault(agency, rating)
    return found


def has_block(page: str, *, text: str | None = None) -> bool:
    """На странице есть блок «Кредитный рейтинг» (даже пустой). Нет блока — сбой разбора, а не отзыв рейтинга."""
    text = _plain(page) if text is None else text
    return "Кредитный рейтинг" in text


_RAW_RE = re.compile(rf"({'|'.join(AGENCIES)})\s+(?:ru)?([A-DR][A-Za-z]{{0,3}}[+\-−]?)(?![A-Za-z])")


def unrecognized(page: str, *, text: str | None = None) -> list[str]:
    """Оценки агентств, похожие на рейтинг, но не из шкалы (подбор облигаций: такую бумагу исключаем)."""
    text = _plain(page) if text is None else text
    start = text.find("Кредитный рейтинг")
    if start < 0:
        return []
    return [f"{a} {r}" for a, r in _RAW_RE.findall(text[start:start + 500]) if r.replace("−", "-") not in SCALE]


def lowest(by_agency: dict[str, str]) -> str | None:
    valid = [r for r in by_agency.values() if r in SCALE]
    return max(valid, key=SCALE.index, default=None)


SUSPECT_MAX_AGE = timedelta(days=21)  # прежний рейтинг не старше этого срока при пропавшем блоке — не затираем


def _block_vanished(page: str, row: dict[str, Any] | None, now: datetime, *, text: str | None = None) -> bool:
    """На странице нет слов «Кредитный рейтинг», а известный свежий рейтинг есть: вёрстка сменилась или заглушка."""
    text = _plain(page) if text is None else text
    if "Кредитный рейтинг" in text:
        return False
    if not row or not row.get("rating"):
        return False
    try:
        return now - datetime.fromisoformat(row["updated_at"]) <= SUSPECT_MAX_AGE
    except (TypeError, ValueError):
        return False


SUSPECT_MASS = 3  # столько «пустых/не узнанных» страниц за прогон — это сбой разбора, а не отзывы рейтингов


def _suspect(page: str, row: dict[str, Any] | None, *, text: str | None = None) -> bool:
    """Страница, на которой прежний рейтинг НЕ подтверждается: блок «Кредитный рейтинг» есть, а рейтингов не разобрано,
    или есть оценка не из шкалы. Если прежнего рейтинга не было, защищать нечего — не подозрительна."""
    if not row or not row.get("rating"):
        return False
    text = _plain(page) if text is None else text
    return (not parse(page, text=text) and has_block(page, text=text)) or bool(unrecognized(page, text=text))


def _alive(page: str, *, text: str | None = None) -> bool:
    """Страница разобрана с рейтингом (хотя бы одна оценка из шкалы, непонятных нет): вёрстка жива."""
    text = _plain(page) if text is None else text
    return bool(parse(page, text=text)) and not unrecognized(page, text=text)


def _fresh_known(row: dict[str, Any], now: datetime) -> bool:
    try:
        return now - datetime.fromisoformat(row["updated_at"]) <= SUSPECT_MAX_AGE
    except (TypeError, ValueError, KeyError):
        return False


def _layout_alive(client: httpx.Client, known: dict[str, dict[str, Any]], now: datetime, exclude: set[str],
                  pause: float) -> bool:
    """Контрольная страница: одна бумага со свежим известным рейтингом (не из сомнительных). Разобралась с рейтингом — вёрстка жива."""
    candidates = [(row["updated_at"], isin) for isin, row in known.items()
                  if isin not in exclude and row.get("rating") and _fresh_known(row, now)]
    if not candidates:
        return False
    isin = max(candidates)[1]
    time.sleep(pause)
    try:
        response = client.get(BOND_PAGE.format(isin=isin))
    except Exception as exc:  # noqa: BLE001
        print(f"[ratings] контрольная страница {isin}: {exc}")
        return False
    return response.status_code == 200 and _alive(response.text)


def _settle(client: httpx.Client, suspects: list[tuple[str, Any]], alive: int, known: dict[str, dict[str, Any]],
            now: datetime, pause: float) -> int:
    """Сомнительные страницы прогона (isin, save) сохраняем только если это не сбой разбора:
    ≥3 за прогон — сбой, прежние рейтинги остаются; меньше — отзыв подтверждается, когда в этом же прогоне
    хотя бы одна другая страница разобрана с рейтингом, а если таких нет — когда разобралась контрольная страница.
    Возвращает, сколько сохранено."""
    if not suspects:
        return 0
    names = ", ".join(i for i, _ in suspects)
    if len(suspects) >= SUSPECT_MASS:
        _guard("suspect", f"{len(suspects)} страниц без разобранного рейтинга", key="mass")
        print(f"[ratings] ВНИМАНИЕ: на {len(suspects)} страницах блок рейтинга пуст или не разобран — прежние рейтинги "
              f"оставлены, возможно, сайт сменил вёрстку ({names})")
        return 0
    if not alive and not _layout_alive(client, known, now, {i for i, _ in suspects}, pause):
        print(f"[ratings] ВНИМАНИЕ: рейтинг не разобран ({names}), ни одной разобранной страницы для сверки нет — "
              "прежние рейтинги оставлены, возможно, сайт сменил вёрстку")
        return 0
    saved = 0
    for isin, save in suspects:
        try:
            save()
            saved += 1
        except Exception as exc:  # noqa: BLE001
            print(f"[ratings] {isin}: {exc}")
    return saved


def _needs_update(isin: str, known: dict[str, dict[str, Any]], now: datetime) -> bool:
    row = known.get(isin)
    if not row or row.get("avg_turnover_rub") is None:
        return True
    try:  # свой срок у оборота: ночное обновление рейтинга его не отодвигает
        return now - datetime.fromisoformat(row["turnover_at"] or row["updated_at"]) > MAX_AGE
    except (TypeError, ValueError, KeyError):
        return True


NIGHTLY_AGE = timedelta(hours=12)  # рейтинг бумаг портфеля перечитываем каждую ночь (обороты — раз в MAX_AGE)


def _rating_stale(isin: str, known: dict[str, dict[str, Any]], now: datetime) -> bool:
    row = known.get(isin)
    if not row:
        return True
    try:
        return now - datetime.fromisoformat(row["updated_at"]) > NIGHTLY_AGE
    except (TypeError, ValueError):
        return True


def _steps_dropped(old_details: str | None, new_details: str | None) -> int:
    """На сколько ступеней рейтинг упал у самого «просевшего» агентства, названного в обеих записях."""
    old, new = db._agency_ratings(old_details), db._agency_ratings(new_details)
    return max((SCALE.index(new[a]) - SCALE.index(old[a]) for a in old
                if a in new and old[a] in SCALE and new[a] in SCALE), default=0)


def _skip_alert(isin: str) -> bool:
    """Бумаги «держу после дефолта» и уже в дефолте — тревогу о рейтинге не создаём."""
    return isin.upper() in db.get_held_bonds() or db.is_defaulted_bond(isin)


def _alert_card(item: dict[str, Any], action: str, reason: str, signal_type: str) -> dict[str, Any]:
    price = item.get("live_price") or item.get("report_price")
    return {"ticker_or_isin": item.get("isin"), "isin": item.get("isin"), "secid": item.get("secid"), "sec_type": "bond",
            "name": item.get("name"), "action": action, "reason": reason,
            "entry_price": float(price) if price not in (None, "") else None, "signal_type": signal_type}


RATING_ALERT_OUTCOMES_KEY = "ratings:alert_outcomes"
RATING_ALERT_OUTCOMES_LIMIT = 200


def _format_steps(steps: int) -> str:
    if steps > 0:
        return f"−{steps} ст."
    if steps < 0:
        return f"+{abs(steps)} ст."
    return "0 ст."


def explain_downgrade(
    prev_details: str | None,
    new_details: str | None,
    *,
    isin: str | None = None,
    check_skip: bool = False,
) -> dict[str, Any]:
    """Разбирает запись понижения рейтинга: агентства, число ступеней, изменение худшего рейтинга,
    прохождение порога срочности и точную причину отсутствия тревоги."""
    old_map = db._agency_ratings(prev_details)
    new_map = db._agency_ratings(new_details)
    agency_changes: list[dict[str, Any]] = []
    for agency, old_r in old_map.items():
        new_r = new_map.get(agency)
        if not new_r or old_r not in SCALE or new_r not in SCALE or new_r == old_r:
            continue
        steps = SCALE.index(new_r) - SCALE.index(old_r)
        agency_changes.append({
            "agency": agency,
            "old": old_r,
            "new": new_r,
            "steps": steps,
            "label": f"{agency} {old_r} → {new_r} ({_format_steps(steps)})",
        })
    downgraded_agencies = [c for c in agency_changes if c["steps"] > 0]
    worst_old = lowest(old_map)
    worst_new = lowest(new_map)
    worst_steps = (
        SCALE.index(worst_new) - SCALE.index(worst_old)
        if worst_old and worst_new
        else 0
    )
    low = bool(worst_new and is_low(worst_new))

    skip_code: str | None = None
    skip_reason: str | None = None
    if not downgraded_agencies:
        skip_code = "no_common_agency_downgrade"
        skip_reason = "нет снижения ни у одного общего агентства"
    elif not worst_old or not worst_new or worst_steps <= 0:
        skip_code = "worst_unchanged"
        changed_txt = "; ".join(c["label"] for c in downgraded_agencies)
        skip_reason = (
            f"худший рейтинг не ухудшился ({worst_old or '—'} → {worst_new or '—'}); "
            f"изменение другого агентства: {changed_txt}"
        )
    elif not (low or worst_steps >= 2):
        skip_code = "below_threshold"
        skip_reason = (
            f"порог тревоги не достигнут: худший рейтинг {worst_old} → {worst_new} "
            f"({_format_steps(worst_steps)}), остаётся не ниже A−"
        )
    elif check_skip and isin and _skip_alert(isin):
        skip_code = "held_or_defaulted"
        skip_reason = "бумага в дефолте или помечена «держу после дефолта»"

    return {
        "should_alert": skip_code is None,
        "skip_code": skip_code,
        "skip_reason": skip_reason,
        "worst_old": worst_old,
        "worst_new": worst_new,
        "worst_steps": worst_steps,
        "is_low": low,
        "agency_changes": agency_changes,
        "downgraded_agencies": downgraded_agencies,
        "summary": "; ".join(c["label"] for c in agency_changes) or (new_details or ""),
    }


def alert_downgrade(item: dict[str, Any], prev: dict[str, Any] | None, rating: str | None, details: str | None) -> bool:
    """Понижение рейтинга бумаги портфеля: если худший рейтинг стал хуже и новый ниже A− либо упал на 2+ ступени —
    карточка тревоги (срочная, в Telegram). Бумаги «держу после дефолта» и с ценой < 25% — без карточки.
    True — карточка создана. Вызывается из alert_pending по записи истории (не теряется при сбое)."""
    isin = item.get("isin")
    if not prev or not isin:
        return False
    info = explain_downgrade(prev.get("details"), details, isin=isin, check_skip=True)
    if not info["should_alert"]:
        return False
    from tg_notifier import SHARP_MARK
    name = item.get("name") or isin
    low = info["is_low"]
    worst_old, worst_new, worst_steps = info["worst_old"], info["worst_new"], info["worst_steps"]
    todo = ("бумага теперь ниже A− — по правилу проекта «на вылет»: продать в ближайшие дни и не докупать"
            if low else "не докупать и присмотреться: рейтинг упал сразу на две ступени")
    detail_part = info["summary"] or (details or "")
    reason = (f"{name}: {SHARP_MARK}. Было {worst_old} → стало {worst_new} ({_format_steps(worst_steps)}; "
              f"{detail_part}). Что делать: {todo}.")
    import learning
    card = _alert_card(item, "🚨 Эмитент: рейтинг снизили", reason, "rating_downgrade")
    return learning.save_idea(card, "portfolio_alert") is not None


def _is_fresh_rating(row: dict[str, Any] | None, now: datetime) -> bool:
    if not row:
        return False
    try:
        dt = datetime.fromisoformat(str(row["updated_at"]))
    except (TypeError, ValueError, KeyError):
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return now - dt <= ALERT_LOOKBACK


def _other_good_ratings(
    isin: str,
    item: dict[str, Any],
    old_details: str | None = None,
) -> tuple[list[str], list[str]]:
    """Ищет действующие (<= ALERT_LOOKBACK) рейтинги других агентств по этому выпуску (bond_ratings.details)
    или у других бумаг того же эмитента, исключая отозвавшее агентство. Возвращает (рейтинги >= A-, рейтинги < A-)."""
    now = datetime.now(timezone.utc)
    all_ratings = db.get_ratings()
    by_upper = {k.upper(): v for k, v in all_ratings.items()}
    key = isin.upper()
    cur_row = by_upper.get(key)
    old_agencies = set(db._agency_ratings(old_details).keys())
    cur_agencies = (
        set(db._agency_ratings((cur_row or {}).get("details")).keys())
        if _is_fresh_rating(cur_row, now)
        else set()
    )
    diff = old_agencies - cur_agencies
    revoked_agencies = diff if diff else old_agencies

    good: list[str] = []
    low: list[str] = []

    def _collect(row: dict[str, Any] | None) -> None:
        if not row or not _is_fresh_rating(row, now):
            return
        parsed = db._agency_ratings(row.get("details"))
        if parsed:
            for agency, rating in parsed.items():
                if agency in revoked_agencies or rating not in SCALE:
                    continue
                label = f"{agency} {rating}"
                (low if is_low(rating) else good).append(label)
            return
        if revoked_agencies:
            return
        r = row.get("rating")
        if r in SCALE:
            (low if is_low(r) else good).append(r)

    _collect(cur_row)

    emitters = db.get_emitter_ids()
    my_eid = emitters.get(key)
    other_isins: set[str] = set()
    if my_eid:
        for k, eid in emitters.items():
            if eid == my_eid and k != key and k in by_upper:
                other_isins.add(k)
    try:
        from agent_brain import issuer_aliases
        my_aliases = issuer_aliases(item.get("name"))
        my_alias = my_aliases[0] if my_aliases else None
    except Exception:  # noqa: BLE001
        my_alias = None
    if my_alias:
        for p in db.get_portfolio():
            p_isin = str(p.get("isin") or "").upper()
            if not p_isin or p_isin == key:
                continue
            p_eid = emitters.get(p_isin)
            if my_eid and p_eid and p_eid != my_eid:
                continue
            p_aliases = issuer_aliases(p.get("name"))
            if p_aliases and p_aliases[0] == my_alias:
                other_isins.add(p_isin)

    for other_isin in sorted(other_isins):
        _collect(by_upper.get(other_isin))

    return list(dict.fromkeys(good)), list(dict.fromkeys(low))


def alert_revoked(item: dict[str, Any], old_rating: str | None, old_details: str | None) -> bool:
    """Рейтинг отозван (блок на странице есть, рейтингов нет, а прежний был): карточка на сайт и в сводку дня,
    не срочная. Проверяет оставшиеся рейтинги у других агентств по выпуску/эмитенту. True — карточка создана."""
    isin = item.get("isin")
    if not isin or _skip_alert(isin):
        return False
    name = item.get("name") or isin
    was = f" (было {old_details or old_rating})" if (old_details or old_rating) else ""
    good, low = _other_good_ratings(isin, item, old_details=old_details)
    from tg_notifier import REVOKED_ACTION_MARK
    if good:
        conclusion = (f"У другого агентства остаётся рейтинг ({', '.join(good)}) — "
                      "обычно компания отказывается от второго рейтинга ради экономии, делать ничего не нужно.")
    elif low:
        conclusion = (f"Других рейтингов уровня A− и выше нет (остаётся {', '.join(low)}) — "
                      f"{REVOKED_ACTION_MARK}, если отзыв из-за нехватки информации.")
    else:
        conclusion = f"Других рейтингов нет — {REVOKED_ACTION_MARK}, если отзыв из-за нехватки информации."
    reason = f"{name}: рейтинг отозван{was}. {conclusion}"
    import learning
    card = _alert_card(item, "⚠️ Эмитент: рейтинг отозван", reason, "rating_revoked")
    return learning.save_idea(card, "portfolio_alert") is not None


ALERT_LOOKBACK = timedelta(days=30)  # старые записи истории для купленной позже бумаги тревогой не поднимаем


def _record_alert_outcome(entry: dict[str, Any]) -> None:
    """Сохраняет итог обработки записи истории рейтингов (различает «обработано» и «показано»)."""
    try:
        change_id = str(entry["change_id"])

        def _apply(raw: Any) -> tuple[dict[str, Any], bool]:
            data = dict(raw) if isinstance(raw, dict) else {}
            data[change_id] = dict(entry)
            if len(data) > RATING_ALERT_OUTCOMES_LIMIT:
                keys = sorted(data.keys(), key=lambda k: int(k) if k.isdigit() else 0)
                for old_k in keys[:-RATING_ALERT_OUTCOMES_LIMIT]:
                    data.pop(old_k, None)
            return data, True

        db.update_state(RATING_ALERT_OUTCOMES_KEY, _apply, default={})
    except Exception:  # noqa: BLE001
        pass


def get_alert_outcomes() -> dict[str, dict[str, Any]]:
    """Журнал решений по обработанным записям bond_rating_changes: обработано vs показано и причина."""
    raw = db.get_state(RATING_ALERT_OUTCOMES_KEY)
    return dict(raw) if isinstance(raw, dict) else {}


def describe_rating_change(
    row: dict[str, Any],
    *,
    outcomes: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Человекочитаемое и машинное описание строки bond_rating_changes:
    агентство, ступени, обработано vs показано и причина отсутствия тревоги."""
    change_id = row.get("id")
    isin = str(row.get("isin") or "").upper()
    kind = "revoked" if row.get("new_rating") is None else "downgrade"
    processed = bool(row.get("alerted"))
    outcome_map = outcomes if outcomes is not None else get_alert_outcomes()
    saved = outcome_map.get(str(change_id)) if change_id is not None else None

    if kind == "downgrade":
        info = explain_downgrade(row.get("old_details"), row.get("new_details"), isin=isin, check_skip=False)
    else:
        info = {
            "should_alert": True,
            "skip_code": None,
            "skip_reason": None,
            "worst_old": row.get("old_rating"),
            "worst_new": None,
            "worst_steps": 0,
            "agency_changes": [],
            "summary": row.get("old_details") or row.get("old_rating") or "",
        }

    if processed and saved is not None:
        shown: bool | None = bool(saved.get("shown"))
        status = str(saved.get("status") or ("shown" if shown else "suppressed"))
        skip_reason = saved.get("skip_reason")
    elif not processed:
        shown = False
        status = "pending"
        skip_reason = info["skip_reason"]
    elif kind == "downgrade" and not info["should_alert"]:
        shown = False
        status = "suppressed"
        skip_reason = info["skip_reason"]
    else:
        shown = None
        status = "processed_unknown"
        skip_reason = None

    return {
        "change_id": change_id,
        "isin": isin,
        "changed_at": row.get("changed_at"),
        "kind": kind,
        "processed": processed,
        "shown": shown,
        "status": status,
        "skip_reason": skip_reason,
        "worst_old": info["worst_old"],
        "worst_new": info["worst_new"],
        "worst_steps": info["worst_steps"],
        "agency_changes": info["agency_changes"],
        "summary": info["summary"],
    }


def process_pending_alerts(portfolio: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Обрабатывает необработанные записи истории рейтингов по бумагам портфеля.
    Возвращает структурированный отчёт по каждой обработанной записи (processed vs shown + причина)."""
    since = (datetime.now(timezone.utc) - ALERT_LOOKBACK).isoformat()
    try:
        rows = db.get_unalerted_rating_changes(since)
        if not rows:
            return []
        items = {str(i.get("isin") or "").upper(): i for i in (portfolio if portfolio is not None else db.get_portfolio())
                 if i.get("sec_type") in ("bond", "eurobond")}
    except Exception as exc:  # noqa: BLE001
        print(f"[ratings] тревоги по истории рейтингов: {exc}")
        return []
    results: list[dict[str, Any]] = []
    for row in rows:
        isin = str(row["isin"]).upper()
        item = items.get(isin)
        if not item:
            continue
        try:
            processed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            if row.get("new_rating") is None:
                if _skip_alert(isin):
                    made = False
                    status = "suppressed"
                    skip_reason = "бумага в дефолте или помечена «держу после дефолта»"
                else:
                    made = alert_revoked(item, row.get("old_rating"), row.get("old_details"))
                    status = "shown" if made else "duplicate"
                    skip_reason = None if made else "карточка не создана (дубль или фильтр)"
                entry: dict[str, Any] = {
                    "change_id": row["id"],
                    "isin": isin,
                    "kind": "revoked",
                    "processed": True,
                    "shown": bool(made),
                    "status": status,
                    "skip_reason": skip_reason,
                    "worst_old": row.get("old_rating"),
                    "worst_new": None,
                    "worst_steps": 0,
                    "agency_changes": [],
                    "summary": row.get("old_details") or row.get("old_rating") or "",
                    "processed_at": processed_at,
                }
            else:
                info = explain_downgrade(row.get("old_details"), row.get("new_details"), isin=isin, check_skip=True)
                if not info["should_alert"]:
                    made = False
                    status = "suppressed"
                    skip_reason = info["skip_reason"]
                    print(f"[ratings] {isin}: снижение обработано без тревоги ({info['summary']}) — {skip_reason}")
                else:
                    made = alert_downgrade(item, {"rating": row.get("old_rating"), "details": row.get("old_details")},
                                           row.get("new_rating"), row.get("new_details"))
                    status = "shown" if made else "duplicate"
                    skip_reason = None if made else "карточка не создана (дубль или фильтр)"
                entry = {
                    "change_id": row["id"],
                    "isin": isin,
                    "kind": "downgrade",
                    "processed": True,
                    "shown": bool(made),
                    "status": status,
                    "skip_reason": skip_reason,
                    "worst_old": info["worst_old"],
                    "worst_new": info["worst_new"],
                    "worst_steps": info["worst_steps"],
                    "agency_changes": info["agency_changes"],
                    "summary": info["summary"],
                    "processed_at": processed_at,
                }
            db.mark_rating_change_alerted(row["id"])
            _record_alert_outcome(entry)
            results.append(entry)
        except Exception as exc:  # noqa: BLE001
            print(f"[ratings] {row.get('isin')}: тревога не создана, повторим: {exc}")
    return results


def alert_pending(portfolio: list[dict[str, Any]] | None = None) -> int:
    """Тревоги из ещё не отработанных записей истории рейтингов по бумагам портфеля. Запись помечается
    только после того, как карточка создана (или решено, что она не нужна): сбой не теряет тревогу.
    Возвращает число реально показанных (созданных) карточек."""
    return sum(1 for entry in process_pending_alerts(portfolio) if entry["shown"])


def _guard(kind: str, why: str = "", key: str | None = None) -> None:
    """Отметка сторожу данных (data_guard); его сбой обновлению не мешает."""
    try:
        import data_guard
        args = ["corpbonds"] + ([why] if kind != "ok" else [])
        getattr(data_guard, kind)(*args, **({"key": key} if key else {}))
    except Exception:  # noqa: BLE001
        pass


def _corpbonds_bad() -> bool:
    """True, если data_guard сообщает о сбое или активном подозрении по corpbonds."""
    try:
        import data_guard
        return data_guard.is_bad("corpbonds")
    except Exception:  # noqa: BLE001
        return False


def _finish_rating_batch(client: httpx.Client, suspects: list[tuple[str, Any]],
                         expired_no_block: list[tuple[str, Any]], vanished: int,
                         alive: int, known: dict[str, dict[str, Any]], now: datetime, pause: float) -> int:
    affected = len(suspects) + len(expired_no_block) + vanished
    if affected >= SUSPECT_MASS:
        _guard("suspect", f"блок рейтинга пропал/не разобран на {affected} страницах", key="mass")
        print(f"[ratings] ВНИМАНИЕ: сбой разбора/блока рейтинга на {affected} страницах — прежние рейтинги сохранены, возможно, сайт сменил вёрстку")
        return 0
    if affected == 0 and alive:
        _guard("ok", key="mass")
    saved_suspects = _settle(client, suspects, alive, known, now, pause)
    if not expired_no_block:
        return saved_suspects
    if _corpbonds_bad() or vanished or suspects:
        names = ", ".join(i for i, _ in expired_no_block)
        print(f"[ratings] ВНИМАНИЕ: сбой/подозрение по corpbonds — старые рейтинги заморожены ({names})")
        return saved_suspects
    if not alive and not _layout_alive(client, known, now, {i for i, _ in expired_no_block}, pause):
        names = ", ".join(i for i, _ in expired_no_block)
        print(f"[ratings] ВНИМАНИЕ: блок рейтинга пропал ({names}), живая вёрстка не подтверждена — "
              "прежние рейтинги заморожены")
        return saved_suspects
    saved = 0
    for isin, save in expired_no_block:
        try:
            save()
            saved += 1
        except Exception as exc:  # noqa: BLE001
            print(f"[ratings] {isin}: {exc}")
    return saved + saved_suspects


_REFRESH_LOCK = threading.Lock()


def _serial_refresh(func):
    @wraps(func)
    def run(*args, **kwargs):
        with _REFRESH_LOCK:
            return func(*args, **kwargs)
    return run


@_serial_refresh
def refresh() -> int:
    """Обновляет рейтинги (каждую ночь) и обороты (раз в неделю) облигаций портфеля. Сбой по одной бумаге не мешает остальным.
    Понижение рейтинга бумаги портфеля даёт срочную карточку (alert_downgrade)."""
    known = db.get_ratings()
    now = datetime.now(timezone.utc)
    updated = 0
    vanished = 0
    alive = 0  # страниц прогона, разобранных с рейтингом (вёрстка жива)
    suspects: list[tuple[str, Any]] = []  # «блок есть, рейтингов нет / оценка не из шкалы, а прежний рейтинг был»
    expired_no_block: list[tuple[str, Any]] = []
    with httpx.Client(timeout=20, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"}) as client:
        seen = set()
        for item in db.get_portfolio():
            isin = (item.get("isin") or "").upper()
            if item.get("sec_type") not in ("bond", "eurobond") or not isin or isin in seen:
                continue
            seen.add(isin)
            is_ofz = "ОФЗ" in (item.get("name") or "").upper()  # у государства рейтинг не смотрим
            if not isin or not (_needs_update(isin, known, now) or (not is_ofz and _rating_stale(isin, known, now))):
                continue
            try:   # сбой биржи (оборот) — не сбой corpbonds: отдельный try, сторожу corpbonds не пишем
                turnover = get_bond_turnover(isin) if _needs_update(isin, known, now) else None
            except Exception as exc:  # noqa: BLE001
                print(f"[ratings] {isin}: оборот: {exc}")
                time.sleep(PAUSE_SECONDS)
                continue
            try:
                if is_ofz:
                    db.save_rating(isin, None, None, turnover)
                    updated += 1
                    continue
                response = client.get(BOND_PAGE.format(isin=isin))
                if response.status_code == 429 or response.status_code >= 500:
                    _guard("fail", f"HTTP {response.status_code}")
                elif response.status_code != 200:
                    _guard("ok")   # 404 по бумаге, которой нет на сайте, — источник жив
                if response.status_code == 200:
                    plain = _plain(response.text)
                    prev_row = known.get(isin)
                    if not has_block(response.text, text=plain) and prev_row and prev_row.get("rating"):
                        if _block_vanished(response.text, prev_row, now, text=plain) or _corpbonds_bad():
                            print(f"[ratings] {isin}: на странице нет блока рейтинга — прежний рейтинг оставлен")
                            vanished += 1
                        else:
                            save = partial(db.save_rating, isin, None, None, turnover, revoked=False)
                            expired_no_block.append((isin, save))
                    else:
                        found = parse(response.text, text=plain)
                        details = ", ".join(f"{a} {r}" for a, r in found.items()) or None
                        save = partial(db.save_rating, isin, lowest(found), details, turnover,
                                       revoked=not found and has_block(response.text, text=plain))
                        if _suspect(response.text, prev_row, text=plain):
                            suspects.append((isin, save))  # решим после прогона: отзыв или сбой разбора
                        else:
                            save()
                            updated += 1
                            alive += int(_alive(response.text, text=plain))
            except Exception as exc:  # noqa: BLE001
                _guard("fail", type(exc).__name__)
                print(f"[ratings] {isin}: {exc}")
            time.sleep(PAUSE_SECONDS)
        updated += _finish_rating_batch(client, suspects, expired_no_block, vanished, alive, known, now, PAUSE_SECONDS)
    alert_pending()
    try:
        import pit_store
        pit_store.snapshot_ratings_weekly(db.get_ratings())
    except Exception as exc:  # noqa: BLE001
        print(f"[pit_store] ratings weekly snapshot skipped: {exc}")
    return updated


CANDIDATE_MAX_AGE = timedelta(days=14)  # подбор облигаций: рейтинги кандидатов обновляем раз в две недели
CANDIDATE_PAGES_PER_RUN = 300           # первый сбор растягивается на несколько ночей


def fresh_for(isins: list[str], now: datetime | None = None) -> dict[str, dict[str, Any]]:
    """Рейтинги из кэша не старше 14 дней (строка есть, даже если рейтинга у бумаги нет: rating=None)."""
    now = now or datetime.now(timezone.utc)
    known = db.get_ratings()
    return {i: known[i] for i in isins
            if i in known and now - datetime.fromisoformat(known[i]["updated_at"]) <= CANDIDATE_MAX_AGE}


@_serial_refresh
def refresh_for(isins: list[str], max_pages: int = CANDIDATE_PAGES_PER_RUN, pause: float = PAUSE_SECONDS) -> int:
    """Рейтинги кандидатов подбора: только устаревшие или не собранные, не больше max_pages страниц за запуск.
    Продолжаемо: уже собранное лежит в bond_ratings, повторный запуск берёт следующие бумаги.
    Страницы нет (404) — сохраняем «рейтинга нет» только для бумаг без прежней оценки.
    Сбой сети — не сохраняем: спросим в следующий раз."""
    have = fresh_for(isins)
    known = db.get_ratings()
    now = datetime.now(timezone.utc)
    todo = [i for i in isins if i not in have][:max_pages]
    done = 0
    vanished = 0
    alive = 0
    suspects: list[tuple[str, Any]] = []
    expired_no_block: list[tuple[str, Any]] = []
    with httpx.Client(timeout=20, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"}) as client:
        for n, isin in enumerate(todo):
            if n:
                time.sleep(pause)
            try:
                response = client.get(BOND_PAGE.format(isin=isin))
            except httpx.HTTPError as exc:
                _guard("fail", type(exc).__name__)
                print(f"[ratings] {isin}: {exc}")
                continue
            if response.status_code == 429 or response.status_code >= 500:
                _guard("fail", f"HTTP {response.status_code}")
                print(f"[ratings] {isin}: ответ {response.status_code}")
                continue
            if response.status_code == 404:
                _guard("ok")
                if (known.get(isin) or {}).get("rating"):
                    print(f"[ratings] {isin}: страница не найдена, прежний рейтинг сохранён")
                    continue
                db.save_rating(isin, None, None)
            elif response.status_code == 200:
                plain = _plain(response.text)
                prev_row = known.get(isin)
                if not has_block(response.text, text=plain) and prev_row and prev_row.get("rating"):
                    if _block_vanished(response.text, prev_row, now, text=plain) or _corpbonds_bad():
                        print(f"[ratings] {isin}: на странице нет блока рейтинга — прежний рейтинг оставлен")
                        vanished += 1
                    else:
                        save = partial(db.save_rating, isin, None, None)
                        expired_no_block.append((isin, save))
                    continue
                found, odd = parse(response.text, text=plain), unrecognized(response.text, text=plain)
                details = ", ".join(f"{a} {r}" for a, r in found.items()) or None
                if odd:  # оценку одного из агентств не узнали — «самый низкий» неизвестен
                    save = partial(db.save_rating, isin, None, f"не распознано: {', '.join(odd)}" + (f"; {details}" if details else ""))
                else:
                    save = partial(db.save_rating, isin, lowest(found), details, revoked=not found and has_block(response.text, text=plain))
                if _suspect(response.text, prev_row, text=plain):
                    suspects.append((isin, save))  # решим после прогона: отзыв или сбой разбора
                    continue
                save()
                alive += int(_alive(response.text, text=plain))
            else:
                _guard("ok")
                print(f"[ratings] {isin}: ответ {response.status_code}")
                continue
            done += 1
        done += _finish_rating_batch(client, suspects, expired_no_block, vanished, alive, known, now, pause)
    alert_pending()
    return done
