"""设置项 schema：键名、类型、默认值集中在这里。

旧实现把默认值写死在 database.py 的 init_db 里，读取处到处做字符串转换
（`db.get_setting("x", "1") == "1"` / `int(...)`）。这里给一个类型化的入口，
后续新增设置只改这张表 + 设置页 schema。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Dict, Optional

BOOL_TRUE = {"1", "true", "yes", "on", "y", "t"}


@dataclass(frozen=True)
class SettingSpec:
    key: str
    kind: type                      # str / int / float / bool / dict / list
    default: Any
    legacy_keys: tuple = ()          # 老键名，读取时回落到这些键

    def coerce(self, raw: Any) -> Any:
        if raw is None:
            return self.default
        try:
            if self.kind is bool:
                if isinstance(raw, bool):
                    return raw
                return str(raw).strip().lower() in BOOL_TRUE
            if self.kind is int:
                return int(float(str(raw).strip()))
            if self.kind is float:
                return float(str(raw).strip())
            if self.kind in (dict, list):
                if isinstance(raw, (dict, list)):
                    return raw
                text = str(raw).strip()
                return json.loads(text) if text else self.default
            return str(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            return self.default

    def dump(self, value: Any) -> str:
        if self.kind in (dict, list):
            return json.dumps(value, ensure_ascii=False)
        if self.kind is bool:
            return "1" if value else "0"
        return str(value)


SETTINGS_SCHEMA: Dict[str, SettingSpec] = {}


def register(key: str, kind: type, default: Any = "", legacy_keys: tuple = ()) -> SettingSpec:
    spec = SettingSpec(key=key, kind=kind, default=default, legacy_keys=legacy_keys)
    SETTINGS_SCHEMA[key] = spec
    return spec


def spec_of(key: str) -> Optional[SettingSpec]:
    return SETTINGS_SCHEMA.get(key)


def coerce_value(key: str, raw: Any) -> Any:
    spec = spec_of(key)
    return spec.coerce(raw) if spec else raw


REMOTE_DOMAINS_DEFAULT_URL = "https://raw.githubusercontent.com/qwq13243/RawMangaManager/main/domains.json"

# ---------------------------------------------------------------- 设置项登记表
# kind 只用于类型化读取；default 与历史上 init_db 里的默认值保持一致。
_CHECKS = (
    ("remote_domains_url", str, REMOTE_DOMAINS_DEFAULT_URL),
    ("remote_domains_auto_sync", bool, True),
    ("http_proxy", str, ""),
    ("base_dir", str, ""),                       # 真正默认值在 default_settings() 里按系统目录计算
    ("translator_path", str, ""),
    ("translator_args", str, "-input {path}"),
    ("max_workers", int, 1),
    ("download_concurrency", int, 5),
    ("retry_count", int, 3),
    ("timeout", int, 60),
    ("reader_window_geometry", str, ""),
    ("reader_direction", str, "rtl"),            # rtl(从右向左) / ltr(从左向右) / vertical(向下翻阅)
    ("confirm_retranslate_chapter", bool, True), # 重新翻译已翻译章节前弹窗确认
    ("saber_model_provider", str, "siliconflow"),
    ("saber_api_key", str, ""),
    ("saber_base_url", str, "https://api.siliconflow.cn/v1"),
    ("saber_model_name", str, "Qwen/Qwen2.5-7B-Instruct"),
    ("saber_model_list", list, []),
    ("saber_detector_model", str, "default"),    # default(DBNet 精确掩膜) / rtdetr(RT-DETR 极速气泡)
    ("saber_detect_size", int, 1536),            # DBNet 检测分辨率 (1024 / 1536 / 2048)
    ("saber_detect_expand_global", int, 0),
    ("saber_detect_expand_top", int, 0),
    ("saber_detect_expand_bottom", int, 0),
    ("saber_detect_expand_left", int, 0),
    ("saber_detect_expand_right", int, 0),
    ("saber_mask_dilate_size", int, 10),
    ("saber_mask_box_expand_ratio", int, 20),
    ("saber_use_lama", bool, True),
    ("saber_max_retries", int, 3),
    ("saber_rpm_limit", int, 60),
    ("saber_low_rpm_mode", bool, False),
    ("saber_auto_glossary", bool, False),  # 需要明确启用额外的模型调用
    ("saber_glossary_api_enabled", bool, False), # 启用独立的术语表/联网查译名专用 API
    ("saber_glossary_provider", str, "custom"),
    ("saber_glossary_base_url", str, ""),
    ("saber_glossary_api_key", str, ""),
    ("saber_glossary_model_name", str, ""),
    ("saber_glossary_model_list", list, []),
    ("saber_glossary_web_search", bool, True),   # 专用术语 API 是否自带联网搜索能力
    ("saber_glossary_proxy", str, ""),           # 术语表联网查询/Bangumi/专用 API 代理地址
    ("saber_render_auto_font", bool, True),
    ("saber_render_font_min", int, 14),
    ("saber_render_font_max", int, 42),
    ("saber_translate_item_retries", int, 2),   # 批量里失败条目的逐条重试轮数
    ("saber_translate_page_retries", int, 2),   # 整页翻译失败后的重试次数
    ("ui_language", str, "zh"),                 # 界面语言（i18n 目录见 core/i18n.py）
    ("download_concurrency", int, 5),           # 图片并发下载数（DownloadPolicy）
    ("download_split_long_images", str, "1"),   # 长条图是否按比例切开
)
for _key, _kind, _default in _CHECKS:
    register(_key, _kind, _default)


def default_settings() -> Dict[str, str]:
    """首次建库时写入的设置默认值（字符串形式，与历史行为一致）。"""
    # 延迟导入 Qt：只有在真正需要"默认下载目录"时才用系统目录 API
    try:
        from PySide6.QtCore import QStandardPaths
        documents = QStandardPaths.writableLocation(QStandardPaths.DocumentsLocation)
    except Exception:
        import os
        documents = os.path.join(os.path.expanduser("~"), "Documents")

    values = {
        "base_dir": f"{documents}/MangaDownloads" if documents else "MangaDownloads",
        "max_workers": "1",     # 爬虫通常单线程稳定
        "retry_count": "3",
        "timeout": "60",
        "reader_window_geometry": "",
        "saber_use_lama": "1",
    }
    for key, spec in SETTINGS_SCHEMA.items():
        if key in values:
            continue
        values[key] = spec.dump(spec.default)
    return values
