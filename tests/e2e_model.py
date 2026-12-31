import json
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

CHUNK_CHARS = 24
USAGE = {"prompt_tokens": 10_000, "completion_tokens": 50, "total_tokens": 10_050}


@dataclass
class Turn:
    text: str = ""
    reasoning: str = ""
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    status: int = 200
    error: str = ""
    chunk_delay: float = 0.0
    encrypted: str = ""


def say(text: str, chunk_delay: float = 0.0) -> Turn:
    return Turn(text=text, chunk_delay=chunk_delay)


def think(reasoning: str, text: str) -> Turn:
    return Turn(text=text, reasoning=reasoning)


def call(name: str, **arguments: Any) -> Turn:
    return Turn(calls=[(name, arguments)])


def calls(*pairs: tuple[str, dict[str, Any]]) -> Turn:
    return Turn(calls=list(pairs))


def fail(status: int, message: str) -> Turn:
    return Turn(status=status, error=message)


class ScriptedModel:
    def __init__(self) -> None:
        self.turns: deque[Turn] = deque()
        self.requests: list[dict[str, Any]] = []
        self.paths: list[str] = []
        self.unexpected: list[str] = []
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _handler_for(self))
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}/v1"

    def start(self) -> "ScriptedModel":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def script(self, *turns: Turn) -> None:
        self.turns.extend(turns)

    def take(self, body: dict[str, Any], path: str = "") -> Turn | None:
        self.requests.append(body)
        self.paths.append(path)
        if not self.turns:
            self.unexpected.append(json.dumps(body.get("messages", [])[-1:], ensure_ascii=False)[:500])
            return None
        return self.turns.popleft()

    def tool_names(self, request_index: int = -1) -> list[str]:
        tools = self.requests[request_index].get("tools") or []
        return [tool.get("name") or tool.get("function", {}).get("name", "") for tool in tools]

    def sent_text(self, request_index: int = -1) -> str:
        body = self.requests[request_index]
        return json.dumps(body.get("messages") or body.get("input") or [], ensure_ascii=False)


def _handler_for(model: ScriptedModel) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                body = {}
            turn = model.take(body, self.path)
            if turn is None:
                self._json(500, {"error": {"message": "No scripted turn left for this request."}})
            elif turn.status != 200:
                self._json(turn.status, {"error": {"message": turn.error, "type": "scripted"}})
            elif body.get("stream"):
                self._stream(turn)
            else:
                self._json(200, _completion(turn))

        def _json(self, status: int, payload: dict[str, Any]) -> None:
            content = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def _stream(self, turn: Turn) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                events = _response_events if self.path.endswith("/responses") else _stream_events
                for chunk in events(turn):
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    if turn.chunk_delay:
                        time.sleep(turn.chunk_delay)
            except (BrokenPipeError, ConnectionResetError):
                return
            self.close_connection = True

        def log_message(self, format: str, *args: Any) -> None:
            return

    return Handler


def _event(payload: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()


def _stream_events(turn: Turn) -> list[bytes]:
    events = []
    for start in range(0, len(turn.reasoning), CHUNK_CHARS):
        delta = {"reasoning_content": turn.reasoning[start : start + CHUNK_CHARS]}
        events.append(_event({"choices": [{"index": 0, "delta": delta}]}))
    for start in range(0, len(turn.text), CHUNK_CHARS):
        events.append(_event({"choices": [{"index": 0, "delta": {"content": turn.text[start : start + CHUNK_CHARS]}}]}))
    for index, (name, arguments) in enumerate(turn.calls):
        delta = {
            "tool_calls": [
                {
                    "index": index,
                    "id": f"call_{index}_{name}",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
                }
            ]
        }
        events.append(_event({"choices": [{"index": 0, "delta": delta}]}))
    finish = "tool_calls" if turn.calls else "stop"
    events.append(_event({"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]}))
    events.append(_event({"choices": [], "usage": USAGE}))
    events.append(b"data: [DONE]\n\n")
    return events


def _response_events(turn: Turn) -> list[bytes]:
    output: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    if turn.reasoning:
        summary = [{"type": "summary_text", "text": turn.reasoning}]
        output.append({"type": "reasoning", "id": "rs_1", "summary": summary, "encrypted_content": turn.encrypted})
        events.append({"type": "response.reasoning_summary_text.delta", "summary_index": 0, "delta": turn.reasoning})
    if turn.text:
        part = {"type": "output_text", "text": turn.text, "annotations": []}
        output.append({"type": "message", "id": "msg_1", "role": "assistant", "content": [part]})
        for start in range(0, len(turn.text), CHUNK_CHARS):
            events.append({"type": "response.output_text.delta", "delta": turn.text[start : start + CHUNK_CHARS]})
    for index, (name, arguments) in enumerate(turn.calls):
        item = {"type": "function_call", "id": f"fc_{index}", "call_id": f"call_{index}_{name}", "name": name}
        output.append({**item, "arguments": json.dumps(arguments, ensure_ascii=False)})
        events.append({"type": "response.output_item.added", "output_index": len(output) - 1, "item": item})
    usage = {"input_tokens": USAGE["prompt_tokens"], "output_tokens": USAGE["completion_tokens"]}
    closing = {"status": "completed", "error": None, "output": output, "usage": usage}
    return [_event(event) for event in [*events, {"type": "response.completed", "response": closing}]]


def _completion(turn: Turn) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": turn.text or None}
    if turn.reasoning:
        message["reasoning_content"] = turn.reasoning
    if turn.calls:
        message["tool_calls"] = [
            {
                "id": f"call_{index}_{name}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
            }
            for index, (name, arguments) in enumerate(turn.calls)
        ]
    finish = "tool_calls" if turn.calls else "stop"
    return {"choices": [{"index": 0, "message": message, "finish_reason": finish}], "usage": USAGE}
