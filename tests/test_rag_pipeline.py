"""RAG 流水线补全部分的离线测试（不联网、不触发 OpenAI、不连数据库）。

    PYTHONPATH=src/Backend pytest tests/test_rag_pipeline.py

覆盖：
  1. 相关度阈值：不相关的问题不应检索出任何资料；
  2. 文档切块(chunking)与 docs 目录加载；
  3. 知识库 = JSON 条目 + docs 文档，reindex 后新文档生效；
  4. RAG 配置可从 .env(settings) 读取，环境变量优先；
  5. 逐步演示脚本能跑通。
"""

import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_PATH = PROJECT_ROOT / "src" / "Backend"
if str(BACKEND_PATH) not in sys.path:
    sys.path.insert(0, str(BACKEND_PATH))

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("SECRET_KEY", "test-secret-key")
# 强制离线档位
os.environ["RAG_EMBEDDING"] = "tfidf"
os.environ["RAG_GENERATE"] = "off"

import pytest
from pydantic import ValidationError

import app.core.config as config_module
from app.services.rag import (
    OpenAIEmbedder,
    RAGEngine,
    StoredItem,
    TfidfEmbedder,
    VectorStore,
    get_embedder,
)
from app.services.rag.chunking import load_documents, split_text
from app.services.rag_service import SimpleRAGService


# ---------------------------------------------------------------------------
# 1. 相关度阈值
# ---------------------------------------------------------------------------
def _store_with_known_vectors() -> VectorStore:
    """查询向量取 [1, 0] 时，各条的余弦相似度可以手算。"""
    store = VectorStore()
    store.add(
        [
            StoredItem(id="same", text="", vector=[1.0, 0.0]),        # cos = 1.0
            StoredItem(id="diagonal", text="", vector=[1.0, 1.0]),    # cos ≈ 0.707
            StoredItem(id="weak", text="", vector=[0.1, 1.0]),        # cos ≈ 0.0995
            StoredItem(id="orthogonal", text="", vector=[0.0, 1.0]),  # cos = 0
        ]
    )
    return store


def test_search_drops_hits_below_min_score():
    hits = _store_with_known_vectors().search([1.0, 0.0], top_k=10, min_score=0.5)
    assert [item.id for _, item in hits] == ["same", "diagonal"]


def test_search_never_returns_zero_similarity_items():
    hits = _store_with_known_vectors().search([1.0, 0.0], top_k=10)
    assert [item.id for _, item in hits] == ["same", "diagonal", "weak"]


def test_search_returns_nothing_when_query_matches_nothing():
    # 全零查询向量 = 查询里的词都不在词表里
    assert _store_with_known_vectors().search([0.0, 0.0], top_k=3) == []


CHUNKS = [
    {"id": "restock", "title": "补货规则", "category": "ops", "content": "低于安全库存应及时补货下单"},
    {"id": "count", "title": "盘点制度", "category": "ops", "content": "每月对库存进行一次全面盘点"},
    {"id": "sales", "title": "销售趋势", "category": "sales", "content": "按区域分析销售额走势"},
]


def _engine(**kwargs) -> RAGEngine:
    engine = RAGEngine(embedder=TfidfEmbedder(), **kwargs)
    engine.build_index(CHUNKS)
    return engine


def test_engine_returns_no_sources_for_unrelated_question():
    assert _engine().retrieve("今天天气怎么样", top_k=3) == []


def test_engine_min_score_filters_weak_matches():
    # “盘点制度”只因为含“库存”二字而沾边（约 0.13），不应混进结果
    hits = _engine(min_score=0.3).retrieve("库存不足要不要补货", top_k=5)
    assert [h["id"] for h in hits] == ["restock"]


def test_answer_says_no_information_and_skips_llm_when_nothing_retrieved():
    prompts = []

    def fake_llm(prompt: str) -> str:
        prompts.append(prompt)
        return "凭空编造的答案"

    result = _engine(generator=fake_llm).answer("今天天气怎么样")

    assert result["sources"] == []
    assert "暂无相关" in result["answer"]
    assert prompts == []  # 没检索到资料就不该花钱调模型，更不该让它自由发挥


