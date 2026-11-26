# 第 1 阶段：heartleo/zlib 源码分析（Z-Library 工具移植依据）

分析对象：`https://github.com/heartleo/zlib`（Go 1.25，MIT，CLI + TUI）。
分析方式：完整阅读源码（client/eapi/download/domain/challenge/parser/cmd）、
`docs/eapi.md`、EAPI 端点文档（baroxyton/zlibrary-eapi-documentation）、
Python 实现参考（bipinkrish/Zlibrary-API），并在 2026-10-06 从本机对真实域名做了只读验证。

本文件只记录**已验证的事实**。任何未经源码或真实响应确认的 URL/参数/Header 都不进入实现。

---

## 1. 源码模块地图与移植价值

| heartleo/zlib 文件 | 职责 | 移植决策 |
|---|---|---|
| `client.go` | HTTP 客户端、cookie 快照、挑战重试、DiamWall 判定、重定向上限、登录页检测 | ★ 移植（Python 版 `client.py` + `domains.py`） |
| `eapi.go` | EAPI 登录、HTML 登录回退、搜索、`eapiRequest`、字段映射 | ★ 移植（核心） |
| `eapi_book.go` | 图书详情 `/eapi/book/{id}/{hash}`、下载链接 `/file` 解析 | ★ 移植 |
| `eapi_profile.go` | `/eapi/user/profile` 额度、`/eapi/user/book/downloaded` 历史 | ★ 移植 |
| `download.go` | 下载重试（502/503/504 + 连接错误）、退避、文件名清洗、Content-Disposition | ★ 移植并增强（`.part`、Range、最终校验） |
| `domain_probe.go` | 域名健康分类 `healthy/challenged/diamwall_blocked/redirect_loop/http_error/network_error/invalid_domain` | ★ 移植（`domains.py`） |
| `domain_policy.go` | 域名白名单、子域名规则、HTTPS 源站校验 | ★ 移植 |
| `challenge.go` | JS 反爬 PoW（SHA1）求解 `c_token` | ★ 移植（`challenge.py`） |
| `constants.go` | 扩展名、语言、排序枚举 | ★ 移植 |
| `book.go`/`profile.go`/`search.go` | 模式分派（HTML/EAPI） | ○ 只取 EAPI 分支 |
| `parser.go` | HTML 回退解析（搜索/详情/历史/额度） | △ 低优先级，作为 EAPI 不可用时的降级 |
| `kindle.go` | SMTP 投递 | ✗ 本工具不做（非需求） |
| `internal/cli/*` | cobra 命令、TUI、主题、JSON 输出 | ✗ 仅参考 `/--json` 输出形态 |
| `internal/config/session.go` | `~/.config/zlib/session.json` {cookies, domain, mode} 0600 | ★ 移植为多账户 `sessions/account_NNN.json` |

结论：**EAPI + 域名检测 + 挑战求解 + 下载重试**四块逻辑完整存在且边界清晰，可整体移植；
GUI、队列、多账户、SQLite 等是参考项目没有的，属于本项目新增。

---

## 2. EAPI 协议细节（源码 + 实测确认）

### 2.1 鉴权模型

- 鉴权只依赖两个凭据对：`remix_userid` / `remix_userkey`。
- 传递方式（三个都要带，参考 `eapiRequest`）：
  - Cookie：`remix_userid=...; remix_userkey=...`
  - Header：`remix-userid: ...`、`remix-userkey: ...`
  - `POST` 时 `Content-Type: application/x-www-form-urlencoded`；始终 `Accept: application/json`
- UA（参考项目固定值）：`Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36`
- 未登录访问受保护端点返回 `{"success":0,"error":"Please login"}`（HTTP 200，本机实测于 `/eapi/user/profile`、`/eapi/book/{id}/{hash}/file`、`/eapi/user/book/downloaded`）。

### 2.2 登录（两条路径）

