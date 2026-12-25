"""统一 HTTP 传输层（全项目共用）：超时、重试、退避、TLS 策略、结构化错误。

旧实现（fast_scrapers）：
- 全部 `verify=False`，且没有任何 `HTTPAdapter`/`Retry`，网络抖动直接失败；
- `stream=True` 却立刻 `response.content` 把大图整体读进内存；
- 失败原因被 `except Exception: pass` 吞掉，只留一句"下载未成功"。

这里提供一个集中入口，源站层只调用它。
"""
from __future__ import annotations

import logging
import re
import socket
import ssl
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable, Dict, Mapping, Optional, Tuple

import requests
import urllib3
from requests.adapters import HTTPAdapter
from urllib3.exceptions import MaxRetryError
from urllib3.util.retry import Retry

from core.ratelimit import CancelWatcher, interruptible_sleep

try:
    import truststore
except ModuleNotFoundError as error:
    if error.name != "truststore":
        raise
    truststore = None

logger = logging.getLogger("manga.http")

DEFAULT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


@dataclass(frozen=True)
class HttpPolicy:
    timeout: Tuple[float, float] = (10.0, 25.0)     # (连接, 读取)
    max_attempts: int = 3
    backoff: float = 0.6
    verify_tls: bool = True
    retry_statuses: Tuple[int, ...] = (429, 500, 502, 503, 504)
    max_bytes: int = 64 << 20                       # 单文件上限（防超大图把内存吃满）
    range_chunk_size: int = 0
    proxy: str = ""

    def as_requests_timeout(self) -> Tuple[float, float]:
        return self.timeout


_active_conns: Dict[int, object] = {}
_thread_cancel_checks: Dict[int, Callable[[], bool]] = {}


def _abort_thread_connection(tid: int) -> None:
    """强制关闭指定工作线程当前在途的底层 socket，立刻打断等待响应头/慢连接。"""
    conn = _active_conns.get(tid)
    if conn is None:
        return
    sock = getattr(conn, "sock", None)
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except Exception:      # noqa: BLE001
            pass
        # Windows 下 sock.makefile() 会持有 _io_refs > 0，普通 sock.close() 不会立即触发 closesocket；
        # 调用 _real_close() 可原子关闭底层 fd，立刻唤醒阻塞在 recv/select 上的线程且不会二次关闭。
        raw_close = getattr(sock, "_real_close", None)
        try:
            if callable(raw_close):
                raw_close()
            else:
                sock.close()
        except Exception:      # noqa: BLE001
            pass
    try:
        conn.close()
    except Exception:      # noqa: BLE001
        pass


class _TrackableHTTPConnectionPool(urllib3.HTTPConnectionPool):
    def _get_conn(self, timeout=None):
        conn = super()._get_conn(timeout=timeout)
        _active_conns[threading.get_ident()] = conn
        return conn

    def _put_conn(self, conn):
        tid = threading.get_ident()
        if _active_conns.get(tid) is conn:
            _active_conns.pop(tid, None)
        super()._put_conn(conn)


class _TrackableHTTPSConnectionPool(urllib3.HTTPSConnectionPool):
    def _get_conn(self, timeout=None):
        conn = super()._get_conn(timeout=timeout)
        _active_conns[threading.get_ident()] = conn
        return conn

    def _put_conn(self, conn):
        tid = threading.get_ident()
        if _active_conns.get(tid) is conn:
            _active_conns.pop(tid, None)
        super()._put_conn(conn)


class _CancelAwareRetry(Retry):
    """收到取消信号时立即中止 urllib3 重试与退避等待。"""

    def increment(self, method=None, url=None, response=None, error=None, _pool=None, _stacktrace=None):
        cb = _thread_cancel_checks.get(threading.get_ident())
        if cb and cb():
            raise MaxRetryError(_pool, url or "", reason=error or RuntimeError("已取消"))
        return super().increment(
            method=method, url=url, response=response, error=error,
            _pool=_pool, _stacktrace=_stacktrace,
        )

    def sleep(self, response=None):
        cb = _thread_cancel_checks.get(threading.get_ident())
        if cb is None:
            return super().sleep(response=response)
        if cb():
            return
        if response is not None:
            retry_after = self.get_retry_after(response)
            if retry_after:
                interruptible_sleep(retry_after, cb)
                return
        backoff = self.get_backoff_time()
        if backoff > 0:
            interruptible_sleep(backoff, cb)


