"""Opt-in small live probe. Never follows links to external file hosts."""
import argparse
from datetime import datetime, timezone
from io import BytesIO
import json
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PIL import Image
from core.database import DBHelper, reset_db, set_db
from core.http import fetch_bytes
from core.sources.registry import SourceRegistry
from core.sources.domain_sync import source_http_policy
from core.sources.ranges import limits
from tools.patrol_cases import CASES as SAMPLES, select

CASES = ("naverko", "bestChallenge", "challenge", "weekday", "rawdevart", "thirteendl", "mangazip")


def inspect(reg, case, sample, index=0):
    out = dict(case=case, time=datetime.now(timezone.utc).isoformat(), ok=False, stage="search")
    try:
        channel = case in ("bestChallenge", "challenge", "weekday")
        src = reg.get("naverko" if channel else case)
        keyword, target = SAMPLES[case][index]
        out["target"] = target
        results = src.scraper.search(keyword, section=case) if channel else src.search(keyword)
        out["matches"] = len(results)
        if not results:
            raise ValueError("empty")
        if case == "weekday":
            out.update(ok=True, up=sum(bool(x.get("chapter_range")) for x in results))
            return out
        out["stage"] = "identity"
        out["rank"], work = select(results, target)
        url = work["url"]
        out["title"] = work["title"]
        out["stage"] = "directory"
        rows = src.directory(url, recent=True) if src.key == "naverko" else src.get_chapters(url)
        bounds = limits(rows, src.capabilities.acquisition == "volume")
        if bounds:
            out.update(lowest=float(bounds[0]), highest=float(bounds[1]))
        out["rows"] = len(rows)
        out["duplicates"] = len(rows) - len({row.get("release_id") or row["url"] for row in rows})
        out["first"] = rows[0]["title"]
        out["published"] = rows[0].get("published_at")
        if src.capabilities.acquisition == "volume":
            out.update(stage="index", mirrors=sum(len(json.loads(row["dl_url"])) for row in rows),
                       archive="not tested")
            if not out["mirrors"]:
                raise ValueError("无镜像")
        else:
            out.update(stage="pages")
            pages = src.pages(rows[0]["url"])
            if not pages:
                raise ValueError("empty")
            out["images"] = len(pages)
            if sample:
                out["stage"] = "image"
                raw, err = fetch_bytes(src.session, pages[0], referer=src.base_url + "/",
                                       policy=source_http_policy(src.http_policy))
                if not raw:
                    raise ValueError(err)
                with Image.open(BytesIO(raw)) as im:
                    im.load()
                    out["size"] = im.size
        out["ok"] = True
    except Exception as exc:
        out.update(error=type(exc).__name__, reason=str(exc).split("https://")[0][:120])
    return out


def main():
    parser = argparse.ArgumentParser(description="仅访问公开源，不使用现有书库和用户插件。NAVER 仅检查第一页。")
    parser.add_argument("--sample", action="store_true", help="每个连载分区在内存中解码第一张图")
    parser.add_argument("--source", action="append", choices=CASES)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        set_db(DBHelper(str(Path(tmp) / "probe.db")))
        try:
            from core.database import db
            db.set_setting("remote_domains_auto_sync", "0")
            reg = SourceRegistry(plugins_dir=Path(tmp) / "empty", use_cache=False)
            failed = 0
            for case in args.source or CASES:
                result = inspect(reg, case, args.sample)
                print(json.dumps(result, ensure_ascii=False), flush=True)
                failed += not result["ok"]
            return int(bool(failed))
        finally:
            reset_db()


if __name__ == "__main__":
    raise SystemExit(main())
