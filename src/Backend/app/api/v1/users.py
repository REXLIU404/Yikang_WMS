"""
用户相关 API 路由

该模块定义了用户管理相关的 API 路由。
主要功能：
1. 账号管理（仅管理员）：
   - GET  /users/                    用户列表，按 id 升序；?is_active=false 即待审批列表
   - POST /users/                    管理员建号（直接启用，可指定角色）
   - POST /users/{user_id}/approve   审批通过注册申请（可顺便指定角色）
   - POST /users/{user_id}/reject    拒绝注册申请（删除待审批账号）
   待审批和停用共用 is_active=False：没有状态列（生产库只靠 create_all 建表，加不了列）
2. 获取当前用户信息
3. 更新用户个人资料
4. 上传用户头像
5. 修改密码
"""

from typing import Any, BinaryIO, Dict, List, Optional, cast
import logging
import os
import re
import threading
import uuid
from pathlib import Path
from io import BytesIO
from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile, File, status, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError
from PIL import Image
from app.core.database import get_db
from app.crud.user import CRUDUser, user as _user_crud
from app.schemas.user import (
    USERNAME_RULE,
    AdminUserCreate,
    UserApprove,
    UserInDB,
    UserPasswordUpdate,
    UserProfileUpdate,
    UserUpdate,
    AvatarUploadResponse,
    PasswordChangeResponse,
    is_valid_username,
    normalize_email,
)
from app.core.security import verify_password, get_password_hash
# 依赖项导入
from app.api.deps import get_current_active_user, require_admin
from app.models.notification import Notification
from app.models.user import User
from app.services.account_service import (
    create_account,
    has_business_records,
    mark_registration_notices_handled,
    pending_registration_filters,
)

user_crud: CRUDUser = _user_crud
logger = logging.getLogger(__name__)

# 创建路由实例
router = APIRouter()

AVATAR_DIR = Path(__file__).parent.parent.parent / "static" / "avatars"
AVATAR_URL_PREFIX = "/static/avatars/"
AVATAR_SIZE = (200, 200)
# 只解码这三种格式（Pillow 默认认几十种，content_type 又是客户端随便填的）
AVATAR_FORMATS = ("JPEG", "PNG", "WEBP")
# 几十 KB 的 PNG 就能解出上亿像素：在解码前按文件头里的尺寸拦下。
# 宽和高要分别限制，只限宽 × 高不够：1 × 1600 万的细长图像素数不超，缩放时 Pillow 却要先
# 生成 200 × 1600 万的中间图（十几 GB）。每边不超过 4096，中间图最多 200 × 4096
AVATAR_MAX_SIDE = 4096
# WEBP 要经过 libwebp 的动画解码器，同样尺寸占的内存是 PNG 的两三倍（4096×4096 要 300 多 MB），
# 每边只给 2048（约 80 MB）。JPEG 靠 draft 按比例缩小解码，PNG 4096×4096 约 130 MB
AVATAR_MAX_SIDE_BY_FORMAT = {"WEBP": 2048}


def _pixels_rule(limit: int) -> str:
    return f"图片尺寸太大：宽和高都不能超过 {limit} 像素"


