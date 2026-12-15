"""
报告服务

提供 AI 报告生成、洞察分析等功能
"""

import asyncio
import html
import logging
import re
import sys
import threading
from types import SimpleNamespace

from sqlalchemy.orm import Session
from sqlalchemy import func, desc, select
from typing import List, Dict, Any, Optional
from datetime import datetime, timedelta

from app.core import database
from app.models.report import Report, AIInsight, ReportStatus, InsightType, InsightPriority
from app.models.product import Product
from app.models.inventory import Inventory, Warehouse
from app.models.sales import SalesOrder
from app.services.dify_service import CHAT_TIMEOUT, CHAT_UNAVAILABLE, get_dify_service
from app.services.inventory_analyzer import InventoryAnalyzer

logger = logging.getLogger(__name__)

# 报告失败时存进 error_message、显示给用户的话。具体原因（可能带 SQL、内部地址）只写日志
REPORT_DATA_UNAVAILABLE = "报告生成失败：实时数据暂时查不到，请稍后重试"
REPORT_EMPTY_ANSWER = "报告生成失败：AI 没有返回报告内容，请稍后重试"
REPORT_INTERRUPTED = "报告生成中断，请重新生成"
REPORT_FAILED = "报告生成失败，请稍后重试"
# 只有这几句会原样显示。以前的版本把异常原文（可能带 "Bearer 密钥"、SQL）存进了 error_message，
# 这些旧记录读出来时一律换成 REPORT_FAILED
_SHOWN_REPORT_ERRORS = frozenset(
    {REPORT_DATA_UNAVAILABLE, REPORT_EMPTY_ANSWER, REPORT_INTERRUPTED, REPORT_FAILED, CHAT_UNAVAILABLE, CHAT_TIMEOUT}
)


def public_report_error(message: Optional[str]) -> Optional[str]:
    """报告的 error_message 里能给用户看的部分：固定的提示原样返回，其他内容换成 REPORT_FAILED。"""
    if message is None or message in _SHOWN_REPORT_ERRORS:
        return message
    return REPORT_FAILED


def _mark_failed(report_id: int, message: str) -> None:
    """把还停在"生成中"的报告记成失败，error_message 存 message（REPORT_INTERRUPTED / REPORT_FAILED）。

    请求被取消或出错时调用：另开一个会话，不碰请求自己的会话（FastAPI 可能正在另一个线程里关掉它）；
    只改仍是 generating 的记录，不会把刚写完的结果覆盖掉。
    """
    db = database.SessionLocal()
    try:
        db.query(Report).filter(
            Report.id == report_id, Report.status == ReportStatus.GENERATING
        ).update(
            {Report.status: ReportStatus.FAILED, Report.error_message: message},
            synchronize_session=False,
        )
        db.commit()
    except Exception:
        logger.exception("把报告记成失败时出错")
        db.rollback()
    finally:
        db.close()


