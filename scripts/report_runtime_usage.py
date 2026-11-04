# scripts/report_runtime_usage.py
# 用量记录离线盘点：只读 usage.jsonl，不联网、不改任何运行数据。
#
# 背景（P4 口径核对）：usage.jsonl 的 calls 字段是"抽到 usage 的消息块数"，
# 不是模型请求次数，更不是逻辑请求数——一次请求会流过多个流式块，重试失败的
# 块通常没有 usage。v2 记录（v>=2）额外带 usage_blocks / msgs_seen / usage_missing。
#
# 实测口径警告（2026-11-04，一次真实对话）：
#   单轮 msgs_seen=1575、usage_blocks=3 → 若把 msgs_seen 当分母，会得出
#   "缺失率 99.8%"，但那 1572 个"缺 usage 的块"绝大多数是 token 分片，
#   本来就只在该轮最后一次聚合时给 usage，不代表调用丢失。
#   因此本报告把它写成"无 usage 的流式块占比"，并另给"平均每轮含 usage 块数"，
#   后者才是接近"这轮做了几次模型调用"的可读指标。
#
# 用法：
#   .venv\Scripts\python.exe scripts\report_runtime_usage.py
#   .venv\Scripts\python.exe scripts\report_runtime_usage.py --file <usage.jsonl 路径>
#
# 金额：没有价格版本、币种与模型计价依据，一律留空，不做任何折算。

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# 让脚本在任意工作目录下都能 import 项目的 infrastructure.paths
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from infrastructure.paths import LOG_DIR  # noqa: E402

METRIC_DEFINITION = (
    "calls = 含 usage 的消息块数（历史字段，含义未变）；"
    "usage_blocks = 同 calls（v2 显式化）；"
    "msgs_seen = 流入计量的流式块总数（含 token 分片，不是模型调用次数）；"
    "usage_missing = msgs_seen - usage_blocks；这些块没带 usage，只说明该块未给用量，"
    "不等于调用丢失——流式端点通常只在最后一个聚合块给 usage；"
    "每轮含 usage 块数 ≈ 该轮实际产生用量的调用批次，是可读的调用量近似值；"
    "tokens_unknown = true 表示该轮一个 usage 都没抓到，记录里的 token 字段是占位 0，"
    "不得计入真实消耗（v2 起整轮未计量的轮次也会落一条，不再消失）；"
    "in_prompt/in_cached/in_cache_create/out/total 为流式块逐块累加——"
    "多数端点 usage 只挂最后一块，但并非所有提供商都如此，逐块累加是当前实现口径，"
    "重复或增量口径造成的偏差未在本报告校正。"
    "逻辑请求数、模型调用次数、SDK 尝试次数在本数据源中不可得，一律 unknown。"
)


def _load_rows(path: Path) -> list[dict]:
    rows: list[dict] = []
    if not path.exists():
        return rows
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except Exception:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description="用量记录离线盘点（只读）")
    parser.add_argument("--file", type=Path, default=LOG_DIR / "usage.jsonl",
                        help="usage.jsonl 路径（默认取运行时日志目录）")
    parser.add_argument("--last", type=int, default=0, help="只统计最近 N 条（0=全部）")
    args = parser.parse_args()

    rows = _load_rows(args.file)
    if args.last > 0:
        rows = rows[-args.last:]

    print(f"文件: {args.file}")
    print(f"存在: {args.file.exists()}")
    print(f"记录数: {len(rows)}")
    if not rows:
        print("窗口: 无")
        print("口径: " + METRIC_DEFINITION)
        print("金额: 留空（无价格版本/币种/计价依据，不编造）")
        return 0

    v2 = [r for r in rows if int(r.get("v") or 0) >= 2]
    v1 = [r for r in rows if int(r.get("v") or 0) < 2]

    known_tokens = sum(int(r.get("total") or 0) for r in rows)
    calls_total = sum(int(r.get("calls") or 0) for r in rows)
    # 整轮一个 usage 都没抓到的记录：token 字段是占位 0，必须单独计数，不能混进"已知消耗"。
    unknown_rows = [r for r in rows if r.get("tokens_unknown") is True]

    # 缺失率只在 v2 记录内统计；v1 记录无 msgs_seen，缺失率 unknown。
    v2_msgs = sum(int(r.get("msgs_seen") or 0) for r in v2)
    v2_missing = sum(int(r.get("usage_missing") or 0) for r in v2)
    miss_ratio = (v2_missing / v2_msgs) if v2_msgs else None

    timestamps = sorted(str(r.get("ts") or "") for r in rows if r.get("ts"))
    window = f"{timestamps[0]} .. {timestamps[-1]}" if timestamps else "记录无 ts 字段"

    sessions = {str(r.get("session_id") or "") for r in rows}

    print(f"窗口: {window}（{'最近 %d 条' % args.last if args.last else '全部'}）")
    print(f"已知 token 合计（逐块累加口径，含未知轮占位 0）: {known_tokens}")
    print(f"含 usage 块合计（calls）: {calls_total}")
    print(f"整轮未计量记录（tokens_unknown）: {len(unknown_rows)} 条"
          f"{'，其 token 未知、不按 0 统计' if unknown_rows else ''}")
    print(f"v2 记录: {len(v2)} 条；v1 及更早: {len(v1)} 条")
    if v2:
        print(f"v2 内流式块合计（msgs_seen）: {v2_msgs}；其中无 usage 的块: {v2_missing}")
        if miss_ratio is not None:
            print(
                f"无 usage 的流式块占比（块级，v2 记录内）: {miss_ratio:.1%}"
                "（多为 token 分片，不代表调用丢失）"
            )
        avg_blocks = sum(int(r.get("usage_blocks") or 0) for r in v2) / len(v2)
        print(f"平均每轮含 usage 块数（≈每轮产生用量的调用批次）: {avg_blocks:.2f}")
    else:
        print("无 usage 块占比: unknown（全部记录无 msgs_seen 字段）")
    print(f"涉及 session 数: {len(sessions)}")
    print()
    print("口径: " + METRIC_DEFINITION)
    print("金额: 留空（无价格版本/币种/计价依据，不编造）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
