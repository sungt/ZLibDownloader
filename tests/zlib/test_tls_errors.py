# -*- coding: utf-8 -*-
"""TLS/代理错误分类与中文提示单测；含“禁止关闭证书校验”的源码守卫。"""

from __future__ import annotations

import os
import unittest
from unittest import mock

import requests

from zlib_dl import config
from zlib_dl.client import _api_retry_sleep, _retry_after_seconds, _wrap_request_exception
from zlib_dl.errors import (
    TLS_CLOCK,
    TLS_EXPIRED,
    TLS_HANDSHAKE,
    TLS_HOSTNAME,
    TLS_OTHER,
    TLS_SELF_SIGNED,
    TLS_UNKNOWN_CA,
    HTTPStatusError,
    ProxyConnectionError,
    TLSError,
    classify,
    classify_tls_error,
    describe_status,
    friendly_message,
    is_domain_error,
    is_network_error,
)


class ClassifyTlsTest(unittest.TestCase):
    def test_known_messages(self):
        cases = {
            "certificate has expired": TLS_EXPIRED,
            "SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: certificate has expired": TLS_EXPIRED,
            "Hostname mismatch, certificate is not valid for 'article.sk'": TLS_HOSTNAME,
            "self signed certificate in certificate chain": TLS_SELF_SIGNED,
            "unable to get local issuer certificate": TLS_UNKNOWN_CA,
            "certificate is not valid yet": TLS_CLOCK,
            "SSL handshake failed: wrong version number": TLS_HANDSHAKE,
            "something strange": TLS_OTHER,
            "": TLS_OTHER,
        }
        for text, expected in cases.items():
            self.assertEqual(classify_tls_error(text), expected, text)

    def test_from_requests_never_retries(self):
        exc = requests.exceptions.SSLError("HTTPSConnectionPool: certificate has expired")
        wrapped = TLSError.from_requests(exc)
        self.assertIsInstance(wrapped, TLSError)
        self.assertEqual(wrapped.kind, TLS_EXPIRED)
        self.assertFalse(wrapped.retryable, "证书错误不重试，避免在坏域名上打转")
        self.assertIn("证书已过期", wrapped.label)

    def test_classification_and_helpers(self):
        error = TLSError("certificate has expired", kind=TLS_EXPIRED, host="article.sk")
        self.assertEqual(classify(error), "domain")
        self.assertTrue(is_domain_error(error))
        self.assertTrue(is_network_error(error), "底层仍是网络错误，便于状态栏归类")

    def test_friendly_message_never_suggests_disabling_verification(self):
        error = TLSError("certificate has expired", kind=TLS_EXPIRED)
        message = friendly_message(error)
        self.assertIn("证书", message)
        self.assertIn("不要关闭 HTTPS 校验", message)
        self.assertNotIn("verify=False", message)


class PatchExceptionTest(unittest.TestCase):
    def test_ssl_error_becomes_tls_error(self):
        wrapped = _wrap_request_exception(requests.exceptions.SSLError("certificate has expired"))
        self.assertIsInstance(wrapped, TLSError)
        self.assertEqual(wrapped.kind, TLS_EXPIRED)

    def test_proxy_error_is_local_not_domain(self):
        wrapped = _wrap_request_exception(requests.exceptions.ProxyError("Cannot connect to proxy"))
        self.assertIsInstance(wrapped, ProxyConnectionError)
        self.assertEqual(classify(wrapped), "network")
        self.assertFalse(is_domain_error(wrapped), "代理故障不得标记为域名故障")
        self.assertIn("v2rayN", friendly_message(wrapped))

    def test_timeout_still_retryable(self):
        wrapped = _wrap_request_exception(requests.exceptions.ReadTimeout("timed out"))
        self.assertTrue(wrapped.retryable)


class RetryAfterTest(unittest.TestCase):
    def test_seconds_and_http_date(self):
        self.assertEqual(_retry_after_seconds({"Retry-After": "30"}), 30.0)
        self.assertEqual(_retry_after_seconds({"Retry-After": "0"}), 0.0)
        self.assertEqual(_retry_after_seconds({"Retry-After": "not-a-date"}), 0.0)
        future = _retry_after_seconds({"Retry-After": "Wed, 21 Oct 2099 07:28:00 GMT"})
        self.assertGreater(future, 0)

    def test_retry_sleep_respects_server_and_cap(self):
        with mock.patch("zlib_dl.client.time.sleep") as sleep:
            _api_retry_sleep(1, HTTPStatusError(429, retry_after=500))
        sleep.assert_called_once_with(config.MAX_RETRY_AFTER)

    def test_retry_sleep_uses_backoff_with_jitter_without_retry_after(self):
        with mock.patch("zlib_dl.client.time.sleep") as sleep:
            _api_retry_sleep(1)
        seconds = sleep.call_args[0][0]
        self.assertGreaterEqual(seconds, 0.5)
        self.assertLessEqual(seconds, 0.5 + config.API_RETRY_JITTER)

    def test_http_status_helpers(self):
        self.assertIn("限流", describe_status(429))
        self.assertIn("繁忙", describe_status(503))
        retryable = HTTPStatusError(503, "https://x", retry_after=12)
        self.assertTrue(retryable.retryable)
        self.assertIn("12 秒", friendly_message(retryable))
        self.assertIn("不切换域名", friendly_message(HTTPStatusError(400, "https://x")))


class SourceGuardTest(unittest.TestCase):
    def test_no_certificate_verification_disabled(self):
        package = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                               "zlib_dl")
        offenders = []
        for base, _dirs, files in os.walk(package):
            for name in files:
                if not name.endswith(".py"):
                    continue
                path = os.path.join(base, name)
                with open(path, encoding="utf-8") as handle:
                    text = handle.read()
                if "verify=False" in text or "verify = False" in text:
                    offenders.append(path)
        self.assertEqual(offenders, [], "任何情况下都不允许关闭 HTTPS 证书校验")

    def test_no_unbounded_retry_loops(self):
        client_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                                   "zlib_dl", "client.py")
        with open(client_path, encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn("API_RETRIES", text, "接口重试次数必须来自有上限的配置")
        self.assertIn("attempt >= retries", text)
        self.assertIn("MAX_CHALLENGE_ATTEMPTS", text)
        self.assertNotIn("verify=False", text)


if __name__ == "__main__":
    unittest.main()
