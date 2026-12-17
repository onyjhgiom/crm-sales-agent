"""可选向量检索层：bge 嵌入 + ChromaDB，与 BM25 组成混合检索。

设计边界（对齐 AGENTS.md 首要原则）：
- 接口与 rag.KnowledgeBase 完全一致：retrieve(query, top_k, per_doc_limit) -> list[Hit]，
  调用方（knowledge 节点 / 工具层）无需感知底层是 BM25 还是向量；
- 默认关闭（VECTOR_RETRIEVAL_ENABLED=false）：Context 仍构建纯 BM25 知识库，
  主链与评估路径逐字节不变（零回归门禁）；
- chromadb / fastembed 缺失、初始化失败或检索出错时自动降级回纯 BM25，服务不中断；
- 嵌入模型由 fastembed 缓存到本地，首次启用需联网下载一次，之后完全离线可用；
- 检索分数为 RRF 融合分（60 + 排名），与 BM25 的 TF-IDF 分不是同一量纲，
  因此 stats() 里显式标注 mode，避免评估口径混用。
"""

from __future__ import annotations

import logging

from .rag import Hit, KnowledgeBase

log = logging.getLogger("crm_agent.tools.vector_rag")

_RRF_K = 60.0


def rrf_fuse(
    chunks: list,
    id_index: dict[str, int],
    bm25_hits: list[Hit],
    vector_hits: list[Hit],
    top_k: int,
    per_doc_limit: int,
) -> list[Hit]:
    """BM25 与向量命中按 RRF 融合排序（纯函数，便于单测）。

    两边都命中的块加权更高；分数只用于排序，不进回答正文。
    截断规则与 BM25 一致：分数降序 + 同一文档最多 per_doc_limit 块。
    """
    fused: dict[int, float] = {}
    for rank, hit in enumerate(bm25_hits):
        idx = id_index[hit.chunk.doc_id]
        fused[idx] = fused.get(idx, 0.0) + 1.0 / (_RRF_K + rank + 1)
    for rank, hit in enumerate(vector_hits):
        idx = id_index[hit.chunk.doc_id]
        fused[idx] = fused.get(idx, 0.0) + 1.0 / (_RRF_K + rank + 1)

    picked: list[Hit] = []
    counts: dict[str, int] = {}
    for idx, score in sorted(fused.items(), key=lambda kv: kv[1], reverse=True):
        chunk = chunks[idx]
        if counts.get(chunk.source, 0) >= per_doc_limit:
            continue
        picked.append(Hit(chunk, round(score, 3)))
        counts[chunk.source] = counts.get(chunk.source, 0) + 1
        if len(picked) >= top_k:
            break
    return picked


class HybridKnowledgeBase:
    """BM25 + 向量（bge-m3 / Chroma）混合检索，RRF 融合排序。

    块切分、文档遍历与 BM25 半边直接复用 rag.KnowledgeBase；向量半边只在
    实例化时构建（EphemeralClient 每次重建，PersistentClient 按 count 幂等跳过）。
    """

    def __init__(
        self,
        knowledge_dir: str,
        embedding_model: str = "BAAI/bge-small-zh-v1.5",
        collection: str = "crm_knowledge",
        persist_dir: str = "",
    ) -> None:
        self._bm25 = KnowledgeBase(knowledge_dir)
        self._chunks = self._bm25.chunks
        self._id_index = {c.doc_id: i for i, c in enumerate(self._chunks)}

        # 可选依赖：缺包抛 ImportError，由 build_context 捕获后回退纯 BM25
        from chromadb import EphemeralClient, PersistentClient  # noqa: PLC0415
        from fastembed import TextEmbedding  # noqa: PLC0415

        self._embedder = TextEmbedding(model_name=embedding_model)
        client = PersistentClient(path=persist_dir) if persist_dir else EphemeralClient()
        self._collection = client.get_or_create_collection(
            name=collection, metadata={"hnsw:space": "cosine"}
        )
        # 幂等构建：块数不一致时全量 upsert（知识库只有几十块，构建成本秒级；
        # 嵌入由 fastembed 本地缓存，重建不重复下载模型）
        if self._collection.count() != len(self._chunks):
            texts = [c.text for c in self._chunks]
            self._collection.upsert(
                ids=[c.doc_id for c in self._chunks],
                documents=texts,
                embeddings=[e.tolist() for e in self._embedder.embed(texts)],
            )

    def _vector_hits(self, query: str, top_k: int) -> list[Hit]:
        emb = next(iter(self._embedder.embed([query]))).tolist()
        res = self._collection.query(
            query_embeddings=[emb],
            n_results=min(max(top_k, 1), len(self._chunks)),
            include=["distances"],
        )
        hits: list[Hit] = []
        for doc_id, dist in zip(res["ids"][0], res["distances"][0]):
            idx = self._id_index.get(doc_id)
            if idx is None:
                continue
            # cosine 距离 -> 相似度（融合只用到排名，数值本身不进回答）
            hits.append(Hit(self._chunks[idx], 1.0 - float(dist)))
        return hits

    def retrieve(self, query: str, top_k: int = 4, per_doc_limit: int = 2) -> list[Hit]:
        if not self._chunks:
            return []
        bm25_hits = self._bm25.retrieve(query, top_k=max(top_k * 2, 8), per_doc_limit=99)
        try:
            vector_hits = self._vector_hits(query, top_k=max(top_k * 2, 8))
        except Exception as exc:  # noqa: BLE001 - 向量失败降级纯 BM25，不回显内部信息
            log.warning("向量检索失败，本轮回退 BM25：%s", type(exc).__name__)
            vector_hits = []

        return rrf_fuse(
            chunks=self._chunks,
            id_index=self._id_index,
            bm25_hits=bm25_hits,
            vector_hits=vector_hits,
            top_k=top_k,
            per_doc_limit=per_doc_limit,
        )

    def stats(self) -> dict:
        stats = self._bm25.stats()
        stats["mode"] = "hybrid(bm25+vector)"
        stats["collection"] = self._collection.name
        stats["vector_docs"] = self._collection.count()
        return stats
