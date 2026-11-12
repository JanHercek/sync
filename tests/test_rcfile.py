# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) Jan Hercek
"""The rcfile <-> command line hand-off for the inventory: the four rules.

The rules the author asked for, verbatim:
  (a) `-i NAME` from the CLI  -> save it **exactly as typed**, `~` and all;
  (b) no `-i`, key present    -> use the saved value, expanding `~` for the run;
  (c) no `-i`, key absent     -> save ``DEFAULT_INVENTORY`` (``~/.syncpy.lst``) into the section;
  (d) `-i " "` or `-i ""`     -> same as (c): a reset.

What the saved value is *not* is what most of these tests are about: expansion belongs to the run,
never to the rcfile -- an earlier version expanded at parse time and wrote /home/<user>/... back.

`TestRcfileOption` applies the same four ideas to `-r`, the option that selects the file holding
all the state. Two of the four have no `-r` analogue and are absent on purpose: the rcfile cannot
record its own name (it must be found before it can be read), so there is nothing to inherit and
nothing to record. Only "the name given is the name used" and the two reset spellings transfer.
"""

import contextlib
import io
import os
import sys
from unittest import mock

from tests.support import NEW, OLD, START, SyncCase, load_sync

PARSE_TIME_EXPANSION = (
    'self.invfile: str = t.cast("str", pargs.invfile)',
    "self.invfile: str = os.path.expanduser(pargs.invfile)",
)
NO_RESET = (
    'self.invfile = DEFAULT_INVENTORY if self.invfile in ("", " ") else self.invfile',
    'self.invfile = DEFAULT_INVENTORY if self.invfile in (" ",) else self.invfile',
)
NO_KEY_CHECK = (
    'if self.invfile == "" and "invfile" in self.config[self.section]:',
    'if self.invfile == "":',
)
NO_SAVE_ON_CREATE = ('self.config[self.section]["invfile"] = self.invfile', "pass")

# --- -r: the same four ideas, applied to the file that holds all the state --------------------
RC_IGNORES_CLI = ('self.rcfile: str = t.cast("str", pargs.rcfile)', 'self.rcfile: str = ""')
RC_PARSE_TIME_PATH = (
    'self.rcfile: str = t.cast("str", pargs.rcfile)',
    "self.rcfile: str = os.path.realpath(os.path.expanduser(pargs.rcfile))",
)
RC_NO_RESET = ('if name in ("", " "):', 'if name in ("",):')
RC_NO_VALIDATION = ("self._check_rcfile()", "pass")
RC_NO_CLOCK_GUARD = ('if "starttime" not in self.config[self.section]:', "if False:")
RC_NO_DIR1_GUARD = (
    'self.dir1 = self.config[self.section].get("dir1", "")',
    'self.dir1 = self.config[self.section]["dir1"]',
)
RC_NO_PWDFILE_GUARD = (
    'self.pwdfile = self.config[self.section].get("pwdfile", "")',
    'self.pwdfile = self.config[self.section]["pwdfile"]',
)

DEFAULT = "~/.syncpy.lst"
RC_DEFAULT = "~/.syncpy.cfg"
# what the case dir legitimately holds during a run: the trees, the HOME handed to the run, and
# the files the runner pins into it (-r, -i, and a mutant script)
CASE_ARTIFACTS = {"d1", "d2", "fakehome", "rcfile", "inventory.lst", "sync_mutant.py"}


