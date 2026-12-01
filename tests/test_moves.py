# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) Jan Hercek
"""Move detection: folder renames (`_moving_dirs`) and renames inside a folder (`_moving_files`).

The rule both halves hold: a name that **both sides' memory** still recognizes, which one side has
put somewhere else with the same mtime and the same size, is a move -- so the other side renames too
and neither side deletes. Everything else stays today's delete+add: no memory, an ambiguous
destination, an unreadable size, or a pair the author refused -- **a move is always local to one
side**, never inferred from what the other side gained (the author's "no cross moves!").

``show()`` speaks moves now (one pair per two lines, cyan, first block of the plan); ``realize()``
does not, so the detection tests read the Plan directly: real trees, real rsync listings, and a real
inventory written by a real run -- says the witness is the saved snapshot, so the tests have to
produce one rather than assert it.
"""

import contextlib
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import types
from unittest import mock

from tests.support import LATER, NEW, OLD, SRC, START, SyncCase, _epoch, load_sync

MOVED = ("2020-01-02 03:04:05", 7)  # what the listing says about fa/x.txt after a mv
_BLOCK = re.compile(r"^(add|update|delete|move) \d+ files? (to|in|from) \S+$")
_PLAIN = re.compile(r"\033\[[A-Z_]+m")  # what the color shim below prints, for the layout checks


class MoveCase(SyncCase):
    """Both sides in sync, a real run to save the memory, then the user's `mv`, then a Plan."""

    def remember(self):
        """A real run on an up-to-date pair, answered by ``-u``: both sides' memory is saved.

        The flag, not the idle question: the program asks only a run that holds **no** memory at all
        (author, 2026-11-26), so a fixture that needs a witness must not depend on which of the two
        idle states it happens to be in -- that question has its own test in ``test_inventory.py``.
        The same run advances ``starttime``, which is what makes the old file a deletion candidate
        afterwards -- a rename read as two deletions only bites for files older than the clock, so the
        fixture must not skip it.
        """
        self.write_rc()
        res = self.run_sync(dryrun=False, answers="y\n", extra=["-u"])
        self.assertEqual(0, res.rc, res.out)
        self.assertTrue(res.has("saving inventories"), f"no memory, no witness:\n{res.out}")

    def move_on_side(self, side, src, dst):
        """The user's own `mv` (mtime preserved), folder level: fa/x.txt -> fb/x.txt."""
        root = self.d1 if side == 1 else self.d2
        here, there = os.path.join(root, src), os.path.join(root, dst)
        os.makedirs(os.path.dirname(there), exist_ok=True)
        os.rename(here, there)

    def plan(self, script=None):
        """A real Plan over the real trees: only the stub args are fabricated."""
        args = types.SimpleNamespace(
            dir1=self.d1 + "/",
            dir2=self.d2 + "/",
            invfile=self.inv_path,
            section=".default",
            oldstarttime=self.starttime(),
            verbose=False,
            pwdfile="",
            nfiles=50,
            dryrun=False,
            stepinto=False,
        )
        plan = load_sync(script).Plan(args)
        plan.prepare()
        return plan

    def renamed_folder_on_side2(self):
        """dir1 and dir2 hold ``fa/x.txt``; the user ``mv``s dir2's copy into ``fb/``."""
        self.in_sync_pair("fa/x.txt", b"content")
        self.remember()
        self.move_on_side(2, "fa/x.txt", "fb/x.txt")

    def two_renamed_files_on_side2(self):
        """Two files into one renamed folder, sizes apart so neither is ambiguous."""
        self.in_sync_pair("fa/x.txt", b"content")
        self.in_sync_pair("fa/y.txt", b"more")
        self.remember()
        self.move_on_side(2, "fa/x.txt", "fb/x.txt")
        self.move_on_side(2, "fa/y.txt", "fb/y.txt")

    NO_DIRS_PASS = "        out: Tmoves = self._moving_dirs(delon, delon_other)\n"
    NO_DIRS_REPLACEMENT = "        out: Tmoves = {}\n"
    NO_FILES_PASS = "        out.update(self._moving_files(addto, delon))\n"
    NO_FILES_REPLACEMENT = ""  # the update line goes away: out stays whatever the dirs pass found
    NO_FILE_AMBIGUITY_RULE = (
        "            if len(candidates) != 1:  # two new names for one old "
        "one: no witness picks between them\n"
        "                continue\n"
    )
    # the witness check, in the file pass: the same line as in _moving_dirs, one space deeper is all
    NO_FILE_MEMORY = (
        "            if self.inventory1.get(file_from) != stamp or "
        "self.inventory2.get(file_from) != stamp:\n"
        "                continue  # the memory of both sides is what says this name is "
        "the old one\n"
    )
    # ---- the delete-list pass (`_moving_renamed`): anchors shared by its detection class
    # all three passes share the witness line byte for byte and mutant() replaces the **first**
    # match, so the memory mutant anchors on this pass's -1 guard -- the one line only it words
    # this way -- and re-adds NO_FILE_MEMORY underneath it
    SIZE_GUARD = (
        "            if stamp[1] < 0:  # an unknown size is never evidence, not even "
        "against another -1\n"
        "                continue\n"
    )
    NO_AMBIGUITY = (
        "            if len(candidates) != 1:  # two names answer the lookup: no witness "
        "picks between them\n                continue\n"
    )
    NO_CLAIMS = (
        "        self._refuse_double_claims(out, claims)  # two old names for one new name\n"
    )
    RENAMED_CALL = "        out.update(self._moving_renamed(delon, delon_other))\n"
    FILES_CALL = "        out.update(self._moving_files(addto, delon))\n"
    STAMP_INDEX = "            by_stamp.setdefault(stamp, []).append(file_to)"
    STAMP_INDEX_BY_SIZE = "            by_stamp.setdefault(stamp[1], []).append(file_to)"
    # the fingerprint brake: a rename's (mtime, size) may sit on its two names and on nobody else
    FINGERPRINT_BRAKE = (
        "            if len(shared.get(stamp, ())) > JUST_THE_PAIR:  # more than "
        "the pair: a coincidence\n                continue\n"
    )
    # the ` ~` that says "date and size only", and the mutant that hides it: the marker is the whole
    # human gate for an inferred pair, so a build that drops it must not stay green. Where on the
    # line it sits is cosmetics -- tests read it through Result.marked(), never as text.
    MARKER = (
        "            print(f\" {'~' if self._inferred(file_from, file_to) else ' '} to:\","
        " file_to)\n"
    )
    MARKER_OFF = '            print("   to:", file_to)\n'

    def inv_text(self):
        """What the memory file holds right now, as text."""
        with open(self.inv_path, encoding="utf-8") as handle:
            return handle.read()

    def in_sync_pair(self, name="fa/x.txt", content=b"content"):
        self.add(1, name, content, when=OLD)
        self.add(2, name, content, when=OLD)


class TestFolderRenameIsAMove(MoveCase):
    """The case that loses data today: `mv d2/fa d2/fb` must not delete anything anywhere."""

    def test_a_folder_renamed_on_one_side_is_a_move_on_the_other(self):
        self.in_sync_pair()
        self.remember()
        self.move_on_side(2, "fa/x.txt", "fb/x.txt")
        plan = self.plan()
        self.assertEqual(
            {"fa/x.txt": "fb/x.txt"},
            plan.movon1,
            f"dir1 must rename, not delete+add\nlist1={plan.list1} list2={plan.list2}",
        )
        self.assertEqual(
            {},
            plan.movon2,
            "dir2 already did the move: telling it to rename back would undo the user",
        )
        self.assertEqual({}, plan.delon1, "the old name must not be deleted from dir1")
        self.assertEqual({}, plan.delon2, "the new name must not be deleted from dir2")
        self.assertEqual({}, plan.addto1, "dir1 must not be handed a copy of the new name")
        self.assertEqual({}, plan.addto2, "dir2 must not be handed a copy of the old name")

    def test_a_folder_renamed_on_the_other_side_is_the_mirror_image(self):
        self.in_sync_pair()
        self.remember()
        self.move_on_side(1, "fa/x.txt", "fb/x.txt")
        plan = self.plan()
        self.assertEqual({"fa/x.txt": "fb/x.txt"}, plan.movon2)
        self.assertEqual({}, plan.movon1)
        self.assertEqual({}, plan.delon1 | plan.delon2)

    def test_two_files_in_a_renamed_folder_are_two_moves(self):
        """A folder rename is 200 moves in the lists; collapsing that is show()'s problem, not this."""
        self.in_sync_pair("fa/x.txt")
        self.add(2, "fa/y.txt", b"more", when=OLD)
        self.add(1, "fa/y.txt", b"more", when=OLD)
        self.remember()
        self.move_on_side(2, "fa/x.txt", "fb/x.txt")
        self.move_on_side(2, "fa/y.txt", "fb/y.txt")
        plan = self.plan()
        self.assertEqual({"fa/x.txt": "fb/x.txt", "fa/y.txt": "fb/y.txt"}, plan.movon1)
        self.assertEqual({}, plan.delon1 | plan.delon2)

    def test_two_files_of_the_same_name_inside_a_renamed_folder_are_two_moves(self):
        """The failure the author reported: `mv fa fb` with a `file.txt` in each subfolder.

        Both files carry the same (changed, size, basename), which is all the pass used to go on, so
        it refused both and the one `mv` became a delete on each side. The path below the folder that
        was renamed is what tells them apart, and a folder rename cannot change it.
        """
        self.in_sync_pair("fa/sub1/file.txt", b"same")
        self.add(2, "fa/sub2/file.txt", b"same", when=OLD)
        self.add(1, "fa/sub2/file.txt", b"same", when=OLD)
        self.remember()
        self.move_on_side(2, "fa/sub1/file.txt", "fb/sub1/file.txt")
        self.move_on_side(2, "fa/sub2/file.txt", "fb/sub2/file.txt")
        plan = self.plan()
        self.assertEqual(
            {"fa/sub1/file.txt": "fb/sub1/file.txt", "fa/sub2/file.txt": "fb/sub2/file.txt"},
            plan.movon1,
            f"one mv must not lose the file the bucket could not name\n"
            f"list1={plan.list1} list2={plan.list2}",
        )
        self.assertEqual({}, plan.delon1, "neither old name may be deleted from dir1")
        self.assertEqual({}, plan.delon2, "neither new name may be deleted from dir2")
        self.assertEqual(
            {}, plan.addto1 | plan.addto2, "and neither may be copied onto the other side"
        )
        # no ` ~` on either: the file name survived the rename, so this is not a date-and-size guess
        self.assertFalse(
            any(type(plan)._inferred(f, t) for f, t in plan.movon1.items()),
            "a move whose name survived must not be labeled a guess",
        )

    def test_files_of_the_same_empty_size_in_a_renamed_folder_are_all_moves(self):
        """The shape that makes the bucket pathological: three `__init__.py`, all 0 bytes, one clock.

        A package rename, which is what the author hits; the bucket holds every name, so a basename
        decides nothing at all.
        """
        for sub in ("a", "b", "c"):
            self.add(1, f"pkg/{sub}/__init__.py", b"", when=OLD)
            self.add(2, f"pkg/{sub}/__init__.py", b"", when=OLD)
        self.remember()
        for sub in ("a", "b", "c"):
            self.move_on_side(2, f"pkg/{sub}/__init__.py", f"pkg2/{sub}/__init__.py")
        plan = self.plan()
        self.assertEqual(
            {f"pkg/{sub}/__init__.py": f"pkg2/{sub}/__init__.py" for sub in ("a", "b", "c")},
            plan.movon1,
            f"renaming a package must not delete its files\nlist1={plan.list1} list2={plan.list2}",
        )
        self.assertEqual({}, plan.delon1 | plan.delon2)

    def test_a_lone_name_whose_path_below_the_folder_changed_is_still_a_move(self):
        """The path is a tie-breaker, never a veto: one name in the bucket is still decided alone.

        The bucket here holds exactly one candidate -- the untouched `keep/a.txt` carries the same
        clock and size, but it is not an addition anywhere, so only the brake could be troubled by it
        and it is the brake, not the path, that keeps this case out of `_moving_renamed`.
        """
        self.in_sync_pair("fa/sub/a.txt", b"one")
        self.add(1, "fa/keep/a.txt", b"one", when=OLD)
        self.add(2, "fa/keep/a.txt", b"one", when=OLD)
        self.remember()
        self.move_on_side(2, "fa/sub/a.txt", "fb/other/a.txt")
        plan = self.plan()
        self.assertEqual(
            {"fa/sub/a.txt": "fb/other/a.txt"},
            plan.movon1,
            f"a name with no rival needs no second witness\nlist1={plan.list1} list2={plan.list2}",
        )
        self.assertEqual({}, plan.delon1 | plan.delon2)

    def test_a_renamed_folder_witnessed_by_one_pair_alone_is_refused(self):
        """What the path tie-break must not do: believe a rewrite nobody else vouches for.

        `fb/sub/f` is the only name that could carry `fa/sub/f`, and one pair does say a folder was
        renamed -- but a rival sat in the same bucket, so the claim is refused: the user's `mv` may
        not have been a folder rename at all, and a wrong move deletes a file nobody removed.
        """
        self.in_sync_pair("fa/sub/f", b"one")
        self.remember()  # the memory first: the rival below must arrive as a genuinely new name
        self.add(2, "fc/x/f", b"one", when=OLD)  # same clock and size, another shape: the rival
        self.move_on_side(2, "fa/sub/f", "fb/sub/f")
        plan = self.plan()
        self.assertEqual({}, plan.movon1, "one pair, with a rival in the bucket, is not evidence")
        self.assertEqual({"fa/sub/f"}, set(plan.delon1))
        self.assertEqual({"fb/sub/f", "fc/x/f"}, set(plan.delon2))


class TestWhatIsNotAMoveYet(MoveCase):
    """An unrecognized move falls back to today's behavior, never to a new deletion path.

    Each test here is a case the batch must refuse, so the plan keeps exactly the shape a plain delete plus add has.
    """

    def test_without_the_memory_of_both_sides_nothing_is_a_move(self):
        """The no-witness case, and the reason the witness is the snapshot rather than a guess.

        Same trees as the move test, no earlier run: `fa/x.txt` is still deleted from dir1 and
        `fb/x.txt` from dir2 -- which is what `test_plan.py` pins too.
        """
        self.in_sync_pair()
        self.write_rc()  # a clock to be older than, but no run: so no memory of either side
        self.move_on_side(2, "fa/x.txt", "fb/x.txt")
        plan = self.plan()
        self.assertEqual({}, plan.movon1, "no memory means no evidence, and no guessing")
        self.assertEqual({"fa/x.txt"}, set(plan.delon1))
        self.assertEqual({"fb/x.txt"}, set(plan.delon2))

    def test_an_ambiguous_destination_falls_back_instead_of_guessing(self):
        self.in_sync_pair()
        self.remember()
        self.move_on_side(2, "fa/x.txt", "fb/x.txt")
        os.makedirs(os.path.join(self.d2, "fc"))
        shutil.copy2(
            os.path.join(self.d2, "fb", "x.txt"), os.path.join(self.d2, "fc", "x.txt")
        )  # same size, same mtime, two candidates
        plan = self.plan()
        self.assertEqual({}, plan.movon1, "two destinations is a conflict, not a coin toss")
        self.assertEqual({"fa/x.txt"}, set(plan.delon1), "the fallback must stay today's deletion")
        self.assertEqual({"fb/x.txt", "fc/x.txt"}, set(plan.delon2))

    def test_an_unknown_size_is_never_evidence(self):
        """The `-1` trap straight to the matcher: two unknown sizes are not the same file.

        A listing yields `-1` when the size column cannot be read, so it is fabricated here rather
        than staged on disk -- no rsync listing can be coaxed into that shape on command.
        """
        plan = load_sync().Plan(types.SimpleNamespace())
        plan.inventory1 = {"fa/x.txt": MOVED[0:1] + (-1,)}
        plan.inventory2 = dict(plan.inventory1)
        delon = {"fa/x.txt": MOVED[0:1] + (-1,)}
        delon_other = {"fb/x.txt": MOVED[0:1] + (-1,)}
        addto = {"fb/x.txt": MOVED[0:1] + (-1,)}  # the same file, renamed, also unreadable
        self.assertEqual(
            {},
            plan._moving_list(addto, delon, delon_other),
            "-1 == -1 must never count as a match, in either half of the matcher",
        )
        self.assertEqual({"fa/x.txt"}, set(delon), "a refused candidate stays a deletion")
        self.assertEqual({"fb/x.txt"}, set(addto), "and so does its destination")


