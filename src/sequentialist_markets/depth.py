"""Public depth, net of liquidity already consumed during replay."""

from bisect import bisect_left, bisect_right, insort
from dataclasses import dataclass
from decimal import Decimal

from .contracts import _finite
from .feed import DepthUpdate, Levels, Side, Snapshot
from .pnl import _add

ZERO = Decimal(0)


@dataclass(frozen=True, slots=True)
class Level:
    price: Decimal
    external: Decimal
    own: Decimal


@dataclass(frozen=True, slots=True)
class Depth:
    """External liquidity and simulated resting quantity at each price."""

    bids: tuple[Level, ...]
    asks: tuple[Level, ...]


def _read(levels: Levels) -> dict[Decimal, Decimal]:
    result = {}
    for price, size in levels:
        _finite(price, size)
        if price <= 0 or size < 0 or price in result:
            raise ValueError("levels require unique positive prices and nonnegative sizes")
        result[price] = size
    return result


class Liquidity:
    """Maintain sorted prices separately from the visible sizes."""

    def __init__(self) -> None:
        self.prices: list[Decimal] = []
        self.remaining: dict[Decimal, Decimal] = {}
        self.reported: dict[Decimal, Decimal] = {}

    def _set(self, price: Decimal, size: Decimal) -> None:
        if size > 0:
            if price not in self.remaining:
                insort(self.prices, price)
            self.remaining[price] = size
        elif price in self.remaining:
            del self.remaining[price]
            self.prices.pop(bisect_left(self.prices, price))

    def replace(self, levels: dict[Decimal, Decimal]) -> None:
        # A repeated quote cannot restore liquidity spent on a virtual fill.
        # New quantity at a surviving level requires an increase in reported size.
        for price, size in levels.items():
            previous = self.reported.get(price, ZERO)
            available = self.remaining.get(price, ZERO)
            increase = max(ZERO, _add(size, previous.copy_negate()))
            self._set(price, min(size, _add(available, increase)))
            if size:
                self.reported[price] = size
            else:
                self.reported.pop(price, None)

    def consume(self, price: Decimal, quantity: Decimal) -> None:
        balance = _add(self.remaining.get(price, ZERO), quantity.copy_negate())
        self._set(price, max(ZERO, balance))

    def print_at(self, side: Side, price: Decimal, quantity: Decimal) -> None:
        # A sweep clears better displayed prices on the passive side.
        if side == "buy":
            cleared = self.prices[bisect_right(self.prices, price):]
        else:
            cleared = self.prices[:bisect_left(self.prices, price)]
        for level in cleared:
            self._set(level, ZERO)
        self.consume(price, quantity)


class MarketDepth:
    def __init__(self) -> None:
        self.sides = {"buy": Liquidity(), "sell": Liquidity()}
        self.initialized = False

    def apply(self, event: Snapshot | DepthUpdate) -> None:
        full = isinstance(event, Snapshot)
        if not full and not self.initialized:
            raise ValueError("depth updates require an initial snapshot")
        bids, asks = _read(event.bids), _read(event.asks)
        bid_side, ask_side = self.sides["buy"], self.sides["sell"]
        if full:
            for price in bid_side.reported.keys() - bids.keys():
                bids[price] = ZERO
            for price in ask_side.reported.keys() - asks.keys():
                asks[price] = ZERO
        # Validate both sides before changing either one. Validate the public
        # book before subtracting any liquidity spent by the simulated account.
        best_bid = max((p for p, q in (bid_side.reported | bids).items() if q), default=None)
        best_ask = min((p for p, q in (ask_side.reported | asks).items() if q), default=None)
        if best_bid is not None and best_ask is not None and best_bid >= best_ask:
            raise ValueError("locked or crossed public book")
        bid_side.replace(bids)
        ask_side.replace(asks)
        self.initialized = True
