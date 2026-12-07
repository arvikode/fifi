"""Zero-VRAM CPU Speaker Verification (CAM++ ONNX) & Windows CoreAudio output meter."""

from __future__ import annotations

import contextlib
import ctypes
import os
import sys
import threading
from ctypes import POINTER, Structure, byref, c_float, c_int, c_long, c_void_p
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import onnxruntime as rt
from numpy.typing import NDArray

_CAMPPLUS_URL = (
    "https://huggingface.co/csukuangfj/speaker-embedding-models/resolve/main/"
    "3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx"
)
_CAMPPLUS_FILENAME = "campplus_sv_en_16k.onnx"


class _GUID(Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]


_CLSID_MM_DEVICE_ENUM = _GUID(
    0xBCDE0395, 0xE52F, 0x467C, (ctypes.c_ubyte * 8)(0x8E, 0x3D, 0xC4, 0x57, 0x92, 0x91, 0x69, 0x2E)
)
_IID_IMM_DEVICE_ENUM = _GUID(
    0xA95664D2, 0x9614, 0x4F35, (ctypes.c_ubyte * 8)(0xA7, 0x46, 0xDE, 0x8D, 0xB6, 0x36, 0x17, 0xE6)
)
_IID_I_AUDIO_METER_INFO = _GUID(
    0xC02216F6, 0x8C67, 0x4B5B, (ctypes.c_ubyte * 8)(0x9D, 0x00, 0xD0, 0x08, 0xE7, 0x3E, 0x00, 0x64)
)
_TLS = threading.local()


def default_speaker_cache_dir() -> Path:
    """Keep speaker verification ONNX assets under LocalAppData on C:\\ by default."""
    local_app_data = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    return local_app_data / "fifi" / "models" / "speaker"


def default_voiceprint_path() -> Path:
    """Persist user's enrolled voiceprint embedding on C:\\ LocalAppData."""
    local_app_data = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    return local_app_data / "fifi" / "voiceprint.npz"


def _vtbl_fn(ptr: c_void_p, slot: int, restype: Any, *argtypes: Any) -> Any:
    vt = ctypes.cast(ptr, POINTER(POINTER(c_void_p)))[0]
    return ctypes.WINFUNCTYPE(restype, c_void_p, *argtypes)(vt[slot])


class WindowsAudioMeter:
    """Reads live Windows speaker output peak level [0.0, 1.0] in <0.5 ms."""

    def __init__(self) -> None:
        self._lock = threading.Lock()

    def peak_level(self) -> float:
        """Return current default speaker playback peak in [0.0, 1.0], or 0.0 on error."""
        if sys.platform != "win32":
            return 0.0
        try:
            meter = getattr(_TLS, "audio_meter", None)
            if meter is None or not meter.value:
                ole32 = ctypes.windll.ole32
                ole32.CoInitializeEx(None, 2)
                enum_ptr = c_void_p()
                hr = ole32.CoCreateInstance(
                    byref(_CLSID_MM_DEVICE_ENUM),
                    None,
                    1,
                    byref(_IID_IMM_DEVICE_ENUM),
                    byref(enum_ptr),
                )
                if hr != 0 or not enum_ptr.value:
                    return 0.0
                dev = c_void_p()
                hr2 = _vtbl_fn(enum_ptr, 4, c_long, c_int, c_int, POINTER(c_void_p))(
                    enum_ptr, 0, 0, byref(dev)
                )
                _vtbl_fn(enum_ptr, 2, ctypes.c_ulong)(enum_ptr)
                if hr2 != 0 or not dev.value:
                    return 0.0
                m_ptr = c_void_p()
                hr3 = _vtbl_fn(
                    dev,
                    3,
                    c_long,
                    POINTER(_GUID),
                    ctypes.c_ulong,
                    c_void_p,
                    POINTER(c_void_p),
                )(dev, byref(_IID_I_AUDIO_METER_INFO), 1, None, byref(m_ptr))
                _vtbl_fn(dev, 2, ctypes.c_ulong)(dev)
                if hr3 != 0 or not m_ptr.value:
                    return 0.0
                _TLS.audio_meter = m_ptr
                meter = m_ptr

            val = c_float(0.0)
            hr4 = _vtbl_fn(meter, 3, c_long, POINTER(c_float))(meter, byref(val))
            if hr4 != 0:
                _TLS.audio_meter = None
                return 0.0
            return max(0.0, min(1.0, float(val.value)))
        except Exception:
            return 0.0