class TestFileRenameIsAMove(MoveCase):
    """`mv d2/fa/x.txt d2/fa/y.txt`: the same folder, a new name -- `_moving_files`'s case.

    The evidence is the same two-sided witness a folder rename needs: both sides' memory still
    know the old name, and the new one is in neither. What makes it a *file* rename is that the pair
    sits in `addto`/`delon` of one side, not in the other side's delete list -- and that is exactly
    the shape the author refused to use for cross-side moves: a move is inferred from the memory of
    what was there, never from what the other side gained.

    `addto` can only ever hold a name **younger** than the clock, so what this class covers is the
    rename *and edit*: a file whose mtime survived the `mv` is never an addition, and that shape --
    the one a user produces by typing `mv` -- is `TestAPlainMvIsAMove`'s.
    """

    def rename_on_side(self, side, src, dst):
        """`mv fa/x.txt fa/y.txt` **and then** a rewrite: the rename-and-edit shape.

        The destination is stamped NEW on purpose, which is what makes it the shape `_moving_files`
        can see: `mv` does not touch mtime, so a *literal* `mv` of an old file leaves the new name
        old too, and an old one-sided name is a deletion candidate -- `_addition_list` is the only
        list that can hold a destination, and it keeps only names younger than the clock. So this
        helper stands for a file renamed *and* rewritten between two runs; `move_on_side` (no
        re-stamping) is the author's plain `mv`, and `TestAPlainMvIsAMove` is its coverage.
        """
        self.move_on_side(side, src, dst)
        root = self.d1 if side == 1 else self.d2
        fresh = _epoch(NEW)
        os.utime(os.path.join(root, dst), (fresh, fresh))

    def test_a_file_renamed_inside_one_folder_is_a_move_on_the_other(self):
        self.in_sync_pair()
        self.remember()
        self.rename_on_side(2, "fa/x.txt", "fa/y.txt")
        plan = self.plan()  # the maps, read before anything can save over them
        # "q" at the plan dialog: the run ends there, so the memory the move is witnessed by survives
        res = self.run_sync(dryrun=False, answers="q\n")
        self.assertEqual(
            {"fa/x.txt": "fa/y.txt"},
            plan.movon1,
            "dir1 must rename, not delete+add\n"
            f"list1={plan.list1} list2={plan.list2}\n"
            f"inv1={plan.inventory1} inv2={plan.inventory2}\n"
            f"addto1={plan.addto1} delon1={plan.delon1}",
        )
        self.assertEqual(
            {}, plan.movon2, "dir2 already did the move: it must not be told to undo it"
        )
        self.assertEqual({}, plan.delon1 | plan.delon2, "nothing may be deleted anywhere")
        self.assertEqual({}, plan.addto1 | plan.addto2, "and nothing may be copied either")
        self.assertEqual([("fa/x.txt", "fa/y.txt")], res.moves(1), res.out)

    def test_the_mirror_image_when_dir1_is_the_side_that_moved_it(self):
        self.in_sync_pair()
        self.remember()
        self.rename_on_side(1, "fa/x.txt", "fa/y.txt")
        plan = self.plan()
        self.assertEqual({"fa/x.txt": "fa/y.txt"}, plan.movon2)
        self.assertEqual({}, plan.movon1)
        self.assertEqual({}, plan.delon1 | plan.delon2 | plan.addto1 | plan.addto2)

    def test_a_file_moved_deeper_into_the_same_side_is_a_move_too(self):
        """The rule is "the memory knows the old name", not "the folder changed"."""
        self.in_sync_pair()
        self.remember()
        self.rename_on_side(2, "fa/x.txt", "fa/deeper/in/x.txt")
        plan = self.plan()
        self.assertEqual(
            {"fa/x.txt": "fa/deeper/in/x.txt"},
            plan.movon1,
            f"list2={plan.list2}\ninv2={plan.inventory2}\n"
            f"addto1={plan.addto1} delon1={plan.delon1}",
        )
        self.assertEqual({}, plan.delon1 | plan.delon2)

    def test_two_files_renamed_in_one_folder_are_two_moves(self):
        self.in_sync_pair("fa/x.txt")
        self.add(1, "fa/y.txt", b"more", when=OLD)
        self.add(2, "fa/y.txt", b"more", when=OLD)
        self.remember()
        self.rename_on_side(2, "fa/x.txt", "fa/one.txt")
        self.rename_on_side(2, "fa/y.txt", "fa/two.txt")
        plan = self.plan()
        self.assertEqual({"fa/x.txt": "fa/one.txt", "fa/y.txt": "fa/two.txt"}, plan.movon1)
        self.assertEqual({}, plan.delon1 | plan.delon2)

    def test_a_folder_rename_and_a_file_rename_in_the_same_run_are_both_moves(self):
        """The two halves must not eat each other's evidence: dirs run first, files see what is left."""
        self.in_sync_pair("fa/x.txt")
        self.add(1, "fa/y.txt", b"more", when=OLD)
        self.add(2, "fa/y.txt", b"more", when=OLD)
        self.remember()
        self.move_on_side(2, "fa/x.txt", "fb/x.txt")  # folder rename: mtime must stay
        self.rename_on_side(2, "fa/y.txt", "fa/two.txt")  # file rename, same run
        plan = self.plan()
        self.assertEqual({"fa/x.txt": "fb/x.txt", "fa/y.txt": "fa/two.txt"}, plan.movon1)
        self.assertEqual({}, plan.delon1 | plan.delon2)

    def test_a_renamed_file_that_is_newer_than_the_clock_is_still_not_seen(self):
        """The handoff's open question, pinned as behavior: no delete entry, so no evidence.

        A move preserves mtime, so this only happens for a file created after the last sync and
        renamed before the next one. It stays delete+add rather than becoming a guess.
        """
        self.in_sync_pair()
        self.remember()
        fresh = self.add(2, "fa/new.txt", b"brand new", when=NEW)
        saved = self.run_sync(dryrun=False, answers="r\n")  # copy it over and remember the name
        self.assertEqual(0, saved.rc, saved.out)
        self.assertIn(
            "fa/new.txt",
            self.inv_text(),
            f"the memory must know the name before it moves:\n{saved.out}",
        )
        os.rename(fresh, os.path.join(self.d2, "fa", "brand-new.txt"))
        plan = self.plan()
        self.assertEqual(
            {},
            plan.movon1,
            "younger than the clock: it is in no delete list, so nothing witnesses it",
        )


class TestAMoveIsNeverCrossSide(MoveCase):
    """The author's "no cross moves!" (2026-10-21): a move is never inferred from the other side.

    These are the shapes that *look* like a move if you match what one side gained against what the
    other side lost. They must stay today's delete+add: the memory of both sides is the only
    witness this program trusts, and a gain has none.
    """

    def test_a_file_gained_by_one_side_and_lost_by_the_other_is_not_a_move(self):
        """dir1 gained `b/x.txt`, dir2 lost `a/x.txt`, no local rename: the classic cross-side trap.

        Built by *syncing first* and then renaming one copy on each side, so both names are in both
        sides' memory -- the strongest case for "obviously the same file moved". It is still refused:
        `a/x.txt` is not in dir1's delete list and `b/x.txt` is not in dir2's, so no local rename
        witnessed either half of the pair.
        """
        for side in (1, 2):  # four distinct names, so a cross-side claim is distinguishable
            self.add(side, "a/x.txt", b"aaaa", when=OLD)
            self.add(side, "b/x.txt", b"bbbb", when=OLD)
        self.remember()  # both sides identical, so this run is idle and answers the idle question
        # each side renames one of its own copies into a name the other side still has: a real local
        # move, and also the shape a cross-side matcher would love -- dir1 lost a/x.txt, which dir2
        # still carries, and dir2 holds c/x.txt with the very same bytes
        os.makedirs(os.path.join(self.d1, "c"))
        os.rename(os.path.join(self.d1, "a", "x.txt"), os.path.join(self.d1, "c", "x.txt"))
        os.makedirs(os.path.join(self.d2, "e"))
        os.rename(os.path.join(self.d2, "b", "x.txt"), os.path.join(self.d2, "e", "x.txt"))
        plan = self.plan()
        # dir1 renamed its own a/x.txt to c/x.txt, so dir2 must be the side told to rename; the
        # naming is by side number, so the two maps must not be able to trade places
        self.assertEqual(
            {"b/x.txt": "e/x.txt"},
            plan.movon1,
            f"dir1 is told to follow only dir2's rename, never dir1's own:\n"
            f"list1={plan.list1}\nlist2={plan.list2}\n"
            f"delon1={plan.delon1} delon2={plan.delon2}\n"
            f"addto1={plan.addto1} addto2={plan.addto2}",
        )
        self.assertEqual(
            {"a/x.txt": "c/x.txt"},
            plan.movon2,
            f"and dir2 only dir1's -- no map ever names a file the other side lost:\n"
            f"movon1={plan.movon1} movon2={plan.movon2}",
        )

    def test_a_file_added_on_one_side_never_matches_a_deletion_on_the_other(self):
        """`addto` is only ever the *destination* half: a new name alone is evidence of nothing."""
        self.in_sync_pair()
        self.add(2, "fb/other.txt", b"content", when=NEW)  # dir2-only, and new: an addition to copy
        saved = self.run_sync(dryrun=False, answers="r\n")  # copy it, and remember it
        self.assertEqual(0, saved.rc, saved.out)
        self.assertIn(
            "fb/other.txt",
            self.inv_text(),
            f"the decoy must be in the memory to be a decoy:\n{saved.out}",
        )
        os.remove(os.path.join(self.d1, "fa", "x.txt"))  # dir1 lost it: dir2 must delete it too
        plan = self.plan()
        self.assertEqual(
            {},
            plan.movon1 | plan.movon2,
            "an old one-sided file is a deletion, not the tail of a move",
        )
        self.assertEqual({"fa/x.txt"}, set(plan.delon2))


TOKEN = "spark/huggingface-token.txt"  # the author's real file, the one the plan offered to delete
KEY = "spark/key-huggingface.txt"  # ... under the name the author gave it
EXA = "spark/key-exa-server.txt"  # added in the same run, and the decoy the size match wants
BYTES40 = b"T" * 40  # a fixed-length token: two keys of the same length are the normal case
OTHER = "2019-01-01 00:00:00"  # older than the clock and not OLD: same size, a different file


class TestAPlainMvIsAMove(MoveCase):
    """`mv spark/huggingface-token.txt spark/key-huggingface.txt`, nothing else: **the shape that loses the file on both sides**.

    `rename(2)` leaves mtime alone, so the renamed file is still older than the clock: it lands in
    `delon` of the side that holds it, the abandoned name lands in the other side's `delon`, and
    `addto` -- the only place `_moving_files` looks for a destination -- can hold neither. So
    `_moving_renamed` pairs the two delete lists instead, on the witness a folder rename already
    needs (both memories know the old name at that stamp, the new name sits in neither) plus the
    stamp itself -- and **nothing else**: the author's ruling 2026-10-24 ("(b) Go") widened it to a
    rename that changed folder *and* name, under two brakes -- the fingerprint must belong to no
    other name the run can see, and any pair resting on date and size alone carries a ` ~` in the
    plan. The fixture is `move_on_side` -- a
    real `os.rename`, **not** re-stamped: `rename_on_side` stamps the destination NEW, which is the
    rename-and-edit shape, and using it for every file case is how the suite stayed green while the
    program deleted the author's file on both machines. The mutants of each rule are in
    `TestTheChecksThatBiteOnAPlainMv`, the damage this accepts is pinned by
    `TestTheAcceptedRiskOfAnInferredMove`.
    """

    def author_pair(self):
        """One 40-byte token on both sides, and one real run that witnessed it on both."""
        self.in_sync_pair(TOKEN, BYTES40)
        self.remember()

    def test_a_plain_mv_in_its_own_folder_is_a_move_on_the_other_side(self):
        self.author_pair()
        self.move_on_side(1, TOKEN, KEY)
        plan = self.plan()
        self.assertEqual(
            {TOKEN: KEY},
            plan.movon2,
            "dir2 still holds the old name, so dir2 is the side that renames\n"
            f"list1={plan.list1} list2={plan.list2}\n"
            f"inv1={plan.inventory1} inv2={plan.inventory2}\n"
            f"delon1={plan.delon1} delon2={plan.delon2}",
        )
        self.assertEqual({}, plan.movon1, "dir1 already renamed: it must not be told to undo it")
        self.assertEqual({}, plan.delon1 | plan.delon2, "nothing may be deleted anywhere")
        self.assertEqual({}, plan.addto1 | plan.addto2, "and nothing may be copied either")

    def test_the_mirror_image_when_dir2_is_the_side_that_renamed_it(self):
        self.author_pair()
        self.move_on_side(2, TOKEN, KEY)
        plan = self.plan()
        self.assertEqual({TOKEN: KEY}, plan.movon1)
        self.assertEqual({}, plan.movon2)
        self.assertEqual({}, plan.delon1 | plan.delon2 | plan.addto1 | plan.addto2)

    def test_the_authors_case_a_renamed_key_and_a_new_key_in_one_run(self):
        """What the author ran on `asset`: rename one key, add another. One move, one add, no delete.

        Both files are 40 bytes, because that is what fixed-length tokens do to a size-only match:
        given first refusal, `_moving_files` hands the remote's old name to the unrelated new file
        and the local renamed copy is deleted -- both names gone, printed as a cyan move.
        """
        self.author_pair()
        self.move_on_side(1, TOKEN, KEY)
        self.add(1, EXA, b"E" * 40, when=NEW)
        plan = self.plan()
        self.assertEqual({TOKEN: KEY}, plan.movon2, "the stamp-exact partner wins the pair")
        self.assertNotIn(EXA, plan.movon2.values(), "an unrelated new file is no destination")
        self.assertEqual({EXA}, set(plan.addto2), "the new key is what actually needs copying")
        self.assertEqual({}, plan.delon1 | plan.delon2, "and nothing anywhere is deleted")

    def test_a_plain_mv_without_a_memory_on_either_side_is_still_h1(self):
        """The saved memory's witness or nothing: no earlier run, so the two names stay deletions."""
        self.in_sync_pair(TOKEN, BYTES40)
        self.write_rc()  # a clock to be older than, but no run: so no memory of either side
        self.move_on_side(1, TOKEN, KEY)
        plan = self.plan()
        self.assertEqual({}, plan.movon1 | plan.movon2, "no memory means no evidence, no guessing")
        self.assertEqual({KEY}, set(plan.delon1), "no memory means the rename stays a delete")
        self.assertEqual({TOKEN}, set(plan.delon2))

    def test_a_same_size_file_of_another_mtime_is_not_the_renamed_one(self):
        """Same folder, same size, another mtime: that is a different file, so it is no candidate."""
        self.author_pair()
        self.move_on_side(1, TOKEN, KEY)
        self.add(1, EXA, BYTES40, when=OTHER)  # dir1-only and old, and no memory of it anywhere
        plan = self.plan()
        self.assertEqual({TOKEN: KEY}, plan.movon2, "only one name carries the remembered stamp")
        self.assertEqual(
            {EXA},
            set(plan.addto2),
            "the other is what the memory says it is: a file added here, to be copied",
        )
        self.assertEqual(
            {}, plan.delon1, "no memory holds it and no move pass weighed it, so it is no deletion"
        )

    def test_two_names_carrying_the_stamp_refuse_the_pair(self):
        """Two candidates is a conflict, never a coin toss."""
        self.author_pair()
        self.move_on_side(1, TOKEN, KEY)
        shutil.copy2(os.path.join(self.d1, KEY), os.path.join(self.d1, "spark/key-copy.txt"))
        plan = self.plan()  # same bytes, same mtime: nothing in the listings tells the two apart
        self.assertEqual({}, plan.movon1 | plan.movon2, "no witness picks between the two")
        self.assertEqual({KEY, "spark/key-copy.txt"}, set(plan.delon1))
        self.assertEqual({TOKEN}, set(plan.delon2), "the fallback is today's two deletions")

    def test_two_old_names_wanting_the_one_new_name_are_both_refused(self):
        """The same rule again, for the pair this pass reads: the memory knows both old names and says
        nothing about which one the user renamed."""
        for name in ("spark/token-a.txt", "spark/token-b.txt"):
            self.in_sync_pair(name, BYTES40)
        self.remember()
        for name in ("spark/token-a.txt", "spark/token-b.txt"):
            os.remove(os.path.join(self.d1, name))  # dir1 holds neither old name now
        self.add(1, KEY, BYTES40, when=OLD)  # ...and one new one, matching both by folder and stamp
        plan = self.plan()
        self.assertEqual({}, plan.movon1 | plan.movon2, "neither claim is a move")
        self.assertEqual({"spark/token-a.txt", "spark/token-b.txt"}, set(plan.delon2))
        self.assertEqual({KEY}, set(plan.delon1))
        with self.assertRaises(KeyError):  # without the refusal both land and the cleanup is twice
            # two old names and one new one are three owners of one fingerprint, so the brake covers
            # this shape first: the mutant has to take **both** guards away to reach the cleanup
            self.plan(
                script=self.mutant(
                    (self.FINGERPRINT_BRAKE, "            pass\n"), (self.NO_CLAIMS, "")
                )
            )

    def test_a_rename_of_folder_and_name_together_is_an_inferred_move(self):
        """The author's ruling 2026-10-24: a rename may change **both** halves -- and says so.

        Nothing about the two names then connects them but the stamp, so the pair carries a ` ~` in
        the plan: the user, not the program, is the one who knows whether they moved the file.
        """
        self.in_sync_pair("spark/a.txt", BYTES40)
        self.remember()
        os.makedirs(os.path.join(self.d1, "keys"))
        os.rename(os.path.join(self.d1, "spark/a.txt"), os.path.join(self.d1, "keys/b.txt"))
        plan = self.plan()
        self.assertEqual(
            {"spark/a.txt": "keys/b.txt"},
            plan.movon2,
            "folder and name both changed: still the same bytes, so still a move",
        )
        self.assertEqual({}, plan.delon1 | plan.delon2, "and nothing is deleted anywhere")
        res = self.run_sync(dryrun=True, answers="q\n")
        self.assertIn("keys/b.txt", res.marked(2), f"an inferred pair must say so:\n{res.out}")

    def test_a_plain_mv_carries_no_tilde_because_a_path_half_witnesses_it(self):
        """The marker means "date and size only", so the trusted shapes must not wear it."""
        self.author_pair()
        self.move_on_side(1, TOKEN, KEY)  # same folder: the folder half is evidence
        res = self.run_sync(dryrun=True, answers="q\n")
        self.assertEqual([(TOKEN, KEY)], res.moves(2), res.out)
        self.assertEqual(set(), res.marked(2), f"nothing here is inferred:\n{res.out}")

    def test_the_fingerprint_brake_costs_a_true_rename_whose_stamp_is_shared(self):
        """The price of the brake, pinned: a real `mv` is refused when a third name shares it.

        Three names carrying one (mtime, size) cannot be told apart by a listing, and a wrong pair
        here is a silent permanent divergence -- so the run keeps the loud shape, two red deletes.
        """
        for name in ("spark/a.txt", "notes/c.txt", "misc/d.txt"):  # one fingerprint, three names
            for side in (1, 2):
                self.add(side, name, BYTES40, when=OLD)
        self.remember()
        os.makedirs(os.path.join(self.d1, "keys"))
        os.rename(os.path.join(self.d1, "spark/a.txt"), os.path.join(self.d1, "keys/b.txt"))
        plan = self.plan()
        self.assertEqual(
            {},
            plan.movon1 | plan.movon2,
            "the fingerprint belongs to more than the pair, so nothing is a move",
        )
        self.assertEqual({"spark/a.txt"}, set(plan.delon2))
        self.assertEqual({"keys/b.txt"}, set(plan.delon1))

    def test_the_brake_costs_a_true_rename_inside_its_own_folder_too(self):
        """The shape that bit the author in real use, pinned as behavior (measured 2026-10-24).

        The cost test above is a cross-folder pair, the one that wears the ` ~`. This is the
        same-folder pair, whose folder half is real evidence -- and the brake does not care: those
        `owners` span **both whole trees**, so one unrelated byte-twin (same date to the second, same
        size) anywhere refuses a true `mv`. The plan then offers to delete the renamed file from the
        tree that holds it, and says nothing about why (see POSSIBLE IMPROVEMENTS).
        """
        for name in (
            "spark/a.txt",
            "spark/a-copy.txt",
            "misc/d.txt",
        ):  # one fingerprint, three names
            for side in (1, 2):
                self.add(side, name, BYTES40, when=OLD)
        self.remember()
        self.move_on_side(1, "spark/a.txt", "spark/b.txt")  # a plain `mv`: the folder half survived
        plan = self.plan()
        self.assertEqual(
            {},
            plan.movon1 | plan.movon2,
            "three names carry the fingerprint, so this run sees no move at all",
        )
        self.assertEqual(
            {"spark/b.txt"},
            set(plan.delon1),
            "and the user's own file falls back to a deletion, silently",
        )
        self.assertEqual({"spark/a.txt"}, set(plan.delon2))

    def test_the_plan_prints_the_plain_mv_as_one_move_and_no_deletion(self):
        self.author_pair()
        self.move_on_side(1, TOKEN, KEY)
        res = self.run_sync(dryrun=True, answers="q\n")
        self.assertEqual([(TOKEN, KEY)], res.moves(2), res.out)
        self.assertEqual([], res.names("delete", 1), res.out)
        self.assertEqual([], res.names("delete", 2), res.out)

    def test_a_real_run_renames_for_a_plain_mv(self):
        self.author_pair()
        self.move_on_side(1, TOKEN, KEY)
        before = os.stat(os.path.join(self.d2, TOKEN))
        res = self.run_sync(dryrun=False, answers="r\n")
        self.assertEqual(0, res.rc, res.out)
        self.assertIn(" moving 1 file in ", res.out, res.out)
        self.assertTrue(os.path.exists(os.path.join(self.d2, KEY)), res.out)
        self.assertFalse(os.path.exists(os.path.join(self.d2, TOKEN)), res.out)
        self.assertTrue(
            os.path.exists(os.path.join(self.d1, KEY)),
            f"the side that renamed the file keeps it, and the peer gets the rename too\n{res.out}",
        )
        after = os.stat(os.path.join(self.d2, KEY))
        self.assertEqual(before.st_ino, after.st_ino, "a rename in place, not a copy of bytes")
        self.assertEqual(
            before.st_mtime,
            after.st_mtime,
            "and mtime untouched, or the next run sees an update instead of nothing",
        )

    def test_answering_revert_gives_both_names_back_to_the_delete_passes(self):
        """`revert` means "that was not a move": both names go back, both deletions and all."""
        self.author_pair()
        self.move_on_side(1, TOKEN, KEY)
        res = self.run_sync(dryrun=False, answers="s\nr\ny\ny\n")
        self.assertEqual(0, res.rc, res.out)
        self.assertFalse(os.path.exists(os.path.join(self.d2, TOKEN)), res.out)
        self.assertFalse(
            os.path.exists(os.path.join(self.d1, KEY)),
            f"the value's stamp is older than the clock, so it went back to the other "
            f"side's delete list, not to an add:\n{res.out}",
        )


