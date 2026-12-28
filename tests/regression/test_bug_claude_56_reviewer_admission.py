"""A successful isolation probe on an older Claude CLI cannot admit a 5.6 reviewer."""

import os
import subprocess
from pathlib import Path
from time import monotonic
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from forge.cli.main import main
from forge.core.reactive.reviewer_runtime import (
    READ_ONLY_FLAGS,
    require_reviewer_runtime,
)
from forge.policy.semantic.identity import select_supervisor_lane
from forge.policy.semantic.supervisor import run_supervisor_check
from forge.policy.types import ActionContext
from forge.session import IndexStore, SessionStore
from forge.session.models import SupervisorConfig
from tests.fixtures.session_state import publish_session_from_fields

pytestmark = pytest.mark.regression


@pytest.fixture
def claude(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    binary = tmp_path / "claude"
    binary.write_text("2.1.353")
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")

    def probe(argv, **kwargs):
        assert Path(argv[0]) == binary.resolve()
        assert "--version" in argv or "--help" in argv
        stdout = binary.read_text() if "--version" in argv else " ".join(READ_ONLY_FLAGS)
        return subprocess.CompletedProcess(argv, 0, stdout, "")

    monkeypatch.setattr("forge.core.reactive.reviewer_runtime.run_guarded", probe)
    monkeypatch.setattr("forge.core.reactive.reviewer_settings.inherited_auth_settings", lambda *args, **kwargs: {})
    return binary


@pytest.mark.parametrize("tier", ["opus", "sonnet"])
def test_setup_checks_the_pin_against_cached_version_before_saving(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, claude: Path, tier: str
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".git").mkdir()
    (tmp_path / ".forge").mkdir()
    publish_session_from_fields(IndexStore(), "worker", tmp_path, tmp_path)
    store = SessionStore(str(tmp_path), "worker")
    original = store.manifest_path.read_bytes()
    plan = tmp_path / "plan.md"
    plan.write_text("Add a greeting.")
    model = f"claude-{tier}-5-6"
    args = [
        "policy",
        "supervisor",
        "set",
        "--session",
        "worker",
        "--plan",
        str(plan),
        "--no-supervisor-proxy",
        "--model",
        f"claude-{tier}-5.6",
    ]

    def check_older_pin() -> None:
        assert require_reviewer_runtime(
            env=dict(os.environ), deadline=monotonic() + 10, model=f"claude-{tier}-5-5"
        ) == str(claude.resolve())

    check_older_pin()
    with patch("forge.core.reactive.reviewer_runtime.run_guarded") as probe:
        refused = CliRunner().invoke(main, args)
        assert refused.exit_code == 1, refused.output
        assert f"{model} requires Claude Code 2.1.354" in " ".join(refused.stderr.split())
        assert store.manifest_path.read_bytes() == original
        check_older_pin()
        probe.assert_not_called()

    claude.write_text("2.1.354 (Claude Code)")
    accepted = CliRunner().invoke(main, args)
    assert accepted.exit_code == 0, accepted.output
    policy = store.read().intent.policy
    assert policy and policy.supervisor and policy.supervisor.supervisor_model == model


@pytest.mark.parametrize("auth_mode", ["inherit", "subscription-only"])
def test_hook_rechecks_before_auth_or_inference(tmp_path: Path, claude: Path, auth_mode: str) -> None:
    plan = tmp_path / "plan.md"
    plan.write_text("Add a greeting.")
    backend = "claude-max" if auth_mode == "subscription-only" else "anthropic-direct"
    lane = select_supervisor_lane(backend=backend, model="claude-sonnet-5-6")
    config = SupervisorConfig(
        forge_root=str(tmp_path),
        plan_override_path=str(plan),
        supervisor_model=lane.model,
        direct=True,
        auth_mode=auth_mode,
    )
    action = ActionContext(
        origin="claude_code",
        event="PreToolUse.Write",
        tool_name="Write",
        tool_args={},
        repo_root=str(tmp_path),
        session_name="worker",
        target_path="greeting.txt",
        new_content="hello",
    )
    with (
        patch("forge.core.reactive.supervisor_auth.validate_subscription_location"),
        patch("forge.core.reactive.supervisor_auth.run_guarded") as status,
        patch("forge.core.reactive.watchdog.run_guarded") as invoke,
    ):
        refused = run_supervisor_check(config, action, lane_record=lane)
    assert refused.dispatched is False
    assert any("requires Claude Code 2.1.354" in warning for warning in refused.decision.warnings)
    status.assert_not_called()
    invoke.assert_not_called()
