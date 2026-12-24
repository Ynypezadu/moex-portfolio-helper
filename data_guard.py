"""Сторож данных: помнит, когда каждый внешний источник отвечал нормально, а когда сбоил или вернул «не похожее на правду»
(пустое / обнулённое / резко меньше обычного). Сам данные не меняет: его отметки читают сайт (строка в шапке)
и сторож watchdog (Telegram). Расписание ничего не тормозит: любая ошибка здесь глотается.

Состояние — agent_state['data_guard']: {источник: {"ok": время, "bad_since": время, "fail": время, "why": текст}}.
Источник «молчит», пока идёт непрерывный сбой дольше порога. Тишина без сбоев (выходные, нет вызовов) — не сбой."""
from __future__ import annotations

import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

import db

STATE_KEY = "data_guard"
STATE_ALERT = "data_guard_alert"   # {источник: когда сообщили в Telegram}
STATE_SIZES = "data_guard_sizes"   # {ключ: обычный размер ответа} для проверки «резко меньше обычного»

STATE_OBSERVED = "data_guard_observed"  # {"since": iso, "slots": {источник: iso}} — отсчёт ожидаемых слотов
STATUS_AWAITING_FIRST_OK = "awaiting_first_ok"
AWAITING_FIRST_OK_TEXT = "ожидается первая успешная проверка"

# Все пороги — здесь. site_h: с какого часа непрерывного сбоя писать в шапке сайта.
# expected_slot_h: через сколько часов после старта наблюдения ожидается первая успешная проверка включённого источника.
# min_calls: сбой источника — доля плохих ответов в последних WINDOW вызовах >= BAD_SHARE и плохих не меньше min_calls
# (один 4xx по одной бумаге или одиночный обрыв источник не «роняют»). suspect_min: сколько разных «подозрительных»
# ключей (бумаг, досок) нужно, чтобы источник считался подозрительным.
SOURCES: dict[str, dict[str, Any]] = {
    "iss": {"name": "Биржа (MOEX)", "site_h": 6, "expected_slot_h": 6, "min_calls": 3, "suspect_min": 1, "enabled": True, "advice": "цены, отметки дефолта, подбор облигаций"},
    "dohod": {"name": "Дивиденды (dohod.ru)", "site_h": 72, "expected_slot_h": 72, "min_calls": 3, "suspect_min": 3, "enabled": True, "advice": "дивидендное ралли, налоги"},
    "azipi": {"name": "Раскрытия компаний (АЗИПИ)", "site_h": 3, "expected_slot_h": 3, "min_calls": 3, "suspect_min": 1, "enabled": True, "advice": "срочные раскрытия по бумагам"},
    "corpbonds": {"name": "Рейтинги (corpbonds)", "site_h": 72, "expected_slot_h": 72, "min_calls": 3, "suspect_min": 1, "enabled": True, "advice": "защита облигаций по рейтингам"},
    # ЦБ зовут редко: тревога только если сбой подтверждён повторной попыткой (её делает вызывающий код), поэтому min_calls=1
    "cbr": {"name": "ЦБ (ставка, курсы)", "site_h": 24, "expected_slot_h": 24, "min_calls": 1, "suspect_min": 1, "enabled": True, "advice": "ставка, валютные облигации"},
}
TG_AFTER_H = 24          # в Telegram — только если источник молчит дольше суток
TG_REPEAT_H = 24         # повтор сообщения о том же источнике — не чаще раза в сутки
SIZE_MIN_SHARE = 0.5     # ответ меньше половины обычного — подозрительный
LOW_ACCEPT_DAYS = 3      # «мало строк» держится столько дней подряд — это новый обычный размер
SUSPECT_TTL_H = 72       # ключ, который не подтвердился повторно за трое суток, забываем
WINDOW = 10              # последние вызовы источника, по которым считается доля плохих
BAD_SHARE = 0.5
WRITE_EVERY_SEC = 60     # частые удачные вызовы не бьют по базе; ПЕРЕХОДЫ состояния пишутся всегда
SIZE_EMA = 0.3
STATE_LOW = "data_guard_low"   # {ключ: с какого дня размер ниже обычного}