**路径 A：`POST /eapi/user/login`**，表单 `email`、`password`。
响应：`{"success":1,"user":{"id":...,"remix_userkey":"..."}}`（旧字段名 `remix_user_key` 兜底）。
`success != 1` 时进入路径 B。

**路径 B：`POST /rpc.php`**（HTML 登录表单，参考 `client.go Login`），表单：
```
isModal=true  email=...  password=...  site_mode=books  action=login
isSingleLogin=1  redirectUrl=  gg_json_mode=1
```
成功后从 cookie jar 取 `remix_userid`/`remix_userkey`，继续以 EAPI 模式工作。
错误响应形如 `{"response":{"validationError":"Incorrect email or password"}}`。

参考项目实测（docs/eapi.md，2026-09-04）：`/eapi/user/login` 会返回
`400 {"success":0,"error":"Authorization failed"}`，而同一账号用 `/rpc.php`
下发的 key 访问 profile/search/downloaded 全部 `success:1`。**因此回退不是可选项，是必需项。**

### 2.3 端点清单（全部经源码或实测确认）

| 功能 | 请求 | 关键字段 |
|---|---|---|
| 额度/Profile | `GET /eapi/user/profile` | `user.downloads_today`、`user.downloads_limit`；旧版字段 `dailyDownloadsCount`、`dailyDownloadLimit` 兜底 |
| 搜索 | `POST /eapi/book/search` | 表单 `message,page,limit`；可选 `e=1`（精确）、`yearFrom`、`yearTo`、`languages[]`、`extensions[]`、`order` |
| 图书详情 | `GET /eapi/book/{id}/{hash}` | 响应 `book` 对象，字段同搜索条目 |
| 下载链接 | `GET /eapi/book/{id}/{hash}/file` | `file.downloadLink`（兜底 `downloadLink`/`url`/`link`） |
| 多格式 | `GET /eapi/book/{id}/{hash}/formats` | `books:[{id,hash,extension,filesize,filesizeString}]`（本机实测可用） |
| 今日新书 | `GET /eapi/book/recently` | 未登录仅 `{"success":1}`；登录后返回书目（用于“今日新书”） |
| 下载历史 | `GET /eapi/user/book/downloaded?page&limit` | `books[]`、`pagination` |
| 域名列表 | `GET /eapi/info/domains` | `domains:[{domain,contentAvailable,isRedirector}]`（本机实测，zlib.bz 返回 5 条） |
| 热门 | `GET /eapi/book/most-popular?switch-language=` | 参考用，暂不实现 |

搜索响应结构（本机实测）：
```
{"success":1,"books":[...],"exactBooksCount":N,
 "pagination":{"limit":3,"current":1,"before":false,"next":2,"total_items":463,"total_pages":155}}
```
书目字段（实测全集）：`id, hash, title, author, year, publisher, identifier(ISBN), isbn,
language, cover, extension, filesize, filesizeString, href, dl, description, md5, sha256,
pages, edition, series, volume, interestScore, qualityScore, kindleAvailable,
readOnlineAvailable, readOnlineUrl, content_type, date（搜索为空）`。
`year`/`filesize`/`id` 可能是数字或字符串 → 移植 `eapiString` 的宽松转换。

下载链接的构造（`mapEAPIBook`）：
```
id/hash 都有 → {domain}/eapi/book/{id}/{hash}/file
否则        → absolutize(domain, item.dl)
```

### 2.4 解包与错误语义

- 非 2xx 只要 body 是带 `success` 字段的 JSON 信封，就把 body 交给上层提取
  `error` 文本（“daily limit reached”“not authorized”等原样保留），否则按 HTTP 错误抛出。
- `{success:0,error:...}` 视为业务错误，`error` 文本必须保留到日志。
- 用 `json.Number` 解析数字，避免大 ID 精度丢失（Python 用 `int` 无此问题）。

---

## 3. 域名管理（ZLIB_DOMAIN / doctor）

### 3.1 解析优先级（`urls.go` + `root.go`）

