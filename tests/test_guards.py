# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) Jan Hercek
"""The listing guards: a plan that names a file which is not there, or names a symlink,
must say so.

Every guard has a matching mutant test: with the guard removed the test must go red,
otherwise the guard is decoration.
"""

import contextlib
import io
import os
import subprocess
import sys
import types
from unittest import mock

from tests.support import NEW, OLD, SyncCase, load_sync

LINK_GUARD_OFF = ('if flist[0][0] == "l":', "if False:")
SPECIAL_GUARD_OFF = ('if flist[0][0] in ("p", "s", "b", "c"):', "if False:")
DEVICE_TYPES_DROPPED = ('if flist[0][0] in ("p", "s", "b", "c"):', 'if flist[0][0] in ("p", "s"):')
ESCAPE_GUARD_OFF = (r'if "\\#" in flist[4]:', "if False:")
MISSING_WARN_OFF = ('self._warn_untrusted(missing, "name(s) not found for deletion", dir2)', "pass")


class TestGuard1EscapedNames(SyncCase):
    """rsync escapes bytes it cannot print (``\\#375``); such a key is not a path."""

    NAME = "bad\udcff.txt"  # raw 0xFF on disk -> rsync lists it as bad\#377.txt

    def _fixture(self):
        self.add(1, "a/keep.txt", when=NEW)
        self.add(2, "a/keep.txt", when=NEW)
        self.add(2, "a/" + self.NAME, when=OLD)
        self.write_rc()

    def test_escaped_name_is_reported_and_never_planned(self):
        self._fixture()
        res = self.run_sync()
        self.assertTrue(any("escaped by rsync" in w for w in res.warnings()), res.out)
        self.assertEqual(
            [], res.names("delete", 2), "an escaped name must never reach the delete list"
        )

    def test_check_bites_when_the_guard_is_removed(self):
        self._fixture()
        res = self.run_sync(script=self.mutant(ESCAPE_GUARD_OFF))
        planned = res.names("delete", 2)
        self.assertEqual(1, len(planned), f"mutant should plan the bogus name: {planned}")
        self.assertTrue(planned[0].startswith("a/bad"), planned[0])
        self.assertFalse(
            os.path.exists(os.path.join(self.d2, planned[0])),
            "the point: the planned name is not a file on disk",
        )


class TestGuard2MissingTarget(SyncCase):
    """Defence in depth: a planned deletion whose file ``os.path.exists()`` cannot see.

    The dangling symlink that triggers it is already filtered by the link guard, so
    these cases remove that guard to reach the code path at all.
    """

    def _fixture(self):
        self.add(1, "a/keep.txt", when=NEW)
        self.add(2, "a/keep.txt", when=NEW)
        self.add(2, "a/ghost.txt", when=OLD, symlink_to="nowhere.txt")
        self.write_rc()

    def test_missing_target_is_reported_instead_of_skipped_in_silence(self):
        self._fixture()
        res = self.run_sync(script=self.mutant(LINK_GUARD_OFF))
        self.assertEqual(["a/ghost.txt"], res.names("delete", 2), res.out)
        self.assertTrue(any("not found for deletion" in w for w in res.warnings()), res.out)

    def test_check_bites_when_the_warning_is_removed(self):
        self._fixture()
        res = self.run_sync(script=self.mutant(LINK_GUARD_OFF, MISSING_WARN_OFF))
        self.assertEqual(
            [],
            res.warnings(),
            "mutant stayed silent, so the original warning is what this test measures",
        )

    def test_dangling_link_never_reaches_the_plan_and_the_tree_converges_H7(self):
        self._fixture()
        res = self.run_sync()
        self.assertEqual({}, res.plan(), "a link must not be planned for deletion")
        self.assertTrue(res.idle(), res.out)
        self.assertTrue(any("symlink" in w for w in res.warnings()), res.out)
        self.assertFalse(any("not found for deletion" in w for w in res.warnings()), res.out)


class TestGuard3DeleteThatDoesNotDelete(SyncCase):
    """``os.remove`` that leaves the file behind must not be reported as success."""

    def _fixture(self):
        self.add(1, "a/keep.txt", when=NEW)
        self.add(2, "a/gone.txt", when=OLD)
        self.write_rc()

    def test_undeletable_file_is_reported(self):
        self._fixture()
        res = self.run_sync(dryrun=False, script=self.mutant("os.remove(dname)", "pass"))
        self.assertTrue(any("still present after deletion" in w for w in res.warnings()), res.out)
        self.assertTrue(any("gone.txt" in w for w in res.out.splitlines()), res.out)

    def test_clean_run_reports_nothing(self):
        self._fixture()
        res = self.run_sync(dryrun=False)
        self.assertEqual([], res.warnings(), res.out)
        self.assertEqual(
            ["a/keep.txt"],
            self.files(2),
            f"stale file must be gone, the shared one copied in\n{res.out}",
        )


