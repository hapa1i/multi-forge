# Forge CLI Reference

Command and direct-command inventory for Forge. Architecture and ownership rules live in [design.md](design.md);
workflow-layer behavior lives in [design_workflows.md](design_workflows.md).

---

## 1. Terminal Command Reference

**Command aliases:** `extension` (canonical) has alias `ext`; `session` has alias `sess`; `memory` has alias `mem`;
`config` has alias `cfg`. Full names always work; aliases are convenience shortcuts. Credential management is
canonically `forge auth` (there is no `authentication` alias).

**Command-shape policy:** Forge uses explicit verbs for all commands. Non-leaf groups print help when invoked without a
subcommand; they do not hide work behind bare group invocation. Leaf commands should do the sensible action when
optional arguments are omitted (for example, `forge proxy metrics` shows all proxies when more than one is registered).
Removed commands, options, and group-level shortcuts are clean breaks: they are deleted outright and the CLI framework
reports "no such command/option" — no tombstone shims. List/show commands support `--json` for scripting.

### Installation

| Command                           | Purpose                                                                                                |
| --------------------------------- | ------------------------------------------------------------------------------------------------------ |
| `forge extension enable`          | Install Forge extensions and selected runtime skill packages; project/local success enrolls the root   |
| `forge extension sync`            | Update existing installation to current version                                                        |
| `forge extension cleanup-project` | Preview/apply one legacy project-hook migration (`--root`, `--yes`)                                    |
| `forge extension disable`         | Remove a whole installation or selected runtime ownership (`--runtime`, `--all`)                       |
| `forge extension status`          | Show installation status (`--json`)                                                                    |
| `forge extension doctor`          | Report install, dispatcher/dev override, hook migration, registry, and compatibility status (`--json`) |

`forge extension enable --runtime claude|codex|all` is repeatable. It filters every profile/module result by declared
runtime ownership: commands, agents, permissions, and status line are Claude-owned; skills and hooks are owned by both
Claude and Codex. Profile-selected wrong-owner modules are reported as skips. A wrong-owner module named with `--with`,
or an explicit runtime selection that leaves no effective module, is a non-forceable conflict. With no option, a new
enable targets Claude and adds Codex when `codex` is detected. Re-enabling retains every runtime it already manages, so
temporary binary absence cannot drop ownership. Explicit narrowing refreshes selected surfaces and preserves omitted
tracked ownership. `forge extension sync` derives its runtime set from the persisted owner pairs.

`forge extension disable --runtime claude|codex|all` uses the same repeatable selector and composes with `--scope` or
`--all`. Claude selection removes its commands, agents, skills, hook/settings, status-line, and permission ownership;
Codex selection removes its skill packages and managed hook block. The other runtime and unrelated user content remain
unchanged. Selecting the last managed runtime, `all`, or both individual runtimes removes the whole row. A partial
removal reports but retains legacy file/settings rows whose runtime cannot be proved. With no `--runtime`, disable keeps
the existing whole-installation path.

Skill targets are `$CLAUDE_HOME/skills` (Claude user), `<root>/.claude/skills` (Claude project/local),
`$HOME/.agents/skills` (Codex user), and `<root>/.agents/skills` (Codex project). Codex local is unsupported and never
aliases the shared project target; Codex skills never use `$CODEX_HOME`. A standard-profile project `--runtime codex`
installs Codex skills only because hooks are user-scoped. At user scope it installs Codex skills and the Codex hook
block. Neither form plans a Claude surface or invokes the Claude version gate.

Without an explicit scope, `sync`, `disable`, and `status` walk upward from the current directory. They combine
`.claude/` ownership sidecars with exact scope/path rows in `~/.forge/installed.json`, so a tracked Codex-only project
remains discoverable even when it has no `.claude/` directory.

Codex package planning scans the user/project/admin skill chain for same-name directories containing `SKILL.md` and
cross-references valid Forge tracking rows. Automatic selection skips an affected new Codex package. Explicit selection,
or a duplicate beside a package that Forge already manages, makes the duplicate a whole-plan conflict. A package managed
by another Forge scope remains a deliberate conflict. Because a user package is globally visible, user-scope planning
and status also check valid, present tracked project/local packages outside the current directory chain. Status names
the owning scope and the exact `forge extension disable --scope ...` command needed to release it. Only genuinely
untracked duplicates receive unmanaged-package recovery. A marked orphan whose sentinel and exact tree prove safe
cleanup names its exact path, the matching `forge clean` preview/apply commands, and a retry of the original enable/sync
command. Unmarked, modified, malformed/newer-marker, visibility-only, and unsafe entries retain exact-path
remove-or-rename guidance. Forge never adopts, overwrites, or automatically deletes a duplicate package, and `--force`
does not bypass this rule.

`forge extension cleanup-project [--root <dir>] [--yes]` targets one Forge root. The default invocation is a read-only
preview that lists settings/config removals, backups, tracking reconciliation, user runtime registration, and final
registry activation. `--yes` recomputes the plan and applies it; ambiguous registrations or invalid selected/global
state exit non-zero without a preflight write. If cleanup has begun and user registration or final enrollment fails, the
command retains backups and prints the exact retry command for the temporary hooks-off state. There is no `--json` mode;
`forge extension doctor --json` is the scriptable diagnostic surface.

`forge extension disable --all --yes` attempts every tracked scope and reports all failures. Any failure makes the
command exit non-zero even when other scopes were removed. The setup-script uninstaller treats that exit as terminal and
preserves `$FORGE_HOME`, including `installed.json`, for repair and retry; it also refuses to remove that state when the
Forge command is unavailable.

With `disable --all --runtime ...`, the summary reports each scope as `no-op`, `partial`, or `full` and counts only the
surfaces selected there. Completion describes the selected runtime operation rather than claiming every installation was
removed. Unscoped runtime removal still resolves the nearest tracked scope first; a row that does not manage the
requested runtime is an exit-0 no-op naming that scope and the `--scope` override.

