"""LLM-01~03: Provider-specific tool loops (Anthropic, OpenAI, Google, Llama-family OpenAI-compatible endpoints) and per-stage JSON schema enforcement
(schema mode when supported, otherwise parse responses; one retry for parse failure), with exponential API-error backoff (D8 api_retry).
Exceeded limits/repeated failures raise LLMFailure with stage_kind. Calling components handle candidate/rule FAILED, run startup failure, or activity recording."""
import asyncio
import json
import logging
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import Enum

import jsonschema

from app.infra import LLMUnavailable
from app.llm.session import CAP_REACHED_MESSAGE, ToolLimitReached, Message, Session, ToolCall, ToolResult
from app.llm.tools import CallContext, ToolDef, ToolRelay, validate_llm_tool_arguments

log = logging.getLogger(__name__)


class StageKind(str, Enum):
    """LLM-02/03: Stage kinds determine failure handling: candidate/rule FAILED, bootstrap startup failure, or SM failure analysis activity record followed by the next failure signal."""
    CANDIDATE = "candidate"
    RULE = "rule"
    BOOTSTRAP = "bootstrap"
    SM_WATCH = "sm_watch"


# TRACE-01/GUIDE §7: Per-stage path markers for exhausted LLM-03 retries.
LLM_ERROR_PATHS = {StageKind.CANDIDATE: "PATH:llm_error_candidate", StageKind.RULE: "PATH:llm_error_rule",
                   StageKind.BOOTSTRAP: "PATH:llm_error_bootstrap", StageKind.SM_WATCH: "PATH:llm_error_sm_watch"}


class LLMFailure(Exception):
    """A stage-local model or request-contract failure, including irreducible context overflow.
    Other API errors raise LLMUnavailable and follow the infrastructure path."""

    def __init__(self, kind: str, stage_kind: StageKind, reason: str, attempts: int):
        super().__init__(f"{kind} ({stage_kind.value}) after {attempts} attempt(s): {reason}")
        self.kind = kind
        self.stage_kind = stage_kind
        self.reason = reason
        self.attempts = attempts


class PromptContextExceeded(Exception):
    """The provider rejected the request before generation because its input was too large."""


def _is_prompt_context_error(exc: Exception) -> bool:
    """Recognize context-size rejections without depending on one provider SDK or model."""
    if getattr(exc, "status_code", None) not in (400, 413):
        return False
    detail = str(exc).lower()
    body = getattr(exc, "body", None)
    if body is not None:
        detail += " " + str(body).lower()
    return any(phrase in detail for phrase in (
        "prompt too long", "context length", "context window", "context_length_exceeded",
        "input too long", "too many input tokens", "prompt_too_long", "context size",
    ))


@dataclass
class ProviderResponse:
    """LLM-01: Neutral provider response: text, tool calls, token usage, and stop reason (revision 31).
    stop_reason: STOP_END (normal/tool call), STOP_OUTPUT_LIMIT (output/context truncation), STOP_REFUSAL (model/safety refusal), or an unmodified provider value.
    stop_detail: Provider explanation, such as refusal classification."""
    text: str | None
    tool_calls: list = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    stop_reason: str | None = None
    stop_detail: str | None = None
    cached_input_tokens: int | None = None
    usage_reported: bool = False
    cache_creation_input_tokens: int | None = None


# LLM-02/GLB-12 (revision 31): Neutral response stop reasons.
STOP_END, STOP_OUTPUT_LIMIT, STOP_REFUSAL = "end", "output_limit", "refusal"
# LLM-01 (revision 31): Default per-response output limit matches D8 llm_max_output_tokens; the engine passes D8 explicitly. Shared by all providers.
MAX_OUTPUT_TOKENS_DEFAULT = 64000


# LLM-02: Schema mode policy: always, no_tools (only without tools), or never (always parse).
SCHEMA_ALWAYS, SCHEMA_NO_TOOLS, SCHEMA_NEVER = "always", "no_tools", "never"


class Provider:
    """LLM-01: Shared adapter contract. Provider-specific SDKs, request formats, output-limit fields, stop reasons, and model/connection queries
    belong only in subclasses. Outside code never branches on provider names (revision 31). Register adapters by name in PROVIDER_ADAPTERS."""

    name = ""
    schema_mode = SCHEMA_NEVER
    max_output_tokens = MAX_OUTPUT_TOKENS_DEFAULT  # Per-response output limit (D8 llm_max_output_tokens).

    @classmethod
    def create(cls, model: str, api_key: str, base_url: str | None, max_output_tokens: int) -> "Provider":
        """LLM-01/ADM-01: Construct the adapter from model, API key, endpoint, and output-limit settings."""
        raise NotImplementedError

    @classmethod
    async def list_models(cls, api_key: str, base_url: str | None) -> list:
        """ADM-10(a): List this provider's models."""
        raise NotImplementedError

    @classmethod
    async def probe(cls, model: str, api_key: str, base_url: str | None) -> None:
        """ADM-10(a) (revision 31): Check key/model acceptance using the lightest real request for this provider. Propagate failures."""
        raise NotImplementedError

    def supports_schema_mode(self, has_tools: bool) -> bool:
        """LLM-02: Whether this call can use schema mode."""
        return self.schema_mode == SCHEMA_ALWAYS or (self.schema_mode == SCHEMA_NO_TOOLS and not has_tools)

    def api_schema(self, schema: dict) -> dict | None:
        """LLM-02 (revision 31): Prepare a provider-compatible schema, or return None to parse the stage response instead."""
        return schema

    async def generate(self, system: str, messages: list, tools: list, schema: dict | None) -> ProviderResponse:
        """LLM-01: Generate one turn; a non-None schema enables schema mode."""
        raise NotImplementedError

    def is_retryable(self, exc: BaseException) -> bool:
        """LLM-03: Whether this is a rate-limit, network, or server error."""
        raise NotImplementedError


