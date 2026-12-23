"""How much time does the gateway itself add? The same healthy local model, called directly and through Pointsman."""
import asyncio
import json
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ASK = {"model": "smart", "messages": [{"role": "user", "content": "hi"}]}
REPLY = json.dumps({"choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 1}}).encode()


async def model(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """The smallest possible fake model."""
    try:
        while head := await reader.readuntil(b"\r\n\r\n"):
            size = next(int(h.split(b":")[1]) for h in head.lower().split(b"\r\n") if h.startswith(b"content-length"))
            await reader.readexactly(size)
            writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\ncontent-length: %d\r\n\r\n" % len(REPLY) + REPLY)
    except (asyncio.IncompleteReadError, ConnectionError):
        writer.close()


async def measure(url: str, calls: int, at_once: int) -> tuple[list[float], float]:
    times, gate = [], asyncio.Semaphore(at_once)
    async with httpx.AsyncClient(timeout=30, trust_env=False, limits=httpx.Limits(max_connections=at_once)) as http:
        async def one() -> None:
            async with gate:
                since = time.perf_counter()
                (await http.post(url + "/chat/completions", json=ASK)).raise_for_status()
                times.append((time.perf_counter() - since) * 1000)
        await one()
        times.clear()
        since = time.perf_counter()
        await asyncio.gather(*(one() for _ in range(calls)))
    return times, calls / (time.perf_counter() - since)


async def main() -> None:
    server = await asyncio.start_server(model, "127.0.0.1", 8792)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        config = Path(folder, "p.yaml")
        config.write_text("providers: {a: {base_url: 'http://127.0.0.1:8792/v1'}}\nroutes: {smart: [a/m]}\n"
                          f"settings: {{database: '{Path(folder, 'p.db').as_posix()}'}}\n", encoding="utf-8")
        gateway = subprocess.Popen([sys.executable, "-m", "pointsman", "serve", "-f", str(config), "--port", "8793"], stdout=subprocess.DEVNULL)
        try:
            await asyncio.sleep(4)
            for at_once in (1, 20):
                direct, _ = await measure("http://127.0.0.1:8792/v1", 1000, at_once)
                through, rate = await measure("http://127.0.0.1:8793/v1", 1000, at_once)
                print(f"{at_once:3} at once: direct {statistics.median(direct):.1f} ms, through Pointsman {statistics.median(through):.1f} ms, "
                      f"slowest 1% {sorted(through)[989]:.1f} ms, {rate:.0f} calls a second")
        finally:
            gateway.terminate()
    server.close()


if __name__ == "__main__":
    asyncio.run(main())
