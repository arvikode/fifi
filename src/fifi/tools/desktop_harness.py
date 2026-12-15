"""Windows desktop UIA harness built on `uiautomation`, `touchpoint`, and `pywin32`."""

from __future__ import annotations

import contextlib
import ctypes
import math
import re
import sys
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

_BUTTON_ALIASES: dict[str, tuple[str, ...]] = {
    "0": ("num0Button", "zero", "0"),
    "1": ("num1Button", "one", "1"),
    "2": ("num2Button", "two", "2"),
    "3": ("num3Button", "three", "3"),
    "4": ("num4Button", "four", "4"),
    "5": ("num5Button", "five", "5"),
    "6": ("num6Button", "six", "6"),
    "7": ("num7Button", "seven", "7"),
    "8": ("num8Button", "eight", "8"),
    "9": ("num9Button", "nine", "9"),
    "zero": ("num0Button", "zero", "0"),
    "one": ("num1Button", "one", "1"),
    "two": ("num2Button", "two", "2"),
    "three": ("num3Button", "three", "3"),
    "four": ("num4Button", "four", "4"),
    "five": ("num5Button", "five", "5"),
    "six": ("num6Button", "six", "6"),
    "seven": ("num7Button", "seven", "7"),
    "eight": ("num8Button", "eight", "8"),
    "nine": ("num9Button", "nine", "9"),
    "+": ("plusButton", "plus", "add"),
    "-": ("minusButton", "minus", "subtract"),
    "*": ("multiplyButton", "multiply", "multiply by"),
    "multiply": ("multiplyButton", "multiply", "multiply by"),
    "multiplication": ("multiplyButton", "multiply", "multiply by"),
    "times": ("multiplyButton", "multiply", "multiply by"),
    "x": ("multiplyButton", "multiply", "multiply by"),
    "/": ("divideButton", "divide", "divide by"),
    "divide": ("divideButton", "divide", "divide by"),
    "=": ("equalButton", "equals", "equal"),
    "equal": ("equalButton", "equals", "equal"),
    "equals": ("equalButton", "equals", "equal"),
    ".": ("decimalSeparatorButton", "decimal", "decimal separator"),
    "clear": ("clearButton", "clearEntryButton", "clear", "clear entry"),
    "sqrt": ("squareRootButton", "square root", "the 2nd root of x", "sqrt"),
    "square root": ("squareRootButton", "square root", "the 2nd root of x"),
    "square": ("xpower2Button", "square", "x squared"),
    "squared": ("xpower2Button", "square", "x squared"),
    "cube root": ("cubeRootButton", "cube root", "the 3rd root of x"),
    "percent": ("percentButton", "percent", "%"),
    "%": ("percentButton", "percent", "%"),
    "power": ("powerButton", "x raised to the exponent y"),
    "scientific": ("scientific", "scientific calculator", "open navigation"),
}

_CALC_BUTTON_SPECS: dict[str, tuple[str, tuple[str, ...]]] = {
    "0": ("num0Button", ("Zero", "0")),
    "1": ("num1Button", ("One", "1")),
    "2": ("num2Button", ("Two", "2")),
    "3": ("num3Button", ("Three", "3")),
    "4": ("num4Button", ("Four", "4")),
    "5": ("num5Button", ("Five", "5")),
    "6": ("num6Button", ("Six", "6")),
    "7": ("num7Button", ("Seven", "7")),
    "8": ("num8Button", ("Eight", "8")),
    "9": ("num9Button", ("Nine", "9")),
    ".": ("decimalSeparatorButton", ("Decimal", "Decimal separator", ".")),
    "+": ("plusButton", ("Plus", "Add", "+")),
    "-": ("minusButton", ("Minus", "Subtract", "-")),
    "*": ("multiplyButton", ("Multiply", "Multiply by", "*")),
    "/": ("divideButton", ("Divide", "Divide by", "/")),
    "=": ("equalButton", ("Equals", "Equal", "=")),
    "%": ("percentButton", ("Percent", "%")),
    "(": ("openParenthesisButton", ("Open parenthesis", "Left parenthesis", "(")),
    ")": ("closeParenthesisButton", ("Close parenthesis", "Right parenthesis", ")")),
    "^": ("powerButton", ("x raised to the exponent y", "Power", "^")),
    "!": ("factorialButton", ("Factorial", "n!", "!")),
    "sqrt": ("squareRootButton", ("Square root", "The 2nd root of x", "Square root of x")),
    "sq": ("xpower2Button", ("Square", "x²", "x squared")),
    "cbrt": ("cubeRootButton", ("Cube root", "The 3rd root of x")),
    "inv": ("invertButton", ("Reciprocal", "1/x")),
    "+/-": ("negateButton", ("Negate", "Positive negative", "+/-")),
    "pi": ("piButton", ("Pi", "π")),
    "sin": ("sinButton", ("Sine", "sin")),
    "cos": ("cosButton", ("Cosine", "cos")),
    "tan": ("tanButton", ("Tangent", "tan")),
    "log": ("logBase10Button", ("Log", "log")),
    "ln": ("logBaseEButton", ("Natural log", "ln")),
}

_SCIENTIFIC_ONLY_TOKENS: frozenset[str] = frozenset(
    {"(", ")", "^", "!", "cbrt", "pi", "sin", "cos", "tan", "log", "ln"}
)

_CALC_SENDKEY_FALLBACK: dict[str, str] = {
    "=": "{ENTER}",
    "sqrt": "@",
    "sq": "q",
    "inv": "r",
    "+/-": "{F9}",
    "^": "y",
    "pi": "p",
    "%": "%",
}

_WINDOW_TITLE_ALIASES: dict[str, str] = {
    "calc": "calculator",
    "browser": "chrome",
    "paint": "mspaint",
    "ms paint": "mspaint",
    "windows paint": "mspaint",
    "anti gravity": "antigravity",
    "vscode": "visual studio code",
    "vs code": "visual studio code",
    "edge": "msedge",
    "microsoft edge": "msedge",
    "google chrome": "chrome",
}

_PREFERRED_EXE_HINTS: dict[str, tuple[str, ...]] = {
    "notepad": ("notepad.exe",),
    "chrome": ("chrome.exe",),
    "msedge": ("msedge.exe",),
    "mspaint": ("mspaint.exe",),
    "antigravity": ("antigravity.exe",),
    "calculator": ("applicationframehost.exe", "calculatorapp.exe", "calc.exe"),
    "visual studio code": ("code.exe",),
}


def _eval_calc_ast(expr: str) -> float | None:
    """Safely evaluate validated arithmetic + Calculator unary/scientific functions."""
    import ast
    import operator

    bin_ops: dict[type[ast.operator], Callable[[float, float], float]] = {
        ast.Add: operator.add,
        ast.Sub: operator.sub,
        ast.Mult: operator.mul,
        ast.Div: lambda a, b: a / b if b != 0 else math.nan,
        ast.Pow: lambda a, b: float(a**b),
    }
    unary_ops: dict[type[ast.unaryop], Callable[[float], float]] = {
        ast.UAdd: operator.pos,
        ast.USub: operator.neg,
    }
    fn_ops: dict[str, Callable[[float], float]] = {
        "sqrt": math.sqrt,
        "sq": lambda x: x * x,
        "cbrt": math.cbrt,
        "inv": lambda x: 1.0 / x if x != 0 else math.nan,
        "neg": operator.neg,
        "log": math.log10,
        "ln": math.log,
        "sin": lambda d: math.sin(math.radians(d)),
        "cos": lambda d: math.cos(math.radians(d)),
        "tan": lambda d: math.tan(math.radians(d)),
    }

    def _visit(node: ast.AST) -> float:
        if isinstance(node, ast.Expression):
            return _visit(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return float(node.value)
        if isinstance(node, ast.Name) and node.id == "pi":
            return math.pi
        if isinstance(node, ast.UnaryOp) and type(node.op) in unary_ops:
            return unary_ops[type(node.op)](_visit(node.operand))
        if isinstance(node, ast.BinOp) and type(node.op) in bin_ops:
            return bin_ops[type(node.op)](_visit(node.left), _visit(node.right))
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in fn_ops
            and len(node.args) == 1
            and not node.keywords
        ):
            return fn_ops[node.func.id](_visit(node.args[0]))
        raise ValueError("Unsupported calc AST")

    try:
        tree = ast.parse(expr, mode="eval")
        val = _visit(tree)
        return val if math.isfinite(val) else None
    except Exception:
        return None


