"""Compatibility view of the live source registry."""
from collections.abc import Mapping

from core.sources import registry


class _Scrapers(Mapping):
    def __getitem__(self, key):
        adapter = registry.get(key)
        if adapter is None:
            raise KeyError(key)
        return adapter.scraper

    def __iter__(self):
        return iter(adapter.key for adapter in registry.all())

    def __len__(self):
        return len(registry.all())


SCRAPERS = _Scrapers()
