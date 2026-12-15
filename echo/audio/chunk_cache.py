"""Save completed audio and timing metadata for resume and optional reuse."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import struct
import tempfile
from dataclasses import asdict
from pathlib import Path

from echo.audio.assemble import audio_duration_ms
from echo.script import Segment, Timing

log = logging.getLogger(__name__)


def audio_key(identity: str, voice: str, speed: float, text: str) -> str:
    payload = json.dumps([identity, voice, speed, text], ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def metadata_path(path: Path) -> Path:
    return path.with_suffix(path.suffix + ".json")


def read_segment(path: Path, index: int, *, allow_legacy: bool = False) -> Segment | None:
    try:
        size = path.stat().st_size
        if not size:
            return None
        info_path = metadata_path(path)
        if allow_legacy and not info_path.exists():
            duration = audio_duration_ms(path)
            return Segment(index, path, duration) if duration > 0 else None
        info = json.loads(info_path.read_text(encoding="utf-8"))
        duration = int(info["duration_ms"])
        if size != info["size"] or duration <= 0:
            return None
        timings = [Timing(**entry) for entry in info["timings"]]
        return Segment(index, path, duration, timings)
    except (OSError, KeyError, TypeError, ValueError, struct.error):
        return None


def write_metadata(segment: Segment) -> None:
    info = {
        "size": segment.path.stat().st_size,
        "duration_ms": segment.duration_ms,
        "timings": [asdict(timing) for timing in segment.timings],
    }
    metadata_path(segment.path).write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")


def publish_segment(segment: Segment, path: Path) -> Segment:
    # Stage the bytes in the destination filesystem. A process dying mid-copy
    # cannot leave truncated audio that a later conversion mistakes for a hit.
    with tempfile.TemporaryDirectory(prefix=".chunk-", dir=path.parent) as directory:
        staged = Path(directory) / path.name
        try:
            os.link(segment.path, staged)
        except OSError:
            shutil.copyfile(segment.path, staged)
        published = Segment(segment.index, staged, segment.duration_ms, segment.timings)
        write_metadata(published)
        metadata_path(staged).replace(metadata_path(path))
        staged.replace(path)
    return Segment(segment.index, path, segment.duration_ms, segment.timings)


class ChunkCache:
    """A cache scoped to the caller's opt-in directory and keyed by audio inputs."""

    def __init__(self, directory: Path):
        self.root = directory.expanduser() / "speech-v1"

    def _path(self, key: str, suffix: str) -> Path:
        return self.root / key[:2] / key[2:] / f"audio{suffix}"

    def get(self, key: str, destination: Path, index: int) -> Segment | None:
        segment = read_segment(self._path(key, destination.suffix), index)
        if segment is not None:
            try:
                return publish_segment(segment, destination)
            except OSError:
                log.debug("Cached audio could not be copied", exc_info=True)
        return None

    def put(self, key: str, segment: Segment) -> None:
        path = self._path(key, segment.path.suffix)
        try:
            if read_segment(path, segment.index):
                return
            path.parent.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".publish-", dir=path.parent.parent) as directory:
                entry = Path(directory) / "entry"
                entry.mkdir()
                publish_segment(segment, entry / path.name)
                # Publish audio and sidecar together. A concurrent writer may
                # win the rename, in which case the existing valid entry wins.
                entry.rename(path.parent)
        except OSError:
            if not path.exists():
                log.debug("Could not store audio in the cache", exc_info=True)


def clean_resume(segments: list[Segment], directory: Path) -> None:
    """Remove only the chunks used for this completed book."""
    for segment in segments:
        try:
            segment.path.unlink(missing_ok=True)
            metadata_path(segment.path).unlink(missing_ok=True)
        except OSError:
            log.debug("Could not remove completed chunk %s", segment.path, exc_info=True)
    try:
        directory.rmdir()
    except OSError:
        # Other books, older drafts or files placed here by the caller may remain.
        pass