def test_answer_feeds_retrieved_knowledge_to_llm():
    prompts = []

    def fake_llm(prompt: str) -> str:
        prompts.append(prompt)
        return "模型基于资料的回答"

    result = _engine(generator=fake_llm).answer("库存不足要不要补货")

    assert result["answer"] == "模型基于资料的回答"
    assert len(prompts) == 1
    assert "低于安全库存应及时补货下单" in prompts[0]


def test_answer_sources_carry_similarity_score():
    source = _engine().answer("库存不足要不要补货")["sources"][0]
    assert source["id"] == "restock"
    assert 0 < source["score"] <= 1


# ---------------------------------------------------------------------------
# 2. 切块 (chunking)
# ---------------------------------------------------------------------------
THREE_SENTENCES = "第一句话。第二句话。第三句话。"  # 每句 5 个字符


def test_split_text_keeps_short_text_as_single_chunk():
    assert split_text("  到货后核对送货单。 ", chunk_size=50, overlap=10) == ["到货后核对送货单。"]


def test_split_text_packs_sentences_and_overlaps_previous_sentence():
    assert split_text(THREE_SENTENCES, chunk_size=10, overlap=5) == [
        "第一句话。第二句话。",
        "第二句话。第三句话。",
    ]


def test_split_text_without_overlap_does_not_repeat_sentences():
    assert split_text(THREE_SENTENCES, chunk_size=10, overlap=0) == [
        "第一句话。第二句话。",
        "第三句话。",
    ]


def test_split_text_drops_overlap_when_it_would_not_fit():
    text = "甲甲甲甲甲甲甲。乙乙乙乙乙乙乙。丙丙丙丙丙丙丙。"  # 每句 8 个字符
    assert split_text(text, chunk_size=10, overlap=8) == [
        "甲甲甲甲甲甲甲。",
        "乙乙乙乙乙乙乙。",
        "丙丙丙丙丙丙丙。",
    ]


def test_split_text_hard_cuts_sentence_longer_than_chunk_size():
    chunks = split_text("啊" * 25, chunk_size=10, overlap=2)
    assert [len(c) for c in chunks] == [10, 10, 9]


def test_split_text_rejects_overlap_not_smaller_than_chunk_size():
    with pytest.raises(ValueError):
        split_text("任意文本", chunk_size=10, overlap=10)


def test_split_text_blank_text_returns_no_chunks():
    assert split_text("   \n\n ") == []


def test_load_documents_splits_markdown_by_heading(tmp_path):
    (tmp_path / "sop.md").write_text(
        "# 仓库作业规范\n\n## 入库验收\n到货后核对送货单与采购订单。\n\n## 出库复核\n出库前扫码复核零件号。\n",
        encoding="utf-8",
    )

    chunks = load_documents(tmp_path)

    assert [(c["id"], c["title"], c["content"]) for c in chunks] == [
        ("sop.md#1", "仓库作业规范 / 入库验收", "到货后核对送货单与采购订单。"),
        ("sop.md#2", "仓库作业规范 / 出库复核", "出库前扫码复核零件号。"),
    ]
    assert [(c["category"], c["source"]) for c in chunks] == [("document", "sop.md")] * 2


def test_load_documents_cuts_long_section_into_several_chunks(tmp_path):
    body = "".join(f"第{i}条规定必须严格执行。" for i in range(1, 9))  # 8 句 × 12 字 = 96 字
    (tmp_path / "rules.txt").write_text(body, encoding="utf-8")

    chunks = load_documents(tmp_path, chunk_size=40, overlap=0)

    # 每块最多装 3 句(36 字) → 3 + 3 + 2
    assert [len(c["content"]) for c in chunks] == [36, 36, 24]
    assert "".join(c["content"] for c in chunks) == body
    assert [c["title"] for c in chunks] == ["rules"] * 3


