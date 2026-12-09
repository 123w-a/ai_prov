"""回答满意度反馈事件存储（data/answer_feedback.json）。

卡片 👍/👎 的状态在会话记录里（sessions_store.patch_message_feedback），
这里只存统计事件（完整时间戳+菜名），供周统计与推荐约束读取。
"""
import json
import threading
import time
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

from infrastructure.paths import DATA_DIR

from .utils import atomic_write_json

_LOG = DATA_DIR / "answer_feedback.json"

# 读缓存：前端「本周反馈」面板每 10 秒轮询 /feedback/weekly，而 read_events
# 每次都要整表读盘 + 反序列化。事件只由本模块 write_events 写入，写后立即
# 刷新缓存，因此不存在「读到旧值」的窗口。
#
# 缓存按 _LOG 路径区分：测试与运行态隔离会替换 _LOG，换路径即视为未命中，
# 不会把上一份数据的残留读出来。
_CACHE_TTL_S = 30.0
_cache_lock = threading.Lock()
_cache: dict = {"path": None, "events": None, "at": 0.0}


def _load_events() -> list[dict]:
    """从磁盘读全部事件；文件缺失/损坏返回空表。"""
    try:
        if _LOG.exists():
            data = json.loads(_LOG.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
    except Exception:
        pass
    return []


def _copy_events(events: list[dict]) -> list[dict]:
    """逐条复制事件 dict。

    只复制外层 list 不够：调用方拿到的仍会是缓存里同一批 dict 对象，
    改一个字段就把缓存改了。事件都是扁平标量字段，逐条 dict() 足够且够快。
    """
    return [dict(e) if isinstance(e, dict) else e for e in events]


def read_events() -> list[dict]:
    """读全部反馈事件；文件缺失/损坏返回空表（统计链路永不抛错）。

    命中 30 秒内的进程内缓存时直接返回，避免高频轮询反复读盘。
    """
    path = str(_LOG)
    now = time.monotonic()
    with _cache_lock:
        if (
            _cache["path"] == path
            and _cache["events"] is not None
            and now - _cache["at"] < _CACHE_TTL_S
        ):
            return _copy_events(_cache["events"])
    events = _load_events()
    with _cache_lock:
        _cache["path"] = path
        _cache["events"] = _copy_events(events)
        _cache["at"] = time.monotonic()
    return _copy_events(events)


def write_events(events: list[dict]) -> None:
    """整表覆写反馈事件（调用方已在锁内完成去重）。"""
    atomic_write_json(_LOG, events, indent=1)
    # 写后立刻同步缓存：用户点了 👍/👎，下一次轮询必须马上看到新计数。
    with _cache_lock:
        _cache["path"] = str(_LOG)
        _cache["events"] = _copy_events(events)
        _cache["at"] = time.monotonic()


def recent_down_dishes(days: int = 14, limit: int = 5) -> list[str]:
    """近 N 天被踩菜名 top（按出现次数排序），供推荐约束注入。"""
    cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    counts: Counter = Counter()
    for e in read_events():
        if e.get("rating") != "down" or str(e.get("ts", "")) < cutoff:
            continue
        dish = e.get("dish")
        if dish:
            counts[str(dish)] += 1
    return [dish for dish, _ in counts.most_common(limit)]


def forget_dish(dish: str) -> int:
    """按菜名清除该菜的所有 down 事件，并同步清掉对应口味信号。"""
    dish = str(dish or "").strip()
    if not dish:
        return 0
    events = read_events()
    removed_refs: list[tuple] = []
    kept: list[dict] = []
    for e in events:
        if e.get("rating") == "down" and str(e.get("dish") or "") == dish:
            sid = e.get("sid")
            rec_id = e.get("rec_id")
            if sid is not None and rec_id is not None:
                removed_refs.append((sid, rec_id))
            continue
        kept.append(e)
    write_events(kept)
    try:
        from .taste import clear_signals_for
        for sid, rec_id in removed_refs:
            clear_signals_for(sid, rec_id)
    except Exception:
        pass
    return len(events) - len(kept)
