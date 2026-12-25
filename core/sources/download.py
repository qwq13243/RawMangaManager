"""下载方式插件化：图片序列 / 网盘直链 / （将来的）压缩包、种子、镜像代理。

旧实现把"怎么下"写死在三个爬虫类里：
- 同一段"并发下载 + 已经存在就跳过 + 转 JPEG + 原子改名"抄了三遍，细节还不一样；
- 网盘直链判断散落在各个爬虫里；
- 想加一种新下载方式（BT / 网盘 / 镜像代理）必须改爬虫和 worker。

现在：`DownloadTarget` 描述"要下什么"，`DownloadBackend.can_handle()` 决定"谁来下"，
`run_download_plan()` 负责并发/续跑/重试/进度（所有源站共用）。
"""
from __future__ import annotations

import filecmp
import logging
import os
import re
import stat
import tempfile
import threading
import zipfile
from concurrent.futures import (ThreadPoolExecutor, TimeoutError as FuturesTimeoutError,
                                as_completed)
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path, PureWindowsPath
from typing import Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from PIL import Image
from io import BytesIO

from core.http import describe_error, fetch_bytes
from core.ratelimit import RetryPolicy

from .context import AssetResult, ChapterRef, FetchContext

logger = logging.getLogger("manga.sources.download")

_IMAGE_TARGET_KINDS = ("images", "mirror_proxy")
_transfer_observer = ContextVar("transfer_observer", default=None)


@contextmanager
def observe_transfers(observer):
    token = _transfer_observer.set(observer)
    try:
        yield
    finally:
        _transfer_observer.reset(token)


@dataclass(frozen=True)
class DownloadTarget:
    """一个下载目标。

    kind: images（图片序列）/ archive（压缩包直链）/ cloud_file（网盘文件）/
          torrent / mirror_proxy（走镜像代理的图片）
    """

    kind: str = "images"
    ref: str = ""
    headers: Mapping[str, str] = field(default_factory=dict)
    referer: Optional[str] = None
    referer_fallbacks: Tuple[str, ...] = ()      # 换 Referer 再试（防盗链）
    fallbacks: Tuple[str, ...] = ()              # 换地址再试（镜像代理）
    index: Optional[int] = None                  # 图片顺序（从 1 开始）
    name: str = ""                               # 落盘文件名（空则按 index 生成）
    unpack: Optional[str] = None                 # "zip" / "rar" / None
    expect_pages: Optional[int] = None

    def urls(self) -> Tuple[str, ...]:
        return tuple(url for url in (self.ref, *self.fallbacks) if url)

    def referers(self) -> Tuple[Optional[str], ...]:
        items: List[Optional[str]] = []
        if self.referer:
            items.append(self.referer)
        items.extend(referer for referer in self.referer_fallbacks if referer)
        items.append(None)
        return tuple(items)


@dataclass(frozen=True)
class DownloadPlan:
    """一章要下哪些东西。"""

    chapter: Optional[ChapterRef] = None
    targets: Tuple[DownloadTarget, ...] = ()
    page_total_hint: Optional[int] = None
    label: str = "下载图片"          # 进度文案（各源站措辞不同，放在这里而不是写死）

    @property
    def kind(self) -> str:
        return self.targets[0].kind if self.targets else ""


