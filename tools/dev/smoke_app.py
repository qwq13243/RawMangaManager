# -*- coding: utf-8 -*-
"""启动/界面冒烟：用离屏 Qt 打开主界面与详情页，检查卡片一致性并给出耗时。

用法（在项目根目录）：
    set QT_QPA_PLATFORM=offscreen && python tools/dev/smoke_app.py [--with-cover]

默认不联网（封面队列被替换成空操作），`--with-cover` 时才允许真的去源站补封面。
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QMessageBox      # noqa: E402

for _name in ("information", "warning", "critical"):
    setattr(QMessageBox, _name, staticmethod(lambda *a, **k: QMessageBox.Ok))
QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.Yes)

from core.database import db                                 # noqa: E402

app = QApplication.instance() or QApplication(sys.argv)

started = time.time()
from ui.main_window import MainWindow                        # noqa: E402
window = MainWindow()
window.show()
app.processEvents()
startup = time.time() - started
print(f"[INFO] 主界面构建耗时 {startup:.2f}s，卡片 {len(window.current_cards)} 张")

if "--with-cover" not in sys.argv:
    window._schedule_cover_fetch = lambda tasks=None: None

mismatch = 0
for card in window.current_cards:
    detail = db.get_manga_detail(card.manga_id)
    real = (detail["title_zh"] or detail["title_jp"] or detail["title_romaji"] or "")
    if (card._state.get("title") or "") != real:
        mismatch += 1
print(f"[{'OK' if mismatch == 0 else 'FAIL'}] 卡片与数据库一致：{mismatch} 张不匹配")

mangas = db.get_all_manga()
if mangas:
    manga_id = mangas[0][0]
    from ui.dialogs import DetailDialog                       # noqa: E402
    dialog = DetailDialog(manga_id)
    dialog._cover_fetching = True
    dialog.fetch_cover_from_source = lambda manual=False: None
    started = time.time()
    dialog.show()
    app.processEvents()
    print(f"[INFO] 详情页打开耗时 {time.time() - started:.2f}s，章节 {dialog.list_widget.count()} 条")
    dialog.close()

# 任务构建（一键追更口径）不该报错
from app.services.tasks import Scope, TaskContext, TaskKind, build_tasks, download_watermark   # noqa: E402
chapters = db.get_chapters(mangas[0][0]) if mangas else []
context = TaskContext(base_dir=os.path.join(db.get_setting("base_dir"), "x"),
                      manga_title="x", manga_id=mangas[0][0] if mangas else 0)
watermark = download_watermark(chapters)
tasks = build_tasks(chapters, TaskKind.DOWNLOAD, Scope.CATCHUP, context=context,
                    watermark=watermark)
print(f"[INFO] 追更任务构建：{len(tasks)} 章待下载（共 {len(chapters)} 章，水位线 {watermark}）")

from app.services.covers import CoverService                 # noqa: E402
print(f"[INFO] 封面候选（第一本）：{[c.kind for c in CoverService.candidates(mangas[0][0])] if mangas else []}")

window.close()
print("[DONE] 冒烟通过" if mismatch == 0 else "[DONE] 有失败项")
sys.exit(1 if mismatch else 0)
