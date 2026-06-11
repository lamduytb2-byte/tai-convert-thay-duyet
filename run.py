from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def _prefer_stable_windows_python() -> None:
    if os.name != "nt" or os.environ.get("STUDIO_SKIP_PYTHON_RELAUNCH") == "1":
        return
    if sys.version_info < (3, 13):
        return
    script = Path(__file__).resolve()
    env = os.environ.copy()
    env["STUDIO_SKIP_PYTHON_RELAUNCH"] = "1"
    try:
        subprocess.Popen(["py", "-3.10", str(script)], cwd=str(script.parent), env=env)
    except OSError:
        return
    raise SystemExit(0)


_prefer_stable_windows_python()

from studio_downloader.app import main

if __name__ == "__main__":
    main()