Runtime-spelled removal validates every target before mutation, then reconciles tracking after a file, settings, or
Codex apply failure. Claude settings and every `.forge-added` ownership sidecar are one reversible transition; user
changes are compared against the tracked added values, including legacy rows with no sidecar. If the final atomic
tracking write itself fails after filesystem work, the old row remains and may over-claim removed files or the Codex
block. The command exits non-zero, names `installed.json`, restores the settings transition when possible, and directs
the user to repair the tracking path and rerun the same disable.

Doctor reports `FORGE_DEV` under `hook_dispatcher.dev_override` as
`{present: bool, value: string|null, target: string|null, valid: bool, effective: bool, advice: string|null}`. `valid`
means the value names an absolute checkout whose `.venv/bin/forge` is executable; `effective` also requires the
installed dispatcher to be current and executable. This is environment-derived state for the doctor process, not proof
that a separately launched hook inherited the same value. Host runtime registrations invoke the absolute
`<forge-home>/bin/forge-hook <name>` command. With `FORGE_DEV` present, that dispatcher uses only the checkout target;
otherwise it resolves `forge` from `runtime.json` and then known user-tool directories, independent of inherited `PATH`.
`on_path_minimal` reports bare `forge` reachability for consumers such as project `statusLine`, not dispatcher health.

User-scope `enable`/`sync` may report one cleanup command per tracked legacy root, but never opens, edits, or enrolls
those roots. Doctor reports `runtime_hooks.cleanup_required` and `legacy_registrations` independently from
`double_fire_risk`. `forge extension status` remains the installation/tracking view and does not report migration state.
`forge extension status --json` is a schema-v3 object:

```json
{
  "schema_version": 3,
  "installations": [],
  "unmanaged_skill_packages": []
}
```

Both arrays are always present, including when a selected scope has no installation row. Each installation includes
sorted `managed_runtimes`, the durable `module_owners` list, a unique `modules` compatibility summary, and
`unattributed_surfaces`. The latter exposes only a migrated row's file/settings identity and reason, never its settings
value. For each tracked runtime skill package, status JSON includes `runtime`, `skill`, `target_dir`, `file_paths`,
`state`, `target_present`, `missing_file_paths`, `duplicate_dirs`, and `recovery`. Package state is `present`,
`missing`, `duplicate`, or `invalid-target`; human output mirrors the state and ownership-aware recovery. A
Forge-managed cross-scope duplicate reports the owning scope's disable command, while an untracked duplicate reports
remove-or-rename guidance unless its sentinel/tree proof permits the clean workflow above. `unmanaged_skill_packages` is
separate and uses the fixed fields `runtime`, `skill`, `target_dir`, `target_scopes`, `root_kind`, `shape`,
`provenance`, `collision_dirs`, `cleanup_eligible`, `cleanup_reason`, `cleanup_scope`, and `recovery`; absent values are
JSON `null`. A package root or descendant directory replaced by a symlink is `invalid-target`; enable, sync, and disable
refuse to traverse it. When a selected runtime root itself is a symlink, another non-directory type, or unreadable,
human status prints a `Root not scanned` line with its path/runtime/reason instead of claiming that no packages were
found. The fixed JSON object does not invent a package record for a root with no observable skill name. Missing roots
remain silently skipped. Symlink install mode remains supported because only tracked leaves are links; a dangling leaf
is `missing`, not `present`. Runtime-package health belongs to `extension status`; `extension doctor` does not emit
`skill_packages`. V3 tracking also requires every package path to stay under its package, include `SKILL.md`, and appear
in the canonical file ledger. Incoherent tracking is reported as corrupt state before status or mutation proceeds.

Status and clean discover current skill names without parsing package contents, then union them with the append-only
historical name set. If names-only source discovery is unavailable, they retain the historical set and continue;
installer planning still performs full source validation and checkout Git-eligibility gating before any write.

Blocking file, settings, module, and runtime-skill conflicts are a no-write boundary; a Codex hook-config conflict
remains a visible best-effort skip. Apply is not a filesystem transaction: tracking is committed only after all planned
files and settings have been written. If an environmental write fails partway through, the previous tracking row remains
authoritative and files created earlier in that attempt may be untracked. Repair the underlying error, inspect
`forge extension status`, and follow its per-package recovery. Use `forge clean` only when status marks the exact
package cleanup-eligible; otherwise remove or rename it deliberately. `--force` cannot adopt either case. An interrupted
update of an already tracked package can be repaired by sync.

### Session management

