"""Launch-only runtime arguments for managed session launches.

``forge session start|resume|fork|incognito`` accept ``--effort`` and a ``--`` tail
of runtime flags; Codex sessions also accept ``--model``. All apply to one launch and
are never persisted in session intent. A proxy-backed Codex session's completed turn
records its requested model in ``confirmed.codex``, which later bare resumes replay.
This module owns the per-runtime effort vocabulary check, the denylist of runtime
flags Forge already manages, the advisory-authority refusal of the passthrough tail,
and the argv each runtime receives.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Literal

from forge.core.effort import CLAUDE_EFFORT_LEVELS, CODEX_EFFORT_LEVELS

LaunchRuntime = Literal["claude_code", "codex"]

_RUNTIME_LABELS: dict[str, str] = {"claude_code": "Claude", "codex": "Codex"}
_EFFORT_LEVELS: dict[str, tuple[str, ...]] = {
    "claude_code": CLAUDE_EFFORT_LEVELS,
    "codex": CODEX_EFFORT_LEVELS,
}

# Every level accepted by at least one runtime; the CLI offers this set and the
# runtime-specific check runs once the session runtime is known.
ALL_EFFORT_LEVELS: tuple[str, ...] = tuple(dict.fromkeys((*CODEX_EFFORT_LEVELS, *CLAUDE_EFFORT_LEVELS)))


class LaunchArgsError(ValueError):
    """A launch-argument combination refused before any session mutation."""


@dataclass(frozen=True)
class _ReservedFlag:
    spellings: tuple[str, ...]
    reason: str


_CLAUDE_RESERVED: tuple[_ReservedFlag, ...] = (
    _ReservedFlag(("--session-id",), "Forge assigns the Claude conversation id"),
    _ReservedFlag(("-r", "--resume", "-c", "--continue", "--from-pr"), "Forge selects the conversation to resume"),
    _ReservedFlag(("--fork-session",), "use 'forge session fork' or 'forge session resume --fresh'"),
    _ReservedFlag(("-w", "--worktree"), "use Forge '--worktree' so the session worktree stays recorded"),
    _ReservedFlag(("-n", "--name"), "Forge names the Claude session after the Forge session"),
    _ReservedFlag(("--model",), "use Forge '--model' so the session route stays recorded"),
    _ReservedFlag(("--effort",), "use Forge '--effort'"),
    _ReservedFlag(
        ("--append-system-prompt-file",),
        "Forge delivers transfer context through it; use '--system-prompt-file' on 'forge session start'",
    ),
    _ReservedFlag(("-p", "--print"), "managed sessions are interactive"),
    _ReservedFlag(("--bare",), "it skips the hooks that record Forge session state"),
)

_CODEX_RESERVED: tuple[_ReservedFlag, ...] = (
    _ReservedFlag(("-s", "--sandbox"), "use '--sandbox' on 'forge session start --runtime codex'"),
    _ReservedFlag(("-C", "--cd"), "Forge runs Codex in the session worktree"),
    _ReservedFlag(("--worktree",), "use Forge '--worktree' so the session worktree stays recorded"),
    _ReservedFlag(("-p", "--profile"), "a profile can change the provider and auth Forge preflighted"),
    _ReservedFlag(
        ("--oss", "--local-provider", "--remote", "--remote-auth-token-env"),
        "managed Codex sessions use the provider and auth Forge preflighted",
    ),
    _ReservedFlag(("--ephemeral",), "Forge needs the persisted Codex thread for resume and artifact reconciliation"),
    _ReservedFlag(("--json",), "Forge parses the headless Codex event stream"),
    _ReservedFlag(
        ("--dangerously-bypass-hook-trust",),
        "it changes the hook trust boundary Forge enforcement relies on",
    ),
    _ReservedFlag(
        ("--dangerously-bypass-approvals-and-sandbox", "--yolo"),
        "it overrides the Forge-managed sandbox",
    ),
)

# Codex `-c key=value` overrides that collide with a Forge-owned launch fact.
_CODEX_RESERVED_CONFIG_KEYS: dict[str, str] = {
    "model_reasoning_effort": "use Forge '--effort'",
    "model_provider": "a provider override changes the auth Forge preflighted",
    "model_providers": "a provider override changes the auth Forge preflighted",
}

# Separate values are consumed only for known options. Unknown options can use
# --name=value; guessing their arity could admit a lifecycle subcommand or prompt.
_CODEX_VALUE_OPTIONS = frozenset(
    {
        "-c",
        "--config",
        "-m",
        "--model",
        "--enable",
        "--disable",
        "-i",
        "--image",
        "--add-dir",
        "-a",
        "--ask-for-approval",
        "--output-schema",
        "--color",
        "-o",
        "--output-last-message",
        "--thread-source",
        "--cyber-access-program",
    }
)


@dataclass(frozen=True)
class RuntimeLaunchArgs:
    """User-requested runtime options for one managed launch."""

    effort: str | None = None
    passthrough: tuple[str, ...] = ()
    codex_model: str | None = None

    @property
    def is_empty(self) -> bool:
        return self.effort is None and not self.passthrough and self.codex_model is None

    def runtime_argv(self, runtime: LaunchRuntime) -> list[str]:
        """Return the arguments appended to the runtime command for this launch."""
        argv: list[str] = []
        if self.effort is not None:
            if runtime == "claude_code":
                argv.extend(("--effort", self.effort))
            else:
                argv.extend(("-c", f'model_reasoning_effort="{self.effort}"'))
        if self.codex_model is not None:
            argv.extend(("-m", self.codex_model))
        argv.extend(self.passthrough)
        return argv

    def recovery_argv(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Return ``(options, passthrough)`` for reproducing this launch in a command."""
        options: tuple[str, ...] = ("--effort", self.effort) if self.effort is not None else ()
        if self.codex_model is not None:
            options += ("--model", self.codex_model)
        return options, self.passthrough


