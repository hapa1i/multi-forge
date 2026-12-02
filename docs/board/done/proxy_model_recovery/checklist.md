# Proxy model recovery

| Fixture                                                                             | Expected result                                                                   |
| ----------------------------------------------------------------------------------- | --------------------------------------------------------------------------------- |
| Running proxy maps Fable to Sonnet after its saved mapping has been edited to Fable | The suggested route sends Fable.                                                  |
| Stale registry ID or different listener at the same address                         | Recovery skips the ID and can name another compatible route.                      |
| Registry containing invalid UTF-8                                                   | The refusal gives the OpenRouter model spelling and preserves the registry bytes. |
| GLM 5.3 and legacy 5.2 proxy snapshots                                              | The documented upgrade validates and keeps 5.3 selectable on Sonnet and Opus.     |

- [x] Reproduced the Fable, stale-ID and encoding failures before the fix. The focused recovery regressions pass with
  the listener check and the original registry bytes survive refusal.
- [x] Applied the revised guide to proxies created from the `7fd3bf01` and `d4a32556` templates. Both passed
  `forge proxy validate` and selected 5.4 and explicit 5.3 on Sonnet and Opus.
- [x] The full unit and regression suites passed (12,218 and 2,838 tests). The 51 managed Codex, reporting and
  OpenRouter Responses integration cases passed, including a retry that sent `anthropic/claude-fable-5.2` after the
  original listener was replaced.
- [x] Verified that merge `4efb5840` matches the final PR tree at `fd1a0804` and reran all 37 Codex model override
  regression cases on `main`. Both Python lanes, test selection, pre-commit and both CodeQL analyses passed on the PR
  head. GitHub's separate CodeQL summary was queued at closeout.
  [PR #321](https://github.com/hapa1i/multi-forge/pull/321)
