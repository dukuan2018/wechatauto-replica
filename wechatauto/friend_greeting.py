# -*- coding: utf-8 -*-
"""新消息确认通过后，定位唯一的个人会话并准备打招呼。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Set


@dataclass
class PendingGreeting:
    """仅跟踪本次成功发出的申请；结果不明确时不自动重试发送。"""

    account_id: str
    target_type: str
    target_id: str
    target_name: str
    group_name: str = ""
    next_check: float = 0.0
    completed: Set[int] = field(default_factory=set)
    finished: bool = False
    last_reason: str = ""
    sent_at: float = 0.0
    matched_wxid: str = ""
    expected_remark: str = ""
    ui_baseline: frozenset | None = None


def open_accepted_friend(ops, pending: PendingGreeting, checkpoint, confirmation) -> dict:
    """仅对界面候选会话核对完整通过消息，不逐个搜索联系人。"""
    from wechatauto.uia_acceptance import confirm_visible_message
    return confirm_visible_message(ops, pending, checkpoint, confirmation)
