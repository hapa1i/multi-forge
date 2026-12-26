"""Configuration schema definitions using dataclasses.

This module defines the structure of all Forge configuration using dataclasses.
Each dataclass represents a configuration section with typed fields and defaults.

The schema is hierarchical:
    ForgeConfig
    ├── proxy: ProxyConfig
    │   ├── gemini: ProviderConfig
    │   ├── openai: ProviderConfig
    │   └── litellm: ProviderConfig
    ├── session: SessionConfig
    └── (future: mcp, policy, status, etc.)

Usage:
    from forge.config import config

    model = config.proxy.litellm.tiers.opus
    overrides = config.proxy.litellm.tier_overrides.get("opus")
"""

import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from forge.core.backend_dependency import BackendDependency
from forge.core.identifiers import is_lowercase_identifier
from forge.core.models.model_routes import (
    ModelRouteCatalogError,
    normalize_model_route_request,
)
from forge.core.wire_shapes import (
    ANTHROPIC_PASSTHROUGH,
    DEFAULT_WIRE_SHAPE,
    VALID_WIRE_SHAPES,
)

logger = logging.getLogger(__name__)

# One-time-per-process latch for the relocated provider_trace inject keys (the toggle moved to
# ~/.forge/config.yaml; a config can be coerced repeatedly within a process and per-coercion
# warnings would spam).
_warned_legacy_inject_key = False

# First-release compatibility window for inert config fields. Raw config loaders
# can distinguish explicit keys from omitted defaults; dataclass construction cannot.
_warned_deprecated_config_fields: set[str] = set()
PROVIDER_CONFIG_NAMES: tuple[str, ...] = ("gemini", "openai", "litellm", "openrouter")
DEPRECATED_PROVIDER_CONFIG_FIELDS: frozenset[str] = frozenset({"enable_preamble", "openai_api_mode"})
DEPRECATED_SESSION_CONFIG_FIELDS: frozenset[str] = frozenset({"manifest_filename"})
DEPRECATED_PROXY_INSTANCE_PROVIDER_SETTINGS: frozenset[str] = frozenset({"openai_api_mode"})

# --- CONSTANTS ---

OPENAI_MODELS = [
    "gpt-4o",
    "gpt-4o-mini",
    "gpt-4.1",
    "gpt-4.1-mini",
    "gpt-5",
    "gpt-5-codex",
    "gpt-5-mini",
    "gpt-5-nano",
    "gpt-5-pro",
    "gpt-5.1",
    "gpt-5.1-codex",
    "gpt-5.1-codex-max",
    "gpt-5.1-codex-mini",
    "gpt-5.1-mini",
    "gpt-5.2",
    "gpt-5.2-codex",
    "gpt-5.2-pro",
    "gpt-5.3-codex",
    "gpt-5.5",
    "gpt-5.5-pro",
    "gpt-5.4",
    "gpt-5.4-mini",
    "gpt-5.4-nano",
    "gpt-5.4-pro",
    "gpt-5.6",
    "gpt-5.6-sol",
    "gpt-5.6-terra",
    "gpt-5.6-luna",
    "gpt-6.3-astra",
    "gpt-6.2-astra",
    "gpt-6.2-sol",
    "gpt-6.2-astra-pro",
    "gpt-6.2-sol-pro",
    "gpt-6-astra",
    "gpt-6-astra-pro",
    "gpt-6.1-sol",
    "gpt-6-sol",
    "gpt-6-sol-pro",
    "gpt-6-luna",
    "gpt-6-luna-pro",
    "o1",
    "o1-mini",
    "o3",
    "o3-mini",
    "o3-pro",
    "o4-mini",
    "o4-mini-high",
]


# --- HELPER FUNCTIONS ---


def is_openai_model(model_name: str) -> bool:
    """Check if a model name refers to an OpenAI model.

    Uses strict allowlist-only matching against OPENAI_MODELS.
    No prefix heuristics - unknown gpt-* models will return False.

    Strips known provider prefixes (openai/, anthropic/) before matching.
    """
    clean_name = model_name.lower()

    if clean_name.startswith("anthropic/"):
        clean_name = clean_name[10:]
    elif clean_name.startswith("openai/"):
        clean_name = clean_name[7:]

    return clean_name in {m.lower() for m in OPENAI_MODELS}


def _warn_deprecated_config_field(path: str, field_name: str) -> None:
    """Warn once for an explicitly present inert config field."""
    if path in _warned_deprecated_config_fields:
        return
    _warned_deprecated_config_fields.add(path)

    if field_name == "openai_api_mode":
        action = "Remove it; Forge derives the provider API transport from the configured backend and wire_shape."
    elif field_name == "manifest_filename":
        action = "Remove it; session manifests always use forge.session.json via MANIFEST_FILENAME."
    else:
        action = "Remove it from the provider block."

    logger.warning(
        "Deprecated config key '%s' has no effect. Config authored by Forge 0.9.4 or earlier remains readable for "
        "one release window. %s",
        path,
        action,
    )


def warn_deprecated_forge_config_fields(data: Mapping[str, Any]) -> None:
    """Warn for explicit compatibility-only fields in a raw Forge/template mapping."""
    proxy_data = data.get("proxy")
    if isinstance(proxy_data, Mapping):
        for provider_name in PROVIDER_CONFIG_NAMES:
            provider_data = proxy_data.get(provider_name)
            if not isinstance(provider_data, Mapping):
                continue
            for field_name in DEPRECATED_PROVIDER_CONFIG_FIELDS:
                if field_name in provider_data:
                    _warn_deprecated_config_field(f"proxy.{provider_name}.{field_name}", field_name)

    session_data = data.get("session")
    if isinstance(session_data, Mapping):
        for field_name in DEPRECATED_SESSION_CONFIG_FIELDS:
            if field_name in session_data:
                _warn_deprecated_config_field(f"session.{field_name}", field_name)


