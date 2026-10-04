# 微信读书 EPUB 下载器：代码结构说明（v4.17 起，当前 v4.18）

> 给以后改代码的人（以及帮你写代码的 AI）看：先读这一页，再按“改什么 → 去哪个文件”定位。

## 目录

```
WeReadDownloader_GUI.py     入口：无参数启动 GUI，有参数走命令行（PyInstaller 也从这里打包）
WeReadDownloader_GUI.pyw    Windows 无控制台启动器
run_tests.py                运行全部测试：python run_tests.py
tests/                      测试（unittest，不联网、不用真实 Cookie）
weread_dl/
  downloader.py   ★ 单本下载流程 download_book(config, reporter, control) -> DownloadResult
  cli.py            命令行参数 → DownloadConfig
  events.py         进度事件：BookMeta / ChapterEvent / EpubBuilt / DownloadReporter
  control.py        停止/暂停/跳过：JobControl、check_cancel()
  logs.py           日志（logging "weread"）；CLI 打到屏幕，GUI 进日志面板
  ── 协议与网络 ──
  protocol.py       _e() 编码、签名、正文分片解码、书籍链接解析
  client.py         HTTP 客户端：Cookie、重试退避、续期
  netutil.py        按站点全局限速（RateLimiter）、退避时间
  reader.py         Reader 状态（psvts）、目录、单章抓取
  ── 正文与成书 ──
  postprocess.py    完整性判定、多 body 合并、XHTML 修复、脚注转换、CSS 修复
  assets.py         图片下载/解包/改名、脚注角标
  workspace.py      断点续传工作区 .resume-<bookId>
  cover.py          封面选择
  epub.py           EPUB3 打包与自检
  ── 选书来源 ──
  shelf.py          书架（Skill 接口 → 网页接口 → 缓存）
  sources/search.py   微信读书搜索（带缓存）、候选书可读性探测
  sources/douban.py   豆瓣书单解析与匹配打分
  sources/category.py 微信榜单/分类解析
  sources/textmatch.py 书名/作者相似度
  sources/web.py      外部网页请求
  ── 本地数据 ──
  storage.py        设置、下载队列、历史、已保存结果、书单快捷入口（%APPDATA%\WeReadDownloader）
  cookies.py        Cookie 存放位置（用户目录）、旧位置迁移、离线状态、联网登录检查
  cache.py          搜索结果缓存（cache.sqlite3，3 天过期）
  inputs.py         批量链接/剪贴板/序号范围解析
  config.py / errors.py  常量、错误分类
  gui/              Tkinter 界面：app.py 主窗口 + 按功能拆分的 mixin
    jobs.py           下载任务启动/停止/进度/结束汇总
    queue_view.py     下载队列、下载详情、历史
    douban_view.py    豆瓣匹配工作区      category_view.py  榜单/分类工作区
    booklist_nav.py   选书工作区左栏      saved_results_view.py 已保存结果
    shelf_view.py     书架面板            input_view.py     输入框/剪贴板/批量输入
    platform.py       Windows 图标与托盘
```

依赖方向只有一条：`gui → 内核`。内核（`weread_dl/` 下除 `gui/`、`cli.py` 外）**不导入 tkinter、不 print**，测试 `tests/test_infra.py` 会检查这两条。

## 一次下载怎么流动

```
GUI 按钮 → jobs._make_job_config() 生成 DownloadConfig（主线程读 Tk 变量）
        → 后台线程 download_book(config, _GuiReporter(queue), JobControl(...))
              ├─ log.info(...)            → QueueLogHandler → ("log", 文本)      → 日志面板
              ├─ reporter.book_meta/...   → ("dl_meta"/"dl_chapter"/"dl_epub") → 进度条、下载详情
              └─ check_cancel()           ← 停止/暂停/跳过按钮设置的 Event
        → 结束后 queue.put(("done", {...}))
主线程 app._poll_queue() 每 100ms 取事件，按名字分发给 _evt_<kind>() 处理器
```

## 改代码的几条规则

1. **后台线程不碰 Tk**：只 `self.queue.put((kind, payload))`；在对应 mixin 里写 `_evt_<kind>(self, payload)` 处理。处理器出错只记日志，不会让界面停止刷新。
2. **内核里写日志用 `log.info(...)`**，不要 print；要让界面显示进度，就加事件，**不要让 GUI 解析日志文字**。
3. **长时间操作要可停止**：循环里调用 `check_cancel()`；等待用 `interruptible_sleep()`。
4. **网络请求**统一走 `WeReadClient.request()` / `_external_request()`，它们自带重试与限速（`netutil.HOST_MIN_INTERVAL`）。
5. **缓存格式变了就升版本号**：`READABILITY_VERSION`、`DOUBAN_MATCH_VERSION`、`CATEGORY_RESULT_VERSION`、`cache._SCHEMA_VERSION`。
6. **Cookie 只放用户目录**（`cookies.user_cookie_path()`）；界面和日志里只显示账号 vid 末 3 位与过期时间，绝不输出 Cookie 值（`tests/test_cookies.py` 会检查）。
7. **每次改完跑 `python run_tests.py`**。修 bug 时先补一个能复现它的测试（`tests/fakes.py` 有假服务端，可模拟缺 psvts、残缺响应、失败章节、并发等）。

## 并发章节（实验）

`DownloadConfig.workers`（GUI“高级设置 → 并发章节”，命令行 `--workers`），默认 1，与旧版行为完全相同。
2–3 时多章同时抓取；每章仍独立打开 Reader 刷新 psvts，图片落盘串行化，停止/跳过对所有线程生效。
网络层另有全站限速，但并发仍可能更容易触发微信读书限流——出现大量重试时请改回 1。
