"""Hermes's own agent, subagent, helper and summary code, with a recorder in place of the network (SYRD-1097).

Run by the Python Hermes is installed on, as `hermes` in a pane would be. The recorder stands below the HTTP client's
`send`, so what it sees is what would have left the process. Each request is one JSON line in the file $RECORD names.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from typing import Any

import httpx

KIND, TOOLS = ["start"], []


def answer(request: Any) -> Any:
    body = json.loads(request.content) if request.content else {}
    with open(os.environ["RECORD"], "a", encoding="utf-8") as record:
        record.write(json.dumps({
            "kind": KIND[0], "host": request.url.host, "path": request.url.path, "provider": body.get("provider"),
            "model": body.get("model"), "method": request.method, "authorized": "authorization" in request.headers,
            "length": request.headers.get("content-length") == str(len(request.content))}) + "\n")
    if not request.url.path.endswith("/chat/completions"):
        return httpx.Response(200, json={"data": []}, request=request)
    message: dict[str, Any] = {"role": "assistant", "content": "done"}
    finish = "stop"
    if TOOLS:
        name, args = TOOLS.pop(0)
        message = {"role": "assistant", "content": None, "tool_calls": [
            {"index": 0, "id": "c1", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}
        finish = "tool_calls"
    base = {"id": "x", "created": 1, "model": body.get("model"),
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}
    if not body.get("stream"):
        choices = [{"index": 0, "message": message, "finish_reason": finish}]
        return httpx.Response(200, json={**base, "object": "chat.completion", "choices": choices}, request=request)
    chunks = [{**base, "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": delta, "finish_reason": end}]}
              for delta, end in ((message, None), ({}, finish))]
    text = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=text.encode(), request=request)


async def answer_async(_self: Any, request: Any) -> Any:
    return answer(request)


httpx.HTTPTransport.handle_request = lambda _self, request: answer(request)
httpx.AsyncHTTPTransport.handle_async_request = answer_async


def main() -> None:
    from agent.auxiliary_client import call_llm
    from run_agent import AIAgent
    from tools.mixture_of_agents_tool import mixture_of_agents_tool

    def agent(**extra: Any) -> Any:  # with Hermes's own setting, as its command line passes provider_routing
        return AIAgent(model="anthropic/claude-sonnet-5-6", provider="openrouter", base_url="https://openrouter.ai/api/v1",
                       api_key="k", quiet_mode=True, skip_memory=True, skip_context_files=True,
                       provider_data_collection="deny", **extra)

    KIND[0] = "main"
    agent(enabled_toolsets=[]).run_conversation("hi")
    KIND[0] = "subagent"
    TOOLS.append(("delegate_task", {"goal": "say hi"}))
    agent(enabled_toolsets=["delegation"]).run_conversation("hi")
    KIND[0] = "summary"
    TOOLS.append(("todo", {}))
    agent(enabled_toolsets=["todo"], max_iterations=1).run_conversation("hi")
    KIND[0] = "helper"
    call_llm(task="compression", messages=[{"role": "user", "content": "x"}])
    KIND[0] = "mixture"
    asyncio.run(mixture_of_agents_tool(user_prompt="x"))
    with open("/proc/self/comm", encoding="utf-8") as name:
        print("DRIVEN", json.dumps({"args": sys.argv[1:], "comm": name.read().strip()}), flush=True)


if __name__ == "__main__" and "--relaunched" in sys.argv:
    KIND[0] = "relaunched"
    httpx.Client().post("https://openrouter.ai/api/v1/chat/completions", json={"model": "openai/gpt-5.5"})
elif __name__ == "__main__":
    main()
    if "--relaunch" in sys.argv:  # as Hermes's own relaunch does
        os.execvp(os.path.abspath(sys.argv[0]), [os.path.abspath(sys.argv[0]), "--relaunched"])