def warn_deprecated_proxy_instance_fields(data: Mapping[str, Any]) -> None:
    """Warn for explicit compatibility-only fields in a raw proxy.yaml mapping."""
    provider_settings = data.get("provider_settings")
    if not isinstance(provider_settings, Mapping):
        return
    for field_name in DEPRECATED_PROXY_INSTANCE_PROVIDER_SETTINGS:
        if field_name in provider_settings:
            _warn_deprecated_config_field(f"provider_settings.{field_name}", field_name)


# --- DATACLASSES ---


@dataclass
class TierModels:
    """Model mappings for each tier (haiku/sonnet/opus)."""

    haiku: str = ""
    sonnet: str = ""
    opus: str = ""

    def get(self, tier: str) -> str:
        """Get model for tier name."""
        return getattr(self, tier.lower(), self.sonnet)


@dataclass
class TierOverride:
    """Per-tier hyperparameter overrides.

    Use this to differentiate tiers that map to the same model.
    For example, if both sonnet and opus map to gpt-5.2, use tier_overrides
    to give opus higher reasoning_effort than sonnet.

    Values here override model catalog defaults. None means "use catalog default".
    """

    reasoning_effort: str | None = None  # none/minimal/low/medium/high/xhigh/max (model-dependent)
    verbosity: str | None = None  # low, medium, high
    temperature: float | None = None  # Override temperature for this tier
    thinking_budget_tokens: int | None = None  # For models with thinking budgets


@dataclass
class TierOverrides:
    """Per-tier overrides for hyperparameters.

    This structure allows families and proxies to customize behavior per tier,
    which is essential when multiple tiers map to the same underlying model.

    Flow:
    1. Family config defines tier_overrides as template defaults
    2. Proxy acquisition copies these to proxy overlay
    3. CLI args can override at acquisition time
    4. Proxy overlay can be modified at runtime
    """

    haiku: TierOverride | None = None
    sonnet: TierOverride | None = None
    opus: TierOverride | None = None

    def get(self, tier: str) -> TierOverride | None:
        """Get override for tier name, or None if not set."""
        return getattr(self, tier.lower(), None)


_VALID_PROMPT_CACHING_MODES = frozenset({"passthrough", "auto_inject"})


def _validate_tool_prefixes_to_ignore(value: Any) -> None:
    """Validate the shared template/instance tool-ignore shape."""
    if not isinstance(value, list) or any(not isinstance(prefix, str) for prefix in value):
        raise ValueError("Invalid tool_prefixes_to_ignore: must be a list of strings")


def _validate_model_alternatives(value: Any) -> None:
    """Validate the per-tier alias-to-backend model mapping."""
    if not isinstance(value, dict):
        raise ValueError("Invalid model_alternatives: must be a mapping of tier mappings")
    for tier, alternatives in value.items():
        if not isinstance(tier, str) or not isinstance(alternatives, dict):
            raise ValueError("Invalid model_alternatives: must be a mapping of tier mappings")
        if any(
            not isinstance(alias, str) or not alias or not isinstance(model, str) or not model
            for alias, model in alternatives.items()
        ):
            raise ValueError("Invalid model_alternatives: aliases and backend models must be non-empty strings")
        catalog_routes: dict[str, tuple[str, str]] = {}
        for alias, model in alternatives.items():
            try:
                route_key = normalize_model_route_request(alias).route_key
            except ModelRouteCatalogError:
                # Private backend slugs remain legal and retain exact-key semantics.
                continue
            prior = catalog_routes.get(route_key)
            if prior is not None and prior[1] != model:
                prior_alias, prior_model = prior
                raise ValueError(
                    f"Invalid model_alternatives.{tier}: {prior_alias!r} and {alias!r} both resolve to "
                    f"catalog model {route_key!r} but select different backend models "
                    f"({prior_model!r} and {model!r})"
                )
            catalog_routes[route_key] = (alias, model)


def _validate_zdr_fallbacks(value: Any) -> None:
    """Validate primary-to-fallback model routing for required-ZDR mode."""
    if not isinstance(value, dict):
        raise ValueError("Invalid zdr_fallbacks: must be a mapping of model IDs")
    for primary, fallback in value.items():
        if not isinstance(primary, str) or not primary.strip():
            raise ValueError("Invalid zdr_fallbacks: primary model IDs must be non-empty strings")
        if not isinstance(fallback, str) or not fallback.strip():
            raise ValueError("Invalid zdr_fallbacks: fallback model IDs must be non-empty strings")
        if primary == fallback:
            raise ValueError(f"Invalid zdr_fallbacks: {primary!r} cannot fall back to itself")


def _validate_provider_direct_fields(config: Any) -> None:
    """Validate provider fields copied unchanged into proxy instances."""
    _validate_model_alternatives(config.model_alternatives)
    if not isinstance(config.allow_non_zdr, bool):
        raise ValueError("Invalid allow_non_zdr: must be a bool")
    _validate_zdr_fallbacks(config.zdr_fallbacks)
    if not isinstance(config.prompt_caching, str) or config.prompt_caching not in _VALID_PROMPT_CACHING_MODES:
        allowed = ", ".join(sorted(_VALID_PROMPT_CACHING_MODES))
        raise ValueError(f"Invalid prompt_caching: {config.prompt_caching!r} (must be one of: {allowed})")
    if isinstance(config.auto_cache_min_tokens, bool) or not isinstance(config.auto_cache_min_tokens, int):
        raise ValueError("Invalid auto_cache_min_tokens: must be an integer")


