# -*- coding: utf-8 -*-
"""人工输入监测离线测试，不安装真实钩子或记录输入内容。"""
import ctypes
import unittest
from unittest.mock import Mock, patch

from wechatauto.phone_friend_gui import (
    PhysicalInputMonitor, _MouseHookData, _KeyboardHookData,
)


class PhysicalInputMonitorTests(unittest.TestCase):
    def setUp(self):
        self.notify = Mock()
        self.monitor = PhysicalInputMonitor(self.notify)
        self.monitor.arm(delay=0)

    def emit(self, message, keyboard=False, flags=0, code=0):
        data = _KeyboardHookData() if keyboard else _MouseHookData()
        data.flags = flags
        self.monitor._notify_input(code, message, ctypes.addressof(data), keyboard)

    def test_mouse_move_click_and_wheel_all_count_as_activity(self):
        for message in (0x0200, 0x0201, 0x0202, 0x020A):
            self.emit(message)
        self.assertEqual(self.notify.call_count, 4)

    def test_key_down_up_system_key_and_repeat_refresh_activity(self):
        for message in (0x0100, 0x0100, 0x0101, 0x0104, 0x0105):
            self.emit(message, keyboard=True)
        self.assertEqual(self.notify.call_count, 5)

    def test_injected_input_never_pauses_task(self):
        self.emit(0x0200, flags=0x01)
        self.emit(0x0100, keyboard=True, flags=0x10)
        self.emit(0x0100, keyboard=True, flags=0x12)
        self.notify.assert_not_called()

    def test_disarmed_grace_period_unknown_and_negative_events_ignored(self):
        self.monitor.disarm()
        self.emit(0x0100, keyboard=True)
        self.monitor.arm(delay=100)
        self.emit(0x0200)
        self.monitor.arm(delay=0)
        self.emit(0x9999)
        self.emit(0x0100, keyboard=True, code=-1)
        self.notify.assert_not_called()

    def test_both_hooks_released_on_normal_exit_or_keyboard_failure(self):
        for keyboard_handle in (22, 0):
            with self.subTest(keyboard_handle=keyboard_handle):
                monitor = PhysicalInputMonitor(Mock())
                user32, kernel32 = Mock(), Mock()
                kernel32.GetCurrentThreadId.return_value = 123
                user32.SetWindowsHookExW.side_effect = [11, keyboard_handle]
                user32.GetMessageW.return_value = 0
                with patch("wechatauto.phone_friend_gui.ctypes.WinDLL",
                           side_effect=[user32, kernel32]):
                    monitor._run()
                self.assertEqual([call.args[0] for call in user32.SetWindowsHookExW.call_args_list], [14, 13])
                expected = [22, 11] if keyboard_handle else [11]
                self.assertEqual([call.args[0] for call in user32.UnhookWindowsHookEx.call_args_list], expected)
                self.assertEqual(bool(monitor.error), not bool(keyboard_handle))
                self.assertTrue(monitor._ready.is_set())
                self.assertIsNone(monitor._hook)
                self.assertIsNone(monitor._keyboard_hook)


if __name__ == "__main__":
    unittest.main()