def test_load_documents_ignores_html_comments(tmp_path):
    # 写给维护者的备注放在 <!-- --> 里，不应被当成知识入库
    (tmp_path / "sop.md").write_text(
        "# 作业规范\n\n<!-- 这是示例模板，\n请替换成真实制度 -->\n\n## 入库验收\n到货后核对送货单。\n",
        encoding="utf-8",
    )

    chunks = load_documents(tmp_path)

    assert [c["content"] for c in chunks] == ["到货后核对送货单。"]


def test_load_documents_missing_dir_returns_empty(tmp_path):
    assert load_documents(tmp_path / "not-there") == []


def test_load_documents_unreadable_dir_says_which_folder(tmp_path, monkeypatch):
    """docs 目录本身读不了（权限不对）：要报"哪个目录读不了"（ValueError，状态接口会原样给出），
    而不是笼统的"构建失败（PermissionError）"；也不能把服务器上的完整路径报给前端。"""
    docs = tmp_path / "docs"
    docs.mkdir()
    real_iterdir = Path.iterdir

    def refuse(self):
        if self == docs:
            raise PermissionError(13, "Permission denied", str(self))
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", refuse)
    with pytest.raises(ValueError, match="docs") as excinfo:
        load_documents(docs)
    assert str(tmp_path) not in str(excinfo.value)


