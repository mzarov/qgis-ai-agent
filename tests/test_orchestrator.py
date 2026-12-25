import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from ai_agent.core.agent.transcript import ToolResult
from ai_agent.core.llm.retry import RetryNotice
from ai_agent.core.llm.turns import ToolCall
from ai_agent.core.orchestrator import notices
from ai_agent.core.orchestrator import orchestrator as orchestrator_module
from ai_agent.core.orchestrator import project_lifecycle as lifecycle_module
from ai_agent.core.orchestrator import rewind as rewind_module
from ai_agent.core.orchestrator.go_ahead import is_go_ahead
from ai_agent.core.orchestrator.orchestrator import CoreOrchestrator
from ai_agent.core.state import conversation as conversation_module
from ai_agent.core.state.conversation import ConversationState
from ai_agent.core.state.store import SessionStore, current_project_key


class Dock:
    def __init__(self):
        self.system = []
        self.replayed = None
        self.sessions_source = None

    def add_system_message(self, text):
        self.system.append(text)
        return 0

    def add_user_message(self, text):
        return 0

    def replay(self, messages):
        self.replayed = list(messages)

    def set_session_source(self, provider):
        self.sessions_source = provider

    def clear_prompt(self):
        return None

    def __getattr__(self, name):
        return lambda *args, **kwargs: 0


class Iface:
    def __init__(self):
        self.pushed = []

    def messageBar(self):
        return self

    def pushMessage(self, *args, **kwargs):
        self.pushed.append(args)


class Agent:
    def __init__(self):
        self.moved = []
        self.is_running = False
        self.has_pending_writes = False
        self.is_awaiting_answer = False
        self.answered = None
        self.is_verification = False
        self.verification_round = 0
        self.started = None
        self.verification_started = None
        self.aborts = 0
        self.stops = 0
        self.is_applying = False
        self.active_apply_tool = ""

    def project_moved(self, previous, current):
        self.moved.append((previous, current))

    def start(
        self,
        prompt,
        history,
        verification=False,
        verification_round=0,
        skills=None,
        preload=None,
        images=None,
        planning=False,
    ):
        self.skills = skills
        self.images = images
        self.planning = planning
        self.preload = preload
        if verification:
            self.verification_round = verification_round
            self.verification_started = (prompt, list(history))
        else:
            self.started = (prompt, list(history))

    def pending_writes(self):
        return list(getattr(self, "pending", []))

    def confirm_pending(self):
        self.confirmed = True

    def cancel_pending(self):
        self.cancelled = True
        self.has_pending_writes = False
        self.declined = True

    def restore_declined(self):
        restored, self.declined = getattr(self, "declined", False), False
        self.has_pending_writes = restored
        return restored

    def forget_declined(self):
        self.declined = False

    def answer(self, text):
        self.answered = text
        self.is_awaiting_answer = False
        return True

    def abort(self):
        self.aborts += 1
        self.is_running = False
        self.is_applying = False
        self.has_pending_writes = False
        self.is_awaiting_answer = False
        self.answered = None

    def stop(self):
        self.stops += 1
        self.abort()

    def shutdown(self):
        self.stop()


class PlanDock(Dock):
    def __init__(self):
        super().__init__()
        self.cancelled_plans = []
        self.completed_plans = []
        self.failed_plans = []
        self.undone_plans = []
        self.undoable = False
        self.plan_lines = None
        self.plan_layer = ""
        self.restorable = []
        self.restored_plans = []
        self.forgotten_restores = []
        self.progress = []

    def mark_plan_completed(self, message_id, undoable=False):
        self.completed_plans.append(message_id)
        self.undoable = undoable

    def mark_plan_failed(self, message_id, undoable=False):
        self.failed_plans.append(message_id)
        self.undoable = undoable

    def mark_plan_undone(self, message_id):
        self.undone_plans.append(message_id)

    def add_plan_message(self, lines, applies_itself=False, layer=""):
        self.plan_lines = list(lines)
        self.applies_itself = applies_itself
        self.plan_layer = layer
        return 7

    def mark_plan_cancelled(self, message_id, restorable=False):
        self.cancelled_plans.append(message_id)
        self.restorable.append(restorable)

    def mark_plan_restored(self, message_id):
        self.restored_plans.append(message_id)

    def mark_plan_progress(self, message_id, index, percent, done=0):
        self.progress.append((message_id, index, percent))

    def forget_plan_restore(self, message_id):
        self.forgotten_restores.append(message_id)


def Call(name="set_symbol"):
    return ToolCall(id=name, name=name)


def Result(ok=True, payload=None, name="set_symbol"):
    return ToolResult(call=Call(name), ok=ok, payload=payload or {})


class OrchestratorSessionTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.dock = Dock()
        self.orchestrator = CoreOrchestrator(Iface(), self.dock)
        self.store = SessionStore(self.root)
        self.orchestrator.conversation = ConversationState(store=self.store)
        self.orchestrator.agent = Agent()

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _ask(self, text):
        self.orchestrator.on_prompt(text)
        self.orchestrator.on_finished(f"ответ на «{text}»")

    def test_prompt_is_stored(self):
        self._ask("сколько слоёв?")
        self.assertEqual(self.orchestrator.conversation.messages[0]["content"], "сколько слоёв?")

    def test_slash_prefix_preloads_the_skill_and_strips_the_command(self):
        self._ask("/osm скачай кафе")
        self.assertEqual(self.orchestrator.agent.started[0], "скачай кафе")
        self.assertEqual(self.orchestrator.agent.skills, ["osm"])
        self.assertEqual(self.orchestrator.conversation.messages[0]["content"], "/osm скачай кафе")

    def test_bare_slash_skill_gets_a_default_prompt(self):
        self._ask("/osm")
        self.assertIn("'osm'", self.orchestrator.agent.started[0])

    def test_unknown_slash_command_is_refused_with_the_list(self):
        self._ask("/nope do something")
        self.assertIsNone(self.orchestrator.agent.started)
        self.assertTrue(any("/osm" in line for line in self.dock.system))

    def test_plain_text_never_passes_skills(self):
        self._ask("скачай кафе")
        self.assertIsNone(self.orchestrator.agent.skills)

    def test_prompt_window_excludes_current_message(self):
        self.orchestrator.on_prompt("первый вопрос")
        self.assertEqual(self.orchestrator.agent.started, ("первый вопрос", []))

    def test_answer_joins_the_same_session(self):
        self._ask("вопрос")
        roles = [item["role"] for item in self.orchestrator.conversation.messages]
        self.assertEqual(roles, ["user", "assistant"])

    def test_new_session_clears_the_view(self):
        self._ask("вопрос")
        self.orchestrator.on_new_session()
        self.assertEqual(self.dock.replayed, [])

    def test_switching_replays_stored_messages(self):
        self._ask("про дороги")
        identifier = self.orchestrator.conversation.recent()[0][0]
        self.orchestrator.on_new_session()
        self.orchestrator.on_session_chosen(identifier)
        self.assertEqual(self.dock.replayed[0]["content"], "про дороги")

    def test_unknown_session_reports_and_keeps_current(self):
        self._ask("текущий")
        self.orchestrator.on_session_chosen("нет-такого")
        self.assertIn("Conversation not found.", self.dock.system)
        self.assertEqual(len(self.orchestrator.conversation.messages), 2)

    def test_switching_while_running_stops_the_run_instead_of_refusing(self):
        self._ask("вопрос")
        self.orchestrator.agent.is_running = True
        self.orchestrator.on_new_session()
        self.assertEqual(self.orchestrator.agent.aborts, 1)
        self.assertNotIn("Wait for the current task to finish.", self.dock.system)

    def test_switching_with_pending_writes_drops_them_instead_of_refusing(self):
        self._ask("вопрос")
        self.orchestrator.agent.has_pending_writes = True
        self.orchestrator.on_new_session()
        self.assertEqual(self.orchestrator.agent.aborts, 1)

    def test_switching_while_waiting_for_an_answer_stops_the_question(self):
        self._ask("вопрос")
        self.orchestrator.agent.is_awaiting_answer = True
        self.orchestrator.on_new_session()
        self.assertEqual(self.orchestrator.agent.aborts, 1)

    def test_switching_while_applying_is_still_refused(self):
        self._ask("вопрос")
        self.orchestrator.agent.is_applying = True
        self.orchestrator.on_new_session()
        self.assertIn(notices.SWITCH_WHILE_APPLYING, self.dock.system)
        self.assertIsNone(self.dock.replayed)

    def test_project_change_aborts_old_run_and_starts_project_scoped_session(self):
        self._ask("про старый проект")
        old_identifier = self.orchestrator.conversation.session_identifier
        self.orchestrator.agent.is_awaiting_answer = True
        session_at_abort = []
        self.orchestrator.agent.abort = lambda: session_at_abort.append(
            self.orchestrator.conversation.session_identifier
        )
        saved = conversation_module.current_project_key
        conversation_module.current_project_key = lambda: "/new/project.qgz"
        try:
            self.orchestrator.on_project_changed(force_new=True)
        finally:
            conversation_module.current_project_key = saved
        self.assertEqual(session_at_abort, [old_identifier], "the old run must stop before the new chat opens")
        self.assertEqual(self.orchestrator.conversation.project_key, "/new/project.qgz")
        self.assertEqual(self.dock.replayed, [])
        self.assertIn(notices.PROJECT_CHANGED, self.dock.system)

    def test_a_project_saved_under_a_new_name_keeps_the_conversation_and_its_run(self):
        self._ask("first question")
        identifier = self.orchestrator.conversation.session_identifier
        old_key = self.orchestrator.conversation.project_key
        self.orchestrator.agent.is_running = True
        self.orchestrator._apply_scope = (old_key, identifier)
        saved = conversation_module.current_project_key
        conversation_module.current_project_key = lambda: "/saved/as/copy.qgz"
        try:
            with (
                mock.patch.object(lifecycle_module, "follow_project_move") as moved,
                mock.patch.object(lifecycle_module, "NoteStore") as notes,
            ):
                self.orchestrator.on_project_changed()
        finally:
            conversation_module.current_project_key = saved
        moved.assert_called_once_with(old_key)
        self.assertEqual(self.orchestrator.agent.moved, [(old_key, "/saved/as/copy.qgz")], "a cancelled plan follows")
        notes.return_value.carry.assert_called_once_with(old_key, "/saved/as/copy.qgz")
        self.assertEqual(self.orchestrator.agent.aborts, 0)
        self.assertEqual(self.orchestrator.conversation.session_identifier, identifier)
        self.assertEqual(self.orchestrator._apply_scope, ("/saved/as/copy.qgz", identifier))
        self.assertIsNone(self.dock.replayed)
        self.assertNotIn(notices.PROJECT_CHANGED, self.dock.system)
        self.assertEqual([entry[0] for entry in self.orchestrator.conversation.recent()], [identifier])

    def test_interrupted_apply_from_old_project_never_pollutes_the_new_session(self):
        self._ask("work in the old project")
        old_identifier = self.orchestrator.conversation.session_identifier
        self.orchestrator.agent.has_pending_writes = True
        self.orchestrator.on_confirm_plan()
        self.orchestrator.agent.is_applying = True
        drawn = []
        self.dock.add_result_message = drawn.append
        saved = conversation_module.current_project_key
        conversation_module.current_project_key = lambda: "/new/project.qgz"
        try:
            self.orchestrator.on_project_changed(force_new=True)
        finally:
            conversation_module.current_project_key = saved

        self.orchestrator.on_apply_interrupted([Result(ok=True, name="set_symbol")])

        self.assertEqual(self.orchestrator.conversation.project_key, "/new/project.qgz")
        self.assertEqual(self.orchestrator.conversation.messages, [])
        self.assertEqual(drawn, [])
        old_session = self.store.load(old_identifier)
        self.assertTrue(any("Stopped after 1 completed step" in item["content"] for item in old_session.messages))
        self.assertIn(notices.PREVIOUS_APPLY_INTERRUPTED, self.dock.system)
        self.assertIsNone(self.orchestrator._apply_scope)

    def test_transient_filename_signal_does_not_restart_the_conversation(self):
        self._ask("тот же проект")
        identifier = self.orchestrator.conversation.session_identifier
        self.orchestrator.on_project_changed()
        self.assertEqual(self.orchestrator.conversation.session_identifier, identifier)

    def test_clear_reload_same_key_aborts_apply_and_starts_a_fresh_session(self):
        self._ask("delete selected parcels")
        identifier = self.orchestrator.conversation.session_identifier
        self.orchestrator.agent.has_pending_writes = True
        self.orchestrator.agent.is_applying = True
        saved = conversation_module.current_project_key
        conversation_module.current_project_key = lambda: self.orchestrator.conversation.project_key
        try:
            self.orchestrator.on_project_cleared()
            self.assertEqual(self.orchestrator.agent.aborts, 1)
            self.orchestrator.on_project_changed(force_new=True)
        finally:
            conversation_module.current_project_key = saved

        self.assertFalse(self.orchestrator.agent.has_pending_writes)
        self.assertFalse(self.orchestrator.agent.is_applying)
        self.assertNotEqual(self.orchestrator.conversation.session_identifier, identifier)
        self.assertEqual(self.orchestrator.conversation.messages, [])
        self.assertEqual(self.dock.replayed, [])

    def test_partial_result_before_deferred_reload_is_reported_after_replay(self):
        self._ask("change the old project")
        old_identifier = self.orchestrator.conversation.session_identifier
        self.orchestrator.agent.has_pending_writes = True
        self.orchestrator.on_confirm_plan()
        self.orchestrator.agent.is_applying = True
        drawn = []
        self.dock.add_result_message = drawn.append

        self.assertTrue(self.orchestrator.on_project_cleared())
        self.orchestrator.on_apply_interrupted([Result(ok=True, name="set_symbol")])
        self.assertEqual(drawn, [])
        self.assertNotIn(notices.PREVIOUS_APPLY_INTERRUPTED, self.dock.system)

        saved = conversation_module.current_project_key
        conversation_module.current_project_key = lambda: self.orchestrator.conversation.project_key
        try:
            self.orchestrator.on_project_changed(force_new=True)
        finally:
            conversation_module.current_project_key = saved

        self.assertEqual(self.orchestrator.conversation.messages, [])
        self.assertIn(notices.PREVIOUS_APPLY_INTERRUPTED, self.dock.system)
        self.assertTrue(any("Stopped after 1 completed step" in message for message in self.dock.system))
        old_session = self.store.load(old_identifier)
        self.assertTrue(any("Stopped after 1 completed step" in item["content"] for item in old_session.messages))

    def test_clear_from_the_executing_undo_does_not_cancel_that_undo(self):
        self.orchestrator.agent.has_pending_writes = True
        self.orchestrator.agent.is_applying = True
        self.orchestrator.agent.active_apply_tool = "undo_last_apply"

        self.assertFalse(self.orchestrator.on_project_cleared())
        self.assertEqual(self.orchestrator.agent.aborts, 0)
        self.assertTrue(self.orchestrator.agent.has_pending_writes)

    def test_transient_filename_from_the_executing_undo_is_ignored(self):
        identifier = self.orchestrator.conversation.session_identifier
        self.orchestrator.agent.active_apply_tool = "undo_last_apply"
        saved = conversation_module.current_project_key
        conversation_module.current_project_key = lambda: "/temporary/snapshot.qgz"
        try:
            self.orchestrator.on_project_changed()
        finally:
            conversation_module.current_project_key = saved

        self.assertEqual(self.orchestrator.conversation.session_identifier, identifier)
        self.assertEqual(self.orchestrator.agent.aborts, 0)

    def test_switching_drops_the_stale_plan_card(self):
        self._ask("вопрос")
        self.orchestrator._plan_message_id = 7
        self.orchestrator.on_new_session()
        self.assertIsNone(self.orchestrator._plan_message_id)

    def test_session_source_is_handed_to_the_dock(self):
        self.assertIsNotNone(self.dock.sessions_source)

    def test_empty_prompt_starts_nothing(self):
        self.orchestrator.on_prompt("   ")
        self.assertIsNone(self.orchestrator.agent.started)
        self.assertEqual(self.orchestrator.conversation.messages, [])

    def _with_remote_endpoint(self, consent: bool, answer: bool) -> list:
        saved = (
            orchestrator_module._is_configured,
            orchestrator_module.get_api_url,
            orchestrator_module.get_data_sharing_consent,
            orchestrator_module.set_data_sharing_consent,
        )
        remembered: list = []
        orchestrator_module._is_configured = lambda: True
        orchestrator_module.get_api_url = lambda: "https://provider.example/v1"
        orchestrator_module.get_data_sharing_consent = lambda url: consent
        orchestrator_module.set_data_sharing_consent = lambda value, url: remembered.append((value, url))
        self.dock.confirm_data_sharing = lambda endpoint: answer
        try:
            self.orchestrator.on_prompt("inspect the project")
        finally:
            (
                orchestrator_module._is_configured,
                orchestrator_module.get_api_url,
                orchestrator_module.get_data_sharing_consent,
                orchestrator_module.set_data_sharing_consent,
            ) = saved
        return remembered

    def test_first_send_to_a_remote_endpoint_asks_and_remembers_yes(self):
        remembered = self._with_remote_endpoint(consent=False, answer=True)
        self.assertIsNotNone(self.orchestrator.agent.started)
        self.assertEqual(remembered, [(True, "https://provider.example/v1")])

    def test_declined_confirmation_sends_nothing_and_stores_nothing(self):
        remembered = self._with_remote_endpoint(consent=False, answer=False)
        self.assertIsNone(self.orchestrator.agent.started)
        self.assertEqual(remembered, [])
        self.assertIn(notices.DATA_SHARING_DECLINED, self.dock.system)

    def test_a_remembered_endpoint_is_not_asked_again(self):
        asked = []
        self.dock.confirm_data_sharing = lambda endpoint: asked.append(endpoint) or True
        remembered = self._with_remote_endpoint(consent=True, answer=True)
        self.assertIsNotNone(self.orchestrator.agent.started)
        self.assertEqual(remembered, [])

    def test_applied_writes_reach_the_next_turn(self):
        self.orchestrator.on_prompt("построй буфер")
        self.orchestrator.on_applied([Result(payload={"result_layer_name": "буфер"})])
        self.orchestrator.on_prompt("а теперь покрась его")
        history = self.orchestrator.agent.started[1]
        self.assertIn("Done: 1 step applied", history[-1]["content"])
        self.assertIn("буфер", history[-1]["content"])

    def test_failed_writes_reach_the_next_turn(self):
        self.orchestrator.on_prompt("построй буфер")
        self.orchestrator.on_applied([Result(ok=False, payload={"error": "нет такого слоя"})])
        self.orchestrator.on_prompt("почини")
        self.assertIn("нет такого слоя", str(self.orchestrator.agent.started[1]))

    def test_destructive_steps_ask_an_extra_confirmation(self):
        from ai_agent.core.orchestrator import planning as module

        saved = module.get_tool_by_name

        class Destructive:
            def safety_for(self, params):
                return "destructive"

            def detail_call(self, params):
                return ""

        module.get_tool_by_name = lambda name: Destructive()
        self.orchestrator.agent.has_pending_writes = True
        self.orchestrator.agent.pending = [Call("delete_features")]
        self.dock.confirm_destructive = lambda lines, details="": False
        try:
            self.orchestrator.on_confirm_plan()
        finally:
            module.get_tool_by_name = saved
        self.assertFalse(getattr(self.orchestrator.agent, "confirmed", False))
        self.assertTrue(any("destructive" in text or "не применены" in text for text in self.dock.system))

    def test_accepted_destructive_steps_apply(self):
        from ai_agent.core.orchestrator import planning as module

        saved = module.get_tool_by_name

        class Destructive:
            def safety_for(self, params):
                return "destructive"

            def detail_call(self, params):
                return ""

        module.get_tool_by_name = lambda name: Destructive()
        self.orchestrator.agent.has_pending_writes = True
        self.orchestrator.agent.pending = [Call("delete_features")]
        self.dock.confirm_destructive = lambda lines, details="": True
        try:
            self.orchestrator.on_confirm_plan()
        finally:
            module.get_tool_by_name = saved
        self.assertTrue(self.orchestrator.agent.confirmed)

    def test_plain_writes_skip_the_extra_confirmation(self):
        self.orchestrator.agent.has_pending_writes = True
        self.orchestrator.agent.pending = [Call("set_symbol")]
        asked = []
        self.dock.confirm_destructive = lambda lines, details="": asked.append(lines) or True
        self.orchestrator.on_confirm_plan()
        self.assertEqual(asked, [])
        self.assertTrue(self.orchestrator.agent.confirmed)

    def test_apply_triggers_a_verification_run(self):
        self.orchestrator.on_prompt("сделай реки синими")
        self.orchestrator.on_applied([Result(name="set_symbol")])
        prompt, history = self.orchestrator.agent.verification_started
        self.assertIn("set_symbol: ok", prompt)
        self.assertIn("Verify", prompt)
        self.assertTrue(any("Done: 1 step applied" in item["content"] for item in history))

    def test_verification_starts_with_the_skills_of_the_applying_run(self):
        self.orchestrator.on_prompt("сделай реки синими")
        self.orchestrator.agent.loaded_skills = ["inspect", "style"]
        self.orchestrator.on_applied([Result(name="set_symbol")])
        self.assertEqual(self.orchestrator.agent.preload, ["inspect", "style"])

    def test_a_failed_run_keeps_the_partial_answer_and_offers_the_request_again(self):
        restored = []
        self.dock.keep_stream = lambda: "Half an answer"
        self.dock.restore_prompt = restored.append
        self.orchestrator.on_prompt("сделай реки синими")
        self.orchestrator.on_failed("HTTP 500")
        contents = [message["content"] for message in self.orchestrator.conversation.messages]
        self.assertIn("Half an answer", contents)
        self.assertEqual(restored, ["сделай реки синими"])

    def test_a_failed_run_ends_on_a_failure_card_not_a_note(self):
        from ai_agent.core.agent.run_failure import RUN_FAILURES
        from ai_agent.core.llm import failure_kinds

        cards = []
        self.dock.add_run_failure = lambda *args: cards.append(args) or 1
        self.orchestrator.on_prompt("сделай реки синими")
        self.orchestrator.agent.failure_kind = failure_kinds.BUSY
        self.orchestrator.on_failed("The API returned 429: overloaded")
        title, _detail, message, kind, fixed_in_settings, retryable = cards[0]
        self.assertEqual(title, RUN_FAILURES[failure_kinds.BUSY][0])
        self.assertEqual(
            (message, kind, fixed_in_settings, retryable),
            ("The API returned 429: overloaded", failure_kinds.BUSY, False, True),
        )
        self.assertFalse(any("429" in text for text in self.dock.system))
        self.assertEqual(self.orchestrator.iface.pushed, [], "a banner over the map would repeat the card")

    def test_a_failed_run_is_counted_by_its_exact_kind(self):
        cards = []
        usage = self.orchestrator.usage = mock.Mock()
        self.dock.add_run_failure = lambda *args: cards.append(args) or 1
        self.orchestrator.on_prompt("сделай реки синими")
        self.orchestrator.agent.failure_kind = "http_402"
        self.orchestrator.on_failed("The API returned 402: Insufficient credits")
        self.assertIn(("failures", "http_402"), [call.args for call in usage.note.call_args_list])
        self.assertEqual(cards[0][3], "other", "the card has no words of its own for a 402")

    def test_a_request_is_counted_from_its_start_to_its_outcome(self):
        usage = self.orchestrator.usage = mock.Mock()
        agent = self.orchestrator.agent
        agent.usage = {"prompt_tokens": 900, "completion_tokens": 100, "requests": 2}
        with mock.patch.object(orchestrator_module, "get_work_mode", return_value="auto"):
            self.orchestrator.on_prompt("сделай реки синими")
        session = self.orchestrator.conversation.session_identifier
        usage.run_started.assert_called_once_with("runs", session, "auto")
        self.orchestrator.on_busy(False)
        usage.note_busy.assert_called_once_with(False)
        agent.failure_kind = "timeout"
        self.orchestrator.on_failed("The model did not answer in time.")
        usage.run_ended.assert_called_once_with("failed", agent.usage)
        self.orchestrator.on_retry()
        usage.run_started.assert_called_with("retries")
        agent.ended_on_limit = True
        self.orchestrator.on_finished("Готово.")
        self.orchestrator.on_aborted()
        outcomes = [call.args[0] for call in usage.run_ended.call_args_list]
        self.assertEqual(outcomes, ["failed", "limit", "stopped"])

    def test_a_check_after_apply_is_counted_as_a_check(self):
        usage = self.orchestrator.usage = mock.Mock()
        self.orchestrator.on_prompt("сделай реки синими")
        self.orchestrator.on_applied([Result()])
        usage.note_apply.assert_called_once_with(self.orchestrator.conversation.session_identifier)
        usage.run_started.assert_called_with("checks")

    def test_a_failure_settings_must_fix_offers_retry_only_once_they_are_saved(self):
        from ai_agent.core.llm import failure_kinds

        cards, offers = [], []
        self.dock.add_run_failure = lambda *args: cards.append(args) or 1
        self.dock.offer_retry = lambda: offers.append(True)
        self.orchestrator.on_prompt("сделай реки синими")
        self.orchestrator.agent.failure_kind = failure_kinds.NOT_FOUND
        self.orchestrator.agent.overrides = {
            "url_override": "https://api.example.com/raw/v",
            "model_override": "deepseek",
        }
        self.orchestrator.on_failed('The API returned 404: {"detail":"Not Found"}')
        _title, detail, _message, _kind, fixed_in_settings, retryable = cards[0]
        self.assertIn("api.example.com/raw/v", detail, "the path is where the typo hides")
        self.assertIn("deepseek", detail)
        self.assertEqual((fixed_in_settings, retryable), (True, False), "the same request would fail the same way")
        self.orchestrator.on_settings_saved()
        self.assertEqual(offers, [True])

    def test_retry_sends_the_failed_request_again_without_repeating_it(self):
        self.orchestrator.on_prompt("сделай реки синими")
        self.orchestrator.on_failed("Could not reach http://localhost:9")
        users_before = [m for m in self.orchestrator.conversation.messages if m["role"] == "user"]
        self.assertEqual(self.orchestrator.conversation.messages[-1]["role"], "failure", "the failure was not kept")
        self.orchestrator.agent.started = None
        dropped = []
        self.dock.drop_failures = lambda: dropped.append(True)
        self.orchestrator.on_retry()
        self.assertEqual(dropped, [True], "the retried failure's card stays in the feed")
        roles = [m["role"] for m in self.orchestrator.conversation.messages]
        self.assertNotIn("failure", roles, "the retried failure would come back when the conversation reopens")
        prompt, history = self.orchestrator.agent.started
        self.assertEqual(prompt, "сделай реки синими")
        self.assertNotIn({"role": "user", "content": "сделай реки синими"}, history)
        users_after = [m for m in self.orchestrator.conversation.messages if m["role"] == "user"]
        self.assertEqual(users_after, users_before, "the request was written twice")

    def test_a_stopped_run_leaves_the_box_empty(self):
        restored = []
        self.dock.restore_prompt = restored.append
        self.orchestrator.on_prompt("сделай реки синими")
        self.orchestrator.on_aborted()
        self.assertEqual(restored, [])

    def test_failed_steps_reach_the_verification_prompt(self):
        self.orchestrator.on_prompt("сделай реки синими")
        self.orchestrator.on_applied([Result(ok=False, payload={"error": "no such layer"}, name="set_symbol")])
        prompt, _ = self.orchestrator.agent.verification_started
        self.assertIn("FAILED — no such layer", prompt)

    def test_verification_iterates_but_stops_at_the_cap(self):
        from ai_agent.core.agent.verification import MAX_VERIFICATION_ROUNDS

        self.orchestrator.on_prompt("сделай реки синими")
        self.orchestrator.agent.verification_round = MAX_VERIFICATION_ROUNDS
        self.orchestrator.on_applied([Result()])
        self.assertIsNone(self.orchestrator.agent.verification_started)

    def test_a_failed_fix_gets_another_verification_round(self):
        self.orchestrator.on_prompt("сделай реки синими")
        self.orchestrator.agent.verification_round = 1
        self.orchestrator.on_applied([Result(ok=False, payload={"error": "still wrong"})])
        self.assertIsNotNone(self.orchestrator.agent.verification_started)
        self.assertEqual(self.orchestrator.agent.verification_round, 2)

    def test_verification_respects_the_setting(self):
        from ai_agent.core.orchestrator import plans as module

        saved = module.get_verify_after_apply
        module.get_verify_after_apply = lambda: False
        try:
            self.orchestrator.on_prompt("сделай реки синими")
            self.orchestrator.on_applied([Result()])
        finally:
            module.get_verify_after_apply = saved
        self.assertIsNone(self.orchestrator.agent.verification_started)

    def test_steps_that_read_back_as_done_skip_the_model_check(self):
        from ai_agent.core.orchestrator import plans as module
        from ai_agent.core.orchestrator.notices import CHECKED_BY_READING

        saved = module.confirmed_by_reading
        module.confirmed_by_reading = lambda results: True
        try:
            self.orchestrator.on_prompt("переименуй слой")
            self.orchestrator.on_applied([Result(name="configure_layer")])
        finally:
            module.confirmed_by_reading = saved
        self.assertIsNone(self.orchestrator.agent.verification_started)
        self.assertIn(CHECKED_BY_READING, self.dock.system)

    def test_empty_apply_verifies_nothing(self):
        self.orchestrator.on_prompt("вопрос")
        self.orchestrator.on_applied([])
        self.assertIsNone(self.orchestrator.agent.verification_started)

    def test_stop_aborts_the_run(self):
        self.orchestrator.on_prompt("долгая задача")
        self.orchestrator.agent.is_running = True
        self.orchestrator.on_stop()
        self.assertEqual(self.orchestrator.agent.aborts, 1)

    def test_prompt_during_apply_is_refused_without_cancelling_or_starting(self):
        self.orchestrator.agent.is_applying = True
        self.orchestrator.agent.has_pending_writes = True

        self.orchestrator.on_prompt("start another run")

        self.assertIsNone(self.orchestrator.agent.started)
        self.assertFalse(getattr(self.orchestrator.agent, "cancelled", False))
        self.assertEqual(self.orchestrator.conversation.messages, [])
        self.assertIn(notices.SWITCH_WHILE_RUNNING, self.dock.system)

    def test_aborted_run_is_reported_and_unblocks_switching(self):
        self.orchestrator.on_prompt("долгая задача")
        self.orchestrator.agent.is_running = True
        self.orchestrator.on_stop()
        self.orchestrator.on_aborted()
        self.assertTrue(any("Run stopped" in text for text in self.dock.system))
        self.orchestrator.on_new_session()
        self.assertEqual(self.dock.replayed, [])

    def test_aborted_run_drops_the_plan_card(self):
        self.orchestrator._plan_message_id = 3
        self.orchestrator.on_aborted()
        self.assertIsNone(self.orchestrator._plan_message_id)

    def test_abort_while_applying_reports_that_completed_changes_remain(self):
        self.orchestrator.agent.is_applying = True
        self.orchestrator._plan_message_id = 3

        self.orchestrator.on_aborted()

        self.assertIn(notices.APPLY_STOPPED, self.dock.system)
        self.assertNotIn("were dropped", self.dock.system[-1])

    def test_question_asked_before_stop_stays_in_the_session(self):
        self.orchestrator.on_prompt("долгая задача")
        self.orchestrator.agent.is_running = True
        self.orchestrator.on_stop()
        self.orchestrator.on_aborted()
        self.assertEqual(self.orchestrator.conversation.messages[-1]["content"], "долгая задача")

    def test_shutdown_saves_the_session(self):
        self._ask("последний вопрос")
        self.orchestrator.shutdown()
        stored = self.store.recent(current_project_key())
        self.assertEqual(stored[0].messages[0]["content"], "последний вопрос")
        self.assertEqual(self.orchestrator.agent.stops, 1)


