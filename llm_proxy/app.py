"""FastAPI app: tiered lane proxy + live dashboard.

Routes:
  /{n}/v1/...  lanes 1..LANE_COUNT (1 = highest rank; no mid-run preemption)
  aliases      configured in .env (LANE_ALIASES), e.g. /v1 -> lane 1
  GET /lanes         state JSON
  GET /log           recent-runs ring (last 50)
  GET /dashboard     mini dashboard (WebSocket live)
  WS   /ws           state frames ~WS_PUSH
  everything else    passthrough to UPSTREAM (GET never gated)

All site-specific values live in .env (see .env.example).
"""
from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse

from . import __version__
from .core import Scheduler, parse_lane
from .settings import UPSTREAM, WS_PUSH
STATIC = Path(__file__).resolve().parent / "static"

sched = Scheduler()


@asynccontextmanager
async def lifespan(app: FastAPI):
    tasks = [asyncio.create_task(sched.run()), asyncio.create_task(sched.poll_engine())]
    yield
    for t in tasks:
        t.cancel()


app = FastAPI(title="llm-lane-proxy", version=__version__, lifespan=lifespan)


def _fwd_headers(request: Request) -> dict:
    headers = {}
    ct = request.headers.get("content-type")
    if ct:
        headers["Content-Type"] = ct
    auth = request.headers.get("authorization")
    if auth:
        headers["Authorization"] = auth
    return headers


def _resp_headers(resp: httpx.Response) -> dict:
    headers = {}
    ct = resp.headers.get("content-type")
    if ct:
        headers["content-type"] = ct
    return headers


@app.get("/lanes")
async def lanes_state():
    return JSONResponse(sched.state())


@app.get("/log")
async def run_log():
    return JSONResponse({"version": sched.log_version, "runs": list(sched.runlog)})


@app.websocket("/ws")
async def ws_dashboard(websocket: WebSocket):
    await websocket.accept()
    try:
        while True:
            await websocket.send_json(sched.state())
            await asyncio.sleep(WS_PUSH)
    except Exception:
        pass


@app.api_route("/{path:path}",
               methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD"])
async def proxy(request: Request, path: str):
    full = "/" + path
    if full == "/dashboard":
        return FileResponse(STATIC / "dashboard.html",
                            headers={"Cache-Control": "no-store"})

    lane, real_path = parse_lane(full)

    if request.method == "POST":
        body = await request.body()
        # ask streaming engines to include token usage in the final SSE chunk
        if real_path.endswith("/chat/completions"):
            try:
                data = json.loads(body)
                if data.get("stream") and "stream_options" not in data:
                    data["stream_options"] = {"include_usage": True}
                    body = json.dumps(data).encode()
            except Exception:
                pass
        wait = await sched.submit(lane)
        t_start = time.monotonic()
        stats = {"first": None, "bytes": 0, "tail": b"", "ok": False}
        client = httpx.AsyncClient(timeout=httpx.Timeout(1800.0, connect=10.0))
        try:
            req = client.build_request(request.method, f"{UPSTREAM}{real_path}",
                                       content=body, headers=_fwd_headers(request))
            resp = await client.send(req, stream=True)
        except Exception as exc:  # upstream dead/reset before response
            await sched.finish(lane)
            await client.aclose()
            sched.record({"ts": round(time.time(), 3), "lane": lane, "wait": wait,
                          "ttft": 0.0, "secs": round(time.monotonic() - t_start, 2),
                          "bytes": 0, "code": 502, "ok": False})
            return JSONResponse({"error": {"message": f"upstream error: {exc}"}},
                                status_code=502)

        async def streamer():
            try:
                async for chunk in resp.aiter_raw():
                    if stats["first"] is None:
                        stats["first"] = time.monotonic() - t_start
                    stats["bytes"] += len(chunk)
                    stats["tail"] = (stats["tail"] + chunk)[-2048:]
                    yield chunk
                stats["ok"] = True
            finally:
                await resp.aclose()
                await client.aclose()
                await sched.finish(lane)
                entry = {"ts": round(time.time(), 3), "lane": lane, "wait": wait,
                         "ttft": round(stats["first"] or 0.0, 2),
                         "secs": round(time.monotonic() - t_start, 2),
                         "bytes": stats["bytes"], "code": resp.status_code,
                         "ok": stats["ok"]}
                try:  # usage from a single JSON body or from SSE data: lines
                    raw = stats["tail"].decode("utf-8", "replace")
                    usage = None
                    try:
                        usage = json.loads(raw).get("usage")
                    except Exception:
                        for line in raw.splitlines():
                            if line.startswith("data: ") and line != "data: [DONE]":
                                try:
                                    u = json.loads(line[6:]).get("usage")
                                    if u:
                                        usage = u
                                except Exception:
                                    continue
                    if usage and usage.get("completion_tokens"):
                        entry["tokens"] = usage["completion_tokens"]
                except Exception:
                    pass
                sched.record(entry)

        return StreamingResponse(streamer(), status_code=resp.status_code,
                                 headers=_resp_headers(resp))

    # Non-POST (incl. /slots, /props, /v1/models) is never gated.
    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0)) as client:
        try:
            resp = await client.request(request.method, f"{UPSTREAM}{real_path}",
                                        headers=_fwd_headers(request))
        except Exception as exc:
            return JSONResponse({"error": {"message": f"upstream error: {exc}"}},
                                status_code=502)
        return Response(resp.content, status_code=resp.status_code,
                        headers=_resp_headers(resp))
