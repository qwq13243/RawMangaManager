# RawMangaManager v2.2 交接

工作区以 `qwq13243/RawMangaManager` 的 `main` 提交 `d65fb715525cf3de8ea533c9fb3b1b7faddf324d` 为基线。v2 至 v2.2 改动保留在工作区，未提交、推送或启用 GitHub Actions。交付物是源码包，不是 Windows 安装包。

## 运行与回滚

1. 在当前工作区，先关闭旧窗口及后台任务再双击 `启动.bat`，不需要解压源码包或重新导入数据库。启动脚本依次检查 `.venv_rocm`、`.venv`、`py -3` 和 `python`，并使用同一通过检查的解释器运行应用；`.\启动.bat --check` 打印所选 Python 路径和 TLS 后端，不打开窗口；`.\启动.bat --console` 保留错误输出。
2. 单独缺少 `truststore` 不再导致启动失败：没有可用的 `truststore` 时使用 Python SSL 和系统证书，HTTPS 证书和主机名仍会校验。新机器或缺少其他桌面依赖时，用 `py -3 -m pip install -r requirements-runtime.txt` 安装；使用虚拟环境时在目标环境的 `python.exe` 下执行同样的 `-m pip` 命令。启用机翻还需安装 `requirements.txt` 并放好 `models/`。若要自行构建 Windows 发行版，安装 `pyinstaller` 后运行 `build.bat`，分发整个 `dist/manga_manager/` 而不是单独复制 EXE。
3. 升级前关闭程序、另存 `manga_manager.db`，保留原有漫画目录、封面与模型。回滚时先另存 v3 库，再把迁移前的备份复制为 `manga_manager.db` 并配合旧程序使用，不要把唯一的备份覆盖掉。原图及 `Trans_*/.translate_state.json` 不需要回滚。

## v2.2 界面验收

| 入口 | 检查结果 |
| --- | --- |
| **设置** | Windows 优先使用微软雅黑 UI，内容居中限宽 820px。四个胶囊分段各自滚动；输入框、下拉框和数字框 34px 高。触发数字箭头、用空格切换开关、保存并回读设置均通过。 |
| **书库 → 已下载章节 → 阅读器** | 实库章节 `103495` 验证首次居中、最大化、`F11` 全屏、`Esc` 退出及重新打开恢复普通尺寸与最大化状态。原图双页逐像素比对拼缝两侧，原图/译图切换、翻页与阅读进度回写照常。 |
| **作品详情 → 术语表 / 编辑作品 / 查看日志** | 用库中 `STRATEGIC LOVERS` 的 9 条现有术语检查表格及手动锁定保存；实库只有手动来源且未填写原文或备注，不补造示意图中的字段。三种徽章颜色另有渲染回归测试。日志展开、作品编辑、确认框、选择框和书库右键菜单均已检查。 |
| **新建漫画** | 用库中已有作品的数据验证搜索结果选择后能编辑预览并启用确认按钮；未提交订阅，也未发起联网搜索。 |

验证使用 SQLite 只读备份，原库及漫画未被修改。`启动.bat --check`、严格静态检查、9 份脚本共 154 项测试、常规 Qt 冒烟和 21 本实库的 Windows 原生窗口及离屏冒烟均通过。

## v2.1 改动与验收

手动查看效果：打开 **书库**，在原有作品卡片上悬停，查看封面上浮与蓝色投影；点击一部已下载的漫画，在详情页双击已有章节进入阅读器。读过的章节会进入 **继续阅读**，已有译图的章节可以在阅读器切换原图和机翻。**源站** 页可查看同步状态；默认远端清单未发布时不会覆盖本地清单，正式启用步骤见下方。