def is_calculator_continuation(key_sequence: str) -> bool:
    """Return True for incremental operations intended to run atop the live display value."""
    expr = key_sequence.strip().lower().replace("√", "sqrt")
    if not expr:
        return False
    core = expr.rstrip("=").strip()
    if not core:
        return False
    if core in {"sqrt", "cbrt", "sq", "inv", "%"}:
        return True
    if core[0] in {"+", "*", "/", "^", "%"}:
        return True
    if core[0] == "-":
        rest = core[1:].lstrip()
        return not any(op in rest for op in ("+", "-", "*", "/", "^"))
    return False


def compute_expected_math(
    key_sequence: str, *, base_value: str | None = None
) -> str | None:
    """Safely evaluate Calculator sequences (or continuations atop live `base_value`)."""
    expr = key_sequence.rstrip("=").strip().lower().replace("√", "sqrt")
    if not expr:
        return None
    if is_calculator_continuation(key_sequence):
        if base_value is None:
            return None
        clean_base = base_value.replace(",", "").strip()
        if not re.fullmatch(r"-?\d+(?:\.\d+)?", clean_base):
            return None
        if expr in {"sqrt", "cbrt", "sq", "inv"}:
            expr = f"{expr}({clean_base})"
        elif expr == "%":
            return None
        else:
            expr = f"({clean_base}){expr}"
    expr = re.sub(r"(\d+(?:\.\d+)?)%", r"(\1/100)", expr)
    expr = expr.replace("^", "**")
    if re.fullmatch(r"-?\d+(?:\.\d+)?", expr):
        return None
    val = _eval_calc_ast(expr)
    if val is None:
        return None
    if abs(val - round(val)) < 1e-7:
        return str(round(val))
    return f"{val:.6f}".rstrip("0").rstrip(".")


def tokenize_calculator_steps(key_sequence: str) -> list[str]:
    """Convert `'sqrt(4)'`, `'2^3='`, or `'5*5='` into Windows Calculator button tokens."""
    expr = key_sequence.strip().lower().replace("√", "sqrt")
    has_trailing_eq = expr.endswith("=")
    core = expr.rstrip("=").strip()
    if not core:
        return []

    raw_tokens = re.findall(
        r"\d+\.\d+|\d+|sqrt|cbrt|sin|cos|tan|log|ln|sq|inv|pi|[+\-*/^%()!]", core
    )
    if not raw_tokens:
        return []

    steps: list[str] = []
    idx = 0
    unary_postfix = {"sqrt", "cbrt", "sq", "inv"}
    while idx < len(raw_tokens):
        tok = raw_tokens[idx]
        if tok in unary_postfix:
            # Windows Calculator takes operand FIRST, then postfix unary button (e.g. '4' -> sqrt).
            if idx + 1 < len(raw_tokens) and raw_tokens[idx + 1] == "(":
                depth = 0
                end = idx + 1
                while end < len(raw_tokens):
                    if raw_tokens[end] == "(":
                        depth += 1
                    elif raw_tokens[end] == ")":
                        depth -= 1
                        if depth == 0:
                            break
                    end += 1
                inner = "".join(raw_tokens[idx + 2 : end])
                inner_steps = tokenize_calculator_steps(inner)
                if len(inner_steps) == 1 or all(s.isdigit() or s == "." for s in inner_steps):
                    steps.extend(inner_steps)
                else:
                    steps.extend(["(", *inner_steps, ")"])
                steps.append(tok)
                idx = end + 1
                continue
            if idx + 1 < len(raw_tokens) and re.fullmatch(r"\d+(?:\.\d+)?", raw_tokens[idx + 1]):
                steps.extend(list(raw_tokens[idx + 1]))
                steps.append(tok)
                idx += 2
                continue
        if re.fullmatch(r"\d+(?:\.\d+)?", tok):
            steps.extend(list(tok))
        elif tok in _CALC_BUTTON_SPECS:
            steps.append(tok)
        idx += 1

    has_binary = any(s in {"+", "-", "*", "/", "^"} for s in steps)
    if (has_trailing_eq or has_binary) and (not steps or steps[-1] != "="):
        steps.append("=")
    return steps


def _calc_results_match(shown: str, expected: str | None) -> bool:
    if expected is None:
        return True
    s_clean = shown.replace(",", "").strip()
    e_clean = expected.replace(",", "").strip()
    if s_clean == e_clean:
        return True
    try:
        return abs(float(s_clean) - float(e_clean)) <= 1e-4
    except ValueError:
        return False


def _ensure_touchpoint_configured() -> Any | None:
    """Load Touchpoint with slow PowerShell CDP scanning disabled (Playwright owns Chrome)."""
    if sys.platform != "win32":
        return None
    try:
        import touchpoint as tp

        tp.configure(cdp_discover=False, cdp_ports=None, fallback_input=True, max_elements=180)
        return tp
    except Exception:
        return None


def _is_window_cloaked(hwnd: int) -> bool:
    """Return True when a UWP/desktop window is cloaked/suspended on Windows 11."""
    if sys.platform != "win32" or not hwnd:
        return False
    with contextlib.suppress(Exception):
        cloaked = ctypes.c_int(0)
        dwmapi = ctypes.windll.dwmapi
        res = dwmapi.DwmGetWindowAttribute(
            ctypes.c_void_p(int(hwnd)),
            14,  # DWMWA_CLOAKED
            ctypes.byref(cloaked),
            ctypes.sizeof(cloaked),
        )
        if res == 0:
            return cloaked.value != 0
    return False


def list_matching_windows(name_hint: str) -> list[tuple[int, str, str]]:
    """Return visible uncloaked windows `(hwnd, title, proc_name)` matching `name_hint`."""
    if sys.platform != "win32":
        return []
    needle = _WINDOW_TITLE_ALIASES.get(name_hint.strip().lower(), name_hint.strip().lower())
    if not needle:
        return []
    try:
        import win32api
        import win32gui
        import win32process

        fg_hwnd = int(win32gui.GetForegroundWindow() or 0)

        def _proc_name(hwnd: int) -> str:
            with contextlib.suppress(Exception):
                _tid, pid = win32process.GetWindowThreadProcessId(hwnd)
                if pid:
                    handle = win32api.OpenProcess(0x1000, False, pid)
                    try:
                        exe = str(win32process.GetModuleFileNameEx(handle, 0))
                        return exe.rsplit("\\", 1)[-1].lower()
                    finally:
                        win32api.CloseHandle(handle)
            return ""

        candidates: list[tuple[int, str, str, str, bool]] = []

        def _cb(hwnd: int, _extra: object) -> bool:
            if not win32gui.IsWindowVisible(hwnd) or _is_window_cloaked(int(hwnd)):
                return True
            title = (win32gui.GetWindowText(hwnd) or "").strip()
            if not title or title == "Fifi":
                return True
            low_title = title.lower()
            proc_name = _proc_name(hwnd)
            if needle in low_title or needle in proc_name:
                candidates.append(
                    (int(hwnd), title, low_title, proc_name, bool(win32gui.IsIconic(hwnd)))
                )
            return True

        win32gui.EnumWindows(_cb, None)
        if not candidates:
            return []
        expected_exes = _PREFERRED_EXE_HINTS.get(needle, ())
        candidates.sort(
            key=lambda item: (
                0 if item[0] == fg_hwnd else 1,
                0 if item[2] == needle else (1 if item[3] in expected_exes else 2),
                0 if needle in item[3] else 1,
                1 if item[4] else 0,
                len(item[2]),
            )
        )
        return [(item[0], item[1], item[3]) for item in candidates]
    except Exception:
        return []


