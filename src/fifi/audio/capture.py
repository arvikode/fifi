"""Non-blocking 16 kHz microphone audio capture via sounddevice."""

from __future__ import annotations

import contextlib
import queue
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass

import numpy as np
import sounddevice as sd
from numpy.typing import NDArray


def play_wake_chime(sample_rate: int = 16000) -> None:
    """Play a soft, non-blocking 120 ms two-tone chime when Fifi wakes up."""

    def _play() -> None:
        with contextlib.suppress(Exception):
            dur1 = int(sample_rate * 0.055)
            dur2 = int(sample_rate * 0.065)
            t1 = np.arange(dur1, dtype=np.float32) / float(sample_rate)
            t2 = np.arange(dur2, dtype=np.float32) / float(sample_rate)
            env1 = np.sin(np.pi * np.linspace(0.0, 1.0, dur1, dtype=np.float32))
            env2 = np.sin(np.pi * np.linspace(0.0, 1.0, dur2, dtype=np.float32))
            tone1 = 0.12 * env1 * np.sin(2.0 * np.pi * 660.0 * t1)
            tone2 = 0.14 * env2 * np.sin(2.0 * np.pi * 880.0 * t2)
            audio = np.concatenate([tone1, tone2]).astype(np.float32)
            sd.play(audio, samplerate=sample_rate, blocking=True)

    threading.Thread(target=_play, name="fifi-chime", daemon=True).start()


@dataclass(frozen=True, slots=True)
class AudioDeviceInfo:
    """Metadata for an available audio input device."""

    index: int
    name: str
    max_input_channels: int
    default_samplerate: float
    is_default: bool


def compute_rms(frame_int16: NDArray[np.int16]) -> float:
    """Compute normalized RMS amplitude in [0.0, 1.0] for an int16 frame."""
    if frame_int16.size == 0:
        return 0.0
    samples = frame_int16.astype(np.float32) / 32768.0
    return float(np.sqrt(np.mean(samples * samples)))


def list_input_devices() -> list[AudioDeviceInfo]:
    """Return all audio devices that expose at least one input channel."""
    default_in = sd.default.device[0]
    devices = sd.query_devices()
    results: list[AudioDeviceInfo] = []
    for idx, dev in enumerate(devices):
        max_in = int(dev.get("max_input_channels", 0))
        if max_in <= 0:
            continue
        results.append(
            AudioDeviceInfo(
                index=idx,
                name=str(dev.get("name", f"Device {idx}")),
                max_input_channels=max_in,
                default_samplerate=float(dev.get("default_samplerate", 16000.0)),
                is_default=(idx == default_in),
            )
        )
    return results


class MicStream:
    """Bounded queue-backed microphone reader yielding fixed-size 16 kHz int16 frames."""

    def __init__(
        self,
        sample_rate: int = 16000,
        chunk_samples: int = 1280,
        device_index: int | None = None,
        max_queue_frames: int = 250,
    ) -> None:
        self._sample_rate = sample_rate
        self._chunk_samples = chunk_samples
        self._device_index = device_index
        self._queue: queue.Queue[NDArray[np.int16]] = queue.Queue(maxsize=max_queue_frames)
        self._stream: sd.InputStream | None = None

    def _callback(
        self,
        indata: NDArray[np.int16],
        frames: int,
        time_info: object,
        status: sd.CallbackFlags,
    ) -> None:
        del frames, time_info, status
        chunk = np.array(indata[:, 0], dtype=np.int16, copy=True)
        try:
            self._queue.put_nowait(chunk)
        except queue.Full:
            # Drop the oldest frame so audio latency never spirals upward.
            with contextlib.suppress(queue.Empty):
                self._queue.get_nowait()
            with contextlib.suppress(queue.Full):
                self._queue.put_nowait(chunk)

    def start(self) -> None:
        """Open and start the PortAudio input stream."""
        if self._stream is not None:
            return
        self._stream = sd.InputStream(
            samplerate=self._sample_rate,
            channels=1,
            dtype="int16",
            blocksize=self._chunk_samples,
            device=self._device_index,
            callback=self._callback,
        )
        self._stream.start()

    def stop(self) -> None:
        """Stop and close the input stream cleanly."""
        if self._stream is None:
            return
        try:
            self._stream.stop()
            self._stream.close()
        finally:
            self._stream = None

    def read_frame(self, timeout: float = 0.25) -> NDArray[np.int16] | None:
        """Read one 80 ms frame or return None on timeout."""
        try:
            return self._queue.get(timeout=timeout)
        except queue.Empty:
            return None

    def drain(self) -> int:
        """Discard any queued stale frames (used after Fifi finishes speaking)."""
        drained = 0
        while True:
            try:
                self._queue.get_nowait()
                drained += 1
            except queue.Empty:
                break
        return drained

    def frames(self, stop_flag: Callable[[], bool]) -> Iterator[NDArray[np.int16]]:
        """Yield frames until `stop_flag()` returns True."""
        while not stop_flag():
            frame = self.read_frame(timeout=0.2)
            if frame is not None:
                yield frame