# ---------------------------------------------------------------------------
# 3. 知识库 = JSON 条目 + docs 文档
# ---------------------------------------------------------------------------
@pytest.fixture
def kb(tmp_path):
    knowledge = tmp_path / "knowledge.json"
    knowledge.write_text(
        json.dumps(
            [{"id": "restock", "title": "补货规则", "category": "ops", "content": "低于安全库存应及时补货下单"}],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "sop.md").write_text(
        "# 作业规范\n\n## 入库验收\n到货后核对送货单与采购订单。\n", encoding="utf-8"
    )
    return knowledge, docs


def test_service_retrieves_from_both_json_and_documents(kb):
    service = SimpleRAGService(knowledge_path=kb[0], docs_dir=kb[1])

    assert service.retrieve("低于安全库存要补货吗")[0]["id"] == "restock"
    assert service.retrieve("到货后怎么核对送货单")[0]["id"] == "sop.md#1"


def test_service_reindex_picks_up_new_document(kb):
    knowledge, docs = kb
    service = SimpleRAGService(knowledge_path=knowledge, docs_dir=docs)
    assert service.retrieve("橡胶密封件保质期") == []

    (docs / "storage.md").write_text("## 橡胶件存放\n橡胶密封件注意保质期，避光存放。\n", encoding="utf-8")
    service.reindex()

    assert service.retrieve("橡胶密封件保质期")[0]["id"] == "storage.md#1"


def test_failed_reindex_keeps_previous_index_for_non_utf8_doc(kb):
    """docs 里混进一个 GBK 文件：重建索引要报出是哪个文件，旧索引照常能用。"""
    knowledge, docs = kb
    service = SimpleRAGService(knowledge_path=knowledge, docs_dir=docs)
    assert service.retrieve("低于安全库存要补货吗")[0]["id"] == "restock"

    (docs / "gbk.txt").write_bytes("盘点差异需要复核".encode("gbk"))

    with pytest.raises(ValueError, match="gbk.txt"):
        service.reindex()
    assert service.retrieve("低于安全库存要补货吗")[0]["id"] == "restock"


def test_failed_reindex_keeps_previous_index_for_broken_json(kb):
    knowledge, docs = kb
    service = SimpleRAGService(knowledge_path=knowledge, docs_dir=docs)
    assert service.status()["chunks"] > 0

    knowledge.write_text('[{"id": "broken",', encoding="utf-8")

    with pytest.raises(ValueError, match=knowledge.name):
        service.reindex()
    assert service.retrieve("低于安全库存要补货吗")[0]["id"] == "restock"


def test_knowledge_files_saved_with_utf8_bom_are_accepted(kb):
    """Windows 记事本"另存为 UTF-8"会在文件头加 BOM，不能因此整个知识库加载失败。"""
    knowledge, docs = kb
    knowledge.write_text("\ufeff" + knowledge.read_text(encoding="utf-8"), encoding="utf-8")
    (docs / "bom.md").write_text("\ufeff## 退货处理\n退货需要在三天内登记。\n", encoding="utf-8")

    service = SimpleRAGService(knowledge_path=knowledge, docs_dir=docs)

    assert service.retrieve("低于安全库存要补货吗")[0]["id"] == "restock"
    hit = service.retrieve("退货需要几天内登记")[0]
    assert (hit["id"], hit["title"]) == ("bom.md#1", "bom / 退货处理")


@pytest.mark.parametrize("which", ["json", "doc"])
def test_unreadable_knowledge_file_is_reported_by_name(kb, which):
    """文件没有读权限时，也要报出是哪个文件，而不是一个笼统的 500。"""
    knowledge, docs = kb
    target = knowledge if which == "json" else docs / "sop.md"
    service = SimpleRAGService(knowledge_path=knowledge, docs_dir=docs)
    target.chmod(0)
    try:
        if os.access(target, os.R_OK):
            pytest.skip("以 root 身份运行时 chmod 0 的文件仍然可读")
        with pytest.raises(ValueError, match=target.name):
            service.reindex()
    finally:
        target.chmod(0o644)


def test_has_index_reflects_whether_an_index_was_built(kb):
    service = SimpleRAGService(knowledge_path=kb[0], docs_dir=kb[1])
    assert service.has_index is False
    service.status()
    assert service.has_index is True


def test_concurrent_first_use_builds_the_index_only_once(kb, monkeypatch):
    """检索在线程池里跑：冷启动时几个请求同时进来，索引只能建一次（嵌入接口按次计费）。"""
    service = SimpleRAGService(knowledge_path=kb[0], docs_dir=kb[1])
    real_build = service._build_engine
    calls = []

    def slow_build():
        calls.append(1)
        time.sleep(0.05)
        return real_build()

    monkeypatch.setattr(service, "_build_engine", slow_build)
    workers = [threading.Thread(target=service.retrieve, args=("补货",)) for _ in range(4)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()

    assert len(calls) == 1


def test_service_status_reports_index_size_and_mode(kb):
    status = SimpleRAGService(knowledge_path=kb[0], docs_dir=kb[1]).status()

    assert status["chunks"] == 2
    assert status["embedder"] == "tfidf-local"
    assert status["generate"] == "off"


def test_rag_min_score_setting_overrides_embedder_default(kb, monkeypatch):
    monkeypatch.setenv("RAG_MIN_SCORE", "0.99")
    service = SimpleRAGService(knowledge_path=kb[0], docs_dir=kb[1])

    # 平时能命中(约 0.7)的问题，在 0.99 的门槛下应被过滤掉
    assert service.retrieve("低于安全库存要补货吗") == []


# ---------------------------------------------------------------------------
# 4. 配置：.env(settings) 生效，环境变量优先
# ---------------------------------------------------------------------------
def test_settings_read_rag_options_from_env_file(tmp_path, monkeypatch):
    for name in ("RAG_EMBEDDING", "RAG_GENERATE", "RAG_MIN_SCORE", "OPENAI_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "DATABASE_URL=sqlite:///:memory:\n"
        "SECRET_KEY=x\n"
        "RAG_EMBEDDING=openai\n"
        "RAG_MIN_SCORE=0.25\n"
        "OPENAI_BASE_URL=https://llm.example.test/v1\n",
        encoding="utf-8",
    )

    loaded = config_module.Settings(_env_file=str(env_file))

    assert loaded.RAG_EMBEDDING == "openai"
    assert loaded.RAG_MIN_SCORE == 0.25
    assert loaded.OPENAI_BASE_URL == "https://llm.example.test/v1"


def test_blank_rag_min_score_means_not_set(tmp_path, monkeypatch):
    """字段说明就是"留空则用嵌入器自带的默认值"：RAG_MIN_SCORE= 留空（或只有空白）当作没配置。
    以前空串转 float 失败，Settings() 报错——settings 在导入时创建，后端直接起不来。"""
    monkeypatch.delenv("RAG_MIN_SCORE", raising=False)
    env_file = tmp_path / ".env"
    for line in ("RAG_MIN_SCORE=\n", 'RAG_MIN_SCORE="  "\n'):
        env_file.write_text(f"DATABASE_URL=sqlite:///:memory:\nSECRET_KEY=x\n{line}", encoding="utf-8")
        assert config_module.Settings(_env_file=str(env_file)).RAG_MIN_SCORE is None, line

    for blank in ("", "   ", " \r\n"):
        monkeypatch.setenv("RAG_MIN_SCORE", blank)
        assert config_module.Settings(_env_file=None).RAG_MIN_SCORE is None, repr(blank)

    monkeypatch.setenv("RAG_MIN_SCORE", " 0.3\n")
    assert config_module.Settings(_env_file=None).RAG_MIN_SCORE == 0.3


def test_rag_min_score_with_its_note_on_the_same_line_means_not_set(tmp_path, monkeypatch, caplog):
    """模板以前是 "# RAG_MIN_SCORE=0.15    # 相关度门槛；留空用嵌入器自带默认值"：照着"留空"删掉 0.15、留着行尾说明，
    python-dotenv（= 后面的空白先去掉了，# 前面没有空白就不算注释）和 systemd 的 EnvironmentFile（不认行尾注释）
    读到的值都是 "# 相关度门槛；…"，转 float 失败，后端导入时就起不来。数字不会以 # 开头：当作没配置，记一条 warning。"""
    note = "# 相关度门槛；留空用嵌入器自带默认值"
    monkeypatch.delenv("RAG_MIN_SCORE", raising=False)
    env_file = tmp_path / ".env"
    template_line = f"RAG_MIN_SCORE=                   {note}"  # 模板那一行删掉 0.15、取消注释后的样子
    env_file.write_text(f"DATABASE_URL=sqlite:///:memory:\nSECRET_KEY=x\n{template_line}\n", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="app.core.config"):
        assert config_module.Settings(_env_file=str(env_file)).RAG_MIN_SCORE is None
    assert "RAG_MIN_SCORE" in caplog.text

    for value in (note, f"  {note}\n"):  # 环境变量（systemd 的 EnvironmentFile 就是这样传进来的）
        monkeypatch.setenv("RAG_MIN_SCORE", value)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="app.core.config"):
            assert config_module.Settings(_env_file=None).RAG_MIN_SCORE is None, repr(value)
        assert "RAG_MIN_SCORE" in caplog.text

    # 数字后面隔着空白写说明照常生效；既不是数字也不是注释的值照样报错，不悄悄当成没配置
    monkeypatch.delenv("RAG_MIN_SCORE")
    env_file.write_text("DATABASE_URL=sqlite:///:memory:\nSECRET_KEY=x\nRAG_MIN_SCORE=0.2   # 说明\n", encoding="utf-8")
    assert config_module.Settings(_env_file=str(env_file)).RAG_MIN_SCORE == 0.2
    monkeypatch.setenv("RAG_MIN_SCORE", "0.2#说明")
    with pytest.raises(ValidationError):
        config_module.Settings(_env_file=None)

    # 模板里说明单独一行：这一行取消注释就是 0.15，值后面没有能被"留空"留下的说明
    template = (PROJECT_ROOT / ".env.production.example").read_text(encoding="utf-8")
    [line] = [text for text in template.splitlines() if text.lstrip("# ").startswith("RAG_MIN_SCORE=")]
    assert line.startswith("#")  # 默认不配，用嵌入器自带的门槛
    assignment = line.lstrip("# ")
    assert "#" not in assignment.partition("=")[2]
    monkeypatch.delenv("RAG_MIN_SCORE")
    env_file.write_text(f"DATABASE_URL=sqlite:///:memory:\nSECRET_KEY=x\n{assignment}\n", encoding="utf-8")
    assert config_module.Settings(_env_file=str(env_file)).RAG_MIN_SCORE == 0.15


def test_embedder_choice_comes_from_settings_when_env_var_absent(monkeypatch):
    monkeypatch.delenv("RAG_EMBEDDING", raising=False)
    monkeypatch.setattr(config_module.settings, "RAG_EMBEDDING", "openai")
    monkeypatch.setattr(config_module.settings, "RAG_EMBEDDING_MODEL", "text-embedding-v3")
    monkeypatch.setattr(config_module.settings, "OPENAI_API_KEY", "sk-test")
    monkeypatch.setattr(config_module.settings, "OPENAI_BASE_URL", "https://llm.example.test/v1")

    embedder = get_embedder()

    assert isinstance(embedder, OpenAIEmbedder)
    assert embedder.model == "text-embedding-v3"
    assert str(embedder.client.base_url).startswith("https://llm.example.test/v1")


def test_env_var_overrides_settings_for_embedder_choice(monkeypatch):
    monkeypatch.setenv("RAG_EMBEDDING", "tfidf")
    monkeypatch.setattr(config_module.settings, "RAG_EMBEDDING", "openai")
    monkeypatch.setattr(config_module.settings, "OPENAI_API_KEY", "sk-test")

    assert isinstance(get_embedder(), TfidfEmbedder)


def test_rag_settings_ignore_surrounding_whitespace(monkeypatch):
    """密钥文件、Windows 换行常给值带上首尾空白：原样用的话 "openai\\n" 认不出来，
    带换行的密钥放进请求头还会让 httpx 连同密钥一起报错。只有空白的环境变量当作没设。"""
    monkeypatch.setenv("RAG_EMBEDDING", " openai\r\n")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test\n")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://llm.example.test/v1 ")

    embedder = get_embedder()
    assert isinstance(embedder, OpenAIEmbedder)
    assert embedder.client.api_key == "sk-test"
    assert str(embedder.client.base_url) == "https://llm.example.test/v1/"

    monkeypatch.setenv("RAG_EMBEDDING", "   ")
    monkeypatch.setattr(config_module.settings, "RAG_EMBEDDING", "openai")
    assert isinstance(get_embedder(), OpenAIEmbedder)


