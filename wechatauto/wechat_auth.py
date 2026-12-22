# -*- coding: utf-8 -*-
"""RuoYi-Lxz activation and legacy authorization API client."""
from __future__ import annotations

import base64
import json
import os
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
import hashlib
import uuid
import time
from pathlib import Path
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from dataclasses import dataclass
from typing import Any, Dict, Optional

import qrcode
import certifi
from io import BytesIO


@dataclass(frozen=True)
class QrLogin:
    """网页 OAuth 授权票据与授权链接。"""

    ticket: str
    image: str


@dataclass(frozen=True)
class AuthUser:
    """已认证的 RuoYi 用户基本资料。"""

    token: str
    nickname: str
    avatar: str = ""


class WechatAuthError(RuntimeError):
    """登录接口不可用或返回的数据无效。"""


class WechatQuotaError(WechatAuthError):
    """额度不足，不能继续执行添加操作。"""


class WechatAuthClient:
    """调用 RuoYi 服务号网页 OAuth 接口。"""

    DEFAULT_API_BASE_URL = "https://discount.yidaw.cn/prod-api"

    def __init__(self, base_url: Optional[str] = None, timeout: float = 5.0,
                 device_crypto_key: Optional[str] = None):
        # 地址优先级：构造参数 > 环境变量 > device-api.json > 内置默认值。
        configured_url = base_url or os.environ.get("WECHAT_AUTO_API_BASE_URL")
        if not configured_url:
            config, config_path = self._read_device_config()
            configured_url = config.get("apiBaseUrl", self.DEFAULT_API_BASE_URL)
            source = str(config_path) if config_path else "device-api.json"
        else:
            source = "构造参数或 WECHAT_AUTO_API_BASE_URL"
        self.base_url = self._normalize_base_url(configured_url, source)
        self.timeout = timeout
        self._device_crypto_key = device_crypto_key

    @staticmethod
    def device_id() -> str:
        """Return a stable, privacy-preserving identifier derived from the machine MAC."""
        mac = "%012X" % (uuid.getnode() & 0xFFFFFFFFFFFF)
        return hashlib.sha256(("wechatauto-device-v1:" + mac).encode("ascii")).hexdigest()[:32]

    def _read_device_config(self):
        """读取第一个命中的设备配置文件，并返回配置和来源路径。"""
        for config_path in self._device_config_paths():
            try:
                data = json.loads(config_path.read_text(encoding="utf-8-sig"))
            except FileNotFoundError:
                continue
            except (OSError, ValueError) as exc:
                raise WechatAuthError("设备接口配置文件格式无效：%s" % config_path) from exc
            if not isinstance(data, dict):
                raise WechatAuthError("设备接口配置文件必须是 JSON 对象：%s" % config_path)
            return data, config_path
        return {}, None

    @staticmethod
    def _normalize_base_url(value: Any, source: str) -> str:
        """校验并规范化后台 URL，避免把错误地址拼到请求路径上。"""
        text = value.strip().rstrip("/") if isinstance(value, str) else ""
        try:
            parsed = urllib.parse.urlsplit(text)
            valid = (parsed.scheme in ("http", "https") and parsed.hostname
                     and not parsed.username and not parsed.password
                     and not parsed.query and not parsed.fragment
                     and not any(char.isspace() for char in text))
            # 访问 port 属性也会校验端口是否为合法数字及有效范围。
            parsed.port
        except ValueError:
            valid = False
        if not valid:
            raise WechatAuthError(
                "后台请求地址配置无效，应为不带查询参数的 HTTP/HTTPS URL（来源：%s）" % source)
        return text

    @staticmethod
    def _device_config_paths():
        """按发布目录、打包资源、源码目录、旧配置目录查找设备配置。"""
        paths = []
        if getattr(sys, "frozen", False):
            paths.append(Path(sys.executable).resolve().parent / "device-api.json")
            bundle_dir = getattr(sys, "_MEIPASS", None)
            if bundle_dir:
                paths.append(Path(bundle_dir) / "device-api.json")
        else:
            paths.append(Path(__file__).resolve().parent.parent / "device-api.json")
        legacy_dir = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData/Local"))
        paths.append(legacy_dir / "WeChatFriendHelper" / "device-api.json")
        return list(dict.fromkeys(paths))

    def _device_key(self) -> bytes:
        """读取部署密钥，支持随 EXE 打包的项目配置；不使用默认密钥。"""
        configured = self._device_crypto_key
        if configured is None:
            configured = os.environ.get("WECHAT_AUTO_DEVICE_CRYPTO_KEY")
        source = "设备请求密钥"
        if configured is None:
            data, config_path = self._read_device_config()
            if config_path is not None:
                if not isinstance(data.get("cryptoKey"), str):
                    raise WechatAuthError("设备接口配置文件须包含文本 cryptoKey：%s" % config_path)
                configured = data["cryptoKey"]
                source = str(config_path)
        try:
            key = base64.b64decode(str(configured or "").strip(), validate=True)
        except (ValueError, TypeError) as exc:
            raise WechatAuthError("设备请求密钥配置无效，应为32字节密钥的Base64：%s" % source) from exc
        if len(key) != 32:
            raise WechatAuthError("请在项目或EXE目录的 device-api.json 中配置 cryptoKey，"
                                  "并与后台一致；也可配置 WECHAT_AUTO_DEVICE_CRYPTO_KEY（%s）" % source)
        return key

    def _device_request(self, action: str, data: Dict[str, Any]) -> Dict[str, Any]:
        path = "/wechat/helper/device/" + action
        plaintext = json.dumps({"timestamp": int(time.time() * 1000),
                                "nonce": uuid.uuid4().hex, "data": data},
                               ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        nonce = os.urandom(12)
        aad = ("wechat-helper-device:v1:POST:" + path).encode("utf-8")
        packed = nonce + AESGCM(self._device_key()).encrypt(nonce, plaintext, aad)
        return self._data(self._request("POST", path, body={
            "payload": base64.b64encode(packed).decode("ascii")}))

    def device_status(self, device_id: str) -> Dict[str, Any]:
        return self._device_request("status", {"deviceId": device_id})

    def validate_device(self, device_id: str) -> Dict[str, Any]:
        status = self.device_status(device_id)
        if status.get("activated") is not True:
            raise WechatAuthError("设备未激活、已过期或已禁用，请先激活设备")
        return status

    def activate_device(self, device_id: str, code: str) -> Dict[str, Any]:
        return self._device_request("activate", {"deviceId": device_id, "code": code})

    def create_qr(self) -> QrLogin:
        result = self._request("GET", "/wxMpAuthUrl")
        data = self._data(result)
        url = str(data.get("url") or "").strip()
        ticket = str(data.get("state") or "").strip()
        if url and not ticket:
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            ticket = (query.get("state") or [""])[0]
        if not ticket or not url:
            raise WechatAuthError("/wxMpAuthUrl 未返回授权 url 或 state")
        return QrLogin(ticket=ticket, image=url)

    def poll(self, ticket: str) -> Dict[str, Any]:
        query = urllib.parse.urlencode({"state": ticket})
        result = self._request("GET", "/wxMpLoginStatus?" + query)
        return self._data(result)

    def user_info(self, token: str) -> Dict[str, Any]:
        result = self._request("GET", "/getInfo", token=token)
        data = self._data(result)
        return data.get("user") or data

    def helper_user_info(self, token: str) -> Dict[str, Any]:
        if token.startswith("device:"):
            return self.validate_device(token.split(":", 1)[1])
        result = self._request("GET", "/wechat/helper/userInfo", token=token)
        return self._data(result)

    def client_config(self, token: Optional[str] = None) -> Dict[str, Any]:
        result = self._request("GET", "/wechat/helper/clientConfig", token=token)
        return self._data(result)

    def group_completed_targets(self, token: str, wxid: str, target_wxids) -> set:
        """按执行账号查询已成功申请或已确认是好友的群成员 wxid。"""
        if not token.startswith("device:"):
            return set()
        values = list(dict.fromkeys(str(value).strip() for value in target_wxids
                                    if str(value).strip()))
        completed = set()
        # 分批请求，避免大群超过加密接口的请求体大小限制。
        for offset in range(0, len(values), 200):
            batch = values[offset:offset + 200]
            body = {"deviceId": token.split(":", 1)[1], "wxid": wxid,
                    "targetWxids": batch}
            result = self._device_request("group-history", body)
            received = result.get("targetWxids")
            if not isinstance(received, list) or any(not isinstance(value, str) for value in received):
                raise WechatAuthError("群成员历史记录返回格式无效，已停止以避免重复申请")
            completed.update(value for value in received if value in batch)
        return completed

    def report_phone_result(self, token: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        if token.startswith("device:"):
            body = dict(payload)
            body["deviceId"] = token.split(":", 1)[1]
            body["wxNick"] = body.pop("wx_nick", body.get("wxNick", ""))
            return self._device_request("operation", body)
        try:
            result = self._request("POST", "/wechat/helper/record", token=token,
                                   body=payload)
        except WechatAuthError as exc:
            if "服务暂不可用" not in str(exc):
                raise
            result = self._request("POST", "/wechat/helper/record", token=token,
                                   body=payload)
        return self._data(result)

    def report_greeting(self, device_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        body = dict(payload)
        body["deviceId"] = device_id
        body["wxNick"] = body.pop("wx_nick", body.get("wxNick", ""))
        return self._device_request("record", body)

    def logout(self, token: str) -> None:
        self._request("POST", "/logout", token=token)

    def qr_image_bytes(self, source: str) -> bytes:
        """把服务号 OAuth 授权 URL 生成为桌面端显示的二维码。"""
        if source.startswith("https://open.weixin.qq.com/connect/oauth2/authorize"):
            qr = qrcode.QRCode(box_size=8, border=3)
            qr.add_data(source)
            qr.make(fit=True)
            image = qr.make_image(fill_color="black", back_color="white").convert("RGB")
            buffer = BytesIO()
            image.save(buffer, format="PNG")
            return buffer.getvalue()
        if source.startswith("data:image/"):
            try:
                header, payload = source.split(",", 1)
                if ";base64" not in header:
                    raise ValueError("QR image data URI must use base64")
                return base64.b64decode(payload, validate=True)
            except (ValueError, base64.binascii.Error) as exc:
                raise WechatAuthError("二维码图片数据无效") from exc
        url = urllib.parse.urljoin(self.base_url + "/", source)
        if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
            raise WechatAuthError("二维码图片地址必须使用 HTTP 或 HTTPS")
        request = urllib.request.Request(url, headers={"Accept": "image/*"})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout, context=self._ssl_context()) as response:
                content_type = response.headers.get("Content-Type", "")
                payload = response.read(3 * 1024 * 1024 + 1)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise WechatAuthError("二维码图片加载失败：%s" % exc) from exc
        if len(payload) > 3 * 1024 * 1024:
            raise WechatAuthError("二维码图片超过 3 MB")
        if content_type and not content_type.lower().startswith("image/"):
            raise WechatAuthError("二维码地址未返回图片")
        return payload

    def avatar_bytes(self, source: str) -> bytes:
        return self.qr_image_bytes(source)

    @staticmethod
    def _ssl_context() -> ssl.SSLContext:
        """Use OS trust roots plus the packaged, current Mozilla CA bundle."""
        context = ssl.create_default_context()
        context.load_verify_locations(cafile=certifi.where())
        return context

    def qr_code_bytes(self, content: str) -> bytes:
        """Encode arbitrary text as a local PNG QR code."""
        value = str(content or "").strip()
        if not value:
            raise WechatAuthError("二维码内容为空")
        qr = qrcode.QRCode(box_size=8, border=3)
        qr.add_data(value)
        qr.make(fit=True)
        image = qr.make_image(fill_color="black", back_color="white").convert("RGB")
        buffer = BytesIO()
        image.save(buffer, format="PNG")
        return buffer.getvalue()

    def _request(self, method: str, path: str,
                 token: Optional[str] = None,
                 body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        headers = {"Accept": "application/json"}
        payload = None
        if body is not None or method == "POST":
            headers["Content-Type"] = "application/json"
            payload = json.dumps(body or {}).encode("utf-8")
        if token:
            headers["Authorization"] = "Bearer " + token
        request = urllib.request.Request(
            self.base_url + path, data=payload, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout, context=self._ssl_context()) as response:
                payload = response.read(1024 * 1024 + 1)
        except urllib.error.HTTPError as exc:
            detail = exc.read(4096).decode("utf-8", errors="replace")
            try:
                error_payload = json.loads(detail)
            except (TypeError, json.JSONDecodeError):
                error_payload = {}
            message = str(error_payload.get("msg") or detail or
                          "HTTP %s" % exc.code)
            if exc.code == 409 or "额度不足" in message:
                raise WechatQuotaError(message) from exc
            raise WechatAuthError("登录接口 HTTP %s：%s" % (exc.code, detail)) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise WechatAuthError(
                "登录服务暂不可用，请确认登录接口已启动：%s" % exc) from exc
        if len(payload) > 1024 * 1024:
            raise WechatAuthError("登录接口返回内容过大")
        try:
            result = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WechatAuthError("登录接口没有返回有效 JSON") from exc
        if not isinstance(result, dict):
            raise WechatAuthError("登录接口返回格式无效")
        code = result.get("code", 200)
        if str(code) not in ("200", "0", "None"):
            message = str(result.get("msg") or "登录接口请求失败")
            if str(code) == "409" or "额度不足" in message:
                raise WechatQuotaError(message)
            raise WechatAuthError(message)
        return result

    @staticmethod
    def _data(result: Dict[str, Any]) -> Dict[str, Any]:
        data = result.get("data", result)
        if not isinstance(data, dict):
            raise WechatAuthError("登录接口 data 字段格式无效")
        return data

    def resolve_user(self, token: str, payload: Dict[str, Any]) -> AuthUser:
        if payload.get("fullServiceAuthorized") is not True:
            raise WechatAuthError(
                "后台尚未确认“使用完整服务”授权，请部署新版后台接口后重新扫码。")
        user_data = payload.get("user")
        if not isinstance(user_data, dict):
            raise WechatAuthError(
                "微信已扫码，尚未完成个人信息授权。请点击微信页面右下角的“使用完整服务”。")
        nickname = str(user_data.get("nickName") or user_data.get("nickname")
                       or user_data.get("userName") or "").strip()
        avatar = str(user_data.get("avatar") or user_data.get("avatarUrl")
                      or user_data.get("headImgUrl") or "").strip()
        if not token:
            raise WechatAuthError("扫码结果缺少登录凭证")
        if not nickname or not avatar:
            raise WechatAuthError(
                "微信已扫码，尚未完成个人信息授权。请点击微信页面右下角的“使用完整服务”。")
        return AuthUser(token=token, nickname=nickname, avatar=avatar)


__all__ = ["AuthUser", "QrLogin", "WechatAuthClient", "WechatAuthError",
           "WechatQuotaError"]

