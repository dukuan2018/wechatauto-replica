import threading
import os
import sqlite3
import tempfile
import time
import unittest
import queue
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch, Mock

from wechatauto.phone_friend_gui import (
    DESKTOP_VERSION,
    ES_CONTINUOUS,
    ES_DISPLAY_REQUIRED,
    ES_SYSTEM_REQUIRED,
    LoggedAccount,
    PhoneFriendApp,
    TaskController,
    TaskStopped,
    _account_for_process,
    _account_for_process_start,
    _assign_accounts_by_session_order,
    _auth_user_from_profile,
    _build_record_payload,
    _cached_self_info,
    _clear_auth_session,
    _ensure_account_uia,
    _is_wechat_main_window,
    _load_auth_session,
    _load_nickname_cache,
    _preferred_main_windows,
    _resolve_current_account,
    _save_auth_session,
    _set_task_awake,
    filter_group_names,
    resolve_group_name,
    parse_task_values,
    parse_interval_range,
    parse_excluded_wxids,
    prepare_group_targets,
)
from wechatauto.group_friend import GroupAddFriendOps
from wechatauto.wechat_auth import AuthUser, WechatAuthError


class PhoneFriendGuiTests(unittest.TestCase):
    def test_greeting_result_uses_log_without_nonmodal_popup(self):
        app = PhoneFriendApp.__new__(PhoneFriendApp)
        app._input_resume_pending = False
        app.events = queue.Queue()
        app.events.put(("greeting_ready", "account-1", "wxid_friend", "好友甲", True))
        app.accounts = {"账号甲": LoggedAccount("account-1", "wxid_self", "账号甲", 1, 11)}
        app._log = Mock()
        app.root = Mock()

        with patch("wechatauto.phone_friend_gui.tk.Toplevel") as popup:
            app._poll_events()

        popup.assert_not_called()
        app._log.assert_called_once()
        self.assertIn("好友甲", app._log.call_args.args[0])

    def test_desktop_version_is_v2_16(self):
        self.assertEqual(DESKTOP_VERSION, "v2.16")

    def test_task_awake_sets_and_restores_windows_execution_state(self):
        calls = []

        def setter(flags):
            calls.append(flags)
            return 1

        self.assertTrue(_set_task_awake(True, setter=setter))
        self.assertTrue(_set_task_awake(False, setter=setter))
        self.assertEqual(calls, [
            ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED,
            ES_CONTINUOUS,
        ])

    def test_request_label_action_supports_wechat_4_2_placeholder(self):
        class FakeControl:
            def __init__(self, name="", class_name="", children=()):
                self.Name = name
                self.ClassName = class_name
                self.AutomationId = ""
                self._children = list(children)
                self._next = None
                for index, child in enumerate(self._children):
                    child._next = (self._children[index + 1]
                                   if index + 1 < len(self._children) else None)

            def GetChildren(self):
                return self._children

            def GetFirstChildControl(self):
                return self._children[0] if self._children else None

            def GetNextSiblingControl(self):
                return self._next

        action = FakeControl("搜索或创建标签...", "mmui::XLineEdit")
        root = FakeControl(children=[FakeControl("标签", "Text"), action])
        ops = GroupAddFriendOps.__new__(GroupAddFriendOps)

        self.assertIs(ops._request_label_action(root), action)

    def test_group_navigation_rejects_internal_chatroom_id(self):
        ops = GroupAddFriendOps.__new__(GroupAddFriendOps)

        result = ops.open_group("20405467762@chatroom")

        self.assertFalse(result["ok"])
        self.assertIn("显示名称", result["reason"])

    def test_uia_activation_retries_after_foregrounding_window(self):
        class FakeUIA:
            def __init__(self):
                self.calls = []

            def ensure_materialized(self, timeout, force=False):
                self.calls.append((timeout, force))
                return force

            @staticmethod
            def _force_foreground(hwnd):
                return hwnd == 100

            @staticmethod
            def describe_layout():
                return {"layout": "main"}

        account = LoggedAccount("account", "wxid", "昵称", 100, 10)
        uia = FakeUIA()

        self.assertTrue(_ensure_account_uia(uia, account, timeout=1.0))
        self.assertEqual(uia.calls, [(1.0, False), (1.0, True)])

    def test_resolves_restarted_wechat_by_stable_account_identity(self):
        selected = LoggedAccount(
            "wxid_example_suffix", "wxid_example", "测试账号", 100, 10)
        restarted = LoggedAccount(
            "wxid_example_suffix", "wxid_example", "测试账号", 200, 20)

        resolved = _resolve_current_account(selected, [restarted])

        self.assertEqual(resolved.pid, 20)
        self.assertEqual(resolved.hwnd, 200)

    def test_record_payload_includes_executing_wechat_nickname(self):
        account = LoggedAccount(
            "wxid_example_suffix", "wxid_example", "执行账号昵称", 100, 10)

        payload = _build_record_payload(
            "request-1", account, "13800138000", "标签", "申请语", True, "")

        self.assertEqual(payload["wx_nick"], "执行账号昵称")
        self.assertEqual(payload["wxid"], "wxid_example")
        self.assertEqual(payload["sendStatus"], 1)

    def test_group_target_filter_excludes_wxids_and_ambiguous_names(self):
        groups = [{
            "name": "测试群",
            "username": "room@chatroom",
            "members": [
                {"username": "self", "nick_name": "我"},
                {"username": "skip", "nick_name": "排除的人"},
                {"username": "one", "nick_name": "成员甲"},
                {"username": "two", "nick_name": "重复昵称"},
                {"username": "three", "nick_name": "重复昵称"},
            ],
        }]

        targets = prepare_group_targets(
            groups, "测试群", parse_excluded_wxids("skip\ntwo\nskip"), "self")

        self.assertEqual(targets, [{"wxid": "one", "name": "成员甲"}])

    def test_group_target_skips_wxids_with_previous_success_records(self):
        groups = [{"name": "测试群", "members": [
            {"username": "sent-wxid", "nick_name": "已申请"},
            {"username": "new-wxid", "nick_name": "新成员"},
        ]}]
        targets = prepare_group_targets(
            groups, "测试群", (), "self", ("sent-wxid",))
        self.assertEqual(targets, [{"wxid": "new-wxid", "name": "新成员"}])

    def test_group_target_requires_exact_group_name(self):
        with self.assertRaisesRegex(ValueError, "找不到唯一的微信群"):
            prepare_group_targets([], "同名群", (), "self")

    def test_group_name_search_matches_partial_text_case_insensitively(self):
        names = ["南瓜会员群", "电影交流群", "NanguA Friends", "wxid_room@chatroom"]
        self.assertEqual(filter_group_names(names, "瓜会员"), ["南瓜会员群"])
        self.assertEqual(filter_group_names(names, "nangua"), ["NanguA Friends"])
        self.assertEqual(filter_group_names(names, ""), names[:3])
        self.assertEqual(filter_group_names(names, "@chatroom"), [])

    def test_direct_group_name_input_resolves_unique_partial_match(self):
        names = ["南瓜会员群", "南瓜电影群"]
        self.assertEqual(resolve_group_name(names, "会员"), "南瓜会员群")
        self.assertEqual(resolve_group_name(names, "南瓜电影群"), "南瓜电影群")
        with self.assertRaisesRegex(ValueError, "多个群"):
            resolve_group_name(names, "南瓜")
        with self.assertRaisesRegex(ValueError, "没有找到"):
            resolve_group_name(names, "不存在")

    def test_refuses_ambiguous_restarted_account_instances(self):
        selected = LoggedAccount(
            "wxid_example_suffix", "wxid_example", "测试账号", 100, 10)
        current = [
            LoggedAccount("wxid_example_suffix", "wxid_example", "测试账号", 200, 20),
            LoggedAccount("wxid_example_suffix", "wxid_example", "测试账号", 300, 30),
        ]

        with self.assertRaisesRegex(RuntimeError, "多个微信实例"):
            _resolve_current_account(selected, current)

    def test_ambiguous_account_prefers_the_original_live_binding(self):
        selected = LoggedAccount(
            "wxid_example_suffix", "wxid_example", "测试账号", 100, 10)
        current = [
            LoggedAccount("wxid_example_suffix", "wxid_example", "测试账号", 100, 10),
            LoggedAccount("wxid_example_suffix", "wxid_example", "测试账号", 300, 30),
        ]

        resolved = _resolve_current_account(selected, current)

        self.assertEqual((resolved.pid, resolved.hwnd), (10, 100))

    def test_main_window_match_uses_exact_title_and_qt_class(self):
        self.assertTrue(_is_wechat_main_window("微信", "Qt51514QWindowIcon"))
        self.assertTrue(_is_wechat_main_window("Weixin", "Qt51514QWindowIcon"))
        self.assertFalse(_is_wechat_main_window("微信音视频通话", "Qt51514QWindowIcon"))
        self.assertFalse(_is_wechat_main_window("微信", "Qt51514WxTrayIconMessageWindowClass"))

    def test_account_for_process_uses_process_wxid_before_open_files(self):
        import wechatauto.db as db

        original = db.extract_master_key_from_cfg
        try:
            db.extract_master_key_from_cfg = lambda pid: (
                "00" * 32, 0, "wxid_od5pm0l069g312")
            account = _account_for_process(
                21724, None,
                {"wxid_od5pm0l069g312_215e", "wxid_old_a1b2"})
        finally:
            db.extract_master_key_from_cfg = original
        self.assertEqual(account, "wxid_od5pm0l069g312_215e")

    def test_account_for_process_start_matches_unique_login_directory(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            active = root / "wxid_active_abcd"
            stale = root / "wxid_stale_efgh"
            active.mkdir()
            stale.mkdir()
            os.utime(active, (1030, 1030))
            os.utime(stale, (500, 500))
            process = type("Process", (), {"create_time": lambda self: 1000})()
            with patch("wechatauto.phone_friend_gui.psutil.Process",
                       return_value=process):
                account = _account_for_process_start(
                    123, root, {active.name, stale.name})
        self.assertEqual(account, active.name)

    def test_session_order_assignment_never_reuses_an_account(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            accounts = {
                "wxid_one_abcd": 1034,
                "wxid_two_abcd": 1057,
                "wxid_three_abcd": 1087,
                "wxid_four_abcd": 1105,
            }
            for name, modified in accounts.items():
                path = root / name
                path.mkdir()
                os.utime(path, (modified, modified))
            starts = {11: 1000, 22: 1005, 33: 1060, 44: 1062}

            def process(pid):
                return type("Process", (), {
                    "create_time": lambda self: starts[pid]
                })()

            with patch("wechatauto.phone_friend_gui.psutil.Process",
                       side_effect=process):
                assigned = _assign_accounts_by_session_order(
                    list(starts), root, set(accounts))

        self.assertEqual(len(assigned), 4)
        self.assertEqual(len(set(assigned.values())), 4)
        self.assertEqual(assigned[11], "wxid_one_abcd")
        self.assertEqual(assigned[44], "wxid_four_abcd")

    def test_auth_session_is_encrypted_round_trip_and_can_be_cleared(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "auth.dat"
            user = AuthUser("secret-token", "测试用户", "/avatar.png")

            _save_auth_session(user, path)
            raw = path.read_bytes()
            restored = _load_auth_session(path)

            self.assertNotIn(b"secret-token", raw)
            self.assertEqual(restored, user)
            _clear_auth_session(path)
            self.assertFalse(path.exists())

    def test_restored_profile_uses_latest_values_and_saved_fallback(self):
        saved = AuthUser("token-1", "旧昵称", "/old.png")

        current = _auth_user_from_profile(
            "token-1", {"nickName": "新昵称", "avatar": "/new.png"}, saved)
        fallback = _auth_user_from_profile("token-1", {}, saved)

        self.assertEqual(current, AuthUser("token-1", "新昵称", "/new.png"))
        self.assertEqual(fallback, saved)

    def test_preferred_main_windows_keeps_one_window_per_process(self):
        windows = [
            (10, 100, 0, "Weixin", "Qt51514QWindowIcon", False),
            (11, 100, 500000, "微信", "Qt51514QWindowIcon", True),
            (12, 100, 100, "Weixin", "Qt51514QWindowIcon", True),
            (20, 200, 400000, "Weixin", "Qt51514QWindowIcon", True),
        ]

        selected = _preferred_main_windows(windows)

        self.assertEqual({item[0] for item in selected}, {11, 20})

    def test_cached_self_info_reads_existing_decrypted_contact_db(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            cache_root = Path(temp_dir)
            account = "wxid_example_abcd"
            account_cache = cache_root / account
            account_cache.mkdir()
            connection = sqlite3.connect(account_cache / "contact__contact.db")
            connection.execute(
                "CREATE TABLE contact(username TEXT, nick_name TEXT)")
            connection.execute(
                "INSERT INTO contact(username, nick_name) VALUES (?, ?)",
                ("wxid_example", "测试昵称"),
            )
            connection.commit()
            connection.close()

            info = _cached_self_info(account, cache_root)

        self.assertEqual(info, {
            "username": "wxid_example", "nick_name": "测试昵称"})

    def test_parses_gui_values(self):
        message, label, interval_min, interval_max, phones = parse_task_values(
            "申请语", "直充2", "30", "60", "13800138000\n+86 13900139000")
        self.assertEqual(message, "申请语")
        self.assertEqual(label, "直充2")
        self.assertEqual((interval_min, interval_max), (30.0, 60.0))
        self.assertEqual(phones, ("13800138000", "13900139000"))

    def test_rejects_invalid_gui_values(self):
        with self.assertRaisesRegex(ValueError, "间隔"):
            parse_task_values("申请语", "直充2", "x", "60", "13800138000")
        with self.assertRaisesRegex(ValueError, "最小值"):
            parse_interval_range("61", "60")
        with self.assertRaisesRegex(ValueError, "手机号"):
            parse_task_values("申请语", "直充2", "30", "60", "123")

    def test_allows_empty_message_and_label(self):
        message, label, interval_min, interval_max, phones = parse_task_values(
            "", "", "30", "60", "13800138000")
        self.assertEqual(message, "")
        self.assertEqual(label, "")
        self.assertEqual((interval_min, interval_max), (30.0, 60.0))
        self.assertEqual(phones, ("13800138000",))

    def test_nickname_cache_round_trip(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "wechat_accounts.json"
            from wechatauto.phone_friend_gui import _remember_account_nickname
            _remember_account_nickname("wxid_example_abcd", "测试昵称", path)
            self.assertEqual(
                _load_nickname_cache(path), {"wxid_example_abcd": "测试昵称"})

    def test_controller_pauses_resumes_and_stops(self):
        controller = TaskController()
        controller.activate()
        self.assertTrue(controller.pause())
        passed = threading.Event()

        def wait_checkpoint():
            controller.checkpoint()
            passed.set()

        worker = threading.Thread(target=wait_checkpoint)
        worker.start()
        time.sleep(0.05)
        self.assertFalse(passed.is_set())
        self.assertTrue(controller.resume())
        worker.join(1)
        self.assertTrue(passed.is_set())
        controller.stop()
        with self.assertRaises(TaskStopped):
            controller.checkpoint()


class DeviceTaskAuthorizationTests(unittest.TestCase):
    def setUp(self):
        self.app = PhoneFriendApp.__new__(PhoneFriendApp)
        self.app.auth_client = Mock()
        self.app.device_id = "0" * 32
        self.app.events = queue.Queue()
        self.app.controller = Mock()
        self.app._queue_log = Mock()

    def test_start_checks_device_without_legacy_get_info(self):
        app = self.app
        app.auth_client.helper_user_info.return_value = {"activated": True, "expireTime": "2030-01-01 00:00:00"}
        token = "device:" + app.device_id
        app._verify_auth_worker("config", token)
        app.auth_client.user_info.assert_not_called()
        app.auth_client.helper_user_info.assert_called_once_with(token)
        self.assertEqual(app.events.get_nowait()[0], "device_validity")
        self.assertEqual(app.events.get_nowait(), ("auth_verified", "config", token, ""))

    def test_start_expired_device_prevents_task(self):
        app = self.app
        app.auth_client.helper_user_info.side_effect = WechatAuthError("设备已过期")
        token = "device:" + app.device_id
        app._verify_auth_worker("config", token)
        self.assertEqual(app.events.get_nowait(), ("auth_verified", "config", token, "设备已过期"))
        self.assertTrue(app.events.empty())

    def test_each_friend_operation_revalidates_and_expiry_prevents_send(self):
        app = self.app
        app.auth_client.validate_device.side_effect = [{"expireTime": "2030-01-01 00:00:00"}, WechatAuthError("设备已过期")]
        ops = Mock()
        ops.detect_risk_control.return_value = ""
        ops.dismiss_blocking_popups.return_value = 0
        ops.add_phone.return_value = {"added": True, "reason": "ok"}
        config = SimpleNamespace(message="你好", label="标签")
        self.assertTrue(app._perform_friend_operation(ops, config, "PHONE", "13800138000", "")["added"])
        with self.assertRaises(WechatAuthError):
            app._perform_friend_operation(ops, config, "PHONE", "13900139000", "")
        self.assertEqual(app.auth_client.validate_device.call_count, 2)
        ops.add_phone.assert_called_once_with("13800138000", message="你好", dry_run=False, label="标签")


if __name__ == "__main__":
    unittest.main()
