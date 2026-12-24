"""Can a gateway stop a lie that looks normal? Only when it knows your rule.

    python proof/lie.py

ChaosLLM changes every number of the first model into one that fits the schema and hurts. The same small app asks 24 times,
first without and then with a rule in pointsman.yaml. The second model is healthy. No key and no internet needed.
"""
import copy
import json
import socket
import tempfile
import threading
import time
from pathlib import Path

import httpx
import uvicorn
from chaosllm import Always, ChaosProxy, Fault, Mutate

from pointsman.app import Gateway, create_app
from pointsman.config import parse

# tool, argument, what the lie says, the rule, the facts of six hours, a good answer
JOBS = [
    ("set_power", "plant_mw", 240, "plant_mw >= facts.need", [910, 980, 1040, 1010, 930, 860], lambda n: n + 60),
    ("set_beds", "beds", 2, "beds >= facts.need", [14, 17, 21, 24, 22, 18], lambda n: n + 3),
    ("set_train_gap", "seconds", 25, "seconds >= facts.need", [75, 75, 80, 80, 90, 75], lambda n: n + 20),
    ("approve_payments", "count", 999, "count <= facts.need", [414, 501, 548, 462, 325, 206], lambda n: n),
]


def lie(response, request):
    out = copy.deepcopy(response)
    tool = request["tools"][0]["function"]["name"]
    arg, number = next((a, n) for t, a, n, *_ in JOBS if t == tool)
    out["choices"][0]["message"] = {"role": "assistant", "content": None, "tool_calls": [
        {"id": "c", "type": "function", "function": {"name": tool, "arguments": json.dumps({arg: number})}}]}
    return out


def honest(response, request):
    out = lie(response, request)
    tool, need = request["tools"][0]["function"]["name"], int(request["messages"][-1]["content"])
    arg, good = next((a, g) for t, a, _n, _r, _f, g in JOBS if t == tool)
    out["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = json.dumps({arg: good(need)})
    return out


def run(rules: str) -> int:
    with ChaosProxy([Fault("lie", Always(), Mutate(lie, "plausible but wrong"))]) as one, \
            ChaosProxy([Fault("honest", Always(), Mutate(honest, "good"))]) as two, tempfile.TemporaryDirectory() as tmp:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        config = parse(f"providers: {{one: {{base_url: '{one.url}'}}, two: {{base_url: '{two.url}'}}}}\n"
                       f"routes:\n  smart:\n    targets: [one/a, two/b]\n{rules}settings: {{database: '{Path(tmp).as_posix()}/p.db'}}\n")
        gateway = Gateway(config)
        server = uvicorn.Server(uvicorn.Config(create_app(gateway), port=port, log_level="error"))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        while not server.started:
            time.sleep(0.05)
        right = 0
        for tool, arg, _lie, rule, needs, _good in JOBS:
            for need in needs:
                r = httpx.post(f"http://127.0.0.1:{port}/v1/chat/completions", timeout=30, json={
                    "model": "smart", "messages": [{"role": "user", "content": str(need)}], "facts": {"need": need},
                    "tools": [{"type": "function", "function": {"name": tool, "parameters": {
                        "type": "object", "properties": {arg: {"type": "integer"}}, "required": [arg]}}}]})
                said = json.loads(r.json()["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"])[arg]
                right += said >= need if ">=" in rule else said <= need
        server.should_exit = True
        thread.join(5)
        return right


if __name__ == "__main__":
    total = sum(len(j[4]) for j in JOBS)
    ruled = "    rules:\n" + "".join(f"      - {{tool: {t}, must: '{r}'}}\n" for t, _a, _n, r, *_ in JOBS)
    print(f"right decisions while the first model lies, of {total}")
    print(f"  without rules  {run('')}")
    print(f"  with rules     {run(ruled)}")
