from typing import Any

from qgis.core import Qgis, QgsMessageLog

from ai_agent.core import usage_payload
from ai_agent.core.agent.failures import failure_text
from ai_agent.core.agent.run_failure import explain_run_failure
from ai_agent.core.llm.failure_kinds import PROMPT_CUT
from ai_agent.core.orchestrator.contracts import OrchestratorHost
from ai_agent.core.orchestrator.notices import (
    APPLY_STOPPED,
    AWAITING_ANSWER,
    LOG_TAG,
    RUN_STOPPED,
    STATUS_DONE,
    STATUS_HIDDEN,
    STATUS_WAITING,
    STEP_DONE,
    STEP_FAILED,
    STEP_RUNNING,
)
from ai_agent.core.state.trace import CANCELLED as PLAN_CANCELLED
from ai_agent.core.state.trace import FAILED as PLAN_FAILED
from ai_agent.core.tool_failures import NEVER_RAN, failure_reason
from ai_agent.i18n import tr
from ai_agent.qgis_tools.call_summary import CallSummary
from ai_agent.qgis_tools.registry import get_tool_by_name
from ai_agent.skills.registry import LOCAL, SKILL_REGISTRY

KNOWLEDGE = "knowledge"
RUN_FAILED_LOG = "The model request failed: {0}"


