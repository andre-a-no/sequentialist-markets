"""Route interleaved symbol events and total P&L in a common currency."""

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal

from .feed import Event
from .paper import Fill, PaperBook
from .pnl import _add


@dataclass(frozen=True, slots=True)
class PortfolioPnL:
    realized: Decimal
    unrealized: Decimal
    fees: Decimal
    funding: Decimal

    @property
    def net(self) -> Decimal:
        return _add(self.realized, self.unrealized, self.fees.copy_negate(), self.funding)


class PaperPortfolio:
    """Independent instruments, each with its own sequence and order IDs.

    All books must use the same quote currency. The caller supplies any
    conversion and is responsible for scheduling consistent valuation marks.
    """

    def __init__(self, books: Iterable[PaperBook]) -> None:
        self._books: dict[str, PaperBook] = {}
        for book in books:
            if book.symbol in self._books:
                raise ValueError("duplicate instrument")
            self._books[book.symbol] = book
        if not self._books:
            raise ValueError("at least one book is required")

    def __getitem__(self, symbol: str) -> PaperBook:
        return self._books[symbol]

    @property
    def symbols(self) -> tuple[str, ...]:
        """Instruments in registration order."""
        return tuple(self._books)

    def apply(self, event: Event) -> tuple[Fill, ...]:
        """Route one event. An unknown instrument raises KeyError."""
        return self[event.symbol].apply(event)

    @property
    def synchronized(self) -> bool:
        return all(book.synchronized for book in self._books.values())

    @property
    def pnl(self) -> PortfolioPnL:
        """Value the latest position of each instrument, even during a gap."""
        positions = [book.position for book in self._books.values()]
        return PortfolioPnL(
            _add(*(p.realized for p in positions)),
            _add(*(p.unrealized for p in positions)),
            _add(*(p.fees for p in positions)),
            _add(*(p.funding for p in positions)),
        )