def _fully_typed(schema) -> bool:
    """LLM-02 (revision 31): Whether every value has a type (or anyOf/allOf/oneOf), every object has properties, and every array has items."""
    if not isinstance(schema, dict):
        return False
    variants = schema.get("anyOf") or schema.get("oneOf") or schema.get("allOf")
    if variants:
        return all(_fully_typed(v) for v in variants)
    t = schema.get("type")
    if not isinstance(t, str):
        return False
    if t == "object":
        extra = schema.get("additionalProperties")
        return "properties" in schema and extra in (None, False) and all(_fully_typed(v) for v in schema["properties"].values())
    if t == "array":
        return "items" in schema and _fully_typed(schema["items"])
    return True


def _json_text(value) -> str:
    """LLM-01: Serialize a tool result as text."""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))


class AnthropicProvider(Provider):
    """LLM-01: Anthropic Messages API adapter (anthropic SDK), with output_config.format(json_schema) structured output."""

    name = "anthropic"
    schema_mode = SCHEMA_ALWAYS

    def __init__(self, client, model: str, max_output_tokens: int = MAX_OUTPUT_TOKENS_DEFAULT, schema_mode: str | None = None):
        """LLM-01: client = anthropic.AsyncAnthropic or a mock with messages.stream. Set the output limit in max_tokens;
        models with thinking enabled share the limit between thinking and answers. Large limits require streaming."""
        self.client = client
        self.model = model
        self.max_output_tokens = int(max_output_tokens)
        if schema_mode:
            self.schema_mode = schema_mode

    def api_schema(self, schema: dict) -> dict | None:
        """LLM-02 (revision 31): Anthropic structured output requires closed objects (additionalProperties false). For fully specified object-root schemas,
        use anthropic.transform_schema to close objects and move unsupported constraints into descriptions. Return None for unconstrained fields
        (missing types, objects without properties, arrays without items): closing them would erase their contents, so parse responses instead.
        Both paths validate the response against the original schema (LLMClient.run_stage)."""
        import anthropic

        if schema.get("type") != "object" or not _fully_typed(schema):
            return None
        return anthropic.transform_schema(schema)

    @staticmethod
    def _messages(messages: list) -> list:
        out = []
        for m in messages:
            if m.role == "assistant":
                blocks = []
                if m.text:
                    blocks.append({"type": "text", "text": m.text})
                for tc in m.tool_calls:
                    blocks.append({"type": "tool_use", "id": tc.id, "name": tc.name, "input": tc.args})
                if not blocks:  # LLM-02 (revision 31): Skip empty response turns before retry; the API rejects empty messages as infrastructure errors.
                    continue
                out.append({"role": "assistant", "content": blocks})
            elif m.tool_results:
                out.append({"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": r.call_id, "content": _json_text(r.content)} for r in m.tool_results
                ]})
            else:
                out.append({"role": "user", "content": m.text or ""})
        return out

    @staticmethod
    def _cache_marks(system: str, msgs: list) -> tuple:
        """LLM-01: Cache the stable role and reference skill, then the last immutable assistant turn."""
        sys_blocks = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
        for m in msgs:
            if (m["role"] == "user" and isinstance(m["content"], str)
                    and m["content"].startswith("Reference skill (tool and source guidance):\n")):
                m["content"] = [{"type": "text", "text": m["content"],
                                 "cache_control": {"type": "ephemeral"}}]
                break
        for m in reversed(msgs):
            if m["role"] == "assistant" and m["content"]:
                m["content"][-1] = dict(m["content"][-1], cache_control={"type": "ephemeral"})
                break
        return sys_blocks, msgs

    async def generate(self, system, messages, tools, schema):
        sys_blocks, msgs = self._cache_marks(system, self._messages(messages))
        kwargs = dict(model=self.model, max_tokens=self.max_output_tokens, system=sys_blocks, messages=msgs)
        if tools:
            kwargs["tools"] = [{"name": t.name, "description": t.description, "input_schema": t.parameters} for t in tools]
        if schema is not None:
            kwargs["output_config"] = {"format": {"type": "json_schema", "schema": schema}}
        async with self.client.messages.stream(**kwargs) as stream:  # Stream large max_tokens requests to satisfy SDK request-duration limits.
            resp = await stream.get_final_message()
        text_parts, calls = [], []
        for block in resp.content:
            if getattr(block, "type", None) == "text":
                text_parts.append(block.text)
            elif getattr(block, "type", None) == "tool_use":
                calls.append(ToolCall(id=block.id, name=block.name, args=dict(block.input or {})))
        usage = getattr(resp, "usage", None)
        raw_stop = getattr(resp, "stop_reason", None)
        stop = {"end_turn": STOP_END, "tool_use": STOP_END, "stop_sequence": STOP_END, "pause_turn": STOP_END, "max_tokens": STOP_OUTPUT_LIMIT,
                "model_context_window_exceeded": STOP_OUTPUT_LIMIT, "refusal": STOP_REFUSAL}.get(raw_stop, raw_stop)
        details = getattr(resp, "stop_details", None)
        detail = getattr(details, "category", None) or getattr(details, "explanation", None) if details is not None else None
        # GLB-11: Count all input tokens for session length; input_tokens excludes cached content, so add cache reads and writes.
        total_in = sum(int(getattr(usage, f, 0) or 0) for f in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
        return ProviderResponse(
            text="".join(text_parts) or None,
            tool_calls=calls,
            input_tokens=total_in,
            output_tokens=getattr(usage, "output_tokens", 0) or 0,
            cached_input_tokens=getattr(usage, "cache_read_input_tokens", 0) if usage else None,
            cache_creation_input_tokens=getattr(usage, "cache_creation_input_tokens", 0) if usage else None,
            usage_reported=usage is not None,
            stop_reason=stop,
            stop_detail=raw_stop if stop == STOP_OUTPUT_LIMIT else (None if detail is None else str(detail)),
        )

    def is_retryable(self, exc):
        import anthropic

        if isinstance(exc, (anthropic.RateLimitError, anthropic.APIConnectionError)):
            return True
        return isinstance(exc, anthropic.APIStatusError) and exc.status_code >= 500

    @classmethod
    def create(cls, model, api_key, base_url, max_output_tokens):
        import anthropic

        return cls(anthropic.AsyncAnthropic(api_key=api_key, base_url=base_url), model, max_output_tokens=max_output_tokens)

    @classmethod
    async def list_models(cls, api_key, base_url):
        import anthropic

        return sorted([m.id async for m in anthropic.AsyncAnthropic(api_key=api_key, base_url=base_url).models.list()])

    @classmethod
    async def probe(cls, model, api_key, base_url):
        import anthropic

        # Count tokens to validate the key and model without generating output.
        await anthropic.AsyncAnthropic(api_key=api_key, base_url=base_url).messages.count_tokens(model=model, messages=[{"role": "user", "content": "ping"}])


class _OpenAISDKAdapter(Provider):
    """LLM-01: Shared openai SDK adapter logic for official OpenAI and compatible endpoints: client, model list, and retry classification."""

    key_required = True

    def __init__(self, client, model: str, max_output_tokens: int = MAX_OUTPUT_TOKENS_DEFAULT, schema_mode: str | None = None):
        """LLM-01: client = openai.AsyncOpenAI(api_key, base_url), or a mock with the same methods."""
        self.client = client
        self.model = model
        self.max_output_tokens = int(max_output_tokens)
        if schema_mode:
            self.schema_mode = schema_mode

    @classmethod
    def _client(cls, api_key, base_url):
        import openai

        return openai.AsyncOpenAI(api_key=api_key if cls.key_required else (api_key or "none"), base_url=base_url)

    @classmethod
    def create(cls, model, api_key, base_url, max_output_tokens):
        return cls(cls._client(api_key, base_url), model, max_output_tokens=max_output_tokens)

    @classmethod
    async def list_models(cls, api_key, base_url):
        return sorted([m.id async for m in cls._client(api_key, base_url).models.list()])

    def is_retryable(self, exc):
        import openai

        if isinstance(exc, (openai.RateLimitError, openai.APIConnectionError)):
            return True
        return isinstance(exc, openai.APIStatusError) and exc.status_code >= 500


def _tool_call(call_id, name, arguments) -> ToolCall:
    """LLM-01 (revision 31): Parse tool-call argument text into ToolCall. Preserve failures as invalid_argument for the LLM; never execute with substituted empty arguments."""
    try:
        args, err = json.loads(arguments or "{}"), None
    except ValueError as exc:
        args, err = {}, f"arguments are not valid JSON: {exc}"
    if err is None and not isinstance(args, dict):
        args, err = {}, "arguments must be a JSON object"
    return ToolCall(id=call_id, name=name, args=args, args_error=err, raw_arguments=arguments)


class OpenAIProvider(_OpenAISDKAdapter):
    """LLM-01 (revision 31): Official OpenAI adapter using Responses API (the default API supported by all models; some lack Chat Completions).
    Structured output uses text.format json_schema; max_output_tokens includes reasoning; responses are not stored by OpenAI (store=False).
    Disable strict function tools: this API defaults to strict, requiring closed objects and all properties required, unlike MCP tool schemas."""

    name = "openai"
    schema_mode = SCHEMA_ALWAYS

    def api_schema(self, schema: dict) -> dict | None:
        """LLM-02 (revision 31): Structured output accepts only object-root schemas (root anyOf/array returns 400); otherwise parse responses."""
        return schema if schema.get("type") == "object" else None

    @classmethod
    async def probe(cls, model, api_key, base_url):
        # Retrieve model information to check key and model access without generation; every request to this API requires a key.
        # Avoid one-token generation: reasoning models cannot finish within it and are rejected for reaching the output limit.
        await cls._client(api_key, base_url).models.retrieve(model)

    @staticmethod
    def _input(messages: list) -> list:
        out = []
        for m in messages:
            if m.role == "assistant":  # Skip empty response turns before retry (LLM-02).
                if m.text:
                    out.append({"role": "assistant", "content": m.text})
                for tc in m.tool_calls:
                    out.append({"type": "function_call", "call_id": tc.id, "name": tc.name, "arguments": _json_text(tc.args)})
            elif m.tool_results:
                for r in m.tool_results:
                    out.append({"type": "function_call_output", "call_id": r.call_id, "output": _json_text(r.content)})
            else:
                out.append({"role": "user", "content": m.text or ""})
        return out

    async def generate(self, system, messages, tools, schema):
        kwargs = dict(model=self.model, instructions=system, input=self._input(messages), max_output_tokens=self.max_output_tokens, store=False)
        if tools:
            kwargs["tools"] = [{"type": "function", "name": t.name, "description": t.description, "parameters": t.parameters, "strict": False}
                               for t in tools]
        if schema is not None:
            kwargs["text"] = {"format": {"type": "json_schema", "name": "stage_output", "schema": schema, "strict": False}}
        resp = await self.client.responses.create(**kwargs)
        text_parts, calls, refusal = [], [], None
        for item in getattr(resp, "output", None) or []:
            kind = getattr(item, "type", None)
            if kind == "message":
                for part in getattr(item, "content", None) or []:
                    if getattr(part, "type", None) == "output_text":
                        text_parts.append(part.text)
                    elif getattr(part, "type", None) == "refusal":
                        refusal = part.refusal
            elif kind == "function_call":
                calls.append(_tool_call(item.call_id, item.name, item.arguments))
        usage = getattr(resp, "usage", None)
        reason = getattr(getattr(resp, "incomplete_details", None), "reason", None)
        if refusal is not None:
            stop, detail = STOP_REFUSAL, refusal
        elif getattr(resp, "status", None) == "incomplete":
            stop = {"max_output_tokens": STOP_OUTPUT_LIMIT, "content_filter": STOP_REFUSAL}.get(reason, reason)
            detail = reason
        else:
            stop, detail = STOP_END, None
        return ProviderResponse(
            text="".join(text_parts) or None,
            tool_calls=calls,
            input_tokens=getattr(usage, "input_tokens", 0) or 0,  # This API includes cached tokens in input_tokens (GLB-11).
            output_tokens=getattr(usage, "output_tokens", 0) or 0,
            stop_reason=stop,
            stop_detail=detail,
            cached_input_tokens=getattr(getattr(usage, "input_tokens_details", None), "cached_tokens", None),
            usage_reported=usage is not None,
        )


class OpenAICompatibleProvider(_OpenAISDKAdapter):
    """LLM-01: OpenAI-compatible endpoint adapter (server selected by base_url), using commonly supported Chat Completions.
    Always parse responses because structured-output support varies. Use max_tokens; API keys are optional for servers that do not require them."""

    name = "openai_compatible"
    schema_mode = SCHEMA_NEVER
    key_required = False

    @classmethod
    async def probe(cls, model, api_key, base_url):
        # Use short generation: some compatible servers expose model lists/details without authentication, so only generation validates the key.
        await cls._client(api_key, base_url).chat.completions.create(model=model, messages=[{"role": "user", "content": "ping"}], max_tokens=1)

    @staticmethod
    def _messages(system: str, messages: list) -> list:
        out = [{"role": "system", "content": system}]
        for m in messages:
            if m.role == "assistant":
                if not m.text and not m.tool_calls:  # LLM-02 (revision 31): Skip empty response turns before retry.
                    continue
                # LLM-01 (revision 31): Tool-only turns use an empty string body instead of null, which some compatible servers reject.
                item = {"role": "assistant", "content": m.text or ""}
                if m.tool_calls:
                    item["tool_calls"] = [
                        {"id": tc.id, "type": "function", "function": {"name": tc.name, "arguments": _json_text(tc.args)}}
                        for tc in m.tool_calls
                    ]
                out.append(item)
            elif m.tool_results:
                for r in m.tool_results:
                    out.append({"role": "tool", "tool_call_id": r.call_id, "content": _json_text(r.content)})
            else:
                out.append({"role": "user", "content": m.text or ""})
        return out

    async def generate(self, system, messages, tools, schema):
        kwargs = dict(model=self.model, messages=self._messages(system, messages), max_tokens=self.max_output_tokens)
        if tools:
            kwargs["tools"] = [
                {"type": "function", "function": {"name": t.name, "description": t.description, "parameters": t.parameters}} for t in tools
            ]
        if schema is not None:
            kwargs["response_format"] = {"type": "json_schema", "json_schema": {"name": "stage_output", "schema": schema}}
        resp = await self.client.chat.completions.create(**kwargs)
        choice = resp.choices[0]
        msg = choice.message
        calls = [_tool_call(tc.id, tc.function.name, tc.function.arguments) for tc in msg.tool_calls or [] if getattr(tc, "function", None) is not None]
        usage = getattr(resp, "usage", None)
        raw_stop = getattr(choice, "finish_reason", None)
        stop = {"stop": STOP_END, "tool_calls": STOP_END, "function_call": STOP_END, "length": STOP_OUTPUT_LIMIT,
                "content_filter": STOP_REFUSAL}.get(raw_stop, raw_stop)
        return ProviderResponse(
            text=msg.content or None,
            tool_calls=calls,
            input_tokens=getattr(usage, "prompt_tokens", 0) or 0,
            output_tokens=getattr(usage, "completion_tokens", 0) or 0,
            stop_reason=stop,
            stop_detail=raw_stop if stop in (STOP_REFUSAL, STOP_OUTPUT_LIMIT) else None,
        )


class GoogleProvider(Provider):
    """LLM-01: Google Gemini adapter (google-genai SDK). Structured output uses response_mime_type=application/json and response_json_schema, only without tools."""

    name = "google"
    schema_mode = SCHEMA_NO_TOOLS

    def api_schema(self, schema: dict) -> dict | None:
        """LLM-02 (revision 31): Use schema mode only for object-root schemas; other root shapes are unverified for this API, so parse responses."""
        return schema if schema.get("type") == "object" else None

    def __init__(self, client, model: str, max_output_tokens: int = MAX_OUTPUT_TOKENS_DEFAULT, schema_mode: str | None = None):
        """LLM-01: client = google.genai.Client(api_key), or mock with aio.models.generate_content. Output limit is max_output_tokens."""
        self.client = client
        self.model = model
        self.max_output_tokens = int(max_output_tokens)
        if schema_mode:
            self.schema_mode = schema_mode

    @staticmethod
    def _contents(messages: list) -> list:
        from google.genai import types as gt

        out = []
        for m in messages:
            if m.role == "assistant":
                parts = []
                if m.text:
                    parts.append(gt.Part(text=m.text))
                for tc in m.tool_calls:
                    parts.append(gt.Part(function_call=gt.FunctionCall(id=tc.id, name=tc.name, args=tc.args)))
                if not parts:  # LLM-02 (revision 31): Skip empty turns before retry; the API rejects empty Content.
                    continue
                out.append(gt.Content(role="model", parts=parts))
            elif m.tool_results:
                parts = []
                for r in m.tool_results:
                    payload = r.content if isinstance(r.content, dict) else {"result": r.content}
                    parts.append(gt.Part(function_response=gt.FunctionResponse(id=r.call_id, name=r.name, response=payload)))
                out.append(gt.Content(role="user", parts=parts))
            else:
                out.append(gt.Content(role="user", parts=[gt.Part(text=m.text or "")]))
        return out

    async def generate(self, system, messages, tools, schema):
        from google.genai import types as gt

        cfg = dict(system_instruction=system, max_output_tokens=self.max_output_tokens)
        if tools:
            cfg["tools"] = [gt.Tool(function_declarations=[
                gt.FunctionDeclaration(name=t.name, description=t.description, parameters_json_schema=t.parameters) for t in tools
            ])]
        if schema is not None:
            cfg["response_mime_type"] = "application/json"
            cfg["response_json_schema"] = schema
        resp = await self.client.aio.models.generate_content(
            model=self.model, contents=self._contents(messages), config=gt.GenerateContentConfig(**cfg)
        )
        text_parts, calls = [], []
        cands = getattr(resp, "candidates", None) or []
        parts = (cands[0].content.parts if cands and cands[0].content else None) or []
        for i, p in enumerate(parts):
            fc = getattr(p, "function_call", None)
            if fc is not None:
                calls.append(ToolCall(id=fc.id or f"{fc.name}-{i}", name=fc.name, args=dict(fc.args or {})))
            elif getattr(p, "text", None):
                text_parts.append(p.text)
        um = getattr(resp, "usage_metadata", None)
        fr = getattr(cands[0], "finish_reason", None) if cands else None
        raw_stop = getattr(fr, "name", None) or (str(fr) if fr is not None else None)
        stop = (STOP_END if raw_stop in (None, "STOP", "FINISH_REASON_UNSPECIFIED") else STOP_OUTPUT_LIMIT if raw_stop == "MAX_TOKENS"
                else STOP_REFUSAL if raw_stop in ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "RECITATION", "IMAGE_SAFETY") else raw_stop)
        return ProviderResponse(
            text="".join(text_parts) or None,
            tool_calls=calls,
            input_tokens=getattr(um, "prompt_token_count", 0) or 0,
            output_tokens=getattr(um, "candidates_token_count", 0) or 0,
            stop_reason=stop,
            stop_detail=raw_stop if stop in (STOP_REFUSAL, STOP_OUTPUT_LIMIT) else None,
        )

    def is_retryable(self, exc):
        import httpx
        from google.genai import errors

        if isinstance(exc, httpx.TransportError):
            return True
        if isinstance(exc, errors.APIError):
            code = getattr(exc, "code", None) or 0
            return code == 429 or code >= 500
        return False

    @classmethod
    def create(cls, model, api_key, base_url, max_output_tokens):
        from google import genai

        return cls(genai.Client(api_key=api_key), model, max_output_tokens=max_output_tokens)

    @classmethod
    async def list_models(cls, api_key, base_url):
        from google import genai

        return sorted([str(m.name).removeprefix("models/") async for m in await genai.Client(api_key=api_key).aio.models.list()])

    @classmethod
    async def probe(cls, model, api_key, base_url):
        from google import genai

        # Count tokens to validate the key and model without generation.
        await genai.Client(api_key=api_key).aio.models.count_tokens(model=model, contents="ping")


