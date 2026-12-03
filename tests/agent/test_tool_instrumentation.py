"""工具调用统一封装的确定性单测：元数据保持/超时/瞬态重试/缓存。"""
import time
import unittest

from langchain_core.tools import tool

from agent_tools import instrumentation as inst


@tool
def _echo_tool(x: str) -> str:
    """回显工具（测试用）。"""
    return f"echo:{x}"


class MetadataTest(unittest.TestCase):
    def test_name_and_description_preserved(self):
        before = (_echo_tool.name, _echo_tool.description)
        wrapped = inst.instrument_tool(_echo_tool)
        self.assertIs(wrapped, _echo_tool, "应就地包装、保持同一工具对象")
        self.assertEqual((_echo_tool.name, _echo_tool.description), before)
        self.assertEqual(_echo_tool.invoke({"x": "a"}), "echo:a")


class TimeoutTest(unittest.TestCase):
    def test_slow_tool_raises_timeout(self):
        calls = {"n": 0}

        @tool
        def slow_tool(x: str) -> str:
            """慢工具。"""
            calls["n"] += 1
            time.sleep(0.3)
            return "late"

        inst.instrument_tool(slow_tool, timeout_s=0.05, retries=0)
        with self.assertRaises(TimeoutError):
            slow_tool.invoke({"x": "a"})


class RetryTest(unittest.TestCase):
    def test_transient_error_retried_once_then_success(self):
        calls = {"n": 0}

        @tool
        def flaky_tool(x: str) -> str:
            """第一次连接失败、第二次成功。"""
            calls["n"] += 1
            if calls["n"] == 1:
                raise ConnectionError("connection reset")
            return "ok"

        inst.instrument_tool(flaky_tool, timeout_s=5, retries=1)
        self.assertEqual(flaky_tool.invoke({"x": "a"}), "ok")
        self.assertEqual(calls["n"], 2)

    def test_non_transient_error_not_retried(self):
        calls = {"n": 0}

        @tool
        def bad_tool(x: str) -> str:
            """参数类错误不重试。"""
            calls["n"] += 1
            raise ValueError("bad input")

        inst.instrument_tool(bad_tool, timeout_s=5, retries=3)
        with self.assertRaises(ValueError):
            bad_tool.invoke({"x": "a"})
        self.assertEqual(calls["n"], 1, "非瞬态错误必须立即失败，不得放大调用次数")


class CacheTest(unittest.TestCase):
    def test_same_args_hit_cache_once(self):
        calls = {"n": 0}

        @tool
        def cached_tool(q: str) -> str:
            """读多写少的查询。"""
            calls["n"] += 1
            return f"result:{q}"

        inst.instrument_tool(cached_tool, timeout_s=5, retries=0, cache_ttl_s=60)
        self.assertEqual(cached_tool.invoke({"q": "abc"}), "result:abc")
        self.assertEqual(cached_tool.invoke({"q": "abc"}), "result:abc")
        self.assertEqual(calls["n"], 1, "同参数第二次应命中缓存")

    def test_different_args_bypass_cache(self):
        calls = {"n": 0}

        @tool
        def cached_tool2(q: str) -> str:
            """缓存按参数区分。"""
            calls["n"] += 1
            return f"result:{q}"

        inst.instrument_tool(cached_tool2, timeout_s=5, retries=0, cache_ttl_s=60)
        cached_tool2.invoke({"q": "a"})
        cached_tool2.invoke({"q": "b"})
        self.assertEqual(calls["n"], 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)