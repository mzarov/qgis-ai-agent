import json
import unittest
from unittest import mock

from ai_agent.core.agent.transcript import Transcript
from ai_agent.core.llm import anthropic, exchange, responses, transport
from ai_agent.core.llm.client import ApiResponseError, error_status, resolve_endpoint
from ai_agent.core.llm.live import live_message
from ai_agent.core.llm.refusals import tools_need_responses, tools_unsupported
from ai_agent.core.llm.turns import PROTOCOL_JSON, PROTOCOL_NATIVE, ModelTurn

URL = "https://api.openai.com/v1"
MODEL = "gpt-6.3-astra"
CONFLICT = (
    "On this model, function tools conflict with the {0} 'reasoning_effort' in Chat Completions. For reasoning "
    "across tool turns, check whether /v1/responses supports your model and settings."
)
OLDER_WORDING = (
    "Function tools with reasoning_effort are not supported for this model in /v1/chat/completions. "
    "Please use /v1/responses instead."
)
SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "list_layers",
            "description": "List layers",
            "parameters": {"type": "object", "properties": {"kind": {"type": "string"}}},
        },
    }
]
REASONING = {
    "type": "reasoning",
    "id": "rs_1",
    "summary": [{"type": "summary_text", "text": "Look first."}, {"type": "summary_text", "text": "Then act."}],
    "encrypted_content": "sealed",
}
MESSAGE = {
    "type": "message",
    "id": "msg_1",
    "role": "assistant",
    "content": [{"type": "output_text", "text": "Looking."}],
}
CALL = {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "list_layers", "arguments": '{"kind": "a"}'}
USAGE = {"input_tokens": 100, "input_tokens_details": {"cached_tokens": 40}, "output_tokens": 7}


def answer(*output, **fields):
    return {"status": "completed", "error": None, "output": list(output), "usage": USAGE, **fields}


def refusal(message, param="reasoning_effort", status=400):
    return ApiResponseError(status, json.dumps({"error": {"message": message, "param": param}}))


class BodyTest(unittest.TestCase):
    def _body(self, messages, reasoning=False):
        return responses.build_body(messages, SCHEMAS, MODEL, reasoning)

    def test_nothing_is_kept_on_the_server(self):
        body = self._body([{"role": "user", "content": "hi"}])
        self.assertIs(body["store"], False)
        self.assertEqual(body["include"], ["reasoning.encrypted_content"])
        self.assertNotIn("reasoning", body)

    def test_a_tool_is_flat_and_not_strict(self):
        tool = self._body([])["tools"][0]
        self.assertEqual(tool["name"], "list_layers")
        self.assertEqual(tool["parameters"], SCHEMAS[0]["function"]["parameters"])
        self.assertIs(tool["strict"], False)

    def test_the_switch_asks_for_effort_and_a_summary(self):
        self.assertEqual(self._body([], reasoning=True)["reasoning"], {"effort": "medium", "summary": "auto"})

    def test_messages_become_items(self):
        image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}
        body = self._body(
            [
                {"role": "system", "content": "Rules"},
                {"role": "user", "content": [{"type": "text", "text": "see"}, image]},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{"id": "c1", "function": {"name": "list_layers", "arguments": "{}"}}],
                },
                {"role": "tool", "tool_call_id": "c1", "content": "[]"},
                {"role": "assistant", "content": "None."},
            ]
        )
        self.assertEqual(body["instructions"], "Rules")
        self.assertEqual(
            body["input"],
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "see"},
                        {"type": "input_image", "image_url": "data:image/png;base64,AA"},
                    ],
                },
                {"type": "function_call", "call_id": "c1", "name": "list_layers", "arguments": "{}"},
                {"type": "function_call_output", "call_id": "c1", "output": "[]"},
                {"role": "assistant", "content": "None."},
            ],
        )