class RunEventsMixin(OrchestratorHost):
    def on_aborted(self) -> None:
        self._count_run_end(usage_payload.STOPPED)
        applying = bool(getattr(self.agent, "is_applying", False))
        if self._active_tool_message_id is not None and not applying:
            self.dock_widget.mark_tool_done(self._active_tool_message_id, False)
            self._active_tool_message_id = None
            self.conversation.trace.finished(False)
        if self._plan_message_id is not None:
            if applying:
                self.dock_widget.mark_plan_failed(self._plan_message_id)
            else:
                self.dock_widget.mark_plan_cancelled(self._plan_message_id)
            self._plan_settled(PLAN_FAILED if applying else PLAN_CANCELLED)
        self._plan_message_id = None
        self._keep_partial_answer()
        self.conversation.keep_trace()
        self.dock_widget.show_outcome(STATUS_HIDDEN)
        self.dock_widget.add_system_message(APPLY_STOPPED if applying else RUN_STOPPED)

    def on_visual_ready(self, spec: dict[str, Any]) -> None:
        self.dock_widget.add_visual(spec)
        self.conversation.add_visual(spec)

    def on_preamble(self, text: str) -> None:
        self._render_answer(text)

    def on_question_asked(self, question: str) -> None:
        self.dock_widget.show_outcome(STATUS_WAITING)
        options = list(getattr(self.agent, "question_options", None) or [])
        if options:
            self.dock_widget.add_question(question, options)
            self.conversation.add("assistant", question + "\n\n" + "\n".join(f"- {option}" for option in options))
            return
        self.dock_widget.add_result_message(question)
        self.conversation.add("assistant", question)
        self.dock_widget.add_system_message(AWAITING_ANSWER)

    def on_tool_started(self, summary: str) -> None:
        plan = self._applying_plan()
        if plan is not None:
            self._plan_step += 1
            self.dock_widget.mark_plan_step(plan, self._plan_step, STEP_RUNNING)
            return
        self._active_tool_message_id = self.dock_widget.add_tool_message(summary)
        self.conversation.trace.call(summary)

    def on_tool_progressed(self, percent: float, done: int = 0) -> None:
        plan = self._applying_plan()
        if plan is not None and self._plan_step >= 0:
            self.dock_widget.mark_plan_progress(plan, self._plan_step, percent, done)

    def on_tool_finished(self, tool_name: str, ok: bool, note: str = "") -> None:
        # Only the plugin's own names leave: a model invents tool names, and a user names local skills.
        if get_tool_by_name(tool_name) is not None:
            reason = "" if ok else failure_reason(tool_name, str(getattr(self.agent, "last_tool_error", "")))
            # A step skipped after another one failed, or stopped by the user, is not a call of its tool.
            if reason not in NEVER_RAN:
                self.usage.note("tools", tool_name)
            if reason and reason not in NEVER_RAN:
                self.usage.note("tool_errors", tool_name)
                self.usage.note(usage_payload.TOOL_REASONS, usage_payload.reason_key(tool_name, reason))
        plan = self._applying_plan()
        if plan is not None and self._plan_step >= 0:
            state = STEP_DONE if ok else STEP_FAILED
            self.dock_widget.mark_plan_step(plan, self._plan_step, state, note)
        elif self._active_tool_message_id is not None:
            self.dock_widget.mark_tool_done(self._active_tool_message_id, ok, note)
            self._active_tool_message_id = None
            self.conversation.trace.finished(ok, note)
        if not ok:
            QgsMessageLog.logMessage(f"Tool {tool_name} failed.", LOG_TAG, Qgis.MessageLevel.Warning)

    def _applying_plan(self) -> int | None:
        return self._plan_message_id if bool(getattr(self.agent, "is_applying", False)) else None

    def on_tool_queued(self, _summary: str) -> None:
        QgsMessageLog.logMessage("A validated step was added to the plan.", LOG_TAG, Qgis.MessageLevel.Info)

    def on_tool_rejected(self, summary: str) -> None:
        rejected = CallSummary.of(tr("Rejected: {0}"), summary)
        self.dock_widget.add_rejected_message(rejected)
        self.conversation.trace.rejected(rejected)

    def on_plan_changed(self, steps: list[str], done: int) -> None:
        shown = " · ".join(f"✓ {step}" if index < done else step for index, step in enumerate(steps))
        self._instant_step(tr("Plan {0}/{1}: {2}").format(done, len(steps), shown))

    def on_skill_loaded(self, name: str) -> None:
        skill = SKILL_REGISTRY.get(name)
        if skill is not None and skill.origin != LOCAL:
            self.usage.note("skills", name)
        summary = CallSummary.of(tr("Using {0}"), name)
        summary.skill = KNOWLEDGE
        self._instant_step(summary)

    def _instant_step(self, summary: str) -> None:
        entry = self.dock_widget.add_tool_message(summary)
        self.dock_widget.mark_tool_done(entry, True)
        self.conversation.trace.done(summary)

    def on_journal_written(self, path: str) -> None:
        self.dock_widget.add_system_message(tr("Run journal: {0}").format(path))

    def on_finished(self, text: str) -> None:
        self._count_run_end()
        message = (text or "").strip()
        if not message:
            self.dock_widget.add_system_message(tr("The model returned nothing. Try rephrasing."))
            return
        self._render_answer(message)
        self.dock_widget.show_outcome(STATUS_DONE, self._done_summary)
        self.naming.after_answer()
        if getattr(self.agent, "is_planning", False) and not getattr(self.agent, "ended_on_limit", False):
            self.dock_widget.offer_plan()

    def _count_run_end(self, outcome: str = "") -> None:
        if not outcome:
            limited = getattr(self.agent, "ended_on_limit", False)
            outcome = usage_payload.LIMIT if limited else usage_payload.ANSWERED
        self.usage.run_ended(outcome, getattr(self.agent, "usage", None))

    def _render_answer(self, message: str) -> None:
        if not self.dock_widget.finish_stream(message):
            self.dock_widget.add_result_message(message)
        self.conversation.add("assistant", message)

    def on_failed(self, message: str) -> None:
        message = failure_text(message)
        self._active_tool_message_id = None
        self.conversation.keep_trace()
        self._plan_message_id = None
        overrides = getattr(self.agent, "overrides", None) or {}
        kind = str(getattr(self.agent, "failure_kind", "") or "")
        if kind == PROMPT_CUT:
            self.dock_widget.drop_stream()
        else:
            self._keep_partial_answer()
        failure = explain_run_failure(
            kind,
            message,
            str(overrides.get("url_override") or ""),
            str(overrides.get("model_override") or ""),
        )
        # The card folds unknown kinds into "other"; the count keeps the status or the error's class.
        self.usage.note("failures", kind or failure.kind)
        self._count_run_end(usage_payload.FAILED)
        retryable = self._retry_args is not None and not getattr(self.agent, "is_verification", False)
        self._retry_once_fixed = retryable
        retryable = retryable and failure.retry_helps
        # Retry would start over without the steps the run prepared: it waits until they are cancelled.
        self._retry_after_plan = retryable and self.agent.has_pending_writes
        self.dock_widget.add_run_failure(
            failure.title,
            failure.detail,
            str(message),
            failure.kind,
            failure.fixed_in_settings,
            retryable and not self._retry_after_plan,
        )
        self.conversation.add_failure(
            {"title": failure.title, "detail": failure.detail, "message": str(message), "kind": failure.kind}
        )
        QgsMessageLog.logMessage(RUN_FAILED_LOG.format(message), LOG_TAG, Qgis.MessageLevel.Critical)
        self._offer_request_again()

    def _keep_partial_answer(self) -> None:
        partial = self.dock_widget.keep_stream()
        if isinstance(partial, str) and partial:
            self.conversation.add("assistant", partial)

    def _offer_request_again(self) -> None:
        if self._last_request and not getattr(self.agent, "is_verification", False):
            self.dock_widget.restore_prompt(self._last_request)
