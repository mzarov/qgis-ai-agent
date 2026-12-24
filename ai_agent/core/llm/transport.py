from collections.abc import Callable
from typing import Any

from ai_agent.core.llm import anthropic, responses
from ai_agent.core.llm.anthropic_stream import AnthropicExchange
from ai_agent.core.llm.client import (
    ApiResponseError,
    blocking_timeout,
    build_request,
    idle_timeout,
    post_chat_completion,
    resolve_endpoint,
)
from ai_agent.core.llm.dialects import ANTHROPIC, ANTHROPIC_HOSTS, RESPONSES_PATH, host_of, resolve
from ai_agent.core.llm.images import IMAGE_REJECTED_STATUS_CODES, has_images, without_images
from ai_agent.core.llm.live import fold_live
from ai_agent.core.llm.parser import parse_tool_arguments
from ai_agent.core.llm.reasoning import calls_tools_unreasoned, is_deepseek, request_options, wire_messages
from ai_agent.core.llm.refusals import (
    lacks_responses,
    may_reject_images,
    streaming_unsupported,
    thinking_bound,
    thinking_unsupported,
    tools_need_responses,
    tools_unsupported,
)
from ai_agent.core.llm.retry import ChunkGuard, RetryNotice, with_retries
from ai_agent.core.llm.stream import StreamedCompletion
from ai_agent.core.llm.stream_runner import STREAM_EVENTS_KEY, post_stream
from ai_agent.core.llm.turns import (
    PROTOCOL_NATIVE,
    ModelTurn,
    ToolCall,
    parse_json_turn,
    parse_native_turn,
    parse_usage,
)
from ai_agent.core.settings import (
    get_dialect,
    get_model,
    get_needs_responses,
    get_reasoning_enabled,
    get_supports_streaming,
    get_supports_thinking,
    get_supports_tools,
    get_thinking_budget,
    get_verify_ssl,
    set_needs_responses,
    set_supports_images,
    set_supports_streaming,
    set_supports_thinking,
    set_supports_tools,
)

# Models whose chat template opens the reasoning in the prompt: their drafts wait for the bare close tag.
_OPENED_IN_PROMPT: set[tuple[str, str, str]] = set()
# Models that refused earlier thinking after the tools or the state message changed: they get none of it back.
_REFUSED_BLOCKS: set[tuple[str, str, str]] = set()


def call_model(
    messages: list[dict[str, Any]],
    tool_schemas: list[dict[str, Any]],
    overrides: dict[str, Any] | None = None,
    timeout: int | None = None,
    on_chunk: Callable[[str], None] | None = None,
    on_thinking: Callable[[str], None] | None = None,
    on_retry: Callable[[RetryNotice], None] | None = None,
) -> ModelTurn:
    overrides = dict(overrides or {})
    url = resolve_endpoint(overrides.get("url_override"))
    timeout = idle_timeout(url) if timeout is None else timeout
    if overrides.get("verify_override") is None:
        overrides["verify_override"] = get_verify_ssl(url)
    guard = ChunkGuard(on_chunk)
    chunks = guard if on_chunk is not None else None
    thoughts = guard.wrap(on_thinking)
    feedback = overrides.get("feedback_override")

    def attempt(payload: list[dict[str, Any]]) -> ModelTurn:
        return with_retries(
            lambda: _dispatch(payload, tool_schemas, overrides, timeout, url, chunks, thoughts),
            feedback,
            lambda: guard.delivered,
            on_retry=on_retry,
        )

    try:
        return attempt(messages)
    except ApiResponseError as err:
        if not (has_images(messages) and may_reject_images(err, IMAGE_REJECTED_STATUS_CODES)):
            raise
        turn = attempt(without_images(messages))
        cache_url, cache_model, cache_dialect = _capability_scope(url, overrides)
        set_supports_images(cache_url, False, cache_model, cache_dialect)
        return turn


