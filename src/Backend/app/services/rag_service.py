"""
RAG 服务入口（向后兼容封装）
=============================

历史上别处用的是 `rag_service.query(question, top_k)`，所以这里保留同名接口，
但内部已经换成了 `app.services.rag` 里**真正的 RAG 引擎**
（切块→向量→向量库检索→增强→生成）。调用方无需任何改动。

知识库有两个来源（都在 `app/data/rag/` 下）：
  - `warehouse_knowledge.json`：手写的短条目，一条就是一个知识块；
  - `docs/*.md`、`docs/*.txt` ：整篇文档，加载时自动切块。
改完知识库不用重启服务：每个进程下次用到索引时会发现文件改过（修改时间/大小变了），
自动重建；想立刻生效并看到文件有没有问题，调用 `POST /api/v1/ai/rag/reindex`。
重建失败时继续用旧索引，并在冷却时间内不再重试（嵌入接口挂了时不让每个请求都排队重建）。

三种运行档位（在 .env 里配置，默认全离线、零费用）：
  1. 默认                  ：TF-IDF 检索 + 抽取式回答（离线、能跑、便于学习）
  2. RAG_EMBEDDING=openai  ：换成语义向量检索（更聪明，需 OPENAI_API_KEY）
  3. RAG_GENERATE=openai   ：再让大模型基于检索资料生成自然语言答案（真·RAG 全流程）
档位 2/3 走 OpenAI 格式的接口；国内可用 OPENAI_BASE_URL 指向兼容服务。

具体每一步的原理见 `app/services/rag/` 各文件，以及
`Documents/docs/RAG学习指南.md`。想亲眼看每一步的中间结果：
`python scripts/rag_demo.py "你的问题"`。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .rag import RAGEngine, get_embedder, load_documents
from .rag.chunking import DOC_SUFFIXES
from .rag.config import rag_setting

logger = logging.getLogger(__name__)

DATA_DIR = Path(__file__).resolve().parent.parent / "data" / "rag"
DATA_PATH = DATA_DIR / "warehouse_knowledge.json"
DOCS_DIR = DATA_DIR / "docs"

# 建索引失败后多久内不再重试（期间直接报上次的错误）
BUILD_RETRY_SECONDS = 30.0

# 知识文件的"指纹"：每个文件的 (路径, 修改时间, 大小)
Fingerprint = Tuple[Tuple[str, Optional[int], Optional[int]], ...]


@dataclass
class _BuildFailure:
    """上一次建索引失败的记录：针对哪一版文件、什么时候、什么错误。"""

    fingerprint: Fingerprint
    at: float
    error: Exception

    def in_cooldown(self, fingerprint: Fingerprint) -> bool:
        return fingerprint == self.fingerprint and time.monotonic() - self.at < BUILD_RETRY_SECONDS

    def fresh_error(self) -> Exception:
        """冷却期内每次抛一个新的异常（同一个异常对象被多个线程反复抛出，回溯会越叠越长）。"""
        if isinstance(self.error, ValueError):
            return ValueError(str(self.error))  # 知识文件的问题：原样报出是哪个文件
        return RuntimeError(f"知识库索引构建失败（{type(self.error).__name__}），稍后会自动重试")


def _build_generator() -> Optional[Callable[[str], str]]:
    """可选的"生成"环节。默认 None（抽取式兜底）。
    设置 RAG_GENERATE=openai 且配了 OPENAI_API_KEY 时，启用大模型生成。"""
    if str(rag_setting("RAG_GENERATE") or "off").lower() != "openai":
        return None

    api_key = rag_setting("OPENAI_API_KEY")
    if not api_key:
        return None

    import openai

    client = openai.OpenAI(
        api_key=api_key,
        base_url=rag_setting("OPENAI_BASE_URL") or None,
        timeout=30.0,
        max_retries=1,
    )
    model = rag_setting("RAG_CHAT_MODEL") or "gpt-4o-mini"

    def generate(prompt: str) -> str:
        resp = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=400,
        )
        return resp.choices[0].message.content or ""

    return generate


def _configured_min_score() -> Optional[float]:
    """RAG_MIN_SCORE 没配就返回 None，让引擎用嵌入器自带的默认门槛。"""
    raw = rag_setting("RAG_MIN_SCORE")
    return None if raw in (None, "") else float(raw)


class SimpleRAGService:
    """名字保留以兼容旧调用，内部已是真正的 RAG 引擎。

    采用懒加载：进程启动时不做任何重活，第一次用到时才建索引，
    避免拖慢应用启动、也避免在无网络时因建索引而崩溃。之后每次用到时比对知识文件的
    指纹，文件改过就重建（多 worker 部署时，每个进程各自发现、各自重建）。
    """

    def __init__(
        self,
        knowledge_path: Optional[str | Path] = None,
        docs_dir: Optional[str | Path] = None,
    ) -> None:
        self.knowledge_path = Path(knowledge_path) if knowledge_path else DATA_PATH
        self.docs_dir = Path(docs_dir) if docs_dir else DOCS_DIR
        self._engine: Optional[RAGEngine] = None
        self._built_fingerprint: Optional[Fingerprint] = None
        self._last_failure: Optional[_BuildFailure] = None
        # 检索在线程池里执行：多个请求同时发现要建索引时，只让一个去建
        self._build_lock = threading.Lock()

    def _fingerprint(self) -> Fingerprint:
        """知识文件的 (路径, 修改时间, 大小)。变了就说明有人改过知识库。"""
        paths = [self.knowledge_path]
        try:
            if self.docs_dir.is_dir():
                paths += sorted(p for p in self.docs_dir.iterdir() if p.suffix.lower() in DOC_SUFFIXES)
        except OSError:
            paths.append(self.docs_dir)  # 目录读不了：建索引时会报出具体错误
        entries = []
        for path in paths:
            try:
                stat = path.stat()
                entries.append((str(path), stat.st_mtime_ns, stat.st_size))
            except OSError:
                entries.append((str(path), None, None))
        return tuple(entries)

    def _load_chunks(self) -> List[Dict[str, Any]]:
        """加载知识库 = JSON 手写条目 + docs 目录下切好块的文档。

        想扩充知识：往 JSON 里加条目，或往 docs/ 里丢 .md/.txt 文件，无需改代码。
        """
        chunks: List[Dict[str, Any]] = []
        if self.knowledge_path.exists():
            name = self.knowledge_path.name
            try:
                # utf-8-sig：兼容 Windows 记事本保存时加的 BOM
                entries = json.loads(self.knowledge_path.read_text(encoding="utf-8-sig"))
            except UnicodeDecodeError as exc:
                raise ValueError(f"{name} 不是 UTF-8 编码，请另存为 UTF-8") from exc
            except json.JSONDecodeError as exc:
                raise ValueError(f"{name} 不是合法 JSON（第 {exc.lineno} 行）: {exc.msg}") from exc
            except OSError as exc:
                raise ValueError(f"{name} 无法读取: {exc.strerror or exc}") from exc
            if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
                raise ValueError(f"{name} 顶层必须是由对象组成的数组")
            for entry in entries:
                chunks.append({**entry, "source": name})
        chunks.extend(load_documents(self.docs_dir))
        return chunks

    def _build_engine(self) -> RAGEngine:
        engine = RAGEngine(
            embedder=get_embedder(),
            generator=_build_generator(),
            min_score=_configured_min_score(),
        )
        engine.build_index(self._load_chunks())
        return engine

    @property
    def engine(self) -> RAGEngine:
        """当前索引；知识文件改过就先重建。重建失败时继续用旧索引。"""
        current = self._engine
        if current is not None and self._fingerprint() == self._built_fingerprint:
            return current
        if current is None:
            self._build_lock.acquire()  # 还没有索引：只能等别的线程建完
        elif not self._build_lock.acquire(blocking=False):
            return current  # 别的线程正在重建：先用旧索引，不排队
        try:
            return self._refresh()
        finally:
            self._build_lock.release()

    def _refresh(self) -> RAGEngine:
        """按需重建索引（调用方持有 _build_lock）。"""
        fingerprint = self._fingerprint()
        current = self._engine
        if current is not None and fingerprint == self._built_fingerprint:
            return current
        failure = self._last_failure
        if failure is not None and failure.in_cooldown(fingerprint):
            # 同一版文件刚失败过：不重试（嵌入接口挂了时，每次重试都要等十几秒）
            if current is not None:
                return current
            raise failure.fresh_error()
        try:
            return self._install(fingerprint)
        except Exception:
            if current is None:
                raise
            logger.exception("知识库文件有改动，但重建索引失败，继续使用旧索引")
            return current

    def _install(self, fingerprint: Fingerprint) -> RAGEngine:
        """建新索引并替换旧索引（调用方持有 _build_lock）；失败时记下来，旧索引不动。"""
        try:
            engine = self._build_engine()
        except Exception as exc:
            self._last_failure = _BuildFailure(fingerprint, time.monotonic(), exc)
            raise
        self._engine = engine
        self._built_fingerprint = fingerprint
        self._last_failure = None
        return engine

    @property
    def has_index(self) -> bool:
        """是否已经有一份可用的索引（重建失败时据此告诉用户旧索引还在不在）。"""
        return self._engine is not None

    def query(self, question: str, top_k: int = 3) -> Dict[str, Any]:
        """返回 {answer, sources, prompt}。与旧接口字段兼容（多了个 prompt 便于调试）。"""
        return self.engine.answer(question, top_k=top_k)

    def retrieve(self, question: str, top_k: int = 3) -> List[Dict[str, Any]]:
        """仅执行检索，供 Dify 对话上下文注入，避免重复调用生成模型。"""
        return self.engine.retrieve(question, top_k=top_k)

    def reindex(self) -> None:
        """立即重建索引（不受失败冷却限制），并把知识文件的问题报出来。

        先建新索引、成功后再替换：知识文件有问题时抛 ValueError，旧索引继续可用。
        和懒加载用同一把锁，两者排队进行，后完成的旧数据不会覆盖新索引。
        """
        with self._build_lock:
            self._install(self._fingerprint())

    def status(self) -> Dict[str, Any]:
        """当前索引概况：多少个知识块、来自哪些文件、用的什么嵌入器。"""
        engine = self.engine
        per_source = Counter(item.metadata.get("source", "") for item in engine.store.items)
        status: Dict[str, Any] = {
            "chunks": len(engine.store),
            "sources": dict(per_source),
            "embedder": engine.embedder.name,
            "generate": "openai" if engine.generator is not None else "off",
            "min_score": engine.min_score,
        }
        failure = self._last_failure
        if failure is not None:
            # 知识文件改过但重建失败：上面是旧索引的概况。
            # 任何登录用户都能看状态：知识文件的问题原样给出（写明是哪个文件），
            # 其他错误（嵌入接口报错可能带密钥片段、服务器路径）只给错误类型，详情在服务器日志里
            status["last_build_error"] = str(failure.fresh_error())
        return status


rag_service = SimpleRAGService()
