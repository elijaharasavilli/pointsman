"""Config file, board, metrics, traces, privacy and the command line."""
import json
import sqlite3

import pytest
from conftest import ASK, YAML, completion

from pointsman import cli
from pointsman import config as C
from pointsman.telemetry import Tracer

SMALL = "providers: {a: {base_url: http://a}}\nroutes: {r: [a/m]}\n"


@pytest.mark.parametrize("text, message", [
    ("providers: [", "not valid YAML"), ("{}", "'providers' is missing"), ("provider: {}", "Did you mean 'providers'"),
    ("providers: {a: {base_url: ftp://x}}\nroutes: {}", "base_url must start"), ("providers: {a: {base_url: http://a}}", "'routes' is missing"),
    (SMALL.replace("a/m", "b/m"), "no provider 'b'"), (SMALL.replace("a/m", "m"), "provider/model"),
    (SMALL + "teams: {t: {}}", "give key_hash"), (SMALL + "teams: {t: {key: x, models: [q]}}", "no route 'q'"),
    (SMALL + "teams: {t: {key: x}, u: {key: x}}", "same key"), (SMALL + "settings: {max_wait: soon}", "'max_wait' must be a number"),
    (SMALL + "settings: {check_answers: 1}", "true or false"), (SMALL + "settings: {admin_key: '${NOPE_X}'}", "not set: NOPE_X"),
    ("providers: {a: {base_url: http://a}}\nroutes: {r: {kind: embeddings, targets: [a/m, a/n]}}", "same model")])
def test_mistakes_in_the_file_are_explained(text, message):
    with pytest.raises(C.ConfigError, match=message):
        C.parse(text)


def test_keys_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("SOME_KEY", "secret-1")
    c = C.parse("providers: {a: {base_url: http://a, api_key: '${SOME_KEY}'}, b: {base_url: 'http://${HOST_X:-local}'}}\nroutes: {r: [a/m, b/x/y]}")
    assert c.providers["a"].api_key == "secret-1" and c.providers["b"].base_url == "http://local"
    assert c.routes["r"].targets[1].model == "x/y"
    assert "secret-1" not in repr(c)


def test_template_is_valid(monkeypatch):
    for k in ("GEMINI_API_KEY", "GROQ_API_KEY"):
        monkeypatch.setenv(k, "x")
    c = C.parse(cli.TEMPLATE)
    assert c.routes["smart"].targets[1].model == "openai/gpt-oss-120b" and c.routes["fast"].strategy == "fastest"


def test_board_and_metrics(start, world):
    world.one, world.two = [(503, "x")], [completion("hi")]
    c = start()
    c.post("/v1/chat/completions", json=ASK)
    c.gw.register.flush()
    s = c.get("/api/state").json()
    assert s["totals"]["calls"] == s["totals"]["saved"] == 1
    assert {t["id"]: t["signal"] for t in s["tracks"]}["one/big"] == "amber" and s["recent"][0]["saved"]
    m = c.get("/metrics").text
    assert 'pointsman_attempts_total{result="server",target="one/big"} 1.0' in m and "pointsman_saved_calls_total" in m
    assert 'pointsman_signal{target="one/big"} 1.0' in m
    assert "<title>Pointsman" in c.get("/").text and c.get("/health").json()["open_tracks"] == 7


def test_only_this_computer_or_the_admin_key(start, world):
    world.one = [completion("hi")]
    c = start()
    for headers in ({"x-forwarded-for": "1.2.3.4"}, {"origin": "https://evil.example"}, {"host": "evil.example"}):
        assert c.post("/v1/chat/completions", json=ASK, headers=headers).status_code == 401
        assert c.get("/api/state", headers=headers).status_code == 401
    assert c.get("/api/state", headers={"origin": "http://localhost:8700", "host": "localhost:8700"}).status_code == 200
    c = start(YAML.replace("max_wait: 0", "max_wait: 0, admin_key: boss"))
    assert c.get("/api/state").status_code == 401
    assert c.get("/api/state?key=boss").status_code == c.get("/metrics", headers={"authorization": "Bearer boss"}).status_code == 200


