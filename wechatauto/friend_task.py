# -*- coding: utf-8 -*-
"""桌面任务参数校验、账号轮换及定时计算，不执行微信界面操作。"""
from __future__ import annotations

import json
import math
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, Optional, Sequence, Tuple


DEFAULT_PARAMETERS = {
    "version": 1, "accounts": [], "target_type": "PHONE",
    "message": "", "label": "", "remark_prefix": "", "date_suffix": False, "phone_suffix": False, "keep_nickname": False,
    "greet_enabled": False, "greet_messages": ["", "", ""],
    "greet_favorites": False, "greet_favorite_count": "1",
    "interval_min": "120", "interval_max": "180", "account_interval": "10", "round_minutes": "0",
    "recovery_enabled": True, "recovery_hours": "8",
    "start_enabled": False, "start_time": "09:00",
    "pause_enabled": False, "pause_time": "18:00",
    "genders": ["male", "female", "unknown"], "phones": "",
    "group_name": "", "group_count": "20", "excluded_members": {},
}


def parameters_path() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData/Local"))
    return base / "WeChatFriendHelper" / "parameters.json"


def save_parameters(values: dict, path: Optional[Path] = None) -> None:
    """原子保存任务参数，不混入登录 token 或窗口 PID。"""
    target = path or parameters_path()
    payload = {key: values.get(key, default) for key, default in DEFAULT_PARAMETERS.items()}
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(target)


def load_parameters(path: Optional[Path] = None) -> dict:
    target = path or parameters_path()
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("参数文件必须是对象")
        return {key: data.get(key, default) for key, default in DEFAULT_PARAMETERS.items()}
    except FileNotFoundError:
        return dict(DEFAULT_PARAMETERS)


def nonnegative_number(value, name: str, positive: bool = False) -> float:
    try:
        number = float(str(value).strip())
    except (ValueError, TypeError) as exc:
        raise ValueError("%s必须是数字" % name) from exc
    if not math.isfinite(number) or number < 0 or (positive and number == 0):
        raise ValueError("%s必须是%s" % (name, "正数" if positive else "不小于 0 的数字"))
    return number


def clock_value(value: str) -> str:
    try:
        parsed = datetime.strptime(value.strip(), "%H:%M")
    except (ValueError, AttributeError) as exc:
        raise ValueError("定时时间必须为 HH:MM，例如 09:00") from exc
    return parsed.strftime("%H:%M")


def next_clock(value: str, now: Optional[datetime] = None) -> datetime:
    now = now or datetime.now()
    hours, minutes = map(int, clock_value(value).split(":"))
    result = now.replace(hour=hours, minute=minutes, second=0, microsecond=0)
    if result <= now:
        result += timedelta(days=1)
    return result


def format_remark(existing: str, prefix: str = "", date_suffix: bool = False,
                  now: Optional[datetime] = None, phone_suffix: bool = False,
                  phone: str = "", raw_nickname: bool = False) -> str:
    """按前缀、昵称、手机号、日期的顺序生成备注；两个后缀可同时使用。"""
    name = str(existing or "").strip()
    if prefix and (raw_nickname or not name.startswith(prefix)):
        name = prefix + name
    date = "_" + (now or datetime.now()).strftime("%Y%m%d")
    if date_suffix and not raw_nickname and name.endswith(date):
        name = name[:-len(date)]
    if phone_suffix and str(phone or "").strip():
        suffix = str(phone).strip()
        if raw_nickname or not name.endswith(suffix):
            name += suffix
    if date_suffix:
        name += date
    return name


def is_security_restriction(reason: str) -> bool:
    """判断是否为微信安全风险提示，而非短时操作频繁。"""
    text = str(reason or "")
    return any(word in text for word in (
        "当前账号存在安全风险", "账号存在安全风险",
        "部分功能暂时无法正常使用", "微信团队",
    ))


def is_frequency_limit(reason: str) -> bool:
    text = str(reason or "")
    # 验证码、账号异常、封禁和明确日上限不能按短时频繁处理。
    if any(word in text for word in ("验证", "异常", "封禁", "上限", "限制登录")):
        return False
    return any(word in text for word in ("操作频繁", "频繁操作", "过于频繁", "请求频繁"))


def card_gender(names: Sequence[str]) -> str:
    """只认资料卡中独立的性别标签，无法确认的图标或文本按未知处理。"""
    tokens = {str(name or "").strip() for name in names}
    male = bool(tokens & {"男", "男性", "性别：男", "性别:男"})
    female = bool(tokens & {"女", "女性", "性别：女", "性别:女"})
    if male != female:
        return "male" if male else "female"
    return "unknown"


class AccountSchedule:
    """用稳定账号标识轮换；暂停截止时间用单调时钟，不依赖 PID。"""

    def __init__(self, account_ids: Sequence[str]):
        self.accounts = tuple(dict.fromkeys(account_ids))
        if not self.accounts:
            raise ValueError("至少选择一个微信号")
        self.cursor = 0
        self.paused_until: Dict[str, float] = {}
        self.completed_round = False

    def take(self, now: float) -> Optional[str]:
        self.completed_round = False
        for offset in range(len(self.accounts)):
            index = (self.cursor + offset) % len(self.accounts)
            account = self.accounts[index]
            if self.paused_until.get(account, 0) <= now:
                self.cursor = (index + 1) % len(self.accounts)
                # 本轮后面的账号均不可用时，当前账号就是本轮最后一个。
                self.completed_round = not any(
                    self.paused_until.get(other, 0) <= now
                    for other in self.accounts[index + 1:])
                return account
        return None

    def suspend(self, account: str, now: float, hours: Optional[float]) -> None:
        self.paused_until[account] = math.inf if hours is None else now + hours * 3600

    def wait_seconds(self, now: float) -> float:
        return max(0.0, min(self.paused_until.get(account, 0)
                            for account in self.accounts) - now)

