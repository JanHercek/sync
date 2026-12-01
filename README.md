# sync.py — two live trees, one memory

`sync.py` keeps two trees equal — two folders, or a folder and an rsync server — and **remembers**
what each tree held. That memory, not a guess from what is on disk right now, is what tells "you
deleted this" apart from "the other side has something new". Both sides are live: this is not a
mirror, and a deletion travels both ways.

A rename is a **move**, not a deletion plus an addition, when the memory of both sides still holds the
old name at the same date and size. That is the reason the program exists.

Written for one gap: bidirectional sync with move detection, at rsync speed, the same program on every
machine I use — Linux, Android under Termux, Windows — needing nothing but `python3`, `rsync` and a
terminal. Unison is not granular enough for this; the good sync programs are not the same program on
all my machines, and some are paid.

One file, no install, no account, free.

## Needs

`python3` 3.10 or above (below the floor the program says so and leaves), `rsync` on `PATH`. Color
comes from `colorama` when it is installed — on a pipe too, so pass `-c` when output goes into a file.
Copy `sync.py` anywhere.

```console
$ ./sync.py -V
=sync.py:8.3.1 python:3.14.4 rsync:3.4.1pv32
```

## Quick start

`-h` prints every flag with a line each, plus examples and the keys at the prompts. This file is the
same, in prose, with what each flag costs.

```console
$ ./sync.py -s myp ~/project/ ~/nas/project/
sync.py:8.3.1 python:3.14.4 rsync:3.4.1pv32
=plan[myp]
=ready 0.101s, 0 files
 first run: update inventory? (yes,no)  saving inventories..
=done 0.097s
```

A pair that already agrees owes nothing, and a section that has never been remembered is asked first:
the memory is what makes a later rename a move rather than a delete plus an add, and this is the run
that can get one. Answer `y` and both sides are remembered, `n` and nothing is written at all; `-u`
answers on the command line, without a question. Once the memory exists the question never comes
again — an idle run prints `=ready … , 0 files`, says `done` and leaves, waiting on no keyboard, which
is what makes it the way to ask "are we in sync?". Later, the section name is enough:

```console
$ ./sync.py -s myp
sync.py:8.3.1 python:3.14.4 rsync:3.4.1pv32
=plan[myp]
=ready 0.107s, 0 files
done
```

`-d` plans and changes nothing. Read the plan before you answer `run`; `-d` costs one listing of both
trees, and the only undos inside a run are on a move.

## How a plan is made

Two listings (each one `rsync --recursive`), the two remembered snapshots of the same trees, and the
`starttime` of the last run that did work. From those:

| pass | a file is there when |
|---|---|
| `move` | one side's memory still holds its old name at the same date **and** size |
| `update` | it is on both sides and the source is newer; changed on both since the last sync, it is marked `*` and never resolved by guessing |
| `add` | it is on one side only and newer than the last sync — or the other side's memory never held it, which makes it new here rather than a deletion to obey |
| `delete` | it is on one side only and older than the last sync, and the other side's memory agrees it used to be there |

`show()` prints the plan in the order `realize()` performs it: **move, update, add, delete** — a copy
lands before anything is deleted. Inside every block the names are byte-sorted once, when the plan is
made, so the plan you read, the plan `step` asks you about and the `--files-from` list `rsync` copies
from are one list in one order — whatever order the two listings arrived in, and whatever the locale
says about `Z` and `a`. The run frame is `=plan` … `=ready` … `=done`, which is what a script
around it greps; the seconds on `=ready` are the plan -- two listings and a comparison with the memories -- and
the seconds on `=done` are the work. A run that did no work greps differently: it has no working time to report, so after
`=ready … , 0 files` it prints a bare `done` and leaves.

## Moves

```console
$ ./sync.py -d -s myp
sync.py:8.3.1 python:3.14.4 rsync:3.4.1pv32
=plan[myp]
 move 1 file in ~/project/
 from: docs/note.txt
   to: docs/renamed.txt
 update 1 file in ~/project/
  * edit.txt
 update 1 file in ~/nas/project/
  keep.txt
 add 1 file to ~/nas/project/
  fresh.txt
 delete 1 file from ~/project/
  docs/gone.txt
=dry run
=ready 0.108s, 5 files (run,step,quit)
```

