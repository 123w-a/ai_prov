"""工具调用统一封装（2026-12-03）：超时 / 瞬态重试 / 会话内结果缓存。

边界（重要）：
- 只包装工具的**执行函数**（tool.func），不改工具 schema / 名称 / 描述 / 返回类型；
- 预算记账不变：graph 层按「一次工具调用」记 1 次，重试发生在单次调用内部；
- 缓存只对明确配置的工具开启（读多写少、参数稳定）：web_search / nutrition_kb_search；
  进程内 TTL 内存缓存，不落盘、重启即失效；
- 超时后的 worker 线程无法强制终止（Python 限制），会继续跑到自然结束——
  与 image_gen 的 _call_with_timeout 同一取舍，日志留痕不静默。

策略按工具名配置，默认保守（30s 超时、不重试、不缓存）。
"""
from __future__ import annotations

import concurrent.futures
import copy
import functools
import json
import logging
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_POLICY: dict[str, Any] = {
    "timeout_s": 30.0,
    "retries": 0,
    "cache_ttl_s": 0.0,
}

# 按工具名的策略：只有只读且外部依赖的网络类工具开重试/缓存
_POLICIES: dict[str, dict[str, Any]] = {
    "web_search": {"timeout_s": 20.0, "retries": 1, "cache_ttl_s": 300.0},
    "nutrition_kb_search": {"timeout_s": 15.0, "retries": 1, "cache_ttl_s": 600.0},
}

_executor = concurrent.futures.ThreadPoolExecutor(
    max_workers=8, thread_name_prefix="tool-call-"
)
_cache: dict[str, tuple[float, Any]] = {}
_cache_lock = threading.Lock()


def _is_transient(exc: BaseException) -> bool:
    """瞬态错误判定：超时/连接类才重试；参数错误、业务拒绝等一律不重试。"""
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    name = type(exc).__name__.lower()
    return "timeout" in name or "connection" in name


def _cache_key(name: str, args: tuple, kwargs: dict) -> str | None:
    try:
        payload = json.dumps(
            {"args": args, "kwargs": kwargs}, sort_keys=True, ensure_ascii=False, default=str
        )
    except (TypeError, ValueError):
        return None
    return f"{name}|{payload}"


def _call_with_timeout(func, args: tuple, kwargs: dict, timeout_s: float):
    future = _executor.submit(func, *args, **kwargs)
    try:
        return future.result(timeout=timeout_s)
    except concurrent.futures.TimeoutError:
        logger.warning(
            "[tools] timeout after %.1fs (worker keeps running): %s", timeout_s, func.__name__,
        )
        raise TimeoutError(f"tool call exceeded {timeout_s}s") from None


def instrument_tool(
    tool,
    *,
    timeout_s: float | None = None,
    retries: int | None = None,
    cache_ttl_s: float | None = None,
):
    """给单个工具的执行函数套上超时/重试/缓存。返回原 tool（就地包装，保持引用一致）。"""
    original = getattr(tool, "func", None)
    if original is None or not callable(original):
        return tool  # 异步工具/无同步实现的包装对象：保持原样，不引入行为变化

    base = dict(_POLICIES.get(getattr(tool, "name", ""), DEFAULT_POLICY))
    if timeout_s is not None:
        base["timeout_s"] = timeout_s
    if retries is not None:
        base["retries"] = retries
    if cache_ttl_s is not None:
        base["cache_ttl_s"] = cache_ttl_s

    name = getattr(tool, "name", getattr(original, "__name__", "tool"))

    @functools.wraps(original)
    def wrapped(*args, **kwargs):
        key = _cache_key(name, args, kwargs) if base["cache_ttl_s"] > 0 else None
        if key is not None:
            now = time.monotonic()
            with _cache_lock:
                hit = _cache.get(key)
                if hit and now - hit[0] < base["cache_ttl_s"]:
                    logger.debug("[tools] cache hit: %s", name)
                    return copy.deepcopy(hit[1])

        attempts = int(base["retries"]) + 1
        last_exc: BaseException | None = None
        for attempt in range(1, attempts + 1):
            started = time.monotonic()
            try:
                result = _call_with_timeout(original, args, kwargs, float(base["timeout_s"]))
                logger.info(
                    "[tools] %s ok attempt=%s elapsed=%.2fs", name, attempt, time.monotonic() - started,
                )
                if key is not None:
                    with _cache_lock:
                        _cache[key] = (time.monotonic(), copy.deepcopy(result))
                return result
            except BaseException as exc:  # noqa: BLE001 - 统一记录后按策略决定是否重试
                last_exc = exc
                logger.warning(
                    "[tools] %s failed attempt=%s/%s elapsed=%.2fs err=%s",
                    name, attempt, attempts, time.monotonic() - started, exc,
                )
                if attempt >= attempts or not _is_transient(exc):
                    raise
        raise last_exc  # pragma: no cover - 循环内必然 return 或 raise

    try:
        tool.func = wrapped
    except Exception:  # pydantic 模型可能禁止赋值，用 object.__setattr__ 兜底
        object.__setattr__(tool, "func", wrapped)
    return tool


def instrument_tools(tools: list) -> list:
    """按策略批量包装工具列表（原地包装，返回同一列表）。"""
    for item in tools:
        instrument_tool(item)
    return tools