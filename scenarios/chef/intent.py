"""候选选择 / 菜品意图纯文本判定（PR-A 第一批从 agent/graph.py 机械搬移）。

只做纯文本处理：无模型调用、无消息状态依赖、无文件读写，仅用标准库 ``re``。
公开兼容面：agent/graph.py 保留同名符号的兼容导入，旧引用
（``import agent.graph as g; g.parse_candidate_index(...)``）不受影响。
搬移时函数体逐字保留；改动任何逻辑都必须先过
tests/agent/test_candidate_flow.py、tests/domain/test_safety_regressions.py
与 scripts/smoke.py 的既有断言。
"""

from __future__ import annotations

import re

# 用途/场合词表 → 归一化标签。
# 只收「用途场合」，**不收受众**（爷爷 / 孩子一类由家庭档案与约束矩阵处理，
# 混进来会盖掉用户真正说的用途 —— 用户问的是「下酒」，不是「爷爷能吃」）。
_OCCASION_KEYWORDS = (
    ("下酒", ("下酒", "佐酒", "配酒", "喝酒", "啤酒", "白酒", "红酒", "小酌", "酒局", "碰杯")),
    ("宵夜", ("宵夜", "夜宵", "熬夜")),
    ("带饭", ("带饭", "便当", "打包带走", "上班带")),
    ("招待", ("招待", "请客", "客人", "聚餐", "家宴", "待客")),
    ("加班", ("加班", "赶工")),
    ("解馋", ("解馋", "过瘾", "破戒", "放纵", "馋")),
    ("早餐", ("早餐", "早饭")),
    ("减脂", ("减脂", "减肥", "瘦身", "控卡", "掉秤")),
    ("增肌", ("增肌", "健身餐", "补蛋白")),
)


def _occasion_hint(text) -> str:
    """从用户本轮原话里抽「用途/场合」（下酒/宵夜/带饭…），抽不到返回空串。

    纯函数、不依赖 LLM：候选清单的「推荐理由」必须锚定用途，否则模型会退回
    默认的营养/口感维度（实测：用户问下酒菜，理由写成「去皮后脂肪更低」）。
    """
    if not text:
        return ""
    for label, words in _OCCASION_KEYWORDS:
        if any(word in text for word in words):
            return label
    return ""


def _occasion_rule(occasion: str) -> str:
    """把用途钉成硬规则注入本轮提示词（确定性兜底，比只给写法示例更稳）。"""
    return (
        f"\n\n【本轮用途锚定】用户这轮的用途/场合是「{occasion}」。"
        f"候选理由必须说明「为什么适合{occasion}」，写这个场合真正在意的点；"
        "营养层面的好坏退居次位，只在真正触发健康约束时一句话带上。"
        "过敏原与致命禁忌照旧不退让。"
    )


_INTERNAL_REQUEST_MARKERS = (
    "【配图开关：开启】",
    "【本轮需要配图】",
)
_INTERNAL_VISUAL_CONTEXT_MARKERS = (
    "【视觉模型识别结果（客观事实，仅用于本轮推理）】",
    "【图片识别未完成】",
)

# 路由层解析出「就第2个」对应的具体菜名后，把它显式注入给 Agent。
# 注入的原因：路由层读的是会话记录里的候选锚点，Agent 层读的是 checkpoint 里的候选
# payload，两处锚点可能不同时在场（实测 T2 就断了）。不给确定菜名时，模型会自己猜
# 「第2个」是哪道 —— 实测凭空造了一个候选清单里根本没有的「滑炒鸡丝」。
# 这是控制信令，不能回显给用户。
_SELECTED_CANDIDATE_PATTERN = re.compile(r"【已选定候选：([^】]{1,40})】")
_SELECTION_CONTROL_BLOCK_RE = re.compile(
    r"【已选定候选：[^】]+】"
    r"(?:\r?\n[（(][^\n]*[）)])?"
    r"[ \t]*(?:\r?\n)?"
)

# chat_route._global_asset_prompt() 会把跨会话菜品资产作为参考材料拼进用户消息开头。
# 这是「仅供本轮参考」的内部材料，绝不能回显给用户：实测兜底句与无工具收口模型都把它
# 当「用户原话」原样复述进可见正文（如「你提到的「【跨对话菜品资产参考】…」」）。
# 块以标记开头、以空行结尾，必须整块剥离（只删标签会留下残句）。
_ASSET_REFERENCE_BLOCK_RE = re.compile(
    r"【跨对话菜品资产参考】.*?(?=\r?\n\r?\n|\Z)",
    re.DOTALL,
)

