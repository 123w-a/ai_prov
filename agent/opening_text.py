"""opening 文本清洗叶子群（P6b 第一批从 agent/graph.py 机械搬移）。

只做纯文本处理：无模型调用、无文件读写、无会话状态依赖，仅用标准库。
公开兼容面：agent/graph.py 保留同名符号的兼容导入，旧引用
（``import agent.graph as g; g._clean_opening_text(...)``）不受影响。
搬移时函数体逐字保留；改动任何逻辑都必须先过
tests/agent/test_candidate_flow.py 的 opening 清洗用例。
"""

from __future__ import annotations

import json
import re

# 模型偶尔不走「先说人话」的路子，直接把结构化 JSON 当成正文吐出来
# （可能带 ```json 围栏、也可能裸 JSON）。这段文本会被当作 opening 显示在对话框和卡片里。
# 这里不猜、不截断，只做一件事：如果拿到的确实是控制 JSON，就抽它自己的 opening 字段。
_CONTROL_JSON_KEYS = (
    "opening", "recipes", "answer_kind", "candidates",
    "guardrails", "health_lights", "primary_member",
)


def _strip_code_fence(text: str) -> str:
    """去掉最外层 ```json / ``` 围栏，只留里面的内容。"""
    body = text.strip()
    if not body.startswith("```"):
        return body
    body = body[3:]
    if body[:4].lower() == "json":
        body = body[4:]
    if body.rstrip().endswith("```"):
        body = body.rstrip()[:-3]
    return body.strip()


_MAX_OPENING_UNWRAP = 3  # opening 逐层剥壳的上限，防畸形输入把递归拖爆
# 正文确实洗不出人话时的确定性兜底：宁可少一句开场白，也绝不把 JSON 露给用户。
_FINAL_OPENING_FALLBACK = "已按你的要求整理好这一道，完整做法见图卡。"

# 模型偶尔在 JSON 字符串**内部**写未转义的 `"`（实测：「风险点在成品"炸粉、脆皮粉、裹粉"
# ——这类…标注"可能含芝麻"。」），整段 payload 因此 json.loads 失败。旧实现的做法是
# 「解析失败 + 带控制键指纹 → 返回空串」，结果模型写好的整篇过敏原审计（3895 字）
# 被静默丢掉，用户只看到一张 opening 为空的卡片。
# 这里补一条**只取 opening 字段**的正则救援路径：虽然整包解析不了，但 opening 通常
# 是第一个字段且自身不带未转义引号，仍能安全取出人话正文。取不到才回落空串。
_OPENING_FIELD_PATTERN = re.compile(
    r'["\']?opening["\']?\s*:\s*"(?P<body>(?:[^"\\]|\\.)*)"',
    re.DOTALL,
)


def _rescue_opening_field(text: str) -> str:
    """JSON 解析失败时，用正则从控制 payload 里捞回 opening 正文。

    只在「整包解析失败」时作为补救使用，且返回值必须是像人话的文本
    （不含控制键指纹、长度合理），否则一律回落空串，绝不放行半坨 JSON。
    """
    match = _OPENING_FIELD_PATTERN.search(str(text or ""))
    if not match:
        return ""
    body = match.group("body")
    try:
        body = json.loads(f'"{body}"')  # 反转义 \n \" 等
    except Exception:
        body = body.replace("\\n", "\n").replace('\\"', '"').replace("\\\\", "\\")
    body = str(body or "").strip()
    if not body or len(body) < 4:
        return ""
    # 捞回来的正文自己又带控制键指纹 → 说明取错了，丢弃。
    if any(key in body for key in _CONTROL_JSON_KEYS):
        return ""
    if body.lstrip().startswith(("{", "[", "```")):
        return ""
    return body


def _clean_opening_text(raw, _depth: int = 0) -> str:
    """把 chef_think 最后一轮的内容清洗成可展示的纯文本。

    正常情况模型给人话，原样返回。异常情况模型整段吐控制 JSON —— 那种文本
    **不能**原样当正文（用户会在气泡里看到一坨 JSON）。

    实测过的两种畸形（都会让正文变成一坨 JSON）：
      1) 单层包裹：正文就是 ```json{...}``` 或裸 JSON；
      2) **双层包裹**：外层 `{"opening": "```json{...}```"}` —— 模型把整包 payload
         又塞回了 opening 字段里。只剥一层壳的实现会被这种输入直接穿透。
    所以这里**逐层剥**（上限 _MAX_OPENING_UNWRAP 层），并且只要文本带控制键指纹
    就不可能是一段给人看的正文 —— 解析不出来也宁可**返回空串**，绝不外露原文。
    """
    text = str(raw or "").strip()
    if not text:
        return ""
    # 注意 `[` 也要算：控制 JSON 可能是顶层数组（实测 `[{"recipes": 1}]` 会绕过只判 `{` 的实现）
    looks_json = text.startswith(("{", "[", "```"))
    if not looks_json:
        return text
    # 带引号的对象键指纹：正常中文正文里几乎不会出现 `"recipes":` 这种形态
    has_fingerprint = any(key in text for key in _CONTROL_JSON_KEYS)
    body = _strip_code_fence(text)
    data = None
    if body.startswith(("{", "[")):
        try:
            data = json.loads(body)
        except Exception:
            data = None
    if isinstance(data, dict):
        inner = data.get("opening")
        if isinstance(inner, str) and inner.strip():
            if _depth >= _MAX_OPENING_UNWRAP:
                return ""  # 套得太深，判定为控制 JSON，不外露
            # 递归：内层可能又是一段 fence/JSON（双层包裹）
            return _clean_opening_text(inner, _depth + 1)
        # 是控制 JSON 但里面没有可用的 opening：不要退化成把整坨 JSON 当正文。
        if has_fingerprint:
            return ""
        return text
    if isinstance(data, list):
        # 顶层是数组形态的控制 payload
        return "" if has_fingerprint else text
    # 解析失败 / 不是 JSON。
    # 带指纹说明这确实是控制 payload，只是 JSON 被模型写坏了（典型：字符串内未转义引号）。
    # 先尝试只捞 opening 字段 —— 捞得到就保住正文，捞不到才丢弃，绝不外露半坨 JSON。
    if has_fingerprint:
        return _rescue_opening_field(body)
    # 不带指纹：认为正文里贴了段代码，原样放行（不吞正文）。
    return text


def _final_opening_guard(text) -> str:
    """出卡前最后一道护栏：正文若仍是 JSON/围栏形态，换成确定性兜底句。

    只对"看起来像 JSON"的正文生效，正常人话一字不改（避免误伤）。
    """
    raw = str(text or "").strip()
    if not raw:
        return ""
    if not raw.lstrip().startswith(("{", "[", "```")):
        return raw
    cleaned = _clean_opening_text(raw)
    return cleaned or _FINAL_OPENING_FALLBACK
