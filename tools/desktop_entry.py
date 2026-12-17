"""Entry point for the portable desktop application."""

import ctypes
import msvcrt
import os
from pathlib import Path
import sys


def redirected_console():
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetStdHandle.argtypes = [wintypes.DWORD]
    kernel.GetStdHandle.restype = wintypes.HANDLE
    kernel.GetFileType.argtypes = [wintypes.HANDLE]
    for name, number in (("stdout", -11), ("stderr", -12)):
        if getattr(sys, name) is not None:
            continue
        handle = kernel.GetStdHandle(number & 0xffffffff)
        if handle and kernel.GetFileType(handle) in (1, 3):
            fd = msvcrt.open_osfhandle(handle, os.O_BINARY)
            setattr(sys, name, open(fd, "w", closefd=False, encoding="utf-8", buffering=1))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--desktop-worker":
        from openocean_release.local_runner import run_worker
        raise SystemExit(run_worker(Path(sys.argv[2])))
    if sys.argv[1:2] == ["local"] or sys.argv[1:] == ["--version"]:
        redirected_console()
        if "--quiet" not in sys.argv and sys.stdout is None:
            if ctypes.windll.kernel32.AttachConsole(0xFFFFFFFF):
                sys.stdout = open("CONOUT$", "w", encoding="utf-8", buffering=1)
                sys.stderr = sys.stdout
        if sys.argv[1:] == ["--version"]:
            from openocean_release import VERSION_TEXT
            if sys.stdout is None:
                ctypes.windll.user32.MessageBoxW(None, VERSION_TEXT, "OpenOcean Release", 0)
            else:
                print(VERSION_TEXT, flush=True)
            raise SystemExit(0)
        from openocean_release.local_cli import main
        raise SystemExit(main(sys.argv[2:]))
    from openocean_release.desktop import show
    raise SystemExit(show())
