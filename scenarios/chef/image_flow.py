"""菜品图片链路纯文本判断（PR-B 第一批从 api/routes/chat_route.py 机械搬移）。

只做纯文本处理：无 FastAPI/SSE 传输对象、无会话与存储读写、无线程与全局状态；
仅依赖标准库 ``re``、agent.turn_decision 的换菜判定与 scenarios.chef.intent 的
点名菜判定。菜品资产读写、图片线程和取消全局状态不是纯函数，不在此批搬移。
``_prepare_answer_payload`` / ``_sse_answer_events`` 等已拆成果与流式 ``event_generator``
保持原样，不在纯搬移中修改。
公开兼容面：api/routes/chat_route.py 保留同名符号的兼容导入，旧引用不受影响。
搬移时函数体逐字保留；改动任何逻辑都必须先过
tests/agent/test_image_async.py、tests/agent/test_image_gating.py 的既有断言。
"""

from __future__ import annotations

import re

from agent.turn_decision import (
    is_recipe_change_request as _is_recipe_change_request,
)
from scenarios.chef.intent import is_specific_dish_request

# 配图意图短语：`_wants_image` 与「纯配图请求」判定共用同一份词表，
# 避免两处口径漂移（一处认、一处不认）。
_IMAGE_REQUEST_PHRASES = (
    "配图", "配张图", "配一张图", "配个图", "补图", "换图", "生成图片", "生成一张图", "来张图",
    "发图", "发张图", "发图片", "发个图", "出图", "出个图", "图给我",
    "带图", "带图片", "有图", "有图片",
    "我要图片", "要图片", "要张图片", "要一张图片",
    "看看图", "看看图片", "看图片", "看图", "看一下图", "看一下图片", "看个图",
    "给我看图", "给我看看", "让我看看", "想看图片", "想看图", "图片欣赏",
    "成品图", "成品照", "实拍图", "示意图", "效果图", "样图", "参考图",
    "想看看", "长什么样", "什么样子", "啥样", "样式", "外观", "照片", "实拍",
    "换张图", "换一张", "再来一张", "另一张",
)

# 环绕配图短语的语气词/敬语/量词：它们本身不构成诉求，只是「要图」的伴生字。
_IMAGE_REQUEST_NOISE = (
    "麻烦你", "麻烦", "帮我", "给我", "请", "我想", "想要", "我要",
    "看一下", "看看", "一下", "一张", "一个", "个", "张", "片",
    "来", "再", "就", "看", "我", "你",
    "的", "了", "吧", "呢", "吗", "啊", "呀", "嘛",
)

# 纯配图请求只允许由「配图短语 + 伴生字」组成；出现其它字符即视为夹带诉求。
_IMAGE_REQUEST_ALLOWED_CHARS = frozenset(
    "".join(_IMAGE_REQUEST_PHRASES) + "".join(_IMAGE_REQUEST_NOISE)
)


def _wants_image(message: str, want_image: str | None) -> bool:
    if str(want_image or "").strip().lower() in {"1", "true", "yes", "on"}:
        return True
    text = str(message or "")
    return any(phrase in text for phrase in _IMAGE_REQUEST_PHRASES)


def _is_pure_image_request(message: str, want_image: str | None) -> bool:
    """「要图片的」这类**只**在要图、没夹带其他诉求的请求。

    先确认确实有配图意图，再看去掉标点和内部标记后，剩下的是否全由
    「配图短语 + 伴生字」构成。泛推荐（「推荐几道菜，配张图」）、换菜
    （「换一道清淡的，要图片的」）都会留下「推荐/几道菜」「换/清淡」这类
    实质字符，因此不会被误判成纯配图；它们的「要图」仍按基线先走候选清单。
    """
    if not _wants_image(message, want_image):
        return False
    text = re.sub(r"【[^】]*】", "", str(message or ""))
    text = re.sub(r"[\s，。！？、,.!?;；：:\"'“”‘’（）()~～]+", "", text)
    return bool(text) and all(char in _IMAGE_REQUEST_ALLOWED_CHARS for char in text)


