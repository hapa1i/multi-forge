"""Non-inference admission for host reviewer runtimes."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from time import monotonic

from packaging.version import InvalidVersion, Version

from forge.core.models.model_reference import normalize_model_reference
from forge.core.paths import get_forge_home
from forge.core.reactive.watchdog import run_guarded
from forge.core.runtime.codex_preflight import CodexPreflight
from forge.core.runtime.registry import get_runtime
from forge.core.state import atomic_write_json
from forge.session.models import LaneRecord, SessionState, SupervisorConfig

READ_ONLY_FLAGS = (
    "--restricted",
    "--safe-mode",
    "--strict-mcp-config",
    "--disable-slash-commands",
    "--tools",
    "Read,Glob,Grep",
    "--allowedTools",
    "Read,Glob,Grep",
    "--setting-sources",
    "",
)
MIN_REVIEWER_VERSION = "2.1.248"
_CLAUDE_REVIEWER_MIN_VERSIONS = {
    "claude-opus-5-6": Version("2.1.354"),
    "claude-sonnet-5-6": Version("2.1.354"),
}
_CODEX_REVIEWER_MIN_VERSIONS = {
    "gpt-6.2-astra": Version("0.166.0"),
    "gpt-6.2-sol": Version("0.166.0"),
    "gpt-6.3-astra": Version("0.177.1"),
}
_CONTRACT_VERSION = 2


def claude_reviewer_min_version(model: str | None) -> Version | None:
    """Return any model-specific requirement beyond Claude's isolation flags."""
    return _CLAUDE_REVIEWER_MIN_VERSIONS.get(normalize_model_reference(model) or "")


def require_reviewer_runtime(*, env: dict[str, str], deadline: float, model: str | None = None) -> str:
    """Check the selected model against the exact executable that will run the review."""
    executable = shutil.which("claude", path=env.get("PATH"))
    if executable is None:
        raise ValueError("Claude reviewer is unavailable. Install Claude Code and run 'claude update'.")
    binary = Path(executable).resolve()
    detected = _verified_claude_version(binary, env=env, deadline=deadline)
    minimum = claude_reviewer_min_version(model)
    if minimum is not None and detected < minimum:
        raise ValueError(f"{model} requires Claude Code {minimum} or later (detected {detected}). Run 'claude update'.")
    return str(binary)


def _verified_claude_version(binary: Path, *, env: dict[str, str], deadline: float) -> Version:
    """Probe a changed executable once; persist both supported and refused results.

    Auto-updates invalidate the cache through the resolved executable's identity.
    Authentication is deliberately not cached here: each subscription dispatch
    still checks the exact child environment with ``auth status``.
    """
    stat = binary.stat()
    identity = [str(binary), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, _CONTRACT_VERSION]
    cache_key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    cache = get_forge_home() / "cache" / "reviewer_runtime" / f"{cache_key}.json"
    try:
        cached = json.loads(cache.read_text())
        if cached.get("identity") == identity and isinstance(cached.get("reason"), str):
            if cached["reason"]:
                raise ValueError(cached["reason"])
            if isinstance(cached.get("version"), str):
                return Version(cached["version"])
    except (OSError, json.JSONDecodeError, AttributeError, InvalidVersion):
        pass

    def probe(args: list[str]):
        return run_guarded([str(binary), *args], input="", env=env, cwd="/", timeout=min(10, deadline - monotonic()))

    version = probe(["--version"])
    detected = None
    reason = ""
    try:
        detected = Version(version.stdout.split()[0])
        if detected.major > 2:
            reason = (
                "This Forge version cannot verify Claude's new major version. Upgrade Forge or use Claude Code 2.x."
            )
        elif version.returncode or detected.major != 2 or detected < Version(MIN_REVIEWER_VERSION):
            reason = f"Claude review requires version {MIN_REVIEWER_VERSION} or later in major version 2. Run 'claude update'."
    except (ValueError, IndexError):
        reason = "Cannot verify the Claude reviewer version. Run 'claude --version' and repair the installation."
    if not reason:
        help_result = probe([*READ_ONLY_FLAGS, "--help"])
        required = {flag for flag in READ_ONLY_FLAGS if flag.startswith("--")}
        if help_result.returncode or any(flag not in help_result.stdout for flag in required):
            reason = (
                "Claude lacks the required read-only review flags. Run 'claude update' before enabling supervision."
            )
    # No auth material is stored. Failure to persist this optimization does not
    # change the admission result or trigger an unverified fallback.
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(
            cache, {"identity": identity, "reason": reason, "version": str(detected) if detected else None}
        )
    except OSError:
        pass
    if reason:
        raise ValueError(reason)
    assert detected is not None
    return detected


