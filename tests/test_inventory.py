# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) Jan Hercek
"""The inventory: what the program remembers of each side between runs.

One file for all the user's projects, one section per project side: ``[.default.dir1]``. Every
entry line is

    <mtime> <size> = <rsync-relative name>

The name sits on the *value* side of the "=" on purpose. An ini key is lower-cased, refused when it
contains "=" or ":", and broken by "%" -- all measured -- while a filename survives as the tail of
a line, so no filename can ever become a key. These tests pin that line format from both ends: a
hand-written file has to load, and what `save_inventory` writes has to load back equal to what the
listing saw. A malformed line inside our own section is expected to crash (author: crash rather
than a polished exit); a malformed line in another project's section is not ours to judge.
"""

import contextlib
import io
import os
from unittest import mock

from tests.support import NEW, OLD, SyncCase, load_sync

EOL = chr(10)  # the tests build files line by line, so no line literal holds an escape
PROVENANCE = "# dir = "  # the line that says which tree a section remembers
STAMP = "2020-01-02 03:04:05"
# two stamps that are not the listing form, derived rather than typed: the microseconds form is
# what str(datetime) writes and what the rcfile's own starttime holds; the short one lost a digit
MICRO_STAMP = STAMP + ".671826"
SHORT_STAMP = STAMP[:4] + STAMP[5:]
# what the case dir legitimately holds during a test: the trees, the HOME handed to the run, the
# files the runner pins into it, and a mutant script
CASE_ARTIFACTS = {"d1", "d2", "fakehome", "rcfile", "inventory.lst", "sync_mutant.py"}


def temps(folder):
    """The temp files `save_inventory` leaves behind in ``folder`` -- named, so they are findable."""
    return sorted(f for f in os.listdir(folder) if f.startswith("syncinv"))


@contextlib.contextmanager
def in_dir(path):
    """Run inside ``path``, and get the process back out even if the body explodes.

    A test that chdirs without this leaves the whole suite's cwd behind on a failure -- and the
    next test then writes its debris wherever the crash left us.
    """
    was = os.getcwd()
    os.chdir(path)
    try:
        yield path
    finally:
        os.chdir(was)


# names the feature has to survive: the parser splits the head by hand and the tail is the name, so
# a name may look like a header, hold the separator, hold the ini delimiters, hold a tab, or change
# case -- all of them arrive here through _files_list, which is measured to pass them through
WILD_NAMES = [
    "a/two  spaces.txt",
    "a/[bracket].txt",
    "a/e=equals.txt",
    "a/b:c.txt",
    "a/100%.txt",
    "a/MiXeD.txt",
    "a/cause.txt",
    "a/x = y.txt",  # holds the very separator the parser splits on
    "a/ends with space.txt ",
    "a/#hash",
    "a/tab" + chr(9) + "name",
    "no dir.txt",
]

# --- mutation points: each one must send the matching test red ----------------------------------
INV_SPLIT_LAST = (
    'head, sep, name = line.partition(" = ")',
    'head, sep, name = line.rpartition(" = ")',
)
INV_NO_SHAPE_CHECK = ("if len(fields) != ENTRY_FIELDS:", "if len(fields) < 0:")
INV_NO_STAMP_CHECK = ("if not self._is_stamp(fields):", "if False:")
INV_CASE_FOLDS = (
    'return name, (fields[0] + " " + fields[1], int(fields[2]))',
    'return name.lower(), (fields[0] + " " + fields[1], int(fields[2]))',
)
INV_DROPS_FOREIGN = ("if head != mine:", "if False:")
INV_STAMP_SWAPPED = (
    'lines.append(f"{stamp[0]} {stamp[1]} = {name}")',
    'lines.append(f"{stamp[1]} {stamp[0]} = {name}")',
)
INV_FROM_MEMORY = (
    "listx = self._files_list(subtree_path)",
    "listx = self._load_inventory(dirx, subtree_path)",
)
INV_DROPS_PREAMBLE = ('text = "".join(entry + "\\n" for entry in preamble) + text', 'text = ""')
INV_NO_PROVENANCE_CHECK = ("if seen and not _same_tree(saved, subtree_path):", "if False:")


class InvArgs:
    """Only what Plan's inventory helpers read out of Arguments."""

    def __init__(self, invfile, section=".default", pwdfile="", nfiles=1000000, verbose=False):
        self.invfile = invfile
        self.section = section
        self.pwdfile = pwdfile
        self.nfiles = nfiles
        self.verbose = verbose


class InvCase(SyncCase):
    """A case dir, an inventory path inside it, and a Plan on the real (or a mutant) module."""

    def setUp(self):
        super().setUp()
        self.sync = load_sync()
        self.inv = self.inv_path

    def plan(self, section=".default", mutant=None):
        sync = load_sync(self.mutant(mutant)) if mutant else self.sync
        return sync.Plan(InvArgs(self.inv, section))

    def tree(self, dirx: str) -> str:
        """The tree a section must name to be believed as the memory of this slot."""
        if dirx not in ("dir1", "dir2"):
            raise ValueError(f"not a side, and not about to be guessed as one: {dirx!r}")
        return (self.d1 if dirx == "dir1" else self.d2) + "/"

    def prov_line(self, dirx: str) -> str:
        return PROVENANCE + self.tree(dirx)

    def write_inv(self, *lines, crlf=False, prov: bool = True):
        """The inventory file, one argument per line -- nothing here needs an escape.

        Each section header is followed by the provenance line that makes it readable, because
        every test that hand-writes a file means a section about *this* case's trees; pass
        ``prov=False`` to write the provenance yourself (or to leave it out).
        """
        end = chr(13) + EOL if crlf else EOL
        out = []
        for line in lines:
            out.append(line)
            if prov and line.startswith("["):
                out.append(PROVENANCE + self.tree(line.strip("[]").rsplit(".", 1)[-1]))
        with open(self.inv, "w", encoding="utf-8") as handle:
            handle.write(end.join(out) + end)

    def read_inv(self):
        with open(self.inv, encoding="utf-8") as handle:
            return handle.read()

    def prov_of(self, header):
        """The tree the section claims to remember, or None when it does not say."""
        for line in self._raw_of(header):
            if line.startswith(PROVENANCE):
                return line[len(PROVENANCE) :]
        return None

    def _raw_of(self, header):
        body, inside = [], False
        for line in self.read_inv().splitlines():
            if line.startswith("["):
                inside = line == header
                continue
            if inside:
                body.append(line)
        return body

    def entries_of(self, header):
        """The entry lines under one section header, in file order -- the provenance line excluded."""
        return [ln for ln in self._raw_of(header) if ln.strip() and not ln.startswith(PROVENANCE)]

    def line_of(self, text):
        """The 1-based line an entry sits on in the file write_inv just built."""
        return self.read_inv().splitlines().index(text) + 1

    def capture(self, call):
        """What a call returned, and what the user was told while it ran."""
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = call()
        return result, buf.getvalue()

    def entry(self, name, stamp=STAMP, size=3):
        return f"{stamp} {size} = {name}"


