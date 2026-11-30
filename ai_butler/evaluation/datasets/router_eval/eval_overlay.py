# -*- coding: utf-8 -*-
"""实测 A / B / D 叠加前的三层单项行为。

用法：
    python .tmp/router-eval/eval_overlay.py l1
    python .tmp/router-eval/eval_overlay.py l3
    python .tmp/router-eval/eval_overlay.py l2 [limit]

产出 .tmp/router-eval/result-<stage>.json，供文档引用具体数字。
"""

from __future__ import annotations

import asyncio
import json
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

sys.stdout.reconfigure(encoding="utf-8")

from corpus import CORE, EDGE, EXEMPLARS  # noqa: E402

OUT = Path(__file__).resolve().parent
LABELS = tuple(EXEMPLARS)


def _all_rows() -> list[dict]:
    rows = [{"q": q, "truth": t, "kind": "core"} for q, t in CORE]
    rows += [{"q": q, "truth": t, "kind": "edge", "why": w} for q, t, w in EDGE]
    return rows


def _pct(n: int, d: int) -> float:
    return round(100.0 * n / d, 1) if d else 0.0


# ---------------------------------------------------------------- L1
def stage_l1() -> dict:
    from ai_butler.retrieval.planner import classify

    rows = []
    for row in _all_rows():
        cat, reason, signals = classify(row["q"])
        rows.append({**row, "pred": cat.value, "reason": reason,
                     "hit": cat.value != "unknown"})
    t0 = time.perf_counter()
    for row in _all_rows():
        classify(row["q"])
    per_ms = (time.perf_counter() - t0) * 1000 / len(CORE)

    def summarise(subset: str) -> dict:
        s = [r for r in rows if r["kind"] == subset]
        hit = [r for r in s if r["hit"]]
        ok = [r for r in hit if r["pred"] == r["truth"]]
        return {
            "n": len(s),
            "coverage": _pct(len(hit), len(s)),
            "precision": _pct(len(ok), len(hit)),
            "missed": [(r["q"], r["truth"]) for r in s if not r["hit"]],
            "wrong": [(r["q"], r["truth"], r["pred"], r["reason"])
                      for r in hit if r["pred"] != r["truth"]],
        }

    return {"stage": "l1", "per_call_ms": round(per_ms, 3),
            "core": summarise("core"), "edge": summarise("edge"), "rows": rows}


# ---------------------------------------------------------------- L3
def stage_l3() -> dict:
    from ai_butler.material_center.embedding import BGEEmbedder

    t0 = time.perf_counter()
    emb = BGEEmbedder(Path("models") / "bge-small-zh-v1.5")
    load_s = time.perf_counter() - t0

    back_t0 = time.perf_counter()
    flat: list[tuple[str, list[float]]] = []
    for label, samples in EXEMPLARS.items():
        for vec in emb.encode(list(samples)):
            flat.append((label, vec))
    build_s = time.perf_counter() - back_t0

    def top(text: str) -> tuple[str, float]:
        qv = emb.encode([text])[0]
        best_label, best = "", -1.0
        for label, vec in flat:
            score = sum(x * y for x, y in zip(qv, vec))
            if score > best:
                best_label, best = label, score
        return best_label, best

    rows = []
    for row in _all_rows():
        label, score = top(row["q"])
        rows.append({**row, "pred": label, "score": round(score, 4)})

    # 单句编码延迟（预热后）
    sample = [r["q"] for r in rows[:30]]
    t1 = time.perf_counter()
    for q in sample:
        emb.encode([q])
    encode_ms = (time.perf_counter() - t1) * 1000 / len(sample)

    from ai_butler.retrieval.planner import classify
    l1_hit = {r["q"] for r in rows if classify(r["q"])[0].value != "unknown"}

    thresholds = {}
    for th in (0.62, 0.70, 0.75, 0.80, 0.85):
        def stat(pool: list[dict]) -> dict:
            took = [r for r in pool if r["score"] >= th]
            ok = [r for r in took if r["pred"] == r["truth"]]
            return {"n": len(pool), "coverage": _pct(len(took), len(pool)),
                    "precision": _pct(len(ok), len(took)),
                    "wrong": [(r["q"], r["truth"], r["pred"], r["score"])
                              for r in took if r["pred"] != r["truth"]]}
        core = [r for r in rows if r["kind"] == "core"]
        residual = [r for r in core if r["q"] not in l1_hit]
        thresholds[str(th)] = {"core": stat(core), "after_l1_residual": stat(residual)}

    return {"stage": "l3", "model": emb.name, "dim": emb.dim,
            "load_seconds": round(load_s, 2),
            "index_build_seconds": round(build_s, 2),
            "encode_ms_per_sentence": round(encode_ms, 1),
            "exemplar_count": len(flat),
            "l1_hit_count": len(l1_hit),
            "thresholds": thresholds, "rows": rows}


