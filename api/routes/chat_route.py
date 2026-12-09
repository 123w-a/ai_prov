# chat_route.py：只负责"AI 对话"这一类接口（图片/文本 -> 大模型 -> 存库）
# 当前只保留流式分支（SSE 打字机 + 整包卡片 JSON），非流式分支已删除。
from fastapi import APIRouter, File, Form, UploadFile, HTTPException
from fastapi.responses import StreamingResponse
import asyncio
import json  # 把 token / structuring / answer / finish 打包成 SSE 事件
import logging
import os
import queue
import re
import threading

from main import (
    build_human_message,
    stream_agent,
    image_bytes_to_oss_url,
)
from agent.graph import (
    asks_for_recipe_content,
    extract_specific_dish_name,
    failover_llms,
    is_candidate_revision_request,
    is_execute_plan_request,
    is_non_recipe_information_request,
    is_specific_dish_request,
    parse_candidate_index,
)
from agent.turn_decision import (
    classify_turn_intent as _classify_turn_intent_shared,
    is_recipe_change_request as _is_recipe_change_request,
    is_restaurant_ordering_scene as _is_restaurant_ordering_scene,
    is_taste_adjustment_request as _is_taste_adjustment_request,
    looks_like_dining_request as _looks_like_dining_request,
    looks_like_home_service_request as _looks_like_home_service_request,
)

# 菜品图片纯文本判断已机械搬移到 scenarios/chef/image_flow.py（PR-B 第一批）：
# 只搬可脱离 FastAPI/SSE 对象的判断；图片线程、资产读写和取消状态仍在路由层。
from scenarios.chef.image_flow import (  # noqa: E402
    _DISH_HINT_GENERIC,
    _DISH_HINT_NOISE,
    _DISH_IMAGE_HINT_PATTERN,
    _IMAGE_REQUEST_ALLOWED_CHARS,
    _IMAGE_REQUEST_NOISE,
    _IMAGE_REQUEST_PHRASES,
    _LEADING_QUANTIFIER_STRIP,
    _REQUEST_SENTENCE_WORDS,
    _extract_requested_dish,
    _has_explicit_recipe_change_target,
    _is_generic_dish_name_for_image,
    _is_image_revision_request,
    _is_pure_image_request,
    _is_standalone_image_request,
    _is_visual_dish_lookup_request,
    _names_dish_for_image,
    _wants_image,
)
from agent_tools import find_recipe_image
from infrastructure.model_name import is_provider_failure
from infrastructure.upload_guard import validate_image_upload
from services.image_notes import build_image_note
from storage.sessions import validate_sid, append_message
import time
from datetime import datetime
import re

router = APIRouter()  # 分文件写接口的小路由

logger = logging.getLogger(__name__)

# 图片 MIME 白名单：挡掉非图片和可能的恶意文件
ALLOWED_MIME = {"image/jpeg", "image/jpg", "image/png", "image/webp"}
_CANCELLED_IMAGE_TURNS: dict[str, float] = {}
_CANCELLED_IMAGE_KEEP_TEXT: dict[str, float] = {}
_CANCELLED_IMAGE_LOCK = threading.Lock()
_RECIPE_IMAGE_CACHE: dict[tuple[str, bool], tuple[str | None, str, float]] = {}
_RECIPE_IMAGE_CACHE_LOCK = threading.Lock()
_CANCELLED_IMAGE_TTL_S = 6 * 60 * 60
_MAX_CANCELLED_IMAGE_KEYS = 5000
_SEARCH_IMAGE_CACHE_TTL = 60 * 60 * 6
_AI_IMAGE_CACHE_TTL = 60 * 60 * 24 * 7
# 失败（image_url 为空）的负缓存只保留 60 秒。
#
# 为什么需要负缓存：搜图/生图单次几十秒，同一道菜在短时间内被反复请求时，
# 不缓存会让外部接口和额度瞬间被打爆。
# 为什么不能沿用 7 天：失败是**瞬态**事实（网络抖动、图源临时不可用），
# 用成功结果的 TTL 把它钉住，等于一次抖动让这道菜整整一周都出不了图。
# 60 秒足够躲过并发重试，又能在下一次真实请求时重新尝试。
_IMAGE_FAILURE_CACHE_TTL = 60.0
_MAX_RECIPE_IMAGE_CACHE_ENTRIES = 500
_ACTIVE_TURN_RECORDS: dict[str, tuple[int, float]] = {}
_ACTIVE_TURN_RECORDS_LOCK = threading.Lock()
_ACTIVE_TURN_RECORD_TTL_S = 6 * 60 * 60
_MAX_ACTIVE_TURN_RECORDS = 5000
_IMAGE_THREAD_POLL_TIMEOUT_S = 5.0
_IMAGE_THREAD_MAX_WAIT_S = float(os.getenv("CHEF_IMAGE_THREAD_MAX_WAIT_S", "180"))
# 补图线程自己的总预算：SSE 侧最多等 180s，线程侧过去写死 60s，
# 多菜轮次里第一道冷启动生图（实测 ~50s）就会把后面的菜整轮跳过。
# 这里改成读 .env，默认留出两轮冷启动的余量，且不超过 SSE 的等待上限。
_IMAGE_THREAD_BUDGET_S = float(
    os.getenv("CHEF_IMAGE_THREAD_BUDGET_S", "120")
)
# run_agent 结束后等 SSE 消费端完成落库；超时才按客户端断连走线程侧兜底。
_PERSIST_CONSUMER_WAIT_S = float(os.getenv("CHEF_PERSIST_CONSUMER_WAIT_S", "10"))
_STREAMED_OPENING_REPLACE_THRESHOLD = 80
_KNOWN_SHORT_OPENING_FALLBACKS = {
    "已按你的要求整理好这一道，完整做法见图卡。",
}
_KNOWN_SHORT_OPENING_PREFIXES = (
    "这次没查到足够具体的做法，我先给你一个稳妥的方向：",
)

# —— 并发护栏：同会话串行 + 全局 Agent 背压 ——
# 同 session_id 同时跑两轮，会以同一个 thread_id 同时写 LangGraph checkpoint，
# 状态会串写；前端按钮 disabled 只是 UI 约束，服务端必须自己兜住。
_TURNS_IN_FLIGHT: dict[str, float] = {}
_TURNS_IN_FLIGHT_LOCK = threading.Lock()
# 僵尸占用兜底：客户端硬断线时生成器 finally 可能不执行，超时后允许新轮次接管。
_TURN_IN_FLIGHT_TTL_S = 30 * 60
# 全局 Agent 并发上限：无界起线程会把内存/上游配额打满，这里只做背压不做排队。
_MAX_CONCURRENT_AGENT_TURNS = max(1, int(os.getenv("CHEF_MAX_CONCURRENT_TURNS", "4")))
_AGENT_TURN_SEMAPHORE = threading.BoundedSemaphore(_MAX_CONCURRENT_AGENT_TURNS)


def _try_begin_turn(session_id: str) -> str:
    """占用同会话轮次槽；成功返回空串，失败返回可直接展示给用户的原因。"""
    now = time.time()
    with _TURNS_IN_FLIGHT_LOCK:
        for key in [
            key for key, started in _TURNS_IN_FLIGHT.items()
            if now - started > _TURN_IN_FLIGHT_TTL_S
        ]:
            _TURNS_IN_FLIGHT.pop(key, None)
        if session_id in _TURNS_IN_FLIGHT:
            return "这个会话还有一轮没跑完，等它出结果再发下一句就好。"
        _TURNS_IN_FLIGHT[session_id] = now
    return ""


def _end_turn(session_id: str) -> None:
    with _TURNS_IN_FLIGHT_LOCK:
        _TURNS_IN_FLIGHT.pop(session_id, None)


def _acquire_agent_slot() -> bool:
    """非阻塞占用全局 Agent 槽位；acquire 阻塞会在 async def 里卡住事件循环。"""
    return _AGENT_TURN_SEMAPHORE.acquire(blocking=False)


def _release_agent_slot() -> None:
    try:
        _AGENT_TURN_SEMAPHORE.release()
    except ValueError:
        logger.debug("[semaphore] agent slot already released", exc_info=True)


def _sse_event(event: dict) -> str:
    """SSE 统一拼帧：`data: <json>\\n\\n`。事件键与前端 client.ts 的分发器一一对应。"""
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


def _notice_stream(text: str, session_id: str):
    """用 SSE 回一条可直接读的提示，避免前端只能弹一个看不懂的报错。"""
    def generator():
        yield _sse_event({'token': text})
        yield _sse_event({'finish': True, 'session_id': session_id, 'record_id': None})
    return StreamingResponse(generator(), media_type="text/event-stream")


def _prepare_answer_payload(
    answer_dict: dict,
    full_parts: list[str],
    image_requested: bool,
    session_id: str,
    pending_rec_id: str | None,
) -> tuple["dict | None", "str | None"]:
    """结构化 answer 的展示前准备（2026-12-03 从 event_generator 逐行搬移，行为不变）。

    返回 (answer_dict, final_answer)：
    - 候选快速路径：落候选锚点 + 预取候选图后返回 (None, None)，不向前端推 answer；
    - 普通卡片：标注 image_requested、必要时沿用同菜旧图、保存菜品资产，返回处理后的
      dict 与用于落库的 JSON 字符串。
    """
    if answer_dict.get("answer_kind") == "candidates":
        candidate_names = [
            str(name).strip()
            for name in (answer_dict.get("candidates") or [])
            if str(name).strip()
        ]
        if candidate_names and pending_rec_id is not None:
            try:
                from storage.sessions import set_message_candidates
                set_message_candidates(
                    session_id,
                    pending_rec_id,
                    candidate_names,
                )
            except Exception:
                logger.debug("[flow] candidate anchor persist failed", exc_info=True)
        # 候选菜名此刻已经确定，趁用户读清单的时间把成品图先做出来。
        # 图片链路（审核+生图）约 26s 且完全串行在文字链路之后，只有把它前移才能
        # 既快又不缩短图片本身；失败不影响本轮——选定轮仍会照原路补图。
        _prefetch_candidate_images(candidate_names)
        # 候选清单已经通过正文 token 流式展示；不能再把 candidates payload 作为
        # answer 推给前端，否则会显示原始 JSON 或触发错误的结构化卡片。
        return None, None
    streamed_text = "".join(full_parts).strip()
    if _prefer_streamed_opening(answer_dict, streamed_text):
        logger.info(
            "[flow] preserved streamed opening: len=%s rec=%s",
            len(streamed_text), pending_rec_id,
        )
    # 只有模型确实产出具体菜品时，推荐阶段才进入图片展示；
    # 普通健康问答即使命中饮食关键词，也不生成空图片槽。
    has_recipes = any(
        isinstance(recipe, dict) and str(recipe.get("name") or "").strip()
        for recipe in (answer_dict.get("recipes") or [])
    )
    answer_dict["image_requested"] = bool(image_requested and has_recipes)
    if answer_dict["image_requested"]:
        # 图片严格走 answer 之后的 image 事件，不能把缓存图或模型图直接塞进
        # 结构化 answer，否则前端会表现为“结构化和图片同出”。
        for recipe in answer_dict.get("recipes") or []:
            if not isinstance(recipe, dict):
                continue
            recipe["image_url"] = None
            recipe["image_ai_generated"] = False
        if answer_dict.get("recipes"):
            answer_dict["image_url"] = None
            answer_dict["image_ai_generated"] = False
    elif has_recipes:
        # 同菜微调轮（「要严格控制」「我妈妈在控糖…」这类对本轮已定菜品的
        # 约束/版本调整）不走配图链路，但会重出一张卡片——如果就这么落库，
        # 用户看到同一道菜的新卡片却把上一张的成品图弄丢了（"重复出卡不出图"）。
        # 这里只做一件事：单菜且与上一张已交付卡片是同一道菜（菜名归一化后
        # 相同）时，就地沿用上一张的图；不改配图开关的既有判定，也不再烧一次
        # 生图/搜图。多菜卡片存在歧义，不在此列。
        _carry_over_same_dish_image(answer_dict, session_id)
    _save_global_dish_assets(answer_dict, session_id)
    # 复用缓存图片（上面那步）时不会启动补图线程，于是 done 分支不会有
    # img_thread 来把 answer_dict 回填进 final_answer。不在这里同步一次，
    # 落库的就是「富化图片之前」的原始包：用户先看到有图的卡片，前端 +1.8s/+6s
    # 同步后图片又消失。
    final_answer = json.dumps(answer_dict, ensure_ascii=False)
    return answer_dict, final_answer


