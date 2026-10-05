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


class VolumeMatchTest(unittest.TestCase):
    """v4.19.1：卷次不同的书绝不能自动匹配（曾把《明朝那些事儿（上）》配成（下））。"""

    def run_match(self, douban_title, weread_titles, author="当年明月"):
        rows = [{"book_id": str(100 + i), "title": t, "author": author, "publisher": "",
                 "web_url": "https://weread.qq.com/web/bookDetail/x%d" % i}
                for i, t in enumerate(weread_titles)]
        orig_s, orig_p = DB._weread_search_candidates, DB._probe_weread_readability_batch
        DB._weread_search_candidates = lambda client, q, limit=8: [dict(r) for r in rows]
        DB._probe_weread_readability_batch = lambda client, books, **kw: {
            str(b): {"state": "readable", "label": "可读", "chapter_count": 20, "word_count": 90000}
            for b in books}
        try:
            return DB._match_one_douban_book(None, {"title": douban_title, "author": author}, {"mode": "balanced"})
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
