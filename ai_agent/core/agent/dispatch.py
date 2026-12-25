from typing import TYPE_CHECKING, Any

from qgis.core import Qgis, QgsMessageLog
from qgis.PyQt.QtCore import pyqtSignal

from ai_agent.core.agent import notices
from ai_agent.core.agent.batch import WriteBatch
from ai_agent.core.agent.executor import ToolExecutor
from ai_agent.core.agent.failures import outcome_note
from ai_agent.core.agent.prompts import (
    APPLY_NOW_TOOL,
    ASK_USER_TOOL,
    LOAD_SKILL_TOOL,
    MAX_QUESTION_OPTIONS,
    UPDATE_PLAN_TOOL,
)
from ai_agent.core.agent.request import detect_images_unsupported
from ai_agent.core.agent.skills import load_skill
from ai_agent.core.agent.task_layers import TaskLayers
from ai_agent.core.agent.transcript import QUEUED_STATUS, ToolResult
from ai_agent.core.llm.turns import ToolCall
from ai_agent.qgis_tools.base import SAFETY_READ
from ai_agent.qgis_tools.registry import (
    get_tool_by_name,
    summarize_tool_call,
    validate_tool_arguments,
)
from ai_agent.skills.registry import SKILL_REGISTRY

LOG_TAG = "AI Agent"
MAX_OPTION_CHARS = 120
DUPLICATE_NOTE = "An identical call is already queued; it was not added again."
PLAN_MODE_REFUSAL = "Plan mode is on: {tool} would change the project, so it was not run. Put the step in your plan."
SKILL_OFF = (
    "The user switched the '{skill}' skill off in Settings, so {tool} was not run. "
    "Do the task another way, or tell the user it needs that skill."
)
NO_IMAGE_INPUT = (
    "{tool} returns only an image, and this model does not accept image input. "
    "Check the result with the read tools of the skills you used instead."
)


