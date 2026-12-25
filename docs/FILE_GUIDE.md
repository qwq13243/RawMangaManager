# 代码结构与文件清单

## 入口与界面

- **main.py**：程序入口（初始化 Qt、日志、主窗口）。
- **ui/main_window.py**：主界面（漫画网格、一键追更、检查更新、任务中心接线）。
- **ui/dialogs.py**：详情页对话框（`DetailDialog`）；同名的 `SettingsDialog` / `AddMangaDialog`
  已拆到下面两个模块，这里保留导出以兼容旧 import。
- **ui/settings_dialog.py**：系统设置（服务商、模型、渲染、重试、路径）。
- **ui/add_manga_dialog.py**：新建漫画（全站搜索 + 预览 + 确认添加）。
- **ui/widgets.py**：可拖拽卡片与网格容器。
- **ui/theme.py**：卡片尺寸、配色、样式常量（改主题/DPI 只改这里）。
- **ui/i18n.py**：界面文案入口（实现在 `core/i18n.py`）。
- **reader.py**：内置阅读器（带页缓存与相邻页预取）。

## 应用层（app/services）

- **app/services/tasks.py**：`build_tasks()` —— "哪些章节要下载/翻译"的唯一实现
  （`TaskKind` / `Scope` / `FilterCriteria` / `ChapterTask` / `TaskContext`）。
- **app/services/covers.py**：`CoverService` —— 封面解析顺序（数据库 → 漫画目录 → 源站）、排队与节流。

## 基础设施（core 顶层）

- **core/tasks.py**：统一任务中心（JobSpec / JobContext / JobResult / TaskCenter），
  取消、互斥、关窗回收都走这里；`ResourceLocks`（`resource_locks`）提供"全局 + 每本漫画"
  两级的下载/翻译资源锁（带 30 分钟租约），UI 用它给出明确的冲突提示。
- **core/http.py**：统一 HTTP 传输（超时、重试、退避、TLS 策略、单文件上限）。
- **core/ratelimit.py**：令牌桶限流 + 退避策略（翻译等服务商调用共用）。
- **core/task_guard.py**：核心任务互斥令牌（带租约兜底，不会永久卡死）。
- **core/i18n.py**：文案目录与 `tr()` / `tr_event()`（后台发结构化事件，界面侧渲染）。
- **core/bootstrap.py**：运行时基础初始化。

## 数据层（core/db/）

- **connection.py**：每线程连接、PRAGMA(WAL/busy_timeout)、事务、VACUUM INTO 备份；
  数据库路径锚定程序目录（`APP_ROOT`），不再依赖工作目录。
- **schema.py**：版本化迁移（user_version 递进）+ 索引 + 媒体状态修复。
- **models.py**：`Chapter` 数据类（页数派生状态）+ `ChapterView`（兼容旧的 10 元组访问）。
- **repositories.py**：`SettingsRepo` / `MangaRepo` / `ChapterRepo`（显式列清单、单事务批量写）。
- **parsing.py**：章节号解析唯一实现。
- **settings.py**：设置项登记表（键名/类型/默认值）。
- **core/database.py**：兼容门面（旧 API 同名同签名，内部转发到上面的仓储层）。

## 源站层（core/sources/）

- **registry.py**：源站注册表（来源识别、能力声明的唯一真源；新增源站只改这里）。
- **domain.py**：`DomainResolver` 域名漂移自愈（候选排序 + 短路 + 冷却 + 统计）。
- **download.py**：下载后端（`DownloadTarget` / `DownloadPolicy` / `ImageSequenceBackend` /
  `CloudFileBackend` / `run_download_plan`）；新增下载方式只加一个 backend。
- **context.py**：共享值对象（`MangaRef` / `ChapterRef` / `AssetResult` / `Completion` /
  `chapter_completion` / `FetchContext`）。
- **result.py**：`ChapterResult`（ok / partial / failed / cancelled）。
- **fetch.py**：HTTP 转发的兼容别名（实现在 `core/http.py`）。
- **fast_scrapers.py**：KlManga 和 NicoManga 内置适配器实现；扩展入口由源站注册表管理。
- **sources_plugins/**：本机导入的声明式规则或可信 Python 插件。不提交用户安装的插件。
- **core/scrapers_registry.py**：旧注册表别名（`SCRAPERS`）。

## 翻译层

- **core/trans/base.py**：服务商契约（`ProviderSpec` / `ProviderCapabilities` / `ProviderAdapter` /
  `TextRequest` / `RequestContext`）。
- **core/trans/registry.py**：服务商注册表（spec + adapter 工厂，新增服务商只改这里一行）。
- **core/trans/adapters/**：各协议族的请求实现（openai_compat / gemini / caiyun / sakura / ollama）。
- **saber_api_client.py**：翻译任务线程（走统一任务中心，带页状态清单与整页重试）。
- **core/saber/stages.py**：流水线扩展点（`PageContext` / `StagePlan` / `Stage` / `Hook` / `PipelineRunner`）。
- **core/saber/stages_impl.py**：检测 / OCR / 翻译 / 遮罩 / 渲染五个内置 stage。
- **core/saber/pipeline.py**：编排（开图 → 投影 StagePlan → 跑 runner → 存图）。
- **core/saber/**：流水线本体（detector / ocr / translator / inpainter / renderer / dbnet / lama）。
- **core/saber/config.py**：设置读取（地址决策交给服务商注册表）。

## 测试与工具

- **tests/**：8 个可独立运行的测试文件（`python tests\test_data_layer.py` 这样跑），共 79 项：
  data_layer(8) / pipeline_stages(9) / sources(14) / task_builder(8) / tasks(6) / i18n(8) /
  translator(16) / ui_invariants(10)。
- **test_klmanga.py**：klmanga 爬虫自检（离线解析 + `--live` 真实下载）。
- **tools/check_code.py**：静态检查（重复方法、分层约束、硬编码站点名、静默失败、CWD 依赖）。
- **tools/dev/**：开发期脚本（模型检查、nico 库检查、拉取 Saber 渲染器、`smoke_app.py` 界面冒烟、
  `watermark_report.py` 追更水位线只读诊断）。
- **docs/**：本文件与 `REFACTOR_PLAN.md`（重构方案 + 实施记录）。
- **backups/**：数据库迁移/重构前的备份（可安全删除）。

## 环境与启动

- **requirements.txt**：依赖清单（分组标注了重依赖）。
- **启动.bat**：`python main.py`。
- **build.bat** / **manga_manager.spec**：PyInstaller 打包。

## 运行时产物（会随漫画目录生成）

- `Trans_<章节名>/.translate_state.json`：每章的页状态清单（`status: ok / partial / failed`）。
  翻译续跑只信它：`ok` 才跳过，`partial`（有气泡没翻出来）和 `failed` 下次会自动重试。
  删掉它等价于"这一章从头再翻一遍"。