_LOCK = threading.Lock()
_MEM: dict[str, dict[str, Any]] = {}   # источник → {"win": deque из 0/1, "bad": bool, "ok_at": monotonic последней записи ok}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _load() -> dict[str, Any]:
    v = db.get_state(STATE_KEY)
    return v if isinstance(v, dict) else {}


def reset_memory() -> None:
    """Для тестов: забыть окна вызовов."""
    with _LOCK:
        _MEM.clear()


def _bad_since(rec: dict[str, Any], cfg: dict[str, Any], now: datetime) -> str | None:
    """С какого момента источник считается сбойным: непрерывный сбой по доле плохих ответов или достаточно
    свежих «подозрительных» ключей. None — всё в порядке."""
    marks = [rec.get("fail_since")] if rec.get("fail_since") else []
    live = [v["at"] for v in (rec.get("suspects") or {}).values()
            if (_age_h(v.get("at"), now) or 0) <= SUSPECT_TTL_H]
    if len(live) >= cfg.get("suspect_min", 1):
        marks.append(min(live))
    return min(marks) if marks else None


def _mark(source: str, kind: str, why: str = "", key: str = "main") -> None:
    """kind: ok | fail | suspect. Никогда не бросает исключение. Окно последних вызовов хранится в записи
    источника в БД и обновляется атомарно (BEGIN IMMEDIATE), чтобы watchdog/рестарты не сбрасывали fail_since."""
    try:
        cfg = SOURCES.get(source)
        if not cfg:
            return
        mono = time.monotonic()
        now = _now().isoformat()
        with _LOCK:
            mem = dict(_MEM.get(source) or {"ok_at": -1e9, "fail_at": -1e9})
            next_mem: dict[str, float] = {}

            def _apply(raw_state: Any) -> tuple[dict[str, Any], bool]:
                state = dict(raw_state) if isinstance(raw_state, dict) else {}
                rec = dict(state.get(source) or {})
                saved_win = rec.get("win")
                win = deque(
                    (1 if x else 0 for x in saved_win),
                    maxlen=WINDOW,
                ) if isinstance(saved_win, list) else deque(maxlen=WINDOW)
                cur_bad = bool(rec.get("fail_since"))
                if kind != "suspect":   # подозрительный ответ — отдельная отметка по ключу, окно вызовов не трогает
                    win.append(1 if kind == "fail" else 0)
                n_bad = sum(win)
                bad = n_bad >= cfg["min_calls"] and len(win) > 0 and n_bad / len(win) >= BAD_SHARE
                if kind in ("fail", "suspect") and cur_bad:
                    bad = True   # только ok снимает подтверждённый сбой, даже если старое окно ещё не сохранено

                changed = False
                suspects = dict(rec.get("suspects") or {})
                if kind == "suspect":
                    if key not in suspects:
                        changed = True
                    suspects[key] = {"at": suspects.get(key, {}).get("at") or now, "why": why[:200]}
                elif kind == "ok" and key != "main" and key in suspects:
                    del suspects[key]   # снимает только подозрение именно по этому ключу
                    changed = True

                if bad != cur_bad:
                    rec["fail_since"] = rec.get("fail_since") or now if bad else None
                    changed = True

                win_list = list(win)
                ok_at = mem.get("ok_at", -1e9)
                fail_at = mem.get("fail_at", -1e9)
                if kind == "fail":
                    rec["why"] = why[:200]
                    if win_list != saved_win or mono - fail_at >= WRITE_EVERY_SEC:
                        changed = True
                        fail_at = mono
                elif kind == "ok":
                    if mono - ok_at >= WRITE_EVERY_SEC:
                        rec["ok"] = now
                        ok_at = mono
                        changed = True
                    elif win_list != saved_win:
                        changed = True
                elif kind == "suspect":
                    rec["why"] = ("подозрительный ответ: " + why)[:200]

                next_mem["ok_at"] = ok_at
                next_mem["fail_at"] = fail_at
                if not changed:
                    return state, False
                rec["win"] = win_list
                rec["suspects"] = suspects
                state[source] = rec
                return state, True

            db.update_state(STATE_KEY, _apply, default={})
            if next_mem:
                _MEM[source] = next_mem
    except Exception as exc:  # noqa: BLE001
        print(f"[data_guard] {exc}")


