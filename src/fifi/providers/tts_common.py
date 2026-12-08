"""Shared TTS normalization, 48 kHz WASAPI upsampling, SAPI fallback, & barge-in playback."""

from __future__ import annotations

import contextlib
import itertools
import re
import subprocess
import sys
import threading
from collections import deque
from collections.abc import Iterator
from typing import Any

import numpy as np
import sounddevice as sd
from numpy.typing import NDArray

_MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_CODE_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)

DEFAULT_FILLERS: tuple[str, ...] = (
    "Hmm, let me check.",
    "One second.",
    "Let me think.",
    "Give me just a moment.",
    "Alright, looking into it.",
)


def clean_for_speech(text: str) -> str:
    """Strip markdown, ARIA snapshot tags, and extra whitespace so speech sounds natural."""
    cleaned = _CODE_FENCE_RE.sub(" ", text)
    cleaned = re.sub(r"^\s*###\s*(?:Page|Snapshot|Error)\b.*$", " ", cleaned, flags=re.MULTILINE)
    cleaned = re.sub(r"^\s*-\s*Page URL:.*$", " ", cleaned, flags=re.MULTILINE)
    cleaned = re.sub(r"^\s*-\s*Page Title:\s*", "", cleaned, flags=re.MULTILINE)
    cleaned = re.sub(r"\[(?:ref|level|cursor)=[^\]]+\]", " ", cleaned)
    cleaned = _MARKDOWN_LINK_RE.sub(r"\1", cleaned)
    cleaned = cleaned.replace("`", "").replace("**", "").replace("*", "")
    cleaned = re.sub(r"^\s*#{1,6}\s+", "", cleaned, flags=re.MULTILINE)
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned.strip()


class StreamingCubicUpsampler:
    """Stateful 2x cubic half-band upsampler preserving chunk boundary continuity."""

    def __init__(self) -> None:
        self._last: NDArray[np.float32] | None = None

    def reset(self) -> None:
        self._last = None

    def process(self, pcm: NDArray[np.float32]) -> NDArray[np.float32]:
        x = np.asarray(pcm, dtype=np.float32).reshape(-1)
        if x.size == 0:
            return x
        left = self._last if self._last is not None else x[:1]
        padded = np.concatenate([left, x, x[-1:], x[-1:]])
        self._last = x[-1:].copy()
        mid = (
            -padded[:-3] + 9.0 * padded[1:-2] + 9.0 * padded[2:-1] - padded[3:]
        ) * (1.0 / 16.0)
        out = np.empty(x.size * 2, dtype=np.float32)
        out[0::2] = x
        out[1::2] = np.clip(mid, -1.0, 1.0)
        return out


def upsample_2x_cubic(pcm: NDArray[np.float32]) -> NDArray[np.float32]:
    """High-clarity 2x cubic half-band upsampler (e.g. 24 kHz -> 48 kHz without aliasing)."""
    x = np.asarray(pcm, dtype=np.float32).reshape(-1)
    if x.size < 4:
        return np.repeat(x, 2)
    padded = np.pad(x, (1, 2), mode="edge")
    mid = (-padded[:-3] + 9.0 * padded[1:-2] + 9.0 * padded[2:-1] - padded[3:]) * (1.0 / 16.0)
    out = np.empty(x.size * 2, dtype=np.float32)
    out[0::2] = x
    out[1::2] = np.clip(mid, -1.0, 1.0)
    return out


def resolve_wasapi_output(preferred_rate: int = 48000) -> tuple[int | None, int]:
    """Pick clean Windows WASAPI speaker device at native 48 kHz to avoid MME shimmer."""
    try:
        hostapis = sd.query_hostapis()
        for api in hostapis:
            name = str(api.get("name", ""))
            if "WASAPI" in name.upper():
                dev_idx = api.get("default_output_device", -1)
                if isinstance(dev_idx, int) and dev_idx >= 0:
                    dev_info = sd.query_devices(dev_idx)
                    sr = int(float(dev_info.get("default_samplerate", preferred_rate)))
                    return dev_idx, sr
    except Exception:
        pass
    return None, preferred_rate


