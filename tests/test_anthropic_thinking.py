import json
import unittest
from unittest import mock

from ai_agent.core.agent.transcript import ToolResult, Transcript
from ai_agent.core.llm import exchange, transport
from ai_agent.core.llm.anthropic import BINDING_BETA
from ai_agent.core.llm.client import ApiResponseError
from ai_agent.core.llm.dialects import ANTHROPIC
from ai_agent.core.llm.live import live_message

HOST = "https://api.anthropic.com/v1"
GATEWAY = "https://gateway.example.org/v1"
FUTURE = "claude-sonnet-5-99"
DISABLED_REFUSED = (
    '"thinking.type.disabled" is not supported for this model. Use "thinking.type.adaptive" and to minimize '
    'thinking, set "output_config.effort" to "low".'
)
BOUND = (
    "messages.{0}.content.0: Invalid `signature` in `thinking` block. The block is bound to a different conversation. "
    'Remove the block, or set `thinking.block_binding.prefix_mismatch_behavior` to "drop_block".'
)


def schema(name):
    return {"type": "function", "function": {"name": name, "parameters": {}}}


def refusal(message):
    return ApiResponseError(400, json.dumps({"error": {"type": "invalid_request_error", "message": message}}))


class PreservedThinkingServer:
    # Signs each thinking block with what came before it and checks the signature on the way back.
    def __init__(self, knows_drop_block):
        self.knows_drop_block = knows_drop_block
        self.bodies = []

    def answer(self, _endpoint, headers, body, *_rest):
        body = json.loads(json.dumps(body))
        self.bodies.append(body)
        thinking = body.get("thinking") or {}
        if thinking.get("type") == "disabled":
            raise refusal(DISABLED_REFUSED)
        drops = False
        if "block_binding" in thinking:
            if not self.knows_drop_block or BINDING_BETA not in headers.get("anthropic-beta", ""):
                raise refusal("thinking.adaptive.block_binding: Extra inputs are not permitted")
            drops = True
        for index, message in enumerate(body["messages"]):
            for block in message["content"] if isinstance(message["content"], list) else []:
                if block["type"] == "thinking" and block["signature"] != self._sign(body, index) and not drops:
                    raise refusal(BOUND.format(index))
        step = len(self.bodies)
        return {
            "content": [
                {"type": "thinking", "thinking": "", "signature": self._sign(body, len(body["messages"]))},
                {"type": "tool_use", "id": f"t{step}", "name": "load_skill", "input": {}},
            ],
            "stop_reason": "tool_use",
        }

    @staticmethod
    def _sign(body, index):
        return json.dumps([body.get("system"), body["tools"], body["messages"][:index]])


class PreservedThinkingTest(unittest.TestCase):
    def setUp(self):
        self.refused = {}
        for module, name, value in (
            (transport, "get_supports_thinking", lambda *scope: self.refused.get(scope)),
            (transport, "set_supports_thinking", self._remember),
            (transport, "get_thinking_budget", lambda: self.budget),
            (transport, "_REFUSED_BLOCKS", set()),
        ):
            patcher = mock.patch.object(module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _remember(self, url, value, model, dialect):
        self.refused[(url, model, dialect)] = value

    def _run(self, url, model, budget, steps=3):
        # The tools grow after load_skill and the state message differs each turn, as in a real run.
        self.budget = budget
        server = PreservedThinkingServer(knows_drop_block=url == HOST)
        overrides = {
            "url_override": url,
            "model_override": model,
            "key_override": "k",
            "auth_type_override": "",
            "dialect_override": ANTHROPIC,
            "extra_headers_override": "",
        }
        talk = Transcript()
        talk.add_user("Colour the districts")
        with mock.patch.object(exchange, "post_json", server.answer):
            for step in range(steps):
                messages = [*talk.build_messages("rules"), live_message(f"state {step}")]
                tools = [schema("load_skill"), *(schema(f"tool_{index}") for index in range(step))]
                turn = transport._dispatch(messages, tools, overrides, 10, url)
                self.assertEqual(len(turn.thinking_blocks), 1)
                talk.add_turn(turn)
                talk.add_results([ToolResult(call, {"status": "loaded"}) for call in turn.tool_calls], turn.protocol)
        return server.bodies

    @staticmethod
    def _replayed(body):
        return [
            block
            for message in body["messages"]
            if isinstance(message["content"], list)
            for block in message["content"]
            if block["type"] == "thinking"
        ]

    def test_a_known_model_on_anthropics_host_has_its_stale_blocks_dropped(self):
        for model in ("claude-opus-5-6", "claude-sonnet-5-6", "claude-fable-5-2"):
            for budget in (0, 8000):
                with self.subTest(model=model, budget=budget):
                    bodies = self._run(HOST, model, budget)
                    self.assertEqual(len(bodies), 3, "no request is refused")
                    self.assertEqual({body["thinking"]["type"] for body in bodies}, {"adaptive"})
                    self.assertEqual(len(self._replayed(bodies[-1])), 2)

    def test_a_known_model_on_another_host_gets_no_earlier_thinking(self):
        for model in ("claude-opus-5-6", "claude-sonnet-5-6", "claude-fable-5-2", "claude-opus-5-5"):
            for budget in (0, 8000):
                with self.subTest(model=model, budget=budget):
                    bodies = self._run(GATEWAY, model, budget)
                    self.assertEqual(len(bodies), 3, "no request is refused")
                    self.assertEqual(self._replayed(bodies[-1]), [])
                    self.assertNotIn("block_binding", bodies[-1]["thinking"])
                    calls = [
                        block["id"]
                        for message in bodies[-1]["messages"]
                        if message["role"] == "assistant"
                        for block in message["content"]
                    ]
                    self.assertEqual(calls, ["t1", "t2"], "only the thinking is left out")

    def test_an_unknown_model_that_refuses_disabled_runs_without_the_field_from_then_on(self):
        for url in (HOST, GATEWAY):
            with self.subTest(url=url):
                bodies = self._run(url, FUTURE, 0)
                self.assertEqual([body.get("thinking") for body in bodies], [{"type": "disabled"}, None, None, None])
                self.assertEqual(self._replayed(bodies[-1]), [])
                self.assertEqual(self.refused, {(url, FUTURE, ANTHROPIC): False})
                self.refused.clear()

    def test_an_unknown_model_that_binds_its_thinking_is_refused_once(self):
        for url in (HOST, GATEWAY):
            with self.subTest(url=url):
                bodies = self._run(url, FUTURE, 8000)
                self.assertEqual([len(self._replayed(body)) for body in bodies], [0, 1, 0, 0])
                self.assertEqual({body["thinking"]["type"] for body in bodies}, {"adaptive"})
                self.assertEqual(self.refused, {}, "a bound block says nothing about thinking itself")

    def test_a_server_that_keeps_refusing_ends_the_run(self):
        self.budget = 8000
        asked = []

        def refuse(_endpoint, _headers, body, *_rest):
            asked.append(body)
            raise refusal(BOUND.format(1))

        overrides = {
            "url_override": GATEWAY,
            "model_override": FUTURE,
            "key_override": "k",
            "dialect_override": ANTHROPIC,
        }
        with mock.patch.object(exchange, "post_json", refuse), self.assertRaises(ApiResponseError):
            transport._dispatch([{"role": "user", "content": "hi"}], [], overrides, 10, GATEWAY)
        self.assertEqual(len(asked), 2)


if __name__ == "__main__":
    unittest.main()
