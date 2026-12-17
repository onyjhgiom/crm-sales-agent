"""向量检索层专项测试：RRF 融合逻辑 + 可选依赖缺失时的回退。

运行：python -m unittest discover -s tests -v
（chromadb / fastembed 不在本文件做真实模型下载；真实检索用 scripts 或手动验证）
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from crm_agent.config import Settings, load_settings  # noqa: E402
from crm_agent.context import build_context  # noqa: E402
from crm_agent.tools.rag import Chunk, Hit, KnowledgeBase  # noqa: E402
from crm_agent.tools.vector_rag import rrf_fuse  # noqa: E402


def _kb(tmpdir: str) -> KnowledgeBase:
    with open(os.path.join(tmpdir, "a.md"), "w", encoding="utf-8") as f:
        f.write("# 文档A\n\n## 续费\n续费流程：提前 30 天提醒续费。\n\n## 流失\n流失预警信号。\n")
    with open(os.path.join(tmpdir, "b.md"), "w", encoding="utf-8") as f:
        f.write("# 文档B\n\n## 报价\n产品线与报价说明。\n")
    return KnowledgeBase(tmpdir)


class RrfFuseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: _rmtree(self.tmp))
        self.kb = _kb(self.tmp)
        self.id_index = {c.doc_id: i for i, c in enumerate(self.kb.chunks)}

    def test_hybrid_promotes_chunks_hit_by_both(self):
        chunks = self.kb.chunks
        # 模拟：BM25 命中块0/块2，向量命中块1/块2 → 共同命中的块2 融合分最高
        bm25 = [Hit(chunks[0], 5.0), Hit(chunks[2], 2.0)]
        vec = [Hit(chunks[1], 0.9), Hit(chunks[2], 0.8)]
        picked = rrf_fuse(chunks, self.id_index, bm25, vec, top_k=3, per_doc_limit=99)
        self.assertEqual(picked[0].chunk.doc_id, chunks[2].doc_id)
        self.assertEqual(len(picked), 3)

    def test_per_doc_limit_and_top_k(self):
        chunks = self.kb.chunks
        bm25 = [Hit(chunks[0], 5.0), Hit(chunks[1], 4.0)]
        picked = rrf_fuse(chunks, self.id_index, bm25, [], top_k=1, per_doc_limit=1)
        self.assertEqual(len(picked), 1)
        self.assertEqual(picked[0].chunk.doc_id, chunks[0].doc_id)

    def test_empty_inputs(self):
        self.assertEqual(rrf_fuse([], {}, [], [], top_k=4, per_doc_limit=2), [])
        self.assertEqual(rrf_fuse(self.kb.chunks, self.id_index, [], [], 4, 2), [])


class ContextFallbackTest(unittest.TestCase):
    def _ctx(self, enabled: bool) -> object:
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: _rmtree(tmp))
        with open(os.path.join(tmp, "a.md"), "w", encoding="utf-8") as f:
            f.write("# 文档A\n\n内容。\n")
        base = load_settings()
        values = {
            **base.__dict__,
            "knowledge_dir": tmp,
            "vector_retrieval_enabled": enabled,
            "memory_enabled": False,
            "planning_enabled": False,
            "langchain_enabled": False,
        }
        return build_context(settings=Settings(**values), use_llm=False)

    def test_default_stays_bm25(self):
        """默认关闭向量检索：kb 必须是纯 BM25（零回归）。"""
        ctx = self._ctx(False)
        self.assertIsInstance(ctx.kb, KnowledgeBase)
        self.assertNotIn("hybrid", ctx.kb.stats().get("mode", ""))

    def test_vector_enabled_missing_deps_falls_back(self):
        """开启向量检索但 vector_rag 不可导入：回退纯 BM25，不中断启动。"""
        with mock.patch.dict("sys.modules", {"crm_agent.tools.vector_rag": None}):
            ctx = self._ctx(True)
        self.assertIsInstance(ctx.kb, KnowledgeBase)


def _rmtree(path: str) -> None:
    import shutil

    shutil.rmtree(path, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
