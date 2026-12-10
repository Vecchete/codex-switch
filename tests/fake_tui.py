#!/usr/bin/env python3
"""A stand-in for an interactive Codex session that runs alone, for the tests, started with `codex` as its argv[0].

It holds its rollout open, as Codex holds the rollout of the thread it runs, draws Codex's composer (the prompt mark,
then the dim placeholder with the cursor right after the mark, or a draft), and reads keys in raw mode. As Codex 0.175
does, Ctrl+D quits at once while nothing is typed, and does nothing over a draft. With --double it asks for Ctrl+D
twice within a second, showing "ctrl + d again to quit" after the first, as Codex did for a while. Every key it reads
goes to FAKE_CODEX_DIR/keys-<pid>.

Usage: fake_tui.py ROLLOUT [--draft] [--double]
"""

import os
import sys
import termios
import time
import tty
from pathlib import Path

EMPTY = "\x1b[1m›\x1b[0m \x1b[2mAsk Codex to do anything\x1b[0m"
DRAFT = "\x1b[1m›\x1b[0m fix the bug"
HINT = "\x1b[3;1H  \x1b[2m⌃d again to quit\x1b[0m\x1b[1;3H"


def main(argv: list[str]) -> int:
    rollout = argv[0]
    draft = "--draft" in argv[1:]
    double = "--double" in argv[1:]
    held = open(rollout, "a", encoding="utf-8")
    keys = Path(os.environ["FAKE_CODEX_DIR"]) / f"keys-{os.getpid()}"
    terminal = sys.stdin.fileno()
    saved = termios.tcgetattr(terminal)
    tty.setraw(terminal)
    try:
        # The composer on the first row, the cursor at its end: column 3 after the mark and its space.
        sys.stdout.write("\x1b[2J\x1b[H" + (DRAFT if draft else EMPTY) + ("" if draft else "\x1b[1;3H"))
        sys.stdout.flush()
        armed = 0.0
        while True:
            key = os.read(terminal, 1)
            if not key:
                return 1
            with open(keys, "ab") as handle:
                handle.write(key)
            if key != b"\x04" or draft:
                continue
            if not double or (armed and time.monotonic() - armed < 1.0):
                break
            armed = time.monotonic()
            sys.stdout.write(HINT)
            sys.stdout.flush()
    finally:
        termios.tcsetattr(terminal, termios.TCSADRAIN, saved)
    sys.stdout.write("\r\nTo continue this session, run codex resume\r\n")
    sys.stdout.flush()
    held.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
