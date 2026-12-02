# image_retry_queue.py：失败图自动补图队列（L4 兜底）
# ---------------------------------------------------------------------------
# 背景：实时出图依赖外部网络（搜图/视觉审核/通义万相生图），网络抖动期（如
# ConnectionReset 10054 / 审核超时）整轮失败后，卡片只剩文字说明。本模块后台
# 周期扫描会话库中『有菜名但无图』的记录，用同一套 find_recipe_image 瀑布补图
# （AI 生图缓存前置 → 真图 → 生图兜底），成功即回写，用户刷新/进入会话即可见。
#
# 预算控制：每轮最多 3 张；失败菜名 1 小时冷却（防反复打外部接口）；
# 刚写过的会话文件（2 分钟内）跳过，避免与实时生成链路抢写。
# ---------------------------------------------------------------------------
import json
import logging
import threading
import time

logger = logging.getLogger(__name__)

from storage.sessions import SESSIONS_DIR, update_answer_image_by_dish
from agent_tools import find_recipe_image
from services.image_notes import build_image_note

RETRY_INTERVAL_S = 600      # 每轮扫描间隔 10 分钟
FIRST_ROUND_DELAY_S = 60    # 启动后 1 分钟做首轮（给实时链路让路）
MAX_ITEMS_PER_ROUND = 3     # 每轮最多补 3 张，防止打爆外部接口
RECENT_WRITE_GRACE_S = 120  # 会话文件 2 分钟内被写过则跳过
COOLDOWN_S = 3600           # 失败菜名 1 小时内不重试

_cooldown_lock = threading.Lock()
_cooldown = {}  # dish -> 上次尝试时间戳
_MAX_COOLDOWN_ENTRIES = 1000


def _prune_cooldown_locked(now: float) -> None:
    """清理已过期条目；异常膨胀时再按时间淘汰最老记录。"""
    expired = [
        dish for dish, attempted_at in _cooldown.items()
        if now - attempted_at >= COOLDOWN_S
    ]
    for dish in expired:
        _cooldown.pop(dish, None)
    if len(_cooldown) > _MAX_COOLDOWN_ENTRIES:
        oldest = sorted(_cooldown.items(), key=lambda item: item[1])
        for dish, _ in oldest[:len(_cooldown) - _MAX_COOLDOWN_ENTRIES]:
            _cooldown.pop(dish, None)


def _scan_retry_batch(max_items: int = MAX_ITEMS_PER_ROUND):
    """扫描并返回本轮统计与实际待处理目标。"""
    now = time.time()
    targets = []
    total_images = 0
    existing_images = 0
    if not SESSIONS_DIR.exists():
        return targets, total_images, existing_images
    files = sorted(SESSIONS_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for fp in files:
        try:
            if now - fp.stat().st_mtime < RECENT_WRITE_GRACE_S:
                continue  # 正在实时生成的会话不碰
            data = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            continue
        sid = data.get("session_id")
        if not sid:
            continue
        for rec in data.get("messages") or []:
            raw = rec.get("answer")
            if not isinstance(raw, str) or not raw or raw.startswith("__pending__"):
                continue  # 未完成回答（实时链路会自己兜底）
            try:
                ans = json.loads(raw)
            except Exception:
                continue
            if not isinstance(ans, dict):
                continue
            if not ans.get("image_requested"):
                continue  # 只补明确开过配图的轮次，避免普通问答被后台悄悄补图
            for recipe in ans.get("recipes") or []:
                dish = str(recipe.get("name") or "").strip()
                if not dish:
                    continue
                total_images += 1
                if recipe.get("image_url"):
                    existing_images += 1
                    continue
                with _cooldown_lock:
                    _prune_cooldown_locked(now)
                    in_cooldown = now - _cooldown.get(dish, 0) < COOLDOWN_S
                if not in_cooldown and len(targets) < max_items:
                    targets.append((sid, rec.get("id"), dish))
    return targets, total_images, existing_images


def scan_missing_images(max_items: int = MAX_ITEMS_PER_ROUND):
    """扫描会话库，返回 [(sid, record_id, dish)]：明确请求过配图但仍缺图的记录。"""
    targets, _, _ = _scan_retry_batch(max_items)
    return targets


def backfill_stats_once(max_items: int = MAX_ITEMS_PER_ROUND) -> dict:
    """扫一轮并补图，返回扫描总量、已有图、待补图和本轮补到量。"""
    targets, total_images, existing_images = _scan_retry_batch(max_items)
    filled = 0
    for sid, record_id, dish in targets:
        try:
            url, source = find_recipe_image(dish)
        except Exception as exc:
            logger.warning("[image_retry] %s 补图异常：%s", dish, exc)
            continue
        if not url:
            with _cooldown_lock:
                _cooldown[dish] = time.time()  # 失败进冷却，1 小时内不打外部接口
                _prune_cooldown_locked(time.time())
            logger.info("[image_retry] %s 暂无可靠图源，1 小时后再试", dish)
            continue
        with _cooldown_lock:
            _cooldown.pop(dish, None)  # 成功即清除，下次扫描自然因有图跳过
            _prune_cooldown_locked(time.time())
        ai = source == "ai"
        note = build_image_note(
            ai,
            (
                "后台自动补图；如与实际成品有出入，以文字描述为准"
                if ai
                else "后台自动补图：联网检索成品图"
            ),
        )
        if update_answer_image_by_dish(sid, record_id, dish, url, ai, note):
            filled += 1
            logger.info("[image_retry] 已补图：%s（%s）", dish, 'AI' if ai else '联网')
    return {
        "total_images": total_images,
        "existing_images": existing_images,
        "missing_images": total_images - existing_images,
        "filled_images": filled,
    }


def backfill_once(max_items: int = MAX_ITEMS_PER_ROUND) -> int:
    """扫一轮并补图，返回成功张数。任何单菜失败不影响其余。"""
    return backfill_stats_once(max_items)["filled_images"]


def _loop():
    time.sleep(FIRST_ROUND_DELAY_S)
    while True:
        try:
            stats = backfill_stats_once()
            logger.info(
                "[image_retry] 本轮扫描图片 %s 张，成功出现 %s 张，未出现 %s 张，失败中补到 %s 张",
                stats['total_images'], stats['existing_images'],
                stats['missing_images'], stats['filled_images'],
            )
        except Exception as exc:
            logger.warning("[image_retry] 轮次异常：%s", exc)
        time.sleep(RETRY_INTERVAL_S)


def start_retry_daemon():
    threading.Thread(target=_loop, name="image-retry", daemon=True).start()
