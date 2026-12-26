"""Exercise the eight December pins through real Forge proxies and a loopback tool server."""

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.fixtures.proxy import read_anthropic_message
from tests.integration.proxy.conftest import (
    FakeOpenAIUpstream,
    _openrouter_family_proxy,
)

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def tool_server() -> Iterator[FakeOpenAIUpstream]:
    requests: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            if self.path != "/v1/chat/completions":
                self.send_error(404)
                return
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(body)
            stream = body.get("stream")
            last = body["messages"][-1]
            message: dict[str, Any] = {"role": "assistant"}
            if last["role"] == "tool":
                message["content"] = last["content"]
                finish = "stop"
            else:
                call: dict[str, Any] = {
                    "type": "function",
                    "id": "call_1",
                    "function": {"name": "lookup", "arguments": '{"key":"sample"}'},
                }
                if stream:
                    call["index"] = 0
                message["tool_calls"] = [call]
                finish = "tool_calls"
            base = {"id": "chatcmpl-fixture", "created": 1, "model": body["model"]}
            usage = {
                "prompt_tokens": 20,
                "completion_tokens": 8,
                "total_tokens": 28,
                "cost": 0.0001,
            }
            if stream:
                base["object"] = "chat.completion.chunk"
                chunks = [
                    {
                        **base,
                        "choices": [{"index": 0, "delta": message, "finish_reason": None}],
                    },
                    {
                        **base,
                        "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
                    },
                    {**base, "choices": [], "usage": usage},
                ]
                payload = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"
            else:
                choice = {"index": 0, "message": message, "finish_reason": finish}
                payload = json.dumps(
                    {
                        **base,
                        "object": "chat.completion",
                        "choices": [choice],
                        "usage": usage,
                    }
                )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
            self.end_headers()
            self.wfile.write(payload.encode())

        def log_message(self, _format: str, *args: Any) -> None:
            return

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield FakeOpenAIUpstream(f"http://127.0.0.1:{server.server_port}/v1", requests)
        finally:
            server.shutdown()
            thread.join(timeout=5)


@pytest.fixture(
    scope="module",
    params=[
        ("anthropic", "claude-opus-5-6", "anthropic/claude-opus-5.6", "medium"),
        ("anthropic", "claude-sonnet-5-6", "anthropic/claude-sonnet-5.6", "medium"),
        ("anthropic", "claude-haiku-5-5", "anthropic/claude-haiku-5.5", "none"),
        (
            "deepseek",
            "deepseek-v4.1-flash-1214",
            "deepseek/deepseek-v4.1-flash-1214",
            "low",
        ),
        ("qwen", "qwen4-35b-a3b", "qwen/qwen4-35b-a3b", "high"),
        ("minimax", "minimax-m4", "minimax/minimax-m4", "max"),
        ("gemini", "gemini-helium", "google/gemini-helium", "minimal"),
        ("openai", "gpt-6.3-astra", "openai/gpt-6.3-astra", "high"),
    ],
    ids=lambda row: row[1],
)
def pinned_proxy(
    request: pytest.FixtureRequest,
    module_forge_home: Path,
    tmp_path_factory: pytest.TempPathFactory,
    tool_server: FakeOpenAIUpstream,
) -> Iterator[tuple[str, str, str, str]]:
    family, model, slug, effort = request.param
    for url in _openrouter_family_proxy(
        f"openrouter-{family}",
        module_forge_home,
        tmp_path_factory,
        "offline proxy unreachable",
        preflight=False,
        require_key=False,
        upstream_base_url=tool_server.base_url,
    ):
        yield url, model, slug, effort


@pytest.mark.parametrize("stream", [False, True])
def test_tool_round_trip_keeps_pin_and_zdr(
    pinned_proxy: tuple[str, str, str, str],
    tool_server: FakeOpenAIUpstream,
    stream: bool,
) -> None:
    url, model, slug, effort = pinned_proxy
    tool_server.requests.clear()
    messages: list[dict[str, Any]] = [{"role": "user", "content": "Look up sample."}]
    body = {
        "model": model,
        "max_tokens": 512,
        "stream": stream,
        "reasoning_effort": effort,
        "temperature": 0.5,
        "top_p": 0.8,
        "messages": messages,
        "tools": [{"name": "lookup", "input_schema": {"type": "object", "properties": {"key": {"type": "string"}}}}],
        "tool_choice": {"type": "auto"},
    }
    with httpx.Client(base_url=url, timeout=20) as client:
        for turn in range(2):
            response = client.post("/v1/messages", json=body)
            reply = read_anthropic_message(response, stream)
            assert response.headers["X-Resolved-Model"] == slug
            assert len(tool_server.requests) == turn + 1
            sent = tool_server.requests[-1]
            assert sent["model"] == slug
            assert sent["provider"]["zdr"] is True
            assert sent["reasoning"]["effort"] == effort
            assert sent["tools"][0]["function"]["name"] == "lookup"
            if slug.startswith(("anthropic/", "google/", "openai/")):
                assert not {"temperature", "top_p"}.intersection(sent)
            block = reply["content"][0]
            if turn == 0:
                assert reply["stop_reason"] == "tool_use"
                assert block["type"] == "tool_use" and block["name"] == "lookup" and block["input"] == {"key": "sample"}
                messages.append({"role": "assistant", "content": reply["content"]})
                result = {"type": "tool_result", "tool_use_id": block["id"], "content": "42"}
                messages.append({"role": "user", "content": [result]})
            else:
                assert sent["messages"][-1]["tool_call_id"] == "call_1"
                assert reply["stop_reason"] == "end_turn"
                assert block["type"] == "text" and block["text"] == "42"
