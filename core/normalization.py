import re
import unicodedata

ALIASES = {
    "natus vincere": "navi",
    "na vi": "navi",
    "team spirit": "spirit",
    "virtus pro": "vp",
    "virtuspro": "vp",
    "team vitality": "vitality",
    "the mongolz": "mongolz",
}


def clean(text: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).casefold()))


def team(text: str) -> str:
    name = clean(text)
    return ALIASES.get(name, name)


def tennis_name(text: str) -> str:
    # The feeds use both accented and ASCII spellings of the same player.
    return clean("".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c)))
