#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) Jan Hercek
"""
(Not so) Simple bidirectional synchronization using the rsync.
(c) 2022-2026 Jan Hercek.
"""
# pylint: disable=C0302  # too many lines in module

# Below is a lot of os.path_alike calls,
# I do not want them do replace with pathlib, because of danger to add bugs.
import enum
import os
import subprocess
import sys
import tempfile
import typing as t
from argparse import ArgumentParser, RawDescriptionHelpFormatter
from configparser import ConfigParser
from configparser import Error as ConfigError
from datetime import datetime, timedelta
from itertools import islice

VERSION = "8.3.1"
MIN_PYTHON = (3, 10)  # The oldest interpreter this program is expected to run on.
# It is set by the file's own syntax (match, Twhat)
#
DEFAULT_SECTION = ".default"
DEFAULT_RCFILE = "~/.syncpy.cfg"
DEFAULT_INVENTORY = "~/.syncpy.lst"
BEGIN_OF_TIME = "0001-01-01 00:00:00"
STAMP_SHAPE = "9999-99-99 99:99:99"
ENTRY_FIELDS = 3  # date, time, size: everything before the " = " of an inventory entry
JUST_THE_PAIR = 2  # a move's fingerprint may sit on its old name and its new one, on nobody else
MIN_REWRITE = 2  # moved names that must agree on one <old folder> -> <new folder> to believe it
PROVENANCE = "# dir = "  #  The line that says which tree a invfile section remembers.

Tstamp = tuple[str, int]  # (last changed "YYYY-MM-DD HH:MM:SS", size in bytes)
Tfiles = dict[str, Tstamp]  # {name:(datetime,size), ..}
Tmoves = dict[str, str]  # {file_from:file_to, ..}
# What one pass works on. Every pass reads only the names out of it; only a MOVE pass also reads
# the values, and it is the one that carries Tmoves -- so the pipeline below is typed Twhat and the
# two places that read values (_execute_moves, _one_pair) are where the shapes are told apart.
Twhat = Tfiles | Tmoves


class InventoryError(ValueError):
    """A line of the memory file that is not an entry: named by file, section and line."""


class Mode(enum.Enum):
    """Readable names."""

    ADD = 1
    UPD = 2
    DEL = 3
    MOV = 4


class Fore:
    """Foreground colors."""

    RED: str = ""
    GREEN: str = ""
    BLUE: str = ""
    CYAN: str = ""
    YELLOW: str = ""
    WHITE: str = ""
    LIGHTBLACK_EX: str = ""
    RESET: str = ""


class Style:
    """Coloring styles."""

    BRIGHT: str = ""
    NORMAL: str = ""
    RESET_ALL: str = ""


def colors_initialize() -> None:
    """Initialize the Fore and Style classes if colorama exists."""
    try:
        import colorama

        colorama.just_fix_windows_console()
        Fore.RED = colorama.Fore.RED
        Fore.GREEN = colorama.Fore.GREEN
        Fore.BLUE = colorama.Fore.BLUE
        Fore.CYAN = colorama.Fore.CYAN
        Fore.YELLOW = colorama.Fore.YELLOW
        Fore.WHITE = colorama.Fore.WHITE
        Fore.LIGHTBLACK_EX = colorama.Fore.LIGHTBLACK_EX
        Fore.RESET = colorama.Fore.RESET
        Style.BRIGHT = colorama.Style.BRIGHT
        Style.NORMAL = colorama.Style.NORMAL
        Style.RESET_ALL = colorama.Style.RESET_ALL
    except ModuleNotFoundError:
        pass


def dialog(msg: str, response: str) -> str:
    """Usage example: answer = dialog('Your choice?', 'go,wait')."""
    # on python 3.13 pixi venv: we must reset TTY before input(), so
    import readline  # noqa:F401 #pylint:disable=unused-import

    answers = [v.strip()[0] for v in response.split(",")]
    while True:
        # input(msg) wrongly counts ANSI characters, so we must print them first
        print(msg, end="")
        try:
            inp = input(" (" + response + ") ").strip().lower()  # 'Run' and 'run' mean the same
        except EOFError:  # no keyboard: cron, a closed pipe, a Ctrl-D on the empty line
            print("\nno answer: stdin ended, leaving")
            sys.exit(11)
        if not inp:
            continue
        if inp[0] in answers:
            return inp[0]


def isremote(sdir: str) -> bool:
    """A remote spec carries a host in front of the path: rsync://, host::mod, user@host:path."""
    head = sdir.split("/")[0]  # the host is what stands before the first '/'
    return ":" in head and len(head.split(":")[0]) > 1  # one letter before ':' is a drive


def _local_path(spec: str) -> str:
    """A folder as the machine sees it: rsync gets argv, so no shell is left to expand '~'."""
    return spec if isremote(spec) else os.path.expanduser(spec)


def _cmd_line(cmd: list[str]) -> str:
    """An argv list as one line, for the few places that print a command."""
    return " ".join(cmd)


def _same_tree(remembered: str | None, subtree_path: str) -> bool:
    """Whether a section remembers this tree; '~', a symlink and a slash are spellings of one."""
    if remembered is None:
        return False
    if isremote(remembered) or isremote(subtree_path):
        return remembered == subtree_path  # a peer is named by its spec, not by a path

    def spelling(spec: str) -> str:
        return os.path.realpath(os.path.expanduser(spec))

    return spelling(remembered) == spelling(subtree_path)


def python_floor() -> str:
    """MIN_PYTHON as text, so the number is written down once and printed in both places."""
    return ".".join(str(part) for part in MIN_PYTHON[:2])


def versions() -> str:
    """Build versions."""
    result = subprocess.run(["rsync", "-V"], check=False, text=True, capture_output=True)
    if result.returncode != 0:
        print(result.stderr)
        sys.exit(1)
    # the first line differs between builds ("protocol 31" vs "protocol version 32"), so take the
    # version and the protocol by shape: a leading digit and a plain number, never a token position
    tokens = result.stdout.splitlines()[0].split() if result.stdout else []
    version = next((token for token in tokens if token[:1].isdigit()), "0")
    protocol = next((token for token in reversed(tokens) if token.isdigit()), "0")
    rsync_version = version.split("-")[0] + "pv" + protocol
    python_version = sys.version.split()[0]
    return "sync.py:" + VERSION + " python:" + python_version + " rsync:" + rsync_version