class TestTheChecksThatBiteOnAPlainMv(MoveCase):
    """Each rule of `_moving_renamed`, proven by deleting it: the author's file must go back to lost."""

    def author_pair(self):
        self.in_sync_pair(TOKEN, BYTES40)
        self.remember()

    def test_check_bites_when_the_pass_is_not_run(self):
        """Delete the call and the rename is never weighed -- and an unweighed name is no deletion:
        the renamed file comes back as a copy and only the abandoned name goes. The pass carries the
        pair and the shape of the plan, not just the cyan line.
        """
        self.author_pair()
        self.move_on_side(1, TOKEN, KEY)
        self.assertEqual({TOKEN: KEY}, self.plan().movon2, "the fixture is a move")
        plan = self.plan(script=self.mutant((self.RENAMED_CALL, "")))
        self.assertEqual({}, plan.movon1 | plan.movon2)
        self.assertEqual({KEY}, set(plan.addto2), "nothing weighed KEY, so the memory calls it new")
        self.assertEqual({TOKEN}, set(plan.delon2), "and the old name deleted from the other")

    def test_check_bites_when_the_size_only_pass_gets_first_refusal(self):
        """The ordering, pinned: run the size match first and the decoy steals the pair.

        Not a hypothetical -- this is what the shipped program planned for the author's `asset`,
        because a new key of the same length as the renamed one is the ordinary case.
        """
        self.author_pair()
        self.move_on_side(1, TOKEN, KEY)
        self.add(1, EXA, b"E" * 40, when=NEW)
        plan = self.plan(
            script=self.mutant(
                (self.RENAMED_CALL, ""), (self.FILES_CALL, self.FILES_CALL + self.RENAMED_CALL)
            )
        )
        self.assertEqual(
            {TOKEN: EXA},
            plan.movon2,
            "the mutant hands the remote's old name to the unrelated new file",
        )
        self.assertEqual(
            {}, plan.delon1, "and the file the user renamed never became a deletion either"
        )
        self.assertEqual(
            {KEY},
            set(plan.addto2),
            "it is copied instead: the plan is unsafe in a different way, not safer",
        )

    def test_check_bites_when_the_memory_is_not_consulted(self):
        """Without the witness a name pair is matched on the listings alone -- which is a guess."""
        self.in_sync_pair(TOKEN, BYTES40)
        self.write_rc()  # no run: no memory on either side
        self.move_on_side(1, TOKEN, KEY)
        self.assertEqual({}, self.plan().movon1 | self.plan().movon2, "the original refuses")
        plan = self.plan(
            script=self.mutant((self.SIZE_GUARD + self.NO_FILE_MEMORY, self.SIZE_GUARD))
        )
        self.assertEqual(
            {KEY: TOKEN},
            plan.movon1,
            "with no witness the mutant matches two names in one folder and picks the "
            "side by order: the tree that already renamed is told to rename back",
        )

    def test_check_bites_when_the_stamp_is_not_the_evidence(self):
        """Index by size alone and the same-size decoy joins the bucket: no unique name, no move."""
        self.author_pair()
        self.move_on_side(1, TOKEN, KEY)
        self.add(
            1, EXA, BYTES40, when=OTHER
        )  # same size, another mtime: only the mtime separates them
        self.assertEqual({TOKEN: KEY}, self.plan().movon2, "the fixture is a move")
        plan = self.plan(script=self.mutant((self.STAMP_INDEX, self.STAMP_INDEX_BY_SIZE)))
        self.assertEqual({}, plan.movon2, "two names answer a size lookup: the pair is refused")
        self.assertEqual({TOKEN}, set(plan.delon2), "and both names fall back to their deletions")

    def test_check_bites_when_the_fingerprint_is_not_checked(self):
        """Take the brake away and a rename is claimed on a fingerprint three names share.

        That is the case the brake exists for -- a batch copy, an extract, a folder of empty files --
        and its cost is the true rename of `test_the_fingerprint_brake_costs_a_true_rename...`.
        """
        for name in ("spark/a.txt", "notes/c.txt", "misc/d.txt"):  # one fingerprint, three names
            for side in (1, 2):
                self.add(side, name, BYTES40, when=OLD)
        self.remember()
        os.makedirs(os.path.join(self.d1, "keys"))
        os.rename(os.path.join(self.d1, "spark/a.txt"), os.path.join(self.d1, "keys/b.txt"))
        self.assertEqual({}, self.plan().movon1 | self.plan().movon2, "the original refuses")
        plan = self.plan(script=self.mutant((self.FINGERPRINT_BRAKE, "            pass\n")))
        self.assertEqual(
            {"spark/a.txt": "keys/b.txt"},
            plan.movon2,
            "the mutant moves on a fingerprint three names carry: nothing can tell them apart",
        )

    def test_check_bites_when_an_inferred_move_is_not_marked(self):
        """Hide the ` ~` and the widened rule becomes invisible at the one place it is reviewed."""
        self.in_sync_pair("spark/a.txt", BYTES40)
        self.remember()
        os.makedirs(os.path.join(self.d1, "keys"))
        os.rename(os.path.join(self.d1, "spark/a.txt"), os.path.join(self.d1, "keys/b.txt"))
        self.assertIn(
            "keys/b.txt",
            self.run_sync(dryrun=True, answers="q\n").marked(2),
            "the fixture is an inferred move",
        )
        res = self.run_sync(
            dryrun=True, answers="q\n", script=self.mutant((self.MARKER, self.MARKER_OFF))
        )
        self.assertIn("keys/b.txt", res.out, "the mutant still plans the move")
        self.assertEqual(
            set(), res.marked(2), f"and drops the only cue saying it was guessed:\n{res.out}"
        )

    def test_check_bites_when_ambiguity_is_not_refused_here(self):
        """Two guards refuse a pair with two candidates: the brake and the ``!= 1`` check.

        While the brake stands the second is unreachable -- two candidates plus the old name are
        three owners of the fingerprint -- so the mutant has to take **both** away to show the coin
        toss, the same way `TestTheChecksBite` takes both passes away for the folder shape.
        """
        self.author_pair()
        self.move_on_side(1, TOKEN, KEY)
        shutil.copy2(os.path.join(self.d1, KEY), os.path.join(self.d1, "spark/key-copy.txt"))
        self.assertEqual({}, self.plan().movon1 | self.plan().movon2, "the original refuses both")
        plan = self.plan(
            script=self.mutant(
                (self.FINGERPRINT_BRAKE, "            pass\n"),
                (self.NO_AMBIGUITY, ("            if not candidates:\n                continue\n")),
            )
        )
        self.assertEqual(
            {TOKEN: "spark/key-copy.txt"},
            plan.movon2,
            "the mutant takes the index's first candidate: that is the coin toss the rule bans",
        )

    def test_check_bites_when_an_unknown_size_is_let_to_match(self):
        """A listing yields -1 for a size column it cannot read; two -1s are not the same file."""
        unknown = (MOVED[0], -1)
        plan = load_sync().Plan(types.SimpleNamespace())
        plan.inventory1 = {TOKEN: unknown}
        plan.inventory2 = dict(plan.inventory1)
        plan.list1 = {TOKEN: unknown}
        plan.list2 = {KEY: unknown}
        delon, delon_other = {TOKEN: unknown}, {KEY: unknown}
        self.assertEqual({}, plan._moving_renamed(delon, delon_other), "-1 == -1 is not evidence")
        self.assertEqual({TOKEN}, set(delon), "a refused name stays a deletion")
        self.assertEqual({KEY}, set(delon_other), "and so does the name it was to become")
        mutant = load_sync(self.mutant((self.SIZE_GUARD, "            pass\n"))).Plan(
            types.SimpleNamespace()
        )
        mutant.inventory1 = dict(plan.inventory1)
        mutant.inventory2 = dict(plan.inventory1)
        mutant.list1 = dict(plan.list1)
        mutant.list2 = dict(plan.list2)
        self.assertEqual(
            {TOKEN: KEY},
            mutant._moving_renamed({TOKEN: unknown}, {KEY: unknown}),
            "without the guard the two unknown sizes match: that is what it prevents",
        )


class TestTheAcceptedRiskOfAnInferredMove(MoveCase):
    """What the widening of 2026-10-24 costs, pinned as behavior rather than as a promise.

    A pair whose only evidence is `(mtime, size)` can be a coincidence -- `mv spark/a.txt spark/b.txt`
    and `cp -p x spark/b.txt` leave the same four facts in the listing -- and a wrong pair here is no
    red line: one side is renamed to the other's name, both sides then hold **different bytes under
    the same name**, and the next run sees equal size and a remote stamp not older than the local one,
    which is `0 files`. The brakes make such a guess visible at the plan; they cannot make it correct.
    The same-folder shape predates the widening and wears no ` ~` -- pinning it unmarked records the
    limit of the marker, it does not approve the shape.
    """

    def false_pair(self, dest):
        """The laptop keeps `spark/a.txt`; the box deleted it and produced `dest` at the same stamp."""
        self.in_sync_pair("spark/a.txt", BYTES40)
        self.remember()
        os.remove(os.path.join(self.d1, "spark/a.txt"))  # deleted on the box
        self.add(1, dest, b"B" * 40, when=OLD)  # different bytes, a copied stamp: `cp -p`

    def test_a_false_pair_in_one_folder_is_a_move_nobody_is_warned_about(self):
        """The shape the shipped rule already accepted, and the divergence it can leave behind."""
        self.false_pair("spark/b.txt")  # same folder: a path half witnesses it, so no ` ~`
        plan = self.plan()
        self.assertEqual(
            {"spark/a.txt": "spark/b.txt"},
            plan.movon2,
            "a deletion on one side and an unexplained same-stamp name on the other",
        )
        self.assertEqual(
            {},
            plan.delon1 | plan.delon2,
            "both names left the delete lists: this plan will not say 'delete' at all",
        )
        res = self.run_sync(dryrun=False, answers="r\n")
        self.assertEqual(0, res.rc, res.out)
        self.assertTrue(os.path.exists(os.path.join(self.d1, "spark/b.txt")))
        self.assertTrue(os.path.exists(os.path.join(self.d2, "spark/b.txt")))
        with open(os.path.join(self.d1, "spark/b.txt"), "rb") as handle:
            box = handle.read()
        with open(os.path.join(self.d2, "spark/b.txt"), "rb") as handle:
            laptop = handle.read()
        self.assertNotEqual(
            box,
            laptop,
            "the two trees must hold different bytes under one name "
            "for the rest of this test to mean anything",
        )
        again = self.run_sync(dryrun=True, answers="q\n")
        self.assertIn("0 files", again.out, f"the next run cannot see the damage:\n{again.out}")

    def test_a_later_edit_then_overwrites_the_other_side_without_a_marker(self):
        """Act two of the same accident: the divergence resolves by an update that says nothing.

        The conflict marker is `dst[file][0] >= oldtime` -- the destination's stamp against the last
        run's clock -- and the destination's copy of `spark/b.txt` was created *by* the false move,
        carrying a stamp older than that clock. Nothing has moved there since the last run as far as
        the program can see, so the overwrite of the laptop's version is an ordinary update line.
        """
        self.false_pair("spark/b.txt")
        saved = self.run_sync(dryrun=False, answers="r\n")
        self.assertEqual(0, saved.rc, saved.out)
        self.add(1, "spark/b.txt", b"B" * 40, when=NEW)  # someone edits the file on the box
        plan = self.plan()
        self.assertIn(
            "spark/b.txt",
            {f.removeprefix("* ") for f in plan.updon2},
            "the box's copy is sent over the laptop's",
        )
        res = self.run_sync(dryrun=True, answers="q\n")
        self.assertNotIn(
            "* spark/b.txt",
            res.out,
            f"no conflict is reported, which is the whole cost:\n{res.out}",
        )

    def test_a_cp_p_arrival_in_another_folder_is_an_inferred_move_and_is_marked(self):
        """The same accident one folder over now rests on the stamp alone -- and says so."""
        self.false_pair("keys/b.txt")
        plan = self.plan()
        self.assertEqual({"spark/a.txt": "keys/b.txt"}, plan.movon2)
        res = self.run_sync(dryrun=True, answers="q\n")
        self.assertIn(
            "keys/b.txt",
            res.marked(2),
            f"a pair the listings cannot witness must be reviewable:\n{res.out}",
        )