class TestInventoryOption(SyncCase):
    """(a) verbatim save, (b) inherit, (c) record the default, (d) reset."""

    def setUp(self):
        super().setUp()
        self.add(2, "a/new.txt", when=NEW)  # one addition, so the program has a real plan

    def home_dir(self, *parts: str) -> str:
        """Create a directory under the run's HOME.

        These tests save an inventory name with a directory in it, and the inventory is now really
        opened for writing on every run -- the program is not asked to invent directories, so the
        fixture makes the one the name implies (the assertions are about the saved string).
        """
        path = os.path.join(self.fake_home(), *parts)
        os.makedirs(path, exist_ok=True)
        return path

    # (a) ------------------------------------------------------------------- CLI value wins
    def test_cli_name_is_saved_exactly_as_typed(self):
        typed = "~/Somewhere/inventory.lst"  # a tilde is not a path to expand on the way in
        self.home_dir("Somewhere")
        self.write_rc(invfile=self.case + "/old.lst")
        res = self.run_sync(inv=typed, home=self.fake_home())
        self.assertEqual(0, res.rc, res.out)
        self.assertEqual(
            typed,
            self.rc_section().get("invfile"),
            "the rcfile must hold the CLI string verbatim, not a resolved path",
        )

    def test_cli_name_is_saved_verbatim_into_a_new_section(self):
        self.home_dir("new")
        res = self.run_sync(inv="~/new/inventory.lst", home=self.fake_home())
        self.assertEqual(0, res.rc, res.out)
        self.assertEqual("~/new/inventory.lst", self.rc_section().get("invfile"), res.out)

    # (b) ------------------------------------------------------------------- inherit, don't touch
    def test_saved_name_survives_a_run_that_says_nothing_about_it(self):
        saved = "~/saved/inventory.lst"  # kept as saved, expanded only for the run
        self.home_dir("saved")
        self.write_rc(invfile=saved)
        res = self.run_sync(inv=None)
        self.assertEqual(0, res.rc, res.out)
        self.assertEqual(
            saved,
            self.rc_section().get("invfile"),
            "no -i must use the saved value without rewriting or expanding it",
        )

    # (c) --------------------------------------------------------------- record the default
    def test_missing_key_gets_the_default_recorded(self):
        self.write_rc(invfile=None)
        res = self.run_sync(inv=None)
        self.assertEqual(0, res.rc, res.out)
        self.assertEqual(
            DEFAULT,
            self.rc_section().get("invfile"),
            "the first run without -i must write the default into the section",
        )

    def test_a_brand_new_section_starts_on_the_default(self):
        res = self.run_sync(inv=None)  # no rcfile at all -> _create_config()
        self.assertEqual(0, res.rc, res.out)
        self.assertEqual(DEFAULT, self.rc_section().get("invfile"), res.out)

    # (d) ------------------------------------------------------------------------ the reset
    def test_an_empty_name_is_no_opinion_and_the_saved_name_survives(self):
        """``-i ''`` is the argparse default, so it means what no ``-i`` at all means (author 2026-10-21).

        Only ``-i ' '`` resets. The author's reason for accepting this: a value is never optional
        on this option -- argparse refuses a bare -i -- so an empty name is something typed on
        purpose, and the two spellings of "no opinion" may mean the same thing.
        """
        saved = self.case + "/to-keep.lst"
        self.write_rc(invfile=saved)
        empty = self.run_sync(inv="")
        self.assertEqual(0, empty.rc, empty.out)
        self.assertEqual(
            saved,
            self.rc_section().get("invfile"),
            "-i '' must be the same command as no -i at all: read the saved name",
        )
        silent = self.run_sync(inv=None)
        self.assertEqual(0, silent.rc, silent.out)
        self.assertEqual(
            self.rc_section().get("invfile"),
            saved,
            "the two spellings of 'no opinion' must land on the same file",
        )

    def test_a_single_space_resets_it_to_the_default(self):
        self.write_rc(invfile=self.case + "/to-reset.lst")
        res = self.run_sync(inv=" ")
        self.assertEqual(0, res.rc, res.out)
        self.assertEqual(
            DEFAULT,
            self.rc_section().get("invfile"),
            "-i ' ' is now the only spelling of the reset the command line has",
        )

    def test_reset_on_an_old_section_without_the_key_does_not_raise(self):
        self.write_rc(invfile=None)
        res = self.run_sync(inv="")
        self.assertEqual(0, res.rc, res.out)
        self.assertNotIn("Traceback", res.out, res.out)
        self.assertEqual(DEFAULT, self.rc_section().get("invfile"), res.out)

    # ------------------------------------------------------------------ prove the checks bite
    def test_check_bites_when_the_name_is_expanded_at_parse_time(self):
        """The same rule, other direction: expanding early writes /home/<user>/... into the rcfile."""
        self.home_dir("verbatim")
        self.write_rc()
        self.run_sync(
            inv="~/verbatim/inventory.lst",
            home=self.fake_home(),
            script=self.mutant(PARSE_TIME_EXPANSION),
        )
        self.assertNotEqual(
            "~/verbatim/inventory.lst",
            self.rc_section().get("invfile"),
            "the mutant should have saved an expanded path",
        )

    def test_check_bites_when_the_reset_is_only_half_a_reset(self):
        """With "" dropped from the reset list, the empty name itself gets saved.

        Nothing is saved here, which is the one road that carries an empty name to
        _record_invfile now that -i '' defers to the rcfile instead of resetting it.
        """
        self.write_rc(invfile=None)
        self.run_sync(inv="", script=self.mutant(NO_RESET))
        self.assertEqual(
            "",
            self.rc_section().get("invfile"),
            "the mutant should have saved the empty name instead of the default",
        )

    def test_check_bites_when_the_missing_key_is_not_checked(self):
        """(b) taken for a section that has no key at all must fail loudly, on the mutant."""
        self.write_rc(invfile=None)
        res = self.run_sync(inv=None, script=self.mutant(NO_KEY_CHECK))
        self.assertNotEqual(0, res.rc, f"mutant should die on the missing key: {res.out}")
        self.assertTrue(res.has("KeyError"), res.out)

    def test_check_bites_when_a_new_section_saves_nothing(self):
        """Also covers (c): the same helper records the default when the key was missing."""
        self.run_sync(inv=None, script=self.mutant(NO_SAVE_ON_CREATE))
        self.assertNotIn(
            "invfile",
            self.rc_section(),
            "the mutant should have left the new section without an inventory key",
        )


