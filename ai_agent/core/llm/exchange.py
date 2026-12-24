from collections.abc import Callable
from typing import Any

from ai_agent.core.llm.client import ApiResponseError, blocking_timeout, post_json
from ai_agent.core.llm.dialects import resolve
from ai_agent.core.llm.refusals import streaming_unsupported, thinking_unsupported
from ai_agent.core.llm.stream_runner import STREAM_EVENTS_KEY, post_stream
from ai_agent.core.settings import (
    get_dialect,
    get_model,
    get_supports_streaming,
    set_supports_streaming,
)


class Exchange:
    completion: Any
    answer_key = ""

    def __init__(
        self,
        endpoint: str,
        headers: dict[str, str],
        timeout: int,
        url: str,
        overrides: dict[str, Any],
        on_chunk: Callable[[str], None] | None,
        on_thinking: Callable[[str], None] | None,
    ) -> None:
        self._endpoint = endpoint
        self._headers = headers
        self._timeout = timeout
        self._url = url
        self._verify = overrides.get("verify_override")
        overridden_model = overrides.get("model_override")
        self._model = (overridden_model if overridden_model is not None else get_model()) or ""
        chosen = overrides.get("dialect_override")
        self._dialect = resolve(url, chosen if chosen is not None else get_dialect())
        self._feedback = overrides.get("feedback_override")
        self._on_chunk = on_chunk
        self._on_thinking = on_thinking

    def send(self, body: dict[str, Any]) -> dict[str, Any]:
        streamed = self._streamed(body)
        if streamed is not None:
            return streamed
        return post_json(
            self._endpoint,
            self._headers,
            body,
            blocking_timeout(self._timeout),
            self._verify,
            self._feedback,
        )

    def _streamed(self, body: dict[str, Any]) -> dict[str, Any] | None:
        if self._on_chunk is None or get_supports_streaming(self._url, self._model, self._dialect) is False:
            return None
        message = self.completion(self._on_chunk, self._on_thinking)
        try:
            stream_options = {}
            if self._feedback is not None:
                stream_options["feedback"] = self._feedback
            data = post_stream(
                self._endpoint,
                self._headers,
                {**body, "stream": True},
                message,
                self._timeout,
                self._verify,
                **stream_options,
            )
        except ApiResponseError as err:
            if thinking_unsupported(err) or not streaming_unsupported(err):
                raise
            set_supports_streaming(self._url, False, self._model, self._dialect)
            return None
        if data.get(STREAM_EVENTS_KEY) == 0:
            set_supports_streaming(self._url, False, self._model, self._dialect)
            return data if data.get(self.answer_key) else None
        if get_supports_streaming(self._url, self._model, self._dialect) is None:
            set_supports_streaming(self._url, True, self._model, self._dialect)
        return data