AVATAR_PIXELS_RULE = _pixels_rule(AVATAR_MAX_SIDE)
# 像素数限得住内存，限不住渐进式 JPEG 的解码时间：每个扫描段都要把整张图的系数过一遍，
# 2 MB 里能塞几万个扫描段，一张 4096×4096 的图就能让一个线程算上一分钟。
# 正常的渐进式 JPEG 只有 10 个左右扫描段（EXIF 里的缩略图也算在内也远到不了 64）
AVATAR_MAX_JPEG_SCANS = 64
# 扫描段起始标记（SOS）。熵编码数据里的 0xFF 后面只会跟 0x00 或复位标记，不会出现这两个字节
_JPEG_SOS = b"\xff\xda"
# 只解码基线（SOF0）、扩展顺序（SOF1）、渐进式（SOF2）三种 DCT JPEG。
# 无损 JPEG（SOF3）在 draft 按比例缩小解码时，libjpeg 不缩放、照样输出整行，Pillow 的缓冲区
# 却是按缩小后的宽度分配的：堆被写坏，worker 随后崩溃（返回 400 也挡不住）。
# 算术编码、分层模式手机和相机都不会生成，一并拒绝
_JPEG_ALLOWED_FRAMES = frozenset({0xC0, 0xC1, 0xC2})
# 所有帧头标记（SOFn），外加 Pillow 也当帧头读的 DHP
_JPEG_FRAME_MARKERS = frozenset(
    {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF, 0xDE}
)
# 帧头之前可以出现、libjpeg 按段长度读过去的标记：DHT、DAC、DQT、DNL、DRI、APP0–15、COM
_JPEG_SKIPPED_SEGMENTS = frozenset({0xC4, 0xCC, 0xDB, 0xDC, 0xDD, 0xFE, *range(0xE0, 0xF0)})
# 没有长度字段的标记：复位标记 RST0–7 和 TEM
_JPEG_STANDALONE_MARKERS = frozenset({0x01, *range(0xD0, 0xD8)})
AVATAR_JPEG_TYPE_RULE = "不支持这种 JPEG 编码（只支持普通的基线和渐进式 JPEG），请另存为普通 JPG 或 PNG 后再上传"
AVATAR_CORRUPTED = "图片内容已损坏，无法读取"
# 同时解码的头像数。解码一张 4096×4096 的 PNG 要 100 多 MB 内存，线程池默认 40 个线程，
# 不限的话几十个并发上传就能把小服务器的内存吃光。正常换头像解码只要零点几秒，排队几乎感觉不到
AVATAR_DECODE_CONCURRENCY = 2
AVATAR_DECODE_WAIT_SECONDS = 30
_avatar_decode_slots = threading.BoundedSemaphore(AVATAR_DECODE_CONCURRENCY)


class AvatarRejected(ValueError):
    """上传的头像本身不合格（格式不支持、像素太多、内容损坏），对应 400。"""


def _jpeg_frame_markers(data: bytes) -> Optional[List[int]]:
    """按 libjpeg 读文件头的方式走到第一个扫描段（SOS），返回途中遇到的帧头（SOF）标记。

    libjpeg 只认第一个 SOS 之前的帧头，所以只看这一段。各段按长度字段跳过：APP、注释里
    出现帧头字节不算数，也藏不住真正的帧头。结构对不上（重复的 SOI、段长度越界、
    libjpeg 不认识的标记、没走到 SOS）时返回 None。
    """
    if data[:2] != b"\xff\xd8":
        return None
    frames: List[int] = []
    pos, end = 2, len(data)
    while pos < end:
        # 和 libjpeg 一样容忍标记之间的杂字节和填充用的 0xFF
        if data[pos] != 0xFF:
            pos += 1
            continue
        while pos < end and data[pos] == 0xFF:
            pos += 1
        if pos >= end:
            return None
        marker = data[pos]
        pos += 1
        if marker == 0x00 or marker in _JPEG_STANDALONE_MARKERS:  # FF00 是转义字节，不是标记
            continue
        if marker == 0xDA:
            return frames
        if marker in _JPEG_FRAME_MARKERS:
            frames.append(marker)
        elif marker not in _JPEG_SKIPPED_SEGMENTS:
            return None  # 重复的 SOI、扫描段之前的 EOI、DHP 以外的保留标记：libjpeg 都直接报错
        length = int.from_bytes(data[pos:pos + 2], "big")
        if length < 2 or pos + length > end:
            return None
        pos += length
    return None


