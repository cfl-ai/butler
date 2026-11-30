# -*- coding: utf-8 -*-
"""真进程端到端验收：真实模型 + 真实路由 + 真实 SSE 链路。

验的是「接上以后能不能跑」，不是「跑得准不准」：
* L1 命中 → 直接规划、真模型作答、`done.intent_layer == hard_rule`；
* L1 未命中 → L3 向量 / L2 云端模型介入，`intent_layer` 要如实反映走完的层；
* JEV-003：模型要求澄清时链路暂停分发（`clarify` 事件，不出 `chunk`）。

配置：`LLM_PROVIDER_ORDER=deepseek`（L2 走云端），
回答仍按用户的模型绑定走（默认 `local-vl` → 本机 ollama），两条路互不影响。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import fakeredis.aioredis                       # noqa: E402
import httpx                                     # noqa: E402

from ai_butler.app import create_app            # noqa: E402
from ai_butler.core.config import Settings      # noqa: E402

QUERIES = (
    "公司年假几天",              # L1 命中 fact_question
    "有没有便宜点的",             # L1 未命中 → L3 / L2
)


def build_settings(root: Path) -> Settings:
    return Settings(
        environment="dev",
        storage_root=str(root / "storage"),
        account_store_root=str(root / "accounts"),
        wiki_root=str(root / "wiki"),
        llm_provider_order="deepseek",
        deepseek_api_key=os.environ.get("DEEPSEEK_API_KEY", ""),
        jev_shadow_mode=False,          # 关影子才能看到 L2 真决策
        jev_allow_clarify=True,
        chat_verify_enable=False,
        search_reranker_enable=False,
    )


async def main() -> None:
    root = Path(".tmp/smoke-router")
    root.mkdir(parents=True, exist_ok=True)
    settings = build_settings(root)
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    app = create_app(settings, redis=redis)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        guest = (await client.post("/api/session/guest", json={})).json()
        headers = {"authorization": "Bearer " + guest["token"]}
        for query in QUERIES:
            print(f"\n=== {query} ===")
            events: list[dict] = []
            async with client.stream("POST", "/api/chat/stream", headers=headers,
                                     json={"utterance": query}) as response:
                if response.status_code != 200:
                    print("  HTTP", response.status_code, (await response.aread())[:200])
                    continue
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    payload = json.loads(line[5:].strip())
                    events.append(payload)
                    kind = payload["type"]
                    if kind == "plan":
                        data = payload["data"]
                        print(f"  plan: category={data['category']} "
                              f"decided_by={data['decided_by']}")
                        print(f"        intent={data.get('intent')}")
                    elif kind == "chunk":
                        print(f"  chunk: {payload['text'][:60]}")
                    elif kind == "clarify":
                        print(f"  clarify: {payload['text']}")
                    elif kind == "error":
                        print(f"  error: {payload.get('data')} {payload['text'][:80]}")
                    elif kind == "done":
                        data = payload["data"]
                        print(f"  done: intent_layer={data.get('intent_layer')} "
                              f"tools={data.get('tools')} "
                              f"notes={data.get('notes')}")
            print(f"  （{len(events)} 个事件）")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(main())
