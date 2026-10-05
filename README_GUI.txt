微信读书 EPUB 下载器 v4.21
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
    --preset kindle|epub3|archive 输出预设   --sigil Sigil 友好目录   --epubcheck 打包后校验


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
- 失败原因会显示在下载队列与“历史记录”里（如“无阅读权限：第 17 章起只返回试读片段……”）；
- 队列里 Delete 键剔除所选（多项会先确认），Ctrl+Z 撤销最近一次剔除；多选后可整块拖动调整顺序；
- 队列上方可按状态筛选、按书名/bookId 搜索；右键可给单本书另选输出预设、导出/导入队列；
- 已完成的书右键“重新打包”：勾选了“保留 .resume 工作区”时只重新打包不重下，可以换个预设再出一版；
- 双击已完成的书在文件夹里选中 EPUB；批量下载结束时托盘弹出提醒；
- 断网、被限流或登录失效时会自动停止当前书（断点保留），批量下载遇到限流会暂停 5 分钟再继续；
- 本地的设置/队列/历史文件损坏时会自动从备份恢复并提示，坏文件另存为 .corrupt-时间戳。

高级设置（默认折叠）：跳过前 N 章、只取前 N 章、分片/章节间隔、全部重下、跳过 Cookie 续期、
保留 .resume 工作区、导出 meta.json、“全部重下”（仅本次运行有效，不会被记住）、并发章节（1 = 顺序下载；2–3 为实验功能，可能触发限流）、
epubcheck 位置。


四、输出格式（“下载环境”最后一行）
--------------------------------
输出预设：
- 多看（默认）：多看弹注写法，与之前版本完全相同；
- Kindle：正文角标改为文字 [1]，注释放进 <aside epub:type="footnote">，Kindle 可点击弹出；文件名加 [Kindle]；
- 通用 EPUB3：同上，另加无障碍角色，适合 Apple Books、Readest 等；文件名加 [EPUB3]；
- 原样存档：脚注等保持微信读书原样（只把图标指向本地 note.png），便于自己在 Sigil 里加工；文件名加 [原样存档]。
  v4.18 及以前留下的断点工作区里，脚注已经转成多看形式，原样存档需勾“全部重下”重新取。
不同预设的文件名不同，可以并存。勾选“保留 .resume 工作区”后，换个预设再下载一次只需重新打包，不必重下。

Sigil 友好：EPUB 内部用 Text/、Images/、Styles/ 目录；生成 Sigil 同款 SVG 封面页（取代只有一张图的“封面”章）；
剔除没有被正文或样式引用的图片。

完成后用 epubcheck 校验：需要本机装有 Java，并下载 EPUBCheck（https://github.com/w3c/epubcheck/releases），
解压到程序目录下（如 epubcheck-5.3.0\epubcheck.jar），或在高级设置里指定 epubcheck.jar 的位置；
装过 Sigil 的 EpubCheck 插件也能自动找到。结果写在日志里，有错误或警告时在 EPUB 旁边生成“书名.epubcheck.txt”。
引用远程图片之类的问题只算警告（不影响阅读器打开）。

成品元数据：出版社、ISBN、出版时间、简介、分类、译者都会写进 EPUB（Calibre、多看等能直接显示）；
目录里会标出“正文起点”（微信读书打开书时跳到的位置）。
书中各章样式不一致时，会全部保留为 style.css、style-2.css……，各章使用自己的那份。


五、常见问题
------------
- 总是失败、日志写“无阅读权限”：
  付费/会员书在没有权限时服务器只返回约 200 字试读片段。日志会说明是哪种情况——
  未登录（重新导出 Cookie）、账号无权限（需购买或会员卡覆盖）、本书已下架（未买过就无法再读）。
- 日志写“Reader 页面仍缺少 psvts”：多半是微信读书网页协议变化，需要更新下载器。
- 下载慢：分片间隔 0.3 秒、章节间隔 0.8 秒是防风控的默认值；不建议调得太小。
- 杀毒软件误报 exe：v4.18 起打包已关闭 UPX 压缩；仍误报时可改用“启动GUI.bat”源码运行。


六、文件位置
------------
用户目录 %APPDATA%\WeReadDownloader\：
  weread.qq.com_cookies.txt   登录 Cookie
  settings.json               界面设置
  download_queue.json         下载队列（重启后保留）
  download_history.json       下载历史
  saved_results\              榜单/豆瓣匹配结果
  booklist_shortcuts.json     自定义书单入口
  cache.sqlite3               微信读书搜索缓存（3 天过期，可直接删除）
  logs\                       运行日志（按天，保留 14 天；遇到问题时可以发给开发者）
输出目录：*.epub（非多看预设带 [Kindle] 等后缀）、*.epubcheck.txt（启用校验且有问题时），
以及未完成书的断点工作区 .resume-<bookId>\（成功后自动删除）。
程序目录：weread_dl\ 代码、tests\ 测试、启动与打包脚本，可放心分享（不含 Cookie）。


七、开发与打包
--------------
- 运行测试：python run_tests.py（不联网、不读取真实 Cookie）；
- 打包：双击 build_exe.bat —— 先跑测试，再按 WeReadDownloader.spec 打包（不使用 UPX），
  完成后自动清理 build\ 与 __pycache__\，产物在 dist\WeReadDownloader.exe；
- 程序目录是 git 仓库：git log 查看历史，改坏了可以 git checkout 回退。
