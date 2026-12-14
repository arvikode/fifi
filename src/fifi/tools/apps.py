"""Windows desktop application resolver, launcher, and guarded process closer."""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from fifi.tools.screen import focus_window_by_name

_APP_ALIASES: dict[str, tuple[str, ...]] = {
    "chrome": ("chrome.exe", "chrome"),
    "google chrome": ("chrome.exe", "chrome"),
    "browser": ("chrome.exe", "msedge.exe"),
    "edge": ("msedge.exe", "msedge"),
    "microsoft edge": ("msedge.exe", "msedge"),
    "notepad": ("notepad.exe", "notepad"),
    "calculator": ("calc.exe", "calc"),
    "calc": ("calc.exe", "calc"),
    "explorer": ("explorer.exe", "explorer"),
    "file explorer": ("explorer.exe", "explorer"),
    "files": ("explorer.exe", "explorer"),
    "terminal": ("wt.exe", "powershell.exe", "cmd.exe"),
    "cmd": ("cmd.exe", "cmd"),
    "command prompt": ("cmd.exe", "cmd"),
    "powershell": ("powershell.exe", "powershell"),
    "vscode": ("Code.exe", "code"),
    "vs code": ("Code.exe", "code"),
    "visual studio code": ("Code.exe", "code"),
    "paint": ("mspaint.exe", "mspaint"),
    "mspaint": ("mspaint.exe", "mspaint"),
    "ms paint": ("mspaint.exe", "mspaint"),
    "windows paint": ("mspaint.exe", "mspaint"),
    "task manager": ("taskmgr.exe", "taskmgr"),
    "taskmgr": ("taskmgr.exe", "taskmgr"),
    "anti gravity": ("Antigravity.exe", "antigravity"),
    "antigravity": ("Antigravity.exe", "antigravity"),
}

_URI_ALIASES: dict[str, str] = {
    "settings": "ms-settings:",
    "windows settings": "ms-settings:",
}

_STORE_QUERY_ALIASES: dict[str, str] = {
    "mspaint": "paint",
    "ms paint": "paint",
    "calc": "calculator",
    "terminal": "windows terminal",
}


def _lookup_app_path_registry(exe_name: str) -> str | None:
    if sys.platform != "win32":
        return None
    import winreg

    subkey = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, subkey) as key:
                val, _ = winreg.QueryValueEx(key, "")
                if isinstance(val, str) and val.strip():
                    candidate = val.strip().strip('"')
                    if Path(candidate).exists():
                        return candidate
        except OSError:
            continue
    return None


def _lookup_start_menu_shortcut(query: str) -> Path | None:
    if sys.platform != "win32":
        return None
    needle = query.strip().lower()
    if not needle:
        return None
    roots = [
        Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData"))
        / "Microsoft"
        / "Windows"
        / "Start Menu"
        / "Programs",
        Path(os.environ.get("APPDATA", ""))
        / "Microsoft"
        / "Windows"
        / "Start Menu"
        / "Programs",
    ]
    for root in roots:
        with contextlib.suppress(OSError):
            if not root.exists():
                continue
            for lnk in root.rglob("*.lnk"):
                if needle in lnk.stem.lower():
                    return lnk
    return None


def _lookup_start_apps(query: str) -> tuple[str, str] | None:
    """Resolve installed Store/UWP or Start Menu apps via `Get-StartApps` on Windows."""
    if sys.platform != "win32":
        return None
    needle = " ".join(re.findall(r"[a-z0-9]+", query.lower())).strip()
    if len(needle) < 2:
        return None
    try:
        import json as _json

        ps = (
            "Get-StartApps | Select-Object Name,AppID | ConvertTo-Json -Compress"
        )
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True,
            text=True,
            timeout=3.5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
        raw = (res.stdout or "").strip()
        if not raw:
            return None
        rows = _json.loads(raw)
        if isinstance(rows, dict):
            rows = [rows]
        if not isinstance(rows, list):
            return None
        best: tuple[int, str, str] | None = None
        for row in rows:
            if not isinstance(row, dict):
                continue
            name = str(row.get("Name") or "").strip()
            app_id = str(row.get("AppID") or "").strip()
            if not name or not app_id:
                continue
            low = name.lower()
            if low == needle:
                score = 0
            elif low.startswith(needle + " ") or needle in low.split():
                score = 1
            elif needle in low:
                score = 2
            else:
                continue
            if best is None or (score, len(name)) < (best[0], len(best[1])):
                best = (score, name, rf"shell:AppsFolder\{app_id}")
        if best is not None:
            return best[1], best[2]
    except Exception:
        return None
    return None


