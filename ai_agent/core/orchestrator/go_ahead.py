import re

from ai_agent.i18n import tr

# Words that only agree: a message made of nothing else approves the plan on the screen.
ENGLISH = "yes yeah yep ok okay sure go ahead do it apply run proceed confirm confirmed please"
TRANSLATED = tr("yes yeah yep ok okay sure go ahead do it apply run proceed confirm confirmed please")
AGREEING = frozenset(f"{ENGLISH} {TRANSLATED}".split())
MAX_WORDS = 4


def is_go_ahead(text: str) -> bool:
    words = re.findall(r"\w+", text.lower())
    return 0 < len(words) <= MAX_WORDS and "?" not in text and all(word in AGREEING for word in words)
