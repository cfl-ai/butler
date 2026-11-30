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
import os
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

# ============================================================
# 抢救通道（UNPARSED 的一次性复核，反幻觉三道闸）
# 触发：仅当首次判定为 UNPARSED（无法确定语义）。
# 流程：K 路打分并发 → 按分排序，<9 直接丢（不留存不占内存）→
#       ≥9 且引用逐字校验通过且候选结论一致 → 单次确认判定（须与候选同判）→ 采纳或丢弃。
# 有界性：每个 UNPARSED 只做一轮抢救，绝不循环重试；全程审计计数落档，
#         被丢弃的候选内容不写入 result.json。
#
# ---------- 阶段边界与链接（判定管线契约） ----------
# S1 首判 judge()      输入=回答文本 → 输出=统一判定结构；LLM 只做判定，不做格式自由发挥
# S2 解析 parse_judge_output  纯函数，永不调用 LLM；唯一失败信号 = UNPARSED
# S3 抢救 rescue_verdict      仅 S2 的 UNPARSED 可触发（唯一入口）；单轮 K+1 调用封顶
#    S3a K 路打分（并发，摘录依据，独立模型）→ S3b 过滤排序（≥9+引用校验+候选一致）
#    → S3c 确认判定（独立模型，须与候选同判）；降级同源时 audit.source=self 显式标注
# S4 监督 supervision  只读各阶段审计字典，不回写上游；丢弃内容不留存
# 链接契约：上游失败是下游的唯一触发条件；任何阶段不得跳过边界直连其它阶段；
#           对外输出恒为封闭四值集 verdict（CORRECT/PARTIAL/WRONG/UNPARSED）。
# ============================================================
RESCUE_K = 3              # 并发打分路数
RESCUE_ADOPT_SCORE = 9    # 10 分制采纳门槛

# ---------- 抢救通道独立模型（Goodhart 缺口修补，2026-11-30） ----------
# 首判（S1）与被评方同走 deepseek 是受控变量设计；但抢救通道 S3a/S3c 若也用
# deepseek，就形成「同源自评」残留。默认改走独立模型（openai-compatible BYOK，
# 端点/key/模型全环境变量注入）；无独立 key 时降级同源，audit.source 显式
# 标注 "self"，监督汇总可见——绝不静默。
RESCUE_PROVIDER = os.getenv("RESCUE_PROVIDER", "openai-compatible")
RESCUE_MODEL = os.getenv("RESCUE_MODEL", "glm-4-flash")
RESCUE_BASE_URL = os.getenv("RESCUE_BASE_URL", "https://open.bigmodel.cn/api/paas/v4/")
RESCUE_API_KEY = os.getenv("RESCUE_API_KEY") or os.getenv("ZAI_API_KEY", "")

def _rescue_call_kwargs() -> dict:
    """抢救通道调用的网关参数：独立模型可用则走独立，否则降级同源并如实标注。"""
    if RESCUE_PROVIDER and RESCUE_MODEL and RESCUE_API_KEY and RESCUE_BASE_URL:
        return {"provider": RESCUE_PROVIDER, "model": RESCUE_MODEL,
                "base_url": RESCUE_BASE_URL, "api_key": RESCUE_API_KEY,
                "source": "independent"}
    return {"provider": "deepseek", "model": _SETTINGS.deepseek_model,
            "source": "self"}

RESCUE_TMPL = """你是复核裁判。此前的一次判定输出无法被程序解析，现在换更严格的方式重判。

问题：{q}
评判标准：{criteria}
回答：{answer}

要求：
1. 给出 0-10 整数分（10=完全达标，9=仅微小瑕疵，≤8=不采纳）。
2. 结论必须是 CORRECT / PARTIAL / WRONG 之一。
3. 必须从「回答」原文摘一处不超过 30 字的片段作依据（摘录会被程序逐字校验，编造即作废）。
只输出一行，格式：分数|结论|摘录片段"""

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


# ---------- 抢救通道（监督设计见文件头注释） ----------

def _norm_text(s: str) -> str:
    """引用校验用的归一化：去空白与常用标点、转小写。"""
    return re.sub(r"[\s，。、；：？！,.;:?!\"'“”‘’「」『』（）()\-—·…]", "", s or "").lower()


