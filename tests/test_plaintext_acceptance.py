# -*- coding: utf-8 -*-
"""使用临时明文 SQLite 验证消息匹配，不读取微信进程或真实数据库。"""
import hashlib
from contextlib import closing, contextmanager
import sqlite3
import tempfile
import unittest
from pathlib import Path

from wechatauto.friend_greeting import PendingGreeting
from wechatauto.plaintext_acceptance import (
    ACCEPTANCE_PREVIEW, ACCEPTANCE_TEXT, PlaintextAcceptanceReader,
)


@contextmanager
def database(path):
    """提交后显式关闭测试连接，避免 Windows 文件句柄占用。"""
    with closing(sqlite3.connect(path)) as conn:
        with conn:
            yield conn


class PlaintextAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.directory = self.root / "account-a"
        self.directory.mkdir()
        self.contacts = self.directory / "contact__contact.db"
        with database(self.contacts) as conn:
            conn.execute("CREATE TABLE contact(username TEXT, nick_name TEXT, remark TEXT)")
            conn.execute("INSERT INTO contact VALUES (?,?,?)", ("wxid_target", "张三", "ss张三13800138000_20261221"))
        self.shard = self.directory / "message__message_0.db"
        self.table = "Msg_" + hashlib.md5(b"wxid_target").hexdigest()
        with database(self.shard) as conn:
            conn.execute("CREATE TABLE Name2Id(user_name TEXT)")
            conn.executemany("INSERT INTO Name2Id VALUES (?)", [("wxid_self",), ("wxid_target",)])
            conn.execute('CREATE TABLE "' + self.table + '" (local_id INT, local_type INT, create_time INT, message_content TEXT, real_sender_id INT, sort_seq INT)')
        self.reader = PlaintextAcceptanceReader(self.root)
        self.pending = PendingGreeting("account-a", "PHONE", "13800138000", "138****8000", sent_at=100.5)

    def add_message(self, content=ACCEPTANCE_TEXT, at=110, sender=2, kind=1, path=None, local_id=1):
        with database(path or self.shard) as conn:
            conn.execute('INSERT INTO "' + self.table + '" VALUES (?,?,?,?,?,?)',
                         (local_id, kind, at, content, sender, at))

    def check(self, item=None):
        item = item or self.pending
        return self.reader.check_many([item])[id(item)]

    def test_post_request_incoming_message_matches_remark_phone(self):
        self.add_message()
        result = self.check()
        self.assertTrue(result["accepted"])
        self.assertEqual(result["username"], "wxid_target")
        self.assertEqual(result["chat_name"], "ss张三13800138000_20261221")
        self.assertEqual(result["message_key"][1], self.shard.name)
        self.assertNotIn("通过", result["chat_name"])

    def test_confirmed_message_still_requires_fresh_unique_contact_mapping(self):
        self.add_message()
        self.assertTrue(self.check()["accepted"])
        with database(self.contacts) as conn:
            conn.execute("INSERT INTO contact VALUES ('wxid_other','李四','ss张三13800138000_20261221')")
        self.assertFalse(self.check()["accepted"])

    def test_old_outgoing_partial_and_nontext_messages_never_match(self):
        self.add_message(at=99)
        self.add_message(sender=1)
        self.add_message(content="转发：" + ACCEPTANCE_TEXT)
        self.add_message(kind=49)
        self.assertFalse(self.check()["accepted"])

    def test_fresh_external_commit_is_seen_on_next_poll(self):
        self.assertFalse(self.check()["accepted"])
        self.add_message()
        self.assertTrue(self.check()["accepted"])

    def test_wal_commit_is_read_without_modifying_source(self):
        conn = sqlite3.connect(self.shard)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute('INSERT INTO "' + self.table + '" VALUES (1,1,110,?,2,110)', (ACCEPTANCE_TEXT,))
            conn.commit()
            self.assertTrue(self.check()["accepted"])
            self.assertEqual(conn.execute('SELECT count(*) FROM "' + self.table + '"').fetchone()[0], 1)
        finally:
            conn.close()

    def test_same_nickname_without_phone_remark_is_not_matched(self):
        with database(self.contacts) as conn:
            conn.execute("UPDATE contact SET remark=''")
        self.add_message()
        self.assertFalse(self.check()["accepted"])

    def test_duplicate_phone_or_display_name_is_not_matched(self):
        for remark in ("13800138000", "ss张三13800138000_20261221"):
            with database(self.contacts) as conn:
                conn.execute("DELETE FROM contact WHERE username='wxid_other'")
                conn.execute("INSERT INTO contact VALUES ('wxid_other','李四',?)", (remark,))
            self.assertFalse(self.check()["accepted"])

    def test_numeric_nickname_does_not_break_phone_suffix_matching(self):
        with database(self.contacts) as conn:
            conn.execute("UPDATE contact SET remark='ss12313800138000_20261221'")
        self.add_message()
        self.assertTrue(self.check()["accepted"])

    def test_phone_embedded_in_longer_number_is_rejected(self):
        with database(self.contacts) as conn:
            conn.execute("UPDATE contact SET remark='1138001380009'")
        self.add_message()
        self.assertFalse(self.check()["accepted"])

    def test_missing_cache_never_creates_message_database(self):
        self.shard.unlink()
        self.assertIn("缺少", self.check()["reason"])
        self.assertFalse(self.shard.exists())

    def test_nonplaintext_data_is_rejected_without_conversion(self):
        self.shard.write_bytes(b"protected" * 100)
        self.assertFalse(self.check()["accepted"])
        self.assertEqual(self.shard.read_bytes(), b"protected" * 100)

    def test_two_pending_requests_do_not_claim_one_acceptance_twice(self):
        self.add_message()
        second = PendingGreeting("account-a", "PHONE", "13800138000", "same", sent_at=100)
        results = self.reader.check_many([self.pending, second])
        self.assertEqual(sum(bool(r["accepted"]) for r in results.values()), 1)
        self.assertFalse(self.check(second)["accepted"])

    def test_account_and_request_time_are_required(self):
        self.add_message()
        self.pending.account_id = "account-b"
        self.assertFalse(self.check()["accepted"])
        self.pending.account_id = "account-a"
        self.pending.sent_at = 0
        self.assertFalse(self.check()["accepted"])
        self.pending.account_id = "../account-a"
        self.assertFalse(self.check()["accepted"])

    def test_group_target_uses_exact_wxid_without_phone_requirement(self):
        self.add_message()
        self.pending.target_type = "GROUP"
        self.pending.target_id = "wxid_target"
        self.assertTrue(self.check()["accepted"])

    def test_sender_mapping_is_resolved_in_each_message_shard(self):
        self.add_message(sender=1)
        second = self.directory / "message__message_1.db"
        with database(second) as conn:
            conn.execute("CREATE TABLE Name2Id(user_name TEXT)")
            conn.executemany("INSERT INTO Name2Id VALUES (?)", [("wxid_target",), ("wxid_self",)])
            conn.execute('CREATE TABLE "' + self.table + '" (local_id INT, local_type INT, create_time INT, message_content TEXT, real_sender_id INT, sort_seq INT)')
        self.add_message(sender=1, path=second)
        result = self.check()
        self.assertTrue(result["accepted"])
        self.assertEqual(result["message_key"][1], second.name)


