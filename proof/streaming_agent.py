"""A typical chat app: it shows the answer word by word as it arrives."""
import os

from openai import OpenAI

client = OpenAI(base_url=os.environ.get("OPENAI_BASE_URL"), api_key=os.environ.get("OPENAI_API_KEY", "x"))
stream = client.chat.completions.create(model=os.environ.get("AGENT_MODEL", "gpt-4o-mini"), stream=True,
                                        messages=[{"role": "user", "content": "What is the population of Kerala?"}])
print("ANSWER: ", end="")
for chunk in stream:
    print(chunk.choices[0].delta.content or "", end="", flush=True)
print("\nDONE")
