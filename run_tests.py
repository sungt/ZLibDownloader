#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""运行回归测试：python run_tests.py [--fast | --parallel [N]] [--foreground] [--log PATH|--no-log]

    python run_tests.py              # 全部离线测试，单进程顺序执行（最稳，Windows 上较慢）
    python run_tests.py --parallel   # 全部离线测试，按模块分到多个进程并行（打包脚本默认用它）
    python run_tests.py --parallel 3 # 指定进程数（默认 min(4, CPU 数)）
    python run_tests.py --fast       # 核心/发布一致性快速子集（不含 Tk，约半分钟）
    python run_tests.py --foreground # 让 GUI 窗口正常显示并抢焦点（默认不抢焦点，便于边测边写代码）

调试时的默认行为（Windows）：
- 子测试进程用 CREATE_NO_WINDOW 启动，不会弹出命令行窗口；
- GUI 测试的 Tk 窗口带 WS_EX_NOACTIVATE，照常显示但不会抢走前台焦点（见 tests/zlib/desktop.py）；
- 完整输出同时写入 zlib-build/dev-test.log，结果汇总写入 zlib-build/dev-test-summary.json，
  方便跑完后再分析；用 --log 改路径、--no-log 关闭。
- --foreground 时窗口和人工运行一样会显示/激活，便于肉眼核对界面。

并行模式：每个进程跑一组测试模块，结束后汇总；有失败的用例会在单进程里**再按顺序重跑一次**，
重跑仍失败才算失败（机器繁忙导致的偶发失败不会挡住打包）。
最后一行与 unittest 相同（Ran N tests … / OK 或 FAILED），打包脚本据此判断。
不联网、不读取真实 Cookie；无图形环境时 GUI 测试自动跳过。
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest

# --fast 白名单：不依赖 Tk 的核心、数据与发布一致性用例。
# 新增“无 GUI 的核心用例”时把它加进来；GUI 与慢用例（截图、模拟缩放等）不进快速子集。
FAST_MODULES = (
    "test_accounts", "test_booklist", "test_bump_version", "test_make_release", "test_client", "test_core", "test_diagnostics",
    "test_domains", "test_download", "test_fault_matrix", "test_health", "test_kindle",
    "test_naming", "test_proxy_secrets", "test_proxy_tools", "test_queue", "test_release",
    "test_reliability", "test_rename", "test_resilience", "test_second_batch",
    "test_server_errors", "test_services", "test_storage_migration", "test_tls_errors", "test_watch_title", "test_run_tests", "test_v126_core", "test_v127_core", "test_v128_core", "test_file_clipboard.FileClipboardCoreTest", "test_site_block.SiteBlockCoreTest", "test_douban_route.DoubanRouteServiceTest", "test_newbook_rules.NewbookRulesCoreTest",
    "test_review_ab.ReviewDataTest", "test_review_c.CatalogCoreTest",
    "test_douban_recovery.RecoveryCookiesTest", "test_douban_recovery.HttpRecoveryTest",
    "test_douban_recovery.BrowserProcessTest",
    "test_vision.VisionUrlTest", "test_vision.VisionPayloadTest",
    "test_vision.VisionImageTest", "test_vision.VisionServiceTest",
    "test_vision.VisionSecretTest", "test_vision.VisionFlowTest",
    "test_vision.VisionGuiTest.test_page_builds_and_preview_copy_and_enqueue_are_wired",
    "test_vision.VisionGuiTest.test_recognize_updates_text_and_match_table_uses_search_service",
    "test_vision.VisionGuiTest.test_keep_add_merges_books_and_matches_only_new_titles",
    "test_vision.VisionGuiTest.test_clear_add_replaces_previous_images_titles_and_results",
    "test_vision.VisionGuiTest.test_clipboard_add_asks_keep_or_clear_and_preserves_choice",
    "test_vision.VisionGuiTest.test_ctrl_v_image_uses_shared_vision_paste_flow",
    "test_vision.VisionGuiTest.test_add_mode_dialog_buttons_return_explicit_choice",
    "test_vision.VisionGuiTest.test_ai_profiles_can_be_saved_switched_and_deleted_from_ui",
    "test_vision.VisionGuiTest.test_reveal_api_key_shows_plaintext_and_hides_again",
    "test_vision.VisionGuiTest.test_ai_test_button_is_in_bottom_action_bar",
    "test_vision.VisionGuiTest.test_resizable_panes_and_click_zoom_are_wired",
    "test_vision.VisionGuiTest.test_all_thumbnails_are_visible_and_click_targets_are_distinct",
    "test_vision.VisionGuiTest.test_resize_keeps_all_thumbnails_visible",
    "test_vision.VisionGuiTest.test_single_and_multiple_images_can_be_deleted",
    "test_vision.VisionGuiTest.test_only_checked_images_are_recognized",
    "test_vision.VisionGuiTest.test_results_are_grouped_and_colored_per_image",
    "test_vision.VisionGuiTest.test_result_table_rows_are_tagged_by_source_image",
    "test_vision.VisionGuiTest.test_manually_edited_book_list_still_drives_matching",
    "test_vision.VisionGuiTest.test_thumbnail_check_delete_and_focus_hitboxes_work",
    "test_vision.VisionGuiTest.test_popup_wheel_changes_rendered_image_size",
    "test_vision.VisionGuiTest.test_book_list_is_table_with_number_title_author_status",
    "test_vision.VisionGuiTest.test_unmatched_result_rows_have_copy_and_douban_menu",
    "test_vision.VisionGuiTest.test_clear_asks_confirmation_and_can_restore",
    "test_vision.VisionGuiTest.test_book_table_column_resize_matches_datatable",
    "test_vision.VisionGuiTest.test_popup_has_maximize_minimize_and_restores",
    "test_vision.VisionGuiTest.test_thumbnails_resize_with_mouse_wheel",
    "test_vision.VisionGuiTest.test_wrap_labels_follow_preview_width",
    "test_vision.VisionGuiTest.test_preview_pane_background_matches_table_surface",
    "test_vision.VisionGuiTest.test_edited_unmatched_book_can_be_rematched_from_context_menu",
    "test_vision.VisionGuiTest.test_two_tables_have_distinct_selection_styles",
    "test_vision.VisionGuiTest.test_add_book_writes_list_result_and_matches_only_new_title",
    "test_vision.VisionGuiTest.test_both_tables_have_selection_commands_and_confirmed_delete",
    "test_vision.VisionGuiTest.test_photo_popup_has_fit_crop_deskew_and_geometry_memory",
    "test_v128_gui.V128GuiTest.test_ctrl_v_image_continues_current_vision_results",
)

DEV_LOG = os.path.join("zlib-build", "dev-test.log")
_RAN = re.compile(r"^Ran (\d+) tests? in ([\d.]+)s", re.M)
_SKIPPED = re.compile(r"skipped=(\d+)")
_FAILED_ID = re.compile(r"^(?:FAIL|ERROR): \S+ \(([\w.]+)\)", re.M)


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


def test_modules(root: str):
    """全部测试模块（tests.zlib.test_*），按文件大小从大到小排列，便于均衡分组。"""
    folder = os.path.join(root, "tests", "zlib")
    names = [name[:-3] for name in os.listdir(folder) if name.startswith("test_") and name.endswith(".py")]
    names.sort(key=lambda name: os.path.getsize(os.path.join(folder, name + ".py")), reverse=True)
    return ["tests.zlib." + name for name in names]


def subprocess_flags() -> dict:
    """启动子测试进程时隐藏控制台窗口（Windows），并切断它读标准输入。

    窗口控制与程序自己发起的静默子进程共用 zlib_dl/winproc.py，避免两处规则不一致。
    """
    kwargs = {"stdin": subprocess.DEVNULL,
              "env": dict(os.environ, PYTHONIOENCODING="utf-8")}
    try:
        from zlib_dl.winproc import no_window_flags
        kwargs.update(no_window_flags())
    except Exception:  # noqa: BLE001 - 单独拷贝 run_tests.py 时也能跑（只是会弹控制台）
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return kwargs