# 所有内部控制信令的标记前缀，绝不能回显给用户（收口输出若复述即为内部泄漏，须拒用）。
_INTERNAL_MARKER_PREFIXES = (
    "【跨对话菜品资产参考】",
    "【已选定候选：",
    "【配图开关：开启】",
    "【本轮需要配图】",
    "【以上为自动加载约束",
    "【以上为偏好约束",
    "【视觉模型识别结果",
    "【图片识别未完成】",
    "[健康护栏审核",
    "[历史对话摘要",
)


def _extract_selected_candidate(text) -> str:
    """从注入的控制信令里取出已选定的候选菜名（没有则返回空串）。"""
    match = _SELECTED_CANDIDATE_PATTERN.search(str(text or ""))
    return match.group(1).strip() if match else ""


def _strip_internal_request_markers(text):
    """移除仅用于后端控制、不能回显给用户的内部标记。

    必须**整块**剥离：`【已选定候选：X】` 紧跟的那句后端控制说明（括号句）也是控制
    信令。只删标签会把括号句留在正文里 —— 兜底句又原样引用「用户本轮原话」，
    于是「本轮必须围绕它展开」这类内部说明被直接推给用户（实测「3吧」选菜轮复现）。
    """
    cleaned = _ASSET_REFERENCE_BLOCK_RE.sub("", str(text or ""))
    cleaned = _SELECTION_CONTROL_BLOCK_RE.sub("", cleaned)
    for marker in _INTERNAL_REQUEST_MARKERS:
        cleaned = cleaned.replace(marker, "")
    return cleaned.strip()


def _contains_internal_marker(text) -> bool:
    """判断文本是否夹带了后端控制信令（收口模型复述即为内部泄漏，必须拒用）。"""
    s = str(text or "")
    return any(prefix in s for prefix in _INTERNAL_MARKER_PREFIXES)


def _strip_internal_visual_context(text):
    """从用户意图文本中剥离视觉模型上下文，但保留原消息供主模型推理。"""
    cleaned = str(text or "")
    offsets = [
        cleaned.find(marker)
        for marker in _INTERNAL_VISUAL_CONTEXT_MARKERS
        if marker in cleaned
    ]
    if offsets:
        cleaned = cleaned[: min(offsets)]
    return cleaned.strip()



def _current_request_text(text):
    """从用户消息中取出本次需求，排除每轮自动注入的长期偏好和内部标记。"""
    markers = (
        "【以上为自动加载约束，以下是本次需求】",
        "【以上为偏好约束，以下是本次需求】",
    )
    for marker in markers:
        if marker in text:
            text = text.split(marker, 1)[1]
            break
    text = _strip_internal_visual_context(text)
    return _strip_internal_request_markers(text)


def _is_recipe_selection_request(text: str) -> bool:
    """只把已经进入菜品选择的请求送入图片链路，健康泛问答不启动搜图。"""
    text = str(text or "").strip()
    if any(marker in text for marker in ("帮我做", "做道", "做个", "做一份", "来道", "来个", "菜品", "菜谱", "食谱")):
        return True
    if any(marker in text for marker in ("推荐", "想吃")):
        return any(char in text for char in ("鸡", "鱼", "肉", "蛋", "虾", "豆腐", "面", "饭", "菜", "汤", "粥", "粉"))
    return False


def is_execute_plan_request(text) -> bool:
    """用户是否在确认执行上一轮已经成形的方案。

    这句不是新的泛推荐，而是二跳卡片后的执行确认；路由层与 Agent 层必须
    复用同一判定，才能在不重新出候选的前提下继续保留卡片和配图。
    """
    current = str(text or "")
    if any(prefix in current for prefix in ("不要就按", "别就按", "先不按")):
        return False
    return any(
        phrase in current
        for phrase in ("就按这个方案执行", "按这个方案执行", "按照这个方案执行")
    )


def _mentions_recent_recipe(text: str, names) -> bool:
    text = str(text or "")
    return any(name and name in text for name in names)


def _has_recipe_index_ref(text: str) -> bool:
    return bool(re.search(r"(第[一二三四五六七八九十123456789]\s*[道个款样号份]|一道|二道|三道|第一道|第二道|第三道|这个|这道|这道菜|来这个|做这个|吃这个)", str(text or "")))


