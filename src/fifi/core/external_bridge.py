"""File/event IPC bridge allowing an external agent (e.g., Antigravity MCP) to plan Fifi tasks.

When `PLANNER_PROVIDER=external` is configured, `fifi run` continues running Gemini 4 Live
for continuous voice I/O, 1 FPS screen observation, and 1-step reflexes while forwarding
multi-step `start_task` / `resume_task` / `nudge_task` / `cancel_task` events through atomic
JSON files under `%LOCALAPPDATA%\\fifi\\cache\\external_bridge\\`.
"""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.wintypes as wintypes
import json
import os
import sys
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fifi.core.planner_trace import PlannerActionTrace, PlannerTraceEvent, PlannerTraceSink
from fifi.core.task_loop import PlannerDecision, StepEvidence, TaskState

_TERMINAL_REPLY_STATUSES: frozenset[str] = frozenset({"done", "failed", "cancelled"})
_USER_WAIT_STATUSES: frozenset[str] = frozenset({"needs_user", "ask_user"})
_FILE_NOTIFY_CHANGE_FILE_NAME = 0x00000001
_FILE_NOTIFY_CHANGE_LAST_WRITE = 0x00000010
_INVALID_HANDLE = ctypes.c_void_p(-1).value
_WAIT_OBJECT_0 = 0x00000000


def external_bridge_dir(base_dir: Path | None = None) -> Path:
    """Return the bridge directory under `%LOCALAPPDATA%\\fifi\\cache\\external_bridge`."""
    if base_dir is not None:
        target = base_dir
    else:
        local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        target = local_app / "fifi" / "cache" / "external_bridge"
    target.mkdir(parents=True, exist_ok=True)
    return target


def _request_path(bridge_dir: Path) -> Path:
    return bridge_dir / "request.json"


def _reply_path(bridge_dir: Path) -> Path:
    return bridge_dir / "reply.json"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    text = json.dumps(payload, ensure_ascii=True, indent=2)
    try:
        tmp.write_text(text, encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        if tmp.exists():
            with contextlib.suppress(OSError):
                tmp.unlink()


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    for attempt in range(3):
        try:
            raw = path.read_text(encoding="utf-8")
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else None
        except (OSError, json.JSONDecodeError):
            if attempt == 2:
                return None
            time.sleep(0.01)
    return None


def _open_win32_dir_watch(bridge_dir: Path) -> Any:
    if sys.platform != "win32":
        return None
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.FindFirstChangeNotificationW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.BOOL,
            wintypes.DWORD,
        ]
        kernel32.FindFirstChangeNotificationW.restype = wintypes.HANDLE
        handle = kernel32.FindFirstChangeNotificationW(
            str(bridge_dir),
            False,
            _FILE_NOTIFY_CHANGE_FILE_NAME | _FILE_NOTIFY_CHANGE_LAST_WRITE,
        )
        if handle in (None, 0, _INVALID_HANDLE):
            return None
        return handle
    except Exception:
        return None


def _close_win32_dir_watch(handle: Any) -> None:
    if sys.platform != "win32" or handle in (None, 0, _INVALID_HANDLE):
        return
    with contextlib.suppress(Exception):
        kernel32 = ctypes.windll.kernel32
        kernel32.FindCloseChangeNotification.argtypes = [wintypes.HANDLE]
        kernel32.FindCloseChangeNotification.restype = wintypes.BOOL
        kernel32.FindCloseChangeNotification(handle)


def _create_win32_event() -> Any:
    if sys.platform != "win32":
        return None
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateEventW.argtypes = [
            ctypes.c_void_p,
            wintypes.BOOL,
            wintypes.BOOL,
            wintypes.LPCWSTR,
        ]
        kernel32.CreateEventW.restype = wintypes.HANDLE
        handle = kernel32.CreateEventW(None, True, False, None)
        if handle in (None, 0, _INVALID_HANDLE):
            return None
        return handle
    except Exception:
        return None


def _signal_win32_event(handle: Any) -> None:
    if sys.platform != "win32" or handle in (None, 0, _INVALID_HANDLE):
        return
    with contextlib.suppress(Exception):
        kernel32 = ctypes.windll.kernel32
        kernel32.SetEvent.argtypes = [wintypes.HANDLE]
        kernel32.SetEvent.restype = wintypes.BOOL
        kernel32.SetEvent(handle)


def _reset_win32_event(handle: Any) -> None:
    if sys.platform != "win32" or handle in (None, 0, _INVALID_HANDLE):
        return
    with contextlib.suppress(Exception):
        kernel32 = ctypes.windll.kernel32
        kernel32.ResetEvent.argtypes = [wintypes.HANDLE]
        kernel32.ResetEvent.restype = wintypes.BOOL
        kernel32.ResetEvent(handle)


