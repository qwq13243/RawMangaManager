# -*- coding: utf-8 -*-
"""只读诊断：对比"水位线"规则与"补缺口"规则下每本漫画各要下多少章。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from app.services.tasks import Scope, TaskContext, TaskKind, build_tasks, download_watermark
from core.database import db

rows = []
for m in db.get_all_manga():
    chapters = db.get_chapters(m[0])
    if not chapters:
        continue
    watermark = download_watermark(chapters)
    new_rule = build_tasks(chapters, TaskKind.DOWNLOAD, Scope.CATCHUP, watermark=watermark)
    old_rule = build_tasks(chapters, TaskKind.DOWNLOAD, Scope.CATCHUP)
    total = len(chapters)
    downloaded = sum(1 for c in chapters if c[4] == 1)
    newest = chapters[0][9]
    rows.append((m[0], m[1] or m[3] or "", total, downloaded, newest, watermark,
                 len(new_rule), len(old_rule)))

print(f"{'id':>3} {'漫画':<26} {'章数':>5} {'已下载':>6} {'最新':>7} {'水位线':>7} {'新规则':>6} {'旧规则':>6}")
for manga_id, title, total, downloaded, newest, watermark, new_n, old_n in rows:
    print(f"{manga_id:>3} {title[:24]:<26} {total:>5} {downloaded:>6} {newest:>7} "
          f"{str(watermark):>7} {new_n:>6} {old_n:>6}")
print(f"\n合计：新规则 {sum(r[6] for r in rows)} 章，旧规则（补缺口）{sum(r[7] for r in rows)} 章")
