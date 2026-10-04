# -*- mode: python ; coding: utf-8 -*-
# 打包配置（唯一来源）：build_exe.bat 直接使用本文件。入口 WeReadDownloader_GUI.py 会自动带入 weread_dl 包。


a = Analysis(
    ['WeReadDownloader_GUI.py'],
    pathex=[],
    binaries=[],
    datas=[('app_icon.ico', '.'), ('app_icon.png', '.'), ('note_icon.png', '.')],
    hiddenimports=[],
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
    a.binaries,
    a.datas,
    [],
    name='WeReadDownloader',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,          # v4.18：关闭 UPX 压缩，减少杀毒软件误报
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
