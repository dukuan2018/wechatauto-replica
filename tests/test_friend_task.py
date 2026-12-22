# -*- coding: utf-8 -*-
"""账号调度、参数保存与好友任务控制的离线回归测试。"""
import math
import queue
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from wechatauto.friend_task import (
    AccountSchedule, DEFAULT_PARAMETERS, card_gender, clock_value, format_remark,
    is_frequency_limit, is_security_restriction, load_parameters, next_clock, nonnegative_number, save_parameters,
)
from wechatauto.phone_friend_gui import (
    LoggedAccount, PhoneFriendApp, TaskConfig, TaskController, TaskStopped, WechatAuthError,
)
from wechatauto.group_friend import GroupAddFriendOps


class FriendTaskTests(unittest.TestCase):
    def test_default_random_application_interval(self):
        self.assertEqual(DEFAULT_PARAMETERS["interval_min"], "120")
        self.assertEqual(DEFAULT_PARAMETERS["interval_max"], "180")
        self.assertEqual(DEFAULT_PARAMETERS["account_interval"], "10")

    def test_round_ends_when_trailing_accounts_are_unavailable(self):
        schedule = AccountSchedule(["a", "b", "c"])
        schedule.suspend("c", 0, 8)
        self.assertEqual(schedule.take(1), "a")
        self.assertFalse(schedule.completed_round)
        self.assertEqual(schedule.take(2), "b")
        self.assertTrue(schedule.completed_round)
        self.assertEqual(schedule.take(3), "a")
        self.assertFalse(schedule.completed_round)

    def test_round_robin_skips_paused_and_restores_after_deadline(self):
        schedule = AccountSchedule(["a", "b", "c"])
        self.assertEqual(schedule.take(0), "a")
        schedule.suspend("a", 0, 8)
        self.assertEqual(schedule.take(1), "b")
        self.assertEqual(schedule.take(2), "c")
        self.assertTrue(schedule.completed_round)
        self.assertEqual(schedule.take(3), "b")
        self.assertEqual(schedule.take(4), "c")
        self.assertEqual(schedule.take(8 * 3600), "a")

    def test_all_paused_waits_for_earliest_deadline(self):
        schedule = AccountSchedule(["a", "b"])
        schedule.suspend("a", 0, 8)
        schedule.suspend("b", 0, 3)
        self.assertIsNone(schedule.take(60))
        self.assertEqual(schedule.wait_seconds(60), 3 * 3600 - 60)
        self.assertEqual(schedule.take(3 * 3600), "b")
        schedule.suspend("b", 3 * 3600, None)
        schedule.suspend("a", 3 * 3600, None)
        self.assertEqual(schedule.wait_seconds(3 * 3600), math.inf)

    def test_only_explicit_frequency_enters_cooldown(self):
        self.assertTrue(is_frequency_limit("risk-control：添加好友操作频繁，请稍后再试"))
        self.assertFalse(is_frequency_limit("risk-control：账号存在异常"))
        self.assertFalse(is_frequency_limit("risk-control：安全验证，操作频繁"))
        self.assertFalse(is_frequency_limit("添加好友操作频繁，今日达到上限"))
        self.assertFalse(is_frequency_limit("no-result：搜索没有结果"))

    def test_security_restriction_is_separate_from_frequency(self):
        self.assertTrue(is_security_restriction("risk-control：当前账号存在安全风险，需要先到微信团队验证"))
        self.assertTrue(is_security_restriction("risk-control：当前账号存在安全风险，部分功能暂时无法正常使用"))
        self.assertFalse(is_security_restriction("risk-control：添加好友操作频繁，请稍后再试"))

    def test_remark_never_appends_the_target_phone(self):
        today = datetime(2026, 12, 13)
        self.assertEqual(format_remark("张三", "ss", True, today), "ss张三_20261213")
        self.assertEqual(format_remark("ss张三_20261213", "ss", True, today), "ss张三_20261213")
        self.assertEqual(format_remark("张三", "", False, today), "张三")

    def test_phone_and_date_suffix_can_be_combined_without_duplicates(self):
        today = datetime(2026, 12, 13)
        self.assertEqual(format_remark("张三", "ss", False, today, True, "13800123456"),
                         "ss张三13800123456")
        self.assertEqual(format_remark("ss张三13800123456", "ss", True, today, True, "13800123456"),
                         "ss张三13800123456_20261213")
        self.assertEqual(format_remark("ss张三13800123456_20261213", "ss", True, today, True, "13800123456"),
                         "ss张三13800123456_20261213")

    def test_raw_nickname_keeps_its_own_prefix_and_digits(self):
        today = datetime(2026, 12, 13)
        self.assertEqual(format_remark("ss张三", "ss", True, today, True, "13800123456", raw_nickname=True),
                         "ssss张三13800123456_20261213")

    def test_parameters_round_trip_has_no_token_or_pid(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "parameters.json"
            values = dict(DEFAULT_PARAMETERS, accounts=["a", "b"], remark_prefix="ss",
                          recovery_hours="8", keep_nickname=True, date_suffix=True, phone_suffix=True,
                          account_interval="17.5", token="secret", pid=123)
            save_parameters(values, path)
            restored = load_parameters(path)
            self.assertEqual(restored["accounts"], ["a", "b"])
            self.assertEqual(restored["remark_prefix"], "ss")
            self.assertEqual(restored["account_interval"], "17.5")
            self.assertTrue(restored["keep_nickname"])
            self.assertTrue(restored["date_suffix"])
            self.assertTrue(restored["phone_suffix"])
            self.assertNotIn("token", restored)
            self.assertNotIn("pid", restored)
            self.assertNotIn("secret", path.read_text(encoding="utf-8"))

    def test_old_parameters_default_to_ten_seconds_between_accounts(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "parameters.json"
            path.write_text('{"interval_min":"30","interval_max":"60"}', encoding="utf-8")
            restored = load_parameters(path)
            self.assertEqual(restored["account_interval"], "10")
            self.assertEqual(restored["interval_min"], "30")

    def test_gender_unknown_is_not_inferred_from_nickname(self):
        self.assertEqual(card_gender(["张三", "性别：男"]), "male")
        self.assertEqual(card_gender(["王女士", "女"]), "female")
        self.assertEqual(card_gender(["女儿的家长", "地区：中国"]), "unknown")

    def test_clock_rollover_and_numeric_validation(self):
        now = datetime(2026, 12, 13, 22, 30)
        self.assertEqual(next_clock("09:00", now), datetime(2026, 12, 14, 9))
        self.assertEqual(next_clock("23:00", now), datetime(2026, 12, 13, 23))
        for value in ("nan", "inf", "-1"):
            with self.assertRaises(ValueError):
                nonnegative_number(value, "时间")
        with self.assertRaises(ValueError):
            clock_value("25:00")


class WorkerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.history_path = Path(directory.name) / "parameters.json"
        redirect = patch("wechatauto.group_request_history.parameters_path",
                         return_value=self.history_path)
        redirect.start()
        self.addCleanup(redirect.stop)

    def make_app(self):
        app = PhoneFriendApp.__new__(PhoneFriendApp)
        app.controller = TaskController()
        app.controller.activate()
        app.events = queue.Queue()
        app.monitor = Mock()
        app._account_cooldowns = {}
        app._schedule_pause_at = app._scheduled_resume_at = None
        app._input_resume_pending = False
        app.device_id = "0" * 32
        app.auth_client = Mock()
        app.auth_client.validate_device.return_value = {"activated": True, "expireTime": "2030-01-01 00:00:00"}
        app.auth_client.helper_user_info.return_value = {"balance": 10}
        app.auth_client.report_phone_result.return_value = {"remainingPoints": 9}
        app.auth_client.group_completed_targets.return_value = set()
        app._wait_interval = Mock()
        return app

    def test_occlusion_restores_bound_window_before_retrying_same_target(self):
        for target_type in ("PHONE", "GROUP"):
            with self.subTest(target_type=target_type):
                app = self.make_app()
                account = LoggedAccount("a", "wxid_a", "甲", 1, 11)
                config = TaskConfig(account, "你好", "", 0, 0, ("13800138000",),
                                    group_name="测试群")
                ops = Mock()
                ops.detect_risk_control.return_value = None
                ops.dismiss_blocking_popups.return_value = 0
                ops.restore_task_window.return_value = True
                action = ops.add_phone if target_type == "PHONE" else ops.add
                action.side_effect = [
                    {"added": False, "reason": "occluded：落点被遮挡"},
                    {"added": True, "reason": "ok"},
                ]
                with patch.object(app.controller, "pause") as paused:
                    result = app._perform_friend_operation(
                        ops, config, target_type, "13800138000", "张三")
                self.assertTrue(result["added"])
                self.assertEqual(action.call_count, 2)
                self.assertEqual(action.call_args_list[0], action.call_args_list[1])
                ops.restore_task_window.assert_called_once_with()
                paused.assert_not_called()
                self.assertTrue(any(e[0] == "log" and "已恢复并置前当前微信" in e[2]
                                    for e in app.events.queue))

    def test_persistent_occlusion_pauses_after_two_automatic_retries(self):
        app = self.make_app()
        account = LoggedAccount("a", "wxid_a", "甲", 1, 11)
        config = TaskConfig(account, "", "", 0, 0, ("13800138000",))
        ops = Mock()
        ops.detect_risk_control.return_value = None
        ops.dismiss_blocking_popups.return_value = 0
        ops.restore_task_window.return_value = True
        ops.add_phone.return_value = {"added": False, "reason": "occluded：被置顶窗遮挡"}
        with patch.object(app.controller, "pause", side_effect=app.controller.stop) as paused:
            with self.assertRaises(TaskStopped):
                app._perform_friend_operation(ops, config, "PHONE", "13800138000", "张三")
        self.assertEqual(ops.add_phone.call_count, 3)
        self.assertEqual(ops.restore_task_window.call_count, 2)
        paused.assert_called_once_with()
        app.monitor.disarm.assert_called_once_with()

    def test_failed_foreground_recovery_pauses_without_retrying(self):
        app = self.make_app()
        account = LoggedAccount("a", "wxid_a", "甲", 1, 11)
        config = TaskConfig(account, "", "", 0, 0, ("13800138000",))
        ops = Mock()
        ops.detect_risk_control.return_value = None
        ops.dismiss_blocking_popups.return_value = 0
        ops.restore_task_window.return_value = False
        ops.add_phone.return_value = {"added": False, "reason": "occluded：被遮挡"}
        with patch.object(app.controller, "pause", side_effect=app.controller.stop):
            with self.assertRaises(TaskStopped):
                app._perform_friend_operation(ops, config, "PHONE", "13800138000", "张三")
        ops.add_phone.assert_called_once()
        ops.restore_task_window.assert_called_once_with()

    def test_risk_warning_is_not_treated_as_foreground_failure(self):
        app = self.make_app()
        account = LoggedAccount("a", "wxid_a", "甲", 1, 11)
        config = TaskConfig(account, "", "", 0, 0, ("13800138000",))
        ops = Mock()
        ops.detect_risk_control.side_effect = [None, "操作过于频繁，请稍后再试"]
        ops.dismiss_blocking_popups.return_value = 0
        ops.add_phone.return_value = {"added": False, "reason": "occluded：被遮挡"}
        result = app._perform_friend_operation(ops, config, "PHONE", "13800138000", "张三")
        self.assertTrue(result["risk_control"])
        ops.restore_task_window.assert_not_called()

    def test_restore_task_window_only_raises_bound_account_window(self):
        ops = GroupAddFriendOps(uia=Mock(_win=SimpleNamespace(NativeWindowHandle=123)))
        ops._raise = Mock(return_value=True)
        self.assertTrue(ops.restore_task_window())
        ops._raise.assert_called_once_with(123)

    def test_restore_task_window_reports_missing_or_stale_window(self):
        for win in (None, SimpleNamespace(NativeWindowHandle=0)):
            with self.subTest(win=win):
                ops = GroupAddFriendOps(uia=Mock())
                ops.main_window = Mock(return_value=win)
                ops._raise = Mock()
                self.assertFalse(ops.restore_task_window())
                ops._raise.assert_not_called()
        ops.main_window.side_effect = RuntimeError("窗口已关闭")
        self.assertFalse(ops.restore_task_window())

    def test_frequency_retries_same_target_on_next_account_and_reports_actual_sender(self):
        app = self.make_app()
        a = LoggedAccount("a", "wxid_a", "账号甲", 1, 11)
        b = LoggedAccount("b", "wxid_b", "账号乙", 2, 22)
        config = TaskConfig(a, "你好", "", 0, 0, ("13800138000", "13900139000"),
                            accounts=(a, b), round_minutes=0)
        first, second = Mock(), Mock()
        first.detect_risk_control.return_value = None
        second.detect_risk_control.return_value = None
        first.dismiss_blocking_popups.return_value = 1
        second.dismiss_blocking_popups.return_value = 0
        first.add_phone.return_value = {"added": False, "risk_control": True,
                                        "reason": "risk-control：操作频繁，请稍后再试"}
        second.add_phone.return_value = {"added": True, "reason": "ok"}
        app._bind_task_account = Mock(side_effect=lambda account, conf: (account, first if account.account == "a" else second))
        with patch("wechatauto.phone_friend_gui._is_live_account_window", return_value=True), \
             patch("wechatauto.phone_friend_gui._interactive_desktop_available", return_value=True), \
             patch("wechatauto.phone_friend_gui._set_task_awake", return_value=True):
            app._run_task(config, "token")
        self.assertEqual([call.args[0] for call in second.add_phone.call_args_list], ["13800138000", "13900139000"])
        records = [call.args[1] for call in app.auth_client.report_phone_result.call_args_list]
        self.assertEqual([record["wxid"] for record in records], ["wxid_a", "wxid_b", "wxid_b"])
        self.assertEqual([record["sendStatus"] for record in records], [0, 1, 1])
        first.dismiss_blocking_popups.assert_any_call(frequency_only=True)
        self.assertIn("a", app._account_cooldowns)
        events = list(app.events.queue)
        self.assertEqual(next(event for event in events if event[0] == "done")[1:],
                         ("completed", "任务完成", 2, 0, 0))

    def test_single_phone_greeting_waits_before_final_check(self):
        account = LoggedAccount("a", "wxid_a", "甲", 1, 11)
        for enabled, added, messages, favorites in (
                (True, True, ("你好",), False), (True, False, ("你好",), False),
                (False, True, ("你好",), False), (True, True, (), True),
                (True, True, ("", " "), False)):
            with self.subTest(enabled=enabled, added=added, messages=messages, favorites=favorites):
                app = self.make_app()
                ops = Mock()
                ops.detect_risk_control.return_value = None
                ops.dismiss_blocking_popups.return_value = 0
                ops.add_phone.return_value = {"added": added, "reason": "ok" if added else "not-found"}
                app._bind_task_account = Mock(return_value=(account, ops))
                app._poll_pending_greetings = Mock()
                order = []
                app._wait_interval.side_effect = lambda seconds: order.append(("wait", seconds))
                app._poll_pending_greetings.side_effect = lambda **kwargs: order.append(("check", kwargs))
                config = TaskConfig(account, "", "", 30, 60, ("13800138000",),
                                    phone_suffix=True, greet_enabled=enabled, greet_messages=messages,
                                    greet_favorites=favorites)
                with patch("wechatauto.phone_friend_gui._is_live_account_window", return_value=True), \
                     patch("wechatauto.phone_friend_gui._interactive_desktop_available", return_value=True), \
                     patch("wechatauto.phone_friend_gui._set_task_awake", return_value=True), \
                     patch("wechatauto.phone_friend_gui.random.uniform", return_value=45), \
                     patch("wechatauto.phone_friend_gui.UiaAcceptanceReader.snapshot", return_value={"ok": True, "rows": frozenset()}) as snapshot:
                    app._run_task(config, "device:device-1")
                configured = enabled and (any(text.strip() for text in messages) or favorites)
                if configured:
                    snapshot.assert_called_once()
                else:
                    snapshot.assert_not_called()
                if configured and added:
                    self.assertEqual(order, [("wait", 45), ("check", {"final_check": True})])
                    self.assertTrue(any(event[0] == "log" and "已加入界面通过检测队列" in event[2]
                                        for event in app.events.queue))
                else:
                    app._wait_interval.assert_not_called()
                done = next(event for event in app.events.queue if event[0] == "done")
                self.assertEqual(done[1], "completed")

    def test_account_security_restriction_stops_without_switching(self):
        app = self.make_app()
        a = LoggedAccount("a", "wxid_a", "甲", 1, 11)
        b = LoggedAccount("b", "wxid_b", "乙", 2, 22)
        ops = Mock()
        ops.detect_risk_control.return_value = "账号存在异常"
        app._bind_task_account = Mock(return_value=(a, ops))
        config = TaskConfig(a, "", "", 0, 0, ("13800138000",), accounts=(a, b))
        with patch("wechatauto.phone_friend_gui._interactive_desktop_available", return_value=True), \
             patch("wechatauto.phone_friend_gui._set_task_awake", return_value=True):
            app._run_task(config, "token")
        self.assertEqual(app._bind_task_account.call_count, 1)
        self.assertEqual(next(event for event in app.events.queue if event[0] == "done")[1], "risk")
        ops.add_phone.assert_not_called()

    def test_security_prompt_after_add_overrides_success_result(self):
        app = self.make_app()
        account = LoggedAccount("a", "wxid_a", "甲", 1, 11)
        ops = Mock()
        ops.detect_risk_control.side_effect = [
            None,
            "当前账号存在安全风险，部分功能暂时无法正常使用，轻触此处完成安全验证后可恢复正常使用。",
        ]
        ops.dismiss_blocking_popups.return_value = 0
        ops.add_phone.return_value = {"added": True, "reason": "ok"}
        app._bind_task_account = Mock(return_value=(account, ops))
        with patch("wechatauto.phone_friend_gui._interactive_desktop_available", return_value=True), \
             patch("wechatauto.phone_friend_gui._set_task_awake", return_value=True):
            app._run_task(TaskConfig(account, "", "", 0, 0, ("13800138000",)), "token")
        records = [call.args[1] for call in app.auth_client.report_phone_result.call_args_list]
        self.assertEqual(records[0]["sendStatus"], 0)
        self.assertEqual(next(event for event in app.events.queue if event[0] == "done")[1], "accounts-paused")
        self.assertEqual(app._account_cooldowns, {})

    def test_unconfirmed_send_is_not_retried_or_reported_as_success(self):
        app = self.make_app()
        account = LoggedAccount("a", "a", "甲", 1, 11)
        ops = Mock()
        ops.detect_risk_control.return_value = None
        ops.dismiss_blocking_popups.return_value = 0
        ops.add_phone.return_value = {"reason": "send-unconfirmed：未能确认"}
        app._bind_task_account = Mock(return_value=(account, ops))
        with patch("wechatauto.phone_friend_gui._interactive_desktop_available", return_value=True), \
             patch("wechatauto.phone_friend_gui._set_task_awake", return_value=True):
            app._run_task(TaskConfig(account, "", "", 0, 0, ("13800138000",)), "token")
        self.assertEqual(ops.add_phone.call_count, 1)
        app.auth_client.report_phone_result.assert_not_called()
        self.assertEqual(next(event for event in app.events.queue if event[0] == "done")[1], "error")

    def test_frequency_popup_closes_before_failed_backend_report(self):
        app = self.make_app()
        account = LoggedAccount("a", "wxid_a", "甲", 1, 11)
        ops = Mock()
        ops.detect_risk_control.return_value = None
        ops.dismiss_blocking_popups.return_value = 1
        ops.add_phone.return_value = {"added": False, "risk_control": True,
                                     "reason": "risk-control：操作频繁"}
        app._bind_task_account = Mock(return_value=(account, ops))
        def report_failed(*args):
            ops.dismiss_blocking_popups.assert_called_with(frequency_only=True)
            self.assertIn("a", app._account_cooldowns)
            raise WechatAuthError("连接中断")
        app.auth_client.report_phone_result.side_effect = report_failed
        with patch("wechatauto.phone_friend_gui._interactive_desktop_available", return_value=True), \
             patch("wechatauto.phone_friend_gui._set_task_awake", return_value=True):
            app._run_task(TaskConfig(account, "", "", 0, 0, ("13800138000",)), "token")
        self.assertEqual(next(event for event in app.events.queue if event[0] == "done")[1], "error")
        self.assertEqual(ops.add_phone.call_count, 1)

    def test_sent_count_survives_backend_report_failure(self):
        app = self.make_app()
        account = LoggedAccount("a", "wxid_a", "甲", 1, 11)
        ops = Mock()
        ops.detect_risk_control.return_value = None
        ops.dismiss_blocking_popups.return_value = 0
        ops.add_phone.return_value = {"added": True, "reason": "ok"}
        app._bind_task_account = Mock(return_value=(account, ops))
        app.auth_client.report_phone_result.side_effect = WechatAuthError("连接中断")
        with patch("wechatauto.phone_friend_gui._interactive_desktop_available", return_value=True), \
             patch("wechatauto.phone_friend_gui._set_task_awake", return_value=True):
            app._run_task(TaskConfig(account, "", "", 0, 0, ("13800138000",)), "token")
        self.assertEqual(ops.add_phone.call_count, 1)
        done = next(event for event in app.events.queue if event[0] == "done")
        self.assertEqual(done[1], "error")
        self.assertEqual(done[3], 1)
        self.assertTrue(any(event[0] == "log" and "勿重复发送" in event[2]
                            for event in app.events.queue))

    def test_round_and_account_intervals_follow_actual_account_turns(self):
        a = LoggedAccount("a", "wxid_a", "甲", 1, 11)
        b = LoggedAccount("b", "wxid_b", "乙", 2, 22)
        c = LoggedAccount("c", "wxid_c", "丙", 3, 33)
        for accounts, wait, expected in (
                ((a, b, c), 10, [10, 10, 150, 10, 10, 150]),
                ((a, b), 7.5, [7.5, 150, 7.5, 150, 7.5, 150]),
                ((a,), 10, [150] * 6)):
            with self.subTest(accounts=len(accounts), account_interval=wait):
                app = self.make_app()
                ops = Mock()
                ops.detect_risk_control.return_value = None
                ops.dismiss_blocking_popups.return_value = 0
                ops.add_phone.return_value = {"added": True, "reason": "ok"}
                app._bind_task_account = Mock(side_effect=lambda account, conf: (account, ops))
                phones = tuple("1380013800%d" % i for i in range(7))
                config = TaskConfig(a, "", "", 120, 180, phones,
                                    accounts=accounts, account_interval=wait)
                with patch("wechatauto.phone_friend_gui._interactive_desktop_available", return_value=True), \
                     patch("wechatauto.phone_friend_gui._is_live_account_window", return_value=True), \
                     patch("wechatauto.phone_friend_gui._set_task_awake", return_value=True), \
                     patch("wechatauto.phone_friend_gui.random.uniform", return_value=150):
                    app._run_task(config, "token")
                self.assertEqual([call.args[0] for call in app._wait_interval.call_args_list], expected)
                records = [call.args[1] for call in app.auth_client.report_phone_result.call_args_list]
                self.assertEqual([r["wxid"] for r in records],
                                 [accounts[i % len(accounts)].wxid for i in range(7)])
                self.assertEqual([r["phone"] for r in records], list(phones))
                done = next(event for event in app.events.queue if event[0] == "done")
                self.assertEqual(done[1:], ("completed", "任务完成", 7, 0, 0))

    def test_legacy_round_minutes_does_not_add_round_wait(self):
        app = self.make_app()
        account = LoggedAccount("a", "wxid_a", "甲", 1, 11)
        ops = Mock()
        ops.detect_risk_control.return_value = None
        ops.dismiss_blocking_popups.return_value = 0
        ops.add_phone.return_value = {"added": True, "reason": "ok"}
        app._bind_task_account = Mock(return_value=(account, ops))
        config = TaskConfig(account, "", "", 0, 0, ("13800138000", "13900139000"),
                            round_minutes=99)
        with patch("wechatauto.phone_friend_gui._interactive_desktop_available", return_value=True), \
             patch("wechatauto.phone_friend_gui._is_live_account_window", return_value=True), \
             patch("wechatauto.phone_friend_gui._set_task_awake", return_value=True):
            app._run_task(config, "token")
        self.assertEqual(app._wait_interval.call_args_list, [unittest.mock.call(0.0)])

    def test_stop_interrupts_controller_wait(self):
        app = self.make_app()
        app.controller.pause()
        app.controller.stop()
        with self.assertRaises(TaskStopped):
            app.controller.checkpoint()


    def test_group_uses_one_account_and_existing_friends_do_not_consume_limit(self):
        app = self.make_app()
        a = LoggedAccount("a", "wxid_a", "甲", 1, 11)
        b = LoggedAccount("b", "wxid_b", "乙", 2, 22)
        ops = Mock()
        ops.detect_risk_control.return_value = None
        ops.dismiss_blocking_popups.return_value = 0
        ops.db.get_groups.return_value = [{"name": "测试群", "members": [
            {"username": "wxid_a", "nick_name": "甲"},
            {"username": "friend", "nick_name": "已是好友"},
            {"username": "new1", "nick_name": "新成员一"},
            {"username": "new2", "nick_name": "新成员二"},
        ]}]
        ops.add.side_effect = [{"added": False, "reason": "already-friend"},
                               {"added": True, "reason": "ok"}]
        app._bind_task_account = Mock(return_value=(a, ops))
        config = TaskConfig(a, "", "", 0, 0, (), "GROUP", "测试群", (), 1,
                            accounts=(a, b), round_minutes=0)
        with patch("wechatauto.phone_friend_gui._interactive_desktop_available", return_value=True), \
             patch("wechatauto.phone_friend_gui._is_live_account_window", return_value=True), \
             patch("wechatauto.phone_friend_gui._set_task_awake", return_value=True):
            app._run_task(config, "token")
        self.assertEqual(ops.add.call_count, 2)
        self.assertEqual(app._bind_task_account.call_count, 1)
        self.assertEqual(app._bind_task_account.call_args.args[0], a)
        done = next(event for event in app.events.queue if event[0] == "done")
        self.assertEqual(done[1], "completed")
        self.assertEqual(done[3], 1)

    def test_group_skips_backend_success_and_records_remaining_target(self):
        app = self.make_app()
        account = LoggedAccount("a", "wxid_a", "甲", 1, 11)
        ops = Mock()
        ops.detect_risk_control.return_value = None
        ops.dismiss_blocking_popups.return_value = 0
        ops.db.get_groups.return_value = [{"name": "测试群", "members": [
            {"username": "sent", "nick_name": "已发送"},
            {"username": "new", "nick_name": "新成员"},
        ]}]
        ops.add.return_value = {"added": True, "reason": "ok"}
        app.auth_client.group_completed_targets.return_value = {"sent"}
        app._bind_task_account = Mock(return_value=(account, ops))
        config = TaskConfig(account, "", "", 0, 0, (), "GROUP", "测试群", (), 2)
        with patch("wechatauto.phone_friend_gui._interactive_desktop_available", return_value=True), \
             patch("wechatauto.phone_friend_gui._is_live_account_window", return_value=True), \
             patch("wechatauto.phone_friend_gui._set_task_awake", return_value=True):
            app._run_task(config, "device:test-device")
        self.assertEqual(ops.add.call_count, 1)
        report = app.auth_client.report_phone_result.call_args.args[1]
        self.assertEqual(report["targetWxid"], "new")
        self.assertEqual(report["groupName"], "测试群")
        from wechatauto.group_request_history import GroupRequestHistory
        self.assertEqual(GroupRequestHistory().completed("wxid_a"), {"new"})

    def test_group_all_members_with_history_finishes_without_sending(self):
        app = self.make_app()
        account = LoggedAccount("a", "wxid_a", "甲", 1, 11)
        ops = Mock()
        ops.db.get_groups.return_value = [{"name": "测试群", "members": [
            {"username": "sent", "nick_name": "已发送"}]}]
        app.auth_client.group_completed_targets.return_value = {"sent"}
        app._bind_task_account = Mock(return_value=(account, ops))
        config = TaskConfig(account, "", "", 0, 0, (), "GROUP", "测试群", (), 2)
        with patch("wechatauto.phone_friend_gui._set_task_awake", return_value=True):
            app._run_task(config, "device:test-device")
        ops.add.assert_not_called()
        done = next(event for event in app.events.queue if event[0] == "done")
        self.assertEqual(done[1], "completed")
        self.assertEqual(done[5], 1)

    def test_group_success_is_remembered_before_backend_report_failure(self):
        app = self.make_app()
        account = LoggedAccount("a", "wxid_a", "甲", 1, 11)
        ops = Mock()
        ops.detect_risk_control.return_value = None
        ops.dismiss_blocking_popups.return_value = 0
        ops.db.get_groups.return_value = [{"name": "测试群", "members": [
            {"username": "new", "nick_name": "新成员"}]}]
        ops.add.return_value = {"added": True, "reason": "ok"}
        app.auth_client.report_phone_result.side_effect = WechatAuthError("连接中断")
        app._bind_task_account = Mock(return_value=(account, ops))
        config = TaskConfig(account, "", "", 0, 0, (), "GROUP", "测试群", (), 2)
        with patch("wechatauto.phone_friend_gui._interactive_desktop_available", return_value=True), \
             patch("wechatauto.phone_friend_gui._is_live_account_window", return_value=True), \
             patch("wechatauto.phone_friend_gui._set_task_awake", return_value=True):
            app._run_task(config, "device:test-device")
        from wechatauto.group_request_history import GroupRequestHistory
        self.assertEqual(GroupRequestHistory().completed("wxid_a"), {"new"})
        done = next(event for event in app.events.queue if event[0] == "done")
        self.assertEqual(done[1], "error")
        self.assertEqual(done[3], 1)

    def test_single_account_resumes_after_its_own_cooldown(self):
        app = self.make_app()
        a = LoggedAccount("a", "wxid_a", "甲", 1, 11)
        ops = Mock()
        ops.detect_risk_control.return_value = None
        ops.dismiss_blocking_popups.return_value = 0
        ops.add_phone.side_effect = [
            {"added": False, "risk_control": True, "reason": "risk-control：操作频繁"},
            {"added": True, "reason": "ok"},
        ]
        app._bind_task_account = Mock(return_value=(a, ops))
        clock = [0.0]
        app._wait_interval.side_effect = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
        config = TaskConfig(a, "", "", 0, 0, ("13800138000",), recovery_hours=1 / 3600)
        with patch("wechatauto.phone_friend_gui._interactive_desktop_available", return_value=True), \
             patch("wechatauto.phone_friend_gui._is_live_account_window", return_value=True), \
             patch("wechatauto.phone_friend_gui._set_task_awake", return_value=True), \
             patch("wechatauto.phone_friend_gui.time.monotonic", side_effect=lambda: clock[0]):
            app._run_task(config, "token")
        self.assertEqual(clock[0], 1.0)
        self.assertEqual(ops.add_phone.call_count, 2)
        self.assertNotIn("a", app._account_cooldowns)
        self.assertEqual(next(event for event in app.events.queue if event[0] == "done")[1], "completed")

    def test_rebind_resolves_new_pid_without_reusing_old_window(self):
        app = self.make_app()
        old = LoggedAccount("a", "wxid_a", "甲", 1, 11)
        new = LoggedAccount("a", "wxid_a", "甲", 2, 22)
        config = TaskConfig(old, "", "", 0, 0, ("13800138000",))
        with patch("wechatauto.phone_friend_gui.discover_logged_accounts", side_effect=[[old], [new]]), \
             patch("wechatauto.phone_friend_gui._is_live_account_window", return_value=True), \
             patch("wechatauto.phone_friend_gui.WeChatUIA") as uia, \
             patch("wechatauto.phone_friend_gui._ensure_account_uia", side_effect=[False, True]), \
             patch("wechatauto.phone_friend_gui.WeChatDB") as database:
            bound, ops = app._bind_task_account(old, config)
        self.assertEqual(bound.pid, 22)
        self.assertEqual([call.kwargs["hwnd"] for call in uia.call_args_list], [1, 2])
        database.assert_called_once_with(account="a")


if __name__ == "__main__":
    unittest.main()