def resolve_app_target(
    app_name: str, *, include_store_apps: bool = False
) -> tuple[str, str] | None:
    """Resolve a spoken Windows app name into `(display_name, launch_target)`."""
    cleaned = " ".join(app_name.strip().lower().split())
    if not cleaned:
        return None

    if cleaned in _URI_ALIASES:
        return (cleaned.title(), _URI_ALIASES[cleaned])

    candidates = _APP_ALIASES.get(cleaned, (f"{cleaned}.exe", cleaned))
    friendly = "Calculator" if cleaned in {"calculator", "calc"} else None
    for candidate in candidates:
        reg_path = _lookup_app_path_registry(candidate)
        if reg_path:
            return (friendly or Path(reg_path).stem.title(), reg_path)
        which_path = shutil.which(candidate)
        if which_path:
            return (friendly or Path(which_path).stem.title(), which_path)

    shortcut = _lookup_start_menu_shortcut(cleaned)
    if shortcut is not None:
        return (shortcut.stem, str(shortcut))
    if include_store_apps:
        return _lookup_start_apps(_STORE_QUERY_ALIASES.get(cleaned, cleaned))
    return None


def open_desktop_app(app_name: str, *, reuse_existing: bool = True) -> str:
    """Focus an already-open app window if present, or launch cleanly on Windows."""
    cleaned = " ".join(app_name.strip().lower().split())
    friendly_label = "Calculator" if cleaned in {"calculator", "calc"} else app_name.strip()
    if reuse_existing and sys.platform == "win32":
        from fifi.tools.desktop_harness import focus_window_reliable

        hint = "calculator" if cleaned in {"calculator", "calc"} else cleaned
        existing_hwnd = focus_window_reliable(hint) or focus_window_reliable(app_name)
        if existing_hwnd:
            return f"Switched to your open {friendly_label} window."

    resolved = resolve_app_target(app_name, include_store_apps=True)
    if resolved is None:
        return (
            f"I couldn't find '{app_name}' installed on this computer. "
            "If it is a web service or online tool, I can open it in Chrome instead."
        )

    display_name, target = resolved
    if sys.platform != "win32":
        return f"Opening {display_name} is supported on Windows desktop only."

    try:
        proc: subprocess.Popen[bytes] | None = None
        if target.endswith(".lnk") or target.endswith(":") or target.startswith("shell:"):
            os.startfile(target)
        else:
            detached = getattr(subprocess, "DETACHED_PROCESS", 0)
            new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            try:
                proc = subprocess.Popen(
                    [target],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                    creationflags=detached | new_group,
                )
            except OSError:
                try:
                    os.startfile(target)
                except OSError:
                    store = _lookup_start_apps(_STORE_QUERY_ALIASES.get(cleaned, cleaned))
                    if store is None:
                        raise
                    display_name, store_target = store
                    os.startfile(store_target)

        # Verify the launched app creates/focuses a visible window instead of claiming blindly.
        hint = "calculator" if "calc" in display_name.lower() else display_name.lower()
        hwnd = 0
        for _ in range(12):
            hwnd = focus_window_by_name(hint) or focus_window_by_name(app_name)
            if hwnd:
                break
            if proc is not None and proc.poll() not in (None, 0):
                return f"I tried to open {display_name}, but it exited immediately."
            time.sleep(0.15)
        if hwnd:
            return f"Opened {display_name}."
        return (
            f"Started {display_name}, though its window isn't visible yet — "
            "please check your taskbar."
        )
    except Exception as exc:
        return f"I couldn't open {display_name}: {exc}"


