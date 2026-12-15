from typing import Any, List, Optional
from fastapi import APIRouter, Depends, HTTPException, status, File, UploadFile
from sqlalchemy.orm import Session
import logging
import os
import re
import uuid
from pathlib import Path
from app.core.database import get_db
from app.crud.product import product as product_repo, category as category_repo
from app.schemas.product import (
    ProductCreate,
    ProductCreateRequest,
    ProductUpdate,
    ProductInDB,
    ProductCategoryInDB,
)
from app.schemas.inventory import InventoryCreate
from app.crud.inventory import inventory as inventory_repo, warehouse as warehouse_repo
from app.utils.activity import log_activity
from app.utils.notification import send_notification_to_managers
from app.api.deps import (
    get_current_active_user,
    require_manager_or_above,
    require_admin,
)
from app.models.user import User
from app.models.product import Product
from app.models.inventory import InventoryTransaction

router = APIRouter()
logger = logging.getLogger(__name__)

PRODUCT_IMAGE_DIR = Path(__file__).parent.parent.parent / "static" / "products"
PRODUCT_IMAGE_URL_PREFIX = "/static/products/"


def _matches_image_type(content: bytes, extension: str) -> bool:
    """按文件头（magic bytes）确认内容真的是声明的图片格式。"""
    if extension == "png":
        return content.startswith(b"\x89PNG\r\n\x1a\n")
    if extension == "jpg":
        return content.startswith(b"\xff\xd8\xff")
    if extension == "webp":
        return len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP"
    return False


def _owned_image_path(product_id: int, image_url: Optional[str]) -> Optional[Path]:
    """image_url 指向本产品自己上传的文件时返回它的路径，否则返回 None。

    文件名必须是上传时生成的 product_{id}_{8位hex}.{ext}：image_url 可能被手工改过，
    不能顺着它去删 static 目录里别的文件。扩展名放宽到任意字母数字，
    是为了旧版本按客户端文件名取扩展名（如 .jpeg）存下的图片也能被替换掉。
    """
    if not image_url or not image_url.startswith(PRODUCT_IMAGE_URL_PREFIX):
        return None
    filename = image_url[len(PRODUCT_IMAGE_URL_PREFIX):]
    if not re.fullmatch(rf"product_{product_id}_[0-9a-f]{{8}}\.[A-Za-z0-9]{{1,10}}", filename):
        return None
    return PRODUCT_IMAGE_DIR / filename


@router.get("/", response_model=List[ProductInDB])
def read_products(
    db: Session = Depends(get_db),
    skip: int = 0,
    limit: int = 100,
    current_user: User = Depends(get_current_active_user),
) -> Any:
    """获取产品列表"""
    products = product_repo.get_multi(db, skip=skip, limit=limit)
    return products

