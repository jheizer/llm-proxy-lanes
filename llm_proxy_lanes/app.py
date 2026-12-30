"""FastAPI app: tiered lane proxy + live dashboard.

Routes:
  /{n}/v1/...  lanes 1..LANE_COUNT (1 = highest rank; no mid-run preemption)
  other paths  -> DEFAULT_LANE (e.g. a bare /v1/... from a plain OpenAI client)
  GET /lanes         state JSON
  GET /log           recent-runs ring (last 50)
  GET /health        liveness + cached upstream reachability (for Docker/monitors)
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
    tasks = [asyncio.create_task(sched.run())]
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


async def _submit_with_disconnect(request: Request, lane: int) -> float | None:
    """Wait for admission, removing the ticket if the client disconnects."""
    task = asyncio.create_task(sched.submit(lane))
    try:
        while True:
            if task.done():
                return await task
            if await request.is_disconnected():
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                # If admission won just before the disconnect, release that
                # reservation; a cancelled submit already cleaned itself up.
                if not task.cancelled() and task.exception() is None:
                    await sched.finish(lane)
                return None
            await asyncio.sleep(0.05)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@app.get("/lanes")
async def lanes_state():
    return JSONResponse(sched.state())


@app.get("/log")
async def run_log():
    return JSONResponse({"version": sched.log_version, "runs": list(sched.runlog)})


# Upstream reachability is probed lazily and cached, so a monitor polling /health
# every few seconds never turns into an engine request storm. The same probe
# harvests the served model name(s) from /v1/models — free, and it tells an
# operator which engine/weights this proxy fronts when several are running.
_PROBE_TTL = 10.0
_probe: dict = {"ts": 0.0, "reachable": False, "detail": "not probed yet",
                "model": None, "models": []}


async def _probe_upstream() -> None:
    """Refresh the cached engine probe (reachability + served model names)."""
    now = time.time()
    if now - _probe["ts"] <= _PROBE_TTL:
        return
    _probe["ts"] = now
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            r = await client.get(UPSTREAM + "/v1/models")
            _probe["reachable"] = r.status_code < 400
            _probe["detail"] = f"HTTP {r.status_code}"
            if _probe["reachable"]:
                try:
                    data = r.json().get("data") or []
                except Exception:
                    data = []
                ids = [m["id"] for m in data
                       if isinstance(m, dict) and m.get("id")]
                # prefer a model the engine reports as loaded over a catalog entry
                loaded = [m["id"] for m in data if isinstance(m, dict)
                          and (m.get("status") or {}).get("value") == "loaded"
                          and m.get("id")]
                _probe["models"] = ids
                _probe["model"] = (loaded or ids or [None])[0]
            else:
                _probe["models"] = []
                _probe["model"] = None
    except Exception as exc:
        _probe["reachable"] = False
        _probe["detail"] = type(exc).__name__
        _probe["models"] = []
        _probe["model"] = None


def _upstream_view(now: float) -> dict:
    return {
        "url": UPSTREAM,
        "reachable": _probe["reachable"],
        "detail": _probe["detail"],
        "model": _probe["model"],
        "models": _probe["models"],
        "probe_age_s": round(now - _probe["ts"], 1),
    }


@app.get("/health")
async def health():
    """Always HTTP 200 (the proxy is up); `status` says whether the engine answers.

    Docker must not restart-loop on an engine outage — restarting the proxy cannot
    fix the upstream — so monitors/alerts read `status`/`upstream` instead of the code.
    """
    await _probe_upstream()
    now = time.time()
    st = sched.state()
    return JSONResponse(
        {
            "status": "ok" if _probe["reachable"] else "degraded",
            "version": __version__,
            "busy_slots": st["busy_slots"],
            "slot_total": st["slot_total"],
            "idle_s": st["idle_s"],
            "queued": sum(st["queued"].values()),
            "running": sum(st["running"].values()),
            "upstream": _upstream_view(now),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.websocket("/ws")
async def ws_dashboard(websocket: WebSocket):
    await websocket.accept()
    try:
        while True:
            await _probe_upstream()   # cached: at most one engine hit per _PROBE_TTL
            await websocket.send_json({**sched.state(), "upstream": _upstream_view(time.time())})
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
    if full == "/visual":
        return FileResponse(STATIC / "visual.html",
                            headers={"Cache-Control": "no-store"})
    if full == "/screensaver":
        return FileResponse(STATIC / "screensaver.html",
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
        wait = await _submit_with_disconnect(request, lane)
        if wait is None:
            return Response(status_code=499)
        t_start = time.monotonic()
        stats = {"first": None, "bytes": 0, "tail": b"", "ok": False}
        client = httpx.AsyncClient(timeout=httpx.Timeout(1800.0, connect=10.0))
        resp = None

        async def close_upstream():
            """Close upstream resources and release the reserved slot once."""
            try:
                if resp is not None:
                    await resp.aclose()
            finally:
                try:
                    await client.aclose()
                finally:
                    await sched.finish(lane)

        try:
            req = client.build_request(request.method, f"{UPSTREAM}{real_path}",
                                       content=body, headers=_fwd_headers(request))
            resp = await client.send(req, stream=True)
        except asyncio.CancelledError:
            # The slot was reserved by submit(); cancellation must release it
            # even when the upstream request never produced a response.
            await close_upstream()
            raise
        except Exception as exc:  # upstream dead/reset before response
            await close_upstream()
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
                await close_upstream()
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
