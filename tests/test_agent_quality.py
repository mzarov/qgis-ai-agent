import unittest

from ai_agent.core.agent import loop as loop_module
from ai_agent.core.agent import notices
from ai_agent.core.agent.announcements import announces_a_step, promises_apply
from ai_agent.core.agent.batch import MODEL_LINE_LIMIT, _model_line
from ai_agent.core.agent.loop import AgentLoop
from ai_agent.core.agent.prompts import FOLLOW_UP_NOTE, build_system_parts
from ai_agent.core.agent.request_language import written_in
from ai_agent.core.agent.transcript import ToolResult
from ai_agent.core.llm.turns import PROTOCOL_JSON, ModelTurn, ToolCall, parse_json_turn
from ai_agent.skills.registry import SKILL_REGISTRY


class _Request:
    messages: list = []
    tool_schemas: list = []
    overrides: dict = {}
    protocol = "native"


class ModelLineTest(unittest.TestCase):
    def test_the_line_names_the_tool_and_public_arguments(self):
        call = ToolCall(id="c", name="set_opacity", arguments={"layer_name": "roads", "opacity": 0.5, "_pin": "x"})
        self.assertEqual(_model_line(call), 'set_opacity {"layer_name": "roads", "opacity": 0.5}')

    def test_long_arguments_are_cut(self):
        call = ToolCall(id="c", name="run_python", arguments={"code": "x" * 1000})
        self.assertEqual(len(_model_line(call)), MODEL_LINE_LIMIT)


class DuplicateCallTest(unittest.TestCase):
    def test_a_repeated_call_is_answered_as_a_duplicate(self):
        loop = AgentLoop()
        loop._loaded_skills = ["inspect", "project"]
        queued = []
        loop.tool_queued.connect(queued.append)
        first = loop._dispatch(ToolCall(id="a", name="remember", arguments={"note": "POP is census 2020"}))
        second = loop._dispatch(ToolCall(id="b", name="remember", arguments={"note": "POP is census 2020"}))
        self.assertEqual(first.payload["status"], "queued")
        self.assertNotIn("duplicate", first.payload)
        self.assertTrue(second.payload.get("duplicate"))
        self.assertEqual(second.payload["status"], "queued")
        self.assertEqual(len(queued), 1)
        self.assertEqual(len(loop.pending_writes()), 1)


class RunNotesTest(unittest.TestCase):
    def setUp(self):
        self.saved = loop_module.build_step_request
        self.asked = []
        loop_module.build_step_request = lambda *args, **kwargs: self.asked.append(kwargs) or _Request()
        self.loop = AgentLoop()
        self.loop._turn.start = lambda *args: None

    def tearDown(self):
        loop_module.build_step_request = self.saved
        self.loop.abort()

    def test_a_follow_up_is_told_to_read_again_until_a_tool_ran(self):
        self.loop.start("And in Khamovniki?", [{"role": "assistant", "content": "4 schools."}])
        self.assertTrue(self.asked[-1]["follow_up"])
        self.loop._on_turn(ModelTurn(tool_calls=[ToolCall(id="a", name="load_skill", arguments={"names": ["sql"]})]))
        self.assertTrue(self.asked[-1]["follow_up"])
        self.loop._on_turn(ModelTurn(tool_calls=[ToolCall(id="b", name="nothing", arguments={})]))
        self.assertTrue(self.asked[-1]["follow_up"])
        plan = ToolCall(id="c", name="update_plan", arguments={"steps": ["Count", "Answer"]})
        self.loop._on_turn(ModelTurn(tool_calls=[plan]))
        self.assertFalse(self.asked[-1]["follow_up"])

    def test_the_check_keeps_the_language_of_the_request(self):
        self.loop.start("Покрась школы по типу", [])
        self.assertEqual((self.asked[-1]["language"], self.asked[-1]["follow_up"]), ("Russian", False))
        self.loop.abort()
        history = [{"role": "user", "content": "x"}]
        self.loop.start("[Message from the plugin]", history, verification=True, verification_round=1)
        self.assertEqual((self.asked[-1]["language"], self.asked[-1]["follow_up"]), ("Russian", False))

    def test_the_language_is_read_from_the_letters(self):
        for text, language in (
            ("Выгрузи все слои в /home/user/data/out/schools.gpkg", "Russian"),
            ("Удали слой roads", "a language in Cyrillic script"),
            ("Зроби дороги червоними, її колір", "a language in Cyrillic script"),
            ("把学校涂成红色", "a language in Cjk script"),
            ("Rename the layer to Большие школы", ""),
            ("Färbe die Schulen rot", ""),
            ("1:25000", ""),
            ("", ""),
        ):
            with self.subTest(text=text):
                self.assertEqual(written_in(text), language)

    def test_the_language_is_the_last_line_the_model_reads(self):
        live = build_system_parts("Layers: roads.", [], language="Russian", follow_up=True)[1]
        self.assertIn(FOLLOW_UP_NOTE, live)
        self.assertTrue(live.splitlines()[-1].startswith("The user writes in Russian, not in English."))


