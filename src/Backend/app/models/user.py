"""
用户数据模型

该模块定义了用户相关的 SQLAlchemy 数据模型。
主要包含：
1. User - 用户模型，包含基本信息和认证相关字段
"""

from sqlalchemy import Column, Integer, String, DateTime, Boolean
from sqlalchemy.sql import func
from app.core.database import Base

class User(Base):
    """
    用户模型

    用于存储用户的基本信息、认证信息和设置。
    角色: staff=员工(只读), manager=仓库管理员(管理订单库存), admin=系统管理员(完全访问)
    """

    __tablename__ = "users"
    # SQLite 默认把删掉的最大 id 再分给下一行：被拒绝（删除）账号的登录令牌认的是 id、24 小时内有效，
    # 下一个注册者拿到同一个 id 就能被那张旧令牌登录。AUTOINCREMENT 让删过的 id 不再分配。
    # MySQL 本来就不复用 id，这个参数对它没有影响。只在建表时生效：已有的 SQLite 开发库要删掉重建才带上
    __table_args__ = {"sqlite_autoincrement": True}

    id = Column(Integer, primary_key=True, index=True)
    username = Column(String(50), unique=True, index=True, nullable=False)
    email = Column(String(100), unique=True, index=True, nullable=False)
    phone = Column(String(20))
    full_name = Column(String(100))  # 全名
    hashed_password = Column(String(255), nullable=False)
    role = Column(String(20), default="staff")  # staff, manager, admin, tester
    avatar_url = Column(String(255))  # 用户头像URL
    language = Column(String(10), default="zh-CN")  # 用户界面语言
    is_active = Column(Boolean, default=True)
    is_superuser = Column(Boolean, default=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

