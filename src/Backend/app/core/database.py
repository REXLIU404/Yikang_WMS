"""
数据库连接模块

该模块负责初始化和管理数据库连接。
主要功能：
1. 创建 SQLAlchemy 数据库引擎
2. 创建会话工厂
3. 提供数据库会话依赖项
"""

import logging

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker
from .config import settings

logger = logging.getLogger(__name__)

# 创建数据库引擎
engine = create_engine(
    settings.SQLALCHEMY_DATABASE_URL,
    pool_pre_ping=True,
    pool_recycle=300,
    echo=settings.SQL_ECHO  # 调试时在 .env 设 SQL_ECHO=true；默认关闭，避免日志里出现查询参数
)

# 创建会话工厂
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

# 创建基础类，用于定义模型
Base = declarative_base()

def get_db():
    """
    获取数据库会话依赖项
    
    Yields:
        Session: 数据库会话对象
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


USERS_AUTOINCREMENT_WARNING = (
    "SQLite 库里的 users 表没有 AUTOINCREMENT（这个库是在 User 加上 sqlite_autoincrement 之前建的，"
    "create_all 不会改已有的表）：被拒绝（删除）账号的 id 会再分给下一个注册者，"
    "那个账号的旧登录令牌（认 id、24 小时内有效）就能登进新账号。"
    "修复：删掉本地 SQLite 开发库重新建（例如重跑 scripts/seed_data.py），或者重建 users 表。"
)


def warn_if_sqlite_users_table_lacks_autoincrement(engine: Engine) -> bool:
    """SQLite 库的 users 表缺 AUTOINCREMENT 时记一条警告；返回是否警告了。

    只看 SQLite：MySQL 本来就不复用 id，不是 SQLite 就直接返回，连都不连。
    只是提醒，查不出来也不影响启动。
    """
    if engine.dialect.name != "sqlite":
        return False
    try:
        with engine.connect() as conn:
            ddl = conn.execute(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='users'")).scalar()
    except Exception:
        logger.exception("检查 users 表是否带 AUTOINCREMENT 失败")
        return False
    if ddl is None or "AUTOINCREMENT" in ddl.upper():
        return False
    logger.warning(USERS_AUTOINCREMENT_WARNING)
    return True
