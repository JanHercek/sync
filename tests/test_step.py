# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) Jan Hercek
"""Step-mode dialogs: which answer triggers which mode, measured not assumed.

Nothing but this file and the move classes of ``test_moves.py`` drives a dialog, so together they are
the only proof that each answer still triggers the mode it claims to trigger (``Mode.ADD`` /
``Mode.UPD`` / ``Mode.DEL``, and ``Mode.MOV`` there).

Three measured facts shape these tests:
  * each pass offers one mode-specific answer -- ``purge`` on add, ``exchange`` on update, ``copy``
    on delete; a move offers two, ``revert`` and ``exchange``, pinned in ``test_moves.py``;
  * an answer that is not offered is re-asked, so it cannot trigger a transfer — the tests that
    used to assume ``p`` works on a delete pass were wrong;
  * ``purge`` and ``exchange`` are destructive by design (they delete the source, and they write
    the older copy over the newer one), so both are pinned here: a mis-wired mode must not be able
    to turn one into the other unnoticed.
"""

import datetime
import os

from tests.support import LATER, NEW, OLD, START, SyncCase, load_sync


def stamp(text):
    return datetime.datetime.strptime(text, "%Y-%m-%d %H:%M:%S").timestamp()


def bytes_of(path):
    with open(path, "rb") as handle:
        return handle.read()


class TestModeIsAnEnum(SyncCase):
    """The modes are a real enum, not ints wearing a hat (that is the point of the swap)."""

    def test_a_bare_int_is_not_a_mode(self):
        sync = load_sync()
        self.assertNotEqual(1, sync.Mode.ADD, "an int must not pass for a mode anymore")
        self.assertEqual("Mode.ADD", str(sync.Mode.ADD))
        with self.assertRaises(TypeError):
            sync.Mode.ADD + 1  # plain Enum refuses arithmetic

    def test_the_three_modes_are_distinct_members(self):
        sync = load_sync()
        self.assertEqual(3, len({sync.Mode.ADD, sync.Mode.UPD, sync.Mode.DEL}))


