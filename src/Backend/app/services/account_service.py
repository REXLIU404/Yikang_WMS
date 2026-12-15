"""
账号创建、注册审批提醒与第一个管理员

公开注册（POST /auth/register）和管理员建号（POST /users/）共用这里的查重和建号逻辑；
公开注册成功后提醒管理员去审批，审批、拒绝之后把提醒标成已读（还有账号在等审批就再提醒一次）；
拒绝前先查账号有没有被业务表引用；scripts/create_admin.py 用 ensure_admin 建第一个管理员。
"""

import logging
from datetime import datetime, timezone

from fastapi import HTTPException, status
from pydantic import ValidationError
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.security import get_password_hash
from app.crud.notification import notification as notification_crud
from app.crud.user import user as user_crud
from app.models.activity_log import ActivityLog
from app.models.inventory import InventoryTransaction
from app.models.notification import Notification
from app.models.report import AIInsight, Report
from app.models.sales import SalesOrder
from app.models.user import User
from app.schemas.user import UserCreate, UserRegister

logger = logging.getLogger(__name__)

DUPLICATE_ON_COMMIT = "用户名、邮箱或手机号已被使用"
REGISTRATION_NOTICE_TITLE = "有新的注册申请待审批"
REGISTRATION_NOTICE_MESSAGE = "有用户提交了注册申请，请到「设置 → 用户管理」审批。"

# 指向 users.id 的外键列。通知的接收者（notifications.user_id）除外：账号自己的通知跟着账号一起删
USER_REFERENCE_COLUMNS = (
    ActivityLog.user_id,
    InventoryTransaction.user_id,
    SalesOrder.user_id,
    Report.user_id,
    AIInsight.user_id,
    AIInsight.handled_by,
    Notification.sender_id,
)


def create_account(db: Session, user_in: UserRegister, *, role: str, is_active: bool) -> User:
    """查重后建账号并提交；用户名、邮箱、手机号已被占用时抛 400。"""
    if user_crud.get_by_username(db, username=user_in.username):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="用户名已被使用")
    if user_crud.get_by_email(db, email=user_in.email):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="邮箱已被注册")
    if user_in.phone and user_crud.get_by_phone(db, phone=user_in.phone):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="手机号已被注册")

    # 只取注册字段：AdminUserCreate 自带的 role 由参数决定
    fields = user_in.model_dump(include=set(UserRegister.model_fields))
    try:
        return user_crud.create(db, obj_in=UserCreate(**fields, role=role), is_active=is_active)
    except IntegrityError as exc:
        # 两个请求同时用同一个用户名或邮箱：上面的查重都没查到，提交时才撞上唯一约束
        db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=DUPLICATE_ON_COMMIT) from exc


def notify_admins_of_registration(db: Session, user_id: int) -> None:
    """提醒启用中的管理员有新注册待审批。每个管理员最多一条未读提醒：
    一下子来很多注册也不刷屏，读过之后下一次注册再提醒。

    在账号提交之后调用。这一步出任何错都只记日志、回滚，不影响注册结果。
    """
    try:
        # 和 create_with_expiry、通知列表一样按 UTC 的无时区时间比较
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        admin_ids = [
            row.id
            for row in db.query(User.id)
            .filter(User.role == "admin", User.is_active.is_(True))
            .order_by(User.id)
        ]
        for admin_id in admin_ids:
            unread = (
                db.query(Notification.id)
                .filter(
                    Notification.user_id == admin_id,
                    Notification.notification_type == "approval",
                    Notification.reference_type == "user",
                    Notification.is_read.is_(False),
                    # 过期的提醒铃铛里已经看不到，不能拿它挡住新的提醒
                    Notification.expire_at > now,
                )
                .first()
            )
            if unread is None:
                notification_crud.create_with_expiry(
                    db,
                    user_id=admin_id,
                    title=REGISTRATION_NOTICE_TITLE,
                    message=REGISTRATION_NOTICE_MESSAGE,
                    notification_type="approval",
                    reference_id=user_id,
                    reference_type="user",
                )
    except Exception:
        logger.exception("给管理员发注册审批提醒失败（账号 %s 已创建）", user_id)
        try:
            db.rollback()
        except Exception:
            logger.exception("发注册审批提醒失败后回滚数据库会话失败")