class TestGuard4Symlinks(SyncCase):
    """Symlinks are not synced: dropped at listing time and reported."""

    def _fixture(self):
        self.add(1, "a/keep.txt", when=NEW)
        self.add(2, "a/keep.txt", when=NEW)
        self.add(1, "a/good.link", when=NEW, symlink_to="keep.txt")
        self.add(2, "a/dead.link", when=NEW, symlink_to="nowhere.txt")
        self.add(2, "a/escape.link", when=NEW, symlink_to="/etc/passwd")
        self.write_rc()

    def test_links_are_ignored_and_reported(self):
        self._fixture()
        res = self.run_sync()
        self.assertTrue(any("symlink(s) ignored" in w for w in res.warnings()), res.out)
        for kind in ("add", "update", "delete"):
            for side in (1, 2):
                names = res.names(kind, side)
                self.assertEqual(
                    [n for n in names if not n.endswith(".link")],
                    names,
                    f"{kind}/{side} must not name a link: {names}",
                )
        self.assertEqual({}, res.plan(), res.out)

    def test_check_bites_when_the_link_guard_is_removed(self):
        self._fixture()
        res = self.run_sync(script=self.mutant(LINK_GUARD_OFF))
        planned = res.names("add", 2) + res.names("delete", 2) + res.names("update", 2)
        self.assertTrue(
            any(n.endswith("good.link") for n in planned),
            f"without the guard the links should be back in the plan: {planned}",
        )

    def test_link_pointing_outside_the_tree_is_never_synced(self):
        self._fixture()
        res = self.run_sync()
        self.assertFalse(
            any("escape.link" in ln and "rsync" in ln for ln in res.out.splitlines()),
            "no rsync command may carry a link that points outside the tree",
        )
        self.assertTrue(res.idle(), res.out)

    def test_real_file_is_propagated_over_a_link_on_the_other_side(self):
        self.add(1, "a/x.txt", b"real content", when=NEW)
        self.add(2, "a/x.txt", when=NEW, symlink_to="whoever.txt")
        self.write_rc()
        res = self.run_sync()
        self.assertEqual(
            ["a/x.txt"],
            res.names("add", 2),
            "a link is invisible, so the real file must be pushed over it",
        )

    def test_links_do_not_disable_normal_work(self):
        self._fixture()
        self.add(2, "a/new.txt", when=NEW)  # a genuine addition, next to three links
        res = self.run_sync()
        self.assertEqual(["a/new.txt"], res.names("add", 1), res.out)


class TestGuard5NonRegular(SyncCase):
    """Fifos and sockets are not synced: rsync lists them, then skips them as non-regular files,
    so each would sit in the plan forever as a one-sided entry and be deleted as a stale one. Guarded the same way as links.
    """

    def _fixture(self):
        self.add(1, "a/keep.txt", b"same")
        self.add(2, "a/keep.txt", b"same")
        self.fifo = self.add_fifo(2, "a/pipe", when=OLD)  # older than starttime, one side only
        self.sock = self.add_socket(2, "a/service.sock", when=OLD)
        self.write_rc()

    def test_non_regular_files_are_ignored_and_reported(self):
        self._fixture()
        res = self.run_sync()
        self.assertTrue(any("non-regular file(s) ignored" in w for w in res.warnings()), res.out)
        self.assertEqual({}, res.plan(), res.out)
        self.assertTrue(res.idle(), res.out)

    def test_the_socket_and_the_fifo_survive_the_run(self):
        """The point of the guard: these are the files os.remove() would have destroyed."""
        self._fixture()
        res = self.run_sync(dryrun=False)
        self.assertEqual(0, res.rc, res.out)
        self.assertTrue(os.path.exists(self.fifo), "the fifo must still be there: " + res.out)
        self.assertTrue(os.path.exists(self.sock), "the socket must still be there: " + res.out)

    def test_check_bites_when_the_guard_is_removed(self):
        """Without it the two names reach the delete list and really are removed from disk."""
        self._fixture()
        res = self.run_sync(dryrun=False, script=self.mutant(SPECIAL_GUARD_OFF))
        planned = res.names("delete", 2)
        self.assertIn("a/pipe", planned, f"mutant should plan the fifo for deletion: {planned}")
        self.assertIn("a/service.sock", planned, f"mutant should plan the socket: {planned}")
        self.assertFalse(os.path.exists(self.fifo), "the guard is the only thing saving it")
        self.assertFalse(os.path.exists(self.sock), "the guard is the only thing saving it")

    def test_non_regular_files_do_not_disable_normal_work(self):
        self._fixture()
        self.add(2, "a/new.txt", when=NEW)
        res = self.run_sync()
        self.assertEqual(["a/new.txt"], res.names("add", 1), res.out)


