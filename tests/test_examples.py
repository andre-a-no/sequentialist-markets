"""Execute each documented example independently."""

import re
import unittest
from pathlib import Path


class Examples(unittest.TestCase):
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
