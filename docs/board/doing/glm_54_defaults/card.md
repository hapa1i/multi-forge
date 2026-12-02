# Adopt GLM 5.4 as the GLM flagship

Use GLM 5.4 for the GLM Sonnet and Opus tiers and the GLM workflow worker. Haiku uses GLM 4.7 Flash for lightweight
requests. Keep explicit GLM 5.3 selections available for saved sessions and workflows.

Z.ai documents a 1M-token context, 128K output and image input. OpenRouter lists the `z-ai/glm-5.4` slug with `low`,
`high` and `max` reasoning and endpoints eligible for zero data retention.
[Z.ai model guide](https://docs.z.ai/guides/llm/glm-5.4) · [OpenRouter listing](https://openrouter.ai/z-ai/glm-5.4)
