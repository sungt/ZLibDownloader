# -*- coding: utf-8 -*-
"""健康状态与熔断器单测：状态机、能力隔离、健康分、持久化与切换历史。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from zlib_dl.health import (
    AUTHENTICATION,
    DOWNLOAD_TRANSFER,
    HEALTHY,
    PROFILE,
    SEARCH,
    UNHEALTHY,
    BreakerPolicy,
    CircuitBreaker,
    CircuitState,
    DomainHealth,
    HealthStore,
    SwitchRecord,
)


class CircuitBreakerTest(unittest.TestCase):
    def _breaker(self, **kwargs):
        policy = BreakerPolicy(failure_threshold=kwargs.pop("threshold", 3),
                               open_seconds=kwargs.pop("open_seconds", 60.0),
                               max_open_seconds=kwargs.pop("max_open_seconds", 900.0))
        return CircuitBreaker(policy)

    def test_closed_until_threshold(self):
        breaker = self._breaker()
        now = 1000.0
        for _ in range(2):
            breaker.record_failure(now)
        self.assertEqual(breaker.state, CircuitState.CLOSED)
        self.assertTrue(breaker.allow(now))
        breaker.record_failure(now)
        self.assertEqual(breaker.state, CircuitState.OPEN)
        self.assertFalse(breaker.allow(now))
        self.assertFalse(breaker.peek(now))

    def test_open_transitions_to_half_open_then_success_closes(self):
        breaker = self._breaker()
        now = 1000.0
        for _ in range(3):
            breaker.record_failure(now)
        self.assertFalse(breaker.allow(now))
        self.assertGreater(breaker.wait_seconds(now), 0)
        later = now + 61.0
        self.assertTrue(breaker.peek(later), "冷却结束后应允许恢复探测")
        self.assertTrue(breaker.allow(later), "第一个探测占用半开名额")
        self.assertFalse(breaker.allow(later), "半开名额只有 1 个")
        breaker.record_success(later)
        self.assertEqual(breaker.state, CircuitState.CLOSED)
        self.assertTrue(breaker.allow(later))

    def test_half_open_failure_reopens_with_longer_cooldown(self):
        breaker = self._breaker(open_seconds=10.0, max_open_seconds=100.0)
        now = 1000.0
        for _ in range(3):
            breaker.record_failure(now)
        first_until = breaker.open_until
        probe_at = first_until + 0.1
        self.assertTrue(breaker.allow(probe_at))
        breaker.record_failure(probe_at)
        self.assertEqual(breaker.state, CircuitState.OPEN)
        self.assertGreater(breaker.open_until, first_until, "半开失败后冷却应指数增长")
        self.assertLessEqual(breaker.open_until - probe_at, 100.0)

    def test_peek_does_not_consume_half_open_slot(self):
        breaker = self._breaker(open_seconds=1.0)
        now = 0.0
        for _ in range(3):
            breaker.record_failure(now)
        later = 2.0
        self.assertTrue(breaker.peek(later))
        self.assertTrue(breaker.peek(later))
        self.assertTrue(breaker.allow(later))
        self.assertFalse(breaker.peek(later))


class DomainHealthTest(unittest.TestCase):
    def test_capability_isolation(self):
        health = DomainHealth(domain="https://zlib.bz")
        health.record_failure(SEARCH, error="HTTP 503")
        self.assertEqual(health.capability(SEARCH).status, UNHEALTHY)
        self.assertEqual(health.capability(PROFILE).status, "unknown")
        health.record_success(PROFILE, latency_ms=120)
        self.assertEqual(health.capability(PROFILE).status, HEALTHY)
        health.record_success(SEARCH, latency_ms=80)
        self.assertEqual(health.capability(SEARCH).status, HEALTHY)
        self.assertEqual(health.capability(SEARCH).consecutive_failures, 0)

    def test_domain_wide_failure_marks_all_capabilities(self):
        health = DomainHealth(domain="https://zlib.bz")
        health.record_failure(SEARCH, error="certificate has expired", domain_wide=True)
        for capability in (SEARCH, PROFILE, AUTHENTICATION, DOWNLOAD_TRANSFER):
            self.assertEqual(health.capability(capability).status, UNHEALTHY)

    def test_tls_error_is_recorded_for_diagnostics(self):
        health = DomainHealth(domain="https://zlib.bz")
        health.record_failure(SEARCH, error="certificate has expired", tls_kind="expired")
        self.assertEqual(health.tls_error, "expired")
        self.assertGreater(health.tls_error_at, 0)

    def test_health_score_drops_after_failures(self):
        health = DomainHealth(domain="https://zlib.bz")
        health.record_success(SEARCH, latency_ms=100)
        healthy_score = health.health_score()
        for _ in range(3):
            health.record_failure(SEARCH, error="HTTP 503")
        self.assertLess(health.health_score(), healthy_score)
        self.assertGreaterEqual(health.health_score(), 0)

    def test_round_trip(self):
        health = DomainHealth(domain="https://zlib.bz", source="dynamic", trusted=True)
        health.record_success(SEARCH, latency_ms=150)
        health.record_failure(PROFILE, error="HTTP 503")
        for _ in range(3):
            health.breaker(SEARCH).record_failure()
        restored = DomainHealth.from_dict(health.to_dict())
        self.assertEqual(restored.domain, health.domain)
        self.assertTrue(restored.trusted)
        self.assertEqual(restored.capability(SEARCH).latency_ms, 150)
        self.assertEqual(restored.capability(PROFILE).status, UNHEALTHY)
        self.assertEqual(restored.breaker(SEARCH).state, health.breaker(SEARCH).state)

    def test_from_dict_ignores_unknown_capabilities(self):
        restored = DomainHealth.from_dict({"domain": "https://zlib.bz",
                                           "capabilities": {"telepathy": {"status": "healthy"}},
                                           "breakers": {"telepathy": {"state": "open"}}})
        self.assertNotIn("telepathy", restored.capabilities)
        self.assertNotIn("telepathy", restored.breakers)


class HealthStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "config", "domain_health.json")

    def test_save_and_load(self):
        store = HealthStore(self.path)
        health = DomainHealth(domain="https://zlib.bz")
        health.record_success(SEARCH, latency_ms=90)
        switches = [SwitchRecord(at=1.0, from_domain="https://a", to_domain="https://b",
                                 reason="tls", verified=True)]
        store.save(candidates=[health], switches=switches)
        raw = store.load()
        self.assertEqual(raw["version"], HealthStore.VERSION)
        healths, loaded_switches = HealthStore.load_records(raw)
        self.assertEqual([h.domain for h in healths], ["https://zlib.bz"])
        self.assertEqual(loaded_switches[0].to_domain, "https://b")
        self.assertTrue(loaded_switches[0].verified)

    def test_switch_history_is_bounded(self):
        store = HealthStore(self.path)
        switches = [SwitchRecord(at=float(i), to_domain="https://d%d" % i) for i in range(HealthStore.MAX_SWITCHES + 20)]
        store.save(candidates=[], switches=switches)
        raw = store.load()
        self.assertEqual(len(raw["switches"]), HealthStore.MAX_SWITCHES)
        self.assertEqual(raw["switches"][-1]["to_domain"], "https://d%d" % (HealthStore.MAX_SWITCHES + 19))

    def test_future_version_is_ignored(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as handle:
            json.dump({"version": HealthStore.VERSION + 1, "candidates": [{"domain": "https://zlib.bz"}]}, handle)
        self.assertEqual(HealthStore(self.path).load(), {})

    def test_corrupt_file_does_not_raise(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        self.assertEqual(HealthStore(self.path).load(), {})

    def test_save_failure_is_silent(self):
        blocker = os.path.join(self.tmp.name, "blocker")
        with open(blocker, "w", encoding="utf-8") as handle:
            handle.write("x")
        store = HealthStore(os.path.join(blocker, "sub", "domain_health.json"))
        store.save(candidates=[DomainHealth(domain="https://zlib.bz")], switches=[])  # 不应抛异常


if __name__ == "__main__":
    unittest.main()
