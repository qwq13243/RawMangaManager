# RawMangaManager v1.0.1

在 Windows 上管理本地漫画。搜索时对比不同来源的最新话号，订阅后挑选想下载的章节，再从上次停下的那一页继续读。日文机翻按需安装。

[安装与启动](#安装与启动) · [搜索与追更](#搜索与追更) · [六源在线更新](docs/SOURCES.md) · [维护指南](docs/V24.md) · [发行版本](https://github.com/qwq13243/RawMangaManager/releases)

![书库总览，顶部显示继续阅读，下方以黄/蓝状态外圈与已读进度展示各作品状态](docs/screenshots/library.png)

**v1.0.1 支持六个内置来源在线更新。** 旧版用户先升级一次客户端。需要更新源站入口或解析规则时，可在「源站管理」点「同步源站规则」（启动时不阻塞追更与下载）。只需联网使用软件，无需安装 Dot、登录 GitHub 或下载模型。

## 安装与启动

需要 Windows 10 / 11 和 Python，推荐 Python 3.12。下载 [main 分支源码](https://github.com/qwq13243/RawMangaManager/archive/refs/heads/main.zip)，解压到新目录，在含 `main.py` 的目录打开 PowerShell。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-runtime.txt
.\.venv\Scripts\python.exe main.py
```

搜索、下载和阅读无需安装翻译模型。后续也可使用 `启动.bat`，用 `.\启动.bat --check` 查看实际使用的解释器，用 `.\启动.bat --console` 查看启动报错。

**升级旧书库前**，先关闭程序，备份 `manga_manager.db`、配置和漫画目录。建议用副本验证迁移，核对书目和下载路径后再继续使用。详见[安装与迁移说明](docs/HANDOVER_V23.md)。

## 搜索与追更

1. 在「书库总览」点「添加订阅」，选择「全部来源」，输入原文书名或作品链接。
2. 比较同一作品的「话数 / 卷数」。可见结果会在后台补齐范围，滚动列表可继续查询。
3. 选中作品，核对标题，点「确认添加并获取章节」。首次订阅建立目录。
4. 以后点「检查并追更」，从新增记录中勾选要下载或机翻的章节（也可在「更多」菜单中一键直接追更）。
5. 书架卡片以**黄圈**（最新话待下载/待翻译）、**蓝圈**（最新话已翻待看）和 `已读 X / Y 话` 实时展示进度；源站孤立错号会自动隔离为「疑似错号」，详情页右键可「删除并屏蔽此异常话」。

![添加订阅，按作品、来源、话数或卷数对照搜索结果](docs/screenshots/search.png)

图中三家来源的正篇都到 **147 话**，番外只有 **3 话**，单行本到 **15 卷**。比较前先核对正篇、番外和版本。范围只表示能识别的最小与最大编号，中间可能缺话，卷号也不能直接换算成话号。

| 来源 | 适合的用法 | 注意事项 |
| --- | --- | --- |
| KlManga、NicoManga、Rawdevart | 日文连载，按话查看目录和下载 | 前两者同步候选域名，Rawdevart 同步解析规则 |
| NAVER | 韩文连载、今日连载、精选投稿、自由投稿 | 今日连载无需关键词。批量追更检查首屏，长期未更新时在详情页点「更新章节」 |
| 13DL、MANGA ZIP | 单行本检索、卷号和镜像整理 | 在浏览器完成取件后导入本地卷包，合卷保留为一个阅读单元 |

<details>
<summary>查看作品详情、章节筛选和卷包导入</summary>

![详情页，可筛选未读、已下载和已机翻的章节，并从右下角导入卷包](docs/screenshots/detail.png)

ZIP、CBZ 可直接导入。RAR、CBR 还需可用的 UnRAR。批量导入前请核对书名和卷号。请只获取和使用获准访问的内容。

</details>

## 阅读与日文机翻

双击已下载的章节打开阅读器。日漫可从右向左翻页，条漫可向下连续滚动。书库顶部的「继续阅读」会恢复上次的位置。

![双页阅读器，顶部切换原图与机翻，底部显示缩略图和阅读方向](docs/screenshots/reader.png)

| 快捷键 | 操作 |
| --- | --- |
| 方向键 | 根据阅读方向翻页或滚动 |
| 空格或鼠标中键 | 切换原图与已有译图 |
| `1` / `2` / `3` | 与上一页拼页、与下一页拼页、取消拼页 |
| `R` | 重新翻译当前页，双页模式处理当前两页 |

<details>
<summary>配置可选的 OCR、翻译与术语表</summary>

在同一虚拟环境中安装完整依赖，再将检测、MangaOCR 和 LaMa 模型放入 `models/` 对应目录。源码包不含模型权重。

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

- 在设置中选择检测器和翻译服务，支持 DBNet、RT-DETR、Ollama 及 OpenAI 兼容接口等。GPU 加速取决于显卡、驱动和 PyTorch 环境。
- 在作品详情中打开「术语表」，维护角色名、译名和称呼。手动修改的条目优先，可按需使用 Bangumi、中文维基或已配置的服务辅助校准。
- 启用在线翻译或联网术语提取前，请确认允许将相应文本发送给服务商。韩文条漫目前支持原图阅读，未接入韩文 OCR。

</details>

## 源站维护

KlManga 和 NicoManga 可同步候选入口，NAVER、Rawdevart、13DL 和 MANGA ZIP 可同步兼容的解析规则。源码版点「重新巡检」可检查本机当前缓存。新协议或超出规则范围的改动仍需升级程序。

[源站说明与排障](docs/SOURCES.md) · [六源配置](domains.json) · [配置变更历史](https://github.com/qwq13243/RawMangaManager/commits/main/domains.json) · [代码目录](docs/FILE_GUIDE.md)

书库、详情和阅读器截图使用程序自带的演示数据。搜索截图记录一次实际查询，源站内容可能变化。