def _sse_answer_events(answer_dict: dict, session_id: str, turn_id: str):
    """推送结构化卡片的 SSE 帧（structuring → answer），返回是否需要启动补图线程。"""
    # 先通知前端"正文说完了，正在整理卡片"，再推整包 JSON
    yield _sse_event({'structuring': True})
    yield _sse_event({'answer': answer_dict})
    # 严格保证卡片先出、图片后补：必须等 answer 已经写入 SSE 后才启动补图线程，
    # 避免图片线程抢跑导致前端看起来“结构化和图片同出”。
    return bool(
        answer_dict.get("image_requested")
        and not _is_image_cancelled(session_id, turn_id)
        and any(not r.get("image_url") for r in (answer_dict.get("recipes") or []))
    )


def _prune_cancel_state_locked(now: float | None = None) -> None:
    """清理过期取消标记，并给异常突发流量加上内存上限。"""
    now = time.monotonic() if now is None else now
    cutoff = now - _CANCELLED_IMAGE_TTL_S
    for state in (_CANCELLED_IMAGE_TURNS, _CANCELLED_IMAGE_KEEP_TEXT):
        for key, created_at in list(state.items()):
            if created_at < cutoff:
                state.pop(key, None)
        if len(state) > _MAX_CANCELLED_IMAGE_KEYS:
            oldest = sorted(state.items(), key=lambda item: item[1])
            for key, _ in oldest[:len(state) - _MAX_CANCELLED_IMAGE_KEYS]:
                state.pop(key, None)


def _prune_turn_records_locked(now: float | None = None) -> None:
    now = time.monotonic() if now is None else now
    cutoff = now - _ACTIVE_TURN_RECORD_TTL_S
    for key, (_, created_at) in list(_ACTIVE_TURN_RECORDS.items()):
        if created_at < cutoff:
            _ACTIVE_TURN_RECORDS.pop(key, None)
    if len(_ACTIVE_TURN_RECORDS) > _MAX_ACTIVE_TURN_RECORDS:
        oldest = sorted(_ACTIVE_TURN_RECORDS.items(), key=lambda item: item[1][1])
        for key, _ in oldest[:len(_ACTIVE_TURN_RECORDS) - _MAX_ACTIVE_TURN_RECORDS]:
            _ACTIVE_TURN_RECORDS.pop(key, None)


def _recipe_image_cache_ttl(url, allow_ai_fallback: bool) -> float:
    """缓存条目有效期：成功用长 TTL，失败用 60 秒负缓存。"""
    if not url:
        return _IMAGE_FAILURE_CACHE_TTL
    return _AI_IMAGE_CACHE_TTL if allow_ai_fallback else _SEARCH_IMAGE_CACHE_TTL


def _prune_recipe_image_cache_locked(now: float) -> None:
    for key, (url, _, cached_at) in list(_RECIPE_IMAGE_CACHE.items()):
        ttl = _recipe_image_cache_ttl(url, key[1])
        if now - cached_at >= ttl:
            _RECIPE_IMAGE_CACHE.pop(key, None)
    if len(_RECIPE_IMAGE_CACHE) > _MAX_RECIPE_IMAGE_CACHE_ENTRIES:
        oldest = sorted(_RECIPE_IMAGE_CACHE.items(), key=lambda item: item[1][2])
        for key, _ in oldest[:len(_RECIPE_IMAGE_CACHE) - _MAX_RECIPE_IMAGE_CACHE_ENTRIES]:
            _RECIPE_IMAGE_CACHE.pop(key, None)


def _find_global_dish_asset(name: str):
    try:
        from storage.dish_assets import find_dish_asset
        return find_dish_asset(name)
    except Exception:
        return None


def _save_global_dish_assets(answer_obj: dict, session_id: str) -> None:
    if not isinstance(answer_obj, dict):
        return
    try:
        from storage.dish_assets import upsert_dish_asset
        for recipe in answer_obj.get("recipes") or []:
            if isinstance(recipe, dict) and str(recipe.get("name") or "").strip():
                upsert_dish_asset(recipe, session_id)
    except Exception:
        logger.debug("[assets] dish asset upsert failed", exc_info=True)


def _carry_over_same_dish_image(answer_obj: dict, session_id: str) -> bool:
    """单菜微调轮沿用上一张卡片的成品图，避免「重复出卡不出图」。

    仅当：本轮只出一道菜、该菜与最近一张已交付卡片是同一道菜（菜名归一化后相同）、
    且那张卡片确实带图时生效。命中后把图片就地写回本轮 answer，并把 image_requested
    置 True，让前端沿用既有的「有图就显示」渲染口径；不会启动补图线程、不额外烧图。
    找不到可复用图时保持原样（本轮仍是普通无图卡片）。
    """
    if not isinstance(answer_obj, dict):
        return False
    recipes = [
        r for r in (answer_obj.get("recipes") or []) if isinstance(r, dict)
    ]
    if len(recipes) != 1:
        return False
    try:
        from storage.sessions import find_recent_recipe_image
        carried = find_recent_recipe_image(session_id, recipes[0].get("name"))
    except Exception:
        return False
    if not carried:
        return False
    recipe = recipes[0]
    recipe["image_url"] = carried["url"]
    recipe["image_ai_generated"] = carried["ai"]
    answer_obj["image_url"] = carried["url"]
    answer_obj["image_ai_generated"] = carried["ai"]
    if carried["note"]:
        recipe["image_note"] = carried["note"]
        answer_obj["image_note"] = carried["note"]
    answer_obj["image_requested"] = True
    logger.info("[image-carry] 同菜微调轮沿用上一张成品图 name=%r", recipe.get("name"))
    return True


def _global_asset_prompt(message: str) -> str:
    """把跨会话资产作为参考资料注入当前请求，不把旧会话结论当成当前结论。"""
    requested_name = _extract_requested_dish(message)
    asset = _find_global_dish_asset(requested_name) if requested_name else None
    if not asset:
        try:
            from storage.dish_assets import find_dish_asset_in_text
            asset = find_dish_asset_in_text(message)
        except Exception:
            asset = None
    if not asset:
        return ""
    recipe = asset.get("recipe") or {}
    image_url = asset.get("image_url") or recipe.get("image_url")
    lines = [
        "【跨对话菜品资产参考】",
        f"系统曾保存过基础菜品「{asset.get('name') or recipe.get('name') or requested_name}」。",
        "这只是基础资料，不能继承来源对话的健康结论；必须根据本次对话的健康状态、口味和场景重新判断。",
    ]
    if image_url:
        lines.append(f"- 已有可复用配图：{image_url}")
    for field, label in (("intro", "基础介绍"), ("seasonings", "调味"), ("steps", "基础步骤")):
        value = recipe.get(field)
        if value:
            lines.append(f"- {label}：{json.dumps(value, ensure_ascii=False) if isinstance(value, (list, dict)) else value}")
    return "\n".join(lines)


def _image_cancel_key(session_id: str, turn_id: str | None = None) -> str:
    return f"{session_id}:{turn_id}" if turn_id else session_id


def _cancel_image_for_turn(
    session_id: str,
    turn_id: str | None = None,
    keep_text: bool = False,
) -> None:
    key = _image_cancel_key(session_id, turn_id)
    now = time.monotonic()
    with _CANCELLED_IMAGE_LOCK:
        _CANCELLED_IMAGE_TURNS[key] = now
        if keep_text:
            _CANCELLED_IMAGE_KEEP_TEXT[key] = now
        else:
            _CANCELLED_IMAGE_KEEP_TEXT.pop(key, None)
        _prune_cancel_state_locked(now)


def _clear_image_cancel(session_id: str, turn_id: str | None = None) -> None:
    key = _image_cancel_key(session_id, turn_id)
    with _CANCELLED_IMAGE_LOCK:
        _CANCELLED_IMAGE_TURNS.pop(key, None)
        _CANCELLED_IMAGE_KEEP_TEXT.pop(key, None)


def _clear_image_cancel_after_thread(session_id: str, turn_id: str | None, image_thread) -> None:
    """后台补图线程结束后再清理取消标记，避免取消与回写竞态。"""
    if image_thread is None or not image_thread.is_alive():
        _clear_image_cancel(session_id, turn_id)
        _forget_turn_record(session_id, turn_id)
        return

    def wait_and_clear():
        try:
            image_thread.join()
        finally:
            _clear_image_cancel(session_id, turn_id)
            _forget_turn_record(session_id, turn_id)

    threading.Thread(target=wait_and_clear, daemon=True).start()


def _clear_stale_image_cancel_for_new_turn(session_id: str, turn_id: str | None = None) -> None:
    """新一轮开始前清掉上一轮遗留的取消标记。

    兼容旧客户端不传 turn_id 的情况：同时移除会话级旧标记，避免它
    永久影响同一会话后续请求。
    """
    prefix = f"{session_id}:"
    with _CANCELLED_IMAGE_LOCK:
        for key in [
            key for key in _CANCELLED_IMAGE_TURNS
            if key == session_id or key.startswith(prefix)
        ]:
            _CANCELLED_IMAGE_TURNS.pop(key, None)
        _prune_cancel_state_locked()
        for key in [
            key for key in _CANCELLED_IMAGE_KEEP_TEXT
            if key == session_id or key.startswith(prefix)
        ]:
            _CANCELLED_IMAGE_KEEP_TEXT.pop(key, None)


