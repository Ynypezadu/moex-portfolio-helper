"""Telegram-уведомления для идей агента."""
from __future__ import annotations

import hashlib
import os
import re
import threading
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from dotenv import load_dotenv

load_dotenv()

TG_BOT_TOKEN = os.getenv("TG_BOT_TOKEN")
TG_CHAT_ID = os.getenv("TG_CHAT_ID")


_URL = re.compile(r"\s*(Источник:\s*)?https?://\S+")
_SENT = re.compile(r"(?<=[.!?])\s+(?=[А-ЯЁA-Z«\"0-9])")
MAX_WHY = 160
MAX_TODO = 160


def _cut(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip(",;:—- ") + "…"


def _sentences(text: str, n: int, limit: int) -> str:
    parts = [x for x in _SENT.split(text.strip()) if x]
    out = ""
    for part in parts[:n]:
        if out and len(out) >= 60 and len(out) + len(part) + 1 > limit:
            break  # короткую первую фразу («Вторая производная…») дополняем следующей, даже если обрежется
        out = f"{out} {part}".strip()
    return _cut(out or text, limit)


def short_reason(reason: str) -> tuple[str, str]:
    """Из полного текста карточки (он остаётся на сайте) — суть одной фразой и «что делать».
    Убираем ссылки, пометки об источнике, «Фон» из сырых заголовков и пояснение «Что это значит»."""
    text = _URL.sub("", reason or "")
    text = text.replace("(источник проверить не удалось)", "").replace("(не удалось проверить)", "")
    text = re.sub(r"^\s*\d{2}\.\d{2}:\s*", "", text)
    text = re.split(r"\s*Фон:", text, maxsplit=1)[0]
    text = re.split(r"\s*(?:Твои|Ваши) бумаги этого эмитента:", text, maxsplit=1)[0]
    todo = ""
    m = re.search(r"Что делать:\s*(.+)$", text, re.S)
    if m:
        todo = _sentences(m.group(1), 2, MAX_TODO)
        todo = todo[:1].upper() + todo[1:]
        text = text[:m.start()]
    text = re.split(r"\s*Что это значит:", text, maxsplit=1)[0]
    text = re.sub(r"\s+", " ", text).strip()
    return _sentences(text, 1, MAX_WHY), todo


def format_idea_message(idea: dict[str, Any]) -> str:
    """Короткая карточка для телефона: что, почему одной фразой, что сделать, срок — 2–4 строки.
    Пустые поля не выводим. Подробности — на сайте."""
    action = (idea.get("action") or "").strip()
    name = idea.get("name") or idea.get("ticker_or_isin") or ""
    from plain_text import human_reason
    why, todo = short_reason(human_reason(idea.get("reason")))
    # нейросеть иногда пишет действие целой фразой с названием бумаги — тогда не повторяем имя
    lines = [action if action and name and name in action else (f"{action} — {name}" if action else name)]
    if why:
        lines.append(why)
    if todo:
        lines.append(f"👉 {todo}")
    tail = []
    if idea.get("source_type") == "market_idea":  # у карточек по портфелю хвост ⏳/🎯 — шум
        if (idea.get("horizon") or "").strip():
            tail.append(f"⏳ {idea['horizon'].strip()}")
        target = (idea.get("target") or "").strip()
        if target and target.lower() not in ("тест аномалии",):
            if re.fullmatch(r"[\d.,\s]+", target):
                target = f"цель {target}"
            tail.append(f"🎯 {_cut(target, 80)}")
    if tail:
        lines.append(" · ".join(tail))
    lines.extend(_safety_lines(idea))
    return "\n".join(lines)


def _safety_lines(idea: dict[str, Any]) -> list[str]:
    """Сигнал «купить» или «шорт»: сколько штук на 10 тыс. ₽ и стоп-заявка (предохранитель)."""
    if idea.get("source_type") != "market_idea" or not idea.get("entry_price"):
        return []
    import learning  # здесь: tg_notifier не тянет базу при простом импорте
    import trades
    action = (idea.get("action") or "").upper()
    if "КУПИТЬ" not in action and "ШОРТ" not in action:
        return []  # «продать / сократить» — не вход в сделку, стоп-заявка не нужна
    direction = idea.get("direction") or learning.direction_from_action(idea.get("action"))
    if not direction:
        return []
    return trades.safety_lines(float(idea["entry_price"]), direction, idea.get("sec_type"),
                               secid=idea.get("secid") or idea.get("ticker_or_isin"))


TG_MESSAGE_LIMIT = 3800  # у Telegram предел 4096 символов, оставляем запас
QUEUE_LOCK = threading.Lock()  # очередь «сводки дня»: чтение-изменение-запись без гонок
_DELIVERY_LOCK = threading.Lock()
DELIVERY_LOG_KEY = "tg_delivery_log"
DELIVERY_LOG_KEEP = 50
DEFAULT_RETRY_AFTER_SEC = 60
QUEUE_TTL_HOURS = 48  # J10: просроченные сообщения очереди не уходят при обратном включении сводки


def _clip_block(block: str) -> str:
    """Слишком длинный блок обрезаем, чтобы он не блокировал всю сводку (предел Telegram 4096)."""
    limit = TG_MESSAGE_LIMIT - 200 if TG_MESSAGE_LIMIT > 400 else TG_MESSAGE_LIMIT  # малый предел — только в тестах
    if len(block) <= limit:
        return block
    return block[:limit] + "…\n(сообщение сокращено)"


def _safe_card(idea: dict[str, Any]) -> str:
    """Карточка для сводки; сбой форматирования одной карточки не роняет остальные."""
    try:
        return format_idea_message(idea)
    except Exception as exc:  # noqa: BLE001
        print(f"[tg_notifier] карточка не отформатирована: {exc}")
        return f"{idea.get('name') or idea.get('ticker_or_isin') or 'Карточка'} — подробности на сайте."


def build_digest(ideas: list[dict[str, Any]]) -> list[tuple[str, list[dict[str, Any]]]]:
    """Собирает идеи в одно сообщение-сводку (или несколько, если не влезает)."""
    if len(ideas) == 1 and is_urgent_card(ideas[0]):
        return [(_clip_block(_safe_card(ideas[0])) + "\n\nПодробно — на сайте.", list(ideas))]
    header = f"🤖 Агент: {len(ideas)} {'новая карточка' if len(ideas) == 1 else 'новых карточек'}"
    chunks: list[tuple[str, list[dict[str, Any]]]] = []
    text, batch = header, []
    for idea in ideas:
        block = _clip_block(_safe_card(idea))
        if batch and len(text) + len(block) + 2 > TG_MESSAGE_LIMIT:
            chunks.append((text, batch))
            text, batch = "🤖 Агент (продолжение)", []
        text += "\n\n" + block
        batch.append(idea)
    if batch:
        chunks.append((text + "\n\nПодробно — на сайте.", batch))
    return chunks


def send_telegram_digest(ideas: list[dict[str, Any]]) -> tuple[bool, list[dict[str, Any]]]:
    """Отправляет идеи сводкой. Возвращает (всё ли ушло, какие идеи доставлены)."""
    import db

    remaining = [i for i in ideas if not db.archived_instrument(i)]
    sent: list[dict[str, Any]] = []
    failed = False
    while remaining:
        text, batch = build_digest(remaining)[0]
        if sent or failed:   # не первая пачка — «продолжение», а не новый счёт карточек
            lines = text.split("\n\n", 1)
            if lines[0].startswith("🤖 Агент:"):
                text = "🤖 Агент (продолжение)" + ("\n\n" + lines[1] if len(lines) > 1 else "")
        batch_ids = {_idea_key(i) for i in batch}
        if send_telegram_text(text):
            sent.extend(batch)
        else:
            failed = True
        remaining = [i for i in remaining if _idea_key(i) not in batch_ids]
    return not failed, sent


def _idea_key(idea: dict[str, Any]) -> Any:
    """Карточку сравниваем по id (словари с одинаковым текстом — разные карточки); нет id — по самому объекту."""
    return idea.get("id") if idea.get("id") is not None else ("obj", id(idea))


def _scrub_token(text: str, token: str = "") -> str:
    """Вырезает ключ бота из текста ошибки (httpx пишет в неё адрес с ключом)."""
    token = (token or "").strip()
    if token:
        text = text.replace(token, "***")
    return re.sub(r"bot\d+:[\w-]+", "bot***", text)


def configured() -> bool:
    """Ключи бота на месте (не пустые и не заглушки из .env.example)."""
    token = (TG_BOT_TOKEN or "").strip()
    chat_id = (TG_CHAT_ID or "").strip()
    return all(value and "..." not in value and "your" not in value.lower() for value in (token, chat_id))


def _record_delivery(entry: dict[str, Any]) -> None:
    """Пишет итог попытки отправки (включая отказ, лимит, неизвестный таймаут) в agent_state['tg_delivery_log']."""
    try:
        import db
        with _DELIVERY_LOCK:
            rows = list(db.get_state(DELIVERY_LOG_KEY) or [])
            rows.append(entry)
            db.set_state(DELIVERY_LOG_KEY, rows[-DELIVERY_LOG_KEEP:])
    except Exception:  # noqa: BLE001 — диагностика не должна мешать отправке или тестам без схемы
        pass


def delivery_log() -> list[dict[str, Any]]:
    import db
    return list(db.get_state(DELIVERY_LOG_KEY) or [])


def last_delivery_result() -> dict[str, Any] | None:
    rows = delivery_log()
    return rows[-1] if rows else None


def _parse_retry_after(response: Any) -> int:
    headers = getattr(response, "headers", None) or {}
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if raw is not None:
        try:
            sec = int(float(str(raw).strip()))
            if sec > 0:
                return sec
        except (TypeError, ValueError):
            pass
    try:
        body = response.json()
        sec = int((body.get("parameters") or {}).get("retry_after") or 0)
        if sec > 0:
            return sec
    except Exception:  # noqa: BLE001
        pass
    return DEFAULT_RETRY_AFTER_SEC


def _classify_send_error(exc: Exception, now: datetime) -> tuple[str, bool, bool, int | None, str | None]:
    """Разделяет неизвестный исход (таймаут после отправки), временный сбой, лимит 429 и ошибку настройки."""
    if isinstance(exc, httpx.HTTPStatusError):
        resp = getattr(exc, "response", None)
        code = getattr(resp, "status_code", None)
        if code == 429:
            delay = _parse_retry_after(resp)
            return "rate_limited", False, True, 429, (now + timedelta(seconds=delay)).isoformat(timespec="seconds")
        if code in (400, 401, 403, 404):
            return "config_error", False, False, code, None
        if isinstance(code, int) and code >= 500:
            return ("transport_error", False, True, code,
                    (now + timedelta(seconds=DEFAULT_RETRY_AFTER_SEC)).isoformat(timespec="seconds"))
        return "transport_error", False, False, code, None
    if isinstance(exc, (httpx.ConnectTimeout, httpx.ConnectError, httpx.ProxyError)):
        return ("transport_error", False, True, None,
                (now + timedelta(seconds=DEFAULT_RETRY_AFTER_SEC)).isoformat(timespec="seconds"))
    if isinstance(exc, (httpx.TimeoutException, httpx.RemoteProtocolError, httpx.ReadError)):
        # Запрос мог уже дойти до Telegram: исход неизвестен, слепой повтор опасен дублем.
        return "unknown", True, False, None, None
    if isinstance(exc, (httpx.TransportError, OSError)):
        return ("transport_error", False, True, None,
                (now + timedelta(seconds=DEFAULT_RETRY_AFTER_SEC)).isoformat(timespec="seconds"))
    return "transport_error", False, False, None, None


def send_telegram_result(
    text: str,
    *,
    event_id: str | None = None,
    ttl_seconds: int | None = None,
) -> dict[str, Any]:
    """Отправка с явным структурированным итогом: sent / unknown / transport_error / rate_limited / config_error /
    not_configured / dry_run."""
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat(timespec="seconds")
    eid = event_id or hashlib.sha256((text or "").encode("utf-8", errors="ignore")).hexdigest()[:24]
    expires_at = (now + timedelta(seconds=ttl_seconds)).isoformat(timespec="seconds") if ttl_seconds else None

    def _result(
        status: str,
        ok: bool,
        *,
        uncertain: bool = False,
        retryable: bool = False,
        next_retry_at: str | None = None,
        http_status: int | None = None,
        detail: str | None = None,
        record: bool = True,
    ) -> dict[str, Any]:
        entry = {
            "event_id": eid,
            "status": status,
            "ok": ok,
            "uncertain": uncertain,
            "retryable": retryable,
            "attempt_at": now_iso,
            "next_retry_at": next_retry_at,
            "expires_at": expires_at,
            "http_status": http_status,
            "detail": detail,
        }
        if record:
            _record_delivery(entry)
        return entry

    if not (text or "").strip():
        return _result("empty", True, record=False)
    token = (TG_BOT_TOKEN or "").strip()
    chat_id = (TG_CHAT_ID or "").strip()
    # F10: dry-режим всегда выше HTTP — даже если ключи заданы (тесты/smoke на боевом .env)
    if os.getenv("AUTEMN_TG_DRY") == "1":
        print(f"[tg_notifier] (тестовый режим) {text}")
        return _result("dry_run", True, record=False)
    if not configured():
        print("[tg_notifier] Telegram не настроен — сообщение не отправлено")
        return _result("not_configured", False, detail="не заданы TG_BOT_TOKEN/TG_CHAT_ID")
    # После таймаута чтения Telegram мог принять сообщение. Не повторяем немедленно
    # и не объявляем его доставленным. Для 429 учитываем Retry-After.
    try:
        prev = next((row for row in reversed(delivery_log()) if row.get("event_id") == eid), None)
        if prev and prev.get("status") in ("unknown", "rate_limited"):
            until = (datetime.fromisoformat(prev["next_retry_at"]) if prev.get("next_retry_at")
                     else datetime.fromisoformat(prev["attempt_at"]) + timedelta(minutes=5))
            if now < until:
                return prev
    except Exception:  # noqa: BLE001 — сбой диагностического журнала не блокирует отправку
        pass
    try:
        with httpx.Client(timeout=30.0) as client:
            r = client.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
            )
            r.raise_for_status()
        _log_sent(text)
        return _result("sent", True, http_status=getattr(r, "status_code", 200))
    except Exception as exc:  # noqa: BLE001
        clean = _scrub_token(str(exc), token)
        print(f"[tg_notifier] send failed: {clean}")
        status, uncertain, retryable, code, next_retry = _classify_send_error(exc, now)
        return _result(
            status,
            False,
            uncertain=uncertain,
            retryable=retryable,
            next_retry_at=next_retry,
            http_status=code,
            detail=clean[:300],
        )


