"""Start a gateway in front of the broken API, then run the agent through it.

ChaosLLM runs this file and sets OPENAI_BASE_URL to its own proxy, which breaks the calls. That proxy is the first
provider of the gateway. The second one is a healthy model (SPARE_URL), or the same broken one when SPARE_URL is empty.
"""
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).parent
KEY = "sk-proof-only-0123456789abcdef"
POINTSMAN = """
providers:
  first: {{base_url: "{first}", api_key: x}}
  spare: {{base_url: "{spare}", api_key: x}}
routes:
  smart: [first/gpt-4o-mini, spare/spare-model]
settings: {{attempt_timeout: 5, database: "{folder}/p.db", max_wait: 15}}
"""
LITELLM = """
model_list:
  - {{model_name: smart, litellm_params: {{model: openai/gpt-4o-mini, api_base: "{first}", api_key: x}}}}
  - {{model_name: spare, litellm_params: {{model: openai/spare-model, api_base: "{spare}", api_key: x}}}}
router_settings:
  num_retries: 2
  timeout: 5
  stream_timeout: 5
  fallbacks: [{{smart: [spare]}}]
  context_window_fallbacks: [{{smart: [spare]}}]
"""


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def main() -> int:
    kind, agent = sys.argv[1], HERE / sys.argv[2]
    first, port = os.environ["OPENAI_BASE_URL"], free_port()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        config = Path(folder, "config.yaml")
        text = (POINTSMAN if kind == "pointsman" else LITELLM).format(
            first=first, spare=os.environ.get("SPARE_URL") or first, folder=Path(folder).as_posix())
        config.write_text(text, encoding="utf-8")
        command, health = ([sys.executable, "-m", "pointsman", "serve", "-f", str(config), "--port", str(port)], "/health")
        if kind == "litellm":
            command = [os.environ["LITELLM"], "--config", str(config), "--port", str(port), "--host", "127.0.0.1"]
            health = "/health/liveliness"
        with open(Path(folder, "log.txt"), "wb") as log:
            clean = {k: v for k, v in os.environ.items() if not k.startswith("OPENAI_")}
            clean["LITELLM_MASTER_KEY"] = KEY  # LiteLLM does not start without one
            gateway = subprocess.Popen(command, stdout=log, stderr=log, env=clean)
        try:
            for _ in range(400):
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}{health}", timeout=1).close()  # noqa: S310
                    break
                except OSError:
                    time.sleep(0.1)
            return subprocess.run([sys.executable, str(agent)], env={
                **os.environ, "OPENAI_BASE_URL": f"http://127.0.0.1:{port}/v1", "OPENAI_API_KEY": KEY, "AGENT_MODEL": "smart"}).returncode
        finally:
            gateway.terminate()
            gateway.wait(10)


if __name__ == "__main__":
    sys.exit(main())
