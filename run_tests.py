#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""运行回归测试：python run_tests.py [--fast]

    python run_tests.py          # 全部离线测试（交付/打包前必跑，约 8 分钟）
    python run_tests.py --fast   # 核心/发布一致性快速子集（不含 Tk，约 1 分钟）

不联网、不读取真实 Cookie；无图形环境时 GUI 测试自动跳过。
"""
import os
import sys
import unittest

# --fast 白名单：不依赖 Tk 的核心、数据与发布一致性用例。
# 新增“无 GUI 的核心用例”时把它加进来；GUI 与慢用例（截图、模拟缩放等）不进快速子集。
FAST_MODULES = (
    "test_accounts", "test_bump_version", "test_make_release", "test_client", "test_core", "test_diagnostics",
    "test_domains", "test_download", "test_fault_matrix", "test_health", "test_kindle",
    "test_naming", "test_proxy_secrets", "test_proxy_tools", "test_queue", "test_release",
    "test_reliability", "test_rename", "test_resilience", "test_second_batch",
    "test_server_errors", "test_services", "test_storage_migration", "test_tls_errors",
    "test_review_ab.ReviewDataTest", "test_review_c.CatalogCoreTest",
    "test_douban_recovery.RecoveryCookiesTest", "test_douban_recovery.HttpRecoveryTest",
    "test_douban_recovery.BrowserProcessTest",
)


def build_suite(here: str, *, fast: bool = False) -> unittest.TestSuite:
    loader = unittest.defaultTestLoader
    if not fast:
        return loader.discover(os.path.join(here, "tests"), top_level_dir=here)
    suite = unittest.TestSuite()
    for name in FAST_MODULES:
        module = "tests.zlib." + name
        try:
            suite.addTests(loader.loadTestsFromName(module))
        except Exception as exc:  # noqa: BLE001 - 白名单写错时直接报清楚
            raise SystemExit("快速子集缺少模块 %s：%s" % (module, exc))
    return suite


if __name__ == "__main__":
    arguments = [arg for arg in sys.argv[1:] if arg != "--fast"]
    if arguments:
        print(__doc__)
        sys.exit(2)
    root = os.path.dirname(os.path.abspath(__file__))
    sys.path.insert(0, root)
    result = unittest.TextTestRunner(verbosity=1).run(build_suite(root, fast="--fast" in sys.argv[1:]))
    sys.exit(0 if result.wasSuccessful() else 1)
