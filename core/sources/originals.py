"""Original-language serials and Japanese volume indexes. No login automation."""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit

from bs4 import BeautifulSoup

from core.http import fetch_bytes
from core.sources.domain_sync import bundled_manifest, source_http_policy
from core.sources.online_rules import DEFAULTS
from core.sources.result import ChapterResult
from fast_scrapers import BaseFastScraper

VOLUMES = frozenset(("mangazip", "thirteendl"))


def https(url, pattern):
    p = urlsplit(url)
    if (p.scheme != "https" or p.username or p.password or p.port not in (None, 443)
            or not re.fullmatch(pattern, p.hostname or "", re.I)):
        raise ValueError("来源地址不匹配")
    return url


class Original(BaseFastScraper):
    def __init__(self):
        super().__init__()
        self.rules = dict(bundled_manifest().get("rules_v1", DEFAULTS)[self.source_name])
        self.last_check = ("unknown", "", "", 0)

    @property
    def base_domain(self):
        return self.rules["host"]

    @property
    def base_url(self):
        return "https://" + self.rules["host"]

    def get(self, url, *, html=False):
        target = https(urljoin(self.base_url, url), self.pattern)
        raw, error = fetch_bytes(self.session, target, referer=self.base_url + "/",
                                 policy=source_http_policy(self.http_policy))
        if raw is None:
            raise ValueError(error or "源站未返回数据")
        text = raw.decode("utf-8-sig", errors="replace")
        if html:
            return BeautifulSoup(text, "html.parser")
        try:
            return json.loads(text)
        except ValueError as exc:
            raise ValueError("未返回公开目录，可能需登录或暂不可用") from exc

    def check(self):
        start = time.monotonic()
        try:
            if not self.search(self.test_keyword):
                raise ValueError("样本无搜索结果")
            state, reason = "online", ""
        except Exception as exc:
            state, reason = "error", str(exc)[:200]
        self.last_check = (state, reason, datetime.now().isoformat(timespec="seconds"),
                           round(1000 * (time.monotonic() - start)))

    def item(self, title, url, cover=""):
        return dict(title=title.strip(), url=https(url, self.pattern),
                    source=self.source_name, cover_url=cover, chapter_count=0)

    def get_chapters(self, manga_url):
        return self.get_chapters_and_cover(manga_url)[1]

    def download_manga_cover(self, manga_url, save_dir, chapter_url=None):
        cover = self.cover_url(manga_url)
        return self._download_cover_common(cover, manga_url, save_dir) if cover else None

    def download_chapter_result(self, manga_save_path, chapter_title, chapter_url,
                                progress_callback=None, cancel_check=None, dl_url=None):
        stop = cancel_check or (lambda: False)
        if stop():
            return ChapterResult(status="cancelled")
        try:
            pages = self.pages(https(chapter_url, self.pattern))
            if not pages:
                raise ValueError("未找到公开正文图片")
            if stop():
                return ChapterResult(status="cancelled")
            directory = self._chapter_dir(manga_save_path, chapter_title)
            targets = self._image_targets(pages, referer=self.base_url + "/")
            run = self._download_image_sequence(targets, directory,
                                                progress_callback=progress_callback,
                                                cancel_check=stop)
            status = ("cancelled" if run.cancelled or stop() else
                      "ok" if run.saved == len(pages) and not run.failed else
                      "partial" if run.saved else "failed")
            return ChapterResult(status=status, saved=run.saved, expected=len(pages),
                                 dir=directory, errors=run.errors,
                                 diagnostics={"reason": run.errors[-1] if run.errors else status})
        except Exception as exc:
            return ChapterResult(status="cancelled" if stop() else "failed",
                                 diagnostics={"reason": str(exc)[:280]})