if __name__ == "__main__":
    unittest.main()


class PendingPlanTest(unittest.TestCase):
    def setUp(self):
        self.dock = PlanDock()
        self.orchestrator = CoreOrchestrator(Iface(), self.dock)
        self.orchestrator.agent = Agent()

    def _pending(self):
        self.orchestrator.on_confirm_needed([Call()], "")
        self.orchestrator.agent.has_pending_writes = True

    def test_a_new_message_cancels_the_pending_plan(self):
        self._pending()
        self.orchestrator.on_prompt("ты же уже снял?")
        self.assertTrue(self.orchestrator.agent.cancelled)

    def test_the_stale_card_is_marked_instead_of_staying_live(self):
        self._pending()
        self.orchestrator.on_prompt("ты же уже снял?")
        self.assertEqual(self.dock.cancelled_plans, [7])

    def test_the_user_is_told_the_plan_was_dropped(self):
        self._pending()
        self.orchestrator.on_prompt("ты же уже снял?")
        self.assertIn(notices.PLAN_DROPPED, self.dock.system)

    def test_the_new_run_still_starts(self):
        self._pending()
        self.orchestrator.on_prompt("ты же уже снял?")
        self.assertEqual(self.orchestrator.agent.started[0], "ты же уже снял?")

    def test_agreeing_in_words_applies_the_plan_on_the_screen(self):
        self._pending()
        with mock.patch.object(self.orchestrator, "on_confirm_plan") as confirmed:
            self.orchestrator.on_prompt("Yes, do it!")
        confirmed.assert_called_once_with()
        self.assertIsNone(self.orchestrator.agent.started)
        self.assertEqual(self.dock.cancelled_plans, [])
        self.assertEqual(self.orchestrator.conversation.messages[-1]["content"], "Yes, do it!")

    def test_agreement_with_a_change_or_a_question_is_a_new_request(self):
        for text in ("yes, but 300 m", "ok?", "do it for the roads", "...", "no"):
            self.assertFalse(is_go_ahead(text), text)

    def test_agreeing_with_nothing_to_apply_is_a_request(self):
        self.orchestrator.on_prompt("ok")
        self.assertEqual(self.orchestrator.agent.started[0], "ok")

    def test_nothing_is_cancelled_when_no_plan_is_pending(self):
        self.orchestrator.on_prompt("сколько слоёв?")
        self.assertFalse(getattr(self.orchestrator.agent, "cancelled", False))
        self.assertEqual(self.dock.cancelled_plans, [])

    def test_a_running_agent_is_still_interjected_not_cancelled(self):
        self._pending()
        self.orchestrator.agent.is_running = True
        self.orchestrator.agent.interject = lambda text: True
        self.orchestrator.on_prompt("подожди")
        self.assertFalse(getattr(self.orchestrator.agent, "cancelled", False))


