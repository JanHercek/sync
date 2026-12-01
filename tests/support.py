# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) Jan Hercek
"""Fixture plumbing shared by the sync.py tests.

Every file any test creates lives under ``<project>/tmp/case-*/`` and is removed in
``tearDown``. The helper refuses to run if a root would
land outside ``tmp/`` — a fixture pointing at the project directory itself is one
of the failure modes this project has already been bitten by.
"""

import configparser
import datetime
import importlib.util
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# SYNC_PY lets the whole suite run against a mutated copy of the program; the default is the real
# source, wherever this checkout keeps it -- beside the tests, or under src/.
SRC = os.environ.get("SYNC_PY") or next(
    p
    for p in (os.path.join(ROOT, "sync.py"), os.path.join(ROOT, "src", "sync.py"))
    if os.path.exists(p)
)
TMP = os.path.join(ROOT, "tmp")

OLD = "2020-01-02 03:04:05"  # older than starttime -> deletion candidate
NEW = "2030-01-01 00:00:00"  # younger than starttime -> addition candidate
LATER = "2030-01-01 00:00:01"  # one second newer, for update/conflict cases
START = "2025-01-01 00:00:00"  # the rcfile's "last sync"
PINNED_INVENTORY = object()  # run_sync's default: hand the program an inventory inside the case dir
PINNED_RCFILE = object()  # run_sync's default: -r the rcfile inside the case dir

_HEADER = re.compile(r"^\s+(add|update|delete|move) (\d+) files? (to|in|from) (\S+)\s*$")


def _epoch(text: str) -> float:
    return datetime.datetime.strptime(text, "%Y-%m-%d %H:%M:%S").timestamp()


def _strip_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def load_sync(path=None):
    """The module object of sync.py (or of a mutant copy), for direct unit tests of its helpers.

    sync.py keeps `main()` under `if __name__ == "__main__"`, so importing it is side-effect free.
    """
    spec = importlib.util.spec_from_file_location("sync_under_test", path or SRC)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Result:
    """Captured run of sync.py, with the plan block parsed into {('delete', 2): ['a/f.txt']}."""

    def __init__(self, returncode: int, out: str, d1: str, d2: str) -> None:
        self.rc = returncode
        self.out = out
        self._d1 = d1.rstrip("/")
        self._d2 = d2.rstrip("/")

    def __repr__(self) -> str:  # shown by unittest on failure
        return f"<rc={self.rc}\n{self.out}>"

    def has(self, needle: str) -> bool:
        return needle in self.out

    def idle(self) -> bool:
        """The program said the plan is empty: the ``=rdy <time>, 0 files`` line.

        Pinned on the number rather than on a word, because a word in a status line is cosmetics and
        the author is free to reword it; ``", 0 files"`` is the claim itself. The comma is what keeps
        ``10 files`` and ``20 files`` from matching.
        """
        return ", 0 files" in self.out

    def warnings(self) -> list[str]:
        return [ln.strip() for ln in self.out.splitlines() if "warning:" in ln]

    def plan(self) -> dict:
        """Parse the ``=plan[...]`` block only; everything from the next ``=`` line on is execution."""
        parsed: dict = {}
        key = None
        for line in self.out.splitlines():
            if line.strip().startswith("="):
                key = None
                continue
            head = _HEADER.match(line)
            if head:
                kind, _count, _where, name = head.groups()
                side = (
                    1 if name.rstrip("/") == self._d1 else 2 if name.rstrip("/") == self._d2 else 0
                )
                key = (kind, side)
                parsed[key] = []
                continue
            if key is not None and line.startswith(" ") and line.strip():
                parsed[key].append(line.strip())
        return parsed

    def names(self, kind: str, side: int) -> list[str]:
        return sorted(self.plan().get((kind, side), []))

    _MOVE_LINE = re.compile(r"^(?P<mark>~\s*)?(?P<label>from|to):\s*(?P<name>.+)$")

    def _move_lines(self, side: int) -> list[tuple[str, str, bool]]:
        """The ``move`` block as ``(label, name, marked)`` triples, in printed order.

        The marker says "date and size only -- this pair was guessed", and where on the line it
        sits is the author's cosmetics like the labels are: it is read wherever it is and never
        asserted as text.
        """
        out: list[tuple[str, str, bool]] = []
        for line in self.plan().get(("move", side), []):
            if line == "...":  # the -n tail belongs to the cap, not to any pair
                continue
            hit = self._MOVE_LINE.match(line)
            if hit is None:
                # a move is a pair, so every line of its block is a labeled half of one: an
                # unlabeled line here is the printer having lost one name of the pair
                raise AssertionError(f"a move block line is neither from: nor to: {line!r}")
            out.append((hit["label"], hit["name"].strip(), hit["mark"] is not None))
        return out

    def _move_pairs(self, side: int) -> list[tuple[tuple[str, str, bool], tuple[str, str, bool]]]:
        lines = self._move_lines(side)
        if len(lines) % 2:
            raise AssertionError(
                f"move block has an odd number of lines, a pair is missing: {lines}"
            )
        return [(lines[i], lines[i + 1]) for i in range(0, len(lines), 2)]

    def moves(self, side: int) -> list[tuple[str, str]]:
        """The ``move`` block as ``(from, to)`` pairs, in printed order.

        A move prints its two names on two labeled lines, which ``names()`` cannot express --
        and must not: sorting a move block would interleave the halves of different pairs. The labels
        are the author's cosmetics, so they are cut here and never asserted: the *shape* is what
        a test pins -- one pair per two lines, from before to, and an odd block is a bug, not a typo.
        """
        return [(frm[1], to[1]) for frm, to in self._move_pairs(side)]

    def marked(self, side: int) -> set[str]:
        """The new names of the pairs the plan printed as guessed.

        A test asks this instead of matching a character: what must stay true is *which* line wears
        the cue -- the one naming the new name, because that is the half nobody witnessed.
        """
        return {to[1] for _frm, to in self._move_pairs(side) if to[2]}


