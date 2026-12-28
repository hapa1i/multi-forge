"""Integration tests for backend CLI commands.

These tests verify the forge model backend CLI works end-to-end.
They don't require actual LiteLLM to be running - they test
the config management and registry operations.
"""

import json
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from forge.cli.main import main

pytestmark = pytest.mark.integration


@pytest.fixture
def isolated_forge_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Create an isolated FORGE_HOME for testing."""
    forge_home = tmp_path / ".forge"
    forge_home.mkdir()
    monkeypatch.setenv("FORGE_HOME", str(forge_home))
    return forge_home


class TestBackendCLI:
    """Integration tests for forge model backend commands."""

    def test_backend_list_empty(self, isolated_forge_home: Path) -> None:
        """Verify backend list shows built-in backends when no local backend is running."""
        runner = CliRunner()
        result = runner.invoke(main, ["model", "backend", "list"])

        assert result.exit_code == 0
        assert "Forge Model Backends" in result.output
        assert "openrouter" in result.output
        assert "litellm-remote" in result.output
        assert "No backends found" not in result.output

    def test_backend_create_copies_config(self, isolated_forge_home: Path) -> None:
        """Verify backend create copies config to correct location."""
        runner = CliRunner()
        result = runner.invoke(main, ["model", "backend", "create", "litellm"])

        assert result.exit_code == 0
        assert "Created" in result.output

        config_path = isolated_forge_home / "backends" / "litellm" / "config.yaml"
        assert config_path.exists()

        content = config_path.read_text()
        assert "model_list:" in content
        deployments = {entry["model_name"] for entry in yaml.safe_load(content)["model_list"]}
        assert {
            "anthropic/claude-opus-5-6",
            "anthropic/claude-sonnet-5-6",
            "anthropic/claude-haiku-5-5",
            "openai/gpt-6.3-astra",
            "gemini/gemini-helium",
            "gemini/gemini-4-neon",
            "gemini/gemini-4-hydrogen",
            "gemini/gemini-4-carbon",
            "gemini/gemini-4-argon",
            "gemini/gemini-3.1-pro-preview",
        } <= deployments
        assert {"openai/gpt-6.2-astra", "openai/gpt-6.2-sol", "openai/gpt-6-astra"} <= deployments

    @pytest.mark.parametrize(
        ("provider", "prior", "current"),
        [
            ("anthropic", "claude-sonnet-5-5", "claude-sonnet-5-6"),
            ("gemini", "gemini-4-neon", "gemini-helium"),
            ("openai", "gpt-6.2-astra", "gpt-6.3-astra"),
            ("gemini", "gemini-4-argon", "gemini-4-neon"),
            ("gemini", "gemini-4-carbon", "gemini-4-neon"),
            ("gemini", "gemini-3.8-flash", "gemini-4-hydrogen"),
            ("openai", "gpt-6-astra", "gpt-6.2-astra"),
        ],
    )
    def test_backend_create_already_exists(
        self, isolated_forge_home: Path, provider: str, prior: str, current: str
    ) -> None:
        """An upgrade cannot replace a user's older backend snapshot."""
        runner = CliRunner()
        config_path = isolated_forge_home / "backends" / "litellm" / "config.yaml"
        config_path.parent.mkdir(parents=True)
        config_path.write_text(
            "# Keep my provider configuration.\n"
            "model_list:\n"
            f"  - model_name: {provider}/{prior}\n"
            "    litellm_params:\n"
            f"      model: {provider}/{prior}\n"
            f"      api_key: os.environ/{provider.upper()}_API_KEY\n"
        )
        config_path.chmod(0o600)
        original = config_path.read_bytes()
        original_stat = config_path.stat()

        result = runner.invoke(main, ["model", "backend", "create", "litellm"])
        assert result.exit_code == 1
        assert "already exists" in result.output
        assert "forge model backend start" in result.output
        shown = runner.invoke(main, ["model", "backend", "show", "litellm-4000", "--raw"])
        assert shown.exit_code == 0
        assert f"{provider}/{prior}" in shown.output
        assert current not in shown.output
        assert config_path.read_bytes() == original
        assert config_path.stat().st_mtime_ns == original_stat.st_mtime_ns
        assert config_path.stat().st_mode == original_stat.st_mode

    def test_backend_delete_removes_config(self, isolated_forge_home: Path) -> None:
        """Verify backend delete removes config directory."""
        runner = CliRunner()

        runner.invoke(main, ["model", "backend", "create", "litellm"])
        config_dir = isolated_forge_home / "backends" / "litellm"
        assert config_dir.exists()

        result = runner.invoke(main, ["model", "backend", "delete", "litellm", "--yes"])
        assert result.exit_code == 0
        assert "Deleted" in result.output
        assert not config_dir.exists()

    def test_backend_delete_nonexistent_errors(self, isolated_forge_home: Path) -> None:
        """Verify backend delete errors for nonexistent backend."""
        runner = CliRunner()
        result = runner.invoke(main, ["model", "backend", "delete", "litellm", "--yes"])

        assert result.exit_code == 1
        assert "not found" in result.output.lower()

    def test_backend_start_requires_config(self, isolated_forge_home: Path) -> None:
        """Verify backend start fails without config."""
        runner = CliRunner()
        result = runner.invoke(main, ["model", "backend", "start", "litellm", "--port", "4000"])

        assert result.exit_code == 1
        assert "config not found" in result.output.lower() or "create it first" in result.output.lower()


class TestBackendRegistry:
    """Integration tests for backend registry persistence."""

    def test_registry_persists_across_commands(
        self, isolated_forge_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Verify registry state persists across CLI invocations."""
        from forge.backend.registry import (
            BackendRegistry,
            BackendRegistryStore,
            ManagedBackendProcess,
        )

        # Seed a running backend without starting an external process.
        store = BackendRegistryStore()
        instance = ManagedBackendProcess(
            process_id="litellm-4000",
            adapter_type="litellm",
            port=4000,
            pid=None,  # No PID - won't be pruned
            status="healthy",
            created_at="2026-02-03T10:00:00Z",
        )

        def add_backend(reg: BackendRegistry) -> None:
            reg.processes["litellm-4000"] = instance

        store.update(timeout_s=5.0, mutate=add_backend)

        runner = CliRunner()
        result = runner.invoke(main, ["model", "backend", "list"])

        assert result.exit_code == 0
        assert "Unmatched Managed Processes" in result.output
        assert "litellm-4000" in result.output
        assert "4000" in result.output

    def test_registry_file_format(self, isolated_forge_home: Path) -> None:
        """Verify registry file has correct JSON structure."""
        from forge.backend.registry import (
            BackendRegistry,
            BackendRegistryStore,
            ManagedBackendProcess,
        )

        store = BackendRegistryStore()
        instance = ManagedBackendProcess(
            process_id="litellm-4000",
            adapter_type="litellm",
            port=4000,
            status="healthy",
        )
        registry = BackendRegistry(processes={"litellm-4000": instance})
        store.write(registry)

        registry_path = isolated_forge_home / "backends" / "index.json"
        data = json.loads(registry_path.read_text())

        assert data["version"] == 2
        assert "litellm-4000" in data["processes"]
        assert data["processes"]["litellm-4000"]["process_id"] == "litellm-4000"
        assert data["processes"]["litellm-4000"]["port"] == 4000
