"""C 长期书库回归：离线合成文件与隔离数据库。"""
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest import mock
import zipfile

from zlib_dl.context import AppContext
from zlib_dl.models import Book, DownloadTask, Settings
from zlib_dl.storage import AppPaths
from zlib_dl.services.library_files import (LibraryCancelled, apply_paths, fingerprint,
                                          index_fingerprints, plan_paths, undo_operation)
from zlib_dl.services.library_import import apply_import, normalize_isbn, scan_import
from zlib_dl.services.library_relations import suggest_relations


def make_epub(path, *, title='演示作品', author='演示作者', isbn='9780306406157', publisher='演示出版社', year='2021'):
    path=Path(path)
    path.parent.mkdir(parents=True,exist_ok=True)
    with zipfile.ZipFile(path,'w') as archive:
        archive.writestr('mimetype','application/epub+zip')
        archive.writestr('META-INF/container.xml','<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="book.opf"/></rootfiles></container>')
        archive.writestr('book.opf','''<package xmlns="http://www.idpf.org/2007/opf"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
            <dc:title>%s</dc:title><dc:creator>%s</dc:creator><dc:identifier>urn:isbn:%s</dc:identifier>
            <dc:publisher>%s</dc:publisher><dc:date>%s</dc:date><dc:language>zh</dc:language></metadata>
            <manifest><item id="chapter" href="chapter.xhtml" media-type="application/xhtml+xml"/></manifest>
            <spine><itemref idref="chapter"/></spine></package>''' % (title,author,isbn,publisher,year))
        archive.writestr('chapter.xhtml','<html xmlns="http://www.w3.org/1999/xhtml"><body>离线演示正文</body></html>')
    return path


class CatalogCoreTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root=Path(self.temp.name)
        self.ctx=AppContext(paths=AppPaths(root=str(self.root/'profile')).ensure(),
            settings=Settings(auto_detect_domain=False,refresh_quota_on_start=False,douban_ratings=False,
                              auto_resume=False,download_dir=str(self.root/'downloads')),enable_logging=False)
        self.db=self.ctx.db
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.ctx.close)

    def record(self, path, number='1', **fields):
        self.db.record_download(book_id=number,book_hash='hash',extension=Path(path).suffix[1:],
            title=fields.pop('title','演示作品'),author=fields.pop('author','演示作者'),file_path=str(path),
            filesize=Path(path).stat().st_size if Path(path).is_file() else 0,**fields)
        return self.db.find_download(number,'hash',Path(path).suffix[1:])

    def import_file(self,path):
        plan=scan_import(self.ctx,[str(path)])
        result=apply_import(self.ctx,[item for item in plan.candidates if item.status=='new'])
        return self.db.catalog_records(result['imported'])[0]

    def test_epub_import_reads_metadata_without_changing_file_or_download_counts(self):
        path=make_epub(self.root/'source'/'原文件.epub')
        before=path.read_bytes()
        plan=scan_import(self.ctx,[str(path)])
        item=plan.candidates[0]
        self.assertEqual((item.title,item.author,item.isbn,item.publisher,item.year),
                         ('演示作品','演示作者','9780306406157','演示出版社','2021'))
        result=apply_import(self.ctx,[item])
        record=self.db.catalog_records(result['imported'])[0]
        self.assertTrue(record['book_id'].startswith('local:'))
        self.assertEqual(record['origin'],'local')
        self.assertEqual(record['downloaded_at'],'')
        self.assertTrue(record['added_at'])
        self.assertEqual(self.db.history_count(),0)
        self.assertEqual(self.ctx.library_stats()['total'],0)
        self.assertEqual(path.read_bytes(),before)
        self.assertTrue(self.db.catalog_membership(record['id']))
        self.assertEqual(json.loads(record['metadata_sources'])['title'],'EPUB 内嵌元数据')

    def test_pdf_uses_filename_source_and_rejects_false_format(self):
        pdf=self.root/'文件名书目.pdf'; pdf.write_bytes(b'%PDF-1.7\n offline fixture')
        false=self.root/'bad.pdf';false.write_text('not a pdf',encoding='utf-8')
        plan=scan_import(self.ctx,[str(pdf),str(false)])
        self.assertEqual(plan.candidates[0].title,'文件名书目')
        self.assertEqual(plan.candidates[0].metadata_sources,{'title':'文件名'})
        self.assertEqual(plan.candidates[1].status,'invalid')

    def test_duplicate_paths_content_and_legacy_files_are_identified(self):
        original=make_epub(self.root/'original.epub')
        record=self.record(original)
        duplicate=self.root/'copy.epub';duplicate.write_bytes(original.read_bytes())
        plan=scan_import(self.ctx,[str(original),str(duplicate),str(duplicate)])
        self.assertEqual([item.status for item in plan.candidates],['existing_path','duplicate_content'])
        self.assertEqual(plan.candidates[1].duplicate_of,record['id'])
        with self.assertRaises(ValueError):apply_import(self.ctx,[plan.candidates[1]])
        result=apply_import(self.ctx,[plan.candidates[1]],allow_copies=True)
        self.assertEqual(len(result['imported']),1)

    def test_scan_skips_parts_and_recursion_can_be_disabled(self):
        folder=self.root/'files';folder.mkdir()
        (folder/'partial.epub.part').write_bytes(b'incomplete')
        make_epub(folder/'a.epub');make_epub(folder/'nested'/'b.epub')
        self.assertEqual(len(scan_import(self.ctx,[str(folder)],recursive=False).candidates),1)
        self.assertEqual(len(scan_import(self.ctx,[str(folder)]).candidates),2)

    def test_cancel_and_file_changes_do_not_register_partial_import(self):
        path=make_epub(self.root/'sample.epub')
        event=threading.Event();event.set()
        with self.assertRaises(LibraryCancelled):scan_import(self.ctx,[str(path)],cancel=event)
        plan=scan_import(self.ctx,[str(path)])
        path.write_bytes(path.read_bytes()+b'changed')
        with self.assertRaises(ValueError):apply_import(self.ctx,plan.candidates)
        self.assertEqual(self.db.library()[1],0)
        from zlib_dl.services.library_import import discover
        event.clear()
        def folders():
            yield str(self.root),[],[]
            event.set()
            yield str(self.root/'empty'),[],[]
        with mock.patch('zlib_dl.services.library_import.os.walk',return_value=folders()):
            with self.assertRaises(LibraryCancelled):list(discover([str(self.root)],cancel=event))

    def test_import_transaction_rolls_back_all_files(self):
        a=make_epub(self.root/'a.epub',title='first');b=make_epub(self.root/'b.epub',title='blocked')
        plan=scan_import(self.ctx,[str(a),str(b)])
        self.db._conn.execute("CREATE TRIGGER stop_import BEFORE INSERT ON downloads WHEN NEW.title='blocked' BEGIN SELECT RAISE(ABORT,'fixture'); END")
        with self.assertRaises(sqlite3.IntegrityError):apply_import(self.ctx,plan.candidates)
        self.assertEqual(self.db.library()[1],0)
        self.assertEqual(self.db.catalog_structure(),[])

    def test_paths_verified_update_history_tasks_and_durable_undo(self):
        old=self.root/'old';new=self.root/'new';old.mkdir();new.mkdir()
        source=make_epub(old/'a.epub');row=self.record(source)
        index_fingerprints(self.ctx,[row])
        self.ctx.downloads.queue.add(DownloadTask(id='done',book_id='1',book_hash='hash',extension='epub',
            status='completed',file_path=str(source)))
        target=new/'a.epub';source.rename(target)
        plan=plan_paths(self.db.catalog_records(),str(old),str(new))
        self.assertEqual(plan.candidates[0].status,'verified')
        result=apply_paths(self.ctx,plan.candidates)
        self.assertEqual(self.db.history()[0].file_path,str(target))
        self.assertEqual(self.ctx.downloads.queue.get('done').file_path,str(target))
        self.assertEqual(self.db.load_tasks()[0]['file_path'],str(target))
        restored=undo_operation(self.ctx,result['operation_id'])
        self.assertEqual(restored['restored'],1)
        self.assertEqual(self.db.catalog_records()[0]['file_path'],str(source))
        self.assertEqual(self.ctx.downloads.queue.get('done').file_path,str(source))
        self.assertTrue(target.is_file())

    def test_weak_path_matches_require_confirmation_and_stale_plan_rejected(self):
        old=self.root/'old';new=self.root/'new';old.mkdir();new.mkdir()
        source=make_epub(old/'a.epub');self.record(source)
        target=new/'a.epub';source.rename(target)
        plan=plan_paths(self.db.catalog_records(),str(old),str(new))
        self.assertEqual(plan.candidates[0].status,'review')
        with self.assertRaises(ValueError):apply_paths(self.ctx,plan.candidates)
        target.write_bytes(target.read_bytes()+b'x')
        with self.assertRaises(ValueError):apply_paths(self.ctx,plan.candidates,allow_review=True)
        self.assertEqual(self.db.catalog_records()[0]['file_path'],str(source))

    def test_wrong_content_and_active_tasks_are_blocked(self):
        old=self.root/'old';new=self.root/'new';old.mkdir();new.mkdir()
        source=make_epub(old/'a.epub');row=self.record(source)
        index_fingerprints(self.ctx,[row]);data=source.read_bytes();source.unlink()
        target=new/'a.epub';target.write_bytes(b'X'+data[1:])
        plan=plan_paths(self.db.catalog_records(),str(old),str(new))
        self.assertIn('指纹不一致',plan.candidates[0].reason)
        source.write_bytes(target.read_bytes())
        original_hash=self.db.catalog_records()[0]['content_sha256']
        indexed=index_fingerprints(self.ctx,self.db.catalog_records())
        self.assertEqual(indexed['indexed'],0)
        self.assertIn('保留原指纹',indexed['failures'][0]['reason'])
        self.assertEqual(self.db.catalog_records()[0]['content_sha256'],original_hash)
        task=DownloadTask(id='active',book_id='1',book_hash='hash',status='planned')
        plan=plan_paths(self.db.catalog_records(),str(old),str(new),tasks=[task])
        self.assertIn('活动下载',plan.candidates[0].reason)

    def test_path_undo_retains_later_manual_relink(self):
        old=self.root/'old';new=self.root/'new';old.mkdir();new.mkdir()
        source=make_epub(old/'a.epub');self.record(source)
        target=new/'a.epub';source.rename(target)
        plan=plan_paths(self.db.catalog_records(),str(old),str(new))
        result=apply_paths(self.ctx,plan.candidates,allow_review=True)
        another=self.root/'manual.epub';another.write_bytes(target.read_bytes())
        self.db.relink_download(plan.candidates[0].id,str(another))
        self.assertEqual(undo_operation(self.ctx,result['operation_id'])['skipped'],1)
        self.assertEqual(self.db.catalog_records()[0]['file_path'],str(another))

    def test_tag_exact_filter_rename_merge_remove_and_undo(self):
        a=self.import_file(make_epub(self.root/'a.epub'))
        b=self.import_file(make_epub(self.root/'b.epub',title='second'))
        self.db.update_library(a['id'],tags='科幻, 经典',read_state='已读')
        self.db.update_library(b['id'],tags='科幻史')
        self.assertEqual(self.db.library(tag='科幻')[1],1)
        self.assertEqual(self.db.library(tag="' OR 1=1 --")[1],0)
        result=self.db.catalog_rename_tag('科幻','经典')
        self.assertEqual(self.db.catalog_records([a['id']])[0]['tags'],'经典')
        self.assertEqual(self.db.catalog_records([a['id']])[0]['read_state'],'已读')
        self.assertEqual(undo_operation(self.ctx,result['operation_id'])['restored'],1)
        self.assertEqual(self.db.catalog_tags(),[('科幻',1),('科幻史',1),('经典',1)])
        self.db.catalog_rename_tag('经典','')
        self.assertEqual(self.db.library(tag='经典')[1],0)

    def test_smart_collections_are_dynamic_and_validated(self):
        a=self.import_file(make_epub(self.root/'a.epub'))
        self.db.update_library(a['id'],tags='待读',read_state='未读')
        self.db.catalog_save_collection('本地待读',{'tag':'待读','origin':'local','read_state':'未读'})
        criteria=self.db.catalog_collections()[0]['criteria']
        self.assertEqual(self.db.library(**criteria)[1],1)
        b=self.import_file(make_epub(self.root/'b.epub',title='新书'))
        self.db.update_library(b['id'],tags='待读')
        self.assertEqual(self.db.library(**criteria)[1],2)
        self.db.update_library(a['id'],read_state='已读')
        self.assertEqual(self.db.library(**criteria)[1],1)
        with self.assertRaises(ValueError):self.db.catalog_save_collection('bad',{'sort':'id; DROP TABLE downloads'})

    def test_three_levels_manual_link_split_and_undo_never_delete_files(self):
        paths=[make_epub(self.root/'a.epub'),make_epub(self.root/'b.epub',title='演示作品（修订版）',year='2022')]
        rows=[self.import_file(path) for path in paths]
        structure=self.db.catalog_structure()
        self.assertEqual(len({row['work_id'] for row in structure}),2)
        target=self.db.catalog_membership(rows[0]['id'])
        linked=self.db.catalog_link([rows[1]['id']],mode='edition',target_id=target['edition_id'])
        self.assertEqual(len({row['edition_id'] for row in self.db.catalog_structure()}),1)
        self.assertEqual(undo_operation(self.ctx,linked['operation_id'])['restored'],1)
        self.assertEqual(len({row['edition_id'] for row in self.db.catalog_structure()}),2)
        self.db.catalog_link([rows[1]['id']],mode='work',target_id=target['work_id'])
        self.assertEqual(len({row['work_id'] for row in self.db.catalog_structure()}),1)
        self.db.catalog_link([rows[1]['id']],mode='split')
        self.assertEqual(len({row['work_id'] for row in self.db.catalog_structure()}),2)
        self.assertTrue(all(path.is_file() for path in paths))
        self.assertEqual(self.db.library()[1],2)

    def test_suggestions_explain_isbn_and_publication_conflicts(self):
        rows=[self.import_file(make_epub(self.root/'a.epub')),
              self.import_file(make_epub(self.root/'b.epub',year='2022'))]
        structure=self.db.catalog_structure()
        suggestions=suggest_relations([structure[0]],structure)
        self.assertEqual(len(suggestions),1)
        self.assertEqual(suggestions[0]['kind'],'work')
        self.assertIn('ISBN 相同',suggestions[0]['basis'])
        self.assertIn('出版信息冲突',suggestions[0]['basis'])
        self.assertIn('等待用户确认',suggestions[0]['basis'])
        self.assertEqual(normalize_isbn('0-306-40615-2'),'9780306406157')
        self.assertEqual(normalize_isbn('9780306406158'),'')

    def test_edition_edit_updates_only_local_catalog_metadata(self):
        row=self.import_file(make_epub(self.root/'a.epub'))
        original=Path(row['file_path']).read_bytes()
        membership=self.db.catalog_membership(row['id'])
        self.db.catalog_edit_edition(membership['edition_id'],title='修订后书名',author='修订作者',year='2024',isbn='9780306406157',label='第二版')
        updated=self.db.catalog_records([row['id']])[0]
        self.assertEqual((updated['title'],updated['author'],updated['year']),('修订后书名','修订作者','2024'))
        self.assertEqual(Path(row['file_path']).read_bytes(),original)
        self.assertEqual(self.db.history_count(),0)
        self.assertEqual(self.db.library(query='修订后书名')[1],1)
        self.db.catalog_edit_work(membership['work_id'],title='规范作品名')
        self.assertEqual(self.db.library(query='规范作品名')[1],1)

    def test_moving_files_to_work_preserves_their_shared_edition(self):
        a=self.import_file(make_epub(self.root/'a.epub'))
        b=self.import_file(make_epub(self.root/'b.epub',title='B'))
        c=self.import_file(make_epub(self.root/'c.epub',title='C'))
        first=self.db.catalog_membership(a['id'])
        self.db.catalog_link([b['id']],mode='edition',target_id=first['edition_id'])
        target=self.db.catalog_membership(c['id'])
        self.db.catalog_link([a['id'],b['id']],mode='work',target_id=target['work_id'])
        left,right=self.db.catalog_membership(a['id']),self.db.catalog_membership(b['id'])
        self.assertEqual(left['edition_id'],right['edition_id'])
        self.assertEqual(left['work_id'],target['work_id'])

    def test_new_download_after_preview_blocks_path_commit(self):
        old=self.root/'old';new=self.root/'new';old.mkdir();new.mkdir()
        source=make_epub(old/'a.epub');self.record(source)
        source.rename(new/'a.epub')
        plan=plan_paths(self.db.catalog_records(),str(old),str(new))
        actual=fingerprint
        def changed(path,cancel=None):
            result=actual(path,cancel)
            self.ctx.downloads.queue.add(DownloadTask(id='later',book_id='1',book_hash='hash',status='planned'))
            return result
        with mock.patch('zlib_dl.services.library_files.fingerprint',side_effect=changed):
            with self.assertRaises(ValueError):apply_paths(self.ctx,plan.candidates,allow_review=True)
        self.assertEqual(self.db.catalog_records()[0]['file_path'],str(source))

    @unittest.skipIf(sqlite3.sqlite_version_info<(3,35),'旧库夹具需要 DROP COLUMN')
    def test_additive_schema3_upgrade_keeps_existing_annotations(self):
        from zlib_dl.db import DatabaseManager
        row=self.record(make_epub(self.root/'old.epub'))
        self.db.update_library(row['id'],tags='原标签',read_state='已读')
        path=self.db.path
        self.db.close()
        connection=sqlite3.connect(path)
        try:
            for table in ('library_members','library_editions','library_works','library_collections','library_operations'):
                connection.execute('DROP TABLE '+table)
            connection.execute('DROP INDEX idx_library_content')
            for column in ('origin','added_at','content_sha256','file_mtime_ns','metadata_sources'):
                connection.execute('ALTER TABLE downloads DROP COLUMN '+column)
            connection.commit()
        finally:connection.close()
        self.db=self.ctx.db=DatabaseManager(path)
        self.ctx.downloads.db=self.db;self.ctx.downloads.queue.db=self.db
        updated=self.db.catalog_records()[0]
        self.assertEqual((updated['tags'],updated['read_state'],updated['origin']),('原标签','已读','download'))
        self.assertEqual(self.db.get_meta('schema_version'),'3')
        self.assertEqual(self.db.history_count(),1)
        self.db.catalog_ensure_members([updated['id']])
        self.assertEqual(len(self.db.catalog_structure()),1)

    def test_path_registration_rolls_back_if_history_update_fails(self):
        old=self.root/'old';new=self.root/'new';old.mkdir();new.mkdir()
        source=make_epub(old/'a.epub');self.record(source);source.rename(new/'a.epub')
        plan=plan_paths(self.db.catalog_records(),str(old),str(new))
        self.db._conn.execute("CREATE TRIGGER stop_relink BEFORE UPDATE OF file_path ON history BEGIN SELECT RAISE(ABORT,'fixture'); END")
        with self.assertRaises(sqlite3.IntegrityError):apply_paths(self.ctx,plan.candidates,allow_review=True)
        self.assertEqual(self.db.catalog_records()[0]['file_path'],str(source))
        self.assertEqual(self.db.history()[0].file_path,str(source))
        self.assertEqual(self.db.catalog_operations(),[])

    def test_relationships_and_operation_journal_survive_database_reopen(self):
        from zlib_dl.db import DatabaseManager
        a=self.import_file(make_epub(self.root/'a.epub'))
        b=self.import_file(make_epub(self.root/'b.epub',title='第二文件'))
        target=self.db.catalog_membership(a['id'])
        result=self.db.catalog_link([b['id']],mode='edition',target_id=target['edition_id'])
        other=DatabaseManager(self.db.path)
        try:
            self.assertEqual(other.catalog_membership(b['id'])['edition_id'],target['edition_id'])
            self.assertEqual(other.catalog_undo(result['operation_id'])['restored'],1)
        finally:other.close()
        self.assertNotEqual(self.db.catalog_membership(a['id'])['edition_id'],self.db.catalog_membership(b['id'])['edition_id'])

    def test_structure_search_supports_unicode_and_limit(self):
        self.import_file(make_epub(self.root/'a.epub',title='Über the book'))
        self.import_file(make_epub(self.root/'b.epub',title='Other book'))
        self.assertEqual(len(self.db.catalog_structure(query='über')),1)
        self.assertEqual(len(self.db.catalog_structure(limit=1)),1)
        remote=self.record(make_epub(self.root/'remote.epub'))
        self.db.catalog_ensure_members([remote['id']])
        edition=self.db.catalog_membership(remote['id'])['edition_id']
        self.db.catalog_edit_edition(edition,title='人工修订网站版次')
        self.assertEqual(len(self.db.catalog_structure(query='人工修订网站版次')),1)
        self.assertNotEqual(self.db.catalog_records([remote['id']])[0]['title'],'人工修订网站版次')

    def test_local_records_cannot_become_website_downloads(self):
        row=self.import_file(make_epub(self.root/'a.epub'))
        with self.assertRaises(ValueError):self.ctx.downloads.add_book(Book(id=row['book_id'],title=row['title']))
        self.assertEqual(len(self.ctx.downloads.queue.all()),0)


