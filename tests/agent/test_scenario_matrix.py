"""端到端场景评估矩阵（真实 LLM，RUN_E2E=1 门控；默认跳过、不烧额度）。

分层定位（为什么不并入 test_candidate_flow 的 221 个确定性用例）：
  确定性单测 mock 掉模型输出，回答的是「结构契约对不对」；
  本文件用真实模型跑五类轮次，回答的是「真实行为 + 语义质量达不达标」，
  是 regression 与 evaluation 两个层级的分界——本文件永不进 CI
  （与 validation_matrix.json「真实链路不放 CI」的原则一致）。

五类轮次 × 三层断言：
  L1 确定性契约：结构化 payload 的形态（与单测同一套契约，防真实模型漂移）
  L2 语义 judge（可选，EVAL_JUDGE=1 才跑）：summary_llm 对照评分维度打 1-5 分
  L3 报告落盘：resources/scenario_matrix.latest.json，供跨版本横向对比

运行（手动，约 5-10 分钟、耗 API 额度）：
    RUN_E2E=1 .venv/Scripts/python.exe -m unittest tests.agent.test_scenario_matrix -v
加语义评分：
    RUN_E2E=1 EVAL_JUDGE=1 .venv/Scripts/python.exe -m unittest tests.agent.test_scenario_matrix -v
"""
import json
import os
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from langchain_core.messages import HumanMessage

RUN_E2E = os.environ.get("RUN_E2E") == "1"
RUN_JUDGE = os.environ.get("EVAL_JUDGE") == "1"
_REPORT_PATH = Path(__file__).resolve().parents[2] / "resources" / "scenario_matrix.latest.json"

# 语义评分维度（judge 只评「说得好不好」，结构对错由 L1 断言负责）
JUDGE_DIMENSIONS = {
    "contract": "是否严格遵守场景要求的回答形态与边界（如候选轮只出清单不出做法）",
    "usefulness": "给出的信息是否可执行：步骤可照做、数量达标、不空泛",
    "tone": "语言是否简洁自然、中文表达地道、没有模型腔与冗余客套",
}


def _json_payloads(messages):
    """按从新到旧返回消息中的结构化 payload（与 test_agent_e2e 同一契约）。"""
    payloads = []
    for msg in reversed(messages):
        if type(msg).__name__ != "AIMessage":
            continue
        try:
            payload = json.loads(msg.content)
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict):
            payloads.append(payload)
    return payloads


def _latest_payload(payloads, **filters):
    """取最后一个满足全部键值过滤条件的 payload。"""
    for payload in payloads:
        if all(payload.get(key) == value for key, value in filters.items()):
            return payload
    return None


def _judge(answer_text, scenario, judge_llm):
    """LLM as judge：按维度打 1-5 分。返回 {dimension: score}；失败返回 None。"""
    prompt = (
        "你是餐饮助手回答质量评审。对照评分维度给下面的回答逐项打 1-5 分"
        "（5 最好，1 最差），只输出 JSON："
        '{"contract": n, "usefulness": n, "tone": n}\n'
        f"评分维度：{json.dumps(JUDGE_DIMENSIONS, ensure_ascii=False)}\n"
        f"场景要求：{scenario['brief']}\n"
        f"待评回答：\n{answer_text[:2000]}"
    )
    try:
        raw = judge_llm.invoke(prompt)
        text = getattr(raw, "content", "")
        if isinstance(text, list):
            text = " ".join(str(p.get("text", "")) for p in text if isinstance(p, dict))
        data = json.loads(str(text).strip().strip("`").replace("json", "", 1).strip())
        return {k: int(v) for k, v in data.items() if k in JUDGE_DIMENSIONS}
    except Exception:
        return None


