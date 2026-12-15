"""RAG 配置读取：环境变量优先，其次是 .env（经由 app.core.config.settings）。

为什么不直接用 os.getenv？
    后端是用 pydantic-settings 读 `.env` 的，它**不会**把 .env 的内容写进
    os.environ。所以只用 os.getenv 的话，你在 .env 里写 RAG_EMBEDDING=openai
    是不生效的——这正是之前"切档位没反应"的原因。

为什么还保留 os.getenv？
    settings 是进程启动时创建的单例；测试或命令行里临时
    `RAG_EMBEDDING=tfidf pytest ...` 需要立刻生效，所以环境变量优先。
"""

from __future__ import annotations

import logging
import os
from typing import Any

logger = logging.getLogger(__name__)

OPENAI_DEFAULT_BASE_URL = "https://api.openai.com/v1"


def _clean(name: str, value: Any) -> Any:
    """字符串去掉首尾空白（密钥文件、Windows 换行常带着），空的当作没设；其他类型原样返回。

    以 # 开头的也当作没设：说明写在同一行（OPENAI_BASE_URL=   # 说明）时，systemd 的 EnvironmentFile
    和 python-dotenv 读到的值就是 "# 说明"，而这些配置的正常值不会以 # 开头。
    """
    if isinstance(value, str):
        value = value.strip()
        if value.startswith("#"):
            logger.warning("%s 的值以 # 开头（多半是写在同一行的说明），当作没配置；要用默认值请把这一行注释掉", name)
            return None
        return value or None
    return value


def rag_setting(name: str) -> Any:
    value = _clean(name, os.getenv(name))
    if value is not None:
        return value
    from app.core import config  # 延迟导入：纯算法部分（分词/向量/切块）不依赖应用配置

    value = _clean(name, getattr(config.settings, name, None))
    if value is None and name == "OPENAI_BASE_URL":
        # openai SDK 收到 base_url=None 会自己再读环境变量 OPENAI_BASE_URL，把上面当作没设的 "# 说明" 读回来：直接给官方地址
        return OPENAI_DEFAULT_BASE_URL
    return value
