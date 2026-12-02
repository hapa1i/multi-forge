"""The proxy launcher respects the same model precedence when reporting and building argv."""

from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, patch

import pytest
import yaml
from click.testing import CliRunner

from forge.cli.main import main
from forge.config.loader import get_user_template_path, read_shipped_template
from forge.core.ops.codex_session import require_direct_codex_model
from forge.core.ops.session import ForgeOpError
from forge.core.runtime.codex_proxy_launch import expand_openrouter_model_arg
from forge.core.runtime.launch_args import RuntimeLaunchArgs
from forge.proxy.proxies import ProxyEntry, ProxyRegistry, ProxyRegistryStore
from forge.proxy.proxy_orchestrator import (
    ProxyNotResponsesCapableError,
    ProxyUnreachableError,
    ResponsesListener,
    create_proxy_file,
)
from forge.session.codex_invoke import _build_codex_proxy_argv, passthrough_model

pytestmark = pytest.mark.regression


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["-c", 'model="custom/model"'], "custom/model"),
        (["--config", "model = 'custom/model'"], "custom/model"),
        (["--config=model=old", "-cmodel=custom/model"], "custom/model"),
        (["-c", 'model="old"', "-c=model=custom/model"], "custom/model"),
        (["-c", "model=old", "-m", "flag-model", "--config=model=last"], "flag-model"),
        (["--model=flag-model", "-c", "model=last"], "flag-model"),
        (["-c", 'model_alias="other"', "--", "-c", "model=other"], None),
    ],
)
def test_explicit_model_wins_over_proxy_default(args, expected):
    assert passthrough_model(args) == expected
    argv = _build_codex_proxy_argv(
        base_url="http://localhost:1234",
        sandbox="read-only",
        model="default",
        passthrough=args,
    )
    assert ("default" in argv) == (expected is None)
    assert argv[-len(args) :] == args


def test_managed_interactive_start_accepts_forge_model(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".git").mkdir()
    (tmp_path / ".forge").mkdir()
    with patch("forge.cli.session_codex.launch_interactive_codex_session", return_value=0) as launch:
        args = ["sess", "start", "--runtime", "codex", "--proxy", "openrouter-gemini", "--model", "gemini-carbon"]
        result = CliRunner().invoke(main, args)
        assert result.exit_code == 0, result.output
        assert launch.call_args.kwargs["proxy_name"] == "openrouter-gemini"
        assert launch.call_args.kwargs["launch_args"].runtime_argv("codex") == ["-m", "gemini-carbon"]
        for tail in (["-m", "other"], ["-c", "model=other"]):
            refused = CliRunner().invoke(main, [*args, "--", *tail])
            assert refused.exit_code == 1 and "Choose one model override" in refused.output
        launch.assert_called_once()


