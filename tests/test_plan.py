# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) Jan Hercek
"""What the plan decides: add / update / delete classification, and the mtime-vs-size trap."""

import os
import types

from tests.support import LATER, NEW, OLD, START, SyncCase, load_sync


class TestPlan(SyncCase):
    def test_identical_trees_have_nothing_to_do(self):
        self.add(1, "a/x.txt", b"same")
        self.add(2, "a/x.txt", b"same")
        self.write_rc()
        res = self.run_sync()
        self.assertEqual({}, res.plan(), res.out)
        self.assertTrue(res.idle(), res.out)

    def test_younger_file_on_one_side_is_added_to_the_other(self):
        self.add(2, "a/new.txt", when=NEW)  # younger than starttime -> an addition
        self.write_rc()
        res = self.run_sync()
        self.assertEqual(["a/new.txt"], res.names("add", 1), res.out)
        self.assertEqual([], res.names("add", 2), res.out)

    def test_older_file_on_one_side_is_deleted_from_the_other(self):
        self.add(
            2, "a/stale.txt", when=OLD
        )  # older than starttime -> it was deleted on the other side
        self.write_rc()
        res = self.run_sync()
        self.assertEqual(["a/stale.txt"], res.names("delete", 2), res.out)

    def test_newer_copy_wins_even_when_it_is_smaller(self):
        # mtime decides; size is carried but must not (author: rsync decides, help stays aspirational).
        # d1 stays older than starttime, so this is a plain update, not a both-changed conflict.
        self.add(1, "a/x.txt", b"0123456789", when=OLD)
        self.add(2, "a/x.txt", b"01234", when=LATER)
        self.write_rc()
        res = self.run_sync()
        self.assertEqual(["a/x.txt"], res.names("update", 1), res.out)
        self.assertEqual([], res.names("update", 2), res.out)

    def test_mtime_tie_must_not_become_a_size_comparison(self):
        self.add(1, "a/same.txt", b"0123456789", when=NEW)
        self.add(2, "a/same.txt", b"01234", when=NEW)
        self.write_rc()
        res = self.run_sync()
        self.assertEqual({}, res.plan(), "an mtime tie must change nothing")
        self.assertTrue(res.idle(), res.out)

    def test_mtime_tie_check_bites_when_the_field_index_is_dropped(self):
        # Prove the check bites. Dropping [0] makes tuple <= compare sizes instead.
        self.add(1, "a/same.txt", b"0123456789", when=NEW)
        self.add(2, "a/same.txt", b"01234", when=NEW)
        self.write_rc()
        res = self.run_sync(
            script=self.mutant("(src[file][0] <= dst[file][0])", "(src[file] <= dst[file])")
        )
        # both sides are younger than starttime, so the entry carries the conflict marker too
        self.assertEqual(
            ["* a/same.txt"],
            res.names("update", 2),
            "mutant should wrongly see an update; if not, this test proves nothing",
        )

    def test_both_sides_changed_gets_the_conflict_marker(self):
        self.add(1, "a/x.txt", b"a", when=NEW)
        self.add(2, "a/x.txt", b"bb", when=LATER)
        self.write_rc()
        res = self.run_sync()
        self.assertEqual(["* a/x.txt"], res.names("update", 1), res.out)

    def test_move_is_currently_deleted_on_both_sides_H1(self):
        """A `mv` preserves mtime, so both copies look deleted.

        This is what the move feature must stop doing; until then it documents
        the data loss rather than preventing it.
        """
        self.add(1, "a/f.txt", b"content", when=OLD)
        self.add(2, "a/f.txt", b"content", when=OLD)
        moved = os.path.join(self.d1, "b", "f.txt")
        os.makedirs(os.path.dirname(moved), exist_ok=True)
        os.replace(os.path.join(self.d1, "a", "f.txt"), moved)  # the user's move, mtime preserved
        self.write_rc(START)
        res = self.run_sync()
        self.assertEqual(["b/f.txt"], res.names("delete", 1), res.out)
        self.assertEqual(["a/f.txt"], res.names("delete", 2), res.out)

    ORDER = ("sub/x", "sub.txt", "sub/B.txt", "sub/a.txt", "sub2.txt", "Zebra.md", "apple.md")

    def test_every_list_in_the_plan_is_printed_sorted(self):
        """The plan prints what the run performs only if the names have one order too: byte-sorted lists.

        Sorted once in `prepare()`, so neither the way the listing walked the tree -- it finishes a
        whole directory before the sibling that sorts after it -- nor the locale reaches the user,
        and `show()`, step mode and the --files-from file agree. `names()` sorts, so it cannot pin
        this: the assertion has to read the printed order.
        """
        for name in self.ORDER:
            self.add(2, name, when=NEW)  # every one of them is an addition on the other side
        self.write_rc()
        printed = self.run_sync().plan()[("add", 1)]
        self.assertEqual(
            ["Zebra.md", "apple.md", "sub.txt", "sub/B.txt", "sub/a.txt", "sub/x", "sub2.txt"],
            printed,
            "one byte order, whatever order the listing came in",
        )

    def test_check_bites_when_the_plan_lists_are_not_sorted(self):
        """Take the sort away and the block comes back as the listing delivered it: unsorted."""
        for name in self.ORDER:
            self.add(2, name, when=NEW)
        self.write_rc()
        script = self.mutant(
            (
                "            ordered = sorted(names.items())",
                "            ordered = list(names.items())",
            )
        )
        printed = self.run_sync(script=script).plan()[("add", 1)]
        self.assertNotEqual(
            sorted(printed),
            printed,
            "the mutant prints a whole directory before its sibling; the plan must not",
        )