# ---------------------------------------------------------------------------
# 5. 演示脚本
# ---------------------------------------------------------------------------
def test_demo_script_walks_through_pipeline():
    proc = subprocess.run(
        [sys.executable, str(PROJECT_ROOT / "scripts" / "rag_demo.py"), "怎么优化仓库库位摆放"],
        capture_output=True,
        text=True,
        cwd=PROJECT_ROOT,
        env={**os.environ, "RAG_EMBEDDING": "tfidf", "RAG_GENERATE": "off"},
    )

    assert proc.returncode == 0, proc.stderr
    assert "仓库库位优化建议" in proc.stdout


# ---------------------------------------------------------------------------
# 第二轮复核：多 worker 自动重建、失败冷却、reindex 加锁、客户端超时
# ---------------------------------------------------------------------------
def _rewrite(path: Path, content: str) -> None:
    """写入后把修改时间往后拨 1 秒，保证文件"指纹"一定变化（有的文件系统时间精度只有秒）。"""
    path.write_text(content, encoding="utf-8")
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))


def test_every_worker_picks_up_knowledge_edits_without_restart(kb):
    """生产环境跑多个 worker：reindex 只落在其中一个上，其他 worker 要自己发现文件改了。"""
    knowledge, docs = kb
    worker_a = SimpleRAGService(knowledge_path=knowledge, docs_dir=docs)
    worker_b = SimpleRAGService(knowledge_path=knowledge, docs_dir=docs)
    assert worker_a.retrieve("橡胶密封件保质期") == worker_b.retrieve("橡胶密封件保质期") == []

    _rewrite(docs / "storage.md", "## 橡胶件存放\n橡胶密封件注意保质期，避光存放。\n")
    worker_a.reindex()

    assert worker_b.retrieve("橡胶密封件保质期")[0]["id"] == "storage.md#1"


