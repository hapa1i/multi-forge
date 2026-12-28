"""Docker-based E2E tests for workflow runner CLIs (forge workflow).

Covers real component wiring:
- forge workflow panel -> review engine -> claude subprocess + env
- forge workflow debate -> adversarial runner -> stance injection into stdin
- forge workflow panel --code -> multi-model code review with target injection
- forge workflow debate --code -> adversarial code evaluation with target injection
"""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest

from forge.core.models.catalog import get_compact_name, get_default_model
from tests.fixtures.docker import ContainerLike

OPENAI_DEFAULT = get_compact_name(get_default_model("openai", "opus"))

pytestmark = [pytest.mark.integration, pytest.mark.docker_in]


def _write_proxy_registry(
    workspace: ContainerLike, request: pytest.FixtureRequest, *, proxy_id: str, base_url: str, port: int
) -> None:
    workspace.mkdir("$HOME/.forge/proxies", parents=True)
    workspace.write_json(
        "$HOME/.forge/proxies/index.json",
        {
            "version": 1,
            "proxies": {
                proxy_id: {
                    "proxy_id": proxy_id,
                    "template": proxy_id,
                    "base_url": base_url,
                    "port": port,
                    "pid": None,
                    "status": "healthy",
                }
            },
        },
    )
    _start_proxy_health_stub(workspace, request, proxy_id=proxy_id, port=port)


def _start_proxy_health_stub(
    workspace: ContainerLike, request: pytest.FixtureRequest, *, proxy_id: str, port: int
) -> None:
    """Start a minimal HTTP stub that responds to proxy health checks.

    check_proxy_reachable() does an HTTP GET to the proxy base_url to verify
    it's actually running. This stub satisfies that check in tests where no
    real proxy is needed.
    """
    workspace.write_file(
        "/tmp/health_stub.py",
        f"""import http.server, json
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({{"is_proxy": True, "template": "{proxy_id}", "proxy": {{"proxy_id": "{proxy_id}"}}}}).encode())
    def log_message(self, *a):
        pass
http.server.HTTPServer(("127.0.0.1", {port}), H).serve_forever()
""",
    )
    started = workspace.exec("nohup python3 /tmp/health_stub.py > /dev/null 2>&1 & echo $!")
    assert started.returncode == 0, started.stderr
    pid = int(started.stdout.strip())
    # A different model family can use this same port in the next test.
    request.addfinalizer(lambda: workspace.exec(f"kill {pid} 2>/dev/null || true"))
    result = workspace.exec(
        f"sleep 0.5 && kill -0 {pid} && curl -sf http://127.0.0.1:{port}/ > /dev/null",
        timeout=10,
    )
    assert result.returncode == 0, f"Health stub not responding on port {port}: {result.stderr}"


def _assert_invocation_count(workspace: ContainerLike, expected: int) -> None:
    """Verify exact number of claude subprocess invocations before reading captures."""
    log = workspace.read_file("/tmp/claude_invocations.log").strip()
    actual = len([line for line in log.splitlines() if line])
    assert actual == expected, f"Expected {expected} claude invocation(s), got {actual}:\n{log}"


def _read_capture_files(workspace: ContainerLike, glob_expr: str) -> list[str]:
    """Read all captured Claude files matching a glob expression."""
    result = workspace.exec(f"ls -1 {glob_expr} 2>/dev/null | sort")
    paths = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    assert paths, f"No files matched: {glob_expr}"
    return [workspace.read_file(path) for path in paths]