class TestInventoryStaysInsideTheCase(SyncCase):
    """The runner pins `-i` inside the case dir; that must beat whatever the config says."""

    def test_pinned_inventory_wins_over_the_saved_one(self):
        self.add(1, "a/other.txt", when=NEW)
        self.write_rc(invfile=self.case + "/elsewhere.lst")
        res = self.run_sync()  # the pinned default
        self.assertEqual(0, res.rc, res.out)
        self.assertEqual(self.inv_path, self.rc_section().get("invfile"), res.out)


class TestRcfileOption(SyncCase):
    """-r: (a) the name given is the file used, (b) no -r means the default under HOME, (c) and
    (d): the empty name and the single space both reset to that default. Then the two things the
    -i fix implied: a name that cannot hold a config is an error and not a traceback, and a
    section that cannot answer for its clock is refused rather than defaulted.

    The plan is the evidence throughout: a one-sided file older than ``starttime`` is a deletion,
    the same file against a section created from scratch is an addition. So "delete" means "the
    rcfile you named was the one read" and "add" means a fresh section was made somewhere else.
    """

    def setUp(self):
        super().setUp()
        # on side 1 only, older than starttime: what a deletion on side 2 looks like after a sync
        self.add(1, "a/gone_on_2.txt", when=OLD)

    # (a) ------------------------------------------------------------------ the name is honoured
    def test_the_named_rcfile_is_the_one_that_is_read(self):
        named = self.case + "/named.cfg"
        self.write_rc(path=named)
        res = self.run_sync(rc=named, home=self.fake_home())
        self.assertEqual(0, res.rc, res.out)
        self.assertEqual(
            ["a/gone_on_2.txt"],
            res.names("delete", 1),
            "an 'add' would mean a fresh section was made and the named file ignored",
        )

    def test_the_named_rcfile_is_the_one_that_is_written_back(self):
        named = self.case + "/named.cfg"
        self.write_rc(path=named, invfile="~/stale.lst")
        res = self.run_sync(rc=named, home=self.fake_home())
        self.assertEqual(0, res.rc, res.out)
        self.assertEqual(
            self.inv_path,
            self.rc_section(path=named).get("invfile"),
            "the runner pins -i, so the named file is where that has to show up",
        )

    def test_a_named_run_does_not_also_create_the_default_rcfile(self):
        named = self.case + "/named.cfg"
        home = self.fake_home()
        self.write_rc(path=named)
        res = self.run_sync(rc=named, home=home)
        self.assertEqual(0, res.rc, res.out)
        self.assertFalse(
            os.path.exists(os.path.join(home, ".syncpy.cfg")),
            "naming the rcfile must not write state to the default one as well",
        )

    def test_a_tilde_in_the_name_expands_to_the_runs_home(self):
        home = self.fake_home()
        res = self.run_sync(rc="~/named.cfg", home=home)
        self.assertEqual(0, res.rc, res.out)
        self.assertTrue(os.path.exists(os.path.join(home, "named.cfg")), res.out)

    # (b) --------------------------------------------------------------------- the default name
    def test_no_r_reads_the_default_file_under_home(self):
        home = self.fake_home()
        self.write_rc(path=os.path.join(home, ".syncpy.cfg"))
        res = self.run_sync(rc=None, home=home)
        self.assertEqual(0, res.rc, res.out)
        self.assertEqual(
            ["a/gone_on_2.txt"],
            res.names("delete", 1),
            "the clock in " + RC_DEFAULT + " must govern the plan",
        )

    def test_no_r_and_no_file_yet_creates_the_default_under_home(self):
        home = self.fake_home()
        res = self.run_sync(rc=None, home=home)
        self.assertEqual(0, res.rc, res.out)
        self.assertTrue(
            os.path.exists(os.path.join(home, ".syncpy.cfg")),
            "a first run creates the default file, it does not fail on it",
        )

    # (c) + (d) ------------------------------------------------------------------ the two resets
    def _reset(self, spelling, script=None):
        """One run with -r <spelling>, against a HOME that already holds the default rcfile.

        cwd is the case dir: pre-fix a -r name is resolved against it, and a test that left the
        child in the project root would drop a file named ' ' there.
        """
        home = self.fake_home()
        self.write_rc(path=os.path.join(home, ".syncpy.cfg"))
        return home, self.run_sync(rc=spelling, home=home, cwd=self.case, script=script)

    def _assert_used_the_default(self, home, res):
        self.assertEqual(0, res.rc, res.out)
        self.assertNotIn("Traceback", res.out, res.out)
        self.assertEqual(
            ["a/gone_on_2.txt"],
            res.names("delete", 1),
            "the reset must land on " + RC_DEFAULT + ", not on a fresh empty section",
        )
        left = sorted(set(os.listdir(self.case)) - CASE_ARTIFACTS)
        self.assertEqual([], left, "the run wrote state outside the HOME it was given")
        self.assertTrue(os.path.exists(os.path.join(home, ".syncpy.cfg")))

    def test_an_empty_name_resets_to_the_default(self):
        home, res = self._reset("")
        self._assert_used_the_default(home, res)

    def test_a_single_space_resets_to_the_default(self):
        home, res = self._reset(" ")
        self._assert_used_the_default(home, res)

    def test_a_space_name_does_not_resurrect_a_file_the_user_deleted(self):
        """The measured harm, kept honest on disk and not in a plan.

        A -r name that is really a sentinel used to become a real path: the run started from an
        empty rcfile whose BEGIN_OF_TIME clock reclassifies a deletion as an addition, so the file
        the user deleted on side 2 was copied back to side 2 -- rc 0, no warning, while the real
        rcfile kept its old clock and never learned what had happened.
        """
        home = self.fake_home()
        self.write_rc(path=os.path.join(home, ".syncpy.cfg"))
        res = self.run_sync(rc=" ", home=home, cwd=self.case, dryrun=False)
        self.assertEqual(0, res.rc, res.out)
        self.assertFalse(
            os.path.exists(os.path.join(self.d2, "a", "gone_on_2.txt")),
            "the file the user deleted on side 2 came back",
        )
        self.assertFalse(
            os.path.exists(os.path.join(self.d1, "a", "gone_on_2.txt")),
            "with the real clock it is deleted on side 1 too",
        )

    # ------------------------------------------------------ a name that cannot hold a config
    def _assert_refused(self, res):
        self.assertNotEqual(0, res.rc, res.out)
        self.assertTrue(res.has("error:"), res.out)
        self.assertTrue(res.has("usage:"), res.out)
        self.assertNotIn("Traceback", res.out, res.out)

    def test_a_directory_name_is_an_error_not_a_traceback(self):
        self._assert_refused(self.run_sync(rc=self.case, home=self.fake_home()))

    def test_a_missing_parent_directory_is_an_error_not_a_traceback(self):
        self._assert_refused(self.run_sync(rc=self.case + "/nodir/cfg", home=self.fake_home()))

    def test_a_file_that_is_not_a_config_is_an_error_not_a_traceback(self):
        foreign = self.case + "/notes.txt"
        with open(foreign, "w", encoding="utf-8") as handle:
            handle.write("PRICELESS CONTENT\n")
        self._assert_refused(self.run_sync(rc=foreign, home=self.fake_home()))
        with open(foreign, encoding="utf-8") as handle:
            self.assertEqual(
                "PRICELESS CONTENT\n",
                handle.read(),
                "refusing must leave the user's file exactly as it was",
            )

    # --------------------------------------------- a section that cannot answer for its state
    def test_a_section_without_pwdfile_is_treated_as_no_password(self):
        self.write_rc(drop=("pwdfile",))
        res = self.run_sync()
        self.assertEqual(0, res.rc, res.out)
        self.assertNotIn("Traceback", res.out, res.out)

    def test_a_section_without_dir1_asks_for_the_dir_instead_of_a_keyerror(self):
        self.write_rc(drop=("dir1",))
        res = self.run_sync(dirs=False)
        self._assert_refused(res)
        self.assertEqual(4, res.rc, "the code a missing dir1 already gets for on the CLI")

    def test_a_section_without_a_clock_is_refused_not_defaulted(self):
        self.write_rc(drop=("starttime",))
        res = self.run_sync()
        self._assert_refused(res)
        self.assertNotIn(
            "starttime",
            self.rc_section(),
            "a defaulted clock written into the rcfile turns every later deletion "
            "into an addition, so refusing has to leave the file as it was",
        )

    # ------------------------------------------------------------------ prove the checks bite
    def test_check_bites_when_the_cli_name_is_ignored(self):
        named = self.case + "/named.cfg"
        self.write_rc(path=named)
        res = self.run_sync(rc=named, home=self.fake_home(), script=self.mutant(RC_IGNORES_CLI))
        self.assertEqual(0, res.rc, res.out)  # so a crash cannot pose as the mutant biting
        self.assertEqual(
            ["a/gone_on_2.txt"],
            res.names("add", 2),
            "the mutant should have ignored -r and started from an empty default",
        )

    def test_check_bites_when_the_name_is_resolved_at_parse_time(self):
        """The root cause of the inventory bug, replayed on -r: realpath("") is the cwd."""
        _home, res = self._reset("", script=self.mutant(RC_PARSE_TIME_PATH))
        self.assertNotEqual(0, res.rc, res.out)
        self.assertTrue(
            res.has("is a directory"),
            "the mutant should have turned the empty name into the cwd, so the check "
            "that refuses a directory is what stops it: " + res.out,
        )

    def test_check_bites_when_the_reset_is_only_half_a_reset(self):
        _home, res = self._reset(" ", script=self.mutant(RC_NO_RESET))
        self.assertEqual(0, res.rc, res.out)
        self.assertEqual(
            ["a/gone_on_2.txt"],
            res.names("add", 2),
            "the mutant should have used ' ' as a real relative path",
        )
        self.assertIn(
            " ",
            os.listdir(self.case),
            "the mutant should have written its state to a file named ' ' in the cwd",
        )

    def test_check_bites_when_the_rcfile_is_not_validated(self):
        res = self.run_sync(
            rc=self.case, home=self.fake_home(), script=self.mutant(RC_NO_VALIDATION)
        )
        self.assertFalse(res.has("error:"), "the mutant skipped the check")
        self.assertTrue(res.has("Traceback"), res.out)

    def test_check_bites_when_the_clock_guard_is_gone(self):
        self.write_rc(drop=("starttime",))
        res = self.run_sync(script=self.mutant(RC_NO_CLOCK_GUARD))
        self.assertTrue(res.has("KeyError"), res.out)

    def test_check_bites_when_dir1_has_no_guard(self):
        self.write_rc(drop=("dir1",))
        res = self.run_sync(dirs=False, script=self.mutant(RC_NO_DIR1_GUARD))
        self.assertTrue(res.has("KeyError"), res.out)

    def test_check_bites_when_pwdfile_has_no_guard(self):
        self.write_rc(drop=("pwdfile",))
        res = self.run_sync(script=self.mutant(RC_NO_PWDFILE_GUARD))
        self.assertTrue(res.has("KeyError"), res.out)