from tests.zlib import test_gui_smoke as gui_fixture


@unittest.skipUnless(gui_fixture.HAVE_TK,'需要 Tk 图形环境')
class CatalogGuiTest(unittest.TestCase):
    setUp=gui_fixture.GuiSmokeTest.setUp
    tearDown=gui_fixture.GuiSmokeTest.tearDown
    _pump=gui_fixture.GuiSmokeTest._pump
    _wait_until=gui_fixture.GuiSmokeTest._wait_until

    def wait_dialog(self,dialog):
        self.assertTrue(self._wait_until(lambda:not dialog.busy,timeout=8))
        self._pump(.05)

    def local_record(self,name='sample.epub',**kwargs):
        path=make_epub(Path(self._tmp.name)/name,**kwargs)
        plan=scan_import(self.ctx,[str(path)])
        imported=apply_import(self.ctx,[i for i in plan.candidates if i.status=='new'])
        return self.ctx.db.catalog_records(imported['imported'])[0]

    def test_import_preview_edit_commit_and_local_detail_stays_offline(self):
        path=make_epub(Path(self._tmp.name)/'local.epub')
        dialog=self.app.library_import_local()
        dialog.scan([str(path)])
        self.wait_dialog(dialog)
        self.assertEqual(len(dialog.rows),1)
        iid=next(iter(dialog.rows))
        dialog.table.tree.focus(iid)
        dialog.edit_current()
        dialog.edit_state['fields']['title'].set('人工修订书名')
        dialog.edit_state['save']()
        dialog.apply()
        self.wait_dialog(dialog)
        rows=self.ctx.db.catalog_records()
        self.assertEqual(rows[0]['title'],'人工修订书名')
        self.assertEqual(self.ctx.db.history_count(),0)
        with mock.patch.object(self.ctx.search,'client_for',side_effect=AssertionError('本地书目不可联网')):
            detail=self.app.show_book_detail_dialog(self.app.library_book(rows[0]))
            self.wait_dialog(detail)
        self.assertIn('本地导入',self.app._local_detail_state['text'].get('1.0','end'))
        self.assertEqual(self.app.book_url(self.app.library_book(rows[0])),'')
        self.assertEqual(self.app.add_books_to_queue([self.app.library_book(rows[0])]),0)
        self.assertEqual(self.ctx.downloads.queue.all(),[])
        detail.close();dialog.close()

    def test_batch_paths_preview_weak_confirmation_apply_and_undo_ui(self):
        root=Path(self._tmp.name);old=root/'old';new=root/'new';old.mkdir();new.mkdir()
        path=make_epub(old/'book.epub')
        self.ctx.db.record_download(book_id='55',book_hash='hash',extension='epub',title='待迁移',author='',
            file_path=str(path),filesize=path.stat().st_size)
        path.rename(new/'book.epub')
        dialog=self.app.library_batch_paths()
        dialog.old.set(str(old));dialog.new.set(str(new))
        dialog.preview();self.wait_dialog(dialog)
        self.assertEqual(next(iter(dialog.rows.values())).status,'review')
        self.assertFalse(dialog.table.selected())
        dialog.allow_review.set(True);dialog.select_eligible();dialog.apply();self.wait_dialog(dialog)
        self.assertEqual(self.ctx.db.catalog_records()[0]['file_path'],str(new/'book.epub'))
        history=self.app.library_maintenance()
        self.wait_dialog(history)
        state=self.app._library_maintenance_state
        iid=next(iter(state['rows']))
        state['table'].tree.selection_set(iid);state['table'].tree.focus(iid)
        state['undo']();self.wait_dialog(history)
        self.assertEqual(self.ctx.db.catalog_records()[0]['file_path'],str(path))
        self.assertTrue((new/'book.epub').is_file())
        history.close();dialog.close()

    def test_tags_and_dynamic_collection_are_applied_to_library(self):
        first=self.local_record()
        self.local_record('other.epub',title='其他书目')
        self.ctx.db.update_library(first['id'],tags='科幻, 经典')
        dialog=self.app.library_categories();self.wait_dialog(dialog)
        iid=next(i for i in dialog.tag_table.tree.get_children() if dialog.tag_table.tree.set(i,'tag')=='科幻')
        dialog.tag_table.tree.selection_set(iid);dialog.tag_table.tree.focus(iid)
        dialog.apply_tag()
        self.assertTrue(self._wait_until(lambda:len(self.app._library_records)==1))
        self.assertEqual(self.app.library_tag.get(),'科幻')
        self.assertIn('精确标签 科幻',self.app.library_filter_summary.value.get())
        self.ctx.db.catalog_save_collection('本地科幻',self.app.library_filter_values())
        self.app.reset_library_filters()
        self.app.apply_library_collection(self.ctx.db.catalog_collections()[0]['criteria'])
        self.assertTrue(self._wait_until(lambda:len(self.app._library_records)==1))

    def test_relation_tree_target_link_and_split_use_only_metadata(self):
        first=self.local_record()
        second=self.local_record('second.epub',title='另一版',year='2022')
        dialog=self.app.library_relations();self.wait_dialog(dialog)
        self.assertEqual(len(dialog.rows),2)
        dialog.tree.selection_set('file-'+str(first['id']));dialog.set_target()
        dialog.tree.selection_set('file-'+str(second['id']))
        with mock.patch('tkinter.messagebox.askyesno',return_value=True):dialog.link('edition')
        self.wait_dialog(dialog)
        self.assertEqual(self.ctx.db.catalog_membership(first['id'])['edition_id'],
                         self.ctx.db.catalog_membership(second['id'])['edition_id'])
        dialog.tree.selection_set('file-'+str(second['id']))
        with mock.patch('tkinter.messagebox.askyesno',return_value=True):dialog.link('split')
        self.wait_dialog(dialog)
        self.assertNotEqual(self.ctx.db.catalog_membership(first['id'])['work_id'],
                            self.ctx.db.catalog_membership(second['id'])['work_id'])
        self.assertTrue(Path(first['file_path']).is_file())
        self.assertTrue(Path(second['file_path']).is_file())
        dialog.close()

    def test_catalog_dialogs_have_visible_footer_at_small_size(self):
        self.root.geometry('1024x640');self.root.deiconify();self._pump(.1)
        for create in (self.app.library_import_local,self.app.library_batch_paths,self.app.library_categories,
                       self.app.library_relations,self.app.library_maintenance):
            dialog=create();self.wait_dialog(dialog)
            dialog.window.geometry('800x480');self._pump(.08)
            for widget in dialog.buttons.winfo_children():
                if widget.winfo_class()=='TButton':
                    self.assertTrue(widget.winfo_ismapped(),str(widget.cget('text')))
                    self.assertLessEqual(widget.winfo_rooty()+widget.winfo_height(),
                                         dialog.window.winfo_rooty()+dialog.window.winfo_height()+1)
            dialog.close()


    def test_changed_path_inputs_require_a_new_preview(self):
        dialog=self.app.library_batch_paths()
        dialog.input_state=('old','new',True,False)
        dialog.old.set('changed');dialog.new.set('new')
        with mock.patch('zlib_dl.gui.library_paths.apply_paths') as apply:
            dialog.apply()
        apply.assert_not_called()
        self.assertIn('重新预览',dialog.status.get())
        dialog.close()

    def test_exit_cancels_catalog_worker_before_destroying_tk(self):
        from zlib_dl.gui.catalog_dialog import CatalogDialog
        started=threading.Event();finished=threading.Event()
        dialog=CatalogDialog(self.app,'取消测试')
        def work(cancel):
            started.set()
            cancel.wait(3)
            finished.set()
        callback=mock.Mock()
        dialog.start(work,callback)
        self.assertTrue(started.wait(1))
        self.app._force_exit=True
        self.app._on_close()
        self.assertTrue(finished.is_set())
        self.assertFalse(dialog.thread.is_alive())
        callback.assert_not_called()


if __name__=='__main__':
    unittest.main()
