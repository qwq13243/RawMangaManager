"""i18n 测试：文案目录、回落到中文、缺 key 的行为、结构化事件。

不联网、不碰真库（语言设置用临时库验证）。
"""
from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.database import DBHelper, reset_db, set_db
from core.db import SettingsRepo
from core.i18n import (DEFAULT_LOCALE, available_locales, current_locale, has_key,
                       register_catalog, set_locale, tr, tr_event)
from core.tasks import describe_scope


def test_default_locale_is_chinese():
    set_locale(None)
    assert DEFAULT_LOCALE == "zh"
    assert current_locale() == "zh"
    assert "zh" in available_locales()
    assert tr("action.download") == "下载"
    assert tr("scope.translate") == "已有翻译任务在进行"


def test_missing_key_falls_back_to_key_and_reports():
    set_locale("en")
    try:
        assert tr("这个.key.不存在") == "这个.key.不存在", "缺 key 要原样返回，不能显示空白"
        assert has_key("scope.download") and not has_key("nope.key")
    finally:
        set_locale("zh")


def test_locale_switch_and_partial_catalog():
    set_locale("en")
    try:
        assert tr("scope.download") == "a download task is already running"
        # 英文目录没有的 key 要回落中文，而不是显示 key
        register_catalog("en", {"extra.key": "extra"})
        assert tr("extra.key") == "extra"
        assert tr("action.chapters") == "updated"
    finally:
        set_locale("zh")


def test_params_and_bad_params():
    text = tr("task.conflict", action="下载", scope="已有下载任务在进行")
    assert "下载" in text and "已有下载任务在进行" in text and "{" not in text
    # 参数缺失时不能抛异常（界面还在等这句话）
    assert "暂时不能" in tr("task.conflict", action="下载")


def test_locale_follows_setting():
    tmp = tempfile.mkdtemp(prefix="rmm_i18n_")
    helper = DBHelper(os.path.join(tmp, "i18n.db"))
    import core.i18n as i18n
    original = i18n._settings_locale
    i18n._settings_locale = lambda: SettingsRepo(helper._database).get("ui_language", "zh")
    try:
        SettingsRepo(helper._database).set("ui_language", "en")
        set_locale(None)
        assert current_locale() == "en", "语言要跟随设置项"
        assert tr("action.translate") == "translated"
    finally:
        i18n._settings_locale = original
        set_locale("zh")
        reset_db()


def test_unsupported_locale_falls_back():
    set_locale("ja")
    try:
        assert current_locale() == "zh", "没有这个语言的文案就回落中文"
        assert tr("action.download") == "下载"
    finally:
        set_locale("zh")


def test_describe_scope_uses_catalog():
    assert describe_scope("download") == "已有下载任务在进行"
    assert describe_scope("translate") == "已有翻译任务在进行"
    assert describe_scope("manga:7:download") == "这本漫画正在下载中"
    assert describe_scope("manga:7:translate") == "这本漫画正在翻译中"
    assert "被占用" in describe_scope("some:other:key")


def test_structured_events_for_workers():
    event, params = tr_event("download.skip_existing", chapter="Ch.1")
    assert event == "download.skip_existing" and params == {"chapter": "Ch.1"}
    assert "Ch.1" in tr(event, **params), "后台发 key，界面侧用 tr 渲染"


def _run_all():
    tests = [value for name, value in sorted(globals().items())
             if name.startswith("test_") and callable(value)]
    failed = 0
    for test in tests:
        try:
            test()
            print(f"  [PASS] {test.__name__}")
        except AssertionError as error:
            failed += 1
            print(f"  [FAIL] {test.__name__}: {error}")
        except Exception as error:      # noqa: BLE001
            failed += 1
            print(f"  [ERROR] {test.__name__}: {type(error).__name__}: {error}")
    print(f"\n{len(tests) - failed}/{len(tests)} 项通过")
    return failed


if __name__ == "__main__":
    sys.exit(1 if _run_all() else 0)