def _is_image_revision_request(message: str, want_image: str | None) -> bool:
    if not _wants_image(message, None):
        return False
    if _is_recipe_change_request(message):
        return False
    text = str(message or "")
    contextual_refs = ("上一道", "上一道菜", "刚才", "刚刚", "前面", "这道", "这道菜", "这个", "这种", "那种", "这份", "这个方案", "它", "上面", "上一份", "这张")
    revision_phrases = ("换图", "换张图", "换一张", "再来一张", "重新生成", "重新配", "重画", "不满意", "不好看", "另一张")
    return any(ref in text for ref in contextual_refs) or any(phrase in text for phrase in revision_phrases)


def _is_visual_dish_lookup_request(message: str, want_image: str | None) -> bool:
    """识别“某道菜长什么样/想看看”这类无历史菜谱也应直接出图的请求。"""
    if not _wants_image(message, None):
        return False
    if _is_recipe_change_request(message):
        return False
    text = str(message or "")
    visual_phrases = (
        "想看看", "长什么样", "什么样子", "啥样", "样式", "外观",
        "看看图", "看看图片", "看图片", "看图", "看一下图", "看一下图片", "看个图",
        "给我看图", "给我看看", "让我看看", "图片欣赏", "成品图", "成品照",
        "实拍图", "示意图", "效果图", "样图", "参考图", "照片", "实拍",
    )
    return any(phrase in text for phrase in visual_phrases) and bool(_extract_requested_dish(text))


def _has_explicit_recipe_change_target(message: str) -> bool:
    """判断“换成/改成”后是否明确给出了目标菜，而不是泛泛换一道。"""
    raw = str(message or "").strip()
    if not raw or not re.search(r"(?:换成|改成|做成|换做|改做|改为|变成)", raw):
        return False
    # 复用点名菜判定，避免另起一套菜名词表；去掉变更动作和句尾询问词后，
    # “不放花生的小炒肉”会按具体菜名处理，“第3个/一道菜”仍不会。
    normalized = re.sub(
        r"(?:换成|改成|做成|换做|改做|改为|变成)", "我想吃", raw, count=1
    )
    normalized = re.sub(
        r"(?:行吗|可以吗|好吗|好不好|可以不)\s*[？?。！!]?$",
        "",
        normalized,
    )
    target = normalized.removeprefix("我想吃").strip("，。！？、；;：: ")
    if _is_generic_dish_name_for_image(target):
        return False
    if re.search(r"(?:第[一二三四五六七八九十\d]+个|第[一二三四五六七八九十\d]+道)", target):
        return False
    if is_specific_dish_request(normalized):
        return True
    # 带安全/口味修饰的目标菜（如“不放花生的小炒肉”）会被点名菜规则
    # 整体拒绝；取最后一个“的”之后的菜名再复用同一套校验。
    tail = target.rsplit("的", 1)[-1].strip("，。！？、；;：: ")
    return (
        len(tail) >= 2
        and not _is_generic_dish_name_for_image(tail)
        and bool(re.search(r"(?:炒|蒸|煮|炖|焖|烧|拌|煎|烤|汤|羹|面|饭|肉|蛋|鱼|虾|豆腐|蔬菜)", tail))
    )


def _is_generic_dish_name_for_image(name: str) -> bool:
    """图片路由只需过滤明显的泛称，避免与 Agent 内部函数形成反向依赖。"""
    return (
        name in {"一道菜", "一个菜", "这道菜", "那个菜", "菜", "方案", "版本"}
        or any(word in name for word in ("版本", "方案", "做法", "第"))
    )


def _is_standalone_image_request(message: str, want_image: str | None) -> bool:
    """只保留“已有图片不满意，换一张”这类后续请求。"""
    return _is_image_revision_request(message, want_image) or _is_visual_dish_lookup_request(message, want_image)


