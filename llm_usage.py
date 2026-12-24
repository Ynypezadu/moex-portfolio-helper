"""Расходы на нейросети в рублях и суточный порог остановки (ЕКБ).

Суточный лимит (`DAILY_LIMIT_RUB` / `LLM_DAILY_LIMIT_RUB`) работает как порог остановки:
перед отправкой запроса проверяется уже записанный за текущий день ЕКБ расход.
Если до порога остаётся положительный запас (хотя бы 0,01 ₽), следующий запрос допускается
и его фактическая стоимость может вывести дневную сумму выше порога; дальнейшие запросы
до смены календарного дня ЕКБ блокируются.
"""
from __future__ import annotations

import fcntl
import math
import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from typing import Any, Callable, Iterator
from zoneinfo import ZoneInfo

import db
import llm_providers as providers

LOCAL_TZ = ZoneInfo("Asia/Yekaterinburg")
_LOCAL_TZ = LOCAL_TZ
_DEFAULT_DAILY_LIMIT_RUB = 100.0
DAILY_LIMIT_RUB = _DEFAULT_DAILY_LIMIT_RUB
_MONTHLY_ALERT_STATE = "llm_monthly_spend_alert"
_PAUSE_STATE = "llm_usage:pause"
# Версия локальной таблицы тарифов в коде (сверено по docs/llm-usage.md).
TARIFF_VERSION = "2026-12-05"


@dataclass
class RunContext:
    """Изолированные счётчики одного запуска задачи (ответы и сбои учёта разделены)."""

    ok: int = 0
    failed: int = 0
    accounting_failed: int = 0
    estimated_calls: int = 0
    accounting_errors: list[dict[str, Any]] = field(default_factory=list)
    tariff_warnings: list[str] = field(default_factory=list)

    def all_failed(self) -> bool:
        return self.failed > 0 and self.ok == 0

    def has_accounting_failure(self) -> bool:
        return self.accounting_failed > 0

    def snapshot(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "failed": self.failed,
            "accounting_failed": self.accounting_failed,
            "estimated_calls": self.estimated_calls,
            "all_failed": self.all_failed(),
            "accounting_errors": [dict(err) for err in self.accounting_errors],
            "tariff_warnings": list(self.tariff_warnings),
        }


# Отдельный контекст запуска на поток/корутину; суточный допуск в SQLite остаётся общим.
_current_run: ContextVar[RunContext | None] = ContextVar("llm_usage_run", default=None)


def _get_or_create_run() -> RunContext:
    ctx = _current_run.get()
    if ctx is None:
        ctx = RunContext()
        _current_run.set(ctx)
    return ctx


def _record_accounting_error(
    *,
    stage: str,
    reason: str,
    task: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    at: str | None = None,
) -> None:
    run = _get_or_create_run()
    run.accounting_failed += 1
    run.accounting_errors.append({
        "at": at or _now_local_iso(),
        "stage": stage,
        "reason": reason,
        "task": task,
        "provider": provider,
        "model": model,
    })


def _limit_rub() -> float:
    if DAILY_LIMIT_RUB != _DEFAULT_DAILY_LIMIT_RUB:
        return float(DAILY_LIMIT_RUB)
    env = (os.getenv("LLM_DAILY_LIMIT_RUB") or "").strip()
    return float(env) if env else float(DAILY_LIMIT_RUB)


def _now_local() -> datetime:
    return datetime.now(_LOCAL_TZ)


def _now_local_iso() -> str:
    return _now_local().astimezone(_LOCAL_TZ).isoformat(timespec="seconds")


def _today() -> str:
    """Календарный день учёта расходов и суточного допуска (Asia/Yekaterinburg)."""
    return _now_local().astimezone(_LOCAL_TZ).date().isoformat()


