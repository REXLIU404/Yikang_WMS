"""
依赖注入模块

该模块定义了 FastAPI 的依赖项，用于处理认证和授权。
主要功能：
1. 获取当前认证用户
2. 获取当前活跃用户
3. 获取当前超级用户
"""

import logging

from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.core.security import user_id_from_access_token
from app.crud.user import CRUDUser, user as _user_crud
from app.models.user import User

user_crud: CRUDUser = _user_crud
logger = logging.getLogger(__name__)

# OAuth2 密码流，用于从请求中提取访问令牌
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/login")

# 管理员、仓库管理员、测试员：可以做管理类操作的角色
MANAGER_ROLES = ("admin", "manager", "tester")


def _credentials_exception() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _authenticate(db: Session, token: str) -> User:
    """按令牌里的账号 id 查出用户；令牌无效、账号不存在时抛 401。"""
    user_id = user_id_from_access_token(token)
    if user_id is None:
        raise _credentials_exception()
    user = user_crud.get(db, id=user_id)
    if user is None:
        raise _credentials_exception()
    return user


def _ensure_active(user: User) -> None:
    if not user_crud.is_active(user):
        raise HTTPException(status_code=400, detail="账号已被停用，请联系管理员")


def _ensure_manager_or_above(user: User) -> None:
    if user.role not in MANAGER_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="需要管理员、仓库管理员或测试员权限"
        )


def _release_connection(db: Session) -> None:
    """结束会话里的只读事务，把连接还回连接池（会话还能接着用，下次查库时再借）。"""
    try:
        db.rollback()
    except Exception:
        logger.exception("鉴权后回滚数据库会话失败")


def get_current_user(
    db: Session = Depends(get_db),
    token: str = Depends(oauth2_scheme)
):
    """
    获取当前认证用户

    普通 def：FastAPI 会放进线程池执行。查用户是同步查库，写成 async def 的话就在事件循环上跑，
    数据库慢、被锁或者连接池排队时，整个 worker 的所有请求都跟着停住。

    令牌认账号 id（见 core/security.py 的 ACCESS_TOKEN_VERSION），不认用户名。

    Args:
        db: 数据库会话依赖项
        token: JWT 访问令牌

    Returns:
        User: 当前认证用户对象

    Raises:
        HTTPException: 如果令牌无效或用户不存在
    """
    return _authenticate(db, token)


def get_current_active_user_id(
    db: Session = Depends(get_db),
    token: str = Depends(oauth2_scheme),
) -> int:
    """鉴权（已登录、账号可用）后返回用户 id，并马上把查用户时借的数据库连接还回连接池。

    给要等外部服务的接口用（Dify 回答、生成 SQL、OpenAI、嵌入接口，动辄几十秒）。
    用 get_current_active_user 的话，查用户借的连接要一直占到请求结束：十几个人同时用 AI，
    连接池（默认 5 + 10 条）就被占满，其他页面全都排队等连接。

    返回 id 而不是 User：回滚后 ORM 对象会过期，再读属性又要查库。
    查用户和回滚在同一个普通 def 里，FastAPI 一次放进线程池做完，不经过事件循环。
    """
    try:
        user = _authenticate(db, token)
        _ensure_active(user)
        return user.id
    finally:
        _release_connection(db)


def require_manager_or_above_id(
    db: Session = Depends(get_db),
    token: str = Depends(oauth2_scheme),
) -> int:
    """同 get_current_active_user_id，另外要求 admin / manager / tester 角色。"""
    try:
        user = _authenticate(db, token)
        _ensure_active(user)
        _ensure_manager_or_above(user)
        return user.id
    finally:
        _release_connection(db)


async def get_current_active_user(
    current_user: User = Depends(get_current_user)
):
    """
    获取当前活跃用户
    
    Args:
        current_user: 当前认证用户依赖项
        
    Returns:
        User: 当前活跃用户对象
        
    Raises:
        HTTPException: 如果用户不活跃
    """
    _ensure_active(current_user)
    return current_user

async def get_current_active_superuser(
    current_user: User = Depends(get_current_active_user)
) -> User:
    """
    获取当前超级用户

    Args:
        current_user: 当前活跃用户依赖项

    Returns:
        User: 当前超级用户对象

    Raises:
        HTTPException: 如果用户不是超级用户
    """
    if not user_crud.is_superuser(current_user):
        raise HTTPException(
            status_code=400, detail="The user doesn't have enough privileges"
        )
    return current_user

# 基于角色的权限控制依赖

async def require_admin(
    current_user: User = Depends(get_current_active_user)
) -> User:
    """
    要求管理员权限

    Args:
        current_user: 当前活跃用户依赖项

    Returns:
        User: 当前管理员用户对象

    Raises:
        HTTPException: 如果用户不是 admin 角色
    """
    if current_user.role != "admin":  # type: ignore[comparison-overlap]
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="需要管理员权限"
        )
    return current_user

async def require_manager_or_above(
    current_user: User = Depends(get_current_active_user)
) -> User:
    """
    要求管理员、仓库管理员或测试员权限

    Args:
        current_user: 当前活跃用户依赖项

    Returns:
        User: 当前用户对象

    Raises:
        HTTPException: 如果用户不是 admin、manager 或 tester 角色
    """
    _ensure_manager_or_above(current_user)
    return current_user

async def require_staff_or_above(
    current_user: User = Depends(get_current_active_user)
) -> User:
    """
    要求员工及以上权限（任何认证用户）

    Args:
        current_user: 当前活跃用户依赖项

    Returns:
        User: 当前用户对象

    Raises:
        HTTPException: 如果用户不是 admin、manager、tester 或 staff 角色
    """
    if current_user.role not in ["admin", "manager", "staff", "tester"]:  # type: ignore[comparison-overlap]
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="需要有效的用户角色"
        )
    return current_user
