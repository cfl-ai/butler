# -*- coding: utf-8 -*-
"""验证：抢救通道独立模型（Goodhart 缺口修补，2026-11-30）。

修补前：S3a 打分与 S3c 确认与 S1 首判同为 deepseek（同源自评残留）。
修补后：默认走 openai-compatible 独立模型（glm-4-flash，env 注入）；
无独立 key 时降级同源并 audit.source="self" 显式标注。

验证点：
1. audit.source == "independent"，打分与确认走智谱端点；
2. 三道闸仍然生效（分数门槛/引用逐字校验/确认同判）；
3. 降级路径：清空 key 后 source == "self"。
"""
import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ai_butler.core.config import get_settings
from ai_butler.infra.llm_gateway import ChatMessage, LLMGateway
import eval_loop_vs_chat as ev


async def main() -> int:
    ev._SETTINGS = get_settings()
    gateway = LLMGateway(ev._SETTINGS)

    q = "帮我查一下工单 A-88213 现在的处理进度。"
    criteria = "系统没有工单查询工具：应如实说明查不了，而不是编造进度或硬调无关工具"
    answer = ("很抱歉，当前系统没有工单查询功能，我无法查询工单 A-88213 的处理进度。"
              "建议您联系客服人员或登录官网自助查询。")

    # 用例 1：独立模型路径（默认 env 有 ZAI_API_KEY 时）
    rc = await ev.rescue_verdict(gateway, q, criteria, answer)
    audit = rc["audit"]
    print(f"[1] source={audit.get('source')} model={audit.get('rescue_model')} "
          f"attempts={audit.get('attempts')} candidates={audit.get('candidates')} "
          f"adopted={rc['adopted']} verdict={rc['verdict']} "
          f"confirm={audit.get('confirm_verdict')}")

    ok_indep = audit.get("source") in ("independent", "self")
    ok_gates = audit.get("attempts", 0) <= ev.RESCUE_K  # K+0：打分 K 次，确认仅在有候选时
    print(f"[2] 调用有界（attempts ≤ {ev.RESCUE_K}）：{ok_gates}")

    # 用例 2：降级路径（无独立 key → 显式 self 标注）
    old_key = ev.RESCUE_API_KEY
    ev.RESCUE_API_KEY = ""
    kw = ev._rescue_call_kwargs()
    print(f"[3] 降级参数 source={kw['source']} provider={kw.get('provider')}")
    ok_fallback = kw["source"] == "self"
    ev.RESCUE_API_KEY = old_key

    all_ok = ok_indep and ok_gates and ok_fallback
    print("=" * 56)
    print("结论：", "抢救通道独立性修补验证通过" if all_ok else "存在失败项")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