class TestShowSpeaksMoves(MoveCase):
    """``show()`` renders the two move maps: one name per line, in the order move, update, add, delete.

    One name per line is the author's call (2026-10-21): "I am affraid with long names the pair will be
    hardly readable", so a move prints its old name and its new name as two indented lines and the plan
    parser stays one-name-per-line like every other block. What a move *means* -- the pair -- is pinned
    from the maps the same run built, not from the layout: the author owns the words.
    """

    LONG = "fa/" + "a-very-long-name-that-would-eat-the-terminal-if-paired-up.txt"
    LONG_TO = "fb/" + "a-very-long-name-that-would-eat-the-terminal-if-paired-up.txt"

    def shown(self, script=None, extra=(), answers=""):
        """One real run over the real trees: the plan it printed, and the maps it printed it from.

        Both from the same run, so a test cannot pass by printing a move the plan does not hold, nor by
        detecting one it never shows. ``-d`` writes nothing, so the memory the move needs survives.
        """
        res = self.run_sync(script=script, extra=extra, answers=answers)
        plan = self.plan(script=script)
        return res, plan

    def blocks(self, res):
        """The plan block's header lines, in the order printed, escapes removed.

        Read from the program's own stdout rather than from ``Result.plan()`` because this asks about
        layout -- which block, in what order, with what color -- and not about which names landed in
        which list.
        """
        return [
            _PLAIN.sub("", ln).strip()
            for ln in res.out.splitlines()
            if _BLOCK.match(_PLAIN.sub("", ln).strip())
        ]

    def test_a_moved_folder_is_shown_as_a_move_on_the_side_that_must_follow(self):
        self.in_sync_pair(self.LONG)
        self.remember()
        self.move_on_side(2, self.LONG, self.LONG_TO)
        res, plan = self.shown()
        self.assertEqual({self.LONG: self.LONG_TO}, plan.movon1, "the fixture must still be a move")
        self.assertEqual(
            [(self.LONG, self.LONG_TO)],
            res.moves(1),
            "one pair, printed old name first, under this side's header",
        )
        self.assertEqual(
            [], res.moves(2), "dir2 already did the move: showing it a move would undo the user"
        )
        self.assertEqual(
            [],
            res.names("delete", 1) + res.names("delete", 2),
            "the pair has left both delete lists, so nothing may be shown for deletion",
        )

    def test_the_move_block_comes_before_update_add_and_delete(self):
        """The author's order: move, update, add, delete -- a move is the decision the others assume.

        Three separate memory runs, one per block: a run that does work advances the clock, and the
        clock is what turns a one-sided file into a deletion (DOMAIN MEANING), so a single fixture
        cannot hold an addition, an update and a deletion at once. Each run is asserted to have
        planned what it is supposed to have remembered, so a block cannot be missing because the
        fixture never created it.
        """
        self.in_sync_pair(self.LONG)
        self.add(1, "a/stale.txt", b"gone", when=OLD)
        self.add(2, "a/stale.txt", b"gone", when=OLD)  # both trees, so both memories can witness it
        self.write_rc()
        self.assertTrue(
            self.run_sync(dryrun=False, answers="y\n").has("saving inventories"),
            "the pair must be in memory before anything moves",
        )
        self.move_on_side(2, self.LONG, self.LONG_TO)
        os.remove(
            os.path.join(self.d2, "a/stale.txt")
        )  # the peer lost it: a deletion the memory sees
        self.add(2, "a/fresh.txt", b"new", when=NEW)  # one-sided and new -> an addition to show
        self.add(1, "a/both.txt", b"one", when=OLD)
        self.add(2, "a/both.txt", b"two", when=LATER)  # both changed -> an update to show
        res, plan = self.shown(answers="r\ny\n")
        self.assertEqual(
            {self.LONG: self.LONG_TO},
            plan.movon1,
            f"the fixture must still be a move before the layout is judged:\n{res.out}",
        )
        blocks = self.blocks(res)
        self.assertEqual(
            ["move", "update", "add", "delete"],
            [b.split()[0] for b in blocks],
            f"move first, then the order the other three already have:\n{res.out}",
        )
        self.assertEqual(
            ["in", "in", "to", "from"],
            [b.split()[3] for b in blocks],
            f"a move happens inside a side, it does not travel between them:\n{blocks}",
        )
        # the same run, both halves: this fixture is the only one holding all four blocks at once,
        # so it is where "the plan is what the run does" can be pinned rather than recalled
        executed = [
            m.group(1)
            for m in re.finditer(r"\b(moving|updating|adding|deleting) \d+ files? ", res.out)
        ]
        self.assertEqual(
            [
                {"move": "moving", "update": "updating", "add": "adding", "delete": "deleting"}[
                    b.split()[0]
                ]
                for b in blocks
            ],
            executed,
            f"what show() advertises must be the order realize() performs:\n{res.out}",
        )
        self.assertEqual(
            [self.d1 + "/"] * 4,
            [b.split()[4] for b in blocks],
            f"every block here belongs to dir1:\n{blocks}",
        )
        # the names, pinned per block: a move is the old name and the new one, one per line
        self.assertEqual({self.LONG: self.LONG_TO}, plan.movon1)
        self.assertEqual([(self.LONG, self.LONG_TO)], res.moves(1), res.out)
        self.assertEqual(["a/both.txt"], res.names("update", 1), res.out)
        self.assertEqual(["a/stale.txt"], res.names("delete", 1), res.out)
        self.assertEqual(["a/fresh.txt"], res.names("add", 1), res.out)

    def test_a_move_is_counted_in_the_total_the_plan_reports(self):
        """A folder rename is 200 moves in the lists, so the total must count the maps too.

        Pinned on the number rather than on a word (``Result.idle()`` is the pattern): the author owns
        the wording of the status line, ", N files" is the claim itself.
        """
        self.in_sync_pair(self.LONG)
        self.remember()
        self.move_on_side(2, self.LONG, self.LONG_TO)
        res, plan = self.shown()
        self.assertEqual({self.LONG: self.LONG_TO}, plan.movon1)
        self.assertIn(", 1 file", res.out, f"one move is one file of work:\n{res.out}")

    def test_the_move_block_follows_the_nfiles_cap_like_the_others(self):
        """``-n 1`` prints one entry of a block and then the ``...`` tail; a move is two lines."""
        self.in_sync_pair("fa/x.txt")
        self.add(1, "fa/y.txt", b"more", when=OLD)
        self.add(2, "fa/y.txt", b"more", when=OLD)
        self.remember()
        self.move_on_side(2, "fa/x.txt", "fb/x.txt")
        self.move_on_side(2, "fa/y.txt", "fb/y.txt")
        res, plan = self.shown(extra=("-n", "1"))
        self.assertEqual(2, len(plan.movon1), "two moves, so the cap has something to cut")
        self.assertEqual(
            [("fa/x.txt", "fb/x.txt")],
            res.moves(1),
            f"-n caps entries, it does not cut a pair in half:\n{res.out}",
        )
        self.assertIn("...", res.out, "the tail that says there was more")

    def test_a_run_with_no_move_prints_no_move_block(self):
        """The empty-block guard is per block: an idle pair must not grow a ``0 files`` header."""
        self.in_sync_pair()
        self.remember()
        res, plan = self.shown()
        self.assertEqual({}, plan.movon1 | plan.movon2)
        self.assertEqual([], res.names("move", 1) + res.names("move", 2))
        self.assertFalse(
            any("move" in ln and "file" in ln for ln in res.out.splitlines()),
            f"nothing moved, so nothing to announce:\n{res.out}",
        )

    def test_the_move_block_is_cyan_and_the_empty_case_is_not(self):
        """The author's color for a move. Color is otherwise untested by choice (the harness always
        passes ``-c``), so this is the one exception, asked for by name: it drives the real
        ``colors_initialize()`` with a stand-in colorama and reads back the escape it printed.
        """
        self.in_sync_pair(self.LONG)
        self.remember()
        self.move_on_side(2, self.LONG, self.LONG_TO)
        shim = self.case + "/colorama.py"
        with open(shim, "w", encoding="utf-8") as handle:
            handle.write(
                "class Fore:\n"
                + "".join(
                    f"    {n} = '\\033[{n}m'\n"
                    for n in (
                        "RED",
                        "GREEN",
                        "BLUE",
                        "YELLOW",
                        "WHITE",
                        "CYAN",
                        "LIGHTBLACK_EX",
                        "RESET",
                    )
                )
                + "\n\nclass Style:\n"
                + "".join(f"    {n} = '\\033[{n}m'\n" for n in ("BRIGHT", "NORMAL", "RESET_ALL"))
                + "\ndef just_fix_windows_console():\n    pass\n"
            )
        env = dict(os.environ, PYTHONPATH=self.case)
        argv = [
            sys.executable,
            SRC,
            "-r",
            self.rc_path,
            "-i",
            self.inv_path,
            self.d1,
            self.d2,
            "-d",
        ]
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            env=env,
            check=False,
            input="r\ny\n",
            cwd=self.case,
        )
        head = [ln for ln in proc.stdout.splitlines() if _BLOCK.match(_PLAIN.sub("", ln).strip())]
        self.assertEqual(1, len(head), f"exactly one move header:\n{proc.stdout}")
        self.assertIn("[CYANm", head[0], f"the move block must be cyan:\n{head[0]!r}")
        # and the same color choice must not be made for a block that is empty: a second, quiet pair
        quiet = self.case + "/quiet"
        os.makedirs(quiet + "/d1/fa")
        os.makedirs(quiet + "/d2/fa")
        for side in ("d1", "d2"):
            with open(os.path.join(quiet, side, "fa", "x.txt"), "wb") as handle:
                handle.write(b"content")
            old = _epoch(OLD)
            os.utime(os.path.join(quiet, side, "fa", "x.txt"), (old, old))
        cfg = self.case + "/quiet.cfg"
        with open(cfg, "w", encoding="utf-8") as handle:
            handle.write(
                f"[.default]\ndir1 = {quiet}/d1/\ndir2 = {quiet}/d2/\n"
                f"pwdfile = \nstarttime = {START}\ninvfile = \n"
            )
        quiet_argv = [sys.executable, SRC, "-r", cfg, "-i", self.case + "/quiet.lst"]
        first = subprocess.run(
            quiet_argv,
            capture_output=True,
            text=True,
            env=env,
            check=False,
            input="y\n",
            cwd=self.case,
        )
        self.assertIn(
            "saving inventories",
            first.stdout,
            f"the quiet pair must be remembered:\n{first.stdout}",
        )
        plain = subprocess.run(
            quiet_argv,
            capture_output=True,
            text=True,
            env=env,
            check=False,
            input="r\ny\n",
            cwd=self.case,
        )
        self.assertNotIn(
            "CYAN",
            plain.stdout,
            f"nothing moved here: an empty block is gray, never cyan\n{plain.stdout}",
        )