@router.post("/", response_model=ProductInDB)
def create_product(
    *,
    db: Session = Depends(get_db),
    product_in: ProductCreateRequest,
    current_user: User = Depends(require_manager_or_above)
) -> Any:
    """
    创建新产品

    需要 Manager/Admin/Tester 权限
    验证：
    - SKU 唯一性
    - Part number 唯一性（必填）
    - Category ID 存在性
    - Warehouse ID 存在性

    自动创建库存记录并记录活动日志
    """
    # 验证 SKU 唯一性
    existing = db.query(Product).filter(Product.sku == product_in.sku).first()
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"SKU '{product_in.sku}' 已存在"
        )

    # 验证 Part number 唯一性
    existing = db.query(Product).filter(
        Product.part_number == product_in.part_number
    ).first()
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"零件号 '{product_in.part_number}' 已存在"
        )

    # 验证分类存在
    category = category_repo.get(db, id=product_in.category_id)
    if not category:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"分类 ID {product_in.category_id} 不存在"
        )

    # 验证仓库存在
    warehouse = warehouse_repo.get(db, id=product_in.warehouse_id)
    if not warehouse:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"仓库 ID {product_in.warehouse_id} 不存在"
        )

    # 创建产品
    product_data = ProductCreate(
        name=product_in.name,
        sku=product_in.sku,
        part_number=product_in.part_number,
        engine_model=None,  # 不需要填写发动机型号
        manufacturer=product_in.manufacturer,
        description=product_in.description,
        category_id=product_in.category_id,
        price=product_in.price,
        cost=product_in.cost,
        unit=product_in.unit,
        min_stock_level=product_in.min_stock_level,
        image_url=product_in.image_url,
        is_active=product_in.is_active
    )
    product = product_repo.create(db, obj_in=product_data)

    # 自动创建库存记录
    inventory_data = InventoryCreate(
        product_id=product.id,# type: ignore[arg-type]
        warehouse_id=product_in.warehouse_id,
        quantity=product_in.initial_quantity,
        reserved_quantity=0,
        location_code=product_in.location_code
    )
    inventory_repo.create(db, obj_in=inventory_data)

    # 如果有初始库存，创建入库交易记录
    if product_in.initial_quantity > 0:
        transaction = InventoryTransaction(
            product_id=product.id,  # type: ignore[arg-type]
            warehouse_id=product_in.warehouse_id,
            transaction_type="IN",
            quantity=product_in.initial_quantity,
            user_id=current_user.id,  # type: ignore[arg-type]
            reference=f"初始库存 - {product.sku}",  # type: ignore[arg-type]
            notes=f"产品创建时的初始库存"
        )
        db.add(transaction)

    # 记录活动日志
    log_activity(
        db=db,
        activity_type="product",
        action="创建产品",
        item_name=str(product.name),  # type: ignore[arg-type]
        user_id=int(current_user.id),  # type: ignore[arg-type]
        reference_id=int(product.id),  # type: ignore[arg-type]
        reference_type="product"
    )

    # 如果有初始库存，记录入库日志
    if product_in.initial_quantity > 0:
        log_activity(
            db=db,
            activity_type="inventory",
            action="入库",
            item_name=f"{product.name} (初始库存)",  # type: ignore[arg-type]
            user_id=int(current_user.id),  # type: ignore[arg-type]
            reference_id=int(product.id),  # type: ignore[arg-type]
            reference_type="product"
        )

    # 发送通知给所有管理员
    send_notification_to_managers(
        db=db,
        title="新产品创建",
        message=f"{current_user.username} 创建了新产品：{product.name}（{product.sku}），初始库存：{product_in.initial_quantity}",  # type: ignore[arg-type]
        notification_type="product",
        reference_id=int(product.id),  # type: ignore[arg-type]
        reference_type="product"
    )

    db.commit()
    db.refresh(product)
    return product

@router.get("/categories", response_model=List[ProductCategoryInDB])
def read_categories(
    db: Session = Depends(get_db),
    skip: int = 0,
    limit: int = 100,
    current_user: User = Depends(get_current_active_user),
) -> Any:
    """获取产品分类列表"""
    return category_repo.get_multi(db, skip=skip, limit=limit)

@router.get("/{id}", response_model=ProductInDB)
def read_product(
    *,
    db: Session = Depends(get_db),
    id: int,
    current_user: User = Depends(get_current_active_user),
) -> Any:
    """获取特定产品"""
    product = product_repo.get(db, id=id)
    if not product:
        raise HTTPException(
            status_code=404,
            detail="Product not found"
        )
    return product

@router.put("/{id}", response_model=ProductInDB)
def update_product(
    *,
    db: Session = Depends(get_db),
    id: int,
    product_in: ProductUpdate,
    current_user: User = Depends(require_manager_or_above)
) -> Any:
    """
    更新产品信息

    需要 Manager/Admin/Tester 权限
    """
    product = product_repo.get(db, id=id)
    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="产品不存在"
        )

    # 验证 SKU 唯一性（如果修改）
    if product_in.sku and product_in.sku != product.sku:
        existing = db.query(Product).filter(Product.sku == product_in.sku).first()
        if existing:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"SKU '{product_in.sku}' 已存在"
            )

    # 验证 Part number 唯一性（如果修改）
    if product_in.part_number and product_in.part_number != product.part_number:
        existing = db.query(Product).filter(
            Product.part_number == product_in.part_number
        ).first()
        if existing:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"零件号 '{product_in.part_number}' 已存在"
            )

    # 验证分类存在（如果修改）
    if product_in.category_id:
        category = category_repo.get(db, id=product_in.category_id)
        if not category:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"分类 ID {product_in.category_id} 不存在"
            )

    product = product_repo.update(db, db_obj=product, obj_in=product_in)
    return product

@router.delete("/{id}", response_model=ProductInDB)
def delete_product(
    *,
    db: Session = Depends(get_db),
    id: int,
    current_user: User = Depends(require_admin)
) -> Any:
    """
    删除产品（软删除）

    需要 Admin 或 Tester 权限
    仅设置 is_active = False，不进行物理删除
    """
    product = product_repo.get(db, id=id)
    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="产品不存在"
        )

    # 软删除：设置 is_active = False
    product.is_active = False  # type: ignore[assignment]
    db.add(product)
    db.commit()
    db.refresh(product)

    return product


