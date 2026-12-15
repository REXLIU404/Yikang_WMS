"""
认证相关 API 路由

该模块定义了用户认证相关的 API 路由。
主要功能：
1. POST /auth/login     用户登录（JWT 令牌生成）；待审批或停用的账号不能登录
2. POST /auth/register  公开注册：建出待审批（is_active=False）的 staff 账号并提醒管理员，
                        管理员审批（POST /users/{id}/approve）后才能登录
"""

import logging
from datetime import timedelta
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.orm import Session
from app.core.config import settings
from app.core.database import get_db
from app.core.security import create_user_token
from app.crud import user as user_crud
from app.schemas.user import Token, UserInDB, UserRegister
from app.services.account_service import create_account, notify_admins_of_registration

logger = logging.getLogger(__name__)

# 创建路由实例
router = APIRouter()

# 待审批和停用都是 is_active=False（没有单独的状态列），提示里两种情况都要说到
INACTIVE_LOGIN_DETAIL = "账号还没有通过管理员审批，或已被停用，请联系管理员"

@router.post("/login", response_model=Token)
def login(
    db: Session = Depends(get_db),
    form_data: OAuth2PasswordRequestForm = Depends()
):
    """
    用户登录接口
    
    通过用户名和密码进行身份验证，成功后返回 JWT 访问令牌。
    
    Args:
        db: 数据库会话依赖
        form_data: OAuth2 表单数据（包含用户名和密码）
        
    Returns:
        Token: 包含访问令牌和令牌类型的响应
        
    Raises:
        HTTPException: 认证失败时抛出 401 错误
    """
    user = user_crud.authenticate(
        db, username=form_data.username, password=form_data.password
    )
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    elif not user_crud.is_active(user):
        # 密码对了才走到这里：密码错一律是上面的 401，不透露账号在等审批
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=INACTIVE_LOGIN_DETAIL,
        )
    
    access_token_expires = timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    # 令牌认账号 id，不认用户名：用户名能改，改名后旧令牌不能"跟着名字走"
    access_token = create_user_token(user.id, expires_delta=access_token_expires)
    return {"access_token": access_token, "token_type": "bearer"}

@router.post("/register", response_model=UserInDB)
def register_user(
    *,
    db: Session = Depends(get_db),
    user_in: UserRegister
):
    """
    用户注册接口（公开）

    建出来的是待审批账号：角色固定为 staff（只读权限），is_active=False，
    管理员审批（POST /users/{id}/approve）之后才能登录，拒绝（POST /users/{id}/reject）则删除。
    没有单独的状态列：生产库只靠 create_all 建表、加不了列，待审批和停用共用 is_active=False。
    账号提交后提醒管理员审批；提醒发送失败只记日志，不影响注册结果。

    Args:
        db: 数据库会话依赖
        user_in: 用户注册数据

    Returns:
        UserInDB: 创建的用户信息（is_active 为 false）

    Raises:
        HTTPException: 用户名、邮箱或手机号已被使用时抛 400 错误
    """
    # 安全：UserRegister 本身没有 role 字段，客户端在请求体里自带 role=admin 会被忽略。
    # 管理员/经理账号由管理员建号（POST /users/）或审批时指定角色
    user = create_account(db, user_in, role="staff", is_active=False)
    # 先定下返回内容：发提醒出错回滚后，user 对象会过期
    result = UserInDB.model_validate(user)
    logger.info("新注册账号 %s 待审批", result.id)
    notify_admins_of_registration(db, result.id)
    return result
