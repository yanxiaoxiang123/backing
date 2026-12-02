# -*- coding: utf-8 -*-
"""Agent 配置模块"""

from typing import Dict, Optional

from pydantic_settings import BaseSettings, SettingsConfigDict
from app.runtime_env import backend_env_file


class AgentSettings(BaseSettings):
    """Agent 相关配置"""

    # DeepSeek API 配置
    DEEPSEEK_API_KEY: Optional[str] = None
    DEEPSEEK_BASE_URL: str = "https://api.deepseek.com/v1"
    DEEPSEEK_MODEL: str = "deepseek-v4-flash"

    # Tavily 搜索配置
    TAVILY_API_KEY: Optional[str] = None

    # Agent 编排配置
    AGENT_ORCHESTRATOR_MODE: str = "standard"  # quick/standard/full/strategy
    AGENT_MAX_STEPS: int = 6
    AGENT_ORCHESTRATOR_TIMEOUT_S: int = 600

    # 记忆配置
    AGENT_MEMORY_ENABLED: bool = False

    # 风控配置
    AGENT_RISK_OVERRIDE: bool = True

    model_config = SettingsConfigDict(
        env_file=backend_env_file(),
        env_file_encoding="utf-8",
        extra="allow",
    )


agent_settings = AgentSettings()


def get_proxy_dict() -> Optional[Dict[str, str]]:
    """获取代理配置"""
    from app.config import settings

    if not getattr(settings, "USE_PROXY", False):
        return None

    proxy_host = getattr(settings, "PROXY_HOST", None)
    proxy_port = getattr(settings, "PROXY_PORT", None)
    if not proxy_host or not proxy_port:
        raise ValueError(
            "USE_PROXY is enabled but PROXY_HOST or PROXY_PORT is not set in configuration"
        )
    proxy_url = f"http://{proxy_host}:{proxy_port}"

    return {"http": proxy_url, "https": proxy_url}
