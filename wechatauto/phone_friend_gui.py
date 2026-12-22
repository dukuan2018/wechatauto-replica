# -*- coding: utf-8 -*-
"""手机号批量添加微信好友的 Windows 桌面界面。"""
from __future__ import annotations

import ctypes
import base64
import io
import json
import os
import queue
import random
import re
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
import webbrowser
from ctypes import wintypes
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

import psutil
import tkinter as tk
from tkinter import messagebox, scrolledtext, ttk
from PIL import Image, ImageDraw, ImageOps, ImageTk
import win32gui
import win32crypt
import win32process

from wechatauto.db import WeChatDB, auto_detect_db_dir
from wechatauto.phone_friend import PhoneAddFriendOps, collect_phones, mask_phone
from wechatauto.uia_driver import WeChatUIA
from wechatauto.wechat_auth import (
    AuthUser, WechatAuthClient, WechatAuthError, WechatQuotaError,
)
from wechatauto.logger import wxlog
from wechatauto.group_request_history import GroupRequestHistory
from wechatauto.friend_greeting import PendingGreeting, open_accepted_friend
from wechatauto.uia_acceptance import UiaAcceptanceReader
from wechatauto.friend_task import (
    AccountSchedule, DEFAULT_PARAMETERS, card_gender, clock_value,
    format_remark, is_frequency_limit, is_security_restriction, load_parameters, next_clock,
    nonnegative_number, parameters_path, save_parameters,
)


# 桌面端发布版本；每次发布新版本时只递增小版本号。
DESKTOP_VERSION = "v2.23"
SECURITY_ACCOUNT_COOLDOWN_HOURS = 10 * 24
SMALL_SPINBOX_WIDTH = 6
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002
DESKTOP_SWITCHDESKTOP = 0x0100
DISCLAIMER_TEXT = (
    "本软件为辅助工具。好友查找和申请操作通过识别并操作电脑上的微信客户端界面完成，"
    "不调用微信好友添加接口。\n\n"
    "不同微信账号的状态和可操作情况可能不同，"
    "注册时间、使用频率、历史行为等因素都可能影响好友申请结果，本软件不能保证避免微信平台的风控或账号限制。\n\n"
    "请遵守微信相关规则及适用法律，合理控制好友申请频率，不要短时间内大量添加。"
    "如出现“操作频繁”、安全验证或其他限制提示，请立即停止操作，并按微信客户端提示处理，"
    "不要继续重试。软件已配置发送间隔与异常停止规则，检测到频率限制或异常时会尝试停止任务；"
    "由于客户端界面和网络状态可能变化，自动检测不能替代人工判断，也不构成规避风控的保证。\n\n"
    "请确认你有权使用所填手机号及申请语。使用者应自行评估并承担使用本软件带来的账号、"
    "数据及其他后果。"
)

AUTH_STATE_ENTROPY = b"wechatauto-friend-helper-v1"


def _asset_path(name: str) -> Path:
    """返回开发环境或 PyInstaller 单文件解包目录中的资源路径。"""
    candidates = [Path(__file__).resolve().parent / "assets" / name]
    bundle_dir = getattr(sys, "_MEIPASS", None)
    if bundle_dir:
        bundle_root = Path(bundle_dir)
        candidates.extend((
            bundle_root / "wechatauto" / "assets" / name,
            bundle_root / "assets" / name,
        ))
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return candidates[0]


def _auth_state_path() -> Path:
    """返回当前 Windows 用户专用的桌面端登录凭证路径。"""
    local_app_data = os.environ.get("LOCALAPPDATA")
    base = Path(local_app_data) if local_app_data else (
        Path.home() / "AppData" / "Local")
    return base / "WeChatFriendHelper" / "auth.dat"


def _save_auth_session(user: AuthUser, path: Optional[Path] = None) -> None:
    """用 Windows DPAPI 加密保存登录凭证，仅当前 Windows 用户可解密。"""
    target = path or _auth_state_path()
    payload = json.dumps({
        "version": 1,
        "token": user.token,
        "nickname": user.nickname,
        "avatar": user.avatar,
    }, ensure_ascii=False).encode("utf-8")
    encrypted = win32crypt.CryptProtectData(
        payload, "WeChatFriendHelper", AUTH_STATE_ENTROPY, None, None, 0)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(target.suffix + ".tmp")
    temporary.write_bytes(base64.b64encode(encrypted))
    temporary.replace(target)


def _load_auth_session(path: Optional[Path] = None) -> Optional[AuthUser]:
    """读取并解密当前 Windows 用户上次保存的登录凭证。"""
    target = path or _auth_state_path()
    try:
        encrypted = base64.b64decode(target.read_bytes(), validate=True)
        payload = win32crypt.CryptUnprotectData(
            encrypted, AUTH_STATE_ENTROPY, None, None, 0)[1]
        data = json.loads(payload.decode("utf-8"))
        token = str(data.get("token") or "").strip()
        nickname = str(data.get("nickname") or "").strip()
        avatar = str(data.get("avatar") or "").strip()
        if not token or not nickname:
            raise ValueError("登录凭证缺少 token 或昵称")
        return AuthUser(token=token, nickname=nickname, avatar=avatar)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        wxlog.warning("读取本地登录凭证失败：path=%s error=%r。", target, exc)
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        return None


def _clear_auth_session(path: Optional[Path] = None) -> None:
    """删除当前 Windows 用户保存的登录凭证。"""
    try:
        (path or _auth_state_path()).unlink(missing_ok=True)
    except OSError as exc:
        wxlog.warning("删除本地登录凭证失败：error=%r。", exc)


def _auth_user_from_profile(token: str, profile: dict,
                            fallback: Optional[AuthUser] = None) -> AuthUser:
    """从后台当前用户资料构造登录用户，并兼容若依常见字段名。"""
    nickname = str(profile.get("nickName") or profile.get("nickname")
                   or profile.get("userName") or "").strip()
    avatar = str(profile.get("avatar") or profile.get("avatarUrl")
                 or profile.get("headImgUrl") or "").strip()
    if fallback is not None:
        nickname = nickname or fallback.nickname
        avatar = avatar or fallback.avatar
    if not token or not nickname:
        raise WechatAuthError("登录信息缺少 token 或用户昵称")
    return AuthUser(token=token, nickname=nickname, avatar=avatar)


def _vip_expire_text(value) -> str:
    if value in (None, "", 0):
        return "未开通"
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
        return parsed.strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return text.replace("T", " ")[:19]


def _vip_is_active(value) -> bool:
    if value in (None, "", 0):
        return False
    text = str(value).strip()
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        expires = datetime.fromisoformat(text)
        if expires.tzinfo is not None:
            expires = expires.astimezone().replace(tzinfo=None)
        return expires > datetime.now()
    except (TypeError, ValueError):
        return False


class TaskStopped(Exception):
    """用户终止了当前批量任务。"""


def _set_task_awake(active: bool, setter=None) -> bool:
    """任务运行时阻止 Windows 因空闲关闭显示器或进入睡眠。"""
    if setter is None:
        try:
            setter = ctypes.windll.kernel32.SetThreadExecutionState
            setter.argtypes = (wintypes.DWORD,)
            setter.restype = wintypes.DWORD
        except Exception:
            return False
    flags = ES_CONTINUOUS
    if active:
        flags |= ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED
    try:
        return bool(setter(flags))
    except Exception as exc:
        wxlog.warning("设置 Windows 任务唤醒状态失败：active=%s error=%r", active, exc)
        return False


