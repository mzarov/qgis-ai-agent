from typing import Any

from ai_agent.core.llm.anthropic import THINKING_KEY
from ai_agent.core.llm.dialects import host_of, is_openrouter

DEEPSEEK_HOSTS = ("api.deepseek.com",)
REASONING_EFFORT = "medium"
NO_REASONING = "none"
# OpenAI's Chat Completions lets these call functions only while reasoning is off, and they reason by default.
CALLS_TOOLS_UNREASONED = ("gpt-6-luna",)
REASONING_KEY = "reasoning_text"
RESPONSE_ITEMS_KEY = "response_items"
UNSENT_KEYS = (REASONING_KEY, THINKING_KEY, RESPONSE_ITEMS_KEY)
DEEPSEEK_ECHO_KEY = "reasoning_content"


def is_deepseek(url: str) -> bool:
    return host_of(url) in DEEPSEEK_HOSTS


def calls_tools_unreasoned(model: str) -> bool:
    return (model or "").strip().lower().startswith(CALLS_TOOLS_UNREASONED)


def request_options(url: str, enabled: bool, model: str = "", with_tools: bool = False) -> dict[str, Any]:
    if is_deepseek(url):
        # DeepSeek V4 thinks by default: off must be sent explicitly.
        return {"thinking": {"type": "enabled" if enabled else "disabled"}}
    if calls_tools_unreasoned(model) and (with_tools or not enabled):
        return {"reasoning_effort": NO_REASONING}
    if not enabled:
        return {}
    if is_openrouter(url):
        return {"reasoning": {"effort": REASONING_EFFORT}}
    return {"reasoning_effort": REASONING_EFFORT}


def wire_messages(messages: list[dict[str, Any]], url: str, enabled: bool) -> list[dict[str, Any]]:
    # DeepSeek thinking answers 400 with tools unless every earlier assistant turn has reasoning_content.
    echo = enabled and is_deepseek(url)
    wired = []
    for message in messages:
        clean = {key: value for key, value in message.items() if key not in UNSENT_KEYS}
        if echo and clean.get("role") == "assistant":
            clean[DEEPSEEK_ECHO_KEY] = str(message.get(REASONING_KEY) or "")
        wired.append(clean)
    return wired