@dataclass(frozen=True)
class DownloadPolicy:
    """下载策略（散落常量收拢，可被设置覆盖）。"""

    concurrency: int = 5
    timeout: float = 20.0
    split_long_images: bool = True
    split_ratio: float = 1.414
    piece_pattern: str = "{index:03d}.jpg"
    max_image_bytes: int = 64 << 20
    retry_failed: bool = True            # 第一轮失败的单张再补一轮
    resume: bool = True                  # 已存在且非空的文件直接跳过
    retry: RetryPolicy = field(default_factory=lambda: RetryPolicy(max_attempts=3, base_delay=0.5))

    @classmethod
    def from_settings(cls) -> "DownloadPolicy":
        """从设置表读（读不到就用默认值），设置页以后可以直接暴露这些键。"""
        policy = cls()
        from core.database import db

        def number(key, default, cast):
            try:
                return cast(db.get_setting(key, str(default)))
            except (TypeError, ValueError):
                return default

        concurrency = number("download_concurrency", policy.concurrency, int)
        split = db.get_setting("download_split_long_images", "1") == "1"
        ratio = number("download_split_ratio", policy.split_ratio, float)
        retry_count = max(0, min(12, number("retry_count", 3, int)))
        return replace(policy,
                       concurrency=max(1, min(16, concurrency or policy.concurrency)),
                       split_long_images=split,
                       split_ratio=ratio or policy.split_ratio,
                       retry=replace(policy.retry, max_attempts=max(1, retry_count)))


@dataclass
class DownloadRunResult:
    """一次 DownloadPlan 的执行结果。"""

    saved: int = 0
    failed: int = 0
    skipped: int = 0
    cancelled: bool = False
    expected: int = 0
    dir: Optional[Path] = None
    errors: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.saved > 0

    def summary(self) -> str:
        if self.cancelled:
            return f"已取消（已保存 {self.saved} 张）"
        if self.expected and self.saved < self.expected:
            return f"不完整（{self.saved}/{self.expected} 张）"
        return f"完成（{self.saved} 张）"


class DownloadBackend:
    """下载后端协议：能处理什么 + 怎么落地。"""

    kind = "abstract"

    def can_handle(self, target: DownloadTarget) -> bool:
        return target.kind == self.kind

    def fetch(self, target: DownloadTarget, dest: Path, policy: DownloadPolicy,
              ctx: FetchContext) -> AssetResult:
        raise NotImplementedError


class ImageSequenceBackend(DownloadBackend):
    """图片序列：抓一张图 → 统一转成 JPEG → 原子写盘。

    Referer / 备用地址的尝试顺序与旧实现一致：先同一个地址换 Referer，
    再换备用地址（例如 nicomanga 的镜像代理）。
    """

    kind = "images"

    def can_handle(self, target: DownloadTarget) -> bool:
        return target.kind in _IMAGE_TARGET_KINDS

    def fetch(self, target: DownloadTarget, dest: Path, policy: DownloadPolicy,
              ctx: FetchContext) -> AssetResult:
        dest = Path(dest)
        last_error = ""
        for url in target.urls():
            for referer in target.referers():
                if ctx.cancelled():
                    # 用户点了停止：不要再发新请求，也不要写盘（半张图会让人以为"还在下"）
                    return AssetResult(ok=False, error="已取消")
                ctx.acquire_slot()
                try:
                    content, error = fetch_bytes(ctx.session, url, referer=referer or None,
                                                 policy=ctx.policy, cancelled=ctx.cancelled)
                    if content is None:
                        last_error = error or "图片下载失败"
                        if any(token in last_error for token in ("SSLError", "ConnectionError", "ConnectTimeout", "NameResolutionError")):
                            break  # 传输层/TLS 断连与 Referer 无关，直接尝试下一个备用地址
                        continue
                    if len(content) < 32 and content.strip().lower() == b"expired":
                        last_error = "图片 CDN 返回 Expired（源站提供的图片链接已过期）"
                        continue
                    if ctx.cancelled():
                        return AssetResult(ok=False, error="已取消")
                    self._write_jpeg(content, dest)
                    return AssetResult(ok=True, path=dest, bytes_written=len(content))
                except Exception as error:      # noqa: BLE001  换成下一个 Referer/地址继续试
                    last_error = describe_error(error)
                    logger.debug("图片下载失败 %s (referer=%s): %s", url[:80], referer, last_error)
        return AssetResult(ok=False, path=None, error=last_error or "图片下载失败")

    @staticmethod
    def _write_jpeg(content: bytes, dest: Path) -> None:
        image = Image.open(BytesIO(content))
        if image.mode in ('RGBA', 'LA') or (image.mode == 'P' and 'transparency' in image.info):
            background = Image.new('RGB', image.size, (255, 255, 255))
            if image.mode == 'P':
                image = image.convert('RGBA')
            if image.mode == 'RGBA':
                background.paste(image, mask=image.split()[3])
            else:
                background.paste(image, mask=image.split()[-1])
            image = background
        else:
            image = image.convert('RGB')

        dest.parent.mkdir(parents=True, exist_ok=True)
        temp_path = f"{dest}.part"
        try:
            image.save(temp_path, 'JPEG', quality=95)
            os.replace(temp_path, dest)
        except Exception:
            try:
                if os.path.exists(temp_path):
                    os.remove(temp_path)
            except OSError:
                pass
            raise
        finally:
            try:
                image.close()
            except Exception:      # noqa: BLE001
                pass


