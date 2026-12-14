import unittest
from decimal import Decimal as D, localcontext

from sequentialist_markets import (
    DepthUpdate, Funding, Level, Mark, PaperBook, PaperPortfolio, Position, SequenceError, Snapshot, Trade,
)


class RestingTests(unittest.TestCase):
    def setUp(self):
        self.book = PaperBook("X")

    def test_touch_is_not_a_fill_and_wrong_aggressor_does_not_count(self):
        b = self.book
        b.submit("b", "buy", D(5), limit=D(10))
        self.assertEqual(b.apply(Trade("X", 0, "buy", D(9), D(5))), ())
        self.assertEqual(b.apply(Trade("X", 1, "sell", D(10), D(100))), ())
        self.assertEqual(b.order("b").last_touch, 1)
        self.assertEqual(b.order("b").status, "open")
        self.assertEqual(b.apply(Mark("X", 2, D(8))), ())
        self.assertEqual(b.position.qty, 0)
        self.assertEqual(b.depth().bids, (Level(D(10), D(0), D(5)),))

    def test_price_priority_then_fifo_partial_and_cancellation(self):
        b = self.book
        for key, price in (("low", 6), ("first", 7), ("next", 7)):
            b.submit(key, "buy", D(2), limit=D(price))
        fills = b.apply(Trade("X", 21, "sell", D(5), D(3)))
        self.assertEqual([(f.order_id, f.price, f.quantity) for f in fills],
                         [("first", D(7), D(2)), ("next", D(7), D(1))])
        self.assertEqual(b.order("next").status, "partial")
        self.assertEqual(b.cancel("next").remaining, 1)
        self.assertEqual(b.order("next").filled, 1)
        self.assertEqual(b.apply(Trade("X", 22, "sell", D(5), D(8)))[0].quantity, 2)
        self.assertFalse(b.open_orders)
        self.assertFalse(b.depth().bids)
        self.assertEqual(b.position.qty, 5)
        self.assertEqual(b.position.net, -8)

    def test_sell_sweep_stops_before_touch(self):
        b = self.book
        for price in (6, 4, 5):
            b.submit(str(price), "sell", D(1), limit=D(price))
        fills = b.apply(Trade("X", 9, "buy", D(6), D(30)))
        self.assertEqual([x.order_id for x in fills], ["4", "5"])
        self.assertEqual(b.order("6").last_touch, 9)
        self.assertEqual(b.position.qty, -2)
        self.assertEqual(b.position.net, -3)

    def test_reduce_only_and_reversal(self):
        b = PaperBook("X", position=Position().fill(D(2), D(8)))
        b.submit("exit", "sell", D(2), limit=D(10), reduce_only=True)
        b.submit("other", "sell", D(2), limit=D(10), reduce_only=True)
        b.submit("new", "sell", D(1), limit=D(10))
        fills = b.apply(Trade("X", 1, "buy", D(12), D(3)))
        self.assertEqual([f.order_id for f in fills], ["exit", "new"])
        self.assertEqual((fills[0].closed_quantity, fills[0].realized), (2, 4))
        self.assertEqual(fills[0].position_after, 0)
        self.assertEqual(b.order("other").cancel_reason, "position_closed")
        self.assertEqual(b.position.qty, -1)
        self.assertEqual(b.position.net, 2)

    def test_reduce_only_resized_at_execution(self):
        b = PaperBook("X", position=Position().fill(D(-3), D(6)))
        b.submit("first", "buy", D(2), limit=D(5))
        b.submit("exit", "buy", D(3), limit=D(4), reduce_only=True)
        b.apply(Trade("X", 1, "sell", D(3), D(10)))
        self.assertEqual(b.position.qty, 0)
        self.assertEqual(b.order("exit").status, "cancelled")
        self.assertEqual(b.order("exit").filled, 1)
        self.assertEqual(b.order("exit").remaining, 2)
        self.assertEqual(b.position.realized, 4)
        self.assertFalse(b.open_orders)

    def test_rejections_do_not_mutate(self):
        b = self.book
        b.submit("a", "sell", D(1), limit=D(7))
        for args, kwargs in [
            (("a", "sell", D(1)), {"limit":D(7)}),
            (("b", "buy", D(1)), {"limit":D(7)}),
            (("b", "sell", D(1)), {"limit":D(8), "reduce_only":True}),
            (("b", "buy", D(0)), {"limit":D(3)}),
            (("b", "sell", D(1)), {}),
        ]:
            with self.assertRaises(ValueError):
                b.submit(*args, **kwargs)
        self.assertEqual(len(b.open_orders), 1)
        self.assertFalse(b.recent_fills)


