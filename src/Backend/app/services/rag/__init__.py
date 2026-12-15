"""真正的 RAG 实现（学习向，可离线运行）。

模块拆分对应 RAG 的几个步骤：
    chunking.py      长文档 -> 小段（切块）
    embeddings.py    文本 -> 向量
    vector_store.py  存向量 + 余弦检索（带相关度门槛）
    engine.py        索引 -> 检索 -> 增强 -> 生成
    config.py        配置读取（环境变量 / .env）
"""

from .chunking import load_documents, split_text
from .embeddings import BaseEmbedder, OpenAIEmbedder, TfidfEmbedder, get_embedder
from .engine import RAGEngine
from .vector_store import StoredItem, VectorStore, cosine_similarity

__all__ = [
    "split_text",
    "load_documents",
    "BaseEmbedder",
    "TfidfEmbedder",
    "OpenAIEmbedder",
    "get_embedder",
    "VectorStore",
    "StoredItem",
    "cosine_similarity",
    "RAGEngine",
]
