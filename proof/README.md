# The proof

`run.py` crash-tests two unprotected apps with ChaosLLM: directly, behind Pointsman, and behind LiteLLM if you have it.

```bash
pip install -e ".[dev]"
python proof/run.py                               # free, no key, about 10 minutes
LITELLM=/path/to/litellm python proof/run.py      # with the comparison, about 35 minutes
```

`behind.py` holds both gateway configs side by side: the same two models, a 5 second timeout, and a fallback from the first to the second.
A new gateway starts for every scenario, so nothing is remembered from the one before.

Points lost, 23 December 2026 (ChaosLLM 0.4.0, LiteLLM 1.114.2, Python 3.12, Linux):

| Run | Tool agent | Streaming chat |
|---|---|---|
| direct | rate limit, hang, retired model, broken tool JSON, unknown tool, empty reply, no choices, context, quota, outage | rate limit, hang, retired model, empty reply, no choices, cut stream, context, quota, outage |
| LiteLLM, healthy second model | broken tool JSON, unknown tool, empty reply, no choices | empty reply, cut stream |
| Pointsman, healthy second model | none | none |
| LiteLLM, both broken | the same four, context, quota, outage | empty reply, cut stream, context, quota, outage |
| Pointsman, both broken | context, quota, outage | context, quota, outage |

In the last three no model can answer, so the app itself would have to show a message. These two apps do not.