The same run on a terminal, in the colors `colorama` gives it (`-c` prints none): the two updates are
yellow, the add green, the delete red, the move cyan, and the `*` on `edit.txt` is the one the program
cannot decide alone. Both the picture and the block above come out of one run of
`python3 docs/make-samples.py`.

![The plan above on a dark terminal: a move, two updates, an add, a delete, then the prompt](docs/plan.svg)

(The folders print as the rcfile holds them, `~/project/` and `~/nas/project/`; what is worth reading
here is the plan itself, not the path text.)

Three shapes are recognized: a **folder** renamed, a plain `mv old new` witnessed by both memories,
and a file renamed inside its own folder, where the size is the evidence. A rename that changed the
folder *and* the file name rests on date and size alone, and prints its new name with a `~` in the
marker column, ahead of the `to:` — that pair could be a coincidence, and you are the one who knows.

Where the name cannot tell two candidates apart, the path *below* it can. After `mv orig orig2`,
`orig/sub1/file.txt` and `orig/sub2/file.txt` are twins in every column a listing prints, and what
separates them is that both answer to one `orig/ → orig2/`; two names agreeing on that rewrite is the
witness. One name with a rival still in the way is a coin toss, and a coin toss is refused: the pair
stays a delete plus an add, which is what the answers at the prompt are for.

Two answers belong to a move alone: `revert` says it was never a move, and hands both names back to
delete plus add; `exchange` says the plan chose the wrong tree, and renames your own new name back,
copying nothing. On a remote tree a move is exactly two `rsync` calls — copy the new name, **check it
arrived**, then delete the old one — because there is no renaming on somebody else's disk, and a copy
that delivered nothing must not leave the old name deleted. Two remote trees are refused: nothing
local holds the bytes to copy.

## What you answer

| where | answers |
|---|---|
| at the plan | `run` · `step` file by file · `quit` |
| at the first run of a section | `yes` remember both sides · `no` write nothing — and `-u` answers either way, from the command line |
| at a pass | `yes` · `no` · `info` list the names · `step` · `quit`, plus the pass's own: `purge` (add), `exchange` (update), `copy` (delete), `revert` **and** `exchange` (move) |
| at a file | `yes` · `no` · `quit`, plus the same pass answers |

An answer is read without case: `Run` is `run`. `copy` on a deletion copies the file back instead of
deleting it, and stamps it now so it stops looking like a deletion (`-t` stops the stamping). No answer
arriving at all — cron, a closed pipe, Ctrl-D — leaves with code 11 and a word about stdin, before
anything is written.

## What it keeps

| file | what lives there |
|---|---|
| `~/.syncpy.cfg` (`-r` name, `-s` section) | one `[section]` per project: `dir1`, `dir2`, `pwdfile`, `invfile`, `starttime`. Written after a run that did work, which is why later runs need only `-s name`. |
| `~/.syncpy.lst` (`-i`) | the memory: one section per side (`<section>.dir1`, `<section>.dir2`), one `mtime size = name` line per file, each opened by a `# dir = <tree>` line naming the tree it describes, by where it leads rather than by how it was typed: `~/asset/` and `/home/you/asset/` are one tree. |

A section whose `# dir =` claim names some *other* tree is believed as **nothing**, and said aloud
(bold white, one space, like every warning): memory of somebody else's files must not become a
delete. Anything in those files the program did not write — another project's section, a comment, a
banner from before there were sections — is copied through a save untouched. A save is `mkstemp`
plus `os.replace`, so a crash leaves the previous memory intact and its own temp file behind.

## Flags

`-d` plan only · `-u` remember both sides without being asked, on an idle run as on one that worked ·
`-v` also name the inventory it read · `-s NAME` project section · `-r FILE` /
`-i FILE` rcfile and memory (a single space resets a saved name to its default) · `-p FILE` rsync
password file · `-n N` cap how many names are listed · `-t` stop stamping a file copied instead of
deleted · `-c` no colors · `-V` versions.

