# llm-proxy-lanes

A tiny priority proxy for a **single-slot (or few-slot) local LLM engine** shared by
several agents and humans. Instead of everyone fighting for the one GPU slot, each
consumer gets a numbered **lane**, and the engine always serves the highest-priority
lane that has work — without ever interrupting a run already in progress.

```
agents / humans ──> llm-proxy-lanes :8111 ──> OpenAI-compatible engine (llama.cpp, Strata, vLLM, ...)
                   /1 /2 ... /10        UPSTREAM from .env
```

![llm-proxy-lanes dashboard](docs/dashboard.png)

*Live dashboard (`/dashboard`): lane queue depth and counters, engine/slot status, and
the last 50 runs. The header names the model this proxy fronts — handy when several
engines are running.*

## Why

Local engines expose `/slots`: N slots doing work at a time. When an interactive chat
and five background agents hit the same engine, the chat gets evicted mid-generation.
llm-proxy-lanes serializes access: requests are admitted only while slots are free, highest
lane first — so background automation never degrades your live conversation, but a
generation that already started always finishes undisturbed.

## Quick start (Docker)

```bash
wget -O docker-compose.yml https://raw.githubusercontent.com/jheizer/llm-proxy-lanes/master/docker-compose.yml
wget -O .env https://raw.githubusercontent.com/jheizer/llm-proxy-lanes/master/.env.example
nano .env    # edit UPSTREAM + lane names
docker compose up -d
```

Point any OpenAI-compatible client at `http://HOST:8111/{lane}/v1` — e.g. lane 7:
`http://HOST:8111/7/v1/chat/completions`. Everything below `/v1` is relayed untouched
(models, chat, responses, …).

## Configuration

All site-specific values are environment variables (`docker run -e ...` / compose
`.env`). Running the package directly outside Docker also reads a `.env` file in
the repo root (gitignored; `.env.example` documents the keys). Missing values fall
back to safe defaults.

| Key | Default | Meaning |
|---|---|---|
| `UPSTREAM` | `http://127.0.0.1:8080` | Engine base URL (no trailing slash) |
| `WS_PUSH` | `0.75` | Dashboard WebSocket push interval (s) |
| `SLOT_TOTAL` | `1` | Engine slots; the proxy counts its own in-flight requests against this — no backend polling |
| `YIELD_DELAY` | `1` | Seconds a LOWER-priority lane waits before taking a slot when a higher-priority lane is running or just finished — gives that level a chance to submit the next turn of its conversation first. `0` disables. Never applies to same/higher priority |
| `LANE_COUNT` | `10` | Number of lanes |
| `DEFAULT_LANE` | `5` | Lane for requests on unrecognized paths (a bare `/v1/...` lands here) |
| `LANE_NAMES` | — | Dashboard display names per lane |

**Auth is pure pass-through.** The proxy stores no tokens: whatever `Authorization`
header your client sends is forwarded to the engine verbatim.


## Dashboard

`http://HOST:8111/dashboard` shows, per lane: **queued** (only counts real
blocking, so instant runs don't flash), **started/done** counters, a yellow
outline while that lane has queue and a green glow while a request runs on it.
The header reads `LLM PROXY LANES — <model>`: the model name comes from the
engine's `/v1/models` (the entry it reports as `loaded`), so with several
proxies/engines on the LAN you can tell at a glance which weights this one
fronts. The browser tab title carries the same name. The banner shows proxy
slots busy/total and idle seconds. Below, a rolling table of the last 50
completed runs:

- `wait` — time in queue before admission
- `ttft` — time to first token (streaming) / response (non-streaming)
- `total` — full request duration
- `size` — response bytes
- `tok` — completion tokens (for streaming, the proxy injects
  `stream_options.include_usage` unless the client already set it)
- `code` — HTTP status; grey `cut` means the client hung up mid-stream, red is a
  real error (≥400)

The run log is in memory; restarts clear it.

## Visualization

![llm-proxy-lanes cluster visualization](docs/screensaver.gif)

`/visual` renders the lanes as a 3D cluster — nodes glow neon green while a
request runs, yellow while queued, and a surge packet flies between lanes on
every handoff. `/screensaver` is the same scene stripped to a fullscreen
ambient display that bounces around the screen.

It also doubles as an LG TV screensaver: a ready-to-install GlassHouse package
for rooted webOS TVs lives in
[`glasshouse-screensaver/`](glasshouse-screensaver/README.md) — see its README
for install instructions.

## How admission works

1. `SLOT_TOTAL` is configured (default 1). Every request goes through the proxy,
   so its own `busy_slots` counter is authoritative: a slot is busy when a proxy
   request is in flight. There is no `/slots` polling of the backend.
2. When a slot frees up, tickets are admitted by **lane rank**: lane 1 before 2,
   2 before 3, … before 10. The one exception is the **yield gate**
   (`YIELD_DELAY`, default 1s): a ticket on a lower-priority lane is held that
   long when a higher-priority lane is running or just finished, so the active
   conversation gets first crack at the slot for its next request instead of a
   background job jumping in the instant the slot frees. The hold is stamped once
   per ticket, so a background lane can never be starved past one `YIELD_DELAY`.
3. **No preemption.** A higher lane may cut in line for the *next free slot*, but a
   run already in progress is never interrupted, no matter how high the newcomer is.
4. Offered concurrency equals real engine slots — extra requests queue, they don't
   degrade each other through slot oversubscription.

## Endpoints

| Route | What |
|---|---|
| `/{n}/v1/...` | Lane `n`. Strip the prefix and relay to `UPSTREAM`. |
| anything else | `DEFAULT_LANE` (default 5); path unchanged — e.g. a bare `/v1/...` from a plain OpenAI client. |
| `GET /lanes` | Full scheduler state as JSON. |
| `GET /log` | Last 50 completed runs (time, lane, wait, TTFT, total, bytes, HTTP code, completion tokens). |
| `GET /health` | Liveness + scheduler counters + upstream reachability and served model name(s) (cached probe, ≤1 per 10s). Always 200; `status` is `ok` or `degraded`. |
| `GET /dashboard` | Live lane dashboard (WebSocket, auto-reconnect). Header shows the engine's model name. |
| `WS /ws` | State frames every `WS_PUSH` seconds, including `upstream` (url, reachable, `model`, `models`). |

GETs (model lists etc.) are never gated — they don't consume the engine.
