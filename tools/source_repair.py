"""Local single-file promotion with a durable rollback journal. Run from the project root."""
import argparse
import ast
import io
import os
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.patrol_all import ROOT, REPORTS, ZONE, eligible, history, read, write
from tools.patrol_cases import CASES, source
from core.sources.domain_sync import parse_manifest
from core.sources.online_rules import DEFAULTS

LOG = REPORTS / "repairs"
CANDIDATE = ROOT / "backups" / "candidate"
FILES = {"fast_scrapers.py", "core/sources/originals.py", "domains.json"}
CLASSES = {"klmanga": "KlMangaFastScraper", "nicomanga": "NicoMangaFastScraper",
           "naverko": "Naver", "rawdevart": "Rawdevart", "thirteendl": "ThirteenDL", "mangazip": "MangaZip"}
METHODS = {"search", "get_chapters_and_cover", "directory", "pages", "_search_items",
           "_extract_image_urls", "_fallback_images_from_page", "_page_data"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT)


def clean():
    require(not git("status", "--porcelain", "--untracked-files=no"), "存在未提交修改，停止维护")
    return git("rev-parse", "HEAD").decode().strip()


def gate(now):
    day = now.date().isoformat()
    require(eligible(history(REPORTS, day), now), "观察未满七个检测日")
    report = read(REPORTS / "latest.json")
    require(report["mode"] == "repair" and report["day"] == day and set(report["cases"]) == set(CASES),
            "需要今日完整巡检")
    return report


def confirmed(case, report):
    current = report["cases"][case]
    require(current["state"] == "failed", "仅允许修复多样本均失败的来源")
    stamp = datetime.fromisoformat(report["checked"])
    for path in sorted((REPORTS / "runs").glob("*.json"), reverse=True):
        old = read(path)
        age = stamp - datetime.fromisoformat(old["checked"])
        if age > timedelta(hours=30):
            break
        if old["cases"][case]["state"] != "failed":
            break
        if age >= timedelta(minutes=15):
            return
    raise ValueError("至少间隔15分钟再次确认同一故障")


def validate(case, name, old, new):
    require(name in FILES and old != new, "无有效变更")
    key = source(case)
    if name == "domains.json":
        before, after = parse_manifest(old), parse_manifest(new)
        if key in DEFAULTS:
            require("rules_v1" in before and "rules_v1" in after, "缺少四源规则")
            target = after["rules_v1"][key]
            require(before["rules_v1"][key] != target, "目标规则未变化")
            before["rules_v1"][key] = target
            require(before == after, "只可修改目标来源的规则")
            return
        entry = before["sources"][key]
        domain = after["sources"][key]["active_domain"]
        require(domain != entry["active_domain"], "域名未变化")
        require(domain in entry["seeds"], "新域名需要人工确认")
        entry["active_domain"] = domain
        require(before == after, "只可切换已有候选域名")
        return
    def fixed(data):
        tree = ast.parse(data)
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name == CLASSES[key]:
                for member in node.body:
                    if isinstance(member, ast.FunctionDef) and member.name in METHODS:
                        member.body = []
                    if (key in ("mangazip", "thirteendl") and isinstance(member, ast.Assign)
                            and len(member.targets) == 1 and isinstance(member.targets[0], ast.Name)
                            and member.targets[0].id in ("selector", "search_path")
                            and isinstance(member.value, ast.Constant)):
                        member.value = ast.Constant("")
        return ast.dump(tree)
    require(fixed(old) == fixed(new) and ast.dump(ast.parse(old)) != ast.dump(ast.parse(new)),
            "只能调整目标适配器的查询、目录或页面解析")


def run(folder, *args):
    subprocess.run([sys.executable, "-X", "utf8", "-X", "faulthandler", *args], cwd=folder,
                   env=dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONUTF8="1"),
                   timeout=420, check=True)


