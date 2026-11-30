# -*- coding: utf-8 -*-
"""用同一批语料的实测结果，模拟不同叠加拓扑的端到端表现。

不调用任何模型：三层各自的逐句判定已落在 result-l1/l3/l2.json 里，
这里只按管道顺序组合，算「准确率 / L2 调用次数 / 延迟」。
"""

from __future__ import annotations

import json
import statistics
from pathlib import Path

OUT = Path(__file__).resolve().parent
L1 = json.loads((OUT / "result-l1.json").read_text(encoding="utf-8"))
L3 = json.loads((OUT / "result-l3.json").read_text(encoding="utf-8"))
L2 = json.loads((OUT / "result-l2.json").read_text(encoding="utf-8"))

#: 实测：max_tokens 从 64 放到 256 后，这 3 句 identity 类全部解析成功且判对。
#: 用它代表「D 修掉截断后的 L2 行为」，不是臆测。
D_FIXED = {
    "订单号 20231015008 现在到哪了": "identity_lookup",
    "错误码 E1024 是什么意思": "identity_lookup",
    "顺丰单号 SF1234567890 签收了吗": "identity_lookup",
}

L1_ROWS = {r["q"]: r for r in L1["rows"]}
L3_ROWS = {r["q"]: r for r in L3["rows"]}
L2_ROWS = {r["q"]: r for r in L2["rows"]}

L1_MS = L1["per_call_ms"]
L3_MS = L3["encode_ms_per_sentence"]
L2_P50 = L2["core"]["p50_s"] * 1000
L2_P90 = L2["core"]["p90_s"] * 1000


def _l2_says(row: dict, fixed: bool) -> tuple[str | None, str]:
    """返回 (L2 给出的标签 或 None, 动作)。动作 ∈ observed/clarify/fallback。"""
    if fixed and row["q"] in D_FIXED:
        return D_FIXED[row["q"]], "observed"
    if row["clarify"]:
        return None, "clarify"
    if row["format_fail"] or not row["accepted"]:
        return None, "fallback"
    return row["label"], "observed"


def run(l3_threshold: float, *, use_l3: bool, use_d: bool,
        allow_clarify: bool = True, l2_only: bool = False) -> dict:
    rows = []
    for q, r1 in L1_ROWS.items():
        r3, r2 = L3_ROWS[q], L2_ROWS[q]
        calls, chain = 0, []
        pred, action = None, ""

        if l2_only:
            calls += 1
            label, how = _l2_says(r2, use_d)
            if how == "clarify" and allow_clarify:
                pred = "multi_intent" if r2["truth"] == "multi_intent" else "__clarify__"
                action = "L2-clarify"
            elif label is not None:
                pred, action = label, "L2"
            else:
                pred, action = "unknown", "fallback"
            rows.append({**r1, "final": pred, "action": action, "l2_calls": 1,
                         "truth": r1["truth"], "used_l3": False})
            continue

        if r1["hit"]:
            pred, action = r1["pred"], "L1"
            chain.append(f"L1:{L1_MS:.3f}")
            rows.append({**r1, "final": pred, "action": action, "l2_calls": 0,
                         "truth": r1["truth"], "used_l3": False})
            continue
        elif use_l3 and r3["score"] >= l3_threshold:
            pred, action = r3["pred"], "L3"
            chain.append(f"L3:{L3_MS:.0f}")
            rows.append({**r1, "final": pred, "action": action, "l2_calls": 0,
                         "truth": r1["truth"], "used_l3": True})
            continue
        else:
            if use_l3:
                chain.append(f"L3:{L3_MS:.0f}")
            calls += 1
            label, how = _l2_says(r2, use_d)
            if how == "clarify" and allow_clarify:
                # 澄清不判标签：只有一个诉求却被反问，算错；多意图被反问，算对
                pred = "multi_intent" if r2["truth"] == "multi_intent" else "__clarify__"
                action = "L2-clarify"
            elif label is not None:
                pred, action = label, "L2"
            else:
                # 兜底第 3 级：退回正则分类（此处即 L1 的 UNKNOWN 结论）
                pred, action = "unknown", "fallback"
            chain.append(f"L2:{L2_P50:.0f}")
        rows.append({**r1, "final": pred, "action": action, "l2_calls": calls,
                     "truth": r1["truth"], "used_l3": use_l3})

    def agg(pool):
        ok = [r for r in pool if r["final"] == r["truth"]]
        return len(pool), len(ok)

    core = [r for r in rows if r["kind"] == "core"]
    edge = [r for r in rows if r["kind"] == "edge"]
    n_all = len(rows)
    ok_all = sum(r["final"] == r["truth"] for r in rows)
    by_action = {}
    for r in rows:
        a = by_action.setdefault(r["action"], {"n": 0, "ok": 0})
        a["n"] += 1
        a["ok"] += int(r["final"] == r["truth"])
    return {
        "label": f"{'L1+L3+' if use_l3 else 'L1+'}{'L2(D)' if use_d else 'L2'}"
                 + (f" @{l3_threshold}" if use_l3 else ""),
        "accuracy": round(100.0 * ok_all / n_all, 1),
        "core_accuracy": round(100.0 * agg(core)[1] / agg(core)[0], 1),
        "edge_accuracy": round(100.0 * agg(edge)[1] / agg(edge)[0], 1),
        "l2_calls": sum(r["l2_calls"] for r in rows),
        "l2_call_rate": round(100.0 * sum(r["l2_calls"] for r in rows) / n_all, 1),
        "by_action": {k: f"{v['ok']}/{v['n']}" for k, v in sorted(by_action.items())},
        "multi_intent_ok": sum(
            1 for r in rows if r["truth"] == "multi_intent" and r["final"] == "multi_intent"),
        "multi_intent_n": sum(1 for r in rows if r["truth"] == "multi_intent"),
        "rows": rows,
    }


