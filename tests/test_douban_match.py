# -*- coding: utf-8 -*-
"""豆瓣 → 微信读书匹配：搜索词构造、打分、可读性判定。"""
import unittest

import weread_dl.sources.douban as DB
from weread_dl.sources.search import _evaluate_catalog_readability


class QueryTest(unittest.TestCase):
    def setUp(self):
        self.queries = []
        self._orig = DB._weread_search_candidates
        DB._weread_search_candidates = lambda client, q, limit=8: (self.queries.append(q) or [])

    def tearDown(self):
        DB._weread_search_candidates = self._orig

    def test_subtitle_split(self):
        DB._match_one_douban_book(None, {"title": "士变：近代中国的思想转折", "author": "罗志田"}, {"mode": "balanced"})
        self.assertEqual(self.queries[0], "士变：近代中国的思想转折 罗志田")
        self.assertIn("士变 罗志田", self.queries)
        self.assertIn("士变", self.queries)

    def test_translated_author_cleaned(self):
        DB._match_one_douban_book(None, {"title": "中国人的特性", "author": "[美] 明恩溥 / 刘文飞 译"}, {"mode": "balanced"})
        self.assertEqual(self.queries[0], "中国人的特性 明恩溥")

    def test_title_only_mode_has_no_author_query(self):
        DB._match_one_douban_book(None, {"title": "秋园", "author": "杨本芬"}, {"mode": "title_only"})
        self.assertEqual(self.queries, ["秋园"])

    def test_not_found_result_shape(self):
        r = DB._match_one_douban_book(None, {"title": "不存在的书", "author": "某"}, {"mode": "balanced"})
        self.assertEqual(r["match_status"], "not_found")


class ScoreTest(unittest.TestCase):
    def score(self, d, w, mode="balanced"):
        return DB._score_douban_weread_match(d, w, {"mode": mode})[0]

    def test_short_title_containment(self):
        bad = self.score({"title": "秋园", "author": "杨本芬"}, {"title": "秋园杂佩", "author": "陈从周"})
        good = self.score({"title": "秋园", "author": "杨本芬"}, {"title": "秋园", "author": "杨本芬"})
        self.assertLess(bad, DB.DOUBAN_MATCH_PROFILES["balanced"]["review_threshold"])
        self.assertGreaterEqual(good, DB.DOUBAN_MATCH_PROFILES["balanced"]["auto_threshold"])

    def test_author_conflict_blocks_auto(self):
        s = self.score({"title": "围城", "author": "钱锺书"}, {"title": "围城", "author": "张三"})
        self.assertLess(s, DB.DOUBAN_MATCH_PROFILES["balanced"]["auto_threshold"])

    def test_isbn_bonus(self):
        a = self.score({"title": "书A", "author": "甲", "isbn": "9787100000001"}, {"title": "书A（修订版）", "author": "甲"})
        b = self.score({"title": "书A", "author": "甲", "isbn": "9787100000001"},
                       {"title": "书A（修订版）", "author": "甲", "isbn": "9787100000001"})
        self.assertGreater(b, a)


class ReadabilityTest(unittest.TestCase):
    def test_cover_only_is_empty(self):
        r = _evaluate_catalog_readability({"chapterInfos": [{"chapterUid": 1, "title": " 封 面 ", "wordCount": 0}]})
        self.assertEqual(r["state"], "empty")

    def test_words_mean_readable(self):
        r = _evaluate_catalog_readability({"chapterInfos": [{"chapterUid": 1, "title": "一", "wordCount": 500}]})
        self.assertEqual(r["state"], "readable")



class CategoryDiffTest(unittest.TestCase):
    def test_diff(self):
        from weread_dl.sources.category import category_diff
        prev = [{"book_id": "1", "title": "A"}, {"book_id": "2", "title": "B"}, {"book_id": "", "title": "无ID"}]
        new = [{"book_id": "2", "title": "B"}, {"book_id": "3", "title": "C"}, {"book_id": "", "title": "无ID"}]
        d = category_diff(prev, new)
        self.assertEqual(d["added"], ["3"])
        self.assertEqual(d["removed"], [{"book_id": "1", "title": "A", "rank": 1}])
        self.assertEqual(d["up"], {"2": 1})
        self.assertEqual(d["prev_count"], 3)
        self.assertEqual(category_diff([], new)["added"], ["2", "3", "title:无ID"])


if __name__ == "__main__":
    unittest.main()


