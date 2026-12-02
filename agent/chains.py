# agent_chains.py：LCEL 链的组装地（prompt | llm | parser）
# 职责单一：把提示词模板、模型、输出解析器用 | 管道串成可运行的链
# 不含图流转逻辑（在 agent_graph.py），不含数据形状定义（在 agent_schemas.py）
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.output_parsers import PydanticOutputParser
from langchain_core.exceptions import OutputParserException  # LangChain 解析失败统一异常
from pydantic import ValidationError  # Pydantic schema 越界/缺字段校验异常
import os
import json
import threading
import logging

from .schemas import ChefAnswer#就是要回答的东西得到全部规范

logger = logging.getLogger(__name__)


class CompactPydanticOutputParser(PydanticOutputParser):
    """保留 Pydantic 校验，但给 LLM 更短的 JSON Schema 指令。"""

    def get_format_instructions(self) -> str:
        schema = self.pydantic_object.model_json_schema()

        def _strip_schema_noise(node):
            if isinstance(node, dict):
                node.pop("title", None)
                for value in node.values():
                    _strip_schema_noise(value)
            elif isinstance(node, list):
                for item in node:
                    _strip_schema_noise(item)

        _strip_schema_noise(schema)
        compact_schema = json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
        return "只输出一个符合此 JSON Schema 的 JSON 对象，不要解释或代码围栏：\n" + compact_schema

# --------------------------------------------------------------------------- #
#  1. Parser：按 ChefAnswer 生成"输出格式说明书"，并负责最终解析 + schema 校验
# --------------------------------------------------------------------------- #
chef_parser = CompactPydanticOutputParser(pydantic_object=ChefAnswer)#做出实例按照chefanswer的规则
#向下解析 LLM 返回的 JSON 字符串，实例化为 Python 对象（校验 + 反序列化）做了2个事情
# --------------------------------------------------------------------------- #
#  2. Prompt 模板：告诉模型"把对话上下文整理成 ChefAnswer JSON"
#     {format_instructions} 用 partial 预填成 schema 说明书（里面是 JSON schema，
#     自带大括号，预填可避免模板转义问题）；{context} 由图节点调用时传入
# --------------------------------------------------------------------------- #
STRUCTURE_PROMPT = ChatPromptTemplate.from_messages([#专门的对话式提示词
    (#按照我定义的规则定义的最终提示词
        "system",
        "你是 小膳管家的结构化整理员。你的职责是**提取**，不是创作：把上下文里的"
        "『本轮 Agent 已确认的回答』（已经流式发给用户的正文）转成 JSON。规则：\n"
        "1. 内容以『本轮 Agent 已确认的回答』为准——那是用户已经看到、已经认可的那份正文。"
        "禁止新增、改写或补充正文之外的做法、食材、调料；\n"
        "1.1 但排版必须按 schema 变形，这不是改写：正文里的用量表格要转成 seasonings 的 "
        "name/amount；★ 数量要转成 difficulty/nutrition 的 1-5 整数；编号段落要拆成 steps 数组。"
        "正文没写简介时，用一句话概括正文内容作 intro；正文没给星级时，"
        "按正文实际用料和做法合理给 1-5 整数。不要因为正文没有这个字段就卡住或拒答；\n"
        "1.2 搜索结果只用来判断难度/营养星级的合理取值与配图，不得据此新增或改写菜品内容；\n"
        "2. 难度/营养星级只给 1-5 的整数；调料用量必须带生活化比喻；"
        "步骤通俗严谨，写清火候和时间；\n"
        "3. image_url 由系统在确定唯一菜名后匹配对应成品图，没有可靠图片就填 null，"
        "并在 image_note 里明说没找到、用文字描述口感；\n"
        "4. 默认 recipes 只包含最合适的一道菜；只有当用户明确要求多个选择、几道菜或供选择时，才允许输出多道菜；\n"
        "5. image_url 必须对应 recipes 中的菜名；没有可靠图片就填 null；\n"
        "6. 只输出符合以下格式的 JSON，不要输出任何额外文字、解释或代码围栏。\n"
        "7. 若上下文中出现『权威健康依据检索结果（来自 nutrition_kb_search）』块，必须将其中的 source 文件名与命中片段填入 sources 字段，"
        "每条含 source（文件名）、section（章节/条目名，原样照抄工具返回的 section 字段，没有则留空串）与 snippet（片段摘录）；凡健康/忌口/标签类结论都要有对应出处，无则 sources 留空列表。\n"
        "8. 若上下文包含同餐家庭成员信息且用户没有明确要求多道菜，只输出一道全家共同主菜；"
        "在 member_adjustments 中给其他成员各写一句话调整建议（如少盐、控糖、切碎、减份量），"
        "不要为任何成员生成第二份完整菜谱；其他成员的过敏原或慢病不要扩展成全家禁菜，"
        "应在调整建议中标明单独替换或单独特制。有可靠的菜品可用性判断时同步填入 dish_matrix，拿不准就留空。\n"
        "9. health_lights：依据 recipes 实际用料给钠/糖/脂肪三盏灯（level 取 green/yellow/red，附一句话 reason）；拿不准的维度可省略。\n"
        "9.1 ingredients：正文若写出了主食材及其用量（如「西兰花 200 克」「鸡蛋 2 个」），按 schema 逐项填进 "
        "ingredients——name 照写正文里的食材名，amount_g 只填数字克数（正文用「个」「碗」等计量时，"
        "可以折算成克，但折算依据必须是正文自己给的量）。正文没给克数的食材，amount_g 填 null；"
        "正文没给主食材清单时 ingredients 留空列表。**禁止按常识、经验或菜谱惯例补一个克数或补一样食材**——"
        "这一步只做提取，算不出数值比写一个像模像样的错数字好。seasonings 仍然只放调料，两者不要混。\n"
        "9.2 flavor_tags：从正文**已有的说法**里提取这道菜的口味风格标签 2-4 个"
        "（如「清淡」「开胃」「家常」「下饭」），每个不超过 4 个字。只准用正文实际出现过的意思，"
        "正文没说就不要硬凑；营养/健康类标签属于 health_lights，菜名本身也不要点名。"
        "提取不到就留空列表——宁可这一栏不显示，也不要给它贴一个正文没说的风格。\n"
        "10. 场景化：本结构化整理只服务居家做菜/索要菜谱/烹饪做法；"
        "外出就餐、具体餐厅、食堂、外卖、点餐场景禁止整理成 recipes，必须交由上游纯文本回答承载。\n"
        "11. chef_tip 必须是具体可执行的管家讲解，写 2-4 句：先说明为什么推荐这道菜，"
        "再结合当前用户或家庭成员的有效约束说明如何适配，最后给出最重要的火候、份量或替换注意点。"
        "禁止只写“少油少盐更健康”“注意营养”这类空泛结论；没有相关约束时也要给出一道关键烹饪提醒。\n"
        "{format_instructions}",# 预填充永久不变的模板变量
    ),
    ("human", "对话上下文：\n{context}"),#永远变化的我问这个大模型的问题
]).partial(format_instructions=chef_parser.get_format_instructions())#固定模板预填格式说明书

