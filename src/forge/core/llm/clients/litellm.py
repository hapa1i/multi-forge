"""LiteLLM client implementation.

Uses OpenAI SDK to communicate with LiteLLM endpoints (remote or local).
Supports both non-streaming and streaming completions with tool support.

The model catalog selects Responses or Chat Completions. Responses supports
tools, verbosity, and reasoning together for GPT-5 and Astra models.
"""

import asyncio
import base64
import json
import logging
import ssl
import time
from typing import Any, AsyncGenerator, Callable

import httpx
from openai import AsyncOpenAI
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from forge.core.effort_observation import AppliedEffort
from forge.core.models.catalog import get_model_spec, model_exists
from forge.core.models.model_reference import strip_transport_model_suffix
from forge.runtime_config import get_runtime_config

from ..credentials import CredentialManager
from ..detection import ProviderType
from ..errors import AuthenticationError, ProviderError
from ..types import (
    CompletionResponse,
    Message,
    ModelHyperparameters,
    StreamEvent,
    ToolCall,
    ToolCallDelta,
)
from .base import estimate_message_tokens, merge_hyperparams
from .effort import applied_effort
from .openai_compat import (
    ToolCallAccumulator,
    build_chat_completion_kwargs,
    extract_cached_tokens,
    extract_reported_cost_usd,
    is_retryable_error,
    merge_provider_headers,
    message_to_openai,
    openai_response_to_completion,
)

logger = logging.getLogger(__name__)

# LiteLLM proxy reports the computed spend for a request in this response header.
# Direct providers (and surfaces that drop raw headers) don't set it → cost unavailable.
LITELLM_COST_HEADER = "x-litellm-response-cost"

# LiteLLM 1.102 special-cases "gemini-3" names only. For Gemini 4 and Helium it maps effort to
# unsupported token budgets and leaves unsigned tool calls unsigned, so Forge sends the native thinking level and
# a placeholder signature. A deployment may be addressed with or without a prefix.
_NATIVE_THINKING_LEVEL_MODELS = frozenset(
    f"{prefix}{model}"
    for model in ("gemini-helium", "gemini-4-neon", "gemini-4-hydrogen", "gemini-4-carbon", "gemini-4-argon")
    for prefix in ("gemini/", "vertex_ai/", "")
)
# The placeholder LiteLLM sends for unsigned Gemini 3 tool calls. Google also accepts it for Gemini 4.
_PLACEHOLDER_THOUGHT_SIGNATURE = base64.b64encode(b"skip_thought_signature_validator").decode()
# LiteLLM returns a real Gemini signature inside the tool call ID, after this separator.
_THOUGHT_SIGNATURE_SEPARATOR = "__thought__"
# Vertex generateContent caps these models at 32K per hop. Neon and Hydrogen allow the full 64K.
_VERTEX_UNARY_32K_MODELS = frozenset({"vertex_ai/gemini-4-argon", "vertex_ai/gemini-4-carbon"})


def _sign_unsigned_tool_steps(messages: list[dict[str, Any]]) -> None:
    """Give the first tool call of each unsigned assistant step a placeholder thought signature.

    Google rejects Gemini 4 tool history whose function call has no signature. A call made by another
    provider's model has none, so a session that switched models during tool use would fail. Gemini signs
    only the first call of a parallel batch, so later calls need nothing.
    """
    for message in messages:
        tool_calls = message.get("tool_calls")
        if tool_calls and _THOUGHT_SIGNATURE_SEPARATOR not in tool_calls[0]["id"]:
            tool_calls[0]["provider_specific_fields"] = {"thought_signature": _PLACEHOLDER_THOUGHT_SIGNATURE}


