# -*- coding: utf-8 -*-
"""书单找书：离线文本提取、AI 提示词 / 响应解析、GUI 串联与版本号一致性。"""
from __future__ import annotations

import io
import json
import os
import tempfile
import tkinter as tk
import unittest
import zipfile
from unittest import mock

from tests.zlib import test_gui_smoke as gui_fixture
from zlib_dl import booklist_ai, booklist_extract, vision
from zlib_dl.booklist_extract import BooklistError, DocumentChunk


SAMPLE_TEXT = """以下10本书籍，可大幅提升你的眼界与格局：

1. 《原则》
这本书的作者是华尔街投资大神瑞·达利欧，书中核心思想表达的是不断自我进化。

2. 《做出好决定》
你以为你在做理性决策，其实你没有。

3. 《系统之美》
有时候我们做决策，只见树木不见森林。

2023年6月20日 09:26
如：
《盛世的崩塌：盛唐与安史之乱时期的政治、战争与诗》

静静的顿河，日瓦格医生

三种视角：李碧妍《危机与重构》；《宫崎市定亚洲史论考》东洋的近世；
蒲立本（E. G. Pulleyblank）《The Background of the Rebellion of An Lu-shan》

油管上的［杨利辉：七小时搞懂安史之乱］
张明扬老师的《弃长安》

1. 柏拉图《理想国》
2. 伊恩·麦克尤恩《赎罪》
3. 石黑一雄《长日将尽》
- 《阅读是一座随身携带的避难所》，8.6
- 《赎罪》，8.6
"""


