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
