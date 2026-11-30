"""Unit tests for proxy orchestration."""

from __future__ import annotations

import inspect
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest
import yaml

from forge.config.loader import get_proxy_file_path, load_proxy_instance_config
from forge.proxy.ports import NoAvailablePortError
from forge.proxy.proxies import ProxyEntry, ProxyRegistry, ProxyRegistryStore
from forge.proxy.proxy_orchestrator import (
    ProxyIdentityMismatchError,
    ProxyNotResponsesCapableError,
    ProxyStartError,
    ProxyUnreachableError,
    read_responses_launch,
    start_proxy,
)


class _Proc:
    """Fake process object for orchestrator tests."""

    returncode = None

    def __init__(self, pid: int = 4242):
        self.pid = pid

    def poll(self):
        return None


# Template loading


def test_load_template_for_proxy_wraps_malformed_template(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A malformed template surfaces as ProxyStartError, honoring start_proxy's documented contract.

    Regression: the orchestrator re-loaded templates via load_config, whose shape errors
    (AttributeError from 'tier_overrides: []') bypassed callers' `except ProxyStartError`
    guard and tracebacked.
    """
    from forge.proxy.proxy_orchestrator import _load_template_for_proxy

    monkeypatch.setenv("FORGE_HOME", str(tmp_path))
    tpl_dir = tmp_path / "templates"
    tpl_dir.mkdir()
    (tpl_dir / "bad-overrides.yaml").write_text(
        "proxy:\n"
        "  family: openai\n"
        "  backend: openrouter\n"
        "  default_port: 9911\n"
        "  openrouter:\n"
        "    tier_overrides: []\n"
    )

    with pytest.raises(ProxyStartError, match="Invalid template 'bad-overrides'"):
        _load_template_for_proxy("bad-overrides")


def test_find_available_port_wrapper_preserves_contract(orchestrator, monkeypatch: pytest.MonkeyPatch) -> None:
    signature = inspect.signature(orchestrator._find_available_port)
    assert str(signature) == "(*, start_port: 'int', max_attempts: 'int') -> 'int'"

    def _no_port(start_port: int, max_attempts: int) -> int:
        raise NoAvailablePortError

    monkeypatch.setattr(orchestrator, "_find_available_loopback_port", _no_port)

    with pytest.raises(ProxyStartError, match="Could not find an available port in range 8100-8102"):
        orchestrator._find_available_port(start_port=8100, max_attempts=3)


# Reuse / adopt / spawn basics


def test_start_reuses_healthy_updates_last_seen(
    orch_stubs, orch_registry, orch_health, orchestrator, monkeypatch
) -> None:
    registry_path = orch_registry.registry_path
    registry_path.parent.mkdir(parents=True, exist_ok=True)
    registry_path.write_text("""
{
  "version": 1,
  "proxies": {
    "proxy_1": {
      "proxy_id": "proxy_1",
      "template": "litellm-openai",
      "base_url": "http://localhost:8085",
      "port": 8085,
      "pid": 123,
      "created_at": "2025-12-20T00:00:00+00:00",
      "last_seen_at": "2025-12-20T00:01:00+00:00",
      "status": "healthy"
    }
  }
}
""".strip() + "\n")

    monkeypatch.setattr(orchestrator, "now_iso", lambda: "2025-12-21T00:00:00+00:00")

    result = start_proxy(template="litellm-openai")

    assert result.source == "reuse"
    assert result.proxy.proxy_id == "proxy_1"
    assert result.proxy.last_seen_at == "2025-12-21T00:00:00+00:00"


def test_start_adopts_healthy_default_port(orch_stubs, orch_registry, orch_health, orchestrator, monkeypatch) -> None:
    monkeypatch.setattr(orchestrator, "_get_template_default_port", lambda _: 5555)

    def _health(
        *,
        base_url: str,
        expected_template: str,
        timeout_s: float,
        expected_proxy_id: str | None = None,
        require_unregistered: bool = False,
    ) -> bool:
        assert expected_proxy_id is None
        assert require_unregistered is True
        return base_url == "http://localhost:5555" and expected_template == "litellm-openai"

    orch_health(_health)
    monkeypatch.setattr(orchestrator, "_new_proxy_id", lambda existing=None: "proxy_adopted")
    monkeypatch.setattr(orchestrator, "now_iso", lambda: "2025-12-21T00:00:00+00:00")

    result = start_proxy(template="litellm-openai")

    assert result.source == "adopt"
    assert result.proxy.proxy_id == "proxy_adopted"
    assert result.proxy.pid is None

    registry = orch_registry.read()
    assert "proxy_adopted" in registry.proxies


def test_start_rejects_adopt_when_live_proxy_has_identity(
    tmp_path,
    orch_stubs,
    orch_registry,
    orchestrator,
    monkeypatch,
) -> None:
    """Healthy default-port proxies that already report an identity must not be adopted."""
    monkeypatch.setattr(orchestrator, "_get_template_default_port", lambda _: 8085)
    monkeypatch.setattr(orchestrator, "_is_port_in_use", lambda port: port == 8085)
    monkeypatch.setattr(orchestrator, "_find_available_port", lambda **_: 8086)
    monkeypatch.setattr(orchestrator, "_new_proxy_id", lambda existing=None: "proxy_spawned")
    monkeypatch.setattr(orchestrator, "now_iso", lambda: "2026-03-20T12:00:00+00:00")
    monkeypatch.setattr(
        orchestrator,
        "_spawn_proxy_process",
        lambda **_: (_Proc(pid=9999), tmp_path / "stderr.log"),
    )

    health_calls: list[tuple[str, str | None, bool]] = []

    def _health(
        *,
        base_url: str,
        expected_template: str,
        timeout_s: float,
        expected_proxy_id: str | None = None,
        require_unregistered: bool = False,
    ) -> bool:
        assert expected_template == "litellm-openai"
        health_calls.append((base_url, expected_proxy_id, require_unregistered))

        if base_url == "http://localhost:8085":
            # Simulate a healthy proxy already owned by another Forge home.
            return not require_unregistered

        return False

    monkeypatch.setattr(orchestrator, "check_proxy_health", _health)

    result = start_proxy(template="litellm-openai")

    assert result.source == "spawn"
    assert result.proxy.proxy_id == "proxy_spawned"
    assert result.proxy.port == 8086
    assert ("http://localhost:8085", None, True) in health_calls


def test_start_spawns_new_and_persists(
    tmp_path, orch_stubs, orch_registry, orch_health, orchestrator, monkeypatch
) -> None:
    monkeypatch.setattr(orchestrator, "_get_template_default_port", lambda _: 5555)
    monkeypatch.setattr(orchestrator, "_is_port_in_use", lambda _: False)
    monkeypatch.setattr(orchestrator, "_find_available_port", lambda **_: 7777)
    orch_health(False)

    monkeypatch.setattr(
        orchestrator,
        "_spawn_proxy_process",
        lambda **_: (_Proc(), tmp_path / "stderr.log"),
    )
    monkeypatch.setattr(orchestrator, "_new_proxy_id", lambda existing=None: "proxy_spawned")
    monkeypatch.setattr(orchestrator, "now_iso", lambda: "2025-12-21T00:00:00+00:00")

    result = start_proxy(template="litellm-openai")

    assert result.source == "spawn"
    assert result.proxy.proxy_id == "proxy_spawned"
    assert result.proxy.pid == 4242
    assert result.proxy.base_url == "http://localhost:7777"

    registry = orch_registry.read()
    assert "proxy_spawned" in registry.proxies

    proxy_config = load_proxy_instance_config("proxy_spawned")
    assert proxy_config is not None
    assert proxy_config.backend == "litellm-remote"
    persisted = yaml.safe_load(get_proxy_file_path("proxy_spawned").read_text())
    assert "retention_days" not in persisted["audit"]
    assert "max_total_mb" not in persisted["audit"]
    assert "provider_trace" not in persisted


def test_start_persists_failed_reuse_status_before_spawn(
    tmp_path, orch_stubs, orch_registry, orch_health, orchestrator, monkeypatch
) -> None:
    """A stale active entry must be marked unhealthy before a fresh proxy is spawned."""
    registry_path = orch_registry.registry_path
    registry_path.parent.mkdir(parents=True, exist_ok=True)
    registry_path.write_text("""
{
  "version": 1,
  "proxies": {
    "proxy_1": {
      "proxy_id": "proxy_1",
      "template": "litellm-openai",
      "base_url": "http://localhost:8085",
      "port": 8085,
      "pid": 123,
      "created_at": "2025-12-20T00:00:00+00:00",
      "last_seen_at": "2025-12-20T00:01:00+00:00",
      "status": "healthy"
    }
  }
}
""".strip() + "\n")

    monkeypatch.setattr(orchestrator, "_get_template_default_port", lambda _: 5555)
    monkeypatch.setattr(orchestrator, "_is_port_in_use", lambda _: False)
    monkeypatch.setattr(orchestrator, "_find_available_port", lambda **_: 7777)
    monkeypatch.setattr(orchestrator, "_new_proxy_id", lambda existing=None: "proxy_2")
    monkeypatch.setattr(orchestrator, "now_iso", lambda: "2025-12-21T00:00:00+00:00")
    monkeypatch.setattr(
        orchestrator,
        "_spawn_proxy_process",
        lambda **_: (_Proc(pid=4242), tmp_path / "stderr.log"),
    )
    orch_health(False)

    result = start_proxy(template="litellm-openai")

    assert result.source == "spawn"
    assert result.proxy.proxy_id == "proxy_2"

    registry = orch_registry.read()
    assert registry.proxies["proxy_1"].status == "unhealthy"
    assert registry.proxies["proxy_2"].status == "healthy"


def test_start_does_not_persist_fresh_starting_reuse_failure(
    tmp_path, orch_stubs, orch_registry, orch_health, orchestrator, monkeypatch
) -> None:
    """A concurrent in-progress start must not be downgraded to unhealthy."""
    registry_path = orch_registry.registry_path
    registry_path.parent.mkdir(parents=True, exist_ok=True)
    registry_path.write_text("""
{
  "version": 1,
  "proxies": {
    "proxy_1": {
      "proxy_id": "proxy_1",
      "template": "litellm-openai",
      "base_url": "http://localhost:8085",
      "port": 8085,
      "pid": null,
      "created_at": "2999-01-01T00:00:00+00:00",
      "last_seen_at": null,
      "status": "starting"
    }
  }
}
""".strip() + "\n")

    monkeypatch.setattr(orchestrator, "_get_template_default_port", lambda _: 5555)
    monkeypatch.setattr(orchestrator, "_is_port_in_use", lambda _: False)
    monkeypatch.setattr(orchestrator, "_find_available_port", lambda **_: 7777)
    monkeypatch.setattr(orchestrator, "_new_proxy_id", lambda existing=None: "proxy_2")
    monkeypatch.setattr(orchestrator, "now_iso", lambda: "2025-12-21T00:00:00+00:00")
    monkeypatch.setattr(
        orchestrator,
        "_spawn_proxy_process",
        lambda **_: (_Proc(pid=4242), tmp_path / "stderr.log"),
    )
    orch_health(False)

    result = start_proxy(template="litellm-openai")

    assert result.source == "spawn"
    assert result.proxy.proxy_id == "proxy_2"

    registry = orch_registry.read()
    assert registry.proxies["proxy_1"].status == "starting"
    assert registry.proxies["proxy_2"].status == "healthy"


def test_start_timeout_terminates_process(tmp_path, orch_registry, orch_health, orchestrator, monkeypatch) -> None:
    # Does NOT use orch_stubs — needs custom _wait_until_healthy, _validate_template_exists, _ensure_template_credentials
    monkeypatch.setattr(orchestrator, "_validate_template_exists", lambda _: None)
    monkeypatch.setattr(orchestrator, "_ensure_template_credentials", lambda _: None)
    monkeypatch.setenv("LITELLM_BASE_URL", "https://litellm.test.example.com")
    monkeypatch.setattr(orchestrator, "_get_template_default_port", lambda _: 5555)
    monkeypatch.setattr(orchestrator, "_is_port_in_use", lambda _: False)
    monkeypatch.setattr(orchestrator, "_find_available_port", lambda **_: 7777)
    orch_health(False)

    proc = _Proc()
    monkeypatch.setattr(
        orchestrator,
        "_spawn_proxy_process",
        lambda **_: (proc, tmp_path / "stderr.log"),
    )

    terminated: dict[str, bool] = {"called": False}

    def _terminate(p):
        assert p is proc
        terminated["called"] = True

    monkeypatch.setattr(orchestrator, "_terminate_process", _terminate)

    def _wait(**_):
        raise ProxyStartError("Timed out")

    monkeypatch.setattr(orchestrator, "_wait_until_healthy", _wait)

    with pytest.raises(ProxyStartError, match="Timed out"):
        start_proxy(template="litellm-openai", timeout_s=0.01)

    assert terminated["called"] is True


# Subprocess env var passing


class TestSpawnPassesProxyIdCliArg:
    """Tests that _spawn_proxy_process passes --proxy-id as CLI arg."""

    def test_spawn_passes_proxy_id_cli_arg(self, monkeypatch: pytest.MonkeyPatch, orchestrator) -> None:
        """Verify _spawn_proxy_process passes --proxy-id in subprocess command."""
        import subprocess

        captured_cmd: list[str] = []

        def mock_popen(cmd, stdout, stderr, env):
            captured_cmd.extend(cmd)
            return _Proc(pid=1234)

        monkeypatch.setattr(orchestrator, "_check_proxy_dependencies", lambda **_kw: None)
        monkeypatch.setattr(subprocess, "Popen", mock_popen)

        _, _ = orchestrator._spawn_proxy_process(
            template="litellm-openai",
            host="localhost",
            port=8085,
            proxy_id="proxy_abc123",
        )

        assert "--proxy-id" in captured_cmd
        assert "--log-level" not in captured_cmd
        idx = captured_cmd.index("--proxy-id")
        assert captured_cmd[idx + 1] == "proxy_abc123"

    def test_spawn_does_not_set_forge_proxy_id_env(self, monkeypatch: pytest.MonkeyPatch, orchestrator) -> None:
        """Verify _spawn_proxy_process does not inject FORGE_PROXY_ID into env."""
        import subprocess

        captured_env: dict[str, str] = {}

        def mock_popen(cmd, stdout, stderr, env):
            captured_env.update(env)
            return _Proc(pid=1234)

        monkeypatch.setattr(orchestrator, "_check_proxy_dependencies", lambda **_kw: None)
        monkeypatch.setattr(subprocess, "Popen", mock_popen)
        monkeypatch.delenv("FORGE_PROXY_ID", raising=False)

        _, _ = orchestrator._spawn_proxy_process(
            template="litellm-openai",
            host="localhost",
            port=8085,
            proxy_id="proxy_abc123",
        )

        assert "FORGE_PROXY_ID" not in captured_env

    def test_spawn_preserves_existing_env_vars(self, monkeypatch: pytest.MonkeyPatch, orchestrator) -> None:
        """Verify _spawn_proxy_process doesn't drop existing env vars."""
        import subprocess

        monkeypatch.setenv("LITELLM_API_KEY", "secret_key_123")
        monkeypatch.setenv("HOME", "/home/user")

        captured_env: dict[str, str] = {}

        def mock_popen(cmd, stdout, stderr, env):
            captured_env.update(env)
            return _Proc(pid=1234)

        monkeypatch.setattr(orchestrator, "_check_proxy_dependencies", lambda **_kw: None)
        monkeypatch.setattr(subprocess, "Popen", mock_popen)

        _, _ = orchestrator._spawn_proxy_process(
            template="litellm-openai",
            host="localhost",
            port=8085,
            proxy_id="proxy_abc123",
        )

        assert captured_env["LITELLM_API_KEY"] == "secret_key_123"
        assert captured_env["HOME"] == "/home/user"


# Proxy ID generation timing


class TestStartGeneratesProxyIdBeforeSpawn:
    """Tests that start_proxy generates proxy_id before spawning."""

    def test_proxy_id_generated_before_spawn(
        self,
        tmp_path,
        orch_stubs,
        orch_registry,
        orch_health,
        orchestrator,
        monkeypatch,
    ) -> None:
        """Verify proxy_id is pre-generated so it can be passed to subprocess."""
        monkeypatch.setattr(orchestrator, "_get_template_default_port", lambda _: 5555)
        monkeypatch.setattr(orchestrator, "_is_port_in_use", lambda _: False)
        monkeypatch.setattr(orchestrator, "_find_available_port", lambda **_: 7777)
        orch_health(False)

        spawned_proxy_id: str | None = None

        def capture_spawn(*, template, host, port, proxy_id, provider=""):
            nonlocal spawned_proxy_id
            spawned_proxy_id = proxy_id
            return (_Proc(), tmp_path / "stderr.log")

        monkeypatch.setattr(orchestrator, "_spawn_proxy_process", capture_spawn)
        monkeypatch.setattr(orchestrator, "_new_proxy_id", lambda existing=None: "proxy_pregenerated")
        monkeypatch.setattr(orchestrator, "now_iso", lambda: "2025-12-21T00:00:00+00:00")

        result = start_proxy(template="litellm-openai")

        assert result.source == "spawn"
        assert result.proxy.proxy_id == "proxy_pregenerated"
        assert spawned_proxy_id == "proxy_pregenerated"


# Explicit proxy_id


class TestStartWithExplicitProxyId:
    """Tests for start_proxy() with explicit proxy_id parameter."""

    def _setup_spawn_mocks(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        orchestrator,
        orch_registry,
        orch_health,
    ) -> ProxyRegistryStore:
        """Common mock setup for spawn-path tests."""
        monkeypatch.setattr(orchestrator, "_get_template_default_port", lambda _: 8085)
        monkeypatch.setattr(orchestrator, "_is_port_in_use", lambda _: False)
        monkeypatch.setattr(orchestrator, "_find_available_port", lambda **_: 8085)
        orch_health(False)
        monkeypatch.setattr(orchestrator, "now_iso", lambda: "2026-01-01T00:00:00+00:00")

        monkeypatch.setattr(
            orchestrator,
            "_spawn_proxy_process",
            lambda **_: (_Proc(pid=9999), tmp_path / "stderr.log"),
        )
        return orch_registry

    def test_reuses_that_specific_proxy(
        self, orch_stubs, orch_registry, orch_health, orchestrator, monkeypatch
    ) -> None:
        """When proxy_id is given and that proxy is healthy, reuse it."""
        registry_path = orch_registry.registry_path
        registry_path.parent.mkdir(parents=True, exist_ok=True)
        registry_path.write_text(
            '{"version": 1, "proxies": {'
            '"my-proxy": {"proxy_id": "my-proxy", "template": "litellm-openai",'
            '"base_url": "http://localhost:9999", "port": 9999, "pid": 100,'
            '"created_at": "2026-01-01T00:00:00+00:00", "last_seen_at": "2026-01-01T00:00:00+00:00",'
            '"status": "healthy"}}}\n'
        )

        monkeypatch.setattr(orchestrator, "now_iso", lambda: "2026-01-02T00:00:00+00:00")

        result = start_proxy(template="litellm-openai", proxy_id="my-proxy")

        assert result.source == "reuse"
        assert result.proxy.proxy_id == "my-proxy"
        assert result.proxy.port == 9999

    def test_skips_other_template_proxies(
        self,
        tmp_path,
        orch_stubs,
        orch_registry,
        orch_health,
        orchestrator,
        monkeypatch,
    ) -> None:
        """When proxy_id is given, do NOT reuse other proxies for the same template."""
        registry_path = orch_registry.registry_path
        registry_path.parent.mkdir(parents=True, exist_ok=True)
        # "proxy_a" is healthy for the same template, but user asked for "my-proxy"
        registry_path.write_text(
            '{"version": 1, "proxies": {'
            '"proxy_a": {"proxy_id": "proxy_a", "template": "litellm-openai",'
            '"base_url": "http://localhost:8085", "port": 8085, "pid": 100,'
            '"created_at": "2026-01-01T00:00:00+00:00", "last_seen_at": "2026-01-01T00:00:00+00:00",'
            '"status": "healthy"}}}\n'
        )

        self._setup_spawn_mocks(tmp_path, monkeypatch, orchestrator, orch_registry, orch_health)

        result = start_proxy(template="litellm-openai", proxy_id="my-proxy")

        # Should NOT reuse proxy_a — it spawns a new one with the requested ID
        assert result.source == "spawn"
        assert result.proxy.proxy_id == "my-proxy"


# Explicit port


class TestStartWithExplicitPort:
    """Tests for start_proxy() with explicit port parameter."""

    def test_uses_explicit_port(
        self,
        tmp_path,
        orch_stubs,
        orch_registry,
        orch_health,
        orchestrator,
        monkeypatch,
    ) -> None:
        """When port is given, spawn at that port (no scanning)."""
        monkeypatch.setattr(orchestrator, "_get_template_default_port", lambda _: 8085)
        monkeypatch.setattr(orchestrator, "_is_port_in_use", lambda _: False)
        orch_health(False)
        monkeypatch.setattr(orchestrator, "now_iso", lambda: "2026-01-01T00:00:00+00:00")
        monkeypatch.setattr(orchestrator, "_new_proxy_id", lambda existing=None: "proxy_auto")

        monkeypatch.setattr(
            orchestrator,
            "_spawn_proxy_process",
            lambda **_: (_Proc(pid=5555), tmp_path / "stderr.log"),
        )

        # _find_available_port should NOT be called — track it
        find_port_called = {"called": False}
        original_find = orchestrator._find_available_port

        def _track_find(**kwargs):
            find_port_called["called"] = True
            return original_find(**kwargs)

        monkeypatch.setattr(orchestrator, "_find_available_port", _track_find)

        result = start_proxy(template="litellm-openai", port=9999)

        assert result.source == "spawn"
        assert result.proxy.port == 9999
        assert result.proxy.base_url == "http://localhost:9999"
        assert not find_port_called["called"], "_find_available_port should not be called with explicit port"

    def test_explicit_port_in_use_raises(
        self, orch_stubs, orch_registry, orch_health, orchestrator, monkeypatch
    ) -> None:
        """When port is given and in use (not adoptable), raise ProxyStartError."""
        monkeypatch.setattr(orchestrator, "_get_template_default_port", lambda _: 8085)
        monkeypatch.setattr(orchestrator, "_is_port_in_use", lambda _: True)
        orch_health(False)

        with pytest.raises(ProxyStartError, match="Port 9999 is already in use"):
            start_proxy(template="litellm-openai", port=9999)

    def test_explicit_port_adopts_healthy_process(
        self, orch_stubs, orch_registry, orch_health, orchestrator, monkeypatch
    ) -> None:
        """When port is given and a healthy process is there, adopt it."""
        monkeypatch.setattr(orchestrator, "_get_template_default_port", lambda _: 8085)
        monkeypatch.setattr(orchestrator, "_new_proxy_id", lambda existing=None: "proxy_adopted")
        monkeypatch.setattr(orchestrator, "now_iso", lambda: "2026-01-01T00:00:00+00:00")

        result = start_proxy(template="litellm-openai", port=9999)

        assert result.source == "adopt"
        assert result.proxy.port == 9999
        assert result.proxy.base_url == "http://localhost:9999"


# Both proxy_id and port


class TestStartWithBothProxyIdAndPort:
    """Tests for start_proxy() with both proxy_id and port."""

    def test_spawns_with_both(
        self,
        tmp_path,
        orch_stubs,
        orch_registry,
        orch_health,
        orchestrator,
        monkeypatch,
    ) -> None:
        """When both proxy_id and port are given, spawn uses both."""
        monkeypatch.setattr(orchestrator, "_get_template_default_port", lambda _: 8085)
        monkeypatch.setattr(orchestrator, "_is_port_in_use", lambda _: False)
        orch_health(False)
        monkeypatch.setattr(orchestrator, "now_iso", lambda: "2026-01-01T00:00:00+00:00")

        monkeypatch.setattr(
            orchestrator,
            "_spawn_proxy_process",
            lambda **_: (_Proc(pid=7777), tmp_path / "stderr.log"),
        )

        result = start_proxy(template="litellm-openai", proxy_id="my-proxy", port=9999)

        assert result.source == "spawn"
        assert result.proxy.proxy_id == "my-proxy"
        assert result.proxy.port == 9999
        assert result.proxy.base_url == "http://localhost:9999"


# skip_proxy_file


class TestSkipProxyFile:
    """Tests for start_proxy() with skip_proxy_file=True."""

    def test_skip_proxy_file_does_not_create_config(
        self,
        tmp_path,
        orch_stubs,
        orch_registry,
        orch_health,
        orchestrator,
        monkeypatch,
    ) -> None:
        """When skip_proxy_file=True, create_proxy_file is not called."""
        monkeypatch.setattr(orchestrator, "_get_template_default_port", lambda _: 8085)
        monkeypatch.setattr(orchestrator, "_is_port_in_use", lambda _: False)
        orch_health(False)
        monkeypatch.setattr(orchestrator, "_new_proxy_id", lambda existing=None: "proxy_auto")
        monkeypatch.setattr(orchestrator, "now_iso", lambda: "2026-01-01T00:00:00+00:00")

        monkeypatch.setattr(
            orchestrator,
            "_spawn_proxy_process",
            lambda **_: (_Proc(pid=1234), tmp_path / "stderr.log"),
        )

        create_called = {"called": False}

        def _track_create(**kwargs):
            create_called["called"] = True

        monkeypatch.setattr(orchestrator, "create_proxy_file", _track_create)

        result = start_proxy(template="litellm-openai", skip_proxy_file=True)

        assert result.source == "spawn"
        assert not create_called["called"], "create_proxy_file should not be called with skip_proxy_file=True"

    @pytest.mark.parametrize("prior_status", ["stopped", "unhealthy"])
    def test_failed_restart_restores_existing_registry_entry(
        self,
        prior_status,
        tmp_path,
        orch_stubs,
        orch_registry,
        orch_health,
        orchestrator,
        monkeypatch,
    ) -> None:
        prior = ProxyEntry(
            proxy_id="existing-proxy",
            template="litellm-openai",
            base_url="http://localhost:8123",
            port=8123,
            pid=None,
            created_at="2026-08-01T00:00:00+00:00",
            last_seen_at="2026-08-02T00:00:00+00:00",
            status=prior_status,
        )
        orch_registry.write(ProxyRegistry(proxies={prior.proxy_id: prior}))
        orch_health(False)
        monkeypatch.setattr(orchestrator, "_is_port_in_use", lambda _port: False)
        monkeypatch.setattr(
            orchestrator,
            "_spawn_proxy_process",
            lambda **_kwargs: (_Proc(), tmp_path / "stderr.log"),
        )
        monkeypatch.setattr(orchestrator, "_terminate_process", lambda _proc: None)

        def _fail_health(**_kwargs):
            raise ProxyStartError("injected startup failure")

        monkeypatch.setattr(orchestrator, "_wait_until_healthy", _fail_health)

        with pytest.raises(ProxyStartError, match="injected startup failure"):
            start_proxy(
                template=prior.template,
                proxy_id=prior.proxy_id,
                port=prior.port,
                skip_proxy_file=True,
            )

        assert orch_registry.read().proxies[prior.proxy_id] == prior

    def test_failed_config_only_restart_retains_stopped_entry(
        self,
        tmp_path,
        orch_stubs,
        orch_registry,
        orch_health,
        orchestrator,
        monkeypatch,
    ) -> None:
        orch_health(False)
        monkeypatch.setattr(orchestrator, "_is_port_in_use", lambda _port: False)
        monkeypatch.setattr(orchestrator, "now_iso", lambda: "2026-08-12T00:00:00+00:00")
        monkeypatch.setattr(
            orchestrator,
            "_spawn_proxy_process",
            lambda **_kwargs: (_Proc(), tmp_path / "stderr.log"),
        )
        monkeypatch.setattr(orchestrator, "_terminate_process", lambda _proc: None)

        def _fail_health(**_kwargs):
            raise ProxyStartError("injected startup failure")

        monkeypatch.setattr(orchestrator, "_wait_until_healthy", _fail_health)

        with pytest.raises(ProxyStartError, match="injected startup failure"):
            start_proxy(
                template="litellm-openai",
                proxy_id="config-only",
                port=8124,
                skip_proxy_file=True,
            )

        assert orch_registry.read().proxies["config-only"] == ProxyEntry(
            proxy_id="config-only",
            template="litellm-openai",
            base_url="http://localhost:8124",
            port=8124,
            pid=None,
            created_at="2026-08-12T00:00:00+00:00",
            last_seen_at=None,
            status="stopped",
        )

    def test_failed_restart_restores_ownership_when_spawn_raises(
        self,
        orch_stubs,
        orch_registry,
        orch_health,
        orchestrator,
        monkeypatch,
    ) -> None:
        prior = ProxyEntry(
            proxy_id="existing-proxy",
            template="litellm-openai",
            base_url="http://localhost:8123",
            port=8123,
            pid=None,
            created_at="2026-08-01T00:00:00+00:00",
            last_seen_at=None,
            status="stopped",
        )
        orch_registry.write(ProxyRegistry(proxies={prior.proxy_id: prior}))
        orch_health(False)
        monkeypatch.setattr(orchestrator, "_is_port_in_use", lambda _port: False)

        def _fail_spawn(**_kwargs):
            raise ProxyStartError("injected spawn failure")

        monkeypatch.setattr(orchestrator, "_spawn_proxy_process", _fail_spawn)

        with pytest.raises(ProxyStartError, match="injected spawn failure"):
            start_proxy(
                template=prior.template,
                proxy_id=prior.proxy_id,
                port=prior.port,
                skip_proxy_file=True,
            )

        assert orch_registry.read().proxies[prior.proxy_id] == prior

    def test_failed_restart_does_not_clobber_concurrent_registry_replacement(
        self,
        tmp_path,
        orch_stubs,
        orch_registry,
        orch_health,
        orchestrator,
        monkeypatch,
    ) -> None:
        prior = ProxyEntry(
            proxy_id="existing-proxy",
            template="litellm-openai",
            base_url="http://localhost:8123",
            port=8123,
            pid=None,
            created_at="2026-08-01T00:00:00+00:00",
            last_seen_at=None,
            status="stopped",
        )
        concurrent = ProxyEntry(
            proxy_id=prior.proxy_id,
            template=prior.template,
            base_url=prior.base_url,
            port=prior.port,
            pid=9999,
            created_at="2026-08-12T00:01:00+00:00",
            last_seen_at="2026-08-12T00:01:01+00:00",
            status="healthy",
        )
        orch_registry.write(ProxyRegistry(proxies={prior.proxy_id: prior}))
        orch_health(False)
        monkeypatch.setattr(orchestrator, "_is_port_in_use", lambda _port: False)
        monkeypatch.setattr(
            orchestrator,
            "_spawn_proxy_process",
            lambda **_kwargs: (_Proc(), tmp_path / "stderr.log"),
        )
        monkeypatch.setattr(
            orchestrator,
            "_terminate_process",
            lambda _proc: orch_registry.write(ProxyRegistry(proxies={concurrent.proxy_id: concurrent})),
        )

        def _fail_health(**_kwargs):
            raise ProxyStartError("injected startup failure")

        monkeypatch.setattr(orchestrator, "_wait_until_healthy", _fail_health)

        with pytest.raises(ProxyStartError, match="injected startup failure"):
            start_proxy(
                template=prior.template,
                proxy_id=prior.proxy_id,
                port=prior.port,
                skip_proxy_file=True,
            )

        assert orch_registry.read().proxies[prior.proxy_id] == concurrent


# Dependency checking


def test_check_proxy_dependencies_raises_on_missing(monkeypatch: pytest.MonkeyPatch, orchestrator) -> None:
    """Verify that _check_proxy_dependencies raises helpful error when deps missing."""
    import builtins

    original_import = builtins.__import__

    def mock_import(name, *args, **kwargs):
        if name == "uvicorn":
            raise ImportError(f"No module named '{name}'")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", mock_import)

    with pytest.raises(ProxyStartError) as exc_info:
        orchestrator._check_proxy_dependencies()

    error_msg = str(exc_info.value)
    assert "uvicorn" in error_msg
    assert "proxy dependencies" in error_msg.lower() or "uv sync" in error_msg
    assert "--no-start" in error_msg


# Credential preflight


class TestTemplateCredentialPreflight:
    """Tests for template credential checks before proxy spawn."""

    def test_skips_connection_value_vars(self, monkeypatch: pytest.MonkeyPatch, orchestrator) -> None:
        """LITELLM_BASE_URL is a connection value, so --base-url/proxy config may satisfy it."""
        monkeypatch.setenv("LITELLM_API_KEY", "sk-litellm-test")
        monkeypatch.delenv("LITELLM_BASE_URL", raising=False)
        monkeypatch.setattr(
            "forge.core.auth.template_secrets._get_file_secrets",
            lambda: {},
        )
        monkeypatch.setattr(
            "forge.core.auth.template_secrets._auth_ignore_env",
            lambda: False,
        )

        orchestrator._ensure_template_credentials("litellm-anthropic")

    def test_start_with_upstream_base_url_does_not_require_litellm_base_url(
        self,
        tmp_path: Path,
        orch_registry,
        orch_health,
        monkeypatch: pytest.MonkeyPatch,
        orchestrator,
    ) -> None:
        """Remote LiteLLM --base-url satisfies the connection value without LITELLM_BASE_URL."""
        monkeypatch.setenv("LITELLM_API_KEY", "sk-litellm-test")
        monkeypatch.delenv("LITELLM_BASE_URL", raising=False)
        monkeypatch.setattr(
            "forge.core.auth.template_secrets._get_file_secrets",
            lambda: {},
        )
        monkeypatch.setattr(
            "forge.core.auth.template_secrets._auth_ignore_env",
            lambda: False,
        )
        monkeypatch.setattr(orchestrator, "_get_template_default_port", lambda _: 8092)
        monkeypatch.setattr(orchestrator, "_is_port_in_use", lambda _: False)
        monkeypatch.setattr(orchestrator, "_find_available_port", lambda **_: 8092)
        monkeypatch.setattr(orchestrator, "_new_proxy_id", lambda existing=None: "proxy_remote")
        monkeypatch.setattr(orchestrator, "_wait_until_healthy", lambda **_: None)
        monkeypatch.setattr(orchestrator, "now_iso", lambda: "2026-05-13T00:00:00+00:00")
        orch_health(False)
        monkeypatch.setattr(
            orchestrator,
            "_spawn_proxy_process",
            lambda **_: (_Proc(pid=9999), tmp_path / "stderr.log"),
        )

        result = start_proxy(
            template="litellm-anthropic",
            upstream_base_url="https://litellm.example.com",
        )

        assert result.source == "spawn"
        assert result.proxy.proxy_id == "proxy_remote"


# Backend config staleness


class TestBackendConfigStaleness:
    """Tests for backend config outdated detection."""

    def test_outdated_detected_when_digests_differ(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """is_backend_config_outdated returns True when configs differ."""
        from forge.backend.creation import is_backend_config_outdated

        forge_home = tmp_path / "forge"
        backend_dir = forge_home / "backends" / "litellm"
        backend_dir.mkdir(parents=True)
        (backend_dir / "config.yaml").write_text("old: config\n")

        defaults_dir = tmp_path / "defaults" / "backends"
        defaults_dir.mkdir(parents=True)
        (defaults_dir / "litellm.yaml").write_text("new: config with more models\n")

        monkeypatch.setattr("forge.backend.creation.get_forge_home", lambda: forge_home)
        monkeypatch.setattr("forge.backend.creation.get_defaults_dir", lambda: tmp_path / "defaults")

        assert is_backend_config_outdated("litellm") is True

    def test_not_outdated_when_digests_match(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """is_backend_config_outdated returns False when configs are identical."""
        from forge.backend.creation import is_backend_config_outdated

        content = "same: config\n"

        forge_home = tmp_path / "forge"
        backend_dir = forge_home / "backends" / "litellm"
        backend_dir.mkdir(parents=True)
        (backend_dir / "config.yaml").write_text(content)

        defaults_dir = tmp_path / "defaults" / "backends"
        defaults_dir.mkdir(parents=True)
        (defaults_dir / "litellm.yaml").write_text(content)

        monkeypatch.setattr("forge.backend.creation.get_forge_home", lambda: forge_home)
        monkeypatch.setattr("forge.backend.creation.get_defaults_dir", lambda: tmp_path / "defaults")

        assert is_backend_config_outdated("litellm") is False

    def test_not_outdated_when_no_installed_config(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """is_backend_config_outdated returns False when no config exists yet."""
        from forge.backend.creation import is_backend_config_outdated

        forge_home = tmp_path / "forge"
        monkeypatch.setattr("forge.backend.creation.get_forge_home", lambda: forge_home)

        assert is_backend_config_outdated("litellm") is False


# Atomic adoption under lock


class TestAdoptionUnderLock:
    """Tests for atomic adopt-under-lock behavior."""

    def test_adopt_under_lock_prevents_duplicate(
        self, orch_stubs, orch_registry, orch_health, orchestrator, monkeypatch
    ) -> None:
        """Second adopt attempt sees first's entry and skips."""
        monkeypatch.setattr(orchestrator, "_get_template_default_port", lambda _: 5555)
        monkeypatch.setattr(orchestrator, "now_iso", lambda: "2026-02-09T00:00:00+00:00")

        call_count = {"n": 0}

        def _id_gen(existing=None) -> str:
            call_count["n"] += 1
            return f"proxy_{call_count['n']}"

        monkeypatch.setattr(orchestrator, "_new_proxy_id", _id_gen)

        # First call: adopts
        result1 = start_proxy(template="litellm-openai")
        assert result1.source == "adopt"
        assert result1.proxy.proxy_id == "proxy_1"

        # Second call: should reuse (now registered), not create a duplicate
        result2 = start_proxy(template="litellm-openai")
        assert result2.source == "reuse"
        assert result2.proxy.proxy_id == "proxy_1"

        # Verify only one entry in registry
        registry = orch_registry.read()
        assert len(registry.proxies) == 1

    def test_adopt_health_check_fails_no_entry(
        self,
        tmp_path,
        orch_stubs,
        orch_registry,
        orch_health,
        orchestrator,
        monkeypatch,
    ) -> None:
        """When health check fails, no entry is created in the registry."""
        monkeypatch.setattr(orchestrator, "_get_template_default_port", lambda _: 5555)
        monkeypatch.setattr(orchestrator, "_is_port_in_use", lambda _: False)
        monkeypatch.setattr(orchestrator, "_find_available_port", lambda **_: 7777)
        orch_health(False)
        monkeypatch.setattr(
            orchestrator,
            "_new_proxy_id",
            lambda existing=None: "proxy_should_not_exist",
        )
        monkeypatch.setattr(orchestrator, "now_iso", lambda: "2026-02-09T00:00:00+00:00")

        monkeypatch.setattr(
            orchestrator,
            "_spawn_proxy_process",
            lambda **_: (_Proc(pid=9999), tmp_path / "stderr.log"),
        )

        result = start_proxy(template="litellm-openai")

        assert result.source == "spawn"

        registry = orch_registry.read()
        assert len(registry.proxies) == 1
        entry = list(registry.proxies.values())[0]
        assert entry.pid == 9999

    def test_adopt_already_registered_skips(
        self, orch_stubs, orch_registry, orch_health, orchestrator, monkeypatch
    ) -> None:
        """When a proxy for the template+URL is already registered, adopt is skipped."""
        registry_path = orch_registry.registry_path
        registry_path.parent.mkdir(parents=True, exist_ok=True)
        registry_path.write_text(
            '{"version": 1, "proxies": {"existing": '
            '{"proxy_id": "existing", "template": "litellm-openai", '
            '"base_url": "http://localhost:5555", "port": 5555, "pid": 111, '
            '"created_at": "2026-01-01T00:00:00+00:00", '
            '"last_seen_at": "2026-01-01T00:00:00+00:00", "status": "healthy"}}}\n'
        )

        monkeypatch.setattr(orchestrator, "_get_template_default_port", lambda _: 5555)
        monkeypatch.setattr(orchestrator, "now_iso", lambda: "2026-02-09T00:00:00+00:00")

        result = start_proxy(template="litellm-openai")

        assert result.source == "reuse"
        assert result.proxy.proxy_id == "existing"

        registry = orch_registry.read()
        assert len(registry.proxies) == 1


# smoke_test_proxy


class _MessagesSmokeClient:
    def get(self, url):
        return httpx.Response(200, json={"wire_shape": "openai_translated"})


class TestSmokeTestProxy:
    def test_success_returns_text(self, monkeypatch):
        from forge.proxy import proxy_orchestrator

        class _FakeResp:
            status_code = 200
            text = '{"content":[{"text":"Hi there!"}]}'

            def json(self):
                return {"content": [{"text": "Hi there!"}]}

        class _FakeClient(_MessagesSmokeClient):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def post(self, url, **kw):
                return _FakeResp()

        monkeypatch.setattr(proxy_orchestrator.httpx, "Client", lambda **kw: _FakeClient())

        ok, detail = proxy_orchestrator.smoke_test_proxy(base_url="http://localhost:9999")
        assert ok is True
        assert "Hi there!" in detail

    def test_anthropic_passthrough_uses_resolved_model(self, monkeypatch):
        from forge.proxy import proxy_orchestrator

        captured: dict = {}

        class _HealthResp:
            status_code = 200

            def json(self):
                return {
                    "wire_shape": "anthropic_passthrough",
                    "routing": {"default_tier": "sonnet"},
                    "runtime": {
                        "tier_mappings": {
                            "haiku": "claude-haiku-4-5",
                            "sonnet": "claude-sonnet-4-6",
                            "opus": "claude-opus-4-6",
                        }
                    },
                }

        class _MessagesResp:
            status_code = 200
            text = '{"content":[{"text":"Hi"}]}'

            def json(self):
                return {"content": [{"text": "Hi"}]}

        class _FakeClient(_MessagesSmokeClient):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def get(self, url, **kw):
                return _HealthResp()

            def post(self, url, **kw):
                captured.update(kw.get("json") or {})
                return _MessagesResp()

        monkeypatch.setattr(proxy_orchestrator.httpx, "Client", lambda **kw: _FakeClient())

        ok, detail = proxy_orchestrator.smoke_test_proxy(base_url="http://localhost:9999")

        assert ok is True
        assert detail == "Hi"
        assert captured["model"] == "claude-sonnet-4-6"

    def test_http_error_retries_then_fails(self, monkeypatch):
        from forge.proxy import proxy_orchestrator

        call_count = 0

        class _FakeResp:
            status_code = 500
            text = "Internal Server Error"

        class _FakeClient(_MessagesSmokeClient):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def post(self, url, **kw):
                nonlocal call_count
                call_count += 1
                return _FakeResp()

        monkeypatch.setattr(proxy_orchestrator.httpx, "Client", lambda **kw: _FakeClient())
        monkeypatch.setattr(proxy_orchestrator.time, "sleep", lambda _: None)

        ok, detail = proxy_orchestrator.smoke_test_proxy(base_url="http://localhost:9999")
        assert ok is False
        assert "500" in detail
        assert call_count == 2  # initial + 1 retry

    def test_retry_succeeds_on_second_attempt(self, monkeypatch):
        from forge.proxy import proxy_orchestrator

        attempt = 0

        class _FailResp:
            status_code = 500
            text = "fail"

        class _OkResp:
            status_code = 200
            text = '{"content":[{"text":"ok"}]}'

            def json(self):
                return {"content": [{"text": "ok"}]}

        class _FakeClient(_MessagesSmokeClient):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def post(self, url, **kw):
                nonlocal attempt
                attempt += 1
                return _FailResp() if attempt == 1 else _OkResp()

        monkeypatch.setattr(proxy_orchestrator.httpx, "Client", lambda **kw: _FakeClient())
        monkeypatch.setattr(proxy_orchestrator.time, "sleep", lambda _: None)

        ok, detail = proxy_orchestrator.smoke_test_proxy(base_url="http://localhost:9999")
        assert ok is True
        assert "ok" in detail

    def test_timeout_returns_error(self, monkeypatch):
        import httpx as _httpx

        from forge.proxy import proxy_orchestrator

        class _FakeClient(_MessagesSmokeClient):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def post(self, url, **kw):
                raise _httpx.ReadTimeout("timed out")

        monkeypatch.setattr(proxy_orchestrator.httpx, "Client", lambda **kw: _FakeClient())
        monkeypatch.setattr(proxy_orchestrator.time, "sleep", lambda _: None)

        ok, detail = proxy_orchestrator.smoke_test_proxy(base_url="http://localhost:9999", timeout_s=1.0)
        assert ok is False
        assert "timed out" in detail.lower()


# ensure_proxy: resolve-or-autostart-from-template

_ORCH = "forge.proxy.proxy_orchestrator"


class TestEnsureProxy:
    """ensure_proxy() resolves an existing proxy or auto-starts one from a template."""

    def test_returns_resolved_bare_proxy_id_without_start(self) -> None:
        """A proxy_id that is not a template is returned as-is (presence, not liveness)."""
        from forge.proxy.proxy_orchestrator import ensure_proxy

        entry = MagicMock(proxy_id="p1")
        store = MagicMock()
        store.read.return_value = MagicMock(proxies={"p1": entry})
        with (
            patch(f"{_ORCH}.ProxyRegistryStore", return_value=store),
            patch(f"{_ORCH}.resolve_proxy", return_value=entry),
            patch(f"{_ORCH}.template_exists", return_value=False),
            patch(f"{_ORCH}.start_proxy") as start,
        ):
            result, started = ensure_proxy("p1")

        assert result is entry
        assert started is False
        start.assert_not_called()

    def test_autostarts_when_template_exists(self) -> None:
        from forge.proxy.proxies import ProxyNotFoundError
        from forge.proxy.proxy_orchestrator import ensure_proxy

        started_entry = MagicMock(proxy_id="openrouter-deepseek")
        with (
            patch(f"{_ORCH}.ProxyRegistryStore"),
            patch(
                f"{_ORCH}.resolve_proxy",
                side_effect=ProxyNotFoundError("openrouter-deepseek"),
            ),
            patch(f"{_ORCH}.template_exists", return_value=True),
            patch(
                f"{_ORCH}.start_proxy",
                return_value=MagicMock(proxy=started_entry, source="spawn"),
            ) as start,
        ):
            result, started = ensure_proxy("openrouter-deepseek")

        assert result is started_entry
        assert started is True
        assert start.call_args.kwargs["template"] == "openrouter-deepseek"

    def test_no_template_reraises_not_found(self) -> None:
        from forge.proxy.proxies import ProxyNotFoundError
        from forge.proxy.proxy_orchestrator import ensure_proxy

        with (
            patch(f"{_ORCH}.ProxyRegistryStore"),
            patch(f"{_ORCH}.resolve_proxy", side_effect=ProxyNotFoundError("nope")),
            patch(f"{_ORCH}.template_exists", return_value=False),
            patch(f"{_ORCH}.start_proxy") as start,
        ):
            with pytest.raises(ProxyNotFoundError):
                ensure_proxy("nope")

        start.assert_not_called()

    def test_ambiguous_reraised_without_start_or_template_check(self) -> None:
        from forge.proxy.proxies import AmbiguousProxyError
        from forge.proxy.proxy_orchestrator import ensure_proxy

        with (
            patch(f"{_ORCH}.ProxyRegistryStore"),
            patch(
                f"{_ORCH}.resolve_proxy",
                side_effect=AmbiguousProxyError("tmpl", ["a", "b"]),
            ),
            patch(f"{_ORCH}.template_exists") as tmpl,
            patch(f"{_ORCH}.start_proxy") as start,
        ):
            with pytest.raises(AmbiguousProxyError):
                ensure_proxy("tmpl")

        # Ambiguity is "too many", not "too few" -- never falls through to a template start.
        tmpl.assert_not_called()
        start.assert_not_called()

    def test_autostarts_when_only_inactive_proxies_exist(self) -> None:
        """A template whose proxies are all stopped still auto-starts (not an error)."""
        from forge.proxy.proxies import ProxyNotFoundError
        from forge.proxy.proxy_orchestrator import ensure_proxy

        started_entry = MagicMock(proxy_id="proxy_2")
        with (
            patch(f"{_ORCH}.ProxyRegistryStore"),
            patch(
                f"{_ORCH}.resolve_proxy",
                side_effect=ProxyNotFoundError("litellm-openai", inactive_ids=["proxy_1"]),
            ),
            patch(f"{_ORCH}.template_exists", return_value=True),
            patch(
                f"{_ORCH}.start_proxy",
                return_value=MagicMock(proxy=started_entry, source="spawn"),
            ) as start,
        ):
            result, started = ensure_proxy("litellm-openai")

        assert started is True
        assert result is started_entry
        assert start.call_args.kwargs["template"] == "litellm-openai"

    def test_template_match_delegates_to_start_proxy_reuse(self) -> None:
        """A template match goes through start_proxy(), which decides whether reuse is safe."""
        from forge.proxy.proxy_orchestrator import ensure_proxy

        live = MagicMock(proxy_id="proxy_1", pid=4242)
        with (
            patch(f"{_ORCH}.ProxyRegistryStore"),
            patch(f"{_ORCH}.resolve_proxy", return_value=live),
            patch(f"{_ORCH}.template_exists", return_value=True),
            patch(
                f"{_ORCH}.start_proxy",
                return_value=MagicMock(proxy=live, source="reuse"),
            ) as start,
        ):
            result, started = ensure_proxy("litellm-openai")

        assert result is live
        assert started is False
        start.assert_called_once()
        assert start.call_args.kwargs["template"] == "litellm-openai"

    def test_pidless_template_match_delegates_to_start_proxy(self) -> None:
        """Pid-less template entries are healthchecked by start_proxy(), not trusted blindly."""
        from forge.proxy.proxy_orchestrator import ensure_proxy

        pidless = MagicMock(proxy_id="proxy_1", pid=None)
        fresh = MagicMock(proxy_id="proxy_2")
        with (
            patch(f"{_ORCH}.ProxyRegistryStore"),
            patch(f"{_ORCH}.resolve_proxy", return_value=pidless),
            patch(f"{_ORCH}.template_exists", return_value=True),
            patch(
                f"{_ORCH}.start_proxy",
                return_value=MagicMock(proxy=fresh, source="spawn"),
            ) as start,
        ):
            result, started = ensure_proxy("litellm-openai")

        assert result is fresh
        assert started is True
        start.assert_called_once()
        assert start.call_args.kwargs["template"] == "litellm-openai"

    def test_restarts_stale_healthy_template_proxy(self) -> None:
        """A template whose resolved entry has a dead pid is respawned, not returned.

        resolve_proxy succeeds (trusts persisted status), but ensure_proxy still delegates
        template names to start_proxy for a fresh healthcheck/reuse decision.
        """
        from forge.proxy.proxy_orchestrator import ensure_proxy

        stale = MagicMock(proxy_id="proxy_1", pid=999999)
        fresh = MagicMock(proxy_id="proxy_2")
        with (
            patch(f"{_ORCH}.ProxyRegistryStore"),
            patch(f"{_ORCH}.resolve_proxy", return_value=stale),
            patch(f"{_ORCH}.template_exists", return_value=True),
            patch(
                f"{_ORCH}.start_proxy",
                return_value=MagicMock(proxy=fresh, source="spawn"),
            ) as start,
        ):
            result, started = ensure_proxy("litellm-openai")

        start.assert_called_once()
        assert start.call_args.kwargs["template"] == "litellm-openai"
        assert result is fresh
        assert started is True


# read_responses_launch (`forge codex start --proxy` gate)


def _capable_root_body(**overrides):
    """A GET / body that passes both the identity and Responses-capability checks."""
    body = {
        "is_proxy": True,
        "proxy": {"proxy_id": "proxy_abc"},
        "template": "codex-responses-local",
        "wire_shape": "openai_responses_passthrough",
        "capabilities": {"responses_ingress": True},
        "routing": {"default_tier": "sonnet"},
        "tiers": {"sonnet": {"model": "gpt-5.5"}},
    }
    body.update(overrides)
    return body


class _FakeRootClient:
    """Context-manager httpx.Client stand-in returning one canned GET / response."""

    def __init__(self, *, resp=None, get_exc=None):
        self._resp = resp
        self._get_exc = get_exc

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False

    def get(self, _url):
        if self._get_exc is not None:
            raise self._get_exc
        return self._resp


def _patch_root(*, status=200, body=None, json_exc=None, get_exc=None):
    resp = MagicMock()
    resp.status_code = status
    if json_exc is not None:
        resp.json.side_effect = json_exc
    else:
        resp.json.return_value = body
    return patch(
        f"{_ORCH}.httpx.Client",
        return_value=_FakeRootClient(resp=resp, get_exc=get_exc),
    )


class TestReadResponsesLaunch:
    def test_local_returns_model_and_empty_policy(self) -> None:
        with _patch_root(body=_capable_root_body()):
            model, policy = read_responses_launch("http://127.0.0.1:8084")
        assert model == "gpt-5.5"
        assert policy == {}

    def test_trailing_slash_base_url_is_fine(self) -> None:
        with _patch_root(body=_capable_root_body()):
            model, policy = read_responses_launch("http://127.0.0.1:8084/")
        assert (model, policy) == ("gpt-5.5", {})

    def test_responses_ingress_false_rejects(self) -> None:
        with _patch_root(body=_capable_root_body(capabilities={"responses_ingress": False})):
            with pytest.raises(ProxyNotResponsesCapableError):
                read_responses_launch("http://x")

    def test_capabilities_absent_rejects_fail_closed(self) -> None:
        body = _capable_root_body()
        del body["capabilities"]
        with _patch_root(body=body):
            with pytest.raises(ProxyNotResponsesCapableError):
                read_responses_launch("http://x")

    def test_local_translated_profile_with_ingress_true_still_rejects(self) -> None:
        with _patch_root(body=_capable_root_body(wire_shape="openai_translated")):
            with pytest.raises(ProxyNotResponsesCapableError) as ei:
                read_responses_launch("http://x")
        assert ei.value.wire_shape == "openai_translated"

    def test_missing_wire_shape_rejects_as_unknown(self) -> None:
        body = _capable_root_body()
        del body["wire_shape"]
        with _patch_root(body=body):
            with pytest.raises(ProxyNotResponsesCapableError) as ei:
                read_responses_launch("http://x")
        assert ei.value.wire_shape == "unknown"

    def test_default_tier_none_returns_none_model(self) -> None:
        with _patch_root(body=_capable_root_body(routing={"default_tier": None})):
            model, policy = read_responses_launch("http://x")
        assert model is None
        assert policy == {}

    def test_malformed_tiers_returns_none_model(self) -> None:
        with _patch_root(body=_capable_root_body(tiers="not-a-dict")):
            model, _ = read_responses_launch("http://x")
        assert model is None

    def test_default_tier_absent_from_tiers_returns_none(self) -> None:
        with _patch_root(body=_capable_root_body(routing={"default_tier": "opus"})):
            model, _ = read_responses_launch("http://x")
        assert model is None  # 'opus' is not a key in tiers

    def test_non_200_raises_unreachable(self) -> None:
        with _patch_root(status=503, body={}):
            with pytest.raises(ProxyUnreachableError):
                read_responses_launch("http://x")

    def test_connect_error_raises_unreachable(self) -> None:
        with _patch_root(get_exc=httpx.ConnectError("boom")):
            with pytest.raises(ProxyUnreachableError):
                read_responses_launch("http://x")

    def test_non_json_body_raises_unreachable(self) -> None:
        with _patch_root(json_exc=ValueError("not json")):
            with pytest.raises(ProxyUnreachableError):
                read_responses_launch("http://x")

    def test_non_dict_body_raises_unreachable(self) -> None:
        with _patch_root(body=["not", "a", "dict"]):
            with pytest.raises(ProxyUnreachableError):
                read_responses_launch("http://x")


class TestProxyIdentityVerification:
    """Guards the wrong-proxy race: a stale exact-proxy_id entry whose port is now held by
    a *different* capable Forge proxy must be rejected, not silently routed."""

    def test_matching_identity_passes(self) -> None:
        with _patch_root(body=_capable_root_body()):
            model, policy = read_responses_launch(
                "http://x",
                expected_proxy_id="proxy_abc",
                expected_template="codex-responses-local",
            )
        assert (model, policy) == ("gpt-5.5", {})

    def test_proxy_id_mismatch_rejects(self) -> None:
        # The stale entry's port now serves a different (also capable) proxy.
        with _patch_root(body=_capable_root_body(proxy={"proxy_id": "proxy_other"})):
            with pytest.raises(ProxyIdentityMismatchError) as ei:
                read_responses_launch("http://x", expected_proxy_id="proxy_abc")
        assert ei.value.expected_proxy_id == "proxy_abc"
        assert ei.value.actual_proxy_id == "proxy_other"

    def test_template_mismatch_rejects(self) -> None:
        with _patch_root(body=_capable_root_body(template="openrouter-qwen")):
            with pytest.raises(ProxyIdentityMismatchError):
                read_responses_launch("http://x", expected_template="codex-responses-local")

    def test_is_proxy_false_rejects(self) -> None:
        with _patch_root(body=_capable_root_body(is_proxy=False)):
            with pytest.raises(ProxyIdentityMismatchError):
                read_responses_launch("http://x", expected_proxy_id="proxy_abc")

    def test_missing_proxy_block_with_expected_id_rejects(self) -> None:
        with _patch_root(body=_capable_root_body(proxy=None)):
            with pytest.raises(ProxyIdentityMismatchError) as ei:
                read_responses_launch("http://x", expected_proxy_id="proxy_abc")
        assert ei.value.actual_proxy_id is None

    def test_identity_checked_before_capability(self) -> None:
        # Wrong proxy AND not capable -> identity error wins (we don't judge the wrong
        # proxy's capability and emit a misleading "not Responses-capable" verdict).
        body = _capable_root_body(
            proxy={"proxy_id": "proxy_other"},
            wire_shape="openai_translated",
            capabilities={"responses_ingress": False},
        )
        with _patch_root(body=body):
            with pytest.raises(ProxyIdentityMismatchError):
                read_responses_launch("http://x", expected_proxy_id="proxy_abc")

    def test_no_expected_skips_identity(self) -> None:
        # Capability-only callers (no expected_*) don't trigger identity checks, even on a
        # body that wouldn't pass identity -- backward-compatible with the original signature.
        with _patch_root(body=_capable_root_body(is_proxy=False, proxy=None)):
            _model, policy = read_responses_launch("http://x")
        assert policy == {}


@pytest.fixture
def openrouter_responses_policy():
    return {
        "on_unreported_cost": "reject",
        "cost_scope": "openrouter_credit",
        "required_zdr": True,
        "zdr_fallbacks": {},
        "requested_default_model": "google/gemini-4-neon",
    }


def test_translated_openrouter_launch_returns_model_and_live_policy(openrouter_responses_policy):
    body = _capable_root_body(
        wire_shape="openai_translated",
        provider="openrouter",
        runtime={"backend_id": "openrouter", "responses_policy": openrouter_responses_policy},
        template="openrouter-gemini",
        tiers={"sonnet": {"model": "google/gemini-4-neon"}},
    )
    with _patch_root(body=body):
        assert read_responses_launch(
            "http://x", expected_proxy_id="proxy_abc", expected_template="openrouter-gemini"
        ) == ("google/gemini-4-neon", openrouter_responses_policy)


@pytest.mark.parametrize("profile", ["openai_translated", "openai_responses_passthrough"])
@pytest.mark.parametrize("selector", [None, "messages", "responses"])
def test_openrouter_smoke_selects_one_endpoint_and_wire_model(
    monkeypatch, profile, selector, openrouter_responses_policy
):
    from forge.proxy import proxy_orchestrator as orch

    selected = selector or ("responses" if profile == "openai_responses_passthrough" else "messages")
    calls = []

    def handle(request):
        if request.method == "GET":
            return httpx.Response(
                200,
                json=_capable_root_body(
                    wire_shape=profile,
                    provider="openrouter",
                    runtime={"responses_policy": openrouter_responses_policy},
                ),
            )
        import json

        calls.append((request.url.path, json.loads(request.content)["model"]))
        return httpx.Response(
            200,
            json={"output_text": "hi", "content": [{"text": "hi"}]},
            headers={"X-Request-Cost": "0.010000"},
        )

    client = httpx.Client
    monkeypatch.setattr(
        orch.httpx,
        "Client",
        lambda **kw: client(transport=httpx.MockTransport(handle), **kw),
    )
    result = orch.probe_proxy_endpoint(base_url="http://localhost", endpoint=selector)
    assert result == orch.SmokeTestResult(True, "hi", selected)
    assert calls == [
        (
            f"/v1/{selected}",
            "sonnet" if selected == "messages" else "google/gemini-4-neon",
        )
    ]


@pytest.mark.parametrize("shape", ["openai_translated", "openai_responses_passthrough"])
def test_direct_launch_requires_live_policy_even_with_capability(shape):
    body = _capable_root_body(
        wire_shape=shape,
        provider="openrouter",
        runtime={"responses_policy": {"required_zdr": True}},
    )
    with (
        _patch_root(body=body),
        pytest.raises(
            ProxyNotResponsesCapableError,
            match="incomplete OpenRouter Responses policy",
        ),
    ):
        read_responses_launch("http://x")


@pytest.mark.parametrize(
    "maps,valid",
    [
        ({"requested_tier_mappings": {"opus": "anthropic/claude-opus-5.5"}}, True),
        ({"requested_model_alternatives": {"opus": {"fable": "anthropic/claude-fable-5.2"}}}, True),
        ({"requested_tier_mappings": ["anthropic/claude-opus-5.5"]}, False),
        ({"requested_model_alternatives": {"opus": "anthropic/claude-fable-5.2"}}, False),
        ({"requested_model_alternatives": {"opus": {"fable": None}}}, False),
    ],
)
def test_requested_model_maps_are_optional_but_must_be_well_formed(openrouter_responses_policy, maps, valid):
    policy = {**openrouter_responses_policy, **maps}
    body = _capable_root_body(
        wire_shape="openai_translated", provider="openrouter", runtime={"responses_policy": policy}
    )
    with _patch_root(body=body):
        if valid:
            assert read_responses_launch("http://x")[1] == policy
        else:
            with pytest.raises(ProxyNotResponsesCapableError, match="incomplete OpenRouter Responses policy"):
                read_responses_launch("http://x")


def test_unsupported_responses_smoke_ends_before_generation(monkeypatch):
    from forge.proxy import proxy_orchestrator as orch

    body = _capable_root_body(wire_shape="openai_translated", capabilities={"responses_ingress": False})
    with _patch_root(body=body):
        result = orch.probe_proxy_endpoint(base_url="http://local", endpoint="responses")
    assert not result.passed and result.endpoint == "responses"