# LLM-01: Supported adapters map configuration provider names to classes. Outside code selects providers only through this table.
PROVIDER_ADAPTERS: dict = {cls.name: cls for cls in (AnthropicProvider, OpenAIProvider, OpenAICompatibleProvider, GoogleProvider)}


def _adapter(provider: str):
    """LLM-01: Map a configured provider to its adapter class, or raise ValueError."""
    try:
        return PROVIDER_ADAPTERS[provider]
    except KeyError:
        raise ValueError(f"unknown provider: {provider!r}") from None


def make_provider(provider: str, model: str, api_key: str, base_url: str | None = None, max_output_tokens: int | None = None) -> Provider:
    """LLM-01, ADM-01: Build an adapter from provider/model, in-memory API key, endpoint, and D8 llm_max_output_tokens."""
    return _adapter(provider).create(model, api_key, base_url, int(max_output_tokens or MAX_OUTPUT_TOKENS_DEFAULT))


async def probe_model(provider: str, model: str, api_key: str, base_url: str | None = None) -> None:
    """ADM-10(a) (revision 31): Make a real connection-check request to validate key/model acceptance; some servers expose model lists without keys.
    The adapter selects the lightest real request. Propagate failures unchanged."""
    await _adapter(provider).probe(model, api_key, base_url)


