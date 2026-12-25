"""Validated domain manifest, atomic last-known-good cache and session fallback."""
from __future__ import annotations

import json
import logging
import os
import re
import sys
import tempfile
import threading
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from .online_rules import validate_rules
from core.db import APP_ROOT, coerce_value
from core.db.settings import REMOTE_DOMAINS_DEFAULT_URL
from core.http import HttpPolicy, build_session, fetch_bytes

logger = logging.getLogger(__name__)
CACHE_PATH = APP_ROOT / "config" / "domains_cache.json"
MAX_MANIFEST_BYTES = 128 * 1024
DNS_NAME = re.compile(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,62}")


def parse_manifest(raw: bytes) -> dict:
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ValueError("域名表超出大小限制")
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("源站配置含重复字段")
        return obj
    try:
        doc = json.loads(raw, object_pairs_hook=unique)
    except RecursionError as exc:
        raise ValueError("源站配置嵌套过深") from exc
    if (not isinstance(doc, dict) or type(doc.get("schema_version")) is not int
            or doc["schema_version"] != 1 or not isinstance(doc.get("sources"), dict)
            or not doc["sources"]):
        raise ValueError("域名表应包含 schema_version: 1 和非空 sources 对象")
    for key, entry in doc["sources"].items():
        if not isinstance(entry, dict):
            raise ValueError(f"{key}: 无效的域名配置")
        seeds = entry.get("seeds")
        values = [entry.get(field) for field in ("active_domain", "host_pattern", "signature")]
        if (not all(isinstance(value, str) and 0 < len(value) <= 253 for value in values)
                or not isinstance(seeds, list) or not 1 <= len(seeds) <= 64
                or any(not isinstance(host, str) or not DNS_NAME.fullmatch(host)
                       for host in [values[0], *seeds])):
            raise ValueError(f"{key}: 域名表字段无效")
    if "rules_v1" in doc:
        validate_rules(doc["rules_v1"])
    return doc


@lru_cache(maxsize=1)
def bundled_manifest() -> dict:
    root = Path(getattr(sys, "_MEIPASS", APP_ROOT))
    return parse_manifest((root / "domains.json").read_bytes())


def source_http_policy(policy: HttpPolicy, *, probe=False) -> HttpPolicy:
    from core.database import db
    timeout = policy.timeout
    if not probe:
        read = max(1, min(300, coerce_value("timeout", db.get_setting("timeout", "60"))))
        # 仅收紧超时，不把图片下载原本较短的 20~25s 读超时拉长成 60s（否则单张慢图会拖垮并发与停止速度）
        eff_read = min(float(timeout[1]), float(read))
        timeout = (min(float(timeout[0]), eff_read), eff_read)
    return replace(policy, proxy=db.get_setting("http_proxy", "").strip(), timeout=timeout)


@dataclass(frozen=True)
class SyncResult:
    ok: bool
    updated: tuple[str, ...] = ()
    error: str = ""


class DomainSyncService:
    def __init__(self, cache_path=CACHE_PATH, source_registry=None, database=None):
        self.cache_path = Path(cache_path)
        self._registry = source_registry
        self._database = database
        self._lock = threading.RLock()
        self._fallback_attempted = False
        self._synced_this_session = False

    @property
    def database(self):
        if self._database is not None:
            return self._database
        from core.database import db
        return db

    @property
    def registry(self):
        if self._registry is not None:
            return self._registry
        from core.sources import registry
        return registry

    def auto_enabled(self) -> bool:
        return coerce_value("remote_domains_auto_sync",
                            self.database.get_setting("remote_domains_auto_sync", "1"))

    @staticmethod
    def _approved(doc):
        trusted = bundled_manifest()["sources"]
        approved = {}
        for key, entry in doc["sources"].items():
            if key not in trusted:
                continue
            baseline = trusted[key]
            pattern = baseline["host_pattern"]
            if (entry["host_pattern"] != pattern or entry["signature"] != baseline["signature"]
                    or not all(re.fullmatch(pattern, host)
                               for host in [entry["active_domain"], *entry["seeds"]])):
                raise ValueError(f"{key}: 不符合内置域名或站点签名约束")
            approved[key] = entry
        if not approved:
            raise ValueError("域名表没有可更新的内置源")
        return approved

    @staticmethod
    def _apply(sources, adapters, rules=None):
        updated = []
        for adapter in adapters:
            if adapter.key in sources and getattr(adapter, "origin", "builtin") == "builtin":
                entry = sources[adapter.key]
                adapter.apply_external_seeds(entry["active_domain"], entry["seeds"])
                updated.append(adapter.key)
            elif rules and adapter.key in rules and getattr(adapter, "origin", "builtin") == "builtin":
                adapter.scraper.rules = dict(rules[adapter.key])
                updated.append(adapter.key)
        return tuple(updated)

    def apply_cache(self, adapters) -> None:
        try:
            doc = parse_manifest(self.cache_path.read_bytes())
            self._apply(self._approved(doc), adapters, doc.get("rules_v1"))
        except FileNotFoundError:
            return
        except (ValueError, OSError) as error:
            logger.warning("忽略无效的本地域名缓存：%s", error)

    def _write_cache(self, doc):
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".part",
                                             dir=self.cache_path.parent, delete=False) as handle:
                tmp_path = Path(handle.name)
                json.dump(doc, handle, ensure_ascii=False, indent=2)
            os.replace(tmp_path, self.cache_path)
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

    def sync_remote(self, url=None, timeout=10, cancelled=None) -> SyncResult:
        with self._lock:
            try:
                endpoint = url if url is not None else self.database.get_setting(
                    "remote_domains_url", REMOTE_DOMAINS_DEFAULT_URL)
                parsed = urlsplit(endpoint.strip())
                if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
                    raise ValueError("远端域名表必须是无账号信息的 HTTPS URL")
                proxy = self.database.get_setting("http_proxy", "").strip()
                policy = HttpPolicy(timeout=(timeout, timeout), max_attempts=0,
                                    max_bytes=MAX_MANIFEST_BYTES, proxy=proxy)
                with build_session(policy=policy) as session:
                    raw, error = fetch_bytes(session, endpoint.strip(), policy=policy, cancelled=cancelled,
                                             allow_redirects=False)
                if raw is None:
                    raise ValueError(error or "没有收到域名表")
                if cancelled and cancelled():
                    return SyncResult(False, error="已取消")
                doc = parse_manifest(raw)
                approved = self._approved(doc)
                adapters = self.registry.all()
                prior = {}
                try:
                    cached = parse_manifest(self.cache_path.read_bytes())
                    prior = self._approved(cached)
                    if "rules_v1" not in doc and "rules_v1" in cached:
                        doc["rules_v1"] = cached["rules_v1"]
                except (OSError, ValueError):
                    pass
                self._write_cache({**doc, "sources": {**prior, **approved}})
                updated = self._apply(approved, adapters, doc.get("rules_v1"))
                self._synced_this_session = True
                return SyncResult(True, updated=updated)
            except (ValueError, OSError) as error:
                logger.warning("远端域名表同步失败：%s", error)
                return SyncResult(False, error=str(error))

    def sync_after_failure(self) -> SyncResult:
        with self._lock:
            if self._synced_this_session or self._fallback_attempted or not self.auto_enabled():
                return SyncResult(False, error="本次会话已尝试过失败兜底，或已关闭自动同步")
            self._fallback_attempted = True
            return self.sync_remote()


domain_sync = DomainSyncService()