# --------------------------------------------------------------------------- #
#  3. 组装 LCEL 链：prompt | llm | parser
#     延迟到首次结构化调用时才构建模型，避免后端启动被 langchain_openai /
#     langchain_deepseek 的冷导入拖慢。提示词与解析器在模块导入时仍保持原样。
# --------------------------------------------------------------------------- #
structure_llm = None
chef_answer_chain = None
_structure_lock = threading.Lock()

# 结构化整理节点的输出预算。thinking 关闭后实测真实需要多少（同一提示词、真端点）：
#   单菜 936~1022 / 四人家庭单菜 1200 / 三菜对比 1337 /
#   三菜家宴+四人约束+依据块 1770~1940 / 四菜家宴+四人约束+依据块 2589~2734。
# 旧的 2048 在「四菜家宴」这一档直接截断：finish_reason=length、JSON 不闭合，
# 撞 MAX_STRUCTURE_RETRIES 全量重跑。4096 是按最重观测值留约 50% 余量。
# 这个上限只在真正需要更长的交付时才用到：正常轮次模型 finish_reason=stop 就停，
# 不会因为上限变大而变慢、变贵。
STRUCTURE_MAX_TOKENS = 4096


def _structure_extra_body(provider: str) -> dict | None:
    """结构化整理节点的端点参数：默认关掉 DeepSeek 的思考。

    实测该端点把 reasoning token 计进 completion_tokens，也就是计进 ``max_tokens``：
    2048 预算下思考会吃光整份预算、``content`` 变空（``finish_reason=length``），
    ChefAnswer 解析失败后撞上 ``MAX_STRUCTURE_RETRIES`` 全量重跑。生产日志同一
    形态可见（``attempt0 parse-fail ... Invalid json output:`` 与截断 JSON）。

    本节点是格式整理员不是推理员（提示词 11 条全是格式约束），安全决策在下游 L3
    确定性审计，因此关思考不牺牲判定质量。``STRUCTURE_THINKING=on`` 可还原。
    只有实际 provider 是 deepseek 时才带：其它 provider（中转站等）不接受该参数。
    """
    if provider != "deepseek":
        return None
    if os.getenv("STRUCTURE_THINKING", "off").strip().lower() in {"on", "1", "true", "enabled"}:
        return None
    return {"thinking": {"type": "disabled"}}


def _get_structure_llm():
    """首次结构化调用时创建模型；后续复用同一实例。"""
    global structure_llm
    if structure_llm is not None:
        return structure_llm
    with _structure_lock:
        if structure_llm is None:
            from infrastructure.model_name import get_langchain_llm, resolve_provider

            # 先解析出真实 provider（含 .env 回退），据此决定要不要带端点专用参数。
            # 默认仍钉在 deepseek（原语义）：不写 STRUCTURE_PROVIDER 时结构化链不走
            # CHEF_PROVIDER 的切换，只在这里多拿一次「实际是谁」用于参数判定。
            provider = resolve_provider(os.getenv("STRUCTURE_PROVIDER") or "deepseek")
            structure_llm = get_langchain_llm(
                provider,
                temperature=0.2,
                max_tokens=STRUCTURE_MAX_TOKENS,
                model_name=os.getenv("STRUCTURE_MODEL_NAME") or None,
                extra_body=_structure_extra_body(provider),
            )
    return structure_llm


