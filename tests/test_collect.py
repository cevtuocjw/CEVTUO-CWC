#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CWC 去重规则回归测试。不联网。"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import collect  # noqa: E402


def setUpModule():
    # 测试不写项目的 logs/collect.log
    collect.log = lambda *args, **kwargs: None


def long_item(seq=10, title="同一篇", url=None, **extra):
    url = url or "https://mp.weixin.qq.com/s?__biz=BIZ&mid=100&idx=1&sn=abc&chksm=def"
    item = {
        "key": "long:BIZ:100:1",
        "kind": "long",
        "url": url,
        "title": title,
        "biz": "BIZ",
        "article": "BIZ:100:1",
        "stale": False,
        "first_seen": "2026-12-02T10:00:00",
        "backfill": False,
        "seq": seq,
    }
    item.update(extra)
    return item


def short_item(key="short:TOKEN123", seq=11, title="同一篇", url=None, **extra):
    item = {
        "key": key,
        "kind": "short",
        "url": url or "https://mp.weixin.qq.com/s/TOKEN123",
        "title": title,
        "biz": "",
        "article": "",
        "stale": False,
        "first_seen": "2026-12-02T10:05:00",
        "backfill": False,
        "seq": seq,
    }
    item.update(extra)
    return item


class ParseShortPageTest(unittest.TestCase):
    def test_reads_article_vars(self):
        blob = (
            b'var biz = "MzA1==" || ""\n'
            b'var sn = "abcdef" || ""\n'
            b'var mid = "2651292125" || ""\n'
            b'var idx = "2" || ""\n'
        )
        self.assertEqual(collect.parse_short_page(blob), ("MzA1==", "2651292125", "2"))

    def test_reads_fallback_bizuin_object(self):
        blob = (
            b"bizuin: 'MjM5MzE4OTU0NA==' * 1, mid: '2652081459' * 1, "
            b"idx: '1' * 1, sn: '9164de2c32e99db26b6af282c045ddb7' * 1,"
        )
        self.assertEqual(
            collect.parse_short_page(blob),
            ("MjM5MzE4OTU0NA==", "2652081459", "1"),
        )

    def test_rejects_login_page(self):
        self.assertIsNone(collect.parse_short_page(b"<html>verify</html>"))

    def test_rejects_non_numeric_mid(self):
        blob = b'var biz = "B"; var mid = "not-a-mid"; var idx = "1"; var sn = "x"'
        self.assertIsNone(collect.parse_short_page(blob))


