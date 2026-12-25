"""Hot update tests using synthetic responses, no access to a personal library."""
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bs4 import BeautifulSoup
from core.database import set_db
from core.sources.domain_sync import DomainSyncService, bundled_manifest, parse_manifest
from core.sources.online_rules import DEFAULTS
from core.sources.registry import SourceRegistry
from tools.patrol_sources import PatrolSettings
from tools.source_repair import validate


def raw(doc):
    return json.dumps(doc).encode()


class OnlineRules(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        settings = PatrolSettings(remote_domains_auto_sync="0")
        set_db(settings)
        self.registry = SourceRegistry(self.folder / "empty", use_cache=False)
        self.service = DomainSyncService(self.folder / "cache.json", self.registry, settings)
        self.doc = copy.deepcopy(bundled_manifest())
        self.doc["rules_v1"] = copy.deepcopy(DEFAULTS)
        self.rules = self.doc["rules_v1"]

    def sync(self):
        with patch("core.sources.domain_sync.fetch_bytes", return_value=(raw(self.doc), "")):
            return self.service.sync_remote()

    def test_naver_hot_update(self):
        n = self.registry.get("naverko").scraper
        self.rules["naverko"].update(search_path="/new/{section}?q={query}", search_key="books",
                                     image_selector="img.page", image_attr="data-page",
                                     detail_path="/view/{section}/{id}/{number}")
        result = self.sync()
        self.assertEqual(set(result.updated), set(DEFAULTS) | {"klmanga", "nicomanga"})
        with patch.object(n, "get", return_value=dict(books=[dict(titleName="A", titleId=1)])) as get:
            self.assertEqual(n.search("A&B")[0]["title"], "A")
            get.assert_called_once_with("/new/webtoon?q=A%26B")
        html = BeautifulSoup('<img class="page" data-page="https://image.pstatic.net/p.jpg">', "html.parser")
        with patch.object(n, "get", return_value=html) as get:
            self.assertEqual(n.pages("https://comic.naver.com/webtoon/detail?titleId=1&no=2"),
                             ["https://image.pstatic.net/p.jpg"])
            get.assert_called_once_with("/view/webtoon/1/2", html=True)

    def test_rawdevart_legacy_chapter(self):
        self.rules["rawdevart"].update(episodes_key="episodes", number_key="num",
                                      detail_path="/new/{id}/{number}", content_key="body")
        self.assertTrue(self.sync().ok)
        a = self.registry.get("rawdevart").scraper
        with patch.object(a, "get", return_value=dict(detail={}, episodes=[dict(num="70.5")])):
            row = a.get_chapters("https://rawdevart.art/g/ne7")[0]
        self.assertTrue(row["url"].endswith("/spa/manga/7/70.5"))
        with patch.object(a, "get", return_value={"chapter_detail": {"body": '<img data-src="/image.jpg">'}}) as get:
            self.assertEqual(a.pages(row["url"]), ["https://rawdevart.art/image.jpg"])
            get.assert_called_once_with("/new/7/70.5")

    def test_volume_sources(self):
        for site in ("thirteendl", "mangazip"):
            self.rules[site].update(search_selector="a.work", link_attr="data-link",
                                    mirror_selector="a.mirror", mirror_attr="data-file")
        self.assertTrue(self.sync().ok)
        search = BeautifulSoup('<a class="work" data-link="/book">Book 第1巻</a>', "html.parser")
        post = BeautifulSoup('<a class="mirror" data-file="https://example.org/Book_v1.zip">A</a>', "html.parser")
        for site in ("thirteendl", "mangazip"):
            a = self.registry.get(site).scraper
            with patch.object(a, "get", side_effect=[search, post]):
                self.assertEqual(a.get_chapters(a.search("Book")[0]["url"])[0]["release_id"], "1")

    def test_cache_and_rejection(self):
        self.rules["mangazip"]["search_selector"] = "a.book"
        self.assertTrue(self.sync().ok)
        cache = self.service.cache_path.read_bytes()
        for key, value in [("host", "example.org"), ("search_path", "//example.org/{query}"),
                           ("search_path", "/{query.__class__}"), ("search_selector", "a["),
                           ("search_selector", "a:has(script)"), ("python", "bad")]:
            with patch.dict(self.rules["mangazip"], {key: value}):
                self.assertFalse(self.sync().ok)
                self.assertEqual(self.service.cache_path.read_bytes(), cache)
        self.doc.pop("rules_v1")
        self.assertTrue(self.sync().ok)
        fresh = SourceRegistry(self.folder / "empty", use_cache=False)
        self.service.apply_cache(fresh.all())
        self.assertEqual(fresh.get("mangazip").rules["search_selector"], "a.book")
        self.doc["rules_v1"] = copy.deepcopy(DEFAULTS)
        self.assertTrue(self.sync().ok)
        self.assertEqual(self.registry.get("mangazip").rules, DEFAULTS["mangazip"])
        with self.assertRaises(ValueError):
            parse_manifest(b'{"rules_v1":{}, "rules_v1":{}}')

    def test_scope(self):
        for case, key in (("challenge", "naverko"), ("rawdevart", "rawdevart"),
                          ("mangazip", "mangazip"), ("thirteendl", "thirteendl")):
            before = raw(self.doc)
            self.rules[key]["search_path"] = "/v2" + self.rules[key]["search_path"]
            validate(case, "domains.json", before, raw(self.doc))
            with self.assertRaises(ValueError):
                validate("klmanga", "domains.json", before, raw(self.doc))
            with patch.dict(self.doc, {"extra": "disallowed"}), self.assertRaises(ValueError):
                validate(case, "domains.json", before, raw(self.doc))


if __name__ == "__main__":
    unittest.main(verbosity=2)
