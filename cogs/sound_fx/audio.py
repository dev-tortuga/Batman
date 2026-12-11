"""Bounded LRU PCM cache, overlapping PCM mixer, and ffmpeg 2-pass loudnorm converter."""

import asyncio
import audioop
from collections import OrderedDict
import json
import math
import os
import tempfile
import threading
from typing import Callable, Optional

import discord

from .utils import (
    FRAME_BYTES,
    LOUDNORM_JSON_RE,
    MAX_CONCURRENT_TRACKS,
    MAX_PCM_CACHE_BYTES,
    MAX_SOUND_DURATION_SEC,
)


class PCMCache:
    """Bounded LRU cache for pre-decoded 48kHz stereo PCM files."""

    def __init__(self, max_bytes: int = MAX_PCM_CACHE_BYTES):
        self.max_bytes = max_bytes
        self._cache: OrderedDict[str, bytes] = OrderedDict()
        self._total_bytes = 0
        self._lock = threading.Lock()

    def get(self, file_path: str) -> bytes:
        """Return cached PCM bytes or read from disk and insert into the LRU cache."""
        with self._lock:
            cached = self._cache.get(file_path)
            if cached is not None:
                self._cache.move_to_end(file_path)
                return cached

        # Perform disk I/O outside _lock so concurrent cache hits are not blocked
        with open(file_path, "rb") as f:
            data = f.read()

        with self._lock:
            existing = self._cache.pop(file_path, None)
            if existing is not None:
                self._total_bytes -= len(existing)
            if len(data) <= self.max_bytes:
                self._cache[file_path] = data
                self._total_bytes += len(data)
                while self._total_bytes > self.max_bytes and self._cache:
                    _, evicted = self._cache.popitem(last=False)
                    self._total_bytes -= len(evicted)
        return data

    async def async_get(self, file_path: str) -> bytes:
        """Async wrapper around get(), offloading disk reads to a worker thread."""
        with self._lock:
            cached = self._cache.get(file_path)
            if cached is not None:
                self._cache.move_to_end(file_path)
                return cached
        return await asyncio.to_thread(self.get, file_path)

    def invalidate(self, file_path: str) -> None:
        """Evict a specific PCM file from the cache if present."""
        with self._lock:
            existing = self._cache.pop(file_path, None)
            if existing is not None:
                self._total_bytes -= len(existing)


class PCMMixerSource(discord.AudioSource):
    """Thread-safe real-time PCM mixer supporting overlapping custom sounds."""

    def __init__(self, get_volume: Callable[[], float]):
        self._get_volume = get_volume
        self._lock = threading.Lock()
        self._tracks: list[list] = []
        self._finished = False

    def try_add_track(
        self,
        pcm_bytes: bytes,
        get_track_volume: Optional[Callable[[], Optional[float]]] = None,
    ) -> bool:
        """Queue a PCM track into the active mixer, evicting the oldest if at capacity."""
        with self._lock:
            if self._finished:
                return False
            # Drop the oldest active track when exceeding MAX_CONCURRENT_TRACKS
            if len(self._tracks) >= MAX_CONCURRENT_TRACKS:
                self._tracks.pop(0)
            self._tracks.append([pcm_bytes, 0, get_track_volume])
            return True

    def read(self) -> bytes:
        """Return the next 20ms mixed stereo PCM frame, or b'' once all tracks end."""
        with self._lock:
            if not self._tracks:
                self._finished = True
                return b""

            chunks = []
            remaining_tracks = []
            for track in self._tracks:
                data, offset, get_track_vol = track
                chunk = data[offset : offset + FRAME_BYTES]
                if chunk:
                    # Pad final partial frame with silence to match Discord's 20ms FRAME_BYTES
                    if len(chunk) < FRAME_BYTES:
                        chunk = chunk + (b"\x00" * (FRAME_BYTES - len(chunk)))
                    chunks.append((chunk, get_track_vol))
                    new_offset = offset + FRAME_BYTES
                    if new_offset < len(data):
                        track[1] = new_offset
                        remaining_tracks.append(track)
            self._tracks = remaining_tracks

            if not chunks:
                self._finished = True
                return b""

        global_vol = max(0.0, min(2.0, float(self._get_volume())))
        mixed = b"\x00" * FRAME_BYTES
        for chunk, get_track_vol in chunks:
            # Per-track volume override takes precedence over the guild global volume
            override_vol = get_track_vol() if get_track_vol is not None else None
            if override_vol is not None:
                eff_vol = max(0.0, min(2.0, float(override_vol)))
            else:
                eff_vol = global_vol
            # 16-bit signed little-endian PCM uses sample width=2 bytes
            if eff_vol != 1.0:
                chunk = audioop.mul(chunk, 2, eff_vol)
            mixed = audioop.add(mixed, chunk, 2)
        return mixed

    def is_opus(self) -> bool:
        return False


