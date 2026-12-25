"""Daily inspection, independent of the GUI, user database and user plugins."""
import argparse
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.patrol_cases import CASES, source
from tools.patrol_sources import PatrolSettings, check_source
from tools.check_originals import inspect
from core.database import set_db
from core.sources.domain_sync import bundled_manifest
from core.sources.registry import SourceRegistry

ZONE = timezone(timedelta(hours=8))
REPORTS = ROOT / "reports"


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf8", dir=path.parent, delete=False) as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def history(folder, today):
    records = {}
    for path in sorted((folder / "daily").glob("*.json"), reverse=True):
        if path.stem >= today:
            continue
        doc = read(path)
        if doc.get("day") == path.stem and set(doc.get("cases", {})) == set(CASES):
            records[path.stem] = doc
        if len(records) == 30:
            break
    return list(records.values())


def eligible(records, now):
    # Only completed Shanghai dates count. Reruns and skipped days cannot unlock repairs.
    return len({r["day"] for r in records if "2026-12-25" <= r["day"] < now.date().isoformat()}) >= 7


def probe(reg, case, index, domains=None):
    start = time.monotonic()
    try:
        if case in ("klmanga", "nicomanga"):
            entry = (domains or bundled_manifest()["sources"])[case]
            r = check_source(reg.get(case), entry, CASES[case][index][0])
            r["configured"] = entry["active_domain"]
        else:
            r = inspect(reg, case, True, index)
    except Exception as exc:
        r = dict(ok=False, stage="setup", error=type(exc).__name__)
    r["seconds"] = round(time.monotonic() - start, 2)
    return r


def warnings(case, r, records, now):
    issues = []
    if r.get("duplicates"):
        issues.append("目录重复")
    if r.get("domain") and r["domain"] != r["configured"]:
        issues.append("域名跳转")
    if case in ("naverko", "rawdevart") and r.get("published"):
        try:
            if (now.date() - datetime.fromisoformat(r["published"]).date()).days >= 14:
                issues.append("样本超过14天未更新")
        except ValueError:
            issues.append("日期格式变化")
    for doc in records:
        last = doc["cases"][case]["attempts"][0]
        if not last["ok"] or last.get("target") != r.get("target"):
            continue
        for field, label in (("rows", "目录骤减"), ("mirrors", "镜像骤减")):
            if r.get(field, 0) < last.get(field, 0) * 0.7:
                issues.append(label)
        if (r.get("published") or "") < (last.get("published") or ""):
            issues.append("更新日期倒退")
        if r.get("highest", 0) < last.get("highest", 0):
            issues.append("最大编号倒退")
        if r.get("domain") != last.get("domain"):
            issues.append("入口变化")
        break
    return issues


def evaluate(case, run, records, now):
    attempts = [run(0)]
    first = attempts[0]
    issues = warnings(case, first, records, now) if first["ok"] else ["主样本未通过"]
    if not first["ok"]:
        for index in range(1, len(CASES[case])):
            attempts.append(run(index))
            if attempts[-1]["ok"]:
                break
    failed = not any(r["ok"] for r in attempts)
    streak = 0
    if failed:
        streak = 1
        for doc in records:
            if doc["cases"][case]["state"] != "failed":
                break
            streak += 1
    return dict(source=source(case), state="failed" if failed else "watch" if issues else "ok",
                issues=issues, streak=streak, attempts=attempts)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--verify", action="store_true", help="独立验证，不计入观察天数")
    parser.add_argument("--client", action="store_true", help="检查客户端缓存，独立于维护任务")
    args = parser.parse_args()
    now = datetime.now(ZONE)
    day = now.date().isoformat()
    records = history(REPORTS, day)
    daily = REPORTS / "daily" / (day + ".json")
    start = read(daily)["started"] if daily.exists() else now.isoformat()
    doc = dict(started=start, day=day, checked=now.isoformat(), prior_days=len(records),
               mode="repair" if eligible(records, now) else "observe", cases={})
    domains = dict(bundled_manifest()["sources"])
    if args.client:
        from core.sources.domain_sync import domain_sync, parse_manifest
        doc["mode"] = "client"
        try:
            domains.update(domain_sync._approved(parse_manifest(domain_sync.cache_path.read_bytes())))
        except (OSError, ValueError):
            domains = dict(bundled_manifest()["sources"])
    set_db(PatrolSettings(remote_domains_auto_sync="0", timeout="15"))
    with tempfile.TemporaryDirectory() as tmp:
        reg = SourceRegistry(plugins_dir=Path(tmp) / "empty", use_cache=args.client)
        doc["rules_v1"] = {a.key: a.rules for a in reg.all() if a.key not in domains}
        for case in CASES:
            result = evaluate(case, lambda i: probe(reg, case, i, domains), records, now)
            doc["cases"][case] = result
            print(case, result["state"], *result["issues"], flush=True)
    stamp = now.strftime("%Y%m%d-%H%M%S-%f") + ".json"
    if args.client:
        write(REPORTS / "client.json", doc)
    elif args.verify:
        write(REPORTS / "verify.json", doc)
    else:
        write(REPORTS / "runs" / stamp, doc)
        write(daily, doc)
        write(REPORTS / "latest.json", doc)
        if any(r["state"] != "ok" for r in doc["cases"].values()):
            write(REPORTS / "incidents" / stamp, doc)
    print(doc["mode"], len(records), "patrol-complete", flush=True)
    return int(any(r["state"] == "failed" for r in doc["cases"].values()))


if __name__ == "__main__":
    sys.exit(main())
