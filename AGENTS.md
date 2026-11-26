# 给 AI 编程助手的项目须知

本仓库目前只包含一个工具：

| 工具 | 代码 | 打包脚本 | 说明文档 |
|---|---|---|---|
| ZLibraryDownloader（Z-Library 图书管理与下载） | `zlib_dl/`、`tests/zlib/`、`ZLibraryDownloader*` | `build_zlib_exe.bat` | 本文件、`README_ZLIB.txt`、`docs/` |

> 历史上这里曾与微信读书下载器（`weread_dl/`、`build_exe.bat`）放在同一目录，该工具已从本仓库移除。
> 若在别处看到相关文件或脚本，它们不属于本仓库，不要在本仓库内新建或修改。
> 两边曾经共用的 `app_icon.*` 已删除，ZLibrary 只用 `zlib_icon.*`。

---

## ZLibraryDownloader：避免“重建失败 / 版本没变”的规则

用户在 Windows 上双击 `build_zlib_exe.bat` 打包：先装依赖 → 跑全部测试 → 测试全过才打包。
**任何一项测试失败，就不会生成新 EXE，`zlib-dist` 里留着旧版本**——用户看到的就是“重建后版本号没变”。
所以交付前，必须让全部测试在你的环境里通过，并且考虑到 Windows 与你的环境的差异。

### 1. 交付前必做

```
python -m unittest discover -s tests/zlib -t .
```

- 必须全部通过（GUI 用例在无图形环境用 `xvfb-run -a` 运行）；改过多线程或定时器相关代码时连跑两遍。
- 打包脚本用 `python run_tests.py --parallel` 多进程跑全量（失败项单进程重跑一次）；交付前在本地仍要单进程全量通过一遍，避免把真实失败藏在“重跑通过”里。
- 依赖下载线程状态的 GUI 用例，开头先 `self.ctx.downloads.stop(timeout=1)`：任务刚加入时是“等待”，线程可能抢先改成“等待账户”。
- 日常提交前可以先跑 `python run_tests.py --fast`（无 Tk 的核心/发布一致性子集，约半分钟）；打包/交付前仍必须跑全量。CI（`.github/workflows/tests.yml`）会在 push/PR 时自动跑快速子集与 Linux/Windows 全量。
- 版本号改动要五处同步（`python bump_version.py 1.12.0`，构建日期一并写进 config 的 `BUILD_DATE`），`tests/zlib/test_release.py` 会校验：
  `zlib_dl/config.py` 的 `APP_VERSION` 与 `BUILD_DATE`、`docs/version.json`、`README_ZLIB.txt` 第一行、
  `docs/使用说明.txt` 第一行、`docs/更新记录.txt` 第一行（最新一条写在最上面）。
- 新增打包数据文件要写进 `ZLibraryDownloader.spec` 的 `datas`；`test_release` 会检查文件都存在。

### 2. Windows 与 Linux 的差异（以前真实踩过的坑）

| 现象 | 原因 | 规则 |
|---|---|---|
| 收录页新增一列后 Windows 测试失败（书名列 92 < 110 像素） | Windows 字体与边框更宽，同样布局书名列比 Linux 窄约 35 像素 | 最小窗口 1024×640 下各列表书名列在 Linux 上要 ≥150 像素（`test_year` 已按此把关）。新增列时在 `gui/app.py` 的 `column_widths` 里给它和相邻列定宽，别只看 Linux 能过 |
| 状态栏用例只在 Windows 偶发失败 | 真实的 1 秒定时刷新覆盖了测试塞进去的假数据 | 测试里要把周期刷新的数据源（如 `ctx.stats`）也 mock 掉，不能只改一次显示 |
| 额度用例偶发失败 | 断言了多个工作线程的完成先后 | 线程先后不可断言；等待用轮询（`wait_for`）而不是固定 `sleep` |
| 某用例在有网时行为不同 | 测试真的联网了 | 测试一律离线：`tests/zlib/__init__.py` 装了网络守卫，连接外部地址会直接报错；HTTP 用 `tests/zlib/fake_http.py` 模拟 |
| 修改后文件换行全变了 | 部分文件是 CRLF（`app.py`、`config.py`、`client.py`、`accounts_view.py` 等）或带 BOM（`docs/*.txt`） | 修改时保持原有换行和 BOM；不要整文件重写成 LF |
| Windows 专属代码路径没被执行到 | Linux 上 `os.name != "nt"` 分支跳过 | Windows 专属代码（如 `gui/winicon.py`）要用 mock 的系统接口写测试；`test_release` 会逐个导入全部模块 |

