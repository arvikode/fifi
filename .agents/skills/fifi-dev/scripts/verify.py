"""Verify Fifi lint, strict type checks, and offscreen unit tests."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def main() -> int:
    repo_root = Path(__file__).resolve().parents[4]
    scripts_dir = repo_root / ".venv" / "Scripts"
    ruff = scripts_dir / ("ruff.exe" if sys.platform == "win32" else "ruff")
    mypy = scripts_dir / ("mypy.exe" if sys.platform == "win32" else "mypy")
    pytest = scripts_dir / ("pytest.exe" if sys.platform == "win32" else "pytest")

    for cmd in ([str(ruff), "check", "src", "tests"], [str(mypy), "src"]):
        res = subprocess.run(cmd, cwd=repo_root, check=False)
        if res.returncode != 0:
            return res.returncode

    env = os.environ.copy()
    env["QT_QPA_PLATFORM"] = "offscreen"
    res = subprocess.run(
        [str(pytest), "-m", "not integration"],
        cwd=repo_root,
        env=env,
        check=False,
    )
    return res.returncode


if __name__ == "__main__":
    raise SystemExit(main())
