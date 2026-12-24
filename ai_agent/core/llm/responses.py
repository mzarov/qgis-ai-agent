import json
from collections.abc import Callable
from typing import Any

from ai_agent.core.llm.exchange import Exchange
from ai_agent.core.llm.images import IMAGE_URL_BLOCK
from ai_agent.core.llm.parser import parse_tool_arguments
from ai_agent.core.llm.reasoning import REASONING_EFFORT, RESPONSE_ITEMS_KEY
from ai_agent.core.llm.turns import ModelTurn, ToolCall, parse_usage

MESSAGE = "message"
REASONING = "reasoning"
FUNCTION_CALL = "function_call"
FUNCTION_RESULT = "function_call_output"
ENCRYPTED = "encrypted_content"
PART_SEPARATOR = "\n\n"
OUT_OF_TOKENS = "max_output_tokens"
LENGTH = "length"
ITEM_ADDED = "response.output_item.added"
ITEM_DONE = "response.output_item.done"
TEXT_DELTAS = ("response.output_text.delta", "response.refusal.delta")
THINKING_DELTAS = ("response.reasoning_summary_text.delta", "response.reasoning_text.delta")
SUMMARY_PART_ADDED = "response.reasoning_summary_part.added"
FINAL_EVENTS = ("response.completed", "response.incomplete")
FAILED_EVENT = "response.failed"
ERROR_EVENT = "error"


def build_body(
    messages: list[dict[str, Any]], tool_schemas: list[dict[str, Any]], model: str, reasoning: bool
) -> dict[str, Any]:
    # The API keeps every answer unless told not to; unkept reasoning comes back encrypted, to be sent again.
    body: dict[str, Any] = {"model": model, "store": False, "include": [f"{REASONING}.{ENCRYPTED}"]}
    system = [str(message.get("content") or "") for message in messages if message.get("role") == "system"]
    if any(system):
        body["instructions"] = PART_SEPARATOR.join(part for part in system if part)
    body["input"] = [item for message in messages for item in _input_items(message)]
    body["tools"] = [_tool(schema) for schema in tool_schemas]
    body["tool_choice"] = "auto"
    if reasoning:
        body[REASONING] = {"effort": REASONING_EFFORT, "summary": "auto"}
    return body


def _tool(schema: dict[str, Any]) -> dict[str, Any]:
    function = schema.get("function") or schema
    # Strict is the default here and would make every optional parameter required.
    return {
        "type": "function",
        "name": function.get("name", ""),
        "description": function.get("description", ""),
        "parameters": function.get("parameters") or {"type": "object", "properties": {}},
        "strict": False,
    }


def _input_items(message: dict[str, Any]) -> list[dict[str, Any]]:
    role = message.get("role")
    if role == "system":
        return []
    if role == "assistant":
        return _assistant_items(message)
    content = message.get("content")
    if role == "tool":
        call_id = message.get("tool_call_id") or ""
        return [{"type": FUNCTION_RESULT, "call_id": call_id, "output": str(content or "")}]
    if isinstance(content, list):
        parts = [part for part in (_input_part(block) for block in content) if part]
        return [{"role": "user", "content": parts}] if parts else []
    return [{"role": "user", "content": str(content)}] if content else []


def _input_part(block: Any) -> dict[str, Any] | None:
    if not isinstance(block, dict):
        return None
    if block.get("type") == IMAGE_URL_BLOCK:
        return {"type": "input_image", "image_url": str((block.get(IMAGE_URL_BLOCK) or {}).get("url") or "")}
    text = str(block.get("text") or "")
    return {"type": "input_text", "text": text} if text else None


def _assistant_items(message: dict[str, Any]) -> list[dict[str, Any]]:
    calls = message.get("tool_calls") or []
    kept = message.get(RESPONSE_ITEMS_KEY) or []
    # Reasoning is only valid beside the very items it came with.
    if kept and _call_ids(kept) == [call.get("id") for call in calls]:
        return list(kept)
    text = message.get("content")
    items: list[dict[str, Any]] = [{"role": "assistant", "content": str(text)}] if text else []
    for call in calls:
        function = call.get("function") or {}
        items.append(
            {
                "type": FUNCTION_CALL,
                "call_id": call.get("id") or "",
                "name": function.get("name") or "",
                "arguments": function.get("arguments") or "{}",
            }
        )
    return items


