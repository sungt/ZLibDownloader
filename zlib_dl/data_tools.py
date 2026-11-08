"""书目交换、无会话备份、恢复预览与默认脱敏诊断。"""
import csv
import ctypes
import json
import os
import re
import sqlite3
import tempfile
import time
import zipfile
from urllib.parse import urlparse, urlunparse
from . import config
from .db import SCHEMA_VERSION
from .domains import parse_allowed_domain
from .errors import ZlibError
from .models import Book, Settings
from .secrets import redact


def parse_book_links(text):
    books, rejected, seen = [], [], set()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) > 200:
        raise ValueError('单次最多导入 200 个书目链接')
    for index, line in enumerate(lines, 1):
        try:
            parsed = urlparse(line)
            parse_allowed_domain(urlunparse((parsed.scheme, parsed.netloc, '', '', '', '')))
            match = re.fullmatch(r'/book/(\d+)/([0-9a-fA-F]{1,128})(?:/[^/?#]*)?/?', parsed.path)
            if not match or parsed.query or parsed.fragment or parsed.username or parsed.password:
                raise ValueError('需要完整 /book/ID/Hash 书目链接')
            key = match.groups()
            if key not in seen:
                seen.add(key)
                books.append(Book(id=key[0], hash=key[1], title='书目 ' + key[0], href=line))
        except (ValueError, TypeError, ZlibError) as exc:
            rejected.append({'line': index, 'reason': str(exc)})
    return books, rejected


def export_rows(path, rows):
    rows = list(rows)
    if path.lower().endswith('.json'):
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(rows, f, ensure_ascii=False, indent=2)
        return
    keys = list(dict.fromkeys(key for row in rows for key in row))
    def cell(value):
        text = str(value if value is not None else '')
        return "'" + text if text.lstrip().startswith(('=', '+', '-', '@', '\t', '\r')) else text
    with open(path, 'w', encoding='utf-8-sig', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=keys)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: cell(v) for k, v in row.items()})


def public_book(book):
    return {key: getattr(book, key) for key in ('id', 'hash', 'title', 'author', 'publisher', 'isbn', 'year', 'language', 'extension', 'filesize', 'href')}


def safe_proxy(proxy):
    if not proxy:
        return ''
    parsed = urlparse(proxy)
    host = parsed.hostname or ''
    if ':' in host:
        host = '[' + host + ']'
    return urlunparse((parsed.scheme, host + (':' + str(parsed.port) if parsed.port else ''), '', '', '', ''))


def create_backup(context, path):
    settings = context.settings.to_dict()
    settings['proxy'] = safe_proxy(settings.get('proxy', ''))
    # AI API Key 与代理凭据一样不进备份：只保留非敏感的服务地址/模型/开关。
    from .vision_profiles import public_profiles
    settings['vision_api_key'] = ''
    settings['vision_profiles'] = public_profiles(settings.get('vision_profiles') or [])
    with tempfile.TemporaryDirectory() as temp:
        database = os.path.join(temp, 'zlibrary.db')
        context.db.backup_to(database)
        # 成品/任务记录可迁移，带令牌的 CDN URL 必须重新解析。
        connection = sqlite3.connect(database)
        try:
            rows = connection.execute('SELECT task_id,payload FROM tasks').fetchall()
            for task_id, raw in rows:
                payload = json.loads(raw)
                payload['download_url'] = ''
                payload['error'] = redact(payload.get('error', ''))
                connection.execute('UPDATE tasks SET payload=? WHERE task_id=?',
                    (json.dumps(payload, ensure_ascii=False), task_id))
            connection.commit()
            connection.execute('VACUUM')
        finally:
            connection.close()
        with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('manifest.json', json.dumps({'application': 'ZLibraryDownloader', 'backup_version': 1,
                'app_version': config.APP_VERSION, 'schema_version': SCHEMA_VERSION, 'created_at': time.strftime('%Y-%m-%d %H:%M:%S'),
                'credentials_included': False}, ensure_ascii=False))
            archive.writestr('settings.json', json.dumps(settings, ensure_ascii=False))
            archive.write(database, 'zlibrary.db')
    return path


