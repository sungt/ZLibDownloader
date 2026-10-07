"""同一 requests.Session 的公开操作必须串行，RLock 允许调用链重入。"""
from functools import wraps


def serialized(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        with self._io_lock:
            return method(self, *args, **kwargs)
    return call


def account_operation(method):
    @wraps(method)
    def call(self, account_id, *args, **kwargs):
        account = self.get(account_id)
        if account is None:
            return method(self, account_id, *args, **kwargs)
        with account.lock:
            return method(self, account_id, *args, **kwargs)
    return call