class PlanCardLinesTest(unittest.TestCase):
    def setUp(self):
        self.dock = PlanDock()
        self.orchestrator = CoreOrchestrator(Iface(), self.dock)
        self.orchestrator.agent = Agent()

    def test_the_step_text_carries_no_number_of_its_own(self):
        self.orchestrator.on_confirm_needed([Call(), Call("set_labels")], "")
        for line in self.dock.plan_lines:
            self.assertFalse(line.lstrip().startswith("1."))
            self.assertFalse(line.lstrip().startswith("2."))

    def test_every_call_still_gets_a_line(self):
        self.orchestrator.on_confirm_needed([Call(), Call("set_labels"), Call("add_basemap")], "")
        self.assertEqual(len(self.dock.plan_lines), 3)

    def test_an_ordinary_step_leaves_undo_to_the_card(self):
        line = self.orchestrator._plan_line(Call("set_symbol"))
        self.assertNotIn(" · ", line)

    def test_plan_warns_that_external_outputs_are_not_undone(self):
        line = self.orchestrator._plan_line(Call("export_layout"))
        self.assertIn("outside the project", line)

    def test_plan_marks_arbitrary_python_as_potentially_irreversible(self):
        line = self.orchestrator._plan_line(Call("run_python"))
        self.assertIn("irreversible", line)


