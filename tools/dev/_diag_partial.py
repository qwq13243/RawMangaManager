# -*- coding: utf-8 -*-
"""临时诊断（只动 tmp_check/test.db 副本）：模拟"374 话只翻了 2/12 页"，
验证它会不会留在翻译队列里继续翻、后面的章节会不会照常翻。"""
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

DB_COPY = os.path.join(ROOT, "tmp_check", "test.db")
con = sqlite3.connect(DB_COPY)
# 374 话：生肉 12 页、翻译图 10 页（磁盘上确实只翻了一部分）
con.execute("UPDATE chapters SET is_translated=1, page_total=12, page_downloaded=12, "
            "page_translated=10 WHERE manga_id=55 AND chapter_num=374")
con.commit()
con.close()

from core.db.connection import Database  # noqa: E402
from core.db import Repositories  # noqa: E402
from app.services import tasks as T  # noqa: E402

database = Database(DB_COPY)
repos = Repositories(database)
detail = repos.manga.detail(55)
folder = str(detail["folder_name"] or detail["title_romaji"] or "")
full = os.path.join(repos.settings.get("base_dir", ""), folder)
chapters = repos.chapters.list_legacy(55)
context = T.TaskContext(base_dir=full, manga_title="测试", manga_id=55)

wm = T.translate_watermark(chapters, base_dir=full, manga_title="测试")
tasks = T.build_tasks(chapters, T.TaskKind.TRANSLATE, T.Scope.CATCHUP, context=context,
                      translate_watermark=wm)
print(f"翻译水位线 = {wm}")
print(f"待翻章节 = {[t.chapter_str for t in tasks]}")
for task in tasks:
    print(f"  {task.chapter_str}: 磁盘 生肉={task.raw_images} 翻译={task.trans_images} "
          f"库 {task.page_translated}/{task.page_total} 页")
chapter_374 = next(c for c in chapters if float(c[9]) == 374.0)
print("库里 chapter_num=374 的行:", [(c[0], c[1], c[4], c[7]) for c in chapters
                                     if float(c[9]) == 374.0])
task_374 = T.to_chapter_task(chapter_374, T.TaskKind.TRANSLATE, context, verify_disk=True)
print(f"Ch.374 id={task_374.chapter_id}：库 {task_374.page_translated}/{task_374.page_total} 页 "
      f"is_translated={task_374.is_translated} 真的翻完={task_374.really_translated()} "
      f"要重翻={'是' if any(t.chapter_id == task_374.chapter_id for t in tasks) else '否'} "
      f"水位线对比 {task_374.chapter_num} <= {wm} → {T._below_watermark(task_374, None, wm)}")
print("磁盘上 374 的翻译目录:", os.path.join(full, "第374話", "第374話", "Trans_第374話"), 
      "存在=", os.path.isdir(os.path.join(full, "第374話", "第374話", "Trans_第374話")))

