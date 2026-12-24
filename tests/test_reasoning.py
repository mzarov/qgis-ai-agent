import json
import unittest
from unittest import mock

from ai_agent.core.agent.transcript import Transcript
from ai_agent.core.llm import transport
from ai_agent.core.llm.client import ApiResponseError
from ai_agent.core.llm.reasoning import REASONING_KEY, request_options, wire_messages
from ai_agent.core.llm.refusals import streaming_unsupported, thinking_unsupported, tools_unsupported
from ai_agent.core.llm.transport import _openai_options
from ai_agent.core.llm.turns import PROTOCOL_JSON, ModelTurn, ToolCall

SCHEMAS = [{"type": "function", "function": {"name": "list_layers", "parameters": {}}}]
DEEPSEEK = "https://api.deepseek.com/v1"
OPENROUTER = "https://openrouter.ai/api/v1"
OPENAI = "https://api.openai.com/v1"
UNKNOWN = "https://llm.example.org/v1"
ANSWER = {"choices": [{"message": {"content": "done"}}]}
OPENAI_REFUSAL = json.dumps(
    {
        "error": {
            "message": "Unsupported parameter: 'reasoning_effort' is not supported with this model.",
            "type": "invalid_request_error",
            "param": "reasoning_effort",
            "code": "unsupported_parameter",
        }
    }
)


GLM_REFUSAL = json.dumps(
    {
        "error": {
            "code": "1210",
            "message": "This model always engages in thinking and cannot be disabled; please use low, high, or max",
        }
    }
)


def _effort_error(message):
    return json.dumps({"error": {"message": message, "type": "invalid_request_error", "param": "reasoning_effort"}})


# What gpt-6.3-astra answers to functions in Chat Completions.
CONFLICT_DEFAULT = _effort_error(
    "On this model, function tools conflict with the default 'reasoning_effort' in Chat Completions. For reasoning "
    "across tool turns, check whether /v1/responses supports your model and settings."
)
CONFLICT_REQUESTED = CONFLICT_DEFAULT.replace("the default", "the requested")
EFFORT_REFUSED = _effort_error(
    "Unsupported value: 'reasoning_effort' does not support 'none' with this model. "
    "Supported values are: 'low', 'medium', 'high', and 'xhigh'."
)


class ProviderBodyTest(unittest.TestCase):
    def test_deepseek_is_asked_to_think_with_its_own_switch(self):
        self.assertEqual(request_options(DEEPSEEK, True), {"thinking": {"type": "enabled"}})

    def test_deepseek_off_still_says_disabled_because_it_thinks_by_default(self):
        self.assertEqual(request_options(DEEPSEEK, False), {"thinking": {"type": "disabled"}})

    def test_openrouter_gets_its_unified_reasoning_object(self):
        self.assertEqual(request_options(OPENROUTER, True), {"reasoning": {"effort": "medium"}})

    def test_openai_gets_reasoning_effort(self):
        self.assertEqual(request_options(OPENAI, True), {"reasoning_effort": "medium"})

    def test_an_unknown_host_gets_the_openai_shape(self):
        self.assertEqual(request_options(UNKNOWN, True), {"reasoning_effort": "medium"})

    def test_off_sends_nothing_outside_deepseek(self):
        for url in (OPENROUTER, OPENAI, UNKNOWN):
            with self.subTest(url=url):
                self.assertEqual(request_options(url, False), {})

    def test_a_model_that_calls_tools_only_unreasoned_gets_reasoning_off(self):
        for enabled, with_tools in ((False, False), (False, True), (True, True)):
            with self.subTest(enabled=enabled, with_tools=with_tools):
                options = request_options(OPENAI, enabled, "gpt-6-luna-2026-10-14", with_tools)
                self.assertEqual(options, {"reasoning_effort": "none"})
        self.assertEqual(request_options(OPENAI, True, "gpt-6-luna"), {"reasoning_effort": "medium"})
        self.assertEqual(request_options(OPENAI, False, "gpt-6.1-sol", True), {})

    def test_deepseek_with_tools_never_gets_tool_choice(self):
        options = _openai_options(DEEPSEEK, SCHEMAS, reasoning=True)
        self.assertEqual(options, {"tools": SCHEMAS, "thinking": {"type": "enabled"}})

    def test_other_hosts_keep_tool_choice_next_to_reasoning(self):
        options = _openai_options(OPENROUTER, SCHEMAS, reasoning=True)
        self.assertEqual(options["tool_choice"], "auto")
        self.assertEqual(options["reasoning"], {"effort": "medium"})


