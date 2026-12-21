"""检查设备请求配置，并提供给两种 PyInstaller 构建使用。"""
from pathlib import Path
import base64
import json
import urllib.parse


def device_config_data(project_dir):
    """仅在存在有效部署密钥时允许发布，避免生成无法激活的安装包。"""
    path = Path(project_dir).resolve() / "device-api.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict) or not isinstance(data.get("cryptoKey"), str):
            raise ValueError("缺少文本 cryptoKey")
        key = base64.b64decode(data["cryptoKey"].strip(), validate=True)
        if len(key) != 32:
            raise ValueError("密钥长度无效")
        if "apiBaseUrl" in data:
            value = data["apiBaseUrl"]
            text = value.strip().rstrip("/") if isinstance(value, str) else ""
            try:
                parsed = urllib.parse.urlsplit(text)
                valid_url = (parsed.scheme in ("http", "https") and parsed.hostname
                             and not parsed.username and not parsed.password
                             and not parsed.query and not parsed.fragment
                             and not any(char.isspace() for char in text))
                parsed.port
            except ValueError:
                valid_url = False
            if not valid_url:
                raise ValueError("apiBaseUrl 地址无效")
    except (OSError, ValueError, TypeError) as exc:
        raise RuntimeError("请先检查项目根目录 device-api.json：cryptoKey 必须为与后台一致的"
                           "32字节密钥的Base64；apiBaseUrl（如果填写）必须是有效的 HTTP/HTTPS 地址。"
                           "不允许空密钥打包。") from exc
    return [(str(path), ".")]
