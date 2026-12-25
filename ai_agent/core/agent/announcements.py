import re

ANNOUNCE_MAX_CHARS = 280
QUESTION_MARKS = ("?", "？")
ANNOUNCING = re.compile(
    r"\b(i'll|i will|i'm going to|i am going to|let me(?! know)|now i|next,? i|first,? i)\b"
    r"|\b(?:sej\^as|dawajte|teperx) (?:q )?\w+[@u](?!\w)"
    r"|\bq (?:sdela|dobawl|prower|posmotr|izmen|sozda|zagruv)[@u](?!\w)",
    re.IGNORECASE,
)
PROMISING_APPLY = re.compile(
    r"\b(?:after|once) you(?:r)? (?:confirm|approv|press apply)"
    r"|\bposle (?:wa\[ego |twoego )?podtwervdeni"
    r"|\bnavmite \W*primenitx",
    re.IGNORECASE,
)


def announces_a_step(text: str) -> bool:
    return is_short_statement(text) and ANNOUNCING.search(_in_latin(text)) is not None


def promises_apply(text: str) -> bool:
    return PROMISING_APPLY.search(_in_latin(text)) is not None


def is_short_statement(text: str) -> bool:
    flat = " ".join((text or "").split())
    return 0 < len(flat) <= ANNOUNCE_MAX_CHARS and not any(mark in flat for mark in QUESTION_MARKS)


def _in_latin(text: str) -> str:
    # KOI8-R without its high bit spells Russian in Latin letters, so the patterns above stay ASCII.
    coded = " ".join(text.lower().split()).encode("koi8-r", "ignore")
    return bytes(byte & 0x7F for byte in coded).decode("ascii").lower()
