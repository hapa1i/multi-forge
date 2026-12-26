"""December pins preserve identities across direct, workflow and proxy selections."""

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from forge.core.llm.clients.litellm import LiteLLMClient
from forge.core.llm.types import ModelHyperparameters
from forge.core.models import get_model_spec, resolve_model_id
from forge.core.models.direct_model import resolve_direct_model_pin
from forge.core.models.model_routes import normalize_model_route_request
from forge.core.ops.session_model_routing import (
    inspect_proxy_reference,
    plan_session_model_route,
)
from forge.proxy.reasoning import resolve_reasoning_effort_record
from forge.review.models import resolve_model_specs


@pytest.mark.parametrize(
    ("tier", "version", "default"),
    [
        ("opus", "5.6", "claude-opus-5-5"),
        ("sonnet", "5.6", "claude-sonnet-5-5"),
        ("haiku", "5.5", "claude-haiku-4-5-20251001"),
    ],
)
def test_claude_pins_are_explicit_across_transports(tier: str, version: str, default: str) -> None:
    worker = f"claude-{tier}-{version}"
    model = worker.replace(".", "-")
    slug = f"anthropic/{worker}"
    assert resolve_model_id(tier) == default
    for alias in (worker, slug, f"{tier}-{version}", f"anthropic/{model}"):
        assert resolve_model_id(alias) == model
        assert normalize_model_route_request(alias).claude_tier == tier
    canonical, alias_worker = resolve_model_specs(f"{worker},{model}")
    assert alias_worker.model_id == canonical.model_id == worker
    assert alias_worker.effective_worker_id == model
    pin = resolve_direct_model_pin(canonical.model_id)
    assert pin and pin.canonical_model == model
    for template in (
        "openrouter-anthropic",
        "litellm-anthropic",
        "litellm-anthropic-local",
    ):
        snapshot = inspect_proxy_reference(template)
        plan = plan_session_model_route(worker, explicit_proxy=snapshot)
        assert plan.selected_tier == tier
        assert plan.selected_model == (slug if template == "openrouter-anthropic" else f"anthropic/{model}")
        assert resolve_model_id(snapshot.tier_mappings[tier]) == default

    spec = get_model_spec(model)
    assert spec.supports_1m_context and spec.max_output_tokens == 128_000
    assert spec.default_reasoning_effort == "medium"
    assert spec.thinking_modes == (("adaptive", "disabled") if tier == "haiku" else ("adaptive",))
    assert spec.supports_forced_tool_choice is (tier == "haiku")
    assert not spec.supports_sampling_overrides and not spec.supports_top_p


@pytest.mark.parametrize(
    ("family", "model", "prefix", "output_limit", "effort"),
    [
        ("deepseek", "deepseek-v4.1-flash-1214", "deepseek", 943_718, "none"),
        ("qwen", "qwen4-35b-a3b", "qwen", 65_536, "none"),
        ("minimax", "minimax-m4", "minimax", 524_288, "max"),
        ("gemini", "gemini-helium", "google", 65_536, "minimal"),
        ("openai", "gpt-6.3-astra", "openai", 128_000, "max"),
    ],
)
def test_openrouter_pin_preserves_model_and_effort(
    family: str, model: str, prefix: str, output_limit: int, effort: str
) -> None:
    slug = f"{prefix}/{model}"
    assert resolve_model_id(slug) == model
    assert normalize_model_route_request(slug).route_key == model
    snapshot = inspect_proxy_reference(f"openrouter-{family}")
    assert plan_session_model_route(model, explicit_proxy=snapshot, model_tier="sonnet").selected_model == slug
    spec = get_model_spec(slug)
    assert spec.supports_images
    assert spec.max_output_tokens == output_limit
    assert (
        resolve_reasoning_effort_record(
            SimpleNamespace(reasoning_effort=effort),
            tier_override=None,
            model_id=slug,
            request_id="explicit",
        ).resolved
        == effort
    )


def test_minimax_m4_requires_thinking() -> None:
    with pytest.raises(HTTPException) as error:
        resolve_reasoning_effort_record(
            SimpleNamespace(reasoning_effort="none"),
            tier_override=None,
            model_id="minimax/minimax-m4",
            request_id="off",
        )
    assert error.value.status_code == 400


@pytest.mark.parametrize("tier", ["haiku", "sonnet", "opus"])
def test_gemini_test_gateway_serves_helium_on_every_tier(tier: str) -> None:
    snapshot = inspect_proxy_reference("litellm-gemini-test")
    plan = plan_session_model_route("gemini-helium", explicit_proxy=snapshot, model_tier=tier)
    assert plan.selected_model == "gemini/gemini-helium"
    assert plan.selected_tier == tier


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize(
    "model",
    [
        "anthropic/claude-haiku-5-5",
        "claude-haiku-5-5[1m]",
        "vertex_ai/claude-haiku-5-5",
        "gateway/vertex_ai/Claude-Haiku-5.5[1m]",
    ],
)
def test_haiku_explicit_off_survives_litellm_translation(model: str, nested: bool) -> None:
    client = LiteLLMClient(model, provider="litellm_remote")
    extra = {"request_tag": "keep"}
    if nested:
        extra["reasoning_effort"] = "none"
    params = ModelHyperparameters(
        reasoning_effort="high" if nested else "none",
        temperature=0.5,
        top_p=0.8,
        extra={"openai": {"extra_body": extra}},
    )
    kwargs, observation = client._build_request_kwargs([], None, params)
    assert kwargs["model"] == model
    assert not {"temperature", "top_p"}.intersection(kwargs)
    assert "reasoning_effort" not in kwargs
    assert kwargs["extra_body"] == {"request_tag": "keep", "thinking": {"type": "disabled"}}
    assert (observation.applied, observation.wire) == ("disabled", "thinking.type")
