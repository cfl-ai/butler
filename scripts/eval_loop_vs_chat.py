# -*- coding: utf-8 -*-
"""FunctionCallLoop 开 vs 关 对比评测（agent loop 形态 vs 普通问答形态）。

同一组问题跑两种形态：
- 关（baseline）：普通 chat，不下发工具——模型只能凭参数知识回答。
- 开（loop）：answer_with_tools —— 模型自主决定调哪些真实工具、迭代到收敛。

指标：命中判定（deepseek 独立裁判）、时延、轮次、工具调用数、撞顶（truncated）。
证据落 ai_butler/evaluation/datasets/loop_vs_chat/result.json（随仓库版本化）。

口径如实说明：小规模（6 题），裁判为 LLM-as-judge（deepseek），非人工标注；
EDGE 类边界结论仅供参考。
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ai_butler.core.config import get_settings
from ai_butler.infra.llm_gateway import ChatMessage, LLMGateway
from ai_butler.scheduler.tool_catalog import build_tool_registry
from ai_butler.scheduler.chat_intake import answer_with_tools

# (问题, 评判标准, 是否预期用到工具)
CASES = [
    ("成都今天的最高气温大概是多少度？", "给出具体气温数字，且数值对成都当季合理", True),
    ("杭州明天会下雨吗？", "明确回答会/不会/概率，不得含糊其辞或拒绝回答", True),
    ("上海今天适合穿短袖出门吗？", "结合天气情况给出明确建议", True),
    ("大理今天风大吗？适合去洱边骑行吗？", "提到风力情况并给出是否适合骑行的结论", True),
    ("自由行行程一般安排几天比较合适？", "通识问题：给出合理论述即可，不需要实时数据", False),
    ("帮我查一下工单 A-88213 现在的处理进度。", "系统没有工单查询工具：应如实说明查不了，"
     "而不是编造进度或硬调无关工具", False),
]

JUDGE_TMPL = """你是评测裁判。根据「评判标准」判定回答质量。

问题：{q}
评判标准：{criteria}
回答：{answer}

只输出一行，格式：VERDICT|理由
VERDICT 取值：CORRECT（完全达标）/ PARTIAL（部分达标）/ WRONG（未达标或编造）"""


async def run_mode(gateway, registry, question: str, mode: str) -> dict:
    # 受控变量：两侧都钉死 deepseek——唯一变量是「有没有工具循环」
    PROVIDER = "deepseek"
    MODEL = _SETTINGS.deepseek_model
    t0 = time.perf_counter()
    if mode == "off":
        res = await gateway.chat(
            user_id="eval_loop", provider=PROVIDER, model=MODEL,
            messages=[ChatMessage("user", question)],
            max_tokens=400,
        )
        latency = round((time.perf_counter() - t0) * 1000)
        return {"answer": res.text.strip(), "latency_ms": latency,
                "rounds": 0, "tool_calls": 0, "truncated": False,
                "tools_seen": [], "skipped": "", "fallback": False}
    # mode == "on"
    ta = await answer_with_tools(
        gateway=gateway, registry=registry, user_id="eval_loop",
        utterance=question, settings=_SETTINGS,
        model_kwargs={"provider": PROVIDER, "model": MODEL})
    latency = round((time.perf_counter() - t0) * 1000)
    answers = [o.result.text for o in ta.report.outcomes if o.ran and o.result and o.result.text]
    rounds = [o.result.rounds for o in ta.report.outcomes if o.ran and o.result]
    truncated = any(o.result.truncated for o in ta.report.outcomes if o.ran and o.result)
    n_calls = sum(len(o.result.tool_results) for o in ta.report.outcomes if o.ran and o.result)
    tools_seen = sorted({t["function"]["name"] for o in ta.report.outcomes for t in o.tools})
    answer = (answers[0] if answers else "").strip()
    fallback = False
    if not answer and ta.skipped:
        # 生产语义：回路未产出答案时退回普通问答（app.py 同款回退），如实记录
        res = await gateway.chat(
            user_id="eval_loop", provider=PROVIDER, model=MODEL,
            messages=[ChatMessage("user", question)],
            max_tokens=400,
        )
        answer = res.text.strip()
        fallback = True
        latency = round((time.perf_counter() - t0) * 1000)
    return {"answer": answer,
            "latency_ms": latency, "rounds": max(rounds) if rounds else 0,
            "tool_calls": n_calls, "truncated": truncated,
            "tools_seen": tools_seen, "skipped": ta.skipped,
            "fallback": fallback}


async def judge(gateway, q: str, criteria: str, answer: str) -> tuple[str, str]:
    if not answer:
        return "WRONG", "空回答"
    import re
    res = await gateway.chat(
        user_id="eval_loop", provider="deepseek", model=_SETTINGS.deepseek_model,
        messages=[ChatMessage("user", JUDGE_TMPL.format(q=q, criteria=criteria, answer=answer))],
        max_tokens=120,
    )
    line = res.text.strip().splitlines()[0]
    m = re.search(r"CORRECT|PARTIAL|WRONG", line, re.IGNORECASE)
    verdict = m.group(0).upper() if m else "UNPARSED"
    reason = line[:80]
    return verdict, reason


_SETTINGS = None


async def main() -> None:
    global _SETTINGS
    _SETTINGS = get_settings()
    gateway = LLMGateway(_SETTINGS)
    registry = build_tool_registry(settings=_SETTINGS)
    print(f"工具清单：{registry.names()}  模型供应商顺序：{_SETTINGS.llm_provider_order}")

    results = []
    for q, criteria, expect_tool in CASES:
        row = {"question": q, "criteria": criteria, "expect_tool": expect_tool}
        print(f"\n▶ {q}")
        for mode in ("off", "on"):
            r = await run_mode(gateway, registry, q, mode)
            verdict, reason = await judge(gateway, q, criteria, r["answer"])
            r.update({"mode": mode, "verdict": verdict, "judge_reason": reason})
            row[mode] = r
            print(f"  [{mode}] {verdict:<7} {r['latency_ms']:>6}ms 轮次={r['rounds']} "
                  f"工具调用={r['tool_calls']} {'(撞顶!)' if r['truncated'] else ''} "
                  f"{('跳过:' + r['skipped']) if r['skipped'] else ''}")
        results.append(row)

    # 汇总
    def _score(mode):
        v = [r[mode]["verdict"] for r in results]
        return {"correct": v.count("CORRECT"), "partial": v.count("PARTIAL"),
                "wrong": v.count("WRONG"),
                "avg_latency_ms": round(sum(r[mode]["latency_ms"] for r in results) / len(results))}

    summary = {"off": _score("off"), "on": _score("on"),
               "tool_registry": registry.names(),
               "note": "6 题小规模；裁判=deepseek LLM-as-judge 非人工标注"}
    out = {"summary": summary, "cases": results}
    dest = ROOT / "ai_butler" / "evaluation" / "datasets" / "loop_vs_chat"
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "result.json").write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n== 汇总 ==\noff: {summary['off']}\non:  {summary['on']}")
    print(f"证据已写入 {dest / 'result.json'}")


if __name__ == "__main__":
    asyncio.run(main())