class NudgeTest(unittest.TestCase):
    def setUp(self):
        self.saved = loop_module.build_step_request
        loop_module.build_step_request = lambda *args, **kwargs: _Request()
        self.loop = AgentLoop()
        self.loop._turn.start = lambda *args: None
        self.finished = []
        self.kept = []
        self.loop.finished.connect(self.finished.append)
        self.loop.preamble.connect(self.kept.append)
        self.loop.start("task", [])

    def tearDown(self):
        loop_module.build_step_request = self.saved
        self.loop.abort()

    def last_user_text(self):
        users = [entry["text"] for entry in self.loop._transcript.entries if entry["kind"] == "user"]
        return users[-1]

    def test_a_cut_off_answer_gets_one_more_turn(self):
        self.loop._on_turn(ModelTurn(text="Half of the", finish_reason="length"))
        self.assertEqual(self.finished, [])
        self.assertEqual(self.kept, ["Half of the"])
        self.assertEqual(self.last_user_text(), notices.CONTINUE_TRUNCATED)
        self.loop._on_turn(ModelTurn(text="rest.", finish_reason="length"))
        self.assertEqual(self.finished, ["rest."])

    def test_a_run_whose_only_call_failed_does_not_end_on_a_promise(self):
        self.loop._on_turn(ModelTurn(tool_calls=[ToolCall(id="a", name="nothing", arguments={})]))
        self.loop._on_turn(ModelTurn(text="The field is on another layer. Let me check if"))
        self.assertEqual(self.finished, [])
        self.assertEqual(self.last_user_text(), notices.ANNOUNCED_STEP)

    def test_a_cut_off_json_protocol_reply_is_sent_again_not_shown_raw(self):
        self.loop._prompt_protocol = PROTOCOL_JSON
        raw = '{"text": "Buffering.", "tool_calls": [{"name": "run_python", "arguments": {"code": "for f in'
        self.loop._on_turn(parse_json_turn({"choices": [{"message": {"content": raw}, "finish_reason": "length"}]}))
        self.assertEqual((self.finished, self.kept), ([], []))
        self.assertEqual(self.last_user_text(), notices.CALLS_CUT_OFF)

    def test_an_empty_answer_gets_one_more_turn(self):
        self.loop._on_turn(ModelTurn(text=""))
        self.assertEqual(self.finished, [])
        self.assertEqual(self.last_user_text(), notices.EMPTY_REPLY)

    def test_a_normal_answer_ends_the_run(self):
        self.loop._on_turn(ModelTurn(text="Done.", finish_reason="stop"))
        self.assertEqual(self.finished, ["Done."])

    def test_a_first_reply_that_only_announces_a_step_gets_one_more_turn(self):
        self.loop._on_turn(ModelTurn(text="This is an export, so I'll load the export tool.", finish_reason="stop"))
        self.assertEqual(self.finished, [])
        self.assertEqual(self.last_user_text(), notices.ANNOUNCED_STEP)
        self.loop._on_turn(ModelTurn(text="Let me load it.", finish_reason="stop"))
        self.assertEqual(self.finished, ["Let me load it."], "the nudge is given once")

    def load_a_skill(self):
        self.loop._dispatch = lambda tool_call: ToolResult(call=tool_call, payload={"status": "loaded"})
        load = ToolCall(id="s", name="load_skill", arguments={"names": ["style"]})
        self.loop._on_turn(ModelTurn(text="", tool_calls=[load]))

    def test_a_reply_after_only_loading_a_skill_gets_one_more_turn(self):
        self.load_a_skill()
        claim = "I've queued the change to make it 7 classes."
        self.loop._on_turn(ModelTurn(text=claim, finish_reason="stop"))
        self.assertEqual(self.finished, [])
        self.assertEqual(self.last_user_text(), notices.ONLY_SKILLS_LOADED)
        self.loop._on_turn(ModelTurn(text=claim, finish_reason="stop"))
        self.assertEqual(self.finished, [claim], "the nudge is given once")

    def test_a_question_or_a_long_answer_after_loading_a_skill_ends_the_run(self):
        for text in ("Which field should I colour by?", "Graduated symbols split a field into classes. " * 10):
            with self.subTest(text[:20]):
                self.loop.start("task", [])
                self.load_a_skill()
                self.loop._on_turn(ModelTurn(text=text, finish_reason="stop"))
                self.assertEqual(self.finished[-1].strip(), text.strip())

    def test_after_real_work_an_offer_ends_the_run(self):
        call = ToolCall(id="c", name="list_layers", arguments={})
        self.loop._dispatch = lambda tool_call: ToolResult(call=tool_call, payload={"layers": []})
        self.loop._on_turn(ModelTurn(text="", tool_calls=[call]))
        self.loop._on_turn(ModelTurn(text="Done. I'll save the project if you like.", finish_reason="stop"))
        self.assertEqual(self.finished, ["Done. I'll save the project if you like."])

    def read_something(self):
        self.loop._dispatch = lambda tool_call: ToolResult(call=tool_call, payload={"values": [60, 1500]})
        self.loop._on_turn(ModelTurn(tool_calls=[ToolCall(id="r", name="get_field_values", arguments={})]))

    def test_a_promised_change_that_nothing_queued_gets_one_more_turn(self):
        self.read_something()
        promise = "Подпишу числом, как есть? Да. Изменение применится после подтверждения."
        self.loop._on_turn(ModelTurn(text=promise, finish_reason="stop"))
        self.assertEqual((self.finished, self.last_user_text()), ([], notices.ANNOUNCED_STEP))
        self.loop._on_turn(ModelTurn(text=promise, finish_reason="stop"))
        self.assertEqual(self.finished, [promise], "the nudge is given once")

    def test_the_verdict_of_a_check_may_mention_the_confirmation(self):
        self.loop.abort()
        self.loop.start("[Message from the plugin]", [], verification=True, verification_round=1)
        self.read_something()
        self.loop._on_turn(ModelTurn(text="The labels were set after you confirmed.", finish_reason="stop"))
        self.assertEqual(self.finished, ["The labels were set after you confirmed."])