| 阶段 | 验证结果 |
| --- | --- |
| 启动与 TLS | 常规环境和不加载 Python 用户包的环境均通过 `启动.bat --check`。独立进程屏蔽 `truststore` 并解除预注入后，确认回退到 Python SSL、仍要求可信证书和匹配主机名，同时保留显式 CA 文件设置。随后以不加载用户包的环境启动 Qt 实库冒烟，打开 21 张作品卡并用实库章节 `103495` 验证原图、译图、双页及阅读进度。 |
| 书架与继续阅读 | 封面 2× 采样、圆角内边、24 px 阴影余量；悬停 160 ms 上浮 4 px 并过渡到晴空蓝投影。卡片保留两行文字和珊瑚红未读角标。真实书库 21 张卡片通过 100%、125%、150%、200% Qt 缩放测试；打开真实章节后在测试副本生成继续阅读记录，验证白底子卡。 |
| 页面与阅读器 | 120 ms 画布遮罩不挂在页面图形效果链上。真实原图及现存译图双页切换验证 180 ms 淡入与快速换布局重置；单页重译期间压暗画布，完成、失败或取消后恢复。 |
| 书架查询 | 在 21 部漫画、2636 条章节的实库快照中逐本比较新摘要与旧读取结果；用 SQLite 跟踪确认整次刷新仅执行 1 条章节查询。未读筛选和角标使用同一摘要。 |
| 启动同步 | 使用真实 `domains.json` 内容替换测试传输响应，验证 Qt 启动约 2 秒后后台应用两源并落盘到临时缓存；关闭自动同步时不提交任务。已同步和已探测是不同状态。正式默认地址实网返回 HTTP 404；不会弹窗或覆盖有效缓存。 |
| 在线机翻 | 使用实库章节 `103495` 的原图副本，实网调用 `index_translate` / `Index-Translate-2B`。阅读器单页重译生成一张新图，自动切到机翻模式并清除压暗；详情页整章生成 4/4 张译图，4 页状态均 `ok`、失败气泡均为 0，测试库标记整章已翻译。未更改原库的翻译服务商；原自定义接口不计入通过项。 |

`python tools/check_code.py --strict`：0 错误 / 0 警告。9 份 `tests/test_*.py`：152 项通过。常规 Qt 冒烟及实库冒烟均通过；后者通过 SQLite 只读备份加载真实馆藏，不使用示例漫画。

复验在线机翻：在 **设置 → AI 机翻与模型** 选择 `index_translate`、模型 `Index-Translate-2B`，保留默认地址、API Key 留空，先点 **测试连接** 再保存。选择实库已有原图的章节；打开阅读器点 **重新生成本页**，或在详情页点 **翻译选中** 处理未译章节。对已有译图做验证前请备份。首次加载 CPU 模型会比之后慢；测试结果不代表 GPU 已验证。

```powershell
.\启动.bat --check
python tools/check_code.py --strict
python tools/dev/smoke_app.py
python tools/dev/smoke_app.py --database manga_manager.db
```

## v2 基线验收记录

| 阶段 | 验证结果 |
| --- | --- |
| 1 停用旧源 | 源站、数据、任务构建测试通过；实库快照的 131 条旧源章节保留，对应 URL 不再路由。 |
| 2 域名同步 | 源站回归通过；本机 HTTPS 同步真实 `domains.json` 并热注入两源，无效响应不覆盖最后一份有效缓存。实网巡检使用馆藏作品，KlManga 与 NicoManga 分别返回 206 章与 71 章。 |
| 3 插件 | 通过可控网页响应验证 JSON 插件搜索、章节列表、下载计划、热加载及卸载；验证 Python 注册与损坏插件隔离。未把模拟插件站当成真实第三方站。 |
| 4 数据与服务 | 实库 v2 备份副本迁移到 v3；21 部、2636 章的记录及媒体状态一致，SQLite 完整性检查通过。 |
| 5 界面与阅读 | 真实 Qt 从实库快照显示 21 张作品卡和一部 223 章详情，验证四栏导航、已下载筛选、原图与已有译图切换、双页、缩略图和阅读进度回写。启动未载入 `torch`。静态检查 0 错误、0 警告；9 份脚本共 151 项通过。 |

实网下载用库中章节 `103495` 和 `103291`，分别成功落盘 4 页和 16 页，验证队列完成与实际下载速率。速率基于最近三秒成功接收的字节，不把续跑跳过的旧图计入。验收在数据库和临时媒体副本上进行，不覆盖原库或漫画。

v2 基线单页实测在 CPU 上通过检测与 OCR（10 个气泡均识别出文本）并走到消字渲染；当时的自定义翻译服务未返回有效译文。程序会保留重译前的已有译图和续翻状态，失败或部分成功不覆盖。当前 PyTorch 为 CPU 构建，GPU 未测试；界面不显示没有实测数据的 GPU 指标与 ETA。基线锁在持有任务退出后释放，不按 30 分钟强制释放仍在写盘的任务。

