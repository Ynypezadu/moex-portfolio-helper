"""Опциональная сводка активов Bybit. Запросы к бирже только на чтение и в фоне."""

import hashlib
import hmac
import os
import time
from datetime import datetime
from decimal import Decimal, InvalidOperation
from threading import Lock
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import httpx

import db


_HOST = "https://api.bybit.com"
_WINDOW = "5000"
_STATE = "bybit_balance"
_TZ = ZoneInfo("Asia/Yekaterinburg")
MAX_AGE_HOURS = 24.0
_LOCK = Lock()
_READ_ERRORS = (httpx.RequestError, ValueError, InvalidOperation, KeyError, TypeError, AttributeError)
# Денежные валюты Funding из справочника фиатных пополнений Bybit.
_FIAT = frozenset("AED ARS BOB BRL CHF CLP COP CRC CZK EUR GBP HUF PEN PLN RON USD UYU VND".split())
_BUCKET_TYPES = {
    "ACCOUNT_TYPE_BOT": "bot",
    "ACCOUNT_TYPE_INVESTMENT": "investment",
    "ACCOUNT_TYPE_UNIFIED": "unified",
    "ACCOUNT_TYPE_FUND": "fund",
}


def _slot(now: datetime) -> str:
    return f"{now.date().isoformat()}:{'pm' if now.hour >= 19 else 'am'}"


def _snapshot_slot(snapshot: dict) -> str | None:
    if snapshot.get("attempt_slot"):
        return str(snapshot["attempt_slot"])
    checked = snapshot.get("checked_at")
    if checked:
        try:
            return _slot(datetime.fromisoformat(str(checked)).astimezone(_TZ))
        except ValueError:
            pass
    if snapshot.get("attempt_date"):
        return f"{snapshot['attempt_date']}:am"
    return None


def _credentials() -> tuple[str, str] | None:
    if os.getenv("BYBIT_BALANCE_ENABLED", "").strip() != "1":
        return None
    key = os.getenv("BYBIT_API_KEY", "").strip()
    secret = os.getenv("BYBIT_SECRET", "").strip()
    return (key, secret) if key and secret else None


def enabled() -> bool:
    return _credentials() is not None


