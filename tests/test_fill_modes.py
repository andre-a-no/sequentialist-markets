import unittest
from decimal import Decimal as D

from sequentialist_markets import DepthUpdate, PaperBook, Position, Snapshot, Trade


class FillModeTests(unittest.TestCase):
    def test_strict_is_default(self):
        for kwargs in ({}, {"fill_mode": "strict"}):
            with self.subTest(kwargs=kwargs):
                book = PaperBook("X", **kwargs)
                book.apply(Snapshot("X", 0, (), ()))
                book.submit("a", "buy", D(1), limit=D(5))
                self.assertEqual(book.apply(Trade("X", 1, "sell", D(5), D(8))), ())
                self.assertEqual(book.order("a").last_touch, 1)
                (fill,) = book.apply(Trade("X", 2, "sell", D(4), D(1)))
                self.assertEqual((fill.evidence, fill.price), ("trade_through", D(5)))

    def test_invalid_mode(self):
        with self.assertRaises(ValueError):
            PaperBook("X", fill_mode="unknown")

    def test_equal_price_maker_and_depth_taker_fees(self):
        for mode, quantity in (("queue", 3), ("touch", 2)):
            with self.subTest(mode=mode):
                book = PaperBook("X", fill_mode=mode, maker_fee=D("-0.01"), taker_fee=D("0.02"))
                book.apply(Snapshot("X", 1, ((D(5), D(1)),), ((D(6), D(1)),)))
                book.submit("a", "buy", D(2), limit=D(5))
                (maker,) = book.apply(Trade("X", 2, "sell", D(5), D(quantity)))
                self.assertEqual((maker.evidence, maker.liquidity), (mode, "maker"))
                self.assertEqual((maker.quantity, maker.fee), (D(2), D("-0.10")))
                (taker,) = book.submit("b", "buy", D(1)).fills
                self.assertEqual((taker.evidence, taker.liquidity), ("depth", "taker"))
                self.assertEqual(taker.fee, D("0.12"))
                self.assertEqual(book.position.fees, D("0.02"))

    def test_missing_depth_blocks_queue_but_not_through(self):
        book = PaperBook("X", fill_mode="queue")
        book.submit("a", "sell", D(1), limit=D(6))
        self.assertEqual(book.apply(Trade("X", 0, "buy", D(6), D(10))), ())
        (fill,) = book.apply(Trade("X", 1, "buy", D(7), D(1)))
        self.assertEqual((fill.evidence, fill.price), ("trade_through", D(6)))

    def test_touch_without_depth_respects_aggressor_and_volume(self):
        book = PaperBook("X", fill_mode="touch")
        book.submit("a", "sell", D(2), limit=D(5))
        self.assertEqual(book.apply(Trade("X", 0, "sell", D(5), D(3))), ())
        (fill,) = book.apply(Trade("X", 1, "buy", D(5), D("0.4")))
        self.assertEqual((fill.evidence, fill.quantity), ("touch", D("0.4")))
        self.assertEqual(book.order("a").remaining, D("1.6"))

    def test_touch_spends_only_residual_volume_on_external_depth(self):
        book = PaperBook("X", fill_mode="touch")
        book.apply(Snapshot("X", 0, (), ((D(7), D(5)),)))
        book.submit("a", "sell", D(2), limit=D(7), post_only=True)
        (fill,) = book.apply(Trade("X", 1, "buy", D(7), D(3)))
        self.assertEqual(fill.quantity, D(2))
        self.assertEqual(book.order("a").last_touch, 1)
        self.assertEqual(book.depth().asks[0].external, D(4))

    def test_one_print_shared_across_levels_and_fifo(self):
        for mode in ("touch", "queue"):
            for side, aggressor, better in (("buy", "sell", 6), ("sell", "buy", 4)):
                with self.subTest(mode=mode, side=side):
                    book = PaperBook("X", fill_mode=mode)
                    book.apply(Snapshot("X", 0, (), ()))
                    book.submit("first", side, D(1), limit=D(5))
                    book.submit("better", side, D(2), limit=D(better))
                    book.submit("last", side, D(3), limit=D(5))
                    fills = book.apply(Trade("X", 1, aggressor, D(5), D(4)))
                    self.assertEqual(
                        [(f.order_id, f.quantity, f.evidence) for f in fills],
                        [("better", D(2), "trade_through"),
                         ("first", D(1), mode), ("last", D(1), mode)],
                    )
                    self.assertEqual(book.order("last").remaining, D(2))

    def test_reduce_only_after_another_order_reduces_exposure(self):
        for mode in ("queue", "touch"):
            with self.subTest(mode=mode):
                book = PaperBook("X", fill_mode=mode, position=Position(D(3), D(5)))
                book.apply(Snapshot("X", 0, (), ()))
                book.submit("a", "sell", D(2), limit=D(6))
                book.submit("b", "sell", D(3), limit=D(6), reduce_only=True)
                book.submit("c", "sell", D(1), limit=D(6), reduce_only=True)
                fills = book.apply(Trade("X", 1, "buy", D(6), D(8)))
                self.assertEqual([(f.order_id, f.quantity) for f in fills], [("a", 2), ("b", 1)])
                self.assertTrue(fills[-1].closed_position)
                self.assertEqual(book.position.qty, 0)
                self.assertEqual(book.order("b").remaining, 2)
                self.assertEqual(book.order("c").cancel_reason, "position_closed")
                self.assertFalse(book.open_orders)


