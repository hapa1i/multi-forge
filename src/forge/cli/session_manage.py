"""Session management commands: delete, list, clean, show, shell, set, reset.

Split from session.py for file-size compliance. Imported there for Click registration; implementation helpers remain
owned here.
"""

from __future__ import annotations

import dataclasses
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

import click
from rich.markup import escape
from rich.table import Table

from forge.cli.output import err_console, print_error, print_error_with_tip, print_tip
from forge.cli.session import (  # noqa: E402
    _format_relative_time,
    _get_session_type,
    _hint_cross_project_session,
    _session_list_location,
    _template_display_label,
    console,
    handle_session_error,
)
from forge.cli.session import session as _session_untyped  # noqa: E402
from forge.core.ops.context import _cwd_forge_root
from forge.core.ops.session_context import SessionContext
from forge.core.paths import display_path
from forge.session import (
    ForgeSessionError,
    SessionIndexEntry,
    SessionManager,
    SessionState,
)
from forge.session.models import session_runtime

session = cast(click.Group, _session_untyped)  # type: ignore[has-type]  # circular re-export

from forge.cli.session_delete import delete as delete  # noqa: E402,F401
from forge.cli.session_delete import purge as purge  # noqa: E402,F401
from forge.session.exceptions import (  # noqa: E402
    AmbiguousSessionError,
    SessionNotFoundError,
)
from forge.session.plan_resolution import (  # noqa: E402
    PlanInfo,
    latest_snapshot_path,
    preferred_plan_path,
    resolve_displayed_plan_path,
    resolve_path_against,
    resolve_plan_info,
    resolve_plan_launch_root,
)


@session.command("list")
@click.option(
    "--include-incognito/--no-incognito",
    "-i/-I",
    default=True,
    help="Include incognito sessions",
)
@click.option(
    "--older-than",
    type=int,
    default=None,
    metavar="DAYS",
    help="Only show sessions not accessed in DAYS days",
)
@click.option(
    "--scope",
    type=click.Choice(["workspace", "project", "all"], case_sensitive=False),
    default="workspace",
    help="Scope: workspace (default, all worktrees of the same repo), project (same forge_root), all (global)",
)
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
def list_sessions(include_incognito: bool, older_than: int | None, scope: str, as_json: bool) -> None:
    """List sessions.

    \b
    Examples:
        forge session list                  # Sessions in current repo
        forge session list --scope all      # All sessions globally
        forge session list --older-than 30  # Old sessions in current repo
    """
    if older_than is not None and older_than < 1:
        # Diagnostics to stderr so `--json` stdout stays parseable (this fires before the --json branch).
        print_error("--older-than must be >= 1", console=err_console)
        sys.exit(1)

    from forge.core.ops.context import ExecutionContext
    from forge.core.ops.session import ForgeOpError
    from forge.core.ops.session import list_sessions as list_sessions_op

    ctx = ExecutionContext.from_cwd()

    try:
        result = list_sessions_op(ctx=ctx, include_incognito=include_incognito, scope=scope, older_than_days=older_than)
    except ForgeOpError as e:
        if as_json:
            import json

            click.echo(json.dumps({"error": str(e)}, indent=2), err=True)
        else:
            print_error(f"{e}")
        sys.exit(1)

    if result.hint:
        print_tip(result.hint, blank_before=False, console=err_console)
    items = result.sessions

    if as_json:
        import json

        data = []
        for item in items:
            data.append(
                {
                    "name": item.name,
                    "proxy_template": item.proxy_template,
                    "model": item.model,
                    "models": list(item.models),
                    "last_accessed_at": item.entry.last_accessed_at,
                    "is_active": item.is_active,
                    "launchability": item.launchability,
                    "worktree_path": item.entry.worktree_path,
                    "forge_root": item.entry.forge_root,
                    "checkout_root": item.entry.checkout_root,
                    "relative_path": item.entry.relative_path,
                    "is_fork": item.entry.is_fork,
                    "is_incognito": item.entry.is_incognito,
                    "parent_session": item.entry.parent_session,
                }
            )
        click.echo(json.dumps(data, indent=2, default=str))
        return

    if not items:
        if older_than is not None:
            console.print(f"[dim]No sessions older than {older_than} days.[/dim]")
        elif result.hint:
            console.print("[dim]No confirmed sessions in this snapshot.[/dim]")
        else:
            console.print("[dim]No sessions found.[/dim]")
            print_tip("Run 'forge session start <name>'.", console=console)
        return

    duplicate_names = {item.name for item in items if sum(1 for other in items if other.name == item.name) > 1}

    table = Table(show_header=True, header_style="bold")
    table.add_column("NAME")
    if duplicate_names:
        table.add_column("LOCATION")
    table.add_column("TEMPLATE")
    table.add_column("MODEL")
    table.add_column("STATUS")
    table.add_column("LAST USED")

    for item in items:
        entry = item.entry
        proxy_template = item.proxy_template or "direct"
        last_used = _format_relative_time(entry.last_accessed_at)
        row = [item.name]
        if duplicate_names:
            row.append(_session_list_location(entry))
        status = "missing worktree" if item.launchability == "missing_worktree" else item.launchability
        row.extend([proxy_template, item.model or "-", status, last_used])
        table.add_row(*row)

    console.print(table)

    for item in items:
        if item.launchability != "missing_worktree":
            continue
        recorded_path = item.recorded_worktree_path or item.entry.worktree_path
        console.print(
            f"[yellow]Session '{item.name}' cannot launch: recorded worktree is missing at "
            f"{display_path(recorded_path)}.[/yellow]"
        )
        print_tip(
            f"Recreate the checkout at that path, or run 'forge session delete {item.name}'.",
            blank_before=False,
            console=console,
        )

    if older_than is None and not result.hint:
        _print_session_list_tips(items)