def require_codex_reviewer_model(model: str | None, *, preflight: CodexPreflight | None = None) -> None:
    """Check the model-specific CLI floor at setup and against cached readiness in hooks."""
    minimum = _CODEX_REVIEWER_MIN_VERSIONS.get(model or "")
    if minimum is None:
        return
    version = preflight.version if preflight is not None else get_runtime("codex").detect()
    try:
        if Version(version or "") >= minimum:
            return
    except InvalidVersion:
        pass
    raise ValueError(
        f"{model} requires Codex CLI {minimum} or later (detected {version or 'unknown'}). "
        "Update Codex and run 'forge runtime preflight codex'."
    )


def preflight_supervisor_runtime(config: SupervisorConfig, lane: LaneRecord, *, cwd: str | None) -> None:
    """Refuse unusable host supervision before saving or launching it."""
    if not config.active:
        return
    if config.native_source:
        from forge.policy.semantic.native_codex import preflight_native

        preflight_native(config)
        return
    if lane.runtime_id == "codex":
        require_codex_reviewer_model(config.supervisor_model)
        return
    if lane.runtime_id != "claude_code":
        return
    from forge.core.reactive.env import build_claude_env
    from forge.core.reactive.supervisor_auth import (
        preflight_subscription,
        subscription_environment,
    )

    expires = monotonic() + 15
    try:
        if config.auth_mode == "subscription-only":
            from forge.core.worker_controls import CLAUDE_WORKER_PROFILE

            env = subscription_environment()
            control_args: list[str] = list(READ_ONLY_FLAGS)
            CLAUDE_WORKER_PROFILE.apply(control_args, env)
            preflight_subscription(
                env=env, cwd=cwd, deadline=expires, control_args=control_args, model=config.supervisor_model
            )
        else:
            from forge.core.reactive.reviewer_settings import inherited_auth_settings

            env = build_claude_env(direct=config.direct)
            inherited_auth_settings(env, cwd=cwd, direct=config.direct)
            require_reviewer_runtime(env=env, deadline=expires, model=config.supervisor_model)
    except Exception as exc:
        raise ValueError(f"Supervisor runtime is unavailable: {exc}") from exc


def preflight_host_supervisor(state: SessionState) -> None:
    """Apply the same reviewer admission to Claude and Codex executor launches."""
    from forge.policy.semantic.deadline import validate_timeout
    from forge.policy.semantic.identity import (
        SUPERVISOR_CONSUMER,
        select_supervisor_lane,
        snapshot_supervisor_options,
        validate_reviewer,
    )
    from forge.session.consumer_lanes import read_bound_lane
    from forge.session.effective import compute_effective_intent

    effective = compute_effective_intent(state)
    if not effective.policy or not effective.policy.enabled:
        return
    config = snapshot_supervisor_options(state)
    if config is None:
        return
    from forge.policy.semantic.identity import validate_stop_executor
    from forge.session.models import session_runtime

    validate_stop_executor(config, runtime=session_runtime(state))
    if not config.active:
        return
    if config.review_trigger == "stop":
        from forge.core.runtime.codex_turn_enrollment import require_for_launch

        require_for_launch(cwd=state.worktree.path if state.worktree else state.forge_root)
    lane = read_bound_lane(state, SUPERVISOR_CONSUMER) or select_supervisor_lane()
    validate_timeout(config.timeout_seconds, trigger=config.review_trigger)
    validate_reviewer(config, lane)
    if config.native_source:
        from forge.policy.semantic.native_codex import validate_native_executor

        validate_native_executor(config, state)
    preflight_supervisor_runtime(config, lane, cwd=state.worktree.path if state.worktree else None)
