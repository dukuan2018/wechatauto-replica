import json
import os
import unittest
import base64
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from unittest.mock import patch

from wechatauto.wechat_auth import (
    WechatAuthClient, WechatAuthError, WechatQuotaError,
)


class Response:
    def __init__(self, payload, content_type="application/json"):
        self.payload = payload
        self.headers = {"Content-Type": content_type}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _limit=-1):
        return self.payload


class WechatAuthTests(unittest.TestCase):
    def test_ssl_context_keeps_certificate_and_hostname_verification(self):
        import ssl

        context = WechatAuthClient._ssl_context()

        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)

    def test_default_backend_url_uses_production_api_prefix(self):
        with patch.dict(os.environ, {}, clear=True), \
             patch.object(WechatAuthClient, "_device_config_paths", return_value=[]):
            client = WechatAuthClient()
        self.assertEqual(client.base_url, "https://discount.yidaw.cn/prod-api")

    def test_create_qr_uses_service_account_oauth_url_and_generates_qr(self):
        payload = json.dumps({
            "code": 200,
            "url": "https://open.weixin.qq.com/connect/oauth2/authorize?appid=a&state=state-1#wechat_redirect",
            "state": "state-1",
        }).encode()
        client = WechatAuthClient("http://localhost:8080")
        with patch("wechatauto.wechat_auth.urllib.request.urlopen",
                   return_value=Response(payload)) as open_url:
            qr = client.create_qr()
            image = client.qr_image_bytes(qr.image)

        self.assertEqual(qr.ticket, "state-1")
        self.assertTrue(image.startswith(b"\x89PNG\r\n\x1a\n"))
        request = open_url.call_args.args[0]
        self.assertEqual(request.full_url, "http://localhost:8080/wxMpAuthUrl")
        self.assertEqual(request.get_method(), "GET")

    def test_poll_uses_backend_oauth_state_status_endpoint(self):
        client = WechatAuthClient("http://localhost:8080")
        with patch("wechatauto.wechat_auth.urllib.request.urlopen",
                   return_value=Response(b'{"code":200,"status":"WAITING"}')) as open_url:
            result = client.poll("state-1")

        request = open_url.call_args.args[0]
        self.assertEqual(
            request.full_url,
            "http://localhost:8080/wxMpLoginStatus?state=state-1")
        self.assertEqual(result["status"], "WAITING")

    def test_resolves_confirmed_user_from_ruoyi_user_fields(self):
        client = WechatAuthClient("http://localhost:8080")
        user = client.resolve_user("token-1", {
            "fullServiceAuthorized": True,
            "user": {"nickName": "南瓜", "avatar": "/profile/avatar.png"}
        })
        self.assertEqual(user.token, "token-1")
        self.assertEqual(user.nickname, "南瓜")
        self.assertEqual(user.avatar, "/profile/avatar.png")

    def test_resolve_user_does_not_substitute_existing_backend_profile(self):
        client = WechatAuthClient("http://localhost:8080")
        with patch.object(client, "user_info") as user_info:
            with self.assertRaisesRegex(WechatAuthError, "使用完整服务"):
                client.resolve_user("token-1", {
                    "fullServiceAuthorized": True, "token": "token-1"
                })
        user_info.assert_not_called()

    def test_resolve_user_requires_backend_full_service_confirmation(self):
        client = WechatAuthClient("http://localhost:8080")
        with self.assertRaisesRegex(WechatAuthError, "新版后台接口"):
            client.resolve_user("token-1", {
                "token": "token-1",
                "user": {"nickName": "南瓜", "avatar": "/old.png"}
            })

    def test_get_info_reads_ruoyi_top_level_user(self):
        client = WechatAuthClient("http://localhost:8080")
        payload = b'{"code":200,"user":{"nickName":"Pumpkin","avatar":"/avatar.png"}}'
        with patch("wechatauto.wechat_auth.urllib.request.urlopen",
                   return_value=Response(payload)) as open_url:
            user = client.user_info("token-1")

        request = open_url.call_args.args[0]
        self.assertEqual(request.full_url, "http://localhost:8080/getInfo")
        self.assertEqual(request.get_header("Authorization"), "Bearer token-1")
        self.assertEqual(user["nickName"], "Pumpkin")

    def test_resolve_user_requires_full_wechat_profile(self):
        client = WechatAuthClient("http://localhost:8080")
        with self.assertRaisesRegex(WechatAuthError, "使用完整服务"):
            client.resolve_user("token-1", {
                "fullServiceAuthorized": True,
                "user": {"nickName": "南瓜", "avatar": ""}
            })
    def test_logout_uses_ruoyi_security_logout(self):
        client = WechatAuthClient("http://localhost:8080")
        with patch("wechatauto.wechat_auth.urllib.request.urlopen",
                   return_value=Response(b'{"code":200}')) as open_url:
            client.logout("token-1")

        request = open_url.call_args.args[0]
        self.assertEqual(request.full_url, "http://localhost:8080/logout")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Authorization"), "Bearer token-1")

    def test_helper_user_info_sends_token_without_wxid(self):
        client = WechatAuthClient("http://localhost:8080")
        payload = b'{"code":200,"data":{"balance":4}}'
        with patch("wechatauto.wechat_auth.urllib.request.urlopen",
                   return_value=Response(payload)) as open_url:
            info = client.helper_user_info("token-1")

        request = open_url.call_args.args[0]
        self.assertEqual(request.full_url, "http://localhost:8080/wechat/helper/userInfo")
        self.assertEqual(request.get_header("Authorization"), "Bearer token-1")
        self.assertEqual(info["balance"], 4)

    def test_device_id_is_stable_and_does_not_expose_raw_mac(self):
        first = WechatAuthClient.device_id()
        second = WechatAuthClient.device_id()
        self.assertEqual(first, second)
        self.assertEqual(len(first), 32)
        self.assertNotIn(":", first)

    def _decode_device_body(self, request, action):
        envelope = json.loads(request.data.decode("utf-8"))
        packed = base64.b64decode(envelope["payload"])
        key = base64.b64decode(base64.b64encode(bytes(range(32))).decode("ascii"))
        nonce = packed[:12]
        aad = ("wechat-helper-device:v1:POST:/wechat/helper/device/" + action).encode()
        plain = AESGCM(key).decrypt(nonce, packed[12:], aad)
        return json.loads(plain.decode("utf-8"))

    def test_device_status_uses_encrypted_public_device_endpoint(self):
        client = WechatAuthClient("http://localhost:8080", device_crypto_key=base64.b64encode(bytes(range(32))).decode("ascii"))
        payload = b'{"code":200,"data":{"activated":true,"expireTime":"2030-01-01 00:00:00"}}'
        with patch("wechatauto.wechat_auth.urllib.request.urlopen", return_value=Response(payload)) as open_url:
            status = client.device_status("device-1")
        request = open_url.call_args.args[0]
        self.assertEqual(request.full_url, "http://localhost:8080/wechat/helper/device/status")
        self.assertIsNone(request.get_header("Authorization"))
        self.assertEqual(self._decode_device_body(request, "status")["data"], {"deviceId": "device-1"})
        self.assertTrue(status["activated"])

    def test_activate_device_sends_encrypted_code_and_device_id(self):
        client = WechatAuthClient("http://localhost:8080", device_crypto_key=base64.b64encode(bytes(range(32))).decode("ascii"))
        payload = b'{"code":200,"data":{"activated":true}}'
        with patch("wechatauto.wechat_auth.urllib.request.urlopen", return_value=Response(payload)) as open_url:
            status = client.activate_device("device-1", "abc-123")
        request = open_url.call_args.args[0]
        self.assertEqual(request.full_url, "http://localhost:8080/wechat/helper/device/activate")
        self.assertEqual(self._decode_device_body(request, "activate")["data"], {"deviceId": "device-1", "code": "abc-123"})
        self.assertTrue(status["activated"])

    def test_device_request_uses_new_nonce_for_each_request(self):
        client = WechatAuthClient("http://localhost:8080", device_crypto_key=base64.b64encode(bytes(range(32))).decode())
        with patch.object(client, "_request", return_value={"data": {}}) as request:
            client.device_status("device-1")
            client.device_status("device-1")
        first, second = [call.kwargs["body"]["payload"] for call in request.call_args_list]
        self.assertNotEqual(first, second)
        packed = base64.b64decode(first)
        with self.assertRaises(Exception):
            AESGCM(bytes(range(32))).decrypt(packed[:12], packed[12:], b"wrong-route")

    def test_invalid_device_key_stops_before_network(self):
        client = WechatAuthClient(device_crypto_key="")
        with patch.object(client, "_request") as request:
            with self.assertRaises(WechatAuthError):
                client.device_status("device-1")
        request.assert_not_called()

    def test_expired_device_is_rejected_and_no_legacy_user_request(self):
        client = WechatAuthClient()
        with patch.object(client, "device_status", return_value={"activated": False}), patch.object(client, "_request") as request:
            with self.assertRaises(WechatAuthError):
                client.helper_user_info("device:device-1")
        request.assert_not_called()

    def test_valid_device_has_no_fabricated_balance(self):
        client = WechatAuthClient()
        with patch.object(client, "device_status", return_value={"activated": True, "expireTime": "2030-01-01 00:00:00"}):
            info = client.helper_user_info("device:device-1")
        self.assertNotIn("balance", info)

    def test_group_history_returns_completed_target_wxids(self):
        client = WechatAuthClient()
        with patch.object(client, "_device_request", return_value={
                "targetWxids": ["wxid_sent"]}) as request:
            result = client.group_completed_targets(
                "device:device-1", "wxid_executor", ["wxid_sent", "wxid_new", "wxid_new"])
        self.assertEqual(result, {"wxid_sent"})
        request.assert_called_once_with("group-history", {
            "deviceId": "device-1", "wxid": "wxid_executor",
            "targetWxids": ["wxid_sent", "wxid_new"]})

    def test_group_history_skips_request_for_empty_member_list(self):
        client = WechatAuthClient()
        with patch.object(client, "_device_request") as request:
            self.assertEqual(client.group_completed_targets("device:device-1", "wxid_executor", []), set())
        request.assert_not_called()

    def test_group_history_batches_large_groups(self):
        client = WechatAuthClient()
        targets = ["wxid_%d" % index for index in range(501)]
        with patch.object(client, "_device_request", return_value={"targetWxids": []}) as request:
            self.assertEqual(client.group_completed_targets("device:device-1", "executor", targets), set())
        self.assertEqual([len(call.args[1]["targetWxids"]) for call in request.call_args_list],
                         [200, 200, 101])

    def test_group_history_rejects_invalid_response_instead_of_sending_again(self):
        client = WechatAuthClient()
        with patch.object(client, "_device_request", return_value={}):
            with self.assertRaises(WechatAuthError):
                client.group_completed_targets("device:device-1", "executor", ["wxid_one"])

    def test_device_result_records_operation_with_nickname(self):
        client = WechatAuthClient()
        with patch.object(client, "_device_request", return_value={}) as request:
            client.report_phone_result("device:device-1", {"requestId": "r1", "wx_nick": "执行昵称", "sendStatus": 1})
        request.assert_called_once_with("operation", {"deviceId": "device-1", "requestId": "r1", "wxNick": "执行昵称", "sendStatus": 1})

    def test_client_config_uses_authenticated_helper_endpoint(self):
        client = WechatAuthClient("http://localhost:8080")
        payload = b'{"code":200,"data":{"version":"v1.6","customerWechat":"wx-test"}}'
        with patch("wechatauto.wechat_auth.urllib.request.urlopen",
                   return_value=Response(payload)) as open_url:
            config = client.client_config("token-1")

        request = open_url.call_args.args[0]
        self.assertEqual(request.full_url,
                         "http://localhost:8080/wechat/helper/clientConfig")
        self.assertEqual(request.get_header("Authorization"), "Bearer token-1")
        self.assertEqual(config["version"], "v1.6")

    def test_client_config_can_be_read_without_login(self):
        client = WechatAuthClient("http://localhost:8080")
        payload = b'{"code":200,"data":{"customerWechat":"wx-test"}}'
        with patch("wechatauto.wechat_auth.urllib.request.urlopen",
                   return_value=Response(payload)) as open_url:
            config = client.client_config()

        request = open_url.call_args.args[0]
        self.assertEqual(request.full_url,
                         "http://localhost:8080/wechat/helper/clientConfig")
        self.assertIsNone(request.get_header("Authorization"))
        self.assertEqual(config["customerWechat"], "wx-test")

    def test_qr_code_bytes_generates_png_from_text(self):
        client = WechatAuthClient("http://localhost:8080")
        image = client.qr_code_bytes("customer support payload")
        self.assertTrue(image.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_report_result_posts_idempotency_payload(self):
        client = WechatAuthClient("http://localhost:8080")
        body = {"requestId": "r-1", "sendStatus": 1}
        with patch("wechatauto.wechat_auth.urllib.request.urlopen",
                   return_value=Response(b'{"code":200,"data":{"remainingPoints":3}}')) as open_url:
            result = client.report_phone_result("token-1", body)

        request = open_url.call_args.args[0]
        self.assertEqual(request.full_url, "http://localhost:8080/wechat/helper/record")
        self.assertEqual(json.loads(request.data.decode("utf-8")), body)
        self.assertEqual(result["remainingPoints"], 3)

    def test_quota_conflict_is_reported_as_quota_error(self):
        client = WechatAuthClient("http://localhost:8080")
        payload = json.dumps({"code": 409, "msg": "额度不足，请联系客服"},
                             ensure_ascii=False).encode("utf-8")
        with patch("wechatauto.wechat_auth.urllib.request.urlopen",
                   return_value=Response(payload)):
            with self.assertRaises(WechatQuotaError):
                client.report_phone_result("token-1", {"requestId": "r-1"})

    def test_requires_ticket_and_qr_image(self):
        client = WechatAuthClient("http://localhost:8080")
        with patch("wechatauto.wechat_auth.urllib.request.urlopen",
                   return_value=Response(b'{"code":200,"url":"https://example.org"}')):
            with self.assertRaisesRegex(WechatAuthError, "state"):
                client.create_qr()

    def test_rejects_non_success_ruoyi_response(self):
        client = WechatAuthClient("http://localhost:8080")
        with patch("wechatauto.wechat_auth.urllib.request.urlopen",
                   return_value=Response(b'{"code":500,"msg":"service error"}')):
            with self.assertRaisesRegex(WechatAuthError, "service error"):
                client.poll("ticket-1")


if __name__ == "__main__":
    unittest.main()
