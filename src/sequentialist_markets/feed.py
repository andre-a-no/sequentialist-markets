"""Normalized, per-instrument input events for an in-memory replay."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

Side = Literal["buy", "sell"]
Levels = tuple[tuple[Decimal, Decimal], ...]


@dataclass(frozen=True, slots=True)
class Trade:
    """One print. The side belongs to the incoming aggressor."""

    symbol: str
    sequence: int
    aggressor: Side
    price: Decimal
    quantity: Decimal


@dataclass(frozen=True, slots=True)
class Snapshot:
    """All visible price levels. An omitted level is absent."""

    symbol: str
    sequence: int
    bids: Levels
    asks: Levels


@dataclass(frozen=True, slots=True)
class DepthUpdate:
    """Absolute level sizes. Zero removes a level."""

    symbol: str
    sequence: int
    bids: Levels = ()
    asks: Levels = ()


@dataclass(frozen=True, slots=True)
class Mark:
    """Valuation only. A mark cannot trigger a fill."""

    symbol: str
    sequence: int
    price: Decimal


@dataclass(frozen=True, slots=True)
class Funding:
    """Signed funding rate for one settlement of a linear contract."""

    symbol: str
    sequence: int
    mark: Decimal
    rate: Decimal


Event = Trade | Snapshot | DepthUpdate | Mark | Funding
