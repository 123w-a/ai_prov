"""Recall@k 度量内核的确定性回归测试（不依赖模型与索引）。"""

import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from benchmarks.recall import evaluate_recall, index_ready
from benchmarks.retrieval_cases import CASES


def _fake_retriever(mapping: dict[str, list[str]]):
    return lambda query: mapping.get(query, [])


class RecallMetricTest(unittest.TestCase):
    def test_full_recall_when_keywords_in_top_k(self):
        mapping = {
            "q1": ["含嘌呤的文档", "尿酸说明"],
            "q2": ["提到胎盘", "酮体出现"],
        }
        cases = [
            {"id": "a", "query": "q1", "expect_keywords": ["嘌呤", "尿酸"]},
            {"id": "b", "query": "q2", "expect_keywords": ["胎盘"]},
        ]

        report = evaluate_recall(cases, _fake_retriever(mapping), k=2)

        self.assertEqual(report["recall"], 1.0)
        self.assertTrue(all(c["hit"] for c in report["cases"]))

    def test_keyword_beyond_k_window_counts_as_miss(self):
        cases = [{"id": "a", "query": "q1", "expect_keywords": ["关键词"]}]

        report = evaluate_recall(cases, _fake_retriever({"q1": ["无关", "无关"]}), k=2)

        self.assertEqual(report["recall"], 0.0)
        self.assertEqual(report["cases"][0]["missing"], ["关键词"])

    def test_partial_recall_is_fraction(self):
        cases = [
            {"id": "a", "query": "q1", "expect_keywords": ["命中"]},
            {"id": "b", "query": "q2", "expect_keywords": ["落空"]},
        ]
        mapping = {"q1": ["命中文档"], "q2": ["别的"]}

        report = evaluate_recall(cases, _fake_retriever(mapping), k=1)

        self.assertEqual(report["recall"], 0.5)

    def test_real_case_table_shapes_are_complete(self):
        for case in CASES:
            self.assertIn("id", case)
            self.assertIn("query", case)
            self.assertTrue(case["expect_keywords"], case["id"])

    def test_index_ready_false_for_missing_or_empty(self):
        self.assertFalse(index_ready(Path(__file__).with_name(".no-such-index")))
        empty = Path(__file__).with_name(".empty-index-dir")
        empty.mkdir(exist_ok=True)
        try:
            self.assertFalse(index_ready(empty))
        finally:
            empty.rmdir()


class MetricSemanticsTest(unittest.TestCase):
    """P8：报告必须自述口径——这是案例关键词命中率，不是文档级 recall。"""

    def test_report_carries_metric_definition_and_alias(self):
        cases = [{"id": "a", "query": "q1", "expect_keywords": ["命中"]}]
        report = evaluate_recall(cases, _fake_retriever({"q1": ["命中文档"]}), k=1)

        self.assertIn("metric_definition", report)
        self.assertIn("案例", report["metric_definition"])
        self.assertEqual(report["case_keyword_hit_rate"], report["recall"])
        self.assertIn("不等于文档级 recall@k", report["metric_definition"])
        self.assertIn("不等于答案正确率", report["metric_definition"])

    def test_any_keyword_hit_counts_case_as_hit_and_lists_rest_missing(self):
        """口径钉死：任一关键词命中即案例命中；未命中的关键词仍逐项列出。"""
        cases = [{"id": "a", "query": "q1", "expect_keywords": ["有", "没有"]}]
        report = evaluate_recall(cases, _fake_retriever({"q1": ["这里有"]}), k=1)

        self.assertTrue(report["cases"][0]["hit"])
        self.assertEqual(report["cases"][0]["found"], ["有"])
        self.assertEqual(report["cases"][0]["missing"], ["没有"])
        self.assertEqual(report["recall"], 1.0)

    def test_no_cases_yields_zero_not_exception(self):
        report = evaluate_recall([], _fake_retriever({}), k=1)

        self.assertEqual(report["recall"], 0.0)
        self.assertEqual(report["case_keyword_hit_rate"], 0.0)
        self.assertEqual(report["cases"], [])


class _Hit:
    def __init__(self, text):
        self.text = text


class _FakeStore:
    def __init__(self, count):
        self.collection = type("C", (), {"count": staticmethod(lambda: count)})()


class _FakeCliRetriever:
    """CLI 层替身：只实现 main() 用到的 store.collection.count / search。"""

    def __init__(self, count=1, text=""):
        self.store = _FakeStore(count)
        self._text = text

    def search(self, query, n_results=5):
        return type("R", (), {"hits": [_Hit(self._text)]})()


class RecallCliSemanticsTest(unittest.TestCase):
    """P8：SKIPPED / 未达阈值 / 通过 三态必须分开，退出码不能单独当证据。"""

    def _run(self, retriever=None, exc=None, argv=None):
        import benchmarks.recall as recall_mod

        def fake_get_retriever(*args, **kwargs):
            if exc is not None:
                raise exc
            return retriever

        buf = io.StringIO()
        old_argv = sys.argv
        sys.argv = ["recall.py", "--k", "5"] + (argv or [])
        try:
            with patch("rag.retriever.get_retriever", fake_get_retriever):
                with contextlib.redirect_stdout(buf):
                    code = recall_mod.main()
        finally:
            sys.argv = old_argv
        return code, json.loads(buf.getvalue().strip().splitlines()[-1])

    def test_empty_index_is_skipped_not_passed(self):
        code, payload = self._run(retriever=_FakeCliRetriever(count=0))

        self.assertEqual(code, 0)                      # 历史兼容：环境缺失不报失败退出码
        self.assertEqual(payload["skipped"], "chroma collection is empty")
        self.assertIsNone(payload["passed"])           # 但绝不能说"通过"

    def test_retriever_init_failure_is_skipped_not_passed(self):
        code, payload = self._run(exc=RuntimeError("no model"))

        self.assertEqual(code, 0)
        self.assertIn("retriever init failed", payload["skipped"])
        self.assertIsNone(payload["passed"])

    def test_below_threshold_exits_nonzero(self):
        # 关键词一个都不命中 -> recall 0.0 < 默认阈值
        code, payload = self._run(retriever=_FakeCliRetriever(text="无关内容"))

        self.assertEqual(code, 1)
        self.assertIsNone(payload["skipped"])
        self.assertIs(payload["passed"], False)
        self.assertEqual(payload["recall"], 0.0)

    def test_all_keywords_hit_passes(self):
        all_keywords = " ".join(
            kw for case in CASES for kw in case["expect_keywords"]
        )
        code, payload = self._run(retriever=_FakeCliRetriever(text=all_keywords))

        self.assertEqual(code, 0)
        self.assertIs(payload["passed"], True)
        self.assertEqual(payload["recall"], 1.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
