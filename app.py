"""DeepSeek Voice 统一跨平台入口：按操作系统自动分发至 macOS / Windows 专属 UI."""

from __future__ import annotations

import sys

if sys.platform == "darwin":
    from app_mac import MainWindow, StatusCapsule, main  # noqa: F401
else:
    from app_win import MainWindow, StatusCapsule, main  # noqa: F401

if __name__ == "__main__":
    main()
