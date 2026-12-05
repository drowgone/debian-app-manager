"""Stream Linux command output with a deadline and bounded diagnostic history."""

import codecs
import errno
import os
import selectors
import shlex
import subprocess
import time
from typing import Callable


def run_streamed(cmd: list[str], log_callback: Callable[[str], None] | None = None,
                 timeout: float = 600, *, env=None, terminal_output=False) -> tuple[int, str]:
    if log_callback:
        log_callback(f"$ {shlex.join(cmd)}\n")
    output = None
    try:
        if terminal_output:
            # APT emits progress on a terminal. Keep stdin non-interactive.
            master, slave = os.openpty()
            output = os.fdopen(master, "rb", buffering=0)
            with os.fdopen(slave, "wb", buffering=0) as terminal:
                process = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=terminal,
                                           stderr=subprocess.STDOUT, env=env)
        else:
            process = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, env=env)
            output = process.stdout
    except OSError as exc:
        if output is not None:
            output.close()
        return -1, str(exc)
    deadline = time.monotonic() + timeout
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    tail = ""
    try:
        with output, selectors.DefaultSelector() as selector:
            selector.register(output, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise subprocess.TimeoutExpired(cmd, timeout)
                try:
                    chunk = os.read(output.fileno(), 8192)
                except OSError as exc:
                    if not terminal_output or exc.errno != errno.EIO:
                        raise
                    chunk = b""  # Linux PTY EOF when its last writer closes.
                text = decoder.decode(chunk, final=not chunk)
                if text:
                    tail = (tail + text)[-16384:]
                    if log_callback:
                        log_callback(text)
                if not chunk:
                    break
        return process.wait(timeout=max(0, deadline - time.monotonic())), tail.strip()
    except subprocess.TimeoutExpired:
        return -2, "Amal uchun ajratilgan vaqt tugadi (Timeout)."
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
