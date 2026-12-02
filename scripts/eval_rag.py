"""RAG 检索质量评估：对 resources/rag_eval_set.json 跑真实检索，输出命中率报告。

用法：
    .venv/Scripts/python.exe scripts/eval_rag.py --k 3 --output resources/rag_eval.latest.json

指标（文档级锚定，样本约定见 rag_eval_set.json 头部说明）：
  hit_rate@k   top-k 中至少一条 source 含期望锚点的 query 比例——召回是否找对文档
  mrr          第一条期望命中的平均倒数排名——对的方向排得靠不靠前
  precision@k  top-k 中期望命中条目的平均占比——噪声比例的粗粒度观察

说明：
  · 首次运行会加载本地 embedding 模型（bge），冷启动较慢属正常；
  · 本脚本不进 CI（真实索引/模型依赖，与 validation_matrix 的 offline 原则一致），
    作为手动评估入口与改造前后的对照基线。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_EVAL_SET = Path(__file__).resolve().parent / "rag_eval_set.json"


def main() -> int:
    parser = argparse.ArgumentParser(description="RAG 检索质量评估")
    parser.add_argument("--k", type=int, default=None, help="取 top-k 评估（默认用评估集的 k）")
    parser.add_argument("--limit", type=int, default=None, help="只评估前 N 条样本（调试用）")
    parser.add_argument("--output", type=Path, default=None, help="报告输出路径")
    args = parser.parse_args()

    spec = json.loads(_EVAL_SET.read_text(encoding="utf-8"))
    items = spec["items"]
    if args.limit:
        items = items[: args.limit]
    k = args.k or int(spec.get("k", 3))

    sys.path.insert(0, str(_ROOT))
    from rag.retriever import get_retriever

    retriever = get_retriever()
    results = []
    hit_count = 0
    rr_total = 0.0
    precision_total = 0.0
    started = time.monotonic()

    for item in items:
        query = item["query"]
        expect = item["expect_source"]
        response = retriever.search(query, n_results=k)
        hits = response.hits or []
        matched_ranks = [
            rank
            for rank, hit in enumerate(hits, start=1)
            if expect in hit.source
        ]
        hit = bool(matched_ranks)
        rr = 1.0 / matched_ranks[0] if matched_ranks else 0.0
        precision = len(matched_ranks) / len(hits) if hits else 0.0
        hit_count += int(hit)
        rr_total += rr
        precision_total += precision
        results.append({
            "id": item["id"],
            "query": query,
            "expect_source": expect,
            "hit": hit,
            "first_match_rank": matched_ranks[0] if matched_ranks else None,
            "top_sources": [h.source for h in hits],
            "error": response.error,
        })
        flag = "HIT " if hit else "MISS"
        print(f"[{flag}] {item['id']}  expect={expect}  rank={matched_ranks[:1]}")

    total = len(items) or 1
    report = {
        "k": k,
        "total": len(items),
        "hit_rate": round(hit_count / total, 4),
        "mrr": round(rr_total / total, 4),
        "precision": round(precision_total / total, 4),
        "elapsed_s": round(time.monotonic() - started, 1),
        "results": results,
    }
    output = args.output or (_ROOT / "resources" / "rag_eval.latest.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print(
        f"\nhit_rate@{k}={report['hit_rate']}  mrr={report['mrr']}  "
        f"precision@{k}={report['precision']}  ({report['elapsed_s']}s)"
    )
    print(f"report -> {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())