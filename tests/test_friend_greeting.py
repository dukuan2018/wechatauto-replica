# -*- coding: utf-8 -*-
"""好友通过检测、等待期间调度与发送去重的离线回归检查。"""
import queue
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from wechatauto.friend_greeting import PendingGreeting, open_accepted_friend
from wechatauto.phone_friend_gui import (
    LoggedAccount, PhoneFriendApp, TaskConfig, TaskController, TaskStopped,
)
from wechatauto.wechat_auth import WechatAuthError
from wechatauto.uia_acceptance import ACCEPTANCE_TEXT, UiaAcceptanceReader, confirm_visible_message


class GreetingPollingTests(unittest.TestCase):
    def setUp(self):
        self.app = PhoneFriendApp.__new__(PhoneFriendApp)
        self.app.controller = TaskController()
        self.app.controller.activate()
        self.app.events = queue.Queue()
        self.app.auth_client = Mock()
        self.app.auth_client.validate_device.return_value = {"expireTime": "2030-01-01"}
        self.app.device_id = "device-1"
        self.app._account_cooldowns = {}
        self.account = LoggedAccount("account-a", "wxid_a", "账号甲", 1, 11)
        self.ops = Mock()
        self.ops.detect_risk_control.return_value = None
        self.ops.uia.current_chat.return_value = "张三"
        self.ops.uia.send_text.return_value = True
        self.config = TaskConfig(self.account, "", "", 30, 60, (), greet_enabled=True,
                                 greet_messages=("你好", "", "欢迎"))
        self.pending = PendingGreeting("account-a", "PHONE", "13800138000", "138****8000")
        self.app._greeting_reader = Mock()
        self.app._greeting_reader.check_many.side_effect = lambda items, *args, **kwargs: {id(item): {
            "accepted": True, "username": "wxid_target", "chat_name": "张三"} for item in items}
        self.app._greeting_runtime = (
            self.config, "device:device-1", {"account-a": (self.account, self.ops)}, [self.pending])
        self.live = patch("wechatauto.phone_friend_gui._is_live_account_window", return_value=True)
        self.desktop = patch("wechatauto.phone_friend_gui._interactive_desktop_available", return_value=True)
        self.opened = patch("wechatauto.phone_friend_gui.open_accepted_friend", return_value={
            "accepted": True, "chat_name": "张三"})
        self.live.start()
        self.desktop_mock = self.desktop.start()
        self.open_mock = self.opened.start()
        self.addCleanup(self.live.stop)
        self.addCleanup(self.desktop.stop)
        self.addCleanup(self.opened.stop)

    def test_no_new_message_does_not_search_or_raise_wechat(self):
        self.app._greeting_reader.check_many.side_effect = lambda items, *args, **kwargs: {id(item): {
            "accepted": False, "reason": "等待新消息"} for item in items}
        self.app._poll_pending_greetings()
        self.open_mock.assert_not_called()
        self.ops._raise.assert_not_called()
        self.ops.search_phone.assert_not_called()
        self.ops.uia.send_text.assert_not_called()

    def test_sends_nonempty_phrases_to_confirmed_recipient_once(self):
        self.app._poll_pending_greetings()
        self.app._poll_pending_greetings(final_check=True)
        self.ops.uia.open_chat.assert_called_once_with("张三")
        self.assertEqual([call.args[0] for call in self.ops.uia.send_text.call_args_list], ["你好", "欢迎"])
        self.app.auth_client.report_greeting.assert_not_called()
        self.assertTrue(self.pending.finished)

    def test_sends_only_greeting_phrases_then_requested_favorites(self):
        self.ops.uia.current_chat.return_value = "文件传输助手"
        from dataclasses import replace
        self.pending.expected_remark = "ss张三13800138000_20261213"
        self.ops.uia.send_favorites.return_value = {
            "requested": 2, "sent": 2, "failed": [],
        }
        config = replace(self.config, greet_favorites=True, greet_favorite_count=2)
        result = self.app._send_acceptance_notice(
            self.account, self.pending, self.ops,
            ("你好", "欢迎"), config, "文件传输助手", "张三")
        self.assertTrue(result)
        self.assertEqual(
            [call.args[0] for call in self.ops.uia.send_text.call_args_list],
            ["你好", "欢迎"],
        )
        self.ops.uia.open_chat.assert_called_once_with("文件传输助手")
        self.assertEqual(self.ops.uia.send_favorites.call_args.args[0], 2)
        self.assertEqual(self.ops.uia.send_favorites.call_args.kwargs["who"], "文件传输助手")
        self.assertTrue(callable(self.ops.uia.send_favorites.call_args.kwargs["checkpoint"]))

    def test_favorite_failure_is_logged_without_raising(self):
        self.ops.uia.current_chat.return_value = "文件传输助手"
        from dataclasses import replace
        self.ops.uia.send_favorites.return_value = {
            "requested": 2, "sent": 1,
            "failed": [{"index": 2, "reason": "转发选择窗口未出现"}],
        }
        config = replace(self.config, greet_favorites=True, greet_favorite_count=2)
        result = self.app._send_acceptance_notice(
            self.account, self.pending, self.ops,
            ("你好",), config, "文件传输助手", "张三")
        self.assertFalse(result)
        kind, level, text = self.app.events.get_nowait()
        self.assertEqual(kind, "log")
        self.assertEqual(level, "warning")
        self.assertIn("第 2 条收藏发送失败", text)

    def test_not_accepted_does_not_send_and_is_checked_later(self):
        self.open_mock.return_value = {"accepted": False, "reason": "等待好友通过"}
        self.app._poll_pending_greetings()
        self.app._poll_pending_greetings()
        self.assertEqual(self.open_mock.call_count, 1)
        self.ops.uia.send_text.assert_not_called()
        self.assertFalse(self.pending.finished)
        self.pending.next_check = 0
        self.open_mock.return_value = {"accepted": True, "chat_name": "张三"}
        self.app._poll_pending_greetings()
        self.assertTrue(self.pending.finished)

    def test_self_notice_failure_does_not_retry_or_stop_task(self):
        self.ops.uia.send_text.return_value = False
        self.app._poll_pending_greetings()
        self.app._poll_pending_greetings(final_check=True)
        self.assertEqual(self.ops.uia.send_text.call_count, 1)
        self.assertTrue(self.pending.finished)

    def test_switched_chat_is_not_sent_to(self):
        self.ops.uia.current_chat.return_value = "其他人"
        self.app._poll_pending_greetings()
        self.ops.uia.send_text.assert_not_called()

    def test_stopped_or_locked_does_not_touch_wechat(self):
        self.desktop_mock.return_value = False
        with self.assertRaisesRegex(RuntimeError, "锁屏"):
            self.app._poll_pending_greetings()
        self.ops._raise.assert_not_called()
        self.app.controller.stop()
        with self.assertRaises(TaskStopped):
            self.app._poll_pending_greetings()
        self.open_mock.assert_not_called()

    def test_paused_account_is_not_used_for_greeting(self):
        self.app._account_cooldowns["account-a"] = 100000
        self.app._poll_pending_greetings()
        self.open_mock.assert_not_called()

    def test_poll_checks_all_confirmed_targets_without_profile_probes(self):
        others = [PendingGreeting("account-a", "PHONE", str(index), str(index)) for index in range(3)]
        self.app._greeting_runtime[3].extend(others)
        self.app._poll_pending_greetings()
        self.assertEqual(self.open_mock.call_count, 4)
        self.app._poll_pending_greetings(final_check=True)
        self.assertEqual(self.open_mock.call_count, 4)

    def test_interval_polls_while_waiting_and_never_shortens_random_delay(self):
        clock = [0.0]
        calls = []
        self.app._poll_pending_greetings = Mock(side_effect=lambda: calls.append(clock[0]))
        with patch("wechatauto.phone_friend_gui.time.monotonic", side_effect=lambda: clock[0]), \
             patch("wechatauto.phone_friend_gui.time.sleep", side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds)):
            self.app._wait_interval(12)
        self.assertGreaterEqual(clock[0] + 1e-9, 12)
        self.assertEqual(len(calls), 3)
        self.assertLess(calls[0], 1)
        self.assertGreaterEqual(calls[1], 5)
        self.assertLess(calls[2], 12)

    def test_favorites_only_configuration_is_enabled_and_sent(self):
        from dataclasses import replace
        self.config = replace(self.config, greet_messages=("", "  ", ""),
                              greet_favorites=True, greet_favorite_count=2)
        self.app._greeting_runtime = (
            self.config, "device:device-1", {"account-a": (self.account, self.ops)}, [self.pending])
        self.ops.uia.current_chat.return_value = "张三"
        self.ops.uia.send_favorites.return_value = {"requested": 2, "sent": 2, "failed": []}

        self.assertTrue(self.app._greeting_configured(self.config))
        self.app._poll_pending_greetings()

        self.app._greeting_reader.check_many.assert_called_once()
        self.ops.uia.send_text.assert_not_called()
        self.ops.uia.send_favorites.assert_called_once()
        self.assertEqual(self.ops.uia.send_favorites.call_args.args[0], 2)
        self.assertTrue(self.pending.finished)

    def test_empty_configuration_does_not_scan(self):
        from dataclasses import replace
        config, token, contexts, pending = self.app._greeting_runtime
        config = replace(config, greet_messages=("", " ", ""), greet_favorites=False)
        self.app._greeting_runtime = (config, token, contexts, pending)

        self.assertFalse(self.app._greeting_configured(config))
        self.app._poll_pending_greetings()

        self.app._greeting_reader.check_many.assert_not_called()
        self.open_mock.assert_not_called()

    def test_greeting_uses_visible_sessions_even_with_legacy_reader_present(self):
        self.app._message_greeting_reader = Mock()
        self.ops.uia.current_chat.return_value = "张三"

        self.app._poll_pending_greetings()

        self.app._greeting_reader.check_many.assert_called_once()
        self.app._message_greeting_reader.check_many_databases.assert_not_called()

    def test_disabled_greeting_does_not_inspect_contacts(self):
        from dataclasses import replace
        config, token, contexts, pending = self.app._greeting_runtime
        self.app._greeting_runtime = (replace(config, greet_enabled=False), token, contexts, pending)
        self.app._poll_pending_greetings()
        self.open_mock.assert_not_called()