class TestRunMultiReviewE2E:
    @pytest.mark.parametrize(
        "models",
        [
            {
                "kimi-k3.1-pro": "moonshotai/kimi-k3.1-pro",
                "minimax-m3.1-flash": "minimax/minimax-m3.1-flash",
                "deepseek-v4.1-flash-1017": "deepseek/deepseek-v4.1-flash-1017",
            },
            {
                "gpt-6.2-astra": "openai/gpt-6.2-astra",
                "gpt-6.2-sol": "openai/gpt-6.2-sol",
                "gpt-6.2-astra-pro": "openai/gpt-6.2-astra-pro",
                "gpt-6.2-sol-pro": "openai/gpt-6.2-sol-pro",
            },
            {
                "deepseek-v4.1-flash-1214": "deepseek/deepseek-v4.1-flash-1214",
                "qwen4-35b-a3b": "qwen/qwen4-35b-a3b",
                "minimax-m4": "minimax/minimax-m4",
                "gpt-6.3-astra": "openai/gpt-6.3-astra",
                "gemini-helium": "google/gemini-helium",
            },
        ],
        ids=["october-models", "gpt-6.2", "december-models"],
    )
    def test_workers_keep_exact_models_on_a_shared_proxy(
        self, mock_claude_workspace: ContainerLike, request: pytest.FixtureRequest, models: dict[str, str]
    ) -> None:
        _write_proxy_registry(
            mock_claude_workspace,
            request,
            proxy_id="openrouter-kimi",
            base_url="http://127.0.0.1:4001",
            port=4001,
        )
        result = mock_claude_workspace.exec(
            f"cd /workspace && PYTHON_DOTENV_DISABLED=1 forge workflow panel --models {','.join(models)} "
            "--proxy openrouter-kimi --context blind -p 'ping' --timeout 5 --json",
            timeout=30,
        )

        assert result.returncode == 0, result.stderr
        data = json.loads(result.stdout)
        assert set(data["results"]) == set(models)
        assert data["successful"] == len(models)
        _assert_invocation_count(mock_claude_workspace, len(models))
        invocations = mock_claude_workspace.read_file("/tmp/claude_invocations.log")
        for slug in models.values():
            assert f"--model {slug}" in invocations
        for env_text in _read_capture_files(mock_claude_workspace, "/tmp/claude_env_*.log"):
            assert "ANTHROPIC_BASE_URL=http://127.0.0.1:4001" in env_text

    def test_sets_anthropic_base_url_from_registry(
        self,
        mock_claude_workspace: ContainerLike,
        claude_capture_file: Callable[[str], str],
        request: pytest.FixtureRequest,
    ) -> None:
        _write_proxy_registry(
            mock_claude_workspace,
            request,
            proxy_id="openrouter-openai",
            base_url="http://127.0.0.1:4001",
            port=4001,
        )

        result = mock_claude_workspace.exec(
            f"cd /workspace && PYTHON_DOTENV_DISABLED=1 forge workflow panel "
            f"--models {OPENAI_DEFAULT} -p 'ping' --timeout 5 --json",
            timeout=30,
        )
        assert result.returncode == 0, result.stderr

        _assert_invocation_count(mock_claude_workspace, 1)

        invocations = mock_claude_workspace.read_file("/tmp/claude_invocations.log")
        assert "claude -p" in invocations

        env_text = claude_capture_file("/tmp/claude_env_*.log")
        assert "ANTHROPIC_BASE_URL=http://127.0.0.1:4001" in env_text
        assert "FORGE_DEPTH=1" in env_text

    def test_context_resume_adds_resume_flag(
        self, mock_claude_workspace: ContainerLike, request: pytest.FixtureRequest
    ) -> None:
        _write_proxy_registry(
            mock_claude_workspace,
            request,
            proxy_id="openrouter-openai",
            base_url="http://127.0.0.1:4001",
            port=4001,
        )

        result = mock_claude_workspace.exec(
            f"cd /workspace && PYTHON_DOTENV_DISABLED=1 forge workflow panel "
            f"--models {OPENAI_DEFAULT} --context resume:abc-123 -p 'ping' --timeout 5",
            timeout=30,
        )
        assert result.returncode == 0, result.stderr

        invocations = mock_claude_workspace.read_file("/tmp/claude_invocations.log")
        assert "--resume abc-123" in invocations

    def test_direct_anthropic_unsets_stale_base_url(
        self,
        mock_claude_workspace: ContainerLike,
        claude_capture_file: Callable[[str], str],
    ) -> None:
        result = mock_claude_workspace.exec(
            "cd /workspace && ANTHROPIC_BASE_URL=http://stale forge workflow panel --models claude-opus -p 'ping' --timeout 5",
            timeout=30,
        )
        assert result.returncode == 0, result.stderr

        _assert_invocation_count(mock_claude_workspace, 1)

        env_text = claude_capture_file("/tmp/claude_env_*.log")
        # ANTHROPIC_BASE_URL should not appear at all for direct Anthropic models
        env_lines = env_text.splitlines()
        base_url_lines = [line for line in env_lines if line.startswith("ANTHROPIC_BASE_URL=")]
        assert not base_url_lines, f"ANTHROPIC_BASE_URL should be absent for direct Anthropic, got: {base_url_lines}"

    def test_direct_anthropic_uses_bare_with_api_key(self, mock_claude_workspace: ContainerLike) -> None:
        result = mock_claude_workspace.exec(
            "cd /workspace && ANTHROPIC_API_KEY=test-key forge workflow panel --models claude-opus -p 'ping' --timeout 5",
            timeout=30,
        )
        assert result.returncode == 0, result.stderr

        invocations = mock_claude_workspace.read_file("/tmp/claude_invocations.log")
        assert "claude -p --bare" in invocations

    def test_direct_claude_version_workers_pin_env_without_proxy_leak(
        self,
        mock_claude_workspace: ContainerLike,
    ) -> None:
        result = mock_claude_workspace.exec(
            "cd /workspace && FORGE_SUBPROCESS_PROXY=openrouter ANTHROPIC_BASE_URL=http://stale "
            "forge workflow panel --models claude-opus-4.6,claude-opus-4.8 -p 'ping' --timeout 5 --json",
            timeout=30,
        )
        assert result.returncode == 0, result.stderr

        data = json.loads(result.stdout)
        assert set(data["results"]) == {"claude-opus-4.6", "claude-opus-4.8"}
        assert data["successful"] == 2

        _assert_invocation_count(mock_claude_workspace, 2)

        invocations = mock_claude_workspace.read_file("/tmp/claude_invocations.log")
        assert "--model" not in invocations

        env_texts = _read_capture_files(mock_claude_workspace, "/tmp/claude_env_*.log")
        assert len(env_texts) == 2
        assert sum("ANTHROPIC_DEFAULT_OPUS_MODEL=claude-opus-4-6" in text for text in env_texts) == 1
        assert sum("ANTHROPIC_DEFAULT_OPUS_MODEL=claude-opus-4-8" in text for text in env_texts) == 1
        for env_text in env_texts:
            assert "ANTHROPIC_MODEL=opus" in env_text
            assert "ANTHROPIC_BASE_URL=" not in env_text
            assert "FORGE_SUBPROCESS_PROXY=" not in env_text

        stdin_texts = _read_capture_files(mock_claude_workspace, "/tmp/claude_stdin_*.log")
        assert len(stdin_texts) == 2
        hinted = [text for text in stdin_texts if "Claude Opus 4.8 bounded-review worker" in text]
        assert len(hinted) == 1
        assert "file:line" in hinted[0]
        plain = [text for text in stdin_texts if "Claude Opus 4.8 bounded-review worker" not in text]
        assert len(plain) == 1
        assert all("ping" in text for text in stdin_texts)

    @pytest.mark.parametrize(
        "workers",
        ["claude-opus-5.6,claude-sonnet-5.6,claude-haiku-5.5", "claude-opus-5-6,claude-sonnet-5-6,claude-haiku-5-5"],
    )
    def test_december_claude_workers_pin_each_native_tier(
        self, mock_claude_workspace: ContainerLike, workers: str
    ) -> None:
        result = mock_claude_workspace.exec(
            f"cd /workspace && forge workflow panel --models {workers} -p 'ping' --timeout 5 --json",
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["successful"] == 3
        envs = _read_capture_files(mock_claude_workspace, "/tmp/claude_env_*.log")
        assert len(envs) == 3
        for tier, version in (("haiku", "5-5"), ("sonnet", "5-6"), ("opus", "5-6")):
            pin = f"ANTHROPIC_DEFAULT_{tier.upper()}_MODEL=claude-{tier}-{version}"
            assert any(pin in env and f"ANTHROPIC_MODEL={tier}" in env for env in envs)

    def test_check_mode_fails_on_nonzero_exit(self, mock_claude_workspace: ContainerLike) -> None:
        result = mock_claude_workspace.exec(
            "cd /workspace && FORGE_MOCK_CLAUDE_EXIT_CODE=1 forge workflow panel --models claude-opus -p 'ping' --timeout 5 --check",
            timeout=30,
        )
        assert result.returncode == 1

        data = json.loads(result.stdout)
        assert data["passed"] is False


class TestRunDebateE2E:
    def test_debate_positional_proposal(
        self,
        mock_claude_workspace: ContainerLike,
        claude_capture_file: Callable[[str], str],
    ) -> None:
        result = mock_claude_workspace.exec(
            "cd /workspace && forge workflow debate 'Should we use event sourcing?' --models claude-opus --timeout 5 --json",
            timeout=30,
        )
        assert result.returncode == 0, result.stderr

        _assert_invocation_count(mock_claude_workspace, 1)

        stdin_text = claude_capture_file("/tmp/claude_stdin_*.log")
        # Marker must be replaced (not left as literal placeholder)
        assert "{stance_prompt}" not in stdin_text
        # Ethical guardrail from adversarial.py is appended to every stance
        assert "structured evaluation exercise" in stdin_text
        # Proposal text injected
        assert "event sourcing" in stdin_text

    def test_check_mode_fails_closed_without_verdict(self, mock_claude_workspace: ContainerLike) -> None:
        result = mock_claude_workspace.exec(
            "cd /workspace && forge workflow debate 'Test proposal' --models claude-opus --timeout 5 --check",
            timeout=30,
        )
        assert result.returncode == 1

        data = json.loads(result.stdout)
        assert data["passed"] is False


class TestRunDebateCodeE2E:
    def test_code_mode_injects_target(
        self,
        mock_claude_workspace: ContainerLike,
        claude_capture_file: Callable[[str], str],
    ) -> None:
        result = mock_claude_workspace.exec(
            "cd /workspace && forge workflow debate src/ --code --models claude-opus --timeout 5 --json",
            timeout=30,
        )
        assert result.returncode == 0, result.stderr

        _assert_invocation_count(mock_claude_workspace, 1)

        stdin_text = claude_capture_file("/tmp/claude_stdin_*.log")
        # Stance marker must be replaced (not left as literal placeholder)
        assert "{stance_prompt}" not in stdin_text
        # Ethical guardrail from adversarial.py is appended to every stance
        assert "structured evaluation exercise" in stdin_text
        # Target path injected into code evaluation template
        assert "src/" in stdin_text
        # Code-specific content present
        assert "Code Under Evaluation" in stdin_text

    def test_code_mode_check_fails_closed(self, mock_claude_workspace: ContainerLike) -> None:
        result = mock_claude_workspace.exec(
            "cd /workspace && forge workflow debate src/ --code --models claude-opus --timeout 5 --check",
            timeout=30,
        )
        assert result.returncode == 1

        data = json.loads(result.stdout)
        assert data["passed"] is False


class TestRunPanelCodeE2E:
    def test_positional_target_invokes_worker(
        self,
        mock_claude_workspace: ContainerLike,
        claude_capture_file: Callable[[str], str],
        request: pytest.FixtureRequest,
    ) -> None:
        _write_proxy_registry(
            mock_claude_workspace,
            request,
            proxy_id="openrouter-openai",
            base_url="http://127.0.0.1:4001",
            port=4001,
        )

        result = mock_claude_workspace.exec(
            f"cd /workspace && PYTHON_DOTENV_DISABLED=1 forge workflow panel "
            f"src/ --code --models {OPENAI_DEFAULT} --timeout 5 --json",
            timeout=30,
        )
        assert result.returncode == 0, result.stderr

        _assert_invocation_count(mock_claude_workspace, 1)

        stdin_text = claude_capture_file("/tmp/claude_stdin_*.log")
        assert "## Review Target" in stdin_text
        assert "src/" in stdin_text

        env_text = claude_capture_file("/tmp/claude_env_*.log")
        assert "ANTHROPIC_BASE_URL=http://127.0.0.1:4001" in env_text

    def test_prompt_flag_still_works(self, mock_claude_workspace: ContainerLike) -> None:
        result = mock_claude_workspace.exec(
            "cd /workspace && forge workflow panel -p 'review src/' --models claude-opus --timeout 5 --json",
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
