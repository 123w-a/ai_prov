"""Recall@k 度量：纯函数内核 + 可跳过的离线 CLI。

约定与 docs/benchmarking.md 一致——依赖缺失时显式 SKIPPED 并注明原因，
绝不把"没跑成"伪装成"通过"。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Callable, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from benchmarks.retrieval_cases import CASES  # noqa: E402

# 指标口径（P8 修正）：本模块的 recall 是「案例级关键词命中率」——
# 一个案例的任一 expect 关键词出现在 top-k 文本并集里，该案例即算命中。
# 它**不是**标准文档级 recall@k（没有按标准文档 ID 对齐），
# 也**不是**回答正确率或忠实度。历史字段 recall 为兼容保留，含义不变；
# 新增 case_keyword_hit_rate 与 metric_definition 让报告自述口径。
METRIC_DEFINITION = (
    "case_keyword_hit_rate = 案例中任一预期关键词出现在 top-k 检索文本并集即该案例命中；"
    "命中案例数 / 案例总数。不等于文档级 recall@k，不等于答案正确率/忠实度。"
    "recall 字段为历史兼容别名，与 case_keyword_hit_rate 同值同义。"
)


def evaluate_recall(
    cases: list[dict], retrieve_fn: Callable[[str], Sequence[str]], k: int
) -> dict:
    """案例级 recall@k：任一 expect 关键词出现在 top-k 文本并集即算命中。"""

    results = []
    for case in cases:
        docs = list(retrieve_fn(case["query"]))[:k]
        joined = "\n".join(docs)
        found = [kw for kw in case["expect_keywords"] if kw in joined]
        missing = [kw for kw in case["expect_keywords"] if kw not in joined]
        results.append({
            "id": case["id"],
            "hit": bool(found),
            "found": found,
            "missing": missing,
        })
    recall = (sum(1 for r in results if r["hit"]) / len(results)) if results else 0.0
    return {
        "k": k,
        "recall": round(recall, 4),
        "case_keyword_hit_rate": round(recall, 4),
        "metric_definition": METRIC_DEFINITION,
        "cases": results,
    }


def index_ready(kb_dir: Path) -> bool:
    """Chroma 持久目录存在且非空才认为索引可用。"""

    return kb_dir.is_dir() and any(kb_dir.iterdir())


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--k", type=int, default=3)
    parser.add_argument("--min-recall", type=float, default=0.75)
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args()

    # P8：SKIPPED 必须与"评估完成但低于阈值"严格分离。
    # 三个结果分支：
    #   1) 环境不可用          -> {"skipped": 原因, "passed": null}，退出 0（历史兼容）
    #   2) 评估完成但低于阈值  -> skipped=null, passed=false，退出 1
    #   3) 评估通过            -> skipped=null, passed=true，退出 0
    # 封装层必须读 JSON 的 skipped/passed 字段，不能只看进程退出码。
    try:
        from rag.retriever import get_retriever

        retriever = get_retriever()
        indexed = retriever.store.collection.count()
    except Exception as exc:
        # 注意：import 失败（依赖缺失）也归入 SKIPPED，而不是让 CLI 直接 traceback。
        print(json.dumps({"skipped": f"retriever init failed: {exc}", "passed": None},
                         ensure_ascii=False))
        return 0
    if not indexed:
        print(json.dumps({"skipped": "chroma collection is empty", "passed": None},
                         ensure_ascii=False))
        return 0

    def retrieve(query: str) -> list[str]:
        return [hit.text or "" for hit in retriever.search(query, n_results=args.k).hits]

    report = {"skipped": None, **evaluate_recall(CASES, retrieve, k=args.k)}
    report["min_recall"] = args.min_recall
    report["passed"] = report["recall"] >= args.min_recall
    payload = json.dumps(report, ensure_ascii=False)
    print(payload)
    if args.output:
        args.output.write_text(payload, encoding="utf-8")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
