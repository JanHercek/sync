#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) Jan Hercek
"""Write docs/plan.svg, the README's picture of a plan: python3 docs/make-samples.py.

The program is run for real on a throwaway pair of trees under a throwaway home, with colorama
loaded, and the bytes it prints are drawn in the terminal's own palette. The same capture is printed
as text, so the fenced block next to the picture is checked against a run and not remembered.
"""

import os
import re
import subprocess
import sys
import tempfile
import shutil
from datetime import datetime

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "sync.py")
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "plan.svg")
STAMP = "2025-01-01 00:00:00"  # the clock the sample is planned against
CHANGED = "2024-06-06 00:00:00"  # a second old date, so neither update is a conflict
CONFLICT = "2027-01-01 00:00:00"  # newer than the clock: the update wears a *
NEW = "2030-01-01 00:00:00"  # newer than the clock: the run sees it as new
PROMPT = "(run,step,quit)"

# the Tango palette a GNOME terminal ships, so 31 is the red a reader saw, not one picked here
NORMAL = {
    "30": "#171421",
    "31": "#c01c28",
    "32": "#26a269",
    "33": "#a2734c",
    "34": "#12488b",
    "35": "#a347ba",
    "36": "#2aa1b3",
    "37": "#d0cfcc",
}
BOLD = {
    "30": "#5e5c64",
    "31": "#f66151",
    "32": "#33d17a",
    "33": "#e9ad0c",
    "34": "#2a7bde",
    "35": "#c061cb",
    "36": "#33c7de",
    "37": "#ffffff",
}
FONT = "DejaVu Sans Mono, Menlo, Consolas, monospace"
TITLE = "The plan of sync.py on a terminal: a move, two updates, an add, a delete, then the prompt"
TEXT = "#d0cfcc"
BACKGROUND = "#1d1f21"
FONT_SIZE = 14.0
LINE_HEIGHT = 19.0
PAD = 14.0
CELL = 0.6  # a monospace glyph is this wide, in font sizes


