"""
用户 Pydantic 模型

该模块定义了与用户相关的 Pydantic 模型，用于数据验证和序列化。
主要包含：
1. UserBase - 用户基础模型
2. UserCreate - 创建用户模型
3. UserUpdate - 更新用户模型
4. UserInDB - 数据库用户模型
5. UserSettings - 用户设置模型
6. 登录和令牌相关模型
7. UserRegister / AdminUserCreate / UserApprove - 公开注册、管理员建号、审批注册
"""

import re
from pydantic import BaseModel, EmailStr, Field, TypeAdapter, ValidationError, field_validator
from typing import Literal, Optional, Dict, Any
from datetime import datetime

# 账号角色：admin > manager / tester > staff（权限依赖见 core/dependencies.py）
UserRole = Literal["staff", "manager", "tester", "admin"]

# 用户名只允许常见可见字符：零宽字符、方向控制符等看不见的字符
# 能注册出和 "admin" 长得一模一样的账号，用来冒充管理员
_USERNAME_PATTERN = re.compile(r"[A-Za-z0-9_.\-一-鿿]{3,50}")
USERNAME_RULE = "用户名只能包含字母、数字、汉字和 _ . -，长度 3-50"

# bcrypt 只使用密码的前 72 个字节，超出部分会被悄悄忽略
MAX_PASSWORD_BYTES = 72
PASSWORD_BYTES_RULE = "密码不能超过 72 个字节（约 72 个英文字符或 24 个汉字）"
# bcrypt 也不接受 NUL 字节：放过去的话哈希时抛异常，接口变成 500
PASSWORD_NUL_RULE = "密码不能包含空字符（\\0）"

_EMAIL = TypeAdapter(EmailStr)


def is_valid_username(value: str) -> bool:
    return _USERNAME_PATTERN.fullmatch(value) is not None


MAX_EMAIL_LENGTH = 100  # users.email 是 String(100)
EMAIL_RULE = "邮箱格式不正确，例如 name@example.com"


def normalize_email(value: str) -> str:
    """按注册时（EmailStr）的规则校验邮箱并返回规范化后的写法；不合法时抛 ValueError。

    长度按规范化之后、真正存进库的值算：NFC 会把一个字符展开成几个（U+FB2C → 3 个码位），
    只查输入长度的话，61 个字符的输入能存出 103 个字符，MySQL 严格模式下就是 500。
    """
    try:
        normalized = _EMAIL.validate_python(value)
    except ValidationError as exc:
        # EmailStr 的报错是英文句子（"value is not a valid email address: ..."），前端会原样显示：换成中文
        raise ValueError(EMAIL_RULE) from exc
    if len(normalized) > MAX_EMAIL_LENGTH:
        raise ValueError(f"邮箱规范化后超过 {MAX_EMAIL_LENGTH} 个字符")
    return normalized


def _check_password_bytes(value: Optional[str]) -> Optional[str]:
    """密码要能交给 bcrypt：不含 NUL，且不超过 72 个字节。"""
    if value is None:
        return value
    if "\x00" in value:
        raise ValueError(PASSWORD_NUL_RULE)
    if len(value.encode("utf-8")) > MAX_PASSWORD_BYTES:
        raise ValueError(PASSWORD_BYTES_RULE)
    return value


# 基础用户模型
class UserBase(BaseModel):
    """用户基础模型，包含所有用户共享的字段"""
    username: str
    email: str
    phone: Optional[str] = None
    full_name: Optional[str] = None

# 创建用户模型
class UserCreate(UserBase):
    """创建用户模型，包含创建用户时需要的字段"""
    password: str
    role: Optional[str] = "staff"  # 默认角色为 staff

    _password_bytes = field_validator("password")(_check_password_bytes)

# 公开注册模型（用于 POST /auth/register）
class UserRegister(BaseModel):
    """公开注册只接受这些字段并做格式校验；没有 role，请求体里带 role 会被忽略。

    长度上限与 users 表列宽一致（username/email/phone/full_name）。
    """
    username: str = Field(..., min_length=3, max_length=50)
    # 声明成 str 而不是 EmailStr：EmailStr 的报错是英文句子（"value is not a valid email address: ..."），
    # 前端会原样显示。校验和规范化仍然走 EmailStr 的规则（见 _email_format）
    email: str = Field(..., max_length=100)
    password: str = Field(..., min_length=8, description="密码 8 位以上、不超过 72 个字节")
    phone: Optional[str] = Field(None, max_length=20)
    full_name: Optional[str] = Field(None, max_length=100)

    _password_bytes = field_validator("password")(_check_password_bytes)

    @field_validator("username")
    @classmethod
    def _username_chars(cls, value: str) -> str:
        if not is_valid_username(value):
            raise ValueError(USERNAME_RULE)
        return value

    @field_validator("email")
    @classmethod
    def _email_format(cls, value: str) -> str:
        # normalize_email 的两种报错（格式、规范化后超长）都是中文，直接交给 pydantic 变成 422
        return normalize_email(value)