def _is_image_cancelled(session_id: str, turn_id: str | None = None) -> bool:
    with _CANCELLED_IMAGE_LOCK:
        _prune_cancel_state_locked()
        return (
            _image_cancel_key(session_id, turn_id) in _CANCELLED_IMAGE_TURNS
            or session_id in _CANCELLED_IMAGE_TURNS
        )


def _should_keep_text_on_cancel(session_id: str, turn_id: str | None = None) -> bool:
    with _CANCELLED_IMAGE_LOCK:
        _prune_cancel_state_locked()
        return (
            _image_cancel_key(session_id, turn_id) in _CANCELLED_IMAGE_KEEP_TEXT
            or session_id in _CANCELLED_IMAGE_KEEP_TEXT
        )


def _active_turn_key(session_id: str, turn_id: str | None) -> str | None:
    return f"{session_id}:{turn_id}" if turn_id else None


def _remember_turn_record(session_id: str, turn_id: str | None, record_id: int | None) -> None:
    key = _active_turn_key(session_id, turn_id)
    if key and record_id is not None:
        now = time.monotonic()
        with _ACTIVE_TURN_RECORDS_LOCK:
            _ACTIVE_TURN_RECORDS[key] = (record_id, now)
            _prune_turn_records_locked(now)


def _get_turn_record(session_id: str, turn_id: str | None) -> int | None:
    key = _active_turn_key(session_id, turn_id)
    if not key:
        return None
    with _ACTIVE_TURN_RECORDS_LOCK:
        _prune_turn_records_locked()
        record = _ACTIVE_TURN_RECORDS.get(key)
        if isinstance(record, tuple):
            return record[0]
        return record


def _forget_turn_record(session_id: str, turn_id: str | None) -> None:
    key = _active_turn_key(session_id, turn_id)
    if key:
        with _ACTIVE_TURN_RECORDS_LOCK:
            _ACTIVE_TURN_RECORDS.pop(key, None)


def _apply_mode_prompt(message: str, mode: str) -> str:
    """保留旧参数兼容；当前统一交给自然语言分流。"""
    return message

def _find_recipe_image_cached(recipe_name: str, allow_ai_fallback: bool, refresh: bool = False):
    """调用层图片缓存：不改 agent_tools，也避免同菜反复搜图/生图。

    refresh=True（换图）：读侧写侧两层缓存全绕开，只走重新生成——本缓存的
    7 天 TTL、dish_image_cache.json 的「命中秒出」、以及搜图对同一菜名的确定性，
    三条都会原样返回原来那张，用户点了「换一张图」却什么都没变。

    失败结果会写成 **60 秒负缓存**（见 `_IMAGE_FAILURE_CACHE_TTL`）：既挡住
    并发重试把外部额度打爆，又不会把一次网络抖动钉成一周内「这道菜没有图」。
    成功结果按正常 TTL（搜图 6 小时 / AI 生图 7 天）缓存。
    """
    name = str(recipe_name or "").strip()
    if not name:
        return None, "none"
    key = (name.lower(), bool(allow_ai_fallback))
    now = time.time()
    if refresh:
        from services.image_gen import generate_dish_image
        image_url = generate_dish_image(name, skip_cache=True)
        if not image_url:
            return None, "none"
        with _RECIPE_IMAGE_CACHE_LOCK:
            _RECIPE_IMAGE_CACHE[key] = (image_url, "ai", now)
            _prune_recipe_image_cache_locked(now)
        return image_url, "ai"
    with _RECIPE_IMAGE_CACHE_LOCK:
        _prune_recipe_image_cache_locked(now)
        cached = _RECIPE_IMAGE_CACHE.get(key)
        if cached and now - cached[2] < _recipe_image_cache_ttl(cached[0], key[1]):
            return cached[0], cached[1]
    image_url, source = find_recipe_image(name, allow_ai_fallback=allow_ai_fallback)
    with _RECIPE_IMAGE_CACHE_LOCK:
        _RECIPE_IMAGE_CACHE[key] = (image_url, source, now)
        _prune_recipe_image_cache_locked(now)
    return image_url, source


# 候选轮图片预热：候选菜名 -> 正在进行中的标记。同一进程内去重，避免同一道菜
# 被并发预热两次（同一菜名并发搜图/生图既浪费外部额度，也是重复扣费）。
_PREFETCH_LOCK = threading.Lock()
_PREFETCH_INFLIGHT = set()
# 并发闸门：实测候选菜齐发（8 路）时通义万相会排队到 20s 生成超时而放弃，
# 白烧外部额度还拿不到图。限 2 路既能并行又不至于把生图端打爆。
_PREFETCH_GATE = threading.BoundedSemaphore(2)


def _prefetch_candidate_images(names) -> None:
    """候选轮预热候选菜的成品图，让用户「回序号选定」那一刻图已经在缓存里。

    背景（实测）：图片链路——视觉审核 + 生图——单独约 26s，且是在结构化 answer
    之后才启动、与文字链路完全串行，用户等的是两段之和。而候选轮结束时后端已经
    拿到全部候选菜名，用户在候选清单上停留的时间通常足够把图做完，于是把这段
    外部耗时前移，而不是缩短它（外部 API 耗时本身压不动）。

    刻意复用选定轮同一个 ``_find_recipe_image_cached``：写进同一层缓存，选定轮
    直接命中；不改动任何既有判定（配图开关、卡片与图片的先后顺序都不变）。预热
    只做「填缓存」这一件事，任何失败都只记日志——选定轮仍会照原路补图，因此本
    函数不可能让本轮变差。
    """
    try:
        pending = [str(name or "").strip() for name in (names or [])]
    except Exception:
        return
    for name in pending:
        if not name:
            continue
        with _PREFETCH_LOCK:
            if name in _PREFETCH_INFLIGHT:
                continue
            _PREFETCH_INFLIGHT.add(name)

        def _one(dish_name: str = name) -> None:
            try:
                with _PREFETCH_GATE:
                    image_url, _source = _find_recipe_image_cached(
                        dish_name, allow_ai_fallback=True
                    )
                # 失败结果在缓存里是 60 秒负缓存（_IMAGE_FAILURE_CACHE_TTL）。
                # 预热遇到失败时顺手清掉它，让用户在候选清单上停留的时间
                # （通常几十秒）就能触发选定轮重试一次，而不必空等负缓存过期。
                # 不清也无妨：最坏就是选定轮沿用这 60 秒的失败结论。
                if not image_url:
                    with _RECIPE_IMAGE_CACHE_LOCK:
                        _RECIPE_IMAGE_CACHE.pop((dish_name.lower(), True), None)
            except Exception as exc:
                logger.warning("[image-prefetch] %r 预热失败: %r", dish_name, exc)
            finally:
                with _PREFETCH_LOCK:
                    _PREFETCH_INFLIGHT.discard(dish_name)

        threading.Thread(
            target=_one,
            name="image-prefetch",
            daemon=True,
        ).start()


def _prefer_streamed_opening(answer: dict, streamed_text: str) -> bool:
    """把已完整展示给用户的正文补进结构化答案，避免后续图片线程落库时覆盖讲解。

    只处理可确认的结构化兜底：opening 为空、等于已知短句，或流式正文明显更长。
    正常且完整的结构化 opening 保持原样，不改变文字生成链路。
    """
    if not isinstance(answer, dict):
        return False
    # agent/graph.py 在为「本轮选定目标」校准过 opening 时会下发 opening_authoritative，
    # 其契约原文就是「不得被旧流式正文覆盖」。前端 answerMerge.ts 已按该标志拒绝覆盖，
    # 服务端这里若仍用更长的流式正文改写，会在落库前把校准静默撤销，而标志仍为 True
    # ⇒ 前端又拒绝改回，用户看到的是被撤销的版本且无法自愈。
    if answer.get("opening_authoritative"):
        return False
    streamed = str(streamed_text or "").strip()
    if not streamed:
        return False
    opening = str(answer.get("opening") or "").strip()
    should_replace = (
        not opening
        or opening in _KNOWN_SHORT_OPENING_FALLBACKS
        or any(opening.startswith(prefix) for prefix in _KNOWN_SHORT_OPENING_PREFIXES)
        or len(streamed) > len(opening) + _STREAMED_OPENING_REPLACE_THRESHOLD
    )
    if should_replace:
        answer["opening"] = streamed
    return should_replace


def _accumulate_streamed_text(parts: list[str], kind: str, payload) -> bool:
    """累积本轮可见正文；reset 只丢弃上一版重生成内容。

    护栏 retry 会让同一轮出现两版正文。reset 到达时服务端必须和前端一起清空，
    否则最终 opening 会把违规的第一版与有效的第二版首尾拼接。
    """
    if kind == "reset":
        parts.clear()
        return False
    if kind != "token" or not isinstance(payload, str):
        return False
    parts.append(payload)
    return True


def _is_pure_execute_plan_request(message: str) -> bool:
    """严格确认句才可复用上一轮成品，附加审计/份量等新请求必须走 Agent。"""
    text = str(message or "").strip()
    if not is_execute_plan_request(text):
        return False
    for phrase in ("就按这个方案执行", "按照这个方案执行", "按这个方案执行"):
        if phrase in text:
            remainder = text.replace(phrase, "", 1)
            break
    else:
        return False
    remainder = re.sub(r"[\s，。！？、,.!?;；：:\"'“”‘’（）()]+", "", remainder)
    return remainder in ("", "吧", "了", "吧了")



def _reusable_confirmation_answer(session_id: str, message: str) -> dict | None:
    """确认上一道已有配图的菜时，直接复用原答案，避免重新命名和换图。

    只有上一轮确实已经有图才走这个短路；没有图时仍交给原有确认流程补图，
    这样不会改变首次确认菜品的行为。
    """
    if is_execute_plan_request(message) and not _is_pure_execute_plan_request(message):
        return None
    # 口味/口感/版本差异意味着用户要的已经不是上一张成品卡。
    # 这里必须放弃复用，让后续 Agent 链路重新生成调整后的方案。
    if _is_taste_adjustment_request(message):
        return None
    try:
        from storage.sessions import find_recent_recipe_for_image

        requested_name = _extract_requested_dish(message)
        if requested_name:
            target = find_recent_recipe_for_image(session_id, requested_name)
        else:
            target = find_recent_recipe_for_image(session_id, None)
        if not target:
            return None

        answer = target.get("answer")
        if not isinstance(answer, dict):
            return None
        recipes = answer.get("recipes") or []
        recipe_index = int(target.get("recipe_index") or 0)
        if recipe_index < 0 or recipe_index >= len(recipes):
            return None
        recipe = recipes[recipe_index]
        if not isinstance(recipe, dict):
            return None

        image_url = recipe.get("image_url")
        if not image_url and recipe_index == 0:
            image_url = answer.get("image_url")
        if not image_url:
            return None

        # 通过 JSON 深拷贝，避免修改会话读取结果中的嵌套对象。
        reused = json.loads(json.dumps(answer, ensure_ascii=False))
        reused["opening"] = (
            f"好，就按「{target['dish_name']}」来。我沿用上一轮的方案和配图，"
            "下面给你最终做法。"
        )
        reused["image_requested"] = True
        reused_recipe = (reused.get("recipes") or [])[recipe_index]
        reused_recipe["image_url"] = image_url
        reused_recipe["image_ai_generated"] = bool(
            recipe.get("image_ai_generated")
            or (answer.get("image_ai_generated") if recipe_index == 0 else False)
        )
        if recipe_index == 0:
            reused["image_url"] = image_url
            reused["image_ai_generated"] = reused_recipe["image_ai_generated"]
            reused["image_note"] = (
                reused_recipe.get("image_note")
                or answer.get("image_note")
                or reused.get("image_note")
                or ""
            )
        return reused
    except Exception:
        return None

