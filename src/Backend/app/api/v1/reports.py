"""
报告 API 路由

提供报告生成、查询、导出等 API 端点
"""

import html
import logging
import re
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks
from fastapi.responses import Response, HTMLResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from typing import List, Optional
from pydantic import BaseModel, Field, field_validator
from datetime import datetime

from app.core.database import get_db
from app.core.dependencies import get_current_active_user, get_current_active_user_id
from app.models.user import User
from app.models.report import Report, AIInsight, ReportStatus, InsightType, InsightPriority
from app.services.report_service import ReportService, InsightService, public_report_error

router = APIRouter()
logger = logging.getLogger(__name__)

# 预览、导出的 HTML 和前端同源，登录 token 在 localStorage 里：和 main.py 给 /static 加的头一样，
# 不许浏览器猜类型，页面放进 sandbox（不能跑脚本，也读不到前端的 localStorage）。
# 内容已经转义过，这是第二道防线
REPORT_HTML_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
}


# Pydantic Models
class ReportCreate(BaseModel):
    # 标题和 Report.title 的 String(200) 一样长：MySQL 上超长时建记录报错（以前是 500），SQLite 又不管长度。
    # 查询拼进提示词、显示在报告页上，2000 字足够
    query: str = Field(max_length=2000)
    title: Optional[str] = Field(default=None, max_length=200)

    @field_validator("query", "title")
    @classmethod
    def _reject_unencodable(cls, value: Optional[str]) -> Optional[str]:
        # JSON 里可以写单独的代理项（"\ud800"）：这种字符编码不成 UTF-8，建记录时提交会报错（以前是 500）
        if value is not None:
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:
                raise ValueError("包含无效的字符") from None
        return value


class ReportResponse(BaseModel):
    id: int
    user_id: int
    title: str
    query: str
    content: Optional[str]
    summary: Optional[str]
    status: str
    error_message: Optional[str]
    is_starred: bool
    created_at: datetime
    completed_at: Optional[datetime]

    class Config:
        from_attributes = True

    @field_validator("error_message")
    @classmethod
    def _hide_internal_errors(cls, value: Optional[str]) -> Optional[str]:
        # 旧记录里可能存着异常原文（"Bearer 密钥"、SQL），只给固定的提示
        return public_report_error(value)


class ReportListResponse(BaseModel):
    reports: List[ReportResponse]
    total: int


class InsightResponse(BaseModel):
    id: int
    type: str
    priority: str
    title: str
    message: str
    is_handled: bool
    created_at: datetime

    class Config:
        from_attributes = True


class InsightListResponse(BaseModel):
    insights: List[InsightResponse]
    pending_count: int


class ReportStatsResponse(BaseModel):
    pending_insights: int
    weekly_reports: int
    accuracy_rate: float
    last_updated: datetime


# Routes
#
# 除了要等 Dify 的 generate，其余接口都是普通 def：它们同步查库，FastAPI 会放进线程池执行；
# 写成 async def 就在事件循环上查库，数据库一慢，整个 worker 的所有请求都跟着停住。
# 都要求账号可用（get_current_active_user）：停用的账号令牌没过期前也不能再用。

@router.get("/stats", response_model=ReportStatsResponse)
def get_report_stats(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
):
    """获取报告统计数据"""
    insight_service = InsightService(db)
    report_service = ReportService(db)
    
    # 获取待处理洞察数
    pending_insights = len(insight_service.get_user_insights(
        user_id=current_user.id, 
        include_handled=False
    ))
    
    # 获取本周报告数。created_at 是数据库填的，截止时间也按数据库的时钟算：和应用服务器可能差几个时区
    from datetime import timedelta
    week_ago = db.scalar(select(func.now())) - timedelta(days=7)
    weekly_reports = db.query(Report).filter(
        Report.user_id == current_user.id,
        Report.created_at >= week_ago,
        Report.is_deleted == False
    ).count()
    
    return ReportStatsResponse(
        pending_insights=pending_insights,
        weekly_reports=weekly_reports,
        accuracy_rate=94.5,  # 模拟数据
        last_updated=datetime.now()
    )


@router.post("/generate", response_model=ReportResponse)
async def generate_report(
    request: ReportCreate,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user_id: int = Depends(get_current_active_user_id),
):
    """
    生成 AI 报告
    
    使用 Dify AI 根据用户查询生成专业分析报告。
    鉴权借的连接已经还回去（get_current_active_user_id）；查库在线程池里做，等 Dify 时不占连接。
    """
    report_service = ReportService(db)
    
    try:
        return await report_service.generate_report(
            user_id=current_user_id,
            query=request.query,
            title=request.title
        )
    except Exception as exc:
        # 具体错误可能带 SQL、内部地址：只写服务器日志
        logger.exception("生成报告失败")
        raise HTTPException(status_code=500, detail="生成报告失败，请稍后重试") from exc


@router.get("/list", response_model=ReportListResponse)
def list_reports(
    skip: int = 0,
    limit: int = 20,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
):
    """获取用户的报告列表"""
    report_service = ReportService(db)
    
    reports = report_service.get_user_reports(
        user_id=current_user.id,
        skip=skip,
        limit=limit
    )
    
    total = db.query(Report).filter(
        Report.user_id == current_user.id,
        Report.is_deleted == False
    ).count()
    
    return ReportListResponse(reports=reports, total=total)