async def list_models(provider: str, api_key: str, base_url: str | None = None) -> list:
    """ADM-10(a): Query adapter model lists for the settings model-list/connection checks. Propagate failures unchanged."""
    return await _adapter(provider).list_models(api_key, base_url)


def parse_json_output(text: str | None):
    """LLM-02: Extract one JSON value from a response, allowing code fences/surrounding noise; raise ValueError on failure."""
    if not text or not text.strip():
        raise ValueError("empty response")
    s = text.strip()
    try:
        return json.loads(s)
    except ValueError:
        pass
    if s.startswith("```"):
        s = s.strip("`")
        if s.lower().startswith("json"):
            s = s[4:]
        try:
            return json.loads(s.strip())
        except ValueError:
            pass
    start, end = s.find("{"), s.rfind("}")
    if start != -1 and end > start:
        return json.loads(s[start:end + 1])
    raise ValueError("no JSON object in response")


# LLM-02: Product-independent message for the single parse/schema retry.
REREQUEST_MESSAGE = "Output format violation: {error}. Return only one JSON value matching the requested JSON schema."
# LLM-02: In parsing mode, insert schema instructions immediately before the stage card (revision 31: keep system prompt and card unchanged, GLB-07).
PARSE_MODE_INSTRUCTION = "Return the final response as a single JSON value matching this JSON Schema:\n{schema}"