# --------------------------------------------------------------------------- #
#  3.6 两阶段点菜交互：候选列表（第一跳）→ 用户选定（第二跳）
#  判定必须确定性：先看用户是否已点名一道具体的菜，只有「泛推荐」才出候选列表。
#  第一阶段只给编号候选（纯文本，不出卡片、不配图），第二阶段选定后才出单卡片+配图。
# --------------------------------------------------------------------------- #
# 纯食材字表：出现在「做/吃」后面且整段只有食材字时，说明用户给的是食材而不是一道菜
_PURE_INGREDIENT_CHARS = set(
    "鸡鸭鱼肉蛋虾蟹奶豆米面饭菜汤粥粉薯糯瓜茄葱姜蒜椒菇木耳叶花萝卜笋藕玉米山药枣花生"
    "芝麻紫菜海带粉丝年糕豆腐青菜白菜菠菜生菜油菜番茄西红柿土豆胡萝卜洋葱西兰花黄瓜"
    "南瓜冬瓜丝瓜韭菜芹菜豆角豌豆青豆燕麦藜麦小米糙米黑米意面挂面米粉河粉麦片排胸"
)
# 这些词作为完整菜名时说明用户没点名菜，而是要一个方向或一顿饭。
# 不能按“包含单字”判断，否则「徐福烩饭」「番茄鸡蛋面」这类完整菜名会被误杀。
_GENERIC_DISH_NAMES = (
    "什么", "点菜", "菜品", "菜谱", "食谱", "推荐", "几道", "几个", "一道", "两道", "三道",
    "吃的", "东西", "家常菜", "快手菜", "简单", "清淡", "健康", "营养", "减脂", "低卡",
    "晚饭", "午饭", "中饭", "早餐", "晚餐", "夜宵", "宵夜", "饭", "菜", "汤", "面", "餐",
)
# 出现在菜名中的泛推荐/口味描述，说明这是约束条件而非具体菜名。
_GENERIC_DISH_PHRASES = (
    "什么", "点菜", "菜品", "菜谱", "食谱", "推荐", "几道", "几个", "一道", "两道", "三道",
    "吃的", "东西", "家常菜", "快手菜", "简单", "清淡", "健康", "营养", "减脂", "低卡",
    "晚饭", "午饭", "中饭", "早餐", "晚餐", "夜宵", "宵夜",
    "几种", "哪些", "吃法",
    # 「帮我做膳食决策」是需求句，不是菜名；否则会被单菜分支直接出卡配图。
    "膳食决策", "饮食决策", "用餐决策",
)
# 口味/约束词本身不是一道菜名。`_DISH_REQUEST_PATTERN`（触发词「想吃…/来个…」）
# 会把「晚上想吃点清淡的，两个人吃就行」里的「清淡的」截成“菜名”，
# 「少盐少油的」「就行」同理。若不在这里挡掉，整句会被判成“点名了某道菜”，
# 跳过候选清单直接出卡片配图（实测稳定性电池 B 组第 1 轮，
# 同一句话两次都稳定出卡：清蒸鲈鱼 / 番茄西葫芦炒鸡蛋）。
_TASTE_ONLY_PATTERN = re.compile(
    r"^(?:更|稍微|偏|太|非常|比较|有点|略微|再)?"
    r"(?:(?:清淡|少盐|少油|低盐|低油|低脂|低糖|无糖|减盐|减油|减脂|减糖|"
    r"健康|营养|爽口|开胃|下饭|简单|快手|方便|省事|辣|咸|甜|酸|苦|麻|重口)"
    r"(?:一点|一些|点|些|的)?)+$"
)
# 纯应答/语气碎片（「…吃就行」截出来的「就行」、「都可以」等）同样不是菜名。
_NON_DISH_REPLY_PATTERN = re.compile(
    r"^(?:就|都|也|还|再|可|以|行|好|是|要|不|得|能|会|来|点|些|一|的|了|吧|呀|呢|啊|哈|嗯|随便|无所谓)+$"
)
_NEGATED_EATING_PATTERN = re.compile(
    r"(?:吃不了|吃不下|吃不完|吃不惯|不能吃|不爱吃|不想吃|不吃|吃过了|吃着|吃腻)"
)
_TASTE_COMPLAINT_PATTERN = re.compile(
    r"(?:腥味|膻味|苦味|怪味|味道|口感|太咸|太油|太辣|太甜)"
)
_DISH_REQUEST_NEGATIVE_LOOKAHEAD = r"(?!不了|不下|不完|不惯|不能|不爱|不想|不)"
_DISH_REQUEST_PATTERN = re.compile(
    r"(?:想吃|要吃|想吃点|来个|来道|来一份|做一个|做一只|做一道|做一款|做一份|做道|做个|做一下|帮我做|给我做|就做"
    r"|推荐(?:一|两|三|几)?[道个份款]?|吃)" + _DISH_REQUEST_NEGATIVE_LOOKAHEAD +
    r"([^\s，。、！？；;：:（）()【】\[\]]{1,10})"
)
_DISH_HOWTO_PATTERN = re.compile(
    r"([^\s，。、！？；;：:（）()【】\[\]]{2,14}?)"
    r"(?:怎么做才好吃|怎么做好吃|怎么做|如何做|怎样做|咋做|的做法|做法|怎么烹饪|烹饪方法)"
)
_DISH_HOWTO_PREFIX_PATTERN = re.compile(
    r"^(?:(?:我)?(?:想|要|打算|准备)|帮我|给我|请)?"
    r"(?:做|吃|来)(?:一|两|三|四|五|几)?(?:个|道|份|只|款)?"
)
# 「先别给做法 / 不要说步骤」是**元指令**（本轮明确不需要做法），不是点名一道菜。
# 实测翻车：`1、2、3这三道里，哪道最适合减重？先别给做法。` 被 _DISH_HOWTO_PATTERN
# 从「别给做法」里抠出「先别给」当菜名 → 判成点名菜 → 跳过候选清单直接出卡片和配图。
_NO_RECIPE_HOWTO_PATTERN = re.compile(
    r"(?:先|暂时|目前|接下来)?(?:别|不要|不用|无需|不需要|先不|暂不|不必)"
    r"(?:再|要|给我|替我|帮)?(?:给|说|讲|写|展开|列出)?(?:我)?"
    r"(?:具体的?)?(?:做法|步骤|过程|流程|菜谱|食谱|详细讲解)"
)
_LEADING_QUANTIFIER = re.compile(r"^(?:一|两|三|四|五|几|个|道|份|款|些|点)+")
# 菜名里混进疑问/意图残留（「火锅吗」「做法」）时，说明这轮不是点名一道菜
_DISH_NAME_NOISE = re.compile(r"(怎么|如何|做法|热量|多少|能不能|可以|适合|吗|呢|图|照片|图片|推荐|选择|几道)")
# 需求句式残留：触发词前若紧跟着这些词，说明截出来的是「一段需求」而不是菜名。
# 实测：用户写「等我选定后，再给我完整做法、营养估算…」时，
# `_DISH_HOWTO_PATTERN` 命中「再给我完整做法」→ 截出「再给我完整」→ 被当成一道具体的菜，
# 于是整轮跳过候选清单、直接出单卡（且卡片菜名是这句话）。
_REQUEST_FILLER_WORDS = (
    "再给", "再帮", "然后", "接着", "之后", "等我", "选定", "定后", "先给", "先来",
    "完整", "详细", "具体", "全部", "一共", "另外", "顺便", "还有", "以及",
    "请给", "请你", "告诉我", "说明", "列出", "写清", "标注",
)
# 菜名里不该出现的动词/连词（出现即不是菜名）
_NON_DISH_VERBS = ("给我", "帮我", "要一", "来一", "做一", "想吃", "我要", "请")
_CONTEXTUAL_DISH_REFS = ("这个", "这道", "这道菜", "它", "这种", "那种")
_MULTI_RECOMMENDATION_COUNT = (
    r"(?:两|二|三|四|五|六|七|八|九|十|几|[2-9]|[1-9]\d{1,})\s*(?:道|个|款|种)"
)
_RECOMMENDATION_COUNT_PATTERN = re.compile(
    rf"(?:推荐|来|要|给|列|挑).{{0,4}}(?:{_MULTI_RECOMMENDATION_COUNT}|一些|多点)"
    r"|(?:有|有没有)(?:哪些|几种|什么做法|什么吃法|什么花样)"
    r"|做法大全"
)
_PURE_INGREDIENT_HOWTO_PATTERN = re.compile(
    r"([^\s，。、！？；;：:（）()【】\[\]]{1,14}?)"
    r"(?:怎么做才好吃|怎么做好吃|怎么做|如何做|怎样做|咋做|的做法|做法|怎么烹饪|烹饪方法)"
)
_INFORMATION_PREP_PATTERN = re.compile(
    r"(?:怎么|如何|怎样|咋)"
    r"(?:处理|清洗|洗|去腥|去皮|腌|腌制|挑选|挑|选购|保存|储存|存放|解冻|泡发|焯水|切)"
)
_INFORMATION_SAFETY_PATTERN = re.compile(
    # 只认「问能不能入口/下料」这类信息问句。裸词「过敏」「忌口」不再算：
    # 用户说「爸爸高血压，妈妈痛风，孩子花生过敏」是在交代约束、要一份菜单，
    # 不是在做安全问答。把它当成信息请求会短路整个候选轮，用户只拿到兜底句
    # （实测 result2 A1：一家人异质约束的泛推荐）。
    r"(?:不能一起吃|相克|不能吃|吃不了|"
    r"(?:能|可以|能不能|可不可以)(?:吃|喝|放|加|用|沾|蘸)"
    r"[^，。！？\n]{0,10}(?:吗|么|嘛|？|\?)|"
    r"会胖吗|会长胖吗|升糖吗|"
    r"(?:别忘|记得|注意).{0,10}(?:不能吃|吃不了|过敏|忌口))"
)
_INFORMATION_COMPARISON_PATTERN = re.compile(
    r"(?:哪个|哪一种|哪种).{0,8}(?:更|最|比较|好|健康|营养)"
    r"|(?:和|跟).{1,12}(?:比|哪个)"
    r"|(?:有什么区别|有何区别|相比之下)"
)
_INFORMATION_DRINK_PATTERN = re.compile(
    r"(?:吃|喝).{0,12}(?:的时候|时).{0,8}(?:喝|吃)什么"
)
_INFORMATION_EXPLANATION_PATTERN = re.compile(
    r"(?:为什么|为何|为啥|解释|说明|讲解|讲一下|讲一讲|讲讲|"
    r"什么意思|啥意思|含义|原理|原因|缘由|没看懂|看不懂|看不明白|弄不明白|"
    r"适合谁吃|谁适合吃|适合什么人吃|适合哪些人吃)"
)


