# -*- coding: utf-8 -*-
"""全链路 trace id（可观测性实践 9）。

**为什么是 ContextVar**：一次对话要贯穿 入口→路由→工具循环→降级，
但中间各层的函数签名不该被一个只为观测服务的参数污染——
入口 `set`，各层只读 `get`；asyncio 子任务自动继承上下文副本，
并发轮次里拿到的也是同一条 id。

**为什么不用 middleware**：会话级 trace（app.py 的 journal）已存在，
缺的是同一 id 下沉到工具循环/降级层——本模块补的正是这个缝。
"""
from __future__ import annotations

import uuid
from contextvars import ContextVar

_trace_id: ContextVar[str] = ContextVar("butler_trace_id", default="")


def new_trace_id(prefix: str) -> str:
    """生成并绑定本上下文的 trace id（格式 `{prefix}:{12位hex}`）。"""
    tid = f"{prefix}:{uuid.uuid4().hex[:12]}"
    _trace_id.set(tid)
    return tid


def current_trace_id() -> str:
    """读当前上下文的 trace id（未设置返回空串，不抛异常）。"""
    return _trace_id.get()


def trace_tag() -> str:
    """日志/降级备注用的短前缀：`[chat:abc123] `；未设置时空串。"""
    tid = _trace_id.get()
    return f"[{tid}] " if tid else ""