def _save_avatar(source: BinaryIO, target: Path) -> None:
    """解码、缩放成 200×200 并存成 JPEG。CPU 密集：不能在事件循环线程上调用。"""
    data = source.read()  # 上传接口已限制在 2 MB 以内
    try:
        image = Image.open(BytesIO(data), formats=AVATAR_FORMATS)
    except Image.DecompressionBombError as exc:
        raise AvatarRejected(AVATAR_PIXELS_RULE) from exc
    except Exception as exc:
        raise AvatarRejected("仅支持 JPG、PNG、WEBP 格式的图片") from exc

    with image:
        # Image.open 只读了文件头，像素还没解码
        max_side = AVATAR_MAX_SIDE_BY_FORMAT.get(image.format or "", AVATAR_MAX_SIDE)
        if max(image.size) > max_side:
            raise AvatarRejected(_pixels_rule(max_side))
        # MPO 是 Pillow 从 JPEG 升级来的（多帧 JPEG），只解码第一帧，也就是文件开头那张
        if image.format in ("JPEG", "MPO"):
            if data.count(_JPEG_SOS) > AVATAR_MAX_JPEG_SCANS:
                raise AvatarRejected(
                    f"JPEG 的扫描段太多（超过 {AVATAR_MAX_JPEG_SCANS} 个），请另存为普通 JPG 或 PNG 后再上传"
                )
            frames = _jpeg_frame_markers(data)
            if frames is None:
                raise AvatarRejected(AVATAR_CORRUPTED)
            if len(frames) != 1 or frames[0] not in _JPEG_ALLOWED_FRAMES:
                raise AvatarRejected(AVATAR_JPEG_TYPE_RULE)
        try:
            # 只对上面放行的 DCT JPEG 生效：直接按缩小的比例解码，省内存和 CPU
            image.draft("RGB", AVATAR_SIZE)
            avatar = image.convert("RGB").resize(AVATAR_SIZE, Image.Resampling.LANCZOS)
        except Exception as exc:  # 截断、损坏的文件到真正解码时才会报错
            raise AvatarRejected(AVATAR_CORRUPTED) from exc
    avatar.save(target, "JPEG", quality=90)


def _owned_avatar_path(user_id: int, avatar_url: Optional[str]) -> Optional[Path]:
    """avatar_url 指向这个用户自己上传的头像时返回文件路径，否则返回 None。

    文件名必须是上传时生成的 {user_id}_{8位hex}.jpg：不能顺着别的值去删 static 里的其他文件。
    """
    if not avatar_url or not avatar_url.startswith(AVATAR_URL_PREFIX):
        return None
    filename = avatar_url[len(AVATAR_URL_PREFIX):]
    if not re.fullmatch(rf"{user_id}_[0-9a-f]{{8}}\.jpg", filename):
        return None
    return AVATAR_DIR / filename


def _remove_file(path: Optional[Path]) -> None:
    """删旧头像失败只会留下一个孤儿文件，不影响这次请求。"""
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.warning("删除头像文件失败: %s", path, exc_info=True)

@router.get("/", response_model=List[UserInDB])
def read_users(
    db: Session = Depends(get_db),
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=1000),
    is_active: Optional[bool] = None,
    _admin: User = Depends(require_admin),
) -> Any:
    """
    获取用户列表（分页，按 id 升序）

    需要管理员权限：该接口会返回所有用户的邮箱、手机号、角色等敏感信息，
    必须限制为 admin 才能访问。

    Args:
        db: 数据库会话依赖
        skip: 跳过的记录数（≥ 0）
        limit: 返回的记录数限制（1–1000：负数在 MySQL 上是语法错误，太大会把整张表倒出来）
        is_active: 只看启用（true）或未启用（false）的账号；false 就是待审批列表

    Returns:
        List[UserInDB]: 用户列表
    """
    query = db.query(User)
    if is_active is True:
        query = query.filter(User.is_active.is_(True))
    elif is_active is False:
        # NULL 也算未启用：直接用 SQL 插的行没走 Python 侧的列默认值，不能让它在两个筛选里都看不见
        query = query.filter(User.is_active.isnot(True))
    # 分页要有固定顺序，否则翻页时可能重复或漏掉
    return query.order_by(User.id).offset(skip).limit(limit).all()


@router.post("/", response_model=UserInDB, status_code=status.HTTP_201_CREATED)
def create_user(
    *,
    db: Session = Depends(get_db),
    user_in: AdminUserCreate,
    admin: User = Depends(require_admin),
) -> Any:
    """
    管理员建号

    校验规则和公开注册完全一样，可以指定角色（默认 staff）。建出来的账号直接启用、马上能登录；
    请求体里的 is_active、is_superuser 会被忽略。用户名、邮箱或手机号已被使用时返回 400。
    """
    admin_id = admin.id
    user = create_account(db, user_in, role=user_in.role, is_active=True)
    logger.info("管理员 %s 创建了账号 %s（角色 %s）", admin_id, user.id, user.role)
    return user


def _lock_user(db: Session, user_id: int) -> User:
    """取出账号并锁住这一行（MySQL 上锁到提交，SQLite 忽略）：同一个账号的审批和拒绝不会交错。"""
    user = db.query(User).filter(User.id == user_id).with_for_update().first()
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在")
    return user


