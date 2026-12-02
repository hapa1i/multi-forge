"""Codex-runtime session ops (codex_frontend Phase 2).

Command-core (UI-agnostic) implementations behind ``forge session start --runtime codex
--resume-from <parent>`` and ``forge session resume <codex-session> --task ...``. Where
:func:`~forge.core.ops.codex_bridge.bridge_session_to_codex` is a stateless hop (no
manifest), these ops wrap it in a real Forge session lifecycle:

- a manifest with ``intent.launch.runtime = "codex"`` and a ``Derivation`` mirroring
  the Claude resume shape, so the transfer snapshot is GC-protected;
- hook-free ``confirmed.codex`` facts (``thread_id`` from the stream, rollout path by
  filesystem discovery, the preflight's secret-free auth posture) -- Codex hooks fire
  only from trust-enrolled homes, so the CLI records what hooks would have;
- continuation via ``codex exec resume <thread_id>`` (cross-CWD; probe stage 60/61).

``confirmed.launch`` is deliberately never written for Codex sessions: its fields (and
the status-line ``launch`` segment) describe the ANTHROPIC key posture of interactive
Claude, so ``direct + key:none`` would misread an authenticated Codex run.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Literal

from forge.core.invoker import (
    Attribution,
    CodexHeadlessInvoker,
    HeadlessResult,
    prepare_codex_request,
)
from forge.core.invoker.codex import CodexSandbox
from forge.core.ops.codex_bridge import _temporary_run_env, bridge_session_to_codex
from forge.core.ops.codex_thread_index import sync_codex_thread_to_index
from forge.core.ops.context import ExecutionContext
from forge.core.ops.gc import referenced_transfer_context_paths
from forge.core.ops.session import ForgeOpError
from forge.core.reactive.env import FORGE_AUTHORITY_MARKER_VAR, new_root_run_identity
from forge.core.runtime.codex_preflight import (
    CodexPreflight,
    CodexPreflightError,
    assert_codex_ready,
)
from forge.core.runtime.codex_proxy_launch import (
    CodexProxyLaunch,
    foreign_direct_codex_model,
    resolve_codex_proxy_launch,
)
from forge.core.runtime.codex_rollouts import find_rollout_path
from forge.core.runtime.launch_args import RuntimeLaunchArgs
from forge.core.state import now_iso
from forge.core.state.exceptions import StateCorruptedError, StateUnreadableError
from forge.session import (
    ForgeSessionError,
    IndexStore,
    SessionManager,
    SessionNotFoundError,
    SessionState,
)
from forge.session.codex_handoff import (
    clear_pending_context,
    pending_context_path,
    read_receipt,
)
from forge.session.exceptions import (
    ManifestChangedError,
    SessionExistsError,
    SessionFileNotFoundError,
    SessionWorktreeMissingError,
)
from forge.session.launchability import require_session_worktree
from forge.session.models import (
    AuthorityIntent,
    CodexConfirmed,
    CodexProxyExit,
    Derivation,
    RouteCommitConfirmed,
    SessionIndexEntry,
    inherited_authority,
    session_runtime,
)
from forge.session.prev_sessions import child_notes_path, child_path
from forge.session.store import SessionStore
from forge.session.transfer import parse_transfer_context_strategy
from forge.session.validation import validate_name

from .codex_replay import record_proxy_exit, replay_snapshot
from .session_authority_launch import authority_launch_transaction, require_launch_args
from .session_routing import (
    build_codex_proxy_routing_payload,
    build_runtime_native_routing_payload,
    commit_launch_routing,
    require_matching_codex_route,
)

logger = logging.getLogger(__name__)

ROLLOUT_SOURCE_DISCOVERED = "discovered_by_thread_id"
ROLLOUT_SOURCE_SESSION_START = "session_start_hook"

CODEX_RUNTIME = "codex"

# confirmed.codex.context_delivery values (CLI-written at post-turn reconciliation).
CONTEXT_DELIVERY_INITIAL = "initial_message"
CONTEXT_DELIVERY_HOOK = "session_start_hook"
CONTEXT_DELIVERY_UNDELIVERED = "hook_undelivered"

ContextDeliveryMode = Literal["initial-message", "hook"]

# Knowable-negative hook seams: hook delivery cannot work, so fail before any state
# exists. "enrollment_gated" proceeds -- enrollment itself is unverifiable pre-turn
# (the trusted_hash is not computable); the receipt reconciliation is the truth.
_HOOK_INCAPABLE_SEAMS = ("disabled", "unknown", "managed_suppressed", "untrusted")


@dataclass(frozen=True)
class CodexSessionStartResult:
    """Outcome of ``start_codex_session`` (session created; Codex ran once)."""

    session: str
    parent: str
    transfer_path: Path
    root_run_id: str
    codex: HeadlessResult
    curation_ran: bool
    thread_id: str | None
    rollout_path: str | None
    worktree_path: str | None
    context_delivery: str = CONTEXT_DELIVERY_INITIAL
    warnings: tuple[str, ...] = ()
    proxy_launch: CodexProxyLaunch | None = None


@dataclass(frozen=True)
class CodexSessionResumeResult:
    """Outcome of ``continue_codex_session`` (one more turn on the same thread)."""

    session: str
    thread_id: str
    root_run_id: str
    codex: HeadlessResult
    rollout_path: str | None
    warnings: tuple[str, ...] = ()
    proxy_launch: CodexProxyLaunch | None = None


def resolve_codex_session(
    manager: SessionManager, name: str, *, forge_root: Path | None
) -> tuple[SessionIndexEntry, SessionState]:
    """Resolve a Codex session by name: current project first, then unscoped.

    Codex resume is cross-CWD by design (probe stage 60), so a scoped miss falls back
    to the global index. Raises ``ForgeOpError`` when the session is missing or not a
    Codex session. Shared by the headless ``continue_codex_session`` and the
    interactive ``reattach_codex_session`` so their refusal messages cannot drift.
    """
    lookup_forge_root = str(forge_root) if forge_root else None
    try:
        entry = manager.get_session_entry(name, forge_root=lookup_forge_root)
        state = manager.get_session(name, forge_root=lookup_forge_root)
    except SessionNotFoundError as e:
        if lookup_forge_root is None:
            raise ForgeOpError(f"Session '{name}' not found: {e}") from e
        # A scoped miss is cross-CWD-legitimate for Codex (probe stage 60): retry unscoped.
        try:
            entry = manager.get_session_entry(name, forge_root=None)
            state = manager.get_session(name, forge_root=None)
        except SessionNotFoundError as fallback:
            raise ForgeOpError(f"Session '{name}' not found: {fallback}") from fallback
        except (StateCorruptedError, StateUnreadableError):
            raise  # corrupt manifest/index -> top-level reset handler
        except ForgeSessionError as fallback:
            # A corrupt/invalid manifest is NOT a missing session: surface it as such so
            # the user repairs or deletes it, rather than seeing a misleading "not found".
            raise ForgeOpError(
                f"Session '{name}' could not be read (manifest may be corrupt): {fallback}"
            ) from fallback
    except (StateCorruptedError, StateUnreadableError):
        raise  # corrupt manifest/index -> top-level reset handler
    except ForgeSessionError as e:
        # Same distinction on the scoped read: a non-not-found error is corruption, not absence.
        raise ForgeOpError(f"Session '{name}' could not be read (manifest may be corrupt): {e}") from e

    if session_runtime(state) != CODEX_RUNTIME:
        raise ForgeOpError(f"Session '{name}' is not a Codex session (runtime={session_runtime(state)!r}).")
    worktree_path = state.worktree.path if state.worktree is not None else entry.worktree_path
    try:
        require_session_worktree(name, worktree_path, action="resume")
    except ForgeSessionError as e:
        raise ForgeOpError(str(e)) from e
    from forge.core.reactive.reviewer_runtime import preflight_host_supervisor

    try:
        preflight_host_supervisor(state)
    except ValueError as exc:
        raise ForgeOpError(str(exc)) from exc
    return entry, state


def require_codex_thread_id(state: SessionState, name: str) -> str:
    """Return the recorded thread_id, or raise with the delete-and-retry guidance."""
    codex_state = state.confirmed.codex
    if codex_state is None or not codex_state.thread_id:
        raise ForgeOpError(
            f"Session '{name}' has no recorded Codex thread_id (its first turn never started a thread). "
            f"Run 'forge session delete {name}' and start it again."
        )
    return codex_state.thread_id


def check_codex_proxy_start_name(
    manager: SessionManager, ctx: ExecutionContext, name: str, *, create_worktree: bool
) -> None:
    """Refuse an occupied name before resolving a template can start a listener."""
    assert ctx.forge_root is not None
    root = str(ctx.forge_root)
    try:
        validate_name(name)
        # Nested managed worktrees publish into the new checkout. An unindexed
        # manifest in the launching project is a collision only for an in-place birth.
        if create_worktree and ctx.project_root in ctx.forge_root.parents:
            occupied = manager.index_store.live_session_exists(name, forge_root=root)
        else:
            occupied = SessionStore(root, name).exists()
        if occupied:
            raise SessionExistsError(name)
    except ForgeSessionError as exc:
        raise ForgeOpError(str(exc)) from exc


def require_direct_codex_model(launch_args: RuntimeLaunchArgs, *, resuming: str | None = None) -> None:
    """Refuse another provider's catalog model before any session write or paid curation call."""
    foreign = foreign_direct_codex_model(launch_args.runtime_argv("codex"))
    if foreign is None:
        return
    route = f"--proxy {foreign.proxy_name}" if foreign.proxy_name else "--proxy <id-or-template> for a proxy serving it"
    if resuming is None:
        position = " before '--'" if launch_args.passthrough else ""
        fix = f"Add {route}{position}."
    else:
        fix = (
            f"Session '{resuming}' has no proxy, and its route is fixed at creation. "
            f"Start a new session with {route}."
        )
    if "/" in foreign.model and foreign.proxy_slug and foreign.proxy_slug != foreign.model:
        if foreign.proxy_name:
            fix += f" Replace {foreign.model!r} with {foreign.proxy_slug!r} in your model option."
        else:
            fix += f" For OpenRouter, use {foreign.proxy_slug!r} in your model option."
    raise ForgeOpError(
        f"{foreign.model} resolves to {foreign.reference}, but a direct Codex session reaches OpenAI only. {fix}"
    )


