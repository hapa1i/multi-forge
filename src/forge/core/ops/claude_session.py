"""Claude session command-core helpers.

This module is the first slice of moving Claude session launch/resume behavior
out of the CLI layer. Helpers here must stay UI-agnostic and let callers render
errors.
"""

from __future__ import annotations

import json
import logging
import shlex
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Protocol

from forge.core.models.direct_model import (
    apply_direct_model_env,
    apply_proxy_context_model_defaults,
    resolve_default_direct_model_pin,
    resolve_direct_model_pin,
)
from forge.core.reactive.env import (
    FORGE_AUTO_MODE_SERVER_MANAGED_VAR,
    FORGE_FORGE_ROOT_VAR,
    FORGE_SIDECAR_HOST_FORGE_ROOT_VAR,
    FORGE_SIDECAR_HOST_WORKTREE_PATH_VAR,
    InteractiveApiKeyDecision,
    RunIdentity,
    apply_forge_effort_source_header,
    compute_interactive_api_key_decision,
    new_root_run_identity,
    predict_auto_mode_classifier_model,
    predict_launch_auto_mode_classifier_model,
    resolve_proxy_wire_shape,
)
from forge.core.runtime.launch_args import RuntimeLaunchArgs
from forge.core.state import FileLockTimeoutError, atomic_write_text
from forge.core.state.exceptions import StateCorruptedError, StateUnreadableError
from forge.install.project_compat import ProjectCompatibilityError
from forge.proxy.runtime_truth import ProxyRuntimeTruth
from forge.session import (
    LAUNCH_MODE_HOST,
    LAUNCH_MODE_SIDECAR,
    ForgeSessionError,
    SessionManager,
    SessionState,
    SessionStore,
    run_with_active_session,
)
from forge.session.addendum import (
    resolve_addendum_content_for_proxy,
    write_managed_addendum,
)
from forge.session.authority import AUTHORITY_MARKER_ENV
from forge.session.claude import (
    ClaudeBinaryNotFoundError,
    build_claude_args,
    invoke_claude,
    require_claude_binary,
)
from forge.session.context_limit import _resolve_context_limit
from forge.session.exceptions import (
    BranchExistsError,
    InvalidBranchNameError,
    InvalidSessionNameError,
    ManifestCorruptedError,
    ManifestValidationError,
    SessionExistsError,
    SessionFileNotFoundError,
    SessionWorktreeMissingError,
    WorktreePathExistsError,
)
from forge.session.launch import (
    _build_session_env,
    _combine_prompt_files,
    _get_runtime_base_url,
    _prepare_sidecar_prompt_file,
    _resolve_worktree_extension_root,
)
from forge.session.launch_confirmation import (
    _infer_launch_confirmation,
    _routing_mode_for,
    read_proxy_cost_baseline,
    record_launch_confirmed,
)
from forge.session.launchability import require_session_worktree
from forge.session.model_pin import _apply_direct_model_env_if_supported
from forge.session.models import AuthorityIntent, ModelRouteIntent, session_runtime

from .session import ForgeOpError
from .session_authority_launch import (
    AuthorityLaunchAttempt,
    authority_launch_transaction,
    require_launch_args,
)
from .session_model_routing import (
    ResolvedModelRoute,
    apply_model_route_transition,
    plan_model_route_transition,
)
from .session_routing import build_claude_routing_payload, commit_launch_routing

logger = logging.getLogger(__name__)
_DEFAULT_CLAUDE_INVOKER = invoke_claude


@dataclass(frozen=True)
class ClaudeLaunchReady:
    """Actual launch target and the proxy snapshot already read for cost accounting.

    ``auto_mode_classifier_model`` is set only when Forge turned off Claude Code's
    server-side auto-mode review for this launch; it is the predicted model id on
    Claude Code's own classifier requests through the proxy.
    """

    session: str
    operation: str
    incognito: bool
    template: str | None
    proxy_id: str | None
    model_route: ModelRouteIntent | None
    runtime: ProxyRuntimeTruth | None
    direct_model: str | None = None
    forge_root: str | None = None
    auto_mode_classifier_model: str | None = None


@dataclass(frozen=True)
class ClaudeSidecarLaunch:
    """Render payload emitted immediately before a sidecar launch."""

    image: str
    proxy_id: str | None
    intercept_mode: str | None = None
    audit_path: Path | None = None
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class ClaudeSessionLaunchResult:
    """Outcome of an interactive Claude launch."""

    exit_code: int
    session: str
    manifest: SessionState
    worktree_path: str | None
    # Reserved for start-op reconciliation warnings; the bridge path emits none today.
    warnings: tuple[str, ...]
    operation_started_at: datetime
    routing_mode: str
    proxy_id: str | None
    base_url: str | None
    is_sandboxed: bool
    claude_project_root: str | None
    store_exists: bool


@dataclass(frozen=True)
class ClaudeSessionStateContext:
    """Manifest-derived checkout and durable state ownership for one Claude op."""

    worktree_path: Path
    forge_root: Path
    store: SessionStore


class ClaudeStartError(ForgeOpError):
    """Session-creation failure carrying a structured recovery tip for the CLI to render.

    The op stays render-free, so the specific ``Tip:`` shown for SessionExists /
    BranchExists / WorktreePathExists is carried as data and rendered by the caller.
    """

    def __init__(
        self,
        message: str,
        *,
        tip_lines: tuple[str, ...] = (),
        commands: tuple[str, ...] = (),
    ) -> None:
        super().__init__(message)
        self.tip_lines = tip_lines
        self.commands = commands


@dataclass(frozen=True)
class ClaudeStartCreated:
    """Render payload for the post-create routing/worktree summary."""

    session: str
    incognito: bool
    proxy_display: str | None
    effective_template: str | None
    runtime_base_url: str | None
    worktree_path: str | None  # None unless the session owns a worktree
    worktree_branch: str | None
    supervise_target: str | None


@dataclass(frozen=True)
class ClaudeStartExtensions:
    """Render payload for the extension-inheritance decision (install or tip)."""

    is_worktree: bool
    extension_root: Path | None
    extensions_flag: bool | None


@dataclass(frozen=True)
class SupervisorWiring:
    """CLI-validated supervisor inputs threaded into the create transaction (row 4)."""

    target: str
    source_state: SessionState
    supervisor_proxy: str | None
    supervisor_direct: bool
    cascade: bool
    checker_model: str | None
    checker_provider: str | None
    checker_effort: str | None
    supervisor_effort: str | None
    supervisor_runtime: str | None


class ClaudeIncognitoCleanupPresenter(Protocol):
    """Render hooks for incognito cleanup owned by interactive ops."""

    def on_incognito_cleanup_start(self) -> None: ...
    def on_incognito_cleanup_ok(self) -> None: ...
    def on_incognito_cleanup_warning(self, message: str) -> None: ...


class ClaudeStartPresenter(ClaudeIncognitoCleanupPresenter, Protocol):
    """Render hooks the CLI implements so the op can stay render-free.

    Ordering matters: ``on_created`` -> ``on_extensions`` -> (``on_no_launch`` |
    launch). On a launch failure ``on_launch_error`` fires BEFORE the incognito
    cleanup hooks, preserving today's error-then-cleanup output order.
    """

    def on_created(self, event: ClaudeStartCreated) -> None: ...
    def on_extensions(self, event: ClaudeStartExtensions) -> None: ...
    def on_no_launch(self) -> None: ...
    def before_launch(self, forge_root: Path) -> None: ...
    def on_launch_ready(self, event: ClaudeLaunchReady) -> None: ...
    def on_routing_payload(self, payload: dict[str, Any]) -> None: ...
    def on_sidecar_launch(self, event: ClaudeSidecarLaunch) -> None: ...
    def on_launch_error(self, error: ForgeOpError) -> None: ...


@dataclass(frozen=True)
class ClaudeSessionStartResult:
    """Outcome of ``start_claude_session`` (create + optional interactive launch)."""

    exit_code: int
    session: str
    manifest: SessionState
    operation_started_at: datetime
    did_run: bool  # True only when the child actually launched -> CLI post-exit renders
    store_exists: bool
    worktree_path: str | None
    warnings: tuple[str, ...]


class ClaudeResumeAction(Enum):
    """Structured resume actions the CLI maps to existing display text."""

    FORK_PARENT_CONVERSATION = "fork_parent_conversation"
    START_FRESH = "start_fresh"
    START_FRESH_WITH_PARENT_CONTEXT = "start_fresh_with_parent_context"
    RECONNECT = "reconnect"
    RELAUNCH_AS_CHILD = "relaunch_as_child"
    FRESH_DERIVED = "fresh_derived"