def ok(source: str, key: str = "main") -> None:
    """Ответ в порядке (в том числе 4xx по одной бумаге: источник жив). key — снимает подозрение по этому ключу."""
    _mark(source, "ok", key=key)


def fail(source: str, why: str = "") -> None:
    """Источник не ответил: 429/5xx/таймаут/не тот формат."""
    _mark(source, "fail", why)


def suspect(source: str, why: str = "", key: str = "main") -> None:
    """Ответ получен, но не похож на правду (пустой, обнулённый, без таблицы)."""
    _mark(source, "suspect", why, key)


def check_size(key: str, n: int, source: str = "iss") -> bool:
    """Похож ли размер ответа на обычный. False — пусто или меньше SIZE_MIN_SHARE обычного: отметка «подозрительно»
    по этому ключу, обычный размер не трогаем. Если «мало» держится LOW_ACCEPT_DAYS дней подряд — это новая норма.
    Первый ответ принимается, если он не пустой."""
    try:
        with _LOCK:
            sizes = db.get_state(STATE_SIZES)
            sizes = sizes if isinstance(sizes, dict) else {}
            low = db.get_state(STATE_LOW)
            low = dict(low) if isinstance(low, dict) else {}
            typical = float(sizes.get(key) or 0)
            sane = n > 0 and (typical <= 0 or n >= typical * SIZE_MIN_SHARE)
            if not sane and n > 0:
                since = low.setdefault(key, _now().isoformat())
                if (_age_h(since, _now()) or 0) >= LOW_ACCEPT_DAYS * 24:
                    sane, typical = True, 0.0   # держится — новый обычный размер
            if sane:
                sizes[key] = round(n if typical <= 0 else typical * (1 - SIZE_EMA) + n * SIZE_EMA, 1)
                db.set_state(STATE_SIZES, sizes)
                low.pop(key, None)
            db.set_state(STATE_LOW, low)
        if sane:
            ok(source, key=key)
        else:
            suspect(source, f"{key}: {n} записей при обычных {typical:.0f}", key=key)
        return sane
    except Exception as exc:  # noqa: BLE001
        print(f"[data_guard] {exc}")
        return True


def _parse_dt(iso: str | datetime | None) -> datetime | None:
    if isinstance(iso, datetime):
        return iso if iso.tzinfo is not None else iso.replace(tzinfo=timezone.utc)
    if not iso or not isinstance(iso, str):
        return None
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _age_h(iso: str | None, now: datetime) -> float | None:
    dt = _parse_dt(iso)
    if dt is None:
        return None
    ref = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
    return (ref - dt).total_seconds() / 3600


def is_source_enabled(source: str, enabled_sources: Iterable[str] | None = None) -> bool:
    """True, если источник включён для наблюдения. Отключённые источники не опрашиваются и не попадают в статусы ожидания."""
    cfg = SOURCES.get(source)
    if not cfg:
        return False
    if enabled_sources is not None:
        return source in set(enabled_sources)
    flag = cfg.get("enabled", True)
    return bool(flag()) if callable(flag) else bool(flag)