def make_parser() -> ArgumentParser:
    """Build an ArgumentParser from command line."""
    info = f"""
        Bidirectional synchronization, using:
        {versions()}

        If two files differ by datetime/size, the rsync rules apply, so the newest/biggest \
        file is taken as the last copy for propagation.

        Conflicting files (changed on both sides after last sync) are marked with an \
        asterisk (*). A move whose folder and file name both changed rests on date and \
        size alone is marked with a tilde (~).

        A rename on one side is recognized as a move (printed in cyan, old name then new) and \
        renamed on the other, provided the inventory (see -i) still remembers the old name on \
        both sides; without that memory the pair stays a delete plus an add.

        The program requires the rsync command.
        The program runs only on Python {python_floor()} or above.
        If the colorama module exists, the program produces colored output.

        {Fore.BLUE}{Style.BRIGHT}Examples:{Fore.RESET}{Style.NORMAL}
          sync.py "~/myproject" "~/myproject-copy"
          sync.py -s myp "~/myproject" "/mnt/mobile/myproject"
          sync.py -s myp

        The first two examples sync and create/update the --s section, so next time \
        only the --section parameter is needed. You can have as many sync projects \
        as needed.

        {Fore.BLUE}{Style.BRIGHT}Preparation:{Fore.RESET}{Style.NORMAL}
        Before first use, prepare/prefill the folders with something like:
          rsync -aq rsync://user@nasbox/NAS/asset/ ./

        Oh, yes, sync.py is blazingly fast (due to the rsync),
        but absolutely no warranty! (due to me).""".replace("    ", "")
    parser = ArgumentParser(formatter_class=RawDescriptionHelpFormatter, epilog=info)
    parser.add_argument(
        "dir1", nargs="?", default="", help='first directory/file for sync, example "~/myproject"'
    )
    parser.add_argument(
        "dir2",
        nargs="?",
        default="",
        help='second directory/file for sync, example "rsync://user@nasbox/myproject"',
    )
    parser.add_argument(
        "-p",
        "--pwdfile",
        metavar="PF",
        dest="pwdfile",
        default="",
        help="password file name; stores the saved password for a remote rsync connection",
    )
    parser.add_argument(
        "-r",
        "--rcfile",
        metavar="RC",
        dest="rcfile",
        default="",  # not entered: the default name is used; "" or " " resets it back to that
        help=(
            f'rc file name, default is "{DEFAULT_RCFILE}" '
            "(an empty name or a single space resets it back to that default)"
        ),
    )
    parser.add_argument(
        "-s",
        "--section",
        metavar="SN",
        dest="section",
        default=DEFAULT_SECTION,
        help=f'section name inside the rcfile, default is "{DEFAULT_SECTION}"',
    )
    parser.add_argument(
        "-i",
        "--inventoryfile",
        metavar="IF",
        dest="invfile",
        default="",  # not entered == ""; a single space resets the saved name to the default
        help=(
            f'inventory file name, default is "{DEFAULT_INVENTORY}" '
            "(not given, or an empty name: the name saved in the section is used, and if the "
            f"section has none, that default is recorded; a single space resets the saved name "
            f"back to {DEFAULT_INVENTORY})"
        ),
    )
    parser.add_argument(
        "-u",
        "--updateinventory",
        action="store_const",
        dest="updateinventory",
        default=False,
        const=True,
        help="inventory is updated unconditionally if any changes were transferred; or "
        "if this flag is used.",
    )
    parser.add_argument(
        "-n",
        "--nfiles",
        metavar="NF",
        dest="nfiles",
        type=int,
        default=sys.maxsize,
        help="number of files to display, default is all files (sys.maxsize)",
    )
    parser.add_argument(
        "-t",
        "--notouch",
        action="store_const",
        dest="touch",
        default=True,
        const=False,
        help="`local files copied instead of deleted` get their `last changed` timestamp"
        " set to now; --notouch disables this behavior.",
    )
    parser.add_argument(
        "-c",
        "--nocolors",
        action="store_const",
        dest="colors",
        default=True,
        const=False,
        help="disable colors in output",
    )
    parser.add_argument(
        "-d",
        "--dryrun",
        action="store_const",
        dest="dryrun",
        default=False,
        const=True,
        help="show what would be done, no execution",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="store_const",
        dest="version",
        default=False,
        const=True,
        help="show the program version and exit",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_const",
        dest="verbose",
        default=False,
        const=True,
        help="verbosity: be a little more talkative (names the inventory read), default is False",
    )
    return parser


class Arguments:
    """Type conversions comes here; no dataclass because we need init method anyway."""

    def __init__(self, parser: ArgumentParser) -> None:
        """Validate and save cli arguments."""
        pex = os.path.expanduser
        pre = os.path.realpath
        pargs = parser.parse_args()
        self.parser = parser  # save for usage()
        self.dir1: str = pex(t.cast("str", pargs.dir1))
        self.dir2: str = pex(t.cast("str", pargs.dir2))
        self.dir1name: str = self.dir1
        self.dir2name: str = self.dir2
        self.pwdfile: str = pex(t.cast("str", pargs.pwdfile))
        self.rcfile: str = t.cast("str", pargs.rcfile)
        # kept exactly as typed: _update_config() decides what is saved, '~' is expanded later
        self.invfile: str = t.cast("str", pargs.invfile)  # "" = not entered, exactly as -i ""
        self.updateinventory: bool = pargs.updateinventory
        self.section: str = pargs.section  # always exists
        self.nfiles: int = pargs.nfiles  # always exists
        self.touch: bool = pargs.touch  # always exists
        self.colors: bool = pargs.colors  # always exists
        self.version: bool = pargs.version  # always exists
        self.dryrun: bool = pargs.dryrun  # always exists
        self.verbose: bool = pargs.verbose  # always exists
        self.stepinto: bool = False  # False=run, True=step
        self.transfer_failed: bool = False  # a pass failed: this run's memory must not be trusted
        self.oldstarttime: str = ""
        self.newstarttime: str = ""
        self.startworktime: datetime = datetime.now()
        self.config: ConfigParser = ConfigParser()
        if self.dir1 != "":
            self.dir1 = self._setup_dir(self.dir1)
        if self.dir2 != "":
            self.dir2 = self._setup_dir(self.dir2)
        if self.pwdfile not in ("", " "):
            self.pwdfile = pre(self.pwdfile)
        self._resolve_rcfile()

    def _exit(self, msg: str, errno: int) -> None:
        """Print error msg + usage, then properly quit program."""
        print("error:", msg)
        self.parser.print_usage()
        sys.exit(errno)

    def _setup_dir(self, name: str) -> str:
        """Dir name check and the trailing slash; the name is kept exactly as typed."""
        if name[-1] != "/":
            name += "/"
        return name

    def _shortcut_dir(self, name: str) -> str:
        """Make a nice shortcut from directory name, for printing."""
        if name[:8] != "rsync://":
            return name
        slash = name[8:].find("/")  # first / in url
        dot = name.rfind(".", slash)  # last . in IP
        if dot == -1:
            dot = name.find("@")  # if not IP, then try @
        if dot == -1:
            return name  # not IP, not user@ -> no change
        return name[:8] + ".." + name[dot + 1 :]

    def read_rcfile(self) -> None:
        """Just load the rcfile."""
        self._check_rcfile()
        try:
            self.config.read(self.rcfile)
        except ConfigError as err:  # a missing file is not one of these; it is created later
            self._exit(f"rcfile {self.rcfile} is not readable as a config: {err}", 6)

    def _resolve_rcfile(self) -> None:
        """What -r means for this run: the name as typed, or the default for "" and " "."""
        name = self.rcfile
        if name in ("", " "):
            name = DEFAULT_RCFILE
        self.rcfile = os.path.expanduser(name)

    def _check_rcfile(self) -> None:
        """Refuse a name that cannot hold the rcfile, we must have ability to write to the file."""
        if os.path.isdir(self.rcfile):
            self._exit(f"rcfile {self.rcfile} is a directory", 6)
        if os.path.exists(self.rcfile):
            if not os.access(self.rcfile, os.R_OK | os.W_OK):
                self._exit(f"rcfile {self.rcfile} is not a file we can read and rewrite", 6)
            return
        parent = os.path.dirname(self.rcfile) or "."
        if not os.path.isdir(parent):
            self._exit(f"rcfile {self.rcfile} cannot be created: {parent} is not a directory", 6)
        if not os.access(parent, os.W_OK):
            self._exit(f"rcfile {self.rcfile} cannot be created: {parent} is not writable", 6)

    def update_rcfile(self) -> None:
        """Update both rcfile and self args."""
        if self.section in self.config.sections():
            # command line has priority, update missing args then update config
            self._update_config()
        else:
            self._create_config()
        if self.invfile in ("", " "):  # an empty name in the rcfile means what -i " " means
            self._record_invfile()
        if self.invfile:  # '~' expanded for this run only; the rcfile keeps the name as typed
            self.invfile = os.path.abspath(os.path.expanduser(self.invfile))
        if "starttime" not in self.config[self.section]:
            self._exit(f"rcfile {self.rcfile} section [{self.section}] has no starttime", 6)
        self.oldstarttime = self.config[self.section]["starttime"]  # needed for plan preparation
        self.newstarttime = str(datetime.now())  # it will come into config at end of sync
        # save to disk: a dry run still records what the run was pointed at (the clock and the
        # stored dirs stay untouched -- see the TestStoredDirsGainTheirSlash tests)
        self._write_config()
        # make dir shortcuts
        self.dir1name = self._shortcut_dir(self.dir1)
        self.dir2name = self._shortcut_dir(self.dir2)

    def _write_config(self) -> None:
        """Rewrite the rcfile atomically, as save_inventory does: a crash must not truncate it."""
        folder = os.path.dirname(self.rcfile) or "."
        handle, temp = tempfile.mkstemp(prefix="syncrec-", dir=folder)
        with os.fdopen(handle, mode="w", encoding="utf-8") as configfile:
            self.config.write(configfile)
        os.replace(temp, self.rcfile)

    def _update_config(self) -> None:
        """."""
        if self.dir1 == "":  # not entered, read from config
            # .get: a section written by an older sync.py, or hand-edited, can lack the key
            self.dir1 = self.config[self.section].get("dir1", "")
        if self.dir2 == "":  # not entered, read from config
            self.dir2 = self.config[self.section].get("dir2", "")
        #
        if self.pwdfile == "":  # not entered, read from config
            self.pwdfile = self.config[self.section].get("pwdfile", "")
        elif self.pwdfile == " ":  # entered, need to clear in config
            self.pwdfile = self.config[self.section]["pwdfile"] = ""
        else:  # save
            self.config[self.section]["pwdfile"] = self.pwdfile
        if self.pwdfile != "":  # fix '~'
            self.pwdfile = os.path.expanduser(self.pwdfile)
            self.pwdfile = os.path.realpath(self.pwdfile)
        #
        if self.invfile == "" and "invfile" in self.config[self.section]:
            self.invfile = self.config[self.section]["invfile"]
        else:
            self._record_invfile()
        # finalize dirs
        if self.dir1 == "":  # the section could not answer either, and neither could the command
            self._exit("dir1 must be entered", 4)
        if self.dir2 == "":
            self._exit("dir2 must be entered", 5)
        self.dir1 = self._setup_dir(self.dir1)
        self.dir2 = self._setup_dir(self.dir2)
        if not self.dryrun:  # the stored name gains the slash too: the file says what was used
            self.config[self.section]["dir1"] = self.dir1
            self.config[self.section]["dir2"] = self.dir2
        # version,verbose,stepinto and dryrun are not saved, they are always read from cli

    def _record_invfile(self) -> None:
        """What belongs in the rcfile: the CLI name as typed, or the default for "" and " "."""
        self.invfile = DEFAULT_INVENTORY if self.invfile in ("", " ") else self.invfile
        self.config[self.section]["invfile"] = self.invfile

    def _create_config(self) -> None:
        """."""
        # create config section
        if self.dir1 == "" and self.dir2 == "":
            self._exit("dir1 and dir2 must be entered", 3)
        if self.dir1 == "":
            self._exit("dir1 must be entered", 4)
        if self.dir2 == "":
            self._exit("dir2 must be entered", 5)
        self.config[self.section] = {}
        self.config[self.section]["dir1"] = self.dir1
        self.config[self.section]["dir2"] = self.dir2
        self.config[self.section]["pwdfile"] = self.pwdfile
        self._record_invfile()  # the same rule as in _update_config
        self.config[self.section]["starttime"] = BEGIN_OF_TIME

    def finalize_rcfile(self) -> None:
        """Save start time into rcfile."""
        self.config[self.section]["starttime"] = self.newstarttime
        self._write_config()