class RoutingLike(Protocol):
    """Minimal routing shape shared by CLI and command-core resume callers."""

    @property
    def template(self) -> str | None: ...

    @property
    def base_url(self) -> str | None: ...


@dataclass(frozen=True)
class ClaudeResumeRouting:
    """CLI-resolved routing override carried into the render-free resume op."""

    template: str | None = None
    base_url: str | None = None
    proxy_id: str | None = None


@dataclass(frozen=True)
class ClaudeLaunchPreferences:
    """CLI-computed launch preferences for resume paths."""

    use_sidecar: bool
    mounts: tuple[str, ...]
    image: str | None


@dataclass(frozen=True)
class ResumeLaunchPlan:
    """Mode-specific resume facts prepared by the CLI before the shared launch tail."""

    manifest: SessionState
    routing: ClaudeResumeRouting | None
    direct: bool
    resume_id: str | None
    session_id: str | None
    fork_session: bool
    prompt_file: Path | None
    action: ClaudeResumeAction
    context_limit: int
    launch_preferences: ClaudeLaunchPreferences
    instance_id: str | None = None
    direct_model_override: str | None = None
    model_route_selection: ResolvedModelRoute | None = None
    render_model_route: bool = False
    parent_name: str | None = None
    prompt_warnings: tuple[str, ...] = ()
    launch_args: RuntimeLaunchArgs = field(default_factory=RuntimeLaunchArgs)


@dataclass(frozen=True)
class ForkLaunchPlan:
    """Prepared fork launch facts passed from the CLI into the render-free op."""

    manifest: SessionState
    session_id: str | None
    resume_id: str | None
    fork_session: bool | None
    register_fork: bool
    prompt_file: Path | None
    context_limit: int
    launch_preferences: ClaudeLaunchPreferences
    effective_template: str | None
    runtime_base_url: str | None
    proxy_id: str | None
    incognito: bool
    render_post_exit: bool
    instance_id: str | None = None
    model_route_selection: ResolvedModelRoute | None = None
    render_model_route: bool = False
    launch_args: RuntimeLaunchArgs = field(default_factory=RuntimeLaunchArgs)


@dataclass(frozen=True)
class ResumePrepared:
    """Render payload emitted after shared resume mutations and before launch."""

    session: str
    action: ClaudeResumeAction
    parent_name: str | None
    resume_id: str | None
    effective_template: str | None
    runtime_base_url: str | None
    worktree_path: Path
    worktree_branch: str | None
    is_worktree: bool
    context_path: Path | None
    prompt_warnings: tuple[str, ...]


@dataclass(frozen=True)
class ClaudeResumeWarning:
    """Pre-launch warning emitted by the resume op without carrying UI formatting."""

    message: str
    tip: str | None = None


class ClaudeResumePresenter(Protocol):
    """Render hooks the CLI implements for resume launches."""

    def on_warning(self, warning: ClaudeResumeWarning) -> None: ...
    def on_resume_prepared(self, event: ResumePrepared) -> None: ...
    def before_launch(self, forge_root: Path) -> None: ...
    def on_launch_ready(self, event: ClaudeLaunchReady) -> None: ...
    def on_routing_payload(self, payload: dict[str, Any]) -> None: ...
    def on_sidecar_launch(self, event: ClaudeSidecarLaunch) -> None: ...
    def on_launch_error(self, error: ForgeOpError) -> None: ...


class ClaudeForkPresenter(ClaudeIncognitoCleanupPresenter, Protocol):
    """Render hooks the CLI implements for fork launches."""

    def before_launch(self, forge_root: Path) -> None: ...
    def on_launch_ready(self, event: ClaudeLaunchReady) -> None: ...
    def on_routing_payload(self, payload: dict[str, Any]) -> None: ...
    def on_sidecar_launch(self, event: ClaudeSidecarLaunch) -> None: ...
    def on_launch_error(self, error: ForgeOpError) -> None: ...


@dataclass(frozen=True)
class ClaudeResumeResult:
    """Outcome of ``resume_claude_session`` shared launch tail."""

    exit_code: int
    session: str
    manifest: SessionState
    operation_started_at: datetime
    did_run: bool
    store_exists: bool
    worktree_path: str | None
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class ClaudeForkResult:
    """Outcome of ``fork_claude_session`` shared launch tail."""

    exit_code: int
    session: str
    manifest: SessionState
    operation_started_at: datetime
    did_run: bool
    store_exists: bool
    worktree_path: str | None
    warnings: tuple[str, ...]
    render_post_exit: bool


def resolve_and_validate_system_prompt(
    *,
    system_prompt: str | None,
    system_prompt_file: str | None,
    cwd: Path,
) -> Path | None:
    """Resolve launch-only system-prompt input to a prompt file path."""
    if system_prompt_file:
        prompt_path = Path(system_prompt_file)
        if not prompt_path.is_absolute():
            prompt_path = cwd / prompt_path
        return prompt_path.resolve()

    if system_prompt:
        claude_dir = cwd / ".claude"
        claude_dir.mkdir(exist_ok=True)
        prompt_file_path = claude_dir / "forge.system-prompt.generated.md"
        prompt_file_path.write_text(system_prompt)
        return prompt_file_path

    return None


def resolve_claude_session_state_context(
    manifest: SessionState,
    *,
    cwd: Path,
) -> ClaudeSessionStateContext:
    """Derive checkout and state ownership without testing launchability.

    The recorded Forge root always owns the manifest store. A recorded worktree
    is only the launch path; it becomes the legacy state fallback when the root
    field is absent. ``cwd`` applies only when no worktree was recorded either.
    Missing recorded paths remain intact for ``require_session_worktree`` to
    classify at the launch boundary.
    """
    worktree_path = Path(manifest.worktree.path) if manifest.worktree is not None else cwd
    forge_root = Path(manifest.forge_root) if manifest.forge_root else worktree_path
    return ClaudeSessionStateContext(
        worktree_path=worktree_path,
        forge_root=forge_root,
        store=SessionStore(str(forge_root), manifest.name),
    )


def preflight_host_claude_binary(
    *,
    use_sidecar: bool,
    invoke: Callable[..., int] | None = None,
    no_launch: bool = False,
) -> None:
    """Require Claude before a real host launch can mutate session state."""

    if use_sidecar or no_launch:
        return
    selected_invoke = invoke or invoke_claude
    if selected_invoke is not _DEFAULT_CLAUDE_INVOKER:
        # An injected launcher owns its own availability contract.
        return
    try:
        require_claude_binary()
    except ClaudeBinaryNotFoundError as exc:
        raise ForgeOpError(str(exc)) from exc


