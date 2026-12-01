"""Demo puller: exercises plain pulls and blocking LL-HLS playlist reloads.

Examples::

    # current playlist, once
    python -m tools.pull_demo --url http://localhost:8080

    # block until segment 3 exists (part 0 of it)
    python -m tools.pull_demo --url http://localhost:8080 --msn 3 --part 0

    # block on an already-slid-out target: answers immediately with 200
    python -m tools.pull_demo --url http://localhost:8080 --msn 0

    # fire --concurrency blocked pulls at once to watch the waiter cap
    python -m tools.pull_demo --url http://localhost:8080 --msn 100 \
        --concurrency 6

    # hold a blocked pull and then drop the connection after --drop-after
    python -m tools.pull_demo --url http://localhost:8080 --msn 100 \
        --drop-after 1.0
"""

from __future__ import annotations

import argparse
import asyncio
import time

import httpx


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://localhost:8080")
    parser.add_argument("--msn", type=int, default=None, help="write _HLS_msn")
    parser.add_argument("--part", type=int, default=None, help="write _HLS_part")
    parser.add_argument(
        "--concurrency", type=int, default=1, help="number of identical pulls"
    )
    parser.add_argument(
        "--drop-after",
        type=float,
        default=None,
        help="abandon the request after N seconds (simulates a dead player)",
    )
    parser.add_argument("--timeout", type=float, default=30.0)
    return parser.parse_args(argv)


def _params(args: argparse.Namespace) -> dict[str, str]:
    params: dict[str, str] = {}
    if args.msn is not None:
        params["_HLS_msn"] = str(args.msn)
    if args.part is not None:
        params["_HLS_part"] = str(args.part)
    return params


async def pull(index: int, args: argparse.Namespace) -> None:
    params = _params(args)
    started = time.monotonic()
    async with httpx.AsyncClient(base_url=args.url, timeout=args.timeout) as client:
        request = client.build_request("GET", "/live/index.m3u8", params=params)
        if args.drop_after is None:
            response = await client.send(request)
            elapsed = time.monotonic() - started
            body = response.text
            last = body.strip().splitlines()[-1] if body.strip() else ""
            print(
                f"[{index}] {response.status_code} in {elapsed:.3f}s "
                f"{dict(params)} last-line={last!r}",
                flush=True,
            )
            return

        task = asyncio.create_task(client.send(request))
        await asyncio.sleep(args.drop_after)
        if task.done():
            response = task.result()
            print(f"[{index}] finished before drop: {response.status_code}", flush=True)
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        print(
            f"[{index}] dropped connection after {args.drop_after:.3f}s {dict(params)}",
            flush=True,
        )


async def run(args: argparse.Namespace) -> None:
    await asyncio.gather(*(pull(i, args) for i in range(args.concurrency)))


if __name__ == "__main__":
    asyncio.run(run(parse_args()))
