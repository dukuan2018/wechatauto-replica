# -*- coding: utf-8 -*-
"""真实 Tk 控件的离线检查；所有扫描、登录与微信操作均替换为模拟对象。"""
import tempfile
import tkinter as tk
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

from wechatauto.friend_task import DEFAULT_PARAMETERS
from wechatauto.phone_friend_gui import (
    ControlledPhoneAddFriendOps, LoggedAccount, PhoneFriendApp, TaskConfig,
)
from wechatauto.group_friend import GroupAddFriendOps


class GroupGenderFilterTests(unittest.TestCase):
    def test_group_member_gender_mismatch_skips_before_sending_request(self):
        ops = ControlledPhoneAddFriendOps(Mock(), uia=Mock(), db=Mock())
        ops.allowed_genders = ("female",)
        ops.open_group = Mock(return_value={"ok": True})
        ops.open_panel = Mock(return_value={"ok": True})
        ops.main_window = Mock(return_value=object())
        ops._find = Mock(return_value=object())
        row = type("Row", (), {"Name": "群成员"})()
        ops.search_member = Mock(return_value={"ok": True, "rows": [row], "row": row})
        ops.open_card = Mock(return_value={"ok": True, "card": object(), "row_name": "群成员"})
        ops._names = Mock(return_value=["性别：男"])
        ops.send_request = Mock()

        result = ops.add("测试群", "群成员")

        self.assertFalse(result["ok"])
        self.assertTrue(result["reason"].startswith("gender-filter"))
        ops.send_request.assert_not_called()


class FriendInterfaceTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        for name in ("_start_monitor", "refresh_accounts", "_restore_auth_session", "_ensure_groups_loaded", "_check_device_activation"):
            self.stack.enter_context(patch.object(PhoneFriendApp, name))
        self.stack.enter_context(patch("wechatauto.phone_friend_gui.load_parameters", return_value=dict(DEFAULT_PARAMETERS)))
        self.stack.enter_context(patch("wechatauto.phone_friend_gui.PhysicalInputMonitor"))
        self.root = tk.Tk()
        self.root.withdraw()
        self.app = PhoneFriendApp(self.root)
        self.sample = [LoggedAccount("a", "wxid_a", "账号甲", 1, 11),
                       LoggedAccount("b", "wxid_b", "账号乙", 2, 22),
                       LoggedAccount("c", "wxid_c", "账号丙", 3, 33)]
        self.app._apply_accounts(self.sample, "", announce=False)
        self.root.update_idletasks()

    def tearDown(self):
        for callback in self.root.tk.call("after", "info"):
            self.root.after_cancel(callback)
        self.root.destroy()
        self.stack.close()

    def test_update_button_is_left_of_customer_service_button(self):
        app = self.app
        self.assertEqual(app.update_button.cget("text"), "检查更新")
        self.assertEqual(app.update_button.winfo_parent(), app.support_button.winfo_parent())
        app.support_button.grid()
        self.assertLess(int(app.update_button.grid_info()["column"]),
                        int(app.support_button.grid_info()["column"]))
        app.support_button.grid_remove()
        self.assertEqual(str(app.update_button.cget("state")), "normal")

    def test_phone_multiselect_group_single_and_preserve_phone_selection(self):
        app = self.app
        app.account_checks["b"].set(True)
        app.account_checks["c"].set(True)
        app._on_account_checked()
        self.assertEqual(len(app._selected_accounts()), 3)
        app.add_type_var.set("GROUP")
        app._on_add_type_change()
        self.assertEqual(len(app._selected_accounts()), 1)
        self.assertTrue(all(isinstance(button, __import__("tkinter").ttk.Radiobutton)
                            for button in app.account_buttons))
        app.account_var.set(self.sample[1].display)
        app._on_account_selected()
        self.assertEqual(app._selected_account().account, "b")
        app.add_type_var.set("PHONE")
        app._on_add_type_change()
        self.assertEqual([account.account for account in app._selected_accounts()], ["a", "b", "c"])

    def test_phone_suffix_is_hidden_for_group_mode_and_restored_for_phone_mode(self):
        app = self.app
        self.assertTrue(app.phone_suffix_check.winfo_manager())
        app.phone_suffix_var.set(True)
        app.add_type_var.set("GROUP")
        app._on_add_type_change()
        self.assertFalse(app.phone_suffix_check.winfo_manager())
        self.assertFalse(app.phone_suffix_var.get())
        app.add_type_var.set("PHONE")
        app._on_add_type_change()
        self.assertTrue(app.phone_suffix_check.winfo_manager())

    def test_shows_only_first_four_accounts_in_one_row_and_limits_selection(self):
        accounts = [LoggedAccount(str(i), "wxid_%d" % i, "账号%d" % i, i + 1, i + 10)
                    for i in range(1, 7)]
        self.app._apply_accounts(accounts, "", announce=False)
        self.assertEqual(len(self.app.account_buttons), 4)
        self.assertEqual(len(self.app.account_status_vars), 4)
        self.assertEqual([button.master.grid_info()["row"] for button in self.app.account_buttons], [0, 0, 0, 0])
        self.assertEqual([button.master.grid_info()["column"] for button in self.app.account_buttons], [0, 1, 2, 3])
        self.app.account_checks["5"].set(True)
        self.app._on_account_checked()
        self.assertNotIn("5", [account.account for account in self.app._selected_accounts()])
        self.assertEqual([account.account for account in self.app._visible_accounts()], ["1", "2", "3", "4"])

    def test_saved_account_survives_pid_and_nickname_change(self):
        app = self.app
        app.account_checks["a"].set(False)
        app.account_checks["b"].set(True)
        app._on_account_checked()
        app._apply_accounts([LoggedAccount("b", "wxid_b", "新昵称", 200, 220)], "", announce=False)
        self.assertEqual(app._selected_account().nickname, "新昵称")
        self.assertEqual(app._selected_account().pid, 220)

    def test_layout_units_defaults_and_remark_no_phone(self):
        app = self.app
        self.assertIn("Tick.indicator", str(app.root.tk.call("ttk::style", "layout", "Tick.TCheckbutton")))
        self.assertEqual(app.recovery_hours_var.get(), "8")
        self.assertEqual(app.label_var.get(), "")
        self.assertEqual(app.message_text.get("1.0", "end-1c"), "")
        app.remark_prefix_var.set("ss")
        app.date_suffix_var.set(True)
        self.assertRegex(app.remark_example_var.get(), r"^备注示例：ss_\d{8}$")
        self.assertNotIn("张三", app.remark_example_var.get())
        app.phone_suffix_var.set(True)
        self.assertRegex(app.remark_example_var.get(), r"^备注示例：ss13800123456_\d{8}$")
        self.assertEqual(app.save_button.winfo_parent(), app.start_button.winfo_parent())
        self.assertLess(int(app.save_button.grid_info()["column"]), int(app.start_button.grid_info()["column"]))
        self.assertNotEqual(app.message_text.winfo_parent(), app.phone_text.winfo_parent())
        app._set_inputs_enabled(False)
        self.assertTrue(all(str(button.cget("state")) == "disabled" for button in app.account_buttons))
        app._set_inputs_enabled(True)
        self.assertEqual(str(app.start_time_entry.hour_entry.cget("state")), "disabled")
        self.assertEqual(str(app.start_time_entry.minute_entry.cget("state")), "disabled")
        app.start_enabled_var.set(True)
        app._update_timing_inputs()
        self.assertEqual(str(app.start_time_entry.hour_entry.cget("state")), "readonly")
        self.assertEqual(str(app.start_time_entry.minute_entry.cget("state")), "readonly")

    def test_timing_defaults_and_time_inputs_are_readonly_dropdowns(self):
        app = self.app
        ttk = __import__("tkinter").ttk
        self.assertEqual(app.interval_min_var.get(), "120")
        self.assertEqual(app.interval_max_var.get(), "180")
        self.assertEqual(app.account_interval_var.get(), "10")
        for clock in (app.start_time_entry, app.pause_time_entry):
            self.assertIsInstance(clock.hour_entry, ttk.Combobox)
            self.assertIsInstance(clock.minute_entry, ttk.Combobox)
            self.assertEqual(len(clock.hour_entry.cget("values")), 24)
            self.assertEqual(len(clock.minute_entry.cget("values")), 60)
            self.assertEqual(str(clock.hour_entry.cget("state")), "disabled")
            self.assertEqual(str(clock.minute_entry.cget("state")), "disabled")
        self.assertEqual(app.start_time_var.get(), "09:00")
        self.assertEqual(app.pause_time_var.get(), "18:00")
        app.start_hour_var.set("07")
        app.start_minute_var.set("35")
        self.assertEqual(app.start_time_var.get(), "07:35")
        app.start_enabled_var.set(True)
        app._update_timing_inputs()
        self.assertEqual(str(app.start_time_entry.hour_entry.cget("state")), "readonly")
        self.assertEqual(str(app.start_time_entry.minute_entry.cget("state")), "readonly")

    def test_activation_dialog_shows_device_label_and_copy_button(self):
        app = self.app
        app.open_activation_dialog()
        dialog = next(child for child in app.root.winfo_children()
                      if isinstance(child, tk.Toplevel))
        def descendants(parent):
            for child in parent.winfo_children():
                yield child
                yield from descendants(child)
        widgets = list(descendants(dialog))
        labels = [widget.cget("text") for widget in widgets
                  if isinstance(widget, __import__("tkinter").ttk.Label)]
        buttons = [widget for widget in widgets
                   if isinstance(widget, __import__("tkinter").ttk.Button)]
        self.assertIn("设备标识", labels)
        self.assertNotIn("设备唯一标识", labels)
        self.assertTrue(any(button.cget("text") == "复制" for button in buttons))

    def test_greeting_settings_uses_readonly_favorite_count_dropdown(self):
        app = self.app
        with patch.object(app.root, "wait_window"):
            app.open_greeting_settings()
            dialog = next(child for child in app.root.winfo_children()
                          if isinstance(child, tk.Toplevel))
            def descendants(parent):
                for child in parent.winfo_children():
                    yield child
                    yield from descendants(child)
            combo = next(widget for widget in descendants(dialog)
                         if isinstance(widget, __import__("tkinter").ttk.Combobox))
            self.assertEqual(combo.cget("values"), ("1条", "2条", "3条"))
            self.assertEqual(str(combo.cget("state")), "readonly")
            test_button = next(widget for widget in descendants(dialog)
                               if isinstance(widget, __import__("tkinter").ttk.Button)
                               and widget.cget("text") == "测试发送")
            self.assertTrue(test_button.winfo_exists())
            dialog.destroy()

    def test_greeting_configuration_is_saved_as_three_phrases_and_favorite_count(self):
        app = self.app
        app.greet_enabled_var.set(True)
        app.greet_favorites_var.set(True)
        app.greet_favorite_count_var.set("2")
        app.greet_messages = ["你好", "欢迎", "有需要找我"]
        values = app._parameter_values()
        self.assertTrue(values["greet_enabled"])
        self.assertEqual(values["greet_messages"], ["你好", "欢迎", "有需要找我"])
        self.assertTrue(values["greet_favorites"])
        self.assertEqual(values["greet_favorite_count"], "2")

    def test_start_task_config_accepts_greeting_settings(self):
        app = self.app
        app.greet_enabled_var.set(True)
        app.greet_favorites_var.set(True)
        app.greet_favorite_count_var.set("2")
        app.greet_messages = ["你好", "欢迎", "有需要找我"]
        options = app._validated_options()
        config = TaskConfig(app._selected_account(), "申请语", "标签", 30, 60,
                            ("13800138000",), **options)
        self.assertTrue(config.greet_enabled)
        self.assertEqual(config.greet_messages, ("你好", "欢迎", "有需要找我"))
        self.assertTrue(config.greet_favorites)
        self.assertEqual(config.greet_favorite_count, 2)

    def test_date_and_phone_suffix_can_both_be_selected(self):
        app = self.app
        app.date_suffix_var.set(True)
        app.phone_suffix_var.set(True)
        self.assertTrue(app.phone_suffix_var.get())
        self.assertTrue(app.date_suffix_var.get())
        self.assertRegex(app.remark_example_var.get(), r"13800123456_\d{8}$")
        app.keep_nickname_var.set(True)
        self.assertIn("张三13800123456_", app.remark_example_var.get())
        self.assertTrue(app._parameter_values()["keep_nickname"])

    def test_greeting_requires_phone_suffix_and_switching_back_restores_it(self):
        app = self.app
        app.greet_enabled_var.set(True)
        self.assertTrue(app.phone_suffix_var.get())
        app.phone_suffix_var.set(False)
        self.assertTrue(app.phone_suffix_var.get())
        app.date_suffix_var.set(True)
        self.assertTrue(app.phone_suffix_var.get())
        app.add_type_var.set("GROUP")
        app._on_add_type_change()
        self.assertFalse(app.phone_suffix_var.get())
        app.add_type_var.set("PHONE")
        app._on_add_type_change()
        self.assertTrue(app.phone_suffix_var.get())

    def test_phone_targets_move_to_processed_column_and_keep_pending_edit_state(self):
        app = self.app
        app.phone_text.insert("1.0", "13800138000, 13900139000\n\n13800138000")
        app._update_phone_count()
        app.phone_text.configure(state="disabled")
        app._set_phone_status("13800138000", "sent")
        self.assertEqual(app.phone_text.get("1.0", "end-1c"), "13900139000")
        self.assertEqual(str(app.phone_text.cget("state")), "disabled")
        self.assertEqual(app.pending_count_var.get(), "待处理：1")
        self.assertEqual(app.processed_count_var.get(), "已处理：1")
        self.assertEqual(app.processed_phone_text.get("1.0", "end-1c").strip(), "13800138000")
        self.assertEqual(app.processed_phone_text.tag_cget("phone-sent", "foreground"), "#08783e")
        app._set_phone_status("13800138000", "failed")
        self.assertEqual(app.processed_count_var.get(), "已处理：1")
        self.assertEqual(app.processed_phone_text.tag_cget("phone-failed", "foreground"), "#b42318")

    def test_processed_phone_edits_survive_new_results_and_refresh_counts(self):
        app = self.app
        processed = app.processed_phone_text
        self.assertEqual(str(processed.cget("state")), "normal")
        app._set_phone_status("13800138000", "sent")
        processed.delete("1.0", "end")
        processed.insert("1.0", "手工备注\n13900139000")
        self.root.update()
        self.assertEqual(app.processed_count_var.get(), "已处理：1")
        app._set_phone_status("13700137000", "failed")
        self.assertEqual(processed.get("1.0", "end-1c"), "手工备注\n13900139000\n13700137000\n")
        self.assertEqual(app.processed_count_var.get(), "已处理：2")
        self.assertIn("phone-failed", processed.tag_names("3.0"))
        app._set_phone_status("13800138000", "failed")
        self.assertNotIn("13800138000", processed.get("1.0", "end-1c"))
        processed.delete("1.0", "end")
        self.root.update()
        self.assertEqual(app.processed_count_var.get(), "已处理：0")

    def test_processed_phones_readonly_during_task_but_accept_result_updates(self):
        app = self.app
        processed = app.processed_phone_text
        app._set_inputs_enabled(False)
        self.assertEqual(str(processed.cget("state")), "disabled")
        processed.insert("end", "13900139000")
        self.assertEqual(processed.get("1.0", "end-1c"), "")
        app._set_phone_status("13800138000", "sent")
        self.assertEqual(processed.get("1.0", "end-1c"), "13800138000\n")
        self.assertEqual(str(processed.cget("state")), "disabled")
        app._set_inputs_enabled(True)
        self.assertEqual(str(processed.cget("state")), "normal")
        processed.delete("1.0", "end")
        self.assertEqual(processed.get("1.0", "end-1c"), "")

    def test_timing_gender_placement_and_phone_columns_are_visible(self):
        app = self.app
        self.root.deiconify()
        self.root.update()
        self.assertGreater(app.processed_phone_text.winfo_width(), 20)
        self.assertEqual(app.date_suffix_check.cget("text"), "日期后缀")
        self.assertEqual(app.phone_suffix_check.cget("text"), "手机号后缀")
        self.assertEqual(app.greet_enabled_check.cget("text"), "通过后打招呼")
        self.assertEqual(app.greet_settings_button.cget("text"), "打招呼设置")
        row_controls = [app.label_entry, app.remark_prefix_entry, app.date_suffix_check,
                        app.phone_suffix_check, app.greet_enabled_check, app.greet_settings_button]
        self.assertEqual(len({widget.master for widget in row_controls}), 1)
        tops = [widget.winfo_rooty() for widget in row_controls]
        self.assertLessEqual(max(tops) - min(tops), 6)
        self.assertLess(app.recovery_spin.winfo_rootx(), app.gender_checks[0].winfo_rootx())
        self.assertNotIn("全选为不限", str(app.root.tk.call("ttk::style", "configure", "TLabel")))

    def test_either_input_refreshes_shared_idle_timer_and_resumes_after_ten_seconds(self):
        app = self.app
        app.controller.activate()
        with patch("wechatauto.phone_friend_gui.time.monotonic", return_value=100):
            app._physical_input_detected()
        self.assertTrue(app._input_resume_pending)
        with patch("wechatauto.phone_friend_gui.time.monotonic", return_value=109):
            app._physical_input_detected()
        self.assertEqual(app._input_idle_since, 109)
        app._set_state = Mock()
        app._log = Mock()
        with patch("wechatauto.phone_friend_gui.time.monotonic", return_value=118.9):
            app._poll_events()
        self.assertTrue(app._input_resume_pending)
        with patch("wechatauto.phone_friend_gui.time.monotonic", return_value=119):
            app._poll_events()
        self.assertFalse(app._input_resume_pending)
        app._set_state.assert_called_with("running", "运行中")

    def test_manual_pause_cancels_automatic_input_resume(self):
        app = self.app
        app.controller.activate()
        app._physical_input_detected()
        app.pause_task()
        self.assertFalse(app._input_resume_pending)
        app._set_state = Mock()
        app._poll_events()
        app._set_state.assert_not_called()

    def test_account_interval_validation_persistence_and_disabled_state(self):
        app = self.app
        app.account_interval_var.set("7.5")
        self.assertEqual(app._parameter_values()["account_interval"], "7.5")
        self.assertEqual(app._validated_options()["account_interval"], 7.5)
        for value in ("-1", "nan", "inf", "abc"):
            app.account_interval_var.set(value)
            with self.assertRaisesRegex(ValueError, "每个微信号等待间隔"):
                app._validated_options()
        app.account_interval_var.set("0")
        self.assertEqual(app._validated_options()["account_interval"], 0)
        app._set_inputs_enabled(False)
        self.assertEqual(str(app.account_interval_spin.cget("state")), "disabled")
        app._set_inputs_enabled(True)
        self.assertEqual(str(app.account_interval_spin.cget("state")), "normal")

    def test_real_geometry_fits_minimum_window(self):
        self.root.deiconify()
        self.root.geometry("1080x800+50+50")
        self.root.update()
        widgets = [self.app.phone_text, self.app.message_text, self.app.log_text,
                   self.app.save_button, self.app.start_button, self.app.stop_button,
                   self.app.label_entry, self.app.remark_prefix_entry,
                   self.app.date_suffix_check, self.app.phone_suffix_check,
                   self.app.greet_enabled_check, self.app.greet_settings_button,
                   self.app.interval_min_spin, self.app.interval_max_spin, self.app.account_interval_spin,
                   self.app.start_time_entry, self.app.pause_time_entry, self.app.recovery_spin]
        left, top = self.root.winfo_rootx(), self.root.winfo_rooty()
        for widget in widgets:
            self.assertLessEqual(widget.winfo_rootx() - left + widget.winfo_width(), 1080)
            self.assertLessEqual(widget.winfo_rooty() - top + widget.winfo_height(), 800)
            self.assertGreater(widget.winfo_width(), 20)
            self.assertGreater(widget.winfo_height(), 15)