class AskUserFlowTest(unittest.TestCase):
    def setUp(self):
        self.dock = PlanDock()
        self.orchestrator = CoreOrchestrator(Iface(), self.dock)
        self.orchestrator.agent = Agent()

    def test_the_question_lands_in_the_chat_with_a_hint(self):
        self.orchestrator.on_question_asked("Какой из двух слоёв дорог брать?")
        self.assertIn(notices.AWAITING_ANSWER, self.dock.system)
        self.assertEqual(self.orchestrator.conversation.messages[-1]["content"], "Какой из двух слоёв дорог брать?")

    def test_offered_answers_become_a_card_and_stay_in_the_session(self):
        shown = []
        self.dock.add_question = lambda question, options: shown.append((question, options)) or 0
        self.orchestrator.agent.question_options = ["roads_2024", "roads_old"]
        self.orchestrator.on_question_asked("Which roads layer?")
        self.assertEqual(shown, [("Which roads layer?", ["roads_2024", "roads_old"])])
        self.assertNotIn(notices.AWAITING_ANSWER, self.dock.system)
        self.assertEqual(
            self.orchestrator.conversation.messages[-1]["content"], "Which roads layer?\n\n- roads_2024\n- roads_old"
        )

    def test_the_next_message_is_routed_as_the_answer(self):
        self.orchestrator.agent.is_awaiting_answer = True
        self.orchestrator.on_prompt("бери layer_roads_2024")
        self.assertEqual(self.orchestrator.agent.answered, "бери layer_roads_2024")
        self.assertIsNone(self.orchestrator.agent.started)

    def test_an_answer_does_not_drop_the_queued_plan(self):
        self.orchestrator.agent.is_awaiting_answer = True
        self.orchestrator.agent.has_pending_writes = True
        self.orchestrator.on_prompt("бери первый")
        self.assertFalse(getattr(self.orchestrator.agent, "cancelled", False))

    def test_without_a_question_the_message_starts_a_run_as_before(self):
        self.orchestrator.on_prompt("сколько слоёв?")
        self.assertEqual(self.orchestrator.agent.started[0], "сколько слоёв?")
        self.assertIsNone(self.orchestrator.agent.answered)


class PreambleFlowTest(unittest.TestCase):
    def setUp(self):
        self.dock = PlanDock()
        self.orchestrator = CoreOrchestrator(Iface(), self.dock)
        self.orchestrator.agent = Agent()

    def test_the_preamble_is_saved_like_any_answer(self):
        self.orchestrator.on_preamble("Сейчас скачаю кафе.")
        self.assertEqual(self.orchestrator.conversation.messages[-1]["content"], "Сейчас скачаю кафе.")
        self.assertEqual(self.orchestrator.conversation.messages[-1]["role"], "assistant")


class StageAppliedTest(unittest.TestCase):
    def setUp(self):
        self.dock = PlanDock()
        self.orchestrator = CoreOrchestrator(Iface(), self.dock)
        self.orchestrator.agent = Agent()

    def test_a_staged_apply_settles_its_card(self):
        self.orchestrator.on_confirm_needed([Call()], "")
        self.orchestrator.on_stage_applied([Result()])
        self.assertEqual(self.dock.completed_plans, [7])
        self.assertIsNone(self.orchestrator._plan_message_id)

    def test_without_a_card_nothing_is_marked(self):
        self.orchestrator.on_stage_applied([Result()])
        self.assertEqual(self.dock.completed_plans, [])

    def test_a_failed_stage_marks_the_card_failed(self):
        self.orchestrator.on_confirm_needed([Call()], "")
        self.orchestrator.on_stage_applied([Result(ok=False, payload={"error": "snapshot failed"})])
        self.assertEqual(self.dock.failed_plans, [7])

    def test_interrupted_mixed_batch_surfaces_partial_success_without_verification(self):
        self.orchestrator.agent.is_applying = True
        self.orchestrator._apply_scope = (
            self.orchestrator.conversation.project_key,
            self.orchestrator.conversation.session_identifier,
        )
        self.orchestrator.on_confirm_needed([Call("set_symbol"), Call("fetch_url")], "")
        self.orchestrator.on_aborted()
        results = [
            Result(ok=True, payload={"result_layer_name": "styled roads"}, name="set_symbol"),
            Result(ok=False, payload={"error": "request cancelled"}, name="fetch_url"),
        ]

        self.orchestrator.on_apply_interrupted(results)

        self.assertEqual(self.dock.failed_plans, [7])
        messages = [item["content"] for item in self.orchestrator.conversation.messages]
        self.assertTrue(any("Stopped after 1 completed step" in text for text in messages))
        self.assertTrue(any("pending steps were cancelled" in text for text in messages))
        self.assertIsNone(self.orchestrator.agent.verification_started)


