"""规则注入与升级后的旧内容清理。"""

from __future__ import annotations

import unittest

from tests._support import ROOT, ensure_plugin_package

ensure_plugin_package()

from astrbot_plugin_natural_chat import rules


class RulesTest(unittest.TestCase):
    def test_legacy_rules_are_replaced_once(self) -> None:
        legacy = (ROOT / "tests" / "fixtures" / "legacy-block-3.10.1.txt").read_text(encoding="utf-8")
        first = rules.rewrite_stable_rules(f"原人设\n\n{legacy}", enabled=True)
        second = rules.rewrite_stable_rules(first.text, enabled=True)

        self.assertIn(rules.STABLE_RULE_MARKER, first.text)
        self.assertNotIn("Human Chat Quality", first.text)
        self.assertEqual(second.text, first.text)


if __name__ == "__main__":
    unittest.main()