class DispatchMixin:
    # The English text behind the newest tool_finished: the signal itself carries the translated line.
    last_tool_error = ""

    if TYPE_CHECKING:
        _executor: ToolExecutor
        _batch: WriteBatch
        _overrides: dict[str, Any]
        _loaded_skills: list[str]
        _planning: bool
        _is_verification: bool
        _task_layers: TaskLayers
        _staged: bool
        _stage_call: ToolCall | None
        _question: str
        _question_options: list[str]
        _plan_steps: list[str]
        _plan_done: int
        tool_started: pyqtSignal
        tool_finished: pyqtSignal
        tool_queued: pyqtSignal
        tool_rejected: pyqtSignal
        skill_loaded: pyqtSignal
        visual_ready: pyqtSignal
        plan_changed: pyqtSignal

    def _dispatch(self, call: ToolCall) -> ToolResult:
        try:
            validate_tool_arguments(call.name, call.arguments)
            return self._dispatch_call(call)
        except Exception as err:
            tool = get_tool_by_name(call.name)
            self.tool_rejected.emit(summarize_tool_call(call.name, call.arguments))
            QgsMessageLog.logMessage(
                f"Step {call.name} [{call.id}] rejected ({type(err).__name__}).",
                LOG_TAG,
                Qgis.MessageLevel.Warning,
            )
            return ToolResult.failure(call, str(err), tool.egress if tool is not None else "metadata")

    def _dispatch_call(self, call: ToolCall) -> ToolResult:
        if call.name == LOAD_SKILL_TOOL:
            return self._load_skill(call)
        if call.name == UPDATE_PLAN_TOOL:
            return self._update_plan(call)
        if call.name == APPLY_NOW_TOOL:
            return self._request_stage(call)
        if call.name == ASK_USER_TOOL:
            return self._take_question(call)
        tool = get_tool_by_name(call.name)
        if tool is None:
            return self._run_now(call)
        if SKILL_REGISTRY.is_disabled(tool.skill):
            return ToolResult.failure(call, SKILL_OFF.format(tool=tool.name, skill=tool.skill), tool.egress)
        if tool.returns_image and detect_images_unsupported(self._overrides):
            return ToolResult.failure(call, NO_IMAGE_INPUT.format(tool=tool.name), tool.egress)
        reads = tool.safety_for(call.arguments) == SAFETY_READ
        if self._planning and not reads:
            return ToolResult.failure(call, PLAN_MODE_REFUSAL.format(tool=tool.name), tool.egress)
        if reads and not tool.has_network_access(call.arguments):
            return self._run_now(call)
        if self._is_verification:
            self._task_layers.keep_last(call, self._batch.pending())
        return self._queue_write(call)

    def _run_now(self, call: ToolCall) -> ToolResult:
        self.tool_started.emit(summarize_tool_call(call.name, call.arguments))
        result = self._executor.run(call)
        self.last_tool_error = result.error
        self.tool_finished.emit(call.name, result.ok, outcome_note(call, result))
        if result.visual is not None:
            self.visual_ready.emit(result.visual)
        return result

    def _queue_write(self, call: ToolCall) -> ToolResult:
        before = len(self._batch.pending())
        queued = self._batch.add(call)
        if len(self._batch.pending()) == before:
            # The prepared call, not the model's: Apply matches the duplicate to its twin by prepared arguments.
            return ToolResult(
                call=queued, ok=True, payload={"status": QUEUED_STATUS, "duplicate": True, "note": DUPLICATE_NOTE}
            )
        tool = get_tool_by_name(queued.name)
        if tool is not None and tool.safety_for(queued.arguments) == SAFETY_READ:
            self._staged = self._staged or tool.has_network_access(queued.arguments)
        self.tool_queued.emit(summarize_tool_call(queued.name, queued.arguments))
        return ToolExecutor.queued(queued)

    def _take_question(self, call: ToolCall) -> ToolResult:
        question = str(call.arguments.get("question") or "").strip()
        if not question:
            return ToolResult.failure(call, "The question is empty — say what you need to know.")
        self._question = question
        self._question_options = question_options(call.arguments.get("options"))
        return ToolResult(call=call, ok=True, payload={"status": "waiting_for_user"})

    def _request_stage(self, call: ToolCall) -> ToolResult:
        if not self._batch:
            return ToolResult.failure(call, notices.APPLY_NOW_WITHOUT_WRITES)
        if self._staged:
            if self._stage_call is None:
                self._stage_call = call
                return ToolResult(call=call, ok=True, payload={"status": "awaiting_user"})
            return ToolResult.failure(call, "Apply has already been requested for this stage.")
        self._staged = True
        self._stage_call = call
        return ToolResult(call=call, ok=True, payload={"status": "awaiting_user"})

    def _update_plan(self, call: ToolCall) -> ToolResult:
        raw_steps = call.arguments.get("steps")
        if not isinstance(raw_steps, list) or not raw_steps:
            return ToolResult.failure(call, "steps must be a non-empty list of short strings.")
        steps = [str(step).strip() for step in raw_steps if str(step).strip()]
        try:
            done = max(0, min(len(steps), int(call.arguments.get("done") or 0)))
        except (TypeError, ValueError):
            done = 0
        self._plan_steps = steps
        self._plan_done = done
        self.plan_changed.emit(list(steps), done)
        return ToolResult(call=call, ok=True, payload={"steps": len(steps), "done": done})

    def _load_skill(self, call: ToolCall) -> ToolResult:
        images = not detect_images_unsupported(self._overrides)
        result, loaded = load_skill(call, self._loaded_skills, images, writes=not self._planning)
        for name in loaded:
            self.skill_loaded.emit(name)
            QgsMessageLog.logMessage(f"Skill loaded: {name}.", LOG_TAG, Qgis.MessageLevel.Info)
        return result


def question_options(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    options: list[str] = []
    for item in raw:
        text = " ".join(str(item or "").split())[:MAX_OPTION_CHARS]
        if text and text not in options:
            options.append(text)
    return options[:MAX_QUESTION_OPTIONS]