def _print_session_list_tips(items: list) -> None:
    """Print contextual tips after session list output."""
    count = len(items)

    if count == 1:
        name = items[0].name if hasattr(items[0], "name") else "name"
        print_tip(
            "Resume or start a session:",
            commands=[
                f"forge session resume {name}                  # resume this session",
                "forge session start <name>                    # start a new session",
            ],
            console=console,
        )
    elif count > 0:
        print_tip(
            "Work with sessions:",
            commands=[
                "forge session resume <name>                   # resume a session",
                "forge session show <name>                     # inspect session details",
            ],
            console=console,
        )

    print_tip(
        "Clean up sessions:",
        commands=[
            "forge session delete <name>                   # delete a specific session",
            "forge session clean --older-than 30           # bulk clean old sessions",
            "forge config set session_retention_days=90    # auto-cleanup on startup",
        ],
        console=console,
    )


@session.command("clean")
@click.option(
    "--older-than",
    type=int,
    required=True,
    metavar="DAYS",
    help="Delete sessions not accessed in DAYS days",
)
@click.option("--yes", "-y", is_flag=True, help="Actually delete (default is a preview)")
@click.option("--force", "-f", is_flag=True, help="Allow dirty worktree removal and clear abandoned worker leases")
@click.option(
    "--delete-worktree",
    is_flag=True,
    help="Also remove worktree directories (default: keep)",
)
@click.option(
    "--delete-branch",
    "-d",
    is_flag=True,
    help="Also delete git branches (requires --delete-worktree)",
)
@click.option("--verbose", "-v", is_flag=True, help="Show the full per-session inventory")
def clean(older_than: int, yes: bool, force: bool, delete_worktree: bool, delete_branch: bool, verbose: bool) -> None:
    """Preview old Forge sessions for deletion while retaining native conversations.

    Pass --yes to apply. Active sessions and dependent sessions are retained.
    Worktrees are kept unless --delete-worktree is explicitly selected.
    """
    if older_than < 1:
        raise click.UsageError("--older-than must be >= 1")
    if delete_branch and not delete_worktree:
        raise click.UsageError("--delete-branch requires --delete-worktree")
    from forge.cli.session_delete import print_cleanup_plans, print_cleanup_refusal
    from forge.session.cleanup import clean_old_sessions
    from forge.session.deletion import SessionDeletionPlan

    def report_plans(plans: Sequence[SessionDeletionPlan]) -> None:
        if yes and not verbose:
            plans = [plan for plan in plans if plan.refusals]
        print_cleanup_plans(plans, compact=not verbose)

    result = clean_old_sessions(
        older_than_days=older_than,
        apply=yes,
        delete_worktree=delete_worktree,
        delete_branch=delete_branch,
        force=force,
        discard_abandoned_leases=force,
        detailed_worker_refusals=verbose,
        on_planned=report_plans,
    )
    if result.is_empty:
        console.print(f"[dim]No sessions older than {older_than} days found.[/dim]")
        return
    if not yes:
        console.print(f"Would delete {len(result.plans)} session(s).")
        if result.plans:
            hint = "Use --yes to delete."
            if not verbose:
                hint += " Use --verbose for individual paths."
            print_tip(hint, console=console)
    elif result.deleted:
        console.print(f"Cleaned {len(result.deleted)} session(s) older than {older_than} days.")
    else:
        console.print("[dim]No sessions cleaned.[/dim]")
    for name in result.skipped_active:
        console.print(f"Kept active session: {escape(name)}")
    for name in result.skipped_unparseable:
        console.print(f"Skipped session with unparseable timestamp: {escape(name)}")
    for skip in result.skipped_project_compatibility:
        print_cleanup_refusal(f"{skip.target} ({skip.state})", skip.reason)
        print_tip(skip.recovery, console=console)
    for name, reason in result.failure_items(include_plan_refusals=False):
        print_cleanup_refusal(name, reason)
    if result.should_exit_nonzero:
        print_error("Session cleanup refused or failed one or more targets.")
        raise SystemExit(1)


