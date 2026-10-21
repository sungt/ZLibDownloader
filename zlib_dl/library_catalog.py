"""长期书库的附加存储：本地来源、分类、可撤销路径与作品/版次关系。

沿用 downloads 的文件记录 ID；历史仍只记录真实下载。所有批量写入使用同一事务。
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid


def split_tags(value):
    return list(dict.fromkeys(part.strip() for part in re.split(r'[,，;；\n、]+', str(value or '')) if part.strip()))


def path_key(path):
    return os.path.normcase(os.path.realpath(os.path.abspath(path))) if path else ''


def stamp():
    return time.strftime('%Y-%m-%d %H:%M:%S')


COLLECTION_FILTERS = {'query', 'extension', 'favorite', 'read_state', 'year_state', 'isbn',
                      'year_from', 'year_to', 'min_size', 'max_size', 'tag', 'origin', 'group_field', 'group_value', 'quality'}


class LibraryCatalogStore:
    def _migrate_library_catalog(self):
        columns = {row[1] for row in self._conn.execute('PRAGMA table_info(downloads)')}
        for name, definition in (
                ('origin', "TEXT DEFAULT 'download'"), ('added_at', "TEXT DEFAULT ''"),
                ('content_sha256', "TEXT DEFAULT ''"), ('file_mtime_ns', 'INTEGER DEFAULT 0'),
                ('metadata_sources', "TEXT DEFAULT '{}'")):
            if name not in columns:
                self._conn.execute('ALTER TABLE downloads ADD COLUMN %s %s' % (name, definition))
        self._conn.executescript('''
            CREATE INDEX IF NOT EXISTS idx_library_content ON downloads(content_sha256) WHERE content_sha256<>'';
            CREATE TABLE IF NOT EXISTS library_collections (
                name TEXT PRIMARY KEY, criteria TEXT NOT NULL, updated_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS library_works (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, author TEXT DEFAULT '', created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS library_editions (
                id TEXT PRIMARY KEY, work_id TEXT NOT NULL REFERENCES library_works(id),
                title TEXT DEFAULT '', author TEXT DEFAULT '', publisher TEXT DEFAULT '', year TEXT DEFAULT '',
                isbn TEXT DEFAULT '', label TEXT DEFAULT '', updated_at TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS idx_library_editions_work ON library_editions(work_id);
            CREATE TABLE IF NOT EXISTS library_members (
                record_id INTEGER PRIMARY KEY REFERENCES downloads(id) ON DELETE CASCADE,
                edition_id TEXT NOT NULL REFERENCES library_editions(id), evidence TEXT DEFAULT '',
                updated_at TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS idx_library_members_edition ON library_members(edition_id);
            CREATE TABLE IF NOT EXISTS library_operations (
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, changes TEXT NOT NULL,
                created_at TEXT NOT NULL, undone_at TEXT DEFAULT '');
        ''')
        self._conn.create_function('library_has_tag', 2, lambda value, tag: int(tag in split_tags(value)), deterministic=True)
        self._conn.create_function('library_contains', 2, lambda value, text: int(str(text).casefold() in str(value or '').casefold()), deterministic=True)

    def catalog_records(self, record_ids=None):
        with self._lock:
            if record_ids is None:
                rows = self._conn.execute('SELECT * FROM downloads ORDER BY id').fetchall()
            else:
                ids = list(dict.fromkeys(int(value) for value in record_ids))
                rows = []
                for start in range(0, len(ids), 400):
                    chunk = ids[start:start+400]
                    rows.extend(self._conn.execute('SELECT * FROM downloads WHERE id IN (%s)' % ','.join('?'*len(chunk)), chunk))
        return [dict(row) for row in rows]

    def _catalog_operation(self, kind, changes):
        if not changes:
            return ''
        operation_id = uuid.uuid4().hex
        self._conn.execute('INSERT INTO library_operations(id,kind,changes,created_at) VALUES(?,?,?,?)',
                           (operation_id, kind, json.dumps(changes, ensure_ascii=False), stamp()))
        return operation_id

    def catalog_operations(self, limit=30):
        with self._lock:
            rows = self._conn.execute('SELECT id,kind,created_at,undone_at FROM library_operations ORDER BY rowid DESC LIMIT ?',
                                      (max(1, min(200, int(limit))),)).fetchall()
        return [dict(row) for row in rows]

    def catalog_relink(self, changes):
        """CAS 更新文件、相关历史及已完成任务；只存路径变更，不记录任务中的临时 URL。"""
        edits = []
        with self._lock, self._conn:
            for change in changes:
                record = self._conn.execute('SELECT * FROM downloads WHERE id=?', (int(change['id']),)).fetchone()
                if record is None or record['file_path'] != change['before']:
                    raise ValueError('书库路径已变化，请重新预览')
                edit = dict(change, history=[], tasks=[], old_sha256=record['content_sha256'] or '')
                self._conn.execute('UPDATE downloads SET file_path=?,content_sha256=?,file_mtime_ns=? WHERE id=?',
                    (change['after'], change['sha256'], change['mtime_ns'], record['id']))
                history = self._conn.execute('SELECT id FROM history WHERE book_id=? AND book_hash=? AND extension=? AND file_path=?',
                    (record['book_id'], record['book_hash'], record['extension'], change['before'])).fetchall()
                for row in history:
                    self._conn.execute('UPDATE history SET file_path=? WHERE id=?', (change['after'], row['id']))
                    edit['history'].append(row['id'])
                tasks = self._conn.execute("SELECT task_id,payload FROM tasks WHERE book_id=? AND book_hash=? AND status='completed'",
                    (record['book_id'], record['book_hash'])).fetchall()
                for task in tasks:
                    payload = json.loads(task['payload'])
                    if payload.get('extension', '').lower() == record['extension'].lower() and payload.get('file_path') == change['before']:
                        payload['file_path'] = change['after']
                        self._conn.execute('UPDATE tasks SET payload=?,updated_at=? WHERE task_id=?',
                                           (json.dumps(payload, ensure_ascii=False), stamp(), task['task_id']))
                        edit['tasks'].append(task['task_id'])
                edits.append(edit)
            operation = self._catalog_operation('paths', edits)
            if edits:
                self._revision += 1
        return {'operation_id': operation, 'changes': edits}

    def catalog_fingerprints(self, fingerprints):
        changed = 0
        with self._lock, self._conn:
            for item in fingerprints:
                cursor = self._conn.execute('UPDATE downloads SET content_sha256=?,file_mtime_ns=? WHERE id=? AND file_path=?',
                    (item['sha256'], item['mtime_ns'], item['id'], item['path']))
                changed += cursor.rowcount
            if changed:
                self._revision += 1
        return changed

    def catalog_import(self, candidates, *, allow_copies=False):
        """已验证的本地文件只进入书库；不写入 history、账户或任务。"""
        imported, skipped = [], []
        with self._lock, self._conn:
            known = self._conn.execute('SELECT id,file_path,content_sha256 FROM downloads').fetchall()
            paths = {path_key(row['file_path']): row['id'] for row in known if row['file_path']}
            hashes = {row['content_sha256']: row['id'] for row in known if row['content_sha256']}
            for item in candidates:
                key, fingerprint = path_key(item['path']), item['sha256']
                if key in paths or (fingerprint in hashes and not allow_copies):
                    skipped.append(item['path'])
                    continue
                sources = dict(item.get('metadata_sources') or {})
                cursor = self._conn.execute('''INSERT INTO downloads
                    (book_id,book_hash,extension,title,author,publisher,year,isbn,language,filesize,file_path,
                     origin,added_at,content_sha256,file_mtime_ns,metadata_sources)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                    ('local:'+uuid.uuid4().hex, '', item['extension'], item['title'], item.get('author', ''),
                     item.get('publisher', ''), item.get('year', ''), item.get('isbn', ''), item.get('language', ''),
                     item['filesize'], item['path'], 'local', stamp(), fingerprint, item['mtime_ns'],
                     json.dumps(sources, ensure_ascii=False)))
                record_id = cursor.lastrowid
                paths[key], hashes[fingerprint] = record_id, record_id
                imported.append(record_id)
                self._catalog_ensure_member(record_id)
            if imported:
                self._revision += 1
        return {'imported': imported, 'skipped': skipped}

    def catalog_tags(self):
        counts = {}
        with self._lock:
            rows = self._conn.execute("SELECT tags FROM downloads WHERE tags<>''").fetchall()
        for row in rows:
            for tag in split_tags(row[0]):
                counts[tag] = counts.get(tag, 0)+1
        return sorted(counts.items(), key=lambda item: (-item[1], item[0].casefold()))

    def catalog_rename_tag(self, old, new=''):
        old, new = str(old).strip(), str(new).strip()
        if not old or (new and split_tags(new) != [new]):
            raise ValueError('请选择一个标签；新名称不能含标签分隔符')
        edits = []
        with self._lock, self._conn:
            rows = self._conn.execute('SELECT id,tags FROM downloads WHERE library_has_tag(tags,?)=1', (old,)).fetchall()
            for row in rows:
                tags = list(dict.fromkeys(new if tag == old else tag for tag in split_tags(row['tags']) if tag != old or new))
                after = ', '.join(tags)
                if after != row['tags']:
                    self._conn.execute('UPDATE downloads SET tags=? WHERE id=?', (after, row['id']))
                    edits.append({'id': row['id'], 'before': row['tags'], 'after': after})
            operation = self._catalog_operation('tags', edits)
            if edits:
                self._revision += 1
        return {'operation_id': operation, 'count': len(edits)}

    @staticmethod
    def validate_collection(criteria):
        if not isinstance(criteria, dict) or set(criteria)-COLLECTION_FILTERS:
            raise ValueError('智能分类包含不支持的条件')
        clean = {}
        for key, value in criteria.items():
            if key in ('min_size', 'max_size'):
                value = max(0, int(value or 0))
            elif key == 'favorite':
                if not isinstance(value, bool):
                    raise ValueError('收藏条件无效')
            else:
                value = str(value or '').strip()
                if len(value) > 1000:
                    raise ValueError('筛选条件过长')
            clean[key] = value
        if clean.get('group_field') not in ('', None, 'author', 'publisher', 'year', 'extension'):
            raise ValueError('精确分组条件无效')
        if clean.get('year_state') not in ('', None, 'none', 'has'):
            raise ValueError('年份状态无效')
        if clean.get('origin') not in ('', None, 'local', 'download'):
            raise ValueError('书目来源无效')
        from .epub_quality import FILTER_CHOICES
        if clean.get('quality') and clean['quality'] not in FILTER_CHOICES[1:]:
            raise ValueError('底本质量条件无效')
        if clean.get('read_state') not in ('', None, '未读', '在读', '已读'):
            raise ValueError('阅读状态无效')
        for key in ('year_from', 'year_to'):
            if clean.get(key) and (not clean[key].isdigit() or not 1 <= int(clean[key]) <= 9999):
                raise ValueError('年份必须在 1 到 9999 之间')
        if clean.get('year_from') and clean.get('year_to') and int(clean['year_from']) > int(clean['year_to']):
            raise ValueError('起始年份不能大于结束年份')
        return clean

    def catalog_save_collection(self, name, criteria):
        name = str(name).strip()
        if not name or len(name) > 120:
            raise ValueError('分类名称须为 1–120 个字符')
        clean = self.validate_collection(criteria)
        with self._lock, self._conn:
            self._conn.execute('INSERT INTO library_collections(name,criteria,updated_at) VALUES(?,?,?) '
                'ON CONFLICT(name) DO UPDATE SET criteria=excluded.criteria,updated_at=excluded.updated_at',
                (name, json.dumps(clean, ensure_ascii=False), stamp()))
            self._revision += 1

    def catalog_collections(self):
        with self._lock:
            rows = self._conn.execute('SELECT * FROM library_collections ORDER BY name').fetchall()
        return [dict(row, criteria=json.loads(row['criteria'])) for row in rows]

    def catalog_delete_collection(self, name):
        with self._lock, self._conn:
            self._conn.execute('DELETE FROM library_collections WHERE name=?', (name,))
            self._revision += 1

    def _catalog_ensure_member(self, record_id):
        found = self._conn.execute('SELECT edition_id FROM library_members WHERE record_id=?', (record_id,)).fetchone()
        if found:
            return found[0]
        row = self._conn.execute('SELECT * FROM downloads WHERE id=?', (record_id,)).fetchone()
        if row is None:
            raise ValueError('书库记录已不存在')
        work, edition = uuid.uuid4().hex, uuid.uuid4().hex
        self._conn.execute('INSERT INTO library_works(id,title,author,created_at) VALUES(?,?,?,?)',
                           (work, row['title'] or '未命名作品', row['author'] or '', stamp()))
        self._conn.execute('INSERT INTO library_editions(id,work_id,title,author,publisher,year,isbn,label,updated_at) VALUES(?,?,?,?,?,?,?,?,?)',
            (edition, work, row['title'], row['author'], row['publisher'], row['year'], row['isbn'], '', stamp()))
        self._conn.execute('INSERT INTO library_members(record_id,edition_id,evidence,updated_at) VALUES(?,?,?,?)',
            (record_id, edition, '独立登记；尚未与其他文件合并', stamp()))
        return edition

    def catalog_ensure_members(self, record_ids):
        with self._lock, self._conn:
            for record_id in dict.fromkeys(int(i) for i in record_ids):
                self._catalog_ensure_member(record_id)

    def catalog_structure(self, query='', limit=500):
        text = str(query).strip()
        where = " WHERE library_contains(COALESCE(d.title,'')||' '||COALESCE(d.author,'')||' '||w.title||' '||COALESCE(e.title,'')||' '||COALESCE(e.label,'')||' '||COALESCE(e.isbn,'')||' '||COALESCE(e.publisher,''),?)=1" if text else ''
        with self._lock:
            rows = self._conn.execute('''SELECT d.*,m.edition_id,m.evidence,e.work_id,e.label AS edition_label,
                e.title AS edition_title,e.isbn AS edition_isbn,e.publisher AS edition_publisher,e.year AS edition_year,
                w.title AS work_title,w.author AS work_author FROM downloads d
                JOIN library_members m ON m.record_id=d.id JOIN library_editions e ON e.id=m.edition_id
                JOIN library_works w ON w.id=e.work_id''' + where + ' ORDER BY w.title,e.year,e.id,d.id LIMIT ?',
                (*([text] if text else []), max(1,int(limit)))).fetchall()
        return [dict(row) for row in rows]

    def catalog_membership(self, record_id):
        with self._lock:
            row = self._conn.execute('SELECT m.edition_id,m.evidence,e.work_id FROM library_members m '
                'JOIN library_editions e ON e.id=m.edition_id WHERE record_id=?', (int(record_id),)).fetchone()
        return dict(row) if row else None

    def catalog_link(self, record_ids, *, mode, target_id='', title=''):
        """用户明确选择后关联；mode 为同版、同作品或拆分。只改关系，不动文件。"""
        ids = list(dict.fromkeys(int(i) for i in record_ids))
        if not ids or mode not in ('edition', 'work', 'split'):
            raise ValueError('请选择文件和有效的关系操作')
        edits = []
        with self._lock, self._conn:
            for record_id in ids:
                self._catalog_ensure_member(record_id)
            if mode == 'edition':
                target = self._conn.execute('SELECT * FROM library_editions WHERE id=?', (target_id,)).fetchone()
                if target is None:
                    raise ValueError('目标版次已不存在')
            elif mode == 'work':
                target = self._conn.execute('SELECT * FROM library_works WHERE id=?', (target_id,)).fetchone()
                if target is None:
                    raise ValueError('目标作品已不存在')
            moved_editions = {}
            for record_id in ids:
                before = self.catalog_membership(record_id)
                row = self._conn.execute('SELECT * FROM downloads WHERE id=?', (record_id,)).fetchone()
                if mode == 'edition':
                    edition = target_id
                else:
                    work = target_id
                    if mode == 'split':
                        work = uuid.uuid4().hex
                        self._conn.execute('INSERT INTO library_works(id,title,author,created_at) VALUES(?,?,?,?)',
                            (work, title.strip() or row['title'] or '未命名作品', row['author'], stamp()))
                    if mode == 'work' and before['edition_id'] in moved_editions:
                        edition = moved_editions[before['edition_id']]
                    else:
                        edition = uuid.uuid4().hex
                        old_edition = self._conn.execute('SELECT * FROM library_editions WHERE id=?', (before['edition_id'],)).fetchone()
                        self._conn.execute('INSERT INTO library_editions(id,work_id,title,author,publisher,year,isbn,label,updated_at) '
                            'VALUES(?,?,?,?,?,?,?,?,?)', (edition, work, old_edition['title'], old_edition['author'],
                             old_edition['publisher'], old_edition['year'], old_edition['isbn'], old_edition['label'], stamp()))
                        moved_editions[before['edition_id']] = edition
                evidence = {'edition':'用户确认：同一版次的文件', 'work':'用户确认：同一作品，独立版次',
                            'split':'用户拆分为独立作品和版次'}[mode]
                self._conn.execute('UPDATE library_members SET edition_id=?,evidence=?,updated_at=? WHERE record_id=?',
                                   (edition, evidence, stamp(), record_id))
                edits.append({'id':record_id, 'before':before, 'after':self.catalog_membership(record_id)})
            operation = self._catalog_operation('relations', edits)
            self._revision += 1
        return {'operation_id':operation, 'count':len(edits)}

    def catalog_edit_edition(self, edition_id, *, title, author='', publisher='', year='', isbn='', label=''):
        from .models import normalize_year
        if not str(title).strip() or (year and not normalize_year(year)):
            raise ValueError('请填写书名和有效年份（可留空）')
        with self._lock, self._conn:
            cursor = self._conn.execute('UPDATE library_editions SET title=?,author=?,publisher=?,year=?,isbn=?,label=?,updated_at=? WHERE id=?',
                (str(title).strip(), str(author).strip(), str(publisher).strip(), normalize_year(year),
                 str(isbn).strip(), str(label).strip(), stamp(), edition_id))
            if not cursor.rowcount:
                raise ValueError('版次已不存在')
            local_files = self._conn.execute("SELECT d.id,d.metadata_sources FROM downloads d JOIN library_members m ON m.record_id=d.id WHERE m.edition_id=? AND d.origin='local'", (edition_id,)).fetchall()
            for file in local_files:
                sources = json.loads(file['metadata_sources'] or '{}')
                sources.update({key:'人工修订版次' for key in ('title','author','publisher','year','isbn')})
                self._conn.execute('UPDATE downloads SET title=?,author=?,publisher=?,year=?,isbn=?,metadata_sources=? WHERE id=?',
                    (str(title).strip(),str(author).strip(),str(publisher).strip(),normalize_year(year),str(isbn).strip(),
                     json.dumps(sources,ensure_ascii=False),file['id']))
            self._revision += 1

    def catalog_edit_work(self, work_id, *, title, author=''):
        if not str(title).strip():
            raise ValueError('作品名不能为空')
        with self._lock, self._conn:
            cursor = self._conn.execute('UPDATE library_works SET title=?,author=? WHERE id=?',
                                       (str(title).strip(),str(author).strip(),work_id))
            if not cursor.rowcount:
                raise ValueError('作品已不存在')
            self._revision += 1

    def catalog_undo(self, operation_id):
        restored, skipped, paths = 0, 0, []
        with self._lock, self._conn:
            operation = self._conn.execute('SELECT * FROM library_operations WHERE id=?', (operation_id,)).fetchone()
            if operation is None or operation['undone_at']:
                raise ValueError('这次操作不存在或已撤销')
            changes = json.loads(operation['changes'])
            for change in changes:
                row = self._conn.execute('SELECT * FROM downloads WHERE id=?', (change['id'],)).fetchone()
                if row is None:
                    skipped += 1
                    continue
                if operation['kind'] == 'paths':
                    if row['file_path'] != change['after']:
                        skipped += 1
                        continue
                    self._conn.execute('UPDATE downloads SET file_path=?,content_sha256=?,file_mtime_ns=0 WHERE id=?',
                        (change['before'], change.get('old_sha256', ''), change['id']))
                    for history_id in change['history']:
                        self._conn.execute('UPDATE history SET file_path=? WHERE id=? AND file_path=?',
                                           (change['before'], history_id, change['after']))
                    for task_id in change['tasks']:
                        task = self._conn.execute('SELECT payload FROM tasks WHERE task_id=?', (task_id,)).fetchone()
                        if task:
                            payload = json.loads(task[0])
                            if payload.get('file_path') == change['after'] and payload.get('status') == 'completed':
                                payload['file_path'] = change['before']
                                self._conn.execute('UPDATE tasks SET payload=?,updated_at=? WHERE task_id=?',
                                    (json.dumps(payload, ensure_ascii=False), stamp(), task_id))
                    paths.append({'id':change['id'], 'before':change['after'], 'after':change['before']})
                elif operation['kind'] == 'tags':
                    if row['tags'] != change['after']:
                        skipped += 1
                        continue
                    self._conn.execute('UPDATE downloads SET tags=? WHERE id=?', (change['before'], change['id']))
                elif operation['kind'] == 'relations':
                    if self.catalog_membership(change['id']) != change['after']:
                        skipped += 1
                        continue
                    before = change['before']
                    self._conn.execute('UPDATE library_members SET edition_id=?,evidence=?,updated_at=? WHERE record_id=?',
                        (before['edition_id'], before['evidence'], stamp(), change['id']))
                else:
                    raise ValueError('不支持撤销这种操作')
                restored += 1
            self._conn.execute('UPDATE library_operations SET undone_at=? WHERE id=?', (stamp(), operation_id))
            if restored:
                self._revision += 1
        return {'restored':restored, 'skipped':skipped, 'paths':paths}
