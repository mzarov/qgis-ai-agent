import json
from collections.abc import Callable
from typing import Any

from ai_agent.core.llm.anthropic import TEXT_BLOCK, THINKING_BLOCK, TOOL_USE, as_object
from ai_agent.core.llm.exchange import Exchange

MESSAGE_START = "message_start"
MESSAGE_DELTA = "message_delta"
MESSAGE_STOP = "message_stop"
ERROR_EVENT = "error"
BLOCK_START = "content_block_start"
BLOCK_DELTA = "content_block_delta"
BLOCK_STOP = "content_block_stop"
TEXT_DELTA = "text_delta"
THINKING_DELTA = "thinking_delta"
SIGNATURE_DELTA = "signature_delta"
INPUT_JSON_DELTA = "input_json_delta"
SIGNATURE = "signature"
PARTIAL_JSON = "partial_json"


class StreamedMessage:
    def __init__(
        self,
        on_text: Callable[[str], None] | None = None,
        on_thinking: Callable[[str], None] | None = None,
    ):
        self._on_text = on_text
        self._on_thinking = on_thinking
        self._blocks: dict[int, dict[str, Any]] = {}
        self._json: dict[int, list[str]] = {}
        self._stop_reason = ""
        self._usage: dict[str, Any] = {}
        self.stopped = False
        self.error: dict[str, Any] | None = None

    @property
    def finished(self) -> bool:
        return self.stopped

    def take(self, event: str) -> None:
        try:
            parsed = json.loads(event)
        except ValueError:
            return
        if not isinstance(parsed, dict):
            return
        kind = parsed.get("type")
        if kind == ERROR_EVENT:
            error = parsed.get("error")
            self.error = error if isinstance(error, dict) else {"message": str(error or "")}
        elif kind == MESSAGE_STOP:
            self.stopped = True
        elif kind == MESSAGE_START:
            self._merge_usage((parsed.get("message") or {}).get("usage"))
        elif kind == BLOCK_START:
            self._start_block(parsed)
        elif kind == BLOCK_DELTA:
            self._take_delta(parsed)
        elif kind == BLOCK_STOP:
            self._close_block(parsed)
        elif kind == MESSAGE_DELTA:
            self._stop_reason = str((parsed.get("delta") or {}).get("stop_reason") or self._stop_reason)
            self._merge_usage(parsed.get("usage"))

    def _merge_usage(self, usage: Any) -> None:
        if isinstance(usage, dict):
            self._usage.update(usage)

    def _start_block(self, parsed: dict[str, Any]) -> None:
        index = int(parsed.get("index") or 0)
        block = dict(parsed.get("content_block") or {})
        if block.get("type") == TOOL_USE:
            if not isinstance(block.get("input"), dict):
                block["input"] = {}
            self._json[index] = []
        self._blocks[index] = block

    def _take_delta(self, parsed: dict[str, Any]) -> None:
        index = int(parsed.get("index") or 0)
        delta = parsed.get("delta") or {}
        block = self._blocks.get(index)
        if block is None:
            return
        kind = delta.get("type")
        if kind == TEXT_DELTA:
            self._grow(block, TEXT_BLOCK, delta.get("text"))
            if self._on_text is not None and not self._json:
                self._on_text(str(delta.get("text") or ""))
        elif kind == THINKING_DELTA:
            self._grow(block, THINKING_BLOCK, delta.get(THINKING_BLOCK))
            if self._on_thinking is not None:
                self._on_thinking(str(delta.get(THINKING_BLOCK) or ""))
        elif kind == SIGNATURE_DELTA:
            self._grow(block, SIGNATURE, delta.get(SIGNATURE))
        elif kind == INPUT_JSON_DELTA:
            self._json.setdefault(index, []).append(str(delta.get(PARTIAL_JSON) or ""))

    @staticmethod
    def _grow(block: dict[str, Any], key: str, addition: Any) -> None:
        if addition:
            block[key] = str(block.get(key) or "") + str(addition)

    def _close_block(self, parsed: dict[str, Any]) -> None:
        index = int(parsed.get("index") or 0)
        block = self._blocks.get(index)
        if block is None or block.get("type") != TOOL_USE:
            return
        # Some providers send the whole input with the block's start and no deltas after it.
        streamed = "".join(self._json.get(index) or [])
        if streamed.strip():
            block["input"] = as_object(streamed)

    def response(self) -> dict[str, Any]:
        return {
            "content": [block for _, block in sorted(self._blocks.items())],
            "stop_reason": self._stop_reason,
            "usage": self._usage,
        }


class AnthropicExchange(Exchange):
    completion = StreamedMessage
    answer_key = "content"
