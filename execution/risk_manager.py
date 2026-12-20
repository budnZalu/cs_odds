from math import ceil, floor

from core.models import now_ms
from core.probability import buy_cost
from execution.state_machine import Operation

# Ten virtual shares, 100 simulated rubles per unit of nominal payout. Money in kopecks.
SHARES = 10
PAYOUT = 100_000


def validate(op: Operation, funds: dict, minimum_size: float) -> str:
    s = op.signal
    if not s.token or s.team == s.opponent or not 0 <= s.market <= 5:
        return "Некорректный рынок"
    if not s.rules_match:
        return "Правила расчёта не сверены"
    if s.expires_ms <= now_ms():
        return "Котировки устарели"
    if s.volume < max(SHARES, minimum_size):
        return "Недостаточная ликвидность"
    if s.fee is None or (s.fee and s.exponent != 1):
        return "Комиссия не подтверждена"
    op.poly_cost = ceil(PAYOUT * buy_cost(s.ask, s.fee, 1))
    op.book_cost = ceil(PAYOUT / s.odds)
    if op.poly_cost + op.book_cost >= min(PAYOUT, floor(op.book_cost * s.odds)):
        return "Спред закрыт комиссией"
    if op.poly_cost > funds["poly"] or op.book_cost > funds["book"]:
        return "Недостаточно средств"
    return ""
