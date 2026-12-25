"""Review releases discovered after subscription, including watermark catch-up and pending translations."""
import os
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QLabel, QListWidget,
                               QListWidgetItem, QVBoxLayout, QCheckBox, QMessageBox)
from app.services.tasks import Scope, TaskContext, TaskKind, build_tasks, download_watermark
from core.sources.originals import VOLUMES


def pending_releases(db):
    """汇总所有待追更条目：
    1. 订阅后新发现的章节（new_release=1 且未下载）；
    2. 已有下载记录（存在追更水位线）的追更漫画中，高于水位线的未下载章节（兼容老库迁移）；
    3. 已下载但尚未机翻、且高于翻译水位线的日漫章节（stage='translate'）。
    初次订阅尚无下载记录的作品仍只建立目录，不会一口气拉取全部历史章节。
    """
    rows = []
    seen_ids = set()
    raw_rows = db._database.query("""
        SELECT c.id, c.source_site, c.title_original, c.chapter_str, m.id AS mid,
               COALESCE(NULLIF(m.title_zh,''),NULLIF(m.title_jp,''),m.title_romaji) AS book
        FROM chapters c JOIN manga m ON c.manga_id=m.id
        WHERE m.is_following=1 AND c.new_release=1 AND c.is_downloaded=0 AND c.url!=''
              AND COALESCE(c.is_outlier, 0)=0
        ORDER BY m.sort_order, m.id, c.chapter_num DESC, c.id DESC
    """)
    for row in raw_rows:
        item = dict(row)
        item["stage"] = "download"
        rows.append(item)
        seen_ids.add(int(item["id"]))

    base_dir = db.get_setting("base_dir") or ""
    for m in db.get_all_manga():
        if len(m) > 5 and m[5] == 0:
            continue
        mid = int(m[0])
        detail = db.get_manga_detail(mid)
        if detail is None:
            continue
        book = detail["title_zh"] or detail["title_jp"] or detail["title_romaji"] or f"#{mid}"
        folder = detail["folder_name"] or detail["title_romaji"] or ""
        full_path = os.path.join(base_dir, folder) if (base_dir and folder) else ""
        chapters = db.get_chapter_models(mid)
        if not chapters:
            continue
        ctx = TaskContext(base_dir=full_path, manga_title=book, manga_id=mid)

        wm = download_watermark(chapters, base_dir=full_path, manga_title=book)
        if wm is not None:
            for task in build_tasks(chapters, TaskKind.DOWNLOAD, Scope.CATCHUP, context=ctx, watermark=wm):
                if task.chapter_id in seen_ids:
                    continue
                rows.append({
                    "id": task.chapter_id,
                    "source_site": task.source,
                    "title_original": task.title,
                    "chapter_str": task.chapter_str,
                    "mid": mid,
                    "book": book,
                    "stage": "download",
                })
                seen_ids.add(task.chapter_id)

        trans_candidates = [cap for cap in chapters if cap.source != "naverko"]
        for task in build_tasks(trans_candidates, TaskKind.TRANSLATE, Scope.CATCHUP, context=ctx):
            if task.chapter_id in seen_ids:
                continue
            rows.append({
                "id": task.chapter_id,
                "source_site": task.source,
                "title_original": task.title,
                "chapter_str": task.chapter_str,
                "mid": mid,
                "book": book,
                "stage": "translate",
            })
            seen_ids.add(task.chapter_id)

    return rows


def review(parent, db):
    rows = pending_releases(db)
    if not rows:
        QMessageBox.information(parent, "追更清单", "当前没有待下载或待翻译的新章节。初次订阅只建立目录，历史章节可在详情页选择。")
        return
    dialog = QDialog(parent)
    dialog.setWindowTitle("追更清单")
    dialog.resize(640, 480)
    layout = QVBoxLayout(dialog)
    latest = getattr(getattr(parent, "update_worker", None), "result", None)
    status = (latest.summary + "。") if latest else ""
    dl_count = sum(1 for r in rows if r.get("stage", "download") == "download")
    tr_count = sum(1 for r in rows if r.get("stage") == "translate")
    parts = []
    if dl_count:
        parts.append(f"待下载 {dl_count} 话")
    if tr_count:
        parts.append(f"已下载待机翻 {tr_count} 话")
    summary_text = "、".join(parts) or f"共 {len(rows)} 条"
    label = QLabel(f"{status}{summary_text}。卷包请在作品详情页确认链接。")
    label.setWordWrap(True)
    layout.addWidget(label)
    items = QListWidget()
    layout.addWidget(items)
    from core.sources import registry
    labels = {a.key: a.label.split(" · ")[0] for a in registry.all()}
    choices = []
    for row in rows:
        stage = row.get("stage", "download")
        volume = stage == "download" and row["source_site"] in VOLUMES
        source = labels.get(row["source_site"], row["source_site"])
        prefix = "卷包   " if volume else ("[待机翻] " if stage == "translate" else "")
        text = f"{row['book']}   ·   {row['title_original'] or row['chapter_str']}   /   {source}"
        item = QListWidgetItem(prefix + text, items)
        if volume:
            item.setFlags(Qt.NoItemFlags)
        else:
            item.setCheckState(Qt.Checked)
            choices.append((item, row["id"]))
    translate = QCheckBox("同时机翻勾选的日漫章节（下载完成后自动衔接翻译）")
    translate.setChecked(db.get_setting("catchup_auto_translate", "1") != "0")
    layout.addWidget(translate)
    buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
    ok_btn = buttons.button(QDialogButtonBox.Ok)
    ok_btn.setText("开始追更（下载/翻译）" if translate.isChecked() else "下载所选")
    ok_btn.setEnabled(bool(choices))
    translate.toggled.connect(
        lambda checked: ok_btn.setText("开始追更（下载/翻译）" if checked else "下载所选")
    )
    buttons.button(QDialogButtonBox.Cancel).setText("稍后")
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    if dialog.exec() == QDialog.Accepted:
        db.set_setting("catchup_auto_translate", "1" if translate.isChecked() else "0")
        selected = {cid for item, cid in choices if item.checkState() == Qt.Checked}
        if selected:
            parent.run_catch_up(selected, translate.isChecked())
