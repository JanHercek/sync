# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) Jan Hercek
"""How the program speaks to rsync and to the person at the keyboard.

Three things live here because they are all about the same seam: rsync is handed an argv list and
never a string for a shell (a folder is data: "My Docs" has to work and `$(touch x)` must not), a
spec is remote only when a host stands in front of its path (a Windows drive is not a host), and a
run that could not deliver does not leave a memory of having delivered.
"""

import os
import shutil
import subprocess
import tempfile
import types
from unittest import mock

from tests.support import NEW, OLD, START, SyncCase, load_sync

REAL_RSYNC = shutil.which("rsync")


class TestRsyncIsGivenArgvNotAShell(SyncCase):
    """The two folder names used to travel inside a shell string, so a space split them in two
    and a `$()` in a name was run. The names are data: they go to rsync as one argv each."""

    def test_a_folder_name_with_a_space_syncs(self):
        left = os.path.join(self.case, "My Docs")
        right = os.path.join(self.case, "Other Dir")
        os.makedirs(left)
        os.makedirs(right)
        with open(os.path.join(left, "a b.txt"), "wb") as handle:
            handle.write(b"x")
        self.write_rc()
        res = self.run_sync(dryrun=False, answers="r\n", dirs=[left, right])
        self.assertEqual(0, res.rc, res.out)
        self.assertEqual(
            ["a b.txt"], os.listdir(right), f"a space must not split the name: {res.out}"
        )

    def test_a_folder_name_of_shell_metacharacters_runs_nothing(self):
        """The name is the payload: a hand-written rcfile or a colleague's tree can hold one."""
        mine = os.path.join(self.case, "$(touch marker); x")
        os.makedirs(mine)
        with open(os.path.join(mine, "f.txt"), "wb") as handle:
            handle.write(b"x")
        self.write_rc()
        res = self.run_sync(dryrun=False, answers="r\n", dirs=[mine, self.d2])
        self.assertEqual(0, res.rc, res.out)
        self.assertFalse(
            os.path.exists(os.path.join(self.case, "marker")),
            f"the folder name was executed, not passed: {res.out}",
        )
        self.assertEqual(["f.txt"], os.listdir(self.d2), res.out)

    def test_the_options_reach_rsync_as_separate_arguments(self):
        """One item per option: quoting a whole command was how the space and the `$()` got in."""
        self.add(2, "a/new.txt", when=NEW)
        self.write_rc()
        args = types.SimpleNamespace(
            dir1=self.d1 + "/",
            dir2=self.d2 + "/",
            invfile=self.inv_path,
            section=".default",
            oldstarttime=START,
            dir1name=self.d1 + "/",
            dir2name=self.d2 + "/",
            verbose=False,
            nfiles=10,
            dryrun=False,
            pwdfile="",
        )
        sync = load_sync()
        plan = sync.Plan(args)
        captured = []

        def fake_run(cmd, **_kwargs):
            captured.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        plan.prepare()
        self.assertEqual(["a/new.txt"], sorted(plan.addto1), "fixture: one name to carry")
        saved, tempfile.tempdir = tempfile.tempdir, self.case
        try:
            with mock.patch.object(subprocess, "run", side_effect=fake_run):
                plan._execute_rsync(sync.Mode.ADD, self.d2 + "/", self.d1 + "/", plan.addto1)
        finally:
            tempfile.tempdir = saved
        self.assertTrue(captured, "rsync was never asked")
        for cmd in captured:
            self.assertIsInstance(cmd, list, f"argv, never a shell string: {cmd!r}")
            self.assertEqual("rsync", cmd[0])
            self.assertTrue(
                any(item.startswith("--files-from=") for item in cmd),
                f"the names belong in the --files-from file: {cmd}",
            )
            self.assertTrue(any(item.startswith("--recursive") for item in cmd), cmd)