def extract_kaldi_fbank(
    pcm_f32: NDArray[np.float32], sample_rate: int = 16000, n_mels: int = 80
) -> NDArray[np.float32]:
    """Compute CMVN-normalized 80-bin Kaldi log-mel Fbank features [1, T, 80]."""
    x = np.asarray(pcm_f32, dtype=np.float32).reshape(-1) * 32768.0
    frame_len = int(sample_rate * 0.025)
    hop_len = int(sample_rate * 0.010)
    n_fft = 512
    if x.size < frame_len:
        x = np.pad(x, (0, frame_len - x.size))
    num_frames = 1 + (x.size - frame_len) // hop_len
    idx = np.arange(frame_len)[None, :] + np.arange(num_frames)[:, None] * hop_len
    frames = x[idx].astype(np.float32, copy=True)
    frames -= frames.mean(axis=1, keepdims=True)
    frames[:, 1:] = frames[:, 1:] - 0.97 * frames[:, :-1]
    frames[:, 0] *= 1.0 - 0.97
    povey = np.power(
        0.5 - 0.5 * np.cos(2.0 * np.pi * np.arange(frame_len) / (frame_len - 1)),
        0.85,
    ).astype(np.float32)
    frames *= povey[None, :]

    spec = np.fft.rfft(frames, n=n_fft)
    power = (spec.real * spec.real + spec.imag * spec.imag).astype(np.float32)

    low_mel = float(1127.0 * np.log(1.0 + 20.0 / 700.0))
    high_mel = float(1127.0 * np.log(1.0 + (sample_rate * 0.5 - 400.0) / 700.0))
    mel_pts = np.linspace(low_mel, high_mel, n_mels + 2)
    hz_pts = 700.0 * (np.exp(mel_pts / 1127.0) - 1.0)
    bins = np.floor((n_fft + 1) * hz_pts / sample_rate).astype(int)
    fbank = np.zeros((n_mels, n_fft // 2 + 1), dtype=np.float32)
    for m in range(1, n_mels + 1):
        left, center, right = int(bins[m - 1]), int(bins[m]), int(bins[m + 1])
        if center > left:
            for k in range(left, center):
                fbank[m - 1, k] = (k - left) / float(center - left)
        if right > center:
            for k in range(center, right):
                fbank[m - 1, k] = (right - k) / float(right - center)

    mel = np.maximum(power @ fbank.T, 1e-10)
    feats = np.log(mel).astype(np.float32)
    feats -= feats.mean(axis=0, keepdims=True)
    out: NDArray[np.float32] = np.asarray(feats[None, :, :], dtype=np.float32)
    return out


class SpeakerVerifier:
    """CPU CAM++ speaker embedding verifier distinguishing user voice from music & others."""

    def __init__(
        self,
        *,
        model_dir: Path | None = None,
        voiceprint_path: Path | None = None,
    ) -> None:
        self._model_dir = model_dir or default_speaker_cache_dir()
        self._voiceprint_path = voiceprint_path or default_voiceprint_path()
        self._lock = threading.Lock()
        self._session: rt.InferenceSession | None = None
        self._input_name = "x"
        self._centroid: NDArray[np.float32] | None = None
        self._sample_count = 0
        self._load_voiceprint()

    @property
    def is_enrolled(self) -> bool:
        with self._lock:
            return self._centroid is not None and self._sample_count > 0

    @property
    def sample_count(self) -> int:
        with self._lock:
            return self._sample_count

    def _load_voiceprint(self) -> None:
        if not self._voiceprint_path.exists():
            return
        with contextlib.suppress(Exception):
            data = np.load(self._voiceprint_path)
            version = int(data["format_version"]) if "format_version" in data else 1
            sample_cnt = int(data["sample_count"])
            # Reset pre-v3 profiles so earlier single-sample or low-conf enrollments heal cleanly.
            if version < 3:
                return
            vec = np.asarray(data["centroid"], dtype=np.float32).reshape(-1)
            norm = float(np.linalg.norm(vec))
            if vec.size >= 64 and norm > 0.0:
                self._centroid = (vec / norm).astype(np.float32)
                self._sample_count = sample_cnt

    def _save_voiceprint(self) -> None:
        if self._centroid is None:
            return
        with contextlib.suppress(OSError):
            self._voiceprint_path.parent.mkdir(parents=True, exist_ok=True)
            np.savez_compressed(
                self._voiceprint_path,
                centroid=self._centroid,
                sample_count=np.array(self._sample_count, dtype=np.int32),
                format_version=np.array(3, dtype=np.int32),
            )

    def ensure_loaded(self) -> None:
        """Load the CAM++ CPU ONNX model (~28 MB), downloading once over IPv4 if missing."""
        if self._session is not None:
            return
        with self._lock:
            if self._session is not None:
                return
            self._model_dir.mkdir(parents=True, exist_ok=True)
            model_path = self._model_dir / _CAMPPLUS_FILENAME
            if not model_path.exists():
                tmp = model_path.with_suffix(".part")
                transport = httpx.HTTPTransport(local_address="0.0.0.0")
                try:
                    with (
                        httpx.Client(
                            transport=transport, follow_redirects=True, timeout=120.0
                        ) as client,
                        client.stream("GET", _CAMPPLUS_URL) as r,
                    ):
                        r.raise_for_status()
                        with tmp.open("wb") as handle:
                            for chunk in r.iter_bytes(262144):
                                handle.write(chunk)
                    tmp.replace(model_path)
                except Exception:
                    if tmp.exists():
                        tmp.unlink(missing_ok=True)
                    raise
            opts = rt.SessionOptions()
            opts.intra_op_num_threads = 2
            opts.inter_op_num_threads = 1
            sess = rt.InferenceSession(
                str(model_path),
                sess_options=opts,
                providers=["CPUExecutionProvider"],
            )
            self._input_name = sess.get_inputs()[0].name
            self._session = sess

    def compute_embedding(
        self, pcm_f32: NDArray[np.float32], sample_rate: int = 16000
    ) -> NDArray[np.float32] | None:
        """Return an L2-normalized speaker embedding on CPU, or None on empty/short input."""
        arr = np.asarray(pcm_f32, dtype=np.float32).reshape(-1)
        if arr.size < int(sample_rate * 0.25):
            return None
        try:
            self.ensure_loaded()
        except Exception:
            return None
        assert self._session is not None
        feats = extract_kaldi_fbank(arr, sample_rate=sample_rate)
        out = self._session.run(None, {self._input_name: feats})[0][0]
        vec = np.asarray(out, dtype=np.float32).reshape(-1)
        norm = float(np.linalg.norm(vec))
        if norm <= 1e-9:
            return None
        return (vec / norm).astype(np.float32)

    def enroll(self, pcm_f32: NDArray[np.float32], sample_rate: int = 16000) -> bool:
        """Update the user's running L2 voiceprint centroid from clean spoken speech."""
        emb = self.compute_embedding(pcm_f32, sample_rate=sample_rate)
        if emb is None:
            return False
        with self._lock:
            if self._centroid is None or self._sample_count <= 0:
                self._centroid = emb
                self._sample_count = 1
            else:
                # Cap running weight so voiceprint adapts steadily without losing stability.
                weight = float(min(self._sample_count, 8))
                merged = self._centroid * weight + emb
                norm = float(np.linalg.norm(merged))
                if norm > 1e-9:
                    self._centroid = (merged / norm).astype(np.float32)
                self._sample_count += 1
            self._save_voiceprint()
        return True

    def reset(self) -> None:
        """Erase the saved voiceprint so Fifi can re-learn the user's voice fresh."""
        with self._lock:
            self._centroid = None
            self._sample_count = 0
            with contextlib.suppress(OSError):
                self._voiceprint_path.unlink(missing_ok=True)

    def verify(
        self,
        pcm_f32: NDArray[np.float32],
        *,
        sample_rate: int = 16000,
        min_similarity: float = 0.45,
    ) -> tuple[bool, float]:
        """Return (is_enrolled_user, cosine_similarity); passes safely if un-enrolled."""
        with self._lock:
            centroid = None if self._centroid is None else self._centroid.copy()
        if centroid is None:
            return True, 1.0
        emb = self.compute_embedding(pcm_f32, sample_rate=sample_rate)
        if emb is None:
            return True, 1.0
        sim = float(np.dot(emb, centroid))
        dur = pcm_f32.size / float(max(1, sample_rate))
        effective_thresh = min_similarity - 0.08 if dur < 0.55 else min_similarity
        return sim >= max(0.25, effective_thresh), sim