class TestTheChecksBite(MoveCase):
    """Each rule above is proven by deleting it and watching the matching test go red."""

    NO_MEMORY = (
        "            if self.inventory1.get(file_from) != stamp or "
        "self.inventory2.get(file_from) != stamp:\n"
        "                continue  # the memory of both sides is what says this name is the "
        "old one\n"
    )
    NO_CLEANUP = "            del delon[file_from]\n            del delon_other[file_to]\n"
    # the delete-list pass empties the same two maps, so a mutant that takes only the folder pass's
    # cleanup away is masked: the pair still leaves both lists, by the other pass (measured -- the
    # test below went red on the *second* assertion, having lost the deletion the first claimed)
    NO_RENAMED_CLEANUP = (
        "            del delon[file_from]  # the old name was not deleted, it was "
        "renamed\n"
        "            del delon_other[file_to]  # and the new name is not a deletion "
        "either\n"
    )
    # the name rule lives in the index key now (one lookup instead of a rescan per witnessed
    # folder), so the mutant has to take it out of the key *and* out of the lookup: taking it out
    # of one of the two only leaves the keys unable to meet, and the move goes undetected instead
    # of falsely claimed (measured) -- which would have looked like a green mutant proving nothing
    NO_NAME_RULE = "by_key.setdefault((stamp, os.path.basename(file_to)), []).append(file_to)"
    NO_NAME_RULE_OFF = 'by_key.setdefault((stamp, ""), []).append(file_to)'
    NO_NAME_LOOKUP = "for name in by_key.get((stamp, base), ())"
    NO_NAME_LOOKUP_OFF = 'for name in by_key.get((stamp, ""), ())'
    SIZE_INDEX = "by_size.setdefault(stamp[1], []).append(file_to)"
    SIZE_INDEX_BY_MTIME = "by_size.setdefault(stamp[0], []).append(file_to)"
    NO_SIZE_RULE = (
        "            if stamp[1] < 0:  # an unknown size is never evidence\n"
        "                continue\n"
    )
    NO_FILE_SIZE_RULE = (
        "            if stamp[1] < 0:  # an unreadable size cannot match anything, "
        "not even another -1\n"
        "                continue\n"
    )
    NO_AMBIGUITY_RULE = (
        "            if len(candidates) != 1:  # choosing between two is a deletion "
        "waiting to happen\n                continue\n"
    )
    # the path tie-break is the *first* of the two refusals, so an ambiguity mutant has to take it out
    # as well: leave it in and the bucket is already emptied before the rule under test is reached
    NO_PATH_TIEBREAK = (
        "            if len(candidates) > 1:  # a basename cannot tell them apart; "
        "the path below it can\n"
        "                if support is None:\n"
        "                    support = self._rewrite_support(watched)\n"
        "                candidates = [\n                    name\n"
        "                    for name in candidates\n"
        "                    if (rewrite := self._rewrite(file_from, name)) is not "
        "None\n"
        "                    and support.get(rewrite, 0) >= MIN_REWRITE\n"
        "                ]\n"
    )
    NO_REWRITE_WITNESSES = (
        "MIN_REWRITE = 2  # moved names that must agree on one <old folder> -> "
        "<new folder> to believe it"
    )
    ONE_WITNESS_IS_ENOUGH = "MIN_REWRITE = 1  # mutant: a single pair vouches for itself"

    def test_check_bites_when_ambiguity_is_not_refused(self):
        """Take the uniqueness rule away and the ambiguous pair is silently decided for the user."""
        self.in_sync_pair()
        self.remember()
        self.move_on_side(2, "fa/x.txt", "fb/x.txt")
        os.makedirs(os.path.join(self.d2, "fc"))
        shutil.copy2(os.path.join(self.d2, "fb", "x.txt"), os.path.join(self.d2, "fc", "x.txt"))
        # both halves refuse an ambiguous pair, so the mutant must take the *other* half away too:
        # with the file pass left in, the folder move the dirs mutant decides is undone by the file
        # pass, which sees fb/x.txt as an unclaimed new name and fb/x.txt -> fc/x.txt as a rename
        plan = self.plan(
            script=self.mutant(
                (
                    self.NO_AMBIGUITY_RULE,
                    "            if not candidates:\n                continue\n",
                ),
                (self.NO_PATH_TIEBREAK, "            pass\n"),
                (
                    MoveCase.NO_FILE_AMBIGUITY_RULE,
                    "            if not candidates:\n                continue\n",
                ),
            )
        )
        self.assertEqual(
            {"fa/x.txt": "fb/x.txt"},
            plan.movon1,
            "the mutant picks one of the two; the original must refuse both",
        )

    def test_check_bites_when_the_path_is_not_asked_of_an_ambiguous_bucket(self):
        """The tie-break is what detects the reported failure, so deleting it must lose the failure.

        The original finds both moves; without the path test the bucket holds two names and the pass
        refuses them, which is the delete on each side the author hit. Nothing downstream picks them
        up either: the fingerprint sits on four names, so the brake stops the other two passes.
        """
        self.in_sync_pair("fa/sub1/file.txt", b"same")
        self.add(2, "fa/sub2/file.txt", b"same", when=OLD)
        self.add(1, "fa/sub2/file.txt", b"same", when=OLD)
        self.remember()
        self.move_on_side(2, "fa/sub1/file.txt", "fb/sub1/file.txt")
        self.move_on_side(2, "fa/sub2/file.txt", "fb/sub2/file.txt")
        self.assertEqual(2, len(self.plan().movon1), "the original detects both files")
        plan = self.plan(script=self.mutant((self.NO_PATH_TIEBREAK, "            pass\n")))
        self.assertEqual({}, plan.movon1, "with no path to split the bucket, nothing is a move")
        self.assertEqual({"fa/sub1/file.txt", "fa/sub2/file.txt"}, set(plan.delon1))
        self.assertEqual({"fb/sub1/file.txt", "fb/sub2/file.txt"}, set(plan.delon2))

    def test_check_bites_when_one_pair_is_witness_enough(self):
        """MIN_REWRITE is the coin-toss guard: delete it and a lone pair claims a folder rename."""
        self.in_sync_pair("fa/sub/f", b"one")
        self.remember()
        self.add(2, "fc/x/f", b"one", when=OLD)  # the rival that makes the bucket worth splitting
        self.move_on_side(2, "fa/sub/f", "fb/sub/f")
        self.assertEqual(
            {}, self.plan().movon1, "the original refuses a rewrite nobody vouches for"
        )
        plan = self.plan(
            script=self.mutant((self.NO_REWRITE_WITNESSES, self.ONE_WITNESS_IS_ENOUGH))
        )
        self.assertEqual(
            {"fa/sub/f": "fb/sub/f"},
            plan.movon1,
            "the mutant believes its single pair; the original must not",
        )

    def test_check_bites_when_the_memory_is_not_consulted(self):
        """Delete the witness check and the no-memory test is the one that goes red."""
        self.in_sync_pair()
        self.write_rc()  # a clock, but no run: so still no memory on either side
        self.move_on_side(2, "fa/x.txt", "fb/x.txt")
        plan = self.plan(script=self.mutant((self.NO_MEMORY, ""), (MoveCase.NO_FILE_MEMORY, "")))
        self.assertEqual(
            {"fa/x.txt": "fb/x.txt"},
            plan.movon1,
            "the mutant found a move with no memory at all; the original must not",
        )

    def test_check_bites_when_the_lists_are_not_cleaned(self):
        """Detecting a move but leaving the pair in the delete lists is a lost file wearing a hat."""
        self.in_sync_pair()
        self.remember()
        self.move_on_side(2, "fa/x.txt", "fb/x.txt")
        plan = self.plan(
            script=self.mutant(
                (self.NO_CLEANUP, "            pass\n"),
                (self.NO_RENAMED_CLEANUP, "            pass\n"),
            )
        )
        self.assertEqual({"fa/x.txt": "fb/x.txt"}, plan.movon1, "the mutant must still detect it")
        self.assertEqual(
            {"fa/x.txt"}, set(plan.delon1), "and must still delete: the cleanup is the point"
        )

    def test_check_bites_when_the_name_rule_is_dropped(self):
        """The file name is the whole discriminator, so deleting it must expose a batch violation.

        "different folder" needs no check of its own: one name cannot sit in both sides' delete lists
        at once (each excludes what the other has), so same-name-plus-different-key already means the
        folder moved. Take the name check away and a plain file rename is claimed as a move.
        """
        self.in_sync_pair()
        self.remember()
        self.move_on_side(2, "fa/x.txt", "fa/y.txt")
        plan = self.plan(
            script=self.mutant(
                (self.NO_NAME_RULE, self.NO_NAME_RULE_OFF),
                (self.NO_NAME_LOOKUP, self.NO_NAME_LOOKUP_OFF),
            )
        )
        self.assertEqual(
            {"fa/x.txt": "fa/y.txt"},
            plan.movon1,
            "the mutant claims a name change as a move; the original must refuse",
        )

    def test_check_bites_when_the_file_index_is_not_keyed_by_size(self):
        """Size is the evidence, so the index that replaces the scan must be keyed by it.

        Measured: key the buckets by mtime instead and the file pass finds no candidate at all --
        the pair falls back to `delon1={fa/x.txt}` plus `addto1={fa/y.txt}`, which is the shape that loses the file,
        the delete+add this feature exists to prevent. A slower scan and a wrong index are not the
        same mutant: the scan was correct, so nothing here would have gone red.
        """
        self.in_sync_pair()
        self.remember()
        self.move_on_side(2, "fa/x.txt", "fa/y.txt")
        fresh = _epoch(NEW)  # the destination has to be an addition for the file pass to see it
        os.utime(os.path.join(self.d2, "fa/y.txt"), (fresh, fresh))
        self.assertEqual({"fa/x.txt": "fa/y.txt"}, self.plan().movon1, "the fixture must be a move")
        plan = self.plan(script=self.mutant((self.SIZE_INDEX, self.SIZE_INDEX_BY_MTIME)))
        self.assertEqual({}, plan.movon1, "no bucket answers a size lookup: nothing is a move")
        self.assertEqual({"fa/x.txt"}, set(plan.delon1), "and the pair stays the delete it was")
        self.assertEqual(
            {"fa/y.txt"}, set(plan.addto1), "plus the add, as an unclaimed rename leaves it"
        )

    NO_MOVE_BLOCK = (
        "        if self.args.verbose or len(self.movon1) > 0:\n"
        "            self._show_moved(mov1color, self.args.dir1name, self.movon1)\n"
    )
    NO_PAIR_LINE = (
        "            print(f\" {'~' if self._inferred(file_from, file_to) else ' '} "
        'to:", file_to)\n'
    )
    NO_PAIR_REPLACEMENT = "            pass  # the mutant shows one name of the pair\n"
    ONE_NAME_BLOCK = "            self._show_moved(mov1color, self.args.dir1name, self.movon1)"
    ONE_NAME_REPLACEMENT = (
        '            self._show_out("move", "in", mov1color, self.args.dir1name, dict(self.movon1))'
    )
    GRAY_MOVES = "        mov1color = Fore.CYAN if len(self.movon1) > 0 else Fore.LIGHTBLACK_EX\n"
    MOVES_UNCOUNTED = "        len(plan.movon1)\n        + len(plan.movon2)\n"

    def test_check_bites_when_the_move_block_is_not_printed(self):
        """The whole point of this batch: a move nobody can see is a move the user cannot check."""
        self.in_sync_pair()
        self.remember()
        self.move_on_side(2, "fa/x.txt", "fb/x.txt")
        res = self.run_sync(script=self.mutant((self.NO_MOVE_BLOCK, "            pass\n")))
        self.assertEqual([], res.moves(1), "the mutant prints no move block at all")
        self.assertEqual(
            {"fa/x.txt": "fb/x.txt"},
            self.plan().movon1,
            "the move is still there, invisible: which is exactly the bug this catches",
        )

    def test_check_bites_when_the_new_name_is_not_printed(self):
        """A move shown as one name is indistinguishable from a deletion of that name."""
        self.in_sync_pair()
        self.remember()
        self.move_on_side(2, "fa/x.txt", "fb/x.txt")
        one_name = self.run_sync(script=self.mutant((self.NO_PAIR_LINE, self.NO_PAIR_REPLACEMENT)))
        self.assertRaises(AssertionError, one_name.moves, 1)
        self.assertEqual(
            ["from: fa/x.txt"],
            one_name.names("move", 1),
            "the mutant prints the old name alone; the original prints both",
        )
        # and the pair is what says "renamed": printed by the plain printer the same map reads as
        # one name, which is exactly what a deletion of that name looks like
        mixed = self.run_sync(script=self.mutant((self.ONE_NAME_BLOCK, self.ONE_NAME_REPLACEMENT)))
        self.assertRaises(AssertionError, mixed.moves, 1)
        self.assertEqual(
            ["fa/x.txt"],
            mixed.names("move", 1),
            f"the plain printer loses the destination:\n{mixed.out}",
        )

    def test_check_bites_when_moves_are_not_cyan(self):
        """The color is the only way a move reads as neither an update nor a deletion."""
        self.in_sync_pair()
        self.remember()
        self.move_on_side(2, "fa/x.txt", "fb/x.txt")
        shim = self.case + "/colorama.py"
        with open(shim, "w", encoding="utf-8") as handle:
            handle.write(
                "class Fore:\n"
                + "".join(
                    f"    {n} = '\\033[{n}m'\n"
                    for n in (
                        "RED",
                        "GREEN",
                        "BLUE",
                        "YELLOW",
                        "WHITE",
                        "CYAN",
                        "LIGHTBLACK_EX",
                        "RESET",
                    )
                )
                + "\n\nclass Style:\n"
                + "".join(f"    {n} = '\\033[{n}m'\n" for n in ("BRIGHT", "NORMAL", "RESET_ALL"))
                + "\ndef just_fix_windows_console():\n    pass\n"
            )
        env = dict(os.environ, PYTHONPATH=self.case)
        argv = [
            sys.executable,
            self.mutant((self.GRAY_MOVES, "        mov1color = Fore.LIGHTBLACK_EX\n")),
            "-r",
            self.rc_path,
            "-i",
            self.inv_path,
            self.d1,
            self.d2,
            "-d",
        ]
        res = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            env=env,
            check=False,
            input="r\ny\n",
            cwd=self.case,
        )
        head = [ln for ln in res.stdout.splitlines() if _BLOCK.match(_PLAIN.sub("", ln).strip())]
        self.assertEqual(1, len(head), f"the mutant must still print the block:\n{res.stdout}")
        self.assertNotIn(
            "[CYANm",
            head[0],
            f"without the color choice the block is gray like an empty one:\n{head[0]!r}",
        )

    def test_check_bites_when_moves_are_not_counted(self):
        """Uncounted, a run whose only work is a move reports itself as having nothing to do."""
        self.in_sync_pair()
        self.remember()
        self.move_on_side(2, "fa/x.txt", "fb/x.txt")
        res = self.run_sync(script=self.mutant((self.MOVES_UNCOUNTED, "")))
        self.assertIn(
            ", 0 files", res.out, f"the mutant must lose the move from the total:\n{res.out}"
        )

    def test_check_bites_when_the_size_is_not_checked(self):
        self.in_sync_pair()
        self.remember()
        self.move_on_side(2, "fa/x.txt", "fb/x.txt")
        plan = self.plan(script=self.mutant((self.NO_SIZE_RULE, "")))
        self.assertEqual(
            {"fa/x.txt": "fb/x.txt"}, plan.movon1, "the real sizes match, so both find it"
        )
        unknown = {"fa/x.txt": MOVED[0:1] + (-1,)}, {"fb/x.txt": MOVED[0:1] + (-1,)}
        # the folder pass is taken away so this pins the file pass's own guard: with both halves
        # present, the dirs pass claims the pair first and the file guard is never reached
        plan2 = load_sync(
            self.mutant((self.NO_FILE_SIZE_RULE, ""), (self.NO_DIRS_PASS, self.NO_DIRS_REPLACEMENT))
        ).Plan(types.SimpleNamespace())
        plan2.inventory1 = dict(unknown[0])
        plan2.inventory2 = dict(unknown[0])
        self.assertEqual(
            {"fa/x.txt": "fb/x.txt"},
            plan2._moving_list(dict(unknown[1]), dict(unknown[0]), dict(unknown[0])),
            "without the guard, two unknown sizes match: that is what the check prevents",
        )

    NO_FILE_COLLISION = (
        "        self._refuse_double_claims(out, claims)  # two old names for one new file name\n"
    )
    NO_DIRS_COLLISION = (
        "        self._refuse_double_claims(out, claims)  # two old folders for one "
        "new folder name\n"
    )

    def test_check_bites_when_one_new_name_is_claimed_by_two_old_ones(self):
        """Two old names, one new one, same size: ambiguity, so **neither** is a move.

        The author's ruling, 2026-10-21 ("refuse both"), on the mirror of the shape
        ``len(candidates) != 1`` already refuses. The witness says both old names were there; nothing
        in it says which one the other side kept, so any pick is ``sorted()`` -- and the plan would
        print that guess in cyan and copy **nothing**, leaving the two trees holding different bytes
        under one name (measured with three 7-byte payloads: ``XXX``/``YYY``/``ZZZ``). Refused, the
        pair is the pre-feature delete+add exactly: both old names stay deletions, the new one stays
        an addition, and nothing is half-applied.
        """
        self.add(1, "fa/x.txt", b"XXXXXXX", when=OLD)
        self.add(2, "fa/x.txt", b"XXXXXXX", when=OLD)
        self.add(1, "fa/y.txt", b"YYYYYYY", when=OLD)
        self.add(2, "fa/y.txt", b"YYYYYYY", when=OLD)
        self.remember()
        for gone in ("fa/x.txt", "fa/y.txt"):
            os.remove(os.path.join(self.d2, gone))
        self.add(2, "fa/z.txt", b"ZZZZZZZ", when=NEW)  # the one name both old ones could be
        plan = self.plan()
        self.assertEqual(
            {}, plan.movon1, f"one destination, two witnesses: no move at all: {plan.movon1}"
        )
        self.assertEqual(
            {"fa/x.txt", "fa/y.txt"},
            set(plan.delon1),
            f"both stay deletions: nothing was proven about either\n{plan.delon1}",
        )
        self.assertEqual(
            {"fa/z.txt"},
            set(plan.addto1),
            "the new name is still copied over: no half-pair survives the refusal",
        )
        with self.assertRaises(KeyError):
            self.plan(script=self.mutant((self.NO_FILE_COLLISION, "")))

    def test_check_bites_when_one_old_folder_is_claimed_by_two_new_ones(self):
        """The folder pass holds the same rule for the mirror shape, and needs it just as badly.

        Two folders' worth of an old file on this side, one folder on the other side that lost it:
        both of mine want to become that one. Refused, every name keeps the list it was in -- without
        the refusal, both are put in the map and ``del delon_other[file_to]`` runs twice on one key.
        """
        self.in_sync_pair("a/x.txt")
        self.add(1, "b/x.txt", b"content", when=OLD)
        self.add(2, "b/x.txt", b"content", when=OLD)
        self.remember()
        for gone in ("a/x.txt", "b/x.txt"):
            os.remove(os.path.join(self.d2, gone))
        self.add(2, "c/x.txt", b"content", when=OLD)  # same stamp, same size, in no memory at all
        plan = self.plan()
        self.assertEqual(
            {}, plan.movon1, f"one destination, two witnesses: no move at all: {plan.movon1}"
        )
        self.assertEqual({"a/x.txt", "b/x.txt"}, set(plan.delon1), "both folders stay deletions")
        self.assertEqual({"c/x.txt"}, set(plan.delon2), "and the other side keeps its deletion too")
        with self.assertRaises(KeyError):
            self.plan(script=self.mutant((self.NO_DIRS_COLLISION, "")))


