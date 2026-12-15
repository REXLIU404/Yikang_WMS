"""
WebSocket API 路由

该模块定义了 WebSocket 相关的 API 路由。
主要功能：
1. WebSocket 连接端点（用于实时通知推送）
"""

import asyncio
import json
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, WebSocket, WebSocketDisconnect, Query
from app.core import database
from app.core.security import user_id_from_access_token
from app.core.websocket import manager
from app.crud.user import user as user_crud

router = APIRouter()


def _authenticate(token: str) -> Optional[int]:
    """验令牌、查用户，返回可用账号的 id；令牌无效、账号不存在或已停用时返回 None。

    普通函数，放进线程池执行（同步查库不能在事件循环上跑）。用一个短命的会话、查完就关：
    WebSocket 一连就是几个小时，用 Depends(get_db) 的话那条数据库连接要一直占到断开，
    十几个人开着页面就把连接池（默认 5 + 10 条）占满。
    和 HTTP 接口一样认账号 id，不认用户名（改名后旧令牌不会跟着名字走）。
    """
    user_id = user_id_from_access_token(token)
    if user_id is None:
        return None
    db = database.SessionLocal()
    try:
        user = user_crud.get(db, id=user_id)
        if user is None or not user_crud.is_active(user):
            return None
        return user.id
    finally:
        db.close()


@router.websocket("/ws/notifications")
async def websocket_endpoint(
    websocket: WebSocket,
    token: str = Query(...),
):
    """
    WebSocket 通知推送端点

    客户端连接示例：
    ```javascript
    const ws = new WebSocket('ws://localhost:8000/api/v1/ws/notifications?token=YOUR_JWT_TOKEN');

    ws.onmessage = (event) => {
      const data = JSON.parse(event.data);
      if (data.type === 'notification') {
        console.log('New notification:', data.data);
      }
    };
    ```

    Args:
        websocket: WebSocket 连接对象
        token: JWT 访问令牌
    """
    # 验证用户身份（在线程池里查库，查完连接就还回去）
    user_id = await asyncio.to_thread(_authenticate, token)
    if user_id is None:
        await websocket.close(code=1008, reason="Invalid credentials")
        return

    # 建立连接
    await manager.connect(websocket, user_id)

    # 发送连接成功消息
    await websocket.send_text(json.dumps({
        "type": "connection",
        "data": {
            "status": "connected",
            "user_id": user_id,
            "message": "WebSocket 连接已建立"
        }
    }))

    try:
        while True:
            # 接收客户端消息（保持连接活跃）
            data = await websocket.receive_text()

            # 处理心跳消息：timestamp 是服务器当前的 UTC 时间（ISO-8601）
            if data == "ping":
                await websocket.send_text(json.dumps({
                    "type": "pong",
                    "data": {"timestamp": datetime.now(timezone.utc).isoformat()}
                }))

    except WebSocketDisconnect:
        # 断开连接
        manager.disconnect(websocket, user_id)
