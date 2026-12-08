"""文案国际化（i18n）：UI 与后台任务共用一份 key → 文案 的目录。

现状：界面文案都是内联中文。这里给出机制而不是一次性替换：
- 新代码统一写 `tr("task.conflict", action="下载", scope=...)`；
- 老代码可以继续内联中文，逐块迁移；
- worker 里的进度消息如果要翻译，应该发**结构化事件**（`tr_event("download.skip", count=3)`），
  UI 侧再用 `tr` 渲染，而不是在后台线程里拼中文。

默认语言是中文（`ui_language` 设置项）；找不到的 key 回落到中文，中文也没有就直接返回 key，
这样"没迁移的地方"一眼能看出来，而不会显示成空白。
"""
from __future__ import annotations

import logging
from typing import Dict, Optional, Tuple

logger = logging.getLogger("manga.i18n")

DEFAULT_LOCALE = "zh"

_ZH: Dict[str, str] = {
    # ---- 任务冲突（资源锁）----
    "task.busy": "当前有任务正在执行：{name}",
    "task.conflict": "暂时不能{action}：{scope}。\n请等它结束，或先点取消按钮结束当前任务。",
    "task.target_busy": "这本漫画正在被其它任务处理，请稍后再试。",
    "scope.download": "已有下载任务在进行",
    "scope.translate": "已有翻译任务在进行",
    "scope.manga": "这本漫画正在{action}中",
    "scope.generic": "资源 {resource} 被占用",
    "catchup.conflict": "暂时不能追更：{scope}。\n请等它结束，或在卡片页/底部先结束当前任务。",
    "status.download_busy": "下载情况: 已有任务在执行（{scope}）",
    # ---- 关闭卡片页 ----
    "dialog.close_running": "《{title}》正在{what}中，是否中止任务并关闭？",
    "dialog.closing": "正在中止{what}并关闭窗口...",
    "action.download": "下载",
    "action.translate": "翻译",
    "action.chapters": "更新章节",
    # ---- 翻译重试 ----
    "translate.retry_page": "  - [{index}/{total}] 第 {attempt}/{attempts} 次重试: {name}",
    "translate.page_failed": "  - 失败: {name}（已重试 {attempts} 次，{reason}）",
    "translate.page_partial": "  - 部分完成: {name}（试了 {attempt} 次，{reason}；下次运行会自动重试这一页）",
    "translate.chapter_partial": "本章完成（{ok}/{total} 页完全成功，{partial} 页有气泡未翻译，下次会自动重试）",
    "translate.chapter_failed": "本章未完成：{failed}/{total} 页翻译失败（已重试 {attempts} 次），本章不会被标记为已翻译，下次运行会自动重试",
    "translate.stale_pages": "检测到 {count} 页上次未成功，将自动重试",
    # ---- 下载 / 封面 ----
    "download.skip_existing": "[跳过] {chapter} 已存在",
    "download.partial": "[不完整] {chapter} 只下到 {saved}/{expected} 页，已保留，可再次点击下载补全",
    "cover.not_found": "本地没有封面且不允许联网",
    "cover.no_source": "无法识别来源或目录",
    "cover.empty": "源站没有给出封面",
}

_EN: Dict[str, str] = {
    "task.busy": "Another task is running: {name}",
    "task.conflict": "Cannot {action} right now: {scope}.\nWait for it to finish, "
                     "or cancel the current task first.",
    "task.target_busy": "This manga is being processed by another task. Try again later.",
    "scope.download": "a download task is already running",
    "scope.translate": "a translation task is already running",
    "scope.manga": "this manga is being {action}",
    "scope.generic": "resource {resource} is busy",
    "catchup.conflict": "Cannot start catch-up right now: {scope}.\n"
                        "Wait for it to finish, or stop the current task first.",
    "status.download_busy": "Download: a task is already running ({scope})",
    "dialog.close_running": "《{title}》 is being {what}. Abort the task and close?",
    "dialog.closing": "Aborting {what} and closing...",
    "action.download": "downloaded",
    "action.translate": "translated",
    "action.chapters": "updated",
    "translate.retry_page": "  - [{index}/{total}] retry {attempt}/{attempts}: {name}",
    "translate.page_failed": "  - failed: {name} (after {attempts} attempts, {reason})",
    "translate.page_partial": "  - partial: {name} (after {attempt} attempts, {reason}; will retry)",
    "translate.chapter_partial": "Chapter done ({ok}/{total} pages fully ok, {partial} partial, will retry)",
    "translate.chapter_failed": "Chapter incomplete: {failed}/{total} pages failed; not marked as "
                                "translated, will retry next run",
    "translate.stale_pages": "{count} page(s) failed last time, retrying automatically",
    "download.skip_existing": "[skip] {chapter} already exists",
    "download.partial": "[partial] {chapter}: {saved}/{expected} pages kept",
    "cover.not_found": "no local cover and network access is disabled",
    "cover.no_source": "cannot resolve source or folder",
    "cover.empty": "no cover returned by the source",
}

_CATALOGS: Dict[str, Dict[str, str]] = {DEFAULT_LOCALE: _ZH, "en": _EN}
_state: Dict[str, Optional[str]] = {"locale": None}


def available_locales() -> Tuple[str, ...]:
    return tuple(_CATALOGS.keys())


def register_catalog(locale: str, mapping: Dict[str, str]) -> None:
    """注册/补充一份文案（插件或新语言用）。"""
    catalog = _CATALOGS.setdefault(str(locale), {})
    catalog.update({str(key): str(value) for key, value in (mapping or {}).items()})


def _settings_locale() -> str:
    try:
        from core.database import db
        return db.get_setting("ui_language", DEFAULT_LOCALE) or DEFAULT_LOCALE
    except Exception:      # noqa: BLE001  读不到设置就用默认语言
        return DEFAULT_LOCALE


def set_locale(locale: Optional[str]) -> str:
    """显式指定语言；传 None 表示回到"跟随设置"。"""
    _state["locale"] = str(locale) if locale else None
    return current_locale()


def current_locale() -> str:
    locale = _state["locale"] or _settings_locale()
    if locale not in _CATALOGS:
        logger.debug("没有 %s 的文案，回落到 %s", locale, DEFAULT_LOCALE)
        return DEFAULT_LOCALE
    return locale


def tr(key: str, **params) -> str:
    """取一条文案并格式化；缺 key 时回落中文，再缺就原样返回 key。"""
    for locale in (current_locale(), DEFAULT_LOCALE):
        template = _CATALOGS.get(locale, {}).get(key)
        if template is None:
            continue
        if not params:
            return template
        try:
            return template.format(**params)
        except (KeyError, IndexError):
            logger.warning("文案 %s 缺少参数：%s", key, sorted(params))
            return template
    return key


def has_key(key: str, locale: Optional[str] = None) -> bool:
    return key in _CATALOGS.get(locale or current_locale(), {})


def tr_event(kind: str, **params) -> Tuple[str, dict]:
    """后台任务发结构化事件：UI 侧用 `tr(*event)` 渲染（后台线程不拼中文）。"""
    return (kind, params)