class Naver(Original):
    source_name = "naverko"
    pattern = r"(?:m\.)?comic\.naver\.com"
    test_keyword = "화산귀환"
    download_policy_overrides = {"split_long_images": False, "concurrency": 2}

    def search(self, keyword, section="webtoon"):
        rule = self.rules
        if section == "weekday":
            from datetime import timedelta
            day = datetime.now(timezone(timedelta(hours=9))).weekday()
            code = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")[day]
            rows = self.get(rule["weekday_path"].format(day=code))[rule["weekday_key"]]
            rows = sorted(rows, key=lambda r: not r.get("up"))
            section = "webtoon"
        elif section in ("webtoon", "bestChallenge", "challenge"):
            path = rule["search_path"].format(section=section, query=quote(keyword, safe=""))
            rows = self.get(path)[rule["search_key"]]
        else:
            raise ValueError("未知的韩漫分区")
        results = []
        for row in rows:
            if row.get("adult"):
                continue
            item = self.item(row[rule["title_key"]], f"{self.base_url}/{section}/list?titleId={int(row['titleId'])}",
                             row.get("thumbnailUrl", ""))
            item["chapter_range"] = "  UP" if row.get("up") else ""
            results.append(item)
        return results

    def work_id(self, url):
        return int(parse_qs(urlsplit(https(url, self.pattern)).query)["titleId"][0])

    def cover_url(self, url):
        info = self.get(f"/api/article/list/info?titleId={self.work_id(url)}")
        cover = info.get("thumbnailUrl") or info.get("socialShareImageUrl")
        return https(cover, r"[\w.-]+\.pstatic\.net") if cover else None

    def directory(self, url, *, recent=False, cancelled=None):
        rule = self.rules
        work = self.work_id(url)
        section = urlsplit(url).path.split("/")[1]
        if section not in ("webtoon", "bestChallenge", "challenge"):
            raise ValueError("请使用作品详情地址")
        rows = {}
        page = 1
        while True:
            if cancelled and cancelled():
                raise InterruptedError("已取消")
            data = self.get(rule["directory_path"].format(id=work, page=page))
            info = data["pageInfo"]
            if int(data["titleId"]) != work or int(info["page"]) != page:
                raise ValueError("章节分页不一致，保留原记录")
            episodes = data[rule["episodes_key"]]
            for row in episodes:
                if row.get("charge") or row.get("thumbnailLock"):
                    continue
                no = int(row["no"])
                published = row.get("serviceDateDescription", "")
                date = ""
                if re.fullmatch(r"\d{2}\.\d{2}\.\d{2}", published):
                    date = datetime.strptime(published, "%y.%m.%d").date().isoformat()
                rows[no] = dict(title=f"Ch.{no} · {row[rule['subtitle_key']]}", source=self.source_name,
                                url=f"{self.base_url}/{section}/detail?titleId={work}&no={no}",
                                release_id=f"{work}/{no}", published_at=date)
            if recent or page >= int(info["totalPages"]):
                break
            if page >= 150 or not episodes:
                raise ValueError("目录未完成，未覆盖原记录")
            page += 1
            time.sleep(0.22)
        if not rows:
            raise ValueError("无公开章节，可能需要登录或解锁")
        return list(rows.values())

    def get_chapters_and_cover(self, manga_url):
        return None, self.directory(manga_url)

    def pages(self, url):
        rule = self.rules
        parsed = urlsplit(https(url, self.pattern))
        match = re.fullmatch(r"/(webtoon|bestChallenge|challenge)/detail", parsed.path)
        if not match:
            raise ValueError("章节地址无效")
        path = rule["detail_path"].format(section=match[1], id=self.work_id(url),
                                          number=int(parse_qs(parsed.query)["no"][0]))
        images = self.get(path, html=True).select(rule["image_selector"])
        return list(dict.fromkeys(https(n.get(rule["image_attr"]) or n.get("src", ""),
                                        r"[\w.-]+\.pstatic\.net") for n in images))


class Rawdevart(Original):
    source_name = "rawdevart"
    pattern = r"(?:www\.)?rawdevart\.art"
    test_keyword = "キングダム"
    download_policy_overrides = {"concurrency": 2}

    def search(self, keyword):
        rule = self.rules
        rows = self.get(rule["search_path"].format(query=quote(keyword, safe="")))[rule["search_key"]]
        return [self.item(x.get(rule["title_key"]) or x["manga_name"],
                          f"{self.base_url}/g/ne{int(x[rule['id_key']])}", x.get("manga_cover_img") or "")
                for x in rows]

    def get_chapters_and_cover(self, manga_url):
        path = urlsplit(https(manga_url, self.pattern)).path
        mid = int(re.fullmatch(r"/g/ne(\d+)/?", path)[1])
        rule = self.rules
        data = self.get(rule["directory_path"].format(id=mid))
        cover = data["detail"].get("manga_cover_img_full") or data["detail"].get("manga_cover_img")
        rows = []
        seen = set()
        for x in data[rule["episodes_key"]]:
            number = re.sub(r"\.0+$", "", str(x[rule["number_key"]]))
            if not re.fullmatch(r"\d+(?:\.\d+)?", number):
                continue
            if number in seen:
                continue
            seen.add(number)
            rows.append(dict(title=f"第{number}話", source=self.source_name,
                             url=f"{self.base_url}/spa/manga/{mid}/{number}",
                             release_id=f"{mid}/{number}", published_at=x.get("chapter_date_published")))
        return urljoin(self.base_url, cover) if cover else None, rows

    def cover_url(self, url):
        return self.get_chapters_and_cover(url)[0]

    def pages(self, url):
        rule = self.rules
        # Keep saved chapter identities stable when an API route changes.
        match = re.fullmatch(r"/spa/manga/(\d+)/(\d+(?:\.\d+)?)/?", urlsplit(https(url, self.pattern)).path)
        if not match:
            raise ValueError("章节地址无效")
        item = self.get(rule["detail_path"].format(id=match[1], number=match[2]))[rule["detail_key"]]
        base = (item.get("server") or self.base_url).rstrip("/") + "/"
        html = BeautifulSoup(item[rule["content_key"]], "html.parser")
        return list(dict.fromkeys(https(urljoin(base, tag[rule["image_attr"]].lstrip("/")),
                                        r"(?:[\w-]+\.)*(?:rawuwu\.net|rawdevart\.art)")
                                  for tag in html.select(rule["image_selector"])))