@session.command()
@click.argument("session_id", required=False)
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
@click.option(
    "--field",
    "field_path",
    help="Extract a single dotted field (e.g., model_family, proxy.template). Missing path exits 1; null value prints empty.",
)
def show(session_id: str | None, as_json: bool, field_path: str | None) -> None:
    """Show session details.

    SESSION_ID can be a Forge session name or a Claude session UUID.
    Without SESSION_ID, resolves the current session.

    \b
    Examples:
        forge session show my-session                     # Full details
        forge session show                                # Current session
        forge session show my-session --json              # JSON output
        forge session show my-session --field model_family  # Extract field
    """
    import json

    from forge.core.ops.session_context import (
        SessionContextError,
        extract_field,
        get_session_context,
    )

    # When no argument and no env var: for human mode, show a helpful message.
    # For --json/--field, fall through to get_session_context() which builds
    # env-derived context so scripted callers always get a usable shape.
    if session_id is None and not os.environ.get("FORGE_SESSION") and not (as_json or field_path):
        print_error("No session specified. Use a name or launch through Forge.")
        sys.exit(1)

    try:
        ctx = get_session_context(session_id)
    except AmbiguousSessionError as e:
        if as_json:
            click.echo(json.dumps({"error": str(e)}, indent=2), err=True)
        else:
            print_error(f"{e}")
        sys.exit(1)
    except SessionContextError as e:
        if as_json:
            click.echo(json.dumps({"error": str(e)}, indent=2), err=True)
        else:
            print_error(f"{e}")
        sys.exit(1)

    # Resolve the forge_root once -- either from get_session_context's prior
    # UUID/name lookup (preserves exact scope for UUIDs) or via the two-tier
    # workspace-wide resolver as fallback.
    from forge.core.ops.resolution import resolve_session_repo_wide
    from forge.core.ops.session_context import resolve_session_identifier

    manager = SessionManager()
    _fr = _cwd_forge_root()

    # get_session_context already resolved the identifier (UUID or name) to
    # an exact (name, forge_root). Reuse that forge_root so UUID lookups
    # don't get re-resolved by name (which could pick the wrong duplicate).
    resolved_fr: str | None = None
    try:
        _, id_forge_root = resolve_session_identifier(session_id)
        resolved_fr = id_forge_root
    except Exception:
        pass

    def _load_state_and_entry() -> tuple[SessionState | None, SessionIndexEntry | None, bool]:
        """Load manifest + entry, returning (state, entry, is_cross_project)."""
        if resolved_fr is not None:
            try:
                st = manager.get_session(ctx.session_name, forge_root=resolved_fr)
                ent = manager.get_session_entry(ctx.session_name, forge_root=resolved_fr)
                is_cross = resolved_fr != _fr if _fr else False
                return st, ent, is_cross
            except ForgeSessionError:
                pass
        # Fallback: two-tier workspace-wide resolution
        try:
            res = resolve_session_repo_wide(ctx.session_name, _fr, manager=manager)
            return res.state, res.entry, res.is_cross_project
        except (SessionNotFoundError, AmbiguousSessionError, ForgeSessionError):
            return None, None, False

    if as_json or field_path:
        state, _, _ = _load_state_and_entry()
        data = _build_show_json(state, ctx)

        if field_path:
            try:
                value = extract_field(data, field_path)
            except KeyError:
                print_error(f"Field '{field_path}' not found")
                sys.exit(1)
            if value is None:
                click.echo("")
            elif isinstance(value, str):
                click.echo(value)
            else:
                click.echo(json.dumps(value))
            return

        click.echo(json.dumps(data, indent=2, default=str))
        return

    state, entry, is_cross_project = _load_state_and_entry()
    if state is None or entry is None:
        print_error(f"session '{ctx.session_name}' not found")
        sys.exit(1)

    if is_cross_project:
        console.print(f"[dim]Showing session from {display_path(resolved_fr or '')}[/dim]\n")

    _print_session_detail(state, entry, ctx)