def open_output_stream(src_sample_rate: int) -> tuple[sd.OutputStream, int]:
    """Open stable 48 kHz output stream with comfortable kernel buffering (no WASAPI tearing)."""
    target_sr = 48000 if src_sample_rate * 2 == 48000 else src_sample_rate
    try:
        stream = sd.OutputStream(
            samplerate=target_sr,
            channels=2,
            dtype="float32",
            latency=0.08,
        )
        return stream, target_sr
    except Exception:
        return (
            sd.OutputStream(
                samplerate=src_sample_rate,
                channels=1,
                dtype="float32",
                latency=0.08,
            ),
            src_sample_rate,
        )


def shape_pcm_chunk(
    pcm: NDArray[np.float32],
    sample_rate: int,
    *,
    fade_ms: float = 3.0,
    tail_pad_ms: float = 0.0,
    gain: float = 1.25,
) -> NDArray[np.float32]:
    """Apply uniform natural gain, soft 3 ms edge fades, and optional drain silence."""
    audio = np.asarray(pcm, dtype=np.float32).reshape(-1)
    if audio.size == 0:
        return audio

    scaled = audio * float(gain)
    peak = float(np.max(np.abs(scaled)))
    if peak > 0.94:
        scaled = scaled * (0.94 / peak)

    fade_samples = min(scaled.size // 4, max(0, int(sample_rate * (fade_ms / 1000.0))))
    if fade_samples > 1:
        ramp = np.linspace(0.0, 1.0, fade_samples, dtype=np.float32)
        scaled[:fade_samples] *= ramp
        scaled[-fade_samples:] *= ramp[::-1]

    pad_samples = max(0, int(sample_rate * (tail_pad_ms / 1000.0)))
    if pad_samples > 0:
        scaled = np.concatenate([scaled, np.zeros(pad_samples, dtype=np.float32)])
    return scaled


def write_interruptible(
    stream: sd.OutputStream,
    audio: NDArray[np.float32],
    stop_event: threading.Event,
    *,
    block_size: int = 1024,
) -> None:
    """Write interruptible audio blocks without triggering driver-period underruns."""
    mono = np.asarray(audio, dtype=np.float32).reshape(-1)
    channels = max(1, int(getattr(stream, "channels", 1)))
    framed = (
        np.column_stack([mono, mono])
        if channels == 2
        else mono.reshape(-1, 1)
    )
    for idx in range(0, mono.size, block_size):
        if stop_event.is_set():
            break
        stream.write(framed[idx : idx + block_size])


class CallbackAudioPlayer:
    """Jitter-free PortAudio callback player with continuous buffering & instant fade-out stop."""

    def __init__(
        self,
        sample_rate: int,
        stop_event: threading.Event,
        *,
        channels: int = 2,
        blocksize: int = 1024,
        latency: float = 0.08,
    ) -> None:
        self._sample_rate = sample_rate
        self._channels = channels
        self._blocksize = blocksize
        self._latency = latency
        self._stop_event = stop_event
        self._lock = threading.Lock()
        self._bufs: deque[NDArray[np.float32]] = deque()
        self._offset = 0
        self._last_frame = np.zeros(channels, dtype=np.float32)
        self._finish_requested = False
        self._done_event = threading.Event()
        self._stream: sd.OutputStream | None = None

    @property
    def sample_rate(self) -> int:
        return self._sample_rate

    @property
    def has_queued_audio(self) -> bool:
        with self._lock:
            return bool(self._bufs) and not self._stop_event.is_set()

    def start(self) -> None:
        """Open clean native output stream (48 kHz or WASAPI native rate if different)."""
        if self._stream is not None:
            return
        _wasapi_idx, wasapi_sr = resolve_wasapi_output(self._sample_rate)
        rates = [self._sample_rate]
        if wasapi_sr not in rates and wasapi_sr in {44100, 48000}:
            rates.append(wasapi_sr)
        candidates: list[tuple[int, int]] = []
        for sr in rates:
            candidates.append((sr, self._channels))
            candidates.append((sr, 1))
        candidates.append((24000, 1))
        last_exc: Exception | None = None
        for sr, ch in candidates:
            try:
                stream = sd.OutputStream(
                    samplerate=sr,
                    channels=ch,
                    dtype="float32",
                    blocksize=self._blocksize,
                    latency=self._latency,
                    callback=self._sd_callback,
                )
                stream.start()
                self._sample_rate = sr
                self._channels = ch
                self._last_frame = np.zeros(ch, dtype=np.float32)
                self._stream = stream
                return
            except Exception as exc:
                last_exc = exc
        if last_exc is not None:
            raise last_exc

    def push(self, pcm_mono: NDArray[np.float32]) -> None:
        """Queue mono float32 samples into the lock-protected callback ring."""
        arr = np.asarray(pcm_mono, dtype=np.float32).reshape(-1)
        if arr.size == 0 or self._stop_event.is_set():
            return
        if self._channels == 2:
            framed = np.column_stack([arr, arr]).astype(np.float32, copy=False)
        else:
            framed = arr.reshape(-1, 1)
        with self._lock:
            if not self._stop_event.is_set():
                self._bufs.append(framed)

    def render_block(self, outdata: NDArray[np.float32], frames: int) -> bool:
        """Fill `outdata` (frames, channels); return False when playback should end."""
        with self._lock:
            if self._stop_event.is_set():
                self._bufs.clear()
                self._offset = 0
                outdata.fill(0.0)
                fade_len = min(frames, max(1, int(self._sample_rate * 0.003)))
                if np.any(self._last_frame != 0.0) and fade_len > 1:
                    ramp = np.linspace(1.0, 0.0, fade_len, dtype=np.float32).reshape(-1, 1)
                    outdata[:fade_len] = self._last_frame.reshape(1, -1) * ramp
                self._last_frame.fill(0.0)
                self._done_event.set()
                return False

            written = 0
            while written < frames and self._bufs:
                head = self._bufs[0]
                avail = head.shape[0] - self._offset
                take = min(avail, frames - written)
                outdata[written : written + take] = head[self._offset : self._offset + take]
                self._last_frame = outdata[written + take - 1].copy()
                written += take
                self._offset += take
                if self._offset >= head.shape[0]:
                    self._bufs.popleft()
                    self._offset = 0

            if written < frames:
                outdata[written:] = 0.0
                if written == 0:
                    self._last_frame.fill(0.0)

            if self._finish_requested and not self._bufs:
                self._done_event.set()
                return False
            return True

    def _sd_callback(
        self,
        outdata: NDArray[np.float32],
        frames: int,
        time_info: Any,
        status: sd.CallbackFlags,
    ) -> None:
        del time_info, status
        keep_going = self.render_block(outdata, frames)
        if not keep_going:
            raise sd.CallbackStop

    def finish_and_close(self, drain_timeout: float = 30.0) -> None:
        """Drain queued audio smoothly unless `stop_event` requests immediate abort."""
        with self._lock:
            self._finish_requested = True
            empty_now = not self._bufs
        if empty_now and not self._stop_event.is_set():
            self._done_event.set()

        deadline = float(drain_timeout)
        elapsed = 0.0
        while not self._stop_event.is_set() and not self._done_event.wait(0.02):
            elapsed += 0.02
            if elapsed >= deadline:
                break

        stream = self._stream
        self._stream = None
        if stream is not None:
            with contextlib.suppress(Exception):
                if self._stop_event.is_set():
                    stream.abort()
                else:
                    stream.stop()
            with contextlib.suppress(Exception):
                stream.close()


class WindowsSAPITTSProvider:
    """Zero-download Windows SAPI5 speech synthesizer fallback."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._filler_iter = itertools.cycle(DEFAULT_FILLERS)

    def speak(self, text: str) -> None:
        spoken = clean_for_speech(text)
        if not spoken or sys.platform != "win32":
            return
        safe = spoken.replace("'", "''")
        ps_cmd = (
            "Add-Type -AssemblyName System.Speech; "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            "$s.Rate = 1; "
            f"$s.Speak('{safe}')"
        )
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        with self._lock:
            self.stop()
            self._proc = subprocess.Popen(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
                creationflags=creationflags,
            )
            proc = self._proc
        proc.wait()
        with self._lock:
            if self._proc is proc:
                self._proc = None

    def speak_stream(self, sentences: Iterator[str]) -> None:
        for sentence in sentences:
            self.speak(sentence)

    def play_filler(self) -> None:
        self.speak(next(self._filler_iter))

    def stop(self) -> None:
        proc = self._proc
        if proc is not None and proc.poll() is None:
            with contextlib.suppress(Exception):
                proc.terminate()
        self._proc = None
