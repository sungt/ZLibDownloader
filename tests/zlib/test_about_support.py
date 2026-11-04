# -*- coding: utf-8 -*-
"""帮助与关于：作者邮箱、赞赏码随包、复制邮箱与写邮件。"""

from __future__ import annotations

import os
import unittest
from unittest import mock

from tests.zlib import test_gui_smoke as gui_fixture
from zlib_dl.gui import about_view

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class SupportAssetTest(unittest.TestCase):
    def test_donate_image_is_shipped(self):
        self.assertTrue(os.path.isfile(os.path.join(ROOT, about_view.DONATE_IMAGE)))
        with open(os.path.join(ROOT, "ZLibraryDownloader.spec"), encoding="utf-8") as handle:
            self.assertIn("('zlib_donate.png', '.')", handle.read(), "打包时带上赞赏码")
        self.assertEqual(about_view.donate_image_path(), os.path.join(ROOT, about_view.DONATE_IMAGE))
        self.assertEqual(about_view.AUTHOR_EMAIL, "86768283@qq.com")


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 Tk 图形环境")
class AboutSupportGuiTest(unittest.TestCase):
    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump

    def texts(self, widget):
        found = []
        for child in widget.winfo_children():
            try:
                found.append(str(child.cget("text")))
            except Exception:  # noqa: BLE001 - 不是带文字的控件
                pass
            found.extend(self.texts(child))
        return found

    def test_about_page_shows_email_qr_and_request(self):
        self.app.show_page("about")
        self._pump(0.2)
        texts = "\n".join(self.texts(self.app._pages["about"]))
        self.assertIn("作者邮箱：86768283@qq.com", texts)
        self.assertIn("支持作者", texts)
        self.assertIn("赞赏码", texts)
        self.assertIn("赠人玫瑰，手留余香", texts)
        label = self.app.about_donate_label
        self.assertGreaterEqual(int(label.image.width()), 160, "赞赏码足够大，手机能扫")

    def test_copy_and_mail(self):
        with mock.patch.object(self.app, "toast") as toast:
            self.app.copy_author_email()
        self.assertEqual(self.root.clipboard_get(), "86768283@qq.com")
        self.assertIn("86768283@qq.com", toast.call_args.args[0])
        with mock.patch("webbrowser.open", return_value=True) as browser:
            buttons = [w for w in self._all(self.app._pages["about"]) if self._text(w) == "写邮件"]
            buttons[0].invoke()
        self.assertTrue(browser.call_args.args[0].startswith("mailto:86768283@qq.com?subject=ZLibraryDownloader"))

    def test_missing_image_does_not_break_page(self):
        with mock.patch.object(about_view, "donate_image_path", return_value=""):
            self.assertIsNone(self.app._donate_photo(self.root))

    @staticmethod
    def _text(widget):
        try:
            return str(widget.cget("text"))
        except Exception:  # noqa: BLE001 - 不是带文字的控件
            return ""

    def _all(self, widget):
        for child in widget.winfo_children():
            yield child
            yield from self._all(child)


if __name__ == "__main__":
    unittest.main()