@dataclass
class ProviderConfig:
    """Configuration for a single LLM provider (Gemini, OpenAI, LiteLLM)."""

    tiers: TierModels = field(default_factory=TierModels)
    tier_overrides: TierOverrides = field(default_factory=TierOverrides)
    model_alternatives: dict[str, dict[str, str]] = field(default_factory=dict)
    # OpenRouter privacy defaults. When false, Forge sends provider.zdr=true on
    # every request and applies any known non-ZDR model fallback before dispatch.
    allow_non_zdr: bool = False
    zdr_fallbacks: dict[str, str] = field(default_factory=dict)
    base_url: str = ""
    cache_ttl: float = 3600.0
    top_p: float | None = None
    # Deprecated compatibility inputs: raw loaders warn when explicitly present,
    # serializers omit them, and neither field has runtime behavior.
    enable_preamble: bool = False
    openai_api_mode: str = "auto"

    # Prompt caching mode (only affects Anthropic/Bedrock models via LiteLLM)
    # "passthrough": forward client cache_control unchanged (default)
    # "auto_inject": auto-add cache_control for long prompts
    prompt_caching: str = "passthrough"
    auto_cache_min_tokens: int = 1024

    # Error hint enrichment: append corrective hints to tool_result errors
    # before forwarding to the LLM, helping non-Claude models recover faster.
    error_hints: bool = False

    def __post_init__(self) -> None:
        _validate_provider_direct_fields(self)