class TestInventoryLoad(InvCase):
    """The reader, against a file written by hand: what the bytes must mean."""

    def test_a_hand_written_section_loads(self):
        self.write_inv("[.default.dir1]", self.entry("a/f.txt"))
        self.assertEqual(
            {"a/f.txt": (STAMP, 3)}, self.plan()._load_inventory("dir1", self.tree("dir1"))
        )

    def test_a_first_run_without_any_file_is_an_empty_inventory(self):
        self.assertEqual({}, self.plan()._load_inventory("dir1", self.tree("dir1")))

    def test_a_file_without_our_section_is_an_empty_inventory(self):
        self.write_inv("[.default.dir2]", self.entry("a/f.txt"))
        self.assertEqual({}, self.plan()._load_inventory("dir1", self.tree("dir1")))

    def test_a_section_is_believed_only_by_the_tree_it_was_written_for(self):
        """The section is named after the slot, so a line inside it has to say which tree it holds.

        Point dir1 at another tree -- a renamed mount, a second project -- and the memory under
        [.default.dir1] describes files that are not there: every move the plan then suggests is a
        guess about someone else's data. An unknown tree reads as no
        memory at all, and the user is told, because a silently empty memory is its own surprise.
        """
        self.write_inv("[.default.dir1]", self.entry("a/f.txt"))
        elsewhere = self.d2 + "/elsewhere/"
        loaded, told = self.capture(lambda: self.plan()._load_inventory("dir1", elsewhere))
        self.assertEqual({}, loaded, "a foreign tree's memory must not pass as ours")
        self.assertIn("warning", told)
        self.assertIn(elsewhere, told)
        self.assertIn(self.tree("dir1"), told)

    def test_a_section_that_does_not_say_which_tree_it_remembers_is_not_believed(self):
        """Our writer always records the line, so its absence means hand-editing or truncation."""
        self.write_inv("[.default.dir1]", self.entry("a/f.txt"), prov=False)
        loaded, told = self.capture(lambda: self.plan()._load_inventory("dir1", self.tree("dir1")))
        self.assertEqual({}, loaded, "a section that may come from anywhere comes from nowhere")
        self.assertIn("warning", told)

    def test_the_provenance_line_is_what_makes_a_hand_written_section_readable(self):
        self.write_inv("[.default.dir1]", self.prov_line("dir1"), self.entry("a/f.txt"), prov=False)
        self.assertEqual(
            {"a/f.txt": (STAMP, 3)}, self.plan()._load_inventory("dir1", self.tree("dir1"))
        )

    def test_check_bites_when_the_provenance_is_not_checked(self):
        self.write_inv("[.default.dir1]", self.entry("a/f.txt"))
        elsewhere = self.d2 + "/elsewhere/"
        real, _ = self.capture(lambda: self.plan()._load_inventory("dir1", elsewhere))
        liar = self.plan(mutant=INV_NO_PROVENANCE_CHECK)
        self.assertEqual(
            {"a/f.txt": (STAMP, 3)},
            liar._load_inventory("dir1", elsewhere),
            "the break must land on the one line that compares the two paths",
        )
        self.assertEqual({}, real, "and the real reader must refuse the same section")

    def test_each_side_reads_only_its_own_section(self):
        self.write_inv(
            "[.default.dir1]",
            self.entry("one.txt", size=1),
            "",
            "[.default.dir2]",
            self.entry("two.txt", size=2),
        )
        plan = self.plan()
        self.assertEqual({"one.txt": (STAMP, 1)}, plan._load_inventory("dir1", self.tree("dir1")))
        self.assertEqual({"two.txt": (STAMP, 2)}, plan._load_inventory("dir2", self.tree("dir2")))

    def test_another_projects_section_is_left_alone(self):
        """One file, one section per project: a foreign section is not our history."""
        self.write_inv(
            "[other.dir1]",
            self.entry("not/ours.txt", size=9),
            "",
            "[.default.dir1]",
            self.entry("ours.txt", size=1),
        )
        self.assertEqual(
            {"ours.txt": (STAMP, 1)}, self.plan()._load_inventory("dir1", self.tree("dir1"))
        )

    def test_a_foreign_section_cannot_break_our_load(self):
        self.write_inv(
            "[other.dir1]",
            "this is not an entry at all",
            "",
            "[.default.dir1]",
            self.entry("ours.txt", size=1),
        )
        self.assertEqual(
            {"ours.txt": (STAMP, 1)}, self.plan()._load_inventory("dir1", self.tree("dir1"))
        )

    def test_blank_lines_inside_a_section_are_ignored(self):
        self.write_inv(
            "[.default.dir1]",
            "",
            self.entry("a.txt", size=1),
            "",
            "",
            self.entry("b.txt", size=2),
            "",
        )
        self.assertEqual(
            {"a.txt": (STAMP, 1), "b.txt": (STAMP, 2)},
            self.plan()._load_inventory("dir1", self.tree("dir1")),
        )

    def test_a_crlf_inventory_still_loads(self):
        """Text mode translates the line ends, which is why the reader strips only the newline.

        If anyone later opens the inventory with newline="" to stop that translation, this is the
        test that goes red: a CR left inside an entry would make every name unmatchable.
        """
        self.write_inv("[.default.dir1]", self.entry("a/f.txt"), crlf=True)
        self.assertEqual(
            {"a/f.txt": (STAMP, 3)}, self.plan()._load_inventory("dir1", self.tree("dir1"))
        )

    def test_every_wild_name_loads_verbatim(self):
        self.write_inv("[.default.dir1]", *(self.entry(name, size=7) for name in WILD_NAMES))
        self.assertEqual(
            {name: (STAMP, 7) for name in WILD_NAMES},
            self.plan()._load_inventory("dir1", self.tree("dir1")),
            "the name is the tail of the line and must come back untouched",
        )

    def test_the_size_minus_one_is_kept_and_not_invented(self):
        """-1 is what the listing calls an unreadable column; a load must not turn it into 0."""
        self.write_inv("[.default.dir1]", self.entry("a/f.txt", size=-1))
        self.assertEqual(
            {"a/f.txt": (STAMP, -1)}, self.plan()._load_inventory("dir1", self.tree("dir1"))
        )

    def test_an_entry_without_a_size_field_crashes_rather_than_being_skipped(self):
        self.write_inv("[.default.dir1]", f"{STAMP} = a/f.txt")
        with self.assertRaises(ValueError):
            self.plan()._load_inventory("dir1", self.tree("dir1"))

    def test_an_entry_without_the_separator_crashes_too(self):
        self.write_inv("[.default.dir1]", f"{STAMP} 3 a/f.txt")
        with self.assertRaises(ValueError):
            self.plan()._load_inventory("dir1", self.tree("dir1"))

    def test_a_stamp_with_microseconds_crashes_because_ordering_depends_on_the_form(self):
        """str(datetime) writes this, and the rcfile's own starttime holds it.

        Every plan decision compares the mtime string against starttime, so a stored stamp in any
        other form silently decides every add, update and delete.
        """
        self.write_inv("[.default.dir1]", self.entry("a/f.txt", stamp=MICRO_STAMP))
        with self.assertRaises(ValueError):
            self.plan()._load_inventory("dir1", self.tree("dir1"))

    def test_a_stamp_of_the_wrong_width_crashes(self):
        self.write_inv("[.default.dir1]", self.entry("a/f.txt", stamp=SHORT_STAMP))
        with self.assertRaises(ValueError):
            self.plan()._load_inventory("dir1", self.tree("dir1"))

    # ------------------------------------------------------------------ prove the checks bite
    def test_check_bites_when_the_last_separator_is_the_one_used(self):
        """Splitting on the last " = " cuts a name that contains the separator in half."""
        self.write_inv("[.default.dir1]", self.entry("a/x = y.txt", size=7))
        with self.assertRaises(ValueError, msg="the mutant should have mis-split the line"):
            self.plan(mutant=INV_SPLIT_LAST)._load_inventory("dir1", self.tree("dir1"))

    def test_check_bites_when_the_entry_shape_is_not_checked(self):
        """Both ways the run stops; the check is load-bearing for the message, which is the point.

        A memory a human has to repair has to say which file and which line it choked on, so the
        observable difference is the message -- with the check gone the unpack dies nameless.
        """
        self.write_inv("[.default.dir1]", bad := f"{STAMP} = a/f.txt")
        where = f"line {self.line_of(bad)}"  # derived: write_inv puts a provenance line under the header
        with self.assertRaises(ValueError) as guarded:
            self.plan()._load_inventory("dir1", self.tree("dir1"))
        self.assertIn(where, str(guarded.exception))
        with self.assertRaises(ValueError) as unguarded:
            self.plan(mutant=INV_NO_SHAPE_CHECK)._load_inventory("dir1", self.tree("dir1"))
        self.assertNotIn(
            where,
            str(unguarded.exception),
            "the mutant must lose the named, located message; if it still names the "
            "line, the shape check is doing nothing",
        )

    def test_check_bites_when_the_stamp_shape_is_not_checked(self):
        self.write_inv("[.default.dir1]", self.entry("a/f.txt", stamp=MICRO_STAMP))
        self.assertEqual(
            {"a/f.txt": (MICRO_STAMP, 3)},
            self.plan(mutant=INV_NO_STAMP_CHECK)._load_inventory("dir1", self.tree("dir1")),
            "the mutant must accept a stamp no plan can order by; if it refuses, the "
            "stamp check is doing nothing",
        )

    def test_check_bites_when_the_name_is_case_folded(self):
        self.write_inv("[.default.dir1]", self.entry("a/MiXeD.txt"))
        self.assertNotIn(
            "a/MiXeD.txt",
            self.plan(mutant=INV_CASE_FOLDS)._load_inventory("dir1", self.tree("dir1")),
            "the mutant should have lower-cased the name",
        )