class FakeAcceptanceDatabase:
    """只实现增量通过检测需要的数据库接口。"""

    def __init__(self, summary="", contacts=None):
        self.summary = summary
        self.contacts = list(contacts or [])
        self.contact_queries = []

    def get_sessions(self, limit=300):
        return [{"username": "wxid_target", "summary": self.summary}]

    def get_messages(self, username, limit=30):
        return [{"create_time": 110, "content": ACCEPTANCE_TEXT,
                 "sender_username": username, "shard": "message_0.db",
                 "local_id": 7}]

    def search_contact(self, keyword):
        self.contact_queries.append(keyword)
        return [contact for contact in self.contacts
                if keyword in str(contact.get("remark") or "")
                or keyword in str(contact.get("username") or "")]

    def get_contact_search_name(self, username):
        return next((contact.get("remark") or contact.get("nick_name") or ""
                     for contact in self.contacts
                     if contact.get("username") == username), "")


class DatabaseAcceptanceOrderTests(unittest.TestCase):
    def setUp(self):
        self.reader = PlaintextAcceptanceReader()
        self.pending = PendingGreeting(
            "account-a", "PHONE", "13800138000", "138****8000", sent_at=100.5)
        self.contact = {"username": "wxid_target", "nick_name": "张三",
                        "remark": "ss张三13800138000_20261221"}

    def check(self, db):
        return self.reader.check_many_databases(
            [self.pending], {"account-a": db})[id(self.pending)]

    def test_contact_is_not_queried_before_acceptance_message_appears(self):
        db = FakeAcceptanceDatabase(contacts=[self.contact])
        result = self.check(db)
        self.assertFalse(result["accepted"])
        self.assertEqual(result["reason"], "等待本次申请后的好友通过新消息")
        self.assertEqual(db.contact_queries, [])

    def test_acceptance_message_then_matches_phone_remark(self):
        db = FakeAcceptanceDatabase(ACCEPTANCE_PREVIEW, [self.contact])
        result = self.check(db)
        self.assertTrue(result["accepted"])
        self.assertEqual(result["username"], "wxid_target")
        self.assertEqual(db.contact_queries, ["13800138000"])

    def test_duplicate_phone_is_reported_only_after_acceptance_message(self):
        duplicate = {"username": "wxid_other", "nick_name": "李四",
                     "remark": "李四13800138000"}
        db = FakeAcceptanceDatabase(contacts=[self.contact, duplicate])
        first = self.check(db)
        self.assertEqual(first["reason"], "等待本次申请后的好友通过新消息")
        self.assertEqual(db.contact_queries, [])
        db.summary = ACCEPTANCE_PREVIEW
        second = self.check(db)
        self.assertFalse(second["accepted"])
        self.assertIn("匹配到2位联系人", second["reason"])



if __name__ == "__main__":
    unittest.main()
