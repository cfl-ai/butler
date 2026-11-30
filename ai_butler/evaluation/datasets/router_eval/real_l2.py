# -*- coding: utf-8 -*-
"""用**真实云端模型**重跑 Jev 层（L2），验证 E-78 / E-79 / E-80。

为什么必须重跑
--------------
此前 62 句的实测用的是本机 `qwen2.5vl:3b`，结论已如实标注「云端未验证」。
云端换成 deepseek-chat 后，三件事都可能有不同答案：

* E-78：64 token 够不够（强模型是否会像 3B 那样复述候选标签）
* E-79：自报置信度是否有区分度（3B 恒在 0.90~0.95，0.82 阈值形同虚设）
* E-80：澄清是否仍误报（3B 对「信息不足」发澄清，6/6 全错）

三组配置全部走**生产代码路径**（`JevClient.decide`），只换模型与开关。

用法
----
    set DEEPSEEK_API_KEY=sk-...
    python .tmp/router-eval/real_l2.py
"""

from __future__ import annotations

import asyncio
import json
import os
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from ai_butler.core.config import Settings                      # noqa: E402
from ai_butler.infra.llm_gateway import JevClient, LLMGateway    # noqa: E402
from ai_butler.scheduler.intent_wiring import INTENT_LABELS      # noqa: E402
from corpus import CORE, EDGE                                    # noqa: E402

OUT = Path(__file__).resolve().parent
MODEL = "deepseek-chat"
CONCURRENCY = 4

ROWS: list[tuple[str, str, str]] = (
    [(q, label, "core") for q, label in CORE]
    + [(q, label, "edge") for q, label, _why in EDGE]
)


def _settings(**overrides) -> Settings:
    base = {
        "llm_provider_order": "deepseek",
        "deepseek_model": MODEL,
        "deepseek_api_key": os.environ.get("DEEPSEEK_API_KEY", ""),
        "jev_shadow_mode": False,          # 影子态不产出决策，测不了
        "jev_confidence_threshold": 0.82,  # 【八】冻结值
        "llm_timeout_seconds": 60.0,
    }
    base.update(overrides)
    return Settings(**base)


async def _one(client: JevClient, question: str, sem: asyncio.Semaphore) -> dict:
    async with sem:
        started = time.perf_counter()
        try:
            decision = await client.decide(
                user_id="eval-deepseek", question=question,
                allowed_labels=INTENT_LABELS, model=MODEL)
        except Exception as exc:                     # noqa: BLE001
            return {"q": question, "error": f"{type(exc).__name__}: {exc}",
                    "elapsed": time.perf_counter() - started}
        return {
            "q": question,
            "label": decision.label,
            "confidence": decision.confidence,
            "source": decision.source,
            "clarify": decision.require_clarification,
            "reason": decision.reason,
            "elapsed": time.perf_counter() - started,
        }


async def run_config(name: str, **overrides) -> dict:
    settings = _settings(**overrides)
    gateway = LLMGateway(settings, redis=None)
    client = JevClient(gateway, settings)
    sem = asyncio.Semaphore(CONCURRENCY)

    started = time.perf_counter()
    rows = await asyncio.gather(*[_one(client, q, sem) for q, _l, _k in ROWS])
    wall = time.perf_counter() - started

    by_q = {r["q"]: r for r in rows}
    summary = {"config": name, "max_tokens": settings.jev_max_tokens,
               "allow_clarify": settings.jev_allow_clarify,
               "wall_seconds": round(wall, 1), "n": len(ROWS)}

    seen = [r for r in rows if "error" not in r]
    errors = [r for r in rows if "error" in r]
    summary["decided"] = len(seen)
    summary["errors"] = len(errors)
    summary["error_samples"] = [r["error"] for r in errors[:3]]

    # 只有 source=jev 才是「采用了模型的判定」；fallback 是各种降级
    adopted = [r for r in seen if r["source"] == "jev"]
    summary["adopted"] = len(adopted)
    summary["clarified"] = sum(1 for r in seen if r["clarify"])

    lat = sorted(r["elapsed"] for r in seen)
    if lat:
        summary["p50_s"] = round(statistics.median(lat), 2)
        summary["p90_s"] = round(lat[int(len(lat) * 0.9)], 2)

    conf = sorted(r["confidence"] for r in seen if r["confidence"] > 0)
    if conf:
        summary["conf_min"] = round(conf[0], 3)
        summary["conf_median"] = round(statistics.median(conf), 3)
        summary["conf_max"] = round(conf[-1], 3)
        summary["conf_distinct"] = len({round(c, 2) for c in conf})
        summary["conf_above_threshold"] = sum(1 for c in conf if c >= 0.82)

    per_kind: dict[str, dict[str, int]] = {}
    accuracy = {"all": [0, 0], "core": [0, 0], "edge": [0, 0]}
    for q, truth, kind in ROWS:
        row = by_q.get(q, {})
        pred = row.get("label") if row.get("source") == "jev" else None
        ok = int(pred == truth)
        accuracy["all"][0] += ok
        accuracy["all"][1] += 1
        accuracy[kind][0] += ok
        accuracy[kind][1] += 1
        bucket = per_kind.setdefault(truth, {"n": 0, "ok": 0})
        bucket["n"] += 1
        bucket["ok"] += ok

    summary["accuracy"] = {k: f"{v[0]}/{v[1]} = {100.0 * v[0] / v[1]:.1f}%"
                           for k, v in accuracy.items()}
    summary["by_truth"] = {k: f"{v['ok']}/{v['n']}" for k, v in sorted(per_kind.items())}
    summary["rows"] = [
        {"q": q, "truth": truth, "kind": kind,
         "label": by_q.get(q, {}).get("label"),
         "source": by_q.get(q, {}).get("source"),
         "confidence": by_q.get(q, {}).get("confidence"),
         "clarify": by_q.get(q, {}).get("clarify"),
         "error": by_q.get(q, {}).get("error"),
         "reason": by_q.get(q, {}).get("reason")}
        for q, truth, kind in ROWS
    ]
    return summary


async def main() -> None:
    if not os.environ.get("DEEPSEEK_API_KEY"):
        raise SystemExit("需要 DEEPSEEK_API_KEY 环境变量")

    configs = [
        ("A 现状：64 token / 采信澄清", {"jev_max_tokens": 64, "jev_allow_clarify": True}),
        ("B 修截断：256 token / 采信澄清", {"jev_max_tokens": 256, "jev_allow_clarify": True}),
        ("C 本轮上线：256 token / 不采信澄清", {"jev_max_tokens": 256,
                                                "jev_allow_clarify": False}),
    ]

    out = []
    for name, kwargs in configs:
        result = await run_config(name, **kwargs)
        out.append(result)
        print(f"{name:<34} 决策 {result['decided']}/{result['n']}  "
              f"采用 {result['adopted']}  澄清 {result['clarified']}  "
              f"总准 {result['accuracy']['all']}  "
              f"P50 {result.get('p50_s')}s")
        if result["error_samples"]:
            print("   错误样例:", result["error_samples"])
        print(f"   置信区间 {result.get('conf_min')} ~ {result.get('conf_max')} "
              f"中位 {result.get('conf_median')} "
              f"≥0.82 的 {result.get('conf_above_threshold')} 条")

    (OUT / "result-real-l2.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nwrote {OUT / 'result-real-l2.json'}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(main())