class TestInventorySave(InvCase):
    """The writer: what one side's section must hold, and what it must never touch."""

    def test_the_section_holds_what_the_listing_saw(self):
        self.add(1, "a/f.txt", b"abc", when=OLD)
        self.add(1, "b/g.txt", b"de", when=NEW)
        self.plan().save_inventory("dir1", self.d1 + "/")
        listing = self.plan()._files_list(self.d1 + "/")
        expected = sorted(f"{stamp[0]} {stamp[1]} = {name}" for name, stamp in listing.items())
        self.assertEqual(
            expected,
            self.entries_of("[.default.dir1]"),
            "the section is the listing, one entry per file, sorted",
        )

    def test_what_is_saved_loads_back_as_the_listing(self):
        for name in WILD_NAMES:
            self.add(1, name, b"payload", when=OLD)
        plan = self.plan()
        plan.save_inventory("dir1", self.d1 + "/")
        self.assertEqual(
            plan._files_list(self.d1 + "/"),
            plan._load_inventory("dir1", self.tree("dir1")),
            "save then load must be the identity on the listing",
        )

    def test_the_second_side_does_not_erase_the_first(self):
        self.add(1, "one.txt", b"a", when=OLD)
        self.add(2, "two.txt", b"bb", when=OLD)
        plan = self.plan()
        plan.save_inventory("dir1", self.d1 + "/")
        plan.save_inventory("dir2", self.d2 + "/")
        self.assertEqual([f"{STAMP} 1 = one.txt"], self.entries_of("[.default.dir1]"))
        self.assertEqual([f"{STAMP} 2 = two.txt"], self.entries_of("[.default.dir2]"))

    def test_save_records_which_tree_the_section_came_from(self):
        plan = self.plan()
        plan.save_inventory("dir1", self.tree("dir1"))
        plan.save_inventory("dir2", self.tree("dir2"))
        self.assertEqual(self.tree("dir1"), self.prov_of("[.default.dir1]"))
        self.assertEqual(self.tree("dir2"), self.prov_of("[.default.dir2]"))

    def test_another_projects_section_survives_our_save(self):
        """The file is shared, so a save rewrites its own section and nothing else."""
        other = "2019-01-01 01:02:03 9 = not/ours.txt"
        self.write_inv("[other.dir1]", other)
        self.add(1, "one.txt", b"a", when=OLD)
        self.plan().save_inventory("dir1", self.d1 + "/")
        self.assertIn("[other.dir1]", self.read_inv())
        self.assertIn(other, self.read_inv())
        self.assertIn(f"{STAMP} 1 = one.txt", self.read_inv())

    def test_what_sits_above_the_first_header_is_copied_through_the_save(self):
        """An old banner is somebody else's bytes: kept, not judged (the phone crash, 2026-10-21).

        The author's memory file on the phone opened with `# syncpy-listing 1` -- a banner nothing
        here writes, left by whatever wrote that file years ago -- and the two readers disagreed:
        `_load_inventory` walks past a line found outside a section, `_inventory_sections` refused
        it. The file therefore read for years and died in `save_inventory` on the first run with
        something to remember. A preamble is a foreign section with its header missing, so the
        rule for foreign sections applies: copy it through, do not judge it.
        """
        self.write_inv(
            "# syncpy-listing 1",
            "# dir = /a/tree/no/section/remembers/",
            "[other.dir1]",
            "2019-01-01 01:02:03 9 = not/ours.txt",
        )
        self.add(1, "one.txt", b"a", when=OLD)
        self.plan().save_inventory("dir1", self.d1 + "/")
        text = self.read_inv()
        self.assertEqual(
            ["# syncpy-listing 1", "# dir = /a/tree/no/section/remembers/"],
            text.splitlines()[:2],
            f"the preamble must come back as it was found, above everything:\n{text}",
        )
        self.assertIn("2019-01-01 01:02:03 9 = not/ours.txt", text)
        self.assertIn(f"{STAMP} 1 = one.txt", text)

    def test_a_preamble_is_copied_and_never_believed(self):
        """Preserving the bytes must not turn them into memory.

        The cheap reading of the fix was to take the lines above the first header as the first
        section's entries -- exactly how a stale tree ends up deleting real files, which is what
        the provenance line exists to stop. They are kept as bytes, read as
        nothing, and the section that *does* prove its tree is still the only thing believed.
        """
        ghost = self.entry("a/ghost.txt", size=4)
        self.write_inv(ghost, "[.default.dir1]", self.entry("a/keep.txt"))
        self.assertEqual(
            {"a/keep.txt": (STAMP, 3)},
            self.plan()._load_inventory("dir1", self.tree("dir1")),
            "a line above any header is bytes, not memory",
        )
        self.plan().save_inventory("dir1", self.d1 + "/")
        self.assertIn(ghost, self.read_inv())

    def test_check_bites_when_the_preamble_is_dropped_on_the_floor(self):
        """The pin on the write-back itself: forget it and somebody else's bytes vanish silently.

        Both directions are checked, because "the mutant loses it" is trivially green if the honest
        writer never kept it either. ``support.mutant`` raises when an anchor has drifted, so this
        test also dies the day ``save_inventory`` is rewritten and the preamble is dropped.
        """
        self.write_inv("# syncpy-listing 1", "[.default.dir1]")
        self.plan().save_inventory("dir1", self.d1 + "/")
        self.assertIn("# syncpy-listing 1", self.read_inv(), "the honest writer keeps the preamble")
        self.write_inv("# syncpy-listing 1", "[.default.dir1]")
        self.plan(mutant=INV_DROPS_PREAMBLE).save_inventory("dir1", self.d1 + "/")
        self.assertNotIn("# syncpy-listing 1", self.read_inv())

    def test_a_file_gone_from_disk_is_gone_from_the_section(self):
        self.add(1, "keep.txt", b"a", when=OLD)
        gone = self.add(1, "gone.txt", b"a", when=OLD)
        plan = self.plan()
        plan.save_inventory("dir1", self.d1 + "/")
        os.remove(gone)
        plan.save_inventory("dir1", self.d1 + "/")
        self.assertEqual(
            [f"{STAMP} 1 = keep.txt"],
            self.entries_of("[.default.dir1]"),
            "the section is the tree re-read from disk, not a memory of past trees",
        )

    def test_saving_twice_writes_the_same_bytes_and_leaves_no_temp_file_behind(self):
        self.add(1, "a/x.txt", b"a", when=OLD)
        self.add(1, "a/y.txt", b"ab", when=NEW)
        plan = self.plan()
        plan.save_inventory("dir1", self.d1 + "/")
        first = self.read_inv()
        plan.save_inventory("dir1", self.d1 + "/")
        self.assertEqual(first, self.read_inv(), "a save must be deterministic: entries sorted")
        left = sorted(set(os.listdir(self.case)) - CASE_ARTIFACTS)
        self.assertEqual([], left, f"a temp file leaked next to the inventory: {left}")

    def test_an_empty_side_saves_an_empty_section(self):
        self.plan().save_inventory("dir1", self.d1 + "/")
        self.assertIn("[.default.dir1]", self.read_inv())
        self.assertEqual([], self.entries_of("[.default.dir1]"))

    def test_a_different_project_name_goes_to_its_own_section(self):
        self.add(1, "one.txt", b"a", when=OLD)
        self.plan("myp").save_inventory("dir1", self.d1 + "/")
        self.assertEqual([f"{STAMP} 1 = one.txt"], self.entries_of("[myp.dir1]"))
        self.assertEqual(
            {},
            self.plan()._load_inventory("dir1", self.tree("dir1")),
            "another project's names are not ours",
        )

    # ------------------------------------------------------------------ prove the checks bite
    def test_check_bites_when_a_foreign_section_is_dropped(self):
        self.write_inv("[other.dir1]", "2019-01-01 01:02:03 9 = not/ours.txt")
        self.add(1, "one.txt", b"a", when=OLD)
        self.plan(mutant=INV_DROPS_FOREIGN).save_inventory("dir1", self.d1 + "/")
        self.assertNotIn(
            "not/ours.txt",
            self.read_inv(),
            "the mutant should have thrown another project's memory away",
        )

    def test_check_bites_when_the_stamp_is_written_the_other_way_round(self):
        self.add(1, "one.txt", b"a", when=OLD)
        plan = self.plan(mutant=INV_STAMP_SWAPPED)
        plan.save_inventory("dir1", self.d1 + "/")
        self.assertEqual(
            [f"1 {STAMP} = one.txt"],
            self.entries_of("[.default.dir1]"),
            "the mutant should have written the size where the date belongs",
        )
        with self.assertRaises(ValueError):
            plan._load_inventory(
                "dir1", self.tree("dir1")
            )  # and the reader will not agree with those bytes

    def test_check_bites_when_the_tree_is_not_reread_from_disk(self):
        self.add(1, "keep.txt", b"a", when=OLD)
        gone = self.add(1, "gone.txt", b"a", when=OLD)
        self.plan().save_inventory("dir1", self.d1 + "/")
        os.remove(gone)
        self.plan(mutant=INV_FROM_MEMORY).save_inventory("dir1", self.d1 + "/")
        self.assertIn(
            "gone.txt",
            self.read_inv(),
            "the mutant saved what it remembered instead of what is on disk",
        )


