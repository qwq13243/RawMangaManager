"""Application-facing source health and plugin management."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from core.sources import registry
from core.sources.domain_sync import domain_sync


@dataclass(frozen=True)
class SourceStatusDTO:
    key: str
    label: str
    origin: str
    active_domain: str = ""
    seeds_count: int = 0
    signature: str = ""
    cooldown_left: float = 0
    latency_ms: int = 0
    status: str = "unknown"
    error: str = ""
    last_checked: str = ""


class SourceService:
    def __init__(self, source_registry=registry, sync_service=domain_sync):
        self.registry = source_registry
        self.sync_service = sync_service

    def _adapter(self, key):
        adapter = self.registry.get(key)
        if adapter is None:
            raise ValueError(f"找不到源站：{key}")
        return adapter

    @staticmethod
    def _status(adapter):
        resolver = getattr(adapter, "domain_resolver", None)
        base_domain = getattr(adapter, "base_domain", "")
        if resolver is None and hasattr(adapter.scraper, "last_check"):
            state, reason, stamp, latency = adapter.scraper.last_check
            return SourceStatusDTO(adapter.key, adapter.label, adapter.origin, base_domain,
                                   signature="公开搜索", status=state, error=reason,
                                   last_checked=stamp, latency_ms=latency)
        if resolver is None:
            return SourceStatusDTO(adapter.key, adapter.label, adapter.origin, base_domain, status="unsupported")
        stats = resolver.stats()
        status = ("cooldown" if stats["cooldown_left"] else "online" if stats["ready"]
                  else "error" if stats["last_round_probes"] else "unknown")
        probes = resolver.last_round.probes
        last = probes[-1] if probes else None
        stamp = datetime.fromtimestamp(stats["last_probe_at"]).isoformat(timespec="seconds") if stats["last_probe_at"] else ""
        return SourceStatusDTO(adapter.key, adapter.label, adapter.origin, base_domain, len(resolver.seeds),
                               getattr(adapter, "_SIGNATURE", ""), stats["cooldown_left"],
                               round(last.elapsed * 1000) if last else 0, status,
                               last.reason if last and not last.ok else "", stamp)

    def list_sources(self) -> list[SourceStatusDTO]:
        results = [self._status(adapter) for adapter in self.registry.all()]
        results.extend(SourceStatusDTO(filename, filename, "plugin_error", status="error", error=message)
                       for filename, message in self.registry.plugin_errors.copy().items())
        return results

    def probe_source(self, key, force=True, cancelled=None) -> SourceStatusDTO:
        adapter = self._adapter(key)
        resolver = getattr(adapter, "domain_resolver", None)
        if resolver is None and hasattr(adapter.scraper, "check"):
            adapter.scraper.check()
        if resolver is not None:
            result = resolver.resolve(current=getattr(adapter, "base_domain", ""),
                                      force=force, cancelled=cancelled)
            if result.ok:
                remember = getattr(adapter, "_remember_domain_from_url", None)
                if remember is not None:
                    remember(result.domain)
        return self._status(adapter)

    def probe_all_sources(self, cancelled=None) -> list[SourceStatusDTO]:
        results = []
        for adapter in self.registry.all():
            if cancelled and cancelled():
                break
            results.append(self.probe_source(adapter.key, cancelled=cancelled))
        return results

    def reset_source_cooldown(self, key):
        resolver = getattr(self._adapter(key), "domain_resolver", None)
        if resolver is not None:
            resolver.reset_cooldown()

    def sync_remote_domains(self, cancelled=None):
        return self.sync_service.sync_remote(cancelled=cancelled)

    def import_plugin(self, file_path):
        return self.registry.import_plugin_file(file_path)

    def remove_plugin(self, key):
        return self.registry.remove_plugin(key)

    def reload_plugins(self):
        self.registry.reload_plugins()
