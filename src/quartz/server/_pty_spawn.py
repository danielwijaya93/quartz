"""Child-side PTY spawn shim, run as `python -m quartz.server._pty_spawn`.

A fresh single-threaded interpreter owns the child setup (setsid +
controlling-terminal ioctl + chdir + exec) that must not run in a forked
child of the multi-threaded server process. Its stdin/stdout/stderr are
already the PTY slave (see TerminalManager.create); setsid makes this
process a session leader and the ioctl gives it the PTY as its controlling
terminal, preserving job-control signals (Ctrl-C) from the line discipline.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import sys
import termios


def _spawn_main(args: list[str]) -> None:
    """Become session leader on the inherited PTY slave, then exec the command.

    Usage: --cwd DIR -- CMD [ARG...]. Exits 127 on any setup failure.
    """
    try:
        cwd = args[1]
        cmd = args[args.index("--") + 1 :]
        os.setsid()
        with contextlib.suppress(OSError):
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)
        os.chdir(cwd)
        os.execvpe(cmd[0], cmd, os.environ)
    except BaseException:
        os._exit(127)


if __name__ == "__main__":
    _spawn_main(sys.argv[1:])