def _quote_verified(quote: str, answer: str) -> bool:
    """程序性监督：摘录必须逐字出现在原回答里（防裁判编造依据）。"""
    if not quote:
        return False
    return _norm_text(quote) in _norm_text(answer)


def _parse_rescue_output(text: str, answer: str) -> dict:
    """解析单路打分输出：分数|结论|摘录。纯函数，可单测。"""
    sample = {"score": None, "verdict": "UNPARSED", "quote": "",
              "quote_ok": False, "raw": (text or "").strip()[:200]}
    if not text or not text.strip():
        return sample
    parts = re.split(r"[|｜]", text.strip().splitlines()[0], maxsplit=2)
    if len(parts) >= 2:
        sm = re.search(r"\b(10|[0-9])\b", parts[0])
        if sm:
            sample["score"] = int(sm.group(1))
            sample["verdict"] = parse_judge_output(parts[1])["verdict"]
            if len(parts) >= 3:
                sample["quote"] = parts[2].strip().strip("\"'「」『』")
                sample["quote_ok"] = _quote_verified(sample["quote"], answer)
    return sample


def _rank_candidates(samples: list) -> tuple[list, list]:
    """排序与过滤。纯函数：返回 (按分降序的全样本, 入选候选)。

    入选三门槛：score ≥ 9、引用逐字校验通过、结论可解析；不达标统一直接丢。
    一致性边界：入选候选的结论必须一致——引用校验防编造、防不了「依据真但
    结论错」，这一层靠多路冗余互斥：候选结论互相矛盾即全部丢弃（宁可错杀，
    绝不输出矛盾结论）。
    """
    ranked = sorted((s for s in samples if s["score"] is not None),
                    key=lambda s: -s["score"])
    candidates = [s for s in ranked
                  if s["score"] >= RESCUE_ADOPT_SCORE and s["quote_ok"]
                  and s["verdict"] in _VERDICTS]
    if candidates and len({s["verdict"] for s in candidates}) > 1:
        candidates = []  # 候选矛盾 → 全部丢弃，审计如实记录
    return ranked, candidates


def _confirm_gate(conf_verdict: str, candidate_verdict: str) -> bool:
    """采纳终门（纯函数）：确认判定必须存在、可解析、且与候选结论同判。"""
    return conf_verdict in _VERDICTS and conf_verdict == candidate_verdict


async def rescue_verdict(gateway, q: str, criteria: str, answer: str) -> dict:
    """UNPARSED 的抢救：K 路打分并发 → 过滤排序 → 最高分候选单次确认。

    有界承诺：单轮、K+1 次调用封顶，之后要么采纳要么永久丢弃，绝不循环。
    监督：丢弃只留计数不留内容；审计字典整体返回供 result.json 落档。
    独立性：S3a 打分与 S3c 确认默认走独立模型（_rescue_call_kwargs），
    与 S1 首判不同源——同源自评是 Goodhart 陷阱，降级同源时 audit 如实标注。
    """
    if not answer:
        return {"adopted": False, "verdict": "UNPARSED",
                "audit": {"attempts": 0, "note": "空回答不进入抢救"}}
    rkw = _rescue_call_kwargs()
    samples = await asyncio.gather(
        *[self_rescue_call(gateway, q, criteria, answer, rkw) for _ in range(RESCUE_K)])
    ranked, candidates = _rank_candidates(samples)
    audit = {"source": rkw["source"], "rescue_model": rkw.get("model", ""),
             "attempts": len(samples), "parsed": len(ranked),
             "candidates": len(candidates), "max_score": ranked[0]["score"] if ranked else None,
             "discarded": len(samples) - len(candidates),
             "adopted": False, "verdict": "UNPARSED", "final_raw": ""}
    if candidates:
        top = candidates[0]
        # 采纳前的最终确认判定：复用标准裁判模板，单次、有界，与打分同源独立模型。
        # 终门（_confirm_gate）：确认结论必须与候选同判——确认只是复核，
        # 无权改写候选结论；不一致说明前路有噪声，统一丢弃。
        res = await gateway.chat(
            user_id="eval_loop", messages=[ChatMessage("user", JUDGE_TMPL.format(
                q=q, criteria=criteria, answer=answer))],
            max_tokens=160,
            provider=rkw.get("provider"), model=rkw.get("model"),
            base_url=rkw.get("base_url"), api_key=rkw.get("api_key"))
        conf = parse_judge_output(res.text)
        audit["final_raw"] = conf["raw"]
        audit["confirm_verdict"] = conf["verdict"]
        if _confirm_gate(conf["verdict"], top["verdict"]):
            audit.update(adopted=True, verdict=conf["verdict"])
        else:
            audit["note"] = "确认判定与候选结论不一致（或不可解析）→ 丢弃"
    return {"adopted": audit["adopted"], "verdict": audit["verdict"], "audit": audit}