def _is_generic_dish_name(name: str) -> bool:
    """判断触发词后截出的是泛推荐/口味约束，而不是一道具体菜。"""
    return (
        name in _GENERIC_DISH_NAMES
        or any(word in name for word in _GENERIC_DISH_PHRASES)
        or bool(_TASTE_ONLY_PATTERN.fullmatch(name))
        or bool(_NON_DISH_REPLY_PATTERN.fullmatch(name))
    )


def _is_pure_ingredient_subject(name: str) -> bool:
    """整段是否只是食材本身（没有形成一道确定的菜名）。"""
    normalized = _LEADING_QUANTIFIER.sub("", str(name or "").strip())
    return bool(normalized) and all(char in _PURE_INGREDIENT_CHARS for char in normalized)


def _clean_howto_dish_name(name: str) -> str:
    """去掉“想做一个…怎么做”里的请求前缀，只留下菜名供具体菜品判定。"""
    cleaned = str(name or "").strip()
    cleaned = _DISH_HOWTO_PREFIX_PATTERN.sub("", cleaned, count=1).strip()
    return _LEADING_QUANTIFIER.sub("", cleaned).strip()


def is_non_recipe_information_request(text) -> bool:
    """是否为不需要菜谱卡片的信息请求（处理、安全、营养、比较、饮品、讲解等）。

    这条判定只处理「文字说明」型问题，不负责用户是否已选定候选。调用方若已有
    候选锚点或已注入选定菜名，必须先短路选定轮，避免把“第2个，父亲能吃吗”
    这类带安全追问的选定请求误降级成纯文本。
    """
    raw = _current_request_text(text)
    if not raw:
        return False
    if _RECOMMENDATION_COUNT_PATTERN.search(raw):
        return False

    # 明确点了一道非纯食材的菜并要求制作时，安全追问不能把整轮降级掉。
    # 例如「帮我做个番茄炒蛋，父亲高血压能吃吗」仍应走单菜卡片和安全复核。
    for match in _DISH_REQUEST_PATTERN.finditer(raw):
        name = _LEADING_QUANTIFIER.sub("", match.group(1).strip())
        if (
            len(name) >= 2
            and not _is_generic_dish_name(name)
            and not _is_pure_ingredient_subject(name)
            and not _DISH_NAME_NOISE.search(name)
        ):
            return False

    howto_match = _PURE_INGREDIENT_HOWTO_PATTERN.search(raw)
    if howto_match and _is_pure_ingredient_subject(
        _clean_howto_dish_name(howto_match.group(1))
    ):
        return True
    if _INFORMATION_PREP_PATTERN.search(raw):
        return True
    if _INFORMATION_SAFETY_PATTERN.search(raw):
        return True
    if _INFORMATION_COMPARISON_PATTERN.search(raw):
        return True
    if _INFORMATION_DRINK_PATTERN.search(raw):
        return True
    if _INFORMATION_EXPLANATION_PATTERN.search(raw):
        return True
    return False