def _extract_requested_dish(message: str) -> str | None:
    raw = str(message or "")
    contextual_refs = ("上一道", "上一道菜", "刚才", "刚刚", "前面", "这道", "这道菜", "这个", "这种", "那种", "这份", "这个方案", "它", "上面", "上一份")
    if any(ref in raw for ref in contextual_refs):
        return None
    # ① 书名号/引号内的菜名优先：用户把菜名括起来就是在显式「点名」，
    #    这个信号比后面的动作词剥离更可靠。实测 E4
    #    「给我一道「柠檬香茅烤鲈鱼」的成品图，配一道没听过的菜。」：
    #    长句走完剥离后仍 >12 字 → 旧实现直接 return None → 路由层
    #    `find_recent_recipe_for_image(sid, None)` 兜底抓到**上一道菜**，
    #    于是回「「冬瓜豆腐汤」上一轮已经有配图了」，用户要的新菜图一张没出。
    #    `_is_specific_dish_request` 的正则明确排除「」『』，也认不出这种写法。
    quoted = re.search(r"[「『\"“]([^」』\"”]{2,14})[」』\"”]", raw)
    if quoted:
        name = _LEADING_QUANTIFIER_STRIP.sub("", quoted.group(1).strip())
        # 引号内的括号补注先摘掉再查需求句词表：补注里的「增肌/少油版」是菜名修饰，
        # 不是需求句信号。实测「给「西兰花炒蛋拌面（增肌少油版）」换一张图」被词表里的
        # 「增肌」拦下后掉进②剥词路径，抽出「给「西兰花炒蛋拌面」」残渣当菜名落库。
        # 返回仍用 name 原文（含补注）——库里卡菜名带括号，搜图要精确匹配。
        # 无括号的引号句走全词表，行为与修复前完全一致。
        core = re.sub(r"[（(][^）)]{0,12}[）)]", "", name)
        if core and not any(word in core for word in _REQUEST_SENTENCE_WORDS):
            return name[:40]
    text = re.sub(r"【[^】]+】", "", raw)
    text = re.sub(r"\[[^\]]+\]", "", text)
    # ② 括号里的补注也先摘掉（「番茄炒蛋（少油版）的图」→「番茄炒蛋的图」），
    #    否则括号内容会被当成菜名的一部分。
    text = re.sub(r"[（(][^）)]{0,12}[）)]", "", text)
    text = re.sub(r"(帮我|给我|我想|想要|想看看|可以|能不能|能否|麻烦|请|一下|看看|看下|看一看|展示|来展示|欣赏|来张|来一张|来份|来个)", "", text)
    action_phrases = (
        "重新生成一张图片", "重新生成一张图", "重新生成图片", "重新生成",
        "重新配张图片", "重新配张图", "重新配图", "重新配", "重画",
        "换一张图片", "换一张图", "换一张", "换张图片", "换张图", "换图",
        "再来一张图片", "再来一张图", "再来一张", "另一张图片", "另一张图", "另一张",
        "配一张图片", "配一张图", "配个图片", "配个图",
        "配张图片", "配张图", "配图片", "配图", "补张图片", "补张图", "补图",
        "生成一张图片", "生成一张图", "生成图片", "来张图片", "来张图", "来图片",
        "发张图片", "发张图", "发图片", "发个图", "发图", "出个图", "出图",
        "我要图片", "我要图", "要张图片", "要一张图片", "要图片", "要图",
        "图片欣赏", "成品图片", "成品图", "成品照",
        "实拍图片", "实拍图", "示意图片", "示意图", "效果图片", "效果图",
        "样图", "参考图片", "参考图", "图片", "照片", "实拍",
    )
    text = re.sub(
        "|".join(
            re.escape(phrase)
            for phrase in sorted(action_phrases, key=len, reverse=True)
        ),
        "",
        text,
    )
    # 再清一次复合动作，覆盖“配张图片”被局部替换后可能残留的首字/尾字。
    text = re.sub(
        r"(重新生成一张图|重新生成|重新配|重画|换一张|换张图|再来一张|另一张|"
        r"不满意|不好看|配一张图|配个图|配图|配张图|补图|换图|生成图片|生成一张图|来张图|"
        r"发图|发张图|发图片|发个图|出图|出个图|图片欣赏|成品图|成品照|"
        r"实拍图|示意图|效果图|样图|参考图|图片|照片|实拍|图)",
        "",
        text,
    )
    text = re.sub(r"(给我看图|给我看看|让我看看|看一下图|看一下图片|看个图|长什么样|什么样子|啥样|什么样|样式|外观)", "", text)
    text = re.sub(r"[，。！？、,.!?：:\s]+", "", text).strip()
    text = text.strip("的")
    text = _LEADING_QUANTIFIER_STRIP.sub("", text)
    if not text or all(char in "片张图要" for char in text):
        return None
    # 需求句防护：只有「点一道菜 + 要图」才该走到这里。用户把多条件需求写成一段话时
    # （「我今晚想吃清淡低盐少油的晚餐…再给我一张对应的成品图」），上面的动作词剥离
    # 会把整段需求留在 text 里，再被截成 40 字当菜名去搜图 —— 实测会把整句用户消息
    # 当成菜名，出一张「菜名叫用户原话」的空卡片，且聊天区正文全空。
    # 判据用「菜名」的结构特征，不依赖具体菜品词表：
    #   1) 长度：真菜名极少超过 12 字（含括号备注）；
    #   2) 转折/条件词：出现「但是 / 然后 / 如果 / 请 / 帮我 / 我想 / 之后 / 等」说明是需求句；
    #   3) 多个逗号分句痕迹：剥标点前若含 ≥3 个顿号/逗号，基本是列举式需求。
    if len(text) > 12:
        return None
    if any(word in text for word in _REQUEST_SENTENCE_WORDS):
        return None
    # 残片防护：真菜名至少 2 字。剥完动作词只剩一个字（「再来一张」→「再」）
    # 说明这句根本没有菜名，不能拿它去搜图/生图。
    if len(text) < 2:
        return None
    return text[:40] or None


