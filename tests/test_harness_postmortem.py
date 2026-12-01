"""复盘-判断-单节点重试-沉淀（postmortem）守护测试。

钉死三条纪律：
1. 复盘只对**真实失败**产生报告，不为没有问题的地方制造问题；
2. 单节点重试只重跑**失败的命令**，且只允许瞬时类失败重试——
   确定性失败原样重跑等于白烧一轮；
3. 每个失败都要落台账并沉淀成错误约束 Skill，相似问题复发前可查。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from ai_butler.evaluation.redaction import Redactor
from ai_butler.harness.context import ContextItem
from ai_butler.harness.hooks import HookChain
from ai_butler.harness.loop import AgenticLoop
from ai_butler.harness.postmortem import (
    Postmortem,
    build_report,
    default_judge,
    derive_skill,
)
from ai_butler.harness.risk import Change
from ai_butler.harness.sandbox import FakeSandbox, SandboxResult
from ai_butler.harness.skills import SkillRegistry, TOOL_RETRIEVAL


def _run(coro):
    return asyncio.run(coro)


def _items():
    return [ContextItem("i1", "待修复的缺陷描述", relevance=1.0)]


# ---------------------------- 复盘：只对真实失败出报告 ---------------------------- #

def test_no_failure_no_report():
    records = ()
    ok = SandboxResult("pytest -q", 0, stdout="green")
    assert build_report(records, sandbox_results=[ok]) is None
    assert build_report(records) is None


def test_transient_failure_classified_by_timeout():
    r = SandboxResult("pytest -q", -1, timed_out=True)
    report = build_report(sandbox_results=[r])
    assert report is not None and report.error_type == "verify_transient"
    assert report.stage == "execute_verify"


def test_transient_failure_classified_by_output_pattern():
    r = SandboxResult("pytest -q", 1, stderr="connection refused")
    report = build_report(sandbox_results=[r])
    assert report is not None and report.error_type == "verify_transient"


def test_hard_failure_not_retryable():
    r = SandboxResult("pytest -q", 1, stderr="AssertionError: 3 != 4")
    report = build_report(sandbox_results=[r])
    assert report is not None and report.error_type == "verify_hard"
    assert default_judge(report).retryable is False


def test_patch_failure_takes_priority():
    bad_patch = SimpleNamespace(ok=False, reason="hunk 不匹配", paths=())
    report = build_report(patch_results=[bad_patch],
                          sandbox_results=[SandboxResult("pytest -q", 1)])
    assert report is not None and report.stage == "patch_apply"


# ---------------------------- 判断与沉淀 ---------------------------- #

def test_default_judge_allows_transient_only():
    from ai_butler.harness.postmortem import ProblemReport
    ok = default_judge(ProblemReport(stage="execute_verify", iteration=1,
                                     error_type="verify_transient", detail="超时"))
    assert ok.retryable is True
    hard = default_judge(ProblemReport(stage="execute_verify", iteration=1,
                                       error_type="verify_hard", detail="断言失败"))
    assert hard.retryable is False


def test_derive_skill_is_retrieval_constraint(workdir):
    from ai_butler.harness.postmortem import ProblemReport
    report = ProblemReport(stage="execute_verify", iteration=1,
                           error_type="verify_hard", detail="pytest 断言失败")
    skill = derive_skill(report, 1)
    assert skill.category == TOOL_RETRIEVAL
    assert skill.name == "error_constraint_verify_hard_001"
    assert "对策" in skill.handler()
    # 注册进注册表并可通过名字取回
    reg = SkillRegistry()
    reg.register(skill)
    assert reg.get(skill.name).name == skill.name


def test_handle_writes_ledger_and_registers_skill(workdir):
    reg = SkillRegistry()
    pm = Postmortem(ledger_path=str(workdir / "ledger.jsonl"), registry=reg)
    bad = SandboxResult("pytest -q", 1, stderr="connection refused")
    report, judgment = pm.handle(sandbox_results=[bad], iteration=1)
    assert report is not None and judgment.retryable is True
    entries = pm.ledger.entries()
    assert len(entries) == 1 and entries[0]["retryable"] is True
    assert entries[0]["skill"] is not None
    assert entries[0]["skill"] in reg.names()
    # 相似问题查询：同类型同节点可查到
    assert pm.ledger.find_similar("verify_transient", "execute_verify")


def test_handle_no_failure_writes_nothing(workdir):
    pm = Postmortem(ledger_path=str(workdir / "ledger.jsonl"))
    assert pm.handle(sandbox_results=[SandboxResult("pytest -q", 0)]) == (None, None)
    assert pm.ledger.entries() == []


# ---------------------------- 单节点重试 ---------------------------- #

def test_retry_only_failed_commands(workdir):
    """失败的命令重跑且重跑成功；已通过命令不重跑。"""
    pm = Postmortem()
    failed_once = FakeSandbox(results=[
        SandboxResult("pytest -q tests/a.py", 0, stdout="ok"),
        SandboxResult("pytest -q tests/b.py", -1, timed_out=True),
        SandboxResult("pytest -q tests/b.py", 0, stdout="ok"),   # 重跑成功
    ])
    first = [failed_once.run("pytest -q tests/a.py"),
             failed_once.run("pytest -q tests/b.py")]
    retried = pm.retry_failed_commands(failed_once, first, timeout=30)
    assert len(retried) == 1 and retried[0].ok
    assert failed_once.commands == ["pytest -q tests/a.py",
                                    "pytest -q tests/b.py",
                                    "pytest -q tests/b.py"]


# ---------------------------- 循环集成：瞬时失败 → 重试后收敛 ---------------------------- #

class _FakePatcher:
    """apply 必成、可 commit 的假补丁器。"""

    def __init__(self):
        self.committed = 0

    def apply(self, change):
        return SimpleNamespace(ok=True, paths=("f.py",), touched=1, reason="")

    def commit(self):
        self.committed += 1

    def rollback(self):
        return ()

    @property
    def pending(self):
        return ()


def _loop_with_retry(sandbox, workdir):
    reg = SkillRegistry()
    pm = Postmortem(ledger_path=str(workdir / "ledger.jsonl"), registry=reg)
    change = Change(change_id="c1", description="修缺陷",
                    files=("f.py",), diff="--- a/f.py\n+++ b/f.py\n+pass\n")

    async def _decide(_context, _history):
        if not _history or all(r.stage != "self_correction" for r in _history):
            return SimpleNamespace(summary="修复并验证", done=True,
                                   change=change, commands=("pytest -q",))
        # 与 HarnessAgent 一致：提案用尽不硬编，避免无限重放同一提案
        return SimpleNamespace(summary="没有更多提案", done=False,
                               change=None, commands=())

    return AgenticLoop(
        decide=_decide,
        hooks=HookChain.default(qa_verdict={"action": "pass"}),
        sandbox=sandbox,
        patcher=_FakePatcher(),
        postmortem=pm,
    )


def test_loop_retries_transient_failure_then_converges(workdir):
    """首轮命令被超时打断 → 复盘判定瞬时 → 单节点重试成功 → 收敛且改动保留。"""
    sandbox = FakeSandbox(results=[
        SandboxResult("pytest -q", -1, timed_out=True),   # 首跑失败
        SandboxResult("pytest -q", 0, stdout="green"),    # 单节点重试成功
    ])
    loop = _loop_with_retry(sandbox, workdir)
    result = _run(loop.run(goal="修复缺陷", items=_items(), redactor=Redactor()))
    assert result.converged is True
    assert len(sandbox.commands) == 2, "只应重跑一次失败命令"
    outcomes = [r.outcome for r in result.records]
    assert "review" in outcomes, "必须有复盘记录"
    review = [r for r in result.records if r.outcome == "review"][0]
    assert review.meta["postmortem"]["error_type"] == "verify_transient"
    # 瞬时类失败也必须落台账 + 沉淀 skill（重试成功不豁免记录）
    assert len(loop.postmortem.ledger.entries()) == 1


def test_loop_hard_failure_no_retry_but_ledger(workdir):
    """确定性失败不允许重试：不重跑命令，直接回滚并沉淀约束。"""
    sandbox = FakeSandbox(results=[
        SandboxResult("pytest -q", 1, stderr="AssertionError"),
    ])
    loop = _loop_with_retry(sandbox, workdir)
    result = _run(loop.run(goal="修复缺陷", items=_items(), redactor=Redactor()))
    assert len(sandbox.commands) == 1, "硬失败不得重跑"
    assert loop.postmortem.ledger.entries(), "硬失败必须沉淀"
