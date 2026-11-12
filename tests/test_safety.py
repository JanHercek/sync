# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) Jan Hercek
"""Safety-critical behaviour: dry run must not touch files, and the rcfile clock must move
only on a real run: a run that saved state it had not earned was exactly this bug, and a dry run
writes nothing."""

import configparser
import os

from tests.support import NEW, OLD, START, SyncCase


class TestDryRunIsHonest(SyncCase):
    def test_dry_run_deletes_nothing_and_says_so(self):
        self.add(1, "a/keep.txt", when=NEW)
        self.add(2, "a/keep.txt", when=NEW)
        self.add(2, "a/stale.txt", when=OLD)
        before = self.files(2)
        self.write_rc()
        res = self.run_sync()
        self.assertEqual(["a/keep.txt", "a/stale.txt"], before, "fixture itself is wrong")
        self.assertEqual(before, self.files(2), "--dryrun must leave every file alone")
        self.assertTrue(res.has("deletion (not done)"), res.out)

    def test_dry_run_does_not_advance_the_rcfile_clock(self):
        self.add(1, "a/keep.txt", when=NEW)
        self.add(2, "a/keep.txt", when=NEW)
        self.add(2, "a/stale.txt", when=OLD)
        self.write_rc()
        self.run_sync()
        self.assertEqual(
            START,
            self.starttime(),
            "advancing starttime on a dry run eats the next run's view of deletions",
        )

    def test_a_quiet_dry_run_writes_no_state_either(self):
        """The "nothing to do" path reaches save_state() too, so it needs the same guard.

        sync.py exits early when the plan is empty, and that early exit saves the inventories and
        advances starttime on the same path a real run takes -- after asking, which is why this test
        answers ``y``: fed anything else, a missing guard could survive. With ``y`` offered, ``-d``
        must not ask at all and must not write at all.
        """
        self.add(1, "a/keep.txt", when=NEW)
        self.add(2, "a/keep.txt", when=NEW)
        self.write_rc()
        res = self.run_sync(answers="y\n")
        self.assertTrue(res.idle(), f"the fixture never reached the idle path:\n{res.out}")
        self.assertTrue(
            res.has("=done"), f"even a dry run that does nothing reports done:\n{res.out}"
        )
        self.assertFalse(
            res.has("update inventory"), f"-d must not even ask to update the inventory:\n{res.out}"
        )
        self.assertEqual(START, self.starttime(), "-d must not move starttime, idle or not")
        self.assertFalse(os.path.exists(self.inv_path), "-d must not write the inventory either")

    def test_real_run_does_advance_the_clock_and_does_delete(self):
        self.add(1, "a/keep.txt", when=NEW)
        self.add(2, "a/keep.txt", when=NEW)
        self.add(2, "a/stale.txt", when=OLD)
        self.write_rc()
        res = self.run_sync(dryrun=False)
        self.assertEqual(["a/keep.txt"], self.files(2), f"the tool must still work!\n{res.out}")
        self.assertNotEqual(START, self.starttime(), "a real run must record the new sync time")

    def test_answering_quit_at_the_plan_dialog_touches_nothing(self):
        """The brake pedal, which no test had ever pressed (measured 2026-10-21: ``case "q"`` was
        dead across all 148 tests).

        ``quit`` is what a frightened user reaches for, so it deserves the strictest expectations in
        the file: neither tree altered, the clock unmoved, no inventory, no save attempted at all.
        The fixture is a real run with work to do in both directions, so a quit that leaked would
        have somewhere to leak.
        """
        self.add(2, "a/new.txt", b"abc", when=NEW)  # would be copied to side 1
        self.add(1, "a/gone.txt", b"x", when=OLD)  # would be deleted from side 1
        self.write_rc()
        before = self.starttime()
        res = self.run_sync(dryrun=False, answers="q\n")
        self.assertEqual(0, res.rc, res.out)
        self.assertTrue(
            res.has("(run,step,quit)"), f"the fixture never reached the plan dialog:\n{res.out}"
        )
        self.assertFalse(os.path.exists(os.path.join(self.d1, "a/new.txt")), "quit must not copy")
        self.assertTrue(os.path.exists(os.path.join(self.d1, "a/gone.txt")), "quit must not delete")
        self.assertEqual(before, self.starttime(), "quit must not move the clock")
        self.assertFalse(os.path.exists(self.inv_path), "quit must leave no memory behind")
        self.assertFalse(res.has("saving inventories"), f"quit must not save:\n{res.out}")