class TestVersionFlag(SyncCase):
    """``-V`` is the answer that has to work when nothing else does.

    Never tested until 2026-10-21 (no test in the suite passed ``-V`` or ``--version`` at all),
    which matters precisely because it is what a user types when the run itself is misbehaving.
    """

    def test_capital_v_prints_the_versions_and_shows_no_plan(self):
        """One line out, and the plan never starts.

        A normal run prints the same text *without* the leading ``=``, so asserting the ``=``-prefixed
        line is what pins the early exit rather than the ordinary banner.
        """
        self.write_rc()
        res = self.run_sync(extra=("-V",))
        self.assertEqual(0, res.rc, res.out)
        self.assertIn("=sync.py:", res.out)
        self.assertIn("rsync:", res.out, "the version answer must name the rsync it will use")
        self.assertFalse(res.has("=plan["), f"-V must exit before any plan:\n{res.out}")

    def test_the_version_answer_survives_an_unusable_rcfile_name(self):
        """A broken config must not stop the user asking what they are running (the same family).

        Measured 2026-10-21: a directory given to ``-r`` still answers with the version and rc 0 --
        the version check runs ahead of the refusal to use that name. If these two lines ever swap,
        this is the test that says so.
        """
        res = self.run_sync(extra=("-V",), rc=self.case, home=self.fake_home())
        self.assertEqual(0, res.rc, res.out)
        self.assertIn("=sync.py:", res.out)
        self.assertFalse(
            res.has("error:"), f"-V must not be blocked by an unusable name:\n{res.out}"
        )

    def test_the_help_names_the_python_the_program_needs(self):
        """ "Will this run on my box?" is the first question, and ``--help`` has to answer it.

        The *value* of the floor is the source's business (the file's own syntax sets it); what is
        pinned here is that ``--help`` and ``MIN_PYTHON`` say the same thing, in a shape a human
        reads -- a help text that drifts from the guard is worse than no help text at all.
        """
        res = self.run_sync(extra=("--help",))
        self.assertEqual(0, res.rc, res.out)
        self.assertRegex(res.out, r"Python 3\.\d+ or above", res.out)
        self.assertIn("Python " + load_sync().python_floor(), res.out, res.out)

    def test_too_old_a_python_is_asked_to_leave_before_anything_else(self):
        """``main()``'s first act, pinned by the exit a later act would have produced.

        ``argv`` carries no directories on purpose: had the guard not come before
        ``args.update_rcfile()``, that call's ``dir1 must be entered`` exit (4) would answer the run
        instead of this question -- measured, a guard moved below it turns exactly this test red
        (a guard moved a few lines *earlier*, still above ``update_rcfile()``, is an equivalent
        mutant and no test can see it). HOME and TMPDIR go to the case dir, so a mutant that gets
        further cannot touch the real $HOME. Each leg is broken separately, per
        Delete the guard, make it never fire, invert it, move it below the dirs.
        """
        sync = load_sync()
        printed = io.StringIO()
        with (
            contextlib.redirect_stdout(printed),
            mock.patch.object(sys, "version_info", (3, 9, 0, "final", 0)),
            mock.patch.object(sys, "argv", ["sync.py", "-c"]),
            mock.patch.dict(os.environ, {"HOME": self.case, "TMPDIR": self.case}),
            self.assertRaises(SystemExit) as gone,
        ):
            sync.main()
        self.assertEqual(1, gone.exception.code, printed.getvalue())
        self.assertIn("runs only on Python " + sync.python_floor(), printed.getvalue())
        self.assertNotIn(
            "must be entered",
            printed.getvalue(),
            "the version answer must come before the directory answer:\n" + printed.getvalue(),
        )

    def test_a_python_new_enough_is_not_turned_away_by_the_guard(self):
        """The other direction, without which the guard could be ``if True:`` and stay green."""
        sync = load_sync()
        printed = io.StringIO()
        with (
            contextlib.redirect_stdout(printed),
            mock.patch.object(sys, "argv", ["sync.py", "-c"]),
            mock.patch.dict(os.environ, {"HOME": self.case, "TMPDIR": self.case}),
            self.assertRaises(SystemExit) as gone,
        ):
            sync.main()
        self.assertNotEqual(1, gone.exception.code, printed.getvalue())
        self.assertIn("must be entered", printed.getvalue(), printed.getvalue())


