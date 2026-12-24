"""pointsman demo | init | key | check | serve | stats"""

from __future__ import annotations

import argparse
import asyncio
import os
import secrets
import sys
import time

from . import __version__
from .config import DEFAULT_FILE, Config, ConfigError, hash_key, load

TEMPLATE = """# Pointsman: apps ask for a route ("smart"), and the first healthy model behind it answers.
# Keys come from environment variables. Never write a key into this file.

providers:
  gemini:
    base_url: https://generativelanguage.googleapis.com/v1beta/openai
    api_key: ${GEMINI_API_KEY}
  groq:
    base_url: https://api.groq.com/openai/v1
    api_key: ${GROQ_API_KEY}
  # claude:
  #   kind: anthropic
  #   base_url: https://api.anthropic.com/v1
  #   api_key: ${ANTHROPIC_API_KEY}
  # laptop:                                   # Ollama, free and offline
  #   base_url: http://localhost:11434/v1

routes:
  smart:                                      # best first; use the model names of your own accounts
    - gemini/gemini-3.8-flash
    - groq/openai/gpt-oss-120b
  fast:
    strategy: fastest                         # the one that has been answering quickest
    targets:
      - groq/openai/gpt-oss-20b
      - {use: gemini/gemini-3.5-flash-lite, input_price: 0, output_price: 0}   # USD per million tokens

  # checked:                                  # rules for tool calls, the app sends the facts with extra_body
  #   targets: [gemini/gemini-3.8-flash, groq/openai/gpt-oss-120b]
  #   rules:
  #     - {tool: refund, must: "amount <= 500 and order_id in facts.my_orders", because: "not your order"}

# Without teams only this computer can call the gateway. Make a key with: pointsman key campusbot
# teams:
#   campusbot:
#     key_hash: sha256:...
#     requests_per_minute: 30
#     daily_budget_usd: 0.50

settings:
  attempt_timeout: 30        # seconds one model gets before the next one is tried
"""


def cmd_init(a: argparse.Namespace) -> int:
    if os.path.exists(a.file) and not a.force:
        print(f"error: {a.file} already exists (use --force to overwrite)", file=sys.stderr)
        return 2
    with open(a.file, "w", encoding="utf-8") as f:
        f.write(TEMPLATE)
    print(f"created {a.file}\n\nNext: set GEMINI_API_KEY and GROQ_API_KEY, check the model names, then run\n"
          "  pointsman check\n  pointsman serve")
    return 0


def cmd_key(a: argparse.Namespace) -> int:
    key = "pm-" + secrets.token_urlsafe(24)
    print(f"Key for {a.team} (shown only once, give it to the app as its OPENAI_API_KEY):\n\n  {key}\n\n"
          f"Put this under 'teams' in {DEFAULT_FILE}. It is only a fingerprint, so it is safe to commit:\n\n"
          f"  {a.team}:\n    key_hash: {hash_key(key)}\n    requests_per_minute: 30")
    return 0


async def _ping(config: Config) -> int:
    from .answers import check
    from .failures import Failure
    from .upstream import Upstream
    up, bad = Upstream(config.settings), 0
    kinds = {t.id: r.kind for r in config.routes.values() for t in r.targets}
    for t in config.targets:
        since = time.monotonic()
        try:
            if kinds[t.id] == "embeddings":
                await up.embeddings(t, {"input": "hello"}, 20)
            else:
                body = {"messages": [{"role": "user", "content": "Reply with the word ok."}], "max_tokens": 1000}  # models that think first need room
                check(await up.chat(t, body, 20), body)
            print(f"  green  {t.id}  ({time.monotonic() - since:.1f} s)")
        except Failure as f:
            bad += 1
            print(f"  red    {t.id}  {f}")
    await up.close()
    return bad


