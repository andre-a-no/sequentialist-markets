"""Computation graph invariants on synthetic inputs."""

import unittest
from dataclasses import FrozenInstanceError
from decimal import Decimal as D, localcontext

from sequentialist_markets import BookView, Context, Depth, Level, Mark, Position, Trade
from sequentialist_markets.graph import ComputationGraph, parse_decimal


def expression(op, *args):
    return {"op": op, "args": list(args)}


def snapshot(*prices):
    mark = D(prices[-1]) if prices else None
    depth = Depth(
        (Level(D(9), D(0), D(3)), Level(D(8), D(2), D(0))),
        (Level(D(11), D(0), D(1)),),
    )
    view = BookView(3, Position(D(-1), D(8), mark=mark), (), depth, True, tuple(map(D, prices)))
    return Context(Trade("X", 3, "sell", D(9), D(1)), (), {"X": view}, None)


class GraphTests(unittest.TestCase):
    def test_exact_literals(self):
        self.assertEqual(parse_decimal(10), D(10))
        self.assertEqual(parse_decimal("-1.023e-3"), D("-.001023"))
        for bad in (False, None, 2.5, "NaN", "Infinity", "", "2_0", "1/2", [], {}):
            with self.subTest(value=bad), self.assertRaises(ValueError):
                parse_decimal(bad)

    def test_forward_references_diamond_evaluates_once_and_snapshots_configuration(self):
        nodes = {
            "diff": expression("sub", "twice", "absolute"),
            "twice": expression("add", "x", "x"),
            "absolute": expression("abs", "x"),
            "x": {"op": "mark", "symbol": "X"},
        }
        graph = ComputationGraph(nodes)
        nodes["x"]["symbol"] = "Y"
        nodes["diff"]["args"].reverse()
        self.assertEqual(graph.order[0], "x")
        self.assertEqual(graph.order[-1], "diff")
        self.assertEqual(graph.symbols, {"X"})

        class Reads(dict):
            count = 0

            def __getitem__(self, symbol):
                self.count += 1
                return super().__getitem__(symbol)

        reads = Reads(snapshot(7).books)
        values = graph.evaluate(Context(Mark("X", 3, D(7)), (), reads, None))
        self.assertEqual(reads.count, 1)
        self.assertEqual(values["diff"], D(7))
        self.assertEqual(graph.evaluate(snapshot(9))["diff"], D(9))
        self.assertEqual(values["diff"], D(7))
        with self.assertRaises(TypeError):
            values["diff"] = D(0)
        with self.assertRaises(TypeError):
            graph.types["diff"] = "bool"
        with self.assertRaises(FrozenInstanceError):
            graph.history = 4

    def test_sources_external_depth_events_and_trailing_windows(self):
        graph = ComputationGraph(
            {
                "bid": {"op": "bid", "symbol": "X"},
                "ask": {"op": "ask", "symbol": "X"},
                "pos": {"op": "position", "symbol": "X"},
                "trade": {"op": "event", "type": "trade"},
                "foreign": {"op": "event", "type": "trade", "symbol": "Y"},
                "mark": {"op": "event", "type": "mark", "symbol": "X"},
                "previous": {"op": "lag", "symbol": "X", "periods": 1},
                "low": {"op": "min", "symbol": "X", "window": 2},
                "high": {"op": "max", "symbol": "X", "window": 2},
                "mean": {"op": "mean", "symbol": "X", "window": 3},
            }
        )
        self.assertEqual(graph.history, 3)
        self.assertEqual(graph.symbols, {"X", "Y"})
        self.assertEqual(graph.types["trade"], "bool")
        self.assertEqual(graph.types["bid"], "number")
        self.assertEqual(
            graph.evaluate(snapshot(1, 10, 5, 9)),
            {
                "bid": D(8),
                "ask": None,
                "pos": D(-1),
                "trade": True,
                "foreign": False,
                "mark": False,
                "previous": D(5),
                "low": D(5),
                "high": D(9),
                "mean": D(8),
            },
        )
        warmup = graph.evaluate(snapshot(8))
        for node in ("previous", "low", "high", "mean"):
            self.assertIsNone(warmup[node])

    def test_decimal_context_and_boolean_expressions(self):
        graph = ComputationGraph(
            {
                "a": {"op": "const", "value": "3.421"},
                "b": {"op": "const", "value": 2},
                "prod": expression("mul", "a", "b"),
                "half": expression("div", "a", "b"),
                "up": expression("gt", "prod", "a"),
                "down": expression("lt", "half", "a"),
                "ge": expression("gte", "a", "a"),
                "le": expression("lte", "a", "b"),
                "equal": expression("eq", "up", "down"),
                "both": expression("and", "up", "down"),
                "either": expression("or", "down", "le"),
            }
        )
        with localcontext() as ctx:
            ctx.prec = 2
            values = graph.evaluate(snapshot())
        self.assertEqual(values["prod"], D("6.842"))
        self.assertEqual(values["half"], D("1.7105"))
        self.assertIs(values["le"], False)
        for key in ("up", "down", "ge", "equal", "both", "either"):
            self.assertIs(values[key], True)

    def test_missing_values_never_become_zero_or_negated_signals(self):
        graph = ComputationGraph(
            {
                "zero": {"op": "const", "value": 0},
                "yes": {"op": "const", "value": True},
                "no": {"op": "const", "value": False},
                "x": {"op": "mark", "symbol": "X"},
                "a": expression("div", "zero", "zero"),
                "b": expression("available", "a"),
                "test": expression("eq", "x", "a"),
                "negative": expression("not", "test"),
                "blocked": expression("and", "test", "no"),
                "allowed": expression("or", "yes", "test"),
                "pending": expression("and", "yes", "test"),
                "unknown": expression("if", "test", "zero", "x"),
                "fallback": expression("if", "b", "a", "zero"),
            }
        )
        values = graph.evaluate(snapshot())
        for key in ("x", "a", "test", "negative", "pending", "unknown"):
            self.assertIsNone(values[key])
        self.assertIs(values["b"], False)
        self.assertIs(values["blocked"], False)
        self.assertIs(values["allowed"], True)
        self.assertEqual(values["fallback"], D(0))

    def test_reject_invalid_nodes_and_cycles_before_evaluation(self):
        for bad in (
            None,
            {},
            {"op": []},
            {"op": "const", "value": 2.1},
            {"op": "const", "value": 1, "extra": 0},
            {"op": "mark", "symbol": " "},
            {"op": "event", "type": "unknown"},
            {"op": "max", "symbol": "X", "window": True},
            {"op": "min", "symbol": "X", "window": 0},
            {"op": "lag", "symbol": "X", "periods": -1},
            {"op": "not", "args": "a"},
            expression("abs", "missing"),
            expression("abs", "x"),
            expression("eval", "a"),
            expression("not", "a"),
            expression("add", "a"),
            expression("gt", "a", "b"),
            expression("if", "b", "a", "b"),
            expression("and", "b", "a"),
            expression("available", "a", "b"),
        ):
            with self.subTest(spec=bad), self.assertRaises(ValueError):
                ComputationGraph(
                    {
                        "a": {"op": "const", "value": 2},
                        "b": {"op": "const", "value": True},
                        "x": bad,
                    }
                )
        with self.assertRaisesRegex(ValueError, "cycle"):
            ComputationGraph({"x": expression("abs", "y"), "y": expression("abs", "x")})
