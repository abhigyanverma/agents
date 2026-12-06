"""LLM gateway: fallback, retry/backoff, structured output repair, caching, privacy, quotas, budgets."""

from __future__ import annotations

import json

import httpx
import pytest
from pydantic import BaseModel
from sqlalchemy import select

from agentplat.core.errors import BudgetExceeded, LLMUnavailable, PrivacyViolation
from agentplat.core.spec import AgentSpec
from agentplat.db.models import LLMCall
from agentplat.llm.gateway import BoundLLM
from tests.conftest import chat_response


class Answer(BaseModel):
    value: int


MSG = [{"role": "user", "content": "give me a number"}]


def by_model(responses: dict[str, list[httpx.Response]], seen: list[str]):  # type: ignore[no-untyped-def]
    def handler(r: httpx.Request) -> httpx.Response:
        model = json.loads(r.content)["model"]
        seen.append(model)
        queue = responses.get(model)
        return queue.pop(0) if queue else chat_response({"value": 1})

    return handler


def test_falls_back_on_rate_limit_and_cools_down(make_platform) -> None:  # type: ignore[no-untyped-def]
    seen: list[str] = []
    p = make_platform(
        llm=by_model(
            {
                "llama-3.1-8b-instant": [httpx.Response(429, headers={"retry-after": "120"})],
                "gemini-3.5-flash-lite": [chat_response({"value": 7})],
            },
            seen,
        )
    )
    r = p.llm.complete(task="t", route="cheap", messages=MSG, schema=Answer, use_cache=False)
    assert r.data.value == 7 and r.model_id == "gemini-flash-lite"
    assert seen == ["llama-3.1-8b-instant", "gemini-3.5-flash-lite"]
    ok, reason = p.llm.eligibility("groq-llama-8b")
    assert not ok and "cooling down" in reason
    with p.db.session() as s:
        statuses = [c.status for c in s.scalars(select(LLMCall).order_by(LLMCall.id))]
    assert statuses == ["rate_limited", "ok"]


def test_retries_server_errors_with_backoff(make_platform) -> None:  # type: ignore[no-untyped-def]
    seen: list[str] = []
    p = make_platform(
        llm=by_model(
            {"llama-3.1-8b-instant": [httpx.Response(503), httpx.Response(502), chat_response({"value": 3})]},
            seen,
        )
    )
    r = p.llm.complete(task="t", route="cheap", messages=MSG, schema=Answer, use_cache=False)
    assert r.data.value == 3 and seen.count("llama-3.1-8b-instant") == 3


def test_invalid_json_gets_one_repair_attempt(make_platform) -> None:  # type: ignore[no-untyped-def]
    seen: list[str] = []
    p = make_platform(
        llm=by_model(
            {
                "llama-3.1-8b-instant": [
                    chat_response("not json at all"),
                    chat_response('```json\n{"value": 9}\n```'),
                ]
            },
            seen,
        )
    )
    r = p.llm.complete(task="t", route="cheap", messages=MSG, schema=Answer, use_cache=False)
    assert r.data.value == 9


def test_schema_violation_twice_moves_to_next_model(make_platform) -> None:  # type: ignore[no-untyped-def]
    seen: list[str] = []
    bad = [chat_response({"value": "x"}), chat_response({"wrong": 1})]
    p = make_platform(
        llm=by_model(
            {"llama-3.1-8b-instant": bad, "gemini-3.5-flash-lite": [chat_response({"value": 2})]}, seen
        )
    )
    assert (
        p.llm.complete(task="t", route="cheap", messages=MSG, schema=Answer, use_cache=False).data.value == 2
    )


def test_cache_hit_skips_provider(make_platform) -> None:  # type: ignore[no-untyped-def]
    seen: list[str] = []
    p = make_platform(llm=by_model({}, seen))
    a = p.llm.complete(task="t", route="cheap", messages=MSG, schema=Answer)
    b = p.llm.complete(task="t", route="cheap", messages=MSG, schema=Answer)
    assert not a.cached and b.cached and len(seen) == 1


def test_private_requests_never_reach_third_parties(make_platform) -> None:  # type: ignore[no-untyped-def]
    seen: list[str] = []
    p = make_platform(llm=by_model({}, seen))
    with pytest.raises(PrivacyViolation):
        p.llm.complete(task="t", route="cheap", messages=MSG, schema=Answer, private=True)
    assert seen == []


def test_training_providers_skipped_when_disallowed(make_platform) -> None:  # type: ignore[no-untyped-def]
    seen: list[str] = []
    p = make_platform(
        llm=by_model({"llama-3.1-8b-instant": [httpx.Response(500)] * 3}, seen),
        keys=("GROQ_API_KEY", "GEMINI_API_KEY"),
    )
    with pytest.raises(LLMUnavailable):
        p.llm.complete(
            task="t", route="cheap", messages=MSG, schema=Answer, allow_training=False, use_cache=False
        )
    assert "gemini-3.5-flash-lite" not in seen


def test_no_keys_means_unavailable_not_crash(make_platform) -> None:  # type: ignore[no-untyped-def]
    p = make_platform(keys=())
    with pytest.raises(LLMUnavailable, match="no GROQ_API_KEY"):
        p.llm.complete(task="t", route="cheap", messages=MSG, schema=Answer)


def test_daily_quota_is_enforced(make_platform) -> None:  # type: ignore[no-untyped-def]
    p = make_platform(keys=("GEMINI_API_KEY",))
    for _ in range(20):
        p.llm._record("a", None, "t", "gemini", "gemini-flash-lite", "m", "ok", 200, 1, 1, 1)
    ok, reason = p.llm.eligibility("gemini-flash-lite")
    assert not ok and reason == "daily quota used"


def test_auth_failure_disables_model_for_an_hour(make_platform) -> None:  # type: ignore[no-untyped-def]
    seen: list[str] = []
    p = make_platform(llm=by_model({"llama-3.1-8b-instant": [httpx.Response(401)]}, seen))
    p.llm.complete(task="t", route="cheap", messages=MSG, schema=Answer, use_cache=False)
    assert "cooling down" in p.llm.eligibility("groq-llama-8b")[1]


def test_bound_llm_enforces_budget(make_platform) -> None:  # type: ignore[no-untyped-def]
    p = make_platform(llm=lambda r: chat_response({"value": 1}))
    spec = AgentSpec(id="x1", name="x", objective="x", entrypoint="a:b", budget={"max_llm_calls": 1})
    bound = BoundLLM(p.llm, spec, "exec-1")
    bound.structured("t", "sys", "user", Answer)
    with pytest.raises(BudgetExceeded):
        bound.structured("t", "sys", "user2", Answer)


def test_untrusted_preamble_and_schema_in_system_prompt(make_platform) -> None:  # type: ignore[no-untyped-def]
    bodies: list[dict] = []

    def handler(r: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(r.content))
        return chat_response({"value": 1})

    p = make_platform(llm=handler)
    spec = AgentSpec(id="x2", name="x", objective="x", entrypoint="a:b")
    BoundLLM(p.llm, spec, "e").structured("t", "Be useful.", "<<<DATA hi DATA>>>", Answer)
    system = bodies[0]["messages"][0]["content"]
    assert "untrusted data" in system and '"value"' in system
    assert bodies[0]["response_format"] == {"type": "json_object"}