class BooklistExtractTest(unittest.TestCase):
    def test_clean_text_keeps_brackets_numbering_and_authors(self):
        cleaned = booklist_extract.clean_text("  1. 《原则》\r\n作者 / 瑞·达利欧\r\n\r\n\r\n2. 《系统之美》  ")
        self.assertIn("1. 《原则》", cleaned)
        self.assertIn("瑞·达利欧", cleaned)
        self.assertNotIn("\r", cleaned)
        self.assertLessEqual(cleaned.count("\n\n"), 1)

    def test_pasted_recommendation_is_chunked_without_losing_titles(self):
        document = booklist_extract.build_document(pasted_text=SAMPLE_TEXT, label="荐书文章")
        self.assertEqual(document.source_kind, "粘贴文本")
        self.assertEqual(document.label, "荐书文章")
        self.assertGreaterEqual(len(document.chunks), 1)
        self.assertFalse(document.truncated)
        self.assertIn("《原则》", document.text)
        self.assertIn("静静的顿河", document.text)
        self.assertIn("《弃长安》", document.text)
        # 全部原文都在某个分段里，不会静默丢书。
        for title in ("做出好决定", "系统之美", "盛世的崩塌", "危机与重构",
                      "理想国", "赎罪", "长日将尽", "阅读是一座随身携带的避难所"):
            self.assertTrue(any(title in chunk.text for chunk in document.chunks), title)

    def test_chunking_large_document_has_overlap_and_bounded_size(self):
        text = "\n\n".join("%d. 《测试书 %d》 / 作者%d" % (number, number, number)
                           for number in range(1, 900))
        chunks = booklist_extract.chunk_text(text, max_chars=1000, max_chunks=12)
        self.assertGreater(len(chunks), 3)
        self.assertLessEqual(len(chunks), 12)
        self.assertTrue(all(len(chunk.text) <= 1400 for chunk in chunks))
        self.assertTrue(any("测试书 1" in chunk.text for chunk in chunks))

    def test_txt_csv_html_json_and_ooxml_are_extracted_without_extra_packages(self):
        with tempfile.TemporaryDirectory() as folder:
            txt = os.path.join(folder, "list.txt")
            with open(txt, "w", encoding="utf-8-sig") as handle:
                handle.write("《原则》 / 瑞·达利欧\n《系统之美》")
            text, kind = booklist_extract.extract_file_text(txt)
            self.assertEqual(kind, "文本")
            self.assertIn("《原则》", text)

            csv_path = os.path.join(folder, "books.csv")
            with open(csv_path, "w", encoding="utf-8") as handle:
                handle.write("序号,书名,作者\n1,原则,达利欧\n2,系统之美,德内拉·梅多斯\n")
            text, kind = booklist_extract.extract_file_text(csv_path)
            self.assertEqual(kind, "CSV")
            self.assertIn("原则 达利欧", text)

            html_path = os.path.join(folder, "books.html")
            with open(html_path, "w", encoding="utf-8") as handle:
                handle.write("<html><style>hidden</style><body><li>《原则》</li>"
                             "<li>《系统之美》</li></body></html>")
            text, kind = booklist_extract.extract_file_text(html_path)
            self.assertEqual(kind, "HTML")
            self.assertIn("《原则》", text)
            self.assertNotIn("hidden", text)

            json_path = os.path.join(folder, "books.json")
            with open(json_path, "w", encoding="utf-8") as handle:
                json.dump({"books": [{"title": "原则", "author": "达利欧"}]}, handle,
                          ensure_ascii=False)
            text, kind = booklist_extract.extract_file_text(json_path)
            self.assertEqual(kind, "JSON")
            self.assertIn("title：原则", text)

            xlsx = os.path.join(folder, "books.xlsx")
            with zipfile.ZipFile(xlsx, "w") as archive:
                archive.writestr("xl/sharedStrings.xml",
                                 '<sst xmlns="http://schemas.openxmlformats.org/'
                                 'spreadsheetml/2006/main"><si><t>原则</t></si>'
                                 '<si><t>系统之美</t></si></sst>')
                archive.writestr("xl/worksheets/sheet1.xml",
                                 '<worksheet xmlns="http://schemas.openxmlformats.org/'
                                 'spreadsheetml/2006/main"><sheetData><row>'
                                 '<c t="s"><v>0</v></c><c t="s"><v>1</v></c>'
                                 '</row></sheetData></worksheet>')
            text, kind = booklist_extract.extract_file_text(xlsx)
            self.assertEqual(kind, "XLSX")
            self.assertIn("原则 系统之美", text)

            docx = os.path.join(folder, "books.docx")
            with zipfile.ZipFile(docx, "w") as archive:
                archive.writestr("word/document.xml",
                                 '<w:document xmlns:w="http://schemas.openxmlformats.org/'
                                 'wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>'
                                 '《原则》</w:t></w:r></w:p><w:p><w:r><w:t>瑞·达利欧'
                                 '</w:t></w:r></w:p></w:body></w:document>')
            text, kind = booklist_extract.extract_file_text(docx)
            self.assertEqual(kind, "DOCX")
            self.assertIn("《原则》", text)
            self.assertIn("瑞·达利欧", text)

    def test_empty_and_unsupported_input_raise_helpful_errors(self):
        with self.assertRaisesRegex(BooklistError, "没有读到可识别的文字"):
            booklist_extract.build_document(pasted_text="   ", label="空")
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "bad.bin")
            with open(path, "wb") as handle:
                handle.write(b"\x00\x01\x02")
            with self.assertRaisesRegex(BooklistError, "暂不支持此格式"):
                booklist_extract.extract_file_text(path)


def _fake_service(payloads=None, *, responder=None, status=200):
    """构造一个只走离线 HTTP 的 BooklistAIService，供召回 / 截断 / 失败路径回归。"""
    queue = list(payloads or [])

    class Session:
        trust_env = True
        proxies = {}

        def post(self, url, data=None, headers=None, timeout=None, allow_redirects=False):
            if status != 200:
                return type("R", (), {"status_code": status,
                                     "text": '{"error": {"message": "boom"}}'})()
            request = json.loads(data.decode("utf-8")) if data else {}
            if responder is not None:
                content = responder(request)
            elif len(queue) > 1:
                content = queue.pop(0)
            else:
                content = queue[0]
            finish = "stop"
            if isinstance(content, dict) and content.get("_finish"):
                finish, content = content["_finish"], None
            body = {"choices": [{
                "finish_reason": finish,
                "message": {"content": json.dumps(content, ensure_ascii=False)
                            if content is not None else ""},
            }]}
            return type("R", (), {"status_code": 200,
                                 "text": json.dumps(body, ensure_ascii=False)})()

        def close(self):
            pass

    settings = type("Settings", (), dict(
        vision_base_url="https://api.deepseek.com", vision_model="deepseek-flash",
        vision_api_key="", vision_timeout=30, vision_use_proxy=False,
        vision_json_mode=True, proxy="", vision_auto_match=False))()
    from zlib_dl.vision import BookVisionService
    vision_service = BookVisionService(settings_provider=lambda: settings,
                                       api_key_provider=lambda: "secret-key",
                                       session_factory=Session)
    return booklist_ai.BooklistAIService(vision_service)