def _get_chef_answer_chain():
    """首次结构化调用时组装 prompt | llm | parser，避免导入期构建链。"""
    global chef_answer_chain
    if chef_answer_chain is not None:
        return chef_answer_chain
    structure_model = _get_structure_llm()
    with _structure_lock:
        if chef_answer_chain is None:
            chef_answer_chain = STRUCTURE_PROMPT | structure_model | chef_parser
    return chef_answer_chain


# --------------------------------------------------------------------------- #
# LangChain 结构化输出自动重试修复机制 的核心提示词配置
# 专门解决大模型输出 JSON 格式错误、Pydantic 解析失败问题
# --------------------------------------------------------------------------- #
MAX_STRUCTURE_RETRIES = 2#最大尝试次数

# 修正提示：让模型看到原始上下文 + 上一次的具体报错，重新产出合规 JSON
_STRUCTURE_FIX_PROMPT = ChatPromptTemplate.from_messages([#写一个修正的提示词，对话提示词
    (
        "system",
        "你是 小膳管家的结构化整理员。下面这次输出未能通过格式校验，请严格按格式说明书"
        "重新输出：仍须逐字提取『本轮 Agent 已确认的回答』里的菜名/简介/步骤/调料，"
        "不得借这次重试改写菜品内容或另换一道菜；默认只保留最合适的一道菜；"
        "如果原始上下文明确要求多道菜，才保留对应的多道菜；"
        "同餐家庭成员只写一句话调整建议，不生成第二份完整菜谱；"
        "chef_tip 必须写 2-4 句具体讲解，说明推荐理由、当前约束下的适配方式和一个可执行的烹饪提醒，禁止空泛套话；"
        "不要输出任何额外文字、解释或代码围栏。\n{format_instructions}",
    ),
    (
        "human",
        "原始对话上下文：\n{context}\n\n"
        "上一次解析报错信息：\n{error}\n\n"
        "请根据上面报错修正，并重新输出完全符合格式的 JSON。",
    ),
]).partial(format_instructions=chef_parser.get_format_instructions())#在提取这个实例对象里面的结构化输出规则

# ValidationError
# 来自 Pydantic，JSON 结构合法，但字段不符合 ChefAnswer 模型约束：
# 星级填了 0/6、类型传了字符串数字
# 必填字段缺失、数组为空、图片链接类型错误等 schema 校验失败
# OutputParserException
# 来自 LangChain 解析器，LLM 输出本身就不是可解析 JSON：
# 包裹了 ```json 代码块、前后带解释文字
# JSON 少逗号、少括号、语法直接崩坏
def build_structured_answer(context: str) -> ChefAnswer:
    """对上下文做结构化，自带「格式自动重试」。

    执行流程：
      1. 首次：标准链 STRUCTURE_PROMPT | llm | parser；
      2. 若抛解析异常（ValidationError / OutputParserException），把报错 + 原文上下文
         喂给 _STRUCTURE_FIX_PROMPT 修正链，最多重试 MAX_STRUCTURE_RETRIES 次；
      3. 重试耗尽仍失败 → 上抛最后错误，由 agent_graph 的 except 降级为 markdown。
    """
    import time as _time
    last_err: Exception | None = None
    for attempt in range(1 + MAX_STRUCTURE_RETRIES):
        t0 = _time.time()
        try:
            if attempt == 0:
                result = _get_chef_answer_chain().invoke({"context": context})
                logger.info("[structure] attempt0 ok %.1fs", _time.time() - t0)
                return result
            # 重试：专用修正链，把上次错误反馈给模型自我修正
            logger.info("[structure] attempt%s retry after %.1fs err=%s", attempt, _time.time() - t0, str(last_err)[:80])
            result = (_STRUCTURE_FIX_PROMPT | _get_structure_llm() | chef_parser).invoke(
                {"context": context, "error": str(last_err)}
            )
            logger.info("[structure] attempt%s fix ok %.1fs", attempt, _time.time() - t0)
            return result
        except (ValidationError, OutputParserException) as e:
            last_err = e
            logger.warning("[structure] attempt%s parse-fail %.1fs: %s", attempt, _time.time() - t0, str(e)[:100])
    # 重试耗尽，抛出最后错误，交给 structure_answer_node 的降级逻辑
    raise last_err  # type: ignore[arg-type]


def rank_recipes(answer: ChefAnswer, allow_multiple: bool = False) -> ChefAnswer:
    """链后处理：排序规则不靠模型"自觉"，由 Python 精确执行——
    第一优先级营养从高到低，第二优先级难度从易到难（与系统提示词第 3 条一致）"""
    answer.recipes.sort(key=lambda r: (-r.nutrition, r.difficulty))#拿菜谱排序
    if not allow_multiple:
        answer.recipes = answer.recipes[:1]
    return answer

