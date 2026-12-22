# -*- coding: utf-8 -*-
"""从可见会话列表筛选新消息并核对好友通过提示，不读取数据库。"""
from __future__ import annotations

import re
from datetime import datetime

ACCEPTANCE_TEXT = "我通过了你的朋友验证请求，现在我们可以开始聊天了"
PREVIEW_PREFIX = "我通过了你的朋友验证请求"


def _nodes(root, depth=6, limit=180):
    """有限遍历当前控件子树，避免失效控件或异常树阻塞任务。"""
    out, todo = [], [(root, 0)]
    while todo and len(out) < limit:
        ctrl, level = todo.pop(0)
        out.append(ctrl)
        if level < depth:
            todo.extend((child, level + 1) for child in ctrl.GetChildren())
    return out


def _text(ctrl):
    return str(ctrl.Name or "").strip()


def _tokens(ctrl):
    return list(dict.fromkeys(line.strip() for node in _nodes(ctrl)
                             for line in _text(node).splitlines() if line.strip()))


def _rect(ctrl):
    r = ctrl.BoundingRectangle
    if r.right <= r.left or r.bottom <= r.top:
        raise ValueError("控件没有有效可见区域")
    return r


def _visible(ctrl, parent):
    if getattr(ctrl, "IsOffscreen", False):
        return False
    r, p = _rect(ctrl), _rect(parent)
    return r.bottom > p.top and r.top < p.bottom and r.right > p.left and r.left < p.right


def _unread_count(cell, name):
    """只把会话行内的短数字控件当作未读角标。"""
    values = []
    for node in _nodes(cell):
        text = _text(node)
        if text == name:
            continue
        if re.fullmatch(r"\d{1,3}\+?", text) and _visible(node, cell):
            values.append(int(text.rstrip("+")))
        elif re.fullmatch(r"(?:未读(?:消息)?\s*[:：]?\s*\d+\+?|\d+\s*条未读消息)", text):
            match = re.search(r"\d+", text)
            values.append(int(match.group(0)))
    return max(values, default=0)