| Command                                 | Purpose                                                                                                                                                                                                                 |
| --------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `forge session start [name]`            | Create and start a new session (auto-named if omitted); accepts catalog `--model`, optional `--model-tier`, and creation authority flags                                                                                |
| `forge session resume [name]`           | Reattach or derive a fresh child with `--fresh`; accepts catalog `--model`/`--model-tier`; authority flags apply only with `--fresh`                                                                                    |
| `forge session fork <parent> [--name]`  | Fork a session (same dir + native resume by default; `--worktree` to isolate, `--resume-mode transfer` for curated context); accepts model and authority flags                                                          |
| `forge session adopt [conversation-id]` | Bind an unmarked Forge session to an existing native Claude conversation or Codex thread (`--name`, `--model`, `--yes`); the runtime is detected from on-disk evidence. Bare lists unbound Claude candidates (`--json`) |
| `forge session show [session]`          | Show session details and derived launchability (`--json`, `--field`); accepts name or UUID                                                                                                                              |
| `forge session list`                    | List sessions with derived launchability (`--scope workspace\|project\|all`; default `workspace`; `--json`)                                                                                                             |
| `forge session set <key> <value>`       | Set a mid-session override; immutable `launch.runtime` and authority intent cannot be introduced through overrides                                                                                                      |
| `forge session reset [key]`             | Reset overrides to intent; keyed authority paths are rejected and `--all` does not clear authority intent                                                                                                               |
| `forge session authority show [name]`   | Show the configured role, exact coverage inventory, journal support, and live launch support (`--json`)                                                                                                                 |
| `forge session authority set <name>`    | Assign `--role advisory\|producer` to an inactive session; advisory `--tier` defaults to `shell_closed`                                                                                                                 |
| `forge session authority clear <name>`  | Remove the complete authority designation from an inactive session                                                                                                                                                      |
| `forge session model show [name]`       | Show route intent, latest supported route commitment, labelled live-proxy fallback, provider-declared marking, and launch-scoped outbound effort (`--json`)                                                             |
| `forge session model history [name]`    | Show every strictly validated routing event in append order and its `supported\|unproven\|null` status (`--json`)                                                                                                       |
| `forge session delete <name>...`        | Delete Forge content and preserve native conversations. Named and bulk previews summarize Forge files. Add `--verbose` for the full inventory.                                                                          |
| `forge session purge <name>...`         | Preview Forge and verified native removals. Named and bulk previews list native paths. `--verbose` shows each inventory, `--json` emits the full preview, and `--yes` applies.                                          |
| `forge session clean --older-than N`    | Preview sessions older than N days. `--verbose` lists the full inventory and `--yes` applies.                                                                                                                           |
| `forge session repair`                  | Report session manifests missing from the index (`--json`); `--yes` re-indexes repairable and valid missing-worktree manifests. Scoped to the current Forge root                                                        |
| `forge session incognito [name]`        | Start an ephemeral session (automatic purge attempt after runtime exit); accepts catalog `--model`/`--model-tier`                                                                                                       |
| `forge session shell [name]`            | Open shell in sidecar container                                                                                                                                                                                         |

On `session delete`, `session purge` and `session clean`, `--force` permits dirty worktree removal and selects abandoned
worker leases for cleanup. The preview names each selected lease. A live worker still blocks its session.

`session list --json` and `session show --json` include an additive `launchability` field: `launchable`,
`missing_worktree`, or `unknown` when no validated recorded path is available. A valid manifest whose recorded worktree
is missing remains listed and keeps its name and conversation bindings. Human list/show output names the missing path
and recovery. Resume, fork, and launch refuse before session mutation until the checkout reappears; `session delete`
remains available, `session repair --yes` can restore a missing index row without recreating the checkout, and
`forge clean` reports but does not remove the valid degraded session.

Authority intent is a human control-plane setting. Authority-bearing creation, `authority set`, and `authority clear`
refuse inside a managed agent process; set/clear also require a target that is neither launching nor active. Advisory
authority inherits across `resume --fresh` and forks, while producer authority does not. An explicitly supplied child
role wins. Adoption is deliberately excluded: stop the native client, adopt it unmarked, then set authority before its
first managed resume. In-place resume accepts no authority flags.

