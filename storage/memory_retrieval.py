"""画像记忆检索（2026-12-02，MEM_RETRIEVAL_ENABLED=1 才接入主链路，默认关）。

设计取舍：
  · 画像条目通常几十条、查询是一句话，词面重叠召回已够用——不引入 embedding
    模型（bge 冷启动与索引维护成本在此场景不划算；且 retriever 的 KB_ENABLE_RERANK
    教训说明：开关必须真的被读、成本必须真的可控）。
  · 纯函数：profile dict 由调用方读好传入，本模块不做 IO，单测完全确定。
  · 召回只影响「提示层注入」，过敏原/健康条件的硬护栏在 agent.graph 层全量审计，
    与本模块的 top_k 截断互不影响。
"""
from __future__ import annotations

import os

# 类型权重：过敏原/健康条件是硬约束，比口味偏好更值得进入召回窗口
_KIND_WEIGHT = {"过敏原": 0.2, "健康条件": 0.2, "口味偏好": 0.0}


def enabled() -> bool:
    """开关：只有显式设 MEM_RETRIEVAL_ENABLED=1 才接入主链路（默认关，零默认风险）。"""
    return os.getenv("MEM_RETRIEVAL_ENABLED") == "1"


def _profile_snippets(profile: dict) -> list[tuple[str, str]]:
    """把画像压平成 (类型, 文本) 片段清单；结构缺失时安全返回空。"""
    snippets: list[tuple[str, str]] = []
    if not isinstance(profile, dict):
        return snippets
    family = profile.get("family") or {}
    for member in (family.get("members") or []):
        if not isinstance(member, dict):
            continue
        name = str(member.get("name") or "").strip()
        for cond in (member.get("conditions") or []):
            snippets.append(("健康条件", f"{name}: {cond}"))
        for allergen in (member.get("allergens") or []):
            snippets.append(("过敏原", f"{name}: 过敏原 {allergen}"))
        for pref in (member.get("preferences") or []):
            snippets.append(("口味偏好", f"{name}: {pref}"))
    return snippets


def _overlap(query: str, text: str) -> float:
    """字符 bigram Jaccard——中文无分词器时的轻量相似度（0~1）。"""
    if not query or not text or len(query) < 2 or len(text) < 2:
        return 0.0
    q = {query[i:i + 2] for i in range(len(query) - 1)}
    t = {text[i:i + 2] for i in range(len(text) - 1)}
    union = len(q | t)
    return len(q & t) / union if union else 0.0


def relevant_profile_snippets(profile: dict, query: str, top_k: int = 3) -> list[str]:
    """按当前请求召回画像片段，返回格式化文本（最多 top_k 条，无相关返回空）。"""
    if not profile or not query:
        return []
    scored = []
    for kind, text in _profile_snippets(profile):
        score = _overlap(query, text) + _KIND_WEIGHT.get(kind, 0.0)
        if score > 0:
            scored.append((score, kind, text))
    scored.sort(reverse=True)
    return [f"[{kind}] {text}" for _, kind, text in scored[:top_k]]