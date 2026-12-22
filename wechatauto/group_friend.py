# -*- coding: utf-8 -*-
"""群成员加好友：打开群 → 右上角「…」→ 搜索群成员 → 资料卡 → 添加到通讯录 → 发送。

界面走法（微信 4.1.15.53 / 2026-10-20 逐层实测）::

    群聊标题栏右侧「聊天信息」（mmui::XButton, Name='聊天信息'）
      → 右侧浮出 mmui::ChatRoomMemberInfoView（**在主窗树里，不是独立窗口**）
         顶部 XSearchField 的 EditControl(Name='搜索') —— 就是「搜索群成员」
         成员格 QFReuseGridWidget(aid=chat_member_list) 里是 mmui::ChatMemberCell
      → 输入名字后列表换成 StickyHeaderRecyclerListView，结果行 mmui::XTableCell
      → 点结果行 → 独立顶层小窗 mmui::ProfileUniquePop（title='Weixin'）

三条实测结论（写代码前先记住）：

1. **搜索结果可能有多行**（搜「小明」会同时出现妈妈/爸爸）。要取**视觉上第一行**：
   Qt 回收列表的 ``GetChildren()`` 顺序不等于屏幕顺序，按 ``BoundingRectangle.top``
   排序后取最上面那条，不能按树遍历顺序取。
2. 非好友的资料卡底部只有一颗 ``mmui::ProfileBottomButton``，Name='添加到通讯录'
   （aid=``content_v_view.ProfileActionUi.add_friend_button``）；已是好友的是
   「发消息 / 语音聊天 / 视频聊天」三颗，**没有这颗按钮**。所以它同时是好友判据。
3. 点「添加到通讯录」之后弹的是 ``mmui::VerifyFriendWindow``（标题「申请添加朋友」），
   留言框是 Name='发送添加朋友申请'，底部按钮是**「确定 / 取消」**——没有「发送」
   （2026-10-23 真机跑完整流程确认）。老版本叫「发送」，两个都认。
   申请发出后 ``general.db:FMessageTable`` 会多一行 ``is_sender_=1``、``scene_=14``
   的记录，可用它独立回读。找不到按钮就明确失败，绝不盲点。

安全边界：``probe`` 只导航到资料卡并读按钮，不点「添加到通讯录」；``add`` 才点，
``dry_run=True`` 时退化成 probe。
"""

from __future__ import annotations

import time
from typing import Dict, List, Optional, Sequence, Tuple

from wechatauto import rhythm
from wechatauto.labels import (
    LabelOps,
    _press,
    _result,
    _USER32,
    VK_CONTROL,
    VK_V,
)
from wechatauto.logger import wxlog
from wechatauto.friend_task import format_remark

QT_SHELL_CLS = "Qt51514QWindowIcon"
PANEL_CLS = "mmui::ChatRoomMemberInfoView"
INFO_BTN_NAME = "聊天信息"
SEARCH_BOX_NAME = "搜索"
RESULT_ROW_CLS = "mmui::XTableCell"
PROFILE_POP_CLS = "mmui::ProfileUniquePop"
LABEL_POPOVER_CLS = "mmui::LabelPopover"
LABEL_CELL_CLS = "mmui::LabelCellView"
ADD_BTN_NAME = "添加到通讯录"
ADD_BTN_AID = "add_friend_button"
FRIEND_BTN_NAME = "发消息"
FRIEND_BTN_AID = "foot_button_view.chat_img_button"
SEND_BTN_NAME = "发送"
# 实测（微信 4.1.15.53，2026-10-23 真机）：好友申请框
# mmui::VerifyFriendWindow（标题「申请添加朋友」）底部是「确定/取消」两颗，
# **没有「发送」**；旧版本是「发送」。两处都认，防止改版又断。
SEND_BTN_NAMES = (SEND_BTN_NAME, "确定")
REQUEST_HINT = "发送添加朋友申请"
REMARK_EDIT_NAME = "修改备注"
LABEL_EDIT_NAME = "修改标签"
LABEL_EDIT_NAMES = (LABEL_EDIT_NAME, "搜索或创建标签")
SECURITY_RISK_PHRASES = (
    "当前账号存在安全风险",
    "账号存在安全风险",
    "部分功能暂时无法正常使用",
    "微信团队",
)
RISK_CONTROL_PHRASES = (
    "操作频繁",
    "操作过于频繁",
    "频繁操作",
    "添加好友过于频繁",
    "请稍后再试",
    "已达上限",
    "达到上限",
    "账号存在异常",
    *SECURITY_RISK_PHRASES,
)


def append_remark(existing: str, suffix: str) -> str:
    """保留原备注并追加内容；已包含时不重复追加。"""
    existing = (existing or "").strip()
    suffix = (suffix or "").strip()
    if not suffix or suffix in existing:
        return existing
    return (existing + " " + suffix).strip()