class VolumeMatchTest(unittest.TestCase):
    """v4.19.1：卷次不同的书绝不能自动匹配（曾把《明朝那些事儿（上）》配成（下））。"""

    def run_match(self, douban_title, weread_titles, author="当年明月", mode="balanced",
                  weread_author=None, translator=""):
        rows = [{"book_id": str(100 + i), "title": t, "author": weread_author or author, "publisher": "",
                 "translator": translator, "web_url": "https://weread.qq.com/web/bookDetail/x%d" % i}
                for i, t in enumerate(weread_titles)]
        orig_s, orig_p = DB._weread_search_candidates, DB._probe_weread_readability_batch
        DB._weread_search_candidates = lambda client, q, limit=8: [dict(r) for r in rows]
        DB._probe_weread_readability_batch = lambda client, books, **kw: {
            str(b): {"state": "readable", "label": "可读", "chapter_count": 20, "word_count": 90000}
            for b in books}
        try:
            return DB._match_one_douban_book(None, {"title": douban_title, "author": author}, {"mode": mode})
        finally:
            DB._weread_search_candidates, DB._probe_weread_readability_batch = orig_s, orig_p

    def test_volume_tokens(self):
        from weread_dl.sources.textmatch import volume_relation, volume_token
        self.assertEqual(volume_token("明朝那些事儿（上）"), "上")
        self.assertEqual(volume_token("明朝那些事儿·第六卷"), "6")
        self.assertEqual(volume_token("资治通鉴（第一册）"), "1")
        self.assertEqual(volume_token("罗马帝国衰亡史Ⅱ"), "2")
        self.assertEqual(volume_token("史记（全十册）"), "")
        for t in ("天下", "上海史", "1984", "卷首语", "百年孤独"):
            self.assertEqual(volume_token(t), "", t)
        self.assertEqual(volume_relation("A（上）", "A（下）"), "conflict")
        self.assertEqual(volume_relation("A第1卷", "A（第一卷）"), "same")
        self.assertEqual(volume_relation("A（上）", "A"), "uncertain")

    def test_wrong_volume_never_auto_matched(self):
        for d, w in (("明朝那些事儿（上）", "明朝那些事儿（下）"),
                     ("明朝那些事儿·第一卷", "明朝那些事儿·第六卷"),
                     ("明朝那些事儿 第1卷", "明朝那些事儿 第7卷")):
            r = self.run_match(d, [w])
            self.assertNotEqual(r["match_status"], "matched", (d, w, r.get("match_score")))

    def test_right_volume_still_matched(self):
        r = self.run_match("明朝那些事儿（下）", ["明朝那些事儿（上）", "明朝那些事儿（下）"])
        self.assertEqual(r["match_status"], "matched")
        self.assertEqual(r["weread_title"], "明朝那些事儿（下）")

    def test_one_side_volume_goes_to_review(self):
        r = self.run_match("明朝那些事儿（上）", ["明朝那些事儿"])
        self.assertNotEqual(r["match_status"], "matched")


class SubtitleAndVariantTest(VolumeMatchTest):
    """v4.20：副标题、版本后缀、繁简、译者。"""

    def test_title_core(self):
        from weread_dl.sources.textmatch import title_core_raw
        self.assertEqual(title_core_raw("万历十五年——中国明朝的衰落"), "万历十五年")
        self.assertEqual(title_core_raw("活着（精装版）"), "活着")
        self.assertEqual(title_core_raw("帝王总统（小阿瑟·M.施莱辛格史学经典）"), "帝王总统")
        self.assertEqual(title_core_raw("士变：近代中国的思想转折"), "士变")
        self.assertEqual(title_core_raw("哈利·波特与魔法石"), "哈利·波特与魔法石")
        self.assertEqual(title_core_raw("（无题）"), "(无题)")

    def test_subtitle_and_edition_matched(self):
        for d, w, a in (("万历十五年", "万历十五年——中国明朝的衰落", "黄仁宇"),
                        ("活着", "活着（精装版）", "余华"),
                        ("中国史纲", "中国史纲（插图版）", "张荫麟")):
            r = self.run_match(d, [w], author=a)
            self.assertEqual(r["match_status"], "matched", (d, w, r.get("match_score")))

    def test_traditional_title_matched(self):
        r = self.run_match("槍炮、病菌與鋼鐵", ["枪炮、病菌与钢铁"], author="賈雷德·戴蒙德",
                           weread_author="贾雷德·戴蒙德")
        self.assertEqual(r["match_status"], "matched", r.get("match_score"))

    def test_translator_counts_in_strict_mode(self):
        r = self.run_match("枪炮、病菌与钢铁", ["枪炮、病菌与钢铁"], author="[美] 贾雷德·戴蒙德 / 谢延光",
                           weread_author="贾雷德·戴蒙德", translator="谢延光", mode="strict")
        self.assertEqual(r["match_status"], "matched", r.get("match_score"))

    def test_short_containment_still_not_auto(self):
        r = self.run_match("秋园", ["秋园杂佩"], author="杨本芬", weread_author="陈从周")
        self.assertNotEqual(r["match_status"], "matched")

    def test_publisher_and_date_classification(self):
        k = DB._douban_biblio_part_kind
        for p in ("商务印书馆", "生活·读书·新知三联书店", "岳麓书社", "中信出版集团", "Springer"):
            self.assertEqual(k(p), "publisher", p)
        for d in ("2015-5-1", "2008年10月", "2008.10", "1998"):
            self.assertEqual(k(d), "year", d)
        for b in ("68.00", "精装", "45.00元"):
            self.assertEqual(k(b), "biblio", b)
        self.assertEqual(k("黄仁宇"), "person")



