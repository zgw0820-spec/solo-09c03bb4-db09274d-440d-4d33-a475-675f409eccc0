"""End-to-end tests for the low-latency HLS origin using httpx + ASGI."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from app.config import Settings
from app.main import create_app


def make_app(tmp_path: Path, **overrides) -> tuple:
    defaults = {
        "data_dir": tmp_path,
        "wait_timeout": 5.0,
        "max_waiters": 2,
        "window_segments": 3,
        "part_target": 0.5,
        "default_segment_duration": 2.0,
    }
    defaults.update(overrides)
    settings = Settings(**defaults)
    app = create_app(settings)
    return app, settings


async def upload_part(client, msn, part, duration=0.5, data=b"x", **extra):
    return await client.post(
        "/ingest/part",
        params={"msn": msn, "part": part, "duration": duration, **extra},
        content=data,
    )


async def upload_segment(client, msn, duration=2.0, data=b"full", **extra):
    return await client.post(
        "/ingest/segment",
        params={"msn": msn, "duration": duration, **extra},
        content=data,
    )


async def fetch(client, **params):
    return await client.get("/live/index.m3u8", params=params)


@pytest.fixture
async def ctx(tmp_path):
    app, settings = make_app(tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=transport, base_url="http://test"
    ) as client:
        yield client, app, settings


async def test_plain_pull_returns_playlist_with_can_block_reload(ctx):
    client, _, _ = ctx
    response = await fetch(client)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/vnd.apple.mpegurl")
    body = response.text
    assert "#EXTM3U" in body
    assert "CAN-BLOCK-RELOAD=YES" in body
    assert "#EXT-X-PART-INF:PART-TARGET=0.5" in body


async def test_published_parts_appear_and_download(ctx):
    client, _, _ = ctx
    assert (await upload_part(client, 0, 0, data=b"part-zero")).status_code == 201
    assert (await upload_part(client, 0, 1, data=b"part-one")).status_code == 201

    body = (await fetch(client)).text
    assert '#EXT-X-PART:DURATION=0.5,URI="seg-0-part-0.ts",INDEPENDENT=YES' in body
    assert 'URI="seg-0-part-1.ts"' in body

    media = await client.get("/media/seg-0-part-0.ts")
    assert media.status_code == 200
    assert media.content == b"part-zero"
    assert media.headers["content-type"] == "video/mp2t"


async def test_whole_segment_enters_rolling_window_only_when_closed(ctx):
    client, _, _ = ctx
    await upload_segment(client, 0, data=b"seg0")
    body = (await fetch(client)).text
    assert "#EXT-X-MEDIA-SEQUENCE:0" in body
    assert "seg-0-full.ts" in body

    for msn in range(1, 6):
        await upload_segment(client, msn, data=f"seg{msn}".encode())

    body = (await fetch(client)).text
    # window_segments=3 keeps only the newest three closed segments
    assert "#EXT-X-MEDIA-SEQUENCE:3" in body
    assert "seg-2-full.ts" not in body
    for msn in (3, 4, 5):
        assert f"seg-{msn}-full.ts" in body
    # pruned media is gone from disk and 404s
    assert (await client.get("/media/seg-0-full.ts")).status_code == 404


async def test_media_unavailable_before_publish(ctx):
    client, _, _ = ctx
    assert (await client.get("/media/seg-0-part-0.ts")).status_code == 404


async def test_out_of_order_uploads_rejected(ctx):
    client, _, _ = ctx
    response = await upload_segment(client, 1)
    assert response.status_code == 409
    assert (await upload_part(client, 0, 1)).status_code == 409
    assert (await upload_part(client, 0, 0)).status_code == 201
    assert (await upload_part(client, 0, 0)).status_code == 409


async def test_blocking_wait_is_woken_by_publish(ctx):
    client, app, settings = ctx
    task = asyncio.create_task(fetch(client, _HLS_msn=0, _HLS_part=0))
    await asyncio.sleep(0.1)
    assert app.state.metrics.waits_started == 1
    assert app.state.slots.in_use == 1
    started = asyncio.get_running_loop().time()
    await upload_part(client, 0, 0)
    response = await asyncio.wait_for(task, timeout=2.0)
    elapsed = asyncio.get_running_loop().time() - started
    assert response.status_code == 200
    assert 'URI="seg-0-part-0.ts"' in response.text
    assert elapsed < settings.wait_timeout / 2, "wait should be woken by publish"
    assert app.state.metrics.waits_ready == 1
    assert app.state.slots.in_use == 0


async def test_blocking_wait_on_whole_segment(ctx):
    client, _, _ = ctx
    task = asyncio.create_task(fetch(client, _HLS_msn=0))
    await asyncio.sleep(0.05)
    await upload_part(client, 0, 0)
    await asyncio.sleep(0.05)
    assert not task.done(), "whole-segment wait must not finish on a part"
    await upload_segment(client, 0)
    response = await asyncio.wait_for(task, timeout=2.0)
    assert response.status_code == 200
    assert "seg-0-full.ts" in response.text


async def test_wait_that_exceeds_timeout_returns_503(tmp_path):
    app, _settings = make_app(tmp_path, wait_timeout=0.3)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await fetch(client, _HLS_msn=0, _HLS_part=0)
        assert response.status_code == 503
        assert "Retry-After" in response.headers
        assert app.state.metrics.timeouts == 1
        assert app.state.slots.in_use == 0


async def test_part_past_end_of_closed_segment_waits_for_next_segment(ctx):
    client, app, _ = ctx
    await upload_segment(client, 0)  # closed segment with no parts at all
    # _HLS_part=5 targets a part past the end; effective target is seg 1 part 0
    task = asyncio.create_task(fetch(client, _HLS_msn=0, _HLS_part=1))
    await asyncio.sleep(0.1)
    assert app.state.slots.in_use == 1
    await upload_part(client, 1, 0)
    response = await asyncio.wait_for(task, timeout=2.0)
    assert response.status_code == 200
    assert 'URI="seg-1-part-0.ts"' in response.text


async def test_part_beyond_last_part_waits_for_next_segment_first_part(ctx):
    client, app, _ = ctx
    await upload_part(client, 0, 0)
    await upload_part(client, 0, 1)
    await upload_segment(client, 0)
    task = asyncio.create_task(fetch(client, _HLS_msn=0, _HLS_part=2))
    await asyncio.sleep(0.1)
    assert not task.done()
    assert app.state.slots.in_use == 1
    # The first part of segment 1 answers it; no part of segment 0 ever will.
    await upload_part(client, 1, 0)
    response = await asyncio.wait_for(task, timeout=2.0)
    assert response.status_code == 200
    assert 'URI="seg-1-part-0.ts"' in response.text


async def test_target_slid_out_returns_current_playlist_immediately(ctx):
    client, app, _ = ctx
    for msn in range(5):
        await upload_segment(client, msn)
    # window_segments=3 -> advertised window is 2..4
    started = asyncio.get_running_loop().time()
    response = await fetch(client, _HLS_msn=0, _HLS_part=3)
    elapsed = asyncio.get_running_loop().time() - started
    assert response.status_code == 200
    assert elapsed < 0.5
    assert app.state.slots.in_use == 0
    assert app.state.metrics.waits_started == 0
    assert "seg-4-full.ts" in response.text


async def test_wait_that_slides_out_while_blocked_returns_current_playlist(ctx):
    client, app, _ = ctx
    await upload_segment(client, 0)
    task = asyncio.create_task(fetch(client, _HLS_msn=0, _HLS_part=0))
    await asyncio.sleep(0.05)
    for msn in range(1, 6):
        await upload_segment(client, msn)
    response = await asyncio.wait_for(task, timeout=2.0)
    assert response.status_code == 200
    assert app.state.metrics.waits_slid_out == 1
    assert "seg-3-full.ts" in response.text


async def test_available_target_does_not_take_a_slot(ctx):
    client, app, _ = ctx
    await upload_part(client, 0, 0)
    for _ in range(5):
        response = await fetch(client, _HLS_msn=0, _HLS_part=0)
        assert response.status_code == 200
    assert app.state.metrics.waits_started == 0
    assert app.state.slots.in_use == 0


async def test_waiter_slots_full_rejects_only_waiting_pulls(ctx):
    client, app, _ = ctx  # max_waiters=2
    waiting = [
        asyncio.create_task(fetch(client, _HLS_msn=0, _HLS_part=index))
        for index in range(2)
    ]
    await asyncio.sleep(0.05)
    assert app.state.slots.in_use == 2

    rejected = await fetch(client, _HLS_msn=0, _HLS_part=9)
    assert rejected.status_code == 503
    assert app.state.metrics.rejected_full == 1

    # A plain pull still works, and so does a pull whose target is available.
    assert (await fetch(client)).status_code == 200
    await upload_part(client, 0, 0)
    assert (await fetch(client, _HLS_msn=0, _HLS_part=0)).status_code == 200

    # Uploads are never blocked by full waiter capacity.
    assert (await upload_part(client, 0, 1)).status_code == 201

    for task in waiting:
        response = await asyncio.wait_for(task, timeout=2.0)
        assert response.status_code == 200
    assert app.state.slots.in_use == 0


async def test_disconnect_releases_waiter_slot_immediately(ctx):
    client, app, _ = ctx
    request = client.build_request("GET", "/live/index.m3u8", params={"_HLS_msn": 0})
    task = asyncio.create_task(client.send(request))
    await asyncio.sleep(0.05)
    assert app.state.slots.in_use == 1
    assert app.state.metrics.waits_started == 1
    assert app.state.metrics.disconnected == 0

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # Cancellation must free the slot well before the 5s wait timeout.
    for _ in range(40):
        if app.state.slots.in_use == 0:
            break
        await asyncio.sleep(0.05)
    assert app.state.slots.in_use == 0
    assert app.state.metrics.disconnected == 0  # canceled task, not a clean disconnect


async def test_closed_connection_before_publish_releases_slot(tmp_path):
    """A real client disconnect (receive -> http.disconnect) frees the slot."""
    app, _settings = make_app(tmp_path, wait_timeout=10.0)
    sent = []

    async with app.router.lifespan_context(app):
        receive_queue: asyncio.Queue = asyncio.Queue()

        async def receive():
            return await receive_queue.get()

        async def send(message):
            sent.append(message)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/live/index.m3u8",
            "raw_path": b"/live/index.m3u8",
            "query_string": b"_HLS_msn=0",
            "root_path": "",
            "headers": [(b"host", b"test")],
            "server": ("test", 80),
            "client": ("127.0.0.1", 12345),
        }

        async def run():
            await app(scope, receive, send)

        task = asyncio.create_task(run())
        await receive_queue.put({"type": "http.request", "body": b"", "more_body": False})
        for _ in range(40):
            if app.state.slots.in_use == 1:
                break
            await asyncio.sleep(0.05)
        assert app.state.slots.in_use == 1

        await receive_queue.put({"type": "http.disconnect"})
        for _ in range(40):
            if task.done():
                break
            await asyncio.sleep(0.05)
        assert task.done(), "the handler should finish once the peer disconnects"
        assert app.state.slots.in_use == 0
        assert app.state.metrics.disconnected == 1
        assert sent and sent[0]["status"] == 499


async def test_status_reports_waiters_and_metrics(ctx):
    client, _, _ = ctx
    task = asyncio.create_task(fetch(client, _HLS_msn=0, _HLS_part=0))
    await asyncio.sleep(0.05)
    payload = (await client.get("/status")).json()
    assert payload["waiters"] == {"in_use": 1, "limit": 2}
    await upload_part(client, 0, 0)
    await asyncio.wait_for(task, timeout=2.0)
    payload = (await client.get("/status")).json()
    assert payload["waiters"]["in_use"] == 0
    assert payload["metrics"]["waits_ready"] == 1
    assert payload["catalog"]["publish_count"] == 1


async def test_startup_clears_stale_media(tmp_path):
    media_dir = tmp_path / "live"
    media_dir.mkdir(parents=True)
    (media_dir / "seg-99-full.ts").write_bytes(b"left over")
    app, _settings = make_app(tmp_path)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert list(media_dir.iterdir()) == []
        assert (await client.get("/media/seg-99-full.ts")).status_code == 404


async def test_head_supported_on_playlist_and_media(ctx):
    client, _, _ = ctx
    await upload_segment(client, 0, data=b"payload")
    playlist = await client.head("/live/index.m3u8")
    assert playlist.status_code == 200
    assert playlist.headers["content-type"].startswith("application/vnd.apple.mpegurl")
    media = await client.head("/media/seg-0-full.ts")
    assert media.status_code == 200
    assert media.headers["content-length"] == str(len(b"payload"))


async def test_bad_params(ctx):
    client, _, _ = ctx
    assert (
        await client.get("/live/index.m3u8", params={"_HLS_part": "3"})
    ).status_code == 400
    assert (
        await client.get("/live/index.m3u8", params={"_HLS_msn": "x"})
    ).status_code == 400
    assert (
        await client.get("/live/index.m3u8", params={"_HLS_msn": "-1"})
    ).status_code == 400


async def test_one_publish_wakes_many_waiters(ctx):
    client, app, _ = ctx  # max_waiters=2
    tasks = [
        asyncio.create_task(fetch(client, _HLS_msn=0, _HLS_part=0)),
        asyncio.create_task(fetch(client, _HLS_msn=0)),
    ]
    await asyncio.sleep(0.05)
    assert app.state.slots.in_use == 2
    await upload_part(client, 0, 0)
    part_pull = await asyncio.wait_for(tasks[0], timeout=2.0)
    assert part_pull.status_code == 200
    assert not tasks[1].done(), "the whole-segment waiter is not satisfied yet"
    await upload_segment(client, 0)
    whole_pull = await asyncio.wait_for(tasks[1], timeout=2.0)
    assert whole_pull.status_code == 200
    assert app.state.slots.in_use == 0
    assert app.state.metrics.waits_ready == 2


async def test_ingest_validation(ctx):
    client, app, _ = ctx
    bad = [
        await client.post("/ingest/part", params={"msn": 0, "part": 0}, content=b"x"),
        await client.post(
            "/ingest/part",
            params={"msn": 0, "part": 0, "duration": "0"},
            content=b"x",
        ),
        await client.post(
            "/ingest/part",
            params={"msn": 0, "part": 0, "duration": "-1"},
            content=b"x",
        ),
        await client.post(
            "/ingest/part",
            params={"msn": 0, "part": 0, "duration": 0.5, "ext": "../etc"},
            content=b"x",
        ),
        await client.post("/ingest/segment", params={"msn": 0}, content=b"x"),
    ]
    assert [response.status_code for response in bad] == [400, 400, 400, 400, 400]
    assert app.state.metrics.uploads_parts == 0
    assert app.state.metrics.uploads_segments == 0
    # Nothing was left behind in the media directory.
    assert list(app.state.catalog.media_dir.iterdir()) == []


async def test_media_route_only_serves_published_uris(ctx):
    """Media is served from the catalog index, never from a filesystem path."""
    client, app, _ = ctx
    # Plant a file next to the media directory; it must stay unreachable.
    stray = app.state.catalog.media_dir.parent / "secret.txt"
    stray.write_text("secret")
    try:
        for name in ("../secret.txt", "..%2Fsecret.txt", "nope.ts"):
            response = await client.get(f"/media/{name}")
            assert response.status_code == 404, name
    finally:
        stray.unlink()
    assert (await client.get("/media/seg-0-part-0.ts")).status_code == 404


async def test_part_target_raised_to_actual_part_duration(tmp_path):
    app, _settings = make_app(tmp_path, part_target=0.5)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert "PART-TARGET=0.5" in (await fetch(client)).text
        await upload_part(client, 0, 0, duration=1.25)
        assert "PART-TARGET=1.25" in (await fetch(client)).text
        assert "PART-INF" in (await fetch(client)).text