class _ReportCreation:
    """generate_report 和建记录的线程之间的交接。

    建记录的线程停不下来：generate_report 被取消（包括事件循环退出时 asyncio.run 收尾取消所有任务）
    以后，记录可能才写进库。两边都在锁里先登记自己、再看对方，所以记录只由一边记成中断：
    线程提交后登记 report_id，看到 abandoned 就自己记；协程放弃时置 abandoned，看到 report_id 就由它记。
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.abandoned = False
        self.report_id: Optional[int] = None


# 停在"生成中"超过这么久就当作已经中断：生成一份报告最多几分钟（Dify 60 秒超时，加上查库）
STALE_REPORT_AGE = timedelta(minutes=15)


def mark_stale_reports(max_age: timedelta = STALE_REPORT_AGE) -> int:
    """把停在"生成中"超过 max_age 的报告记成中断，返回改了几条。

    进程被杀、OOM、旧版本留下的这种记录没人会再去改，不扫就一直显示"生成中"。
    截止时间按数据库自己的时钟算：created_at 是数据库填的，SQLite 的 CURRENT_TIMESTAMP 是 UTC，
    MySQL 的 NOW() 是会话时区，和应用服务器的时钟、时区不一定对得上。
    每个 worker 的调度器都会跑：UPDATE 只改仍是 generating 的旧记录，几个 worker 一起跑、跑几遍结果都一样。
    """
    db = database.SessionLocal()
    try:
        cutoff = db.scalar(select(func.now())) - max_age
        swept = db.query(Report).filter(
            Report.status == ReportStatus.GENERATING, Report.created_at < cutoff
        ).update(
            {Report.status: ReportStatus.FAILED, Report.error_message: REPORT_INTERRUPTED},
            synchronize_session=False,
        )
        db.commit()
        return swept
    finally:
        db.close()


def _storable_text(text: str) -> str:
    """换掉编码不成 UTF-8 的字符：Dify 的 JSON 里可以有单独的代理项（"\\ud800"），原样存库时提交会报错。"""
    return text.encode("utf-8", "replace").decode("utf-8")


# Report.content 是 Text，MySQL 上最多 65,535 字节（2 万来个汉字）：更长的回答写结果时报错，报告就成了"生成失败"。
# 存库前截到这么多字节，后面加一句说明
REPORT_CONTENT_MAX_BYTES = 60_000
REPORT_TRUNCATED_NOTE = "\n\n（报告内容过长，后面的部分已截断）"


def _capped_content(report_id: int, content: str) -> str:
    """正文超过 REPORT_CONTENT_MAX_BYTES 字节时截断、加上说明并写一条警告日志。content 要能编码成 UTF-8。"""
    data = content.encode("utf-8")
    if len(data) <= REPORT_CONTENT_MAX_BYTES:
        return content
    logger.warning("报告 %s 的内容有 %d 字节，超过 %d 字节，已截断", report_id, len(data), REPORT_CONTENT_MAX_BYTES)
    # 截在多字节字符中间时，末尾那半个字符解码时丢掉，留下的都是完整的字符
    return data[:REPORT_CONTENT_MAX_BYTES].decode("utf-8", "ignore") + REPORT_TRUNCATED_NOTE


# 正文超过这么多字节就不按 Markdown 渲染，转义后原样放进 <pre>：markdown-it 处理一长串 "*a_" 这类强调符号时
# 耗时随长度超线性增长（64 KB 约 0.4 秒，256 KB 要几十秒），预览、导出每次都要渲染。
# 新报告存库时已经截到 REPORT_CONTENT_MAX_BYTES 以内，MySQL 的 TEXT 也存不下更长的，只有 SQLite 上的旧记录会超
REPORT_HTML_RENDER_MAX_BYTES = 64 * 1024

# 字节数没超，markdown-it 的工作量也可能很大：十几 KB 的表格就要渲染几秒、多用几百 MB。下面任何一项超了，
# 正文同样转义后放进 <pre>（只有链接地址太长时，只是那个链接不生成）。行数、token、往前看这三项都是数出来的，
# 不看时钟：每项用到上限最多 0.15 秒左右，几项一起用满也不到 0.25 秒
# 一行最多这么多字节：一长串 "*a_" 这类配不上对的符号一个字节就是一个 token（每个两三百字节），解析一段时整段的都留着
REPORT_HTML_MAX_LINE_BYTES = 4 * 1024
# 一段（连着的几行）最多这么多字节：同上，十几行 4 KB 的 "*a_" 连成一段要多用 20 MB
REPORT_HTML_MAX_PARAGRAPH_BYTES = 8 * 1024
# 最多这么多行：markdown-it 每一行都要用好几条规则看看是不是另起一块，段落以 [ 开头时一行要 15 微秒。全是两个字节的
# 短行时 60 KB 有近 3 万行，要 0.45 秒。正常的报告几百行，60 KB 全是两列的短表格也才 3 千 2 百行
REPORT_HTML_MAX_LINES = 5_000
# 一次渲染最多生成这么多 token（块级的，加上段落、标题、表格格子里的），5 万个就要 18 MB 左右。markdown-it 把表格每行
# 补齐到表头的列数（每个表最多补 65,536 格），1.4 KB 的表就有近 20 万个；每行套 9 层的列表一行 37 个，60 KB 有 11 万个、
# 35 MB。正常的报告几千个（300 行的表格 5 千多个），60 KB 全是两列的短表格也才 3 万 2
REPORT_HTML_MAX_TOKENS = 50_000
# 一次渲染里 markdown-it 最多往前看这么多次（md.inline.skipToken：找链接文字的 ] 时每个位置看一次）：
# 一长串配不上的 "![][" 每个都要看到段尾，56 KB 要看 330 万次、渲染 1 秒。每规范化一个链接、图片的地址
# （md.normalizeLink）也算一次：套 20 层的图片每往前看一次就要规范化一个地址，比单纯往前看费事得多；
# 找地址的结尾时往后看的字符每 16 个也算一次（见 _destinations_within_budget）。
# 正常的报告几千次以内，60 KB 全是链接的表格也才 1 万 4
REPORT_HTML_MAX_LOOKAHEADS = 50_000
# 链接、图片的地址最长这么多字符：引用式链接每用一次就把定义里的地址复制一遍
REPORT_HTML_MAX_URL_LENGTH = 1024
# 渲染出的 HTML 最多占这么多字节内存：CPython 按字符串里最宽的字符给每个字符 1、2 或 4 字节，
# 整页只要有一个 emoji（&#128512; 这样的实体解出来的也算）就是 4 字节一个字符。
# 链接、图片的地址和标题（标题可以写好几行）加起来就超了的，渲染前就放弃
REPORT_HTML_MAX_OUTPUT_BYTES = 2 * 1024 * 1024
# 这次渲染已经生成了多少 token、往前看了多少次，记在 markdown-it 的 env 里（每次渲染一个新的 env）
_TOKENS_KEY = "report_tokens"
_LOOKAHEADS_KEY = "report_lookaheads"


class _MarkdownTooCostly(Exception):
    """正文按 Markdown 渲染太费事（超过上面某一项上限），改为转义后放进 <pre>。"""


def _count_tokens(env: dict, count: int) -> None:
    """这次渲染又生成了 count 个 token：加起来超过 REPORT_HTML_MAX_TOKENS 就放弃。"""
    env[_TOKENS_KEY] = env.get(_TOKENS_KEY, 0) + count
    if env[_TOKENS_KEY] > REPORT_HTML_MAX_TOKENS:
        raise _MarkdownTooCostly(f"超过 {REPORT_HTML_MAX_TOKENS} 个 token")


def _block_tokenize_within_budget(tokenize):
    """包一层 markdown-it 的块级 tokenize：行数超过 REPORT_HTML_MAX_LINES 就不解析，生成的块级 token 算进 token 数。

    在规则往 state 里加 token 的时候就数：表格规则把整个表建完才返回，一个表就可能有近 20 万个 token。
    引用、列表里的内容会拿同一个 state 再调 tokenize，只在最外层这次查行数、换 push。
    """

    def counted_tokenize(state, start_line, end_line):
        if "push" in vars(state):  # 引用、列表里面又调的：外层已经在数了
            return tokenize(state, start_line, end_line)
        if state.lineMax > REPORT_HTML_MAX_LINES:  # markdown-it 自己数的行（\r\n、\r 都算换行）
            raise _MarkdownTooCostly(f"超过 {REPORT_HTML_MAX_LINES} 行")
        push = state.push

        def counted_push(*args):
            _count_tokens(state.env, 1)
            return push(*args)

        state.push = counted_push
        try:
            return tokenize(state, start_line, end_line)
        finally:
            del state.push  # 换回 StateBlock 自己的 push

    return counted_tokenize


def _inline_parse_within_budget(parse):
    """包一层 markdown-it 的 md.inline.parse：每解析完一段（图片的说明文字也单独解析），这段的 token 算进 token 数。"""

    def counted_parse(src, md, env, tokens):
        before = len(tokens)
        parse(src, md, env, tokens)
        _count_tokens(env, len(tokens) - before)
        return tokens

    return counted_parse


def _count_lookahead(env: dict, count: int = 1) -> None:
    """又往前看了 count 次（规范化地址等也折算成次数）：这次渲染加起来超过 REPORT_HTML_MAX_LOOKAHEADS 次就放弃。"""
    env[_LOOKAHEADS_KEY] = env.get(_LOOKAHEADS_KEY, 0) + count
    if env[_LOOKAHEADS_KEY] > REPORT_HTML_MAX_LOOKAHEADS:
        raise _MarkdownTooCostly(f"往前看超过 {REPORT_HTML_MAX_LOOKAHEADS} 次（配不上的括号、套着的链接太多）")


def _lookaheads_within_budget(skip_token):
    """包一层 markdown-it 的 md.inline.skipToken：每往前看一次都算数。"""

    def counted_skip_token(state):
        _count_lookahead(state.env)
        return skip_token(state)

    return counted_skip_token


# 链接地址（不带尖括号的）在空白、控制字符处结束，反斜杠转义的除外
_LINK_DESTINATION_RUN = re.compile(r"(?:\\[^ ]|[^\\\x00-\x20\x7f]|\\)*")


def _destinations_within_budget(parse_link_destination, env: dict):
    """包一层 markdown-it 的 parseLinkDestination：找链接地址的结尾时往后看的字符，每 16 个算往前看一次。

    "](" 后面的地址要一个字符一个字符往后找，没配对的 ( 套到 33 层才放弃：一长串 "![](" 每个都要往后找一百多个
    字符，这些都不经过 skipToken，56 KB 要 0.6 秒。没找到结尾时不知道找了多远，按一直找到空白为止算。
    """

    def counted_parse_link_destination(string, pos, maximum):
        result = parse_link_destination(string, pos, maximum)
        end = result.pos if result.ok else _LINK_DESTINATION_RUN.match(string, pos, maximum).end()
        _count_lookahead(env, (end - pos) // 16)
        return result

    return counted_parse_link_destination


def _join_text_fragments(state) -> None:
    """代替 markdown-it 的 fragments_join（inline 的 ruler2 的最后一步），结果一样：每串相邻的文字 token
    合并进最后那个，每个 token 的 level 重新算。

    markdown-it 自己的每合并一个都把合并好的前缀存进下一个 token，整串处理完才删掉，内存随长度平方增长：
    两行 4 KB 的 "*a_"，开头有个 emoji 就多用 67 MB。这里每串只拼一次。
    """
    tokens = state.tokens
    level = 0
    kept = []
    texts = []  # 正在合并的这串文字
    for i, token in enumerate(tokens):
        if token.nesting < 0:
            level -= 1  # 闭合标签
        token.level = level
        if token.nesting > 0:
            level += 1  # 开标签
        if token.type == "text" and i + 1 < len(tokens) and tokens[i + 1].type == "text":
            texts.append(token.content)
            continue
        if texts:
            texts.append(token.content)
            token.content = "".join(texts)
            texts = []
        kept.append(token)
    tokens[:] = kept  # 原地改：state.tokens 就是 inline token 的 children


def _check_paragraph_sizes(state) -> None:
    """markdown-it 的 core 规则，排在 inline 前面：有一段（标题、表格的格子也算）文字太长就不往下解析。"""
    for token in state.tokens:
        if token.type == "inline" and len(token.content.encode("utf-8", "replace")) > REPORT_HTML_MAX_PARAGRAPH_BYTES:
            raise _MarkdownTooCostly(f"有一段超过 {REPORT_HTML_MAX_PARAGRAPH_BYTES} 字节")


def _render_report_markdown(content: str) -> str:
    """把报告正文按 Markdown 渲染成 HTML：原始 HTML 一律转义，javascript: 之类的链接不生成。

    工作量超过上面的上限时抛 _MarkdownTooCostly；没装 markdown-it-py 时抛 ImportError。
    """
    if max(map(len, content.encode("utf-8", "replace").split(b"\n"))) > REPORT_HTML_MAX_LINE_BYTES:
        raise _MarkdownTooCostly(f"有一行超过 {REPORT_HTML_MAX_LINE_BYTES} 字节")

    from markdown_it import MarkdownIt
    from markdown_it.common.utils import escapeHtml

    md = MarkdownIt("commonmark", {"html": False}).enable("table")
    env: dict = {}
    validate_link = md.validateLink
    md.validateLink = lambda url: len(url) <= REPORT_HTML_MAX_URL_LENGTH and validate_link(url)
    normalize_link = md.normalizeLink

    def counted_normalize_link(url: str) -> str:
        _count_lookahead(env)  # 规范化一个地址也算往前看一次，见 REPORT_HTML_MAX_LOOKAHEADS
        return normalize_link(url)

    md.normalizeLink = counted_normalize_link
    helpers = md.helpers  # markdown-it 的 helpers 是全局共用的模块，换一份这个 md 自己的再改
    md.helpers = SimpleNamespace(**{name: getattr(helpers, name) for name in helpers.__all__})
    md.helpers.parseLinkDestination = _destinations_within_budget(helpers.parseLinkDestination, env)
    md.block.tokenize = _block_tokenize_within_budget(md.block.tokenize)
    md.inline.parse = _inline_parse_within_budget(md.inline.parse)
    md.inline.skipToken = _lookaheads_within_budget(md.inline.skipToken)
    md.inline.ruler2.at("fragments_join", _join_text_fragments)
    md.core.ruler.before("inline", "report_paragraph_sizes", _check_paragraph_sizes)

    tokens = md.parse(content, env)
    # 引用式链接的每一处在解析结果里都指向定义里的同一个地址、标题，渲染时才每处复制一遍：先算算要复制多少字节。
    # 按渲染时写出来的算：转义以后的（" 变成 6 个字符的 &quot;；地址解析时已经百分号编码过，只有 & 会变长），
    # 每个字符按最宽的 4 字节算。超了就不往下算，不用把几千处都转义一遍
    copied = 0
    for value in (value for token in tokens for child in token.children or () for value in child.attrs.values()):
        copied += 4 * len(escapeHtml(str(value)))
        if copied > REPORT_HTML_MAX_OUTPUT_BYTES:
            raise _MarkdownTooCostly(f"里的链接每一处的地址、标题加起来超过 {REPORT_HTML_MAX_OUTPUT_BYTES} 字节")
    rendered = md.renderer.render(tokens, md.options, env)
    if sys.getsizeof(rendered) > REPORT_HTML_MAX_OUTPUT_BYTES:  # 这个字符串实际占的内存
        raise _MarkdownTooCostly(f"渲染出的 HTML 超过 {REPORT_HTML_MAX_OUTPUT_BYTES} 字节")
    return rendered


REPORT_PROMPT = """请根据以下数据生成一份专业的分析报告：

## 用户查询
{query}

## 实时数据
{context}

## 报告要求
1. 使用清晰的标题和段落结构
2. 包含数据摘要和关键发现
3. 提供可操作的建议
4. 使用 Markdown 格式
5. 数据准确，不要编造

请生成报告："""


class ReportService:
    """报告生成服务"""
    
    def __init__(self, db: Session):
        self.db = db
        self.dify = get_dify_service()
        self.analyzer = InventoryAnalyzer(db)
    
    async def generate_report(
        self, 
        user_id: int, 
        query: str, 
        title: Optional[str] = None
    ) -> Report:
        """
        生成 AI 报告
        
        1. 创建报告记录 (generating 状态)，查实时数据、拼好提示词
        2. 调用 Dify AI 生成报告
        3. 更新报告内容和状态

        查库都是同步阻塞的，第 1、3 步放进线程池，数据库慢时不卡住事件循环；
        等 Dify（可能要几十秒）之前连接已经还回连接池，不会一边等一边占着连接。
        线程里的每一步都开自己的会话，不碰 self.db：请求被取消时 FastAPI 会关掉请求的会话
        （可能就在事件循环线程上），线程还在用它的话，连接会带着没跑完的语句还回连接池，结果也写不回去。
        中途被取消（比如服务重启；以后加了会在断开时取消请求的中间件也一样）时报告记成中断，
        出了意料之外的错记成失败，不会一直停在"生成中"。
        """
        creation = _ReportCreation()
        try:
            report_id = await asyncio.to_thread(self._create_report, user_id, query, title, creation)
        except BaseException:
            # 建记录时就被取消：线程停不下来，记录可能随后才写进库。在锁里和线程交接（见 _ReportCreation）：
            # 线程已经登记了 id 就由这里记成中断，否则线程提交后看到 abandoned 自己记
            # （事件循环退出时这里没法再等线程跑完）。建记录本身出错时没有 id，不用记
            with creation.lock:
                creation.abandoned = True
                report_id = creation.report_id
            if report_id is not None:
                await asyncio.shield(asyncio.to_thread(_mark_failed, report_id, REPORT_INTERRUPTED))
            raise
        try:
            prompt = await asyncio.to_thread(self._build_prompt, query)
            if prompt is None:
                answer, error = None, REPORT_DATA_UNAVAILABLE
            else:
                # 上下文已经拼进 prompt
                result = await self.dify.chat(message=prompt, user_id=str(user_id), context=None)
                answer, error = result.get("answer"), result.get("error")
            return await asyncio.to_thread(self._finish_report, report_id, answer, error)
        except Exception:
            logger.exception("生成报告时出错，报告记成失败")
            await asyncio.shield(asyncio.to_thread(_mark_failed, report_id, REPORT_FAILED))
            raise
        except BaseException:
            # 被取消。shield：取消还会再打断这次 await，但线程里的更新照样做完
            await asyncio.shield(asyncio.to_thread(_mark_failed, report_id, REPORT_INTERRUPTED))
            raise

    def _create_report(
        self, user_id: int, query: str, title: Optional[str], creation: _ReportCreation
    ) -> int:
        """建一条"生成中"的报告记录，返回它的 id。在线程池里跑，用自己的会话。

        提交后马上在锁里登记 id：generate_report 已经放弃（被取消）的话，由这里把记录记成中断。
        """
        db = database.SessionLocal()
        try:
            report = Report(
                user_id=user_id,
                title=title or query[:50] + ('...' if len(query) > 50 else ''),
                query=query,
                status=ReportStatus.GENERATING
            )
            db.add(report)
            db.flush()
            report_id = report.id
            db.commit()
            with creation.lock:
                creation.report_id = report_id
                abandoned = creation.abandoned
        finally:
            db.close()
        if abandoned:
            _mark_failed(report_id, REPORT_INTERRUPTED)
        return report_id

    def _build_prompt(self, query: str) -> Optional[str]:
        """查实时数据、拼提示词；查数据失败时返回 None。

        在线程池里跑，用自己的会话，查完就关掉：连接还回连接池，等 Dify 时不占着。
        """
        db = database.SessionLocal()
        try:
            context = InventoryAnalyzer(db).query_by_intent(query)
        except Exception:
            logger.exception("生成报告时查询实时数据失败")
            return None
        finally:
            db.close()
        return REPORT_PROMPT.format(query=query, context=context)

    def _finish_report(self, report_id: int, answer: Any, error: Optional[str]) -> Report:
        """把生成结果写回报告记录。answer 是 Dify 返回的原值，不一定是文本。

        在线程池里跑，用自己的会话。返回写好的记录：已经和会话脱离、列都读好了，
        路由在事件循环上直接拿它生成响应，不会再查库。
        """
        if error is None and not (isinstance(answer, str) and answer.strip()):
            logger.error("Dify 返回的报告内容为空或不是文本: %s", type(answer).__name__)
            error = REPORT_EMPTY_ANSWER
        if error is None:
            content = _capped_content(report_id, _storable_text(answer))
            values = {
                Report.content: content,
                Report.summary: self._extract_summary(content),
                Report.status: ReportStatus.COMPLETED,
                # 和 created_at（数据库填的）用同一个时钟：应用服务器的 datetime.now() 和数据库可能差几个时区
                Report.completed_at: func.now(),
                # 请求被取消时 _mark_failed 可能抢先写了"中断"，结果既然写成了就清掉它。
                # 用显式 UPDATE 一定写上这一列：ORM 先读后改的话，读到 None 再赋 None 不算变化，会被漏掉
                Report.error_message: None,
            }
        else:
            # DifyService 只放固定的提示语；万一不是，也不把原文存进去
            values = {Report.status: ReportStatus.FAILED, Report.error_message: public_report_error(str(error))}
        db = database.SessionLocal()
        try:
            db.query(Report).filter(Report.id == report_id).update(values, synchronize_session=False)
            db.commit()
            # 提交后再读：读到的列不会过期，close() 以后脱离会话照样能用；completed_at 也是库里存的值
            return db.get_one(Report, report_id)
        finally:
            db.close()
    
    def _extract_summary(self, content: str, max_length: int = 200) -> str:
        """从报告内容中提取摘要"""
        # 简单实现：取第一段非标题内容
        lines = content.split('\n')
        for line in lines:
            line = line.strip()
            if line and not line.startswith('#'):
                return line[:max_length] + ('...' if len(line) > max_length else '')
        return content[:max_length]
    
    def get_user_reports(
        self, 
        user_id: int, 
        skip: int = 0, 
        limit: int = 20,
        include_deleted: bool = False
    ) -> List[Report]:
        """获取用户的报告列表"""
        query = self.db.query(Report).filter(Report.user_id == user_id)
        if not include_deleted:
            query = query.filter(Report.is_deleted == False)
        return query.order_by(desc(Report.created_at)).offset(skip).limit(limit).all()
    
    def get_report(self, report_id: int, user_id: int) -> Optional[Report]:
        """获取单个报告"""
        return self.db.query(Report).filter(
            Report.id == report_id,
            Report.user_id == user_id,
            Report.is_deleted == False
        ).first()
    
    def star_report(self, report_id: int, user_id: int, starred: bool = True) -> Optional[Report]:
        """收藏/取消收藏报告"""
        report = self.get_report(report_id, user_id)
        if report:
            report.is_starred = starred
            self.db.commit()
            self.db.refresh(report)
        return report
    
    def delete_report(self, report_id: int, user_id: int) -> bool:
        """软删除报告"""
        report = self.get_report(report_id, user_id)
        if report:
            report.is_deleted = True
            self.db.commit()
            return True
        return False
    
    def export_report_markdown(self, report: Report) -> str:
        """导出报告为 Markdown"""
        return f"""# {report.title}

**生成时间**: {report.created_at.strftime('%Y-%m-%d %H:%M')}
**查询**: {report.query}

---

{report.content}
"""
    
    def export_report_html(self, report: Report) -> str:
        """导出报告为 HTML（预览也用它）。

        正文是大模型写的，标题、查询是用户填的，页面又和前端同源（登录 token 在 localStorage 里）：
        Markdown 里的原始 HTML 一律转义、javascript: 之类的链接不生成，插进模板的值也都要转义。
        只有正文按 Markdown 渲染；标题、生成时间、查询是普通文本，转义后直接放进页面。
        正文太长、渲染太费事（见 _render_report_markdown）时转义后放进 <pre>。
        """
        content = report.content or ""
        html_content = None
        if len(content.encode("utf-8", "replace")) <= REPORT_HTML_RENDER_MAX_BYTES:
            try:
                html_content = _render_report_markdown(content)
            except _MarkdownTooCostly as exc:
                # 只记原因的文字：异常带着 traceback，留在日志记录里会把整个解析状态一起留住
                logger.info("报告 %s 的正文%s，不渲染 Markdown，改为显示原文", report.id, str(exc))
            except Exception:
                # 没装 markdown-it-py（ImportError）或渲染出错：原文转义后放进 <pre>，预览、导出不能 500
                logger.exception("报告 Markdown 转 HTML 失败，改为显示原文")
        else:
            logger.info("报告 %s 的正文超过 %d 字节，不渲染 Markdown，改为显示原文", report.id, REPORT_HTML_RENDER_MAX_BYTES)
        if html_content is None:
            html_content = f"<pre>{html.escape(content)}</pre>"
        title = html.escape(report.title)

        return f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <title>{title}</title>
    <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; max-width: 800px; margin: 0 auto; padding: 20px; }}
        h1 {{ color: #1a1a1a; }}
        h2, h3 {{ color: #333; }}
        table {{ border-collapse: collapse; width: 100%; margin: 20px 0; }}
        th, td {{ border: 1px solid #ddd; padding: 8px; text-align: left; }}
        th {{ background-color: #f5f5f5; }}
        code {{ background-color: #f5f5f5; padding: 2px 5px; border-radius: 3px; }}
    </style>
</head>
<body>
<h1>{title}</h1>
<p><strong>生成时间</strong>: {html.escape(report.created_at.strftime('%Y-%m-%d %H:%M'))}</p>
<p><strong>查询</strong>: {html.escape(report.query)}</p>
<hr>
{html_content}
</body>
</html>"""


class InsightService:
    """洞察分析服务"""
    
    def __init__(self, db: Session):
        self.db = db
        self.analyzer = InventoryAnalyzer(db)
    
    def generate_insights(self) -> List[AIInsight]:
        """
        自动生成洞察
        
        分析库存、销售等数据，生成智能洞察
        """
        insights = []
        
        # 1. 低库存预警
        low_stock_items = self.analyzer.get_low_stock_items(limit=5)
        for item in low_stock_items:
            insights.append(AIInsight(
                type=InsightType.WARNING,
                priority=InsightPriority.HIGH if item['shortage'] > 10 else InsightPriority.MEDIUM,
                title=f"低库存预警: {item['product_name']}",
                message=f"产品 {item['product_name']} (SKU: {item['sku']}) 当前库存 {item['current_stock']} 件，低于最低库存线 {item['min_stock_level']} 件，缺口 {item['shortage']} 件。建议尽快补货。",
                related_product_id=None  # 可以通过 SKU 查找
            ))
        
        # 2. 销售趋势洞察
        try:
            trend = self.analyzer.get_sales_trend(days=7)
            if trend['total_orders'] > 0:
                avg_daily = trend['total_orders'] / 7
                insights.append(AIInsight(
                    type=InsightType.TREND,
                    priority=InsightPriority.MEDIUM,
                    title="销售趋势分析",
                    message=f"近7天共产生 {trend['total_orders']} 笔订单，总收入 ¥{trend['total_revenue']:,.2f}，日均订单 {avg_daily:.1f} 笔。"
                ))
        except:
            pass
        
        # 3. 仓库库存分布建议
        warehouse_stats = self.analyzer.get_inventory_by_warehouse()
        if len(warehouse_stats) > 1:
            max_wh = max(warehouse_stats, key=lambda x: x['total_quantity'])
            min_wh = min(warehouse_stats, key=lambda x: x['total_quantity'])
            if max_wh['total_quantity'] > min_wh['total_quantity'] * 3:
                insights.append(AIInsight(
                    type=InsightType.SUGGESTION,
                    priority=InsightPriority.LOW,
                    title="库存分布优化建议",
                    message=f"仓库 {max_wh['warehouse']} 库存量 ({max_wh['total_quantity']} 件) 远高于 {min_wh['warehouse']} ({min_wh['total_quantity']} 件)，建议考虑调拨部分库存以平衡各仓库负载。"
                ))
        
        return insights
    
    def get_user_insights(
        self, 
        user_id: Optional[int] = None,
        include_handled: bool = False,
        limit: int = 10
    ) -> List[AIInsight]:
        """获取洞察列表"""
        query = self.db.query(AIInsight)
        
        if user_id:
            query = query.filter(
                (AIInsight.user_id == user_id) | (AIInsight.user_id == None)
            )
        
        if not include_handled:
            query = query.filter(AIInsight.is_handled == False)
        
        # 过滤过期的洞察
        query = query.filter(
            (AIInsight.expires_at == None) | (AIInsight.expires_at > datetime.now())
        )
        
        return query.order_by(
            desc(AIInsight.priority == InsightPriority.HIGH),
            desc(AIInsight.created_at)
        ).limit(limit).all()
    
    def mark_insight_handled(
        self, 
        insight_id: int, 
        user_id: int
    ) -> Optional[AIInsight]:
        """标记洞察为已处理"""
        insight = self.db.query(AIInsight).filter(AIInsight.id == insight_id).first()
        if insight:
            insight.is_handled = True
            insight.handled_at = datetime.now()
            insight.handled_by = user_id
            self.db.commit()
            self.db.refresh(insight)
        return insight
    
    def save_insights(self, insights: List[AIInsight]) -> List[AIInsight]:
        """保存洞察到数据库"""
        for insight in insights:
            # 设置过期时间 (7天后)
            insight.expires_at = datetime.now() + timedelta(days=7)
            self.db.add(insight)
        self.db.commit()
        return insights
