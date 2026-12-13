"""模块性能优化专项测试：批量预取消除 N+1 / 路由 lower 去重。

运行：python -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from crm_agent.agent import SalesAgent  # noqa: E402
from crm_agent.config import load_settings  # noqa: E402
from crm_agent.context import build_context  # noqa: E402
from crm_agent.nodes.opportunity import batch_opportunities  # noqa: E402
from crm_agent.nodes.profile import build_evidence  # noqa: E402
from crm_agent.nodes.router import _match, decide_intent  # noqa: E402


def _ctx():
    base = load_settings()
    values = {**base.__dict__, "memory_persist": False, "memory_enabled": False}
    return build_context(settings=type(base)(**values), use_llm=False)


def _stable(obj: object) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)


class BulkPrefetchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ctx = _ctx()
        self.addCleanup(self.ctx.store.close)

    def test_bulk_related_has_four_buckets(self) -> None:
        ctx = self.ctx
        related = ctx.store.bulk_related()
        self.assertTrue(related)
        for pack in related.values():
            self.assertIn("advertiser", pack)
            self.assertIn("campaigns", pack)
            self.assertIn("metrics", pack)
            self.assertIn("interactions", pack)
            self.assertLessEqual(len(pack["metrics"]), 3)
            self.assertLessEqual(len(pack["interactions"]), 5)

    def test_prefetched_evidence_byte_identical_for_all_advertisers(self) -> None:
        """批量预取与逐条查询的证据必须逐字节一致（零回归的核心保证）。"""
        ctx = self.ctx
        related = ctx.store.bulk_related()
        advs = ctx.store.list_advertisers(limit=200)
        self.assertTrue(advs)
        for adv in advs:
            aid = adv["advertiser_id"]
            old = build_evidence(ctx, aid)
            new = build_evidence(ctx, aid, prefetched=related.get(aid, {}))
            self.assertEqual(_stable(old), _stable(new), f"evidence differs for {aid}")

    def test_batch_scan_matches_manual_scan_order(self) -> None:
        """批量名单与用逐条查询拼出来的名单必须完全一致。"""
        ctx = self.ctx
        related = ctx.store.bulk_related()
        manual = []
        for adv in ctx.store.list_advertisers(limit=200):
            ev = build_evidence(ctx, adv["advertiser_id"], prefetched=related.get(adv["advertiser_id"], {}))
            if ev and ev["opportunities"]:
                opp = ev["opportunities"][0]
                manual.append((adv["advertiser_id"], opp["type"], opp["score"], opp["expected_uplift"]))
        manual.sort(key=lambda r: (r[2], r[3]), reverse=True)
        manual = manual[:5]

        got = batch_opportunities(ctx)
        actual = [(r["advertiser_id"], r["type"], r["score"], r["uplift"]) for r in got]
        self.assertEqual(actual, manual)

    def test_query_count_is_constant_not_linear(self) -> None:
        """查询次数必须与客户数解耦：全表预取 4 条 + list_advertisers 1 条。"""
        ctx = self.ctx
        orig = ctx.store.query
        calls = [0]

        def counted(*args: object, **kwargs: object) -> list:
            calls[0] += 1
            return orig(*args, **kwargs)  # type: ignore[operator]

        ctx.store.query = counted  # type: ignore[assignment]
        calls[0] = 0
        batch_opportunities(ctx)
        total = calls[0]
        # 42 个客户若走旧路径会是 168+ 条；批量路径应在个位数
        self.assertLessEqual(total, 10, f"批量扫描发了 {total} 条查询，疑似 N+1 回归")


class RouterOptimizationTests(unittest.TestCase):
    def test_match_single_and_repeated_lower_equivalent(self) -> None:
        words = ("ROAS", "转化率", "续费")
        for text in ("A003 的 ROAS 怎么样", "续费窗口是什么时候", "转化率下滑了"):
            expected = sum(1 for w in words if w.lower() in text.lower())
            self.assertEqual(_match(text, words), expected)

    def test_decide_intent_unchanged_by_lower_optimization(self) -> None:
        cases = [
            ("A003 现在有什么商机", "A003", "opportunity"),
            ("A003 转化率下滑，怎么优化", "A003", "analysis"),
            ("今天该优先跟进哪些客户", None, "opportunity"),
            ("怎么谈续费", None, "knowledge"),
            ("你好", None, "smalltalk"),
        ]
        for text, adv, want in cases:
            intent, _ = decide_intent(text, adv)
            self.assertEqual(intent, want, text)


class MainPathRegressionTests(unittest.TestCase):
    def test_batch_and_single_answers_stable(self) -> None:
        """优化后主链仍能给出完整回答且意图正确。"""
        agent = SalesAgent(use_llm=False)
        try:
            for question, want in (
                ("今天该优先跟进哪些客户", "opportunity"),
                ("A003 现在有什么商机", "opportunity"),
                ("各行业消耗汇总", "analysis"),
            ):
                result = agent.ask(question, thread_id="opt-" + question)
                self.assertEqual(result["intent"], want)
                self.assertGreater(len(result["answer"]), 50)
        finally:
            agent.close()


if __name__ == "__main__":
    unittest.main()