class Plan:
    """Main synchronization logic."""

    def __init__(self, args: Arguments) -> None:
        """We need arguments available."""
        self.args = args
        self.list1: Tfiles  # list of all files in dir1 directory
        self.list2: Tfiles
        self.inventory1: Tfiles
        self.inventory2: Tfiles
        self.addto1: Tfiles  # new files in the dir2, send them to dir1
        self.addto2: Tfiles
        self.updon1: Tfiles
        self.updon2: Tfiles
        self.delon1: Tfiles
        self.delon2: Tfiles
        self.movon1: Tmoves  # key=file_from, value=file_to
        self.movon2: Tmoves  # ..
        # every new name a move pass weighed as one half of a possible rename, taken or refused:
        # a pair the passes said no to stays a delete+delete, where copy and no are still answers
        self.seen_by_moves: set[str] = set()

    def prepare(self) -> None:
        """Configure plan."""
        if self.args.verbose:
            print(f" inventory {self.args.invfile}")
        self.list1 = self._files_list(self.args.dir1)
        self.list2 = self._files_list(self.args.dir2)
        self.inventory1 = self._load_inventory("dir1", self.args.dir1)
        self.inventory2 = self._load_inventory("dir2", self.args.dir2)
        self.addto1 = self._addition_list(self.list2, self.list1)
        self.addto2 = self._addition_list(self.list1, self.list2)
        self.delon1 = self._deletion_list(self.list2, self.list1, self.addto1)
        self.delon2 = self._deletion_list(self.list1, self.list2, self.addto2)
        self.updon1 = self._updation_list(self.list2, self.list1, self.addto1 | self.delon1)
        self.updon2 = self._updation_list(self.list1, self.list2, self.addto2 | self.delon2)
        self.movon1 = self._moves_for_side(1)
        self.movon2 = self._moves_for_side(2)
        # after the moves on purpose: a pair they refused stays a delete for the user to answer
        self._reclassify_denied_deletions()
        # sorted once, here: the plan the user reads is the plan the run performs, so show(), step
        # mode and the --files-from file must all agree on one order, stable across runs
        for names in (
            self.addto1,
            self.addto2,
            self.delon1,
            self.delon2,
            self.updon1,
            self.updon2,
            self.movon1,
            self.movon2,
        ):
            ordered = sorted(names.items())
            names.clear()
            names.update(ordered)

    def _reclassify_denied_deletions(self) -> None:
        """A deletion the peer's memory denies is not one: the file is new on this side."""
        for delon, peer, addto_other in (
            (self.delon1, self.inventory2, self.addto2),
            (self.delon2, self.inventory1, self.addto1),
        ):
            if not peer:
                continue  # no witness on that side: every decision there stays the clock's alone
            for name in sorted(delon):
                if name in peer or name in self.seen_by_moves:
                    continue  # the memory holds it, or a rename may explain it and the user decides
                addto_other[name] = delon[name]  # a copy, never a deletion
                del delon[name]

    def _moves_for_side(self, side: int) -> Tmoves:
        """One side's moves, or nothing at all when no tree here can be renamed."""
        if isremote(self.args.dir1) and isremote(self.args.dir2):
            return {}
        if side == 1:
            return self._moving_list(self.addto1, self.delon1, self.delon2)
        return self._moving_list(self.addto2, self.delon2, self.delon1)

    def _files_list(self, srcdir: str) -> Tfiles:
        """Traverse directory and make set of its files."""
        cmd: list[str] = ["rsync"]
        if isremote(srcdir) and self.args.pwdfile != "":
            cmd.append("--password-file=" + self.args.pwdfile)
        cmd += ["--recursive", _local_path(srcdir)]
        try:
            out = subprocess.check_output(cmd)
        except subprocess.CalledProcessError as e:
            print(f"error {e.returncode}: {_cmd_line(cmd)}\n{e.output}")
            sys.exit(e.returncode)
        fileslist: Tfiles = {}
        escaped: list[str] = []
        links: list[str] = []
        special: list[str] = []
        for fline in out.decode("utf-8", "surrogateescape").splitlines()[1:]:
            flist = fline.split(maxsplit=4)
            if flist[0][0] == "d":
                continue  # ignore directory names
            if flist[0][0] == "l":
                links.append(flist[4])  # symlinks are not synced; reported below
                continue
            if flist[0][0] in ("p", "s", "b", "c"):
                # a fifo, socket or device is not synced: rsync skips non-regular files, so it
                # would stay a one-sided entry in the plan and then be deleted as a stale file
                special.append(flist[4])
                continue
            if "\\#" in flist[4]:
                escaped.append(flist[4])  # bytes rsync could not print; reported below
                continue
            fileslist[flist[4]] = (
                flist[2].replace("/", "-") + " " + flist[3],
                self._size_of(flist[1]),
            )
        self._warn_untrusted(escaped, "name(s) escaped by rsync, ignored", srcdir)
        self._warn_untrusted(links, "symlink(s) ignored", srcdir)
        self._warn_untrusted(special, "non-regular file(s) ignored", srcdir)
        return fileslist  # {name:(datetime,size), ..}

    @staticmethod
    def _size_of(token: str) -> int:
        """Parse rsync's size column, which is not a plain number."""
        digits = "".join(ch for ch in token if ch.isdigit())
        return int(digits) if digits else -1

    def _load_inventory(self, dirx: str, subtree_path: str) -> Tfiles:
        """Load inventory from self.args.invfile, section self.args.section+"."+dirx."""
        mine = "[" + self.args.section + "." + dirx + "]"
        out: Tfiles = {}
        if not os.path.exists(self.args.invfile):  # the first run has no memory yet
            return out
        inside = False
        seen = False
        saved = None
        with open(self.args.invfile, encoding="utf-8") as inventoryfile:
            for lineno, line in enumerate(inventoryfile, start=1):
                text = line.removesuffix("\n")  # only the line end: a name keeps every other space
                if text.startswith("["):
                    # an entry line always starts with a date, so a header line is never a name
                    inside = text == mine
                    seen = seen or inside
                    continue
                if not inside or not text.strip():
                    continue  # another project's section is not ours to read, let alone to judge
                if text.startswith(PROVENANCE):
                    saved = text.removeprefix(PROVENANCE)
                    continue
                name, stamp = self._inventory_entry(text, mine, lineno)
                out[name] = stamp
        if seen and not _same_tree(saved, subtree_path):
            remembered = "nothing" if saved is None else repr(saved)
            print(
                Style.BRIGHT + Fore.WHITE,  # a warning is not a plan line: it is about one
                f" warning: {mine} remembers {remembered}, not {subtree_path!r}",
                Style.RESET_ALL,
                sep="",  # the margin is one space, as on every other line of the frame
            )
            print("  read as empty: the tree does not match the memory of it")
            return {}
        return out

    def _inventory_entry(self, line: str, section: str, lineno: int) -> tuple[str, Tstamp]:
        """Take "mtime size = name" apart: the name is the tail of the line and never a key."""
        head, sep, name = line.partition(" = ")
        if sep != " = " or name == "":
            problem = f"{self.args.invfile} {section} line {lineno}: no separator in {line!r}"
            raise InventoryError(problem)
        fields = head.split()
        if not self._is_stamp(fields):
            problem = f"{self.args.invfile} {section} line {lineno}: {line!r} not mtime size"
            raise InventoryError(problem)
        return name, (fields[0] + " " + fields[1], int(fields[2]))

    @staticmethod
    def _is_stamp(fields: list[str]) -> bool:
        """Every plan decision is "mtime string < starttime string", so ensure we have it right."""
        if len(fields) != ENTRY_FIELDS:
            return False
        date, hour, size = fields
        stamp = date + " " + hour
        if len(stamp) != len(STAMP_SHAPE):
            return False
        for got, want in zip(stamp, STAMP_SHAPE, strict=True):
            if want == "9":
                if not got.isdigit():
                    return False
            elif got != want:
                return False
        return size.isdigit() or (size[:1] == "-" and size[1:].isdigit())

    def save_inventory(self, dirx: str, subtree_path: str) -> None:
        """Save inventory into self.args.invfile, section self.args.section+"."+dirx."""
        listx = self._files_list(subtree_path)  # refresh from disk: what the run left behind
        # size = -1 mean a column we could not read
        lines: list[str] = [PROVENANCE + subtree_path]  # so a later run knows whose tree this was
        for name, stamp in sorted(listx.items()):
            lines.append(f"{stamp[0]} {stamp[1]} = {name}")
        mine = "[" + self.args.section + "." + dirx + "]"
        preamble, existing = self._inventory_sections()
        sections: list[tuple[str, list[str]]] = []
        for head, body in existing:
            if head != mine:
                sections.append((head, body))  # other projects, and the other side of this one
        sections.append((mine, lines))
        text = "".join(
            head + "\n" + "".join(entry + "\n" for entry in body) + "\n" for head, body in sections
        )
        # Whatever sat above the first header is somebody else's: an old banner, a provenance line
        # from before there were sections, a comment a human added. _load_inventory already ignores
        # it, so the save keeps the bytes rather than refusing a file it reads without complaint.
        text = "".join(entry + "\n" for entry in preamble) + text
        # now save atomically: build a tmp file, then rename
        folder = os.path.dirname(self.args.invfile) or "."
        stem = os.path.basename(self.args.invfile).strip()[:20] or "inventory"
        handle, temp = tempfile.mkstemp(prefix=f"syncinv-{stem}-", dir=folder)
        with os.fdopen(handle, mode="w", encoding="utf-8") as inventoryfile:
            inventoryfile.write(text)
        os.replace(temp, self.args.invfile)

    def _inventory_sections(self) -> tuple[list[str], list[tuple[str, list[str]]]]:
        """The inventory file as (preamble, (header, entries) pairs), in the order it holds them."""
        # The preamble is every line above the first header, kept as it was found.
        if not os.path.exists(self.args.invfile):
            return [], []
        preamble: list[str] = []
        found: list[tuple[str, list[str]]] = []
        with open(self.args.invfile, encoding="utf-8") as inventoryfile:
            for line in inventoryfile:
                text = line.removesuffix("\n")
                if text.startswith("["):
                    found.append((text, []))
                    continue
                if not text.strip():
                    continue  # blank lines are layout; one is written between sections anyway
                if not found:
                    preamble.append(text)
                    continue
                found[-1][1].append(text)
        return preamble, found

    def _addition_list(self, src: Tfiles, dst: Tfiles) -> Tfiles:
        """Do addition src -> dst ."""
        out: Tfiles = {}
        oldtime = self.args.oldstarttime
        for file in src:
            if (file in dst) or (src[file][0] < oldtime):
                continue
            out[file] = src[file]
        return out

    def _deletion_list(self, src: Tfiles, dst: Tfiles, ignore: Tfiles) -> Tfiles:
        """Do deletion src -> dst, skip ignore files."""
        out: Tfiles = {}
        oldtime = self.args.oldstarttime
        for file in dst:
            if (file in ignore) or (file in src) or (dst[file][0] >= oldtime):
                continue
            out[file] = dst[file]
        return out

    def _updation_list(self, src: Tfiles, dst: Tfiles, ignore: Tfiles) -> Tfiles:
        """Do updation src -> dst, skip ignore files."""
        out: Tfiles = {}
        oldtime = self.args.oldstarttime
        for file in src:
            if (file in ignore) or (file not in dst) or (src[file][0] <= dst[file][0]):
                continue
            conflict = "* " if dst[file][0] >= oldtime else ""
            out[conflict + file] = src[file]
        return out

    def _moving_list(self, addto: Tfiles, delon: Tfiles, delon_other: Tfiles) -> Tmoves:
        """Build mov list for a side (dir1/dir2) defined by addto+delon."""
        out: Tmoves = self._moving_dirs(delon, delon_other)
        out.update(self._moving_renamed(delon, delon_other))
        out.update(self._moving_files(addto, delon))
        return out

    def _refuse_double_claims(self, out: Tmoves, claims: dict[str, list[str]]) -> None:
        """Drop every pair whose new name two old names both want: no witness picks between them."""
        for origins in claims.values():
            if len(origins) > 1:  # which one the user renamed is not witnessed, so refuse both
                for file_from in origins:
                    del out[file_from]  # neither is a move

    def _moving_files(self, addto: Tfiles, delon: Tfiles) -> Tmoves:
        """Detection: a file renamed in its own folder, on this side only."""
        out: Tmoves = {}
        claims: dict[str, list[str]] = {}  # every old name that wants a given new one
        by_size: dict[int, list[str]] = {}
        for file_to, stamp in sorted(addto.items()):
            by_size.setdefault(stamp[1], []).append(file_to)
        for file_from, stamp in sorted(delon.items()):
            if stamp[1] < 0:  # an unreadable size cannot match anything, not even another -1
                continue
            if self.inventory1.get(file_from) != stamp or self.inventory2.get(file_from) != stamp:
                continue  # the memory of both sides is what says this name is the old one
            # the size is what says these two names are the same bytes, and a name either
            # side's memory knows is not a new one -- the bucket holds only size-equal names
            candidates = [
                name
                for name in by_size.get(stamp[1], ())
                if name not in self.inventory1 and name not in self.inventory2
            ]
            self.seen_by_moves.update(candidates)
            if len(candidates) != 1:  # two new names for one old one: no witness picks between them
                continue
            out[file_from] = candidates[0]
            claims.setdefault(candidates[0], []).append(file_from)
        self._refuse_double_claims(out, claims)  # two old names for one new file name
        for file_from, file_to in out.items():
            del delon[file_from]  # the old name was not deleted, it was renamed
            del addto[file_to]  # and the copy that would have re-created it is not wanted either
        return out

    def _moving_renamed(self, delon: Tfiles, delon_other: Tfiles) -> Tmoves:
        """Detection: `mv old new`, witnessed by the memory of both sides."""
        out: Tmoves = {}
        claims: dict[str, list[str]] = {}  # every old name that wants a given new one
        by_stamp: dict[Tstamp, list[str]] = {}
        for file_to, stamp in sorted(delon_other.items()):
            by_stamp.setdefault(stamp, []).append(file_to)
        shared: dict[Tstamp, set[str]] | None = None  # built only once a witnessed pair needs it
        for file_from, stamp in sorted(delon.items()):
            if stamp[1] < 0:  # an unknown size is never evidence, not even against another -1
                continue
            if self.inventory1.get(file_from) != stamp or self.inventory2.get(file_from) != stamp:
                continue  # the memory of both sides is what says this name is the old one
            candidates = [
                name
                for name in by_stamp.get(stamp, ())
                if name not in self.inventory1 and name not in self.inventory2
            ]
            # recorded before the brake is consulted, so a pair the brake refuses is known to have
            # been weighed too: it belongs to the user, not to the memory
            self.seen_by_moves.update(candidates)
            if shared is None:  # every name in either tree carrying this mtime and size
                shared = self._stamp_owners()
            if len(shared.get(stamp, ())) > JUST_THE_PAIR:  # more than the pair: a coincidence
                continue
            if len(candidates) != 1:  # two names answer the lookup: no witness picks between them
                continue
            out[file_from] = candidates[0]
            claims.setdefault(candidates[0], []).append(file_from)
        self._refuse_double_claims(out, claims)  # two old names for one new name
        for file_from, file_to in out.items():
            del delon[file_from]  # the old name was not deleted, it was renamed
            del delon_other[file_to]  # and the new name is not a deletion either
        return out

    def _stamp_owners(self) -> dict[Tstamp, set[str]]:
        """Every name in either tree, grouped by the (mtime, size) fingerprint a rename leaves."""
        owners: dict[Tstamp, set[str]] = {}
        for listing in (self.list1, self.list2):
            for name, value in listing.items():
                owners.setdefault(value, set()).add(name)
        return owners

    @staticmethod
    def _inferred(file_from: str, file_to: str) -> bool:
        """True when only the stamp connects the names: no folder and no file name survived."""
        return os.path.dirname(file_from) != os.path.dirname(file_to) and os.path.basename(
            file_from
        ) != os.path.basename(file_to)

    @staticmethod
    def _rewrite(file_from: str, file_to: str) -> tuple[str, str] | None:
        """The <old folder> -> <new folder> that would carry `file_from` to `file_to`, or None."""
        old, new = file_from.split("/"), file_to.split("/")
        if len(old) != len(new):  # a name that also changed depth is not under a renamed folder
            return None
        where = -1
        for index, (left, right) in enumerate(zip(old, new, strict=True)):
            if left != right:
                where = index
                break
        if where < 0:  # the same name on both sides: nothing was renamed
            return None
        if old[where + 1 :] != new[where + 1 :]:
            return None  # the path below the folder changed: this rename did not carry this name
        return "/".join(old[: where + 1]), "/".join(new[: where + 1])

    @staticmethod
    def _rewrite_support(watched: dict[str, list[str]]) -> dict[tuple[str, str], int]:
        """How many old names each <old folder> -> <new folder> is witnessed by."""
        support: dict[tuple[str, str], int] = {}
        for file_from, candidates in watched.items():
            for name in candidates:
                rewrite = Plan._rewrite(file_from, name)
                if rewrite is not None:
                    support[rewrite] = support.get(rewrite, 0) + 1
        return support

    def _moving_dirs(self, delon: Tfiles, delon_other: Tfiles) -> Tmoves:
        """Detection: renamed directories."""
        out: Tmoves = {}
        claims: dict[str, list[str]] = {}  # every old name that wants a given new one
        by_key: dict[tuple[Tstamp, str], list[str]] = {}  # the cheap index; the path only splits it
        for file_to, stamp in sorted(delon_other.items()):
            by_key.setdefault((stamp, os.path.basename(file_to)), []).append(file_to)
        watched: dict[str, list[str]] = {}  # every name both memories agree is the old one
        for file_from, stamp in sorted(delon.items()):
            if stamp[1] < 0:  # an unknown size is never evidence
                continue
            if self.inventory1.get(file_from) != stamp or self.inventory2.get(file_from) != stamp:
                continue  # the memory of both sides is what says this name is the old one
            base = os.path.basename(file_from)
            candidates = [
                name
                for name in by_key.get((stamp, base), ())
                if name not in self.inventory1 and name not in self.inventory2
            ]
            self.seen_by_moves.update(candidates)
            watched[file_from] = candidates
        # the witness count is worth computing only when some bucket has more than one name in it
        support: dict[tuple[str, str], int] | None = None
        for file_from, candidates in watched.items():
            if len(candidates) > 1:  # a basename cannot tell them apart; the path below it can
                if support is None:
                    support = self._rewrite_support(watched)
                candidates = [
                    name
                    for name in candidates
                    if (rewrite := self._rewrite(file_from, name)) is not None
                    and support.get(rewrite, 0) >= MIN_REWRITE
                ]
            if len(candidates) != 1:  # choosing between two is a deletion waiting to happen
                continue
            out[file_from] = candidates[0]
            claims.setdefault(candidates[0], []).append(file_from)
        self._refuse_double_claims(out, claims)  # two old folders for one new folder name
        for file_from, file_to in out.items():
            del delon[file_from]
            del delon_other[file_to]
        return out

    def show(self) -> None:
        """Show what should be done at self.realize()."""
        mov1color = Fore.CYAN if len(self.movon1) > 0 else Fore.LIGHTBLACK_EX
        mov2color = Fore.CYAN if len(self.movon2) > 0 else Fore.LIGHTBLACK_EX
        add1color = Fore.GREEN if len(self.addto1) > 0 else Fore.LIGHTBLACK_EX
        del1color = Fore.RED if len(self.delon1) > 0 else Fore.LIGHTBLACK_EX
        upd1color = Fore.YELLOW if len(self.updon1) > 0 else Fore.LIGHTBLACK_EX
        add2color = Fore.GREEN if len(self.addto2) > 0 else Fore.LIGHTBLACK_EX
        del2color = Fore.RED if len(self.delon2) > 0 else Fore.LIGHTBLACK_EX
        upd2color = Fore.YELLOW if len(self.updon2) > 0 else Fore.LIGHTBLACK_EX
        if self.args.verbose or len(self.movon1) > 0:
            self._show_moved(mov1color, self.args.dir1name, self.movon1)
        if self.args.verbose or len(self.movon2) > 0:
            self._show_moved(mov2color, self.args.dir2name, self.movon2)
        if self.args.verbose or len(self.updon1) > 0:
            self._show_out("update", "in", upd1color, self.args.dir1name, self.updon1)
        if self.args.verbose or len(self.updon2) > 0:
            self._show_out("update", "in", upd2color, self.args.dir2name, self.updon2)
        # the print order IS realize()'s execution order: a copy lands before anything is
        # deleted, and a plan that advertised the reverse would describe a run it does not perform
        if self.args.verbose or len(self.addto1) > 0:
            self._show_out("add", "to", add1color, self.args.dir1name, self.addto1)
        if self.args.verbose or len(self.addto2) > 0:
            self._show_out("add", "to", add2color, self.args.dir2name, self.addto2)
        if self.args.verbose or len(self.delon1) > 0:
            self._show_out("delete", "from", del1color, self.args.dir1name, self.delon1)
        if self.args.verbose or len(self.delon2) > 0:
            self._show_out("delete", "from", del2color, self.args.dir2name, self.delon2)

    def _show_out(self, msg: str, where: str, color: str, name: str, files: Tfiles) -> None:
        """Used for add,update,delete."""
        print(color, msg, end="")
        print(color, f"{len(files)} {_plural(len(files))} {where}", name)
        print(Style.RESET_ALL, end="")
        for file in islice(files, self.args.nfiles):
            print(" ", file)
        if len(files) > self.args.nfiles:
            print("  ...")

    def _show_moved(self, color: str, name: str, moves: Tmoves) -> None:
        """A move is a pair, so it gets its own printer: the old name, then the new one."""
        print(color, "move", end="")
        print(color, f"{len(moves)} {_plural(len(moves))} in", name)
        print(Style.RESET_ALL, end="")
        for file_from in islice(moves, self.args.nfiles):
            file_to = moves[file_from]
            # one character says "date and size only", because that pair can be a coincidence and
            # the user, not the program, is the one who knows whether they moved the file
            print(" from:", file_from)
            print(f" {'~' if self._inferred(file_from, file_to) else ' '} to:", file_to)
        if len(moves) > self.args.nfiles:
            print("  ...")

    def realize(self) -> None:
        """Do the transfers: move, then update, then add, then delete -- the order show() prints."""
        # shortcuts
        dir1 = self.args.dir1
        dir2 = self.args.dir2

        def fmt(msg: str, where: str, color: str, name: str, files: Twhat) -> str:
            out: str = color + msg + " "
            out += color + f"{len(files)} {_plural(len(files))} {where} "
            out += name + Style.RESET_ALL
            return out

        # a MOVE pass is dir1=From, dir2=To like every other mode: it reads the peer, renames the To
        msg = fmt(" moving", "in", Fore.CYAN, self.args.dir1name, self.movon1)
        self._try_rsync(Mode.MOV, msg, dir2, dir1, self.movon1, 1)
        msg = fmt(" moving", "in", Fore.CYAN, self.args.dir2name, self.movon2)
        self._try_rsync(Mode.MOV, msg, dir1, dir2, self.movon2, 2)
        #
        msg = fmt(" updating", "in", Fore.YELLOW, self.args.dir1name, self.updon1)
        self._try_rsync(Mode.UPD, msg, dir2, dir1, self.updon1, 0)
        msg = fmt(" updating", "in", Fore.YELLOW, self.args.dir2name, self.updon2)
        self._try_rsync(Mode.UPD, msg, dir1, dir2, self.updon2, 0)
        #
        msg = fmt(" adding", "to", Fore.GREEN, self.args.dir1name, self.addto1)
        self._try_rsync(Mode.ADD, msg, dir2, dir1, self.addto1, 0)
        msg = fmt(" adding", "to", Fore.GREEN, self.args.dir2name, self.addto2)
        self._try_rsync(Mode.ADD, msg, dir1, dir2, self.addto2, 0)
        #
        msg = fmt(" deleting", "from", Fore.RED, self.args.dir1name, self.delon1)
        self._try_rsync(Mode.DEL, msg, dir2, dir1, self.delon1, 0)
        msg = fmt(" deleting", "from", Fore.RED, self.args.dir2name, self.delon2)
        self._try_rsync(Mode.DEL, msg, dir1, dir2, self.delon2, 0)

    def _try_rsync(self, mode: Mode, msg: str, dir1: str, dir2: str, lst: Twhat, side: int) -> None:
        """One of Mode.ADD, Mode.UPD, Mode.DEL, Mode.MOV. dir1=From, dir2=To, lst=What."""
        # ``side`` names the tree a MOVE pass must rename in (0 = not a move, so nothing reachable
        # here can be reverted): only a move can be undone, and an undo needs the right side
        if len(lst) == 0:
            return
        if not self.args.stepinto:  # run without confirmations
            print(msg)
            self._execute_rsync(mode, dir1, dir2, lst)
        else:  # step into (=run with confirmations)
            while self._step_into_dirs(mode, msg, dir1, dir2, lst, side):
                pass  # repeat

    def _step_into_dirs(
        self, mode: Mode, msg: str, dir1: str, dir2: str, lst: Twhat, side: int
    ) -> bool:
        """One of Mode.ADD, Mode.UPD, Mode.DEL, Mode.MOV. dir1=From, dir2=To, lst=What."""

        def mods() -> str:
            return (
                "adding"
                if mode == Mode.ADD
                else "updating"
                if mode == Mode.UPD
                else "deleting"
                if mode == Mode.DEL
                else "moving"
            )

        def mdo() -> str:
            """Add->purge, Update->exchange, Delete->copy, Move->revert **and** exchange."""
            return (
                "purge,"
                if mode == Mode.ADD
                else "exchange,"
                if mode == Mode.UPD
                else "copy,"
                if mode == Mode.DEL
                else "revert,exchange,"
            )

        ttime = datetime.fromisoformat(self.args.newstarttime) - timedelta(0, 2)
        match dialog(msg + " ?", "yes,no," + mdo() + "info,step,quit"):
            case "y":  # just do it
                if self.args.verbose:
                    print(" ", mods(), "...")
                self._execute_rsync(mode, dir1, dir2, lst)
                return False
            case "n":  # ignore this pass execution, force second update passes
                if self.args.verbose:
                    print("  ignoring ...")
                return False
            case "p":  # purge = delete on source, instead of add/copy to target
                if self.args.verbose:
                    print("  deleting " + msg.split()[2] + Fore.RESET + " ...")
                self._execute_rsync(Mode.DEL, dir2, dir1, lst)
                return False
            case "e":  # exchange: of the two sides, take the other one
                if mode == Mode.MOV:  # a move's `e` is NOT that: it renames my own name back
                    if self.args.verbose:
                        print("  exchanging " + msg.split()[2] + Fore.RESET + " ...")
                    self._execute_rsync(Mode.MOV, dir2, dir1, self._exchange_moves(list(lst), side))
                    return False
                if self.args.verbose:
                    print("  swap updating " + msg.split()[2] + Fore.RESET + " ...")
                self._execute_rsync(Mode.UPD, dir2, dir1, lst)
                return False
            case "c":  # touch+copy instead delete
                if (self.args.touch) and (not isremote(dir2)):
                    self._local_touch(msg, lst, dir2, ttime)
                # copy
                if self.args.verbose:
                    print("  copying " + msg.split()[2] + Fore.RESET + " ...")
                self._execute_rsync(Mode.ADD, dir2, dir1, lst)
                return False
            case "i":  # show list and repeat
                for file in lst:
                    print(" ", file)
            case "s":  # step into, work with individual files
                self._step_into_files(mode, msg, dir1, dir2, lst, mdo(), ttime, side)
                # end of for loop
                return False
            case "r":  # revert: this was not a move -- hand both names back to the other passes
                if self.args.verbose:
                    print("  reverting ...")
                self._revert_moves(list(lst), side)
                return False  # the map is empty now, so do not be asked about it again
            case "q":
                if self.args.verbose:
                    print("  exiting ...")
                sys.exit()
        return True

    def _local_touch(self, msg: str, lst: Twhat, dir2: str, ttime: datetime) -> None:
        """."""
        if self.args.verbose:
            print("  local touch " + msg.split()[2] + Fore.RESET + " ...")
        for file in lst:
            fname = os.path.expanduser(dir2 + file)
            if self.args.dryrun:
                print("  os.utime(" + fname + ") at", ttime)
            else:
                tti = int(ttime.timestamp())
                try:
                    os.utime(fname, (tti, tti))
                except FileNotFoundError:
                    # the plan is lying about this one: the copy stays as it is, the run goes on
                    self._warn_untrusted([file], "name(s) not found to touch", dir2)

    def _step_into_files(
        self,
        mode: Mode,
        msg: str,
        dir1: str,
        dir2: str,
        lst: Twhat,
        mdo_s: str,
        ttime: datetime,
        side: int,
    ) -> None:
        """One of Mode.ADD, Mode.UPD, Mode.DEL, Mode.MOV. dir1=From, dir2=To, lst=What."""
        for file in sorted(lst):  # sorted: a MOVE pass deletes from lst while this loop runs
            if file not in lst:
                continue  # an earlier answer in this same loop already reverted it
            lst2: Twhat = t.cast("Twhat", {file: lst[file]})
            match dialog("  " + file + " ?", "yes,no," + mdo_s + "quit"):
                case "y":  # just do it for the file
                    self._execute_rsync(mode, dir1, dir2, lst2)
                case "n":  # ignore this file
                    pass
                case "r":  # revert this one pair: not a move, so it is delete+add instead
                    self._revert_moves([file], side)
                case "p":  # purge = local delete now
                    self._execute_rsync(Mode.DEL, dir2, dir1, lst2)
                case "e":  # exchange of the two sides -- but a move's `e` is its own answer
                    if mode == Mode.MOV:  # rename my new name back, copy nothing
                        self._execute_rsync(
                            Mode.MOV, dir2, dir1, self._exchange_moves([file], side)
                        )
                    else:
                        self._execute_rsync(Mode.UPD, dir2, dir1, lst2)
                case "c":  # touch+copy instead delete
                    if (self.args.touch) and (not isremote(dir2)):
                        self._local_touch(msg, lst2, dir2, ttime)
                    # copy
                    self._execute_rsync(Mode.ADD, dir2, dir1, lst2)
                case "q":
                    sys.exit()

    def _revert_moves(self, names: list[str], side: int) -> None:
        """Undo a move decision: every name goes back to the list the move pass took it out of."""
        out: Tmoves = self.movon1 if side == 1 else self.movon2
        old_list, new_list = (self.list1, self.list2) if side == 1 else (self.list2, self.list1)
        addto, delon = (self.addto1, self.delon1) if side == 1 else (self.addto2, self.delon2)
        delon_other = self.delon2 if side == 1 else self.delon1
        for file_from in names:
            if file_from not in out:
                continue  # an earlier answer in this same pass already reverted it
            file_to = out.pop(file_from)
            stamp_old, stamp_new = old_list[file_from], new_list[file_to]
            delon[file_from] = stamp_old
            (addto if stamp_new[0] >= self.args.oldstarttime else delon_other)[file_to] = stamp_new

    def _exchange_moves(self, names: list[str], side: int) -> Tmoves:
        """Answer `exchange`: just my new name goes back."""
        out: Tmoves = self.movon1 if side == 1 else self.movon2
        back: Tmoves = {}
        for file_from in names:
            if file_from not in out:
                continue  # an earlier answer in this same pass already dealt with it
            back[out.pop(file_from)] = file_from
        return back

    def _execute_moves(self, tree: str, lst: Twhat, peer: str = "") -> None:
        """Rename each file_into its new name inside tree: os.rename at home, rsync away from it."""
        pairs: Tmoves = {name: value for name, value in lst.items() if isinstance(value, str)}
        unnamed = [name for name, value in lst.items() if not isinstance(value, str)]
        self._warn_untrusted(unnamed, "name(s) listed for moving without a new name", tree)
        if isremote(tree):  # no rename on somebody else's disk: rsync copies, then rsync deletes
            self._execute_remote_moves(tree, pairs, peer)
            return
        missing: list[str] = []
        blocked: list[str] = []
        dirs_to_check: set[str] = set()
        for name, newname in pairs.items():
            old = os.path.expanduser(tree + name)
            new = os.path.expanduser(tree + newname)
            if not os.path.exists(old):
                missing.append(name)  # the plan is lying about this one
                continue
            if os.path.exists(new):
                # os.rename overwrites silently on POSIX, so the guard has to be ours
                blocked.append(f"{name}: {newname} already exists")
                continue
            if self.args.dryrun:
                print(f"  dryrun: {old} -> {new} (not done).")
                continue
            try:
                os.makedirs(os.path.dirname(new), exist_ok=True)
                os.rename(old, new)
            except OSError as why:  # no permission, EXDEV, a folder in the way
                blocked.append(f"{name} ({why})")
                continue
            dirs_to_check.add(os.path.dirname(old))  # the folder the file came from
        self._warn_untrusted(missing, "name(s) not found for moving", tree)
        self._warn_untrusted(blocked, "name(s) that could not be moved", tree)
        self._remove_empty_dirs(dirs_to_check, tree)  # emptied folders, or they linger forever

    def _execute_remote_moves(self, tree: str, lst: Tmoves, peer: str) -> None:
        """Copy every new name onto the remote tree, then delete every old name on it."""
        if not peer or isremote(peer):  # nothing local to copy the new bytes from
            print(f"error: no move transport for the remote tree {tree}")
            err_msg = f"remote move refused for {tree}"
            raise RuntimeError(err_msg)
        # sorted, so the --files-from file and the warnings below stay stable across runs
        pairs: Tmoves = dict(sorted(lst.items()))
        if not pairs:
            return
        # only the names reach rsync, in the --files-from file; the stamp is carried because Tfiles
        # asks for one, and (BEGIN_OF_TIME, -1) is this program's own word for "never read: unknown"
        unknown: Tstamp = (BEGIN_OF_TIME, -1)
        self._execute_rsync(Mode.ADD, peer, tree, dict.fromkeys(pairs.values(), unknown))
        if not self.args.dryrun:  # a dry run copies nothing, so there would be nothing to verify
            pairs = self._pairs_that_arrived(tree, pairs)
        if pairs:
            self._execute_rsync(Mode.DEL, peer, tree, dict.fromkeys(pairs, unknown))

    def _pairs_that_arrived(self, tree: str, pairs: Tmoves) -> Tmoves:
        """Ask the remote whether every new name is there, before the old name is destroyed."""
        arrived = self._files_list(tree)
        lost = [file_to for file_to in pairs.values() if file_to not in arrived]
        if lost:
            self._warn_untrusted(lost, "new name(s) that did not arrive, old names stay", tree)
        return {file_from: file_to for file_from, file_to in pairs.items() if file_to in arrived}

    def _remove_empty_dirs(self, dirs_to_check: set[str], root: str) -> None:
        # do not crawl up
        def remove_dir(dir_name: str) -> None:
            try:
                if os.path.isdir(dir_name) and not os.listdir(dir_name):
                    os.rmdir(dir_name)
            except OSError as e:
                print(f"Warning: Failed to remove {dir_name}: {e}")

        for dir_name in dirs_to_check:
            if _same_tree(dir_name, root):
                continue  # the synced folder itself is not ours to remove
            for sub_root, dirs, _ in os.walk(dir_name, topdown=False):
                for d in dirs:
                    remove_dir(os.path.join(sub_root, d))
            remove_dir(dir_name)

    def _warn_untrusted(self, names: list[str], why: str, where: str) -> None:
        """A plan that names a file which is not there must say so, not stay silent."""
        if not names:
            return
        print(
            Style.BRIGHT + Fore.WHITE,
            f" warning: {len(names)} {why} in {where}",
            Style.RESET_ALL,
            sep="",
        )
        for name in islice(names, self.args.nfiles):
            print("  " + name)
        if len(names) > self.args.nfiles:
            print("  ...")

    def _execute_rsync(self, mode: Mode, dir1: str, dir2: str, lst: Twhat) -> None:
        """Execute rsync."""
        if mode == Mode.MOV:  # a rename is not rsync's business: see _execute_moves()
            self._execute_moves(dir2, lst, dir1)  # dir2=the tree to rename, dir1=the peer
            return
        local_deletion = mode == Mode.DEL and not isremote(dir2)
        tempf = tempfile.mkstemp(prefix="sync")
        for fname in lst:
            fn = fname.removeprefix("* ")  # .replace(' ', r'\ ')
            os.write(tempf[0], (fn + "\n").encode("utf-8", "surrogateescape"))
        os.close(tempf[0])
        #
        options: list[str] = ["--quiet"] if not self.args.dryrun else ["--verbose", "--dry-run"]
        match mode:
            case Mode.ADD | Mode.UPD:  # add or update
                options += ["--recursive", "--links", "--times"]  # --links must stay
            case Mode.DEL:  # delete
                options.append("--delete-missing-args")
        options.append("--files-from=" + tempf[1])
        if self.args.pwdfile != "" and (isremote(dir1) or isremote(dir2)):
            options.append("--password-file=" + self.args.pwdfile)
        #
        # a list, never a shell string: the folder names are data and may hold spaces, ; or $(..)
        cmd: list[str] = ["rsync", *options, _local_path(dir1), _local_path(dir2)]
        if self.args.dryrun:  # deliberately list all files from tmp file
            print(" ", "tmp file =", tempf[1])
            for fname in lst:
                print("   ", fname)
            print(" ", "delete locally" if local_deletion else _cmd_line(cmd))
        # execution
        success = False
        if local_deletion:
            dirs_to_check = set()
            # remove files in 'dir2 + lst'
            missing: list[str] = []
            stillthere: list[str] = []
            for relative_dir_name in lst:
                dname: str = os.path.expanduser(dir2 + relative_dir_name)
                if not os.path.exists(dname):
                    missing.append(relative_dir_name)  # the plan is lying about this one
                    continue
                if self.args.dryrun:
                    print(f"  dryrun: {dname} deletion (not done).")
                else:
                    os.remove(dname)
                    if os.path.exists(dname):
                        stillthere.append(relative_dir_name)
                dirs_to_check.add(os.path.dirname(dname))  # one level up
            self._warn_untrusted(missing, "name(s) not found for deletion", dir2)
            self._warn_untrusted(stillthere, "name(s) still present after deletion", dir2)
            # remove empty folders, but never the synced folder itself
            self._remove_empty_dirs(dirs_to_check, dir2)
            success = True
        else:
            # remote command, use rsync
            result = subprocess.run(cmd, check=False, text=True, capture_output=True)
            success = result.returncode in (0, 24)
        #
        if success:
            if self.args.dryrun:
                print("done." if local_deletion else result.stdout)
            os.remove(tempf[1])
        else:
            print("error." if local_deletion else result.stderr, end="")
            self.args.transfer_failed = True  # the plan promised bytes it did not deliver
            if dialog("=delete tmp file?", "yes,no") == "y":
                os.remove(tempf[1])
            err_msg = f"{_cmd_line(cmd)} raised error {1 if local_deletion else result.returncode}"
            raise RuntimeError(err_msg)


