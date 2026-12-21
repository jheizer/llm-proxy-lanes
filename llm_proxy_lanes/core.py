"""Scheduler + lane routing shared by the FastAPI app."""
from __future__ import annotations

import asyncio
import re
import time
from collections import deque

from .settings import (ADMIT_TICK, DEFAULT_LANE, LANES, LANE_COUNT,
                       LANE_NAMES, SLOT_TOTAL, YIELD_DELAY)


def parse_lane(path: str) -> tuple[int, str]:
    """Map a request path to (lane, upstream path).

    /7/v1/chat/...  -> lane 7, /v1/chat/...   (numeric lanes 1..LANE_COUNT)
    anything else   -> DEFAULT_LANE, path unchanged (a bare /v1/... from a
                      plain OpenAI client just lands on the default lane)
    """
    m = re.match(r"^/(\d+)(/|$)", path)
    if m and 1 <= int(m.group(1)) <= max(LANES):
        return int(m.group(1)), path[len(m.group(1)) + 1:]
    return DEFAULT_LANE, path


class Scheduler:
    """Admits POST generations by lane rank whenever a slot is free:
    lane 1 before 2, 2 before 3, … before lane 10. The proxy counts its own
    in-flight requests against SLOT_TOTAL (no backend /slots polling — all
    traffic goes through here, so our counter is authoritative). A run already
    in progress is NEVER interrupted; rank only decides who takes the next
    free slot.

    Yield gate (YIELD_DELAY, default 1s): a ticket on a LOWER-priority lane
    (bigger number) is held that long when a higher-priority lane is running
    or just finished, so that level gets a chance to submit the next request
    of its own conversation before background work takes the slot. Tickets on
    the same lane or a higher-priority lane admit immediately. The hold is
    stamped once per ticket, so it can never starve a lane indefinitely.
    """

    def __init__(self) -> None:
        self.cond = asyncio.Condition()
        self.queues: dict[int, deque] = {i: deque() for i in LANES}
        self.admitted = {i: 0 for i in LANES}
        self.completed = {lane: 0 for lane in LANES}
        self.wakeup = asyncio.Event()   # set on finish/submit: admission is event-driven
        self.running = {i: 0 for i in LANES}
        self.last_finish = {i: float("-inf") for i in LANES}  # yield gate memory
        self.busy_slots = 0
        self.slot_total = SLOT_TOTAL
        self.idle_since = time.monotonic()
        self.runlog: deque = deque(maxlen=50)
        self.log_version = 0

    def record(self, entry: dict) -> None:
        self.runlog.append(entry)
        self.log_version += 1

    async def submit(self, lane: int) -> float:
        """Queue a ticket for this lane; returns queue-wait seconds.

        A cancelled waiter must not leave a ticket behind.  If the scheduler
        won the admission race, release the reservation it just made.
        """
        ev = asyncio.Event()
        arrived = time.monotonic()
        ticket = {"arrived": arrived, "event": ev, "admitted": False}
        try:
            async with self.cond:
                self.queues[lane].append(ticket)
                self.wakeup.set()
            await ev.wait()
        except asyncio.CancelledError:
            admitted = False
            async with self.cond:
                if ticket in self.queues[lane]:
                    self.queues[lane].remove(ticket)
                    self.wakeup.set()
                else:
                    admitted = ticket["admitted"]
            if admitted:
                await self.finish(lane)
            raise
        return round(time.monotonic() - arrived, 2)

    async def finish(self, lane: int) -> None:
        async with self.cond:
            self.busy_slots -= 1
            self.running[lane] -= 1
            self.completed[lane] += 1
            self.last_finish[lane] = time.monotonic()
            if self.busy_slots == 0:
                self.idle_since = time.monotonic()
            self.wakeup.set()
            self.cond.notify_all()

    def _yield_hold(self, lane: int, now: float) -> float:
        """Seconds to hold a ticket on `lane` before it may take a slot.

        >0 only when this lane is LOWER priority (bigger number) than something
        currently active — running now, or finished within YIELD_DELAY seconds —
        so that level can submit its next request first. 0 for a ticket on the
        same lane, a higher-priority lane, or an idle engine.
        """
        if YIELD_DELAY <= 0:
            return 0.0
        for i in LANES:
            if i >= lane:
                break
            if self.running[i] > 0 or now - self.last_finish[i] < YIELD_DELAY:
                return YIELD_DELAY
        return 0.0

    async def run(self) -> None:
        while True:
            wake_at: float | None = None
            async with self.cond:
                while self.busy_slots < self.slot_total:
                    # Ranked admission: lowest lane number with a ticket wins
                    # the next free slot. In-progress runs are never preempted.
                    admitted_one = False
                    for lane in LANES:
                        q = self.queues[lane]
                        if not q:
                            continue
                        ticket = q[0]
                        if self._yield_hold(lane, time.monotonic()) > 0:
                            # Lower-priority ticket against an active/just-finished
                            # higher lane: hold it once, for YIELD_DELAY. Stamping
                            # the deadline keeps this bounded — after that wait the
                            # ticket goes in regardless of who is still running.
                            ticket.setdefault("hold_until", time.monotonic() + YIELD_DELAY)
                            if time.monotonic() < ticket["hold_until"]:
                                deadline = ticket["hold_until"]
                                wake_at = deadline if wake_at is None else min(wake_at, deadline)
                                continue
                        ticket = q.popleft()
                        ticket["admitted"] = True
                        self.admitted[lane] += 1
                        self.running[lane] += 1
                        self.busy_slots += 1
                        if self.busy_slots == 1:
                            self.idle_since = None
                        ticket["event"].set()
                        admitted_one = True
                        break
                    if not admitted_one:
                        break
            timeout = ADMIT_TICK
            if wake_at is not None:
                timeout = min(timeout, max(0.05, wake_at - time.monotonic()))
            try:
                await asyncio.wait_for(self.wakeup.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                pass
            self.wakeup.clear()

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
            "yield_delay": YIELD_DELAY,
            "busy_slots": self.busy_slots,
            "idle_s": None if self.idle_since is None
            else round(now - self.idle_since, 1),
            "queued": {str(i): waiting(i) for i in LANES},
            "running": {str(i): self.running[i] for i in LANES},
            "admitted": {str(i): self.admitted[i] for i in LANES},
            "completed": {str(i): self.completed[i] for i in LANES},
            "log_version": self.log_version,
        }
