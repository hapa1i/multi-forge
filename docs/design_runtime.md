# Forge Runtime and Routing Design

Canonical proxy, backend, model-routing, shared-client, subprocess, and isolation contracts.

Subprocess transport selection and consumer-lane contracts live in [subprocess routing](design_subprocesses.md). This
entry point retains proxy/backend lifecycle, model catalogs, configuration, and isolation.

---

## Runtime and routing contracts

#### 3.6.3 Proxy lifecycle UX

**Implemented:**

```bash
# List proxies
forge proxy list

# Create a proxy from template with optional per-tier overrides
forge proxy create litellm-openai \
  --opus-reasoning high \
  --sonnet-temperature 0.7
```

**Also implemented:**

```bash
# Start Claude pinned to this proxy
forge claude start --proxy <proxy_id>

# Edit proxy config
forge proxy edit <proxy_id>
# OR: forge proxy set <proxy_id> tier_overrides.opus.reasoning_effort=high

# Delete proxy
forge proxy delete <proxy_id>
```

**Stop/delete ownership contract.** A required process stop that is refused or fails exits non-zero and keeps the
registry row and proxy configuration as actionable ownership. `delete` decides shared-port ownership under the registry
lock; when the target is the last live reference and termination is required, it completes that stop before removing the
row or overlay. A later overlay-removal failure restores the row with stopped state when termination already succeeded.
Default adopted detach, explicit `--no-kill`, already-stopped processes, and deletion while another live same-port alias
remains are intentional successful outcomes. Multi-delete continues independent targets but exits non-zero and reports
failures if any required stop fails.

**Smoke results.** On reuse, adoption or spawn, `proxy create --json --smoke-test` emits one creation result with a
`smoke_test` object containing `passed`, `detail` and `endpoint`. The endpoint is `messages` or `responses`. It is
`null` if discovery fails before a bare probe can select one. In human mode, create and start print
`Smoke testing upstream LLM...` before the probe, then report the path and detail, for example
`Smoke test passed (/v1/messages) hi`. A failed probe exits nonzero and retains the proxy. Messages can retry once.
Direct OpenRouter Responses sends at most one create. A config-only `--no-start` skips the probe.

**Translated request-metadata contract.** The `openai_translated` route carries the inbound User-Agent through internal
`_user_agent` metadata for both LiteLLM (local or remote) and OpenRouter clients. The adapter strips control characters
and caps the upstream value at 256 characters. This is a narrow identity relay, not general header passthrough:
authorization, API keys, cookies, and internal `X-Forge-*` correlation headers do not enter it, and the Anthropic-native
and Responses passthrough allowlists are unchanged.

**Translated authentication-refresh contract.** A running proxy caches at three layers: `TierClientFactory` holds one
adapter per `(model, tier)`, each adapter's core client holds one HTTP client, and `CredentialManager` holds one entry
per credential provider. A core client that classifies an upstream failure as authentication invalidates its provider's
credential entry and discards its own HTTP client, so its next request resolves the credential again. A non-streaming
Messages request also retries once through `TierClientFactory.invalidate_and_retry`, which evicts and rebuilds only the
failed `(model, tier)` adapter with that tier's hyperparameters. A streaming failure reaches the caller as an
`authentication_error` chunk without a retry. Other cached adapters sharing the credential stay cached, and each
recovers after its own first classified failure. Recovery has three limits:

- **Classification is textual.** A failure counts as authentication only when its error text contains `authentication`
  or `unauthorized`; the HTTP status is not consulted. LiteLLM gateway rejections (`Authentication Error, ...`) match.
  OpenRouter's documented messages for a deleted, disabled, or expired key (`Invalid API key`, `User not found.`,
  `API key expired`) do not. Those requests fail as provider errors, and the adapter keeps its key until the factory and
  credential cache TTLs expire or the proxy restarts.
- **Concurrent requests.** Requests already in flight on a stale HTTP client when the first failure discards it are each
  rejected or aborted.
