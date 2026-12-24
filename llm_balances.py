"""Снимки остатков API и расчётный баланс Perplexity."""

import fcntl
import json
import os
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from threading import Lock
from zoneinfo import ZoneInfo

import httpx

import db
import llm_providers as providers


_TZ = ZoneInfo("Asia/Yekaterinburg")
_LOCK = Lock()
_ROUTERAI_STATE = f"llm_balance:{providers.ROUTERAI}"
_ROUTERAI_TOKEN_ENV = "ROUTERAI_MCP_TOKEN"
_ROUTERAI_TOKEN_DAYS = 90
_GLM_BALANCE_KEY_ENV = "GLM_BALANCE_API_KEY"
_PERPLEXITY_KEY_ENV = "PERPLEXITY_API_KEY"
_ACCOUNTS = (
    (providers.DEEPSEEK, "DeepSeek", "DEEPSEEK_API_KEY", "https://api.deepseek.com/user/balance"),
    (providers.KIMI, "Kimi", "KIMI_API_KEY", "https://api.moonshot.ai/v1/users/me/balance"),
    (providers.ROUTERAI, "RouterAI", _ROUTERAI_TOKEN_ENV, "https://routerai.ru/api/v1/mcp"),
    (providers.GLM, "GLM", _GLM_BALANCE_KEY_ENV, "https://api.z.ai/api/biz/account/query-customer-account-report"),
)


class _RouterAITokenRejected(ValueError):
    pass


def enabled() -> bool:
    return os.getenv("LLM_BALANCES_ENABLED", "").strip() == "1"


def _account_key(provider: str, env_key: str) -> str:
    key = os.getenv(env_key, "").strip()
    if provider == providers.ROUTERAI:
        return key if key.startswith("rmcp_") else ""
    if provider == providers.GLM:
        return key
    return key if providers.available(provider) else ""


def routerai_enabled() -> bool:
    return enabled() and bool(_account_key(providers.ROUTERAI, _ROUTERAI_TOKEN_ENV))


def _routerai_snapshot(previous: dict, key: str, today: date) -> dict:
    fingerprint = sha256(key.encode()).hexdigest()
    same_token = previous.get("token_hash") == fingerprint
    snapshot = dict(previous) if same_token else {"token_hash": fingerprint}
    setting = os.getenv("ROUTERAI_MCP_EXPIRES_ON", "").strip()
    if setting and setting != previous.get("expiry_setting"):
        try:
            snapshot["expires_on"] = date.fromisoformat(setting).isoformat()
        except ValueError:
            pass
    if "expires_on" not in snapshot:
        snapshot["expires_on"] = (today + timedelta(days=_ROUTERAI_TOKEN_DAYS)).isoformat()
    snapshot["expiry_setting"] = setting
    return snapshot


def _token_days(snapshot: dict, today: date) -> int | None:
    expiry = snapshot.get("expires_on")
    return (date.fromisoformat(expiry) - today).days if expiry else None


def _routerai_amount(url: str, key: str) -> object:
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json, text/event-stream",
               "MCP-Protocol-Version": "2025-03-26"}
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "get_balance", "arguments": {}}}
    with httpx.stream("POST", url, headers=headers, json=request,
                      timeout=httpx.Timeout(5.0, connect=3.0), follow_redirects=False) as response:
        if response.status_code in (401, 403):
            raise _RouterAITokenRejected()
        if response.status_code != 200:
            raise ValueError(f"HTTP {response.status_code}")
        if "text/event-stream" in response.headers.get("content-type", ""):
            messages = (json.loads(line[5:]) for line in response.iter_lines() if line.startswith("data:"))
            data = next((message for message in messages if message.get("id") == 1), {})
        else:
            response.read()
            data = response.json()
    result = data["result"]
    if result.get("isError"):
        raise ValueError("RouterAI не подтвердил ответ")
    return result["structuredContent"]["balance_rub"]