class CloudFileBackend(DownloadBackend):
    """网盘/直链：把压缩包抓下来解到章节目录里。

    Google Drive 用 gdown（沿用旧实现，它对大文件的确认页处理得更好），
    其它直链走统一 HTTP 传输。
    """

    kind = "cloud_file"
    HOSTS = ("drive.google.com", "docs.google.com", "mega.nz", "1drv.ms")

    def can_handle(self, target: DownloadTarget) -> bool:
        if target.kind in ("archive", "cloud_file"):
            return True
        url = str(target.ref or "").lower()
        try:
            return urlsplit(url).hostname in self.HOSTS
        except ValueError:
            return False

    @staticmethod
    def google_file_id(url: str) -> str:
        if not url:
            return ""
        match = (re.search(r'/d/([a-zA-Z0-9_-]+)', url)
                 or re.search(r'id=([a-zA-Z0-9_-]+)', url))
        return match.group(1) if match else ""

    MAX_ARCHIVE_BYTES = 512 << 20
    MAX_EXTRACTED_BYTES = 1 << 30
    MAX_MEMBERS = 5000

    def fetch(self, target: DownloadTarget, dest: Path, policy: DownloadPolicy,
              ctx: FetchContext) -> AssetResult:
        dest = Path(dest)
        url = target.ref or ""
        file_id = self.google_file_id(url)
        unpack = target.unpack or "zip"

        def check_download(downloaded, total):
            if ctx.cancelled():
                raise InterruptedError("已取消")
            if max(downloaded, total or 0) > self.MAX_ARCHIVE_BYTES:
                raise ValueError("压缩包超过下载大小上限")

        try:
            check_download(0, None)
            dest = dest.parent.resolve() / dest.name
            dest.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".manga-archive-", dir=dest.parent) as temporary:
                staging = Path(temporary)
                archive_path = staging / "temp_download.zip"
                if file_id and urlsplit(url).hostname in ("drive.google.com", "docs.google.com"):
                    import gdown
                    gdown.download(id=file_id, output=str(archive_path), quiet=True, proxy=ctx.policy.proxy or None,
                                   use_cookies=False, progress=check_download)
                else:
                    ctx.acquire_slot()
                    http_policy = replace(ctx.policy, max_bytes=min(ctx.policy.max_bytes, self.MAX_ARCHIVE_BYTES))
                    content, error = fetch_bytes(ctx.session, url, referer=target.referer,
                                                 policy=http_policy, cancelled=ctx.cancelled)
                    if content is None:
                        return AssetResult(ok=False, error=error or "直链下载失败")
                    archive_path.write_bytes(content)

                size = archive_path.stat().st_size
                check_download(size, None)
                if not size:
                    raise ValueError("下载文件为空")
                if unpack == "zip":
                    contents = staging / "contents"
                    contents.mkdir()
                    files = self._extract_zip(archive_path, contents, ctx)
                    self._publish_files(contents, dest, files, ctx)
                    return AssetResult(ok=True, path=dest, extracted=len(files), bytes_written=size,
                                       diagnostics={"unpacked": True})

                self._publish_files(staging, dest, [Path(archive_path.name)], ctx)
                return AssetResult(ok=True, path=dest / archive_path.name, bytes_written=size,
                                   diagnostics={"unpacked": False})
        except Exception as error:      # noqa: BLE001
            return AssetResult(ok=False, error=f"压缩包处理失败: {describe_error(error)}")

    def _extract_zip(self, archive_path, staging, ctx):
        files = []
        seen = set()
        extracted_bytes = 0
        with zipfile.ZipFile(archive_path) as archive:
            entries = archive.infolist()
            if len(entries) > self.MAX_MEMBERS or sum(item.file_size for item in entries) > self.MAX_EXTRACTED_BYTES:
                raise ValueError("ZIP 条目数或解压大小超过上限")
            for item in entries:
                if ctx.cancelled():
                    raise InterruptedError("已取消")
                raw = item.orig_filename
                parts = raw.rstrip("/").split("/")
                mode = stat.S_IFMT(item.external_attr >> 16)
                if (mode not in (0, stat.S_IFDIR, stat.S_IFREG)
                        or any(part in ("", ".", "..") or part.endswith((" ", "."))
                               or re.search(r'[<>:"\\|?*\x00-\x1f]', part)
                               or PureWindowsPath(part).is_reserved() for part in parts)):
                    raise ValueError(f"ZIP 包含无效路径：{raw}")
                name = "/".join(parts).casefold()
                if name in seen:
                    raise ValueError(f"ZIP 包含重复路径：{raw}")
                seen.add(name)
                relative = Path(*parts)
                output = staging / relative
                if item.is_dir():
                    output.mkdir(parents=True, exist_ok=True)
                    continue
                output.parent.mkdir(parents=True, exist_ok=True)
                written = 0
                with archive.open(item) as source, output.open("xb") as target:
                    while chunk := source.read(64 << 10):
                        if ctx.cancelled():
                            raise InterruptedError("已取消")
                        written += len(chunk)
                        extracted_bytes += len(chunk)
                        if written > item.file_size or extracted_bytes > self.MAX_EXTRACTED_BYTES:
                            raise ValueError("ZIP 实际解压大小超过上限")
                        target.write(chunk)
                if written != item.file_size:
                    raise ValueError(f"ZIP 条目不完整：{raw}")
                files.append(relative)
        if not files:
            raise ValueError("ZIP 中没有可解压的文件")
        return files

    @staticmethod
    def _publish_files(staging, dest, files, ctx):
        """先检查全部冲突，再发布文件。失败时撤销本次新增项。"""
        pending = []
        directories = {dest}
        for relative in files:
            target = dest / relative
            directories.update(parent for parent in target.parents if parent.is_relative_to(dest))

        for directory in directories:
            if (directory.is_symlink() or directory.resolve() != directory
                    or (directory.exists() and not directory.is_dir())):
                raise ValueError(f"已有路径无法作为解压目录：{directory.name}")
        for relative in files:
            target = dest / relative
            if target.is_symlink() or target.resolve() != target:
                raise ValueError(f"解压目标是链接：{relative}")
            if target.exists():
                if not target.is_file() or not filecmp.cmp(staging / relative, target, shallow=False):
                    raise FileExistsError(f"解压会覆盖已有文件：{relative}")
                continue
            pending.append(relative)

        created_files = []
        created_dirs = []
        try:
            for directory in sorted(directories, key=lambda path: len(path.parts)):
                try:
                    directory.mkdir()
                except FileExistsError:
                    if not directory.is_dir() or directory.is_symlink() or directory.resolve() != directory:
                        raise
                else:
                    created_dirs.append(directory)
            for relative in pending:
                if ctx.cancelled():
                    raise InterruptedError("已取消")
                target = dest / relative
                # 排他创建也适用于不支持硬链接的漫画盘。
                with target.open("xb") as handle:
                    created_files.append(target)
                    with (staging / relative).open("rb") as source:
                        while chunk := source.read(64 << 10):
                            if ctx.cancelled():
                                raise InterruptedError("已取消")
                            handle.write(chunk)
        except Exception:
            for path in reversed(created_files):
                path.unlink(missing_ok=True)
            for directory in reversed(created_dirs):
                try:
                    directory.rmdir()
                except OSError:
                    logger.debug("无法移除本次创建的目录 %s", directory, exc_info=True)
            raise


