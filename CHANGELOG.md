# Changelog

## 0.2.0

- **Rules.** A route can say what a tool call must fulfil, for example `plant_mw >= facts.demand_mw`. The app sends the facts with the call,
  the models never see them. An answer that breaks a rule is not passed on, the next model is asked. Works for streams too.
- `proof/lie.py`: 24 calls while the first model lies. 0 right decisions without rules, 24 with rules.
- On PyPI: `pip install pointsman`.

## 0.1.1

- A wrong or expired Gemini key now closes that model and the next one answers. Google reports it with code 400, which looked like the app's own mistake.
- `pointsman check` gives models that think first enough room to answer.

## 0.1.0

First version: failover with signals, answer checks, safe streams, Claude adapter, racing of slow models, JSON schema checks,
team keys, rate limits and budgets (memory or Redis),
live board, Prometheus, OpenTelemetry, Docker Compose with Grafana, and the ChaosLLM proof.