def inspect_backup(path):
    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
        if names != {'manifest.json', 'settings.json', 'zlibrary.db'} or len(archive.infolist()) != 3:
            raise ValueError('备份必须仅包含清单、设置和数据库，禁止路径穿越或夹带会话文件')
        if any(item.file_size > 256 * 1024 * 1024 for item in archive.infolist()):
            raise ValueError('备份文件过大')
        manifest = json.loads(archive.read('manifest.json'))
        if manifest.get('application') != 'ZLibraryDownloader' or manifest.get('backup_version') != 1:
            raise ValueError('不支持的备份格式')
        if manifest.get('credentials_included') or manifest.get('schema_version', 999) > SCHEMA_VERSION:
            raise ValueError('备份包含凭据或数据库版本较新，请使用对应新版程序')
        settings = Settings.from_dict(json.loads(archive.read('settings.json')))
        database = archive.read('zlibrary.db')
    with tempfile.TemporaryDirectory() as temp:
        target = os.path.join(temp, 'inspect.db')
        with open(target, 'wb') as f:
            f.write(database)
        connection = sqlite3.connect(target)
        try:
            if connection.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise ValueError('备份数据库校验失败')
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {'meta', 'tasks', 'downloads', 'history'}.issubset(tables):
                raise ValueError('备份数据库缺少必要的表')
            version = connection.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            if not version or not 0 < int(version[0]) <= SCHEMA_VERSION:
                raise ValueError('备份数据库版本不受支持')
            counts = {name: connection.execute('SELECT COUNT(*) FROM ' + name).fetchone()[0]
                      for name in ('tasks', 'downloads', 'history')}
        finally:
            connection.close()
    return {'manifest': manifest, 'settings': settings, 'database': database, 'counts': counts}


def diagnostic_summary(context):
    tasks = context.downloads.queue.all()
    settings = context.settings
    return {'app_version': config.APP_VERSION, 'build_date': getattr(config, 'BUILD_DATE', '2026-10-07'),
        'platform': 'Windows x64', 'network': context.network.snapshot(),
        'settings': {'download_mode': settings.download_mode, 'max_concurrent': settings.max_concurrent,
                     'network_timeout': settings.network_timeout, 'max_retries': settings.max_retries,
                     'proxy_configured': bool(settings.proxy), 'resume_enabled': settings.resume_enabled,
                     'vision_model': settings.vision_model,
                     'vision_profile_count': len(getattr(settings, 'vision_profiles', ()) or ()),
                     'vision_configured': bool(settings.vision_api_key)},
        'tasks': [{'task_id': t.id, 'status': t.status, 'error_kind': t.error_kind, 'retries': t.retries,
                   'downloaded': t.downloaded, 'total': t.total} for t in tasks[-100:]],
        'accounts': {'count': context.accounts.count(), 'statuses': [a.status.value for a in context.accounts.accounts()]},
        'excluded': ['Cookie', '密码', 'AI API Key', '代理认证', '邮箱', '书名', '本地路径', '完整日志', '登录会话', '数据库']}


def diagnostic_text(context, text):
    """额外选择日志时删去已知书名，并集中遮蔽邮箱和个人路径。"""
    result = redact(text)
    for title in sorted({t.title for t in context.downloads.queue.all() if t.title}, key=len, reverse=True):
        result = result.replace(title, '[书名]')
    result = re.sub(r'[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}', '[邮箱]', result)
    result = re.sub(r'(?i)(?:[A-Z]:[\\/]|\\\\)[^\n\r"<>]+', '[本地路径]', result)
    return result


def recycle_files(paths):
    if not paths:
        return
    from ctypes import wintypes
    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [('hwnd', wintypes.HWND), ('wFunc', wintypes.UINT), ('pFrom', wintypes.LPCWSTR),
                    ('pTo', wintypes.LPCWSTR), ('fFlags', ctypes.c_ushort), ('fAnyOperationsAborted', wintypes.BOOL),
                    ('hNameMappings', ctypes.c_void_p), ('lpszProgressTitle', wintypes.LPCWSTR)]
    absolute = [os.path.abspath(path) for path in paths]
    if any(not os.path.isfile(path) or '\0' in path for path in absolute):
        raise ValueError('仅可回收已确认存在的文件')
    operation = SHFILEOPSTRUCTW(None, 3, '\0'.join(absolute) + '\0\0', None, 0x40 | 0x10 | 0x400,
                               False, None, 'ZLibrary 文件回收')
    shell = ctypes.WinDLL('shell32')
    shell.SHFileOperationW.argtypes = (ctypes.POINTER(SHFILEOPSTRUCTW),)
    result = shell.SHFileOperationW(ctypes.byref(operation))
    if result or operation.fAnyOperationsAborted:
        raise OSError('文件回收未全部完成（系统代码 %s），请刷新后检查' % result)
