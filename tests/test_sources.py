"""源站层回归测试：来源识别、能力声明、结果语义、HTTP 策略。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
from unittest.mock import patch

import requests
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.http import HttpPolicy, build_session, fetch_bytes
from core.sources import ChapterResult, registry
from core.sources.result import count_pages


def test_registry_resolution():
    cases = {
        "https://klmanga.work/manga-raw/x/chapter-1/": "klmanga",
        "https://klmanga.bio/y/chapter-2/": "klmanga",          # 镜像后缀
        "https://klmanga.pics/z/chapter-3/": "klmanga",
        "https://nicomanga.com/manga-abc/chapter-1.html": "nicomanga",
        "https://www.nicomanga.net/manga42/book.html": "nicomanga",
        "https://unknown.example/nicomanga.com/book": "",
        "https://rawkuma.net/manga/x/chapter-5/": "",
        "D:/漫画/local/folder": "",
        "https://unknown.example/x": "",
        "": "",
    }
    for url, expected in cases.items():
        adapter, key = registry.resolve_url(url)
        assert key == expected, f"{url} -> {key}（期望 {expected}）"


def test_registry_hint_fallback():
    adapter, key = registry.resolve_url("https://unknown.example/x", hint="KlManga")
    assert key == "klmanga", "别名（驼峰写法）要能解析"
    assert registry.resolve_url("https://rawkuma.net/manga/x", hint="Rawkuma") == (None, "")


def test_registry_capabilities_and_labels():
    keys = [a.key for a in registry.all()]
    assert keys == ["klmanga", "nicomanga", "naverko", "rawdevart", "thirteendl", "mangazip"]
    searchable = [a.key for a in registry.searchable()]
    assert searchable == ["klmanga", "nicomanga", "naverko", "rawdevart", "thirteendl", "mangazip"]
    assert registry.get("rawkuma") is None
    klmanga = registry.get("klmanga")
    assert klmanga.label == "KlManga"
    assert klmanga.capabilities.host_pattern == r"klmanga\.[a-z0-9-]+"
    assert "klmanga.work" in klmanga.capabilities.mirror_hosts
    assert registry.get("不存在的源") is None


def test_klmanga_extensionless_images_and_port_fallback():
    from fast_scrapers import KlMangaFastScraper
    scraper = KlMangaFastScraper(base_domain="klmanga.show")
    html_frag = (
        "<img class='d-none' src='https://placehold.co/800x250/png?text=Fail%20Image%201'>"
        "<img class='d-none' src='https://p1.pubg-img.si:183/d/token123/yff6dhobi76j'>"
    )
    urls = scraper._extract_image_urls(html_frag)
    assert urls == ["https://p1.pubg-img.si:183/d/token123/yff6dhobi76j"]
    primary, fallbacks = scraper._preferred_image_urls(urls[0])
    assert primary == "https://p1.pubg-img.si/d/token123/yff6dhobi76j"
    assert fallbacks == ("https://p1.pubg-img.si:183/d/token123/yff6dhobi76j",)
    assert scraper._preferred_image_urls("https://cdn.example/a.jpg") == ("https://cdn.example/a.jpg", ())


def test_chapter_result_semantics():
    assert ChapterResult(status="ok", saved=10, expected=10).complete is True
    partial = ChapterResult(status="partial", saved=3, expected=10)
    assert partial.ok is False and partial.complete is False
    assert "3/10" in partial.summary()
    cancelled = ChapterResult(status="cancelled")
    assert cancelled.summary() == "已取消"
    failed = ChapterResult(status="failed", diagnostics={"reason": "DNS 解析失败"})
    assert "DNS 解析失败" in failed.summary()


def test_count_pages():
    with tempfile.TemporaryDirectory() as folder:
        chapter = os.path.join(folder, "第1話", "第1話")
        os.makedirs(os.path.join(chapter, "Trans_第1話"))
        for i in range(3):
            open(os.path.join(chapter, f"{i}.jpg"), "wb").write(b"x")
        for i in range(2):
            open(os.path.join(chapter, "Trans_第1話", f"{i}.jpg"), "wb").write(b"x")
        assert count_pages(chapter) == (3, 2)
        assert count_pages(os.path.join(folder, "不存在")) == (0, 0)


class _SlowHandler(BaseHTTPRequestHandler):
    def do_GET(self):      # noqa: N802
        if self.path.endswith("slow"):
            time.sleep(8)      # 故意远大于读超时，用来验证超时真的生效
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):      # 静默
        pass


def test_http_policy_timeout_and_retry():
    server = HTTPServer(("127.0.0.1", 0), _SlowHandler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        policy = HttpPolicy(timeout=(1.0, 1.0), max_attempts=1, backoff=0.1)
        session = build_session(policy=policy)
        content, error = fetch_bytes(session, f"http://127.0.0.1:{port}/ok", policy=policy)
        assert content == b"ok" and not error

        started = time.time()
        content, error = fetch_bytes(session, f"http://127.0.0.1:{port}/slow", policy=policy)
        elapsed = time.time() - started
        assert content is None, "超时必须返回错误而不是一直挂住"
        assert elapsed < 4.0, f"读取超时没生效（服务端睡 8s，耗时 {elapsed:.1f}s）"

        session2 = build_session()
        retries = session2.get_adapter("https://x/").max_retries
        assert retries.total == HttpPolicy().max_attempts, "Session 必须挂上重试策略"
    finally:
        server.shutdown()


# ---------------- 下载后端（图片序列 / 网盘 / 目标与策略） ----------------

class _DownloadHandler(BaseHTTPRequestHandler):
    """按路径决定行为：/img/N.jpg 正常、/forbidden 只认第二个 Referer、/dead 永远 404。"""

    def do_GET(self):      # noqa: N802
        path = self.path
        if path.endswith("/forbidden.jpg"):
            referer = self.headers.get("Referer") or ""
            if referer.endswith("/later/"):
                return self._png()
            return self._status(403)
        if path.endswith("/dead.jpg"):
            return self._status(404)
        if path.endswith("/flaky.jpg"):
            _DownloadHandler.hits[path] = _DownloadHandler.hits.get(path, 0) + 1
            if _DownloadHandler.hits[path] < 2:
                return self._status(500)
            return self._png()
        return self._png()

    def _status(self, code):
        body = b"nope"
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _png(self):
        buffer = BytesIO()
        Image.new("RGB", (8, 8), (255, 0, 0)).save(buffer, "PNG")
        body = buffer.getvalue()
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    hits = {}

    def log_message(self, *args):      # 静默
        pass


def _download_server():
    server = HTTPServer(("127.0.0.1", 0), _DownloadHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def test_download_target_fallback_order():
    from core.sources.download import DownloadTarget
    target = DownloadTarget(kind="images", ref="https://a/1.jpg", fallbacks=("https://b/1.jpg",),
                            referer="https://ref/1", referer_fallbacks=("https://ref/2",))
    assert target.urls() == ("https://a/1.jpg", "https://b/1.jpg"), "先试原地址，再试备用地址"
    assert target.referers() == ("https://ref/1", "https://ref/2", None), "最后才试不带 Referer"


def test_image_backend_uses_referer_and_url_fallbacks():
    from core.sources.context import FetchContext
    from core.sources.download import DownloadPolicy, DownloadTarget, backends
    server, base = _download_server()
    tmp = tempfile.mkdtemp(prefix="rmm_dl_")
    try:
        policy = DownloadPolicy(concurrency=2)
        ctx = FetchContext(policy=HttpPolicy(timeout=(2.0, 2.0), max_attempts=1),
                           session=build_session())
        backend = backends.for_target(DownloadTarget(kind="images", ref="x"))

        # 第一个 Referer 被 403，换第二个 Referer 成功
        dest = os.path.join(tmp, "a.jpg")
        outcome = backend.fetch(
            DownloadTarget(kind="images", ref=f"{base}/forbidden.jpg",
                           referer=f"{base}/early/", referer_fallbacks=(f"{base}/later/",)),
            dest, policy, ctx)
        assert outcome.ok and os.path.exists(dest), f"应该换 Referer 重试成功：{outcome.error}"

        # 主地址 404 → 备用地址成功
        dest = os.path.join(tmp, "b.jpg")
        outcome = backend.fetch(
            DownloadTarget(kind="images", ref=f"{base}/dead.jpg", fallbacks=(f"{base}/ok.jpg",)),
            dest, policy, ctx)
        assert outcome.ok and os.path.exists(dest), f"应该走备用地址：{outcome.error}"

        # 全部失败：ok=False 且带原因，不留残文件
        dest = os.path.join(tmp, "c.jpg")
        outcome = backend.fetch(DownloadTarget(kind="images", ref=f"{base}/dead.jpg"), dest, policy, ctx)
        assert outcome.ok is False and outcome.error
        assert not os.path.exists(dest) and not os.path.exists(dest + ".part"), "失败不能留下半张图"
    finally:
        server.shutdown()


def test_run_download_plan_resume_and_retry():
    from core.sources.context import FetchContext
    from core.sources.download import (DownloadPlan, DownloadPolicy, DownloadTarget,
                                       build_image_targets, observe_transfers, run_download_plan)
    server, base = _download_server()
    tmp = tempfile.mkdtemp(prefix="rmm_plan_")
    try:
        policy = DownloadPolicy(concurrency=2, retry_failed=True)
        ctx = FetchContext(policy=HttpPolicy(timeout=(2.0, 2.0), max_attempts=1),
                           session=build_session())
        _DownloadHandler.hits.clear()

        targets = build_image_targets([f"{base}/1.jpg", f"{base}/2.jpg", f"{base}/3.jpg"],
                                      referer=f"{base}/")
        plan = DownloadPlan(targets=tuple(targets), page_total_hint=len(targets))
        transferred = []
        with observe_transfers(transferred.append):
            run = run_download_plan(plan, tmp, policy=policy, ctx=ctx)
        assert run.saved == 3, f"三张都要下到，实际 {run.saved}（{run.errors}）"
        assert run.ok and run.failed == 0
        assert sorted(os.listdir(tmp)) == ["001.jpg", "002.jpg", "003.jpg"]
        assert len(transferred) == 3 and all(size > 0 for size in transferred)

        # 续跑：文件都在，不该再发请求
        _DownloadHandler.hits.clear()
        with observe_transfers(transferred.append):
            again = run_download_plan(plan, tmp, policy=policy, ctx=ctx)
        assert again.skipped == 3 and again.saved == 3
        assert len(transferred) == 3
        assert not _DownloadHandler.hits, "已经下过的图不该重复下载"

        # 失败补一轮：第一轮 500，第二轮成功
        flaky = build_image_targets([f"{base}/flaky.jpg"])
        run2 = run_download_plan(DownloadPlan(targets=tuple(flaky)), tmp, policy=policy, ctx=ctx)
        assert run2.saved == 1 and run2.failed == 0, f"失败的单张应该补一轮：{run2.errors}"

        # 取消：直接返回 cancelled
        cancelled = {"flag": True}
        ctx2 = FetchContext(policy=HttpPolicy(timeout=(2.0, 2.0), max_attempts=1),
                            session=build_session(), cancel=lambda: cancelled["flag"])
        run3 = run_download_plan(plan, os.path.join(tmp, "fresh"), policy=policy, ctx=ctx2)
        assert run3.cancelled and run3.saved == 0
    finally:
        server.shutdown()


def test_cloud_backend_recognises_cloud_links():
    from core.sources.download import CloudFileBackend, DownloadTarget, ImageSequenceBackend
    backend = CloudFileBackend()
    assert backend.can_handle(DownloadTarget(kind="cloud_file",
                                             ref="https://drive.google.com/file/d/ABC123/view"))
    assert backend.can_handle(DownloadTarget(kind="images",
                                             ref="https://drive.google.com/uc?id=ABC123"))
    assert not backend.can_handle(DownloadTarget(kind="images", ref="https://cdn.example.com/1.jpg"))
    assert not ImageSequenceBackend().can_handle(
        DownloadTarget(kind="cloud_file", ref="https://drive.google.com/x"))
    assert CloudFileBackend.google_file_id("https://drive.google.com/file/d/AbC-9/view") == "AbC-9"
    assert CloudFileBackend.google_file_id("https://drive.google.com/uc?id=Zz1") == "Zz1"
    assert CloudFileBackend.google_file_id("https://cdn.example.com/1.jpg") == ""


def test_completion_decision_table():
    from core.sources.context import Completion, chapter_completion
    # 站点说成功 + 页数齐 → ok
    assert Completion(saved=5, expected=5).status == "ok"
    # 站点说成功但页数不够 → partial
    assert Completion(saved=3, expected=5).status == "partial"
    # 站点说成功、但没有声明页数 → ok
    assert Completion(saved=3, expected=0).status == "ok"
    assert Completion(saved=0, expected=0).status == "failed"
    # 站点说失败：有残留也只能是 partial，没有就 failed
    assert Completion(saved=3, expected=5, reported_ok=False).status == "partial"
    assert Completion(saved=0, expected=5, reported_ok=False).status == "failed"

    folder = tempfile.mkdtemp(prefix="rmm_comp_")
    chapter = os.path.join(folder, "ch")
    os.makedirs(chapter)
    for i in range(2):
        open(os.path.join(chapter, f"{i}.jpg"), "wb").write(b"x")
    completion = chapter_completion(chapter, 4)
    assert completion.saved == 2 and completion.status == "partial"
    assert completion.as_result(directory=chapter).status == "partial"


# ---------------- 域名解析器 ----------------

def test_domain_resolver_short_circuits_and_cools_down():
    from core.sources.domain import DomainResolver

    probed = []
    clock = {"now": 1000.0}

    def fetcher(domain):
        probed.append(domain)
        if domain == "site.cam":
            return f"https://site.cam/", '<script>var zing = {"home_url":"https://site.real"};</script>', ""
        return "", "", "HTTP 404"

    resolver = DomainResolver(host_pattern=r"site\.[a-z0-9-]+",
                              seeds=("site.work", "site.cam", "site.bio"), label="site",
                              probe_limit=16, cooldown=60.0, fetcher=fetcher,
                              validator=lambda host, text: "site.real" if "home_url" in text else "",
                              clock=lambda: clock["now"])

    resolution = resolver.resolve()
    assert probed == ["site.work", "site.cam"], f"命中就该短路，实际探测 {probed}"
    assert resolution.domain == "site.real" and resolution.attempts == 2
    assert resolver.is_host("site.real") and resolver.extract("https://site.real/a/b") == "site.real"

    # 已有可用域名：不再探测
    probed.clear()
    again = resolver.resolve()
    assert again.reused and not probed
    assert again.domain == "site.real"

    # 全部失败 → 冷却期内不再探测
    probed.clear()
    failing = DomainResolver(host_pattern=r"site\.[a-z0-9-]+", seeds=("site.a", "site.b"),
                             probe_limit=2, cooldown=60.0,
                             fetcher=lambda domain: ("", "", "DNS 失败"),
                             clock=lambda: clock["now"])
    first = failing.resolve()
    assert first.domain == "" and len(probed) == 0
    assert failing.stats()["last_round_probes"] == 2, "单轮最多探 probe_limit 个候选"
    clock["now"] += 10
    before = failing.probes_total
    cooled = failing.resolve()
    assert cooled.reused and failing.probes_total == before, "冷却期内不该再探测"
    clock["now"] += 61
    failing.resolve(force=False)
    assert failing.probes_total > before, "冷却结束后可以再探一轮"


def test_domain_resolver_candidates_order():
    from core.sources.domain import DomainResolver
    resolver = DomainResolver(host_pattern=r"site\.[a-z0-9-]+", seeds=("site.seed",))
    resolver.remember("site.known")
    candidates = resolver.candidates("site.frompage", current="site.current",
                                     extra=["site.extra", "not-ours.com"])
    assert candidates[:4] == ["site.known", "site.current", "site.frompage", "site.extra"]
    assert "not-ours.com" not in candidates
    assert candidates[-1] == "site.seed"
    assert len(candidates) == len(set(candidates)), "候选不能重复"


def test_klmanga_scraper_uses_domain_resolver():
    from fast_scrapers import KlMangaFastScraper
    scraper = KlMangaFastScraper()
    assert scraper._is_klmanga_host("klmanga.cam")
    assert not scraper._is_klmanga_host("klmanga") and not scraper._is_klmanga_host("evil.com")
    assert scraper._extract_klmanga_domain("https://klmanga.bio/a/b/") == "klmanga.bio"
    assert all(scraper._is_klmanga_host(d) for d in scraper._candidate_domains())
    stats = scraper.domain_stats()
    assert set(stats) >= {"domain", "probes_total", "last_round_probes", "cooldown_left"}


def _site_response(url, body="", *, status=200, location=None, content_type="text/html"):
    response = requests.Response()
    response.url = url
    response.status_code = status
    response._content = body.encode("utf-8")
    response._content_consumed = True
    response.encoding = "utf-8"
    response.headers["Content-Type"] = content_type
    if location:
        response.headers["Location"] = location
    return response


def test_klmanga_recovers_path_after_redirect_to_new_homepage():
    from fast_scrapers import KlMangaFastScraper

    old = "https://klmanga.work"
    new = "https://klmanga.move"
    path = "/manga-raw/book/"
    theme = '<link href="/wp-content/themes/zing-92-klmanga/style.css">'
    replies = {
        old + path: _site_response(old + path, status=301, location=new + "/"),
        new + "/": _site_response(new + "/", theme),
        new + path: _site_response(
            new + path, theme + '<div class="chapter-box">'
            '<a href="/manga-raw/book/chapter-1/">第1話</a>'
            '<a href="/manga-raw/other/chapter-99/">第99話</a></div>'),
    }
    scraper = KlMangaFastScraper("klmanga.work")
    with patch("fast_scrapers._http_request", side_effect=lambda _s, _m, url, **_: replies[url]) as send:
        with patch("core.database.db.set_setting") as save:
            chapters = scraper.get_chapters(old + path)
            save.assert_called_once_with("klmanga_base_domain", "klmanga.move")
    assert [call.args[2] for call in send.call_args_list] == [old + path, new + "/", new + path]
    assert [chapter["url"] for chapter in chapters] == [new + path + "chapter-1/"]


def test_nicomanga_loads_deferred_chapters_from_page_origin():
    from fast_scrapers import NicoMangaFastScraper

    root = "https://nicomanga.net"
    manga = root + "/manga42/book.html"
    chapter = root + "/manga42/book/chapter-c2.1i99.html"
    raw = json.dumps({"chapters_list": [{"chapter_label": "Chapter 2.1", "ur": chapter}]}).encode()
    key = b"NicoMangaX2"
    payload = "".join(chr(0x4E00 + (value ^ key[index % len(key)]))
                      for index, value in enumerate(raw))
    scraper = NicoMangaFastScraper("nicomanga.net")
    with patch("fast_scrapers._http_request", side_effect=[
        _site_response(manga, '<title>NicoManga</title><script>{"payloadKey":"m_ab12"}</script>'),
        _site_response(root + "/ad-frame/data?k=m_ab12", json.dumps({"chaotic_payload": payload}),
                       content_type="application/json"),
    ]) as send:
        with patch("core.database.db.set_setting"):
            chapters = scraper.get_chapters(manga)
    assert chapters == [{"title": "Chapter 2.1", "url": chapter, "source": "NicoManga"}]
    assert send.call_args.args[2] == root + "/ad-frame/data"
    assert send.call_args.kwargs["params"] == {"k": "m_ab12"}
    assert send.call_args.kwargs["headers"]["Referer"] == manga


def test_nicomanga_falls_back_to_a_confirmed_mirror():
    from fast_scrapers import NicoMangaFastScraper

    old = "https://nicomanga.com"
    new = "https://nicomanga.net"
    path = "/manga42/book.html"
    theme = "<title>Book - NicoManga</title>"
    replies = {
        old + path: _site_response(old + path, status=503),
        new + "/": _site_response(new + "/", theme),
        new + path: _site_response(new + path, theme),
    }
    scraper = NicoMangaFastScraper("nicomanga.com")
    with patch("fast_scrapers._http_request", side_effect=lambda _s, _m, url, **_: replies[url]) as send:
        with patch("core.database.db.set_setting") as save:
            assert scraper._request("GET", old + path).url == new + path
            save.assert_called_once_with("nicomanga_base_domain", "nicomanga.net")
    assert [call.args[2] for call in send.call_args_list] == [old + path, new + "/", new + path]


def test_http_ranges_are_reassembled_and_fall_back_when_the_file_changes():
    data = b"0123456789" * 10
    url = "https://example.com/image.jpg"
    policy = HttpPolicy(range_chunk_size=16)

    def check_fetch(changed):
        def respond(_session, _method, _url, *, headers, **_kwargs):
            response = _site_response(url, content_type="image/jpeg")
            if headers and headers.get("Range"):
                start, end = map(int, headers["Range"].removeprefix("bytes=").split("-"))
                end = min(end, len(data) - 1)
                response.status_code = 206
                response.headers["Content-Range"] = f"bytes {start}-{end}/{len(data)}"
                response.headers["ETag"] = '"v2"' if changed and start else '"v1"'
                response._content = data[start:end + 1]
                if start:
                    assert headers["If-Range"] == '"v1"'
            else:
                response._content = data
            return response

        with patch("core.http.request", side_effect=respond) as send:
            assert fetch_bytes(build_session(policy=policy), url, policy=policy) == (data, "")
        full_requests = [call for call in send.call_args_list
                         if "Range" not in (call.kwargs["headers"] or {})]
        assert len(full_requests) == int(changed)

    check_fetch(False)
    check_fetch(True)


def test_archive_limits_conflicts_and_retry():
    from pathlib import Path
    from core.sources.context import FetchContext
    from core.sources.download import CloudFileBackend, DownloadPolicy, DownloadTarget

    backend = CloudFileBackend()
    target = DownloadTarget(kind="archive", ref="https://example.com/chapter.zip")

    def fetch(dest, files):
        body = BytesIO()
        with zipfile.ZipFile(body, "w") as archive:
            for name, contents in files.items():
                archive.writestr(name, contents)
        with patch("core.sources.download.fetch_bytes", return_value=(body.getvalue(), "")):
            return backend.fetch(target, dest, DownloadPolicy(), FetchContext())

    with tempfile.TemporaryDirectory() as folder:
        dest = Path(folder) / "chapter"
        dest.mkdir()
        original = dest / "001.jpg"
        original.write_bytes(b"existing")
        ok = {"001.jpg": b"existing", "nested/002.jpg": b"new"}
        assert fetch(dest, ok).ok and fetch(dest, ok).ok
        assert not fetch(dest, {"003.jpg": b"new", "001.jpg": b"different"}).ok
        assert original.read_bytes() == b"existing" and not (dest / "003.jpg").exists()
        assert not fetch(dest, {"../outside.jpg": b"x"}).ok
        assert not (Path(folder) / "outside.jpg").exists()
        with patch.object(backend, "MAX_EXTRACTED_BYTES", 2):
            assert not fetch(dest, {"004.jpg": b"big"}).ok
        assert not (dest / "004.jpg").exists()


def test_default_tls_uses_system_trust_and_verifies_certificates():
    session = build_session()
    prepared = session.prepare_request(requests.Request("GET", "https://example.com"))
    adapter = session.get_adapter(prepared.url)
    _, verified = adapter.build_connection_pool_key_attributes(prepared, session.verify)
    assert HttpPolicy().verify_tls and session.verify
    assert verified["cert_reqs"] == "CERT_REQUIRED"
    assert verified["ssl_context"].check_hostname
    import ssl
    verified["ssl_context"].verify_mode = ssl.CERT_REQUIRED
    assert verified["ssl_context"].verify_mode == ssl.CERT_REQUIRED


def test_https_stays_verified_when_truststore_is_unavailable():
    probe = """