def test_direct_codex_start_refuses_another_providers_model_before_any_session_write(tmp_path, monkeypatch):
    """Without --proxy, a Gemini alias used to create the session and fail at the first native turn."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".git").mkdir()
    (tmp_path / ".forge").mkdir()
    cases = [
        (["--model", "gemini-carbon"], "google/gemini-4-carbon", "openrouter-gemini"),
        (["--", "-m", "gemini-carbon"], "google/gemini-4-carbon", "openrouter-gemini"),
        (["--model", "claude-opus"], "claude-opus-5-5", "openrouter-anthropic"),  # served by template maps
        (["--model", "claude-sonnet-5[1m]"], "claude-sonnet-5", "openrouter-anthropic"),
    ]
    with patch(
        "forge.core.ops.codex_session.assert_codex_ready",
        side_effect=AssertionError("unexpected preflight"),
    ) as ready:
        for model_args, reference, template in cases:
            refused = CliRunner().invoke(main, ["sess", "start", "impl", "--runtime", "codex", *model_args])
            assert refused.exit_code == 1, refused.output
            assert reference in refused.output and f"--proxy {template}" in refused.output
    ready.assert_not_called()
    assert not (tmp_path / ".forge" / "sessions" / "impl").exists()


def test_direct_codex_resume_points_to_a_new_proxied_session():
    from forge.core.ops.codex_session import codex_resume_preflight

    state = SimpleNamespace(name="impl", intent=SimpleNamespace(proxy=None))
    with patch("forge.core.ops.codex_session.assert_codex_ready") as ready:
        with pytest.raises(ForgeOpError, match="Start a new session with --proxy openrouter-gemini"):
            codex_resume_preflight(state, None, "instance", RuntimeLaunchArgs(codex_model="gemini-carbon"))
        ready.assert_not_called()
        codex_resume_preflight(state, None, "instance", RuntimeLaunchArgs(codex_model="astra"))
        ready.assert_called_once()


@pytest.mark.parametrize("resuming", [None, "impl"])
@pytest.mark.parametrize(
    "launch_args,original,slug,template",
    [
        (
            RuntimeLaunchArgs(codex_model="vertex_ai/gemini-4-carbon"),
            "vertex_ai/gemini-4-carbon",
            "google/gemini-4-carbon",
            "openrouter-gemini",
        ),
        (
            RuntimeLaunchArgs(passthrough=("-c", 'model="anthropic/claude-opus-5-5"')),
            "anthropic/claude-opus-5-5",
            "anthropic/claude-opus-5.5",
            "openrouter-anthropic",
        ),
    ],
)
def test_recovery_replaces_a_provider_specific_slug_in_the_existing_model_option(
    launch_args, original, slug, template, resuming
):
    with pytest.raises(ForgeOpError) as error:
        require_direct_codex_model(launch_args, resuming=resuming)
    message = str(error.value)
    assert f"--proxy {template}" in message
    assert f"Replace {original!r} with {slug!r} in your model option." in message
    if resuming:
        assert "Start a new session" in message
    elif launch_args.passthrough:
        assert "before '--'" in message


@pytest.mark.parametrize("later_template_serves", [True, False])
def test_direct_recovery_skips_ambiguous_template(later_template_serves):
    first = get_user_template_path("codex-responses-openrouter")
    first.parent.mkdir()
    config = yaml.safe_load(read_shipped_template("openrouter-anthropic"))
    config["proxy"]["openrouter"]["model_alternatives"]["sonnet"]["claude-fable-5-2"] = "anthropic/claude-sonnet-5"
    ambiguous = yaml.safe_dump(config)
    first.write_text(ambiguous)
    if not later_template_serves:
        get_user_template_path("openrouter-anthropic").write_text(ambiguous)
    route = "openrouter-anthropic" if later_template_serves else "<id-or-template>"
    with pytest.raises(ForgeOpError, match=f"Add --proxy {route}"):
        require_direct_codex_model(RuntimeLaunchArgs(codex_model="fable"))
    # A full slug selects one of the two targets explicitly.
    with pytest.raises(ForgeOpError) as error:
        require_direct_codex_model(RuntimeLaunchArgs(codex_model="anthropic/claude-fable-5.2"))
    assert "Add --proxy codex-responses-openrouter." in str(error.value)
    assert "Replace" not in str(error.value)


def test_direct_recovery_skips_unrelated_template_with_invalid_yaml():
    first = get_user_template_path("codex-responses-openrouter")
    first.parent.mkdir()
    first.write_text("proxy: [\n")
    with pytest.raises(ForgeOpError, match="Add --proxy openrouter-anthropic"):
        require_direct_codex_model(RuntimeLaunchArgs(codex_model="claude-opus"))


@pytest.mark.parametrize("mapped", ["anthropic/claude-sonnet-5", "private/custom-model", "claude-fable-5-2"])
def test_recovery_preserves_explicit_fable_without_a_matching_openrouter_slug(mapped):
    template = get_user_template_path("openrouter-anthropic")
    template.parent.mkdir()
    config = yaml.safe_load(read_shipped_template("openrouter-anthropic"))
    config["proxy"]["openrouter"]["model_alternatives"]["opus"]["claude-fable-5-2"] = mapped
    template.write_text(yaml.safe_dump(config))
    with pytest.raises(ForgeOpError) as error:
        require_direct_codex_model(RuntimeLaunchArgs(codex_model="anthropic/claude-fable-5.2"))
    message = str(error.value)
    assert "Add --proxy openrouter-anthropic." in message
    assert "Replace" not in message
    with pytest.raises(ForgeOpError, match="Add --proxy <id-or-template>"):
        require_direct_codex_model(RuntimeLaunchArgs(codex_model="fable"))


@pytest.mark.parametrize(
    "args",
    [("-m", " glm-5.2 "), ("--config", 'model=" glm-5.2 "')],
)
def test_openrouter_expands_the_padded_catalog_name_recognized_by_direct_recovery(args):
    with pytest.raises(ForgeOpError, match="Add --proxy openrouter-glm"):
        require_direct_codex_model(RuntimeLaunchArgs(passthrough=args))
    assert passthrough_model(expand_openrouter_model_arg(args, {})) == "z-ai/glm-5.2"


def test_recovery_skips_a_template_name_shared_by_two_active_instances():
    entries = {
        name: ProxyEntry(name, "openrouter-gemini", f"http://localhost:{port}", port, status="healthy")
        for name, port in (("gemini-one", 8201), ("gemini-two", 8202))
    }
    ProxyRegistryStore().write(ProxyRegistry(proxies=entries))
    with pytest.raises(ForgeOpError, match=r"Add --proxy openrouter-gemini-flash\."):
        require_direct_codex_model(RuntimeLaunchArgs(codex_model="gemini-carbon"))


@pytest.mark.parametrize(
    "name,template,status,listener_result,expected",
    [
        (
            "openrouter-gemini",
            "litellm-anthropic",
            "healthy",
            ProxyNotResponsesCapableError("openai_translated"),
            "openrouter-gemini-flash",
        ),
        ("openrouter-gemini", "codex-responses-local", "healthy", "litellm", "openrouter-gemini-flash"),
        ("openrouter-gemini", "openrouter-anthropic", "stopped", None, "openrouter-gemini-flash"),
        ("openrouter-gemini", "openrouter-anthropic", "healthy", "openrouter", "openrouter-gemini"),
        ("serving-gemini", "openrouter-gemini", "healthy", "openrouter", "serving-gemini"),
        (
            "dead-gemini",
            "openrouter-gemini",
            "healthy",
            ProxyUnreachableError("connection refused"),
            "openrouter-gemini-flash",
        ),
    ],
)
def test_recovery_checks_the_selected_listener(name, template, status, listener_result, expected):
    url = "http://localhost:8201"
    create_proxy_file(
        proxy_id=name, template=template, base_url=url, port=8201, upstream_base_url="http://localhost:9000"
    )
    entry = ProxyEntry(name, template, url, 8201, status=status)
    ProxyRegistryStore().write(ProxyRegistry(proxies={name: entry}))
    if expected == name:
        overlay = get_user_template_path("openrouter-gemini")
        overlay.parent.mkdir()
        overlay.write_text(read_shipped_template("codex-responses-local"))
    with patch("forge.proxy.proxy_orchestrator.read_responses_listener") as read:
        if isinstance(listener_result, Exception):
            read.side_effect = listener_result
        else:
            read.return_value = ResponsesListener(None, {}, listener_result, listener_result)
        with pytest.raises(ForgeOpError) as error:
            require_direct_codex_model(RuntimeLaunchArgs(codex_model="gemini-carbon"))
        assert f"Add --proxy {expected}." in str(error.value)
        if status == "healthy":
            read.assert_called_once_with(url, expected_proxy_id=name, expected_template=template, timeout_s=ANY)
        else:
            read.assert_not_called()


def test_fable_recovery_skips_a_saved_mapping_that_the_listener_has_not_loaded():
    name, template, url = "team", "openrouter-anthropic", "http://localhost:8201"
    create_proxy_file(
        proxy_id=name, template=template, base_url=url, port=8201, upstream_base_url="http://localhost:9000"
    )
    entry = ProxyEntry(name, template, url, 8201, status="healthy")
    ProxyRegistryStore().write(ProxyRegistry(proxies={name: entry}))
    policy = {"requested_model_alternatives": {"opus": {"claude-fable-5-2": "anthropic/claude-sonnet-5"}}}
    live = ResponsesListener(None, policy, "openrouter", "openrouter")
    with (
        patch("forge.proxy.proxy_orchestrator.read_responses_listener", return_value=live),
        pytest.raises(ForgeOpError, match="Add --proxy <id-or-template>"),
    ):
        require_direct_codex_model(RuntimeLaunchArgs(codex_model="fable"))


def test_recovery_skips_non_loopback_registry_address_before_contacting_it():
    name = "remote-gemini"
    entry = ProxyEntry(name, "openrouter-gemini", "http://example.test:8201", 8201, status="healthy")
    ProxyRegistryStore().write(ProxyRegistry(proxies={name: entry}))
    with (
        patch("forge.proxy.proxy_orchestrator.read_responses_listener") as read,
        pytest.raises(ForgeOpError, match=r"Add --proxy openrouter-gemini-flash\."),
    ):
        require_direct_codex_model(RuntimeLaunchArgs(codex_model="gemini-carbon"))
    read.assert_not_called()


@pytest.mark.parametrize("damaged", [b"{", b"\xff"], ids=["invalid-json", "invalid-utf8"])
def test_corrupt_registry_keeps_direct_refusal_and_catalog_slug(damaged):
    registry = ProxyRegistryStore().registry_path
    registry.parent.mkdir()
    registry.write_bytes(damaged)
    with pytest.raises(ForgeOpError) as error:
        require_direct_codex_model(RuntimeLaunchArgs(codex_model="vertex_ai/gemini-4-carbon"))
    assert "--proxy <id-or-template>" in str(error.value)
    assert "For OpenRouter, use 'google/gemini-4-carbon' in your model option." in str(error.value)
    assert registry.read_bytes() == damaged


@pytest.mark.parametrize(
    "model,shadowed,replacement,expected",
    [
        ("fable", "codex-responses-openrouter", "litellm-anthropic", "openrouter-anthropic"),
        ("gemini-carbon", "openrouter-gemini", "codex-responses-local", "openrouter-gemini-flash"),
    ],
)
def test_direct_recovery_skips_templates_retargeted_to_another_backend(model, shadowed, replacement, expected):
    template = get_user_template_path(shadowed)
    template.parent.mkdir()
    template.write_text(read_shipped_template(replacement))
    with pytest.raises(ForgeOpError, match=f"Add --proxy {expected}\\."):
        require_direct_codex_model(RuntimeLaunchArgs(codex_model=model))


def test_direct_recovery_has_no_named_template_when_all_have_changed_backend():
    from forge.backend.sources import OPENROUTER_TEMPLATE_NAMES

    replacement = read_shipped_template("codex-responses-local")
    for name in OPENROUTER_TEMPLATE_NAMES:
        template = get_user_template_path(name)
        template.parent.mkdir(exist_ok=True)
        template.write_text(replacement)
    with pytest.raises(ForgeOpError, match="Add --proxy <id-or-template>"):
        require_direct_codex_model(RuntimeLaunchArgs(codex_model="gemini-carbon"))
    with pytest.raises(ForgeOpError) as error:
        require_direct_codex_model(RuntimeLaunchArgs(codex_model="vertex_ai/gemini-4-carbon"))
    assert "--proxy <id-or-template>" in str(error.value)
    assert "For OpenRouter, use 'google/gemini-4-carbon' in your model option." in str(error.value)


def test_claude_alias_on_an_openrouter_proxy_requests_the_proxy_slug():
    """`-m claude-opus` reached OpenRouter as a bare alias: Claude models have no OpenRouter catalog route."""
    policy = {
        "requested_default_model": "anthropic/claude-sonnet-5.5",
        "requested_tier_mappings": {"opus": "anthropic/claude-opus-5.5", "sonnet": "anthropic/claude-sonnet-5.5"},
        "requested_model_alternatives": {
            "opus": {"claude-fable-5-2": "anthropic/claude-fable-5.2"},
            "sonnet": {"claude-fable-5-2": "anthropic/claude-sonnet-5"},
        },
        "required_zdr": True,
        "zdr_fallbacks": {"anthropic/claude-fable-5.2": "anthropic/claude-opus-5.5"},
    }
    runtime = MagicMock()
    runtime.detect.return_value = "0.141.0"
    entry = SimpleNamespace(proxy_id="claude", base_url="http://127.0.0.1:8095", template="openrouter-anthropic")

    def start(model):
        invoke = MagicMock(return_value=0)
        with (
            patch("forge.cli.codex.get_runtime", return_value=runtime),
            patch("forge.proxy.proxy_orchestrator.ensure_proxy", return_value=(entry, False)),
            patch("forge.proxy.proxy_orchestrator.read_responses_launch", return_value=(None, policy)),
            patch("forge.session.codex_invoke.invoke_codex_bare_proxy", invoke),
        ):
            result = CliRunner().invoke(main, ["codex", "start", "--proxy", "claude", "--", "-m", model])
        return result, " ".join(result.output.split()), invoke

    result, output, invoke = start("claude-opus")
    assert result.exit_code == 0, output
    assert invoke.call_args.kwargs["passthrough"][-2:] == ["-m", "anthropic/claude-opus-5.5"]

    result, output, invoke = start("fable")
    assert result.exit_code == 1 and "fable to anthropic/claude-fable-5.2 and anthropic/claude-sonnet-5" in output
    invoke.assert_not_called()

    del policy["requested_model_alternatives"]["sonnet"]
    result, output, invoke = start("fable")
    assert result.exit_code == 0, output
    assert invoke.call_args.kwargs["passthrough"][-2:] == ["-m", "anthropic/claude-fable-5.2"]
    assert "requested anthropic/claude-fable-5.2, dispatching anthropic/claude-opus-5.5" in output
