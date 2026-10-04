import sys, os, json, tempfile, importlib, zipfile, re
import xml.etree.ElementTree as ET
mod = sys.argv[1]
sys.path.insert(0, os.path.dirname(mod))
W = importlib.import_module(os.path.splitext(os.path.basename(mod))[0])
C = W.Chapter
results = []
def check(name, cond, detail=""):
    results.append((name, bool(cond), detail)); 

# ---------- 1. 章节完整性 ----------
ok,_,_,r = W.chapter_body_quality(C("1","图版",words=120), '<h2>图版</h2><p><img src="../images/a.jpg"/></p><p>图1</p>')
check("图版页（目录120字，正文一张图）应通过", ok, r)
ok,_,_,r = W.chapter_body_quality(C("1b","第三章",words=6000), '<h1>第三章</h1><p><img src="../images/b.jpg"/></p>')
check("长章残缺成“标题+一张图”仍应拒绝", not ok, r)
ok,_,_,r = W.chapter_body_quality(C("2","第一章 起源",words=3000), "<h1>第一章 起源</h1>"+"<p>\n     \n</p>"*400)
check("只有标题+空白的残缺章（目录3000字）应拒绝", not ok, r)
ok,_,_,r = W.chapter_body_quality(C("3","序",words=200), "<style>p{margin:0;padding:0;font-size:1em;line-height:1.8;text-indent:2em}</style><h1>序</h1>")
check("<style> 代码不应计入正文", not ok, r)
check("英文字母不再被删", W._normalize_visible_text("<p>Sub Rosa est 2023</p>") == "SubRosaest2023", W._normalize_visible_text("<p>Sub Rosa est 2023</p>"))
ok,_,_,r = W.chapter_body_quality(C("4","第二章",words=1500), "<h1>第二章</h1>" + "<p>%s</p>" % ("正文内容" * 300))
check("正常章节应通过", ok, r)

# ---------- 2. 豆瓣搜索词 ----------
captured = []
orig_search = W._weread_search_candidates
W._weread_search_candidates = lambda client, q, limit=8: (captured.append(q) or [])
W._match_one_douban_book(None, {"title": "士变：近代中国的思想转折", "author": "罗志田"}, {"mode": "balanced"})
check("主副标题能拆出核心书名“士变”", "士变 罗志田" in captured and "士变" in captured, captured)
captured.clear()
W._match_one_douban_book(None, {"title": "中国人的特性", "author": "[美] 明恩溥 / 刘文飞 译"}, {"mode": "balanced"})
check("译著搜索词为“书名 作者本名”", captured[0] == "中国人的特性 明恩溥", captured)
W._weread_search_candidates = orig_search
s1,_ = W._score_douban_weread_match({"title":"秋园","author":"杨本芬"},{"title":"秋园杂佩","author":"陈从周"})
s2,_ = W._score_douban_weread_match({"title":"秋园","author":"杨本芬"},{"title":"秋园","author":"杨本芬"})
check("v4.16 回归：秋园≠秋园杂佩，秋园=秋园", s1 < 58 and s2 >= 82, (s1, s2))
r = W._evaluate_catalog_readability({"chapterInfos":[{"chapterUid":1,"title":" 封 面 ","wordCount":0}]})
check("带空格的“封 面”识别为封面（只有封面=空书）", r["state"] == "empty", r)

# ---------- 3. 脚注 ----------
def ref(h1,h2,n): return '<a href="#%s" id="%s"><span class="text-sup">[%d]</span></a>' % (h1,h2,n)
def de(h2,h1,n,t): return '<p class="content"><a href="#%s" id="%s"><span class="">[%d]</span></a> %s</p>' % (h2,h1,n,t)
H = lambda k: ("%032x" % k)
x = ("<p>甲%s乙</p>" % ref(H(1),H(2),1) + '<p class="content"><span class="bold">【注释】</span></p>' + de(H(2),H(1),1,"注一")
     + "<p>丙%s丁</p>" % ref(H(3),H(4),1) + '<p class="content"><span class="bold">【注释】</span></p>' + de(H(4),H(3),1,"注二"))
out = W.convert_numeric_footnotes(x)
ids = re.findall(r'id="([^"]+)"', out)
check("两段各自 [1] 合并后 id 唯一", len(ids) == len(set(ids)), ids)
def xml_ok(frag):
    try: ET.fromstring('<body xmlns:epub="http://www.idpf.org/2007/ops">%s</body>' % frag); return True
    except Exception as e: return False