class LLMClient:
    """LLM-01~03: Run one stage: card → tool-call loop → schema-conforming final JSON."""

    def __init__(self, provider: Provider, api_retry: int, sleep=asyncio.sleep, backoff_base_s: float = 1.0, cap_overrun_turns: int = 3):
        """LLM-03: api_retry = D8 retry count; sleep is replaceable in tests. Delay = backoff_base_s * 2**attempt (D8 default one second, doubling).
        LLM-04 (revision 30): cap_overrun_turns = D6 maximum consecutive tool-only turns after the limit message."""
        self.provider = provider
        self.api_retry = int(api_retry)
        self.sleep = sleep
        self.backoff_base_s = float(backoff_base_s)
        self.cap_overrun_turns = int(cap_overrun_turns)

    @asynccontextmanager
    async def _activity(self, session, ctx, kind, **details):
        """ADM-07/LLM-01: Observe actual calls without interpreting their meaning or changing feedback."""
        callback = getattr(self, "on_activity", None)
        event = {"id": uuid.uuid4().hex, "kind": kind,
                 "rule": getattr(ctx, "rule", None), "stage": getattr(ctx, "stage", None),
                 "candidate": session.budget.current_candidate,
                 "model": getattr(self.provider, "model", None), **details}
        result = {}
        if callback:
            await callback({**event, "phase": "started"})
        try:
            yield result
        except BaseException as exc:
            if callback:
                await callback({**event, "phase": "cancelled" if isinstance(exc, asyncio.CancelledError) else "error",
                                "error": f"{type(exc).__name__}: {exc}", **result})
            raise
        else:
            if callback:
                await callback({**event, "phase": "returned", **result})

    async def _call_with_backoff(self, session: Session, tools: list, api_schema: dict | None, stage_kind: StageKind, ctx=None) -> ProviderResponse:
        """Retry transient API errors. Route context rejections to stage-level rotation before treating other API errors as infrastructure failures."""
        system = session.system
        attempt = 0
        while True:
            started = time.monotonic()
            try:
                correction = next((m.text for m in reversed(session.messages)
                                   if m.role == "user" and m.text), None)
                correction = correction if correction and correction.startswith(REREQUEST_MESSAGE.split("{error}")[0]) else None
                async with self._activity(session, ctx, "model", attempt=attempt + 1,
                                          arguments={"output_schema": api_schema, "correction": correction}) as activity:
                    messages = list(session.messages)
                    if session.skill_text:
                        messages.insert(0, Message("user", text="Reference skill (tool and source guidance):\n" + session.skill_text))
                    if session.runtime_notice:
                        messages.append(Message("user", text=session.runtime_notice))
                    response = await self.provider.generate(system, messages, list(tools), api_schema)
                    activity["stop_reason"] = response.stop_reason
                    # ADM-07/LLM-02: Retain the exact public response, including rejected JSON; never hidden reasoning.
                    activity["result"] = {"text": response.text}
            except Exception as exc:  # noqa: BLE001 — Classify every provider SDK exception.
                await self._usage(session, ctx, started, attempt, error=type(exc).__name__)
                if _is_prompt_context_error(exc):
                    raise PromptContextExceeded(str(exc)) from exc
                if not self.provider.is_retryable(exc):
                    log.info(LLM_ERROR_PATHS[stage_kind])
                    raise LLMUnavailable(stage_kind.value, f"{type(exc).__name__}: {exc}", attempt + 1) from exc
                if attempt >= self.api_retry:
                    log.info(LLM_ERROR_PATHS[stage_kind])
                    raise LLMUnavailable(stage_kind.value, f"{type(exc).__name__}: {exc}", attempt + 1) from exc
                delay = self.backoff_base_s * (2 ** attempt)
                attempt += 1
                log.info("LLM-03 retry %d/%d after %.1fs (%s)", attempt, self.api_retry, delay, type(exc).__name__)
                await self.sleep(delay)
            else:
                await self._usage(session, ctx, started, attempt, response=response)
                return response

    async def _usage(self, session, ctx, started, attempt, response=None, error=None):
        """LLM-01/DM-01: Record each API attempt before parsing/refusal handling; never record credentials or message text."""
        callback = getattr(self, "on_usage", None)
        if callback is None:
            return
        await callback({
            "provider": self.provider.name, "model": getattr(self.provider, "model", None),
            "rule": getattr(ctx, "rule", None), "stage": getattr(ctx, "stage", None),
            "candidate": session.budget.current_candidate,
            "elapsed_s": time.monotonic() - started, "attempt": attempt + 1,
            "error": error, "input_tokens": response.input_tokens if response else None,
            "cached_input_tokens": response.cached_input_tokens if response else None,
            "cache_creation_input_tokens": response.cache_creation_input_tokens if response else None,
            "output_tokens": response.output_tokens if response else None,
            "usage_reported": response.usage_reported if response else False,
            "stop_reason": response.stop_reason if response else None})

    async def run_stage(
        self,
        session: Session,
        card: str,
        schema: dict,
        stage_kind: StageKind,
        tools: list | None = None,
        relay: ToolRelay | None = None,
        ctx: CallContext | None = None,
        resume_card=None,
        schema_mode: bool = True,
        validate_output=None,
        normalize_output=None,
    ) -> dict:
        """LLM-01/02/04, GLB-11: Add a card, relay tools (LLM-04 budgets, GLB-11 result summarization), and return schema-conforming final JSON.
        Parse/schema and validate_output contract failures share one retry before LLMFailure(parse_error).
        Rebuild history when the provider rejects an oversized request, without a configured session-length guess.
        schema_mode=False forces response parsing regardless of provider."""
        tools = list(tools or [])
        # A provider that supports structured output must never silently fall back because a stage schema is incompatible.
        supports_api_schema = schema_mode and self.provider.supports_schema_mode(bool(tools))
        api_schema = self.provider.api_schema(schema) if supports_api_schema else None
        if supports_api_schema and api_schema is None:
            raise ValueError("the stage output schema cannot be represented by this provider's structured output API")
        instruction = (PARSE_MODE_INSTRUCTION.format(schema=json.dumps(schema, ensure_ascii=False, separators=(",", ":")))
                       if api_schema is None else None)
        # Keep only the current stage's parse schema. Earlier schemas remain
        # irrelevant after their stage completes and otherwise grow every turn.
        if instruction != session.output_instruction:
            if session.output_instruction:
                session.messages = [message for message in session.messages
                                    if not (message.role == "user" and message.text == session.output_instruction)]
            if instruction:
                session.add_user(instruction)
        session.output_instruction = instruction
        session.add_user(card)
        parse_retries = 0
        context_retries = 0
        partial_output = ""
        last_incomplete = None
        empty_continuations = 0
        overrun = 0  # LLM-04 (revision 30): Consecutive tool-call turns after the limit message.
        unavailable = set()

        def rotate_context(*, retain_evidence: bool) -> None:
            # A tool result that has not yet been shown to the model must stay
            # paired with its call. Older history can be reconstructed from the
            # current stage card; a rejected request has consumed no model turn.
            pending = (session.messages[-2:] if len(session.messages) >= 2
                       and session.messages[-2].tool_calls and session.messages[-1].tool_results else [])
            resume_state = resume_card() if resume_card is not None else card
            session.resume(resume_state, preserve_evidence=True, retain_evidence=retain_evidence,
                           pending_call_ids={result.call_id for message in pending for result in message.tool_results})
            if resume_state == card:
                session.messages.pop(0)
            if instruction:
                session.add_user(instruction)
            session.output_instruction = instruction
            session.add_user(card)
            session.messages.extend(pending)

        while True:
            search_exhausted = (getattr(relay, "search_cap", None) is not None
                                and relay.search_calls >= relay.search_cap)
            available_tools = ([tool for tool in tools if tool.name not in unavailable
                                and not (search_exhausted and tool.name == "search")]
                               if session.budget.remaining and not partial_output else [])
            budget = session.budget
            active_candidate = budget.current_candidate
            used = budget.candidate_calls.get(active_candidate, 0) if active_candidate else budget.rule_calls
            limit = min(budget.candidate_cap, budget.candidate_allowance) if active_candidate else budget.rule_cap
            scope = ("bootstrap" if stage_kind is StageKind.BOOTSTRAP else
                     "watch" if stage_kind is StageKind.SM_WATCH else
                     "candidate" if active_candidate else "rule")
            host_limits = {"stage": getattr(ctx, "stage", None),
                           "scope": scope,
                           "tool_calls_used": used, "tool_calls_limit": limit,
                           "tool_calls_remaining": budget.remaining,
                           "available_tools": [tool.name for tool in available_tools],
                           "consecutive_capped_turns": overrun,
                           "max_consecutive_capped_turns": self.cap_overrun_turns}
            if getattr(relay, "search_cap", None) is not None:
                host_limits["bootstrap_search_remaining"] = max(0, relay.search_cap - relay.search_calls)
            # A tool-free stage cannot consume a tool-call budget; omit its irrelevant notice.
            session.runtime_notice = ("Host-enforced limits: " + json.dumps(host_limits, separators=(",", ":")) +
                ". Match offered tool JSON Schemas; invalid calls use budget. No offered tools: return final stage JSON."
                if tools else None)
            try:
                resp = await self._call_with_backoff(session, available_tools,
                                                     None if partial_output else api_schema, stage_kind, ctx)
            except PromptContextExceeded as exc:
                if context_retries >= 2:
                    raise LLMFailure("context_overflow", stage_kind,
                                     "the current stage still exceeds the provider context after history rotation", context_retries + 1) from exc
                before = session.history_chars()
                rotate_context(retain_evidence=context_retries == 0)
                context_retries += 1
                log.info("PATH:context_rejected_rotation")
                if session.history_chars() >= before:
                    if context_retries == 1:
                        rotate_context(retain_evidence=False)
                        context_retries += 1
                    if session.history_chars() >= before:
                        raise LLMFailure("context_overflow", stage_kind,
                                         "the current stage input alone exceeds the provider context", context_retries) from exc
                partial_output = ""
                continue
            context_retries = 0
            output_limited = resp.stop_reason == STOP_OUTPUT_LIMIT
            if resp.stop_reason == STOP_REFUSAL:  # Model/safety refusal is an LLM result; fail the stage directly because retrying would not help.
                raise LLMFailure("refusal", stage_kind, f"the model declined to answer ({resp.stop_detail or 'no category given'})", 1)
            session.consume_raw_results()  # GLB-11: Previous raw results have been consumed; replace with summaries.
            if output_limited and resp.tool_calls:
                # Never relay a tool call whose arguments may have been cut off.
                fingerprint = json.dumps([(call.name, call.args, call.raw_arguments) for call in resp.tool_calls], default=str)
                if fingerprint == last_incomplete:
                    raise LLMFailure("output_limit", stage_kind, "the provider repeatedly cut off the same tool call", 2)
                last_incomplete = fingerprint
                session.add_user("The previous tool call was cut off and was not executed. Return a complete tool call or final JSON.")
                continue
            if not resp.tool_calls and not (resp.text or "").strip():
                # A provider can report a normal end after generating tokens but
                # supply no answer text. This is no progress even when a prior
                # response was being continued; do not parse the empty suffix.
                session.consume_raw_results()
                if empty_continuations:
                    raise LLMFailure("empty_response", stage_kind,
                                     f"no response text after retry (stop_reason={resp.stop_reason})",
                                     empty_continuations + 1)
                empty_continuations += 1
                partial_output = ""
                last_incomplete = None
                if stage_kind is StageKind.BOOTSTRAP:
                    rotate_context(retain_evidence=True)
                session.add_user("The previous response contained no answer text. Return the complete stage JSON concisely.")
                continue
            session.add_assistant(resp.text, resp.tool_calls)
            if resp.tool_calls:
                results = []
                capped = False
                requested = []
                for tc in resp.tool_calls:
                    event = {"id": uuid.uuid4().hex, "kind": "tool", "call_id": tc.id, "tool": tc.name,
                             "arguments": tc.args, "arguments_error": tc.args_error, "raw_arguments": tc.raw_arguments,
                             "rule": getattr(ctx, "rule", None), "stage": getattr(ctx, "stage", None),
                             "candidate": session.budget.current_candidate, "model": getattr(self.provider, "model", None)}
                    requested.append((tc, event))
                    if getattr(self, "on_activity", None):
                        await self.on_activity({**event, "phase": "requested"})
                for tc, event in requested:
                    async with self._activity(session, ctx, **event) as activity:
                        offered = next((tool for tool in available_tools if tool.name == tc.name), None)
                        if not session.budget.consume():
                            result = ToolResult(tc.id, tc.name, CAP_REACHED_MESSAGE, raw=False)
                            capped = True
                            activity["not_dispatched"] = True
                        elif tc.name in unavailable:
                            result = ToolResult(tc.id, tc.name, CAP_REACHED_MESSAGE, raw=False)
                            capped = True
                            activity["not_dispatched"] = True
                        elif offered is None:
                            result = ToolResult(tc.id, tc.name, {
                                "error": "tool_not_available",
                                "detail": "Tool is not available in the current stage: " + tc.name,
                                "available_tools": [tool.name for tool in available_tools],
                                "instruction": "Use an offered tool or return the requested final JSON."
                            }, raw=False)
                            activity["not_dispatched"] = True
                        elif tc.args_error:
                            result = ToolResult(tc.id, tc.name, {"error": "invalid_argument", "detail": tc.args_error,
                                                "expected_schema": offered.parameters}, raw=False)
                            activity["not_dispatched"] = True
                        elif relay is None or ctx is None:
                            result = ToolResult(tc.id, tc.name, {"error": "no_tools_available"}, raw=False)
                            activity["not_dispatched"] = True
                        else:
                            try:
                                validate_llm_tool_arguments(offered, tc.args)
                            except (ValueError, jsonschema.ValidationError) as exc:
                                detail = f"{exc.json_path}: {exc.message}" if isinstance(exc, jsonschema.ValidationError) else str(exc)
                                result = ToolResult(tc.id, tc.name, {"error": "invalid_argument", "detail": detail,
                                    "expected_schema": offered.parameters,
                                    "instruction": "Correct the arguments to this exact tool schema, or return the requested final JSON."}, raw=False)
                                activity["not_dispatched"] = True
                            else:
                                try:
                                    result = ToolResult(tc.id, tc.name, await relay.call(tc.name, tc.args, ctx), raw=True)
                                except ToolLimitReached as exc:
                                    result = ToolResult(tc.id, tc.name, str(exc), raw=False)
                                    capped = True
                                    unavailable.add(tc.name)
                                    activity["not_dispatched"] = True
                        activity["result"] = result.content
                        results.append(result)
                session.add_tool_results(results)
                overrun = overrun + 1 if capped else 0
                if overrun > self.cap_overrun_turns:  # LLM-04 (revision 30): Ignoring the cap and issuing tools only is an LLM judgment failure.
                    raise LLMFailure("cap_overrun", stage_kind, f"kept calling tools for {overrun} turns after the tool-call cap", overrun)
                continue
            try:
                candidates = ([partial_output + (resp.text or ""), resp.text] if partial_output else [resp.text])
                for candidate_index, candidate_text in enumerate(candidates):
                    try:
                        obj = parse_json_output(candidate_text)
                        jsonschema.validate(obj, schema)
                        if normalize_output is not None:
                            obj = normalize_output(obj)
                        if validate_output is not None:
                            errors = validate_output(obj)
                            if errors:
                                raise ValueError("; ".join(errors))
                        return obj
                    except (ValueError, jsonschema.ValidationError):
                        if candidate_index == len(candidates) - 1:
                            raise
            except (ValueError, jsonschema.ValidationError) as exc:
                reason = f"{type(exc).__name__}: {getattr(exc, 'message', None) or exc}"
                if isinstance(exc, jsonschema.ValidationError):
                    reason = f"{type(exc).__name__} at {exc.json_path}: {exc.message}"
                if output_limited:
                    chunk = resp.text or ""
                    # A model can restart the JSON prefix instead of supplying its suffix.
                    # Treat a repeated substantial prefix as no progress; never append it twice.
                    restarted = bool(partial_output and len(chunk) >= 64 and partial_output.startswith(chunk))
                    if not chunk or restarted or chunk == last_incomplete:
                        if empty_continuations:
                            raise LLMFailure("output_limit", stage_kind,
                                             "the provider produced no new text while continuing the response", empty_continuations + 1) from exc
                        empty_continuations += 1
                        partial_output = ""
                        last_incomplete = None
                        if stage_kind is StageKind.BOOTSTRAP:
                            rotate_context(retain_evidence=True)
                        session.add_user("The previous response reached the output limit without a complete JSON value. Return the complete stage JSON concisely.")
                        continue
                    empty_continuations = 0
                    partial_output += chunk
                    last_incomplete = chunk
                    if stage_kind is StageKind.BOOTSTRAP:
                        rotate_context(retain_evidence=True)
                        session.add_assistant(partial_output, [])
                    session.add_user("Continue the previous JSON immediately after its last character. Output only the missing suffix; do not restart or add commentary.")
                    continue
                if not (resp.text or "").strip():  # Revision 31: Preserve the stop reason for empty responses.
                    reason += f" (stop_reason={resp.stop_reason})"
                if parse_retries >= 1:
                    raise LLMFailure("parse_error", stage_kind, reason, parse_retries + 1) from exc
                parse_retries += 1
                # Bootstrap can be rebuilt from its card and source evidence. Other stages
                # retain their session history, including earlier planning and feedback.
                partial_output = ""
                last_incomplete = None
                empty_continuations = 0
                if stage_kind is StageKind.BOOTSTRAP:
                    rotate_context(retain_evidence=True)
                # The original schema remains in the session or is reissued by rotation.
                # Do not append a second full copy after a validation error.
                correction = REREQUEST_MESSAGE.format(error=reason)
                session.add_user(correction)