def cmd_check(a: argparse.Namespace) -> int:
    config = load(a.file)
    print(f"{a.file} is valid: {len(config.providers)} provider(s), {len(config.routes)} route(s), {len(config.teams)} team(s).")
    if a.no_calls:
        return 0
    print("Asking every model one short question:")
    bad = asyncio.run(_ping(config))
    print("All tracks are open." if not bad else f"{bad} of {len(config.targets)} did not answer.")
    return 1 if bad else 0


def cmd_serve(a: argparse.Namespace) -> int:
    import uvicorn

    from .app import Gateway, create_app
    config = load(a.file)
    host, port = a.host or config.settings.host, a.port or config.settings.port
    if host not in ("127.0.0.1", "localhost") and not config.settings.admin_key:
        print("note: settings.admin_key is not set, so the board and /metrics only open on this computer.")
    print(f"Pointsman {__version__}\n\n  apps use   OPENAI_BASE_URL=http://{host}:{port}/v1\n  the board  http://{host}:{port}\n"
          f"  models     {', '.join(config.routes)}\n")
    uvicorn.run(create_app(Gateway(config)), host=host, port=port, log_level="warning", access_log=False)
    return 0


def cmd_demo(a: argparse.Namespace) -> int:
    import httpx
    import uvicorn

    from . import demo
    from .app import Gateway, create_app

    async def run() -> None:
        gateway = Gateway(demo.demo_config(), transport=httpx.MockTransport(demo.providers))
        gateway.public_board = True
        server = uvicorn.Server(uvicorn.Config(create_app(gateway), host=a.host, port=a.port, log_level="warning", access_log=False))
        apps = asyncio.create_task(demo.traffic(f"http://127.0.0.1:{a.port}"))
        try:
            await server.serve()
        finally:
            apps.cancel()
    print(f"The real gateway, with invented models that keep failing. Open http://127.0.0.1:{a.port}  (Ctrl+C to stop)")
    asyncio.run(run())
    return 0


def cmd_stats(a: argparse.Namespace) -> int:
    from .register import Register
    config = load(a.file)
    r = Register(config.settings.database)
    t = r.totals(time.time() - a.hours * 3600)
    r.close()
    print(f"Last {a.hours:g} hours: {t['calls']} calls, {t['answered']} answered, {t['saved']} of them saved by a switch, "
          f"{t['refused']} over a limit.\n{t['tokens']} tokens, ${t['cost']:.4f}, median {t['median_seconds']:.2f} s.")
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pointsman", description="An LLM gateway that switches your calls to a working model.")
    p.add_argument("--version", action="version", version=f"pointsman {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)
    file = argparse.ArgumentParser(add_help=False)
    file.add_argument("-f", "--file", default=DEFAULT_FILE, help=f"the config file (default: {DEFAULT_FILE})")
    d = sub.add_parser("demo", help="see it work now: no key, no internet")
    d.add_argument("--host", default="127.0.0.1", help="0.0.0.0 to show the demo to everybody, for example on Render")
    d.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8700)))
    i = sub.add_parser("init", parents=[file], help="write a first pointsman.yaml")
    i.add_argument("--force", action="store_true", help="overwrite an existing file")
    k = sub.add_parser("key", help="make a key for a team")
    k.add_argument("team")
    c = sub.add_parser("check", parents=[file], help="check the file and ask every model one question")
    c.add_argument("--no-calls", action="store_true", help="only read the file")
    s = sub.add_parser("serve", parents=[file], help="start the gateway")
    s.add_argument("--host")
    s.add_argument("--port", type=int)
    t = sub.add_parser("stats", parents=[file], help="numbers from the register")
    t.add_argument("--hours", type=float, default=24)
    return p


COMMANDS = {"demo": cmd_demo, "init": cmd_init, "key": cmd_key, "check": cmd_check, "serve": cmd_serve, "stats": cmd_stats}


def main(argv: list[str] | None = None) -> int:
    a = parser().parse_args(argv)
    try:
        return COMMANDS[a.cmd](a)
    except (ConfigError, RuntimeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
