# RawMangaManager v2.3 使用与交接

2026-12-12 交付。基于 RawMangaManager-v2.2-source-20261211.zip，原包 SHA-256 为 ea70c0a95fc5871ab68f894f7640f5a7929e46644b21e4e9a59c82e7aac15811。旧的 HANDOVER_V2.md 仅作历史参考。本压缩包可独立运行，不需要先应用补丁。

## Windows 启动与迁移

将源码完整解压到新的短目录。在含 main.py 的目录用 PowerShell 执行以下命令。Python 3.12 为建议版本。轻量环境供搜索、下载、卷包和阅读使用。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-runtime.txt
.\.venv\Scripts\python.exe main.py
```

需要日文翻译时，在同一环境安装 requirements.txt 并依照 README.md 准备 models。RAR/CBR 还需要系统可用的 UnRAR 工具。遇到不支持的卷包可先在本地解压后将图片文件夹重打成 ZIP。无内置模型、密钥、私有数据库、漫画图、网盘文件和打包好的 EXE。

1. 关闭旧版，先备份旧程序、数据库、配置、漫画目录。建议使用独立书库副本。首次运行前复制已关闭且写入完成的 manga_manager.db 到新根目录。保留存在的配套 WAL 文件，优先使用 SQLite 一致性备份。检查旧库的 base_dir 和本地路径是否仍指向原件。不要同时开启两版。
2. 检测到有数据的旧库时会尝试生成 *.pre-migrate-v4-* 备份。迁移添加 release_key、raw_title、new_release 和局部唯一索引，保留旧行 ID 和本地路径。若备份失败，停止升级。旧版已经合并丢失的章节无法仅从数据库恢复。
3. 在设置中确认下载位置、翻译服务地址、代理、术语提取以及远端配置。旧库中已启用的授权设置可能保留。确认可读后再打开任务。需要回退时关闭程序，另存升级后的数据，用备份的旧程序、旧数据库和匹配的漫画目录一同恢复，不要降低 user_version。
4. 作品名称更改只改元数据。整书移除保留文件。移出章节缓存会在书库下建立 .rmm-trash，origin.json 的 paths 数组依次对应子目录 0、1。恢复时关闭程序，核对目标为空后按相对路径移回，再检查章节记录和媒体状态。无自动清空机制。

## 入口与限制

- 书库 → 添加订阅。选定原文来源，输入题名或可识别的 HTTPS 作品地址。选择结果并确认后才抓完整目录。全部来源默认查询 NAVER 正式区，投稿和日程需在下拉框单独选择。各新增站的关键词检索取首屏。
- NAVER 正式连载可试 화산귀환。今日连载按韩国时间，选定后直接点搜索，UP 是平台标记。精选投稿与自由投稿可试 사랑。仅接入公开正文，登录、付费、不可用内容会受限。首订最多拉取 150 个目录页，批量更新只取目录第一页，跨长时间停更请打开详情更新章节。韩漫默认连续滚动，保留长图，不启用日文 OCR。
- Rawdevart 可试 キングダム，日文或罗马音搜索，按章号取图。保留 KlManga 和 NicoManga。没有新增中文站或恢复 RawKuma。下载只用于允许访问和保存的内容。
- 13DL 与 MANGA ZIP 在站内搜索或粘贴作品页。选卷 → 查看卷包链接 → 选择镜像 → 浏览器确认。索引链接由文件名解析，可能包含重复镜像、合卷、缺卷、替代版或失效项。网盘样本返回 HTML。未自动处理登录、验证、付款或取件页，也未实现自动监控下载文件夹。
- 在作品详情里使用导入卷包，或多选本地文件进行批量导入。文件名可用 Book_v01-04.zip、Book_v05.cbz、Book_第6巻.rar。仅按唯一匹配的卷号或相同范围建立候选。核对书名、合卷和版本后确认。重复候选、已有文件或未匹配项跳过。按卷独立提交。每包最多 6000 张、解包图像合计 4 GiB、单图 64 MiB 和 6500 万像素。7z、嵌套、分段和加密包需先自行整理。合卷作为一个阅读单元，未推断单行本与连载话数的映射。
- 书库 → 检查并追更。首订只建立目录，旧话可在详情选下。后来新增或未取的条目进入清单，勾选后才下载，日文机翻默认不勾选。卷包在详情处理。更多 → 仅检查更新、查看上次清单、书库体检。体检读取原图并报告缺页、坏页和共用目录，耗时与书库大小相关。只读体检不触发网络补图。

## 工程入口与复核

| 范围 | 源码位置 | 验证重点 |
|---|---|---|
| 原文源 | core/sources/originals.py、registry.py | 过滤不可用项目、限制站点、目录分页、卷包范围、实际取图 |
| 数据 | core/db/schema.py、repositories.py | v4 迁移、首次基线、补发和同号声明、嵌套事务、旧源链接更新 |
| 任务 | core/tasks.py、workers.py、app/services/tasks.py | 搜索代次、取消、缺图、全局互斥、下载完成后清除待取标记 |
| 卷包 | ui/volume_dialog.py、app/services/media.py | 网盘交接、本地暂存、自然排序、重复与错误保护 |
| 阅读 | reader.py、ui/dialogs.py、ui/release_review.py | 原图页序、部分译图回退、纵向视口、目录差异 |
| 体检 | core/sources/integrity.py、app/services/chapter_cache.py | 断点解码、分片恢复、回收目录、共享文件保护 |
| 翻译 | saber_api_client.py、core/saber、ui/settings_dialog.py | 成功页替换、旧状态副本、显式术语选项、轻量启动 |

在装好完整测试依赖的环境，分别启动各测试文件，避免跨测试脚本复用 Qt 全局状态。smoke_originals 使用临时库模拟 2 话变 3 话、下载一话、滚动和恢复。最后两条命令按需执行，实时巡检会访问外站。输出每行一个 JSON，失败时退出码为 1。不会下载网盘文件。旧 patrol_sources.py 和域名清单仍用于原有动态域名来源。

```powershell
$python = ".\.venv\Scripts\python.exe"
Get-ChildItem tests\test_*.py | ForEach-Object { & $python $_.FullName; if ($LASTEXITCODE -ne 0) { throw $_.Name } }
& $python tools\dev\smoke_app.py
& $python tools\dev\smoke_originals.py
& $python tools\check_code.py --strict
& $python tools\check_originals.py --sample
& $python tools\check_originals.py --source naverko --sample
```

## 来源与现场证据

[测试快照](probe_20261212.json) 保留日期、搜索命中、第一页或全量目录数、首张尺寸和卷包镜像计数。单次观察无法给出长期可用率和延迟。参考 [Vensrc 的 Rawdevart](https://github.com/laincat/vensrc/blob/da0246a8ab955bb554f01c9f3cbe8689b3aa91bb/sources/rawdevart.js)、[Keiyoushi 韩文扩展](https://github.com/keiyoushi/extensions-source/tree/845bdcac2c4627204cdb13372eeed2b4b30a2386/src/ko)、[NAVER 适配器](https://github.com/keiyoushi/extensions-source/tree/main/src/ko/navercomic)、[VeneraX](https://github.com/Kyosee/VeneraX)。使用独立 Python 实现。访问站点与文件前请确认拥有相应使用权限。

## 仍需跟进

本版是源码候选版。未在 Windows 真机、GPU、真实外部模型、RAR 解压器和大规模旧库上验收。仍需完善旧章节歧义人工对照、跨源合并、完整图片指纹与跨目录迁移日志、卷和话数映射、断电恢复、持久队列、系统凭据托管、模型授权撤回、韩文 OCR、持续在线巡检及滚动内存基准。现有 SQLite 配置可能含凭据，不要随源码分享。新增来源使用各自的固定入口，未接入旧站域名自动替换。不要用一次样本成功推断全站可下载。