def _iscolors() -> bool:
    """Must be before make_parser()."""
    for arg in sys.argv:
        match arg:
            case "-c" | "--nocolors":
                return False
    return True


def _diff(tmd: timedelta) -> str:
    """A duration for the frame, unit named: '=ready 0.108s', '=done 1:02:03.500s'."""
    out = str(tmd)[:-3]
    for zeros in ("0:00:0", "0:00:", "0:0", "0:"):  # longest first: the first match wins
        if out.startswith(zeros):
            return out[len(zeros) :] + "s"
    return out + "s"


def _plural(count: int) -> str:
    """The noun for a count the user reads: 1 file, 2 files."""
    return "file" if count == 1 else "files"


def _save_state(args: Arguments, plan: Plan) -> None:
    print(" saving inventories..")
    plan.save_inventory("dir1", args.dir1)
    plan.save_inventory("dir2", args.dir2)
    # now we can safely change the startime
    args.finalize_rcfile()


def _print_done(args: Arguments) -> None:
    print(f"=done {_diff(datetime.now() - args.startworktime)}")


def main() -> None:  # too complex
    """."""
    if sys.version_info < MIN_PYTHON:
        print("error: sync.py " + VERSION + " runs only on Python " + python_floor() + " or above,")
        print("       this is python " + sys.version.split()[0] + " -- please use a newer one.")
        sys.exit(1)
    if _iscolors():
        colors_initialize()
    args = Arguments(make_parser())
    if args.version:
        print(f"={versions()}")
        sys.exit()
    print(f"{versions()}")
    args.read_rcfile()
    args.update_rcfile()
    print(f"=plan[{args.section}]")
    plan = Plan(args)
    try:
        plan.prepare()
    except InventoryError as err:  # a memory line nobody wrote: name it, no traceback for the user
        print("error:", err)
        sys.exit(7)
    plan.show()
    total_files = (
        len(plan.movon1)
        + len(plan.movon2)
        + len(plan.addto1)
        + len(plan.addto2)
        + len(plan.updon1)
        + len(plan.updon2)
        + len(plan.delon1)
        + len(plan.delon2)
    )
    msg = Style.BRIGHT + "=dry run" + Style.NORMAL + "\n" if args.dryrun else ""
    msg += f"=ready {_diff(datetime.now() - args.startworktime)}, {total_files!s} {_plural(total_files)}"
    if total_files == 0:
        if args.dryrun:
            print(msg)
            _print_done(args)
            sys.exit()
        # an idle run says done and leaves; only a run with no memory is asked, -u answers for it
        print(msg)
        no_memory = not plan.inventory1 and not plan.inventory2
        if args.updateinventory or (
            no_memory and dialog(" first run: update inventory?", "yes,no") == "y"
        ):
            args.startworktime = datetime.now()
            _save_state(args, plan)
            _print_done(args)
        else:
            print("done")  # nothing to do, no need to show working time
        sys.exit()
    else:
        match dialog(msg, "run,step,quit"):
            case "q":
                sys.exit()
            case "r":
                args.stepinto = False  # run
            case "s":
                args.stepinto = True  # step by step
    args.startworktime = datetime.now()
    try:
        plan.realize()
    except RuntimeError as err:  # a pass that failed says why in one line, not in a traceback
        print("error:", err)
        sys.exit(9)
    if not args.dryrun and not args.transfer_failed:
        # a run that failed to transfer leaves the memory and the start time untouched, so the next
        # run still sees the files it never delivered as new and copies them instead of deleting
        _save_state(args, plan)
    _print_done(args)


if __name__ == "__main__":
    main()
