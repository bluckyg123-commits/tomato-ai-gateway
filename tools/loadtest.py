"""Load test against a running gateway. Not part of the gateway.

    LOAD_BASE=http://127.0.0.1:8094 LOAD_N=50 LOAD_BUDGET=5 \
    python tools/loadtest.py

It creates its own team, fires LOAD_N requests at once, and prints what came
back. Pair it with a real Postgres and Redis to see the accounting under load.
"""
import asyncio
import os
import statistics
import time

import httpx

BASE = os.getenv("LOAD_BASE", "http://127.0.0.1:8094")
N = int(os.getenv("LOAD_N", "50"))
BUDGET = float(os.getenv("LOAD_BUDGET", "5"))
RPM = int(os.getenv("LOAD_RPM", "1000"))
STREAM = os.getenv("LOAD_STREAM", "0") == "1"


async def main() -> None:
    limits = httpx.Limits(max_connections=N + 10, max_keepalive_connections=N + 10)
    async with httpx.AsyncClient(base_url=BASE, timeout=120, limits=limits) as client:
        team = await client.post("/api/eval/team", json={"rpm": RPM, "budget_inr": BUDGET})
        team.raise_for_status()
        key = team.json()["api_key"]
        headers = {"Authorization": f"Bearer {key}"}

        async def one(i: int):
            started = time.perf_counter()
            try:
                r = await client.post(
                    "/v1/chat/completions",
                    headers=headers,
                    json={"model": "auto", "stream": STREAM,
                          "messages": [{"role": "user", "content": f"request {i}"}]},
                )
                body = r.text
                code = r.status_code
            except Exception as exc:  # a broken connection is a result too
                return "error", (time.perf_counter() - started) * 1000, repr(exc)[:80], 0
            return code, (time.perf_counter() - started) * 1000, "", len(body)

        started = time.perf_counter()
        results = await asyncio.gather(*[one(i) for i in range(N)])
        wall = (time.perf_counter() - started) * 1000

        counts: dict = {}
        for code, _, _, _ in results:
            counts[code] = counts.get(code, 0) + 1
        latencies = sorted(ms for _, ms, _, _ in results)
        errors = [note for _, _, note, _ in results if note]

        def pct(p: float) -> float:
            return latencies[min(len(latencies) - 1, int(len(latencies) * p))]

        print(f"requests      {N}  concurrent")
        print(f"wall          {wall:.0f} ms  ({N / (wall / 1000):.0f} req/s)")
        print(f"status        {dict(sorted(counts.items(), key=lambda kv: str(kv[0])))}")
        print(f"latency p50   {statistics.median(latencies):.0f} ms")
        print(f"latency p95   {pct(0.95):.0f} ms")
        print(f"latency max   {latencies[-1]:.0f} ms")
        if errors:
            print(f"transport errors {len(errors)}: {errors[:3]}")


if __name__ == "__main__":
    asyncio.run(main())
