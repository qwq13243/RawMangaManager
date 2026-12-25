"""Offline Qt flow from subscription to release selection and resumed strip reading."""
import tempfile, sys, json, io
from pathlib import Path
from unittest.mock import patch
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox
from PySide6.QtTest import QTest
from PySide6.QtCore import QTimer
from core.database import set_db, DBHelper, reset_db
from core.sources import registry
from PIL import Image
app = QApplication([])
app.setQuitOnLastWindowClosed(False)
with tempfile.TemporaryDirectory() as t:
    db = DBHelper(t + '/db')
    set_db(db)
    db.set_setting('base_dir', t)
    db.set_setting('remote_domains_auto_sync', '0')
    from ui.add_manga_dialog import AddMangaDialog
    from ui.dialogs import DetailDialog
    from ui.main_window import MainWindow
    from ui.release_review import pending_releases
    from app.services.covers import CoverService
    from ui.theme import apply_application_theme
    apply_application_theme(app)
    DetailDialog.fetch_cover_from_source = lambda *a, **kw: None
    CoverService.request_many = lambda *a: None
    a = AddMangaDialog()
    base = 'https://comic.naver.com'
    n = registry.get('naverko').scraper
    rows = [dict(title=f'Ch.{i} · {i}화', url=f'{base}/webtoon/detail?titleId=1&no={i}', release_id=f'1/{i}') for i in range(1, 4)]
    a.input_keyword.setText(base + '/webtoon/list?titleId=1')
    a.do_search()
    a.edit_jp.setText('Fixture')
    with patch.object(n, 'directory', return_value=rows[:2]):
        a.confirm_add()
        a.directory_worker.wait(5000)
        QTest.qWait(200)
    print(a.lbl_status.text(), flush=True)
    m = a.new_manga_id
    assert not pending_releases(db)
    w = MainWindow()
    w.show()
    QTest.qWait(320)
    out = io.BytesIO()
    Image.new('RGB', (170, 1820), 'beige').save(out, 'JPEG')

    def answer():
        dlg = app.activeModalWidget()
        if dlg:
            print(dlg.windowTitle(), flush=True)
            if isinstance(dlg, QMessageBox):
                print(dlg.text(), flush=True)
                dlg.reject()
            elif isinstance(dlg, QDialog):
                dlg.accept()
    timer = QTimer()
    timer.timeout.connect(answer)
    timer.start(100)
    with patch.object(n, 'directory', return_value=rows), patch.object(n, 'pages', return_value=['https://image-comic.pstatic.net/a.jpg']), patch('core.sources.download.fetch_bytes', return_value=(out.getvalue(), '')):
        w.run_check_update(review=True)
        for _ in range(220):
            QTest.qWait(40)
            if not w._core_task_name:
                break
        QTest.qWait(100)
        cs = db.get_chapter_models(m)
        print('finished', w._core_task_name, w.lbl_dl_status.text(), [(c.title, c.page_downloaded) for c in cs], flush=True)
        assert len(cs) == 3 and [c.page_downloaded for c in cs] == [1, 0, 0]
        assert not pending_releases(db)
        w.open_detail(m)
        QTest.qWait(210)
        d = w._detail
        d.resume_reading(cs[0].id)
        QTest.qWait(270)
        r = d.reader
        assert r.read_direction == 'vertical'
        bar = r.view.verticalScrollBar()
        bar.setValue(int(0.43 * bar.maximum()))
        QTest.qWait(150)
        old = bar.value() / bar.maximum()
        r.close()
        QTest.qWait(150)
        d.resume_reading(cs[0].id)
        QTest.qWait(310)
        r = d.reader
        bar = r.view.verticalScrollBar()
        print('offset', old, bar.value() / bar.maximum(), flush=True)
        assert abs(old - bar.value() / bar.maximum()) < 0.03
        r.close()
    timer.stop()
    w.close()
    QTest.qWait(100)
    reset_db()