# ---------------------------------------------------------------- L2
async def stage_l2(limit: int | None = None) -> dict:
    from ai_butler.core.config import Settings
    from ai_butler.infra.llm_gateway import JevClient, LLMGateway

    settings = Settings()
    settings.jev_shadow_mode = False          # 否则一律判 fallback，测不出东西
    settings.jev_enable = True
    settings.jev_fallback_enable = True
    gateway = LLMGateway(settings, redis=None)
    client = JevClient(gateway=gateway, settings=settings)
    model = settings.ollama_model or "qwen2.5vl:3b"

    rows = _all_rows()[:limit] if limit else _all_rows()
    out = []
    for i, row in enumerate(rows, 1):
        t0 = time.perf_counter()
        decision = await client.decide(
            user_id="eval-router", question=row["q"],
            allowed_labels=list(LABELS), model=model)
        elapsed = time.perf_counter() - t0
        reason = decision.reason or ""
        format_fail = "ValueError" in reason
        fault = "调用失败" in reason and not format_fail
        out.append({
            **row,
            "label": decision.label, "confidence": round(decision.confidence, 4),
            "accepted": decision.accepted, "clarify": decision.require_clarification,
            "clarify_category": decision.clarification_category,
            "reason": reason, "format_fail": format_fail, "fault": fault,
            "seconds": round(elapsed, 2),
        })
        print(f"[{i}/{len(rows)}] {row['q'][:22]:<24} -> "
              f"{str(decision.label):<16} {decision.confidence:.2f} "
              f"{'CLARIFY' if decision.require_clarification else ''} "
              f"{'FMT' if format_fail else ''} {elapsed:.1f}s", flush=True)

    def stat(pool: list[dict]) -> dict:
        acc = [r for r in pool if r["accepted"]]
        ok = [r for r in acc if r["label"] == r["truth"]]
        clarify = [r for r in pool if r["clarify"]]
        clarify_ok = [r for r in clarify if r["truth"] == "multi_intent"]
        times = sorted(r["seconds"] for r in pool)
        return {
            "n": len(pool),
            "accept_rate": _pct(len(acc), len(pool)),
            "precision_on_accept": _pct(len(ok), len(acc)),
            "end_to_end_recall": _pct(len(ok), len(pool)),
            "clarify_rate": _pct(len(clarify), len(pool)),
            "clarify_precision": _pct(len(clarify_ok), len(clarify)),
            "format_fail": _pct(sum(r["format_fail"] for r in pool), len(pool)),
            "fault": _pct(sum(r["fault"] for r in pool), len(pool)),
            "p50_s": round(statistics.median(times), 2) if times else None,
            "p90_s": round(times[int(len(times) * 0.9)] if times else 0, 2),
            "max_s": times[-1] if times else None,
        }

    core = [r for r in out if r["kind"] == "core"]
    edge = [r for r in out if r["kind"] == "edge"]
    return {"stage": "l2", "model": model,
            "threshold": settings.jev_confidence_threshold,
            "core": stat(core), "edge": stat(edge), "rows": out}


def main() -> None:
    stage = sys.argv[1] if len(sys.argv) > 1 else "l1"
    if stage == "l1":
        result = stage_l1()
    elif stage == "l3":
        result = stage_l3()
    elif stage == "l2":
        limit = int(sys.argv[2]) if len(sys.argv) > 2 else None
        result = asyncio.run(stage_l2(limit))
    else:
        raise SystemExit(f"unknown stage: {stage}")

    path = OUT / f"result-{stage}.json"
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2),
                    encoding="utf-8")
    brief = {k: v for k, v in result.items() if k != "rows"}
    print("\n" + json.dumps(brief, ensure_ascii=False, indent=2))
    print(f"\nwrote {path}")


if __name__ == "__main__":
    main()