@router.post("/{user_id}/approve", response_model=UserInDB)
def approve_user(
    user_id: int,
    approval: Optional[UserApprove] = None,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
) -> Any:
    """
    审批通过注册申请：启用账号，请求体里给了 role 就同时改角色（请求体可以省略）。

    待审批和停用分不开（都是 is_active=False），所以这里也能重新启用手工停用的账号；
    已经启用的账号返回 409。
    """
    admin_id = admin.id
    user = _lock_user(db, user_id)
    if user_crud.is_active(user):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="该账号已经启用，不需要审批")
    user.is_active = True  # type: ignore[assignment]
    if user.role is None:
        # 直接用 SQL 插的行 role 可能是 NULL（列默认值在 Python 侧）：按列默认值补成 staff 一起提交，
        # 否则 is_active=True 提交了，下面按 UserInDB 生成返回时却因为 role 不是 str 而 500
        user.role = "staff"  # type: ignore[assignment]
    if approval is not None and approval.role is not None:
        user.role = approval.role  # type: ignore[assignment]
    try:
        db.commit()
    except StaleDataError as exc:
        # 读到行之后、提交之前被别的请求（拒绝）删掉了：SQLite 上 with_for_update 不加锁，
        # UPDATE 匹配 0 行。按"用户不存在"处理，而不是 500
        db.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在") from exc
    db.refresh(user)
    # 先定下返回内容：标提醒已读会再提交一次（出错则回滚），user 对象随之过期
    result = UserInDB.model_validate(user)
    logger.info("管理员 %s 审批通过了账号 %s（角色 %s）", admin_id, user_id, result.role)
    mark_registration_notices_handled(db, user_id)
    return result


@router.post("/{user_id}/reject", status_code=status.HTTP_204_NO_CONTENT, response_class=Response)
def reject_user(
    user_id: int,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
) -> Response:
    """
    拒绝注册申请：删除这个待审批账号，用户名和邮箱随即空出来，可以重新注册。

    只删真正的注册申请，其余一律 409、账号原样保留：已经启用的账号；角色不是 staff 的
    （公开注册只建 staff，管理员建的号都是启用的）；有头像的（头像只有登录后才能上传，
    说明是手工停用的老账号）；被业务表引用的。引用要在删之前自己查：SQLite 从不开外键检查，
    MySQL 的外键只是最后一道防线（撞上时同样回滚并返回 409）。

    删除是条件式的（只删此刻仍满足上面条件的行）：SQLite 上 with_for_update 不加锁，读到行之后
    这个账号可能已经被另一个请求审批通过，不能把一个刚启用的账号删掉。
    """
    admin_id = admin.id
    user = _lock_user(db, user_id)
    if user_crud.is_active(user):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="只能拒绝待审批的账号")
    # role 为 NULL 的行（直接用 SQL 插的）按列默认值当作 staff，和用户列表、审批一致
    if (user.role or "staff") != "staff":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="该账号不是待审批的注册申请（角色不是员工），不能删除"
        )
    if user.avatar_url:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="该账号曾登录使用过，不是待审批的注册申请，不能删除"
        )
    if has_business_records(db, user_id):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="该账号已有业务记录，不能删除")
    # 走到这里 avatar_url 一定是空的；防御性地算一下，上面的检查以后放宽时头像文件也不会留成孤儿
    avatar_path = _owned_avatar_path(user_id, user.avatar_url)
    try:
        # 账号自己的通知跟着删（库里的外键本来就是 CASCADE）。不先删的话 ORM 会把它们的
        # user_id 改成 NULL，撞上 NOT NULL，被误报成"已有业务记录"
        db.query(Notification).filter(Notification.user_id == user_id).delete(synchronize_session=False)
        # 只删此刻仍是待审批注册申请的行：匹配 0 行说明读到行之后被别的请求处理掉了（审批通过或删除）
        deleted = (
            db.query(User)
            .filter(User.id == user_id, *pending_registration_filters())
            .delete(synchronize_session=False)
        )
        if deleted == 0:
            db.rollback()
            if db.query(User.id).filter(User.id == user_id).first() is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在")
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="只能拒绝待审批的账号")
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="该账号已有业务记录，不能删除") from exc
    _remove_file(avatar_path)
    logger.info("管理员 %s 拒绝并删除了待审批账号 %s", admin_id, user_id)
    mark_registration_notices_handled(db, user_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)

