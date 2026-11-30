# -*- coding: utf-8 -*-
"""用**云端实测的 L2**（deepseek-chat）重算管道，对比本地 3B 的结论。

评分口径（必须先说清，否则数字没法比）
------------------------------------
- `L1` 命中 → 用正则结论；
- 未命中 → `L3` 相似度 ≥ 阈值 → 用向量结论；否则交给 `L2`；
- `L2` 给出标签（且未被澄清拦下）→ 用模型结论；`L2` 要求澄清 → **暂停分发**，
  记为「澄清」这一动作；`L2` 失败/低置信 → 退回正则 UNKNOWN。

「澄清」算不算对？**按场景判**：
对 `multi_intent`（多诉求必须先问）与 `unknown`（信息不足，问了才有下文），
澄清是**正确动作**；对其它类别，澄清是误报。
这与「澄清不判标签」的旧口径不同 —— 旧口径把 unknown 的澄清一律算错，
于是 3B 的误报被高估、云端模型的正确澄清被低估。
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

OUT = Path(__file__).resolve().parent
L1 = json.loads((OUT / "result-l1.json").read_text(encoding="utf-8"))
L3 = json.loads((OUT / "result-l3.json").read_text(encoding="utf-8"))
REAL = json.loads((OUT / "result-real-l2.json").read_text(encoding="utf-8"))

L1_ROWS = {r["q"]: r for r in L1["rows"]}
L3_ROWS = {r["q"]: r for r in L3["rows"]}
CLARIFY_OK_TRUTH = {"multi_intent", "unknown"}
L3_MS = L3["encode_ms_per_sentence"]


def rows_of(config_index: int) -> dict[str, dict]:
    return {r["q"]: r for r in REAL[config_index]["rows"]}


def run(l2: dict[str, dict], *, threshold: float, honour_clarify: bool) -> dict:
    out = []
    for q, r1 in L1_ROWS.items():
        truth, kind = r1["truth"], r1["kind"]
        r3, r2 = L3_ROWS[q], l2.get(q, {})
        calls = 0
        if r1["hit"]:
            final, action = r1["pred"], "L1"
        elif r3["score"] >= threshold:
            final, action = r3["pred"], "L3"
        else:
            calls = 1
            clarify = bool(r2.get("clarify"))
            label = r2.get("label")
            # 「采用」的判据：模型给出标签，且不是被我们按策略忽略的澄清
            usable = label and (not clarify or not honour_clarify)
            if clarify and honour_clarify:
                final = "__clarify__"
                action = "L2-澄清"
            elif usable:
                final, action = label, "L2"
            else:
                final, action = "unknown", "退回正则"
        credited = final == truth or (final == "__clarify__" and truth in CLARIFY_OK_TRUTH)
        out.append({"q": q, "truth": truth, "kind": kind, "final": final,
                    "action": action, "ok": credited, "l2": calls})

    def agg(pool):
        return sum(r["ok"] for r in pool), len(pool)

    core_ok, core_n = agg([r for r in out if r["kind"] == "core"])
    edge_ok, edge_n = agg([r for r in out if r["kind"] == "edge"])
    by_action = {}
    for r in out:
        b = by_action.setdefault(r["action"], {"n": 0, "ok": 0})
        b["n"] += 1
        b["ok"] += int(r["ok"])
    return {
        "accuracy": f"{agg(out)[0]}/{agg(out)[1]} = {100 * agg(out)[0] / agg(out)[1]:.1f}%",
        "core": f"{100 * core_ok / core_n:.1f}%",
        "edge": f"{100 * edge_ok / edge_n:.1f}%",
        "l2_calls": sum(r["l2"] for r in out),
        "by_action": {k: f"{v['ok']}/{v['n']}" for k, v in sorted(by_action.items())},
        "clarified": sum(1 for r in out if r["final"] == "__clarify__"),
        "rows": out,
    }


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    BASE = {"L1": sum(1 for r in L1_ROWS.values() if r["pred"] == r["truth"]),
            "n": len(L1_ROWS)}
    print(f"现状（仅正则）: {BASE['L1']}/{BASE['n']} = {100 * BASE['L1'] / BASE['n']:.1f}%")
    print()

    print("=== 云端 deepseek-chat 作为 L2（同一批 62 句）===")
    header = f"{'配置':<40}{'总准':<18}{'core':<8}{'edge':<8}{'L2调用':<8}{'澄清':<6}"
    print(header)
    results = {}
    for name, idx in (("A 64tok/采信澄清", 0), ("B 256tok/采信澄清", 1),
                      ("C 256tok/不采信澄清", 2)):
        for thr in (0.62, 0.80):
            for honour in (True, False):
                key = f"{name} @L3={thr} {'采纳澄清' if honour else '忽略澄清'}"
                res = run(rows_of(idx), threshold=thr, honour_clarify=honour)
                results[key] = res
                print(f"{key:<40}{res['accuracy']:<18}{res['core']:<8}{res['edge']:<8}"
                      f"{res['l2_calls']:<8}{res['clarified']:<6}")

    print()
    print("=== 动作分布（B 256tok/采信澄清 @0.62）===")
    best = results["B 256tok/采信澄清 @L3=0.62 采纳澄清"]
    print(" ", best["by_action"])

    print()
    print("=== 错在哪（B @0.62 采纳澄清）===")
    for r in best["rows"]:
        if not r["ok"]:
            print(f"  {r['q'][:30]:<32} truth={r['truth']:<16} final={r['final']:<16} {r['action']}")

    (OUT / "result-simulate-real.json").write_text(
        json.dumps({k: {kk: vv for kk, vv in v.items() if kk != "rows"}
                    for k, v in results.items()}, ensure_ascii=False, indent=2),
        encoding="utf-8")
    print(f"\nwrote {OUT / 'result-simulate-real.json'}")