def send_telegram_text(text: str) -> bool:
    """Короткое сообщение в Telegram. Пустое не шлём."""
    return bool(send_telegram_result(text)["ok"])


def _log_sent(text: str) -> None:
    """Пишет отправленное в журнал tg_log; сбой записи отправке не мешает."""
    try:
        import db
        db.log_tg(text)
    except Exception as exc:  # noqa: BLE001
        print(f"[tg_notifier] tg_log failed: {exc}")


# ---------------------------------------------------------------------------
# Одна сводка в день (решение пользователя 09.11): несрочное копится и уходит одним сообщением в 16:00 МСК.
# Сразу — только то, где действие нужно сегодня: неплатёж, оферта, ралли и индекс Мосбиржи
# («сегодня до закрытия»), убыток по шорту (риск без предела) и сбой самого агента.
# ---------------------------------------------------------------------------
DAILY_DIGEST_ENABLED = False
QUEUE_KEY = "tg_queue"
URGENT_SIGNALS = {"bond_offer", "div_rally", "imoex_inclusion", "imoex_exclusion_short", "rating_downgrade"}
DEFAULT_MARK = "не платит вовремя"  # текст scout.plain_hint для неплатежа


SHARP_MARK = "рейтинг снизили резко"  # текст scout.plain_hint для резкого снижения рейтинга (scout.SHARP_MARK)
DETECTIVE_SELL_ACTION = "🔴 Продать"   # карточка детектива просадки (scout.ACTION_DETECTIVE_SELL)
REVOKED_ACTION_MARK = "не докупать; продать"  # маркер отзыва рейтинга без адекватного второго (ratings.alert_revoked)
# Только на сайте (12.11, этап 0): кредитный стресс — «повод присмотреться», а присматривать пользователь не будет.
# Вместо сообщения эмитент попадает под строгий присмотр разведки (scout.watch_queue)
SITE_ONLY_SIGNALS = {"bond_credit_stress", "bond_exchange_flag"}  # + отметка биржи, стоявшая с первой проверки