class TestInventoryThroughTheProgram(SyncCase):
    """The two helpers where they are really called: prepare() reads, main() writes."""

    def test_a_real_run_remembers_both_sides_after_the_sync(self):
        """The save must sit after realize(): the memory is of the trees the run left behind."""
        self.add(2, "a/new.txt", b"abc", when=NEW)  # only on side 2 -> copied to side 1
        self.write_rc()
        res = self.run_sync(dryrun=False)
        self.assertEqual(0, res.rc, res.out)
        self.assertTrue(res.has("saving inventories"), res.out)
        text = self.inv_text()
        self.assertIn("[.default.dir1]", text)
        self.assertIn("[.default.dir2]", text)
        remembered = [ln for ln in text.splitlines() if ln.endswith(" = a/new.txt")]
        self.assertEqual(2, len(remembered), f"both sides must remember the copied file: {text}")
        self.assertIn("2030-01-01 00:00:00 3 = a/new.txt", text)

    def test_an_inventory_we_did_not_write_still_saves_after_a_real_run(self):
        """The phone crash, end to end: a memory file beyond our recognition must not stop the run.

        The author's Termux `.syncpy.lst` opened with `# syncpy-listing 1`, and the run died *after*
        the sync was done -- the files copied, `=done` printed, then
        `ValueError: ... line 1: '# syncpy-listing 1' before any header` from `_inventory_sections`
        inside `_save_state`. So the work landed and its memory did not: the next run re-copied and
        died again, and the inventory stayed unreadable forever. A line outside a section is one the
        reader already walks past; the writer may not refuse what the reader tolerates.
        """
        self.add(2, "a/new.txt", b"abc", when=NEW)
        self.write_rc()
        with open(self.inv_path, "w", encoding="utf-8") as handle:
            handle.write("# syncpy-listing 1\n# dir = /a/tree/no/section/remembers/\n")
        res = self.run_sync(dryrun=False)
        self.assertEqual(0, res.rc, f"preamble bytes must never stop a run:\n{res.out}")
        self.assertTrue(res.has("saving inventories"), res.out)
        text = self.inv_text()
        self.assertEqual(
            ["# syncpy-listing 1", "# dir = /a/tree/no/section/remembers/"],
            text.splitlines()[:2],
            f"the preamble stays at the top of the file it came from:\n{text}",
        )
        self.assertIn("2030-01-01 00:00:00 3 = a/new.txt", text)

    def test_a_dry_run_writes_no_inventory(self):
        self.add(2, "a/new.txt", b"abc", when=NEW)
        self.write_rc()
        res = self.run_sync()
        self.assertEqual(0, res.rc, res.out)
        self.assertFalse(
            os.path.exists(self.inv_path), "-d must leave the memory of the trees exactly as it was"
        )

    def test_a_run_with_nothing_to_do_still_saves_both_sides(self):
        """The idle path saves -- when told to (author, 2026-10-20): a quiet run is what lets a
        stale entry age out, and asking is what lets the author run the tool to *prove* nothing
        changed without the tool then writing that proof away.
        """
        self.add(1, "a/x.txt", b"same", when=OLD)
        self.add(2, "a/x.txt", b"same", when=OLD)
        self.write_rc()
        res = self.run_sync(dryrun=False, answers="y\n")
        self.assertEqual(0, res.rc, res.out)
        self.assertTrue(res.idle(), f"a run with nothing to do must say so:\n{res.out}")
        self.assertTrue(res.has("=done"), f"an idle run that saved must report done:\n{res.out}")
        self.assertTrue(res.has("update inventory"), f"the idle exit must ask first:\n{res.out}")
        self.assertTrue(os.path.exists(self.inv_path), "an idle run must still leave a true memory")
        remembered = [ln for ln in self.inv_text().splitlines() if ln.endswith("= a/x.txt")]
        self.assertEqual(
            2, len(remembered), f"both sides must be remembered by an idle run\n{self.inv_text()}"
        )

    def seed_memory(self, *names, size: int = 4):
        """A memory as a previous run left it: both sections, each with its own ``# dir =``.

        Written by hand so the idle tests below start from "the tool already remembers both trees"
        without borrowing the very run they are about to examine.
        """
        text = ""
        for dirx, root in (("dir1", self.d1), ("dir2", self.d2)):
            text += f"[.default.{dirx}]\n{PROVENANCE}{root}/\n"
            text += "".join(f"{OLD} {size} = {name}\n" for name in names)
            text += "\n"
        with open(self.inv_path, "w", encoding="utf-8") as handle:
            handle.write(text)

    def test_a_quiet_run_answered_no_writes_neither_inventory_nor_clock(self):
        """``n`` at the first-run question leaves both halves of the state alone.

        A run holding **no** memory is the only idle run that is asked. Both halves matter: the
        inventory stays absent and ``starttime`` stays where it was. A run that quietly advanced the
        clock while claiming to do nothing would eat the next run's view of deletions -- the same class
        of failure, this time by agreement instead of by accident. The idle wording is cosmetics, so
        the assertion is the exit code and the two files, never a sentence (``Result.idle()`` pins the number).
        """
        self.add(1, "a/x.txt", b"same", when=OLD)
        self.add(2, "a/x.txt", b"same", when=OLD)
        self.write_rc()
        before = self.starttime()
        res = self.run_sync(dryrun=False, answers="n\n")
        self.assertEqual(0, res.rc, res.out)
        self.assertTrue(res.idle(), f"a run with nothing to do must say so:\n{res.out}")
        self.assertTrue(
            res.has("update inventory"),
            f"a run with no memory must ask before it writes:\n{res.out}",
        )
        self.assertFalse(
            os.path.exists(self.inv_path),
            f"no was the answer, so nothing may have been remembered\n{res.out}",
        )
        self.assertEqual(
            before, self.starttime(), "the clock must not move on a run that did nothing"
        )

    def test_a_quiet_run_holding_a_memory_is_asked_nothing_and_writes_nothing(self):
        """The author's ruling 2026-11-26: only a run with **no** memory is asked.

        ``answers=""`` is the whole test: were the question asked, stdin would end, ``dialog()`` would
        print why and leave by code 11, and the exit code below would go red. So the run says
        nothing, saves no inventory and leaves the clock exactly where the last run that had work left
        it -- the cost of which is recorded with the decision, not hidden here.
        """
        self.add(1, "a/x.txt", b"same", when=OLD)
        self.add(2, "a/x.txt", b"same", when=OLD)
        self.write_rc()
        self.seed_memory("a/x.txt")
        remembered = self.inv_text()
        before = self.starttime()
        res = self.run_sync(dryrun=False, answers="")
        self.assertEqual(0, res.rc, f"nobody was asked, so nothing may block on stdin:\n{res.out}")
        self.assertTrue(res.idle(), f"a run with nothing to do must say so:\n{res.out}")
        self.assertFalse(
            res.has("update inventory"),
            f"a run that already remembers both trees is not asked:\n{res.out}",
        )
        self.assertEqual(remembered, self.inv_text(), "the memory is not rewritten by an idle run")
        self.assertEqual(before, self.starttime(), "and neither is the clock")

    def test_the_update_flag_saves_a_quiet_run_holding_a_memory(self):
        """``-u`` is how a run that holds a memory refreshes it -- what a fixture has to reach for.

        The same route ``tests/test_moves.py::MoveCase.remember()`` builds its witness with, so it is
        pinned here rather than assumed: the inventories are rewritten from the trees as they stand
        and ``starttime`` moves on, exactly as a run that transferred something would.
        """
        self.add(1, "a/x.txt", b"same", when=OLD)
        self.add(2, "a/x.txt", b"same", when=OLD)
        self.write_rc()
        self.seed_memory("a/x.txt", "gone/y.txt")  # an entry the trees no longer hold
        before = self.starttime()
        res = self.run_sync(dryrun=False, answers="", extra=["-u"])
        self.assertEqual(0, res.rc, res.out)
        self.assertTrue(res.idle(), f"nothing was planned:\n{res.out}")
        self.assertTrue(res.has("saving inventories"), f"-u says save, so it saves:\n{res.out}")
        self.assertNotIn(
            "gone/y.txt",
            self.inv_text(),
            f"the memory is of the trees, not of the file it replaces:\n{self.inv_text()}",
        )
        self.assertIn("a/x.txt", self.inv_text())
        self.assertNotEqual(before, self.starttime(), "-u also advances the clock")

    def test_a_section_remembers_the_tree_it_was_saved_from(self):
        self.add(
            1, "one.txt", b"a", when=NEW
        )  # NEW on both sides: the run adds, it deletes nothing
        self.add(2, "two.txt", b"bb", when=NEW)
        self.write_rc()
        res = self.run_sync(dryrun=False)
        self.assertEqual(0, res.rc, res.out)
        text = self.inv_text()
        self.assertIn("# dir = " + self.d1 + "/", text)
        self.assertIn("# dir = " + self.d2 + "/", text)

    def test_the_program_says_so_when_a_section_remembers_another_tree(self):
        """A refused memory is announced, and the run degrades to no memory rather than to a guess."""
        self.add(2, "a/new.txt", b"abc", when=NEW)
        self.write_rc()
        first = self.run_sync(dryrun=False)
        self.assertEqual(0, first.rc, first.out)
        self.remember_as("/old/mount/asset/", "dir1")  # as a renamed mount or a hand edit would
        self.add(2, "b/new.txt", b"ab", when=NEW)
        res = self.run_sync(dryrun=False)
        self.assertEqual(0, res.rc, res.out)
        self.assertTrue(res.has("warning"), res.out)
        self.assertIn("/old/mount/asset/", res.out)
        self.assertIn(".default.dir1", res.out)
        # the margin is part of the frame: one space for a line of its own, two for a line that
        # belongs to the one above -- the indent every other plan line keeps
        self.assertIn("\n warning:", res.out, f"a warning is a plan line:\n{res.out}")
        self.assertIn(
            "\n  read as empty:", res.out, f"the reason belongs to the warning:\n{res.out}"
        )
        self.assertEqual(
            ["a/new.txt", "b/new.txt"],
            self.files(1),
            f"the sync must still be done, on no memory instead of a wrong one\n{res.out}",
        )

    def test_a_tree_typed_with_a_tilde_keeps_the_memory_of_it(self):
        """`dir1 = ~/asset/` in the rcfile, and `# dir = /home/jan/asset/` in the memory 8.3.0 wrote
        there. `~` is one way of typing one folder, not a second folder: the run that expanded it for
        `rsync` was left holding no memory of the tree it had just listed, and a side with no memory
        is a side whose lost files are copied back instead of deleted.
        """
        home = self.fake_home()
        tree = os.path.join(home, "asset")
        os.makedirs(tree)
        for name in ("keep.txt", "other.txt"):  # both sides hold both, older than the clock
            for side in (1, 2):
                self.add(side, name, b"content", when=OLD)
            os.rename(os.path.join(self.d1, name), os.path.join(tree, name))
        self.write_rc()
        typed = self.rc_text().replace("dir1 = " + self.d1 + "/", "dir1 = ~/asset/")
        self.assertNotEqual(self.rc_text(), typed, "the rcfile must really hold the typed spelling")
        with open(self.rc_path, "w", encoding="utf-8") as handle:
            handle.write(typed)
        first = self.run_sync(dryrun=False, home=home, dirs=False, answers="r\ny\n")
        self.assertEqual(0, first.rc, first.out)
        self.assertIn(
            "dir1 = ~/asset/", self.rc_text(), f"the file keeps what was typed:\n{first.out}"
        )
        self.remember_as(tree + "/", "dir1", of="~/asset")  # what 8.3.0 saved: the expanded path
        os.remove(os.path.join(tree, "keep.txt"))  # dir1 lost one, dir2 remembers it
        os.remove(os.path.join(self.d2, "other.txt"))  # dir2 lost one, dir1 remembers it
        res = self.run_sync(home=home, dirs=False, answers="r\n")
        self.assertEqual(0, res.rc, res.out)
        self.assertEqual([], res.warnings(), f"one tree, two spellings, no warning:\n{res.out}")
        self.assertEqual(["keep.txt"], res.names("delete", 2), res.out)
        # the other block cannot be looked up by side: the harness knows the two case dirs, and this
        # one answers to the name the user typed -- which is the point, so it is read as text
        self.assertIn(
            " delete 1 file from ~/asset/\n  other.txt\n",
            res.out,
            f"the plan prints the name the user gave:\n{res.out}",
        )
        self.assertNotIn(
            "add 1 file",
            res.out,
            f"a discarded memory copies a lost file back instead of deleting it:\n{res.out}",
        )

    def test_a_tree_is_known_by_where_it_leads_and_not_by_how_it_was_typed(self):
        """The rule that warning stands on, measured at the rule itself."""
        same_tree = load_sync()._same_tree
        home = self.fake_home()
        real = os.path.join(home, "asset")
        os.makedirs(real)
        through_a_link = os.path.join(self.case, "current")
        os.symlink(real, through_a_link)
        with mock.patch.dict(os.environ, {"HOME": home}):
            self.assertTrue(same_tree("~/asset/", real + "/"), "the rcfile keeps the typed name")
            self.assertTrue(same_tree(real + "/", real + "/"), "the same tree, one spelling")
            self.assertTrue(same_tree(real, real + "/"), "a trailing slash is not a second tree")
            self.assertTrue(same_tree(through_a_link + "/", real + "/"), "a mount reached by name")
        self.assertFalse(
            same_tree(None, real + "/"), "a section naming no tree is believed by none"
        )
        self.assertFalse(same_tree(home + "/other/", real + "/"), "a different folder is different")
        self.assertTrue(same_tree("nasbox::asset/", "nasbox::asset/"), "a peer is its own spec")
        self.assertFalse(same_tree("nasbox::asset/", "nasbox::other/"), "and that name is its own")

    def rc_text(self) -> str:
        """The rcfile as it stands on disk."""
        with open(self.rc_path, encoding="utf-8") as handle:
            return handle.read()

    def remember_as(self, path, dirx, of=None):
        """Rewrite one section's provenance line, as moving a mount or editing the file would.

        ``of`` names the tree whose section is meant, when it is not one of the two case dirs.
        """
        was = (
            "# dir = " + (of if of is not None else (self.d1 if dirx == "dir1" else self.d2)) + "/"
        )
        text = self.inv_text()  # read before open("w"): the truncate happens at the open itself
        edited = text.replace(was, "# dir = " + path)
        if edited == text:
            self.fail(f"the edit changed nothing, so the test would prove nothing: {was!r} absent")
        with open(self.inv_path, "w", encoding="utf-8") as handle:
            handle.write(edited)

    def test_an_inventory_name_that_is_empty_in_the_rcfile_falls_back_to_the_default(self):
        """An rcfile can hold ``invfile =``: hand-edited, damaged, or written by an older version.

        Nothing in the program writes that value, and the reset to the default lives on the CLI path
        only -- so the empty name reached ``os.replace(temp, "")`` and killed the run *after* the
        transfer, leaving a half-written copy in whatever directory the user stood in.
        """
        self.add(2, "a/new.txt", b"abc", when=NEW)
        home = self.fake_home()
        self.write_rc(invfile="")
        res = self.run_sync(dryrun=False, inv=None, home=home, cwd=self.case)
        self.assertEqual(0, res.rc, res.out)
        saved = os.path.join(home, ".syncpy.lst")
        self.assertTrue(
            os.path.exists(saved), f"the default name should have been used:\n{res.out}"
        )
        with open(saved, encoding="utf-8") as handle:
            self.assertIn("[.default.dir1]", handle.read())
        self.assertEqual([], temps(self.case), "a save that worked leaves no debris")

    def test_a_relative_name_in_the_rcfile_is_resolved_against_the_run_it_is_read_in(self):
        """Pinned today's contract: a relative name has no home of its own (still open).

        The name is made absolute when the rcfile is read, so it is absolute for that run -- but the
        next run, from another directory, resolves it again somewhere else. One project, several
        memories; the test goes red if that is ever changed to resolve against the rcfile instead.
        """
        self.add(2, "a/new.txt", b"abc", when=NEW)
        self.write_rc(invfile="rel.lst")
        res = self.run_sync(dryrun=False, inv=None, cwd=self.case)
        self.assertEqual(0, res.rc, res.out)
        self.assertTrue(os.path.exists(os.path.join(self.case, "rel.lst")), res.out)
        self.assertEqual([], temps(self.case))

    def test_the_program_names_the_inventory_by_an_absolute_path_when_it_complains(self):
        """What ``abspath`` at read time is actually worth: every message the user reads is findable.

        Without it the same complaint says ``rel.lst``, and a relative name in an error is a hunt
        through whatever directories the user last ran ``sync.py`` from.
        """
        self.add(2, "a/new.txt", b"abc", when=NEW)
        self.write_rc(invfile="rel.lst")
        with open(os.path.join(self.case, "rel.lst"), "w", encoding="utf-8") as handle:
            handle.write("[.default.dir1]\n# dir = " + self.d1 + "/\nnot an entry at all\n")
        res = self.run_sync(dryrun=False, inv=None, cwd=self.case)
        self.assertNotEqual(0, res.rc, f"a corrupt memory must stop the run: {res.out}")
        self.assertIn("not an entry at all", res.out)
        self.assertIn(
            os.path.join(self.case, "rel.lst"),
            res.out,
            f"the name must be absolute where it is reported\n{res.out}",
        )

    def test_verbose_names_the_file_it_asked_for_and_silence_keeps_it_private(self):
        """``-v`` answers "which inventory did you read?", which is the only cure for a memory that forked per directory in silence.

        A stored relative name is resolved against the run's cwd, and a run that found no memory
        prints nothing: it looks exactly like a first run, which is how a per-cwd fork stays hidden
        until a move turns into delete+add. Verbose may say more (it already lists the empty plan
        sections); a plain run must not read like a debug log, so the path stays out of its output.
        """
        self.add(1, "a/x.txt", b"x", when=OLD)
        self.write_rc(invfile="rel.lst")  # no -i: the command line would win and hide the case
        asked = os.path.join(self.case, "rel.lst")
        quiet = self.run_sync(cwd=self.case, inv=None)
        self.assertEqual(0, quiet.rc, quiet.out)
        self.assertNotIn(asked, quiet.out, f"the path is not for plain runs:\n{quiet.out}")
        talk = self.run_sync(cwd=self.case, inv=None, extra=("-v",))
        self.assertEqual(0, talk.rc, talk.out)
        self.assertIn(
            f" inventory {asked}", talk.out, f"-v must name the inventory it consulted:\n{talk.out}"
        )
        named = self.run_sync(cwd=self.case, inv=" ", extra=("-v",))  # -i ' ' resets to the default
        landed = os.path.join(
            self.case, "fakehome", os.path.basename(load_sync().DEFAULT_INVENTORY)
        )
        self.assertIn(
            f" inventory {landed}",
            named.out,
            f"-v must name what the fallback resolved to, ~ included:\n{named.out}",
        )

    def inv_text(self):
        with open(self.inv_path, encoding="utf-8") as handle:
            return handle.read()


