"""Маршруты проверяются на HTTP-заглушке с настоящей сериализацией SDK."""
from __future__ import annotations

import json
from datetime import date

import httpx
import openai
import pytest

import agent_brain
import db
import llm_providers as providers
import llm_usage
import scout
import vtb_parser
import weekly_thesis


@pytest.fixture
def api(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "usage.db")
    db.init_db()
    monkeypatch.setattr(agent_brain, "_client", lambda provider=providers.DEEPSEEK: providers.client(provider))
    monkeypatch.setenv("LLM_DAILY_LIMIT_RUB", "100")
    monkeypatch.setenv("LLM_USD_RUB", "90")
    monkeypatch.setenv("MODEL_FLASH", providers.DEEPSEEK_FLASH)
    openai_client = openai.OpenAI
    captured = []
    responses = []

    def respond(request):
        captured.append((str(request.url), request.headers["authorization"], json.loads(request.content)))
        status, body = responses.pop(0)
        if isinstance(body, str):  # SSE-стрим (Kimi/GLM)
            return httpx.Response(status, content=body.encode("utf-8"),
                                  headers={"content-type": "text/event-stream"})
        return httpx.Response(status, json=body)

    def mock_client(**kwargs):
        kwargs["max_retries"] = 0
        kwargs["http_client"] = httpx.Client(transport=httpx.MockTransport(respond))
        return openai_client(**kwargs)

    monkeypatch.setattr(openai, "OpenAI", mock_client)
    return captured, responses


def _completion(content, model, usage=None):
    return 200, {
        "id": "test", "model": model, "object": "chat.completion", "created": 1,
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}],
        "usage": usage,
    }


def _stream_chunk(model, *, content=None, reasoning=None, finish_reason=None):
    delta = {}
    if content:
        delta["content"] = content
    if reasoning:
        delta["reasoning_content"] = reasoning
    return {"id": "test", "model": model, "object": "chat.completion.chunk", "created": 1,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}]}


def _stream_completion(chunks, model, usage=None):
    body = "".join("data: " + json.dumps(c, ensure_ascii=False) + "\n\n" for c in chunks)
    if usage is not None:
        body += "data: " + json.dumps({"id": "test", "model": model, "object": "chat.completion.chunk",
                                       "created": 1, "choices": [], "usage": usage}, ensure_ascii=False) + "\n\n"
    body += "data: [DONE]\n\n"
    return 200, body


def _search_response(content, usage, *, status="completed", search_used=True, served="openai/gpt-6-luna"):
    output = [{"type": "search_results", "results": []}] if search_used else []
    output.append({"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": content}]})
    return 200, {
        "id": "test", "model": served, "object": "response", "created_at": 1,
        "status": status, "output": output, "usage": usage,
    }


def test_vtb_and_chat_use_deepseek(api, monkeypatch):
    sent, responses = api
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-deepseek")
    responses.extend([
        _completion('{"qty_out": "B"}', providers.DEEPSEEK_FLASH,
                    {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}),
        _completion("Ответ", providers.DEEPSEEK_PRO,
                    {"prompt_tokens": 1200, "completion_tokens": 100, "total_tokens": 1300,
                     "prompt_cache_hit_tokens": 200, "prompt_cache_miss_tokens": 1000}),
    ])

    assert vtb_parser._llm_map_columns(("Бумага", "Количество")) == {"qty_out": 1}
    assert agent_brain._call_llm_chat([{"role": "user", "content": "вопрос"}], providers.DEEPSEEK_PRO) == (
        "Ответ", providers.DEEPSEEK_PRO,
    )

    for url, auth, payload in sent:
        assert url == "https://api.deepseek.com/chat/completions"
        assert auth == "Bearer fake-deepseek"
        assert payload["messages"]
    assert sent[0][2]["model"] == providers.DEEPSEEK_FLASH
    assert sent[0][2]["thinking"] == {"type": "disabled"}
    assert sent[1][2]["model"] == providers.DEEPSEEK_PRO
    assert sent[1][2]["thinking"] == {"type": "enabled"}
    assert llm_usage.summary()["today"]["cost_rub"] == pytest.approx((200 * 0.044 + 1000 * 1.32 + 100 * 3.96) / 1e6 * 90)


