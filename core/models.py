import math
import time
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Source = Literal["polymarket", "pinnacle", "fonbet", "betboom", "winline", "pari", "melbet", "marathon"]
SOURCES = ("polymarket", "pinnacle", "fonbet", "betboom", "winline", "pari", "melbet", "marathon")
Price = Annotated[float, Field(gt=0, le=1, allow_inf_nan=False)]
Level = tuple[Price, Annotated[float, Field(gt=0, allow_inf_nan=False)]]
Name = Annotated[str, Field(min_length=1, max_length=400)]


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def timestamp(value: object) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) or str(value).isdigit():
        number = float(value)
        if not math.isfinite(number) or number <= 0:
            return None
        return int(number if number > 10**11 else number * 1000)
    date = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if date.tzinfo is None:
        raise ValueError("timezone required")
    return int(date.timestamp() * 1000)


class Record(BaseModel):
    model_config = ConfigDict(frozen=True, str_strip_whitespace=True, allow_inf_nan=False)


class Event(Record):
    source: Source
    sport: Literal["cs2", "tennis"] = "cs2"
    external_id: Name
    home: Name
    away: Name
    tournament: str = ""
    start_ms: int = Field(gt=0)
    status: Literal["prematch", "live", "ended"]
    best_of: Literal[1, 3, 5] | None = None

    @model_validator(mode="after")
    def distinct_teams(self) -> "Event":
        if self.home.casefold() == self.away.casefold():
            raise ValueError("identical teams")
        return self


class Market(Record):
    external_id: Name
    number: int = Field(ge=0, le=5)
    rule: Name
    terms: str = ""
    metadata_source_ms: int | None = None
    condition_id: str | None = None
    token_ids: tuple[str, str] | None = None
    liquidity: float | None = Field(None, ge=0)
    volume: float | None = Field(None, ge=0)
    fee_rate: float | None = Field(None, ge=0, le=1)
    fee_exponent: float | None = Field(None, gt=0)


class Quote(Record):
    side: Literal[0, 1]
    received_ms: int = Field(gt=0)
    source_ms: int | None = Field(None, gt=0)
    book_received_ms: int | None = Field(None, gt=0)
    trade_source_ms: int | None = Field(None, gt=0)
    trade_received_ms: int | None = Field(None, gt=0)
    provider_ms: int | None = Field(None, gt=0)
    decimal: float | None = Field(None, ge=1)
    bid: Price | None = None
    ask: Price | None = None
    last: Price | None = None
    ask_size: float | None = Field(None, ge=0)
    active: bool
    bids: tuple[Level, ...] | None = None
    asks: tuple[Level, ...] | None = None


class Update(Record):
    event: Event
    market: Market
    quotes: tuple[Quote, ...]