class TurnTest(unittest.TestCase):
    def test_an_answer_with_a_call(self):
        turn = responses.parse_turn(answer(REASONING, MESSAGE, CALL))
        self.assertEqual((turn.text, turn.thinking), ("Looking.", "Look first.\n\nThen act."))
        self.assertEqual(
            [(c.id, c.name, c.arguments) for c in turn.tool_calls], [("call_1", "list_layers", {"kind": "a"})]
        )
        self.assertEqual((turn.input_tokens, turn.output_tokens), (100, 7))
        self.assertEqual((turn.finish_reason, turn.protocol), ("tool_calls", PROTOCOL_NATIVE))

    def test_a_cut_answer_counts_as_truncated(self):
        cut = answer(MESSAGE, status="incomplete", incomplete_details={"reason": "max_output_tokens"})
        self.assertEqual(responses.parse_turn(cut).finish_reason, "length")
        filtered = answer(status="incomplete", incomplete_details={"reason": "content_filter"})
        self.assertEqual(responses.parse_turn(filtered).finish_reason, "content_filter")

    def test_a_refusal_is_shown_as_text(self):
        refused = {"type": "message", "content": [{"type": "refusal", "refusal": "I cannot."}]}
        self.assertEqual(responses.parse_turn(answer(refused)).text, "I cannot.")

    def test_an_answer_without_output_is_an_error(self):
        with self.assertRaises(ValueError):
            responses.parse_turn({"id": "x"})

    def _replayed(self, turn):
        transcript = Transcript()
        transcript.add_turn(turn)
        return responses.build_body(transcript.build_messages("Rules"), SCHEMAS, MODEL, False)["input"]

    def test_reasoning_goes_back_with_the_items_it_came_with(self):
        self.assertEqual(
            self._replayed(responses.parse_turn(answer(REASONING, MESSAGE, CALL))), [REASONING, MESSAGE, CALL]
        )

    def test_reasoning_the_server_did_not_encrypt_is_left_out(self):
        bare = {**REASONING, "encrypted_content": None}
        items = self._replayed(responses.parse_turn(answer(bare, MESSAGE, CALL)))
        self.assertEqual([item.get("type") for item in items], [None, "function_call"])
        self.assertNotIn("id", items[1])

    def test_reasoning_is_dropped_once_a_call_was_changed(self):
        turn = responses.parse_turn(answer(REASONING, CALL))
        turn.tool_calls[0].id = "renamed"
        self.assertEqual([item["call_id"] for item in self._replayed(turn)], ["renamed"])

    def test_a_switch_of_model_never_mixes_the_items_of_two_apis(self):
        signed = {"type": "thinking", "thinking": "Hm.", "signature": "s"}
        items = self._replayed(ModelTurn(text="Done.", thinking_blocks=[signed]))
        self.assertEqual(items, [{"role": "assistant", "content": "Done."}])
        transcript = Transcript()
        transcript.add_turn(responses.parse_turn(answer(REASONING, MESSAGE)))
        _system, turns = anthropic.split_system(transcript.build_messages("Rules"))
        self.assertEqual(turns[-1]["content"], [{"type": "text", "text": "Looking."}])


class StreamTest(unittest.TestCase):
    def _stream(self, *events):
        text, thoughts = [], []
        stream = responses.StreamedResponse(text.append, thoughts.append)
        for event in events:
            stream.take(json.dumps(event))
        return stream, "".join(text), "".join(thoughts)

    def test_text_and_reasoning_are_shown_as_they_arrive(self):
        stream, text, thoughts = self._stream(
            {"type": "response.reasoning_summary_part.added", "summary_index": 0},
            {"type": "response.reasoning_summary_text.delta", "delta": "Look first."},
            {"type": "response.reasoning_summary_part.added", "summary_index": 1},
            {"type": "response.reasoning_summary_text.delta", "delta": "Then act."},
            {"type": "response.output_text.delta", "delta": "Look"},
            {"type": "response.output_text.delta", "delta": "ing."},
            {"type": "response.completed", "response": answer(REASONING, MESSAGE)},
        )
        self.assertEqual((text, thoughts), ("Looking.", "Look first.\n\nThen act."))
        self.assertTrue(stream.finished)
        self.assertEqual(responses.parse_turn(stream.response()).text, "Looking.")

    def test_output_missing_from_the_closing_event_is_taken_from_the_items(self):
        stream, _text, _thoughts = self._stream(
            {"type": "response.output_item.done", "output_index": 1, "item": CALL},
            {"type": "response.output_item.done", "output_index": 0, "item": REASONING},
            {"type": "response.completed", "response": answer()},
        )
        self.assertEqual(stream.response()["output"], [REASONING, CALL])

    def test_a_stream_without_a_closing_event_is_not_finished(self):
        self.assertFalse(
            self._stream({"type": "response.output_item.done", "output_index": 0, "item": CALL})[0].finished
        )

    def test_failures_keep_their_status(self):
        failed, *_ = self._stream(
            {"type": "response.failed", "response": {"error": {"code": "rate_limit_exceeded", "message": "slow down"}}}
        )
        self.assertEqual(error_status(failed.error), 429)
        broken, *_ = self._stream({"type": "error", "code": "server_error", "message": "oops", "param": None})
        self.assertEqual((error_status(broken.error), broken.error["message"]), (500, "oops"))