class DedupeTest(unittest.TestCase):
    def test_article_key_derived_from_long_key(self):
        item = long_item()
        item.pop("article")
        self.assertEqual(collect.article_key(item), "BIZ:100:1")

    def test_short_merges_into_long_by_article(self):
        short = short_item(article="BIZ:100:1", title="", seq=11)
        items = {long_item()["key"]: long_item(), short["key"]: short}

        merged = collect.dedupe_items(items)

        self.assertEqual(merged, 1)
        self.assertEqual(len(items), 1)
        only = items["long:BIZ:100:1"]
        self.assertEqual(only["title"], "同一篇")
        self.assertEqual(only["seq"], 10)
        self.assertEqual(only["first_seen"], "2026-12-02T10:00:00")
        self.assertNotIn(short["key"], items)

    def test_short_is_kept_when_no_long(self):
        short = short_item(article="BIZ:200:1")
        items = {short["key"]: short}

        collect.dedupe_items(items)

        self.assertEqual(len(items), 1)
        self.assertEqual(items[short["key"]]["article"], "BIZ:200:1")

    def test_title_fallback_when_resolution_missing(self):
        short = short_item(title="同一篇", article="")
        items = {long_item()["key"]: long_item(), short["key"]: short}

        merged = collect.dedupe_items(items)

        self.assertEqual(merged, 1)
        self.assertEqual(len(items), 1)
        self.assertIn("long:BIZ:100:1", items)

    def test_title_fallback_skips_ambiguous_titles(self):
        short = short_item(title="新闻早报")
        first = long_item(title="新闻早报")
        other = long_item(seq=20, title="新闻早报")
        other["key"] = "long:BIZ:101:1"
        other["article"] = "BIZ:101:1"
        items = {
            first["key"]: first,
            other["key"]: other,
            short["key"]: short,
        }

        collect.dedupe_items(items)

        self.assertIn(short["key"], items)
        self.assertEqual(len(items), 3)

    def test_short_url_is_preferred_over_long_without_chksm(self):
        long_no_chksm = long_item(
            url="https://mp.weixin.qq.com/s?__biz=BIZ&mid=100&idx=1&sn=abc",
            stale=True,
        )
        short = short_item(article="BIZ:100:1")
        items = {long_no_chksm["key"]: long_no_chksm, short["key"]: short}

        collect.dedupe_items(items)

        only = items["long:BIZ:100:1"]
        self.assertEqual(only["url"], short["url"])
        self.assertFalse(only["stale"])

    def test_upsert_avoids_adding_duplicate_short(self):
        short = short_item(article="BIZ:100:1")
        items = {long_item()["key"]: long_item()}
        by_article = collect.article_map(items)
        incoming = short_item(key="short:OTHER", article="BIZ:100:1")

        result = collect.upsert_item(items, by_article, incoming)

        self.assertFalse(result["stored"])
        self.assertEqual(len(items), 1)
        self.assertIn("long:BIZ:100:1", items)

    def test_reopened_short_moves_long_to_top(self):
        long = long_item(seq=10)
        items = {long["key"]: long}
        by_article = collect.article_map(items)
        incoming = short_item(article="BIZ:100:1", seq=99)

        result = collect.upsert_item(items, by_article, incoming, touch=True)

        self.assertFalse(result["stored"])
        self.assertEqual(len(items), 1)
        self.assertEqual(items["long:BIZ:100:1"]["seq"], 99)

    def test_touch_records_last_seen(self):
        long = long_item(seq=10)
        items = {long["key"]: long}
        by_article = collect.article_map(items)
        incoming = short_item(article="BIZ:100:1", seq=99)

        collect.upsert_item(items, by_article, incoming, touch=True)

        self.assertTrue(items["long:BIZ:100:1"].get("last_seen"))

    def test_merge_item_keeps_newer_last_seen(self):
        dst = long_item(last_seen="2026-12-02T09:00:00")
        src = short_item(last_seen="2026-12-03T09:00:00")

        collect.merge_item(dst, src)

        self.assertEqual(dst["last_seen"], "2026-12-03T09:00:00")

    def test_historical_dedupe_keeps_earliest_seq(self):
        long = long_item(seq=10)
        items = {long["key"]: long}
        by_article = collect.article_map(items)
        incoming = short_item(article="BIZ:100:1", seq=99)

        collect.upsert_item(items, by_article, incoming, touch=False)

        self.assertEqual(items["long:BIZ:100:1"]["seq"], 10)

    def test_upsert_upgrades_short_to_long(self):
        short = short_item(article="BIZ:100:1")
        items = {short["key"]: short}
        by_article = collect.article_map(items)

        result = collect.upsert_item(items, by_article, long_item(seq=12))

        self.assertTrue(result["stored"])
        self.assertEqual(list(items), ["long:BIZ:100:1"])
        self.assertEqual(items["long:BIZ:100:1"]["seq"], short["seq"])

    def test_upsert_upgrades_short_to_long_with_touch_keeps_new_seq(self):
        short = short_item(article="BIZ:100:1", seq=10)
        items = {short["key"]: short}
        by_article = collect.article_map(items)

        result = collect.upsert_item(items, by_article, long_item(seq=99), touch=True)

        self.assertTrue(result["stored"])
        only = items["long:BIZ:100:1"]
        self.assertEqual(only["seq"], 99)
        self.assertTrue(only.get("last_seen"))

    def test_duplicate_report_clean_after_merge(self):
        items = {
            long_item()["key"]: long_item(),
            short_item(article="BIZ:100:1")["key"]: short_item(article="BIZ:100:1"),
        }
        collect.dedupe_items(items)
        hard, soft = collect.duplicate_report(items)
        self.assertEqual(hard, [])
        self.assertEqual(soft, [])


if __name__ == "__main__":
    unittest.main()