def close_window_by_hwnd(hwnd: int) -> bool:
    """Close a single Windows HWND via WM_CLOSE (with UIA WindowPattern fallback)."""
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        import win32con
        import win32gui

        if not win32gui.IsWindow(hwnd):
            return False
        win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
        for _ in range(12):
            time.sleep(0.05)
            if (
                not win32gui.IsWindow(hwnd)
                or not win32gui.IsWindowVisible(hwnd)
                or _is_window_cloaked(hwnd)
            ):
                return True
        with contextlib.suppress(Exception):
            import uiautomation as auto

            with auto.UIAutomationInitializerInThread():
                ctrl = auto.ControlFromHandle(hwnd)
                wp_fn = getattr(ctrl, "GetWindowPattern", None) if ctrl else None
                wp = wp_fn() if callable(wp_fn) else None
                if wp is not None:
                    wp.Close()
            for _ in range(8):
                time.sleep(0.05)
                if (
                    not win32gui.IsWindow(hwnd)
                    or not win32gui.IsWindowVisible(hwnd)
                    or _is_window_cloaked(hwnd)
                ):
                    return True
    except Exception:
        return False
    return False


_PRE_WINDOW_RECTS_LOCK = threading.Lock()
_PRE_WINDOW_RECTS: dict[int, tuple[int, int, int, int]] = {}


@contextlib.contextmanager
def _dpi_aware_context() -> Iterator[None]:
    """Run Win32 rect/move calls in Per-Monitor V2 DPI context so 125%+ scaling stays exact."""
    if sys.platform != "win32":
        yield
        return
    prev_ctx: Any = None
    user32: Any = None
    try:
        user32 = ctypes.windll.user32
        user32.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        prev_ctx = user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        prev_ctx = None
    try:
        yield
    finally:
        if prev_ctx and user32 is not None:
            with contextlib.suppress(Exception):
                user32.SetThreadDpiAwarenessContext(prev_ctx)


def _find_target_window_hwnd(name_hint: str) -> tuple[int, str]:
    """Find best visible top-level HWND matching `name_hint` (or active non-Fifi window)."""
    if sys.platform != "win32":
        return 0, ""
    needle = _WINDOW_TITLE_ALIASES.get(name_hint.strip().lower(), name_hint.strip().lower())
    try:
        import win32gui

        skip_shell = {
            "fifi",
            "program manager",
            "windows input experience",
            "microsoft text input application",
            "search",
        }
        if not needle or needle in {"active", "current", "this", "window", "current window", "it"}:
            fg = win32gui.GetForegroundWindow()
            fg_title = (win32gui.GetWindowText(fg) or "").strip() if fg else ""
            if fg and fg_title and fg_title.lower() not in skip_shell:
                return int(fg), fg_title

            top_windows: list[tuple[int, str]] = []

            def _top_cb(hwnd: int, _extra: object) -> bool:
                if (
                    not win32gui.IsWindowVisible(hwnd)
                    or win32gui.IsIconic(hwnd)
                    or _is_window_cloaked(int(hwnd))
                ):
                    return True
                title = (win32gui.GetWindowText(hwnd) or "").strip()
                if title and title.lower() not in skip_shell:
                    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
                    if (right - left) >= 120 and (bottom - top) >= 80:
                        top_windows.append((int(hwnd), title))
                return True

            win32gui.EnumWindows(_top_cb, None)
            return top_windows[0] if top_windows else (0, "")

        matches = list_matching_windows(name_hint)
        return (matches[0][0], matches[0][1]) if matches else (0, "")
    except Exception:
        return 0, ""


def _focus_hwnd(target_hwnd: int) -> None:
    """Restore if minimized and attach input thread to focus `target_hwnd` reliably."""
    import win32api
    import win32con
    import win32gui
    import win32process

    if win32gui.IsIconic(target_hwnd):
        win32gui.ShowWindow(target_hwnd, win32con.SW_RESTORE)
    else:
        win32gui.ShowWindow(target_hwnd, win32con.SW_SHOW)

    fg_hwnd = win32gui.GetForegroundWindow()
    fg_tid = win32process.GetWindowThreadProcessId(fg_hwnd)[0] if fg_hwnd else 0
    cur_tid = win32api.GetCurrentThreadId()
    attached = False
    if fg_tid and fg_tid != cur_tid:
        with contextlib.suppress(Exception):
            win32process.AttachThreadInput(cur_tid, fg_tid, True)
            attached = True
    try:
        with contextlib.suppress(Exception):
            win32gui.BringWindowToTop(target_hwnd)
            win32gui.SetForegroundWindow(target_hwnd)
    finally:
        if attached:
            with contextlib.suppress(Exception):
                win32process.AttachThreadInput(cur_tid, fg_tid, False)

    with contextlib.suppress(Exception):
        import uiautomation as auto

        with auto.UIAutomationInitializerInThread():
            ctrl = auto.ControlFromHandle(target_hwnd)
            if ctrl is not None:
                ctrl.SetFocus()


def focus_window_reliable(name_hint: str) -> int:
    """Restore and focus a Windows window reliably via Win32 + AttachThreadInput."""
    if sys.platform != "win32":
        return 0
    target_hwnd, _title = _find_target_window_hwnd(name_hint)
    if not target_hwnd:
        return 0
    try:
        _focus_hwnd(target_hwnd)
        return target_hwnd
    except Exception:
        return 0


def cycle_desktop_window(direction: str = "next") -> str:
    """Cycle foreground focus cleanly across open desktop app windows (Synaptics L/R swipe)."""
    if sys.platform != "win32":
        return "Window cycling is supported on Windows desktop only."
    try:
        import win32con
        import win32gui

        fg = win32gui.GetForegroundWindow()
        skip_titles = {
            "fifi",
            "program manager",
            "settings",
            "windows input experience",
            "microsoft text input application",
        }
        visible: list[tuple[int, str]] = []

        def _cb(hwnd: int, _extra: object) -> bool:
            if (
                not win32gui.IsWindowVisible(hwnd)
                or win32gui.IsIconic(hwnd)
                or _is_window_cloaked(int(hwnd))
            ):
                return True
            ex_style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
            if ex_style & win32con.WS_EX_TOOLWINDOW:
                return True
            title = (win32gui.GetWindowText(hwnd) or "").strip()
            if not title or title.lower() in skip_titles:
                return True
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
            if (right - left) < 120 or (bottom - top) < 80:
                return True
            visible.append((int(hwnd), title))
            return True

        win32gui.EnumWindows(_cb, None)
        if len(visible) < 2:
            return "No other open app window to switch to."
        # Deterministic ordering by HWND prevents A <-> B ping-pong across 3+ windows.
        visible.sort(key=lambda item: item[0])
        cur_idx = next((idx for idx, item in enumerate(visible) if item[0] == fg), 0)
        step = -1 if direction == "prev" else 1
        target_hwnd, target_title = visible[(cur_idx + step) % len(visible)]
        _focus_hwnd(target_hwnd)
        short = target_title.split(" - ")[-1][:40] or "window"
        return f"Switched to {short}."
    except Exception as exc:
        return f"Couldn't switch open windows: {exc}"


def _is_window_maximized(hwnd: int) -> bool:
    if sys.platform != "win32":
        return False
    with contextlib.suppress(Exception):
        return bool(ctypes.windll.user32.IsZoomed(int(hwnd)))
    return False


