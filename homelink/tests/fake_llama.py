#!/usr/bin/env python3
"""Stands in for llama-server: same address, same answers' form. What it says comes from a file next to the model."""
import json
import sys
from pathlib import Path

from aiohttp import web

args = sys.argv[1:]
folder = Path(args[args.index("-m") + 1]).parent
sock = args[args.index("--host") + 1]
(folder / "args.json").write_text(json.dumps(args))


async def health(_request):
    return web.json_response({"status": "ok"})


async def chat(request):
    body = await request.json()
    with (folder / "asked.jsonl").open("a") as out:
        out.write(json.dumps(body) + "\n")
    said = (folder / "say.txt").read_text()
    if said == "CRASH":
        import os
        os._exit(3)
    reply = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
    await reply.prepare(request)
    for start in range(0, len(said), 7):
        await reply.write(b"data: " + json.dumps({"choices": [{"delta": {"content": said[start:start + 7]}}]}).encode() + b"\n\n")
    await reply.write(b"data: " + json.dumps({"choices": [{"delta": {}, "finish_reason": "stop"}], "timings": {"predicted_per_second": 20.0}}).encode() + b"\n\ndata: [DONE]\n\n")
    return reply

app = web.Application()
app.router.add_get("/health", health)
app.router.add_post("/v1/chat/completions", chat)
if (folder / "broken").exists():
    print("error: this model can't be loaded")
    sys.exit(1)
web.run_app(app, path=sock, print=None)
