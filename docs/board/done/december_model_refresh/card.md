# December model refresh

Add explicit selections for Claude Opus and Sonnet 5.6, Haiku 5.5, DeepSeek V4.1 Flash 1214, Qwen4 35B A3B, MiniMax M4,
GPT-6.3 Astra and Gemini Helium. Preserve earlier model pins, tier defaults, the review quorum, and saved
configurations. Use the existing provider families. The three open-model family additions use hosted OpenRouter routes.

Keep required ZDR on OpenRouter and surface provider refusals for unavailable endpoints. An explicit Opus 5.6 request
must not silently become an Opus 5.5 turn. Check the distinct native Claude retention and thinking requirements, gateway
pricing, and Gemini thinking controls before deploying.
