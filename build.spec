# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：pyinstaller --noconfirm --clean build.spec"""
from pathlib import Path

ROOT = Path(SPECPATH)
PARENT = ROOT.parent

a = Analysis(
    [str(ROOT / "__main__.py")],
    pathex=[str(PARENT)],
    binaries=[],
    datas=[(str(ROOT / "web"), "web")],
    hiddenimports=[
        "card_binder.app",
        "card_binder.browser_tools",
        "card_binder.captcha",
        "card_binder.config",
        "card_binder.engine",
        "card_binder.importer",
        "card_binder.storage",
        "card_binder.web_app",
        "paramiko",
        "cryptography.hazmat.backends.openssl",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="自动绑卡助手",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    target_arch=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="card_binder_dist",
)

# 仅把本机 .env 复制到 exe 同级目录（不嵌入 exe、不入库）；分发前请删除 .env
import shutil

_out = Path(DISTPATH) / "card_binder_dist"
for _name in (".env", ".env.example"):
    _src = ROOT / _name
    if _src.is_file():
        shutil.copy2(_src, _out / _name)
