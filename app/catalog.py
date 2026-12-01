"""Event-driven catalog for a single live HLS rendition.

The catalog owns

* the ordered segments (media sequence numbers, "MSN") and their parts,
* the media files published on disk, indexed by playlist URI,
* one publish event that wakes blocking playlist pulls on every publish.

A media file is written to a temporary name, flushed, and renamed into place
*before* it is inserted into the catalog. Anything a rendered playlist can
reference is therefore already downloadable.
"""

from __future__ import annotations

import asyncio
import math
import os
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

EXTENSION_MIME = {
    "ts": "video/mp2t",
    "m4s": "video/iso.segment",
    "mp4": "video/mp4",
    "m4v": "video/mp4",
    "m4a": "audio/mp4",
    "aac": "audio/aac",
    "vtt": "text/vtt",
    "cmfv": "video/mp4",
    "cmfa": "audio/mp4",
}

State = Literal["available", "slid_out", "wait"]


class PublishError(ValueError):
    """An upload that cannot be accepted without breaking catalog invariants."""


class BadUpload(PublishError):
    """Malformed upload (bad duration, extension, size, ...) -> HTTP 400."""


class OutOfOrder(PublishError):
    """Upload conflicts with the required publish order -> HTTP 409."""


class NotFound(LookupError):
    """A media URI is not published (yet)."""


@dataclass(frozen=True, slots=True)
class Decision:
    """What a playlist pull should do right now, plus the target it waits on."""

    state: State
    msn: int
    part: int | None


@dataclass(slots=True)
class Part:
    index: int
    uri: str
    duration: float
    independent: bool
    path: Path
    size: int


@dataclass(slots=True)
class Segment:
    msn: int
    parts: list[Part] = field(default_factory=list)
    closed: bool = False
    full_uri: str | None = None
    full_path: Path | None = None
    full_size: int = 0
    full_duration: float = 0.0

    @property
    def duration(self) -> float:
        """Published duration: the closed segment's, else the parts' sum."""
        if self.full_uri is not None:
            return self.full_duration
        return sum(part.duration for part in self.parts)

    @property
    def last_part_index(self) -> int | None:
        return self.parts[-1].index if self.parts else None