def _parse_loudnorm_stats(stderr_text: str) -> Optional[dict]:
    """Extract ffmpeg pass-1 loudnorm JSON measurements from stderr."""
    matches = LOUDNORM_JSON_RE.findall(stderr_text)
    if not matches:
        return None
    try:
        stats = json.loads(matches[-1])
        required = ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")
        parsed = {}
        for k in required:
            val = float(stats[k])
            if not math.isfinite(val):
                return None
            parsed[k] = val
        return parsed
    except Exception:
        return None


async def _run_ffmpeg(args: list[str], timeout: float = 30.0) -> tuple[int, str]:
    """Execute ffmpeg with a hard timeout and return (returncode, stderr_text)."""
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        *args,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise RuntimeError("오디오 변환 시간이 초과되었습니다.")
    return proc.returncode, stderr_bytes.decode("utf-8", errors="replace")


async def convert_and_normalize_to_pcm(
    raw_bytes: bytes,
    ext: str,
    out_pcm_path: str,
) -> float:
    """Convert audio bytes to 48kHz stereo s16le PCM with 2-pass -16 LUFS loudnorm."""
    os.makedirs(os.path.dirname(out_pcm_path), exist_ok=True)
    tmp_in_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tf:
            tf.write(raw_bytes)
            tmp_in_path = tf.name

        # Pass 1: measure source loudness for linear 2-pass normalization
        pass1_args = [
            "-hide_banner",
            "-nostats",
            "-i",
            tmp_in_path,
            "-t",
            str(MAX_SOUND_DURATION_SEC),
            "-af",
            "loudnorm=I=-16:TP=-1.5:LRA=11:print_format=json",
            "-f",
            "null",
            "-",
        ]
        rc1, stderr1 = await _run_ffmpeg(pass1_args)
        stats = _parse_loudnorm_stats(stderr1) if rc1 == 0 else None

        if stats is not None:
            af_filter = (
                "loudnorm=I=-16:TP=-1.5:LRA=11"
                f":measured_I={stats['input_i']}"
                f":measured_TP={stats['input_tp']}"
                f":measured_LRA={stats['input_lra']}"
                f":measured_thresh={stats['input_thresh']}"
                f":offset={stats['target_offset']}"
                ":linear=true"
            )
        else:
            af_filter = "loudnorm=I=-16:TP=-1.5:LRA=11"

        # Pass 2: apply linear loudnorm using measured stats (or 1-pass fallback)
        pass2_args = [
            "-hide_banner",
            "-y",
            "-i",
            tmp_in_path,
            "-t",
            str(MAX_SOUND_DURATION_SEC),
            "-af",
            af_filter,
            "-ar",
            "48000",
            "-ac",
            "2",
            "-f",
            "s16le",
            out_pcm_path,
        ]
        rc2, stderr2 = await _run_ffmpeg(pass2_args)
        # Retry with dynamic 1-pass loudnorm if 2-pass linear normalization fails
        if rc2 != 0 and stats is not None:
            fallback_args = [
                "-hide_banner",
                "-y",
                "-i",
                tmp_in_path,
                "-t",
                str(MAX_SOUND_DURATION_SEC),
                "-af",
                "loudnorm=I=-16:TP=-1.5:LRA=11",
                "-ar",
                "48000",
                "-ac",
                "2",
                "-f",
                "s16le",
                out_pcm_path,
            ]
            rc2, stderr2 = await _run_ffmpeg(fallback_args)

        if rc2 != 0 or not os.path.exists(out_pcm_path):
            tail = stderr2.strip().splitlines()[-1] if stderr2.strip() else "unknown error"
            raise RuntimeError(f"ffmpeg 변환 실패: {tail}")

        size_bytes = os.path.getsize(out_pcm_path)
        if size_bytes <= 0:
            if os.path.exists(out_pcm_path):
                os.remove(out_pcm_path)
            raise RuntimeError("유효한 오디오 스트림이 포함되어 있지 않습니다.")

        # Duration in seconds: 48000 Hz * 2 channels * 2 bytes/sample = 48000 * 4 bytes/sec
        return round(size_bytes / (48000 * 4), 2)
    finally:
        if tmp_in_path and os.path.exists(tmp_in_path):
            try:
                os.remove(tmp_in_path)
            except OSError:
                pass