class ReasoningRefusalTest(unittest.TestCase):
    def test_camel_case_parameter_names_count(self):
        self.assertTrue(thinking_unsupported(ApiResponseError(400, "Unknown parameter: reasoningEffort")))
        structured = json.dumps({"error": {"message": "bad request", "param": "reasoningEffort"}})
        self.assertTrue(thinking_unsupported(ApiResponseError(400, structured)))

    def test_a_rejected_value_counts_for_reasoning(self):
        body = "Invalid value for reasoning_effort: must be one of none, default"
        self.assertTrue(thinking_unsupported(ApiResponseError(400, body)))

    def test_a_model_that_cannot_stop_thinking_refuses_the_effort(self):
        self.assertTrue(thinking_unsupported(ApiResponseError(400, GLM_REFUSAL)))
        self.assertFalse(tools_unsupported(ApiResponseError(400, GLM_REFUSAL)))
        self.assertFalse(streaming_unsupported(ApiResponseError(400, GLM_REFUSAL)))

    def test_something_else_that_cannot_be_disabled_is_not_a_thinking_refusal(self):
        for status, body in (
            (400, "Safety checks cannot be disabled for this account"),
            (400, "Streaming cannot be disabled while thinking is on"),
            (500, GLM_REFUSAL),
        ):
            with self.subTest(body=body, status=status):
                self.assertFalse(thinking_unsupported(ApiResponseError(status, body)))

    def test_a_rejected_value_never_disables_tools(self):
        body = "tools[0].function.parameters.type: must be one of object"
        self.assertFalse(tools_unsupported(ApiResponseError(400, body)))

    def test_deepseek_missing_echo_stays_a_hard_error(self):
        body = "The reasoning_content in the thinking mode must be passed back to the API."
        self.assertFalse(thinking_unsupported(ApiResponseError(400, body)))


class ToolsAgainstReasoningTest(unittest.TestCase):
    def test_the_conflict_is_a_tools_refusal(self):
        self.assertTrue(tools_unsupported(ApiResponseError(400, CONFLICT_DEFAULT)))
        self.assertTrue(tools_unsupported(ApiResponseError(400, CONFLICT_REQUESTED)))

    def test_a_refused_effort_or_another_conflict_is_not(self):
        self.assertFalse(tools_unsupported(ApiResponseError(400, EFFORT_REFUSED)))
        self.assertFalse(tools_unsupported(ApiResponseError(400, "The names of two tools conflict with each other")))
        self.assertFalse(tools_unsupported(ApiResponseError(500, CONFLICT_DEFAULT)))


class WireMessagesTest(unittest.TestCase):
    MESSAGES = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "earlier answer from history"},
        {"role": "assistant", "content": None, "tool_calls": [], REASONING_KEY: "pondering"},
        {"role": "tool", "tool_call_id": "c1", "content": "{}"},
    ]

    def test_reasoning_never_reaches_other_providers(self):
        for url in (OPENAI, OPENROUTER, UNKNOWN):
            for enabled in (True, False):
                with self.subTest(url=url, enabled=enabled):
                    wired = json.dumps(wire_messages(self.MESSAGES, url, enabled))
                    self.assertNotIn("pondering", wired)
                    self.assertNotIn(REASONING_KEY, wired)

    def test_deepseek_without_reasoning_gets_nothing_back(self):
        wired = wire_messages(self.MESSAGES, DEEPSEEK, False)
        self.assertNotIn("reasoning_content", json.dumps(wired))

    def test_deepseek_thinking_gets_every_assistant_message_its_reasoning(self):
        wired = wire_messages(self.MESSAGES, DEEPSEEK, True)
        self.assertEqual(wired[2]["reasoning_content"], "pondering")
        self.assertEqual(wired[1]["reasoning_content"], "")
        self.assertNotIn("reasoning_content", wired[0])
        self.assertNotIn("reasoning_content", wired[3])
        self.assertNotIn(REASONING_KEY, json.dumps(wired))

    def test_the_input_is_left_untouched(self):
        wire_messages(self.MESSAGES, DEEPSEEK, True)
        self.assertEqual(self.MESSAGES[2][REASONING_KEY], "pondering")
        self.assertNotIn("reasoning_content", self.MESSAGES[1])

    def test_the_transcript_hands_a_native_turn_its_reasoning(self):
        transcript = Transcript()
        transcript.add_turn(ModelTurn(text="", thinking="pondering", tool_calls=[ToolCall("c1", "list_layers")]))
        self.assertEqual(transcript.build_messages("system")[-1][REASONING_KEY], "pondering")