def _classify_turn_intent(message: str) -> str:
    text = str(message or "").strip()
    return _classify_turn_intent_shared(
        text,
        is_specific_dish=is_specific_dish_request(text),
        execute_plan=is_execute_plan_request(text),
        allow_ordinal_confirmation=True,
    )


def _home_service_redirect_text() -> str:
    """说明上门私厨的能力边界，并把用户转到当前可用的饮食功能。"""
    return (
        "我理解你是想让别人直接帮你做好这顿饭。\n\n"
        "目前小膳管家还没有真实的私厨上门预约、派单、支付或上门履约功能，"
        "所以现在不能直接替你安排厨师上门，也不会假装已经进入预约流程。\n\n"
        "但我可以马上帮你换一种方式解决：\n\n"
        "1. 在家自己做：根据你的食材、口味和健康情况，给你一道能直接照做的菜谱。\n"
        "2. 推荐附近餐馆：结合位置、预算和健康要求，帮你筛选适合到店吃的餐馆和菜品。\n"
        "3. 帮你选外卖/看菜单：分析菜单里的高盐、高油、腌制品和不适合你的做法。\n"
        "4. 了解未来私厨服务：介绍以后选择私厨时需要确认的资质、价格、卫生和服务范围。\n\n"
        "你直接回复“1、2、3 或 4”，我就按对应方式继续。"
    )


def _is_recipe_selection_request(message: str) -> bool:
    """（历史判定，保留兼容）已不再作为配图门：配图只看「是否已选定一道菜」。"""
    text = str(message or "").strip()
    if any(marker in text for marker in ("帮我做", "做道", "做个", "做一份", "来道", "来个", "菜品", "菜谱", "食谱")):
        return True
    if any(marker in text for marker in ("推荐", "想吃")):
        return any(char in text for char in ("鸡", "鱼", "肉", "蛋", "虾", "豆腐", "面", "饭", "菜", "汤", "粥", "粉"))
    return False


def _resolve_picked_candidate(session_id: str, message: str) -> str | None:
    """把「就第2个」解析成候选清单里的具体菜名（没有候选锚点/越界时返回 None）。

    路由层只拿得到消息字符串，拿不到对话上下文，所以序号锚点从会话记录里的候选字段读；
    Agent 层读的是 checkpoint 里的同一份候选 payload，两层指向同一个锚点。
    """
    index = parse_candidate_index(message)
    try:
        from storage.sessions import find_recent_candidates

        recent = find_recent_candidates(session_id)
    except Exception:
        return None
    if not recent:
        return None
    # 候选列表场景下，手机端常直接发送按钮值「1」「2」「3」。
    # 裸数字不能放进通用解析器，否则会把「3个人」「5克盐」误判成选菜；
    # 这里只在已确认存在候选锚点时收窄放行。
    if not index:
        raw = str(message or "").strip()
        if raw.isdigit() and 1 <= int(raw) <= 99:
            index = int(raw)
    if not index:
        return None
    names = recent.get("candidates") or []
    if index > len(names):
        return None
    return names[index - 1]


def _count_reasoned_candidate_lines(text) -> int:
    """数正文里有几行是「序号. 菜名 —— 理由」形态的候选行。

    与 `agent_graph._extract_candidate_names` 同源、但更严，用来在**没有历史快照**
    时区分「这轮是候选清单」和「这轮是卡片（正文是带编号步骤的菜谱）」。

    判别依据（实测三组真实样本都成立）：
      - 候选行：`2. 青椒炒鸡丝 —— 鸡胸肉低脂，青椒切细丝…`，菜名是**纯菜名**；
      - 步骤行：`2. **上浆（决定嫩不嫩）**：鸡丝 + 半个蛋清 + 5ml料酒…`，
        菜名位置是**加粗的做法动作短语**（`**切丝**` / `**番茄去皮**`）。

    注意：不能靠「理由里含数字+单位」判步骤 —— 候选理由里也常写
    `—— 高蛋白低脂，10分钟出锅`、`—— 清淡好消化，5分钟`。真正的分水岭是
    **菜名位置是不是做法动作**（加粗包裹 + 动词开头），候选菜名永远是食材名词。
    """
    from agent.graph import _extract_candidate_names

    return len(_extract_candidate_names(text))


def _register_candidate_anchor(session_id: str, record_id, message: str, answer: str) -> bool:
    """泛推荐正文落库后补登记候选锚点（结构事件偶发缺失时的确定性兜底）。

    只认本轮确实是泛推荐，并复用 Agent 层同一套候选解析与过敏原过滤；
    普通菜谱的编号步骤不会被登记成候选。任何异常都静默返回 False，
    不能影响正常聊天落库。

    ⚠️ 只靠 `_is_candidate_turn([单条消息])` 不够 —— 它看不到历史，会误判（实测 T2 复现）：
    用户说「选第 2 个，但不要放青椒，改成两人份」时，正文是一份带编号步骤的菜谱，
    `_extract_candidate_names` 会把「切丝 / 上浆 / 番茄去皮 / 炒番茄」当成候选菜名登记；
    而单消息快照判不出「选第 2 个」的序号意图（那需要 has_prior_candidates），
    只靠「青椒」这个食材词就放行了 → 卡片轮的步骤名污染候选锚点。

    两道额外闸门：
      1. **正文形态**：候选行必须「序号. 短菜名 + 散文式理由」，菜谱步骤行不带这种形态；
      2. **卡片轮排除**：上一轮已经出了卡片时，本轮是围绕卡片的确认/追问，
         绝不能再登记候选（与 agent_graph 的 `_has_delivered_card` 同口径）。
    """
    if not session_id or not record_id or not str(answer or "").strip():
        return False
    try:
        from langchain_core.messages import HumanMessage
        from agent.graph import (
            _extract_candidate_names,
            _filter_candidate_names,
            _is_candidate_turn,
        )
        from storage.sessions import set_message_candidates

        if not _is_candidate_turn([HumanMessage(content=str(message or ""))]):
            return False
        # 闸门 2：上一轮已经交付卡片 → 本轮不是候选轮（纯文本形态无法分辨的必须靠这里）。
        if _prev_record_has_card(session_id, record_id):
            return False
        # 闸门 1：正文必须真的长成候选清单的样子。
        if _count_reasoned_candidate_lines(answer) < 2:
            return False
        names = _filter_candidate_names(_extract_candidate_names(answer))
        if len(names) < 2:
            return False
        return bool(set_message_candidates(session_id, record_id, names))
    except Exception:
        return False


def _prev_record_has_card(session_id: str, record_id) -> bool:
    """同一会话里，`record_id` 之前最近一条记录是否带图片/卡片（即已经交付了菜谱）。

    只看「有没有图」这一个信号：候选轮一定不配图（产品形态决定），
    卡片轮一定有图槽（即使补图失败，`image_url` 字段也被写过）。
    这样能确定性区分「上一轮是候选清单」和「上一轮是卡片」。
    """
    try:
        from storage.sessions import _read_session
        data = _read_session(session_id)
        if not isinstance(data, dict):
            return False
        target = str(record_id)
        prev = None
        for item in data.get("messages") or []:
            if str(item.get("id")) == target:
                break
            prev = item
        if not prev:
            return False
        # 卡片轮的判据：正文里出现做法段落（食材/做法标题），或该轮挂过图。
        text = str(prev.get("answer") or "")
        if str(prev.get("image_url") or "") not in ("", "None", "null"):
            return True
        # 真实卡片有两种落库形态：结构化 JSON（recipes 非空）或 Markdown 正文。
        # 实测 Markdown 卡片的标题是 `**做法**` / `**食材（2-3人份）**`，旧判据的
        # `**【做法】**` 永远匹配不上 —— 于是这张闸门对「无图卡片」形同虚设。
        try:
            answer_json = json.loads(text)
        except Exception:
            answer_json = None
        if isinstance(answer_json, dict) and answer_json.get("recipes"):
            return True
        return (
            ("**做法**" in text)
            or ("**食材" in text)
            or ("**【做法】**" in text)
            or ("## " in text and "食材" in text)
        )
    except Exception:
        return False


def _should_enable_image_pipeline(message: str, want_image: str | None) -> bool:
    """配图只在具体菜品已确定后开启，泛推荐和换一道先走候选清单。"""
    if is_non_recipe_information_request(message):
        return False
    specific = is_specific_dish_request(message)
    if _wants_image(message, want_image) and not _is_image_revision_request(message, want_image):
        # 点名菜要图 → 直接开；「要图片的」这类不带其他诉求的**纯配图请求**也开：
        # 它承接的就是上一轮已经给出的那道菜，此前被判成「没点名菜」而落回通用
        # 链路，模型于是端出一道没有图的成品卡（实测 user_cd56c7d003 第 2 轮）。
        # 泛推荐/换菜会剩下实质内容，不满足纯配图判据，仍按基线先出候选清单。
        return specific or _is_pure_image_request(message, want_image)
    intent = _classify_turn_intent(message)
    return intent == "confirm_one" or (intent == "change_one" and specific) or (
        intent == "recommend" and specific
    )

def _has_delivered_recipe_for_image(session_id: str) -> bool:
    """本会话是否已有可补图的结构化菜谱（候选清单不算）。

    用于口味/口感调整轮：Agent 会按新口味重新生成方案，但配图链路必须保持开启。
    否则结构化答案会按 `image_requested=False` 清空图片字段，前端卡片在第二次
    调整同一道菜时直接丢图（实测 user_147767ddb1 第 3 轮「想要更辣一点」）。
    """
    try:
        from storage.sessions import find_recent_recipe_for_image

        return bool(find_recent_recipe_for_image(session_id, None))
    except Exception:
        return False


def _should_enable_image_pipeline_for_turn(
    session_id: str,
    message: str,
    want_image: str | None,
    picked_candidate: str | None,
) -> bool:
    """单轮配图开关：常规判据 + 候选选定 + 口味调整续轮。"""
    if _should_enable_image_pipeline(message, want_image) or picked_candidate:
        return True
    if _has_explicit_recipe_change_target(message):
        return True
    # 口味/口感调整轮：仍由 Agent 重新生成方案，但保持配图开关，避免同一道菜
    # 第二次调整时结构化答案清空图片、前端卡片丢图。只在已交付过菜谱时开启，
    # 纯候选清单轮和健康/安全轮不受影响。
    return (
        not is_non_recipe_information_request(message)
        and _is_taste_adjustment_request(message)
        and _has_delivered_recipe_for_image(session_id)
    )

