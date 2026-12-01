"""Runtime configuration for the low-latency HLS origin."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _env_str(name: str, default: str) -> str:
    value = os.environ.get(name)
    return default if value is None or value == "" else value


def _env_int(name: str, default: int) -> int:
    raw = _env_str(name, str(default))
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc


def _env_float(name: str, default: float) -> float:
    raw = _env_str(name, str(default))
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc


@dataclass(frozen=True, slots=True)
class Settings:
    """All knobs are environment-driven and validated on construction."""

    data_dir: Path = Path("/data")
    # How long a blocking playlist request may wait before a 503 is returned.
    wait_timeout: float = 10.0
    # Maximum number of pulls that may be blocked at the same time. Pulls whose
    # target is already available never consume a slot.
    max_waiters: int = 8
    # Number of segments advertised in the rolling playlist window.
    window_segments: int = 4
    initial_msn: int = 0
    # PART-TARGET written to the playlist. Also the minimum PART-TARGET.
    part_target: float = 0.5
    default_segment_duration: float = 2.0
    default_media_extension: str = "ts"
    max_upload_bytes: int = 64 * 1024 * 1024

    @classmethod
    def from_env(cls) -> Settings:
        settings = cls(
            data_dir=Path(_env_str("HLS_DATA_DIR", "/data")),
            wait_timeout=_env_float("HLS_WAIT_TIMEOUT", 10.0),
            max_waiters=_env_int("HLS_MAX_WAITERS", 8),
            window_segments=_env_int("HLS_WINDOW_SEGMENTS", 4),
            initial_msn=_env_int("HLS_INITIAL_MSN", 0),
            part_target=_env_float("HLS_PART_TARGET", 0.5),
            default_segment_duration=_env_float("HLS_DEFAULT_SEGMENT_DURATION", 2.0),
            default_media_extension=_env_str("HLS_DEFAULT_MEDIA_EXTENSION", "ts").lstrip("."),
            max_upload_bytes=_env_int("HLS_MAX_UPLOAD_BYTES", 64 * 1024 * 1024),
        )
        settings.validate()
        return settings

    def validate(self) -> None:
        if self.wait_timeout <= 0:
            raise ValueError("HLS_WAIT_TIMEOUT must be > 0")
        if self.max_waiters < 1:
            raise ValueError("HLS_MAX_WAITERS must be >= 1")
        if self.window_segments < 1:
            raise ValueError("HLS_WINDOW_SEGMENTS must be >= 1")
        if self.initial_msn < 0:
            raise ValueError("HLS_INITIAL_MSN must be >= 0")
        if self.part_target <= 0:
            raise ValueError("HLS_PART_TARGET must be > 0")
        if self.default_segment_duration <= 0:
            raise ValueError("HLS_DEFAULT_SEGMENT_DURATION must be > 0")
        if self.max_upload_bytes <= 0:
            raise ValueError("HLS_MAX_UPLOAD_BYTES must be > 0")
