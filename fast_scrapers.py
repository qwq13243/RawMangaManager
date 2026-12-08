import html
import json
import os
import re
import time
import urllib.parse
from dataclasses import replace
from io import BytesIO
from pathlib import Path

import bs4
import requests
from PIL import Image

from core.sources.context import FetchContext, chapter_completion
from core.sources.domain import DomainResolver, host_of, normalize_domain
from core.sources.download import (DownloadPlan, DownloadPolicy, ImageSequenceBackend,
                                   build_image_targets, run_download_plan)
from core.sources.fetch import HttpPolicy, build_session, describe_error
from core.sources.fetch import request as _http_request
from core.sources.result import ChapterResult

def clean_filename(name):
    if not name:
        return "Unnamed"
    name = urllib.parse.unquote(str(name))
    name = re.sub(r'[\\/:*?"<>|]', '_', name)
    name = name.strip('. ')
    return name if name else "Unnamed_Folder"


class BaseFastScraper:
    source_name = "Base"
    base_url = ""
    # 该源站的下载策略覆盖（例如 klmanga 的图是"多页拼条"，下完要按比例切开）
    download_policy_overrides = {}

    def __init__(self):
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8,ja;q=0.7",
        }
        # 统一 HTTP 策略：超时 + 自动重试（429/5xx）+ TLS 策略 + 单文件上限
        self.http_policy = HttpPolicy()
        self.session = build_session(self.headers, self.http_policy)
        # 下载时站点声明的页数 / 结束原因，供 download_chapter_result 产出结构化结果
        self._last_expected_pages = 0
        self._last_diagnostics = {}
        # 下载策略（并发/续跑/切图）来自设置，源站可覆盖
        self.download_policy = self._build_download_policy()

    def _build_download_policy(self) -> DownloadPolicy:
        policy = DownloadPolicy.from_settings()
        overrides = dict(self.download_policy_overrides or {})
        if overrides:
            policy = replace(policy, **overrides)
        return policy

    def _abs_url(self, url):
        if not url:
            return ""
        return urllib.parse.urljoin(self.base_url.rstrip('/') + '/', str(url).strip())

    def _request(self, method, url, **kwargs):
        """所有请求走统一传输层：超时、重试、TLS 策略集中在这里。"""
        headers = kwargs.pop("headers", None) or self.headers
        timeout = kwargs.pop("timeout", None)
        if timeout is not None:
            kwargs["timeout"] = timeout
        return _http_request(self.session, method, url, headers=headers, policy=self.http_policy, **kwargs)

    def _download_and_convert_image(self, img_url, save_path, referer):
        """抓一张图并落盘（实现统一在下载后端里，这里保留旧签名与"失败抛异常"的契约）。"""
        backend = ImageSequenceBackend()
        ctx = FetchContext(policy=self.http_policy, session=self.session)
        target_kwargs = {"referer": referer}
        if referer:
            parsed = urllib.parse.urlparse(referer)
            origin = f"{parsed.scheme}://{parsed.netloc}"
            target_kwargs["headers"] = {"Origin": origin}
        from core.sources.download import DownloadTarget
        outcome = backend.fetch(DownloadTarget(kind="images", ref=img_url, **target_kwargs),
                                Path(save_path), self.download_policy, ctx)
        if not outcome.ok:
            raise IOError(outcome.error or "图片下载失败")
        return True

    def _download_image_sequence(self, targets, chapter_dir, *, referer="",
                                 referer_fallbacks=(), progress_callback=None,
                                 cancel_check=None, label="下载图片", policy=None,
                                 http_policy=None):
        """三个源站共用的图片序列下载：并发 + 续跑 + 失败补一轮。

        旧实现每个源站各抄一份（还各有些差异），这里统一走 `run_download_plan`。
        """
        policy = policy or self._build_download_policy()
        ctx = FetchContext(policy=http_policy or self.http_policy, session=self.session,
                           cancel=cancel_check, progress=progress_callback)
        plan = DownloadPlan(targets=tuple(targets), page_total_hint=len(targets), label=label)
        run = run_download_plan(plan, Path(chapter_dir), policy=policy, ctx=ctx)
        if run.failed and run.errors:
            self._last_diagnostics = {"reason": run.errors[-1]}
        if progress_callback and run.failed and not run.cancelled:
            progress_callback(run.saved, run.expected,
                              f"有 {run.failed} 张图片下载失败（已保存的 {run.saved} 张不会重复下载）")
        return run

    def _image_targets(self, image_urls, **kwargs):
        """把图片地址列表转成下载目标（页码顺序即文件名顺序）。"""
        return build_image_targets(image_urls, **kwargs)

    def _download_cover_common(self, cover_url, manga_url, save_dir, stretch_kl=False):
        if not cover_url:
            return None
        os.makedirs(save_dir, exist_ok=True)
        ext = os.path.splitext(urllib.parse.urlparse(cover_url).path)[1] or '.jpg'
        if ext.lower() not in ['.jpg', '.jpeg', '.png', '.webp']:
            ext = '.jpg'
        save_path = os.path.join(save_dir, f"cover{ext}")

        headers = self.headers.copy()
        headers["Referer"] = manga_url
        resp = self._request("GET", cover_url, headers=headers)
        resp.raise_for_status()

        image = Image.open(BytesIO(resp.content))
        if image.mode in ('RGBA', 'LA') or (image.mode == 'P' and 'transparency' in image.info):
            background = Image.new('RGB', image.size, (255, 255, 255))
            if image.mode == 'P':
                image = image.convert('RGBA')
            background.paste(image, mask=image.split()[-1])
            image = background
        else:
            image = image.convert('RGB')

        if stretch_kl:
            target_width = image.width
            target_height = int(target_width * 1.414)
            image = image.resize((target_width, target_height), Image.Resampling.LANCZOS)

        image.save(save_path, 'JPEG', quality=95)
        return save_path

    def _chapter_dir(self, manga_save_path, chapter_title, create=True):
        chapter_dir_name = clean_filename(chapter_title)
        chapter_dir = Path(manga_save_path) / chapter_dir_name / chapter_dir_name
        if create:
            chapter_dir.mkdir(parents=True, exist_ok=True)
        return chapter_dir

    def search(self, keyword):
        raise NotImplementedError

    def get_chapters(self, manga_url):
        raise NotImplementedError

    def download_chapter(self, manga_save_path, chapter_title, chapter_url, progress_callback=None, cancel_check=None, dl_url=None):
        raise NotImplementedError

    def download_manga_cover(self, manga_url, save_dir, chapter_url=None):
        raise NotImplementedError

    # ---------------- 统一结果（新接口，worker 用这个） ----------------

    def download_chapter_result(self, manga_save_path, chapter_title, chapter_url,
                                progress_callback=None, cancel_check=None, dl_url=None):
        """把旧的 (success, path) 语义升级成 ChapterResult。

        关键差别：只有"实际页数 >= 站点声明页数"才算 ok；
        下到一部分是 partial（保留文件但不标记完成，下次可继续补全）。
        """
        self._last_expected_pages = 0
        self._last_diagnostics = {}
        try:
            success, path = self.download_chapter(
                manga_save_path=manga_save_path, chapter_title=chapter_title,
                chapter_url=chapter_url, progress_callback=progress_callback,
                cancel_check=None if cancel_check is None else cancel_check, dl_url=dl_url)
        except Exception as error:      # noqa: BLE001  失败原因要能被上层看见
            reason = describe_error(error)
            return ChapterResult(status="failed", errors=[reason],
                                 diagnostics={"reason": reason, "exception": type(error).__name__})

        if cancel_check is not None and cancel_check():
            return ChapterResult(status="cancelled",
                                 dir=Path(path) if path else None,
                                 diagnostics={"reason": "用户取消"})

        chapter_dir = Path(path) if path else None
        expected = int(self._last_expected_pages or 0)
        # "下完了没有"只有一处实现（core/sources/context.chapter_completion）
        completion = chapter_completion(chapter_dir if chapter_dir and chapter_dir.is_dir() else None,
                                        expected,
                                        reported_ok=bool(success and chapter_dir is not None))
        diagnostics = dict(self._last_diagnostics or {})
        return completion.as_result(directory=chapter_dir, diagnostics=diagnostics)


