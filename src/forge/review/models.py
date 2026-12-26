"""Data models for multi-model review.

Defines model specifications, review results, and the default model catalog.
Models declare worker identity; shared catalog routes are materialized at
runtime by ``forge.review.routing``.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Literal

PromptMode = Literal["override", "prefix"]


@dataclass(frozen=True)
class ModelSpec:
    """A model backend for multi-model review.

    Attributes:
        name: Human-readable identifier (e.g., "gpt-5.5").
        model_id: Forge-canonical model ID (e.g., "gpt-5.5").
        family: Model family (e.g., "openai", "anthropic", "gemini").
        description: What this model is good at.
        prompt: Per-worker prompt override. When set, this worker receives
            this prompt according to prompt_mode.
        prompt_mode: "override" means prompt replaces the global prompt.
            "prefix" means prompt is prepended to the global prompt as a hint.
        worker_id: Stable key for JSON output. Defaults to ``name`` when None.
        runtime: Registered headless runtime used to execute this worker.
    """

    name: str
    model_id: str
    family: str
    description: str
    prompt: str | None = None
    prompt_mode: PromptMode = "override"
    worker_id: str | None = None
    runtime: str = "claude_code"

    def __post_init__(self) -> None:
        from forge.core.runtime.registry import get_runtime

        runtime = get_runtime(self.runtime)
        if not runtime.headless:
            raise ValueError(f"Runtime '{self.runtime}' does not support headless execution")

    @property
    def effective_worker_id(self) -> str:
        """Stable key for result maps and JSON output."""
        return self.worker_id if self.worker_id is not None else self.name


@dataclass
class ReviewResult:
    """Result from one model's review."""

    model_name: str
    stdout: str
    stderr: str
    success: bool
    duration_seconds: float
    error: str | None = None
    # Run-tree identity of the worker subprocess (minted by build_claude_env).
    # Null when the worker failed before its env was built (no route resolved).
    run_id: str | None = None
    parent_run_id: str | None = None
    root_run_id: str | None = None


@dataclass
class MultiReviewOutput:
    """Aggregate output from a multi-model review run."""

    prompt: str
    results: list[ReviewResult] = field(default_factory=list)

    @property
    def successful(self) -> int:
        return sum(1 for r in self.results if r.success)

    @property
    def failed(self) -> int:
        return sum(1 for r in self.results if not r.success)


_CLAUDE_48_BOUNDED_REVIEW_PROMPT = """\
You are the Claude Opus 4.8 bounded-review worker in a Forge quorum.

Use the provided target and prompt as the complete task scope. Prefer concrete
evidence over broad narrative: cite file:line locations for every substantive
finding, quote only the minimum necessary code, and separate confirmed issues
from hypotheses. Do not rely on vague prior referents or unstated conversation
history. If the prompt lacks a needed target, say exactly what is missing.
"""


