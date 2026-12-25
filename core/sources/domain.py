"""域名解析器：把"站点后缀一直在换、老镜像把路径吞掉"这件事收口到一处。

旧实现写在 `KlMangaFastScraper` 里（40 个种子域名 + 类级缓存 + 冷却 + 探测循环），
探测最坏要发几十次请求，而且只有这一个源站用得上。这里把它抽成通用的 `DomainResolver`：

- 候选顺序：已确认域名 → 当前域名 → 种子（页面里带出来的）→ 历史见过 → 种子列表；
- 探测**短路**：第一个通过的候选就停（原来是每个候选都试）；
- 失败后进入**冷却期**，冷却期内不再探测（原来每次请求都可能再探一轮）；
- 全过程有计数与耗时统计（`stats()`），"最坏请求数"可被测试与验收直接断言。
"""
from __future__ import annotations

import logging
import re
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Callable, Iterable, List, Optional, Sequence, Tuple

logger = logging.getLogger("manga.sources.domain")


def normalize_domain(domain: str) -> str:
    """去掉协议 / www. / 路径 / 大小写，得到纯 host。"""
    if not domain:
        return ""
    text = str(domain).strip()
    if "://" in text:
        text = urllib.parse.urlparse(text).netloc or ""
    text = text.replace("https://", "").replace("http://", "").strip("/").lower()
    if text.startswith("www."):
        text = text[4:]
    return text.split("/")[0].split("?")[0]


def host_of(url: str) -> str:
    """从 URL 取 host（兼容没有协议的裸地址）。"""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urllib.parse.urlparse(raw if "://" in raw or raw.startswith("//") else f"https://{raw}")
    except ValueError:
        return ""
    return normalize_domain(parsed.netloc or parsed.path.split("/")[0])


@dataclass(frozen=True)
class DomainProbe:
    domain: str
    ok: bool = False
    resolved: str = ""          # 站点自己声明的域名（home_url）或最终跳转域名
    reason: str = ""
    elapsed: float = 0.0


@dataclass(frozen=True)
class DomainResolution:
    domain: str = ""
    reused: bool = False                    # 直接用缓存/冷却跳过，没有发探测请求
    probes: Tuple[DomainProbe, ...] = ()

    @property
    def ok(self) -> bool:
        return bool(self.domain)

    @property
    def attempts(self) -> int:
        return len(self.probes)

    @property
    def elapsed(self) -> float:
        return sum(probe.elapsed for probe in self.probes)