- **Credential source.** Resolution follows the precedence in
  [design_installation.md §A.6](design_installation.md#a6-credentials-and-connection-values-369). The credential file is
  read on every resolution, but a key in the proxy process's environment cannot change until the proxy restarts.

**Launch-time auto-start (lookup-or-start).** `--proxy` (session start/resume/fork, `forge claude`) and
`--supervisor-proxy` (session start/fork, `forge policy supervisor set`) accept a template name. When the name is a
template, the launcher routes through `ensure_proxy()` → `start_proxy()` (reuse a live proxy, else adopt/spawn) instead
of a lookup-only `resolve_proxy()`. This makes a template name with no running proxy — or a registry entry marked
`healthy` that is no longer reachable — start a live proxy rather than fail. A bare proxy_id is still presence-only
(revive with `forge proxy start <id>`); a name matching neither a proxy nor a template fails with a
`forge proxy template list` hint.

**Overlay boundary:** You do NOT edit internal templates/model catalog—only your proxy overlay.

> **Configuration reference details** — proxy overlay schema, template inventory, confusion traps, secrets, runtime
> config (`~/.forge/config.yaml`), model catalog, and status line guidance are in
> [design_runtime.md §A](design_runtime.md#a-configuration-reference).

### 3.7 Proxy runtime truth

When reachable, live proxy `GET /` is authoritative for tier→model mappings and context windows; caches are not:

```json
{
  "is_proxy": true,
  "status": "running",
  "template": "openrouter-gemini",
  "provider": "openrouter",
  "proxy": { "proxy_id": "<id>", "template": "openrouter-gemini", "base_url": "http://localhost:<port>" },
  "wire_shape": "openai_translated",
  "intercept_mode": "passthrough",
  "intercept": { "mode": "passthrough", "can_inspect": { "...": "..." } },
  "capabilities": { "responses_ingress": true },
  "endpoints": {
    "messages": { "wire_shape": "openai_translated", "thinking_blocks_preserved": false },
    "responses": { "wire_shape": "openai_responses_passthrough", "thinking_blocks_preserved": true }
  },
  "tiers": {
    "haiku": { "model": "google/gemini-4-hydrogen", "context_window": 1048576 },
    "sonnet": { "model": "google/gemini-4-neon", "context_window": 1048576 },
    "opus": { "model": "google/gemini-4-neon", "context_window": 1048576 }
  },
  "runtime": {
    "backend_id": "openrouter",
    "configured_tier_mappings": { "...": "..." },
    "tier_mappings": { "...": "..." },
    "model_alternatives": { "sonnet": { "gemini-4-carbon": "google/gemini-4-carbon" } },
    "data_policy": { "zdr": "required", "zdr_fallbacks": {} },
    "responses_policy": {
      "required_zdr": true,
      "zdr_fallbacks": { "...": "..." },
      "requested_default_model": "google/gemini-4-neon",
      "requested_tier_mappings": { "...": "..." },
      "requested_model_alternatives": { "...": { "...": "..." } },
      "on_unreported_cost": "reject",
      "unreported_cost_observed": false,
      "cost_scope": "openrouter_credit"
    }
  }
}
```

**Key points:**

- Proxy and session state remain independent; status tools read both (see §3.6.2).

- `runtime.backend_id`, `runtime.tier_mappings`, and `runtime.model_alternatives` are secret-free effective loaded
  routing facts. The exposed tier and alternative targets include the same active ZDR substitutions used for dispatch.
  Older responses that omit the additive fields remain readable, but callers label config or launch-commit recovery as
  fallback rather than live runtime evidence.

- `responses_policy.requested_*` publish the configured tier defaults and alternatives before ZDR substitution. A Codex
  launch resolves a model name without an OpenRouter catalog route, such as `claude-opus`, through these maps. Dispatch
  then applies `zdr_fallbacks`, so a fallback remains visible as requested versus dispatched. Older listeners omit the
  maps; malformed maps make the policy incomplete.

- Known optional tier keys may be present with an empty string when that tier has no route. Runtime-truth readers omit
  those empty entries from the exposed mapping without rejecting the otherwise authoritative response; unknown keys,
  non-string values, or a map with no nonempty route remain non-authoritative.

- Top-level `status` is `running` when downstream retention resolves and completes without an enforcement error; it is
  `degraded` when retention resolution or pruning fails. Degraded retention remains reachable and keeps the proxy
  identity fields available; the nested `downstream_retention` object carries the recovery detail.

- Spend cap rejections return HTTP 429 with `error.type=spend_cap_exceeded`

- Warn-mode spend caps allow the request and attach `X-Spend-Warning`

- `GET /` retains the legacy profile's `wire_shape` and `intercept`. The `endpoints.messages` report describes the
  actual Messages wire shape, reasoning preservation and inspection. Native Anthropic passthrough preserves signed
  thinking. All other profiles translate Messages and drop signed thinking.

- A direct OpenRouter source enables `POST /v1/responses` across profiles. For older snapshots, an exact OpenRouter
  provider with an absent backend uses the saved upstream subject to direct URL validation. Explicit conflicting
  backends are ineligible. The local Responses source additionally requires `openai_responses_passthrough` and relays
  subresources. Both routes preserve request JSON values and stream upstream SSE incrementally through the shared
  `proxy.sse_framing` framer. Local LiteLLM reports cost through `x-litellm-response-cost`.

- `capabilities.responses_ingress` advertises live availability and `endpoints.responses` describes the available route.
  Responses preserves opaque reasoning and bypasses body audit. Direct OpenRouter strips native identifiers, enforces
  model and tool policy, and refuses background creates. The explicit Responses profile keeps its historical bare smoke
  target. For a verified direct OpenRouter route the launcher defaults Codex to the standard service tier and selects
  the embedded server when the CLI supports `--no-daemon`. Explicit launch options take precedence. Managed Codex checks
  the recorded ID and template at its loopback address on every resume. Forge passes run and root IDs as provider
  headers to that listener. The listener consumes the headers before forwarding the request.
  [Operator contract](end-user/codex_proxy.md)

**Marking-practice separation.** Runtime truth identifies effective routes; it does not classify provider practices. The
package-owned `core/data/model_practices.yaml` separately records dated, source-linked provider declarations under
conjunctive runtime/route/backend/billing scope. Route journals snapshot the declaration resolved at launch, while
terminal reads compare that snapshot with the current catalog. Live marking entries are generated only from the new
authoritative runtime maps; config and route-commit fallbacks stay visibly non-live. The initial production catalog is
valid and intentionally empty, so every model resolves to `unknown` until a separately reviewed source change lands. An
`effective_from` date becomes eligible on that UTC calendar date.

**Tier selection precedence:**

1. Request explicit tier (model name contains `haiku|sonnet|opus`)
2. Valid projected `X-Forge-Model-Tier` from a managed launch
3. Proxy default tier (configured for that base URL)

Tier-word detection for raw model names is single-sourced in `forge.core.tiers.detect_tier_word()`. The status line's
display-name helper remains separate because it has different display fallback behavior (defaults to `sonnet` when no
tier word is visible).

This applies to tier selection *within* a resolved proxy. Which proxy a subprocess uses is decided by the resolution
chain (§3.6.12).

**Launch effort observation.** Managed interactive Claude launches stamp `X-Forge-Launch` with the same root run ID
stored in their routing commitment, only for a proven Forge proxy. Host and sidecar launches share this identity rule;
headless children scrub the header. It does not change provider session grouping or run-tree attribution, and upstream
request/response filtering keeps it inside Forge.

`GET /?forge_launch=<valid-run-id>` adds `runtime.effort`, a tier-keyed map of the latest outbound effort observations
for that launch. An empty map means no observation is retained. Plain or invalid queries omit the field and never list
launches. The process retains at most 512 launch/tier entries, evicting the oldest observation; restart clears them.
Resume and fork mint new launch identities.

Resolution records preserve the requested level, opt-in/applicability, thinking-derived level, tier floor, pre-clamp
value, supported levels, result and source without changing precedence. Client callbacks finalize the applied value,
wire parameter and any drop note after request construction for streaming and non-streaming dispatch. Passthrough
records the actual native effort, including an override mutation; an inactive configured floor is omitted. Requests
without a valid launch header skip observation-only passthrough catalog work. These observations describe what Forge
sent, not gateway/provider execution, and are not persisted in downstream telemetry.

Effort records are validated per tier independently of route metadata. A malformed tier does not erase another tier's
valid observation. Client-requested effort accepts safe future vocabulary, while Forge's resolved and applied levels
retain their known vocabulary. Session model reads keep identity-validated live effort data when route reporting falls
back to config or commitment; an invalid live backend identifier is reported as unknown.

Launch effort guidance shares the existing cost-baseline response through a transient parsed runtime snapshot. The op
reports the actual session being launched after preparation, so durable-session guidance resumes that session and
incognito guidance describes a new ephemeral launch. Rendering the optional tip adds no proxy request.

Read-side route prediction checks wire shape before tier maps: Anthropic passthrough uses the normalized client model;
translated tier routes use an exact alternative before the tier default. Explicit `provider/model` requests and invalid
or fallback runtime truth remain unproven. A projected `X-Forge-Model-Tier` sits between an explicit request tier and
the proxy default. Passthrough tier maps describe accounting, not the forwarded model.

### Typed judgments

`core.judgments.OpenRouterJudgmentClient` sends Choice, Noul and Score questions to OpenRouter Decisions through
`httpx`. Callers supply state, named typed questions and an absolute monotonic deadline. An optional `run_identity`
attributes all attempts to one consumer evaluation without changing process environment; omission retains the ambient
run identity. Credentials resolve through `CredentialManager`; `/api/v1` bases map explicitly to `/api/alpha/decisions`,
retaining custom gateway prefixes. Unsupported base paths fail before dispatch. Redirects are disabled, remote bases
require HTTPS, and caller provider options cannot override `zdr: true`. The default model is `typesafe/jev-1.13`;
requested and returned model IDs remain separate. There is no direct TypeSafe fallback.

The client snapshots the request and admits at most 30,000 serialized UTF-8 bytes, including attribution fields. This
conservative screen leaves room below the documented 32,000-token prompt ceiling; it is not an exact tokenizer or a
proof of provider admission. Oversized input is rejected without truncation. Responses are bounded to 256,000 bytes.
Answer IDs, types, labels, legends, finite probabilities and counts are validated. Score accepts 2–10 ordered criteria.
A captured score/probability discrepancy is consistent with independent two-decimal rounding: distribution sums allow
0.005 per entry, and weighted scores allow `0.005 * (1 + sum(level indices))`, plus floating-point epsilon. Values are
preserved, never normalized. These are empirical rounding allowances; consumer thresholds and quality evaluation belong
to the caller.

The default permits two physical attempts; callers may choose 1–5. Only 429/500/502/503/529 receive automatic retries,
using valid `Retry-After` or exponential backoff from 0.25 seconds, capped at 2 seconds. Credentials, I/O and backoff
share the caller deadline. HTTP 524, transport timeouts and cancellations are potentially billed; they never trigger an
automatic retry. Permanent statuses, unknown statuses and unusable answers fail visibly. Every dispatched attempt
retains independently valid usage and identity, including failed answers. External cancellation propagates after
resource cleanup and attempt recording. Deeply nested JSON is an unusable response, and unexpected client errors become
non-retryable `internal_error` failures. Success is recorded only after answer validation and response cleanup. Initial
local rejections have no attempts; attempted I/O without an HTTP status remains distinct from a provider response and is
not proof of zero billing.

The [repository probe harness](../scripts/experiments/jev/README.md) defaults to a synthetic dry-run manifest. Live
captures require an explicit bounded approval and an isolated Forge home. A1 supplies transport and evidence only; the
Jev policy and cascade experiments are [retired](design_history.md#g-removed-jev-rule-pack-and-cascade-experiments).

## 7. Isolation and Proxy Modes

Host Codex's opt-in Stop supervisor uses the separate
[turn-review lifecycle](design_session_execution.md#i2a-codex-stop-review). It admits an empirically enrolled managed
executor, records one durable frontier-dispatch allowance per explicit turn, and exits the Stop owner on executor death
so the reviewer watchdog cleans its process group. Sidecars reject this trigger; it neither creates a proxy route nor
changes default per-edit supervision.

| Concern                  | Solution                                     | Owner                                                                                             |
| ------------------------ | -------------------------------------------- | ------------------------------------------------------------------------------------------------- |
| Security isolation       | Seatbelt/bubblewrap per-command              | Claude Code native ([sandbox-runtime](https://github.com/anthropic-experimental/sandbox-runtime)) |
| Full container isolation | microVMs via `docker sandbox run`            | [Docker Sandboxes](https://docs.docker.com/ai/sandboxes/claude-code/)                             |
| Proxy lifecycle coupling | `--sidecar` bundles proxy + Claude in Docker | Forge sidecar mode                                                                                |

**Sidecar mode** solves operational problems (not security): lifecycle coupling, port isolation, version consistency,
log isolation. Configurable via `~/.forge/config.yaml` (`proxy_mode: host|sidecar`), overrideable with `--sidecar` /
`--host-proxy`. The launch checkout supplies `.claude/`, while the session manifest's Forge root supplies `.forge/`;
Forge mounts both at their corresponding paths under `/workspace`. It does NOT mount all of `~/.forge` (UID issues,
undermines port isolation). The launcher stages the canonical sidecar-compatible Claude runtime-hook inventory at
`<forge_root>/.forge/sidecar-home/settings.json`, mounted as the in-container user scope at
`/root/.claude/settings.json`. Those entries use the image-resolvable bare form (`forge hook <name>`), because every
sidecar is already a managed session and does not need the host dispatcher's enrollment gate. The unsupported advisory
authority catch-all is host-only and omitted from this inventory because its bare command lacks the dispatcher fast
gate. The file is replaced on every launch and the entrypoint merges `apiKeyHelper` into it idempotently; project
`.claude/settings*.json` bytes are never rewritten. `FORGE_FORGE_ROOT` is normalized to `/workspace` for hook reads,
while deferred-work markers retain the host checkout and manifest-owned Forge root separately. Stop therefore probes for
pending shadow candidates through the mounted `/workspace` Forge root and translates only the resulting marker payload
back to host-resolvable paths.

The host `~/.forge/pending-work/` queue is mounted read-write at `/root/.forge/pending-work/`, so Stop-enqueued
index/memory/shadow markers survive `--rm` for host-CLI draining. **Narrow exception (§7.x audit path):** a proxy-id
session also mounts its `~/.forge/proxies/<id>/` read-only for intercept/audit config and, when the host file exists,
`~/.forge/config.yaml` read-only at `/root/.forge/config.yaml` for global runtime settings. It mounts `~/.forge/audit/`,
`~/.forge/costs/`, `~/.forge/usage/`, and `~/.forge/telemetry/` read-write so legacy audit/cost files,
downstream/upstream telemetry, cap state, and the usage-attribution ledger survive container removal. That ledger is the
only record of in-container supervisor/verb activity and feeds `forge telemetry activity` and the session-end summary
for sidecar sessions. These are the only global `~/.forge` subdirectories mounted, preserving the port-isolation
rationale. On Linux the sidecar runs as the host `--user uid:gid`; that uid has no passwd entry, so the launcher pins
`HOME=/root` and the image makes `/root` traversable/writable (`chmod 0777 /root`) so the mapped uid can reach the
`/root/.forge` and `/root/.claude` mounts — an accommodation for the ephemeral single-session `--rm` sandbox, **not** a
security-sandbox guarantee. Sidecar sessions also persist their launch mode, extra mounts, and image in `intent.launch`
so `forge session resume <name>` can replay the same runtime wiring later. Project-scoped `statusLine` remains the D3
exception to user-scope hook ownership and resolves through the sidecar image's `PATH`.

**Forge still owns:** Docker test infrastructure, runtime config. `src/forge/sidecar/` provides sidecar mode —
operational, not a security sandbox.

### 7.x Optional Always-On Proxy (audit and control)

A Forge proxy can be a user-controlled chokepoint that **observes** and optionally **controls** the wire between Claude
Code and the model provider. The audit/intercept fields default to inert, so existing proxies are unchanged; the shipped
`anthropic-passthrough` template is the deliberate exception (it opts into `inspect`). The motivation is operational:
agent quality can change at the harness boundary without leaving local evidence. A Forge-controlled proxy gives Forge a
durable observation point and a signature-safe control point.

**Two orthogonal axes** (kept distinct everywhere):

1. **Wire shape** (`wire_shape` on the proxy config) — how the request reaches the upstream:

   - `openai_translated` (default): `convert_anthropic_to_openai` → upstream → `convert_openai_to_anthropic`. **Strips
     `thinking`/`redacted_thinking` blocks** — inspectable but **not** signature-safe (lossy). Tool choice maps `any` →
     `required`, `auto` → `auto`, named → named function, and `none` → `none` across GPT Responses; impossible filtered
     required/named choices return HTTP 400 before upstream acquisition. **Prompt-cache shape:** system messages after
     the conversation starts (Claude Code's environment block and per-turn reminders) travel in place as user-role
     `<system-reminder>` text, because OpenRouter hoists OpenAI system messages into the provider system prompt and a
     per-turn change there defeats prefix caching. Client `cache_control` markers, including `ttl` and tool-result
     markers, reach the upstream only when the resolved backend's catalog `prompt_caching.mechanism` is `cache_control`;
     `auto` backends cache from the stable prefix. Responses report Anthropic usage, with `input_tokens` excluding
     `cache_read_input_tokens` and `cache_creation_input_tokens`.
   - `anthropic_passthrough`: forwards the raw Anthropic body unchanged and streams the response back unchanged.
     **Preserves thinking blocks byte-for-byte** (signature-safe). Shipped as the `anthropic-passthrough` template
     (`provider: litellm` is a credential slot only; `wire_shape` is the wire truth, and `GET /` labels it so).

2. **Intercept mode** (`intercept.mode`, per proxy):

   - `passthrough` (default): no body inspection.
   - `inspect`: observe only — hash the system prompt + tool surface, detect drift, write redacted audit metadata.
   - `override`: inspect **plus** apply mutations to the current request. **Requires
     `wire_shape: anthropic_passthrough`** (rejected at config load otherwise) so mutations are signature-safe.

Translated responses preserve the upstream finish reason through the optional `CompletionResponse.finish_reason` field
and terminal `StreamEvent.finish_reason`. That reason takes precedence over inferring completion from tool calls or
text: an upstream `length` maps to Anthropic `max_tokens`, including when a partial tool call is present. Trailing usage
chunks do not erase the streaming finish reason. If the provider omits a reason, the existing content-based
`stop`/`tool_calls` fallback applies.

At proxy ingress, optional client `X-Request-ID` values are untrusted correlation metadata. Forge preserves values of
1--128 ASCII letters, digits, `.`, `_`, and `-` exactly; absent or invalid values are replaced with a fresh endpoint
identifier (`req_`, `tok_`, or `inf_`) before request state, logs, telemetry, audit, or response handling diverges. The
rejected value is neither normalized nor recorded.

Forge's direct `core.llm` request-ID minter is contract-tested against this ingress validator. That coupling preserves
the exact `source_refs.cost_request_id` join when a registered Forge proxy is the resolved target.

Both raw passthrough transports share one response-header boundary. Safe provider metadata such as `retry-after` and
rate-limit counters is relayed on successful, error, streaming, and non-streaming upstream responses. Hop-by-hop fields
(including names nominated by `Connection`), authentication/cookie fields, OpenAI account selectors, content
length/encoding, and upstream proxy-owned fields (`x-request-id`, cost/resolution headers, and `X-Forge-*`) are stripped
case-insensitively. Forge then overlays its own request id, spend warning, and streaming `Cache-Control` with
case-insensitive replacement. Header handling never mutates the relayed response body or SSE chunks.

**Observe (`inspect`).** Before forwarding, the proxy records a redacted metadata audit record (hashes of the system
prompt and tool surface, cache markers, token counts — never plaintext) and runs drift detection: the first observation
of a hash dimension seeds a baseline; a later change emits a `drift` record. `audit.audit_full_body` (opt-in, OFF by
default) additionally captures **redacted** bodies (structure only — never plaintext, no raw-body mode): the request
body on every path, the response body only for non-streaming passthrough today (streaming/translated deferred; §A.12 has
the per-path contract). The global `telemetry.downstream` policy bounds these shared shards; audit does not own a
separate pruner or effective retention promise.

**Control (`override`).** Builds → validates → applies a mutation plan to the **current request's control surfaces
only** — the system prompt and generation parameters, **never** historical messages:

- cache-aware `system_prompt_augment` (inserted after the last `cache_control` marker so the cached prefix stays
  byte-identical; markerless appends and flags cache invalidation);
- `system_prompt_guards` (`warn`/`block`/`strip`; all `block` checks run first, so a strip can't half-mutate a blocked
  request — a block returns HTTP 403 `intercept_guard_blocked`);
- reasoning-effort pin — **reuses** `tier_overrides.<tier>.reasoning_effort` as a floor (not a new key). Catalogued
  Claude models with native effort use `output_config.effort`; adaptive-only models reject manual
  `thinking.type=enabled` or `thinking.budget_tokens` with HTTP 400. Mode-specific `between_tools_reasoning_efforts`
  restricts the floor to `low`/`medium`/`high` on Sonnet 5.5; incompatible floors fail before any mutation or forwarding
  with an actionable HTTP 400. Older models retain the legacy `thinking.budget_tokens` mapping when the floor can be
  represented safely. If a pin changes either control surface, Forge removes `temperature`, `top_p`, and `top_k` because
  Anthropic rejects those combinations; a no-op pin leaves them unchanged. The public 400 response is stable and carries
  the Forge request ID, while detailed validation text remains server-local.

**Mutation-safety invariant (normative):** override fingerprints the `messages` list (SHA256) before and after apply and
raises (`RuntimeError`, fail-closed, no forward) if it changed. Override never writes `messages[0..n-1]`, so signed
reasoning in historical turns is untouched. Mutation records carry hashes/lengths, effort or budget before/after values,
and removed sampling key names only, never sampling values.

**Route-bound caveat.** Intercept is a property of the resolved proxy/route, not the session. A direct-mode session has
no chokepoint; launch-time preflight reports visibility explicitly (it never silently "degrades to passthrough"). Claude
reads `endpoints.messages` for its audit status. A Messages audit payload records `route.endpoint` as `messages` and the
actual `route.wire_shape`. Readers accept older records without an endpoint.

**Sidecar-recommended, host-supported.** Both modes support the audit path; sidecar is recommended for an always-on
posture (lifecycle-coupled, port-isolated), with the narrow mounts of §7 making in-container records host-visible.

**Read surface.** `forge proxy audit show [id]` and `forge proxy audit diff [id]` (drift + override mutations in one
timeline) render redacted records; `%proxy audit show|diff` is the in-session equivalent. Redaction happens **before**
persistence — the typed builders redact, then call the writer — so no raw body reaches disk.

See [design_telemetry.md §A.11](design_telemetry.md#a11-intercept-audit-and-request-logging-configuration-7x) (config
schema) and [§A.12](design_telemetry.md#a12-audit-log-schema-7x) (audit record schema + log paths).

**Request-log hygiene (separate plane).** Normal proxy logging stays quiet by default so the durable answer to "what
happened to my request?" comes from the structured cost/audit/usage/provider-trace planes, not log volume. Successful
`GET /` runtime-truth polls log at DEBUG; INFO is reserved for `status >= 400` or slow polls (`elapsed > 1.0s`).
Streaming no longer dumps per-chunk bodies — a clean stream emits one DEBUG lifecycle summary (request id, chunk count,
first-chunk/final-usage flags), and INFO only on error or client disconnect (the passthrough relay surfaces disconnects
that were previously logged nowhere). The optional `logging.requests` block (per-proxy, strict, bounded, redacted —
[§A.11](design_telemetry.md#a11-intercept-audit-and-request-logging-configuration-7x)) governs the debug
`~/.forge/logs/requests/` plane; `body_capture=full` is rejected (audit no-plaintext policy), and one shared
`prune_jsonl_shards` helper bounds the audit, provider-trace, and request planes alike.

## A. Configuration Reference

Extracted from [design.md §3.6](design_installation.md#36-configuration-system). Core definitions, ownership invariants,
and proxy lifecycle UX remain in design.md. This section covers detailed schemas, templates, and operational guidance.

### A.1 Proxy overlay schema (§3.6.4 — user edit surface)

The **only** user-editable config for routing defaults:

```yaml
# ~/.forge/proxies/<proxy_id>/proxy.yaml
proxy:
  default_tier: sonnet                    # Top-level tier default
  litellm:                                # Provider-namespaced overrides
    tier_overrides:
      sonnet:
        reasoning_effort: medium
        temperature: 0.7
        max_tokens: 8192
      opus:
        reasoning_effort: high
        thinking_budget_tokens: 16384
        max_tokens: 16384
      haiku:
        temperature: 0.3
        max_tokens: 4096
    model_alternatives:                   # Per-tier alternative backend mappings
      opus:
        claude-opus-4-8: anthropic/claude-opus-4-8
```

**Note:** All hyperparameters are per-tier because each model has different limits and optimal defaults.

**Precedence chain** (first non-null wins):

1. Request explicit value (e.g., `temperature` in API call)
2. Per-tier override (`proxy.<provider>.tier_overrides.<tier>.*`)
3. Model catalog default (built-in per-model defaults)

> **Implementation note:** Config-file layers are base -> proxy defaults -> template -> instance. Tier hyperparameters
> stop at the instance/catalog chain; documented environment resolution remains boundary-specific.

Creation copies template `tool_prefixes_to_ignore` and provider `prompt_caching`/`auto_cache_min_tokens` into user-owned
`proxy.yaml`; runtime never re-merges the template. Provider/base_url/template stay fixed.

Failed starts restore the prior registry row; config-only starts keep a pid-less `stopped` row. Cleanup changes only an
unchanged `starting` row, preserving concurrent replacements.

### A.2 Proxy templates vs user-defined proxies (§3.6.5)

**Proxy templates** (internal, pre-canned configurations):

| Template                     | Use case                                                       |
| ---------------------------- | -------------------------------------------------------------- |
| `openrouter-anthropic`       | Claude models via OpenRouter (direct)                          |
| `openrouter-deepseek`        | DeepSeek models via OpenRouter (direct)                        |
| `openrouter-glm`             | GLM / Z.ai models via OpenRouter (direct)                      |
| `openrouter-kimi`            | Kimi models via OpenRouter (direct)                            |
| `openrouter-minimax`         | MiniMax models via OpenRouter (direct)                         |
| `openrouter-openai`          | GPT models via OpenRouter (direct)                             |
| `openrouter-qwen`            | Qwen models via OpenRouter (direct)                            |
| `openrouter-gemini`          | Gemini models via OpenRouter (direct)                          |
| `openrouter-openai-codex`    | OpenAI Codex via OpenRouter (direct)                           |
| `openrouter-gemini-flash`    | Gemini Flash via OpenRouter (cheap, direct)                    |
| `litellm-openai`             | OpenAI models via remote/shared LiteLLM                        |
| `litellm-gemini`             | Gemini models via remote/shared LiteLLM                        |
| `litellm-anthropic`          | Anthropic models via remote/shared LiteLLM                     |
| `litellm-gemini-local`       | Local LiteLLM + Gemini API key                                 |
| `litellm-gemini-flash-local` | Gemini Flash via local LiteLLM + Gemini API key                |
| `litellm-anthropic-local`    | Local LiteLLM + Anthropic API key                              |
| `litellm-openai-local`       | Local LiteLLM + OpenAI API key                                 |
| `litellm-openai-codex-local` | OpenAI Codex models via local LiteLLM + OpenAI API key         |
| `anthropic-passthrough`      | Raw Anthropic passthrough; signature-safe; inspect enabled     |
| `codex-responses-local`      | Raw Codex Responses plus translated Claude Messages ingress    |
| `codex-responses-openrouter` | Direct OpenRouter Responses plus translated Messages ingress   |
| `litellm-gemini-test`        | Internal integration-test dependency; hidden from normal lists |

Twenty-two templates ship, including twenty-one user-facing templates and the internal `litellm-gemini-test`.

A proxy template is an operational profile:

- Location: `src/forge/config/defaults/templates/*.yaml`
- Defines: `proxy.preferred_provider`, `proxy.default_port`, `proxy.family`, tier->model mappings, `tier_overrides`
- `proxy.family` (e.g., `openai`, `anthropic`, `gemini`) -- explicit model family metadata used by route derivation for
  native-family ranking. Required on all templates; validated at load time.
- **NOT a user edit surface** -- clone into a proxy to customize

**User-defined proxies:**

Currently, set overrides at create time:

```bash
forge proxy create openrouter-openai --opus-reasoning high
```

Create-and-edit pattern:

```bash
forge proxy create openrouter-openai --name my-high-reasoning
forge proxy edit my-high-reasoning
```

**Principle:** Create from template, then edit (don't modify internals).

### A.2.1 Backend instance catalog (§3.6.5 / unified backend Phase 1/2)

Forge has a built-in, code-level backend instance catalog in `forge.backend.sources` (still implemented as
`ModelSource`). It is the static definition layer for the upstream model backend a proxy or direct runtime reaches; it
is **not** user-authored durable state and it is distinct from both proxy templates and managed local backend processes.

| Layer                    | Owner / Location                             | Unit                                                                                    |
| ------------------------ | -------------------------------------------- | --------------------------------------------------------------------------------------- |
| Backend instance catalog | `forge.backend.sources`                      | Static instance definition: id, kind, endpoint shape, credentials, provider, capability |
| Proxy templates          | `src/forge/config/defaults/templates/*.yaml` | Operational routing profiles that declare `proxy.backend`                               |
| Local backend config     | `~/.forge/backends/<adapter>/config.yaml`    | LiteLLM service config (`model_list` / routing), copied by `forge model backend create` |
| Runtime backend registry | `~/.forge/backends/index.json`               | PID/port/status rows for managed local backend processes only                           |

`ModelSource.id` is currently the canonical backend instance id. Backend instance ids intentionally live in a different
value-space from managed process ids: for example, `litellm-gemini-local` is a backend instance id, while `litellm-4000`
remains a `ManagedBackendProcess.process_id`. Downstream telemetry uses `backend_id` for backend-instance attribution
and writes the logical backend instance id rather than the managed process id.

Backend instance definitions have:

- `id`: stable catalog id, lowercase letters/digits plus `-`, `_`, or `.`
- `kind`: `local` or `remote`
- `provider`: `ProviderType` from dependency-light `forge.core.provider_types` (`litellm_remote`, `litellm_local`,
  `anthropic`, `openrouter`, `openai`). `openai` is catalog-only -- a subscription provider, never a `core.llm` routing
  target (`detect_provider` maps `openai/<model>` to `litellm_remote`)
- `endpoint`: one of `literal_url`, `connection_value`, `local_backend`, or `runtime_native`. A `runtime_native`
  endpoint carries no URL and no Forge credential -- connection and auth are owned by the runtime (a subscription
  reached through its native login)
- `credential_ids`: credential registry names such as `openrouter`, `litellm-remote`, `anthropic-api`, `openai-api`, or
  `gemini-api`. By validator symmetry a `runtime_native` backend instance declares **none** (auth is runtime-owned);
  every other endpoint kind declares at least one
- `billing_posture`: declared billing nature, `per_token` (default), `subscription_quota`, or `free`. Distinct from the
  per-invocation `BillingMode` in `core/usage`, but its first consumer: `resolve_billing_mode` reads a keyless direct
  run's bound-lane backend posture and emits `subscription_quota` when the posture is `subscription_quota` (the shared
  spelling)
- `reachable_via`: lane runtimes that can reach the backend instance, empty = any. A subscription pins the runtime whose
  native login authenticates it (`chatgpt -> ("codex",)`, `claude-max -> ("claude_code",)`);
  `forge.core.lanes._reachable` reads this
- `capabilities`: currently includes auth-probe, provider-trace eligibility, and provider-user-grouping capability
- `local_lifecycle`: local-only refinement with adapter and default port; required env vars are derived from
  `credential_ids`; remote backend instances never set it
- `template_names`: current proxy templates that resolve to the canonical backend instance id during template loading

The translated proxy route uses a separate, deliberately collapsed `TierClientFactory.ModelProvider` vocabulary:
`litellm`, `openrouter`, and `unknown`. Both backend providers `litellm_local` and `litellm_remote` enter that boundary
as `ModelProvider.LITELLM`; the factory resolves local versus remote only when it creates the adapter. Route-level
metadata gates therefore compare the routing enum, never backend-provider string literals. For `openai_translated`
requests, the LiteLLM and OpenRouter enum members carry only the inbound User-Agent as `_user_agent`; the adapter strips
control characters and caps the upstream header at 256 characters. Credentials, cookies, and internal `X-Forge-*`
headers are not part of this relay.

The shipped v1 catalog includes:

| Backend instance id       | Kind   | Provider         | Endpoint shape                       | Credentials      | Notes                                                                                           |
| ------------------------- | ------ | ---------------- | ------------------------------------ | ---------------- | ----------------------------------------------------------------------------------------------- |
| `openrouter`              | remote | `openrouter`     | `OPENROUTER_BASE_URL` + default URL  | `openrouter`     | Provider trace, Messages user grouping, direct Responses                                        |
| `litellm-remote`          | remote | `litellm_remote` | `LITELLM_BASE_URL`                   | `litellm-remote` | Aliases remote LiteLLM templates                                                                |
| `anthropic-passthrough`   | remote | `anthropic`      | `https://api.anthropic.com`          | `anthropic-api`  | Proxy-template backend, no lifecycle                                                            |
| `anthropic-direct`        | remote | `anthropic`      | `https://api.anthropic.com`          | `anthropic-api`  | Direct-runtime attribution backend                                                              |
| `chatgpt`                 | remote | `openai`         | `runtime_native` (no URL)            | (none)           | Subscription via codex; `subscription_quota`, `reachable_via=("codex",)`                        |
| `claude-max`              | remote | `anthropic`      | `runtime_native` (no URL)            | (none)           | Claude Max subscription via claude_code; `subscription_quota`, `reachable_via=("claude_code",)` |
| `litellm-gemini-local`    | local  | `litellm_local`  | local LiteLLM backend on port `4000` | `gemini-api`     | Also aliases `litellm-gemini-flash-local`                                                       |
| `litellm-openai-local`    | local  | `litellm_local`  | local LiteLLM backend on port `4000` | `openai-api`     | Also aliases `litellm-openai-codex-local`                                                       |
| `litellm-anthropic-local` | local  | `litellm_local`  | local LiteLLM backend on port `4000` | `anthropic-api`  | Local Anthropic via LiteLLM                                                                     |
| `codex-responses-local`   | local  | `litellm_local`  | local LiteLLM backend on port `4000` | `openai-api`     | Raw Codex Responses plus translated Claude Messages; responses-ingress + provider-trace         |
| `litellm-gemini-test`     | local  | `litellm_local`  | local LiteLLM backend on port `4001` | `gemini-api`     | Internal integration-test dependency                                                            |

Catalog validation rejects duplicate backend instance ids or aliases, unknown `kind`/`provider`/`billing_posture`
values, missing or unknown credentials, a `runtime_native` backend instance that declares any credential or endpoint
URL, a `reachable_via` entry outside the lane runtime axis (`{core_llm}` plus the agent `RUNTIMES`, via dependency-light
`forge.core.runtime_vocab`), malformed literal URLs, malformed connection-value env var names, remote lifecycle
declarations, and local backend instances without lifecycle. Remote definitions are never written to `BackendRegistry`.

Proxy templates declare `proxy.backend: <backend-instance-id-or-alias>`. During template loading, Forge resolves that
value through the catalog, stores the canonical backend instance id on `ProxyConfig.backend`, derives any local
`BackendDependency` from backend lifecycle metadata, and resolves remote provider `base_url` from the backend endpoint
shape. A `runtime_native` backend instance cannot back a proxy: template loading rejects a `proxy.backend` pointing at
one, because a key-authenticated proxy injects its own bearer key and so cannot present the backend's runtime-owned
subscription credential (the "no key-auth proxy support for subscriptions" boundary -- the limit is the key-auth
transport, not the backend). Shipped local templates no longer carry inline `backend_dependency`; OpenRouter and
Anthropic passthrough templates no longer carry inline provider `base_url`. Remote LiteLLM templates resolve
`LITELLM_BASE_URL` through the same connection-value path used by credentials. OpenRouter templates resolve
`OPENROUTER_BASE_URL` the same way, defaulting to `https://openrouter.ai/api/v1` when no override is configured.

The copied runtime `proxy.yaml` remains user-owned and accepts unknown backend ids for forward compatibility when they
use canonical identifier syntax. Canonical ids start with a lowercase letter or digit and contain only lowercase
letters, digits, `.`, `_`, or `-`; malformed spellings fail schema validation with `proxy.backend` named. A canonical
but unknown id remains readable, warns once at the running proxy boundary, and fails capability gates safely.

`TEMPLATE_ENV_VARS` remains as a compatibility map for existing auth callers, but it is generated from
`ModelSource.credential_ids` and backend endpoint connection values. Template `backend_dependency.required_env_vars`,
`credentials_for_template()`, sidecar secrets, and proxy preflight therefore derive from the same catalog-backed source
of truth. Credential metadata itself lives in dependency-light `src/forge/core/credential_registry.py`; template-aware
helpers stay in `src/forge/core/auth/capabilities.py`, avoiding an auth/template/catalog import cycle.

`forge model backend` is the operator view over this catalog. `forge model backend list` reads the static backend
instances plus the local managed-process registry and reports backend kind, endpoint shape, required credentials,
per-variable provenance, offline auth/health status, and any matching local `ManagedBackendProcess`. The local LiteLLM
backend instances share one adapter/port (`litellm` on `4000`), so a single managed process can back several backend
instances at once; `forge model backend list` marks such a process `(shared)` and `--json` carries
`managed_process.shared_with` as sibling backend instance ids. The command stays offline for remote backend instances:
configured remotes show as `unprobed` until an operator runs `forge model backend test-auth <backend>`, which resolves
the same credentials and performs the backend's reachability/auth probe without echoing secret values. A
`runtime_native` backend instance carries no Forge credential, so `list` reports its auth as `runtime_native` and health
as `runtime-owned`, and `test-auth` skips the probe with a pointer to `forge runtime preflight codex` instead of
reporting a credential failure. `forge model backend show <backend-or-process>` renders backend details and local
managed-process state when a backend has lifecycle, while a process id such as `litellm-4000` renders a registry-only
managed-process view. `start` stays config-oriented: it accepts local backend instance ids or adapter operands with
`--port`. `stop` is process-oriented: it accepts managed process ids such as `litellm-4000`, or `--all` for every
registered local managed process; local backend ids and bare adapters are rejected with a process-id recovery tip, and
remote backend operands keep the intentional no-lifecycle capability error. Local LiteLLM processes lead the detached
process group created at startup. Startup polls the local liveliness endpoint against a 30-second monotonic readiness
budget; failed startup health kills the complete group and stop signals the complete group rather than only the leader.
The registry row is removed only after the adapter reports successful teardown; authorization or other signal failures
leave the row intact for an operator retry. `create` and `delete` remain local adapter/config operations because
built-in remote backend instances are not user-created durable state. `delete <adapter>` may stop matching managed
processes before removing the config, but any required stop failure retains the config, omits the success claim, and
exits nonzero. `delete <adapter> --port <port>` is no longer a managed-process spelling.

### A.3 Confusion traps / anti-patterns (§3.6.6)

| Anti-pattern                            | Why it fails                                                                        |
| --------------------------------------- | ----------------------------------------------------------------------------------- |
| "Session changes routing"               | Proxy cannot apply per-session routing without a stable session ID in requests.     |
| "Global config changes tier->model"     | Tier->model mapping is defined by proxy templates/proxies only.                     |
| "Proxy overlay in ~/.forge/config.yaml" | Wrong location. Per-proxy overlays belong under `~/.forge/proxies/<id>/proxy.yaml`. |

YAML config ignores `null` (no-op); session overrides (JSON) use `null` to clear fields. Do NOT share override
implementations.

### A.4 Runtime truth vs files (§3.6.7)

Status line should read live proxy truth when available; clearly label file fallbacks (see design.md §3.7).

### A.5 Model catalog (§3.6.8)

The model catalog is **authoritative internal data**:

- Location: `src/forge/core/data/model_catalog.yaml`
- Defines: intrinsic model capabilities, context windows, aliases, and per-family defaults
- **NOT a user edit surface**

GPT-6.2 Astra is the general OpenAI Sonnet/Opus default and the OpenAI workflow worker. The Codex templates use it at
Opus. The general Haiku tier uses GPT-5.4 Mini. Session aliases `astra` and `sol` select the standard 6.2 models. Both
require reasoning (`low` through `max`), reject sampling overrides, and use Responses on LiteLLM routes. The versioned
GPT-6 Astra and GPT-6.1 Sol IDs retain their profiles and routes. OpenRouter serves both 6.2 Pro variants under separate
IDs. Both standard 6.2 IDs and the explicit GPT-6.3 Astra pin have native LiteLLM deployments.

The [December pins](end-user/model_selection.md#december-model-pins) add versioned workers and family template
alternatives without changing tier mappings or the workflow quorum. Claude Opus and Sonnet 5.6 use adaptive thinking.
Haiku 5.5 also accepts disabled thinking. LiteLLM drops `reasoning_effort: none` for Anthropic, so the client emits
`thinking.type: disabled` for models that advertise this mode and reports that field in the effort observation. Gemini
Helium uses the native Gemini thinking-level and tool-signature path, including `minimal` effort. DeepSeek 1214, Qwen4
35B and MiniMax M4 reuse the existing OpenRouter families.

GPT-6 Sol and Luna accept sampling overrides at `none` effort (`sampling_requires_no_reasoning`). A temperature override
on either model requires an explicit `reasoning_effort: none` in the proxy configuration. The request builder also
filters sampling for alternatives, which inherit their selected tier's settings. Native reasoning with tools uses
Responses. The three earlier Pro entries keep their OpenRouter routes.

Proxy/backend snapshots remain user-owned; upgrades preserve translated tier selections. Passthrough forwards the
client's model. Context-estimator model pins apply only to translated Messages routes, including Responses-capable
proxies; Anthropic passthrough and unknown wire shapes receive no pins.

Claude Code's auto-mode server review travels inside the Messages request, so translated Messages routes cannot carry
it. Those routes get `CLAUDE_CODE_AUTO_MODE_SERVER=0` with the `FORGE_AUTO_MODE_SERVER_MANAGED` marker, so the local
classifier runs through the proxy. Passthrough, direct, and unknown-shape routes drop a marked inherited value; an
unmarked value is user-owned and kept. `build_claude_env`, the interactive builder after `unset_vars`, and the sidecar
launcher apply the policy; the sidecar carries the host's auto-mode server and model values into the container. When
`build_claude_env` replaces the endpoint and the caller supplied no wire shape, it re-resolves the shape from that URL's
subprocess metadata or registry entry, never the spawner's `FORGE_TEMPLATE`; both wire-shape policies use the result.
Launch builders scrub an inherited shape when the selected proxy's shape is unknown. `ClaudeLaunchReady` records the
predicted classifier request model, and the CLI names its backend through read-side route prediction on the launch
snapshot.

Gemini 4 Neon is the Gemini Sonnet/Opus default and default Gemini workflow worker. Gemini 4 Hydrogen is the Haiku and
Flash-template default. Carbon, Argon, Gemini 3.8 Flash, and older Pro models remain explicit selections. Each model
uses its `google/` slug on OpenRouter, `gemini/` on local LiteLLM, and `vertex_ai/` on remote LiteLLM. The policy
plan-check and team-tagger defaults stay on Gemini 3.8 Flash. Existing request and workflow deadlines still apply.

The four Gemini 4 models share a 1,048,576-token context across input, thinking, and output. Ordinary Google AI requests
allow 65,536 output tokens, and the catalog retains that maximum. Forge's LiteLLM client caps unary requests on Carbon
and Argon's explicit `vertex_ai/` routes to 32,768 after merging request overrides. Neon and Hydrogen allow 65,536 on
unary Vertex requests and are not capped. Streaming and other provider routes retain their configured limits. Long
decode through continuation is outside Forge's request contract. Carbon and Argon support `low`, `medium`, and `high`
thinking with `medium` as the model default. Neon and Hydrogen add `xhigh` and default to `high`, so a thinking budget
of at least 25,000 tokens, or a client `max` on a launch that opted into client effort, resolves to `xhigh` on them and
to `high` on Carbon. Fresh Pro-family templates pin Haiku to `low` so Hydrogen requests without thinking do not inherit
its default. The translated builder filters unsupported temperature, top-p, and top-k overrides. All four use implicit
caching, without explicit cache creation.

LiteLLM 1.102 special-cases Gemini 3 model names and packages no Gemini 4 metadata, so Forge covers three gaps. The
LiteLLM client sends the native thinking level instead of a generic effort. It also gives the first tool call of each
unsigned assistant step a placeholder thought signature, because Google rejects Gemini 4 tool history without one and a
call made by another provider's model has none. The bundled deployments set `supports_system_messages` so the system
prompt travels as a system instruction instead of user text. OpenRouter needs none of these.

Bundled Google AI deployments use API-key authentication; Neon requires a paid-tier key. Remote Vertex deployments
require Vertex route identities and Google Cloud credentials. Both providers currently document a 4,096-token cache
minimum for the Gemini 4 models. Operators must adapt the complete deployment metadata to the provider and model when
updating saved configurations. See the
[model migration guidance](end-user/model_selection.md#gemini-4-neon-and-hydrogen) for sources and pricing, including
Carbon and Argon's introductory schedule.

On pinned LiteLLM 1.102, Forge sends native `thinkingConfig` for the Gemini 4 models' `gemini/`, `vertex_ai/`, and bare
routes, for both streaming and unary requests. It replaces generic `reasoning_effort` with the validated `thinkingLevel`
and `includeThoughts: true` after merging request overrides. This bypasses the adapter's incompatible `thinkingBudget`
conversion without changing the OpenRouter request shape or upgrading the managed backend runtime.

Claude Opus 5.5 is the Anthropic/OpenRouter Opus default, stable `claude-opus` worker, and direct alias target; explicit
Opus 5 pins remain selectable. It uses always-on adaptive thinking at `medium` effort. OpenRouter uses
`anthropic/claude-opus-5.5`; native Anthropic uses `claude-opus-5-5`.

Fable 5.2 is the stable `fable`/`claude-fable` alias and named `claude-fable` worker target. Explicit Fable 5 and 5.1
pins remain available; Claude tier defaults and the default worker quorum stay unchanged. Native/LiteLLM routes use
`claude-fable-5-2`; OpenRouter uses `anthropic/claude-fable-5.2`. It supports a 1M context, 128K output, always-on
adaptive thinking at `high` by default, all five effort levels, and a 512-token cache minimum. Sampling overrides and
forced tool choice are unsupported; Fable 5.1 also declares `supports_forced_tool_choice: false`. Required-ZDR
OpenRouter routes substitute Opus 5.5, including older proxy snapshots without a configured fallback. See the
[Fable migration guidance](end-user/model_selection.md#claude-alternatives-and-fable-retention) for saved
configurations, retention, and signed-thinking constraints.

Claude Sonnet 5.5 is the Anthropic/OpenRouter Sonnet default. The `claude-sonnet` workflow worker and direct aliases
select `claude-sonnet-5-5`; explicit Sonnet 5 pins and the `claude-sonnet-5` worker remain selectable. OpenRouter uses
`anthropic/claude-sonnet-5.5`. Sonnet 5.5 defaults to `high` adaptive effort. Both Claude 5.5 models declare
`supports_forced_tool_choice: false`; translated conversion validates the resolved model before dispatch and returns
HTTP 400 for `any` or named choices, directing callers to `auto`/`none`. Native `between_tools` turns off up-front
thinking at `low`, `medium`, or `high`; `disabled` and manual budgets are invalid. Passthrough preserves this mode and
signed history. Translated routes approximate `between_tools` with their lowest supported effort. Config and passthrough
override validation reject manual budgets for every catalog model whose thinking modes exclude `enabled`. The shared
translated request builder removes unsupported sampling fields after merging provider extras, using the intrinsic
catalog even when gateway metadata does not yet recognize the model.

LiteLLM 1.102 packages original GPT-6 Astra and Gemini 3.8 Flash metadata. Bundled GPT-6.3 Astra, GPT-6.2 Astra/Sol,
GPT-6.1 Sol, GPT-6 Sol/Luna, Gemini 4, Helium, Claude 5.5/5.6 and Fable 5.2 deployments supply capabilities and
token/cache pricing in `model_info`. Haiku 5.5 uses two pricing bands with a 100K input threshold. GPT-6.3 Astra,
GPT-6.2 and 6.1 Sol cache reads cost 5% of uncached input. The managed adapter launches LiteLLM 1.102.2 through
`forge.backend.litellm_pricing`. The calculator reads each GPT-6.2 and GPT-6.3 deployment's registered prices for
12-hour cache writes and the premium above 272K tokens. Only 6.2 includes Ultrafast rates. LiteLLM still serves its
native public model metadata. The launcher installs the backport in the server and in Uvicorn's spawned workers. When
the Responses receipt reports write counts by retention, the gateway applies the corresponding 30-minute and 12-hour
rates. Forge records the gateway's reported amount for telemetry and caps.
[GPT-6.2 upgrade guide](end-user/model_selection.md#gpt-62-astra-and-sol). Boundary tests require removing overrides
when packaged support arrives. Pricing belongs to backend configuration, outside the intrinsic catalog. Sonnet 5.5's
`thinking_always_on: false` prevents LiteLLM from silently deleting invalid `disabled` requests and enabling adaptive
thinking; native validation rejects them and directs callers to `between_tools`.

Kimi K3.1 Pro, MiniMax M3.1 Flash, and DeepSeek V4.1 Flash 1017 are explicit OpenRouter alternatives and workflow
workers. Their family defaults and the default workflow quorum remain unchanged. All three use implicit prompt caching
and support image input. Kimi filters sampling controls and admits only `low`, `high`, and `max` reasoning; named forced
tools are unsupported, so Forge's coarse forced-tool capability rejects both forced forms. MiniMax M3.1 Flash exposes
effort controls independently of M3. The DeepSeek dated snapshot does not retarget the undated alias. Translated
Messages preserve tool exchanges but omit provider reasoning history; these additions do not claim native reasoning
continuity. Saved proxy files remain unchanged and need explicit alternative entries for session model selection;
workflow provider refs can use an existing OpenRouter proxy.

The model route catalog is separate **authoritative operational data**:

- Location: `src/forge/core/data/model_routes.yaml`
- Owner: `forge.core.models.model_routes`
- Defines: ordered direct runtime or proxy source/template/provider-model references for every normalized intrinsic
  model
- Source credentials, endpoint/lifecycle facts, and template ownership remain in `forge.backend.sources`; proxy tier
  maps remain in template/proxy configuration
- **NOT a user edit surface**

The `codex-responses-local` GPT candidate is intentional shared-route compatibility. It preserves the pre-catalog
workflow order and supplies an OpenAI-key local route for interactive Claude selection. Route evidence records the
configured Responses capability while the Claude request itself uses the translated Messages ingress.

`load_model_route_catalog()` reads the packaged resource, enforces exact schema fields, canonical model coverage,
candidate uniqueness, catalog-listed provider refs, and direct-first Claude compatibility, then validates
source/template ownership through the model-source catalog. The frozen result is cached; tests use
`clear_model_route_catalog_cache()` for explicit reloads. The loader does not import session lifecycle or workflow
callers.

`normalize_model_route_request()` returns the canonical request, base route key, Claude tier, and optional Claude Code
`[1m]` transport modifier. Canonical `*-1m` models and `[1m]` spellings share the base candidate list. Catalog-listed
OpenRouter dot-form Claude 4.6 aliases retain their existing 1M normalization; corresponding hyphen forms retain base
normalization.

**Workflow model specs** (`src/forge/review/models.py`):

```python
ModelSpec(name, model_id, family, description,
          prompt=None, prompt_mode="override", worker_id=None, runtime="claude_code")
```

`model_id` is Forge-canonical (for example, `gpt-6.2-astra`, not a provider slug), and `family` is the model's intrinsic
family. A spec owns worker identity, description, prompt, and runtime only. `derive_model_routes()` normalizes
`model_id`, reads the shared route catalog's already ordered candidates, and combines them with static template/source
metadata to produce `ModelRoute` values. It does not scan or mutate the proxy registry. Runtime-native workers such as
Codex bypass the catalog deliberately.

Live workflow routing advisories compare provider model refs with both effective `runtime.tier_mappings` and
`runtime.model_alternatives` from the proxy's `GET /` response.

For selected LiteLLM routes with a readable host-owned proxy snapshot, `review.backend_readiness` checks the loaded
deployment inventory at that snapshot's upstream endpoint before worker launch and in `workflow list-models`. This
assumes the running proxy has loaded that snapshot; after editing `proxy.yaml`'s upstream URL, restart the proxy before
checking readiness. `models?return_wildcard_routes=true`, relative to that API base URL, must advertise the exact
provider model ref or a matching wildcard deployment. Inventory requests use the existing gateway credential resolver,
are bounded by a timeout, and are cached per endpoint/credential for one check. Missing deployments and unreadable
inventories fail preflight without rewriting saved files or invoking the model. OpenRouter routing remains advisory;
sidecar-injected and external proxies without a local snapshot retain their existing route checks, with backend
inventory unverified. Inventory presence does not attest upstream inference or provider credentials.

### A.10 System prompt addendums (non-Anthropic proxy routing)

Non-Anthropic proxy sessions may inject a catalog-selected `--append-system-prompt-file` that teaches valid minimal tool
calls and prefers dedicated tools over shell substitutes (Gemini uses stronger Bash guidance). The
`system_prompt_addendum` catalog field points into `src/forge/core/data/`; `forge.session.addendum` resolves and writes
it at session launch, never in the proxy request path. Unknown/unconfigured models fail open with no addendum, and
direct HTTP proxy use receives none.

---