class DoubanNetworkTest(unittest.TestCase):
    """v4.20：豆瓣反爬页、403 不重试、请求间隔、搜索缓存。"""

    def test_block_page_detected(self):
        from weread_dl.sources.web import DoubanBlockedError, _check_douban_block
        with self.assertRaises(DoubanBlockedError):
            _check_douban_block("https://book.douban.com/series/1?page=3", "https://sec.douban.com/b?r=x", b"")
        with self.assertRaises(DoubanBlockedError):
            _check_douban_block("https://book.douban.com/series/1", "https://book.douban.com/series/1",
                                "<html>检测到有异常请求从你的 IP 发出</html>".encode("utf-8"))
        _check_douban_block("https://book.douban.com/series/1", "https://book.douban.com/series/1",
                            "<html><a href='/subject/1/'>书</a></html>".encode("utf-8"))

    def test_403_not_retried(self):
        import io
        import urllib.error
        import weread_dl.sources.web as W
        calls = []

        def fake_urlopen(req, timeout=0):
            calls.append(req.full_url)
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(b""))
        orig_open, orig_throttle = W.urllib.request.urlopen, W.throttle
        W.urllib.request.urlopen, W.throttle = fake_urlopen, lambda url: 0.0
        try:
            with self.assertRaises(W.DoubanBlockedError):
                W._external_request("https://book.douban.com/series/1")
        finally:
            W.urllib.request.urlopen, W.throttle = orig_open, orig_throttle
        self.assertEqual(len(calls), 1)

    def test_douban_interval_has_jitter(self):
        from weread_dl.netutil import limiter_for
        lim = limiter_for("https://book.douban.com/x")
        self.assertGreaterEqual(lim.min_interval, 1.5)
        self.assertGreater(lim.jitter, 0)

    def test_cache_recovers_from_corruption(self):
        import os
        import tempfile
        from weread_dl.cache import SearchCache
        d = tempfile.mkdtemp()
        path = os.path.join(d, "cache.sqlite3")
        c = SearchCache(path)
        c.put("k", 8, [{"title": "a"}])
        self.assertEqual(c.get("k", 8), [{"title": "a"}])
        with open(path, "wb") as fp:
            fp.write(b"garbage" * 100)
        self.assertIsNone(c.get("k", 8))               # 损坏：不报错，重建
        c.put("k", 8, [{"title": "b"}])
        self.assertEqual(c.get("k", 8), [{"title": "b"}])

    def test_html_fallback_results_not_cached(self):
        import weread_dl.sources.search as S
        puts = []

        class FakeCache:
            def get(self, k, n):
                return None

            def put(self, k, n, rows):
                puts.append(rows)
        orig_cache, orig_online = S.search_cache, S._weread_search_candidates_online
        S.search_cache = lambda: FakeCache()
        try:
            S._weread_search_candidates_online = lambda c, k, n: [{"title": "x", "search_source": "html"}]
            S._weread_search_candidates(None, "x")
            S._weread_search_candidates_online = lambda c, k, n: [{"title": "x", "search_source": "json"}]
            S._weread_search_candidates(None, "x")
        finally:
            S.search_cache, S._weread_search_candidates_online = orig_cache, orig_online
        self.assertEqual(len(puts), 1)
