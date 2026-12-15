"""
AI 相关 API

包括：
- RAG 查询
- 产品分析
- Dify AI 聊天（新增）
"""

import asyncio
import logging
from typing import Dict, Any, List, Optional
from fastapi import APIRouter, HTTPException, Depends, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.services.ai_service import ai_service
from app.services.rag_service import rag_service
from app.services.dify_service import CHAT_TIMEOUT, CHAT_UNAVAILABLE, get_dify_service
from app.services.inventory_analyzer import InventoryAnalyzer
from app.services.nl_to_sql_service import (
    NLToSQLError,
    QueryTimeoutError,
    SQLGenerationError,
    UnsafeSQLQueryError,
    nl_to_sql_service,
)
from app.services.sales_forecast_service import sales_forecast_service
from app.core.database import get_db
from app.api.deps import (
    get_current_active_user,
    get_current_active_user_id,
    require_manager_or_above_id,
)
from app.models.user import User


# ==================== 请求/响应模型 ====================

class RAGQuery(BaseModel):
    question: str
    top_k: int = 3


class ProductInsightRequest(BaseModel):
    product: Dict[str, Any]


class ChatRequest(BaseModel):
    """聊天请求"""
    message: str
    conversation_id: Optional[str] = None
    include_context: bool = True


class ChatResponse(BaseModel):
    """聊天响应"""
    answer: str
    conversation_id: str
    message_id: Optional[str] = None
    suggestions: List[str] = []
    sources: List[Dict[str, Any]] = Field(default_factory=list)


class NLToSQLRequest(BaseModel):
    """自然语言数据查询请求。"""
    question: str = Field(min_length=1, max_length=500)
    max_rows: int = Field(default=100, ge=1, le=500)


# ==================== 路由 ====================

router = APIRouter()
logger = logging.getLogger(__name__)

# 注入给模型的两类资料要分开标注：数据库实时数据是事实，知识库是制度/经验参考
LIVE_DATA_HEADER = "【实时业务数据（来自数据库）】"
RAG_CONTEXT_HEADER = (
    "【仓储制度参考资料（来自知识库，不是实时业务数据；"
    "库存数量、金额、销量趋势一律以实时业务数据为准）】"
)


LIVE_DATA_UNAVAILABLE = "实时业务数据本次获取失败；不得编造库存、销量等数字。"
FORECAST_UNAVAILABLE = "销售预测本次不可用；不得编造预测数字。"
NL_TO_SQL_UNAVAILABLE = "NL-to-SQL 查询本次不可用；不得编造数据库查询结果。"

# 聊天里等模型生成 SQL 最多这么久；执行另有 5 秒的数据库级上限（QUERY_TIMEOUT_SECONDS）。
# 之后还要再调一次 Dify 回答，几步加起来要在 nginx 的 60 秒 proxy_read_timeout 之内，
# 否则用户只会看到 504
NL_TO_SQL_CHAT_TIMEOUT_SECONDS = 15.0


def _rollback_quietly(db: Session) -> None:
    """结束会话里的事务：查询出错后会话可能处于失败状态，回滚后后面的查询才能继续用它；
    只读查询完回滚，则把连接还回连接池。"""
    try:
        db.rollback()
    except Exception:
        logger.exception("回滚数据库会话失败")


def _live_data(db: Session, message: str) -> str:
    """按问题意图查实时库存/销售数据（同步查库，在线程池里执行）。查完就回滚，把连接还回连接池。"""
    try:
        return InventoryAnalyzer(db).query_by_intent(message)
    finally:
        _rollback_quietly(db)


def _forecast(db: Session) -> Dict[str, Any]:
    """聊天里用的销售预测（同步查库，在线程池里执行）。查完就回滚，把连接还回连接池。"""
    try:
        return sales_forecast_service.forecast(db, history_days=30, horizon_days=7)
    finally:
        _rollback_quietly(db)


def _dify_error(result: Dict[str, Any]) -> HTTPException:
    """DifyService 出错时只往 error 里放固定提示；万一不是那几句，也只给通用提示。"""
    message = result.get("error")
    return HTTPException(
        status_code=502,
        detail=message if message in (CHAT_UNAVAILABLE, CHAT_TIMEOUT) else CHAT_UNAVAILABLE,
    )