class MovingDomainScraper(BaseFastScraper):
    """验证源站跳转并缓存确实能返回所请求页面的域名。"""

    _SEED_DOMAINS = ()
    _HOST_PATTERN = ""
    _SETTING_KEY = ""

    def __init__(self, base_domain=None):
        super().__init__()
        self._probe_policy = HttpPolicy(timeout=(3, 6), max_attempts=0, verify_tls=True)
        self._probe_session = build_session(self.headers, self._probe_policy)
        self.domain_resolver = DomainResolver(
            host_pattern=self._HOST_PATTERN, seeds=self._SEED_DOMAINS, label=self.source_name,
            probe_limit=8, fetcher=self._probe_fetch, validator=self._validate_probe)
        from core.database import db
        cached = self.domain_resolver.extract(db.get_setting(self._SETTING_KEY, ""))
        self._default_domain = base_domain or self._SEED_DOMAINS[0]
        self._cached_domain = "" if base_domain else cached

    @property
    def base_domain(self):
        return self.domain_resolver.domain or self._cached_domain or self._default_domain

    @property
    def base_url(self):
        return f"https://{self.base_domain}"

    def _remember_domain_from_url(self, url):
        domain = self.domain_resolver.extract(url)
        if not domain:
            return
        self.domain_resolver.remember(domain)
        if domain != self._cached_domain:
            from core.database import db
            db.set_setting(self._SETTING_KEY, domain)
            self._cached_domain = domain

    def _candidate_domains(self, seed_host=""):
        return self.domain_resolver.candidates(seed_host, current=self.base_domain)

    def _replace_host(self, url, domain):
        if not url:
            return url
        raw = str(url).strip()
        parsed = urllib.parse.urlsplit(raw)
        if not parsed.netloc:
            return urllib.parse.urljoin(f"https://{domain}/", raw)
        if not self.domain_resolver.extract(raw):
            return raw
        return parsed._replace(scheme="https", netloc=domain).geturl()

    def _fix_url(self, url):
        return self._replace_host(url, self.base_domain)

    def _site_response(self, method, url, *, probe=False, **kwargs):
        # 限制跳转范围。POST 的参数属于生成它们的页面，留在同一个源。
        # 只有域名探测（probe=True）用短超时无重试策略，正常页面 GET 走主 session/http_policy。
        use_probe = probe and method == "GET"
        session = self._probe_session if use_probe else self.session
        policy = self._probe_policy if use_probe else self.http_policy
        options = dict(kwargs)
        headers = dict(options.pop("headers", None) or self.headers)
        for name in ("Referer", "Origin"):
            if name in headers and self.domain_resolver.extract(headers[name]):
                headers[name] = self._replace_host(headers[name], host_of(url))
        current = url
        for _ in range(6):
            response = _http_request(session, method, current, policy=policy,
                                     headers=headers, allow_redirects=False, **options)
            if not response.is_redirect:
                return response
            current = urllib.parse.urljoin(response.url, response.headers["Location"])
            response.close()
            options.pop("params", None)
            target = self.domain_resolver.extract(current)
            same_origin_post = target == host_of(url) and response.status_code in (307, 308)
            if (not target or urllib.parse.urlsplit(current).scheme != "https"
                    or (method != "GET" and not same_origin_post)):
                raise requests.RequestException(f"{self.source_name} 跳转地址无效: {current}")
        raise requests.TooManyRedirects(f"{self.source_name} 跳转次数过多: {url}")

    def _probe_fetch(self, domain):
        try:
            with self._site_response("GET", f"https://{domain}/", probe=True) as response:
                # 旧域的跳转链可能返回 5xx。直接访问跳转末端再验证。
                if not response.ok and host_of(response.url) != domain:
                    with self._site_response("GET", f"https://{host_of(response.url)}/", probe=True) as target:
                        target.raise_for_status()
                        return target.url, target.text, ""
                response.raise_for_status()
                return response.url, response.text, ""
        except requests.RequestException as error:
            return "", "", describe_error(error)

    def _validate_probe(self, final_host, html_text):
        return final_host if self._looks_like_site(html_text) else ""

    def _path_target_preserved(self, requested_url, final_url):
        requested = urllib.parse.urlsplit(requested_url)
        final = urllib.parse.urlsplit(final_url)
        if requested.path.strip("/") and not final.path.strip("/"):
            return False
        # 搜索页被重定向到首页时，路径相同也可能丢掉查询词。
        for key, values in urllib.parse.parse_qs(requested.query).items():
            if key in ("s", "n") and urllib.parse.parse_qs(final.query).get(key) != values:
                return False
        return True

    def _request(self, method, url, **kwargs):
        seed = self.domain_resolver.extract(url)
        if not seed:
            return super()._request(method, url, **kwargs)
        if method != "GET":
            response = self._site_response(method, self._replace_host(url, seed), **kwargs)
            response.raise_for_status()
            return response

        domain = self.base_domain
        candidates = [domain]
        tried = set()
        errors = []
        recovery_attempted = False
        while candidates:
            candidate = candidates.pop(0)
            if candidate in tried:
                continue
            tried.add(candidate)
            requested = self._replace_host(url, candidate)
            try:
                response = self._site_response(method, requested, **kwargs)
                final_host = host_of(response.url)
                if 200 <= response.status_code < 300 and self._path_target_preserved(requested, response.url):
                    content_type = response.headers.get("Content-Type", "").lower()
                    if "html" not in content_type or self._looks_like_site(response.text):
                        self._remember_domain_from_url(response.url)
                        return response
                status = response.status_code
                response.close()
                if final_host != candidate and final_host not in tried:
                    candidates.insert(0, final_host)
                elif (status == 404 and self.domain_resolver.domain == candidate
                      and self._looks_like_site(response.text)):
                    response.raise_for_status()
                errors.append(f"{candidate}: HTTP {status}（页面内容或路径异常）")
            except requests.HTTPError:
                raise
            except requests.RequestException as error:
                errors.append(f"{candidate}: {describe_error(error)}")

            if not candidates and not recovery_attempted:
                recovery_attempted = True
                # 先交给解析器探测首页，避免为每个失效域重复请求整章。
                resolution = self.domain_resolver.resolve(
                    seed, current=domain, excluded=tried)
                if resolution.domain and resolution.domain not in tried:
                    candidates.append(resolution.domain)
        raise requests.RequestException(f"{self.source_name} 无法打开源站页面: " + " / ".join(errors))