def launch_claude_session(
    *,
    manifest: SessionState,
    session_id: str | None,
    resume_id: str | None,
    effective_template: str | None,
    runtime_base_url: str | None,
    context_limit: int,
    use_sidecar: bool,
    mounts: tuple[str, ...] = (),
    image: str | None = None,
    fork_session: bool | None = False,
    register_fork: bool = False,
    system_prompt_file: str | None = None,
    name: str | None = None,
    launch_args: RuntimeLaunchArgs | None = None,
    proxy_id: str | None = None,
    authority_operation: str = "resume",
    expected_instance_id: str | None = None,
    before_launch: Callable[[Path], None] | None = None,
    on_launch_ready: Callable[[ClaudeLaunchReady], None] | None = None,
    on_routing_payload: Callable[[dict[str, Any]], None] | None = None,
    on_sidecar_launch: Callable[[ClaudeSidecarLaunch], None] | None = None,
    invoke: Callable[..., int] | None = None,
    run_active: Callable[..., int] | None = None,
) -> ClaudeSessionLaunchResult:
    """Launch Claude for a session, handling sidecar/host split without rendering."""
    from forge.policy.semantic.identity import (
        snapshot_supervisor_options,
        validate_sidecar_supervisor,
    )

    try:
        supervisor = snapshot_supervisor_options(manifest)
        validate_sidecar_supervisor(supervisor, sidecar=use_sidecar)
        if supervisor and not use_sidecar:
            from forge.core.reactive.reviewer_runtime import (
                preflight_host_supervisor,
            )

            preflight_host_supervisor(manifest)
    except ValueError as exc:
        raise ForgeOpError(str(exc)) from exc
    _runtime = session_runtime(manifest)
    if _runtime != "claude_code":
        raise ForgeOpError(
            f"session '{manifest.name}' has runtime '{_runtime}' "
            "and cannot be launched with Claude. Use the matching runtime command."
        )
    launch_args = require_launch_args(launch_args, runtime="claude_code", authority=manifest.intent.authority)
    extra_args = launch_args.runtime_argv("claude_code") or None
    # Only a proxied launch has a Forge proxy to read the opt-in header.
    client_effort_source = launch_args.effort is not None and runtime_base_url is not None

    preflight_host_claude_binary(use_sidecar=use_sidecar, invoke=invoke)

    state_context = resolve_claude_session_state_context(manifest, cwd=Path.cwd())
    try:
        worktree_path = require_session_worktree(
            manifest.name,
            manifest.worktree.path if manifest.worktree is not None else None,
            action="launch",
        )
    except SessionWorktreeMissingError as e:
        raise ForgeOpError(str(e)) from e
    forge_root = state_context.forge_root

    from forge.session.claude.paths import resolve_claude_project_root

    launch_root = Path(resolve_claude_project_root(manifest))
    if manifest.confirmed.claude_project_root:
        launch_root = Path(manifest.confirmed.claude_project_root)

    register_fork_env = bool(fork_session) or register_fork
    fork_name = manifest.name if register_fork_env else None
    parent_session = manifest.parent_session if register_fork_env else None

    env_vars, unset_env_vars = _build_session_env(
        session_name=manifest.name,
        context_limit=context_limit,
        template=effective_template,
        base_url=runtime_base_url,
        proxy_id=proxy_id,
        fork_name=fork_name,
        parent_session=parent_session,
        # Preserve the legacy hook-env contract: a manifest with no recorded
        # root omits FORGE_FORGE_ROOT even though Forge-side state falls back.
        forge_root=manifest.forge_root,
        subprocess_proxy=manifest.intent.subprocess_proxy,
        sidecar=use_sidecar,
    )
    if runtime_base_url is not None:
        apply_proxy_context_model_defaults(
            env_vars,
            context_limit,
            wire_shape=resolve_proxy_wire_shape(proxy_id=proxy_id, template=effective_template),
        )

    store = state_context.store
    root = new_root_run_identity()
    launch_mode = LAUNCH_MODE_SIDECAR if use_sidecar else LAUNCH_MODE_HOST
    with authority_launch_transaction(
        store=store,
        expected_instance_id=expected_instance_id,
        launch_args=launch_args,
        root=root,
        operation=authority_operation,
        launch_mode=launch_mode,
        worktree_path=worktree_path,
        claude_session_id=session_id,
    ) as authority_attempt:
        from forge.session.workers import SESSION_INSTANCE_ENV

        # Admission may have migrated an ownerless legacy session after env assembly.
        instance_id = store.review_identity()
        if instance_id is None:
            raise ForgeOpError("Admitted session has no instance identity; inspect it before launch.")
        env_vars[SESSION_INSTANCE_ENV] = instance_id
        unset_env_vars = [key for key in unset_env_vars if key != SESSION_INSTANCE_ENV]
        env_vars.pop(AUTHORITY_MARKER_ENV, None)
        if authority_attempt is not None and authority_attempt.marker is not None:
            env_vars[AUTHORITY_MARKER_ENV] = authority_attempt.marker

        if before_launch is not None:
            before_launch(forge_root)

        addendum_content = resolve_addendum_content_for_proxy(proxy_id)
        if addendum_content:
            addendum_path = write_managed_addendum(forge_root, manifest.name, addendum_content)
            prompt_files = [addendum_path]
            if system_prompt_file:
                prompt_files.append(Path(system_prompt_file))
            system_prompt_file = _combine_prompt_files(
                worktree_path=worktree_path,
                session_name=manifest.name,
                prompt_files=prompt_files,
            )

        if not manifest.confirmed.claude_project_root:
            _lr = str(launch_root)
            _update_manifest_best_effort(
                store,
                mutate=lambda m: setattr(m.confirmed, "claude_project_root", _lr),
                label="claude_project_root preseed",
            )

        launch_started_at = datetime.now(timezone.utc)
        active_runner = run_active or run_with_active_session
        warnings: list[str] = []

        if use_sidecar:
            result = _run_sidecar_claude_session(
                manifest=manifest,
                store=store,
                session_id=session_id,
                resume_id=resume_id,
                effective_template=effective_template,
                runtime_base_url=runtime_base_url,
                context_limit=context_limit,
                mounts=mounts,
                image=image,
                fork_session=fork_session,
                system_prompt_file=system_prompt_file,
                name=name,
                extra_args=extra_args,
                client_effort_source=client_effort_source,
                proxy_id=proxy_id,
                worktree_path=worktree_path,
                launch_root=launch_root,
                launch_started_at=launch_started_at,
                env_vars=env_vars,
                active_runner=active_runner,
                on_sidecar_launch=on_sidecar_launch,
                warnings=warnings,
                run_identity=root,
                authority_attempt=authority_attempt,
                routing_operation=authority_operation,
                on_routing_payload=on_routing_payload,
                on_launch_ready=on_launch_ready,
            )
        else:
            result = _run_host_claude_session(
                manifest=manifest,
                store=store,
                session_id=session_id,
                resume_id=resume_id,
                effective_template=effective_template,
                runtime_base_url=runtime_base_url,
                proxy_id=proxy_id,
                fork_session=fork_session,
                system_prompt_file=system_prompt_file,
                name=name,
                extra_args=extra_args,
                client_effort_source=client_effort_source,
                worktree_path=worktree_path,
                launch_root=launch_root,
                launch_started_at=launch_started_at,
                env_vars=env_vars,
                unset_env_vars=unset_env_vars,
                active_runner=active_runner,
                invoke=invoke or invoke_claude,
                warnings=warnings,
                run_identity=root,
                authority_attempt=authority_attempt,
                routing_operation=authority_operation,
                on_routing_payload=on_routing_payload,
                on_launch_ready=on_launch_ready,
            )
        if authority_attempt is not None:
            authority_attempt.complete(result.exit_code)
        return result


