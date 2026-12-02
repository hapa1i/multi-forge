"""Managed launch selection must verify the pinned listener before releasing native history."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

import forge.core.runtime.codex_proxy_launch as launch
import forge.proxy.proxy_orchestrator as proxies
from forge.config.loader import get_template_path
from forge.core.runtime.codex_preflight import CodexPreflight
from forge.session.models import ProxyIntent

BINDING = ProxyIntent("codex-responses-openrouter", "http://127.0.0.1:8230", "primary")
REQUESTED = "uncatalogued/example:latest"
MAPPED = "uncatalogued/fallback"


@pytest.mark.parametrize(
    "name,slug",
    [
        ("gemini-neon", "google/gemini-4-neon"),
        ("gemini-hydrogen", "google/gemini-4-hydrogen"),
        ("gemini-carbon", "google/gemini-4-carbon"),
        ("gemini-argon", "google/gemini-4-argon"),
        ("gemini-4-neon", "google/gemini-4-neon"),
        ("astra", "openai/gpt-6.2-astra"),
    ],
)
def test_openrouter_catalog_model_argument(name, slug):
    assert launch.expand_openrouter_model_arg(("-m", name), {}) == ("-m", slug)


@pytest.mark.parametrize(
    "args,reference,template",
    [
        (("-m", "gemini-carbon"), "google/gemini-4-carbon", "openrouter-gemini"),
        (("-c", 'model="google/gemini-4-carbon"'), "google/gemini-4-carbon", "openrouter-gemini"),
        (("--model", "kimi-k3.1-pro"), "moonshotai/kimi-k3.1-pro", "openrouter-kimi"),
        (("-m", "claude-opus"), "claude-opus-5-5", "openrouter-anthropic"),
        (("-m", "fable"), "claude-fable-5-2", "openrouter-anthropic"),
        (("-m", "claude-opus-4-7"), "claude-opus-4-7", None),  # no shipped template serves it
    ],
)
def test_direct_codex_identifies_another_providers_catalog_model(args, reference, template):
    foreign = launch.foreign_direct_codex_model(args)
    assert foreign is not None
    assert (foreign.reference, foreign.proxy_name) == (reference, template)


@pytest.mark.parametrize(
    "args",
    [
        ("-m", "astra"),
        ("-m", "gpt-5.5"),
        ("-m", "gpt-6.2-astra-pro"),
        ("-m", "gpt-native-preview"),  # uncatalogued names stay native IDs
        ("-m", "gemini-3.1-pro-preview-customtools"),  # no route proves its provider
        ("--search",),
    ],
)
def test_direct_codex_passes_openai_and_unproven_models(args):
    assert launch.foreign_direct_codex_model(args) is None


@pytest.mark.parametrize(
    "name",
    ["google/gemini-4-neon", "custom/gemini-neon:free", "private-deployment", "gemini-3.1-pro-preview-customtools"],
)
def test_full_slugs_and_names_without_an_openrouter_route_remain_literal(name):
    args = (f"--model={name}",)
    assert launch.expand_openrouter_model_arg(args, {}) == args


def test_only_the_winning_model_option_is_expanded():
    prior = ("-c", 'model="gemini-carbon"')
    config = "--config=model='gemini-neon'"
    tail = ("--", "-m", "gemini-argon")
    assert launch.expand_openrouter_model_arg((*prior, config, *tail), {}) == (
        *prior,
        "-c",
        'model="google/gemini-4-neon"',
        *tail,
    )
    assert launch.expand_openrouter_model_arg((*prior, "-m=gemini-hydrogen", config, *tail), {}) == (
        *prior,
        "-m",
        "google/gemini-4-hydrogen",
        config,
        *tail,
    )
    assert launch.expand_openrouter_model_arg(("gemini-neon", *tail), {}) == ("gemini-neon", *tail)


def _anthropic_requested_maps():
    """The shipped openrouter-anthropic maps, as the listener publishes them before ZDR mapping."""
    config = yaml.safe_load(get_template_path("openrouter-anthropic").read_text())["proxy"]["openrouter"]
    return {"requested_tier_mappings": config["tiers"], "requested_model_alternatives": config["model_alternatives"]}


@pytest.mark.parametrize(
    "args,slug",
    [
        (("-m", "claude-opus"), "anthropic/claude-opus-5.5"),  # tier default with the same identity
        (("-m", "opus"), "anthropic/claude-opus-5.5"),
        (("--model", "sonnet"), "anthropic/claude-sonnet-5.5"),
        (("-m", "fable"), "anthropic/claude-fable-5.2"),  # alternative; dispatch applies the ZDR fallback
        (("-c", 'model="claude-sonnet-4-6"'), "anthropic/claude-sonnet-4.6"),
    ],
)
def test_openrouter_proxy_maps_resolve_models_without_an_openrouter_route(args, slug):
    expanded = launch.expand_openrouter_model_arg(args, _anthropic_requested_maps())
    assert launch.passthrough_model(expanded) == slug


def test_older_listener_and_unserved_names_stay_literal():
    assert launch.expand_openrouter_model_arg(("-m", "claude-opus"), {}) == ("-m", "claude-opus")
    for name in ("claude-haiku-3", "private-deployment"):
        assert launch.expand_openrouter_model_arg(("-m", name), _anthropic_requested_maps()) == ("-m", name)


def test_catalog_route_precedes_proxy_maps_and_exact_keys_need_no_catalog():
    policy = {"requested_model_alternatives": {"opus": {"gemini-carbon": "vendor/other", "my-fast": "vendor/fast"}}}
    assert launch.expand_openrouter_model_arg(("-m", "gemini-carbon"), policy) == ("-m", "google/gemini-4-carbon")
    assert launch.expand_openrouter_model_arg(("-m", "my-fast"), policy) == ("-m", "vendor/fast")


def test_conflicting_tier_mappings_refuse_instead_of_choosing():
    policy = {"requested_model_alternatives": {"opus": {"claude-opus-5": "a/x"}, "sonnet": {"claude-opus-5": "a/y"}}}
    with pytest.raises(ValueError, match="maps claude-opus-5 to a/x and a/y"):
        launch.expand_openrouter_model_arg(("-m", "claude-opus-5"), policy)


@pytest.fixture
def proxy(monkeypatch):
    pf = CodexPreflight(
        installed=True,
        version="0.141.0",
        version_ok=True,
        auth_method="proxy_token",
        auth_source="forge_proxy",
        billing_mode="unknown",
        ready=True,
        blocking_reason=None,
        hook_seam="unknown",
        proxy_responses="native_direct",
        doctor_status=None,
    )
    preflight = Mock(return_value=pf)
    resolve = Mock(return_value=(BINDING, False))
    listener = Mock(
        return_value=proxies.ResponsesListener(
            "different/default",
            {"required_zdr": True, "requested_default_model": "first/default", "zdr_fallbacks": {REQUESTED: MAPPED}},
            "openrouter",
            "openrouter",
        )
    )
    monkeypatch.setattr(launch, "preflight_codex", preflight)
    monkeypatch.setattr(proxies, "ensure_proxy", resolve)
    monkeypatch.setattr(proxies, "read_responses_listener", listener)
    return SimpleNamespace(pf=preflight, resolve=resolve, listener=listener)


def test_managed_creation_resolves_template_and_model_precedence(proxy):
    preflight, selected = launch.resolve_codex_proxy_launch(
        proxy_name=BINDING.template,
        extra_args=["-c", "model=ignored", "-m", REQUESTED],
    )
    proxy.pf.assert_called_once_with(loopback_auth=True)
    proxy.resolve.assert_called_once_with(BINDING.template)
    assert preflight.proxy_responses == "proxy_supported"
    assert (selected.requested_model, selected.dispatched_model) == (REQUESTED, MAPPED)
    assert selected.notices == (f"OpenRouter ZDR fallback: requested {REQUESTED}, dispatching {MAPPED}.",)


@pytest.mark.parametrize("provider,expected", [("openrouter", "google/gemini-4-carbon"), ("litellm", "gemini-carbon")])
@pytest.mark.parametrize("args", [("-m", "gemini-carbon"), ("--config=model='gemini-carbon'",)])
def test_managed_launch_commits_the_model_passed_to_codex(proxy, provider, expected, args):
    proxy.listener.return_value = proxies.ResponsesListener("default", {}, provider, provider)
    _, launch_plan = launch.resolve_codex_proxy_launch(proxy_name="primary", extra_args=args)
    assert launch_plan.requested_model == launch_plan.dispatched_model == expected
    assert launch.passthrough_model(launch_plan.client_args(args)) == expected


def test_resume_inspects_only_the_recorded_listener_and_replays_exact_slug(proxy):
    _, selected = launch.resolve_codex_proxy_launch(binding=BINDING, replay=(REQUESTED, MAPPED))
    proxy.resolve.assert_not_called()
    proxy.listener.assert_called_once_with(
        BINDING.base_url, expected_proxy_id="primary", expected_template=BINDING.template
    )
    assert (selected.requested_model, selected.dispatched_model) == (REQUESTED, MAPPED)


def test_resume_refuses_changed_mapping_even_with_same_explicit_slug(proxy):
    with pytest.raises(ValueError, match="previously dispatched"):
        launch.resolve_codex_proxy_launch(
            binding=BINDING, replay=(REQUESTED, "old/target"), extra_args=["-m", REQUESTED]
        )


def test_unknown_completed_selection_refuses_explicit_resume_before_network(proxy):
    with pytest.raises(ValueError, match="model to replay"):
        launch.resolve_codex_proxy_launch(binding=BINDING, extra_args=["-m", "new/target"])
    proxy.listener.assert_not_called()


def test_below_floor_rejects_before_starting_proxy(proxy):
    from dataclasses import replace

    proxy.pf.return_value = replace(proxy.pf.return_value, version="0.140.0")
    with pytest.raises(ValueError, match="0.141.0"):
        launch.resolve_codex_proxy_launch(proxy_name=BINDING.template)
    proxy.resolve.assert_not_called()


def test_corrupt_registered_origin_refuses_before_identity_request(proxy):
    proxy.resolve.return_value = (
        SimpleNamespace(proxy_id="primary", template=BINDING.template, base_url="http://example.org:1234"),
        False,
    )
    with pytest.raises(ValueError, match="loopback"):
        launch.resolve_codex_proxy_launch(proxy_name="primary")
    proxy.listener.assert_not_called()


@pytest.mark.parametrize(
    "args",
    [
        ["--model="],
        ["-m="],
        ["-m", "  "],
        ["-c", 'model=""'],
        ["--config=model=   "],
    ],
)
def test_blank_explicit_slug_refuses_before_listener_selection(proxy, args):
    for selection in ({"proxy_name": BINDING.template}, {"binding": BINDING, "replay": (REQUESTED, MAPPED)}):
        with pytest.raises(ValueError, match="nonempty model slug"):
            launch.resolve_codex_proxy_launch(extra_args=args, **selection)
    proxy.resolve.assert_not_called()
    proxy.listener.assert_not_called()