class FailedApplySettlesTest(unittest.TestCase):
    def test_a_failed_apply_marks_the_card_instead_of_leaving_it_live(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        dock = PlanDock()
        orchestrator = CoreOrchestrator(Iface(), dock)
        orchestrator.conversation = ConversationState(store=SessionStore(root))
        orchestrator.agent = Agent()
        orchestrator.on_confirm_needed([Call()], "")
        orchestrator.on_applied([Result(ok=False, payload={"error": "boom"})])
        self.assertEqual(dock.failed_plans, [7])
        self.assertEqual(dock.completed_plans, [])
        self.assertIsNone(orchestrator._plan_message_id)


class StepDock(PlanDock):
    def __init__(self):
        super().__init__()
        self.steps = []
        self.tool_rows = []

    def mark_plan_step(self, message_id, index, state, note=""):
        self.steps.append((index, state, note))

    def add_tool_message(self, text):
        self.tool_rows.append(text)
        return len(self.tool_rows)


class PlanProgressTest(unittest.TestCase):
    def setUp(self):
        self.dock = StepDock()
        self.orchestrator = CoreOrchestrator(Iface(), self.dock)
        self.orchestrator.agent = Agent()
        self.orchestrator.on_confirm_needed([Call("download_osm"), Call("set_symbol")], "")

    def test_applying_steps_light_up_in_the_card_with_the_plain_reason(self):
        self.orchestrator.agent.is_applying = True
        self.orchestrator.on_tool_started("Downloading roads")
        self.orchestrator.on_tool_finished("download_osm", False, "The service did not answer in time.")
        self.assertEqual(self.dock.tool_rows, [])
        self.assertEqual(
            self.dock.steps,
            [(0, notices.STEP_RUNNING, ""), (0, notices.STEP_FAILED, "The service did not answer in time.")],
        )
        self.orchestrator.agent.is_applying = False
        gateway = "Could not fetch data from Overpass: server replied: Gateway Timeout."
        self.orchestrator.on_applied(
            [Result(ok=False, payload={"error": gateway}), Result(ok=False, payload={"status": "skipped"})]
        )
        self.assertIn((1, notices.STEP_SKIPPED, ""), self.dock.steps)
        self.assertNotIn(gateway, " ".join(self.dock.system))

    def test_reads_outside_an_apply_still_become_feed_rows(self):
        self.orchestrator.agent.is_applying = False
        self.orchestrator.on_tool_started("Reading layer roads")
        self.assertEqual(self.dock.tool_rows, ["Reading layer roads"])

    def test_a_failed_call_is_counted_as_a_call_and_as_an_error(self):
        noted = []
        self.orchestrator.usage = SimpleNamespace(note=lambda kind, name="": noted.append((kind, name)))
        self.orchestrator.on_tool_finished("describe_layer", True, "")
        self.orchestrator.agent.last_tool_error = "Could not fetch data from Overpass: Gateway Timeout."
        self.orchestrator.on_tool_finished("download_osm", False, "The service did not answer in time.")
        self.assertEqual(
            noted,
            [
                ("tools", "describe_layer"),
                ("tools", "download_osm"),
                ("tool_errors", "download_osm"),
                ("tool_reasons", "download_osm/timeout"),
            ],
        )

    def test_a_step_skipped_after_a_failure_or_stopped_is_not_a_call_of_its_tool(self):
        noted = []
        self.orchestrator.usage = SimpleNamespace(note=lambda kind, name="": noted.append((kind, name)))
        for error in ("Not run because the earlier planned step 'run_processing' failed.", "The run was stopped."):
            self.orchestrator.agent.last_tool_error = error
            self.orchestrator.on_tool_finished("set_symbol", False, "")
        self.assertEqual(noted, [])


class FailureWordsTest(unittest.TestCase):
    def test_network_failures_read_as_plain_sentences(self):
        from ai_agent.core.agent import failures

        cases = {
            "Error transferring https://overpass-api.de - server replied: Gateway Timeout": failures.BUSY,
            "server replied: Too Many Requests": failures.RATE_LIMITED,
            "Host overpass-api.de not found": failures.OFFLINE,
            "server replied: Forbidden": failures.DENIED,
            "server replied: Internal Server Error": failures.SERVER_DOWN,
            "Layer 'roads' not found. Available: rivers": failures.GENERIC,
            "": failures.GENERIC,
        }
        for error, sentence in cases.items():
            self.assertEqual(failures.explain_failure(error), sentence, error)


class AttachDockTest(unittest.TestCase):
    def test_a_rebuilt_dock_gets_the_conversation_and_the_idle_check_sees_work(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        orchestrator = CoreOrchestrator(Iface(), Dock())
        orchestrator.conversation = ConversationState(store=SessionStore(root))
        orchestrator.agent = Agent()
        orchestrator.conversation.add("user", "сколько слоёв?")
        self.assertTrue(orchestrator.is_idle)
        fresh = Dock()
        orchestrator.attach_dock(fresh)
        self.assertIs(orchestrator.dock_widget, fresh)
        self.assertIs(orchestrator.compaction._dock, fresh)
        self.assertEqual([message["content"] for message in fresh.replayed], ["сколько слоёв?"])
        orchestrator.agent.is_running = True
        self.assertFalse(orchestrator.is_idle)

    def test_streams_and_busy_follow_the_rebuilt_dock(self):
        orchestrator = CoreOrchestrator(Iface(), Dock())
        seen = []

        class Recorder(Dock):
            def set_busy(self, busy):
                seen.append(("busy", busy))

            def add_stream_chunk(self, text):
                seen.append(("answer", text))

            def add_thinking_chunk(self, text):
                seen.append(("thinking", text))

        orchestrator.attach_dock(Recorder())
        orchestrator.on_busy(True)
        orchestrator.on_answer_chunk("Hel")
        orchestrator.on_thinking_chunk("hmm")
        self.assertEqual(seen, [("busy", True), ("answer", "Hel"), ("thinking", "hmm")])


class PlanUndoTest(unittest.TestCase):
    def setUp(self):
        from unittest import mock

        from ai_agent.core.orchestrator import plans as plans_module
        from ai_agent.core.orchestrator import rewind as rewind_module

        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.dock = PlanDock()
        self.orchestrator = CoreOrchestrator(Iface(), self.dock)
        self.orchestrator.conversation = ConversationState(store=SessionStore(self.root))
        self.orchestrator.agent = Agent()
        self.orchestrator.conversation.add("user", "покрась районы")
        self.snapshots = ["/tmp/before.qgz"]
        for module in (plans_module, rewind_module):
            patcher = mock.patch.object(module, "last_snapshot", side_effect=lambda: self.snapshots[-1])
            patcher.start()
            self.addCleanup(patcher.stop)
        self.restored = []
        self.dropped = []
        for name, value in (
            ("snapshot_exists", lambda path: path in self.snapshots),
            ("restore_snapshot", lambda path: self.restored.append(path) or {}),
            ("drop_snapshot", self.dropped.append),
        ):
            patcher = mock.patch.object(rewind_module, name, side_effect=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _apply(self):
        self.orchestrator.on_confirm_needed([Call()], "")
        self.orchestrator._note_apply_start()
        self.snapshots.append("/tmp/after-plan.qgz")
        self.orchestrator.on_applied([Result(ok=True)])

    def test_an_applied_plan_can_be_undone_from_its_card(self):
        self._apply()
        self.assertTrue(self.dock.undoable)
        self.orchestrator.on_undo_plan(7)
        self.assertEqual(self.restored, ["/tmp/after-plan.qgz"])
        self.assertEqual(self.dock.undone_plans, [7])
        self.assertIn("undone", self.orchestrator.conversation.messages[-1]["content"])

    def test_plans_are_counted_as_shown_cancelled_and_undone(self):
        usage = self.orchestrator.usage = mock.Mock()
        self._apply()
        self.orchestrator.on_undo_plan(7)
        self.orchestrator.on_confirm_needed([Call()], "", applies_itself=True)
        self.orchestrator.on_confirm_needed([Call()], "")
        self.orchestrator.on_cancel_plan()
        plans = [call.args[1] for call in usage.note.call_args_list if call.args[0] == "plans"]
        self.assertEqual(plans, ["shown", "undone", "auto", "shown", "cancelled"])
        self.assertEqual(usage.run_ended.call_args.args[0], "answered", "a run that offers a plan ends well")

    def test_a_vanished_snapshot_says_so(self):
        self._apply()
        self.snapshots.remove("/tmp/after-plan.qgz")
        self.orchestrator.on_undo_plan(7)
        self.assertEqual(self.restored, [])
        self.assertTrue(any("can no longer be undone" in text for text in self.dock.system))

    def test_nothing_is_undone_while_the_agent_works(self):
        self._apply()
        self.orchestrator.agent.is_running = True
        self.orchestrator.on_undo_plan(7)
        self.assertEqual(self.restored, [])
        self.assertIn(notices.SWITCH_WHILE_RUNNING, self.dock.system)

    def _apply_as(self, plan_id, snapshot):
        self.dock.add_plan_message = lambda lines, applies_itself=False, layer="": plan_id
        self.orchestrator.on_confirm_needed([Call()], "")
        self.orchestrator._note_apply_start()
        self.snapshots.append(snapshot)
        self.orchestrator.on_applied([Result(ok=True)])

    def test_undoing_an_earlier_plan_takes_back_the_later_ones_too(self):
        self._apply_as(1, "/tmp/before-a.qgz")
        self.orchestrator.conversation.add("assistant", "Готово.")
        self.orchestrator.conversation.add("user", "и реки")
        self._apply_as(2, "/tmp/before-b.qgz")
        self.orchestrator.on_undo_plan(1)
        self.assertEqual(self.restored, ["/tmp/before-a.qgz"])
        self.assertEqual(sorted(self.dock.undone_plans), [1, 2])
        self.assertEqual(self.dropped, ["/tmp/before-b.qgz"])

    def test_undoing_a_later_stage_of_one_run_keeps_the_earlier_stage(self):
        self._apply_as(1, "/tmp/before-a.qgz")
        self._apply_as(2, "/tmp/before-b.qgz")
        self.orchestrator.on_undo_plan(2)
        self.assertEqual(self.dock.undone_plans, [2])
        self.assertEqual(self.dropped, [])
        self.orchestrator.on_undo_plan(1)
        self.assertEqual(self.restored, ["/tmp/before-b.qgz", "/tmp/before-a.qgz"])
        self.assertEqual(self.dock.undone_plans, [2, 1])

    def test_an_apply_without_a_snapshot_offers_no_undo(self):
        self.orchestrator.on_confirm_needed([Call()], "")
        self.orchestrator._note_apply_start()
        self.orchestrator.on_applied([Result(ok=True)])
        self.assertFalse(self.dock.undoable)

    def test_a_failed_undo_says_why_and_keeps_the_plan_undoable(self):
        errors = []
        self.dock.add_error_message = errors.append
        self._apply()
        refusal = ValueError("QGIS has an active edit buffer on: districts.")
        with mock.patch.object(rewind_module, "restore_snapshot", side_effect=refusal):
            self.orchestrator.on_undo_plan(7)
        self.assertEqual(errors, ["Could not restore the project: QGIS has an active edit buffer on: districts."])
        self.assertEqual(self.dock.undone_plans, [])
        self.assertNotIn("undone", self.orchestrator.conversation.messages[-1]["content"])
        self.orchestrator.on_undo_plan(7)
        self.assertEqual(self.restored, ["/tmp/after-plan.qgz"], "the plan could not be undone once the edits ended")

    def test_a_plan_applied_before_any_message_is_still_undone_from_its_card(self):
        self.orchestrator.conversation.start_new()
        self._apply()
        self.assertEqual(self.orchestrator._checkpoints, [])
        self.orchestrator.on_undo_plan(7)
        self.assertEqual(self.restored, ["/tmp/after-plan.qgz"])
        self.assertEqual(self.dock.undone_plans, [7])


class OutcomeDock(PlanDock):
    def __init__(self):
        super().__init__()
        self.outcomes = []
        self.summaries = []

    def show_outcome(self, kind, summary=""):
        self.outcomes.append(kind)
        self.summaries.append(summary)


class AppliedVisualTest(unittest.TestCase):
    def test_a_restyled_layers_legend_follows_the_outcome_and_is_kept(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        dock = PlanDock()
        drawn = []
        dock.add_visual = lambda spec: drawn.append(("visual", spec)) or 1
        dock.add_result_message = lambda text: drawn.append(("result", text)) or 1
        orchestrator = CoreOrchestrator(Iface(), dock)
        orchestrator.conversation = ConversationState(store=SessionStore(root))
        orchestrator.agent = Agent()
        orchestrator._maybe_verify = lambda results: None
        legend = {"type": "legend", "title": "districts", "kind": "ranges", "items": [], "more": 0}
        styled = Result(ok=True)
        styled.visual = legend
        orchestrator.on_confirm_needed([Call()], "")
        orchestrator.on_applied([styled])
        self.assertEqual([kind for kind, _ in drawn], ["result", "visual"])
        kept = [entry for entry in orchestrator.conversation.replayable() if "visual" in entry]
        self.assertEqual(kept[0]["visual"], legend)


class StatusOutcomeTest(unittest.TestCase):
    def setUp(self):
        self.dock = OutcomeDock()
        self.orchestrator = CoreOrchestrator(Iface(), self.dock)
        self.orchestrator.agent = Agent()

    def test_a_question_waits_for_the_user(self):
        self.orchestrator.on_question_asked("Which roads layer?")
        self.assertEqual(self.dock.outcomes, [notices.STATUS_WAITING])

    def test_an_answer_is_done(self):
        self.orchestrator.on_finished("Three layers.")
        self.assertEqual(self.dock.outcomes, [notices.STATUS_DONE])

    def test_a_failed_run_ends_on_its_card_not_the_line_and_a_stop_hides_the_line(self):
        self.orchestrator.on_failed("HTTP 500")
        self.assertEqual(self.dock.outcomes, [], "the failure card is the outcome; the line would repeat it")
        self.orchestrator.on_aborted()
        self.assertEqual(self.dock.outcomes, [notices.STATUS_HIDDEN])

    def test_a_done_request_says_what_its_apply_changed_through_the_check(self):
        self.orchestrator.on_confirm_needed([Call()], "")
        applied = Result(name="set_graduated")
        applied.call.arguments = {"layer_name": "districts"}
        self.orchestrator.on_applied([applied])
        self.orchestrator.on_finished("Checked: the districts are graduated.")
        self.assertEqual(self.dock.outcomes[-2:], [notices.STATUS_DONE, notices.STATUS_DONE])
        self.assertEqual(self.dock.summaries[-1], "Layer “districts” redrawn", "the check's answer lost the summary")
        self.orchestrator.on_prompt("And now?")
        self.orchestrator.on_finished("Nothing else to do.")
        self.assertEqual(self.dock.summaries[-1], "", "a new request kept the last apply's summary")

    def test_a_retry_the_loop_announces_reaches_the_status_line(self):
        retries = []
        self.dock.show_retry = lambda *args: retries.append(args)
        orchestrator = CoreOrchestrator(Iface(), self.dock)
        orchestrator.agent.retrying.emit(RetryNotice(14.0, 2, 5, True))
        self.assertEqual(retries, [(14.0, 2, 5, True)])

    def test_a_plan_card_takes_over_and_its_apply_reports(self):
        self.orchestrator.on_confirm_needed([Call()], "")
        self.orchestrator.on_applied([Result(ok=False, payload={"error": "boom"})])
        self.assertEqual(self.dock.outcomes, [notices.STATUS_HIDDEN, notices.STATUS_FAILED])


class ChromeDock(PlanDock):
    def __init__(self):
        super().__init__()
        self.mention = ""
        self.titles = []
        self.saved_notes = 0
        self.active_layers = []

    def context_mention(self):
        return self.mention

    def set_conversation_title(self, title):
        self.titles.append(title)

    def note_conversation_saved(self):
        self.saved_notes += 1

    def set_active_layer(self, name, detail=""):
        self.active_layers.append((name, detail))


class ChromeFlowTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.dock = ChromeDock()
        self.orchestrator = CoreOrchestrator(Iface(), self.dock)
        self.orchestrator.conversation = ConversationState(store=SessionStore(self.root))
        self.orchestrator.agent = Agent()
        self.orchestrator._confirm_first_send = lambda *endpoint: True

    def test_the_chip_names_the_active_layer_in_a_new_request(self):
        self.dock.mention = "@districts"
        self.orchestrator.on_prompt("colour by population")
        self.assertEqual(self.orchestrator.agent.started[0], "colour by population @districts")

    def test_a_request_that_names_the_layer_is_left_as_it_is(self):
        self.dock.mention = "@districts"
        self.orchestrator.on_prompt("colour @districts by population")
        self.assertEqual(self.orchestrator.agent.started[0], "colour @districts by population")

    def test_an_answer_to_a_question_carries_no_mention(self):
        self.dock.mention = "@districts"
        self.orchestrator.agent.is_awaiting_answer = True
        self.orchestrator.on_prompt("pop2020")
        self.assertEqual(self.orchestrator.agent.answered, "pop2020")

    def test_the_first_message_titles_the_conversation(self):
        self.orchestrator.on_prompt("Which layers are there?")
        self.assertEqual(self.dock.titles[-1], "Which layers are there?")

    def test_a_new_conversation_after_a_real_one_leaves_a_note(self):
        self.orchestrator.on_new_session()
        self.assertEqual(self.dock.saved_notes, 0, "an empty conversation leaves nothing behind")
        self.orchestrator.conversation.add("user", "hello")
        self.orchestrator.on_new_session()
        self.assertEqual(self.dock.saved_notes, 1)
        self.assertEqual(self.dock.titles[-1], "")

    def test_renaming_the_open_conversation_retitles_the_panel(self):
        self.orchestrator.conversation.add("user", "hello")
        self.orchestrator.on_session_renamed(self.orchestrator.conversation.session_identifier, "Greeting")
        self.assertEqual(self.dock.titles[-1], "Greeting")

    def test_the_chip_follows_the_active_layer(self):
        from ai_agent.core.orchestrator import presentation

        class Layer(presentation.QgsVectorLayer):
            def name(self):
                return "districts"

            def providerType(self):
                return "ogr"

            def featureCount(self):
                return 12

        self.orchestrator.iface = SimpleNamespace(activeLayer=lambda: Layer())
        self.orchestrator.on_active_layer_changed()
        self.assertEqual(self.dock.active_layers[-1][0], "districts")
        self.assertIn("12", self.dock.active_layers[-1][1])
        self.orchestrator.iface = SimpleNamespace(activeLayer=lambda: None)
        self.orchestrator.on_busy(False)
        self.assertEqual(self.dock.active_layers[-1], ("", ""))


class StepDockWithMarks(PlanDock):
    def __init__(self):
        super().__init__()
        self.marked = []
        self.next_id = 0

    def add_tool_message(self, text):
        self.next_id += 1
        return self.next_id

    def mark_tool_done(self, message_id, ok=True, note=""):
        self.marked.append((message_id, ok))


class KeptTurnTest(unittest.TestCase):
    def setUp(self):
        from ai_agent.core.state.trace import TRACE_ROLE

        self.trace_role = TRACE_ROLE
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.dock = StepDockWithMarks()
        self.orchestrator = CoreOrchestrator(Iface(), self.dock)
        self.orchestrator.conversation = ConversationState(store=SessionStore(self.root))
        self.orchestrator.agent = Agent()

    def test_a_loaded_skill_is_settled_at_once_instead_of_pulsing_forever(self):
        self.orchestrator.on_skill_loaded("project")
        self.assertEqual(self.dock.marked, [(1, True)])

    def test_steps_and_reasoning_are_kept_before_the_answer(self):
        self.orchestrator.conversation.add("user", "Which layers?")
        self.orchestrator.on_thinking_chunk("Let me look.")
        self.orchestrator.on_skill_loaded("inspect")
        self.orchestrator.on_tool_started(summary_of("Reading the project"))
        self.orchestrator.on_tool_finished("describe_project", True, "3 layers")
        self.orchestrator.on_finished("Three layers.")
        messages = self.orchestrator.conversation.messages
        self.assertEqual([message["role"] for message in messages], ["user", self.trace_role, "assistant"])
        steps = self.orchestrator.conversation.replayable()[1]["trace"]["steps"]
        self.assertEqual([step["kind"] for step in steps], ["thought", "call", "call"])
        self.assertEqual((steps[2]["ok"], steps[2]["note"]), (True, "3 layers"))

    def test_a_plan_card_is_kept_and_settled_when_applied(self):
        from ai_agent.core.state.trace import APPLIED, CANCELLED

        self.orchestrator.conversation.add("user", "Colour the rivers")
        self.orchestrator.on_confirm_needed([Call()], "")
        self.orchestrator.on_applied([Result(ok=True)])
        plan = next(entry["plan"] for entry in self.orchestrator.conversation.replayable() if "plan" in entry)
        self.assertEqual((plan["state"], plan["marks"]), (APPLIED, [["done", ""]]))
        self.assertTrue(plan["at"])
        self.orchestrator.on_confirm_needed([Call()], "")
        self.orchestrator.on_cancel_plan()
        plans = [entry["plan"] for entry in self.orchestrator.conversation.replayable() if "plan" in entry]
        self.assertEqual(plans[-1]["state"], CANCELLED)

    def test_an_answer_picked_from_the_offered_ones_is_flagged(self):
        self.orchestrator.agent.question_options = ["pop2020 — the newest count", "name"]
        self.orchestrator._confirm_first_send = lambda *endpoint: True
        for answer, picked in (("pop2020", True), ("name", True), ("something else", False)):
            self.orchestrator.agent.is_awaiting_answer = True
            self.orchestrator.on_prompt(answer)
            self.assertEqual(bool(self.orchestrator.conversation.messages[-1].get("chosen")), picked)


class LongStepProgressTest(unittest.TestCase):
    def test_a_long_step_reports_on_its_plan_line(self):
        dock = PlanDock()
        orchestrator = CoreOrchestrator(Iface(), dock)
        orchestrator.agent = Agent()
        orchestrator.on_confirm_needed([Call()], "")
        orchestrator.agent.is_applying = True
        orchestrator.on_tool_progressed(10.0)
        self.assertEqual(dock.progress, [], "no step is running yet")
        orchestrator.on_tool_started("Buffering")
        orchestrator.on_tool_progressed(64.0)
        self.assertEqual(dock.progress, [(7, 0, 64.0)])


class PlanRestoreTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.dock = PlanDock()
        self.orchestrator = CoreOrchestrator(Iface(), self.dock)
        self.orchestrator.conversation = ConversationState(store=SessionStore(self.root))
        self.orchestrator.agent = Agent()
        layered = Call()
        layered.arguments = {"layer_name": "Districts"}
        self.orchestrator.on_confirm_needed([layered], "")
        self.orchestrator.agent.has_pending_writes = True

    def _plan_state(self):
        plans = [entry["plan"] for entry in self.orchestrator.conversation.replayable() if "plan" in entry]
        return plans[-1]["state"]

    def test_the_card_names_the_layer_its_steps_work_on(self):
        self.assertEqual(self.dock.plan_layer, "Districts")
        plans = [entry["plan"] for entry in self.orchestrator.conversation.replayable() if "plan" in entry]
        self.assertEqual(plans[-1]["layer"], "Districts")

    def test_a_cancelled_plan_is_offered_back_and_restored(self):
        from ai_agent.core.state.trace import CANCELLED, PENDING

        self.orchestrator.on_cancel_plan()
        self.assertEqual((self.dock.cancelled_plans, self.dock.restorable), ([7], [True]))
        self.assertEqual(self._plan_state(), CANCELLED)
        self.orchestrator.on_restore_plan(7)
        self.assertEqual(self.dock.restored_plans, [7])
        self.assertTrue(self.orchestrator.agent.has_pending_writes)
        self.assertEqual(self._plan_state(), PENDING)
        self.orchestrator.on_confirm_plan()
        self.assertTrue(self.orchestrator.agent.confirmed)

    def test_a_new_request_takes_the_offer_back(self):
        self.orchestrator.on_cancel_plan()
        self.orchestrator.on_prompt("Now label them")
        self.assertEqual(self.dock.forgotten_restores, [7])
        self.orchestrator.on_restore_plan(7)
        self.assertEqual(self.dock.restored_plans, [])
        self.assertIn(notices.PLAN_GONE, self.dock.system)


def summary_of(text):
    from ai_agent.qgis_tools.call_summary import CallSummary

    return CallSummary.marking(text, {})


class ConversationNotSavedTest(unittest.TestCase):
    def test_a_failed_save_is_said_once_a_session(self):
        from ai_agent.core.orchestrator.notices import NOT_SAVED

        dock = Dock()
        orchestrator = CoreOrchestrator(Iface(), dock)
        self.assertEqual(orchestrator.conversation._store.on_failure, orchestrator._on_save_failed)
        orchestrator._on_save_failed("No space left on device")
        orchestrator._on_save_failed("No space left on device")
        self.assertEqual(dock.system.count(NOT_SAVED.format("No space left on device")), 1)
