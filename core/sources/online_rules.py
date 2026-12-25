"""Versioned data-only configuration for the four fixed-site adapters."""
import re
from collections import Counter

import soupsieve

# The schema and transport boundaries ship with the client, independent of downloaded data.
DEFAULTS = {
    "naverko": {
        "host": "comic.naver.com",
        "search_path": "/api/search/{section}?keyword={query}&page=1",
        "weekday_path": "/api/webtoon/titlelist/weekday?week={day}",
        "directory_path": "/api/article/list?titleId={id}&page={page}",
        "detail_path": "/{section}/detail?titleId={id}&no={number}",
        "search_key": "searchList", "weekday_key": "titleList", "title_key": "titleName",
        "episodes_key": "articleList", "subtitle_key": "subtitle",
        "image_selector": "img[id^=content_image_], .wt_viewer img[alt='comic content']",
        "image_attr": "data-src"
    },
    "rawdevart": {
        "host": "rawdevart.art",
        "search_path": "/spa/search?query={query}&page=1",
        "directory_path": "/spa/manga/{id}",
        "detail_path": "/spa/manga/{id}/{number}",
        "search_key": "manga_list", "title_key": "ja_manga_name", "id_key": "manga_id",
        "episodes_key": "chapters", "number_key": "chapter_number",
        "detail_key": "chapter_detail", "content_key": "chapter_content",
        "image_selector": "img[data-src]", "image_attr": "data-src"
    },
    "thirteendl": {
        "host": "13dl.me", "search_path": "/search/{query}/",
        "search_selector": "a.cluetip[href*='/dl/']", "link_attr": "href",
        "title_attr": "title", "mirror_selector": "a[href]", "mirror_attr": "href"
    },
    "mangazip": {
        "host": "manga-zip.is", "search_path": "/?s={query}",
        "search_selector": "h2 a[rel=bookmark]", "link_attr": "href",
        "title_attr": "text", "mirror_selector": "a[href]", "mirror_attr": "href"
    }
}

HOSTS = {
    "naverko": {"comic.naver.com", "m.comic.naver.com"},
    "rawdevart": {"rawdevart.art", "www.rawdevart.art"},
    "thirteendl": {"13dl.me", "www.13dl.me", "13dl.app", "www.13dl.app"},
    "mangazip": {"manga-zip.is", "www.manga-zip.is"}
}
TOKEN = re.compile(r"\{[a-z]+\}")


def valid_field(site, key, value, default):
    if not isinstance(value, str) or not value.strip() or len(value) > 240:
        return False
    if key == "host":
        return value in HOSTS[site]
    if key.endswith("_path"):
        plain = TOKEN.sub("x", value)
        return (re.fullmatch(r"/[a-zA-Z0-9_./?=&~-]*", plain) and "//" not in plain and ".." not in plain
                and Counter(TOKEN.findall(value)) == Counter(TOKEN.findall(default)))
    if key.endswith("_selector"):
        if not re.fullmatch(r"""[a-zA-Z0-9_ .#\[\]'"/=^*,$>~-]+""", value) or value.count(",") > 3:
            return False
        try:
            soupsieve.compile(value)
            return True
        except soupsieve.SelectorSyntaxError:
            return False
    if key.endswith("_attr"):
        return value in ("href", "src", "title", "text", "alt") or re.fullmatch(r"data-[\w-]{1,48}", value)
    return re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", value)


def validate_rules(rules):
    if not isinstance(rules, dict) or rules.keys() != DEFAULTS.keys():
        raise ValueError("四源规则不完整或含未知来源")
    for site, defaults in DEFAULTS.items():
        entry = rules[site]
        if not isinstance(entry, dict) or entry.keys() != defaults.keys():
            raise ValueError(f"{site} 规则字段不匹配")
        for key, default in defaults.items():
            if not valid_field(site, key, entry[key], default):
                raise ValueError(f"{site} 规则无效：{key}")
    return rules
