import json
from core.db import APP_ROOT
from PySide6.QtCore import Qt, Signal, Slot, QTimer, QProcess
from PySide6.QtWidgets import (QApplication, QFileDialog, QFrame, QHBoxLayout, QLabel, QMessageBox,
                               QPushButton, QScrollArea, QToolButton, QVBoxLayout, QWidget)

from app.services.source_jobs import STARTUP_SYNC_KEY, submit_source_job
from app.services.source_service import SourceService
from core.tasks import JobResult, task_center
from ui.theme import current
from ui.visuals import add_shadow, line_icon


class SourceView(QWidget):
    health_changed = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.service = SourceService()
        self.statuses = []
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 4, 0, 0)
        layout.setSpacing(14)
        header = QHBoxLayout()
        self.title = QLabel("漫画源管理", objectName="pageTitle")
        header.addWidget(self.title, 1)
        self._button(header, "全部连通检测", self._probe_all, True).setIcon(line_icon("refresh", "#FFFFFF"))
        self._button(header, "同步源站规则", self._sync).setIcon(line_icon("queue"))
        self._button(header, "＋ 导入源站接口", self._import)
        self._button(header, "重新加载插件", self._reload)
        layout.addLayout(header)
        self.notice = QLabel("同步源站规则可更新域名和解析配置。重新巡检可检查搜索、目录及部分样本的首图。", objectName="notice")
        self.notice.setWordWrap(True)
        layout.addWidget(self.notice)
        daily = QHBoxLayout()
        self.daily = QLabel("尚无巡检记录", objectName="secondary", textFormat=Qt.PlainText)
        self.daily.setWordWrap(True)
        daily.addWidget(self.daily, 1)
        self.retry = self._button(daily, "重新巡检", self._run_daily)
        layout.addLayout(daily)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._read_daily)
        self._timer.start(30000)
        self._read_daily()
        scroll = QScrollArea(widgetResizable=True)
        holder = QWidget(objectName="scrollBody")
        self.cards = QVBoxLayout(holder)
        self.cards.setContentsMargins(3, 2, 6, 12)
        self.cards.setSpacing(14)
        self.cards.setAlignment(Qt.AlignTop)
        scroll.setWidget(holder)
        layout.addWidget(scroll, 1)
        self.summary = QLabel(objectName="secondary")
        layout.addWidget(self.summary)
        task_center.job_finished.connect(self._done)
        self.refresh()

    def _read_daily(self):
        import sys
        self.retry.setVisible(not getattr(sys, "frozen", False))
        if not self.retry.isEnabled():
            return
        try:
            paths = [APP_ROOT / "reports" / name for name in ("latest.json", "client.json")]
            path = max(paths, key=lambda p: p.stat().st_mtime_ns if p.exists() else 0)
            doc = json.loads(path.read_text(encoding="utf8"))
            mode = {"observe": "仅记录", "client": "本机规则", "repair": "允许修复"}[doc["mode"]]
            details = []
            cases = doc["cases"]
            for key, result in cases.items():
                if result["state"] != "ok":
                    details.append(f"{key} {'、'.join(result['issues'])} 连续失败 {result['streak']} 天")
            stamp = doc["checked"][:16].replace("T", " ")
            summary = f"巡检 {stamp} · {mode} · {len(cases)-len(details)}/{len(cases)} 正常"
            last = APP_ROOT / "reports" / "repairs" / "last.json"
            if last.exists():
                event = json.loads(last.read_text(encoding="utf8"))
                summary += f" · 最近维护 {event['time'][:10]} {event['status']}"
            self.daily.setText(summary + ("\n" + "；".join(details) if details else ""))
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            self.daily.setText("尚无可读的巡检报告")

    def _run_daily(self):
        import sys
        self.retry.setEnabled(False)
        self.daily.setText("正在巡检全部来源，完成后自动刷新…")
        self._process = QProcess(QApplication.instance())
        self._process.setWorkingDirectory(str(APP_ROOT))
        self._process.finished.connect(self._daily_done)
        self._process.errorOccurred.connect(self._daily_error)
        self._process.start(sys.executable, ["-X", "utf8", str(APP_ROOT / "tools" / "patrol_all.py"), "--client"])

    def _daily_error(self, *_):
        self.retry.setEnabled(True)
        self.daily.setText("巡检进程异常，请检查 Python 环境")

    def _daily_done(self, code, status):
        self.retry.setEnabled(True)
        if status != QProcess.NormalExit or code not in (0, 1) or not self._process.readAllStandardOutput().contains(b"patrol-complete"):
            self._daily_error()
        else:
            self._read_daily()
        self._process.deleteLater()

    @staticmethod
    def _button(layout, text, action, primary=False):
        button = QPushButton(text)
        if primary:
            button.setProperty("primary", True)
        button.clicked.connect(action)
        layout.addWidget(button)
        return button

    def refresh(self):
        self.statuses = self.service.list_sources()
        builtin = sum(info.origin == "builtin" for info in self.statuses)
        online = sum(info.status == "online" for info in self.statuses)
        self.title.setText(f"漫画源管理 · {builtin} 内置")
        self.summary.setText(f"已验证连通 {online} 个  ·  内置 {builtin} 个")
        while self.cards.count():
            item = self.cards.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        faults = []
        for status in self.statuses:
            if status.origin == "plugin_error":
                faults.append(f"{status.label}：{status.error}")
            else:
                self._add_card(status)
        if faults:
            expand = QToolButton(text=f"插件加载错误（{len(faults)}）", checkable=True)
            details = QLabel("\n".join(faults), textFormat=Qt.PlainText, wordWrap=True)
            details.hide()
            expand.toggled.connect(details.setVisible)
            self.cards.addWidget(expand)
            self.cards.addWidget(details)
        self.health_changed.emit(self.statuses)

    def _add_card(self, info):
        palette = current().palette
        card = QFrame(objectName="surface")
        add_shadow(card, 14, 3, 23)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(9)
        heading = QHBoxLayout()
        origin = {"builtin": "内置", "json_plugin": "JSON 插件", "py_plugin": "Python 插件"}.get(info.origin, info.origin)
        badge = QLabel("◎", objectName="brandMark", alignment=Qt.AlignCenter)
        badge.setFixedSize(25, 25)
        heading.addWidget(badge)
        title = QLabel(info.label, objectName="sectionTitle", textFormat=Qt.PlainText)
        heading.addWidget(title)
        heading.addWidget(QLabel(origin, objectName="secondary"))
        states = {"online": (f"正常 · {info.latency_ms} ms", "#176449", "#E0F5E9"),
                  "cooldown": (f"冷却中 · 约 {info.cooldown_left:.0f} 秒", "#8A5018", "#FFF3D9"),
                  "error": ("异常", "#A62548", "#FCE9EE"),
                  "unknown": ("待检测", palette.text_secondary, "#EEF2F6"),
                  "unsupported": ("未提供探测接口", palette.text_secondary, "#EEF2F6")}
        status, color, background = states[info.status]
        capsule = QLabel(f"●  {status}")
        capsule.setStyleSheet(f"color: {color}; background: {background}; border-radius: 10px; padding: 3px 8px;")
        heading.addWidget(capsule)
        heading.addStretch()
        if info.status != "unsupported":
            self._button(heading, "立即探测", lambda: self._probe(info.key))
        if info.seeds_count:
            self._button(heading, "重置冷却", lambda: self._reset(info.key))
        if info.origin != "builtin":
            self._button(heading, "卸载插件", lambda: self._remove(info.key))
        layout.addLayout(heading)
        domain = QHBoxLayout()
        domain.addWidget(QLabel("当前域名"))
        domain.addWidget(QLabel(info.active_domain or "暂无域名", objectName="domainText", textFormat=Qt.PlainText))
        if info.active_domain:
            self._button(domain, "复制", lambda: QApplication.clipboard().setText(info.active_domain))
        domain.addStretch()
        layout.addLayout(domain)
        details = QLabel(f"上次探测：{info.last_checked or '—'}   ·   候选域名：{info.seeds_count}   ·   校验特征：{info.signature or '—'}"
                         + (f"\n{info.error}" if info.error else ""),
                         objectName="secondary", textFormat=Qt.PlainText, wordWrap=True)
        layout.addWidget(details)
        self.cards.addWidget(card)

    def _run(self, action, label, callback):
        job = submit_source_job(action, label, callback)
        self.notice.setText(f"正在{label}…" if job else "已有源站任务正在执行，请稍候。")

    @Slot(str, object)
    def _done(self, key, result):
        if key == STARTUP_SYNC_KEY:
            if result.ok:
                self.refresh()
            return
        if key.startswith("source:"):
            self.notice.setText(result.summary or result.error or "操作完成")
            self.refresh()

    def _probe(self, key):
        def probe(ctx):
            result = self.service.probe_source(key, cancelled=ctx.cancel_check)
            return JobResult(ok=result.status == "online", summary=f"{result.label}：{result.error or result.status}")
        self._run("probe", "探测源站", probe)

    def _probe_all(self):
        def probe(ctx):
            results = self.service.probe_all_sources(ctx.cancel_check)
            online = sum(item.status == "online" for item in results)
            return JobResult(ok=not ctx.cancelled and online == len(results), summary=f"正常 {online} / 已检查 {len(results)}")
        self._run("probe-all", "检测全部源站", probe)

    def _sync(self):
        def sync(ctx):
            result = self.service.sync_remote_domains(ctx.cancel_check)
            return JobResult(ok=result.ok, summary=f"已更新 {len(result.updated)} 个源站" if result.ok else result.error)
        self._run("sync", "同步源站配置", sync)

    def _reset(self, key):
        def reset(_ctx):
            self.service.reset_source_cooldown(key)
            return JobResult(summary="已重置冷却")
        self._run("reset", "重置冷却", reset)

    def _import(self):
        path, _ = QFileDialog.getOpenFileName(self, "导入源站", "", "源站插件 (*.source.json *.py)")
        if not path:
            return
        if path.lower().endswith(".py") and QMessageBox.question(
                self, "确认信任插件", "Python 插件以当前用户的权限运行，不是沙盒。只导入已审阅且可信的源码。继续？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return

        def load(_ctx):
            adapter = self.service.import_plugin(path)
            return JobResult(summary=f"已导入 {adapter.label}")
        self._run("import", "导入源站", load)

    def _remove(self, key):
        if QMessageBox.question(self, "卸载插件", "删除已安装的插件文件？已下载的作品和章节不会删除。",
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return

        def remove(_ctx):
            return JobResult(summary="已卸载") if self.service.remove_plugin(key) else JobResult.failed("不能卸载")
        self._run("remove", "卸载插件", remove)

    def _reload(self):
        def reload_plugins(_ctx):
            self.service.reload_plugins()
            return JobResult(summary="插件目录已重新加载")
        self._run("reload", "重新加载插件", reload_plugins)