def _build_show_json(
    state: SessionState | None,
    ctx: SessionContext,
) -> dict[str, Any]:
    """Build merged JSON for ``session show --json``.

    Manifest data at the top level, computed context nested under ``context``.
    """
    data: dict[str, Any] = {
        "session_name": ctx.session_name,
        "claude_session_id": ctx.claude_session_id,
        "created_at": ctx.created_at,
        "is_fork": ctx.is_fork,
        "is_incognito": ctx.is_incognito,
        "parent_session": ctx.parent_session,
    }

    from forge.session.launchability import derive_launchability

    data["launchability"] = derive_launchability(
        state.worktree.path if state is not None and state.worktree is not None else None
    )

    if state:
        data["last_accessed_at"] = state.last_accessed_at
        data["intent"] = {
            "agent": state.intent.agent,
            "runtime": session_runtime(state),
            "proxy": (
                {
                    "template": state.intent.proxy.template,
                    "base_url": state.intent.proxy.base_url,
                }
                if state.intent.proxy
                else None
            ),
        }
        data["confirmed"] = {
            "claude_session_id": state.confirmed.claude_session_id,
            "transcript_path": state.confirmed.transcript_path,
            "confirmed_at": state.confirmed.confirmed_at,
            "confirmed_by": state.confirmed.confirmed_by,
            "latest_plan_path": state.confirmed.latest_plan_path,
            "artifacts": dict(state.confirmed.artifacts),
            "derivation": (dataclasses.asdict(state.confirmed.derivation) if state.confirmed.derivation else None),
            "codex": (dataclasses.asdict(state.confirmed.codex) if state.confirmed.codex else None),
            "is_sandboxed": state.confirmed.is_sandboxed,
            "claude_project_root": state.confirmed.claude_project_root,
            "policy": (dataclasses.asdict(state.confirmed.policy) if state.confirmed.policy else None),
        }
        if session_runtime(state) == "codex" and state.intent.proxy:
            from forge.core.ops.session_model import codex_proxy_commit

            data["intent"]["proxy"]["proxy_id"] = state.intent.proxy.proxy_id
            data["confirmed"]["route_commit"] = codex_proxy_commit(state, state.forge_root or ctx.project_root)
        data["overrides"] = dict(state.overrides)
        data["worktree"] = {"path": state.worktree.path, "branch": state.worktree.branch} if state.worktree else None
    else:
        data["last_accessed_at"] = None
        data["intent"] = None
        data["confirmed"] = None
        data["overrides"] = {}
        data["worktree"] = {"path": ctx.worktree_path} if ctx.worktree_path else None

    data["plan"] = _build_show_plan_json(state)
    data["project_root"] = ctx.project_root

    data["context"] = {
        "model_family": ctx.model_family,
        "main_model": ctx.main_model,
        "models": dict(ctx.models),
        "proxy": {
            "template": ctx.proxy.template,
            "base_url": ctx.proxy.base_url,
            "proxy_id": ctx.proxy.proxy_id,
            "is_direct": ctx.proxy.is_direct,
        },
        "policy": {
            "enabled": ctx.policy.enabled,
            "fail_mode": ctx.policy.fail_mode,
            "bundles": list(ctx.policy.bundles),
            "supervisor_resume_id": ctx.policy.supervisor_resume_id,
            "supervisor_plan_path": ctx.policy.supervisor_plan_path,
            "supervisor_active": ctx.policy.supervisor_active,
        },
    }

    # Top-level aliases so `session show --field model_family` (and main_model) resolve directly.
    data["model_family"] = ctx.model_family
    data["main_model"] = ctx.main_model
    data["models"] = dict(ctx.models)
    data["proxy"] = data["context"]["proxy"]
    data["policy"] = data["context"]["policy"]

    return data


