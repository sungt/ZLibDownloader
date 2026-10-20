# -*- coding: utf-8 -*-
"""run_tests.py 并行模式：分组均衡、失败用例 ID 解析（打包脚本靠它决定是否重跑与停止）。"""

import unittest

import run_tests


class RunTestsTest(unittest.TestCase):
    def test_split_groups_balances_and_keeps_every_module(self):
        modules = ["m%d" % i for i in range(9)]
        groups = run_tests.split_groups(modules, 4)
        self.assertEqual(sorted(sum(groups, [])), sorted(modules))
        self.assertLessEqual(max(map(len, groups)) - min(map(len, groups)), 1)
        self.assertEqual(run_tests.split_groups(["a"], 4), [["a"]])

    def test_parse_output_reads_counts_and_failed_ids(self):
        text = ("....F.E\n======\nFAIL: test_a (tests.zlib.test_x.Case.test_a)\n文档\n------\n"
                "ERROR: test_b (tests.zlib.test_y.Other) (page='queue')\n------\n"
                "Ran 7 tests in 1.234s\n\nFAILED (failures=1, errors=1, skipped=2)\n")
        ran, skipped, failed = run_tests.parse_output(text)
        self.assertEqual((ran, skipped), (7, 2))
        self.assertEqual(failed, ["tests.zlib.test_x.Case.test_a", "tests.zlib.test_y.Other.test_b"])

    def test_every_test_module_is_discovered(self):
        import os
        modules = run_tests.test_modules(os.path.dirname(os.path.abspath(run_tests.__file__)))
        self.assertIn("tests.zlib.test_run_tests", modules)
        self.assertTrue(all(name.startswith("tests.zlib.test_") for name in modules))


if __name__ == "__main__":
    unittest.main()
