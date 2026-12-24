import json
import re
from typing import Any

from ai_agent.core.llm.client import ApiResponseError

UNSUPPORTED_STATUS_CODES = (400, 404, 422, 501)
REFUSAL_WORDS = (
    r"not supported|unsupported|not support|does not support|doesn't support|not available|"
    r"not allowed|not permitted|unrecognized|unrecognised|unknown|unexpected|extra inputs|"
    r"invalid (?:field|parameter|argument)|no endpoints found that support|is not enabled|requires --"
)
CONTEXT_OVERFLOW_WORDS = (
    r"context[_ ]length|maximum context|context window|context size|prompt is too long|too many tokens|"
    r"reduce the length|input token count|tokens to keep"
)
BOUND_THINKING = "bound to a different conversation"
CONTEXT_OVERFLOW = re.compile(CONTEXT_OVERFLOW_WORDS, re.IGNORECASE)
NEVER_A_REFUSAL = re.compile(
    CONTEXT_OVERFLOW_WORDS + rf"|rate[_ ]limit|quota|invalid schema|{BOUND_THINKING}|"
    r"prefix_binding|block_binding|invalid `?signature",
    re.IGNORECASE,
)
RATE_LIMITED = 429
FEATURE_WORDS = {
    "tools": r"tools?|tool_choice|tool[_ ]calls?|function[_ ]calling|functions",
    "streaming": r"stream|streaming|stream_options|server-sent events|event-stream",
    "thinking": r"thinking|budget_tokens|reasoning(?:_effort|Effort)?",
}
FEATURE_PARAMETERS = {
    "tools": ("tools", "tool_choice", "functions"),
    "streaming": ("stream", "stream_options"),
    "thinking": ("thinking", "reasoning", "reasoning_effort", "reasoningeffort"),
}
VALUE_REFUSALS = {"thinking": r"must be one of|invalid value|not a valid"}
# Some OpenAI models refuse functions in Chat Completions while they reason, and cannot stop reasoning.
TOOLS_AGAINST_REASONING = re.compile(
    r"\btools? conflicts? with\b.{0,40}\breasoning|\btools? with reasoning.{0,120}/responses", re.IGNORECASE | re.DOTALL
)
# Z.ai words a refused effort value as a model that never stops thinking.
THINKING_ALWAYS_ON = re.compile(r"\bthinking\b.{0,20}\bcannot be disabled\b", re.IGNORECASE)
# The key and the model have just passed Chat Completions, so these speak about the other path.
NO_SUCH_API_STATUSES = (400, 401, 403, 404, 405, 422, 501)
NEARBY = 60


def _pattern(feature: str) -> re.Pattern[str]:
    words = FEATURE_WORDS[feature]
    refusal = "|".join(filter(None, (REFUSAL_WORDS, VALUE_REFUSALS.get(feature))))
    return re.compile(
        rf"\b(?:{words})\b.{{0,{NEARBY}}}\b(?:{refusal})\b|\b(?:{refusal})\b.{{0,{NEARBY}}}\b(?:{words})\b",
        re.IGNORECASE | re.DOTALL,
    )


PATTERNS = {feature: _pattern(feature) for feature in FEATURE_WORDS}


def refuses(err: ApiResponseError, feature: str) -> bool:
    if err.status_code not in UNSUPPORTED_STATUS_CODES:
        return False
    body = err.body or ""
    if NEVER_A_REFUSAL.search(body):
        return False
    if _structured_parameter(body) in FEATURE_PARAMETERS[feature]:
        return True
    return bool(PATTERNS[feature].search(body))


def overflows_context(err: ApiResponseError) -> bool:
    # A 429 that counts tokens is a rate limit per minute, not a full window.
    return err.status_code != RATE_LIMITED and bool(CONTEXT_OVERFLOW.search(err.body or ""))


def tools_unsupported(err: ApiResponseError) -> bool:
    return refuses(err, "tools") or tools_need_responses(err)


def tools_need_responses(err: ApiResponseError) -> bool:
    return err.status_code in UNSUPPORTED_STATUS_CODES and bool(TOOLS_AGAINST_REASONING.search(err.body or ""))


def lacks_responses(err: ApiResponseError) -> bool:
    return err.status_code in NO_SUCH_API_STATUSES and not NEVER_A_REFUSAL.search(err.body or "")


def thinking_unsupported(err: ApiResponseError) -> bool:
    return refuses(err, "thinking") or (
        err.status_code in UNSUPPORTED_STATUS_CODES and bool(THINKING_ALWAYS_ON.search(err.body or ""))
    )


def thinking_bound(err: ApiResponseError) -> bool:
    return err.status_code in UNSUPPORTED_STATUS_CODES and BOUND_THINKING in (err.body or "")


def streaming_unsupported(err: ApiResponseError) -> bool:
    return refuses(err, "streaming")


def may_reject_images(err: ApiResponseError, statuses: tuple[int, ...]) -> bool:
    return err.status_code in statuses and not NEVER_A_REFUSAL.search(err.body or "")


def _structured_parameter(body: str) -> str:
    try:
        data: Any = json.loads(body)
    except (TypeError, ValueError):
        return ""
    error = data.get("error") if isinstance(data, dict) else None
    if not isinstance(error, dict):
        return ""
    parameter = str(error.get("param") or "").strip().lower()
    return parameter.split(".")[0].split("[")[0]
