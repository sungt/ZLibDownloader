"""作品/版次候选匹配：只提出依据，所有关联由用户明确确认。"""
from __future__ import annotations

from collections import defaultdict
import re
import unicodedata

from .library_import import normalize_isbn


def normalized(value):
    return re.sub(r'\W+', '', unicodedata.normalize('NFKC', str(value or '')).casefold())


def work_title(value):
    value = unicodedata.normalize('NFKC', str(value or ''))
    value = re.sub(r'[（(\[【]?(?:第[一二三四五六七八九十百\d]+版|修订版|增订版|纪念版|精装版|平装版)[）)\]】]?', '', value)
    return normalized(value)


def edition_conflicts(first, second):
    conflicts = []
    for key, label in (('publisher','出版社'), ('year','年份')):
        left = str(first.get('edition_'+key) or first.get(key) or '').strip()
        right = str(second.get('edition_'+key) or second.get(key) or '').strip()
        if left and right and normalized(left) != normalized(right):
            conflicts.append(label)
    left, right = str(first.get('edition_label') or '').strip(), str(second.get('edition_label') or '').strip()
    if left and right and normalized(left) != normalized(right):
        conflicts.append('版次说明')
    return conflicts


def suggest_relations(selected, records, *, limit=100):
    isbn_index, title_index, hash_index = defaultdict(list), defaultdict(list), defaultdict(list)
    for row in records:
        isbn = normalize_isbn(row.get('edition_isbn') or row.get('isbn') or '')
        title = work_title(row.get('edition_title') or row.get('title'))
        if isbn:
            isbn_index[isbn].append(row)
        if title:
            title_index[title].append(row)
        if row.get('content_sha256'):
            hash_index[row['content_sha256']].append(row)
    matches, seen = [], set()
    selected_ids = {item['id'] for item in selected}
    for item in selected:
        isbn = normalize_isbn(item.get('edition_isbn') or item.get('isbn') or '')
        title = work_title(item.get('edition_title') or item['title'])
        candidates = isbn_index.get(isbn, []) + title_index.get(title, []) + hash_index.get(item.get('content_sha256'), [])
        for other in candidates:
            pair = (item['id'], other['id'])
            if other['id'] in selected_ids or pair in seen:
                continue
            seen.add(pair)
            if item.get('edition_id') and item.get('edition_id') == other.get('edition_id'):
                continue
            basis, kind, priority = [], 'work', 4
            same_hash = bool(item.get('content_sha256') and item['content_sha256'] == other.get('content_sha256'))
            same_isbn = bool(isbn and isbn == normalize_isbn(other.get('edition_isbn') or other.get('isbn') or ''))
            left_author = normalized(item.get('work_author') or item.get('author'))
            right_author = normalized(other.get('work_author') or other.get('author'))
            if same_hash:
                basis.append('内容 SHA-256 相同')
                kind, priority = 'edition', 0
            if same_isbn:
                basis.append('校验有效的 ISBN 相同')
                kind, priority = 'edition', min(priority,1)
            if title and title == work_title(other.get('edition_title') or other['title']):
                basis.append('规范化作品名相同')
                if left_author and right_author and left_author == right_author:
                    basis.append('作者相同')
                    priority = min(priority,2)
                elif not left_author or not right_author:
                    basis.append('作者缺失，需核对')
                else:
                    basis.append('作者不同，需核对')
            conflicts = edition_conflicts(item, other)
            if conflicts:
                basis.append('出版信息冲突：'+'、'.join(conflicts))
                if not same_hash:
                    kind = 'work'
            if basis:
                matches.append({'record_id':item['id'], 'target_id':other['id'], 'edition_id':other.get('edition_id',''),
                    'work_id':other.get('work_id',''), 'title':other.get('edition_title') or other['title'],
                    'author':other['author'], 'target':dict(other), 'kind':kind, 'basis':'；'.join(basis)+'；等待用户确认', 'priority':priority})
    return sorted(matches, key=lambda match:(match['priority'],match['target_id']))[:max(1,int(limit))]