def _rag_unavailable(exc: Exception) -> HTTPException:
    """知识库文件有问题（ValueError 里写明了是哪个文件）或嵌入服务不可用时返回 503。"""
    if isinstance(exc, ValueError):
        return HTTPException(status_code=503, detail=f"知识库暂时不可用：{exc}")
    return HTTPException(status_code=503, detail="知识库暂时不可用，请稍后重试")


def _format_rag_context(sources: List[Dict[str, Any]]) -> str:
    if not sources:
        return ""
    lines = [
        f"[{index}] {source.get('title', '')}: {source.get('content', '')}"
        for index, source in enumerate(sources, start=1)
    ]
    return RAG_CONTEXT_HEADER + "\n" + "\n".join(lines)


async def _build_assistant_context(
    *,
    message: str,
    db: Session,
    user_id: str,
    dify: Any,
) -> tuple[str, List[Dict[str, Any]]]:
    """组合 ORM 实时数据、RAG 资料、预测或 NL-to-SQL 结果。

    每一路资料都是"尽力而为"：某一路失败时写一句"本次不可用、不得编造"，
    聊天照常回答，而不是整个请求 500。

    查库都是同步阻塞的，放进线程池执行（数据库慢或被锁住时不卡住整个 worker 的事件循环）；
    每一路查完就回滚，请求会话不再占着连接。NL-to-SQL 用自己的连接执行，
    所以一个请求任何时候最多只占一条连接。
    """
    context_parts: List[str] = []
    try:
        live_data = await asyncio.to_thread(_live_data, db, message)
    except Exception:
        logger.exception("实时业务数据获取失败，本轮聊天不附带库存数据")
        context_parts.append(LIVE_DATA_UNAVAILABLE)
    else:
        if live_data:
            context_parts.append(f"{LIVE_DATA_HEADER}\n{live_data}")

    # 知识库是锦上添花：索引坏了（JSON/编码错误、嵌入服务不可用）也不能拖垮聊天。
    # 检索可能要调嵌入接口（网络请求），放进线程池，不卡住事件循环。
    try:
        rag_sources = await asyncio.to_thread(rag_service.retrieve, message, 3)
    except Exception:
        logger.exception("RAG 检索失败，本轮聊天不附带知识库资料")
        rag_sources = []
    rag_context = _format_rag_context(rag_sources)
    if rag_context:
        context_parts.append(rag_context)

    if sales_forecast_service.is_forecast_question(message):
        try:
            forecast = await asyncio.to_thread(_forecast, db)
        except Exception:
            logger.exception("销售预测失败，本轮聊天不附带预测")
            context_parts.append(FORECAST_UNAVAILABLE)
        else:
            context_parts.append(sales_forecast_service.format_context(forecast))
    elif nl_to_sql_service.is_analytical_question(message):
        try:
            # 超时只限制生成 SQL：已经开始执行的查询要等它结束，不能丢下仍在用 db 的线程
            query_result = await nl_to_sql_service.query(
                question=message,
                db=db,
                dify_service=dify,
                user_id=user_id,
                max_rows=50,
                generate_timeout=NL_TO_SQL_CHAT_TIMEOUT_SECONDS,
            )
            context_parts.append(nl_to_sql_service.format_context(query_result))
        except (NLToSQLError, RuntimeError, SQLAlchemyError, TimeoutError) as exc:
            # 预期内的失败：模型不可用或太慢、SQL 被安全闸门拦下、执行超时
            logger.warning("NL-to-SQL unavailable: %r", exc)
            context_parts.append(NL_TO_SQL_UNAVAILABLE)
        except Exception:
            logger.exception("NL-to-SQL 意外失败")
            context_parts.append(NL_TO_SQL_UNAVAILABLE)

    return "\n\n".join(part for part in context_parts if part), rag_sources


# --- 原有 RAG 功能 ---