## Sharp edges

- **A refused coincidence deletes both names.** A rename is refused when its `(date, size)` fingerprint
  is carried by more than the two names involved — `cp -a`, `unzip` and `rsync -a` all hand a batch of
  files the same second, so this happens. Refusing is right; the consequence is what it is:

  ```console
  $ ./sync.py -d -s myp
  sync.py:8.3.1 python:3.14.4 rsync:3.4.1pv32
  =plan[myp]
   delete 1 file from ~/project/
    docs/note.txt
   delete 1 file from ~/nas/project/
    docs/renamed.txt
  =dry run
  =ready 0.109s, 2 files (run,step,quit)
  ```

  Both halves of the rename are queued for deletion, and `run` deletes them. `-d` first, or `step` and
  answer `copy` to the names you want to keep.
- **Symlinks, fifos, sockets and devices are not synced**, and each one is reported at listing time.
  A name `rsync` could not print (some byte in it) is dropped and reported too: a plan that cannot name
  a file must not act on one.
- **The first run never deletes.** A new section starts at `starttime = 0001-01-01`, so nothing is old
  enough to be a deletion; the first run only copies. That is also why the first run of a section is
  asked whether to remember both trees, and why a plain `n` there — or a check run that never got a
  memory — leaves the next `mv` a delete plus an add. Answer `y`, or run with `-u`, once.
- **Conflicts are shown, not resolved.** A file both sides changed carries `* ` and is taken from
  whichever side is newer; `exchange` at that pass takes the other side instead.
- `rsync` exit 24 (a file vanished during the transfer) counts as success; a `--files-from` temp file
  survives a failed pass so you can read it, and the program asks before deleting it.
- **No warranty.** This program deletes real files on both sides. (c) 2022-2026 Jan Hercek.

## Speed

The transfer is `rsync`'s, always has been; the program only lists the two trees, compares them with
the two memories, and hands `rsync` a `--files-from` list per pass -- as one argv, never a string for
a shell, so a folder called `My Docs` is one name and a name holding `$(..)` is only a name.
Measured on one host (CPython 3.14.4, `rsync 3.4.1`), 3 004 files and 112 MB including four 25 MB
files: first real run
`=done 1.137s`, the same run again `=ready 0.222s, 0 files`. One machine, one run, not a benchmark —
`--files-from` means the plan is two listings, so the daily case is the cost of listing twice.

## Tests and lint

```console
$ python3 -B -m unittest discover -s tests -t .
Ran 309 tests in 72.421s

OK
$ ruff check .
All checks passed!
```

`tests/` is stdlib `unittest` only, run from the project root. Fixtures are built under `./tmp/` and
removed in `tearDown`, `HOME` and the inventory are pinned inside the case directory, and the local
transfers use real `rsync`. The remote transport is pinned by capturing the command lines
`subprocess.run` would have executed: no test puts a packet on a wire. Many of the tests are mutants —
a rule is deleted from a copy of `sync.py` and the matching test must go red, so a green suite means
the checks can fail and not merely that they did not. `ruff.toml` keeps two things: `line-length = 100`
and the `E4,E7,E9,F` checks.

## License

**AGPL-3.0-or-later.** The canonical text is in `LICENSE`; every Python file carries
`SPDX-License-Identifier: AGPL-3.0-or-later`. The network clause is the reason for the choice: a
modified `sync.py` offered as a service is still offered to the people who use it.

## The files

| path | what it is |
|---|---|
| `sync.py` | the whole program in one file. For daily usage you need nothing else in this repository |
| `LICENSE` | AGPL-3.0, the canonical text |
| `tests/` | `support.py` (fixtures, runner, mutant helper) and `test_plan`, `test_guards`, `test_safety`, `test_step`, `test_rcfile`, `test_inventory`, `test_moves`, `test_transport` |
| `docs/` | `make-samples.py` writes `plan.svg`, the picture above, by running the program on a throwaway pair of trees |
| `ruff.toml` | the two lint settings above |
| `tmp/` | the suite's scratch — `tmp/case-*`, created and removed by the tests; not in the repository, and `sync.py` never writes there |
