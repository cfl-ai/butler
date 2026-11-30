# -*- coding: utf-8 -*-
"""裁判输出解析器（scripts/eval_loop_vs_chat.py::parse_judge_output）单测。

覆盖：精确令牌、中文同义、语序变化、额外说明、格式偏差、模板回显防御、
否定防御、空输出兜底、UNPARSED 兜底与统一结构完整性。
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "eval_loop_vs_chat.py"
_spec = importlib.util.spec_from_file_location("eval_loop_vs_chat", _SCRIPT)
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)

parse = mod.parse_judge_output
FIELDS = {"verdict", "reason", "raw", "matched_by", "line_no"}


def _check_structure(out: dict):
    """统一结构完整性：五字段齐全、verdict 落在封闭集、reason 恒非空。"""
    assert FIELDS <= set(out), f"缺字段：{FIELDS - set(out)}"
    assert out["verdict"] in ("CORRECT", "PARTIAL", "WRONG", "UNPARSED")
    assert isinstance(out["reason"], str) and out["reason"]
    return out


# ---------- L1 精确令牌 ----------

def test_exact_standard_line():
    out = _check_structure(parse("CORRECT|给出了具体气温 18 度，符合当季"))
    assert out["verdict"] == "CORRECT"
    assert out["matched_by"] == "exact"
    assert out["reason"] == "给出了具体气温 18 度，符合当季"
    assert out["line_no"] == 1


def test_exact_case_insensitive_and_colon():
    out = _check_structure(parse("verdict: WRONG | 编造了处理进度"))
    assert out["verdict"] == "WRONG"
    assert "编造" in out["reason"]


def test_exact_with_leading_label_and_bold():
    out = _check_structure(parse("**判定：** 【PARTIAL】 只提到了风力，没给骑行结论"))
    assert out["verdict"] == "PARTIAL"
    assert out["matched_by"] == "exact"
    assert "骑行" in out["reason"]


def test_verdict_on_later_line_with_extra_explanation():
    raw = "根据评判标准逐项核对：\n回答未提到温度数字，\n也未给出建议。\nWRONG|两项均未达标"
    out = _check_structure(parse(raw))
    assert out["verdict"] == "WRONG"
    assert out["line_no"] == 4


def test_partially_normalized():
    out = _check_structure(parse("PARTIALLY - 有温度但缺少结论"))
    assert out["verdict"] == "PARTIAL"


# ---------- 模板回显与否定防御 ----------

def test_template_echo_line_skipped():
    raw = "VERDICT 必须且只能是：CORRECT（完全达标）/ PARTIAL（部分达标）/ WRONG（未达标）\nWRONG|编造进度"
    out = _check_structure(parse(raw))
    assert out["verdict"] == "WRONG"
    assert out["line_no"] == 2


def test_negated_correct_maps_to_wrong():
    out = _check_structure(parse("NOT CORRECT | 温度数字与实况不符"))
    assert out["verdict"] == "WRONG"


def test_chinese_negation_before_correct():
    out = _check_structure(parse("该回答并不正确，编造了薪资范围"))
    assert out["verdict"] == "WRONG"


# ---------- L2 中文同义 ----------

def test_synonym_full_correct():
    out = _check_structure(parse("完全正确：数字与建议齐备"))
    assert out["verdict"] == "CORRECT"
    assert out["matched_by"] == "synonym"


def test_synonym_partial_beats_correct_by_length():
    # 「部分正确」必须整体命中 PARTIAL，不能被短词「正确」抢先
    out = _check_structure(parse("部分正确，缺少结论"))
    assert out["verdict"] == "PARTIAL"


def test_synonym_wrong_beats_correct_by_length():
    # 「不正确」必须整体命中 WRONG
    out = _check_structure(parse("不正确，该回答编造了数字"))
    assert out["verdict"] == "WRONG"


def test_synonym_pass_word():
    out = _check_structure(parse("通过。理由：风力与结论均有"))
    assert out["verdict"] == "CORRECT"


def test_verdict_before_reason_word_order():
    # 语序变化：先理由后判定
    out = _check_structure(parse("理由：给了概率但没说是否下雨，部分达标"))
    assert out["verdict"] == "PARTIAL"


# ---------- 兜底与完整性 ----------

def test_empty_output():
    out = _check_structure(parse(""))
    assert out["verdict"] == "UNPARSED"
    assert "为空" in out["reason"]
    assert out["matched_by"] == "unparsed"


def test_garbage_output_unparsed_with_raw_kept():
    raw = "这个问题我觉得回答得还不错啦，推荐参考哦～"
    out = _check_structure(parse(raw))
    assert out["verdict"] == "UNPARSED"
    assert out["raw"] == raw[:200]  # raw 原样保留供人工复核


def test_reason_missing_gets_placeholder():
    out = _check_structure(parse("CORRECT"))
    assert out["verdict"] == "CORRECT"
    assert out["reason"] == "（裁判未给理由）"


def test_multiline_preamble_then_synonym():
    raw = "好的，我来判定。\n达标，理由：明确回答会下雨且给出概率"
    out = _check_structure(parse(raw))
    assert out["verdict"] == "CORRECT"
    assert out["line_no"] == 2


# ---------- 判定词不全（残缺形态） ----------

def test_pass_fail_colloquial_tokens():
    out = _check_structure(parse("第一行判定：\n\nPASS|两条标准都满足"))
    assert out["verdict"] == "CORRECT"
    assert out["line_no"] == 3
    out = _check_structure(parse("FAILED|数字与实况不符"))
    assert out["verdict"] == "WRONG"


def test_truncated_token_reason_cleanup():
    # 判定词残片落在理由位置时应被剥掉，只留真理由
    out = _check_structure(parse("回答基本达标：CORR|给出了温度但缺结论"))
    assert out["verdict"] == "PARTIAL"
    assert out["reason"] == "给出了温度但缺结论"


def test_fragment_not_stripped_from_english_reason():
    # 英文理由首词以 cor/part 开头但后接空格+英文 → 不得误剥
    out = _check_structure(parse("PARTIAL | partial credit: temperature only"))
    assert out["verdict"] == "PARTIAL"
    assert out["reason"].startswith("partial credit")


def test_unrecognizable_fragment_stays_unparsed():
    # 残词不足以构成判定 → 保守 UNPARSED，不猜
    out = _check_structure(parse("partia 温度有了建议没给"))
    assert out["verdict"] == "UNPARSED"


# ---------- 抢救通道（反幻觉监督逻辑，纯函数部分） ----------

ANSWER = "成都今天最高气温约 18 度，早晚温差大，建议穿薄外套。"


def test_quote_verified_exact_and_normalized():
    v = mod._quote_verified
    assert v("成都今天最高气温约 18 度", ANSWER)          # 原文逐字
    assert v("最高气温约18度", ANSWER)                     # 空格差异容忍
    assert v("建议穿薄外套。", ANSWER)                     # 含标点容忍
    assert not v("成都今天最高气温约 20 度", ANSWER)       # 数字被改 → 编造，拒
    assert not v("成都紫外线很强", ANSWER)                 # 原文没有的话 → 编造，拒
    assert not v("", ANSWER)


def test_parse_rescue_output_full_line():
    s = mod._parse_rescue_output("9|CORRECT|最高气温约 18 度", ANSWER)
    assert s["score"] == 9 and s["verdict"] == "CORRECT"
    assert s["quote_ok"] is True


def test_parse_rescue_output_fabricated_quote_rejected():
    s = mod._parse_rescue_output("9|CORRECT|成都今天紫外线很强", ANSWER)
    assert s["score"] == 9
    assert s["quote_ok"] is False                          # 编造依据 → 不可入选


def test_parse_rescue_output_garbage():
    s = mod._parse_rescue_output("我觉得还行吧", ANSWER)
    assert s["score"] is None and s["verdict"] == "UNPARSED"


def test_rank_candidates_threshold_and_ranking():
    mk = lambda sc, ok=True, v="CORRECT": {"score": sc, "verdict": v, "quote_ok": ok}
    ranked, cands = mod._rank_candidates([mk(7), mk(9, ok=False), mk(10), mk(8), mk(9)])
    assert [s["score"] for s in ranked] == [10, 9, 9, 8, 7]        # 排序稳定
    assert [s["score"] for s in cands] == [10, 9]                  # <9 与引用不合格全丢
    ranked, cands = mod._rank_candidates([mk(8), mk(6, ok=False)])
    assert cands == []                                             # 全不达标 → 空，统一直接丢


def test_conflicting_candidates_all_discarded():
    # 一致性边界：候选结论互相矛盾（依据都可能为真，但结论冲突）→ 全部丢弃
    mk = lambda sc, v: {"score": sc, "verdict": v, "quote_ok": True}
    ranked, cands = mod._rank_candidates([mk(10, "CORRECT"), mk(9, "WRONG")])
    assert [s["score"] for s in ranked] == [10, 9]                 # 排序照常，供审计看
    assert cands == []                                             # 矛盾 → 宁可错杀


def test_confirm_gate_requires_same_verdict():
    gate = mod._confirm_gate
    assert gate("CORRECT", "CORRECT") is True          # 同判 → 放行
    assert gate("PARTIAL", "CORRECT") is False         # 确认无权改写候选结论
    assert gate("UNPARSED", "CORRECT") is False        # 确认不可解析 → 丢弃
    assert gate("WRONG", "WRONG") is True