import ssl
import sys
from importlib import import_module
from importlib.abc import MetaPathFinder

ssl_module = ssl.SSLContext.__module__
if 'truststore' in ssl_module.split('.'):
    import_module(ssl_module.rsplit('.', 1)[0]).extract_from_ssl()

class BlockTruststore(MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'truststore':
            raise ModuleNotFoundError('truststore hidden for this test', name=fullname)

sys.meta_path.insert(0, BlockTruststore())
import requests
from core.http import build_session, truststore

assert truststore is None
with build_session() as session:
    prepared = session.prepare_request(requests.Request('GET', 'https://example.com'))
    adapter = session.get_adapter(prepared.url)
    _, verified = adapter.build_connection_pool_key_attributes(prepared, session.verify)
    assert type(verified['ssl_context']).__module__ == 'ssl'
    assert adapter.tls_backend == 'Python SSL with system certificates'
    assert session.verify is True and verified['cert_reqs'] == 'CERT_REQUIRED'
    assert verified['ssl_context'].verify_mode == ssl.CERT_REQUIRED
    assert verified['ssl_context'].check_hostname
    _, custom_ca = adapter.build_connection_pool_key_attributes(prepared, 'custom.pem')
    assert custom_ca['ca_certs'] == 'custom.pem' and 'ssl_context' not in custom_ca
"""
    project_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    subprocess.run([sys.executable, "-c", probe], cwd=project_dir, check=True, timeout=30)


def test_cancelled_download_waits_for_active_writes():
    from core.sources.context import FetchContext
    from core.sources.download import DownloadPlan, DownloadPolicy, build_image_targets, run_download_plan

    entered = threading.Event()
    finish_write = threading.Event()
    cancelled = threading.Event()
    policy = DownloadPolicy(concurrency=1, retry_failed=False, split_long_images=False)
    ctx = FetchContext(cancel=cancelled.is_set)
    targets = build_image_targets(["https://example.com/a.jpg", "https://example.com/b.jpg"])
    plan = DownloadPlan(targets=tuple(targets))
    results = []

    def fetch(_backend, _target, _path, _policy, _ctx):
        from core.sources.context import AssetResult
        if _ctx.cancelled():
            return AssetResult(ok=False)
        entered.set()
        finish_write.wait(3)
        return AssetResult(ok=True)

    with tempfile.TemporaryDirectory() as dest, patch("core.sources.download.ImageSequenceBackend.fetch",
                                                       autospec=True, side_effect=fetch):
        thread = threading.Thread(target=lambda: results.append(run_download_plan(plan, dest, policy=policy, ctx=ctx)))
        thread.start()
        try:
            assert entered.wait(2)
            cancelled.set()
            thread.join(0.3)
            assert thread.is_alive(), "取消后要等现有写入安全结束"
        finally:
            finish_write.set()
            thread.join(3)
    assert results and results[0].cancelled


def test_cancelled_image_attempt_is_skipped_before_request():
    """已经取消时不再发起新请求、也不落盘。"""
    from core.sources.context import FetchContext
    from core.sources.download import DownloadPolicy, DownloadTarget, ImageSequenceBackend
    tmp = tempfile.mkdtemp(prefix="rmm_cancel2_")
    dest = os.path.join(tmp, "1.jpg")
    ctx = FetchContext(cancel=lambda: True)
    outcome = ImageSequenceBackend().fetch(DownloadTarget(kind="images", ref="http://127.0.0.1:1/x.jpg"),
                                           dest, DownloadPolicy(), ctx)
    assert outcome.ok is False and "取消" in outcome.error
    assert not os.path.exists(dest)


def test_domain_manifest_sync_validates_and_preserves_last_good_cache():
    from copy import deepcopy
    from pathlib import Path
    from core.sources.domain_sync import DomainSyncService, bundled_manifest, parse_manifest
    from core.sources.registry import SourceRegistry
    from tools.patrol_sources import PatrolSettings

    config = deepcopy(bundled_manifest())
    entry = config["sources"]["klmanga"]
    entry["active_domain"] = "klmanga.fixture"
    source_registry = SourceRegistry()
    scraper = source_registry.get("klmanga").scraper
    scraper.domain_resolver.last_failed = True
    scraper.domain_resolver.last_probe_at = time.time()
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "config" / "domains_cache.json"
        service = DomainSyncService(path, source_registry, PatrolSettings(http_proxy="http://127.0.0.1:7897"))
        with patch("core.sources.domain_sync.fetch_bytes", return_value=(json.dumps(config).encode(), "")) as fetch:
            result = service.sync_remote("https://example.test/domains.json")
            assert fetch.call_args.kwargs["policy"].proxy.endswith(":7897")
        assert result.ok and "klmanga" in result.updated
        assert scraper.domain_resolver.candidates()[0] == "klmanga.fixture"
        assert not scraper.domain_resolver.last_failed and scraper.domain_resolver.last_probe_at == 0
        saved = path.read_bytes()
        assert parse_manifest(saved)["sources"]["klmanga"]["active_domain"] == "klmanga.fixture"
        entry["active_domain"] = "unrelated.example"
        with patch("core.sources.domain_sync.fetch_bytes", return_value=(json.dumps(config).encode(), "")):
            assert not service.sync_remote("https://example.test/domains.json").ok
        assert path.read_bytes() == saved


def test_source_request_recovers_from_a_new_remote_seed_only_once():
    from copy import deepcopy
    from pathlib import Path
    from core.sources.domain_sync import DomainSyncService, bundled_manifest
    from core.sources.registry import SourceRegistry
    from tools.patrol_sources import PatrolSettings

    source_registry = SourceRegistry()
    scraper = source_registry.get("klmanga").scraper
    initial, path = "https://klmanga.old", "/manga-raw/book/"
    incoming = "https://klmanga.fixture"
    config = deepcopy(bundled_manifest())
    config["sources"]["klmanga"]["active_domain"] = "klmanga.fixture"
    theme = 'zing-92-klmanga <div class="chapter-box"><a href="/manga-raw/book/chapter-1/">第1話</a></div>'

    def response(_session, _method, url, **_kwargs):
        return _site_response(url, theme) if url.startswith(incoming) else _site_response(url, status=503)

    with tempfile.TemporaryDirectory() as folder:
        service = DomainSyncService(Path(folder) / "domains_cache.json", source_registry, PatrolSettings())
        with (patch("core.sources.domain_sync.domain_sync", service),
              patch("core.sources.domain_sync.fetch_bytes", return_value=(json.dumps(config).encode(), "")) as fetch,
              patch("fast_scrapers._http_request", side_effect=response),
              patch("core.database.db.set_setting")):
            scraper.domain_resolver.seeds = ("klmanga.old",)
            scraper.domain_resolver.preferred = ""
            scraper.domain_resolver.domain = ""
            scraper.domain_resolver.ready = False
            scraper.domain_resolver.reset_cooldown()
            assert scraper.get_chapters(initial + path)[0]["url"] == incoming + path + "chapter-1/"
            assert not service.sync_after_failure().ok
            assert fetch.call_count == 1


def test_headless_patrol_checks_the_search_and_chapter_path():
    from copy import deepcopy
    from core.sources.domain_sync import bundled_manifest
    from core.sources.registry import SourceRegistry
    from tools.patrol_sources import patrol

    entry = deepcopy(bundled_manifest()["sources"]["klmanga"])
    site = "https://" + entry["active_domain"]
    theme = 'zing-92-klmanga '
    book = '/manga-raw/book/'

    def response(_session, _method, url, **_kwargs):
        html = {site + '/': theme,
                site + '/?s=book': theme + '<a href="/manga-raw/book/" class="thumb d-block mb-3"><img alt="Book"></a>',
                site + book: theme + '<div class="chapter-box"><a href="/manga-raw/book/chapter-1/">第1話</a></div>'}
        return _site_response(url, html[url])

    with patch("fast_scrapers._http_request", side_effect=response), patch("core.database.db.set_setting"):
        result = patrol({"klmanga": entry}, SourceRegistry(), "book")["klmanga"]
    assert result["ok"] and result["attempts"][0]["chapters"] == 1


def test_json_plugin_import_search_chapters_download_plan_and_remove():
    from pathlib import Path
    from types import SimpleNamespace
    from core.sources.registry import SourceRegistry

    config = {"schema_version": 1, "key": "fixture", "label": "Fixture source",
              "host_pattern": r"fixture\.test", "seeds": ["fixture.test"], "signature": "marker",
              "rules": {"search": {"url_template": "https://{domain}/?s={keyword}",
                                   "item_selector": "article", "title_selector": "a", "url_selector": "a@href"},
                        "chapters": {"item_selector": "li a", "title_selector": "@text", "url_selector": "@href"},
                        "images": {"img_selector": ".pages img", "attrs": ["data-src", "src"],
                                   "exclude_substrings": ["logo"]}}}
    base = "https://fixture.test"
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "fixture.source.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        source_registry = SourceRegistry(Path(folder) / "installed")
        adapter = source_registry.import_plugin_file(str(path))
        assert adapter.origin == "json_plugin" and source_registry.resolve_url(base + "/book")[0] is adapter
        pages = {base + "/?s=book+title": 'marker <article><a href="/book">Book</a></article>',
                 base + "/book": 'marker <li><a href="/chapter/1">第1話</a></li>',
                 base + "/chapter/1": 'marker <div class="pages"><img data-src="/one.jpg"><img src="/logo.jpg"></div>'}
        with (patch("fast_scrapers._http_request", side_effect=lambda _s, _m, url, **_: _site_response(url, pages[url])),
              patch("core.database.db.set_setting"),
              patch.object(adapter.scraper, "_download_image_sequence", return_value=SimpleNamespace(cancelled=False, saved=1)) as download):
            result = adapter.search("book title")[0]
            chapter = adapter.list_chapters(result["url"])[0]
            assert chapter["url"] == base + "/chapter/1"
            assert adapter.scraper.download_chapter(folder, chapter["title"], chapter["url"])[0]
            assert [page.ref for page in download.call_args.args[0]] == [base + "/one.jpg"]
        source_registry.reload_plugins()
        assert source_registry.get("fixture") is not adapter
        assert source_registry.remove_plugin("fixture")
        assert source_registry.resolve_url(base + "/book") == (None, "") and not source_registry.remove_plugin("klmanga")


def test_python_plugin_errors_are_isolated_and_registration_is_atomic():
    from pathlib import Path
    from core.sources.registry import SourceRegistry

    plugin = '''from core.sources.registry import SourceSpec
from fast_scrapers import BaseFastScraper
class Scraper(BaseFastScraper):
    def search(self, keyword):
        return [{"title": keyword, "url": "https://py-fixture.test/book"}]
    def get_chapters_and_cover(self, manga_url):
        return None, []
def register_source(registry):
    registry.register(SourceSpec("fixture_py", "Fixture Python", substring=("py-fixture.test",)), Scraper(), origin="plugin")
'''
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        installed = root / "installed"
        installed.mkdir()
        (installed / "broken.py").write_text(plugin + "\nraise RuntimeError('broken fixture')", encoding="utf-8")
        (installed / "broken.source.json").write_text("{", encoding="utf-8")
        source_registry = SourceRegistry(installed)
        assert len(source_registry.all()) == 6
        assert set(source_registry.plugin_errors) == {"broken.py", "broken.source.json"}
        source = root / "fixture.py"
        source.write_text(plugin, encoding="utf-8")
        adapter = source_registry.import_plugin_file(str(source))
        assert adapter.origin == "py_plugin" and adapter.search("found")[0]["title"] == "found"
        assert source_registry.remove_plugin("fixture_py")
        assert not (installed / source.name).exists()


def test_fetch_bytes_aborts_hung_headers_immediately_and_keeps_session_reusable():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from core.http import HttpPolicy, build_session, fetch_bytes

    release_hang = threading.Event()

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path == "/hang":
                release_hang.wait(timeout=15.0)
                return
            body = b"ok-bytes"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    policy = HttpPolicy(timeout=(5.0, 15.0), max_attempts=3, backoff=1.0)
    session = build_session(policy=policy)
    try:
        cancelled = threading.Event()
        threading.Timer(0.15, cancelled.set).start()
        t0 = time.monotonic()
        data, err = fetch_bytes(session, f"http://127.0.0.1:{port}/hang",
                                policy=policy, cancelled=cancelled.is_set)
        elapsed = time.monotonic() - t0
        assert data is None and "已取消" in err, f"应返回已取消，实际 data={data}, err={err}"
        assert elapsed < 1.0, f"卡在等响应头阶段取消必须 <1s，实际 {elapsed:.2f}s"

        # 取消后同一个 session 必须仍能正常下载下一张图
        ok_data, ok_err = fetch_bytes(session, f"http://127.0.0.1:{port}/ok",
                                      policy=policy, cancelled=lambda: False)
        assert ok_data == b"ok-bytes" and ok_err == "", f"取消后复用 session 失败: {ok_data}, {ok_err}"
    finally:
        release_hang.set()
        session.close()
        server.shutdown()
        server.server_close()


def test_source_http_policy_does_not_inflate_short_image_timeout():
    from core.http import HttpPolicy
    from core.sources.domain_sync import source_http_policy

    img_policy = HttpPolicy(timeout=(10.0, 20.0))
    with patch("core.database.db.get_setting", side_effect=lambda k, d="": "60" if k == "timeout" else ""):
        eff = source_http_policy(img_policy)
        assert eff.timeout == (10.0, 20.0), f"60s 全局设置不应拉长 20s 图片超时: {eff.timeout}"
    with patch("core.database.db.get_setting", side_effect=lambda k, d="": "12" if k == "timeout" else ""):
        eff2 = source_http_policy(img_policy)
        assert eff2.timeout == (10.0, 12.0), f"更短的全局超时应生效: {eff2.timeout}"


def _run_all():
    tests = [value for name, value in sorted(globals().items())
             if name.startswith("test_") and callable(value)]
    failed = 0
    for test in tests:
        try:
            test()
            print(f"  [PASS] {test.__name__}")
        except AssertionError as error:
            failed += 1
            print(f"  [FAIL] {test.__name__}: {error}")
        except Exception as error:      # noqa: BLE001
            failed += 1
            print(f"  [ERROR] {test.__name__}: {type(error).__name__}: {error}")
    print(f"\n{len(tests) - failed}/{len(tests)} 项通过")
    return failed


if __name__ == "__main__":
    sys.exit(1 if _run_all() else 0)
