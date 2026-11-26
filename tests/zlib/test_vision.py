# -*- coding: utf-8 -*-
"""图片找书：离线视觉接口契约、图片预处理、书名解析、密钥保护与整合流程。

全部 HTTP 用 FakeSession 模拟；不访问 DeepSeek、中转站或 Z-Library。
"""
from __future__ import annotations

import base64
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from PIL import Image
from tkinter import ttk
import tkinter as tk

from tests.zlib import test_gui_smoke as gui_fixture
from tests.zlib.fake_http import FakeResponse, FakeSession
from zlib_dl import vision
from zlib_dl.models import Book, Settings
from zlib_dl.storage import AppPaths, ConfigManager, VISION_SECRET_FIELD
from zlib_dl.vision_secrets import split_key_for_save


SERVICE_KEY = "sk-vision-test-key-42"


def posted(call):
    """FakeSession 记录的是原始 bytes；测试里按 JSON 对象读取。"""
    data = call.data
    return json.loads(data.decode("utf-8")) if isinstance(data, (bytes, bytearray)) else data


def sample_image(path, *, size=(1600, 700), color=(120, 80, 40)):
    Image.new("RGB", size, color).save(path, format="JPEG")
    return path


def books_payload(*titles):
    return {"books": [{"title": title, "author": "", "confidence": "high"}
                      for title in titles]}


def chat_response(*titles):
    body = {"choices": [{"message": {"content": json.dumps(
        books_payload(*titles), ensure_ascii=False)}}]}
    return FakeResponse(200, json.dumps(body, ensure_ascii=False),
                        {"Content-Type": "application/json"})


def chat_message_response(content, **extra):
    """构造一条 message，可附加 reasoning_content / reasoning 等中转站字段。"""
    message = {"content": content}
    message.update(extra)
    return FakeResponse(200, json.dumps({"choices": [{"message": message}]},
                                       ensure_ascii=False),
                        {"Content-Type": "application/json"})


def fake_service(settings=None, *, session=None, key=SERVICE_KEY):
    settings = settings or Settings(vision_api_key=key)
    service = vision.BookVisionService(settings_provider=lambda: settings,
                                       api_key_provider=lambda: service.key,
                                       session_factory=lambda: session)
    service.key = key       # 模拟 ConfigManager：真实密钥不放在 Settings 里
    return service


class VisionUrlTest(unittest.TestCase):
    def test_deepseek_official_and_relay_urls(self):
        self.assertEqual(vision.validate_service_url("https://api.deepseek.com/"),
                         "https://api.deepseek.com")
        self.assertEqual(vision.chat_completions_url("https://api.deepseek.com"),
                         "https://api.deepseek.com/chat/completions")
        self.assertEqual(vision.chat_completions_url("https://relay.example/v1"),
                         "https://relay.example/v1/chat/completions")
        self.assertEqual(vision.chat_completions_url("https://relay.example/v1/chat/completions"),
                         "https://relay.example/v1/chat/completions")

    def test_rejects_plaintext_remote_credentials_and_bad_schemes(self):
        for bad in ("http://api.deepseek.com", "https://user:pass@example.com/v1",
                    "ftp://example.com", "https://example.com/v1?key=x", ""):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                vision.validate_service_url(bad)
        self.assertTrue(vision.validate_service_url("http://127.0.0.1:8080/v1"))
        self.assertTrue(vision.validate_service_url("http://192.168.1.8/v1"))

    def test_environment_overrides_and_deepseek_api_key(self):
        with mock.patch.dict(os.environ, {"ZLIB_VISION_BASE_URL": "https://relay.example/v1",
                                         "ZLIB_VISION_MODEL": "gpt-4o-mini",
                                         "DEEPSEEK_API_KEY": "env-key"}, clear=False):
            base, model, key = vision.resolve_credentials(Settings(), api_key="")
        self.assertEqual((base, model, key), ("https://relay.example/v1", "gpt-4o-mini", "env-key"))

    def test_default_json_mode_is_enabled_and_profiles_are_normalized(self):
        from zlib_dl.vision_profiles import default_profile, normalize_profiles
        self.assertTrue(Settings().vision_json_mode)
        self.assertTrue(default_profile()["vision_json_mode"])
        profiles, active = normalize_profiles(
            [{"name": "甲", "vision_json_mode": False},
             {"name": "乙", "vision_base_url": "javascript:alert(1)"}],
            active=99)
        self.assertEqual((len(profiles), active), (2, 1))
        self.assertFalse(profiles[0]["vision_json_mode"], "显式关闭必须保留")
        self.assertTrue(profiles[1]["vision_json_mode"], "坏配置回落到默认的开启状态")
        self.assertEqual(profiles[1]["vision_base_url"], vision.DEFAULT_BASE_URL)

    def test_settings_normalization_keeps_placeholder_and_clamps_numbers(self):
        data = Settings.from_dict({"vision_base_url": "javascript:alert(1)",
                                   "vision_model": " ",
                                   "vision_timeout": 99999,
                                   "vision_max_side": 1,
                                   "vision_api_key": "***"}).to_dict()
        self.assertEqual(data["vision_base_url"], vision.DEFAULT_BASE_URL)
        self.assertEqual(data["vision_model"], vision.DEFAULT_MODEL)
        self.assertEqual(data["vision_timeout"], 300.0)
        self.assertEqual(data["vision_max_side"], vision.MIN_SIDE)
        self.assertEqual(data["vision_api_key"], "***", "占位符不能在这里丢掉")


class VisionPayloadTest(unittest.TestCase):
    def test_messages_follow_official_vision_format(self):
        parts = [vision.ImagePart(b"\xff\xd8jpeg", "books.jpg · 左半")]
        messages = vision.build_messages(parts, extra_hint="只识别中间一排")
        self.assertEqual(messages[0]["role"], "system")
        content = messages[1]["content"]
        self.assertIn("只识别中间一排", content[0]["text"])
        image = next(part for part in content if part["type"] == "image_url")
        self.assertEqual(image["image_url"]["url"], "data:image/jpeg;base64," +
                         base64.b64encode(b"\xff\xd8jpeg").decode("ascii"))
        self.assertEqual(image["image_url"]["detail"], "high")
        payload = vision.build_payload("deepseek-flash", messages, json_mode=True)
        self.assertEqual(payload["model"], "deepseek-flash")
        self.assertFalse(payload["stream"])
        self.assertEqual(payload["response_format"], {"type": "json_object"})

    def test_parse_books_dedupes_and_discards_series_or_publisher_text(self):
        content = ('```json\n{"books":['
                   '{"title":"《美國最高法院》","confidence":"high"},'
                   '{"title":"美国最高法院","author":""},'
                   '{"title":"牛津通识读本","confidence":"low"},'
                   '{"title":"译林出版社","confidence":"high"},'
                   '{"title":"卡夫卡是谁","author":"[英] 戴维·洛奇"}]}\n```')
        books = vision.parse_books(content)
        self.assertEqual([book.title for book in books], ["美國最高法院", "卡夫卡是谁"])
        self.assertEqual(books[0].confidence, "high")
        self.assertIn("卡夫卡是谁 / [英] 戴维·洛奇", vision.books_as_text(books))
        with self.assertRaises(vision.VisionResponseError):
            vision.parse_books("模型只输出了说明，没有书")

    def test_parse_books_accepts_content_blocks_and_caps_batch(self):
        books = [{"title": "书%d" % index} for index in range(230)]
        content = [{"type": "text", "text": json.dumps({"books": books}, ensure_ascii=False)}]
        self.assertEqual(len(vision.parse_books(content)), vision.MAX_BOOKS)

    def test_parse_books_accepts_json_string_and_markdown_fences(self):
        """JSON 字符串、Markdown 代码块、前后说明文字、顶层数组都能解析。"""
        payload = json.dumps(books_payload("民主", "倦怠社会"), ensure_ascii=False)
        array = json.dumps(books_payload("民主", "倦怠社会")["books"], ensure_ascii=False)
        for content in (payload, "```json\n%s\n```" % payload,
                        "识别结果如下：\n%s\n以上为结果。" % payload, array):
            with self.subTest(content=content[:30]):
                self.assertEqual([book.title for book in vision.parse_books(content)],
                                 ["民主", "倦怠社会"])

    def test_parse_books_ignores_reasoning_and_uses_content(self):
        """WorkBuddy 响应：content 是有效 JSON，同时带 reasoning_content 思考文本。"""
        data = {"choices": [{"message": {
            "content": json.dumps(books_payload("大萧条与罗斯福新政"), ensure_ascii=False),
            "reasoning_content": "让我先观察书脊……（不是 JSON，也不应覆盖 content）"}}]}
        books = vision.BookVisionService._parse_response(data)
        self.assertEqual([book.title for book in books], ["大萧条与罗斯福新政"])

    def test_parse_response_falls_back_to_reasoning_content(self):
        """content 空/非 JSON 时，reasoning_content 里的结果仍要能读出来。"""
        payload = json.dumps(books_payload("银行学"), ensure_ascii=False)
        for content in ("", "模型没有输出"):
            data = {"choices": [{"message": {
                "content": content, "reasoning_content": "思考：\n%s" % payload}}]}
            with self.subTest(content=content):
                books = vision.BookVisionService._parse_response(data)
                self.assertEqual([book.title for book in books], ["银行学"])

    def test_parse_response_accepts_content_text_blocks_and_choice_text(self):
        payload = json.dumps(books_payload("卡夫卡是谁"), ensure_ascii=False)
        block = {"choices": [{"message": {"content": [
            {"type": "text", "text": "```json"},
            {"type": "text", "text": payload},
            {"type": "text", "text": "```"}]}}]}
        self.assertEqual([book.title for book in vision.BookVisionService._parse_response(block)],
                         ["卡夫卡是谁"])
        legacy = {"choices": [{"text": payload}]}
        self.assertEqual([book.title for book in vision.BookVisionService._parse_response(legacy)],
                         ["卡夫卡是谁"])

    def test_response_preview_never_contains_image_data_or_key(self):
        """脱敏日志预览不能含图片 base64 / Bearer 令牌 / API Key。"""
        sample = ("data:image/jpeg;base64," + "A" * 400 +
                  " authorization: Bearer " + SERVICE_KEY + " api_key=" + SERVICE_KEY)
        preview = vision._preview(sample)
        self.assertNotIn("A" * 80, preview)
        self.assertNotIn(SERVICE_KEY, preview)
        self.assertIn("[图片数据已隐藏]", preview)
        self.assertIn("[已隐藏]", preview)
        self.assertLessEqual(len(preview), vision.PREVIEW_LIMIT + 1)


class VisionImageTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)

    def test_wide_photo_is_split_and_downscaled_to_jpeg(self):
        path = sample_image(os.path.join(self._tmp.name, "shelf.jpg"), size=(5000, 2000))
        parts = vision.prepare_images([path], max_side=3000, split=True)
        self.assertEqual(len(parts), 2)
        self.assertIn("左半", parts[0].label)
        self.assertIn("右半", parts[1].label)
        for part in parts:
            with Image.open(io.BytesIO(part.jpeg)) as image:
                self.assertEqual(image.format, "JPEG")
                self.assertLessEqual(max(image.size), 3000)

    def test_rotation_and_no_split_when_disabled(self):
        path = sample_image(os.path.join(self._tmp.name, "tall.png"), size=(600, 1200))
        # PNG 也要能读；扩展名不决定实际格式
        parts = vision.prepare_images([path], rotate=90, max_side=1024, split=False)
        self.assertEqual(len(parts), 1)
        with Image.open(io.BytesIO(parts[0].jpeg)) as image:
            self.assertEqual(image.size, (1024, 512))

    def test_bad_image_is_reported_without_traceback_secrets(self):
        path = os.path.join(self._tmp.name, "broken.jpg")
        with open(path, "wb") as handle:
            handle.write(b"not an image")
        with self.assertRaises(vision.VisionError) as caught:
            vision.prepare_images([path])
        self.assertIn("无法读取图片", str(caught.exception))


class VisionServiceTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.path = sample_image(os.path.join(self._tmp.name, "shelf.jpg"), size=(800, 600))
        self.session = FakeSession()
        self.service = fake_service(session=self.session)

    def test_recognize_posts_base64_image_and_returns_books(self):
        self.session.add("POST", "/chat/completions", chat_response("民主", "大萧条与罗斯福新政"))
        books = self.service.recognize([self.path], extra_hint="只识别中间")
        self.assertEqual([book.title for book in books], ["民主", "大萧条与罗斯福新政"])
        self.assertEqual(len(self.session.calls), 1)
        call = self.session.calls[0]
        payload = posted(call)
        self.assertEqual(call.header("Authorization"), "Bearer " + SERVICE_KEY)
        self.assertEqual(payload["model"], "deepseek-flash")
        self.assertIn("data:image/jpeg;base64,", json.dumps(payload, ensure_ascii=False))
        self.assertIn("只识别中间", json.dumps(payload, ensure_ascii=False))
        self.assertEqual(self.session.proxies, {})
        # FakeSession.close() 是空实现；真实 requests.Session 在这里已关闭。

    def test_relay_config_proxy_and_json_mode_are_honored(self):
        settings = Settings(vision_base_url="https://relay.example/v1",
                            vision_model="vision-relay", vision_json_mode=True,
                            vision_use_proxy=True, proxy="http://127.0.0.1:7890")
        service = fake_service(settings=settings, session=self.session)
        self.session.add("POST", "/v1/chat/completions", chat_response("倦怠社会"))
        service.recognize([self.path])
        call = self.session.calls[0]
        payload = posted(call)
        self.assertEqual(call.url, "https://relay.example/v1/chat/completions")
        self.assertEqual(payload["model"], "vision-relay")
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertEqual(self.session.proxies["https"], "http://127.0.0.1:7890")

    def test_json_mode_400_retries_once_without_response_format(self):
        settings = Settings(vision_json_mode=True)
        service = fake_service(settings=settings, session=self.session)
        self.session.add("POST", "/chat/completions", [
            FakeResponse(400, json.dumps({"error": {"message": "response_format unsupported"}})),
            chat_response("银行学"),
        ])
        books = service.recognize([self.path])
        self.assertEqual([book.title for book in books], ["银行学"])
        self.assertEqual(len(self.session.calls), 2)
        self.assertIn("response_format", posted(self.session.calls[0]))
        self.assertNotIn("response_format", posted(self.session.calls[1]))

    def test_workbuddy_relay_response_with_reasoning_content(self):
        """WorkBuddy 中转：content 是有效 JSON，另有 reasoning_content。

        连接测试成功但识图报「不是 JSON」的回归：必须一次请求成功、不重试、
        DeepSeek 官方格式与中转站响应都能解析。
        """
        settings = Settings(vision_base_url="https://myworkbuddy.de5.net/v1",
                            vision_model="deepseek-v4.1-flash", vision_json_mode=True)
        service = fake_service(settings=settings, session=self.session)
        self.session.add("POST", "/v1/chat/completions", chat_message_response(
            json.dumps(books_payload("民主", "倦怠社会"), ensure_ascii=False),
            reasoning_content="先逐本观察书脊；第一本……"))
        books = service.recognize([self.path])
        self.assertEqual([book.title for book in books], ["民主", "倦怠社会"])
        self.assertEqual(len(self.session.calls), 1, "有效 content 不应触发兼容重试")
        payload = posted(self.session.calls[0])
        self.assertEqual(payload["model"], "deepseek-v4.1-flash")
        self.assertEqual(payload["max_tokens"], vision.DEFAULT_MAX_TOKENS)
        self.assertEqual(payload["response_format"], {"type": "json_object"})

    def test_markdown_fenced_relay_response_is_parsed_without_retry(self):
        settings = Settings(vision_base_url="https://relay.example/v1",
                            vision_model="deepseek-v4.1-flash")
        service = fake_service(settings=settings, session=self.session)
        payload = json.dumps(books_payload("银行学"), ensure_ascii=False)
        self.session.add("POST", "/v1/chat/completions", chat_message_response(
            "```json\n%s\n```" % payload, reasoning_content="分析中……"))
        self.assertEqual([book.title for book in service.recognize([self.path])], ["银行学"])
        self.assertEqual(len(self.session.calls), 1)

    def test_unparseable_response_retries_once_with_compatible_payload(self):
        """标准请求拿到非 JSON 文本：改用兼容请求重试一次并成功。"""
        settings = Settings(vision_base_url="https://relay.example/v1",
                            vision_model="deepseek-v4.1-flash", vision_json_mode=True)
        service = fake_service(settings=settings, session=self.session)
        self.session.add("POST", "/v1/chat/completions", [
            chat_message_response("抱歉，我无法处理该图片"),
            chat_message_response(json.dumps(books_payload("大萧条与罗斯福新政"),
                                             ensure_ascii=False),
                                  reasoning_content="推理过程……"),
        ])
        self.assertEqual([book.title for book in service.recognize([self.path])],
                         ["大萧条与罗斯福新政"])
        self.assertEqual(len(self.session.calls), 2)
        first, second = (posted(call) for call in self.session.calls)
        self.assertEqual(first["max_tokens"], vision.DEFAULT_MAX_TOKENS)
        self.assertIn("response_format", first)
        self.assertEqual(second["max_tokens"], vision.COMPAT_MAX_TOKENS)
        self.assertNotIn("response_format", second)
        images = [item for item in second["messages"][0]["content"]
                  if item.get("type") == "image_url"]
        self.assertTrue(images)
        self.assertTrue(all(set(item["image_url"]) == {"url"} for item in images),
                        "兼容请求不传 detail 等扩展字段")
        self.assertEqual(len(second["messages"]), 1)
        self.assertEqual(second["messages"][0]["role"], "user")

    def test_compatible_retry_failure_reports_which_fields_were_tried(self):
        service = fake_service(session=self.session)
        self.session.add("POST", "/chat/completions",
                         chat_message_response("仍然不是 JSON", reasoning_content="也不是"))
        with self.assertRaises(vision.VisionResponseError) as caught:
            service.recognize([self.path])
        self.assertIn("reasoning_content", str(caught.exception))
        self.assertEqual(len(self.session.calls), 2, "最多只重试一次")

    def test_empty_books_is_not_treated_as_parse_failure(self):
        """books=[] 是合法识别结果，不该再发一次兼容请求。"""
        service = fake_service(session=self.session)
        self.session.add("POST", "/chat/completions",
                         chat_response())   # {"books": []}
        with self.assertRaises(vision.VisionNoBooksError):
            service.recognize([self.path])
        self.assertEqual(len(self.session.calls), 1)

    def test_request_and_error_logs_are_redacted(self):
        """脱敏日志：不含 API Key、图片 base64、Authorization 头，能定位到失败环节。"""
        service = fake_service(session=self.session)
        self.session.add("POST", "/chat/completions",
                         FakeResponse(200, "not-json " + SERVICE_KEY + " " + "B" * 200))
        with self.assertLogs(vision.log, level="DEBUG") as captured:
            with self.assertRaises(vision.VisionResponseError):
                service.recognize([self.path])
        logged = "\n".join(captured.output)
        self.assertNotIn(SERVICE_KEY, logged)
        self.assertNotIn("B" * 80, logged)
        # 请求体里的整段 JPEG base64 不能进日志，Authorization 头也不能进日志。
        self.assertNotIn("data:image/jpeg;base64,", logged)
        self.assertNotIn("Bearer ", logged)
        for marker in ("AI 响应", "响应解析失败", "HTTP 200", "响应体不是 JSON"):
            self.assertIn(marker, logged)

    def test_compatible_retry_logs_redacted_response(self):
        """兼容重试路径也有脱敏日志，能看出「哪一步、哪些字段、响应长什么样」。"""
        service = fake_service(session=self.session)
        self.session.add("POST", "/chat/completions",
                         chat_message_response("思考文本，无 JSON",
                                               reasoning_content=SERVICE_KEY))
        with self.assertLogs(vision.log, level="DEBUG") as captured:
            with self.assertRaises(vision.VisionResponseError):
                service.recognize([self.path])
        logged = "\n".join(captured.output)
        self.assertNotIn(SERVICE_KEY, logged)
        self.assertNotIn("data:image/jpeg;base64,", logged)
        for marker in ("改用兼容请求重试", "已尝试字段", "content", "reasoning_content"):
            self.assertIn(marker, logged)

    def test_connection_stage_logs_redacted_error(self):
        """连接失败也有脱敏日志，不只响应阶段可定位。"""
        import requests
        def fail(url, **kwargs):
            raise requests.ConnectionError("connect to relay failed " + SERVICE_KEY)
        with mock.patch.object(self.session, "post", side_effect=fail):
            with self.assertLogs(vision.log, level="DEBUG") as captured:
                with self.assertRaises(vision.VisionError):
                    self.service.recognize([self.path])
        logged = "\n".join(captured.output)
        self.assertNotIn(SERVICE_KEY, logged)
        self.assertIn("连接阶段", logged)

    def test_http_errors_are_friendly_and_never_echo_the_key(self):
        for status, expected in ((401, "API Key"), (404, "/v1"), (429, "限流"), (500, "不可用")):
            with self.subTest(status=status):
                self.session.routes.clear()
                self.session.calls.clear()
                self.session.add("POST", "/chat/completions",
                                 FakeResponse(status, "authorization: Bearer %s" % SERVICE_KEY))
                with self.assertRaises(vision.VisionError) as caught:
                    self.service.recognize([self.path])
                self.assertIn(expected, str(caught.exception))
                self.assertNotIn(SERVICE_KEY, str(caught.exception))

    def test_missing_key_and_network_failures_are_clear(self):
        service = fake_service(session=self.session, key="")
        with self.assertRaises(vision.VisionConfigError):
            service.recognize([self.path])
        self.assertEqual(self.session.calls, [], "没密钥不能发起请求")

    def test_test_connection_uses_tiny_text_request(self):
        session = FakeSession()
        session.add("POST", "/chat/completions", FakeResponse(200, json.dumps({"choices": [
            {"message": {"content": "ok"}}]})))
        service = fake_service(session=session)
        self.assertIn("连接正常", service.test_connection())
        data = posted(session.calls[0])
        self.assertEqual(data["max_tokens"], 4)
        self.assertFalse(any("image_url" in str(item) for item in data["messages"]))


class VisionSecretTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.paths = AppPaths(root=self._tmp.name).ensure()

    def raw(self):
        import json
        with open(self.paths.settings_path, encoding="utf-8") as handle:
            return json.load(handle)

    def test_multiple_profiles_encrypt_independent_keys_and_switch(self):
        """两套配置分别加密保存密钥，切换后各自取回自己的 Key。"""
        import json
        from pathlib import Path
        manager = ConfigManager(self.paths)
        settings = manager.load()
        settings.vision_api_key = "{{KEY_MAIN}}"
        manager.save(settings)
        second = {"name": "中转站", "vision_base_url": "https://relay.example/v1",
                  "vision_model": "relay-vision", "vision_timeout": 60,
                  "vision_max_side": 2048, "vision_split": True,
                  "vision_use_proxy": False, "vision_json_mode": True,
                  "vision_auto_match": True, "key_blob": "", "has_key": False}
        manager.update(vision_profiles=[dict(settings.vision_profiles[0]), second],
                       vision_active_profile=1, vision_api_key="{{KEY_RELAY}}")
        raw = json.loads(Path(self.paths.settings_path).read_text(encoding="utf-8"))
        self.assertNotIn("{{KEY_MAIN}}", json.dumps(raw, ensure_ascii=False))
        self.assertNotIn("{{KEY_RELAY}}", json.dumps(raw, ensure_ascii=False))
        self.assertTrue(all(item["key_blob"] for item in raw["vision_profiles"]))
        fresh = ConfigManager(self.paths)
        self.assertEqual(fresh.vision_api_key(0), "{{KEY_MAIN}}")
        self.assertEqual(fresh.vision_api_key(1), "{{KEY_RELAY}}")

    def test_api_key_is_encrypted_and_never_written_in_plain_text(self):
        manager = ConfigManager(self.paths)
        settings = Settings(vision_base_url="https://relay.example/v1",
                            vision_api_key=SERVICE_KEY)
        manager.save(settings)
        raw = self.raw()
        self.assertEqual(raw["vision_api_key"], "***")
        self.assertTrue(raw[VISION_SECRET_FIELD])
        self.assertNotIn(SERVICE_KEY, json.dumps(raw, ensure_ascii=False))
        loaded = ConfigManager(self.paths)
        self.assertEqual(loaded.load().vision_api_key, "***")
        self.assertEqual(loaded.vision_api_key(), SERVICE_KEY)
        loaded.save(loaded.load())    # 普通设置保存不能抹掉密钥
        self.assertEqual(ConfigManager(self.paths).vision_api_key(), SERVICE_KEY)

    def test_clear_and_replace_key(self):
        manager = ConfigManager(self.paths)
        manager.save(Settings(vision_api_key=SERVICE_KEY))
        manager._vision_key_cleared = True
        manager.save(Settings())
        self.assertNotIn(VISION_SECRET_FIELD, self.raw())
        self.assertEqual(ConfigManager(self.paths).vision_api_key(), "")
        manager.save(Settings(vision_api_key="new-key"))
        self.assertEqual(ConfigManager(self.paths).vision_api_key(), "new-key")

    def test_encryption_failure_keeps_key_in_memory_only(self):
        with mock.patch("zlib_dl.vision_secrets.encode_api_key",
                        side_effect=OSError("DPAPI unavailable")):
            shown, blob, memory = split_key_for_save(SERVICE_KEY, "", "")
        self.assertEqual((shown, blob), ("", ""))
        self.assertEqual(memory, SERVICE_KEY)

    def test_backup_and_diagnostics_exclude_key(self):
        import zipfile
        from zlib_dl.data_tools import create_backup, diagnostic_summary
        from zlib_dl.context import AppContext
        context = AppContext(paths=self.paths, settings=Settings(vision_api_key=SERVICE_KEY),
                             enable_logging=False)
        self.addCleanup(context.close)
        backup = os.path.join(self._tmp.name, "backup.zip")
        create_backup(context, backup)
        with zipfile.ZipFile(backup) as archive:
            self.assertNotIn(SERVICE_KEY.encode(), b"".join(archive.read(name)
                                                            for name in archive.namelist()))
        self.assertNotIn(SERVICE_KEY, json.dumps(diagnostic_summary(context), ensure_ascii=False))