class FeedTests(unittest.TestCase):
    def test_taker_maker_and_exit_accounting(self):
        b = PaperBook("X", maker_fee=D("-0.001"), taker_fee=D("0.002"))
        b.apply(Snapshot("X", 2, ((D(9),D(2)),), ((D(10),D(1)), (D(11),D(4)))))
        entered = b.submit("in", "buy", D(3), limit=D(10))
        self.assertEqual(entered.order.status, "partial")
        self.assertEqual(entered.fills[0].liquidity, "taker")
        self.assertEqual(b.depth().bids[0].own, 2)
        maker, = b.apply(Trade("X", 3, "sell", D(9), D(2)))
        self.assertEqual(maker.fee, D("-0.02"))
        self.assertEqual(b.position.fees, 0)
        self.assertEqual(b.position.unrealized, -3)
        b.apply(Funding("X", 4, D(10), D("0.01")))
        self.assertEqual(b.position.funding, D("-0.3"))
        b.submit("out", "sell", D(3), limit=D(12), reduce_only=True)
        b.apply(Trade("X", 5, "buy", D(12), D(9)))
        self.assertEqual(b.position.qty, 3)
        fill, = b.apply(Trade("X", 6, "buy", D(13), D(4)))
        self.assertEqual(fill.evidence, "trade_through")
        self.assertEqual(fill.closed_quantity, 3)
        self.assertEqual(b.position.realized, 6)
        self.assertEqual(b.position.net, D("5.736"))
        self.assertEqual(b.position.qty, 0)

    def test_walk_depth_market_cancels_remainder(self):
        b = PaperBook("X")
        b.apply(Snapshot("X", 2, (), ((D(12),D(3)),(D(11),D(2)))))
        with self.assertRaises(ValueError):
            b.submit("x", "buy", D(1), limit=D(11), post_only=True)
        result = b.submit("x", "buy", D(7))
        self.assertEqual([f.price for f in result.fills],[11,12])
        self.assertEqual(result.order.cancel_reason, "insufficient_depth")
        self.assertEqual(result.order.remaining, 2)
        self.assertEqual(b.position.average_price, D("11.6"))
        self.assertFalse(b.depth().asks)
        self.assertFalse(b.open_orders)
        self.assertEqual(b.submit("empty", "buy", D(1)).order.filled, 0)

    def test_refresh_does_not_recycle_size(self):
        b = PaperBook("X")
        bids = ((D(8),D(4)),)
        b.apply(Snapshot("X", 1, bids, ()))
        b.submit("a", "sell", D(3))
        b.apply(DepthUpdate("X", 2, bids=bids))
        b.apply(Snapshot("X", 3, bids, ()))
        self.assertEqual(b.depth().bids[0].external, 1)
        b.apply(DepthUpdate("X", 4, bids=((D(8),D(7)),)))
        self.assertEqual(b.depth().bids[0].external, 4)
        b.apply(DepthUpdate("X", 5, bids=((D(8),D(0)),)))
        self.assertFalse(b.depth().bids)

    def test_trade_depletes_market_but_quotes_cannot_fill_passive_orders(self):
        b = PaperBook("X")
        b.apply(Snapshot("X",1,(),((D(9),D(2)),(D(10),D(3)))))
        b.submit("x","sell",D(2),limit=D(10))
        b.apply(Trade("X",2,"buy",D(10),D(1)))
        self.assertEqual(b.depth().asks,(Level(D(10),D(2),D(2)),))
        b.apply(Snapshot("X",3,((D(11),D(1)),),()))
        self.assertEqual(b.order("x").remaining,2)
        self.assertFalse(b.recent_fills)

    def test_gap_requires_contiguous_replay(self):
        b = PaperBook("X")
        b.apply(Mark("X", 40, D(10)))
        b.submit("a", "sell", D(2), limit=D(11))
        trade = Trade("X", 42, "buy", D(12), D(1))
        with self.assertRaises(SequenceError):
            b.apply(trade)
        self.assertFalse(b.synchronized)
        with self.assertRaises(SequenceError):
            b.cancel("a")
        b.apply(Mark("X", 41, D(11)))
        self.assertFalse(b.synchronized)
        self.assertEqual(len(b.apply(trade)),1)
        self.assertTrue(b.synchronized)
        with self.assertRaises(SequenceError):
            b.apply(trade)
        self.assertEqual(b.position.qty,-1)

    def test_invalid_input_is_atomic(self):
        b = PaperBook("X")
        with self.assertRaises(ValueError):
            b.apply(DepthUpdate("X",1))
        b.apply(Snapshot("X",1,((D(5),D(1)),),((D(6),D(2)),)))
        state = b.depth()
        for bad in [
            DepthUpdate("X",2,bids=((D(7),D(1)),)),
            DepthUpdate("X",2,bids=((D(5),D(0)),),asks=((D(7),D(-1)),)),
            Trade("X",2,"buy",D(5),D("NaN")),
            Funding("X",2,D(0),D(1)),
            Mark("Y",2,D(5)),
        ]:
            with self.assertRaises(ValueError):
                b.apply(bad)
            self.assertEqual(b.sequence,1)
            self.assertEqual(b.depth(),state)

    def test_bounded_history_and_small_context(self):
        b = PaperBook("X",history=2)
        with localcontext() as ctx:
            ctx.prec = 3
            b.apply(Snapshot("X",1,(),((D(10),D("105.501")),)))
            for i in range(3):
                b.submit(str(i),"buy",D("0.0007"))
            self.assertEqual(b.depth().asks[0].external,D("105.4989"))
            self.assertEqual(b.position.qty,D(".0021"))
        self.assertEqual(len(b.recent_fills),2)
        self.assertEqual(len(b.closed_orders),2)
        with self.assertRaises(KeyError):
            b.order("0")