1. `SetDefaultDomain()`（代码覆盖）
2. 环境变量 `ZLIB_DOMAIN`
3. 内置默认域名
新客户端构造时解析；`--domain` 优先，其次环境变量，最后 session 记录的域名。
**登录成功会把域名写回配置**，解决“登录成功但下条命令失败”（常见原因：过期 `ZLIB_DOMAIN` 覆盖了新登录域名）。

### 3.2 白名单（`domain_policy.go`）

```
1lib.sk, article.sk, articles.sk, z-lib.fm, z-lib.gd, z-lib.gl,
z-lib.sk, z-library.ec, zlib.bz, zliba.ru
```
规则：必须 HTTPS 源站、无端口/路径/查询/凭据；hostname 等于后缀或为其子域名。
`zliba.ru` 是纯跳转器：EAPI 登录前必须跟随到最终源站（POST 被 302 会退化成 GET 丢 body，见 issue #18），
且最终源站要再次过白名单。

### 3.3 域名健康状态（`domain_probe.go`）

只做未登录 GET，不改客户端默认域名。手动跟随重定向（上限 3），逐跳判定：

| 状态 | 判定 |
|---|---|
| `healthy` | 2xx 且无挑战/无 DiamWall |
| `challenged` | 命中 JS 挑战页（HTTP 503 + `'40位HEX','c_token='`），**可用**，客户端会自动解 |
| `diamwall_blocked` | 513/517 状态；或 HTML title 含 diamwall；或中途出现 `__diamwall` cookie 且重定向链始终不落地 |
| `redirect_loop` | 回到访问过的 URL / 超过 3 跳且无 DiamWall cookie |
| `http_error` | 其它非 2xx |
| `network_error` | DNS/TLS/超时/读体失败 |
| `invalid_domain` | 不是绝对 HTTPS URL / 路径不合法 |

重要坑（源码注释明确）：
- `__diamwall` 是**放行**后的 clearance cookie，不能一见到就判被封，否则把所有可达域名误判。
- DiamWall 检测只认 513/517 状态或 HTML `<title>` 含 diamwall；body 里裸字符串会误伤（书名/查询回显）。
- EAPI 响应是 JSON → 跳过 body 扫描，只保留 DiamWall 状态码判定。

`doctor --eapi` 的探测路径是 `/eapi/info/domains`（未登录可用，本机实测）。

### 3.4 本机实测（2026-10-06）

| 域名 | `/eapi/info/domains` 结果 |
|---|---|
| `zlib.bz` | HTTP 200，EAPI 正常；首页 503 挑战页；搜索/详情/formats 未登录可用 |
| `zliba.ru` | HTTP 302（跳转器） |
| 其余 8 个 | 12s 超时（本机网络不可达，不代表对方故障） |

`GET /eapi/info/domains` 返回的动态列表（zlib.bz 给出的）：
`z-library.sk, 1lib.sk, article.sk, articles.sk, proxy.zlibraryproxies.workers.dev`。
→ 动态列表可作为**候选补充**，但仍须过白名单（或明确允许 labor 代理域名，需单独评估）。

---

## 4. DiamWall 与 JS challenge

### 4.1 DiamWall 判定（`client.go`）

- 状态码 `513`（Verifying your browser）/ `517`（Access Denied）→ 拦截。
- 或 Content-Type 为 HTML 且 `<title>` 匹配 `diamwall`（大小写不敏感）。
- **不**扫描正文裸字符串；**不**看 `__diamwall` cookie 单独判死。

### 4.2 JS 挑战求解（`challenge.go`，可 1:1 移植）

页面特征：`['<40位十六进制>','c_token=','array']`。
算法：
```
c = 40 位 hex 串
n1 = int(c[0], 16)
找最小 i≥0 使 sha1(c + str(i))[n1] == 0xb0 且 [n1+1] == 0x0b
c_token = c + str(i)
```
将 `c_token` 写入 cookie 后重试。重试预算 10 次、退避 1.5s 起、封顶 15s（源码注释：实测成功尝试次数中位数附近，
预算 4 会有一半失败）；必须**有界**，否则顽固端点永不返回。

