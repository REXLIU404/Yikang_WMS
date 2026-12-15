"""一步一步"看见" RAG：把每个环节的中间结果打印出来。

用法（在项目根目录）：
    .venv/bin/python scripts/rag_demo.py "低库存了怎么补货？"
    .venv/bin/python scripts/rag_demo.py "你好"            # 看看不相关的问题会怎样

默认走离线档位（TF-IDF + 抽取式回答），不联网、不花钱、不连数据库。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

BACKEND_PATH = Path(__file__).resolve().parents[1] / "src" / "Backend"
if str(BACKEND_PATH) not in sys.path:
    sys.path.insert(0, str(BACKEND_PATH))

# 本脚本不连数据库，这两个只是为了通过应用配置的必填校验
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("SECRET_KEY", "rag-demo-only")

from app.services.rag import TfidfEmbedder, cosine_similarity  # noqa: E402
from app.services.rag.embeddings import tokenize  # noqa: E402
from app.services.rag_service import SimpleRAGService  # noqa: E402


def heading(text: str) -> None:
    print(f"\n{'=' * 60}\n{text}\n{'=' * 60}")


def main() -> None:
    question = sys.argv[1] if len(sys.argv) > 1 else "低库存了怎么补货？"
    top_k = 3

    service = SimpleRAGService()
    engine = service.engine
    status = service.status()

    heading("第 0 步  知识库 → 切块 → 建索引（只做一次）")
    print(f"知识块总数：{status['chunks']}")
    for source, count in status["sources"].items():
        print(f"  - {source}: {count} 块")
    print(f"嵌入器：{status['embedder']}    相关度门槛：{status['min_score']}")

    heading("第 1 步  把问题变成向量（Embedding）")
    print(f"问题：{question}")
    query_vec = engine.embedder.embed_one(question)
    if isinstance(engine.embedder, TfidfEmbedder):
        print(f"分词结果：{tokenize(question)}")
        index_to_token = {i: t for t, i in engine.embedder.vocab.items()}
        nonzero = sorted(
            ((weight, index_to_token[i]) for i, weight in enumerate(query_vec) if weight),
            reverse=True,
        )
        print(f"向量长度（= 词表大小）：{len(query_vec)} 维，其中非零 {len(nonzero)} 维")
        print("权重最高的词（TF × IDF，越稀有的词权重越高）：")
        for weight, token in nonzero[:8]:
            print(f"  {token:<6} {weight:.4f}")
        if not nonzero:
            print("  （问题里的词一个都不在词表里 → 全零向量 → 和谁都不像）")
    else:
        print(f"语义向量：{len(query_vec)} 维（每一维没有直观含义，整体表示“意思”）")

    heading("第 2 步  检索：和每个知识块算余弦相似度")
    scored = sorted(
        ((cosine_similarity(query_vec, item.vector), item) for item in engine.store.items),
        key=lambda pair: pair[0],
        reverse=True,
    )
    kept = 0
    for score, item in scored:
        passed = score > 0 and score >= engine.min_score and kept < top_k
        kept += passed
        mark = "✓ 采用" if passed else "✗ 丢弃"
        print(f"  {score:.4f}  {mark}  {item.metadata['title']}")
    print(f"规则：相似度 ≥ {engine.min_score} 才算相关，最多取前 {top_k} 条")

    result = service.query(question, top_k=top_k)

    heading("第 3 步  增强：把检索到的资料拼进提示词")
    print(result["prompt"] or "（没有检索到相关资料，所以不拼提示词，也不调用大模型）")

    heading("第 4 步  生成：得到答案")
    print(f"生成方式：{'大模型' if status['generate'] != 'off' else '抽取式（离线，直接列出资料）'}")
    print(result["answer"])


if __name__ == "__main__":
    main()
