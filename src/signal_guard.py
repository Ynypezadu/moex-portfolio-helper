"""Сверка направлений по конкретной бумаге и счёту, без разбора текстов Telegram."""
from __future__ import annotations

from collections.abc import Callable
import json
from pathlib import Path

import db


def _norm(value) -> str:
    if value is None:
        return ""
    return str(value).strip().upper()


def direction(row):
    import learning
    return row.get("direction") or learning.direction_from_action(row.get("action"))


def codes(row):
    return {str(row[k]).strip().upper() for k in ("isin", "secid", "ticker_or_isin", "ticker")
            if row.get(k) and str(row[k]).strip()}


def account(row):
    return row.get("account_id") or (row.get("details") or {}).get("account_id")


def _extract_pair(row) -> tuple[str, str] | None:
    isin = _norm(row.get("isin"))
    secid = _norm(row.get("secid"))
    if isin and secid and isin != secid:
        return isin, secid
    return None


def _reliable_pairs(pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Оставляет только однозначные сопоставления ISIN <-> SECID (1 к 1, без конфликтов)."""
    isin_to_secids: dict[str, set[str]] = {}
    secid_to_isins: dict[str, set[str]] = {}
    for isin, secid in pairs:
        if not isin or not secid or isin == secid:
            continue
        isin_to_secids.setdefault(isin, set()).add(secid)
        secid_to_isins.setdefault(secid, set()).add(isin)
    return [
        (isin, next(iter(secids)))
        for isin, secids in isin_to_secids.items()
        if len(secids) == 1 and len(secid_to_isins.get(next(iter(secids)), ())) == 1
    ]


def _load_reliable_db_pairs() -> list[tuple[str, str]]:
    """Читает достоверные пары (ISIN, SECID) из локальных таблиц БД без сетевых запросов."""
    current = getattr(db._transaction, "current", None)
    if current is None and not Path(db.DB_PATH).exists():
        return []
    pairs: list[tuple[str, str]] = []
    try:
        with db.get_conn() as conn:
            for isin, secid, raw_card in conn.execute(
                "SELECT isin, secid, card FROM bond_cards WHERE secid IS NOT NULL AND secid != ''"
            ).fetchall():
                n_isin = _norm(isin)
                n_secid = _norm(secid)
                if raw_card and (not n_isin or n_isin == n_secid):
                    try:
                        card = json.loads(raw_card)
                        if isinstance(card, dict):
                            n_isin = n_isin or _norm(card.get("ISIN"))
                            if n_isin == n_secid:
                                card_secid = _norm(card.get("SECID"))
                                if card_secid and card_secid != n_isin:
                                    n_secid = card_secid
                    except Exception:  # noqa: BLE001
                        pass
                if n_isin and n_secid and n_isin != n_secid:
                    pairs.append((n_isin, n_secid))
            for table in ("bond_universe", "bond_picks", "portfolio", "short_positions", "user_trades", "sent_ideas"):
                for isin, secid in conn.execute(
                    f"SELECT isin, secid FROM {table} "
                    "WHERE isin IS NOT NULL AND isin != '' AND secid IS NOT NULL AND secid != ''"
                ).fetchall():
                    n_isin, n_secid = _norm(isin), _norm(secid)
                    if n_isin and n_secid and n_isin != n_secid:
                        pairs.append((n_isin, n_secid))
    except Exception:  # noqa: BLE001
        return []
    return _reliable_pairs(pairs)


class Guard:
    def __init__(self, portfolio, *, use_db: bool = True):
        self.aliases: dict[str, set[str]] = {}
        explicit_pairs: list[tuple[str, str]] = []
        extra_groups: list[set[str]] = []
        for row in portfolio:
            pair = _extract_pair(row)
            if pair:
                explicit_pairs.append(pair)
            keys = codes(row)
            if len(keys) > 1 and not pair:
                extra_groups.append(keys)
        for isin, secid in _reliable_pairs(explicit_pairs):
            self._link(isin, secid)
        for keys in extra_groups:
            for key in keys:
                self.aliases.setdefault(key, set()).update(keys)
        if use_db:
            for isin, secid in _load_reliable_db_pairs():
                self._link_if_compatible(isin, secid)
        self.sides = {1: set(), -1: set()}
        self.conflicts = set()

    def _link(self, a: str, b: str) -> None:
        if not a or not b or a == b:
            return
        self.aliases.setdefault(a, {a}).add(b)
        self.aliases.setdefault(b, {b}).add(a)

    def _link_if_compatible(self, a: str, b: str) -> None:
        if not a or not b or a == b:
            return
        cur_a = self.aliases.get(a, set()) - {a}
        cur_b = self.aliases.get(b, set()) - {b}
        if (cur_a and cur_a != {b}) or (cur_b and cur_b != {a}):
            return
        self._link(a, b)

    def expand_codes(self, row) -> set[str]:
        keys = codes(row)
        queue = list(keys)
        while queue:
            key = queue.pop()
            for alias in self.aliases.get(key, ()):
                if alias not in keys:
                    keys.add(alias)
                    queue.append(alias)
        return keys

    def canonical_code(self, row) -> frozenset[str] | None:
        keys = self.expand_codes(row)
        return frozenset(keys) if keys else None

    def register(self, rows, side, default=None):
        for row in rows:
            pair = _extract_pair(row)
            if pair:
                self._link_if_compatible(*pair)
            for code in codes(row):
                self.sides[side].add((account(row) or default, code))

    def blocked(self, row, side=1, default=None):
        aid = account(row) or default
        keys = self.expand_codes(row)
        if any(code in keys and (not aid or not other or other == aid)
               for other, code in self.sides[-side]):
            self.conflicts.add(row.get("name") or sorted(keys)[0])
            return True
        return False

    def _dedup_key(self, row, *, side=None, default=None):
        canon = self.canonical_code(row)
        if not canon:
            return None
        aid = account(row) or default
        eff_side = side if side is not None else direction(row)
        sig = _norm(row.get("signal_type"))
        if eff_side in (-1, 1):
            # Без типа сигнала различаем рекомендации с разными действиями и основаниями.
            detail = () if sig else (_norm(row.get("action")), _norm(row.get("reason")))
            return ("dir", canon, aid, eff_side, sig, detail)
        act = _norm(row.get("action"))
        if not act:
            return None
        if sig:
            return ("sig", canon, aid, sig, act)
        reason = _norm(row.get("reason"))
        if not reason:
            return None
        return ("act", canon, aid, act, reason)

    def dedup(self, rows, *, side=None, default=None):
        """Убирает одинаковые дубли по бумаге и счёту; без надёжного критерия разные сигналы сохраняет."""
        out = []
        index_by_key: dict[tuple, int] = {}
        for row in rows:
            key = self._dedup_key(row, side=side, default=default)
            if key is None:
                out.append(row)
                continue
            prev_idx = index_by_key.get(key)
            if prev_idx is None:
                index_by_key[key] = len(out)
                out.append(row)
                continue
            prev_ts = str(out[prev_idx].get("created_at") or "").strip()
            cur_ts = str(row.get("created_at") or "").strip()
            if prev_ts and cur_ts and cur_ts > prev_ts:
                out[prev_idx] = row
        return out

    def cards(self, rows):
        kept = [r for r in rows if r.get("source_type") == "portfolio_alert"
                or direction(r) not in (-1, 1) or not self.blocked(r, direction(r))]
        return self.dedup(kept)


# Сервис даёт тот же снимок, что на сайте. Автономным расчётам не нужен импорт FastAPI.
snapshot: Callable[..., Guard] | None = None


def allow(rows, side=1):
    if any(db.archived_instrument(r) for r in rows):
        return False
    if not rows:
        return True
    if not snapshot:
        alias_guard = Guard([])
        if any(db.trading_ended(code) for r in rows for code in alias_guard.expand_codes(r)):
            return False
        return True
    try:
        guard = snapshot()
        if any(db.trading_ended(code) for r in rows for code in guard.expand_codes(r)):
            return False
        if not any(guard.blocked(r, side) for r in rows):
            return True
        print(f"[signal_guard] отложен вход: {sorted(guard.conflicts)}")
    except Exception as exc:
        print(f"[signal_guard] вход отложен, сверка недоступна: {type(exc).__name__}")
    return False
