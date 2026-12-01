# Low-Latency HLS Origin (single rendition)

A small FastAPI origin for one live LL-HLS rendition.

* You push **pre-cut parts** (`/ingest/part`) and **whole segments**
  (`/ingest/segment`) in order; each accepted upload is written to disk
  atomically and only then inserted into the catalog.
* `GET /live/index.m3u8` returns a rolling media playlist that declares
  `EXT-X-SERVER-CONTROL:CAN-BLOCK-RELOAD=YES`. A plain pull returns the current
  playlist immediately.
* `GET /live/index.m3u8?_HLS_msn=N` blocks until segment `N` is closed and in
  the playlist; adding `&_HLS_part=P` blocks until part `P` of segment `N`
  exists.
* A target that already slid out of the advertised window is answered at once
  with the current playlist (HTTP 200).
* A requested part number past the last part of a closed segment redraws the
  target to part 0 of the next segment (and keeps following redirects if that
  segment is closed too).
* Waits are woken by publish events, not polling; a wait that exceeds
  `HLS_WAIT_TIMEOUT` returns **503** with `Retry-After`.
* Blocking pulls are capped (`HLS_MAX_WAITERS`). A pull whose target is
  already available never takes a slot; when the cap is reached only pulls
  that still need to wait get **503**. Uploads are never throttled by this cap.
  A client that disconnects frees its slot immediately.
* The playlist lists parts of the still-open segment, but only once their
  media is published; no `EXT-X-PRELOAD-HINT` is emitted, since a hint names
  media that is by definition not yet downloadable.

## Run with Docker Compose

```bash
docker compose up -d --build            # origin on http://localhost:8080
docker compose --profile demo up -d     # optional: pushes a part every 0.5 s
```

The demo pusher writes synthetic filler bytes, not real video; it exercises
the playlist, blocking reloads and media downloads end to end.

## Manual demo

With an origin running on `http://localhost:8080`:

```bash
# 1. current playlist (empty rendition)
curl -s http://localhost:8080/live/index.m3u8

# 2. push parts 0..3 of segment 7, then close segment 7
for p in 0 1 2 3; do
  head -c 4096 /dev/urandom |
    curl -s -o /dev/null -w "part $p -> %{http_code}\n" \
      -X POST --data-binary @- \
      "http://localhost:8080/ingest/part?msn=7&part=$p&duration=0.5"
done
head -c 8192 /dev/urandom |
  curl -s -o /dev/null -w "segment 7 -> %{http_code}\n" \
    -X POST --data-binary @- \
    "http://localhost:8080/ingest/segment?msn=7&duration=2.0"

# 3. block until segment 8's first part exists (returns 200 when it is published,
#    503 after HLS_WAIT_TIMEOUT if nothing is published)
curl -s -w '\n%{http_code} in %{time_total}s\n' \
  "http://localhost:8080/live/index.m3u8?_HLS_msn=8&_HLS_part=0"

# 4. pull with an already-slid-out target answers immediately
curl -s -o /dev/null -w '%{http_code} in %{time_total}s\n' \
  "http://localhost:8080/live/index.m3u8?_HLS_msn=0"

# 5. media that a playlist references is downloadable
curl -s -o /dev/null -w '%{http_code} %{size_download}\n' \
  http://localhost:8080/media/seg-7-full.ts

# 6. inspect waiters, metrics and the catalog
curl -s http://localhost:8080/status
```

The helper scripts wrap the same calls:

```bash
python -m tools.push_demo --url http://localhost:8080 --segment-seconds 2
python -m tools.pull_demo --url http://localhost:8080 --msn 8 --part 0
python -m tools.pull_demo --url http://localhost:8080 --msn 100 --concurrency 6
python -m tools.pull_demo --url http://localhost:8080 --msn 100 --drop-after 1
```

`--concurrency 6` with `HLS_MAX_WAITERS=4` shows the cap: the first four pulls
block, the rest get 503 straight away. `--drop-after 1` shows a slot being
released when the client goes away.

## Endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/live/index.m3u8` | Current playlist, or blocking reload with `_HLS_msn` / `_HLS_part` |
| GET | `/media/{name}` | Published media, `Cache-Control: immutable` |
| POST | `/ingest/part?msn=&part=&duration=[&ext=&independent=]` | Publish one part; body is the media |
| POST | `/ingest/segment?msn=&duration=[&ext=]` | Publish a whole segment and close it; body is the media |
| GET | `/status` | Waiter count, catalog, counters, settings |
| GET | `/healthz` | Liveness |

Ingest rules:

* Parts of a segment must arrive with `part = 0, 1, 2, ...` without gaps.
* A segment is uploaded as parts and/or one whole segment, then closed by the
  whole-segment upload. The whole-segment upload is what makes the segment
  appear in the playlist.
* Segments must be produced in MSN order; the next upload is either another
  part of the open segment or the next segment's part 0 / whole segment.
  Violations return `409`, malformed values `400`.
* Playlist entries are only written after the media file has been fully
  written and renamed into place, so every URI a client sees is downloadable.

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `HLS_DATA_DIR` | `/data` | Root directory; media lives in `<dir>/live` |
| `HLS_WAIT_TIMEOUT` | `10.0` | Seconds before a blocking pull returns 503 |
| `HLS_MAX_WAITERS` | `8` | Blocking pulls allowed at once |
| `HLS_WINDOW_SEGMENTS` | `4` | Closed segments listed in the playlist |
| `HLS_INITIAL_MSN` | `0` | First media sequence number |
| `HLS_PART_TARGET` | `0.5` | `PART-TARGET` in the playlist |
| `HLS_DEFAULT_SEGMENT_DURATION` | `2.0` | Used for `TARGETDURATION` before the first segment |
| `HLS_DEFAULT_MEDIA_EXTENSION` | `ts` | Extension when the upload omits `ext` |
| `HLS_MAX_UPLOAD_BYTES` | `67108864` | Largest accepted ingest body |

Run one worker only: the catalog and the waiter cap are per process.

## Tests

```bash
pip install -r requirements.txt pytest pytest-asyncio
pytest -q
```

## Layout

```
app/config.py    environment settings and validation
app/catalog.py   segment/part catalog, publish event, wait/redirect logic
app/playlist.py  M3U8 rendering
app/state.py     waiter slots and counters
app/main.py      FastAPI routes, blocking pull with disconnect handling
tools/           demo pusher and puller
tests/           httpx/ASGI end-to-end tests
```
