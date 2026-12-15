"""
RAG 第 2 步：向量库（Vector Store）
====================================

上一步我们把每段知识变成了向量。现在需要一个地方：
  1. 把这些 (文本, 向量) 存起来；
  2. 给一个"查询向量"，快速找出最相似的几条。

这就是所谓的"向量数据库"。Chroma / Weaviate / Pinecone 本质都在做这件事，
只是加了持久化、分片、并发、近似最近邻(ANN)等工程优化。

对一个**小型** WMS（知识条目几十到几百条），我们完全不需要那些重型组件——
一个内存里的列表 + 余弦相似度暴力比较就足够快，而且代码你能一眼看懂。
等数据真的涨到几万条以上，再换成 Chroma 也只需替换这一个文件。

核心数学：余弦相似度
--------------------
把两个向量看成空间里的两个箭头，夹角越小 → 越相似。
    cos(A, B) = (A·B) / (|A| · |B|)
结果范围 -1 ~ 1，越接近 1 越相似。它只看"方向"不看"长度"，
所以长文档和短文档可以公平比较——这正是检索想要的。
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Tuple


@dataclass
class StoredItem:
    """向量库里的一条记录：原文 + 元数据 + 它的向量。"""

    id: str
    text: str
    metadata: Dict[str, Any] = field(default_factory=dict)
    vector: List[float] = field(default_factory=list)


def cosine_similarity(a: List[float], b: List[float]) -> float:
    """计算两个向量的余弦相似度。纯 Python，方便你看清每一步。"""
    if not a or not b:
        return 0.0
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    # 两个向量维度一致（同一个 embedder 产出），逐维相乘累加即可。
    for x, y in zip(a, b):
        dot += x * y
        norm_a += x * x
        norm_b += y * y
    if norm_a == 0.0 or norm_b == 0.0:  # 出现全零向量（比如查询词都不在词表里）
        return 0.0
    return dot / (math.sqrt(norm_a) * math.sqrt(norm_b))


class VectorStore:
    """最简向量库：内存列表 + 暴力余弦检索 + JSON 持久化。"""

    def __init__(self) -> None:
        self.items: List[StoredItem] = []

    def add(self, items: List[StoredItem]) -> None:
        self.items.extend(items)

    def clear(self) -> None:
        self.items = []

    def search(
        self,
        query_vector: List[float],
        top_k: int = 3,
        min_score: float = 0.0,
    ) -> List[Tuple[float, StoredItem]]:
        """返回 [(相似度, 记录), ...]，按相似度从高到低，最多 top_k 条。

        min_score 是"相关度门槛"：相似度低于它的记录不返回；相似度为 0 的永远不返回。

        为什么宁可返回空、也不"凑数"？因为检索结果会被塞进提示词，告诉大模型
        "请依据这些资料回答"。用户只是说句"你好"，却硬塞三条不相干的制度进去，
        模型反而会被带偏——这叫"上下文污染"。没有相关资料时，诚实地说"没有"才对。
        """
        scored = [(cosine_similarity(query_vector, item.vector), item) for item in self.items]
        relevant = [pair for pair in scored if pair[0] > 0.0 and pair[0] >= min_score]
        relevant.sort(key=lambda pair: pair[0], reverse=True)
        return relevant[:top_k]

    # --- 持久化：把算好的向量存盘，下次启动不必重算 ---
    def save(self, path: str | Path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = [
            {"id": it.id, "text": it.text, "metadata": it.metadata, "vector": it.vector}
            for it in self.items
        ]
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def load(self, path: str | Path) -> bool:
        path = Path(path)
        if not path.exists():
            return False
        raw = json.loads(path.read_text(encoding="utf-8"))
        self.items = [
            StoredItem(id=r["id"], text=r["text"], metadata=r.get("metadata", {}), vector=r["vector"])
            for r in raw
        ]
        return True

    def __len__(self) -> int:
        return len(self.items)