_DISH_IMAGE_HINT_PATTERN = re.compile(
    r"(?:看看|看一下|瞧瞧|来张|来一张|给我看|想看)\s*([^\s，。、！？；;：:]{2,14})"
)
_DISH_HINT_NOISE = (
    "的图", "图片", "照片", "实拍", "成品图", "示意图", "长什么样", "什么样", "图",
)
_DISH_HINT_GENERIC = ("一道", "几道", "什么", "这个", "这道", "哪个", "一点", "一下")

# 菜名前的量词：「给我一道柠檬香茅烤鲈鱼的成品图」要剥成「柠檬香茅烤鲈鱼」。
_LEADING_QUANTIFIER_STRIP = re.compile(r"^(?:一|两|三|四|五|几|个|道|份|款|些|点|盘|碗|锅|条|只)+")

# 需求句特征词：出现这些说明用户发的是一段需求描述，不是一个菜名。
# 用于拦住 `_extract_requested_dish` 把整段需求当菜名（实测「我今晚想吃清淡低盐少油的
# 晚餐…再给我一张对应的成品图」被截成 40 字菜名，出了一张菜名=用户原话的空卡片）。
_REQUEST_SENTENCE_WORDS = (
    "但是", "不过", "然后", "如果", "请先", "请给", "请你", "帮我", "帮我做", "我想", "我要",
    "之后", "等我", "还有", "并且", "而且", "另外", "然后", "顺便", "记得", "不要直接",
    "候选", "方案", "建议给", "明确告诉", "告诉我", "缺什么", "做什么", "怎么", "多少",
    "家里有", "手上有", "我有", "今晚", "今天", "明天", "口味", "吃的", "晚餐", "午餐",
    "早餐", "夜宵", "过敏", "高血压", "糖尿病", "减脂", "增肌", "营养", "热量",
)


def _names_dish_for_image(message: str) -> bool:
    """用户要图时是否点明了菜名（「看看红烧肉的图」算，只说「补张图」不算）。

    ⚠️ 这里必须和 `_extract_requested_dish` 同源。旧实现只靠
    `is_specific_dish_request` + `_DISH_IMAGE_HINT_PATTERN`（要求消息里出现
    「看看/来张/给我看…」这类**视觉动词**），于是「给我柠檬香茅烤鲈鱼的成品图」
    「给我一道「柠檬香茅烤鲈鱼」的成品图」这种**动词缺失但菜名明确**的句子
    被判成「没点名菜」→ 明明抽得出菜名却不去配图。
    改造：先取 `_extract_requested_dish` 的结果（它已经处理了书名号、量词、
    动作词剥离、需求句防护），有结果即可直接认定点名；视觉动词正则退化为兜底。
    """
    named = _extract_requested_dish(message)
    if named and not any(word in named for word in _DISH_HINT_GENERIC):
        return True
    if is_specific_dish_request(message):
        return True
    for match in _DISH_IMAGE_HINT_PATTERN.finditer(str(message or "")):
        name = match.group(1)
        for noise in _DISH_HINT_NOISE:
            name = name.replace(noise, "")
        name = name.strip("的了吧呢")
        if len(name) >= 2 and not any(word in name for word in _DISH_HINT_GENERIC):
            return True
    return False