def write(path: str, content: bytes, when: str) -> None:
    """A file on disk with the date the plan will read."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(content)
    epoch = int(datetime.strptime(when, "%Y-%m-%d %H:%M:%S").timestamp())
    os.utime(path, (epoch, epoch))


def build(home: str) -> None:
    """The two trees before the user touched anything: identical, and remembered as such."""
    for tree in (os.path.join(home, "project"), os.path.join(home, "nas/project")):
        write(os.path.join(tree, "docs/note.txt"), b"a note\n", STAMP)
        write(os.path.join(tree, "docs/gone.txt"), b"going\n", STAMP)
        write(os.path.join(tree, "keep.txt"), b"one\n", STAMP)
        write(os.path.join(tree, "edit.txt"), b"same\n", STAMP)


def mutate(home: str) -> None:
    """What happened since: a folder renamed, a file lost, one new one and two changed ones."""
    left, right = os.path.join(home, "project"), os.path.join(home, "nas/project")
    os.remove(os.path.join(right, "docs/note.txt"))  # renamed on the right, so dir1 follows it
    write(os.path.join(right, "docs/renamed.txt"), b"a note\n", STAMP)
    os.remove(os.path.join(right, "docs/gone.txt"))  # lost on the right, both sides remember it
    write(os.path.join(right, "keep.txt"), b"one three\n", CHANGED)  # older than the clock on both
    write(os.path.join(left, "keep.txt"), b"one two\n", NEW)  # sides -> an update, no mark
    write(
        os.path.join(left, "edit.txt"), b"same\n", CONFLICT
    )  # the copy about to be overwritten is
    write(os.path.join(right, "edit.txt"), b"same but newer\n", NEW)  # newer than the clock -> '*'
    write(os.path.join(left, "fresh.txt"), b"new\n", NEW)  # one-sided and new -> an add


def write_rc(home: str) -> None:
    """The section the sample runs on, folders typed as `~/project/` the way the README has them."""
    with open(os.path.join(home, "syncrc"), "w", encoding="utf-8") as handle:
        handle.write(
            "[myp]\ndir1 = ~/project/\ndir2 = ~/nas/project/\n"
            f"invfile = ~/sync.lst\nstarttime = {STAMP}\n"
        )


def run(home: str, extra: list[str], answers: str) -> str:
    """One run of the real program in that home, with the colors a terminal would get."""
    env = dict(os.environ, HOME=home, TMPDIR=home)
    env.pop("PYTHONPATH", None)
    done = subprocess.run(
        [sys.executable, SRC, "-r", "syncrc", *extra],
        cwd=home,
        input=answers,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    if done.returncode != 0:
        raise SystemExit(f"the sample run failed ({done.returncode}):\n{done.stdout}{done.stderr}")
    return done.stdout


def plan_of(output: str) -> list[str]:
    """The frame as the reader sees it: from the version line to the prompt, prompt line cut short."""
    lines = [line.rstrip("\r") for line in output.splitlines()]
    kept: list[str] = []
    for line in lines:
        if line.startswith("=") and PROMPT in line:
            kept.append(line[: line.index(PROMPT) + len(PROMPT)])
            break
        kept.append(line)
    return kept


def runs(text: str) -> list[tuple[str, str, bool]]:
    """Split one line into (text, color, bold) runs, reading the SGR codes colorama wrote."""
    out: list[tuple[str, str, bool]] = []
    color, bold = None, False
    pieces = re.split(r"\x1b\[([0-9;]*)m", text)
    for index, piece in enumerate(pieces):
        if index % 2:  # the code group between two text groups
            for code in piece.split(";") or ["0"]:
                if code in ("", "0"):
                    color, bold = None, False
                elif code == "1":
                    bold = True
                elif code == "22":
                    bold = False
                elif code == "39":
                    color = None
                elif code in NORMAL:
                    color = code
            continue
        if piece:
            out.append((piece, color, bold))
    return out


def svg(lines: list[str]) -> str:
    """The lines as a terminal picture: flat <text> elements, one per line, runs as <tspan>s.

    Deliberately boring markup -- no nested <text>, no percentage sizes, every space an &#160; -- so
    that the picture is the same in a browser, in GitHub and in a desktop image viewer.
    """
    width = (
        max(len(re.sub(r"\x1b\[[0-9;]*m", "", line)) for line in lines) * CELL * FONT_SIZE + 2 * PAD
    )
    height = len(lines) * LINE_HEIGHT + 2 * PAD
    body = []
    for position, line in enumerate(lines):
        cells = ""
        for text, color, bold in runs(line):
            fill = (BOLD if bold else NORMAL).get(color or "", TEXT)
            weight = ' font-weight="bold"' if bold else ""
            painted = (
                text.replace("&", "&amp;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
                .replace(" ", "&#160;")
            )
            cells += f'<tspan fill="{fill}"{weight}>{painted}</tspan>'
        y = PAD + FONT_SIZE + position * LINE_HEIGHT
        body.append(
            f'  <text x="{PAD}" y="{y:.1f}" font-family="{FONT}" font-size="{FONT_SIZE}"'
            f' xml:space="preserve">{cells}</text>'
        )
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width:.0f}" height="{height:.0f}"'
        f' viewBox="0 0 {width:.0f} {height:.0f}">\n'
        f"  <title>{TITLE}</title>\n"
        f'  <rect x="0" y="0" width="{width:.0f}" height="{height:.0f}" fill="{BACKGROUND}"/>\n'
        + "\n".join(body)
        + "\n</svg>\n"
    )


def main() -> None:
    home = tempfile.mkdtemp(prefix="sync-sample-", dir=tempfile.gettempdir())
    write_rc(home)
    build(home)
    run(home, ["-s", "myp"], "y\n")  # the establishing run: both sides remembered, nothing to do
    mutate(home)
    capture = plan_of(run(home, ["-s", "myp", "-d"], "q\n"))  # quit at the prompt
    with open(OUT, "w", encoding="utf-8") as handle:
        handle.write(svg(capture))
    print("\n".join(re.sub(r"\x1b\[[0-9;]*m", "", line) for line in capture))
    print(f"\nwrote {os.path.relpath(OUT, os.getcwd())}", file=sys.stderr)
    shutil.rmtree(home, ignore_errors=True)


if __name__ == "__main__":
    main()