class ReasoningDispatchTest(unittest.TestCase):
    def setUp(self):
        self.bodies: list[dict] = []
        self.supports_thinking: bool | None = None
        self.remembered: list[bool] = []
        self.replies: list = []
        patches = {
            "get_reasoning_enabled": lambda: True,
            "get_supports_thinking": lambda *scope: self.supports_thinking,
            "set_supports_thinking": self._remember,
            "get_needs_responses": lambda *scope: None,
            "get_supports_tools": lambda *scope: True,
            "set_supports_tools": lambda *args: self.fail("tools must not be switched off"),
            "get_supports_streaming": lambda *scope: True,
            "set_supports_streaming": lambda url, value, *scope: value or self.fail("streaming must stay on"),
            "post_chat_completion": self._post,
            "post_stream": self._stream,
            "build_request": lambda *args: ("https://x/chat/completions", {}, "model-x"),
            "get_dialect": lambda: "auto",
            "get_model": lambda: "model-x",
        }
        for name, value in patches.items():
            patcher = mock.patch.object(transport, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _remember(self, url, value, model=None, dialect=None):
        self.remembered.append(value)
        self.supports_thinking = value

    def _post(self, messages, extra_body=None, timeout=0, **overrides):
        body = {"messages": messages, **(extra_body or {})}
        self.bodies.append(body)
        reply = self.replies.pop(0) if self.replies else ANSWER
        if isinstance(reply, Exception):
            raise reply
        return reply

    def _stream(self, endpoint, headers, body, completion, timeout, verify=None, **options):
        return self._post(body["messages"], {key: value for key, value in body.items() if key != "messages"})

    def _call(self, url, on_chunk=None):
        messages = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "", REASONING_KEY: "pondering"},
            {"role": "user", "content": "go on"},
        ]
        return transport._dispatch(messages, SCHEMAS, {}, 10, url, on_chunk)

    def test_the_switch_puts_the_provider_parameter_on_the_wire(self):
        self._call(OPENROUTER)
        self.assertEqual(self.bodies[0]["reasoning"], {"effort": "medium"})
        self.assertNotIn("pondering", json.dumps(self.bodies[0]["messages"]))

    def test_the_switch_off_sends_nothing(self):
        with mock.patch.object(transport, "get_reasoning_enabled", lambda: False):
            self._call(OPENAI)
        self.assertNotIn("reasoning_effort", self.bodies[0])

    def test_deepseek_thinking_echoes_its_reasoning(self):
        self._call(DEEPSEEK)
        self.assertEqual(self.bodies[0]["thinking"], {"type": "enabled"})
        self.assertEqual(self.bodies[0]["messages"][1]["reasoning_content"], "pondering")

    def test_a_refusal_is_retried_once_without_the_parameter_and_remembered(self):
        self.replies = [ApiResponseError(400, OPENAI_REFUSAL)]
        self.assertEqual(self._call(OPENAI).text, "done")
        self.assertEqual(len(self.bodies), 2)
        self.assertIn("reasoning_effort", self.bodies[0])
        self.assertNotIn("reasoning_effort", self.bodies[1])
        self.assertEqual(self.remembered, [False])

    def test_a_model_that_always_thinks_is_asked_again_without_the_effort(self):
        for on_chunk in (None, lambda text: None):
            with self.subTest(streamed=on_chunk is not None):
                self.bodies.clear()
                self.supports_thinking = None
                self.replies = [ApiResponseError(400, GLM_REFUSAL)]
                self.assertEqual(self._call("https://api.z.ai/api/paas/v4", on_chunk).text, "done")
                self.assertEqual([body.get("reasoning_effort") for body in self.bodies], ["medium", None])
                self.assertEqual([body["tools"] for body in self.bodies], [SCHEMAS, SCHEMAS])

    def test_a_remembered_refusal_is_never_sent_again(self):
        self.supports_thinking = False
        self._call(OPENAI)
        self.assertEqual(len(self.bodies), 1)
        self.assertNotIn("reasoning_effort", self.bodies[0])

    def test_reasoning_off_rides_with_the_tools_of_a_model_that_needs_it(self):
        with mock.patch.object(transport, "get_model", lambda: "gpt-6-luna"):
            self._call(OPENAI)
            self.assertEqual(self.bodies[0]["reasoning_effort"], "none")
            self.replies = [ApiResponseError(400, OPENAI_REFUSAL)]
            with mock.patch.object(transport, "get_reasoning_enabled", lambda: False):
                self.assertEqual(self._call(UNKNOWN).text, "done")
        self.assertEqual(self.bodies[1]["reasoning_effort"], "none")
        self.assertNotIn("reasoning_effort", self.bodies[2])
        self.assertEqual(self.remembered, [False])

    def _call_a_model_without_functions(self, *refusals, reasoning, model="model-x", on_chunk=None):
        remembered_tools = []
        self.replies = [ApiResponseError(400, body) for body in refusals]
        with (
            mock.patch.object(transport, "get_model", lambda: model),
            mock.patch.object(transport, "get_reasoning_enabled", lambda: reasoning),
            mock.patch.object(transport, "get_supports_tools", lambda *scope: None),
            mock.patch.object(transport, "get_needs_responses", lambda *scope: False),
            mock.patch.object(
                transport, "set_supports_tools", lambda url, value, *scope: remembered_tools.append(value)
            ),
        ):
            turn = self._call(OPENAI, on_chunk)
        self.assertEqual(turn.protocol, PROTOCOL_JSON)
        self.assertEqual(remembered_tools, [False])
        self.assertEqual(len(self.bodies), len(refusals) + 1)
        self.assertNotIn("tools", self.bodies[-1])

    def test_functions_refused_beside_the_default_effort_move_to_json(self):
        self._call_a_model_without_functions(CONFLICT_DEFAULT, reasoning=False)
        self.assertEqual(self.remembered, [])

    def test_a_streamed_conflict_moves_to_json_too(self):
        self._call_a_model_without_functions(CONFLICT_DEFAULT, reasoning=False, on_chunk=lambda text: None)

    def test_functions_refused_beside_a_requested_effort_move_to_json(self):
        self._call_a_model_without_functions(CONFLICT_REQUESTED, CONFLICT_DEFAULT, reasoning=True)

    def test_a_model_that_refuses_effort_none_moves_to_json(self):
        self._call_a_model_without_functions(EFFORT_REFUSED, CONFLICT_DEFAULT, reasoning=False, model="gpt-6-luna")

    def test_a_refused_deepseek_switch_falls_back_to_disabled_without_echo(self):
        self.replies = [ApiResponseError(400, "Unknown field: thinking")]
        self._call(DEEPSEEK)
        self.assertEqual(self.bodies[1]["thinking"], {"type": "disabled"})
        self.assertNotIn("reasoning_content", json.dumps(self.bodies[1]["messages"]))

    def test_a_streamed_refusal_is_not_taken_for_a_streaming_one(self):
        self.replies = [ApiResponseError(400, "reasoning_effort is not supported when stream is set")]
        self.assertEqual(self._call(OPENAI, on_chunk=lambda text: None).text, "done")
        self.assertEqual(self.remembered, [False])
        self.assertNotIn("reasoning_effort", self.bodies[1])

    def test_other_errors_are_raised_and_change_nothing(self):
        self.replies = [ApiResponseError(400, "maximum context length exceeded")]
        with self.assertRaises(ApiResponseError):
            self._call(OPENAI)
        self.assertEqual(self.remembered, [])

    def test_without_the_switch_a_reasoning_complaint_is_not_ours_to_swallow(self):
        self.replies = [ApiResponseError(400, OPENAI_REFUSAL)]
        with mock.patch.object(transport, "get_reasoning_enabled", lambda: False), self.assertRaises(ApiResponseError):
            self._call(OPENAI)
        self.assertEqual(self.remembered, [])


if __name__ == "__main__":
    unittest.main()
