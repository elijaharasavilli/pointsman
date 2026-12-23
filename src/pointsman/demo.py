"""`pointsman demo`: the real gateway in front of two invented providers that keep failing. No key, no internet."""

from __future__ import annotations

import asyncio
import json
import random
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path

import httpx

from .config import Config, hash_key, parse

dice = random.Random()
KEYS = {"campusbot": "pm-demo-campusbot", "reviews": "pm-demo-reviews", "notebook": "pm-demo-notebook"}
YAML = """
providers:
  north: {{base_url: https://north.demo/v1, api_key: x}}
  coast: {{base_url: https://coast.demo/v1, api_key: x}}
  valley: {{base_url: https://valley.demo/v1, api_key: x}}
routes:
  smart:
    race_after: 2.2
    targets:
      - {{use: north/large, input_price: 2, output_price: 8}}
      - {{use: coast/large, input_price: 1, output_price: 5}}
      - {{use: valley/medium, input_price: 0.4, output_price: 1.6}}
  fast: {{strategy: fastest, targets: [coast/small, north/small]}}
teams:
  campusbot: {{key_hash: "{0}", daily_budget_usd: 0.4}}
  reviews: {{key_hash: "{1}", daily_budget_usd: 0.12, requests_per_minute: 20}}
  notebook: {{key_hash: "{2}"}}
settings: {{database: "{3}", attempt_timeout: 3, max_wait: 4}}
"""
TEXT = "This answer comes from an invented model, but the switch that saved it is real."


def demo_config() -> Config:
    folder = tempfile.mkdtemp(prefix="pointsman-demo-")
    return parse(YAML.format(*(hash_key(k) for k in KEYS.values()), Path(folder, "demo.db").as_posix()))


class _Words(httpx.AsyncByteStream):
    def __init__(self, cut: bool):
        self.cut = cut

    async def __aiter__(self) -> AsyncIterator[bytes]:
        words = TEXT.split(" ")
        for w in words[:2] if self.cut else words:
            yield f"data: {json.dumps({'choices': [{'index': 0, 'delta': {'content': w + ' '}, 'finish_reason': None}]})}\n\n".encode()
            await asyncio.sleep(0.05)
        if not self.cut:
            yield b'data: {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}\n\ndata: [DONE]\n\n'


async def providers(request: httpx.Request) -> httpx.Response:
    """The invented internet. North is the best model and the least reliable one."""
    body = json.loads(request.content)
    north = "north" in request.url.host
    await asyncio.sleep(dice.uniform(0.3, 1.0) * (1.3 if north else 1))
    luck = dice.random() / (1.0 if north else 0.35)
    if luck < 0.13:
        return httpx.Response(429, json={"error": {"message": "Rate limit reached"}}, headers={"retry-after": "9"})
    if luck < 0.28:
        return httpx.Response(503, json={"error": {"message": "The model is overloaded"}})
    if luck < 0.33:
        await asyncio.sleep(10)
    if body.get("stream"):
        return httpx.Response(200, stream=_Words(cut=luck < 0.44), headers={"content-type": "text/event-stream"})
    text = "" if luck < 0.44 else TEXT
    return httpx.Response(200, json={"choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
                                     "usage": {"prompt_tokens": dice.randint(300, 2500), "completion_tokens": dice.randint(80, 700)}})


async def traffic(base_url: str) -> None:
    """Three apps that keep asking."""
    async def one(http: httpx.AsyncClient) -> None:
        team = dice.choices(list(KEYS), [5, 3, 2])[0]
        body = {"model": dice.choice(["smart", "smart", "fast"]), "stream": dice.random() < 0.4, "max_tokens": 300,
                "messages": [{"role": "user", "content": "hello"}]}
        try:
            await http.post("/v1/chat/completions", json=body, headers={"authorization": f"Bearer {KEYS[team]}"})
        except httpx.HTTPError:
            pass

    async with httpx.AsyncClient(base_url=base_url, timeout=60, trust_env=False) as http:
        await asyncio.sleep(1.0)
        running: set[asyncio.Task[None]] = set()
        while True:
            task = asyncio.create_task(one(http))
            running.add(task)
            task.add_done_callback(running.discard)
            await asyncio.sleep(dice.uniform(0.6, 2.2))