class VisionFlowTest(unittest.TestCase):
    """识别结果 → 逐条搜索 → 入队（复用 FakeSession，无任何真实联网）。"""

    def test_detected_titles_match_real_book_objects(self):
        from zlib_dl.title_match import match_titles, parse_title_list
        books = [Book(id="1", hash="a", title="民主", author="", extension="epub"),
                 Book(id="2", hash="b", title="银行学", author="", extension="pdf")]
        items = parse_title_list(vision.books_as_text([
            vision.DetectedBook(title="民主"), vision.DetectedBook(title="银行学")]))
        self.assertEqual(len(items), 2)
        calls = []

        def search(query):
            calls.append(query)
            return [book for book in books if book.title == query]

        results = match_titles(items, search, delay=0)
        self.assertEqual(calls, ["民主", "银行学"])
        self.assertEqual([result["status"] for result in results], ["found", "found"])
        self.assertEqual([result["book"].id for result in results], ["1", "2"])


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 Tk 图形环境")
class VisionGuiTest(unittest.TestCase):
    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump
    _wait_until = gui_fixture.GuiSmokeTest._wait_until

    def test_keep_add_merges_books_and_matches_only_new_titles(self):
        """继续添加：保留旧图片/旧结果，只识别新图片、只匹配新增书名。"""
        from PIL import Image
        from zlib_dl.models import Book, SearchPage
        from zlib_dl.title_match import normalize
        from zlib_dl.gui.vision_view import _vision_row_iid
        app = self.app
        app.show_page("vision")
        first = os.path.join(self._tmp.name, "first.jpg")
        second = os.path.join(self._tmp.name, "second.jpg")
        sample_image(first, size=(900, 500))
        sample_image(second, size=(900, 500), color=(30, 60, 90))
        app._vision_add_paths([first])
        with mock.patch.object(app.ctx.vision, "has_api_key", return_value=True), \
                mock.patch.object(app.ctx.vision, "recognize",
                                  return_value=[vision.DetectedBook(title="民主")]) as recognize, \
                mock.patch.object(app.ctx.search, "search", side_effect=lambda title, **kwargs: SearchPage(
                    books=[Book(id="1", hash="a", title=title, extension="epub")])) as search:
            app.vision_recognize()
            self.assertTrue(self._wait_until(lambda: app.vision_table.tree.set(
                _vision_row_iid(normalize("民主")), "result") == "一致"
                and not app._vision_state["running"], timeout=6))
            self.assertEqual(len(search.call_args_list), 1)
            with mock.patch.object(app, "_vision_ask_add_mode", return_value="keep") as ask:
                app._vision_add_paths([second], mode="keep")
                ask.assert_not_called()   # 决策在添加入口，公共函数只执行结果
            self.assertEqual(app.vision_add_var.get(), "继续添加图片…")
            self.assertEqual(len(app._vision_state["paths"]), 2)
            recognize.return_value = [vision.DetectedBook(title="银行学"),
                                      vision.DetectedBook(title="民主", confidence="low")]
            app.vision_recognize()
            self.assertTrue(self._wait_until(lambda: "银行学" in app.vision_text.get("1.0", "end"),
                                             timeout=6))
            self.assertEqual(app.vision_text.get("1.0", "end-1c").count("民主"), 1, "重复书名应去重")
            self.assertTrue(self._wait_until(lambda: app.vision_table.tree.set(
                _vision_row_iid(normalize("银行学")), "result") == "一致", timeout=6))
            self.assertEqual(app.vision_table.tree.set(_vision_row_iid(normalize("民主")), "result"), "一致",
                             "旧匹配结果必须保留")
            self.assertEqual([call.args[0] for call in search.call_args_list], ["民主", "银行学"])
            self.assertEqual(recognize.call_args_list[-1].args[0], [second])

    def test_clear_add_replaces_previous_images_titles_and_results(self):
        """继续添加选择清空：旧图片、书名和匹配表都不再保留。"""
        from zlib_dl.models import Book
        from zlib_dl.title_match import normalize
        from zlib_dl.gui.vision_view import _vision_row_iid
        app = self.app
        app.show_page("vision")
        first = os.path.join(self._tmp.name, "old.jpg")
        second = os.path.join(self._tmp.name, "new.jpg")
        sample_image(first, size=(800, 400))
        sample_image(second, size=(800, 400), color=(20, 90, 120))
        app._vision_add_paths([first])
        app._vision_show_books([vision.DetectedBook(title="民主")])
        old_iid = _vision_row_iid(normalize("民主"))
        app.vision_table.add(("民主", "一致", "民主", "", "", "EPUB", "", ""), iid=old_iid)
        app._vision_state["mapping"][old_iid] = Book(id="1", hash="a", title="民主", extension="epub")
        with mock.patch.object(app, "_vision_ask_add_mode", return_value="clear"), \
                mock.patch("tkinter.filedialog.askopenfilenames", return_value=(second,)):
            app.vision_choose_images()
        self.assertEqual(app._vision_state["paths"], [os.path.abspath(second)])
        self.assertEqual(app.vision_text.get("1.0", "end-1c"), "")
        self.assertEqual(app.vision_table.tree.get_children(), ())
        self.assertEqual(app._vision_state["recognized_paths"], [])
        self.assertEqual(app._vision_state["mapping"], {})
        self.assertEqual(app.vision_add_var.get(), "选择图片…")

    def test_recognition_is_saved_to_history_and_loads_back(self):
        """图片识别完成自动存历史；清空后能载回书名清单（没有照片也能看/匹配）。"""
        app = self.app
        app.show_page("vision")
        app.ctx.settings.vision_auto_match = False
        path = os.path.join(self._tmp.name, "shelf.jpg")
        sample_image(path, size=(900, 500))
        app._vision_add_paths([path])
        with mock.patch.object(app.ctx.vision, "has_api_key", return_value=True), \
                mock.patch.object(app.ctx.vision, "recognize",
                                  return_value=[vision.DetectedBook(title="民主", author="某人")]):
            app.vision_recognize()
            self.assertTrue(self._wait_until(lambda: "民主" in app.vision_text.get("1.0", "end"),
                                             timeout=6))
        records = app.ctx.db.recognition_history("image")
        self.assertEqual(len(records), 1, "识别完成要自动存一条历史")
        self.assertIn("shelf.jpg", records[0]["title"])
        # 匹配一次，验证结果表也会补写进同一条历史。
        from zlib_dl.models import Book, SearchPage
        with mock.patch.object(app.ctx.search, "search", return_value=SearchPage(books=[
                Book(id="7", hash="h", title="民主", author="某人", extension="epub")])):
            app.vision_start_match(incremental=True)
            self.assertTrue(self._wait_until(lambda: not app._vision_state["running"], timeout=6))
            self._pump(0.2)
        self.assertEqual(len(app.ctx.db.recognition_history("image")), 1, "补写不应新增记录")
        record = app.ctx.db.load_recognition(records[0]["id"])
        self.assertEqual(len(record["payload"].get("images") or ()), 1, "照片副本要一起存")
        self.assertEqual(len(record["payload"].get("rows") or ()), 1, "匹配结果要一起存")
        app.vision_clear(confirmed=True)
        self.assertEqual(app._vision_state["detected"], [])
        self.assertEqual(app._vision_state["paths"], [])
        app._vision_load_history(record)
        text = app.vision_text.get("1.0", "end")
        self.assertIn("民主 / 某人", text)
        self.assertEqual(len(app._vision_state["paths"]), 1, "照片要随历史一起恢复")
        restored_photo = app._vision_state["paths"][0]
        self.assertTrue(os.path.isfile(restored_photo), "恢复的照片副本应落盘")
        self.assertIn("recognition", restored_photo)
        iid = app.vision_table.tree.get_children()[0]
        self.assertEqual(app.vision_table.tree.set(iid, "result"), "一致")
        self.assertEqual(app.vision_table.tree.set(iid, "title"), "民主")
        self.assertIn(iid, app.vision_table.tree.selection(), "勾选状态要恢复")
        self.assertTrue(app._vision_state["mapping"].get(iid), "书目要能重新入队")
        dialog = app.vision_open_history()
        self.assertTrue(dialog.winfo_exists())
        dialog.destroy()

    def test_history_with_expired_photo_copies_restores_titles_only(self):
        """照片副本过期（超过最近 20 条）时只恢复书名，不再假装有「图片 1」分组。"""
        app = self.app
        app.show_page("vision")
        record_id = app.ctx.db.save_recognition(
            "image", [vision.DetectedBook(title="民主", author="某人")], title="1 张照片",
            payload={"images": [{"index": 0, "name": "a.jpg", "file": "missing-token/0.jpg",
                                 "books": [{"title": "民主", "author": "某人"}]}],
                     "photos": 1,
                     "text": "── 图片 1：1 本 ──" + chr(10) + "民主 / 某人", "rows": []})
        record = app.ctx.db.load_recognition(record_id)
        app._vision_load_history(record)
        text = app.vision_text.get("1.0", "end")
        self.assertIn("民主 / 某人", text)
        self.assertNotIn("图片 1", text)
        self.assertIn("副本已过期", app.vision_status_var.get())

    def test_history_dialog_previews_photos_and_remembers_geometry(self):
        """识别历史窗口：图片模式要显示照片缩略图；窗口尺寸位置要记住。"""
        from PIL import Image
        from zlib_dl.recognition_store import save_images
        app = self.app
        self.root.deiconify()
        self.root.geometry("1200x820")
        self._pump(0.4)
        source = os.path.join(self._tmp.name, "shelf.jpg")
        Image.new("RGB", (640, 420), (10, 20, 30)).save(source)
        entries = save_images(app.ctx.paths, "tokshot", [source])
        app.ctx.db.save_recognition(
            "image", [vision.DetectedBook(title="民主")], title="1 张照片：shelf.jpg",
            payload={"token": "tokshot", "photos": 1,
                     "images": [{"index": 0, "name": "shelf.jpg", "file": entries[0]["file"],
                                 "books": [{"title": "民主"}]}], "rows": []})
        dialog = app.vision_open_history()
        self._pump(0.8)

        def walk(widget):
            for child in widget.winfo_children():
                yield child
                yield from walk(child)

        texts = []
        for widget in walk(dialog):
            try:
                texts.append(str(widget.cget("text")))
            except Exception:  # noqa: BLE001 - 不是带 text 的控件
                continue
        joined = chr(10).join(texts)
        self.assertIn("照片预览（1 张）", joined)
        self.assertIn("shelf.jpg", joined, "照片缩略图下方显示原文件名")

        # 窗口尺寸 / 位置记忆：改尺寸后关闭，再打开应还原
        dialog.geometry("720x500+70+60")
        self._pump(0.4)
        dialog.destroy()
        self._pump(0.2)
        saved = app.ctx.settings.recognition_history_image_geometry
        self.assertIn("720x500", saved)
        again = app.vision_open_history()
        self._pump(0.4)
        self.assertIn("720x500", again.geometry())
        again.destroy()

    def test_clipboard_add_asks_keep_or_clear_and_preserves_choice(self):
        """剪贴板继续添加走同一个询问：取消不改数据，保留时自动识别新图。"""
        from PIL import Image
        from zlib_dl.models import Book, SearchPage
        app = self.app
        app.show_page("vision")
        first = os.path.join(self._tmp.name, "clip-first.jpg")
        sample_image(first, size=(800, 400))
        app._vision_add_paths([first])
        app._vision_show_books([vision.DetectedBook(title="民主")])
        photo = Image.new("RGB", (300, 200), (200, 100, 50))
        with mock.patch.object(app, "_vision_ask_add_mode", return_value="cancel") as ask:
            app.vision_paste_image(image=photo)
            ask.assert_called_once()
        self.assertEqual(len(app._vision_state["paths"]), 1)
        self.assertIn("民主", app.vision_text.get("1.0", "end"))
        with mock.patch.object(app, "_vision_ask_add_mode", return_value="keep"), \
                mock.patch.object(app.ctx.vision, "has_api_key", return_value=True), \
                mock.patch.object(app.ctx.vision, "recognize",
                                  return_value=[vision.DetectedBook(title="哈贝马斯")]) as recognize, \
                mock.patch.object(app.ctx.search, "search", side_effect=lambda title, **kwargs: SearchPage(
                    books=[Book(id="2", hash="b", title=title, extension="epub")])):
            app.vision_paste_image(image=photo, auto_recognize=True)
            self.assertTrue(self._wait_until(lambda: "哈贝马斯" in app.vision_text.get("1.0", "end"),
                                             timeout=6))
        self.assertEqual(len(app._vision_state["paths"]), 2)
        self.assertIn("民主", app.vision_text.get("1.0", "end"))
        self.assertEqual(app._vision_state["recognized_paths"],
                         [app._vision_state["paths"][0], app._vision_state["paths"][-1]])
        self.assertIn(app._vision_state["paths"][-1], recognize.call_args.args[0])

    def test_ctrl_v_image_uses_shared_vision_paste_flow(self):
        """主窗口 Ctrl+V 粘贴图片时不再绕过询问，交给图片页统一处理。"""
        from PIL import Image
        app = self.app
        image = Image.new("RGB", (50, 40), (10, 20, 30))
        with mock.patch("zlib_dl.vision.clipboard_image", return_value=image), \
                mock.patch.object(app, "vision_paste_image") as paste, \
                mock.patch.object(app, "import_title_list") as titles:
            self.assertEqual(app.smart_paste(), "break")
            paste.assert_called_once()
            self.assertIs(paste.call_args.kwargs["image"], image)
            self.assertTrue(paste.call_args.kwargs["auto_recognize"])
            titles.assert_not_called()
        self.assertEqual(app.current_page, "vision")

    def test_add_mode_dialog_buttons_return_explicit_choice(self):
        """真实弹窗三条路径：保留、清空、取消（含 Esc 取消）。"""
        app = self.app
        app.show_page("vision")

        def choose(button_text):
            def click(dialog):
                pending = [dialog]
                buttons = []
                while pending:
                    widget = pending.pop()
                    if isinstance(widget, ttk.Button):
                        buttons.append(widget)
                    pending.extend(widget.winfo_children())
                button = next(button for button in buttons if str(button.cget("text")) == button_text)
                button.invoke()
            return click

        for label, expected in (("保留并继续添加", "keep"),
                                ("清空已识别，只用新图片", "clear"),
                                ("取消本次添加", "cancel")):
            with self.subTest(label=label):
                with mock.patch.object(app.root, "wait_window", side_effect=choose(label)):
                    self.assertEqual(app._vision_ask_add_mode("测试"), expected)
        with mock.patch.object(app.root, "wait_window",
                               side_effect=lambda dialog: dialog.destroy()):
            self.assertEqual(app._vision_ask_add_mode("测试"), "cancel")

    def test_reveal_api_key_shows_plaintext_and_hides_again(self):
        """勾选「显示 API Key」显示真实密钥，取消勾选恢复 ***，明文不落盘。"""
        app = self.app
        app.show_page("settings")
        key = "{{KEY_VISIBLE}}"
        app.setting_vision_api_key.set(key)
        app.save_settings(on_saved=None)
        self._pump(0.3)
        self.assertEqual(app.ctx.config_manager.vision_api_key(), key)
        self.assertEqual(app.setting_vision_api_key.get(), "***")
        self.assertEqual(str(app._vision_key_control.cget("show")), "*")
        app._vision_reveal_var.set(True)
        app.toggle_vision_key_reveal()
        self.assertEqual(app.setting_vision_api_key.get(), key)
        self.assertEqual(str(app._vision_key_control.cget("show")), "")
        self.assertEqual(str(app._vision_key_control.get()), key)
        app._vision_reveal_var.set(False)
        app.toggle_vision_key_reveal()
        self.assertEqual(app.setting_vision_api_key.get(), "***")
        self.assertEqual(str(app._vision_key_control.cget("show")), "*")
        raw = json.dumps(app.ctx.config_manager.load().to_dict(), ensure_ascii=False)
        self.assertNotIn(key, raw)

    def test_ai_test_button_is_in_bottom_action_bar(self):
        """「测试 AI 连接」移到窗口底部与保存设置同一行的固定操作栏。"""
        app = self.app
        app.show_page("settings")
        self._pump(0.1)
        button = getattr(app, "vision_test_button", None)
        self.assertIsNotNone(button)
        self.assertEqual(str(button.cget("text")), "测试 AI 连接")
        self.assertIs(button.master, app.settings_save_button.master)
        self.assertEqual(str(app.settings_save_button.master.winfo_manager()), "pack")

    def test_ai_profiles_can_be_saved_switched_and_deleted_from_ui(self):
        """设置页另存/切换/删除；切换时表单与当前 Key 一起换。"""
        app = self.app
        app.show_page("settings")
        app.setting_vision_api_key.set("{{KEY_MAIN}}")
        app.save_settings(on_saved=None)
        self._pump(0.3)
        with mock.patch("tkinter.simpledialog.askstring", return_value="中转站"):
            app.save_vision_profile_as()
        self._pump(0.2)
        self.assertEqual(len(app.ctx.settings.vision_profiles), 2)
        app.setting_vision_api_key.set("{{KEY_RELAY}}")
        app.save_settings(on_saved=None)
        self._pump(0.3)
        self.assertEqual(app.ctx.config_manager.vision_api_key(1), "{{KEY_RELAY}}")
        app.setting_vision_profile_var.set("DeepSeek 官方")
        app.switch_vision_profile()
        self._pump(0.2)
        self.assertEqual(app.ctx.settings.vision_profile_name, "DeepSeek 官方")
        self.assertEqual(app.ctx.config_manager.vision_api_key(), "{{KEY_MAIN}}")
        self.assertEqual(app.setting_vision_api_key.get(), "***")
        app.setting_vision_profile_var.set("中转站")
        app.switch_vision_profile()
        self._pump(0.2)
        self.assertEqual(app.ctx.config_manager.vision_api_key(), "{{KEY_RELAY}}")
        # 图片找书页的快捷下拉框也同步列出两套配置
        self.assertEqual(len(app.vision_profile_combo.cget("values")), 2)
        with mock.patch("tkinter.messagebox.askyesno", return_value=True):
            app.delete_vision_profile()
        self._pump(0.2)
        self.assertEqual(len(app.ctx.settings.vision_profiles), 1)
        self.assertEqual(app.ctx.settings.vision_profile_name, "DeepSeek 官方")

    def test_resizable_panes_and_click_zoom_are_wired(self):
        """左右/上下分栏可调整；多图缩略图同时显示，点击放大窗口支持滚轮缩放。"""
        app = self.app
        app.show_page("vision")
        self._pump(0.2)
        self.assertEqual(str(app.vision_body_panes.cget("orient")), "horizontal")
        self.assertEqual(str(app.vision_right_panes.cget("orient")), "vertical")
        self.assertEqual(len(app.vision_right_panes.panes()), 2)
        with mock.patch.object(app.vision_body_panes, "sashpos", return_value=360), \
                mock.patch.object(app.vision_right_panes, "sashpos", return_value=300), \
                mock.patch.object(app.vision_right_panes, "winfo_height", return_value=600):
            app._vision_save_panes()
        self.assertEqual(app.ctx.settings.vision_preview_width, 360)
        self.assertAlmostEqual(app.ctx.settings.vision_top_ratio, 0.5, places=2)
        preview = app._vision_state["preview"]
        first = os.path.join(self._tmp.name, "p1.jpg")
        second = os.path.join(self._tmp.name, "p2.jpg")
        sample_image(first, size=(800, 500))
        sample_image(second, size=(800, 500), color=(30, 60, 90))
        app._vision_add_paths([first, second])
        self.assertTrue(self._wait_until(lambda: len(preview._tiles) == 2, timeout=5))
        self.assertEqual(len(preview._tiles), 2, "多张图片要同时出现在预览窗口")
        # 点击第二张缩略图的中心：应放大那一张，而不是轮换到下一张。
        x1, y1, x2, y2 = preview._tiles[1][2]
        with mock.patch.object(preview, "open", return_value="break") as opened:
            preview.click_at(mock.Mock(x=(x1+x2)//2, y=(y1+y2)//2))
        self.assertEqual(opened.call_args.args[0], second)
        from PIL import Image
        preview.source = Image.new("RGB", (640, 480), (80, 120, 160))
        preview.path = first
        preview._base_scale = 1.0
        preview.window = mock.Mock()
        preview.window.winfo_exists.return_value = True
        with mock.patch.object(preview, "_render") as render:
            before = preview.scale
            preview.zoom(direction=1)
            self.assertGreater(preview.scale, before)
            preview.zoom(direction=-1)
            self.assertAlmostEqual(preview.scale, before, places=5)
            self.assertEqual(render.call_count, 2)
            preview.hide()
        self.assertIsNone(preview.window)

    def test_all_thumbnails_are_visible_and_click_targets_are_distinct(self):
        """多张图各自有独立缩略图位置，点击不同位置命中不同图片。"""
        app = self.app
        app.show_page("vision")
        paths = [os.path.join(self._tmp.name, "multi%d.jpg" % n) for n in range(4)]
        for n, path in enumerate(paths):
            sample_image(path, size=(700, 450), color=(20 + n * 30, 60, 90))
        app._vision_add_paths(paths)
        preview = app._vision_state["preview"]
        self.assertTrue(self._wait_until(lambda: len(preview._tiles) == 4, timeout=5))
        boxes = [tile[2] for tile in preview._tiles]
        self.assertEqual(len(set(boxes)), 4)
        for index, box in enumerate(boxes):
            x1, y1, x2, y2 = box
            with mock.patch.object(preview, "open", return_value="break") as opened:
                preview.click_at(mock.Mock(x=(x1+x2)//2, y=(y1+y2)//2))
            self.assertEqual(opened.call_args.args[0], paths[index])
        # 缩略图在后台线程解码、主线程回贴：等它贴上再断言（直接断言偶发失败）
        self.assertTrue(self._wait_until(lambda: len(app._vision_state["photo"]) > 0, timeout=5),
                        "缩略图引用要被持有")

    def test_resize_keeps_all_thumbnails_visible(self):
        """调整窗口 / 预览宽度后缩略图不会消失（解码缓存 + 重画，不再清空后漏贴）。"""
        app = self.app
        app.show_page("vision")
        paths = [os.path.join(self._tmp.name, "resize%d.jpg" % n) for n in range(3)]
        for n, path in enumerate(paths):
            sample_image(path, size=(700, 450), color=(20 + n * 30, 60, 90))
        app._vision_add_paths(paths)
        preview = app._vision_state["preview"]
        self.assertTrue(self._wait_until(lambda: len(preview._sources) == 3, timeout=5))
        canvas = app.vision_preview_canvas
        before = len(canvas.find_withtag("thumb"))
        self.assertGreaterEqual(before, 3)
        canvas.configure(width=420)
        canvas.event_generate("<Configure>", width=420, height=300)
        self._pump(0.2)
        self.assertTrue(self._wait_until(lambda: len(preview._tiles) == 3, timeout=3))
        self.assertGreaterEqual(len(canvas.find_withtag("thumb")), before)
        self.assertEqual(len(preview._thumbs), 3)
        self.assertEqual(len(preview._sources), 3, "resize 不应重复解码或丢缓存")

    def test_single_and_multiple_images_can_be_deleted(self):
        """一张 / 多张图片都能删除某张，且只清掉属于它的结果。"""
        app = self.app
        app.show_page("vision")
        first = os.path.join(self._tmp.name, "del1.jpg")
        second = os.path.join(self._tmp.name, "del2.jpg")
        sample_image(first, size=(700, 450))
        sample_image(second, size=(700, 450), color=(30, 60, 90))
        app._vision_add_paths([first])
        app._vision_show_books([vision.DetectedBook(title="民主")])
        with mock.patch("tkinter.messagebox.askyesno", return_value=True):
            app._vision_delete_image(first)
        self.assertEqual(app._vision_state["paths"], [], "单张也能删除")
        self.assertEqual(app.vision_text.get("1.0", "end-1c").strip(), "")
        app._vision_add_paths([first, second])
        app._vision_state["results"] = {first: [vision.DetectedBook(title="民主")],
                                        second: [vision.DetectedBook(title="银行学")]}
        app._vision_state["detected"] = [vision.DetectedBook(title="民主"),
                                         vision.DetectedBook(title="银行学")]
        app._vision_rebuild_text(keep_manual=False)
        with mock.patch("tkinter.messagebox.askyesno", return_value=True):
            app._vision_delete_image(first)
        self.assertEqual(app._vision_state["paths"], [second])
        self.assertNotIn("民主", app.vision_text.get("1.0", "end-1c"))
        self.assertIn("银行学", app.vision_text.get("1.0", "end-1c"))
        self.assertEqual([b.title for b in app._vision_state["detected"]], ["银行学"])

    def test_only_checked_images_are_recognized(self):
        """多张时可只勾选一张 / 几张送 AI，取消勾选的不发生请求。"""
        app = self.app
        app.show_page("vision")
        paths = [os.path.join(self._tmp.name, "pick%d.jpg" % n) for n in range(3)]
        for n, path in enumerate(paths):
            sample_image(path, size=(700, 450), color=(20 + n * 30, 60, 90))
        app._vision_add_paths(paths)
        app._vision_bulk_recognition(False)
        self.assertEqual(len(app._vision_state["excluded"]), 3)
        app._vision_toggle_recognition(paths[0])
        app._vision_toggle_recognition(paths[2])
        self.assertEqual(app._vision_state["excluded"], {paths[1]})
        with mock.patch.object(app.ctx.vision, "has_api_key", return_value=True), \
                mock.patch.object(app.ctx.vision, "recognize",
                                  side_effect=lambda paths, **kw: [
                                      vision.DetectedBook(title="书-" + os.path.basename(paths[0]))]) as rec, \
                mock.patch.object(app.ctx.search, "search",
                                  side_effect=lambda title, **kw: SearchPage(books=[])):
            app.vision_recognize()
            self.assertTrue(self._wait_until(lambda: not app._vision_state["running"], timeout=6))
            self._pump(0.2)
        sent = [call.args[0][0] for call in rec.call_args_list]
        self.assertEqual(sent, [paths[0], paths[2]], "逐张识别，跳过未勾选的照片")
        self.assertNotIn(paths[1], app._vision_state["results"])

    def test_results_are_grouped_and_colored_per_image(self):
        """多图结果用分隔线 + 每张独立颜色区分，点击缩略图聚焦对应颜色。"""
        app = self.app
        app.show_page("vision")
        paths = [os.path.join(self._tmp.name, "group%d.jpg" % n) for n in range(2)]
        for n, path in enumerate(paths):
            sample_image(path, size=(700, 450), color=(20 + n * 30, 60, 90))
        app._vision_add_paths(paths)
        app._vision_state["results"] = {
            paths[0]: [vision.DetectedBook(title="民主")],
            paths[1]: [vision.DetectedBook(title="银行学")]}
        app._vision_state["detected"] = [vision.DetectedBook(title="民主"),
                                         vision.DetectedBook(title="银行学")]
        app._vision_state["recognized_paths"] = list(paths)
        app._vision_rebuild_text(keep_manual=False)
        self._pump(0.1)
        text = app.vision_text
        shown = text.get("1.0", "end-1c")
        self.assertIn("── 图片 1", shown)
        self.assertIn("── 图片 2", shown)
        color1, tint1 = app._vision_image_palette(paths[0])
        color2, _tint2 = app._vision_image_palette(paths[1])
        self.assertNotEqual(color1, color2)
        self.assertEqual(text.tag_cget(app._vision_tag(paths[0]), "foreground"), color1)
        self.assertEqual(text.tag_cget(app._vision_tag(paths[1]), "foreground"), color2)
        self.assertEqual(text.tag_cget(app._vision_tag(paths[0], focus=True), "background"), tint1)
        app._vision_focus_image(paths[1])
        focus_tag = app._vision_tag(paths[1], focus=True)
        ranges = text.tag_ranges(focus_tag)
        self.assertTrue(ranges, "聚焦照片的识别结果应有区别颜色/高亮")
        self.assertTrue(str(text.get(ranges[0], ranges[1])).strip())

    def test_result_table_rows_are_tagged_by_source_image(self):
        """结果表每一行记录来源照片并据此着色；聚焦时换成醒目样式。"""
        app = self.app
        app.show_page("vision")
        paths = [os.path.join(self._tmp.name, "row%d.jpg" % n) for n in range(2)]
        for path in paths:
            sample_image(path, size=(700, 450))
        app._vision_add_paths(paths)
        app._vision_state["results"] = {
            paths[0]: [vision.DetectedBook(title="民主")],
            paths[1]: [vision.DetectedBook(title="银行学")]}
        app._vision_state["detected"] = [vision.DetectedBook(title="民主"),
                                         vision.DetectedBook(title="银行学")]
        app._vision_state["book_sources"] = {"民主": paths[0], "银行学": paths[1]}
        app._vision_rebuild_text(keep_manual=False)
        with mock.patch.object(app.ctx.search, "search",
                               side_effect=lambda title, **kw: SearchPage(books=[])):
            app.vision_start_match()
            self.assertTrue(self._wait_until(lambda: not app._vision_state["running"], timeout=8))
        tree = app.vision_table.tree
        sources = app._vision_state["row_sources"]
        self.assertEqual(set(sources.values()), set(paths))
        for iid, path in sources.items():
            self.assertIn(app._vision_tag(path), tree.item(iid, "tags"))
        app._vision_focus_image(paths[0])
        for iid, path in sources.items():
            tags = tree.item(iid, "tags")
            self.assertIn(app._vision_tag(path, focus=path == paths[0]), tags)

    def test_manually_edited_book_list_still_drives_matching(self):
        """分组标题不参与匹配；清单里手工增删 / 修正的书名仍被采用。"""
        app = self.app
        app.show_page("vision")
        paths = [os.path.join(self._tmp.name, "edit%d.jpg" % n) for n in range(2)]
        for n, path in enumerate(paths):
            sample_image(path, size=(700, 450), color=(20 + n * 30, 60, 90))
        app._vision_add_paths(paths)
        app._vision_state["results"] = {
            paths[0]: [vision.DetectedBook(title="民主")],
            paths[1]: [vision.DetectedBook(title="银行学")]}
        app._vision_state["detected"] = [vision.DetectedBook(title="民主"),
                                         vision.DetectedBook(title="银行学")]
        app._vision_rebuild_text(keep_manual=False)
        self.assertIn("── 图片 1", app.vision_text.get("1.0", "end"))
        self.assertNotIn("图片", app._vision_book_text(), "分组标题不能进入检索/复制")
        app.vision_text.insert("end", "\n手工补充的书")
        with mock.patch.object(app.ctx.search, "search",
                               side_effect=lambda title, **kw: SearchPage(books=[])) as search:
            app.vision_start_match()
            self.assertTrue(self._wait_until(lambda: not app._vision_state["running"], timeout=8))
        titles = [call.args[0] for call in search.call_args_list]
        self.assertIn("手工补充的书", titles)
        self.assertNotIn("── 图片 1", titles)

    def test_thumbnail_check_delete_and_focus_hitboxes_work(self):
        """缩略图左上角勾选、右上角删除、主体聚焦/放大三个热区互不遮挡。"""
        app = self.app
        app.show_page("vision")
        paths = [os.path.join(self._tmp.name, "hit%d.jpg" % n) for n in range(2)]
        for n, path in enumerate(paths):
            sample_image(path, size=(700, 450), color=(20 + n * 30, 60, 90))
        app._vision_add_paths(paths)
        pv = app._vision_state["preview"]
        self.assertTrue(self._wait_until(lambda: len(pv._sources) == 2, timeout=5))

        def center(kind, path=None):
            box = next(b for b, k, p in pv._hits if k == kind and (path is None or p == path))
            return (box[0] + box[2]) // 2, (box[1] + box[3]) // 2

        x, y = center("check", paths[1])
        pv.click_at(mock.Mock(x=x, y=y))
        self.assertIn(paths[1], app._vision_state["excluded"])
        x, y = center("delete", paths[0])
        with mock.patch("tkinter.messagebox.askyesno", return_value=True):
            pv.click_at(mock.Mock(x=x, y=y))
        self.assertEqual(app._vision_state["paths"], [paths[1]])
        x, y = center("body")
        with mock.patch.object(pv, "open", return_value="break") as opened:
            pv.click_at(mock.Mock(x=x, y=y))
        self.assertTrue(app._vision_state["focus_path"])
        self.assertTrue(opened.called)

    def test_popup_wheel_changes_rendered_image_size(self):
        """滚轮缩放必须真正改变位图尺寸；点弹出窗口外自动关闭。"""
        from PIL import Image
        app = self.app
        app.show_page("vision")
        preview = app._vision_state["preview"]
        preview.source = Image.new("RGB", (640, 480), (80, 120, 160))
        preview.window = mock.Mock()
        preview.window.winfo_exists.return_value = True
        preview._base_scale = 1.0
        preview.scale = 1.0
        sizes = []

        def fake_render(*args, **kwargs):
            sizes.append(preview.scale)

        with mock.patch.object(preview, "_render", side_effect=fake_render):
            preview.zoom(direction=1)
            preview.zoom(direction=1)
            preview.zoom(direction=-1)
        self.assertEqual(len(sizes), 3)
        self.assertGreater(sizes[1], sizes[0])
        self.assertAlmostEqual(sizes[2], sizes[0], places=5)
        # 真正生成位图的路径：不同倍率生成不同尺寸的 PhotoImage。
        root = app.root
        win = tk.Toplevel(root)
        canvas = tk.Canvas(win, width=400, height=300)
        canvas.pack()
        win.geometry("500x400")
        win.update_idletasks()
        app.root.update()
        preview.window = win
        preview.image_canvas = canvas
        preview._rendered_key = None
        preview._base_scale = 0.0
        preview.scale = 1.0
        preview._render(force=True)
        first = (preview.photo.width(), preview.photo.height())
        preview.scale = 1.5
        preview._render()
        second = (preview.photo.width(), preview.photo.height())
        self.assertGreater(second[0], first[0], "滚轮放大后位图必须真的变大")
        self.assertGreater(second[1], first[1])
        # 模拟点击主窗口其它位置 → 弹出窗口关闭。
        preview._install_outside_click()
        outside = mock.Mock()
        outside.winfo_toplevel.return_value = root
        preview._outside_click(outside)
        self.assertIsNone(preview.window)
        win.destroy()

    def test_book_list_is_table_with_number_title_author_status(self):
        """红框里的清单改为表格：序号、书名、作者、匹配结果、来源照片。"""
        app = self.app
        app.show_page("vision")
        table = app.vision_book_table
        headings = [table.tree.heading(c, "text") for c in table.tree["columns"]]
        self.assertEqual(headings, ["序号", "书名", "作者", "匹配结果", "来源照片"])
        paths = [os.path.join(self._tmp.name, "tbl%d.jpg" % n) for n in range(2)]
        for n, path in enumerate(paths):
            sample_image(path, size=(700, 450), color=(20 + n * 30, 60, 90))
        app._vision_add_paths(paths)
        app._vision_state["results"] = {
            paths[0]: [vision.DetectedBook(title="民主", author="张三")],
            paths[1]: [vision.DetectedBook(title="银行学")]}
        app._vision_state["detected"] = [vision.DetectedBook(title="民主", author="张三"),
                                         vision.DetectedBook(title="银行学")]
        app._vision_state["book_sources"] = {"民主": paths[0], "银行学": paths[1]}
        app._vision_rebuild_text(keep_manual=False)
        rows = [table.tree.item(iid, "values") for iid in table.tree.get_children()]
        self.assertTrue(any(r[1] == "民主" and r[2] == "张三" and r[0] == "1" for r in rows))
        self.assertTrue(any(r[1] == "银行学" and r[0] == "2" for r in rows))
        self.assertTrue(any("图片" in r[4] for r in rows))
        # 每行都能通过表格复制书名。
        self.assertTrue(any(r[1] == "民主" for r in rows))
        menu = table.menu
        iid = next(i for i in table.tree.get_children()
                   if table.tree.item(i, "values")[1] == "民主")
        with mock.patch.object(menu, "tk_popup"), mock.patch.object(app.root, "clipboard_clear"):
            table._context(mock.Mock(x=10, y=10, x_root=10, y_root=10))
        labels = [menu.entrycget(i, "label") for i in range(menu.index("end") + 1)
                  if menu.type(i) != "separator"]
        self.assertIn("复制书名", labels)
        self.assertIn("复制整行", labels)
        self.assertIn("打开豆瓣链接", labels)
        with mock.patch.object(app, "open_douban_page") as douban:
            table._copy("\n".join(table._titles(iid)), "书名")
            # 直接验证菜单命令：复制书名命令可用且写入剪贴板。
            with mock.patch.object(app.root, "clipboard_append") as clip:
                table._copy("民主", "书名")
                clip.assert_called_once_with("民主")
            douban.assert_not_called()

    def test_unmatched_result_rows_have_copy_and_douban_menu(self):
        """没有匹配结果的书名也能右键复制书名 / 打开豆瓣 / 按书名搜索。"""
        app = self.app
        app.show_page("vision")
        iid = "v-missing"
        app.vision_table.add(("照片书名 / 作者", "未找到", "", "", "", "", "", "",
                              "没有书名相近的结果"), iid=iid)
        menu = app.vision_table.tree
        event = mock.Mock(x=10, y=10, x_root=30, y_root=30, type="3")
        with mock.patch.object(menu, "identify_region", return_value="cell"), \
                mock.patch.object(menu, "identify_row", return_value=iid), \
                mock.patch("tkinter.Menu.tk_popup"):
            result = app._vision_result_context(event)
        self.assertEqual(result, "break")
        labels = [app.vision_table.vision_menu.entrycget(i, "label")
                  for i in range(app.vision_table.vision_menu.index("end") + 1)
                  if app.vision_table.vision_menu.type(i) != "separator"]
        self.assertIn("复制书名", labels)
        self.assertIn("打开豆瓣链接", labels)
        self.assertIn("按书名搜索", labels)

    def test_clear_asks_confirmation_and_can_restore(self):
        """点「清空」先确认；取消不清空，确认后可通过撤销 / 恢复清空按钮还原。"""
        app = self.app
        app.show_page("vision")
        paths = [os.path.join(self._tmp.name, "clr%d.jpg" % n) for n in range(2)]
        for n, path in enumerate(paths):
            sample_image(path, size=(700, 450), color=(20 + n * 30, 60, 90))
        app._vision_add_paths(paths)
        app._vision_state["results"] = {paths[0]: [vision.DetectedBook(title="民主", author="张三")]}
        app._vision_state["detected"] = [vision.DetectedBook(title="民主", author="张三")]
        app._vision_state["book_sources"] = {"民主": paths[0]}
        app._vision_rebuild_text(keep_manual=False)
        app.vision_table.add(("民主 / 张三", "未找到", "", "", "", "", "", "", ""), iid="v-rest")
        app.vision_table.tree.selection_set("v-rest")
        with mock.patch("tkinter.messagebox.askyesno", return_value=False):
            app.vision_clear()
        self.assertEqual(len(app._vision_state["paths"]), 2, "取消确认不能清空")
        with mock.patch("tkinter.messagebox.askyesno", return_value=True), \
                mock.patch.object(app, "toast") as toast:
            app.vision_clear()
        self.assertEqual(app._vision_state["paths"], [])
        self.assertEqual(app.vision_text.get("1.0", "end-1c").strip(), "")
        self.assertEqual(app.vision_book_table.tree.get_children(), ())
        self.assertTrue(app._vision_state["clear_snapshot"])
        self.assertTrue(toast.called and toast.call_args.kwargs.get("action"))
        app.vision_restore()
        self._pump(0.1)
        self.assertEqual(len(app._vision_state["paths"]), 2)
        self.assertIn("民主", app.vision_text.get("1.0", "end-1c"))
        self.assertTrue(app.vision_book_table.tree.get_children())
        self.assertTrue(app.vision_table.exists("v-rest"))
        self.assertIn("v-rest", app.vision_table.tree.selection())

    def test_book_table_column_resize_matches_datatable(self):
        """拖动表头分隔线改列宽、布局持久化、拖表头换列序、恢复默认。"""
        app = self.app
        app.root.deiconify()
        app.show_page("vision")
        self._pump(0.2)
        table = app.vision_book_table
        # PanedWindow 的 pane 在测试环境里延迟布局，先逼出一次几何更新。
        app.root.geometry("1280x820")
        self._pump(0.3)
        # 找到表头分隔线的真实 x 坐标（与 DataTable._resize_begin 的判定一致）。
        hit = None
        for x in range(1, 600):
            if table.tree.identify_region(x, 5) == "separator":
                hit = (x, table.tree.column(table.tree.identify_column(x), "id"))
                break
        self.assertIsNotNone(hit, "表头应能识别出分隔线")
        x, key = hit
        before = table.tree.column(key, "width")
        table._resize_begin(mock.Mock(x=x, y=5))
        table._resize_move(mock.Mock(x=x + 70, y=5))
        table._resize_end(mock.Mock(x=x + 70, y=5))
        self.assertEqual(table.tree.column(key, "width"), before + 70)
        saved = app.ctx.settings.table_layouts.get("vision_books")
        self.assertTrue(saved and saved["widths"][key] == before + 70)
        # 拖表头换列序（与下方匹配表相同的 _reorder_* 逻辑）。
        order_before = tuple(table.tree.cget("displaycolumns"))
        table._reorder_begin(mock.Mock(x=10, y=5))
        table._reorder_move(mock.Mock(x=400, y=5))
        table._reorder_end(mock.Mock(x=400, y=5))
        self.assertNotEqual(tuple(table.tree.cget("displaycolumns")), order_before)
        table.reset_columns()
        self.assertEqual(tuple(table.tree.cget("displaycolumns")), order_before)
        self.assertEqual(table.tree.column(key, "width"),
                         dict((k, w) for k, _, w in table.COLUMNS)[key])

    def test_popup_has_maximize_minimize_and_restores(self):
        """弹出大图窗口可最大化 / 还原 / 最小化，窗口仍保留。"""
        from PIL import Image
        app = self.app
        app.root.deiconify()
        app.show_page("vision")
        preview = app._vision_state["preview"]
        preview.source = Image.new("RGB", (640, 480), (90, 120, 150))
        preview._show_window()
        self._pump(0.4)
        win = preview.window
        # transient 会让 Windows 移除原生最大化 / 最小化按钮，预览窗口不能再用它。
        self.assertEqual(str(win.tk.call("wm", "transient", win._w)), "")
        if os.name == "nt":
            import ctypes
            user32 = ctypes.windll.user32
            user32.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
            user32.GetAncestor.restype = ctypes.c_void_p
            user32.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
            user32.GetWindowLongW.restype = ctypes.c_long
            frame = user32.GetAncestor(win.winfo_id(), 2)
            style = user32.GetWindowLongW(frame, -16) & 0xFFFFFFFF
            self.assertTrue(style & 0x00010000, "Windows 原生最大化按钮缺失")
            self.assertTrue(style & 0x00020000, "Windows 原生最小化按钮缺失")
        self.assertEqual(str(preview._max_button.cget("text")), "最大化")
        preview.toggle_maximize()
        self._pump(0.1)
        self.assertTrue(preview._maximized)
        self.assertEqual(str(preview._max_button.cget("text")), "还原")
        # 双击画布等于点最大化 / 还原：第一次恢复，第二次再最大化。
        preview._schedule_maximize_toggle()
        self._pump(0.1)
        self.assertFalse(preview._maximized)
        preview._schedule_maximize_toggle()
        self._pump(0.1)
        self.assertTrue(preview._maximized)
        preview.toggle_maximize()
        self._pump(0.1)
        self.assertFalse(preview._maximized)
        preview.minimize_window()
        self._pump(0.1)
        self.assertTrue(win.winfo_exists())
        win.deiconify()
        preview.hide()

    def test_thumbnails_resize_with_mouse_wheel(self):
        """预览画布上滚轮改变缩略图尺寸；反向滚动可缩回。"""
        app = self.app
        app.show_page("vision")
        paths = [os.path.join(self._tmp.name, "wh%d.jpg" % n) for n in range(2)]
        for path in paths:
            sample_image(path, size=(700, 450))
        app._vision_add_paths(paths)
        preview = app._vision_state["preview"]
        self.assertTrue(self._wait_until(lambda: len(preview._sources) == 2, timeout=5))
        before = preview._tiles[0][2][2] - preview._tiles[0][2][0]
        preview.thumb_zoom(direction=1)
        self._pump(0.1)
        bigger = preview._tiles[0][2][2] - preview._tiles[0][2][0]
        self.assertGreater(bigger, before)
        preview.thumb_zoom(direction=-1)
        self._pump(0.1)
        smaller = preview._tiles[0][2][2] - preview._tiles[0][2][0]
        self.assertLessEqual(smaller, bigger)
        preview.reset_thumb_size()
        self.assertIsNone(preview._thumb_size)

    def test_preview_pane_background_matches_table_surface(self):
        """照片预览栏的画布 / 说明文字与表格同用 surface，不留灰色块。"""
        from tkinter import ttk
        from zlib_dl.gui.theme import PALETTE as P
        app = self.app
        app.show_page("vision")
        self._pump(0.1)
        style = ttk.Style(app.root)
        self.assertEqual(str(app.vision_preview_canvas.cget("background")), P["surface"])
        self.assertEqual(str(style.lookup("VisionNote.TLabel", "background")),
                         P["surface"])
        self.assertEqual(str(style.lookup("VisionPane.TLabelframe", "background")),
                         P["surface"])
        self.assertTrue(all(str(label.cget("style")) == "VisionNote.TLabel"
                            for label in app._vision_wrap_labels))
        # 主题切换后经典 Canvas 仍保持 surface，不被 refresh_widgets 改成窗口底色。
        from zlib_dl.gui.theme import refresh_widgets
        refresh_widgets(app.root)
        self.assertEqual(str(app.vision_preview_canvas.cget("background")), P["surface"])

    def test_wrap_labels_follow_preview_width(self):
        """说明文字的折行宽度随预览栏宽度变化，不再固定 240。"""
        app = self.app
        app.root.deiconify()
        app.root.geometry("1280x820")
        app.show_page("vision")
        self._pump(0.3)
        labels = app._vision_wrap_labels
        self.assertTrue(labels)
        app.vision_body_panes.sashpos(0, 420)
        self._pump(0.3)
        narrow = [int(label.cget("wraplength")) for label in labels]
        app.vision_body_panes.sashpos(0, 620)
        self._pump(0.3)
        wide = [int(label.cget("wraplength")) for label in labels]
        self.assertTrue(all(w > n for n, w in zip(narrow, wide)),
                        "预览栏变宽后说明文字应重新折行")
        self.assertGreater(max(wide), 300, "固定 240 的写法不会随宽度增长")
        self.assertGreater(int(app._vision_status_label.cget("wraplength") or 0), 240)

    def test_edited_unmatched_book_can_be_rematched_from_context_menu(self):
        """未匹配的书名改正后可右键重新匹配；只重查这一条并同步清单。"""
        from zlib_dl.gui import widgets
        from zlib_dl.gui.vision_view import _vision_row_iid
        from zlib_dl.title_match import normalize
        app = self.app
        app.show_page("vision")
        path = os.path.join(self._tmp.name, "rematch.jpg")
        sample_image(path, size=(700, 450))
        app._vision_add_paths([path])
        app.vision_text.delete("1.0", "end")
        app.vision_text.insert("1.0", "旧书名")
        iid = _vision_row_iid(normalize("旧书名"))
        app.vision_table.add(("旧书名", "未找到", "", "", "", "", "",
                              "没有书名相近的结果"), iid=iid)
        app.vision_table.tree.selection_set(iid)
        app.vision_table.tree.focus(iid)
        app._vision_state["row_sources"][iid] = path
        # 无结果行右键菜单里要有「重新匹配」「编辑后重新匹配」。
        with mock.patch("tkinter.Menu.tk_popup"):
            app._vision_result_context(mock.Mock(x=10, y=10, x_root=30,
                                                 y_root=30, type="3"))
        labels = [app.vision_table.vision_menu.entrycget(i, "label")
                  for i in range(app.vision_table.vision_menu.index("end") + 1)
                  if app.vision_table.vision_menu.type(i) != "separator"]
        self.assertIn("重新匹配选中书名", labels)
        self.assertIn("编辑书名后重新匹配…", labels)
        with mock.patch.object(widgets, "ask_string", return_value="新书名 / 作者"), \
                mock.patch.object(app.ctx.search, "search",
                                  side_effect=lambda title, **kw: SearchPage(books=[])) as search:
            app._vision_edit_and_rematch()
            self.assertTrue(self._wait_until(lambda: not app._vision_state["running"],
                                             timeout=8))
        self._pump(0.2)
        self.assertEqual([c.args[0] for c in search.call_args_list], ["新书名"])
        self.assertIn("新书名", app.vision_text.get("1.0", "end-1c"))
        self.assertTrue(app.vision_table.exists(_vision_row_iid(normalize("新书名"))))
        # 书名表格也能重新匹配
        self.assertIn("新书名", app._vision_book_text())

    def test_two_tables_have_distinct_selection_styles(self):
        """两张表选中色不同；未交互的普通行回到表格自身的白色底。"""
        from tkinter import ttk
        from zlib_dl.gui.theme import PALETTE as P
        from zlib_dl.gui.vision_view import _vision_row_iid
        from zlib_dl.title_match import normalize
        app = self.app
        app.show_page("vision")
        self._pump(0.1)
        books = app.vision_book_table.tree
        results = app.vision_table.tree
        self.assertNotEqual(str(books.cget("style")), str(results.cget("style")))
        style = ttk.Style(books)
        book_map = style.map(str(books.cget("style")))
        result_map = style.map(str(results.cget("style")))
        self.assertNotEqual(book_map.get("background"), result_map.get("background"))
        self.assertNotEqual(book_map.get("foreground"), result_map.get("foreground"))
        self.assertNotEqual(style.lookup(str(books.cget("style")), "background"),
                            "")
        # 真实数据：分组标签不再给未选中行铺彩色底，首行是 surface 白色。
        path = os.path.join(self._tmp.name, "row-color.jpg")
        sample_image(path, size=(700, 450))
        app._vision_add_paths([path])
        app._vision_state["results"] = {path: [vision.DetectedBook(title="甲书")]}
        app._vision_state["detected"] = list(app._vision_state["results"][path])
        app._vision_state["recognized_paths"] = [path]
        app._vision_state["book_sources"] = {normalize("甲书"): path}
        app._vision_rebuild_text(keep_manual=False)
        iid = _vision_row_iid(normalize("甲书"))
        app.vision_table.add(("甲书", "未找到", "", "", "", "", "", "没有书名相近的结果"),
                             iid=iid)
        app._vision_state["row_sources"][iid] = path
        app.vision_table.tree.selection_remove(*app.vision_table.tree.selection())
        app._vision_apply_focus()
        self._pump(0.1)
        app._vision_configure_table_tags()
        first_book = books.get_children()[0]
        group_tag = app._vision_tag(path)
        self.assertIn(group_tag, books.item(first_book, "tags"))
        self.assertEqual(str(books.tag_configure(group_tag, "background")), "")
        self.assertEqual(str(results.tag_configure(group_tag, "background")), "")
        self.assertNotIn("hover", books.item(first_book, "tags"))
        self.assertEqual(str(books.tag_configure("hover", "background")),
                         P["subtle_hover"])
        self.assertEqual(str(results.tag_configure("hover", "background")),
                         P["subtle_hover"])
        # 鼠标进入 / 离开：仅在悬停行临时加 hover 标签，离开后恢复白色。
        bbox = books.bbox(first_book)
        if bbox:
            app.vision_book_table._on_motion(mock.Mock(y=bbox[1] + bbox[3] // 2))
            self.assertIn("hover", books.item(first_book, "tags"))
            app.vision_book_table._on_leave()
            self.assertNotIn("hover", books.item(first_book, "tags"))
        app._vision_result_hover = ""
        result_bbox = results.bbox(iid)
        if result_bbox:
            app._vision_result_motion(mock.Mock(y=result_bbox[1] + result_bbox[3] // 2))
            self.assertIn("hover", results.item(iid, "tags"))
            app._vision_result_leave()
            self.assertNotIn("hover", results.item(iid, "tags"))

    def test_add_book_writes_list_result_and_matches_only_new_title(self):
        """添加书名要写入清单与结果表，并自动只匹配新增书名。"""
        from zlib_dl.gui import widgets
        from zlib_dl.models import SearchPage
        app = self.app
        app.show_page("vision")
        app.vision_text.delete("1.0", "end")
        app.vision_text.insert("1.0", "旧书名")
        app._vision_sync_book_table()
        with mock.patch.object(widgets, "ask_string", return_value="新补书名 / 新作者"), \
                mock.patch.object(app.ctx.search, "search",
                                  side_effect=lambda title, **kw: SearchPage(books=[])) as search:
            app._vision_add_book_row()
            self.assertTrue(self._wait_until(lambda: not app._vision_state["running"],
                                             timeout=8))
        self._pump(0.2)
        self.assertIn("新补书名", app._vision_book_text())
        self.assertIn("新补书名", [str(row.get("title")) for row in
                                   app.vision_book_table._rows.values()])
        wanted = [app.vision_table.tree.set(iid, "wanted")
                  for iid in app.vision_table.tree.get_children()]
        self.assertIn("新补书名 / 新作者", wanted)
        self.assertEqual([call.args[0] for call in search.call_args_list], ["新补书名"])
        self.assertEqual(len(app._vision_state["detected"]), 1)
        self.assertEqual(app._vision_state["detected"][0].title, "新补书名")
        self.assertIn("新补书名", app.vision_text.get("1.0", "end-1c"))

    def test_both_tables_have_selection_commands_and_confirmed_delete(self):
        """两表右键有全选/取消/按结果选择，Ctrl+A / Delete 生效且删除需确认。"""
        app = self.app
        app.show_page("vision")
        self._pump(0.1)
        books = app.vision_book_table.tree
        results = app.vision_table.tree
        # 两表各放三行，状态覆盖一致 / 请核对 / 未找到。
        app.vision_text.delete("1.0", "end")
        app.vision_text.insert("1.0", "甲\n乙\n丙")
        app._vision_sync_book_table()
        for title, status in (("甲", "一致"), ("乙", "请核对"), ("丙", "未找到")):
            app.vision_table.add((title, status, "", "", "", "", "", ""))
        app._vision_configure_table_tags()
        self._pump(0.1)
        def labels(menu):
            last = menu.index("end")
            return ([menu.entrycget(i, "label") for i in range(last + 1)
                     if menu.type(i) != "separator"] if last is not None else [])
        book_event = mock.Mock(x=5, y=5, x_root=20, y_root=20, type="3")
        result_event = mock.Mock(x=5, y=5, x_root=20, y_root=20, type="3")
        with mock.patch("tkinter.Menu.tk_popup"):
            app.vision_book_table._context(book_event)
            book_labels = labels(app.vision_book_table.menu)
            app._vision_result_context(result_event)
            result_labels = labels(app.vision_table.vision_menu)
        for got in (book_labels, result_labels):
            for wanted in ("全选（Ctrl+A）", "取消选择", "选中已匹配一致",
                           "选中需核对", "选中未找到"):
                self.assertIn(wanted, got)
        # Ctrl+A：两张表分别全选；按状态选择只选中对应行。
        app._bind_vision_table_selection(books)
        app._bind_vision_table_selection(results)
        app._vision_select_all_rows(tree=books)
        self.assertEqual(len(books.selection()), 3)
        app._vision_select_result_status("一致")
        self.assertEqual(len(results.selection()), 1)
        app._vision_clear_selection(books=True, results=True)
        self.assertEqual(books.selection(), ())
        self.assertEqual(results.selection(), ())
        # Delete 需要确认；取消不动，确认后从清单 / 结果表移除。
        books.selection_set(books.get_children()[0])
        with mock.patch("tkinter.messagebox.askyesno", return_value=False):
            app._vision_delete_key(type("E", (), {"widget": books})())
        self.assertEqual(len(books.get_children()), 3)
        with mock.patch("tkinter.messagebox.askyesno", return_value=True):
            app._vision_delete_key(type("E", (), {"widget": books})())
        self.assertEqual(len(books.get_children()), 2)
        self.assertNotIn("甲", app._vision_book_text())

    def test_photo_popup_has_fit_crop_deskew_and_geometry_memory(self):
        """弹出窗口按钮顺序、适应窗口、裁剪/纠偏保存、尺寸位置记忆。"""
        from PIL import Image
        app = self.app
        app.root.deiconify()
        app.show_page("vision")
        path = os.path.join(self._tmp.name, "popup-tools.jpg")
        sample_image(path, size=(300, 220))
        app._vision_add_paths([path])
        preview = app._vision_state["preview"]
        preview.source = Image.new("RGB", (300, 220), (180, 160, 140))
        preview.path = path
        app.ctx.settings.vision_photo_geometry = "900x700+60+50"
        preview._show_window()
        self._pump(0.3)
        bar = preview.window.winfo_children()[0]
        buttons = [str(child.cget("text")) for child in bar.winfo_children()
                   if child.winfo_class() == "TButton"]
        # 自定义「关闭」按钮已取消；窗口管理按钮仍按从右往左 pack 排列。
        texts = {str(child.cget("text")): child for child in bar.winfo_children()
                 if child.winfo_class() == "TButton"}
        self.assertGreater(texts["最大化"].winfo_rootx(), texts["最小化"].winfo_rootx())
        for label in ("适应窗口", "裁剪", "纠偏", "最小化", "最大化"):
            self.assertIn(label, buttons)
        self.assertNotIn("关闭", buttons)
        self.assertIn("双击最大化/还原", str(next(c for c in bar.winfo_children()
                                               if c.winfo_class() == "TLabel").cget("text")))
        self.assertIn("900x700", preview.window.geometry())
        preview.fit_window()
        self.assertEqual(preview.scale, 1.0)
        # 裁剪：四边分别拖动 / 分别输入，外框可见；只有点保存才写原图。
        canvas = preview.image_canvas
        canvas.update_idletasks()
        preview.start_crop()
        self.assertEqual(preview._mode, "crop")
        # 初始裁剪范围贴着图片四边，不预先缩进丢掉书脊 / 边缘。
        self.assertEqual(preview._crop_rect, (0, 0, 300, 220))
        self.assertEqual([str(preview._crop_vars[key].get()) for key in
                          ("left", "top", "right", "bottom")], ["0", "0", "300", "220"])
        self.assertTrue(canvas.find_withtag("crop_border"))
        self.assertEqual(len(canvas.find_withtag("crop_handle")), 4)
        original = tuple(preview._crop_rect)
        left = preview._crop_canvas_box()[0]
        middle_y = preview._crop_canvas_box()[1] + 20
        preview._crop_press(mock.Mock(x=left, y=middle_y))
        preview._crop_drag_move(mock.Mock(x=left + 20, y=middle_y))
        preview._crop_release()
        self.assertGreater(preview._crop_rect[0], original[0])
        self.assertEqual(preview._crop_rect[2:], original[2:])
        # 裁剪时左键不平移图片；右键拖动才移动图片和裁剪外框。
        before_photo = canvas.bbox("photo")
        before_crop = preview._crop_canvas_box()
        preview._pan_start(mock.Mock(x=100, y=100))
        preview._pan_move(mock.Mock(x=130, y=115))
        self.assertEqual(canvas.bbox("photo"), before_photo)
        preview._right_pan_start(mock.Mock(x=100, y=100))
        preview._right_pan_move(mock.Mock(x=130, y=115))
        preview._right_pan_end()
        after_photo = canvas.bbox("photo")
        self.assertEqual(after_photo[0] - before_photo[0], 30)
        self.assertEqual(after_photo[1] - before_photo[1], 15)
        after_crop = preview._crop_canvas_box()
        self.assertEqual(after_crop[0] - before_crop[0], 30)
        self.assertEqual(after_crop[1] - before_crop[1], 15)
        self.assertGreater(preview._crop_rect[0], 0)
        preview._crop_vars["right"].set("200")
        preview._apply_crop_spin()
        self.assertEqual(preview._crop_rect[2], 200)
        with mock.patch("tkinter.messagebox.askyesno", return_value=False):
            preview.save_crop()
        self.assertEqual(preview.source.width, 300)
        self.assertEqual(Image.open(path).width, 300)
        with mock.patch("tkinter.messagebox.askyesno", return_value=True):
            preview.save_crop()
        self._pump(0.1)
        self.assertLess(preview.source.width, 300)
        self.assertLess(Image.open(path).width, 300)
        self.assertEqual(preview._mode, "")
        # 纠偏：自定义角度即时预览，取消不写盘；满意后保存才生效。
        preview.start_deskew()
        self.assertEqual(preview._mode, "deskew")
        before = preview.source.copy()
        preview._deskew_changed(4.5)
        preview._flush_preview_render()
        self.assertEqual(preview._deskew_angle, 4.5)
        self.assertNotEqual(preview._preview_source().tobytes(), before.tobytes())
        self.assertEqual(preview.source.tobytes(), before.tobytes())
        # 按住图片拖动可直接旋转；水平 / 垂直位移都换算成角度，且数值框 / 滑块同步。
        preview._deskew_drag_start(mock.Mock(x=200, y=200))
        preview._deskew_drag_move(mock.Mock(x=250, y=200))
        self.assertNotEqual(preview._deskew_angle, 4.5)
        self.assertEqual(float(preview._deskew_var.get()), preview._deskew_angle)
        preview._deskew_drag_move(mock.Mock(x=250, y=230))
        self.assertLess(preview._deskew_angle, 4.5)
        preview._deskew_drag_end()
        self.assertNotEqual(preview._preview_source().tobytes(), before.tobytes())
        preview._exit_tools()
        self.assertEqual(preview._deskew_angle, 0.0)
        preview.start_deskew()
        preview._deskew_changed(-2.0)
        with mock.patch("tkinter.messagebox.askyesno", return_value=True):
            preview.save_deskew()
        self.assertTrue(preview.source.size)
        self.assertEqual(preview._mode, "")
        # 关闭时记住几何，下一次窗口恢复上次位置。
        preview.window.geometry("820x620+70+80")
        self._pump(0.1)
        preview._geometry_state = preview.window.geometry()
        preview.hide()
        self.assertEqual(app.ctx.settings.vision_photo_geometry, "820x620+70+80")
        preview.source = Image.new("RGB", (300, 220), (180, 160, 140))
        preview.path = path
        preview._show_window()
        self._pump(0.2)
        self.assertIn("820x620", preview.window.geometry())
        preview.hide()

    def test_page_builds_and_preview_copy_and_enqueue_are_wired(self):
        from zlib_dl.models import Book
        app = self.app
        app.show_page("vision")
        self._pump(0.1)
        self.assertTrue(app.vision_table.frame.winfo_exists())
        self.assertTrue(any(spec.key == "vision" for spec in __import__(
            "zlib_dl.gui.pages", fromlist=["PAGES"]).PAGES))
        books = [vision.DetectedBook(title="民主", author="", confidence="high"),
                 vision.DetectedBook(title="银行学", author="", confidence="medium")]
        app._vision_show_books(books)
        self.assertIn("民主", app.vision_text.get("1.0", "end"))
        app._vision_state["mapping"]["v-1"] = Book(id="1", hash="a", title="民主", extension="epub")
        app.vision_table.add(("民主", "一致", "民主", "", "", "EPUB", "", ""), iid="v-1")
        app.vision_table.tree.selection_set("v-1")
        with mock.patch.object(app, "add_books_to_queue", return_value=1) as enqueue:
            app.vision_enqueue(False)
            self.assertEqual(enqueue.call_args.args[0][0].title, "民主")
        with mock.patch.object(app, "import_title_list") as open_list:
            app.vision_open_title_list()
            self.assertIn("民主", open_list.call_args.kwargs["initial_text"])

    def test_recognize_updates_text_and_match_table_uses_search_service(self):
        from zlib_dl.models import Book, SearchPage
        from zlib_dl.title_match import normalize
        from zlib_dl.gui.vision_view import _vision_row_iid
        app = self.app
        app.show_page("vision")
        app._vision_state["paths"] = ["fake.jpg"]
        app._vision_state["rotate"] = 0
        row_id = _vision_row_iid(normalize("民主"))
        with mock.patch.object(app.ctx.vision, "has_api_key", return_value=True), \
                mock.patch.object(app.ctx.vision, "recognize",
                                  return_value=[vision.DetectedBook(title="民主", confidence="high")]), \
                mock.patch.object(app.ctx.search, "search",
                                  return_value=SearchPage(books=[Book(id="7", hash="h", title="民主",
                                                                      extension="epub")])) as search:
            app.vision_recognize()
            self.assertTrue(self._wait_until(lambda: not app._vision_state["running"], timeout=5))
            self._pump(0.1)
            self.assertIn("民主", app.vision_text.get("1.0", "end"))
            self.assertTrue(self._wait_until(lambda: app.vision_table.tree.set(row_id, "result") == "一致",
                                             timeout=5))
            search.assert_called()
        row = app.vision_table.tree.item(row_id, "values")
        self.assertEqual(row[3], "民主")
        self.assertEqual(row[6], "EPUB")


if __name__ == "__main__":
    unittest.main()
