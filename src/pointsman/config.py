"""pointsman.yaml: providers, routes, teams. Every mistake is reported with the place and a way to fix it."""

from __future__ import annotations

import difflib
import hashlib
import os
import re
from dataclasses import dataclass, field, fields
from typing import Any

import yaml

from .rules import Rule, RuleError

DEFAULT_FILE = "pointsman.yaml"
KINDS = ("openai", "anthropic")


class ConfigError(ValueError):
    """The config file has a mistake."""


@dataclass
class Provider:
    """One API account, for example Groq or your own Ollama."""

    name: str
    base_url: str
    kind: str = "openai"  # openai = OpenAI-compatible (Groq, Gemini, Ollama, OpenRouter...), or anthropic
    api_key: str = field(default="", repr=False)
    drop: list[str] = field(default_factory=list)  # request fields this provider rejects
    stream_usage: bool = True  # ask for token counts in streams (stream_options.include_usage)


@dataclass
class Target:
    """One model at one provider: a track a call can take."""

    provider: Provider
    model: str
    input_price: float = 0.0  # USD per million tokens
    output_price: float = 0.0

    @property
    def id(self) -> str:
        return f"{self.provider.name}/{self.model}"

    def cost(self, tokens_in: int, tokens_out: int) -> float:
        return (tokens_in * self.input_price + tokens_out * self.output_price) / 1_000_000


@dataclass
class Route:
    """A name your apps ask for ("smart") and the tracks behind it, best first."""

    name: str
    targets: list[Target]
    strategy: str = "order"  # order | fastest
    kind: str = "chat"  # chat | embeddings
    race_after: float = 0.0  # no answer after this many seconds: also ask the next track, the first answer wins (0 = off)
    rules: list[Rule] = field(default_factory=list)  # what a tool call must fulfil before the app gets it


@dataclass
class Team:
    name: str
    key_hash: str = field(repr=False)
    models: list[str] = field(default_factory=list)  # empty = all routes
    requests_per_minute: int = 0  # 0 = no limit
    tokens_per_minute: int = 0
    daily_budget_usd: float = 0.0
    monthly_budget_usd: float = 0.0


@dataclass
class Settings:
    attempt_timeout: float = 30.0  # seconds one track gets to answer (or to send the first words of a stream)
    idle_timeout: float = 20.0  # longest silence inside a stream
    total_timeout: float = 90.0  # after this the caller gets an error, whatever happens
    max_attempts: int = 6
    max_wait: float = 5.0  # wait this long for a red track to open when nothing else is left
    hold_chars: int = 40  # keep the first words of a stream back until the answer looks healthy
    check_answers: bool = True  # treat blank replies and broken tool calls as failures
    database: str = "pointsman.db"
    redis_url: str = ""  # share limits, budgets and signals between several gateways
    admin_key: str = field(default="", repr=False)
    host: str = "127.0.0.1"
    port: int = 8700


@dataclass
class Config:
    providers: dict[str, Provider]
    routes: dict[str, Route]
    teams: list[Team]
    settings: Settings

    @property
    def targets(self) -> list[Target]:
        seen: dict[str, Target] = {}
        for r in self.routes.values():
            for t in r.targets:
                seen.setdefault(t.id, t)
        return list(seen.values())


def hash_key(key: str) -> str:
    return "sha256:" + hashlib.sha256(key.encode()).hexdigest()


# --------------------------------------------------------------------------- reading


_ENV = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def _expand(value: Any, missing: set[str]) -> Any:
    """${NAME} and ${NAME:-default} from the environment, so no key has to be in the file."""
    if isinstance(value, str):
        def sub(m: re.Match[str]) -> str:
            found = os.environ.get(m[1], m[2])
            if found is None:
                missing.add(m[1])
            return found or ""
        return _ENV.sub(sub, value)
    if isinstance(value, dict):
        return {k: _expand(v, missing) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand(v, missing) for v in value]
    return value


def _take(data: Any, known: list[str], where: str) -> dict[str, Any]:
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"{where} must be a list of name: value lines")
    for key in data:
        if key not in known:
            near = difflib.get_close_matches(str(key), known, 1)
            hint = f"Did you mean '{near[0]}'?" if near else f"Known: {', '.join(known)}."
            raise ConfigError(f"{where}: unknown setting '{key}'. {hint}")
    return data


def _number(data: dict[str, Any], key: str, default: float, where: str) -> Any:
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ConfigError(f"{where}: '{key}' must be a number of at least 0, got {value!r}")
    return value


def _providers(data: Any) -> dict[str, Provider]:
    if not isinstance(data, dict) or not data:
        raise ConfigError("'providers' is missing: name at least one, with its base_url")
    out = {}
    for name, raw in data.items():
        where = f"providers.{name}"
        p = _take(raw, ["base_url", "kind", "api_key", "drop", "stream_usage"], where)
        url, kind = str(p.get("base_url") or ""), p.get("kind", "openai")
        if not url.startswith(("http://", "https://")):
            raise ConfigError(f"{where}: base_url must start with http:// or https://, got {url!r}")
        if kind not in KINDS:
            raise ConfigError(f"{where}: kind must be one of {', '.join(KINDS)}, got {kind!r}")
        out[str(name)] = Provider(str(name), url.rstrip("/"), kind, str(p.get("api_key") or ""),
                                  list(p.get("drop") or []), p.get("stream_usage", True) is True)
    return out