@router.post("/rag/query")
def rag_query(
    payload: RAGQuery,
    _user_id: int = Depends(get_current_active_user_id),
) -> Dict[str, Any]:
    """RAG 查询（需登录）。检索可能要调嵌入接口：鉴权借的连接先还回去（见 get_current_active_user_id）"""
    if not payload.question.strip():
        raise HTTPException(status_code=400, detail="问题不能为空")
    try:
        return rag_service.query(payload.question, top_k=payload.top_k)
    except Exception as exc:
        logger.exception("RAG 查询失败")
        raise _rag_unavailable(exc) from exc


@router.get("/rag/status")
def rag_status(
    _user_id: int = Depends(get_current_active_user_id),
) -> Dict[str, Any]:
    """RAG 索引概况：知识块数量、来源文件、当前嵌入器与相关度门槛（需登录）"""
    try:
        return rag_service.status()
    except Exception as exc:
        logger.exception("读取 RAG 索引状态失败")
        raise _rag_unavailable(exc) from exc


@router.post("/rag/reindex")
def rag_reindex(
    _user_id: int = Depends(require_manager_or_above_id),
) -> Dict[str, Any]:
    """知识库（JSON 条目 / docs 文档）更新后立即重建索引，并报告知识文件有没有问题（需 manager 及以上）

    新索引建好才替换旧索引；知识文件有问题时返回 422，旧索引（如果有）继续可用。
    多 worker 部署时这里只重建处理本请求的进程；其他进程下次用到索引时会发现文件改过、自行重建。
    """
    had_index = rag_service.has_index
    try:
        rag_service.reindex()
    except ValueError as exc:
        kept = "已保留旧索引" if had_index else "当前没有可用索引"
        raise HTTPException(status_code=422, detail=f"重建索引失败，{kept}：{exc}") from exc
    except Exception as exc:
        # 原因可能是嵌入接口、内存、磁盘……具体错误只写进服务器日志，不回给前端（可能带密钥片段、路径）
        logger.exception("重建 RAG 索引失败")
        raise HTTPException(status_code=503, detail="重建索引失败，请稍后重试（原因见服务器日志）") from exc
    return rag_service.status()


@router.post("/insights")
def generate_insights(
    request: ProductInsightRequest,
    _user_id: int = Depends(get_current_active_user_id),
) -> Dict[str, Any]:
    """生成产品分析洞察（需登录，避免匿名触发 OpenAI 调用产生费用）"""
    insight = ai_service.generate_product_insights(request.product)
    return {"insight": insight}


@router.post("/nl-to-sql")
async def natural_language_to_sql(
    request: NLToSQLRequest,
    db: Session = Depends(get_db),
    current_user_id: int = Depends(get_current_active_user_id),
) -> Dict[str, Any]:
    """把自然语言转换为经过安全闸门的只读 SQL，并返回查询结果。

    查询用自己的连接执行；鉴权时借的那条在 get_current_active_user_id 里已经还回去了，
    否则一个请求同时占两条，并发一多大家互相等连接，一直等到连接池超时。
    """
    user_id = str(current_user_id)
    try:
        return await nl_to_sql_service.query(
            question=request.question,
            db=db,
            dify_service=get_dify_service(),
            user_id=user_id,
            max_rows=request.max_rows,
        )
    except (UnsafeSQLQueryError, QueryTimeoutError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (SQLGenerationError, RuntimeError) as exc:
        raise HTTPException(status_code=502, detail="NL-to-SQL 模型暂时不可用") from exc
    except NLToSQLError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=422, detail="生成的查询无法在当前数据库执行") from exc


@router.get("/sales-forecast")
def get_sales_forecast(
    history_days: int = Query(default=30, ge=7, le=365),
    horizon_days: int = Query(default=7, ge=1, le=30),
    product_id: Optional[int] = Query(default=None, ge=1),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
) -> Dict[str, Any]:
    """根据历史订单预测未来销量和销售额。"""
    return sales_forecast_service.forecast(
        db,
        history_days=history_days,
        horizon_days=horizon_days,
        product_id=product_id,
    )


# --- Dify AI 聊天功能 ---

