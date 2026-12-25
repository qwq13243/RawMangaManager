"""
OpenAI 客户端辅助函数

提供创建 OpenAI 客户端的工具函数，解决系统代理干扰本地服务访问的问题
"""
import logging
from ipaddress import ip_address
from typing import Optional
from urllib.parse import urlsplit


logger = logging.getLogger(__name__)


def is_local_service(base_url: Optional[str]) -> bool:
    """
    检测给定的 URL 是否为本地服务
    
    Args:
        base_url: 要检测的 URL
    
    Returns:
        bool: 如果是本地服务返回 True，否则返回 False
    """
    if not base_url:
        return False
    
    try:
        host = urlsplit(base_url).hostname or ""
        if host.rstrip(".").lower() == "localhost":
            return True
        address = ip_address(host)
        return address.is_loopback or address.is_unspecified
    except ValueError:
        return False


def create_openai_client(
    api_key: str,
    base_url: Optional[str] = None,
    timeout: float = 30.0,
    proxy: Optional[str] = None,
):
    """
    创建 OpenAI 客户端（支持自动绕过本地服务的代理，以及显式指定远程代理）
    """
    try:
        from openai import OpenAI
        import httpx
    except ImportError as exc:
        raise RuntimeError("该模型需要安装 openai 和 httpx，请安装 requirements.txt") from exc
    # B站 Index-Translate 公网接口需要官方客户端 UA，避免 OpenAI SDK 默认 UA 被返回 412
    extra_headers = {}
    if base_url and "index-translate.bilibili.com" in str(base_url).lower():
        extra_headers["User-Agent"] = "Index-Translate-Client/1.0"

    # 为本地服务创建无代理的 HTTP 客户端
    if is_local_service(base_url):
        logger.info(f"检测到本地服务 ({base_url})，禁用代理以避免连接失败")
        
        # 创建自定义 HTTP 客户端，使用 trust_env=False 禁用代理
        http_client = httpx.Client(
            timeout=timeout,
            trust_env=False,  # 关键：禁用代理（不从环境变量读取）
        )
        
        client = OpenAI(
            api_key=api_key,
            base_url=base_url,
            http_client=http_client,
            default_headers=extra_headers or None,
            max_retries=0,
        )
        
        logger.debug(f"已创建无代理 OpenAI 客户端: {base_url}")
    elif proxy and str(proxy).strip():
        proxy_url = str(proxy).strip()
        if "://" not in proxy_url:
            proxy_url = f"http://{proxy_url}"
        http_client = httpx.Client(
            timeout=timeout,
            proxy=proxy_url,
        )
        client = OpenAI(
            api_key=api_key,
            base_url=base_url,
            http_client=http_client,
            default_headers=extra_headers or None,
            max_retries=0,
        )
        logger.debug(f"已创建带代理 OpenAI 客户端: {base_url or '默认'} (proxy={proxy_url})")
    else:
        # 远程服务使用默认配置（会使用系统代理）；禁用 SDK 内置隐式重试，避免绕过 RPM 限流并叠加超时
        client = OpenAI(
            api_key=api_key,
            base_url=base_url,
            timeout=timeout,
            default_headers=extra_headers or None,
            max_retries=0,
        )
        logger.debug(f"已创建 OpenAI 客户端: {base_url or '默认'}")
    
    return client