def _target(raw: Any, providers: dict[str, Provider], where: str) -> Target:
    if isinstance(raw, str):
        raw = {"use": raw}
    t = _take(raw, ["use", "input_price", "output_price"], where)
    provider, slash, model = str(t.get("use") or "").partition("/")
    if not slash or not model:
        raise ConfigError(f"{where}: write a target as provider/model, like groq/llama-3.3-70b-versatile")
    if provider not in providers:
        raise ConfigError(f"{where}: there is no provider '{provider}'. You have: {', '.join(providers)}")
    return Target(providers[provider], model, _number(t, "input_price", 0, where), _number(t, "output_price", 0, where))


def _routes(data: Any, providers: dict[str, Provider]) -> dict[str, Route]:
    if not isinstance(data, dict) or not data:
        raise ConfigError("'routes' is missing: name at least one, with its targets")
    out = {}
    for name, raw in data.items():
        where = f"routes.{name}"
        r = _take({"targets": raw} if isinstance(raw, list) else raw, ["targets", "strategy", "kind", "race_after", "rules"], where)
        strategy, kind = r.get("strategy", "order"), r.get("kind", "chat")
        if strategy not in ("order", "fastest"):
            raise ConfigError(f"{where}: strategy must be order or fastest, got {strategy!r}")
        if kind not in ("chat", "embeddings"):
            raise ConfigError(f"{where}: kind must be chat or embeddings, got {kind!r}")
        targets = [_target(t, providers, f"{where}.targets[{i}]") for i, t in enumerate(r.get("targets") or [])]
        if not targets:
            raise ConfigError(f"{where}: needs at least one target")
        if kind == "embeddings":
            _check_embeddings(targets, where)
        out[str(name)] = Route(str(name), targets, strategy, kind, _number(r, "race_after", 0, where),
                               _rules(r.get("rules"), kind, where))
    return out


def _rules(data: Any, kind: str, where: str) -> list[Rule]:
    if data is None:
        return []
    if kind != "chat" or not isinstance(data, list):
        raise ConfigError(f"{where}: rules must be a list, and only chat routes have them")
    out = []
    for i, raw in enumerate(data):
        at = f"{where}.rules[{i}]"
        r = _take(raw, ["tool", "must", "because"], at)
        if not r.get("tool") or not r.get("must"):
            raise ConfigError(f"{at}: needs 'tool' (its name) and 'must' (what has to be true)")
        try:
            out.append(Rule(str(r["tool"]), r["must"], str(r.get("because") or "")))
        except RuleError as e:
            raise ConfigError(f"{at}: {e}") from None
    return out


def _check_embeddings(targets: list[Target], where: str) -> None:
    """Vectors of two different models can't be compared, so failover between models would break every search."""
    if len({t.model.split("/")[-1] for t in targets}) > 1:
        raise ConfigError(f"{where}: an embeddings route must use the same model everywhere. Vectors from different "
                          "models can't be compared, so a switch would silently break your search")
    if any(t.provider.kind == "anthropic" for t in targets):
        raise ConfigError(f"{where}: anthropic has no embeddings API")


def _teams(data: Any, routes: dict[str, Route]) -> list[Team]:
    out = []
    limits = ["requests_per_minute", "tokens_per_minute", "daily_budget_usd", "monthly_budget_usd"]
    for name, raw in _take(data, list(data or {}), "teams").items():
        where = f"teams.{name}"
        t = _take(raw, ["key", "key_hash", "models", *limits], where)
        key, key_hash = str(t.get("key") or ""), str(t.get("key_hash") or "")
        if bool(key) == bool(key_hash):
            raise ConfigError(f"{where}: give key_hash (from 'pointsman key {name}'), or key: ${{SOME_ENV_VARIABLE}}")
        if key_hash and not re.fullmatch(r"sha256:[0-9a-f]{64}", key_hash):
            raise ConfigError(f"{where}: key_hash must look like sha256:... Make one with: pointsman key {name}")
        for m in t.get("models") or []:
            if m not in routes:
                raise ConfigError(f"{where}: there is no route '{m}'. You have: {', '.join(routes)}")
        out.append(Team(str(name), key_hash or hash_key(key), list(t.get("models") or []),
                        **{k: _number(t, k, 0, where) for k in limits}))
    if len({t.key_hash for t in out}) != len(out):
        raise ConfigError("teams: two teams have the same key")
    return out


def _settings(data: Any) -> Settings:
    known = {f.name: f for f in fields(Settings)}
    s = _take(data, list(known), "settings")
    for key, value in s.items():
        want = type(getattr(Settings(), key))
        if want in (int, float):
            _number(s, key, 0, "settings")
        elif not isinstance(value, want):
            raise ConfigError(f"settings: '{key}' must be {'true or false' if want is bool else 'text'}, got {value!r}")
    return Settings(**s)


def parse(text: str) -> Config:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        raise ConfigError(f"not valid YAML{f' (line {mark.line + 1})' if mark else ''}: "
                          f"{getattr(e, 'problem', None) or e}") from None
    missing: set[str] = set()
    data = _take(_expand(data, missing), ["providers", "routes", "teams", "settings"], "the file")
    if missing:
        raise ConfigError(f"these environment variables are not set: {', '.join(sorted(missing))}")
    providers = _providers(data.get("providers"))
    routes = _routes(data.get("routes"), providers)
    return Config(providers, routes, _teams(data.get("teams"), routes), _settings(data.get("settings")))


def load(path: str) -> Config:
    try:
        with open(path, encoding="utf-8-sig") as f:
            return parse(f.read())
    except FileNotFoundError:
        raise ConfigError(f"{path} not found. Create one with: pointsman init") from None
    except ConfigError as e:
        raise ConfigError(f"{path}: {e}") from None