def is_urgent_card(idea: dict[str, Any]) -> bool:
    reason = idea.get("reason") or ""
    sig = idea.get("signal_type")
    if sig in URGENT_SIGNALS or DEFAULT_MARK in reason:
        return True
    if sig == "issuer_news" and (SHARP_MARK in reason or (idea.get("action") or "").strip() == DETECTIVE_SELL_ACTION):
        return True
    if sig == "rating_revoked" and (REVOKED_ACTION_MARK in reason or "Других рейтингов нет" in reason):
        return True
    return False


def tg_allowed(idea: dict[str, Any]) -> bool:
    """Можно ли карточку слать в Telegram. По облигациям портфеля — только факт с действием:
    неплатёж, резкое снижение рейтинга, оферта, продажа детектива просадки, отзыв последнего приемлемого рейтинга.
    Остальное (стресс, дневное падение, спокойный отзыв, советы) — только на сайте."""
    import db
    if db.archived_instrument(idea) or idea.get("signal_type") in SITE_ONLY_SIGNALS:
        return False
    if idea.get("signal_type") == "bond_offer":
        from offers import LEGACY_CHOOSE, STAGE_DEADLINE, STAGE_DISPUTED, STAGE_PUT, STAGE_WAIT, deadline_alert_allowed
        if idea.get("action") == STAGE_DEADLINE:
            return deadline_alert_allowed(idea)
        if idea.get("action") in (STAGE_WAIT, LEGACY_CHOOSE, STAGE_DISPUTED):
            return False
        if idea.get("action") == STAGE_PUT:
            from datetime import datetime
            from calendar_utils import today_msk

            cutoff = re.search(r"Окно по данным [^\n]+? до (\d{2}\.\d{2}\.\d{4})\.", idea.get("reason") or "")
            if not cutoff:
                return False
            try:
                # В последний день публичная дата не подтверждает текущее время приёма у брокера.
                if today_msk() >= datetime.strptime(cutoff.group(1), "%d.%m.%Y").date():
                    return False
            except ValueError:
                return False
    if idea.get("source_type") != "portfolio_alert" or idea.get("sec_type") not in ("bond", "eurobond"):
        return True
    if idea.get("signal_type") in ("bond_offer", "rating_downgrade"):
        return True
    reason = idea.get("reason") or ""
    if idea.get("signal_type") == "rating_revoked":
        return REVOKED_ACTION_MARK in reason or "Других рейтингов нет" in reason
    return idea.get("signal_type") == "issuer_news" and (
        DEFAULT_MARK in reason
        or SHARP_MARK in reason
        or (idea.get("action") or "").strip() == DETECTIVE_SELL_ACTION
    )