def _read_balance(provider: str, url: str, key: str) -> list[dict[str, str]]:
    if provider == providers.ROUTERAI:
        amount = Decimal(str(_routerai_amount(url, key)))
        if not amount.is_finite():
            raise ValueError("Некорректный остаток")
        return [{"amount": str(amount), "currency": "₽"}]
    response = httpx.get(url, headers={"Authorization": f"Bearer {key}"},
                         timeout=httpx.Timeout(5.0, connect=3.0), follow_redirects=False)
    if response.status_code != 200:
        raise ValueError(f"HTTP {response.status_code}")
    data = response.json()
    if provider == providers.DEEPSEEK:
        amounts = [(item["total_balance"], item["currency"]) for item in data["balance_infos"]]
    elif provider == providers.GLM:
        if data.get("code") != 200 or data.get("success") is not True:
            raise ValueError("Z.AI не подтвердил ответ")
        account = data["data"]
        if account.get("currency", "USD") != "USD":
            raise ValueError("Неожиданная валюта счёта Z.AI")
        amounts = [(account["availableBalance"], "USD")]
    else:
        if data.get("code") != 0 or data.get("status") is not True:
            raise ValueError("Kimi не подтвердил ответ")
        amounts = [(data["data"]["available_balance"], "USD")]
    if not amounts:
        raise ValueError("Остаток отсутствует в ответе")
    balances = []
    for raw, currency in amounts:
        amount = Decimal(str(raw))
        if not amount.is_finite() or currency not in ("USD", "CNY"):
            raise ValueError("Некорректный остаток или валюта")
        balances.append({"amount": str(amount), "currency": currency})
    return balances


def refresh_if_due(now: datetime | None = None) -> None:
    """Одна попытка на провайдера в сутки по местной дате, в том числе после перезапуска."""
    if not enabled() or os.getenv("AUTEMN_OFFLINE") == "1":
        return
    now = datetime.now(_TZ) if now is None else now.astimezone(_TZ)
    today = now.date().isoformat()
    failures = []
    with _LOCK:
        for provider, label, env_key, url in _ACCOUNTS:
            key = _account_key(provider, env_key)
            if not key:
                continue
            state_key = f"llm_balance:{provider}"
            previous = db.get_state(state_key, {})
            if provider == providers.ROUTERAI:
                updated = _routerai_snapshot(previous, key, now.date())
                if updated != previous:
                    db.set_state(state_key, updated)
                previous = updated
            else:
                fingerprint = sha256(key.encode()).hexdigest()
                if previous.get("token_hash") != fingerprint:
                    previous = {"token_hash": fingerprint}
            if previous.get("attempt_date") == today:
                continue
            try:
                amounts = _read_balance(provider, url, key)
            except (httpx.RequestError, ValueError, InvalidOperation, KeyError, TypeError, AttributeError) as error:
                if isinstance(error, _RouterAITokenRejected):
                    previous["token_rejected"] = True
                db.set_state(state_key, {**previous, "attempt_date": today, "failed": True})
                failures.append(label)
            else:
                previous.pop("token_rejected", None)
                db.set_state(state_key, {**previous, "amounts": amounts, "checked_at": now.isoformat(),
                                         "attempt_date": today, "failed": False})
    if failures:
        raise RuntimeError("Не удалось обновить баланс API: " + ", ".join(failures))


