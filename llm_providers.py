"""Endpoints, credentials and chat payloads for the LLM providers."""
from __future__ import annotations

import os
import time
from types import SimpleNamespace
from typing import Any

import httpx
from dotenv import load_dotenv

load_dotenv()

DEEPSEEK = "deepseek"
KIMI = "kimi"
PERPLEXITY = "perplexity"
ROUTERAI = "routerai"
GLM = "glm"

_ENDPOINTS = {
    DEEPSEEK: ("https://api.deepseek.com", "DEEPSEEK_API_KEY"),
    KIMI: ("https://api.moonshot.ai/v1", "KIMI_API_KEY"),
    PERPLEXITY: ("https://api.perplexity.ai/v1", "PERPLEXITY_API_KEY"),
    ROUTERAI: ("https://routerai.ru/api/v1", "ROUTERAI_API_KEY"),
    GLM: ("https://open.bigmodel.cn/api/paas/v4", "GLM_API_KEY"),
}
_PLACEHOLDER_KEYS = {"", "sk-your-key-here", "your-api-key", "replace-me"}

DEEPSEEK_FLASH = "deepseek-flash"
DEEPSEEK_PRO = "deepseek-v4-pro"
KIMI_PRO = "kimi-k3.1-pro"
GLM_PRO = "glm-5.3"
PERPLEXITY_SEARCH_EFFORT = os.getenv("PERPLEXITY_SEARCH_EFFORT", "").strip() or "fast@latest"
STREAM_TIMEOUT = httpx.Timeout(connect=15.0, read=120.0, write=30.0, pool=15.0)


def _api_key(provider: str) -> str:
    return os.getenv(_ENDPOINTS[provider][1], "").strip()


def available(provider: str) -> bool:
    return _api_key(provider).lower() not in _PLACEHOLDER_KEYS


def client(provider: str, **options: Any) -> Any:
    from openai import OpenAI

    base_url, env_key = _ENDPOINTS[provider]
    api_key = _api_key(provider)
    if api_key.lower() in _PLACEHOLDER_KEYS:
        raise ValueError(f"Задайте {env_key}")
    if provider in (KIMI, GLM):
        options.setdefault("timeout", STREAM_TIMEOUT)
    return OpenAI(base_url=base_url, api_key=api_key, **options)


class RouteError(ValueError):
    """Модель отклонена локально, до запроса к провайдеру."""


def complete(api: Any, provider: str, *, model: str, thinking: bool | None = None,
             on_progress: Any = None, progress_interval: float = 15.0, **payload: Any) -> Any:
    if provider == PERPLEXITY:
        if model != PERPLEXITY_SEARCH_EFFORT:
            raise RouteError(f"Профиль {model!r} недоступен по настроенному маршруту Perplexity")
        return _search(api, model, **payload)
    if provider == DEEPSEEK:
        if not model.startswith("deepseek-") or "/" in model:
            raise RouteError(f"Модель {model!r} недоступна по прямому API DeepSeek")
        enabled = thinking if thinking is not None else model == DEEPSEEK_PRO
        payload["extra_body"] = {"thinking": {"type": "enabled" if enabled else "disabled"}}
    elif provider == KIMI:
        if model != KIMI_PRO:
            raise RouteError(f"Модель {model!r} не поддерживается этим маршрутом Kimi")
    elif provider == GLM:
        if not model.startswith("glm-"):
            raise RouteError(f"Модель {model!r} недоступна по прямому API GLM")
    elif provider == ROUTERAI and "/" not in model:
        raise RouteError(f"Для RouterAI укажите модель как производитель/модель: {model!r}")
    # Kimi и GLM — модели с размышлениями: пока сервер «думает», соединение молчит десятки
    # секунд, и промежуточные звенья рвут его по idle-таймауту (~160 с; диагноз 02.12.2026,
    # httpx2.RemoteProtocolError "Server disconnected without sending a response"). Стрим шлёт
    # порции рассуждения и держит соединение живым; текст, рассуждение и usage собираются обратно.
    if provider in (KIMI, GLM):
        return _stream_complete(api, model, on_progress=on_progress,
                                progress_interval=progress_interval, **payload)
    return api.chat.completions.create(model=model, **payload)


