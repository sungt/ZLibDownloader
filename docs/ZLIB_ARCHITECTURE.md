# 第 2 阶段：Z-Library 图书管理与下载工具 — 架构与目录设计

目标平台：Windows 11 x64，Python 3.10+（Tkinter，零 GUI 依赖），长期运行。
设计原则：`稳定性 > 数据正确性 > 下载可靠性 > 使用方便 > 界面美观`。
与现有微信读书程序共存：**不改动** `weread_dl/` 与 `WeReadDownloader_GUI.py`，新增独立包 `zlib_dl/` 与独立入口。

## 1. 分层

```
┌─────────────────────────────────────────────────────────────┐
│ GUI (zlib_dl/gui)  Tkinter：导航页、表格、状态栏、日志面板      │
│  只发事件 / 收事件，绝不直接 HTTP                             │
├─────────────────────────────────────────────────────────────┤
│ Services         SearchService / NewBookService              │
│                  DownloadManager + DownloadQueue             │
│                  CoverCache                                  │
├─────────────────────────────────────────────────────────────┤
│ Account Layer    Account / AccountManager(AccountPool)       │
│                  SessionManager（每账户独立文件与会话）         │
├─────────────────────────────────────────────────────────────┤
│ Domain Layer     DomainManager：探测/选择/按账户切换域名        │
├─────────────────────────────────────────────────────────────┤
│ API Client       ZLibraryClient（唯一网络出口）                │
│                  challenge.py / netutil.py                   │
├─────────────────────────────────────────────────────────────┤
│ Persistence      DatabaseManager(SQLite) / storage.py(JSON)  │
│                  ConfigManager / Logger                      │
└─────────────────────────────────────────────────────────────┘
依赖方向单向向下；内核（除 gui/ 外）不 import tkinter、不 print。
```

## 2. 抽象与职责

| 抽象 | 文件 | 职责 |
|---|---|---|
| `ZLibraryClient` | `zlib_dl/client.py` | 一个账户一个实例：cookie jar、User-Agent、超时、代理、域名；login/search/book/formats/recently/profile/history/resolve_file/download。所有 HTTP 只在这里发生 |
| `Account` | `zlib_dl/accounts.py` | 账户状态机 + 额度快照 + 最近使用时间；绑定一个 `ZLibraryClient` 与一个 `SessionRecord` |
| `AccountManager` | `zlib_dl/accounts.py` | 账户池 CRUD、加载/保存 `config/accounts.json`、`select_available_account()` 调度、额度刷新、禁用/启用、状态更新 |
| `SessionManager` | `zlib_dl/session.py` | `sessions/account_NNN.json` 原子读写（0600）；cookie 只进文件不进日志；账号删除时同步删除 |
| `DomainManager` | `zlib_dl/domains.py` | 白名单校验、`probe_domain()`（移植 domain_probe.go）、候选域名列表（内置 + `/eapi/info/domains` 动态补充）、`pick_best()`；**按账户下发**而不是改全局 |
| `SearchService` | `zlib_dl/services/search.py` | 搜索 + 短时缓存 + 强制刷新 + 语言筛选（简繁二次判定委托 `language.py`） |
| `NewBookService` | `zlib_dl/services/newbooks.py` | 年份/简繁筛选 + `order=date` 的 EAPI 搜索浏览、分页及当天缓存 |
| `DownloadTask` | `zlib_dl/services/download.py` | 任务状态机：等待/正在下载/完成/失败/暂停/取消；进度、速度、账号、错误、重试次数 |
| `DownloadQueue` | `zlib_dl/services/download.py` | 线程安全任务表、同时下载数控制、暂停全部/继续全部/取消/删除/重下失败；持久化到 SQLite |
| `DatabaseManager` | `zlib_dl/db.py` | SQLite：`downloads`（本地已下书库）、`tasks`（队列持久化/断点续传）、`history`（下载历史）。WAL、迁移版本号 |
| `ConfigManager` | `zlib_dl/config.py` + `storage.py` | 设置读写（原子、备份恢复）、默认值 |
| `Logger` | `zlib_dl/logs.py` | `logging` logger `"zlib"`，INFO/WARNING/ERROR/DEBUG，GUI 队列 handler，文件轮转 |
| `Book` / 各数据类 | `zlib_dl/models.py` | 与 API 无关的纯数据 |

## 3. 多账户隔离设计（关键）

```
config/accounts.json          # 账户元数据（无密码、无 key）
{
  "version": 1,
  "accounts": [
    {"id":"account_001","name":"主账号","email":"a@x.com","enabled":true,
     "mode":"eapi","status":"ok","user_id":"123","domain":"https://zlib.bz",
     "downloads_today":3,"downloads_limit":10,"quota_refreshed_at":"...",
     "last_success_at":"...","last_error":"","created_at":"..."}
  ]
}
sessions/account_001.json     # 只有这个账户的 cookies + domain + mode + user_id
{"cookies":{"remix_userid":"123","remix_userkey":"..."},"domain":"https://zlib.bz","mode":"eapi","user_id":"123","email":"a@x.com"}
```

- 每个账户拥有**独立** `requests.Session`（独立 cookie jar），登录/下载互不可见。
- 账户 A 的 `remix_userkey` 绝不写入账户 B 的请求；`ZLibraryClient` 构造时即锁定账户凭据快照。
- 域名和 session 的关系：`Account.domain` 是该账户当前使用的域名；切换域名时先在新域名上验证
  （profile 成功）再写回该账户 session，失败则保留旧值。**绝不全局改域名**。
- 日志脱敏：只显示 user_id 后 4 位和 key 的存在性，绝不输出 cookie/key 值。

## 4. 账户调度（DownloadQueue → AccountManager）

```
select_available_account(exclude=[...]) 优先级：
1. enabled 且 status ∈ {ok, network_error?} ── network_error 不参与选择
2. domain healthy/challenged
3. quota_remaining > 0（当天已刷新；未知额度先刷新一次）
4. 最近最少使用（round-robin）避免集中在同一账号
额度用完 → status=quota_exhausted，第二天按本地日期自动回 ok
Session 失效/profile 报未登录 → status=session_expired，尝试重登（有 cookie 无需密码时直接复用；否则标记未登录）
```

任务开始前调用一次 `select_available_account()`；**不在任务创建时绑定账号**。
下载中错误分类（`errors.py` 提供 `classify()`）：

