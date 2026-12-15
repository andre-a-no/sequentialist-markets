import unittest
from decimal import Decimal as D, localcontext
from types import SimpleNamespace

from sequentialist_markets.guards import long_only, max_gross
from sequentialist_markets.pnl import Position


def instrument(qty, mark=None):
    return SimpleNamespace(
        position=Position(
            qty=D(qty), average_price=D(1 if D(qty) else 0), mark=None if mark is None else D(mark)
        )
    )


class GuardTests(unittest.TestCase):
    def test_long_only(self):
        for qty, goal in [(0, -1), (2, -1), (-1, -2)]:
            with self.subTest(qty=qty, goal=goal):
                self.assertIn("X", long_only({"X": instrument(qty)}, {"X": D(goal)}))
        for qty, goal in [(-2, -2), (-2, -1), (-2, 0), (-1, 1), (0, 1), (2, 0)]:
            with self.subTest(qty=qty, goal=goal):
                self.assertIsNone(long_only({"X": instrument(qty)}, {"X": D(goal)}))

    def test_gross_limit_validation(self):
        for value in ("0", "-1", "NaN", "Infinity"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                max_gross(D(value))
        with self.assertRaises(TypeError):
            max_gross(1.0)

    def test_pending_orders_and_opposite_exposures_do_not_net(self):
        context = {"X": instrument(0, 3), "Y": instrument(-1, 2)}
        goals = {"X": D(2), "Y": D(-3)}
        self.assertIsNone(max_gross(D(12))(context, goals))
        self.assertIsInstance(max_gross(D(11))(context, goals), str)

    def test_unfilled_exit_cannot_fund_entry(self):
        context = {"X": instrument(2, 5), "Y": instrument(0, 5)}
        goals = {"X": D(0), "Y": D(2)}
        guard = max_gross(D(10))
        self.assertIsInstance(guard(context, goals), str)
        context["X"] = instrument(0)
        self.assertIsNone(guard(context, goals))

    def test_reductions_and_holds_work_without_marks_or_with_existing_breach(self):
        guard = max_gross(D(1))
        context = {"X": instrument(5, 2), "Y": instrument(-3)}
        self.assertIsNone(guard(context, {"X": D(4), "Y": D(-3)}))
        self.assertIsNone(guard(context, {"X": D(5), "Y": D(-1)}))
        self.assertIsNone(guard(context, {"X": D(0), "Y": D(0)}))

    def test_reversal_checks_all_exposures_even_when_smaller(self):
        context = {"X": instrument(2, 4), "Y": instrument(-1)}
        goals = {"X": D(-1), "Y": D(0)}
        self.assertIn("Y", max_gross(D(100))(context, goals))
        context["Y"] = instrument(-1, 2)
        self.assertIsInstance(max_gross(D(9))(context, goals), str)
        self.assertIsNone(max_gross(D(10))(context, goals))

    def test_exact_decimal_arithmetic(self):
        context = {"X": instrument(0, "1.01"), "Y": instrument(0, ".001")}
        goals = {"X": D("-1.01"), "Y": D(1)}
        with localcontext() as ctx:
            ctx.prec = 2
            self.assertIsInstance(max_gross(D("1.0210"))(context, goals), str)
            self.assertIsNone(max_gross(D("1.0211"))(context, goals))