def set_perplexity_balance(amount_usd: str) -> None:
    """Записать сверенный остаток и отсечь расходы, уже отражённые в нём."""
    key = _account_key(providers.PERPLEXITY, _PERPLEXITY_KEY_ENV)
    if not key:
        raise ValueError(f"Задайте {_PERPLEXITY_KEY_ENV}")
    try:
        amount = Decimal(amount_usd)
    except InvalidOperation as error:
        raise ValueError("Остаток должен быть числом в USD") from error
    if not amount.is_finite() or amount < 0:
        raise ValueError("Остаток должен быть неотрицательным числом в USD")
    with db.DB_PATH.with_suffix(".llm.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        db.set_perplexity_anchor(sha256(key.encode()).hexdigest(), str(amount))


def _perplexity_site_row() -> dict | None:
    key = _account_key(providers.PERPLEXITY, _PERPLEXITY_KEY_ENV)
    if not key:
        return None
    parts = db.get_perplexity_balance_parts(sha256(key.encode()).hexdigest())
    if parts is None:
        return None
    anchor, charges = parts
    amount = Decimal(anchor["amount_usd"]) - sum(Decimal(charge["cost_usd"]) for charge in charges)
    updated = charges[-1]["recorded_at"] if charges else anchor["checked_at"]
    checked_at = datetime.fromisoformat(updated).astimezone(_TZ)
    return {"label": "Perplexity", "amounts": [{"amount": str(amount), "currency": "USD"}],
            "estimated": True, "checked_at": checked_at.isoformat(),
            "checked_label": checked_at.strftime("%d.%m %H:%M")}


def site_view(now: datetime | None = None) -> list[dict]:
    """Только локальные снимки для настроенных провайдеров."""
    if not enabled():
        return []
    today = (datetime.now(_TZ) if now is None else now.astimezone(_TZ)).date()
    rows = []
    for provider, label, env_key, _ in _ACCOUNTS:
        key = _account_key(provider, env_key)
        if not key:
            continue
        cached = db.get_state(f"llm_balance:{provider}", {})
        days = None
        renew = False
        if not isinstance(cached, dict) or cached.get("token_hash") != sha256(key.encode()).hexdigest():
            cached = {}
        if provider == providers.ROUTERAI:
            days = _token_days(cached, today)
            renew = cached.get("token_rejected", False) or (days is not None and days <= 0)
        checked_at = cached.get("checked_at")
        try:
            stamp = datetime.fromisoformat(checked_at) if checked_at else None
            if stamp and not stamp.tzinfo:
                raise ValueError
        except (ValueError, TypeError):
            cached, checked_at, stamp = {"failed": True}, None, None
        rows.append({"label": label, "amounts": [] if renew else cached.get("amounts", []),
                     "checked_at": checked_at,
                     "checked_label": stamp.astimezone(_TZ).strftime("%d.%m %H:%M") if stamp else "",
                     "failed": cached.get("failed", False), "token_days": days, "renew_token": renew})
    try:
        perplexity = _perplexity_site_row()
    except (AttributeError, TypeError, ValueError, InvalidOperation, KeyError):
        perplexity = None
    if perplexity is not None:
        rows.append(perplexity)
    return rows


def remind_routerai_token(now: datetime | None = None) -> None:
    """Напомнить один раз о действующем в настройках токене, который пора заменить."""
    if not enabled() or os.getenv("AUTEMN_OFFLINE") == "1":
        return
    today = datetime.now(_TZ) if now is None else now.astimezone(_TZ)
    key = _account_key(providers.ROUTERAI, _ROUTERAI_TOKEN_ENV)
    if today.hour < 9 or not key:
        return
    from tg_notifier import send_telegram_text

    with _LOCK:
        snapshot = db.get_state(_ROUTERAI_STATE, {})
        if snapshot.get("token_hash") != sha256(key.encode()).hexdigest() or snapshot.get("reminder_sent"):
            return
        days = _token_days(snapshot, today.date())
        if days is None or days > 0:
            return
        if not send_telegram_text(
            ("Сегодня истекает" if days == 0 else "Истёк") + " MCP-токен RouterAI для баланса на панели. "
            "Выпусти новый в RouterAI → Ключи → MCP-токены и замени его в MOEX Portfolio Helper.",
        ):
            raise RuntimeError("Не удалось отправить напоминание о токене RouterAI")
        db.set_state(_ROUTERAI_STATE, {**snapshot, "reminder_sent": True})


if __name__ == "__main__":
    from argparse import ArgumentParser
    from dotenv import load_dotenv

    parser = ArgumentParser(description="Сверить расчётный баланс Perplexity с остатком в кабинете.")
    parser.add_argument("amount_usd", help="Текущий остаток в USD, например 19.92")
    args = parser.parse_args()
    load_dotenv()
    try:
        set_perplexity_balance(args.amount_usd)
    except ValueError as error:
        parser.error(str(error))
