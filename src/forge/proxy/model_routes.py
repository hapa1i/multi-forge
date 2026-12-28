"""Pure helpers for the effective proxy model routes used at dispatch."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from forge.core.models.model_reference import strip_transport_model_suffix

# Full bundled-default/alternative audit against OpenRouter's ZDR endpoint
# catalog on 2026-08-21, refreshed for the September releases on 2026-09-23.
# Fable 5.2 was checked separately on 2026-11-10. On 2026-11-19, Azure listed ZDR endpoints
# for GPT-6.2 Astra/Sol, both Pro variants, and all six earlier GPT-6 Astra/Sol/Luna entries.
# The slugs in the fallback map had no eligible endpoint at their last audit.
# Keep explicit Opus 5.6 pins intact even without an eligible endpoint (2026-12-26).
# OpenRouter evaluates provider.zdr with the account and guardrail retention settings.
BUILTIN_OPENROUTER_ZDR_FALLBACKS = {
    "anthropic/claude-fable-5.2": "anthropic/claude-opus-5.5",
    "anthropic/claude-fable-5.1": "anthropic/claude-opus-5.5",
    "anthropic/claude-fable-5": "anthropic/claude-opus-5.5",
    "qwen/qwen3.6-flash": "qwen/qwen3.8-27b",
    "qwen/qwen3.6-plus": "qwen/qwen3.8-27b",
    "qwen/qwen3.6-max-preview": "qwen/qwen3.8-2.4t-a95b",
    "qwen/qwen3.7-plus": "qwen/qwen3.8-27b",
    "qwen/qwen3.7-max": "qwen/qwen3.8-2.4t-a95b",
    "qwen/qwen3.8-max": "qwen/qwen3.8-2.4t-a95b",
    "qwen/qwen3.8-flash": "qwen/qwen3.8-27b",
    "qwen/qwen3.8-max-0902": "qwen/qwen3.8-2.4t-a95b",
}


def openrouter_zdr_fallbacks(provider_config: object) -> dict[str, str]:
    """Return bundled ZDR fallbacks plus user-owned replacements."""
    fallbacks = dict(BUILTIN_OPENROUTER_ZDR_FALLBACKS)
    fallbacks.update(_field(provider_config, "zdr_fallbacks", {}))
    return fallbacks


def model_for_zdr_policy(model: str, *, provider: str, provider_config: object) -> str:
    """Apply the same OpenRouter required-ZDR substitution as dispatch."""
    if provider != "openrouter" or _field(provider_config, "allow_non_zdr", False):
        return model
    lookup = strip_transport_model_suffix(model)
    return openrouter_zdr_fallbacks(provider_config).get(lookup, model)


def requested_proxy_model_maps(
    proxy_config: Any,
) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    """Return configured nonempty tier defaults and alternatives before ZDR policy.

    These are the slugs a client requests; dispatch applies ZDR fallbacks afterwards.
    """
    provider_config = proxy_config.get_provider(proxy_config.preferred_provider)
    configured_tiers = _field(provider_config, "tiers", {})
    configured_alternatives = _field(provider_config, "model_alternatives", {})
    tiers = {tier: model for tier in ("haiku", "sonnet", "opus") if (model := _field(configured_tiers, tier))}
    alternatives = {
        tier: dict(models) for tier in ("haiku", "sonnet", "opus") if (models := _field(configured_alternatives, tier))
    }
    return tiers, alternatives


def effective_proxy_model_maps(
    proxy_config: Any,
) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    """Return effective nonempty tier defaults and alternatives after ZDR policy."""
    provider = proxy_config.preferred_provider
    provider_config = proxy_config.get_provider(provider)

    def dispatched(model: str) -> str:
        return model_for_zdr_policy(model, provider=provider, provider_config=provider_config)

    tiers, alternatives = requested_proxy_model_maps(proxy_config)
    return (
        {tier: dispatched(model) for tier, model in tiers.items()},
        {tier: {key: dispatched(model) for key, model in models.items()} for tier, models in alternatives.items()},
    )


def _field(source: object, name: str, default: Any = None) -> Any:
    """Read model-route config from mapping or schema-object representations."""
    if isinstance(source, Mapping):
        return source.get(name, default)
    return getattr(source, name, default)
