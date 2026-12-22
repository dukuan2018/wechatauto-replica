# -*- coding: utf-8 -*-
"""只读已有明文 SQLite 数据，匹配本次申请后的通过提示；不提取密钥或刷新数据库。"""
from __future__ import annotations

import hashlib
import re
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

ACCEPTANCE_TEXT = "我通过了你的朋友验证请求，现在我们可以开始聊天了"
ACCEPTANCE_PREVIEW = "我通过了你的朋友验证请求"


def _connection(path):
    """拒绝非明文文件；每轮重新打开以看到外部更新及 WAL 提交。"""
    with path.open("rb") as stream:
        if stream.read(16) != b"SQLite format 3\x00":
            raise ValueError("数据源不是明文 SQLite")
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


class PlaintextAcceptanceReader:
    """匹配本次申请后的通过消息；支持现有 WeChatDB 和解密缓存读取。"""

    def __init__(self, root=None):
        self.root = Path(root) if root is not None else Path(tempfile.gettempdir()) / "wechatauto_db"
        self._confirmed = {}
        self._owners = {}

    def check_many(self, pending_items):
        results = {}
        accounts = {}
        for pending in pending_items:
            key = id(pending)
            accounts.setdefault(pending.account_id, []).append(pending)
        for account_id, items in accounts.items():
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", account_id) or account_id in (".", ".."):
                for item in items:
                    results[id(item)] = {"accepted": False, "reason": "账号目录标识无效"}
                continue
            directory = self.root / account_id
            try:
                self._check_account(directory, items, results)
            except (OSError, sqlite3.Error, ValueError) as exc:
                for item in items:
                    results.setdefault(id(item), {"accepted": False, "reason": "明文数据暂不可读：" + str(exc)})
        return results

    def check_many_databases(self, pending_items, databases):
        """先扫描新通过消息，再按备注手机号关联本次申请。

        ``databases`` 按 PendingGreeting.account_id 映射到对应账号的 WeChatDB。
        每个账号先读取一次会话摘要；没有出现好友通过提示时，不提前查询联系人
        备注。只有发现本次申请时间之后的通过消息，才用消息发送者的 wxid 与
        手机号备注或群成员 wxid 关联待处理项。
        """
        results = {}
        grouped = {}
        for item in pending_items:
            grouped.setdefault(item.account_id, []).append(item)
        for account_id, items in grouped.items():
            db = databases.get(account_id)
            if db is None:
                for item in items:
                    results[id(item)] = {"accepted": False, "reason": "未绑定当前微信账号的消息库"}
                continue
            try:
                valid_items = []
                for item in items:
                    key = id(item)
                    if item.sent_at <= 0:
                        results[key] = {"accepted": False, "reason": "缺少本次申请时间，跳过历史消息"}
                        continue
                    valid_items.append(item)
                    results[key] = {"accepted": False, "reason": "等待本次申请后的好友通过新消息"}
                if not valid_items:
                    continue

                # 先读取会话摘要。没有新通过提示时，不读取或匹配任何联系人备注。
                candidates = [session for session in db.get_sessions(limit=300)
                              if ACCEPTANCE_PREVIEW in str(session.get("summary") or "")]
                for session in candidates:
                    username = str(session.get("username") or "").strip()
                    if not username or username.endswith("@chatroom"):
                        continue
                    messages = db.get_messages(username, limit=30)
                    acceptance = None
                    for message in messages:
                        try:
                            created = float(message.get("create_time") or 0)
                            if created > 10_000_000_000:
                                created /= 1000.0
                        except (TypeError, ValueError):
                            continue
                        content = message.get("content")
                        if isinstance(content, bytes):
                            try:
                                content = content.decode("utf-8")
                            except UnicodeDecodeError:
                                continue
                        if (str(message.get("sender_username") or "") == username
                                and isinstance(content, str)
                                and content.strip().rstrip("。！!") == ACCEPTANCE_TEXT
                                and any(created >= item.sent_at for item in valid_items)):
                            acceptance = (message, created)
                            break
                    if acceptance is None:
                        continue

                    message, created = acceptance
                    eligible = [item for item in valid_items if created >= item.sent_at]
                    matched_items = []
                    for item in eligible:
                        key = id(item)
                        if item.target_type != "PHONE":
                            if item.target_id == username:
                                matched_items.append(item)
                            continue
                        matches = self._database_contact_matches(db, item)
                        matched_usernames = {str(contact.get("username") or "").strip()
                                             for contact in matches}
                        if username not in matched_usernames:
                            continue
                        if len(matches) == 1:
                            matched_items.append(item)
                        else:
                            results[key] = {
                                "accepted": False,
                                "reason": "发现好友通过消息，但手机号备注匹配到%d位联系人，无法唯一确定" %
                                          len(matches),
                            }

                    if len(matched_items) != 1:
                        if len(matched_items) > 1:
                            for item in matched_items:
                                results[id(item)] = {
                                    "accepted": False,
                                    "reason": "同一好友通过消息匹配到多条本次申请，暂不打招呼",
                                }
                        continue

                    item = matched_items[0]
                    key = id(item)
                    owner_key = (account_id, username)
                    if self._owners.get(owner_key, key) != key:
                        results[key] = {"accepted": False,
                                        "reason": "该联系人已由本次任务的另一条申请领取打招呼"}
                        continue
                    chat_name = db.get_contact_search_name(username)
                    if not chat_name:
                        results[key] = {"accepted": False,
                                        "reason": "联系人没有唯一可搜索名称，暂不打招呼"}
                        continue
                    state = {"accepted": True, "source": "message_database",
                             "reason": "匹配本次申请后的好友通过消息",
                             "username": username, "chat_name": chat_name,
                             "message_key": (account_id, message.get("shard", ""),
                                             message.get("local_id"))}
                    self._owners[owner_key] = key
                    self._confirmed[key] = results[key] = state
            except Exception as exc:
                for item in items:
                    results.setdefault(id(item), {"accepted": False,
                        "reason": "消息库读取失败，将在等待期间重试：%s" % exc})
        return results

    @staticmethod
    def _database_contact_matches(db, item):
        if item.target_type == "PHONE":
            if not re.fullmatch(r"1[3-9]\d{9}", item.target_id):
                return []
            pattern = re.compile(re.escape(item.target_id) + r"(?:_\d{8})?$")
            return [contact for contact in db.search_contact(item.target_id)
                    if pattern.search(str(contact.get("remark") or ""))]
        return [contact for contact in db.search_contact(item.target_id)
                if contact.get("username") == item.target_id]

    def _check_account(self, directory, items, results):
        files = sorted(p for p in directory.glob("*.db")
                       if re.fullmatch(r"(?:message__)?message_\d+\.db", p.name))
        if not files:
            for item in items:
                results[id(item)] = {"accepted": False, "reason": "缺少可更新的明文消息数据，未切换到逐个搜索检测"}
            return
        with closing(_connection(directory / "contact__contact.db")) as conn:
            contacts = [dict(row) for row in conn.execute("SELECT username, nick_name, remark FROM contact")]
        targets = {}
        for item in items:
            if item.sent_at <= 0:
                results[id(item)] = {"accepted": False, "reason": "缺少本次申请时间，跳过历史消息"}
                continue
            if item.target_type == "PHONE":
                if not re.fullmatch(r"1[3-9]\d{9}", item.target_id):
                    results[id(item)] = {"accepted": False, "reason": "申请手机号格式不正确"}
                    continue
                pattern = re.compile(re.escape(item.target_id) + r"(?:_\d{8})?$")
                matches = [c for c in contacts if pattern.search(c["remark"] or "")]
            else:
                matches = [c for c in contacts if c["username"] == item.target_id]
            if len(matches) != 1:
                results[id(item)] = {"accepted": False, "reason": "联系人备注手机号未唯一匹配" if item.target_type == "PHONE" else "联系人微信标识未唯一匹配"}
                continue
            contact = matches[0]
            username = contact["username"]
            name = contact["remark"] or contact["nick_name"] or ""
            if not username or username.endswith("@chatroom") or not name:
                results[id(item)] = {"accepted": False, "reason": "未取得个人会话身份"}
                continue
            if sum((c["remark"] or c["nick_name"] or "") == name for c in contacts) != 1:
                results[id(item)] = {"accepted": False, "reason": "会话显示名不唯一，暂不打招呼"}
                continue
            owner_key = (item.account_id, username)
            if self._owners.get(owner_key, id(item)) != id(item):
                results[id(item)] = {"accepted": False, "reason": "该联系人已由本次任务的另一条申请领取打招呼"}
                continue
            table = "Msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()
            targets[id(item)] = (item, username, name, table)
            confirmed = self._confirmed.get(id(item))
            if confirmed and confirmed["username"] == username:
                # 发送前再次核对最新备注及唯一性，不能缓存旧名称后直接打开同名会话。
                results[id(item)] = dict(confirmed, chat_name=name)
            else:
                results[id(item)] = {"accepted": False, "reason": "等待本次申请后的好友通过新消息"}
        for path in files:
            try:
                with closing(_connection(path)) as conn:
                    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    for key, (item, username, name, table) in targets.items():
                        if results[key]["accepted"] or table not in tables:
                            continue
                        owner_key = (item.account_id, username)
                        if self._owners.get(owner_key, key) != key:
                            continue
                        sender = conn.execute("SELECT rowid FROM Name2Id WHERE user_name=?", (username,)).fetchall()
                        if len(sender) != 1:
                            continue
                        # 表名由固定前缀和十六进制摘要组成；其他查询值均使用绑定参数。
                        rows = conn.execute(
                            'SELECT local_id, local_type, create_time, message_content FROM "' + table + '" '
                            'WHERE real_sender_id=? AND create_time>=? ORDER BY sort_seq DESC',
                            (sender[0][0], item.sent_at))
                        for row in rows:
                            content = row["message_content"]
                            if isinstance(content, bytes):
                                try:
                                    content = content.decode("utf-8")
                                except UnicodeDecodeError:
                                    continue
                            if (int(row["local_type"]) & 0xffffffff) not in (1, 10000):
                                continue
                            if not isinstance(content, str) or content.strip().rstrip("。！!") != ACCEPTANCE_TEXT:
                                continue
                            state = {"accepted": True, "reason": "匹配本次申请后的通过提示",
                                     "username": username, "chat_name": name,
                                     "message_key": (item.account_id, path.name, table, row["local_id"])}
                            self._owners[owner_key] = key
                            self._confirmed[key] = results[key] = state
                            break
            except (OSError, sqlite3.Error, ValueError):
                # 单个分片不可读时保留其他分片命中结果，下一轮重新打开查询。
                for key in targets:
                    if not results[key]["accepted"]:
                        results[key]["reason"] = "消息分片暂不可读，将在等待期间重试"
