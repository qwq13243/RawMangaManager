# -*- coding: utf-8 -*-
"""只读诊断：把"水位线规则到底会下什么/翻什么"摊开看。

对每本漫画打印：章节数、所有被标记为"已下载"的话数、下载水位线与翻译水位线、
按新规则会下的章节、以及按翻译水位线还会翻哪些章节。
用法：python tools\\dev\\catchup_diag.py [manga_id ...]
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from app.services.tasks import (Scope, TaskContext, TaskKind, build_tasks, download_watermark,
                                translate_watermark)
from core.database import db

only = [int(x) for x in sys.argv[1:] if x.isdigit()]


def fmt(values):
    out = []
    for value in values:
        out.append(str(int(value)) if float(value).is_integer() else str(value))
    return ",".join(out)


for m in db.get_all_manga():
    manga_id = m[0]
    if only and manga_id not in only:
        continue
    chapters = db.get_chapters(manga_id)
    if not chapters:
        continue
    detail = db.get_manga_detail(manga_id)
    folder = str(detail["folder_name"] or detail["title_romaji"] or "")
    full_path = os.path.join(db.get_setting("base_dir") or "", folder) if folder else ""
    downloaded = [(c[0], c[9], c[5], c[2]) for c in chapters if c[4] == 1]
    numbers = sorted((c[9] for c in chapters), reverse=True)
    context = TaskContext(base_dir=full_path or "x", manga_title="x", manga_id=manga_id)
    watermark = download_watermark(chapters)
    disk_watermark = download_watermark(chapters, base_dir=full_path)
    tasks = build_tasks(chapters, TaskKind.DOWNLOAD, Scope.CATCHUP, context=context,
                        watermark=disk_watermark)
    old_tasks = build_tasks(chapters, TaskKind.DOWNLOAD, Scope.CATCHUP, context=context)
    print("=" * 100)
    print(f"漫画 {manga_id} {m[1] or m[3]}")
    print(f"  章节数 {len(chapters)}  话数区间 {fmt([numbers[-1]])}~{fmt([numbers[0]])}  "
          f"水位线(库里) {fmt([watermark]) if watermark is not None else 'None'}  "
          f"水位线(含磁盘兜底) {fmt([disk_watermark]) if disk_watermark is not None else 'None'}")
    print(f"  标记已下载 {len(downloaded)} 章：{fmt([d[1] for d in downloaded][:12])}")
    for cap_id, number, path, title in downloaded[:12]:
        exists = bool(path) and os.path.exists(path)
        print(f"      Ch.{fmt([number])} id={cap_id} 目录存在={exists} path={path or '(空)'}")
    got = [t.chapter_num for t in tasks]
    print(f"  实际要下 {len(tasks)} 章："
          f"{fmt(got[:5])} ... {fmt(got[-3:]) if got else ''}")
    print(f"  旧规则(不设水位线) 要下 {len(old_tasks)} 章")
    trans_watermark = translate_watermark(chapters, base_dir=full_path)
    trans_tasks = build_tasks(chapters, TaskKind.TRANSLATE, Scope.CATCHUP, context=context,
                              translate_watermark=trans_watermark)
    trans_old = build_tasks(chapters, TaskKind.TRANSLATE, Scope.CATCHUP, context=context)
    trans_got = [t.chapter_num for t in trans_tasks]
    print(f"  翻译水位线 {fmt([trans_watermark]) if trans_watermark is not None else 'None'}  "
          f"实际要翻 {len(trans_tasks)} 章："
          f"{fmt(trans_got[:5])} ... {fmt(trans_got[-3:]) if trans_got else ''}"
          f"（旧规则 {len(trans_old)} 章）")