def _interactive_desktop_available() -> bool:
    """判断当前是否仍是可交互桌面；锁屏安全桌面会返回 False。"""
    try:
        user32 = ctypes.windll.user32
        user32.OpenInputDesktop.argtypes = (
            wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        user32.OpenInputDesktop.restype = wintypes.HANDLE
        user32.SwitchDesktop.argtypes = (wintypes.HANDLE,)
        user32.SwitchDesktop.restype = wintypes.BOOL
        user32.CloseDesktop.argtypes = (wintypes.HANDLE,)
        user32.CloseDesktop.restype = wintypes.BOOL
        desktop = user32.OpenInputDesktop(0, False, DESKTOP_SWITCHDESKTOP)
        if not desktop:
            return False
        try:
            return bool(user32.SwitchDesktop(desktop))
        finally:
            user32.CloseDesktop(desktop)
    except Exception as exc:
        # 无法调用检测接口时不误停任务，由后续 UIA 状态继续判断。
        wxlog.debug("检测 Windows 交互桌面失败：%r", exc)
        return True


class _MousePoint(ctypes.Structure):
    """低级鼠标钩子使用的屏幕坐标。"""

    _fields_ = (("x", wintypes.LONG), ("y", wintypes.LONG))


class _MouseHookData(ctypes.Structure):
    """Windows ``MSLLHOOKSTRUCT`` 对应结构。"""

    _fields_ = (
        ("pt", _MousePoint),
        ("mouseData", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    )


class _KeyboardHookData(ctypes.Structure):
    """低级键盘钩子结构，仅识别注入标记，不记录按键内容。"""

    _fields_ = (("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD),
                ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t))


@dataclass(frozen=True)
class LoggedAccount:
    """一个已登录微信主窗口及其数据库账号。"""

    account: str
    wxid: str
    nickname: str
    hwnd: int
    pid: int

    @property
    def display(self) -> str:
        name = self.nickname or self.wxid or self.account
        return "%s  |  %s" % (name, self.wxid or self.account)


@dataclass(frozen=True)
class TaskConfig:
    """界面提交后不可变的一次任务配置。"""

    account: LoggedAccount
    message: str
    label: str
    interval_min: float
    interval_max: float
    phones: Tuple[str, ...]
    target_type: str = "PHONE"
    group_name: str = ""
    exclude_wxids: Tuple[str, ...] = ()
    group_count: int = 1
    accounts: Tuple[LoggedAccount, ...] = ()
    round_minutes: float = 0.0
    recovery_hours: Optional[float] = 8.0
    start_time: str = ""
    pause_time: str = ""
    genders: Tuple[str, ...] = ("male", "female", "unknown")
    remark_prefix: str = ""
    date_suffix: bool = False
    phone_suffix: bool = False
    keep_nickname: bool = False
    greet_enabled: bool = False
    greet_messages: Tuple[str, ...] = ()
    greet_favorites: bool = False
    greet_favorite_count: int = 1
    account_interval: float = 10.0


def parse_interval_range(interval_min: str, interval_max: str) -> Tuple[float, float]:
    """校验随机间隔范围，返回按从小到大排列的秒数。"""
    try:
        minimum = float(str(interval_min).strip())
        maximum = float(str(interval_max).strip())
    except ValueError as exc:
        raise ValueError("间隔时间范围必须是数字") from exc
    minimum = nonnegative_number(minimum, "最小间隔")
    maximum = nonnegative_number(maximum, "最大间隔")
    if minimum < 0 or maximum < 0:
        raise ValueError("间隔时间不能小于 0 秒")
    if minimum > maximum:
        raise ValueError("间隔时间最小值不能大于最大值")
    return minimum, maximum


def parse_task_values(message: str, label: str, interval_min: str,
                      interval_max: str, phone_text: str
                      ) -> Tuple[str, str, float, float, Tuple[str, ...]]:
    """校验界面配置并生成适合任务线程使用的值。"""
    label = (label or "").strip()
    minimum, maximum = parse_interval_range(interval_min, interval_max)
    phones = tuple(collect_phones([phone_text]))
    if not phones:
        raise ValueError("没有检测到有效的中国大陆手机号")
    return message or "", label, minimum, maximum, phones


def _build_record_payload(request_id: str, account: LoggedAccount, phone: str,
                          label: str, message: str, added: bool,
                          reason: str, target_type: str = "PHONE",
                          target_wxid: str = "", target_name: str = "",
                          group_name: str = "") -> Dict[str, object]:
    """构造好友申请记录，附带本次实际执行的微信账号资料。"""
    return {
        "requestId": request_id,
        "wxid": account.wxid,
        "wx_nick": account.nickname,
        "phone": phone,
        "targetType": target_type,
        "targetWxid": target_wxid or None,
        "targetName": target_name or None,
        "groupName": group_name or None,
        "tag": label,
        "applyMessage": message,
        "sendStatus": 1 if added else 0,
        "exceptionInfo": "" if added else str(reason)[:1000],
    }


def parse_excluded_wxids(text: str) -> Tuple[str, ...]:
    """解析可选的群成员 wxid 排除列表。"""
    values = re.split(r"[,，;；\s]+", text or "")
    return tuple(dict.fromkeys(value.strip() for value in values if value.strip()))


def filter_group_names(names: List[str], query: str) -> List[str]:
    """只按可见群名子串匹配；不把内部群 wxid 当作搜索候选。"""
    query = (query or "").strip().casefold()
    display_names = [name for name in names
                     if name and "@chatroom" not in name.casefold()]
    if not query:
        return display_names
    return [name for name in display_names if query in name.casefold()]


def resolve_group_name(names: List[str], query: str) -> str:
    """将用户输入的群名或唯一模糊匹配解析为群显示名称。"""
    query = (query or "").strip()
    if not query:
        raise ValueError("请输入微信群名称")
    display_names = filter_group_names(names, "")
    exact = [name for name in display_names if name == query]
    if len(exact) == 1:
        return exact[0]
    matches = filter_group_names(display_names, query)
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise ValueError("没有找到匹配的微信群：%s" % query)
    raise ValueError("群名称匹配到多个群，请输入更完整的名称：%s" %
                     "、".join(matches[:5]))


def prepare_group_targets(groups: List[dict], group_name: str,
                          exclude_wxids: Tuple[str, ...], self_wxid: str,
                          completed_wxids: Tuple[str, ...] = ()):
    """按精确群名生成可处理成员；重名显示名称会剔除以免选错人。"""
    matches = [group for group in groups if (group.get("name") or "") == group_name]
    if len(matches) != 1:
        raise ValueError("找不到唯一的微信群：%s" % group_name)
    excluded = set(exclude_wxids) | {self_wxid}
    completed = set(completed_wxids)
    candidates = []
    for member in matches[0].get("members", []):
        wxid = (member.get("username") or "").strip()
        display = (member.get("remark") or member.get("nick_name") or wxid).strip()
        if wxid and display:
            candidates.append({"wxid": wxid, "name": display})
    counts = {}
    for item in candidates:
        counts[item["name"]] = counts.get(item["name"], 0) + 1
    return [item for item in candidates
            if counts[item["name"]] == 1 and item["wxid"] not in excluded
            and item["wxid"] not in completed]


def _process_accounts(pid: int, db_root: Path) -> Set[str]:
    """读取微信进程当前实际打开的账号数据库目录。"""
    accounts = set()
    for item in psutil.Process(pid).open_files():
        try:
            parts = Path(item.path).resolve().relative_to(db_root).parts
        except ValueError:
            continue
        if len(parts) >= 3 and parts[1].lower() == "db_storage":
            accounts.add(parts[0])
    return accounts


def _account_for_process(pid: int, db_root: Path,
                         account_names: Set[str]) -> Optional[str]:
    """按微信进程内的 wxid 把主窗口绑定到账号目录。

    ``psutil.Process.open_files()`` 在部分 Windows 权限配置下会返回
    ``AccessDenied``，但微信自身的配置对象仍可读出当前进程 wxid。优先使用
    这个进程级标识，避免把多个微信窗口错误地判成“没有登录账号”。
    """
    identity_account = _account_for_process_identity(pid, db_root, account_names)
    if identity_account:
        return identity_account
    return _account_for_process_start(pid, db_root, account_names)


def _account_for_process_identity(pid: int, db_root: Path,
                                  account_names: Set[str]) -> Optional[str]:
    """通过进程内 wxid 或已打开文件确认账号，不使用时间推断。"""
    try:
        from wechatauto.db import extract_master_key_from_cfg
        extracted = extract_master_key_from_cfg(pid)
        wxid = (extracted[2] if extracted else "") or ""
    except Exception:
        wxid = ""
    wxid = wxid.strip()
    if wxid:
        exact = [name for name in account_names
                 if name == wxid or name.startswith(wxid + "_")]
        if exact:
            return sorted(exact)[0]
    if db_root is None:
        accounts = set()
    else:
        try:
            accounts = _process_accounts(pid, db_root)
        except (psutil.Error, OSError):
            accounts = set()
    return sorted(accounts)[0] if len(accounts) == 1 else None


def _is_wechat_main_window(title: str, class_name: str) -> bool:
    """按精确标题和 Qt 主窗类名识别微信窗口，不依赖当前显示/最小化状态。"""
    return (title.strip() in ("微信", "Weixin")
            and class_name.startswith("Qt51514QWindowIcon"))


def _account_for_process_start(pid: int, db_root: Path,
                               account_names: Set[str],
                               max_delta: float = 180.0) -> Optional[str]:
    """按微信进程启动时间匹配本次登录对应的账号目录。

    微信 4.x 每次登录实例启动后会更新对应账号根目录的时间；两者通常相差几十秒。
    这条路径不读取进程内存和文件句柄，可在微信与桌面端权限级别不一致时工作。
    只有唯一的最近候选才接受，避免把窗口绑定到历史账号。
    """
    if db_root is None:
        return None
    try:
        started = float(psutil.Process(pid).create_time())
    except (psutil.Error, OSError, ValueError):
        return None
    matches = []
    for account in account_names:
        try:
            delta = abs((db_root / account).stat().st_mtime - started)
        except OSError:
            continue
        if delta <= max_delta:
            matches.append((delta, account))
    matches.sort()
    if not matches:
        return None
    if len(matches) > 1 and matches[1][0] - matches[0][0] < 5.0:
        return None
    return matches[0][1]


def _assign_accounts_by_session_order(
        pids: List[int], db_root: Path, account_names: Set[str],
        max_delta: float = 180.0) -> Dict[int, str]:
    """按登录先后全局分配账号目录，保证一个目录只绑定一个微信进程。"""
    if db_root is None or not pids or not account_names:
        return {}
    processes = []
    for pid in set(pids):
        try:
            processes.append((float(psutil.Process(pid).create_time()), pid))
        except (psutil.Error, OSError, ValueError):
            continue
    processes.sort()
    accounts = []
    for account in account_names:
        try:
            modified = float((db_root / account).stat().st_mtime)
        except OSError:
            continue
        if any(abs(modified - started) <= max_delta for started, _pid in processes):
            accounts.append((modified, account))
    accounts.sort()
    if not processes or len(accounts) < len(processes):
        return {}

    # 动态规划从时间有序的账号目录中选择等量子集，使总时间差最小。
    process_count = len(processes)
    account_count = len(accounts)
    infinity = float("inf")
    costs = [[infinity] * (account_count + 1)
             for _ in range(process_count + 1)]
    choices = [[False] * (account_count + 1)
               for _ in range(process_count + 1)]
    for column in range(account_count + 1):
        costs[0][column] = 0.0
    for row in range(1, process_count + 1):
        for column in range(1, account_count + 1):
            skipped = costs[row][column - 1]
            paired = costs[row - 1][column - 1]
            if paired != infinity:
                delta = abs(processes[row - 1][0] - accounts[column - 1][0])
                paired = paired + delta if delta <= max_delta else infinity
            if paired < skipped:
                costs[row][column] = paired
                choices[row][column] = True
            else:
                costs[row][column] = skipped
    if costs[process_count][account_count] == infinity:
        return {}

    result = {}
    row, column = process_count, account_count
    while row > 0 and column > 0:
        if choices[row][column]:
            started, pid = processes[row - 1]
            modified, account = accounts[column - 1]
            if abs(modified - started) > max_delta:
                return {}
            result[pid] = account
            row -= 1
        column -= 1
    if len(result) != process_count:
        return {}
    wxlog.info(
        "微信账号全局时间绑定：%s。",
        ", ".join(
            "PID=%s -> %s" % (pid, result[pid])
            for _started, pid in processes))
    return result


def _preferred_main_windows(
        windows: List[Tuple[int, int, int, str, str, bool]],
) -> List[Tuple[int, int, int, str, str, bool]]:
    """同一微信 PID 只保留最像真实主窗口的一个句柄。"""
    selected: Dict[int, Tuple[int, int, int, str, str, bool]] = {}
    for item in windows:
        hwnd, pid, area, title, _cls, visible = item
        current = selected.get(pid)
        score = (title == "微信", visible, area, -hwnd)
        if current is None:
            selected[pid] = item
            continue
        old_score = (current[3] == "微信", current[5], current[2], -current[0])
        if score > old_score:
            selected[pid] = item
    return sorted(selected.values(), key=lambda item: (item[3], item[1]))


def _cached_self_info(account: str, cache_root: Optional[Path] = None) -> dict:
    """从已有解密缓存快速读取本人昵称，不在启动扫描中触发密钥扫描。"""
    wxid = account.rsplit("_", 1)[0]
    base = cache_root or (Path(tempfile.gettempdir()) / "wechatauto_db")
    db_path = base / account / "contact__contact.db"
    if not db_path.is_file():
        return {"username": wxid, "nick_name": ""}
    connection = None
    try:
        uri = db_path.resolve().as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=0.2)
        row = connection.execute(
            "SELECT username, nick_name FROM contact WHERE username=? LIMIT 1",
            (wxid,),
        ).fetchone()
        if row:
            return {"username": row[0] or wxid, "nick_name": row[1] or ""}
    except (OSError, sqlite3.Error):
        pass
    finally:
        if connection is not None:
            connection.close()
    return {"username": wxid, "nick_name": ""}


def _nickname_cache_path() -> Path:
    """返回跨重启保留的微信账号昵称缓存路径。"""
    local_app_data = os.environ.get("LOCALAPPDATA")
    base = Path(local_app_data) if local_app_data else (
        Path.home() / "AppData" / "Local")
    return base / "WeChatFriendHelper" / "wechat_accounts.json"


def _load_nickname_cache(path: Optional[Path] = None) -> Dict[str, str]:
    target = path or _nickname_cache_path()
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    accounts = payload.get("accounts", payload) if isinstance(payload, dict) else {}
    if not isinstance(accounts, dict):
        return {}
    return {str(key): str(value).strip() for key, value in accounts.items()
            if str(key).strip() and str(value).strip()}


def _save_nickname_cache(values: Dict[str, str],
                         path: Optional[Path] = None) -> None:
    target = path or _nickname_cache_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(target.suffix + ".tmp")
    temporary.write_text(
        json.dumps({"version": 1, "accounts": values},
                   ensure_ascii=False, indent=2),
        encoding="utf-8")
    os.replace(temporary, target)


def _remember_account_nickname(account: str, nickname: str,
                               path: Optional[Path] = None) -> None:
    nickname = (nickname or "").strip()
    if not account or not nickname:
        return
    values = _load_nickname_cache(path)
    if values.get(account) == nickname:
        return
    values[account] = nickname
    try:
        _save_nickname_cache(values, path)
    except OSError as exc:
        wxlog.debug("保存微信昵称缓存失败：account=%s error=%r", account, exc)


def enrich_account_nickname(account: LoggedAccount,
                            db_dir: Optional[str] = None) -> LoggedAccount:
    """后台解密联系人库补全昵称；失败时保留原账号信息。"""
    if account.nickname:
        _remember_account_nickname(account.account, account.nickname)
        return account
    started = time.monotonic()
    try:
        reader = WeChatDB(db_dir=db_dir, account=account.account)
        if reader.account != account.account:
            wxlog.warning(
                "微信昵称读取切换到了其它账号目录，已忽略：expected=%s actual=%s。",
                account.account, reader.account)
            return account
        info = reader.get_self_info()
        username = str(info.get("username") or "").strip()
        nickname = str(info.get("nick_name") or "").strip()
        if username and account.wxid and username != account.wxid:
            wxlog.warning(
                "微信昵称读取到的 wxid 不匹配，已忽略：account=%s expected=%s actual=%s。",
                account.account, account.wxid, username)
            return account
        if not nickname:
            wxlog.warning(
                "微信联系人库已读取，但本人昵称为空：account=%s wxid=%s。",
                account.account, account.wxid)
            return account
        _remember_account_nickname(account.account, nickname)
        wxlog.info(
            "微信昵称补读成功：nickname=%r wxid=%s account=%s，耗时 %.1f 秒。",
            nickname, account.wxid, account.account, time.monotonic() - started)
        return replace(account, nickname=nickname)
    except Exception as exc:
        wxlog.warning(
            "微信昵称补读失败：wxid=%s account=%s error=%r。",
            account.wxid, account.account, exc)
        return account


def discover_logged_accounts() -> List[LoggedAccount]:
    """枚举已登录微信主窗口，并读取每个窗口对应的昵称。"""
    db_dir = auto_detect_db_dir()
    if not db_dir:
        return []
    root = Path(db_dir).resolve()
    pid_accounts: Dict[int, Set[str]] = {}
    try:
        account_names = {
            item.name for item in root.iterdir()
            if item.is_dir() and (item / "db_storage").is_dir()
        }
    except OSError:
        account_names = set()
    windows: List[Tuple[int, int, int, str, str, bool]] = []

    def accounts_for(pid: int) -> Set[str]:
        if pid not in pid_accounts:
            try:
                pid_accounts[pid] = _process_accounts(pid, root)
            except (psutil.Error, OSError):
                pid_accounts[pid] = set()
        return pid_accounts[pid]

    def collect(hwnd, _extra):
        title = (win32gui.GetWindowText(hwnd) or "").strip()
        cls = win32gui.GetClassName(hwnd) or ""
        # 重启后微信可能把主窗留在隐藏/最小化状态；这时 IsWindowVisible 及窗口
        # 矩形尺寸不能代表登录状态。用主窗类名、精确标题和进程 wxid 绑定账号。
        if not _is_wechat_main_window(title, cls):
            return True
        _tid, pid = win32process.GetWindowThreadProcessId(hwnd)
        try:
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
            area = max(0, right - left) * max(0, bottom - top)
        except Exception:
            area = 0
        windows.append((int(hwnd), int(pid), area, title, cls,
                        bool(win32gui.IsWindowVisible(hwnd))))
        return True

    win32gui.EnumWindows(collect, None)
    raw_window_count = len(windows)
    windows = _preferred_main_windows(windows)
    direct_assignments: Dict[int, str] = {}
    directly_used: Set[str] = set()
    for _hwnd, pid, _area, _title, _cls, _visible in windows:
        candidates = accounts_for(pid) & account_names
        if len(candidates) == 1:
            account = next(iter(candidates))
            if account not in directly_used:
                direct_assignments[pid] = account
                directly_used.add(account)
    for _hwnd, pid, _area, _title, _cls, _visible in windows:
        if pid in direct_assignments:
            continue
        account = _account_for_process_identity(
            pid, root, account_names - directly_used)
        if account and account not in directly_used:
            direct_assignments[pid] = account
            directly_used.add(account)
    unresolved_pids = [
        item[1] for item in windows if item[1] not in direct_assignments]
    time_assignments = _assign_accounts_by_session_order(
        unresolved_pids, root, account_names - directly_used)
    found: Dict[str, LoggedAccount] = {}
    used_accounts: Set[str] = set()
    wxlog.info("微信账号扫描：原始候选 %d 个，按 PID 合并后 %d 个，账号目录 %s。",
               raw_window_count, len(windows), root)
    for hwnd, pid, _area, title, cls, _visible in windows:
        account = direct_assignments.get(pid) or time_assignments.get(pid)
        if account in used_accounts:
            account = None
        if not account:
            account = _account_for_process_identity(
                pid, root, account_names - used_accounts)
        if not account:
            # 保留旧的多账号枚举作为最后兜底；只有进程级 wxid 和文件句柄都不可读
            # 时才会走到这里，避免把一个窗口绑定到多个历史账号目录。
            candidates = accounts_for(pid) - used_accounts
        else:
            candidates = {account}
        if not candidates:
            wxlog.warning(
                "微信窗口未能绑定账号：PID=%s HWND=0x%x title=%r class=%s。",
                pid, hwnd, title, cls)
        for account in candidates:
            if account in found:
                continue
            wxid = account.rsplit("_", 1)[0]
            nickname = ""
            info = _cached_self_info(account)
            wxid = info.get("username") or wxid
            nickname = (info.get("nick_name") or
                        _load_nickname_cache().get(account, ""))
            if info.get("nick_name"):
                _remember_account_nickname(account, info.get("nick_name"))
            found[account] = LoggedAccount(
                account=account, wxid=wxid, nickname=nickname,
                hwnd=hwnd, pid=pid)
            used_accounts.add(account)
            try:
                module = WeChatUIA._weixin_dll_module(pid)
                dll_path = module[2] if module else "<not found>"
            except Exception as exc:
                dll_path = "<lookup failed: %s>" % type(exc).__name__
            wxlog.info(
                "微信窗口已绑定：nickname=%r wxid=%s account=%s PID=%s "
                "HWND=0x%x title=%r class=%s DLL=%s。",
                nickname, wxid, account, pid, hwnd, title, cls, dll_path)
    return sorted(found.values(), key=lambda item: (item.nickname, item.wxid))


def _resolve_current_account(selected: LoggedAccount,
                             current: List[LoggedAccount]) -> LoggedAccount:
    """用稳定账号标识重绑当前运行实例，不沿用扫描时的 PID/HWND。"""
    exact = [item for item in current if item.account == selected.account]
    matches = exact or [item for item in current
                        if selected.wxid and item.wxid == selected.wxid]
    unique = {(item.account, item.pid, item.hwnd): item for item in matches}
    matches = list(unique.values())
    same_window = next((
        item for item in matches
        if item.pid == selected.pid and item.hwnd == selected.hwnd
    ), None)
    if same_window is not None:
        return same_window
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise RuntimeError(
            "所选微信账号当前没有对应的登录窗口，请确认微信已登录后刷新账号列表")
    bindings = ", ".join("PID=%s HWND=0x%x" % (item.pid, item.hwnd)
                          for item in matches)
    raise RuntimeError(
        "所选微信账号匹配到多个微信实例（%s），为避免操作错账号，请关闭重复实例后刷新。"
        % bindings)


def _is_live_account_window(account: LoggedAccount) -> bool:
    """确认 HWND 仍存在且仍属于扫描时匹配到的微信进程。"""
    try:
        if not win32gui.IsWindow(account.hwnd):
            return False
        _tid, current_pid = win32process.GetWindowThreadProcessId(account.hwnd)
        title = (win32gui.GetWindowText(account.hwnd) or "").strip()
        cls = win32gui.GetClassName(account.hwnd) or ""
        valid = (int(current_pid) == int(account.pid)
                 and _is_wechat_main_window(title, cls))
        if not valid:
            wxlog.warning(
                "微信窗口绑定已过期：account=%s expected_PID=%s actual_PID=%s "
                "HWND=0x%x title=%r class=%s。",
                account.account, account.pid, current_pid, account.hwnd, title, cls)
        return valid
    except Exception as exc:
        wxlog.warning("校验微信窗口绑定失败：account=%s HWND=0x%x error=%r。",
                      account.account, account.hwnd, exc)
        return False


def _ensure_account_uia(uia: WeChatUIA, account: LoggedAccount,
                        timeout: float = 8.0) -> bool:
    """Materialize UIA for the selected instance, retrying after foregrounding it."""
    if uia.ensure_materialized(timeout=timeout):
        return True

    foregrounded = False
    try:
        foregrounded = bool(uia._force_foreground(account.hwnd))
    except Exception as exc:
        wxlog.warning("置前微信窗口失败：PID=%s HWND=0x%x error=%r。",
                      account.pid, account.hwnd, exc)
    wxlog.warning(
        "首次 UIA 激活失败，执行置前并强制重试：PID=%s HWND=0x%x foreground=%s。",
        account.pid, account.hwnd, foregrounded)
    if uia.ensure_materialized(timeout=timeout, force=True):
        wxlog.info("置前后 UIA 控件树激活成功：PID=%s HWND=0x%x。",
                   account.pid, account.hwnd)
        return True

    try:
        layout = uia.describe_layout()
    except Exception as exc:
        layout = {"diagnostic_error": repr(exc)}
    wxlog.error(
        "UIA 激活重试仍失败：account=%s nickname=%r PID=%s HWND=0x%x "
        "foreground=%s layout=%r。",
        account.account, account.nickname, account.pid, account.hwnd,
        foregrounded, layout)
    return False


class TaskController:
    """在线程之间协调运行、暂停、继续和停止。"""

    def __init__(self):
        self._run = threading.Event()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._active = False
        self.on_checkpoint = None

    def activate(self) -> None:
        with self._lock:
            self._active = True
            self._stop.clear()
            self._run.set()

    def pause(self) -> bool:
        with self._lock:
            if not self._active or self._stop.is_set() or not self._run.is_set():
                return False
            self._run.clear()
            return True

    def resume(self) -> bool:
        with self._lock:
            if not self._active or self._stop.is_set() or self._run.is_set():
                return False
            self._run.set()
            return True

    def stop(self) -> None:
        self._stop.set()
        self._run.set()

    def finish(self) -> None:
        with self._lock:
            self._active = False
            self._run.set()

    def checkpoint(self) -> None:
        """在每次界面动作前阻塞暂停状态，或抛出停止信号。"""
        while not self._stop.is_set():
            if self.on_checkpoint is not None:
                self.on_checkpoint()
            if self._run.wait(0.15):
                return
        raise TaskStopped()

    @property
    def stopped(self) -> bool:
        return self._stop.is_set()

    @property
    def active(self) -> bool:
        with self._lock:
            return self._active


class PhysicalInputMonitor:
    """识别人工鼠标和键盘活动，忽略脚本注入事件，不记录输入内容。"""

    WH_MOUSE_LL = 14
    WH_KEYBOARD_LL = 13
    MOUSE_MESSAGES = frozenset((0x0200, 0x0201, 0x0202, 0x0204, 0x0205,
                                0x0207, 0x0208, 0x020A, 0x020B, 0x020C, 0x020E))
    KEYBOARD_MESSAGES = frozenset((0x0100, 0x0101, 0x0104, 0x0105))
    LLKHF_INJECTED = 0x00000010
    WM_MOUSEMOVE = 0x0200
    WM_QUIT = 0x0012
    LLMHF_INJECTED = 0x00000001

    def __init__(self, on_activity: Callable[[], None]):
        self.on_activity = on_activity
        self._enabled = False
        self._armed_at = 0.0
        self._hook = None
        self._keyboard_hook = None
        self._thread_id = 0
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self.error = ""
        self._callback_ref = None
        self._keyboard_callback_ref = None
        self._user32 = None

    def start(self) -> bool:
        if self._thread and self._thread.is_alive():
            return bool(self._hook and self._keyboard_hook) and not self.error
        self._ready.clear()
        self.error = ""
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="physical-input-monitor")
        self._thread.start()
        self._ready.wait(2.0)
        return bool(self._hook and self._keyboard_hook) and not self.error

    def arm(self, delay: float = 1.0) -> None:
        self._armed_at = time.monotonic() + max(0.0, delay)
        self._enabled = True

    def disarm(self) -> None:
        self._enabled = False

    def stop(self) -> None:
        self.disarm()
        if self._thread_id and self._user32 is not None:
            self._user32.PostThreadMessageW(
                self._thread_id, self.WM_QUIT, 0, 0)

    def _run(self) -> None:
        result_type = ctypes.c_ssize_t
        callback_type = ctypes.WINFUNCTYPE(
            result_type, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32.SetWindowsHookExW.argtypes = (
            ctypes.c_int, callback_type, wintypes.HINSTANCE, wintypes.DWORD)
        user32.SetWindowsHookExW.restype = wintypes.HANDLE
        user32.CallNextHookEx.argtypes = (
            wintypes.HANDLE, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
        user32.CallNextHookEx.restype = result_type
        user32.UnhookWindowsHookEx.argtypes = (wintypes.HANDLE,)
        user32.UnhookWindowsHookEx.restype = wintypes.BOOL
        user32.PostThreadMessageW.argtypes = (
            wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        user32.PostThreadMessageW.restype = wintypes.BOOL
        kernel32.GetModuleHandleW.argtypes = (wintypes.LPCWSTR,)
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        self._user32 = user32
        self._thread_id = int(kernel32.GetCurrentThreadId())

        def callback(code, message, data_ptr):
            try:
                self._notify_input(code, message, data_ptr)
            except Exception:
                pass
            return user32.CallNextHookEx(self._hook, code, message, data_ptr)

        def keyboard_callback(code, message, data_ptr):
            try:
                self._notify_input(code, message, data_ptr, keyboard=True)
            except Exception:
                pass
            return user32.CallNextHookEx(self._keyboard_hook, code, message, data_ptr)

        self._callback_ref = callback_type(callback)
        self._keyboard_callback_ref = callback_type(keyboard_callback)
        module = kernel32.GetModuleHandleW(None)
        # 创建线程消息队列，保证就绪后立即停止也可以投递退出消息。
        msg = wintypes.MSG()
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
        try:
            self._hook = user32.SetWindowsHookExW(
                self.WH_MOUSE_LL, self._callback_ref, module, 0)
            if not self._hook:
                raise OSError("鼠标钩子安装失败（错误码 %s）" % ctypes.get_last_error())
            self._keyboard_hook = user32.SetWindowsHookExW(
                self.WH_KEYBOARD_LL, self._keyboard_callback_ref, module, 0)
            if not self._keyboard_hook:
                raise OSError("键盘钩子安装失败（错误码 %s）" % ctypes.get_last_error())
            self._ready.set()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        except Exception as exc:
            self.error = "Windows 人工鼠标和键盘监测失败：%s" % exc
        finally:
            for hook in (self._keyboard_hook, self._hook):
                if hook:
                    user32.UnhookWindowsHookEx(hook)
            self._hook = self._keyboard_hook = None
            self._thread_id = 0
            self._ready.set()

    def _notify_input(self, code, message, data_ptr, keyboard=False) -> None:
        if code < 0 or not self._enabled or time.monotonic() < self._armed_at:
            return
        messages = self.KEYBOARD_MESSAGES if keyboard else self.MOUSE_MESSAGES
        if message not in messages:
            return
        structure = _KeyboardHookData if keyboard else _MouseHookData
        data = ctypes.cast(data_ptr, ctypes.POINTER(structure)).contents
        mask = self.LLKHF_INJECTED if keyboard else self.LLMHF_INJECTED
        if not data.flags & mask:
            self.on_activity()


class ControlledPhoneAddFriendOps(PhoneAddFriendOps):
    """在每次会改变微信界面的动作前执行任务控制检查。"""

    def __init__(self, controller: TaskController, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.controller = controller

    def _click(self, *args, **kwargs):
        self.controller.checkpoint()
        return super()._click(*args, **kwargs)

    def _type_text(self, *args, **kwargs):
        self.controller.checkpoint()
        return super()._type_text(*args, **kwargs)

    def _wait_for_layout(self, seconds: float) -> None:
        deadline = time.monotonic() + max(0.0, seconds)
        while True:
            self.controller.checkpoint()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.1, remaining))

    def card_state(self, card) -> Dict:
        state = super().card_state(card)
        allowed = getattr(self, "allowed_genders", ("male", "female", "unknown"))
        if state.get("add") and state.get("ok"):
            gender = card_gender(self._names(card, 160))
            state["gender"] = gender
            if gender not in allowed:
                state.update(ok=False, added=False, reason="gender-filter：性别不在已选范围")
        return state

    def search_phone(self, *args, **kwargs):
        self.controller.checkpoint()
        return super().search_phone(*args, **kwargs)


class PhoneFriendApp:
    """手机号批量添加好友的 Tk 桌面应用。"""

    DEFAULT_MESSAGE = ""
    MAX_VISIBLE_ACCOUNTS = 4

    def __init__(self, root: tk.Tk):
        self.root = root
        self.events: queue.Queue = queue.Queue()
        self.controller = TaskController()
        self.monitor = PhysicalInputMonitor(self._physical_input_detected)
        self.monitor_ok = False
        self.accounts: Dict[str, LoggedAccount] = {}
        self.worker: Optional[threading.Thread] = None
        self._input_widgets: List[object] = []
        self.auth_client = WechatAuthClient()
        self.device_id = self.auth_client.device_id()
        self.device_activated = False
        self.device_expire_time = ""
        self.auth_user: Optional[AuthUser] = None
        self.auth_token = ""
        self.auth_avatar_photo = None
        self.remaining_points: Optional[int] = None
        self.login_attempt = 0
        self.login_cancel: Optional[threading.Event] = None
        self.auth_restore_pending = False
        self.qr_dialog: Optional[tk.Toplevel] = None
        self.qr_photo = None
        self.start_pending = False

        self.account_var = tk.StringVar()
        self.label_var = tk.StringVar(value="")
        self.interval_min_var = tk.StringVar(value="120")
        self.interval_max_var = tk.StringVar(value="180")
        self.account_interval_var = tk.StringVar(value="10")
        self.count_var = tk.StringVar(value="有效手机号：0")
        self.add_type_var = tk.StringVar(value="PHONE")
        self.group_var = tk.StringVar()
        self.group_options: Dict[str, List[str]] = {}
        self.group_data: Dict[str, List[dict]] = {}
        self.excluded_members: Dict[str, dict] = {}
        self.last_group_name = ""
        self.group_load_pending = set()
        self.status_var = tk.StringVar(value="空闲")

        self.account_checks: Dict[str, tk.BooleanVar] = {}
        self.account_buttons = []
        self.account_status_vars = {}
        self._saved_account_ids = []
        self._phone_account_ids = set()
        self._last_add_type = "PHONE"
        self.round_var = tk.StringVar(value="0")  # 兼容旧参数字段，不再创建轮间等待。
        self.recovery_enabled_var = tk.BooleanVar(value=True)
        self.recovery_hours_var = tk.StringVar(value="8")
        self.start_enabled_var = tk.BooleanVar(value=False)
        self.start_time_var = tk.StringVar(value="09:00")
        self.start_hour_var = tk.StringVar(value="09")
        self.start_minute_var = tk.StringVar(value="00")
        self.pause_enabled_var = tk.BooleanVar(value=False)
        self.pause_time_var = tk.StringVar(value="18:00")
        self.pause_hour_var = tk.StringVar(value="18")
        self.pause_minute_var = tk.StringVar(value="00")
        self.start_hour_var.trace_add("write", lambda *_: self._sync_clock_value("start"))
        self.start_minute_var.trace_add("write", lambda *_: self._sync_clock_value("start"))
        self.pause_hour_var.trace_add("write", lambda *_: self._sync_clock_value("pause"))
        self.pause_minute_var.trace_add("write", lambda *_: self._sync_clock_value("pause"))
        self.gender_vars = {key: tk.BooleanVar(value=True)
                            for key in ("male", "female", "unknown")}
        self.remark_prefix_var = tk.StringVar()
        self.date_suffix_var = tk.BooleanVar(value=False)
        self.phone_suffix_var = tk.BooleanVar(value=False)
        self.keep_nickname_var = tk.BooleanVar(value=False)
        self.greet_enabled_var = tk.BooleanVar(value=False)
        self.greet_favorites_var = tk.BooleanVar(value=False)
        self.greet_favorite_count_var = tk.StringVar(value="1")
        self.greet_messages = ["", "", ""]
        self.remark_example_var = tk.StringVar()
        self.account_summary_var = tk.StringVar(value="尚未读取账号")
        self.current_account_var = tk.StringVar(value="当前执行账号：—")
        self.save_status_var = tk.StringVar(value="")
        self._schedule_pause_at = None
        self._account_cooldowns = {}
        self._scheduled_resume_at = None
        self._input_idle_since = None
        self._input_resume_pending = False
        self._inputs_enabled = True
        self._build_ui()
        self._restore_parameters()
        self.remark_prefix_var.trace_add("write", self._update_remark_example)
        self.date_suffix_var.trace_add("write", self._on_date_suffix_change)
        self.phone_suffix_var.trace_add("write", self._on_phone_suffix_change)
        self.keep_nickname_var.trace_add("write", self._update_remark_example)
        self.greet_enabled_var.trace_add("write", self._on_greeting_change)
        self._on_greeting_change()
        self._update_remark_example()
        self.group_var.trace_add("write", self._on_group_changed)
        self._refresh_start_state()
        self.root.protocol("WM_DELETE_WINDOW", self._close)
        self.root.after(100, self._poll_events)
        self.root.after(200, self._start_monitor)
        self.root.after(250, self.refresh_accounts)
        self.root.after(300, self._check_device_activation)

    def _apply_window_icon(self) -> None:
        """窗口创建后设置 Tk 图标及 Windows 标题栏的大、小图标。"""
        try:
            icon_path = _asset_path("app_icon.ico")
            # 某些 PyInstaller/Tk 组合不接受临时解包目录中的 iconbitmap，
            # 该调用失败时仍继续使用 Win32 WM_SETICON 设置真实标题栏图标。
            try:
                self.root.iconbitmap(default=str(icon_path))
            except tk.TclError as exc:
                wxlog.debug("Tk iconbitmap 设置失败，继续使用 Win32 图标：%s", exc)
            if self._window_icon_image is not None:
                try:
                    self.root.iconphoto(True, self._window_icon_image)
                except tk.TclError as exc:
                    wxlog.debug("Tk iconphoto 设置失败，继续使用 Win32 图标：%s", exc)
            self.root.update_idletasks()

            image_icon = 1
            load_from_file = 0x0010
            wm_seticon = 0x0080
            icon_small, icon_big = 0, 1
            user32 = ctypes.windll.user32
            user32.LoadImageW.argtypes = (
                wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
                ctypes.c_int, ctypes.c_int, wintypes.UINT)
            user32.LoadImageW.restype = wintypes.HANDLE

            handles = getattr(self, "_native_icon_handles", None)
            if handles:
                small_handle, big_handle = handles
            else:
                small_handle = user32.LoadImageW(
                    None, str(icon_path), image_icon, 16, 16, load_from_file)
                big_handle = user32.LoadImageW(
                    None, str(icon_path), image_icon, 32, 32, load_from_file)
                if not small_handle or not big_handle:
                    raise OSError("无法从 app_icon.ico 加载标题栏图标")
                self._native_icon_handles = (small_handle, big_handle)

            # winfo_id() 在部分 Tk 版本中返回内容区子窗口。除向上查找父
            # 窗口外，再枚举当前进程的顶层窗口，确保 WM_SETICON 发给真正
            # 带标题栏的 HWND。该方式不依赖分辨率、窗口尺寸或进程号固定值。
            targets = set()
            hwnd = int(self.root.winfo_id())
            while hwnd:
                targets.add(hwnd)
                hwnd = int(user32.GetParent(hwnd) or 0)

            current_pid = os.getpid()

            def collect_window(candidate, _extra):
                try:
                    _thread_id, process_id = win32process.GetWindowThreadProcessId(candidate)
                    if process_id == current_pid:
                        targets.add(int(candidate))
                except OSError:
                    pass
                return True

            win32gui.EnumWindows(collect_window, None)
            for target in targets:
                win32gui.SendMessage(target, wm_seticon, icon_small, int(small_handle))
                win32gui.SendMessage(target, wm_seticon, icon_big, int(big_handle))
            wxlog.debug("已设置窗口标题栏图标：PID=%s HWND=%s", current_pid,
                        ",".join(hex(item) for item in sorted(targets)))
        except (OSError, ValueError, TypeError, tk.TclError) as exc:
            wxlog.warning("设置窗口标题栏图标失败：%s", exc)

    def _build_ui(self) -> None:
        self.root.title("微信好友批量添加 %s" % DESKTOP_VERSION)
        logo_path = _asset_path("app_logo.png")
        icon_path = _asset_path("app_icon.ico")
        self._window_icon_image = None
        self._header_logo_image = None
        try:
            with Image.open(logo_path) as source_logo:
                logo_image = source_logo.convert("RGBA")
                window_icon = logo_image.resize((64, 64), Image.Resampling.LANCZOS)
                header_logo = logo_image.resize((38, 38), Image.Resampling.LANCZOS)
            self._window_icon_image = ImageTk.PhotoImage(window_icon)
            self._header_logo_image = ImageTk.PhotoImage(header_logo)
        except (OSError, ValueError, tk.TclError) as exc:
            wxlog.warning("加载应用 Logo 失败：%s", exc)
        try:
            self.root.iconbitmap(default=str(icon_path))
        except tk.TclError as exc:
            wxlog.debug("初次设置 Tk iconbitmap 失败：%s", exc)
        if self._window_icon_image is not None:
            try:
                self.root.iconphoto(True, self._window_icon_image)
            except tk.TclError as exc:
                wxlog.debug("初次设置 Tk iconphoto 失败：%s", exc)
        # 等 HWND 完成创建后重复应用，兼容 PyInstaller 单文件父子进程。
        self.root.after_idle(self._apply_window_icon)
        self.root.after(500, self._apply_window_icon)
        self.root.after(1500, self._apply_window_icon)
        self.root.geometry("1080x800")
        self.root.minsize(1080, 800)
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure("TFrame", background="#f3f5f7")
        style.configure("TLabel", background="#f3f5f7", font=("Microsoft YaHei UI", 9))
        style.configure("TLabelframe", background="#f3f5f7")
        style.configure("TLabelframe.Label", background="#f3f5f7", font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("Header.TLabel", font=("Microsoft YaHei UI", 12, "bold"))
        style.configure("Muted.TLabel", foreground="#6b7280", font=("Microsoft YaHei UI", 9))
        # 用绘制的对号替换部分 Windows 主题显示成 X 的默认复选框标记。
        checkbox_images = []
        for checked, disabled in ((False, False), (True, False), (False, True), (True, True)):
            color = "#aeb6c2" if disabled else ("#149454" if checked else "#ffffff")
            image = Image.new("RGBA", (16, 16), (0, 0, 0, 0))
            draw = ImageDraw.Draw(image)
            draw.rounded_rectangle((1, 1, 14, 14), radius=2,
                                   fill=color, outline="#9aa3af" if not checked or disabled else "#149454")
            if checked:
                draw.line((4, 8, 7, 11, 12, 5), fill="#ffffff" if not disabled else "#f8fafc",
                          width=2, joint="curve")
            checkbox_images.append(ImageTk.PhotoImage(image))
        unchecked, checked, unchecked_disabled, checked_disabled = checkbox_images
        style.element_create("Tick.indicator", "image", unchecked,
                             ("disabled", "selected", checked_disabled),
                             ("selected", checked), ("disabled", unchecked_disabled))
        style.layout("Tick.TCheckbutton", [
            ("Checkbutton.padding", {"sticky": "nswe", "children": [
                ("Tick.indicator", {"side": "left", "sticky": ""}),
                ("Checkbutton.focus", {"side": "left", "sticky": "w", "children": [
                    ("Checkbutton.label", {"sticky": "nswe"})]})]})])
        self._checkbox_images = checkbox_images
        style.configure("Tick.TCheckbutton", font=("Microsoft YaHei UI", 9))
        style.configure("TRadiobutton", font=("Microsoft YaHei UI", 9))
        style.configure("TEntry", padding=3)
        style.configure("TSpinbox", padding=3)
        style.configure("TCombobox", padding=3)
        style.map("Clock.TCombobox",
                   fieldbackground=[("disabled", "#e2e6eb"), ("readonly", "#ffffff")],
                   foreground=[("disabled", "#697386"), ("readonly", "#202938")],
                   arrowcolor=[("disabled", "#687385"), ("readonly", "#344054")])
        self.root.configure(bg="#f3f5f7")
        outer = ttk.Frame(self.root, padding=6)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(3, weight=1)
        header = ttk.Frame(outer)
        header.grid(row=0, column=0, sticky="ew", pady=(0, 7))
        header.columnconfigure(0, weight=1)
        brand = ttk.Frame(header)
        brand.grid(row=0, column=0, sticky="w")
        if self._header_logo_image is not None:
            ttk.Label(brand, image=self._header_logo_image).grid(row=0, column=0, padx=(0, 8))
        ttk.Label(brand, text="微信好友批量添加", style="Header.TLabel").grid(row=0, column=1, sticky="w")
        self.update_button = tk.Button(
            brand, text="检查更新", command=self.check_for_updates,
            bg="#07a35a", fg="white", activebackground="#078f4f",
            activeforeground="white", relief="flat", padx=12, pady=4,
            cursor="hand2")
        self.update_button.grid(row=0, column=2, padx=(14, 0))
        self.support_button = tk.Button(
            brand, text="联系客服", command=self.show_customer_service,
            bg="#07a35a", fg="white", activebackground="#078f4f",
            activeforeground="white", relief="flat", padx=12, pady=4,
            cursor="hand2")
        self.support_button.grid(row=0, column=3, padx=(8, 0))
        self.support_button.grid_remove()
        auth_controls = ttk.Frame(header)
        auth_controls.grid(row=0, column=1, sticky="e")
        self.device_id_var = tk.StringVar(value="设备标识：" + self.device_id)
        self.device_status_var = tk.StringVar(value="正在检查激活状态…")
        ttk.Label(auth_controls, textvariable=self.device_id_var, style="Muted.TLabel").grid(row=0, column=0, padx=(0, 8))
        ttk.Label(auth_controls, textvariable=self.device_status_var, style="Muted.TLabel").grid(row=0, column=1, padx=(0, 8))
        self.login_button = tk.Button(auth_controls, text="激活", command=self.open_activation_dialog,
                                     bg="#07a35a", fg="white", relief="flat", padx=12, pady=4)
        self.login_button.grid(row=0, column=3)
        self.profile_button = tk.Button(auth_controls, text="", command=self.show_profile_menu,
                                       bg="#ffffff", relief="flat", padx=8, pady=4)
        self.profile_button.grid(row=0, column=1)
        self.profile_button.grid_remove()
        self.quota_var = tk.StringVar(value="剩余额度：--")
        self.quota_label = ttk.Label(auth_controls, textvariable=self.quota_var, style="Muted.TLabel")
        self.quota_label.grid(row=0, column=2, padx=(10, 0))
        self.quota_label.grid_remove()
        account_group = ttk.LabelFrame(outer, text="当前登录微信号", padding=6)
        account_group.grid(row=1, column=0, sticky="ew", pady=(0, 7))
        account_group.columnconfigure(0, weight=1)
        self.account_list_frame = ttk.Frame(account_group)
        self.account_list_frame.grid(row=0, column=0, sticky="ew")
        account_footer = ttk.Frame(account_group)
        account_footer.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        account_footer.columnconfigure(0, weight=1)
        ttk.Label(account_footer, textvariable=self.account_summary_var, style="Muted.TLabel").grid(row=0, column=0, sticky="w")
        self.refresh_button = ttk.Button(account_footer, text="刷新账号", command=self.refresh_accounts)
        self.refresh_button.grid(row=0, column=1)
        type_frame = ttk.LabelFrame(account_group, text="添加类型", padding=(15, 5))
        type_frame.grid(row=0, column=1, rowspan=2, sticky="ns", padx=(14, 0))
        self.phone_type_radio = ttk.Radiobutton(type_frame, text="手机号", value="PHONE",
                                              variable=self.add_type_var, command=self._on_add_type_change)
        self.phone_type_radio.pack(anchor="w", pady=5)
        self.group_type_radio = ttk.Radiobutton(type_frame, text="微信群", value="GROUP",
                                              variable=self.add_type_var, command=self._on_add_type_change)
        self.group_type_radio.pack(anchor="w", pady=5)
        timing = ttk.LabelFrame(outer, text="时间参数", padding=6)
        timing.grid(row=2, column=0, sticky="ew", pady=(0, 7))
        for col in range(6):
            timing.columnconfigure(col, weight=1, uniform="timing-column")
        ttk.Label(timing, text="每轮申请随机间隔（秒）").grid(row=0, column=0, sticky="w")
        interval = ttk.Frame(timing)
        interval.grid(row=1, column=0, sticky="w", padx=(0, 12), pady=(3, 0))
        interval.columnconfigure((0, 2), weight=1)
        self.interval_min_spin = ttk.Spinbox(interval, from_=0, to=86400, textvariable=self.interval_min_var, width=5)
        self.interval_min_spin.grid(row=0, column=0, sticky="ew")
        ttk.Label(interval, text="—").grid(row=0, column=1, padx=4)
        self.interval_max_spin = ttk.Spinbox(interval, from_=0, to=86400, textvariable=self.interval_max_var, width=5)
        self.interval_max_spin.grid(row=0, column=2, sticky="ew")
        ttk.Label(timing, text="每个微信号等待间隔（秒）").grid(row=0, column=1, sticky="w")
        self.account_interval_spin = ttk.Spinbox(
            timing, from_=0, to=86400, textvariable=self.account_interval_var, width=10)
        self.account_interval_spin.grid(row=1, column=1, sticky="w", padx=(0, 12), pady=(3, 0))
        self.start_time_check = ttk.Checkbutton(timing, style="Tick.TCheckbutton", text="定时启动", variable=self.start_enabled_var, command=self._update_timing_inputs)
        self.start_time_check.grid(row=0, column=2, sticky="w")
        self.start_time_entry = self._create_clock_dropdown(timing, self.start_hour_var, self.start_minute_var)
        self.start_time_entry.grid(row=1, column=2, sticky="w", padx=(0, 12), pady=(3, 0))
        self.pause_time_check = ttk.Checkbutton(timing, style="Tick.TCheckbutton", text="定时暂停", variable=self.pause_enabled_var, command=self._update_timing_inputs)
        self.pause_time_check.grid(row=0, column=3, sticky="w")
        self.pause_time_entry = self._create_clock_dropdown(timing, self.pause_hour_var, self.pause_minute_var)
        self.pause_time_entry.grid(row=1, column=3, sticky="w", padx=(0, 12), pady=(3, 0))
        self.recovery_check = ttk.Checkbutton(timing, style="Tick.TCheckbutton", text="频繁恢复（小时）", variable=self.recovery_enabled_var, command=self._update_timing_inputs)
        self.recovery_check.grid(row=0, column=4, sticky="w")
        self.recovery_spin = ttk.Spinbox(timing, from_=0.1, to=8760, increment=0.5, textvariable=self.recovery_hours_var, width=10)
        self.recovery_spin.grid(row=1, column=4, sticky="w", padx=(0, 12), pady=(3, 0))
        genders = ttk.Frame(timing)
        genders.grid(row=0, column=5, rowspan=2, sticky="w")
        ttk.Label(genders, text="性别筛选").grid(row=0, column=0, columnspan=3, sticky="w")
        self.gender_checks = []
        for col, (key, text) in enumerate((("male", "男"), ("female", "女"), ("unknown", "未知"))):
            button = ttk.Checkbutton(genders, style="Tick.TCheckbutton", text=text, variable=self.gender_vars[key])
            button.grid(row=1, column=col, sticky="w", padx=(0, 8), pady=(4, 0))
            self.gender_checks.append(button)
        columns = ttk.Frame(outer)
        columns.grid(row=3, column=0, sticky="nsew")
        columns.columnconfigure(0, weight=4)
        columns.columnconfigure(1, weight=6)
        columns.rowconfigure(0, weight=1)
        target = ttk.LabelFrame(columns, text="添加手机号", padding=6)
        target.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        target.columnconfigure(0, weight=1)
        target.rowconfigure(0, weight=1)
        self.phone_panel = ttk.Frame(target)
        self.phone_panel.grid(row=0, column=0, sticky="nsew")
        self.phone_panel.columnconfigure((0, 1), weight=1, uniform="phone-column")
        self.phone_panel.rowconfigure(1, weight=1)
        phone_head = ttk.Frame(self.phone_panel)
        phone_head.grid(row=0, column=0, columnspan=2, sticky="ew")
        phone_head.columnconfigure((0, 1), weight=1)
        self.pending_count_var = tk.StringVar(value="待处理：0")
        self.processed_count_var = tk.StringVar(value="已处理：0")
        ttk.Label(phone_head, textvariable=self.pending_count_var).grid(row=0, column=0, sticky="w")
        ttk.Label(phone_head, textvariable=self.processed_count_var).grid(row=0, column=1, sticky="w", padx=(8, 0))
        pending = ttk.Frame(self.phone_panel)
        pending.grid(row=1, column=0, sticky="nsew", pady=(6, 0))
        pending.columnconfigure(0, weight=1)
        pending.rowconfigure(0, weight=1)
        processed = ttk.Frame(self.phone_panel)
        processed.grid(row=1, column=1, sticky="nsew", padx=(8, 0), pady=(6, 0))
        processed.columnconfigure(0, weight=1)
        processed.rowconfigure(0, weight=1)
        self.phone_text = tk.Text(pending, width=15, height=10, wrap="none", relief="solid", borderwidth=1,
                                 font=("Consolas", 10), padx=6, pady=8, highlightthickness=0, undo=True)
        self.phone_text.grid(row=0, column=0, sticky="nsew")
        self.processed_phone_text = tk.Text(processed, width=15, height=10, wrap="none", relief="solid", borderwidth=1,
                                           font=("Consolas", 10), padx=6, pady=8, highlightthickness=0, undo=True)
        self.processed_phone_text.grid(row=0, column=0, sticky="nsew")
        for frame, widget in ((pending, self.phone_text), (processed, self.processed_phone_text)):
            scroll = ttk.Scrollbar(frame, orient="vertical", command=widget.yview)
            scroll.grid(row=0, column=1, sticky="ns")
            widget.configure(yscrollcommand=scroll.set)
            widget.tag_configure("phone-already-friend", foreground="#b7791f")
            widget.tag_configure("phone-sent", foreground="#08783e")
            widget.tag_configure("phone-not-found", foreground="#b42318")
            widget.tag_configure("phone-failed", foreground="#b42318")
        self.phone_status = {}
        self.phone_completed = {}
        self.phone_text.bind("<KeyRelease>", self._update_phone_count)
        self.processed_phone_text.bind("<<Modified>>", self._on_processed_phone_edit)

        self.group_panel = ttk.Frame(target)
        self.group_panel.columnconfigure(0, weight=1)
        self.group_fields = ttk.Frame(self.group_panel)
        self.group_fields.grid(row=0, column=0, sticky="ew")
        self.group_fields.columnconfigure(0, weight=3)
        self.group_fields.columnconfigure(1, weight=1)
        ttk.Label(self.group_fields, text="输入微信群名称（支持模糊匹配）").grid(
            row=0, column=0, sticky="w")
        ttk.Label(self.group_fields, text="添加人数").grid(
            row=0, column=1, sticky="w", padx=(12, 0))
        self.group_count_var = tk.StringVar(value="20")
        self.group_count_spin = ttk.Spinbox(
            self.group_fields, from_=1, to=99999, width=SMALL_SPINBOX_WIDTH,
            textvariable=self.group_count_var, justify="center")
        self.group_combo = ttk.Combobox(
            self.group_fields, textvariable=self.group_var, state="normal")
        self.group_combo.grid(row=1, column=0, sticky="ew", pady=(6, 12))
        self.group_count_spin.grid(
            row=1, column=1, sticky="ew", padx=(12, 0), pady=(6, 12))
        self.group_combo.bind("<FocusIn>", self._ensure_groups_loaded)
        self.group_combo.bind("<KeyRelease>", self._filter_group_options)
        ttk.Label(self.group_panel, text="排除列表（微信号 / 昵称）").grid(
            row=1, column=0, sticky="w", pady=(0, 0))
        exclude_row = ttk.Frame(self.group_panel)
        exclude_row.grid(row=2, column=0, sticky="nsew", pady=(6, 0))
        exclude_row.columnconfigure(0, weight=1)
        exclude_row.rowconfigure(0, weight=1)
        self.group_panel.rowconfigure(2, weight=1)
        self.exclude_listbox = tk.Listbox(
            exclude_row, height=4, selectmode="extended", activestyle="none",
            relief="solid", borderwidth=1, font=("Consolas", 9),
            highlightthickness=0, exportselection=False)
        self.exclude_listbox.grid(row=0, column=0, sticky="nsew")
        exclude_scroll = ttk.Scrollbar(
            exclude_row, orient="vertical", command=self.exclude_listbox.yview)
        exclude_scroll.grid(row=0, column=1, sticky="ns")
        self.exclude_listbox.configure(yscrollcommand=exclude_scroll.set)
        exclude_actions = ttk.Frame(exclude_row)
        exclude_actions.grid(row=0, column=2, sticky="ns", padx=(8, 0))
        exclude_actions.rowconfigure(0, weight=1)
        exclude_actions.rowconfigure(3, weight=1)
        self.exclude_members_button = ttk.Button(
            exclude_actions, text="添加", command=self._open_exclude_dialog)
        self.exclude_members_button.grid(row=1, column=0, sticky="ew")
        self.remove_excluded_button = ttk.Button(
            exclude_actions, text="移除", command=self._remove_excluded_members)
        self.remove_excluded_button.grid(row=2, column=0, sticky="ew", pady=(6, 0))



        right = ttk.Frame(columns)
        right.grid(row=0, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)
        right.rowconfigure(1, weight=1)
        request = ttk.LabelFrame(right, text="申请与备注", padding=6)
        request.grid(row=0, column=0, sticky="ew", pady=(0, 7))
        request.columnconfigure((0, 1), weight=1)
        ttk.Label(request, text="申请语").grid(row=0, column=0, columnspan=2, sticky="w")
        self.message_text = tk.Text(request, height=2, width=35, wrap="word", font=("Microsoft YaHei UI", 9), relief="solid", borderwidth=1, padx=6, pady=3, undo=True)
        self.message_text.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(3, 5))
        remark_row = ttk.Frame(request)
        remark_row.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(5, 0))
        ttk.Label(remark_row, text="标签").pack(side="left")
        self.label_entry = ttk.Entry(remark_row, textvariable=self.label_var, width=9)
        self.label_entry.pack(side="left", padx=(4, 8))
        ttk.Label(remark_row, text="备注前缀").pack(side="left")
        self.remark_prefix_entry = ttk.Entry(remark_row, textvariable=self.remark_prefix_var, width=9)
        self.remark_prefix_entry.pack(side="left", padx=(4, 7))
        self.keep_nickname_check = ttk.Checkbutton(
            remark_row, style="Tick.TCheckbutton", text="保留昵称", variable=self.keep_nickname_var)
        self.keep_nickname_check.pack(side="left", padx=(0, 5))
        self.date_suffix_check = ttk.Checkbutton(
            remark_row, style="Tick.TCheckbutton", text="日期后缀", variable=self.date_suffix_var)
        self.date_suffix_check.pack(side="left", padx=(0, 5))
        self.phone_suffix_check = ttk.Checkbutton(
            remark_row, style="Tick.TCheckbutton", text="手机号后缀", variable=self.phone_suffix_var)
        self.phone_suffix_check.pack(side="left", padx=(0, 5))
        self.greet_enabled_check = ttk.Checkbutton(
            remark_row, style="Tick.TCheckbutton", text="通过后打招呼",
            variable=self.greet_enabled_var)
        self.greet_enabled_check.pack(side="left", padx=(0, 4))
        self.greet_settings_button = ttk.Button(
            remark_row, text="打招呼设置", command=self.open_greeting_settings)
        self.greet_settings_button.pack(side="left")
        ttk.Label(request, textvariable=self.remark_example_var, style="Muted.TLabel").grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(4, 0))
        log = ttk.LabelFrame(right, text="运行日志", padding=6)
        log.grid(row=1, column=0, sticky="nsew")
        log.columnconfigure(0, weight=1)
        log.rowconfigure(2, weight=1)
        ttk.Label(log, textvariable=self.current_account_var).grid(row=0, column=0, sticky="w")
        ttk.Label(log, textvariable=self.status_var, style="Muted.TLabel").grid(row=1, column=0, sticky="w", pady=(3, 5))
        self.log_text = scrolledtext.ScrolledText(log, height=6, width=45, wrap="word", state="disabled", font=("Consolas", 9), relief="solid", borderwidth=1, padx=8, pady=6)
        self.log_text.grid(row=2, column=0, sticky="nsew")
        for name, color in (("info", "#202124"), ("success", "#08783e"), ("warning", "#9a6700"), ("error", "#b42318")):
            self.log_text.tag_configure(name, foreground=color)
        ttk.Label(log, textvariable=self.save_status_var, style="Muted.TLabel").grid(row=3, column=0, sticky="w", pady=(3, 0))
        controls = ttk.Frame(log)
        controls.grid(row=4, column=0, sticky="ew", pady=(7, 0))
        controls.columnconfigure(tuple(range(5)), weight=1, uniform="buttons")
        self.save_button = ttk.Button(controls, text="保存参数", command=self.save_task_parameters)
        self.start_button = tk.Button(controls, text="开始", command=self.start_task, bg="#07a35a", fg="white", relief="flat", pady=7)
        self.pause_button = ttk.Button(controls, text="暂停", command=self.pause_task, state="disabled")
        self.resume_button = ttk.Button(controls, text="继续", command=self.resume_task, state="disabled")
        self.stop_button = ttk.Button(controls, text="停止", command=self.stop_task, state="disabled")
        for col, button in enumerate((self.save_button, self.start_button, self.pause_button, self.resume_button, self.stop_button)):
            button.grid(row=0, column=col, sticky="ew", padx=(0 if col == 0 else 6, 0))
        self._input_widgets = [self.refresh_button, self.message_text, self.label_entry, self.remark_prefix_entry,
            self.keep_nickname_check, self.date_suffix_check, self.phone_suffix_check, self.greet_enabled_check, self.greet_settings_button,
            self.interval_min_spin, self.interval_max_spin, self.account_interval_spin,
            self.start_time_check, self.pause_time_check, self.recovery_check, self.phone_text, self.processed_phone_text, self.group_combo,
            self.group_count_spin, self.exclude_members_button, self.exclude_listbox, self.remove_excluded_button,
            self.phone_type_radio, self.group_type_radio, self.save_button] + self.gender_checks
        self._update_timing_inputs()

    @staticmethod
    def _create_clock_dropdown(parent, hour_var, minute_var):
        clock = ttk.Frame(parent)
        clock.columnconfigure(0, weight=1)
        clock.columnconfigure(2, weight=1)
        hour = ttk.Combobox(clock, textvariable=hour_var, width=3, style="Clock.TCombobox",
                            values=tuple("%02d" % value for value in range(24)),
                            state="readonly")
        hour.grid(row=0, column=0, sticky="ew")
        ttk.Label(clock, text="时").grid(row=0, column=1, padx=(2, 5))
        minute = ttk.Combobox(clock, textvariable=minute_var, width=3, style="Clock.TCombobox",
                              values=tuple("%02d" % value for value in range(60)),
                              state="readonly")
        minute.grid(row=0, column=2, sticky="ew")
        ttk.Label(clock, text="分").grid(row=0, column=3, padx=(2, 0))
        clock.hour_entry = hour
        clock.minute_entry = minute
        return clock

    def _sync_clock_value(self, which: str) -> None:
        if which == "start":
            hour, minute, target = self.start_hour_var, self.start_minute_var, self.start_time_var
        else:
            hour, minute, target = self.pause_hour_var, self.pause_minute_var, self.pause_time_var
        if hour.get().isdigit() and minute.get().isdigit():
            target.set("%02d:%02d" % (int(hour.get()), int(minute.get())))

    def _set_clock_value(self, which: str, value: str) -> None:
        try:
            hour, minute = value.split(":", 1)
            hour_value, minute_value = int(hour), int(minute)
            if not (0 <= hour_value < 24 and 0 <= minute_value < 60):
                raise ValueError
        except (AttributeError, ValueError):
            return
        if which == "start":
            self.start_hour_var.set("%02d" % hour_value)
            self.start_minute_var.set("%02d" % minute_value)
        else:
            self.pause_hour_var.set("%02d" % hour_value)
            self.pause_minute_var.set("%02d" % minute_value)

    def _update_timing_inputs(self) -> None:
        for frame, enabled in ((self.start_time_entry, self.start_enabled_var.get()),
                               (self.pause_time_entry, self.pause_enabled_var.get())):
            state = "readonly" if self._inputs_enabled and enabled else "disabled"
            frame.hour_entry.configure(state=state)
            frame.minute_entry.configure(state=state)
        self.recovery_spin.configure(
            state="normal" if self._inputs_enabled and self.recovery_enabled_var.get() else "disabled")

    def _update_remark_example(self, *_args) -> None:
        phone_suffix = (self.phone_suffix_var.get()
                        and self.add_type_var.get() == "PHONE")
        self.remark_example_var.set("备注示例：" + format_remark(
            "张三" if self.keep_nickname_var.get() else "", self.remark_prefix_var.get(), self.date_suffix_var.get(),
            phone_suffix=phone_suffix, phone="13800123456", raw_nickname=self.keep_nickname_var.get()))

    def _test_greeting_send(self, dialog, button, entries, favorite_var,
                            count_var) -> None:
        """按设置窗口当前内容向文件传输助手测试发送话术和收藏。"""
        if self.controller.active:
            self._queue_log("收藏测试未启动：请先停止正在运行的任务。", "warning")
            return
        selected = self._selected_account()
        if selected is None:
            self._queue_log("测试发送未启动：请先选择一个已登录的微信账号。", "warning")
            return

        messages = [entry.get("1.0", "end-1c").strip()
                    for entry in entries if entry.get("1.0", "end-1c").strip()]
        send_favorites = bool(favorite_var.get())
        try:
            favorite_count = max(1, int(str(count_var.get()).removesuffix("条")))
        except (TypeError, ValueError):
            favorite_count = 1
        favorite_count = min(favorite_count, 3) if send_favorites else 0
        if not messages and not send_favorites:
            self._queue_log("测试发送未启动：请填写至少一条话术或勾选发送收藏。", "warning")
            return

        try:
            dialog.grab_release()
            dialog.withdraw()
            button.configure(state="disabled")
        except Exception as exc:
            self._queue_log("测试发送未启动：无法暂时收起设置窗口：%s" % exc, "warning")
            return

        account_label = selected.nickname or selected.wxid or selected.account
        self._queue_log(
            "开始测试发送：账号 %s，目标文件传输助手，话术 %d 条，收藏 %d 条。" %
            (account_label, len(messages), favorite_count), "info")

        def run_test() -> None:
            level, text = "warning", "测试发送失败。"
            try:
                active = _resolve_current_account(selected, discover_logged_accounts())
                uia = WeChatUIA(hwnd=active.hwnd)
                if not _ensure_account_uia(uia, active, timeout=8.0):
                    raise RuntimeError("微信 UIA 控件树未激活")
                recipient = "文件传输助手"
                if not uia.open_chat(recipient):
                    raise RuntimeError("无法打开会话：%s" % recipient)
                current = str(uia.current_chat() or "").strip()
                if recipient not in current:
                    raise RuntimeError("当前会话与测试目标不一致：%s" % current)

                sent_messages = 0
                for index, message in enumerate(messages, start=1):
                    if not uia.send_text(message):
                        raise RuntimeError("第 %d 条话术未能确认发送" % index)
                    sent_messages += 1

                sent_favorites = 0
                if send_favorites:
                    result = uia.send_favorites(favorite_count, who=recipient)
                    failures = result.get("failed") or []
                    if failures:
                        details = "；".join(str(item.get("reason", item)) for item in failures)
                        raise RuntimeError(details)
                    sent_favorites = int(result.get("sent", 0))
                    if sent_favorites != favorite_count:
                        raise RuntimeError("收藏仅发送 %d 条，预期 %d 条" %
                                           (sent_favorites, favorite_count))
                level = "success"
                text = ("测试发送完成：已向文件传输助手发送话术 %d 条、收藏 %d 条（%s）。" %
                        (sent_messages, sent_favorites,
                         active.nickname or active.wxid or active.account))
            except Exception as exc:
                text = "测试发送失败：%s。" % exc

            def finish() -> None:
                try:
                    if dialog.winfo_exists():
                        dialog.deiconify()
                        dialog.grab_set()
                        self._center_dialog(dialog)
                    button.configure(state="normal")
                except Exception:
                    pass
                self._log(text, level)

            try:
                self.root.after(0, finish)
            except Exception:
                pass

        try:
            threading.Thread(target=run_test, name="favorite-send-test", daemon=True).start()
        except Exception as exc:
            dialog.deiconify()
            dialog.grab_set()
            button.configure(state="normal")
            self._queue_log("测试发送未启动：%s" % exc, "warning")

    def open_greeting_settings(self) -> None:
        """编辑好友通过后的问候话术和收藏发送数量。"""
        dialog = tk.Toplevel(self.root)
        dialog.title("通过后打招呼设置")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        body = ttk.Frame(dialog, padding=14)
        body.grid(row=0, column=0, sticky="nsew")
        body.columnconfigure(1, weight=1)
        favorite_var = tk.BooleanVar(value=self.greet_favorites_var.get())
        count_var = tk.StringVar(value="%s条" % self.greet_favorite_count_var.get())
        entries = []
        for row in range(3):
            ttk.Label(body, text="话术%d" % (row + 1)).grid(
                row=row, column=0, sticky="nw", padx=(0, 10), pady=4)
            entry = tk.Text(body, width=42, height=2, wrap="word",
                            font=("Microsoft YaHei UI", 9), relief="solid", borderwidth=1)
            entry.grid(row=row, column=1, sticky="ew", pady=4)
            entry.insert("1.0", self.greet_messages[row])
            entries.append(entry)
        favorite = ttk.Checkbutton(
            body, style="Tick.TCheckbutton", text="发送收藏",
            variable=favorite_var)
        favorite.grid(row=3, column=0, sticky="w", pady=(8, 4))
        favorite_count = ttk.Frame(body)
        favorite_count.grid(row=3, column=1, sticky="w", pady=(8, 4))
        ttk.Label(favorite_count, text="发送前几条").pack(side="left")
        count = ttk.Combobox(
            favorite_count, values=("1条", "2条", "3条"), width=6,
            textvariable=count_var, state="readonly")
        count.pack(side="left", padx=(8, 0))
        buttons = ttk.Frame(body)
        buttons.grid(row=4, column=0, columnspan=2, sticky="e", pady=(10, 0))
        test_button = ttk.Button(
            buttons, text="测试发送",
            command=lambda: self._test_greeting_send(
                dialog, test_button, entries, favorite_var, count_var))
        test_button.pack(side="left", padx=(0, 18))

        def save_and_close() -> None:
            self.greet_messages = [entry.get("1.0", "end-1c").strip() for entry in entries]
            self.greet_favorites_var.set(favorite_var.get())
            self.greet_favorite_count_var.set(count_var.get().removesuffix("条"))
            dialog.destroy()

        ttk.Button(buttons, text="取消", command=dialog.destroy).pack(side="right")
        ttk.Button(buttons, text="确定", command=save_and_close).pack(side="right", padx=(0, 8))
        dialog.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - dialog.winfo_reqwidth()) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - dialog.winfo_reqheight()) // 2
        dialog.geometry("+%d+%d" % (max(0, x), max(0, y)))
        dialog.grab_set()
        entries[0].focus_set()
        self.root.wait_window(dialog)

    def _on_date_suffix_change(self, *_args) -> None:
        self._update_remark_example()

    def _on_greeting_change(self, *_args) -> None:
        if self.add_type_var.get() == "PHONE" and self.greet_enabled_var.get():
            self.phone_suffix_var.set(True)
        self._update_remark_example()

    def _on_phone_suffix_change(self, *_args) -> None:
        if (self.add_type_var.get() == "PHONE" and self.greet_enabled_var.get()
                and not self.phone_suffix_var.get()):
            self.phone_suffix_var.set(True)
        self._update_remark_example()

    def _parameter_values(self) -> dict:
        return {
            "accounts": [account.account for account in self._selected_accounts()],
            "target_type": self.add_type_var.get(),
            "message": self.message_text.get("1.0", "end-1c"), "label": self.label_var.get(),
            "keep_nickname": self.keep_nickname_var.get(),
            "remark_prefix": self.remark_prefix_var.get(), "date_suffix": self.date_suffix_var.get(),
            "phone_suffix": self.phone_suffix_var.get() and self.add_type_var.get() == "PHONE",
            "greet_enabled": self.greet_enabled_var.get(),
            "greet_messages": list(self.greet_messages),
            "greet_favorites": self.greet_favorites_var.get(),
            "greet_favorite_count": self.greet_favorite_count_var.get(),
            "interval_min": self.interval_min_var.get(), "interval_max": self.interval_max_var.get(),
            "account_interval": self.account_interval_var.get(),
            "round_minutes": "0", "recovery_enabled": self.recovery_enabled_var.get(),
            "recovery_hours": self.recovery_hours_var.get(), "start_enabled": self.start_enabled_var.get(),
            "start_time": self.start_time_var.get(), "pause_enabled": self.pause_enabled_var.get(),
            "pause_time": self.pause_time_var.get(),
            "genders": [key for key, var in self.gender_vars.items() if var.get()],
            "phones": self.phone_text.get("1.0", "end-1c"), "group_name": self.group_var.get(),
            "group_count": self.group_count_var.get(), "excluded_members": self.excluded_members,
        }

    def _validated_options(self) -> dict:
        if (self.add_type_var.get() == "PHONE" and self.greet_enabled_var.get()
                and not self.phone_suffix_var.get()):
            raise ValueError("手机号添加启用通过后打招呼时，必须勾选手机号后缀")
        parse_interval_range(self.interval_min_var.get(), self.interval_max_var.get())
        genders = tuple(key for key, var in self.gender_vars.items() if var.get())
        if not genders:
            raise ValueError("请至少选择一种性别")
        start = clock_value(self.start_time_var.get()) if self.start_enabled_var.get() else ""
        pause = clock_value(self.pause_time_var.get()) if self.pause_enabled_var.get() else ""
        if start and pause and start == pause:
            raise ValueError("定时启动与定时暂停时间不能相同")
        try:
            favorite_count = int(self.greet_favorite_count_var.get().strip())
        except (ValueError, AttributeError) as exc:
            raise ValueError("收藏发送数量必须为 1 到 99 的整数") from exc
        if not 1 <= favorite_count <= 99:
            raise ValueError("收藏发送数量必须为 1 到 99 的整数")
        return {
            "accounts": tuple(self._selected_accounts()),
            "round_minutes": 0.0,
            "account_interval": nonnegative_number(self.account_interval_var.get(), "每个微信号等待间隔"),
            "recovery_hours": nonnegative_number(self.recovery_hours_var.get(), "频繁恢复时间", True)
                              if self.recovery_enabled_var.get() else None,
            "start_time": start, "pause_time": pause, "genders": genders,
            "keep_nickname": self.keep_nickname_var.get(),
            "remark_prefix": self.remark_prefix_var.get(), "date_suffix": self.date_suffix_var.get(),
            "phone_suffix": self.phone_suffix_var.get() and self.add_type_var.get() == "PHONE",
            "greet_enabled": self.greet_enabled_var.get(),
            "greet_messages": tuple(self.greet_messages),
            "greet_favorites": self.greet_favorites_var.get(),
            "greet_favorite_count": favorite_count,
        }

    def save_task_parameters(self) -> None:
        try:
            self._validated_options()
            save_parameters(self._parameter_values())
        except (OSError, ValueError, TypeError) as exc:
            messagebox.showerror("保存失败", str(exc), parent=self.root)
            return
        self.save_status_var.set("参数已保存，下次打开自动载入")
        self._log("参数已保存：%s" % parameters_path(), "success")

    def _restore_parameters(self) -> None:
        try:
            values = load_parameters()
            self._saved_account_ids = [str(x) for x in values["accounts"]]
            self._phone_account_ids = set(self._saved_account_ids)
            for key, var in (("label", self.label_var), ("interval_min", self.interval_min_var),
                             ("interval_max", self.interval_max_var), ("round_minutes", self.round_var),
                             ("account_interval", self.account_interval_var),
                             ("recovery_hours", self.recovery_hours_var), ("start_time", self.start_time_var),
                             ("pause_time", self.pause_time_var), ("remark_prefix", self.remark_prefix_var),
                             ("group_count", self.group_count_var)):
                var.set(str(values[key]))
            self._set_clock_value("start", str(values["start_time"]))
            self._set_clock_value("pause", str(values["pause_time"]))
            for key, var in (("recovery_enabled", self.recovery_enabled_var),
                             ("start_enabled", self.start_enabled_var), ("pause_enabled", self.pause_enabled_var),
                             ("date_suffix", self.date_suffix_var), ("phone_suffix", self.phone_suffix_var),
                             ("keep_nickname", self.keep_nickname_var),
                             ("greet_enabled", self.greet_enabled_var),
                             ("greet_favorites", self.greet_favorites_var)):
                var.set(values[key] is True)
            self.greet_favorite_count_var.set(str(values["greet_favorite_count"]))
            messages = values["greet_messages"]
            if isinstance(messages, (list, tuple)):
                self.greet_messages = ([str(item) for item in messages[:3]] + [""] * 3)[:3]
            else:
                self.greet_messages = ["", "", ""]
            for key, var in self.gender_vars.items():
                var.set(key in values["genders"])
            self.message_text.insert("1.0", str(values["message"]))
            self.phone_text.insert("1.0", str(values["phones"]))
            self.group_var.set(str(values["group_name"]))
            self.last_group_name = self.group_var.get().strip()
            members = values["excluded_members"]
            if isinstance(members, dict):
                self.excluded_members = {key: member for key, member in members.items()
                                         if isinstance(member, dict)}
            self._render_excluded_members()
            self.add_type_var.set("GROUP" if values["target_type"] == "GROUP" else "PHONE")
            self._last_add_type = self.add_type_var.get()
        except (OSError, ValueError, TypeError, KeyError) as exc:
            self._log("读取任务参数失败，使用默认值：%s" % exc, "warning")
        self._on_add_type_change()
        self._update_timing_inputs()

    def _visible_accounts(self) -> List[LoggedAccount]:
        return list(self.accounts.values())[:self.MAX_VISIBLE_ACCOUNTS]

    def _selected_accounts(self) -> List[LoggedAccount]:
        visible = self._visible_accounts()
        visible_ids = {account.account for account in visible}
        if self.add_type_var.get() == "GROUP":
            account = self.accounts.get(self.account_var.get())
            return [account] if account and account.account in visible_ids else []
        return [account for account in visible
                if account.account in self.account_checks and self.account_checks[account.account].get()]

    def _render_account_controls(self) -> None:
        for child in self.account_list_frame.winfo_children():
            child.destroy()
        self.account_buttons = []
        self.account_status_vars = {}
        for col in range(self.MAX_VISIBLE_ACCOUNTS):
            self.account_list_frame.columnconfigure(col, weight=1, uniform="account")
        for index, account in enumerate(self._visible_accounts()):
            card = ttk.Frame(self.account_list_frame, padding=6, relief="solid", borderwidth=1)
            card.grid(row=0, column=index, sticky="nsew", padx=(0, 7), pady=(0, 5))
            card.columnconfigure(0, weight=1)
            text = "%s\n%s" % (account.nickname or "昵称待识别", account.wxid or account.account)
            if self.add_type_var.get() == "GROUP":
                button = ttk.Radiobutton(card, text=text, value=account.display,
                                         variable=self.account_var, command=self._on_account_selected)
            else:
                selected = self.account_checks.setdefault(account.account, tk.BooleanVar(value=False))
                button = ttk.Checkbutton(card, style="Tick.TCheckbutton", text=text, variable=selected, command=self._on_account_checked)
            button.grid(row=0, column=0, sticky="w")
            button.configure(state="normal" if self._inputs_enabled else "disabled")
            self.account_buttons.append(button)
            status = tk.StringVar(value="已登录")
            self.account_status_vars[account.account] = status
            ttk.Label(card, textvariable=status, style="Muted.TLabel").grid(row=0, column=1, sticky="e", padx=(4, 0))
        self._update_account_summary()

    def _update_account_summary(self) -> None:
        selected = self._selected_accounts()
        names = " → ".join(account.nickname or account.wxid for account in selected)
        self.account_summary_var.set("%s：%s" % (
            "指定账号" if self.add_type_var.get() == "GROUP" else "已选 %d 个账号" % len(selected),
            names or "请选择账号"))

    def _on_account_checked(self) -> None:
        selected = self._selected_accounts()
        self._phone_account_ids = {account.account for account in selected}
        self.account_var.set(selected[0].display if selected else "")
        self._update_account_summary()

    def show_disclaimer(self) -> None:
        dialog = tk.Toplevel(self.root)
        dialog.title("免责声明")
        dialog.geometry("620x430")
        dialog.minsize(520, 360)
        dialog.transient(self.root)
        dialog.columnconfigure(0, weight=1)
        dialog.rowconfigure(1, weight=1)

        ttk.Label(dialog, text="使用须知", style="Header.TLabel").grid(
            row=0, column=0, sticky="w", padx=20, pady=(18, 10))
        body = scrolledtext.ScrolledText(
            dialog, wrap="word", relief="solid", borderwidth=1,
            font=("Microsoft YaHei UI", 10), padx=12, pady=10,
            highlightthickness=0)
        body.grid(row=1, column=0, sticky="nsew", padx=20)
        body.insert("1.0", DISCLAIMER_TEXT)
        body.configure(state="disabled")
        ttk.Button(dialog, text="关闭", command=dialog.destroy).grid(
            row=2, column=0, sticky="e", padx=20, pady=14)
        self._center_dialog(dialog)
        dialog.grab_set()

    def show_profile_menu(self) -> None:
        menu = tk.Menu(self.root, tearoff=False)
        menu.add_command(label="免责声明", command=self.show_disclaimer)
        menu.add_command(label="检查更新", command=self.check_for_updates)
        menu.add_separator()
        menu.add_command(label="退出登录", command=self.logout_user)
        menu.add_separator()
        menu.add_command(label="退出", command=self._close)
        x = self.profile_button.winfo_rootx()
        y = self.profile_button.winfo_rooty() + self.profile_button.winfo_height()
        try:
            menu.tk_popup(x, y)
        finally:
            menu.grab_release()

    def show_customer_service(self) -> None:
        self._load_client_settings("support")

    def check_for_updates(self) -> None:
        self._load_client_settings("update")

    def _load_client_settings(self, action: str) -> None:
        token = self.auth_token
        if action != "support" and not token:
            messagebox.showwarning("需要激活", "请先激活后再使用此功能。", parent=self.root)
            return

        def worker() -> None:
            try:
                config = self.auth_client.client_config(token if action != "support" else None)
                qr_data = b""
                if action == "support" and config.get("customerQrCode"):
                    qr_data = self.auth_client.qr_code_bytes(
                        str(config["customerQrCode"]))
                self.events.put(("client_settings", token, action, config, qr_data))
            except WechatAuthError as exc:
                self.events.put(("client_settings_error", token, action, str(exc)))

        threading.Thread(target=worker, daemon=True,
                         name="wechat-client-settings").start()

    def _handle_client_settings(self, action: str, config: Dict[str, object],
                                qr_data: bytes) -> None:
        if action == "support":
            self._show_customer_service(config, qr_data)
            return

        backend_version = str(config.get("version") or "").strip()
        if not backend_version:
            messagebox.showwarning("检查更新", "后台尚未配置桌面端当前版本。",
                                   parent=self.root)
            return
        if backend_version.casefold() == DESKTOP_VERSION.casefold():
            messagebox.showinfo("检查更新", "当前已是最新版本（%s）。" % DESKTOP_VERSION,
                                parent=self.root)
            return

        download_url = str(config.get("downloadUrl") or "").strip()
        parsed = urllib.parse.urlsplit(download_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            messagebox.showwarning(
                "发现新版本",
                "当前版本：%s\n最新版本：%s\n\n后台尚未配置有效的下载地址。" %
                (DESKTOP_VERSION, backend_version), parent=self.root)
            return
        if messagebox.askyesno(
                "发现新版本",
                "当前版本：%s\n最新版本：%s\n\n现在打开下载地址吗？" %
                (DESKTOP_VERSION, backend_version), parent=self.root):
            webbrowser.open(download_url)

    def _show_customer_service(self, config: Dict[str, object], qr_data: bytes) -> None:
        wechat_id = str(config.get("customerWechat") or "").strip()
        dialog = tk.Toplevel(self.root)
        dialog.title("联系客服")
        dialog.geometry("380x440")
        dialog.minsize(340, 380)
        dialog.resizable(False, False)
        dialog.transient(self.root)

        content = ttk.Frame(dialog, padding=20)
        content.pack(fill="both", expand=True)
        content.columnconfigure(0, weight=1)
        ttk.Label(content, text="客服微信", style="Header.TLabel").grid(
            row=0, column=0, pady=(0, 12))

        if qr_data:
            try:
                image = Image.open(io.BytesIO(qr_data)).convert("RGB")
                resampling = getattr(Image, "Resampling", Image)
                image.thumbnail((250, 250), resampling.LANCZOS)
                dialog.qr_photo = ImageTk.PhotoImage(image)
                ttk.Label(content, image=dialog.qr_photo).grid(
                    row=1, column=0, pady=(0, 12))
            except Exception:
                ttk.Label(content, text="客服二维码无法显示").grid(
                    row=1, column=0, pady=(0, 12))
        else:
            ttk.Label(content, text="暂未配置客服二维码").grid(
                row=1, column=0, pady=(8, 18))

        ttk.Label(content, text=wechat_id or "暂未配置客服微信号").grid(
            row=2, column=0, pady=(0, 10))
        copy_button = ttk.Button(content, text="复制微信号")
        copy_button.configure(command=lambda: self._copy_customer_wechat(
            dialog, wechat_id, copy_button))
        copy_button.grid(row=3, column=0, pady=(0, 8))
        if not wechat_id:
            copy_button.configure(state="disabled")
        ttk.Button(content, text="关闭", command=dialog.destroy).grid(
            row=4, column=0, pady=(4, 0))
        self._center_dialog(dialog)
        dialog.grab_set()

    def _copy_customer_wechat(self, dialog: tk.Toplevel, wechat_id: str,
                              button: ttk.Button) -> None:
        if not wechat_id:
            return
        dialog.clipboard_clear()
        dialog.clipboard_append(wechat_id)
        button.configure(text="已复制")

    def open_qr_login(self) -> None:
        if (self.auth_user is not None or self.login_cancel is not None
                or self.auth_restore_pending):
            return
        self.login_attempt += 1
        attempt = self.login_attempt
        cancel = threading.Event()
        self.login_cancel = cancel
        dialog = tk.Toplevel(self.root)
        self.qr_dialog = dialog
        dialog.title("微信扫码登录")
        dialog.geometry("380x520")
        dialog.minsize(380, 520)
        dialog.resizable(False, False)
        dialog.transient(self.root)
        dialog.protocol("WM_DELETE_WINDOW", self.cancel_qr_login)
        frame = ttk.Frame(dialog, padding=(20, 18, 20, 16))
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="微信扫码登录", style="Header.TLabel").pack(pady=(4, 8))
        self.qr_status_var = tk.StringVar(value="正在向登录服务申请二维码…")
        ttk.Label(frame, textvariable=self.qr_status_var,
                  style="Muted.TLabel").pack(pady=(0, 12))
        self.qr_image_label = ttk.Label(frame, text="二维码加载中", anchor="center")
        self.qr_image_label.pack(fill="both", expand=True, pady=(0, 10))
        ttk.Button(frame, text="取消", command=self.cancel_qr_login).pack(
            pady=(0, 0), ipadx=28, ipady=3)
        self._center_dialog(dialog)
        dialog.grab_set()
        dialog.lift()
        dialog.focus_force()
        threading.Thread(
            target=self._qr_login_worker, args=(attempt, cancel), daemon=True,
            name="wechat-qr-login").start()

    def _center_dialog(self, dialog: tk.Toplevel) -> None:
        """将弹窗定位到主应用窗口中心。"""
        try:
            self.root.update_idletasks()
            dialog.update_idletasks()
            width = dialog.winfo_width()
            height = dialog.winfo_height()
            parent_x = self.root.winfo_rootx()
            parent_y = self.root.winfo_rooty()
            parent_width = self.root.winfo_width()
            parent_height = self.root.winfo_height()
            x = parent_x + max(0, (parent_width - width) // 2)
            y = parent_y + max(0, (parent_height - height) // 2)
            dialog.geometry("%dx%d+%d+%d" % (width, height, x, y))
        except tk.TclError:
            # 主窗口正在关闭时，保留 Tk 的默认定位即可。
            pass

    def cancel_qr_login(self) -> None:
        self.login_attempt += 1
        if self.login_cancel is not None:
            self.login_cancel.set()
        self.login_cancel = None
        dialog, self.qr_dialog = self.qr_dialog, None
        self.qr_photo = None
        if dialog is not None:
            try:
                dialog.grab_release()
                dialog.destroy()
            except tk.TclError:
                pass

    def _qr_login_worker(self, attempt: int, cancel: threading.Event) -> None:
        try:
            qr = self.auth_client.create_qr()
            qr_bytes = self.auth_client.qr_image_bytes(qr.image)
            self.events.put(("auth_qr", attempt, qr_bytes))
            self.events.put(("auth_qr_status", attempt, "请使用微信扫描二维码"))
            while not cancel.is_set():
                data = self.auth_client.poll(qr.ticket)
                status = str(data.get("status") or data.get("state") or "WAITING").upper()
                if status in {"SCANNED", "SCANED", "CONFIRMED_SCANNED"}:
                    self.events.put(("auth_qr_status", attempt,
                                    "已扫码，请点击微信页面底部的“使用完整服务”授权个人信息"))
                elif status == "WAITING_FULL_SERVICE":
                    self.events.put(("auth_qr_status", attempt,
                                     str(data.get("msg") or "已扫码，请点击“使用完整服务”完成授权")))
                elif status in {"EXPIRED", "TIMEOUT"}:
                    raise WechatAuthError("二维码已过期，请重新扫码")
                elif status in {"FAILED", "ERROR"}:
                    raise WechatAuthError(str(data.get("msg") or "服务号授权失败"))
                elif status in {"CANCELLED", "CANCELED", "DENIED"}:
                    raise WechatAuthError("已取消本次扫码登录")
                elif status == "CONFIRMED":
                    token = str(data.get("token") or data.get("Authorization") or "").strip()
                    try:
                        user = self.auth_client.resolve_user(token, data)
                    except WechatAuthError as exc:
                        self.events.put(("auth_qr_status", attempt, str(exc)))
                        if cancel.wait(1.5):
                            return
                        continue
                    avatar_data = b""
                    if user.avatar:
                        try:
                            avatar_data = self.auth_client.avatar_bytes(user.avatar)
                        except WechatAuthError:
                            pass
                    self.events.put(("auth_success", attempt, user, avatar_data))
                    return
                if cancel.wait(1.5):
                    return
        except Exception as exc:
            if not cancel.is_set():
                self.events.put(("auth_error", attempt, str(exc)))

    def _apply_qr_image(self, attempt: int, payload: bytes) -> None:
        if attempt != self.login_attempt or self.qr_dialog is None:
            return
        try:
            image = Image.open(io.BytesIO(payload)).convert("RGB")
            resampling = getattr(Image, "Resampling", Image)
            image.thumbnail((270, 270), resampling.LANCZOS)
            self.qr_photo = ImageTk.PhotoImage(image)
            self.qr_image_label.configure(image=self.qr_photo, text="")
        except Exception as exc:
            self._finish_qr_error(attempt, "二维码图片无法显示：%s" % exc)

    @staticmethod
    def _avatar_image(payload: bytes, nickname: str):
        image = None
        if payload:
            try:
                image = Image.open(io.BytesIO(payload)).convert("RGB")
                resampling = getattr(Image, "Resampling", Image)
                image = ImageOps.fit(image, (40, 40), method=resampling.LANCZOS)
            except Exception:
                image = None
        if image is None:
            image = Image.new("RGB", (40, 40), "#d8eee3")
            draw = ImageDraw.Draw(image)
            draw.ellipse((1, 1, 39, 39), fill="#d8eee3")
            draw.text((12, 10), (nickname or "?")[:1], fill="#08783e")
        return ImageTk.PhotoImage(image)

    def _apply_auth_success(self, attempt: int, user: AuthUser,
                            avatar_data: bytes) -> None:
        if attempt != self.login_attempt:
            return
        try:
            _save_auth_session(user)
        except Exception as exc:
            self._log("保存登录状态失败，下次启动需要重新扫码：%s" % exc, "warning")
        self._set_authenticated_user(user, avatar_data)
        self.login_cancel = None
        dialog, self.qr_dialog = self.qr_dialog, None
        self.qr_photo = None
        if dialog is not None:
            try:
                dialog.grab_release()
                dialog.destroy()
            except tk.TclError:
                pass
        self._refresh_start_state()
        self._log("扫码登录成功：%s" % user.nickname, "success")
        threading.Thread(
            target=self._load_quota_after_login,
            args=(attempt, user.token),
            daemon=True,
            name="wechat-user-info").start()

    def _set_authenticated_user(self, user: AuthUser, avatar_data: bytes) -> None:
        """更新已登录用户的头像、昵称和额度占位状态。"""
        self.auth_user = user
        self.auth_token = user.token
        self.remaining_points = None
        self.auth_avatar_photo = self._avatar_image(avatar_data, user.nickname)
        self.profile_button.configure(
            text="  %s  ▾" % user.nickname,
            image=self.auth_avatar_photo, compound="left")
        self.profile_button.grid()
        self.login_button.grid_remove()
        self.quota_var.set("剩余额度：读取中…\n会员到期时间：读取中…")
        self.quota_label.grid()

    def _check_device_activation(self) -> None:
        self.login_button.configure(text="检查中…", state="disabled")
        def worker():
            try:
                status = self.auth_client.device_status(self.device_id)
                self.events.put(("device_status", status, ""))
            except WechatAuthError as exc:
                self.events.put(("device_status", {}, str(exc)))
        threading.Thread(target=worker, daemon=True, name="device-activation-check").start()

    def open_activation_dialog(self) -> None:
        dialog = tk.Toplevel(self.root)
        dialog.title("设备激活")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        frame = ttk.Frame(dialog, padding=18)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="设备标识").grid(row=0, column=0, columnspan=2, sticky="w")
        id_entry = ttk.Entry(frame, width=40)
        id_entry.insert(0, self.device_id)
        id_entry.configure(state="readonly")
        id_entry.grid(row=1, column=0, sticky="ew", pady=(4, 12))
        copy_button = ttk.Button(frame, text="复制", width=8)
        copy_button.grid(row=1, column=1, sticky="e", padx=(8, 0), pady=(4, 12))
        def copy_device_id():
            dialog.clipboard_clear()
            dialog.clipboard_append(self.device_id)
            copy_button.configure(text="已复制")
            copy_button.after(1200, lambda: copy_button.winfo_exists() and copy_button.configure(text="复制"))
        copy_button.configure(command=copy_device_id)
        ttk.Label(frame, text="请输入激活码").grid(row=2, column=0, columnspan=2, sticky="w")
        code_var = tk.StringVar()
        code_entry = ttk.Entry(frame, textvariable=code_var, width=34)
        code_entry.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(4, 12))
        status_var = tk.StringVar(value="激活后有效期会从当前到期时间顺延。")
        ttk.Label(frame, textvariable=status_var, style="Muted.TLabel", wraplength=360).grid(row=4, column=0, columnspan=2, sticky="w")
        actions = ttk.Frame(frame)
        actions.grid(row=5, column=0, columnspan=2, sticky="e", pady=(14, 0))
        def submit():
            code = code_var.get().strip()
            if not code:
                messagebox.showwarning("设备激活", "请输入激活码。", parent=dialog)
                return
            activate.configure(state="disabled")
            status_var.set("正在验证激活码…")
            def worker():
                try:
                    result = self.auth_client.activate_device(self.device_id, code)
                    self.events.put(("device_status", result, ""))
                    self.events.put(("activation_done", dialog, "", activate))
                except WechatAuthError as exc:
                    self.events.put(("activation_done", dialog, str(exc), activate))
            threading.Thread(target=worker, daemon=True, name="device-activation-submit").start()
        ttk.Button(actions, text="取消", command=dialog.destroy).pack(side="right", padx=(8, 0))
        activate = ttk.Button(actions, text="确定激活", command=submit)
        activate.pack(side="right")
        self._center_dialog(dialog)
        dialog.grab_set()
        code_entry.focus_set()

    def _restore_auth_session(self) -> None:
        """启动后校验本机保存的 token，并恢复头像、昵称和额度。"""
        if self.auth_user is not None or self.login_cancel is not None:
            return
        saved = _load_auth_session()
        if saved is None:
            return
        self.auth_restore_pending = True
        self.login_button.configure(text="正在恢复登录…", state="disabled")
        self._log("正在恢复上次登录状态…", "info")
        threading.Thread(
            target=self._restore_auth_worker,
            args=(saved,),
            daemon=True,
            name="wechat-auth-restore").start()

    def _restore_auth_worker(self, saved: AuthUser) -> None:
        try:
            profile = self.auth_client.user_info(saved.token)
            user = _auth_user_from_profile(saved.token, profile, saved)
            info = self.auth_client.helper_user_info(saved.token)
            value = info.get("balance", info.get("remainingPoints"))
            if value is None:
                raise WechatAuthError("用户信息接口未返回剩余额度")
            avatar_data = b""
            if user.avatar:
                try:
                    avatar_data = self.auth_client.avatar_bytes(user.avatar)
                except WechatAuthError:
                    pass
            self.events.put((
                "auth_restored", user, avatar_data, int(value),
                info.get("vipExpireTime")))
        except (ValueError, TypeError, WechatAuthError) as exc:
            text = str(exc)
            invalid = ("HTTP 401" in text or "HTTP 403" in text
                       or "未登录" in text or "登录已失效" in text)
            self.events.put(("auth_restore_failed", text, invalid))

    def _load_quota_after_login(self, attempt: int, token: str) -> None:
        """登录成功后只主动读取一次用户额度，首次读取由后台完成用户初始化。"""
        try:
            info = self.auth_client.helper_user_info(token)
            value = info.get("balance", info.get("remainingPoints"))
            if value is None:
                raise WechatAuthError("用户信息接口未返回剩余额度")
            self.events.put(("quota_balance", token, int(value), info.get("vipExpireTime"), attempt))
        except (ValueError, TypeError) as exc:
            self.events.put(("quota_error", token, "剩余额度格式无效：%s" % exc, attempt))
        except WechatAuthError as exc:
            self.events.put(("quota_error", token, str(exc), attempt))

    def _finish_qr_error(self, attempt: int, message: str) -> None:
        if attempt != self.login_attempt:
            return
        self.login_cancel = None
        dialog, self.qr_dialog = self.qr_dialog, None
        self.qr_photo = None
        if dialog is not None:
            try:
                dialog.grab_release()
                dialog.destroy()
            except tk.TclError:
                pass
        self._log(message, "error")
        messagebox.showerror("微信扫码登录", message, parent=self.root)

    def logout_user(self) -> None:
        if self.auth_user is None or self.controller.active:
            return
        if not messagebox.askyesno("退出登录", "确定退出 %s 的登录吗？" % self.auth_user.nickname,
                                   parent=self.root):
            return
        token = self.auth_token
        nickname = self.auth_user.nickname
        _clear_auth_session()
        self.auth_user = None
        self.auth_token = ""
        self.auth_avatar_photo = None
        self.remaining_points = None
        self.profile_button.configure(image="", text="")
        self.profile_button.grid_remove()
        self.login_button.grid()
        self.quota_label.grid_remove()
        self.quota_var.set("剩余额度：--")
        self._refresh_start_state()
        self._log("已退出登录：%s" % nickname, "warning")
        threading.Thread(target=self._logout_worker, args=(token,), daemon=True,
                         name="wechat-auth-logout").start()

    def _logout_worker(self, token: str) -> None:
        try:
            self.auth_client.logout(token)
        except WechatAuthError as exc:
            self.events.put(("log", "warning", "服务端退出登录未确认：%s" % exc))

    def _verify_auth_worker(self, config: TaskConfig, token: str) -> None:
        try:
            if not token.startswith("device:"):
                self.auth_client.user_info(token)
            info = self.auth_client.helper_user_info(token)
            if token.startswith("device:"):
                self.events.put(("device_validity", token, info.get("expireTime")))
                self.events.put(("auth_verified", config, token, ""))
                return
            remaining = int(info.get("balance", 0))
            vip_expire = info.get("vipExpireTime")
            if remaining < 1 and not _vip_is_active(vip_expire):
                self.events.put(("quota_insufficient", config, token, remaining))
                return
            self.events.put(("auth_verified", config, token, ""))
        except WechatQuotaError as exc:
            self.events.put(("quota_insufficient", config, token, str(exc)))
        except WechatAuthError as exc:
            self.events.put(("auth_verified", config, token, str(exc)))

    def _start_monitor(self) -> None:
        self.monitor_ok = self.monitor.start()
        if self.monitor_ok:
            self._log("人工鼠标和键盘监测已就绪。", "info")
        else:
            self._log("鼠标和键盘监测不可用：%s" % self.monitor.error, "error")

    def refresh_accounts(self) -> None:
        if self.controller.active:
            return
        self.refresh_button.configure(state="disabled")
        self.account_var.set("正在读取已登录账号...")
        self._log("正在扫描已登录微信账号...", "info")

        def worker():
            try:
                accounts = discover_logged_accounts()
                self.events.put(("accounts", accounts, ""))
                db_dir = auto_detect_db_dir()
                for account in accounts:
                    if account.nickname:
                        continue
                    updated = enrich_account_nickname(account, db_dir=db_dir)
                    if updated.nickname:
                        self.events.put(("account_nickname", updated))
            except Exception as exc:
                self.events.put(("accounts", [], str(exc)))

        threading.Thread(target=worker, daemon=True,
                         name="wechat-account-scan").start()

    def _update_phone_count(self, _event=None) -> None:
        phones = collect_phones([self.phone_text.get("1.0", "end")])
        self.count_var.set("有效手机号：%d" % len(phones))
        self.pending_count_var.set("待处理：%d" % len(phones))

    def _on_add_type_change(self) -> None:
        mode = self.add_type_var.get()
        if mode != self._last_add_type:
            if mode == "GROUP":
                self._phone_account_ids = {key for key, var in self.account_checks.items() if var.get()}
                visible = self._visible_accounts()
                preferred = next((account for account in visible
                                  if account.account in self._phone_account_ids), None)
                self.account_var.set(preferred.display if preferred else (visible[0].display if visible else ""))
            else:
                for key, var in self.account_checks.items():
                    var.set(key in self._phone_account_ids)
            self._last_add_type = mode
        if mode == "GROUP":
            self.phone_panel.grid_remove()
            self.group_panel.grid(row=0, column=0, sticky="nsew")
            self.phone_suffix_var.set(False)
            self.phone_suffix_check.pack_forget()
            self.count_var.set("从选定群聊读取成员")
            self._ensure_groups_loaded()
        else:
            self.group_panel.grid_remove()
            self.phone_panel.grid(row=0, column=0, sticky="nsew")
            if not self.phone_suffix_check.winfo_manager():
                self.phone_suffix_check.pack(side="left", padx=(0, 5),
                                             before=self.greet_enabled_check)
            self._update_phone_count()
        self._on_greeting_change()
        self._render_account_controls()

    def _on_account_selected(self, _event=None) -> None:
        self.group_var.set("")
        self.group_combo.configure(values=())
        self._update_account_summary()
        if self.add_type_var.get() == "GROUP":
            self._ensure_groups_loaded()

    def _filter_group_options(self, _event=None) -> None:
        account = self._selected_account()
        names = self.group_options.get(account.account, []) if account else []
        self.group_combo.configure(
            values=filter_group_names(names, self.group_var.get()))

    def _on_group_changed(self, *_args) -> None:
        group_name = self.group_var.get().strip()
        if group_name == self.last_group_name:
            return
        self.last_group_name = group_name
        self.excluded_members.clear()
        self._render_excluded_members()

    def _render_excluded_members(self) -> None:
        self.exclude_listbox.delete(0, "end")
        for wxid, member in sorted(self.excluded_members.items()):
            nickname = (member.get("remark") or member.get("nick_name") or "").strip()
            self.exclude_listbox.insert(
                "end", "%s  |  %s" % (wxid, nickname or "（无昵称）"))

    def _remove_excluded_members(self) -> None:
        wxids = sorted(self.excluded_members)
        for index in reversed(self.exclude_listbox.curselection()):
            if index < len(wxids):
                self.excluded_members.pop(wxids[index], None)
        self._render_excluded_members()

    def _open_exclude_dialog(self) -> None:
        account = self._selected_account()
        typed_group_name = self.group_var.get().strip()
        if account is None:
            messagebox.showwarning("排除成员", "请先选择已登录的微信号。", parent=self.root)
            return
        if not typed_group_name:
            messagebox.showwarning("排除成员", "请先选择微信群。", parent=self.root)
            return
        groups = self.group_data.get(account.account, [])
        try:
            group_name = resolve_group_name(
                [group.get("name") or "" for group in groups], typed_group_name)
        except ValueError as exc:
            messagebox.showwarning("排除成员", str(exc), parent=self.root)
            return
        matches = [group for group in groups if (group.get("name") or "") == group_name]
        if len(matches) != 1:
            messagebox.showwarning(
                "排除成员", "当前微信群成员尚未加载完成，请稍后再试。", parent=self.root)
            self._ensure_groups_loaded()
            return

        members = []
        for member in matches[0].get("members", []):
            wxid = (member.get("username") or "").strip()
            if wxid:
                members.append({
                    "username": wxid,
                    "nick_name": member.get("nick_name") or "",
                    "remark": member.get("remark") or "",
                })
        members.sort(key=lambda item: (
            (item["remark"] or item["nick_name"] or item["username"]).casefold(),
            item["username"].casefold()))
        if not members:
            messagebox.showinfo("排除成员", "该群没有读取到成员信息。", parent=self.root)
            return

        dialog = tk.Toplevel(self.root)
        dialog.title("选择排除成员 - %s" % group_name)
        dialog.geometry("760x540")
        dialog.minsize(680, 460)
        dialog.transient(self.root)
        dialog.grab_set()
        dialog.columnconfigure(0, weight=1)
        dialog.rowconfigure(1, weight=1)
        dialog.rowconfigure(3, weight=1)

        search_frame = ttk.Frame(dialog, padding=(16, 14, 16, 8))
        search_frame.grid(row=0, column=0, sticky="ew")
        search_frame.columnconfigure(0, weight=1)
        ttk.Label(search_frame, text="搜索成员昵称、备注或微信号").grid(
            row=0, column=0, sticky="w", pady=(0, 5))
        search_var = tk.StringVar()
        search_entry = ttk.Entry(search_frame, textvariable=search_var)
        search_entry.grid(row=1, column=0, sticky="ew")

        available_frame = ttk.Frame(dialog)
        available_frame.grid(row=1, column=0, sticky="nsew", padx=16)
        available_frame.columnconfigure(0, weight=1)
        available_frame.rowconfigure(0, weight=1)
        available = ttk.Treeview(
            available_frame, columns=("nickname", "wxid"), show="headings",
            selectmode="extended")
        available.heading("nickname", text="群昵称 / 备注")
        available.heading("wxid", text="微信号（wxid）")
        available.column("nickname", width=260, stretch=True)
        available.column("wxid", width=360, stretch=True)
        available.grid(row=0, column=0, sticky="nsew")
        available_scroll = ttk.Scrollbar(
            available_frame, orient="vertical", command=available.yview)
        available_scroll.grid(row=0, column=1, sticky="ns")
        available.configure(yscrollcommand=available_scroll.set)

        selected_members: Dict[str, dict] = dict(self.excluded_members)
        buttons = ttk.Frame(dialog, padding=(16, 8, 16, 8))
        buttons.grid(row=2, column=0, sticky="ew")
        buttons.columnconfigure(0, weight=1)
        ttk.Label(buttons, text="已选择的排除成员").grid(row=0, column=0, sticky="w")

        selected_frame = ttk.Frame(dialog)
        selected_frame.grid(row=3, column=0, sticky="nsew", padx=16)
        selected_frame.columnconfigure(0, weight=1)
        selected_frame.rowconfigure(0, weight=1)
        selected_list = tk.Listbox(
            selected_frame, height=5, selectmode="extended", activestyle="none",
            relief="solid", borderwidth=1, font=("Consolas", 9),
            highlightthickness=0, exportselection=False)
        selected_list.grid(row=0, column=0, sticky="nsew")
        selected_scroll = ttk.Scrollbar(
            selected_frame, orient="vertical", command=selected_list.yview)
        selected_scroll.grid(row=0, column=1, sticky="ns")
        selected_list.configure(yscrollcommand=selected_scroll.set)

        def member_title(member: dict) -> str:
            return (member.get("remark") or member.get("nick_name") or "").strip()

        def render_selected() -> None:
            selected_list.delete(0, "end")
            for wxid, member in sorted(selected_members.items()):
                selected_list.insert(
                    "end", "%s  |  %s" % (wxid, member_title(member) or "（无昵称）"))

        def add_selected() -> None:
            for wxid in available.selection():
                member = next((item for item in members
                               if item["username"] == wxid), None)
                if member:
                    selected_members[wxid] = member
            render_selected()

        def remove_selected() -> None:
            wxids = sorted(selected_members)
            for index in reversed(selected_list.curselection()):
                if index < len(wxids):
                    selected_members.pop(wxids[index], None)
            render_selected()

        ttk.Button(buttons, text="添加到已选择 →", command=add_selected).grid(
            row=0, column=1, padx=(8, 4))
        ttk.Button(buttons, text="移除选中", command=remove_selected).grid(
            row=0, column=2, padx=(4, 0))

        def render_available(*_args) -> None:
            query = search_var.get().strip().casefold()
            existing = available.get_children()
            if existing:
                available.delete(*existing)
            for member in members:
                wxid = member["username"]
                nickname = member_title(member) or "（无昵称）"
                if query and query not in wxid.casefold() and query not in nickname.casefold():
                    continue
                available.insert("", "end", iid=wxid, values=(nickname, wxid))

        def confirm() -> None:
            self.excluded_members.update(selected_members)
            self._render_excluded_members()
            dialog.grab_release()
            dialog.destroy()

        render_available()
        render_selected()
        search_var.trace_add("write", render_available)
        footer = ttk.Frame(dialog, padding=(16, 12, 16, 14))
        footer.grid(row=4, column=0, sticky="e")
        ttk.Button(footer, text="取消", command=dialog.destroy).pack(
            side="right", padx=(8, 0))
        ttk.Button(footer, text="确认", command=confirm).pack(side="right")
        self._center_dialog(dialog)
        search_entry.focus_set()

    def _ensure_groups_loaded(self, _event=None) -> None:
        account = self._selected_account()
        if account is None or account.account in self.group_options:
            if account is not None:
                names = self.group_options[account.account]
                self.group_combo.configure(
                    values=filter_group_names(names, self.group_var.get()))
            return
        if account.account in self.group_load_pending:
            return
        self.group_load_pending.add(account.account)

        def worker():
            try:
                groups = WeChatDB(account=account.account).get_groups()
                self.events.put(("groups", account.account, groups, ""))
            except Exception as exc:
                self.events.put(("groups", account.account, [], str(exc)))

        threading.Thread(target=worker, daemon=True,
                         name="wechat-group-scan").start()

    def _apply_group_options(self, account_id: str, groups: List[dict], error: str) -> None:
        self.group_load_pending.discard(account_id)
        names = sorted({g.get("name") or "" for g in groups
                        if g.get("name") and "@chatroom" not in g.get("name", "").casefold()})
        self.group_options[account_id] = names
        self.group_data[account_id] = groups
        account = self._selected_account()
        if account and account.account == account_id:
            self.group_combo.configure(
                values=filter_group_names(names, self.group_var.get()))
            if error:
                self._log("读取微信群列表失败：%s" % error, "warning")
            elif not names:
                self._log("当前微信号未读取到微信群。", "warning")

    def _set_phone_status(self, phone: str, status: str) -> None:
        # 以手机号为单位移动，重复的结果事件只更新状态，不重复追加。
        new_result = phone not in self.phone_completed
        self.phone_status[phone] = status
        self.phone_completed[phone] = status
        lines = self.phone_text.get("1.0", "end-1c").splitlines()
        retained = []
        for line in lines:
            numbers = collect_phones([line])
            if not numbers:
                if line.strip():
                    retained.append(line)
            elif phone not in numbers:
                retained.append(line)
            else:
                retained.extend(number for number in numbers if number != phone)
        old_state = str(self.phone_text.cget("state"))
        self.phone_text.configure(state="normal")
        self.phone_text.delete("1.0", "end")
        self.phone_text.insert("1.0", "\n".join(retained))
        self.phone_text.configure(state=old_state)
        processed = self.processed_phone_text
        text = processed.get("1.0", "end-1c")
        if new_result and phone not in collect_phones([text]):
            separator = "\n" if text and not text.endswith("\n") else ""
            old_state = str(processed.cget("state"))
            processed.configure(state="normal")
            try:
                processed.insert("end", separator + phone + "\n")
            finally:
                processed.configure(state=old_state)
        self._render_phone_statuses()
        self._update_phone_count()

    def _on_processed_phone_edit(self, _event=None) -> None:
        if self.processed_phone_text.edit_modified():
            self.processed_phone_text.edit_modified(False)
            self._render_phone_statuses()

    def _render_phone_statuses(self) -> None:
        tags = {"already-friend": "phone-already-friend", "sent": "phone-sent",
                "not-found": "phone-not-found", "failed": "phone-failed", "skipped": "phone-already-friend"}
        processed = self.processed_phone_text
        for tag in set(tags.values()):
            processed.tag_remove(tag, "1.0", "end")
        for line_number, line in enumerate(processed.get("1.0", "end-1c").splitlines(), start=1):
            for phone in collect_phones([line]):
                tag = tags.get(self.phone_completed.get(phone))
                if tag:
                    processed.tag_add(tag, "%d.0" % line_number, "%d.end" % line_number)
        self.processed_count_var.set("已处理：%d" % len(collect_phones([processed.get("1.0", "end-1c")])))

    def _selected_account(self) -> Optional[LoggedAccount]:
        selected = self._selected_accounts()
        return selected[0] if selected else None

    def start_task(self) -> None:
        if self.controller.active:
            return
        # 点击开始始终请求后台检查；不能依赖启动时缓存的激活状态。
        if not self.monitor_ok:
            messagebox.showerror("无法开始", "人工鼠标和键盘监测未启动，请重新打开界面。")
            return
        account = self._selected_account()
        if account is None:
            messagebox.showerror("无法开始", "请选择一个当前已登录的微信账号。")
            return
        try:
            message = self.message_text.get("1.0", "end-1c")
            label = self.label_var.get().strip()
            options = self._validated_options()
            interval_min, interval_max = parse_interval_range(
                self.interval_min_var.get(), self.interval_max_var.get())
            if self.add_type_var.get() == "PHONE":
                message, label, interval_min, interval_max, phones = parse_task_values(
                    message, label, str(interval_min), str(interval_max),
                    self.phone_text.get("1.0", "end"))
                config = TaskConfig(
                    account, message, label, interval_min, interval_max, phones, **options)
            else:
                group_name = resolve_group_name(
                    self.group_options.get(account.account, []),
                    self.group_var.get())
                try:
                    group_count = int(self.group_count_var.get().strip())
                except ValueError as exc:
                    raise ValueError("添加人数必须是正整数") from exc
                if group_count < 1:
                    raise ValueError("添加人数必须至少为 1")
                config = TaskConfig(
                    account, message, label, interval_min, interval_max, (),
                    "GROUP", group_name, tuple(sorted(self.excluded_members)),
                    group_count, **options)
        except ValueError as exc:
            messagebox.showerror("配置错误", str(exc))
            return
        self.start_pending = True
        self._refresh_start_state()
        self.status_var.set("校验设备有效期…")
        self._log("正在校验设备有效期…", "info")
        threading.Thread(
            target=self._verify_auth_worker,
            args=(config, "device:" + self.device_id), daemon=True,
            name="wechat-auth-check").start()

    def _begin_task(self, config: TaskConfig, token: str) -> None:
        if config.target_type == "PHONE":
            for phone in config.phones:
                self.phone_status.pop(phone, None)
                self.phone_completed.pop(phone, None)
            # 重新处理的号码移出已处理栏，其余手工编辑内容保持原样。
            targets = set(config.phones)
            processed = self.processed_phone_text
            lines = processed.get("1.0", "end-1c").splitlines()
            for line_number, line in reversed(list(enumerate(lines, start=1))):
                numbers = collect_phones([line])
                if targets.intersection(numbers):
                    retained = [phone for phone in numbers if phone not in targets]
                    processed.delete("%d.0" % line_number, "%d.0" % (line_number + 1))
                    if retained:
                        processed.insert("%d.0" % line_number, "\n".join(retained) + "\n")
            self._render_phone_statuses()
        self.controller.activate()
        self._input_resume_pending = False
        self._scheduled_resume_at = None
        self._schedule_pause_at = None
        self._account_cooldowns = {key: deadline for key, deadline in self._account_cooldowns.items()
                                   if deadline != float("inf") and deadline > time.monotonic()}
        self.monitor.arm(delay=1.2)
        self._set_state("running", "运行中")
        self._set_inputs_enabled(False)
        if config.target_type == "GROUP":
            self._log("开始群聊任务：账号 %s，微信群“%s”，每轮申请随机间隔 %.0f—%.0f 秒，标签“%s”。" %
                      (config.account.nickname or config.account.wxid,
                       config.group_name, config.interval_min, config.interval_max,
                       config.label or "未设置"), "info")
        else:
            self._log("开始手机号任务：账号 %s，共 %d 个手机号，每轮申请随机间隔 %.0f—%.0f 秒，同轮微信号等待间隔 %.1f 秒，标签“%s”。" %
                      (" → ".join(item.nickname or item.wxid for item in (config.accounts or (config.account,))),
                       len(config.phones), config.interval_min, config.interval_max, config.account_interval,
                       config.label or "未设置"), "info")
        self.worker = threading.Thread(
            target=self._run_task, args=(config, token), daemon=True,
            name="phone-friend-worker")
        self.worker.start()

    def pause_task(self) -> None:
        self._input_resume_pending = False
        self._scheduled_resume_at = None
        if self.controller.pause():
            self.monitor.disarm()
            self._set_state("paused", "已暂停")
            self._log("任务已手动暂停。", "warning")

    def resume_task(self) -> None:
        self._input_resume_pending = False
        self._scheduled_resume_at = None
        if self.controller.resume():
            self.monitor.arm(delay=1.2)
            self._set_state("running", "运行中")
            self._log("任务继续运行。", "info")

    def stop_task(self) -> None:
        if not self.controller.active:
            return
        self.monitor.disarm()
        self.controller.stop()
        self._set_state("stopping", "正在停止")
        self._log("收到停止指令，正在结束当前操作。", "warning")

    def _physical_input_detected(self) -> None:
        self._input_idle_since = time.monotonic()
        if self._input_resume_pending:
            return
        if self.controller.pause():
            self._input_resume_pending = True
            self.events.put(("state", "paused", "检测到人工鼠标或键盘操作，停止操作 10 秒后自动继续。"))

    def _check_task_clock(self, config: TaskConfig) -> None:
        now = datetime.now()
        if self._schedule_pause_at is not None and now >= self._schedule_pause_at:
            self._schedule_pause_at = None
            self._input_resume_pending = False
            self.controller.pause()
            self.monitor.disarm()
            self.events.put(("task_state", "paused"))
            self._scheduled_resume_at = next_clock(config.start_time, now) if config.start_time else None
            self._queue_log("已到定时暂停时间，保留任务进度。%s" % (
                "下次启动时间：%s。" % self._scheduled_resume_at.strftime("%m-%d %H:%M")
                if self._scheduled_resume_at else "请点击继续恢复。"), "warning")
        if self._scheduled_resume_at is not None and now >= self._scheduled_resume_at:
            self._scheduled_resume_at = None
            self._schedule_pause_at = next_clock(config.pause_time, now) if config.pause_time else None
            self.controller.resume()
            self.monitor.arm(delay=1.2)
            self.events.put(("task_state", "running"))
            self._queue_log("已到定时启动时间，继续未完成任务。", "info")

    def _bind_task_account(self, selected: LoggedAccount, config: TaskConfig):
        """每次重绑定都重新扫描，旧 PID 或句柄失效时不猜测其他账号。"""
        active = _resolve_current_account(selected, discover_logged_accounts())
        for attempt in range(2):
            if not _is_live_account_window(active):
                active = _resolve_current_account(selected, discover_logged_accounts())
            uia = WeChatUIA(hwnd=active.hwnd)
            if _ensure_account_uia(uia, active, timeout=8.0):
                ops = ControlledPhoneAddFriendOps(self.controller, uia=uia,
                                                  db=WeChatDB(account=active.account))
                ops.allowed_genders = config.genders
                ops.request_remark_options = (config.remark_prefix, config.date_suffix, config.phone_suffix, config.keep_nickname)
                self._queue_log("已重新确认微信账号 %s（PID %s）。" %
                                (active.nickname or active.wxid, active.pid), "info")
                return active, ops
            replacement = _resolve_current_account(selected, discover_logged_accounts())
            if (replacement.pid, replacement.hwnd) == (active.pid, active.hwnd):
                break
            active = replacement
        raise RuntimeError("微信 UIA 控件树未激活（账号 %s，PID=%s，HWND=0x%x）" %
                           (active.nickname or active.wxid, active.pid, active.hwnd))

    def _perform_friend_operation(self, ops, config: TaskConfig,
                                  target_type: str, target_id: str, target_name: str) -> dict:
        for _attempt in range(3):
            self.controller.checkpoint()
            detector = getattr(type(ops), "detect_security_risk", None)
            security = detector(ops) if detector is not None else None
            if security:
                return {"added": False, "risk_control": True, "reason": "risk-control：" + security}
            risk = ops.detect_risk_control()
            if risk:
                return {"added": False, "risk_control": True, "reason": "risk-control：" + risk}
            try:
                status = self.auth_client.validate_device(self.device_id)
            except WechatAuthError as exc:
                self.events.put(("device_status", {}, str(exc)))
                raise
            self.events.put(("device_validity", "device:" + self.device_id, status.get("expireTime")))
            closed = ops.dismiss_blocking_popups()
            if closed:
                self._queue_log("已关闭 %d 个遮挡微信的提示弹窗。" % closed, "info")
            ops.request_remark_phone = target_id if target_type == "PHONE" else ""
            if target_type == "PHONE":
                result = ops.add_phone(target_id, message=config.message or None,
                                       dry_run=False, label=config.label or None)
            else:
                result = ops.add(config.group_name, target_name, message=config.message or None,
                                 dry_run=False, label=config.label or None)
            reason = str(result.get("reason", "未知原因"))
            # 添加操作返回后再复核一次。微信可能在点击申请后才异步弹出
            # 安全风险/频繁提示，不能让前一条 added=True 直接进入计数和上报。
            detector = getattr(type(ops), "detect_security_risk", None)
            security = detector(ops) if detector is not None else None
            if security:
                return {"added": False, "risk_control": True,
                        "reason": "risk-control：" + security}
            risk = ops.detect_risk_control()
            if risk:
                return {"added": False, "risk_control": True,
                        "reason": "risk-control：" + risk}
            if not reason.startswith("occluded"):
                return result
            if ops.dismiss_blocking_popups():
                self._queue_log("已关闭遮挡弹窗，重新定位当前目标。", "info")
                continue
            if _attempt < 2:
                self.controller.checkpoint()
                if ops.restore_task_window():
                    self._queue_log(
                        "检测到窗口遮挡，已恢复并置前当前微信，重新定位当前目标（%d/2）。"
                        % (_attempt + 1), "info")
                    continue
            self._input_resume_pending = False
            self.controller.pause()
            self.monitor.disarm()
            self.events.put(("task_state", "paused"))
            self._queue_log("微信自动置前后仍被遮挡，或无法取得前台，已暂停；请移开遮挡窗口后点击继续。", "warning")
            self.controller.checkpoint()
        return {"added": False, "reason": "occluded：多次定位仍被遮挡，当前项未发送"}

    def _run_task(self, config: TaskConfig, token: str) -> None:
        sent = failed = skipped = 0
        contexts = {}
        awake_enabled = False
        finish_kind, finish_text = "completed", "任务完成"
        selected_accounts = config.accounts or (config.account,)
        if config.target_type == "GROUP":
            selected_accounts = (config.account,)
        selected_by_id = {account.account: account for account in selected_accounts}
        schedule = AccountSchedule(tuple(selected_by_id))
        schedule.paused_until.update(getattr(self, "_account_cooldowns", {}))
        security_paused_accounts = set()
        current_id = ""
        group_history = None
        greeting_queue = []
        greeting_configured = self._greeting_configured(config)
        self._greeting_runtime = (config, token, contexts, greeting_queue)
        self._greeting_reader = UiaAcceptanceReader() if greeting_configured else None
        self.controller.on_checkpoint = lambda: self._check_task_clock(config)
        try:
            if config.start_time:
                starts = next_clock(config.start_time)
                self._queue_log("等待定时启动：%s。" % starts.strftime("%Y-%m-%d %H:%M"), "info")
                while datetime.now() < starts:
                    self._wait_interval(min(1.0, max(0.0, (starts - datetime.now()).total_seconds())))
            self._schedule_pause_at = next_clock(config.pause_time) if config.pause_time else None
            awake_enabled = _set_task_awake(True)
            if awake_enabled:
                self._queue_log("任务运行期间已阻止 Windows 自动休眠和关闭显示器。", "info")
            else:
                self._queue_log("未能启用防休眠，请保持电脑解锁且显示器开启。", "warning")
            if config.target_type == "GROUP":
                account, ops = self._bind_task_account(config.account, config)
                contexts[account.account] = (account, ops)
                groups = ops.db.get_groups()
                group = next(group for group in groups if (group.get("name") or "") == config.group_name)
                member_ids = tuple(dict.fromkeys(
                    (member.get("username") or "").strip()
                    for member in group.get("members", [])
                    if (member.get("username") or "").strip()))
                group_history = GroupRequestHistory()
                completed_wxids = group_history.completed(account.wxid)
                completed_wxids.update(self.auth_client.group_completed_targets(
                    token, account.wxid, member_ids))
                targets = prepare_group_targets(
                    groups, config.group_name, config.exclude_wxids, account.wxid,
                    tuple(completed_wxids))
                member_count = len(group.get("members", []))
                skipped = max(0, member_count - len(targets))
                work_items = [("GROUP", item["wxid"], item["name"]) for item in targets]
                if not work_items:
                    self._queue_log("群聊“%s”：没有待处理成员，已有申请记录、已是好友、已排除或因重名跳过的成员均不会重复操作。" % config.group_name, "info")
                self._queue_log("群聊“%s”：读取成员 %d，已排除或已有成功/好友记录 %d，待处理 %d；最多成功添加 %d 人。" %
                                (config.group_name, member_count, skipped, len(targets), config.group_count), "info")
            else:
                work_items = [("PHONE", phone, phone) for phone in config.phones]
            index = 0
            while index < len(work_items):
                self.controller.checkpoint()
                if config.target_type == "GROUP" and sent >= config.group_count:
                    self._queue_log("已达到成功添加人数上限 %d。" % config.group_count, "info")
                    break
                if not _interactive_desktop_available():
                    finish_kind, finish_text = "desktop-locked", "检测到 Windows 已锁屏，任务已停止，后续目标未继续处理。"
                    break
                account_id = schedule.take(time.monotonic())
                if account_id is None:
                    seconds = schedule.wait_seconds(time.monotonic())
                    if seconds == float("inf") or (security_paused_accounts and
                            set(schedule.paused_until).issubset(security_paused_accounts)):
                        finish_kind, finish_text = "accounts-paused", "所有可用账号均已暂停；当前任务结束，下次新任务可重新开始。"
                        break
                    self._queue_log("所有可用账号暂停中，约 %.1f 分钟后重新检查；可随时停止。" % (seconds / 60), "warning")
                    self._wait_interval(min(seconds, 60))
                    continue
                selected = selected_by_id[account_id]
                context = contexts.get(account_id)
                if context is None or not _is_live_account_window(context[0]):
                    if context is not None:
                        self._queue_log("检测到微信窗口变化，按账号标识重新扫描绑定。", "warning")
                    context = self._bind_task_account(selected, config)
                    contexts[account_id] = context
                active_account, ops = context
                if account_id != current_id:
                    if current_id:
                        previous = contexts.get(current_id)
                        if previous is not None:
                            previous[1].close_transients()
                            previous[1]._clear_search()
                    current_id = account_id
                    self.controller.checkpoint()
                    ops._raise(active_account.hwnd)
                    self.events.put(("current_account", active_account.nickname or active_account.wxid))
                    self._queue_log("切换执行账号：%s（%s）。" %
                                    (active_account.nickname or active_account.wxid, active_account.wxid), "info")
                schedule.paused_until.pop(account_id, None)
                self._account_cooldowns.pop(account_id, None)
                self.events.put(("account_status", account_id, "执行中"))
                if not token.startswith("device:"):
                    info = self.auth_client.helper_user_info(token)
                    if int(info.get("balance", 0)) < 1 and not _vip_is_active(info.get("vipExpireTime")):
                        finish_kind, finish_text = "quota", "剩余额度不足，请联系客服。"
                        break
                target_type, target_id, target_name = work_items[index]
                phone = target_id if target_type == "PHONE" else ""
                masked = mask_phone(phone) if phone else "%s（%s）" % (target_name, target_id)
                self._queue_log("[%d/%d] %s 正在处理 %s" %
                                (index + 1, len(work_items), active_account.nickname or active_account.wxid, masked), "info")
                ui_baseline = None
                if greeting_configured:
                    snapshot = self._greeting_reader.snapshot(ops, self.controller.checkpoint)
                    if snapshot["ok"]:
                        ui_baseline = snapshot["rows"]
                        self._queue_log("%s：已记录申请前可见会话基线 %d 条。" %
                                        (masked, len(ui_baseline)), "info")
                    else:
                        self._queue_log("%s：未取得申请前会话列表，本次申请不自动打招呼：%s。" %
                                        (masked, snapshot.get("reason", "未知原因")), "warning")
                request_started_at = time.time()
                result = self._perform_friend_operation(ops, config, target_type, target_id, target_name)
                reason = str(result.get("reason", "未知原因"))
                added = bool(result.get("added"))
                report = _build_record_payload(str(uuid.uuid4()), active_account, phone, config.label,
                    config.message, added, reason, target_type=target_type,
                    target_wxid=target_id if target_type == "GROUP" else "",
                    target_name=target_name if target_type == "GROUP" else "",
                    group_name=config.group_name if target_type == "GROUP" else "")
                if group_history is not None:
                    group_history.remember(report)
                if self.controller.stopped:
                    raise TaskStopped()
                if not _interactive_desktop_available():
                    finish_kind, finish_text = "desktop-locked", "操作期间检测到锁屏，任务停止；当前项发送结果请人工核对。"
                    break
                if reason.startswith("send-unconfirmed"):
                    finish_kind, finish_text = "error", "发送结果无法确认，为避免重复申请已终止任务：" + reason
                    break
                risk = bool(result.get("risk_control"))
                security = risk and is_security_restriction(reason)
                frequency = risk and not security and is_frequency_limit(reason)
                if security:
                    dismissed = ops.dismiss_blocking_popups(frequency_only=True)
                    ops.close_transients()
                    ops._clear_search()
                    schedule.suspend(account_id, time.monotonic(), SECURITY_ACCOUNT_COOLDOWN_HOURS)
                    security_paused_accounts.add(account_id)
                    until = (datetime.now() + timedelta(hours=SECURITY_ACCOUNT_COOLDOWN_HOURS)).strftime("%Y-%m-%d %H:%M:%S")
                    self.events.put(("account_status", account_id, "暂停至 " + until))
                    self._queue_log("账号 %s 检测到安全风险，已关闭提示 %d 个并暂停 10 天（至 %s）；当前任务跳过该账号，下次新任务不受影响。" %
                                    (active_account.nickname or active_account.wxid, dismissed, until), "error")
                elif frequency:
                    dismissed = ops.dismiss_blocking_popups(frequency_only=True)
                    ops.close_transients()
                    ops._clear_search()
                    schedule.suspend(account_id, time.monotonic(), config.recovery_hours)
                    self._account_cooldowns[account_id] = schedule.paused_until[account_id]
                    until = ((datetime.now() + timedelta(hours=config.recovery_hours)).strftime("%m-%d %H:%M")
                             if config.recovery_hours is not None else "手动重新开始")
                    self.events.put(("account_status", account_id, "暂停至 " + until))
                    self._queue_log("账号 %s 操作频繁，已关闭提示 %d 个，暂停至 %s；保留当前目标，由其他可用账号继续。" %
                                    (active_account.nickname or active_account.wxid, dismissed, until), "warning")
                if added:
                    # 发送事实先计数，上报失败时不得重复发送当前申请。
                    sent += 1
                    if phone:
                        self.events.put(("phone_status", phone, "sent"))
                    if greeting_configured:
                        greeting_queue.append(PendingGreeting(
                            account_id=account_id, target_type=target_type,
                            target_id=target_id, target_name=mask_phone(target_id) if phone else target_name,
                            group_name=config.group_name if target_type == "GROUP" else "",
                            next_check=time.monotonic() + 3.0, sent_at=request_started_at,
                            expected_remark=result.get("request_remark", ""), ui_baseline=ui_baseline))
                        self._queue_log("%s：已加入界面通过检测队列，将在随机间隔期间检查会话列表中的新通过提示。" % masked, "info")
                try:
                    response = self.auth_client.report_phone_result(token, report)
                except Exception:
                    if added:
                        self._queue_log("%s：好友申请已发送，但结果上报失败；已停止，请核对后台记录，勿重复发送。" % masked, "error")
                    raise
                if response.get("remainingPoints") is not None:
                    self.events.put(("quota_balance", token, int(response["remainingPoints"]), response.get("vipExpireTime"), 0))
                if risk:
                    if security or frequency:
                        continue
                    finish_kind, finish_text = "risk", "检测到账号限制或安全验证，任务已停止：" + reason
                    break
                if added:
                    if token.startswith("device:"):
                        self._queue_log("%s：好友申请已发送，设备到期时间 %s。" %
                            (masked, response.get("expireTime", "未知")), "success")
                    else:
                        self._queue_log("%s：好友申请已发送，剩余额度 %s，会员到期时间 %s。" %
                            (masked, response.get("remainingPoints", "未知"), _vip_expire_text(response.get("vipExpireTime"))), "success")
                elif reason == "already-friend" or reason.startswith("gender-filter"):
                    skipped += 1
                    if phone:
                        self.events.put(("phone_status", phone, "already-friend" if reason == "already-friend" else "skipped"))
                    self._queue_log("%s：%s，已跳过。" % (masked, "已经是好友" if reason == "already-friend" else "性别不匹配"), "warning")
                else:
                    failed += 1
                    if phone:
                        self.events.put(("phone_status", phone, "not-found" if reason.startswith("not-found") else "failed"))
                    self._queue_log("%s：失败，%s" % (masked, reason), "error")
                if target_type == "GROUP" and result.get("step") in ("open_group", "open_panel"):
                    finish_kind, finish_text = "error", "微信群导航失败，任务已停止，避免操作错误页面。"
                    break
                self.events.put(("account_status", account_id, "已登录"))
                index += 1
                if index < len(work_items) and not (target_type == "GROUP" and sent >= config.group_count):
                    if schedule.completed_round:
                        seconds = random.uniform(config.interval_min, config.interval_max)
                        self._queue_log("本轮申请已完成，随机等待 %.1f 秒后开始下一轮。" % seconds, "info")
                    else:
                        seconds = config.account_interval
                        self._queue_log("同轮微信号等待 %.1f 秒后继续下一个账号。" % seconds, "info")
                    self._wait_interval(seconds)
                    # 等待期间可能切换账号发送招呼，下一项重新显式定位执行账号。
                    current_id = ""
            if finish_kind == "completed" and greeting_configured:
                if any(not item.finished for item in greeting_queue):
                    # 最后一条申请同样保留等待窗口，单号码任务不能发出后立即结束。
                    seconds = max(3.0, random.uniform(config.interval_min, config.interval_max))
                    self._queue_log("添加申请已处理完，继续等待 %.1f 秒并检测好友通过消息；可点击停止结束等待。" % seconds, "info")
                    self._wait_interval(seconds)
                self._queue_log("添加任务结束，最后检查一次待打招呼的好友。", "info")
                self._poll_pending_greetings(final_check=True)
                waiting_count = sum(not item.finished for item in greeting_queue)
                if waiting_count:
                    self._queue_log("仍有 %d 位联系人尚未确认通过；本次任务结束后不再继续检测。" % waiting_count, "info")
        except TaskStopped:
            finish_kind, finish_text = "stopped", "任务已停止"
        except WechatQuotaError as exc:
            finish_kind, finish_text = "quota", "额度校验或扣减失败，任务已停止，请联系客服核对：%s" % exc
        except WechatAuthError as exc:
            finish_kind, finish_text = "error", "设备授权校验或结果上报失败，任务已停止：%s" % exc
        except Exception as exc:
            finish_kind, finish_text = "error", "任务异常：%s" % exc
            wxlog.error("好友任务异常", exc_info=True)
        finally:
            self.controller.on_checkpoint = None
            self._greeting_runtime = None
            self._greeting_reader = None
            self._schedule_pause_at = self._scheduled_resume_at = None
            self._input_resume_pending = False
            for account, ops in contexts.values():
                try:
                    # 用户停止时不再发出鼠标或键盘操作。
                    if not self.controller.stopped:
                        ops.close_transients()
                        ops._clear_search()
                except Exception:
                    pass
                if account.account not in self._account_cooldowns:
                    self.events.put(("account_status", account.account, "已登录"))
            if awake_enabled:
                _set_task_awake(False)
            self.events.put(("done", finish_kind, finish_text, sent, failed, skipped))

    @staticmethod
    def _greeting_configured(config) -> bool:
        """启用打招呼后，话术或收藏配置任意一项即可检测。"""
        return bool(config.greet_enabled and (
            any(text.strip() for text in config.greet_messages)
            or getattr(config, "greet_favorites", False)))

    def _poll_pending_greetings(self, final_check: bool = False) -> None:
        """按账号扫描可见会话，仅对候选通过提示打开聊天核对。"""
        runtime = getattr(self, "_greeting_runtime", None)
        if runtime is None:
            return
        config, token, contexts, pending_items = runtime
        messages = tuple(message.strip() for message in config.greet_messages if message.strip())
        if not self._greeting_configured(config):
            return
        now = time.monotonic()
        due = sorted((item for item in pending_items if not item.finished
                      and (final_check or item.next_check <= now)), key=lambda item: item.next_check)
        if not due:
            return
        self.controller.checkpoint()
        reader = self._greeting_reader
        if not _interactive_desktop_available():
            raise RuntimeError("好友通过检测时发现 Windows 已锁屏，任务已停止")
        confirmations = reader.check_many(
            due, contexts, self.controller.checkpoint,
            usable=lambda account: account.account not in self._account_cooldowns
            and _is_live_account_window(account))
        for pending in due:
            confirmation = confirmations[id(pending)]
            if not confirmation.get("accepted"):
                reason = confirmation.get("reason", "等待好友通过新消息")
                if reason != pending.last_reason:
                    self._queue_log("%s：%s。" % (pending.target_name, reason), "info")
                pending.last_reason = reason
                pending.next_check = time.monotonic() + 5.0
                continue
            self.controller.checkpoint()
            if not _interactive_desktop_available():
                raise RuntimeError("好友通过检测时发现 Windows 已锁屏，任务已停止")
            context = contexts.get(pending.account_id)
            if context is None or pending.account_id in self._account_cooldowns:
                pending.next_check = time.monotonic() + 10.0
                continue
            account, ops = context
            if not _is_live_account_window(account):
                pending.next_check = time.monotonic() + 10.0
                continue
            risk = ops.detect_risk_control()
            if risk:
                raise RuntimeError("好友通过检测时发现账号限制，已停止操作：" + str(risk))
            try:
                self.controller.checkpoint()
                ops._raise(account.hwnd)
                self._queue_log("%s：发现新消息候选，打开会话核对好友通过提示。" %
                                pending.target_name, "info")
                state = open_accepted_friend(ops, pending, self.controller.checkpoint, confirmation)
                if not state.get("accepted"):
                    reason = state.get("reason", "等待好友通过")
                    if reason != pending.last_reason:
                        self._queue_log("%s：%s。" % (pending.target_name, reason), "info")
                    pending.last_reason = reason
                    continue
                chat_name = state["chat_name"]
                pending.finished = True
                pending.matched_wxid = confirmation.get("username", pending.matched_wxid)
                full_remark = (pending.expected_remark or chat_name or "").strip()
                self._queue_log("%s：好友通过，备注全称：%s。" %
                                (pending.target_name, full_remark or "（空）"), "info")
                notice_sent = self._send_acceptance_notice(
                    account, pending, ops, messages, config,
                    full_remark, chat_name)
                self.events.put(("greeting_ready", pending.account_id,
                                 pending.matched_wxid, chat_name, notice_sent))
                if notice_sent:
                    self._queue_log("%s：已通过确认，已向该会话发送配置的打招呼内容。" %
                                    chat_name, "success")
            except (TaskStopped, WechatAuthError):
                raise
            except Exception as exc:
                self._queue_log("%s：好友通过检测或打招呼异常：%s。" %
                                (pending.target_name, exc), "warning")
            finally:
                pending.next_check = time.monotonic() + 10.0
                if not self.controller.stopped:
                    ops.close_transients()
                    ops._clear_search()

    def _send_acceptance_notice(self, account, pending, ops, messages, config,
                                recipient: str, chat_name: str) -> bool:
        """向指定会话发送招呼话术，并按配置转发收藏。"""
        try:
            self.controller.checkpoint()
            if not _is_live_account_window(account):
                raise RuntimeError("当前微信窗口不可用")
            ops._raise(account.hwnd)
            recipient = str(recipient or "").strip()
            if not recipient:
                raise RuntimeError("未指定消息接收会话")
            if not ops.uia.open_chat(recipient):
                raise RuntimeError("无法打开会话：%s" % recipient)
            current = str(ops.uia.current_chat() or "").strip()
            if recipient not in current:
                raise RuntimeError("当前会话与指定接收会话不一致：%s" % recipient)
            for index, text in enumerate(messages, start=1):
                self.controller.checkpoint()
                if not ops.uia.send_text(text):
                    raise RuntimeError("第 %d 条消息未能确认发送" % index)
            favorite_failed = []
            if bool(getattr(config, "greet_favorites", False)):
                try:
                    favorite_count = max(1, int(getattr(config, "greet_favorite_count", 1)))
                except (TypeError, ValueError):
                    favorite_count = 1
                sender = getattr(ops.uia, "send_favorites", None)
                if not callable(sender):
                    favorite_failed.append({"index": 0, "reason": "当前微信驱动不支持收藏转发"})
                else:
                    favorite_result = sender(
                        favorite_count, who=recipient,
                        checkpoint=self.controller.checkpoint)
                    if isinstance(favorite_result, bool):
                        if not favorite_result:
                            favorite_failed.append({"index": 0, "reason": "收藏转发失败"})
                    elif isinstance(favorite_result, dict):
                        favorite_failed = list(favorite_result.get("failed") or [])
                    else:
                        favorite_failed.append({"index": 0, "reason": "收藏转发返回结果无效"})
                for failure in favorite_failed:
                    if isinstance(failure, dict):
                        item_index = failure.get("index", "?")
                        reason = failure.get("reason", "未知错误")
                    else:
                        item_index, reason = "?", str(failure)
                    self._queue_log("%s：第 %s 条收藏发送失败：%s。" %
                                    (pending.target_name, item_index, reason), "warning")
            return not favorite_failed
        except TaskStopped:
            raise
        except Exception as exc:
            self._queue_log("%s：已确认通过，但招呼发送失败：%s。" %
                            (pending.target_name, exc), "warning")
            return False

    def _wait_interval(self, seconds: float) -> None:
        remaining = max(0.0, seconds)
        next_greeting_poll = time.monotonic()
        while remaining > 0:
            # 暂停期间不扣减等待时长，也不会发消息。
            self.controller.checkpoint()
            started = time.monotonic()
            if started >= next_greeting_poll:
                self._poll_pending_greetings()
                next_greeting_poll = time.monotonic() + 5.0
            remaining -= time.monotonic() - started
            if remaining <= 0:
                return
            step = min(0.2, remaining)
            time.sleep(step)
            remaining -= step

    def _queue_log(self, text: str, level: str = "info") -> None:
        self.events.put(("log", level, text))

    def _log(self, text: str, level: str = "info") -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        self.log_text.configure(state="normal")
        self.log_text.insert("end", "[%s] %s\n" % (stamp, text), level)
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _poll_events(self) -> None:
        if (self._input_resume_pending and self.controller.active and self._input_idle_since is not None
                and time.monotonic() - self._input_idle_since >= 10):
            self._input_resume_pending = False
            if self.controller.resume():
                self.monitor.arm(delay=1.2)
                self._set_state("running", "运行中")
                self._log("鼠标和键盘已停止操作超过 10 秒，任务自动继续。", "info")
        try:
            while True:
                item = self.events.get_nowait()
                kind = item[0]
                if kind == "log":
                    self._log(item[2], item[1])
                elif kind == "account_status":
                    account_id, text = item[1], item[2]
                    var = self.account_status_vars.get(account_id)
                    if var is not None:
                        var.set(text)
                elif kind == "current_account":
                    self.current_account_var.set("当前执行账号：" + item[1])
                elif kind == "greeting_ready":
                    account_id, username, chat_name = item[1:4]
                    account = next((value for value in self.accounts.values()
                                    if value.account == account_id), None)
                    account_name = account.nickname if account else account_id
                    sent = bool(item[4]) if len(item) > 4 else False
                    status = ("已发送" if sent
                              else "发送失败")
                    self._log("%s 已通过好友验证（%s），%s。" %
                              (chat_name, account_name, status), "success" if sent else "warning")
                elif kind == "phone_status":
                    self._set_phone_status(item[1], item[2])
                elif kind == "accounts":
                    self._apply_accounts(item[1], item[2])
                elif kind == "account_nickname":
                    self._apply_account_nickname(item[1])
                elif kind == "groups":
                    self._apply_group_options(item[1], item[2], item[3])
                elif kind == "device_validity":
                    token, expire = item[1], str(item[2] or "未知")
                    if token == "device:" + self.device_id:
                        self.device_activated = True
                        self.device_expire_time = expire
                        self.auth_token = token
                        self.auth_user = AuthUser(token=token, nickname="设备授权")
                        self.device_status_var.set("已激活，" + expire + " 到期")
                        self.quota_label.grid_remove()
                        self.login_button.configure(text="续费", state="normal")
                elif kind == "device_status":
                    data, error = item[1], item[2]
                    if int(data.get("showCustomerService") or 0) == 1:
                        self.support_button.grid()
                    else:
                        self.support_button.grid_remove()
                    self.login_button.configure(text="续费" if data.get("activated") else "激活", state="normal")
                    self.device_activated = bool(data.get("activated"))
                    self.device_expire_time = str(data.get("expireTime") or "")
                    if self.device_activated:
                        self.auth_token = "device:" + self.device_id
                        self.auth_user = AuthUser(token=self.auth_token, nickname="设备授权")
                        self.device_status_var.set("已激活，" + (self.device_expire_time or "未知") + " 到期")
                        self.quota_label.grid_remove()
                        self._log("设备激活有效，到期时间：%s。" % (self.device_expire_time or "未知"), "success")
                    else:
                        self.auth_token = ""
                        self.auth_user = None
                        self.device_status_var.set("未激活" if not error else "激活状态读取失败")
                        self.quota_label.grid_remove()
                        self._log("设备未激活或状态读取失败%s" % (("：" + error) if error else "。"), "warning")
                    self._refresh_start_state()
                elif kind == "activation_done":
                    dialog, error, activate = item[1], item[2], item[3]
                    try:
                        if dialog.winfo_exists():
                            if error:
                                activate.configure(state="normal")
                                messagebox.showerror("激活失败", error, parent=dialog)
                            else:
                                dialog.grab_release()
                                dialog.destroy()
                                messagebox.showinfo("设备激活", "激活成功，有效期已更新。", parent=self.root)
                    except tk.TclError:
                        pass
                elif kind == "auth_qr":
                    self._apply_qr_image(item[1], item[2])
                elif kind == "auth_qr_status":
                    if (item[1] == self.login_attempt and self.qr_dialog is not None):
                        self.qr_status_var.set(item[2])
                elif kind == "auth_success":
                    self._apply_auth_success(item[1], item[2], item[3])
                elif kind == "auth_restored":
                    user, avatar_data, balance, vip_expire = item[1:]
                    self.auth_restore_pending = False
                    self.login_button.configure(text="激活", state="normal")
                    try:
                        _save_auth_session(user)
                    except Exception as exc:
                        self._log("更新本地登录状态失败：%s" % exc, "warning")
                    self._set_authenticated_user(user, avatar_data)
                    self.remaining_points = balance
                    vip_text = _vip_expire_text(vip_expire)
                    self.quota_var.set(
                        "剩余额度：%d\n会员到期时间：%s" % (balance, vip_text))
                    self._refresh_start_state()
                    self._log("已自动登录：%s" % user.nickname, "success")
                    self._log(
                        "当前剩余额度：%d，会员到期时间：%s。" %
                        (balance, vip_text), "success")
                elif kind == "auth_restore_failed":
                    message, invalid = item[1], item[2]
                    self.auth_restore_pending = False
                    self.login_button.configure(text="激活", state="normal")
                    if invalid:
                        _clear_auth_session()
                        self._log("上次登录已失效，请重新扫码登录。", "warning")
                    else:
                        self._log("暂时无法恢复上次登录：%s" % message, "warning")
                elif kind == "auth_error":
                    self._finish_qr_error(item[1], item[2])
                elif kind == "quota_balance":
                    token, balance, vip_expire, attempt = item[1], item[2], item[3], item[4]
                    if token == self.auth_token and (attempt == 0 or attempt == self.login_attempt):
                        self.remaining_points = balance
                        vip_text = _vip_expire_text(vip_expire)
                        self.quota_var.set("剩余额度：%d\n会员到期时间：%s" % (balance, vip_text))
                        self._log("当前剩余额度：%d，会员到期时间：%s。" % (balance, vip_text), "success")
                elif kind == "quota_error":
                    token, message, attempt = item[1], item[2], item[3]
                    if token == self.auth_token and (attempt == 0 or attempt == self.login_attempt):
                        self.quota_var.set("剩余额度：获取失败\n会员到期时间：未知")
                        self._log("读取用户额度失败：%s" % message, "warning")
                elif kind == "client_settings":
                    token, action, config, qr_data = item[1:]
                    if (token == self.auth_token
                            or (action == "support" and token is None)):
                        self._handle_client_settings(action, config, qr_data)
                elif kind == "client_settings_error":
                    token, action, message = item[1:]
                    if (token == self.auth_token
                            or (action == "support" and token is None)):
                        title = "联系客服" if action == "support" else "检查更新"
                        messagebox.showerror(title, message, parent=self.root)
                elif kind == "auth_verified":
                    config, token, error = item[1], item[2], item[3]
                    self.start_pending = False
                    if error:
                        still_current = token == self.auth_token or token == "device:" + self.device_id
                        if still_current and token.startswith("device:"):
                            self.auth_user = None
                            self.auth_token = ""
                            self.device_activated = False
                            self.device_status_var.set("未激活或已过期")
                            self.login_button.configure(text="激活", state="normal")
                            self.quota_label.grid_remove()
                        self._refresh_start_state()
                        self.status_var.set("空闲")
                        self._log("设备授权校验失败：%s" % error, "error")
                        if still_current:
                            self.open_activation_dialog()
                    elif token == "device:" + self.device_id or (self.auth_user is not None and token == self.auth_token):
                        self._begin_task(config, token)
                    else:
                        self.status_var.set("空闲")
                        self._refresh_start_state()
                elif kind == "quota_insufficient":
                    self.start_pending = False
                    self.status_var.set("额度不足")
                    self._refresh_start_state()
                    self._log("剩余额度不足，请联系客服。", "warning")
                    messagebox.showwarning("额度不足", "剩余额度不足，请联系客服。", parent=self.root)
                elif kind == "state":
                    if self._input_resume_pending and self.controller.active:
                        self._set_state(item[1], "已暂停")
                        self._log(item[2], "warning")
                elif kind == "task_state":
                    self._set_state(item[1], "已暂停" if item[1] == "paused" else "运行中")
                elif kind == "done":
                    self._task_done(*item[1:])
        except queue.Empty:
            pass
        self.root.after(100, self._poll_events)

    def _apply_accounts(self, accounts: List[LoggedAccount], error: str,
                        announce: bool = True) -> None:
        self.refresh_button.configure(state="normal")
        previous = self._selected_accounts()
        selected_ids = {account.account for account in previous}
        if not self.accounts:
            selected_ids = set(self._saved_account_ids)
            if not selected_ids and accounts:
                selected_ids.add(accounts[0].account)
        self.accounts = {item.display: item for item in accounts}
        self.account_checks = {item.account: tk.BooleanVar(value=item.account in selected_ids)
                               for item in accounts}
        preferred = next((item.display for item in accounts if item.account in selected_ids), "")
        self.account_var.set(preferred)
        self._render_account_controls()
        if accounts:
            if announce:
                visible_count = min(len(accounts), self.MAX_VISIBLE_ACCOUNTS)
                hidden_count = max(0, len(accounts) - visible_count)
                suffix = "，仅显示前 %d 个" % visible_count
                if hidden_count:
                    suffix += "（另有 %d 个不显示）" % hidden_count
                self._log("已发现 %d 个登录账号%s。" % (len(accounts), suffix), "success")
            if self.add_type_var.get() == "GROUP":
                self._ensure_groups_loaded()
        elif announce:
            self._log(error or "没有发现已登录的微信主窗口。", "error")

    def _apply_account_nickname(self, updated: LoggedAccount) -> None:
        accounts = list(self.accounts.values())
        changed = False
        for index, account in enumerate(accounts):
            if account.account == updated.account:
                if account.nickname != updated.nickname:
                    accounts[index] = updated
                    changed = True
                break
        if not changed:
            return
        self._apply_accounts(accounts, "", announce=False)
        self._log("已读取微信昵称：%s（%s）。" %
                  (updated.nickname, updated.wxid), "success")

    def _task_done(self, kind: str, text: str, sent: int,
                   failed: int, skipped: int) -> None:
        self.monitor.disarm()
        self.controller.finish()
        self._set_inputs_enabled(True)
        self._set_state("idle", "空闲")
        level = "success" if kind == "completed" else (
            "warning" if kind == "stopped" else "error")
        self._log("%s；已发送 %d，失败 %d，跳过 %d。" %
                  (text, sent, failed, skipped), level)
        if kind == "quota":
            messagebox.showwarning("额度不足", text, parent=self.root)

    def _set_inputs_enabled(self, enabled: bool) -> None:
        self._inputs_enabled = enabled
        state = "normal" if enabled else "disabled"
        for widget in self._input_widgets + self.account_buttons:
            widget.configure(state=state)
        self.login_button.configure(state=state)
        if hasattr(self, "profile_button"):
            self.profile_button.configure(state=state)
        self._update_timing_inputs()
        if enabled:
            self._refresh_start_state()

    def _set_state(self, state: str, label: str) -> None:
        self.status_var.set(label)
        states = {
            "idle": ("normal", "disabled", "disabled", "disabled"),
            "running": ("disabled", "normal", "normal", "disabled"),
            "paused": ("disabled", "normal", "disabled", "normal"),
            "stopping": ("disabled", "disabled", "disabled", "disabled"),
        }
        start, stop, pause, resume = states.get(state, states["idle"])
        if state == "idle" and self.start_pending:
            start = "disabled"
        self.start_button.configure(state=start)
        self.stop_button.configure(state=stop)
        self.pause_button.configure(state=pause)
        self.resume_button.configure(state=resume)

    def _refresh_start_state(self) -> None:
        if not self.controller.active:
            self.start_button.configure(
                state="normal" if not self.start_pending else "disabled")

    def _close(self) -> None:
        self.controller.stop()
        if self.login_cancel is not None:
            self.login_cancel.set()
        self.monitor.stop()
        self.root.destroy()


def main() -> None:
    """启动桌面界面。"""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    root = tk.Tk()
    PhoneFriendApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
