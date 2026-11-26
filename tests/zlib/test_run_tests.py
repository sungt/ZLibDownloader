# -*- coding: utf-8 -*-
"""run_tests.py 并行模式：分组均衡、失败用例 ID 解析（打包脚本靠它决定是否重跑与停止）。"""

import unittest
from unittest import mock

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


class RunTestsDebugModeTest(unittest.TestCase):
    """调试模式：子进程不弹控制台、输出同时落盘、参数解析。"""

    def test_subprocess_flags_hide_console_and_feed_devnull(self):
        import os
        import subprocess
        flags = run_tests.subprocess_flags()
        self.assertIs(flags["stdin"], subprocess.DEVNULL)
        self.assertEqual(flags["env"]["PYTHONIOENCODING"], "utf-8")
        if os.name == "nt":
            self.assertEqual(flags["creationflags"], subprocess.CREATE_NO_WINDOW)
            self.assertTrue(flags["startupinfo"].dwFlags & subprocess.STARTF_USESHOWWINDOW)

    def test_parse_args_supports_debug_switches(self):
        options = run_tests._parse_args([])
        self.assertFalse(options["foreground"])
        self.assertTrue(options["log"].endswith("dev-test.log"))
        self.assertTrue(run_tests._parse_args(["--foreground"])["foreground"])
        self.assertTrue(run_tests._parse_args(["--no-log"])["log_off"])
        self.assertEqual(run_tests._parse_args(["--log", "x.log"])["log"], "x.log")
        self.assertEqual(run_tests._parse_args(["--log=y.log"])["log"], "y.log")
        self.assertEqual(run_tests._parse_args(["--parallel", "3"])["parallel"], 3)
        self.assertIsNone(run_tests._parse_args(["--bogus"]))

    def test_tee_writes_to_console_and_log(self):
        import io
        primary, log = io.StringIO(), io.StringIO()
        tee = run_tests.Tee(primary, log)
        tee.write("hello")
        tee.flush()
        self.assertEqual(primary.getvalue(), "hello")
        self.assertEqual(log.getvalue(), "hello")
        broken_log = mock.Mock()
        broken_log.write.side_effect = OSError("磁盘满")
        run_tests.Tee(primary, broken_log).write("still ok")
        self.assertIn("still ok", primary.getvalue())

    def test_main_keeps_full_log_and_summary_when_a_test_fails(self):
        """失败的完整堆栈要进日志，失败 ID/退出码要进汇总（供自动分析）。"""
        import io
        import json
        import os
        import sys
        import tempfile

        class Broken(unittest.TestCase):
            def test_boom(self):
                self.assertTrue(False, "故意失败，用于验证日志与汇总")

        suite = unittest.TestSuite([Broken("test_boom")])
        with tempfile.TemporaryDirectory() as folder:
            log = os.path.join(folder, "dev.log")
            with mock.patch.object(run_tests, "build_suite", return_value=suite),                     mock.patch.object(sys, "stderr", io.StringIO()):
                code = run_tests.main(["--log", log])
            self.assertEqual(code, 1)
            with open(log, encoding="utf-8") as handle:
                text = handle.read()
            self.assertIn("FAILED", text)
            self.assertIn("AssertionError", text, "完整异常堆栈要留在日志里")
            with open(os.path.join(folder, "dev-summary.json"), encoding="utf-8") as handle:
                summary = json.load(handle)
            self.assertEqual(summary["exit_code"], 1)
            self.assertEqual(len(summary["failed"]), 1)
            self.assertIn("Broken.test_boom", summary["failed"][0])

    def test_write_summary_is_json(self):
        import json
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "sub", "summary.json")
            run_tests.write_summary(path, {"tests": 3, "failed": ["a.b"]})
            with open(path, encoding="utf-8") as handle:
                self.assertEqual(json.load(handle)["failed"], ["a.b"])


if __name__ == "__main__":
    unittest.main()
