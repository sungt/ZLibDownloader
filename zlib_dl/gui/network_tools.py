"""读请求连接诊断；不登录、不消耗下载额度。"""
from tkinter import messagebox
from urllib.parse import urlparse
from .. import config
from ..domains import parse_allowed_domain
from ..errors import ZlibError
from ..secrets import redact


def test_network(host):
    try:
        domain = parse_allowed_domain(host.setting_domain.get().strip()) if host.setting_domain.get().strip() else host.ctx.current_domain()
        proxy = host.setting_proxy.get().strip()
        if proxy and (urlparse(proxy).scheme not in ('http', 'https', 'socks5', 'socks5h') or not urlparse(proxy).hostname):
            raise ValueError('代理地址格式无效')
        timeout = max(5, min(30, float(host.setting_timeout.get())))
    except (ValueError, ZlibError) as exc:
        host.settings_save_hint.set(str(exc))
        return
    host.settings_save_hint.set('正在测试当前表单的连接设置（尚未保存）…')
    def work():
        import requests
        with requests.Session() as session:
            if proxy:
                session.proxies.update({'http': proxy, 'https': proxy})
            try:
                response = session.get(domain + '/', timeout=(min(10, timeout), timeout), allow_redirects=False)
                try:
                    status = response.status_code
                    host.ctx.network.record(domain, status=status, kind='domain')
                    if 200 <= status < 400:
                        return '网站已响应 HTTP %d；本次只确认连接，账户有效性和书籍下载需另行检查。' % status
                    if status in (401, 403, 429):
                        return '网站可达，但响应受限（HTTP %d）。请在浏览器完成网站验证或稍后重试。' % status
                    return '已收到网站 HTTP %d；请检查所选域名。代理连通不等于接口可用。' % status
                finally:
                    response.close()
            except requests.RequestException as exc:
                host.ctx.network.record(domain, error=exc, kind='domain')
                raise
    def done(text):
        host.settings_save_hint.set(text)
    def failed(exc):
        host.settings_save_hint.set('连接失败：%s。请检查代理端口、网络和域名；输入仍保留。' % redact(exc))
    host.run_async(work, on_done=done, on_error=failed, name='连接测试', silent_error=True)