def _coerce_optional_usd_cap(name: str, value: Any) -> float | None:
    """Coerce an optional USD cap to a positive float."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"Invalid {name}: must be a positive number of USD")
    try:
        amount = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"Invalid {name}: must be a positive number of USD") from None
    if amount <= 0:
        raise ValueError(f"Invalid {name}: must be greater than 0")
    return amount


@dataclass
class CostCaps:
    """Spend cap configuration for a proxy."""

    per_day: float | None = None  # USD, rolling 24h window
    per_month: float | None = None  # USD, calendar month

    def __post_init__(self) -> None:
        self.per_day = _coerce_optional_usd_cap("costs.caps.per_day", self.per_day)
        self.per_month = _coerce_optional_usd_cap("costs.caps.per_month", self.per_month)


def _reject_unknown_cost_keys(section: str, value: dict[Any, Any], known: set[str]) -> None:
    """Strict-reject unrecognized keys in a proxy.yaml ``costs`` section.

    Clean break: an unknown costs key (e.g. the removed ``cap_mode``) is a config
    error, not silently ignored -- a stale spend-cap setting must never appear
    accepted while quietly changing enforcement behavior. Raised as ValueError
    (config validation), not StateCorruptedError, because the fix is editing
    proxy.yaml, which ``forge clean`` never touches.
    """
    extra = sorted(str(k) for k in value if k not in known)
    if extra:
        raise ValueError(
            f"Unknown {section} key(s) in proxy.yaml: {extra}. "
            f"Valid {section} keys: {sorted(known)}. Remove the unknown key(s)."
        )


def _coerce_cost_caps(value: Any) -> CostCaps:
    """Normalize raw cost cap mappings into ``CostCaps``."""
    if value is None:
        return CostCaps()
    if isinstance(value, CostCaps):
        return value
    if not isinstance(value, dict):
        raise ValueError("Invalid costs.caps: must be a mapping")
    _reject_unknown_cost_keys("costs.caps", value, {"per_day", "per_month"})
    return CostCaps(
        per_day=value.get("per_day"),
        per_month=value.get("per_month"),
    )


@dataclass
class CostConfig:
    """Cost tracking and cap configuration for a proxy."""

    caps: CostCaps = field(default_factory=CostCaps)
    on_cap_hit: str = "reject"  # "reject" (HTTP 429) or "warn" (header only)

    on_unreported_cost: str | None = None

    def __post_init__(self) -> None:
        self.caps = _coerce_cost_caps(self.caps)
        if self.on_unreported_cost not in (None, "reject", "allow"):
            raise ValueError("costs.on_unreported_cost must be reject or allow")

        valid_actions = {"reject", "warn"}
        if self.on_cap_hit not in valid_actions:
            raise ValueError(
                f"Invalid on_cap_hit: '{self.on_cap_hit}' (must be one of: {', '.join(sorted(valid_actions))})"
            )


def _coerce_cost_config(value: Any) -> CostConfig:
    """Normalize raw proxy.yaml cost config into ``CostConfig``."""
    if value is None:
        return CostConfig()
    if isinstance(value, CostConfig):
        return value
    if not isinstance(value, dict):
        raise ValueError("Invalid costs: must be a mapping")
    _reject_unknown_cost_keys("costs", value, {"caps", "on_cap_hit", "on_unreported_cost"})
    return CostConfig(
        caps=_coerce_cost_caps(value.get("caps", {}) or {}),
        on_cap_hit=value.get("on_cap_hit", "reject"),
        on_unreported_cost=value.get("on_unreported_cost"),
    )


# --- Intercept / audit config (Phase 2 audit proxy) ---

_VALID_INTERCEPT_MODES = ("passthrough", "inspect", "override")
_VALID_GUARD_ACTIONS = ("warn", "block", "strip")
_DEFAULT_REDACT_HEADERS = (
    "authorization",
    "proxy-authorization",
    "x-api-key",
    "anthropic-api-key",
    "openai-api-key",
    "openrouter-api-key",
    "x-goog-api-key",
    "cookie",
    "set-cookie",
)


def _reject_unknown_keys(value: dict, allowed: set[str], where: str) -> None:
    """Reject unknown keys in intercept/audit config (coding-standards §5).

    Unlike CostConfig's lenient .get() coercion, intercept/audit are security
    controls: a silently-ignored typo (e.g. audit.full_body) would leave the
    control OFF without telling the user, so unknown keys are corruption here.
    """
    unknown = set(value) - allowed
    if unknown:
        raise ValueError(f"Unknown {where} key(s): {', '.join(sorted(unknown))}")


@dataclass
class InterceptOverrideConfig:
    """Override-mode mutation directives (applied only when intercept.mode='override').

    Targets are current-request control surfaces (mutation-safety invariant):
    cache-aware system-prompt augmentation and guard checks. Reasoning-effort
    pinning reuses tier_overrides.<tier>.reasoning_effort, not a field here.
    """

    system_prompt_augment: str = ""
    system_prompt_guards: list[dict[str, str]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not isinstance(self.system_prompt_augment, str):
            raise ValueError("intercept.override.system_prompt_augment must be a string")
        if not isinstance(self.system_prompt_guards, list):
            raise ValueError("intercept.override.system_prompt_guards must be a list")
        for guard in self.system_prompt_guards:
            if not isinstance(guard, dict) or "pattern" not in guard:
                raise ValueError("each intercept.override.system_prompt_guards entry needs a 'pattern' key")
            unknown = set(guard) - {"pattern", "action"}
            if unknown:
                raise ValueError(f"Unknown system_prompt_guards key(s): {', '.join(sorted(unknown))}")
            pattern = guard.get("pattern")
            if not isinstance(pattern, str) or not pattern:
                raise ValueError("system_prompt_guards 'pattern' must be a non-empty string")
            # Compile now so a bad regex fails loudly at config time, not silently at
            # runtime (a skipped guard is a disabled security control).
            try:
                re.compile(pattern)
            except re.error as e:
                raise ValueError(f"Invalid system_prompt_guards regex {pattern!r}: {e}") from e
            action = guard.get("action", "warn")
            if action not in _VALID_GUARD_ACTIONS:
                raise ValueError(
                    f"Invalid system_prompt_guards action: {action!r} (must be one of: {', '.join(_VALID_GUARD_ACTIONS)})"
                )


def _coerce_intercept_override(value: Any) -> InterceptOverrideConfig:
    if value is None:
        return InterceptOverrideConfig()
    if isinstance(value, InterceptOverrideConfig):
        return value
    if not isinstance(value, dict):
        raise ValueError("Invalid intercept.override: must be a mapping")
    _reject_unknown_keys(value, {"system_prompt_augment", "system_prompt_guards"}, "intercept.override")
    return InterceptOverrideConfig(
        system_prompt_augment=value.get("system_prompt_augment", ""),
        system_prompt_guards=value.get("system_prompt_guards", []) or [],
    )


@dataclass
class InterceptConfig:
    """Per-proxy wire-intercept mode (Phase 2 audit proxy).

    mode='passthrough' (default) leaves existing proxies unchanged: no body
    inspection, no mutation. 'inspect' observes (hash/drift/audit metadata).
    'override' additionally applies the override directives.
    """

    mode: str = "passthrough"
    override: InterceptOverrideConfig = field(default_factory=InterceptOverrideConfig)

    def __post_init__(self) -> None:
        if self.mode not in _VALID_INTERCEPT_MODES:
            raise ValueError(
                f"Invalid intercept.mode: {self.mode!r} (must be one of: {', '.join(_VALID_INTERCEPT_MODES)})"
            )
        self.override = _coerce_intercept_override(self.override)


def _coerce_intercept_config(value: Any) -> InterceptConfig:
    if value is None:
        return InterceptConfig()
    if isinstance(value, InterceptConfig):
        return value
    if not isinstance(value, dict):
        raise ValueError("Invalid intercept: must be a mapping")
    _reject_unknown_keys(value, {"mode", "override"}, "intercept")
    return InterceptConfig(
        mode=value.get("mode", "passthrough"),
        override=_coerce_intercept_override(value.get("override", {}) or {}),
    )


@dataclass
class AuditConfig:
    """Per-proxy audit logging configuration (Phase 2 audit proxy).

    Metadata-only audit is implied by intercept.mode in (inspect, override).
    audit_full_body is the high-risk opt-in for redacted full request/response
    capture. ``retention_days`` and ``max_total_mb`` are deprecated compatibility
    inputs; ``telemetry.downstream`` owns the shared shard lifecycle globally.
    """

    audit_full_body: bool = False
    redact_headers: list[str] = field(default_factory=list)
    retention_days: int = 14
    max_total_mb: int = 512

    def __post_init__(self) -> None:
        if not isinstance(self.audit_full_body, bool):
            raise ValueError("audit.audit_full_body must be a bool")
        if not isinstance(self.redact_headers, list):
            raise ValueError("audit.redact_headers must be a list")
        # bool is an int subclass; reject it explicitly so audit.retention_days=true fails.
        if isinstance(self.retention_days, bool) or not isinstance(self.retention_days, int) or self.retention_days < 0:
            raise ValueError("audit.retention_days must be a non-negative int")
        if isinstance(self.max_total_mb, bool) or not isinstance(self.max_total_mb, int) or self.max_total_mb <= 0:
            raise ValueError("audit.max_total_mb must be a positive int")
        self.redact_headers = [h.lower() for h in self.redact_headers]

    def effective_redact_headers(self) -> set[str]:
        """Return the union of default + user-configured redacted header names.

        User-supplied names are added to the defaults, never replace them — you
        cannot accidentally un-redact authorization.
        """
        return {h.lower() for h in _DEFAULT_REDACT_HEADERS} | set(self.redact_headers)


def _coerce_audit_config(value: Any) -> AuditConfig:
    if value is None:
        return AuditConfig()
    if isinstance(value, AuditConfig):
        return value
    if not isinstance(value, dict):
        raise ValueError("Invalid audit: must be a mapping")
    _reject_unknown_keys(
        value,
        {"audit_full_body", "redact_headers", "retention_days", "max_total_mb"},
        "audit",
    )
    return AuditConfig(
        audit_full_body=value.get("audit_full_body", False),
        redact_headers=value.get("redact_headers", []) or [],
        retention_days=value.get("retention_days", 14),
        max_total_mb=value.get("max_total_mb", 512),
    )


@dataclass
class ProviderTraceConfig:
    """Deprecated compatibility inputs for downstream shard retention.

    The ``inject_provider_user`` toggle is deliberately NOT here: it moved to the global
    ``~/.forge/config.yaml`` (``provider_trace.inject_provider_user``, see ``runtime_config.py``)
    so one switch governs both the proxied and the direct OpenRouter routes. Retention also moved:
    ``telemetry.downstream`` now owns the lifecycle of shared audit, cost, and provider records.
    """

    retention_days: int = 14
    max_total_mb: int = 512

    def __post_init__(self) -> None:
        # bool is an int subclass; reject it so provider_trace.retention_days=true fails loudly.
        if isinstance(self.retention_days, bool) or not isinstance(self.retention_days, int) or self.retention_days < 0:
            raise ValueError("provider_trace.retention_days must be a non-negative int")
        if isinstance(self.max_total_mb, bool) or not isinstance(self.max_total_mb, int) or self.max_total_mb <= 0:
            raise ValueError("provider_trace.max_total_mb must be a positive int")


def _warn_legacy_inject_key(message: str) -> None:
    """Surface a relocated provider_trace inject key (moved to ~/.forge/config.yaml) once per process.

    proxy.yaml is user-owned config (a system boundary): warn-and-degrade, but only once -- the
    same config can be coerced repeatedly within a process and per-coercion warnings would spam.
    """
    global _warned_legacy_inject_key
    if _warned_legacy_inject_key:
        return
    _warned_legacy_inject_key = True
    logger.warning(message)


def _coerce_provider_trace_config(value: Any) -> ProviderTraceConfig:
    if value is None:
        return ProviderTraceConfig()
    if isinstance(value, ProviderTraceConfig):
        return value
    if not isinstance(value, dict):
        raise ValueError("Invalid provider_trace: must be a mapping")
    # The inject toggle moved out of per-proxy proxy.yaml to the global
    # ~/.forge/config.yaml (provider_trace.inject_provider_user) so one switch governs both the
    # proxied and the direct OpenRouter routes. proxy.yaml is user-owned config (a system boundary,
    # not strict durable state): warn-and-degrade on the relocated inject_provider_user key rather
    # than reject (coding-standards section 5). Pop it BEFORE the strict allowlist check so it does
    # not trip _reject_unknown_keys.
    relocated = [k for k in ("inject_provider_user",) if k in value]
    if relocated:
        value = {k: v for k, v in value.items() if k not in relocated}
        _warn_legacy_inject_key(
            "provider_trace.inject_provider_user moved to ~/.forge/config.yaml and is ignored in "
            "proxy.yaml. Enable it globally with 'forge config set provider_trace.inject_provider_user=true'."
        )
    _reject_unknown_keys(value, {"retention_days", "max_total_mb"}, "provider_trace")
    return ProviderTraceConfig(
        retention_days=value.get("retention_days", 14),
        max_total_mb=value.get("max_total_mb", 512),
    )


_VALID_REQUEST_LOG_ENABLED = ("auto", "off", "on")
_VALID_REQUEST_LOG_CAPTURE = ("metadata", "redacted")


@dataclass
class RequestLogConfig:
    """Per-proxy bounded request/response diagnostics (proxy_log_hygiene).

    Controls the redacted request JSONL under ``~/.forge/logs/requests/``. There is NO
    plaintext/full body mode -- bodies are always redacted (audit policy, design_runtime.md §7.x).

    - ``enabled='auto'`` preserves the historical coupling to ``log_level=debug``; ``'on'``
      decouples bounded capture from full debug logging; ``'off'`` disables it.
    - ``body_capture``/``response_capture``: ``metadata`` (no body) vs ``redacted`` (sanitized
      structure via the audit redaction builders).
    - ``max_file_mb``/``max_total_mb``/``retention_days``: prune budgets (0 = unbounded).
    - ``stream_chunks``: opt-in bounded per-chunk debug dumps (off even at ``log_level=debug``
      by default); ``stream_chunk_max_bytes`` caps each dumped chunk (0 = a small default cap).
    """

    enabled: str = "auto"
    body_capture: str = "metadata"
    response_capture: str = "metadata"
    max_file_mb: int = 16
    max_total_mb: int = 256
    retention_days: int = 14
    stream_chunks: bool = False
    stream_chunk_max_bytes: int = 0

    def __post_init__(self) -> None:
        if self.enabled not in _VALID_REQUEST_LOG_ENABLED:
            raise ValueError(
                f"logging.requests.enabled must be one of {', '.join(_VALID_REQUEST_LOG_ENABLED)} (got {self.enabled!r})"
            )
        for fname in ("body_capture", "response_capture"):
            val = getattr(self, fname)
            if val not in _VALID_REQUEST_LOG_CAPTURE:
                hint = ""
                if val == "full":
                    hint = (
                        " There is no plaintext/full body mode -- request logging follows the audit "
                        "redacted-body policy (design_runtime.md §7.x). Use 'redacted' for sanitized structure."
                    )
                raise ValueError(
                    f"logging.requests.{fname} must be one of {', '.join(_VALID_REQUEST_LOG_CAPTURE)} "
                    f"(got {val!r})." + hint
                )
        # bool is an int subclass; reject it so logging.requests.max_file_mb=true fails loudly.
        # 0 means unbounded (matches the prune helper + global log_retention_days semantics).
        for fname in (
            "max_file_mb",
            "max_total_mb",
            "retention_days",
            "stream_chunk_max_bytes",
        ):
            val = getattr(self, fname)
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise ValueError(f"logging.requests.{fname} must be a non-negative int")
        if not isinstance(self.stream_chunks, bool):
            raise ValueError("logging.requests.stream_chunks must be a bool")


def _coerce_request_log_config(value: Any) -> RequestLogConfig:
    if value is None:
        return RequestLogConfig()
    if isinstance(value, RequestLogConfig):
        return value
    if not isinstance(value, dict):
        raise ValueError("Invalid logging.requests: must be a mapping")
    _reject_unknown_keys(
        value,
        {
            "enabled",
            "body_capture",
            "response_capture",
            "max_file_mb",
            "max_total_mb",
            "retention_days",
            "stream_chunks",
            "stream_chunk_max_bytes",
        },
        "logging.requests",
    )
    return RequestLogConfig(
        enabled=value.get("enabled", "auto"),
        body_capture=value.get("body_capture", "metadata"),
        response_capture=value.get("response_capture", "metadata"),
        max_file_mb=value.get("max_file_mb", 16),
        max_total_mb=value.get("max_total_mb", 256),
        retention_days=value.get("retention_days", 14),
        stream_chunks=value.get("stream_chunks", False),
        stream_chunk_max_bytes=value.get("stream_chunk_max_bytes", 0),
    )


@dataclass
class LoggingConfig:
    """Per-proxy logging namespace. Currently just ``requests`` (bounded request diagnostics);
    forward-compatible with future ``logging.*`` sub-blocks."""

    requests: RequestLogConfig = field(default_factory=RequestLogConfig)

    def __post_init__(self) -> None:
        self.requests = _coerce_request_log_config(self.requests)


def _coerce_logging_config(value: Any) -> LoggingConfig:
    if value is None:
        return LoggingConfig()
    if isinstance(value, LoggingConfig):
        return value
    if not isinstance(value, dict):
        raise ValueError("Invalid logging: must be a mapping")
    _reject_unknown_keys(value, {"requests"}, "logging")
    return LoggingConfig(requests=_coerce_request_log_config(value.get("requests", {}) or {}))


def _validate_wire_shape_intercept(wire_shape: str, intercept: InterceptConfig) -> None:
    """Reject intercept.mode='override' unless wire_shape='anthropic_passthrough'.

    override mutates the RAW Anthropic body, so the openai_translated path cannot apply it.
    Enforced on BOTH the running-proxy (ProxyInstanceConfig) and template (ProxyConfig) paths
    so 'forge proxy template edit' fails at edit time, not late at 'forge proxy create'.
    """
    if intercept.mode == "override" and wire_shape != ANTHROPIC_PASSTHROUGH:
        raise ValueError(
            "intercept.mode='override' requires wire_shape='anthropic_passthrough' "
            "(override applies to the raw passthrough body only). "
            "Set wire_shape: anthropic_passthrough, or use intercept.mode: inspect."
        )


def _coerce_wire_shape(value: Any) -> str:
    if value not in VALID_WIRE_SHAPES:
        raise ValueError(f"Invalid wire_shape: {value!r} (must be one of: {', '.join(VALID_WIRE_SHAPES)})")
    return value


# Shared per-proxy config blocks: this one declaration drives both dataclasses'
# block coercion (ProxyConfig + ProxyInstanceConfig __post_init__) and every
# enumeration of the blocks in loader.py (both hops) and proxy_orchestrator.py
# (template -> proxy.yaml creation). Closes the silent-drop class where a block
# added to the dataclasses but not every hop loads in unit tests yet never
# reaches the running proxy (this shipped for provider_trace).
PROXY_BLOCK_COERCERS: dict[str, Callable[[Any], Any]] = {
    "costs": _coerce_cost_config,
    "wire_shape": _coerce_wire_shape,
    "intercept": _coerce_intercept_config,
    "audit": _coerce_audit_config,
    "provider_trace": _coerce_provider_trace_config,
    "logging": _coerce_logging_config,
}
PROXY_BLOCK_FIELDS: tuple[str, ...] = tuple(PROXY_BLOCK_COERCERS)

# Shared non-block fields both proxy dataclasses carry unchanged. This declaration
# drives template -> instance creation plus both loader hops. Any OTHER field added
# to both dataclasses must join this set or PROXY_BLOCK_COERCERS; the structural
# tests make the dataclass intersection a closed contract.
PROXY_SHARED_NON_BLOCK_FIELDS: frozenset[str] = frozenset(
    {"backend", "default_tier", "family", "tool_prefixes_to_ignore"}
)

# Same-name provider fields copied unchanged through ProxyInstanceConfig. ``tiers``
# and ``tier_overrides`` are deliberately excluded: creation rebuilds tiers and
# merges CLI overrides, so their transformed transport remains explicit.
PROXY_PROVIDER_DIRECT_FIELDS: tuple[str, ...] = (
    "allow_non_zdr",
    "model_alternatives",
    "prompt_caching",
    "auto_cache_min_tokens",
    "zdr_fallbacks",
)
PROXY_PROVIDER_TRANSFORMED_FIELDS: frozenset[str] = frozenset({"tier_overrides", "tiers"})


def validate_unreported_cost_policy(backend: str, provider: str, base_url: str) -> None:
    """Require a direct Responses source and preserve its destination validation error."""
    from forge.backend.responses import resolve_responses_source

    if provider != "openrouter" or resolve_responses_source(backend, provider, DEFAULT_WIRE_SHAPE, base_url) is None:
        raise ValueError("costs.on_unreported_cost applies only to direct OpenRouter Responses.")


def _coerce_proxy_blocks(cfg: Any) -> None:
    """Coerce the shared per-proxy blocks before checking route-specific settings."""
    for name, coercer in PROXY_BLOCK_COERCERS.items():
        setattr(cfg, name, coercer(getattr(cfg, name)))
    _validate_wire_shape_intercept(cfg.wire_shape, cfg.intercept)
    if cfg.costs.on_unreported_cost is not None:
        if isinstance(cfg, ProxyInstanceConfig):
            provider, base = cfg.provider, cfg.upstream_base_url
        else:
            provider, base = cfg.preferred_provider, cfg.get_provider().base_url
        validate_unreported_cost_policy(cfg.backend, provider, base)


_VALID_DEFAULT_TIERS = frozenset({"haiku", "sonnet", "opus"})


def _validate_default_tier(default_tier: str) -> None:
    """Reject a default_tier outside the user-facing tier allowlist.

    Enforced on BOTH ProxyConfig (template path) and ProxyInstanceConfig (running
    proxy) so a bad default_tier fails at 'forge proxy template edit', not late at
    'forge proxy create'.
    """
    if default_tier not in _VALID_DEFAULT_TIERS:
        raise ValueError(
            f"Invalid default_tier: '{default_tier}' (must be one of: {', '.join(sorted(_VALID_DEFAULT_TIERS))})"
        )


def _validate_proxy_backend(backend: object) -> None:
    """Require blank or canonical-form backend identity without catalog lookup."""
    if not isinstance(backend, str):
        raise ValueError("proxy.backend must be a string")
    if backend and not is_lowercase_identifier(backend):
        raise ValueError(
            f"Invalid proxy.backend: {backend!r} (must start with a lowercase letter or digit and contain only "
            "lowercase letters, digits, '.', '_', or '-')"
        )


@dataclass
class ProxyConfig:
    """Proxy server configuration."""

    gemini: ProviderConfig = field(default_factory=ProviderConfig)
    openai: ProviderConfig = field(default_factory=ProviderConfig)
    litellm: ProviderConfig = field(default_factory=ProviderConfig)
    openrouter: ProviderConfig = field(default_factory=ProviderConfig)

    family: str = ""  # model family (e.g., "openai", "anthropic", "gemini")
    preferred_provider: str = ""  # set by --template flag
    backend: str = ""  # canonical backend instance id (e.g., "openrouter", "litellm-gemini-local")
    active_template: str = ""
    default_tier: str = "sonnet"
    backend_dependency: BackendDependency | None = None
    default_port: int = 8082
    host: str = "127.0.0.1"
    tool_prefixes_to_ignore: list[str] = field(default_factory=list)
    costs: CostConfig = field(default_factory=CostConfig)
    wire_shape: str = DEFAULT_WIRE_SHAPE
    intercept: InterceptConfig = field(default_factory=InterceptConfig)
    audit: AuditConfig = field(default_factory=AuditConfig)
    provider_trace: ProviderTraceConfig = field(default_factory=ProviderTraceConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)

    def __post_init__(self) -> None:
        # Templates carry the shared per-proxy blocks plus default_tier/tier_overrides;
        # coerce + validate here so an invalid combo is rejected at 'forge proxy template
        # edit', not late at 'forge proxy create' (parity with ProxyInstanceConfig).
        _validate_proxy_backend(self.backend)
        _validate_tool_prefixes_to_ignore(self.tool_prefixes_to_ignore)
        _coerce_proxy_blocks(self)
        _validate_default_tier(self.default_tier)
        # Per-provider overrides: the constraint check skips tiers with no model, so empty/partial
        # providers no-op and only a concrete unsupported override (its tier's model set) is
        # rejected -- no false positives on templates whose model mapping resolves later.
        for _prov in (self.gemini, self.openai, self.litellm, self.openrouter):
            _validate_static_tier_override_constraints(_prov.tiers, _prov.tier_overrides)

    def get_provider(self, name: str | None = None) -> ProviderConfig:
        """Get provider config by name, defaulting to preferred_provider."""
        provider = name or self.preferred_provider or "litellm"
        return getattr(self, provider, self.litellm)

    def get_model_for_tier(self, tier: str) -> str:
        """Get the configured model for a tier based on preferred_provider."""
        provider = self.get_provider()
        return provider.tiers.get(tier)


@dataclass
class SessionConfig:
    """Session management configuration."""

    default_tier: str = "sonnet"
    # Deprecated compatibility input; MANIFEST_FILENAME is the path authority.
    manifest_filename: str = "forge.session.json"
    forge_home: str = ""  # default: ~/.forge


@dataclass
class ProxyInstanceConfig:
    """Complete proxy instance configuration owned by the user.

    Unlike the previous overlay model where proxies only stored tier_overrides
    and merged with templates at runtime, this dataclass contains the full
    configuration. The user owns the entire file and can edit it directly.

    Flow:
    1. User runs `forge proxy create litellm-gemini`
    2. Template is copied to ~/.forge/proxies/{id}/proxy.yaml
    3. User can edit the file with `forge proxy edit {id}`
    4. Proxy reads this file directly at startup (no merge logic)

    The template and template_digest fields are informational only —
    they enable future `forge proxy rebase` functionality.
    """

    proxy_format: int

    template: str  # e.g., "litellm-gemini"
    template_digest: str  # SHA256 at creation time

    provider: str  # litellm | openrouter (gemini/openai run through a LiteLLM proxy)
    proxy_endpoint: str  # e.g., http://localhost:8085
    port: int
    upstream_base_url: str  # e.g., https://litellm.corp.com

    tiers: TierModels
    backend: str = ""  # canonical backend instance id, when known
    family: str = ""  # model family (e.g., "openai", "anthropic", "gemini")
    tier_overrides: TierOverrides = field(default_factory=TierOverrides)
    model_alternatives: dict[str, dict[str, str]] = field(default_factory=dict)
    allow_non_zdr: bool = False
    zdr_fallbacks: dict[str, str] = field(default_factory=dict)
    default_tier: str = "sonnet"
    tool_prefixes_to_ignore: list[str] = field(default_factory=list)

    provider_settings: dict[str, Any] = field(default_factory=dict)

    # Copied from template into proxy.yaml; controls Anthropic/Bedrock prompt caching via LiteLLM.
    prompt_caching: str = "passthrough"
    auto_cache_min_tokens: int = 1024

    costs: CostConfig = field(default_factory=CostConfig)
    wire_shape: str = DEFAULT_WIRE_SHAPE
    intercept: InterceptConfig = field(default_factory=InterceptConfig)
    audit: AuditConfig = field(default_factory=AuditConfig)
    provider_trace: ProviderTraceConfig = field(default_factory=ProviderTraceConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)

    created_at: str | None = None
    updated_at: str | None = None

    def __post_init__(self) -> None:
        """Validate proxy instance configuration fields."""
        if self.proxy_format != 1:
            raise ValueError(f"Unsupported proxy_format: {self.proxy_format} (expected 1)")

        valid_providers = {"litellm", "openrouter"}
        if self.provider not in valid_providers:
            raise ValueError(
                f"Unsupported proxy provider: '{self.provider}' (supported: litellm, openrouter). "
                "Gemini and OpenAI backends are served through a LiteLLM proxy, not as standalone "
                "providers. Recreate this proxy from a template, e.g. 'forge proxy create litellm-gemini'."
            )
        if self.provider != "openrouter" and (self.allow_non_zdr or self.zdr_fallbacks):
            raise ValueError("allow_non_zdr and zdr_fallbacks are supported only for provider: openrouter")

        if not self.proxy_endpoint:
            raise ValueError("proxy_endpoint is required (e.g., 'http://localhost:8085')")
        if not self.upstream_base_url:
            raise ValueError("upstream_base_url is required (e.g., 'https://litellm.corp.com')")

        if not 1 <= self.port <= 65535:
            raise ValueError(f"Invalid port: {self.port} (must be 1-65535)")

        if not self.tiers.sonnet:
            raise ValueError("Tiers must define at least 'sonnet' model")
        _validate_proxy_backend(self.backend)

        _validate_tool_prefixes_to_ignore(self.tool_prefixes_to_ignore)
        _validate_provider_direct_fields(self)
        _validate_default_tier(self.default_tier)

        _coerce_proxy_blocks(self)

        _validate_static_tier_override_constraints(self.tiers, self.tier_overrides)


def _validate_static_tier_override_constraints(tiers: TierModels, overrides: TierOverrides) -> None:
    """Reject Forge-owned config overrides that known models do not support."""
    try:
        from forge.core.models.catalog import (
            ModelCatalogError,
            get_model_spec,
            resolve_model_id,
        )
        from forge.core.models.model_reference import strip_transport_model_suffix
    except Exception:
        # Catalog import can fail during early bootstrap; provider APIs still
        # reject unsupported overrides at request time as a safety net.
        return

    for tier in ("haiku", "sonnet", "opus"):
        override = overrides.get(tier)
        if override is None:
            continue

        model_name = tiers.get(tier)
        if not model_name:
            continue

        lookup_name = strip_transport_model_suffix(model_name)
        try:
            canonical_model = resolve_model_id(lookup_name)
            spec = get_model_spec(canonical_model)
        except ModelCatalogError:
            continue

        if spec.supports_sampling_overrides is False and override.temperature is not None:
            raise ValueError(
                f"tier_overrides.{tier}.temperature is not supported by {canonical_model}; "
                "remove the override or choose a model that supports sampling overrides"
            )

        if (
            spec.sampling_requires_no_reasoning
            and override.temperature is not None
            and override.reasoning_effort != "none"
        ):
            raise ValueError(
                f"tier_overrides.{tier}.temperature for {canonical_model} requires "
                f"tier_overrides.{tier}.reasoning_effort='none'; "
                "set that effort or remove the temperature override"
            )

        if (
            spec.thinking_modes is not None
            and "enabled" not in spec.thinking_modes
            and override.thinking_budget_tokens is not None
        ):
            raise ValueError(
                f"tier_overrides.{tier}.thinking_budget_tokens is not supported by {canonical_model}; "
                "use reasoning_effort instead of a manual thinking budget"
            )

        if (
            override.reasoning_effort is not None
            and spec.litellm_reasoning_efforts is not None
            and override.reasoning_effort not in spec.litellm_reasoning_efforts
        ):
            supported = ", ".join(spec.litellm_reasoning_efforts)
            raise ValueError(
                f"tier_overrides.{tier}.reasoning_effort={override.reasoning_effort!r} is not supported by "
                f"{canonical_model}; supported values: {supported}"
            )


@dataclass
class ForgeConfig:
    """Root configuration for all Forge components.

    This is the top-level config that aggregates all component configs.
    Access via the singleton: `from forge.config import config`
    """

    proxy: ProxyConfig = field(default_factory=ProxyConfig)
    session: SessionConfig = field(default_factory=SessionConfig)

    # Future: mcp, policy, status

    def to_dict(self) -> dict[str, Any]:
        """Convert config to nested dict without compatibility-only fields."""
        from dataclasses import asdict

        data = asdict(self)
        proxy_data = data["proxy"]
        for provider_name in PROVIDER_CONFIG_NAMES:
            provider_data = proxy_data[provider_name]
            for field_name in DEPRECATED_PROVIDER_CONFIG_FIELDS:
                provider_data.pop(field_name, None)
        for field_name in DEPRECATED_SESSION_CONFIG_FIELDS:
            data["session"].pop(field_name, None)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ForgeConfig":
        """Create config from nested dict."""
        from forge.config.dataclass_utils import dict_to_dataclass

        warn_deprecated_forge_config_fields(data)
        return dict_to_dataclass(cls, data)