class GreetingUiTests(unittest.TestCase):
    def test_missing_evidence_never_touches_ui(self):
        ops = Mock()
        pending = PendingGreeting("a", "PHONE", "13800138000", "目标")
        self.assertFalse(open_accepted_friend(ops, pending, Mock(), {})["accepted"])
        ops.close_transients.assert_not_called()


class UnreadSessionGreetingTests(unittest.TestCase):
    class Rect:
        def __init__(self, left, top, right, bottom):
            self.left, self.top, self.right, self.bottom = left, top, right, bottom

    class Control:
        def __init__(self, name="", cls="", rect=(0, 0, 300, 100), children=(), invoke=None):
            self.Name, self.ClassName = name, cls
            self.BoundingRectangle = UnreadSessionGreetingTests.Rect(*rect)
            self.children = list(children)
            self.IsOffscreen = False
            self.invoke = invoke

        def GetChildren(self):
            return self.children

        def GetInvokePattern(self):
            return self.invoke

    def test_unread_badge_change_opens_exact_session_and_checks_full_message(self):
        name = "ss张三13800138000"
        now = __import__("datetime").datetime.now().replace(second=30, microsecond=0)
        invoke = Mock()
        badge = self.Control("1", rect=(90, 145, 108, 163))
        preview = self.Control("有新消息", rect=(110, 175, 290, 200))
        clock = self.Control(now.strftime("%H:%M"), rect=(245, 145, 290, 164))
        row = self.Control(name, rect=(60, 140, 300, 210), children=[clock, preview, badge], invoke=invoke)
        sessions = self.Control(rect=(60, 80, 300, 700), children=[row])
        separator = self.Control(now.strftime("%H:%M"), "mmui::ChatItemView", rect=(300, 100, 900, 130))
        bubble = self.Control(ACCEPTANCE_TEXT, rect=(350, 140, 590, 200))
        message = self.Control("", "mmui::ChatTextItemView", rect=(300, 135, 900, 210), children=[bubble])
        message_list = self.Control(rect=(300, 80, 900, 700), children=[separator, message])
        ops = Mock()
        ops.main_window.return_value = SimpleNamespace(NativeWindowHandle=1)
        ops.detect_risk_control.return_value = None
        ops.uia._search_box.return_value = None
        ops.uia.back_to_chat_tab.return_value = True
        # 微信切换会话后标题和输入框可能延迟一个 UIA 刷新周期出现。
        ops.uia.current_chat.side_effect = [None, name]
        ops.uia._chat_input.side_effect = [None, object()]
        ops.uia._message_list.return_value = message_list
        ops._find_by_aid.return_value = sessions
        reader = UiaAcceptanceReader()
        pending = PendingGreeting("a", "PHONE", "13800138000", "138****0000",
                                  sent_at=(now.replace(second=0).timestamp() - 60),
                                  expected_remark=name, ui_baseline=frozenset({(name, now.strftime("%H:%M"), "有新消息", 0)}))
        confirmation = reader.check_many([pending], {"a": (SimpleNamespace(account="a", hwnd=1), ops)},
                                         Mock(), lambda _account: True, now=now)[id(pending)]
        self.assertTrue(confirmation["accepted"])
        self.assertEqual(confirmation["unread"], 1)
        result = confirm_visible_message(ops, pending, Mock(), confirmation)
        self.assertTrue(result["accepted"])
        invoke.Invoke.assert_called_once_with()
        ops._click.assert_not_called()
        ops.uia.send_text.assert_not_called()