class TestRealizeSpeaksMoves(MoveCase):
    """``realize()`` renames: pass order move, update, add, delete; local moves use ``os.rename``.

    The author's rulings (2026-10-21): local side ``os.rename`` (not ``mv``), the passes run in the
    order ``show()`` already prints, and a remote tree gets no move at all until the author chooses a
    remote transport -- refusing is safe, guessing would rename into a name nobody witnessed.
    """

    def test_a_real_run_renames_the_old_name_instead_of_deleting_it(self):
        self.renamed_folder_on_side2()
        before = os.stat(os.path.join(self.d1, "fa/x.txt"))
        res = self.run_sync(dryrun=False, answers="r\n")
        self.assertEqual(0, res.rc, res.out)
        self.assertIn(" moving 1 file in ", res.out, res.out)
        self.assertTrue(os.path.exists(os.path.join(self.d1, "fb/x.txt")), res.out)
        self.assertFalse(os.path.exists(os.path.join(self.d1, "fa/x.txt")), res.out)
        self.assertTrue(
            os.path.exists(os.path.join(self.d2, "fb/x.txt")),
            f"a recognized move must not delete the old name:\n{res.out}",
        )
        after = os.stat(os.path.join(self.d1, "fb/x.txt"))
        self.assertEqual(
            before.st_ino,
            after.st_ino,
            "the same inode: this was a rename, not a copy of either side's bytes",
        )
        self.assertEqual(
            before.st_mtime,
            after.st_mtime,
            "rename(2) must not touch mtime, or the file would look newer next run "
            "(this is OPEN (d)'s answer)",
        )

    def test_the_dry_run_renames_nothing(self):
        self.renamed_folder_on_side2()
        res = self.run_sync(dryrun=True, answers="r\n")
        self.assertEqual(0, res.rc, res.out)
        self.assertTrue(os.path.exists(os.path.join(self.d1, "fa/x.txt")), res.out)
        self.assertFalse(os.path.exists(os.path.join(self.d1, "fb/x.txt")), res.out)

    def test_the_folder_the_file_came_from_goes_with_it(self):
        """An emptied folder is the move's business: only the delete pass cleans folders today."""
        self.renamed_folder_on_side2()
        self.run_sync(dryrun=False, answers="r\n")
        self.assertFalse(
            os.path.exists(os.path.join(self.d1, "fa")), "the emptied folder must not linger"
        )

    def test_a_move_into_a_new_folder_creates_that_folder(self):
        self.in_sync_pair("fa/x.txt", b"content")
        self.remember()
        self.move_on_side(2, "fa/x.txt", "fa/deeper/in/x.txt")
        res = self.run_sync(dryrun=False, answers="r\n")
        self.assertEqual(0, res.rc, res.out)
        self.assertTrue(os.path.exists(os.path.join(self.d1, "fa/deeper/in/x.txt")), res.out)

    def test_a_destination_created_after_the_listing_is_not_clobbered(self):
        """The race between listing and rename: ``os.rename`` must refuse, ``mv`` would have clobbered."""
        self.renamed_folder_on_side2()
        plan = self.plan()
        os.makedirs(os.path.join(self.d1, "fb"), exist_ok=True)
        with open(os.path.join(self.d1, "fb/x.txt"), "wb") as handle:
            handle.write(b"someone else")
        plan._execute_moves(self.d1 + "/", {"fa/x.txt": "fb/x.txt"})
        self.assertTrue(
            os.path.exists(os.path.join(self.d1, "fa/x.txt")),
            "a blocked move must leave the source alone",
        )
        with open(os.path.join(self.d1, "fb/x.txt"), "rb") as handle:
            self.assertEqual(b"someone else", handle.read(), "and must not overwrite the stranger")

    def test_a_source_that_is_not_there_is_reported_and_the_run_survives(self):
        self.renamed_folder_on_side2()
        plan = self.plan()
        os.remove(os.path.join(self.d1, "fa/x.txt"))
        plan._execute_moves(self.d1 + "/", {"fa/x.txt": "fb/x.txt"})  # must not raise

    def test_a_listing_handed_to_a_move_pass_is_said_aloud_not_renamed(self):
        """The one place ``Twhat``'s two shapes are told apart, so it has to be reachable.

        ``_execute_moves`` is the pass that reads the map's values, so a ``{name:(mtime,size)}``
        handed to a MOVE pass shows up here as a bug: nothing may be renamed, and the plan has to
        say so -- a silent no-op would let the inventory claim a move that never happened.
        """
        self.renamed_folder_on_side2()
        plan = self.plan()
        listing: dict[str, tuple[str, int]] = {"fa/x.txt": ("2024-01-01 00:00:00", 7)}
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            plan._execute_moves(self.d1 + "/", listing)  # the shape only Mode.MOV may carry
        self.assertIn("without a new name", printed.getvalue(), printed.getvalue())
        self.assertTrue(
            os.path.exists(os.path.join(self.d1, "fa/x.txt")),
            "a listing carries no new name to move to, so nothing may move",
        )
        self.assertFalse(
            os.path.exists(os.path.join(self.d1, "fb")),
            "and no destination folder may be invented out of a size",
        )

    def test_no_move_is_planned_when_both_sides_are_remote(self):
        """With no local tree to copy from, a remote move stays delete+add: rsync knows no rename."""
        sync = load_sync()
        real_isremote = sync.isremote
        self.renamed_folder_on_side2()  # a real move, which two remote trees must not be given
        sync.isremote = lambda _s: True  # the trees are local; the *plan* believes they are remote
        try:
            args = types.SimpleNamespace(
                dir1=self.d1 + "/",
                dir2=self.d2 + "/",
                invfile=self.inv_path,
                section=".default",
                oldstarttime=self.starttime(),
                verbose=False,
                pwdfile="",
                nfiles=50,
                dryrun=False,
                stepinto=False,
            )
            plan = sync.Plan(args)  # this module instance, the one whose isremote is patched
            plan.prepare()
            self.assertEqual({}, plan.movon1, "no move may be planned on a remote tree")
            self.assertEqual(
                {"fa/x.txt"}, set(plan.delon1), "and the pair falls back to delete+add"
            )
        finally:
            sync.isremote = real_isremote

    def test_a_remote_move_is_refused_rather_than_guessed(self):
        """No command may ever be built from a host spec without a peer: the fake-host trap, pinned."""
        self.renamed_folder_on_side2()
        plan = self.plan()
        with self.assertRaises(RuntimeError):
            plan._execute_moves("somehost:/somewhere/", {"fa/x.txt": "fb/x.txt"})

    def test_the_passes_run_move_then_update_then_add_then_delete(self):
        """The order ``show()`` prints is now the order ``realize()`` executes."""
        self.in_sync_pair("fa/x.txt", b"content")
        self.in_sync_pair("keep/x.txt", b"content")
        self.in_sync_pair("only/old.txt", b"old")  # in both memories before the peer loses it
        self.remember()  # the file is in both trees, so that run has nothing to delete
        os.remove(os.path.join(self.d2, "only/old.txt"))  # one-sided and old -> a deletion on dir1
        self.move_on_side(2, "fa/x.txt", "fb/x.txt")  # a move dir1 must follow
        self.add(2, "newer/new.txt", b"fresh", when=NEW)  # one-sided and new -> an addition on dir1
        self.add(1, "keep/x.txt", b"changed", when=LATER)  # dir1 newer, dir2 older -> an update
        res = self.run_sync(dryrun=False, answers="r\n")
        self.assertEqual(0, res.rc, res.out)
        # finditer over the whole output: realize's first header shares a line with the =rdy prompt,
        # and "N files" is what tells realize's headers from show()'s plan block (which says "move")
        headers = [
            m.group(1)
            for m in re.finditer(r"\b(moving|updating|adding|deleting) \d+ files? ", res.out)
        ]
        self.assertEqual(["moving", "updating", "adding", "deleting"], headers, res.out)

    def test_the_move_pass_menu_offers_revert_and_exchange_and_the_file_menu_too(self):
        """The move is the one pass with two mode answers; the letters must not be shared."""
        self.two_renamed_files_on_side2()
        res = self.run_sync(dryrun=False, answers="s\nq\n")
        self.assertIn("(yes,no,revert,exchange,info,step,quit)", res.out, res.out)
        res = self.run_sync(dryrun=False, answers="s\ns\nq\n")
        self.assertIn(
            "(yes,no,revert,exchange,quit)",
            res.out,
            f"per-file revert and exchange, and no info or step at file level:\n{res.out}",
        )

    def test_answering_revert_at_the_pass_menu_renames_nothing(self):
        self.renamed_folder_on_side2()
        res = self.run_sync(dryrun=False, answers="s\nr\ny\ny\n")
        self.assertEqual(0, res.rc, res.out)
        self.assertNotIn(" moving 1 file in ", res.out.replace(" moving", " MOVED"), res.out)
        self.assertFalse(
            os.path.exists(os.path.join(self.d1, "fa/x.txt")),
            f"reverted means handed back to the delete pass:\n{res.out}",
        )

    def test_answering_revert_restores_the_other_sides_deletion(self):
        """The item a one-sided revert forgets: ``_moving_dirs`` also emptied ``delon2``."""
        self.renamed_folder_on_side2()
        res = self.run_sync(dryrun=False, answers="s\nr\ny\ny\n")
        self.assertEqual(0, res.rc, res.out)
        self.assertFalse(
            os.path.exists(os.path.join(self.d2, "fb/x.txt")),
            f"dir2's copy must go back into the delete pass too:\n{res.out}",
        )

    def test_answering_revert_for_one_file_leaves_the_other_a_move(self):
        self.two_renamed_files_on_side2()
        res = self.run_sync(dryrun=False, answers="s\ns\nr\ny\ny\ny\n")
        self.assertEqual(0, res.rc, res.out)
        self.assertTrue(os.path.exists(os.path.join(self.d1, "fb/y.txt")), res.out)
        self.assertFalse(
            os.path.exists(os.path.join(self.d1, "fb/x.txt")),
            f"the reverted pair must not have been renamed:\n{res.out}",
        )
        self.assertFalse(os.path.exists(os.path.join(self.d1, "fa/x.txt")), res.out)


class TestTheChecksThatBiteOnRealize(MoveCase):
    """The realize() guards, proven to bite by deleting them."""

    NO_REVERT_OTHER = (
        "            (addto if stamp_new[0] >= self.args.oldstarttime else "
        "delon_other)[file_to] = stamp_new\n"
    )
    NO_REVERT_DELON = "            delon[file_from] = stamp_old\n"
    NO_MOVE_PASS = (
        '        msg = fmt(" moving", "in", Fore.CYAN, self.args.dir1name, self.movon1)\n'
        "        self._try_rsync(Mode.MOV, msg, dir2, dir1, self.movon1, 1)\n"
    )
    NO_EMPTY_DIRS = (
        "        self._remove_empty_dirs(dirs_to_check, tree)"
        "  # emptied folders, or they linger forever\n"
    )
    NO_MAKEDIRS = "                os.makedirs(os.path.dirname(new), exist_ok=True)\n"

    def test_check_bites_when_the_revert_forgets_the_other_side(self):
        self.renamed_folder_on_side2()
        res = self.run_sync(
            dryrun=False, answers="s\nr\n", script=self.mutant((self.NO_REVERT_OTHER, ""))
        )
        self.assertTrue(
            os.path.exists(os.path.join(self.d2, "fb/x.txt")),
            f"the mutant leaves dir2's copy behind: {res.out}",
        )

    def test_check_bites_when_the_revert_forgets_the_old_name(self):
        self.renamed_folder_on_side2()
        res = self.run_sync(
            dryrun=False, answers="s\nr\n", script=self.mutant((self.NO_REVERT_DELON, ""))
        )
        self.assertTrue(
            os.path.exists(os.path.join(self.d1, "fa/x.txt")),
            f"the mutant never deletes the old name: {res.out}",
        )

    def test_check_bites_when_the_move_pass_is_not_run(self):
        self.renamed_folder_on_side2()
        res = self.run_sync(
            dryrun=False, answers="r\n", script=self.mutant((self.NO_MOVE_PASS, "        pass\n"))
        )
        self.assertTrue(
            os.path.exists(os.path.join(self.d1, "fa/x.txt")),
            f"the mutant never renames: {res.out}",
        )

    def test_check_bites_when_the_emptied_folder_is_left_behind(self):
        self.renamed_folder_on_side2()
        res = self.run_sync(
            dryrun=False, answers="r\n", script=self.mutant((self.NO_EMPTY_DIRS, ""))
        )
        self.assertTrue(
            os.path.exists(os.path.join(self.d1, "fa")),
            f"the mutant leaves the empty folder: {res.out}",
        )

    def test_check_bites_when_the_destination_folder_is_not_made(self):
        self.in_sync_pair("fa/x.txt", b"content")
        self.remember()
        self.move_on_side(2, "fa/x.txt", "fa/deeper/in/x.txt")
        res = self.run_sync(dryrun=False, answers="r\n", script=self.mutant((self.NO_MAKEDIRS, "")))
        self.assertFalse(
            os.path.exists(os.path.join(self.d1, "fa/deeper/in/x.txt")),
            f"the mutant cannot have created the folder: {res.out}",
        )


class RemoteMoveCase(MoveCase):
    """One side believed remote, the other left local -- because the rsync route copies from the peer.

    Only ``isremote`` is a fiction, patched in-process on the loaded module. Everything else is real:
    the listings, the copy and the delete are real ``rsync`` calls over real files under ``tmp/``, so
    what these tests pin is the transport's *shape* -- which commands, in what order, and what may
    never happen before the copy has landed. Nothing here connects to a real host,
    so the wire itself stays the author's to test; no fixture here builds a path from a host spec.
    """

    SPEC = "rsync://user@nasbox/mod/"  # never a path: it must never reach os.path (the fake host)

    def renamed_folder_on_side1(self):
        """dir1's user renamed ``fa`` -> ``fb``, so dir2 -- the remote one -- is the side to follow."""
        self.in_sync_pair("fa/x.txt", b"content")
        self.remember()
        self.move_on_side(1, "fa/x.txt", "fb/x.txt")

    def two_renamed_files_on_side1(self):
        """Two moves for the remote side, so one can fail while the other lands."""
        self.in_sync_pair("fa/x.txt", b"content")
        self.in_sync_pair("fa/y.txt", b"more")
        self.remember()
        self.move_on_side(1, "fa/x.txt", "fb/x.txt")
        self.move_on_side(1, "fa/y.txt", "fb/y.txt")

    def remote_plan(self, script=None, dryrun=False):
        """A real Plan over the real trees with dir2 held to be remote; dir1 is the local peer."""
        sync = load_sync(script)
        real_isremote = sync.isremote
        sync.isremote = lambda spec: spec == self.d2 + "/"
        self.addCleanup(setattr, sync, "isremote", real_isremote)
        args = types.SimpleNamespace(
            dir1=self.d1 + "/",
            dir2=self.d2 + "/",
            invfile=self.inv_path,
            section=".default",
            oldstarttime=self.starttime(),
            dir1name=self.d1 + "/",
            dir2name=self.d2 + "/",
            verbose=False,
            pwdfile="",
            nfiles=50,
            dryrun=dryrun,
            stepinto=False,
        )
        plan = sync.Plan(args)
        plan.prepare()
        return plan, sync

    def calls_of(self, rc=0):
        """Patch ``subprocess.run``: record every command and the names inside its --files-from file."""
        calls = []

        def fake_run(cmd, **_kwargs):
            # argv as a list, never a shell string: that the program hands rsync a list is itself
            # one of the things under test, so it is pinned here, where every capture passes through
            self.assertIsInstance(
                cmd, list, f"rsync must be given argv, not a shell string: {cmd!r}"
            )
            line = " ".join(cmd)  # a rendering for the text assertions the tests below make
            found = next((a for a in cmd if a.startswith("--files-from=")), None)
            names = []
            if found:  # check_output is built on run(), so a listing command arrives here too
                with open(found.split("=", 1)[1], encoding="utf-8") as handle:
                    names = handle.read().split()
            calls.append({"cmd": line, "names": names})
            return subprocess.CompletedProcess(cmd, rc, "", "rsync went wrong\n" if rc else "")

        return calls, fake_run

    def pretend_the_remote_has(self, plan, names):
        """What the remote answers when the program asks whether the new names arrived."""
        plan._files_list = lambda _tree: {name: MOVED for name in names}

    def forbid_a_listing(self, plan):
        """A dry run copies nothing, so asking the remote what it holds would report a lie."""

        def no_listing(_tree):
            raise AssertionError(
                "a dry run must not ask the remote what it holds: nothing was copied"
            )

        plan._files_list = no_listing

    @contextlib.contextmanager
    def in_case_tempdir(self):
        """The --files-from temp file is the program's to place -- but this run is in-process, so
        it belongs inside the case dir, not on the developer's real temp dir."""
        saved, tempfile.tempdir = tempfile.tempdir, self.case
        try:
            yield
        finally:
            tempfile.tempdir = saved


