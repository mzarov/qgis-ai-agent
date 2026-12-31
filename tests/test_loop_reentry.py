import importlib
import unittest
from types import SimpleNamespace
from unittest import mock

from ai_agent.core.agent import loop as loop_module
from ai_agent.core.agent import notices
from ai_agent.core.agent.loop import AgentLoop
from ai_agent.core.agent.prompts import APPLY_NOW_TOOL, ASK_USER_TOOL
from ai_agent.core.agent.transcript import ToolResult
from ai_agent.core.llm.turns import PROTOCOL_JSON, PROTOCOL_NATIVE, ModelTurn, ToolCall
from ai_agent.skills.registry import SKILL_REGISTRY

REQUEST = SimpleNamespace(messages=[], tool_schemas=[], overrides={}, protocol=PROTOCOL_NATIVE)


class Turns:
    def __init__(self):
        self.started = 0
        self.callbacks = None

    @property
    def is_running(self):
        return self.callbacks is not None

    def start(self, messages, schemas, overrides, *callbacks):
        self.started += 1
        self.callbacks = callbacks

    def release(self):
        self.callbacks = None

    def detach(self, *callbacks):
        self.callbacks = None

    def stop(self):
        self.callbacks = None

    def answer(self, turn):
        self.callbacks[0](turn)

    def fail(self, message):
        self.callbacks[1](message)


class Executor:
    def __init__(self, during=None):
        self.ran = []
        self._during = during

    @staticmethod
    def start(call, done):
        return None

    def run(self, call):
        self.ran.append(call.name)
        if self._during is not None:
            self._during()
        return ToolResult(call=call, payload={"layers": []})


def call(name, **arguments):
    return ToolCall(id=f"{name}-1", name=name, arguments=arguments)


class LoopCase(unittest.TestCase):
    def setUp(self):
        request = mock.patch.object(loop_module, "build_step_request", return_value=REQUEST)
        request.start()
        self.addCleanup(request.stop)
        self.loop = AgentLoop()
        self.turns = Turns()
        self.loop._turn = self.turns
        self.use_executor(Executor())
        self.finished, self.failed, self.questions, self.cards, self.aborted = [], [], [], [], []
        self.loop.finished.connect(self.finished.append)
        self.loop.failed.connect(self.failed.append)
        self.loop.question_asked.connect(self.questions.append)
        self.loop.confirm_needed.connect(lambda calls, text, auto: self.cards.append((list(calls), auto)))
        self.loop.aborted.connect(lambda: self.aborted.append(True))
        self.assertTrue(self.loop.start("Look at the project"))

    def use_executor(self, executor):
        self.executor = executor
        self.loop._executor = executor
        self.loop._batch._executor = executor

    def stop_on(self, signal, when=lambda *args: True):
        pressed = []

        def press(*args):
            if when(*args) and not pressed:
                pressed.append(True)
                self.loop.abort()

        signal.connect(press)


class StopInsideASignalTest(LoopCase):
    def test_stop_while_the_preamble_shows_runs_no_tool_and_asks_nothing_more(self):
        self.stop_on(self.loop.preamble)
        self.turns.answer(ModelTurn(text="Let me look at the layers.", tool_calls=[call("list_layers")]))
        self.assertEqual(self.executor.ran, [])
        self.assertEqual(self.turns.started, 1)
        self.assertEqual(self.aborted, [True])

    def test_stop_while_a_read_runs_skips_the_rest_of_the_turn(self):
        self.use_executor(Executor(during=self.loop.abort))
        self.turns.answer(ModelTurn(tool_calls=[call("list_layers"), call("get_project_info")]))
        self.assertEqual(self.executor.ran, ["list_layers"])
        self.assertEqual(self.turns.started, 1)
        self.assertFalse([entry for entry in self.loop._transcript.entries if entry["kind"] == "results"])

    def test_stop_while_the_reasoning_replays_keeps_the_answer_out(self):
        self.stop_on(self.loop.thinking_chunk)
        self.turns.answer(ModelTurn(text="Two layers.", thinking="The project has two layers."))
        self.assertEqual(self.finished, [])
        self.assertFalse([entry for entry in self.loop._transcript.entries if entry["kind"] == "turn"])

    def test_stop_while_the_tokens_are_counted_keeps_the_answer_out(self):
        self.stop_on(self.loop.turn_counted)
        self.turns.answer(ModelTurn(text="Two layers.", input_tokens=900, output_tokens=12))
        self.assertEqual(self.finished, [])

    def test_stop_while_a_protocol_retry_is_counted_sends_nothing_more(self):
        self.stop_on(self.loop.turn_counted)
        self.turns.answer(ModelTurn(text='{"text": "hi"}', protocol=PROTOCOL_JSON))
        self.assertEqual(self.turns.started, 1)

    def test_stop_while_a_nudged_announcement_shows_adds_no_note(self):
        self.stop_on(self.loop.preamble)
        self.turns.answer(ModelTurn(text="I'll load the style tools now."))
        users = [entry for entry in self.loop._transcript.entries if entry["kind"] == "user"]
        self.assertEqual(len(users), 1, "the nudge note was added after the stop")
        self.assertEqual(self.turns.started, 1)


class StopAsTheRunWindsDownTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.stop_on(self.loop.busy_changed, when=lambda busy: not busy)

    def test_a_final_answer_is_not_shown(self):
        self.turns.answer(ModelTurn(text="Two layers."))
        self.assertEqual(self.finished, [])

    def test_a_question_is_not_asked(self):
        self.turns.answer(ModelTurn(tool_calls=[call(ASK_USER_TOOL, question="Which layer?")]))
        self.assertEqual(self.questions, [])
        self.assertFalse(self.loop.is_awaiting_answer)

    def test_a_stage_is_not_offered(self):
        self.loop._batch._calls.append(call("set_opacity", layer_name="roads", opacity=0.5))
        self.turns.answer(ModelTurn(tool_calls=[call(APPLY_NOW_TOOL, reason="first part")]))
        self.assertEqual(self.cards, [])
        self.assertFalse(self.loop.has_pending_writes)

    def test_a_failure_is_not_reported(self):
        self.turns.fail("HTTP 500")
        self.assertEqual(self.failed, [])


class CutRequestTest(LoopCase):
    LOCAL = "http://localhost:11434/v1"
    LONG = SimpleNamespace(
        messages=[{"role": "system", "content": "rule " * 3000}],
        tool_schemas=[{"name": "list_layers", "description": "x" * 4000}],
        overrides={},
        protocol=PROTOCOL_NATIVE,
    )

    def ask(self, url, read):
        self.loop.abort()
        self.failed.clear()
        self.finished.clear()
        with (
            mock.patch.object(loop_module, "build_step_request", return_value=self.LONG),
            mock.patch.object(loop_module, "build_overrides", return_value={"url_override": url}),
        ):
            self.loop.start("Which layers are there?", [])
        self.turns.answer(ModelTurn(text="Open the Analyze menu.", input_tokens=read))

    def test_a_local_server_that_dropped_most_of_the_request_fails_the_run(self):
        self.ask(self.LOCAL, 2050)
        self.assertEqual(self.finished, [])
        self.assertEqual(self.loop.failure_kind, "prompt_cut")
        self.assertIn("2050", self.failed[0])

    def test_an_unreported_or_plausible_count_and_a_remote_server_pass(self):
        for url, read in ((self.LOCAL, 0), (self.LOCAL, 3500), ("https://api.example.com/v1", 40)):
            with self.subTest(url=url, read=read):
                self.ask(url, read)
                self.assertEqual((self.failed, self.finished), ([], ["Open the Analyze menu."]))


class AnswerTest(LoopCase):
    def test_a_stop_as_the_answer_is_taken_sends_nothing(self):
        self.turns.answer(ModelTurn(tool_calls=[call(ASK_USER_TOOL, question="Which layer?")]))
        self.assertEqual(self.questions, ["Which layer?"])
        self.stop_on(self.loop.busy_changed, when=lambda busy: busy)
        self.assertTrue(self.loop.answer("roads"))
        self.assertEqual(self.turns.started, 1)

    def test_an_answer_resumes_the_same_run(self):
        self.turns.answer(ModelTurn(tool_calls=[call(ASK_USER_TOOL, question="Which layer?")]))
        self.assertTrue(self.loop.answer("roads"))
        self.assertEqual(self.turns.started, 2)
        self.assertEqual(self.loop._transcript.entries[-1], {"kind": "user", "text": "roads", "images": []})


