# Forge Session Execution Design

Canonical hook, work-queue, Codex-runtime, and session-journal contracts. See [session design](design_sessions.md) for
durable state and the domain map.

### 3.10 Hook handlers

The session manager writes `intent` and user `overrides`; CLI launch/derivation paths and hooks write their field-owned
`confirmed` facts. Hooks own observed Claude facts such as transcript and plan paths, while the CLI owns launch facts
and reconciled Codex runtime state (§3.5). The Codex `codex-session-start` hook writes only receipt files (delivery or
observation), never the manifest; the CLI reconciles those receipts after the turn.

**Session identification:** Hooks locate the session via `FORGE_SESSION` (set at launch), enabling multiple sessions per
Forge project. Hooks use `FORGE_SESSION` + UUID lookup only. No CWD-based scan or fallback detection.

**Implementation:** Artifact capture uses first-class hook handlers (testable Python entrypoints), not ad-hoc scripts.

Before their first project-owned write, lifecycle, policy, team, and Codex hooks perform one lenient compatibility
diagnostic for all Forge roots that invocation may write. An incompatible, malformed, unreadable, or newer-schema pin is
debug-logged once and the hook proceeds with its existing stdout, stderr, JSON, and exit-code contract unchanged.

**Authority precedes ordinary policy.** Claude installs a dedicated catch-all `authority-check` at 60 seconds while
retaining the existing Write/Edit `policy-check` rows. The standalone dispatcher examines only marker presence before
project gating or Forge resolution: absent returns immediately; present, even malformed, dispatches for fail-closed
validation. Codex keeps its trust-sensitive no-matcher `codex-policy-check` registration bytes unchanged and evaluates
authority at the top of that handler, before tool filtering, `policy.enabled`, bundles/supervisor, and its patch
adapter. Both guards classify the raw tool name before path/payload normalization. A covered request or guard failure
denies; denial-journal failure is diagnostic and cannot change that decision. An authority decline never grants
permission and ordinary runtime permission/policy behavior continues.

The guarantee ends at a functioning delivered handler response. Runtime non-delivery, command timeout, dispatcher
startup/execution failure, and a runtime discarding malformed output remain fail-open seams. This is not OS-level
immutability or an authorship/admission attestation.

