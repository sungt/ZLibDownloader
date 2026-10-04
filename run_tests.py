#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""运行全部测试：python run_tests.py   （不联网、不读取真实 Cookie；无图形环境时 GUI 测试自动跳过）"""
import os
import sys
import unittest

if __name__ == "__main__":
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path.insert(0, here)
    suite = unittest.defaultTestLoader.discover(os.path.join(here, "tests"), top_level_dir=here)
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