@router.post("/{product_id}/image")
def upload_product_image(
    *,
    product_id: int,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_manager_or_above)
) -> Any:
    """
    上传产品图片

    需要 Manager/Admin/Tester 权限
    - 支持的格式: JPG, PNG, WEBP
    - 最大文件大小: 5MB
    - 文件保存在 static/products/ 目录
    - 自动生成唯一文件名
    """
    # 验证产品是否存在
    product = product_repo.get(db, id=product_id)
    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"产品 ID {product_id} 不存在"
        )

    # 验证文件类型；扩展名由校验过的类型决定，不信任客户端文件名
    # （否则 evil.html 配上 image/png 头会被当作 HTML 从 /static 提供，造成存储型 XSS）
    allowed_types = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
    if not file.content_type or file.content_type not in allowed_types:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="仅支持 JPG, PNG, WEBP 格式"
        )

    # 验证文件大小 (5MB)
    content = file.file.read()  # 普通 def：同步读，FastAPI 放进线程池执行
    if len(content) > 5 * 1024 * 1024:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="图片大小不能超过 5MB"
        )

    file_extension = allowed_types[file.content_type]
    # content_type 是客户端自己填的，还要看文件头是不是真的这种图片
    if not _matches_image_type(content, file_extension):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="文件内容与图片格式不符"
        )

    # 生成唯一文件名: product_{id}_{uuid}.{ext}
    unique_filename = f"product_{product_id}_{uuid.uuid4().hex[:8]}.{file_extension}"

    # 确保 static/products 目录存在
    PRODUCT_IMAGE_DIR.mkdir(parents=True, exist_ok=True)

    # 先保存新文件，数据库更新成功后再删旧文件：
    # 顺序反过来的话，提交失败时旧图片已经没了，产品就只剩一个指向空文件的链接
    file_path = PRODUCT_IMAGE_DIR / unique_filename
    with open(file_path, "wb") as f:
        f.write(content)

    old_file_path = _owned_image_path(product_id, product.image_url)
    image_url = f"/static/products/{unique_filename}"
    product.image_url = image_url  # type: ignore[assignment]
    db.add(product)
    try:
        db.commit()
    except Exception as exc:
        db.rollback()
        file_path.unlink(missing_ok=True)
        logger.exception("保存产品 %s 的图片失败", product_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="保存图片失败，请稍后重试"
        ) from exc
    db.refresh(product)

    # 旧图片删不掉只会留下一个孤儿文件，不影响这次上传
    if old_file_path is not None:
        try:
            old_file_path.unlink(missing_ok=True)
        except OSError:
            logger.warning("删除旧图片失败: %s", old_file_path, exc_info=True)

    # 记录活动日志（log_activity 是同步函数，参数约定与创建产品处一致）
    log_activity(
        db=db,
        activity_type="product",
        action="上传产品图片",
        item_name=str(product.name),  # type: ignore[arg-type]
        user_id=int(current_user.id),  # type: ignore[arg-type]
        reference_id=int(product_id),
        reference_type="product"
    )

    return {"image_url": image_url, "message": "图片上传成功"}


@router.delete("/{product_id}/image")
def delete_product_image(
    *,
    product_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_manager_or_above)
) -> Any:
    """
    删除产品图片

    需要 Manager/Admin/Tester 权限
    - 删除文件系统中的图片文件
    - 清除数据库中的 image_url
    """
    # 验证产品是否存在
    product = product_repo.get(db, id=product_id)
    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"产品 ID {product_id} 不存在"
        )

    if not product.image_url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="该产品没有图片"
        )

    # 只删除这个产品自己上传的本地图片：外部 URL、别的产品的文件一律不动
    file_path = _owned_image_path(product_id, product.image_url)

    # 先清数据库里的链接，提交成功后再删文件（提交失败时图片还在、链接也还在）
    product.image_url = None  # type: ignore[assignment]
    db.add(product)
    db.commit()
    db.refresh(product)

    if file_path is not None:
        try:
            file_path.unlink(missing_ok=True)
        except OSError:
            logger.warning("删除图片文件失败: %s", file_path, exc_info=True)

    # 记录活动日志
    log_activity(
        db=db,
        activity_type="product",
        action="删除产品图片",
        item_name=str(product.name),  # type: ignore[arg-type]
        user_id=int(current_user.id),  # type: ignore[arg-type]
        reference_id=int(product_id),
        reference_type="product"
    )

    return {"message": "图片已删除"}
