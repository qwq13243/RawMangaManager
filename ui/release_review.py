"""Review releases discovered after subscription, including backfilled specials."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QLabel, QListWidget,
                               QListWidgetItem, QVBoxLayout, QCheckBox, QMessageBox)
from core.sources.originals import VOLUMES


def pending_releases(db):
    return db._database.query("""
        SELECT c.id, c.source_site, c.title_original, c.chapter_str, m.id AS mid,
               COALESCE(NULLIF(m.title_zh,''),NULLIF(m.title_jp,''),m.title_romaji) AS book
        FROM chapters c JOIN manga m ON c.manga_id=m.id
        WHERE m.is_following=1 AND c.new_release=1 AND c.is_downloaded=0 AND c.url!=''
        ORDER BY m.sort_order, m.id, c.chapter_num DESC, c.id DESC
    """)


def review(parent, db):
    rows = pending_releases(db)
    if not rows:
        QMessageBox.information(parent, "追更清单", "当前没有待取的新条目。初次订阅只建立目录，历史章节可在详情页选择。")
        return
    dialog = QDialog(parent)
    dialog.setWindowTitle("追更清单")
    dialog.resize(620, 460)
    layout = QVBoxLayout(dialog)
    latest = getattr(getattr(parent, "update_worker", None), "result", None)
    status = (latest.summary + "。") if latest else ""
    label = QLabel(status + f"共 {len(rows)} 条新增或上次未取的记录。卷包请在作品详情页确认链接。")
    label.setWordWrap(True)
    layout.addWidget(label)
    items = QListWidget()
    layout.addWidget(items)
    from core.sources import registry
    labels = {a.key: a.label.split(" · ")[0] for a in registry.all()}
    choices = []
    for row in rows:
        volume = row['source_site'] in VOLUMES
        source = labels.get(row["source_site"], row["source_site"])
        text = f"{row['book']}   ·   {row['title_original'] or row['chapter_str']}   /   {source}"
        item = QListWidgetItem(("卷包   " if volume else "") + text, items)
        if volume:
            item.setFlags(Qt.NoItemFlags)
        else:
            item.setCheckState(Qt.Checked)
            choices.append((item, row['id']))
    translate = QCheckBox("下载后翻译勾选的日漫章节（使用当前翻译设置）")
    layout.addWidget(translate)
    buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
    buttons.button(QDialogButtonBox.Ok).setText("下载所选")
    buttons.button(QDialogButtonBox.Ok).setEnabled(bool(choices))
    buttons.button(QDialogButtonBox.Cancel).setText("稍后")
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    if dialog.exec() == QDialog.Accepted:
        selected = {cid for item, cid in choices if item.checkState() == Qt.Checked}
        if selected:
            parent.run_catch_up(selected, translate.isChecked())