class SwitchTest(unittest.TestCase):
    def setUp(self):
        self.known: dict[str, bool] = {}
        self.sent: list[tuple[str, dict]] = []
        self.replies: list = []
        self.reasoning = False
        names = ("supports_tools", "supports_thinking", "needs_responses", "supports_streaming")
        patches = {
            **{f"get_{name}": (lambda *scope, name=name: self.known.get(name)) for name in names},
            **{f"set_{name}": self._setter(name) for name in names},
            "get_reasoning_enabled": lambda: self.reasoning,
            "get_dialect": lambda: "auto",
            "get_model": lambda: MODEL,
        }
        for module in (transport, exchange):
            for name, value in patches.items():
                if hasattr(module, name):
                    self._patch(module, name, value)
        self._patch(transport, "build_request", self._request)
        self._patch(transport, "post_chat_completion", self._chat)
        self._patch(exchange, "post_json", lambda endpoint, headers, body, *rest: self._reply(endpoint, body))

    def _patch(self, module, name, value):
        patcher = mock.patch.object(module, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _setter(self, name):
        def store(url, value, *scope):
            self.known[name] = value

        return store

    @staticmethod
    def _request(*overrides):
        return URL + (overrides[6] if len(overrides) > 6 else "/chat/completions"), {}, MODEL

    def _chat(self, messages, extra_body=None, timeout=0, **overrides):
        return self._reply("/chat/completions", {"messages": messages, **(extra_body or {})})

    def _reply(self, endpoint, body):
        self.sent.append((endpoint.rsplit("/", 1)[-1], body))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def _call(self, *replies):
        self.sent, self.replies = [], list(replies)
        messages = [{"role": "user", "content": "hi"}, live_message("Current state")]
        turn = transport._dispatch(messages, SCHEMAS, {}, 10, URL)
        self.assertEqual(self.replies, [])
        return turn

    def _paths(self):
        return [path for path, _body in self.sent]

    def test_a_model_that_needs_responses_is_moved_there_once(self):
        turn = self._call(refusal(CONFLICT.format("default")), answer(CALL))
        self.assertEqual(turn.tool_calls[0].name, "list_layers")
        self.assertIn("Current state", json.dumps(self.sent[1][1]["input"]))
        self.assertEqual(self.known, {"needs_responses": True})
        self._call(answer(MESSAGE))
        self.assertEqual(self._paths(), ["responses"])

    def test_the_reasoning_switch_goes_along(self):
        self.reasoning = True
        self._call(refusal(CONFLICT.format("requested")), answer(CALL))
        self.assertEqual(self.sent[1][1]["reasoning"]["effort"], "medium")
        self.assertEqual(self.known, {"needs_responses": True})

    def test_a_refused_summary_leaves_the_model_on_responses(self):
        self.reasoning = True
        self.known["needs_responses"] = True
        unverified = refusal("Your organization must be verified to generate reasoning summaries.", "reasoning.summary")
        self._call(unverified, answer(CALL))
        self.assertNotIn("reasoning", self.sent[1][1])
        self.assertEqual(self.known, {"needs_responses": True, "supports_thinking": False})

    def test_a_server_without_responses_falls_back_to_json(self):
        reply = {"choices": [{"message": {"content": '{"text": "done"}'}}]}
        for status in (401, 404, 405):
            self.known.clear()
            turn = self._call(refusal(CONFLICT.format("default")), ApiResponseError(status, "no such route"), reply)
            self.assertEqual((turn.protocol, turn.text), (PROTOCOL_JSON, "done"))
            self.assertEqual(self.known, {"needs_responses": False, "supports_tools": False})

    def test_an_outage_on_the_first_try_decides_nothing(self):
        for status, body in ((429, "rate limit"), (503, "busy"), (400, "maximum context length exceeded")):
            with self.assertRaises(ApiResponseError):
                self._call(refusal(CONFLICT.format("default")), ApiResponseError(status, body))
            self.assertEqual(self.known, {})

    def test_requests_without_tools_stay_on_chat_completions(self):
        self.known["needs_responses"] = True
        self.sent, self.replies = [], [{"choices": [{"message": {"content": "A title"}}]}]
        self.assertEqual(transport._dispatch([{"role": "user", "content": "name it"}], [], {}, 10, URL).text, "A title")
        self.assertEqual(self._paths(), ["completions"])

    def test_which_refusals_point_to_responses(self):
        for message in (CONFLICT.format("default"), CONFLICT.format("requested"), OLDER_WORDING):
            self.assertTrue(tools_need_responses(refusal(message)))
            self.assertTrue(tools_unsupported(refusal(message)))
        self.assertFalse(tools_need_responses(ApiResponseError(400, "This model does not support tools.")))

    def test_a_pasted_responses_address_loses_its_path(self):
        self.assertEqual(resolve_endpoint(URL + "/responses"), URL)


if __name__ == "__main__":
    unittest.main()