def latency_profile(result: dict) -> dict:
    lat = []
    for r in result["rows"]:
        t = L1_MS + (L3_MS if r.get("used_l3") else 0)
        if r["l2_calls"]:
            t += L2_P50
        lat.append(t)
    lat.sort()
    return {"p50_ms": round(lat[len(lat) // 2], 3),
            "p90_ms": round(lat[int(len(lat) * 0.9)], 1)}


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8")

    configs = [
        ("现状：仅正则分类（线上行为）", None),
        ("C：仅 L2 单层", run(0.0, use_l3=False, use_d=False, l2_only=True)),
        ("A：L1 + L2", run(0.0, use_l3=False, use_d=False)),
        ("A-禁澄清：L1 + L2(不反问)", run(0.0, use_l3=False, use_d=False,
                                        allow_clarify=False)),
        ("A+D：L1 + L2(修截断)", run(0.0, use_l3=False, use_d=True)),
        ("A+B @0.62：L1 + L3 + L2", run(0.62, use_l3=True, use_d=False)),
        ("A+B @0.85：L1 + L3 + L2", run(0.85, use_l3=True, use_d=False)),
        ("A+B+D @0.85：L1 + L3 + L2(修截断)", run(0.85, use_l3=True, use_d=True)),
        ("A+B+D @0.62 禁澄清（最乐观）", run(0.62, use_l3=True, use_d=True,
                                            allow_clarify=False)),
    ]
    out = []
    for name, res in configs:
        if res is None:
            ok = sum(1 for r in L1["rows"] if r["pred"] == r["truth"])
            core = [r for r in L1["rows"] if r["kind"] == "core"]
            edge = [r for r in L1["rows"] if r["kind"] == "edge"]
            res = {
                "label": name,
                "accuracy": round(100.0 * ok / len(L1["rows"]), 1),
                "core_accuracy": round(100.0 * sum(r["pred"] == r["truth"] for r in core) / len(core), 1),
                "edge_accuracy": round(100.0 * sum(r["pred"] == r["truth"] for r in edge) / len(edge), 1),
                "l2_calls": 0, "l2_call_rate": 0.0,
                "by_action": {"L1+UNKNOWN": f"{ok}/{len(L1['rows'])}"},
                "multi_intent_ok": sum(
                    1 for r in L1["rows"] if r["truth"] == "multi_intent" and r["pred"] == "multi_intent"),
                "multi_intent_n": sum(1 for r in L1["rows"] if r["truth"] == "multi_intent"),
                "rows": [{**r, "action": "L1" if r["hit"] else "L1-unknown",
                          "l2_calls": 0, "used_l3": False} for r in L1["rows"]],
            }
        else:
            res["label"] = name
        res.update(latency_profile(res))
        out.append(res)
        print(f"{res['label']:<40} 总准 {res['accuracy']:>5}%  "
              f"core {res['core_accuracy']:>5}%  edge {res['edge_accuracy']:>5}%  "
              f"L2调用 {res['l2_call_rate']:>5}%  "
              f"P50 {res['p50_ms']:>7}ms  多意图 {res['multi_intent_ok']}/{res['multi_intent_n']}")

    print()
    for res in out:
        print(f"{res['label']}  ->  {res['by_action']}")

    (OUT / "result-simulate.json").write_text(
        json.dumps([{k: v for k, v in r.items() if k != "rows"} for r in out],
                   ensure_ascii=False, indent=2), encoding="utf-8")
    (OUT / "result-simulate-detail.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nwrote {OUT / 'result-simulate.json'}")
