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
