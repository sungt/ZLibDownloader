"""独立 Chrome / Chromium 的豆瓣 PoW 浏览器通道；不使用个人浏览器资料。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
from urllib.parse import urlsplit, urlunsplit

PAGE_HOSTS = frozenset(('douban.com', 'www.douban.com', 'book.douban.com',
                        'search.douban.com', 'movie.douban.com', 'sec.douban.com'))
BOOK_REFERER = 'https://book.douban.com/'


class BrowserPassError(Exception):
    """只携带可显示的原因，不包含 Cookie、页面正文或代理凭据。"""


def checked_url(url, *, images=False):
    value = str(url or '')
    if any(ord(c) < 32 for c in value) or '\\' in value:
        raise BrowserPassError('豆瓣资源地址无效')
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or '').lower()
        valid_host = host.endswith('.doubanio.com') if images else host in PAGE_HOSTS
        if (parsed.scheme != 'https' or not valid_host or parsed.port not in (None, 443)
                or parsed.username is not None or parsed.password is not None):
            raise ValueError()
    except ValueError:
        raise BrowserPassError('只允许可信的豆瓣 HTTPS 页面或图床地址') from None
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path or '/', parsed.query, ''))


def is_douban_image(url):
    try:
        checked_url(url, images=True)
        return True
    except BrowserPassError:
        return False


def _browser_resource(url):
    """浏览器子资源同样限制在豆瓣域名族；不开放回环或任意重定向。"""
    try:
        p = urlsplit(str(url))
        host = (p.hostname or '').lower()
        return (p.scheme == 'https' and p.port in (None, 443) and not p.username and not p.password
                and (host == 'douban.com' or host.endswith('.douban.com') or host.endswith('.doubanio.com')))
    except ValueError:
        return False


def find_chrome(explicit=''):
    candidates = [explicit, os.environ.get('ZLIB_DOUBAN_CHROME', '')]
    for name in ('google-chrome', 'google-chrome-stable', 'chromium', 'chromium-browser', 'chrome'):
        candidates.append(shutil.which(name) or '')
    if os.name == 'nt':
        for base in (os.environ.get('PROGRAMFILES', ''), os.environ.get('PROGRAMFILES(X86)', ''),
                     os.environ.get('LOCALAPPDATA', '')):
            if base:
                candidates.extend((str(Path(base)/'Google/Chrome/Application/chrome.exe'),
                                   str(Path(base)/'Chromium/Application/chrome.exe')))
    elif os.sys.platform == 'darwin':
        candidates.extend(('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
                           '/Applications/Chromium.app/Contents/MacOS/Chromium'))
    for item in candidates:
        if item and Path(item).is_file():
            return str(Path(item).absolute())
    raise BrowserPassError('未找到 Chrome / Chromium；安装后可自动恢复豆瓣验证，当前查询已退避')


def ascii_profile(*, roots=None):
    """只在 ASCII 根目录创建临时 profile，兼容中文用户名和中文项目路径。"""
    if roots is None:
        roots = [os.environ.get('LOCALAPPDATA', ''), tempfile.gettempdir()]
        if os.name == 'nt':
            roots.append(str(Path(os.environ.get('SystemRoot', 'C:/Windows'))/'Temp'))
        else:
            roots.extend(('/tmp', '/var/tmp'))
    for base in roots:
        if not base or not str(base).isascii():
            continue
        parent = Path(base)/'ZLibraryDownloader'/'douban-browser'
        try:
            parent.mkdir(parents=True, exist_ok=True)
            profile = tempfile.TemporaryDirectory(prefix='pass-', dir=str(parent), ignore_cleanup_errors=True)
            if str(profile.name).isascii():
                return profile
            profile.cleanup()
        except OSError:
            continue
    raise BrowserPassError('无法创建纯 ASCII 浏览器资料目录，请使用可写的 ASCII 临时目录')


def browser_args(executable, profile, *, proxy=''):
    if not str(profile).isascii():
        raise BrowserPassError('浏览器资料目录必须为纯 ASCII 路径')
    args = [executable, '--headless=new', '--incognito', '--remote-debugging-address=127.0.0.1',
            '--remote-debugging-port=0', '--user-data-dir='+str(profile), '--no-first-run',
            '--no-default-browser-check', '--disable-background-networking', '--disable-sync',
            '--disable-component-update', '--password-store=basic', 'about:blank']
    if proxy:
        p = urlsplit(proxy)
        if p.username or p.password:
            raise BrowserPassError('浏览器恢复暂不支持带认证的代理，请使用本机无认证代理')
        if p.scheme not in ('http', 'https', 'socks5', 'socks5h') or not p.hostname or not p.port:
            raise BrowserPassError('浏览器代理地址无效')
        args.insert(-1, '--proxy-server='+proxy.replace('socks5h://', 'socks5://', 1))
    else:
        args.insert(-1, '--no-proxy-server')
    return args


class _CDP:
    def __init__(self, socket, cancel, deadline):
        self.socket, self.cancel, self.deadline = socket, cancel, deadline
        self.sequence = 0

    def send(self, method, params=None):
        self.sequence += 1
        self.socket.send(json.dumps({'id':self.sequence, 'method':method, 'params':params or {}}))
        return self.sequence

    def call(self, method, params=None):
        import websocket
        identifier = self.send(method, params)
        while time.monotonic() < self.deadline:
            if self.cancel.is_set():
                raise BrowserPassError('豆瓣浏览器恢复已取消')
            try:
                raw = self.socket.recv()
            except websocket.WebSocketTimeoutException:
                continue
            if not raw:
                raise BrowserPassError('浏览器调试连接已关闭')
            message = json.loads(raw)
            if message.get('method') == 'Fetch.requestPaused':
                event = message.get('params', {})
                if _browser_resource(event.get('request', {}).get('url', '')):
                    self.send('Fetch.continueRequest', {'requestId':event['requestId']})
                else:
                    self.send('Fetch.failRequest', {'requestId':event['requestId'], 'errorReason':'BlockedByClient'})
            if message.get('id') != identifier:
                continue
            if message.get('error'):
                reason = str(message['error'].get('message') or '').lower()
                if method=='Runtime.evaluate' and any(part in reason for part in
                        ('execution context was destroyed','cannot find context','inspected target navigated')):
                    return {}
                raise BrowserPassError('浏览器调试命令失败：'+method)
            return message.get('result', {})
        raise BrowserPassError('豆瓣浏览器恢复超时')


class ChromePasser:
    def __init__(self, *, browser_path='', timeout=90.0):
        self.browser_path, self.timeout = browser_path, float(timeout)
        self._process = None
        self._guard = threading.Lock()

    def close(self):
        with self._guard:
            process = self._process
        if process is not None and process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass

    @staticmethod
    def _drain(stream):
        try:
            while stream.read(4096):
                pass
        except (OSError, ValueError):
            pass

    @staticmethod
    def _stop(process):
        if process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
            except OSError:
                pass

    def __call__(self, url, *, referer, user_agent, proxy, cancel):
        import requests
        import websocket

        target, referer = checked_url(url, images=is_douban_image(url)), checked_url(referer)
        if cancel.is_set():
            raise BrowserPassError('豆瓣浏览器恢复已取消')
        executable = find_chrome(self.browser_path)
        profile = ascii_profile()
        process, socket = None, None
        readers = []
        deadline = time.monotonic()+max(5, min(180, self.timeout))
        try:
            from ..winproc import no_window_flags
            process = subprocess.Popen(browser_args(executable, profile.name, proxy=proxy),
                                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, **no_window_flags())
            with self._guard:
                self._process = process
            for pipe in (process.stdout, process.stderr):
                reader = threading.Thread(target=self._drain, args=(pipe,), daemon=True, name='douban-chrome-output')
                reader.start();readers.append(reader)
            port_file = Path(profile.name)/'DevToolsActivePort'
            port = None
            startup_end = min(deadline, time.monotonic()+20)
            while time.monotonic() < startup_end:
                if cancel.wait(.1):
                    raise BrowserPassError('豆瓣浏览器恢复已取消')
                if process.poll() is not None:
                    raise BrowserPassError('Chrome 启动失败，未建立调试端口')
                try:
                    candidate = int(port_file.read_text(encoding='ascii').splitlines()[0])
                    if 0 < candidate < 65536:
                        port = candidate;break
                except (OSError, ValueError, IndexError):
                    continue
            if port is None:
                raise BrowserPassError('Chrome 调试端口启动超时')
            page = None
            with requests.Session() as local:
                local.trust_env = False
                while time.monotonic() < startup_end:
                    if cancel.wait(.05):
                        raise BrowserPassError('豆瓣浏览器恢复已取消')
                    if process.poll() is not None:
                        break
                    try:
                        response = local.get('http://127.0.0.1:%d/json/list' % port, timeout=(1, 1))
                        try:
                            response.raise_for_status()
                            pages = response.json()
                        finally:
                            response.close()
                        page = next((p for p in pages if p.get('type') == 'page' and p.get('webSocketDebuggerUrl')), None)
                        if page:
                            break
                    except (requests.RequestException, ValueError, TypeError, AttributeError):
                        continue
            address = page.get('webSocketDebuggerUrl', '') if page else ''
            parsed = urlsplit(address)
            if parsed.scheme != 'ws' or parsed.hostname not in ('127.0.0.1', 'localhost') or parsed.port != port:
                raise BrowserPassError('Chrome 未提供本机页面调试连接')
            socket = websocket.create_connection(address, timeout=1, suppress_origin=True,
                                                  http_no_proxy=['127.0.0.1', 'localhost'])
            cdp = _CDP(socket, cancel, deadline)
            cdp.call('Page.enable')
            cdp.call('Network.enable')
            cdp.call('Network.setUserAgentOverride', {'userAgent':user_agent, 'acceptLanguage':'zh-CN,zh;q=0.9'})
            cdp.call('Fetch.enable', {'patterns':[{'urlPattern':'*', 'requestStage':'Request'}]})
            navigation = cdp.call('Page.navigate', {'url':target, 'referrer':referer})
            if navigation.get('errorText'):
                raise BrowserPassError('Chrome 无法打开豆瓣验证页面')
            ready_since, clicks, last_click = None, 0, -100.0
            while time.monotonic() < deadline:
                if cancel.is_set():
                    raise BrowserPassError('豆瓣浏览器恢复已取消')
                evaluated = cdp.call('Runtime.evaluate', {'expression':'''(() => {
                    const b=document.querySelector('#sub');
                    return {url:location.href,ready:document.readyState,
                        pow:location.hostname==='sec.douban.com'&&!!b&&!!document.querySelector('#tok')&&
                            !!document.querySelector('#cha')&&!!document.querySelector('#sol')};
                })()''', 'returnByValue':True})
                state = evaluated.get('result', {}).get('value') or {}
                current = str(state.get('url') or '')
                if current.startswith('chrome-error:'):
                    raise BrowserPassError('Chrome 打开豆瓣页面失败')
                if current and current != 'about:blank' and not _browser_resource(current):
                    raise BrowserPassError('验证页面跳转到非豆瓣地址，恢复已停止')
                if state.get('pow'):
                    ready_since = None
                    if state.get('ready')=='complete' and clicks < 8 and time.monotonic()-last_click >= 3.0:
                        cdp.call('Runtime.evaluate', {'expression':'''(() => {
                            const b=document.querySelector('#sub');
                            if(location.hostname==='sec.douban.com'&&b&&document.querySelector('#tok')&&
                               document.querySelector('#cha')&&document.querySelector('#sol')) {
                                b.disabled=false;b.click();return true;
                            }return false;
                        })()''', 'returnByValue':True})
                        clicks += 1;last_click = time.monotonic()
                elif state.get('ready') == 'complete' and current != 'about:blank':
                    checked_url(current, images=is_douban_image(current))
                    if urlsplit(current).hostname != 'sec.douban.com':
                        result = cdp.call('Network.getCookies', {'urls':[target, BOOK_REFERER,
                            'https://search.douban.com/', 'https://sec.douban.com/']})
                        cookies = result.get('cookies') or []
                        if any(c.get('name') == 'dbsawcv1' and c.get('value') for c in cookies):
                            return cookies
                    ready_since = ready_since or time.monotonic()
                    if time.monotonic()-ready_since >= 6:
                        raise BrowserPassError('未识别到支持的 PoW 验证或未获得通行 Cookie')
                cancel.wait(.25)
            raise BrowserPassError('豆瓣浏览器恢复超时，已停止并退避')
        except BrowserPassError:
            raise
        except (OSError, ValueError, requests.RequestException, websocket.WebSocketException):
            raise BrowserPassError('豆瓣浏览器恢复未完成，调试连接或页面请求失败') from None
        finally:
            if socket is not None:
                try:
                    socket.close(timeout=.1)
                except Exception:
                    pass
            if process is not None:
                self._stop(process)
                for reader in readers:
                    reader.join(timeout=.5)
                for stream in (process.stdout, process.stderr):
                    if stream:
                        stream.close()
            with self._guard:
                self._process = None
            profile.cleanup()