### 4.3 其它网络细节

- 重定向上限 10，超限报 `ErrRedirectLoop`。
- 跨站重定向要剥掉 `remix-userid`/`remix-userkey`（net/http 不会自动剥自定义头，防止 key 泄露给 CDN/攻击者）。
- 命中登录页（`id="loginForm"`）→ 视为 `SessionExpired`（HTML 模式下）。
- 请求 UA 固定；HTML GET 另带 `Accept-Language: en-US`、`Sec-Fetch-*`、`Upgrade-Insecure-Requests`。

---

## 5. Session 保存（`internal/config/session.go`）

```
~/.config/zlib/session.json   (0600)
{"cookies":{...},"domain":"https://z-lib.gd","mode":"eapi"}
```
登录成功即保存；`newClient()` 先 `SetDomain` 再 `SetCookies`（jar 按 domain 落盘）。
本项目扩展为**每账户一个文件**，并额外保存 user_id、登录方式、额度快照；**绝不保存密码**。

---

## 6. 下载重试与文件处理（`download.go`）

- `DefaultDownloadRetries = 3`（环境变量可覆盖，0 关闭）；退避 1s 起指数增长。
- 只重试：连接错误、`502/503/504`。其余 4xx/5xx 一律不重试（重复只会得到同样答案）。
- EAPI 模式下先解析 `/file` 拿 `downloadLink`，再下载；302/301 手动跟随。
- 文件名：优先 `Content-Disposition: filename=`，否则 URL 末段；`sanitizeFilename` 去掉目录成分
  （防 `../`）；`cleanFilename` 去掉尾部 ` (z-library.sk, ...)` 域名组。
- 失败时 `os.Remove(destPath)`，不留半成品；进度回调 `(written,total)`。
- 下载客户端**不设总超时**（CDN 慢），连接/读取超时另行考虑。

---

## 7. JSON 输出方式（`internal/cli/json.go`）

`printJSON`：`json.Encoder` 输出单个 JSON 文档 + 换行、无装饰，直接可被 jq/脚本消费。
本项目 GUI 内部不需要，但**服务层保留 `to_dict()`**，方便日志与测试断言。

---

## 8. 关键数据结构（映射到 Python dataclass）

| Go | Python | 说明 |
|---|---|---|
| `Book` | `Book` | id, hash, isbn, url, cover, name, authors[], publisher, year, language, extension, size, rating, quality, description, download_url |
| `SearchResult` | `SearchPage` | books[], page, total_pages, total_items |
| `DownloadLimit` | `DownloadLimit` | daily_amount, daily_allowed, daily_remaining |
| `DownloadHistoryItem/Result` | `HistoryItem/HistoryPage` | 同上 |
| `DomainCheck/DomainStatus` | `DomainCheck/DomainStatus` | 七态枚举 |
| `ClientMode` | `ClientMode` | html / eapi |
| `Session` | `SessionRecord` | cookies, domain, mode, user_id, email |

---

## 9. 参考项目与本项目需求的差距（新增功能，不在参考源码内）

1. 多账户账户池 + 独立 session 隔离 + 调度（参考项目单 session）。
2. 下载队列 / 任务持久化 / 断点续传（参考项目一次一本、失败删文件）。
3. SQLite 下载历史与本库去重。
4. 简体/繁体二次判定（服务端只有 `Chinese` 标签）。
5. 今日新书 `/eapi/book/recently`（参考项目未用）。
6. 多格式选择 `/formats` + 格式优先级（参考项目未用）。
7. 封面缓存、搜索缓存、GUI。
8. 稳定性增强：`.part` 落盘、Range 续传、目标大小校验、非法/超长/中文文件名、磁盘空间检查。

## 10. 移植红线

