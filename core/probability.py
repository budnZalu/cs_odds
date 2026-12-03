def fair_probability(decimal: float, opposing: float) -> float:
    return (1 / decimal) / (1 / decimal + 1 / opposing)


def buy_cost(ask: float, rate: float, exponent: float) -> float:
    """USDC per share for a taker, before order-level rounding."""
    return ask + rate * (ask * (1 - ask)) ** exponent