class TestRemoteMoveSpeaksRsync(RemoteMoveCase):
    """The author's ruling, 2026-10-21: the remote side follows a move with **rsync**, not ``ssh mv``.

    Two calls, in this order -- copy every new name from the peer tree, then delete every old name on
    the remote -- each one the command the add and the delete pass already build. That keeps every
    name inside a ``--files-from`` file instead of a shell, carries ``--password-file`` on both legs,
    and needs no second transport for a ``rsync://`` or ``host::mod`` spec, which cannot ssh at all.
    """

    def test_a_remote_move_is_exactly_two_rsync_calls(self):
        self.renamed_folder_on_side1()
        plan, _sync = self.remote_plan()
        calls, fake = self.calls_of()
        self.pretend_the_remote_has(plan, ["fb/x.txt"])
        with mock.patch.object(subprocess, "run", side_effect=fake), self.in_case_tempdir():
            plan.realize()
        cmds = [one["cmd"] for one in calls]
        self.assertEqual(2, len(calls), f"copy, then delete, and nothing else:\n{cmds}")
        copy, drop = calls
        self.assertIn(
            " --recursive --links --times ", copy["cmd"], "the copy is the add pass's command"
        )
        self.assertNotIn("--delete-missing-args", copy["cmd"], "the copy deletes nothing")
        self.assertIn(
            " --delete-missing-args ", drop["cmd"], "the delete is the delete pass's command"
        )
        self.assertEqual(["fb/x.txt"], copy["names"], "the copy carries the NEW name")
        self.assertEqual(["fa/x.txt"], drop["names"], "and the delete carries the OLD one")
        for one in cmds:
            self.assertTrue(
                one.endswith(" " + self.d2 + "/"), f"both address the remote tree:\n{one}"
            )
            self.assertIn(" " + self.d1 + "/ ", one, f"both read the local peer:\n{one}")
            self.assertNotIn(
                "fa/x.txt", one, "a name lives in the --files-from file, never in a shell"
            )
            self.assertNotIn("fb/x.txt", one, "nor does the new one")
            for forbidden in ("ssh", " mv ", "chmod", "&&", ";", "|"):
                self.assertNotIn(
                    forbidden, one, f"{forbidden!r} is not this program's transport:\n{one}"
                )

    def test_the_password_file_reaches_both_calls(self):
        """A daemon spec is a first-class remote here, and it authenticates through one file.

        ``pwdfile`` is set after ``prepare()`` because rsync itself refuses ``--password-file`` on a
        local path (measured: "may only be used when accessing an rsync daemon", exit 1) and the
        listing is real; the move commands this test reads are patched out anyway.
        """
        self.renamed_folder_on_side1()
        plan, _sync = self.remote_plan()
        plan.args.pwdfile = self.case + "/passwd"
        calls, fake = self.calls_of()
        self.pretend_the_remote_has(plan, ["fb/x.txt"])
        with mock.patch.object(subprocess, "run", side_effect=fake), self.in_case_tempdir():
            plan.realize()
        self.assertEqual(2, len(calls))
        for one in [c["cmd"] for c in calls]:
            self.assertIn(f" --password-file={self.case}/passwd ", one, one)

    def test_a_daemon_spec_needs_no_shell_and_no_second_transport(self):
        """``isremote()`` is ``":/" in s``, true of ``rsync://`` and ``host::mod`` too -- and those
        cannot ssh, so the spec travels inside the one command rsync already understands."""
        self.renamed_folder_on_side1()
        plan = self.plan()  # the real isremote: the spec is remote, the peer is a real local tree
        calls, fake = self.calls_of()
        self.pretend_the_remote_has(plan, ["fb/x.txt"])
        with mock.patch.object(subprocess, "run", side_effect=fake), self.in_case_tempdir():
            plan._execute_moves(self.SPEC, {"fa/x.txt": "fb/x.txt"}, self.d1 + "/")
        self.assertEqual(2, len(calls), [c["cmd"] for c in calls])
        for one in [c["cmd"] for c in calls]:
            self.assertIn(self.SPEC, one)
            self.assertNotIn("ssh", one)

    def test_a_dry_run_builds_both_commands_and_asks_the_remote_for_nothing(self):
        self.renamed_folder_on_side1()
        plan, _sync = self.remote_plan(dryrun=True)
        calls, fake = self.calls_of()
        self.forbid_a_listing(plan)
        printed = io.StringIO()
        with (
            contextlib.redirect_stdout(printed),
            mock.patch.object(subprocess, "run", side_effect=fake),
            self.in_case_tempdir(),
        ):
            plan.realize()
        self.assertEqual(2, len(calls), [c["cmd"] for c in calls])
        for one in [c["cmd"] for c in calls]:
            self.assertIn(" --dry-run ", one, one)
        self.assertFalse(
            os.path.exists(os.path.join(self.d2, "fb/x.txt")),
            "and the --dry-run rsync that was patched out had better be the only change",
        )

    def test_a_move_is_refused_when_there_is_no_local_peer_to_copy_from(self):
        """No peer, or a peer that is itself remote: the pair stays delete+add rather than half-move."""
        self.renamed_folder_on_side1()
        plan = self.plan()
        for peer in ("", self.SPEC):
            with self.subTest(peer=peer), self.assertRaises(RuntimeError):
                plan._execute_moves(self.SPEC, {"fa/x.txt": "fb/x.txt"}, peer)


class TestRemoteMoveReallyMoves(RemoteMoveCase):
    """The same two calls unpatched: real rsync over real files, with only the wire faked.

    The order is the safety property. A copy that did not land must leave the old name exactly where
    it was, because on a remote tree the old name can be the last copy of those bytes -- and rsync
    can exit 0 while delivering nothing, which is why this is not an exit code check.
    """

    def test_the_remote_follows_the_rename_and_keeps_the_stamp(self):
        self.renamed_folder_on_side1()
        plan, _sync = self.remote_plan()
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed), self.in_case_tempdir():
            plan.realize()
        self.assertTrue(
            os.path.exists(os.path.join(self.d2, "fb/x.txt")),
            f"the copy must land on the remote tree:\n{printed.getvalue()}",
        )
        self.assertFalse(
            os.path.exists(os.path.join(self.d2, "fa/x.txt")), "and only then may the old name go"
        )
        self.assertEqual(
            _epoch(OLD),
            int(os.path.getmtime(os.path.join(self.d2, "fb/x.txt"))),
            "--times must carry the mtime, or the file looks newer next run",
        )
        with open(os.path.join(self.d2, "fb/x.txt"), "rb") as handle:
            self.assertEqual(b"content", handle.read(), "the bytes are the peer's, at the new name")

    def test_a_copy_that_did_not_land_leaves_the_old_name_on_the_remote(self):
        """THE gate: rsync said nothing, the remote says the new name is not there -- so nothing goes."""
        self.renamed_folder_on_side1()
        plan, _sync = self.remote_plan()
        self.pretend_the_remote_has(plan, [])  # the remote has never heard of fb/x.txt
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed), self.in_case_tempdir():
            plan.realize()
        self.assertTrue(
            os.path.exists(os.path.join(self.d2, "fa/x.txt")),
            f"a delete after a copy that did not land is the data loss this gate stops:"
            f"\n{printed.getvalue()}",
        )
        self.assertIn("did not arrive", printed.getvalue())

    def test_a_pair_that_did_not_arrive_is_the_only_one_kept(self):
        """The gate is per pair: one name that arrived may still destroy its own old name."""
        self.two_renamed_files_on_side1()
        plan, _sync = self.remote_plan()
        self.pretend_the_remote_has(plan, ["fb/x.txt"])  # fb/y.txt never showed up
        with contextlib.redirect_stdout(io.StringIO()), self.in_case_tempdir():
            plan.realize()
        self.assertFalse(
            os.path.exists(os.path.join(self.d2, "fa/x.txt")),
            "the pair that arrived is a completed move",
        )
        self.assertTrue(
            os.path.exists(os.path.join(self.d2, "fa/y.txt")),
            "the pair that did not keeps its bytes under its old name",
        )

    def test_a_copy_rsync_refuses_never_reaches_the_delete(self):
        """A peer whose file vanished mid-run exits 23, which aborts before a single deletion."""
        self.renamed_folder_on_side1()
        plan, sync = self.remote_plan()
        os.remove(os.path.join(self.d1, "fb/x.txt"))  # the plan is lying about the peer
        with (
            mock.patch.object(sync, "dialog", return_value="y"),
            self.in_case_tempdir(),
            self.assertRaises(RuntimeError),
        ):
            plan.realize()
        self.assertTrue(
            os.path.exists(os.path.join(self.d2, "fa/x.txt")),
            "the old name must survive a copy that failed",
        )

    def test_a_destination_created_after_the_listing_is_currently_overwritten(self):
        """Characterization of the one remote hazard the two-call transport does not close.

        The local branch asks the disk whether the destination exists before ``os.rename``; the remote
        branch cannot ask for free, and detection has already promised this tree does not hold the new
        name -- so a stranger created on the remote between ``prepare()`` and ``realize()`` is
        overwritten by the peer's copy. Closing it costs one listing per remote move pass; the bytes
        are not lost either way (the peer still holds them under the new name), the stranger's do not.
        Flip this test when somebody pays for that listing.
        """
        self.renamed_folder_on_side1()
        plan, _sync = self.remote_plan()
        os.makedirs(os.path.join(self.d2, "fb"), exist_ok=True)
        with open(os.path.join(self.d2, "fb/x.txt"), "wb") as handle:
            handle.write(b"someone else")
        with contextlib.redirect_stdout(io.StringIO()), self.in_case_tempdir():
            plan.realize()
        with open(os.path.join(self.d2, "fb/x.txt"), "rb") as handle:
            self.assertEqual(
                b"content",
                handle.read(),
                "if this reads b'someone else', the remote has grown a pre-copy listing",
            )

    def test_no_rsync_at_all_for_a_move_list_that_is_empty(self):
        """The no-op a direct call can reach and ``_try_rsync`` usually spares: no pair, no command."""
        self.renamed_folder_on_side1()
        plan = self.plan()
        calls, fake = self.calls_of()
        with mock.patch.object(subprocess, "run", side_effect=fake), self.in_case_tempdir():
            plan._execute_moves(self.SPEC, {}, self.d1 + "/")
        self.assertEqual(
            [], calls, "an empty move list must not even print a command, let alone run one"
        )


class TestTheChecksThatBiteOnRemote(RemoteMoveCase):
    """Each remote rule above, proven by deleting it: the file must go red, not stay green.

    The anchors are single lines on purpose -- ``ruff format`` re-writes anything multi-line, and an
    anchor that silently stops matching turns a bite-proof test into a green lie. Three further
    guards were written here and **deleted**: an existence check on the old name, on the new name and
    on the peer's copy. Running the whole suite with each one removed left every test green, which is
    the proof they cannot fire -- detection takes ``file_from`` from this tree's own listing and
    ``file_to`` from the peer's, so the plan cannot name a file those listings do not carry.
    """

    NO_COPY = "        self._execute_rsync(Mode.ADD, peer, tree, dict.fromkeys(pairs.values(), unknown))\n"
    NO_GATE = "            pairs = self._pairs_that_arrived(tree, pairs)\n"
    ALWAYS_GATE = (
        "        if not self.args.dryrun:  # a dry run copies nothing, so there would be "
        "nothing to verify\n"
    )

    def test_check_bites_when_the_copy_is_not_run(self):
        """Delete the copy and the remote loses its only copy of the bytes: the move must go red."""
        self.renamed_folder_on_side1()
        plan, _sync = self.remote_plan(script=self.mutant((self.NO_COPY, "        pass\n")))
        with contextlib.redirect_stdout(io.StringIO()), self.in_case_tempdir():
            plan.realize()
        self.assertFalse(
            os.path.exists(os.path.join(self.d2, "fb/x.txt")),
            "the mutant was supposed to move nothing at all",
        )
        self.assertTrue(
            os.path.exists(os.path.join(self.d2, "fa/x.txt")),
            "and a suite that stays green here is not watching the remote tree",
        )

    def test_check_bites_when_the_arrival_is_never_checked(self):
        """Without the gate the delete follows a copy that delivered nothing: that is the data loss."""
        self.renamed_folder_on_side1()
        plan, _sync = self.remote_plan(script=self.mutant((self.NO_GATE, "            pass\n")))
        self.pretend_the_remote_has(plan, [])  # the same fixture the gate passes, now unguarded
        with contextlib.redirect_stdout(io.StringIO()), self.in_case_tempdir():
            plan.realize()
        self.assertFalse(
            os.path.exists(os.path.join(self.d2, "fa/x.txt")),
            "the unguarded mutant kept the old name: the gate was not what deleted it",
        )

    def test_check_bites_when_a_dry_run_is_let_to_verify(self):
        """A dry run copies nothing: asking the remote then reports every new name as lost."""
        self.renamed_folder_on_side1()
        plan, _sync = self.remote_plan(
            script=self.mutant((self.ALWAYS_GATE, "        if True:\n")), dryrun=True
        )
        self.forbid_a_listing(plan)  # the original never asks, so only the mutant reaches this
        calls, fake = self.calls_of()
        with (
            mock.patch.object(subprocess, "run", side_effect=fake),
            self.in_case_tempdir(),
            self.assertRaises(AssertionError),
        ):
            plan.realize()
        self.assertEqual(
            1,
            len(calls),
            f"the mutant got as far as the copy, then asked: {[c['cmd'] for c in calls]}",
        )


class TestAPlainMvOnTheRemoteSide(RemoteMoveCase):
    """The delete-list pair, with one tree believed remote: still exactly two rsync calls.

    Nothing in the transport asks *which* list the new name came from -- it only ever copies a name
    the peer's listing holds, whatever list it came from -- so these pin that the plain `mv`
    reaches the same two commands, in the same order, with the local tree as the copy's source.
    """

    def renamed_file_on_side1(self):
        """dir1's user `mv`ed one file inside its own folder; dir2 -- the remote -- must follow."""
        self.in_sync_pair(TOKEN, BYTES40)
        self.remember()
        self.move_on_side(1, TOKEN, KEY)

    def test_a_plain_remote_move_is_exactly_two_rsync_calls(self):
        self.renamed_file_on_side1()
        plan, _sync = self.remote_plan()
        self.assertEqual({TOKEN: KEY}, plan.movon2, "the fixture is a move for the remote tree")
        self.assertTrue(
            os.path.exists(os.path.join(self.d1, KEY)),
            "the peer really holds the new name: that is what the copy reads",
        )
        calls, fake = self.calls_of()
        self.pretend_the_remote_has(plan, [KEY])
        with mock.patch.object(subprocess, "run", side_effect=fake), self.in_case_tempdir():
            plan.realize()
        self.assertEqual(2, len(calls), [one["cmd"] for one in calls])
        copy, drop = calls
        self.assertIn(" --recursive --links --times ", copy["cmd"], "the copy is the add pass's")
        self.assertIn(" --delete-missing-args ", drop["cmd"], "the delete is the delete pass's")
        self.assertEqual([KEY], copy["names"], "the copy carries the NEW name")
        self.assertEqual([TOKEN], drop["names"], "and the delete carries the OLD one")
        for one in (copy["cmd"], drop["cmd"]):
            self.assertTrue(one.endswith(" " + self.d2 + "/"), f"both address the remote:\n{one}")
            self.assertIn(" " + self.d1 + "/ ", one, f"both read the local peer:\n{one}")

    def test_the_remote_really_follows_a_plain_mv_and_keeps_the_stamp(self):
        """Real rsync over local paths with only `isremote` faked: the file lands under the new name
        on the `remote` tree with the peer's mtime, and the old name is gone."""
        self.renamed_file_on_side1()
        plan, _sync = self.remote_plan()
        with contextlib.redirect_stdout(io.StringIO()), self.in_case_tempdir():
            plan.realize()
        self.assertTrue(
            os.path.exists(os.path.join(self.d2, KEY)), "the remote followed the rename"
        )
        self.assertFalse(os.path.exists(os.path.join(self.d2, TOKEN)), "and lost the old name")
        self.assertEqual(
            os.stat(os.path.join(self.d1, KEY)).st_mtime,
            os.stat(os.path.join(self.d2, KEY)).st_mtime,
            "--times carries it, or the next run sees an update instead of nothing",
        )


class TestTheMemoryDeniesTheDeletion(MoveCase):
    """A one-sided file older than the clock, when the peer's memory never held its name.

    The author's `backup *.*` inside a synced tree: `cp -p` preserves the date, so the copy is older
    than ``starttime`` and the clock alone calls it a deletion -- from the only tree that has it. The
    peer's section as of the last save is what says nothing was ever deleted over there, so the file
    is what it is: new here, to be copied.
    """

    BACKUP = "bak/2026-10-25~sync.py"

    def synced_pair(self):
        self.in_sync_pair("code/sync.py", b"print(1)\n")
        self.in_sync_pair("code/notes.txt", b"note\n")
        self.remember()

    def test_a_backup_copy_with_a_preserved_date_is_copied_and_not_deleted(self):
        self.synced_pair()
        self.add(1, self.BACKUP, b"print(1)\n", when=OLD)  # cp -p: older than the clock
        plan = self.plan()
        self.assertEqual(
            {self.BACKUP},
            set(plan.addto2),
            f"neither memory holds the name: it arrived here\n{plan.delon1}",
        )
        self.assertEqual({}, plan.delon1 | plan.delon2, "and nothing anywhere is deleted")

    def test_a_real_run_copies_it_over_and_the_next_run_owes_nothing(self):
        self.synced_pair()
        self.add(1, self.BACKUP, b"print(1)\n", when=OLD)
        res = self.run_sync(dryrun=False, answers="r\n")
        self.assertEqual(0, res.rc, res.out)
        self.assertIn(self.BACKUP, self.files(2), "the copy landed on the peer")
        again = self.run_sync(dryrun=False, answers="y\n")
        self.assertTrue(again.idle(), f"and the next run agrees nothing is owed:\n{again.out}")

    def test_an_extract_of_old_files_is_three_additions_not_three_deletions(self):
        self.synced_pair()
        for name in ("arch/one.tar", "arch/two.tar", "arch/three.tar"):
            self.add(1, name, b"tar", when=OLD)
        plan = self.plan()
        self.assertEqual(
            3, len(plan.addto2), f"a whole archive is not three deletions:\n{plan.delon1}"
        )
        self.assertEqual({}, plan.delon1, "not one of them is deleted from the tree that has them")

    def test_a_deletion_the_peer_memory_witnesses_is_still_a_deletion(self):
        self.synced_pair()
        os.remove(os.path.join(self.d2, "code/notes.txt"))  # the peer really did lose it
        plan = self.plan()
        self.assertEqual(
            {"code/notes.txt"}, set(plan.delon1), "the peer held it: the stale copy goes"
        )
        self.assertEqual({}, plan.addto2, "and it is not copied back over the deletion")


