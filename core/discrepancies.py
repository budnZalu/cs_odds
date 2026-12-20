from core.probability import buy_cost, fair_probability


def compare(poly: dict, book: dict, opposite: dict, minimum_size: float) -> dict | None:
    if any(not q["active"] or q["stale"] for q in (poly, book, opposite)):
        return None
    if not poly["rule"] or poly["rule"] != book["rule"] or book["rule"] != opposite["rule"]:
        return None
    if not poly["ask"] or not poly["ask_size"] or poly["ask_size"] < minimum_size:
        return None
    if poly["fee_rate"] is None or poly["fee_exponent"] not in (1, None):
        return None
    if poly["fee_rate"] and poly["fee_exponent"] is None:
        return None
    if not book["decimal"] or not opposite["decimal"]:
        return None
    price = buy_cost(poly["ask"], poly["fee_rate"], 1)
    fair = fair_probability(book["decimal"], opposite["decimal"])
    equivalent = 1 / price
    return {
        "absolute": abs(1 / poly["ask"] - book["decimal"]),
        "net_absolute": abs(equivalent - book["decimal"]),
        "relative": (1 / poly["ask"] - book["decimal"]) / book["decimal"],
        "net_relative": (equivalent - book["decimal"]) / book["decimal"],
        "implied_prob": 1 / book["decimal"],
        "fair_prob": fair,
        "poly_prob": poly["ask"],
        "break_even": price,
        "raw_gap_pp": 100 * (fair - poly["ask"]),
        "gap_pp": 100 * (fair - price),
        "effective_decimal": equivalent,
    }


def spreads(row: dict, opposite: dict | None) -> list[dict]:
    """Pair a canonical outcome with its opposite, independently of settlement eligibility."""
    poly = row["quotes"].get("polymarket")
    if not opposite or row["status"] == "ended" or not poly or not poly["active"]:
        return []
    if poly.get("ambiguous") or not poly["ask"] or not poly["ask_size"]:
        return []
    if poly["event_status"] != row["status"]:
        return []
    results = []
    for source, book in opposite["quotes"].items():
        if source == "polymarket" or not book["active"] or book.get("ambiguous") or not book["decimal"]:
            continue
        if book["event_status"] != row["status"]:
            continue
        if (
            poly["source_best_of"]
            and book["source_best_of"]
            and poly["source_best_of"] != book["source_best_of"]
        ):
            continue
        if abs(poly["source_start_ms"] - book["source_start_ms"]) > 7_200_000:
            continue
        results.append(
            {
                "source": source,
                "opponent": opposite["outcome"],
                "percent": 100 * (1 - poly["ask"] - 1 / book["decimal"]),
                "rulesMatch": bool(poly["rule"] and poly["rule"] == book["rule"]),
                "stale": poly["stale"] or book["stale"],
            }
        )
    return results