def test_prompts_are_never_written_down(start, world, tmp_path):
    world.one = [completion("a private answer")]
    c = start()
    c.post("/v1/chat/completions", json={**ASK, "messages": [{"role": "user", "content": "my private question"}]})
    c.gw.register.flush()
    raw = (tmp_path / "p.db").read_bytes()
    assert b"private" not in raw
    [row] = sqlite3.connect(tmp_path / "p.db").execute("SELECT route, target, status, attempts FROM calls").fetchall()
    assert row[:3] == ("smart", "one/big", 200) and json.loads(row[3])[0]["result"] == "ok"


def test_traces():
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from pointsman.register import Call
    out, provider = InMemorySpanExporter(), TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(out))
    Tracer(provider).record(Call("1", "t", "smart", target="two/big", status=200, seconds=1.5, attempts=[
        {"target": "one/big", "result": "server", "detail": "x", "seconds": 0.5}, {"target": "two/big", "result": "ok", "detail": "", "seconds": 1.0}]))
    [span] = out.get_finished_spans()
    assert len(span.events) == 2 and span.attributes["gen_ai.response.model"] == "two/big"
    assert span.end_time - span.start_time == 1_500_000_000


@pytest.mark.parametrize("body", [b"{", b"[]", b'{"model": "smart"}', b'{"model": "smart", "messages": []}'])
def test_bad_requests(start, body):
    r = start().post("/v1/chat/completions", content=body)
    assert r.status_code == 400 and r.json()["error"]["type"] == "pointsman_error"


def test_command_line(tmp_path, capsys, monkeypatch):
    f = tmp_path / "p.yaml"
    assert cli.main(["init", "-f", str(f)]) == 0 and cli.main(["init", "-f", str(f)]) == 2
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    assert cli.main(["check", "-f", str(f)]) == 2
    assert "GEMINI_API_KEY, GROQ_API_KEY" in capsys.readouterr().err
    assert cli.main(["key", "bot"]) == 0
    out = capsys.readouterr().out
    key = next(w for w in out.split() if w.startswith("pm-"))
    assert C.hash_key(key) in out
    f.write_text(f"providers: {{a: {{base_url: 'http://127.0.0.1:9'}}}}\nroutes: {{r: [a/m]}}\nsettings: {{database: '{(tmp_path / 'x.db').as_posix()}'}}\n")
    assert cli.main(["check", "-f", str(f), "--no-calls"]) == 0 and cli.main(["check", "-f", str(f)]) == 1
    assert "red    a/m" in capsys.readouterr().out
    assert cli.main(["stats", "-f", str(f)]) == 0


def test_demo_works_without_anything(world):
    """The invented providers behind `pointsman demo`, called through the real gateway."""
    import httpx
    from fastapi.testclient import TestClient

    from pointsman import demo
    from pointsman.app import Gateway, create_app
    with TestClient(create_app(Gateway(demo.demo_config(), transport=httpx.MockTransport(demo.providers)))) as c:
        r = c.post("/v1/chat/completions", json={"model": "smart", "messages": [{"role": "user", "content": "x"}]},
                   headers={"authorization": "Bearer pm-demo-notebook"})
        assert r.status_code == 200 and "invented model" in r.json()["choices"][0]["message"]["content"]


def test_docker_config_is_valid(monkeypatch):
    from pathlib import Path
    for k in ("GEMINI_API_KEY", "GROQ_API_KEY", "MY_APP_KEY", "POINTSMAN_ADMIN_KEY"):
        monkeypatch.setenv(k, "x")
    c = C.load(str(Path(__file__).parent.parent / "deploy" / "pointsman.yaml"))
    assert c.settings.redis_url and c.teams[0].key_hash == C.hash_key("x")


def test_a_broken_disk_does_not_stop_the_register(tmp_path):
    from pointsman.register import Call, Register
    path = str(tmp_path / "r.db")
    old = Register(path)
    old.add(Call("old", "t", "smart", status=200, at=1.0))
    old.close()
    r = Register(path)
    r.flush()
    assert r.totals(0)["calls"] == 0  # older than 30 days: gone
    with sqlite3.connect(path) as db:
        db.execute("ALTER TABLE calls RENAME TO away")
    r.add(Call("a", "t", "smart", status=200))
    r.flush()
    assert r.lost == 1
    with sqlite3.connect(path) as db:
        db.execute("ALTER TABLE away RENAME TO calls")
    r.add(Call("b", "t", "smart", status=200))
    r.flush()
    totals = r.totals(0)
    assert (totals["calls"], totals["answered"], totals["saved"], totals["median_seconds"]) == (1, 1, 0, 0.0)
    r.close()