class InterjectionTimingTest(LoopCase):
    def kinds(self):
        return [entry["kind"] for entry in self.loop._transcript.entries]

    def test_a_correction_sent_during_a_final_turn_gets_one_more_step(self):
        shown = []
        self.loop.preamble.connect(shown.append)
        self.assertTrue(self.loop.interject("Use blue, not red"))
        self.turns.answer(ModelTurn(text="Done: the roads are red."))
        self.assertEqual((self.turns.started, self.finished), (2, []))
        self.assertEqual(shown, ["Done: the roads are red."])
        self.assertEqual(self.kinds(), ["user", "turn", "user"])
        self.turns.answer(ModelTurn(text="Done: the roads are blue."))
        self.assertEqual(self.finished, ["Done: the roads are blue."])

    def test_a_correction_sent_during_a_turn_with_calls_follows_its_results(self):
        self.assertTrue(self.loop.interject("Use blue, not red"))
        self.turns.answer(ModelTurn(tool_calls=[call("list_layers")]))
        self.assertEqual(self.kinds(), ["user", "turn", "results", "user"])
        self.assertEqual(self.turns.started, 2)

    def test_a_correction_sent_while_a_read_runs_still_follows_the_results(self):
        self.use_executor(Executor(during=lambda: self.loop.interject("Use blue, not red")))
        self.turns.answer(ModelTurn(tool_calls=[call("list_layers")]))
        self.assertEqual(self.kinds(), ["user", "turn", "results", "user"])

    def test_without_a_correction_a_final_turn_ends_the_run(self):
        self.turns.answer(ModelTurn(text="Two layers."))
        self.assertEqual((self.turns.started, self.finished), (1, ["Two layers."]))


class RequestFailureTest(LoopCase):
    def test_a_request_that_cannot_be_built_fails_the_run_and_keeps_the_plan(self):
        self.loop._batch._calls.append(call("set_opacity", layer_name="roads", opacity=0.5))
        with mock.patch.object(loop_module, "build_step_request", side_effect=ValueError("schema too large")):
            self.loop._request_step()
        self.assertEqual(self.failed, ["schema too large"])
        self.assertRegex(self.loop.failure_kind, r"^valueerror_loop_\d+$")
        self.assertEqual([(len(calls), auto) for calls, auto in self.cards], [(1, False)])
        self.assertEqual(self.turns.started, 1)
        self.assertFalse(self.loop.is_running)

    def test_a_failure_from_an_old_run_is_ignored(self):
        old_fail = self.turns.callbacks[1]
        self.loop.abort()
        self.assertTrue(self.loop.start("Another question"))
        old_fail("HTTP 500")
        self.assertEqual(self.failed, [])
        self.assertTrue(self.loop.is_running)

    def test_no_request_leaves_while_a_plan_applies(self):
        self.turns.answer(ModelTurn(text="Done."))
        self.loop._batch._applying = True
        self.loop._request_step()
        self.assertEqual(self.turns.started, 1)


class RequestInFlightTest(LoopCase):
    def setUp(self):
        super().setUp()
        # The thread has left run(), its turn is still queued for the main thread.
        self.loop._turn = SimpleNamespace(
            is_running=False, detach=lambda *callbacks: None, stop=lambda: None, release=lambda: None
        )

    def test_the_run_is_running_until_its_turn_is_delivered(self):
        self.assertTrue(self.loop.is_running)
        self.assertFalse(self.loop.start("Another request"), "the late turn would be dropped")
        self.assertTrue(self.loop.interject("Use blue, not red"))

    def test_stop_in_that_window_is_still_a_stop(self):
        self.loop.abort()
        self.assertEqual(self.aborted, [True])
        self.assertFalse(self.loop.is_running)


class RequestCannotStartTest(LoopCase):
    def test_a_thread_that_cannot_start_fails_the_run_instead_of_leaving_it_running(self):
        self.turns.start = mock.Mock(side_effect=RuntimeError("no thread"))
        self.turns.answer(ModelTurn(tool_calls=[call("list_layers")]))
        self.assertEqual(self.failed, ["no thread"])
        self.assertFalse(self.loop.is_running)


