# SPDX-License-Identifier: GPL-2.0+
"""pythonw entry point for the Windows Tk manager."""

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from windows.common import ensure_stdio  # noqa: E402

ensure_stdio()

from windows.manager.win_manager import main  # noqa: E402

if __name__ == "__main__":
    main()
