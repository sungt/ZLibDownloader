微信读书 EPUB 下载器 v4.18
==========================

把当前微信读书账号“有权阅读”的书下载为 EPUB（保留排版样式、图片、脚注、多级目录与封面）。
只能下载账号本身能读到的内容（免费书、已购书、会员卡覆盖的书），不具备、也不尝试绕过付费授权。
仅供个人学习与研究使用，请遵守微信读书用户协议与相关法律。

更新内容见 CHANGELOG.md；代码结构见 ARCHITECTURE.md。


一、启动
--------
- 双击“启动GUI.bat”（需要 Python 3.8 以上，Windows 自带 Tkinter 即可，无需其它依赖）；
- 或直接运行 dist\WeReadDownloader.exe（由 build_exe.bat 打包）；
- 命令行：python WeReadDownloader_GUI.py <bookId 或 Reader/详情页链接>
    --list 只看目录   --workers 2 并发章节（实验）   --fresh 全部重下   --help 查看全部参数


二、第一次使用：准备 Cookie
--------------------------
1. 在浏览器登录 weread.qq.com；
2. 点“下载环境”里的“粘贴…”，贴入 Cookie 字符串（形如 wr_vid=...; wr_skey=...; wr_rt=...），
   或用浏览器扩展导出 Netscape 格式 Cookie 文件后点“浏览…”选择；
3. Cookie 保存在用户目录：%APPDATA%\WeReadDownloader\weread.qq.com_cookies.txt
   （不在程序文件夹里，分享程序不会泄露；旧版放在程序文件夹里的会在启动时自动移过去）；
4. “下载环境”下方的 Cookie 状态行会显示：
   账号尾号 · 登录令牌是否过期 · 能否自动续期，以及联网检查结果“✓ 已登录 / ✗ 未登录”。
   登录令牌过期是正常的，只要能自动续期，下载时会自动续上；
   显示“✗ 未登录”时，付费/会员书只能拿到试读章节，请重新导出或粘贴 Cookie。


三、下载
--------
- 输入 bookId / Reader 链接 / 详情页链接 → “加入队列” → “开始下载”；
- 也可以从“批量添加…”“微信榜单选书…”“豆瓣书单匹配…”“显示书架”加入队列；
- 打开“剪贴板自动探测”后，复制 Reader 链接即自动入队；
- 运行中可暂停 / 跳过当前 / 停止全部；中断的书保留断点，下次自动续传；
- 任一章节失败时不生成残缺 EPUB；“重试失败”会从断点继续；
- 失败原因会显示在下载队列与“历史记录”里（如“无阅读权限：第 17 章起只返回试读片段……”）。

高级设置（默认折叠）：跳过前 N 章、只取前 N 章、分片/章节间隔、全部重下、跳过 Cookie 续期、
保留 .resume 工作区、导出 meta.json、并发章节（1 = 顺序下载；2–3 为实验功能，可能触发限流）。


四、常见问题
------------
- 总是失败、日志写“无阅读权限”：
  付费/会员书在没有权限时服务器只返回约 200 字试读片段。日志会说明是哪种情况——
  未登录（重新导出 Cookie）、账号无权限（需购买或会员卡覆盖）、本书已下架（未买过就无法再读）。
- 日志写“Reader 页面仍缺少 psvts”：多半是微信读书网页协议变化，需要更新下载器。
- 下载慢：分片间隔 0.3 秒、章节间隔 0.8 秒是防风控的默认值；不建议调得太小。
- 杀毒软件误报 exe：v4.18 起打包已关闭 UPX 压缩；仍误报时可改用“启动GUI.bat”源码运行。


五、文件位置
------------
用户目录 %APPDATA%\WeReadDownloader\：
  weread.qq.com_cookies.txt   登录 Cookie
  settings.json               界面设置
  download_queue.json         下载队列（重启后保留）
  download_history.json       下载历史
  saved_results\              榜单/豆瓣匹配结果
  booklist_shortcuts.json     自定义书单入口
  cache.sqlite3               微信读书搜索缓存（3 天过期，可直接删除）
输出目录：*.epub，以及未完成书的断点工作区 .resume-<bookId>\（成功后自动删除）。
程序目录：weread_dl\ 代码、tests\ 测试、启动与打包脚本，可放心分享（不含 Cookie）。


六、开发与打包
--------------
- 运行测试：python run_tests.py（不联网、不读取真实 Cookie）；
- 打包：双击 build_exe.bat —— 先跑测试，再按 WeReadDownloader.spec 打包（不使用 UPX），
  完成后自动清理 build\ 与 __pycache__\，产物在 dist\WeReadDownloader.exe；
- 程序目录是 git 仓库：git log 查看历史，改坏了可以 git checkout 回退。