class DownloadBackends:
    """下载后端注册表：新增一种下载方式 = 一个 backend + 一行注册。"""

    def __init__(self) -> None:
        self._backends: List[DownloadBackend] = []
        self._lock = threading.RLock()

    def register(self, backend: DownloadBackend) -> DownloadBackend:
        with self._lock:
            self._backends.append(backend)
        return backend

    def all(self) -> List[DownloadBackend]:
        with self._lock:
            return list(self._backends)

    def kinds(self) -> List[str]:
        return [backend.kind for backend in self.all()]

    def for_target(self, target: DownloadTarget) -> Optional[DownloadBackend]:
        for backend in self.all():
            if backend.kind == target.kind and backend.can_handle(target):
                return backend
        for backend in self.all():
            if backend.can_handle(target):
                return backend
        return None

    def fetch(self, target: DownloadTarget, dest, policy: DownloadPolicy,
              ctx: FetchContext) -> AssetResult:
        backend = self.for_target(target)
        if backend is None:
            return AssetResult(ok=False, error=f"没有能处理 {target.kind} 的下载后端")
        return backend.fetch(target, Path(dest), policy, ctx)


# 进程级注册表
backends = DownloadBackends()
backends.register(ImageSequenceBackend())
backends.register(CloudFileBackend())