def codex_start_preflight(
    proxy_name: str | None, launch_args: RuntimeLaunchArgs
) -> tuple[CodexPreflight, CodexProxyLaunch | None]:
    if proxy_name is None:
        require_direct_codex_model(launch_args)
    try:
        if proxy_name is None:
            return assert_codex_ready(), None
        return resolve_codex_proxy_launch(proxy_name=proxy_name, extra_args=launch_args.runtime_argv("codex"))
    except (CodexPreflightError, ValueError) as exc:
        raise ForgeOpError(f"Codex runtime not ready: {exc}") from exc


def codex_resume_preflight(
    state: SessionState, entry: SessionIndexEntry, instance_id: str, launch_args: RuntimeLaunchArgs
) -> tuple[CodexPreflight, CodexProxyLaunch | None]:
    if state.intent.proxy is None:
        require_direct_codex_model(launch_args, resuming=state.name)
        return codex_start_preflight(None, launch_args)
    replay, baseline = replay_snapshot(state, entry.forge_root or entry.worktree_path, instance_id)
    try:
        pf, launch = resolve_codex_proxy_launch(
            binding=state.intent.proxy, extra_args=launch_args.runtime_argv("codex"), replay=replay
        )
        return pf, replace(launch, usage_baseline=baseline)
    except (CodexPreflightError, ValueError) as exc:
        raise ForgeOpError(f"Cannot resume Codex session '{state.name}': {exc}") from exc


