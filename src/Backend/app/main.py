"""
WarehouseAI 后端主应用入口文件

该文件包含 FastAPI 应用的初始化、配置和路由注册。
主要功能：
1. 初始化 FastAPI 应用实例
2. 配置 CORS 中间件以支持跨域请求
3. 注册 API 路由
4. 提供健康检查端点
5. 配置静态文件服务（用于头像等资源）
"""

import json
from typing import Optional, Tuple

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pathlib import Path
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response
from starlette.types import Scope
from .api.v1 import api_router
from app.core.config import settings
from app.core.database import Base, engine, warn_if_sqlite_users_table_lacks_autoincrement
# 导入模型以确保元数据注册
from app.models import user as user_models  # noqa: F401
from app.models import product as product_models  # noqa: F401
from app.models import inventory as inventory_models  # noqa: F401
from app.models import sales as sales_models  # noqa: F401
from app.models import notification as notification_models  # noqa: F401
import os

app = FastAPI(
    title="WarehouseAI API",
    description="API for Warehouse Management with AI capabilities",
    version="1.0.0"
)

# 配置CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.BACKEND_CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.exception_handler(RequestValidationError)
async def request_validation_error_handler(request: Request, exc: RequestValidationError) -> Response:
    """和 FastAPI 默认的 422 一样（detail 是错误列表），只有两处不同：

    - 不回显 input：注册、改密码时那里面就是密码原文；
    - 客户端发来单独的代理项（JSON 里的 "\\ud800"）时也能正常返回 422：
      这种字符编码不成 UTF-8，默认处理器渲染响应时会抛错，变成 500。
    """
    errors = [{key: value for key, value in error.items() if key != "input"} for error in exc.errors()]
    content = {"detail": jsonable_encoder(errors)}
    try:
        return JSONResponse(status_code=422, content=content)
    except UnicodeEncodeError:
        # 只有这种情况才把非 ASCII 字符写成 \uXXXX 转义：JSON 照样合法，前端解析出来一样
        body = json.dumps(content, ensure_ascii=True, separators=(",", ":"))
        return Response(body, status_code=422, media_type="application/json")


# 包含API路由
app.include_router(api_router, prefix="/api/v1")

# /static 经 vite 代理、vercel rewrite 和前端同源，而登录 token 存在 localStorage 里：
# 这里能被打开的 .html/.svg 就能读走 token。旧版产品图上传按客户端文件名取扩展名，
# 磁盘上可能还留着这类文件，所以只对外提供图片，并禁止浏览器把任何响应当网页执行。
STATIC_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp"})
STATIC_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
}


class ImageOnlyStaticFiles(StaticFiles):
    """只提供图片文件的 StaticFiles：其他扩展名一律 404，响应带 nosniff 和 CSP sandbox。"""

    async def get_response(self, path: str, scope: Scope) -> Response:
        if Path(path).suffix.lower() not in STATIC_IMAGE_SUFFIXES:
            raise StarletteHTTPException(status_code=404)
        response = await super().get_response(path, scope)
        response.headers.update(STATIC_SECURITY_HEADERS)
        return response

    def lookup_path(self, path: str) -> Tuple[str, Optional[os.stat_result]]:
        # 路径里有 NUL（%00）、文件名超长时 os.stat 直接抛错，Starlette 0.27 会把它变成 500。
        # 这种文件不可能存在：按"找不到"处理（404）。没权限（PermissionError）仍交给 Starlette 处理
        if "\x00" in path:
            return "", None
        try:
            return super().lookup_path(path)
        except PermissionError:
            raise
        except OSError:
            return "", None


# 配置静态文件服务（头像、产品图片）
static_dir = Path(__file__).parent / "static"
static_dir.mkdir(exist_ok=True)  # 确保static目录存在
(static_dir / "avatars").mkdir(exist_ok=True)  # 确保avatars子目录存在

app.mount("/static", ImageOnlyStaticFiles(directory=str(static_dir)), name="static")

@app.get("/")
async def root():
    """根路径，返回欢迎信息"""
    return {"message": "Welcome to WarehouseAI API"}

@app.get("/api/v1/health")
async def api_health_check():
    """版本化健康检查端点，便于前端统一代理"""
    return {"status": "healthy"}

@app.get("/health")
async def health_check():
    """健康检查端点，用于监控服务状态"""
    return {"status": "healthy"}

@app.get("/favicon.ico")
async def favicon():
    """Favicon图标"""
    # 使用绝对路径或相对路径查找favicon文件
    favicon_path = os.path.join("..", "..", "public", "favicon.ico")
    logo_path = os.path.join("..", "..", "public", "cummins_logo.png")
    
    if os.path.exists(favicon_path):
        return FileResponse(favicon_path)
    elif os.path.exists(logo_path):
        return FileResponse(logo_path)
    else:
        return {"message": "Favicon not found"}

@app.on_event("startup")
def on_startup() -> None:
    """应用启动时初始化数据库表（本地开发）。

    未连接外部数据库时，使用 SQLite 自动建表，方便前端联调。
    同时启动后台任务调度器。
    """
    Base.metadata.create_all(bind=engine)
    # 老的 SQLite 开发库不会因为 create_all 带上 AUTOINCREMENT：缺了就在日志里提醒重建
    warn_if_sqlite_users_table_lacks_autoincrement(engine)

    # 启动后台任务调度器
    from app.core.scheduler import start_scheduler
    start_scheduler()


@app.on_event("shutdown")
def on_shutdown() -> None:
    """应用关闭时清理资源。

    关闭后台任务调度器。
    """
    from app.core.scheduler import shutdown_scheduler
    shutdown_scheduler()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