def _missing_recent_image_text() -> str:
    """纯换图动作找不到历史菜谱时，如实说明，不能把动作词当菜名生图。"""
    return "上一轮没有可换图的菜谱。你可以先让我推荐一道菜，或者直接说“来张红烧肉的图”。"


def _looks_like_control_json(text: str) -> bool:
    """防止结构化 JSON/控制信令被当作正文 token 外露。"""
    raw = str(text or "").strip()
    if not raw:
        return False
    if not ((raw.startswith("{") and raw.endswith("}")) or (raw.startswith("[") and raw.endswith("]"))):
        return False
    try:
        data = json.loads(raw)
    except Exception:
        return False
    if isinstance(data, dict):
        return any(key in data for key in ("recipes", "image_url", "image_requested", "health_lights", "guardrails", "token", "answer", "stage"))
    return isinstance(data, list)


def _ask_which_dish_image_text() -> str:
    """要图但没锁定菜品时的追问文案（不假装有图，也不凭空造一张卡片）。"""
    return (
        "你想看哪一道菜的图？\n\n"
        "直接告诉我菜名就行，比如「看看红烧肉的图」；"
        "也可以先让我按你手上的食材推荐几道，你选定后我再把成品图和完整做法一起给你。"
    )

def _standalone_image_answer(
    dish_name: str,
    image_url: str | None,
    image_ai: bool,
    note: str,
    recipe_base: dict | None = None,
    opening: str | None = None,
):
    base = recipe_base if isinstance(recipe_base, dict) else {}
    recipe = {
        "name": dish_name,
        "intro": str(base.get("intro") or note or ""),
        "difficulty": base.get("difficulty") or 1,
        "nutrition": base.get("nutrition") or 3,
        "seasonings": base.get("seasonings") or [],
        "steps": base.get("steps") or [],
        "image_url": image_url,
        "image_ai_generated": bool(image_ai),
        "image_note": note,
    }
    return {
        "opening": opening or (f"已为「{dish_name}」补上配图。" if image_url else f"暂时没能为「{dish_name}」生成可靠配图。"),
        "recipes": [recipe],
        "image_url": image_url,
        "image_ai_generated": bool(image_ai),
        "image_requested": True,
        "image_note": note,
    }


def _strip_answer_images_for_cancel(answer: str) -> str:
    try:
        data = json.loads(answer)
    except Exception:
        return answer
    if not isinstance(data, dict):
        return answer
    data["image_requested"] = False
    data["image_url"] = None
    data["image_ai_generated"] = False
    data["image_note"] = ""
    for recipe in data.get("recipes") or []:
        if not isinstance(recipe, dict):
            continue
        recipe["image_url"] = None
        recipe["image_ai_generated"] = False
        recipe["image_note"] = ""
    return json.dumps(data, ensure_ascii=False)



async def _handle_image(image: UploadFile | None, image_url: str | None):
    """统一处理图片上传：返回 (save_img_name, save_img_type, save_img_url)。
    优先用前端已传的 OSS URL（重新生成时不重复上传），否则把上传文件存到 OSS。"""
    save_img_name = None
    save_img_type = None
    save_img_url = image_url
    if image_url:
        pass  # 前端已提供 OSS URL，视觉模型直接读公网地址
    elif image is not None:
        # 体积 + 真实格式双重校验：declared content_type 不可信，且 read() 会吃满内存。
        file_bytes, real_mime = await validate_image_upload(image, ALLOWED_MIME)
        save_img_name = image.filename
        save_img_type = real_mime
        # 压缩（Pillow CPU 密集 100~200ms）+ OSS 网络上传都是同步阻塞，
        # 必须在 async def 里丢线程池，否则整个事件循环被卡住。
        save_img_url = await asyncio.to_thread(
            image_bytes_to_oss_url, file_bytes, real_mime
        )
    return save_img_name, save_img_type, save_img_url


def _save_record(session_id, message, answer, save_img_name, save_img_type, save_img_url):
    """每轮问答自动落库：前端刷新/重进都能从后端恢复历史。流式共用。"""
    now_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return append_message(
        sid=session_id,
        user_text=message,
        answer=answer,
        time=now_time,
        image_name=save_img_name,
        image_type=save_img_type,
        image_url=save_img_url,
    )


@router.get("/")
def health():
    return {"code": 200, "messages": "服务正常", "data": None}


@router.post("/chat/cancel-image")
async def cancel_image_decision(
    session_id: str = Form(...),
    turn_id: str | None = Form(None),
    keep_text: bool = Form(False),
):
    validate_sid(session_id)
    _cancel_image_for_turn(session_id, turn_id, keep_text=keep_text)
    record_id = _get_turn_record(session_id, turn_id)
    if record_id is not None:
        try:
            if keep_text:
                from storage.sessions import mark_message_image_cancelled
                mark_message_image_cancelled(session_id, record_id)
            else:
                from storage.sessions import mark_message_cancelled
                mark_message_cancelled(session_id, record_id)
        except Exception:
            logger.debug("[cancel-image] message marking failed", exc_info=True)
    message = "已取消本轮回答" if not keep_text else "已取消配图，保留文字"
    return {
        "code": 200,
        "messages": message,
        "data": {
            "session_id": session_id,
            "turn_id": turn_id,
            "record_id": record_id,
            "keep_text": keep_text,
        },
    }


def _parse_members(raw: str | None) -> list[str]:
    """解析前端带来的「本餐用餐人」（2026-10-15）。

    传输形态 = **JSON 数组字符串**（`["小美","我"]`），**不用逗号分隔**——名字里
    完全可能有逗号，那是会静默切错人的。规则：

      · 空 / 非字符串 / 解析失败 / 不是数组 → `[]`
        （**不抛异常**：用餐人是个可选增强，解析不了不该把整轮对话带崩）；
      · 数组里只取非空字符串，去空白、去重、保序；
      · 返回 `[]` 的语义是"这一顿没登记用餐人"，不是"没归属"——未归属由落库
        那一层按"既没有 members 也没有 member"判定。
    """
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        parsed = json.loads(raw)
    except Exception:
        return []
    if not isinstance(parsed, list):
        return []
    out: list[str] = []
    for item in parsed:
        if not isinstance(item, str):
            continue
        name = item.strip()
        if name and name not in out:
            out.append(name)
    return out