def require_current_codex_route(store: SessionStore, state: SessionState) -> None:
    """A second resume can finish between the initial read and the launch reservation."""
    require_matching_codex_route(store.read(), state)


def start_codex_session(
    *,
    ctx: ExecutionContext,
    name: str,
    parent: str,
    task: str,
    strategy: str = "ai-curated",
    depth: int = 1,
    sandbox: CodexSandbox = "workspace-write",
    proxy_name: str | None = None,
    create_worktree: bool = False,
    branch: str | None = None,
    timeout_seconds: int = 600,
    context_delivery: ContextDeliveryMode = "initial-message",
    authority: AuthorityIntent | None = None,
    authority_explicit: bool = False,
    launch_args: RuntimeLaunchArgs | None = None,
    announce_proxy: Callable[[CodexProxyLaunch], None] | None = None,
) -> CodexSessionStartResult:
    """Create a Codex-runtime session derived from ``parent`` and run its first turn.

    Ordering puts the expensive/irreversible work last: validate (strategy, parent,
    preflight) before creating any state, then create the session, then run the
    bridge with the REAL session name as the transfer child key (the snapshot lands
    in ``Derivation.context_file`` and is GC-protected -- no synthetic children on
    this path).

    A failed Codex *turn* keeps the session (its outcome is on ``result.codex``,
    mirroring the bridge stance). Explicit deletion during the turn remains terminal
    and returns the completed result with a warning. Unexpected failures before route
    projection compensate the created state; once projection succeeds, child and
    post-child failures retain the session, snapshot, and worktree for inspection.
    """
    forge_root = ctx.forge_root
    if forge_root is None:
        raise ForgeOpError("Not inside a Forge project (no .forge/ directory found).")

    try:
        parse_transfer_context_strategy(strategy)
    except ValueError as e:
        raise ForgeOpError(str(e)) from e

    if context_delivery not in ("initial-message", "hook"):
        raise ForgeOpError(f"Unknown context delivery '{context_delivery}' (valid: initial-message, hook).")

    manager = SessionManager()
    try:
        parent_entry = manager.get_session_entry(parent, forge_root=str(forge_root))
        parent_state = manager.get_session(parent, forge_root=str(forge_root))
        parent_worktree = (
            parent_state.worktree.path if parent_state.worktree is not None else parent_entry.worktree_path
        )
        require_session_worktree(parent, parent_worktree, action="resume")
    except (StateCorruptedError, StateUnreadableError):
        raise  # corrupt parent manifest/index -> top-level reset handler
    except SessionWorktreeMissingError as e:
        raise ForgeOpError(str(e)) from e
    except ForgeSessionError as e:
        raise ForgeOpError(f"Parent session '{parent}' not found: {e}") from e
    launch_args = require_launch_args(
        launch_args,
        runtime="codex",
        authority=(authority if authority_explicit else inherited_authority(parent_state.intent.authority)),
    )

    if proxy_name is not None:
        check_codex_proxy_start_name(manager, ctx, name, create_worktree=create_worktree)
    preflight, proxy_launch = codex_start_preflight(proxy_name, launch_args)
    if proxy_launch is not None and announce_proxy is not None:
        announce_proxy(proxy_launch)

    if context_delivery == "hook" and preflight.hook_seam in _HOOK_INCAPABLE_SEAMS:
        raise ForgeOpError(
            f"--context-delivery hook needs a hook-capable Codex install "
            f"(hook seam: {preflight.hook_seam}). Fix the Codex hook configuration "
            f"or use the default initial-message delivery."
        )

    created_instances: list[str] = []
    try:
        state = manager.start_session(
            name,
            create_worktree=create_worktree,
            branch=branch,
            direct=proxy_launch is None,
            proxy_id=proxy_launch.proxy_id if proxy_launch else None,
            proxy_template=proxy_launch.template if proxy_launch else None,
            proxy_base_url=proxy_launch.base_url if proxy_launch else None,
            runtime=CODEX_RUNTIME,
            parent_session=parent,
            authority=authority,
            authority_explicit=authority_explicit,
            instance_sink=created_instances.append,
        )
    except (StateCorruptedError, StateUnreadableError):
        raise  # corrupt manifest/index -> top-level reset handler
    except ForgeSessionError as e:
        raise ForgeOpError(str(e)) from e
    if not created_instances:
        raise ForgeOpError("Created Codex session has no captured instance identity; inspect it before cleanup.")
    instance_id = created_instances[0]

    # The child session's indexed forge_root is where GC resolves its relative
    # context_file. It equals ctx.forge_root except for nested Forge projects in a
    # new worktree (manager remaps those). Read it from the returned state, NOT an
    # unscoped index lookup -- names are project-scoped, so a same-named session in
    # another project would make strict resolution raise AmbiguousSessionError and
    # strand the session we just created.
    child_forge_root = Path(state.forge_root) if state.forge_root else forge_root
    output_root = child_forge_root if child_forge_root != forge_root else None
    transfer_root = output_root if output_root is not None else forge_root

    warnings: list[str] = []
    try:
        from forge.session.workers import session_worker_lease

        with session_worker_lease(
            str(child_forge_root),
            name,
            expected_instance_id=instance_id,
            label="prepare-codex-snapshot",
            index_store=manager.index_store,
        ):
            _clear_stale_child_snapshot(transfer_root, parent, name, warnings)
    except Exception:
        # Nothing of ours is on disk yet: remove only the session. A referenced
        # pre-existing snapshot is another session's property -- never delete it.
        _rollback_created_session(
            manager,
            name,
            forge_root=str(child_forge_root),
            delete_branch=create_worktree,
            expected_instance_id=instance_id,
        )
        raise

    routing_projected = False

    def _mark_routing_projected() -> None:
        nonlocal routing_projected
        routing_projected = True

    try:
        return _run_first_codex_turn(
            ctx=ctx,
            manager=manager,
            state=state,
            name=name,
            parent=parent,
            parent_entry_forge_root=parent_entry.forge_root or parent_entry.worktree_path,
            parent_project_root=parent_entry.project_root,
            task=task,
            strategy=strategy,
            depth=depth,
            sandbox=sandbox,
            timeout_seconds=timeout_seconds,
            preflight=preflight,
            proxy_launch=proxy_launch,
            child_forge_root=child_forge_root,
            output_root=output_root,
            warnings=warnings,
            context_delivery=context_delivery,
            on_routing_projected=_mark_routing_projected,
            launch_args=launch_args,
            expected_instance_id=instance_id,
        )
    except Exception:
        if routing_projected:
            # Hook delivery is one-shot even when the child boundary raises. Keep
            # every durable launch artifact, but never let an undelivered start
            # context leak into a later resume turn.
            if context_delivery == "hook":

                def clear_staged_context() -> None:
                    clear_pending_context(SessionStore(str(child_forge_root), name).session_dir)

                manager.index_store.run_session_instance_txn(
                    name,
                    str(child_forge_root),
                    expected_instance_id=instance_id,
                    callback=clear_staged_context,
                )
            raise

        # Past the guard, any snapshot at this key was written by this run.
        _rollback_created_session(
            manager,
            name,
            forge_root=str(child_forge_root),
            snapshot=child_path(transfer_root, parent, name),
            notes=child_notes_path(transfer_root, parent, name),
            delete_branch=create_worktree,
            expected_instance_id=instance_id,
        )
        raise


