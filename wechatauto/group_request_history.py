# -*- coding: utf-8 -*-
"""持久化群成员申请事实，在后台上报失败时也避免重复申请。"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Optional, Set

from wechatauto.friend_task import parameters_path


class GroupRequestHistory:
    def __init__(self, path: Optional[Path] = None):
        self.path = path or parameters_path().with_name("group-request-history.sqlite3")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        try:
            conn.execute("""CREATE TABLE IF NOT EXISTS group_request_history (
                wxid TEXT NOT NULL, target_wxid TEXT NOT NULL,
                payload TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (wxid, target_wxid))""")
            conn.commit()
        finally:
            conn.close()

    def _connect(self):
        return sqlite3.connect(str(self.path))

    def completed(self, wxid: str) -> Set[str]:
        conn = self._connect()
        try:
            return {row[0] for row in conn.execute(
                "SELECT target_wxid FROM group_request_history WHERE wxid=?", (wxid,))}
        finally:
            conn.close()

    def remember(self, payload: dict) -> None:
        """保存成功、已是好友或发送结果不确定的目标；普通失败允许重试。"""
        reason = str(payload.get("exceptionInfo") or "")
        if (payload.get("targetType") != "GROUP" or not payload.get("targetWxid")
                or not (payload.get("sendStatus") == 1 or reason == "already-friend"
                        or reason.startswith("send-unconfirmed"))):
            return
        conn = self._connect()
        try:
            with conn:
                conn.execute("INSERT OR IGNORE INTO group_request_history(wxid,target_wxid,payload) "
                             "VALUES(?,?,?)", (payload["wxid"], payload["targetWxid"],
                                               json.dumps(payload, ensure_ascii=False)))
        finally:
            conn.close()
