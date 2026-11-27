import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from ocean_helper_bot.features.link_cleaner.rules import (
    DEFAULT_RULES,
    LinkRule,
    PIXIV_ARTWORK_PATH_PATTERN,
    RuleConflict,
    RuleStore,
    X_POST_PATH_PATTERN,
)
from ocean_helper_bot.features.link_cleaner.service import clean_links


class RuleStoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "rules.sqlite3"
        self.store = RuleStore(self.path)

    def test_persistence_undo_and_validation_guards(self):
        self.assertEqual(len(self.store.list_rules()), len(DEFAULT_RULES))

        _, creation = self.store.save(LinkRule("example.com", sample_url="https://example.com/?a=1"))
        self.assertIsNotNone(RuleStore(self.path).find("example.com"))
        RuleStore(self.path).undo(creation)
        self.assertIsNone(self.store.find("example.com"))

        old = self.store.find("x.com")
        saved, first = self.store.save(replace(old, allowed_params=("lang",)))
        self.store.save(replace(saved, allowed_params=("q",)))
        with self.assertRaises(RuleConflict):
            self.store.save(old)
        with self.assertRaises(RuleConflict):
            self.store.undo(first)

        with self.assertRaises(RuleConflict):
            self.store.save(LinkRule("mobile.x.com", sample_url="https://mobile.x.com/test"))
        self.store.save(LinkRule("a.example.com", replacement="b.example.com", sample_url="https://a.example.com/"))
        with self.assertRaises(ValueError):
            self.store.save(LinkRule("b.example.com", replacement="a.example.com", sample_url="https://b.example.com/"))
        with self.assertRaises(ValueError):
            self.store.save(LinkRule("c.example.com", path_pattern="[unclosed", sample_url="https://c.example.com/"))
        with self.assertRaises(ValueError):
            self.store.save(
                LinkRule("c.example.com", rewrites=(("[unclosed", "x"),), sample_url="https://c.example.com/")
            )

    def test_legacy_v1_database_migrates_without_overwriting_custom_rules(self):
        legacy_path = Path(self.directory.name) / "v1.sqlite3"
        with closing(sqlite3.connect(legacy_path)) as conn:
            conn.execute("CREATE TABLE rules (host TEXT PRIMARY KEY, data TEXT NOT NULL)")
            conn.execute("CREATE TABLE rule_hosts (host TEXT PRIMARY KEY, rule_host TEXT NOT NULL)")
            conn.execute(
                "CREATE TABLE changes (id INTEGER PRIMARY KEY AUTOINCREMENT, host TEXT NOT NULL, "
                "before_data TEXT, after_data TEXT, undone INTEGER NOT NULL DEFAULT 0, "
                "is_undo INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
            )
            legacy_x_default = {
                "host": "x.com",
                "aliases": ["www.x.com", "m.x.com", "mobile.x.com"],
                "replacement": "fixupx.com",
                "allowed_params": ["lang", "q", "f"],
                "processor": "generic",
                "enabled": True,
                "sample_url": "https://x.com/example/status/123456789?s=20&lang=ja",
                "revision": -1,
            }
            legacy_pixiv_custom = {
                "host": "pixiv.net",
                "aliases": [],
                "replacement": "phixiv.net",
                "allowed_params": ["illust_id"],
                "processor": "generic",
                "enabled": True,
                "sample_url": "https://pixiv.net/artworks/12345678",
                "revision": 3,
            }
            for item in (legacy_x_default, legacy_pixiv_custom):
                conn.execute("INSERT INTO rules VALUES (?, ?)", (item["host"], json.dumps(item)))
                for host in [item["host"], *item["aliases"]]:
                    conn.execute("INSERT INTO rule_hosts VALUES (?, ?)", (host, item["host"]))
            conn.execute("PRAGMA user_version = 1")
            conn.commit()

        migrated = RuleStore(legacy_path)
        x_rule = migrated.find("x.com")
        self.assertEqual(x_rule.path_pattern, X_POST_PATH_PATTERN)
        self.assertEqual(x_rule.param_mode, "blacklist")
        pixiv_rule = migrated.find("pixiv.net")
        self.assertEqual(pixiv_rule.path_pattern, PIXIV_ARTWORK_PATH_PATTERN)
        self.assertEqual(pixiv_rule.param_mode, "whitelist")
        self.assertEqual(pixiv_rule.allowed_params, ("illust_id",))
        for host in ("mp.weixin.qq.com", "tieba.baidu.com", "xhslink.cn", "163cn.tv"):
            self.assertIsNotNone(migrated.find(host))

    async def test_saved_disabled_and_deleted_rules_take_effect(self):
        rule = self.store.find("x.com")
        saved, _ = self.store.save(
            replace(rule, replacement="mirror.example.com", param_mode="whitelist", allowed_params=("ref",))
        )
        self.assertEqual(
            await clean_links(["https://x.com/user/status/123?ref=1&lang=ja"], store=self.store),
            ["https://mirror.example.com/user/status/123?ref=1"],
        )

        disabled, _ = self.store.save(replace(saved, enabled=False))
        self.assertEqual(await clean_links(["https://x.com/user/status/123?s=20"], store=self.store), [])

        self.store.delete(disabled)
        self.assertEqual(await clean_links(["https://x.com/user/status/123?s=20"], store=self.store), [])
