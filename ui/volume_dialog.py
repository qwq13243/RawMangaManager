"""Volume file handoff: explicitly choose a host, then import the user's archive."""
import json
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from PySide6.QtCore import QUrl, Qt
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QApplication, QComboBox, QDialog, QFileDialog, QHBoxLayout,
                               QLabel, QMessageBox, QPushButton, QVBoxLayout)
from core.database import db
from core.tasks import (JobSpec, JobThread, JobResult, resource_locks,
                        download_lock_keys, translate_lock_keys, task_center)
from app.services.media import import_volume


def volume_links(parent, cap):
    try:
        candidates = json.loads(cap.dl_url)
        links = [link for link in candidates if isinstance(link, str) and
                 urlsplit(link).scheme == "https" and urlsplit(link).hostname and
                 not urlsplit(link).username]
    except (ValueError, TypeError):
        links = []
    dialog = QDialog(parent)
    dialog.setWindowTitle("选择单行本卷包")
    layout = QVBoxLayout(dialog)
    title = QLabel(f"{cap.title}   ·   {len(links)} 个候选链接", objectName="sectionTitle")
    title.setTextFormat(Qt.PlainText)
    layout.addWidget(title)
    layout.addWidget(QLabel("先在浏览器确认网盘文件。已有文件可直接导入，原压缩包会保留。"))
    chooser = QComboBox()
    for i, link in enumerate(links, 1):
        chooser.addItem(f"{i}.  {urlsplit(link).hostname}", link)
    layout.addWidget(chooser)
    address = QLabel()
    address.setTextFormat(Qt.PlainText)
    address.setWordWrap(True)
    address.setMaximumWidth(480)
    def show_link():
        address.setText(chooser.currentData() or "没有可用地址，请刷新卷包列表")
    chooser.currentIndexChanged.connect(show_link)
    show_link()
    layout.addWidget(address)
    buttons = QHBoxLayout()
    for label, action in (
        ("复制链接", lambda: QApplication.clipboard().setText(chooser.currentData())),
        ("浏览器打开", lambda: QDesktopServices.openUrl(QUrl(chooser.currentData()))),
    ):
        button = QPushButton(label)
        button.setEnabled(bool(links))
        button.clicked.connect(action)
        buttons.addWidget(button)
    choose = QPushButton("导入本地卷包")
    choose.setProperty("primary", True)
    choose.clicked.connect(dialog.accept)
    buttons.addWidget(choose)
    layout.addLayout(buttons)
    if dialog.exec() == QDialog.Accepted:
        parent._import_for(cap.id)


def start_import(parent, cid):
    mid = parent.manga_id
    cap = db.get_chapter_by_id(cid)
    if cap is None or cap.manga_id != mid or (cap.local_path and Path(cap.local_path).exists()):
        QMessageBox.information(parent, "无法导入", "无对应章节，或本地已有文件。原件已保留。")
        return
    archive, _ = QFileDialog.getOpenFileName(parent, "导入本地卷包", "", "漫画卷包 (*.zip *.cbz *.rar *.cbr)")
    if not archive:
        return
    _submit_imports(parent, [(cid, archive)])


def match_volumes(chapters, paths):
    from collections import defaultdict
    from core.sources.originals import volume_range
    from urllib.parse import unquote
    groups, files = defaultdict(list), defaultdict(list)
    for chapter in chapters:
        if not chapter.local_path and not chapter.downloaded_flag:
            groups[volume_range(chapter.title)].append(chapter.id)
    for path in paths:
        files[volume_range(unquote(Path(path).name))].append(path)
    return [(groups[key][0], paths[0]) for key, paths in files.items()
            if key and len(paths) == 1 and len(groups[key]) == 1]


def batch_import(parent):
    paths, _ = QFileDialog.getOpenFileNames(parent, "选择同一作品的卷包", "", "漫画卷包 (*.zip *.cbz *.rar *.cbr)")
    if not paths:
        return
    chapters = db.get_chapter_models(parent.manga_id)
    pairs = match_volumes(chapters, paths)
    if not pairs:
        QMessageBox.information(parent, "没有唯一匹配", "请核对卷号和范围，如 Book_v01-04.zip。重复、已导入或未匹配的文件可单独核对。")
        return
    titles = {c.id: c.title for c in chapters}
    from PySide6.QtWidgets import QDialogButtonBox, QListWidget, QListWidgetItem
    dialog = QDialog(parent)
    dialog.resize(630, 415)
    dialog.setWindowTitle("核对批量导入")
    layout = QVBoxLayout(dialog)
    label = QLabel(f"{parent.manga_info.display_title}  ·  已匹配 {len(pairs)}，跳过 {len(paths)-len(pairs)}。仅按卷号匹配，请逐项确认书名。")
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    layout.addWidget(label)
    items = QListWidget()
    layout.addWidget(items)
    for cid, path in pairs:
        item = QListWidgetItem(f"{titles[cid]}     ←     {Path(path).name}", items)
        item.setCheckState(Qt.Checked)
        item.setToolTip(path)
    buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
    buttons.button(QDialogButtonBox.Ok).setText("导入勾选项")
    buttons.button(QDialogButtonBox.Cancel).setText("取消")
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    if dialog.exec() == QDialog.Accepted:
        selected = [pair for i, pair in enumerate(pairs) if items.item(i).checkState() == Qt.Checked]
        if selected:
            _submit_imports(parent, selected)


def _submit_imports(parent, pairs):
    mid = parent.manga_id
    token = "import:" + uuid4().hex
    keys = sorted(set(download_lock_keys(mid) + translate_lock_keys(mid)))
    if not resource_locks.acquire(keys, token):
        QMessageBox.information(parent, "正在使用", "请等待当前任务结束")
        return

    def work(ctx):
        completed = pages = 0
        errors = []
        try:
            book = db.get_manga_detail(mid)
            library = db.get_setting("base_dir")
            if not library or not book:
                raise ValueError("请先指定有效的下载目录")
            for index, (cid, archive) in enumerate(pairs):
                if ctx.cancelled:
                    break
                ctx.report(index, len(pairs), f"正在导入 {Path(archive).name}")
                try:
                    directory, count = import_volume(archive, library, book.folder, cid, ctx.cancel_check)
                    try:
                        with db._database.transaction(immediate=True):
                            current = db.get_chapter_by_id(cid)
                            if (not current or current.manga_id != mid or ctx.cancelled or
                                    (current.local_path and Path(current.local_path).exists())):
                                raise ValueError("章节发生变化，已取消")
                            db.repos.chapters.set_media_state(cid, local_path=directory, downloaded=1,
                                                              total=count, downloaded_pages=count,
                                                              translated=0, translated_pages=0)
                            db._database.execute("UPDATE chapters SET new_release=0 WHERE id=?", (cid,))
                    except Exception:
                        import shutil
                        shutil.rmtree(directory)
                        raise
                    completed += 1
                    pages += count
                except Exception as exc:
                    errors.append(f"{Path(archive).name} · {exc}")
            summary = f"已导入 {completed}/{len(pairs)} 个卷包，共 {pages} 页"
            if errors:
                return JobResult.failed("\n".join(errors), summary + "\n" + "\n".join(errors[:4]))
            return JobResult(summary=summary)
        finally:
            resource_locks.release(keys, token)

    job = JobThread(JobSpec(token, label="导入卷包"), work)
    job.job_finished.connect(parent.import_finished)
    if not task_center.register(job):
        resource_locks.release(keys, token)
        return
    parent.btn_import.setEnabled(False)
    parent.btn_import.setText("正在导入…")
    job.start()
