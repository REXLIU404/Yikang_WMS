"""
应用核心配置模块

该模块定义了应用的核心配置设置，使用 Pydantic 的 BaseSettings 来管理环境变量。
主要功能：
1. 管理数据库连接配置
2. 管理 JWT 认证配置
3. 管理 CORS 配置
4. 管理 AI 服务配置
5. 通过环境变量覆盖默认配置
"""

import logging
from typing import List, Optional

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)


class Settings(BaseSettings):
    """应用配置类"""

    # 数据库配置（必须通过 .env 或环境变量提供）
    DATABASE_URL: Optional[str] = Field(
        default=None,
        description="SQLAlchemy 连接字符串，需在 .env 中配置",
    )
    SQL_ECHO: bool = Field(
        default=False,
        description="是否打印每条 SQL（含参数），仅调试时开启",
    )

    # JWT配置（通过环境变量注入）
    SECRET_KEY: str = Field(
        default="",
        description="JWT 签名密钥，必须在 .env 或环境变量中配置",
    )
    ALGORITHM: str = Field(
        default="HS256",
        description="JWT 加密算法，可通过环境变量覆盖",
    )
    ACCESS_TOKEN_EXPIRE_MINUTES: int = Field(
        default=1440,
        description="访问令牌有效期（分钟），可通过环境变量覆盖",
    )

    # CORS配置（本地开发默认包含 5173 与 8080）
    BACKEND_CORS_ORIGINS: List[str] = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:8080",
        "http://127.0.0.1:8080",
    ]

    # AI服务配置
    OPENAI_API_KEY: Optional[str] = None
    OPENAI_BASE_URL: Optional[str] = Field(
        default=None,
        description="OpenAI 格式接口的地址；留空用官方地址，国内可指向兼容服务",
    )

    # RAG 配置（默认全离线：TF-IDF 检索 + 抽取式回答；详见 services/rag_service.py）
    RAG_EMBEDDING: str = Field(default="tfidf", description="tfidf | openai")
    RAG_EMBEDDING_MODEL: str = Field(default="text-embedding-3-small")
    RAG_GENERATE: str = Field(default="off", description="off | openai")
    RAG_CHAT_MODEL: str = Field(default="gpt-4o-mini")
    RAG_MIN_SCORE: Optional[float] = Field(
        default=None,
        description="检索相关度门槛(0~1)；留空则用嵌入器自带的默认值",
    )


    # Dify AI 配置
    DIFY_API_BASE: str = Field(
        default="http://localhost/v1",
        description="Dify API 基础 URL",
    )
    DIFY_API_KEY: Optional[str] = Field(
        default=None,
        description="Dify 应用 API Key",
    )
    DIFY_NL2SQL_API_KEY: Optional[str] = Field(
        default=None,
        description="可选的 Dify NL-to-SQL 专用应用 API Key；未配置时复用 DIFY_API_KEY",
    )

    @field_validator("OPENAI_API_KEY", "DIFY_API_KEY", "DIFY_NL2SQL_API_KEY", mode="before")
    @classmethod
    def _strip_api_key(cls, value):
        """密钥去掉两头的空白；空串当作没配置。

        .env、Docker/K8s 的密钥文件常带结尾换行或 \\r：原样放进 Authorization 头，httpx 拒绝发送，
        报错信息里还带着整个密钥。
        """
        if isinstance(value, str):
            return value.strip() or None
        return value

    @field_validator("RAG_MIN_SCORE", mode="before")
    @classmethod
    def _blank_min_score_is_unset(cls, value):
        """RAG_MIN_SCORE= 留空（或只有空白）当作没配置，用嵌入器自带的门槛。

        空串转 float 会失败：settings 在导入时创建，一报错后端就起不来。
        以 # 开头的值也当作没配置：说明写在同一行（RAG_MIN_SCORE=   # 说明）时，python-dotenv 和 systemd 的
        EnvironmentFile 读到的值就是 "# 说明"，而数字不会以 # 开头。
        """
        if isinstance(value, str):
            if not value.strip():
                return None
            if value.strip().startswith("#"):
                logger.warning("RAG_MIN_SCORE 的值以 # 开头（多半是写在同一行的说明），当作没配置；要用默认门槛请把这一行注释掉")
                return None
        return value

    @property
    def SQLALCHEMY_DATABASE_URL(self) -> str:
        """返回数据库URL"""
        if not self.DATABASE_URL:
            raise RuntimeError(
                "DATABASE_URL 未配置，请在 .env 中设置数据库连接字符串。"
            )
        return self.DATABASE_URL

    @model_validator(mode="after")
    def _ensure_required_fields(self):
        """确保关键配置已注入"""
        missing = []
        if not self.DATABASE_URL:
            missing.append("DATABASE_URL")
        if not self.SECRET_KEY:
            missing.append("SECRET_KEY")
        if missing:
            raise ValueError(
                f"缺少必要配置: {', '.join(missing)}，请在 .env 或环境变量中设置。"
            )
        return self

    model_config = SettingsConfigDict(
        case_sensitive=True,
        env_file=".env",#生产环境要改成.env.production
        extra="ignore"  # 忽略.env文件中的额外变量
    )


# 创建全局配置实例
settings = Settings()
