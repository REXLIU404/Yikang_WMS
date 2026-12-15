"""
RAG 第 1 步：把"文本"变成"向量"（Embeddings）
=================================================

一句话：计算机不认识文字，只认识数字。RAG 的第一步就是把每段文字
变成一串数字（一个"向量"），这样我们才能用数学（余弦相似度）来比较
"两段文字有多像"。

本文件提供两种把文字变向量的方法（叫 Embedder / 嵌入器）：

1. TfidfEmbedder（离线、零依赖、零费用）
   - 经典的"词频-逆文档频率"算法。
   - 思路：一段话里某个词出现得多 → 重要；但如果这个词在所有文档里都出现
     （比如"的"、"是"）→ 不重要。两者相乘就是 TF-IDF 权重。
   - 优点：不用联网、不花钱、能让你看清"向量到底是怎么算出来的"。
   - 缺点：只看"字面是否相同"，不懂语义（"补货"和"进货"它认为不相关）。

2. OpenAIEmbedder（在线、语义、要 API Key）
   - 调用大模型的向量接口，得到能理解"语义"的向量。
   - "补货"和"进货"的向量会很接近——这才是现代 RAG 的威力。

两者都实现同一个接口（BaseEmbedder），所以引擎(engine.py)可以无感切换。
这就是工程里"面向接口编程"的好处：换实现不用改用它的代码。
"""

from __future__ import annotations

import logging
import math
import re
from collections import Counter
from typing import List, Optional

from .config import rag_setting

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 分词：把一句话切成"词元(token)"的列表
# ---------------------------------------------------------------------------
# 中文没有空格，无法像英文那样按空格切。这里用一个简单但够用的策略：
#   - 英文/数字：按连续字母数字切成单词
#   - 中文：既取单字，也取相邻两字组成的"二元组(bigram)"
#     这样 "安全库存" 会产生 安/全/库/存/安全/全库/库存，
#     能捕捉到 "库存"、"安全" 这类常见词，检索效果比纯单字好很多。
_LATIN = re.compile(r"[a-z0-9]+")
_CJK_RUN = re.compile(r"[一-鿿]+")


def tokenize(text: str) -> List[str]:
    """把文本切成词元列表。这是 TF-IDF 的输入。"""
    text = text.lower()
    tokens: List[str] = _LATIN.findall(text)
    for run in _CJK_RUN.findall(text):
        chars = list(run)
        tokens.extend(chars)  # 单字
        tokens.extend(chars[i] + chars[i + 1] for i in range(len(chars) - 1))  # 二元组
    return tokens


# ---------------------------------------------------------------------------
# 统一接口
# ---------------------------------------------------------------------------
class BaseEmbedder:
    """所有嵌入器的基类。引擎只依赖这三个方法。"""

    name: str = "base"

    # 相关度门槛的默认值。不同嵌入器算出来的相似度"量纲"不一样
    # （TF-IDF 相关的大约 0.2~0.6；语义向量相关的大约 0.35~0.7），
    # 所以门槛跟着嵌入器走，而不是全局写死一个数。可用 RAG_MIN_SCORE 覆盖。
    default_min_score: float = 0.0

    def fit(self, corpus: List[str]) -> None:
        """有些方法（如 TF-IDF）需要先"看一遍全部文档"才能建立词表。
        语义模型不需要，留空即可。"""

    def embed(self, texts: List[str]) -> List[List[float]]:
        raise NotImplementedError

    def embed_one(self, text: str) -> List[float]:
        return self.embed([text])[0]


