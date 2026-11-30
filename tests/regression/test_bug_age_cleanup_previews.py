"""Age cleanup must report each frozen inventory before destructive work starts."""

from pathlib import Path

import click
import pytest
from click.testing import CliRunner

from forge.cli.main import main
from forge.session import IndexStore, SessionStore
from forge.session.deletion import apply_session_deletion
from forge.session.workers import capture_session_instance, session_worker_lease
from tests.fixtures.session_state import publish_session_from_fields

pytestmark = pytest.mark.regression


def _old_session(project: Path, name: str) -> Path:
    index = IndexStore()
    publish_session_from_fields(index, name, project, project)
    index.update_session(name, "2020-01-01T00:00:00Z", forge_root=str(project))
    artifact = project / ".forge" / "artifacts" / name / "message.txt"
    artifact.parent.mkdir(parents=True)
    artifact.write_text("owned content")
    return artifact


@pytest.mark.parametrize("verbose", [False, True])
@pytest.mark.parametrize("apply", [False, True])
def test_age_cleanup_identifies_same_named_refused_project(tmp_path, monkeypatch, verbose, apply):
    monkeypatch.chdir(tmp_path)
    allowed, blocked = tmp_path / "allowed", tmp_path / "blocked"
    admitted_file = _old_session(allowed, "same")
    refused_file = _old_session(blocked, "same")
    options = ["--verbose"] if verbose else []
    if apply:
        options.append("--yes")
    token = capture_session_instance(blocked, "same")
    with session_worker_lease(blocked, "same", expected_instance_id=token, label="fixture worker"):
        result = CliRunner().invoke(main, ["session", "clean", "--older-than", "1", *options])
    assert result.exit_code == 1, result.output
    heading = f"Delete same ({blocked})" if verbose else f"Forge project {blocked}"
    assert heading in result.stdout
    assert result.stdout.count("fixture worker") == 1
    assert result.stdout.index(heading) < result.stdout.index("fixture worker")
    assert (str(refused_file) in result.stdout) == verbose
    assert ("Cleaned 1 session(s)" if apply else "Would delete 1 session(s)") in result.stdout
    assert refused_file.exists()
    assert admitted_file.exists() == (not apply)


def test_verbose_age_cleanup_prints_every_plan_before_first_removal(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    artifacts = [_old_session(tmp_path, name) for name in ("first", "second")]
    removed = []

    def interrupt_second(index, plan, **kwargs):
        if removed:
            raise KeyboardInterrupt()
        click.echo("First apply begins")
        apply_session_deletion(index, plan, **kwargs)
        removed.append(plan.name)

    monkeypatch.setattr("forge.session.cleanup.apply_session_deletion", interrupt_second)
    result = CliRunner().invoke(main, ["session", "clean", "--older-than", "1", "--yes", "--verbose"])
    assert result.exit_code == 1 and "Aborted!" in result.output
    preview, marker, _ = result.stdout.partition("First apply begins")
    assert marker and all(str(artifact) in preview for artifact in artifacts)
    assert len(removed) == 1 and not SessionStore(str(tmp_path), removed[0]).exists()
    assert sum(artifact.exists() for artifact in artifacts) == 1