class KlMangaFastScraper(MovingDomainScraper):
    source_name = "KlManga"
    download_policy_overrides = {"split_long_images": True}
    _SEED_DOMAINS = ("klmanga.show", "klmanga.si", "klmanga.toys", "klmanga.work",
                     "klmanga.cam", "klmanga.pics", "klmanga.talk", "klmanga.bio",
                     "klmanga.buzz", "klmanga.you", "klmanga.blue", "klmanga.voto", "klmanga.mom")
    _SETTING_KEY = "klmanga_base_domain"
    _HOST_PATTERN = r"klmanga\.[a-z0-9-]+"

    _normalize_domain = staticmethod(normalize_domain)

    def __init__(self, base_domain=None):
        super().__init__(base_domain)
        self.http_policy = replace(self.http_policy, range_chunk_size=128 << 10)

    def _is_klmanga_host(self, host):
        return self.domain_resolver.is_host(host)

    def _extract_klmanga_domain(self, url):
        return self.domain_resolver.extract(url)

    def _looks_like_site(self, html_text):
        return "zing-92-klmanga" in html_text.lower()

    def _ensure_domain(self, seed_host=""):
        resolution = self.domain_resolver.resolve(seed_host, current=self.base_domain)
        if resolution.ok:
            self._remember_domain_from_url(resolution.domain)
        return self.base_domain

    def domain_stats(self):
        return self.domain_resolver.stats()

    def _path_target_preserved(self, requested_url, final_url):
        requested_path = urllib.parse.unquote(urllib.parse.urlsplit(requested_url).path).strip("/")
        final_path = urllib.parse.unquote(urllib.parse.urlsplit(final_url).path).strip("/")
        return (super()._path_target_preserved(requested_url, final_url)
                and requested_path.casefold() == final_path.casefold())

    def search(self, keyword):
        url = f"{self.base_url}/?s={urllib.parse.quote(keyword)}"
        res = self._request("GET", url)
        res.raise_for_status()
        html_text = res.text
        pattern = r'<a[^>]+href=[\'"]([^\'"]+)[\'"][^>]*class=[\'"][^\'"]*thumb\s+d-block\s+mb-3[^\'"]*[\'"][^>]*>.*?<img[^>]+alt=[\'"]([^\'"]*)[\'"]'
        matches = re.findall(pattern, html_text, re.DOTALL | re.IGNORECASE)

        mangas = []
        for href, alt_text in matches:
            href = self._fix_url(href)
            title = clean_filename(alt_text) if alt_text and alt_text.strip() and alt_text != '...' else clean_filename(href.strip('/').split('/')[-1]).replace('_raw_free', '').replace('-raw-free', '')
            mangas.append({"title": title, "url": href, "source": self.source_name, "chapter_count": 0})
        return mangas

    def get_chapters_and_cover(self, manga_url):
        res = self._request("GET", manga_url)
        res.raise_for_status()
        soup = bs4.BeautifulSoup(res.text, "html.parser")
        cover = soup.select_one(".main-thumb img")
        cover_url = urllib.parse.urljoin(res.url, cover.get("src") or "") if cover and cover.get("src") else None
        manga_path = urllib.parse.unquote(urllib.parse.urlsplit(res.url).path).rstrip("/")
        chapters = []
        seen = set()
        boxes = soup.select(".chapter-box")
        links = [link for box in boxes for link in box.select("a[href]")]
        if not links:
            links = soup.select("a.d-inline-flex[href]")
        for link in links:
            href = urllib.parse.urljoin(res.url, link["href"])
            path = urllib.parse.unquote(urllib.parse.urlsplit(href).path).rstrip("/")
            if not path.casefold().startswith(f"{manga_path.casefold()}/chapter-"):
                continue
            if path.casefold() in seen or not self._extract_klmanga_domain(href):
                continue
            title = re.sub(r"\s+New$", "", link.get_text(" ", strip=True), flags=re.IGNORECASE)
            if title:
                seen.add(path.casefold())
                chapters.append({"title": clean_filename(title), "url": self._fix_url(href),
                                 "source": self.source_name})

        return cover_url, chapters

    def get_chapters(self, manga_url):
        _, chapters = self.get_chapters_and_cover(manga_url)
        return chapters

    # ---------------- 章节图片解析 ----------------

    def _clean_image_url(self, url, *, require_ext=True):
        """把 ajax / HTML 里抓到的图片地址整理成可直接下载的 URL。"""
        if not url:
            return ""
        cleaned = html.unescape(str(url)).strip()
        cleaned = cleaned.replace('\\/', '/').replace('\\u0026', '&').replace('\\u003d', '=')
        cleaned = cleaned.strip('"\'').strip()
        if not cleaned or cleaned.startswith('data:'):
            return ""
        low = cleaned.lower()
        if any(bad in low for bad in ('themes/', 'logo', 'avatar', 'gravatar', 'banner', 'load2.gif',
                                      'loading.gif', 'placeholder', 'placehold.co', 'no-image', 'spacer', 'summary.jpg')):
            return ""
        if require_ext and not re.search(r'\.(?:jpg|jpeg|png|webp|avif|gif)(?:[?#]|$)', low):
            return ""
        if cleaned.startswith('//'):
            cleaned = 'https:' + cleaned
        elif cleaned.startswith('/'):
            cleaned = urllib.parse.urljoin(self.base_url + '/', cleaned.lstrip('/'))
        elif not low.startswith('http'):
            return ""
        return cleaned.replace(' ', '%20')

    def _extract_image_urls(self, fragment):
        """从一段 HTML/JSON 文本里尽量提取图片地址（兼容各种懒加载属性与转义写法）。"""
        if not fragment:
            return []
        text = str(fragment).replace('\\/', '/')
        text = html.unescape(text)
        results = []
        for tag_match in re.finditer(r'<img\b[^>]*>', text, re.IGNORECASE):
            tag = tag_match.group(0)
            for attr in ("data-src", "data-lazy-src", "data-original", "data-url", "data-image", "data-i", "src"):
                attr_match = re.search(
                    attr + r'\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s"\'>]+))', tag, re.IGNORECASE)
                if not attr_match:
                    continue
                value = next((group for group in attr_match.groups() if group), "")
                cleaned = self._clean_image_url(value, require_ext=False)
                if cleaned:
                    results.append(cleaned)
                    break
        for raw_match in re.findall(
                r'https?://[^\s"\'<>\\)]+?\.(?:jpg|jpeg|png|webp|avif|gif)(?:\?[^\s"\'<>]*)?', text, re.IGNORECASE):
            cleaned = self._clean_image_url(raw_match)
            if cleaned and cleaned not in results:
                results.append(cleaned)
        return results

    def _fallback_images_from_page(self, html_text):
        """兜底方案：有些主题不再走 ajax 解码，图片直接写在正文容器里。"""
        try:
            soup = bs4.BeautifulSoup(html_text or '', 'html.parser')
        except Exception:
            return []
        chunks = []
        for selector in ('.z_content', '.z-chapter-content', '#chapter-images', '.reading-content',
                         '#readerarea', '.chapter-content', '.entry-content', 'section[data-image-data]'):
            for node in soup.select(selector):
                chunks.append(str(node))
        if not chunks:
            return []
        site_host = self._normalize_domain(urllib.parse.urlparse(self.base_url).netloc)
        results = []
        seen = set()
        for chunk in chunks:
            for url in self._extract_image_urls(chunk):
                host = self._normalize_domain(urllib.parse.urlparse(url).netloc)
                if host == site_host:
                    # 本站图片只认上传目录/章节目录，避免把封面、广告图当成漫画页
                    low = urllib.parse.unquote(url).lower()
                    if not any(marker in low for marker in ('/wp-content/uploads/', '/chapter', '/manga')):
                        continue
                if url not in seen:
                    seen.add(url)
                    results.append(url)
        return results

    def _build_decode_request(self, html_text):
        """解析章节页内联的 ajax 解码脚本，返回 (ajax_url, payload 模板, nonce)。

        这个主题换过好几套：老版在页面 JSON 里给 nonce_a + reading_chapter，
        新版把配置放进全局对象（var zing = {...}）。与其写死参数名，
        不如直接照页面自己的 $.ajax data 块来构造请求，站点再改也不容易失配。
        """
        html_text = html_text or ""
        ajax_url = ""
        nonce = ""

        zing_match = re.search(r'var\s+zing\s*=\s*(\{.*?\})\s*;', html_text, re.S)
        if zing_match:
            try:
                config = json.loads(zing_match.group(1))
            except Exception:
                config = {}
            if isinstance(config, dict):
                ajax_url = str(config.get("ajax_url") or "")
                nonce = str(config.get("nonce") or "")

        if not ajax_url:
            match = re.search(r'"ajax_url"\s*:\s*"([^"]+)"', html_text)
            if match:
                ajax_url = match.group(1).replace('\\/', '/')

        nonce_a_match = re.search(r'"nonce_a"\s*:\s*"([^"]+)"', html_text)
        nonce_a = nonce_a_match.group(1) if nonce_a_match else ""
        if not nonce:
            nonce = nonce_a

        ajax_url = self._replace_host(ajax_url, self.base_domain) if ajax_url else f"{self.base_url}/wp-admin/admin-ajax.php"

        # 照着页面脚本里的 $.ajax data 块构造 payload。
        # 注意：页面里还有统计用的 $.ajax（track_page_visit 之类），必须挑“解码图片”那一块。
        template = {}
        for block_match in re.finditer(r'\$\.ajax\s*\(\s*\{(.*?)\}\s*\)\s*;', html_text, re.S):
            block = block_match.group(1)
            data_match = re.search(r'\bdata\s*:\s*\{(.*?)\}', block, re.S)
            if not data_match:
                continue
            candidate = {}
            for kv in re.finditer(
                    r"([A-Za-z_$][\w$]*)\s*:\s*(?:'([^']*)'|\"([^\"]*)\"|([^,\n\}]+))", data_match.group(1)):
                key = kv.group(1)
                value = kv.group(2) if kv.group(2) is not None else (
                    kv.group(3) if kv.group(3) is not None else (kv.group(4) or '').strip())
                candidate[key] = value
            if not candidate or not any(key.lower() in ('action', '_action') for key in candidate):
                continue
            keys = {key.lower() for key in candidate}
            action_text = " ".join(str(value) for key, value in candidate.items()
                                   if key.lower() in ('action', '_action')).lower()
            if not ('decode' in action_text or 'reading_chapter' in keys
                    or 'chapter_id' in keys or 'img_index' in keys):
                continue  # 统计/广告之类的请求，跳过
            template = candidate
            url_match = re.search(r"\burl\s*:\s*([^,\n]+)", block)
            if url_match:
                url_value = url_match.group(1).strip().strip('\'"').strip()
                if url_value.lower().startswith('http'):
                    ajax_url = self._replace_host(url_value.replace('\\/', '/'), self.base_domain)
            break

        if template:
            return ajax_url, template, nonce

        # 退化到已知的两套旧结构
        reading_match = re.search(r'reading_chapter\s*:\s*(\d+)', html_text)
        p_match = re.search(r'(?<![\w])p\s*:\s*(\d+)\s*,', html_text)
        chapter_id_match = re.search(r"chapter_id\s*:\s*['\"]([^'\"]+)['\"]", html_text)
        legacy_nonce = {"nonce_a": nonce_a} if nonce_a else {}
        if reading_match:
            payload = {"action": "z_do_ajax", "_action": "decode_images",
                       "reading_chapter": reading_match.group(1), **legacy_nonce}
            return ajax_url, payload, nonce
        if p_match and chapter_id_match:
            payload = {"action": "z_do_ajax", "_action": "decode_images_g", "p": p_match.group(1),
                       "chapter_id": chapter_id_match.group(1), **legacy_nonce}
            return ajax_url, payload, nonce
        return ajax_url, {}, nonce

    def _build_round_payload(self, template, nonce, img_index, content_html):
        """把模板里的 JS 变量替换成这一轮的实际值。"""
        payload = {}
        for key, value in (template or {}).items():
            low = key.lower()
            if 'index' in low:
                payload[key] = str(img_index)
            elif 'content' in low:
                payload[key] = content_html
            elif 'nonce' in low:
                if nonce:
                    payload[key] = nonce
            elif isinstance(value, str) and ('$(' in value or value.startswith('$') or '{' in value):
                continue  # 其它无法求值的 JS 表达式直接丢掉
            elif value not in (None, ''):
                payload[key] = value
        payload.setdefault("img_index", str(img_index))
        payload.setdefault("content", content_html)
        return payload

    def _collect_chapter_images(self, ajax_url, template, nonce, chapter_url, images, seen, cancel_check=None):
        """按页面的 ajax 流程反复请求，累积章节图片地址。"""
        api_headers = {**self.headers, "Accept": "application/json, text/javascript, */*; q=0.01",
                       "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                       "X-Requested-With": "XMLHttpRequest", "Referer": chapter_url}

        def add_images(fragment):
            added = 0
            for url in self._extract_image_urls(fragment):
                if url not in seen:
                    seen.add(url)
                    images.append(url)
                    added += 1
            return added

        state = {"abort": False}

        def fetch_rounds():
            """跑完一轮完整的解码流程，返回结束原因。"""
            img_index = 0
            content_html = ""
            empty_rounds = 0
            for _ in range(600):
                if state["abort"] or (cancel_check and cancel_check()):
                    return "cancelled"
                payload = self._build_round_payload(template, nonce, img_index, content_html)
                data = None
                for _attempt in range(3):
                    try:
                        post_res = self._request("POST", ajax_url, headers=api_headers, data=payload)
                    except Exception:
                        if cancel_check and cancel_check():
                            return "cancelled"
                        time.sleep(0.3)
                        continue
                    try:
                        data = post_res.json()
                    except Exception:
                        state["abort"] = True   # 接口不回 JSON，说明这条路走不通了
                        return "abort"
                    break
                if data is None:
                    return "error"
                mes_html = data.get("mes") or ""
                added = add_images(mes_html)
                if mes_html:
                    content_html += mes_html
                empty_rounds = 0 if added else empty_rounds + 1
                if str(data.get("going")) not in ("1", "True", "true"):
                    return "done"    # 站点自己说解码完了
                if empty_rounds >= 3:
                    return "stagnant"
                try:
                    next_index = int(data.get("img_index", img_index))
                except Exception:
                    next_index = img_index + 1
                img_index = next_index if next_index != img_index else img_index + 1
                if not added:
                    time.sleep(0.4)
            return "stagnant"

        stable_rounds = 0
        for _ in range(5):
            before_count = len(images)
            status = fetch_rounds()
            if state["abort"] or status == "cancelled":
                break
            if status == "done" and len(images) > before_count:
                break   # 一轮就跑完且拿到了图，不用再重复
            stable_rounds = 0 if len(images) != before_count else stable_rounds + 1
            if stable_rounds >= 2:
                break

    @staticmethod
    def _preferred_image_urls(url):
        """图片 CDN 常返回非标端口（如 :183），易被代理/防火墙 TLS 断连；优先走 443，原地址作兜底。"""
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme == "https" and parsed.port and parsed.port != 443 and parsed.hostname:
            host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
            standard = parsed._replace(netloc=host).geturl()
            if standard != url:
                return standard, (url,)
        return url, ()

    def download_chapter(self, manga_save_path, chapter_title, chapter_url, progress_callback=None, cancel_check=None, dl_url=None):
        chapter_dir = self._chapter_dir(manga_save_path, chapter_title, create=False)
        if progress_callback:
            progress_callback(0, 100, f"正在加载页面: {chapter_title}")

        res = self._request("GET", chapter_url, headers={**self.headers, "Referer": self.base_url})
        res.raise_for_status()

        # 更新 chapter_url 为最终跳转后的实际地址，防止跨域验证拦截（例如旧域名跳转到了新域名）
        chapter_url = getattr(res, "url", chapter_url)
        html_text = res.text or ""

        ajax_url, template, nonce = self._build_decode_request(html_text)
        all_image_urls = []
        seen_image_urls = set()

        if template:
            ajax_url = self._replace_host(ajax_url, host_of(chapter_url))
            self._collect_chapter_images(ajax_url, template, nonce, chapter_url, all_image_urls,
                                         seen_image_urls, cancel_check)

        if not all_image_urls and not (cancel_check and cancel_check()):
            if progress_callback:
                progress_callback(0, 100, "页面解码脚本未返回图片，尝试从正文直接提取...")
            for img_url in self._fallback_images_from_page(html_text):
                if img_url not in seen_image_urls:
                    seen_image_urls.add(img_url)
                    all_image_urls.append(img_url)

        if not all_image_urls:
            if cancel_check and cancel_check():
                return False, None      # 用户取消，不要报成"章节失效"
            reason = ("未识别到本站的图片解码脚本（站点结构可能又变了）" if not template
                      else "解码接口没有返回任何图片（章节可能已下架）")
            self._last_diagnostics = {"reason": reason}
            if progress_callback:
                progress_callback(0, 100, reason)
            return False, None

        self._last_expected_pages = len(all_image_urls)      # 站点声明的页数
        # 只有确实拿到图片才建目录，避免下载失败时在漫画目录里留下一堆空章节文件夹
        chapter_dir.mkdir(parents=True, exist_ok=True)

        # klmanga 的图常是"多页拼条"：下完按比例切开（策略里声明，不在这里写死）
        primary_urls = []
        fallback_map = {}
        for img_url in all_image_urls:
            primary, fallbacks = self._preferred_image_urls(img_url)
            primary_urls.append(primary)
            if fallbacks:
                fallback_map[primary] = fallbacks
        targets = self._image_targets(primary_urls, referer=chapter_url,
                                      referer_fallbacks=(f"{self.base_url}/",),
                                      fallback_for=lambda url: fallback_map.get(url, ()))
        # 多页小图章节关闭单图 Range 分段，避免 并发数 × 6 路分段连接爆发触发 CDN 10053；
        # 并发数始终按设置页 download_concurrency（默认 5）执行，仅单/双张超长合并条图保留 Range 并行加速。
        dl_policy = self._build_download_policy()
        http_policy = (replace(self.http_policy, range_chunk_size=0)
                       if len(all_image_urls) > 2 else self.http_policy)
        run = self._download_image_sequence(targets, chapter_dir, referer=chapter_url,
                                           referer_fallbacks=(f"{self.base_url}/",),
                                           progress_callback=progress_callback,
                                           cancel_check=cancel_check,
                                           policy=dl_policy, http_policy=http_policy)
        if run.cancelled:
            return False, None
        return run.ok and not run.failed, str(chapter_dir) if run.saved > 0 else None

    def download_manga_cover(self, manga_url, save_dir, chapter_url=None):
        cover_url, _ = self.get_chapters_and_cover(manga_url)
        return self._download_cover_common(cover_url, manga_url, save_dir, stretch_kl=True)


class NicoMangaFastScraper(MovingDomainScraper):
    source_name = "NicoManga"
    _SEED_DOMAINS = ("nicomanga.com", "nicomanga.net")
    _HOST_PATTERN = r"nicomanga\.[a-z0-9-]+"
    _SETTING_KEY = "nicomanga_base_domain"
    _MANGA_PATH = re.compile(r"/manga\d+/[^/]+\.html", re.IGNORECASE)

    def _looks_like_site(self, html_text):
        return bool(re.search(r"<title[^>]*>[^<]*nicomanga", html_text, re.IGNORECASE)
                    or re.search(r'/(?:app/manga/|ad-frame/data)', html_text))

    def _keyword_from_url(self, url, fallback_title=""):
        raw = str(url or "").strip()
        fallback = str(fallback_title or "").strip()
        if not raw:
            return fallback
        parsed = urllib.parse.urlparse(raw)
        if parsed.path.lower() == "/manga-list.html":
            keyword = urllib.parse.parse_qs(parsed.query).get("n", [""])[0]
            normalized = self._normalize_search_keyword(keyword)
            if re.fullmatch(r"MANGA\d+", normalized):
                return fallback
            return keyword or fallback

        path = parsed.path.strip("/")
        if not path:
            return fallback

        last_part = path.split("/")[-1]
        last_part = re.sub(r"\.html$", "", last_part, flags=re.IGNORECASE)
        if re.fullmatch(r"[0-9a-f]{6,}", last_part, re.IGNORECASE):
            if len(path.split("/")) >= 2:
                last_part = path.split("/")[-2]
        last_part = re.sub(r"^manga[-_]?", "", last_part, flags=re.IGNORECASE)
        last_part = re.sub(r"^chapter[-_].*$", "", last_part, flags=re.IGNORECASE).strip("-_ ")
        normalized = self._normalize_search_keyword(last_part)
        if not last_part or re.fullmatch(r"\d+", last_part) or re.fullmatch(r"MANGA\d+", normalized):
            return fallback
        return last_part

    def _normalize_search_keyword(self, keyword):
        text = urllib.parse.unquote_plus(str(keyword or "")).strip()
        text = re.sub(r"[-_]+", " ", text)
        text = re.sub(r"^manga\s+", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s+", " ", text).strip()
        return text.upper()

    def _build_search_url(self, keyword, domain=None):
        normalized = self._normalize_search_keyword(keyword)
        return f"https://{domain or self.base_domain}/manga-list.html?n={urllib.parse.quote_plus(normalized)}"

    def canonical_manga_url(self, manga_url, fallback_title=""):
        url = self._abs_url(manga_url)
        if self._MANGA_PATH.fullmatch(urllib.parse.urlsplit(url).path):
            return url
        keyword = self._keyword_from_url(url, fallback_title=fallback_title)
        domain = self.domain_resolver.extract(url)
        return self._build_search_url(keyword, domain) if keyword else url

    def _search_items(self, response):
        soup = bs4.BeautifulSoup(response.text, "html.parser")
        selector = ('.ssr-seo-content nav[aria-label="Manga list"] a[href], '
                    '.list-manga-card a.lmc-title, .list-manga-card a.thumb-link, '
                    '.manga-card a.manga-title')
        seen = set()
        for link in soup.select(selector):
            raw_url = link.get("href")
            if not raw_url:
                continue
            url = urllib.parse.urljoin(response.url, raw_url)
            if url in seen or not self.domain_resolver.extract(url):
                continue
            image = link.find("img")
            title = (link.get("title") or (image.get("alt") if image else None)
                     or link.get_text(" ", strip=True)).strip()
            if title:
                seen.add(url)
                yield title, url

    def _resolve_manga_page(self, manga_url):
        original = self._abs_url(manga_url)
        path = urllib.parse.urlsplit(original).path
        if self._MANGA_PATH.fullmatch(path):
            return self._request("GET", original)
        keyword = self._keyword_from_url(original)
        domain = self.domain_resolver.extract(original)
        search_response = self._request("GET", self._build_search_url(keyword, domain))
        target = self._normalize_search_keyword(keyword)
        for title, url in self._search_items(search_response):
            if self._normalize_search_keyword(title) == target:
                return self._request("GET", url)
        guessed = self._guess_manga_url(keyword)
        if guessed:
            return self._request("GET", guessed)
        return search_response

    def _guess_manga_url(self, keyword):
        """由搜索关键词猜漫画页地址（/manga-<slug>.html）。"""
        text = urllib.parse.unquote_plus(str(keyword or "")).strip().lower()
        if not text:
            return ""
        slug = re.sub(r'[^a-z0-9]+', '-', text).strip('-')
        if not slug:
            return ""
        return f"{self.base_url}/manga-{slug}.html"

    def search(self, keyword):
        response = self._request("GET", self._build_search_url(keyword))
        return [{"title": clean_filename(title), "url": url, "source": self.source_name,
                 "chapter_count": 0} for title, url in self._search_items(response)]

    def get_chapters_and_cover(self, manga_url):
        res = self._resolve_manga_page(manga_url)
        res.raise_for_status()
        manga_url = res.url
        html_text = res.text
        data = self._page_data(res)
        if data and data.get("chapters_list"):
            manga_info = data.get("manga") or {}
            cover_url = manga_info.get("c") or manga_info.get("cover")
            chapters = []
            for entry in data["chapters_list"]:
                href = entry.get("ur")
                title = entry.get("chapter_label") or entry.get("n")
                if href and title:
                    url = self._replace_host(urllib.parse.urljoin(manga_url, href), host_of(manga_url))
                    chapters.append({"title": clean_filename(title), "url": url, "source": self.source_name})
            return urllib.parse.urljoin(manga_url, cover_url) if cover_url else None, chapters

        # 旧版页面兜底
        soup = bs4.BeautifulSoup(html_text, 'html.parser')

        cover_url = None
        img_el = soup.select_one('.manga-cover-wrapper img, meta[property="og:image"], article meta[itemprop="image"]')
        if img_el:
            cover_url = img_el.get('src') or img_el.get('content')

        chapters = []
        for el in soup.select('a.chapter-grid-item, article nav[aria-label="Chapters"] a[href]'):
            href = self._abs_url(el.get('href', ''))
            title = el.get('title') or el.get_text(" ", strip=True)
            if href:
                chapters.append({"title": clean_filename(title), "url": href, "source": self.source_name})

        slug_match = re.search(r"var\s+sLugs='([^']+)'", res.text)
        if slug_match:
            list_url = f"{self.base_url}/app/manga/controllers/cont.Listchapter.php"
            list_res = self._request("GET", list_url, params={"slug": slug_match.group(1)}, headers={**self.headers, "Referer": manga_url, "X-Requested-With": "XMLHttpRequest"})
            if list_res.ok:
                list_soup = bs4.BeautifulSoup(list_res.text, 'html.parser')
                full_chapters = []
                for el in list_soup.select('a'):
                    href = self._abs_url(el.get('href', ''))
                    title = el.get('title') or el.get_text(" ", strip=True)
                    if href and 'chapter' in href.lower():
                        full_chapters.append({"title": clean_filename(title), "url": href, "source": self.source_name})
                if full_chapters:
                    chapters = full_chapters

        return cover_url, chapters

    def get_chapters(self, manga_url):
        _, chapters = self.get_chapters_and_cover(manga_url)
        return chapters

    def _page_data(self, response):
        # 新页面只包含一个数据键。用页面所在域请求对应的公开 JSON。
        key_pattern = r'payloadKey\\?"\s*:\s*\\?"([a-z]_[a-f0-9]+)'
        for attempt in range(2):
            match = re.search(key_pattern, response.text)
            if not match:
                return self._decode_chaotic_payload(response.text)
            url = urllib.parse.urljoin(response.url, "/ad-frame/data")
            try:
                with self._site_response(
                    "GET", url, params={"k": match.group(1)},
                    headers={**self.headers, "Accept": "application/json", "Referer": response.url},
                ) as data:
                    data.raise_for_status()
                    body = data.json()
            except requests.HTTPError as error:
                if attempt == 0 and error.response.status_code == 404:
                    response = self._request("GET", response.url,
                                             headers={**self.headers, "Cache-Control": "no-cache"})
                    continue
                raise
            decoded = self._decode_payload(body.get("chaotic_payload"))
            if decoded:
                return decoded
            if any(field in body for field in ("chapters_list", "images")):
                return body
            raise requests.RequestException("NicoManga 页面数据缺少章节或图片列表")
        return None

    def _decode_payload(self, payload):
        if not isinstance(payload, str) or not payload:
            return None
        key = "NicoMangaX2"
        try:
            raw = bytes(((ord(ch) - 0x4E00) ^ ord(key[i % len(key)])) & 0xFF
                        for i, ch in enumerate(payload))
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else None
        except (UnicodeError, ValueError):
            return None

    def _decode_chaotic_payload(self, html_text):
        """读取旧版 Next.js 页面内联的数据。"""
        candidates = []
        for match in re.finditer(r'__next_f\.push\((\[1,".*?"\])\)', html_text or "", re.S):
            try:
                _, value = json.loads(match.group(1))
            except ValueError:
                continue
            if value and ord(value[0]) >= 0x4E00:
                candidates.append(value)
        for payload in sorted(candidates, key=len, reverse=True):
            data = self._decode_payload(payload)
            if data:
                return data
        return None

    def _parse_download_page_script(self, html_text):
        """从 /download/ 下载页脚本解析 const slug / const chapter."""
        try:
            slug_match = re.search(r'const slug\s*=\s*"([^"]+)";', html_text or '')
            chapter_match = re.search(r'const chapter\s*=\s*([^;]+);', html_text or '')
            if slug_match and chapter_match:
                return slug_match.group(1), chapter_match.group(1).strip()
        except Exception:
            pass
        return None, None

    def _fetch_download_images(self, slug, chapter, referer_url):
        """调用 /download/get-images.php 获取章节图片列表."""
        try:
            payload = {"slug": slug, "chapter": chapter}
            try:
                payload["chapter"] = float(chapter) if '.' in str(chapter) else int(chapter)
            except Exception:
                pass
            page_origin = f"https://{host_of(referer_url)}"
            api_url = f"{page_origin}/download/get-images.php"
            api_headers = {**self.headers, "Content-Type": "application/json", "Origin": page_origin, "Referer": referer_url}
            api_res = self._request("POST", api_url, headers=api_headers, json=payload)
            data = api_res.json()
            if data.get('success') and data.get('images'):
                return data['images']
            # 兼容 slug 带 "-manga" 后缀的情况 (API 需要不带后缀的原始 slug)
            if str(slug).endswith('-manga'):
                payload["slug"] = str(slug)[:-len('-manga')]
                api_res = self._request("POST", api_url, headers=api_headers, json=payload)
                data = api_res.json()
                if data.get('success') and data.get('images'):
                    return data['images']
        except Exception:
            pass
        return []

    def download_chapter(self, manga_save_path, chapter_title, chapter_url, progress_callback=None, cancel_check=None, dl_url=None):
        chapter_dir = self._chapter_dir(manga_save_path, chapter_title, create=False)
        if progress_callback:
            progress_callback(10, 100, "打开章节界面...")

        res = self._request("GET", chapter_url, headers={**self.headers, "Referer": self.base_url})
        chapter_url = res.url
        img_urls = []
        if "/download/" in urllib.parse.urlsplit(chapter_url).path:
            slug, chapter = self._parse_download_page_script(res.text)
            if slug and chapter is not None:
                img_urls = self._fetch_download_images(slug, chapter, chapter_url)
        else:
            data = self._page_data(res) or {}
            img_urls = data.get("images") or []
            if not img_urls:
                manga_info = data.get("manga") or {}
                chapter_info = data.get("chapter") or {}
                slug = manga_info.get("s") or chapter_info.get("manga")
                chapter = chapter_info.get("chapter")
                if slug and chapter is not None:
                    download_url = urllib.parse.urljoin(chapter_url, f"/download/{slug}-chapter-{chapter}.html")
                    try:
                        with self._request("GET", download_url, headers={**self.headers, "Referer": chapter_url}) as page:
                            page_slug, page_chapter = self._parse_download_page_script(page.text)
                            if page_slug and page_chapter is not None:
                                slug, chapter = page_slug, page_chapter
                                chapter_url = page.url
                    except requests.RequestException:
                        pass
                    img_urls = self._fetch_download_images(slug, chapter, chapter_url)
        img_urls = [urllib.parse.urljoin(chapter_url, url) for url in img_urls
                    if isinstance(url, str) and url]
        if not img_urls:
            self._last_diagnostics = {"reason": "下载接口没有返回图片列表"}
            return False, None
        self._last_expected_pages = len(img_urls)
        chapter_dir.mkdir(parents=True, exist_ok=True)

        # 原站图片 200 失败时退到它的镜像代理（备用地址由下载后端统一处理）
        targets = self._image_targets(
            img_urls, referer=chapter_url, referer_fallbacks=(self.base_url + "/",), kind="mirror_proxy",
            fallback_for=lambda url: (
                f"https://img.{host_of(chapter_url)}/?url={urllib.parse.quote(url, safe='')}",))
        run = self._download_image_sequence(targets, chapter_dir,
                                            progress_callback=progress_callback,
                                            cancel_check=cancel_check)
        if run.cancelled:
            return False, None
        return run.ok and not run.failed, str(chapter_dir) if run.saved > 0 else None

    def _cover_from_chapter(self, chapter_url):
        """兜底：从章节页的 payload 里取封面（有些漫画页已经搜不到了）。"""
        if not chapter_url:
            return None
        try:
            res = self._request("GET", chapter_url, headers={**self.headers, "Referer": self.base_url})
            res.raise_for_status()
            data = self._page_data(res)
            if data:
                manga_info = data.get('manga') or {}
                return manga_info.get('c') or manga_info.get('cover')
        except Exception:
            pass
        return None

    def download_manga_cover(self, manga_url, save_dir, chapter_url=None):
        cover_url, _ = self.get_chapters_and_cover(manga_url)
        if not cover_url:
            # 漫画页解析不到封面时：先用调用方给的最新章节链接，再退到自己抓章节列表
            cover_url = self._cover_from_chapter(chapter_url)
            if not cover_url:
                try:
                    chapters = self.get_chapters(manga_url)
                except Exception:
                    chapters = []
                if chapters:
                    cover_url = self._cover_from_chapter(chapters[0]["url"])
        return self._download_cover_common(cover_url, manga_url, save_dir)


class RawkumaFastScraper(BaseFastScraper):
    source_name = "Rawkuma"
    base_url = "https://rawkuma.net"

    def _get_search_nonce(self):
        library_url = f"{self.base_url}/library/"
        res = self._request("GET", library_url, headers={**self.headers, "Referer": library_url})
        res.raise_for_status()
        match = re.search(r'admin-ajax\.php\?nonce=([a-f0-9]+)&#038;action=search', res.text)
        return match.group(1) if match else None

    def _extract_search_results(self, html_text):
        soup = bs4.BeautifulSoup(html_text, 'html.parser')
        mangas = []
        seen_urls = set()
        for el in soup.select('a[href*="/manga/"]'):
            href = self._abs_url(el.get('href', ''))
            if not href or '/manga/' not in href or '/chapter-' in href or href in seen_urls:
                continue
            title_el = el.select_one('h3')
            raw_title = ''
            if title_el:
                raw_title = title_el.get_text(" ", strip=True)
            if not raw_title:
                raw_title = str(el.get('title') or '').strip()
            if not raw_title:
                img_el = el.select_one('img')
                if img_el:
                    raw_title = str(img_el.get('alt') or '').strip()
            if not raw_title:
                raw_title = el.get_text(" ", strip=True)
            seen_urls.add(href)
            mangas.append({"title": clean_filename(raw_title), "url": href, "source": self.source_name, "chapter_count": 0})
        return mangas

    def search(self, keyword):
        library_url = f"{self.base_url}/library/"
        search_res = self._request(
            "POST",
            f"{self.base_url}/wp-admin/admin-ajax.php?action=advanced_search",
            headers={**self.headers, "Referer": f"{library_url}?search_term={urllib.parse.quote(keyword)}", "HX-Request": "true", "X-Requested-With": "XMLHttpRequest"},
            data={"query": keyword},
        )
        search_res.raise_for_status()
        mangas = self._extract_search_results(search_res.text)
        if not mangas:
            nonce = self._get_search_nonce()
            if nonce:
                fallback_res = self._request("POST", f"{self.base_url}/wp-admin/admin-ajax.php?nonce={nonce}&action=search", headers={**self.headers, "Referer": library_url}, data={"query": keyword})
                fallback_res.raise_for_status()
                mangas = self._extract_search_results(fallback_res.text)

        for item in mangas:
            try:
                item["chapter_count"] = len(self.get_chapters(item["url"]))
            except Exception:
                pass
        return mangas

    def get_chapters_and_cover(self, manga_url):
        res = self._request("GET", manga_url)
        res.raise_for_status()
        soup = bs4.BeautifulSoup(res.text, 'html.parser')

        cover_url = None
        img_el = soup.select_one('div[itemprop="image"] img.wp-post-image') or soup.select_one('img.wp-post-image')
        if img_el and img_el.has_attr('src'):
            cover_url = self._abs_url(img_el['src'])
        if not cover_url:
            og_img = soup.select_one('meta[property="og:image"]')
            if og_img and og_img.has_attr('content'):
                cover_url = self._abs_url(og_img['content'])

        chapter_list = soup.select_one('#chapter-list[hx-get]')
        chapter_html = ""
        if chapter_list and chapter_list.has_attr('hx-get'):
            chapter_list_url = self._abs_url(html.unescape(str(chapter_list['hx-get'])).strip())
            ajax_headers = {**self.headers, "Referer": manga_url, "HX-Request": "true", "X-Requested-With": "XMLHttpRequest"}
            chapter_res = self._request("GET", chapter_list_url, headers=ajax_headers)
            chapter_res.raise_for_status()
            chapter_html = chapter_res.text

        chapter_soup = bs4.BeautifulSoup(chapter_html, 'html.parser') if chapter_html else soup
        chapter_rows = chapter_soup.select('#chapter-list div[data-chapter-number], div[data-chapter-number]')
        if not chapter_rows:
            chapter_rows = chapter_soup.select('a[href*="/manga/"][href*="/chapter-"]')

        chapters = []
        seen_urls = set()
        for el in chapter_rows:
            if el.name == 'a':
                chap_a = el
                scope = el
            else:
                chap_a = el.select_one('a[href*="/chapter-"]') or el.select_one('a')
                scope = el
            if not chap_a:
                continue
            read_url = self._abs_url(chap_a.get('href', ''))
            if not read_url or '/chapter-' not in read_url or read_url in seen_urls:
                continue
            seen_urls.add(read_url)
            title_el = scope.select_one('.font-medium') if hasattr(scope, 'select_one') else None
            raw_title = (title_el.get_text(" ", strip=True) if title_el else '') or chap_a.get_text(" ", strip=True) or str(chap_a.get('title') or '')
            dl_url_el = scope.select_one('a[href*="drive.google.com"]') if hasattr(scope, 'select_one') else None
            dl_url = html.unescape(str(dl_url_el.get('href', ''))) if dl_url_el else ""
            chapters.append({"title": clean_filename(raw_title), "url": read_url, "dl_url": dl_url, "source": self.source_name})
        return cover_url, chapters

    def get_chapters(self, manga_url):
        _, chapters = self.get_chapters_and_cover(manga_url)
        return chapters

    def download_chapter(self, manga_save_path, chapter_title, chapter_url, progress_callback=None, cancel_check=None, dl_url=None):
        chapter_dir = self._chapter_dir(manga_save_path, chapter_title, create=False)
        target_dl_url = dl_url if dl_url else chapter_url

        # 网盘/直链：交给下载后端判断（不再在这里写 if "drive.google.com" in ...）
        from core.sources.download import DownloadTarget, backends
        cloud_target = DownloadTarget(kind="cloud_file", ref=target_dl_url, unpack="zip",
                                      referer=self.base_url)
        cloud_backend = backends.for_target(cloud_target)
        if cloud_backend is not None and cloud_backend.kind == "cloud_file" \
                and cloud_backend.can_handle(cloud_target) and "drive.google.com" in str(target_dl_url):
            if progress_callback:
                progress_callback(0, 100, "检测到网盘直链，正在下载并解包...")
            outcome = cloud_backend.fetch(cloud_target, chapter_dir, self.download_policy,
                                          FetchContext(policy=self.http_policy, session=self.session,
                                                       cancel=cancel_check, progress=progress_callback))
            if outcome.ok and outcome.extracted:
                return True, str(chapter_dir)
            if outcome.error and progress_callback:
                progress_callback(0, 100, f"网盘下载失败（{outcome.error}），改用章节图片")

        img_urls = []
        seen = set()

        def normalize_img_url(url):
            if not url:
                return None
            url = url.strip()
            if not url or url.startswith('data:'):
                return None
            if url.startswith('//'):
                return 'https:' + url
            if url.startswith('/'):
                return urllib.parse.urljoin(self.base_url, url)
            return url

        def is_probable_chapter_image(url):
            low = url.lower()
            if not re.search(r'\.(jpg|jpeg|png|webp)(\?|$)', low):
                return False
            if any(x in low for x in ["logo", "avatar", "gravatar", "icon", "banner"]):
                return False
            return any(x in low for x in ["/chapter-", "/chapter/", "/manga/", "/uploads/"]) or bool(re.search(r'/\d+\.(jpg|jpeg|png|webp)(\?|$)', low))

        def add_img_url(url):
            norm = normalize_img_url(url)
            if norm and is_probable_chapter_image(norm) and norm not in seen:
                seen.add(norm)
                img_urls.append(norm)

        def collect_from_html(html_text):
            soup = bs4.BeautifulSoup(html_text, 'html.parser')
            selectors = ['section[data-image-data="1"] img', 'img.ts-main-image', '.reading-content img', '.rdminimal img', 'section[data-image-data] img', 'section.w-full.flex-col img', '#readerarea img', '.entry-content img', 'img.wp-manga-chapter-img']
            for selector in selectors:
                for img in soup.select(selector):
                    add_img_url(img.get('src'))
                    add_img_url(img.get('data-src'))
                    add_img_url(img.get('data-lazy-src'))
                    add_img_url(img.get('data-original'))
            for m in re.findall(r'https?://[^"\']+\.(?:jpg|jpeg|png|webp)(?:\?[^"\']*)?', html_text, re.IGNORECASE):
                add_img_url(m)

        res = self._request("GET", chapter_url, headers={**self.headers, "Referer": self.base_url})
        res.raise_for_status()
        collect_from_html(res.text)
        if not img_urls:
            self._last_diagnostics = {"reason": "章节页里没有找到图片"}
            return False, None
        self._last_expected_pages = len(img_urls)
        chapter_dir.mkdir(parents=True, exist_ok=True)

        targets = self._image_targets(img_urls, referer=chapter_url)
        run = self._download_image_sequence(targets, chapter_dir, label="并发下载网页图片",
                                           progress_callback=progress_callback,
                                           cancel_check=cancel_check)
        if run.cancelled:
            return False, None
        return (run.saved > 0), str(chapter_dir) if run.saved > 0 else None

    def download_manga_cover(self, manga_url, save_dir, chapter_url=None):
        cover_url, _ = self.get_chapters_and_cover(manga_url)
        return self._download_cover_common(cover_url, manga_url, save_dir)


# 长图分割只有一份实现（core/utils.py），别在这里再抄一个
from core.utils import split_image_in_place  # noqa: E402  （兼容旧的 `from fast_scrapers import ...`）


FAST_SCRAPERS = {
    "klmanga": KlMangaFastScraper(),
    "nicomanga": NicoMangaFastScraper(),
    "rawkuma": RawkumaFastScraper(),
}