_RECIPE_DETAIL_REQUEST_MARKERS = (
    "完整做法",
    "详细做法",
    "完整菜谱",
    "详细菜谱",
    "食材用量",
    "用量和步骤",
    "步骤和用量",
    "重新整理",
    "再整理一遍",
)


def _is_explicit_recipe_detail_request(text) -> bool:
    """用户明确要求重新给出可执行菜谱时，恢复结构化输出。"""
    raw = _current_request_text(text)
    if not raw:
        return False
    if any(marker in raw for marker in _RECIPE_DETAIL_REQUEST_MARKERS):
        return True
    return bool(re.search(r"(?:这道|这个|按这个|按上面的).{0,8}怎么做", raw))


def _specific_dish_name(text) -> str | None:
    """用户点名的具体菜名；没点名返回 None。**bool 判定与取名的唯一出处**。

    - 「我想吃番茄炒蛋」「推荐一道清蒸鲈鱼」→ '番茄炒蛋' / '清蒸鲈鱼'：直接出单卡片；
    - 「我有鸡胸肉和青菜」「推荐几道菜」「不知道吃什么」→ None：先出候选列表。
    只报食材、口味约束或"吃不了某味道"都不算点名。

    两条抽取路径的**顺序刻意与旧实现相反**（点名句 → 做法句）：bool 与顺序无关
    （任一路径命中即非 None），但取名有关——「做一道芒果糯米饭，给完整做法」
    这类句子两条都能命中，做法句（_DISH_HOWTO_PATTERN）会把逗号后「给完整」
    抠成名字，点名句（_DISH_REQUEST_PATTERN）才抠得出「芒果糯米饭」。
    配图链路拿名字去生图，抠错＝生一张字面叫「给完整」的图（2026-10-19 实测）。
    """
    raw = str(text or "").strip()
    if not raw:
        return None
    if _RECOMMENDATION_COUNT_PATTERN.search(raw):
        return None
    if is_non_recipe_information_request(raw):
        return None
    if _NEGATED_EATING_PATTERN.search(raw) and not _DISH_REQUEST_PATTERN.search(raw):
        return None
    # 「先别给做法」是元指令，不是点名菜（详见 _NO_RECIPE_HOWTO_PATTERN 注释）。
    if _NO_RECIPE_HOWTO_PATTERN.search(raw):
        return None

    for match in _DISH_REQUEST_PATTERN.finditer(raw):
        name = _LEADING_QUANTIFIER.sub("", match.group(1).strip())
        if len(name) < 2:
            continue
        if _is_generic_dish_name(name):
            continue
        if _TASTE_COMPLAINT_PATTERN.search(name):
            continue
        if _is_pure_ingredient_subject(name):
            continue
        if _DISH_NAME_NOISE.search(name):
            continue
        # 需求句残留不算点名一道菜（见 _REQUEST_FILLER_WORDS 注释）
        if any(word in name for word in _REQUEST_FILLER_WORDS):
            continue
        if any(word in name for word in _NON_DISH_VERBS):
            continue
        return name

    howto_match = _DISH_HOWTO_PATTERN.search(raw)
    if howto_match:
        name = _clean_howto_dish_name(howto_match.group(1))
        if (
            len(name) >= 2
            and not _is_generic_dish_name(name)
            and not _TASTE_COMPLAINT_PATTERN.search(name)
            and not _DISH_NAME_NOISE.search(name)
            and not any(word in name for word in _REQUEST_FILLER_WORDS)
            and not any(word in name for word in _NON_DISH_VERBS)
            and not any(ref in name for ref in _CONTEXTUAL_DISH_REFS)
        ):
            return name
    return None