def has_business_records(db: Session, user_id: int) -> bool:
    """账号是否被业务表引用（操作日志、库存流水、订单、报告、AI 洞察、发出的通知）。

    不能只靠数据库的外键：SQLite 从不开外键检查，删掉被引用的账号不会报错。
    """
    return any(
        db.query(column).filter(column == user_id).first() is not None for column in USER_REFERENCE_COLUMNS
    )


def pending_registration_filters() -> tuple:
    """"看起来是待审批的注册申请"的筛选条件：没启用、角色是 staff、没有头像（is_active、role 为 NULL 的
    也算：直接用 SQL 插的行没走 Python 侧的列默认值）。

    拒绝接口只删满足这些条件的行；审批、拒绝之后判断"还有没有账号在等审批"也用它，
    这样手工停用的 manager、有头像的老账号都不算待审批。
    """
    return (
        User.is_active.isnot(True),
        or_(User.role == "staff", User.role.is_(None)),
        User.avatar_url.is_(None),
    )


def mark_registration_notices_handled(db: Session, user_id: int) -> None:
    """审批或拒绝之后，把这个账号的"有新的注册申请待审批"提醒标成已读，再看还有没有账号在等审批。

    管理员在用户管理页审批完不点铃铛，提醒就一直未读；提醒按人去重（每人最多一条未读），
    这条不读，下一次注册就不再提醒。标成已读之后：
    - 还有看起来待审批的账号（见 pending_registration_filters）：再给每个启用的管理员提醒一次，
      指向其中最早的那个。两个人先后注册只有一条提醒，审批完第一个就把它标成已读、铃铛归零，
      另一个却还在等——不补这一条，剩下的申请就没人想起来。去重保证每人仍然只有一条未读。
    - 一个都没有了：把所有这类未读提醒一起标成已读，老提醒可能指向早就处理掉的账号
      （以前审批不标已读）。

    在审批、拒绝提交之后调用。这一步出任何错都只记日志、回滚，不影响审批结果。
    """
    try:
        unread = db.query(Notification).filter(
            Notification.notification_type == "approval",
            Notification.reference_type == "user",
            Notification.is_read.is_(False),
        )
        unread.filter(Notification.reference_id == user_id).update({"is_read": True}, synchronize_session=False)
        remaining = db.query(User.id).filter(*pending_registration_filters()).order_by(User.id).first()
        if remaining is None:
            unread.update({"is_read": True}, synchronize_session=False)
        db.commit()
        if remaining is not None:
            # 自己提交；出错也只记日志、回滚
            notify_admins_of_registration(db, remaining.id)
    except Exception:
        logger.exception("标记账号 %s 的注册审批提醒为已读失败", user_id)
        try:
            db.rollback()
        except Exception:
            logger.exception("标记注册审批提醒已读失败后回滚数据库会话失败")


def ensure_admin(db: Session, username: str, email: str, password: str, *, reset_password: bool = False) -> User:
    """建第一个管理员，或把已有账号提成管理员（scripts/create_admin.py 用）。

    新库里没有启用的管理员：公开注册只建待审批账号，审批又要管理员来做，没人能登录。
    用户名不存在：按注册规则校验后建一个直接启用的 admin（is_superuser=True）。
    用户名已存在：改成 admin 并启用，邮箱和 is_superuser 不动；密码只在 reset_password=True 时重置。
    输入不合格（用户名、邮箱、密码格式）或邮箱已被别的账号占用时抛 ValueError；
    错误信息只说哪一项不合格，不带输入值（密码不能出现在终端和日志里）。
    """
    try:
        pending = UserRegister(username=username, email=email, password=password)
    except ValidationError as exc:
        # ValidationError 虽然也是 ValueError，但它的字符串里带 input_value，会把密码打出来
        problems = "；".join(
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}" for error in exc.errors()
        )
        raise ValueError(problems) from exc

    user = user_crud.get_by_username(db, username=pending.username)
    if user is None:
        try:
            user = create_account(db, pending, role="admin", is_active=True)
        except HTTPException as exc:
            raise ValueError(exc.detail) from exc
        user.is_superuser = True  # type: ignore[assignment]
    else:
        user.role = "admin"  # type: ignore[assignment]
        user.is_active = True  # type: ignore[assignment]
        if reset_password:
            user.hashed_password = get_password_hash(pending.password)  # type: ignore[assignment]
    db.commit()
    db.refresh(user)
    return user
