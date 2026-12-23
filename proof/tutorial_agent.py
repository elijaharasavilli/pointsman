"""A typical 'tutorial' tool-calling agent. It works on a good day... let's see what ChaosLLM finds.

Run it under chaos:   chaosllm run "python examples/tutorial_agent.py" --expect "ANSWER:"
"""
import json
import os

from openai import OpenAI

POPULATION = {"kerala": 33_406_061, "bihar": 104_099_452, "goa": 1_458_545}

TOOLS = [{
    "type": "function",
    "function": {
        "name": "lookup_population",
        "description": "Population of an Indian state (Census 2011).",
        "parameters": {"type": "object", "properties": {"state": {"type": "string"}}, "required": ["state"]},
    },
}]


def lookup_population(state: str) -> str:
    return str(POPULATION.get(state.lower(), "unknown state"))


client = OpenAI(base_url=os.environ.get("OPENAI_BASE_URL"), api_key=os.environ.get("OPENAI_API_KEY", "x"))
messages = [{"role": "user", "content": "What is the population of Kerala?"}]

while True:
    reply = client.chat.completions.create(model=os.environ.get("AGENT_MODEL", "gpt-4o-mini"),
                                           messages=messages, tools=TOOLS)
    msg = reply.choices[0].message
    if not msg.tool_calls:
        print("ANSWER:", msg.content)
        break
    messages.append(msg.model_dump(exclude_none=True))
    for call in msg.tool_calls:
        args = json.loads(call.function.arguments)
        result = {"lookup_population": lookup_population}[call.function.name](**args)
        messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