# ---------------------------------------------------------------------------
# 方法一：TF-IDF（离线、可解释）
# ---------------------------------------------------------------------------
class TfidfEmbedder(BaseEmbedder):
    """纯 Python 实现的 TF-IDF 向量化器，不依赖任何第三方库。"""

    name = "tfidf-local"
    # 在本项目知识库上实测：真正相关的 ≥ 0.2，只是碰巧共用一两个字的 ≤ 0.13
    default_min_score = 0.15

    def __init__(self) -> None:
        self.vocab: dict[str, int] = {}  # 词元 -> 向量里的第几维
        self.idf: List[float] = []       # 每一维对应的 IDF 权重
        self._fitted = False

    def fit(self, corpus: List[str]) -> None:
        """从语料里学出"词表"和每个词的 IDF。"""
        doc_tokens = [tokenize(doc) for doc in corpus]

        # 文档频率 df[t] = 出现过词 t 的文档数
        df: Counter[str] = Counter()
        for toks in doc_tokens:
            for t in set(toks):
                df[t] += 1

        # 词表：给每个词分配一个固定的"维度下标"。向量长度 = 词表大小。
        self.vocab = {t: i for i, t in enumerate(sorted(df))}

        # IDF = log((1+N)/(1+df)) + 1 （加 1 平滑，避免除零）
        n_docs = max(len(corpus), 1)
        self.idf = [0.0] * len(self.vocab)
        for token, idx in self.vocab.items():
            self.idf[idx] = math.log((1 + n_docs) / (1 + df[token])) + 1.0

        self._fitted = True

    def embed_one(self, text: str) -> List[float]:
        if not self._fitted:
            raise RuntimeError("TfidfEmbedder 必须先调用 fit() 再 embed()。")
        tokens = tokenize(text)
        vec = [0.0] * len(self.vocab)
        if not tokens:
            return vec
        tf = Counter(tokens)
        total = len(tokens)
        for token, count in tf.items():
            idx = self.vocab.get(token)  # 不在词表里的词（如查询里的新词）直接忽略
            if idx is not None:
                vec[idx] = (count / total) * self.idf[idx]
        return vec

    def embed(self, texts: List[str]) -> List[List[float]]:
        return [self.embed_one(t) for t in texts]


# ---------------------------------------------------------------------------
# 方法二：OpenAI 语义向量（在线、懂语义）
# ---------------------------------------------------------------------------
class OpenAIEmbedder(BaseEmbedder):
    """调用 OpenAI 格式的 embeddings 接口。需要 OPENAI_API_KEY。

    "OpenAI 格式"是事实标准：阿里云百炼(DashScope)、硅基流动等国内服务都兼容。
    只要把 OPENAI_BASE_URL 指向它们、RAG_EMBEDDING_MODEL 换成对应模型名即可，
    代码一行不用改。
    """

    # 起步值，未在真实接口上校准过；换模型后请用 scripts/rag_demo.py 看打分再调
    default_min_score = 0.3

    def __init__(
        self,
        api_key: str,
        model: str = "text-embedding-3-small",
        base_url: Optional[str] = None,
    ) -> None:
        import openai  # 延迟导入：只有真用到时才依赖

        # 检索发生在聊天请求里：接口卡住时宁可快速失败（聊天会降级为不带知识库），
        # 也不要按 SDK 默认的 10 分钟超时 + 2 次重试一直等
        self.client = openai.OpenAI(api_key=api_key, base_url=base_url, timeout=10.0, max_retries=1)
        self.model = model
        self.name = f"openai:{model}"

    def fit(self, corpus: List[str]) -> None:
        # 语义模型是预训练好的，不需要在我们的语料上再训练。
        return None

    def embed(self, texts: List[str]) -> List[List[float]]:
        # 一次请求可以批量编码多段文本，省钱省时间。
        resp = self.client.embeddings.create(model=self.model, input=texts)
        return [item.embedding for item in resp.data]


# ---------------------------------------------------------------------------
# 工厂：根据配置自动选用哪种嵌入器
# ---------------------------------------------------------------------------
def get_embedder() -> BaseEmbedder:
    """
    默认用离线 TF-IDF（零配置、能跑、便于学习）。
    想体验真正的语义检索：在 .env 里设置 OPENAI_API_KEY 和
    RAG_EMBEDDING=openai 即可，无需改任何调用代码。
    """
    mode = str(rag_setting("RAG_EMBEDDING") or "tfidf").lower()
    if mode == "openai":
        api_key = rag_setting("OPENAI_API_KEY")
        if api_key:
            return OpenAIEmbedder(
                api_key,
                model=rag_setting("RAG_EMBEDDING_MODEL") or "text-embedding-3-small",
                base_url=rag_setting("OPENAI_BASE_URL") or None,
            )
        logger.warning("RAG_EMBEDDING=openai 但没有配置 OPENAI_API_KEY，已退回离线 TF-IDF。")
    return TfidfEmbedder()