| 错误 | 处理 |
|---|---|
| 超时/DNS/TLS/断流/502/503/504 | 网络重试（指数退避），**不切换账号** |
| `Please login` / session expired / 401/403 | 暂停任务 → 刷新该账户状态 → 换账户重试（保留已下载字节） |
| 额度不足（error 文本含 limit/limit reached） | 标记 `quota_exhausted` → 换账户 |
| 挑战失败 / DiamWall | 域名问题 → 标记域名 → 为该账户选新域名后再试 |
| 解析失败/参数错误 | 不换账号，任务失败并记录 |

## 5. 下载可靠性

- 先 `GET /eapi/book/{id}/{hash}/file` 拿新鲜 `downloadLink`（**不复用旧 URL**），再下载。
- 落盘 `目标名.ext.part`；支持 `Range: bytes=N-` 续传（服务器返回 206 时追加，200 时截断重下）。
- 完成后校验：`Content-Length`（已知时）与实际字节数一致，且大小 > 0；否则保留 `.part` 供续传，不生成成品。
- 文件名校验：非法字符 `<>:"/\|?*`、控制字符、Windows 保留名（CON/PRN/AUX/NUL/COM1-9/LPT1-9）、
  尾部点/空格、超长（按 UTF-16 单字符计数截断到 180，保留扩展名）；中文名不做转码。
- 磁盘空间：下载前检查目标盘剩余空间 ≥ 文件大小 × 1.1（未知大小则跳过），不足则任务失败并提示。
- 同名文件：`name.epub`（已存在则 `name (2).epub`…）；有本地库记录时走“重复下载”交互。

## 6. 排队与并发

- `DownloadQueue` 内部：一份任务 dict（含锁）、`max_concurrent`（设置项，默认 1）个 worker 线程。
- 每个任务状态：`waiting / downloading / completed / failed / paused / cancelled`。
- 暂停支持任务级与全局；取消可中断（`threading.Event` + 分块读取检查）。
- 队列持久化：每个状态变化写 SQLite `tasks` 表；退出时保存，启动时恢复：
  - `downloading` → `paused`（下次手动/自动继续）
  - `waiting` 保持；`completed/failed/cancelled` 保留最近记录但不再调度
- 恢复任务重新调 `/file` 获取下载地址，用 `.part` 已有字节续传。

## 7. 今日新书策略

- 使用 `POST /eapi/book/search`，省略 `message`，传入 `yearFrom/yearTo`、`languages[]` 及 `order=date`。
- 默认去年至今年、简繁中文；服务端决定新增时间顺序，界面支持修改年份和翻页。
- 无关键词浏览必须省略 `message`，传空字符串会被服务端拒绝。保留有效 ID/Hash 以供下载和详情使用。
- `NewBookService` 对外返回 `SearchPage`，保留真实分页；字段没有加入日期时留空，不以获取日期冒充。
- **不用 HTML CSS selector 抓取**；如未来必须走 HTML，独立 parser + 结构探测 + 失败提示，不影响搜索/下载。
- 缓存：按本地日期、年份、语言、页码分键，当天有效，刷新按钮强制绕过。GUI 使用请求编号防止旧请求覆盖新结果。

## 8. 语言筛选（简繁二次判定）

```
第一层：服务端 language
  "Chinese"/"zh"/"chinese" → 进入第二层；"English" 等直接归英文/其他
第二层（language.py）：
  取书名 + 简介 + 出版社文本，统计简体特征字（们/这/说/国/学/汉/书/体…）
  与繁体特征字（們/這/說/國/學/漢/書/體…）出现次数
  简体分高 → zh-Hans；繁体分高 → zh-Hant；打平/无特征 → zh-Hans? 不，标 “中文（未确定）”
过滤规则：“简体中文”只排除确定是繁体者；未确定者**保留**（避免误杀）
```

## 9. 目录结构（代码与用户数据）

代码（`G:\WeReadDownloader_4.24.0\`）：
```
ZLibraryDownloader_GUI.py       GUI 入口
ZLibraryDownloader_GUI.pyw      无控制台入口
启动ZLibrary.bat                Windows 便捷启动
zlib_dl/
  __init__.py  config.py  errors.py  models.py  logs.py  netutil.py
  challenge.py domains.py client.py session.py accounts.py language.py
  storage.py db.py covercache.py
  services/__init__.py search.py newbooks.py download.py
  gui/__init__.py app.py widgets.py
      home_view.py search_view.py newbooks_view.py queue_view.py
      history_view.py accounts_view.py settings_view.py logs_view.py
