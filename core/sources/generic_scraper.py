"""Declarative scraper for CSS-addressable search, chapters and images."""
from __future__ import annotations

import re
from string import Formatter
from urllib.parse import quote_plus, urljoin, urlsplit

import bs4
import soupsieve

from fast_scrapers import MovingDomainScraper
from .domain_sync import DNS_NAME
from .registry import SourceCapabilities, SourceSpec


def _text_from(node, expression):
    selector, marker, attrs = expression.partition("@")
    node = node.select_one(selector) if selector else node
    if node is None:
        return ""
    if not marker or attrs == "text":
        return node.get_text(" ", strip=True)
    return next((str(node.get(attr)).strip() for attr in attrs.split("|") if node.get(attr)), "")


def _url(base, value):
    if not value:
        return ""
    target = urljoin(base, value)
    parsed = urlsplit(target)
    return target if parsed.scheme == "https" and parsed.hostname and not parsed.netloc.count("@") else ""


class GenericJsonScraper(MovingDomainScraper):
    def __init__(self, config):
        self.source_name = config["label"]
        self._SEED_DOMAINS = tuple(config["seeds"])
        self._HOST_PATTERN = config["host_pattern"]
        self._SETTING_KEY = f"plugin_{config['key']}_base_domain"
        self._SIGNATURE = config["signature"].casefold()
        policy = config.get("download_policy", {})
        self.download_policy_overrides = {key: policy[key] for key in ("split_long_images",) if key in policy}
        self.referer_mode = policy.get("referer_mode", "chapter_url")
        self.rules = config["rules"]
        super().__init__()

    def _looks_like_site(self, html_text):
        return self._SIGNATURE in html_text.casefold()

    def _page(self, url):
        if not self.domain_resolver.extract(url) or not _url(url, url):
            raise ValueError("页面 URL 不属于该源站")
        with self._request("GET", url) as response:
            response.raise_for_status()
            return bs4.BeautifulSoup(response.text, "html.parser"), response.url

    def search(self, keyword):
        rules = self.rules.get("search")
        if rules is None:
            return []
        url = rules["url_template"].format(domain=self.base_domain, keyword=quote_plus(keyword))
        soup, page = self._page(url)
        results = []
        for node in soup.select(rules["item_selector"]):
            title = _text_from(node, rules["title_selector"])
            href = _url(page, _text_from(node, rules["url_selector"]))
            if title and self.domain_resolver.extract(href):
                cover = _url(page, _text_from(node, rules.get("cover_selector", "@none")))
                results.append({"title": title, "url": href, "cover_url": cover,
                                "source": self.source_name, "chapter_count": 0})
        return results

    def get_chapters_and_cover(self, manga_url):
        rules = self.rules["chapters"]
        soup, page = self._page(manga_url)
        cover = _url(page, _text_from(soup, rules.get("cover_selector", "@none")))
        chapters = []
        seen = set()
        for node in soup.select(rules["item_selector"]):
            title = _text_from(node, rules["title_selector"])
            url = _url(page, _text_from(node, rules["url_selector"]))
            if not title or url in seen or not self.domain_resolver.extract(url):
                continue
            seen.add(url)
            chapter = {"title": title, "url": url, "source": self.source_name}
            if rules.get("updated_at_selector"):
                chapter["published_at"] = _text_from(node, rules["updated_at_selector"])
            chapters.append(chapter)
        if rules.get("reverse_order", False):
            chapters.reverse()
        return cover or None, chapters

    def get_chapters(self, manga_url):
        return self.get_chapters_and_cover(manga_url)[1]

    def download_manga_cover(self, manga_url, save_dir, chapter_url=None):
        cover, _ = self.get_chapters_and_cover(manga_url)
        return self._download_cover_common(cover, manga_url, save_dir)

    def download_chapter(self, manga_save_path, chapter_title, chapter_url,
                         progress_callback=None, cancel_check=None, dl_url=None):
        if cancel_check and cancel_check():
            return False, None
        rules = self.rules["images"]
        soup, page = self._page(chapter_url)
        urls = {}
        for node in soup.select(rules["img_selector"]):
            value = _text_from(node, "@" + "|".join(rules["attrs"]))
            url = _url(page, value)
            if url and not any(token in url.casefold() for token in rules.get("exclude_substrings", ())):
                urls[url] = None
        if not urls:
            self._last_diagnostics = {"reason": "图片选择器未匹配章节图片"}
            return False, None
        self._last_expected_pages = len(urls)
        directory = self._chapter_dir(manga_save_path, chapter_title)
        referer = self.base_url if self.referer_mode == "base_url" else page
        targets = self._image_targets(urls, referer=referer)
        result = self._download_image_sequence(targets, directory, progress_callback=progress_callback,
                                               cancel_check=cancel_check)
        return not result.cancelled and result.saved == len(urls) and not getattr(result, "failed", 0), str(directory)


