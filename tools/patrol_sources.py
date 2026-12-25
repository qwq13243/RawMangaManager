"""Headless source qualification: homepage, known search and chapter listing."""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.sources.domain_sync import DomainSyncService, parse_manifest
from core.sources.ranges import limits
from tools.patrol_cases import CASES, select

logger = logging.getLogger(__name__)


class PatrolSettings(dict):
    get_setting = dict.get
    set_setting = dict.__setitem__


def check_source(adapter, entry, keyword):
    scraper = adapter.scraper
    scraper.apply_external_seeds(entry["active_domain"], entry["seeds"])
    scraper.domain_resolver.probe_limit = len(scraper.domain_resolver.candidates(current=scraper.base_domain))
    domain = scraper.domain_resolver.resolve(force=True)
    result = {
        "domain": domain.domain,
        "attempted": [{"domain": probe.domain, "ok": probe.ok, "reason": probe.reason}
                      for probe in domain.probes],
        "ok": False,
    }
    if not domain.ok:
        return {**result, "stage": "homepage", "reason": "未找到签名匹配的首页"}
    stage = "search"
    try:
        matches = adapter.search(keyword)
        if not matches:
            return {**result, "stage": stage, "reason": "固定关键词搜索没有结果"}
        stage = "identity"
        target = next((path for term, path in CASES[adapter.key] if term == keyword), None)
        if target:
            rank, work = select(matches, target)
        else:
            rank, work = next(((i, row) for i, row in enumerate(matches, 1)
                               if row.get("title", "").casefold() == keyword.casefold()), (0, None))
            if not work:
                raise ValueError("未匹配指定书名")
        result.update(rank=rank, target=target or keyword, title=work["title"])
        stage = "chapters"
        chapters = adapter.list_chapters(work["url"])
        if not chapters:
            return {**result, "stage": stage, "reason": "目标作品没有章节"}
        bounds = limits(chapters)
        if bounds:
            result.update(lowest=float(bounds[0]), highest=float(bounds[1]))
        result.update(first=chapters[0].get("title"), rows=len(chapters),
                      duplicates=len(chapters) - len({r["url"] for r in chapters}))
        return {**result, "ok": True, "stage": "complete", "matches": len(matches), "chapters": len(chapters)}
    except Exception as error:
        logger.warning("%s %s 巡检失败", adapter.key, stage, exc_info=True)
        return {**result, "stage": stage, "reason": str(error)[:500]}


def patrol(sources, source_registry, keyword):
    report = {}
    for key, entry in sources.items():
        adapter = source_registry.get(key)
        if adapter is None:
            raise ValueError(f"未找到巡检适配器：{key}")
        attempts = []
        for _ in range(2):
            result = check_source(adapter, entry, keyword)
            attempts.append(result)
            if result["ok"]:
                break
        report[key] = {"ok": attempts[-1]["ok"], "attempts": attempts}
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--domains", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--keyword", default="フリーレン")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    try:
        sources = DomainSyncService._approved(parse_manifest(args.domains.read_bytes()))
        from core.database import set_db
        from core.sources.registry import SourceRegistry
        set_db(PatrolSettings(remote_domains_auto_sync="0"))
        registry = SourceRegistry(plugins_dir=Path(__file__))
        results = patrol(sources, registry, args.keyword)
        args.report.write_text(json.dumps({"checked_at": datetime.now(timezone.utc).isoformat(),
                                          "keyword": args.keyword, "sources": results},
                                         ensure_ascii=False, indent=2), encoding="utf-8")
        return 0 if all(item["ok"] for item in results.values()) else 1
    except (ValueError, OSError) as error:
        logger.error("巡检配置或报告写入失败：%s", error)
        return 2


if __name__ == "__main__":
    sys.exit(main())