def validate_launch_args(
    args: RuntimeLaunchArgs,
    *,
    runtime: LaunchRuntime,
    advisory: bool,
) -> RuntimeLaunchArgs:
    """Validate launch arguments for ``runtime``; raise :class:`LaunchArgsError` on refusal.

    ``advisory`` is whether the launched session will carry advisory artifact
    authority. Runtime flags such as ``claude --bare`` or Codex hook-trust bypasses
    can disable the hooks that enforce it, so advisory launches reject the passthrough tail.
    """
    label = _RUNTIME_LABELS[runtime]
    if args.effort is not None and args.effort not in _EFFORT_LEVELS[runtime]:
        raise LaunchArgsError(
            f"--effort for {label} sessions must be one of {', '.join(_EFFORT_LEVELS[runtime])}; got {args.effort!r}"
        )
    if args.codex_model is not None:
        from forge.core.runtime.codex_proxy_launch import passthrough_model

        if runtime != "codex" or not args.codex_model.strip() or args.codex_model.startswith("-"):
            raise LaunchArgsError("Codex --model needs a model name or slug.")
        if passthrough_model(args.passthrough) is not None:
            raise LaunchArgsError("Choose one model override: Forge --model or a Codex model option after '--'.")
    if not args.passthrough:
        return args
    if advisory:
        raise LaunchArgsError(
            "runtime arguments after '--' are not accepted for advisory-authority launches because runtime "
            "flags can disable the hooks that enforce authority; remove them (--effort and Codex --model "
            "remain available)"
        )
    reserved = _CLAUDE_RESERVED if runtime == "claude_code" else _CODEX_RESERVED
    for token in args.passthrough:
        for flag in reserved:
            if _matches(token, flag.spellings):
                raise LaunchArgsError(f"{label} flag {token.split('=', 1)[0]!r} is managed by Forge: {flag.reason}")
    if runtime == "codex":
        _validate_codex_option_values(args.passthrough)
        for key in _codex_config_keys(args.passthrough):
            root = key.split(".", 1)[0]
            if root in _CODEX_RESERVED_CONFIG_KEYS:
                raise LaunchArgsError(
                    f"Codex config override {key!r} is managed by Forge: {_CODEX_RESERVED_CONFIG_KEYS[root]}"
                )
    return args


def _matches(token: str, spellings: Sequence[str]) -> bool:
    for spelling in spellings:
        if spelling.startswith("--"):
            if token == spelling or token.startswith(f"{spelling}="):
                return True
        # A short flag may carry its value or further short flags attached ("-rID").
        elif not token.startswith("--") and token.startswith(spelling):
            return True
    return False


def _validate_codex_option_values(tokens: Sequence[str]) -> None:
    pending: str | None = None
    for token in tokens:
        if pending is not None:
            if not token or token.startswith("-"):
                raise LaunchArgsError(
                    f"Codex option {pending!r} requires a value; use {pending}=VALUE for a leading '-'"
                )
            pending = None
            continue
        if token == "--" or not token.startswith("-") or token == "-":
            raise LaunchArgsError(
                "Codex positional arguments and subcommands are managed by Forge; "
                "select the managed session with 'forge session resume' and use '--task' for a prompt. "
                "Pass unknown option values as '--name=value'."
            )
        if token in _CODEX_VALUE_OPTIONS:
            pending = token
    if pending is not None:
        raise LaunchArgsError(f"Codex option {pending!r} requires a value")


def _codex_config_keys(tokens: Sequence[str]) -> Iterator[str]:
    """Yield the key of every ``-c``/``--config`` override in ``tokens``."""
    pending = False
    for token in tokens:
        if pending:
            pending = False
            yield token.split("=", 1)[0].strip()
            continue
        if token in ("-c", "--config"):
            pending = True
        elif token.startswith("--config="):
            yield token.removeprefix("--config=").split("=", 1)[0].strip()
        elif token.startswith("-c") and not token.startswith("--"):
            yield token[2:].lstrip("=").split("=", 1)[0].strip()