def control_desktop_window(target: str, action: str) -> str:
    """Maximize, minimize, restore, fullscreen, or snap a Windows app window reliably."""
    with _dpi_aware_context():
        return _control_desktop_window_impl(target, action)


def _control_desktop_window_impl(target: str, action: str) -> str:
    if sys.platform != "win32":
        return "Window controls are supported on Windows desktop only."

    act = action.strip().lower().replace("-", "_").replace(" ", "_")
    alias_map = {
        "full_screen": "fullscreen",
        "unmaximize": "restore",
        "unmaximise": "restore",
        "normal": "restore",
        "normal_size": "restore",
        "original": "restore",
        "original_size": "restore",
        "original_window_size": "restore",
        "restore_size": "restore",
        "default": "restore",
        "exit_fullscreen": "restore",
        "exit_full_screen": "restore",
        "left": "snap_left",
        "right": "snap_right",
    }
    act = alias_map.get(act, act)

    hwnd, title = _find_target_window_hwnd(target)
    if not hwnd:
        label = target.strip() or "an active window"
        return f"I couldn't find an open window matching {label}."

    if act == "shrink":
        with _PRE_WINDOW_RECTS_LOCK:
            has_saved_rect = hwnd in _PRE_WINDOW_RECTS
        act = "restore" if (_is_window_maximized(hwnd) or has_saved_rect) else "minimize"

    fallback_label = title.split(" - ")[-1][:32] or "the window"
    short_label = target.strip() or fallback_label
    try:
        import win32api
        import win32con
        import win32gui

        if act == "minimize":
            win32gui.ShowWindow(hwnd, win32con.SW_MINIMIZE)
            time.sleep(0.08)
            if not win32gui.IsIconic(hwnd):
                with contextlib.suppress(Exception):
                    import uiautomation as auto

                    with auto.UIAutomationInitializerInThread():
                        ctrl = auto.ControlFromHandle(hwnd)
                        wp_fn = getattr(ctrl, "GetWindowPattern", None) if ctrl else None
                        wp = wp_fn() if callable(wp_fn) else None
                        if wp is not None:
                            wp.SetWindowVisualState(auto.WindowVisualState.Minimized)
            return f"Minimized {short_label}."

        _focus_hwnd(hwnd)
        time.sleep(0.06)

        mon_info = win32api.GetMonitorInfo(
            win32api.MonitorFromWindow(hwnd, win32con.MONITOR_DEFAULTTONEAREST)
        )
        wx, wy, wr, wb = mon_info["Work"]
        mx, my, mr, mb = mon_info["Monitor"]

        if act in {"fullscreen", "maximize", "snap_left", "snap_right"}:
            pre_rect = win32gui.GetWindowRect(hwnd)
            not_covering = (pre_rect[2] - pre_rect[0]) < (wr - wx) - 4 or (
                pre_rect[3] - pre_rect[1]
            ) < (wb - wy) - 4
            if not _is_window_maximized(hwnd) and not win32gui.IsIconic(hwnd) and not_covering:
                with _PRE_WINDOW_RECTS_LOCK:
                    if hwnd not in _PRE_WINDOW_RECTS:
                        if len(_PRE_WINDOW_RECTS) >= 32:
                            _PRE_WINDOW_RECTS.pop(next(iter(_PRE_WINDOW_RECTS)))
                        _PRE_WINDOW_RECTS[hwnd] = pre_rect

        if act == "fullscreen":
            low_title = title.lower()
            is_browser = any(
                b in low_title or b in target.lower()
                for b in ("chrome", "edge", "firefox", "brave")
            )
            if is_browser:
                left, top, right, bottom = win32gui.GetWindowRect(hwnd)
                already_fs = (right - left) >= (mr - mx) - 4 and (bottom - top) >= (mb - my) - 4
                if not already_fs:
                    with contextlib.suppress(Exception):
                        import uiautomation as auto

                        with auto.UIAutomationInitializerInThread():
                            ctrl = auto.ControlFromHandle(hwnd)
                            if ctrl is not None:
                                ctrl.SendKeys("{F11}", waitTime=0.05)
                return f"Toggled full screen for {short_label}."
            act = "maximize"

        if act == "maximize":
            win32gui.ShowWindow(hwnd, win32con.SW_MAXIMIZE)
            time.sleep(0.1)
            if not _is_window_maximized(hwnd):
                with contextlib.suppress(Exception):
                    import uiautomation as auto

                    with auto.UIAutomationInitializerInThread():
                        ctrl = auto.ControlFromHandle(hwnd)
                        wp_fn = getattr(ctrl, "GetWindowPattern", None) if ctrl else None
                        wp = wp_fn() if callable(wp_fn) else None
                        if wp is not None:
                            wp.SetWindowVisualState(auto.WindowVisualState.Maximized)
                            time.sleep(0.1)
            if not _is_window_maximized(hwnd):
                win32gui.ShowWindow(hwnd, win32con.SW_SHOWMAXIMIZED)
                time.sleep(0.08)
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
            covers_work = (right - left) >= (wr - wx) * 0.90 and (bottom - top) >= (wb - wy) * 0.90
            if _is_window_maximized(hwnd) or covers_work:
                return f"Maximized {short_label}."
            # Final Win32 fallback: Alt+Space -> X (works for modern Frame windows).
            with contextlib.suppress(Exception):
                import uiautomation as auto

                with auto.UIAutomationInitializerInThread():
                    ctrl = auto.ControlFromHandle(hwnd)
                    if ctrl is not None:
                        ctrl.SendKeys("{ALT} x", waitTime=0.06)
                        time.sleep(0.1)
            return f"Maximized {short_label}."

        if act == "restore":
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
            if (bottom - top) >= (mb - my) - 4 and (right - left) >= (mr - mx) - 4 and any(
                b in title.lower() for b in ("chrome", "edge", "firefox", "brave")
            ):
                with contextlib.suppress(Exception):
                    import uiautomation as auto

                    with auto.UIAutomationInitializerInThread():
                        ctrl = auto.ControlFromHandle(hwnd)
                        if ctrl is not None:
                            ctrl.SendKeys("{F11}", waitTime=0.06)
                time.sleep(0.16)

            if _is_window_maximized(hwnd) or win32gui.IsIconic(hwnd):
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
                time.sleep(0.08)

            if _is_window_maximized(hwnd):
                with contextlib.suppress(Exception):
                    import uiautomation as auto

                    with auto.UIAutomationInitializerInThread():
                        ctrl = auto.ControlFromHandle(hwnd)
                        wp_fn = getattr(ctrl, "GetWindowPattern", None) if ctrl else None
                        wp = wp_fn() if callable(wp_fn) else None
                        if wp is not None:
                            wp.SetWindowVisualState(auto.WindowVisualState.Normal)
                            time.sleep(0.08)

            if _is_window_maximized(hwnd):
                with contextlib.suppress(Exception):
                    win32gui.PostMessage(hwnd, win32con.WM_SYSCOMMAND, win32con.SC_RESTORE, 0)
                    win32gui.ShowWindow(hwnd, win32con.SW_SHOWNORMAL)
                    time.sleep(0.08)

            if _is_window_maximized(hwnd):
                with contextlib.suppress(Exception):
                    import uiautomation as auto

                    with auto.UIAutomationInitializerInThread():
                        ctrl = auto.ControlFromHandle(hwnd)
                        if ctrl is not None:
                            ctrl.SendKeys("{ALT} r", waitTime=0.06)
                            time.sleep(0.08)

            with _PRE_WINDOW_RECTS_LOCK:
                saved_rect = _PRE_WINDOW_RECTS.pop(hwnd, None)

            if not _is_window_maximized(hwnd):
                if saved_rect is not None:
                    sl, st, sr, sb = saved_rect
                    sw, sh = sr - sl, sb - st
                    if sw >= 120 and sh >= 80:
                        win32gui.MoveWindow(hwnd, sl, st, sw, sh, True)
                else:
                    cur_l, cur_t, cur_r, cur_b = win32gui.GetWindowRect(hwnd)
                    still_huge = (cur_r - cur_l) >= (wr - wx) * 0.94 and (cur_b - cur_t) >= (
                        wb - wy
                    ) * 0.94
                    if still_huge:
                        norm_w = min(1160, max(540, int((wr - wx) * 0.68)))
                        norm_h = min(780, max(420, int((wb - wy) * 0.72)))
                        nx = wx + max(0, ((wr - wx) - norm_w) // 2)
                        ny = wy + max(0, ((wb - wy) - norm_h) // 2)
                        win32gui.MoveWindow(hwnd, nx, ny, norm_w, norm_h, True)
            return f"Restored {short_label}."

        if act in {"snap_left", "snap_right"}:
            if _is_window_maximized(hwnd):
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
                time.sleep(0.06)
            half_w = max(320, (wr - wx) // 2)
            new_x = wx if act == "snap_left" else wx + half_w
            win32gui.MoveWindow(hwnd, new_x, wy, half_w, max(240, wb - wy), True)
            side = "left" if act == "snap_left" else "right"
            return f"Snapped {short_label} to the {side}."

        return f"Unsupported window action '{action}'."
    except Exception as exc:
        return f"I couldn't {act.replace('_', ' ')} {short_label}: {exc}"


def _activate_uia_control(ctrl: Any) -> bool:
    """Activate a Windows UIA control cleanly (Expand for Menu/Combo, then Invoke/Click)."""
    ct = getattr(ctrl, "ControlType", None)
    prefer_expand = False
    with contextlib.suppress(Exception):
        import uiautomation as auto

        prefer_expand = ct in {
            auto.ControlType.MenuItemControl,
            auto.ControlType.ComboBoxControl,
        }
    if prefer_expand:
        with contextlib.suppress(Exception):
            ec = ctrl.GetExpandCollapsePattern()
            if ec is not None:
                ec.Expand()
                return True
    with contextlib.suppress(Exception):
        pat = ctrl.GetInvokePattern()
        if pat is not None:
            pat.Invoke()
            return True
    if not prefer_expand:
        with contextlib.suppress(Exception):
            ec = ctrl.GetExpandCollapsePattern()
            if ec is not None:
                ec.Expand()
                return True
    with contextlib.suppress(Exception):
        pat = ctrl.GetTogglePattern()
        if pat is not None:
            pat.Toggle()
            return True
    with contextlib.suppress(Exception):
        pat = ctrl.GetSelectionItemPattern()
        if pat is not None:
            pat.Select()
            return True
    with contextlib.suppress(Exception):
        lp = ctrl.GetLegacyIAccessiblePattern()
        if lp is not None:
            lp.DoDefaultAction()
            return True
    with contextlib.suppress(Exception):
        ctrl.Click(simulateMove=False)
        return True
    return False


def _control_name_variants(query: str) -> tuple[str, ...]:
    clean = " ".join(re.findall(r"[a-z0-9'.+*/=-]+", query.lower())).strip()
    plain = clean.replace("'", "")
    stripped = re.sub(r"\b(?:the|button|key|icon|tab|link|now)\b", " ", clean)
    stripped = " ".join(stripped.split()).strip()
    out: list[str] = []
    for cand in (clean, plain, stripped):
        if cand and cand not in out:
            out.append(cand)
        for alias in _BUTTON_ALIASES.get(cand, ()):
            if alias not in out:
                out.append(alias)
    return tuple(out)


def _find_uia_control_by_name(root_ctrl: Any, target: str) -> Any | None:
    """Walk an app's UIA tree via `uiautomation` to locate a matching interactive control."""
    import uiautomation as auto

    variants = _control_name_variants(target)
    if not variants:
        return None
    interactive_types = {
        auto.ControlType.ButtonControl,
        auto.ControlType.MenuItemControl,
        auto.ControlType.CheckBoxControl,
        auto.ControlType.RadioButtonControl,
        auto.ControlType.HyperlinkControl,
        auto.ControlType.TabItemControl,
        auto.ControlType.ListItemControl,
        auto.ControlType.ComboBoxControl,
        auto.ControlType.EditControl,
    }
    best_ctrl: Any | None = None
    best_score = 0.0
    visited = 0
    for ctrl, _depth in auto.WalkControl(root_ctrl, maxDepth=12):
        visited += 1
        if visited > 450:
            break
        name = (ctrl.Name or "").replace("&", "").strip()
        auto_id = (getattr(ctrl, "AutomationId", "") or "").strip().lower()
        if not name and not auto_id:
            continue
        low = " ".join(name.lower().split())
        ct = ctrl.ControlType
        for v in variants:
            v_low = v.lower()
            if auto_id and auto_id == v_low:
                return ctrl
            if low == v_low:
                if ct in interactive_types:
                    return ctrl
                best_ctrl = ctrl
                best_score = 0.95
            elif v_low in low and ct in interactive_types:
                score = 0.75 + (len(v_low) / max(len(low), 1)) * 0.2
                if score > best_score:
                    best_score = score
                    best_ctrl = ctrl
    return best_ctrl


def _uia_list_elements_for_hwnd(hwnd: int, max_items: int = 80) -> list[dict[str, Any]]:
    """Collect named interactive UIA elements for `hwnd` without truncating app keypads."""
    if sys.platform != "win32" or not hwnd:
        return []
    try:
        import uiautomation as auto

        with auto.UIAutomationInitializerInThread():
            root = auto.ControlFromHandle(hwnd)
            if root is None:
                return []
            type_labels = {
                auto.ControlType.ButtonControl: "Button",
                auto.ControlType.CheckBoxControl: "CheckBox",
                auto.ControlType.ComboBoxControl: "ComboBox",
                auto.ControlType.EditControl: "Edit",
                auto.ControlType.HyperlinkControl: "Link",
                auto.ControlType.ListItemControl: "ListItem",
                auto.ControlType.MenuItemControl: "MenuItem",
                auto.ControlType.RadioButtonControl: "RadioButton",
                auto.ControlType.TabItemControl: "Tab",
                auto.ControlType.TextControl: "Text",
                auto.ControlType.TreeItemControl: "TreeItem",
            }
            skip_chrome = {"system", "minimise", "minimize", "maximise", "maximize", "close"}
            entries: list[tuple[int, int, int, int, str, str]] = []
            seen: set[tuple[str, str]] = set()
            visited = 0
            for ctrl, _depth in auto.WalkControl(root, maxDepth=12):
                visited += 1
                if visited > 450:
                    break
                role = type_labels.get(ctrl.ControlType)
                if role is None:
                    continue
                name = " ".join((ctrl.Name or "").split()).strip()
                if not name or len(name) < 1:
                    continue
                low = name.lower()
                if low in skip_chrome or (
                    role == "Button" and any(low.startswith(s + " ") for s in skip_chrome)
                ):
                    continue
                if role == "Text" and len(name) < 2:
                    continue
                key = (role, low)
                if key in seen:
                    continue
                seen.add(key)
                rect = ctrl.BoundingRectangle
                w = int(rect.width()) if rect else 0
                h = int(rect.height()) if rect else 0
                if w < 4 or h < 4:
                    continue
                cx = int((rect.left + rect.right) // 2)
                cy = int((rect.top + rect.bottom) // 2)
                entries.append((int(rect.top), int(rect.left), cx, cy, name[:90], role))

            # Sort interactive content controls first, then spatially top-to-bottom.
            entries.sort(key=lambda e: (e[0] // 36, e[1]))
            return [
                {"index": idx, "name": n, "role": r, "x": cx, "y": cy}
                for idx, (_t, _l, cx, cy, n, r) in enumerate(entries[:max_items], 1)
            ]
    except Exception:
        return []


def click_desktop_control(target: str, app_hint: str = "", *, hwnd: int = 0) -> str:
    """Reliably click/invoke a named desktop UI control using UIA InvokePattern + Touchpoint."""
    if sys.platform != "win32":
        return "Desktop control interaction is supported on Windows only."
    clean = target.strip()
    if not clean:
        return "What desktop button or control would you like me to click?"

    # 1. Try Touchpoint native semantic search + invoke (handles fuzzy names cleanly).
    tp = _ensure_touchpoint_configured()
    if tp is not None:
        with contextlib.suppress(Exception):
            for variant in _control_name_variants(clean):
                matches = tp.find(variant, app=app_hint or None, max_results=5, source="native")
                if matches:
                    chosen = matches[0]
                    tp.click(chosen)
                    return f"Clicked {getattr(chosen, 'name', clean)}."

    # 2. Direct uiautomation WalkControl + InvokePattern on target/foreground window.
    try:
        import uiautomation as auto

        with auto.UIAutomationInitializerInThread():
            target_hwnd = (
                int(hwnd)
                if hwnd
                else (focus_window_reliable(app_hint) if app_hint else 0)
            )
            root = (
                auto.ControlFromHandle(target_hwnd)
                if target_hwnd
                else auto.GetForegroundControl()
            )
            if root is None:
                root = auto.GetRootControl()
            ctrl = _find_uia_control_by_name(root, clean)
            if ctrl is not None and _activate_uia_control(ctrl):
                label = (ctrl.Name or clean).strip()
                return f"Clicked {label}."
    except Exception as exc:
        return f"I couldn't click '{clean}': {exc}"
    return f"I couldn't find '{clean}' on the active window."


def read_calculator_display_uia(hwnd: int = 0) -> str | None:
    """Read live Calculator display text via Windows UIAutomation (`CalculatorResults`)."""
    if sys.platform != "win32":
        return None
    try:
        import uiautomation as auto

        with auto.UIAutomationInitializerInThread():
            calc = (
                auto.ControlFromHandle(hwnd)
                if hwnd
                else auto.WindowControl(searchDepth=2, Name="Calculator")
            )
            if calc is None or not calc.Exists(1.0):
                return None
            res = calc.TextControl(AutomationId="CalculatorResults")
            if res.Exists(0.8):
                m = re.match(r"^Display is\s+(.+)$", (res.Name or "").strip(), re.IGNORECASE)
                if m:
                    return m.group(1).strip()
            for ctrl, _depth in auto.WalkControl(calc, maxDepth=10):
                name = (ctrl.Name or "").strip()
                m = re.match(r"^Display is\s+(.+)$", name, re.IGNORECASE)
                if m:
                    return m.group(1).strip()
    except Exception:
        return None
    return None


def _find_calc_button(calc: Any, token: str) -> Any | None:
    """Locate a Windows Calculator button reliably by stable AutomationId, then Name."""
    spec = _CALC_BUTTON_SPECS.get(token)
    if spec is None:
        return None
    auto_id, names = spec
    btn = calc.ButtonControl(AutomationId=auto_id)
    if btn.Exists(0.25):
        return btn
    for name in names:
        cand = calc.ButtonControl(Name=name)
        if cand.Exists(0.18):
            return cand
    return _find_uia_control_by_name(calc, names[0])


def _ensure_scientific_mode(calc: Any, hwnd: int) -> None:
    """Switch Windows Calculator to Scientific mode (`Alt+2` or Nav pane) if needed."""
    focus_window_reliable("calculator")
    with contextlib.suppress(Exception):
        calc.SetFocus()
        calc.SendKeys("%2", waitTime=0.1)
        time.sleep(0.25)
    if _find_calc_button(calc, "powerButton") is not None:
        return
    with contextlib.suppress(Exception):
        nav = calc.ButtonControl(AutomationId="TogglePaneButton")
        if not nav.Exists(0.2):
            nav = calc.ButtonControl(Name="Open Navigation")
        if nav.Exists(0.2) and _activate_uia_control(nav):
            time.sleep(0.2)
            sci = calc.ListItemControl(AutomationId="Scientific")
            if not sci.Exists(0.2):
                sci = calc.ListItemControl(Name="Scientific Calculator")
            if sci.Exists(0.2):
                _activate_uia_control(sci)
                time.sleep(0.25)
    if hwnd:
        focus_window_reliable("calculator")


def execute_calculator_via_uia(
    key_sequence: str,
    display_expr: str,
    app_opener: Callable[[str], str],
    *,
    clear_first: bool | None = None,
) -> str:
    """Reuse or open Calculator, invoke UIA buttons (fresh or stateful continuation), and verify."""
    reused = bool(focus_window_reliable("calculator")) if sys.platform == "win32" else False
    if not reused:
        opened_msg = app_opener("calculator")
        if opened_msg.startswith("I couldn't"):
            return opened_msg

    if sys.platform != "win32":
        return f"Opening Calculator for {display_expr} is supported on Windows desktop only."

    steps = tokenize_calculator_steps(key_sequence)
    if not steps:
        return f"I couldn't map '{display_expr}' to Calculator buttons."
    should_continue = (clear_first is False) or (
        clear_first is None and is_calculator_continuation(key_sequence)
    )
    verb = "Using Calculator" if reused else "Opened Calculator"

    try:
        import uiautomation as auto

        with auto.UIAutomationInitializerInThread():
            calc: Any | None = None
            hwnd = 0
            for _ in range(25):
                hwnd = focus_window_reliable("calculator")
                cand = (
                    auto.ControlFromHandle(hwnd)
                    if hwnd
                    else auto.WindowControl(searchDepth=2, Name="Calculator")
                )
                if cand is not None and cand.Exists(0.2):
                    calc = cand
                    break
                time.sleep(0.15)
            if calc is None:
                return (
                    f"Started Calculator, but its window didn't appear on screen so I couldn't "
                    f"enter {display_expr}."
                )

            with contextlib.suppress(Exception):
                calc.SetFocus()
            time.sleep(0.12)

            prior_display = read_calculator_display_uia(hwnd) if should_continue else None
            expected = compute_expected_math(key_sequence, base_value=prior_display)

            if any(tok in _SCIENTIFIC_ONLY_TOKENS for tok in steps):
                _ensure_scientific_mode(calc, hwnd)

            if not should_continue:
                # Clear prior value cleanly for fresh standalone calculations only.
                for aid, cname in (("clearButton", "Clear"), ("clearEntryButton", "Clear entry")):
                    clr_btn = calc.ButtonControl(AutomationId=aid)
                    if not clr_btn.Exists(0.15):
                        clr_btn = calc.ButtonControl(Name=cname)
                    if clr_btn.Exists(0.15) and _activate_uia_control(clr_btn):
                        time.sleep(0.06)
                        break

            pressed_all = True
            for tok in steps:
                btn = _find_calc_button(calc, tok)
                if btn is None or not _activate_uia_control(btn):
                    pressed_all = False
                    break
                time.sleep(0.06)

            if not pressed_all:
                focus_window_reliable("calculator")
                calc.SetFocus()
                auto_seq = "".join(_CALC_SENDKEY_FALLBACK.get(tok, tok) for tok in steps)
                if not any(len(tok) > 1 and tok not in _CALC_SENDKEY_FALLBACK for tok in steps):
                    calc.SendKeys(auto_seq, waitTime=0.05)

            time.sleep(0.22)
            shown = read_calculator_display_uia(hwnd)

            # Retry fresh expressions via SendKeys once if InvokePattern didn't produce expected.
            if (
                not should_continue
                and (shown is None or not _calc_results_match(shown, expected))
                and pressed_all
                and not any(len(tok) > 1 and tok not in _CALC_SENDKEY_FALLBACK for tok in steps)
            ):
                focus_window_reliable("calculator")
                calc.SetFocus()
                for aid, cname in (("clearButton", "Clear"), ("clearEntryButton", "Clear entry")):
                    clr_btn = calc.ButtonControl(AutomationId=aid)
                    if not clr_btn.Exists(0.12):
                        clr_btn = calc.ButtonControl(Name=cname)
                    if clr_btn.Exists(0.12) and _activate_uia_control(clr_btn):
                        time.sleep(0.05)
                        break
                auto_seq = "".join(_CALC_SENDKEY_FALLBACK.get(tok, tok) for tok in steps)
                calc.SendKeys(auto_seq, waitTime=0.05)
                time.sleep(0.22)
                shown = read_calculator_display_uia(hwnd)

            action_prefix = (
                f"Continued from {prior_display} on Calculator"
                if (should_continue and prior_display is not None)
                else verb
            )
            if shown is None:
                return (
                    f"{action_prefix} and entered {display_expr}, "
                    "though I couldn't read the display."
                )
            if not _calc_results_match(shown, expected):
                return (
                    f"{action_prefix} and tried pressing {display_expr}, "
                    f"but its display still shows {shown} instead of {expected}."
                )
            return f"{action_prefix}, pressed {display_expr}, and the result is {shown}."
    except Exception as exc:
        return f"{verb}, but hit an error pressing {display_expr}: {exc}"


def type_into_desktop_app(
    app_name: str,
    text: str,
    app_opener: Callable[[str], str],
    *,
    press_enter: bool = False,
) -> str:
    """Open/focus a Windows desktop app and enter text reliably via UIA ValuePattern / SendKeys."""
    if sys.platform != "win32":
        return f"Typing into {app_name} is supported on Windows desktop only."
    if app_name.strip():
        opened_msg = app_opener(app_name)
        if opened_msg.startswith("I couldn't"):
            return opened_msg

    hwnd = 0
    for _ in range(15):
        hwnd = focus_window_reliable(app_name) if app_name.strip() else 0
        if hwnd or not app_name.strip():
            break
        time.sleep(0.15)
    if app_name.strip() and not hwnd:
        return f"Started {app_name}, but its window wasn't focused so I didn't type blindly."

    try:
        import uiautomation as auto

        with auto.UIAutomationInitializerInThread():
            target = auto.ControlFromHandle(hwnd) if hwnd else auto.GetForegroundControl()
            if target is None:
                return "No active desktop window was found to type into."
            target.SetFocus()
            time.sleep(0.08)

            # Prefer EditControl/DocumentControl ValuePattern or focused SendKeys.
            edit: Any = target.EditControl(searchDepth=8)
            if not edit.Exists(0.3):
                edit = target.DocumentControl(searchDepth=8)
            if edit.Exists(0.25):
                edit.SetFocus()
                if not press_enter:
                    with contextlib.suppress(Exception):
                        vp = edit.GetValuePattern()
                        if vp is not None:
                            vp.SetValue(text)
                            return f"Entered text into {app_name or 'the active field'}."
                edit.SendKeys(text + ("{ENTER}" if press_enter else ""), waitTime=0.02)
                return f"Typed {text!r} into {app_name or 'the active field'}."

            target.SendKeys(text + ("{ENTER}" if press_enter else ""), waitTime=0.02)
            return f"Typed {text!r} into {app_name or 'the active window'}."
    except Exception as exc:
        return f"I couldn't type into {app_name or 'the active window'}: {exc}"


_HOTKEY_VK_MAP: dict[str, int] = {
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "shift": 0x10,
    "win": 0x5B,
    "lwin": 0x5B,
    "super": 0x5B,
    "enter": 0x0D,
    "return": 0x0D,
    "escape": 0x1B,
    "esc": 0x1B,
    "tab": 0x09,
    "backspace": 0x08,
    "back": 0x08,
    "delete": 0x2E,
    "del": 0x2E,
    "insert": 0x2D,
    "ins": 0x2D,
    "space": 0x20,
    "up": 0x26,
    "down": 0x28,
    "left": 0x25,
    "right": 0x27,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pgup": 0x21,
    "pagedown": 0x22,
    "pgdn": 0x22,
    **{f"f{n}": 0x6F + n for n in range(1, 13)},
}


def _parts_to_vk_codes(parts: list[str]) -> list[int] | None:
    """Translate `parts` into Win32 virtual-key codes when every token is mappable."""
    vks: list[int] = []
    for part in parts:
        if part in _HOTKEY_VK_MAP:
            vks.append(_HOTKEY_VK_MAP[part])
        elif len(part) == 1 and "a" <= part <= "z":
            vks.append(ord(part.upper()))
        elif len(part) == 1 and "0" <= part <= "9":
            vks.append(ord(part))
        else:
            return None
    return vks or None


def _format_sendkeys_chord(parts: list[str]) -> str:
    """Build valid `uiautomation.SendKeys` syntax (e.g. `{CTRL}({SHIFT}(t))`, `{F11}`)."""
    key_map: dict[str, str] = {
        "ctrl": "{CTRL}",
        "control": "{CTRL}",
        "alt": "{ALT}",
        "shift": "{SHIFT}",
        "win": "{LWIN}",
        "lwin": "{LWIN}",
        "super": "{LWIN}",
        "enter": "{ENTER}",
        "return": "{ENTER}",
        "escape": "{ESC}",
        "esc": "{ESC}",
        "tab": "{TAB}",
        "backspace": "{BACK}",
        "back": "{BACK}",
        "delete": "{DEL}",
        "del": "{DEL}",
        "insert": "{INS}",
        "ins": "{INS}",
        "space": " ",
        "up": "{UP}",
        "down": "{DOWN}",
        "left": "{LEFT}",
        "right": "{RIGHT}",
        "home": "{HOME}",
        "end": "{END}",
        "pageup": "{PGUP}",
        "pgup": "{PGUP}",
        "pagedown": "{PGDN}",
        "pgdn": "{PGDN}",
        **{f"f{n}": f"{{F{n}}}" for n in range(1, 13)},
    }
    modifiers = {"ctrl", "control", "alt", "shift", "win", "lwin", "super"}
    if not parts:
        return ""
    mods = [key_map[p] for p in parts[:-1] if p in modifiers]
    non_mods = [key_map.get(p, p) for p in parts[:-1] if p not in modifiers]
    tail = key_map.get(parts[-1], parts[-1])
    inner = "".join(non_mods) + tail
    for mod in reversed(mods):
        inner = f"{mod}({inner})"
    return inner


def send_desktop_hotkey(*keys: str) -> str:
    """Send one shortcut (`ctrl+c`) or a `;`-separated sequence (`up; left; down; right`)."""
    if sys.platform != "win32" or not keys:
        return "Keyboard shortcuts are supported on Windows desktop only."
    raw_joined = "+".join(k.strip().lower() for k in keys if k.strip())
    if len(keys) == 1 and ";" in keys[0]:
        seq_steps = [s.strip().lower() for s in keys[0].split(";") if s.strip()][:12]
        if len(seq_steps) > 1:
            results: list[str] = []
            for idx, step_combo in enumerate(seq_steps):
                res = _send_single_desktop_hotkey(step_combo)
                if not res.startswith("Pressed "):
                    return res
                results.append(step_combo)
                if idx + 1 < len(seq_steps):
                    time.sleep(0.06)
            return f"Pressed sequence {'; '.join(results)} ({len(results)} keys)."
        if seq_steps:
            raw_joined = seq_steps[0]
    if not raw_joined:
        return "Which key or shortcut should I press?"
    return _send_single_desktop_hotkey(raw_joined)


def _send_single_desktop_hotkey(combo: str) -> str:
    parts = [p.strip().lower() for p in re.split(r"[+\s]+", combo) if p.strip()]
    vks = _parts_to_vk_codes(parts)
    if vks is not None:
        from fifi.tools.screen import send_hotkey

        if send_hotkey(*vks):
            return f"Pressed {combo}."
        return f"Could not press {combo}: OS rejected keyboard input."

    tp = _ensure_touchpoint_configured()
    if tp is not None:
        with contextlib.suppress(Exception):
            tp_parts = [p.strip() for p in re.split(r"[+\s]+", combo) if p.strip()]
            if len(tp_parts) == 1:
                tp.press_key(tp_parts[0])
            else:
                tp.hotkey(*tp_parts)
            return f"Pressed {combo}."

    try:
        import uiautomation as auto

        seq = _format_sendkeys_chord(parts)
        with auto.UIAutomationInitializerInThread():
            auto.SendKeys(seq)
        return f"Pressed {combo}."
    except Exception as exc:
        return f"I couldn't press {combo}: {exc}"


def _find_notepad_editor(root: Any) -> Any | None:
    import uiautomation as auto

    for ctrl, _depth in auto.WalkControl(root, maxDepth=10):
        if ctrl.ControlType in (
            auto.ControlType.DocumentControl,
            auto.ControlType.EditControl,
        ):
            return ctrl
    return None


def _read_uia_editor_text(ctrl: Any) -> str | None:
    with contextlib.suppress(Exception):
        tp = ctrl.GetTextPattern()
        if tp is not None and tp.DocumentRange is not None:
            txt = tp.DocumentRange.GetText(-1)
            if isinstance(txt, str):
                return txt.replace("\r\n", "\n").replace("\r", "\n")
    with contextlib.suppress(Exception):
        vp = ctrl.GetValuePattern()
        if vp is not None:
            val = vp.Value
            if isinstance(val, str):
                return val.replace("\r\n", "\n").replace("\r", "\n")
    return None


def _focused_matches_hwnd(ctrl: Any, expected_hwnd: int) -> bool:
    if not expected_hwnd:
        return True
    try:
        cur = ctrl
        for _ in range(16):
            if cur is None:
                break
            if int(getattr(cur, "NativeWindowHandle", 0) or 0) == int(expected_hwnd):
                return True
            cur = cur.GetParentControl()
        fg = int(ctypes.windll.user32.GetForegroundWindow() or 0)
        return fg == int(expected_hwnd)
    except Exception:
        return False


def read_focused_uia_value(expected_hwnd: int = 0) -> str | None:
    """Read the current UIA text/value of the active focused control when available."""
    if sys.platform != "win32":
        return None
    try:
        import uiautomation as auto

        with auto.UIAutomationInitializerInThread():
            ctrl = auto.GetFocusedControl()
            if ctrl is None or not _focused_matches_hwnd(ctrl, expected_hwnd):
                return None
            return _read_uia_editor_text(ctrl)
    except Exception:
        return None


def write_focused_uia_value(
    text: str,
    *,
    clear_first: bool = False,
    press_enter: bool = False,
    expected_hwnd: int = 0,
) -> bool:
    """Fallback write into a UIA ValuePattern control when SendInput is rejected."""
    if sys.platform != "win32":
        return False
    try:
        import uiautomation as auto

        with auto.UIAutomationInitializerInThread():
            ctrl: Any = auto.GetFocusedControl()
            if ctrl is None or not _focused_matches_hwnd(ctrl, expected_hwnd):
                return False
            vp = ctrl.GetValuePattern()
            if vp is None:
                return False
            current = _read_uia_editor_text(ctrl) or ""
            suffix = "\r\n" if press_enter else ""
            payload = (
                f"{text}{suffix}"
                if (clear_first or not current)
                else f"{current}{text}{suffix}"
            )
            vp.SetValue(payload)
            return True
    except Exception:
        return False


def _set_text_via_clipboard(ctrl: Any, text: str) -> bool:
    import win32clipboard
    import win32con

    crlf = text.replace("\r\n", "\n").replace("\n", "\r\n")
    prev_text: str | None = None
    opened = False
    for _ in range(3):
        try:
            win32clipboard.OpenClipboard()
            opened = True
            break
        except Exception:
            time.sleep(0.04)
    if not opened:
        return False

    try:
        if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
            with contextlib.suppress(Exception):
                raw_prev = win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
                if isinstance(raw_prev, str):
                    prev_text = raw_prev
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardText(crlf, win32con.CF_UNICODETEXT)
    finally:
        with contextlib.suppress(Exception):
            win32clipboard.CloseClipboard()

    try:
        ctrl.SetFocus()
        time.sleep(0.05)
        ctrl.SendKeys("{CTRL}a{CTRL}v", waitTime=0.04)
        time.sleep(0.08)
        return True
    finally:
        if prev_text is not None:
            with contextlib.suppress(Exception):
                win32clipboard.OpenClipboard()
                try:
                    win32clipboard.EmptyClipboard()
                    win32clipboard.SetClipboardText(prev_text, win32con.CF_UNICODETEXT)
                finally:
                    win32clipboard.CloseClipboard()


def read_notepad_text() -> str | None:
    """Read live text from an open Windows Notepad window via UI Automation."""
    if sys.platform != "win32":
        return None
    try:
        import uiautomation as auto

        hwnd = focus_window_reliable("notepad")
        if not hwnd:
            return None
        with auto.UIAutomationInitializerInThread():
            root = auto.ControlFromHandle(hwnd)
            if root is None:
                return None
            edit = _find_notepad_editor(root)
            if edit is None:
                return None
            return _read_uia_editor_text(edit)
    except Exception:
        return None


def write_notepad_text(
    text: str,
    app_opener: Callable[[str], str],
    *,
    new_tab: bool = False,
) -> str:
    """Open or focus Windows Notepad and replace/sync its visible editor content cleanly."""
    if sys.platform != "win32":
        return "Notepad writing is supported on Windows desktop only."

    already_open = bool(focus_window_reliable("notepad"))
    if not already_open:
        opened_msg = app_opener("notepad")
        if opened_msg.startswith("I couldn't"):
            return opened_msg

    hwnd = 0
    for _ in range(18):
        hwnd = focus_window_reliable("notepad")
        if hwnd:
            break
        time.sleep(0.15)
    if not hwnd:
        return "Started Notepad, though its window didn't appear on screen."

    try:
        import uiautomation as auto

        with auto.UIAutomationInitializerInThread():
            root = auto.ControlFromHandle(hwnd)
            if root is None:
                return "Couldn't inspect the Notepad window."
            if new_tab and already_open:
                existing_edit = _find_notepad_editor(root)
                existing_txt = (
                    (_read_uia_editor_text(existing_edit) or "").strip()
                    if existing_edit is not None
                    else ""
                )
                if existing_txt:
                    root.SetFocus()
                    root.SendKeys("{CTRL}n", waitTime=0.08)
                    time.sleep(0.22)
                    root = auto.ControlFromHandle(hwnd) or root

            edit = _find_notepad_editor(root)
            if edit is None:
                return "Focused Notepad, though I couldn't locate its text editor."
            edit.SetFocus()
            time.sleep(0.06)

            norm_target = text.replace("\r\n", "\n").strip()
            with contextlib.suppress(Exception):
                vp = edit.GetValuePattern()
                if vp is not None:
                    vp.SetValue(text.replace("\r\n", "\n").replace("\n", "\r\n"))
                    time.sleep(0.06)
                    readback = (_read_uia_editor_text(edit) or "").strip()
                    if readback == norm_target or (not norm_target and not readback):
                        return "Updated Notepad."

            if _set_text_via_clipboard(edit, text):
                readback = (_read_uia_editor_text(edit) or "").strip()
                if not norm_target or readback == norm_target or norm_target[:24] in readback:
                    return "Updated Notepad."

            edit.SendKeys("{CTRL}a{DEL}", waitTime=0.04)
            edit.SendKeys(text.replace("\r\n", "\n").replace("\n", "{ENTER}"), waitTime=0.01)
            return "Updated Notepad."
    except Exception as exc:
        return f"I couldn't update Notepad: {exc}"
