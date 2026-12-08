"""翻译服务商注册表：能力声明 + 默认地址 + adapter 工厂（UI 与后端共用同一份真源）。

新增一家服务商 = 新增一个 adapter 文件 + 在这里 `register(spec, factory)` 一行；
UI 的下拉框、地址决策、模型列表、健康检查全部自动跟上。

内置清单里 `openai_compatible=True` 的全部走同一个 `OpenAiCompatAdapter`
（siliconflow / deepseek / volcano / gemini / custom），只有协议不同的
（caiyun 的 /translator、sakura 的固定提示词、ollama 的 /api/chat）才各自一个 adapter。
"""
from __future__ import annotations

from typing import Callable, Dict, List, Optional

from .base import (ProviderAdapter, ProviderCapabilities, ProviderNotImplemented,
                   ProviderSpec, RequestContext)
from .adapters import (CaiyunAdapter, GeminiAdapter, IndexTranslateAdapter, OllamaAdapter,
                       OpenAiCompatAdapter, SakuraAdapter)

AdapterFactory = Callable[[ProviderSpec], ProviderAdapter]


class ProviderRegistry:
    """服务商注册表：spec（给 UI 看）+ factory（给后端用）。"""

    def __init__(self) -> None:
        self._specs: Dict[str, ProviderSpec] = {}
        self._factories: Dict[str, AdapterFactory] = {}
        self._order: List[str] = []

    # ---------- 注册与查询 ----------
    def register(self, spec: ProviderSpec, factory: Optional[AdapterFactory] = None) -> ProviderSpec:
        if spec.key not in self._specs:
            self._order.append(spec.key)
        self._specs[spec.key] = spec
        if factory is not None:
            self._factories[spec.key] = factory
        return spec

    def get(self, key: str) -> Optional[ProviderSpec]:
        return self._specs.get(str(key or "").strip())

    def factory_for(self, key: str) -> Optional[AdapterFactory]:
        return self._factories.get(str(key or "").strip())

    def create(self, key: str) -> Optional[ProviderAdapter]:
        """按 key 造一个 adapter；未注册或没实现时返回 None。"""
        spec = self.get(key)
        if spec is None:
            return None
        factory = self._factories.get(spec.key)
        if factory is None:
            return None
        return factory(spec)

    def all(self) -> List[ProviderSpec]:
        return [self._specs[key] for key in self._order]

    def keys(self) -> List[str]:
        return list(self._order)

    def keys_with(self, **capability_flags) -> List[str]:
        """按能力过滤（例如 `keys_with(base_url_from_settings=True)`）。"""
        result = []
        for key in self._order:
            caps = self._specs[key].capabilities
            if all(getattr(caps, name, None) == value for name, value in capability_flags.items()):
                result.append(key)
        return result

    def base_url_for(self, key: str, settings_base_url: str = "") -> str:
        spec = self.get(key)
        if spec is None:
            return settings_base_url or ""
        if spec.capabilities.base_url_from_settings:
            return settings_base_url or spec.default_base_url
        return spec.default_base_url or settings_base_url

    # ---------- 便捷入口（UI / 测试用） ----------
    def translate(self, key: str, request, ctx: Optional[RequestContext] = None) -> str:
        adapter = self.create(key)
        if adapter is None:
            spec = self.get(key)
            if spec is not None:
                raise ProviderNotImplemented(f"{spec.label} 尚未实现")
            raise ProviderNotImplemented(f"不支持的翻译提供商: {key}")
        return adapter.translate_text(request, ctx or RequestContext())


registry = ProviderRegistry()