class TestStepDeletePass(SyncCase):
    """Two stale files, one per side: a delete pass on each side."""

    GROUP_PROMPT = "(yes,no,copy,info,step,quit)"

    def _stale_pair(self):
        self.add(2, "a/stale.txt", b"stale2\n", when=OLD)  # older than starttime -> delete from d2
        self.add(1, "b/stale.txt", b"stale1\n", when=OLD)  # ... -> delete from d1
        self.write_rc()

    def _step(self, answers, extra=(), script=None):
        """'s' at the main dialog turns confirmations on; then one answer per prompt."""
        return self.run_sync(answers="s\n" + answers, dryrun=False, extra=extra, script=script)

    def test_yes_deletes_on_both_sides_and_removes_the_empty_dirs(self):
        self._stale_pair()
        res = self._step("y\ny\n")
        self.assertEqual(0, res.rc, res.out)
        self.assertFalse(os.path.exists(os.path.join(self.d1, "b/stale.txt")), res.out)
        self.assertFalse(os.path.exists(os.path.join(self.d2, "a/stale.txt")), res.out)
        self.assertEqual([], os.listdir(self.d1), "the emptied dir should go too")
        self.assertEqual([], os.listdir(self.d2), res.out)

    def test_no_keeps_both_files(self):
        self._stale_pair()
        res = self._step("n\nn\n")
        self.assertEqual(0, res.rc, res.out)
        self.assertTrue(os.path.exists(os.path.join(self.d1, "b/stale.txt")), res.out)
        self.assertTrue(os.path.exists(os.path.join(self.d2, "a/stale.txt")), res.out)

    def test_copy_spares_the_file_touches_it_and_copies_it_across(self):
        self._stale_pair()
        res = self._step("y\nc\n")
        self.assertEqual(0, res.rc, res.out)
        self.assertFalse(
            os.path.exists(os.path.join(self.d1, "b/stale.txt")), "first pass said yes"
        )
        kept = os.path.join(self.d2, "a/stale.txt")
        self.assertTrue(os.path.exists(kept), "'copy' must not delete: " + res.out)
        self.assertGreater(os.path.getmtime(kept), stamp(START), "'copy' must touch it")
        self.assertTrue(
            os.path.exists(os.path.join(self.d1, "a/stale.txt")),
            "'copy' means it lands on the other side: " + res.out,
        )

    def test_copy_with_notouch_keeps_the_old_timestamp(self):
        """-t disables the touch, so the preserved file stays older than starttime."""
        self._stale_pair()
        res = self._step("y\nc\n", extra=("-t",))
        self.assertEqual(0, res.rc, res.out)
        for path in (os.path.join(self.d2, "a/stale.txt"), os.path.join(self.d1, "a/stale.txt")):
            self.assertTrue(os.path.exists(path), path + " missing: " + res.out)
            self.assertLess(os.path.getmtime(path), stamp(START), path + " should not be touched")

    def test_quit_stops_before_any_deletion(self):
        self._stale_pair()
        res = self._step("q\n")
        self.assertTrue(os.path.exists(os.path.join(self.d1, "b/stale.txt")), res.out)
        self.assertTrue(os.path.exists(os.path.join(self.d2, "a/stale.txt")), res.out)

    def test_info_lists_the_files_and_asks_the_same_group_again(self):
        self._stale_pair()
        res = self._step("i\ny\ny\n")
        self.assertEqual(0, res.rc, res.out)
        self.assertEqual(
            3,
            res.out.count(self.GROUP_PROMPT),
            "info re-asks the first group, then one ask each: " + res.out,
        )
        self.assertFalse(os.path.exists(os.path.join(self.d1, "b/stale.txt")), res.out)
        self.assertFalse(os.path.exists(os.path.join(self.d2, "a/stale.txt")), res.out)

    def test_an_answer_that_is_not_offered_cannot_delete(self):
        """'purge' is not offered on a delete pass: it must be re-asked, not obeyed."""
        self._stale_pair()
        res = self._step("p\nn\nn\n")
        self.assertEqual(0, res.rc, res.out)
        self.assertEqual(3, res.out.count(self.GROUP_PROMPT), res.out)
        self.assertTrue(os.path.exists(os.path.join(self.d1, "b/stale.txt")), res.out)
        self.assertTrue(os.path.exists(os.path.join(self.d2, "a/stale.txt")), res.out)

    def test_mutant_wrong_mode_for_copy_is_caught(self):
        """If 'copy' ran the delete branch it aimed at the empty side and copied nothing.

        Measured: the doomed file survives and the deletion guard reports a name it cannot find --
        the guard firing on a real path, not a fixture artifact.
        """
        self._stale_pair()
        res = self._step(
            "y\nc\n",
            script=self.mutant(
                "self._execute_rsync(Mode.ADD, dir2, dir1, lst)",
                "self._execute_rsync(Mode.DEL, dir2, dir1, lst)",
            ),
        )
        self.assertTrue(
            res.has("not found for deletion"),
            "mutant should have aimed the delete at the empty side: " + res.out,
        )
        self.assertFalse(
            os.path.exists(os.path.join(self.d1, "a/stale.txt")), "no copy may happen: " + res.out
        )


class TestStepAddPass(SyncCase):
    """One fresh file in d2: an add pass into d1."""

    GROUP_PROMPT = "(yes,no,purge,info,step,quit)"

    def _fresh(self):
        self.add(2, "n/new.txt", b"fresh\n", when=NEW)
        self.write_rc()

    def _step(self, answers, script=None):
        return self.run_sync(answers="s\n" + answers, dryrun=False, script=script)

    def test_yes_copies_the_file_across_keeping_its_time(self):
        self._fresh()
        res = self._step("y\n")
        self.assertEqual(0, res.rc, res.out)
        got = os.path.join(self.d1, "n/new.txt")
        self.assertTrue(os.path.exists(got), res.out)
        self.assertEqual(b"fresh\n", bytes_of(got))
        self.assertAlmostEqual(
            stamp(NEW), os.path.getmtime(got), delta=2, msg="--times must carry the mtime across"
        )

    def test_purge_destroys_the_source_without_copying(self):
        """Documented, not endorsed: 'purge' means delete on the source instead of copying."""
        self._fresh()
        res = self._step("p\n")
        self.assertEqual(0, res.rc, res.out)
        self.assertFalse(os.path.exists(os.path.join(self.d2, "n/new.txt")), res.out)
        self.assertFalse(
            os.path.exists(os.path.join(self.d1, "n/new.txt")),
            "purge must not copy as a side effect: " + res.out,
        )

    def test_copy_is_not_offered_on_an_add_pass(self):
        self._fresh()
        res = self._step("c\nn\n")
        self.assertEqual(0, res.rc, res.out)
        self.assertEqual(2, res.out.count(self.GROUP_PROMPT), res.out)
        self.assertFalse(os.path.exists(os.path.join(self.d1, "n/new.txt")), res.out)
        self.assertTrue(os.path.exists(os.path.join(self.d2, "n/new.txt")), res.out)

    def test_mutant_wrong_mode_for_purge_is_caught(self):
        """If 'purge' ran the add branch it would copy instead of destroying."""
        self._fresh()
        res = self._step(
            "p\n",
            script=self.mutant(
                "self._execute_rsync(Mode.DEL, dir2, dir1, lst)",
                "self._execute_rsync(Mode.ADD, dir2, dir1, lst)",
            ),
        )
        self.assertTrue(
            os.path.exists(os.path.join(self.d2, "n/new.txt")),
            "mutant should have copied instead of purging: " + res.out,
        )

    def test_mutant_losing_times_is_caught(self):
        """The options arm is load-bearing: without --times the copy arrives with today's mtime.

        (Dropping --recursive from that arm changes nothing -- --files-from lists plain files, so
        rsync never has to recurse. That is why this mutant breaks the flag that does matter.)
        """
        self._fresh()
        res = self._step(
            "y\n",
            script=self.mutant(
                'options += ["--recursive", "--links", "--times"]',
                'options += ["--recursive", "--links"]',
            ),
        )
        got = os.path.join(self.d1, "n/new.txt")
        self.assertTrue(os.path.exists(got), res.out)
        self.assertLess(
            os.path.getmtime(got),
            stamp(NEW),
            "without --times the copy must not carry the source mtime: " + res.out,
        )