def _build_available_models() -> dict[str, ModelSpec]:
    """Build available review models from the model catalog.

    Model names derive from model_catalog.yaml so updating defaults is
    a single YAML change. Routing metadata lives in the shared model route
    catalog and is materialized by ``forge.review.routing``.
    """
    from forge.core.models.catalog import get_default_model

    openai_opus = get_default_model("openai", "opus")
    gemini_opus = get_default_model("gemini", "opus")
    deepseek_opus = get_default_model("deepseek", "opus")
    minimax_opus = get_default_model("minimax", "opus")
    qwen_opus = get_default_model("qwen", "opus")
    glm_opus = get_default_model("glm", "opus")
    kimi_opus = get_default_model("kimi", "opus")

    models = {
        openai_opus: ModelSpec(
            name=openai_opus,
            model_id=openai_opus,
            family="openai",
            description="Logical problems, systematic code review",
        ),
        gemini_opus: ModelSpec(
            name=gemini_opus,
            model_id=gemini_opus,
            family="gemini",
            description="Balanced analysis, pragmatic suggestions, large context",
        ),
        deepseek_opus: ModelSpec(
            name=deepseek_opus,
            model_id=deepseek_opus,
            family="deepseek",
            description="Cost-efficient reasoning, strong code analysis",
        ),
        minimax_opus: ModelSpec(
            name=minimax_opus,
            model_id=minimax_opus,
            family="minimax",
            description="Frontier agentic coding analysis, 1M context",
        ),
        qwen_opus: ModelSpec(
            name=qwen_opus,
            model_id=qwen_opus,
            family="qwen",
            description="Large context multilingual analysis",
        ),
        glm_opus: ModelSpec(
            name=glm_opus,
            model_id=glm_opus,
            family="glm",
            description="Cost-efficient general analysis",
        ),
        kimi_opus: ModelSpec(
            name=kimi_opus,
            model_id=kimi_opus,
            family="kimi",
            description="Agentic code generation and analysis",
        ),
        "claude-opus": ModelSpec(
            name="claude-opus",
            model_id="claude-opus",
            family="anthropic",
            description="Deep architectural analysis, complex reasoning",
        ),
        "claude-sonnet": ModelSpec(
            name="claude-sonnet",
            model_id="claude-sonnet",
            family="anthropic",
            description="Bounded code review and everyday implementation analysis",
        ),
        "claude-opus-4.6": ModelSpec(
            name="claude-opus-4.6",
            model_id="claude-opus-4.6",
            family="anthropic",
            description="Stable Claude Opus 4.6 direct worker",
        ),
        "claude-opus-4.6-1m": ModelSpec(
            name="claude-opus-4.6-1m",
            model_id="claude-opus-4-6-1m",
            family="anthropic",
            description="Stable Claude Opus 4.6 direct worker with 1M context pin",
        ),
        "claude-opus-4.8": ModelSpec(
            name="claude-opus-4.8",
            model_id="claude-opus-4.8",
            family="anthropic",
            description="Bounded single-shot review and quorum dissent",
            prompt=_CLAUDE_48_BOUNDED_REVIEW_PROMPT,
            prompt_mode="prefix",
        ),
        "claude-fable": ModelSpec(
            name="claude-fable",
            model_id="claude-fable",
            family="anthropic",
            description="Most capable Claude; direct single-shot review and quorum dissent",
        ),
        "codex": ModelSpec(
            name="codex",
            model_id="codex-default",
            family="openai",
            description="Native Codex review using the runtime-selected model",
            runtime="codex",
        ),
    }
    for name, family, description in (
        ("gpt-6.3-astra", "openai", "GPT-6.3 Astra coding and reasoning review"),
        ("gpt-6.2-sol", "openai", "Coding and agent workflow review"),
        ("gpt-6.2-astra-pro", "openai", "GPT-6.2 Astra Pro review through OpenRouter"),
        ("gpt-6.2-sol-pro", "openai", "GPT-6.2 Sol Pro review through OpenRouter"),
        ("gpt-6-astra", "openai", "Explicit prior GPT-6 Astra review"),
        ("gpt-6-astra-pro", "openai", "Explicit Astra Pro review through OpenRouter"),
        ("gpt-6.1-sol", "openai", "Coding and professional workflow review"),
        ("gpt-6-sol", "openai", "Coding and agent workflow review"),
        ("gpt-6-sol-pro", "openai", "Explicit Sol Pro review through OpenRouter"),
        ("gpt-6-luna", "openai", "Fast, cost-efficient review"),
        ("gpt-6-luna-pro", "openai", "Explicit Luna Pro review through OpenRouter"),
        ("gpt-5.6-sol", "openai", "Explicit GPT-5.6 Sol review"),
        ("gemini-helium", "gemini", "Multimodal review with five thinking levels"),
        ("gemini-4-hydrogen", "gemini", "Fast, cost-efficient Gemini 4 review"),
        ("gemini-4-carbon", "gemini", "Explicit Gemini 4 Carbon review for hard architecture and debugging"),
        ("gemini-4-argon", "gemini", "Explicit prior Gemini 4 Argon review"),
        ("gemini-3.1-pro-preview", "gemini", "Explicit prior Gemini 3.1 Pro review"),
        ("gemini-3.8-flash", "gemini", "Fast multimodal review with large context"),
        ("deepseek-v4.1-flash-1214", "deepseek", "December DeepSeek V4.1 Flash coding snapshot"),
        ("deepseek-v4.1-flash", "deepseek", "Multimodal coding and reasoning review"),
        ("deepseek-v4.1-flash-1017", "deepseek", "Explicit DeepSeek V4.1 Flash October snapshot"),
        ("deepseek-v4-pro-0813", "deepseek", "Explicit DeepSeek V4 Pro GA snapshot"),
        ("kimi-k3.1-pro", "kimi", "Multimodal agentic coding review with 1M context"),
        ("minimax-m4", "minimax", "Multimodal coding and reasoning review"),
        ("minimax-m3.1-flash", "minimax", "Efficient multimodal agentic coding review"),
        ("qwen4-35b-a3b", "qwen", "Open-weight multimodal coding review"),
        ("qwen3.8-flash", "qwen", "Efficient multimodal review with large context"),
        ("qwen3.8-max-0902", "qwen", "Explicit Qwen3.8 Max September snapshot"),
        ("glm-5.3", "glm", "Explicit prior GLM 5.3 review"),
        ("glm-5.3-flash", "glm", "Efficient multimodal coding review"),
        ("glm-5.3-flashx", "glm", "Fast multimodal coding review"),
        ("claude-opus-5.6", "anthropic", "Claude Opus 5.6 direct worker"),
        ("claude-sonnet-5.6", "anthropic", "Claude Sonnet 5.6 direct worker"),
        ("claude-haiku-5.5", "anthropic", "Claude Haiku 5.5 direct worker"),
        ("claude-opus-5", "anthropic", "Explicit prior Claude Opus 5 direct worker"),
        ("claude-opus-5.5", "anthropic", "Explicit Claude Opus 5.5 direct worker"),
        ("claude-sonnet-5", "anthropic", "Explicit prior Claude Sonnet 5 direct worker"),
        ("claude-sonnet-5.5", "anthropic", "Explicit Claude Sonnet 5.5 direct worker"),
    ):
        # A future default flip must preserve the default worker's specification.
        models.setdefault(name, ModelSpec(name=name, model_id=name, family=family, description=description))
    return models