class TestNothingLandsInHome(SyncCase):
    """The inventory file defaults to ``~/.syncpy.lst``, so the suite must never let a run reach HOME.

    Proved by pointing HOME at an empty dir inside the case dir. Nothing writes the inventory yet,
    so today this is a fence, not a bug report: the day a writer lands, it is this test that
    catches it writing into the user's real home.
    """

    def test_a_real_run_creates_nothing_in_home(self):
        home = os.path.join(self.case, "fakehome")
        os.makedirs(home)
        self.add(2, "a/new.txt", when=NEW)
        self.write_rc()
        res = self.run_sync(dryrun=False, home=home)
        self.assertEqual(0, res.rc, res.out)
        self.assertEqual([], os.listdir(home), "sync.py must not write into the user's home")

    def test_the_runner_pins_the_inventory_inside_the_case(self):
        """The runner must keep passing ``-i`` inside the case dir.

        Delete the ``-i`` from ``run_sync`` and the rcfile records the ``~/.syncpy.lst`` default
        instead, which is what this asserts against -- a fence on the harness, not on the program.
        """
        self.add(2, "a/new.txt", when=NEW)
        self.write_rc()
        self.run_sync()
        cfg = configparser.ConfigParser()
        cfg.read(self.rc_path)
        recorded = cfg[".default"]["invfile"]
        self.assertTrue(
            recorded.startswith(self.case),
            f"the inventory should be pinned inside the case dir, not {recorded}",
        )


class TestExhaustedStdin(SyncCase):
    """EOF in a dialog is a clean exit now, not a traceback (changed by the author 2026-10-21).

    A keyboard user always types an answer, which is why this went unseen for years: the path needs
    stdin to be something other than a keyboard -- cron, ``sync.py d1 d2 | tee log``, or a Ctrl-D on
    an empty prompt line. Two things must hold: no work is done, and the run leaves a code a script
    can branch on instead of a stack trace. "stdin" in the message is the cause, not cosmetics.
    """

    EOF_GUARD = "        except EOFError:"

    def test_an_exhausted_plan_dialog_leaves_without_touching_anything(self):
        self.add(1, "a/f.txt", when=OLD)
        self.write_rc()
        res = self.run_sync(answers="")
        self.assertEqual(11, res.rc, f"EOF must leave a code a script can test:\n{res}")
        self.assertFalse(res.has("Traceback"), f"a stack trace answers nobody:\n{res}")
        self.assertTrue(res.has("stdin"), f"it must say why it left:\n{res}")
        self.assertEqual(["a/f.txt"], self.files(1))
        self.assertEqual([], self.files(2), "an unanswered plan must not copy")
        self.assertFalse(os.path.exists(self.inv_path), "and must write no inventory")
        self.assertEqual(START, self.starttime(), "nor advance the clock")

    def test_an_exhausted_step_dialog_leaves_without_deleting_anything(self):
        self.add(1, "a/f.txt", when=OLD)
        self.add(2, "a/f.txt", when=OLD)
        os.remove(
            os.path.join(self.d2, "a", "f.txt")
        )  # dir2 deleted it, so dir1 is told to as well
        self.write_rc()
        res = self.run_sync(answers="s\n")  # step into the per-file question, then nothing arrives
        self.assertEqual(11, res.rc, f"EOF in the step dialog must leave cleanly:\n{res}")
        self.assertFalse(res.has("Traceback"), f"no stack trace, please:\n{res}")
        self.assertEqual(["a/f.txt"], self.files(1), "an unanswered step must not delete")

    def test_an_exhausted_idle_prompt_writes_neither_inventory_nor_clock(self):
        self.add(1, "a/f.txt", when=NEW)
        self.add(2, "a/f.txt", when=NEW)
        self.write_rc()
        res = self.run_sync(dryrun=False, answers="")
        self.assertEqual(11, res.rc, f"the idle question went unanswered:\n{res}")
        self.assertFalse(res.has("Traceback"), f"no stack trace, please:\n{res}")
        self.assertFalse(
            os.path.exists(self.inv_path), "an unanswered 'update inventory?' saves nothing"
        )
        self.assertEqual(START, self.starttime(), "and never advances the clock")

    def test_the_guard_bites_when_it_is_not_there(self):
        """Catch something else instead of EOF and the traceback is back: that is the whole fix."""
        self.add(1, "a/f.txt", when=OLD)
        self.write_rc()
        res = self.run_sync(
            answers="", script=self.mutant((self.EOF_GUARD, "        except KeyboardInterrupt:"))
        )
        self.assertNotEqual(11, res.rc, "the mutant must not get to choose the exit code")
        self.assertTrue(res.has("Traceback"), f"without the guard, EOF is a crash:\n{res}")


class TestMutantHelperIsNotHollow(SyncCase):
    def test_mutant_raises_when_the_break_is_not_there(self):
        # a mutation that matches nothing would turn every "prove the test bites" case green
        with self.assertRaises(AssertionError):
            self.mutant("this text is certainly not in sync.py", "pass")