class TestStepUpdatePass(SyncCase):
    """Same name both sides, d2 newer: one update pass into d1."""

    def _pair(self):
        self.add(1, "x.txt", b"old\n", when=OLD)
        self.add(2, "x.txt", b"new\n", when=LATER)
        self.write_rc()

    def _step(self, answers, script=None):
        return self.run_sync(answers="s\n" + answers, dryrun=False, script=script)

    def _read(self, side):
        return bytes_of(os.path.join(self.d1 if side == 1 else self.d2, "x.txt"))

    def test_yes_updates_the_older_side(self):
        self._pair()
        res = self._step("y\n")
        self.assertEqual(0, res.rc, res.out)
        self.assertEqual(b"new\n", self._read(1), res.out)
        self.assertEqual(b"new\n", self._read(2), res.out)

    def test_exchange_writes_the_older_copy_over_the_newer_one(self):
        """Documented, not endorsed: 'exchange' reverses the direction, not the winner.

        rsync is run here without --update — the plan chose the winner, and the dialog answer
        overrides it. The newer content is lost, on both sides.
        """
        self._pair()
        res = self._step("e\n")
        self.assertEqual(0, res.rc, res.out)
        self.assertEqual(b"old\n", self._read(2), "exchange overwrote the newer side: " + res.out)
        self.assertEqual(b"old\n", self._read(1), res.out)

    def test_no_leaves_both_copies_alone(self):
        self._pair()
        res = self._step("n\n")
        self.assertEqual(0, res.rc, res.out)
        self.assertEqual(b"old\n", self._read(1), res.out)
        self.assertEqual(b"new\n", self._read(2), res.out)

    def test_mutant_wrong_mode_for_exchange_is_caught(self):
        """If 'exchange' ran the delete branch it would remove the file instead of copying."""
        self._pair()
        res = self._step(
            "e\n",
            script=self.mutant(
                "self._execute_rsync(Mode.UPD, dir2, dir1, lst)",
                "self._execute_rsync(Mode.DEL, dir2, dir1, lst)",
            ),
        )
        self.assertFalse(
            os.path.exists(os.path.join(self.d2, "x.txt")),
            "mutant should have deleted it: " + res.out,
        )