def _dispatch(
    messages: list[dict[str, Any]],
    tool_schemas: list[dict[str, Any]],
    overrides: dict[str, Any],
    timeout: int,
    url: str,
    on_chunk: Callable[[str], None] | None = None,
    on_thinking: Callable[[str], None] | None = None,
) -> ModelTurn:
    cache_url, cache_model, cache_dialect = _capability_scope(url, overrides)
    if cache_dialect == ANTHROPIC:
        return _call_anthropic(messages, tool_schemas, overrides, timeout, url, on_chunk, on_thinking)
    messages = fold_live(messages)
    reasoning = get_reasoning_enabled() and get_supports_thinking(cache_url, cache_model, cache_dialect) is not False
    try:
        return _call_openai(messages, tool_schemas, overrides, timeout, url, on_chunk, on_thinking, reasoning)
    except ApiResponseError as err:
        if not _refuses_reasoning(err, _sends_reasoning(url, overrides, reasoning)):
            raise
        set_supports_thinking(cache_url, False, cache_model, cache_dialect)
        return _call_openai(messages, tool_schemas, overrides, timeout, url, on_chunk, on_thinking, False)


def _call_openai(
    messages: list[dict[str, Any]],
    tool_schemas: list[dict[str, Any]],
    overrides: dict[str, Any],
    timeout: int,
    url: str,
    on_chunk: Callable[[str], None] | None,
    on_thinking: Callable[[str], None] | None,
    reasoning: bool,
) -> ModelTurn:
    cache_url, cache_model, cache_dialect = _capability_scope(url, overrides)
    wired = wire_messages(messages, url, reasoning)
    needs_responses = get_needs_responses(cache_url, cache_model, cache_dialect)
    supports_tools = get_supports_tools(cache_url, cache_model, cache_dialect)

    def over_responses() -> ModelTurn:
        return _call_responses(messages, tool_schemas, overrides, timeout, url, on_chunk, on_thinking, reasoning)

    if supports_tools is not False and tool_schemas:
        if needs_responses:
            return over_responses()
        try:
            return _call_with_tools(
                wired, tool_schemas, overrides, timeout, url, on_chunk, on_thinking, reasoning, supports_tools
            )
        except ApiResponseError as err:
            if needs_responses is None and tools_need_responses(err):
                turn = _first_over_responses(over_responses, (cache_url, cache_model, cache_dialect), reasoning)
                if turn is not None:
                    return turn
            if not tools_unsupported(err) or _refuses_reasoning(err, _sends_reasoning(url, overrides, reasoning)):
                raise
            set_supports_tools(cache_url, False, cache_model, cache_dialect)

    # Tools listed in the prompt make the reply a JSON object: parsed as the protocol, never shown as a draft.
    parse = parse_json_turn if tool_schemas else parse_native_turn
    streamed = _try_streaming(
        wired, [], overrides, timeout, url, on_chunk, on_thinking, reasoning, parse, live=not tool_schemas
    )
    if streamed is not None:
        return streamed
    return parse(
        post_chat_completion(
            wired,
            extra_body=_openai_options(url, reasoning=reasoning, model=_reasoning_model(url, overrides)),
            timeout=blocking_timeout(timeout),
            **overrides,
        )
    )


def _first_over_responses(
    call: Callable[[], ModelTurn], scope: tuple[str, str, str], reasoning: bool
) -> ModelTurn | None:
    url, model, dialect = scope
    try:
        turn = call()
    except ApiResponseError as err:
        if _refuses_reasoning(err, reasoning) or not lacks_responses(err):
            raise
        set_needs_responses(url, False, model, dialect)
        return None
    set_needs_responses(url, True, model, dialect)
    return turn


def _call_responses(
    messages: list[dict[str, Any]],
    tool_schemas: list[dict[str, Any]],
    overrides: dict[str, Any],
    timeout: int,
    url: str,
    on_chunk: Callable[[str], None] | None,
    on_thinking: Callable[[str], None] | None,
    reasoning: bool,
) -> ModelTurn:
    endpoint, headers, model = build_request(
        overrides.get("url_override"),
        overrides.get("key_override"),
        overrides.get("auth_type_override"),
        overrides.get("model_override"),
        overrides.get("dialect_override"),
        overrides.get("extra_headers_override"),
        RESPONSES_PATH,
    )
    exchange = responses.ResponsesExchange(endpoint, headers, timeout, url, overrides, on_chunk, on_thinking)
    return responses.parse_turn(exchange.send(responses.build_body(messages, tool_schemas, model, reasoning)))


