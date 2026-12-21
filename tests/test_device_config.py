"""设备部署配置的读取与 EXE 资源收集回归测试，不连接微信或后台。"""
import base64
import json
import os
from pathlib import Path
import runpy
import shutil
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

from wechatauto.wechat_auth import WechatAuthClient, WechatAuthError

PROJECT = Path(__file__).resolve().parents[1]
BUILD_CONFIG = runpy.run_path(str(PROJECT / "tools/device_build_config.py"))["device_config_data"]
KEY = base64.b64encode(bytes(range(32))).decode("ascii")


class DeviceConfigTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.env = patch.dict(os.environ, {"LOCALAPPDATA": str(self.root / "appdata")}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)

    def config(self, name, key=KEY):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"cryptoKey": key}), encoding="utf-8-sig")
        return path

    def test_source_config_is_relative_to_project_not_working_directory(self):
        with patch("wechatauto.wechat_auth.__file__", str(self.root / "wechatauto/wechat_auth.py")):
            self.assertEqual(WechatAuthClient._device_config_paths()[0], self.root / "device-api.json")

    def test_frozen_paths_prefer_executable_then_bundled_resource(self):
        with patch.object(sys, "frozen", True, create=True), \
             patch.object(sys, "executable", str(self.root / "release/helper.exe")), \
             patch.object(sys, "_MEIPASS", str(self.root / "bundle"), create=True):
            paths = WechatAuthClient._device_config_paths()
        self.assertEqual(paths[:2], [self.root / "release/device-api.json", self.root / "bundle/device-api.json"])

    def test_packaged_config_loads_without_appdata_or_environment(self):
        path = self.config("bundle/device-api.json")
        with patch.object(WechatAuthClient, "_device_config_paths", return_value=[path]):
            self.assertEqual(WechatAuthClient()._device_key(), bytes(range(32)))

    def test_explicit_key_precedes_environment_and_files(self):
        with patch.dict(os.environ, {"WECHAT_AUTO_DEVICE_CRYPTO_KEY": "invalid"}):
            self.assertEqual(WechatAuthClient(device_crypto_key=KEY)._device_key(), bytes(range(32)))

    def test_environment_precedes_files(self):
        with patch.dict(os.environ, {"WECHAT_AUTO_DEVICE_CRYPTO_KEY": KEY}), \
             patch.object(WechatAuthClient, "_device_config_paths", side_effect=AssertionError("不应读文件")):
            self.assertEqual(WechatAuthClient("http://localhost:8080")._device_key(), bytes(range(32)))

    def test_missing_new_config_can_use_legacy_file(self):
        legacy = self.config("legacy/device-api.json")
        with patch.object(WechatAuthClient, "_device_config_paths", return_value=[self.root / "missing.json", legacy]):
            self.assertEqual(WechatAuthClient()._device_key(), bytes(range(32)))

    def test_bad_override_does_not_silently_fall_back_to_bundled_key(self):
        bad = self.config("external/device-api.json", "")
        good = self.config("bundle/device-api.json")
        with patch.object(WechatAuthClient, "_device_config_paths", return_value=[bad, good]):
            with self.assertRaises(WechatAuthError):
                WechatAuthClient()._device_key()

    def test_invalid_config_shapes_are_rejected_before_network(self):
        path = self.root / "device-api.json"
        for payload in ("[]", "null", "{", '{"cryptoKey": 12}', '{"cryptoKey": "bad"}'):
            with self.subTest(payload=payload):
                path.write_text(payload, encoding="utf-8")
                client = WechatAuthClient()
                with patch.object(client, "_device_config_paths", return_value=[path]), patch.object(client, "_request") as request:
                    with self.assertRaises(WechatAuthError):
                        client.device_status("test-device")
                    request.assert_not_called()

    def test_backend_url_loads_from_packaged_config_and_is_used_for_requests(self):
        path = self.config("bundle/device-api.json")
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        data["apiBaseUrl"] = " https://example.com/custom-api/// "
        path.write_text(json.dumps(data), encoding="utf-8")
        with patch.object(WechatAuthClient, "_device_config_paths", return_value=[path]):
            client = WechatAuthClient()
        self.assertEqual(client.base_url, "https://example.com/custom-api")
        with patch("wechatauto.wechat_auth.urllib.request.urlopen") as open_url:
            open_url.return_value.__enter__.return_value.read.return_value = b'{"code":200,"data":{}}'
            client.client_config()
        self.assertEqual(open_url.call_args.args[0].full_url,
                         "https://example.com/custom-api/wechat/helper/clientConfig")

    def test_backend_url_priority_explicit_then_environment_then_config(self):
        with patch.dict(os.environ, {"WECHAT_AUTO_API_BASE_URL": "https://env.example.com/api/"}), \
             patch.object(WechatAuthClient, "_device_config_paths", side_effect=AssertionError("不应读文件")):
            self.assertEqual(WechatAuthClient("https://explicit.example.com/api/").base_url,
                             "https://explicit.example.com/api")
            self.assertEqual(WechatAuthClient().base_url, "https://env.example.com/api")

    def test_old_config_without_backend_url_keeps_default(self):
        path = self.config("device-api.json")
        with patch.object(WechatAuthClient, "_device_config_paths", return_value=[path]):
            self.assertEqual(WechatAuthClient().base_url, WechatAuthClient.DEFAULT_API_BASE_URL)

    def test_invalid_backend_url_does_not_fall_back_to_bundle(self):
        bad = self.config("external/device-api.json")
        good = self.config("bundle/device-api.json")
        for value in ("", None, 123, "example.com/api", "file:///config", "https://example.com/?q=1",
                      "https://example.com/#fragment", "http://[bad", "http://example.com:bad",
                      "https://exa mple.com", "https://user:password@example.com"):
            with self.subTest(value=value):
                bad.write_text(json.dumps({"apiBaseUrl": value, "cryptoKey": KEY}), encoding="utf-8")
                with patch.object(WechatAuthClient, "_device_config_paths", return_value=[bad, good]):
                    with self.assertRaisesRegex(WechatAuthError, "后台请求地址配置无效"):
                        WechatAuthClient()

    def test_build_accepts_valid_config_and_includes_it_at_resource_root(self):
        path = self.config("device-api.json")
        self.assertEqual(BUILD_CONFIG(self.root), [(str(path), ".")])

    def test_build_rejects_missing_empty_and_invalid_config(self):
        with self.assertRaises(RuntimeError):
            BUILD_CONFIG(self.root)
        for key in ("", "bad", base64.b64encode(bytes(16)).decode()):
            with self.subTest(key_length=len(key)):
                self.config("device-api.json", key)
                with self.assertRaises(RuntimeError):
                    BUILD_CONFIG(self.root)

    def test_build_rejects_invalid_backend_url(self):
        path = self.config("device-api.json")
        for value in ("", "example.com/api", "https://example.com/?q=1", "https://bad host"):
            with self.subTest(value=value):
                path.write_text(json.dumps({"apiBaseUrl": value, "cryptoKey": KEY}), encoding="utf-8")
                with self.assertRaisesRegex(RuntimeError, "apiBaseUrl"):
                    BUILD_CONFIG(self.root)

    def test_both_specs_include_config_before_analysis(self):
        path = self.config("device-api.json")
        tools = self.root / "tools"
        tools.mkdir()
        shutil.copyfile(PROJECT / "tools/device_build_config.py", tools / "device_build_config.py")
        hooks = types.ModuleType("PyInstaller.utils.hooks")
        hooks.collect_all = lambda *args: ([], [], [])
        hooks.collect_data_files = lambda *args: []
        collected = []

        class AnalysisReached(Exception):
            pass

        def analysis(*args, **kwargs):
            collected.append(kwargs["datas"])
            raise AnalysisReached()

        for name in ("微信好友批量添加.spec", "微信好友批量添加-fast.spec"):
            with self.subTest(spec=name), patch.dict(sys.modules, {"PyInstaller.utils.hooks": hooks}):
                with self.assertRaises(AnalysisReached):
                    runpy.run_path(str(PROJECT / name), init_globals={"SPECPATH": str(self.root), "Analysis": analysis})
                self.assertIn((str(path), "."), collected[-1])


if __name__ == "__main__":
    unittest.main()