class TestGuard6DeviceTypes(SyncCase):
    """The half of the non-regular-file guard that no fixture can reach without root: block and
    character devices. `check_output` is patched, so the **real** parser runs over a
    fabricated rsync listing -- no rsync, no `mknod`, nothing written to disk.

    Lines are in rsync's ls-style format: mode, size, date, time, name. The first line is the
    base directory, which the parser drops before its own type checks.
    """

    BASE = b"drwxr-xr-x             40 2030-01-01 00:00:00 dir\n"

    def parse(self, listing: bytes, script=None):
        sync = load_sync(script)
        # a real Plan over stub args: _files_list calls the parser's own helpers (_size_of,
        # _warn_untrusted), and a Plan hands them over bound -- nothing bolted onto a fake self
        plan = sync.Plan(types.SimpleNamespace(pwdfile="", nfiles=sys.maxsize))
        printed = io.StringIO()
        with (
            contextlib.redirect_stdout(printed),
            mock.patch.object(subprocess, "check_output", return_value=self.BASE + listing),
        ):
            planned = plan._files_list("somedir/")
        return planned, printed.getvalue()

    def test_block_and_character_devices_are_dropped_and_reported(self):
        planned, out = self.parse(
            b"brw-rw----            8,0 2020-01-02 03:04:05 dir/blockdev\n"
            b"crw-rw-rw-            1,3 2020-01-02 03:04:05 dir/nulldev\n"
        )
        self.assertEqual({}, planned, "a device node must never be planned as a file")
        self.assertIn("non-regular file(s) ignored", out)
        self.assertIn("dir/blockdev", out)
        self.assertIn("dir/nulldev", out)

    def test_a_grouped_device_size_cannot_shift_a_name_into_the_plan(self):
        """`8, 0` carries a space, which would move every later column one place left.

        The guard decides on the mode character alone, before any other field is read, so the
        malformed name is dropped rather than reaching the plan as a path.
        """
        planned, out = self.parse(b"brw-rw----          8, 0 2020-01-02 03:04:05 dir/blockdev\n")
        self.assertEqual({}, planned, out)
        self.assertIn("non-regular file(s) ignored", out)

    def test_every_special_type_is_dropped_and_only_the_real_file_survives(self):
        planned, out = self.parse(
            b"-rw-r--r--         20,427 2030-01-01 00:00:00 dir/regular.bin\n"
            b"lrwxrwxrwx              0 2020-01-02 03:04:05 dir/link\n"
            b"prw-rw-r--              0 2020-01-02 03:04:05 dir/pipe\n"
            b"srwxrwxr-x              0 2020-01-02 03:04:05 dir/sock\n"
            b"brw-rw----            8,0 2020-01-02 03:04:05 dir/blockdev\n"
            b"crw-rw-rw-            1,3 2020-01-02 03:04:05 dir/nulldev\n"
        )
        self.assertEqual(["dir/regular.bin"], list(planned), out)
        self.assertEqual(
            ("2030-01-01 00:00:00", 20427),
            planned["dir/regular.bin"],
            "the grouped size must be parsed, not fatal",
        )
        self.assertIn("symlink(s) ignored", out)
        self.assertIn("non-regular file(s) ignored", out)

    def test_check_bites_when_the_guard_is_removed(self):
        planned, _out = self.parse(
            b"crw-rw-rw-            1,3 2020-01-02 03:04:05 dir/nulldev\n",
            script=self.mutant(SPECIAL_GUARD_OFF),
        )
        self.assertIn(
            "dir/nulldev",
            planned,
            "without the guard the device is back in the plan, and deletable",
        )

    def test_check_bites_when_the_device_types_are_dropped_from_the_tuple(self):
        """The tuple itself is the requirement: narrowing it back to ("p", "s") must be caught."""
        planned, _out = self.parse(
            b"brw-rw----            8,0 2020-01-02 03:04:05 dir/blockdev\n"
            b"crw-rw-rw-            1,3 2020-01-02 03:04:05 dir/nulldev\n",
            script=self.mutant(DEVICE_TYPES_DROPPED),
        )
        self.assertEqual(
            ["dir/blockdev", "dir/nulldev"],
            sorted(planned),
            "both device types must be planned again, or the tuple is decoration",
        )


class TestNoFalsePositives(SyncCase):
    def test_quiet_tree_produces_no_warnings(self):
        self.add(1, "a/x.txt", b"same")
        self.add(2, "a/x.txt", b"same")
        self.write_rc()
        res = self.run_sync()
        self.assertEqual([], res.warnings(), res.out)