class Tee:
    """把输出同时写到原来的流和日志文件；任一侧写失败都不影响另一侧。"""

    def __init__(self, primary, log):
        self._primary = primary
        self._log = log

    def write(self, data):
        try:
            self._log.write(data)
        except Exception:  # noqa: BLE001 - 日志写失败不能打断测试
            pass
        try:
            return self._primary.write(data)
        except Exception:  # noqa: BLE001
            return 0

    def flush(self):
        for stream in (self._log, self._primary):
            try:
                stream.flush()
            except Exception:  # noqa: BLE001
                pass

    def isatty(self):
        return False

    def __getattr__(self, name):
        return getattr(self._primary, name)


def open_log(path: str):
    folder = os.path.dirname(os.path.abspath(path))
    if folder:
        os.makedirs(folder, exist_ok=True)
    return open(path, "w", encoding="utf-8", errors="replace", buffering=1)


def write_summary(path: str, payload: dict) -> None:
    try:
        folder = os.path.dirname(os.path.abspath(path))
        if folder:
            os.makedirs(folder, exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
    except OSError as exc:
        print("写测试汇总失败：%s" % exc, file=sys.stderr)


def split_groups(modules, workers: int):
    """贪心分组：大文件先放进当前最轻的一组（文件大小粗略代表耗时）。"""
    groups = [[] for _ in range(max(1, workers))]
    loads = [0] * len(groups)
    for index, module in enumerate(modules):
        target = loads.index(min(loads))
        groups[target].append(module)
        loads[target] += len(modules) - index
    return [group for group in groups if group]


def parse_output(text: str):
    ran = sum(int(match.group(1)) for match in _RAN.finditer(text))
    skipped = sum(int(value) for value in _SKIPPED.findall(text))
    failed = []
    for match in _FAILED_ID.finditer(text):
        line = text[match.start():text.find("\n", match.start())]
        name = line.split(" ", 2)[1]
        # Python 3.11 起括号里已是完整用例 ID；更早的版本只有“模块.类”
        test_id = match.group(1) if match.group(1).endswith("." + name) else "%s.%s" % (match.group(1), name)
        if test_id not in failed:
            failed.append(test_id)
    return ran, skipped, failed


def run_parallel(root: str, workers: int):
    """并行跑全部模块；返回 (退出码, 统计)。统计供 --log 旁的 JSON 汇总使用。"""
    # 输出重定向到日志文件时沿用系统编码（Windows 为 GBK）；个别字符编不进去时用 ? 代替，不能让汇总本身报错
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass
    started = time.monotonic()
    groups = split_groups(test_modules(root), workers)
    common = subprocess_flags()
    processes = []
    for index, group in enumerate(groups):
        handle = tempfile.TemporaryFile(mode="w+b")
        process = subprocess.Popen([sys.executable, "-m", "unittest", *group], cwd=root,
                                   stdout=handle, stderr=subprocess.STDOUT, **common)
        processes.append((index, group, process, handle))
    print("并行运行 %d 组测试（共 %d 个模块）…" % (len(groups), sum(len(g) for g in groups)), flush=True)
    total_ran = total_skipped = 0
    failures, broken = [], []
    for index, group, process, handle in processes:
        code = process.wait()
        handle.seek(0)
        text = handle.read().decode("utf-8", "replace")
        handle.close()
        ran, skipped, failed = parse_output(text)
        total_ran += ran
        total_skipped += skipped
        print("\n===== 第 %d 组（%d 个模块，%d 个用例，退出码 %d）=====" % (index + 1, len(group), ran, code))
        print(text.rstrip())
        if code != 0:
            if failed:
                failures.extend(failed)
            else:
                broken.extend(group)   # 进程异常退出且没解析出失败用例：整组重跑
    retry = failures + broken
    final_failed = []
    if retry:
        print("\n===== 单进程重跑 %d 项（排除并行导致的偶发失败）=====" % len(retry), flush=True)
        result = subprocess.run([sys.executable, "-m", "unittest", *retry], cwd=root,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                **subprocess_flags())
        text = result.stdout.decode("utf-8", "replace")
        print(text.rstrip())
        if result.returncode != 0:
            _, _, final_failed = parse_output(text)
            final_failed = final_failed or retry
    elapsed = time.monotonic() - started
    print("\n" + "-" * 70)
    if retry and not final_failed:
        print("并行时失败、单进程重跑通过的用例：%s" % "、".join(retry))
    print("Ran %d tests in %.3fs" % (total_ran, elapsed))
    print()
    stats = {"tests": total_ran, "skipped": total_skipped, "failed": final_failed}
    if final_failed:
        print("FAILED (failures=%d)" % len(final_failed))
        for test_id in final_failed:
            print("FAIL: %s" % test_id)
        return 1, stats
    print("OK (skipped=%d)" % total_skipped if total_skipped else "OK")
    return 0, stats


def _parse_args(argv):
    """拆出模式与调试选项；未知参数返回 None（打印帮助）。"""
    args = list(argv)
    options = {"fast": False, "parallel": None, "foreground": False,
               "log": os.path.join("zlib-build", "dev-test.log"), "log_off": False}
    if "--foreground" in args:
        options["foreground"] = True
        args.remove("--foreground")
    if "--no-log" in args:
        options["log_off"] = True
        args.remove("--no-log")
    for index, arg in enumerate(list(args)):
        if arg == "--log":
            if index + 1 >= len(args):
                return None
            options["log"] = args[index + 1]
            args.pop(index + 1)
            args.remove("--log")
            break
        if arg.startswith("--log="):
            options["log"] = arg.split("=", 1)[1]
            args.remove(arg)
            break
    if args == ["--fast"]:
        options["fast"] = True
        return options
    if not args:
        return options
    if args[0] == "--parallel" and len(args) <= 2:
        try:
            options["parallel"] = int(args[1]) if len(args) == 2 else min(4, os.cpu_count() or 2)
        except ValueError:
            return None
        return options
    return None


def main(argv) -> int:
    root = os.path.dirname(os.path.abspath(__file__))
    sys.path.insert(0, root)
    options = _parse_args(argv)
    if options is None:
        print(__doc__)
        return 2
    if options["foreground"]:
        # 子进程继承该变量：GUI 测试窗口恢复成普通窗口（会显示、会激活）。
        os.environ["ZLIB_TEST_FOREGROUND"] = "1"

    log_path = os.path.abspath(options["log"])
    log_handle = None if options["log_off"] else open_log(log_path)
    original_out, original_err = sys.stdout, sys.stderr
    if log_handle is not None:
        sys.stdout = Tee(original_out, log_handle)
        sys.stderr = Tee(original_err, log_handle)
    started = time.time()
    stats = {"tests": 0, "skipped": 0, "failed": []}
    try:
        print("开始测试：%s（%s）" % (
            time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(started)),
            "并行为 %d 组" % max(1, options["parallel"]) if options["parallel"]
            else "快速子集" if options["fast"] else "单进程"), flush=True)
        if options["fast"]:
            result = unittest.TextTestRunner(verbosity=1).run(build_suite(root, fast=True))
            stats = {"tests": result.testsRun, "skipped": len(result.skipped),
                     "failed": [test.id() for test, _ in result.failures + result.errors]}
            code = 0 if result.wasSuccessful() else 1
        elif options["parallel"] is not None:
            code, stats = run_parallel(root, max(1, options["parallel"]))
        else:
            result = unittest.TextTestRunner(verbosity=1).run(build_suite(root))
            stats = {"tests": result.testsRun, "skipped": len(result.skipped),
                     "failed": [test.id() for test, _ in result.failures + result.errors]}
            code = 0 if result.wasSuccessful() else 1
    finally:
        sys.stdout, sys.stderr = original_out, original_err
        if log_handle is not None:
            try:
                log_handle.flush()
                log_handle.close()
            except OSError:
                pass
    elapsed = time.time() - started
    summary = {"started_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(started)),
               "duration_s": round(elapsed, 1), "mode": (
                   "parallel" if options["parallel"] is not None else
                   "fast" if options["fast"] else "serial"),
               "foreground": bool(options["foreground"]),
               "tests": stats.get("tests", 0), "skipped": stats.get("skipped", 0),
               "failed": list(stats.get("failed") or []), "exit_code": code,
               "log": "" if options["log_off"] else log_path,
               "python": sys.version.split()[0], "platform": sys.platform}
    if not options["log_off"]:
        summary_path = os.path.splitext(log_path)[0] + "-summary.json"
        write_summary(summary_path, summary)
        print("")
        print("日志：%s" % log_path)
        print("汇总：%s" % summary_path)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
