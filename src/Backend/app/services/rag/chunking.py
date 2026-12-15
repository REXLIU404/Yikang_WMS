"""
RAG 第 0 步：切块（Chunking）—— 把长文档切成适合检索的小段
==============================================================

为什么要切块？
  1. **检索更准**：一篇 3000 字的制度里只有一句话回答了用户的问题。如果整篇当一条
     去算相似度，那句话的"信号"会被其余 2990 字稀释掉，很难排到前面。
  2. **省上下文**：检索到的内容要塞进提示词喂给大模型。塞一小段比塞整篇便宜、
     也更不容易让模型分心。

两个关键参数（做任何 RAG 都会遇到）：
  - chunk_size：每块最多多少个字符。太大 → 稀释；太小 → 一句话被拆散、丢上下文。
  - overlap   ：相邻两块重叠多少字符。重叠是为了不让"恰好落在切口上"的信息被切断。

本文件的做法（简单、可解释）：
  1. Markdown 文档先按标题拆成小节——标题本身就是作者划好的语义边界；
  2. 小节太长时，再按**句子**装箱：一句一句往块里放，放不下就开新块，
     新块开头带上前一块末尾的几句（overlap）；
  3. 单句比 chunk_size 还长时，才按字符硬切。

知识库目录 `app/data/rag/docs/` 下的 .md / .txt 文件会被自动加载。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# 在句末标点或换行"之后"切一刀（标点留在前一句里）
_SENTENCE_END = re.compile(r"(?<=[。！？!?；;\n])")
_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
# <!-- 备注 --> 是写给维护者看的，不是知识，入库前去掉
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)

DEFAULT_CHUNK_SIZE = 300
DEFAULT_OVERLAP = 50
# docs 目录里会被当成知识文档加载的文件类型（rag_service 判断文件有没有改动时也用它）
DOC_SUFFIXES = frozenset({".md", ".txt"})


def _hard_cut(sentence: str, chunk_size: int, overlap: int) -> List[str]:
    """超长的一句话：按固定窗口滑动硬切，窗口之间重叠 overlap 个字符。"""
    pieces: List[str] = []
    start = 0
    while True:
        pieces.append(sentence[start:start + chunk_size])
        if start + chunk_size >= len(sentence):
            return pieces
        start += chunk_size - overlap


def _tail_within(pieces: List[str], limit: int) -> List[str]:
    """从末尾往前取若干句，总长度不超过 limit——它们就是带进下一块的"重叠"。"""
    tail: List[str] = []
    total = 0
    for piece in reversed(pieces):
        if total + len(piece) > limit:
            break
        tail.insert(0, piece)
        total += len(piece)
    return tail


def split_text(
    text: str,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    overlap: int = DEFAULT_OVERLAP,
) -> List[str]:
    """把一段文本切成若干块，每块不超过 chunk_size 个字符。"""
    if chunk_size <= 0:
        raise ValueError("chunk_size 必须大于 0")
    if overlap < 0 or overlap >= chunk_size:
        raise ValueError("overlap 必须满足 0 <= overlap < chunk_size")

    # 先切成句子；超长的句子硬切，保证每个片段都装得进一块
    pieces: List[str] = []
    for sentence in _SENTENCE_END.split(text):
        if not sentence.strip():
            continue
        if len(sentence) > chunk_size:
            pieces.extend(_hard_cut(sentence, chunk_size, overlap))
        else:
            pieces.append(sentence)

    # 按句装箱
    chunks: List[str] = []
    current: List[str] = []
    for piece in pieces:
        if current and sum(map(len, current)) + len(piece) > chunk_size:
            chunks.append("".join(current))
            current = _tail_within(current, overlap)
            if sum(map(len, current)) + len(piece) > chunk_size:
                current = []  # 带上重叠就装不下新句子了，那就不带
        current.append(piece)
    if current:
        chunks.append("".join(current))

    return [chunk.strip() for chunk in chunks if chunk.strip()]


def split_markdown(text: str, default_title: str) -> Tuple[str, List[Tuple[Optional[str], str]]]:
    """按 Markdown 标题拆小节，返回 (文档标题, [(小节标题, 正文), ...])。

    第一个一级标题 `# xxx` 当作文档标题；没有就用 default_title（文件名）。
    一级标题下、第一个小节之前的正文，小节标题记为 None。
    """
    doc_title = default_title
    sections: List[Tuple[Optional[str], str]] = []
    current_title: Optional[str] = None
    buffer: List[str] = []
    seen_h1 = False

    def flush() -> None:
        body = "\n".join(buffer).strip()
        if body:
            sections.append((current_title, body))

    for line in text.splitlines():
        match = _HEADING.match(line)
        if not match:
            buffer.append(line)
            continue
        flush()
        buffer = []
        level, heading = len(match.group(1)), match.group(2)
        if level == 1 and not seen_h1:
            doc_title, seen_h1, current_title = heading, True, None
        else:
            current_title = heading
    flush()
    return doc_title, sections


def load_documents(
    docs_dir: str | Path,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    overlap: int = DEFAULT_OVERLAP,
) -> List[Dict[str, Any]]:
    """读取目录下所有 .md / .txt 文档并切块。

    返回的每一块和 warehouse_knowledge.json 里的条目同一个形状
    （id / title / category / content），外加 source 记录它来自哪个文件，
    所以引擎不需要关心一条知识是手写条目还是文档切出来的。
    """
    docs_dir = Path(docs_dir)
    if not docs_dir.is_dir():
        return []

    try:
        paths = sorted(docs_dir.iterdir())
    except OSError as exc:
        # 和读单个文件出错一样报成 ValueError：写明是哪个目录（不带服务器上的完整路径）
        raise ValueError(f"{docs_dir.name} 目录无法读取: {exc.strerror or type(exc).__name__}") from exc

    chunks: List[Dict[str, Any]] = []
    for path in paths:
        suffix = path.suffix.lower()
        if not path.is_file() or suffix not in DOC_SUFFIXES:
            continue
        try:
            # utf-8-sig：Windows 记事本"另存为 UTF-8"会在文件头加 BOM，读的时候去掉
            raw = path.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ValueError(f"{path.name} 不是 UTF-8 编码，请另存为 UTF-8") from exc
        except OSError as exc:
            raise ValueError(f"{path.name} 无法读取: {exc.strerror or exc}") from exc
        text = _HTML_COMMENT.sub("", raw)
        if suffix == ".md":
            doc_title, sections = split_markdown(text, default_title=path.stem)
        else:
            doc_title, sections = path.stem, [(None, text)]

        index = 0
        for section_title, body in sections:
            # 标题也会参与向量化（见 engine.build_index），带上文档名能帮助检索
            title = f"{doc_title} / {section_title}" if section_title else doc_title
            for piece in split_text(body, chunk_size=chunk_size, overlap=overlap):
                index += 1
                chunks.append(
                    {
                        "id": f"{path.name}#{index}",
                        "title": title,
                        "category": "document",
                        "content": piece,
                        "source": path.name,
                    }
                )
    return chunks
