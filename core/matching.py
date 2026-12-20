import re
from dataclasses import dataclass

from rapidfuzz import fuzz

from core.models import Event
from core.normalization import clean, team, tennis_name


@dataclass(frozen=True)
class Match:
    score: float
    flipped: bool
    automatic: bool


def match(a: Event, b: Event) -> Match:
    if a.sport != b.sport:
        return Match(0, False, False)
    delta = abs(a.start_ms - b.start_ms) / 60_000
    if delta > 120 or (a.best_of and b.best_of and a.best_of != b.best_of):
        return Match(0, False, False)
    normalize = tennis_name if a.sport == "tennis" else team
    names = (normalize(a.home), normalize(a.away))
    other = (normalize(b.home), normalize(b.away))

    # Keep both team comparisons strong, including the weaker of the pair.
    def alignment(pair: tuple[str, str]) -> float:
        return min(fuzz.ratio(x, y) for x, y in zip(names, pair))

    direct, reverse = alignment(other), alignment(other[::-1])
    flipped = reverse > direct
    similarity = max(direct, reverse)
    ordered = other[::-1] if flipped else other
    divisions = r"\b(?:academy|nxt|junior|youth|women|female|fe|u[0-9]{2})\b"
    same_division = all(
        set(re.findall(divisions, x)) == set(re.findall(divisions, y)) for x, y in zip(names, ordered)
    )
    tour = (
        fuzz.token_sort_ratio(clean(a.tournament), clean(b.tournament))
        if a.tournament and b.tournament
        else 65
    )
    if a.sport == "tennis" and names == ordered:
        # Gamma often gives only "UTR" or "W50 Punta Cana". API-SPORT adds
        # the tour, location, edition and division to that same tournament.
        left, right = (tennis_name(t).removeprefix("itf ") for t in (a.tournament, b.tournament))
        if left and right and (left.startswith(right + " ") or right.startswith(left + " ")):
            tour = max(tour, 80)
    score = round(0.82 * similarity + 0.1 * (100 - delta * 100 / 120) + 0.08 * tour, 1)
    auto = same_division and similarity >= 92 and delta <= 30 and tour >= 48 and abs(direct - reverse) >= 15
    return Match(score, flipped, auto and score >= 91)
