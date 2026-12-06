"""LiteLLM emulator (OpenAI-compatible) for the demo: real request/response shapes, including the usage block,
so AI usage metering can be seen end to end without a model server. It never invents facts: "rewrite" prompts
get the given text back unchanged, tag prompts get tags chosen by keyword.

  POST /v1/chat/completions   GET /v1/models   GET /health/liveliness
"""
from __future__ import annotations

import re
import time
import uuid

from fastapi import FastAPI, Request

app = FastAPI(title="LiteLLM emulator")
MODELS = ["mi-fast", "mi-reasoning"]


def _tokens(text: str) -> int:
    return max(1, round(len(re.findall(r"\w+|[^\w\s]", text or "")) * 1.15))


def _answer(system: str, user: str) -> str:
    s = system.lower()
    if "comma-separated subset of" in s:
        allowed = [t.strip(" .") for t in s.split("subset of:")[1].split("nothing else")[0].split(",")]
        u = user.lower()
        hits = [t for t in allowed if t and (t.replace("_", " ") in u or (t == "decision" and "decid" in u)
                                              or (t == "action" and re.search(r"\b(will|restart|rollback|roll back)\b", u)))]
        return ", ".join(hits[:3]) or "observation"
    return user.strip()[:1200]


@app.post("/v1/chat/completions")
async def chat(req: Request) -> dict:
    body = await req.json()
    msgs = body.get("messages", [])
    system = " ".join(str(m.get("content", "")) for m in msgs if m.get("role") == "system")
    user = " ".join(str(m.get("content", "")) for m in msgs if m.get("role") == "user")
    text = _answer(system, user)
    tin, tout = _tokens(system + " " + user) + 8 * len(msgs), _tokens(text)
    return {"id": f"chatcmpl-{uuid.uuid4().hex[:24]}", "object": "chat.completion", "created": int(time.time()),
            "model": body.get("model", "mi-fast"),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": tin, "completion_tokens": tout, "total_tokens": tin + tout}}


@app.get("/v1/models")
def models() -> dict:
    return {"object": "list", "data": [{"id": m, "object": "model", "owned_by": "emulator"} for m in MODELS]}


@app.get("/health/liveliness")
def health() -> str:
    return "I'm alive!"