@router.get("/me", response_model=UserInDB)
def read_user_me(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
) -> Any:
    """
    获取当前用户信息
    
    Args:
        db: 数据库会话依赖
        current_user: 当前认证用户依赖
        
    Returns:
        UserInDB: 当前用户信息
    """
    return current_user

@router.put("/me", response_model=UserInDB)
def update_user_profile(
    *,
    db: Session = Depends(get_db),
    profile_data: UserProfileUpdate,
    current_user: User = Depends(get_current_active_user)
) -> Any:
    """
    更新当前用户个人资料

    允许所有用户更新自己的基本信息，包括：
    - username (用户名)
    - email (邮箱)
    - phone (电话)
    - full_name (全名)
    - language (界面语言)

    注意：不能修改 role, is_superuser, is_active 等权限相关字段
    """
    # 用户名、邮箱只在"真的改了"时按注册规则校验：
    # 规则出台前注册的老账号原样带回旧值时，照常能保存资料。
    # 查重时排除自己：MySQL 默认排序规则不分大小写，只改大小写时会查到自己这一行。
    if profile_data.username is not None and profile_data.username != current_user.username:
        if not is_valid_username(profile_data.username):
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=USERNAME_RULE)
        existing_user = user_crud.get_by_username(db, username=profile_data.username)
        if existing_user and existing_user.id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"用户名 '{profile_data.username}' 已被使用"
            )
        current_user.username = profile_data.username  # type: ignore[assignment]

    if profile_data.email is not None and profile_data.email != current_user.email:
        try:
            new_email = normalize_email(profile_data.email)
        except ValueError as exc:
            # normalize_email 的报错已经是给人看的中文（格式不对 / 规范化后超长）
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
        existing_user = user_crud.get_by_email(db, email=new_email)
        if existing_user and existing_user.id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"邮箱 '{new_email}' 已被使用"
            )
        current_user.email = new_email  # type: ignore[assignment]

    # 更新其他字段
    if profile_data.phone is not None:
        current_user.phone = profile_data.phone  # type: ignore[assignment]
    if profile_data.full_name is not None:
        current_user.full_name = profile_data.full_name  # type: ignore[assignment]
    if profile_data.language is not None:
        current_user.language = profile_data.language  # type: ignore[assignment]

    db.add(current_user)
    db.commit()
    db.refresh(current_user)

    return current_user

@router.post("/me/avatar", response_model=AvatarUploadResponse)
def upload_avatar(
    *,
    db: Session = Depends(get_db),
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_active_user)
) -> Any:
    """
    上传用户头像

    支持格式: JPG, PNG, WEBP（按文件内容判断，不看客户端填的类型）
    最大文件大小: 2MB；最大尺寸: 4096 × 4096 像素
    图片会被自动调整为 200x200 像素，换头像后旧文件会被删除

    普通 def：FastAPI 放进线程池执行，解码、读写文件、提交数据库都不在事件循环线程上。
    """
    # 1. 验证文件类型
    if file.content_type not in ["image/jpeg", "image/png", "image/webp"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="仅支持 JPG, PNG, WEBP 格式的图片"
        )

    # 2. 验证文件大小 (2MB)
    file.file.seek(0, 2)  # 移到文件末尾
    file_size = file.file.tell()
    file.file.seek(0)  # 重置文件指针

    if file_size > 2 * 1024 * 1024:  # 2MB
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="文件大小不能超过 2MB"
        )

    # 3. 解码、缩放、保存（大图要好几秒）。先结束鉴权时开始的读事务，把连接还回连接池：
    #    否则十几个并发上传就把连接池占满，其他人的请求全要排队等连接
    user_id = current_user.id
    db.rollback()
    AVATAR_DIR.mkdir(parents=True, exist_ok=True)
    filename = f"{user_id}_{uuid.uuid4().hex[:8]}.jpg"
    filepath = AVATAR_DIR / filename
    if not _avatar_decode_slots.acquire(timeout=AVATAR_DECODE_WAIT_SECONDS):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="正在处理的头像太多，请稍后重试",
        )
    try:
        _save_avatar(file.file, filepath)
    except Exception as exc:
        filepath.unlink(missing_ok=True)  # 写了一半的文件也不能留下
        if isinstance(exc, AvatarRejected):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        raise
    finally:
        _avatar_decode_slots.release()

    # 4. 先更新数据库，成功后再删旧头像；提交失败时删掉新文件，旧头像保持不变。
    #    旧头像按现在库里的值算（重新读这一行，MySQL 上同时锁住到提交）：解码期间这个用户
    #    可能已经在别的请求里换过头像，用请求开始时读到的旧值会漏删那一张
    avatar_url = f"{AVATAR_URL_PREFIX}{filename}"
    try:
        db.refresh(current_user, with_for_update=True)
        old_path = _owned_avatar_path(user_id, current_user.avatar_url)
        current_user.avatar_url = avatar_url  # type: ignore[assignment]
        db.add(current_user)
        db.commit()
    except Exception as exc:
        db.rollback()
        filepath.unlink(missing_ok=True)
        logger.exception("保存头像失败")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="保存头像失败，请稍后重试",
        ) from exc
    _remove_file(old_path)

    return AvatarUploadResponse(avatar_url=avatar_url)


