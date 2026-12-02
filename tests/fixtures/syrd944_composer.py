#!/usr/bin/env python3
"""A stand-in for a CLI's composer, drawn as Claude Code draws its own (SYRD-944): a rule, `❯ <draft>`, a rule.

    syrd944_composer.py <submitted-file> [splice-text]

Each key goes into the draft; Enter appends the draft to <submitted-file> as one line and empties it; Ctrl-U empties
it. With [splice-text], the first time a key arrives into an empty draft that text is put in front of it -- someone
typing at the very moment the notice's keys arrive, made deterministic.
"""
import os
import sys
import termios
import tty

RULE = "─" * 60
submitted, splice = sys.argv[1], (sys.argv[2] if len(sys.argv) > 2 else "")
draft = ""


def draw() -> None:
    out = "\x1b[2J\x1b[H" + "Stand-in composer\r\n\r\n" + RULE + "\r\n" + "❯ " + draft + "\r\n" + RULE + "\r\n"
    out += "  ⏵⏵ stand-in\r\n" + f"\x1b[4;{3 + len(draft)}H"
    os.write(1, out.encode())


fd = sys.stdin.fileno()
saved = termios.tcgetattr(fd)
tty.setraw(fd)
try:
    draw()
    while True:
        data = os.read(fd, 4096).decode("utf-8", "replace")
        if not data:
            break
        for ch in data:
            if ch in "\r\n":
                with open(submitted, "a", encoding="utf-8") as f:
                    f.write(draft + "\n")
                draft = ""
            elif ch == "\x15":
                draft = ""
            elif ch == "\x03":
                raise SystemExit(0)
            elif ch.isprintable():
                if splice and not draft:
                    draft, splice = splice, ""
                draft += ch
        draw()
finally:
    termios.tcsetattr(fd, termios.TCSADRAIN, saved)