class PortfolioTests(unittest.TestCase):
    def test_books_are_isolated_and_net_reconciles(self):
        p = PaperPortfolio([PaperBook("X", maker_fee=D("0.01")), PaperBook("Y")])
        p["X"].submit("a", "buy", D(2), limit=D(10))
        p["Y"].submit("a", "sell", D(1), limit=D(20))
        p.apply(Trade("X", 7, "sell", D(9), D(5)))
        p.apply(Trade("Y", 15, "buy", D(22), D(1)))
        p.apply(Funding("Y", 16, D(22), D("0.01")))
        p.apply(Mark("X", 8, D(12)))
        self.assertEqual(p.pnl.unrealized, 2)
        self.assertEqual(p.pnl.funding, D(".22"))
        self.assertEqual(p.pnl.net, D("2.02"))
        self.assertEqual(p.pnl.net, p["X"].position.net + p["Y"].position.net)
        with self.assertRaises(SequenceError):
            p.apply(Mark("Y", 18, D(21)))
        self.assertFalse(p.synchronized)
        with self.assertRaises(KeyError):
            p.apply(Mark("Z", 1, D(21)))
        with self.assertRaises(ValueError):
            PaperPortfolio([p["X"],p["X"]])

    def test_partial_and_complete_closes(self):
        b = PaperBook("X",position=Position(qty=D(2),average_price=D(8)))
        b.submit("a","sell",D(4),limit=D(9))
        partial, = b.apply(Trade("X",1,"buy",D(10),D(1)))
        reversal, = b.apply(Trade("X",2,"buy",D(10),D(3)))
        self.assertFalse(partial.closed_position)
        self.assertTrue(reversal.closed_position)
        self.assertEqual(reversal.closed_quantity,1)
        self.assertEqual(reversal.position_after,-2)
