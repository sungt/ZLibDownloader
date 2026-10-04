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


if __name__ == "__main__":
    unittest.main()