def _run_first_codex_turn(
    *,
    ctx: ExecutionContext,
    manager: SessionManager,
    state: SessionState,
    name: str,
    parent: str,
    parent_entry_forge_root: str | None,
    parent_project_root: str | None,
    task: str,
    strategy: str,
    depth: int,
    sandbox: CodexSandbox,
    timeout_seconds: int,
    preflight: CodexPreflight,
    proxy_launch: CodexProxyLaunch | None,
    child_forge_root: Path,
    output_root: Path | None,
    warnings: list[str],
    context_delivery: ContextDeliveryMode,
    on_routing_projected: Callable[[], None],
    launch_args: RuntimeLaunchArgs,
    expected_instance_id: str,
) -> CodexSessionStartResult:
    """The post-creation half of ``start_codex_session`` (the caller owns rollback)."""
    store = manager.get_session_store(name, forge_root=str(child_forge_root))
    staged_context_path = pending_context_path(store.session_dir) if context_delivery == "hook" else None

    cwd = state.worktree.path if state.worktree else str(ctx.cwd)
    root = new_root_run_identity()
    with authority_launch_transaction(
        store=store,
        launch_args=launch_args,
        root=root,
        operation="start",
        launch_mode="host",
        worktree_path=Path(cwd),
        codex_preflight=preflight,
        codex_proxy_launch=proxy_launch,
        expected_instance_id=expected_instance_id,
    ) as authority_attempt:
        routing_payload = (
            build_codex_proxy_routing_payload(proxy_launch, expected_instance_id)
            if proxy_launch
            else build_runtime_native_routing_payload()
        )

        def commit_routing_before_invoke() -> None:
            commit_launch_routing(
                store=store,
                state=state,
                root=root,
                operation="start",
                payload=routing_payload,
                authority_attempt=authority_attempt,
            )
            on_routing_projected()

        bridge = bridge_session_to_codex(
            ctx=ctx,
            parent=parent,
            task=task,
            cwd=cwd,
            strategy=strategy,
            sandbox=sandbox,
            depth=depth,
            session=name,
            timeout_seconds=timeout_seconds,
            child=name,
            preflight=preflight,
            proxy_launch=proxy_launch,
            output_root=output_root,
            staged_context_path=staged_context_path,
            run_identity=root,
            authority_marker=(authority_attempt.marker if authority_attempt is not None else None),
            expected_instance_id=expected_instance_id,
            before_invoke=commit_routing_before_invoke,
            extra_args=launch_args.runtime_argv("codex"),
        )
        if authority_attempt is not None:
            authority_attempt.complete(bridge.codex.returncode)

    delivery_fact = CONTEXT_DELIVERY_INITIAL
    effective_thread_id = bridge.thread_id
    hook_rollout: str | None = None
    if context_delivery == "hook":
        delivery_fact = CONTEXT_DELIVERY_UNDELIVERED

        def reconcile_receipt() -> None:
            nonlocal delivery_fact, effective_thread_id, hook_rollout
            delivery_fact, effective_thread_id, hook_rollout = _reconcile_hook_delivery(
                session_dir=store.session_dir,
                thread_id=bridge.thread_id,
                warnings=warnings,
            )

        manager.index_store.run_session_instance_txn(
            name,
            str(store.forge_root),
            expected_instance_id=expected_instance_id,
            callback=reconcile_receipt,
        )

    if hook_rollout is not None:
        rollout_path: str | None = hook_rollout
        rollout_source: str | None = ROLLOUT_SOURCE_SESSION_START
    else:
        rollout = find_rollout_path(effective_thread_id) if effective_thread_id else None
        rollout_path = str(rollout) if rollout else None
        rollout_source = ROLLOUT_SOURCE_DISCOVERED if rollout else None

    timestamp = now_iso()
    derivation = Derivation(
        parent_session=parent,
        parent_transcript=bridge.parent_transcript,
        resume_mode="transfer",
        strategy=strategy,
        depth=depth,
        resumed_at=timestamp,
        lineage=list(bridge.lineage),
        context_file=bridge.context_file_rel,
        parent_forge_root=parent_entry_forge_root,
        parent_project_root=parent_project_root,
    )

    def _mutate(m: SessionState) -> None:
        m.confirmed.derivation = derivation
        m.confirmed.codex = replace(
            m.confirmed.codex or CodexConfirmed(),
            thread_id=effective_thread_id,
            rollout_path=rollout_path,
            rollout_source=rollout_source,
            auth_method=preflight.auth_method,
            auth_source=preflight.auth_source,
            billing_mode=preflight.billing_mode,
            last_run_at=timestamp,
            context_delivery=delivery_fact,
        )
        if proxy_launch is not None:
            record_proxy_exit(m.confirmed.codex, root.run_id, headless=bridge.codex)
        m.confirmed.confirmed_at = timestamp
        m.confirmed.confirmed_by = "cli:codex-start"

    if _update_manifest_if_present(
        store,
        mutate=_mutate,
        warnings=warnings,
        session=name,
        expected_instance_id=expected_instance_id,
        expected_proxy_run_id=root.run_id if proxy_launch is not None else None,
    ):
        sync_codex_thread_to_index(
            name,
            effective_thread_id,
            str(store.forge_root),
            expected_instance_id=expected_instance_id,
            warnings=warnings,
        )

    if effective_thread_id is None:
        warnings.append(
            "Codex did not announce a thread_id; this session cannot be resumed. "
            f"Run 'forge session delete {name}' and retry."
        )

    return CodexSessionStartResult(
        session=name,
        proxy_launch=proxy_launch,
        parent=parent,
        transfer_path=bridge.transfer_path,
        root_run_id=bridge.root_run_id,
        codex=bridge.codex,
        curation_ran=bridge.curation_ran,
        thread_id=effective_thread_id,
        rollout_path=rollout_path,
        worktree_path=state.worktree.path if state.worktree else None,
        context_delivery=delivery_fact,
        warnings=tuple(warnings),
    )