class TestTheFrameSpeaksItsUnits(SyncCase):
    """The `=` lines a script greps, and what a person reading them has to be able to tell apart.

    Two of them carry a duration and neither said which unit: `=rdy 0.108` was a plan that took a
    tenth of a second, and `=done 1.137` was work that took a second and a bit -- the one number is
    listings plus memory, the other is `rsync`. Both now end in `s`, the abbreviation is spelled out
    to join `=plan` and `=done`, and a count of one agrees with its noun in the header too.
    """

    def test_a_run_reports_ready_and_done_in_seconds(self):
        self.add(2, "a/new.txt", when=NEW)
        self.write_rc()
        res = self.run_sync()
        self.assertRegex(
            res.out, r"(?m)^=ready \d[\d.]*s, 1 file \(run,step,quit\)", f"plan time:\n{res.out}"
        )
        self.assertRegex(res.out, r"(?m)^=done \d[\d.]*s$", f"work time:\n{res.out}")
        self.assertIn(" add 1 file to ", res.out, f"one add is one file:\n{res.out}")
        self.assertNotIn("=rdy", res.out, f"one word per frame line:\n{res.out}")


class TestSizeColumn(SyncCase):
    """rsync does not print the size as a plain number: it groups digits (``20,427``), prints
    ``0`` for a fifo/socket and ``major,minor`` for a device. Any file over 1000 bytes used to
    abort the whole plan with a ValueError (the crash the author reported from a real tree).
    """

    def size_of(self, token: str) -> int:
        """The column parser as the program holds it now: a Plan method over a stub args.

        No rsync, no listing: it is a pure function of one token, and a Plan is cheap to make.
        Calling it through an instance means these tests stay green whether it is a method or a
        staticmethod -- which it should be, since it never reads self.
        """
        return load_sync().Plan(types.SimpleNamespace())._size_of(token)

    def test_grouped_digits_are_kept(self):
        self.assertEqual(20427, self.size_of("20,427"))
        self.assertEqual(0, self.size_of("0"))

    def test_a_column_that_is_not_a_number_does_not_abort_anything(self):
        self.assertEqual(13, self.size_of("1,3"))  # a device: major,minor -- never compared anyway
        self.assertEqual(-1, self.size_of("nope"))

    def test_a_file_bigger_than_1000_bytes_is_still_planned(self):
        self.add(2, "a/big.bin", b"x" * 20427, when=NEW)
        self.write_rc()
        res = self.run_sync()
        self.assertEqual(0, res.rc, res.out)
        self.assertEqual(["a/big.bin"], res.names("add", 1), res.out)

    def test_mtime_still_decides_when_both_copies_are_big(self):
        self.add(1, "a/big.bin", b"x" * 1234567, when=OLD)
        self.add(2, "a/big.bin", b"y" * 1234567, when=LATER)
        self.write_rc()
        res = self.run_sync()
        self.assertEqual(["a/big.bin"], res.names("update", 1), res.out)

    def test_check_bites_when_the_parse_is_reverted(self):
        """The old line must crash, otherwise the test above covers nothing."""
        self.add(2, "a/big.bin", b"x" * 20427, when=NEW)
        self.write_rc()
        res = self.run_sync(script=self.mutant("self._size_of(flist[1])", "int(flist[1])"))
        self.assertEqual(1, res.rc, f"reverting the parse should crash: {res.out}")
        self.assertTrue(res.has("ValueError"), res.out)