def cost_from_response_headers(headers: Any) -> float | None:
    """Read the LiteLLM-gateway reported cost (USD) from response headers.

    Returns None when the header is absent or unparseable — the gateway didn't
    report a cost, which the proxy records as 'unavailable' (never a $0 guess).
    """
    if headers is None:
        return None
    get = getattr(headers, "get", None)
    if not callable(get):
        return None
    raw = get(LITELLM_COST_HEADER)
    # Header values are strings; guard the type so a malformed value degrades to None.
    if not isinstance(raw, (str, int, float)) or isinstance(raw, bool):
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


class LiteLLMClient:
    """LiteLLM client using OpenAI SDK.

    Supports both remote LiteLLM and local LiteLLM instances.
    Uses the model catalog to select Chat Completions or Responses and to
    enforce Responses sampling capabilities.
    """

    def __init__(
        self,
        model: str,
        provider: ProviderType,
        credentials: CredentialManager | None = None,
        default_hyperparams: ModelHyperparameters | None = None,
    ) -> None:
        """Initialize LiteLLM client.

        Args:
            model: Model identifier (e.g., "openai/gpt-5.5").
            provider: Provider type (litellm_remote or litellm_local).
            credentials: Credential manager (uses default if not provided).
            default_hyperparams: Default hyperparameters for all calls.
        """
        self._model = model
        self._provider: ProviderType = provider
        self._credentials = credentials or CredentialManager.default()
        self._default_hyperparams = default_hyperparams
        self._client: AsyncOpenAI | None = None
        self._client_init_lock = asyncio.Lock()

    @property
    def model(self) -> str:
        """The model this client is configured for."""
        return self._model

    async def _get_client(self) -> AsyncOpenAI:
        """Get or create the OpenAI client with credentials."""
        if self._client is not None:
            return self._client

        async with self._client_init_lock:
            if self._client is not None:
                return self._client

            creds = await self._credentials.get_credentials(self._provider)

            http_client = None
            ssl_cert = creds.get("ssl_cert")
            if ssl_cert:
                # Custom SSL certificate (e.g., remote proxy root CA)
                ssl_context = ssl.create_default_context(cafile=ssl_cert)
                http_client = httpx.AsyncClient(verify=ssl_context)

            version = get_runtime_config().user_agent_claude_code_version or "unknown"
            try:
                client = AsyncOpenAI(
                    api_key=creds["api_key"],
                    base_url=creds["base_url"],
                    http_client=http_client,
                    default_headers={"User-Agent": f"claude-cli/{version} (external, cli)"},
                )
            except Exception:
                if http_client is not None:
                    try:
                        await http_client.aclose()
                    except Exception as cleanup_error:
                        logger.warning(
                            "Failed to close custom-CA HTTP transport after LLM client construction failure; "
                            "exception_type=%s",
                            type(cleanup_error).__name__,
                        )
                raise

            self._client = client
            return client

    _is_retryable_error = staticmethod(is_retryable_error)

    def _is_gpt5_model(self) -> bool:
        """Check if the current model belongs to the GPT-5 family.

        Used by the Chat Completions safety net (`_build_request_kwargs`) to
        strip `reasoning_effort` when tools are present -- a Chat Completions
        API limitation that affects all GPT-5 models regardless of whether
        we route them to Responses API. Distinct from `_should_use_responses_api`
        which determines routing.
        """
        model_name = self._model.split("/")[-1].lower()
        return model_name.startswith("gpt-5")

    def _should_use_responses_api(
        self,
        tools: list[dict[str, Any]] | None,
        hyperparams: ModelHyperparameters,
    ) -> bool:
        """Determine if Responses API should be used.

        Reads `use_responses_api` from the model catalog (single source of truth).
        Returns False for models not in the catalog (graceful for OpenRouter's
        open model space).
        """
        model_name = self._model.split("/")[-1].lower()
        if not model_exists(model_name):
            return False
        return get_model_spec(model_name).use_responses_api

    @staticmethod
    def _convert_messages_for_responses(messages: list[Message]) -> list[dict[str, Any]]:
        """Convert canonical Messages to Responses API structured input format.

        Handles tool call history by converting:
        - assistant messages with tool_calls -> assistant message + function_call items
        - tool role messages -> function_call_output items
        - system/user/assistant text -> standard role messages
        - multimodal content -> Responses API format (input_text, input_image)
        """
        input_items: list[dict[str, Any]] = []

        for msg in messages:
            content: Any = msg.content

            # Convert multimodal content to Responses API format
            if isinstance(content, list):
                converted_parts: list[dict[str, Any]] = []
                for item in content:
                    if not isinstance(item, dict):
                        continue
                    if item.get("type") == "text":
                        converted_parts.append({"type": "input_text", "text": item.get("text", "")})
                    elif item.get("type") == "image_url":
                        image_data = item.get("image_url", {})
                        url = image_data.get("url", "") if isinstance(image_data, dict) else str(image_data)
                        converted_parts.append({"type": "input_image", "image_url": url})
                content = converted_parts if converted_parts else ""

            if msg.role in ("system", "user"):
                input_items.append({"role": msg.role, "content": content or ""})

            elif msg.role == "assistant":
                if content:
                    input_items.append({"role": "assistant", "content": content})
                # Convert tool_calls to Responses API function_call items
                if msg.tool_calls:
                    for tc in msg.tool_calls:
                        input_items.append(
                            {
                                "type": "function_call",
                                "call_id": tc.id,
                                "name": tc.name,
                                "arguments": json.dumps(tc.arguments),
                            }
                        )
                elif not content:
                    input_items.append({"role": "assistant", "content": ""})

            elif msg.role == "tool":
                # Convert tool result to Responses API function_call_output
                if isinstance(content, (dict, list)):
                    output_str = json.dumps(content)
                else:
                    output_str = str(content) if content else ""
                input_items.append(
                    {
                        "type": "function_call_output",
                        "call_id": msg.tool_call_id or "",
                        "output": output_str,
                    }
                )

        return input_items

    @staticmethod
    def _convert_tools_for_responses(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Convert Chat Completions tool format to Responses API format.

        Chat Completions: {type: "function", function: {name, description, parameters}}
        Responses API:    {type: "function", name, description, parameters}
        """
        responses_tools = []
        for tool in tools:
            if tool.get("type") == "function" and "function" in tool:
                func = tool["function"]
                resp_tool: dict[str, Any] = {
                    "type": "function",
                    "name": func.get("name"),
                    "parameters": func.get("parameters", {}),
                }
                if func.get("description"):
                    resp_tool["description"] = func["description"]
                if func.get("strict") is not None:
                    resp_tool["strict"] = func["strict"]
                responses_tools.append(resp_tool)
            else:
                responses_tools.append(tool)
        return responses_tools

    @staticmethod
    def _convert_tool_choice_for_responses(tool_choice: Any) -> str | dict[str, str] | None:
        """Convert Chat Completions tool choice to the Responses API shape."""
        if tool_choice in ("none", "auto", "required"):
            return tool_choice
        if not isinstance(tool_choice, dict) or tool_choice.get("type") != "function":
            return None

        function = tool_choice.get("function")
        name = function.get("name") if isinstance(function, dict) else tool_choice.get("name")
        if not isinstance(name, str) or not name:
            return None
        return {"type": "function", "name": name}

    @staticmethod
    def _parse_responses_output(response: Any, model: str) -> CompletionResponse:
        """Parse Responses API output into canonical CompletionResponse.

        Extracts text content and tool calls from the response output items.
        Checks response.status for incomplete/truncated responses.
        """
        text_parts: list[str] = []
        tool_calls: list[ToolCall] = []

        for item in getattr(response, "output", []):
            item_type = getattr(item, "type", None)
            if item_type == "message":
                for part in getattr(item, "content", []):
                    if getattr(part, "type", None) == "output_text":
                        text_parts.append(getattr(part, "text", ""))
            elif item_type == "function_call":
                args_raw = getattr(item, "arguments", "{}")
                if isinstance(args_raw, dict):
                    arguments = args_raw
                else:
                    try:
                        arguments = json.loads(args_raw) if args_raw else {}
                    except (json.JSONDecodeError, TypeError):
                        arguments = {}
                tool_calls.append(
                    ToolCall(
                        id=getattr(item, "call_id", ""),
                        name=getattr(item, "name", ""),
                        arguments=arguments,
                    )
                )

        text = "".join(text_parts)

        usage = None
        resp_usage = getattr(response, "usage", None)
        if resp_usage:
            input_tokens = getattr(resp_usage, "input_tokens", 0) or 0
            output_tokens = getattr(resp_usage, "output_tokens", 0) or 0
            usage = {
                "prompt_tokens": input_tokens,
                "completion_tokens": output_tokens,
                "total_tokens": input_tokens + output_tokens,
            }
            cached = extract_cached_tokens(resp_usage)
            if cached:
                usage["cached_tokens"] = cached

        status = getattr(response, "status", "completed")
        if status == "incomplete":
            incomplete_reason = getattr(getattr(response, "incomplete_details", None), "reason", None)
            finish_reason = "content_filter" if incomplete_reason == "content_filter" else "length"
        elif status in ("failed", "cancelled"):
            finish_reason = "error"
        elif tool_calls:
            finish_reason = "tool_calls"
        else:
            finish_reason = "stop"

        return CompletionResponse(
            text=text,
            tool_calls=tool_calls if tool_calls else None,
            finish_reason=finish_reason,
            usage=usage,
            raw={
                "id": getattr(response, "id", f"responses-{int(time.time())}"),
                "object": "responses",
                "model": model,
                "finish_reason": finish_reason,
            },
        )

    def _message_to_openai(self, msg: Message) -> dict[str, Any]:
        """Convert canonical Message to OpenAI format."""
        return message_to_openai(msg)

    def _openai_to_completion(self, response: Any) -> CompletionResponse:
        """Convert OpenAI response to canonical CompletionResponse."""
        return openai_response_to_completion(response, self._provider)

    def _merge_header_cost(self, completion: CompletionResponse, headers: Any) -> CompletionResponse:
        """Attach the LiteLLM-gateway header cost when the body reported none.

        Body usage.cost wins, including gateway-calculated cost. The
        x-litellm-response-cost header supplies cost only when the body omits it.
        """
        if completion.cost_usd is not None:
            return completion
        header_cost = cost_from_response_headers(headers)
        if header_cost is None:
            return completion
        return completion.model_copy(update={"cost_usd": header_cost})

    def _merge_response_metadata(self, completion: CompletionResponse, headers: Any) -> CompletionResponse:
        """Attach gateway header cost AND allowlisted provider-trace headers (Phase 2).

        Only the non-streaming/Responses paths reach this (they hold a raw-response handle);
        streaming has no headers, so its ``provider_meta.headers`` stays None. The header
        allowlist lives in ``openai_compat`` so the direct-OpenRouter path shares one source.
        """
        completion = self._merge_header_cost(completion, headers)
        return merge_provider_headers(completion, headers, self._provider)

    def _build_request_kwargs(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None,
        hyperparams: ModelHyperparameters,
    ) -> tuple[dict[str, Any], AppliedEffort]:
        """Build the Chat Completions request and report its final effort parameter."""
        # Remote gateways can wrap a catalog ID in a deployment path and context suffix.
        catalog_model = strip_transport_model_suffix(self._model)
        if not model_exists(catalog_model):
            catalog_model = catalog_model.split("/")[-1].lower()
        kwargs = build_chat_completion_kwargs(self._model, messages, tools, hyperparams, catalog_model=catalog_model)
        effort_wire = "reasoning_effort"
        effort_dropped = False

        if self._model in _NATIVE_THINKING_LEVEL_MODELS:
            _sign_unsigned_tool_steps(kwargs["messages"])
            # The native provider parameter preserves every cataloged thinking level.
            extra_body = dict(kwargs.get("extra_body") or {})
            effort = extra_body.pop("reasoning_effort", kwargs.pop("reasoning_effort", None))
            spec = get_model_spec(self._model)
            if effort is None:
                effort = spec.default_reasoning_effort
            if spec.litellm_reasoning_efforts is None or effort not in spec.litellm_reasoning_efforts:
                raise ValueError(f"{self._model} reasoning_effort must be one of {spec.litellm_reasoning_efforts}")
            kwargs.pop("thinkingConfig", None)
            extra_body["thinkingConfig"] = {"thinkingLevel": effort, "includeThoughts": True}
            kwargs["extra_body"] = extra_body
            effort_wire = "thinkingConfig.thinkingLevel"

        # GPT-5 Chat Completions API doesn't support reasoning_effort with
        # function tools. SDK extra_body still takes precedence over these kwargs.
        if tools and "reasoning_effort" in kwargs and self._is_gpt5_model():
            dropped = kwargs.pop("reasoning_effort")
            effort_dropped = True
            logger.warning(
                f"Stripped reasoning_effort={dropped} - "
                f"not supported with function tools on Chat Completions API for {self._model}"
            )

        observation = applied_effort(kwargs, effort_wire)
        final_extra_body = kwargs.get("extra_body")
        # LiteLLM drops reasoning_effort=none on Anthropic. Haiku 5.5 would resume adaptive thinking.
        if observation.applied == "none" and model_exists(catalog_model):
            spec = get_model_spec(catalog_model)
            if "disabled" in (spec.thinking_modes or ()):
                extra_body = dict(final_extra_body or {})
                extra_body.pop("reasoning_effort", None)
                kwargs.pop("reasoning_effort", None)
                extra_body["thinking"] = {"type": "disabled"}
                kwargs["extra_body"] = extra_body
                observation = applied_effort(kwargs, "thinking.type")
        if effort_dropped and not (isinstance(final_extra_body, dict) and "reasoning_effort" in final_extra_body):
            observation = AppliedEffort(
                applied=None,
                wire="dropped",
                note="GPT-5 Chat Completions drops reasoning_effort when function tools are present.",
            )
        return kwargs, observation

    async def _complete_with_responses_api(
        self,
        client: AsyncOpenAI,
        messages: list[Message],
        hyperparams: ModelHyperparameters,
        tools: list[dict[str, Any]] | None = None,
        on_provider_dispatch: Callable[[], None] | None = None,
        on_effort_applied: Callable[[AppliedEffort], None] | None = None,
    ) -> CompletionResponse:
        """Complete using the Responses API.

        The Responses API supports tools, verbosity, and reasoning_effort together.
        This is extracted as a separate method (without retry decorator) so that
        both complete() and stream() can call it without nesting retries (3x3=9).
        """
        input_items = self._convert_messages_for_responses(messages)

        # Responses API requires max_output_tokens >= 16
        max_tokens = max(hyperparams.max_tokens, 16)

        request_params: dict[str, Any] = {
            "model": self._model,
            "input": input_items,
            "max_output_tokens": max_tokens,
        }

        if hyperparams.verbosity is not None:
            request_params["text"] = {"verbosity": hyperparams.verbosity}

        if hyperparams.reasoning_effort is not None:
            request_params["reasoning"] = {"effort": hyperparams.reasoning_effort}

        model_name = self._model.split("/")[-1].lower()
        spec = get_model_spec(model_name) if model_exists(model_name) else None
        supports_sampling = spec is None or spec.supports_sampling_at_effort(hyperparams.reasoning_effort)
        if hyperparams.temperature is not None and supports_sampling:
            request_params["temperature"] = hyperparams.temperature
        # Conditional models advertise top_p at none; retain older Responses request behavior.
        if (
            hyperparams.top_p is not None
            and supports_sampling
            and spec is not None
            and spec.sampling_requires_no_reasoning
            and spec.supports_top_p
        ):
            request_params["top_p"] = hyperparams.top_p

        if tools:
            request_params["tools"] = self._convert_tools_for_responses(tools)

        tool_choice = self._convert_tool_choice_for_responses(hyperparams.extra.get("openai", {}).get("tool_choice"))
        if tool_choice is not None:
            request_params["tool_choice"] = tool_choice

        # Forward extra_headers (e.g., User-Agent from incoming Claude Code request)
        extra_headers = hyperparams.extra.get("openai", {}).get("extra_headers")
        if extra_headers:
            request_params["extra_headers"] = extra_headers

        tools_log = f", tools={len(tools)}" if tools else ""
        logger.info(
            f"Responses API call: model={self._model}, "
            f"verbosity={hyperparams.verbosity}, reasoning={hyperparams.reasoning_effort}{tools_log}"
        )

        if on_provider_dispatch is not None:
            on_provider_dispatch()
        if on_effort_applied is not None:
            on_effort_applied(applied_effort(request_params, "reasoning.effort"))
        raw = await client.responses.with_raw_response.create(**request_params)
        completion = self._parse_responses_output(raw.parse(), self._model)
        return self._merge_response_metadata(completion, raw.headers)

    @retry(
        retry=retry_if_exception(lambda e: isinstance(e, Exception) and LiteLLMClient._is_retryable_error(e)),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        reraise=True,
    )
    async def _make_completion_request(
        self,
        client: AsyncOpenAI,
        messages: list[Message],
        tools: list[dict[str, Any]] | None,
        merged_params: ModelHyperparameters,
        on_provider_dispatch: Callable[[], None] | None,
        on_effort_applied: Callable[[AppliedEffort], None] | None = None,
    ) -> CompletionResponse:
        """Make the completion request with retry logic.

        Retry is applied here (not on complete()) so tenacity sees raw
        OpenAI exceptions (RateLimitError, APIStatusError) before they
        are wrapped into ProviderError/AuthenticationError.
        """
        if self._should_use_responses_api(tools, merged_params):
            return await self._complete_with_responses_api(
                client,
                messages,
                merged_params,
                tools=tools,
                on_provider_dispatch=on_provider_dispatch,
                on_effort_applied=on_effort_applied,
            )

        kwargs, effort = self._build_request_kwargs(messages, tools, merged_params)
        if self._model in _VERTEX_UNARY_32K_MODELS:
            # The catalog's 64K limit applies to streamGenerateContent and the Google AI routes.
            extra_body = kwargs.get("extra_body")
            if isinstance(extra_body, dict):
                kwargs["extra_body"] = extra_body.copy()
            for body in (kwargs, kwargs.get("extra_body")):
                if not isinstance(body, dict):
                    continue
                for field in ("max_tokens", "max_completion_tokens", "max_output_tokens", "maxOutputTokens"):
                    value = body.get(field)
                    if isinstance(value, int):
                        body[field] = min(value, 32_768)
        # with_raw_response exposes the x-litellm-response-cost header the typed
        # .create() drops; .parse() returns the same ChatCompletion model.
        if on_provider_dispatch is not None:
            on_provider_dispatch()
        if on_effort_applied is not None:
            on_effort_applied(effort)
        raw = await client.chat.completions.with_raw_response.create(**kwargs)
        completion = self._openai_to_completion(raw.parse())
        return self._merge_response_metadata(completion, raw.headers)

    async def complete(
        self,
        messages: list[Message],
        *,
        tools: list[dict[str, Any]] | None = None,
        hyperparams: ModelHyperparameters | None = None,
        on_provider_dispatch: Callable[[], None] | None = None,
        on_effort_applied: Callable[[AppliedEffort], None] | None = None,
    ) -> CompletionResponse:
        """Non-streaming completion.

        Uses Responses or Chat Completions according to the model catalog.

        Args:
            messages: List of messages in the conversation.
            tools: Optional list of tool definitions.
            hyperparams: Optional hyperparameters to override defaults.
            on_provider_dispatch: Optional callback fired immediately before provider I/O.
            on_effort_applied: Optional callback describing the final outbound effort before provider I/O.

        Returns:
            CompletionResponse with text, optional tool_calls, and usage.

        Raises:
            ProviderError: If the API call fails.
            AuthenticationError: If authentication fails.
        """
        merged_params = merge_hyperparams(self._default_hyperparams, hyperparams)
        client = await self._get_client()

        try:
            return await self._make_completion_request(
                client,
                messages,
                tools,
                merged_params,
                on_provider_dispatch,
                on_effort_applied=on_effort_applied,
            )
        except (ProviderError, AuthenticationError):
            # Already wrapped, re-raise as-is
            raise
        except Exception as e:
            error_str = str(e).lower()
            if "authentication" in error_str or "unauthorized" in error_str:
                await self._credentials.invalidate(self._provider)
                await self._close_client()
                raise AuthenticationError(self._provider, str(e)) from e
            raise ProviderError(self._provider, e) from e

    async def _close_client(self) -> None:
        """Close and discard the cached HTTP client.

        Forces credential re-resolution on next request. Especially
        important when a custom httpx.AsyncClient with SSL context was
        created (remote LiteLLM with root CA).
        """
        client = self._client
        self._client = None
        if client is not None:
            try:
                await client.close()
            except Exception:
                pass

    async def stream(
        self,
        messages: list[Message],
        *,
        tools: list[dict[str, Any]] | None = None,
        hyperparams: ModelHyperparameters | None = None,
        on_provider_dispatch: Callable[[], None] | None = None,
        on_effort_applied: Callable[[AppliedEffort], None] | None = None,
    ) -> AsyncGenerator[StreamEvent, None]:
        """Streaming completion.

        Models using Responses emit synthetic events from a non-streaming request.

        Yields canonical StreamEvent objects. For tool calls, accumulate
        ToolCallDelta events until response_end.

        Args:
            messages: List of messages in the conversation.
            tools: Optional list of tool definitions.
            hyperparams: Optional hyperparameters to override defaults.
            on_provider_dispatch: Optional callback fired immediately before provider I/O.
            on_effort_applied: Optional callback describing the final outbound effort before provider I/O.

        Yields:
            StreamEvent objects (text_delta, tool_call_delta, response_end, usage, error).
        """
        merged_params = merge_hyperparams(self._default_hyperparams, hyperparams)
        client = await self._get_client()

        # This client's Responses path emits synthetic events from a complete response.
        if self._should_use_responses_api(tools, merged_params):
            try:
                logger.info(
                    f"Responses API (streaming fallback): model={self._model}, " f"verbosity={merged_params.verbosity}"
                )
                response = await self._complete_with_responses_api(
                    client,
                    messages,
                    merged_params,
                    tools=tools,
                    on_provider_dispatch=on_provider_dispatch,
                    on_effort_applied=on_effort_applied,
                )

                # Carry the provider_meta computed by _complete_with_responses_api onto the
                # synthetic events (it was previously dropped on this fallback path).
                if response.text:
                    yield StreamEvent(type="text_delta", text=response.text, provider_meta=response.provider_meta)

                # Emit tool call deltas so callers can accumulate them
                if response.tool_calls:
                    for i, tc in enumerate(response.tool_calls):
                        yield StreamEvent(
                            type="tool_call_delta",
                            tool_call_delta=ToolCallDelta(
                                index=i,
                                id=tc.id,
                                name=tc.name,
                                arguments_json=json.dumps(tc.arguments),
                            ),
                            provider_meta=response.provider_meta,
                        )

                if response.usage:
                    yield StreamEvent(
                        type="usage",
                        usage=response.usage,
                        cost_usd=response.cost_usd,
                        provider_meta=response.provider_meta,
                    )

                yield StreamEvent(
                    type="response_end",
                    tool_calls=response.tool_calls,
                    finish_reason=response.finish_reason,
                    usage=response.usage,
                    cost_usd=response.cost_usd,
                    provider_meta=response.provider_meta,
                )
                return

            except Exception as e:
                error_str = str(e).lower()
                if "authentication" in error_str or "unauthorized" in error_str:
                    await self._credentials.invalidate(self._provider)
                    await self._close_client()
                yield StreamEvent(type="error", error=str(e))
                return

        # Standard Chat Completions API streaming path
        accumulator = ToolCallAccumulator()
        usage_data: dict[str, int] | None = None
        cost_usd: float | None = None
        finish_reason: str | None = None

        try:
            kwargs, effort = self._build_request_kwargs(messages, tools, merged_params)
            kwargs["stream"] = True
            kwargs["stream_options"] = {"include_usage": True}

            if on_provider_dispatch is not None:
                on_provider_dispatch()
            if on_effort_applied is not None:
                on_effort_applied(effort)
            stream = await client.chat.completions.create(**kwargs)

            async for chunk in stream:
                # The final chunk carries aggregate usage.
                if chunk.usage:
                    usage_data = {
                        "prompt_tokens": chunk.usage.prompt_tokens,
                        "completion_tokens": chunk.usage.completion_tokens,
                        "total_tokens": chunk.usage.total_tokens,
                    }
                    cached = extract_cached_tokens(chunk.usage)
                    if cached:
                        usage_data["cached_tokens"] = cached
                    # The gateway may calculate cost in final usage or forward upstream cost.
                    # Its x-litellm-response-cost header is not reliably final on streams,
                    # so the stream carries body cost only.
                    chunk_cost = extract_reported_cost_usd(chunk.usage)
                    if chunk_cost is not None:
                        cost_usd = chunk_cost

                if not chunk.choices:
                    continue

                choice = chunk.choices[0]
                if isinstance(getattr(choice, "finish_reason", None), str):
                    finish_reason = choice.finish_reason
                delta = choice.delta

                if delta.content:
                    yield StreamEvent(type="text_delta", text=delta.content)

                if delta.tool_calls:
                    for tc_delta in delta.tool_calls:
                        idx = tc_delta.index
                        if idx is None and len(delta.tool_calls) == 1:
                            idx = accumulator.default_index()
                        tool_delta = ToolCallDelta(
                            index=idx,
                            id=tc_delta.id,
                            name=tc_delta.function.name if tc_delta.function else None,
                            arguments_json=(tc_delta.function.arguments or "") if tc_delta.function else "",
                        )
                        accumulator.add_delta(tool_delta)
                        yield StreamEvent(type="tool_call_delta", tool_call_delta=tool_delta)

            if usage_data:
                yield StreamEvent(type="usage", usage=usage_data, cost_usd=cost_usd)

            final_tool_calls = accumulator.finalize() if accumulator.has_pending() else None
            yield StreamEvent(
                type="response_end",
                tool_calls=final_tool_calls,
                finish_reason=finish_reason,
                usage=usage_data,
                cost_usd=cost_usd,
            )

        except Exception as e:
            error_str = str(e).lower()
            if "authentication" in error_str or "unauthorized" in error_str:
                await self._credentials.invalidate(self._provider)
                await self._close_client()
            yield StreamEvent(type="error", error=str(e))

    async def count_tokens(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
    ) -> int:
        """Estimate token count for messages and tools.

        Uses simple estimation (4 chars per token) since LiteLLM
        doesn't provide a tokenization endpoint.

        Args:
            messages: List of messages to count.
            tools: Optional list of tool definitions to include in count.

        Returns:
            Estimated token count.
        """
        openai_messages = [self._message_to_openai(m) for m in messages]
        total = estimate_message_tokens(openai_messages)

        if tools:
            tools_json = json.dumps(tools)
            total += len(tools_json) // 4

        return total