check("有【注释】标题时 XML 合法", xml_ok(out))
check("显示注号保持 [1]", out.count(">[1]</a></sup>") == 2)
x2 = "<p>甲%s乙</p>" % ref(H(5),H(6),3) + de(H(6),H(5),3,"无标题的注")
out2 = W.convert_numeric_footnotes(x2)
check("无【注释】标题时 XML 合法（旧版会多出 </ol>）", xml_ok(out2), out2)
x3 = "<ul><li>无关列表</li></ul><p>甲%s</p>" % ref(H(7),H(8),2) + de(H(8),H(7),2,"注") + "<ul><li>文末另一个无关列表</li></ul>"
out3 = W.convert_numeric_footnotes(x3)
check("<ol> 只包住注释条目，不吞后面的无关列表", xml_ok(out3) and out3.index("</ol>") < out3.index("文末另一个"), out3)
body, block = W.replace_reader_builtin_images('<p>A<img alt="图标注" class="qqreader-footnote" src="../Images/note.png"/></p>')
mixed = W.convert_numeric_footnotes(body + "\n" + block + "<p>B%s</p>" % ref(H(9),H(10),1) + de(H(10),H(9),1,"数字注"))
mids = re.findall(r'id="([^"]+)"', mixed)
check("图标注与数字注混排 id 不冲突", len(mids) == len(set(mids)) and xml_ok(mixed), mids)

# ---------- 4. 整书流程（伪造网络层）----------
calls = {"e_2": 0, "reader": 0, "renew": 0}
CSS = "p{text-indent:2em}"
class FakeClient:
    psvts_missing_once = set()
    def __init__(self, *a, **k): pass
    def renew(self, *a, **k): calls["renew"] += 1; return True
    def persist_cookies(self): pass
    def get_text(self, url, referer=""):
        calls["reader"] += 1
        reader = {"bookInfo": {"bookId": "123", "title": "测试书", "author": "某人", "cover": ""}}
        if url not in FakeClient.psvts_missing_once and FAKE["missing_mode"]:
            FakeClient.psvts_missing_once.add(url)
            if FAKE["missing_mode"] == "always":
                pass
        if not (FAKE["missing_mode"] == "always" or (FAKE["missing_mode"] == "once" and calls["reader"] == 1)):
            reader["psvts"] = "PS"
        return "<script>window.__INITIAL_STATE__=%s;(function(){})</script>" % json.dumps({"reader": reader})
    def request(self, url, method="GET", data=None, referer="", **k):
        ep = url.rsplit("/", 1)[-1]
        if ep == "e_2":
            calls["e_2"] += 1
            return (FAKE["css_from"] <= calls["e_2"] and b"CSS") or b"{}"
        return ep.encode()
FAKE = {"missing_mode": None, "css_from": 1}
def fake_decode(*shards):
    if shards == ("CSS",): return CSS
    return '<html><body><h1>标题</h1><p>%s</p></body></html>' % ("正文" * 200)
W.WeReadClient = FakeClient
W.decode_content_shards = fake_decode
chs = [C(str(i), "第%d章" % i, words=400) for i in range(1, 7)]
W.fetch_catalog = lambda client, bid, ref: ({"bookId": bid, "title": "测试书", "author": "某人"}, list(chs))
W.download_chapter_assets = lambda *a, **k: 0
W.select_cover_data = lambda *a, **k: (None, "", "")
def run(**fake):
    FAKE.update({"missing_mode": None, "css_from": 1}); FAKE.update(fake)
    for k in calls: calls[k] = 0
    FakeClient.psvts_missing_once = set()
    out = tempfile.mkdtemp()
    import io, contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        try:
            code = W.main(["123", "--out-root", out, "--sleep", "0", "--chapter-sleep", "0", "--no-renew", "--cookie-file", os.devnull])
        except Exception as e:
            code = e
    return code, out, buf.getvalue()
code, out, log = run()
epub = [f for f in os.listdir(out) if f.endswith(".epub")]
check("6 章书成功打包", code == 0 and epub, (code, log[-300:]))
check("e_2 只请求 1 次（旧版 6 次）", calls["e_2"] == 1, dict(calls))
if epub:
    css_in = zipfile.ZipFile(os.path.join(out, epub[0])).read("OEBPS/styles/style.css").decode()
    check("书籍 CSS 已写入 EPUB", css_in.startswith(CSS))
    check("EPUB 自检无问题", "EPUB 结构校验通过" in log, log[-400:])
code, out, log = run(css_from=3)
check("前两章无 CSS、第 3 章有：仍能取到 CSS 且最多试 3 次", calls["e_2"] == 3 and code == 0, calls)
code, out, log = run(css_from=99)
check("全书无 CSS：只试 3 章后停止", calls["e_2"] == 3 and code == 0, calls)
code, out, log = run(missing_mode="once")
check("首次缺 psvts：续期后重开成功", code == 0 and calls["renew"] >= 1 and "缺少 psvts" in log, (code, calls))
code, out, log = run(missing_mode="always")
check("始终缺 psvts：给出明确提示", isinstance(code, W.AuthError) and "协议可能已变化" in str(code), str(code)[:200])

w = max(len(n) for n,_,_ in results)
fails = 0
for n, ok, d in results:
    print(("✓" if ok else "✗"), n, "" if ok else "  →  %s" % (d,))
    fails += (not ok)
print("\n%d/%d 通过" % (len(results)-fails, len(results)))