```powershell
.\启动.bat --check
python tools/check_code.py --strict
Get-ChildItem tests -Filter 'test_*.py' | ForEach-Object {
    python $_.FullName
    if ($LASTEXITCODE -ne 0) { throw "失败：$($_.Name)" }
}
python tools/dev/smoke_app.py --database manga_manager.db --download-chapter 103495 --download-chapter 103291
python tools/patrol_sources.py --domains domains.json --report patrol_report.json
```

测试脚本需直接执行，不用可能发现 0 项的 `unittest discover` 代替。`--database` 以只读方式复制原库；省略 `--download-chapter` 可只做本地界面、阅读验证。若要保存自家书库截图，加 `--artifacts <本地目录>`；截图可能含私人馆藏信息，请勿上传到 GitHub 或交给 dot。

## 启用自动巡检与自动同步

1. 将源码包合并到目标 GitHub 仓库的默认分支，务必包含 `domains.json`、`.github/workflows/source_patrol.yml`、`tools/patrol_sources.py`、`core/` 与 `fast_scrapers.py`。不要只是上传 YAML 和 JSON，也不要上传 `.git/` 或个人数据。仓库还需开启 Actions 和 Issues。
2. 在 GitHub 选 **Actions → Source Domain Patrol → Run workflow**，手动运行并查看 `patrol-report`。v2.4 起此工作流仅手动触发，日常巡检见 [本机维护说明](V24.md)。任一源连续两次最小链路失败才创建或更新带 `source-patrol`、`needs-dot` 的 Issue。配置或运行错误不要误判为域名失效。
3. 先确认在未登录浏览器中能打开 Raw HTTPS 地址并看到 JSON。当前默认地址返回 404，必须先把文件合入目标分支，或换成可匿名访问的发布地址。在应用 **设置 → 网络、源站同步与阅读缓存** 填入该地址，开启自动同步并保存，再到 **源站管理 → 同步远端 domains.json** 验证；重启约 2 秒后会在后台自动同步一次。私有仓库请发布单独的公开域名表或保留手动更新，不要把令牌放进 URL；也不要把本机代理地址配给 GitHub runner。
4. 同步成功后客户端会原子更新 `config/domains_cache.json` 并应用候选域名，无需重打包；更新失败保留最近一次有效缓存，首次运行使用内置表。域名和站点签名必须匹配产品内置规则；新站点通过插件或审查后的代码变更引入。

## 给 dot 的任务

dot 能访问仓库和 Issue 时，只给仓库链接和下方任务文本，不用上传文件。不能访问时，只传**最新 `domains.json`、异常 Issue 正文和当次 `patrol_report.json`**。只有无法复现才额外给巡检脚本及相关爬虫源码（也可给本源码包）。**不要上传数据库、漫画、截图、模型、备份、API Key、PAT 或 Cookie。** 若可设置定时任务，建议北京时间 11:30，先手动验证一次仓库读取权限。

```text
每天北京时间 11:30 检查 qwq13243/RawMangaManager 的 Open Issue；
只处理同时标有 source-patrol、needs-dot 的 Issue。没有则静默结束。
先区分网络失败、域名变化、页面解析变化。仅在可正常访问的公开页面验证候选：
HTTPS 首页签名、固定关键词搜索、首条作品章节列表；可正常访问时再确认图片链接。
用仓库巡检脚本复核；没有脚本环境，报告哪些是浏览器观察，不假报通过。
候选通过后只改 domains.json：更新 active_domain、把域名去重移到 seeds 首项、
填写 UTC 的 updated_at、last_verified_at 及 updated_by，保持 schema、域名规则和签名不变。
有权限就从默认分支提待审 PR，写明验证证据、报告和关联 Issue。不要直推或自动合并，
已有 PR 不重复；仍有未恢复的源不要写 Closes。无权限只交差异与证据。
若是页面解析变化，把最小变化和复现结果转交维护者；无法验证则保留配置并说明原因。
```

## 维护入口

- 界面：`ui/theme.py`、`ui/visuals.py`、`ui/views/`；阅读器及单页重译：`reader.py`。
- 源站：`domains.json`、`core/sources/domain_sync.py`、`tools/patrol_sources.py`。插件目录 `sources_plugins/` 不随用户数据发布；Python 插件可执行本机代码，不是沙盒，安装前审阅。JSON 模板与契约示例见 `tests/test_sources.py`。
- 迁移：`core/db/schema.py`；兼容数据接口：`core/database.py`；调度与资源互斥：`core/tasks.py`、`core/task_guard.py`。