def start_claude_session(
    *,
    manager: SessionManager,
    name: str,
    template: str | None,
    base_url: str | None,
    direct: bool,
    incognito: bool,
    worktree: bool,
    branch: str | None,
    launch_mode: str,
    use_sidecar: bool,
    mounts: tuple[str, ...],
    image: str | None,
    no_launch: bool,
    extensions: bool | None,
    launch_args: RuntimeLaunchArgs,
    context_limit_override: int | None,
    proxy_display: str | None,
    proxy_id: str | None,
    normalized_direct_model: str | None,
    model_route: ModelRouteIntent | None = None,
    prompt_file: str | None,
    memory_flag: bool | None,
    subprocess_proxy: str | None,
    supervisor: SupervisorWiring | None,
    authority: AuthorityIntent | None = None,
    authority_explicit: bool = False,
    presenter: ClaudeStartPresenter,
    invoke: Callable[..., int] | None = None,
    run_active: Callable[..., int] | None = None,
) -> ClaudeSessionStartResult:
    """Create a Claude session and (unless ``no_launch``) run it interactively.

    Render-free: the CLI supplies ``presenter`` for all output. ``invoke`` and
    ``run_active`` are injectable test seams; when omitted, the op uses its
    module-level launcher dependencies. Raises ``ClaudeStartError`` / ``ForgeOpError``
    for create and launch-prep failures; ``StateCorrupted*`` propagate bare to the
    top-level reset handler.
    """
    preflight_host_claude_binary(use_sidecar=use_sidecar, invoke=invoke, no_launch=no_launch)
    operation_started_at = datetime.now(timezone.utc)
    pre_seeded_uuid = str(uuid.uuid4())

    published_instances: list[str] = []
    manifest = _create_claude_session(
        manager,
        name=name,
        template=template,
        base_url=base_url,
        direct=direct,
        incognito=incognito,
        worktree=worktree,
        branch=branch,
        launch_mode=launch_mode,
        use_sidecar=use_sidecar,
        mounts=mounts,
        image=image,
        normalized_direct_model=normalized_direct_model,
        model_route=model_route,
        pre_seeded_uuid=pre_seeded_uuid,
        authority=authority,
        authority_explicit=authority_explicit,
        instance_sink=published_instances.append,
    )

    operation_cwd = Path.cwd()
    state_context = resolve_claude_session_state_context(manifest, cwd=operation_cwd)
    # Each intermediate write re-reads the manifest, so refresh defensively before
    # another mutation consumes the context. Supervisor is the final consumer.
    if memory_flag is True:
        manifest = _apply_memory_activation(state_context)
        state_context = resolve_claude_session_state_context(manifest, cwd=operation_cwd)
    if subprocess_proxy:
        manifest = _apply_subprocess_proxy(state_context, subprocess_proxy)
        state_context = resolve_claude_session_state_context(manifest, cwd=operation_cwd)
    if supervisor is not None:
        manifest = apply_supervisor_wiring(
            state_context,
            supervisor,
            proxy_id=proxy_id,
            template=template,
            direct=direct,
        )

    effective_template = manifest.intent.proxy.template if manifest.intent.proxy else None
    effective_url = manifest.intent.proxy.base_url if manifest.intent.proxy else None
    context_limit = (
        context_limit_override if context_limit_override is not None else _resolve_context_limit(effective_template)
    )
    runtime_base_url = _get_runtime_base_url(use_sidecar=use_sidecar, effective_url=effective_url)

    is_worktree = bool(manifest.worktree and manifest.worktree.is_worktree)
    presenter.on_created(
        ClaudeStartCreated(
            session=manifest.name,
            incognito=incognito,
            proxy_display=proxy_display,
            effective_template=effective_template,
            runtime_base_url=runtime_base_url,
            worktree_path=(manifest.worktree.path if is_worktree and manifest.worktree else None),
            worktree_branch=(manifest.worktree.branch if is_worktree and manifest.worktree else None),
            supervise_target=supervisor.target if supervisor is not None else None,
        )
    )
    presenter.on_extensions(
        ClaudeStartExtensions(
            is_worktree=is_worktree,
            extension_root=(_resolve_worktree_extension_root(manifest) if is_worktree else None),
            extensions_flag=extensions,
        )
    )

    if no_launch:
        presenter.on_no_launch()
        return ClaudeSessionStartResult(
            exit_code=0,
            session=manifest.name,
            manifest=manifest,
            operation_started_at=operation_started_at,
            did_run=False,
            store_exists=True,
            worktree_path=manifest.worktree.path if manifest.worktree else None,
            warnings=(),
        )

    launch_result: ClaudeSessionLaunchResult | None = None
    launch_failed = False
    try:
        try:
            launch_result = launch_claude_session(
                manifest=manifest,
                session_id=pre_seeded_uuid,
                resume_id=None,
                effective_template=effective_template,
                runtime_base_url=runtime_base_url,
                context_limit=context_limit,
                use_sidecar=use_sidecar,
                mounts=mounts,
                image=image,
                system_prompt_file=prompt_file,
                name=manifest.name,
                launch_args=launch_args,
                proxy_id=proxy_id,
                authority_operation="incognito" if incognito else "start",
                expected_instance_id=published_instances[0] if published_instances else None,
                before_launch=presenter.before_launch,
                on_launch_ready=presenter.on_launch_ready,
                on_routing_payload=(presenter.on_routing_payload if model_route is not None else None),
                on_sidecar_launch=presenter.on_sidecar_launch,
                invoke=invoke or invoke_claude,
                run_active=run_active or run_with_active_session,
            )
        except ForgeOpError as e:
            # Render the launch error BEFORE the incognito finally so the output order
            # (error -> "Cleaning up...") matches the pre-op launcher.
            presenter.on_launch_error(e)
            launch_failed = True
    finally:
        if incognito:
            _run_incognito_cleanup(
                manager,
                manifest,
                presenter,
                expected_instance_id=(published_instances[0] if published_instances else None),
            )

    if launch_failed or launch_result is None:
        return ClaudeSessionStartResult(
            exit_code=1,
            session=manifest.name,
            manifest=manifest,
            operation_started_at=operation_started_at,
            did_run=False,
            store_exists=False,
            worktree_path=manifest.worktree.path if manifest.worktree else None,
            warnings=(),
        )

    return ClaudeSessionStartResult(
        exit_code=launch_result.exit_code,
        session=manifest.name,
        manifest=launch_result.manifest,
        operation_started_at=operation_started_at,
        did_run=True,
        store_exists=launch_result.store_exists,
        worktree_path=launch_result.worktree_path,
        warnings=launch_result.warnings,
    )


def resume_claude_session(
    *,
    manager: SessionManager,
    plan: ResumeLaunchPlan,
    presenter: ClaudeResumePresenter,
    invoke: Callable[..., int] | None = None,
    run_active: Callable[..., int] | None = None,
) -> ClaudeResumeResult:
    """Run the shared Claude resume mutation/launch tail without rendering."""
    operation_started_at = datetime.now(timezone.utc)
    manifest = plan.manifest
    state_context = resolve_claude_session_state_context(manifest, cwd=Path.cwd())
    worktree_path = state_context.worktree_path
    forge_root = state_context.forge_root
    store = state_context.store

    try:
        preflight_host_claude_binary(
            use_sidecar=plan.launch_preferences.use_sidecar,
            invoke=invoke,
        )
        if plan.model_route_selection is not None:
            transition = plan_model_route_transition(plan.model_route_selection)

            def _apply_selection(current: SessionState) -> None:
                current.intent = apply_model_route_transition(current.intent, transition)

            manifest = store.update(timeout_s=5.0, mutate=_apply_selection)
            # Confirmation is hook-owned on resume, so preserve it on disk until
            # launch succeeds; only hide the stale route from this launch view.
            manifest.confirmed.started_with_proxy = None
        else:
            persist_resume_routing_override(
                forge_root=forge_root,
                session_name=manifest.name,
                routing=plan.routing,
                direct=plan.direct,
            )
            apply_resume_routing_override_to_state(state=manifest, routing=plan.routing, direct=plan.direct)

        effective_template, effective_url, effective_proxy_id = get_effective_proxy_for_resume(manifest)
        if plan.routing and plan.routing.proxy_id:
            effective_proxy_id = plan.routing.proxy_id

        preferences = plan.launch_preferences
        if plan.model_route_selection is None:
            _apply_resume_direct_model_override(
                state=manifest,
                direct_model=plan.direct_model_override,
                forge_root=forge_root,
                use_sidecar=preferences.use_sidecar,
                presenter=presenter,
            )
        runtime_base_url = _get_runtime_base_url(
            use_sidecar=preferences.use_sidecar,
            effective_url=effective_url,
        )

        if plan.session_id is not None:
            _preseed_resume_session_uuid(
                manager=manager,
                store=store,
                session_name=manifest.name,
                session_id=plan.session_id,
            )

        presenter.on_resume_prepared(
            ResumePrepared(
                session=manifest.name,
                action=plan.action,
                parent_name=plan.parent_name,
                resume_id=plan.resume_id,
                effective_template=effective_template,
                runtime_base_url=runtime_base_url,
                worktree_path=worktree_path,
                worktree_branch=manifest.worktree.branch if manifest.worktree else None,
                is_worktree=bool(manifest.worktree and manifest.worktree.is_worktree),
                context_path=plan.prompt_file,
                prompt_warnings=plan.prompt_warnings,
            )
        )

        launch_result = launch_claude_session(
            manifest=manifest,
            session_id=plan.session_id,
            resume_id=plan.resume_id,
            effective_template=effective_template,
            runtime_base_url=runtime_base_url,
            context_limit=plan.context_limit,
            use_sidecar=preferences.use_sidecar,
            mounts=preferences.mounts,
            image=preferences.image,
            fork_session=plan.fork_session,
            system_prompt_file=(str(plan.prompt_file) if plan.prompt_file is not None else None),
            name=manifest.name,
            launch_args=plan.launch_args,
            proxy_id=effective_proxy_id,
            authority_operation="resume",
            expected_instance_id=plan.instance_id,
            before_launch=presenter.before_launch,
            on_launch_ready=presenter.on_launch_ready,
            on_routing_payload=(presenter.on_routing_payload if plan.render_model_route else None),
            on_sidecar_launch=presenter.on_sidecar_launch,
            invoke=invoke or invoke_claude,
            run_active=run_active or run_with_active_session,
        )
    except ForgeOpError as e:
        presenter.on_launch_error(e)
        return ClaudeResumeResult(
            exit_code=1,
            session=manifest.name,
            manifest=manifest,
            operation_started_at=operation_started_at,
            did_run=False,
            store_exists=store.exists(),
            worktree_path=str(worktree_path),
            warnings=(),
        )

    return ClaudeResumeResult(
        exit_code=launch_result.exit_code,
        session=manifest.name,
        manifest=launch_result.manifest,
        operation_started_at=operation_started_at,
        did_run=True,
        store_exists=launch_result.store_exists,
        worktree_path=launch_result.worktree_path,
        warnings=launch_result.warnings,
    )