class QueuePriorityTests(unittest.TestCase):
    def test_first_snapshot_initializes_a_resting_order(self):
        book = PaperBook("X", fill_mode="queue")
        book.submit("a", "buy", D(3), limit=D(5))
        self.assertIsNone(book.order("a").external_ahead)
        self.assertEqual(book.apply(Trade("X", 1, "sell", D(5), D(8))), ())
        book.apply(Snapshot("X", 2, ((D(5), D(2)),), ()))
        self.assertEqual(book.order("a").external_ahead, D(2))
        (fill,) = book.apply(Trade("X", 3, "sell", D(5), D(3)))
        self.assertEqual(fill.quantity, D(1))
        self.assertEqual(book.order("a").external_ahead, D(0))

    def test_shared_queue_ahead_is_spent_only_once(self):
        book = PaperBook("X", fill_mode="queue")
        book.apply(Snapshot("X", 0, ((D(5), D(3)),), ()))
        for key in ("first", "second"):
            book.submit(key, "buy", D(2), limit=D(5))
        self.assertEqual(book.apply(Trade("X", 1, "sell", D(5), D(2))), ())
        self.assertEqual([o.external_ahead for o in book.open_orders], [D(1), D(1)])
        fills = book.apply(Trade("X", 2, "sell", D(5), D(4)))
        self.assertEqual([(f.order_id, f.quantity) for f in fills],
                         [("first", D(2)), ("second", D(1))])
        self.assertEqual(book.depth().bids[0].external, D(0))

    def test_sweep_clears_external_priority_even_if_local_orders_remain(self):
        book = PaperBook("X", fill_mode="queue")
        book.apply(Snapshot("X", 0, ((D(5), D(7)),), ()))
        book.submit("a", "buy", D(1), limit=D(6))
        book.submit("b", "buy", D(1), limit=D(5))
        book.apply(Trade("X", 1, "sell", D(4), D(1)))
        self.assertEqual(book.order("b").external_ahead, D(0))
        (fill,) = book.apply(Trade("X", 2, "sell", D(5), D(1)))
        self.assertEqual(fill.order_id, "b")

    def test_only_unused_print_volume_advances_the_equal_price_queue(self):
        book = PaperBook("X", fill_mode="queue")
        book.apply(Snapshot("X", 0, ((D(5), D(2)),), ()))
        book.submit("better", "buy", D(2), limit=D(6))
        book.submit("equal", "buy", D(1), limit=D(5))
        (first,) = book.apply(Trade("X", 1, "sell", D(5), D(3)))
        self.assertEqual((first.order_id, first.quantity), ("better", D(2)))
        self.assertEqual(book.apply(Trade("X", 2, "sell", D(5), D(1))), ())
        (second,) = book.apply(Trade("X", 3, "sell", D(5), D(1)))
        self.assertEqual(second.order_id, "equal")

    def test_snapshot_ahead_is_depleted_across_prints(self):
        book = PaperBook("X", fill_mode="queue")
        book.apply(Snapshot("X", 0, (), ((D(7), D(3)),)))
        book.submit("a", "sell", D(2), limit=D(7))
        self.assertEqual(book.apply(Trade("X", 1, "buy", D(7), D(2))), ())
        (fill,) = book.apply(Trade("X", 2, "buy", D(7), D("1.5")))
        self.assertEqual((fill.evidence, fill.quantity), ("queue", D("0.5")))
        self.assertEqual(book.position.qty, D("-0.5"))

    def test_new_public_size_is_between_local_orders(self):
        book = PaperBook("X", fill_mode="queue")
        book.apply(Snapshot("X", 0, ((D(5), D(2)),), ()))
        book.submit("early", "buy", D(1), limit=D(5))
        book.apply(DepthUpdate("X", 1, bids=((D(5), D(4)),)))
        book.submit("late", "buy", D(1), limit=D(5))
        (first,) = book.apply(Trade("X", 2, "sell", D(5), D(3)))
        self.assertEqual(first.order_id, "early")
        self.assertEqual(book.apply(Trade("X", 3, "sell", D(5), D(2))), ())
        (last,) = book.apply(Trade("X", 4, "sell", D(5), D(1)))
        self.assertEqual(last.order_id, "late")

    def test_quote_reduction_removes_later_size_first(self):
        book = PaperBook("X", fill_mode="queue")
        book.apply(Snapshot("X", 0, ((D(5), D(3)),), ()))
        book.submit("a", "buy", D(1), limit=D(5))
        book.apply(DepthUpdate("X", 1, bids=((D(5), D(6)),)))
        book.apply(DepthUpdate("X", 2, bids=((D(5), D(4)),)))
        self.assertEqual(book.apply(Trade("X", 3, "sell", D(5), D(3))), ())
        (fill,) = book.apply(Trade("X", 4, "sell", D(5), D(1)))
        self.assertEqual(fill.order_id, "a")

    def test_quote_reduction_caps_ahead_and_cancel_preserves_external_priority(self):
        book = PaperBook("X", fill_mode="queue")
        book.apply(Snapshot("X", 0, (), ((D(8), D(5)),)))
        book.submit("a", "sell", D(2), limit=D(8))
        book.submit("b", "sell", D(2), limit=D(8))
        book.cancel("a")
        book.apply(DepthUpdate("X", 1, asks=((D(8), D(1)),)))
        (fill,) = book.apply(Trade("X", 2, "buy", D(8), D(2)))
        self.assertEqual((fill.order_id, fill.quantity), ("b", D(1)))
        self.assertEqual(book.order("a").filled, 0)