def _build_default_model_names() -> tuple[str, ...]:
    """Return the semantically chosen default quorum model names."""
    from forge.core.models.catalog import get_default_model

    return (
        get_default_model("openai", "opus"),
        get_default_model("gemini", "opus"),
        "claude-opus",
    )


def _build_model_aliases(available: dict[str, ModelSpec]) -> dict[str, str]:
    """Return convenience aliases mapped to canonical workflow model names."""
    from forge.core.models.catalog import get_compact_name, get_default_model

    aliases: dict[str, str] = {
        "gemini-3.1-pro": "gemini-3.1-pro-preview",
        "claude-opus-5-6": "claude-opus-5.6",
        "claude-sonnet-5-6": "claude-sonnet-5.6",
        "claude-haiku-5-5": "claude-haiku-5.5",
    }
    for family in ("openai", "gemini", "deepseek", "minimax", "qwen", "glm", "kimi"):
        canonical = get_default_model(family, "opus")
        compact = get_compact_name(canonical)
        if compact != canonical and compact not in available:
            aliases[compact] = canonical
    return aliases


# Proxy_ids match Forge template names (forge proxy create <template>).
AVAILABLE_MODELS: dict[str, ModelSpec] = _build_available_models()
MODEL_ALIASES: dict[str, str] = _build_model_aliases(AVAILABLE_MODELS)
_DEFAULT_MODEL_NAMES: tuple[str, ...] = _build_default_model_names()
DEFAULT_MODELS: dict[str, ModelSpec] = {name: AVAILABLE_MODELS[name] for name in _DEFAULT_MODEL_NAMES}


