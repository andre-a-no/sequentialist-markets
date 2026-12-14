import unittest
from dataclasses import FrozenInstanceError
from decimal import Decimal as D, localcontext

from sequentialist_markets.pnl import Position


class PositionTests(unittest.TestCase):
    def test_empty_and_unmarked(self):
        empty = Position()
        self.assertEqual(empty.net, D(0))
        self.assertIsNone(empty.mark)
        with self.assertRaises(FrozenInstanceError):
            empty.qty = D(1)
        opened = Position(qty=D(2), average_price=D(5))
        with self.assertRaises(ValueError):
            _ = opened.net
        self.assertEqual(opened.marked(D(7)).unrealized, D(4))

    def test_weighted_average_and_marks(self):
        first = Position().fill(D(2), D(5))
        self.assertEqual(first.mark, D(5))
        second = first.fill(D(1), D(8))
        self.assertEqual((second.qty, second.average_price), (D(3), D(6)))
        self.assertEqual(second.mark, D(5))
        self.assertEqual(second.unrealized, D(-3))
        self.assertEqual(second.marked(D(7)).net, D(3))
        self.assertEqual(first.qty, D(2))

    def test_partial_close_and_reversal(self):
        short = Position().fill(D(-2), D(12)).fill(D(-2), D(8))
        reduced = short.fill(D(1), D(7))
        self.assertEqual((reduced.qty, reduced.average_price), (D(-3), D(10)))
        self.assertEqual(reduced.realized, D(3))
        long = reduced.fill(D(5), D(11), fee=D("0.5"))
        self.assertEqual((long.qty, long.average_price), (D(2), D(11)))
        self.assertEqual(long.realized, D(0))
        self.assertEqual(long.fees, D("0.5"))
        self.assertEqual(long.mark, D(12))
        self.assertEqual(long.net, D("1.5"))
        flat = long.fill(D(-2), D(15))
        self.assertEqual((flat.qty, flat.average_price, flat.unrealized), (D(0),) * 3)
        self.assertEqual(flat.net, D("7.5"))

    def test_fees_rebate_and_funding_are_separate(self):
        p = Position().marked(D(8)).fill(D(2), D(10), fee=D("0.25"))
        p = p.funded(D("0.1")).funded(D("-0.4"))
        p = p.fill(D(-3), D(9), fee=D("-0.05"))
        self.assertEqual((p.fees, p.funding), (D("0.20"), D("-0.3")))
        self.assertEqual((p.realized, p.unrealized), (D(-2), D(1)))
        self.assertEqual(p.net, D("-1.5"))

    def test_repeating_average_reconciles_after_updates(self):
        with localcontext() as ctx:
            ctx.prec = 3
            p = Position().fill(D(1), D(1)).fill(D(2), D(2))
            self.assertEqual(p.marked(D(3)).unrealized, D(4))
            p = p.fill(D(-1), D(3)).funded(D("0.004")).marked(D(4))
            self.assertEqual(p.net, D("6.004"))
            p = p.fill(D(-4), D(5)).fill(D(2), D(3))
            self.assertEqual(p.realized, D(12))
            self.assertEqual(p.net, D("12.004"))
            self.assertEqual(ctx.prec, 3)

    def test_extreme_partial_close_keeps_remaining_basis(self):
        size = D("999999999999999999999999999999")
        p = Position().fill(D("1e30"), D(1)).fill(size.copy_negate(), D(2))
        self.assertEqual(p.qty, 1)
        self.assertEqual(p.unrealized, 0)
        self.assertEqual(p.realized, size)

    def test_large_and_small_cash_flows(self):
        with localcontext() as ctx:
            ctx.prec = 4
            p = Position().fill(D("100.01"), D("1234.56"), D("0.00005"))
            p = p.fill(D("-100.01"), D("1234.57"), D("0.00002"))
            self.assertEqual(p.realized, D("1.0001"))
            self.assertEqual(p.net, D("1.00003"))

    def test_invalid_state(self):
        for kwargs in (
            {"qty": D(1)}, {"average_price": D(1)}, {"mark": D(-1)},
            {"qty": D(-2), "average_price": D(-1)}, {"fees": D("NaN")},
            {"realized": D("Infinity")}, {"funding": D("-Infinity")},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                Position(**kwargs)

    def test_invalid_updates(self):
        p = Position()
        for qty, price, fee in ((0, 1, 0), (1, 0, 0), (1, 1, "NaN"), ("Infinity", 1, 0)):
            with self.subTest(qty=qty, price=price, fee=fee), self.assertRaises(ValueError):
                p.fill(D(qty), D(price), D(fee))
        with self.assertRaises(ValueError):
            p.marked(D(0))
        with self.assertRaises(ValueError):
            p.funded(D("NaN"))
        with self.assertRaises(TypeError):
            p.fill(D(1), 1.5)