async def self_rescue_call(gateway, q: str, criteria: str, answer: str,
                           call_kwargs: dict | None = None) -> dict:
    """单路打分调用（RESCUE_TMPL）。独立成函数便于并发与测试替换。

    默认走独立模型参数（call_kwargs），未传时回退网关 deepseek（测试便利路径）。
    """
    kw = call_kwargs or {}
    res = await gateway.chat(
        user_id="eval_loop", messages=[ChatMessage("user", RESCUE_TMPL.format(
            q=q, criteria=criteria, answer=answer))],
        max_tokens=160,
        provider=kw.get("provider"), model=kw.get("model"),
        base_url=kw.get("base_url"), api_key=kw.get("api_key"))
    return _parse_rescue_output(res.text, answer)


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
            # 抢救通道：仅 UNPARSED 触发，单轮有界（详见 rescue_verdict）
            if j["verdict"] == "UNPARSED":
                rc = await rescue_verdict(gateway, q, criteria, r["answer"])
                r["rescue"] = rc["audit"]  # 只落计数与审计，丢弃内容不留存
                if rc["adopted"]:
                    j.update(verdict=rc["verdict"], matched_by="rescued",
                             reason=f"抢救通道采纳：打分≥{RESCUE_ADOPT_SCORE}且引用校验通过，确认判定通过")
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
    # 监督汇总：抢救通道的调用与采纳/丢弃全部计数（丢弃内容不留存）
    rescues = [r[mode]["rescue"] for row in results for mode in ("off", "on")
               if isinstance(row[mode].get("rescue"), dict)]
    summary["supervision"] = {
        "rescue_cases": len(rescues),
        "rescue_independent": sum(1 for x in rescues if x.get("source") == "independent"),
        "rescue_self_source": sum(1 for x in rescues if x.get("source") == "self"),
        "rescue_attempts": sum(x.get("attempts", 0) for x in rescues),
        "rescued_adopted": sum(1 for x in rescues if x.get("adopted")),
        "rescued_discarded": sum(x.get("discarded", 0) for x in rescues),
        "max_score_seen": max((x.get("max_score") or 0) for x in rescues) if rescues else None,
    }
    out = {"summary": summary, "cases": results}
    dest = ROOT / "ai_butler" / "evaluation" / "datasets" / "loop_vs_chat"
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "result.json").write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n== 汇总 ==\noff: {summary['off']}\non:  {summary['on']}")
    unparsed = summary["off"]["unparsed"] + summary["on"]["unparsed"]
    if unparsed:
        print(f"⚠ {unparsed} 条判定解析失败（UNPARSED），请人工复核 result.json 中对应条目的 judge_raw 字段")
    sv = summary["supervision"]
    if sv["rescue_cases"]:
        print(f"监督：抢救 {sv['rescue_cases']} 例（独立模型 {sv['rescue_independent']}/"
              f"同源 {sv['rescue_self_source']}，调用 {sv['rescue_attempts']} 次，"
              f"采纳 {sv['rescued_adopted']}，丢弃 {sv['rescued_discarded']}，最高分 {sv['max_score_seen']}）"
              f"——丢弃内容未留存")
    elif sv["rescue_self_source"]:
        print("⚠ 无抢救案例；若触发将走独立模型（RESCUE_* 未配置时降级同源并标注 self）")
    print(f"证据已写入 {dest / 'result.json'}")


if __name__ == "__main__":
    asyncio.run(main())