def live(folder, case, baseline):
    run(folder, "tools/patrol_all.py", "--verify")
    results = read(folder / "reports" / "verify.json")["cases"]
    require(set(results) == set(CASES), "巡检不完整")
    for k, r in results.items():
        first = r["attempts"][0]
        require(first["ok"] and not first.get("duplicates"), "主样本未通过 " + k)
        old = baseline["cases"][k]["attempts"][0]
        if old["ok"]:
            for metric in ("rows", "mirrors", "highest"):
                require(first.get(metric, 0) >= old.get(metric, 0) * 0.7, "样本退化 " + k)
    require(results[case]["state"] != "failed", "目标未恢复")


def replace(path, before, after):
    require(not path.is_symlink() and path.resolve() == path and path.read_bytes() == before,
            "文件已变化，拒绝覆盖")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(after)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def event(record, status):
    data = dict(record, status=status, time=datetime.now(ZONE).isoformat())
    write(LOG / record["id"] / "status.json", data)
    write(LOG / "last.json", data)


def commit(name, message):
    git("-c", "user.name=Dot Local", "-c", "user.email=dot@localhost",
        "commit", "--only", "-m", message, "--", name)


def rollback(record):
    name = record["file"]
    require(name in FILES and record["id"].isdigit(), "备份记录不合法")
    folder = LOG / record["id"]
    path = ROOT / name
    old, new = (folder / "before").read_bytes(), (folder / "after").read_bytes()
    head = git("rev-parse", "HEAD").decode().strip()
    require(head in (record["base"], record.get("commit")), "基线已变化，保留现场")
    if path.read_bytes() != old:
        replace(path, new, old)
    if head != record["base"]:
        commit(name, "Rollback source repair " + record["id"])
    event(record, "已回滚")
    (LOG / "pending.json").unlink(missing_ok=True)


def promote(case, name, report):
    require(not (LOG / "pending.json").exists(), "先恢复上次中断的操作")
    confirmed(case, report)
    base = clean()
    require(name in FILES, "未授权文件")
    path = ROOT / name
    old = path.read_bytes()
    new = (CANDIDATE / name).read_bytes()
    validate(case, name, old, new)
    record = dict(id=datetime.now(ZONE).strftime("%Y%m%d%H%M%S%f"), case=case, file=name, base=base)
    folder = LOG / record["id"]
    folder.mkdir(parents=True)
    (folder / "before").write_bytes(old)
    (folder / "after").write_bytes(new)
    event(record, "验证中")
    try:
        with tempfile.TemporaryDirectory() as tmp:
            trial = Path(tmp)
            with zipfile.ZipFile(io.BytesIO(git("archive", "--format=zip", base))) as archive:
                archive.extractall(trial)
            (trial / name).write_bytes(new)
            run(trial, "tools/check_code.py", "--strict")
            for test in sorted((trial / "tests").glob("test_*.py")):
                run(trial, str(test))
            for smoke in ("smoke_app", "smoke_originals"):
                run(trial, "tools/dev/" + smoke + ".py")
            live(trial, case, report)
        require(clean() == base and gate(datetime.now(ZONE)) == report, "基线或巡检报告已变化")
    except BaseException:
        event(record, "验证失败，未应用")
        raise
    write(LOG / "pending.json", record)
    try:
        replace(path, old, new)
        live(ROOT, case, report)
        require(path.read_bytes() == new, "复验时文件已变化")
        commit(name, "Repair " + case + " " + record["id"])
        record["commit"] = git("rev-parse", "HEAD").decode().strip()
        write(LOG / "pending.json", record)
        event(record, "已应用")
        (LOG / "pending.json").unlink()
    except BaseException:
        rollback(record)
        raise


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["apply", "rollback"])
    parser.add_argument("--case", choices=list(CASES))
    parser.add_argument("--file", choices=sorted(FILES))
    args = parser.parse_args()
    report = gate(datetime.now(ZONE))
    if args.action == "apply":
        require(args.case and args.file, "指定 --case 和 --file")
        promote(args.case, args.file, report)
    else:
        pending = LOG / "pending.json"
        if pending.exists():
            rollback(read(pending))
        else:
            record = read(LOG / "last.json")
            require(record["status"] == "已应用" and clean() == record["commit"], "无可安全回滚的版本")
            rollback(record)


if __name__ == "__main__":
    main()
