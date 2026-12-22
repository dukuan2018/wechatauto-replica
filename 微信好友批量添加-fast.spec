# -*- mode: python ; coding: utf-8 -*-
"""Fast-start (onedir) build configuration for the desktop application."""

from pathlib import Path
from runpy import run_path

from PyInstaller.utils.hooks import collect_all, collect_data_files


# 同时支持单文件 EXE 和快速启动目录版，将项目配置放到运行资源根目录。
_build_config = run_path(str(Path(SPECPATH) / "tools" / "device_build_config.py"))
datas = _build_config["device_config_data"](SPECPATH)
binaries = []
hiddenimports = ["win32timezone", "qrcode.image.pil"]
datas += collect_data_files("wechatauto")
datas += collect_data_files("certifi")
tmp_ret = collect_all("uiautomation")
datas += tmp_ret[0]
binaries += tmp_ret[1]
hiddenimports += tmp_ret[2]

# win32ui.pyd requires the Windows MFC runtime on target machines.
mfc_dll = Path(r"C:/Windows/System32/mfc140u.dll")
if mfc_dll.exists():
    binaries.append((str(mfc_dll), "."))


a = Analysis(
    ["wechatauto/phone_friend_gui.py"],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="微信好友批量添加",
    icon=str(Path(SPECPATH) / "wechatauto" / "assets" / "app_icon.ico"),
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="微信好友批量添加",
)