def display_time(text, now):
    """只认明确的当天时分或完整日期，不把昨天、星期等标签猜成今天。"""
    text = text.strip()
    match = re.fullmatch(r"(?:今天\s*)?(\d{1,2}):(\d{2})", text)
    if match:
        try:
            return now.replace(hour=int(match[1]), minute=int(match[2]), second=0, microsecond=0)
        except ValueError:
            return None
    for fmt in ("%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M", "%Y年%m月%d日 %H:%M"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            pass
    return None


def _session_rows(ops, checkpoint):
    checkpoint()
    ops.close_transients()
    ops._clear_search()
    if not ops.uia.back_to_chat_tab(require_list=True):
        raise ValueError("微信会话列表尚未显示")
    win = ops.main_window()
    sessions = ops._find_by_aid(win, "session_list")
    if sessions is None:
        raise ValueError("未找到微信会话列表")
    rows = []
    for cell in sessions.GetChildren():
        checkpoint()
        if not _visible(cell, sessions):
            continue
        tokens = _tokens(cell)
        if not tokens:
            continue
        # 会话名为首行；同时记录会话内未读数，不能把导航栏总角标用于身份匹配。
        preview = next((text for text in tokens if text.startswith(PREVIEW_PREFIX)), "")
        clock = next((text for text in tokens if re.search(r"\d{1,2}:\d{2}$", text)), "")
        unread = _unread_count(cell, tokens[0])
        rows.append({"name": tokens[0], "preview": preview, "clock": clock, "unread": unread,
                     "cell": cell, "fingerprint": (tokens[0], clock, preview, unread)})
    return rows


class UiaAcceptanceReader:
    """每轮每个执行账号只扫描一次可见会话；本次申请前先建立基线。"""

    def __init__(self):
        self._claimed = set()

    def snapshot(self, ops, checkpoint):
        try:
            rows = _session_rows(ops, checkpoint)
            return {"ok": True, "rows": frozenset(row["fingerprint"] for row in rows)}
        except (ValueError, OSError, AttributeError) as exc:
            return {"ok": False, "rows": frozenset(), "reason": str(exc)}

    def check_many(self, items, contexts, checkpoint, usable, now=None):
        results, grouped = {}, {}
        for item in items:
            results[id(item)] = {"accepted": False, "reason": "等待会话列表出现本次好友通过提示"}
            grouped.setdefault(item.account_id, []).append(item)
        current = now or datetime.now()
        for account_id, pending_items in grouped.items():
            checkpoint()
            context = contexts.get(account_id)
            if context is None or not usable(context[0]):
                for item in pending_items:
                    results[id(item)]["reason"] = "执行账号暂停或窗口不可用，稍后重试"
                continue
            account, ops = context
            try:
                ops._raise(account.hwnd)
                risk = ops.detect_risk_control()
                if risk:
                    raise RuntimeError("好友通过检测时发现账号限制，已停止操作：" + str(risk))
                rows = _session_rows(ops, checkpoint)
                for item in pending_items:
                    if item.ui_baseline is None:
                        results[id(item)]["reason"] = "缺少申请前会话列表基线，暂不自动打招呼"
                        continue
                    if not item.expected_remark or item.sent_at <= 0:
                        results[id(item)]["reason"] = "缺少申请备注或发送时间，暂不自动打招呼"
                        continue
                    if item.target_type == "PHONE" and not re.search(
                            re.escape(item.target_id) + r"(?:_\d{8})?$", item.expected_remark):
                        results[id(item)]["reason"] = "申请备注未包含手机号后缀，暂不自动打招呼"
                        continue
                    matches = [row for row in rows if row["name"] == item.expected_remark]
                    if len(matches) != 1:
                        if len(matches) > 1:
                            results[id(item)]["reason"] = "可见会话备注重名，暂不自动打招呼"
                        else:
                            results[id(item)]["reason"] = "已扫描 %d 条可见会话，未找到本次申请的完整备注" % len(rows)
                        continue
                    row = matches[0]
                    baseline_unread = max((fp[3] for fp in item.ui_baseline
                                           if len(fp) > 3 and fp[0] == row["name"]), default=0)
                    new_unread = row["unread"] > baseline_unread
                    if not row["preview"].startswith(PREVIEW_PREFIX) and not new_unread:
                        continue
                    if row["fingerprint"] in item.ui_baseline:
                        results[id(item)]["reason"] = "忽略申请前已存在的通过提示"
                        continue
                    shown = display_time(row["clock"], current)
                    started = datetime.fromtimestamp(item.sent_at).replace(second=0, microsecond=0)
                    if shown is None or not started <= shown <= current:
                        results[id(item)]["reason"] = "会话时间不能确认在本次申请之后，暂不打招呼"
                        continue
                    key = (account_id, item.expected_remark, row["clock"], row["preview"])
                    if key in self._claimed:
                        results[id(item)]["reason"] = "本次通过提示已处理，忽略重复触发"
                        continue
                    # 控件只用于当前这次观察，进入发送阶段前重新扫描，不能长期缓存引用。
                    results[id(item)] = {"accepted": True, "source": "visible_session",
                        "chat_name": row["name"], "fingerprint": row["fingerprint"],
                        "clock": row["clock"], "unread": row["unread"],
                        "username": item.target_id if item.target_type == "GROUP" else ""}
            except (ValueError, OSError, AttributeError) as exc:
                for item in pending_items:
                    results[id(item)] = {"accepted": False, "reason": "会话列表读取失败：" + str(exc)}
        return results

    def claim(self, pending, confirmation):
        key = (pending.account_id, confirmation["chat_name"], confirmation["clock"],
               confirmation["fingerprint"][2])
        if key in self._claimed:
            return False
        self._claimed.add(key)
        return True


def confirm_visible_message(ops, pending, checkpoint, confirmation):
    """重新定位候选会话，核对完整提示、当天时间及左侧气泡后才允许发送。"""
    if confirmation.get("source") != "visible_session" or not confirmation.get("accepted"):
        return {"accepted": False, "reason": "缺少界面通过提示证据"}
    name = confirmation.get("chat_name")
    if not name or name != pending.expected_remark:
        return {"accepted": False, "reason": "通过提示与本次申请备注不匹配"}
    rows = _session_rows(ops, checkpoint)
    matches = [row for row in rows if row["name"] == name]
    if len(matches) != 1 or matches[0]["fingerprint"] != confirmation.get("fingerprint"):
        return {"accepted": False, "reason": "候选会话已变化，稍后重新检查"}
    checkpoint()
    # 优先调用目标会话项的 UIA Invoke，避免窗口前方的其他窗口截获坐标点击。
    invoked = False
    try:
        pattern = matches[0]["cell"].GetInvokePattern()
        if pattern is not None:
            checkpoint()
            pattern.Invoke()
            invoked = True
    except Exception:
        invoked = False
    if not invoked:
        result = ops._click(ops.main_window().NativeWindowHandle, matches[0]["cell"])
        if not result.get("ok"):
            return {"accepted": False, "reason": result.get("reason", "会话未打开")}
    # 微信切换会话后，标题与输入框的 UIA 节点可能分批出现。短时轮询，
    # 避免仅因固定的 0.7 秒内控件尚未加载，就错过刚收到的通过提示。
    import time
    deadline = time.monotonic() + 3.0
    actual_name = None
    has_input = False
    while True:
        checkpoint()
        actual_name = ops.uia.current_chat()
        has_input = ops.uia._chat_input() is not None
        if actual_name == name and has_input:
            break
        if time.monotonic() >= deadline:
            return {"accepted": False,
                    "reason": "会话未就绪（期望标题：%s，当前标题：%s，输入框：%s）" %
                              (name, actual_name or "未识别", "已找到" if has_input else "未找到")}
        time.sleep(0.2)
    messages = ops.uia._message_list()
    if messages is None:
        return {"accepted": False, "reason": "未找到当前聊天消息列表"}
    now = datetime.now()
    started = datetime.fromtimestamp(pending.sent_at).replace(second=0, microsecond=0)
    separator = None
    for row in messages.GetChildren():
        checkpoint()
        if not _visible(row, messages):
            continue
        texts = _tokens(row)
        # 单独的时间分隔行决定后面消息的时间，历史日期会清除旧的当天时间。
        if row.ClassName == "mmui::ChatItemView":
            separator = next((display_time(text, now) for text in texts if display_time(text, now)), None)
            continue
        if row.ClassName != "mmui::ChatTextItemView":
            continue
        if not any(text.rstrip("。！!") == ACCEPTANCE_TEXT for text in texts):
            continue
        if separator is None or not started <= separator <= now:
            continue
        # 只认左侧收到的文本气泡，避免自己发出的相同话术触发。
        matching = [node for node in _nodes(row) if _text(node).rstrip("。！!") == ACCEPTANCE_TEXT]
        area = _rect(messages)
        if not any(_visible(node, messages) and
                   (_rect(node).left + _rect(node).right) < (area.left + area.right)
                   for node in matching):
            continue
        pending.matched_wxid = confirmation.get("username", "")
        return {"accepted": True, "chat_name": name, "reason": "界面完整通过提示已核对"}
    return {"accepted": False, "reason": "未在可见消息中确认本次收到的完整通过提示及时间"}