Claude policy feedback uses `hookSpecificOutput.additionalContext` with `hookEventName=PreToolUse` and no
`permissionDecision`. The native permission gate remains separate from Forge's policy verdict. Turning
`policy_summary_feedback` off removes that model-context emission; operator warnings, audit and policy blocks remain.
The [permission-feedback card](board/done/claude_policy_feedback_permissions/checklist.md#merged-closeout) tracks native
receipt and permission evidence independently of B3's Codex admission.

**Deployment model:** Forge installs hook **settings only** (no scripts in `.claude/`). Runtime hook registrations are
user-scoped and contain the literal absolute dispatcher command `<forge-home>/bin/forge-hook <name>`; project/local
installs do not write hook blocks. The hidden hook-handler surface remains `forge hook <name>`, so runtime + deps live
with the Forge package (single upgrade surface). For `authority-check`, the advisory-marker fast gate described above
runs before every ordinary dispatcher check. For other hooks, the dispatcher first applies its no-op gate: a managed
session dispatches regardless of cwd, while an unmanaged launch dispatches only from an enrolled root. After validating
the handler name, a present `FORGE_DEV` selects exactly `<absolute-checkout-root>/.venv/bin/forge`; an empty, relative,
missing, non-executable, or unlaunchable target exits 127 without falling back. When the variable is absent, the
dispatcher resolves a durable `forge` launcher from `~/.forge/runtime.json` and then known user-tool locations, without
consulting the inherited `PATH`. It `exec`s `forge hook <name>` with stdin/stdout/stderr/exit code preserved.
`statusLine` remains project/local-scoped because it is a scalar setting, not a runtime hook.

**Operational requirement:** normal dispatch needs an executable `forge` launcher in recorded metadata or a known
user-tool location. Enable/sync persists only executable non-venv launchers; legacy metadata remains usable until the
next sync migrates it. A stale or missing launcher is surfaced by the dispatcher error and by `forge extension doctor`.
`FORGE_DEV` is the explicit, process-scoped contributor exception: it changes binary resolution only, mutates no runtime
metadata, and adds no project-compatibility bypass.

**Legacy migration:** user-scope `forge extension enable` and `sync` may report tracked project/local cleanup
candidates, but they neither open those checkouts nor enroll them. Repository mutation requires an explicit
`forge extension cleanup-project [--root <dir>] --yes`; without `--yes`, the command is a side-effect-free preview. The
apply path validates the selected root, global tracking, user targets, and the project registry before writing. It then
removes exact tracked or frozen known-released direct-hook entries, reconciles tracking, verifies the selected root is
clean, installs/updates the user runtime hooks, and enrolls that root with source `backfill` as the final
ambient-dispatch activation. Ambiguous entries block only that selected operation. Because project and user files cannot
be swapped atomically, a failure after project removal is reported as a hooks-off recovery state with backups and an
exact retry command; Forge does not roll legacy hooks back or create a known double-fire window.

Doctor exposes cleanup-required registrations separately from actual duplicate `(event, matcher, handler)` triggers. The
opt-in status-line `hooks` segment follows the same distinction: `HOOK!` means cleanup is required, while `HOOKx2` means
a genuine duplicate trigger; both may appear.

**Why `forge hook …` instead of installed scripts:**

1. **No dependency ambiguity** — install Forge once; deps resolved at install.
2. **No version drift** — hooks run the current Forge version.
3. **Auditable footprint** — `.claude/` contains config/markdown, not executables.
4. **Testable** — regular Python entrypoints (unit-testable, type-checkable).
5. **Session-aware** — reads session file; per-session decisions.

**Artifact capture hooks:**

- `forge hook plan-write` (PostToolUse:Write): Updates `confirmed.latest_plan_path` for plan files.
- `forge hook exit-plan-mode` (PreToolUse:ExitPlanMode): Snapshots approved plan to artifacts.
- `forge hook stop` (Stop:\*): Runs the Stop pipeline (see below).
- `forge hook pre-compact` (PreCompact): Captures the full transcript before compaction and records it only under
  `confirmed.compaction.transcript_snapshots`. This is the canonical compaction snapshot; SessionStart rollover is
  fallback for `/clear` and defense-in-depth.
- `forge hook post-compact` (PostCompact): Records compaction metadata (`last_compact_at`, `last_compact_type`).
- `forge hook worktree-create` (WorktreeCreate): Replaces Claude Code worktree creation and installs Forge extensions.
  It strict-checks source, creates the checkout, maps nested roots, then strict-checks target before writes. Refusal
  removes the checkout/branch and reports incomplete cleanup. `config_copy.py` expands only symlink-free directories per
  file, excluding tracked and nested `.git`/`node_modules` paths. Copies pin source and destination directory
  descriptors and create destination leaves exclusively, so concurrent path replacement cannot redirect or overwrite a
  copy. Source mode and timestamps are retained; supported source-leaf symlinks remain allowed. Dirty cleanup unlinks
  rechecked untracked files and `rmdir`-prunes empty directories. `.forge/project.toml` stays uncopied, preserving
  tracked pins. Prints worktree path to stdout; only this hook exits non-zero.
- `forge hook subagent-stop` (SubagentStop): Tracks subagent activity (`total_count`, `by_type`, transcript path,
  message preview). Observe-only (phase 1).

**Stop hook pipeline:**

The Stop hook does multiple things. To avoid blocking exit and ensure idempotency across repeated invocations, it
performs synchronous capture/verification and then only enqueues deferred work:

```
Stop Pipeline:

  [Sync - blocks exit decision, must be <100ms except explicit test_suite wall time]
   1. capture_artifacts()    Copy transcript and reconcile its canonical record (idempotent via UUID)
  2. run_verification()     Classify completion promise or fixed test suite result
  3. apply_verification()   Apply block|warn|allow posture → returns allow|block

  [Deferred - Stop writes markers; it does not launch a writer]
  4. enqueue stop/index markers
  5. enqueue handoff marker when memory is enabled
  6. enqueue shadow marker when pending shadow candidates exist

  return verification_decision

Later eligible Forge CLI startup:
  7. opportunistically drain pending work
  8. handoff handler launches detached `forge memory-writer run` and returns
  9. detached writer scans passports and synthesizes updates
```

The under-100-ms budget covers Forge-owned work, including verification dispatch and result persistence. A session that
explicitly selects `test_suite` asks Stop to synchronously run the fixed `uv run pytest` subprocess, so only that
external process's bounded wall time is excluded from the budget. The subprocess runs without a shell in the resolved
session worktree and inherits the session environment. No user-configurable command is executed at Stop.

New writes accept only `completion_promise | test_suite` and `block | warn | allow`. Legacy unknown strings remain
readable but warn and fail open as `misconfigured`; they never become a pass or acquire implicit blocking semantics. The
result classifier records `passed`, `incomplete`, `misconfigured`, or `infrastructure_error`. A configured promise
absent from the last assistant message, a non-zero test exit, or a test timeout after launch is incomplete and follows
the configured posture. Missing or multiline promise configuration is misconfigured. Unavailable inputs, worktree or
executable failures, and other execution errors are infrastructure failures and allow Stop with a diagnostic.
Persistence failure also allows Stop. Captured subprocess diagnostics have terminal sequences removed, then secret
redaction brackets C0 cursor rendering so neither raw secrets nor render-reconstructed secrets cross the boundary;
remaining unsafe controls are removed before the result is bounded for display or persistence. Control-free streams use
bulk translation instead of Python character iteration to preserve the Forge-owned latency budget.

The memory writer runs asynchronously in a detached process after a later, non-exempt Forge CLI startup drains the
handoff marker. Memory doc updates are eventually consistent; this is acceptable because they benefit future sessions,
not the exiting session.

**Idempotency rules** (verification can trigger Stop multiple times per session):

| Step             | Multiple invocations safe? | How                                                 |
| ---------------- | -------------------------- | --------------------------------------------------- |
| Artifact copy    | ✔ Yes                      | Writes to UUID-named path, overwrites are identical |
| Verification     | ✔ Yes                      | Stateless check of last message                     |
| Deferred enqueue | ✔ Yes                      | Same marker ID atomically refreshes one work item   |

**Deferred enqueue:** The Stop hook attempts stop and index markers, a handoff marker when memory is enabled, and a
shadow marker when pending shadow candidates exist. A later eligible CLI startup drains the handoff marker and launches
the detached writer; the Stop hook never spawns it. See §3.13 (Async Work Queue) for the queue contract, schema, and
processing model.

This keeps the ordinary Stop hook fast (\<100ms) while arranging memory-writer work and indexing after subsequent
eligible CLI activity; the explicitly selected blocking test-suite mode is the named exception above.

Design rule: hooks emit machine-readable JSON; no `systemMessage` required (the memory writer replaces manual
reminders).

> See [diagrams.md §5: Hook Deployment Model](diagrams.md#5-hook-deployment-model).

### 3.13 Async work queue

A **general-purpose, file-based queue** for deferred work. Producers enqueue markers; CLI startup processes them
opportunistically. This is a core primitive used by the Stop pipeline, search indexing, the memory writer, and deferred
semantic-supervisor shadow drains.

**Module:** `forge.core.workqueue`

**Queue location:** `~/.forge/pending-work/` (respects `FORGE_HOME`)

#### Design goals

- **Best-effort enqueue**: failures are non-fatal (never block hooks or CLI)
- **Fast path**: no-op when queue is empty (cheap directory scan)
- **Concurrent-safe**: per-marker advisory locks (`<marker_id>.json.lock`)
- **Exactly-once-ish**: markers deleted on successful handler completion
- **Eventually consistent**: deferred work benefits future sessions, not the current one

Each marker is a JSON file with `kind` (routing key), `marker_id` (idempotency key), `payload` (kind-specific data), and
retry tracking (`attempt_count`/`last_error`). Handlers are passed as an explicit dict (no global registry). Successful
handling deletes the marker; poison markers (5+ attempts) move to `pending-work/failed/`. An existing marker that cannot
be read stays byte-identical and pending without consuming a retry; startup emits a diagnostic and continues with later
markers. A readable marker with a strictly newer integer schema is also left byte-identical and pending: the older
consumer does not interpret or dispatch its payload, consume a retry, or move it to `failed/`, and startup emits
actionable upgrade guidance once per process. The startup scan remains capped: when a bounded window leaves unreadable,
newer-schema, lock-contended, or unhandled markers pending, an internal `.scan-cursor` resumes after that window on the
next drain so every marker gets a turn. A nonempty window with no resident deferred or skipped work clears the cursor;
an empty queue simply ignores it. Malformed JSON is known-bad content and moves directly to `failed/`.

> Marker schema, processing contract, and known kinds in
> [design_session_execution.md §B](design_session_execution.md#b-work-queue-internals).

## B. Work Queue Internals

Extracted from [design.md §3.13](design_session_execution.md#313-async-work-queue). Design goals and rationale remain in
design.md.

Session content markers capture `instance_id` at enqueue. Managed consumers reject legacy markers without an instance
instead of attributing them to the current occupant of the name. A worker lease is admitted under the index lock before
the marker lock; provider work runs after releasing the index. Detached memory, curation and shadow processes carry the
same instance. Their lease prevents deletion during direct provider writes, and final persistence rechecks ownership.
Startup uses its 50 ms marker lock timeout for lease admission too. A busy session index leaves the marker for a later
drain and preserves its retry count. Session cleanup commands bypass opportunistic queue draining and retention before
preview or confirmation. See [session cleanup](design_sessions.md#session-cleanup) for refusal and crash-recovery rules.

Sidecar launches delegate their host lifetime lease through a read-only mount of the instance's lease directory. Hooks
validate that lease against the mounted manifest's name, host root and instance before writing content or host queue
markers; they neither migrate ownership nor require the host's global index inside the container. The host releases the
lease only after Docker confirms the container has exited. An interrupted launcher or an unavailable Docker daemon
retains the lease for explicit recovery, and container PIDs are never interpreted as host liveness evidence.

Claude launch refreshes the child environment's instance after admission, which may migrate an ownerless legacy session.
Headless Codex start and resume pass their captured target instance alongside the session name and Forge root. Their
temporary environment restores the caller's identity on success and failure; an inherited parent token cannot identify
the child. Post-turn manifest and thread-index updates also check the captured instance, preserving a newer session
created after the runtime exits.

### B.1 Marker schema (v1)

```json
{
    "schema_version": 1,
    "kind": "stop",
    "marker_id": "uuid-123",
    "forge_version": "<current Forge version>",
    "created_at": "2026-01-07T12:00:00Z",
    "payload": {
        "session_id": "uuid-123",
        "worktree_path": "/abs/path/to/checkout",
        "forge_root": "/abs/path/to/forge/project",
        "session_name": "my-session",
        "transcript_snapshot_rel": ".forge/artifacts/..."
    },
    "attempt_count": 0,
    "last_attempt_at": null,
    "last_error": null
}
```

**Key fields:** `kind` routes to a handler; `marker_id` is the idempotency/filename key and must match
`^[A-Za-z0-9._-]+$`; `payload` is kind-specific; `attempt_count`/`last_error` track retries. `forge_root` is optional
when resolvable from `worktree_path`. `handoff` and `shadow` snapshot available origin run IDs so detached workers
retain session attribution ([design_workflows.md §4.5](design_workflows.md#45-operational-constraints)); `handoff` may
also snapshot the Stop-time `subprocess_proxy`.

### B.2 Processing contract

Handlers are passed explicitly as a `handlers` dict (no global registry -- avoids import-order coupling and test state
leakage): `process_pending_work(handlers={"stop": handler, "index": handler})`.

Byte preservation is a consumer-drain guarantee. A producer that re-enqueues the same `marker_id` retains the existing
atomic-replacement behavior, refreshing the current representation of that logical work item.

A bounded window containing unreadable, newer-schema, lock-contended, or unhandled resident work advances the scan
cursor past the whole window. This preserves the startup cap while allowing later actionable markers to run on a
subsequent drain.

| Outcome                                      | Behavior                                                                                                |
| -------------------------------------------- | ------------------------------------------------------------------------------------------------------- |
| Handler succeeds                             | Delete marker under lock                                                                                |
| Handler raises                               | Keep marker, increment `attempt_count`, write `last_error` under lock                                   |
| Marker read is unreadable (`OSError`)        | Leave bytes unchanged and pending; diagnose, skip, and advance the bounded scan cursor                  |
| `schema_version` is a strictly newer integer | Leave bytes unchanged and pending; diagnose once per process, skip, and advance the bounded scan cursor |
| Marker contains malformed JSON               | Move directly to `pending-work/failed/`                                                                 |
| Lock contention                              | Skip, leave pending, and advance the bounded scan cursor                                                |
| No handler for kind                          | Skip, leave pending (debug log), and advance the bounded scan cursor                                    |
| `attempt_count >= MAX_ATTEMPTS` (5)          | Move to `pending-work/failed/` (poison marker, preserved for debugging)                                 |

### B.3 Known marker kinds

| Kind      | Producer                                       | Handler                                  |
| --------- | ---------------------------------------------- | ---------------------------------------- |
| `stop`    | Stop / StopFailure hooks                       | No-op (delete only)                      |
| `index`   | Stop / StopFailure hooks                       | Index transcript for search              |
| `handoff` | Stop hook when memory auto-update is enabled   | Spawn detached `forge memory-writer run` |
| `shadow`  | Stop hook when pending shadow candidates exist | Spawn detached `forge policy shadow run` |

`handoff` remains the ephemeral queue routing key for memory-writer work; it is distinct from session-transfer context.

---

## I. Codex Runtime Reference

This reference builds on [session design §3.9](design_session_context.md#39-session-resume-context-management) and
[design_workflows.md §3.5](design_workflows.md#35-workflow-runners). Lifecycle narrative (headless turns, interactive
TUI sessions, delivery modes, post-exit reconciliation) remains in design.md.

### I.1 Recorded Codex facts (`confirmed.codex`)

All CLI-owned (§3.5):

| Field                                          | Source                                                                                                                     |
| ---------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------- |
| `thread_id`                                    | Stream `thread.started` (headless) or post-exit reconciliation (interactive)                                               |
| `rollout_path` / `rollout_source`              | See provenance table below                                                                                                 |
| `auth_method` / `auth_source` / `billing_mode` | Preflight's secret-free auth posture (refreshed per turn)                                                                  |
| `last_run_at`                                  | Per turn                                                                                                                   |
| `context_delivery`                             | `initial_message \| session_start_hook \| hook_undelivered`; `None` for bare interactive starts (a transfer-delivery fact) |

Proxy-backed runs record `proxy_token`, `forge_proxy`, and `unknown` as the local auth method, source and billing mode.
On start and resume, Forge `--model` and native Codex model options select a model on the chosen route. After verifying
an OpenRouter listener, Forge expands a catalog alias to its OpenRouter route's slug and passes it to Codex. A name
without that route, such as a Claude alias, resolves through the listener's pre-ZDR tier defaults and alternatives under
the planner's per-tier rule. Forge refuses a name that those maps resolve to different slugs in different tiers. LiteLLM
deployment names and direct Codex model IDs pass through literally. A direct route refuses, before session writes or
curation, a catalog model whose routes prove another provider: a direct Claude route or a non-`openai/` OpenRouter slug.
Direct checks and OpenRouter alias expansion share catalog normalization, including surrounding whitespace and Claude's
`[1m]` spelling. Unknown native names pass.

Before recommending a registered proxy ID, recovery verifies the loopback listener's ID, template and OpenRouter
Responses support. It reads the pre-ZDR model mappings from that listener. For an unclaimed template name, recovery
checks the configured Responses source and model mappings. It skips ambiguous names and unreachable or mismatched
listeners. For a Claude alias, the maps must yield one slug for the requested model. An explicit full slug passes
through literally. Recovery offers a spelling change only when the replacement slug identifies the same catalog model.
If the registry is unreadable or no candidate qualifies, the generic proxy hint still gives the OpenRouter spelling when
the catalog supplies one.

The routing journal freezes the session instance and the requested and dispatched slugs for each launch.
`confirmed.codex.completed_turn` identifies the last proven foreground selection on the bound thread.
`reconciled_run_id` ties verified evidence to its launch. When the native process returns, `pending_exit` records its
run ID and outcome until Forge can reconcile the bound rollout with the dispatch. Resume retries that join when
accounting arrives late. If Ctrl+C interrupts a headless proxy resume, Forge can record the parsed outcome once it
confirms the child process group has stopped. Without a parsed result it records an incomplete exit. An earlier manifest
without an exit receipt needs independent evidence that its launch ended. Forge reads the rollout and accounting records
outside session locks. Publication checks the original session instance, binding and launch commitment. Competing
resumes recheck their predecessor under the manifest lock before appending to the routing journal.

`rollout_source` provenance (the matching file is `$CODEX_HOME/sessions/…/rollout-*-<thread_id>.jsonl`):

- `discovered_by_thread_id`: glob located by a stream-known thread_id.
- `session_start_hook`: a receipt's codex-reported `transcript_path` supersedes the glob; a receipt can also recover a
  `thread_id` the stream missed.
- `discovered_post_exit`: interactive time+cwd discovery — the rollout **filename** is the thread source (filename
  timestamps are local time, so discovery filters by mtime).
- `adopted`: `forge session adopt <thread-id>` bound a rollout that predates the session, so `last_run_at` and
  `context_delivery` stay `None` until the first managed turn. Lookup scans **all** thread-id matches and filters by the
  rollout head's `cwd`, refusing zero, mismatched, or multiple matches. It must not use `find_rollout_path`'s
  newest-mtime tie-break because adoption binds its choice.

`confirmed.launch` and `claude_session_id` stay unset (§3.5). Shared `core/ops/codex_thread_index.py` mirrors post-turn
`thread_id` into the adoption-guarded index after manifest persistence.

### I.2 Codex `RuntimeSpec` declarations

Load-bearing values (probe evidence in `scripts/experiments/codex-hooks/README.md`):

- `native_hooks="enrollment_gated"`: hooks fire only after a one-time interactive TUI trust ceremony. Trust keys on the
  registering config's path; `trusted_hash` is not black-box computable, so enrollment is never verifiable pre-turn.
- `pretool_policy="partial"`: post-enrollment PreToolUse deny + `updatedInput` are pinned headless, but enforcement
  exists only in enrolled homes. Malformed hook output fails open; PermissionRequest has not been observed firing.
- `interactive="default"`: Forge-managed interactive sessions (bare TUI start and `codex resume` reattach, §3.9).
- `skill_scopes=("user", "project")`: Codex skills target `$HOME/.agents/skills` and project `.agents/skills` only. This
  is independent of `install_scopes`; local remains unsupported because Codex has no private local-only skill directory.
  Claude declares user/project/local for both fields.
- `hook_min_version`: machine-readable registration floor a preflight checks — not a firing guarantee.
- `hook_feature_flag=None`: Codex hooks are default-on.

`forge runtime list` shows `SKILL SCOPES` separately from general `SCOPES`; its JSON records both `skill_scopes` and
`install_scopes`.

### I.2a Codex Stop review

Native-source supervision composes with this same journal and evidence scope. `codex_stop` passes the trusted thread,
turn, transcript path and final answer to immutable native selection. Shared/active source prefixes must end at that
verified Stop boundary, with no pending tool calls. A separate source must be complete. Executor ancestry reads only
bounded metadata headers (up to 128 ancestors, 256 KiB per header), allowing active appends, long histories and TUI
executors without applying source-only origin or size admission. Its transcript must match the hook thread; the existing
hook/journal owns Stop turn provenance. TUI source histories remain unadmitted. Every native Stop review still requires
an approved plan, and global Git ignore rules remain part of evidence capture. B5 does not add a second Stop attempt,
correction budget or hook registration. See [native supervision](end-user/native_supervision.md).

B4 admits Stop separately from PreToolUse feedback: only measured Codex 0.162.1, the directly launched managed executor,
and the exact empirically observed hook configuration qualify. `codex_turn_enrollment.py` records UserPromptSubmit,
PreToolUse, PostToolUse, and Stop from one disposable read-only enrollment turn, alongside native IDs, executable
fingerprint and configuration digest. The existing SessionStart receipt remains separately reported. Hook definitions,
trust state, hook feature switches (including profile overrides), and executable changes invalidate Stop proof.
Unrelated model, MCP and presentation preferences are excluded. Failed or incomplete verification leaves the previous
receipt intact; a successful same-turn observation replaces it atomically. The refined fingerprint requires one new
verification for receipts from the initial B4 implementation. This does not change the general QA ceiling or release
pin.

`cli/hooks/codex_stop.py` owns Codex turn-start, tool-outcome and Stop handling; Claude's Stop pipeline remains
separate. PreToolUse adds request evidence without changing authority/deterministic decisions. Stop mode omits semantic
policy registration, cascade and shadow sampling from per-edit checks. `policy/semantic/stop_review.py` owns immutable
review inputs, spending, carry-forward and stale-result validation. `turn_evidence.py` enumerates paths with read-only
Git commands, disables fsmonitor/hooks, and captures raw working bytes. A bounded `git config` query resolves the
effective `core.excludesFile` with Git's includes, scope precedence and path expansion, including worktree and
environment config overrides. Inherited repository/index selectors and trace outputs are disabled for that query.
Enumeration continues to suppress global/system config and receives only a private, bounded copy of the resolved
exclusion rules; per-directory `.gitignore` and `.git/info/exclude` retain Git's precedence. An unset setting uses Git's
XDG/HOME default; an empty setting, `/dev/null`, or a missing file contributes no rules. Unreadable, malformed,
oversized or special-file inputs refuse capture under its existing deadline. Ignore rules apply to untracked
enumeration, not tracked bytes or explicit tool payloads. A private-index `git add` design was rejected: clean/process
filters can execute outside private storage, so changing index/object directories is insufficient.

The baseline comes from UserPromptSubmit, not SessionStart. Verified UUIDv7 turn IDs advance a bounded durable
watermark; repeated or stale turn-start delivery cannot reset spending. Automatic Stop correction retains the same
native turn ID. Captured scope is the raw repository delta and observed tool requests/outcomes, not arbitrary external
effects or proven authorship. Missing events, changed repository identity, unsupported changed files and exceeded bounds
refuse a complete review. Tool outcomes preserve edit/revert activity even when the final net diff is empty. Ordinary
dirty starting work is excluded. Submodule contents remain an explicit coverage omission even when their directory
metadata is unchanged. The action byte limit applies after adding patch paths; oversized actions retain a digest and
coverage gap instead of disappearing from the checkpoint. The next prompt snapshots the current checkout; changes since
the previous observed tool outcome or Stop are unattributed context, outside any correction. Pending work carries only
through that observed endpoint. Its baseline is rebased onto the current checkout, preserving intervening files and Git
metadata. If an operator also changes a pending path, the old scope is explicitly excluded and the overlap becomes a
coverage gap. An unfinished observed turn can carry across native thread changes; a thread change alone does not imply
pending work. An interrupted prompt without observed actions, changes or an existing obligation does not create pending
work or spend the next prompt's review allowance. An unknown newer Stop records a missing-start exclusion without
inventing a baseline or spending a reviewer call. Index stat-cache refreshes do not change repository identity; staged
object/mode/path changes do. Denied requests, including fail-closed policy evaluation errors, have no tool outcome or
changed-path obligation. Coverage is recomputed for the current net delta and observed actions. Bounded available
evidence may receive a `partial` review; its verdict cannot approve omitted work or deliver a correction. Partial scope
is recorded as unreviewed in `excluded_work`, then later prompts start their own scope. An unreviewable gap is excluded
without a call. Lost requests/outcomes and edit/revert activity remain explicit evidence. After 32 pending turns carry
stops with `carry_limit`, preserving a valid checkpoint. The operator can preview/apply
`forge policy supervisor reset-review [--yes]`: it retains the watermark and current spending, records excluded scope as
unreviewed, and takes a fresh baseline only on a later explicit prompt. Reset exclusions remain visible in status.

Session creation writes a random owner to `.forge/sessions/<name>/review-identity`; the `review` event domain stores
complete private checkpoints under `.forge/artifacts/<name>/review/<owner>/`, with its own lock. Delete and purge remove
these checkpoints with the session's artifact tree. A tree retained by an older delete stays inert: recreating the same
name gets a fresh owner, even in the same second or a different checkout. Existing sessions with no review history
acquire an owner on first use. Missing owners with history and older checkpoint schemas fail closed: restore the
owner/history or start a new session. Old hooks cannot write to a replacement session. Reservation writes the attempt
ID, config/lane/plan/evidence identities and spent bit before releasing the lock and calling B1. Inference never holds a
session or review lock. A crash after reservation remains spent even if dispatch never began. Atomic compaction retains
the full latest watermark. Initial publication writes the journal before its marker; a crash leaves a complete
checkpoint, and a later writer can complete marker creation without losing spending. A marker with missing journal still
refuses review. Other event domains and telemetry have independent lifetimes; resetting diagnostic attempts never resets
this allowance. Snapshots use immutable content-addressed private blobs with bounded storage and checkpoint-owned
pruning.

Completion first saves the returned verdict, then rechecks checkout evidence, plan and effective configuration. A failed
freshness check leaves that verdict as audit evidence. Stale results remain historical evidence and cannot request a
correction or clear outstanding work. A completed divergent result consumes its one correction before returning
`{"decision":"block","reason":...}`. Delivery itself remains unconfirmed until native rollout evidence is observed. The
measured reason arrives as a user-role `<hook_prompt hook_run_id="stop:...">`; that ID is not globally unique. B3's
bounded source-only projection applies to every model-visible field. Stop `systemMessage` is operator-only; no
non-blocking model feedback channel is claimed. Later Stops never replay the block or call the reviewer again.

B1's guarded reviewer lifecycle remains mandatory: native Stop expiry alone left an unguarded detached reviewer alive in
the gate, while the parent-death watchdog reaped it. An admitted Stop hook also exits when its invoking Codex parent
dies, closing that watchdog pipe even if Codex leaves the hook's process group alive. The Stop whole-hook budget is 55
seconds inside the exact 60-second registration, reserving ten seconds for final capture, state recording and output.
The existing 1–45-second reviewer ceiling is additionally capped by the remaining review portion. Format retries and
alternative reviewer fallbacks are disabled for Stop. Usage remains emitted once by the actual transport.
Status/activity distinguish reservation, known dispatch, incomplete results, reviewed snapshots and outstanding changes.
Unreserved turns report `dispatched: false`; an interrupted reservation can report `null`. A correction follow-up never
uses an approval notice. The stdlib dispatcher skips full CLI startup for the three turn hooks when the current manifest
proves Stop inactive; uncertain manifests and enrollment probes still reach the full handler.

See the [B4 evidence and limits](board/done/codex_stop_review/evidence/README.md) and
[user configuration contract](end-user/policy.md#review-once-at-codex-stop-opt-in).

### I.3 Codex operational guards (probe-churn + enrollment)

**Policy feedback admission:** `core/runtime/codex_feedback.py` owns a feature-specific measured-version set, separate
from the general QA ceiling, blocking release pin, and proxy floor. The B2 baseline is 0.161.0; B3's retained executor
is 0.162.1. Allowed-action model feedback uses bare PreToolUse `additionalContext` without an explicit allow decision;
operator feedback uses top-level `systemMessage`. Combined, model-only, and operator-only delivery need distinct
evidence. Serialization alone establishes emission, not delivery.

Managed headless start/resume and interactive start/reattach refresh `FORGE_CODEX_EXECUTOR_IDENTITY` immediately before
launch. Its schema-v2 record contains the selected launcher path, resolved fingerprint path, streamed SHA-256, stat
identity, parsed `--version` result, and Forge launch-parent PID. Selection and version probing use the child's working
directory. Launch uses the selected absolute path without resolving its symlink, preserving basename-dispatched shims;
replacement during probing invalidates feedback admission without changing launch behavior. Inherited records are
removed, including from Claude children; reviewer or workflow-worker invocations do not probe executor features.

The installed dispatcher execs Forge, so the hook's parent is the invoking Codex process. A bounded 250 ms OS `ps`
lookup requires that process's parent to be the recorded Forge launch parent. A nested runtime therefore cannot reuse
its ancestor's admission. An unreadable process relationship or a wrapper that forks instead of replacing itself
suppresses the new channels; the managed launch and existing deny wire remain available. Hooks do not run Codex
version/auth probes, read account metadata, or consult a reviewer-readiness cache. A running process retains its launch
facts after an on-disk upgrade; the next launch probes again. These facts describe compatibility, not a security
boundary. Unknown/unparseable records, older record schemas, and untested versions suppress the new channels. Relaunch
sessions after upgrading the launch-record schema.

Codex's trust/enrollment and `apply_patch`/argv behavior are pinned **empirically**, not contractually, so two
operator-facing guards backstop version churn and the unverifiable trust ceremony:

- **Validated-version ceiling.** `CODEX_VERSION_VALIDATED` (`core/runtime/codex_preflight.py`) names the newest
  codex-cli the probe harness was run against end-to-end. `CodexPreflight.version_beyond_validated` is `True` when the
  installed binary sorts strictly above it; `forge runtime preflight codex` then prints a non-blocking re-probe notice
  (a bump never fails readiness — the facts are just unverified for that version). Mirrors the 4g
  `CLAUDE_VERSION_VALIDATED` guard; bump after a green probe round. The
  [2026-10-09 B2 round](board/done/codex_0160_validation/evidence/README.md) covers 0.161.0: current dispatcher
  enrollment, product hooks, managed/native resume, interactive paths, and native usage. It does not validate live quota
  exhaustion or proxy transport. The QA release pin and its shared provenance are independent of this ceiling.
- **Empirical enrollment check.** `forge runtime preflight codex --verify-enrollment` (`core/ops/codex_enrollment.py`)
  confirms user-scope hooks are trust-enrolled by *effect*: it runs one trivial managed `codex exec` turn in a throwaway
  git repo and reports enrolled iff `codex-session-start` fired (the observation receipt appeared). Short-circuits with
  no turn when the answer is already knowable (not ready / not registered); a turn that fails to complete reports
  `UNVERIFIED`, not "not enrolled". Tests **user** scope only (path-stable, one-ceremony-covers-all); project-scope
  hooks need a turn inside the project.

Artifact-authority launch first requires exactly one user-scope, no-matcher `codex-policy-check` row with the installed
dispatcher command bytes and timeout. That proves the policy handler is statically present; it does not prove Codex
trust. Launch therefore also invokes the empirical `codex-session-start` verifier for **every advisory Codex launch
attempt**, including each `session resume --task` turn. A 20-turn headless advisory workflow therefore pays roughly 20
additional probe turns of latency and quota. The existing readiness cache observes binary and auth/credential mtimes
plus a TTL; it is not proven to observe trust revocation. Any future enrollment cache requires separate probe evidence
locating the trust state and demonstrating sound invalidation.

### I.4 Artifact-authority runtime seam

Authority preflight and hooks share canonical, secret-free digests:

- the effective-config digest hashes coverage version, runtime, role, and nullable tier as sorted compact JSON;
- Claude's hook digest covers the `PreToolUse` event, omitted matcher, exact dispatcher command, 60-second timeout, and
  current generated-dispatcher source digest;
- Codex's hook digest covers the code-owned built-in registration entries while preserving their existing command bytes.

The launcher mints one root run identity before preflight. A validated advisory attempt sets the compact schema-v1
`FORGE_AUTHORITY_MARKER` only in the child environment; stale inherited copies are explicitly removed from producer,
unmarked, and bare invocations. The marker contains `session`, `runtime`, `run_id`, `effective_config_sha256`, and
`hook_registration_sha256`. It carries no prompt, path, payload, patch, source, or credential, and has no public
configuration surface.

Claude host preflight requires exactly one current executable catch-all `authority-check` registration. The generated
dispatcher parses enough argv to recognize that handler and checks only whether the marker is absent before project
registry lookup, contributor override resolution, imports, or exec. Any present value, including malformed JSON, is
forwarded to Forge so marker/schema/session/digest mismatches deny in the handler. Advisory Claude sidecar remains
`unsupported`: staged settings do not prove that the selected image can execute the handler before spawn. The
sidecar-owned hook inventory omits this host-only catch-all because its bare `forge hook authority-check` form has no
dispatcher fast gate and could never enforce an advisory launch in v1.

Codex uses the same launch identity and marker for headless start/resume and interactive TUI start/reattach. Preflight
requires both the exact installed policy row and a positive empirical SessionStart enrollment probe. Its combined
handler evaluates authority before `apply_patch` filtering or adapter normalization and emits the probe-pinned strict
deny JSON. Handler-internal resolution/classification failures deny when the runtime can receive a response.
Non-delivery, command timeout, dispatcher failure, and runtime rejection of malformed output remain outside this handler
boundary and are disclosed as fail-open seams.

## J. Session Event Journal Reference

`forge.session.events` is the runtime-neutral owner of the schema-v1 event envelope and storage mechanics. Artifact
authority and launch routing are separate shipped consumers with separate domain validators and journal paths.

```json
{
  "schema_version": 1,
  "event_id": "sevt_<32-lowercase-hex>",
  "timestamp": "<RFC-3339 UTC>",
  "session": "<validated session name>",
  "runtime": "claude_code|codex",
  "event_type": "<domain token>",
  "run_id": "<Forge run id|null>",
  "origin_surface": "external_cli|session_derivation|launcher|claude_authority_hook|codex_policy_hook",
  "operation": "start|resume|fork|incognito|set|clear|tool_request|runtime_event|null",
  "outcome": "success|denied|refused|cancelled|error",
  "reason_code": "<lowercase token|null>",
  "payload": {}
}
```

Unknown or missing envelope fields, invalid ids/timestamps/enums/nullability, non-JSON values, duplicate event ids,
blank/truncated/non-object lines, non-UTF-8 bytes, and newer schema versions are errors. A domain supplies exact payload
and full-event validators; authority uses the latter to enforce each event type's run-id, origin, operation, outcome,
reason-code nullability, and runtime-hook correspondence. The shared layer never serializes arbitrary objects with
`default=str`.

The authority payload has exactly `role`, `tier`, `effective_config_sha256`, `hook_registration_sha256`, and
`covered_tool`. It stores no prompt, raw tool payload, candidate patch, source bytes, command text, or candidate path.
The authority event set is `authority_configured`, `authority_cleared`, `authority_inherited`, `launch_preflight`,
`launch_aborted`, `run_started`, `run_ended`, `request_denied`, and `mutation_refused`.

The routing event set is `launch_routing_committed` and `launch_aborted`. Its exact secret-free payload freezes route
identity, selected/default model facts, effective tier and alternative maps, billing mode, route-scope tags, and
provider-declaration snapshots. An abort must repeat the same run, operation, and payload as its preceding commit.
`confirmed.route_commit` stores only the effective event and run ids; it is a latest-state pointer, not another copy of
the route.

The contained path is `.forge/artifacts/<session>/<domain>/events.jsonl`. Path resolution requires an existing Forge
root, validates the session and domain before creating directories, rejects existing symlink components, and uses one
per-journal lock. Required append opens without following symlinks, accepts only a singly linked regular file, enforces
private modes, writes one compact UTF-8 record plus newline, and fsyncs both file and containing directory. Failures are
typed and propagated. The ordered reader returns an empty sequence for an absent or zero-record file and skips no
malformed record; a domain that distinguishes those states also checks the contained journal path's existence.

Domain readers preserve distinct absence meanings. Routing history is `null` only when both projection and journal are
absent, `supported` when the projection and effective commit agree (or a complete aborted-only journal needs no
projection), and `unproven` for empty or inconsistent evidence. Malformed/unreadable history is an error. Local
append-only storage is not a tamper-proof audit log.

### Semantic review within executor hooks

Claude Write/Edit and Codex's supported `apply_patch` adapter share plan/conversation presence and lifecycle predicates.
A single hook-entry deadline covers every normalized file and checker/frontier stage. Read-only reviewer containment,
sidecar admission, frozen reviewer identity, and unavailable-review handling follow
[workflow supervision](design_workflows.md#12-semantic-policy-the-supervisor). Durable attempt records live in global
telemetry, independently of a hook's ability to write its terminal policy result. Codex shell writes and deletion-only
patches outside the adapter remain outside semantic supervision.