class SyncCase(unittest.TestCase):
    """Base class: one scratch case per test, plus tree building and the runner."""

    def setUp(self) -> None:
        os.makedirs(TMP, exist_ok=True)
        self.case = tempfile.mkdtemp(prefix="case-", dir=TMP)
        self.d1 = os.path.join(self.case, "d1")
        self.d2 = os.path.join(self.case, "d2")
        os.makedirs(self.d1)
        os.makedirs(self.d2)
        self.rc_path = os.path.join(self.case, "rcfile")
        # sync.py has an inventory file of its own (~/.syncpy.lst by default). Nothing writes it
        # yet, but the runner pins it inside the case dir now, so the day a writer lands, no test
        # ever creates a file in the user's real HOME.
        self.inv_path = os.path.join(self.case, "inventory.lst")
        self._root_before = sorted(os.listdir(ROOT))
        self.addCleanup(self._purge)

    def _purge(self) -> None:
        shutil.rmtree(self.case, ignore_errors=True)
        if os.path.exists(self.case):
            self.fail(f"scratch case survived the run: {self.case}")
        strays = sorted(set(os.listdir(ROOT)) - set(self._root_before))
        if strays:
            self.fail(f"case leaked entries into the project root: {strays}")

    # ------------------------------------------------------------------ trees
    def add(
        self,
        side: int,
        name: str,
        content: bytes = b"x",
        when: str = NEW,
        symlink_to: str | None = None,
    ) -> str:
        root = self.d1 if side == 1 else self.d2
        target = os.path.join(root, name)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        if symlink_to is None:
            with open(target, "wb") as handle:
                handle.write(content)
        else:
            os.symlink(symlink_to, target)
        stamp = _epoch(when)
        os.utime(target, (stamp, stamp), follow_symlinks=symlink_to is None)
        return target

    def add_fifo(self, side: int, name: str, when: str = NEW) -> str:
        """A fifo on disk -- rsync lists it, then refuses to transfer it."""
        root = self.d1 if side == 1 else self.d2
        target = os.path.join(root, name)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        os.mkfifo(target)
        stamp = _epoch(when)
        os.utime(target, (stamp, stamp), follow_symlinks=False)
        return target

    def add_socket(self, side: int, name: str, when: str = NEW) -> str:
        """A bound-then-closed unix socket: what a crashed service leaves behind."""
        root = self.d1 if side == 1 else self.d2
        target = os.path.join(root, name)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        handle = socket.socket(socket.AF_UNIX)
        handle.bind(target)
        handle.close()
        stamp = _epoch(when)
        os.utime(target, (stamp, stamp), follow_symlinks=False)
        return target

    def write_rc(
        self,
        starttime: str = START,
        invfile: str | None = "",
        path: str | None = None,
        drop: tuple[str, ...] = (),
        slash: bool = True,
    ) -> None:
        """Write the section the tests run against.

        ``invfile``: a path = the key is present with that value, ``None`` = the key is absent
        (an rcfile written by an older sync.py), ``""`` = present and empty (the cleared state).
        ``slash=False`` stores the dirs without their trailing slash, the way a hand-edited rcfile
        has them; the program has always added it in memory, and now has to say so in the file too.
        """
        end = "/" if slash else ""
        cfg = configparser.ConfigParser()
        cfg[".default"] = {
            "dir1": self.d1 + end,
            "dir2": self.d2 + end,
            "pwdfile": "",
            "starttime": starttime,
        }
        if invfile is not None:
            cfg[".default"]["invfile"] = invfile
        for key in drop:  # the keys an older sync.py (or a hand-edit) can leave out
            cfg[".default"].pop(key, None)
        with open(path or self.rc_path, "w", encoding="utf-8") as handle:
            cfg.write(handle)

    def starttime(self) -> str:
        cfg = configparser.ConfigParser()
        cfg.read(self.rc_path)
        return cfg[".default"]["starttime"]

    def fake_home(self) -> str:
        """A HOME inside the case dir, so a ``~/...`` argument stays inside tmp/."""
        home = os.path.join(self.case, "fakehome")
        os.makedirs(home, exist_ok=True)
        return home

    def rc_section(self, path: str | None = None) -> dict:
        """The section the tests run against, as written on disk after a run."""
        cfg = configparser.ConfigParser()
        cfg.read(path or self.rc_path)
        return dict(cfg[".default"])

    def files(self, side: int) -> list[str]:
        root = self.d1 if side == 1 else self.d2
        found = []
        for base, _dirs, names in os.walk(root):
            found += [os.path.relpath(os.path.join(base, n), root) for n in names]
        return sorted(found)

    # ----------------------------------------------------------------- runner
    def run_sync(
        self,
        answers: str = "r\ny\n",
        dryrun: bool = True,
        script: str | None = None,
        extra=(),
        home: str | None = None,
        inv=PINNED_INVENTORY,
        rc=PINNED_RCFILE,
        dirs=True,
        cwd: str | None = None,
    ) -> Result:
        """Run the program. ``inv`` and ``rc``: PINNED_* = pass -i / -r pointing inside the case
        dir, None = pass neither flag, any string = pass that value (needed to test the sentinels
        ``""`` and ``" "``). ``dirs=False`` omits the positional dirs; ``cwd`` moves the child's
        working directory -- a name given to -r is resolved against it, so a test of a bad name
        must pass ``cwd=self.case`` or its stray lands in the project root. ``dirs``: ``True`` both
        case dirs, ``False`` neither, a sequence exactly those positionals (the ``must be entered``
        exits need a run with one dir and not the other).

        ``answers`` feeds stdin, line by line, and unread lines are simply unused: the default is
        ``run`` for the plan dialog and then ``yes`` for the question the idle exit asks before it
        touches state. A test that cares about that question passes its own answer -- an unacceptable
        one is re-asked forever, and an exhausted stdin leaves with code 11 and a message, so
        ``answers=""`` is how a test stands in for cron or a closed pipe.
        """
        inv_roots: list[str] = []
        if isinstance(inv, str) and inv not in ("", " "):  # the two sentinels are not paths
            if home is not None and inv.startswith("~"):
                candidate = os.path.join(
                    home, inv.lstrip("~/")
                )  # '~' of the run, not of the harness
            else:
                candidate = os.path.expanduser(inv)
            if not os.path.isabs(candidate):
                self.fail(
                    f"refusing to run: -i {inv!r} is relative, it would resolve against "
                    "the project root"
                )
            inv_roots.append(candidate)
        rc_roots: list[str] = []
        # HOME is always the case's own, never the user's: sync.py writes the inventory on every
        # run, and a name saved in the rcfile as ~/... must not resolve against the real $HOME
        # A test that wants to look inside HOME calls fake_home() itself.
        home = self.fake_home() if home is None else home
        if os.path.commonpath([home, TMP]) != TMP:
            self.fail(f"refusing to run: HOME {home} is outside {TMP}")
        if isinstance(rc, str) and rc not in ("", " "):  # the two sentinels are not paths
            if home is not None and rc.startswith("~"):
                candidate = os.path.join(
                    home, rc.lstrip("~/")
                )  # '~' of the run, not of the harness
            else:
                candidate = os.path.expanduser(rc)
            if not os.path.isabs(candidate):
                self.fail(
                    f"refusing to run: -r {rc!r} is relative, it would resolve against "
                    "the project root"
                )
            rc_roots.append(candidate)
        for root in (self.d1, self.d2, self.rc_path, self.inv_path, *inv_roots, *rc_roots):
            if os.path.commonpath([root, TMP]) != TMP:
                self.fail(f"refusing to run: {root} is outside {TMP}")
        argv = [sys.executable, script or SRC, "-c", *extra]
        if rc is PINNED_RCFILE:
            argv += ["-r", self.rc_path]
        elif rc is not None:
            argv += ["-r", rc]
        if inv is PINNED_INVENTORY:
            argv += ["-i", self.inv_path]
        elif inv is not None:
            argv += ["-i", inv]
        if dryrun:
            argv.append("-d")
        if dirs is True:
            argv += [self.d1, self.d2]
        elif dirs is not False:
            argv += list(dirs)
        env = dict(os.environ, TMPDIR=self.case)
        env["HOME"] = home
        for var in ("LC_ALL", "LANG", "LC_CTYPE"):  # keep the listing byte-format deterministic
            env.pop(var, None)
        proc = subprocess.run(
            argv,
            input=answers,
            capture_output=True,
            text=True,
            env=env,
            cwd=cwd or ROOT,
            check=False,
        )
        return Result(proc.returncode, _strip_ansi(proc.stdout + proc.stderr), self.d1, self.d2)

    # --------------------------------------------------------------- mutants
    def mutant(self, *pairs) -> str:
        """A copy of sync.py with one or more deliberate breaks: ``mutant(old, new)`` or
        ``mutant((old1, new1), (old2, new2))``.

        Raises if a break did not land: a mutation that silently matches nothing turns a
        bite-proof test into a green lie.
        """
        if len(pairs) == 2 and all(isinstance(p, str) for p in pairs):
            pairs = (pairs,)
        with open(SRC, encoding="utf-8") as handle:
            source = handle.read()
        for old, new in pairs:
            if old not in source:
                raise AssertionError(f"mutation point not present in sync.py: {old!r}")
            source = source.replace(old, new, 1)
        path = os.path.join(self.case, "sync_mutant.py")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(source)
        return path