# 管理员建号模型（用于 POST /users/）
class AdminUserCreate(UserRegister):
    """校验规则和公开注册完全一样，另外可以指定角色。

    请求体里的 is_active、is_superuser 等多余字段会被忽略：管理员建的号总是直接启用。
    """
    role: UserRole = "staff"

# 审批注册模型（用于 POST /users/{id}/approve，请求体可以省略）
class UserApprove(BaseModel):
    """审批时可以顺便指定角色；不指定就保持原来的角色（公开注册的都是 staff）。"""
    role: Optional[UserRole] = None

# 更新用户模型
class UserUpdate(BaseModel):
    """更新用户模型，所有字段均为可选以支持部分更新"""
    username: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    full_name: Optional[str] = None
    password: Optional[str] = None
    role: Optional[str] = None
    is_active: Optional[bool] = None
    is_superuser: Optional[bool] = None

    _password_bytes = field_validator("password")(_check_password_bytes)

# 用户个人资料更新模型（用于 PUT /users/me）
class UserProfileUpdate(BaseModel):
    """用户个人资料更新模型 - 允许所有用户更新自己的信息

    前端保存时总会带上没改的用户名和邮箱，而规则收紧前注册的老账号，
    这两项可能不符合现在的规则。所以这里只限制长度（与 users 表列宽一致），
    格式只在"真的改了"时由接口校验（见 api/v1/users.py update_user_profile）。
    """
    username: Optional[str] = Field(None, max_length=50)
    email: Optional[str] = Field(None, max_length=100)
    phone: Optional[str] = Field(None, max_length=20)
    full_name: Optional[str] = Field(None, max_length=100)
    language: Optional[str] = Field(None, pattern="^(zh-CN|en-US)$")

# 数据库用户模型
class UserInDB(UserBase):
    """数据库用户模型，包含从数据库中获取的用户信息"""
    id: int
    role: str
    is_active: bool
    is_superuser: bool
    avatar_url: Optional[str] = None
    language: Optional[str] = "zh-CN"
    created_at: datetime
    updated_at: Optional[datetime] = None

    @field_validator("is_active", "is_superuser", mode="before")
    @classmethod
    def _null_means_false(cls, value: Any) -> Any:
        # 这两列的默认值在 Python 侧：直接用 SQL 插的行里是 NULL，严格的 bool 会让整个用户列表 500。
        # 没启用、不是超级用户就是 False（登录检查 is_active 也是这么算的）
        return False if value is None else value

    @field_validator("role", mode="before")
    @classmethod
    def _null_role_means_staff(cls, value: Any) -> Any:
        # role 的列默认值也在 Python 侧：直接用 SQL 插的行里是 NULL，严格的 str 同样会让用户列表、
        # 当前用户信息和审批的返回 500。按列默认值当作 staff（权限最低的角色）
        return "staff" if value is None else value

    class Config:
        from_attributes = True

# 用户密码更新模型
class UserPasswordUpdate(BaseModel):
    """用户密码更新模型"""
    current_password: str
    new_password: str = Field(..., min_length=8, description="新密码 8 位以上、不超过 72 个字节")

    _password_bytes = field_validator("new_password")(_check_password_bytes)

# 头像上传响应模型
class AvatarUploadResponse(BaseModel):
    """头像上传响应模型"""
    avatar_url: str

# 修改密码响应模型
class PasswordChangeResponse(BaseModel):
    """修改密码响应模型"""
    message: str
class UserSettings(BaseModel):
    """用户设置模型"""
    theme: str
    notification_settings: Dict[str, Any]
    notifications: Dict[str, Any]
    avatar_url: str
    ai_settings: Dict[str, Any]
class UserSettingsUpdate(BaseModel):
    """用户设置更新模型"""
    theme: str
    notification_settings: Optional[Dict[str, Any]] = None
    avatar_url: Optional[str] = None
    ai_seetings: Optional[Dict[str, Any]] = None

# 登录模型
class LoginRequest(BaseModel):
    """登录请求模型"""
    username: str
    password: str

# Token模型
class Token(BaseModel):
    """JWT 令牌模型"""
    access_token: str
    token_type: str

class TokenData(BaseModel):
    """令牌数据模型"""
    username: Optional[str] = None