def mark_observed(
    now: datetime | None = None,
    *,
    expected_slots: dict[str, str | datetime] | None = None,
    reset: bool = False,
) -> dict[str, Any]:
    """Фиксирует начало наблюдения (и при необходимости ожидаемые слоты по источникам) без сетевых запросов."""
    ref = _parse_dt(now or _now()) or _now()
    slot_map: dict[str, str] = {}
    for src, slot in (expected_slots or {}).items():
        if src in SOURCES:
            dt = _parse_dt(slot)
            if dt is not None:
                slot_map[src] = dt.isoformat()

    def _apply(raw: Any) -> tuple[dict[str, Any], bool]:
        cur = dict(raw) if isinstance(raw, dict) and not reset else {}
        changed = False
        if reset or _parse_dt(cur.get("since")) is None:
            cur["since"] = ref.isoformat()
            changed = True
        slots = dict(cur.get("slots") or {}) if isinstance(cur.get("slots"), dict) else {}
        for src, iso in slot_map.items():
            if slots.get(src) != iso:
                slots[src] = iso
                changed = True
        if slots:
            cur["slots"] = slots
        return cur, changed

    return db.update_state(STATE_OBSERVED, _apply, default={})


def _expected_slot_due(
    src: str,
    cfg: dict[str, Any],
    now: datetime,
    observed: dict[str, Any],
    *,
    since: datetime | str | None = None,
    expected_slots: dict[str, str | datetime] | None = None,
) -> tuple[bool, datetime | None]:
    ref = _parse_dt(now) or _now()
    override_slots = expected_slots or {}
    saved_slots = observed.get("slots") if isinstance(observed.get("slots"), dict) else {}
    explicit = _parse_dt(override_slots.get(src)) or _parse_dt(saved_slots.get(src))
    if explicit is not None:
        return ref >= explicit, explicit
    base = _parse_dt(since) or _parse_dt(observed.get("since"))
    if base is None:
        return False, None
    slot_h = float(cfg.get("expected_slot_h", cfg["site_h"]))
    slot_at = base + timedelta(hours=slot_h)
    return ref >= slot_at, slot_at


def is_bad(source: str, now: datetime | None = None) -> bool:
    """True, если по источнику сейчас зафиксирован сбой или активное подозрение."""
    cfg = SOURCES.get(source)
    if not cfg:
        return False
    rec = _load().get(source) or {}
    return _bad_since(rec, cfg, now or _now()) is not None