@router.delete("/me/avatar", response_model=dict)
def delete_avatar(
    *,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
) -> Any:
    """
    删除用户头像

    删除用户的自定义头像，恢复使用默认头像
    """
    # 先清空数据库记录，成功后再删文件：反过来的话提交失败时，记录会指向一个已删除的文件
    old_path = _owned_avatar_path(current_user.id, current_user.avatar_url)
    current_user.avatar_url = None  # type: ignore[assignment]
    db.add(current_user)
    db.commit()
    _remove_file(old_path)

    return {"message": "头像已删除", "avatar_url": None}


@router.get("/me/avatar/default")
def get_default_avatar() -> Any:
    """
    获取默认头像SVG

    返回一个通用的默认头像，不需要身份验证
    可以在<img>标签中直接使用
    """
    # 使用通用的用户图标
    initial = "U"
    bg_color = "#4ECDC4"  # 使用固定的颜色

    # 生成SVG
    svg = f'''<?xml version="1.0" encoding="UTF-8"?>
<svg width="200" height="200" viewBox="0 0 200 200" xmlns="http://www.w3.org/2000/svg">
  <rect width="200" height="200" fill="{bg_color}"/>
  <text x="100" y="100" font-family="Arial, sans-serif" font-size="80" font-weight="bold"
        fill="white" text-anchor="middle" dominant-baseline="central">
    {initial}
  </text>
</svg>'''

    return Response(
        content=svg.encode('utf-8'),
        media_type="image/svg+xml",
        headers={
            "Content-Disposition": "inline; filename=avatar_default.svg",
            "Cache-Control": "public, max-age=86400"  # 缓存24小时
        }
    )


@router.post("/me/change-password", response_model=PasswordChangeResponse)
def change_password(
    *,
    db: Session = Depends(get_db),
    password_data: UserPasswordUpdate,
    current_user: User = Depends(get_current_active_user)
) -> Any:
    """
    修改当前用户密码

    需要提供当前密码进行验证
    新密码必须至少8位
    """
    # 验证旧密码
    stored_hash = cast(str, current_user.hashed_password)
    if not verify_password(password_data.current_password, stored_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="当前密码不正确"
        )

    # 验证新密码不同于旧密码
    if verify_password(password_data.new_password, stored_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="新密码不能与当前密码相同"
        )

    # 更新密码
    hashed_password = get_password_hash(password_data.new_password)
    current_user.hashed_password = hashed_password  # type: ignore[assignment]
    db.add(current_user)
    db.commit()

    return PasswordChangeResponse(message="密码修改成功")

# 保留旧的endpoint以保持向后兼容
@router.put("/me/password")
def update_password(
    *,
    db: Session = Depends(get_db),
    password_data: UserPasswordUpdate,
    current_user: User = Depends(get_current_active_user)
):
    """
    更新用户密码（已废弃，请使用 POST /me/change-password）
    """
    stored_hash = cast(str, current_user.hashed_password)
    if not verify_password(password_data.current_password, stored_hash):
        raise HTTPException(status_code=400, detail="Incorrect password")
    hashed_password = get_password_hash(password_data.new_password)
    setattr(current_user, "hashed_password", hashed_password)
    db.add(current_user)
    db.commit()
    return {"msg": "Password updated successfully"}
