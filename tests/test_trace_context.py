# -*- coding: utf-8 -*-
"""trace_context 守护：入口生成、跨 async 子任务继承、未设置时空串。

注意：ContextVar 在同一线程里 set 后会持久到测试结束——
「未设置」的语义必须放到全新线程里验（新线程 = 全新空上下文）。
"""
from __future__ import annotations

import asyncio
import threading

from ai_butler.infra.trace_context import (
    current_trace_id,
    new_trace_id,
    trace_tag,
)


def test_set_and_read():
    tid = new_trace_id("chat")
    assert tid.startswith("chat:") and len(tid.split(":")[1]) == 12
    assert current_trace_id() == tid
    assert trace_tag() == f"[{tid}] "


def test_unset_is_empty_not_raise():
    box: dict = {}

    def _fresh():
        box["tid"] = current_trace_id()
        box["tag"] = trace_tag()

    t = threading.Thread(target=_fresh)
    t.start()
    t.join()
    assert box["tid"] == "" and box["tag"] == ""


def test_async_child_tasks_inherit():
    """asyncio 任务复制上下文——工具循环的并发轮次必须拿到同一条 id。"""
    seen: list[str] = []

    async def child():
        await asyncio.sleep(0.01)          # 让出事件循环，验证副本语义
        seen.append(current_trace_id())

    async def main():
        tid = new_trace_id("chat")
        await asyncio.gather(child(), child(), child())
        return tid

    tid = asyncio.run(main())
    assert seen and seen[0].startswith("chat:")
    assert seen == [seen[0]] * 3           # 三个子任务同一条 id
    assert seen[0] == tid                  # 且就是 main 里生成的那条


def test_prefix_isolation():
    """两次 new 各自独立——上一轮的 id 不泄漏进下一轮。"""
    a = new_trace_id("chat")
    b = new_trace_id("chat")
    assert a != b and current_trace_id() == b
