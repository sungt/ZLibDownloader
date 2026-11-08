# -*- coding: utf-8 -*-
"""书架照片 → 书名清单：OpenAI 兼容视觉接口（DeepSeek 官方 / 中转站）。

职责边界：
- 本模块只做「图片预处理 + Chat Completions 请求（必要时兼容重试一次）+ 结果解析」，不碰 Tk、不碰数据库；
- 把图片发给用户自己配置的服务地址，密钥只出现在 Authorization 请求头里，不进日志、不进异常文本；
- 输出的书名交给 title_match / SearchService 逐条找 Z-Library 资源，由界面决定下载哪些。

官方依据（DeepSeek API Docs，2026-11 核对）：
  https://api-docs.deepseek.com/                base_url = https://api.deepseek.com
  https://api-docs.deepseek.com/guides/vision   deepseek-flash 支持图片；
      OpenAI 兼容 Chat Completions 的 content 数组用 {"type":"image_url","image_url":{"url":...}}，
      支持 data:image/jpeg;base64,...；detail=high 保留原图；单图 32 MiB、请求体 48 MiB。
  实际发送时统一转换成 JPEG、最长边默认 3000 px，远小于官方限制。

兼容性：部分 OpenAI 兼容中转站（如带 reasoning_content 的思考型网关）对
response_format / image_url.detail / 多条 system 消息支持不一致，也可能因输出预算
过小把 content 截断。首次请求用标准格式；解析失败时自动用兼容格式重试一次。
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from . import config
from .logs import log
from .secrets import redact

# —— 默认值（与 models.Settings 中的字段默认值保持一致）——
DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-flash"
DEFAULT_TIMEOUT = 120.0
DEFAULT_MAX_SIDE = 3000
MAX_BOOKS = 200             # 与 title_match.MAX_BATCH 对齐，避免一次请求拖垮网站搜索
MAX_IMAGES = 8              # 一次请求最多几张图（含宽图切分出来的分片）
MAX_IMAGE_BYTES = 24 * 1024 * 1024   # 单张 JPEG 上限，留出请求体余量
MIN_SIDE = 1024
MAX_SIDE = 4096
ROTATIONS = (0, 90, 180, 270)

# 识别请求的输出预算。旧版固定 2048：书名较多、或中转站会返回 reasoning_content 的
# 思考型模型会先消耗大量思考 token，content 被截断成半截 JSON，于是误报「不是 JSON」。
# 首次用 4096（DeepSeek 官方默认值，绝大多数中转站都接受）；兼容重试再放宽到 8192。
DEFAULT_MAX_TOKENS = 4096
COMPAT_MAX_TOKENS = 8192
PREVIEW_LIMIT = 240            # 脱敏日志预览长度；绝不记录完整图片或响应

# 图片里反复出现的丛书名/社名不是书名；识别结果里直接丢掉，避免误搜。
# 「牛津通识读本」是照片中每本顶部都重复出现的系列名，不是单本的书名。
_NOT_TITLE = re.compile(r"(出版社|出版公司|有限公司|书局|丛书|系列|通识读本|牛津通识)")
_SERIES_TITLES = frozenset({"牛津通识读本", "牛津通识读本系列", "通识读本", "译林出版社"})
_BRACKETS = re.compile(r"^[《〈\[（(]+|[》〉\]）)]+$")
_SPACES = re.compile(r"\s+")

# 日志脱敏：网关偶尔会把请求里的 data URL / 令牌回显在响应里，预览前一律抹掉。
_DATA_URL = re.compile(r"data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=_-]+", re.I)
_LONG_TOKEN = re.compile(r"[A-Za-z0-9+/=_-]{80,}")
_BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}")
_API_TOKEN = re.compile(r"(?i)\b(?:sk|api)[-_][A-Za-z0-9_-]{12,}\b")
# 测试 / 内部用的 {{NAME_...}} 占位符也按凭据隐藏，避免脱敏回归漏网。
_PLACEHOLDER_TOKEN = re.compile(r"\{\{[A-Za-z0-9_]{6,}\}\}")


class VisionError(Exception):
    """AI 识别失败；消息已脱敏，可直接展示给用户。"""


class VisionConfigError(VisionError):
    """服务地址 / 模型 / 密钥配置不完整或有误。"""


class VisionResponseError(VisionError):
    """接口返回了无法解析的内容。"""


class VisionNoBooksError(VisionResponseError):
    """响应是合法 JSON，但没有辨认出书名（不是解析失败，不必再换字段/重试）。"""


@dataclass
class DetectedBook:
    title: str = ""
    author: str = ""
    confidence: str = "medium"   # high / medium / low
    source: str = ""             # 来自哪张图（分片标签）

    def as_dict(self) -> Dict[str, str]:
        return {"title": self.title, "author": self.author,
                "confidence": self.confidence, "source": self.source}


@dataclass
class ImagePart:
    jpeg: bytes
    label: str

    @property
    def data_url(self) -> str:
        return "data:image/jpeg;base64," + base64.b64encode(self.jpeg).decode("ascii")


# —— 配置校验 ——

def _is_local_host(host: str) -> bool:
    host = (host or "").strip().lower().strip("[]")
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        import ipaddress
        return ipaddress.ip_address(host).is_private
    except (ValueError, TypeError):
        return False


def validate_service_url(value: Any) -> str:
    """严格校验用户填写的 base_url；返回规范化后的地址（不带尾部斜杠）。"""
    text = str(value or "").strip()
    if not text:
        raise ValueError("请填写 AI 服务地址")
    try:
        parts = urlsplit(text)
    except ValueError as exc:
        raise ValueError("AI 服务地址格式不正确：%s" % exc) from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("AI 服务地址需为 http(s)://域名，例如 https://api.deepseek.com")
    if parts.username or parts.password:
        raise ValueError("AI 服务地址里不能带用户名或密码，API Key 请填在下方")
    if parts.query or parts.fragment:
        raise ValueError("AI 服务地址不能带查询参数或 # 片段")
    if parts.scheme == "http" and not _is_local_host(parts.hostname):
        raise ValueError("远程服务请使用 HTTPS；http 只允许本机或内网地址")
    if len(text) > 300:
        raise ValueError("AI 服务地址过长")
    path = parts.path.rstrip("/")
    netloc = parts.netloc
    return "%s://%s%s" % (parts.scheme, netloc, path)


def validate_model(value: Any) -> str:
    model = str(value or "").strip()
    if not model:
        raise ValueError("请填写视觉模型名称")
    if len(model) > 120 or any(ch in model for ch in "\r\n\t"):
        raise ValueError("视觉模型名称不合法")
    return model


def chat_completions_url(base_url: str) -> str:
    """拼出 Chat Completions 端点。

    DeepSeek 官方：https://api.deepseek.com → /chat/completions
    中转站常见：https://xxx/v1 → /v1/chat/completions
    用户直接粘了完整端点时也照原样使用。
    """
    text = str(base_url or "").strip().rstrip("/")
    if text.endswith("/chat/completions"):
        return text
    return text + "/chat/completions"


def resolve_credentials(settings, *, api_key: Optional[str] = None) -> Tuple[str, str, str]:
    """返回 (base_url, model, api_key)；环境变量可覆盖地址/模型/密钥。

    优先级：界面设置 > 环境变量 > 内置默认值。密钥支持 DEEPSEEK_API_KEY、
    ZLIB_VISION_API_KEY（方便用中转站时不在界面里重复填）。
    settings.vision_api_key 里只放 ``***`` 占位符；已加密保存的真实密钥由
    ConfigManager.vision_api_key() 通过 api_key 参数传入，绝不写回 settings.json。
    """
    base = str(getattr(settings, "vision_base_url", "") or "").strip() or DEFAULT_BASE_URL
    model = str(getattr(settings, "vision_model", "") or "").strip() or DEFAULT_MODEL
    key = str(api_key if api_key is not None else getattr(settings, "vision_api_key", "") or "").strip()
    if key == "***":
        key = ""
    env_base = os.environ.get("ZLIB_VISION_BASE_URL", "").strip()
    env_model = os.environ.get("ZLIB_VISION_MODEL", "").strip()
    if env_base:
        base = env_base
    if env_model:
        model = env_model
    if not key or key == "***":
        key = (os.environ.get("ZLIB_VISION_API_KEY", "")
               or os.environ.get("DEEPSEEK_API_KEY", "")).strip()
    return validate_service_url(base), validate_model(model), key


def normalize_vision_settings(data: Dict[str, Any]) -> Dict[str, Any]:
    """Settings.from_dict 用：宽松整理，坏配置回落到默认值而不是让程序启动失败。"""
    out = dict(data)
    raw_base = out.get("vision_base_url", DEFAULT_BASE_URL)
    try:
        out["vision_base_url"] = validate_service_url(raw_base)
    except ValueError as exc:
        log.warning("AI 服务地址无效，已恢复默认：%s", exc)
        out["vision_base_url"] = DEFAULT_BASE_URL
    try:
        out["vision_model"] = validate_model(out.get("vision_model", DEFAULT_MODEL))
    except ValueError:
        out["vision_model"] = DEFAULT_MODEL
    for key, low, high, default in (("vision_timeout", 5, 300, DEFAULT_TIMEOUT),
                                    ("vision_max_side", MIN_SIDE, MAX_SIDE, DEFAULT_MAX_SIDE)):
        try:
            value = max(low, min(high, float(out.get(key, default))))
        except (TypeError, ValueError):
            value = default
        out[key] = int(value) if key == "vision_max_side" else float(value)
    for key, default in (("vision_split", True), ("vision_use_proxy", False),
                         ("vision_json_mode", True), ("vision_auto_match", True)):
        out[key] = bool(out.get(key, default))
    # 界面与内存里的 „***“ 表示「沿用已加密保存的密钥」，不能在这里清掉：
    # ConfigManager.save 会据此保留原密文。完整密钥只由 ConfigManager.vision_api_key() 提供。
    out["vision_api_key"] = str(out.get("vision_api_key") or "").strip()
    return out


# —— 图片预处理 ——

def _resampling():
    from PIL import Image
    return getattr(Image, "Resampling", Image).LANCZOS


def _resize(image, max_side: int):
    longest = max(image.width, image.height)
    if longest <= max_side:
        return image
    ratio = max_side / float(longest)
    size = (max(1, round(image.width * ratio)), max(1, round(image.height * ratio)))
    return image.resize(size, _resampling())


def _split_tiles(image):
    """宽幅书架照切成左右两半（中间重叠一点，避免把书脊切断）。"""
    width, height = image.width, image.height
    middle = width // 2
    overlap = max(24, width // 18)
    return [("左半", image.crop((0, 0, min(width, middle + overlap), height))),
            ("右半", image.crop((max(0, middle - overlap), 0, width, height)))]


def _encode_jpeg(image, max_side: int) -> bytes:
    image = _resize(image, max_side)
    quality = 90
    while True:
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=quality, optimize=True)
        raw = buffer.getvalue()
        if len(raw) <= MAX_IMAGE_BYTES or quality <= 55:
            break
        quality -= 10
    if len(raw) > MAX_IMAGE_BYTES:
        smaller = image.resize((max(1, image.width // 2), max(1, image.height // 2)), _resampling())
        buffer = io.BytesIO()
        smaller.save(buffer, format="JPEG", quality=70, optimize=True)
        raw = buffer.getvalue()
    return raw


def prepare_images(paths: Sequence[str], *, rotate: int = 0, max_side: int = DEFAULT_MAX_SIDE,
                   split: bool = True, max_images: int = MAX_IMAGES) -> List[ImagePart]:
    """读本地图片 → 统一 JPEG（旋转 / 最长边缩小 / 宽图切分），供一次请求发送。"""
    from PIL import Image, ImageOps

    if rotate not in ROTATIONS:
        rotate = 0
    max_side = max(MIN_SIDE, min(MAX_SIDE, int(max_side)))
    max_images = max(1, min(MAX_IMAGES, int(max_images)))
    parts: List[ImagePart] = []
    for path in paths:
        if len(parts) >= max_images:
            break
        name = os.path.basename(str(path)) or "图片"
        try:
            with Image.open(path) as source:
                image = ImageOps.exif_transpose(source)   # 手机照片的 EXIF 方向
                image = image.convert("RGB")
        except Exception as exc:  # noqa: BLE001 - 单张坏图不影响其它图
            raise VisionError("无法读取图片「%s」：%s" % (name, redact(exc))) from None
        if rotate:
            image = image.rotate(-rotate, expand=True)     # PIL 逆时针为正，顺时针用负角
        if split and image.width >= image.height * 1.35:
            tiles = _split_tiles(image)
        else:
            tiles = [("整张", image)]
        for label, tile in tiles:
            if len(parts) >= max_images:
                break
            parts.append(ImagePart(_encode_jpeg(tile, max_side), "%s · %s" % (name, label)))
    if not parts:
        raise VisionError("没有可用的图片")
    return parts


def clipboard_image():
    """读取系统剪贴板里的图片，返回 RGB PIL Image 或 None（无图片/不支持时静默）。"""
    try:
        from PIL import Image, ImageGrab
        grabbed = ImageGrab.grabclipboard()
    except Exception:  # noqa: BLE001 - 非 Windows / 剪贴板被占用都按「没有图片」处理
        return None
    if isinstance(grabbed, (list, tuple)):
        # Windows 资源管理器复制文件：返回文件路径列表
        for item in grabbed:
            if isinstance(item, str) and os.path.isfile(item):
                try:
                    with Image.open(item) as source:
                        return source.convert("RGB")
                except Exception:  # noqa: BLE001
                    continue
        return None
    if hasattr(grabbed, "convert"):
        try:
            return grabbed.convert("RGB")
        except Exception:  # noqa: BLE001
            return None
    return None


def save_clipboard_image(target_dir: str, image) -> str:
    """把剪贴板图片存成临时 JPEG，返回路径（调用方负责清理/展示）。"""
    os.makedirs(target_dir, exist_ok=True)
    import time
    path = os.path.join(target_dir, "vision-clipboard-%d.jpg" % int(time.time() * 1000))
    image = _resize(image, DEFAULT_MAX_SIDE)
    image.save(path, format="JPEG", quality=92)
    return path


# —— 请求与解析 ——

PROMPT = (
    "你是书籍照片识别助手。图片是一排或多排书架上的书脊，中文书名常为竖排大字。"
    "请从左到右逐本辨认书脊上最醒目、最完整的书名，竖排文字从上到下连读。"
    "忽略每本书顶部重复的丛书名/系列名（尤其「牛津通识读本」）、出版社名、装饰文字、编号和作者国籍；"
    "丛书名本身绝对不要作为一本书输出；"
    "能看清作者时一并给出，看不清就留空，绝对不要猜测或编造书名。"
    "只输出一个 JSON 对象，格式："
    '{"books":[{"title":"书名","author":"作者或空字符串","confidence":"high|medium|low"}]}。'
    "不要输出解释、Markdown 代码块或任何额外文字；没有识别到书时返回 {\"books\":[]}。"
)


def build_messages(parts: Sequence[ImagePart], *, extra_hint: str = "",
                   compact: bool = False) -> List[Dict[str, Any]]:
    """构造 OpenAI 兼容的视觉消息。

    compact=True 是中转站兼容形态：只保留 image_url.url（不传 detail），图片标签
    合并到一个文本块，并用更短的系统提示。DeepSeek 官方与多数网关都接受；某些
    二次转发网关对 system 消息 / detail 参数 / 多段 text 支持不完整，会返回
    「不是 JSON」之类的误导性文本，因此解析失败时自动重试一次。
    """
    text = PROMPT
    hint = str(extra_hint or "").strip()[:300]
    if hint:
        text += "\n用户补充说明：" + hint
    if len(parts) > 1:
        text += "\n共 %d 张图片，按图片顺序识别；不同图片里重复的书名只写一次。" % len(parts)
    content: List[Dict[str, Any]]
    if compact:
        labels = "；".join("图片 %d（%s）" % (index, part.label)
                          for index, part in enumerate(parts, 1))
        content = [{"type": "text", "text": (text + "\n" + labels).strip()}]
        content.extend({"type": "image_url", "image_url": {"url": part.data_url}}
                       for part in parts)
        return [{"role": "user", "content": content}]
    content = [{"type": "text", "text": text}]
    for index, part in enumerate(parts, 1):
        content.append({"type": "text", "text": "图片 %d（%s）：" % (index, part.label)})
        content.append({"type": "image_url",
                        "image_url": {"url": part.data_url, "detail": "high"}})
    return [{"role": "system", "content": "你是严谨的中文书目整理助手，只输出请求的 JSON，不臆造内容。"},
            {"role": "user", "content": content}]


def build_payload(model: str, messages: Sequence[Dict[str, Any]], *,
                  json_mode: bool = False, max_tokens: int = DEFAULT_MAX_TOKENS) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "model": model,
        "messages": list(messages),
        "stream": False,
        "temperature": 0.1,
        "max_tokens": max_tokens,
    }
    if json_mode:
        # DeepSeek 与多数中转站支持；不支持的站点会报 400，设置里可关闭。
        # 标准写法只有 type，额外的 schema / name 会被部分网关拒绝，不要加。
        payload["response_format"] = {"type": "json_object"}
    return payload


def _preview(text: Any, limit: int = PREVIEW_LIMIT) -> str:
    """脱敏后的响应预览，供日志定位失败环节；不含图片 base64、密钥或完整正文。

    模型的书名清单也属于用户私人数据，只记录「类型 / 长度 / 一小段结构」，
    不把整段 content 写进日志。
    """
    value = _DATA_URL.sub("[图片数据已隐藏]", str(text or ""))
    value = _BEARER.sub("Bearer [已隐藏]", value)
    value = _API_TOKEN.sub("[密钥已隐藏]", value)
    value = _PLACEHOLDER_TOKEN.sub("[密钥已隐藏]", value)
    value = _LONG_TOKEN.sub("[长字符串已隐藏]", value)
    value = redact(value).replace("\r", " ").replace("\n", " ")
    value = _SPACES.sub(" ", value).strip()
    if len(value) > limit:
        value = value[:limit] + "…"
    return value or "(空)"


def _json_candidates(text: str) -> List[str]:
    """从一段模型输出里按「最可能是结果」的顺序取出 JSON 候选片段。

    兼容：纯 JSON、```json 代码块、思考/说明文字夹在前后、代码块里有多个 JSON，
    以及外层套了 ``` 但闭合围栏被 max_tokens 截断的情况。
    """
    raw = str(text or "").strip()
    if not raw:
        return []
    candidates: List[str] = []

    def add(value: str) -> None:
        value = value.strip()
        if value and value not in candidates:
            candidates.append(value)

    # 先试完整围栏里的内容；没有闭合围栏时也要保留剩余部分。
    for match in re.finditer(r"```(?:json|JSON)?\s*(.*?)(?:```|\Z)", raw, re.S):
        add(match.group(1))
    add(re.sub(r"```(?:json|JSON)?", "", raw))   # 去掉围栏标记后的整段
    add(raw)
    # 独立的 {...} 片段（按出现顺序，前面的通常是最终结果）。
    for match in re.finditer(r"\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}", raw, re.S):
        add(match.group(0))
    return candidates


def _json_from_text(text: str) -> Any:
    """兼容 ```json 围栏、思考模型夹带解释、首尾多余文字、多个 JSON 片段。"""
    if not str(text or "").strip():
        raise VisionResponseError("模型没有返回内容（可能开启了思考模式，可在设置里试试「强制 JSON 输出」）")
    errors = []
    for candidate in _json_candidates(text):
        # 每段候选再取首尾成对的括号，去掉「这是结果：」之类的前后缀；
        # 顶层数组 [{...}] 也是合法结果（parse_books 支持直接给书名数组）。
        if candidate.startswith("["):
            end = candidate.rfind("]")
            candidate = candidate[:end + 1] if end > 0 else candidate
        else:
            start, end = candidate.find("{"), candidate.rfind("}")
            if start >= 0 and end > start:
                candidate = candidate[start:end + 1]
            elif not candidate.startswith("{"):
                continue
        try:
            return json.loads(candidate)
        except ValueError as exc:
            errors.append(str(exc))
    detail = redact(errors[0]) if errors else "没有找到 JSON 对象"
    raise VisionResponseError("模型返回的不是 JSON（%s）；请换用支持图片的模型，或开启「强制 JSON 输出」" % detail)


def _content_text(content: Any) -> str:
    """把多模态 content 数组里的文本块拼起来；非文本块（图片等）忽略。"""
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        parts = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                text = part.get("text") or part.get("content") or ""
                if isinstance(text, (str, int, float)):
                    parts.append(str(text))
                elif isinstance(text, (list, tuple)):
                    parts.append(_content_text(text))
        return "\n".join(parts)
    return "" if content is None else str(content)


def _message_fields(data: Dict[str, Any]) -> List[Tuple[str, Any]]:
    """返回 [(字段名, 值)]；content 优先，reasoning_content 只作为兜底。

    兼容中转站把结果放在 message.reasoning_content / reasoning / 顶层字段，
    或 choices[0].text（旧版 Completions 形态）。空字符串也要保留，便于日志说明。
    """
    choices = data.get("choices") if isinstance(data, dict) else None
    first = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
    message = first.get("message") if isinstance(first.get("message"), dict) else {}
    fields: List[Tuple[str, Any]] = []

    def add(name: str, value: Any) -> None:
        if name and value is not None:
            fields.append((name, value))

    add("content", message.get("content"))
    for name in ("reasoning_content", "reasoning"):
        for source in (message, first):
            if isinstance(source, dict) and name in source:
                add(name, source[name])
    add("text", first.get("text"))
    add("content", data.get("content") if isinstance(data, dict) else None)
    return fields


def parse_books(content: Any) -> List[DetectedBook]:
    """把 Chat Completions 的 message.content 解析成去重后的书名清单。

    content 为 dict 时按 message 对象处理（依次尝试 content / reasoning_content）；
    content 为 list 时按多模态文本块数组处理。
    """
    if isinstance(content, dict):
        fields = _message_fields({"choices": [{"message": content}]})
        text = _content_text(fields[0][1]) if fields else ""
    else:
        text = _content_text(content)
    data = _json_from_text(text)
    raw_books = data.get("books") if isinstance(data, dict) else (data if isinstance(data, list) else None)
    if not isinstance(raw_books, list):
        raise VisionResponseError("模型返回里没有 books 数组")
    from .title_match import normalize
    books: List[DetectedBook] = []
    seen = set()
    for entry in raw_books:
        if isinstance(entry, str):
            entry = {"title": entry}
        if not isinstance(entry, dict):
            continue
        title = _BRACKETS.sub("", _SPACES.sub(" ", str(entry.get("title") or "").strip()).strip())
        author = _SPACES.sub(" ", str(entry.get("author") or "").strip())[:80]
        if len(title) < 2 or len(title) > 120 or _NOT_TITLE.search(title) or title in _SERIES_TITLES:
            continue
        key = normalize(title)
        if not key or key in seen:
            continue
        seen.add(key)
        confidence = str(entry.get("confidence") or "medium").strip().lower()
        if confidence not in ("high", "medium", "low"):
            confidence = "medium"
        books.append(DetectedBook(title=title, author=author, confidence=confidence,
                                  source=str(entry.get("source") or "")))
        if len(books) >= MAX_BOOKS:
            break
    if not books:
        raise VisionNoBooksError("没有从图片里辨认出书名；可旋转照片、换更清晰的图，或手动输入书名")
    return books


def books_as_text(books: Iterable[DetectedBook]) -> str:
    """转成「书名 / 作者」每行一本，可直接粘进书名清单匹配。"""
    lines = []
    for book in books:
        line = book.title
        if book.author:
            line += " / " + book.author
        lines.append(line)
    return "\n".join(lines)


def _friendly_http_error(status: int, body: str) -> str:
    detail = redact(str(body or "")[:300]).strip()
    if status in (401, 403):
        head = "API Key 无效、过期或没有该模型权限"
    elif status == 404:
        head = "接口地址不存在；中转站通常需要以 /v1 结尾的服务地址"
    elif status == 429:
        head = "接口限流或额度不足，请稍后再试"
    elif status in (400, 422):
        head = "请求被拒绝：模型可能不支持图片，或不支持 JSON 输出模式"
    elif status >= 500:
        head = "AI 服务端暂时不可用"
    else:
        head = "AI 接口返回 HTTP %d" % status
    return head + ("；服务端提示：%s" % detail if detail else "")


class BookVisionService:
    """一次识别 = 一次 Chat Completions 请求；不保存会话、不缓存图片。"""

    def __init__(self, *, settings_provider, api_key_provider=None, session_factory=None) -> None:
        self._settings_provider = settings_provider
        self._api_key_provider = api_key_provider
        self._session_factory = session_factory

    def has_api_key(self) -> bool:
        """界面只问「有没有」，拿不到密钥本身。"""
        return bool(self._key() or os.environ.get("ZLIB_VISION_API_KEY", "")
                    or os.environ.get("DEEPSEEK_API_KEY", ""))

    def _key(self):
        if self._api_key_provider is not None:
            # provider 可以是无参函数（当前配置），也可以是接受配置索引的函数。
            try:
                return str(self._api_key_provider() or "").strip()
            except TypeError:
                settings = self._settings_provider()
                return str(self._api_key_provider(
                    int(getattr(settings, "vision_active_profile", 0))) or "").strip()
        # 未注入 ConfigManager 时（单测 / 简易宿主）允许直接读 Settings；
        # 正常 GUI 里该字段只有占位符，真实密钥来自上面的 provider。
        settings = self._settings_provider()
        value = str(getattr(settings, "vision_api_key", "") or "").strip()
        return "" if value == "***" else value

    def _session(self, use_proxy: bool, proxy: str):
        if self._session_factory is not None:
            session = self._session_factory()
        else:
            import requests
            session = requests.Session()
        session.trust_env = False          # 不让系统代理偷偷改出口
        session.proxies.clear()
        if use_proxy and proxy:
            session.proxies.update({"http": proxy, "https": proxy})
        return session

    def _post(self, payload: Dict[str, Any], *, timeout: float, use_proxy: bool,
              proxy: str, cancel=None, fallback_json_off: bool = False) -> Dict[str, Any]:
        if fallback_json_off:
            payload = dict(payload)
            payload.pop("response_format", None)
        messages = [item for item in payload.get("messages", ()) if isinstance(item, dict)]
        parts = [part for message in messages
                 for part in (message.get("content") or ())
                 if isinstance(message.get("content"), (list, tuple))]
        has_images = any(isinstance(part, dict) and part.get("type") == "image_url"
                         for part in parts)
        import requests

        settings = self._settings_provider()
        base_url, model, key = resolve_credentials(settings, api_key=self._key())
        log.debug("AI 请求：服务 %s，模型 %s，消息 %d 条，图片块 %s，JSON 模式 %s，输出预算 %s token",
                  base_url, model, len(messages), "有" if has_images else "无",
                  "开" if "response_format" in payload else "关", payload.get("max_tokens"))
        if cancel is not None and cancel.is_set():
            raise VisionError("已取消")
        url = chat_completions_url(base_url)
        headers = {"Content-Type": "application/json; charset=utf-8",
                   "Authorization": "Bearer %s" % key,
                   "Accept": "application/json"}
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        session = self._session(use_proxy, proxy)
        try:
            response = session.post(url, data=body, headers=headers,
                                    timeout=float(timeout), allow_redirects=False)
        except requests.RequestException as exc:
            log.warning("AI 请求失败：连接阶段（%s），服务 %s，模型 %s",
                        _preview(exc, 160), base_url, model)
            raise VisionError("连接 AI 服务失败：%s（请检查服务地址、网络与代理设置）" % redact(exc)) from None
        finally:
            try:
                session.close()
            except Exception:  # noqa: BLE001
                pass
        if cancel is not None and cancel.is_set():
            raise VisionError("已取消")
        text = getattr(response, "text", "") or ""
        status = int(getattr(response, "status_code", 0) or 0)
        log.debug("AI 响应：HTTP %d，长度 %d，预览 %s", status, len(text), _preview(text))
        if status != 200:
            log.warning("AI 请求失败：HTTP 阶段（状态 %d），服务 %s，模型 %s，响应预览 %s",
                        status, base_url, model, _preview(text))
            raise VisionError(_friendly_http_error(status, text))
        try:
            data = json.loads(text)
        except ValueError as exc:
            log.warning("AI 响应解析失败：响应体不是 JSON（%s）；预览 %s",
                        _preview(exc, 160), _preview(text))
            raise VisionResponseError("AI 接口返回的不是 JSON：%s" % _preview(text, 160)) from None
        if isinstance(data, dict) and data.get("error"):
            problem = data["error"]
            if isinstance(problem, dict):
                problem = problem.get("message") or problem
            log.warning("AI 请求失败：服务端返回 error，服务 %s，模型 %s，提示 %s",
                        base_url, model, _preview(problem, 160))
            raise VisionError("AI 接口报错：%s" % redact(str(problem)[:300]))
        if not isinstance(data, dict) or not isinstance(data.get("choices"), list) or not data["choices"]:
            log.warning("AI 响应解析失败：缺少 choices；预览 %s", _preview(text))
            raise VisionResponseError("AI 接口没有返回 choices：%s" % _preview(text, 160))
        return data

    @staticmethod
    def _message_content(data: Dict[str, Any]) -> Any:
        """兼容旧调用方：返回第一个可用的消息字段。"""
        fields = _message_fields(data)
        for _, value in fields:
            if _content_text(value).strip():
                return value
        return fields[0][1] if fields else ""

    @staticmethod
    def _parse_response(data: Dict[str, Any]) -> List[DetectedBook]:
        """依次尝试 message.content / reasoning_content / text 等字段解析书名。

        中转站可能把 JSON 放在 content、思考文本放在 reasoning_content（或反过来）；
        只取第一个字段会误报「不是 JSON」。任一字段给出有效书名即算成功。
        """
        fields = _message_fields(data)
        failures = []
        for name, value in fields:
            text = _content_text(value)
            if not text.strip():
                log.debug("AI 响应字段 %s 为空，继续尝试其它字段", name)
                failures.append("%s=空" % name)
                continue
            try:
                return parse_books(value)
            except VisionNoBooksError:
                # JSON 合法但 books 为空：这是识别结果，不是解析失败，不用再重试其它字段。
                raise
            except VisionResponseError as exc:
                failures.append("%s=%s" % (name, str(exc)))
                log.debug("AI 响应字段 %s 未解析出书名：%s；预览 %s",
                          name, _preview(exc, 160), _preview(text))
        if not fields:
            failures.append("响应里没有 content / reasoning_content 字段")
        log.warning("AI 响应解析失败：已尝试字段 %s；结构预览 %s",
                    ", ".join(name for name, _ in fields) or "(无)",
                    _preview(json.dumps(data, ensure_ascii=False)[:1200]))
        raise VisionResponseError("模型返回的不是 JSON（已尝试 %d 个响应字段：%s）" % (
            len(fields), redact("；".join(failures))[:300]))

    @staticmethod
    def _compatible_payload(parts: Sequence[ImagePart], *, model: str,
                            extra_hint: str) -> Dict[str, Any]:
        """构造中转站兼容请求：去掉 response_format / detail，单 user 消息，放宽输出预算。"""
        messages = build_messages(parts, extra_hint=extra_hint, compact=True)
        return build_payload(model, messages, json_mode=False,
                             max_tokens=COMPAT_MAX_TOKENS)

    def recognize(self, paths: Sequence[str], *, rotate: int = 0, extra_hint: str = "",
                  cancel=None) -> List[DetectedBook]:
        """识别书架照片；返回按图中顺序、去重后的书名清单。

        首次用标准 OpenAI 视觉格式；若响应解析不出 JSON（或 400/422 因不支持
        response_format），自动用兼容格式重试一次，兼容 WorkBuddy2API-Hub 等
        带 reasoning_content 的中转站。重试最多一次，不会无限消耗 API 额度。
        """
        settings = self._settings_provider()
        base_url, model, key = resolve_credentials(settings, api_key=self._key())
        if not key:
            raise VisionConfigError("尚未填写 AI API Key：请在「设置 → AI 识别」里填写，或用环境变量 ZLIB_VISION_API_KEY")
        parts = prepare_images(paths, rotate=rotate,
                               max_side=int(getattr(settings, "vision_max_side", DEFAULT_MAX_SIDE)),
                               split=bool(getattr(settings, "vision_split", True)),
                               max_images=MAX_IMAGES)
        json_mode = bool(getattr(settings, "vision_json_mode", False))
        payload = build_payload(model, build_messages(parts, extra_hint=extra_hint),
                                json_mode=json_mode)
        log.info("AI 识别：%d 张图片分片，模型 %s，服务 %s，输出预算 %d token",
                 len(parts), model, base_url, payload["max_tokens"])
        kwargs = dict(timeout=float(getattr(settings, "vision_timeout", DEFAULT_TIMEOUT)),
                      use_proxy=bool(getattr(settings, "vision_use_proxy", False)),
                      proxy=str(getattr(settings, "proxy", "") or ""), cancel=cancel)
        try:
            data = self._post(payload, **kwargs)
        except VisionError as exc:
            # 部分中转站不认 response_format；关闭 JSON 模式自动重试一次。
            if "response_format" in payload and ("400" in str(exc) or "422" in str(exc) or "请求被拒绝" in str(exc)):
                log.info("服务端不支持 JSON 输出模式，关闭后重试一次")
                data = self._post(payload, fallback_json_off=True, **kwargs)
            else:
                raise
        try:
            books = self._parse_response(data)
        except VisionNoBooksError:
            raise
        except VisionResponseError as exc:
            # 标准格式没有拿到可解析的 JSON：换兼容请求再试一次。
            log.warning("标准响应未解析出书名（%s），改用兼容请求重试一次；服务 %s，模型 %s",
                        _preview(exc, 200), base_url, model)
            compat = self._compatible_payload(parts, model=model, extra_hint=extra_hint)
            if cancel is not None and cancel.is_set():
                raise VisionError("已取消") from None
            data = self._post(compat, **kwargs)
            books = self._parse_response(data)
        log.info("AI 识别完成：辨认出 %d 本书名", len(books))
        return books

    def close(self) -> None:
        """当前实现每次请求自建并关闭 Session；保留此方法供组合根统一清理。"""
        return None

    def test_connection(self) -> str:
        """用一条极短的文本消息验证地址 / 密钥 / 模型是否可用（不传图片、max_tokens=1）。"""
        settings = self._settings_provider()
        base_url, model, key = resolve_credentials(settings, api_key=self._key())
        if not key:
            raise VisionConfigError("请先填写 API Key")
        payload = build_payload(model, [{"role": "user", "content": "请只回复 ok"}], max_tokens=4)
        data = self._post(payload, timeout=min(30.0, float(getattr(settings, "vision_timeout", DEFAULT_TIMEOUT))),
                          use_proxy=bool(getattr(settings, "vision_use_proxy", False)),
                          proxy=str(getattr(settings, "proxy", "") or ""))
        choices = data.get("choices") or []
        if not choices:
            raise VisionResponseError("接口没有返回 choices")
        return "连接正常：%s（模型 %s）" % (base_url, model)
