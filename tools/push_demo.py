"""Demo pusher: uploads a synthetic stream of parts and whole segments.

The media payloads are deterministic filler bytes (not real video), which is
enough to exercise the origin end-to-end without an encoder. Start it, then
watch the playlist grow in another terminal::

    python -m tools.push_demo --url http://localhost:8080 --segment-seconds 2
"""

from __future__ import annotations

import argparse
import asyncio

import httpx


def _filler(tag: str, size: int = 2048) -> bytes:
    head = tag.encode()
    return (head + b"." * size)[:size]


async def run(args: argparse.Namespace) -> None:
    part_count = max(1, round(args.segment_seconds / args.part_seconds))
    async with httpx.AsyncClient(base_url=args.url, timeout=30.0) as client:
        await _wait_ready(client)
        msn = args.start_msn
        segments = 0
        while args.segments == 0 or segments < args.segments:
            for part in range(part_count):
                response = await client.post(
                    "/ingest/part",
                    params={
                        "msn": msn,
                        "part": part,
                        "duration": args.part_seconds,
                        "ext": args.ext,
                        "independent": "1" if part == 0 else "0",
                    },
                    content=_filler(f"msn={msn} part={part}", args.part_bytes),
                )
                response.raise_for_status()
                print(
                    f"part      msn={msn} part={part} "
                    f"({response.json()['bytes']} bytes)",
                    flush=True,
                )
                await asyncio.sleep(args.part_seconds)
            response = await client.post(
                "/ingest/segment",
                params={
                    "msn": msn,
                    "duration": args.segment_seconds,
                    "ext": args.ext,
                },
                content=_filler(f"msn={msn} full", args.segment_bytes),
            )
            response.raise_for_status()
            print(f"segment   msn={msn} closed ({response.json()['bytes']} bytes)", flush=True)
            msn += 1
            segments += 1
    print("done", flush=True)


async def _wait_ready(client: httpx.AsyncClient) -> None:
    for _ in range(100):
        try:
            response = await client.get("/healthz")
            if response.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        await asyncio.sleep(0.1)
    raise SystemExit("origin did not become ready")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://localhost:8080")
    parser.add_argument("--start-msn", type=int, default=0)
    parser.add_argument("--segments", type=int, default=0, help="0 = loop forever")
    parser.add_argument("--segment-seconds", type=float, default=2.0)
    parser.add_argument("--part-seconds", type=float, default=0.5)
    parser.add_argument("--part-bytes", type=int, default=2048)
    parser.add_argument("--segment-bytes", type=int, default=8192)
    parser.add_argument("--ext", default="ts")
    return parser.parse_args(argv)


if __name__ == "__main__":
    try:
        asyncio.run(run(parse_args()))
    except KeyboardInterrupt:  # pragma: no cover - interactive demo
        print("interrupted", flush=True)
