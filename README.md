# llm-proxy

A tiny priority proxy for a **single-slot (or few-slot) local LLM engine** shared by
several agents and humans. Instead of everyone fighting for the one GPU slot, each
consumer gets a numbered **lane**, and the engine always serves the highest-priority
lane that has work — without ever interrupting a run already in progress.

```
agents / humans ──> llm-proxy :8111 ──> OpenAI-compatible engine (llama.cpp, Strata, vLLM, ...)
                   /1 /2 ... /10        UPSTREAM from .env
```

## Why

Local engines expose `/slots`: N slots doing work at a time. When an interactive chat
and five background agents hit the same engine, the chat gets evicted mid-generation.
llm-proxy serializes access: requests are admitted only while slots are free, highest
lane first — so background automation never degrades your live conversation, but a
generation that already started always finishes undisturbed.

## Quick start (Docker)

The container image is built automatically on every `v*` tag and published to
GitHub Container Registry:

```bash
docker run -d --name llm-proxy \
  -p 8111:8111 \
  -e UPSTREAM=http://ENGINE:8080 \
  ghcr.io/jheizer/llm-proxy-lanes:latest
```

Or with compose (reads `.env` for interpolation — copy `.env.example`):

```bash
cp .env.example .env    # edit UPSTREAM + lane names
docker compose up -d
```

Point any OpenAI-compatible client at `http://HOST:8111/{lane}/v1` — e.g. lane 7:
`http://HOST:8111/7/v1/chat/completions`. Everything below `/v1` is relayed untouched
(models, chat, responses, …).

Building from source: `docker build -t llm-proxy .` — no other deployment method
is supported.

## Configuration

All site-specific values are environment variables (`docker run -e ...` / compose
`.env`). Running the package directly outside Docker also reads a `.env` file in
the repo root (gitignored; `.env.example` documents the keys). Missing values fall
back to safe defaults.

| Key | Default | Meaning |
|---|---|---|
| `UPSTREAM` | `http://127.0.0.1:8080` | Engine base URL (no trailing slash) |
| `ADMIT_TICK` | `0.5` | Fallback wake-up interval for the admission loop (s); admission is normally event-driven |
| `WS_PUSH` | `0.75` | Dashboard WebSocket push interval (s) |
| `SLOT_TOTAL` | `1` | Engine slots; the proxy counts its own in-flight requests against this — no backend polling |
| `LANE_COUNT` | `10` | Number of lanes |
| `DEFAULT_LANE` | `5` | Lane for requests on unrecognized paths |
| `LANE_ALIASES` | `{"v1": 1}` | Path-prefix alias → lane, e.g. `/v1` runs on lane 1 |
| `LANE_NAMES` | — | Dashboard display names per lane |

**Auth is pure pass-through.** The proxy stores no tokens: whatever `Authorization`
header your client sends is forwarded to the engine verbatim.

## How admission works

1. `SLOT_TOTAL` is configured (default 1). Every request goes through the proxy,
   so its own `inflight` counter is authoritative: a slot is busy when a proxy
   request is in flight. There is no `/slots` polling of the backend.
2. When a slot frees up, tickets are admitted by **lane rank**: lane 1 before 2,
   2 before 3, … before 10. No wait timers — the best-ranked waiting ticket starts
   immediately.
3. **No preemption.** A higher lane may cut in line for the *next free slot*, but a
   run already in progress is never interrupted, no matter how high the newcomer is.
4. Offered concurrency equals real engine slots — extra requests queue, they don't
   degrade each other through slot oversubscription.

## Endpoints

| Route | What |
|---|---|
| `/{n}/v1/...` | Lane `n`. Strip the prefix and relay to `UPSTREAM`. |
| `/{alias}/...` | Aliased lanes from `LANE_ALIASES`. |
| anything else | `DEFAULT_LANE`; path unchanged. |
| `GET /lanes` | Full scheduler state as JSON. |
| `GET /log` | Last 50 completed runs (time, lane, wait, TTFT, total, bytes, HTTP code, completion tokens). |
| `GET /dashboard` | Live lane dashboard (WebSocket, auto-reconnect). |
| `WS /ws` | State frames every `WS_PUSH` seconds. |

GETs (model lists etc.) are never gated — they don't consume the engine.

## Dashboard

`http://HOST:8111/dashboard` shows, per lane: **queued** (only counts real
blocking, so instant runs don't flash), **started/done** counters, and a yellow glow
while a request runs on that lane. The banner shows proxy slots busy/idle and in
flight, idle seconds. Below, a rolling table of the last 50 completed runs:

- `wait` — time in queue before admission
- `ttft` — time to first token (streaming) / response (non-streaming)
- `total` — full request duration
- `size` — response bytes
- `tok` — completion tokens (for streaming, the proxy injects
  `stream_options.include_usage` unless the client already set it)
- `code` — HTTP status; grey `cut` means the client hung up mid-stream, red is a
  real error (≥400)

The run log is in memory; restarts clear it.

## Releases

Publish a GitHub Release tagged `vX.Y.Z` (e.g. `v0.5.0`) → GitHub Actions builds
the image and pushes it to `ghcr.io/jheizer/llm-proxy-lanes:{tag,latest}`.
Release-publish is the canonical path because GitHub only gives the workflow full
packages access when the trigger comes from the web UI, not a fine-grained PAT.
`PORT` sets the container listen port (compose maps it to the host).

## Requirements

Python 3.11+, `fastapi`, `uvicorn[standard]` (the `standard` extra is required for
WebSockets — plain uvicorn has no WS library), `httpx`. Inside the container all
of this is baked; on the host you only need Docker.

## Limitations

- Admission is event-driven (the loop wakes the instant a run finishes or a ticket
  arrives), so a freed slot is taken immediately; `ADMIT_TICK` is only a fallback
  safety interval.
- Low lanes can starve under heavy high-lane traffic.
- True mid-generation preemption requires engine support (cancel-on-disconnect);
  the proxy can only refuse to *start* a run, not interrupt one — by design here.
