import re

ANNOUNCE_MAX_CHARS = 280
QUESTION_MARKS = ("?", "？")
ANNOUNCING = re.compile(
    r"\b(i'll|i will|i'm going to|i am going to|let me(?! know)|now i|next,? i|first,? i)\b", re.IGNORECASE
)


def announces_a_step(text: str) -> bool:
    return is_short_statement(text) and ANNOUNCING.search(" ".join(text.split())) is not None


def is_short_statement(text: str) -> bool:
    flat = " ".join((text or "").split())
    return 0 < len(flat) <= ANNOUNCE_MAX_CHARS and not any(mark in flat for mark in QUESTION_MARKS)
