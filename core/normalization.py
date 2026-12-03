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