def make_json_source(config):
    if not isinstance(config, dict) or type(config.get("schema_version")) is not int or config["schema_version"] != 1:
        raise ValueError("JSON 插件要求 schema_version: 1")
    for name in ("key", "label", "host_pattern", "signature"):
        if not isinstance(config.get(name), str) or not config[name].strip() or len(config[name]) > 253:
            raise ValueError(f"JSON 插件字段无效：{name}")
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,47}", config["key"]):
        raise ValueError("无效的插件 key")
    seeds = config.get("seeds")
    pattern = re.compile(config["host_pattern"])
    if (not isinstance(seeds, list) or not 1 <= len(seeds) <= 64
            or any(not isinstance(host, str) or not DNS_NAME.fullmatch(host) or not pattern.fullmatch(host)
                   for host in seeds)):
        raise ValueError("seeds 必须是 host_pattern 覆盖的纯域名")
    flags = config.get("capabilities", {})
    policy = config.get("download_policy", {})
    rules = config.get("rules")
    if (not isinstance(flags, dict) or not isinstance(policy, dict) or not isinstance(rules, dict)
            or any(type(value) is not bool for value in flags.values())):
        raise ValueError("capabilities、download_policy 和 rules 必须是对象")
    if flags.get("direct_download") or flags.get("canonical_url"):
        raise ValueError("特殊规范化或直链下载请使用 Python 插件")
    if (type(policy.get("split_long_images", False)) is not bool
            or policy.get("referer_mode", "chapter_url") not in ("chapter_url", "base_url")):
        raise ValueError("无效的下载策略")
    searchable = flags.get("search", True)
    sections = {"chapters": ("item_selector", "title_selector", "url_selector"), "images": ("img_selector",)}
    if searchable:
        sections["search"] = ("item_selector", "title_selector", "url_selector", "url_template")
    for name, fields in sections.items():
        section = rules.get(name)
        if not isinstance(section, dict) or any(not isinstance(section.get(field), str) or not section[field]
                                                 for field in fields):
            raise ValueError(f"rules.{name} 缺少必填规则")
        for field, expression in section.items():
            if field.endswith("_selector"):
                if not isinstance(expression, str):
                    raise ValueError(f"rules.{name}.{field} 应为字符串")
                selector = expression.partition("@")[0]
                if selector:
                    soupsieve.compile(selector)
    if searchable:
        template = rules["search"]["url_template"]
        fields = {field for _, field, _, _ in Formatter().parse(template) if field is not None}
        if fields != {"domain", "keyword"} or not template.startswith("https://{domain}/"):
            raise ValueError("搜索 URL 必须以 https://{domain}/ 开头并包含 {keyword}")
    for field in ("attrs", "exclude_substrings"):
        value = rules["images"].get(field, [] if field == "exclude_substrings" else None)
        if (not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value)
                or (field == "attrs" and not value)):
            raise ValueError(f"图片规则 {field} 无效")
    rules["images"]["exclude_substrings"] = [item.casefold() for item in rules["images"].get("exclude_substrings", [])]
    capabilities = SourceCapabilities(search=searchable, cover=flags.get("cover", True),
                                      mirror_hosts=tuple(seeds), host_pattern=config["host_pattern"])
    return SourceSpec(config["key"], config["label"], capabilities=capabilities), GenericJsonScraper(config)