class TestANewSectionDemandsBothDirs(SyncCase):
    """With no rcfile to inherit from, the directories must come from the command line.

    The *update* branch of these checks is pinned elsewhere (``a section without dir1 ...``); these
    are the create branch's three exits, dead in the whole suite until 2026-10-21. They are the
    first thing a new user meets, and the message is the only thing that tells them what to type.
    """

    def fresh(self):
        return os.path.join(self.case, "fresh.cfg")  # absent: this run must create it

    def test_a_new_section_refuses_when_neither_dir_is_given(self):
        res = self.run_sync(dirs=False, rc=self.fresh())
        self.assertEqual(3, res.rc, res.out)
        self.assertTrue(res.has("dir1 and dir2 must be entered"), res.out)

    def test_a_new_section_refuses_when_only_the_target_is_given(self):
        """The empty first positional is what makes this reachable at all.

        Positionals fill ``dir1`` before ``dir2``, so a run with one argument can only ever be missing
        ``dir2``; ``dir1 must be entered`` (exit 4) needs the first positional present but empty, which
        is exactly what a shell does with an unset variable. Measured: omitting it entirely gives 5.
        """
        res = self.run_sync(dirs=("", self.d2), rc=self.fresh())
        self.assertEqual(4, res.rc, res.out)
        self.assertTrue(res.has("dir1 must be entered"), res.out)

    def test_a_new_section_refuses_when_only_the_source_is_given(self):
        res = self.run_sync(dirs=(self.d1,), rc=self.fresh())
        self.assertEqual(5, res.rc, res.out)
        self.assertTrue(res.has("dir2 must be entered"), res.out)

    def test_a_new_section_is_not_written_when_it_refuses(self):
        """Refusing must leave nothing behind: no half-made config for the next run to trip on."""
        target = self.fresh()
        res = self.run_sync(dirs=False, rc=target)
        self.assertEqual(3, res.rc, res.out)
        self.assertFalse(os.path.exists(target), f"a refused run wrote {target}\n{res.out}")