class TestACrashedSaveLeavesEvidence(InvCase):
    """A save that dies after the temp file exists must lose nothing.

    The author's decision, so these tests are the guard for it: the temp is **left** where it is,
    for a human to read -- no cleanup on the way out. If anyone adds an unlink, or swallows the
    exception into a polite message, the first test below goes red.
    """

    def test_a_name_that_cannot_be_renamed_to_crashes_and_leaves_the_bytes_behind(self):
        """The rcfile can hold ``invfile =`` (empty): hand-edited, damaged, or from an old version.

        Nothing else reaches this point -- a name whose folder is missing dies before the temp is
        made, and a name rsync cannot print is dropped before it is ever saved (measured).
        """
        self.add(1, "a/f.txt", b"abc", when=OLD)
        plan = self.sync.Plan(InvArgs(""))  # exactly what _update_config leaves in args.invfile
        with in_dir(self.case):  # so the debris lands in the case dir, not in the project root
            with self.assertRaises(FileNotFoundError):
                plan.save_inventory("dir1", self.d1 + "/")  # crash, not a polished exit
            debris = temps(self.case)
            self.assertEqual(1, len(debris), f"the evidence must survive: {os.listdir(self.case)}")
            self.assertTrue(
                debris[0].startswith("syncinv-inventory-"),
                f"the name must say whose file it was: {debris[0]}",
            )
            path = os.path.join(self.case, debris[0])
            with open(path, encoding="utf-8") as handle:
                text = handle.read()
            mode = os.stat(path).st_mode & 0o777
        self.assertIn("[.default.dir1]", text)
        self.assertIn("# dir = " + self.d1 + "/", text)
        self.assertIn(
            "= a/f.txt", text, "a human must be able to read what was about to be written"
        )
        self.assertEqual(0o600, mode, "it is a list of the user's files: no the rest of the world")
        self.assertFalse(
            os.path.exists(self.inv_path),
            "a save that cannot land must not leave a half-built inventory elsewhere",
        )

    def test_the_debris_is_named_after_the_inventory_it_was_writing(self):
        """A crash can also be the disk refusing, with a perfectly good name.

        Then the leftover is the only thing that says which project's memory was mid-write, so the
        name has to carry the answer. The rename is the last call in the save, so patching it leaves
        the whole real path -- listing, sections, temp, bytes -- untouched.
        """
        self.add(1, "a/f.txt", b"abc", when=OLD)
        plan = self.plan()
        with (
            mock.patch.object(os, "replace", side_effect=OSError(28, "No space left on device")),
            self.assertRaises(OSError),
        ):
            plan.save_inventory("dir1", self.d1 + "/")
        debris = temps(self.case)
        self.assertEqual(1, len(debris), f"the evidence must survive: {os.listdir(self.case)}")
        self.assertTrue(
            debris[0].startswith("syncinv-inventory.lst-"),
            f"a leftover must say whose file it is: {debris[0]}",
        )
        with open(os.path.join(self.case, debris[0]), encoding="utf-8") as handle:
            self.assertIn("= a/f.txt", handle.read())

    def test_a_relative_inventory_name_is_taken_against_the_current_directory(self):
        """The Plan trusts the name it was handed: resolution is the read path's job.

        ``update_rcfile`` expands ``~`` and makes the name absolute before a Plan ever sees it (the
        rcfile test above pins that); a Plan built directly gets the string as given, which is what
        lets these tests keep their paths inside the case dir.
        """
        self.add(1, "a/f.txt", b"abc", when=OLD)
        plan = self.sync.Plan(InvArgs("inv.lst"))
        with in_dir(self.case):
            plan.save_inventory("dir1", self.d1 + "/")
            self.assertTrue(os.path.exists(os.path.join(self.case, "inv.lst")))
            self.assertEqual([], temps(self.case), "a save that worked leaves nothing behind")