def build_image_targets(urls: Sequence[str], *, referer: str = "",
                        referer_fallbacks: Sequence[str] = (),
                        fallback_for=None, start_index: int = 1,
                        pattern: str = "{index:03d}.jpg",
                        kind: str = "images") -> List[DownloadTarget]:
    """把图片地址列表变成 DownloadTarget 列表（顺序 = 页码）。"""
    targets: List[DownloadTarget] = []
    for offset, url in enumerate(urls):
        index = start_index + offset
        fallbacks = tuple(fallback_for(url)) if callable(fallback_for) else ()
        targets.append(DownloadTarget(kind=kind, ref=url, referer=referer or None,
                                      referer_fallbacks=tuple(referer_fallbacks),
                                      fallbacks=fallbacks, index=index,
                                      name=pattern.format(index=index)))
    return targets


def run_download_plan(plan: DownloadPlan, dest_dir, *, policy: Optional[DownloadPolicy] = None,
                      ctx: Optional[FetchContext] = None,
                      registry: DownloadBackends = backends) -> DownloadRunResult:
    """执行一个下载计划：并发落盘 + 续跑 + 失败补一轮 + 进度上报。"""
    policy = policy or DownloadPolicy()
    ctx = ctx or FetchContext()
    dest_dir = Path(dest_dir)
    result = DownloadRunResult(expected=plan.page_total_hint or len(plan.targets))
    observer = _transfer_observer.get()

    images = [target for target in plan.targets
              if registry.for_target(target) is not None
              and registry.for_target(target).kind == ImageSequenceBackend.kind]
    others = [target for target in plan.targets if target not in images]

    if plan.targets:
        dest_dir.mkdir(parents=True, exist_ok=True)
    result.dir = dest_dir

    # ---- 非图片目标（压缩包/网盘）：顺序处理，出一份就是一份 ----
    for target in others:
        if ctx.cancelled():
            result.cancelled = True
            return result
        outcome = registry.fetch(target, dest_dir, policy, ctx)
        if outcome.ok:
            result.saved += max(1, outcome.extracted)
            if observer and outcome.bytes_written:
                observer(outcome.bytes_written)
        else:
            result.failed += 1
            result.errors.append(outcome.error)
        ctx.report(result.saved, result.expected, f"下载: {result.saved}/{result.expected}")

    if not images:
        return result

    def _target_path(target: DownloadTarget) -> Path:
        return dest_dir / (target.name or policy.piece_pattern.format(index=target.index or 0))

    pending: List[DownloadTarget] = []
    for target in images:
        path = _target_path(target)
        from .integrity import resume_ok, repair_split
        if policy.resume and not path.exists():
            repair_split(path, policy.split_ratio)
        if policy.resume and resume_ok(path):
            result.skipped += 1
            result.saved += 1
            continue
        pending.append(target)

    if result.skipped and ctx.progress is not None:
        ctx.report(result.saved, result.expected, f"续传：已存在 {result.skipped} 张")

    def _download_one(target: DownloadTarget) -> AssetResult:
        backend = registry.for_target(target)
        if backend is None:
            return AssetResult(error=f"没有能处理 {target.kind} 的下载后端")
        outcome = backend.fetch(target, _target_path(target), policy, ctx)
        if outcome.ok and policy.split_long_images:
            _maybe_split(_target_path(target), policy)
        return outcome

    failed_targets: List[DownloadTarget] = []
    workers = max(1, min(int(policy.concurrency or 1), len(pending) or 1))
    if pending:
        executor = ThreadPoolExecutor(max_workers=workers)
        futures = {executor.submit(_download_one, target): target for target in pending}
        remaining = set(futures)
        try:
            # 不用 `for future in as_completed(...)`：那样只有等某张图读完才会检查取消，
            # "停止任务"后还会继续下好几张。这里改成每 0.2s 醒一次看取消标记。
            while remaining:
                if ctx.cancelled():
                    result.cancelled = True
                    break
                try:
                    future = next(as_completed(remaining, timeout=0.2))
                except (TimeoutError, FuturesTimeoutError):
                    continue
                remaining.discard(future)
                target = futures[future]
                try:
                    outcome = future.result()
                except Exception as error:      # noqa: BLE001
                    outcome = AssetResult(error=describe_error(error))
                if outcome.ok:
                    result.saved += 1
                    if observer and outcome.bytes_written:
                        observer(outcome.bytes_written)
                else:
                    failed_targets.append(target)
                    result.errors.append(f"{target.ref[:80]}: {outcome.error}")
                ctx.report(result.saved, result.expected,
                           f"{plan.label}: {result.saved}/{result.expected}")
        finally:
            # 外层线程退出后才释放目录锁，等待已开始的写入结束。
            executor.shutdown(wait=True, cancel_futures=result.cancelled)

    # ---- 单张失败再补一轮（图片 CDN 偶尔抽风）----
    if failed_targets and policy.retry_failed and not result.cancelled:
        still_failed: List[DownloadTarget] = []
        for target in failed_targets:
            if ctx.cancelled():
                result.cancelled = True
                break
            outcome = _download_one(target)
            if outcome.ok:
                result.saved += 1
                if observer and outcome.bytes_written:
                    observer(outcome.bytes_written)
            else:
                still_failed.append(target)
            ctx.report(result.saved, result.expected, f"补下失败图片: {result.saved}/{result.expected}")
        failed_targets = still_failed

    result.failed = len(failed_targets)
    return result


def _maybe_split(path: Path, policy: DownloadPolicy) -> None:
    """超长条漫按比例切成多页（切图失败不影响已经落盘的图片）。"""
    if not policy.split_long_images:
        return
    try:
        from core.utils import split_image_in_place
        split_image_in_place(str(path), ratio=policy.split_ratio)
    except Exception as error:      # noqa: BLE001
        logger.debug("切图失败 %s: %s", path, describe_error(error))