class AnnouncementTest(unittest.TestCase):
    def test_a_promise_to_apply_is_read_in_both_languages(self):
        for text, promised in (
            ("The change is applied after you confirm.", True),
            ("Нажмите «Применить», и подписи сменятся.", True),
            ("После вашего подтверждения всё изменится.", True),
            ("The labels show the capacity.", False),
            ("Подписи показывают вместимость.", False),
        ):
            with self.subTest(text):
                self.assertEqual(promises_apply(text), promised)

    def test_a_short_reply_announcing_its_next_step(self):
        for text in (
            "I'll load the export tool.",
            "Let me check the layer first.",
            "Now I need the processing skill.",
            "Сейчас проверю поля слоя.",
            "Хорошо, я добавлю подписи.",
        ):
            with self.subTest(text):
                self.assertTrue(announces_a_step(text))

    def test_answers_offers_questions_and_long_texts_are_not(self):
        for text in (
            "Two layers.",
            "Let me know if you want labels.",
            "Shall I save the project?",
            "Which layer？",
            "Я вижу два слоя.",
            "Сейчас в проекте два слоя.",
            "I'll explain. " + "A projection flattens the Earth. " * 20,
            "",
        ):
            with self.subTest(text):
                self.assertFalse(announces_a_step(text))


class SkillDescriptionTest(unittest.TestCase):
    def test_common_requests_find_their_skill_by_description(self):
        expectations = {
            "processing": "heatmap",
            "style": "label",
            "project": "undo",
            "layout": "north arrow",
            "web": "geocoding",
        }
        for skill, word in expectations.items():
            with self.subTest(skill=skill):
                self.assertIn(word, SKILL_REGISTRY.get(skill).description.lower())


if __name__ == "__main__":
    unittest.main()