def _reconcile_hook_delivery(
    *,
    session_dir: Path,
    thread_id: str | None,
    warnings: list[str],
) -> tuple[str, str | None, str | None]:
    """Reconcile the hook-delivery receipt after the first turn.

    Returns ``(context_delivery fact, effective thread_id, hook-sourced rollout path)``.
    The receipt is trustworthy for THIS turn: it can only be written while the staged
    file exists (one-shot, staged by this start), and rollback deletes the session dir.
    An absent or thread-mismatched receipt means the context never reached this thread
    -- the staged file is cleared so a later enrolled resume can never late-deliver it.
    """
    receipt = read_receipt(session_dir)
    # One-shot: the start turn is over, so the staged handoff must not survive it. Clear
    # it unconditionally (idempotent) -- the hook's consume normally removes it, but this
    # backstops a consume whose unlink failed, so a later enrolled resume or mid-session
    # SessionStart can never re-deliver the same context.
    clear_pending_context(session_dir)
    if receipt is None:
        return CONTEXT_DELIVERY_UNDELIVERED, thread_id, None
    if thread_id is None:
        # The stream missed thread.started but the hook saw the turn's thread: recover
        # the id so the session stays resumable (rollout discovery included).
        warnings.append(
            f"Codex stream announced no thread_id; recovered '{receipt.session_id}' from the delivery receipt."
        )
        return CONTEXT_DELIVERY_HOOK, receipt.session_id, receipt.transcript_path
    if receipt.session_id != thread_id:
        warnings.append(
            f"Delivery receipt thread ('{receipt.session_id}') does not match the stream thread "
            f"('{thread_id}'); treating the transfer context as undelivered."
        )
        return CONTEXT_DELIVERY_UNDELIVERED, thread_id, None
    # Delivered. The receipt's rollout path comes from codex's own payload, so it
    # supersedes glob discovery; cross-check and surface a disagreement.
    if receipt.transcript_path:
        discovered = find_rollout_path(thread_id)
        if discovered is not None and str(discovered) != receipt.transcript_path:
            warnings.append(
                f"Receipt rollout path ('{receipt.transcript_path}') differs from the discovered one "
                f"('{discovered}'); keeping the receipt's."
            )
    return CONTEXT_DELIVERY_HOOK, thread_id, receipt.transcript_path