tests/zlib/                    不联网测试（假 HTTP 传输层）
docs/ZLIB_ANALYSIS.md  docs/ZLIB_ARCHITECTURE.md
```

用户数据（`%APPDATA%\ZLibraryDownloader\`，可用设置覆盖根目录）：
```
config/accounts.json  config/settings.json
sessions/account_001.json ...
zlibrary.db                    下载历史 / 任务 / 本地书库
cache/search.sqlite3           搜索缓存        cache/covers/<hash>.jpg
logs/zlibrary.log
```

## 10. 分阶段验收（每阶段先测后进）

| 阶段 | 内容 | 状态 |
|---|---|---|
| 1 | 源码分析 | ✅ `docs/ZLIB_ANALYSIS.md` |
| 2 | 架构设计 | ✅ 本文件 |
| 3 | 单账号 client：登录→搜索→详情→formats→file→下载 | ✅ `zlib_dl/client.py` + `tests/zlib/test_client.py` / `test_download.py` |
| 4 | AccountManager / SessionManager 多账户 | ✅ `zlib_dl/accounts.py` / `session.py` + `test_accounts.py`（含会话隔离、调度、每日重置） |
| 5 | DownloadQueue + 持久化 + 断点续传 | ✅ `zlib_dl/services/download.py` / `db.py` + `test_queue.py`（重启恢复、账号切换、503 重试） |
| 6 | 今日新书 + 简繁筛选 | ✅ `zlib_dl/services/newbooks.py` / `language.py` + `test_services.py` |
| 7 | SQLite 历史 + 缓存 + 续传整合 | ✅ `zlib_dl/db.py` / `cache.py` + 上述测试 |
| 8 | Windows GUI | ✅ `zlib_dl/gui/*` + `ZLibraryDownloader_GUI.py` + `test_gui_smoke.py` |
| 9 | 异常矩阵测试 | ✅ `tests/zlib/test_resilience.py` |

## 11. 设置项（settings.json）

下载目录、首选格式顺序（EPUB>Azw3>PDF>MOBI>TXT>任意）、语言筛选、同时下载数量（1-3）、
网络超时（秒）、自动重试次数、代理（http/https/socks5）、自定义域名（可留空=自动检测）、
自动检测域名开关、启动时刷新额度开关、下载完成通知开关、缓存开关、断点续传开关、
启动时自动继续未完成任务。

## 12. 验证记录（2026-10-06）

- **真实 API 只读冒烟**：`zlib.bz` 上 `/eapi/book/search`（463 条结果）、
  `/eapi/book/{id}/{hash}`、`/formats`（9 个版本）、`/eapi/info/domains` 全部成功；
  未登录访问 profile/file/downloaded 返回 `{"success":0,"error":"Please login"}`，
  与实现中的会话失效判定一致；域名探测将 zlib.bz 判为 healthy。
- **单元测试**：`python run_tests.py` 全量 389 项通过（其中 Z-Library 158 项），
  不联网、不使用真实账号（tests/zlib/fake_http.py 提供假传输层）。
- **GUI 冒烟**：真实 Tk 窗口依次打开全部 8 个页面、状态栏/队列事件/日志事件正常，无异常关闭。
- **修复的并发缺陷**：`atomic_write_json` 原临时文件名固定，多个线程同时写账户/会话会
  在 Windows 上触发 PermissionError；已改为带线程后缀 + 短暂重试，并给
  AccountManager/SessionStore 加写锁；worker 领取任务移到 try 内，避免线程静默死亡。

## 13. 已知边界

- 新书默认范围是近两年中文书目，按新增时间排序，不保证都在今天出版；页面总数以服务端返回为准。
- 2026-10-06 在 article.sk 匿名实时验证此筛选返回 50 本有效 ID/Hash 的书目；其它镜像仍可能受网络或服务状态影响。
- 搜索页已移除手动 Book ID 输入行。

## 14. v1.2–v1.3 新增模块（2026-10-07）

| 模块 | 职责 |
|---|---|
| `zlib_dl/naming.py` | 文件命名模板：占位符、缺失元数据整理、逐段路径清洗，拒绝绝对路径与 `..` |
| `zlib_dl/isbn.py` | ISBN-10/13 校验、转换、去重；逐条检索（可取消、请求间隔、ISBN 一致判定） |
| `zlib_dl/post_actions.py` | 下载完成后动作：calibredb add / 自定义命令；`shell=False`，占位符逐项加引号，超时 |
| `zlib_dl/osutil.py` | 系统默认程序打开文件；Windows 用 os.startfile，其它系统用 open / xdg-open |
| `zlib_dl/gui/theme.py` | 浅色 / 深色色板（就地切换）、自绘 ttk 元素、Windows 深色标题栏 |
| `zlib_dl/gui/pages.py` | 页面注册表：导航文字、图标、分组、构建方法；新增页面只改一处 |
| `zlib_dl/gui/statusbar.py` | 单行状态栏、网络圆点、侧栏队列角标 |
| `zlib_dl/gui/covers.py` | 列表封面后台加载、缩略图、过期请求丢弃 |

约定：
- 新增界面颜色一律取 `theme.PALETTE`；需要随主题重绘的自绘内容用 `theme.on_theme_change()` 登记。
- 下载后动作在下载 worker 之外的独立线程执行，结果通过 `event_sink("async", {"handler": "_post_action_done"})` 回到界面。
- 进度写库使用 `db.save_progress()`：不持有队列锁、只更新下载中任务，不会覆盖较新的状态。
- 测试包 `tests/zlib/__init__.py` 在非 Windows 系统替换会话加密与 os.startfile，仅作用于测试进程。

## 15. v1.8.0 新增：最近收录刷新记录（2026-10-10）

- `newbook_refreshes`：每次联网刷新的时间、来源（manual/auto/filter/page）、年份/语言筛选、页码与分页总数、本次本数、新出现本数；
  内容相同的刷新用 `books_ref` 指向最近一次保存明细的记录，自动刷新不会重复存书目。
- `newbook_refresh_books`：每次刷新取到的书目快照（含“新出现”标记），保留 180 天；
  `newbook_refreshed`：去重后的累计书目与被刷到次数，长期保留，回答“截止当下共刷到多少本”。
- 刷新摘要保留 400 天；离线和当天缓存读取不重复记录；失败只写警告，不影响取书。
- `zlib_dl/gui/refresh_log.py`：统计、逐次记录与本次书目的查看窗口，支持导出 JSON 和清空；
  工具栏“刷新记录”按钮与收录页“更多操作”菜单都可打开。v1.9.4 起本次书目支持复制书名：
  右键书目行复制被点中的书，底部“复制书名”按钮复制当前选中书目；图书详情窗口的按钮行也新增“复制书名”。

## 16. v1.9.3 新增：系统托盘与发现新书提示（2026-10-11）

- `zlib_dl/gui/tray.py`：纯 ctypes `Shell_NotifyIcon` 托盘图标，不新增依赖。后台线程自建隐藏窗口与消息循环，
  Explorer 重启（`TaskbarCreated`）后自动重挂图标；事件（show / menu / balloon_click）与命令（notify / tooltip / quit）
  经线程安全队列与 Tk 主线程交换，非 Windows 或接口失败时静默降级为空操作。
- `ZLibraryApp`：最小化（`<Unmap>` 且 state=iconic）与关闭窗口（未明确退出）都 `withdraw()` 收进托盘，
  先保存窗口尺寸/位置/最大化状态；托盘单击、双击或点气泡恢复窗口，右键菜单由 Tk 主线程在鼠标处弹出
  （显示主窗口 / 刷新最近收录 / 退出程序）。设置中的 `close_to_background` 已移除，关闭窗口总是收进托盘。
- 托盘气泡复用同一个图标（`NIM_MODIFY` + `NIF_INFO`）：下载完成通知（`system_notifications`）改走常驻图标；
  设置新增 `notify_on_newbooks`（默认开）：最近收录联网刷新（手动/自动）确认出现新书时响铃并弹出气泡。
- 新书判定沿用“首次发现”跟踪：只有 `arrivals[id][1] > 0`（能确认此前尚未出现）的书才计数，
  第一次刷新不会把整页既有书目当成新书；`SearchPage.new_count / new_titles` 为单次结果字段，不写入缓存。
- 测试：`tests/zlib/fake_tray.py` 提供假托盘；`test_tray.py` 覆盖命令/事件流转与文案，`test_tray_ui.py` 覆盖
  最小化/关闭收进托盘、菜单、提示开关；另有真实 Windows 通知区域冒烟用例，没有 Explorer 时自动跳过。

## 17. v1.9.5 新增：书单豆瓣评分（2026-10-11）

- `zlib_dl/services/douban.py`：只读 `search.douban.com/book/subject_search`，解析页内 `window.__DATA__` JSON；
  `query_text()` 优先 ISBN、否则“书名 + 首位作者”，`pick_match()` 以规范化书名为主、作者与年份为辅打分，
  达不到标题阈值就返回 missing（宁可不显示也不张冠李戴）；`DoubanBlocked` 区分“被要求验证/退避”与普通错误。
  v1.9.6 起识别限流页（HTTP 200 + `error_info: 搜索太频繁了`）为 `DoubanBlocked`，不再误记为 missing；
  书名比较同时尝试全名与“主标题”（副标题方向无关），作者去掉`[美]`等国别标记。
- `douban_ratings` 表（新表，不改 schema 版本）缓存评分：键为“规范化书名 + 首位作者”，豆瓣评分看作作品级，
  搜索、队列、历史等不同来源共享同一缓存；有评分 30 天、unrated/missing 7 天内不重复请求。
  升级到 v1.9.6 时用 meta 键 `douban_softblock_reset` 只清一次 `status='missing'` 的假阴性缓存并重查。
- `zlib_dl/gui/douban_ratings.py`：单飞串行查询，间隔 `QUERY_INTERVAL`（4 秒），被拒后按 10/20/40/60 分钟指数退避；
  `_rows()` 收集 `_book_tables` 与 `register()` 登记的临时弹窗（刷新记录/跨页清单/今日完成），
  结果回填所有列表的 `douban_rating` 列；`services/douban.py` 的内存 `_TEXT_CACHE` 让队列进度更新等整行重写不会抹掉评分。
- 各列表新增 `douban_rating` 列并加入 `DataTable.ADDED_COLUMNS`（旧布局首次显示一次）；
  设置新增 `douban_ratings`（默认开，见“设置 → 数据”），可关闭联网获取或清除评分缓存。

## 18. v1.9.7 新增：损坏 EPUB 的压缩目录重建（2026-10-12）

- 个别网站 EPUB 的中央目录不标准（每个目录项少 2 字节），下载与 MD5 都对但 `zipfile` 报
  “Bad magic number for central directory”；本地文件头与数据帧完好。
- `zlib_dl/file_validation.py` 新增 `repair_zip()`：在 `validate_download()` 捕获 `zipfile.BadZipFile` 后，
  按 `PK\x03\x04` 本地头顺序重建标准 ZIP；重建前逐条比对本地头的 CRC 与解压后大小，
  并使用 `allowZip64` 重新写入，最后再走一次完整 EPUB 校验；修不好就保持原错误，不把坏内容伪装成好书。
  仅在 MD5/大小校验已通过的 `.part` 上执行，避免把截断下载修成“短版 EPUB”。
- `services/download.py`：内容错误（`DownloadContentError`）会删除 `.part`，失败时与加载旧失败任务时把
  `downloaded` 归零，队列不再出现“失败却 100%”的误导显示。

## 19. v1.22.0 新增：长期书库（2026-10-19）

书库继续使用 `downloads.id` 作为文件记录 ID。`history` 仅记录真实下载；本地导入以
`local:` 书目 ID 和 `origin=local` 区分，另存 `added_at`、内容 SHA-256、文件修改时间及元数据来源。
网站下载保留 `origin=download`，不把本地登记时间或文件名来源当作网站元数据。
这些都是附加列、表和索引，`SCHEMA_VERSION` 保持 3。

| 模块 | 职责 |
|---|---|
| `library_catalog.py` / `LibraryCatalogStore` | `DatabaseManager` 的附加存储：来源、智能分类、作品关系、维护日志和事务变更 |
| `services/library_files.py` | 文件指纹、根目录映射预览、提交重核、活动任务保护和撤销同步 |
| `services/library_import.py` | 只读发现文件、有限 EPUB 元数据、查重、预览及事务导入 |
| `services/library_relations.py` | ISBN、指纹、规范书名作者的关联建议与出版信息冲突说明 |
| `gui/catalog_dialog.py` | 弹窗任务的后台执行、进度、取消和退出生命周期 |
| `gui/library_import.py`、`library_paths.py`、`library_categories.py`、`library_relations.py` | 四个书库维护入口 |
| `gui/library_catalog.py` | 主书库接入、本地详情、维护记录与撤销 |

数据关系是 `library_works → library_editions → library_members → downloads`。
一个作品有多个版次，一个版次可关联多种格式或副本的文件。
首次导入或登记先建立独立层级，关联建议不自动合并；用户明确选目标后才改关系。
版次信息可以修订，本地成员的书目会同步修订，网站下载成员保留原始下载元数据。

`library_operations` 只记录路径、标签和关系的变更及撤销时间。
路径日志保存受影响的历史 / 任务 ID，不复制临时下载 URL。
撤销按当前值核对：后续人工修改的字段或关系会跳过，不覆盖后续改动。
标签重命名按完整标签匹配，智能分类只接受条件白名单并动态查询当前书库。

文件服务不移动、重写或删除电子书。导入与登记前重新核对大小、mtime 和 SHA-256；
未知原指纹的路径映射需要用户明确确认弱匹配，已知指纹冲突不能登记。
路径提交和撤销在下载队列条件锁内排除新任务，再按数据库锁完成事务，最后同步内存队列。
不要反向持有数据库锁并等待队列锁。

Tk 主线程拥有窗口、变量和进度控件。`CatalogDialog` 用取消事件控制工作线程，窗口关闭后不再回调控件；
程序退出会先取消并等待书库任务结束，再销毁 Tk。数据库与文件核对不放入周期性主线程刷新。
新增核心及真实 Tk 回归在 `tests/zlib/test_review_c.py`，核心部分已加入快速子集。

## 20. v1.23.0 新增：豆瓣 PoW 浏览器恢复（2026-10-19）

`services/douban.py` 是搜索与豆瓣图床共用的串行 HTTP 通道；`services/douban_access.py`
保存短期匿名通行 Cookie、合并并发恢复并控制失败冷却；`services/douban_browser.py`
负责独立 Chrome / Chromium 的启动、CDP、PoW 页面识别与资源清理。浏览器仅在疑似验证时启动，
运行正常时继续读取评分缓存和 HTTP 搜索页。`websocket-client` 随 EXE 打包，本机只需浏览器，不需要 Node.js。

浏览器使用 `--headless=new --incognito`、独立 ASCII 临时 profile 和回环动态端口，
stdout / stderr 保持管道并由后台线程读取。CDP 只操作本次启动的实例，不连接或关闭用户的普通浏览器。
导航和子资源限制在豆瓣域名；只有 sec.douban.com 同时出现 sub / tok / cha / sol 才点击验证按钮。
浏览器执行原页面脚本，不实现滑块、验证码或登录处理；有全局超时与有限点击次数。

`dbsawcv1`、`bid` 等通行信息只由恢复器在内存保存，不进入配置、评分缓存、日志或备份。
有效期不超过 90 秒，并受 Cookie 实际到期时间约束；代理改变时清除旧通行信息。
搜索与浏览器使用相同 UA / 代理 / 可信 Referer；豆瓣图床只接收 bid、dbsawcv1，其他封面站点仍走原通道。
HTTP 手动校验每次重定向，不能将 Cookie 发送到非豆瓣域名；图床入口只接受 HTTPS 的 *.doubanio.com。

一次 HTTP 请求最多自动恢复并重试一次，仍被拦就交回 GUI 的 10–60 分钟退避。
HTTP 至少间隔 1.6 秒，GUI 每本仍间隔 4 秒；不能把带 __DATA__ 的正常短结果误判为验证。
纯限流、其他验证码和异常页面不写成“没找到”缓存。

设置中的 `douban_browser_recovery` 默认开启，可关闭并中止正在进行的浏览器恢复。
界面只在主线程显示查询状态；文件、Cookie、浏览器、WebSocket 均在工作线程处理。
退出时取消恢复并只终止自身拥有的浏览器，回收输出线程与临时资料目录。
`tests/zlib/test_douban_recovery.py` 使用假 HTTP / CDP 和真实 Tk 测试；真实 Chrome 另用本地拦截页面验收。

这不是免封方案。仅支持该 PoW 形态，仍须遵守站点 robots、使用规则与频率限制；
缺少 Chrome / Chromium 或浏览器代理包含认证时，显示原因并保持退避。

## 21. v1.33.0 新增：图片找书（AI 视觉识别 → 书名匹配 → 下载）

| 模块 | 职责 |
|---|---|
| `zlib_dl/vision.py` / `BookVisionService` | 本地图片预处理（EXIF 方向、旋转、最长边缩小、宽幅切分、统一 JPEG）、OpenAI 兼容 Chat Completions 视觉请求、书名 JSON 解析与去重；不 import tkinter、不碰数据库 |
| `zlib_dl/vision_secrets.py` + `storage.ConfigManager` | API Key 的 DPAPI 加解密；`settings.json` 只写 `***` 与密文，完整密钥仅在 `ConfigManager.vision_api_key()` 内存里 |
| `gui/vision_view.py` / `VisionMixin` | 图片找书页：照片预览、可编辑识别清单、逐条 Z-Library 搜索结果、勾选入队；后台线程只通过 `run_async` / `post_to_ui` 回主线程 |
| `gui/settings_tools.py`（AI 识别页） | 服务地址/模型/密钥/超时/图片尺寸/代理/JSON 模式/自动匹配等设置；`settings_view.py` 提供表单未保存时的连接测试与清除密钥 |
| `title_match.py` / `SearchService` / `DownloadManager` | 复用既有书名匹配、格式偏好、域名与账户调度、队列与断点续传；图片找书不新增网站接口 |

请求格式以 DeepSeek 官方文档为准（2026-11 核对）：`base_url=https://api.deepseek.com`，
`POST /chat/completions`，`model=deepseek-flash`，`messages[].content` 数组使用
`{"type":"image_url","image_url":{"url":"data:image/jpeg;base64,...","detail":"high"}}`。
中转站按 `/v1` 之类的根地址自动补 `/chat/completions`。官方单图 32 MiB / 请求体 48 MiB；
本工具统一转 JPEG、默认最长边 3000 px，并把多图（含切分）限制为 8 张。
`response_format=json_object` 为可选项，服务端报 400/422 时去掉该字段自动重试一次。

数据流：
```
照片 → prepare_images() → 一次视觉请求 → DetectedBook[]
     → 可编辑书名清单（用户确认） → match_titles(search, delay=0.8s)
     → SearchPage.books → 用户勾选 → add_books_to_queue() → 既有下载队列
```
AI 结果绝不当成网站资源，也不自动下载；书名一致且作者不冲突才自动勾选，
相近结果标“请核对”。服务地址强制远程 HTTPS（http 仅限本机/内网），
`trust_env=False` 避免系统代理偷偷改出口；可显式选择走程序代理。
API Key 不进入 `logs/`、`data_tools.create_backup()` 与 `diagnostic_summary()`。

测试：`tests/zlib/test_vision.py` 用 `fake_http.FakeSession` 覆盖官方/中转站 URL、
图片切分与旋转、请求体、400 重试、错误脱敏、密钥加密/备份/诊断、页面与整合流程（不联网）。

### v1.33.1：识别成功后继续添加

`_vision_state` 增加 `recognized_paths / matched_keys / row_iids`：
- 两个添加入口在已有结果时改名为「继续添加图片…」/「继续粘贴图片」，并先通过
  `_vision_ask_add_mode()` 询问 `keep / clear / cancel`；Ctrl+V 也复用 `vision_paste_image()`。
- `keep`：旧图片、书名清单、手工修改、匹配表与勾选状态全部保留；`vision_recognize()`
  只把 `paths - recognized_paths` 发给 AI，识别完成后把去重书名追加进可编辑清单；
  `vision_start_match(incremental=True)` 只处理 `matched_keys` 里没有的标题，按规范化书名生成稳定行 ID。
- `clear`：调用 `vision_clear()` 清掉照片、清单、匹配表与关联状态后再加入新图片。
- 多图预览把所有图片路径一起交给缩略图画布，新增后全部重排显示（不再只存 `preview_index` 轮换）。
- AI 连接测试状态改用 `vision_connection_status_var`，不与图片页的 `vision_status_var` 共用。

### v1.34.0：多套 AI 配置与可调整的图片找书布局

- `zlib_dl/vision_profiles.py`：配置规范化、地址/模型/数值校验、名称去重、每套密钥密文的加解密与公开摘要。
  `models.Settings` 增加 `vision_profiles / vision_active_profile / vision_profile_name`，
  `ConfigManager` 按 profile 索引保存/读取 DPAPI 密文；`vision_api_key(index)` 只把明文留在内存。
- `gui/vision_profiles.py`：设置页与图片找书页共用的切换、另存、删除动作；切换时把当前表单写回旧配置，
  再把目标配置的地址/模型/开关写入 `ctx.settings`，并同步两组下拉框和表单。
- 图片找书主体改用两层 `ttk.PanedWindow`：外层左右分栏（照片预览宽度），内层上下分栏（书名清单 / 匹配结果）。
  `vision_preview_width / vision_top_ratio` 持久化；`vision_photo_preview.py` 把所有图片排成缩略图同时显示，
  点击任一张才在独立 `Toplevel` 里后台解码一次；取消原悬停浮窗与点击轮换，消除连续重绘卡顿。
  大图 `_render()` 按当前倍率用 PIL 重采样生成真正放大/缩小的 `PhotoImage`（旧版
  `Canvas.scale()` 只改图片项坐标、位图大小不变，导致滚轮无效），倍率相同不重复生成；
  滚轮 / +/- / Button-4/5 绑到 `Toplevel` 与所有子控件，缩放时保持图片中心。
  `_install_outside_click()` 在主窗口装一次性 `<Button-1>`：点在弹出窗口外即 `hide()`
  并解绑，点缩略图自身交给 `click_at`。`after(60)` 等窗口真正有几何后再首次渲染，
  避免 withdrawn 根窗口下 `winfo_width()=1` 导致 photo 为 None。
- 缩略图解码缓存 `set_images()`：`(path, rotate) → PIL.Image`，`redraw()` 纯主线程按当前画布宽度
  排版并从缓存贴 `PhotoImage`；`<Configure>` 合并成一次 `after(25)` 重画。窗口缩放只重排、
  不丢照片，也不会重复解码。主题切换经 `on_theme_change` 重配色。
- 单图状态放在 `_vision_state`：`results[path]`、`book_sources[书名]`、`row_sources[iid]`、
  `excluded`（不参与识别）、`focus_path`（聚焦）。缩略图左上角勾选切换 `excluded`、右上角 ×
  调 `_vision_delete_image(path)`（同步清理清单、匹配表与 temp 文件，单张也可删），
  点主体调 `_vision_focus_image(path)` 并放大。`vision_recognize()` 逐张调用服务，只发
  `未识别 ∩ 未排除` 的照片；每张结果独立保存，避免一次批量返回无法追溯来源。
- 分组着色：`VISION_IMAGE_COLORS/TINTS` 按图片序号取色，`_vision_tag(path[, focus])` 给
  `Text` 与两个 `Treeview` 登记同色标签。多图时 `_vision_rebuild_text()` 写「── 图片 N ──」
  分隔线并按行打标签；`_vision_book_text()` 过滤标题行，保证复制 / 匹配 / 批量打开只用纯书名，
  且以用户可编辑文本为准。`_vision_apply_focus()` 给聚焦照片对应的清单范围与结果表行换高亮标签。
- `gui/vision_book_table.py`：`VisionBookTable` 是红框里书名清单的可见控件（序号 / 书名 /
  作者 / 匹配结果 / 来源照片），隐藏的 `tk.Text` 退居数据模型，因此复制 / 匹配 / 旧调用不变。
  `_vision_sync_book_table()` 从模型生成行：分组标题变成分隔行，普通行拆出书名/作者，
  「匹配结果」实时取下方结果表的 `result` 列。右键提供复制书名 / 作者 / 整行 / 全清单、
  打开豆瓣链接、按书名搜索、编辑 / 删除 / 添加行，Ctrl+C 复制选中行书名。
- `_vision_result_context()`：下方结果表的专用右键菜单。`bind_book_table_actions()` 的
  通用菜单要求 `mapping[iid]` 有 `Book`，「未找到 / 等待 / 出错」行没有 Book 会直接返回；
  这里按 `wanted` 列解析出书名，补上复制 / 豆瓣 / 搜索 / 删除，已有 Book 的行返回 None
  交回通用菜单处理。
- 清空 / 恢复：`vision_clear(confirmed=...)` 先 `askyesno` 确认，`_vision_snapshot()` 深拷贝
  图片、分组结果、清单文字、匹配表每行 values/tags 与勾选集合；`vision_restore()` 完整回填并
  重画表格 / 缩略图。提示条「撤销」与工具栏「恢复清空」都调它；`_add_paths(mode='clear')`
  用 `confirmed=True` 避免重复询问。
- 书名表格列布局：`VisionBookTable` 复刻 `DataTable._resize_* / _reorder_* / _save_layout`
  逻辑（拖分隔线、双击自适应、拖表头换序、列菜单），`table_layouts.vision_books` 独立持久化；
  `TableLayoutMixin._configure_table_layouts()` 末尾调用其 `configure_layout()`。
  弹出大图 `_show_window()` 增加最大化/还原（`state('zoomed')`，失败退回 geometry）与
  `iconify()` 最小化；预览画布 `<MouseWheel>` 走 `thumb_zoom()` 改 `_thumb_size` 后重排，
  与大图窗口 `zoom()` 分离。
- 文字自适应与重新匹配：`_vision_wrap_labels` 收集预览栏说明标签，`<Configure>` 触发
  `_vision_fit_wraplabels()` 按 `left.winfo_width()` 重设 `wraplength`；`_vision_status_fit()`
  用页脚标签 / 父容器宽度给状态文字折行，两者都不再写死 240 / 920。两张表分别用
  `VisionBooks.Treeview`（赭石暖色）与 `VisionResults.Treeview`（黛青冷色）的
  `style.map(background/foreground, selected)`，主题切换时由 `_vision_configure_table_tags()` 重配。
  `vision_start_match(items=..., force=True)` 支持只重查指定行：`_vision_selected_match_items()`
  从结果表取当前 wanted/author，`_vision_edit_and_rematch()` 弹输入框改完书名再重查，
  `VisionBookTable._rematch_rows()` 从清单表格取勾选行；重查只清理对应 iid，其它结果不动。
- 添加 / 批量选择：`_vision_add_book_row()` 用 `parse_title_list()` 解析一行或多行，
  写入 `vision_text`、`detected` 与 `book_sources` 后调用 `vision_start_match(items=..., force=True)`
  只查新增书名。`_bind_vision_table_selection()` 给两个 Treeview 绑定 Ctrl+A / Delete；
  `_vision_append_selection_commands()` 在每次重建右键菜单时追加全选、取消和按状态选择，
  `_vision_delete_selected_results(confirmed=...)` 与 `VisionBookTable._delete()` 都先 askyesno。
- 交互裁剪 / 纠偏：`_preview_source()` 按 `_deskew_angle` 缓存旋转图，只用于显示；
  `_draw_crop_overlay()` 画暗色外框、裁剪边界和四个边手柄，`_crop_hit()` 区分
  左 / 右 / 上 / 下 / 整体移动，初始 `_crop_rect` 为整幅图、不预先缩进；
  `_crop_drag_move()` 把画布位移换算成原图像素。左键只调整裁剪框，
  `_right_pan_start/_move` 在裁剪模式下用右键平移图片并同步重画外框；
  四个 Spinbox 分别控制同一 `_crop_rect`。纠偏时 `_deskew_drag_start/_move` 把按住
  图片的切线方向拖动换算成角度并同步数值框 / 滑块，`_schedule_preview_render()` 合并重画。
  `save_crop()` / `save_deskew()` 都先 askyesno，确认后才把预览结果赋给 `source`，
  再由 `_save_current_image()` 覆盖原文件并刷新缩略图缓存。
- 大图窗口：`vision_photo_geometry` 保存 `WxH+X+Y`，`_remember_geometry/_save_geometry`
  在 Configure / hide 时写回；`fit_window()` 重置基础倍率。`<Double-Button-1>` 经
  `_schedule_maximize_toggle()` 在最大化 / 还原之间切换。Windows 上 `wm transient`
  会把顶层窗口装饰成无最大化 / 最小化的工具窗口，所以预览窗口不用 transient；
  `_restore_native_window_buttons()` 清掉 WS_POPUP / owner 并恢复 WS_MAXIMIZEBOX、
  WS_MINIMIZEBOX，使系统标题栏按钮可用。关闭交给标题栏、Esc 或点击窗口外。
- 行底色与悬停：`_vision_configure_table_tags()` 给每张照片的分组标签只配来源文字色，
  不再配 `background`；普通行因此保持 `Treeview` 自己的 surface。选中由
  `VisionBooks.Treeview` / `VisionResults.Treeview` 的 `style.map` 处理，聚焦照片与 `<Motion>`
  悬停分别用 `vision_focus_*` 标签和 `hover` 标签着色，`<Leave>` / 重画时移除。
  单张图片不会被默认聚焦，避免首行常带彩色底。
- 预览栏配色：`VisionPane.TLabelframe` / `VisionSurface.TFrame` / `VisionNote.TLabel`
  统一取 `P["surface"]`；经典 `tk.Canvas` 用 `_zlib_vision_canvas` 标记，主题切换时
  `refresh_widgets()` 保持 surface，而非通用的 `P["bg"]`。
- `SettingsMixin._sync_vision_key_display()`：按「显示 API Key」勾选状态把表单里的 `***`
  换成 `ConfigManager.vision_api_key()` 的明文（取消勾选恢复占位符）；`snapshot()` 把未改动的
  明文归一化成 `***`，避免误判脏表单或重复写盘。明文只存在窗口内存，不进入日志 / 配置 / 备份。
  `build_settings()` 把「测试 AI 连接」加入窗口底部 `FlowToolbar`，与保存 / 恢复默认同排。
- 强制 JSON 输出默认 `True`；`BookVisionService` 遇到 400/422 自动去掉 `response_format` 重试一次。
- 视觉响应兼容层：`_message_fields()` 按 `message.content → reasoning_content / reasoning → choices[0].text → 顶层 content`
  收集候选字段，`_content_text()` 展开多模态文本块，`_json_candidates()` 兼容纯 JSON、```json 围栏、
  前后说明文字与未闭合围栏。`_parse_response()` 依次尝试各字段；合法 JSON 但 `books=[]` 用
  `VisionNoBooksError` 区分，不误触发兼容重试。只有所有字段都解析失败才抛「不是 JSON」。
- 标准请求解析失败时用 `build_messages(..., compact=True)` 重试一次：单条 user 消息、图片只保留
  `image_url.url`、不传 `response_format`、`max_tokens` 从 4096 放宽到 8192。连接测试仍用
  `max_tokens=4` 的文本请求，不受影响。
- `_preview()` 对所有日志预览统一脱敏：图片 data URL、Bearer / sk- 令牌、超长 base64、
  `redact()` 已覆盖的凭据字段；日志分别记录连接、HTTP、响应体、字段解析、兼容重试环节，
  不写完整响应、不写图片、不写密钥。`data_tools.create_backup()` 用 `public_profiles()`
  清理 `key_blob / has_key`，诊断摘要只报告配置数量。
- 回归：`tests/zlib/test_vision.py` 用 FakeSession 覆盖 WorkBuddy 中转 `content + reasoning_content`、
  Markdown 围栏、content 文本块 / 旧式 `choices[0].text`、兼容重试、日志脱敏与官方 DeepSeek 正常路径；
  另用真实 Tk 覆盖窗口缩放后缩略图仍在、单/多图删除、只识别勾选图片、分组颜色与聚焦高亮、
  结果表来源标签，以及手工编辑清单仍驱动匹配。后续三批新增：滚轮真正改变位图尺寸 / 点窗口外关闭、
  书名清单表格列与右键复制、无结果行右键菜单；清空确认 / 恢复、列宽拖动与持久化、弹出窗口
  最大化最小化、滚轮调整缩略图大小；文字随宽度自适应、编辑书名后只重新匹配选中行、两表选中样式。

## 22. v1.36.0–1.36.1 书单找书（文件文本 → 本地候选 + AI 核对 → 逐本匹配）
- `booklist_extract.py` 只做本地文本提取：PyMuPDF（`fitz`，备选 `pypdf`）读 PDF 文字层；
  OOXML DOCX / XLSX 与 ODT / ODS 用 `zipfile + ElementTree`；旧 `.doc` 优先 Word COM，
  无 COM 时取 WordDocument 流里的 Unicode 片段；旧 `.xls` 从 BIFF LABEL 记录抽字符串；
  CSV / TSV / HTML / JSON / EPUB / TXT 分别按格式清洗。扫描版 PDF 无文字层时明确报错，
  不把空清单当成「没有书」。`build_document()` 统一返回 `BooklistDocument`，`chunk_text()`
  按段落切到约 12k 字并保留少量重叠，超长文档 `_focus_text()` 选书目线索最密的窗口。
- `booklist_ai.py` 复用 `BookVisionService._post()` / `_message_fields()` / `_json_from_text()`
  的凭据、代理、脱敏日志、JSON 模式与中转站兼容重试，但只发送文字。`BOOKLIST_PROMPT`
  要求从书名号、编号书单、表格列、作者书名组合、裸书名和古籍里抽书，排除文章标题、
  出版社、视频 / 播客 / 电视剧、日期、评分与正文句子，并给 `evidence` 原文片段。
  `parse_chunk_books()` 复核书名或 evidence 是否出现在原文，过滤方括号中的视频节目；
  `recognize_document()` 逐段请求、跨 `(title, author)` 去重，单段失败不影响其它段。
- `gui/booklist_view.py` 新增 `BooklistMixin` 与 `pages.PAGES` 的 `booklist` 页：可编辑原文、
  AI 提取出的书名清单和 Z-Library 匹配结果表三段。沿用 `title_match.match_titles()`、
  `SearchService`、格式偏好、勾选下载 / 待开始队列 / 暂存；`FlowToolbar` 保证 1024×640
  最小窗口下所有按钮可见。主窗口 `smart_paste()` 对大段荐书文章 / 阅读记录自动转到本页。
- AI 配置仍由 `Settings.vision_*` / `vision_profiles` 提供，设置页「AI 识别」同时说明
  图片找书与书单找书共用；密钥仍只经 `ConfigManager.vision_api_key()` 读取，不写日志 /
  备份 / 诊断包。`BooklistAIService` 懒加载并挂在 `AppContext.booklist_ai`，不新增数据库字段。
- v1.36.1 召回修复：`extract_title_candidates()` 是「召回保险」：书名号、
  《N. 作者《书名》》编号条目、英文引用格式 `Author. Title. Publisher. Year.` 三类信号
  在本地抽候选（`_author_before` 去国籍 / 角色词，`_english_title` 保护 `John D.` 这类缩写、
  过滤出版社与 Editors、区分作者 / 标题）。`recognize_document()` 把候选按条目写入提示词，
  要求模型逐条核对并返回 `rejected`，再合并「AI 结果 ∪ 未被拒绝的候选」；`_same_title()`
  把副标题简写 / 全称视为同一本（编号不同不算），原文全称优先并补作者。
  分块 4000 字、`max_tokens=8192`；`finish_reason=length` 触发 `_split_chunk()` 递归切半重试
  （上限 3 层），仍失败或 HTTP 报错时直接用该段候选兜底。单段失败不再整份失败。
  实测 `H:\李录推荐阅读.pdf`：本地候选 142 条；模型每段只回 3 本时最终仍得 144 本。
- 清单表格：`gui/booklist_table.py` 的 `BooklistBookTable` 用 Treeview 显示「序号 / 书名 / 作者」，
  序号由 `set_rows()` 按当前顺序从 1 编号；双击 / 回车调用 `_booklist_edit_row()`，右键菜单提供
  复制、编辑、删除（先确认）、添加、重新匹配。隐藏的 `booklist_books_text`（Text）仍是唯一数据源，
  `_booklist_sync_table()` 在每次写入后重建表格；编辑 / 删除会同步作废旧匹配行。
- 布局：`booklist_side_panes`（水平 `PanedWindow`）把 ① 原文与 ② 提取清单左右并列，
  分隔条比例存 `Settings.booklist_text_ratio`（0.25–0.75），恢复用有界重试避免后台轮询。
- 回归：`tests/zlib/test_booklist.py` 覆盖 PDF / DOCX / XLSX / TXT / CSV / HTML / JSON
- v1.36.3 修复「只匹配 200 本」：`title_match.parse_title_list()` 原来内置 `MAX_BATCH = 200`，
  解析到 200 条就 `break`，`gui/booklist_view.py` 的 `_booklist_items()` 拿到的待匹配清单被静默
  截断——界面显示「识别 1105 本」，匹配却只有「完成 200 / 200」。现在解析默认返回全部书名，
  需要限额时由调用方显式传 `limit=`（不再有静默丢弃）。上千本的书单要跑很久，
  `booklist_start_match()` 会跳过已出结果的书名（中途「停止」后再点「开始匹配」只补没查过的），
  进度区显示「已用 / 预计还需」；匹配中只更新当前行的勾选标记，不再逐行全表 `sync()`。
  同时修正等待行的列错位：`DataTable` 的「选择」列由 `set()` 自动补，`add()` 现在传其余 8 列，
  未查到的一行也显示书名（`_booklist_finished()` 按「结果」列判断是否已查过）。
  匹配行的键改为「书名 + 作者」（`_booklist_key()`）：同名不同书各占一行；`_booklist_show_books()`
  也按同一键去重，避免提取清单按书名去重时白丢书。
- 匹配结果表加「序号」列（`_booklist_renumber()` 按当前顺序重排，追加 / 续跑时接着往下编）。
  表格底部留白来自 `DataTable._snap_rows()` 只绑了 `<Configure>`：页面重新 pack、批量加行时
  没收到 Configure 就不再按高度对齐。现在另绑 `<Map>`、在 `add()` / `delete()` / `clear()` 后调度，
  并提供 `refresh_layout()`（`_on_show_booklist()` 与匹配结束时调用，进度每 25 条也调一次）。
  文本提取、分块重叠与长度上限、提示词证据约束、裸书名保留 / 视频节目与无证据臆造过滤、
  分段去重、FakeSession 复用凭据和 GUI 提取 → 可编辑清单 → 匹配表 / 复制 / 清空。

## 23. v1.37.0 识别历史（图片找书 / 书单找书共用）
- 存储：`zlib_dl/db.py` 新增表 `recognition_history(id, kind, title, source, books, count, created_at)`
  与索引；只新增表，不改 `SCHEMA_VERSION`，旧版程序仍能打开同一数据库。`books` 为 JSON 数组，
  元素只含 `title / author / confidence / source / path`——不存图片、原文、书名以外的请求内容或凭据。
  `save_recognition()` 写入后按 `kind` 只保留最近 100 条（默认 `keep=100`），避免无限增长。
- 写入点：`gui/booklist_view.py` 在 AI 提取与本地候选兜底完成后各存一条（`_booklist_save_history()`，
  标题取文件名，多份写「等 N 份」）；`gui/vision_view.py` 在识别完成且确有新增时存一条
  （`_vision_save_history()`，标题「N 张照片：第一张 等」，来源记录各照片文件名）。
  写库失败只记日志，不影响识别结果与后续匹配。
- 载入：共用 `gui/recognition_history.py` 的 `show_recognition_history()` 对话框（时间 / 来源 / 本数，
  加载 / 追加 / 删除）。书单找书「加载」替换清单并清空旧匹配表；图片找书把历史书名挂在
  `state["results"][""]`，在清单里显示为「── 历史记录：N 本 ──」分组，与照片分组互不干扰，
  `_vision_items()` 仍按纯书名行参与匹配。重复书名按「书名 + 作者」去重，不重复列出。
- 兼容：历史记录随 `zlibrary.db` 一起进入数据备份与恢复；旧备份恢复后由 `_ensure_schema()`
  自动建表。GUI 回归见 `tests/zlib/test_recognition_history.py` 与两个页面的载回用例。