def _is_exe_running(exe: str, creationflags: int) -> bool:
    """Return True if at least one process matching `exe` is currently running."""
    try:
        chk = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {exe}", "/NH"],
            capture_output=True,
            text=True,
            timeout=1.5,
            creationflags=creationflags,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    return exe.lower() in (chk.stdout or "").lower()


def close_desktop_app(app_name: str, *, force: bool = False) -> str:
    """Close a desktop app gracefully; keep unsaved-change prompts open unless `force=True`."""
    cleaned = " ".join(app_name.strip().lower().split())
    close_overrides: dict[str, tuple[str, ...]] = {
        "calculator": ("CalculatorApp.exe", "calc.exe"),
        "calc": ("CalculatorApp.exe", "calc.exe"),
    }
    exes: tuple[str, ...]
    if cleaned in close_overrides:
        exes = close_overrides[cleaned]
    else:
        candidates = _APP_ALIASES.get(cleaned, (f"{cleaned}.exe",))
        exes = (next((c for c in candidates if c.lower().endswith(".exe")), f"{cleaned}.exe"),)
    if sys.platform != "win32":
        return f"Closing {app_name} is supported on Windows desktop only."

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    force_safe_deny = {"vscode", "vs code", "visual studio code"}
    for exe in exes:
        try:
            if not _is_exe_running(exe, creationflags):
                continue
            subprocess.run(
                ["taskkill", "/IM", exe],
                capture_output=True,
                text=True,
                timeout=3.5,
                creationflags=creationflags,
                check=False,
            )
            time.sleep(0.35)
            if not _is_exe_running(exe, creationflags):
                return f"Closed {app_name}."
            if force and cleaned not in force_safe_deny:
                subprocess.run(
                    ["taskkill", "/IM", exe, "/F"],
                    capture_output=True,
                    text=True,
                    timeout=3.5,
                    creationflags=creationflags,
                    check=False,
                )
                time.sleep(0.2)
                if not _is_exe_running(exe, creationflags):
                    return f"Closed {app_name}."
            with contextlib.suppress(Exception):
                from fifi.tools.desktop_harness import focus_window_reliable

                focus_window_reliable(app_name)
            return (
                f"{app_name} is still open — it may be prompting to save unsaved changes "
                "or confirm closing. Ask the user whether to save, discard, or cancel before "
                "forcing close."
            )
        except (subprocess.TimeoutExpired, OSError):
            continue
    with contextlib.suppress(Exception):
        from fifi.tools.desktop_harness import (
            close_window_by_hwnd,
            focus_window_reliable,
            list_matching_windows,
        )

        hint = "calculator" if cleaned in {"calculator", "calc"} else app_name
        matches = list_matching_windows(hint) or (
            list_matching_windows(cleaned) if cleaned and cleaned != hint else []
        )
        if matches:
            for hwnd, _title, _proc in matches:
                close_window_by_hwnd(hwnd)
            time.sleep(0.25)
            remaining = list_matching_windows(hint)
            if not remaining:
                return f"Closed {app_name}."
            if force and cleaned not in force_safe_deny:
                killed_any = False
                for _hwnd, _t, proc_name in remaining:
                    if proc_name.lower().endswith(".exe"):
                        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                            subprocess.run(
                                ["taskkill", "/IM", proc_name, "/F"],
                                capture_output=True,
                                text=True,
                                timeout=2.5,
                                creationflags=creationflags,
                                check=False,
                            )
                            killed_any = True
                if killed_any:
                    time.sleep(0.2)
                    if not list_matching_windows(hint):
                        return f"Closed {app_name}."
            focus_window_reliable(hint)
            return (
                f"{app_name} is still open — it may be prompting to save unsaved changes "
                "or confirm closing. Ask the user whether to save, discard, or cancel before "
                "forcing close."
            )
    return f"{app_name} doesn't appear to be open right now."
