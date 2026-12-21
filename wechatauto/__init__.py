"""wechatauto —— Windows版本微信客户端（非网页版）自动化。

基于 UIAutomation 技术驱动当前微信4.x客户端，可实现简单的发送、
接收微信消息，编写简单的微信机器人。
"""

from __future__ import annotations

from importlib import import_module
from typing import Dict, Tuple

__version__ = "1.2.10"

# 包入口只保留轻量的名称索引。桌面端导入 ``wechatauto.db`` 或
# ``wechatauto.uia_driver`` 时，不再顺带加载朋友圈、媒体、OCR 和消息模型；
# 旧的 ``from wechatauto import WeChatDB`` 等公开调用方式仍保持不变。
_LAZY_ATTRS: Dict[str, Tuple[str, str]] = {
    "WeChat": (".wx", "WeChat"),
    "Chat": (".wx", "Chat"),
    "Listener": (".wx", "Listener"),
    "WxParam": (".param", "WxParam"),
    "WxResponse": (".param", "WxResponse"),
    "PROJECT_NAME": (".param", "PROJECT_NAME"),
    "wxlog": (".logger", "wxlog"),
    "Moment": (".moment", "Moment"),
    "MomentDB": (".moment", "MomentDB"),
    "MomentObserver": (".moment_observer", "MomentObserver"),
    "WeChatDB": (".db", "WeChatDB"),
    "GroupMemberWatcher": (".db", "GroupMemberWatcher"),
    "auto_detect_db_dir": (".db", "auto_detect_db_dir"),
    "list_accounts": (".db", "list_accounts"),
    "MediaDownloader": (".media", "MediaDownloader"),
    "RecallGuard": (".recall", "RecallGuard"),
    "WeChatGUI": (".guia", "WeChatGUI"),
    "quick_send": (".guia", "quick_send"),
    "quick_send_file": (".guia", "quick_send_file"),
    "quick_send_image": (".guia", "quick_send_image"),
    "quick_reply": (".guia", "quick_reply"),
    "WinInput": (".guia", "WinInput"),
    "ScreenOCR": (".guia", "ScreenOCR"),
    "NetWorkError": (".exceptions", "NetWorkError"),
    "WechatautoError": (".exceptions", "WechatautoError"),
    "WechatautoNoteLoadTimeoutError": (".exceptions", "WechatautoNoteLoadTimeoutError"),
    "WechatautoUINotFoundError": (".exceptions", "WechatautoUINotFoundError"),
    "WechatautoNotLoggedInError": (".exceptions", "WechatautoNotLoggedInError"),
    "LockManager": (".utils.lock", "LockManager"),
    "uilock": (".utils.lock", "uilock"),
    "Message": (".msgs", "Message"),
    "BaseMessage": (".msgs", "BaseMessage"),
    "HumanMessage": (".msgs", "HumanMessage"),
    "TextMessage": (".msgs", "TextMessage"),
    "ImageMessage": (".msgs", "ImageMessage"),
    "VideoMessage": (".msgs", "VideoMessage"),
    "VoiceMessage": (".msgs", "VoiceMessage"),
    "FileMessage": (".msgs", "FileMessage"),
    "QuoteMessage": (".msgs", "QuoteMessage"),
    "LinkMessage": (".msgs", "LinkMessage"),
    "LocationMessage": (".msgs", "LocationMessage"),
    "PersonalCardMessage": (".msgs", "PersonalCardMessage"),
    "OtherMessage": (".msgs", "OtherMessage"),
    "SystemMessage": (".msgs", "SystemMessage"),
    "FriendMessage": (".msgs", "FriendMessage"),
    "SelfMessage": (".msgs", "SelfMessage"),
    "parse_msg": (".msgs", "parse_msg"),
}

_LAZY_MODULES = {
    "accessibility", "db", "forward", "guia", "labels", "media", "moment",
    "rhythm", "uia", "uia_driver", "wx",
}


def __getattr__(name: str):
    """首次访问公开对象时再导入其实现模块。"""
    if name in _LAZY_MODULES:
        value = import_module(".%s" % name, __name__)
    else:
        target = _LAZY_ATTRS.get(name)
        if target is None:
            raise AttributeError("module %r has no attribute %r" % (__name__, name))
        module_name, attr_name = target
        value = getattr(import_module(module_name, __name__), attr_name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(__all__) | _LAZY_MODULES)

__all__ = [
    "WeChat",
    "Chat",
    "Listener",
    "WeChatDB",
    "GroupMemberWatcher",
    "auto_detect_db_dir",
    "list_accounts",
    "MediaDownloader",
    "RecallGuard",
    "WeChatGUI",
    "quick_send",
    "quick_send_file",
    "quick_send_image",
    "quick_reply",
    "WinInput",
    "ScreenOCR",
    "WxParam",
    "WxResponse",
    "wxlog",
    "Moment",
    "MomentDB",
    "MomentObserver",
    "rhythm",
    "LockManager",
    "uilock",
    "WechatautoError",
    "NetWorkError",
    "WechatautoUINotFoundError",
    "WechatautoNoteLoadTimeoutError",
    "WechatautoNotLoggedInError",
    "Message",
    "BaseMessage",
    "HumanMessage",
    "TextMessage",
    "ImageMessage",
    "VideoMessage",
    "VoiceMessage",
    "FileMessage",
    "QuoteMessage",
    "LinkMessage",
    "LocationMessage",
    "PersonalCardMessage",
    "OtherMessage",
    "SystemMessage",
    "FriendMessage",
    "SelfMessage",
    "parse_msg",
    "PROJECT_NAME",
    "__version__",
]
