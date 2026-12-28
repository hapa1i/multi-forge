# December model refresh checklist

[PR #322](https://github.com/hapa1i/multi-forge/pull/322) merged into `main` as `6fa9d029` on December 28, 2026. The
eight pins are opt-in. Tier defaults and the default review panel are unchanged.

- [x] Register eight catalog entries, routes, template alternatives, and review workers.
- [x] Verify Claude, Gemini and OpenAI native deployment metadata and request handling on pinned LiteLLM.
- [x] Exercise the proxy, workflow and saved configuration paths and document migration and retention.
- [x] Check the packaged wheel, unit and regression suites, hooks and board links.
- [x] Verified that `6fa9d029` has the same tree as the tested PR head `044731a7`. Both Python CI lanes, the test
  selection comparison and pre-commit passed. Reran 181 focused tests on `main` and checked the runtime, subprocess,
  model selection, proxy, policy and workflow guides.

| Test              | Fixture                         | Assertion                                                           | Test file                                          |
| ----------------- | ------------------------------- | ------------------------------------------------------------------- | -------------------------------------------------- |
| Identity          | Packaged catalogs and templates | Pins and workers select the requested model with unchanged defaults | `tests/src/core/models/test_december_models.py`    |
| Provider requests | Loopback upstream               | Tool turns, ZDR and reasoning match the selected model              | `tests/integration/proxy/test_december_models.py`  |
| Costs             | Offline LiteLLM registry        | Cache and long prompts use deployment rates                         | `tests/src/backend/test_litellm_model_metadata.py` |

## Verification on December 26, 2026

- `make test-unit` passed 12,338 tests. `make test-regression` passed 2,848 tests, including the Claude reviewer upgrade
  from 2.1.353 to 2.1.354 and reuse of a cached executable probe.
- `scripts/test-integration.sh` passed 111 tests with dotenv disabled and local upstreams. Coverage included both tool
  transports, Haiku disabled thinking and native effort floors, Gemini levels, GPT-6.3 Priority billing, cap
  enforcement, saved backend and proxy files, both Claude worker spellings, managed Codex and plan-file review through
  both hooks. The two supervisor auth isolation cases passed with Claude Code 2.1.248 and again with
  `FORGE_AUTH_TEST_CLAUDE_VERSION=2.1.354` in disposable containers.
- Built the sdist and wheel with the repository's hashed constraints in a temporary directory.
  `scripts/test-wheel-runtime.sh` passed clean installation, gateway health and shutdown. An isolated install exposed
  111 catalog entries, 52 workers and all eight new workers with a running test proxy and fixture credentials. Codex
  0.180.0 passed preflight. All three Gemini test tiers selected Helium. Codex-only, mixed and direct Claude panel
  checks used simulated model responses.
- `make pre-commit` passed, including type, file-size and Markdown link checks. See
  [model selection](../../../end-user/model_selection.md#december-model-pins) for deployment and migration guidance.

## Default candidates

For 20,000 uncached input tokens and 2,000 output tokens, the lowest listed standard-tier costs in the December 26
[OpenRouter ZDR endpoints](https://openrouter.ai/api/v1/endpoints/zdr) were as follows. The comparison requires status
0, tools, automatic choice and no safety retention. Each price uses a single endpoint. Qwen4 includes a listed discount.
Actual routing, reasoning, caching and retries can change the total.

| Tier                    | Current     | Candidate       | USD per request, current to candidate |
| ----------------------- | ----------- | --------------- | ------------------------------------- |
| Claude Haiku            | Haiku 4.5   | Haiku 5.5       | 0.03000 to 0.00300                    |
| Claude Sonnet           | Sonnet 5.5  | Sonnet 5.6      | 0.06000 to 0.06000                    |
| DeepSeek Haiku          | V4 Flash    | V4.1 Flash 1214 | 0.00168 to 0.00060                    |
| Qwen Haiku and Sonnet   | Qwen3.8 27B | Qwen4 35B A3B   | 0.00350 to 0.00070                    |
| MiniMax Sonnet and Opus | M3          | M4              | 0.00652 to 0.02220                    |

Start with Haiku 5.5. Compare quality, tool completion rates, latency and total cost on representative tasks before
changing defaults. No paid inference or account-specific routing probes were run. Check 5.6 with a current Claude Code
release since the pinned QA image uses 2.1.245.