def _is_specific_dish_request(text) -> bool:
    return _specific_dish_name(text) is not None


def is_specific_dish_request(text) -> bool:
    """对外别名：路由层（chat_route）与 Agent 层必须同源，避免两层判定漂移。"""
    return _is_specific_dish_request(text)


def extract_specific_dish_name(text) -> str | None:
    """对外取名入口：**谁放人进门（is_specific_dish_request），谁就得交出名字**。

    2026-10-19 实测缺口：`_names_dish_for_image` 靠 is_specific_dish_request
    放「做一道芒果糯米饭，给完整做法」进配图链路，链路里却只用
    `_extract_requested_dish` 取名（12 字需求句闸挡下 → None），于是提着空名字
    走完链路，回「上一轮没有可换图的菜谱」——用户明明点名了菜。
    """
    return _specific_dish_name(text)


# 「要做法/方案」这类**过程内容**的词面。与 _NO_RECIPE_HOWTO_PATTERN 互补：
# 「先别给做法」也含"做法"二字，但它是元指令（明确不要），命中否定式就不算要。
_RECIPE_CONTENT_WORDS = (
    "做法", "怎么做", "如何做", "怎样做", "咋做", "怎么烹饪", "烹饪",
    "食谱", "菜谱", "步骤", "教程", "方案",
)

# 否定式元指令的第二种语序（「做法先别给」）：_NO_RECIPE_HOWTO_PATTERN 只认
# 「先别给做法」这种动词在前的写法，名词在前会漏——漏了就等于"用户说了别给
# 做法，却给了做法"（2026-10-19 探针逮到的诚实缺口）。
_NO_RECIPE_HOWTO_REVERSE = re.compile(
    r"(?:做法|步骤|过程|流程|菜谱|食谱)[^，。！？]{0,6}?(?:先)?"
    r"(?:别|不要|不用|无需|不需要|不必)(?:再)?(?:给|说|讲|写)"
)