`shell_closed` (the advisory default) denies every delivered tool except Claude's printed inspection and
conversation/control allowlists; Codex has no shell-backed inspection allowlist. `named_tools` denies only direct
mutation tools and reports shell/delegation/MCP/external-process gaps. See
[session authority](end-user/session.md#artifact-authority-for-managed-sessions) for setup, guarantees, and limits.

Note: `session resume --fresh --review` opens the per-child user-notes overlay (`children/<child>.notes.md`) in
`$EDITOR` before launching Claude; the AI snapshot stays read-only. Session-scoped memory activation lives under
`forge session memory` (enable/disable/status/report); top-level `forge memory` keeps the project-doc passport verbs.
Session transfer context lives under `forge session transfer`.

On Claude-runtime `start`, `resume`, `fork`, and `incognito`, `--model <catalog-id-or-alias>` selects the desired model
and launch route; `--model-tier haiku|sonnet|opus` is an optional tier disambiguator and requires `--model`. Explicit
`--proxy` is a strict route constraint, `--no-proxy` permits only direct Claude models, compatible inherited routing
wins, and a new Claude request without an explicit proxy stays direct. A non-Claude request may start the first
admissible packaged-catalog proxy and prints the resolved route on stderr before launch. `--no-launch` may still start
that proxy and persist route intent. Bare resume and inherited-route fork reuse stored neutral route intent rather than
selecting again; recovery preserves the complete intended lifecycle command when an explicit replacement is needed.
`session adopt --model` remains Claude-only. Codex start and resume accept `--model` for the selected provider.
OpenRouter expands catalog aliases, LiteLLM takes deployment names, and direct Codex takes native model IDs. See the
[managed Codex guide](end-user/codex_proxy.md#managed-sessions) for native overrides and resume defaults.

Forge `--model` is not Claude Code's in-conversation `/model`: the former resolves durable session launch routing before
the child starts; the latter changes runtime-native state inside an active Claude conversation.

Claude `start`, `resume`, `fork`, and `incognito`, plus Codex `start` and `resume`, accept launch-only `--effort` and a
`-- <runtime flags>` tail; neither is persisted. Claude levels are `low/medium/high/xhigh/max` (`claude --effort`);
Codex levels are `none/minimal/low/medium/high/xhigh/max` (`-c model_reasoning_effort=...`). Runtime flags Forge manages
(for example session identity, resume target, model, hooks, sandbox, or provider) are refused with the Forge equivalent.
Advisory-authority launches refuse any `--` tail, `--no-launch` refuses both, and route-recovery commands reproduce
both. On translated proxy routes `--effort` stamps `X-Forge-Effort-Source: client` so the proxy honors Claude's
per-request effort over the tier floor ([proxy guide](end-user/proxy.md#launch-effort-on-translated-routes)).

`session model show` adds an `effort` block with `status`, `reason`, `launch_id`, `backend_id`, and tier-keyed
`observations`. It queries a launch only when its routing commitment is proven; missing, legacy and unproven evidence
remain `unknown`. Human and `%` reads show the requested, applicable, derived, minimum, pre-clamp, supported, resolved
and applied levels, plus the tier source, wire parameter and model. These are temporary outbound observations, not
provider execution evidence. A valid observation without an effort parameter is `unset`; missing or unusable evidence is
`unknown`. Malformed route metadata can require a route fallback without discarding independently valid live effort.

Rewind resume is available on Claude sessions with `--strategy rewind --drop-last N`.
`forge session resume <parent> --fresh --strategy rewind --drop-last N` may create a same-directory child: Forge writes
a fresh truncated transcript UUID and resumes that UUID, not the parent's.
`forge session fork <parent> --worktree|--into <path> --strategy rewind --drop-last N` is cross-directory only;
same-directory and sidecar rewind forks are rejected. If the code-delta curation step fails, Forge falls back to plain
native resume/native-relocate and prints a code-delta-unavailable note.

`fork` and `start` accept the tier-1 launch controls alongside `--supervise`: `--cascade`, `--checker-model`,
`--checker-provider`, `--checker-effort` (`none/low/medium/high/xhigh`), `--supervisor-effort`
(`low/medium/high/xhigh/max`), and `--supervisor-runtime` (`claude_code/codex` -- the supervisor's consumer lane, frozen
at its first policy check; a fork's child gets its own binding). Launch-time `--cascade` sets the flag only; the runtime
hook escalates to the frontier when no plan exists yet (unlike `forge policy supervisor set <target> --cascade` or
`forge policy supervisor cascade on`, which resolves the plan eagerly). See [session.md](end-user/session.md).

Codex runtime ([session design §3.9](design_session_context.md#39-session-resume-context-management)):
`forge session start <name> --runtime codex` launches the interactive `codex` TUI (bare, or an interactive bridge with
`--resume-from <parent>`); adding `--task "…"` instead runs a headless first turn and requires `--resume-from`
(`--strategy` default `ai-curated`, `--sandbox` default `workspace-write`; Claude-only flags rejected).
`forge session resume <name>` reattaches the TUI; with `--task "…"` it runs the next headless `codex exec resume` turn.
`--task` is Codex-only.

### Workspace

| Command                     | Purpose                                                                  |
| --------------------------- | ------------------------------------------------------------------------ |
| `forge workspace worktrees` | List the Git worktree family with Forge session/active counts (`--json`) |

The workspace is derived from Git's common directory; Forge does not create or persist it. Registered worktrees remain
visible when their checkout path is currently missing, including Git's independent `locked` and `prunable` annotations.
Outside a Git repository, the command returns a single-directory workspace. Workspace activity aggregation and
`forge workspace status` are not available in this slice.

### Session transfer context

| Command                                      | Purpose                                                                    |
| -------------------------------------------- | -------------------------------------------------------------------------- |
| `forge session transfer show <parent>`       | Show the parent AI cache, or a child's composed view (`--child`, `--json`) |
| `forge session transfer regenerate <parent>` | Rebuild the parent cache only (defaults to its current strategy/depth)     |
| `forge session transfer edit <parent>`       | Edit a child's user-notes overlay in `$EDITOR` (`--child`)                 |
| `forge session transfer diff <parent>`       | Show cache-vs-child-snapshot drift (`--child`)                             |

`forge session transfer` and `forge memory` are the two halves of session continuity: `forge memory` curates project
docs; `forge session transfer` assembles resume/fork context. Every verb takes a parent session argument.
`show`/`regenerate` default to the parent cache; `edit`/`diff` resolve a child (inferred when the parent has exactly
one, else `--child`).

### Memory management

Project-doc passports (project-scoped, git-tracked; sessionless):

- `forge memory track <path>`: author a project passport on a Markdown doc, sessionless (`--strategy`, `--intent`,
  `--writers`, `--propose`, `--shadow-path`). A new passport also receives missing `type`, `title`, and `description`
  envelope fields; re-track does not migrate an existing passport. Every passport-writing track and explicit upgrade
  rejects logical/resolved `index.md` or `log.md` basenames case-insensitively; proposal shadows reject those targets.
  Legacy passports at reserved paths remain available to show, remove, and a flag-free no-op track.
- `forge memory list`: list passported memory docs under scan roots (`--json`).
- `forge memory shadows list|show|review`: list accumulated shadow proposals, inspect one doc's proposals, or curate
  them (`--scope`, `--for`, `--curate`, `--show-latest`, `--effort` with `--curate`).
- `forge memory passport show|remove`: inspect or remove the project passport embedded in a memory doc (`--json`).
  Removal deletes only `forge_memory`; outer metadata remains.
- `forge memory passport upgrade <path>`: explicitly add missing envelope fields to an existing valid Markdown passport.
  The raw `forge_memory` value is preserved, and an already-complete envelope is an exit-0 no-op.

### Session memory

Session-scoped activation and reports (whether the memory writer runs for a session):

- `forge session memory enable|disable`: toggle session memory auto-update (`--session`, resolves the current session).
  `enable` takes `--effort` (`claude --effort` for the writer; updates effort even when already enabled in the same
  mode).
- `forge session memory status`: show memory activation across sessions (`--scope`, `--json`).
- `forge session memory report`: inspect memory writer review reports for a session (`--latest`, `--all`, `--json`).
  `--json` emits the latest report's path + content, or the report list under `--all`. Flattened leaf (the former
  `forge memory report show`).

### Session lane

Per-consumer lane placement (session-owned `intent.consumer_lanes`). An explicit supervisor lane freezes at the first
registered policy check; auxiliary-consumer lanes freeze at first real dispatch. Binds a Forge LLM-work consumer --
`supervisor`, `memory_writer`, `shadow_curation`, `team_supervisor` (hyphens accepted) -- to a
`(runtime, backend, model)` lane:

- `forge session lane set --consumer <id>` (`--runtime`, `--backend`, `--session`): record a consumer's requested lane.
  `--backend claude-max` attributes a keyless+direct run to a Claude Max subscription
  (`billing_mode=subscription_quota`); rejected once a *different* lane is frozen. The general surface for all four
  consumers -- the supervisor also has `forge policy supervisor set <target> --runtime/--backend` (same slot).
  `--runtime codex` selects a real `codex exec` dispatch arm, but only for consumers that declare a codex lane -- the
  `supervisor` (T4), `shadow_curation` (T6b, read-only), and `memory_writer` (T6c, read-only for review-only /
  workspace-write for augment); only `team_supervisor` has no codex lane and rejects it.
- `forge session lane show` (`--session`, `--json`): each consumer's requested (`intent`) and frozen (`confirmed`) lane,
  flagging drift and (supervisor-only) a T7 `degraded` overlay when its spent codex lane is routed to the default.
- `forge session lane clear --consumer <id>` (`--session`): drop a consumer's requested lane (an already-frozen binding
  stays until it resets next session).

### Proxy management

| Command                              | Purpose                                                 |
| ------------------------------------ | ------------------------------------------------------- |
| `forge proxy create <template>`      | Create/start a proxy; optional JSON smoke result        |
| `forge proxy list`                   | List all proxies (`--json`)                             |
| `forge proxy show <id>`              | Show proxy configuration (`--json`, `--raw`)            |
| `forge proxy edit <id>`              | Edit proxy overlay in $EDITOR                           |
| `forge proxy set <id> <key>=<value>` | Set a proxy configuration value                         |
| `forge proxy start <id>`             | Start server for existing proxy                         |
| `forge proxy stop <id>`              | Stop server; retain ownership on failure                |
| `forge proxy delete <id>...`         | Stop then delete; retain last ownership if stop fails   |
| `forge proxy validate <id>`          | Validate proxy configuration                            |
| `forge proxy metrics [id]`           | Show runtime metrics (`--json`)                         |
| `forge proxy audit show [id]`        | Show redacted audit records (hashes/counts, no secrets) |
| `forge proxy audit diff [id]`        | Show system/tool drift + override mutations over time   |
| `forge proxy template list`          | List available templates                                |
| `forge proxy template show <name>`   | Show template configuration (`--raw`)                   |
| `forge proxy template edit <name>`   | Customize a template (copy-on-first-edit)               |
| `forge proxy template reset <name>`  | Reset template to built-in defaults                     |

`proxy stop` exits non-zero without clearing its registry row when termination is refused or fails. `proxy delete`
removes a last live registry/config owner only after its required stop succeeds; a stop failure omits the `Deleted`
claim. Default adopted detach, `delete --no-kill`, and deletion of one live shared-port alias intentionally leave the
process running and succeed. Multi-delete continues other IDs, reports deleted/failed totals, and exits non-zero if any
required stop fails.

`proxy create` and `proxy start` accept `--smoke-test --smoke-endpoint messages|responses`. A bare check targets
Messages except on an explicit Responses profile. The human result identifies the endpoint, and create JSON includes
`smoke_test` with `passed`, `detail` and `endpoint`. If live discovery fails before selecting an endpoint, its value is
`null`. Failed verification exits nonzero and retains the proxy. `--no-start` creates configuration only.

Bare `forge proxy metrics --json` always returns a mapping from every registered proxy ID to its metrics object, using
`null` for an unreachable proxy; this shape is the same for zero, one, or many registrations. Selecting an ID returns
that proxy's raw metrics object instead. JSON uses a non-rendering stdout path, so whitespace and bracket-rich metric
values are not wrapped or interpreted as terminal markup. The human view shows configured spend caps and the setting to
change when a reject cap blocks new generations.

### Telemetry

`forge telemetry` groups operator observability surfaces: per-session activity, reported request costs, and local
provider traces. `activity` is best-effort per-session attribution; `costs show` is the authoritative reported spend
view, including direct requests such as Jev unless a proxy ID filters them out. JSON output from activity/cost views
includes `skipped_legacy_schema` when older downstream telemetry was fenced from the current backend-instance schema
instead of reattributed.

| Command                                      | Purpose                                                                                                                    |
| -------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------- |
| `forge telemetry activity [session]`         | Per-session two-pane activity: operation outcomes + model calls/cost/lane (`runtime`/`billing_mode`; `--json`, `--period`) |
| `forge telemetry costs show [id]`            | Show cost summary (`--period`, `--by-model`, `--by-verb`, `--json`)                                                        |
| `forge telemetry costs reset`                | Wipe cost, usage, upstream/downstream telemetry (`--yes`, `--dry-run`)                                                     |
| `forge telemetry trace list`                 | List recent provider traces (`--session`, `--root-run-id`, `--period`, `--limit`, `--json`)                                |
| `forge telemetry trace show <request_id>`    | Show one trace record (`--json`)                                                                                           |
| `forge telemetry trace explain <request_id>` | Local-only provenance narrative for a request (`--json`)                                                                   |

The cost view defaults to the by-verb human table; `--by-verb` is its explicit spelling, and it cannot be combined with
`--by-model`. A verb's `run(s)` count is the number of unique joined `forge_run_id` values, while `reqs` counts
downstream request rows. JSON always retains both `by_verb` and `by_model` summaries.

Metadata-only, owner-only diagnostics read from downstream telemetry under `~/.forge/telemetry/downstream/`. `explain`
answers "what happened to this request?" from local records only -- no remote lookup. `--session` matches the hashed
session *label*; use `--root-run-id` for an exact match.

### Claude Code management

| Command                           | Purpose                                     |
| --------------------------------- | ------------------------------------------- |
| `forge claude start --proxy <id>` | Launch Claude configured for a proxy        |
| `forge claude start --no-proxy`   | Launch Claude without proxy (Anthropic API) |
| `forge claude preset show`        | Show current settings preset (`--raw`)      |
| `forge claude preset edit`        | Edit settings preset in $EDITOR             |
| `forge claude preset reset`       | Reset preset to built-in defaults           |

### Codex management

| Command                          | Purpose                                                                                      |
| -------------------------------- | -------------------------------------------------------------------------------------------- |
| `forge codex status`             | Inspect Codex binary, config, and Forge hook registration (`--scope`, `--all`, `--json`)     |
| `forge codex start --proxy <id>` | Launch the Codex TUI routed through a Responses-capable proxy (`--sandbox`, `-- codex-args`) |

For OpenRouter, `forge codex start --proxy <id>` uses the proxy's default model, standard service tier and embedded
Codex server. Pass `-- -m gemini-carbon` or its full slug `-- -m google/gemini-4-carbon` to select Carbon. Use
`-- -c 'service_tier="flex"'` to request another tier. `forge proxy metrics <id>` shows the credit cap, and
`forge telemetry trace show <request-id>` shows both slugs on a configured ZDR fallback.
[Codex proxy settings and missing-cost recovery](end-user/codex_proxy.md)

`status` is read-only and reports registration from a static config read; it never claims enrollment. Default scope is
the detected Forge install scope (else user); `--scope user|project|local` and `--all` widen it. Prove enrollment
empirically with `forge runtime preflight codex --verify-enrollment`.

`start --proxy <id-or-template>` launches the Codex TUI routed through any direct OpenRouter proxy or the local
Responses passthrough profile. It is **sessionless and scrubbed** — the proxy owns upstream auth, so no native
codex/OpenAI login is required or leaked. It hard-blocks a codex older than the proxy-contract-validated version
(≥0.141.0) before starting a proxy, auto-defaults `-m` from the proxy's default tier (override with `-- -m <model>`),
and accepts `--sandbox read-only|workspace-write|danger-full-access` (default `workspace-write`). For a managed session,
use `forge session start <name> --runtime codex --proxy <id-or-template>`. Use `--no-proxy` or omit both flags to select
native auth. Both forms of `forge session resume <name>` use the saved route and reject route-selection flags.
[Managed sessions](end-user/codex_proxy.md#managed-sessions)

### Runtime management

| Command                         | Purpose                                                                                         |
| ------------------------------- | ----------------------------------------------------------------------------------------------- |
| `forge runtime list`            | List detected agent runtimes and their static capability matrix (`--json`)                      |
| `forge runtime preflight codex` | Check native headless Codex auth, hook seam, and Responses readiness (`--json`, `--proxy <id>`) |

`list` reports installed versions plus interactive, headless, hook, pre-tool policy, usage, resume, general
`install_scopes`, and dedicated `skill_scopes` capabilities for Claude Code and Codex. Human output shows `SCOPES` and
`SKILL SCOPES` separately; JSON includes both fields plus curated-transfer support and the full static runtime record.
It is an inventory surface, not a dynamic auth-readiness check. Codex skill scopes are user/project; Codex runtime hook
registration itself remains user-scope-only.

`preflight codex` is the dynamic readiness surface. It resolves native Codex auth, reads `codex doctor`, reports the
hook seam, and exits non-zero when Codex is not ready. A direct preflight refreshes the cached readiness used by Codex
consumer-lane dispatches. `--proxy <id>` reads the existing proxy configuration and checks that it exposes a compatible
Responses ingress; it starts nothing and does not replace the direct-readiness cache. `--verify-enrollment` goes beyond
static hook registration by running one cheap `codex exec` turn and confirming by effect that the user-scope
SessionStart hook fired. Stop-mode enrollment separately requires UserPromptSubmit, PreToolUse, PostToolUse and Stop
receipts from that same probe, reported as `stop_review_enrolled`; ordinary `enrolled` still describes SessionStart.
With `--json`, ordinary preflight emits the secret-free readiness record; enrollment verification emits these results.

### Model management

`forge model catalog` lists Forge's static model catalog: canonical model ids, aliases, provider defaults, context
windows, and model capabilities. `forge workflow list-models` is separate: it checks runtime readiness for workflow
runners.

| Command                                          | Purpose                                                                                    |
| ------------------------------------------------ | ------------------------------------------------------------------------------------------ |
| `forge model catalog`                            | List the static model catalog (`--json`)                                                   |
| `forge model backend list`                       | List model backends and managed local processes (`--json`)                                 |
| `forge model backend show <backend-or-process>`  | Show backend details or managed process details (`--raw`)                                  |
| `forge model backend test-auth <backend>`        | Check backend credentials and run a reachability/auth probe (`--json`)                     |
| `forge model backend create <adapter>`           | Create local backend adapter config                                                        |
| `forge model backend start <backend-or-adapter>` | Start a local lifecycle backend or adapter config                                          |
| `forge model backend stop <process-id>...`       | Stop live managed local processes by id, or all with `--all`                               |
| `forge model backend delete <adapter>`           | Delete local backend adapter config, stopping matching managed processes first             |
| `forge model backend reconcile <backend>`        | Join local telemetry to a backend's remote record (`--request-id`/`--remote-id`, `--json`) |

### Policy enforcement

| Command                                                                                                       | Purpose                                                                                                                                                                                                 |
| ------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `forge policy enable --bundle <name>`                                                                         | Enable policy enforcement for current session                                                                                                                                                           |
| `forge policy disable`                                                                                        | Disable policy enforcement                                                                                                                                                                              |
| `forge policy status`                                                                                         | Show current policy state (`--json`)                                                                                                                                                                    |
| `forge policy list`                                                                                           | List available bundles and rules (`--json`)                                                                                                                                                             |
| `forge policy check --bundle <name> -f <path>`                                                                | Evaluate policies on demand; exactly one of `--file` / `-f` or `--diff` is required; multi-file diffs are evaluated per file, tests-first (`--json` includes `files_checked` and violation `file_path`) |
| `forge policy supervisor status`                                                                              | Show supervisor config + the bound `(runtime, backend, model)` lane (frozen binding, else intent/default; `not executable` on drift; T7 `degraded` line when the codex lane is spent; `--json`)         |
| `forge policy supervisor evaluate -f <path> -r <id>`                                                          | Evaluate file against approved plan                                                                                                                                                                     |
| `forge policy supervisor set [target] [--plan <file>]`                                                        | Set persistent supervisor for session                                                                                                                                                                   |
| `forge policy supervisor set <target> --source-runtime codex --runtime codex --model <id> --auth-mode <mode>` | Native planning-source review; explicit `subscription-only` or `api`, with [bounded support](end-user/native_supervision.md)                                                                            |
| `forge policy supervisor auth login --runtime codex --confirm-extra-usage-off`                                | Create an independently authenticated, private reviewer login; operator asserts extra usage is off                                                                                                      |
| `forge policy supervisor auth status --runtime codex [--json]`                                                | Read dedicated reviewer readiness without inference or credential output                                                                                                                                |
| `forge policy supervisor auth logout --runtime codex`                                                         | Log out the dedicated reviewer and clean its owned inputs; refuse an active review lease                                                                                                                |
| `forge policy supervisor set --plan <file> --model <id>`                                                      | Plan-only review; actual model/tier selection for Claude or Codex                                                                                                                                       |
| `forge policy supervisor set --plan <file> --trigger stop`                                                    | Opt-in host Codex review once per explicit turn; `pre-tool-use` restores per-edit mode; omission preserves the saved trigger                                                                            |
| `forge policy supervisor set --plan <file> --auth-mode subscription-only`                                     | Verified personal Claude login, direct `claude-max`, no API fallback; host only                                                                                                                         |
| `forge policy supervisor cascade on/off`                                                                      | Toggle the tier-1 plan check (cascade)                                                                                                                                                                  |
| `forge policy supervisor cascade on --checker-effort <lvl>`                                                   | Tier-1 checker effort (`none/low/medium/high/xhigh`); also on `set`                                                                                                                                     |
| `forge policy supervisor set <target> --supervisor-effort <l>`                                                | Frontier effort validated for the selected runtime/model                                                                                                                                                |
| `forge policy supervisor set <target> --runtime <r>`                                                          | Set the supervisor consumer lane (`claude_code/codex`); rejected once the lane is frozen                                                                                                                |
| `forge policy supervisor set <target> --backend <b>`                                                          | Set the supervisor lane backend (`claude-max` = declared subscription lane; inherited keys still select API); rejected once the lane is frozen                                                          |
| `forge policy supervisor off / on`                                                                            | Suspend/resume supervisor (preserves config)                                                                                                                                                            |
| `forge policy supervisor remove`                                                                              | Remove supervisor entirely                                                                                                                                                                              |
| `forge policy supervisor reset-review [--yes]`                                                                | Preview or record pending Stop work as unreviewed; a new explicit turn takes a fresh baseline; current spending is preserved (`--session`, `--json`)                                                    |
| `forge policy supervisor reload`                                                                              | Reload latest relevant approved plan                                                                                                                                                                    |
| `forge policy supervisor reload --from <path>`                                                                | Reload plan from explicit file                                                                                                                                                                          |
| `forge policy shadow show [session]`                                                                          | Show shadow-audit disagreements (`--all`/`--json`)                                                                                                                                                      |
| `forge policy shadow status [session]`                                                                        | Show shadow sample rate + pending/done audit counts (`--json`)                                                                                                                                          |

### Workflow

| Command                              | Purpose                                                                           |
| ------------------------------------ | --------------------------------------------------------------------------------- |
| `forge workflow panel [targets]`     | Fan out review to multiple models                                                 |
| `forge workflow analyze [topic]`     | Deep single-model analysis                                                        |
| `forge workflow debate [subject]`    | Adversarial evaluation with stance workers                                        |
| `forge workflow consensus [subject]` | Two-round multi-model convergence                                                 |
| `forge workflow list-models`         | Show workflow worker readiness (`--json`; `--available` keeps only ready workers) |

Workflow model specs declare a worker runtime and support proxy-backed Claude workers, explicit direct Claude workers,
and the opt-in runtime-native `codex` worker. The default set is unchanged and remains Claude-backed. Codex selects its
own model, runs read-only, and requires a fresh cached `forge runtime preflight codex`; `--context resume:<uuid>` with
any Codex worker fails closed and names `--context blind` as the recovery.

All four execution commands accept `--proxy <proxy_id>`. It overrides preferred-proxy and route-scan selection for
proxy-backed workers; direct Claude and Codex workers warn and ignore it. `--effort <level>`
(`low/medium/high/xhigh/max`) applies only to Claude worker argv. Mixed runs share one five-child concurrency and
cancellation domain. `forge workflow list-models [--json] [--available]` reports readiness and runtime; `--available`
keeps only workers whose runtime prerequisites and routing are usable. In execution JSON, `resolved_models` includes
`runtime`; the unpinned Codex entry reports `resolved_model: null` and `model_selection: "runtime_default"`.

### Search

| Command                      | Purpose                                                         |
| ---------------------------- | --------------------------------------------------------------- |
| `forge search query <query>` | Search transcripts (table; `--json` for JSON)                   |
| `forge search rebuild-index` | Full index rebuild from artifacts                               |
| `forge search status`        | Show index statistics                                           |
| `forge search clean`         | Preview orphaned documents; `--yes` to prune; `--json` for JSON |

A malformed document, BM25, content, or index-state store encountered by project-scoped `search query` or
`search status` is a failure in both output modes. Human diagnostics use stderr; `--json` emits one error object on
stderr with empty stdout; both exit non-zero and name `search rebuild-index`. A missing index or an empty successful
result still exits zero, and `query --scope all` keeps its skip-and-continue partial-result policy.

### System

| Command                          | Purpose                                                                                                         |
| -------------------------------- | --------------------------------------------------------------------------------------------------------------- |
| `forge info`                     | Show global system information (`--json`)                                                                       |
| `forge clean`                    | Preview/remove orphaned state (`--scope`, `--yes`, `--json`)                                                    |
| `forge config`                   | Manage global runtime preferences                                                                               |
| `forge config show`              | Show effective config plus downstream-retention status (`--raw`, `--json`)                                      |
| `forge config set`               | Set a top-level or dotted runtime key; skill modes are `explicit` or `model`                                    |
| `forge config edit`              | Validate and replace the user-owned runtime config                                                              |
| `forge config reset`             | Reset one top-level key or the whole runtime config                                                             |
| `forge config migrate-retention` | Preview/apply legacy proxy-retention migration (`--yes`, `--json`)                                              |
| `forge auth login`               | Store credentials for LLM providers                                                                             |
| `forge auth status`              | Show credential status per provider                                                                             |
| `forge auth logout`              | Remove one stored profile (`--profile <name>`; `--yes` skips confirmation)                                      |
| `forge auth profiles`            | List stored profile names, key counts, and the active profile (`--json`)                                        |
| `forge logs show`                | Show log file locations/status (`--json`); notes per-proxy request-diagnostics capture (redacted, no plaintext) |
| `forge logs clean`               | Preview log cleanup; `--yes` to remove files; `--older-than DAYS` to filter by age                              |

`forge clean --yes --json` still emits its result object on stdout and exits 1 when either `failed` or
`skipped_project_compatibility` is non-empty.

`forge auth logout` defaults to the active/default stored profile and removes only that entry from
`~/.forge/credentials.yaml`; environment variables are unaffected. `forge auth profiles --json` exposes the same saved
profile inventory as structured output.

The `unmanaged_skill_packages` category contains only untracked runtime package directories whose Forge sentinel, exact
tree, payload bytes/modes (or bounded cache-reset dangling links), path shape, absent ownership, and cleanup scope were
verified. Report-only observations remain exclusive to `forge extension status`. Scope mapping is:

| Clean scope | Runtime skill roots included                                                                 |
| ----------- | -------------------------------------------------------------------------------------------- |
| `project`   | Claude project/local and Codex project targets at the current Forge root; never user targets |
| `workspace` | The same targets for GC-known roots in the current logical workspace; never user targets     |
| `all`       | Project/local targets for every GC-known root plus both fixed user targets                   |

Project/local package items remain counted in preview when project compatibility refuses them and are excluded from
apply; fixed user items are global and independent. Apply rebuilds the report, snapshots each candidate's filesystem
identity, anchors its real runtime root, then revalidates ownership, provenance, contents, path shape, identity, and
compatibility immediately before each exact-directory removal. A candidate that becomes tracked before the fresh scan
disappears without failure; drift after that scan is preserved and reported as a failed item. If clean first removes a
corrupt `installed.json`, run clean again: package detection stays disabled until valid or absent tracking can prove
ownership.

### Internal (hidden from `forge --help`)

| Command                   | Purpose                                                         |
| ------------------------- | --------------------------------------------------------------- |
| `forge hook <name>`       | Hidden hook-handler surface invoked by the installed dispatcher |
| `forge status-line`       | Generate status line output                                     |
| `forge memory-writer run` | Run the memory writer for a completed session                   |

**Design principles:**

- **Narrow global config** -- `forge config` owns runtime preferences, shared telemetry lifecycle, and skill invocation
  policy; routing stays per-proxy and workflow state stays per-session
- **Explicit verbs** -- non-leaf groups print help; leaves perform the action
- **Launch through Forge** -- `forge session start`, `forge session resume`, or `forge claude start --proxy` sets up env
  vars correctly

---

## 2. Direct Command Reference

Extracted from [design.md §3.11](design.md#311-direct-commands-userpromptsubmit-dispatcher). Design goal, mechanism, and
scope rationale remain in design.md.

### 2.1 Scope policy table

- **Session / plan**: allow `%session list`, `%session show [name]`, `%session model show [name]`, and `%plan`.
- **Proxy**: allow read-only `%proxy list`, `%proxy show`, and `%proxy audit show/diff`; disallow `%proxy create`,
  `%proxy edit`, `%proxy set`, and `%proxy delete`.
- **Policy / verification**: allow `%policy status`, `%policy enable`, `%policy disable`, `%policy check`,
  `%policy supervisor`, and `%cancel-verification`.
- **Cleanup**: allow `%clean [--scope workspace|project|all]` as a read-only report. Destructive cleanup stays in the
  terminal via `forge clean --yes`.
- **Utilities / config**: allow `%h`, `%help`, and `%config`.

### 2.2 Current shipped commands

%-only utilities:

- `%h` / `%help`: show direct command help
- `%config`: show effective runtime config (read-only)

Shared commands (mirrors CLI syntax):

- `%session list` (calls the same command-core op as `forge session list`)
- `%session show [name]` (defaults to the current session)
- `%session model show [name]` (bounded read-only route/marking/effort summary; defaults to the current session; no maps
  or history dump)
- `%plan` (shows the current session's recorded plan file path)
- `%proxy list` (read-only: shows available proxies)
- `%proxy show <id>` (read-only: shows proxy details and tier mappings)
- `%proxy audit show|diff [id]` (read-only: recent audit metadata / wire changes; metadata only, never secrets)
- `%policy status` (shows current policy config and state)
- `%policy enable --bundle tdd [--permissive]` (enables policy enforcement)
- `%policy disable` (disables all policies for the session)
- `%policy check [--staged] [--bundle <name>]` (diagnostic policy evaluation against git diff)
- `%policy supervisor <target>` (set supervisor), `off` (suspend), `on` (resume), `remove` (delete)
- `%policy supervisor reload [path]` (reload latest approved plan, or from explicit path)
- `%cancel-verification` (bypasses the active Stop-hook verification loop)
- `%clean [--scope workspace|project|all]` (read-only: shows orphaned state report, default scope=project)

`%session list` and `%session show` include the same derived launchability marker as their terminal counterparts. For a
missing recorded worktree, the hook payload also names the path and the recreate-or-delete recovery choices so an
assistant does not need to attempt a resume to discover that the session cannot launch.

---