class SystemTrustAdapter(HTTPAdapter):
    """使用系统信任链，保留 Requests 对显式 CA 文件的支持，并支持在途连接即时取消。"""

    def __init__(self, **kwargs):
        if "truststore" in ssl.SSLContext.__module__.split("."):
            self._ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            self.tls_backend = "truststore"
        elif truststore is not None:
            self._ssl_context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            self.tls_backend = "truststore"
        else:
            self._ssl_context = ssl.create_default_context()
            self.tls_backend = "Python SSL with system certificates"
        super().__init__(**kwargs)

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            "http": _TrackableHTTPConnectionPool,
            "https": _TrackableHTTPSConnectionPool,
        }

    def proxy_manager_for(self, proxy, **proxy_kwargs):
        manager = super().proxy_manager_for(proxy, **proxy_kwargs)
        manager.pool_classes_by_scheme = {
            "http": _TrackableHTTPConnectionPool,
            "https": _TrackableHTTPSConnectionPool,
        }
        return manager

    def build_connection_pool_key_attributes(self, request, verify, cert=None):
        host_params, pool_kwargs = super().build_connection_pool_key_attributes(request, verify, cert)
        if host_params["scheme"] == "https" and verify is True:
            pool_kwargs["ssl_context"] = self._ssl_context
        return host_params, pool_kwargs


def build_session(headers: Optional[Mapping[str, str]] = None,
                  policy: Optional[HttpPolicy] = None) -> requests.Session:
    """构造带重试策略的 Session（CPU 无关，线程安全可用）。"""
    policy = policy or HttpPolicy()
    session = requests.Session()
    session.headers.update({"User-Agent": DEFAULT_UA})
    if headers:
        session.headers.update(dict(headers))
    retry = _CancelAwareRetry(
        total=policy.max_attempts,
        connect=policy.max_attempts,
        read=policy.max_attempts,
        backoff_factor=policy.backoff,
        status_forcelist=policy.retry_statuses,
        allowed_methods=frozenset(["GET", "POST", "HEAD"]),
        raise_on_status=False,
    )
    adapter = SystemTrustAdapter(max_retries=retry, pool_connections=10, pool_maxsize=20)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def request(session: requests.Session, method: str, url: str, *,
            policy: Optional[HttpPolicy] = None, **kwargs) -> requests.Response:
    """发请求（自动超时 + 结构化错误信息）。"""
    policy = policy or HttpPolicy()
    kwargs.setdefault("timeout", policy.as_requests_timeout())
    if policy.proxy:
        kwargs.setdefault("proxies", {"http": policy.proxy, "https": policy.proxy})
    if not policy.verify_tls:
        kwargs.setdefault("verify", False)
    try:
        return session.request(method, url, **kwargs)
    except requests.RequestException as error:
        logger.warning("HTTP %s %s 失败: %s", method, url[:120], error)
        raise


def fetch_bytes(session: requests.Session, url: str, *,
                referer: Optional[str] = None, policy: Optional[HttpPolicy] = None,
                origin: Optional[str] = None,
                cancelled: Optional[Callable[[], bool]] = None,
                allow_redirects: bool = True) -> Tuple[Optional[bytes], str]:
    """取二进制内容，返回 (bytes, error)；超过上限或失败时 bytes 为 None。"""
    policy = policy or HttpPolicy()
    headers: Dict[str, str] = {}
    if referer:
        headers["Referer"] = referer
    if origin:
        headers["Origin"] = origin
    if cancelled and cancelled():
        return None, "已取消"
    if policy.range_chunk_size and allow_redirects:
        try:
            content = _fetch_by_range(session, url, headers, policy, cancelled)
            if content is not None:
                return content, ""
        except (requests.RequestException, ValueError) as error:
            logger.debug("分段下载失败，改用整图请求: %s", error)
    tid = threading.get_ident()
    active_resp = [None]

    def _abort():
        if active_resp[0] is not None:
            try:
                active_resp[0].close()
            except Exception:      # noqa: BLE001
                pass
        _abort_thread_connection(tid)

    if cancelled is not None:
        _thread_cancel_checks[tid] = cancelled
    try:
        if cancelled and cancelled():
            return None, "已取消"
        with CancelWatcher(cancelled, _abort):
            with request(session, "GET", url, policy=policy, headers=headers or None, stream=True,
                         allow_redirects=allow_redirects) as response:
                active_resp[0] = response
                if not allow_redirects and 300 <= response.status_code < 400:
                    return None, "远端配置地址不允许重定向"
                response.raise_for_status()
                return _read_bytes(response, policy.max_bytes, cancelled), ""
    except (requests.RequestException, ValueError, OSError) as error:
        if cancelled and cancelled():
            return None, "已取消"
        return None, f"{type(error).__name__}: {error}"
    finally:
        active_resp[0] = None
        _active_conns.pop(tid, None)
        if cancelled is not None:
            _thread_cancel_checks.pop(tid, None)


