"""复盘-判断-单节点重试-问题沉淀（Postmortem）。

把失败变成资产而不是日志噪音：循环里每个失败节点都走同一条
「复盘 → 规范化报告 → 判断 → 单节点重试 → 台账沉淀 → 改写成错误约束 Skill」
链路。四步都可独立测试，判断器可替换成 LLM 实现。

设计约束：
- 复盘产物是**结构化报告**（ProblemReport），不是一段中文描述；
  下游据此判断、检索、沉淀，不靠字符串匹配。
- 单节点重试只重跑**失败的命令**，已通过的命令不重跑——
  整轮重跑等于把通过的验证也变成噪音。
- 台账是 append-only JSONL，崩溃后可回放；相似问题复发前先查台账。
"""

from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import dataclass, field, asdict
from typing import Any, Callable, Sequence

from .loop import StageRecord
from .sandbox import SandboxResult
from .skills import SkillRegistry, SkillSpec, TOOL_RETRIEVAL

#: 瞬时类失败特征：超时/被杀的退出码，以及输出里的瞬时故障关键词
RETRYABLE_EXIT = {-1, 124, 137}
RETRYABLE_PAT = re.compile(
    r"超时|timeout|timed out|connection|连接|ECONN|临时|暂不可用|refused", re.I)


@dataclass
class ProblemReport:
    """规范化问题报告：复盘产物，交给判断器与台账。"""

    stage: str            # 失败节点（execute_verify / patch_apply / stage_fail）
    iteration: int
    error_type: str       # verify_transient / verify_hard / patch_apply / stage_fail
    detail: str
    evidence: dict = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Judgment:
    retryable: bool
    reason: str


def build_report(
    records: Sequence[StageRecord] = (),
    sandbox_results: Sequence[SandboxResult] = (),
    patch_results: Sequence[Any] = (),
    iteration: int = 0,
) -> ProblemReport | None:
    """复盘：从执行记录中提取**最后一个**失败节点，产出规范化报告。

 优先级：补丁应用失败 > 验证命令失败 > 阶段记录失败。
 没有失败返回 None——复盘不为没有问题的地方制造问题。
 """
    for out in reversed(list(patch_results)):
        if not getattr(out, "ok", True):
            return ProblemReport(
                stage="patch_apply", iteration=iteration, error_type="patch_apply",
                detail=str(getattr(out, "reason", ""))[:240],
                evidence={"paths": list(getattr(out, "paths", ()) or ())})
    failed = [r for r in sandbox_results if not r.ok]
    if failed:
        r = failed[-1]
        transient = (r.exit_code in RETRYABLE_EXIT or r.timed_out
                     or bool(RETRYABLE_PAT.search(r.stdout + r.stderr)))
        return ProblemReport(
            stage="execute_verify", iteration=iteration,
            error_type="verify_transient" if transient else "verify_hard",
            detail=f"{r.command} → exit={r.exit_code}",
            evidence={"command": r.command, "exit_code": r.exit_code,
                      "stderr_head": r.stderr[:200]})
    for rec in reversed(list(records)):
        if getattr(rec, "outcome", "done") == "fail":
            return ProblemReport(
                stage=str(getattr(rec, "stage", "")), iteration=iteration,
                error_type="stage_fail",
                detail=str(getattr(rec, "detail", ""))[:240])
    return None


def default_judge(report: ProblemReport) -> Judgment:
    """默认启发式判断器：瞬时类失败允许单独重试，其余只沉淀不重试。

 生产上可换成 LLM 判断器（签名一致即可），但默认实现必须**无网络可跑**，
 且倾向保守——误判为可重试的代价是掩盖真问题。
 """
    if report.error_type == "verify_transient":
        return Judgment(True, "瞬时类失败（超时/连接类），允许单节点重试")
    return Judgment(False, "非瞬时失败，不重试，仅沉淀为错误约束")


