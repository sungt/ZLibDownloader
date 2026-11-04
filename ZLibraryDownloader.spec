# -*- mode: python ; coding: utf-8 -*-
# PyInstaller 打包配置：Z-Library 图书管理与下载工具（Windows 11 x64）
# 用法：pyinstaller --noconfirm --clean --workpath zlib-build --distpath zlib-dist ZLibraryDownloader.spec
# 依赖：pip install -r requirements-zlib-build.txt
#
# v1.2.0 起改为目录模式（onedir）：产物为 zlib-dist\ZLibraryDownloader\ 文件夹，
# 内含 ZLibraryDownloader.exe 与 _internal\ 运行环境。
# 与单文件模式相比，启动时不必每次解压约 23MB 运行环境，启动更快，也更少被杀毒软件误报。
# 分享时请压缩整个 ZLibraryDownloader 文件夹，不能只拷 EXE。

a = Analysis(
    ['ZLibraryDownloader_GUI.py'],
    pathex=[],
    binaries=[],
    datas=[('zlib_icon.ico', '.'), ('zlib_icon.png', '.'), ('zlib_donate.png', '.'), ('docs/使用说明.txt', '.'), ('docs/更新记录.txt', '.'), ('docs/version.json', '.')],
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
    [],
    exclude_binaries=True,
    name='ZLibraryDownloader',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,          # 与微信读书版一致：关闭 UPX，减少杀毒软件误报
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['zlib_icon.ico'],    # ZLibrary 专用图标；app_icon.* 与微信读书版共用，不再改动
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='ZLibraryDownloader',
)
