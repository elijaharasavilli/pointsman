<div align="center">

# Pointsman

<img src="https://raw.githubusercontent.com/elijaharasavilli/pointsman/main/docs/board.png" alt="The live board: a railway track panel where failing models show a red signal and calls switch to another track" width="100%" />

**An LLM gateway that switches your calls to a working model.**
Your app asks for `smart`. Pointsman finds a model that is healthy, checks that the answer is usable, and only then sends it on.

**[See the live demo](https://pointsman.onrender.com)** (free server: the first visit can take a minute to wake up)

[![CI](https://github.com/elijaharasavilli/pointsman/actions/workflows/ci.yml/badge.svg)](https://github.com/elijaharasavilli/pointsman/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.10%2B-12352b)
![License](https://img.shields.io/badge/license-MIT-12352b)

</div>

https://github.com/user-attachments/assets/ad37f74a-2ae7-448b-81d3-f77236708bcd

## Install and run it in ten seconds

No key and no internet needed. The gateway is real, the models behind it are invented and fail on purpose.

```bash
pip install pointsman          # or the newest code: pip install git+https://github.com/elijaharasavilli/pointsman
pointsman demo        # then open http://127.0.0.1:8700
```

## Why

All my AI projects run on free model tiers, so I wrote the same fallback code four times: wait on a 429, try the next
model on a 503, notice a retired model. Pointsman is that code once, outside the apps, with the parts I never had time for.

The part I care about most: **an HTTP 200 is not yet an answer.** Models also return blank replies, tool calls with cut-off JSON,
calls to tools you never offered, and "JSON" that does not fit your schema. Pointsman treats those as failures and asks the next model.

## Used for real

Every AI call of my live project [Ask India's Data](https://ask-indias-data.onrender.com) goes through Pointsman.
Its [public page](https://ask-indias-data.onrender.com/?switches) shows the real numbers, good or bad: calls saved by a switch, calls lost, speed and which model answered.

## Does it work? I tried to break it

My other project, [ChaosLLM](https://github.com/elijaharasavilli/chaosllm), breaks the AI API on purpose and scores the app from 0 to 100.
I took two small apps with **no error handling at all** and changed nothing but their base URL.

| The same app, unchanged | Tool agent | Streaming chat |
|---|---|---|
| Straight to the API | 33.3 | 35.7 |
| Behind LiteLLM 1.114, healthy second model | 73.3 | 85.7 |
| **Behind Pointsman, healthy second model** | **100** | **100** |
| Behind LiteLLM 1.114, both models broken | 53.3 | 64.3 |
| **Behind Pointsman, both models broken** | **80** | **78.6** |

Please read this table fairly:

- LiteLLM got the same two models, timeout and fallbacks, and otherwise its default settings. It saved every HTTP failure. The gap is
  only the useless answers above and streams that die halfway (it does report those with a clear error). You can write such checks for LiteLLM yourself.
- LiteLLM supports far more providers and features. If you need those, use it.
- I wrote both ChaosLLM and Pointsman, so run it yourself: `python proof/run.py` ([proof/](proof/)).
- Pointsman does not get 100 when every model is down. Then the app has to tell its user, and no gateway can do that for it.

It adds 2 to 3 ms to a call on my 2-core test machine (`python proof/overhead.py`), where one process handles about 300 calls a second.

## Rules: stop a lie that looks normal

All checks of form have one hole. "240 megawatts" is a valid number, but the city needs 910. I learned this from my own game
[Blackout](https://elijaharasavilli.github.io/blackout/): Pointsman 0.1 stopped 6 of 8 failures there, and a confident lie went through.
A gateway can't know the truth. Your app does, so it can write the rule down and send the facts with the call:

```yaml
routes:
  smart:
    targets: [groq/YOUR-MODEL, gemini/YOUR-MODEL]
    rules:
      - {tool: set_power, must: "plant_mw >= facts.demand_mw", because: "the city needs more power"}
      - {tool: refund,    must: "amount <= 500 and order_id in facts.my_orders"}
```

```python
client.chat.completions.create(model="smart", messages=[...], tools=[...], extra_body={"facts": {"demand_mw": 910}})
```

An answer that breaks a rule never reaches the app, the next model is asked. The models never see the facts, and the log never shows the
numbers. If the app forgets a fact it gets a clear error, because skipping a rule quietly would be worse. The language can only compare and
count: no functions of your own, no files, no loops.

`python proof/lie.py` asks 24 times while the first model lies: **0 right decisions without rules, 24 with rules.** It works because each
decision there can be checked with a rule. Where you can't write one, a person has to look.

## Usage with your own models

```bash
pointsman init        # writes pointsman.yaml with Gemini and Groq as examples
pointsman check       # asks every model one short question
pointsman serve
```

```yaml
providers:
  gemini: {base_url: "https://generativelanguage.googleapis.com/v1beta/openai", api_key: "${GEMINI_API_KEY}"}
  groq:   {base_url: "https://api.groq.com/openai/v1", api_key: "${GROQ_API_KEY}"}
  claude: {kind: anthropic, base_url: "https://api.anthropic.com/v1", api_key: "${ANTHROPIC_API_KEY}"}
  laptop: {base_url: "http://localhost:11434/v1"}      # Ollama

routes:
  smart: [gemini/YOUR-MODEL, groq/YOUR-MODEL, laptop/YOUR-MODEL]     # tried from the top down
  fast:                                          # the quickest one first
    strategy: fastest
    race_after: 4                                # silent for 4 s? ask the next one too, the first good answer wins
    targets: [groq/YOUR-MODEL, gemini/YOUR-MODEL]
```

Any OpenAI SDK works. Only the address, the key and the model name change:

```python
client = OpenAI(base_url="http://127.0.0.1:8700/v1", api_key="your team key")
client.chat.completions.create(model="smart", messages=[...])
```

## How it works

```mermaid
flowchart LR
  A[your app] --> T{team key, rate limit, budget}
  T -->|over the limit| R[429 with Retry-After]
  T --> P{signals}
  P -->|green first, amber last, red never| M[model]
  M --> C{usable answer?}
  C -->|yes| A
  C -->|no| S[set the signal] --> P
```

| Signal | When | What happens |
|---|---|---|
| green | the last answer was good | tried in the order of your route, or the quickest first |
| amber | it failed in the last 30 seconds | tried last |
| red | it said how long to wait, the quota is gone, the model is retired, or it failed 3 times in a row | not tried until it opens |

- **Streams.** The first words are held back for a moment. If the model breaks before that, another one takes over and the app never knows.
  After the first words are on the screen a switch would mix two answers, so the app gets a clear error, never a quiet half answer.
- **A closed model is tested by one call.** When it opens again, a single call goes first. The others stay on safe models until that one comes back.
- **JSON means JSON.** With `response_format` the reply must be valid JSON and fit your schema, and tool arguments must fit the tool.
  Such streams are checked whole before the first word is sent.
- **Your own mistakes are not retried.** A wrong parameter comes straight back. A refusal is an answer too, Pointsman does not shop around for a model that says yes.
- **Teams.** Each app has its own key, with calls and tokens per minute and a daily or monthly budget. Room is reserved before the call and
  settled after it, so a burst cannot overspend.
- **Several gateways.** Redis keeps the count and tells all of them when one finds a closed model. If Redis itself goes away, calls go on and
  each gateway counts for itself until it is back.
- **Privacy.** Questions and answers are never stored. Keys are kept as SHA-256 fingerprints: `pointsman key my-app`.

## Watch it

- **The board** at `/`: signals, live trains, the register of calls, and what each team has spent
- **Prometheus** at `/metrics`, with a ready Grafana dashboard
- **OpenTelemetry**: one span per call, one event per attempt, when `OTEL_EXPORTER_OTLP_ENDPOINT` is set
- `pointsman stats` in the terminal

```bash
cp .env.example .env      # your keys
docker compose up         # gateway, Redis, Prometheus, Grafana on http://localhost:3000
```

## What it does not do

- Chat completions and embeddings only. No images, audio, files, or the Responses API yet.
- An embeddings route must use the same model everywhere, because vectors of different models do not fit together.
- `race_after` can cost up to two calls for one answer, so it is off unless you set it.
- Budgets are only as right as the prices you write in the file. Without `usage` in the reply, tokens are estimated.
- No answer cache. A wrong cached answer is worse than a slow one, and I want to measure that first.

## Development

```bash
pip install -e ".[dev]"
ruff check . && pytest        # a fake internet plays every failure, no key needed
```

| File | What it does |
|---|---|
| `router.py` | the switch: try, look at the answer, move on |
| `signals.py` | green, amber, red, and for how long |
| `failures.py` | reads what a provider's error really means |
| `answers.py` | is this answer usable? |
| `rules.py` | the rules for tool arguments, a small and safe language |
| `limits.py` | token buckets and budgets, in memory or in Redis |
| `upstream.py`, `anthropic.py` | the calls to the models, and the Claude format |
| `app.py`, `static/` | the API and the board |

MIT license. Fonts: Hammersmith One and Cabin, SIL Open Font License.