def fork_claude_session(
    *,
    manager: SessionManager,
    plan: ForkLaunchPlan,
    presenter: ClaudeForkPresenter,
    invoke: Callable[..., int] | None = None,
    run_active: Callable[..., int] | None = None,
) -> ClaudeForkResult:
    """Run a prepared Claude fork launch without rendering."""
    operation_started_at = datetime.now(timezone.utc)
    manifest = plan.manifest
    state_context = resolve_claude_session_state_context(manifest, cwd=Path.cwd())
    worktree_path = state_context.worktree_path
    store = state_context.store
    preferences = plan.launch_preferences

    try:
        preflight_host_claude_binary(
            use_sidecar=plan.launch_preferences.use_sidecar,
            invoke=invoke,
        )
        launch_result = launch_claude_session(
            manifest=manifest,
            session_id=plan.session_id,
            resume_id=plan.resume_id,
            effective_template=plan.effective_template,
            runtime_base_url=plan.runtime_base_url,
            context_limit=plan.context_limit,
            use_sidecar=preferences.use_sidecar,
            mounts=preferences.mounts,
            image=preferences.image,
            fork_session=plan.fork_session,
            register_fork=plan.register_fork,
            system_prompt_file=(str(plan.prompt_file) if plan.prompt_file is not None else None),
            name=manifest.name,
            launch_args=plan.launch_args,
            proxy_id=plan.proxy_id,
            authority_operation="incognito" if plan.incognito else "fork",
            expected_instance_id=plan.instance_id,
            before_launch=presenter.before_launch,
            on_launch_ready=presenter.on_launch_ready,
            on_routing_payload=(presenter.on_routing_payload if plan.render_model_route else None),
            on_sidecar_launch=presenter.on_sidecar_launch,
            invoke=invoke or invoke_claude,
            run_active=run_active or run_with_active_session,
        )
    except ForgeOpError as e:
        presenter.on_launch_error(e)
        if plan.incognito:
            _run_incognito_cleanup(manager, manifest, presenter, expected_instance_id=plan.instance_id)
        return ClaudeForkResult(
            exit_code=1,
            session=manifest.name,
            manifest=manifest,
            operation_started_at=operation_started_at,
            did_run=False,
            store_exists=store.exists(),
            worktree_path=str(worktree_path),
            warnings=(),
            render_post_exit=False,
        )
    except Exception:
        if plan.incognito:
            _run_incognito_cleanup(manager, manifest, presenter, expected_instance_id=plan.instance_id)
        raise

    if plan.incognito:
        _run_incognito_cleanup(manager, manifest, presenter, expected_instance_id=plan.instance_id)

    return ClaudeForkResult(
        exit_code=launch_result.exit_code,
        session=manifest.name,
        manifest=launch_result.manifest,
        operation_started_at=operation_started_at,
        did_run=True,
        # The old host fork branch always printed the reconnect tip after launch;
        # sidecar forks already used the shared store-aware launch renderer.
        store_exists=launch_result.store_exists if preferences.use_sidecar else True,
        worktree_path=launch_result.worktree_path,
        warnings=launch_result.warnings,
        render_post_exit=plan.render_post_exit,
    )


def apply_resume_routing_override_to_state(
    *,
    state: SessionState,
    routing: RoutingLike | None,
    direct: bool,
) -> None:
    """Apply a CLI routing override to the in-memory state used for launch."""
    if not routing and not direct:
        return

    from forge.session.models import LaunchIntent, ProxyIntent

    state.confirmed.started_with_proxy = None
    if direct:
        state.intent.proxy = None
        if state.intent.launch is None:
            state.intent.launch = LaunchIntent(mode=LAUNCH_MODE_HOST)
        else:
            state.intent.launch.mode = LAUNCH_MODE_HOST
            state.intent.launch.sidecar = None
        state.intent.launch.model_route = None
        return

    assert routing is not None
    state.intent.proxy = ProxyIntent(
        template=routing.template or "",
        base_url=routing.base_url or "",
    )
    if state.intent.launch is not None:
        state.intent.launch.model_route = None


def persist_resume_routing_override(
    *,
    forge_root: Path,
    session_name: str,
    routing: RoutingLike | None,
    direct: bool,
) -> None:
    """Persist resume routing intent without touching hook-owned confirmation."""
    if not routing and not direct:
        return

    from forge.session.models import LaunchIntent, ProxyIntent

    store = SessionStore(str(forge_root), session_name)

    def _mutate(manifest: SessionState) -> None:
        if direct:
            manifest.intent.proxy = None
            if manifest.intent.launch is None:
                manifest.intent.launch = LaunchIntent(mode=LAUNCH_MODE_HOST)
            else:
                manifest.intent.launch.mode = LAUNCH_MODE_HOST
                manifest.intent.launch.sidecar = None
            manifest.intent.launch.model_route = None
        elif routing is not None:
            manifest.intent.proxy = ProxyIntent(
                template=routing.template or "",
                base_url=routing.base_url or "",
            )
            if manifest.intent.launch is not None:
                manifest.intent.launch.model_route = None

    try:
        store.update(timeout_s=5.0, mutate=_mutate)
    except Exception:
        logger.debug("Failed to persist routing override to manifest", exc_info=True)


def get_effective_proxy_for_resume(
    state: SessionState,
) -> tuple[str | None, str | None, str | None]:
    """Resolve template/base_url/proxy_id without depending on the CLI module."""
    if state.confirmed.started_with_proxy:
        return (
            state.confirmed.started_with_proxy.template,
            state.confirmed.started_with_proxy.base_url,
            state.confirmed.started_with_proxy.proxy_id,
        )
    if state.intent.proxy:
        return state.intent.proxy.template, state.intent.proxy.base_url, None
    return None, None, None


def _apply_resume_direct_model_override(
    *,
    state: SessionState,
    direct_model: str | None,
    forge_root: Path,
    use_sidecar: bool,
    presenter: ClaudeResumePresenter,
) -> None:
    """Apply and persist a resume ``--model`` override with render-free warnings."""
    if direct_model is None:
        return
    if use_sidecar:
        raise ForgeOpError("--model cannot be combined with sidecar resume")

    from forge.session.models import LaunchIntent

    if state.intent.launch is None:
        state.intent.launch = LaunchIntent()
    state.intent.launch.direct_model = direct_model

    store = SessionStore(str(forge_root), state.name)

    def _mutate(manifest: SessionState) -> None:
        if manifest.intent.launch is None:
            manifest.intent.launch = LaunchIntent()
        manifest.intent.launch.direct_model = direct_model

    try:
        store.update(timeout_s=5.0, mutate=_mutate)
    except FileLockTimeoutError as e:
        logger.warning("Failed to persist direct model override to manifest", exc_info=True)
        presenter.on_warning(
            ClaudeResumeWarning(
                message=f"Could not persist --model override for session {state.name}: {e}",
                tip=(
                    "If this command launches Claude, it will use the requested model for this run, "
                    "but future resumes may use the previous stored model. Retry after current Forge state updates finish."
                ),
            )
        )
    except (
        InvalidSessionNameError,
        ManifestCorruptedError,
        ManifestValidationError,
        OSError,
        SessionFileNotFoundError,
        ValueError,
    ) as e:
        logger.warning("Failed to persist direct model override to manifest", exc_info=True)
        presenter.on_warning(
            ClaudeResumeWarning(
                message=f"Could not persist --model override for session {state.name}: {e}",
                tip=(
                    "If this command launches Claude, it will use the requested model for this run, "
                    "but future resumes may use the previous stored model. Check the session manifest before relying on this pin."
                ),
            )
        )


def _preseed_resume_session_uuid(
    *,
    manager: SessionManager,
    store: SessionStore,
    session_name: str,
    session_id: str,
) -> None:
    """Best-effort write of a fresh Claude UUID before launching a resume child."""
    try:
        store.update(
            timeout_s=5.0,
            mutate=lambda manifest: setattr(manifest.confirmed, "claude_session_id", session_id),
        )
        manager.index_store.sync_uuid_from_state(session_name, store.read())
    except Exception:
        logger.debug("Pre-seed UUID write failed (hook will reconcile)", exc_info=True)