def resolve_model_specs(names_str: str | None) -> list[ModelSpec]:
    """Parse comma-separated model names into ModelSpec list.

    Returns all DEFAULT_MODELS when names_str is None.
    Raises ValueError for unknown model names.
    """
    if not names_str:
        return list(DEFAULT_MODELS.values())

    names = [m.strip() for m in names_str.split(",")]
    invalid = [m for m in names if m not in AVAILABLE_MODELS and m not in MODEL_ALIASES]
    if invalid:
        available = list(AVAILABLE_MODELS.keys()) + sorted(MODEL_ALIASES.keys())
        raise ValueError(f"Unknown models: {invalid}. Available: {available}")

    specs: list[ModelSpec] = []
    for name in names:
        if name in AVAILABLE_MODELS:
            specs.append(AVAILABLE_MODELS[name])
            continue
        canonical = MODEL_ALIASES[name]
        specs.append(replace(AVAILABLE_MODELS[canonical], worker_id=name))
    return specs


def available_model_specs() -> list[ModelSpec]:
    """Return every selectable workflow model spec."""
    return list(AVAILABLE_MODELS.values())


@dataclass(frozen=True)
class ModelAvailability:
    """Availability status for a model backend."""

    spec: ModelSpec
    status: str  # "ready" | "unavailable" | "error"
    reason: str  # empty when ready


def check_model_availability(
    specs: list[ModelSpec] | None = None,
    timeout_s: float = 1.0,
) -> list[ModelAvailability]:
    """Check route availability for each model via the routing chain.

    Delegates to ``resolve_subprocess_routing()`` per spec. Does not
    fail on unavailable models -- returns status for each.
    """
    from forge.core.reactive.routing import resolve_subprocess_routing
    from forge.review.backend_readiness import WorkflowBackendReadiness
    from forge.review.routing import derive_model_routes

    if specs is None:
        specs = list(DEFAULT_MODELS.values())

    results: list[ModelAvailability] = []
    backend_readiness = WorkflowBackendReadiness(timeout_s=timeout_s)
    codex_preflight_loaded = False
    codex_preflight = None

    for spec in specs:
        try:
            if spec.runtime == "codex":
                if not codex_preflight_loaded:
                    from forge.core.runtime.codex_preflight_cache import (
                        read_fresh_codex_preflight,
                    )

                    codex_preflight = read_fresh_codex_preflight()
                    codex_preflight_loaded = True

                refresh = "Run 'forge runtime preflight codex' to refresh readiness."
                if codex_preflight is None:
                    results.append(
                        ModelAvailability(
                            spec=spec,
                            status="unavailable",
                            reason=f"Codex readiness cache is missing or stale. {refresh}",
                        )
                    )
                elif codex_preflight.ready:
                    results.append(ModelAvailability(spec=spec, status="ready", reason=""))
                else:
                    reason = codex_preflight.blocking_reason or "Codex runtime is not ready"
                    results.append(
                        ModelAvailability(
                            spec=spec,
                            status="unavailable",
                            reason=f"{reason}. {refresh}",
                        )
                    )
                continue

            routes = derive_model_routes(spec)

            direct_only = bool(routes) and all(r.provider == "direct" for r in routes)
            if direct_only:
                from forge.core.auth.template_secrets import resolve_env_or_credential

                if resolve_env_or_credential("ANTHROPIC_API_KEY"):
                    results.append(ModelAvailability(spec=spec, status="ready", reason=""))
                else:
                    results.append(
                        ModelAvailability(
                            spec=spec,
                            status="unavailable",
                            reason="ANTHROPIC_API_KEY not configured",
                        )
                    )
                continue

            from forge.review.routing import preferred_proxy_for_routes

            result = resolve_subprocess_routing(
                preferred_proxy=preferred_proxy_for_routes(routes),
                routes=routes,
                require_route=True,
            )

            if result.route is not None:
                backend_error = backend_readiness.error_for(result)
                results.append(
                    ModelAvailability(
                        spec=spec, status="unavailable" if backend_error else "ready", reason=backend_error or ""
                    )
                )
            else:
                results.append(
                    ModelAvailability(
                        spec=spec,
                        status="unavailable",
                        reason=result.warning or "No compatible proxy found",
                    )
                )
        except Exception as e:
            results.append(ModelAvailability(spec=spec, status="error", reason=str(e)))

    return results