class Catalog:
    """Segment/part state for one rendition; all mutation on the event loop."""

    def __init__(
        self,
        media_dir: Path,
        *,
        initial_msn: int = 0,
        window_segments: int = 4,
        default_extension: str = "ts",
    ) -> None:
        if window_segments < 1:
            raise ValueError("window_segments must be >= 1")
        self.media_dir = Path(media_dir)
        self.media_dir.mkdir(parents=True, exist_ok=True)
        self.initial_msn = initial_msn
        self.window_segments = window_segments
        self.default_extension = _clean_extension(default_extension)

        self._segments: dict[int, Segment] = {}
        self._files: dict[str, Path] = {}
        # Wakes blocking playlist requests. Publishing swaps in a fresh
        # (unset) event after setting the current one; a waiter captures the
        # event *before* inspecting the catalog, so a publish that lands in
        # between can never be missed. The swap is a plain assignment on the
        # event-loop thread, so no lock is needed and a cancelled waiter
        # (client disconnected) unwinds immediately.
        self._published = asyncio.Event()
        self._upload_lock = asyncio.Lock()
        self.publish_count = 0
        # Largest part duration published so far; the playlist's PART-TARGET
        # must be at least this (RFC 8216bis) and is bumped lazily.
        self.max_part_duration = 0.0

    # ------------------------------------------------------------- read views

    def reset_media_dir(self) -> int:
        """Remove media left over from a previous run.

        The catalog is in-memory, so files from a previous process are not
        reachable through any URI. Dropping them at startup keeps the volume
        from growing across restarts. Returns the number of files removed.
        """
        removed = 0
        for path in self.media_dir.iterdir():
            if path.is_file():
                _unlink(path)
                removed += 1
        return removed

    def snapshot(self) -> list[Segment]:
        return [self._segments[msn] for msn in sorted(self._segments)]

    def file_for(self, uri: str) -> Path:
        path = self._files.get(uri)
        if path is None or not path.is_file():
            raise NotFound(uri)
        return path

    def part_target(self, configured: float) -> float:
        """``PART-TARGET`` to advertise: configured floor, actual max raised."""
        return max(configured, self.max_part_duration)

    def advertised_segments(self) -> list[Segment]:
        """Closed segments currently listed in the rolling playlist."""
        closed = [seg for _, seg in sorted(self._segments.items()) if seg.closed]
        return closed[-self.window_segments :]

    def advertised_first_msn(self) -> int | None:
        advertised = self.advertised_segments()
        return advertised[0].msn if advertised else None

    def open_segment(self) -> Segment | None:
        if not self._segments:
            return None
        newest = self._segments[max(self._segments)]
        return None if newest.closed else newest

    @property
    def expected_msn(self) -> int:
        """MSN the next upload must use.

        While a segment is open, further parts of that same segment are
        expected; once it is closed the next segment number is expected.
        """
        if not self._segments:
            return self.initial_msn
        newest = self._segments[max(self._segments)]
        return newest.msn if not newest.closed else newest.msn + 1

    # ------------------------------------------------------- request decision

    def decide(self, msn: int, part: int | None) -> Decision:
        """Decide what a (possibly blocking) playlist pull should do now.

        * ``slid_out``  - the target segment already left the advertised
          window (or its media is gone), so the current playlist is a valid
          answer immediately;
        * ``available`` - the target is already published;
        * ``wait``      - the target is not published yet. ``msn``/``part`` on
          the returned decision are the *effective* target to wait for.
        """
        first_advertised = self.advertised_first_msn()
        if first_advertised is not None and msn < first_advertised:
            return Decision("slid_out", msn, part)
        if self._segments and msn < min(self._segments):
            # Older than anything still retained; its media is gone.
            return Decision("slid_out", msn, part)
        if not self._segments and msn < self.initial_msn:
            return Decision("slid_out", msn, part)

        segment = self._segments.get(msn)
        if segment is None:
            return Decision("wait", msn, part)

        if part is None:
            return Decision("available" if segment.closed else "wait", msn, None)

        last_part = segment.last_part_index
        if last_part is not None and part <= last_part:
            return Decision("available", msn, part)
        if segment.closed:
            # The requested part is past the last part of a closed segment:
            # the next meaningful publication is the first part of the next
            # segment.
            return Decision("wait", msn + 1, 0)
        return Decision("wait", msn, part)

    async def wait_until(
        self, msn: int, part: int | None, timeout: float
    ) -> tuple[State | Literal["timeout"], bool]:
        """Wait until the pull can be answered with a playlist.

        The target may be redirected by :meth:`decide` (a part number past
        the end of a closed segment waits for the following segment's first
        part). Returns ``(outcome, waited)`` where outcome is ``available`` /
        ``slid_out`` / ``timeout`` and ``waited`` reports whether this
        request blocked at least once.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        waited = False
        while True:
            # Capture the event before inspecting the catalog: any publish
            # after this point sets *this* event, so the check below and the
            # wait cannot race with a publish.
            wakeup = self._published
            state = self._answerable(msn, part)
            if state is not None:
                return state, waited
            remaining = deadline - loop.time()
            if remaining <= 0:
                return "timeout", waited
            waited = True
            try:
                await asyncio.wait_for(wakeup.wait(), timeout=remaining)
            except TimeoutError:
                state = self._answerable(msn, part)
                return (state, waited) if state is not None else ("timeout", waited)

    def _answerable(self, msn: int, part: int | None) -> State | None:
        """``available`` / ``slid_out`` if the pull can be answered now, else None.

        Redirects are followed repeatedly: a part past the end of a closed
        segment waits for the next segment's first part, and that target may
        itself be redirected again if the next segment is also already closed.
        """
        current_msn, current_part = msn, part
        for _ in range(64):
            decision = self.decide(current_msn, current_part)
            if decision.state != "wait":
                return decision.state
            if (decision.msn, decision.part) == (current_msn, current_part):
                return None
            current_msn, current_part = decision.msn, decision.part
        return None  # pragma: no cover - defensive against pathological input

    # --------------------------------------------------------------- uploads

    async def add_part(
        self,
        *,
        msn: int,
        part: int,
        duration: float,
        data: bytes,
        extension: str | None = None,
        independent: bool = False,
    ) -> Part:
        _require_duration(duration, "part duration")
        extension = _clean_extension(extension or self.default_extension)
        async with self._upload_lock:
            segment = self._check_part_upload(msn, part)
            # Write first: a failed write must not leave an empty segment
            # behind in the catalog.
            uri = f"seg-{msn}-part-{part}.{extension}"
            path = await self._write_media(uri, data)
            if segment is None:
                segment = Segment(msn=msn)
                self._segments[msn] = segment
            item = Part(
                index=part,
                uri=uri,
                duration=duration,
                independent=independent or part == 0,
                path=path,
                size=len(data),
            )
            segment.parts.append(item)
            self._files[uri] = path
            self.max_part_duration = max(self.max_part_duration, duration)
        await self._notify()
        return item

    async def add_full_segment(
        self,
        *,
        msn: int,
        duration: float,
        data: bytes,
        extension: str | None = None,
    ) -> Segment:
        _require_duration(duration, "segment duration")
        extension = _clean_extension(extension or self.default_extension)
        async with self._upload_lock:
            segment = self._segment_for_upload(msn)
            if segment.closed:
                raise OutOfOrder(f"segment {msn} is already closed")

            uri = f"seg-{msn}-full.{extension}"
            path = await self._write_media(uri, data)
            segment.full_uri = uri
            segment.full_path = path
            segment.full_size = len(data)
            segment.full_duration = duration
            segment.closed = True
            self._files[uri] = path
        await self._notify()
        return segment

    def prune(self) -> list[int]:
        """Drop media for segments well behind the advertised window.

        One extra segment of grace is kept beyond the window so in-flight
        fetches of the previous playlist still find their media.
        """
        last_closed = max(
            (seg.msn for seg in self._segments.values() if seg.closed), default=None
        )
        if last_closed is None:
            return []
        cutoff = last_closed - self.window_segments - 1
        removed: list[int] = []
        for msn in sorted(self._segments):
            segment = self._segments[msn]
            if not segment.closed or msn > cutoff:
                continue
            for part in segment.parts:
                self._files.pop(part.uri, None)
                _unlink(part.path)
            if segment.full_uri is not None:
                self._files.pop(segment.full_uri, None)
                _unlink(segment.full_path)
            del self._segments[msn]
            removed.append(msn)
        return removed

    # --------------------------------------------------------------- internal

    def _check_part_upload(self, msn: int, part: int) -> Segment | None:
        """Validate a part upload without mutating; ``None`` means new segment."""
        expected = self.expected_msn
        if msn != expected:
            if msn < expected:
                raise OutOfOrder(
                    f"segment {msn} is no longer open (expected segment {expected})"
                )
            raise OutOfOrder(
                f"out-of-order upload: expected segment {expected}, got {msn}"
            )
        segment = self._segments.get(msn)
        if segment is None:
            if part != 0:
                raise OutOfOrder(
                    f"out-of-order part for segment {msn}: expected part 0, got {part}"
                )
            return None
        if segment.closed:
            raise OutOfOrder(f"segment {msn} is already closed")
        expected_part = len(segment.parts)
        if part != expected_part:
            raise OutOfOrder(
                f"out-of-order part for segment {msn}: "
                f"expected part {expected_part}, got {part}"
            )
        return segment

    def _segment_for_upload(self, msn: int) -> Segment:
        expected = self.expected_msn
        if msn != expected:
            if msn < expected:
                raise OutOfOrder(
                    f"segment {msn} is no longer open (expected segment {expected})"
                )
            raise OutOfOrder(
                f"out-of-order upload: expected segment {expected}, got {msn}"
            )
        segment = self._segments.get(msn)
        if segment is None:
            segment = Segment(msn=msn)
            self._segments[msn] = segment
        return segment

    async def _write_media(self, uri: str, data: bytes) -> Path:
        target = self.media_dir / uri
        tmp = self.media_dir / f".{uri}.{uuid.uuid4().hex}.tmp"
        await asyncio.to_thread(_write_atomic, tmp, target, data)
        return target

    async def _notify(self) -> None:
        self.publish_count += 1
        current = self._published
        self._published = asyncio.Event()
        current.set()


def _write_atomic(tmp: Path, target: Path, data: bytes) -> None:
    try:
        with open(tmp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        tmp.replace(target)
    finally:
        if tmp.exists():
            tmp.unlink()


def _unlink(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _clean_extension(extension: str) -> str:
    ext = extension.strip().lstrip(".").lower()
    if not SAFE_NAME.match(ext):
        raise BadUpload(f"unsafe media extension {extension!r}")
    return ext


def _require_duration(value: float, label: str) -> None:
    if not math.isfinite(value) or value <= 0:
        raise BadUpload(f"{label} must be a finite positive number")