def _get(client: httpx.Client, key: str, secret: str, path: str, **params: str) -> dict:
    query = urlencode(params)
    timestamp = str(time.time_ns() // 1_000_000)
    payload = (timestamp + key + _WINDOW + query).encode()
    signature = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
    response = client.get(path + (f"?{query}" if query else ""), headers={
        "X-BAPI-API-KEY": key,
        "X-BAPI-TIMESTAMP": timestamp,
        "X-BAPI-RECV-WINDOW": _WINDOW,
        "X-BAPI-SIGN": signature,
    })
    if response.status_code != 200:
        raise ValueError(f"HTTP {response.status_code}")
    body = response.json()
    if body.get("retCode") != 0:
        code = body.get("retCode")
        raise ValueError(f"Код Bybit {code}" if type(code) is int else "Неизвестный ответ Bybit")
    return body["result"]


def _read_total(client: httpx.Client, key: str, secret: str) -> dict[str, object]:
    result = _get(client, key, secret, "/v5/asset/total-members-assets", coin="USDT")
    members = result["list"]
    if result.get("stat") != 0 or not members or any(
        member.get("stat") != 0 or any(item.get("stat") != 0 for item in member.get("items", []))
        for member in members
    ):
        raise ValueError("Bybit вернул неполную оценку")
    amount = Decimal(str(result["quoteTotal"]))
    if not amount.is_finite():
        raise ValueError("Bybit вернул некорректную сумму")
    totals: dict[str, Decimal] = {}
    for member in members:
        for item in member.get("items", []):
            bkey = _BUCKET_TYPES.get(str(item.get("type") or ""))
            raw = item.get("quoteb") if item.get("quoteb") is not None else item.get("origb")
            if not bkey or raw is None:
                continue
            val = Decimal(str(raw))
            if val.is_finite() and val >= Decimal("0.01"):
                totals[bkey] = totals.get(bkey, Decimal(0)) + val
    breakdown = {
        bkey: format(val.quantize(Decimal("0.01")), "f").rstrip("0").rstrip(".") or "0"
        for bkey, val in totals.items()
    }
    return {"amount": str(amount), "breakdown": breakdown}


def _read_funding(client: httpx.Client, key: str, secret: str) -> list[dict[str, str]]:
    result = _get(client, key, secret, "/v5/asset/transfer/query-account-coins-balance", accountType="FUND")
    rows = result["balance"]
    if not isinstance(rows, list):
        raise ValueError("Bybit вернул некорректный список кошелька")
    amounts = []
    for row in rows:
        currency = row["coin"]
        amount = Decimal(str(row["walletBalance"]))
        if not amount.is_finite() or not isinstance(currency, str) or not currency:
            raise ValueError("Bybit вернул некорректный остаток кошелька")
        if amount:
            text = format(amount, "f")
            amounts.append({"amount": text.rstrip("0").rstrip(".") if "." in text else text, "currency": currency})
    return amounts


def _snapshot(key: str) -> tuple[str, dict]:
    key_hash = hashlib.sha256(key.encode()).hexdigest()
    saved = db.get_state(_STATE, {})
    return key_hash, saved if isinstance(saved, dict) and saved.get("key_hash") == key_hash else {}


def refresh_if_due(now: datetime | None = None) -> None:
    """Общая оценка и кошелёк обновляются независимо, 2 раза в сутки (утро/вечер ЕКБ)."""
    credentials = _credentials()
    if not credentials or os.getenv("AUTEMN_OFFLINE") == "1":
        return
    key, secret = credentials
    now = datetime.now(_TZ) if now is None else now.astimezone(_TZ)
    today = now.date().isoformat()
    slot = _slot(now)
    with _LOCK:
        key_hash, previous = _snapshot(key)
        total = {
            field: previous[field]
            for field in ("amount", "breakdown", "attempt_date", "attempt_slot", "checked_at", "failed")
            if field in previous
        }
        funding = previous.get("funding", {})
        due = [(label, field, snapshot, read) for label, field, snapshot, read in (
            ("общая оценка", "amount", total, _read_total),
            ("кошелёк", "balances", funding, _read_funding),
        ) if _snapshot_slot(snapshot) != slot]
        if not due:
            return
        errors = []
        with httpx.Client(base_url=_HOST, timeout=httpx.Timeout(5.0, connect=3.0), follow_redirects=False) as client:
            key_error = None
            try:
                info = _get(client, key, secret, "/v5/user/query-api")
                if info.get("readOnly") != 1 or info.get("isMaster") is not True:
                    raise ValueError("Нужен ключ основного аккаунта только на чтение")
            except _READ_ERRORS as exc:
                key_error = exc
            for label, field, snapshot, read in due:
                snapshot["attempt_date"] = today
                snapshot["attempt_slot"] = slot
                try:
                    if key_error is not None:
                        raise key_error
                    value = read(client, key, secret)
                except _READ_ERRORS as exc:
                    snapshot["failed"] = True
                    detail = db.scrub_secrets(str(exc)) if isinstance(exc, ValueError) else type(exc).__name__
                    errors.append(f"{label}: {detail}")
                else:
                    if field == "amount" and isinstance(value, dict):
                        snapshot.update({
                            "amount": value["amount"],
                            "breakdown": value.get("breakdown") or {},
                            "checked_at": now.isoformat(),
                            "failed": False,
                        })
                    else:
                        snapshot.update({field: value, "checked_at": now.isoformat(), "failed": False})
        db.set_state(_STATE, {"key_hash": key_hash, **total, "funding": funding})
    if errors:
        raise RuntimeError("Bybit не обновился. " + "; ".join(errors)) from None


def site_view(now: datetime | None = None) -> dict | None:
    """Отдаём общую оценку, разбивку по счетам, фиат в кошельке, время и свежесть обеих частей."""
    credentials = _credentials()
    if not credentials:
        return None
    _, saved = _snapshot(credentials[0])
    now_dt = datetime.now(_TZ) if now is None else now.astimezone(_TZ)

    def read_time(snapshot):
        try:
            dt = datetime.fromisoformat(snapshot["checked_at"])
            if dt.tzinfo:
                return dt
        except (TypeError, ValueError, KeyError):
            pass
        return None

    def age_hours(dt):
        if dt is None:
            return None
        return round(max(0.0, (now_dt - dt.astimezone(_TZ)).total_seconds() / 3600.0), 1)

    funding = saved.get("funding")
    funding = funding if isinstance(funding, dict) else {}
    checked_at = read_time(saved)
    wallet_at = read_time(funding)
    balances = funding.get("balances")
    fiat = [item for item in balances if isinstance(item, dict) and item.get("currency") in _FIAT
            and "amount" in item] if isinstance(balances, list) else None
    if saved.get("checked_at") and not checked_at:
        saved = {"failed": True}
    if funding.get("checked_at") and not wallet_at:
        funding, fiat = {"failed": True}, None
    total_age = age_hours(checked_at)
    wallet_age = age_hours(wallet_at)
    total_failed = bool(saved.get("failed", False))
    wallet_failed = bool(funding.get("failed", False))
    total_stale = bool(checked_at is None or total_age is None or total_age > MAX_AGE_HOURS)
    wallet_stale = bool(wallet_at is None or wallet_age is None or wallet_age > MAX_AGE_HOURS)
    partial_update = bool(
        total_failed != wallet_failed
        or (checked_at is not None and wallet_at is not None and total_stale != wallet_stale)
    )
    return {
        "amount": saved.get("amount"),
        "breakdown": saved.get("breakdown") or {},
        "failed": total_failed,
        "checked_at": checked_at.isoformat() if checked_at else None,
        "checked_label": checked_at.astimezone(_TZ).strftime("%d.%m %H:%M") if checked_at else "",
        "age_hours": total_age,
        "stale": total_stale,
        "fresh": bool(saved.get("amount") is not None and not total_failed and not total_stale),
        "funding_checked_at": wallet_at.isoformat() if wallet_at else None,
        "funding_label": wallet_at.astimezone(_TZ).strftime("%d.%m %H:%M") if wallet_at else "",
        "funding_age_hours": wallet_age,
        "funding_stale": wallet_stale,
        "funding": fiat,
        "funding_failed": wallet_failed,
        "partial_update": partial_update,
    }