def asks_for_recipe_content(text) -> bool:
    """句子是否在要「做法/方案」这类过程内容——而不只是要一张图。

    用途（2026-10-19）：路由层把「点名菜 + 要图」硬派进配图链路（E4 决策，
    防的是被候选清单劫持），但配图链路只出图卡（steps=[]，开口只说"补上配图"）。
    带做法诉求的句子（「做一道X，给完整做法」「做一道X，完整方案，要配图」）
    要的是**全做法卡片＋图**——正常单卡链路本来就出这个（实测「我想吃椰子鸡汤，
    直接给做法」= 全卡 + 补图线程），把它塞进纯图链路是答非所问。
    """
    raw = str(text or "")
    if _NO_RECIPE_HOWTO_PATTERN.search(raw) or _NO_RECIPE_HOWTO_REVERSE.search(raw):
        return False
    return any(word in raw for word in _RECIPE_CONTENT_WORDS)


_CANDIDATE_REVISION_MARKERS = (
    "难道",
    "不是",
    "不算",
    "不对",
    "说的是",
    "我说的是",
    "我要的是",
    "想要的是",
    "应该是",
)


def is_candidate_revision_request(text: str) -> bool:
    """识别否定上一批推荐、要求修正方向的请求。"""
    text = _current_request_text(text)
    if not text or parse_candidate_index(text):
        return False
    if _is_specific_dish_request(text):
        return False
    has_revision = any(marker in text for marker in _CANDIDATE_REVISION_MARKERS)
    has_question = "？" in text or "?" in text
    has_context_ref = any(ref in text for ref in ("这些", "这几道", "上一轮", "刚才", "那些"))
    has_purpose = bool(_occasion_hint(text))
    return has_revision and (has_question or has_context_ref or has_purpose)