def test_broken_edit_keeps_serving_old_index_until_fixed(kb):
    knowledge, docs = kb
    service = SimpleRAGService(knowledge_path=knowledge, docs_dir=docs)
    assert service.retrieve("低于安全库存要补货吗")[0]["id"] == "restock"

    _rewrite(knowledge, '[{"id": "broken",')
    assert service.retrieve("低于安全库存要补货吗")[0]["id"] == "restock"
    assert knowledge.name in service.status()["last_build_error"]

    _rewrite(
        knowledge,
        json.dumps([{"id": "fixed", "title": "盘点", "category": "ops", "content": "每月月底盘点一次"}], ensure_ascii=False),
    )
    assert service.retrieve("每月月底盘点")[0]["id"] == "fixed"
    assert "last_build_error" not in service.status()


def test_failed_first_build_is_not_retried_by_every_request(kb, monkeypatch):
    """嵌入接口挂了：冷却时间内后面的请求直接报错，不再各自排队重建（每次要等十几秒）。"""
    import app.services.rag_service as rag_service_module

    service = SimpleRAGService(knowledge_path=kb[0], docs_dir=kb[1])
    calls = []

    def failing_build():
        calls.append(1)
        raise RuntimeError("embedding API down")

    monkeypatch.setattr(service, "_build_engine", failing_build)
    for _ in range(3):
        with pytest.raises(RuntimeError):
            service.retrieve("补货")
    assert len(calls) == 1

    monkeypatch.setattr(rag_service_module, "BUILD_RETRY_SECONDS", 0)
    with pytest.raises(RuntimeError):
        service.retrieve("补货")
    assert len(calls) == 2


