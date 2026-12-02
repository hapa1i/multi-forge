"""Verified Responses listener selection and native Codex provider arguments."""

from __future__ import annotations

import json
import logging
import subprocess
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

import yaml

from forge.core.models.model_reference import strip_transport_model_suffix
from forge.core.models.model_routes import (
    ModelRouteCandidate,
    known_model_route_key,
    load_model_route_catalog,
    proxy_tier_models,
)
from forge.core.reactive.env import RunIdentity
from forge.core.run_id import (
    FORGE_ROOT_RUN_ID_HEADER,
    FORGE_RUN_ID_HEADER,
    is_valid_run_id,
)
from forge.core.runtime.codex_preflight import (
    CodexPreflight,
    codex_proxy_contract_blocker,
    preflight_codex,
)
from forge.core.runtime.codex_usage import CodexUsageBaseline
from forge.core.state import StateCorruptedError, StateUnreadableError
from forge.core.wire_shapes import OPENAI_RESPONSES_PASSTHROUGH
from forge.proxy.proxies import ProxyRegistry
from forge.session.models import ProxyIntent

logger = logging.getLogger(__name__)

CODEX_PROXY_TOKEN_VAR = "FORGE_CODEX_PROXY_TOKEN"


@dataclass(frozen=True)
class CodexProxyLaunch:
    proxy_id: str
    template: str
    base_url: str
    backend_id: str
    provider: str
    requested_model: str
    dispatched_model: str
    required_zdr: bool | None
    notices: tuple[str, ...] = ()
    wire_shape: str = OPENAI_RESPONSES_PASSTHROUGH
    usage_baseline: CodexUsageBaseline | None = None

    def client_args(self, args: Sequence[str]) -> Sequence[str]:
        """Pass the exact model frozen in the routing commitment to the native client."""
        option = _model_option(args)
        if option is not None and option.value != self.requested_model:
            return option.replace_value(args, self.requested_model)
        return args

    def provider_args(
        self,
        run: RunIdentity,
        extra_args: Sequence[str],
        *,
        env: Mapping[str, str],
        cwd: str,
    ) -> list[str]:
        """Codex global options; run headers are consumed at the Forge listener."""
        if not is_valid_run_id(run.run_id) or not is_valid_run_id(run.root_run_id):
            raise ValueError("Managed Codex proxy launch requires a valid Forge run and root ID.")
        args = provider_overrides(self.base_url)
        headers = f'{{"{FORGE_RUN_ID_HEADER}"="{run.run_id}","{FORGE_ROOT_RUN_ID_HEADER}"="{run.root_run_id}"}}'
        args += ["-c", f"model_providers.forge_proxy.http_headers={headers}"]
        if self.required_zdr is not None:
            args += openrouter_launch_defaults(extra_args, env=env, cwd=cwd)
        args += responses_policy_args(self.required_zdr)
        if passthrough_model(extra_args) is None:
            args += ["-m", self.requested_model]
        return args