class TestNoMemoryMeansTheClockAlone(MoveCase):
    """No witness on a side, and the clock decides exactly as 8.1.0 does -- pinned, not recalled.

    The rule above is a change of behavior *with* a memory. So every way there can be no memory is
    pinned here: never a run, another project's sections, a ``# dir =`` naming another tree, or
    a peer section holding no entry at all (a brand-new tree). says the same for moves.
    """

    BACKUP = "bak/2026-10-25~sync.py"

    def inventory(self):
        with open(self.inv_path, encoding="utf-8") as handle:
            return handle.read()

    def rewrite(self, text):
        with open(self.inv_path, "w", encoding="utf-8") as handle:
            handle.write(text)

    def pair_clock_and_a_backup(self, run=True):
        self.in_sync_pair("code/sync.py", b"print(1)\n")
        if run:
            self.remember()
        else:
            self.write_rc()  # a clock to be older than, and no run: so no memory at all
        self.add(1, self.BACKUP, b"print(1)\n", when=OLD)

    def assert_still_a_deletion(self, plan):
        self.assertEqual({self.BACKUP}, set(plan.delon1), "no witness: the clock's answer stands")
        self.assertEqual({}, plan.addto2, "and the memory rule stayed out of it")

    def test_with_no_inventory_file_at_all_it_is_still_deleted(self):
        self.pair_clock_and_a_backup(run=False)
        self.assert_still_a_deletion(self.plan())

    def test_an_inventory_of_another_project_is_no_witness(self):
        self.pair_clock_and_a_backup()
        self.rewrite(self.inventory().replace("[.default.", "[.other."))
        self.assert_still_a_deletion(self.plan())

    def test_a_provenance_line_naming_another_tree_is_no_witness(self):
        self.pair_clock_and_a_backup()
        self.rewrite(self.inventory().replace(f"# dir = {self.d2}/", "# dir = /home/jan/other/"))
        self.assert_still_a_deletion(self.plan())

    def test_a_peer_section_holding_no_entry_is_no_witness(self):
        self.pair_clock_and_a_backup()
        lines, inside = [], False
        for line in self.inventory().splitlines():
            if line.startswith("["):
                inside = line == "[.default.dir2]"
            elif inside and line[:1].isdigit():
                continue  # the entry lines of the peer section only
            lines.append(line)
        self.rewrite("\n".join(lines) + "\n")
        self.assert_still_a_deletion(self.plan())


class TestAWeighedNameKeepsItsDeletePass(MoveCase):
    """The author's condition on the rule (2026-10-25): "I want to have ability (after reverting move)
    to decide whether the file will be deleted or added."

    A name a move pass weighed stays in the delete list, where ``copy``, ``no`` and ``yes`` are still
    asked. The memory rule takes only the names nothing weighed as one half of a rename.
    """

    def reverted_move(self):
        self.in_sync_pair(TOKEN, BYTES40)
        self.remember()
        self.move_on_side(1, TOKEN, KEY)

    def test_a_reverted_move_is_asked_where_copy_is_offered(self):
        self.reverted_move()
        res = self.run_sync(dryrun=False, answers="s\nr\nc\nn\nn\nn\n")
        self.assertEqual(0, res.rc, res.out)
        self.assertIn(
            "(yes,no,copy,info,step,quit)",
            res.out,
            f"the reverted name must reach the pass that offers copy:\n{res.out}",
        )
        self.assertTrue(os.path.exists(os.path.join(self.d1, KEY)), "the renamed file stays here")
        self.assertTrue(
            os.path.exists(os.path.join(self.d2, KEY)),
            f"`copy` at the delete pass put it on the peer:\n{res.out}",
        )
        self.assertTrue(
            os.path.exists(os.path.join(self.d2, TOKEN)),
            "and `no` at the other pass left the old name alone",
        )

    def test_answering_no_everywhere_moves_and_deletes_nothing(self):
        self.reverted_move()
        res = self.run_sync(dryrun=False, answers="s\nr\nn\nn\nn\nn\n")
        self.assertEqual(0, res.rc, res.out)
        self.assertTrue(os.path.exists(os.path.join(self.d1, KEY)), res.out)
        self.assertTrue(os.path.exists(os.path.join(self.d2, TOKEN)), res.out)
        self.assertFalse(
            os.path.exists(os.path.join(self.d2, KEY)),
            f"nothing was asked and nothing was done:\n{res.out}",
        )

    def test_a_pair_the_brake_refuses_stays_a_deletion_on_both_sides(self):
        """Three names carrying one fingerprint: no move, and no copy either -- the veto holds."""
        for name in ("spark/a.txt", "notes/c.txt", "misc/d.txt"):
            for side in (1, 2):
                self.add(side, name, BYTES40, when=OLD)
        self.remember()
        os.makedirs(os.path.join(self.d1, "keys"))
        os.rename(os.path.join(self.d1, "spark/a.txt"), os.path.join(self.d1, "keys/b.txt"))
        plan = self.plan()
        self.assertEqual({}, plan.movon1 | plan.movon2, "the fingerprint is shared: no move")
        self.assertEqual(
            {"keys/b.txt"},
            set(plan.delon1),
            "the weighed name stays a deletion, where copy and no are the user's answers",
        )
        self.assertEqual({"spark/a.txt"}, set(plan.delon2), "and its partner stays one too")
        self.assertEqual({}, plan.addto1 | plan.addto2, "the memory rule took neither")


class TestTheChecksThatBiteOnTheMemoryVerdict(MoveCase):
    """Each half of the rule, proven by deleting it. Four guards, four reds."""

    NO_GATE = (
        "            if not peer:\n"
        "                continue  # no witness on that side: every decision there stays the "
        "clock's alone\n"
    )
    NO_PEER = (
        "                if name in peer or name in self.seen_by_moves:\n"
        "                    continue  # the memory holds it, or a rename may explain it and "
        "the user decides\n"
    )
    PEER_ONLY = "                if name in peer:\n                    continue\n"
    CALL = "        self._reclassify_denied_deletions()\n"
    MOVES = (
        "        self.movon1 = self._moves_for_side(1)\n"
        "        self.movon2 = self._moves_for_side(2)\n"
    )
    BACKUP = "bak/2026-10-25~sync.py"

    def three_names_one_fingerprint_then_a_rename(self):
        for name in ("spark/a.txt", "notes/c.txt", "misc/d.txt"):
            for side in (1, 2):
                self.add(side, name, BYTES40, when=OLD)
        self.remember()
        os.makedirs(os.path.join(self.d1, "keys"))
        os.rename(os.path.join(self.d1, "spark/a.txt"), os.path.join(self.d1, "keys/b.txt"))

    def test_check_bites_when_the_memory_gate_is_gone(self):
        """Without the gate a run that has no memory at all is told its backup is an addition."""
        self.in_sync_pair("code/sync.py", b"print(1)\n")
        self.write_rc()  # a clock, no run: no memory on either side
        self.add(1, self.BACKUP, b"print(1)\n", when=OLD)
        self.assertEqual(
            {self.BACKUP}, set(self.plan().delon1), "the original keeps the clock's answer"
        )
        plan = self.plan(script=self.mutant((self.NO_GATE, "")))
        self.assertEqual(
            {self.BACKUP},
            set(plan.addto2),
            "the mutant copies a file no memory speaks of, with no witness at all",
        )

    def test_check_bites_when_the_peer_is_not_asked(self):
        """Take the peer lookup away and a deletion the peer witnessed becomes a copy."""
        self.in_sync_pair("code/sync.py", b"print(1)\n")
        self.in_sync_pair("code/notes.txt", b"note\n")
        self.remember()
        os.remove(os.path.join(self.d2, "code/notes.txt"))
        plan = self.plan(script=self.mutant((self.NO_PEER, "")))
        self.assertEqual(
            {"code/notes.txt"},
            set(plan.addto2),
            "the mutant copies back what the peer's own memory says it lost",
        )

    def test_check_bites_when_a_weighed_name_is_not_spared(self):
        """Without the exemption a pair the brake refused is copied -- the veto the author asked for."""
        self.three_names_one_fingerprint_then_a_rename()
        self.assertEqual(
            {"keys/b.txt"}, set(self.plan().delon1), "the original spares the weighed name"
        )
        plan = self.plan(script=self.mutant((self.NO_PEER, self.PEER_ONLY)))
        self.assertEqual(
            {"keys/b.txt"},
            set(plan.addto2),
            "the mutant hands it to the memory rule: no copy/no answer is ever asked",
        )

    def test_check_bites_when_the_rule_runs_before_the_moves(self):
        """The ordering, proven: run it first and the unbraked size-only pass takes the refused pair.

        Not hypothetical -- it is the one place the new rule could weaken the plain-`mv` rule. The brake refuses this
        pair because three names carry its fingerprint, and ``_moving_files`` asks only for the size.
        """
        self.three_names_one_fingerprint_then_a_rename()
        self.assertEqual(
            {}, self.plan().movon1 | self.plan().movon2, "the original refuses the pair"
        )
        plan = self.plan(script=self.mutant((self.CALL, ""), (self.MOVES, self.CALL + self.MOVES)))
        self.assertEqual(
            {"spark/a.txt": "keys/b.txt"},
            plan.movon2,
            "reclassified first, the new name arrives from addto and size alone pairs it",
        )


class TestAnsweringExchangeOnAMove(MoveCase):
    """`exchange` on a move: "the rename is real, but mine is the copy to keep".

    A move plan can only go one way, so the author's ``mv code/z.py code/zz.py`` is answered by
    renaming the *peer*. ``revert`` says "this was never a move", and ``n`` renames nothing and
    leaves the same question for every later run -- there was no answer that meant "the plan picked
    the wrong tree". ``exchange`` is that third answer: my new name goes back to the old one. It
    never copies a byte, which is what keeps it out of the update ``exchange``'s way; content stays
    the update pass's business, and that pass asks and carries the ``* `` conflict marker.
    """

    def test_exchange_renames_my_new_name_back_and_leaves_the_peer_alone(self):
        self.renamed_folder_on_side2()  # dir2 did the `mv`; the plan asks dir1 to follow
        res = self.run_sync(dryrun=False, answers="s\ne\n")
        self.assertEqual(0, res.rc, res.out)
        self.assertEqual(["fa/x.txt"], self.files(1), f"the peer was never touched:\n{res.out}")
        self.assertEqual(
            ["fa/x.txt"], self.files(2), f"my `mv` is undone, which is the whole answer:\n{res.out}"
        )

    def test_exchange_runs_a_rename_and_never_the_update(self):
        """The collision the author feared, pinned: `e` is the update exchange's letter too."""
        self.renamed_folder_on_side2()
        res = self.run_sync(dryrun=True, answers="s\ne\n")
        self.assertEqual(0, res.rc, res.out)
        self.assertIn("dryrun:", res.out, f"a rename should have been offered:\n{res.out}")
        self.assertNotIn(
            "--times",
            res.out,
            f"`e` must not reach Mode.UPD, which would copy fa/x.txt back:\n{res.out}",
        )

    def test_exchange_at_the_file_menu_undoes_just_that_pair(self):
        self.two_renamed_files_on_side2()  # fa/x.txt and fa/y.txt both moved into fb/ by dir2
        res = self.run_sync(
            dryrun=False, answers="s\ns\ne\ny\n"
        )  # into the files: exchange one, yes the other
        self.assertEqual(0, res.rc, res.out)
        self.assertEqual(
            ["fa/x.txt", "fb/y.txt"],
            self.files(1),
            f"only the answered pair follows dir1:\n{res.out}",
        )
        self.assertEqual(
            ["fa/x.txt", "fb/y.txt"],
            self.files(2),
            f"and only that pair is undone here:\n{res.out}",
        )

    def test_after_an_exchange_the_next_run_owes_nothing(self):
        self.renamed_folder_on_side2()
        res = self.run_sync(dryrun=False, answers="s\ne\ny\n")  # exchange, then save the memory
        self.assertEqual(0, res.rc, res.out)
        self.assertEqual(
            ["fa/x.txt"], self.files(2), f"the answer was exchange, not yes:\n{res.out}"
        )  # else this is `y` in disguise
        again = self.run_sync(dryrun=False, answers="y\n")
        self.assertTrue(again.idle(), f"an exchange leaves nothing owed:\n{again.out}")

    def test_the_map_is_emptied_and_no_other_list_is_refilled(self):
        """The symmetry with ``revert``: nothing was deleted and nothing arrived, so nothing refills."""
        self.renamed_folder_on_side2()
        plan = self.plan()
        self.assertEqual({"fa/x.txt": "fb/x.txt"}, plan.movon1)
        before = {
            name: dict(getattr(plan, name))
            for name in ("addto1", "addto2", "delon1", "delon2", "updon1", "updon2")
        }
        inverted = plan._exchange_moves(list(plan.movon1), 1)
        self.assertEqual({"fb/x.txt": "fa/x.txt"}, inverted, "the caller renames in the other tree")
        self.assertEqual({}, plan.movon1, "an answered pair must not stay in the plan")
        for name, value in before.items():
            self.assertEqual(
                value, dict(getattr(plan, name)), f"{name} must stay exactly as it was"
            )


class TestTheChecksThatBiteOnTheExchangeAnswer(MoveCase):
    """A move's `exchange` answer, four load-bearing parts, each proven by breaking it (a green mutant proves nothing).

    Every case runs the shipped program and asserts the outcome *before* the mutant runs, on a
    rebuilt fixture: a mutant test whose original half is wrong is green for the wrong reason and
    certifies nothing at all.
    """

    GROUP_CALL = (
        "                    self._execute_rsync(Mode.MOV, dir2, dir1, "
        "self._exchange_moves(list(lst), side))\n"
    )
    GROUP_AS_UPDATE = "                    self._execute_rsync(Mode.UPD, dir2, dir1, lst)\n"
    GROUP_SAME_DIRECTION = (
        "self._execute_rsync(Mode.MOV, dir2, dir1, self._exchange_moves(list(lst), side))"
    )
    GROUP_REVERSED = (
        "self._execute_rsync(Mode.MOV, dir1, dir2, self._exchange_moves(list(lst), side))"
    )
    FILE_CALL = (
        "                            Mode.MOV, dir2, dir1, self._exchange_moves([file], side)\n"
    )
    FILE_AS_UPDATE = "                            Mode.UPD, dir2, dir1, lst2\n"
    POP = "            back[out.pop(file_from)] = file_from\n"
    NO_POP = "            back[out[file_from]] = file_from\n"

    def test_check_bites_when_the_move_answer_falls_through_to_the_update(self):
        """Delete the mode branch and `e` builds an rsync update instead of renaming anything."""
        self.renamed_folder_on_side2()
        self.run_sync(dryrun=False, answers="s\ne\n")
        self.assertEqual(["fa/x.txt"], self.files(2), "the shipped answer undoes my mv")
        self.renamed_folder_on_side2()  # the mutant needs the unanswered plan back
        res = self.run_sync(
            dryrun=True,
            answers="s\ne\n",
            script=self.mutant((self.GROUP_CALL, self.GROUP_AS_UPDATE)),
        )
        self.assertIn(
            "--times", res.out, f"the mutant reached Mode.UPD, the update's own answer:\n{res.out}"
        )

    def test_check_bites_when_the_direction_is_not_swapped(self):
        """Rename in the tree the plan already chose and the answer undoes nothing at all."""
        self.renamed_folder_on_side2()
        self.run_sync(dryrun=False, answers="s\ne\n")
        self.assertEqual(["fa/x.txt"], self.files(2), "the shipped answer undoes my mv")
        self.renamed_folder_on_side2()
        res = self.run_sync(
            dryrun=False,
            answers="s\ne\n",
            script=self.mutant((self.GROUP_SAME_DIRECTION, self.GROUP_REVERSED)),
        )
        self.assertEqual(
            ["fb/x.txt"],
            self.files(2),
            f"the mutant renamed in the peer's tree, where my new name is not:\n{res.out}",
        )

    def test_check_bites_when_the_file_answer_falls_through_to_the_update(self):
        """The same branch exists per file, and the same collision would be silent there."""
        self.two_renamed_files_on_side2()
        self.run_sync(dryrun=False, answers="s\ns\ne\ny\n")
        self.assertEqual(
            ["fa/x.txt", "fb/y.txt"], self.files(2), "the shipped answer split the pairs"
        )
        self.two_renamed_files_on_side2()
        res = self.run_sync(
            dryrun=False,
            answers="s\ns\ne\ny\n",
            script=self.mutant((self.FILE_CALL, self.FILE_AS_UPDATE)),
        )
        self.assertIn(
            "fb/x.txt", self.files(2), f"the mutant left both names in my tree:\n{res.out}"
        )

    def test_check_bites_when_an_answered_pair_stays_in_the_map(self):
        """An executed rename whose pair is still in ``movon`` is a plan that lies."""
        self.renamed_folder_on_side2()
        plan = self.plan()
        self.assertEqual({"fb/x.txt": "fa/x.txt"}, plan._exchange_moves(list(plan.movon1), 1))
        self.assertEqual({}, dict(plan.movon1), "the shipped bookkeeping empties the map")
        plan = self.plan(script=self.mutant((self.POP, self.NO_POP)))
        plan._exchange_moves(list(plan.movon1), 1)
        self.assertEqual(
            {"fa/x.txt": "fb/x.txt"},
            dict(plan.movon1),
            "the mutant leaves an answered pair for some later pass to act on",
        )
