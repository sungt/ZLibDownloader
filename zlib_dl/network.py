"""实际请求与域名检测的最近结果，不以账户状态推断网络正常。"""
import threading
import time
from urllib.parse import urlparse


class NetworkState:
    def __init__(self):
        self._lock = threading.Lock()
        self._results = {}

    def record(self, url, *, status=0, error=None, kind="api"):
        with self._lock:
            self._results[kind] = {"at": time.time(), "status": int(status or 0),
                                   "error": type(error).__name__ if error else "",
                                   "host": urlparse(url).hostname or ""}

    def domain_result(self, check):
        self.record(check.domain, status=check.http_status or (200 if check.usable else 0),
                    error=None if check.http_status or check.usable else OSError(), kind="domain")

    def snapshot(self):
        with self._lock:
            results = {key: dict(value) for key, value in self._results.items()}
        if not results:
            return {"ok": None, "text": "尚未检测", "results": {}}
        kind = max(results, key=lambda name: results[name]['at'])
        result = results[kind]
        status = result["status"]
        if result["error"]:
            text, ok = "网络异常", False
        elif 200 <= status < 400:
            text, ok = {"api": "最近请求成功", "download": "最近下载请求成功", "domain": "最近域名检测可用"}[kind], True
        elif status in (401, 403, 429):
            text, ok = "网站可达，响应受限 HTTP %d" % status, False
        else:
            text, ok = "网站响应异常 HTTP %d" % status, False
        if time.time() - result["at"] > 300:
            text = "上次结果：" + text
        text += "（%s）" % time.strftime("%H:%M:%S", time.localtime(result["at"]))
        return {"ok": ok, "text": text, "results": results}