def continue_codex_session(
    *,
    ctx: ExecutionContext,
    name: str,
    task: str,
    sandbox: CodexSandbox = "workspace-write",
    timeout_seconds: int = 600,
    launch_args: RuntimeLaunchArgs | None = None,
    announce_proxy: Callable[[CodexProxyLaunch], None] | None = None,
) -> CodexSessionResumeResult:
    """Run one more ``codex exec resume <thread_id>`` turn on an existing Codex session.

    Cross-CWD by design (probe stage 60): the turn runs in the session's recorded
    worktree, not the invocation directory. Requires a recorded ``thread_id`` -- a
    session whose first turn failed before ``thread.started`` cannot be resumed.
    """
    manager = SessionManager()
    entry, state = resolve_codex_session(manager, name, forge_root=ctx.forge_root)
    instance_id = entry.instance_id
    if instance_id is None:
        from forge.session.workers import capture_session_instance

        instance_id = capture_session_instance(entry.root, name, index_store=manager.index_store)
        entry, state = resolve_codex_session(manager, name, forge_root=ctx.forge_root)
    thread_id = require_codex_thread_id(state, name)
    launch_args = require_launch_args(launch_args, runtime="codex", authority=state.intent.authority)

    preflight, proxy_launch = codex_resume_preflight(state, entry, instance_id, launch_args)
    if proxy_launch is not None and announce_proxy is not None:
        announce_proxy(proxy_launch)

    warnings: list[str] = []
    store = manager.get_session_store(name, forge_root=entry.forge_root)
    root = new_root_run_identity()
    cwd = state.worktree.path if state.worktree else str(ctx.cwd)
    with authority_launch_transaction(
        store=store,
        launch_args=launch_args,
        root=root,
        operation="resume",
        launch_mode="host",
        worktree_path=Path(cwd),
        codex_preflight=preflight,
        codex_proxy_launch=proxy_launch,
        expected_instance_id=instance_id,
    ) as authority_attempt:
        if proxy_launch:
            require_current_codex_route(store, state)
        # A surviving staged handoff belongs to this admitted instance only.
        if clear_pending_context(store.session_dir):
            warnings.append("Cleared a stale staged handoff (its start turn never delivered it).")
        marker_env = (
            {FORGE_AUTHORITY_MARKER_VAR: authority_attempt.marker}
            if authority_attempt is not None and authority_attempt.marker is not None
            else None
        )
        with _temporary_run_env(
            root,
            name,
            forge_root=entry.forge_root,
            instance_id=instance_id,
            extra_vars=marker_env,
            unset_vars=(FORGE_AUTHORITY_MARKER_VAR,) if marker_env is None else (),
        ):
            request = prepare_codex_request(
                prompt=task,
                preflight=preflight,
                attribution=Attribution(command="codex-resume", session=name),
                cwd=cwd,
                sandbox=sandbox,
                timeout_seconds=timeout_seconds,
                label="codex-resume",
                resume_thread_id=thread_id,
                resume_rollout_path=state.confirmed.codex.rollout_path if state.confirmed.codex else None,
                extra_args=launch_args.runtime_argv("codex"),
                proxy_launch=proxy_launch,
            )
            projection = commit_launch_routing(
                store=store,
                state=state,
                root=root,
                operation="resume",
                payload=(
                    build_codex_proxy_routing_payload(proxy_launch, instance_id)
                    if proxy_launch
                    else build_runtime_native_routing_payload()
                ),
                authority_attempt=authority_attempt,
            )
            if proxy_launch is not None:
                request.on_confirmed_exit = partial(_record_proxy_resume_exit, store, instance_id, projection)
            result = CodexHeadlessInvoker().run(request)
        if authority_attempt is not None:
            authority_attempt.complete(result.returncode)

    effective_thread_id = thread_id
    if result.usage_warning:
        warnings.append(result.usage_warning)
    thread_drift = bool(result.runtime_session_id and result.runtime_session_id != thread_id)
    if thread_drift and result.runtime_session_id:
        if proxy_launch is None:
            effective_thread_id = result.runtime_session_id
            warnings.append(f"Codex thread_id drifted: {thread_id} -> {effective_thread_id} (recorded the new id).")
        else:
            warnings.append("Codex reported a different thread. Model replay requires a fresh session.")

    rollout = find_rollout_path(effective_thread_id)
    timestamp = now_iso()

    def _mutate(m: SessionState) -> None:
        codex = m.confirmed.codex or CodexConfirmed()
        codex.thread_id = effective_thread_id
        if rollout is not None:
            codex.rollout_path = str(rollout)
            codex.rollout_source = ROLLOUT_SOURCE_DISCOVERED
        # Auth posture is refreshed per run (CodexConfirmed contract): this turn ran
        # under THIS preflight's auth, not whatever the first turn recorded.
        codex.auth_method = preflight.auth_method
        codex.auth_source = preflight.auth_source
        codex.billing_mode = preflight.billing_mode
        codex.last_run_at = timestamp
        m.confirmed.codex = codex
        if proxy_launch is not None and codex.reconciled_run_id != root.run_id:
            record_proxy_exit(codex, root.run_id, headless=result, thread_drift=thread_drift)

    if _update_manifest_if_present(
        store,
        mutate=_mutate,
        warnings=warnings,
        session=name,
        expected_instance_id=instance_id,
        expected_proxy_run_id=root.run_id if proxy_launch is not None else None,
    ):
        sync_codex_thread_to_index(
            name,
            effective_thread_id,
            str(store.forge_root),
            expected_instance_id=instance_id,
            warnings=warnings,
        )

    return CodexSessionResumeResult(
        proxy_launch=proxy_launch,
        session=name,
        thread_id=effective_thread_id,
        root_run_id=root.root_run_id,
        codex=result,
        rollout_path=str(rollout) if rollout else None,
        warnings=tuple(warnings),
    )


