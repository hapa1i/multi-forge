# GLM 5.4 defaults

[PR #320](https://github.com/hapa1i/multi-forge/pull/320) merged into `main` as `882baef5` on December 2, 2026. All
seven GitHub checks passed, including the Python 3.11 and 3.13 test lanes.

- [x] Catalog tests cover the canonical ID, dashed alias, OpenRouter slug, context and output limits, image input and
  supported reasoning efforts. The focused catalog, config, proxy, review and regression run passed 817 tests.
- [x] The live OpenRouter GLM integration test confirmed both flagship tier mappings and completed an Opus request with
  `z-ai/glm-5.4` under required zero data retention.
- [x] A clean wheel created a fresh GLM proxy and loaded a proxy saved from the previous template. The saved
  configuration retained its original bytes. Session planning selected 5.4 and explicit 5.3 on both fresh flagship
  tiers. The workflow CLI listed all four GLM workers with their expected OpenRouter slugs.
- [x] The source distribution, wheel and full pre-commit suite passed. The model selection guide covers saved proxies.
