import unicodedata
from collections import Counter

LATIN = "LATIN"
CYRILLIC = "CYRILLIC"
# Yeru, e and io: among the common alphabets only Belarusian has them too, beside letters Russian lacks.
RUSSIAN_MARKS = {chr(0x044B), chr(0x044D), chr(0x0451)}
RUSSIAN_ALPHABET = {chr(code) for code in range(0x0430, 0x0450)} | {chr(0x0451)}
NOT_PROSE = ("/", "\\", "_", ".")


def written_in(text: str) -> str:
    scripts = Counter(script for word in text.split() if (script := _script(word)))
    if not scripts:
        return ""
    script = scripts.most_common(1)[0][0]
    if script == LATIN:
        return ""
    letters = {char for char in text.lower() if char.isalpha() and not char.isascii()}
    if script == CYRILLIC and letters & RUSSIAN_MARKS and letters <= RUSSIAN_ALPHABET:
        return "Russian"
    return f"a language in {script.capitalize()} script"


def _script(word: str) -> str:
    if any(mark in word.strip(".,") for mark in NOT_PROSE):
        return ""
    letter = next((char for char in word if char.isalpha()), "")
    return unicodedata.name(letter, "").split(" ")[0] if letter else ""