_CN_NUMERALS = {
    "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}


def _candidate_number(token: str):
    """把中文/阿拉伯序号转成整数，转不出来返回 None。"""
    token = str(token or "").strip()
    if not token:
        return None
    if token.isdigit():
        return int(token)
    if token in _CN_NUMERALS:
        return _CN_NUMERALS[token]
    if token.startswith("十") and len(token) == 2 and token[1] in _CN_NUMERALS:
        return 10 + _CN_NUMERALS[token[1]]
    if token.endswith("十") and len(token) == 2 and token[0] in _CN_NUMERALS:
        return _CN_NUMERALS[token[0]] * 10
    return None


def parse_candidate_index(text):
    """把「就第2个 / 第二个 / 第2道 / 选2」解析成 1 起始的候选序号（解析不出返回 None）。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    match = re.search(r"第\s*([0-9]+|[一二两三四五六七八九十]+)\s*[个道款样号份]", raw)
    if match:
        number = _candidate_number(match.group(1))
        if number and number > 0:
            return number
    # 「选2吧 / 选二吧 / 选2，少盐点」这类命令式口语：数字后必须跟语气词或标点，
    # 后面仍可继续接口味追问。不能用结尾匹配，否则用户很自然的「选2吧」会漏判，
    # 整轮随后进入通用 Agent，既慢又可能答非所问。
    match = re.match(
        r"^\s*(?:选|就要|就选|就做|要|做)\s*"
        r"([0-9]{1,2}|[一二两三四五六七八九十]+)\s*"
        r"(?:号|个|道|款)?\s*(?:吧|啊|呀|呢|哦|嘛|，|,|。|！|!)",
        raw,
    )
    if match:
        number = _candidate_number(match.group(1))
        if number and number > 0:
            return number
    # 真实会话里把「做3吧」写成了「做3把」：只认完整的「做 + 序号 + 把」，
    # 不把「把」扩成通用量词，避免「做3把菜」等正常数量表达误触候选选定。
    match = re.match(
        r"^\s*做\s*([0-9]{1,2}|[一二两三四五六七八九十]+)\s*把\s*[，,。！!？?]?\s*$",
        raw,
    )
    if match:
        number = _candidate_number(match.group(1))
        if number and number > 0:
            return number
    # 「选2 / 就要2 / 做2」这类极短指令才当序号，避免把「做2个菜」误判成选第2道
    if len(raw) <= 12:
        match = re.search(r"(?:选|就要|就选|就做|要|做)\s*([0-9]{1,2})\s*(?:号|个|道)?$", raw)
        if match:
            number = _candidate_number(match.group(1))
            if number and number > 0:
                return number
    # 「3吧 / 3， / 3。」这类口语选定：裸序号 + 语气词或标点收尾（用户真实说法是「3吧，但是可以辣一点」）。
    # 必须紧跟语气词/标点才算，否则「做2个菜」「3个人」会被误判成选第 2/3 道；
    # 这里只做形态识别，真正的锚点校验在调用方——_classify_turn_intent 要求 has_prior_candidates、
    # _resolve_picked_candidate 要求会话里真有候选清单，所以「第9个」这种越界序号不会被认下。
    match = re.match(r"^\s*([0-9]{1,2})\s*(?:吧|啊|呀|呢|哦|，|,|。|！|!)", raw)
    if match:
        number = _candidate_number(match.group(1))
        if number and number > 0:
            return number
    # 「那就3吧 / 那就要3吧 / 那就选3吧 / 就3」这类带承接前缀的口语选定：用户在
    # 候选清单后常用「那就…吧」或直接「就3」承接，前缀会吃掉上面所有形态的匹配
    # （实测 user_c5d8dcc6b7 第 2 轮「那就3吧」、user_1ed7243c4a 第 2 轮「就3」
    # 既没开配图门、也没注入已选定菜名，卡片有图槽却没有图）。
    # 约束与裸序号口径保持一致：序号后必须紧跟语气词/标点或直接收尾，因此
    # 「那就2个菜」「那就3个人」「就3个人」不会被误判成选第 2/3 道。
    match = re.match(
        r"^\s*(?:那就选|那就要|那就|那选|那要|那|就)\s*"
        r"([0-9]{1,2}|[一二两三四五六七八九十]+)\s*"
        r"(?:吧|啊|呀|呢|哦|嘛|，|,|。|！|!|\s*$)",
        raw,
    )
    if match:
        number = _candidate_number(match.group(1))
        if number and number > 0:
            return number
    return None


def _extract_candidate_names(text) -> list:
    """从正文里解析编号候选清单。

    候选序号必须与用户看到的正文一致，所以以正文为准解析，
    而不是另外让模型再生成一份清单（两份清单顺序可能不同，「第2个」就会指错菜）。
    兼容带理由和裸菜名两种形态；裸菜名仍需短小且不能呈现明显的步骤动作，
    避免把菜谱里的编号步骤（例如「2. **爆辣底**：下锅炒香」）登记成候选。
    """
    names = []
    for line in str(text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        match = re.match(r"^(?:[-*•]\s*)?(\d{1,2})\s*[.、)）．:：]\s*(.+)$", line)
        if not match:
            continue
        body = match.group(2).strip()
        parts = re.split(r"\s*(——|—|--|–|:|：|\||｜)\s*", body, maxsplit=1)
        raw_name = parts[0].strip()
        separator = parts[1] if len(parts) >= 3 else ""
        # 加粗标题是步骤标题的强特征，不能把步骤名当菜名。
        if raw_name.startswith("**") or raw_name.endswith("**"):
            continue
        name = raw_name.strip("*`「」『』\"'“”").strip()
        name = re.sub(r"[，。！？；;,!.?;]+$", "", name).strip()
        if not (2 <= len(name) <= 14):
            continue
        # 候选菜名是「食材名词」而不是句子：名字内部出现中文句读就一定是做法/说明行。
        # 实测 user_777df48ed8 第 5 轮：`6. 趁热吃，凉了腥味回潮。` 被当成候选菜名登记，
        # 下一轮序号指代就锚到了这行散文上。菜名后接「 —— 理由」时理由已被上面的
        # 分列切走，不会误伤「炒青菜 / 蒸鲈鱼」这类合法候选。
        if re.search(r"[，。！？；、]", name):
            continue
        # 裸编号行只接受像菜名的短主体。带理由的动作型菜名仍按既有规则保留。
        if not separator and re.match(
            r"^(?:切|放|加|下|倒|淋|撒|盖|转|关|取|把|用|将|盛|备|打|调|搅|趁|留|装|摆|剁|拍)",
            name,
        ):
            continue
        # 做法动词开头的标题只在冒号步骤行里排除；菜名后接「 —— 理由」时，
        # 「炒青菜 / 蒸鲈鱼 / 拌黄瓜」仍是合法候选。
        if separator in {":", "："} and re.match(
            r"^(?:切|放|加|下|倒|淋|撒|盖|转|关|取|把|用|将|盛|备|想|要|"
            r"打|调|搅|"
            r"煮|炒|煎|蒸|炖|焖|腌|爆|拌|烤|烧|炸|卤|熘|烩)",
            name,
        ):
            continue
        if re.search(r"(去皮|切丝|切块|上浆|下锅|出锅|煮开|淋入)$", name):
            continue
        if name in names:
            continue
        names.append(name)
    return names[:8]
