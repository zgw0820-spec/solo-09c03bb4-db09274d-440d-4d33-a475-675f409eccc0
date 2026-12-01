"""FastAPI application for the low-latency HLS origin."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from starlette.requests import ClientDisconnect

from app.catalog import (
    EXTENSION_MIME,
    BadUpload,
    Catalog,
    NotFound,
    OutOfOrder,
    PublishError,
)
from app.config import Settings
from app.playlist import render
from app.state import WaiterSlots, WaitMetrics

logger = logging.getLogger("hls")

DISCONNECTED = object()


class PlaylistParams:
    """Parsed ``_HLS_msn`` / ``_HLS_part`` query parameters."""

    __slots__ = ("error", "msn", "part")

    def __init__(self, msn: int | None, part: int | None, error: str | None = None) -> None:
        self.msn = msn
        self.part = part
        self.error = error


def _parse_int(raw: str | None) -> int | None:
    if raw is None or raw == "":
        return None
    if not raw.isdigit():
        raise ValueError(f"not a non-negative integer: {raw!r}")
    return int(raw)


def parse_playlist_params(request: Request) -> PlaylistParams:
    query = request.query_params
    try:
        msn = _parse_int(query.get("_HLS_msn"))
        part = _parse_int(query.get("_HLS_part"))
    except ValueError as exc:
        return PlaylistParams(None, None, str(exc))
    if part is not None and msn is None:
        return PlaylistParams(None, None, "_HLS_part requires _HLS_msn")
    return PlaylistParams(msn, part)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        media_dir = settings.data_dir / "live"
        catalog = Catalog(
            media_dir,
            initial_msn=settings.initial_msn,
            window_segments=settings.window_segments,
            default_extension=settings.default_media_extension,
        )
        stale = catalog.reset_media_dir()
        if stale:
            logger.info("removed %d stale media files from %s", stale, media_dir)
        app.state.settings = settings
        app.state.catalog = catalog
        app.state.slots = WaiterSlots(settings.max_waiters)
        app.state.metrics = WaitMetrics()
        logger.info(
            "low-latency HLS origin ready: media=%s window=%d wait_timeout=%.2fs waiters=%d",
            media_dir,
            settings.window_segments,
            settings.wait_timeout,
            settings.max_waiters,
        )
        yield

    app = FastAPI(
        title="Low-Latency HLS Origin",
        version="1.0.0",
        lifespan=lifespan,
        description=(
            "Single-rendition low-latency HLS origin. Ingest pre-cut parts and "
            "whole segments in order; publish a rolling playlist with "
            "EXT-X-SERVER-CONTROL:CAN-BLOCK-RELOAD=YES and honour blocking "
            "playlist reloads via _HLS_msn / _HLS_part."
        ),
    )

    @app.get("/healthz", response_class=PlainTextResponse)
    async def healthz() -> str:
        return "ok"

    @app.api_route("/live/index.m3u8", methods=["GET", "HEAD"])
    async def playlist(request: Request) -> Response:
        catalog: Catalog = app.state.catalog
        slots: WaiterSlots = app.state.slots
        metrics: WaitMetrics = app.state.metrics
        params = parse_playlist_params(request)
        if params.error is not None:
            return _error(400, params.error)

        if params.msn is None:
            return _playlist_response(catalog, settings)

        # Only pulls that actually have to wait take a slot. Decision and slot
        # acquisition happen without an await in between, so a pull can never
        # be admitted after the count is observed as full.
        decision = catalog.decide(params.msn, params.part)
        if decision.state != "wait":
            return _playlist_response(catalog, settings)

        if not slots.try_acquire():
            metrics.rejected_full += 1
            return _busy_response(settings, reason="waiter slots are full")

        metrics.waits_started += 1
        try:
            outcome = await _wait_with_disconnect(
                request,
                catalog,
                params.msn,
                params.part,
                settings.wait_timeout,
            )
        finally:
            slots.release()

        if outcome is DISCONNECTED:
            metrics.disconnected += 1
            # The peer is gone; the response body is irrelevant, but returning
            # completes the ASGI cycle cleanly and releases the slot above.
            return Response(status_code=499)

        if outcome == "timeout":
            metrics.timeouts += 1
            return _busy_response(settings, reason="timed out waiting for media")
        if outcome == "slid_out":
            metrics.waits_slid_out += 1
        else:
            metrics.waits_ready += 1
        return _playlist_response(catalog, settings)

    @app.api_route("/media/{name}", methods=["GET", "HEAD"])
    async def media(name: str) -> Response:
        catalog: Catalog = app.state.catalog
        try:
            path = catalog.file_for(name)
        except NotFound:
            return _error(404, "media not published")
        extension = name.rsplit(".", 1)[-1].lower()
        return FileResponse(
            path,
            media_type=EXTENSION_MIME.get(extension, "application/octet-stream"),
            headers={"Cache-Control": "public, max-age=31536000, immutable"},
        )

    @app.post("/ingest/part")
    async def ingest_part(request: Request) -> Response:
        catalog: Catalog = app.state.catalog
        metrics: WaitMetrics = app.state.metrics
        query = request.query_params
        try:
            msn = _parse_int(query.get("msn"))
            part = _parse_int(query.get("part"))
            duration = float(query.get("duration", ""))
        except (TypeError, ValueError):
            return _error(400, "msn, part and duration are required query parameters")
        if msn is None or part is None:
            return _error(400, "msn, part and duration are required query parameters")
        independent = query.get("independent", "").lower() in {"1", "true", "yes"}

        try:
            body = await request.body()
        except ClientDisconnect:
            return Response(status_code=499)
        if len(body) > settings.max_upload_bytes:
            return _error(413, "media upload exceeds HLS_MAX_UPLOAD_BYTES")

        try:
            item = await catalog.add_part(
                msn=msn,
                part=part,
                duration=duration,
                data=body,
                extension=query.get("ext"),
                independent=independent,
            )
        except BadUpload as exc:
            return _error(400, str(exc))
        except OutOfOrder as exc:
            return _error(409, str(exc))
        except PublishError as exc:  # pragma: no cover - defensive
            return _error(400, str(exc))
        metrics.uploads_parts += 1
        return JSONResponse(
            {
                "published": "part",
                "msn": msn,
                "part": item.index,
                "uri": item.uri,
                "bytes": item.size,
                "duration": item.duration,
            },
            status_code=201,
        )

    @app.post("/ingest/segment")
    async def ingest_segment(request: Request) -> Response:
        catalog: Catalog = app.state.catalog
        metrics: WaitMetrics = app.state.metrics
        query = request.query_params
        try:
            msn = _parse_int(query.get("msn"))
            duration = float(query.get("duration", ""))
        except (TypeError, ValueError):
            return _error(400, "msn and duration are required query parameters")
        if msn is None:
            return _error(400, "msn and duration are required query parameters")

        try:
            body = await request.body()
        except ClientDisconnect:
            return Response(status_code=499)
        if len(body) > settings.max_upload_bytes:
            return _error(413, "media upload exceeds HLS_MAX_UPLOAD_BYTES")

        try:
            segment = await catalog.add_full_segment(
                msn=msn,
                duration=duration,
                data=body,
                extension=query.get("ext"),
            )
        except BadUpload as exc:
            return _error(400, str(exc))
        except OutOfOrder as exc:
            return _error(409, str(exc))
        except PublishError as exc:  # pragma: no cover - defensive
            return _error(400, str(exc))
        metrics.uploads_segments += 1
        removed = catalog.prune()
        return JSONResponse(
            {
                "published": "segment",
                "msn": msn,
                "uri": segment.full_uri,
                "bytes": segment.full_size,
                "duration": segment.duration,
                "pruned": removed,
            },
            status_code=201,
        )

    @app.get("/status")
    async def status() -> JSONResponse:
        catalog: Catalog = app.state.catalog
        slots: WaiterSlots = app.state.slots
        metrics: WaitMetrics = app.state.metrics
        segments = catalog.snapshot()
        return JSONResponse(
            {
                "waiters": {
                    "in_use": slots.in_use,
                    "limit": slots.limit,
                },
                "catalog": {
                    "segments": [
                        {
                            "msn": seg.msn,
                            "closed": seg.closed,
                            "parts": [p.index for p in seg.parts],
                            "part_uris": [p.uri for p in seg.parts],
                            "full_uri": seg.full_uri,
                            "duration": seg.duration,
                        }
                        for seg in segments
                    ],
                    "advertised_msn": [
                        seg.msn for seg in catalog.advertised_segments()
                    ],
                    "publish_count": catalog.publish_count,
                },
                "metrics": {
                    "waits_started": metrics.waits_started,
                    "waits_ready": metrics.waits_ready,
                    "waits_slid_out": metrics.waits_slid_out,
                    "timeouts": metrics.timeouts,
                    "rejected_full": metrics.rejected_full,
                    "disconnected": metrics.disconnected,
                    "uploads_parts": metrics.uploads_parts,
                    "uploads_segments": metrics.uploads_segments,
                },
                "settings": {
                    "wait_timeout": settings.wait_timeout,
                    "max_waiters": settings.max_waiters,
                    "window_segments": settings.window_segments,
                    "part_target": catalog.part_target(settings.part_target),
                },
            }
        )

    @app.get("/", response_class=PlainTextResponse)
    async def index() -> str:
        return (
            "Low-latency HLS origin\n"
            "\n"
            "Playlist:   GET /live/index.m3u8\n"
            "Blocking:   GET /live/index.m3u8?_HLS_msn=N (or &_HLS_part=P)\n"
            "Media:      GET /media/seg-<msn>-part-<p>.<ext>\n"
            "Upload part:    POST /ingest/part?msn=N&part=P&duration=S&ext=ts\n"
            "Upload segment: POST /ingest/segment?msn=N&duration=S&ext=ts\n"
            "Status:     GET /status\n"
        )

    return app


def _playlist_response(catalog: Catalog, settings: Settings) -> Response:
    closed = catalog.advertised_segments()
    open_segment = catalog.open_segment()
    if closed:
        media_sequence = closed[0].msn
    elif open_segment is not None:
        media_sequence = open_segment.msn
    else:
        media_sequence = catalog.initial_msn
    body = render(
        segments=closed,
        open_segment=open_segment,
        media_sequence=media_sequence,
        part_target=catalog.part_target(settings.part_target),
        settings=settings,
    )
    return Response(
        content=body,
        media_type="application/vnd.apple.mpegurl",
        headers={
            "Cache-Control": "no-cache, no-store",
            # No chunked encoding: LL-HLS playlists are small, and this keeps
            # simple HTTP clients (curl, hls.js reloads) predictable.
            "Content-Length": str(len(body.encode("utf-8"))),
        },
    )


def _busy_response(settings: Settings, *, reason: str) -> Response:
    retry_after = max(1, round(settings.part_target))
    return PlainTextResponse(
        f"503: {reason}; retry the playlist request\n",
        status_code=503,
        headers={
            "Retry-After": str(retry_after),
            "Cache-Control": "no-cache, no-store",
        },
    )


def _error(status: int, detail: str) -> Response:
    return JSONResponse({"detail": detail}, status_code=status)


async def _wait_with_disconnect(
    request: Request,
    catalog: Catalog,
    msn: int,
    part: int | None,
    timeout: float,
) -> Literal["available", "slid_out", "timeout"] | object:
    """Wait for media, aborting as soon as the client disconnects.

    The wait itself is woken by catalog publish events; the disconnect watcher
    is a second task on the ASGI receive channel. Whichever finishes first
    wins and the other is cancelled, so a dropped connection never keeps a
    waiter slot until the timeout.
    """
    wait_task = asyncio.create_task(catalog.wait_until(msn, part, timeout))
    disconnect_task = asyncio.create_task(_watch_disconnect(request))
    try:
        done, _pending = await asyncio.wait(
            {wait_task, disconnect_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
    finally:
        for task in (wait_task, disconnect_task):
            if not task.done():
                task.cancel()
        # Reap cancelled tasks so they cannot log "never retrieved" warnings.
        await asyncio.gather(wait_task, disconnect_task, return_exceptions=True)

    if disconnect_task in done and disconnect_task.result():
        return DISCONNECTED

    if wait_task not in done:  # pragma: no cover - defensive
        return "timeout"
    outcome, _waited = wait_task.result()
    return outcome


async def _watch_disconnect(request: Request) -> bool:
    while True:
        message = await request.receive()
        if message["type"] == "http.disconnect":
            return True