def _call_ids(items: list[dict[str, Any]]) -> list[Any]:
    return [item.get("call_id") for item in items if item.get("type") == FUNCTION_CALL]


def parse_turn(data: dict[str, Any]) -> ModelTurn:
    if not isinstance(data.get("output"), list):
        raise ValueError("The API returned an empty answer.")
    output = [item for item in data["output"] if isinstance(item, dict)]
    reasoning = [item for item in output if item.get("type") == REASONING]
    calls = [item for item in output if item.get("type") == FUNCTION_CALL and item.get("name")]
    incoming, outgoing = parse_usage(data)
    replayable = bool(reasoning) and all(item.get(ENCRYPTED) for item in reasoning)
    return ModelTurn(
        text=_joined(item for item in output if item.get("type") == MESSAGE),
        thinking=_joined(reasoning),
        response_items=output if replayable else [],
        tool_calls=[
            ToolCall(
                id=str(item.get("call_id") or f"call_{index}"),
                name=str(item["name"]).strip(),
                arguments=parse_tool_arguments(item.get("arguments")),
            )
            for index, item in enumerate(calls)
        ],
        finish_reason=_finish_reason(data, bool(calls)),
        input_tokens=incoming,
        output_tokens=outgoing,
    )


def _joined(items: Any) -> str:
    texts = [
        str(part.get("text") or part.get("refusal") or "")
        for item in items
        for part in [*(item.get("summary") or []), *(item.get("content") or [])]
        if isinstance(part, dict)
    ]
    return PART_SEPARATOR.join(text for text in texts if text).strip()


def _finish_reason(data: dict[str, Any], called: bool) -> str:
    if data.get("status") == "incomplete":
        reason = str((data.get("incomplete_details") or {}).get("reason") or OUT_OF_TOKENS)
        return LENGTH if reason == OUT_OF_TOKENS else reason
    return "tool_calls" if called else "stop"


class StreamedResponse:
    def __init__(
        self,
        on_text: Callable[[str], None] | None = None,
        on_thinking: Callable[[str], None] | None = None,
    ):
        self._on_text = on_text
        self._on_thinking = on_thinking
        self._items: dict[int, dict[str, Any]] = {}
        self._final: dict[str, Any] = {}
        self._called = False
        self.finished = False
        self.error: dict[str, Any] | None = None

    def take(self, event: str) -> None:
        try:
            parsed = json.loads(event)
        except ValueError:
            return
        if not isinstance(parsed, dict):
            return
        kind = parsed.get("type")
        if kind in TEXT_DELTAS:
            if self._on_text is not None and not self._called:
                self._on_text(str(parsed.get("delta") or ""))
        elif kind in THINKING_DELTAS:
            self._think(str(parsed.get("delta") or ""))
        elif kind == SUMMARY_PART_ADDED and parsed.get("summary_index"):
            self._think(PART_SEPARATOR)
        elif kind == ITEM_ADDED:
            self._called = self._called or (parsed.get("item") or {}).get("type") == FUNCTION_CALL
        elif kind == ITEM_DONE:
            self._items[int(parsed.get("output_index") or 0)] = parsed.get("item") or {}
        elif kind in FINAL_EVENTS:
            self._final = parsed.get("response") or {}
            self.finished = True
        elif kind in (FAILED_EVENT, ERROR_EVENT):
            error = (parsed.get("response") or parsed).get("error")
            stated = {key: parsed.get(key) for key in ("code", "message", "param")}
            self.error = error if isinstance(error, dict) else stated

    def _think(self, text: str) -> None:
        if self._on_thinking is not None and text:
            self._on_thinking(text)

    def response(self) -> dict[str, Any]:
        # Some gateways leave the output out of the closing event.
        output = self._final.get("output") or [item for _, item in sorted(self._items.items())]
        return {**self._final, "output": output}


class ResponsesExchange(Exchange):
    completion = StreamedResponse
    answer_key = "output"