@router.post("/chat", response_model=ChatResponse)
async def chat_with_ai(
    request: ChatRequest,
    db: Session = Depends(get_db),
    current_user_id: int = Depends(get_current_active_user_id),
):
    """
    与 AI 助手对话
    
    - **message**: 用户消息
    - **conversation_id**: 对话ID（多轮对话时使用）
    - **include_context**: 是否自动注入实时库存数据

    等 Dify 回答时不占着数据库连接：鉴权借的那条已经还了（get_current_active_user_id），
    组装上下文时各路查询自己借、用完就还。
    """
    dify = get_dify_service()
    user_id = str(current_user_id)

    # 组合实时业务数据、本地 RAG 资料，以及按需触发的查询/预测结果
    context = None
    rag_sources: List[Dict[str, Any]] = []
    if request.include_context:
        context, rag_sources = await _build_assistant_context(
            message=request.message,
            db=db,
            user_id=user_id,
            dify=dify,
        )
        logger.info("[AI Chat] context built for message %r", request.message[:50])

    # 调用 Dify API
    result = await dify.chat(
        message=request.message,
        user_id=user_id,
        conversation_id=request.conversation_id,
        context=context
    )
    
    if result.get("error"):
        raise _dify_error(result)

    # 字段缺了或是 null 时不让 ChatResponse 校验失败变成 500
    answer = result.get("answer")
    if not isinstance(answer, str) or not answer.strip():
        logger.warning("Dify 没有返回回答文本: %s", type(answer).__name__)
        answer = "抱歉，我无法处理您的请求"
    conversation_id = result.get("conversation_id")
    message_id = result.get("message_id")
    return ChatResponse(
        answer=answer,
        conversation_id=conversation_id if isinstance(conversation_id, str) else "",
        message_id=message_id if isinstance(message_id, str) else None,
        suggestions=[
            "查看库存详情",
            "生成库存报告", 
            "检查低库存预警",
            "预测未来7天销量"
        ],
        sources=rag_sources,
    )


@router.post("/chat/stream")
async def chat_with_ai_stream(
    request: ChatRequest,
    db: Session = Depends(get_db),
    current_user_id: int = Depends(get_current_active_user_id),
):
    """
    流式对话（实时显示回复）
    
    返回 Server-Sent Events (SSE) 格式的流式响应。流式回答可能持续几十秒，
    这期间不占着数据库连接（同 chat_with_ai）。出错时流里是一条 event=error 的固定提示。
    """
    dify = get_dify_service()
    user_id = str(current_user_id)

    context = None
    if request.include_context:
        context, _ = await _build_assistant_context(
            message=request.message,
            db=db,
            user_id=user_id,
            dify=dify,
        )

    async def generate():
        async for chunk in dify.chat_stream(
            message=request.message,
            user_id=user_id,
            conversation_id=request.conversation_id,
            context=context
        ):
            yield f"data: {chunk}\n\n"
    
    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        }
    )


@router.get("/conversations")
async def get_conversations(
    limit: int = 20,
    current_user_id: int = Depends(get_current_active_user_id),
):
    """获取用户的对话列表（等 Dify 时不占着数据库连接）"""
    dify = get_dify_service()
    user_id = str(current_user_id)
    result = await dify.get_conversations(
        user_id=user_id,
        limit=limit
    )
    if result.get("error"):
        raise _dify_error(result)
    return result


@router.get("/conversations/{conversation_id}/messages")
async def get_conversation_messages(
    conversation_id: str,
    limit: int = 20,
    current_user_id: int = Depends(get_current_active_user_id),
):
    """获取对话的消息历史（等 Dify 时不占着数据库连接）"""
    dify = get_dify_service()
    user_id = str(current_user_id)
    result = await dify.get_conversation_messages(
        conversation_id=conversation_id,
        user_id=user_id,
        limit=limit
    )
    if result.get("error"):
        raise _dify_error(result)
    return result


@router.get("/inventory/context")
def get_inventory_context(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
):
    """获取当前库存上下文（调试用）。同步查库：普通 def，在线程池里执行，不卡事件循环。"""
    analyzer = InventoryAnalyzer(db)
    return {
        "summary": analyzer.get_context_summary(),
        "low_stock_items": analyzer.get_low_stock_items(5),
        "inventory_by_warehouse": analyzer.get_inventory_by_warehouse()
    }
