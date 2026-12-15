"""
安全模块

该模块提供密码加密、验证和 JWT 令牌管理功能。
主要功能：
1. 密码哈希和验证
2. JWT 访问令牌的创建和管理
3. 使用 Passlib 进行安全的密码处理
"""

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional
from jose import JWTError, jwt
from passlib.context import CryptContext
from passlib.exc import UnknownHashError
from app.core.config import settings
import bcrypt  # type: ignore
from types import SimpleNamespace

logger = logging.getLogger(__name__)

# Temporary compatibility shim:
# passlib 1.x expects bcrypt.__about__.__version__, which was removed in bcrypt 4.3.
# Restore the attribute so passlib's backend loader doesn't raise AttributeError.
if not hasattr(bcrypt, "__about__"):  # pragma: no cover - safeguard for newer bcrypt
    bcrypt.__about__ = SimpleNamespace(__version__=getattr(bcrypt, "__version__", "0"))  # type: ignore[attr-defined]

# 密码加密上下文，使用 bcrypt 算法
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

def verify_password(plain_password: str, hashed_password: str) -> bool:
    """
    验证明文密码与哈希密码是否匹配
    
    Args:
        plain_password: 明文密码
        hashed_password: 哈希密码
        
    Returns:
        bool: 如果密码匹配返回 True，否则返回 False（包括无法比较的情况，不抛异常）
    """
    try:
        return pwd_context.verify(plain_password, hashed_password)
    except UnknownHashError:
        logger.warning("库里的密码哈希无法识别（数据可能损坏），按密码错误处理")
        return False
    except ValueError:
        # 登录表单里的密码可能含 NUL，bcrypt 拒绝比较：这只能是"密码不对"，不能变成 500
        return False

def get_password_hash(password: str) -> str:
    """
    获取密码的哈希值
    
    Args:
        password: 明文密码
        
    Returns:
        str: 密码的哈希值
    """
    return pwd_context.hash(password)

def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    """
    创建 JWT 访问令牌
    
    Args:
        data: 要编码到令牌中的数据
        expires_delta: 令牌过期时间增量
        
    Returns:
        str: JWT 访问令牌
    """
    to_encode = data.copy()
    now_utc = datetime.now(timezone.utc)
    if expires_delta:
        expire = now_utc + expires_delta
    else:
        expire = now_utc + timedelta(minutes=15)
    
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, settings.SECRET_KEY, algorithm=settings.ALGORITHM)
    return encoded_jwt


# 登录令牌格式的版本。第 2 版的 sub 是用户 id（第 1 版是用户名）：
# 用户名能改，按名字认人的话，改名后旧令牌会"跟着名字走"——谁后来用上这个名字，
# 谁就能被这张还没过期的令牌登录。旧版令牌一律当作无效，升级后每个人重新登录一次。
ACCESS_TOKEN_VERSION = 2


def create_user_token(user_id: int, expires_delta: Optional[timedelta] = None) -> str:
    """给某个账号签发登录令牌（认账号 id，不认用户名）。"""
    return create_access_token({"sub": str(user_id), "ver": ACCESS_TOKEN_VERSION}, expires_delta)


def user_id_from_token(payload: dict) -> Optional[int]:
    """从已验过签名的令牌内容里取出账号 id；旧版令牌或格式不对时返回 None。"""
    if payload.get("ver") != ACCESS_TOKEN_VERSION:
        return None
    sub = payload.get("sub")
    if not isinstance(sub, str) or not (0 < len(sub) <= 18) or not (sub.isascii() and sub.isdigit()):
        return None
    return int(sub)


def user_id_from_access_token(token: str) -> Optional[int]:
    """验签并解出令牌里的账号 id；令牌无效（签名不对、过期、旧版、格式错乱）时返回 None。

    令牌头在验签之前就要解析：嵌套上万层的 JSON 头会让解析器递归溢出（RecursionError），
    python-jose 只把 ValueError 转成 JWTError，这里一并当作无效令牌，否则接口返回 500。
    """
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
    except (JWTError, ValueError, RecursionError):
        return None
    return user_id_from_token(payload)