NAMED_ROLES: dict[str, str] = {
    "security": ("Focus on security vulnerabilities, injection risks, " "auth bypasses, and data exposure."),
    "performance": ("Focus on performance bottlenecks, memory usage, " "algorithmic complexity, and I/O patterns."),
    "architecture": ("Focus on architectural alignment, coupling, " "abstraction quality, and design patterns."),
    "maintainability": ("Focus on readability, complexity, test coverage, " "naming, and change isolation."),
    "correctness": ("Focus on logical errors, edge cases, " "off-by-one errors, and invariant violations."),
}


_VALID_STANCES = frozenset({"for", "against", "neutral", "custom"})


@dataclass
class StanceSpec:
    """A stance-injected worker for adversarial evaluation.

    Attributes:
        stance: One of "for", "against", "neutral", "custom".
        stance_prompt: Text injected via ``{stance_prompt}`` replacement.
        model: Which model runs this stance.
        display_label: User-facing label for output. Falls back to stance when None.
            Use for custom stances where the raw stance ("custom") is not informative.
    """

    stance: str
    stance_prompt: str
    model: ModelSpec
    display_label: str | None = None

    def __post_init__(self) -> None:
        if self.stance not in _VALID_STANCES:
            raise ValueError(f"Invalid stance '{self.stance}'. Must be one of: {sorted(_VALID_STANCES)}")

    @property
    def effective_label(self) -> str:
        """Label for output display and worker naming."""
        return self.display_label if self.display_label is not None else self.stance


@dataclass
class RoleSpec:
    """A role-assigned worker for consensus building.

    Unlike StanceSpec, role is not validated against a fixed set because
    custom role prompts are first-class.

    Attributes:
        role: Role name (key from NAMED_ROLES) or "custom".
        role_prompt: Text injected via ``{role_prompt}`` replacement.
        model: Which model runs this role.
        display_label: User-facing label for output. Falls back to role when None.
    """

    role: str
    role_prompt: str
    model: ModelSpec
    display_label: str | None = None

    @property
    def effective_label(self) -> str:
        """Label for output display and worker naming."""
        return self.display_label if self.display_label is not None else self.role


@dataclass
class ConsensusOutput:
    """Aggregate output from a two-round consensus workflow.

    ``role_map`` keyed by worker_id is the authoritative role mapping
    for disambiguation when duplicate models exist.
    """

    subject: str
    roles: list[str] = field(default_factory=list)
    round1_results: list[ReviewResult] = field(default_factory=list)
    round2_results: list[ReviewResult] = field(default_factory=list)
    role_map: dict[str, str] = field(default_factory=dict)
    reconciliation_brief: str = ""

    @property
    def successful(self) -> int:
        """Count successful workers in Round 2 (final output)."""
        return sum(1 for r in self.round2_results if r.success)

    @property
    def failed(self) -> int:
        """Count failed workers in Round 2 (final output)."""
        return sum(1 for r in self.round2_results if not r.success)


@dataclass
class AdversarialOutput:
    """Aggregate output from an adversarial evaluation run."""

    resource_path: str
    stances: list[str] = field(default_factory=list)
    results: list[ReviewResult] = field(default_factory=list)
    stance_map: dict[str, str] = field(default_factory=dict)

    @property
    def successful(self) -> int:
        return sum(1 for r in self.results if r.success)

    @property
    def failed(self) -> int:
        return sum(1 for r in self.results if not r.success)