def resolve_codex_proxy_launch(
    *,
    proxy_name: str | None = None,
    binding: ProxyIntent | None = None,
    existing_only: bool = False,
    extra_args: Sequence[str] = (),
    replay: tuple[str, str] | None = None,
) -> tuple[CodexPreflight, CodexProxyLaunch]:
    """Resolve a new instance, or inspect only the instance pinned in a bound session."""
    from forge.proxy.proxies import ProxyRegistryStore, ProxyResolutionError
    from forge.proxy.proxy_orchestrator import (
        ProxyIdentityMismatchError,
        ProxyNotResponsesCapableError,
        ProxyUnreachableError,
        ensure_proxy,
        read_responses_listener,
    )

    if (proxy_name is None) == (binding is None):
        raise ValueError("Select either a new proxy or a recorded proxy binding.")
    explicit_model = passthrough_model(extra_args)
    if explicit_model is not None and not explicit_model.strip():
        raise ValueError("Codex needs a nonempty model slug. Supply a model or omit the model option.")
    preflight = preflight_codex(loopback_auth=True)
    if not preflight.ready:
        raise ValueError(preflight.blocking_reason or "Codex proxy launch is unavailable.")
    if not preflight.version or not preflight.version[0].isdigit():
        raise ValueError("Could not establish the Codex CLI version for managed proxy routing.")
    if blocker := codex_proxy_contract_blocker(preflight.version):
        raise ValueError(blocker)
    if binding is not None:
        if not binding.proxy_id or not binding.template or not binding.base_url:
            raise ValueError("Incomplete Codex proxy binding. Restore the original session or start a fresh session.")
        if replay is None:
            raise ValueError("Cannot establish the model to replay on this thread. Start a fresh session.")
        proxy_id, template, base_url = (
            binding.proxy_id,
            binding.template,
            binding.base_url,
        )
    else:
        assert proxy_name is not None
        if existing_only:
            entry = ProxyRegistryStore().read().proxies.get(proxy_name)
            if entry is None:
                raise ValueError(f"Proxy {proxy_name!r} is not registered. Start it and retry with its ID.")
        else:
            try:
                entry, _ = ensure_proxy(proxy_name)
            except ProxyResolutionError as error:
                raise ValueError(str(error)) from error
        proxy_id, template, base_url = entry.proxy_id, entry.template, entry.base_url
    ProxyIntent(template=template, base_url=base_url, proxy_id=proxy_id)
    try:
        listener = read_responses_listener(base_url, expected_proxy_id=proxy_id, expected_template=template)
    except (
        ProxyIdentityMismatchError,
        ProxyNotResponsesCapableError,
        ProxyUnreachableError,
    ) as error:
        raise ValueError(
            f"Could not verify Responses proxy {proxy_id!r}: {error}. Restore and start the recorded proxy "
            f"with 'forge proxy start {proxy_id}', or start a fresh session for a different route."
        ) from error

    if (
        not isinstance(listener.backend_id, str)
        or not listener.backend_id.strip()
        or listener.provider not in ("openrouter", "litellm")
    ):
        raise ValueError(f"Proxy {proxy_id!r} did not identify its Responses provider and backend.")
    if listener.provider == "openrouter":
        extra_args = expand_openrouter_model_arg(tuple(extra_args), listener.policy)
    selection = responses_model_selection(
        listener.default_model,
        listener.policy,
        extra_args,
        replay_model=replay[0] if replay else None,
    )
    if not selection.requested or not selection.dispatched:
        raise ValueError(
            f"Proxy {proxy_id!r} has no model configured for its default tier. Configure the proxy default."
        )
    if replay and selection.requested == replay[0] and selection.dispatched != replay[1]:
        raise ValueError(
            f"Proxy {proxy_id!r} previously dispatched {replay[1]!r} for {replay[0]!r} and now dispatches "
            f"{selection.dispatched!r}. Restore the original mapping or start a fresh session."
        )
    return replace(preflight, proxy_responses="proxy_supported"), CodexProxyLaunch(
        proxy_id,
        template,
        base_url,
        listener.backend_id,
        listener.provider,
        selection.requested,
        selection.dispatched,
        listener.policy.get("required_zdr"),
        (*selection.notices, selection.fallback_notice) if selection.fallback_notice else selection.notices,
    )


@dataclass(frozen=True)
class ResponsesModelSelection:
    default: str | None
    requested: str | None
    dispatched: str | None
    notices: tuple[str, ...]

    @property
    def fallback_notice(self) -> str | None:
        if self.requested != self.dispatched:
            return f"OpenRouter ZDR fallback: requested {self.requested}, dispatching {self.dispatched}."
        return None


def responses_model_selection(
    default_model: str | None,
    policy: Mapping[str, Any],
    extra_args: Sequence[str],
    *,
    replay_model: str | None = None,
) -> ResponsesModelSelection:
    """Keep the exact client slug independent from OpenRouter's policy-mapped destination."""
    default = policy.get("requested_default_model") or default_model
    requested = passthrough_model(extra_args) or replay_model or default
    dispatched = requested
    if requested and policy.get("required_zdr") is True:
        dispatched = policy["zdr_fallbacks"].get(strip_transport_model_suffix(requested), requested)
    notices = []
    if policy.get("messages_inspected"):
        notices.append("Messages inspection is enabled. Codex Responses requests have no body audit.")
    if policy.get("required_zdr") is False:
        notices.append("OpenRouter allow_non_zdr permits hosted tools and caller-supplied routing.")
    if policy.get("on_unreported_cost") == "allow":
        notices.append("Unreported OpenRouter account charges cannot count toward this proxy's spend caps.")
    return ResponsesModelSelection(default, requested, dispatched, tuple(notices))


def responses_policy_args(required_zdr: bool | None) -> list[str]:
    return ["-c", 'web_search="disabled"'] if required_zdr else []


