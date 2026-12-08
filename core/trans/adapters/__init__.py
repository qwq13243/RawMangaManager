"""各服务商的请求实现（每个文件一个协议族）。

- `openai_compat.py`：OpenAI 兼容的 chat/completions（siliconflow / deepseek / volcano / custom）
- `gemini.py`：Google 的 OpenAI 兼容端点（请求体一致，但错误信息与模型名不同）
- `caiyun.py`：彩云小译 `/translator`
- `sakura.py`：本地 Sakura，固定系统提示词 + `/chat/completions`
- `ollama.py`：本地 ollama `/api/chat`
"""
from .caiyun import CaiyunAdapter
from .gemini import GeminiAdapter
from .index_translate import IndexTranslateAdapter
from .ollama import OllamaAdapter
from .openai_compat import OpenAiCompatAdapter
from .sakura import SakuraAdapter

__all__ = [
    "CaiyunAdapter",
    "GeminiAdapter",
    "IndexTranslateAdapter",
    "OllamaAdapter",
    "OpenAiCompatAdapter",
    "SakuraAdapter",
]