# USD за миллион токенов (кэш, обычный ввод, ответ). Берём пиковые тарифы,
# чтобы суточный лимит не зависел от китайских праздников и времени биллинга.
# https://api-docs.deepseek.com/quick_start/pricing/
_DEEPSEEK_RATES = {
    providers.DEEPSEEK_FLASH: (0.006, 0.30, 1.20),
    "deepseek-v4-flash": (0.006, 0.30, 1.20),
    providers.DEEPSEEK_PRO: (0.044, 1.32, 3.96),
}
# USD за миллион токенов (кэш, ввод, ответ) — GLM-5.3, z.ai / open.bigmodel.cn
# ($1.40 ввод, $0.26 кэш, $4.40 вывод).
_GLM_RATES = {
    providers.GLM_PRO: (0.26, 1.40, 4.40),
}
# Тариф K3.1 Pro в USD за миллион токенов: https://platform.kimi.ai/docs/pricing/chat
# Запись на 5 минут стоит как обычный ввод и уже входит в prompt_tokens.
_KIMI_RATES = {
    providers.KIMI_PRO: (0.20, 2.00, 10.00),
}
_DEFAULT_USD_RUB = 100.0


def _field(data: Any, field: str, default: Any = None) -> Any:
    return data.get(field, default) if isinstance(data, dict) else getattr(data, field, default)


def _usd_rub() -> float:
    try:
        rate = float(os.getenv("LLM_USD_RUB", "").strip() or _DEFAULT_USD_RUB)
    except ValueError:
        return _DEFAULT_USD_RUB
    return rate if math.isfinite(rate) and rate > 0 else _DEFAULT_USD_RUB


def _nonneg_int(value: Any, label: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"некорректный счётчик {label}: {value!r}")
    return value


def _nonneg_finite_float(value: Any, label: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"некорректное значение {label}: {value!r}")
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"некорректное значение {label}: {value!r}") from exc
    if not math.isfinite(num) or num < 0:
        raise ValueError(f"некорректное значение {label}: {value!r}")
    return num


def _perplexity_charge(response: Any, client: Any) -> tuple[str, str, str] | None:
    response_id = _field(response, "id")
    key = getattr(client, "api_key", None)
    if not isinstance(response_id, str) or not response_id or not isinstance(key, str) or not key:
        return None
    cost = _field(_field(response, "usage"), "cost")
    if _field(cost, "currency", "USD") != "USD":
        return None
    raw = _field(cost, "total_cost")
    try:
        amount = Decimal(str(raw))
    except InvalidOperation:
        return None
    if not amount.is_finite() or amount < 0:
        return None
    return sha256(key.encode()).hexdigest(), response_id, str(amount)


