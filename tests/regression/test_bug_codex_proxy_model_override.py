"""The proxy launcher respects the same model precedence when reporting and building argv."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from forge.cli.main import main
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
    ]
    with patch("forge.core.ops.codex_session.assert_codex_ready") as ready:
        for model_args, reference, template in cases:
            refused = CliRunner().invoke(main, ["sess", "start", "impl", "--runtime", "codex", *model_args])
            assert refused.exit_code == 1, refused.output
            assert reference in refused.output and f"--proxy {template}" in refused.output
    ready.assert_not_called()
    assert not (tmp_path / ".forge" / "sessions" / "impl").exists()


def test_direct_codex_resume_points_to_a_new_proxied_session():
    from forge.core.ops.codex_session import codex_resume_preflight
    from forge.core.ops.session import ForgeOpError
    from forge.core.runtime.launch_args import RuntimeLaunchArgs

    state = SimpleNamespace(name="impl", intent=SimpleNamespace(proxy=None))
    with patch("forge.core.ops.codex_session.assert_codex_ready") as ready:
        with pytest.raises(ForgeOpError, match="Start a new session with --proxy openrouter-gemini"):
            codex_resume_preflight(state, None, "instance", RuntimeLaunchArgs(codex_model="gemini-carbon"))
        ready.assert_not_called()
        codex_resume_preflight(state, None, "instance", RuntimeLaunchArgs(codex_model="astra"))
        ready.assert_called_once()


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
