"""界面层文案入口：`from ui.i18n import tr`。

实现在 `core/i18n.py`（后台任务也要能发结构化事件，所以目录不放在 ui 层）。
默认语言中文，新代码请用 `tr("key", **params)`，见 core/i18n.py 的说明。
"""
from core.i18n import available_locales, current_locale, register_catalog, set_locale, tr, tr_event

__all__ = ["tr", "tr_event", "set_locale", "current_locale", "available_locales", "register_catalog"]
