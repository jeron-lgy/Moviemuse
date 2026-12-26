"""Watch the supervisor pipe without holding the Windows CRT stdin lock."""
import os
import sys
import time


def wait_for_parent():
    fd = sys.stdin.fileno()
    if os.name == "nt":
        # A blocking CRT read can deadlock native imports (notably NumPy) on Windows.
        os.set_blocking(fd, False)
    while True:
        try:
            os.read(fd, 1)
            return
        except BlockingIOError:
            time.sleep(.25)