def _call_with_tools(
    messages: list[dict[str, Any]],
    tool_schemas: list[dict[str, Any]],
    overrides: dict[str, Any],
    timeout: int,
    url: str,
    on_chunk: Callable[[str], None] | None,
    on_thinking: Callable[[str], None] | None,
    reasoning: bool,
    supports_tools: bool | None,
) -> ModelTurn:
    streamed = _try_streaming(messages, tool_schemas, overrides, timeout, url, on_chunk, on_thinking, reasoning)
    if streamed is not None:
        return streamed
    data = post_chat_completion(
        messages,
        extra_body=_openai_options(url, tool_schemas, reasoning, _reasoning_model(url, overrides)),
        timeout=blocking_timeout(timeout),
        **overrides,
    )
    if supports_tools is None:
        cache_url, cache_model, cache_dialect = _capability_scope(url, overrides)
        set_supports_tools(cache_url, True, cache_model, cache_dialect)
    return parse_native_turn(data)


def _sends_reasoning(url: str, overrides: dict[str, Any], reasoning: bool) -> bool:
    return reasoning or calls_tools_unreasoned(_reasoning_model(url, overrides))


def _refuses_reasoning(err: ApiResponseError, sent: bool) -> bool:
    return sent and thinking_unsupported(err)


def _call_anthropic(
    messages: list[dict[str, Any]],
    tool_schemas: list[dict[str, Any]],
    overrides: dict[str, Any],
    timeout: int,
    url: str,
    on_chunk: Callable[[str], None] | None = None,
    on_thinking: Callable[[str], None] | None = None,
) -> ModelTurn:
    scope = _capability_scope(url, overrides)
    cache_url, cache_model, cache_dialect = scope
    endpoint, headers, model = build_request(
        overrides.get("url_override"),
        overrides.get("key_override"),
        overrides.get("auth_type_override"),
        overrides.get("model_override"),
        overrides.get("dialect_override"),
        overrides.get("extra_headers_override"),
    )
    bind = anthropic.binds_thinking(model) and host_of(url) in ANTHROPIC_HOSTS
    if bind:
        headers = _with_beta(headers, anthropic.BINDING_BETA)
    exchange = AnthropicExchange(endpoint, headers, timeout, url, overrides, on_chunk, on_thinking)
    budget = get_thinking_budget()
    max_tokens: int | None = None
    send_thinking = get_supports_thinking(cache_url, cache_model, cache_dialect) is not False
    # Only Anthropic's own host is known to take `drop_block`; elsewhere a bound block fails the request.
    replay_blocks = scope not in _REFUSED_BLOCKS and (bind or not anthropic.binds_thinking(model))
    while True:
        body = anthropic.build_body(
            messages,
            tool_schemas,
            model,
            max_tokens=max_tokens,
            thinking_budget=budget,
            cache_prefix_chars=int(overrides.get(anthropic.CACHE_PREFIX_KEY) or 0),
            bind_thinking=bind,
            send_thinking=send_thinking,
            replay_blocks=replay_blocks,
        )
        # Each recovery below clears the condition that chose it, so none runs twice.
        try:
            data = exchange.send(body)
            break
        except ApiResponseError as err:
            if max_tokens is None and _asks_for_fewer_tokens(err):
                # Without thinking: a budget would lift max_tokens straight back over the model's limit.
                budget, max_tokens = 0, anthropic.FALLBACK_MAX_TOKENS
            elif "thinking" in body and thinking_unsupported(err):
                send_thinking = False
                set_supports_thinking(cache_url, False, cache_model, cache_dialect)
            elif replay_blocks and thinking_bound(err):
                replay_blocks = False
                _REFUSED_BLOCKS.add(scope)
            else:
                raise
    text, calls, stop_reason = anthropic.parse_response(data)
    thinking, thinking_blocks = anthropic.parse_thinking(data)
    incoming, outgoing = parse_usage(data)
    return ModelTurn(
        text=text,
        thinking=thinking,
        thinking_blocks=thinking_blocks,
        tool_calls=[
            ToolCall(
                id=call["id"] or f"call_{index}",
                name=call["name"],
                arguments=parse_tool_arguments(call["input"]),
            )
            for index, call in enumerate(calls)
            if call["name"]
        ],
        finish_reason=stop_reason,
        protocol=PROTOCOL_NATIVE,
        input_tokens=incoming,
        output_tokens=outgoing,
    )


