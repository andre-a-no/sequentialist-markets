"""Execute each documented example independently."""

import re
import unittest
from decimal import Decimal as D
from pathlib import Path

from sequentialist_markets import Mark, PaperBook, StrategyGraph, Trade


class Examples(unittest.TestCase):
    def test_two_sided_grid_from_json(self):
        source = Path(__file__).resolve().parents[1] / "examples" / "grid.json"
        spec = StrategyGraph.from_json(source.read_text(encoding="utf-8"))
        book = PaperBook("X")
        run = spec.build().start([book])
        run.apply(Mark("X", 0, D(100)))
        self.assertEqual([o.limit for o in book.open_orders], [99, 98, 101, 102])
        step = run.apply(Trade("X", 1, "sell", D(97), D("1.5")))
        self.assertEqual([(f.key, f.quantity) for f in step.fills], [("b1", 1), ("b2", D(".5"))])
        # Rearming b1 could take the long to 3 units. The two asks cannot fund it.
        prior = book.open_orders
        self.assertIn("gross", run.apply(Mark("X", 2, D(100))).reason)
        self.assertEqual(book.open_orders, prior)

    def test_examples(self):
        root = Path(__file__).resolve().parents[1]
        for name in (
            "README.md",
            "docs/paper-book.md",
            "docs/strategy-builder.md",
            "docs/strategy-builder.ru.md",
        ):
            text = (root / name).read_text(encoding="utf-8")
            blocks = re.findall(r"```python\n(.*?)\n```", text, re.DOTALL)
            self.assertTrue(blocks)
            for i, block in enumerate(blocks):
                with self.subTest(file=name, block=i):
                    exec(compile(block, name, "exec"), {})
