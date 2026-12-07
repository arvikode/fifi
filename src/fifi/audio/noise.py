"""Pure-NumPy CPU noise awareness: stationary spectral profiling, rumble cut, and gating."""

from __future__ import annotations

import math

import numpy as np
from numpy.typing import NDArray


class FirstOrderHighPass:
    """Continuous-state 1st-order ~85 Hz high-pass filter for 40 ms audio frames."""

    def __init__(self, sample_rate: int = 16000, cutoff_hz: float = 85.0) -> None:
        dt = 1.0 / float(max(1, sample_rate))
        rc = 1.0 / (2.0 * math.pi * max(1.0, cutoff_hz))
        self._alpha = float(rc / (rc + dt))
        self._prev_x = 0.0
        self._prev_y = 0.0

    def reset(self) -> None:
        self._prev_x = 0.0
        self._prev_y = 0.0

    def process_int16(self, frame: NDArray[np.int16]) -> NDArray[np.float32]:
        """Return rumble-filtered float32 frame in [-1.0, 1.0] preserving phase continuity."""
        x = np.asarray(frame, dtype=np.float32).reshape(-1) / 32768.0
        if x.size == 0:
            return x
        y = np.empty_like(x)
        alpha = self._alpha
        px = self._prev_x
        py = self._prev_y
        # Vectorizable 1st-order difference loop over tiny (640-sample) frames (<0.05 ms).
        for idx in range(x.size):
            cur = float(x[idx])
            py = alpha * (py + cur - px)
            px = cur
            y[idx] = py
        self._prev_x = px
        self._prev_y = py
        return y


def highpass_rumble(
    pcm: NDArray[np.float32],
    sample_rate: int = 16000,
    cutoff_hz: float = 85.0,
) -> NDArray[np.float32]:
    """Attenuate sub-85 Hz fan, AC, and desk vibration rumble cleanly in <1 ms on CPU."""
    x = np.asarray(pcm, dtype=np.float32).reshape(-1)
    if x.size < 64:
        return x
    spec = np.fft.rfft(x)
    freqs = np.fft.rfftfreq(x.size, 1.0 / float(max(1, sample_rate)))
    roll = np.ones(freqs.shape[0], dtype=np.float32)
    low_mask = freqs < cutoff_hz
    if np.any(low_mask):
        roll[low_mask] = np.clip((freqs[low_mask] / cutoff_hz) ** 4, 0.06, 1.0).astype(
            np.float32
        )
    filtered = np.fft.irfft(spec * roll, n=x.size).astype(np.float32)
    return filtered


class NoiseProfileTracker:
    """Adaptive stationary ambient RMS and 257-bin FFT noise floor tracker (0 MB VRAM)."""

    def __init__(
        self,
        *,
        sample_rate: int = 16000,
        initial_ambient_rms: float = 0.001,
        n_fft: int = 512,
    ) -> None:
        self._sample_rate = sample_rate
        self._n_fft = n_fft
        self._win = np.hanning(n_fft).astype(np.float32)
        self._freqs = np.fft.rfftfreq(n_fft, 1.0 / float(max(1, sample_rate)))
        self._ambient_rms = max(0.0005, float(initial_ambient_rms))
        self._noise_mag: NDArray[np.float32] | None = None
        self._noise_frames = 0

    @property
    def ambient_rms(self) -> float:
        return self._ambient_rms

    @property
    def has_spectrum(self) -> bool:
        return self._noise_mag is not None and self._noise_frames >= 2

    def is_noisy(self, threshold_rms: float = 0.0028) -> bool:
        """Return True when measured stationary background noise warrants spectral gating."""
        return self._ambient_rms >= threshold_rms

    def snr_db(self, signal_rms: float) -> float:
        """Return instantaneous SNR in dB relative to tracked ambient floor."""
        ratio = max(signal_rms, 1e-6) / max(self._ambient_rms, 1e-6)
        return 20.0 * math.log10(ratio)

    def update(self, pcm_hp: NDArray[np.float32], rms_hp: float) -> None:
        """Update ambient RMS & stationary spectral floor from non-speech mic audio."""
        clamped = min(max(0.0, float(rms_hp)), 0.08)
        rms_alpha = 0.25 if self._noise_frames < 12 else 0.08
        self._ambient_rms = max(
            0.0005, self._ambient_rms * (1.0 - rms_alpha) + clamped * rms_alpha
        )
        if pcm_hp.size < self._n_fft:
            return
        seg = np.asarray(pcm_hp[: self._n_fft], dtype=np.float32) * self._win
        mag = np.abs(np.fft.rfft(seg)).astype(np.float32)
        if self._noise_mag is None:
            self._noise_mag = mag
        else:
            alpha = 0.14 if self._noise_frames < 8 else 0.05
            self._noise_mag = (self._noise_mag * (1.0 - alpha) + mag * alpha).astype(np.float32)
        self._noise_frames += 1

    def suppress_stationary_noise(
        self,
        pcm: NDArray[np.float32],
        *,
        aggressiveness: float = 1.15,
        floor: float = 0.18,
    ) -> NDArray[np.float32]:
        """Apply overlap-add Wiener noise suppression for Silero VAD & CAM++ verification."""
        x = np.asarray(pcm, dtype=np.float32).reshape(-1)
        n_fft = self._n_fft
        if x.size < n_fft:
            return highpass_rumble(x, sample_rate=self._sample_rate)

        hop = 160
        rem = (x.size - n_fft) % hop
        pad = (hop - rem) if rem else 0
        xp = np.pad(x, (0, pad)) if pad else x
        frames = np.lib.stride_tricks.sliding_window_view(xp, n_fft)[::hop] * self._win[None, :]
        spec = np.fft.rfft(frames, axis=1)
        mag = np.abs(spec)

        noise_mag = self._noise_mag
        if noise_mag is None:
            frame_rms = np.sqrt(np.mean(frames * frames, axis=1))
            cut = float(np.percentile(frame_rms, 20))
            quiet = mag[frame_rms <= cut]
            noise_mag = (
                np.mean(quiet, axis=0).astype(np.float32)
                if quiet.size > 0
                else np.min(mag, axis=0).astype(np.float32)
            )

        mag_sq = mag * mag
        noise_sq = aggressiveness * (noise_mag[None, :] * noise_mag[None, :])
        gain = np.clip((mag_sq - noise_sq) / np.maximum(mag_sq, 1e-12), floor, 1.0).astype(
            np.float32
        )
        gain[:, self._freqs < 85.0] *= 0.12

        clean_frames = np.fft.irfft(spec * gain, n=n_fft, axis=1) * self._win[None, :]
        out = np.zeros(xp.size, dtype=np.float32)
        norm = np.zeros(xp.size, dtype=np.float32)
        win_sq = self._win * self._win
        for idx in range(clean_frames.shape[0]):
            start = idx * hop
            out[start : start + n_fft] += clean_frames[idx]
            norm[start : start + n_fft] += win_sq
        cleaned: NDArray[np.float32] = np.asarray(
            out[: x.size] / np.maximum(norm[: x.size], 1e-6),
            dtype=np.float32,
        )
        return cleaned
