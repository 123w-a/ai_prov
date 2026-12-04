"""Agent 轨迹观测的确定性回归测试（真实 trace 文件一律打 patch 隔离）。"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent import trace as agent_trace


class AgentTraceTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / ".agent-trace-test.jsonl"
        self.patcher = patch.object(agent_trace, "_FILE", self.path)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        self._tmp.cleanup()

    def test_decorator_records_node_cost_and_passes_result(self):
        @agent_trace.trace_node("chef_think")
        def node(state):
            return {"messages": ["ok"]}

        state = {"messages": ["a" * 3, "b" * 5]}

        self.assertEqual(node(state), {"messages": ["ok"]})

        record = json.loads(self.path.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(record["node"], "chef_think")
        self.assertGreaterEqual(record["ms"], 0)
        self.assertEqual(record["msgs"], 2)
        self.assertEqual(record["chars"], 8)
        self.assertIn("ts", record)

    def test_append_failure_is_silent_for_caller(self):
        blocker = Path(self._tmp.name) / ".agent-trace-block"
        target = blocker / "x.jsonl"

        try:
            blocker.write_text("占据同名路径，使目录创建必然失败", encoding="utf-8")
            with patch.object(agent_trace, "_FILE", target):
                @agent_trace.trace_node("ask_user")
                def node(_state):
                    return "unchanged"

                self.assertEqual(node({}), "unchanged")
        finally:
            blocker.unlink(missing_ok=True)

        self.assertFalse(target.exists())

    def test_state_both_dict_and_object_shapes_supported(self):
        class ObjState:
            messages = [type("M", (), {"content": "你好"})()]

        @agent_trace.trace_node("verify_answer")
        def node(state):
            return None

        with patch.object(agent_trace, "_append") as spy:
            node({"messages": []})
            node(ObjState())
            calls = [c.args[0] for c in spy.call_args_list]

        self.assertEqual([c["msgs"] for c in calls], [0, 1])
        self.assertEqual(calls[1]["chars"], 2)

    def test_records_session_and_turn_seq_for_per_turn_attribution(self):
        """按轮归因的唯一锚点：没有这两个字段就只能靠时间间隔猜轮次边界。"""

        @agent_trace.trace_node("chef_think")
        def node(state):
            return {"messages": []}

        node({"messages": [], "session_id": "user_1", "turn_seq": 7})

        record = json.loads(self.path.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(record["session_id"], "user_1")
        self.assertEqual(record["turn_seq"], 7)

    def test_missing_session_and_turn_seq_fall_back_to_empty_and_zero(self):
        @agent_trace.trace_node("chef_think")
        def node(state):
            return {"messages": []}

        node({"messages": []})

        record = json.loads(self.path.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(record["session_id"], "")
        self.assertEqual(record["turn_seq"], 0)

    def test_turn_seq_prefers_value_produced_by_the_node(self):
        """入口节点在本轮把 turn_seq 自增，记录必须落在这一轮而不是上一轮。"""

        @agent_trace.trace_node("condense_history")
        def node(state):
            return {"turn_seq": 8, "messages": []}

        node({"messages": [], "turn_seq": 7})

        record = json.loads(self.path.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(record["turn_seq"], 8)

    def test_diag_records_guardrail_fields_without_model_text(self):
        """护栏判定要落盘（用来定位谁把这一轮打回的），但正文绝不进观测文件。"""

        @agent_trace.trace_node("verify_answer")
        def node(state):
            return {
                "verify_status": "retry",
                "verify_attempts": 2,
                "tool_rounds": 3,
                "tool_budget_exhausted": False,
                "verify_violated": ["过敏原:花生及其制品"],
                "messages": ["模型正文不该进 diag"],
            }

        node({"messages": []})

        diag = json.loads(self.path.read_text(encoding="utf-8").splitlines()[-1])["diag"]
        self.assertEqual(diag["verify_status"], "retry")
        self.assertEqual(diag["verify_attempts"], 2)
        self.assertEqual(diag["tool_rounds"], 3)
        self.assertFalse(diag["tool_budget_exhausted"])
        self.assertEqual(diag["verify_violated"], ["过敏原:花生及其制品"])
        self.assertNotIn("messages", diag)

    def test_diag_absent_when_node_returns_non_dict(self):
        @agent_trace.trace_node("ask_user")
        def node(_state):
            return "unchanged"

        node({"messages": []})

        record = json.loads(self.path.read_text(encoding="utf-8").splitlines()[-1])
        self.assertNotIn("diag", record)


class AgentTraceV2Test(unittest.TestCase):
    """P3a：异常分支也要有结束轨迹；原异常必须原样传播。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / ".agent-trace-test.jsonl"
        self.patcher = patch.object(agent_trace, "_FILE", self.path)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        self._tmp.cleanup()

    def _last_record(self) -> dict:
        return json.loads(self.path.read_text(encoding="utf-8").splitlines()[-1])

    def test_ok_record_has_status_and_version(self):
        @agent_trace.trace_node("chef_think")
        def node(state):
            return {"messages": ["ok"]}

        node({"messages": [], "session_id": "s1", "turn_seq": 3})

        record = self._last_record()
        self.assertEqual(record["status"], "ok")
        self.assertGreaterEqual(record["v"], 2)
        self.assertEqual(record["session_id"], "s1")
        self.assertEqual(record["turn_seq"], 3)

    def test_error_record_keeps_original_exception_and_names_type(self):
        """节点抛异常：轨迹记 status=error + error_type，然后原异常 re-raise。"""

        @agent_trace.trace_node("structure_answer")
        def node(state):
            raise ValueError("含用户正文的异常消息不该进观测文件")

        state = {"messages": [], "session_id": "s2", "turn_seq": 4}
        with self.assertRaises(ValueError):
            node(state)

        record = self._last_record()
        self.assertEqual(record["status"], "error")
        self.assertEqual(record["error_type"], "ValueError")
        self.assertEqual(record["node"], "structure_answer")
        self.assertEqual(record["session_id"], "s2")
        self.assertEqual(record["turn_seq"], 4)
        self.assertIn("ms", record)
        # 异常消息正文与用户内容绝不落盘：整条记录里不能出现那段文字
        self.assertNotIn("用户正文", json.dumps(record, ensure_ascii=False))

    def test_error_and_success_are_separate_records(self):
        calls = {"n": 0}

        @agent_trace.trace_node("flaky")
        def node(state):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("first")
            return {"messages": []}

        with self.assertRaises(RuntimeError):
            node({"messages": []})
        node({"messages": []})

        lines = self.path.read_text(encoding="utf-8").splitlines()
        statuses = [json.loads(l)["status"] for l in lines]
        self.assertEqual(statuses, ["error", "ok"])

    def test_write_failure_increments_memory_counter_only(self):
        """日志不可写：只增内存计数，不抛错、不递归写同一个故障日志。"""
        blocker = Path(self._tmp.name) / ".agent-trace-block2"
        target = blocker / "x.jsonl"
        before = agent_trace.write_failures()

        try:
            blocker.write_text("占据同名路径，使目录创建必然失败", encoding="utf-8")
            with patch.object(agent_trace, "_FILE", target):
                @agent_trace.trace_node("ask_user")
                def node(_state):
                    return "unchanged"

                self.assertEqual(node({}), "unchanged")
        finally:
            blocker.unlink(missing_ok=True)

        self.assertFalse(target.exists())
        self.assertGreater(agent_trace.write_failures(), before)

    def test_decorator_preserves_metadata_and_annotations(self):
        @agent_trace.trace_node("verify_answer")
        def node(state: dict) -> dict:
            """节点文档。"""
            return {}

        self.assertEqual(node.__name__, "node")
        self.assertEqual(node.__doc__, "节点文档。")
        self.assertEqual(node.__annotations__, {"state": dict, "return": dict})

    def test_concurrent_nodes_do_not_mix_records(self):
        """并发写入：每行仍可独立解析，且 session/turn 与 status 不串。"""
        import threading

        @agent_trace.trace_node("concurrent")
        def node(state):
            if state["i"] % 4 == 0:
                raise RuntimeError("boom")
            return {"messages": []}

        def work(i):
            try:
                node({"messages": [], "session_id": f"s{i}", "turn_seq": i, "i": i})
            except RuntimeError:
                pass

        threads = [threading.Thread(target=work, args=(i,)) for i in range(40)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        records = [
            json.loads(line)
            for line in self.path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(records), 40)          # 一次执行一条，不多不少
        ok = [r for r in records if r["status"] == "ok"]
        bad = [r for r in records if r["status"] == "error"]
        self.assertEqual(len(ok), 30)
        self.assertEqual(len(bad), 10)
        for r in records:                            # 每条记录的字段来自同一次调用
            self.assertEqual(r["session_id"], f"s{r['turn_seq']}")
        self.assertEqual({r["error_type"] for r in bad}, {"RuntimeError"})
        self.assertTrue(all("error_type" not in r for r in ok))


class UsageCaliberTest(unittest.TestCase):
    """P4：用量口径拆分——calls 是"含 usage 的块数"，不是模型请求次数。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / ".usage-caliber-test.jsonl"
        self.patcher = patch.object(agent_trace, "_USAGE_FILE", self.path)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        self._tmp.cleanup()

    @staticmethod
    def _chunk(input_tokens=None, output_tokens=None, cached=None):
        """模拟一个流式消息块；usage_metadata 缺失时是不带计量的普通块。"""
        if input_tokens is None:
            return type("Chunk", (), {"usage_metadata": None})()
        details = {"cached_tokens": cached} if cached is not None else {}
        return type("Chunk", (), {
            "usage_metadata": {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": input_tokens + output_tokens,
                "input_token_details": details,
            },
        })()

    def test_missing_usage_counts_msg_seen_but_neither_calls_nor_zero_tokens(self):
        bucket = agent_trace.new_turn_usage()
        returned = agent_trace.add_turn_usage(bucket, self._chunk())

        self.assertEqual(returned, {})
        self.assertEqual(bucket["calls"], 0)
        self.assertEqual(bucket["msgs_seen"], 1)
        # 缺 usage 不记真实消耗 0：token 字段保持 0 但 calls/缺失语义由 msgs_seen 区分
        self.assertEqual(bucket["total"], 0)

    def test_multi_block_accumulates_usage_and_caliber(self):
        bucket = agent_trace.new_turn_usage()
        agent_trace.add_turn_usage(bucket, self._chunk())                      # 无 usage
        agent_trace.add_turn_usage(bucket, self._chunk(100, 20, cached=30))    # 带计量
        agent_trace.add_turn_usage(bucket, self._chunk())                      # 无 usage

        self.assertEqual(bucket["in_prompt"], 100)
        self.assertEqual(bucket["out"], 20)
        self.assertEqual(bucket["total"], 120)
        self.assertEqual(bucket["in_cached"], 30)
        self.assertEqual(bucket["calls"], 1)
        self.assertEqual(bucket["msgs_seen"], 3)

    def test_usage_on_every_block_is_summed_current_caliber(self):
        """当前实现口径是逐块累加（多数端点 usage 只挂最后一块，但并非全部）。

        该测试固化现状：若将来改为"末块覆盖"口径，必须显式改这里并版本化。
        """
        bucket = agent_trace.new_turn_usage()
        agent_trace.add_turn_usage(bucket, self._chunk(100, 20))
        agent_trace.add_turn_usage(bucket, self._chunk(5, 2))

        self.assertEqual(bucket["in_prompt"], 105)
        self.assertEqual(bucket["out"], 22)
        self.assertEqual(bucket["total"], 127)
        self.assertEqual(bucket["calls"], 2)

    def test_cache_read_is_recorded_separately_not_added_to_total(self):
        bucket = agent_trace.new_turn_usage()
        agent_trace.add_turn_usage(bucket, self._chunk(100, 20, cached=30))

        self.assertEqual(bucket["in_cached"], 30)
        self.assertEqual(bucket["in_prompt"], 100)  # cached 是 input 的子集，不重复相加
        self.assertEqual(bucket["total"], 120)

    def test_record_writes_caliber_fields_and_keeps_calls_meaning(self):
        bucket = agent_trace.new_turn_usage()
        agent_trace.add_turn_usage(bucket, self._chunk(100, 20))
        for _ in range(4):
            agent_trace.add_turn_usage(bucket, self._chunk())
        agent_trace.record_turn_usage(bucket, session_id="s9", node="t", turn_seq=2)

        record = json.loads(self.path.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(record["calls"], 1)          # 历史含义不变
        self.assertEqual(record["usage_blocks"], 1)
        self.assertEqual(record["msgs_seen"], 5)
        self.assertEqual(record["usage_missing"], 4)
        self.assertGreaterEqual(record["v"], 2)
        self.assertEqual(record["total"], 120)

    def test_empty_bucket_still_writes_nothing(self):
        bucket = agent_trace.new_turn_usage()
        agent_trace.record_turn_usage(bucket, session_id="s9")

        self.assertFalse(self.path.exists())

    def test_whole_turn_without_usage_is_recorded_as_unknown(self):
        """整轮一个 usage 都没抓到：也要落一条并标 tokens_unknown。

        反例（旧行为）：calls==0 直接 return，这一轮从统计里彻底消失，
        缺失率只能算"已计量轮次"的下界，看起来反而更健康。
        """
        bucket = agent_trace.new_turn_usage()
        for _ in range(3):
            agent_trace.add_turn_usage(bucket, self._chunk())
        agent_trace.record_turn_usage(bucket, session_id="s9", node="t", turn_seq=5)

        record = json.loads(self.path.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(record["calls"], 0)
        self.assertEqual(record["usage_blocks"], 0)
        self.assertEqual(record["msgs_seen"], 3)
        self.assertEqual(record["usage_missing"], 3)
        self.assertIs(record["tokens_unknown"], True)   # token 字段是占位 0，不是真实消耗
        self.assertEqual(record["turn_seq"], 5)

    def test_partially_measured_turn_is_not_marked_unknown(self):
        bucket = agent_trace.new_turn_usage()
        agent_trace.add_turn_usage(bucket, self._chunk())
        agent_trace.add_turn_usage(bucket, self._chunk(10, 5))
        agent_trace.record_turn_usage(bucket, session_id="s9")

        record = json.loads(self.path.read_text(encoding="utf-8").splitlines()[-1])
        self.assertIs(record["tokens_unknown"], False)
        self.assertEqual(record["usage_missing"], 1)

    def test_report_script_runs_offline_on_fixed_sample(self):
        """离线报告脚本：固定样本可复算，缺失率如实呈现，不联网。"""
        import subprocess
        import sys

        sample = self.path  # setUp 已保证为空文件；先写两条固定记录
        rows = [
            {"ts": "2026-11-03T10:00:00", "session_id": "A", "node": "t",
             "calls": 2, "v": 2, "usage_blocks": 2, "msgs_seen": 6,
             "usage_missing": 4, "in_prompt": 50, "in_cached": 0,
             "in_cache_create": 0, "out": 10, "total": 60},
            {"ts": "2026-11-03T10:01:00", "session_id": "A", "node": "t",
             "calls": 1, "v": 1, "in_prompt": 30, "in_cached": 0,
             "in_cache_create": 0, "out": 5, "total": 35},
        ]
        sample.write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
            encoding="utf-8",
        )

        script = Path(__file__).resolve().parents[2] / "scripts" / "report_runtime_usage.py"
        proc = subprocess.run(
            [sys.executable, str(script), "--file", str(sample)],
            capture_output=True, text=True, timeout=60,
        )

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("记录数: 2", proc.stdout)
        self.assertIn("已知 token 合计", proc.stdout)
        self.assertIn("unknown", proc.stdout)      # v1 缺失率如实标 unknown
        self.assertIn("留空", proc.stdout)          # 金额不编造
        # 2026-11-04 口径措辞更正：把误导性的"缺失率"改成"无 usage 的流式块占比"，
        # 并新增"平均每轮含 usage 块数"。断言随之更新；旧误导说法不得再出现。
        self.assertIn("无 usage 的流式块占比", proc.stdout)
        self.assertIn("平均每轮含 usage 块数", proc.stdout)
        self.assertNotIn("usage 缺失率", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