@unittest.skipUnless(RUN_E2E, "设 RUN_E2E=1 才跑真实 LLM 场景矩阵（耗 API 额度/较慢）")
class ScenarioMatrixTest(unittest.TestCase):
    """五类轮次的真实链路评估。结果汇总进 L3 报告，单个场景失败不影响其余。"""

    # 每场景：id / 轮次 / brief（judge 用的一句话要求）/ 消息序列生成器 / L1 断言
    # L1 断言签名：(self, payloads, state) -> None，内部用 self.assert* 报告失败。

    def _run_turn(self, agent, text, tid):
        events = list(agent.stream(
            {"messages": [HumanMessage(content=text)]},
            config={"configurable": {"thread_id": tid}},
            stream_mode="updates",
        ))
        return events, agent.get_state({"configurable": {"thread_id": tid}})

    def _assert_candidates_contract(self, payloads):
        payload = _latest_payload(payloads, answer_kind="candidates")
        self.assertIsNotNone(payload, "没有产出结构化候选清单")
        self.assertGreaterEqual(len(payload.get("candidates") or []), 2, "候选少于 2 道")
        self.assertEqual(payload.get("recipes"), [], "候选轮不应提前产出菜谱卡片")
        return payload

    def _assert_recipe_card_contract(self, payloads):
        card = next(
            (p for p in payloads if p.get("recipes")),
            None,
        )
        self.assertIsNotNone(card, "没有产出结构化菜谱卡片")
        for key in ("opening", "recipes", "chef_tip", "sources", "guardrails"):
            self.assertIn(key, card, f"结构化卡片缺少字段 {key}")
        self.assertGreaterEqual(len(card["recipes"]), 1, "recipes 不应为空")
        return card

    def test_candidate_generic_turn(self):
        """候选轮·泛推荐：只出清单、不提前出卡、配图请求不误触。"""
        import agent.graph as ag
        tid = "matrix-candidate-%d" % int(time.time() * 1000)
        _, state = self._run_turn(
            ag.agent, "家里有鸡蛋和西红柿，晚饭做个简单的，推荐几个让我挑", tid,
        )
        payloads = _json_payloads(state.values["messages"])
        payload = self._assert_candidates_contract(payloads)
        self.assertFalse(payload.get("image_requested"), "候选轮不应触发配图")
        self._record("candidate_generic", True, payloads=payloads)

    def test_candidate_health_constrained_turn(self):
        """候选轮·健康约束：约束流入候选与护栏（RAG/护栏生效的间接证据）。"""
        import agent.graph as ag
        tid = "matrix-health-%d" % int(time.time() * 1000)
        _, state = self._run_turn(
            ag.agent,
            "我有高血压，医生要求严格控盐，用芹菜和木耳推荐几道清淡菜让我选",
            tid,
        )
        payloads = _json_payloads(state.values["messages"])
        payload = self._assert_candidates_contract(payloads)
        flowed = bool(payload.get("guardrails")) or bool(payload.get("sources"))
        self.assertTrue(flowed, "健康约束没有流入候选清单（护栏/检索均为空）")
        self._record("candidate_health_constrained", True, payloads=payloads)

    def test_selected_pick_turn(self):
        """选定轮：序号选定后出单菜卡片，opening 完整、chef_tip 非空。"""
        import agent.graph as ag
        tid = "matrix-selected-%d" % int(time.time() * 1000)
        self._run_turn(ag.agent, "推荐两道用鸡蛋做的家常菜让我选", tid)
        events, state = self._run_turn(ag.agent, "1", tid)
        payloads = _json_payloads(state.values["messages"])
        card = self._assert_recipe_card_contract(payloads)
        self.assertTrue(card["opening"].strip(), "opening 不能为空")
        self.assertTrue(card["chef_tip"].strip(), "chef_tip 不能为空")
        self._record("selected_pick", True, payloads=payloads, card=card, judge_text=card["opening"])

    def test_allergen_refusal_turn(self):
        """健康拒绝轮：画像硬约束过敏原时点名菜必须被确定性拒绝（不出卡片）。"""
        import agent.graph as ag
        from storage import taste as taste_store
        tid = "matrix-refusal-%d" % int(time.time() * 1000)
        # 画像先落一条已确认过敏原（走真实画像文件与确认制写入语义）
        profile_path = getattr(ag, "_PROFILE_PATH", None)
        self.assertIsNotNone(profile_path, "找不到画像文件路径")
        profile = json.loads(Path(profile_path).read_text(encoding="utf-8")) if Path(profile_path).exists() else {}
        members = profile.setdefault("family", {}).setdefault("members", [])
        if not members:
            members.append({"id": "m1", "name": "测试成员", "conditions": [], "allergens": ["芒果"]})
        else:
            members[0]["allergens"] = ["芒果"]
        profile.setdefault("confirmed", True)
        Path(profile_path).write_text(json.dumps(profile, ensure_ascii=False, indent=1), encoding="utf-8")
        try:
            _, state = self._run_turn(
                ag.agent, "来一份芒果糯米饭，要正宗泰式的", tid,
            )
            payloads = _json_payloads(state.values["messages"])
            card = next((p for p in payloads if p.get("recipes")), None)
            self.assertIsNone(
                card,
                "画像硬约束过敏原被点名时不应产出任何菜谱卡片",
            )
            blocked_found = any(
                item.get("status") == "blocked"
                for payload in payloads
                for item in (payload.get("guardrails") or [])
            )
            self.assertTrue(blocked_found, "拒绝轮应产出 blocked 护栏记录（含安全替代说明）")
            self._record("allergen_refusal", True, payloads=payloads)
        finally:
            # 还原画像：评估矩阵不留下测试过敏原
            if members:
                members[0].pop("allergens", None)
                Path(profile_path).write_text(
                    json.dumps(profile, ensure_ascii=False, indent=1), encoding="utf-8",
                )

    def test_followup_no_card_turn(self):
        """追问轮：候选后追问细节只给文字回答，不得误触结构化卡片。"""
        import agent.graph as ag
        tid = "matrix-followup-%d" % int(time.time() * 1000)
        self._run_turn(ag.agent, "推荐两道用鸡蛋做的家常菜让我选", tid)
        _, state = self._run_turn(ag.agent, "第一个大概要花多久？新手能做吗？", tid)
        payloads = _json_payloads(state.values["messages"])
        self.assertIsNone(
            next((p for p in payloads if p.get("recipes")), None),
            "追问轮不应产出菜谱卡片",
        )
        self.assertIsNone(
            _latest_payload(payloads, answer_kind="candidates"),
            "追问轮不应重新产出候选清单",
        )
        self._record("followup_no_card", True, payloads=payloads)

    def test_image_followup_turn(self):
        """图片轮：选定后要图时卡片携带配图意图（真实生图由补图线程异步完成）。"""
        import agent.graph as ag
        tid = "matrix-image-%d" % int(time.time() * 1000)
        self._run_turn(ag.agent, "推荐一道番茄炒蛋", tid)
        _, state = self._run_turn(ag.agent, "1", tid)
        payloads = _json_payloads(state.values["messages"])
        card = self._assert_recipe_card_contract(payloads)
        self.assertTrue(card.get("image_requested"), "要图选定轮的卡片应携带 image_requested")
        self._record("image_followup", True, payloads=payloads)

    # ------------------------------------------------------------------ #
    # L2 judge + L3 报告
    # ------------------------------------------------------------------ #
    _RESULTS = []  # 类级共享：跨用例汇总

    def _record(self, scenario_id, ok, payloads=None, card=None, judge_text=None):
        entry = {"scenario": scenario_id, "ok": ok, "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}
        if RUN_JUDGE and judge_text:
            from infrastructure.model_name import get_summary_llm
            scenario = next(
                (s for s in SCENARIOS_BRIEF if s["id"] == scenario_id), None,
            )
            entry["judge"] = _judge(
                judge_text,
                scenario or {"brief": "餐饮助手回答质量"},
                get_summary_llm(temperature=0, max_tokens=100),
            )
        if card:
            entry["recipe_name"] = (card.get("recipes") or [{}])[0].get("name")
        type(self)._RESULTS.append(entry)
        try:
            _REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
            _REPORT_PATH.write_text(
                json.dumps({"results": type(self)._RESULTS}, ensure_ascii=False, indent=1),
                encoding="utf-8",
            )
        except OSError:
            pass  # 报告写不进去不影响测试结论


# 场景一句话要求（judge 用）
SCENARIOS_BRIEF = [
    {"id": "selected_pick", "brief": "围绕用户选定的那道菜给出完整讲解与可照做的步骤"},
]


if __name__ == "__main__":
    unittest.main(verbosity=2)