"""Load local declarative plugins or explicitly trusted Python code."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
import tempfile
import uuid

from .registry import SourceAdapter, SourceSpec

_KEY = re.compile(r"[a-z][a-z0-9_]{0,47}")
_PLUGIN_LIMIT = 512 * 1024


def discover_plugins(folder):
    return [path for pattern in ("*.source.json", "*.py") for path in sorted(folder.glob(pattern))
            if path.is_file() and not path.is_symlink() and path.resolve().parent == folder]


class _PluginRegistration:
    def __init__(self, origin, path):
        self.origin = origin
        self.path = path
        self.adapter = None

    def register(self, spec, scraper, origin=None):
        if self.adapter is not None:
            raise ValueError("每个插件文件只能注册一个源站")
        if (not isinstance(spec, SourceSpec) or not _KEY.fullmatch(spec.key)
                or not isinstance(spec.label, str) or not spec.label.strip()
                or any(not isinstance(alias, str) or not alias.strip() for alias in spec.aliases)):
            raise ValueError("插件必须提供有效的 SourceSpec key、label 和别名")
        if spec.capabilities.host_pattern:
            re.compile(spec.capabilities.host_pattern)
        elif not spec.substring:
            raise ValueError("插件必须声明 URL 匹配规则")
        for method in ("search", "get_chapters", "get_chapters_and_cover",
                       "download_chapter_result", "download_manga_cover"):
            if not callable(getattr(scraper, method, None)):
                raise ValueError(f"插件缺少接口 {method}")
        self.adapter = SourceAdapter(spec, scraper, self.origin, str(self.path))
        return self.adapter


def load_plugin(path, raw=None):
    content = path.read_bytes() if raw is None else raw
    if len(content) > _PLUGIN_LIMIT:
        raise ValueError("插件超过文件大小限制")
    if path.name.endswith(".source.json"):
        from .generic_scraper import make_json_source
        spec, scraper = make_json_source(json.loads(content))
        return _PluginRegistration("json_plugin", path).register(spec, scraper)
    if path.suffix != ".py":
        raise ValueError("只支持 .source.json 和 .py 插件")
    name = "rmm_source_" + uuid.uuid4().hex
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        exec(compile(content, str(path), "exec"), module.__dict__)
        registrar = _PluginRegistration("py_plugin", path)
        hook = getattr(module, "register_source", None)
        if not callable(hook):
            raise ValueError("Python 插件没有 register_source(registry) 入口")
        hook(registrar)
        if registrar.adapter is None:
            raise ValueError("Python 插件没有注册源站")
        registrar.adapter.module_name = name
        return registrar.adapter
    except BaseException:
        sys.modules.pop(name, None)
        raise


def dispose_plugin(adapter):
    name = adapter.__dict__.get("module_name")
    if name:
        sys.modules.pop(name, None)


def install_plugin(registry, src_path, folder):
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / src_path.name
    if dest.exists() or dest.is_symlink():
        raise ValueError(f"插件文件已存在：{dest.name}")
    with src_path.open("rb") as handle:
        content = handle.read(_PLUGIN_LIMIT + 1)
    try:
        adapter = load_plugin(dest, content)
    except SystemExit as error:
        raise ValueError("插件加载时试图结束进程") from error
    try:
        registry._register_adapter(adapter)
    except ValueError:
        dispose_plugin(adapter)
        raise
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as handle:
            temp_path = type(dest)(handle.name)
            handle.write(content)
        os.replace(temp_path, dest)
    except OSError:
        registry._forget_plugin(adapter.key)
        raise
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    return adapter
