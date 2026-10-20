"""本地电子书导入预览：只读扫描、有限 EPUB 元数据、内容查重与事务登记。"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
import os
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile

from .. import config
from ..library_catalog import path_key
from ..models import normalize_year
from .library_files import LibraryCancelled, check_cancel, fingerprint


def normalize_isbn(value):
    text = re.sub(r'[^0-9Xx]', '', str(value).removeprefix('urn:isbn:').removeprefix('ISBN:'))
    if len(text) == 13 and text.isdigit() and sum(int(c)*(1 if i%2 == 0 else 3) for i,c in enumerate(text))%10 == 0:
        return text
    if len(text) == 10 and text[:9].isdigit() and (text[-1].isdigit() or text[-1] in 'Xx'):
        if sum((10-i)*(10 if c in 'Xx' else int(c)) for i,c in enumerate(text))%11 == 0:
            digits = '978'+text[:9]
            return digits+str((-sum(int(c)*(1 if i%2 == 0 else 3) for i,c in enumerate(digits)))%10)
    return ''


def metadata_xml(data):
    if b'<!DOCTYPE' in data.upper() or b'<!ENTITY' in data.upper():
        raise ValueError('元数据包含不支持的 XML 声明')
    return ET.fromstring(data)


def epub_metadata(path):
    def entry(archive, name, limit):
        info = archive.getinfo(name)
        if info.file_size > limit:
            raise ValueError('EPUB 元数据过大')
        with archive.open(info) as stream:
            data = stream.read(limit+1)
        if len(data) > limit:
            raise ValueError('EPUB 元数据过大')
        return data
    with zipfile.ZipFile(path) as archive:
        container = metadata_xml(entry(archive, 'META-INF/container.xml', 1024*1024))
        root = next((node for node in container.iter() if node.tag.rsplit('}',1)[-1] == 'rootfile'), None)
        if root is None:
            raise ValueError('EPUB 没有声明内容包')
        name = root.get('full-path', '')
        if not name or name.startswith(('/', '\\')) or '..' in name.replace('\\','/').split('/'):
            raise ValueError('EPUB 内容包路径无效')
        package = metadata_xml(entry(archive, name, 2*1024*1024))
        fields = {'title':'title', 'creator':'author', 'publisher':'publisher', 'language':'language', 'date':'year'}
        output = {}
        for node in package.iter():
            if not node.tag.startswith('{http://purl.org/dc/elements/1.1/}'):
                continue
            key = node.tag.rsplit('}',1)[-1]
            value = ' '.join(''.join(node.itertext()).split()).strip()[:4000]
            if key in fields and value:
                if key == 'creator' and output.get('author'):
                    output['author'] += '; '+value
                else:
                    output.setdefault(fields[key], value)
            if key == 'identifier' and normalize_isbn(value):
                output.setdefault('isbn', normalize_isbn(value))
        output['year'] = normalize_year(output.get('year',''))
        return output


@dataclass
class ImportCandidate:
    path: str
    title: str = ''
    author: str = ''
    publisher: str = ''
    year: str = ''
    isbn: str = ''
    language: str = ''
    extension: str = ''
    filesize: int = 0
    sha256: str = ''
    mtime_ns: int = 0
    metadata_sources: dict = field(default_factory=dict)
    status: str = 'new'
    reason: str = ''
    duplicate_of: int = 0


@dataclass
class ImportPlan:
    candidates: list[ImportCandidate] = field(default_factory=list)
    issues: list[dict] = field(default_factory=list)
    checked_existing: bool = False


def discover(paths, *, recursive=True, cancel=None, issues=None):
    allowed = {'.'+extension.lower() for extension in config.SUPPORTED_EXTENSIONS}
    seen = set()
    def consider(file):
        check_cancel(cancel)
        path = os.path.abspath(file)
        if os.path.islink(path) or Path(path).suffix.lower() not in allowed:
            return None
        key = path_key(path)
        if key in seen:
            return None
        seen.add(key)
        return path
    for source in paths:
        check_cancel(cancel)
        if os.path.islink(source):
            continue
        if os.path.isdir(source):
            def failed(error):
                if issues is not None:
                    issues.append({'path':error.filename or str(source), 'reason':str(error)})
            for folder, subdirs, filenames in os.walk(source, followlinks=False, onerror=failed):
                check_cancel(cancel)
                subdirs[:] = sorted(d for d in subdirs if not os.path.islink(os.path.join(folder,d))) if recursive else []
                for filename in sorted(filenames):
                    candidate = consider(os.path.join(folder,filename))
                    if candidate:
                        yield candidate
        elif os.path.isfile(source):
            candidate = consider(source)
            if candidate:
                yield candidate
        elif issues is not None:
            issues.append({'path':str(source), 'reason':'文件或目录不存在'})


def inspect_file(path, cancel=None):
    file = Path(path)
    item = ImportCandidate(str(file.resolve()), title=file.stem, extension=file.suffix.lower().lstrip('.'))
    try:
        info = fingerprint(item.path, cancel)
        if not info['filesize']:
            raise ValueError('空文件')
        item.sha256, item.filesize, item.mtime_ns = info['sha256'], info['filesize'], info['mtime_ns']
        item.metadata_sources = {'title':'文件名'}
        if item.extension == 'epub':
            metadata = epub_metadata(item.path)
            for key, value in metadata.items():
                if value:
                    setattr(item, key, value)
                    item.metadata_sources[key] = 'EPUB 内嵌元数据'
            item.reason = '已读取 EPUB 元数据；未修改原文件'
        else:
            with open(item.path,'rb') as stream:
                head = stream.read(1024)
            signatures = {'pdf':lambda b:b'%PDF-' in b, 'rtf':lambda b:b.lstrip().startswith(b'{\\rtf'),
                          'djvu':lambda b:b.startswith(b'AT&TFORM'), 'lit':lambda b:b.startswith(b'ITOLITLS'),
                          'mobi':lambda b:len(b)>=68 and b[60:68] == b'BOOKMOBI',
                          'azw':lambda b:len(b)>=68 and b[60:68] == b'BOOKMOBI',
                          'azw3':lambda b:len(b)>=68 and b[60:68] == b'BOOKMOBI'}
            if item.extension in signatures and not signatures[item.extension](head):
                raise ValueError('文件内容与扩展名不符')
            item.reason = '书名来自文件名；其他字段可在预览中修订'
    except LibraryCancelled:
        raise
    except (OSError, ValueError, KeyError, zipfile.BadZipFile, ET.ParseError) as error:
        item.status, item.reason = 'invalid', str(error)
    return item


def scan_import(context, paths, *, recursive=True, inspect_existing=True, cancel=None, progress=None):
    plan = ImportPlan(checked_existing=inspect_existing)
    known_paths, known_hashes = {}, {}
    for row in context.db.catalog_records():
        check_cancel(cancel)
        if row['file_path']:
            known_paths[path_key(row['file_path'])] = row['id']
        sha = row.get('content_sha256')
        if not sha and inspect_existing and os.path.isfile(row['file_path']):
            try:
                sha = fingerprint(row['file_path'], cancel)['sha256']
            except LibraryCancelled:
                raise
            except (OSError, ValueError):
                pass
        if sha:
            known_hashes.setdefault(sha, row['id'])
    seen_hashes = {}
    for index, path in enumerate(discover(paths, recursive=recursive, cancel=cancel, issues=plan.issues)):
        if progress:
            progress(index+1, path)
        if path_key(path) in known_paths:
            plan.candidates.append(ImportCandidate(path, title=Path(path).stem, status='existing_path',
                extension=Path(path).suffix[1:].lower(), reason='此文件路径已在书库中', duplicate_of=known_paths[path_key(path)]))
            continue
        item = inspect_file(path, cancel)
        if item.status == 'new':
            if item.sha256 in known_hashes or item.sha256 in seen_hashes:
                item.status = 'duplicate_content'
                item.duplicate_of = known_hashes.get(item.sha256, 0)
                item.reason = '内容指纹与已有记录或本次候选相同'
            seen_hashes.setdefault(item.sha256, path)
        plan.candidates.append(item)
    check_cancel(cancel)
    return plan


def apply_import(context, candidates, *, allow_copies=False, cancel=None):
    rows = []
    for item in candidates:
        check_cancel(cancel)
        if item.status != 'new' and not (allow_copies and item.status == 'duplicate_content'):
            raise ValueError('所选候选包含不能导入的文件')
        if not item.title.strip():
            raise ValueError('书名不能为空')
        current = fingerprint(item.path, cancel)
        if current != {'sha256':item.sha256, 'filesize':item.filesize, 'mtime_ns':item.mtime_ns}:
            raise ValueError('文件已变化，请重新扫描：'+item.path)
        row = asdict(item)
        row['year'] = normalize_year(item.year)
        rows.append(row)
    if not rows:
        raise ValueError('请勾选要导入的文件')
    check_cancel(cancel)
    result = context.db.catalog_import(rows, allow_copies=allow_copies)
    context.invalidate_library_stats()
    return result