class DomainResolver:
    """带冷却与统计的域名探测（线程安全）。"""

    def __init__(self, *, host_pattern: str, seeds: Sequence[str] = (), label: str = "站点",
                 probe_limit: int = 16, cooldown: float = 180.0,
                 normalize: Callable[[str], str] = normalize_domain,
                 fetcher: Optional[Callable[[str], Tuple[str, str, str]]] = None,
                 validator: Optional[Callable[[str, str], str]] = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.host_pattern = host_pattern
        self.seeds = tuple(seeds or ())
        self.label = label
        self.probe_limit = max(1, int(probe_limit))
        self.cooldown = float(cooldown)
        self._normalize = normalize
        self._fetcher = fetcher
        self._validator = validator
        self._clock = clock
        self._lock = threading.RLock()
        self._probe_lock = threading.Lock()

        self.domain = ""
        self.preferred = ""
        self.ready = False
        self.known: List[str] = []
        self.last_probe_at = 0.0
        self.last_failed = False
        self.probes_total = 0
        self.last_round: DomainResolution = DomainResolution()

    # ---------- 基础 ----------
    def normalize(self, domain: str) -> str:
        return self._normalize(domain) if self._normalize else normalize_domain(domain)

    def is_host(self, host: str) -> bool:
        """这个 host 属于目标站点吗（域名白名单规则）。"""
        text = self.normalize(host)
        if not text or not self.host_pattern:
            return False
        return bool(re.fullmatch(self.host_pattern, text))

    def extract(self, url: str) -> str:
        host = self.normalize(host_of(url) or url)
        return host if self.is_host(host) else ""

    def remember(self, domain: str) -> bool:
        """记下一个可用域名（来自缓存/页面/成功探测）。"""
        normalized = self.normalize(domain)
        if not self.is_host(normalized):
            return False
        with self._lock:
            if normalized not in self.known:
                self.known.append(normalized)
            self.domain = normalized
            self.ready = True
            self.last_failed = False
        return True

    def remember_url(self, url: str) -> bool:
        return self.remember(self.extract(url))

    def update_seeds(self, seeds: Sequence[str], preferred: str = "") -> None:
        with self._lock:
            preferred = self.extract(preferred)
            ordered = tuple(dict.fromkeys(self.extract(item) for item in (preferred, *seeds, *self.seeds)))
            self.seeds = tuple(item for item in ordered if item)
            self.preferred = preferred

    def reset_cooldown(self) -> None:
        with self._lock:
            self.last_failed = False
            self.last_probe_at = 0.0

    # ---------- 候选 ----------
    def candidates(self, seed_host: str = "", current: str = "",
                   extra: Iterable[str] = ()) -> List[str]:
        with self._lock:
            pool = [self.preferred, self.domain, current, seed_host, *(extra or ()), *self.known, *self.seeds]
        ordered: List[str] = []
        seen = set()
        for item in pool:
            normalized = self.normalize(item)
            if not self.is_host(normalized) or normalized in seen:
                continue
            seen.add(normalized)
            ordered.append(normalized)
        return ordered

    # ---------- 探测 ----------
    def probe_one(self, domain: str) -> DomainProbe:
        """访问候选域根页面，判断它是不是目标站点。"""
        if self._fetcher is None:
            return DomainProbe(domain=domain, ok=False, reason="未配置探测请求")
        started = self._clock()
        try:
            final_url, text, error = self._fetcher(domain)
        except Exception as exc:      # noqa: BLE001  探测失败只是"这个候选不行"
            return DomainProbe(domain=domain, ok=False, reason=str(exc),
                               elapsed=self._clock() - started)
        with self._lock:
            self.probes_total += 1
        if error:
            return DomainProbe(domain=domain, ok=False, reason=error,
                               elapsed=self._clock() - started)
        final_host = host_of(final_url)
        if not self.is_host(final_host):
            return DomainProbe(domain=domain, ok=False,
                               reason=f"跳转到非 {self.label} 域名 {final_host or '未知'}",
                               elapsed=self._clock() - started)
        resolved = ""
        if self._validator is not None:
            resolved = self._validator(final_host, text or "") or ""
        else:
            resolved = final_host
        if not resolved:
            return DomainProbe(domain=domain, ok=False, reason=f"页面不是 {self.label}",
                               elapsed=self._clock() - started)
        return DomainProbe(domain=domain, ok=True, resolved=resolved,
                           elapsed=self._clock() - started)

    def resolve(self, seed_host: str = "", *, current: str = "",
                extra: Iterable[str] = (), force: bool = False,
                excluded: Iterable[str] = (), cancelled=None) -> DomainResolution:
        """确保有一个可用域名；有缓存就直接用（不发请求）。"""
        with self._probe_lock:
            with self._lock:
                excluded = set(excluded)
                if self.domain in excluded:
                    self.ready = False
                if self.domain and self.ready and not force:
                    return DomainResolution(domain=self.domain, reused=True)
                now = self._clock()
                if (not force) and self.last_failed and (now - self.last_probe_at) < self.cooldown:
                    return DomainResolution(reused=True)
                self.last_probe_at = now
            probes: List[DomainProbe] = []
            candidates = [domain for domain in self.candidates(seed_host, current, extra)
                          if domain not in excluded]
            for domain in candidates[:self.probe_limit]:
                if cancelled and cancelled():
                    return DomainResolution(probes=tuple(probes))
                probe = self.probe_one(domain)
                probes.append(probe)
                if probe.ok and probe.resolved not in excluded and self.remember(probe.resolved):
                    with self._lock:
                        self.last_round = DomainResolution(domain=probe.resolved, probes=tuple(probes))
                        return self.last_round
            with self._lock:
                self.last_failed = True
                self.ready = False
                self.last_round = DomainResolution(probes=tuple(probes))
            logger.warning("%s 域名探测失败（试了 %d 个候选）", self.label, len(probes))
            return self.last_round

    # ---------- 观测 ----------
    def stats(self) -> dict:
        with self._lock:
            return {"domain": self.domain, "ready": self.ready, "known": list(self.known),
                    "probes_total": self.probes_total,
                    "last_probe_at": self.last_probe_at,
                    "last_round_probes": self.last_round.attempts,
                    "last_round_seconds": round(self.last_round.elapsed, 3),
                    "cooldown_left": max(0.0, round(
                        self.cooldown - (self._clock() - self.last_probe_at), 1))
                    if self.last_failed else 0.0}