def _parse_usage(response: Any, provider: str) -> dict[str, Any]:
    """Этап распознавания и валидации счётчиков usage из ответа провайдера."""
    if provider not in (providers.ROUTERAI, providers.PERPLEXITY, providers.DEEPSEEK, providers.KIMI, providers.GLM):
        raise ValueError(f"неизвестный провайдер: {provider!r}")
    usage = _field(response, "usage")
    if usage is None:
        raise ValueError("провайдер не вернул данные о расходе")

    if provider == providers.ROUTERAI:
        raw_cost = _field(usage, "cost")
        if raw_cost is None:
            raise ValueError("провайдер не вернул данные о расходе")
        cost_val = _nonneg_finite_float(raw_cost, "usage.cost")
        raw_prompt = _field(usage, "prompt_tokens")
        raw_completion = _field(usage, "completion_tokens")
        prompt = _nonneg_int(raw_prompt, "prompt_tokens") if raw_prompt is not None else 0
        completion = _nonneg_int(raw_completion, "completion_tokens") if raw_completion is not None else 0
        return {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "provider_cost_rub": cost_val,
        }

    if provider == providers.PERPLEXITY:
        cost_obj = _field(usage, "cost")
        raw_total_usd = _field(cost_obj, "total_cost")
        raw_prompt = _field(usage, "prompt_tokens")
        raw_completion = _field(usage, "completion_tokens")
        if raw_total_usd is not None:
            currency = str(_field(cost_obj, "currency") or "USD").strip().upper()
            if currency != "USD":
                raise ValueError(f"неожиданная валюта расхода Perplexity: {currency!r}")
            total_usd = _nonneg_finite_float(raw_total_usd, "usage.cost.total_cost")
            prompt = _nonneg_int(raw_prompt, "prompt_tokens") if raw_prompt is not None else 0
            completion = _nonneg_int(raw_completion, "completion_tokens") if raw_completion is not None else 0
            return {
                "prompt_tokens": prompt,
                "completion_tokens": completion,
                "provider_cost_usd": total_usd,
            }
        prompt = _nonneg_int(raw_prompt, "prompt_tokens")
        completion = _nonneg_int(raw_completion, "completion_tokens")
        return {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "provider_cost_usd": None,
        }

    prompt = _nonneg_int(_field(usage, "prompt_tokens"), "prompt_tokens")
    completion = _nonneg_int(_field(usage, "completion_tokens"), "completion_tokens")

    if provider in (providers.KIMI, providers.GLM):
        details = _field(usage, "prompt_tokens_details")
        details_cached = _field(details, "cached_tokens")
        top_cached = _field(usage, "cached_tokens")
        if details_cached is not None and top_cached is not None:
            dc = _nonneg_int(details_cached, "prompt_tokens_details.cached_tokens")
            tc = _nonneg_int(top_cached, "cached_tokens")
            if dc != tc:
                raise ValueError(
                    f"противоречивый usage {provider}: prompt_tokens_details.cached_tokens ({dc}) != cached_tokens ({tc})"
                )
            cached = dc
        elif details_cached is not None:
            cached = _nonneg_int(details_cached, "prompt_tokens_details.cached_tokens")
        elif top_cached is not None:
            cached = _nonneg_int(top_cached, "cached_tokens")
        else:
            cached = 0
        if cached > prompt:
            raise ValueError(f"противоречивый usage {provider}: cached_tokens ({cached}) > prompt_tokens ({prompt})")
        return {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "cached_tokens": cached,
            "uncached_tokens": prompt - cached,
        }

    # DeepSeek: проверяем согласованность hit/miss с prompt_tokens.
    raw_hit = _field(usage, "prompt_cache_hit_tokens")
    raw_miss = _field(usage, "prompt_cache_miss_tokens")
    if raw_hit is not None and raw_miss is not None:
        hit = _nonneg_int(raw_hit, "prompt_cache_hit_tokens")
        miss = _nonneg_int(raw_miss, "prompt_cache_miss_tokens")
        if hit + miss != prompt:
            raise ValueError(
                f"противоречивый usage DeepSeek: hit ({hit}) + miss ({miss}) != prompt_tokens ({prompt})"
            )
        cached, uncached = hit, miss
    elif raw_hit is not None:
        hit = _nonneg_int(raw_hit, "prompt_cache_hit_tokens")
        if hit > prompt:
            raise ValueError(
                f"противоречивый usage DeepSeek: prompt_cache_hit_tokens ({hit}) > prompt_tokens ({prompt})"
            )
        cached, uncached = hit, prompt - hit
    elif raw_miss is not None:
        miss = _nonneg_int(raw_miss, "prompt_cache_miss_tokens")
        if miss > prompt:
            raise ValueError(
                f"противоречивый usage DeepSeek: prompt_cache_miss_tokens ({miss}) > prompt_tokens ({prompt})"
            )
        cached, uncached = prompt - miss, miss
    else:
        cached, uncached = 0, prompt
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "cached_tokens": cached,
        "uncached_tokens": uncached,
    }


def _resolve_rates(provider: str, model: str) -> tuple[tuple[float, float, float], bool, str, str | None]:
    """Возвращает (тарифы, точное_совпадение_модели, опорная_модель, предупреждение)."""
    if provider == providers.DEEPSEEK:
        rates = _DEEPSEEK_RATES.get(model)
        if rates:
            return rates, True, model, None
        if "flash" in (model or "").lower():
            fallback = providers.DEEPSEEK_FLASH
        else:
            fallback = providers.DEEPSEEK_PRO
        return (
            _DEEPSEEK_RATES[fallback],
            False,
            fallback,
            f"неизвестный тариф DeepSeek для {model!r}, применена расчётная ставка {fallback} (тарифы {TARIFF_VERSION})",
        )
    if provider == providers.GLM:
        rates = _GLM_RATES.get(model)
        if rates:
            return rates, True, model, None
        fallback = providers.GLM_PRO
        return (
            _GLM_RATES[fallback],
            False,
            fallback,
            f"неизвестный тариф GLM для {model!r}, применена расчётная ставка {fallback} (тарифы {TARIFF_VERSION})",
        )
    if provider == providers.KIMI:
        rates = _KIMI_RATES.get(model)
        if rates:
            return rates, True, model, None
        fallback = providers.KIMI_PRO
        return (
            _KIMI_RATES[fallback],
            False,
            fallback,
            f"неизвестный тариф Kimi для {model!r}, применена расчётная ставка {fallback} (тарифы {TARIFF_VERSION})",
        )
    raise ValueError(f"неизвестный провайдер: {provider!r}")