def _search(api: Any, effort: str, *, messages: list[dict[str, str]], temperature: float,
            max_tokens: int | None = None) -> Any:
    instructions = "\n".join(message["content"] for message in messages if message["role"] == "system")
    request = {
        "effort": effort,
        "input": [{"type": "message", **message} for message in messages if message["role"] != "system"],
        "instructions": instructions + "\nПеред ответом обязательно выполни веб-поиск.",
        "tools": [{"type": "web_search", "search_type": "fast"}],
        "max_steps": 1,
        "temperature": temperature,
    }
    if max_tokens is not None:
        request["max_output_tokens"] = max_tokens

    result = api.post("/responses", cast_to=dict, body=request)
    usage = result.get("usage") or {}
    tokens = {
        "prompt_tokens": usage.get("input_tokens", 0),
        "completion_tokens": usage.get("output_tokens", 0),
        "cost": usage.get("cost"),
    }
    output = result.get("output") or []
    content = result.get("output_text") or "".join(
        part.get("text") or ""
        for item in output if item.get("type") == "message"
        for part in item.get("content") or [] if part.get("type") == "output_text"
    )
    search_used = any(item.get("type") in ("search_results", "web_search_call") for item in output)
    search_used = search_used or bool(
        ((usage.get("tool_calls_details") or {}).get("search_web") or {}).get("invocation")
    )
    status = result.get("status")
    failure = None
    if status == "incomplete":
        finish_reason = "length"
    elif status == "completed" and search_used:
        finish_reason = "stop"
    else:
        # Без подтверждённого поиска нельзя трактовать ответ как «ничего не найдено».
        finish_reason, content = "error", ""
        failure = "нет подтверждения веб-поиска" if status == "completed" else "запрос не завершился"

    return SimpleNamespace(id=result.get("id"), model=result.get("model"), usage=tokens, failure=failure,
                           choices=[SimpleNamespace(message=SimpleNamespace(content=content),
                                                    finish_reason=finish_reason)])


class _StreamMessage(SimpleNamespace):
    """Сообщение, собранное из стрим-порций; повторяет нужную часть интерфейса pydantic-сообщения."""

    def model_dump(self, **_: Any) -> dict:
        return {"role": "assistant", "content": self.content,
                "reasoning_content": getattr(self, "reasoning_content", "")}


class _StreamResult(SimpleNamespace):
    """Ответ, собранный из стрима; повторяет интерфейс обычного chat.completion."""

    def model_dump(self) -> dict:
        msg = self.choices[0].message
        return {"model": self.model,
                "finish_reason": self.choices[0].finish_reason,
                "content": getattr(msg, "content", ""),
                "reasoning_content": getattr(msg, "reasoning_content", ""),
                "usage": self.usage.model_dump() if hasattr(self.usage, "model_dump") else None}


def _stream_complete(api: Any, model: str, *, on_progress: Any = None,
                     progress_interval: float = 15.0, **payload: Any) -> Any:
    """Стрим-вызов reasoning-модели (Kimi/GLM): собирает поток в объект той же формы, что и
    обычный ответ (choices[0].message.content / reasoning_content / finish_reason / usage)."""
    payload.pop("stream", None)
    payload.pop("stream_options", None)
    stream = api.chat.completions.create(model=model, stream=True,
                                         stream_options={"include_usage": True}, **payload)
    content, reasoning = [], []
    finish, usage, served = "stop", None, model
    t0 = time.monotonic()
    last_report = t0
    r_chars = c_chars = 0
    for chunk in stream:
        if getattr(chunk, "model", None):
            served = chunk.model
        if getattr(chunk, "usage", None):
            usage = chunk.usage
        if not chunk.choices:
            continue
        choice = chunk.choices[0]
        if choice.finish_reason:
            finish = choice.finish_reason
        delta = choice.delta
        if delta is None:
            continue
        if getattr(delta, "content", None):
            content.append(delta.content)
            c_chars += len(delta.content)
        for attr in ("reasoning_content", "reasoning"):
            val = getattr(delta, attr, None)
            if val:
                reasoning.append(val)
                r_chars += len(val)
        now = time.monotonic()
        if on_progress is not None and now - last_report >= progress_interval:
            on_progress(now - t0, r_chars, c_chars)
            last_report = now
    message = _StreamMessage(content="".join(content), reasoning_content="".join(reasoning))
    return _StreamResult(model=served, usage=usage,
                         choices=[SimpleNamespace(message=message, finish_reason=finish)])


def error_label(exc: Exception) -> str:
    """Короткое описание без тела ответа, которое может содержать ключ."""
    status = getattr(exc, "status_code", None)
    return f"{type(exc).__name__} (HTTP {status})" if isinstance(status, int) else type(exc).__name__
