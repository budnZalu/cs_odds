from enum import StrEnum
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from core.models import now_ms


class State(StrEnum):
    DETECTED = "DETECTED"
    VALIDATING = "VALIDATING"
    READY = "READY"
    PENDING = "PENDING"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    COMPLETED = "COMPLETED"
    REJECTED = "REJECTED"
    UNHEDGED = "UNHEDGED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"


Scenario = Literal["success", "change", "reject", "suspend", "liquidity", "partial", "disconnect"]
Book = Literal["pari", "marathon", "melbet"]


class Signal(BaseModel):
    model_config = ConfigDict(frozen=True, allow_inf_nan=False)
    key: str
    match: str
    market: int
    bookmaker: Book
    team: str
    opponent: str
    token: str
    ask: float = Field(gt=0, le=1)
    odds: float = Field(ge=1)
    volume: float = Field(ge=0)
    fee: float | None = Field(ge=0)
    exponent: float | None
    rules_match: bool
    expires_ms: int
    detected_ms: int = Field(default_factory=now_ms)
    scenario: Scenario = "success"
    demo: bool = False


class Leg(BaseModel):
    state: str = "WAITING"
    sent_ms: int | None = None
    confirmed_ms: int | None = None
    price: float | None = None
    filled: float = 0
    reason: str = ""


class Operation(BaseModel):
    id: str = Field(default_factory=lambda: uuid4().hex)
    signal: Signal
    state: State = State.DETECTED
    poly: Leg = Field(default_factory=Leg)
    book: Leg = Field(default_factory=Leg)
    poly_cost: int = 0
    book_cost: int = 0
    pnl: int | None = None
    reason: str = ""
    latency_ms: float | None = None

    def advance(self, target: State):
        allowed = {
            State.DETECTED: {State.VALIDATING},
            State.VALIDATING: {State.READY, State.REJECTED},
            State.READY: {State.PENDING, State.REJECTED},
            State.PENDING: {
                State.COMPLETED,
                State.UNHEDGED,
                State.PARTIALLY_FILLED,
                State.REJECTED,
                State.UNKNOWN,
            },
        }
        if target not in allowed.get(self.state, set()):
            raise ValueError(f"{self.state} -> {target}")
        self.state = target
