"""memory_retrieval 的确定性单测：抽取/召回/开关三块，全部不依赖 IO。"""
import os
import unittest
from unittest.mock import patch

from storage import memory_retrieval as mr


def _profile():
    return {
        "family": {
            "members": [
                {"id": "m1", "name": "父亲", "conditions": ["高血压"], "allergens": ["芒果"], "preferences": ["口味清淡"]},
                {"id": "m2", "name": "母亲", "conditions": [], "allergens": [], "preferences": ["爱喝汤"]},
            ],
        },
    }


class EnabledTest(unittest.TestCase):
    def test_default_off(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(mr.enabled())

    def test_explicit_on(self):
        with patch.dict(os.environ, {"MEM_RETRIEVAL_ENABLED": "1"}):
            self.assertTrue(mr.enabled())

    def test_other_value_still_off(self):
        with patch.dict(os.environ, {"MEM_RETRIEVAL_ENABLED": "true"}):
            self.assertFalse(mr.enabled(), "只认字面量 1，避免多义真值导致意外开启")


class SnippetsExtractionTest(unittest.TestCase):
    def test_members_are_flattened_with_kind(self):
        snippets = mr._profile_snippets(_profile())
        self.assertIn(("过敏原", "父亲: 过敏原 芒果"), snippets)
        self.assertIn(("健康条件", "父亲: 高血压"), snippets)
        self.assertIn(("口味偏好", "母亲: 爱喝汤"), snippets)

    def test_malformed_profile_is_safe(self):
        self.assertEqual(mr._profile_snippets({}), [])
        self.assertEqual(mr._profile_snippets({"family": {"members": [None, "bad"]}}), [])
        self.assertEqual(mr._profile_snippets(None), [])


class RelevanceRankingTest(unittest.TestCase):
    def test_query_about_mango_ranks_allergen_first(self):
        out = mr.relevant_profile_snippets(_profile(), "芒果能做糯米饭吗")
        self.assertTrue(out)
        self.assertIn("芒果", out[0], "最相关的过敏原应排第一")
        # 硬约束（过敏原/健康条件）带无条件权重，零重叠也会进召回窗口——
        # 产品语义：做菜永远要顺带避开过敏原/疾病禁忌；口味偏好则必须有重叠才召回。
        self.assertEqual(len(out), 2, "过敏原+健康条件应召回，无重叠的口味偏好不应混入")

    def test_hard_constraint_gets_weight_boost(self):
        # 「清淡」同时命中口味偏好与高血压语境（hard weight +0.2 应把健康条件顶上来）
        out = mr.relevant_profile_snippets(_profile(), "做点清淡的菜")
        self.assertIn("[健康条件]", out[0], "硬约束权重应高于口味偏好")

    def test_top_k_limits_output(self):
        out = mr.relevant_profile_snippets(_profile(), "清淡芒果汤", top_k=1)
        self.assertEqual(len(out), 1)

    def test_empty_profile_returns_empty(self):
        self.assertEqual(mr.relevant_profile_snippets({}, "芒果"), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)