_MSK_TZ = timezone(timedelta(hours=3))


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        stamp = datetime.fromisoformat(str(raw).strip().replace(" ", "T").replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc)


def _is_trade_queue_item(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    return any(
        item.get(k) not in (None, "")
        for k in ("secid", "isin", "ticker_or_isin", "ticker", "pick_id", "idea_id")
    )


def _queue_item_codes(item: dict[str, Any], alias_guard: Any) -> set[str]:
    codes = set(alias_guard.expand_codes(item))
    if codes:
        return codes
    import db
    try:
        if item.get("pick_id") is not None:
            pick = db.get_bond_pick(int(item["pick_id"]))
            if pick:
                codes.update(alias_guard.expand_codes(pick))
        if item.get("idea_id") is not None:
            idea = db.get_idea(int(item["idea_id"]))
            if idea:
                codes.update(alias_guard.expand_codes(idea))
    except Exception:  # noqa: BLE001
        pass
    return codes


def _capture_queue_context(item: dict[str, Any], alias_guard: Any) -> None:
    """Фиксирует поколение портфеля и ссылки на активный подбор/идею при постановке торгового совета в очередь."""
    import db
    import signal_guard

    aid = item.get("account_id")
    side = item.get("side")
    try:
        if aid:
            item["account_gen"] = int(db.get_state(f"portfolio_generation:{aid}") or 0)
        else:
            item["portfolio_gen"] = int(db.get_state("portfolio_generation") or 0)
        exp_codes = _queue_item_codes(item, alias_guard)
        with db.get_conn() as conn:
            item["max_pick_id"] = int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM bond_picks").fetchone()[0])
            item["max_idea_id"] = int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM sent_ideas").fetchone()[0])
            if item.get("pick_id") is None and exp_codes and side in (-1, 1):
                kinds = ("pick", "week", "showcase") if side == 1 else ("swap",)
                params: list[Any] = list(kinds)
                sql = (
                    f"SELECT id, isin, secid FROM bond_picks "
                    f"WHERE status = 'shown' AND kind IN ({','.join('?' * len(kinds))})"
                )
                if aid:
                    sql += " AND account_id = ?"
                    params.append(aid)
                sql += " ORDER BY id DESC"
                for row in conn.execute(sql, params).fetchall():
                    if alias_guard.expand_codes(dict(row)) & exp_codes:
                        item["tracked_pick_id"] = int(row["id"])
                        break
            if item.get("idea_id") is not None:
                row = conn.execute("SELECT action FROM sent_ideas WHERE id = ?", (int(item["idea_id"]),)).fetchone()
                if row and row["action"] and not item.get("action"):
                    item["tracked_idea_action"] = row["action"]
            elif exp_codes and side in (-1, 1):
                for row in conn.execute(
                    "SELECT id, isin, secid, ticker_or_isin, action, direction FROM sent_ideas "
                    "WHERE COALESCE(is_hidden, 0) = 0 "
                    "AND source_type IN ('portfolio_alert', 'market_idea') "
                    "ORDER BY id DESC LIMIT 50"
                ).fetchall():
                    rd = dict(row)
                    if (alias_guard.expand_codes(rd) & exp_codes) and signal_guard.direction(rd) == side:
                        item["tracked_idea_id"] = int(rd["id"])
                        if rd.get("action") and not item.get("action"):
                            item["tracked_idea_action"] = rd["action"]
                        break
    except Exception:  # noqa: BLE001
        pass


def _is_queue_item_expired(item: Any, cutoff: datetime, *, today: Any = None) -> bool:
    if not isinstance(item, dict) or not (item.get("text") or "").strip():
        return True
    import db
    if db.archived_instrument(item) or any(
        db.trading_ended(code, today=today)
        for code in re.findall(r"\b[A-Z]{2}[A-Z0-9]{9}[0-9]\b", item["text"].upper())
    ):
        return True
    stamp = _parse_iso_utc(item.get("at"))
    if stamp is None:
        return False  # не-ISO заглушка в старых фикстурах
    return stamp <= cutoff


def _queue_invalidation_reason(
    item: Any,
    *,
    cutoff: datetime,
    today: Any,
    alias_guard: Any,
) -> str | None:
    """Возвращает причину снятия элемента очереди или None, если сообщение актуально."""
    if not isinstance(item, dict) or not (item.get("text") or "").strip():
        return "expired"
    import db
    import signal_guard

    if db.archived_instrument(item) or any(
        db.trading_ended(code, today=today)
        for code in re.findall(r"\b[A-Z]{2}[A-Z0-9]{9}[0-9]\b", item["text"].upper())
    ):
        return "archived"
    stamp = _parse_iso_utc(item.get("at"))
    if stamp is not None and stamp <= cutoff:
        return "expired"
    if not _is_trade_queue_item(item):
        return None

    exp_codes = _queue_item_codes(item, alias_guard)
    if any(db.trading_ended(code, today=today) for code in exp_codes):
        return "archived"

    aid = item.get("account_id")
    side = item.get("side")
    today_iso = today.isoformat()

    try:
        # 1. Новый отчёт по этому счёту (или по портфелю в целом, если счёт не задан).
        if aid and "account_gen" in item:
            if int(db.get_state(f"portfolio_generation:{aid}") or 0) != int(item["account_gen"]):
                return "new_report"
        elif "portfolio_gen" in item:
            if int(db.get_state("portfolio_generation") or 0) != int(item["portfolio_gen"]):
                return "new_report"
        elif stamp is not None:
            gen_key = f"portfolio_generation:{aid}" if aid else "portfolio_generation"
            with db.get_conn() as conn:
                row = conn.execute("SELECT updated_at FROM agent_state WHERE key = ?", (gen_key,)).fetchone()
            gen_at = _parse_iso_utc(row["updated_at"]) if row else None
            if gen_at is not None and gen_at > stamp:
                return "new_report"

        # 2. Отмена/изменение статуса связанного подбора или замены.
        pick_ref = item.get("pick_id") if item.get("pick_id") is not None else item.get("tracked_pick_id")
        if pick_ref is not None:
            pick = db.get_bond_pick(int(pick_ref))
            if pick is None or pick.get("status") != "shown":
                return "cancelled_purchase" if side == 1 else "recommendation_changed"

        if side == 1 and exp_codes:
            mutes = db.get_bond_mutes_by_account(today_iso)
            if any(
                code.upper() in exp_codes and (not aid or mute_acc == aid)
                for mute_acc, code in mutes
            ):
                return "cancelled_purchase"
            if "max_pick_id" in item:
                params: list[Any] = [int(item["max_pick_id"])]
                sql = (
                    "SELECT status, isin, secid FROM bond_picks "
                    "WHERE id > ? AND kind IN ('pick', 'week', 'showcase')"
                )
                if aid:
                    sql += " AND account_id = ?"
                    params.append(aid)
                sql += " ORDER BY id DESC"
                with db.get_conn() as conn:
                    for row in conn.execute(sql, params).fetchall():
                        if alias_guard.expand_codes(dict(row)) & exp_codes:
                            if row["status"] in ("cancelled", "muted", "bought"):
                                return "cancelled_purchase"
                            break

        if side == -1 and exp_codes:
            keeps = db.get_swap_keeps_by_account(today_iso)
            if any(
                code.upper() in exp_codes and (not aid or keep_acc == aid)
                for keep_acc, code in keeps
            ):
                return "recommendation_changed"

        # 3. Скрытие, истечение, отказ по сделке или смена рекомендации в sent_ideas.
        idea_ref = item.get("idea_id") if item.get("idea_id") is not None else item.get("tracked_idea_id")
        if idea_ref is not None:
            idea = db.get_idea(int(idea_ref))
            if idea is None or idea.get("is_hidden"):
                return "recommendation_changed"
            idea_dir = signal_guard.direction(idea)
            if side in (-1, 1) and idea_dir in (-1, 1) and idea_dir != side:
                return "recommendation_changed"
            expected_action = (item.get("action") or item.get("tracked_idea_action") or "").strip()
            if expected_action and (idea.get("action") or "").strip() != expected_action:
                return "recommendation_changed"
            with db.get_conn() as conn:
                trade = conn.execute(
                    "SELECT basis, closed_at FROM user_trades WHERE idea_id = ? ORDER BY id DESC LIMIT 1",
                    (int(idea_ref),),
                ).fetchone()
            if trade and (trade["basis"] in ("declined", "not_seen") or trade["closed_at"]):
                return "cancelled_purchase"

        if not aid and "max_idea_id" in item and side in (-1, 1) and exp_codes:
            with db.get_conn() as conn:
                newer = conn.execute(
                    "SELECT isin, secid, ticker_or_isin, action, direction FROM sent_ideas "
                    "WHERE id > ? AND COALESCE(is_hidden, 0) = 0 "
                    "AND source_type IN ('portfolio_alert', 'market_idea') "
                    "ORDER BY id DESC",
                    (int(item["max_idea_id"]),),
                ).fetchall()
            for row in newer:
                rd = dict(row)
                if alias_guard.expand_codes(rd) & exp_codes:
                    latest_side = signal_guard.direction(rd)
                    if latest_side in (-1, 1):
                        return "recommendation_changed" if latest_side == -side else None
    except Exception:  # noqa: BLE001
        pass

    return None


def _resolve_queue_items(
    items: list[dict[str, Any]],
    alias_guard: Any,
) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], str]]]:
    """Снимает в очереди устаревшие встречные сигналы того же счёта и одинаковые дубли (оставляя свежие)."""
    kept_rev: list[dict[str, Any]] = []
    dropped: list[tuple[dict[str, Any], str]] = []
    seen_trade_sides: set[tuple] = set()
    seen_trade_keys: set[tuple] = set()
    seen_plain_texts: set[str] = set()

    for item in reversed(items):
        if _is_trade_queue_item(item):
            exp_codes = _queue_item_codes(item, alias_guard)
            canon = frozenset(exp_codes) if exp_codes else None
            aid = item.get("account_id")
            side = item.get("side")
            sig = str(item.get("signal_type") or "").strip().upper()
            if canon:
                if side in (-1, 1) and (canon, aid, -side, sig) in seen_trade_sides:
                    dropped.append((item, "recommendation_changed"))
                    continue
                detail = str(item.get("action") or "").strip().upper()
                if side not in (-1, 1):
                    detail = (item.get("text") or "").strip()
                dup_key = (canon, aid, side, sig, detail)
                if dup_key in seen_trade_keys:
                    dropped.append((item, "duplicate"))
                    continue
                seen_trade_keys.add(dup_key)
                if side in (-1, 1):
                    seen_trade_sides.add((canon, aid, side, sig))
            kept_rev.append(item)
        else:
            txt_key = (item.get("text") or "").strip()
            if txt_key and txt_key in seen_plain_texts:
                dropped.append((item, "duplicate"))
                continue
            if txt_key:
                seen_plain_texts.add(txt_key)
            kept_rev.append(item)

    kept_rev.reverse()
    return kept_rev, dropped