def test_reindex_builds_while_holding_the_build_lock(kb, monkeypatch):
    """reindex 和首次懒加载同时进行时要排队，否则后完成的旧数据会覆盖新索引。"""
    service = SimpleRAGService(knowledge_path=kb[0], docs_dir=kb[1])
    real_build = service._build_engine
    lock_held = []

    def build():
        lock_held.append(service._build_lock.locked())
        return real_build()

    monkeypatch.setattr(service, "_build_engine", build)
    service.reindex()
    assert lock_held == [True]


def test_openai_clients_fail_fast(monkeypatch):
    """检索和生成都在聊天请求里：接口卡住时要快速失败，不能按 SDK 默认 10 分钟超时 + 2 次重试。"""
    import openai
    import app.services.rag_service as rag_service_module
    from app.services.rag.embeddings import OpenAIEmbedder

    created = []

    class FakeOpenAI:
        def __init__(self, **kwargs):
            created.append(kwargs)

    monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)
    monkeypatch.setenv("RAG_GENERATE", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")

    OpenAIEmbedder(api_key="sk-test")
    assert rag_service_module._build_generator() is not None
    assert [(c["timeout"], c["max_retries"]) for c in created] == [(10.0, 1), (30.0, 1)]


# ---------------------------------------------------------------------------
# 第六轮复核：systemd 的 EnvironmentFile 不认行尾注释，"# 说明" 原样进环境变量
# ---------------------------------------------------------------------------
MIN_SCORE_NOTE = "# 相关度门槛；留空用嵌入器自带默认值"


@pytest.mark.parametrize("value", [MIN_SCORE_NOTE, f"  {MIN_SCORE_NOTE}\n"])
def test_rag_min_score_note_in_environment_means_not_set_for_rag(kb, monkeypatch, caplog, value):
    """Settings 把环境变量 RAG_MIN_SCORE="# 说明" 当作没配置还不够：RAG 读门槛走 rag_setting（先读环境变量）。
    以前 float("# 说明") 抛 ValueError，知识库索引永远建不起来：/ai/rag/status、/ai/rag/query 回 503，reindex 回 422。"""
    import app.services.rag_service as rag_service_module

    # 不受开发者自己 .env 的影响（在仓库根目录跑 pytest 会读到）：settings 里这一项按没配置算
    monkeypatch.setattr(config_module.settings, "RAG_MIN_SCORE", None)
    monkeypatch.setenv("RAG_MIN_SCORE", value)
    with caplog.at_level(logging.WARNING, logger="app.services.rag.config"):
        assert rag_service_module._configured_min_score() is None
    assert "RAG_MIN_SCORE" in caplog.text

    service = SimpleRAGService(knowledge_path=kb[0], docs_dir=kb[1])
    status = service.status()
    assert status["min_score"] == TfidfEmbedder.default_min_score  # 用嵌入器自带的门槛
    assert "last_build_error" not in status
    service.reindex()
    assert service.retrieve("低于安全库存要补货吗")[0]["id"] == "restock"

    # 接口用的 rag_service（默认知识库 app/data/rag）：新建一个，免得用上别的测试建好的索引
    assert SimpleRAGService().status()["chunks"] > 0


def test_rag_settings_starting_with_hash_count_as_unset(monkeypatch, caplog):
    """模板里 "OPENAI_BASE_URL=...   # 留空 = OpenAI 官方" 这类行，照着"留空"删掉值、留着说明：systemd 传进来的值是
    "# 留空 = OpenAI 官方"，python-dotenv 读 .env 也一样（见上面 RAG_MIN_SCORE 的测试）。以 # 开头的一律当作没配置。"""
    import openai
    import app.services.rag_service as rag_service_module
    from app.services.rag.config import rag_setting

    # 不受开发者自己 .env 的影响（在仓库根目录跑 pytest 会读到）：settings 里这两项按没配置算（Settings 的默认值）
    monkeypatch.setattr(config_module.settings, "OPENAI_BASE_URL", None)
    monkeypatch.setattr(config_module.settings, "RAG_EMBEDDING", "tfidf")

    note = "# 留空 = OpenAI 官方"
    embedding_note = "# tfidf(默认) | openai"
    monkeypatch.setenv("OPENAI_BASE_URL", note)
    monkeypatch.setenv("RAG_EMBEDDING", f"  {embedding_note}")
    with caplog.at_level(logging.WARNING, logger="app.services.rag.config"):
        assert isinstance(get_embedder(), TfidfEmbedder)  # 没配 = 默认的 TF-IDF
        assert "RAG_EMBEDDING" in caplog.text

        # openai SDK 在 base_url=None 时自己去读环境变量 OPENAI_BASE_URL：客户端要真的用官方地址
        monkeypatch.setenv("RAG_EMBEDDING", "openai")
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        assert str(get_embedder().client.base_url) == "https://api.openai.com/v1/"
        assert "OPENAI_BASE_URL" in caplog.text
    assert note not in caplog.text and embedding_note not in caplog.text  # 只报名字，不把值写进日志

    # .env 里同样的写法（经由 settings，没有环境变量）
    monkeypatch.delenv("OPENAI_BASE_URL")
    monkeypatch.setattr(config_module.settings, "OPENAI_BASE_URL", note)
    assert str(get_embedder().client.base_url) == "https://api.openai.com/v1/"

    # 生成环节同样
    created = []

    class FakeOpenAI:
        def __init__(self, **kwargs):
            created.append(kwargs)

    monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)
    monkeypatch.setenv("RAG_GENERATE", "openai")
    monkeypatch.setenv("OPENAI_BASE_URL", note)
    assert rag_service_module._build_generator() is not None
    assert created[-1]["base_url"] == "https://api.openai.com/v1"

    # 正常的值照常生效
    monkeypatch.setenv("OPENAI_BASE_URL", "https://llm.example.test/v1")
    assert rag_setting("OPENAI_BASE_URL") == "https://llm.example.test/v1"