def _empty_show_plan_json() -> dict[str, Any]:
    """Return the resolved plan shape used by `session show --json`."""
    return {
        "source": None,
        "parent_session": None,
        "draft_path": None,
        "approved_snapshots": [],
        "preferred_path": None,
        "display_path": None,
        "exists": None,
        "kind": None,
    }


def _build_show_plan_json(state: SessionState | None) -> dict[str, Any]:
    """Build the resolved/inherited plan view for machine-readable output."""
    if state is None:
        return _empty_show_plan_json()

    current_forge_root = state.forge_root or (state.worktree.path if state.worktree else None)
    if current_forge_root is None:
        return _empty_show_plan_json()

    plan_info = resolve_plan_info(state, current_forge_root=current_forge_root)
    displayed = resolve_displayed_plan_path(
        plan_info,
        current_forge_root=current_forge_root,
        current_launch_root=resolve_plan_launch_root(state),
    )

    if plan_info.approved_snapshots:
        kind = "approved"
    elif plan_info.draft_path:
        kind = "draft"
    else:
        kind = None

    return {
        "source": plan_info.source,
        "parent_session": plan_info.parent_session,
        "draft_path": plan_info.draft_path,
        "approved_snapshots": list(plan_info.approved_snapshots),
        "preferred_path": preferred_plan_path(plan_info),
        "display_path": displayed.path if displayed else None,
        "exists": displayed.exists if displayed else None,
        "kind": kind,
    }


@session.command()
@click.argument("name", required=False)
def shell(name: str | None) -> None:
    """Open a shell in a sidecar session container.

    Without NAME, resolves the current session.
    Only works for sessions started with --sidecar.
    """
    from forge.sidecar import exec_in_container, is_container_running

    manager = SessionManager()

    if name is None:
        env_name = os.environ.get("FORGE_SESSION")
        if env_name:
            name = env_name
        else:
            print_error_with_tip(
                "No session specified. Use a name or launch through Forge.",
                "Run 'forge session start <name> --sidecar'.",
            )
            sys.exit(1)

    _fr = _cwd_forge_root()
    if not manager.session_exists(name, forge_root=_fr):
        if not _hint_cross_project_session(name, _fr):
            print_error(f"Session '{name}' not found")
        sys.exit(1)

    try:
        manifest = manager.get_session(name, forge_root=_fr)
    except ForgeSessionError as e:
        handle_session_error(e)
        return

    if not manifest.confirmed.is_sandboxed:
        print_error(f"Session '{name}' is not a sidecar session")
        err_console.print("\nOnly sessions started with --sidecar can use shell.")
        err_console.print("Start a sidecar session with: [cyan]forge session start <name> --sidecar[/cyan]")
        sys.exit(1)

    container_name = f"forge-{name}"
    if not is_container_running(container_name):
        print_error(f"Container '{container_name}' is not running")
        err_console.print("\nThe sidecar session may have exited.")
        sys.exit(1)

    console.print(f"Opening shell in container [cyan]{container_name}[/cyan]...")
    exit_code = exec_in_container(container_name, ["/bin/bash"])
    sys.exit(exit_code)


