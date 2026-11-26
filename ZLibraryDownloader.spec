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
    # 图片找书用 Pillow 读取/压缩/预览，ImageGrab + ImageTk 在 Windows 无独立 wheel 入口，
    # 显式列出避免 PyInstaller 漏掉动态导入的子模块。
    hiddenimports=['PIL._tkinter_finder', 'PIL.Image', 'PIL.ImageDraw', 'PIL.ImageOps',
                   'PIL.ImageGrab', 'PIL.ImageTk', 'socks',
                   'fitz', 'pymupdf', 'pypdf'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # 本机装了大量数据科学 / 深度学习包，但本工具从不 import 它们。PyInstaller 的
    # hookedimports 会扫描整个 site-packages 里的所有 hook（torch / sklearn / cv2 等），
    # 让一次打包从一分钟拖到十分钟以上；显式排除后只分析真正用到的模块。
    excludes=['numpy', 'scipy', 'pandas', 'matplotlib', 'sklearn', 'torch', 'torchaudio',
              'torchvision', 'transformers', 'datasets', 'cv2', 'sympy', 'llvmlite',
              'numba', 'PIL.ImageQt', 'pytest', 'setuptools'],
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