class PopupAndRemarkTests(unittest.TestCase):
    def test_closes_frequency_alert_without_confirming_friend_request(self):
        ops = GroupAddFriendOps.__new__(GroupAddFriendOps)
        main = Mock(ClassName="mmui::MainWindow", Name="微信")
        request = Mock(ClassName="mmui::VerifyFriendWindow", Name="申请添加朋友")
        alert = Mock(ClassName="mmui::AlertDialog", Name="提示")
        other = Mock(ClassName="Unknown", Name="普通窗口")
        controls = [(1, main), (2, request), (3, alert), (4, other)]
        button = object()
        ops._top_windows = Mock(side_effect=[controls, [(1, main), (2, request), (4, other)]])
        ops._names = Mock(side_effect=lambda ctrl, limit: ["操作频繁，请稍后再试"] if ctrl is alert else [])
        ops._find = Mock(return_value=button)
        ops._click = Mock(return_value={"ok": True})
        ops._wait_for_layout = Mock()
        self.assertEqual(ops.dismiss_blocking_popups(frequency_only=True), 1)
        ops._click.assert_called_once_with(3, button, raise_it=False)
        request.SendKeys.assert_not_called()
        main.SendKeys.assert_not_called()
        other.SendKeys.assert_not_called()

    def test_gui_remark_options_replace_old_phone_suffix(self):
        ops = GroupAddFriendOps.__new__(GroupAddFriendOps)
        ops.request_remark_options = ("ss", False)
        edit, dialog = object(), object()
        ops._fresh_dialog = Mock(return_value=dialog)
        ops._request_edit = Mock(return_value=edit)
        ops._click = Mock(return_value={"ok": True})
        ops._value = Mock(return_value="张三")
        ops._type_text = Mock(return_value=True)
        with patch("wechatauto.group_friend.rhythm.nap"):
            result = ops.configure_request(1, dialog, remark_suffix="13800138000")
        self.assertTrue(result["ok"])
        ops._type_text.assert_called_once_with(edit, "ss")
        self.assertEqual(result["request_remark"], "ss")


    def test_keep_nickname_writes_prefix_name_and_both_suffixes(self):
        ops = GroupAddFriendOps.__new__(GroupAddFriendOps)
        ops.request_remark_options = ("ss", True, True, True)
        ops.request_remark_phone = "13800138000"
        edit, dialog = object(), object()
        ops._fresh_dialog = Mock(return_value=dialog)
        ops._request_edit = Mock(return_value=edit)
        ops._click = Mock(return_value={"ok": True})
        ops._value = Mock(return_value="张三")
        ops._type_text = Mock(return_value=True)
        with patch("wechatauto.group_friend.rhythm.nap"):
            result = ops.configure_request(1, dialog)
        self.assertTrue(result["ok"])
        self.assertRegex(ops._type_text.call_args.args[1], r"^ss张三13800138000_\d{8}$")
        self.assertEqual(result["request_remark"], ops._type_text.call_args.args[1])
        ops._value.return_value = ""
        ops._type_text.reset_mock()
        with patch("wechatauto.group_friend.rhythm.nap"):
            self.assertFalse(ops.configure_request(1, dialog)["ok"])
        ops._type_text.assert_not_called()


if __name__ == "__main__":
    unittest.main()





