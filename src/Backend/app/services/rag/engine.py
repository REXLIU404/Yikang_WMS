"""
RAG 第 3 步：把所有零件串成完整流水线（RAG Engine）
=====================================================

RAG = Retrieval-Augmented Generation = 检索增强生成。
拆开看就是三个动作，本文件把它们串起来：

   ┌──────────┐   ┌──────────┐   ┌───────────────────┐
   │ 1. 索引   │ → │ 2. 检索   │ → │ 3. 增强 + 生成      │
   │ (build)  │   │(retrieve)│   │ (augment+generate) │
   └──────────┘   └──────────┘   └───────────────────┘

1. 索引 build_index：把知识库每段文字 → 向量 → 存进向量库。（只需做一次）
2. 检索 retrieve：把用户问题也变成向量，去向量库里找最像的 top_k 段。
3. 增强 + 生成 answer：
   - 增强(augment)：把"检索到的知识"塞进给大模型的提示词里。
     这一步是 RAG 的灵魂——让模型"开卷考试"，基于真实资料回答，
     而不是凭记忆瞎编(幻觉)。
   - 生成(generate)：可选。配了大模型就让它读着资料写答案；
     没配就用"抽取式"兜底（直接把检索到的资料列出来）。

为什么 RAG 对 WMS 有用？因为它让 AI 的回答**有据可查**(sources)，
而且你只要更新知识库 JSON，不用重新训练任何模型。
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from .embeddings import BaseEmbedder
from .vector_store import StoredItem, VectorStore

# 一个"生成器"就是：给它一段提示词，返回模型生成的文本。
GeneratorFn = Callable[[str], str]

NO_INFO_ANSWER = "知识库中暂无相关信息。可以换个问法，或者先把相关制度补充进知识库。"


class RAGEngine:
    def __init__(
        self,
        embedder: BaseEmbedder,
        store: Optional[VectorStore] = None,
        generator: Optional[GeneratorFn] = None,
        min_score: Optional[float] = None,
    ) -> None:
        self.embedder = embedder
        self.store = store or VectorStore()
        self.generator = generator
        # 相关度门槛：不传就用嵌入器自带的默认值（见 embeddings.py 里的说明）
        self.min_score = embedder.default_min_score if min_score is None else min_score
        self._indexed = False

    # --- 1. 索引 ---
    def build_index(self, chunks: List[Dict[str, Any]]) -> None:
        """chunks: [{id, title, category, content}, ...]

        这一步前面还有"切块(chunking)"：把长文档切成几百字的小段，因为太长的
        段落会稀释语义、超出模型上下文。切块在 chunking.py 里完成——
        传到这里的 chunks 已经是切好的小段（JSON 里的手写条目本身就够短）。
        """
        # 用 title + content 作为被检索的文本：标题往往含关键词，一起编码更准。
        texts = [f"{c.get('title', '')}。{c.get('content', '')}" for c in chunks]

        # TF-IDF 需要先看全部语料建词表；语义模型 fit 是空操作。
        self.embedder.fit(texts)
        vectors = self.embedder.embed(texts)

        self.store.clear()
        self.store.add(
            [
                StoredItem(
                    id=str(c.get("id", i)),
                    text=texts[i],
                    metadata={
                        "id": str(c.get("id", i)),
                        "title": c.get("title", ""),
                        "category": c.get("category", ""),
                        "content": c.get("content", ""),
                        "source": c.get("source", ""),  # 来自哪个文件，便于溯源
                    },
                    vector=vectors[i],
                )
                for i, c in enumerate(chunks)
            ]
        )
        self._indexed = True

    # --- 2. 检索 ---
    def retrieve(self, question: str, top_k: int = 3) -> List[Dict[str, Any]]:
        """返回最相关的若干条知识，每条带 score（相似度）和来源信息。

        相似度低于 self.min_score 的不返回——问题和知识库无关时，结果就是空列表。
        """
        query_vec = self.embedder.embed_one(question)
        hits = self.store.search(query_vec, top_k=top_k, min_score=self.min_score)
        return [{"score": round(score, 4), **item.metadata} for score, item in hits]

    # --- 3. 增强 + 生成 ---
    @staticmethod
    def build_prompt(question: str, sources: List[Dict[str, Any]]) -> str:
        """把检索到的知识拼成给大模型的提示词。这就是"增强"。

        关键技巧：明确告诉模型"只能依据下面的资料回答"，并要求标注来源，
        这样能显著降低幻觉。"""
        knowledge = "\n".join(
            f"[{i + 1}] {s.get('title', '')}：{s.get('content', '')}"
            for i, s in enumerate(sources)
        )
        return (
            "你是仓库管理助手。请**只依据**下面提供的知识库资料回答用户问题，"
            "不要编造资料以外的内容；若资料不足以回答，请直说「知识库中暂无相关信息」。\n\n"
            f"=== 知识库资料 ===\n{knowledge}\n\n"
            f"=== 用户问题 ===\n{question}\n\n"
            "请用简洁中文回答，并在末尾用 [编号] 标注你引用了哪几条资料。"
        )

    def answer(self, question: str, top_k: int = 3) -> Dict[str, Any]:
        """完整跑一遍 RAG，返回 {answer, sources, prompt}。"""
        sources = self.retrieve(question, top_k=top_k)
        if not sources:
            # 没检索到相关资料：直接如实回答，不调用大模型。
            # 既省钱，也从根上杜绝"没资料还硬编"的幻觉。
            return {"answer": NO_INFO_ANSWER, "sources": [], "prompt": ""}

        prompt = self.build_prompt(question, sources)

        if self.generator is not None:
            # 真·生成：让大模型读着资料写答案
            answer_text = self.generator(prompt)
        else:
            # 抽取式兜底（离线也能用）：直接把检索到的资料列出来
            lines = [f"- {s.get('title', '')}：{s.get('content', '')}" for s in sources]
            answer_text = "\n".join(["以下建议基于知识库检索结果：", *lines])

        return {
            "answer": answer_text,
            "sources": sources,  # 每条含 score(相似度) 和 source(来源文件)，答案有据可查
            "prompt": prompt,  # 额外返回提示词，方便你"看见" RAG 到底喂了什么给模型
        }
