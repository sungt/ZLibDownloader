#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""运行回归测试：python run_tests.py [--fast | --parallel [N]]

    python run_tests.py              # 全部离线测试，单进程顺序执行（最稳，Windows 上较慢）
    python run_tests.py --parallel   # 全部离线测试，按模块分到多个进程并行（打包脚本默认用它）
    python run_tests.py --parallel 3 # 指定进程数（默认 min(4, CPU 数)）
    python run_tests.py --fast       # 核心/发布一致性快速子集（不含 Tk，约半分钟）

并行模式：每个进程跑一组测试模块，结束后汇总；有失败的用例会在单进程里**再按顺序重跑一次**，
重跑仍失败才算失败（多个 Tk 窗口同时抢焦点、机器繁忙导致的偶发失败不会挡住打包）。
最后一行与 unittest 相同（Ran N tests … / OK 或 FAILED），打包脚本据此判断。
不联网、不读取真实 Cookie；无图形环境时 GUI 测试自动跳过。
"""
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
    "test_accounts", "test_bump_version", "test_make_release", "test_client", "test_core", "test_diagnostics",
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


def run_parallel(root: str, workers: int) -> int:
    # 输出重定向到日志文件时沿用系统编码（Windows 为 GBK）；个别字符编不进去时用 ? 代替，不能让汇总本身报错
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass
    started = time.monotonic()
    groups = split_groups(test_modules(root), workers)
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    processes = []
    for index, group in enumerate(groups):
        handle = tempfile.TemporaryFile(mode="w+b")
        process = subprocess.Popen([sys.executable, "-m", "unittest", *group], cwd=root, env=env,
                                   stdout=handle, stderr=subprocess.STDOUT)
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
        result = subprocess.run([sys.executable, "-m", "unittest", *retry], cwd=root, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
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
    if final_failed:
        print("FAILED (failures=%d)" % len(final_failed))
        for test_id in final_failed:
            print("FAIL: %s" % test_id)
        return 1
    print("OK (skipped=%d)" % total_skipped if total_skipped else "OK")
    return 0


def main(argv) -> int:
    root = os.path.dirname(os.path.abspath(__file__))
    sys.path.insert(0, root)
    args = list(argv)
    if args == ["--fast"]:
        result = unittest.TextTestRunner(verbosity=1).run(build_suite(root, fast=True))
        return 0 if result.wasSuccessful() else 1
    if args and args[0] == "--parallel" and len(args) <= 2:
        try:
            workers = int(args[1]) if len(args) == 2 else min(4, os.cpu_count() or 2)
        except ValueError:
            print(__doc__)
            return 2
        return run_parallel(root, max(1, workers))
    if args:
        print(__doc__)
        return 2
    result = unittest.TextTestRunner(verbosity=1).run(build_suite(root))
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
