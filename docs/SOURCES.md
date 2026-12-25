# 源站与域名同步

[返回主页](../README.md) · [查看域名表](../domains.json) · [下载原始 JSON](https://raw.githubusercontent.com/qwq13243/RawMangaManager/main/domains.json) · [查看变更历史](https://github.com/qwq13243/RawMangaManager/commits/main/domains.json)

![源站管理页，右上角可同步域名表，来源卡片可单独探测](screenshots/sources.png)

## 应该点哪个按钮？

| 遇到的情况 | 建议操作 |
| --- | --- |
| KlManga 或 NicoManga 换了入口 | 点「同步远端 domains.json」，完成后对对应来源点「立即探测」 |
| 想快速检查连接 | 点「全部连通检测」。连通不代表每一话都能读取 |
| 首页可用，但搜不到作品或目录异常 | 源码版点「重新巡检」，查看失败分区，再核对同一作品是否有公开章节 |
| 只有一部作品缺话 | 核对作品版本、番外、登录要求和公开范围。NAVER 可在详情页手动更新完整目录 |
| 卷包链接打开后出现确认页 | 在浏览器完成取件，再导入本地文件。巡检只验证索引和镜像数量 |

## 哪些更新会自动生效？

**KlManga、NicoManga** 使用同一份域名表。默认开启「启动后和请求失败时自动同步」，也可以在设置中关闭。若曾自定义「远端域名表 HTTPS 地址」，可将它恢复为下列地址。

```text
https://raw.githubusercontent.com/qwq13243/RawMangaManager/main/domains.json
```

程序检查表结构、内置域名规则及站点签名标识，将通过校验的配置写入本机 `config/domains_cache.json`。同步失败时保留原缓存。网站是否能正常提供目录还需要单独检查。

**NAVER、Rawdevart、13DL、MANGA ZIP** 使用内置适配器。解析规则变动需要更新软件或源码。域名表只包含入口配置，不下发 Python 代码。

## 巡检结果怎么看？

- **正常** 表示本次固定样本通过，不保证所有作品都可读。
- **观察** 表示发现跳转、样本变化或目录异常等情况。先检查备用样本，避免把搜索排名变化当成故障。
- **失败** 表示该组可用样本均未通过。请保留来源、分区、时间和失败阶段，稍后重试。

上图是初次打开的演示界面。最新检查结果来自各自电脑上的 `reports/latest.json`，此页不显示实时可用率。反馈问题时请隐去个人路径、书库、凭据和带签名的链接。

## 域名变更如何发布？

维护端完成七个巡检日的观察后，只有既有候选域名之间的切换才允许自动发布。候选变更须通过隔离测试、实网检查和应用后的复验。若已发布的变更需要回滚，会用新的提交恢复原配置。陌生域名需要人工核实。

[维护与回滚步骤](V24.md) · [域名表的提交记录](https://github.com/qwq13243/RawMangaManager/commits/main/domains.json)
