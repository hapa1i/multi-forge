# Preserve model selection during proxy recovery

Codex recovery in [PR #319](https://github.com/hapa1i/multi-forge/pull/319) uses saved proxy settings to recommend a
running instance. The listener may still have the previous model mapping, or it may have exited. A direct-session
refusal should name a registered proxy only when its listener can serve the requested model. An unreadable registry
should still allow Forge to explain the model mismatch.

The [GLM 5.4 migration](../../../end-user/model_selection.md#glm-54) also needs the settings that preserve existing 5.3
session pins and allow older saved proxies to validate.
