"""Scheduler + lane routing shared by the FastAPI app."""
from __future__ import annotations

import asyncio
import re
import time
from collections import deque

from .settings import (DEFAULT_LANE, LANES, LANE_ALIASES, LANE_COUNT,
                       LANE_NAMES, POLL, UPSTREAM)


def parse_lane(path: str) -> tuple[int, str]:
    """Map a request path to (lane, upstream path).

    /7/v1/chat/...  -> lane 7, /v1/chat/...   (numeric lanes 1..LANE_COUNT)
    /v1/...         -> LANE_ALIASES["v1"] if configured, else default lane
    anything else   -> DEFAULT_LANE, path unchanged
    """
    m = re.match(r"^/(\d+)(/|$)", path)
    if m and 1 <= int(m.group(1)) <= max(LANES):
        return int(m.group(1)), path[len(m.group(1)) + 1:]
    first = path.split("/")[1].lower() if len(path) > 1 else ""
    if first in LANE_ALIASES:
        rest = path[len(first) + 1:]
        return LANE_ALIASES[first], rest if rest.startswith("/v1") else path
    return DEFAULT_LANE, path


class Scheduler:
    """Admits POST generations by lane rank whenever the engine is free:
    lane 1 before 2, 2 before 3, … before lane 10. Nothing starts unless
    every engine slot reports idle and proxy inflight < slot count (read
    live from GET /slots), so a run already in progress is NEVER
    interrupted by a higher lane — rank only decides who takes the next
    free slot. No wait timers.
    """

    def __init__(self) -> None:
        self.cond = asyncio.Condition()
        self.queues: dict[int, deque] = {i: deque() for i in LANES}
        self.admitted = {i: 0 for i in LANES}
        self.completed = {i: 0 for i in LANES}
        self.running = {i: 0 for i in LANES}
        self.inflight = 0
        self.slot_total = 1
        self.busy_slots = 0
        self.engine_busy = False
        self.engine_idle_since = time.monotonic()
        self.runlog: deque = deque(maxlen=50)
        self.log_version = 0

    def record(self, entry: dict) -> None:
        self.runlog.append(entry)
        self.log_version += 1

    async def submit(self, lane: int) -> float:
        """Queue a ticket for this lane; returns queue-wait seconds."""
        ev = asyncio.Event()
        arrived = time.monotonic()
        async with self.cond:
            self.queues[lane].append({"arrived": arrived, "event": ev})
        await ev.wait()
        return round(time.monotonic() - arrived, 2)

    async def finish(self, lane: int) -> None:
        async with self.cond:
            self.inflight -= 1
            self.running[lane] -= 1
            self.completed[lane] += 1
            self.cond.notify_all()

    async def poll_engine(self) -> None:
        """Track slot count / busy state from the engine's live /slots."""
        import httpx

        async with httpx.AsyncClient(timeout=5) as client:
            while True:
                try:
                    r = await client.get(f"{UPSTREAM}/slots")
                    data = r.json()
                except Exception:
                    await asyncio.sleep(POLL)
                    continue
                if isinstance(data, list):
                    busy_list = [bool(s.get("is_processing")) for s in data]
                    total = max(len(data), 1)
                elif isinstance(data, dict) and "slots" in data:
                    busy_list = [bool(s.get("is_processing")) for s in data["slots"]]
                    total = max(int(data.get("total_slots", len(data["slots"]))), 1)
                else:
                    await asyncio.sleep(POLL)
                    continue
                busy_n = sum(busy_list)
                async with self.cond:
                    self.slot_total = total
                    self.busy_slots = busy_n
                    busy = busy_n > 0
                    if busy != self.engine_busy:
                        self.engine_busy = busy
                        self.engine_idle_since = None if busy else time.monotonic()
                await asyncio.sleep(POLL)

    async def run(self) -> None:
        while True:
            async with self.cond:
                while (not self.engine_busy) and self.inflight < self.slot_total:
                    # Ranked admission: lowest lane number with a ticket wins
                    # the next free slot. In-progress runs are never preempted.
                    admitted_one = False
                    for lane in LANES:
                        q = self.queues[lane]
                        if q:
                            ticket = q.popleft()
                            self.admitted[lane] += 1
                            self.running[lane] += 1
                            self.inflight += 1
                            ticket["event"].set()
                            admitted_one = True
                            break
                    if not admitted_one:
                        break
            await asyncio.sleep(POLL)

    def state(self) -> dict:
        now = time.monotonic()
        # A ticket younger than ~2 scheduler ticks is "about to run", not
        # waiting — reporting it caused a flash for every instant run. Older
        # tickets are reported regardless of engine state, so the queue does
        # not blank out during the brief idle gaps between consecutive runs.
        def waiting(i: int) -> int:
            return sum(1 for t in self.queues[i] if now - t["arrived"] >= 1.0)
        return {
            "ts": time.time(),
            "lane_count": LANE_COUNT,
            "lane_names": LANE_NAMES,
            "slot_total": self.slot_total,
            "busy_slots": self.busy_slots,
            "inflight": self.inflight,
            "engine_busy": self.engine_busy,
            "idle_s": None if self.engine_idle_since is None
            else round(now - self.engine_idle_since, 1),
            "queued": {str(i): waiting(i) for i in LANES},
            "running": {str(i): self.running[i] for i in LANES},
            "admitted": {str(i): self.admitted[i] for i in LANES},
            "completed": {str(i): self.completed[i] for i in LANES},
            "log_version": self.log_version,
        }
