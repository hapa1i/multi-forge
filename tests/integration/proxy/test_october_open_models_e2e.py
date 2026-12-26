"""Bounded live tool round trips for the October OpenRouter alternatives."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from tests.fixtures.proxy import read_anthropic_message

pytestmark = [pytest.mark.integration, pytest.mark.slow]


@pytest.mark.parametrize("stream", [False, True])
def test_model_tool_call_and_continuation(october_proxy: tuple[str, str, str], stream: bool) -> None:
    base_url, model, slug = october_proxy
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "Call get_value with key sample. After receiving it, reply with that value only."}
    ]
    body = {
        "model": model,
        "max_tokens": 2048,
        "stream": stream,
        "reasoning_effort": "low",
        "temperature": 0.7,
        "top_p": 0.9,
        "messages": messages,
        "tools": [
            {
                "name": "get_value",
                "description": "Return the requested value.",
                "input_schema": {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]},
            }
        ],
        "tool_choice": {"type": "auto"},
    }
    with httpx.Client(timeout=180) as client:
        health = client.get(f"{base_url}/").json()
        assert health["runtime"]["data_policy"]["zdr"] == "required"
        assert health["runtime"]["model_alternatives"]["sonnet"][model] == slug
        response = client.post(f"{base_url}/v1/messages", json=body, headers={"x-api-key": "test"})
        assert response.headers.get("X-Resolved-Model") == slug
        first = read_anthropic_message(response, stream)
        assert first["stop_reason"] == "tool_use"
        tool_calls = [block for block in first["content"] if block["type"] == "tool_use"]
        assert len(tool_calls) == 1
        tool = tool_calls[0]
        assert tool["name"] == "get_value"
        assert tool["input"] == {"key": "sample"}
        assert first["usage"]["input_tokens"] > 0
        assert first["usage"]["output_tokens"] > 0

        messages.extend(
            [
                {"role": "assistant", "content": first["content"]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tool["id"], "content": "42"}]},
            ]
        )
        response = client.post(
            f"{base_url}/v1/messages", json={**body, "max_tokens": 512}, headers={"x-api-key": "test"}
        )
        assert response.headers.get("X-Resolved-Model") == slug
        final = read_anthropic_message(response, stream)
        assert final["stop_reason"] == "end_turn"
        assert any(block["type"] == "text" and block["text"].strip() for block in final["content"])
        assert final["usage"]["output_tokens"] > 0