@router.get("/{report_id}", response_model=ReportResponse)
def get_report(
    report_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
):
    """获取单个报告详情"""
    report_service = ReportService(db)
    report = report_service.get_report(report_id, current_user.id)
    
    if not report:
        raise HTTPException(status_code=404, detail="报告不存在")
    
    return report


@router.post("/{report_id}/star")
def star_report(
    report_id: int,
    starred: bool = True,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
):
    """收藏/取消收藏报告"""
    report_service = ReportService(db)
    report = report_service.star_report(report_id, current_user.id, starred)
    
    if not report:
        raise HTTPException(status_code=404, detail="报告不存在")
    
    return {"success": True, "is_starred": report.is_starred}


@router.delete("/{report_id}")
def delete_report(
    report_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
):
    """删除报告"""
    report_service = ReportService(db)
    success = report_service.delete_report(report_id, current_user.id)
    
    if not success:
        raise HTTPException(status_code=404, detail="报告不存在")
    
    return {"success": True}


@router.get("/{report_id}/export/markdown")
def export_report_markdown(
    report_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
):
    """导出报告为 Markdown"""
    report_service = ReportService(db)
    report = report_service.get_report(report_id, current_user.id)
    
    if not report:
        raise HTTPException(status_code=404, detail="报告不存在")
    
    if report.status != ReportStatus.COMPLETED:
        raise HTTPException(status_code=400, detail="报告尚未生成完成")
    
    markdown_content = report_service.export_report_markdown(report)
    
    # 标题默认就是中文，Starlette 按 latin-1 编码响应头，直接放进 filename 会 500：
    # filename 给纯 ASCII 的兜底名，标题按 RFC 6266 百分号编码放进 filename*。
    # 先去掉回车、换行和引号，文件名里不该有这些字符
    file_title = re.sub(r"[\r\n\"']", "", report.title)
    disposition = (
        f"attachment; filename=\"report-{report.id}.md\"; "
        f"filename*=UTF-8''{quote(file_title + '.md', safe='')}"
    )
    return Response(
        content=markdown_content,
        media_type="text/markdown",
        headers={"Content-Disposition": disposition},
    )


@router.get("/{report_id}/export/html", response_class=HTMLResponse)
def export_report_html(
    report_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
):
    """导出报告为 HTML (可用于打印为 PDF)"""
    report_service = ReportService(db)
    report = report_service.get_report(report_id, current_user.id)
    
    if not report:
        raise HTTPException(status_code=404, detail="报告不存在")
    
    if report.status != ReportStatus.COMPLETED:
        raise HTTPException(status_code=400, detail="报告尚未生成完成")
    
    html_content = report_service.export_report_html(report)
    
    return HTMLResponse(content=html_content, headers=REPORT_HTML_HEADERS)


@router.get("/{report_id}/preview", response_class=HTMLResponse)
def preview_report(
    report_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
):
    """预览报告 (HTML 格式)"""
    report_service = ReportService(db)
    report = report_service.get_report(report_id, current_user.id)
    
    if not report:
        raise HTTPException(status_code=404, detail="报告不存在")
    
    if report.status == ReportStatus.GENERATING:
        return HTMLResponse(content="<p>报告正在生成中...</p>", headers=REPORT_HTML_HEADERS)
    
    if report.status == ReportStatus.FAILED:
        message = public_report_error(report.error_message) or ""
        return HTMLResponse(content=f"<p>报告生成失败: {html.escape(message)}</p>", headers=REPORT_HTML_HEADERS)
    
    html_content = report_service.export_report_html(report)
    return HTMLResponse(content=html_content, headers=REPORT_HTML_HEADERS)


# Insights Routes

@router.get("/insights/list", response_model=InsightListResponse)
def list_insights(
    include_handled: bool = False,
    limit: int = 10,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
):
    """获取洞察列表"""
    insight_service = InsightService(db)
    
    insights = insight_service.get_user_insights(
        user_id=current_user.id,
        include_handled=include_handled,
        limit=limit
    )
    
    pending_count = db.query(AIInsight).filter(
        AIInsight.is_handled == False
    ).count()
    
    return InsightListResponse(insights=insights, pending_count=pending_count)


@router.post("/insights/generate")
def generate_insights(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
):
    """
    生成新的洞察
    
    分析当前数据并生成智能洞察
    """
    insight_service = InsightService(db)
    
    try:
        insights = insight_service.generate_insights()
        saved = insight_service.save_insights(insights)
        
        return {
            "success": True,
            "generated_count": len(saved),
            "insights": [
                {
                    "id": i.id,
                    "type": i.type.value,
                    "priority": i.priority.value,
                    "title": i.title,
                    "message": i.message
                }
                for i in saved
            ]
        }
    except Exception as exc:
        logger.exception("生成洞察失败")
        raise HTTPException(status_code=500, detail="生成洞察失败，请稍后重试") from exc


@router.post("/insights/{insight_id}/handle")
def handle_insight(
    insight_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
):
    """标记洞察为已处理"""
    insight_service = InsightService(db)
    
    insight = insight_service.mark_insight_handled(insight_id, current_user.id)
    
    if not insight:
        raise HTTPException(status_code=404, detail="洞察不存在")
    
    return {"success": True, "is_handled": insight.is_handled}
