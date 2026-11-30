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
import re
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
VERDICT 必须且只能是：CORRECT（完全达标）/ PARTIAL（部分达标）/ WRONG（未达标或编造）
除这一行外不要输出任何其他内容。"""

# ============================================================
# 裁判输出解析（字段提取与映射规则，v2）
#
# 统一输出结构（每条判定一个 dict，字段固定、可人工复核）：
#   verdict     : CORRECT / PARTIAL / WRONG / UNPARSED（四值封闭集）
#   reason      : 分隔符后的理由；缺失时给占位说明，绝不返回空串
#   raw         : 裁判原始输出（裁剪至 200 字）——解析失败时人工复核依据
#   matched_by  : exact（英文精确令牌）/ synonym（中文同义映射）/ empty / unparsed
#   line_no     : 命中行号（1 起）；未命中为 0
#
# 三层匹配，逐行扫描、命中即停：
#   L1 精确令牌：CORRECT/PARTIAL(LY)/WRONG（忽略大小写、容忍加粗/括号/列表符号/
#      标签前缀如「判定：」）。防呆两条：
#      - 一行内出现 ≥2 个不同令牌 → 视为模板回显，跳过该行
#      - CORRECT 前紧邻否定词（NOT/不/非/未）→ 判 WRONG（如 "NOT CORRECT"）
#   L2 中文同义映射：按词长降序扫描（防止「不正确」「部分正确」被短词「正确」
#      抢先误命中），同一行取最早出现位置。
#   L3 兜底：整段输出无任何可识别判定 → UNPARSED，raw 原样保留供人工复核。
# ============================================================

_VERDICTS = ("CORRECT", "PARTIAL", "WRONG")

# (中文短语, 归一判定)——扫描按词长降序进行
_SYNONYMS = (
    ("部分正确", "PARTIAL"), ("部分达标", "PARTIAL"), ("部分满足", "PARTIAL"),
    ("基本达标", "PARTIAL"), ("基本正确", "PARTIAL"), ("大体正确", "PARTIAL"),
    ("勉强达标", "PARTIAL"),
    ("完全正确", "CORRECT"), ("完全达标", "CORRECT"), ("完全满足", "CORRECT"),
    ("不正确", "WRONG"), ("不达标", "WRONG"), ("未达标", "WRONG"),
    ("不合格", "WRONG"), ("未通过", "WRONG"), ("不满足", "WRONG"),
    ("正确", "CORRECT"), ("达标", "CORRECT"), ("合格", "CORRECT"),
    ("通过", "CORRECT"), ("答对", "CORRECT"),
    ("错误", "WRONG"), ("编造", "WRONG"), ("答错", "WRONG"),
)
_SYNONYMS_SORTED = sorted(_SYNONYMS, key=lambda p: -len(p[0]))

# 清掉不影响判定的排版噪音：加粗、各类括号引号、列表符号前的装饰
_NOISE_RE = re.compile(r"[*_`【】\[\]（）()「」『』\"'“”‘’]+")
# 理由字段开头的分隔符与连接符号
_LEADING_JUNK_RE = re.compile(r"^[\s|｜:：—–·,，、;；.\-]+")
# 理由开头的判定词残片（截断形态，如 "CORR|"）——同义层命中后残片会落在理由位置。
# 仅当残片后接分隔符/行尾/「空格+中文」时才剥，避免误伤英文理由首词（如 "partial credit..."）
_VERDICT_FRAG_RE = re.compile(
    r"^(?:cor|part|wro|pas|fai|verdict)\w{0,6}(?=$|[|｜:：,，;；]|\s+[\u4e00-\u9fff])",
    re.IGNORECASE)
# 模板回显特征词：命中即跳过整行（裁判把指令抄回来的防御）
_ECHO_MARKS = ("取值", "格式：", "VERDICT|", "必须且只能", "判定格式")


# L1 精确令牌正则（判定与 matched_by 标注共用，改一处即同步）
_EXACT_TOKEN_RE = re.compile(r"\b(CORRECT|PARTIALLY|PARTIAL|WRONG|PASSED|PASS|FAILED|FAIL)\b",
                             re.IGNORECASE)


def _exact_verdict(cleaned: str):
    """L1：英文精确令牌（含 PASS/FAIL 口语变体）。返回 (verdict, match_end) 或 None。"""
    m = _EXACT_TOKEN_RE.search(cleaned)
    if not m:
        return None
    verdict = m.group(1).upper()
    if verdict in ("PARTIALLY",):
        verdict = "PARTIAL"
    elif verdict in ("PASS", "PASSED"):
        verdict = "CORRECT"
    elif verdict in ("FAIL", "FAILED"):
        verdict = "WRONG"
    # 防呆 1：一行含 ≥2 个不同令牌 → 模板回显，放弃该行
    tokens = _VERDICTS + ("PASS", "PASSED", "FAIL", "FAILED")
    found = {t for t in tokens if re.search(rf"\b{t}\b", cleaned, re.IGNORECASE)}
    if len(found) >= 2:
        return None
    # 防呆 2：CORRECT 被否定（"NOT CORRECT" / "并不正确"式英文否定）
    if verdict == "CORRECT":
        head = cleaned[max(0, m.start() - 6):m.start()].upper()
        if re.search(r"(NOT| NEVER )", head) or any(w in cleaned[max(0, m.start() - 3):m.start()] for w in ("不", "非", "未")):
            verdict = "WRONG"
    return verdict, m.end()


def _synonym_verdict(cleaned: str):
    """L2：中文同义映射。返回 (verdict, match_end) 或 None。"""
    hits = []
    for phrase, verdict in _SYNONYMS_SORTED:
        pos = cleaned.find(phrase)
        if pos >= 0:
            hits.append((pos, phrase, verdict))
    if not hits:
        return None
    pos, phrase, verdict = min(hits, key=lambda h: (h[0], -len(h[1])))
    return verdict, pos + len(phrase)


def _extract_reason(text: str, after: int) -> str:
    """取判定词之后的理由：交替剥「分隔符/判定词残片」，截 120 字；缺失给占位。

    例："：CORR|给出温度" → 剥"："→ 剥残片"CORR" → 剥"|" → "给出温度"。
    """
    tail = text[after:]
    for _ in range(4):
        stripped = _LEADING_JUNK_RE.sub("", tail).strip()
        m = _VERDICT_FRAG_RE.match(stripped)
        if not m and stripped == tail.strip():
            break  # 既无分隔符可剥、又无残片可剥，收敛
        tail = stripped[m.end():] if m else stripped
    tail = tail.strip()
    return (tail or "（裁判未给理由）")[:120]


def parse_judge_output(raw: str) -> dict:
    """裁判自由文本 → 统一判定结构（见文件头映射规则）。纯函数，可单测。"""
    result = {"verdict": "UNPARSED", "reason": "", "matched_by": "unparsed",
              "line_no": 0, "raw": (raw or "").strip()[:200]}
    if not raw or not raw.strip():
        result["reason"] = "裁判输出为空"
        return result

    for lineno, line in enumerate(raw.strip().splitlines(), start=1):
        text = line.strip().lstrip("-•*0123456789.、）) ").strip()
        if not text:
            continue
        if any(mark in text for mark in _ECHO_MARKS):
            continue  # 指令回显行，跳过
        cleaned = _NOISE_RE.sub(" ", text).strip()
        if not cleaned:
            continue
        hit = _exact_verdict(cleaned) or _synonym_verdict(cleaned)
        if hit:
            verdict, end = hit
            result.update(verdict=verdict,
                          matched_by="exact" if _EXACT_TOKEN_RE.search(cleaned) else "synonym",
                          line_no=lineno,
                          reason=_extract_reason(cleaned, end))
            return result

    result["reason"] = "未能识别判定词，请人工复核 raw 字段"
    return result


async def judge(gateway, q: str, criteria: str, answer: str) -> dict:
    """请求裁判并返回统一判定结构（parse_judge_output 的异步外壳）。"""
    if not answer:
        return {"verdict": "WRONG", "reason": "空回答（被评方未产出内容）",
                "matched_by": "empty", "line_no": 0, "raw": ""}
    res = await gateway.chat(
        user_id="eval_loop", provider="deepseek", model=_SETTINGS.deepseek_model,
        messages=[ChatMessage("user", JUDGE_TMPL.format(q=q, criteria=criteria, answer=answer))],
        max_tokens=160,
    )
    parsed = parse_judge_output(res.text)
    # 完整性校验：verdict 必须落在封闭四值集内，reason 必须非空——
    # 不变量由 parse_judge_output 构造保证，这里双保险，违例降级 UNPARSED。
    if parsed["verdict"] not in _VERDICTS + ("UNPARSED",) or not parsed["reason"]:
        parsed.update(verdict="UNPARSED", matched_by="unparsed",
                      reason="完整性校验失败，请人工复核 raw 字段")
    return parsed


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
            j = await judge(gateway, q, criteria, r["answer"])
            # 判定详情全部落档：matched_by/line_no/raw 供人工复核与抽查
            r.update({"mode": mode, "verdict": j["verdict"],
                      "judge_reason": j["reason"], "judge_matched_by": j["matched_by"],
                      "judge_line_no": j["line_no"], "judge_raw": j["raw"]})
            row[mode] = r
            print(f"  [{mode}] {j['verdict']:<7}({j['matched_by']}) {r['latency_ms']:>6}ms "
                  f"轮次={r['rounds']} 工具调用={r['tool_calls']} "
                  f"{'(撞顶!)' if r['truncated'] else ''} "
                  f"{('跳过:' + r['skipped']) if r['skipped'] else ''}")
        results.append(row)

    # 汇总（含完整性指标：unparsed 计数，>0 时提示人工复核）
    def _score(mode):
        v = [r[mode]["verdict"] for r in results]
        return {"correct": v.count("CORRECT"), "partial": v.count("PARTIAL"),
                "wrong": v.count("WRONG"), "unparsed": v.count("UNPARSED"),
                "avg_latency_ms": round(sum(r[mode]["latency_ms"] for r in results) / len(results))}

    summary = {"off": _score("off"), "on": _score("on"),
               "tool_registry": registry.names(),
               "note": "6 题小规模；裁判=deepseek LLM-as-judge 非人工标注"}
    out = {"summary": summary, "cases": results}
    dest = ROOT / "ai_butler" / "evaluation" / "datasets" / "loop_vs_chat"
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "result.json").write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n== 汇总 ==\noff: {summary['off']}\non:  {summary['on']}")
    unparsed = summary["off"]["unparsed"] + summary["on"]["unparsed"]
    if unparsed:
        print(f"⚠ {unparsed} 条判定解析失败（UNPARSED），请人工复核 result.json 中对应条目的 judge_raw 字段")
    print(f"证据已写入 {dest / 'result.json'}")


if __name__ == "__main__":
    asyncio.run(main())