@router.post("/chat")
async def chat(
    session_id: str = Form(...),
    message: str = Form(...),
    image: UploadFile | None = File(None),
    image_url: str | None = Form(None),
    mode: str = Form("home"),
    want_image: str | None = Form(None),
    location_context: str | None = Form(None),
    turn_id: str | None = Form(None),
    target_record_id: int | None = Form(None),
    target_recipe_index: int | None = Form(None),
    target_dish_name: str | None = Form(None),
    members: str | None = Form(None),
    # 拍照识别、且用户已在输入框确认过的结构化食材清单（2026-10-22）。
    # 形如 [{"name":"番茄","quantity":"2个"}]。不传 = 老行为，不报错。
    ingredients: str | None = Form(None),
):
    """统一聊天入口：仅流式分支。
    - SSE 逐事件推：正文 token -> 打字机；'structuring' -> 卡片占位动画；'answer' -> 整包 ChefAnswer JSON 渲染卡片
    - 全程走同一张 LangGraph + structure_answer 结构化节点
    """
    # sid 会被拼进 sessions/{sid}.json，非法值必须在开流之前就拒绝：
    # 一旦进入 StreamingResponse 的生成器再抛，响应头已发出，400 变不回去。
    validate_sid(session_id)
    if not message.strip() and image is None and not image_url:
        raise HTTPException(status_code=400, detail="请至少输入文字、上传图片或提供图片 URL")

    # 取消标记只属于上一轮图片任务，不能跨轮污染新的对话。
    _clear_stale_image_cancel_for_new_turn(session_id, turn_id)

    try:
        save_img_name, save_img_type, save_img_url = await _handle_image(image, image_url)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"图片处理失败：{exc}") from exc

    # 同会话串行：建 pending 记录之前就挡掉，避免并发轮次互相覆盖落库结果。
    busy_reason = _try_begin_turn(session_id)
    if busy_reason:
        return _notice_stream(busy_reason, session_id)

    turn_intent = _classify_turn_intent(message)
    picked_candidate = _resolve_picked_candidate(session_id, message)
    if picked_candidate:
        turn_intent = "confirm_one"
    image_requested = _should_enable_image_pipeline_for_turn(
        session_id, message, want_image, picked_candidate
    )
    effective_message = f"【配图开关：开启】\n{message}" if image_requested else message
    if picked_candidate:
        effective_message = (
            f"【已选定候选：{picked_candidate}】\n"
            f"（用户用序号选定了上一轮候选清单里的这一道，本轮必须围绕它展开，"
            f"不得改名、不得替换成别的菜。）\n\n{effective_message}"
        )
    asset_prompt = _global_asset_prompt(message)
    if asset_prompt:
        effective_message = f"{asset_prompt}\n\n{effective_message}"
    memory_candidate_ids: list[str] = []
    try:
        # 先提取为本轮 pending 约束，确保当前回答立即遵守；只有回答成功后才会
        # 在 finish 后由前端展示确认提示，失败轮次会在持久化兜底中清理。
        from api.routes.preferences_route import _migrate, _read_family
        from storage.memory_candidates import extract_candidates, remember_candidates

        family = _read_family() or _migrate({})
        candidates = extract_candidates(
            message,
            family.get("members") or [],
            session_id=session_id,
            active_member_id=str(family.get("active_id") or ""),
        )
        remember_candidates(candidates)
        memory_candidate_ids = [str(item.get("id") or "") for item in candidates]
    except Exception:
        logger.debug("[flow] memory candidate extraction failed", exc_info=True)
    # 食材清单：解析失败或条目缺 name 就整批丢弃，退回靠自然语言读食材——
    # 不让一条坏数据把整轮对话打掉（2026-10-22）。
    ingredient_items = None
    if ingredients:
        try:
            parsed_items = json.loads(ingredients)
            if isinstance(parsed_items, list):
                ingredient_items = [
                    it
                    for it in parsed_items
                    if isinstance(it, dict) and str(it.get("name") or "").strip()
                ] or None
        except Exception:
            ingredient_items = None

    human_message = build_human_message(
        _apply_mode_prompt(effective_message, mode),
        save_img_url,
        location_context,
        session_id,
        ingredient_items,
    )
    config = {"configurable": {"thread_id": session_id}}

    # 入口先落用户消息（answer=__pending__）：客户端随时断开，用户的话必须已经在库里，
    # 否则前端 syncActiveSession 拉后端真相时会把用户消息『撤走』。
    # 完成态由 run_agent 线程 finally / generator finally 双路径幂等更新。
    _PENDING = "__pending__"
    pending_rec_id = None
    try:
        from storage.sessions import append_message as _append, update_message_answer as _update_answer
        pending_rec_id = _append(session_id, message, _PENDING, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), save_img_name, save_img_type, save_img_url)
        _remember_turn_record(session_id, turn_id, pending_rec_id)
    except Exception:
        pending_rec_id = None

    if turn_intent == "home_service":
        def home_service_generator():
            answer = _home_service_redirect_text()
            try:
                if pending_rec_id is not None:
                    _update_answer(
                        session_id,
                        pending_rec_id,
                        answer,
                        save_img_name,
                        save_img_type,
                        save_img_url,
                    )
            except Exception:
                logger.debug("[home-service] answer update failed", exc_info=True)
            try:
                yield _sse_event({'token': answer})
                yield _sse_event({'finish': True, 'session_id': session_id, 'record_id': pending_rec_id})
            finally:
                _clear_image_cancel(session_id, turn_id)
                _forget_turn_record(session_id, turn_id)
                _end_turn(session_id)

        return StreamingResponse(
            home_service_generator(),
            media_type="text/event-stream",
        )

    standalone_image_request = _is_standalone_image_request(message, want_image)
    # 「只要图」才配走配图链路（2026-10-19 补闸）：配图链路出的是图卡（steps=[]，
    # 开口只说"补上配图"），而带做法/方案诉求的句子要的是**全做法卡片＋图**——
    # 正常单卡链路本来就出那个（实测「我想吃椰子鸡汤，直接给做法」= 全卡 + 补图线程）。
    # E4 那条"要图是硬意图"防的是**被候选清单劫持**，不是防全卡：句子没被劫持
    # 风险时（点名菜本就走单卡）就该让正常链路接。
    if (
        not standalone_image_request
        and _wants_image(message, want_image)
        and not _is_recipe_change_request(message)
        and not asks_for_recipe_content(message)
    ):
        try:
            from storage.sessions import find_recent_recipe_for_image

            requested_dish = _extract_requested_dish(message)
            if _names_dish_for_image(message) and not picked_candidate:
                # ⚠️ 用户**点名了一道菜**并要图 → 直接走配图链路。
                # 旧实现只在「历史里能找到这道菜」时才开配图（`find_recent_recipe_for_image`
                # 命中才置位），于是点名一道没听过的菜 + 要图时落回常规 Agent 链路 ——
                # 而常规链路里 `agent_graph._is_candidate_turn` 判定为 True（E4 实测），
                # 反手甩出一份候选清单，用户明确要的成品图一张没出。
                # 要图是硬意图，优先于「泛推荐先出候选」的产品形态。
                # 序号选定（「就第2个」）除外：那是在候选清单里挑，交给候选链路。
                standalone_image_request = True
            elif find_recent_recipe_for_image(session_id, requested_dish or None) or find_recent_recipe_for_image(session_id, None):
                standalone_image_request = True
        except Exception:
            logger.debug("[flow] standalone-image intent detection failed", exc_info=True)

    # 确认已有图片的上一轮方案时，复用原答案，不再重新跑 Agent/搜图/生图。
    # 明确“换图/重新生成”等请求不会进入这里。
    # 「就第2个」这类候选选定不走复用短路：复用是拿最近一张带图卡片，
    # 而用户要的是刚列出的候选里第 N 道，复用会给出完全不相关的一道旧菜。
    reused_confirmation = None
    if (
        turn_intent == "confirm_one"
        and not picked_candidate
        and not _is_image_revision_request(message, want_image)
        and not _is_recipe_change_request(message)
    ):
        reused_confirmation = _reusable_confirmation_answer(session_id, message)

    def reused_confirmation_generator():
        final_answer = ""
        try:
            answer_obj = reused_confirmation or {}
            final_answer = json.dumps(answer_obj, ensure_ascii=False)
            yield _sse_event({'answer': answer_obj})
        finally:
            try:
                if pending_rec_id is not None:
                    _update_answer(
                        session_id,
                        pending_rec_id,
                        final_answer or "（本轮确认未能完成。）",
                        save_img_name,
                        save_img_type,
                        save_img_url,
                    )
            except Exception:
                logger.debug("[confirm] answer update failed", exc_info=True)
            _clear_image_cancel(session_id, turn_id)
            _forget_turn_record(session_id, turn_id)
            _end_turn(session_id)
            yield _sse_event({'finish': True, 'session_id': session_id, 'record_id': pending_rec_id})

    def standalone_image_generator():
        final_answer = ""
        try:
            from storage.sessions import find_recent_recipe_for_image, find_recipe_for_image_target, update_answer_image_at_index
            # 换图 vs 补图：换图要的是「另一张」，下面的「已有图」拒绝与两层缓存
            # 都得为它让路。判定只看用户这句原话，不新增任何入参。
            is_revision = _is_image_revision_request(message, want_image)
            # 取名两条路都走（2026-10-19 补）：_extract_requested_dish 管引号/
            # 动作词剥离那类句子；extract_specific_dish_name 管「做一道X，给完整
            # 做法」这类点名句——后者是 _names_dish_for_image 放人进门的依据，
            # 交不出名字就会提着空名走完链路、回「上一轮没有可换图的菜谱」。
            requested_dish = _extract_requested_dish(message) or extract_specific_dish_name(message)
            target = None
            if target_record_id is not None:
                target = find_recipe_for_image_target(
                    session_id,
                    target_record_id,
                    target_recipe_index or 0,
                    target_dish_name,
                )
            if not target and requested_dish:
                target = find_recent_recipe_for_image(session_id, requested_dish)
            if not target and not requested_dish:
                # ⚠️ 兜底「抓最近一道菜」只能在用户**没点名新菜**时用。
                # 用户点名了一道库里没有的菜（E4「给我一道「柠檬香茅烤鲈鱼」的成品图」），
                # 这里抓到上一道旧菜（冬瓜豆腐汤）后，下面的 existing_image_url 判定为真，
                # 于是回「「冬瓜豆腐汤」上一轮已经有配图了」—— 用户要的菜一张图没出，
                # 还被答非所问。点名新菜时宁可按「无历史菜谱」走直接生图分支。
                target = find_recent_recipe_for_image(session_id, target_dish_name)
            if not target and not requested_dish:
                target = find_recent_recipe_for_image(session_id, None)
            if not target:
                dish_hint = str(requested_dish or target_dish_name or "").strip()
                if not dish_hint and target_record_id is None:
                    text = _missing_recent_image_text()
                    final_answer = text
                    yield _sse_event({'token': text})
                    return
                if not dish_hint:
                    dish_hint = "这道菜"
                if target_record_id is not None:
                    text = f"我知道你想给「{dish_hint}」换图，但这张菜谱卡片还没匹配上。请等回答保存完成后再试一次。"
                    final_answer = text
                    yield _sse_event({'token': text})
                    return
                # ① 没锁定菜品就先追问是哪一道：既不把「补张图」这类动作词当菜名去搜图，
                # 也不凭空新造一张卡片（方案A：不新增消息）。
                if not _names_dish_for_image(message):
                    text = _ask_which_dish_image_text()
                    final_answer = text
                    yield _sse_event({'token': text})
                    return
                yield _sse_event({'stage': 'generating_image'})
                try:
                    image_url, source = _find_recipe_image_cached(
                        dish_hint, allow_ai_fallback=True, refresh=is_revision
                    )
                except Exception:
                    image_url, source = None, "none"
                if not image_url:
                    asset = _find_global_dish_asset(dish_hint)
                    if asset:
                        image_url = asset.get("image_url") or (asset.get("recipe") or {}).get("image_url")
                        source = "ai" if asset.get("image_ai_generated") else "real"
                image_ai = source == "ai"
                if image_url:
                    note = "AI 生成示意图（非真实成品照，仅供样式参考）" if image_ai else ""
                    answer_obj = _standalone_image_answer(dish_hint, image_url, image_ai, note)
                    final_answer = json.dumps(answer_obj, ensure_ascii=False)
                    yield _sse_event({'answer': answer_obj})
                    try:
                        if pending_rec_id is not None:
                            _update_answer(session_id, pending_rec_id, final_answer, save_img_name, save_img_type, save_img_url)
                    except Exception:
                        logger.debug("[standalone-image] answer update failed", exc_info=True)
                    _save_global_dish_assets(answer_obj, session_id)
                    return
                note = "暂无成品图，文字做法完整可照做"
                answer_obj = _standalone_image_answer(dish_hint, None, False, note)
                final_answer = json.dumps(answer_obj, ensure_ascii=False)
                yield _sse_event({'answer': answer_obj})
                return

            dish_name = target["dish_name"]
            recipe_index = int(target["recipe_index"])
            recipes = target.get("answer", {}).get("recipes") or []
            current_recipe = recipes[recipe_index] if 0 <= recipe_index < len(recipes) else {}
            existing_image_url = (
                current_recipe.get("image_url")
                or (target.get("answer", {}).get("image_url") if recipe_index == 0 else None)
            )
            if existing_image_url and not is_revision:
                # 方案A·就地补图：这张卡片本来就有图，只回一句话，不再新增一张同菜卡片
                # （否则同一道菜在会话里出现两次，用户无法判断以哪个为准）。
                # 换图不落这句：那是在显式要「另一张」，继续往下走重新生成，
                # 新图贴回**同一张**卡片——不新增卡片，同菜两条的问题并不存在。
                #
                # 死锁修复（2026-10-08）：库有图 ≠ 前端已贴图——出卡轮 image_requested=False
                # 时图只由后台补图写库、不发 image 事件，前端按钮恒显「配图」，点它又被这句
                # 话顶回去，按钮永远点不通（独立浏览器两次复现）。带三件套的按钮点击（前端
                # 处于图片轮）在回话前补发一条 image 事件把库图推回去：前端贴上后 sawImage=true，
                # 按既有语义本轮实话被静默丢弃（图本身就是交代），按钮翻「换图」。贴图幂等、
                # 不走生成、零生图成本。手动输入（不带三件套）不补发——那条路径前端不在
                # 图片轮，事件没有挂靠的卡，维持原行为。
                if target_record_id is not None:
                    image_ai = bool(
                        current_recipe.get("image_ai_generated")
                        or (recipe_index == 0 and (target.get("answer") or {}).get("image_ai_generated"))
                    )
                    note = (
                        current_recipe.get("image_note")
                        or ((target.get("answer") or {}).get("image_note") if recipe_index == 0 else "")
                        or ("AI 生成示意图（非真实成品照，仅供样式参考）" if image_ai else "")
                    )
                    yield _sse_event({'image': {'record_id': target['record_id'], 'turn_id': turn_id, 'index': recipe_index, 'url': existing_image_url, 'ai_generated': image_ai, 'note': note}})
                final_answer = f"「{dish_name}」上一轮已经有配图了，就在上面那张卡片里。"
                yield _sse_event({'token': final_answer})
                return
            if _is_image_cancelled(session_id, turn_id):
                final_answer = "已取消配图决策"
                yield _sse_event({'token': final_answer})
                return
            yield _sse_event({'stage': 'generating_image'})
            try:
                image_url, source = _find_recipe_image_cached(
                    dish_name, allow_ai_fallback=True, refresh=is_revision
                )
            except Exception:
                image_url, source = None, "none"
            if _is_image_cancelled(session_id, turn_id):
                final_answer = "已取消配图决策"
                return
            image_ai = source == "ai"
            if image_url:
                note = "AI 生成示意图（非真实成品照，仅供样式参考）" if image_ai else ""
                update_answer_image_at_index(
                    session_id,
                    int(target["record_id"]),
                    int(target["recipe_index"]),
                    image_url,
                    image_ai,
                    note,
                )
                # note 一并下发：前端把图贴回卡片时要连图注一起写。按前端自己的规则
                # 重推会与落库的这条记录漂移（真图为空串、AI 图为那句固定说明）。
                yield _sse_event({'image': {'record_id': target['record_id'], 'turn_id': turn_id, 'index': target['recipe_index'], 'url': image_url, 'ai_generated': image_ai, 'note': note}})
                # 方案A·就地补图：图通过 image 事件贴回原来那张卡片，这里只回一句确认话。
                # 以前同时再推一份 answer（新卡片）会把同一道菜变成两条，前端「补图 + 新卡片 + 回填上一轮」叠在一起。
                final_answer = (
                    f"已为「{dish_name}」换了一张配图，就在上面那张卡片里。"
                    if is_revision
                    else f"已为「{dish_name}」补上配图，就在上面那张卡片里。"
                )
                yield _sse_event({'token': final_answer})
            else:
                # 没有可靠图时如实说，并推 image_failed 让原卡片进入明确失败态——
                # 不新增卡片，避免用一张空新卡冒充「补好了」。
                final_answer = f"暂时没能为「{dish_name}」生成可靠配图，原卡片的文字做法完整可照做。"
                yield _sse_event({'token': final_answer})
                yield _sse_event({'image_failed': {'record_id': target['record_id'], 'turn_id': turn_id, 'indexes': [target['recipe_index']]}})
        except Exception as exc:
            # 2026-12-02 脱敏：异常原文可能含上游 endpoint/账号信息，只进日志；
            # 对外帧统一为中文提示（前端 onError 展示该文本，契约不变）。
            logger.exception("[standalone-image] turn failed")
            yield _sse_event({'error': '配图请求处理失败，请稍后重试'})
            return
        finally:
            try:
                if pending_rec_id is not None:
                    _update_answer(session_id, pending_rec_id, final_answer or "（本轮配图请求未能完成。）", save_img_name, save_img_type, save_img_url)
            except Exception:
                logger.debug("[standalone-image] fallback answer update failed", exc_info=True)
            _clear_image_cancel(session_id, turn_id)
            _forget_turn_record(session_id, turn_id)
            _end_turn(session_id)
            yield _sse_event({'finish': True, 'session_id': session_id, 'record_id': pending_rec_id})

    def event_generator():
        full_parts = []     # 正文 token 碎片（兜底落库用）
        final_answer = None  # structure_answer 节点产出的 ChefAnswer JSON 字符串
        events = queue.Queue()
        finished = object()
        saved_flag = [False]  # 兜底落库幂等标记
        consumer_persisted = threading.Event()
        _img_lock = threading.Lock()
        # 这一轮是不是被异常打断的（None = 正常走完或客户端自己断开）。
        # 只认 Agent 主链抛出来的异常：客户端断开（GeneratorExit）不写在这里，
        # 那种情况的历史语义是"中断"，已有 mark_message_cancelled 负责。
        failure = [None]

        def _persist_once():
            """把入口预落的 __pending__ 记录更新为最终态（幂等）。

            双路径调用：generator finally（正常完成，及时更新）与 run_agent
            线程 finally（客户端断开时 generator 的 finally 不会执行，线程 finally 必跑）。"""
            if saved_flag[0]:
                return
            saved_flag[0] = True
            # 图片线程会在锁内更新 answer_dict / final_answer 并回写同一记录。
            # 最终落库必须与它互斥，否则后到的旧 final_answer 会把图片覆盖掉。
            with _img_lock:
                _persist_once_locked()

        def _persist_once_locked():
            answer = final_answer if final_answer else "".join(full_parts)
            logger.info("[persist] sid=%s rec=%s answer_len=%s parts=%s", session_id, pending_rec_id, len(answer or ''), len(full_parts))
            if not (answer and answer.strip()) or answer.strip() == "__pending__":
                try:
                    from storage.memory_candidates import dismiss

                    for candidate_id in memory_candidate_ids:
                        dismiss(candidate_id)
                except Exception:
                    logger.debug("[persist] memory candidate dismiss failed", exc_info=True)
            # T2-P0 饮食记录：结构化答案产出菜品时自动记账（失败不阻塞聊天）
            if final_answer:
                try:
                    import json as _json
                    from api.routes.reports_route import record_meal
                    # 本餐用餐人（2026-10-15）：前端首屏选了谁就带谁；没选 → []
                    # （= 这一顿不登记用餐人，周报里对任何成员都不当分母，不摊派）。
                    record_meal(
                        session_id,
                        _json.loads(final_answer),
                        _parse_members(members),
                    )
                except Exception:
                    logger.debug("[persist] meal record failed", exc_info=True)
            if not (answer and answer.strip()):
                # 2026-10-19 失败轮不留痕（用户批准）：这一轮是被异常打断、
                # 且一个字正文都没产出时，入口预落的 __pending__ 记录直接删掉。
                # 以前这里会写成「（本轮没有生成可展示的回答，请再试一次。）」，
                # 于是历史里多出一条"有答案"的假记录——用户当时在界面上已经看到
                # 失败说明了，回头再看到一条假答案，等于替这顿饭编了个结论。
                # 只在 failure 有值时才删：客户端自己断开（中断）仍按原语义保留记录。
                if failure[0] is not None and pending_rec_id is not None:
                    try:
                        from storage.sessions import delete_message, delete_session

                        left = delete_message(session_id, pending_rec_id)
                        # 删空了就把会话壳一起收掉：否则历史里留下一个以那次失败提问
                        # 为标题的空对话（append_message 在会话不存在时会自动重建，
                        # 前端下一轮照常能写进来）。
                        if left == 0:
                            delete_session(session_id)
                        logger.info(
                            "[persist] dropped failed turn sid=%s rec=%s left=%s why=%s",
                            session_id, pending_rec_id, left, type(failure[0]).__name__,
                        )
                    except Exception:
                        logger.debug("[persist] failed-turn cleanup errored", exc_info=True)
                    return
                answer = "（本轮没有生成可展示的回答，请再试一次。）"
            if _is_image_cancelled(session_id, turn_id):
                if pending_rec_id is not None:
                    try:
                        if _should_keep_text_on_cancel(session_id, turn_id):
                            from storage.sessions import mark_message_image_cancelled
                            mark_message_image_cancelled(session_id, pending_rec_id, answer)
                        else:
                            from storage.sessions import mark_message_cancelled
                            mark_message_cancelled(session_id, pending_rec_id)
                    except Exception:
                        logger.debug("[persist] cancel marking failed", exc_info=True)
                return
            if pending_rec_id is not None:
                try:
                    updated = _update_answer(
                        session_id,
                        pending_rec_id,
                        answer,
                        save_img_name,
                        save_img_type,
                        save_img_url,
                    )
                    if updated:
                        if not final_answer:
                            _register_candidate_anchor(
                                session_id, pending_rec_id, message, answer
                            )
                        return
                except Exception:
                    logger.debug("[persist] answer update failed, fall back to append", exc_info=True)  # 更新失败退回追加完整记录
            try:
                new_rec_id = _save_record(
                    session_id,
                    message,
                    answer,
                    save_img_name,
                    save_img_type,
                    save_img_url,
                )
                if not final_answer:
                    _register_candidate_anchor(
                        session_id, new_rec_id, message, answer
                    )
            except Exception:
                logger.debug("[persist] new record save failed", exc_info=True)

        answer_dict = None  # structure 产出的 ChefAnswer dict；图片线程原地补图后重新序列化落库
        img_thread = None
        image_failed_sent = False  # image_failed 去重：补图线程早到 / done 分支补发只发一次

        def _fill_images():
            try:
                _fill_images_once()
            finally:
                events.put(("image_thread_done", None))

        def _fill_images_once():
            """后台补图：先复用资产/搜现成图，找不到时统一允许 AI 兜底。"""
            nonlocal final_answer
            # 默认推荐也必须保持“有菜就尽量有图”的原有体验；
            # 全局资产命中时不会走到生图，只有没有可用资产和现成图时才消耗 AI 兜底。
            allow_ai_fallback = True
            deadline = time.time() + _IMAGE_THREAD_BUDGET_S
            budget_exhausted_logged = False
            for index, recipe in enumerate(list(answer_dict.get("recipes") or [])):
                if _is_image_cancelled(session_id, turn_id):
                    return
                if recipe.get("image_url"):
                    continue
                if time.time() > deadline:
                    if not budget_exhausted_logged:
                        budget_exhausted_logged = True
                        logger.warning(
                            "[image-thread] 补图预算 %.0fs 已耗尽，本轮剩余菜品交给后台补图队列：%s",
                            _IMAGE_THREAD_BUDGET_S,
                            [
                                str(r.get("name") or "")
                                for r in (answer_dict.get("recipes") or [])
                                if not r.get("image_url")
                            ],
                        )
                    continue
                name = str(recipe.get("name") or "").strip()
                if not name:
                    continue
                try:
                    asset = _find_global_dish_asset(name)
                    asset_recipe = (asset.get("recipe") or {}) if isinstance(asset, dict) else {}
                    image_url = (
                        (asset.get("image_url") or asset_recipe.get("image_url"))
                        if isinstance(asset, dict)
                        else None
                    )
                    source = (
                        "ai"
                        if isinstance(asset, dict)
                        and (asset.get("image_ai_generated") or asset_recipe.get("image_ai_generated"))
                        else "cache"
                    )
                    if not image_url:
                        image_url, source = _find_recipe_image_cached(
                            name,
                            allow_ai_fallback=allow_ai_fallback,
                        )
                except Exception as exc:
                    logger.warning(
                        "[image-thread] lookup failed name=%r error=%r",
                        name,
                        exc,
                    )
                    continue
                logger.info(
                    "[image-thread] lookup name=%r asset=%s source=%s found=%s",
                    name, 'hit' if asset else 'miss', source, bool(image_url),
                )
                if _is_image_cancelled(session_id, turn_id):
                    return
                if not image_url:
                    continue
                ai_flag = source == "ai"
                with _img_lock:
                    if _is_image_cancelled(session_id, turn_id):
                        return
                    recipe["image_url"] = image_url
                    recipe["image_ai_generated"] = ai_flag
                    if index == 0:
                        answer_dict["image_url"] = image_url
                        answer_dict["image_ai_generated"] = ai_flag
                    note = build_image_note(
                        ai_flag,
                        str(recipe.get("image_note") or answer_dict.get("image_note") or ""),
                    )
                    if note:
                        recipe["image_note"] = note
                        if index == 0:
                            answer_dict["image_note"] = note
                    # 图片线程与最终落库共享同一把锁和同一份最新 payload：
                    # 无论哪边先拿到锁，后写者看到的都是已经带图片的答案。
                    final_answer = json.dumps(answer_dict, ensure_ascii=False)
                    # 回写落库：AI 生图瀑布可达 170s，远超 finish 前的 25s join 窗口；
                    # 图好后立即更新 __pending__ 记录，客户端断开/已刷新也能在重进会话时看到图。
                    if pending_rec_id is not None:
                        try:
                            _update_answer(session_id, pending_rec_id, json.dumps(answer_dict, ensure_ascii=False), save_img_name, save_img_type, save_img_url)
                        except Exception:
                            logger.debug("[image-thread] pending answer update failed", exc_info=True)
                    try:
                        from storage.dish_assets import update_dish_asset_image
                        update_dish_asset_image(name, image_url, ai_flag, note)
                    except Exception:
                        logger.debug("[image-thread] dish asset image update failed", exc_info=True)
                if _is_image_cancelled(session_id, turn_id):
                    return
                events.put(("item", ("image", {
                    "record_id": pending_rec_id,
                    "turn_id": turn_id,
                    "index": index,
                    "url": image_url,
                    "ai_generated": ai_flag,
                })))
                logger.info(
                    "[image-thread] emitted record_id=%s turn_id=%r index=%s source=%s",
                    pending_rec_id, turn_id, index, source,
                )
            # 第5问：补图结束给失败终态——收集最终仍无图的菜品推 image_failed 事件，
            # 前端据此把含糊的「暂无可靠成品图」占位升级为明确的失败说明（数据诚实原则）。
            if _is_image_cancelled(session_id, turn_id):
                return
            failed_indexes = [
                i for i, r in enumerate(answer_dict.get("recipes") or [])
                if not r.get("image_url")
            ]
            if failed_indexes:
                logger.info(
                    "[image-thread] failed record_id=%s indexes=%s",
                    pending_rec_id, failed_indexes,
                )
                events.put(("item", ("image_failed", {
                    "record_id": pending_rec_id,
                    "turn_id": turn_id,
                    "indexes": failed_indexes,
                })))

        def run_agent():
            try:
                for item in stream_agent(human_message, session_id):
                    events.put(("item", item))
                return
            except Exception as exc:
                # A 方案 failover：主 provider 超时/连接黑洞时，切备用 provider 整轮重跑一次。
                # 重跑用派生 thread_id（-fo 后缀），避免同一用户消息重复写入 checkpoint 状态；
                # 代价是重跑轮拿不到此前多轮上下文，但答案仍正常落库，属异常兜底的诚实降级。
                if not is_provider_failure(exc):
                    events.put(("error", exc))
                    return
                try:
                    switched = failover_llms()
                except Exception:
                    switched = None
                if not switched:
                    events.put(("error", exc))
                    return
                events.put(("item", ("stage", "switching_model")))
                try:
                    fo_thread = f"{session_id}-fo{int(time.time())}"
                    for item in stream_agent(human_message, fo_thread):
                        events.put(("item", item))
                except Exception as exc2:
                    events.put(("error", exc2))
            finally:
                # 先让消费端看到 done，并等它把队列里的 token 全部处理完后再落库。
                # 旧顺序会在消费端尚未排空队列时抢先保存，导致正文停在最后一个
                # 已处理 token 上（例如候选清单只落成「3.」）。
                events.put(("done", finished))
                # 生成器 finally 在客户端断开时可能不执行，轮次槽/并发槽必须在这里兜住；
                # 两处都调用是幂等的（pop 带默认值、信号量释放有 ValueError 保护）。
                _end_turn(session_id)
                _release_agent_slot()
                # 客户端断开时 generator 的 finally 不会执行（ASGI 取消 task 不 aclose
                # sync generator），超时后用线程侧兜底；正常消费则由消费端先落库。
                if not consumer_persisted.wait(_PERSIST_CONSUMER_WAIT_S):
                    try:
                        _persist_once()
                    except Exception:
                        logger.debug("[persist] thread-side fallback persist failed", exc_info=True)

        # 全局 Agent 背压：槽位满就立刻如实拒绝，不排队——排队会一直占着 HTTP 连接和心跳。
        if not _acquire_agent_slot():
            yield _sse_event({'token': '当前同时在处理的需求有点多，请等十几秒再发一次。'})
            yield _sse_event({'finish': True, 'session_id': session_id, 'record_id': pending_rec_id})
            _end_turn(session_id)
            return

        # Agent 内部可能在联网搜索、图片下载或结构化模型调用中等待较久。
        # 放到后台线程后，主生成器可以每隔几秒发送心跳，避免前端误判为断线。
        threading.Thread(target=run_agent, daemon=True).start()
        yield _sse_event({'status': 'working'})
        yield _sse_event({'stage': 'initializing'})

        started = time.time()
        image_wait_deadline = None
        agent_done_seen = False
        image_thread_done_seen = False
        try:
            while True:
                poll_timeout = _IMAGE_THREAD_POLL_TIMEOUT_S
                if image_wait_deadline is not None:
                    remaining = image_wait_deadline - time.monotonic()
                    if remaining <= 0:
                        if answer_dict is not None and not image_failed_sent and not _is_image_cancelled(session_id, turn_id):
                            with _img_lock:
                                failed_indexes = [
                                    i for i, r in enumerate(answer_dict.get("recipes") or [])
                                    if not r.get("image_url")
                                ]
                                for i in failed_indexes:
                                    r = answer_dict["recipes"][i]
                                    r["image_note"] = "成品图未能生成（搜图与 AI 生图均不可用），文字做法完整可照做"
                                    if i == 0:
                                        answer_dict["image_note"] = r["image_note"]
                                final_answer = json.dumps(answer_dict, ensure_ascii=False)
                            if failed_indexes:
                                yield _sse_event({'image_failed': {'record_id': pending_rec_id, 'turn_id': turn_id, 'indexes': failed_indexes}})
                        break
                    poll_timeout = min(poll_timeout, max(0.05, remaining))
                try:
                    event_type, event = events.get(timeout=poll_timeout)
                except queue.Empty:
                    elapsed = int(time.time() - started)
                    yield _sse_event({'heartbeat': {'elapsed': elapsed}})
                    continue

                if event_type == "error":
                    raise event
                if event_type == "done":
                    # done 只表示 Agent 主链结束，补图线程仍可能稍晚返回。
                    # 继续消费队列并保持心跳，直到 image_thread_done 到达。
                    agent_done_seen = True
                    if (
                        img_thread is None
                        or _is_image_cancelled(session_id, turn_id)
                        or image_thread_done_seen
                    ):
                        break
                    image_wait_deadline = time.monotonic() + _IMAGE_THREAD_MAX_WAIT_S
                    continue
                if event_type == "image_thread_done":
                    image_thread_done_seen = True
                    if agent_done_seen:
                        break
                    continue

                kind, payload = event
                if kind == "token":
                    if not isinstance(payload, str) or _looks_like_control_json(payload):
                        continue
                    _accumulate_streamed_text(full_parts, kind, payload)
                    yield _sse_event({'token': payload})
                elif kind == "reset":
                    # 护栏打回重生成：上一版正文已经流式推给前端了，服务端和前端必须
                    # 一起丢弃。只清前端不清这里，_prefer_streamed_opening 仍会把
                    # 两版拼接后的文本写进 opening 落库；只清这里不清前端，用户
                    # 眼前的气泡也还是两遍。
                    _accumulate_streamed_text(full_parts, kind, payload)
                    yield _sse_event({'reset': True})
                elif kind == "stage":
                    yield _sse_event({'stage': payload})
                elif kind == "answer":
                    try:
                        # _stream_agent 已将结构化消息解析成 dict；兼容旧调用方
                        # 仍传 JSON 字符串，避免对 dict 再次 json.loads。
                        answer_dict = (
                            json.loads(payload)
                            if isinstance(payload, (str, bytes, bytearray))
                            else payload
                        )
                    except Exception as _pe:
                        logger.warning("[flow] answer json-parse failed: %s", _pe)
                        raise
                    if not isinstance(answer_dict, dict):
                        raise TypeError(
                            f"structured answer must be a dict, got {type(answer_dict).__name__}"
                        )
                    # 持久化和饮食记账仍使用 JSON 字符串；SSE 内部允许 dict，
                    # 但不能把 dict 沿着落库兜底继续传下去。
                    # 展示前准备（候选快速路径返回 None；普通卡片返回处理后 dict+落库 JSON）
                    # 已抽到 _prepare_answer_payload（2026-12-03），此处只保留编排。
                    answer_dict, final_answer = _prepare_answer_payload(
                        answer_dict, full_parts, image_requested, session_id, pending_rec_id,
                    )
                    if answer_dict is None:
                        continue
                    needs_image_thread = yield from _sse_answer_events(
                        answer_dict, session_id, turn_id,
                    )
                    if needs_image_thread:
                        img_thread = threading.Thread(target=_fill_images, daemon=True)
                        img_thread.start()
                elif kind == "image":
                    if _is_image_cancelled(session_id, turn_id):
                        continue
                    yield _sse_event({'image': payload})
                elif kind == "image_failed":
                    if _is_image_cancelled(session_id, turn_id):
                        continue
                    image_failed_sent = True
                    yield _sse_event({'image_failed': payload})

            # 正常路径落库（幂等；finally 亦兜底）
            _persist_once()
            consumer_persisted.set()
        except Exception as exc:
            # 记下来给落库分支判定"失败轮不留痕"。只记异常、不改异常本身的处理：
            # 前端仍要收到这条 error 帧（它据此显示中文失败说明与「再试一次」）。
            # 2026-12-02 脱敏：异常原文可能含上游 endpoint/账号信息，只进日志；
            # 对外帧统一为中文提示（前端 onError 展示该文本，契约不变）。
            failure[0] = exc
            logger.exception("[chat] turn failed")
            yield _sse_event({'error': '本轮处理出现异常，请稍后重试'})
            return
        finally:
            # 无论正常完成、后端异常还是客户端断开（GeneratorExit），都兜底落库一次
            _persist_once()
            consumer_persisted.set()
            # 当前流已经结束，取消状态不能泄漏到下一轮。
            _clear_image_cancel_after_thread(session_id, turn_id, img_thread)
            _end_turn(session_id)

        # 整轮正常结束（持久化已由 finally 完成，此处幂等）
        yield _sse_event({'finish': True, 'session_id': session_id, 'record_id': pending_rec_id})

    return StreamingResponse(
        reused_confirmation_generator()
        if reused_confirmation is not None
        else standalone_image_generator()
        if standalone_image_request
        else event_generator(),
        media_type="text/event-stream",
    )