class TestARefusedPassSavesNoMemory(SyncCase):
    def memory_bytes(self) -> bytes:
        """The memories as written on disk, for a before/after of one run."""
        with open(self.inv_path, "rb") as handle:
            return handle.read()

    """A pass that transferred nothing used to be written to the memories anyway, and the clock
    moved past the files that never arrived: the next run then read them as stale and deleted the
    only copy. A run that failed leaves both files of state exactly as they were."""

    def test_a_failed_copy_leaves_the_clock_and_the_memories_alone(self):
        self.add(1, "a/keep.txt")
        self.add(2, "a/keep.txt")
        self.write_rc()
        self.run_sync(dryrun=False, answers="r\ny\n")  # the establishing run
        self.assertTrue(os.path.exists(self.inv_path), "the fixture must have left memories")
        clock, memories = self.starttime(), self.memory_bytes()
        self.add(1, "precious.txt", b"the only copy", when=NEW)  # straight into d2
        os.chmod(self.d2, 0o500)  # no write for rsync's receiver: the pass cannot land
        self.addCleanup(os.chmod, self.d2, 0o755)
        res = self.run_sync(dryrun=False, answers="r\ny\n")
        self.assertNotEqual(0, res.rc, f"a refused copy must not report success: {res.out}")
        self.assertTrue(res.has("raised error"), res.out)
        self.assertEqual(clock, self.starttime(), "the clock may not pass what was never delivered")
        self.assertEqual(
            memories,
            self.memory_bytes(),
            "the memories may not forget what the failed pass did not deliver",
        )
        os.chmod(self.d2, 0o755)
        again = self.run_sync(dryrun=False, answers="r\n")
        self.assertEqual(0, again.rc, again.out)
        self.assertTrue(
            os.path.exists(os.path.join(self.d2, "precious.txt")),
            f"the retry has to deliver what the failed run promised: {again.out}",
        )


class TestAnEmptiedSideKeepsItsOwnFolder(SyncCase):
    """Emptying a side cleans the folders it left behind -- and stops at the folder the user
    named. Removing that one takes a mount point, a symlink and the user's permission to retry."""

    def test_the_folders_a_run_empties_go_and_the_synced_folder_stays(self):
        for name in (
            "a/keep.txt",
            "sub/deep.txt",
        ):  # older than the clock: a peer's loss is a delete
            self.add(1, name, when=OLD)
            self.add(2, name, when=OLD)
        self.write_rc()
        self.run_sync(dryrun=False, answers="r\ny\n")  # both sides remember both files
        for name in ("a/keep.txt", "sub/deep.txt"):  # the user wipes the second side by hand
            os.remove(os.path.join(self.d2, name))
        res = self.run_sync(dryrun=False, answers="r\n")
        self.assertFalse(os.path.exists(os.path.join(self.d1, "a/keep.txt")), res.out)
        self.assertTrue(
            os.path.isdir(self.d1), f"the synced folder is not ours to remove: {res.out}"
        )
        self.assertTrue(os.path.isdir(self.d2), res.out)
        self.assertFalse(
            os.path.exists(os.path.join(self.d1, "sub")),
            "the folder the run emptied does go away -- that part of the rule still bites",
        )


class TestSpeakingToTheOutsideWorld(SyncCase):
    """The three places where a name from outside the program decides what runs or is read."""

    def test_an_older_rsync_banner_is_still_understood(self):
        """`rsync -V` puts the protocol behind a different word per build: 3.1.3 says
        `protocol 31`, 3.4.1 says `protocol version 32`. Reading a token position made the older
        line an IndexError before a single file was looked at."""
        binding = os.path.join(self.case, "rsync")
        with open(binding, "w", encoding="utf-8") as handle:
            handle.write(
                "#!/bin/sh\n"
                'case "$1" in -V|--version) echo "rsync  version 3.1.3  protocol 31"; exit 0;;\n'
                "esac\n"
                f'exec {REAL_RSYNC} "$@"\n'
            )
        os.chmod(binding, 0o755)
        self.write_rc()
        with mock.patch.dict(os.environ, {"PATH": self.case + os.pathsep + os.environ["PATH"]}):
            res = self.run_sync()
        self.assertTrue(res.has("rsync:3.1.3pv31"), f"the banner was misread: {res.out}")
        self.assertEqual(0, res.rc, res.out)

    def test_the_plan_answer_is_read_without_case(self):
        """ "RUN" is the same answer as "run": a capital used to re-ask the question forever, and
        a run with no keyboard left on code 11 without doing the work."""
        self.add(1, "a/new.txt", when=NEW)
        self.write_rc()
        res = self.run_sync(dryrun=False, answers="Run\n")
        self.assertEqual(0, res.rc, res.out)
        self.assertTrue(
            os.path.exists(os.path.join(self.d2, "a/new.txt")),
            f"the answer was not understood: {res.out}",
        )

    def test_a_spec_is_remote_only_when_a_host_stands_in_front(self):
        """rsync reaches a peer through `rsync://`, `host::mod` and `user@host:path`; a colon
        inside a local path, or a Windows drive letter, is nobody's host."""
        isremote = load_sync().isremote
        for peer in (
            "rsync://user@nasbox/mod/",
            "nasbox::share/",
            "user@host:/srv/data/",
            "host:d/",
        ):
            self.assertTrue(isremote(peer), f"{peer} is a peer, not a folder")
        for local in ("C:/Users/me/proj/", "/home/me/a:/b/", "/srv/data/", "proj/data/"):
            self.assertFalse(isremote(local), f"{local} is a folder on this machine")
