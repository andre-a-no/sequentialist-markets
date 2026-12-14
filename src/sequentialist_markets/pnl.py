"""Immutable average-cost accounting for one linear instrument."""

from dataclasses import dataclass, field, replace
from decimal import Decimal, Inexact, Rounded, localcontext

from .contracts import _finite

_ZERO = Decimal(0)


def _add(*values: Decimal) -> Decimal:
    """Align the full range of occupied places and leave room for carries."""
    nonzero = [v for v in values if v]
    if not nonzero:
        return _ZERO
    left = max(v.adjusted() for v in nonzero)
    right = min(v.as_tuple().exponent for v in nonzero)
    with localcontext() as ctx:
        ctx.prec = max(ctx.prec, left - right + len(nonzero))
        return sum(nonzero, _ZERO)


def _product(a: Decimal, b: Decimal) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = max(ctx.prec, len(a.as_tuple().digits) + len(b.as_tuple().digits))
        return a * b


def _ratio(a: Decimal, b: Decimal) -> Decimal:
    # A weighted average or pro rata gain can have a repeating expansion.
    with localcontext() as ctx:
        ctx.prec = max(ctx.prec, 28)
        ctx.traps[Inexact] = ctx.traps[Rounded] = False
        return a / b


@dataclass(frozen=True, slots=True)
class Position:
    """Signed units, gross closed P&L and cumulative quote-currency flows.

    Positive quantity is long. Fees are charges, negative fees are rebates,
    and positive funding is a receipt. A flat position has zero average price.
    An open position constructed without a mark needs a mark for valuation.
    Keep the returned object between updates to retain the cost remainder
    when an average cannot be expressed as a finite decimal.
    """

    qty: Decimal = _ZERO
    average_price: Decimal = _ZERO
    realized: Decimal = _ZERO
    fees: Decimal = _ZERO
    funding: Decimal = _ZERO
    mark: Decimal | None = None
    _basis: Decimal = field(init=False, repr=False)

    def __post_init__(self) -> None:
        _finite(self.qty, self.average_price, self.realized, self.fees, self.funding)
        if self.average_price < 0 or bool(self.qty) != bool(self.average_price):
            raise ValueError("average price must be positive when open and zero when flat")
        if self.mark is not None:
            _finite(self.mark)
            if self.mark <= 0:
                raise ValueError("mark must be positive")
        object.__setattr__(self, "_basis", _product(self.qty, self.average_price))

    def _updated(self, basis: Decimal, **changes: Decimal) -> "Position":
        position = replace(self, **changes)
        # replace() reconstructs init=False fields from the rounded average.
        object.__setattr__(position, "_basis", basis)
        return position

    @property
    def unrealized(self) -> Decimal:
        """Gross open P&L at the latest mark."""
        if not self.qty:
            return _ZERO
        if self.mark is None:
            raise ValueError("an open position requires a mark for valuation")
        return _add(_product(self.qty, self.mark), self._basis.copy_negate())

    @property
    def net(self) -> Decimal:
        """Gross closed and open P&L, less fees, plus funding."""
        return _add(self.realized, self.unrealized, self.fees.copy_negate(), self.funding)

    def marked(self, price: Decimal) -> "Position":
        """Set the valuation price without affecting cost or cash flows."""
        _finite(price)
        return self._updated(self._basis, mark=price)

    def funded(self, payment: Decimal) -> "Position":
        """Apply one signed quote-currency receipt."""
        _finite(payment)
        return self._updated(self._basis, funding=_add(self.funding, payment))

    def fill(
        self, signed_qty: Decimal, price: Decimal, fee: Decimal = _ZERO
    ) -> "Position":
        """Buy positive units or sell negative units at a positive price.

        A fill supplies the initial mark only. A reversal opens its remainder
        at the fill price. The fee is a quote amount for the whole fill.
        """
        _finite(signed_qty, price, fee)
        if not signed_qty or price <= 0:
            raise ValueError("fill quantity must be nonzero and price must be positive")
        qty = _add(self.qty, signed_qty)
        cost = _product(signed_qty, price)
        carried = _add(self._basis, cost)
        if not self.qty or self.qty.is_signed() == signed_qty.is_signed():
            basis = carried
            average = _ratio(basis, qty) if self.qty else price
            gain = _ZERO
        elif signed_qty.copy_abs() < self.qty.copy_abs():
            # Allocate the remaining basis directly. Subtracting a rounded
            # gain from a large closing trade could erase a small remainder.
            average = self.average_price
            if _product(self.qty, average) == self._basis:
                basis = _product(qty, average)
            else:
                basis = _ratio(_product(self._basis, qty), self.qty)
            gain = _add(basis, carried.copy_negate())
        else:
            average = price if qty else _ZERO
            basis = _product(qty, average)
            # Settle the entire old basis, including any rounding remainder.
            gain = _add(basis, carried.copy_negate())
        return self._updated(
            basis,
            qty=qty,
            average_price=average,
            realized=_add(self.realized, gain),
            fees=_add(self.fees, fee),
            mark=price if self.mark is None else self.mark,
        )