def _calculate_cost(parsed_usage: dict[str, Any], model: str, *, provider: str) -> dict[str, Any]:
    """Этап расчёта стоимости в рублях с пометкой расчётного тарифа и версии таблицы."""
    if provider == providers.ROUTERAI:
        cost = float(parsed_usage["provider_cost_rub"])
        result = {
            "cost_rub": cost,
            "estimated": False,
            "tariff_exact": True,
            "pricing_source": "provider_rub",
            "tariff_version": TARIFF_VERSION,
            "matched_model": model,
            "warning": None,
        }
    elif provider == providers.PERPLEXITY:
        usd_rub = _usd_rub()
        total_usd = parsed_usage["provider_cost_usd"]
        if total_usd is not None:
            cost = float(total_usd) * usd_rub
            result = {
                "cost_rub": cost,
                "estimated": True,
                "tariff_exact": True,
                "pricing_source": "provider_usd",
                "tariff_version": TARIFF_VERSION,
                "matched_model": model,
                "warning": None,
            }
        else:
            # Запас на один веб-поиск по стандартному тарифу; токены по максимальному
            # тарифу GPT-6 Luna без кэширования как ориентиру для fast (https://docs.perplexity.ai/docs/agent-api/models).
            prompt = parsed_usage["prompt_tokens"]
            completion = parsed_usage["completion_tokens"]
            total_usd = 0.0025 + (prompt * 0.20 + completion * 0.75) / 1_000_000
            cost = float(total_usd) * usd_rub
            result = {
                "cost_rub": cost,
                "estimated": True,
                "tariff_exact": False,
                "pricing_source": "fallback_heuristic",
                "tariff_version": TARIFF_VERSION,
                "matched_model": model,
                "warning": (
                    f"Perplexity не вернул usage.cost.total_cost, применена расчётная оценка "
                    f"(тарифы {TARIFF_VERSION})"
                ),
            }
    else:
        (cache_rate, input_rate, output_rate), tariff_exact, matched_model, warning = _resolve_rates(provider, model)
        cached = parsed_usage["cached_tokens"]
        uncached = parsed_usage["uncached_tokens"]
        completion = parsed_usage["completion_tokens"]
        cost = (cached * cache_rate + uncached * input_rate + completion * output_rate) / 1_000_000 * _usd_rub()
        result = {
            "cost_rub": cost,
            "estimated": True,
            "tariff_exact": tariff_exact,
            "pricing_source": "tariff_table" if tariff_exact else "fallback_tariff",
            "tariff_version": TARIFF_VERSION,
            "matched_model": matched_model,
            "warning": warning,
        }

    if not math.isfinite(result["cost_rub"]) or result["cost_rub"] < 0:
        raise ValueError("некорректные данные о расходе")
    return result


def estimate_cost(response: Any, model: str, *, provider: str = providers.ROUTERAI) -> dict[str, Any]:
    """Расчёт стоимости в рублях с валидацией usage, версией тарифов и признаком оценки."""
    parsed = _parse_usage(response, provider)
    return _calculate_cost(parsed, model, provider=provider)


def cost_rub(response: Any, model: str, *, provider: str = providers.ROUTERAI) -> float:
    return float(estimate_cost(response, model, provider=provider)["cost_rub"])


def _deepseek_rates(model: str) -> tuple[float, float, float]:
    """Тариф DeepSeek. Точное имя — из таблицы; иначе по подстроке, чтобы новый id Flash не считался по цене Pro."""
    return _resolve_rates(providers.DEEPSEEK, model)[0]


def record(response: Any, model: str, task: str | None = None,
           *, provider: str = providers.ROUTERAI, succeeded: bool = True) -> None:
    """task — какая задача агента позвала нейросеть (имя функции), чтобы видеть, что сколько стоит."""
    run = _get_or_create_run()
    if succeeded:
        run.ok += 1
    else:
        run.failed += 1
    try:
        parsed = _parse_usage(response, provider)
        cost_info = _calculate_cost(parsed, model, provider=provider)
        cost = float(cost_info["cost_rub"])
        if cost_info["warning"]:
            run.estimated_calls += 1
            run.tariff_warnings.append(cost_info["warning"])
        day = _today()
        with db.atomic():
            db.add_llm_usage(day, model, cost)
            db.add_llm_usage_task(day, task or "?", model, cost,
                                  parsed["prompt_tokens"], parsed["completion_tokens"])
    except Exception as exc:  # noqa: BLE001
        reason = str(exc).strip() if isinstance(exc, ValueError) else type(exc).__name__
        _record_accounting_error(stage="record", reason=reason or type(exc).__name__, task=task,
                                 provider=provider, model=model, at=_now_local_iso())
        print(f"[llm_usage] не удалось записать расход: {exc}")