def _read_bytes(response: requests.Response, limit: int, cancelled=None) -> bytes:
    content_length = int(response.headers.get("Content-Length") or 0)
    if content_length > limit:
        raise ValueError(f"文件过大（{content_length} 字节）")
    result = bytearray()
    with CancelWatcher(cancelled, response.close):
        for chunk in response.iter_content(64 * 1024):
            if cancelled and cancelled():
                raise requests.RequestException("已取消")
            if len(result) + len(chunk) > limit:
                raise ValueError(f"文件超过上限 {limit} 字节")
            result.extend(chunk)
    return bytes(result)


def _fetch_by_range(session, url, headers, policy, cancelled):
    """对支持 Range 和强 ETag 的服务器并行读取同一个文件。"""
    chunk_size = min(policy.range_chunk_size, policy.max_bytes)
    base_headers = {**headers, "Accept-Encoding": "identity"}
    first_headers = {**base_headers, "Range": f"bytes=0-{chunk_size - 1}"}
    with request(session, "GET", url, policy=policy, headers=first_headers, stream=True) as response:
        response.raise_for_status()
        if response.status_code == 200:
            return _read_bytes(response, policy.max_bytes, cancelled)
        match = re.fullmatch(r"bytes 0-(\d+)/(\d+)", response.headers.get("Content-Range", ""))
        if response.status_code != 206 or not match:
            return None
        end, total = map(int, match.groups())
        if not 0 < total <= policy.max_bytes:
            raise ValueError(f"文件超过上限 {policy.max_bytes} 字节")
        if end != min(total, chunk_size) - 1:
            return None
        etag = response.headers.get("ETag", "")
        if total > chunk_size and not etag.startswith('"'):
            return None
        first = _read_bytes(response, end + 1, cancelled)
        if len(first) != end + 1:
            return None
    if len(first) == total:
        return first

    def read_range(start):
        if cancelled and cancelled():
            raise requests.RequestException("已取消")
        stop = min(start + chunk_size, total) - 1
        range_headers = {**base_headers, "Range": f"bytes={start}-{stop}", "If-Range": etag}
        expected_range = f"bytes {start}-{stop}/{total}"
        length = stop - start + 1
        with request(session, "GET", url, policy=policy, headers=range_headers, stream=True) as part:
            part.raise_for_status()
            if (part.status_code != 206 or part.headers.get("ETag") != etag
                    or part.headers.get("Content-Range") != expected_range):
                raise ValueError("CDN 响应的文件版本或字节范围不一致")
            content = _read_bytes(part, length, cancelled)
            if len(content) != length:
                raise ValueError("CDN 返回的分段长度不足")
            return content

    with ThreadPoolExecutor(max_workers=6) as pool:
        return first + b"".join(pool.map(read_range, range(chunk_size, total, chunk_size)))


def describe_error(error: BaseException) -> str:
    """把底层异常转成能看懂的短语。"""
    text = str(error)
    if "NameResolutionError" in text or "getaddrinfo" in text:
        return "DNS 解析失败（域名可能已失效）"
    if "Timeout" in text or "timed out" in text:
        return "连接超时"
    if "Connection refused" in text:
        return "连接被拒绝"
    if "403" in text:
        return "被拒绝访问（403）"
    if "404" in text:
        return "页面不存在（404）"
    if "SSL" in text or "certificate" in text:
        return "证书校验失败"
    return text[:120] or type(error).__name__