def _remove_from_queue(to_remove: list[dict[str, Any]]) -> None:
    """Удаляет конкретные элементы из очереди (по одному совпадению на каждый элемент)."""
    if not to_remove:
        return
    import db
    pending = list(to_remove)
    with QUEUE_LOCK:
        current = list(db.get_state(QUEUE_KEY) or [])
        rest: list[dict[str, Any]] = []
        for item in current:
            matched_idx = None
            for idx, target in enumerate(pending):
                if item == target:
                    matched_idx = idx
                    break
            if matched_idx is not None:
                pending.pop(matched_idx)
            else:
                rest.append(item)
        db.set_state(QUEUE_KEY, rest)


def prune_queue(
    now: datetime | None = None,
    *,
    ttl_hours: float = QUEUE_TTL_HOURS,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Убирает просроченные и утратившие актуальность элементы из очереди сводки дня (J10).
    Возвращает (актуальные, удалённые)."""
    import db
    import signal_guard

    ref = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff = ref - timedelta(hours=ttl_hours)
    today = ref.astimezone(_MSK_TZ).date()
    alias_guard = signal_guard.Guard([])
    with QUEUE_LOCK:
        raw = list(db.get_state(QUEUE_KEY) or [])
        fresh: list[dict[str, Any]] = []
        removed: list[dict[str, Any]] = []
        reasons: list[str] = []
        for item in raw:
            reason = _queue_invalidation_reason(item, cutoff=cutoff, today=today, alias_guard=alias_guard)
            if reason is not None:
                removed.append(item)
                reasons.append(reason)
            else:
                fresh.append(item)
        if removed:
            db.set_state(QUEUE_KEY, fresh)
    if removed:
        expired_count = sum(1 for r in reasons if r in ("expired", "archived"))
        stale_count = len(removed) - expired_count
        if expired_count:
            _record_delivery({
                "event_id": f"queue-prune-{int(ref.timestamp())}",
                "status": "expired",
                "ok": False,
                "uncertain": False,
                "retryable": False,
                "attempt_at": ref.isoformat(timespec="seconds"),
                "next_retry_at": None,
                "expires_at": None,
                "http_status": None,
                "detail": f"удалено просроченных сообщений очереди: {expired_count}",
                "text_preview": "",
            })
        if stale_count:
            _record_delivery({
                "event_id": f"queue-stale-{int(ref.timestamp())}",
                "status": "superseded",
                "ok": False,
                "uncertain": False,
                "retryable": False,
                "attempt_at": ref.isoformat(timespec="seconds"),
                "next_retry_at": None,
                "expires_at": None,
                "http_status": None,
                "detail": f"снято неактуальных торговых советов очереди: {stale_count}",
                "text_preview": "",
            })
    return fresh, removed


def queue_text(
    text: str,
    *,
    secid: str | None = None,
    isin: str | None = None,
    account_id=None,
    side=None,
    pick_id: int | None = None,
    idea_id: int | None = None,
    signal_type: str | None = None,
    action: str | None = None,
    now: datetime | None = None,
) -> bool:
    """Кладёт короткое сообщение в сводку дня. True — сохранено (уйдёт в 16:00).
    При выключенной сводке (DAILY_DIGEST_ENABLED=False) очередь не используется и возвращает False."""
    if not DAILY_DIGEST_ENABLED:
        return False
    clean = (text or "").strip()
    if not clean:
        return False
    import db  # здесь, чтобы tg_notifier не тянул базу при простом импорте
    import signal_guard

    ref = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff = ref - timedelta(hours=QUEUE_TTL_HOURS)
    today = ref.astimezone(_MSK_TZ).date()
    alias_guard = signal_guard.Guard([])
    item: dict[str, Any] = {"at": ref.isoformat(timespec="seconds"), "text": clean}
    if any(v not in (None, "") for v in (secid, isin, pick_id, idea_id)):
        if secid:
            item["secid"] = secid
        if isin:
            item["isin"] = isin
        if account_id is not None:
            item["account_id"] = account_id
        item["side"] = side
        if pick_id is not None:
            item["pick_id"] = int(pick_id)
        if idea_id is not None:
            item["idea_id"] = int(idea_id)
        if signal_type:
            item["signal_type"] = signal_type
        if action:
            item["action"] = action
        _capture_queue_context(item, alias_guard)
    with QUEUE_LOCK:
        q = [
            existing for existing in (db.get_state(QUEUE_KEY) or [])
            if _queue_invalidation_reason(existing, cutoff=cutoff, today=today, alias_guard=alias_guard) is None
        ]
        q.append(item)
        db.set_state(QUEUE_KEY, q)
    return True


def _pack_daily(blocks: list[str]) -> list[tuple[str, list[int]]]:
    """Склеивает блоки в сообщения сводки: [(текст, номера блоков в нём)]."""
    if not blocks:
        return []
    out: list[tuple[str, list[int]]] = []
    text, idx = "🗞 Сводка дня", []
    for n, block in enumerate(blocks):
        block = _clip_block(block)
        if len(text) + len(block) + 2 > TG_MESSAGE_LIMIT and idx:
            out.append((text, idx))
            text, idx = "🗞 Сводка дня (продолжение)", []
        text += "\n\n" + block
        idx.append(n)
    out.append((text + "\n\nПодробно — на сайте.", idx))
    return out


def build_daily(cards: list[dict[str, Any]], texts: list[str]) -> list[str]:
    """Сводка дня: карточки агента и накопленные сообщения, одним сообщением (или несколькими, если длинно)."""
    return [t for t, _ in _pack_daily([_safe_card(c) for c in cards] + texts)]


def send_daily(cards: list[dict[str, Any]], *, now: datetime | None = None) -> tuple[bool, list[dict[str, Any]]]:
    """Отправляет сводку дня. Возвращает (всё дошло, ушедшие карточки). Из очереди убираем отправленное
    и утратившие актуальность/конфликтные торговые советы, чтобы они не уходили с опозданием."""
    import db
    import signal_guard

    ref = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cards = [c for c in cards if not db.archived_instrument(c)]
    queued, _removed = prune_queue(ref)
    dropped: list[tuple[dict[str, Any], str]] = []
    guard_ok = True
    alias_guard = signal_guard.Guard([])
    has_trade = any(_is_trade_queue_item(q) for q in queued)
    if has_trade:
        try:
            guard = signal_guard.snapshot() if signal_guard.snapshot else None
            if guard is not None:
                alias_guard = guard
                surviving: list[dict[str, Any]] = []
                for q in queued:
                    if not _is_trade_queue_item(q):
                        surviving.append(q)
                        continue
                    if db.archived_instrument(q) or any(
                        db.trading_ended(code, today=ref.astimezone(_MSK_TZ).date())
                        for code in _queue_item_codes(q, guard)
                    ):
                        dropped.append((q, "archived"))
                        continue
                    if q.get("side") in (-1, 1) and guard.blocked(q, q["side"]):
                        dropped.append((q, "conflict"))
                        continue
                    surviving.append(q)
                queued = surviving
        except Exception as exc:
            print(f"[tg_notifier] не удалось проверить очередь: {type(exc).__name__}")
            guard_ok = False
            queued = [q for q in queued if not _is_trade_queue_item(q)]
    queued, resolved_dropped = _resolve_queue_items(queued, alias_guard)
    dropped.extend(resolved_dropped)
    if dropped:
        _remove_from_queue([item for item, _ in dropped])
        _record_delivery({
            "event_id": f"queue-drop-{int(ref.timestamp())}",
            "status": "superseded",
            "ok": False,
            "uncertain": False,
            "retryable": False,
            "attempt_at": ref.isoformat(timespec="seconds"),
            "next_retry_at": None,
            "expires_at": None,
            "http_status": None,
            "detail": f"снято конфликтных/устаревших сообщений очереди: {len(dropped)}",
            "text_preview": "",
        })
    blocks = [_safe_card(c) for c in cards] + [q["text"] for q in queued]
    messages = _pack_daily(blocks)
    if not messages:
        return guard_ok, []
    delivered: set[int] = set()
    ok = guard_ok
    for text, idx in messages:
        if send_telegram_text(text):
            delivered.update(idx)
        else:
            ok = False
    went = [q for n, q in enumerate(queued) if len(cards) + n in delivered]
    # пока слали, могло прийти новое — удаляем только реально отправленное
    _remove_from_queue(went)
    return ok, [c for n, c in enumerate(cards) if n in delivered]


if __name__ == "__main__":
    sample = {
        "action": "🟢 КУПИТЬ",
        "name": "ОФЗ 26253",
        "ticker_or_isin": "SU26253RMFS3",
        "horizon": "до 3–6 месяцев",
        "target": "доходность к погашению ~16.7%",
        "reason": "Ликвидный ОФЗ без оферты с высокой доходностью.",
    }
    print(format_idea_message(sample))
    send_telegram_text(format_idea_message(sample))
