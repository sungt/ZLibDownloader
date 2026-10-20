"""豆瓣 PoW 恢复：离线 HTTP、CDP、Cookie 隔离及真实 Tk 接入回归。"""
from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest import mock

from tests.zlib.test_douban_ratings import page, item
from zlib_dl.services.douban import DoubanService, DoubanBlocked, DoubanError
from zlib_dl.services.douban_access import DoubanRecovery
from zlib_dl.services.douban_browser import (BrowserPassError, ChromePasser, _CDP, ascii_profile,
                                            browser_args, checked_url, is_douban_image)

POW = '<html><title>验证</title>sec.douban.com 点我继续浏览<input id="tok"><input id="cha"><input id="sol"><button id="sub"></button></html>'
URL = 'https://search.douban.com/book/subject_search'
PROXY = 'http://127.0.0.1:17890'


def cookies(*, expires=-1):
    return [{'name':'bid','value':'offline-bid','domain':'.douban.com','path':'/','expires':-1},
            {'name':'dbsawcv1','value':'offline-pass','domain':'.douban.com','path':'/','expires':expires}]


class FakePasser:
    def __init__(self, result=None, error=None):
        self.result = cookies() if result is None else result
        self.error, self.calls, self.closed = error, [], False

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.error:
            raise self.error
        return self.result

    def close(self):
        self.closed = True


class Response:
    def __init__(self, text='', *, status=200, headers=None, url='', content=None):
        self.text, self.status_code, self.url = text, status, url
        self.headers = headers or {'Content-Type':'text/html'}
        self.content = text.encode('utf-8') if content is None else content
        self.closed = False

    def iter_content(self, size=8192):
        for start in range(0,len(self.content),size):
            yield self.content[start:start+size]

    def close(self):
        self.closed = True


class Session:
    def __init__(self, responses):
        self.responses, self.calls = list(responses), []
        self.headers, self.proxies, self.closed = {}, {}, False

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if not self.responses:
            raise AssertionError('unexpected request')
        response = self.responses.pop(0)
        response.url = response.url or url
        return response

    def close(self):
        self.closed = True