- 任何端点、参数、Header、cookie 名、下载 URL 的改动都必须有**源码或真实响应**依据。
- EAPI 无公开稳定契约：所有调用都要能容忍字段缺失/类型漂移（宽松转换 + 明确错误）。
- 登录、搜索、下载三条链路必须共用同一个 `ZLibraryClient`，不许 UI 直接发 HTTP。
- 挑战/ DiamWall 判定保持“窄检测”，避免误报；账号问题与网络问题必须分开处理。

## 11. 2026-11-25：EAPI 搜索被停用，改用网页版 /s/

### 11.1 现象

11-24 起 `POST /eapi/book/search` 开始回答 `400 {"success":0,"error":"Access denied"}`，
11-23 07:35 还是最后一次正常收录。11-24 全天的 HTTP 403 是另一件事（代理节点 IP 被拦）。

### 11.2 判定依据（同一个出口 IP、同一个 UA 实测）

| 请求 | 结果 |
|---|---|
| `GET /eapi/user/profile` | 200，额度正常 |
| `GET /s/test`（网页版搜索） | 200，218 KB，51 条书目 |
| `GET /eapi/book/{旧id}/{6位hash}` | 200，旧书详情正常 |
| `POST /eapi/book/search` | **400 Access denied**（带凭据、不带凭据、三个域名都一样） |
| `POST /eapi/xxx-nonexistent` | 404 Requested page not found（说明 search 路由存在，是被主动拒绝） |
| `POST /papi/search/book/total` | 200 `{"totalFound":150}`（新前端接口，匿名可用） |

结论：不是代理、不是账户、不是额度——网站停用了这一个路由。

### 11.3 新后端的三个变化

1. 前端改调 `/papi/*`（`X-Zbackend: v2-02`）；`/papi/search/book/total` 只给总数，`/papi/search/book` 是 404，书目仍由服务端渲染在 `/s/` 页面里。
2. 书目元素变成 `<z-bookcard id termshash href download language year extension filesize rating quality>`，标题/作者在 `<div slot="title|author">`，封面在 `<img data-src>`。分页在页尾 `pagerOptions.pagesTotal / pageCurrent`。
3. 下载入口变成卡片上的 `/dl/{token}`：带 `c_token` 请求会 302 到 `dln1.ncdn.ec` 的签名直链。用 32 位 `termshash` 去请求 `/eapi/book/{id}/{hash}` 会回 `400 Invalid hash`。

### 11.4 现有实现

- `zlib_dl/web_search.py`：纯解析（`parse_books` / `parse_pager` / `build_search_path`），不发请求。
- `ZLibraryClient.search()`：先试 EAPI，命中“整句 Access denied”才回退网页版，并记 30 分钟冷却；`Access denied by policy` 这类带限定的文案照旧抛出。
- 网页版每页固定 50 条，`limit` 小于 50 时按全局窗口换算网页页码，翻页不跳书。
- 网页版一个 `languages` 参数只认一个值（重复传只取最后一个），`chinese` 已涵盖简繁，所以简繁合并成一次请求。
- `probe_search_api` 见到这条 400 判定为 `search_closed`（`ok=True`），避免把整站域名误判为不可用。

### 11.5 新书详情页（2026-11-26 补）

书目页 `/book/{短码}/{slug}` 是唯一能拿到新书详情的地方，信息分两处：

- `<script type="application/ld+json">` 里 `@type=Book`：简介、作者、出版社、ISBN、
  `numberOfPages`、`datePublished`、`inLanguage`、`review.reviewRating.ratingValue`、
  300px 封面。注意作者名可能被模板包成 `{范文澜}`，要剥掉花括号。
- `bookProperty property_<键>`：年、版次、出版社、语言、文件（`EPUB, 13.48 MB`）。
- 下载按钮 `.dlButton` 的 href 是 `/dl/{token}`，**比搜索卡片上的新**，打开详情时顺带刷新。

坑：`numberOfPages` 可能是 0、`description` 可能是空串（大量用户上传本如此）。
合并时只覆盖有值的字段，否则会把搜索结果里的信息清空。

实现：`zlib_dl/web_book.py` 纯解析，`ZLibraryClient.book_from_web()` 抓页并 merge。