def _create_claude_session(
    manager: SessionManager,
    *,
    name: str,
    template: str | None,
    base_url: str | None,
    direct: bool,
    incognito: bool,
    worktree: bool,
    branch: str | None,
    launch_mode: str,
    use_sidecar: bool,
    mounts: tuple[str, ...],
    image: str | None,
    normalized_direct_model: str | None,
    model_route: ModelRouteIntent | None,
    pre_seeded_uuid: str,
    authority: AuthorityIntent | None = None,
    authority_explicit: bool = False,
    instance_sink: Callable[[str], None] | None = None,
) -> SessionState:
    """Create the session (row 1), mapping create failures to structured op errors."""
    try:
        return manager.start_session(
            name=name,
            proxy_template=template,
            proxy_base_url=base_url,
            direct=direct,
            is_incognito=incognito,
            create_worktree=worktree,
            branch=branch,
            launch_mode=launch_mode,
            sidecar_mounts=list(mounts) if use_sidecar else None,
            sidecar_image=image if use_sidecar else None,
            direct_model=normalized_direct_model,
            model_route=model_route,
            claude_session_id=pre_seeded_uuid,
            authority=authority,
            authority_explicit=authority_explicit,
            instance_sink=instance_sink,
        )
    except SessionExistsError as e:
        raise ClaudeStartError(
            str(e),
            tip_lines=(
                f"Run 'forge session resume {name}' to continue, or 'forge session delete {name}' to remove it first.",
            ),
        ) from e
    except BranchExistsError as e:
        if e.worktree:
            tip = ("Use --branch to specify a different branch name.",)
        else:
            tip = (f"Run 'git branch -d {e.branch}' to delete it, or use --branch to specify a different name.",)
        raise ClaudeStartError(str(e), tip_lines=tip) from e
    except WorktreePathExistsError as e:
        raise ClaudeStartError(
            str(e),
            tip_lines=("Remove the directory or use a different session name.",),
        ) from e
    except InvalidBranchNameError as e:
        raise ForgeOpError(str(e)) from e
    except (StateCorruptedError, StateUnreadableError):
        raise  # corrupt index/manifest -> top-level reset handler
    except ProjectCompatibilityError as e:
        raise ForgeOpError(str(e)) from e
    except ForgeSessionError as e:
        raise ForgeOpError(str(e)) from e
    except FileNotFoundError as e:
        raise ForgeOpError(str(e)) from e


def _apply_memory_activation(context: ClaudeSessionStateContext) -> SessionState:
    """Row 2: enable ``intent.memory.auto_update`` and return the re-read manifest."""
    from forge.session.models import MemoryIntent, MemoryWriterConfig

    def _set_memory(m: SessionState) -> None:
        if m.intent.memory is None:
            m.intent.memory = MemoryIntent(auto_update=MemoryWriterConfig(enabled=True))
        elif m.intent.memory.auto_update is None:
            m.intent.memory.auto_update = MemoryWriterConfig(enabled=True)
        else:
            m.intent.memory.auto_update.enabled = True

    return context.store.update(timeout_s=5.0, mutate=_set_memory)


def _apply_subprocess_proxy(context: ClaudeSessionStateContext, subprocess_proxy: str) -> SessionState:
    """Row 3: persist ``intent.subprocess_proxy`` and return the re-read manifest."""
    context.store.update(
        timeout_s=5.0,
        mutate=lambda m: setattr(m.intent, "subprocess_proxy", subprocess_proxy),
    )
    return context.store.read()


def apply_supervisor_wiring(
    context: ClaudeSessionStateContext,
    wiring: SupervisorWiring,
    *,
    proxy_id: str | None,
    template: str | None,
    direct: bool,
) -> SessionState:
    """Row 4: apply supervisor routing + lane and return the re-read manifest."""
    from forge.policy.semantic.supervisor import (
        SUPERVISOR_CONSUMER,
        apply_checker_options,
        apply_supervisor_and_lane,
        apply_supervisor_routing,
    )
    from forge.session.consumer_lanes import lane_record_for_runtime
    from forge.session.models import SupervisorConfig

    sup_config = SupervisorConfig(
        resume_id=wiring.target,
        forge_root=wiring.source_state.forge_root or str(context.forge_root),
    )
    apply_supervisor_routing(
        sup_config,
        wiring.source_state,
        supervisor_proxy=wiring.supervisor_proxy,
        supervisor_direct=wiring.supervisor_direct,
        current_proxy_id=proxy_id,
        current_template=template,
        current_direct=direct,
        runtime=wiring.supervisor_runtime,
    )
    # Launch-time --cascade only flips the flag; the runtime hook escalates to the
    # frontier when no plan exists (see plan_check._needs_review).
    if wiring.cascade:
        sup_config.cascade = True
    apply_checker_options(
        sup_config,
        checker_model=wiring.checker_model,
        checker_provider=wiring.checker_provider,
        checker_effort=wiring.checker_effort,
    )
    if wiring.supervisor_effort is not None:
        sup_config.supervisor_effort = wiring.supervisor_effort
    lane = (
        lane_record_for_runtime(SUPERVISOR_CONSUMER, wiring.supervisor_runtime) if wiring.supervisor_runtime else None
    )
    context.store.update(timeout_s=5.0, mutate=lambda m: apply_supervisor_and_lane(m, sup_config, lane))
    return context.store.read()


def _run_incognito_cleanup(
    manager: SessionManager,
    manifest: SessionState,
    presenter: ClaudeIncognitoCleanupPresenter,
    *,
    expected_instance_id: str | None,
) -> None:
    """Delete the incognito session on exit; wraps ONLY the launch (never create)."""
    presenter.on_incognito_cleanup_start()
    try:
        if expected_instance_id is None:
            raise ForgeSessionError("Incognito cleanup has no captured instance identity; retained for inspection")
        manager.purge_session(
            manifest.name,
            force=True,
            forge_root=manifest.forge_root,
            expected_instance_id=expected_instance_id,
        )
        presenter.on_incognito_cleanup_ok()
    except ForgeSessionError as e:
        message = str(e)
        try:
            if (
                expected_instance_id is not None
                and manifest.forge_root is not None
                and manager.index_store.run_session_instance_txn(
                    manifest.name,
                    manifest.forge_root,
                    expected_instance_id=expected_instance_id,
                    callback=lambda: None,
                )
            ):
                # Initial refusal has no reserved inventory; require a fresh preview.
                command = shlex.join(
                    ["forge", "session", "purge", manifest.name, "--forge-root", manifest.forge_root, "--force"]
                )
                message += f"\nAfter resolving the refusal, review a new purge preview with: {command}"
        except Exception:
            logger.debug("Cannot verify incognito cleanup recovery ownership", exc_info=True)
        presenter.on_incognito_cleanup_warning(message)


def _update_manifest_best_effort(
    store: SessionStore,
    *,
    mutate: Callable[[SessionState], None],
    label: str,
) -> None:
    """Best-effort manifest write that must never block interactive launch."""
    if not store.exists():
        logger.debug("%s: session manifest missing; skipping", label)
        return
    try:
        store.update(timeout_s=5.0, mutate=mutate)
    except Exception:
        logger.debug("%s: manifest update failed", label, exc_info=True)