def provider_overrides(base_url: str) -> list[str]:
    proxy_v1 = f"{base_url.rstrip('/')}/v1"
    return [
        "-c",
        "model_provider=forge_proxy",
        "-c",
        'model_providers.forge_proxy.name="Forge Proxy"',
        "-c",
        f"model_providers.forge_proxy.base_url={json.dumps(proxy_v1)}",
        "-c",
        'model_providers.forge_proxy.wire_api="responses"',
        "-c",
        f'model_providers.forge_proxy.env_key="{CODEX_PROXY_TOKEN_VAR}"',
    ]


def openrouter_launch_defaults(passthrough: Sequence[str], *, env: Mapping[str, str], cwd: str) -> list[str]:
    """Set standard service for this launch and opt into embedded mode on CLIs that support it."""
    defaults = ["-c", 'service_tier="default"']
    for arg in passthrough:
        if arg == "--":
            break
        if arg in ("--no-daemon", "--remote") or arg.startswith("--remote="):
            return defaults

    # Older supported Codex binaries already run embedded and reject --no-daemon.
    try:
        help_result = subprocess.run(
            ["codex", "--help"],
            env=env,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return defaults
    if help_result.returncode == 0 and b"--no-daemon" in help_result.stdout.split():
        defaults.append("--no-daemon")
    return defaults


def passthrough_model(passthrough: Sequence[str]) -> str | None:
    """Codex gives the model flag precedence over the last top-level model override."""
    option = _model_option(passthrough)
    return option.value if option is not None else None


def expand_openrouter_model_arg(args: tuple[str, ...], policy: Mapping[str, Any]) -> tuple[str, ...]:
    """Give the Codex client the OpenRouter slug for a short model name.

    The catalog's OpenRouter route wins. A model without one, such as a Claude alias, resolves
    through the listener's pre-ZDR tier mappings and alternatives, the rule Claude sessions use.
    """
    option = _model_option(args)
    if option is None or "/" in option.value:
        return args
    route_key = known_model_route_key(option.value)
    if route_key is not None:
        routes = load_model_route_catalog().routes_for(route_key)
        slug = next((route.model_ref for route in routes if route.source_id == "openrouter"), None)
        if slug is not None:
            return option.replace_value(args, slug)
    slug = _mapped_openrouter_slug(
        option.value,
        policy.get("requested_tier_mappings", {}),
        policy.get("requested_model_alternatives", {}),
    )
    return option.replace_value(args, slug) if slug is not None else args


@dataclass(frozen=True)
class ForeignDirectModel:
    """A catalog model from another provider, which a direct (OpenAI) Codex route cannot serve."""

    model: str
    reference: str
    proxy_name: str | None
    proxy_slug: str | None


def foreign_direct_codex_model(args: Sequence[str]) -> ForeignDirectModel | None:
    """Identify a catalog model whose routes prove a provider other than OpenAI.

    A direct Claude route or a non-``openai/`` OpenRouter slug is proof. Unknown names and
    models without such evidence pass through, so new native OpenAI IDs are never refused.
    """
    model = passthrough_model(args)
    if model is None:
        return None
    route_key = known_model_route_key(model)
    if route_key is None:
        return None
    routes = load_model_route_catalog().routes_for(route_key)
    claude = next((r for r in routes if r.kind == "direct" and r.runtime == "claude_code"), None)
    openrouter = [route for route in routes if route.source_id == "openrouter"]
    if claude is not None:
        reference = claude.model_ref
    elif openrouter and not openrouter[0].model_ref.startswith("openai/"):
        reference = openrouter[0].model_ref
    else:
        return None
    name, slug = _openrouter_recovery_route(model, route_key, openrouter)
    return ForeignDirectModel(model, reference, name, slug)


def _openrouter_recovery_route(
    model: str, route_key: str, catalog_routes: Sequence[ModelRouteCandidate]
) -> tuple[str | None, str | None]:
    """Find a proxy for this model without starting one during a direct-session refusal."""
    from forge.backend.sources import OPENROUTER_TEMPLATE_NAMES
    from forge.proxy.proxies import AmbiguousProxyError, ProxyRegistryStore
    from forge.proxy.proxy_orchestrator import (
        ProxyIdentityMismatchError,
        ProxyNotResponsesCapableError,
        ProxyUnreachableError,
    )

    catalog_slug = catalog_routes[0].model_ref if catalog_routes else None
    try:
        registry = ProxyRegistryStore().read()
    except (StateCorruptedError, StateUnreadableError, OSError, UnicodeDecodeError) as exc:
        logger.debug("Cannot name a recovery proxy without its registry: %s", exc)
        return None, catalog_slug

    preferred = [route.template for route in catalog_routes if route.template]
    proxy_for_literal_slug = None
    for template in dict.fromkeys((*preferred, *OPENROUTER_TEMPLATE_NAMES)):
        try:
            candidate = _recovery_proxy_model(registry, template, model, catalog_slug)
        except (
            AmbiguousProxyError,
            ProxyIdentityMismatchError,
            ProxyNotResponsesCapableError,
            ProxyUnreachableError,
            StateCorruptedError,
            OSError,
            TypeError,
            ValueError,
            yaml.YAMLError,
        ) as exc:
            logger.debug("Skipping recovery proxy %s (%s)", template, type(exc).__name__)
            continue
        if candidate is None:
            continue
        name, slug = candidate
        if "/" in slug and known_model_route_key(slug) == route_key:
            return name, slug
        # A full slug bypasses alias expansion. Keep it if no proxy supplies a spelling for the same model.
        if "/" in model and proxy_for_literal_slug is None:
            proxy_for_literal_slug = name
    return proxy_for_literal_slug, catalog_slug


def _recovery_proxy_model(
    registry: ProxyRegistry, template: str, model: str, catalog_slug: str | None
) -> tuple[str, str] | None:
    from forge.backend.responses import available_responses_source
    from forge.config.loader import load_config
    from forge.proxy.model_routes import requested_proxy_model_maps
    from forge.proxy.proxies import ROUTABLE_STATUSES, ProxyNotFoundError, resolve_proxy
    from forge.proxy.proxy_orchestrator import read_responses_listener

    try:
        entry = resolve_proxy(registry, template)
    except ProxyNotFoundError:
        proxy = load_config(template=template).proxy
        source = available_responses_source(
            proxy.backend, proxy.preferred_provider, proxy.wire_shape, proxy.get_provider().base_url
        )
        if source is None or source.id != "openrouter":
            return None
        name = template
        tiers, alternatives = requested_proxy_model_maps(proxy)
    else:
        if entry.status not in ROUTABLE_STATUSES:
            return None
        # A retry by ID uses the running listener even if proxy.yaml has been edited since startup.
        name = entry.proxy_id
        ProxyIntent(template=entry.template, base_url=entry.base_url, proxy_id=name)
        listener = read_responses_listener(
            entry.base_url, expected_proxy_id=name, expected_template=entry.template, timeout_s=0.5
        )
        if listener.provider != "openrouter":
            return None
        tiers = listener.policy.get("requested_tier_mappings", {})
        alternatives = listener.policy.get("requested_model_alternatives", {})
    slug = catalog_slug or _mapped_openrouter_slug(model, tiers, alternatives)
    return (name, slug) if slug is not None else None


def _mapped_openrouter_slug(
    model: str, tiers: Mapping[str, str], alternatives: Mapping[str, Mapping[str, str]]
) -> str | None:
    serving = sorted(set(proxy_tier_models(model, tiers, alternatives).values()))
    if "/" in model and model in serving:
        return model
    if len(serving) > 1:
        raise ValueError(f"This proxy maps {model} to {' and '.join(serving)}. Pass the full slug instead.")
    return serving[0] if serving else None


@dataclass(frozen=True)
class _ModelOption:
    value: str
    flag: str
    span: slice

    def replace_value(self, args: Sequence[str], model: str) -> tuple[str, ...]:
        value = f"model={json.dumps(model)}" if self.flag == "-c" else model
        return (*args[: self.span.start], self.flag, value, *args[self.span.stop :])


def _model_option(passthrough: Sequence[str]) -> _ModelOption | None:
    config_model = None
    args = iter(enumerate(passthrough))
    for start, arg in args:
        if arg == "--":
            break
        end = start
        if arg in ("-m", "--model", "-c", "--config"):
            flag = arg
            end, value = next(args, (start, ""))
        elif arg.startswith(("--model=", "--config=")):
            flag, _, value = arg.partition("=")
        elif arg.startswith(("-m", "-c")) and len(arg) > 2:
            flag, value = arg[:2], arg[2:].removeprefix("=")
        else:
            continue
        span = slice(start, end + 1)
        if flag in ("-m", "--model"):
            return _ModelOption(value, "-m", span)
        if end > start and value == "--":
            break
        name, sep, value = value.partition("=")
        if sep and name.strip() == "model":
            try:
                parsed = tomllib.loads(f"value = {value}")["value"]
            except tomllib.TOMLDecodeError:
                parsed = value.strip()
            config_model = _ModelOption(parsed if isinstance(parsed, str) else value.strip(), "-c", span)
    return config_model