def _record_proxy_resume_exit(
    store: SessionStore, instance_id: str, projection: RouteCommitConfirmed, result: HeadlessResult | None
) -> None:
    """Save exit evidence under the launch lease before any post-run work can be interrupted."""

    def record_exit(current: SessionState) -> None:
        codex = current.confirmed.codex
        if (
            codex is not None
            and current.confirmed.route_commit == projection
            and codex.reconciled_run_id != projection.run_id
        ):
            if result is None:
                codex.pending_exit = CodexProxyExit(run_id=projection.run_id, outcome="incomplete")
            else:
                record_proxy_exit(codex, projection.run_id, headless=result)

    def persist_exit() -> None:
        try:
            store.update(timeout_s=5.0, mutate=record_exit, expected_instance_id=instance_id)
        except Exception:
            logger.exception("Could not record Codex resume exit for %s", store.session_name)

    try:
        persist_exit()
    except KeyboardInterrupt:
        # Ctrl+C can land while waiting for the manifest lock, after the child has exited.
        persist_exit()
        raise


def _clear_stale_child_snapshot(transfer_root: Path, parent: str, child: str, warnings: list[str]) -> None:
    """Remove an unreferenced pre-existing child snapshot (and its notes overlay).

    ``ensure_child`` never overwrites, so a snapshot left by a rolled-back or deleted
    run would silently feed stale context to Codex. ``start_session`` already failed
    on a name collision, so no session named ``child`` exists -- but ``context_file``
    may be recorded absolute, so a same-named session in a DIFFERENT forge_root could
    still reference this exact path: check the global reference set, and refuse rather
    than reuse foreign context. The paired notes overlay goes with the snapshot (GC
    ties their liveness; stale user notes must not compose into the new session).
    """
    snapshot = child_path(transfer_root, parent, child)
    if not snapshot.exists():
        return
    if str(snapshot.resolve()) in referenced_transfer_context_paths():
        raise ForgeOpError(
            f"Transfer snapshot {snapshot} already exists and is referenced by another "
            f"session's derivation. Choose a different session name."
        )
    snapshot.unlink()
    notes = child_notes_path(transfer_root, parent, child)
    if notes.exists():
        notes.unlink()
    warnings.append(f"Replaced a stale transfer snapshot left by a previous run: {snapshot}")