def silent(
    now: datetime | None = None,
    after_h: float | None = None,
    *,
    enabled_sources: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """Источники в непрерывном сбое дольше порога (after_h, иначе свой site_h)."""
    now = now or _now()
    out = []
    for src, rec in _load().items():
        cfg = SOURCES.get(src)
        if not cfg or not is_source_enabled(src, enabled_sources):
            continue
        bad = _age_h(_bad_since(rec or {}, cfg, now), now)
        if bad is None:
            continue
        if bad >= (after_h if after_h is not None else cfg["site_h"]):
            out.append({"source": src, "name": cfg["name"], "advice": cfg["advice"], "why": rec.get("why") or "",
                        "last_ok": rec.get("ok"), "bad_hours": bad})
    return out


def source_statuses(
    now: datetime | None = None,
    *,
    after_h: float | None = None,
    since: datetime | str | None = None,
    expected_slots: dict[str, str | datetime] | None = None,
    enabled_sources: Iterable[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Наблюдаемое состояние каждого известного источника из SOURCES (включая источники без записей в БД).
    Никаких сетевых запросов не выполняет."""
    ref = _parse_dt(now or _now()) or _now()
    state = _load()
    raw_obs = db.get_state(STATE_OBSERVED)
    observed = raw_obs if isinstance(raw_obs, dict) else {}
    statuses: dict[str, dict[str, Any]] = {}
    for src, cfg in SOURCES.items():
        enabled = is_source_enabled(src, enabled_sources)
        rec = state.get(src) if isinstance(state.get(src), dict) else {}
        last_ok = rec.get("ok") if _parse_dt(rec.get("ok")) is not None else None
        if not enabled:
            statuses[src] = {
                "source": src,
                "name": cfg["name"],
                "advice": cfg["advice"],
                "enabled": False,
                "status": "disabled",
                "last_ok": last_ok,
                "bad_hours": None,
                "expected_slot_at": None,
                "why": "",
                "message": None,
            }
            continue
        bad_h = _age_h(_bad_since(rec, cfg, ref), ref)
        threshold = after_h if after_h is not None else cfg["site_h"]
        slot_due, slot_at = _expected_slot_due(
            src, cfg, ref, observed, since=since, expected_slots=expected_slots
        )
        if bad_h is not None and bad_h >= threshold:
            age = _age_h(last_ok, ref)
            st = "silent"
            msg: str | None = f"{cfg['name']}: нет свежих данных" + (f" {_ago(age)}" if age is not None else "")
        elif last_ok is None and slot_due:
            st = STATUS_AWAITING_FIRST_OK
            msg = f"{cfg['name']}: {AWAITING_FIRST_OK_TEXT}"
        elif bad_h is not None:
            st = "degraded"
            msg = None
        elif last_ok is None:
            st = "pending_slot"
            msg = None
        else:
            st = "ok"
            msg = None
        statuses[src] = {
            "source": src,
            "name": cfg["name"],
            "advice": cfg["advice"],
            "enabled": True,
            "status": st,
            "last_ok": last_ok,
            "bad_hours": bad_h,
            "expected_slot_at": slot_at.isoformat() if slot_at is not None else None,
            "why": rec.get("why") or "",
            "message": msg,
        }
    return statuses


def awaiting_first_ok(
    now: datetime | None = None,
    *,
    since: datetime | str | None = None,
    expected_slots: dict[str, str | datetime] | None = None,
    enabled_sources: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """Включённые источники без единой успешной проверки после наступления ожидаемого слота."""
    return [
        entry
        for entry in source_statuses(
            now, since=since, expected_slots=expected_slots, enabled_sources=enabled_sources
        ).values()
        if entry["status"] == STATUS_AWAITING_FIRST_OK
    ]


def _ago(hours: float) -> str:
    if hours < 1:
        return "меньше часа"
    if hours < 48:
        h = int(hours)
        return f"{h} ч"
    return f"{int(hours // 24)} дн."


def site_line(
    now: datetime | None = None,
    *,
    since: datetime | str | None = None,
    expected_slots: dict[str, str | datetime] | None = None,
    enabled_sources: Iterable[str] | None = None,
) -> str | None:
    """Строка в шапке сайта; None — всё в порядке (тогда ничего не показываем)."""
    now = now or _now()
    parts = []
    for s in silent(now, enabled_sources=enabled_sources):
        age = _age_h(s["last_ok"], now)
        parts.append(f"{s['name']}: нет свежих данных" + (f" {_ago(age)}" if age is not None else ""))
    for s in awaiting_first_ok(
        now, since=since, expected_slots=expected_slots, enabled_sources=enabled_sources
    ):
        parts.append(f"{s['name']}: {AWAITING_FIRST_OK_TEXT}")
    return "; ".join(parts) or None


def notify(send: Callable[..., bool] | None = None, now: datetime | None = None) -> None:
    """Вызывает сторож раз в час: одно сообщение о новых молчащих источниках, повтор раз в сутки, «снова работает»."""
    try:
        if send is None:
            from tg_notifier import send_telegram_text as send
        now = now or _now()
        alerted = db.get_state(STATE_ALERT)
        alerted = dict(alerted) if isinstance(alerted, dict) else {}
        bad = {s["source"]: s for s in silent(now, TG_AFTER_H)}
        due = [s for k, s in bad.items() if (_age_h(alerted.get(k), now) or 1e9) >= TG_REPEAT_H]
        if due:
            lines = [f"• {s['name']} молчит {_ago(s['bad_hours'])} — от него зависит: {s['advice']}" for s in due]
            if send("⚠️ Источник данных не отвечает. Советы по нему не меняю и тревог не поднимаю.\n" + "\n".join(lines)):
                alerted.update({s["source"]: now.isoformat() for s in due})
                db.set_state(STATE_ALERT, alerted)
        back = [k for k in alerted if k not in bad]
        if back:
            names = ", ".join(SOURCES.get(k, {}).get("name", k) for k in back)
            if send(f"✅ Снова работает: {names}."):
                for k in back:
                    alerted.pop(k, None)
                db.set_state(STATE_ALERT, alerted)
    except Exception as exc:  # noqa: BLE001
        print(f"[data_guard] notify: {exc}")


# ---------------------------------------------------------------------------------------------------
# Остановка торгов: биржа отвечает, но не торгует. Это не сбой источника — источник жив и говорит «сделок нет».
# ---------------------------------------------------------------------------------------------------
STATE_HALT = "market_halt"      # {"day": дата МСК, "count": проверок подряд, "sent": сообщили ли сегодня}
HALT_FROM_MIN = 10 * 60 + 30    # с 10:30 МСК (основная сессия идёт с 10:00)
HALT_TO_MIN = 18 * 60 + 30      # до 18:30 МСК (основная сессия до 18:40, не рискуем границей)
HALT_CHECKS = 2                 # столько проверок подряд (сторож ходит раз в час)
HALT_MIN_ROWS = {"TQBR": 50, "TQOB": 10}   # меньше строк — ответ неполный, это сбой источника, а не остановка
HALT_TEXT = ("Торги на бирже остановлены. Ваши бумаги в сохранности, делать ничего не нужно. "
             "Когда торги откроются, не продавайте на панике в первые дни — агент напишет.")


def _halt_state(rows_by_board: dict[str, list[dict[str, Any]]] | None) -> bool | None:
    """True — биржа не торгует; False — торгует; None — не уверены (молчим). Нужны обе основные доски с нормальным
    числом строк, у всех бумаг известно число сделок, и ни одной сделки за день, и статус «торгуется» не у большинства."""
    if not rows_by_board:
        return None
    import bond_picker
    any_trades = False
    for board, need in HALT_MIN_ROWS.items():
        rows = rows_by_board.get(board)
        if not rows or len(rows) < need:
            return None
        trades = [r.get("NUMTRADES") for r in rows]
        if any(t is None for t in trades):
            return None
        try:
            if sum(float(t) for t in trades) > 0 or bond_picker._trading_now(rows):
                any_trades = True
        except (TypeError, ValueError):
            return None
    return False if any_trades else True


def check_market_halt(send: Callable[..., bool] | None = None, now: datetime | None = None,
                      fetch: Callable[[str, str], list[dict[str, Any]]] | None = None) -> bool:
    """Раз в час (из watchdog). В торговый день 10:30–18:30 МСК: основные доски отвечают, но сделок нет — после
    HALT_CHECKS проверок подряд одно сообщение за день. Любая неуверенность (ISS молчит, пустой/неполный ответ,
    число сделок неизвестно) — тихо, счётчик сбрасывается: сбой источника ведёт notify(). True — сообщение ушло."""
    try:
        import calendar_utils as cu
        now = now or _now()
        msk = now.astimezone(cu.MSK)
        day = msk.date().isoformat()
        st = db.get_state(STATE_HALT)
        st = dict(st) if isinstance(st, dict) and st.get("day") == day else {"day": day, "count": 0, "sent": False}
        minutes = msk.hour * 60 + msk.minute
        if not cu.is_trading_day(msk.date()) or not HALT_FROM_MIN <= minutes <= HALT_TO_MIN:
            return False
        if fetch is None:
            import moex_client
            fetch = moex_client.fetch_marketdata
        try:
            verdict = _halt_state({"TQBR": fetch("shares", "TQBR"), "TQOB": fetch("bonds", "TQOB")})
        except Exception:  # noqa: BLE001
            verdict = None
        st["count"] = st["count"] + 1 if verdict else 0
        sent = False
        if st["count"] >= HALT_CHECKS and not st["sent"]:
            if send is None:
                from tg_notifier import send_telegram_text as send
            if send(HALT_TEXT):
                st["sent"] = sent = True
        db.set_state(STATE_HALT, st)
        return sent
    except Exception as exc:  # noqa: BLE001
        print(f"[data_guard] check_market_halt: {exc}")
        return False


def snapshot() -> dict[str, Any]:
    """Для страницы состояния и отладки."""
    return _load()
