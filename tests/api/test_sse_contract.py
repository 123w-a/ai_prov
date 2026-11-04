"""HTTP/SSE 契约测试：真实 StreamingResponse 序列化边界（P5）。

测的是「后端发出来的线格式」，不是 stream_agent 内部逻辑（那在
tests/agent/test_stream_agent.py）。模型一律用固定替身（patch
chat_route.stream_agent），不联网、不调用真实 LLM。

契约要点（与 D:/AI_Output/底座升级证据/P5/sse-contract-inventory.md 对应）：
- 每个事件一行 ``data: {json}`` + 空行，UTF-8；
- ``token`` 载荷是字符串；``finish`` 是终态且必带 session_id/record_id；
- 普通追问轮不出现 answer/image/image_failed；
- 非 provider 异常 -> error 事件 -> **不发 finish，流就此结束**（见 chat_route.py
  两处 error 分支：``yield error`` 后立即 ``return``）。消费端不得把"没收到 finish"
  当成功；这是现状契约，不是遗漏的 finish。
"""

import json
import unittest
import uuid

from unittest.mock import patch

from fastapi.testclient import TestClient

from api.main_app import app
from api.routes import chat_route

client = TestClient(app)

KNOWN_EVENT_KEYS = {
    "token", "finish", "status", "stage", "heartbeat", "error",
    "reset", "structuring", "answer", "image", "image_failed",
}

# 事件载荷里的伴生字段（finish 的 session_id/record_id、image 的载荷等）
KNOWN_EXTRA_FIELDS = {
    "session_id", "record_id", "turn_id", "indexes",
    "index", "url", "ai_generated", "note", "elapsed",
}
KNOWN_FIELDS = KNOWN_EVENT_KEYS | KNOWN_EXTRA_FIELDS


def _parse_sse(text: str) -> list[dict]:
    """把 SSE 文本解析成事件 dict 列表；空行与非 data 行跳过。"""
    events = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[len("data:"):].strip()
        events.append(json.loads(payload))
    return events


def _unique_sid() -> str:
    return f"sse-contract-{uuid.uuid4().hex[:10]}"


class SseLineFormatTest(unittest.TestCase):
    def test_notice_stream_busy_branch_line_format_and_terminal(self):
        """背压/忙分支：token(占位文案) -> finish，无 answer/image。"""
        sid = _unique_sid()
        # _try_begin_turn 成功占用返回 ""（空串 = 不忙）；忙时返回原因文本。
        self.assertEqual(chat_route._try_begin_turn(sid), "")
        try:
            resp = client.post("/api/chat", data={"session_id": sid, "message": "推荐个菜"})
            self.assertEqual(resp.status_code, 200)
            self.assertIn("text/event-stream", resp.headers["content-type"])

            events = _parse_sse(resp.text)
            self.assertEqual(len(events), 2)
            self.assertIn("token", events[0])
            self.assertIsInstance(events[0]["token"], str)
            finish = events[1]
            self.assertTrue(finish.get("finish") is True)
            self.assertEqual(finish.get("session_id"), sid)
            self.assertIn("record_id", finish)
            for ev in events:
                self.assertTrue(set(ev) <= KNOWN_FIELDS, ev)
        finally:
            chat_route._end_turn(sid)


class StreamedTurnContractTest(unittest.TestCase):
    def _post_stream(self, sid: str, message: str) -> str:
        with client.stream(
            "POST", "/api/chat", data={"session_id": sid, "message": message}
        ) as resp:
            self.assertEqual(resp.status_code, 200)
            self.assertIn("text/event-stream", resp.headers["content-type"])
            return "".join(chunk for chunk in resp.iter_text())

    def test_plain_turn_tokens_then_single_terminal_finish(self):
        """普通追问轮：token* -> finish；不误触 answer/image；终态唯一且最后。"""
        sid = _unique_sid()
        tokens = ["今天", "想吃点", "清淡的。"]

        def fake_stream_agent(human_message, session_id, *args, **kwargs):
            for t in tokens:
                yield ("token", t)

        with patch.object(chat_route, "stream_agent", fake_stream_agent):
            events = _parse_sse(self._post_stream(sid, "随便聊聊晚餐"))

        kinds = [k for ev in events for k in ev]
        self.assertIn("token", kinds)
        self.assertNotIn("answer", kinds)
        self.assertNotIn("image", kinds)
        self.assertNotIn("image_failed", kinds)
        self.assertNotIn("reset", kinds)

        finishes = [ev for ev in events if "finish" in ev]
        self.assertEqual(len(finishes), 1)
        self.assertEqual(events[-1], finishes[0])          # 终态在最后
        self.assertTrue(finishes[0]["finish"] is True)
        self.assertEqual(finishes[0]["session_id"], sid)
        self.assertIn("record_id", finishes[0])            # 字段必须存在

        streamed = "".join(ev["token"] for ev in events if "token" in ev)
        self.assertEqual(streamed, "".join(tokens))        # 分片不丢字
        for ev in events:
            self.assertTrue(set(ev) <= KNOWN_FIELDS, ev)

    def test_non_provider_error_emits_error_then_stream_ends_without_finish(self):
        """异常分支（现状契约）：error 事件是最后一个事件，流**不发 finish**。

        这正是「不把未收到 finish 等价为成功完成」的实现：消费端在异常分支
        yield error 后直接 return（chat_route.py 2139-2140）。前端据此显示
        失败说明；把 finish 缺席当成成功是契约违规。
        """
        sid = _unique_sid()

        def broken_stream_agent(human_message, session_id, *args, **kwargs):
            yield ("token", "先说了半句")
            raise RuntimeError("boom-sse-contract")

        with patch.object(chat_route, "stream_agent", broken_stream_agent):
            events = _parse_sse(self._post_stream(sid, "再来一个"))

        errors = [i for i, ev in enumerate(events) if "error" in ev]
        self.assertEqual(len(errors), 1)
        self.assertIn("boom-sse-contract", events[errors[0]]["error"])
        self.assertEqual(errors[0], len(events) - 1)       # error 是最后一个事件
        self.assertNotIn("finish", events[-1])             # 无 finish，不得当成功
        for ev in events:
            self.assertTrue(set(ev) <= KNOWN_FIELDS, ev)


if __name__ == "__main__":
    unittest.main(verbosity=2)
