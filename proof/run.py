"""The proof: the same two unprotected apps, crash-tested directly and behind a gateway.

    pip install pointsman[dev]
    python proof/run.py                         # about 10 minutes, free, no internet, no key
    LITELLM=/path/to/litellm python proof/run.py   # also behind LiteLLM, with the same models, timeout and retries
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).parent
OUT = HERE / "out"
AGENTS = {"tool agent": ("tutorial_agent.py", "ANSWER: .*complete"), "streaming chat": ("streaming_agent.py", "ANSWER: .*complete.\nDONE")}
CHAOS = [sys.executable, "-m", "chaosllm"]


def crash_test(name: str, command: str, expect: str, spare: str) -> dict[str, object]:
    report = OUT / f"{name}.json"
    report.unlink(missing_ok=True)
    subprocess.run([*CHAOS, "run", command, "--expect", expect, "-t", "60", "--hang-seconds", "120", "-o", str(report)],
                   env={**os.environ, "SPARE_URL": spare}, stdout=subprocess.DEVNULL, check=False)
    return json.loads(report.read_text(encoding="utf-8"))


def main() -> None:
    OUT.mkdir(exist_ok=True)
    python = f'"{sys.executable}"'
    # "slow_model" with 0 seconds extra is simply a healthy model
    spare = subprocess.Popen([*CHAOS, "serve", "-s", "slow_model", "--slow-seconds", "0", "-p", "8791"], stdout=subprocess.DEVNULL)
    time.sleep(3)
    try:
        for agent, (file, expect) in AGENTS.items():
            slug = file.split("_")[0]
            runs = {"direct": (f'{python} "{HERE / file}"', "")}
            for kind in ["pointsman"] + (["litellm"] if os.environ.get("LITELLM") else []):
                command = f'{python} "{HERE / "behind.py"}" {kind} {file}'
                runs[f"{kind}, healthy second model"] = (command, "http://127.0.0.1:8791/v1")
                runs[f"{kind}, both models broken"] = (command, "")
            for label, (command, url) in runs.items():
                name = f"{slug}-{label.replace(', ', '-').replace(' ', '-')}"
                if "--gate" in sys.argv and label != "pointsman, healthy second model":
                    continue
                if "--missing" in sys.argv and (OUT / f"{name}.json").exists():
                    continue
                r = crash_test(name, command, expect, url)
                print(f"{agent:15} {label:34} {r['score']}", flush=True)
                if "--gate" in sys.argv and r["score"] < 100:
                    sys.exit(f"{agent} must score 100 behind Pointsman")
    finally:
        spare.terminate()


if __name__ == "__main__":
    main()