def _close_win32_handle(handle: Any) -> None:
    if sys.platform != "win32" or handle in (None, 0, _INVALID_HANDLE):
        return
    with contextlib.suppress(Exception):
        kernel32 = ctypes.windll.kernel32
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle(handle)


def _wait_win32_handles(
    dir_handle: Any,
    wake_handle: Any,
    timeout_sec: float,
) -> None:
    """Block efficiently inside the Windows kernel until directory write or wake event."""
    wait_ms = max(20, min(1000, int(timeout_sec * 1000)))
    kernel32 = ctypes.windll.kernel32
    handles = [h for h in (dir_handle, wake_handle) if h not in (None, 0, _INVALID_HANDLE)]
    if not handles:
        time.sleep(min(0.2, timeout_sec))
        return
    arr_type = wintypes.HANDLE * len(handles)
    arr = arr_type(*handles)
    kernel32.WaitForMultipleObjects.argtypes = [
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.BOOL,
        wintypes.DWORD,
    ]
    kernel32.WaitForMultipleObjects.restype = wintypes.DWORD
    res = int(kernel32.WaitForMultipleObjects(len(handles), arr, False, wait_ms))
    if dir_handle in handles and res == _WAIT_OBJECT_0 + handles.index(dir_handle):
        kernel32.FindNextChangeNotification.argtypes = [wintypes.HANDLE]
        kernel32.FindNextChangeNotification.restype = wintypes.BOOL
        kernel32.FindNextChangeNotification(dir_handle)
    if wake_handle in handles and res == _WAIT_OBJECT_0 + handles.index(wake_handle):
        _reset_win32_event(wake_handle)


def _request_is_pending(
    req: dict[str, Any] | None,
    rep: dict[str, Any] | None,
) -> bool:
    """Return True when `request.json` has not yet been handled terminally."""
    if not req or not req.get("goal"):
        return False
    if bool(req.get("cancelled")):
        return False
    req_seq = int(req.get("seq") or 0)
    if req_seq <= 0:
        return False
    if not rep:
        return True
    rep_seq = int(rep.get("seq") or 0)
    if rep_seq < req_seq:
        return True
    if rep_seq == req_seq:
        req_sid = str(req.get("session_id") or "")
        rep_sid = str(rep.get("session_id") or "")
        if req_sid and rep_sid and req_sid != rep_sid:
            return True
        status = str(rep.get("status") or "").strip().lower()
        return status not in (_TERMINAL_REPLY_STATUSES | _USER_WAIT_STATUSES)
    return False


def clear_external_bridge(bridge_dir: Path | None = None) -> None:
    """Remove any prior external planner request/reply state cleanly."""
    root = external_bridge_dir(bridge_dir)
    for path in (_request_path(root), _reply_path(root)):
        if path.exists():
            with contextlib.suppress(OSError):
                path.unlink()


def read_external_state(bridge_dir: Path | None = None) -> dict[str, Any]:
    """Return a combined snapshot of the current external planner request and reply."""
    root = external_bridge_dir(bridge_dir)
    req = _read_json_dict(_request_path(root))
    rep = _read_json_dict(_reply_path(root))
    return {
        "bridge_dir": str(root),
        "pending": _request_is_pending(req, rep),
        "request": req,
        "reply": rep,
    }