@session.command("set")
@click.argument("key")
@click.argument("value")
@click.option("--session", "-s", "session_name", help="Target session (default: current from cwd)")
def set_override(key: str, value: str, session_name: str | None) -> None:
    """Set a mid-session override.

    KEY is a dot-notation path relative to intent (e.g., agent, proxy.template).
    VALUE is parsed as JSON first, then as string.

    \b
    Examples:
        forge session set agent custom-agent
        forge session set memory.tags '["tag1","tag2"]'
        forge session set proxy.* null  # Clear all proxy fields
    """
    from forge.core.ops.context import ExecutionContext
    from forge.core.ops.session import ForgeOpError
    from forge.core.ops.session import set_session_override as set_override_op

    try:
        ctx = ExecutionContext.from_cwd()
        result = set_override_op(ctx=ctx, session_name=session_name, key=key, value_str=value)
        display_value = _format_value(result.value)
        console.print(f"Set [cyan]{result.key}[/cyan] = {display_value} [dim](override)[/dim]")

        if key.startswith("verification"):
            from forge.install.hooks import has_forge_hook

            if not has_forge_hook(ctx.worktree_root, "Stop"):
                console.print(
                    "[yellow]Warning:[/yellow] Verification configured but Stop hook is not installed. "
                    "Enforcement will not be active."
                )
                print_tip(
                    "Run 'forge extension enable --scope user' to install runtime hooks.",
                    blank_before=False,
                    console=console,
                )
    except ForgeOpError as e:
        print_error(f"{e}")
        sys.exit(1)


@session.command()
@click.argument("key", required=False)
@click.option("--all", "-a", "clear_all", is_flag=True, help="Clear all overrides")
@click.option("--session", "-s", "session_name", help="Target session (default: current from cwd)")
def reset(key: str | None, clear_all: bool, session_name: str | None) -> None:
    """Reset overrides, reverting to intent values.

    If KEY is provided, resets only that key.
    If --all or no key, clears all overrides.

    Examples:

        forge session reset agent          # Reset single key

        forge session reset               # Clear all overrides

        forge session reset --all         # Clear all overrides (explicit)

        forge session reset memory.*      # Reset all memory.* overrides
    """
    from forge.core.ops.context import ExecutionContext
    from forge.core.ops.session import ForgeOpError
    from forge.core.ops.session import reset_session_overrides as reset_overrides_op

    if key and clear_all:
        print_error("Cannot specify both KEY and --all")
        sys.exit(1)

    try:
        ctx = ExecutionContext.from_cwd()
        result = reset_overrides_op(ctx=ctx, session_name=session_name, key=key)

        if result.cleared_all:
            if result.was_present:
                console.print("[green]Cleared all overrides[/green]")
            else:
                console.print("[dim]No overrides to clear[/dim]")
        else:
            if result.was_present:
                console.print(f"Reset [cyan]{result.key}[/cyan] [dim](now using intent value)[/dim]")
            else:
                console.print(f"[dim]No override for {result.key} (no-op)[/dim]")
    except ForgeOpError as e:
        print_error(f"{e}")
        sys.exit(1)