class FavoritePickerTests(unittest.TestCase):
    class Rect:
        def __init__(self, left, top, right, bottom):
            self.left, self.top, self.right, self.bottom = left, top, right, bottom

        def width(self):
            return self.right - self.left

        def height(self):
            return self.bottom - self.top

    class Control:
        def __init__(self, name="", ctype="CustomControl", rect=(24, 24, 746, 585),
                     children=(), enabled=True, cls="", aid=""):
            self.Name, self.ControlTypeName = name, ctype
            self.BoundingRectangle = FavoritePickerTests.Rect(*rect)
            self.children, self.IsEnabled = list(children), enabled
            self.ClassName, self.AutomationId = cls, aid

        def GetChildren(self):
            return self.children

    def make_picker(self, radio_ys=(128, 248, 374), enabled=True):
        radios = [self.Control(ctype="RadioButtonControl",
                               rect=(217, y - 15, 247, y + 15)) for y in radio_ys]
        send = self.Control("发送", "ButtonControl", (465, 535, 565, 575), enabled=enabled)
        return self.Control(children=[*radios, send]), radios, send

    def make_uia(self, picker, radios, send):
        from wechatauto.uia_driver import WeChatUIA
        uia = WeChatUIA.__new__(WeChatUIA)
        uia.ensure_window = Mock(return_value=True)
        uia._open_chat_favorites_picker = Mock(return_value=True)
        uia._favorite_picker_window = Mock(return_value=(10, picker))
        uia._favorite_picker_choices = WeChatUIA._favorite_picker_choices
        uia._favorite_picker_send_button = WeChatUIA._favorite_picker_send_button
        clicked = []
        uia._click_ctrl = Mock(side_effect=lambda control: clicked.append(control) or True)
        uia.back_to_chat_tab = Mock()
        uia.open_chat = Mock(return_value=True)
        return uia, clicked

    def test_selects_first_n_in_vertical_order_then_sends_once(self):
        picker, radios, send = self.make_picker()
        uia, clicked = self.make_uia(picker, radios, send)
        with patch("wechatauto.uia_driver.time.sleep"):
            result = uia.send_favorites(2, who="文件传输助手")
        self.assertEqual(result, {"requested": 2, "sent": 2, "failed": []})
        self.assertEqual(clicked, [radios[0], radios[1], send])
        uia._open_chat_favorites_picker.assert_called_once_with("文件传输助手")
        uia.open_chat.assert_called_once_with("文件传输助手")

    def test_does_not_send_when_fewer_than_requested_are_visible(self):
        picker, radios, _send = self.make_picker(radio_ys=(128,))
        uia, clicked = self.make_uia(picker, radios, None)
        with patch("wechatauto.uia_driver.time.sleep"):
            result = uia.send_favorites(2)
        self.assertEqual(result["sent"], 0)
        self.assertIn("只识别到 1 条", result["failed"][0]["reason"])
        self.assertEqual(clicked, [])

    def test_does_not_click_disabled_send_button(self):
        picker, radios, _send = self.make_picker(enabled=False)
        uia, clicked = self.make_uia(picker, radios, None)
        with patch("wechatauto.uia_driver.time.sleep"):
            result = uia.send_favorites(1)
        self.assertEqual(result["sent"], 0)
        self.assertIn("发送按钮仍不可用", result["failed"][0]["reason"])
        self.assertEqual(clicked, [radios[0]])

    def test_chat_toolbar_filter_rejects_left_navigation_favorites(self):
        from wechatauto.uia_driver import WeChatUIA
        edit = self.Rect(300, 600, 900, 780)
        chat_toolbar = self.Rect(850, 570, 880, 598)
        left_navigation = self.Rect(40, 260, 150, 310)
        self.assertIsNotNone(WeChatUIA._favorite_toolbar_distance(chat_toolbar, edit))
        self.assertIsNone(WeChatUIA._favorite_toolbar_distance(left_navigation, edit))


if __name__ == "__main__":
    unittest.main()
