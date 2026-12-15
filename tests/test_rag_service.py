"""离线 RAG 测试（不联网、不触发 OpenAI、不连数据库）。

运行方式（任选其一）：
    PYTHONPATH=src/Backend pytest tests/test_rag_service.py
    pytest tests/test_rag_service.py      # 本文件已自行处理 sys.path 与环境变量

验证目标：
  1. rag_service.query() 返回包含 answer 与 sources；
  2. 能检索到与问题相关的知识（命中正确的知识条目）；
  3. top_k 生效、离线抽取式回答以检索到的资料为依据；
  4. TF-IDF 向量化 + 余弦相似度的基本性质成立。
"""

import os
import sys
from pathlib import Path

# --- 让 `import app...` 可用 ---
BACKEND_PATH = Path(__file__).resolve().parents[1] / "src" / "Backend"
if str(BACKEND_PATH) not in sys.path:
    sys.path.insert(0, str(BACKEND_PATH))

# --- 提供 config 校验所需的占位环境变量（本测试不会真正连库）---
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("SECRET_KEY", "test-secret-key")
# --- 强制离线档位：TF-IDF 检索 + 抽取式回答，绝不调用 OpenAI ---
os.environ["RAG_EMBEDDING"] = "tfidf"
os.environ["RAG_GENERATE"] = "off"

import pytest

from app.services.rag_service import SimpleRAGService
from app.services.rag import RAGEngine, TfidfEmbedder, VectorStore, cosine_similarity


@pytest.fixture(scope="module")
def service() -> SimpleRAGService:
    # 用独立实例，避免依赖全局单例状态
    return SimpleRAGService()


def test_query_returns_answer_and_sources(service: SimpleRAGService):
    result = service.query("库存安全库存怎么设置？", top_k=3)

    assert {"answer", "sources"}.issubset(result.keys())
    assert isinstance(result["answer"], str) and result["answer"].strip()
    assert isinstance(result["sources"], list) and len(result["sources"]) >= 1

    # 每条来源结构完整
    for src in result["sources"]:
        assert {"id", "title", "category", "content"}.issubset(src.keys())


def test_query_retrieves_relevant_knowledge(service: SimpleRAGService):
    # “库位优化”应命中知识库里的“仓库库位优化建议”这一条
    result = service.query("怎么优化仓库库位摆放？", top_k=3)
    titles = [s["title"] for s in result["sources"]]
    assert any("库位" in t for t in titles), f"未检索到库位相关知识: {titles}"


def test_top_k_limits_number_of_sources(service: SimpleRAGService):
    result = service.query("库存", top_k=2)
    assert len(result["sources"]) <= 2


def test_offline_answer_is_grounded_in_sources(service: SimpleRAGService):
    # 离线抽取式回答会把检索到的资料标题列进答案里
    result = service.query("异常检测应急流程怎么走？", top_k=2)
    assert any(s["title"] in result["answer"] for s in result["sources"])


def test_tfidf_and_cosine_basics():
    emb = TfidfEmbedder()
    emb.fit(["安全库存与补货策略", "区域销售趋势分析"])

    v_query = emb.embed_one("库存补货")
    v_related = emb.embed_one("安全库存与补货策略")
    v_unrelated = emb.embed_one("区域销售趋势分析")

    # 与相关文本的相似度应高于不相关文本
    assert cosine_similarity(v_query, v_related) > cosine_similarity(v_query, v_unrelated)


def test_engine_ranks_relevant_chunk_first():
    chunks = [
        {"id": "1", "title": "补货规则", "category": "ops", "content": "低于安全库存应及时补货下单"},
        {"id": "2", "title": "销售趋势", "category": "sales", "content": "按区域分析销售额走势"},
    ]
    engine = RAGEngine(embedder=TfidfEmbedder(), store=VectorStore())
    engine.build_index(chunks)

    hits = engine.retrieve("库存不足要不要补货", top_k=2)
    assert hits[0]["id"] == "1", f"最相关的应是补货规则，实际: {hits}"
