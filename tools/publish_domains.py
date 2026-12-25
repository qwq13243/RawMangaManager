"""Publish one verified source configuration change or its exact reversal, never other local commits."""
import os
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import source_repair as repair
from tools.patrol_all import ZONE, read, write
from core.sources.domain_sync import parse_manifest
from tools.patrol_cases import source

URL = "https://github.com/qwq13243/RawMangaManager.git"
NAME = "domains.json"
BRANCH = "refs/heads/main"


def publish():
    git, require = repair.git, repair.require
    report = repair.gate(datetime.now(ZONE))
    log = repair.LOG
    require(not (log / "pending.json").exists(), "存在未完成的维护")
    record = read(log / "last.json")
    require(record["file"] == NAME and record["status"] in ("已应用", "已回滚"), "仅发布源站配置或回滚")
    require(record["id"].isdigit() and record.get("commit"), "未提交的修复")
    require(git("symbolic-ref", "HEAD").decode().strip() == BRANCH, "仅限 main")
    require(git("remote", "get-url", "--push", "--all", "origin").decode().splitlines() == [URL]
            and git("remote", "get-url", "origin").decode().strip() == URL, "远端不匹配")
    head = repair.clean()
    rollback = record["status"] == "已回滚"
    parent = record["commit"] if rollback else record["base"]
    if not rollback:
        require(head == record["commit"], "修复提交已变化")
    require(git("rev-list", "--parents", "-1", head).decode().split() == [head, parent],
            "需要单一修复提交")
    require(git("diff", "--name-only", parent, head).splitlines() == [b"domains.json"],
            "提交包含其他文件")
    before, after = [git("show", rev + ":" + NAME) for rev in (parent, head)]
    old, new = (after, before) if rollback else (before, after)
    case = record["case"]
    repair.validate(case, NAME, old, new)
    key = source(case)
    manifest = parse_manifest(new)
    require(old == git("show", record["base"] + ":" + NAME), "原始域名表不匹配")
    for filename, content in (("before", old), ("after", new)):
        require((log / record["id"] / filename).read_bytes().replace(b"\r\n", b"\n") == content,
                "域名表与验证记录不符")
    if not rollback:
        primary = report["cases"][case]["attempts"][0]
        require(report["checked"] >= record["time"] and primary["ok"], "需要修复后复查")
        if key in manifest["sources"]:
            target = manifest["sources"][key]["active_domain"]
            require(primary["domain"] == target and primary["configured"] == target
                    and primary["attempted"][0]["ok"] and primary["attempted"][0]["domain"] == target,
                    "需要修复后直接命中新域名")
        else:
            require(report.get("rules_v1", {}).get(key) == manifest["rules_v1"][key],
                    "复验配置与待发布规则不一致")
        require(all(item["attempts"][0]["ok"] for item in report["cases"].values()), "主样本尚未全部通过")

    def remote_head():
        return git("ls-remote", "--exit-code", "origin", BRANCH).decode().split()[0]

    remote = remote_head()
    if remote != head:
        require(remote == parent, "远端与修复基线不一致，禁止夹带其他本地提交或覆盖远端变更")
        git("-c", "push.followTags=false", "push", "origin", head + ":" + BRANCH)
        require(remote_head() == head, "远端提交核对失败")
    write(log / record["id"] / "published.json", dict(commit=head, status=record["status"],
                                                      time=datetime.now(ZONE).isoformat()))
    return head


if __name__ == "__main__":
    os.environ.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    print(publish())