class TestStoredDirsGainTheirSlash(SyncCase):
    """A hand-edited rcfile stores ``dir1 = /path/d1``; every run has always used ``/path/d1/``.

    The path was normalized in memory long ago (``_setup_dir``, applied to the value read back), so
    this is not a data bug -- it is the file saying one thing while the run does another. The author
    asked for the slash to be added on read and saved back, with one exception the project already
    owns: a dry run writes nothing (**a dry run writes nothing**), so ``-d`` leaves the stored text alone.
    """

    NO_WRITE_BACK = (
        "        if not self.dryrun:  # the stored name gains the slash too: the file says "
        "what was used\n"
        '            self.config[self.section]["dir1"] = self.dir1\n'
        '            self.config[self.section]["dir2"] = self.dir2\n'
    )

    def test_a_stored_dir_without_its_slash_is_rewritten_with_one(self):
        self.add(
            1, "a/f.txt", when=NEW
        )  # newer than the clock, so the plan copies it rather than deletes
        self.write_rc(slash=False)
        res = self.run_sync(dryrun=False, dirs=False)  # the rcfile alone names the dirs
        self.assertEqual(0, res.rc, res)
        self.assertEqual(
            self.d1 + "/",
            self.rc_section()["dir1"],
            "the file must end up saying what the run used",
        )
        self.assertEqual(self.d2 + "/", self.rc_section()["dir2"])
        self.assertEqual(["a/f.txt"], self.files(2), "and the run itself must have worked")

    def test_a_stored_dir_that_already_has_its_slash_is_left_alone(self):
        self.add(1, "a/f.txt", when=OLD)
        self.write_rc()
        res = self.run_sync(dryrun=False, dirs=False)
        self.assertEqual(0, res.rc, res)
        self.assertEqual(self.d1 + "/", self.rc_section()["dir1"], "no double slash, no drift")

    def test_a_dry_run_tidies_neither_the_clock_nor_the_stored_dirs(self):
        self.add(1, "a/f.txt", when=OLD)
        self.write_rc(slash=False)
        res = self.run_sync(dirs=False)  # dry
        self.assertEqual(0, res.rc, res)
        self.assertEqual(self.d1, self.rc_section()["dir1"], "-d writes nothing, not even a slash")
        self.assertEqual(START, self.starttime())

    def test_the_write_back_bites_when_it_is_not_there(self):
        self.add(1, "a/f.txt", when=OLD)
        self.write_rc(slash=False)
        res = self.run_sync(dryrun=False, dirs=False, script=self.mutant((self.NO_WRITE_BACK, "")))
        self.assertEqual(0, res.rc, res)
        self.assertEqual(
            self.d1,
            self.rc_section()["dir1"],
            "without the write-back the file keeps the un-slashed name",
        )