def _update_manifest_if_present(
    store: SessionStore,
    *,
    mutate: Callable[[SessionState], None],
    warnings: list[str],
    session: str,
    expected_instance_id: str,
    expected_proxy_run_id: str | None = None,
) -> bool:
    """Publish post-turn state only to the instance admitted before launch."""
    if not store.exists():
        warnings.append(f"Session '{session}' was deleted while Codex was running; skipped post-exit manifest update.")
        return False

    superseded = False

    def apply_current(current: SessionState) -> None:
        nonlocal superseded
        commit = current.confirmed.route_commit
        if expected_proxy_run_id is not None and (commit is None or commit.run_id != expected_proxy_run_id):
            superseded = True
            return
        mutate(current)

    saved: SessionState | None = None

    def persist() -> None:
        nonlocal saved
        saved = store.update(
            timeout_s=5.0,
            mutate=apply_current,
            expected_instance_id=expected_instance_id,
        )

    try:
        updated = IndexStore().run_session_instance_txn(
            session,
            str(store.forge_root),
            expected_instance_id=expected_instance_id,
            callback=persist,
        )
    except ManifestChangedError:
        updated = False
    except SessionFileNotFoundError:
        # The publication guard prevents supported deletion from racing persist().
        # If files disappeared independently, this handler no longer owns their path.
        warnings.append(f"Session '{session}' was deleted while Codex was running; skipped post-exit manifest update.")
        return False
    if superseded:
        warnings.append(f"A newer launch owns session '{session}'. Skipped this turn's manifest and index updates.")
        return False
    if not updated:
        warnings.append(
            f"Session '{session}' was deleted, replaced, or entered cleanup after Codex ran; "
            "skipped post-exit manifest update."
        )
    if updated and saved is not None and expected_proxy_run_id is not None:
        try:
            replay_snapshot(saved, store.forge_root, expected_instance_id)
        except ForgeOpError as exc:
            warnings.append(str(exc))
    return updated


def _rollback_created_session(
    manager: SessionManager,
    name: str,
    *,
    forge_root: str,
    snapshot: Path | None = None,
    notes: Path | None = None,
    delete_branch: bool,
    expected_instance_id: str | None = None,
) -> None:
    """Compensate only this birth, retaining shared cleanup refusals and retry state."""
    if expected_instance_id is None:
        logger.warning(
            "Codex start rollback: missing creation identity for %s; retained session",
            name,
        )
        return
    try:
        if snapshot is not None:
            store = SessionStore(forge_root, name)

            def bind_owned_snapshot() -> None:
                def mutate(state: SessionState) -> None:
                    parent = state.parent_session
                    if parent is None or snapshot != child_path(Path(forge_root), parent, name):
                        raise ValueError("Rollback snapshot does not match the created child")
                    if notes is not None and notes != child_notes_path(Path(forge_root), parent, name):
                        raise ValueError("Rollback notes do not match the created child")
                    derivation = state.confirmed.derivation or Derivation(parent_session=parent)
                    if derivation.context_file is not None:
                        existing = Path(derivation.context_file)
                        if not existing.is_absolute():
                            existing = Path(forge_root) / existing
                        if existing != snapshot:
                            raise ValueError("Rollback snapshot differs from the child's recorded context")
                    derivation.context_file = str(snapshot.relative_to(forge_root))
                    state.confirmed.derivation = derivation

                store.update(
                    timeout_s=5.0,
                    mutate=mutate,
                    expected_instance_id=expected_instance_id,
                )

            if not manager.index_store.run_session_instance_txn(
                name,
                forge_root,
                expected_instance_id=expected_instance_id,
                callback=bind_owned_snapshot,
            ):
                raise ValueError("Created session was deleted or replaced before rollback")
        manager.delete_session(
            name,
            force=True,
            delete_branch=delete_branch,
            forge_root=forge_root,
            expected_instance_id=expected_instance_id,
        )
    except Exception:
        logger.warning(
            "Codex start rollback: cleanup incomplete for %s; inspect and retry deletion",
            name,
            exc_info=True,
        )