def wait_for_external_request(
    *,
    after_seq: int | None = None,
    timeout: float = 600.0,
    bridge_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Block until a pending external planner task (or newer seq) arrives."""
    root = external_bridge_dir(bridge_dir)
    req_file = _request_path(root)
    rep_file = _reply_path(root)
    deadline = time.monotonic() + max(0.05, float(timeout))
    dir_handle = _open_win32_dir_watch(root)
    try:
        while True:
            req = _read_json_dict(req_file)
            rep = _read_json_dict(rep_file)
            if req is not None:
                req_seq = int(req.get("seq") or 0)
                if after_seq is not None:
                    if req_seq > int(after_seq) and _request_is_pending(req, rep):
                        return req
                elif _request_is_pending(req, rep):
                    return req
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return None
            if dir_handle is not None:
                _wait_win32_handles(dir_handle, None, min(remaining, 1.0))
            else:
                time.sleep(min(0.15, remaining))
    finally:
        _close_win32_dir_watch(dir_handle)


def send_external_reply(
    *,
    status: str,
    summary: str = "",
    seq: int | None = None,
    question: str = "",
    options: tuple[str, ...] | list[str] = (),
    bridge_dir: Path | None = None,
) -> dict[str, Any]:
    """Write a progress or terminal external planner decision and return latest request state."""
    root = external_bridge_dir(bridge_dir)
    req = _read_json_dict(_request_path(root)) or {}
    existing_rep = _read_json_dict(_reply_path(root)) or {}
    resolved_seq = int(seq if seq is not None else (req.get("seq") or 1))
    next_update_seq = int(existing_rep.get("update_seq") or 0) + 1
    clean_status = status.strip().lower()
    if clean_status == "ask_user":
        clean_status = "needs_user"
    valid = {"progress", "done", "needs_user", "failed", "cancelled"}
    if clean_status not in valid:
        raise ValueError(f"Unsupported reply status {status!r}; expected one of {sorted(valid)}.")
    clean_options = [str(opt).strip() for opt in options if str(opt).strip()]
    payload: dict[str, Any] = {
        "seq": resolved_seq,
        "update_seq": next_update_seq,
        "session_id": str(req.get("session_id") or ""),
        "task_id": str(req.get("task_id") or ""),
        "status": clean_status,
        "summary": summary.strip(),
        "question": question.strip(),
        "options": clean_options,
        "ts": time.time(),
    }
    _atomic_write_json(_reply_path(root), payload)
    latest_req = _read_json_dict(_request_path(root)) or req
    return {
        "ok": True,
        "seq": resolved_seq,
        "update_seq": next_update_seq,
        "status": clean_status,
        "nudges": list(latest_req.get("nudges") or []),
        "cancelled": bool(latest_req.get("cancelled")),
    }


class ExternalBridgePlanner:
    """`TaskLoop` planner adapter delegating planning & execution to an external MCP agent."""

    def __init__(
        self,
        *,
        bridge_dir: Path | None = None,
        context_fn: Callable[[str], str] | None = None,
        cancel_poll_fn: Callable[[], bool] | None = None,
        session_id: str | None = None,
        model_label: str = "antigravity",
    ) -> None:
        self._dir = external_bridge_dir(bridge_dir)
        self._context_fn = context_fn
        self._cancel_poll_fn = cancel_poll_fn
        self._session_id = session_id or uuid.uuid4().hex[:12]
        self._model_label = model_label.strip() or "antigravity"
        self._lock = threading.Lock()
        self._wake_evt = threading.Event()
        self._wake_handle = _create_win32_event()
        self._task_id = "task-1"
        self._turn_index = 1
        self._on_trace: PlannerTraceSink | None = None
        self._cancelled = False
        self._nudges: list[str] = []
        self._active_seq = 0

    def set_trace_context(
        self,
        task_id: str,
        turn_index: int,
        on_trace: PlannerTraceSink | None = None,
    ) -> None:
        """Bind task metadata and optional trace sink from `TaskLoop`."""
        with self._lock:
            self._task_id = task_id
            self._turn_index = turn_index
            self._on_trace = on_trace

    def notify_nudge(self, feedback: str) -> None:
        """Forward live observer `nudge_task` feedback immediately into `request.json`."""
        cleaned = " ".join(str(feedback or "").split()).strip()
        if not cleaned:
            return
        with self._lock:
            if not self._nudges or self._nudges[-1] != cleaned:
                self._nudges.append(cleaned)
            req_path = _request_path(self._dir)
            req = _read_json_dict(req_path)
            if req is not None and int(req.get("seq") or 0) == self._active_seq:
                nudges = list(req.get("nudges") or [])
                if not nudges or nudges[-1] != cleaned:
                    nudges.append(cleaned)
                req["nudges"] = nudges
                req["phase"] = "nudge"
                req["ts"] = time.time()
                _atomic_write_json(req_path, req)
        self._signal_wake()

    def notify_cancel(self) -> None:
        """Abort waiting cleanly and mark `request.json` as cancelled."""
        with self._lock:
            self._cancelled = True
            req_path = _request_path(self._dir)
            req = _read_json_dict(req_path)
            if req is not None and int(req.get("seq") or 0) == self._active_seq:
                req["cancelled"] = True
                req["phase"] = "cancelled"
                req["ts"] = time.time()
                _atomic_write_json(req_path, req)
        self._signal_wake()

    def close(self) -> None:
        """Release any Win32 kernel event handle held by this planner."""
        _close_win32_handle(self._wake_handle)
        self._wake_handle = None

    def _signal_wake(self) -> None:
        self._wake_evt.set()
        _signal_win32_event(self._wake_handle)

    def _emit_trace(self, event: PlannerTraceEvent) -> None:
        sink = self._on_trace
        if sink is None:
            return
        with contextlib.suppress(Exception):
            sink(event)

    def _next_seq_unlocked(self) -> int:
        req = _read_json_dict(_request_path(self._dir)) or {}
        rep = _read_json_dict(_reply_path(self._dir)) or {}
        highest = max(
            self._active_seq,
            int(req.get("seq") or 0),
            int(rep.get("seq") or 0),
        )
        return highest + 1

    def decide(
        self,
        goal: str,
        evidence: list[StepEvidence],
        user_answer: str | None,
    ) -> PlannerDecision:
        """Publish `request.json` for the external planner and wait cleanly for its reply."""
        del evidence
        context = ""
        if self._context_fn is not None:
            with contextlib.suppress(Exception):
                context = self._context_fn(goal)

        with self._lock:
            if self._wake_handle is None:
                self._wake_handle = _create_win32_event()
            seq = self._next_seq_unlocked()
            self._active_seq = seq
            self._cancelled = False
            self._wake_evt.clear()
            _reset_win32_event(self._wake_handle)
            existing_rep = _read_json_dict(_reply_path(self._dir)) or {}
            seen_update_seq = int(existing_rep.get("update_seq") or 0)
            initial_nudges = list(self._nudges)
            self._nudges.clear()
            req_payload: dict[str, Any] = {
                "seq": seq,
                "session_id": self._session_id,
                "task_id": self._task_id,
                "turn_index": self._turn_index,
                "phase": "resumed" if user_answer else "started",
                "goal": goal,
                "user_answer": user_answer,
                "nudges": initial_nudges,
                "cancelled": False,
                "context": context,
                "ts": time.time(),
            }
            _atomic_write_json(_request_path(self._dir), req_payload)

        self._emit_trace(
            PlannerTraceEvent(
                task_id=self._task_id,
                turn_index=self._turn_index,
                phase="sending",
                goal=goal,
                user_answer=user_answer,
                sent_summary=(
                    f"External planner ({self._model_label}) seq={seq}: {goal[:140]}"
                ),
                task_state=TaskState.PLANNING.value,
            )
        )

        rep_file = _reply_path(self._dir)
        dir_handle = _open_win32_dir_watch(self._dir)
        try:
            while True:
                if self._cancelled or (
                    self._cancel_poll_fn is not None and self._cancel_poll_fn()
                ):
                    self.notify_cancel()
                    return PlannerDecision("cancelled", summary="Cancelled.")

                rep = _read_json_dict(rep_file)
                if rep is not None and int(rep.get("seq") or 0) == seq:
                    rep_sid = str(rep.get("session_id") or "")
                    update_seq = int(rep.get("update_seq") or 0)
                    if (not rep_sid or rep_sid == self._session_id) and (
                        update_seq > seen_update_seq
                    ):
                        seen_update_seq = update_seq
                        status = str(rep.get("status") or "").strip().lower()
                        summary = str(rep.get("summary") or "").strip()
                        question = str(rep.get("question") or "").strip()
                        raw_opts = rep.get("options") or ()
                        opts = tuple(str(o).strip() for o in raw_opts if str(o).strip())
                        if status == "progress":
                            if summary:
                                self._emit_trace(
                                    PlannerTraceEvent(
                                        task_id=self._task_id,
                                        turn_index=self._turn_index,
                                        phase="action_finished",
                                        goal=goal,
                                        received_short=summary[:160],
                                        received_raw=summary,
                                        actions=(
                                            PlannerActionTrace(
                                                tool="external",
                                                args={},
                                                status="ok",
                                                ok=True,
                                                output=summary,
                                            ),
                                        ),
                                        task_state=TaskState.PLANNING.value,
                                    )
                                )
                        elif status == "done":
                            return PlannerDecision("done", summary=summary or "Task complete.")
                        elif status in _USER_WAIT_STATUSES:
                            return PlannerDecision(
                                "needs_user",
                                summary=summary or question,
                                question=question or summary or "How should I proceed?",
                                options=opts,
                            )
                        elif status == "failed":
                            return PlannerDecision(
                                "failed", summary=summary or "External planner reported failure."
                            )
                        elif status == "cancelled":
                            return PlannerDecision("cancelled", summary=summary or "Cancelled.")

                if dir_handle is not None:
                    _wait_win32_handles(dir_handle, self._wake_handle, 0.5)
                else:
                    self._wake_evt.wait(timeout=0.15)
                    self._wake_evt.clear()
        finally:
            _close_win32_dir_watch(dir_handle)
            _close_win32_handle(self._wake_handle)
            self._wake_handle = None