def _try_streaming(
    messages: list[dict[str, Any]],
    tool_schemas: list[dict[str, Any]],
    overrides: dict[str, Any],
    timeout: int,
    url: str,
    on_chunk: Callable[[str], None] | None,
    on_thinking: Callable[[str], None] | None = None,
    reasoning: bool = False,
    parse: Callable[[dict[str, Any]], ModelTurn] = parse_native_turn,
    live: bool = True,
) -> ModelTurn | None:
    scope = _capability_scope(url, overrides)
    cache_url, cache_model, cache_dialect = scope
    if on_chunk is None or get_supports_streaming(cache_url, cache_model, cache_dialect) is False:
        return None
    endpoint, headers, model = build_request(
        overrides.get("url_override"),
        overrides.get("key_override"),
        overrides.get("auth_type_override"),
        overrides.get("model_override"),
        overrides.get("dialect_override"),
        overrides.get("extra_headers_override"),
    )
    body = {
        "model": model,
        "messages": messages,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    body.update(_openai_options(url, tool_schemas, reasoning, _reasoning_model(url, overrides)))
    completion = StreamedCompletion(on_chunk if live else None, on_thinking, held=scope in _OPENED_IN_PROMPT)
    try:
        stream_options = {}
        if overrides.get("feedback_override") is not None:
            stream_options["feedback"] = overrides["feedback_override"]
        data = post_stream(
            endpoint,
            headers,
            body,
            completion,
            timeout,
            overrides.get("verify_override"),
            **stream_options,
        )
    except ApiResponseError as err:
        if streaming_unsupported(err) and not _refuses_reasoning(err, _sends_reasoning(url, overrides, reasoning)):
            set_supports_streaming(cache_url, False, cache_model, cache_dialect)
            return None
        raise
    turn = parse(data)
    if completion.closed_without_opening:
        _OPENED_IN_PROMPT.add(scope)
    elif turn.text:
        _OPENED_IN_PROMPT.discard(scope)
    if data.get(STREAM_EVENTS_KEY) == 0:
        set_supports_streaming(cache_url, False, cache_model, cache_dialect)
        if not turn.text and not turn.tool_calls:
            return None
        return turn
    if get_supports_streaming(cache_url, cache_model, cache_dialect) is None:
        set_supports_streaming(cache_url, True, cache_model, cache_dialect)
        if tool_schemas:
            set_supports_tools(cache_url, True, cache_model, cache_dialect)
    return turn


def _with_beta(headers: dict[str, str], beta: str) -> dict[str, str]:
    merged = dict(headers)
    existing = [item.strip() for item in merged.get("anthropic-beta", "").split(",") if item.strip()]
    if beta not in existing:
        existing.append(beta)
    merged["anthropic-beta"] = ",".join(existing)
    return merged


def _asks_for_fewer_tokens(err: ApiResponseError) -> bool:
    body = (err.body or "").lower()
    return err.status_code == 400 and "max_tokens" in body and "thinking" not in body


def _capability_scope(url: str, overrides: dict[str, Any]) -> tuple[str, str, str]:
    chosen = overrides.get("dialect_override")
    dialect = resolve(url, chosen if chosen is not None else get_dialect())
    overridden_model = overrides.get("model_override")
    model = (overridden_model if overridden_model is not None else get_model()) or ""
    return url, model, dialect


def _reasoning_model(url: str, overrides: dict[str, Any]) -> str:
    # A reasoning parameter the endpoint refused is not sent again, not even the one a model needs to call tools.
    cache_url, model, dialect = _capability_scope(url, overrides)
    return model if get_supports_thinking(cache_url, model, dialect) is not False else ""


def _openai_options(
    url: str,
    tool_schemas: list[dict[str, Any]] | None = None,
    reasoning: bool = False,
    model: str = "",
) -> dict[str, Any]:
    body: dict[str, Any] = {}
    if tool_schemas:
        body["tools"] = tool_schemas
    if tool_schemas and not is_deepseek(url):
        body["tool_choice"] = "auto"
    body.update(request_options(url, reasoning, model, bool(tool_schemas)))
    return body
