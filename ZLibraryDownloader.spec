# -*- mode: python ; coding: utf-8 -*-
# PyInstaller 打包配置：Z-Library 图书管理与下载工具（Windows 11 x64）
# 用法：pyinstaller --noconfirm --clean ZLibraryDownloader.spec
# 依赖：pip install -r requirements-zlib.txt pyinstaller

a = Analysis(
    ['ZLibraryDownloader_GUI.py'],
    pathex=[],
    binaries=[],
    datas=[('app_icon.ico', '.'), ('app_icon.png', '.'), ('docs/使用说明.txt', '.'), ('docs/更新记录.txt', '.'), ('docs/version.json', '.')],
    hiddenimports=['PIL._tkinter_finder', 'socks'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['numpy', 'setuptools'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='ZLibraryDownloader',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,          # 与微信读书版一致：关闭 UPX，减少杀毒软件误报
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['app_icon.ico'],
)