class TestStepPerFile(SyncCase):
    """Answer 'step' to a group dialog, then one answer per file."""

    FILE_PROMPT = "(yes,no,copy,quit)"

    def _stale_pair(self):
        self.add(2, "a/stale.txt", b"stale2\n", when=OLD)
        self.add(1, "b/stale.txt", b"stale1\n", when=OLD)
        self.write_rc()

    def _step_files(self, answers, extra=()):
        return self.run_sync(answers="s\ns\n" + answers, dryrun=False, extra=extra)

    def test_yes_deletes_each_named_file(self):
        self._stale_pair()
        res = self._step_files("y\ns\ny\n")
        self.assertEqual(0, res.rc, res.out)
        self.assertEqual(2, res.out.count(self.FILE_PROMPT), res.out)
        self.assertFalse(os.path.exists(os.path.join(self.d1, "b/stale.txt")), res.out)
        self.assertFalse(os.path.exists(os.path.join(self.d2, "a/stale.txt")), res.out)

    def test_no_keeps_each_named_file(self):
        self._stale_pair()
        res = self._step_files("n\ns\nn\n")
        self.assertEqual(0, res.rc, res.out)
        self.assertTrue(os.path.exists(os.path.join(self.d1, "b/stale.txt")), res.out)
        self.assertTrue(os.path.exists(os.path.join(self.d2, "a/stale.txt")), res.out)

    def test_copy_spares_and_duplicates_every_file(self):
        self._stale_pair()
        res = self._step_files("c\ns\nc\n")
        self.assertEqual(0, res.rc, res.out)
        for side, root in (("d1", self.d1), ("d2", self.d2)):
            for name in ("a/stale.txt", "b/stale.txt"):
                path = os.path.join(root, name)
                self.assertTrue(os.path.exists(path), side + " lost " + name + ": " + res.out)
                self.assertGreater(
                    os.path.getmtime(path), stamp(START), path + " should be touched"
                )

    def test_copy_with_notouch_keeps_the_old_timestamps(self):
        self._stale_pair()
        res = self._step_files("c\ns\nc\n", extra=("-t",))
        self.assertEqual(0, res.rc, res.out)
        for root in (self.d1, self.d2):
            for name in ("a/stale.txt", "b/stale.txt"):
                path = os.path.join(root, name)
                self.assertTrue(os.path.exists(path), path + " missing: " + res.out)
                self.assertLess(
                    os.path.getmtime(path), stamp(START), path + " should not be touched"
                )

    def test_purge_is_not_offered_per_file_on_a_delete_pass(self):
        self._stale_pair()
        res = self._step_files("p\nn\ns\nn\n")
        self.assertEqual(0, res.rc, res.out)
        self.assertEqual(3, res.out.count(self.FILE_PROMPT), res.out)
        self.assertTrue(os.path.exists(os.path.join(self.d1, "b/stale.txt")), res.out)
        self.assertTrue(os.path.exists(os.path.join(self.d2, "a/stale.txt")), res.out)


class TestStepNarrationNeedsVerbose(SyncCase):
    """``-v`` is what makes the step dialogs say which pass they are doing.

    Measured 2026-10-21: not one step test passed ``-v``, so every ``if self.args.verbose`` message
    inside ``_step_into_dirs`` and ``_local_touch`` was dead code and could have been deleted with
    the suite green. Both tests below do the same work and differ only in the flag, so the pair says
    the narration is real *and* is what the flag buys.
    """

    ANSWERS = "s\nn\ny\ny\n"  # step at the plan, ignore the add pass, do the delete pass

    def _two_passes(self):
        self.add(2, "a/new.txt", b"abc", when=NEW)  # an add pass, answered "no"
        self.add(1, "a/gone.txt", b"x", when=OLD)  # a delete pass, answered "yes"
        self.write_rc()

    def _assert_the_same_work(self, res):
        self.assertEqual(0, res.rc, res.out)
        self.assertFalse(
            os.path.exists(os.path.join(self.d1, "a/new.txt")),
            f"the add pass was answered 'no', so nothing may have been copied\n{res.out}",
        )
        self.assertFalse(
            os.path.exists(os.path.join(self.d1, "a/gone.txt")),
            f"the delete pass was answered 'yes', so the file must be gone\n{res.out}",
        )

    def test_a_step_run_with_v_names_the_pass_it_is_on(self):
        self._two_passes()
        res = self.run_sync(dryrun=False, extra=("-v",), answers=self.ANSWERS)
        self._assert_the_same_work(res)
        self.assertTrue(
            res.has("ignoring ..."), f"'no' at a pass dialog must say it was skipped:\n{res.out}"
        )
        self.assertTrue(
            res.has("deleting ..."),
            f"'yes' at the delete dialog must say which pass ran:\n{res.out}",
        )

    def test_the_step_narration_stays_quiet_without_v(self):
        self._two_passes()
        res = self.run_sync(dryrun=False, answers=self.ANSWERS)
        self._assert_the_same_work(res)
        self.assertFalse(
            res.has("ignoring ..."), f"without -v the step path must not narrate:\n{res.out}"
        )
        self.assertFalse(
            res.has("deleting ..."), f"without -v the step path must not narrate:\n{res.out}"
        )