class BooklistAITest(unittest.TestCase):
    def test_prompt_requires_evidence_and_rejects_non_books(self):
        prompt = booklist_ai.BOOKLIST_PROMPT
        for phrase in ("证据", "视频", "出版社", "正文句子", "不编造", "只输出一个 JSON 对象"):
            self.assertIn(phrase, prompt)
        chunk = DocumentChunk(SAMPLE_TEXT, "荐书文章")
        messages = booklist_ai.build_messages(chunk, part=2, total=4, extra_hint="忽略视频节目")
        self.assertEqual(len(messages), 2)
        self.assertIn("第 2 / 4 段", messages[1]["content"])
        self.assertIn("忽略视频节目", messages[1]["content"])
        self.assertIn("《原则》", messages[1]["content"])
        payload = booklist_ai.build_payload("test-model", messages, json_mode=True)
        self.assertEqual(payload["model"], "test-model")
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertEqual(payload["temperature"], 0.1)

    def test_parse_chunk_books_uses_multimodal_content_and_evidence(self):
        chunk = DocumentChunk("1. 《原则》\n作者 瑞·达利欧\n2. 《系统之美》", "示例", 1)
        payload = {"books": [
            {"title": "原则", "author": "瑞·达利欧", "confidence": "high",
             "evidence": "1. 《原则》", "source": "示例"},
            {"title": "系统之美", "author": "", "confidence": "high",
             "evidence": "2. 《系统之美》", "source": "示例"},
        ]}
        for content in (json.dumps(payload, ensure_ascii=False),
                        "```json\n%s\n```" % json.dumps(payload, ensure_ascii=False),
                        [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]):
            books = booklist_ai.parse_chunk_books(content, chunk=chunk)
            self.assertEqual([book.title for book in books], ["原则", "系统之美"])
            self.assertEqual(books[0].author, "瑞·达利欧")

    def test_hallucinated_book_without_evidence_is_rejected(self):
        chunk = DocumentChunk("这是一段没有书单的普通文章。", "示例", 1)
        payload = {"books": [{"title": "原则", "author": "", "confidence": "high",
                              "evidence": "示例里的原则", "source": "示例"}]}
        books = booklist_ai.parse_chunk_books(json.dumps(payload, ensure_ascii=False), chunk=chunk)
        self.assertEqual(books, [])

    def test_bare_titles_are_kept_but_bracketed_video_is_rejected(self):
        chunk = DocumentChunk("静静的顿河，日瓦格医生\n"
                              "油管上的［杨利辉：七小时搞懂安史之乱］\n"
                              "张明扬老师的《弃长安》", "荐书", 1)
        payload = {"books": [
            {"title": "静静的顿河", "evidence": "静静的顿河，日瓦格医生"},
            {"title": "日瓦格医生", "evidence": "静静的顿河，日瓦格医生"},
            {"title": "弃长安", "author": "张明扬", "evidence": "张明扬老师的《弃长安》"},
            {"title": "杨利辉：七小时搞懂安史之乱",
             "evidence": "油管上的［杨利辉：七小时搞懂安史之乱］"},
        ]}
        books = booklist_ai.parse_chunk_books(json.dumps(payload, ensure_ascii=False), chunk=chunk)
        self.assertEqual([book.title for book in books],
                         ["静静的顿河", "日瓦格医生", "弃长安"])

    def test_service_splits_document_deduplicates_and_uses_vision_credentials(self):
        class FakeSession:
            trust_env = True
            proxies = {}
            def post(self, *args, **kwargs):
                return type("Response", (), {"status_code": 200, "text": json.dumps(
                    {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(
                        {"books": [{"title": "原则", "author": "瑞·达利欧",
                                    "evidence": "《原则》"}], "rejected": []}, ensure_ascii=False)}}]},
                    ensure_ascii=False)})()
            def close(self):
                pass
        settings = type("Settings", (), dict(
            vision_base_url="https://api.deepseek.com", vision_model="deepseek-flash",
            vision_api_key="", vision_timeout=30, vision_use_proxy=False,
            vision_json_mode=True, proxy="", vision_auto_match=False))()
        from zlib_dl.vision import BookVisionService
        vision_service = BookVisionService(
            settings_provider=lambda: settings, api_key_provider=lambda: "secret-key",
            session_factory=FakeSession)
        service = booklist_ai.BooklistAIService(vision_service)
        self.assertTrue(service.has_api_key())
        document = booklist_extract.build_document(pasted_text=SAMPLE_TEXT, label="荐书")
        document.chunks = [DocumentChunk(SAMPLE_TEXT, "荐书", 1),
                           DocumentChunk(SAMPLE_TEXT, "荐书", 2)]
        progress = []
        books = service.recognize_document(document, extra_hint="保留裸书名",
                                          progress=lambda *args: progress.append(args))
        titles = [book.title for book in books]
        # AI 只返回了《原则》；本地候选必须把其他书名补回来，不能只得到 1 本。
        self.assertIn("原则", titles)
        self.assertIn("系统之美", titles)
        self.assertIn("做出好决定", titles)
        self.assertEqual(titles.count("原则"), 1)
        self.assertEqual(books[0].source, "荐书")
        self.assertEqual(len(progress), 2)
        self.assertGreaterEqual(service.last_stats["supplemented"], 1)

    def test_large_booklist_keeps_local_candidates_when_ai_is_stingy(self):
        """真实痛点：139 本的书单，模型只返回 2 本时仍要得到全部候选。"""
        lines = []
        for number in range(1, 41):
            lines.append("%d. [美] 作者%d《测试书名%02d：副标题》，某出版社，2010."
                         % (number, number, number))
        text = "\n".join(lines)
        document = booklist_extract.build_document(pasted_text=text, label="长书单")
        self.assertEqual(len(document.candidates), 40)
        payload = {"books": [
            {"title": "测试书名01：副标题", "author": "作者1", "evidence": "《测试书名01：副标题》"},
            {"title": "测试书名02：副标题", "author": "作者2", "evidence": "《测试书名02：副标题》"},
        ]}
        service = _fake_service([payload])
        books = service.recognize_document(document)
        titles = {book.title for book in books}
        self.assertEqual(len(titles), 40)
        self.assertIn("测试书名40：副标题", titles)
        self.assertGreaterEqual(service.last_stats["supplemented"], 38)

    def test_rejected_candidates_are_removed_and_truncation_splits(self):
        text = "\n".join("%d. 《书名%03d：附带说明的一行书名》" % (n, n) for n in range(1, 81))
        document = booklist_extract.build_document(pasted_text=text, label="书单")
        self.assertGreater(len(document.chunks[0].text), booklist_ai.MIN_SPLIT_CHARS)
        # 第一次返回 finish_reason=length（截断），之后正常返回，且拒绝第 1 本。
        calls = {"count": 0}

        def responder(payload):
            calls["count"] += 1
            if calls["count"] == 1:
                return {"_finish": "length"}
            return {"books": [], "rejected": ["书名001：附带说明的一行书名"]}

        service = _fake_service(responder=responder)
        books = service.recognize_document(document)
        titles = {book.title for book in books}
        self.assertNotIn("书名001：附带说明的一行书名", titles)
        self.assertIn("书名080：附带说明的一行书名", titles)
        self.assertGreaterEqual(calls["count"], 3)

    def test_ai_failure_still_returns_local_candidates(self):
        text = "\n".join("%d. 《书名%02d》" % (n, n) for n in range(1, 6))
        document = booklist_extract.build_document(pasted_text=text, label="书单")
        service = _fake_service(responder=lambda payload: None, status=500)
        books = service.recognize_document(document)
        self.assertEqual(len(books), 5)
        self.assertEqual(service.last_stats["failed_chunks"], len(document.chunks))

    def test_service_requires_api_key(self):
        settings = type("Settings", (), dict(
            vision_base_url="", vision_model="", vision_api_key="",
            vision_timeout=30, vision_use_proxy=False, vision_json_mode=False, proxy=""))()
        from zlib_dl.vision import BookVisionService
        service = booklist_ai.BooklistAIService(BookVisionService(
            settings_provider=lambda: settings, api_key_provider=lambda: ""))
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(vision.VisionConfigError, "API Key"):
                service.recognize_document(booklist_extract.build_document(
                    pasted_text=SAMPLE_TEXT, label="荐书"))


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 Tk")
class BooklistGuiTest(gui_fixture.GuiSmokeTest):
    def test_side_by_side_panes_and_status_counts(self):
        """① 原始书单与 ② 提取清单左右并列，并显示本地预抽 / AI 补全统计。"""
        app = self.app
        app.root.deiconify()
        app.show_page("booklist")
        self.root.geometry("1280x820")
        self._pump(0.3)
        panes = app.booklist_side_panes
        self.assertEqual(str(panes.cget("orient")), "horizontal")
        self.assertEqual(len(panes.panes()), 2)
        left = app.booklist_text
        right = app.booklist_book_table.tree
        self.assertTrue(left.winfo_ismapped() and right.winfo_ismapped())
        # 左侧原始文本、右侧书名表格：左右并排，而不是上下堆叠。
        self.assertLess(left.winfo_rootx(), right.winfo_rootx())
        self.assertLess(abs(left.winfo_rooty() - right.winfo_rooty()), 120)
        app.booklist_text.insert("1.0", SAMPLE_TEXT[:400])
        app._booklist_show_books([vision.DetectedBook(title="原则", confidence="high")])
        self.assertEqual(app.booklist_count_var.get(), "1 本")
        # 提示文字已取消，不再占用右侧空间。
        texts = []
        for child in right.master.master.winfo_children():
            try:
                texts.append(str(child.cget("text")))
            except tk.TclError:
                pass
        self.assertFalse(any("每行一本" in text for text in texts))
        app.root.withdraw()

    def test_book_table_has_numbers_and_supports_edit_delete_add(self):
        """② 书名清单是带序号的表格：可编辑、删除、添加。"""
        from unittest import mock
        app = self.app
        app.show_page("booklist")
        app._booklist_set_lines(["原则 / 瑞·达利欧", "系统之美 / 德内拉·梅多斯"])
        table = app.booklist_book_table
        rows = table.tree.get_children()
        self.assertEqual(len(rows), 2)
        self.assertEqual([str(table.tree.item(row, "values")[0]) for row in rows], ["1", "2"])
        self.assertEqual(table.tree.item(rows[0], "values")[1], "原则")
        self.assertEqual(table.tree.item(rows[0], "values")[2], "瑞·达利欧")
        # 编辑第一行。
        with mock.patch("zlib_dl.gui.widgets.ask_string",
                        return_value="原则（修订版） / 瑞·达利欧"):
            app._booklist_edit_row(rows[0], table.row_info(rows[0]))
        self.assertIn("原则（修订版）", app._booklist_books_text())
        self.assertEqual(app.booklist_count_var.get(), "2 本")
        # 删除第二行（先确认）。
        with mock.patch("tkinter.messagebox.askyesno", return_value=True):
            table.tree.selection_set(table.tree.get_children()[1])
            table._delete()
        self.assertNotIn("系统之美", app._booklist_books_text())
        self.assertEqual(len(table.tree.get_children()), 1)
        # 添加一行。
        with mock.patch("zlib_dl.gui.widgets.ask_string", return_value="穷查理宝典 / 彼得·考夫曼"), \
                mock.patch.object(app, "booklist_start_match"):
            app._booklist_add_row()
        self.assertIn("穷查理宝典", app._booklist_books_text())
        self.assertEqual(len(table.tree.get_children()), 2)

    def test_booklist_page_and_ai_extraction_feed_match_table(self):
        from zlib_dl.models import Book, SearchPage
        app = self.app
        app.show_page("booklist")
        self._pump(0.1)
        self.assertTrue(app.booklist_table.frame.winfo_exists())
        self.assertIn("booklist", app._pages)
        app.booklist_text.insert("1.0", SAMPLE_TEXT)
        app.booklist_hint_var.set("忽略视频节目")
        fake_ai = mock.Mock()
        fake_ai.has_api_key.return_value = True
        fake_ai.last_stats = {"candidates": 12, "ai_books": 2, "supplemented": 3, "rejected": 0}
        fake_ai.recognize_document.side_effect = lambda document, **kwargs: [
            vision.DetectedBook(title="原则", author="瑞·达利欧", confidence="high", source=document.label),
            vision.DetectedBook(title="系统之美", author="", confidence="high", source=document.label),
        ]
        app._booklist_service = lambda: fake_ai
        app.ctx.settings.vision_auto_match = False
        app.booklist_recognize()
        self.assertTrue(self._wait_until(lambda: not app._booklist_state["running"], timeout=5))
        self._pump(0.1)
        self.assertIn("《原则》", app.booklist_text.get("1.0", "end"))
        extracted = app._booklist_books_text()
        self.assertIn("原则 / 瑞·达利欧", extracted)
        self.assertIn("系统之美", extracted)
        self.assertEqual(app.booklist_count_var.get(), "2 本")
        self.assertIn("本地预抽 12 条", app.booklist_status_var.get())
        fake_ai.recognize_document.assert_called_once()
        with mock.patch.object(app.ctx.search, "search", return_value=SearchPage(books=[
                Book(id="7", hash="h", title="原则", author="瑞·达利欧", extension="epub")])) as search:
            app.booklist_start_match()
            self.assertTrue(self._wait_until(lambda: not app._booklist_state["running"], timeout=5))
            self._pump(0.1)
            search.assert_called()
        rows = [app.booklist_table.tree.item(iid, "values")
                for iid in app.booklist_table.tree.get_children()]
        self.assertEqual(len(rows), 2)
        self.assertIn("原则", "\n".join("\t".join(map(str, row)) for row in rows))

    def test_local_only_extraction_works_without_api_key(self):
        app = self.app
        app.show_page("booklist")
        app.booklist_text.delete("1.0", "end")
        app.booklist_text.insert("1.0", "1. [美] 甲某《第一本书》\n2. [英] 乙某《第二本书》\n3. 丙某《第三本书》")
        fake_ai = mock.Mock()
        fake_ai.has_api_key.return_value = False
        app._booklist_service = lambda: fake_ai
        app.booklist_recognize()
        self._pump(0.1)
        extracted = app._booklist_books_text()
        for title in ("第一本书", "第二本书", "第三本书"):
            self.assertIn(title, extracted)
        self.assertIn("本地预抽", app.booklist_status_var.get())
        fake_ai.recognize_document.assert_not_called()

    def test_paste_text_and_clear_and_copy_list(self):
        app = self.app
        app.show_page("booklist")
        app.root.clipboard_clear()
        app.root.clipboard_append("《原则》\n《系统之美》")
        with mock.patch.object(app.root, "clipboard_get", return_value="《原则》\n《系统之美》"):
            app.booklist_paste_text()
        self.assertIn("《原则》", app.booklist_text.get("1.0", "end"))
        app._booklist_show_books([vision.DetectedBook(title="原则", confidence="high")])
        with mock.patch.object(app.root, "clipboard_append") as copy:
            app.booklist_copy_list()
            self.assertIn("原则", copy.call_args.args[0])
        app.booklist_clear()
        self.assertEqual(app._booklist_books_text().strip(), "")
        self.assertEqual(app.booklist_count_var.get(), "0 本")
        self.assertEqual(app.booklist_table.tree.get_children(), ())
    def test_start_match_queues_every_title_of_a_long_reading_log(self):
        """回归：1104 本的阅读记录曾只入队 200 本（parse_title_list 静默截断）。"""
        app = self.app
        app.show_page("booklist")
        titles = ["测试书%03d" % index for index in range(260)]
        app._booklist_set_lines(titles)
        calls = []

        def fake_match(items, *args, **kwargs):
            calls.append([item["title"] for item in items])
            progress = kwargs.get("progress")
            results = []
            for index, item in enumerate(items):
                result = dict(item, status="missing", book=None, versions=[], note="没有找到")
                if progress is not None:
                    progress(index, result)
                results.append(result)
            return results

        with mock.patch("zlib_dl.title_match.match_titles", side_effect=fake_match):
            app.booklist_start_match()
            self.assertTrue(self._wait_until(lambda: not app._booklist_state["running"], timeout=10))
            self._pump(0.2)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(calls[0]), 260, "清单里的每一本都要进匹配队列")
        self.assertEqual(len(app.booklist_table.tree.get_children()), 260)
        self.assertIn("完成 260 / 260", app.booklist_status_var.get())

    def test_start_match_only_queues_titles_without_results(self):
        """上千本跑很久：中途停下再点「开始匹配」只补没查过的，不从头重来。"""
        app = self.app
        app.show_page("booklist")
        app._booklist_set_lines(["甲书", "乙书"])
        calls = []

        def fake_match(items, *args, **kwargs):
            calls.append([item["title"] for item in items])
            progress = kwargs.get("progress")
            results = []
            for index, item in enumerate(items):
                result = dict(item, status="missing", book=None, versions=[], note="没有找到")
                if progress is not None:
                    progress(index, result)
                results.append(result)
            return results

        with mock.patch("zlib_dl.title_match.match_titles", side_effect=fake_match):
            app.booklist_start_match()
            self.assertTrue(self._wait_until(lambda: not app._booklist_state["running"], timeout=10))
            self._pump(0.2)
            app._booklist_set_lines(["甲书", "乙书", "丙书"])
            app.booklist_start_match()
            self.assertTrue(self._wait_until(lambda: not app._booklist_state["running"], timeout=10))
            self._pump(0.2)
        self.assertEqual(calls, [["甲书", "乙书"], ["丙书"]], "已有结果的书名不应重查")
        self.assertIn("2 本是之前查过的", app.booklist_status_var.get())
        self.assertEqual(len(app.booklist_table.tree.get_children()), 3)
    def test_waiting_rows_show_book_title_in_its_own_column(self):
        """未查到的一行也要显示书名：列序是「选择 / 书单书名 / 结果」，不要错位。"""
        app = self.app
        app.show_page("booklist")
        app._booklist_set_lines(["甲书", "乙书"])
        with mock.patch("zlib_dl.title_match.match_titles", return_value=[]):
            app.booklist_start_match()
            self.assertTrue(self._wait_until(lambda: not app._booklist_state["running"], timeout=10))
            self._pump(0.2)
        table = app.booklist_table
        row = table.tree.get_children()[0]
        self.assertEqual(table.tree.set(row, "wanted"), "甲书")
        self.assertEqual(table.tree.set(row, "result"), "等待")
    def test_start_match_drops_rows_for_titles_removed_from_list(self):
        app = self.app
        app.show_page("booklist")
        app._booklist_set_lines(["甲书", "乙书"])

        def fake_match(items, *args, **kwargs):
            progress = kwargs.get("progress")
            results = []
            for index, item in enumerate(items):
                result = dict(item, status="missing", book=None, versions=[], note="没有找到")
                if progress is not None:
                    progress(index, result)
                results.append(result)
            return results

        with mock.patch("zlib_dl.title_match.match_titles", side_effect=fake_match):
            app.booklist_start_match()
            self.assertTrue(self._wait_until(lambda: not app._booklist_state["running"], timeout=10))
            self._pump(0.2)
            app._booklist_set_lines(["甲书"])
            app.booklist_start_match()
            self._pump(0.2)
        table = app.booklist_table.tree
        self.assertEqual([table.set(iid, "wanted") for iid in table.get_children()], ["甲书"])
        self.assertIn("都已有匹配结果", app.booklist_status_var.get())
    def test_same_title_different_authors_are_separate_rows(self):
        """同名不同书（作者不同）不能互相覆盖成一行。"""
        app = self.app
        app.show_page("booklist")
        app._booklist_set_lines(["流浪地球 / 刘慈欣", "流浪地球 / 郝景芳"])
        with mock.patch("zlib_dl.title_match.match_titles", return_value=[]):
            app.booklist_start_match()
            self.assertTrue(self._wait_until(lambda: not app._booklist_state["running"], timeout=10))
            self._pump(0.2)
        table = app.booklist_table.tree
        self.assertEqual([table.set(iid, "wanted") for iid in table.get_children()],
                         ["流浪地球 / 刘慈欣", "流浪地球 / 郝景芳"])
    def test_match_table_has_numbers_and_refills_after_layout_change(self):
        """匹配结果带序号；区块变高而没收到 Configure 时也能重新对齐行数（不留大片空白）。"""
        app = self.app
        self.root.deiconify()
        self.root.geometry("1300x860")
        self._pump(0.4)
        app.show_page("booklist")
        self._pump(0.4)
        app._booklist_set_lines(["甲书", "乙书"])

        def fake_match(items, *args, **kwargs):
            progress = kwargs.get("progress")
            for index, item in enumerate(items):
                if progress is not None:
                    progress(index, dict(item, status="found", book=None, versions=[], note=""))
            return []

        with mock.patch("zlib_dl.title_match.match_titles", side_effect=fake_match):
            app.booklist_start_match()
            self.assertTrue(self._wait_until(lambda: not app._booklist_state["running"], timeout=10))
            self._pump(0.3)
        table = app.booklist_table
        self.assertEqual(table.columns[1][0], "index", "匹配结果第二列应是序号")
        rows = table.tree.get_children()
        self.assertEqual([table.tree.set(iid, "index") for iid in rows], ["1", "2"])
        self.assertEqual([table.tree.set(iid, "result") for iid in rows], ["一致", "一致"])
        table.tree.configure(height=2)
        app._on_show_booklist()
        self._pump(0.5)
        self.assertGreater(int(table.tree.cget("height")), 2)
    def test_recognition_is_saved_to_history_and_loads_back(self):
        """识别完成自动存历史；清空后可一键载回，不必重新调 AI。"""
        app = self.app
        app.show_page("booklist")
        app.booklist_text.delete("1.0", "end")
        app.booklist_text.insert("1.0", SAMPLE_TEXT)
        app.ctx.settings.vision_auto_match = False
        fake_ai = mock.Mock()
        fake_ai.has_api_key.return_value = True
        fake_ai.last_stats = {}
        fake_ai.recognize_document.side_effect = lambda document, **kwargs: [
            vision.DetectedBook(title="原则", author="瑞·达利欧", confidence="high",
                                source=document.label)]
        app._booklist_service = lambda: fake_ai
        app.booklist_recognize()
        self.assertTrue(self._wait_until(lambda: not app._booklist_state["running"], timeout=5))
        records = app.ctx.db.recognition_history("booklist")
        self.assertEqual(len(records), 1, "识别完成要自动存一条历史")
        self.assertEqual(records[0]["count"], 1)
        # 匹配完成后再补写同一条历史，把匹配结果表也存进去。
        from zlib_dl.models import Book, SearchPage
        with mock.patch.object(app.ctx.search, "search", return_value=SearchPage(books=[
                Book(id="7", hash="h", title="原则", author="瑞·达利欧", extension="epub")])):
            app.booklist_start_match()
            self.assertTrue(self._wait_until(lambda: not app._booklist_state["running"], timeout=5))
            self._pump(0.2)
        self.assertEqual(len(app.ctx.db.recognition_history("booklist")), 1, "补写不应新增记录")
        record = app.ctx.db.load_recognition(records[0]["id"])
        self.assertIn("原则", record["payload"].get("text", ""), "原文要一起存")
        self.assertEqual(len(record["payload"].get("rows") or ()), 1, "匹配结果要一起存")
        app.booklist_clear()
        self.assertEqual(app._booklist_books_text().strip(), "")
        app._booklist_load_history(record)
        self.assertIn("原则", app._booklist_books_text())
        self.assertIn("已加载识别历史", app.booklist_status_var.get())
        self.assertIn("原则", app.booklist_text.get("1.0", "end"), "左侧原文要恢复")
        iid = app.booklist_table.tree.get_children()[0]
        self.assertEqual(app.booklist_table.tree.set(iid, "result"), "一致")
        self.assertEqual(app.booklist_table.tree.set(iid, "title"), "原则")
        self.assertIn(iid, app.booklist_table.tree.selection(), "勾选状态要恢复")
        self.assertTrue(app._booklist_state["mapping"].get(iid), "书目要能重新入队")
        dialog = app.booklist_open_history()
        self.assertTrue(dialog.winfo_exists())
        dialog.destroy()
    def test_history_dialog_remembers_its_own_geometry(self):
        """识别历史窗口记住尺寸与位置；书单与图片分开记，互不影响。"""
        app = self.app
        self.root.deiconify()
        self.root.geometry("1200x820")
        self._pump(0.4)
        dialog = app.booklist_open_history()
        self._pump(0.5)
        dialog.geometry("700x480+80+70")
        self._pump(0.4)
        dialog.destroy()
        self._pump(0.3)
        self.assertIn("700x480", app.ctx.settings.recognition_history_booklist_geometry)
        self.assertEqual(app.ctx.settings.recognition_history_image_geometry, "",
                         "两种历史窗口各记一份")
        again = app.booklist_open_history()
        self._pump(0.4)
        self.assertIn("700x480", again.geometry())
        again.destroy()


if __name__ == "__main__":
    unittest.main()