def test_scout_and_thesis_freshness_use_perplexity(api, monkeypatch):
    sent, responses = api
    monkeypatch.setenv("PERPLEXITY_API_KEY", "fake-perplexity")
    usage = {"input_tokens": 10, "output_tokens": 3, "total_tokens": 13, "cost": {"total_cost": 0.012}}
    responses.extend([
        _search_response('{"severity": "none"}', usage),
        _search_response('{"flags": []}', usage),
        _search_response('{"state": "ничего"}', usage, served="openai/gpt-5.6-luna"),
    ])

    assert scout.ask("Эмитент", date(2026, 11, 29)) == {"severity": "none"}
    assert scout.check_issuer("Эмитент", today=date(2026, 11, 29)) == {"red": False, "flags": [], "summary": ""}
    assert weekly_thesis.ask_fresh({"chain": []}, date(2026, 11, 29))["pass"]
    for url, auth, payload in sent:
        assert url == "https://api.perplexity.ai/v1/responses"
        assert auth == "Bearer fake-perplexity"
        assert payload["effort"] == "fast@latest"
        assert "model" not in payload and "reasoning" not in payload
        assert payload["max_steps"] == 1
        assert payload["tools"] == [{"type": "web_search", "search_type": "fast"}]
        assert payload["input"][0]["role"] == "user"
        assert "обязательно выполни веб-поиск" in payload["instructions"]
    assert sent[-1][2]["max_output_tokens"] == 600
    assert llm_usage.summary()["today"]["cost_rub"] == pytest.approx(3 * 0.012 * 90)
    samples = db.list_llm_samples()
    assert [row["model"] for row in samples] == ["fast@latest"] * 3
    assert [row["served_model"] for row in samples] == [
        "openai/gpt-6-luna", "openai/gpt-6-luna", "openai/gpt-5.6-luna",
    ]


def test_perplexity_failure_preserves_contract_and_daily_limit(api, monkeypatch, capsys):
    sent, responses = api
    monkeypatch.setenv("PERPLEXITY_API_KEY", "fake-perplexity")
    monkeypatch.setenv("ROUTERAI_API_KEY", "fake-routerai")
    responses.append((403, {"error": {"message": "fake-perplexity should not be printed"}}))
    assert scout.ask("Эмитент", date(2026, 11, 29)) is None
    output = capsys.readouterr().out
    assert "HTTP 403" in output and "fake-perplexity" not in output
    assert len(sent) == 1
    monkeypatch.setenv("LLM_DAILY_LIMIT_RUB", "0.2")
    responses.append(_search_response('{"flags": []}', {"input_tokens": 10, "output_tokens": 10}))
    scout.check_issuer("Эмитент", today=date(2026, 11, 29))
    assert llm_usage.budget_exceeded()
    assert scout.ask("Другой эмитент", date(2026, 11, 29)) is None
    assert len(sent) == 2


def test_search_requires_web_result_and_handling_truncation(api, monkeypatch):
    _, responses = api
    monkeypatch.setenv("PERPLEXITY_API_KEY", "fake-perplexity")
    responses.extend([
        _search_response('{"severity": "none"}', {}, search_used=False),
        _search_response('{"state": "ничего"}', {}, status="incomplete"),
        _search_response('{"severity": "none"}', {}, status="incomplete"),
    ])
    assert scout.ask("Эмитент", date(2026, 11, 29)) is None
    assert weekly_thesis.ask_fresh({"chain": []}, date(2026, 11, 29)) == {
        "pass": False, "why": "поиск не ответил (truncated)",
    }
    assert scout.ask("Эмитент", date(2026, 11, 29)) is None


def test_perplexity_bills_failed_search_without_marking_success(api, monkeypatch):
    _, responses = api
    monkeypatch.setenv("PERPLEXITY_API_KEY", "fake-perplexity")
    usage = {"input_tokens": 10, "output_tokens": 3, "cost": {"total_cost": 0.012}}
    responses.extend([
        _search_response('{"state": "ничего"}', usage, status="failed"),
        _search_response('{"severity": "none"}', usage, search_used=False),
        _search_response('{"severity": "none"}',
                         {**usage, "tool_calls_details": {"search_web": {"invocation": 1}}}, search_used=False),
    ])
    llm_usage.start_run()

    assert weekly_thesis.ask_fresh({"chain": []}, date(2026, 11, 29)) == {
        "pass": False, "why": "поиск не ответил (failed)",
    }
    assert scout.ask("Эмитент", date(2026, 11, 29)) is None
    assert llm_usage.all_failed()
    assert llm_usage.summary()["today"]["cost_rub"] == pytest.approx(2 * 0.012 * 90)
    assert scout.ask("Эмитент", date(2026, 11, 29)) == {"severity": "none"}
    assert not llm_usage.all_failed()


def test_kimi_stream_reports_progress(api, monkeypatch):
    _, responses = api
    model = providers.KIMI_PRO
    monkeypatch.setenv("KIMI_API_KEY", "fake-kimi")
    responses.append(_stream_completion([
        _stream_chunk(model, reasoning="Думаю..."),
        _stream_chunk(model, content="Ответ готов"),
        _stream_chunk(model, finish_reason="stop"),
    ], model))
    calls: list[tuple[float, int, int]] = []
    res = providers.complete(
        providers.client(providers.KIMI),
        providers.KIMI,
        model=model,
        messages=[{"role": "user", "content": "hi"}],
        on_progress=lambda elapsed, r_chars, c_chars: calls.append((elapsed, r_chars, c_chars)),
        progress_interval=0.0,
    )
    assert res.choices[0].message.content == "Ответ готов"
    assert len(calls) >= 2
    assert calls[-1][1] == len("Думаю...")
    assert calls[-1][2] == len("Ответ готов")
