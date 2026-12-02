"""Tests for forge.review.models."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from forge.core.models.catalog import get_default_model
from forge.core.runtime.registry import RUNTIMES, get_runtime
from forge.review.models import (
    AVAILABLE_MODELS,
    DEFAULT_MODELS,
    MODEL_ALIASES,
    ModelSpec,
    MultiReviewOutput,
    ReviewResult,
    _build_available_models,
    available_model_specs,
    check_model_availability,
    resolve_model_specs,
)
from forge.review.routing import derive_model_routes, preferred_proxy_for_routes

# DEFAULT_MODELS keys use canonical model names; compact names remain accepted aliases.
OPENAI_DEFAULT = get_default_model("openai", "opus")
GEMINI_DEFAULT = get_default_model("gemini", "opus")
ANTHROPIC_DEFAULT = get_default_model("anthropic", "opus")


class TestModelSpec:
    def test_dataclass_fields(self):
        spec = ModelSpec(
            name="test",
            model_id="test",
            family="openai",
            description="Test",
        )
        assert spec.name == "test"
        assert spec.model_id == "test"
        assert spec.family == "openai"
        assert spec.description == "Test"
        assert spec.runtime == "claude_code"

    def test_unknown_runtime_is_rejected(self):
        with pytest.raises(ValueError, match="Unknown runtime 'missing'"):
            ModelSpec(
                name="test",
                model_id="test",
                family="openai",
                description="Test",
                runtime="missing",
            )

    def test_registered_non_headless_runtime_is_rejected(self, monkeypatch):
        runtime = replace(get_runtime("claude_code"), id="interactive-only", headless=False)
        monkeypatch.setitem(RUNTIMES, runtime.id, runtime)

        with pytest.raises(ValueError, match="does not support headless execution"):
            ModelSpec(
                name="test",
                model_id="test",
                family="openai",
                description="Test",
                runtime=runtime.id,
            )

    def test_route_metadata_is_not_stored_on_spec(self):
        spec = ModelSpec(
            name="direct",
            model_id="direct",
            family="anthropic",
            description="Direct",
        )
        assert not hasattr(spec, "provider_refs")
        assert not hasattr(spec, "preferred_proxy")

    def test_prompt_defaults_to_none(self):
        spec = ModelSpec(
            name="test",
            model_id="test",
            family="openai",
            description="Test",
        )
        assert spec.prompt is None

    def test_prompt_can_be_set(self):
        spec = ModelSpec(
            name="test",
            model_id="test",
            family="openai",
            description="Test",
            prompt="custom",
        )
        assert spec.prompt == "custom"


class TestDefaultModels:
    @pytest.mark.parametrize(
        "default",
        [
            "gpt-6.2-astra-pro",
            "gpt-6.2-sol",
            "gpt-6.2-sol-pro",
            "gpt-6-astra",
            "gpt-6-astra-pro",
            "gpt-6.1-sol",
            "gpt-6-sol",
            "gpt-6-sol-pro",
            "gpt-6-luna",
            "gpt-6-luna-pro",
            "gpt-5.6-sol",
        ],
    )
    def test_explicit_gpt_choices_do_not_replace_the_default_worker(self, default: str) -> None:
        with patch(
            "forge.core.models.catalog.get_default_model",
            side_effect=lambda family, tier: default if family == "openai" else get_default_model(family, tier),
        ):
            models = _build_available_models()

        assert models[default].description == "Logical problems, systematic code review"
        assert models[default].model_id == default
        assert {"gpt-6-astra-pro", "gpt-5.6-sol"} <= models.keys()

    def test_astra_is_default_and_pro_and_sol_are_explicit_choices(self):
        assert OPENAI_DEFAULT == "gpt-6.2-astra"
        assert OPENAI_DEFAULT in DEFAULT_MODELS
        explicit = [
            "gpt-6.2-astra-pro",
            "gpt-6.2-sol-pro",
            "gpt-6.2-sol",
            "gpt-6-astra",
            "gpt-6-astra-pro",
            "gpt-5.6-sol",
        ]
        specs = resolve_model_specs(",".join(explicit))
        assert [spec.model_id for spec in specs] == explicit
        assert all(spec.name not in DEFAULT_MODELS for spec in specs)
        assert {route.provider for route in derive_model_routes(specs[0])} == {"openrouter"}

    @pytest.mark.parametrize(
        ("name", "family"),
        [
            ("gpt-6.1-sol", "openai"),
            ("gpt-6-sol", "openai"),
            ("gpt-6-sol-pro", "openai"),
            ("gpt-6-luna", "openai"),
            ("gpt-6-luna-pro", "openai"),
            ("gemini-4-hydrogen", "gemini"),
            ("gemini-4-carbon", "gemini"),
            ("gemini-3.1-pro-preview", "gemini"),
            ("gemini-3.8-flash", "gemini"),
            ("deepseek-v4.1-flash", "deepseek"),
            ("deepseek-v4.1-flash-1017", "deepseek"),
            ("kimi-k3.1-pro", "kimi"),
            ("minimax-m3.1-flash", "minimax"),
            ("deepseek-v4-pro-0813", "deepseek"),
            ("qwen3.8-flash", "qwen"),
            ("qwen3.8-max-0902", "qwen"),
            ("glm-5.3", "glm"),
            ("glm-5.3-flash", "glm"),
            ("glm-5.3-flashx", "glm"),
            ("claude-opus-5", "anthropic"),
            ("claude-opus-5.5", "anthropic"),
        ],
    )
    def test_new_named_workers_are_explicit_choices(self, name: str, family: str) -> None:
        [spec] = resolve_model_specs(name)

        assert spec.model_id == name
        assert spec.family == family
        assert name not in DEFAULT_MODELS
        assert derive_model_routes(spec)

    def test_default_quorum_names_are_explicit(self):
        assert list(DEFAULT_MODELS) == [OPENAI_DEFAULT, GEMINI_DEFAULT, "claude-opus"]

    def test_has_expected_entries(self):
        assert OPENAI_DEFAULT in DEFAULT_MODELS
        assert GEMINI_DEFAULT in DEFAULT_MODELS
        assert "claude-opus" in DEFAULT_MODELS

    def test_existing_catalog_entries_remain_claude_runtime(self):
        assert {spec.runtime for name, spec in AVAILABLE_MODELS.items() if name != "codex"} == {"claude_code"}

    def test_codex_is_selectable_not_default(self):
        assert "codex" in AVAILABLE_MODELS
        assert "codex" not in DEFAULT_MODELS

        spec = AVAILABLE_MODELS["codex"]
        assert spec.model_id == "codex-default"
        assert spec.family == "openai"
        assert spec.runtime == "codex"

    def test_gpt_uses_catalog_leading_proxy(self):
        routes = derive_model_routes(DEFAULT_MODELS[OPENAI_DEFAULT])
        assert preferred_proxy_for_routes(routes) == "openrouter-openai"

    def test_gpt_routes_follow_catalog_default(self):
        routes = derive_model_routes(DEFAULT_MODELS[OPENAI_DEFAULT])
        assert (routes[0].provider, routes[0].model_ref) == (
            "openrouter",
            f"openai/{OPENAI_DEFAULT}",
        )
        assert any((route.provider, route.model_ref) == ("litellm", f"openai/{OPENAI_DEFAULT}") for route in routes)

    def test_gemini_uses_catalog_leading_proxy(self):
        routes = derive_model_routes(DEFAULT_MODELS[GEMINI_DEFAULT])
        assert preferred_proxy_for_routes(routes) == "openrouter-gemini"

    def test_neon_is_default_and_prior_gemini_workers_are_retained(self):
        assert GEMINI_DEFAULT == "gemini-4-neon"
        assert MODEL_ALIASES["gemini-3.1-pro"] == "gemini-3.1-pro-preview"

        assert resolve_model_specs("gemini-4-neon")[0].name == GEMINI_DEFAULT
        specs = resolve_model_specs("gemini-4-hydrogen,gemini-4-carbon,gemini-4-argon,gemini-3.1-pro")

        assert [s.name for s in specs] == [
            "gemini-4-hydrogen",
            "gemini-4-carbon",
            "gemini-4-argon",
            "gemini-3.1-pro-preview",
        ]
        assert [s.effective_worker_id for s in specs] == [
            "gemini-4-hydrogen",
            "gemini-4-carbon",
            "gemini-4-argon",
            "gemini-3.1-pro",
        ]
        specs = specs[2:]
        assert {route.model_ref for route in derive_model_routes(specs[1])} == {
            "google/gemini-3.1-pro-preview",
            "vertex_ai/gemini-3.1-pro-preview",
            "gemini/gemini-3.1-pro-preview",
        }

    def test_claude_is_direct(self):
        spec = DEFAULT_MODELS["claude-opus"]
        assert spec.family == "anthropic"
        routes = derive_model_routes(spec)
        assert [(route.provider, route.model_ref) for route in routes] == [("direct", ANTHROPIC_DEFAULT)]

    def test_explicit_claude_48_is_selectable_not_default(self):
        assert "claude-opus-4.8" in AVAILABLE_MODELS
        assert "claude-opus-4.8" not in DEFAULT_MODELS

        spec = AVAILABLE_MODELS["claude-opus-4.8"]
        assert spec.family == "anthropic"
        assert [(route.provider, route.model_ref) for route in derive_model_routes(spec)] == [
            ("direct", "claude-opus-4-8")
        ]
        assert spec.prompt is not None
        assert spec.prompt_mode == "prefix"
        assert "file:line" in spec.prompt

    def test_claude_fable_is_selectable_direct_worker(self):
        assert "claude-fable" in AVAILABLE_MODELS
        assert "claude-fable" not in DEFAULT_MODELS

        spec = AVAILABLE_MODELS["claude-fable"]
        assert spec.family == "anthropic"
        assert [(route.provider, route.model_ref) for route in derive_model_routes(spec)] == [
            ("direct", "claude-fable-5-2")
        ]


class TestReviewResult:
    def test_success_result(self):
        r = ReviewResult(
            model_name="test",
            stdout="good output",
            stderr="",
            success=True,
            duration_seconds=1.5,
        )
        assert r.success
        assert r.error is None

    def test_failure_result(self):
        r = ReviewResult(
            model_name="test",
            stdout="",
            stderr="error output",
            success=False,
            duration_seconds=0.5,
            error="Exit code 1",
        )
        assert not r.success
        assert r.error == "Exit code 1"


class TestMultiReviewOutput:
    def test_successful_count(self):
        output = MultiReviewOutput(
            prompt="test",
            results=[
                ReviewResult("a", "ok", "", True, 1.0),
                ReviewResult("b", "", "", False, 1.0, error="fail"),
                ReviewResult("c", "ok", "", True, 1.0),
            ],
        )
        assert output.successful == 2
        assert output.failed == 1

    def test_empty_results(self):
        output = MultiReviewOutput(prompt="test")
        assert output.successful == 0
        assert output.failed == 0


class TestResolveModelSpecs:
    def test_none_returns_all_defaults(self):
        specs = resolve_model_specs(None)
        assert len(specs) == len(DEFAULT_MODELS)
        assert [s.name for s in specs] == list(DEFAULT_MODELS.keys())

    def test_empty_string_returns_all_defaults(self):
        specs = resolve_model_specs("")
        assert len(specs) == len(DEFAULT_MODELS)

    def test_specific_models_in_order(self):
        specs = resolve_model_specs(f"{OPENAI_DEFAULT},claude-opus")
        assert [s.name for s in specs] == [OPENAI_DEFAULT, "claude-opus"]

    def test_codex_resolves_with_runtime_native_identity(self):
        specs = resolve_model_specs("codex")

        assert len(specs) == 1
        assert specs[0] == AVAILABLE_MODELS["codex"]

    def test_default_resolution_excludes_codex(self):
        assert "codex" not in {spec.name for spec in resolve_model_specs(None)}

    def test_specific_direct_claude_versions_have_distinct_specs(self):
        specs = resolve_model_specs("claude-opus-4.6,claude-opus-4.8")

        assert [s.name for s in specs] == ["claude-opus-4.6", "claude-opus-4.8"]
        assert [s.effective_worker_id for s in specs] == [
            "claude-opus-4.6",
            "claude-opus-4.8",
        ]
        assert [derive_model_routes(spec)[0].model_ref for spec in specs] == [
            "claude-opus-4-6",
            "claude-opus-4-8",
        ]

    def test_unknown_model_raises(self):
        with pytest.raises(ValueError, match="nonexistent") as excinfo:
            resolve_model_specs("nonexistent")
        assert "codex" in str(excinfo.value)

    def test_mixed_valid_invalid_raises(self):
        with pytest.raises(ValueError, match="nonexistent"):
            resolve_model_specs(f"{OPENAI_DEFAULT},nonexistent")

    def test_available_model_specs_includes_selectable_extras(self):
        names = [spec.name for spec in available_model_specs()]

        assert "claude-opus" in names
        assert "claude-opus-4.6" in names
        assert "claude-opus-4.6-1m" in names
        assert "claude-opus-4.8" in names
        assert "deepseek-v4-pro" in names
        assert "minimax-m3" in names
        assert "codex" in names


DEEPSEEK_DEFAULT = get_default_model("deepseek", "opus")
MINIMAX_DEFAULT = get_default_model("minimax", "opus")
QWEN_DEFAULT = get_default_model("qwen", "opus")
GLM_DEFAULT = get_default_model("glm", "opus")
KIMI_DEFAULT = get_default_model("kimi", "opus")

# family -> (leading proxy, derived worker name, expected OpenRouter slug).
_OSS_FAMILIES = {
    "deepseek": ("openrouter-deepseek", DEEPSEEK_DEFAULT, "deepseek/deepseek-v4-pro"),
    "minimax": ("openrouter-minimax", MINIMAX_DEFAULT, "minimax/minimax-m3"),
    "qwen": ("openrouter-qwen", QWEN_DEFAULT, "qwen/qwen3.8-max"),
    "glm": ("openrouter-glm", GLM_DEFAULT, "z-ai/glm-5.4"),
    "kimi": ("openrouter-kimi", KIMI_DEFAULT, "moonshotai/kimi-k3"),
}


class TestOssWorkflowModels:
    """Open-source models are selectable but not in the default quorum."""

    @pytest.mark.parametrize(
        "family,proxy,model,slug",
        [(f, p, m, s) for f, (p, m, s) in _OSS_FAMILIES.items()],
    )
    def test_oss_model_is_selectable_not_default(self, family, proxy, model, slug):
        assert model in AVAILABLE_MODELS, f"{family} opus model '{model}' not in AVAILABLE_MODELS"
        assert model not in DEFAULT_MODELS

        spec = AVAILABLE_MODELS[model]
        assert spec.family == family
        routes = derive_model_routes(spec)
        assert preferred_proxy_for_routes(routes) == proxy
        assert (routes[0].provider, routes[0].model_ref) == ("openrouter", slug)

    def test_resolve_cheap_pair(self):
        specs = resolve_model_specs(f"{DEEPSEEK_DEFAULT},{MINIMAX_DEFAULT}")
        assert [s.name for s in specs] == [DEEPSEEK_DEFAULT, MINIMAX_DEFAULT]
        assert [preferred_proxy_for_routes(derive_model_routes(spec)) for spec in specs] == [
            "openrouter-deepseek",
            "openrouter-minimax",
        ]

    def test_resolve_mixed_oss_and_default(self):
        specs = resolve_model_specs(f"{DEEPSEEK_DEFAULT},{OPENAI_DEFAULT}")
        assert [s.name for s in specs] == [DEEPSEEK_DEFAULT, OPENAI_DEFAULT]


def _spec(
    name: str = "test-model",
    direct: bool = False,
    family: str = "openai",
) -> ModelSpec:
    model_id = "claude-opus-4-6" if direct else "gpt-5.6-sol"
    resolved_family = "anthropic" if direct else family
    return ModelSpec(
        name=name,
        model_id=model_id,
        family=resolved_family,
        description="Test",
    )


class TestCheckModelAvailability:
    @patch("forge.review.routing.derive_model_routes")
    @patch("forge.core.runtime.codex_preflight_cache.read_fresh_codex_preflight")
    def test_codex_ready_uses_cached_preflight(self, mock_read, mock_derive):
        mock_read.return_value = SimpleNamespace(ready=True, blocking_reason=None)

        result = check_model_availability([AVAILABLE_MODELS["codex"]])

        assert result[0].status == "ready"
        assert result[0].reason == ""
        mock_derive.assert_not_called()

    @patch("forge.review.routing.derive_model_routes")
    @patch(
        "forge.core.runtime.codex_preflight_cache.read_fresh_codex_preflight",
        return_value=None,
    )
    def test_codex_unavailable_when_cache_is_missing(self, _mock_read, mock_derive):
        result = check_model_availability([AVAILABLE_MODELS["codex"]])

        assert result[0].status == "unavailable"
        assert "forge runtime preflight codex" in result[0].reason
        mock_derive.assert_not_called()

    @patch("forge.review.routing.derive_model_routes")
    @patch("forge.core.runtime.codex_preflight_cache.read_fresh_codex_preflight")
    def test_codex_unavailable_when_cached_preflight_is_unready(self, mock_read, mock_derive):
        mock_read.return_value = SimpleNamespace(ready=False, blocking_reason="Codex login is required")

        result = check_model_availability([AVAILABLE_MODELS["codex"]])

        assert result[0].status == "unavailable"
        assert "Codex login is required" in result[0].reason
        assert "forge runtime preflight codex" in result[0].reason
        mock_derive.assert_not_called()

    @patch(
        "forge.core.reactive.routing.resolve_subprocess_routing",
    )
    @patch(
        "forge.core.auth.template_secrets.resolve_env_or_credential",
        return_value="sk-test",
    )
    def test_direct_ready_with_key(self, _mock_cred, _mock_routing):
        result = check_model_availability([_spec("opus", direct=True)])
        assert result[0].status == "ready"

    @patch(
        "forge.core.auth.template_secrets.resolve_env_or_credential",
        return_value=None,
    )
    def test_direct_unavailable_no_key(self, _mock_cred):
        result = check_model_availability([_spec("opus", direct=True)])
        assert result[0].status == "unavailable"
        assert "ANTHROPIC_API_KEY" in result[0].reason

    @patch(
        "forge.core.auth.template_secrets.resolve_env_or_credential",
        return_value="sk-test",
    )
    def test_explicit_direct_worker_ready_with_key(self, _mock_cred):
        result = check_model_availability([AVAILABLE_MODELS["claude-opus-4.8"]])

        assert result[0].status == "ready"

    @patch(
        "forge.core.reactive.proxy.check_proxy_reachable",
        return_value=(True, "", "http://localhost:8085"),
    )
    @patch(
        "forge.core.auth.template_secrets.resolve_env_or_credential",
        return_value="sk-test",
    )
    def test_defaults_to_all_models(self, _mock_cred, _mock_proxy):
        result = check_model_availability()
        assert len(result) == len(DEFAULT_MODELS)