def volume_range(name):
    found = re.findall(r"(?:^|[ ._\-\[\(])(?:vol\.?|v|第)[ _]?(\d{1,4})(?:[-~〜～](\d{1,4}))?(?!\d)", name, re.I)
    if len(found) != 1:
        return None
    first, last = found[0]
    low, high = int(first), int(last or first)
    return (low, high) if low <= high else None


def volume_rows(soup, url, source, selector="a[href]", attr="href"):
    groups = {}
    for node in soup.select(selector):
        if not node.get(attr):
            continue
        href = urljoin(url, node[attr])
        parsed = urlsplit(href)
        if parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username:
            continue
        name = unquote(parsed.path.rsplit("/", 1)[-1])
        if not re.search(r"\.(zip|rar|cbz|7z)(?:\.html?)?$", name, re.I):
            continue
        span = volume_range(name)
        if not span:
            continue
        first, last = span
        if parsed.scheme == "http":
            href = "https://" + href[7:]
        groups.setdefault((first, last), {})[href] = parsed.hostname
    rows = []
    for (start, end), links in sorted(groups.items(), key=lambda it: it[0][1], reverse=True):
        key = f"{start}-{end}" if end != start else str(start)
        rows.append(dict(title=f"第{key}巻", source=source, url=url.split("#")[0]+"#vol-"+key,
                         dl_url=json.dumps(list(links)), release_id=key, number=end))
    return rows


class VolumeIndex(Original):
    test_keyword = "キングダム"

    def search(self, keyword):
        rule = self.rules
        html = self.get(rule["search_path"].format(query=quote(keyword, safe="")), html=True)
        out = {}
        for a in html.select(rule["search_selector"]):
            if not a.get(rule["link_attr"]):
                continue
            url = urljoin(self.base_url, a[rule["link_attr"]])
            label = a.get(rule["title_attr"]) if rule["title_attr"] != "text" else ""
            title = label or a.get_text(" ", strip=True)
            if title and re.search(r"第?\d+(?:[-～〜]\d+)?巻|\bvol\b", title, re.I):
                out[url] = self.item(title, url)
        return list(out.values())

    def get_chapters_and_cover(self, manga_url):
        rule = self.rules
        parsed = urlsplit(https(manga_url, self.pattern))
        if rule["host"] != DEFAULTS[self.source_name]["host"]:
            manga_url = parsed._replace(netloc=rule["host"]).geturl()
        html = self.get(manga_url, html=True)
        rows = volume_rows(html, manga_url, self.source_name, rule["mirror_selector"], rule["mirror_attr"])
        if not rows:
            raise ValueError("未识别到带卷号的分卷链接，请在浏览器中核对")
        return None, rows

    def cover_url(self, url):
        return None

    def download_chapter_result(self, *args, **kwargs):
        return ChapterResult(status="failed", diagnostics={"reason": "网盘需要手动确认，请选择卷包并导入"})


class ThirteenDL(VolumeIndex):
    source_name = "thirteendl"
    pattern = r"(?:www\.|ww\d+\.)?13dl\.(?:me|app)"


class MangaZip(VolumeIndex):
    source_name = "mangazip"
    pattern = r"(?:www\.)?manga-zip\.is"


def add_originals(registry):
    from .registry import SourceCapabilities, SourceSpec
    for cls, label in [(Naver, "NAVER · 韩文条漫"), (Rawdevart, "Rawdevart · 日文"),
                       (ThirteenDL, "13DL · 单行本"), (MangaZip, "MANGA ZIP · 单行本")]:
        caps = SourceCapabilities(host_pattern=cls.pattern, cover=cls.source_name not in VOLUMES,
                                  language="ko" if cls is Naver else "ja",
                                  acquisition="volume" if cls.source_name in VOLUMES else "pages")
        registry.register(SourceSpec(cls.source_name, label, capabilities=caps), cls())