### 3. 写测试的注意事项

- 不要 `mock.patch("某模块.time.time")`：它改的是全局 `time` 模块，会连带改掉缓存等其它模块的时间。
  应该把模块里的 `time` 属性换成假对象：`mock.patch.object(模块, "time", SimpleNamespace(time=lambda: 1000.0))`。
- Tk 的具名字体、`PhotoImage` 必须保留 Python 引用，否则被回收后 Tk 里也随之删除（表现为“named font … does not exist”）。
- Tk 的 `tag names` 返回顺序不是优先级顺序，不要据此断言；标签优先级以配置先后为准，用截图核对。
- 测试日志里的 `invalid command name "…_fit_title"` 是窗口销毁时残留的 after 回调噪音，不影响结果。
  新增的 `after()` 定时回调要在 `app._on_close()` 的取消列表里登记（或绑定 `<Destroy>` 时 `after_cancel`），不要再制造新的同类噪音。

### 4. 打包失败时怎么查

1. 看 `zlib-build\test-log.txt`（脚本失败时也会列出失败的用例和 `zlib-dist` 里的旧版本号）。
2. 测试过了但打包失败：看 PyInstaller 报错，常见是 spec 里引用的文件不存在或依赖未安装。
   COLLECT 阶段报 `WinError 5 拒绝访问`（常见于 `_internal` 里的 `.pyd`）：旧版 `ZLibraryDownloader.exe` 还在运行、文件被占用，退出程序再打包；`build_zlib_exe.bat` 已内置前置检查。
3. 打包成功后，关于页面和 `zlib-dist\ZLibraryDownloader\_internal\version.json` 应显示新版本号。
4. 打包最后一步 `make_release.py` 会生成 `zlib-dist\ZLibraryDownloader-v<版本>\`、同名 `-Windows-x64.zip` 与 `.sha256`；它会核对 EXE 内的版本号与 `docs/version.json` 一致，不一致就报错停止（`tests/zlib/test_make_release.py` 把关）。

### 5. 其它约定

- 网站接口拿不到的信息不要伪装成网站数据（例如“首次发现”是本机记录，不叫“加入时间”）。
- 用户数据在 `%APPDATA%\ZLibraryDownloader`；数据库只新增表、可空列或索引时不改 `SCHEMA_VERSION`，保证旧版程序仍能打开。
- 界面改动在浅色、深色两种主题以及 150% 缩放下都要截图核对。
- 最小窗口 1024×640 是硬约束：侧栏（`gui/nav_panel.py`）会自动滚动，各列表默认可见列必须装得下（`tests/zlib/test_year.py::TableFitsMinimumWindowTest` 把关）。
- 高频读（首页统计、历史分页）不要放在主线程同步查 SQLite：用 `ctx.library_stats()` 的版本号缓存，或 `run_async`。

### 6. 调试运行不弹窗（Windows）

- 跑测试优先用 `python run_tests.py [--parallel|--fast]`：子测试进程用 `CREATE_NO_WINDOW` 启动，
  GUI 用例的 Tk 窗口带 `WS_EX_NOACTIVATE`，只会出现在屏幕上、不会抢走前台焦点。
  直接 `python -m unittest ...` 也一样（`tests/zlib/__init__.py` 会装上这个行为）。
- 完整输出同时写进 `zlib-build/dev-test.log`，结果汇总写进 `zlib-build/dev-test-summary.json`
  （开始时间、耗时、用例数、失败 ID、退出码、Python 版本），跑完可再分析；
  用 `--log 路径` 改位置、`--no-log` 关闭。
- 需要肉眼看界面时加 `--foreground`（或设 `ZLIB_TEST_FOREGROUND=1`），窗口恢复成普通窗口。
- 程序自己发起的静默子进程（下载后动作、豆沙浏览器）统一用 `zlib_dl/winproc.py` 的
  `no_window_flags()`；用户主动打开的外部程序（Sigil、calibre、explorer、Send to Kindle）不要加，保持原样。
- 不要用全局钩子隐藏/拦截窗口：上述样式只作用于测试进程自己创建的窗口，不影响其它程序。