class PostmortemLedger:
    """问题台账：append-only JSONL，供相似问题复发前查询。"""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()

    def append(self, report: ProblemReport, judgment: Judgment,
               skill_name: str | None = None) -> dict[str, Any]:
        entry = {"ts": __import__("time").strftime("%Y-%m-%dT%H:%M:%S"),
                 "report": report.as_dict(),
                 "retryable": judgment.retryable,
                 "judgment_reason": judgment.reason,
                 "skill": skill_name}
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with self._lock:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry

    def entries(self) -> list[dict[str, Any]]:
        if not os.path.exists(self.path):
            return []
        out = []
        with open(self.path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    out.append(json.loads(line))
        return out

    def find_similar(self, error_type: str, stage: str) -> list[dict[str, Any]]:
        """相似问题查询：同错误类型且同节点的历史记录。"""
        return [e for e in self.entries()
                if e["report"]["error_type"] == error_type
                and e["report"]["stage"] == stage]


def derive_skill(report: ProblemReport, index: int) -> SkillSpec:
    """把问题记录改写成错误约束 Skill（retrieval 类目，调用即返回约束文本）。

 约束文本是给模型看的「下次遇到这类问题怎么办」，与报告分离——
 报告是事实，约束是对策。
 """
    countermeasures = {
        "verify_transient": "先检查目标服务可达性与超时配置，再重跑该命令；连续两次瞬时失败必须停手转人工。",
        "verify_hard": "该命令失败是确定性缺陷：先修命令对应的代码或配置，不许原样重跑。",
        "patch_apply": "补丁无法干净应用：先拉取当前文件最新状态再重新生成补丁，禁止强写。",
        "stage_fail": "按报告中的失败描述先定位根因，修复后仅重试该节点。",
    }
    text = (f"[错误约束·{report.error_type}] 失败案例：{report.detail}。"
            f"对策：{countermeasures.get(report.error_type, '先定位根因再行动。')}")

    def _handler(**_kw: Any) -> str:
        return text

    return SkillSpec(
        name=f"error_constraint_{report.error_type}_{index:03d}",
        description=f"复盘沉淀：{report.error_type} @ {report.stage}",
        category=TOOL_RETRIEVAL,
        handler=_handler,
    )


class Postmortem:
    """复盘编排器：报告 → 判断 → 台账 → Skill 注册，一条链跑完。"""

    def __init__(self, ledger_path: str = "logs/postmortem_ledger.jsonl",
                 registry: SkillRegistry | None = None,
                 judge: Callable[[ProblemReport], Judgment] | None = None):
        self.ledger = PostmortemLedger(ledger_path)
        self.registry = registry
        self.judge = judge or default_judge

    def handle(self, records: Sequence[StageRecord] = (),
               sandbox_results: Sequence[SandboxResult] = (),
               patch_results: Sequence[Any] = (),
               iteration: int = 0) -> tuple[ProblemReport | None, Judgment | None]:
        """复盘主入口：没有失败返回 (None, None)，有失败则全链路走完。"""
        report = build_report(records, sandbox_results, patch_results, iteration)
        if report is None:
            return None, None
        judgment = self.judge(report)
        similar = self.ledger.find_similar(report.error_type, report.stage)
        skill_name = None
        if self.registry is not None:
            skill = derive_skill(report, len(similar) + 1)
            if skill.name not in self.registry.names():
                self.registry.register(skill)
            skill_name = skill.name
        self.ledger.append(report, judgment, skill_name)
        return report, judgment

    @staticmethod
    def retry_failed_commands(sandbox: Any,
                              sandbox_results: Sequence[SandboxResult],
                              timeout: int) -> list[SandboxResult]:
        """单节点重试：**只重跑失败的命令**，已通过的不重跑。"""
        failed_cmds = [r.command for r in sandbox_results if not r.ok]
        return [sandbox.run(c, timeout=timeout) for c in failed_cmds]