class RecoveryCookiesTest(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.wall = 1000.0
        self.passer = FakePasser()
        self.gate = DoubanRecovery(passer=self.passer,clock=lambda:self.now,wall_clock=lambda:self.wall)

    def recover(self, **kwargs):
        return self.gate.recover(URL,referer=URL,user_agent='offline-UA',**kwargs)

    def test_cookie_ttl_expires_without_launching_browser_on_header_read(self):
        self.recover()
        self.assertIn('dbsawcv1=',self.gate.header(URL))
        self.now = 89
        self.assertTrue(self.gate.header(URL))
        self.now = 91
        self.assertEqual(self.gate.header(URL),'')
        self.assertEqual(len(self.passer.calls),1)
        self.recover()
        self.assertEqual(len(self.passer.calls),2)

    def test_actual_pass_expiry_is_shorter_than_cache_ttl(self):
        self.passer.result=cookies(expires=1005)
        self.recover()
        self.now=6;self.wall=1006
        self.assertEqual(self.gate.header(URL),'')

    def test_proxy_change_does_not_reuse_previous_exit_cookie(self):
        self.recover(proxy='http://localhost:1111')
        self.assertEqual(self.gate.header(URL,'http://localhost:2222'),'')
        self.recover(proxy='http://localhost:2222')
        self.assertEqual(len(self.passer.calls),2)

    def test_cookie_headers_are_only_available_for_douban_resources(self):
        self.recover()
        with self.assertRaises(BrowserPassError):self.gate.header('https://evil.test/')
        with self.assertRaises(BrowserPassError):self.gate.header('https://img.doubanio.com.evil.test/a.jpg')
        self.assertIn('bid=',self.gate.header('https://img1.doubanio.com/a.jpg'))
        self.assertIn('dbsawcv1=',self.gate.header('https://img1.doubanio.com/a.jpg'))

    def test_invalid_cookie_values_and_foreign_domains_are_rejected(self):
        for change in ({'value':'bad; injected=1'},{'domain':'.douban.com.evil.test'}, {'name':'bad\r\nname'}):
            with self.subTest(change=list(change)):
                gate=DoubanRecovery(passer=FakePasser(result=[dict(cookies()[1],**change)]))
                with self.assertRaises(BrowserPassError):gate.recover(URL,referer=URL,user_agent='UA')

    def test_failed_recovery_is_cooled_down(self):
        self.passer.error=BrowserPassError('未安装 Chrome')
        with self.assertRaises(BrowserPassError):self.recover()
        with self.assertRaises(BrowserPassError):self.recover()
        self.assertEqual(len(self.passer.calls),1)

    def test_concurrent_blocks_share_one_browser_recovery(self):
        entered=threading.Event();release=threading.Event();count=[];answers=[]
        def run(url,**kwargs):
            count.append(1);entered.set();release.wait(2);return cookies()
        gate=DoubanRecovery(passer=run)
        def request():answers.append(gate.recover(URL,referer=URL,user_agent='UA'))
        a=threading.Thread(target=request);b=threading.Thread(target=request)
        a.start();self.assertTrue(entered.wait(1));b.start();release.set();a.join(2);b.join(2)
        self.assertEqual(len(count),1)
        self.assertEqual(len(answers),2)
        self.assertEqual(answers[0],answers[1])

    def test_disabling_the_setting_interrupts_an_active_browser_pass(self):
        enabled=[True];entered=threading.Event();finished=threading.Event()
        def run(url,**kwargs):
            entered.set()
            if kwargs['cancel'].wait(3):raise BrowserPassError('cancelled')
            return cookies()
        gate=DoubanRecovery(passer=run,enabled=lambda:enabled[0])
        def work():
            try:gate.recover(URL,referer=URL,user_agent='UA')
            except BrowserPassError:finished.set()
        thread=threading.Thread(target=work);thread.start();self.assertTrue(entered.wait(1));enabled[0]=False
        thread.join(1);self.assertTrue(finished.is_set());self.assertFalse(thread.is_alive())

    def test_close_cancels_and_forgets_pass_cookie(self):
        self.recover();self.gate.close()
        self.assertTrue(self.passer.closed)
        self.assertEqual(self.gate.header(URL),'')
        with self.assertRaises(BrowserPassError):self.recover()


class HttpRecoveryTest(unittest.TestCase):
    def service(self,responses,*,enabled=True):
        self.session=Session(responses);self.passer=FakePasser()
        self.gate=DoubanRecovery(passer=self.passer)
        return DoubanService(session=self.session, recovery=self.gate, recovery_enabled=lambda:enabled,
                             proxy_provider=lambda:PROXY,request_interval=0)

    def test_pow_response_recovers_once_and_retries_with_cookie_referer_and_same_proxy(self):
        first=Response(POW);second=Response(page([item('活着')]))
        service=self.service([first,second])
        rating=service.lookup('活着','余华')
        self.assertEqual(rating.value,'9.4')
        self.assertEqual(len(self.passer.calls),1);self.assertEqual(len(self.session.calls),2)
        before,after=[r[1]['headers'] for r in self.session.calls]
        self.assertEqual(before['Cookie'],'');self.assertIn('dbsawcv1=',after['Cookie'])
        self.assertEqual(after['Referer'],URL)
        self.assertEqual(self.passer.calls[0][1]['user_agent'],after['User-Agent'])
        self.assertEqual(self.passer.calls[0][1]['proxy'],PROXY)
        self.assertTrue(first.closed and second.closed)

    def test_still_blocked_after_retry_is_not_retried_or_cached_as_missing(self):
        service=self.service([Response(POW),Response(POW)])
        with self.assertRaises(DoubanBlocked):service.lookup('活着')
        self.assertEqual(len(self.passer.calls),1);self.assertEqual(len(self.session.calls),2)

    def test_valid_short_empty_results_do_not_launch_browser(self):
        service=self.service([Response(page([]))])
        self.assertEqual(service.lookup('没有的书').status,'missing')
        self.assertEqual(self.passer.calls,[])

    def test_http200_rate_limit_and_captcha_do_not_launch_pow_browser(self):
        limited=page([]).replace('"error_info": ""','"error_info": "搜索太频繁了"')
        for response in (Response(limited),Response('<html>captcha 验证码</html>'),Response('too many',status=429)):
            with self.subTest(status=response.status_code):
                service=self.service([response])
                with self.assertRaises(DoubanBlocked):service.lookup('活着')
                self.assertEqual(self.passer.calls,[])

    def test_short_incomplete_html_may_probe_browser_but_not_return_missing(self):
        service=self.service([Response('<html>incomplete</html>')])
        self.passer.error=BrowserPassError('不是支持的 PoW')
        with self.assertRaises(DoubanBlocked):service.lookup('活着')
        self.assertEqual(len(self.passer.calls),1)

    def test_recovery_disabled_retains_existing_backoff(self):
        service=self.service([Response(POW)],enabled=False)
        with self.assertRaises(DoubanBlocked):service.lookup('活着')
        self.assertEqual(self.passer.calls,[])

    def test_security_redirect_triggers_browser_without_following_http_to_challenge(self):
        service=self.service([Response(status=302,headers={'Location':'https://sec.douban.com/a'}),Response(page([]))])
        self.assertEqual(service.lookup('活着').status,'missing')
        self.assertEqual(len(self.passer.calls),1)
        self.assertTrue(all(c[0]==URL for c in self.session.calls))

    def test_untrusted_redirect_is_rejected_before_any_cookie_is_sent_to_it(self):
        response=Response(status=302,headers={'Location':'https://evil.test/cookie'})
        service=self.service([response])
        with self.assertRaises(DoubanError):service.lookup('活着')
        self.assertEqual(len(self.session.calls),1);self.assertTrue(response.closed)

    def test_cdn_uses_anonymous_pass_cookie_and_actual_page_referer(self):
        service=self.service([Response(POW),Response(page([])),Response(headers={'Content-Type':'image/png'},content=b'x'*100)])
        service.lookup('活着')
        response=service.fetch_image('https://img1.doubanio.com/test.png',referer='https://book.douban.com/subject/1/')
        headers=self.session.calls[-1][1]['headers']
        self.assertIn('dbsawcv1=',headers['Cookie']);self.assertIn('bid=',headers['Cookie'])
        self.assertEqual(headers['Referer'],'https://book.douban.com/subject/1/')
        self.assertEqual(len(self.passer.calls),1);response.close()

    def test_cdn_rejects_lookalike_hosts_and_insecure_urls(self):
        service=self.service([])
        for url in ('https://img.doubanio.com.evil.test/a.jpg','http://img1.doubanio.com/a.jpg','https://localhost/a.jpg'):
            with self.subTest(url=url):
                with self.assertRaises(BrowserPassError):service.fetch_image(url)
        self.assertEqual(self.session.calls,[])

    def test_request_spacing_and_cancellation(self):
        service=self.service([Response(page([])),Response(page([]))]);service.request_interval=1.6
        waits=[]
        with mock.patch.object(service._shutdown,'wait',side_effect=lambda seconds:waits.append(seconds) or False):
            service.lookup('a');service.lookup('b')
        self.assertGreater(waits[-1],1.4)
        service.request_interval=10;finished=threading.Event();started=threading.Event()
        def work():
            started.set()
            try:service.lookup('c')
            except DoubanError:finished.set()
        thread=threading.Thread(target=work);thread.start();started.wait(1);service.cancel_pending();thread.join(1)
        self.assertTrue(finished.is_set());self.assertFalse(thread.is_alive())

    def test_cover_cache_routes_only_trusted_cdn_to_douban_transport(self):
        from zlib_dl.cache import CoverCache
        with tempfile.TemporaryDirectory() as temp:
            cache=CoverCache(temp);fetch=mock.Mock(return_value=Response(headers={'Content-Type':'image/png'},content=b'x'*100))
            cache.douban_fetcher=fetch
            path=cache.get('https://img1.doubanio.com/test.png')
            self.assertTrue(Path(path).is_file());fetch.assert_called_once()
            with mock.patch('zlib_dl.cache.requests.get',return_value=Response(status=404)) as generic:
                cache.get('https://other.test/cover.jpg')
            generic.assert_called_once();self.assertEqual(fetch.call_count,1)


class BrowserProcessTest(unittest.TestCase):
    def test_four_launch_pitfalls_are_covered(self):
        args=browser_args('chrome','C:/ascii/profile',proxy='socks5h://127.0.0.1:1111')
        self.assertIn('--headless=new',args);self.assertIn('--incognito',args)
        self.assertIn('--remote-debugging-port=0',args)
        self.assertIn('--remote-debugging-address=127.0.0.1',args)
        self.assertIn('--proxy-server=socks5://127.0.0.1:1111',args)
        self.assertNotIn('--no-sandbox',args)
        with self.assertRaises(BrowserPassError):browser_args('chrome','C:/中文/profile')
        with self.assertRaises(BrowserPassError):browser_args('chrome','C:/ascii',proxy='http://user:secret@host:1')

    def test_profile_skips_unicode_root_and_cleans_owned_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            good=Path(temp)/'ascii';bad=Path(temp)/'中文';good.mkdir();bad.mkdir()
            profile=ascii_profile(roots=[str(bad),str(good)])
            name=profile.name
            self.assertTrue(name.isascii());self.assertTrue(Path(name).is_dir())
            profile.cleanup();self.assertFalse(Path(name).exists())

    def test_browser_failure_uses_output_pipes_and_reaps_process(self):
        with tempfile.TemporaryDirectory() as temp:
            profile=mock.Mock(name=temp);profile.name=temp
            process=mock.Mock();process.stdout=io.BytesIO(b'');process.stderr=io.BytesIO(b'')
            process.poll.return_value=1
            with mock.patch('zlib_dl.services.douban_browser.find_chrome',return_value='chrome'),\
                 mock.patch('zlib_dl.services.douban_browser.ascii_profile',return_value=profile),\
                 mock.patch('zlib_dl.services.douban_browser.subprocess.Popen',return_value=process) as popen:
                with self.assertRaises(BrowserPassError):ChromePasser()(URL,referer=URL,user_agent='UA',proxy='',cancel=threading.Event())
            import subprocess
            self.assertEqual(popen.call_args.kwargs['stdout'],subprocess.PIPE)
            self.assertEqual(popen.call_args.kwargs['stderr'],subprocess.PIPE)
            self.assertEqual(popen.call_args.kwargs['stdin'],subprocess.DEVNULL)
            self.assertTrue(process.stdout.closed and process.stderr.closed);profile.cleanup.assert_called_once()

    def test_cdp_matches_ids_and_rejects_external_resources(self):
        messages=[{'id':99,'result':{}},{'method':'Fetch.requestPaused','params':{'requestId':'x','request':{'url':'http://127.0.0.1/private'}}},
                  {'id':1,'result':{'ok':True}}]
        socket=mock.Mock();socket.recv.side_effect=[json.dumps(m) for m in messages]
        self.assertEqual(_CDP(socket,threading.Event(),time.monotonic()+2).call('Page.enable'),{'ok':True})
        sent=[json.loads(c.args[0]) for c in socket.send.call_args_list]
        self.assertEqual(sent[1]['method'],'Fetch.failRequest')

    def test_context_destroyed_during_navigation_is_polled_again(self):
        socket=mock.Mock();socket.recv.return_value=json.dumps({'id':1,'error':{'message':'Execution context was destroyed.'}})
        self.assertEqual(_CDP(socket,threading.Event(),time.monotonic()+2).call('Runtime.evaluate'),{})

    def test_header_injection_and_foreign_url_are_rejected(self):
        for url in ('https://book.douban.com@evil.test/','https://book.douban.com:8443/',
                    'https://book.douban.com/\r\nCookie:x','http://book.douban.com/'):
            with self.subTest(url=url):
                with self.assertRaises(BrowserPassError):checked_url(url)
        self.assertFalse(is_douban_image('https://img.doubanio.com.evil.test/'))
        self.assertTrue(is_douban_image('https://img2.doubanio.com/a.jpg'))


from tests.zlib import test_gui_smoke as gui_fixture


@unittest.skipUnless(gui_fixture.HAVE_TK,'需要 Tk')
class RecoveryGuiTest(unittest.TestCase):
    _pump=gui_fixture.GuiSmokeTest._pump
    _wait_until=gui_fixture.GuiSmokeTest._wait_until

    def setUp(self):gui_fixture.GuiSmokeTest.setUp(self)
    def tearDown(self):gui_fixture.GuiSmokeTest.tearDown(self)

    def test_settings_toggle_roundtrips_and_query_status_is_visible(self):
        self.app.show_page('settings');self.app.settings_notebook.select(4)
        self.assertTrue(self.app.setting_douban_browser_recovery.get())
        self.app.setting_douban_browser_recovery.set(False)
        self.assertTrue(self.app.save_settings())
        self.assertTrue(self._wait_until(lambda:not self.app._settings_saving))
        self.assertFalse(self.ctx.settings.douban_browser_recovery)
        self.assertIn('尚未查询',self.app.douban_status_var.get())

    def test_real_loader_recovers_and_caches_the_final_rating(self):
        from zlib_dl.models import Book,SearchPage
        from zlib_dl.services.douban import rating_key,clear_text_cache
        clear_text_cache()
        session=Session([Response(POW),Response(page([item('离线恢复验收')]))]);passer=FakePasser()
        self.ctx.douban.close()
        self.ctx.douban=DoubanService(session=session,recovery=DoubanRecovery(passer=passer),request_interval=0,proxy_provider=lambda:PROXY)
        self.ctx.covers.douban_fetcher=self.ctx.douban.fetch_image
        loader=self.app.douban_loader;loader.query_interval=.01;loader.schedule_delay_ms=1
        book=Book(id='offline',hash='h',title='离线恢复验收',author='余华',extension='epub')
        self.app.show_page('search');self.app._show_search_results(SearchPage(books=[book]))
        self.app._schedule_douban_ratings()
        self.assertTrue(self._wait_until(lambda:self.app.search_table.tree.set('s-offline-h','douban_rating')=='9.4'))
        self.assertEqual(len(passer.calls),1)
        self.assertEqual(self.ctx.db.douban_ratings([rating_key(book.title,book.author)])[rating_key(book.title,book.author)]['status'],'found')
        self.assertIn('成功',self.app.douban_status_var.get())
        clear_text_cache()


if __name__=='__main__':unittest.main()