def _register_builtin() -> None:
    registry.register(
        ProviderSpec(key="siliconflow", label="siliconflow",
                     default_base_url="https://api.siliconflow.cn/v1",
                     default_model="Qwen/Qwen2.5-7B-Instruct",
                     capabilities=ProviderCapabilities(supports_temperature=True)),
        factory=lambda spec: OpenAiCompatAdapter(spec, api_key_error="SiliconFlow需要API Key"))
    registry.register(
        ProviderSpec(key="deepseek", label="deepseek",
                     default_base_url="https://api.deepseek.com/v1",
                     default_model="deepseek-chat",
                     capabilities=ProviderCapabilities(supports_temperature=True)),
        factory=lambda spec: OpenAiCompatAdapter(spec, api_key_error="DeepSeek需要API Key"))
    registry.register(
        ProviderSpec(key="volcano", label="volcano",
                     default_base_url="https://ark.cn-beijing.volces.com/api/v3",
                     capabilities=ProviderCapabilities(supports_temperature=True)),
        factory=lambda spec: OpenAiCompatAdapter(spec, api_key_error="火山引擎需要 API Key"))
    registry.register(
        ProviderSpec(key="caiyun", label="caiyun",
                     default_base_url="http://api.interpreter.caiyunai.com/v1",
                     capabilities=ProviderCapabilities(openai_compatible=False, needs_prompt=False,
                                                       supports_model_list=False,
                                                       note="彩云小译：按语言对直接翻译，不需要模型名")),
        factory=CaiyunAdapter)
    registry.register(
        ProviderSpec(key="gemini", label="gemini",
                     default_base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
                     default_model="gemini-1.5-flash-latest",
                     capabilities=ProviderCapabilities(supports_temperature=True,
                                                       note="走 Google 的 OpenAI 兼容端点")),
        factory=lambda spec: GeminiAdapter(spec))
    registry.register(
        ProviderSpec(key="sakura", label="sakura",
                     default_base_url="http://localhost:8080/v1",
                     default_model="sakura-14b-qwen2.5-v1.0-iq4xs.gguf",
                     capabilities=ProviderCapabilities(needs_api_key=False, needs_prompt=False,
                                                       base_url_from_settings=True,
                                                       openai_compatible=False,
                                                       note="本地 Sakura 轻小说翻译模型，自带提示词")),
        factory=SakuraAdapter)
    registry.register(
        ProviderSpec(key="ollama", label="ollama",
                     default_base_url="http://localhost:11434/api",
                     capabilities=ProviderCapabilities(needs_api_key=False, needs_prompt=False,
                                                       base_url_from_settings=True,
                                                       openai_compatible=False,
                                                       note="本地 ollama，模型名填本地已拉取的模型")),
        factory=OllamaAdapter)
    registry.register(
        ProviderSpec(key="index_translate", label="index_translate（B站免费公网）",
                     default_base_url="https://index-translate.bilibili.com/v1",
                     default_model="Index-Translate-35B-A3B",
                     capabilities=ProviderCapabilities(needs_api_key=False,
                                                       supports_temperature=True,
                                                       translation_pairs=(("ja", "zh"), ("en", "zh"),
                                                                          ("ko", "zh")),
                                                       note="B站开源 Index-Translate 免费公网接口（无需 API Key）")),
        factory=IndexTranslateAdapter)
    registry.register(
        ProviderSpec(key="custom", label="custom（自定义 OpenAI 兼容服务）", default_base_url="",
                     capabilities=ProviderCapabilities(base_url_from_settings=True,
                                                       supports_temperature=True,
                                                       translation_pairs=(("ja", "zh"), ("en", "zh"),
                                                                          ("ko", "zh")))),
        factory=lambda spec: OpenAiCompatAdapter(
            spec, api_key_error="自定义 OpenAI 兼容服务需要 API Key",
            require_base_url_error="自定义 OpenAI 兼容服务需要 Base URL"))
    # 声明了但还没移植：注册进来（UI 能看到"未实现"），调用时抛 ProviderNotImplemented
    registry.register(
        ProviderSpec(key="baidu", label="baidu（未实现）",
                     capabilities=ProviderCapabilities(needs_prompt=False, openai_compatible=False,
                                                       supports_model_list=False,
                                                       note="百度翻译接口尚未移植")))
    registry.register(
        ProviderSpec(key="youdao", label="youdao（未实现）",
                     capabilities=ProviderCapabilities(needs_prompt=False, openai_compatible=False,
                                                       supports_model_list=False,
                                                       note="有道翻译接口尚未移植")))


_register_builtin()