def note_failure() -> None:
    _get_or_create_run().failed += 1


def start_run() -> RunContext:
    """Начинает новый изолированный контекст запуска для текущего потока/корутины."""
    ctx = RunContext()
    _current_run.set(ctx)
    return ctx


def current_run() -> RunContext:
    """Возвращает контекст текущего запуска (создаёт новый, если ещё не начат)."""
    return _get_or_create_run()


@contextmanager
def run_context() -> Iterator[RunContext]:
    """Изолированный контекст запуска с восстановлением внешнего контекста на выходе."""
    ctx = RunContext()
    token = _current_run.set(ctx)
    try:
        yield ctx
    finally:
        _current_run.reset(token)


def all_failed() -> bool:
    ctx = _current_run.get()
    return ctx.all_failed() if ctx is not None else False


def accounting_failed() -> bool:
    ctx = _current_run.get()
    return ctx.has_accounting_failure() if ctx is not None else False


def run_stats() -> dict[str, Any]:
    ctx = _current_run.get()
    return ctx.snapshot() if ctx is not None else RunContext().snapshot()


def _record_pause(
    day: str,
    *,
    stage: str,
    reason: str,
    task: str | None = None,
    provider: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    info = {
        "day": day,
        "at": _now_local_iso(),
        "stage": stage,
        "reason": reason,
        "task": task,
        "provider": provider,
        "model": model,
    }
    try:
        db.set_state(_PAUSE_STATE, info)
    except Exception:  # noqa: BLE001
        pass
    return info


def _clear_pause_state() -> None:
    try:
        db.set_state(_PAUSE_STATE, None)
    except Exception:  # noqa: BLE001
        pass


def pause_status(day: str | None = None) -> dict[str, Any] | None:
    """Если допуск на день (ЕКБ) приостановлен через LLM_PENDING — вернуть время и причину."""
    target_day = day or _today()
    if db.get_state(db.LLM_PENDING) != target_day:
        return None
    raw = db.get_state(_PAUSE_STATE)
    if isinstance(raw, dict) and raw.get("day") == target_day:
        return {
            "day": target_day,
            "at": raw.get("at"),
            "stage": raw.get("stage") or "unknown",
            "reason": raw.get("reason") or "есть незаписанный расход за сегодня",
            "task": raw.get("task"),
            "provider": raw.get("provider"),
            "model": raw.get("model"),
        }
    return {
        "day": target_day,
        "at": None,
        "stage": "pending",
        "reason": "есть незаписанный расход за сегодня",
        "task": None,
        "provider": None,
        "model": None,
    }


def _format_pause_message(pause: dict[str, Any]) -> str:
    details: list[str] = []
    if pause.get("at"):
        details.append(str(pause["at"]))
    if pause.get("stage"):
        details.append(f"этап={pause['stage']}")
    if pause.get("reason"):
        details.append(str(pause["reason"]))
    suffix = f" ({'; '.join(details)})" if details else ""
    return f"есть незаписанный расход за сегодня{suffix} — пропуск"


def summary() -> dict[str, Any]:
    """Расходы за сегодня и за месяц (ЕКБ), включая время и причину блокировки допуска."""
    today = _today()
    today_sum = db.sum_llm_usage(today)
    month_sum = db.sum_llm_usage(today[:7])
    try:
        limit = _limit_rub()
    except ValueError:
        limit = float("nan")
    spent = float(today_sum["cost_rub"])
    limit_valid = math.isfinite(limit) and math.isfinite(spent) and spent >= 0
    limit_reached = bool(limit_valid and 0 < limit <= spent)
    pause = pause_status(today)
    if pause is not None:
        blocked = True
        block_reason = pause["reason"]
        block_at = pause["at"]
    elif not limit_valid:
        blocked = True
        block_reason = "учёт расходов или дневной порог некорректен"
        block_at = None
    elif limit_reached:
        blocked = True
        block_reason = f"достигнут дневной порог остановки {limit:g} ₽"
        block_at = None
    else:
        blocked = False
        block_reason = None
        block_at = None
    return {
        "today": today_sum,
        "month": month_sum,
        "day": today,
        "timezone": _LOCAL_TZ.key,
        "daily_limit_rub": limit if math.isfinite(limit) else None,
        "limit_mode": "stop_threshold",
        "limit_reached": limit_reached,
        "paused": pause is not None,
        "pause": pause,
        "blocked": blocked,
        "block_reason": block_reason,
        "block_at": block_at,
        "tariff_version": TARIFF_VERSION,
    }


def monthly_alert_limit() -> float:
    """Положительный порог включает уведомление отдельно от суточного предохранителя."""
    try:
        limit = float(os.getenv("LLM_MONTHLY_ALERT_RUB", "").strip() or 0)
    except ValueError:
        return 0
    return round(limit, 2) if math.isfinite(limit) and limit > 0 else 0


def notify_monthly_spend() -> None:
    """Доставить одно сообщение за месяц. После смены месяца проверить и предыдущий, если мониторинг уже был включён."""
    limit = monthly_alert_limit()
    if not limit or os.getenv("AUTEMN_OFFLINE") == "1":
        return
    from tg_notifier import send_telegram_text

    today = datetime.fromisoformat(_today()).date()
    current = today.strftime("%Y-%m")
    previous = (today.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    with db.DB_PATH.with_suffix(".monthly.llm.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = db.get_state(_MONTHLY_ALERT_STATE) or {}
        if not state:
            state = {"started": current, "sent": []}
            db.set_state(_MONTHLY_ALERT_STATE, state)
        failed = False
        for month in (previous, current):
            if month < state["started"] or month in state["sent"]:
                continue
            spent = round(float(db.sum_llm_usage(month)["cost_rub"]), 2)
            if not math.isfinite(spent):
                raise ValueError("Некорректная месячная сумма расходов")
            if spent <= limit:
                continue
            amount = f"{spent:,.2f}".replace(",", " ").replace(".", ",")
            period = datetime.strptime(month, "%Y-%m").strftime("%m.%Y")
            if send_telegram_text(
                f"Расходы на нейросети за {period} превысили {limit:g} ₽. "
                f"По счётчику агента — {amount} ₽.",
            ):
                state["sent"] = [m for m in state["sent"] if m >= previous] + [month]
                db.set_state(_MONTHLY_ALERT_STATE, state)
            else:
                failed = True
        if failed:
            raise RuntimeError("Не удалось отправить уведомление о месячном расходе")


def _budget_status(day: str | None = None) -> tuple[bool, str]:
    """Проверяет порог остановки по уже записанному расходу за день ЕКБ и приостановку LLM_PENDING.
    Это порог остановки, а не жёсткий потолок: запрос, допущенный при spent < limit, может
    перевести дневную сумму выше порога, после чего дальнейшие запросы за этот день отклоняются."""
    target_day = day or _today()
    try:
        limit = _limit_rub()
        spent = float(db.sum_llm_usage(target_day)["cost_rub"])
        if not math.isfinite(limit) or not math.isfinite(spent) or spent < 0:
            raise ValueError("некорректная дневная сумма или лимит")
        pause = pause_status(target_day)
    except Exception:  # noqa: BLE001
        return True, "учёт расходов недоступен — пропуск"
    if 0 < limit <= spent:
        return True, f"дневной лимит {limit:g} ₽ исчерпан — пропуск"
    if pause is not None:
        return True, _format_pause_message(pause)
    return False, ""


def budget_exceeded() -> bool:
    """Закрываем допуск при достижении порога остановки, приостановке учёта или недоступном учёте."""
    return _budget_status()[0]


def skip_if_budget_exceeded() -> bool:
    skip, message = _budget_status()
    if skip:
        print(f"[llm_usage] {message}")
    return skip


def _settle_response(
    *,
    day: str,
    task: str,
    model: str,
    provider: str,
    response: Any,
    client: Any,
) -> dict[str, Any]:
    """Разделяет этапы учёта: распознавание usage -> расчёт стоимости -> атомарное списание -> приостановка."""
    stage = "usage"
    try:
        parsed_usage = _parse_usage(response, provider)
        charge = _perplexity_charge(response, client) if provider == providers.PERPLEXITY else None

        stage = "cost"
        cost_info = _calculate_cost(parsed_usage, model, provider=provider)
        cost = float(cost_info["cost_rub"])
        if cost_info["warning"]:
            run = _get_or_create_run()
            run.estimated_calls += 1
            run.tariff_warnings.append(cost_info["warning"])
            print(f"[llm_usage] {cost_info['warning']}")

        stage = "settle"
        db.settle_llm_usage(
            day,
            task,
            model,
            cost,
            parsed_usage["prompt_tokens"],
            parsed_usage["completion_tokens"],
            perplexity_charge=charge,
        )
        _clear_pause_state()
        return {"ok": True, "stage": "settled", "cost": cost_info}
    except Exception as exc:  # noqa: BLE001
        if stage == "settle":
            reason = f"ошибка записи расхода: {type(exc).__name__}"
        elif isinstance(exc, ValueError):
            reason = str(exc).strip() or type(exc).__name__
        else:
            reason = type(exc).__name__
        pause = _record_pause(
            day,
            stage=stage,
            reason=reason,
            task=task,
            provider=provider,
            model=model,
        )
        _record_accounting_error(
            stage=stage,
            reason=reason,
            task=task,
            provider=provider,
            model=model,
            at=pause["at"],
        )
        print(f"[llm_usage] расход не записан ({stage}: {reason}) — запросы на сегодня приостановлены")
        return {"ok": False, "stage": stage, "reason": reason, "pause": pause}


def complete(client_factory: Callable[[], Any], provider: str, *, model: str, task: str, **payload: Any) -> Any:
    """Один общий суточный допуск на SQLite-базу на время запроса и атомарного списания.

    Успешность ответа провайдера учитывается отдельно от сбоя учёта: полученный ответ
    возвращается вызывающему коду, а ошибка распознавания usage, расчёта или записи в БД
    фиксируется отдельно в контексте запуска и приостанавливает дальнейший допуск на день ЕКБ.
    """
    try:
        lock = db.DB_PATH.with_suffix(".llm.lock").open("a")
    except OSError:
        print("[llm_usage] блокировка учёта недоступна — пропуск")
        return None
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            day = _today()
            skip, message = _budget_status(day)
            if skip:
                print(f"[llm_usage] {message}")
                return None
        except Exception:  # noqa: BLE001
            print("[llm_usage] учёт расходов недоступен — пропуск")
            return None

        client = client_factory()
        try:
            db.set_state(db.LLM_PENDING, day)
        except Exception:  # noqa: BLE001
            print("[llm_usage] не удалось сохранить допуск — пропуск")
            return None
        _record_pause(
            day,
            stage="inflight",
            reason="запрос выполняется, списание не завершено",
            task=task,
            provider=provider,
            model=model,
        )

        # Этап 1: запрос к провайдеру.
        try:
            response = providers.complete(client, provider, model=model, **payload)
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            # 4xx (модель/ключ/лимит) и 5xx (сервер провайдера) заведомо не списывают деньги — снимаем метку.
            # Таймаут оставляем закрытым: запрос мог дойти и быть оплачен, а расход мы не увидели.
            if isinstance(exc, providers.RouteError) or status in (400, 401, 402, 403, 404, 422, 429) \
                    or (isinstance(status, int) and 500 <= status <= 599):
                db.set_state(db.LLM_PENDING, None)
                _clear_pause_state()
            else:
                reason = f"неопределённый сбой провайдера: {providers.error_label(exc)}"
                pause = _record_pause(
                    day,
                    stage="provider",
                    reason=reason,
                    task=task,
                    provider=provider,
                    model=model,
                )
                _record_accounting_error(
                    stage="provider",
                    reason=reason,
                    task=task,
                    provider=provider,
                    model=model,
                    at=pause["at"],
                )
            raise

        # Успешность ответа фиксируем отдельно от результата учёта расхода.
        run = _get_or_create_run()
        response_ok = not (provider == providers.PERPLEXITY and bool(getattr(response, "failure", None)))
        if response_ok:
            run.ok += 1
        else:
            run.failed += 1

        # Этапы 2–5: распознавание usage, расчёт стоимости, списание, при ошибке — приостановка.
        _settle_response(
            day=day,
            task=task,
            model=model,
            provider=provider,
            response=response,
            client=client,
        )
        return response