class PlanModeReplyTest(unittest.TestCase):
    def test_a_plan_that_says_what_it_would_do_is_the_answer(self):
        with mock.patch.object(loop_module, "build_step_request", return_value=REQUEST):
            loop = AgentLoop()
            loop._turn = turns = Turns()
            finished = []
            loop.finished.connect(finished.append)
            loop.start("Plan the map", planning=True)
            turns.answer(ModelTurn(text="I'll load the style tools and colour the roads."))
        self.assertEqual(finished, ["I'll load the style tools and colour the roads."])
        self.assertEqual(turns.started, 1)


class BudgetTest(LoopCase):
    def test_a_server_that_reports_no_usage_still_runs_into_the_budget(self):
        self.loop._budget.reset(1000)
        self.loop._request_estimate = 600
        self.turns.answer(ModelTurn(tool_calls=[call("list_layers")]))
        self.loop._request_estimate = 600
        self.turns.answer(ModelTurn(tool_calls=[call("list_layers")]))
        self.assertEqual(self.turns.started, 2, "the third request was sent over the budget")
        self.assertTrue(self.loop.ended_on_limit)

    def test_reported_usage_is_counted_as_it_is(self):
        self.loop._budget.reset(1000)
        self.loop._request_estimate = 600
        self.turns.answer(ModelTurn(tool_calls=[call("list_layers")], input_tokens=40, output_tokens=2))
        self.assertEqual(self.loop._budget.spent, 42)


class SwitchedOffSkillTest(LoopCase):
    def setUp(self):
        super().setUp()
        SKILL_REGISTRY.set_disabled(["sql", "python"])
        self.addCleanup(SKILL_REGISTRY.set_disabled, [])

    def test_a_read_tool_of_a_skill_switched_off_does_not_run(self):
        result = self.loop._dispatch(call("query_sql", sql="SELECT 1"))
        self.assertFalse(result.ok)
        self.assertIn("'sql' skill off", result.error)
        self.assertEqual(self.executor.ran, [])

    def test_a_write_tool_of_a_skill_switched_off_is_not_queued(self):
        result = self.loop._dispatch(call("run_python", code="print(1)", intent="print one"))
        self.assertFalse(result.ok)
        self.assertFalse(self.loop.has_pending_writes)

    def test_a_tool_of_a_skill_left_on_still_runs(self):
        self.assertTrue(self.loop._dispatch(call("list_layers")).ok)
        self.assertEqual(self.executor.ran, ["list_layers"])


class SnapshotFailureTest(unittest.TestCase):
    def test_the_model_reads_the_failure_in_english_whatever_the_interface_language(self):
        self.addCleanup(importlib.reload, notices)
        with mock.patch("ai_agent.i18n.tr", lambda text: f"ru:{text}"):
            reloaded = importlib.reload(notices)
            self.assertFalse(reloaded.SNAPSHOT_FAILED_MESSAGE.startswith("ru:"))
            self.assertTrue(reloaded.APPLY_DECLINED_MESSAGE.startswith("ru:"), "the chat's own texts are translated")


class RunSettingsTest(unittest.TestCase):
    def test_a_run_reports_what_it_was_started_with(self):
        loop = AgentLoop()
        loop._turn = Turns()
        overrides = {"url_override": "https://provider.example/v1"}
        with (
            mock.patch.object(loop_module, "build_step_request", return_value=REQUEST),
            mock.patch.object(loop_module, "build_overrides", return_value=overrides),
        ):
            loop.start("Plan the map", skills=["style"], planning=True)
        self.assertEqual(loop.endpoint, "https://provider.example/v1")
        self.assertEqual(loop.overrides, overrides)
        self.assertIsNot(loop.overrides, loop._overrides, "a caller could change the run's settings")
        self.assertTrue(loop.is_planning)
        self.assertFalse(loop.is_verification)
        self.assertEqual(loop.loaded_skills, ["inspect", "style"])
        chunks = []
        loop.answer_chunk.connect(chunks.append)
        loop._turn.callbacks[2]("")
        loop._turn.callbacks[2]("Plan")
        self.assertEqual(chunks, ["Plan"])


if __name__ == "__main__":
    unittest.main()