def _run_sidecar_claude_session(
    *,
    manifest: SessionState,
    store: SessionStore,
    session_id: str | None,
    resume_id: str | None,
    effective_template: str | None,
    runtime_base_url: str | None,
    context_limit: int,
    mounts: tuple[str, ...],
    image: str | None,
    fork_session: bool | None,
    system_prompt_file: str | None,
    name: str | None,
    extra_args: list[str] | None,
    client_effort_source: bool,
    proxy_id: str | None,
    worktree_path: Path,
    launch_root: Path,
    launch_started_at: datetime,
    env_vars: dict[str, str],
    active_runner: Callable[..., int],
    on_sidecar_launch: Callable[[ClaudeSidecarLaunch], None] | None,
    warnings: list[str],
    run_identity: RunIdentity,
    authority_attempt: AuthorityLaunchAttempt | None,
    routing_operation: str,
    on_routing_payload: Callable[[dict[str, Any]], None] | None,
    on_launch_ready: Callable[[ClaudeLaunchReady], None] | None,
) -> ClaudeSessionLaunchResult:
    if effective_template is None or runtime_base_url is None:
        raise ForgeOpError("Direct sessions are not supported with --sidecar")

    if proxy_id is None and runtime_base_url is not None:
        from forge.proxy.proxies import recover_proxy_id_from_base_url

        proxy_id = recover_proxy_id_from_base_url(runtime_base_url)

    from forge.sidecar import get_secrets_for_template, run_sidecar_session
    from forge.sidecar.container import (
        ContainerExistsError,
        parse_mounts,
        sidecar_route_policy_env,
    )
    from forge.sidecar.docker import is_docker_available

    if not is_docker_available():
        raise ForgeOpError("Docker is not available or not running")

    from forge.policy.semantic.identity import snapshot_supervisor_options
    from forge.runtime_config import get_runtime_config
    from forge.session.store import manifest_for_write
    from forge.sidecar.docker import require_sidecar_contract

    _runtime_config = get_runtime_config()
    sidecar_image = image or _runtime_config.sidecar_image
    supervisor = snapshot_supervisor_options(manifest)
    try:
        require_sidecar_contract(
            sidecar_image,
            schema_version=manifest_for_write(manifest)["schema_version"],
            reviewer=bool(supervisor and supervisor.active),
            reviewer_model=supervisor.supervisor_model if supervisor else None,
        )
    except ValueError as exc:
        raise ForgeOpError(str(exc)) from exc

    try:
        extra_mounts = parse_mounts(mounts) if mounts else []
    except ValueError as e:
        raise ForgeOpError(str(e)) from e

    host_launch_root = launch_root.resolve()
    host_forge_root = Path(manifest.forge_root).resolve() if manifest.forge_root else host_launch_root
    claude_dir = launch_root / ".claude"
    forge_dir = host_forge_root / ".forge"
    sidecar_home = forge_dir / "sidecar-home"
    from forge.core.paths import get_forge_home

    host_pending_work = get_forge_home() / "pending-work"
    claude_dir.mkdir(parents=True, exist_ok=True)
    forge_dir.mkdir(parents=True, exist_ok=True)
    sidecar_home.mkdir(parents=True, exist_ok=True)
    host_pending_work.mkdir(parents=True, exist_ok=True)
    _stage_sidecar_hook_settings(sidecar_home)
    sidecar_prompt_file, prompt_mounts = _prepare_sidecar_prompt_file(
        worktree_path=launch_root,
        system_prompt_file=system_prompt_file,
    )
    standard_mounts = [
        (str(claude_dir), "/workspace/.claude", "rw"),
        (str(forge_dir), "/workspace/.forge", "rw"),
        (str(sidecar_home), "/root/.claude", "rw"),
        (str(host_pending_work), "/root/.forge/pending-work", "rw"),
    ]
    all_mounts = standard_mounts + prompt_mounts + extra_mounts
    claude_args = build_claude_args(
        session_id=session_id,
        resume_id=resume_id,
        fork_session=bool(fork_session),
        name=name,
        model=None,
        system_prompt_file=sidecar_prompt_file,
        extra_args=extra_args,
    )

    secrets = get_secrets_for_template(effective_template)
    container_env = {**env_vars, **secrets}
    # Host paths in launcher-owned env are not meaningful inside the container.
    # Hooks operate on the project mount, while deferred-work markers retain the
    # host worktree and Forge root separately so the host CLI can drain them after
    # the container exits, including root-level worktrees whose manifest root is
    # outside the checkout.
    container_env[FORGE_FORGE_ROOT_VAR] = "/workspace"
    container_env[FORGE_SIDECAR_HOST_FORGE_ROOT_VAR] = str(host_forge_root)
    container_env[FORGE_SIDECAR_HOST_WORKTREE_PATH_VAR] = str(host_launch_root)
    if client_effort_source:
        apply_forge_effort_source_header(container_env, client=True)

    routing_proxy_id = proxy_id
    if "LITELLM_BASE_URL" not in container_env:
        try:
            from forge.config.loader import load_proxy_instance_config
            from forge.proxy.proxies import ProxyRegistryStore as _Store
            from forge.proxy.proxies import resolve_proxy_optional

            _resolved_pid = proxy_id
            if not _resolved_pid and effective_template:
                _registry = _Store().read()
                _resolved = resolve_proxy_optional(_registry, effective_template)
                if _resolved:
                    _resolved_pid = _resolved.proxy_id

            if _resolved_pid:
                routing_proxy_id = _resolved_pid
                _pcfg = load_proxy_instance_config(_resolved_pid)
                if _pcfg and _pcfg.upstream_base_url:
                    container_env["LITELLM_BASE_URL"] = _pcfg.upstream_base_url
        except Exception:
            pass

    _omit_interactive_key = _runtime_config.interactive_anthropic_api_key == "omit"
    if _omit_interactive_key:
        container_env["FORGE_OMIT_INTERACTIVE_KEY"] = "1"

    if _omit_interactive_key:
        _sidecar_key = InteractiveApiKeyDecision(available=False, source="omitted_by_config")
    else:
        _has_container_key = bool(container_env.get("ANTHROPIC_API_KEY"))
        _sidecar_key = InteractiveApiKeyDecision(
            available=_has_container_key,
            source="env" if _has_container_key else "none",
        )
    _sidecar_cost_baseline = read_proxy_cost_baseline(runtime_base_url)
    if on_launch_ready is not None:
        route_policy_env = sidecar_route_policy_env(template=effective_template, proxy_id=proxy_id)
        on_launch_ready(
            ClaudeLaunchReady(
                session=manifest.name,
                operation=routing_operation,
                incognito=manifest.is_incognito,
                forge_root=manifest.forge_root,
                template=effective_template,
                proxy_id=proxy_id,
                model_route=manifest.intent.launch.model_route if manifest.intent.launch else None,
                direct_model=manifest.intent.launch.direct_model if manifest.intent.launch else None,
                runtime=_sidecar_cost_baseline.runtime if _sidecar_cost_baseline else None,
                auto_mode_classifier_model=(
                    predict_auto_mode_classifier_model({**container_env, **route_policy_env}, claude_args=extra_args)
                    if route_policy_env.get(FORGE_AUTO_MODE_SERVER_MANAGED_VAR)
                    else None
                ),
            )
        )
    record_launch_confirmed(
        store,
        routing_mode="proxy",
        proxy_id=proxy_id,
        base_url=runtime_base_url,
        decision=_sidecar_key,
        proxy_cost_baseline_micros=(_sidecar_cost_baseline.cost_micros if _sidecar_cost_baseline else None),
        proxy_cost_baseline_started_at=(_sidecar_cost_baseline.started_at if _sidecar_cost_baseline else None),
    )

    if on_sidecar_launch is not None:
        on_sidecar_launch(_build_sidecar_launch_payload(sidecar_image, proxy_id))

    _update_manifest_best_effort(
        store,
        mutate=lambda m: setattr(m.confirmed, "is_sandboxed", True),
        label="sidecar sandbox confirmation",
    )

    routing_payload = build_claude_routing_payload(
        manifest,
        effective_template=effective_template,
        runtime_base_url=runtime_base_url,
        proxy_id=routing_proxy_id,
    )
    if on_routing_payload is not None:
        on_routing_payload(routing_payload)
    commit_launch_routing(
        store=store,
        state=manifest,
        root=run_identity,
        operation=routing_operation,
        payload=routing_payload,
        authority_attempt=authority_attempt,
    )

    try:

        def runner() -> int:
            from forge.session.workers import (
                SESSION_INSTANCE_ENV,
                SIDECAR_LEASE_ENV,
                SIDECAR_LEASE_MOUNT,
                sidecar_session_lease,
            )

            with sidecar_session_lease(
                host_forge_root, manifest.name, expected_instance_id=container_env[SESSION_INSTANCE_ENV]
            ) as lease_path:
                return run_sidecar_session(
                    image=sidecar_image,
                    template=effective_template,
                    session_name=manifest.name,
                    project_dir=launch_root,
                    proxy_id=proxy_id,
                    extra_mounts=all_mounts + [(str(lease_path.parent), SIDECAR_LEASE_MOUNT, "ro")],
                    context_limit=context_limit,
                    env_vars={
                        **container_env,
                        SIDECAR_LEASE_ENV: f"{SIDECAR_LEASE_MOUNT}/{lease_path.name}",
                    },
                    claude_args=claude_args,
                    run_identity=run_identity,
                )

        if authority_attempt is not None:
            sidecar_exit = runner()
        else:
            sidecar_exit = active_runner(
                session_name=manifest.name,
                worktree_path=worktree_path,
                launch_mode=LAUNCH_MODE_SIDECAR,
                forge_root=manifest.forge_root,
                claude_session_id=session_id,
                runner=runner,
            )
    except ContainerExistsError as e:
        _update_manifest_best_effort(
            store,
            mutate=lambda m: setattr(m.confirmed, "is_sandboxed", False),
            label="sidecar sandbox rollback",
        )
        raise ForgeOpError(str(e)) from e
    except Exception:
        _update_manifest_best_effort(
            store,
            mutate=lambda m: setattr(m.confirmed, "is_sandboxed", False),
            label="sidecar sandbox rollback",
        )
        raise

    return ClaudeSessionLaunchResult(
        exit_code=sidecar_exit,
        session=manifest.name,
        manifest=manifest,
        worktree_path=str(worktree_path),
        warnings=tuple(warnings),
        operation_started_at=launch_started_at,
        routing_mode="proxy",
        proxy_id=proxy_id,
        base_url=runtime_base_url,
        is_sandboxed=True,
        claude_project_root=str(launch_root),
        store_exists=store.exists(),
    )


