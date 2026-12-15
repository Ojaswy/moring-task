"""Demo agent: a free LLM on OpenRouter that can act only through the gateway.

    python demo_agent.py "What is the email address of customer C-42?"

Needs a running gateway (GATEWAY_URL, default http://localhost:8000) and OPENROUTER_API_KEY, read from
the environment or the repo's .env. Free models are rationed by requests, not tokens, so the agent:
  - fetches its tool list from the gateway once and reuses it for the whole session;
  - names a fallback model in the same request, so a busy provider fails over on OpenRouter's side;
  - allows several tool calls per turn, caps the turns, and never re-sends a refused request.
"""
import json
import os
import sys
import uuid
from pathlib import Path

import httpx

OPENROUTER = "https://openrouter.ai/api/v1/chat/completions"
MODELS = [m.strip() for m in os.environ.get(
    "OPENROUTER_MODELS", "nvidia/nemotron-3-ultra-550b-a55b:free,meta/muse-ember-1.1:free").split(",")]
GATEWAY = os.environ.get("GATEWAY_URL", "http://localhost:8000")
AGENT_ID = os.environ.get("AGENT_ID", "demo-agent")
MAX_TURNS = int(os.environ.get("MAX_TURNS", "6"))
SYSTEM = ("You are an agent that can act only through the tools provided. Every call goes through a gateway "
          "that checks permissions, rate limits and input, and audits everything. Use a tool whenever the task "
          "needs data or an action, and call several tools at once when you can. If a call fails, explain the "
          "error instead of repeating the same call. End with a short answer.")


def env_or_dotenv(name: str) -> str:
    if value := os.environ.get(name):
        return value
    path = Path(__file__).resolve().parents[1] / ".env"
    for line in path.read_text().splitlines() if path.exists() else []:
        key, sep, value = line.partition("=")
        if sep and key.strip() == name and value.strip():
            return value.strip()
    raise SystemExit(f"Set {name} in the environment or in .env")


def gateway_tools(client: httpx.Client) -> list[dict]:
    """This agent's tools, as the model's tool definitions. The schema's own description says what each does."""
    response = client.get(f"{GATEWAY}/tools", headers={"X-Agent-Id": AGENT_ID})
    response.raise_for_status()
    return [{"type": "function", "function": {"name": tool["name"], "parameters": tool["input_schema"],
                                              "description": tool["input_schema"].get("description", "")}}
            for tool in response.json()["tools"]]


def ask_model(client: httpx.Client, key: str, messages: list[dict], tools: list[dict]) -> tuple[dict, str]:
    """One chat request: (the model's message, the model that answered). Any failure stops the run;
    no retry, because a 429 from the free tier is usually the daily quota and waiting won't fix it."""
    response = client.post(OPENROUTER, headers={"Authorization": f"Bearer {key}"}, timeout=60,
                           json={"models": MODELS, "messages": messages, "tools": tools, "max_tokens": 4096})
    try:
        data = response.json()
    except ValueError:
        data = {"error": response.text[:200]}
    choice = (data.get("choices") or [{}])[0]
    if response.status_code != 200 or "error" in data or "error" in choice or "message" not in choice:
        raise SystemExit(f"OpenRouter said {response.status_code}: {data.get('error') or choice.get('error') or data}")
    return choice["message"], data.get("model", "?")


def run_tool(client: httpx.Client, key: str, call: dict) -> str:
    """Send one tool call through the gateway. The reply, error or not, goes back to the model as is."""
    name = call["function"]["name"]
    try:
        tool_input = json.loads(call["function"]["arguments"] or "{}")
    except json.JSONDecodeError:
        return "The arguments were not valid JSON; nothing was sent."
    print(f"-> {name} {json.dumps(tool_input)}")
    response = client.post(f"{GATEWAY}/tools/{name}/calls", json={"input": tool_input}, timeout=30,
                           headers={"X-Agent-Id": AGENT_ID, "Idempotency-Key": key})
    print(f"<- {response.status_code} {response.text[:300]}")
    return f"HTTP {response.status_code}: {response.text}"


def main(task: str) -> None:
    api_key, session = env_or_dotenv("OPENROUTER_API_KEY"), uuid.uuid4().hex[:8]
    with httpx.Client() as client:
        tools = gateway_tools(client)
        print(f"{AGENT_ID} may use: {', '.join(tool['function']['name'] for tool in tools)}\nTask: {task}\n")
        messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": task}]
        for turn in range(1, MAX_TURNS + 1):
            message, model = ask_model(client, api_key, messages, tools)
            calls = message.get("tool_calls") or []
            if not calls:
                answer = (message.get("content") or "").strip() or "(The model returned an empty answer.)"
                print(f"\n{answer}\n\n({turn} model request(s), answered by {model})")
                return
            messages.append(message)        # as returned, so models that send reasoning get it back
            for index, call in enumerate(calls):
                # Our own key per tool call: some providers reuse tool-call IDs, even within one run.
                result = run_tool(client, f"{session}-{turn}-{index}", call)
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
        print(f"\nStopped after {MAX_TURNS} model requests without a final answer.")


if __name__ == "__main__":
    try:
        main(" ".join(sys.argv[1:]) or "What is the email address of customer C-42?")
    except httpx.HTTPError as error:  # gateway down, or a network stall: one clear line, not a traceback
        raise SystemExit(f"Network problem talking to {error.request.url.host}: {type(error).__name__}")