def _print_plan_info(plan_info: PlanInfo, *, current_forge_root: str, current_launch_root: str | None) -> None:
    """Print a Plan subsection for `forge session show`, if any plan info applies.

    Parent (inherited): one line, approved snapshot preferred.
    Self: approved snapshot line AND draft line when both exist (the draft is
    the live pointer for in-progress edits; the snapshot is the last approval).
    Paths are absolute, with ``(file missing)`` when not on disk.
    """
    if plan_info.source is None:
        return

    if plan_info.source == "parent":
        displayed = resolve_displayed_plan_path(
            plan_info,
            current_forge_root=current_forge_root,
            current_launch_root=current_launch_root,
        )
        if displayed is None:
            return
        kind = "approved snapshot" if plan_info.approved_snapshots else "draft"
        missing = "" if displayed.exists else " [dim](file missing)[/dim]"
        console.print(
            f"  Plan (inherited from {plan_info.parent_session}, {kind}): {display_path(displayed.path)}{missing}"
        )
        return

    if plan_info.approved_snapshots:
        snap_rel = latest_snapshot_path(plan_info.approved_snapshots)
        if snap_rel is not None:
            d = resolve_path_against(snap_rel, current_forge_root)
            missing = "" if d.exists else " [dim](file missing)[/dim]"
            count = len(plan_info.approved_snapshots)
            console.print(f"  Plans approved: {count} (latest: {display_path(d.path)}){missing}")
    if plan_info.draft_path:
        d = resolve_path_against(plan_info.draft_path, current_launch_root)
        missing = "" if d.exists else " [dim](file missing)[/dim]"
        console.print(f"  Plan (draft): {display_path(d.path)}{missing}")