def _stage_sidecar_hook_settings(sidecar_home: Path) -> Path:
    """Replace the Forge-owned sidecar user settings for the next launch."""
    from forge.install.preset import get_sidecar_hook_settings

    settings_path = sidecar_home / "settings.json"
    content = json.dumps(get_sidecar_hook_settings(), indent=2) + "\n"
    atomic_write_text(settings_path, content, mode=0o600)
    return settings_path


def _apply_proxy_model_route_env(
    env_vars: dict[str, str],
    *,
    model_route: ModelRouteIntent | None,
    direct_model: str | None,
) -> str | None:
    """Project a durable proxy route into Claude Code's model environment."""
    if model_route is None or model_route.kind != "proxy":
        return None

    selected_tier = model_route.selected_tier
    env_vars["ANTHROPIC_MODEL"] = selected_tier
    # Route transitions reserve ``direct_model`` for Claude requests. Other
    # models must travel through the selected tier's Claude Code alias so the
    # proxy receives the canonical alternative key instead of the tier name.
    if direct_model is None:
        env_vars[f"ANTHROPIC_DEFAULT_{selected_tier.upper()}_MODEL"] = model_route.requested_model
        return selected_tier
    return None


def _run_host_claude_session(
    *,
    manifest: SessionState,
    store: SessionStore,
    session_id: str | None,
    resume_id: str | None,
    effective_template: str | None,
    runtime_base_url: str | None,
    proxy_id: str | None,
    fork_session: bool | None,
    system_prompt_file: str | None,
    name: str | None,
    extra_args: list[str] | None,
    client_effort_source: bool,
    worktree_path: Path,
    launch_root: Path,
    launch_started_at: datetime,
    env_vars: dict[str, str],
    unset_env_vars: list[str],
    active_runner: Callable[..., int],
    invoke: Callable[..., int],
    warnings: list[str],
    run_identity: RunIdentity,
    authority_attempt: AuthorityLaunchAttempt | None,
    routing_operation: str,
    on_routing_payload: Callable[[dict[str, Any]], None] | None,
    on_launch_ready: Callable[[ClaudeLaunchReady], None] | None,
) -> ClaudeSessionLaunchResult:
    _update_manifest_best_effort(
        store,
        mutate=lambda m: setattr(m.confirmed, "is_sandboxed", False),
        label="host sandbox confirmation",
    )

    if proxy_id is None and runtime_base_url is not None:
        from forge.proxy.proxies import recover_proxy_id_from_base_url

        proxy_id = recover_proxy_id_from_base_url(runtime_base_url)

    applied_direct_model = None
    if runtime_base_url is None:
        effective_direct_model = manifest.intent.launch.direct_model if manifest.intent.launch else None
        if effective_direct_model:
            error = apply_direct_model_env(env_vars, effective_direct_model)
            if error:
                raise ForgeOpError(error)
            applied_direct_model = resolve_direct_model_pin(effective_direct_model)
        else:
            from forge.runtime_config import get_default_direct_model

            try:
                applied_direct_model = resolve_default_direct_model_pin(get_default_direct_model())
            except ValueError as e:
                raise ForgeOpError(str(e)) from e
            if applied_direct_model is not None:
                env_vars.update(applied_direct_model.env())
    elif manifest.intent.launch and manifest.intent.launch.direct_model and proxy_id:
        application = _apply_direct_model_env_if_supported(env_vars, proxy_id, manifest.intent.launch.direct_model)
        if application.error:
            raise ForgeOpError(application.error)
        applied_direct_model = application.pin
    projected_model_tier = None
    if runtime_base_url is not None and manifest.intent.launch:
        # The route tier controls Claude Code's proxy-facing selector. Non-Claude
        # alternatives also need their canonical request projected through that
        # tier so the proxy can reproduce the planner's exact selection.
        projected_model_tier = _apply_proxy_model_route_env(
            env_vars,
            model_route=manifest.intent.launch.model_route,
            direct_model=manifest.intent.launch.direct_model,
        )

    routing_mode = _routing_mode_for(runtime_base_url, proxy_id)
    _proxy_cost_baseline = read_proxy_cost_baseline(runtime_base_url)
    if on_launch_ready is not None:
        on_launch_ready(
            ClaudeLaunchReady(
                session=manifest.name,
                operation=routing_operation,
                incognito=manifest.is_incognito,
                forge_root=manifest.forge_root,
                template=effective_template,
                proxy_id=proxy_id,
                model_route=manifest.intent.launch.model_route if manifest.intent.launch else None,
                direct_model=manifest.intent.launch.direct_model if manifest.intent.launch else None,
                runtime=_proxy_cost_baseline.runtime if _proxy_cost_baseline else None,
                auto_mode_classifier_model=predict_launch_auto_mode_classifier_model(
                    env_vars, unset_env_vars, claude_args=extra_args
                ),
            )
        )
    record_launch_confirmed(
        store,
        routing_mode=routing_mode,
        proxy_id=proxy_id,
        base_url=runtime_base_url,
        decision=compute_interactive_api_key_decision(interactive=True),
        proxy_cost_baseline_micros=(_proxy_cost_baseline.cost_micros if _proxy_cost_baseline else None),
        proxy_cost_baseline_started_at=(_proxy_cost_baseline.started_at if _proxy_cost_baseline else None),
    )

    invoke_kwargs: dict[str, Any] = {
        "session_id": session_id,
        "resume_id": resume_id,
        "name": name,
        "model": None,
        "system_prompt_file": system_prompt_file,
        "env_vars": env_vars,
        "unset_env_vars": unset_env_vars,
        "extra_args": extra_args,
        "cwd": str(launch_root),
        "run_identity": run_identity,
    }
    if fork_session is not None:
        invoke_kwargs["fork_session"] = fork_session
    if projected_model_tier is not None:
        invoke_kwargs["projected_model_tier"] = projected_model_tier
    if client_effort_source:
        invoke_kwargs["client_effort_source"] = True

    routing_payload = build_claude_routing_payload(
        manifest,
        effective_template=effective_template,
        runtime_base_url=runtime_base_url,
        proxy_id=proxy_id,
        applied_direct_model=applied_direct_model,
    )
    if on_routing_payload is not None:
        on_routing_payload(routing_payload)
    commit_launch_routing(
        store=store,
        state=manifest,
        root=run_identity,
        operation=routing_operation,
        payload=routing_payload,
        authority_attempt=authority_attempt,
    )

    def runner() -> int:
        return invoke(**invoke_kwargs)

    if authority_attempt is not None:
        exit_code = runner()
    else:
        exit_code = active_runner(
            session_name=manifest.name,
            worktree_path=worktree_path,
            launch_mode=LAUNCH_MODE_HOST,
            forge_root=manifest.forge_root,
            claude_session_id=session_id,
            runner=runner,
        )
    if exit_code == 0 and fork_session is False:
        _infer_launch_confirmation(store=store, manifest=manifest, session_id=resume_id or session_id)

    return ClaudeSessionLaunchResult(
        exit_code=exit_code,
        session=manifest.name,
        manifest=manifest,
        worktree_path=str(worktree_path),
        warnings=tuple(warnings),
        operation_started_at=launch_started_at,
        routing_mode=routing_mode,
        proxy_id=proxy_id,
        base_url=runtime_base_url,
        is_sandboxed=False,
        claude_project_root=str(launch_root),
        store_exists=store.exists(),
    )


def _build_sidecar_launch_payload(
    sidecar_image: str,
    proxy_id: str | None,
    *,
    warnings: tuple[str, ...] = (),
) -> ClaudeSidecarLaunch:
    intercept_mode: str | None = None
    audit_path: Path | None = None
    if proxy_id:
        try:
            from forge.config.loader import load_proxy_instance_config

            _icfg = load_proxy_instance_config(proxy_id)
            if _icfg is not None:
                intercept_mode = _icfg.intercept.mode
                if _icfg.intercept.mode != "passthrough":
                    from forge.core.paths import get_forge_home

                    audit_path = get_forge_home() / "audit"
        except Exception:
            logger.debug("sidecar intercept preflight failed", exc_info=True)
    return ClaudeSidecarLaunch(
        image=sidecar_image,
        proxy_id=proxy_id,
        intercept_mode=intercept_mode,
        audit_path=audit_path,
        warnings=warnings,
    )
