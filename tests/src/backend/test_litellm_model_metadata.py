"""Verify packaged native-model metadata without LiteLLM's remote map or shared caches."""

import importlib.metadata
import json
import os
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest
import yaml

from forge.backend.creation import create_backend_config


def _packaged_cost_map() -> dict:
    distribution = importlib.metadata.distribution("litellm")
    path = Path(str(distribution.locate_file("litellm/model_prices_and_context_window_backup.json")))
    return json.loads(path.read_text())


def _backend_entry(model: str) -> dict:
    config = yaml.safe_load(create_backend_config(adapter_type="litellm").read_text())
    entry = next(entry for entry in config["model_list"] if entry["model_name"] == model)
    entry["litellm_params"]["api_key"] = "test-key"
    return entry


def _run_offline(script: str, payload: dict) -> dict:
    # Router registration changes caches beyond model_cost; isolate all of them.
    result = subprocess.run(
        [sys.executable, "-c", dedent(script)],
        input=json.dumps(payload),
        env={**os.environ, "LITELLM_LOCAL_MODEL_COST_MAP": "true"},
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return json.loads(result.stdout)


def test_astra_uses_packaged_pricing_without_a_deployment_override() -> None:
    assert "gpt-6-astra" in _packaged_cost_map()
    assert "model_info" not in _backend_entry("openai/gpt-6-astra")


@pytest.mark.parametrize(
    "model",
    [
        "gpt-6.3-astra",
        "gpt-6.2-astra",
        "gpt-6.2-sol",
        "gpt-6.1-sol",
        "gpt-6-sol",
        "gpt-6-luna",
        "claude-opus-5-6",
        "claude-sonnet-5-6",
        "claude-haiku-5-5",
        "claude-opus-5-5",
        "claude-sonnet-5-5",
        "claude-fable-5-2",
    ],
)
def test_new_model_metadata_override_is_still_needed(model: str) -> None:
    cost_map = _packaged_cost_map()
    provider = "anthropic" if model.startswith("claude-") else "openai"

    assert not {model, f"{provider}/{model}"}.intersection(cost_map), (
        f"LiteLLM now packages {model}; verify native costs/capabilities, remove its bundled model_info override, "
        "and update this boundary test."
    )


@pytest.mark.parametrize(
    "model", ["gemini-helium", "gemini-4-argon", "gemini-4-carbon", "gemini-4-neon", "gemini-4-hydrogen"]
)
def test_gemini_4_metadata_covers_both_packaged_deployment_names(model: str) -> None:
    cost_map = _packaged_cost_map()
    assert not {model, f"gemini/{model}"}.intersection(cost_map)
    canonical = _backend_entry(f"gemini/{model}")
    alias = _backend_entry(model)

    assert alias["model_info"] == canonical["model_info"]
    assert alias["litellm_params"] == canonical["litellm_params"]


@pytest.mark.parametrize(
    ("model", "cases"),
    [
        (
            "gemini/gemini-4-argon",
            [
                (100, 0, 0, 0.0002, 0.0001),
                (100, 80, 0, 0.000048, 0.0001),
                (272_001, 1_000, 0, 0.542102, 0.0001),
            ],
        ),
        (
            "gemini/gemini-4-carbon",
            [
                (100, 0, 0, 0.0002, 0.0001),
                (100, 80, 0, 0.000048, 0.0001),
                (272_001, 1_000, 0, 0.542102, 0.0001),
            ],
        ),
        (
            # Flat pricing: the long-context case must not pick up a tiered rate.
            "gemini/gemini-4-neon",
            [
                (100, 0, 0, 0.0003, 0.00015),
                (100, 80, 0, 0.000072, 0.00015),
                (272_001, 1_000, 0, 0.813153, 0.00015),
            ],
        ),
        (
            "gemini/gemini-4-hydrogen",
            [
                (100, 0, 0, 0.00015, 0.000075),
                (100, 80, 0, 0.000036, 0.000075),
                (272_001, 1_000, 0, 0.4065765, 0.000075),
            ],
        ),
        (
            "gemini/gemini-helium",
            [
                (100, 0, 0, 0.00015, 0.000075),
                (100, 80, 0, 0.000036, 0.000075),
                (272_001, 1_000, 0, 0.4065765, 0.000075),
            ],
        ),
        (
            "openai/gpt-6-astra",
            [
                (100, 0, 0, 0.001, 0.0005),
                (100, 80, 0, 0.00028, 0.0005),
                (100, 0, 100, 0.00125, 0.0005),
                (272_000, 1_000, 0, 2.711, 0.0005),
                (272_001, 1_000, 500, 5.42452, 0.00075),
            ],
        ),
        (
            "openai/gpt-6.2-astra",
            [
                (100, 0, 0, 0.0008, 0.0004),
                (100, 80, 0, 0.000192, 0.0004),
                (100, 0, 100, 0.001, 0.0004),
                (272_000, 1_000, 0, 2.1684, 0.0004),
                (272_001, 1_000, 500, 4.338816, 0.0006),
            ],
        ),
        (
            "openai/gpt-6.3-astra",
            [
                (100, 0, 0, 0.0008, 0.0004),
                (100, 80, 0, 0.000192, 0.0004),
                (100, 0, 100, 0.001, 0.0004),
                (272_000, 1_000, 0, 2.1684, 0.0004),
                (272_001, 1_000, 500, 4.338816, 0.0006),
            ],
        ),
        (
            "openai/gpt-6.2-sol",
            [
                (100, 0, 0, 0.0002, 0.0001),
                (100, 80, 0, 0.000048, 0.0001),
                (100, 0, 100, 0.00025, 0.0001),
                (272_000, 1_000, 0, 0.5421, 0.0001),
                (272_001, 1_000, 500, 1.084704, 0.00015),
            ],
        ),
        (
            "openai/gpt-6.1-sol",
            [
                (100, 0, 0, 0.0002, 0.0001),
                (100, 80, 0, 0.000048, 0.0001),
                (100, 0, 100, 0.00025, 0.0001),
                (272_000, 1_000, 0, 0.5421, 0.0001),
                (272_001, 1_000, 500, 1.084704, 0.00015),
            ],
        ),
        (
            "openai/gpt-6-sol",
            [
                (100, 0, 0, 0.0002, 0.0001),
                (100, 80, 0, 0.000056, 0.0001),
                (100, 0, 100, 0.00025, 0.0001),
                (272_000, 1_000, 0, 0.5422, 0.0001),
                (272_001, 1_000, 500, 1.084904, 0.00015),
            ],
        ),
        (
            "openai/gpt-6-luna",
            [
                (100, 0, 0, 0.00001, 0.000005),
                (100, 80, 0, 0.0000028, 0.000005),
                (100, 0, 100, 0.0000125, 0.000005),
                (272_000, 1_000, 0, 0.02711, 0.000005),
                (272_001, 1_000, 500, 0.0542452, 0.0000075),
            ],
        ),
        (
            "anthropic/claude-haiku-5-5",
            [
                (100, 0, 0, 0.00001, 0.000005),
                (100_000, 1_000, 1_000, 0.009935, 0.000005),
                (100_001, 1_000, 1_000, 0.0496755, 0.000025),
            ],
        ),
        (
            "anthropic/claude-sonnet-5-6",
            [
                (100, 0, 0, 0.0002, 0.0001),
                (100, 80, 0, 0.000048, 0.0001),
                (100, 0, 100, 0.00025, 0.0001),
                (900_000, 1_000, 0, 1.7981, 0.0001),
            ],
        ),
        (
            "anthropic/claude-sonnet-5-5",
            [
                (100, 0, 0, 0.0002, 0.0001),
                (100, 80, 0, 0.000056, 0.0001),
                (100, 0, 100, 0.00025, 0.0001),
                (900_000, 1_000, 0, 1.7982, 0.0001),
            ],
        ),
        (
            "anthropic/claude-fable-5-2",
            [
                (100, 0, 0, 0.0008, 0.0004),
                (100, 80, 0, 0.000176, 0.0004),
                (100, 0, 100, 0.001, 0.0004),
                (900_000, 1_000, 0, 7.1922, 0.0004),
            ],
        ),
        (
            "anthropic/claude-opus-5-5",
            [
                (100, 0, 0, 0.0004, 0.0002),
                (100, 80, 0, 0.000096, 0.0002),
                (100, 0, 100, 0.0005, 0.0002),
                (900_000, 1_000, 0, 3.5962, 0.0002),
            ],
        ),
        (
            "anthropic/claude-opus-5-6",
            [
                (100, 0, 0, 0.0004, 0.0002),
                (100, 80, 0, 0.000096, 0.0002),
                (100, 0, 100, 0.0005, 0.0002),
                (900_000, 1_000, 0, 3.5962, 0.0002),
            ],
        ),
    ],
)
def test_native_pricing_without_remote_model_metadata(model: str, cases: list[tuple]) -> None:
    script = """\
        import json
        import sys
        import litellm
        from forge.backend.litellm_pricing import install_pricing_backport

        install_pricing_backport()
        data = json.load(sys.stdin)
        entry = data["entry"]
        provider = entry["model_name"].split("/", 1)[0]
        router = litellm.Router(model_list=[entry])
        deployment_id = router.model_list[0]["model_info"]["id"]
        custom_pricing = "input_cost_per_token" in entry.get("model_info", {})
        cost_model = deployment_id if custom_pricing else entry["model_name"]
        results = {"tiers": []}
        for tier in data["tiers"]:
            costs = []
            response_costs = []
            for prompt, cached, writes, *_ in data["cases"]:
                usage = litellm.Usage(
                    prompt_tokens=prompt, completion_tokens=10,
                    cache_read_input_tokens=cached, cache_creation_input_tokens=writes,
                )
                costs.append(litellm.cost_per_token(
                    model=cost_model, custom_llm_provider=provider, usage_object=usage, service_tier=tier,
                ))
                response = litellm.ModelResponse(model=entry["model_name"], usage=usage, service_tier=tier)
                response_costs.append(litellm.response_cost_calculator(
                    response_object=response, model=entry["model_name"], custom_llm_provider=provider,
                    call_type="completion", optional_params={}, router_model_id=deployment_id,
                    custom_pricing=custom_pricing,
                ))
            results["tiers"].append({"costs": costs, "response_costs": response_costs})
        if provider == "anthropic":
            usage = litellm.Usage(
                prompt_tokens=100, completion_tokens=10, cache_creation_input_tokens=100,
                prompt_tokens_details={"cache_creation_token_details": {"ephemeral_1h_input_tokens": 100}},
            )
            results["hour_cache_cost"] = litellm.cost_per_token(
                model=cost_model, custom_llm_provider=provider, usage_object=usage,
            )
        print(json.dumps(results))
        """
    tiers: dict[str | None, float] = {None: 1.0}
    if model.startswith("openai/"):
        # OpenAI bills Flex at half and Fast/legacy Priority at twice the applicable standard rate.
        tiers.update({"default": 1.0, "flex": 0.5, "priority": 2.0, "fast": 2.0})
    elif model in ("gemini/gemini-helium", "gemini/gemini-4-neon", "gemini/gemini-4-hydrogen"):
        # Google bills Flex at half and Priority at 1.8 times the standard rate.
        tiers.update({"flex": 0.5, "priority": 1.8})
    entry = _backend_entry(model)
    if model.startswith("openai/gpt-6.2-"):
        tiers["ultrafast"] = 3.0
        info = entry["model_info"]
        for rate in (
            "input_cost_per_token",
            "output_cost_per_token",
            "cache_read_input_token_cost",
            "cache_creation_input_token_cost",
        ):
            long_rate = f"{rate}_above_272k_tokens"
            assert info[f"{long_rate}_ultrafast"] == pytest.approx(info[long_rate] * 3)
    actual = _run_offline(script, {"entry": entry, "cases": cases, "tiers": list(tiers)})

    for tier_result, multiplier in zip(actual["tiers"], tiers.values(), strict=True):
        for costs, response_cost, case in zip(tier_result["costs"], tier_result["response_costs"], cases, strict=True):
            _, _, _, expected_input, expected_output = case
            assert costs == pytest.approx((expected_input * multiplier, expected_output * multiplier))
            assert response_cost == pytest.approx((expected_input + expected_output) * multiplier)
    if model in ("anthropic/claude-opus-5-5", "anthropic/claude-opus-5-6"):
        assert actual["hour_cache_cost"] == pytest.approx((0.0008, 0.0002))
    elif model == "anthropic/claude-haiku-5-5":
        assert actual["hour_cache_cost"] == pytest.approx((0.00002, 0.000005))
    elif model in ("anthropic/claude-sonnet-5-5", "anthropic/claude-sonnet-5-6"):
        assert actual["hour_cache_cost"] == pytest.approx((0.0004, 0.0001))
    elif model == "anthropic/claude-fable-5-2":
        assert actual["hour_cache_cost"] == pytest.approx((0.0016, 0.0004))


@pytest.mark.parametrize(
    "model",
    [
        "anthropic/claude-opus-5-5",
        "anthropic/claude-sonnet-5-5",
        "anthropic/claude-fable-5-2",
        "anthropic/claude-haiku-5-5",
        "anthropic/claude-sonnet-5-6",
        "anthropic/claude-opus-5-6",
    ],
)
def test_claude_overrides_apply_us_inference_multiplier(model: str) -> None:
    # Anthropic bills inference_geo="us" at 1.1x for Claude 4.6+; custom deployment pricing must keep that premium.
    script = """\
        import json
        import sys
        import litellm

        entry = json.load(sys.stdin)["entry"]
        router = litellm.Router(model_list=[entry])
        deployment_id = router.model_list[0]["model_info"]["id"]
        costs = {}
        for geo in ("global", "us"):
            usage = litellm.Usage(prompt_tokens=1000, completion_tokens=100)
            usage.inference_geo = geo
            response = litellm.ModelResponse(model=entry["model_name"], usage=usage)
            costs[geo] = litellm.response_cost_calculator(
                response_object=response, model=entry["model_name"], custom_llm_provider="anthropic",
                call_type="completion", optional_params={}, router_model_id=deployment_id, custom_pricing=True,
            )
        print(json.dumps(costs))
        """
    actual = _run_offline(script, {"entry": _backend_entry(model)})

    assert actual["global"] > 0
    assert actual["us"] == pytest.approx(actual["global"] * 1.1)


@pytest.mark.parametrize("drop_params", [False, True], ids=["strict", "drop-params"])
def test_fable_52_offline_forced_tool_limitation(drop_params: bool) -> None:
    # Pin the upstream limitation until LiteLLM registers this capability for its Anthropic adapter.
    script = """\
        import json
        import sys
        import litellm
        from litellm.llms.anthropic.chat.transformation import AnthropicConfig

        data = json.load(sys.stdin)
        entry = data["entry"]
        litellm.drop_params = data["drop_params"]
        router = litellm.Router(model_list=[entry])
        deployment_id = router.model_list[0]["model_info"]["id"]
        model = entry["model_name"].split("/", 1)[1]
        flag = "supports_forced_tool_use"
        results = {
            "deployment_flag": litellm.model_cost[deployment_id].get(flag),
            "shared_flag": litellm.model_cost[entry["model_name"]].get(flag),
            "choices": [],
        }
        config = AnthropicConfig()
        choices = ["auto", "none", "required", {"type": "function", "function": {"name": "lookup"}}]
        for choice in choices:
            params = config.map_openai_params(
                non_default_params={
                    "reasoning_effort": "high", "max_tokens": 128000, "tool_choice": choice,
                    "tools": [{"type": "function", "function": {
                        "name": "lookup", "parameters": {"type": "object", "properties": {}},
                    }}],
                },
                optional_params={}, model=model, drop_params=data["drop_params"],
            )
            body = config.transform_request(
                model=model, messages=[{"role": "user", "content": "Look up the answer."}],
                optional_params=params, litellm_params={}, headers={},
            )
            results["choices"].append(body["tool_choice"])
        print(json.dumps(results))
        """
    actual = _run_offline(script, {"entry": _backend_entry("anthropic/claude-fable-5-2"), "drop_params": drop_params})

    assert actual["deployment_flag"] is False
    assert actual["shared_flag"] is None, "LiteLLM now registers the restriction; revisit the documented limitation."
    assert actual["choices"] == [
        {"type": "auto"},
        {"type": "none"},
        {"type": "any"},
        {"type": "tool", "name": "lookup"},
    ], "LiteLLM's offline forced-tool behavior changed; update this boundary test and the direct-caller guidance."


@pytest.mark.parametrize(
    "model",
    [
        "claude-opus-5-5",
        "claude-sonnet-5-5",
        "claude-fable-5-2",
        "claude-opus-5-6",
        "claude-sonnet-5-6",
        "claude-haiku-5-5",
    ],
)
def test_registered_claude_uses_native_adaptive_effort_contract(model: str) -> None:
    script = """\
        import json
        import sys
        import litellm
        from litellm.llms.anthropic.chat.transformation import AnthropicConfig

        entry = json.load(sys.stdin)["entry"]
        model = entry["model_name"].split("/", 1)[1]
        router = litellm.Router(model_list=[entry])
        config = AnthropicConfig()
        results = {}
        for effort in ("low", "medium", "high", "xhigh", "max"):
            params = config.map_openai_params(
                non_default_params={
                    "reasoning_effort": effort, "max_tokens": 128000, "tool_choice": "auto",
                    "tools": [{"type": "function", "function": {
                        "name": "lookup", "parameters": {"type": "object", "properties": {}},
                    }}],
                },
                optional_params={}, model=model, drop_params=False,
            )
            results[effort] = config.transform_request(
                model=model, messages=[{"role": "user", "content": "Hello"}],
                optional_params=params, litellm_params={}, headers={},
            )
        disabled = config.map_openai_params(
            non_default_params={"thinking": {"type": "disabled"}}, optional_params={},
            model=model, drop_params=False,
        )
        results["disabled"] = config.transform_request(
            model=model, messages=[{"role": "user", "content": "Hello"}],
            optional_params=disabled, litellm_params={}, headers={},
        )
        between_tools = config.map_openai_params(
            non_default_params={"thinking": {"type": "between_tools"}}, optional_params={},
            model=model, drop_params=False,
        )
        results["between_tools"] = config.transform_request(
            model=model, messages=[{"role": "user", "content": "Hello"}],
            optional_params=between_tools, litellm_params={}, headers={},
        )
        print(json.dumps(results))
        """
    actual = _run_offline(script, {"entry": _backend_entry(f"anthropic/{model}")})

    for effort in ("low", "medium", "high", "xhigh", "max"):
        assert actual[effort]["thinking"] == {
            "type": "adaptive",
            "display": "summarized",
        }
        assert actual[effort]["output_config"] == {"effort": effort}
        assert actual[effort]["max_tokens"] == 128_000
        assert actual[effort]["tool_choice"] == {"type": "auto"}
        assert actual[effort]["tools"][0]["name"] == "lookup"
    if model in {"claude-opus-5-5", "claude-fable-5-2", "claude-opus-5-6", "claude-sonnet-5-6"}:
        assert "thinking" not in actual["disabled"]
    else:
        assert actual["disabled"]["thinking"] == {"type": "disabled"}
    if model == "claude-sonnet-5-5":
        assert actual["between_tools"]["thinking"] == {"type": "between_tools"}
