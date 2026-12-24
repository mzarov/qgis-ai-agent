from ai_agent.i18n import tr

LIMIT_REACHED_MESSAGE = tr(
    "This task ran longer than I am allowed to, so I stopped where I got to. Narrow the request or split it into steps."
)
INTERJECTION_HEADER = (
    "[Plugin note] The user broke in while you were working and said this. Treat it as a "
    "correction to the task, not as a new request: adjust what you are doing, "
    "drop what no longer applies, and keep going.\n\n"
)
APPLY_NOW_WITHOUT_WRITES = (
    "There is nothing queued to apply, so there is nothing to wait for. Queue the write calls first, "
    "or keep going with read tools."
)
APPLY_DECLINED_MESSAGE = tr("You declined to apply the changes, so the run stopped here.")
BUDGET_REACHED_MESSAGE = tr(
    "This task hit the token budget set in the settings, so I stopped where I got to. "
    "Raise the budget or split the request into smaller steps."
)
SNAPSHOT_FAILED_MESSAGE = "Could not create the safety snapshot. No planned changes were applied."
CONTINUE_TRUNCATED = (
    "[Plugin note] Your reply was cut off by the output limit. Continue exactly where it "
    "stopped; do not repeat what you already wrote."
)
EMPTY_REPLY = "[Plugin note] Your last reply was empty. Call the tools you need or give the user your answer."
ANNOUNCED_STEP = (
    "[Plugin note] Your reply said what you would do next but called no tool, so nothing has happened and "
    "the run would end here. Call the tool now; if the request is already answered, give the final answer."
)
ONLY_SKILLS_LOADED = (
    "[Plugin note] You loaded a skill but called none of its tools, so nothing was read, queued or changed. If the "
    "request needs that, call the tool now; if it is already answered, give the final answer."
)
TRUNCATED_REASONS = frozenset({"length", "max_tokens"})
CALLS_CUT_OFF = (
    "This turn was cut off by the output limit before its tool calls were complete, so none of them ran. "
    "Send them again; split a long argument (code, a long list) into smaller calls."
)