def find_security_risk_text(names: Sequence[str]) -> Optional[str]:
    """识别需要长时间停用当前账号的安全风险提示。"""
    for name in names:
        text = (name or "").strip()
        if any(phrase in text for phrase in SECURITY_RISK_PHRASES):
            return text
    return None


def find_risk_control_text(names: Sequence[str]) -> Optional[str]:
    """从界面文字中识别微信明确的频控或账号限制提示。"""
    for name in names:
        text = (name or "").strip()
        for phrase in RISK_CONTROL_PHRASES:
            if phrase in text:
                return text
    return None


class GroupAddFriendOps(LabelOps):
    """群成员加好友。脚手架（抬窗/落点归属校验/搜索粘贴）全部复用 :class:`LabelOps`。"""

    # 资料页中的视频号内容会异步加载并把底部按钮向下推。先完整观察一段时间，
    # 再要求按钮连续稳定，避免在首屏短暂稳定时点到旧坐标。
    add_button_settle_delay = 2.5
    add_button_poll_interval = 0.2
    add_button_stable_samples = 4
    add_button_wait_timeout = 6.0

    # ------------------------------------------------------------------ 找窗
    def main_window(self):
        win = self.uia._win
        if win is None and self.uia.ensure_window():
            win = self.uia._win
        return win

    def restore_task_window(self) -> bool:
        """恢复并置前当前绑定账号的窗口，供遮挡失败后重新定位使用。"""
        try:
            win = self.main_window()
            if win is None or not win.NativeWindowHandle:
                return False
            return bool(self._raise(win.NativeWindowHandle))
        except Exception as exc:
            wxlog.warning("恢复当前微信窗口失败：%s", exc)
            return False

    def _top_windows(self) -> List[Tuple[int, object]]:
        """同进程可见顶层窗 [(hwnd, control)]（资料卡、好友申请框都在这里找）。"""
        if _USER32 is None:
            return []
        try:
            import win32gui, win32process
            from wechatauto.uia_driver import _HAS_WIN32
            if not _HAS_WIN32:
                return []
            pid = self.uia._win.ProcessId
            found: List[int] = []

            def cb(hwnd, _):
                try:
                    if not win32gui.IsWindowVisible(hwnd):
                        return True
                    _tid, wpid = win32process.GetWindowThreadProcessId(hwnd)
                    if wpid == pid:
                        found.append(int(hwnd))
                except Exception:
                    pass
                return True

            win32gui.EnumWindows(cb, None)
        except Exception as e:
            wxlog.debug("枚举顶层窗失败：%s", e)
            return []
        out = []
        for hwnd in found:
            try:
                out.append((hwnd, self._control(hwnd)))
            except Exception:
                continue
        return out

    def _find_by_aid(self, root, suffix: str):
        """按 AutomationId 尾部找（改版把 Name 改掉时的兜底）。"""
        from wechatauto.uia_driver import _find_by
        return _find_by(root, lambda c: (c.AutomationId or "").endswith(suffix),
                        max_depth=30)

    def _top_by_class(self, cls: str) -> Optional[Tuple[int, object]]:
        for hwnd, ctrl in self._top_windows():
            try:
                if (ctrl.ClassName or "") == cls:
                    return hwnd, ctrl
            except Exception:
                continue
        return None

    def _wait_top(self, cls: str, timeout: float = 4.0,
                  exclude: Optional[Sequence[int]] = None) -> Optional[Tuple[int, object]]:
        skip = set(exclude or ())
        deadline = time.time() + timeout
        while time.time() < deadline:
            for hwnd, ctrl in self._top_windows():
                if hwnd in skip:
                    continue
                try:
                    if (ctrl.ClassName or "") == cls:
                        return hwnd, ctrl
                except Exception:
                    continue
            rhythm.nap(0.2)
        return None

    def close_card(self) -> None:
        """关掉还开着的资料卡（只按 Esc，不点任何按钮）。"""
        pop = self._top_by_class(PROFILE_POP_CLS)
        if pop is not None:
            try:
                pop[1].SendKeys("{Esc}")
            except Exception:
                pass
            rhythm.nap(0.4)

    # ------------------------------------------------------------------ 导航
    def open_group(self, group: str) -> Dict:
        """打开群聊（已在该群就不动，避免把用户正看的会话切走）。"""
        group = (group or "").strip()
        if not group:
            return _result(False, "no-group：微信群名称为空")
        if "@chatroom" in group.casefold():
            return _result(False, "no-group：请传入微信群显示名称，不要传内部群 wxid")
        win = self.main_window()
        if win is None:
            return _result(False, "no-uia：UIA 树不可用（微信未登录/未热激活）")
        cur = self.uia.current_chat() or ""
        if cur == group:
            self._raise(win.NativeWindowHandle)
            return _result(True, "ok", opened=False, chat=cur)
        ok = False
        try:
            ok = bool(self.uia.open_chat(group))
        except Exception as e:
            wxlog.warning("open_chat(%r) 异常：%s", group, e)
        if not ok:
            # 有的版本 open_chat 返回 False 但界面已经切过去了
            ok = (self.uia.current_chat() or "") == group
        if not ok:
            return _result(False, "no-group：打不开群聊 %r（搜索没结果/搜到了别的东西）" % group)
        rhythm.nap(0.6)
        self._raise(win.NativeWindowHandle)
        return _result(True, "ok", opened=True, chat=group)

    def open_panel(self, timeout: Optional[float] = None) -> Dict:
        """打开右侧群成员面板（已开着就复用）。"""
        win = self.main_window()
        if win is None:
            return _result(False, "no-uia：UIA 树不可用")
        panel = self._find(win, (), cls=PANEL_CLS)
        if panel is not None:
            return _result(True, "ok", already=True)
        btn = self._find(win, (INFO_BTN_NAME,), cls="mmui::XButton", contains=False)
        if btn is None:
            return _result(False, "no-button：找不到标题栏「%s」按钮" % INFO_BTN_NAME)
        r = self._click(win.NativeWindowHandle, btn)
        if not r["ok"]:
            return r
        deadline = time.time() + (timeout or self.appear_timeout)
        while time.time() < deadline:
            panel = self._find(win, (), cls=PANEL_CLS)
            if panel is not None:
                return _result(True, "ok", already=False)
            rhythm.nap(0.2)
        return _result(False, "no-panel：点了「%s」但群成员面板没出来" % INFO_BTN_NAME)

    # ------------------------------------------------------------------ 搜索
    def _type_text(self, ctrl, text: str) -> bool:
        """把文字贴进控件（剪贴板 + Ctrl+V）。测试里替换掉，避免真按键。"""
        try:
            ctrl.SendKeys("{Ctrl}a")
            self.uia._clip_set(text)
            _press(VK_CONTROL, VK_V)
            return True
        except Exception as e:
            wxlog.debug("粘贴失败：%s", e)
            return False

    def _panel_box(self, panel):
        return self._find(panel, (SEARCH_BOX_NAME,), cls="XValidatorTextEdit",
                          contains=False)

    def search_member(self, panel, member: str) -> Dict:
        """在群成员搜索框里输入名字，返回按屏幕位置排序后的结果行。

        先点一下输入框再 SetValue：鼠标从面板按钮移到输入框是一次正常的
        人手动作（随机落点 + 曲线轨迹，见 ``LabelOps._click``），比“词凭空
        出现在框里”自然。SetValue 不产生逐字按键，和库里其它搜索框一致。
        """
        box = self._panel_box(panel)
        if box is None:
            return _result(False, "no-search-box：群成员面板里找不到搜索输入框")
        clicked = self._click(self.main_window().NativeWindowHandle, box)
        ok = self.uia._set_text(box, member)
        if not ok:
            if not clicked["ok"]:
                return clicked
            if not self._type_text(box, member):
                return _result(False, "type-failed：搜索词没贴进去")
        deadline = time.time() + 3.0
        rows: List = []
        last_sig = None
        while time.time() < deadline:
            rows = self._result_rows(panel)
            sig = tuple((c.Name or "", c.BoundingRectangle.top) for c in rows)
            # 连续两次读到同一批结果才算稳定：批量加人时上一轮的行会残留在树里
            # 一两百毫秒，拿到就走会选中上一个人。
            if rows and sig == last_sig:
                break
            last_sig = sig
            rhythm.nap(0.25)
        if not rows:
            return _result(False, "no-result：搜索 %r 没有结果" % member)
        return _result(True, "ok", rows=rows, row=rows[0], text=member)

    def _result_rows(self, panel) -> List:
        """结果行按**视觉顺序**（上→下）返回；Qt 列表的子节点顺序不可信。"""
        rows = self._rows(panel, RESULT_ROW_CLS)
        if len(rows) <= 1:
            return rows
        def key(c):
            try:
                r = c.BoundingRectangle
                return (r.top, r.left)
            except Exception:
                return (1 << 30, 1 << 30)
        return sorted(rows, key=key)

    def open_card(self, row) -> Dict:
        """点结果行，等资料卡小窗；只导航，不点任何底部按钮。"""
        win = self.main_window()
        if win is None:
            return _result(False, "no-uia：UIA 树不可用")
        self.close_card()
        r = self._click(win.NativeWindowHandle, row)
        if not r["ok"]:
            return r
        pop = self._wait_top(PROFILE_POP_CLS, timeout=3.0)
        if pop is None:
            return _result(False, "no-card：点了成员行但资料卡没出来")
        return _result(True, "ok", hwnd=pop[0], card=pop[1],
                       row_name=(row.Name or "").strip())

    def card_state(self, card) -> Dict:
        """读资料卡底部按钮。add=可加好友，friend=已是好友，两者都没有=认不出。"""
        add = self._find(card, (ADD_BTN_NAME,), cls="mmui::ProfileBottomButton",
                         contains=False)
        friend = self._find(card, (FRIEND_BTN_NAME,), cls="mmui::ProfileBottomButton",
                            contains=False)
        if add is None:
            add = self._find_by_aid(card, ADD_BTN_AID)
        if friend is None:
            friend = self._find_by_aid(card, FRIEND_BTN_AID)
        names = self._names(card, 120)
        out = {
            "ok": True,
            "add": add is not None,
            "friend": friend is not None,
            "names": names[:20],
        }
        risk = find_risk_control_text(names)
        if risk:
            out.update(ok=False, add=False, friend=False, added=False,
                       risk_control=True, reason="risk-control：" + risk)
            wxlog.warning("添加朋友页面检测到限制提示：%s", risk)
            return out
        if add is not None:
            out["reason"] = "ok"
            out["add_btn"] = add
        elif friend is not None:
            out["reason"] = "already-friend"
            out["friend_btn"] = friend
        else:
            out["ok"] = False
            out["reason"] = "unknown-card：资料卡上既没有「添加到通讯录」也没有「发消息」"
        return out

    # ------------------------------------------------------------------ 加好友
    def find_request_dialog(self, before: Sequence[int], card_hwnd: int,
                            card, timeout: float = 5.0) -> Tuple[Optional[int], Optional[object], List[str]]:
        """点完「添加到通讯录」后找好友申请框。

        先看点击后**新出现**的顶层窗（按类名不写死：任何新窗都可能），再退一步
        看资料卡本身有没有变成申请框。返回 ``(hwnd, 控件, 新窗类名列表)``。
        """
        skip = set(before)
        deadline = time.time() + timeout
        seen: List[str] = []
        fallback = None
        while time.time() < deadline:
            for hwnd, ctrl in self._top_windows():
                if hwnd in skip or hwnd == card_hwnd:
                    continue
                try:
                    cls = ctrl.ClassName or ""
                except Exception:
                    continue
                if cls not in seen:
                    seen.append(cls)
                if self._find(ctrl, SEND_BTN_NAMES, cls="Button",
                              contains=False) is not None:
                    return hwnd, ctrl, seen
                if fallback is None and self._looks_like_request(ctrl):
                    fallback = (hwnd, ctrl)
            rhythm.nap(0.2)
        if fallback is not None:
            return fallback[0], fallback[1], seen
        # 兜底：申请框可能就是把资料卡那块内容换掉（同一颗窗）
        if card is not None:
            btn = self._find(card, SEND_BTN_NAMES, cls="Button", contains=False)
            if btn is not None:
                return card_hwnd, card, seen
        return None, None, seen

    def _looks_like_request(self, ctrl) -> bool:
        """没有被识别出「发送」时，按类名/标题/留言框名猜是不是好友申请框。"""
        try:
            if (any(k in (ctrl.ClassName or "") for k in
                       ("AddFriend", "FriendRequest", "VerifyFriend"))
                    or any(k in (ctrl.Name or "") for k in ("添加朋友", "好友申请"))):
                return True
        except Exception:
            pass
        return self._find(ctrl, (REQUEST_HINT,), cls="Edit", contains=False) is not None

    def _fresh_add_button(self, card):
        """从当前控件树重新取一次「添加到通讯录」按钮。"""
        fresh = self._find_by_aid(card, ADD_BTN_AID)
        if fresh is None:
            fresh = self._find(card, (ADD_BTN_NAME,),
                               cls="mmui::ProfileBottomButton", contains=False)
        if fresh is None:
            fresh = self._find(card, (ADD_BTN_NAME,),
                               cls="mmui::XOutlineButton", contains=False)
        return fresh

    @staticmethod
    def _control_rect(ctrl) -> Optional[Tuple[int, int, int, int]]:
        """读取有效的控件矩形；控件失效或滚出可视区时返回 ``None``。"""
        try:
            rect = ctrl.BoundingRectangle
            values = (int(rect.left), int(rect.top),
                      int(rect.right), int(rect.bottom))
        except Exception:
            return None
        if values[2] <= values[0] or values[3] <= values[1]:
            return None
        return values

    @staticmethod
    def _monotonic() -> float:
        return time.monotonic()

    def _wait_for_layout(self, seconds: float) -> None:
        time.sleep(max(0.0, seconds))

    def _activate_add_button(self, card_hwnd: int, card, _add) -> Dict:
        """等待视频号首轮加载且按钮停止移动后，再点击最新位置。

        手机号资料页先画基本资料，随后可能插入视频号详情并把底部按钮向下推。这里
        先观察一段固定时间，再连续读取当前控件树；按钮矩形稳定后才点击中央区域。
        点击前还会重新读取一次，确认控件没有再次移动。微信虽暴露
        InvokePattern，但实测调用成功后事件会被吞，不能拿它替代坐标点击。
        """
        started_at = self._monotonic()
        settle_at = started_at + self.add_button_settle_delay
        deadline = started_at + self.add_button_wait_timeout
        stable_count = 0
        previous = None
        fresh = None
        while self._monotonic() < deadline:
            candidate = self._fresh_add_button(card)
            current = self._control_rect(candidate) if candidate is not None else None
            observing = self._monotonic() < settle_at
            if observing:
                stable_count = 0
            elif current is not None and current == previous:
                stable_count += 1
            elif current is not None:
                stable_count = 1
            else:
                stable_count = 0
            previous = current
            fresh = candidate
            if stable_count >= self.add_button_stable_samples:
                latest = self._fresh_add_button(card)
                latest_rect = self._control_rect(latest) if latest is not None else None
                if latest_rect == previous:
                    fresh = latest
                    break
                previous = latest_rect
                fresh = latest
                stable_count = 1 if latest_rect is not None else 0
            self._wait_for_layout(self.add_button_poll_interval)
        if fresh is None or previous is None:
            risk = self.detect_risk_control((card,))
            if risk:
                return _result(False, "risk-control：%s" % risk, risk_control=True)
            return _result(False, "no-add-button：添加按钮在点击前消失")
        if stable_count < self.add_button_stable_samples:
            return _result(False, "unstable-add-button：添加按钮仍在移动，未点击")

        left, top, right, bottom = previous
        x = (left + right) // 2
        y = (top + bottom) // 2
        result = self._click(card_hwnd, fresh, at=(x, y), raise_it=False)
        if result["ok"]:
            result["activation"] = "stable-coordinate"
        return result

    def detect_security_risk(self, extra: Sequence[object] = ()) -> Optional[str]:
        """扫描当前微信主窗口和提示窗中的安全风险文案。

        微信团队发来的安全风险消息属于聊天内容，不一定会弹出独立窗口，
        因此这里仅针对安全风险关键词读取主窗口，避免把普通聊天内容当成风控。
        """
        controls = list(extra)
        try:
            main = self.main_window()
        except Exception:
            main = None
        if main is not None:
            controls.append(main)
        for _hwnd, ctrl in self._top_windows():
            if all(ctrl is not item for item in controls):
                controls.append(ctrl)
        names: List[str] = []
        for ctrl in controls:
            try:
                names.extend(self._names(ctrl, 400))
            except Exception:
                continue
        return find_security_risk_text(names)

    def detect_risk_control(self, extra: Sequence[object] = ()) -> Optional[str]:
        """检查申请相关弹窗中的风控提示，不扫描微信主窗口聊天内容。"""
        controls = list(extra)
        for _hwnd, ctrl in self._top_windows():
            try:
                if (ctrl.ClassName or "") == "mmui::MainWindow":
                    continue
            except Exception:
                continue
            if all(ctrl is not item for item in controls):
                controls.append(ctrl)
        names: List[str] = []
        for ctrl in controls:
            try:
                names.extend(self._names(ctrl, 160))
            except Exception:
                continue
        return find_risk_control_text(names)

    def dismiss_blocking_popups(self, frequency_only: bool = False) -> int:
        """只关闭当前微信进程可识别的提示框，不点击申请确认或其他应用窗口。"""
        closed = 0
        for hwnd, ctrl in self._top_windows():
            try:
                cls = ctrl.ClassName or ""
                title = (ctrl.Name or "").strip()
                if cls == "mmui::MainWindow" or any(
                        word in cls for word in ("Profile", "VerifyFriend", "FriendRequest", "AddFriend")):
                    continue
                names = self._names(ctrl, 120)
                risk = find_risk_control_text(names)
                if frequency_only and not risk:
                    continue
                # 仅处理提示类弹窗；登录、支付、文件或申请表单不得自动确认。
                if not risk and title not in ("提示", "温馨提示", "操作提示", "系统提示"):
                    continue
                if any(word in text for text in names for word in (
                        "扫码登录", "付款", "支付密码", "转账", "安全验证", "验证码")):
                    continue
                button = self._find(ctrl, ("我知道了", "知道了", "关闭", "取消"),
                                    cls="Button", contains=False)
                if button is None and risk:
                    button = self._find(ctrl, ("确定", "确认"), cls="Button", contains=False)
                if button is not None:
                    result = self._click(hwnd, button, raise_it=False)
                    if not result.get("ok"):
                        continue
                else:
                    ctrl.SendKeys("{Esc}")
                self._wait_for_layout(0.3)
                remaining = {handle for handle, _ in self._top_windows()}
                if hwnd not in remaining:
                    closed += 1
                    wxlog.info("已关闭微信提示弹窗：HWND=0x%x class=%s title=%r risk=%r",
                               hwnd, cls, title, risk)
            except Exception as exc:
                wxlog.debug("关闭微信提示弹窗失败：HWND=0x%x error=%r", hwnd, exc)
        return closed

    def _request_edit(self, dlg, name: str):
        """按名称精确定位好友申请窗口中的编辑框。"""
        return self._find(dlg, (name,), cls="Edit", contains=False)

    def _fresh_dialog(self, hwnd: int, fallback=None):
        """重新取得好友申请窗口控件，避免输入后继续使用已经失效的 Qt 节点。"""
        try:
            fresh = self._control(hwnd)
            if fresh is not None:
                return fresh
        except Exception as exc:
            wxlog.debug("刷新好友申请窗口控件失败：HWND=0x%x error=%r", hwnd, exc)
        return fallback

    def _request_label_action(self, dlg):
        """兼容不同微信版本的标签入口控件。"""
        # 4.1.x：Name='修改标签'，ClassName='mmui::XHBoxView'。
        action = self._find(dlg, (LABEL_EDIT_NAME,), cls="mmui::XHBoxView",
                            contains=False)
        if action is not None:
            return action
        # 4.2.1.9：界面文案变为“搜索或创建标签...”，控件类也会变化。
        return self._find(dlg, LABEL_EDIT_NAMES, contains=True)

    def _wait_request_label_action(self, hwnd: int, dlg, timeout: float = 3.0):
        """等待备注输入后的控件树重建，并返回新的弹窗根节点和标签入口。"""
        deadline = time.time() + timeout
        current = dlg
        while time.time() < deadline:
            current = self._fresh_dialog(hwnd, current)
            action = self._request_label_action(current)
            if action is not None:
                return current, action
            rhythm.nap(0.2)
        return current, None

    @staticmethod
    def _value(ctrl) -> str:
        """读取编辑框 ValuePattern，控件未进入编辑态时返回空串。"""
        try:
            pattern = ctrl.GetValuePattern()
            return (pattern.Value or "") if pattern is not None else ""
        except Exception:
            return ""

    def _set_request_text(self, hwnd: int, ctrl, text: str,
                          field: str) -> Dict:
        """聚焦并覆盖好友申请窗口中的一个文本字段。"""
        clicked = self._click(hwnd, ctrl, raise_it=False)
        if not clicked["ok"]:
            return clicked
        if not self._type_text(ctrl, text):
            return _result(False, "type-failed：%s没有写入" % field)
        rhythm.nap(0.25)
        return _result(True, "ok")

    def _select_request_label(self, hwnd: int, dlg, label: str) -> Dict:
        """打开标签弹层并选择精确或唯一包含匹配的标签。"""
        dlg, button = self._wait_request_label_action(hwnd, dlg)
        if button is None:
            names = self._names(dlg, 200) if dlg is not None else []
            wxlog.warning(
                "好友申请标签入口未找到：HWND=0x%x names=%r", hwnd, names)
            return _result(False, "no-label-button：找不到好友申请里的标签入口",
                           controls=names)
        before = {h for h, _ctrl in self._top_windows()}
        clicked = self._click(hwnd, button, raise_it=False)
        if not clicked["ok"]:
            return clicked
        pop = self._wait_top(LABEL_POPOVER_CLS, timeout=3.0, exclude=before)
        if pop is None:
            # 弹层可能复用了旧 hwnd，去掉 exclude 再找一次。
            pop = self._wait_top(LABEL_POPOVER_CLS, timeout=1.0)
        if pop is None:
            return _result(False, "no-label-popover：点了标签但选择层没有出现")
        pop_hwnd, panel = pop
        rows = self._rows(panel, LABEL_CELL_CLS)
        exact = [row for row in rows if (row.Name or "").strip() == label]
        matches = exact or [row for row in rows
                            if label in (row.Name or "").strip()]
        if len(matches) != 1:
            try:
                panel.SendKeys("{Esc}")
            except Exception:
                pass
            names = [(row.Name or "").strip() for row in rows]
            if not matches:
                return _result(False, "label-not-found：找不到标签 %r" % label,
                               labels=names)
            return _result(False, "label-ambiguous：标签 %r 命中多个结果" % label,
                           labels=[(row.Name or "").strip() for row in matches])
        selected_name = (matches[0].Name or "").strip()
        result = self._click(pop_hwnd, matches[0], raise_it=False)
        if not result["ok"]:
            return result
        rhythm.nap(0.35)
        # 多选弹层通常不会自动关闭；选择完成后按 Esc 回到申请窗口。
        if any(h == pop_hwnd for h, _ctrl in self._top_windows()):
            try:
                panel.SendKeys("{Esc}")
            except Exception:
                pass
            rhythm.nap(0.2)
        return _result(True, "ok", label=selected_name)

    def configure_request(self, hwnd: int, dlg, message: Optional[str] = None,
                          remark_suffix: Optional[str] = None,
                          label: Optional[str] = None) -> Dict:
        """填写申请语、追加备注并选择标签，不点击最终提交按钮。"""
        if message is not None:
            edit = self._request_edit(dlg, REQUEST_HINT)
            if edit is None:
                return _result(False, "no-message-edit：找不到“发送添加朋友申请”输入框")
            result = self._set_request_text(hwnd, edit, message, "好友申请语")
            if not result["ok"]:
                return result
        remark = ""
        remark_options = getattr(self, "request_remark_options", None)
        if remark_options is not None:
            remark_suffix = None
        prefix, use_date = remark_options[:2] if remark_options is not None else ("", False)
        use_phone = bool(remark_options[2]) if remark_options is not None and len(remark_options) > 2 else False
        keep_nickname = bool(remark_options[3]) if remark_options is not None and len(remark_options) > 3 else False
        target_phone = getattr(self, "request_remark_phone", "") if use_phone else ""
        if remark_suffix or prefix or use_date or target_phone or keep_nickname:
            dlg = self._fresh_dialog(hwnd, dlg)
            edit = self._request_edit(dlg, REMARK_EDIT_NAME)
            if edit is None:
                return _result(False, "no-remark-edit：找不到“备注”输入框")
            clicked = self._click(hwnd, edit, raise_it=False)
            if not clicked["ok"]:
                return clicked
            rhythm.nap(0.15)
            if remark_options is not None:
                # 非好友申请框预填对方昵称；仅按用户选择保留，不猜测其他控件文字。
                current = self._value(edit).strip() if keep_nickname else ""
                if keep_nickname and not current:
                    return _result(False, "no-nickname：申请框未取得昵称，未提交申请")
                remark = format_remark(
                    current, prefix, use_date, phone_suffix=use_phone, phone=target_phone,
                    raw_nickname=keep_nickname)
            else:
                current = self._value(edit)
                if not current:
                    try:
                        current = (edit.GetParentControl().Name or "").strip()
                    except Exception:
                        current = ""
                remark = append_remark(current, remark_suffix)
            if not self._type_text(edit, remark):
                return _result(False, "type-failed：备注没有写入")
            # 修改备注后 4.2.1.x 会重建下半部分控件树。这里多留一点时间，
            # 标签步骤还会按 hwnd 重新取得弹窗根节点，避免旧引用瞬间失效。
            rhythm.nap(0.5)
        selected_label = None
        if label:
            result = self._select_request_label(hwnd, dlg, label)
            if not result["ok"]:
                return result
            selected_label = result.get("label")
        return _result(True, "ok", remark_suffix=remark_suffix,
                       label=selected_label, request_remark=remark)

    def send_request(self, message: Optional[str] = None,
                     card_window: Optional[Tuple[int, object]] = None,
                     remark_suffix: Optional[str] = None,
                     label: Optional[str] = None) -> Dict:
        """找申请框 → （可选）填留言 → 点提交（「确定」，老版本「发送」）。

        ``card_window`` 给手机号搜索产生的 ``AddFriendWindow`` 使用；群成员
        路径省略它，仍自动查找 ``ProfileUniquePop``。
        """
        card_hwnd, card = card_window or self._top_by_class(PROFILE_POP_CLS) or (0, None)
        before = [h for h, _ in self._top_windows()]
        # 点「添加到通讯录」
        state = self.card_state(card) if card is not None else {"ok": False}
        if state.get("risk_control"):
            return state
        if not state.get("add"):
            return _result(False, state.get("reason", "no-card：资料卡不在了"))
        add = state["add_btn"]
        r = self._activate_add_button(card_hwnd, card, add)
        if not r["ok"]:
            return r

        hwnd, dlg, seen = self.find_request_dialog(before, card_hwnd, card)
        if dlg is None:
            risk = self.detect_risk_control()
            if risk:
                return _result(False, "risk-control：%s" % risk,
                               risk_control=True, windows=seen)
            return _result(False,
                           "no-dialog：点了「添加到通讯录」但没找到好友申请框"
                           "（新窗：%s）" % (", ".join(seen) or "无"),
                           windows=seen)
        configured = self.configure_request(
            hwnd, dlg, message=message, remark_suffix=remark_suffix, label=label)
        if not configured["ok"]:
            configured["windows"] = seen
            return configured
        dlg = self._fresh_dialog(hwnd, dlg)
        send = self._find(dlg, SEND_BTN_NAMES, cls="Button", contains=False)
        if send is None:
            return _result(False, "no-send：申请框里找不到提交按钮（确定/发送）",
                           windows=seen)
        rhythm.gate("send-friend-request")
        sr = self._click(hwnd, send, raise_it=False)
        if not sr["ok"]:
            return sr
        deadline = time.time() + 4.0
        closed = False
        while time.time() < deadline:
            risk = self.detect_risk_control((dlg,))
            if risk:
                return _result(False, "risk-control：%s" % risk,
                               risk_control=True, windows=seen,
                               remark_suffix=remark_suffix,
                               label=configured.get("label"))
            if not any(h == hwnd for h, _c in self._top_windows()):
                closed = True
                break
            rhythm.nap(0.2)
        if not closed:
            risk = self.detect_risk_control((dlg,))
            if risk:
                return _result(False, "risk-control：%s" % risk,
                               risk_control=True, windows=seen)
            return _result(False, "send-unconfirmed：提交后申请窗口没有关闭",
                           sent=False, windows=seen,
                           remark_suffix=remark_suffix,
                           label=configured.get("label"))
        # 有些频控提示比申请窗关闭稍晚出现，留一个短观察窗口再判成功。
        grace_deadline = time.time() + 1.2
        while time.time() < grace_deadline:
            risk = self.detect_risk_control()
            if risk:
                return _result(False, "risk-control：%s" % risk,
                               risk_control=True, windows=seen,
                               remark_suffix=remark_suffix,
                               label=configured.get("label"))
            rhythm.nap(0.2)
        return _result(True, "ok", sent=True, windows=seen,
                       remark_suffix=remark_suffix,
                       label=configured.get("label"), request_remark=configured.get("request_remark", ""))

    # ------------------------------------------------------------------ 对外
    def probe(self, group: str, member: str) -> Dict:
        """只走到资料卡并读按钮，**不点「添加到通讯录」**。"""
        for step in ("open_group", "open_panel"):
            r = getattr(self, step)(group) if step == "open_group" else getattr(self, step)()
            if not r["ok"]:
                r["step"] = step
                return r
        panel = self._find(self.main_window(), (), cls=PANEL_CLS)
        s = self.search_member(panel, member)
        if not s["ok"]:
            s["step"] = "search"
            return s
        rows = s["rows"]
        names = [(x.Name or "").strip() for x in rows]
        c = self.open_card(s["row"])
        if not c["ok"]:
            c["step"] = "card"
            return c
        st = self.card_state(c["card"])
        self.close_card()
        st.update({"step": "card", "member": member, "group": group,
                   "results": names, "selected": c["row_name"],
                   "selected_index": 0})
        return st

    def add(self, group: str, member: str, message: Optional[str] = None,
            dry_run: bool = False, label: Optional[str] = None) -> Dict:
        """把一个群成员加成好友；``dry_run=True`` 时等同于 :meth:`probe`。"""
        if dry_run:
            return self.probe(group, member)
        nav = self.open_group(group)
        if not nav["ok"]:
            nav["step"] = "open_group"
            return nav
        p = self.open_panel()
        if not p["ok"]:
            p["step"] = "open_panel"
            return p
        panel = self._find(self.main_window(), (), cls=PANEL_CLS)
        s = self.search_member(panel, member)
        if not s["ok"]:
            s["step"] = "search"
            return s
        names = [(x.Name or "").strip() for x in s["rows"]]
        c = self.open_card(s["row"])
        if not c["ok"]:
            c["step"] = "card"
            return c
        st = self.card_state(c["card"])
        if not st["ok"]:
            st["step"] = "card"
            return st
        if st["reason"] == "already-friend":
            self.close_card()
            st.update({"step": "card", "group": group, "member": member,
                       "results": names, "selected": c["row_name"],
                       "selected_index": 0, "added": False})
            return st
        sent = self.send_request(message, label=label)
        sent.update({"group": group, "member": member,
                     "results": names, "selected": c["row_name"],
                     "selected_index": 0})
        if sent["ok"]:
            sent["added"] = True
        sent["step"] = "send"
        return sent


__all__ = [
    "GroupAddFriendOps",
    "append_remark",
    "find_risk_control_text",
]