def _print_session_detail(
    state: SessionState,
    entry: SessionIndexEntry,
    ctx: SessionContext | None = None,
) -> None:
    """Print detailed session information with optional computed context."""

    console.print(f"Session: [bold]{state.name}[/bold]")
    console.print("=" * 50)
    console.print()

    console.print("[bold]Basic Info[/bold]")
    if state.confirmed.claude_session_id:
        console.print(f"  UUID:         {state.confirmed.claude_session_id}")
    console.print(f"  Created:      {state.created_at}")
    console.print(f"  Last Used:    {state.last_accessed_at}")

    from forge.session.launchability import derive_launchability

    launchability = derive_launchability(state.worktree.path if state.worktree is not None else None)
    console.print(f"  Launchability: {launchability}")
    if launchability == "missing_worktree" and state.worktree is not None:
        console.print(f"  [yellow]Recorded worktree missing: {display_path(state.worktree.path)}[/yellow]")
        console.print(f"  [dim]Recreate the checkout at that path, or run 'forge session delete {state.name}'.[/dim]")

    session_type = _get_session_type(state.is_fork, state.is_incognito, state.parent_session)
    console.print(f"  Type:         {session_type}")
    console.print()

    console.print("[bold]Configuration (Intent)[/bold]")
    runtime = session_runtime(state)
    if runtime == "claude_code":
        # intent.agent is a display-only vestige superseded by Runtime: it always
        # says "claude-code", which would misread on non-Claude runtimes.
        console.print(f"  Agent:        {state.intent.agent}")
    console.print(f"  Runtime:      {runtime}")
    if runtime == "codex" and state.intent.proxy:
        from forge.core.ops.session_model import codex_proxy_commit

        binding = state.intent.proxy
        console.print(f"  Routing:      Responses proxy {binding.proxy_id} ({binding.template})", markup=False)
        console.print(f"  Base URL:     {binding.base_url}", markup=False)
        commit = codex_proxy_commit(state, entry.forge_root or state.forge_root)
        if commit and commit.get("evidence_source") == "unavailable":
            console.print(f"  Launch commitment unavailable: {commit['reason']}", markup=False)
        elif commit and commit.get("evidence_source") == "unproven_projection":
            console.print("  Launch commitment unavailable: the routing journal does not confirm the recorded launch.")
        elif commit and (facts := commit.get("codex_proxy")):
            console.print(f"  Launch request:  {facts['requested_model']}", markup=False)
            console.print(f"  Launch dispatch: {facts['dispatched_model']}", markup=False)
    elif runtime == "codex":
        console.print("  Routing:      direct (OpenAI via codex CLI)")
    elif state.intent.proxy:
        console.print(f"  Routing:      {_template_display_label(state.intent.proxy.template)}")
        console.print(f"  Base URL:     {state.intent.proxy.base_url}")
    else:
        console.print("  Routing:      direct")
        console.print("  Base URL:     default Anthropic")
    console.print()

    if state.confirmed.codex:
        codex = state.confirmed.codex
        console.print("[bold]Codex[/bold]")
        if codex.completed_turn:
            console.print(f"  Completed request:  {codex.completed_turn.requested_model}", markup=False)
            console.print(f"  Completed dispatch: {codex.completed_turn.dispatched_model}", markup=False)
        if codex.thread_id:
            console.print(f"  Thread:       {codex.thread_id}")
        if codex.rollout_path:
            console.print(f"  Rollout:      {display_path(codex.rollout_path)}")
        if codex.auth_method:
            console.print(f"  Auth:         {codex.auth_method} ({codex.auth_source})")
        if codex.context_delivery:
            console.print(f"  Delivery:     {codex.context_delivery}")
        if codex.last_run_at:
            console.print(f"  Last Run:     {codex.last_run_at}")
        console.print()

    if state.worktree:
        console.print("[bold]Worktree[/bold]")
        console.print(f"  Path:         {display_path(state.worktree.path)}")
        console.print(f"  Branch:       {state.worktree.branch}")
        console.print()

    current_forge_root = (
        entry.forge_root or state.forge_root or (state.worktree.path if state.worktree else str(Path.cwd()))
    )
    plan_info = resolve_plan_info(state, current_forge_root=current_forge_root)
    current_launch_root = resolve_plan_launch_root(state)

    # Confirmed state (from hooks)
    has_confirmed = (
        state.confirmed.claude_session_id
        or state.confirmed.transcript_path
        or plan_info.source
        or (state.confirmed.policy and state.confirmed.policy.decisions)
    )
    if has_confirmed:
        console.print("[bold]Confirmed State[/bold]")
        if state.confirmed.transcript_path:
            console.print(f"  Transcript:   {display_path(state.confirmed.transcript_path)}")
        if state.confirmed.confirmed_at:
            console.print(f"  Confirmed At: {state.confirmed.confirmed_at}")
        if state.confirmed.confirmed_by:
            console.print(f"  Confirmed By: {state.confirmed.confirmed_by}")
        _print_plan_info(
            plan_info,
            current_forge_root=current_forge_root,
            current_launch_root=current_launch_root,
        )
        if state.confirmed.policy and state.confirmed.policy.decisions:
            pc = state.confirmed.policy
            n = len(pc.decisions)
            last = pc.decisions[-1] if pc.decisions else None
            last_label = ""
            if last and isinstance(last, dict):
                last_decision = last.get("final_decision", "?")
                last_context = last.get("context_summary", "")
                last_label = f", last: {last_decision}"
                if last_context:
                    last_label += f" ({last_context})"
            console.print(f"  Policy Evals: {n} evaluation{'s' if n != 1 else ''}{last_label}")

    # Active overrides
    if state.overrides:
        console.print()
        console.print("[bold]Active Overrides[/bold]")
        for key, value in _flatten_overrides(state.overrides):
            console.print(f"  {key}: {_format_value(value)}")

    # Computed Context is Claude routing/tier/policy state; on other runtimes the
    # model family and tier mapping don't apply (a Codex session would render the
    # direct-mode "anthropic" default while actually running OpenAI models).
    if ctx and runtime == "claude_code":
        console.print()
        console.print("[bold]Computed Context[/bold]")
        console.print(f"  Model Family: [cyan]{ctx.model_family}[/cyan]")
        if ctx.models:
            model_str = ", ".join(f"{t}={m}" for t, m in ctx.models.items())
            console.print(f"  Models:       {model_str}")
        if ctx.policy.enabled:
            bundles_str = ", ".join(ctx.policy.bundles) or "none"
            console.print(f"  Policy:       enabled (bundles: {bundles_str})")


def _flatten_overrides(
    overrides: dict,
    prefix: str = "",
) -> list[tuple[str, object]]:
    """Flatten nested override dict to dot-notation key-value pairs."""
    result: list[tuple[str, object]] = []
    for key, value in overrides.items():
        full_key = f"{prefix}{key}" if prefix else key
        if isinstance(value, dict):
            result.extend(_flatten_overrides(value, f"{full_key}."))
        else:
            result.append((full_key, value))
    return result


def _format_value(value: object) -> str:
    """Format a value for display."""
    if value is None:
        return "[dim]null[/dim]"
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, str):
        return f'"{value}"'
    return repr(value)
