#!/usr/bin/env python3
"""Dashboard tester: fire a burst of chat requests at every proxy lane.

With one engine slot, everything queues behind whoever gets admitted first,
so the dashboard lights up: one lane green (generating), all others yellow
(queued). Watch http://HOST:8111/dashboard while it runs.

stdlib only — run with any python3.

  python3 tester.py                        # all 10 lanes, 2 req each
  python3 tester.py --lanes 1,2,7 --per-lane 3 --tokens 80
  python3 tester.py --base http://10.0.0.219:8111
"""
import argparse
import json
import threading
import time
import urllib.request

PROMPT = "Write a short paragraph about lane {}. Go."


def hit(base: str, lane: int, tokens: int, results: dict, idx: int) -> None:
    url = f"{base}/{lane}/v1/chat/completions"
    body = json.dumps({
        "model": "tester",
        "messages": [{"role": "user", "content": PROMPT.format(lane)}],
        "max_tokens": tokens,
        "stream": False,
    }).encode()
    req = urllib.request.Request(
        url, data=body, headers={"content-type": "application/json"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            results[idx] = (lane, r.status, round(time.time() - t0, 1), "")
    except Exception as e:  # noqa: BLE001 - tester wants to report anything
        # keep the tuple shape uniform (float seconds) so sorting can't compare str to int
        results[idx] = (lane, "ERR", -1.0, str(e)[:120])


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base", default="http://10.0.0.219:8111")
    ap.add_argument("--lanes", default="1-10",
                    help="e.g. 1-10 or 1,2,7 (default all 10)")
    ap.add_argument("--per-lane", type=int, default=2)
    ap.add_argument("--tokens", type=int, default=120)
    args = ap.parse_args()

    lanes = []
    for part in args.lanes.split(","):
        if "-" in part:
            a, b = part.split("-", 1)
            lanes += list(range(int(a), int(b) + 1))
        else:
            lanes.append(int(part))

    results: dict[int, tuple] = {}
    threads = []
    idx = 0
    for lane in lanes:
        for _ in range(args.per_lane):
            t = threading.Thread(target=hit,
                                 args=(args.base, lane, args.tokens,
                                       results, idx))
            threads.append(t)
            idx += 1

    total = len(threads)
    print(f"firing {total} requests across lanes {lanes} at {args.base} "
          f"(watch {args.base}/dashboard)")
    for t in threads:
        t.start()      # fire all at once so queues build instantly
    for t in threads:
        t.join()

    ok = sum(1 for v in results.values() if v[1] == 200)
    print(f"\ndone: {ok}/{total} OK")
    # sort key is type-safe: lane, status as text, seconds (errors sort last at -1.0)
    for lane, status, secs, note in sorted(results.values(),
                                           key=lambda r: (r[0], str(r[1]), r[2])):
        print(f"  lane {lane:>2}  {status}  {secs}" + (f"  {note}" if note else ""))


if __name__ == "__main__":
    main()
