"""M3U8 rendering for the low-latency rolling playlist.

The playlist is a single-rendition LL-HLS media playlist:

* ``EXT-X-SERVER-CONTROL:CAN-BLOCK-RELOAD=YES`` tells players they may use
  blocking playlist reloads with ``_HLS_msn`` / ``_HLS_part``;
* closed segments are listed as ``EXTINF`` + whole-segment URI;
* parts of the still-open segment are listed as ``EXT-X-PART`` entries, but
  only once their bytes have been published.

Nothing that is not already downloadable is listed. In particular no
``EXT-X-PRELOAD-HINT`` is emitted, because a hint by definition names media
that is not yet available.
"""

from __future__ import annotations

import math

from app.catalog import Part, Segment
from app.config import Settings


def _fmt(value: float) -> str:
    # HLS durations are decimal seconds; avoid scientific notation.
    text = f"{value:.3f}".rstrip("0").rstrip(".")
    return text if text not in ("", "-0") else "0"


def render(
    *,
    segments: list[Segment],
    open_segment: Segment | None,
    media_sequence: int,
    part_target: float,
    settings: Settings,
) -> str:
    """Render the playlist.

    ``segments`` are the closed segments currently in the rolling window,
    oldest first; ``open_segment`` (if any) supplies the parts that were
    already published for the segment still being produced.
    """
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:9",
        "#EXT-X-INDEPENDENT-SEGMENTS",
        f"#EXT-X-TARGETDURATION:{_target_duration(segments, settings)}",
        f"#EXT-X-MEDIA-SEQUENCE:{media_sequence}",
        f"#EXT-X-PART-INF:PART-TARGET={_fmt(part_target)}",
        (
            "#EXT-X-SERVER-CONTROL:CAN-BLOCK-RELOAD=YES,"
            f"PART-HOLD-BACK={_fmt(_hold_back(part_target, settings))}"
        ),
    ]

    for segment in segments:
        # A segment is advertised only once its whole-segment media exists, so
        # every URI in the playlist is downloadable.
        if segment.full_uri is None:  # pragma: no cover - catalog invariant
            continue
        lines.append(f"#EXTINF:{_fmt(segment.duration)},")
        lines.append(segment.full_uri)

    if open_segment is not None:
        for part in open_segment.parts:
            lines.append(_part_line(part))
    return "\n".join(lines) + "\n"


def _part_line(part: Part) -> str:
    independent = ",INDEPENDENT=YES" if part.independent else ""
    return (
        f"#EXT-X-PART:DURATION={_fmt(part.duration)},"
        f'URI="{part.uri}"{independent}'
    )


def _hold_back(part_target: float, settings: Settings) -> float:
    segment_duration = max(settings.default_segment_duration, part_target)
    return max(segment_duration, part_target * 3.0)


def _target_duration(segments: list[Segment], settings: Settings) -> int:
    if not segments:
        return max(1, math.ceil(settings.default_segment_duration))
    longest = max(segment.duration for segment in segments)
    # RFC 8216: EXT-X-TARGETDURATION must be >= every EXTINF, so round up.
    return max(1, math.ceil(longest))
