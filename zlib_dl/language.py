# -*- coding: utf-8 -*-
"""中文简体/繁体二次判定。

Z-Library 的 language 字段只写 "Chinese"，无法区分简繁。策略：
1) 服务端明确标 English、Japanese 等 → 使用对应语言分类；
2) Chinese/zh → 用特征字统计：书名 + 简介 + 出版社 + 作者；
3) 无法确定 → zh-unknown（界面显示“中文（未确定简繁）”），**不参与过滤剔除**。

特征字表只收录“简体独有/繁体独有”的高频字（成对的繁简字形）。
刻意排除「后/後」「里/裡」这类两边都可能出现的字，避免把繁体书误判成简体。
统计的是出现次数，不是是否出现。
"""

from __future__ import annotations

from typing import Optional

from . import config

# 简体独有字形（成对：简体字 → 繁体字不使用该码位）
_SIMPLIFIED_MARKERS = (
    "们这说国学汉书体与为无来历发义会应门见问间听点么东头觉爱语电"
    "车马鸟鱼龙岁万专页风飞齐齿韦贝长隶麦黄龟"
    "详观规视现检简约级纪纯纸线练组织终结继绩绪续绿"
    "将壮声条报担拟拥择挂挤换据摄摆摇"
    "网华单卖买团园张弯弹开众优伟传伤价从仅亲"
    "输转较轮软轻载辆辑辞边过运还进远连迟适选"
    "读课谁调谈请诸诺谋谓谜谢谦谱认让论训议记讲"
    "贝财责贤败账货质贩贪贫购贮贯贴贵贷贸费贺资"
    "贷贱赋赌赏赐赔赖赚赛赞赠赢"
)

# 繁体独有字形（与上面一一对应）
_TRADITIONAL_MARKERS = (
    "們這說國學漢書體與為無來歷發義會應門見問間聽點麼東頭覺愛語電"
    "車馬鳥魚龍歲萬專頁風飛齊齒韋貝長隸麥黃龜"
    "詳觀規視現檢簡約級紀純紙線練組織終結繼績緒續綠"
    "將壯聲條報擔擬擁擇掛擠換據攝擺搖"
    "網華單賣買團園張彎彈開眾優偉傳傷價從僅親"
    "輸轉較輪軟輕載輛輯辭邊過運還進遠連遲適選"
    "讀課誰調談請諸諾謀謂謎謝謙譜認讓論訓議記講"
    "貝財責賢敗賬貨質販貪貧購貯貫貼貴貸貿費賀資"
    "貸賤賦賭賞賜賠賴賺賽贊贈贏"
)


def _count(text: str, chars: str) -> int:
    return sum(text.count(char) for char in chars)


def _pair_count(text: str) -> tuple:
    simplified = _count(text, _SIMPLIFIED_MARKERS)
    traditional = _count(text, _TRADITIONAL_MARKERS)
    return simplified, traditional


def detect_chinese_variant(text: str) -> Optional[str]:
    """返回 zh-Hans / zh-Hant / None（无法判定）。text 为空也返回 None。"""
    if not text:
        return None
    simplified, traditional = _pair_count(text)
    if simplified == 0 and traditional == 0:
        return None
    if simplified > traditional:
        return config.LANGUAGE_ZH_HANS
    if traditional > simplified:
        return config.LANGUAGE_ZH_HANT
    return None


def is_chinese_language(language: str) -> bool:
    text = (language or "").strip().lower()
    return text in ("chinese", "zh", "zh-cn", "zh-tw", "zh-hans", "zh-hant", "中文",
                    "traditional chinese", "chinese (traditional)", "繁體中文", "繁体中文",
                    "simplified chinese", "chinese (simplified)", "简体中文")


def classify_language(language: str, *, title: str = "", description: str = "",
                     publisher: str = "", author: str = "") -> str:
    """返回 config.LANGUAGE_* 之一。"""
    text = (language or "").strip().lower()
    if text in ("traditional chinese", "chinese (traditional)", "繁體中文", "繁体中文"):
        return config.LANGUAGE_ZH_HANT
    if text in ("simplified chinese", "chinese (simplified)", "简体中文"):
        return config.LANGUAGE_ZH_HANS
    sample = " ".join(part for part in (title, description, publisher, author) if part)
    if is_chinese_language(language):
        return detect_chinese_variant(sample) or config.LANGUAGE_ZH_UNKNOWN
    if not text:
        return detect_chinese_variant(sample) or config.LANGUAGE_OTHER
    if text.startswith("english") or text in ("en", "en-us", "en-gb"):
        return config.LANGUAGE_EN
    aliases = {
        "japanese": config.LANGUAGE_JA, "ja": config.LANGUAGE_JA, "jpn": config.LANGUAGE_JA,
        "日本語": config.LANGUAGE_JA, "日文": config.LANGUAGE_JA,
        "german": config.LANGUAGE_DE, "de": config.LANGUAGE_DE, "deu": config.LANGUAGE_DE,
        "ger": config.LANGUAGE_DE, "deutsch": config.LANGUAGE_DE, "德文": config.LANGUAGE_DE,
        "french": config.LANGUAGE_FR, "fr": config.LANGUAGE_FR, "fra": config.LANGUAGE_FR,
        "fre": config.LANGUAGE_FR, "français": config.LANGUAGE_FR, "法文": config.LANGUAGE_FR,
        "spanish": config.LANGUAGE_ES, "es": config.LANGUAGE_ES, "spa": config.LANGUAGE_ES,
        "español": config.LANGUAGE_ES, "西班牙文": config.LANGUAGE_ES,
        "korean": config.LANGUAGE_KO, "ko": config.LANGUAGE_KO, "kor": config.LANGUAGE_KO,
        "한국어": config.LANGUAGE_KO, "韩文": config.LANGUAGE_KO, "韓文": config.LANGUAGE_KO,
    }
    code = aliases.get(text) or aliases.get(text.replace("_", "-").split("-", 1)[0])
    if code:
        return code
    return config.LANGUAGE_OTHER


def matches_filter(classified: str, wanted: str) -> bool:
    """语言筛选：未确定简繁的中文在两种中文筛选下都保留，避免误杀。"""
    if not wanted or wanted == config.LANGUAGE_ALL:
        return True
    if wanted in (config.LANGUAGE_ZH_HANS, config.LANGUAGE_ZH_HANT):
        return classified in (wanted, config.LANGUAGE_ZH_UNKNOWN)
    return classified == wanted
