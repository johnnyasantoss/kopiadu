# kopiadu

ncdu-like terminal browser for the local disk, built to keep kopia
backups clean. It shows two size columns per entry: the backup size (what
the backup would actually add, with `.kopiaignore` rules applied) and the
local on-disk size, and writes the cleanup actions directly to the disk, so
the next snapshot skips them.

## Usage

```sh
python3 app.py                     # start at $HOME
python3 app.py ~/projects          # start at a path
python3 app.py --exclude-caches ~/projects   # start with caches excluded
```

Requires Python 3.9+ (stdlib `curses` only, no dependencies).

## Keys

The first column (`ty`) is the entry type: `d` directory, `cd` cache
directory (contains `CACHEDIR.TAG`), `f` file. Cache directory names and
entries already covered by a `.kopiaignore` (in the current directory or any
ancestor, matched like gitignore) are shown in a faint color; the totals line
counts them (`N ignored`). The `scan` column shows `>` on the entry currently
being scanned and `…` on entries still waiting.

The `backup` column shows the bytes the backup would add from that subtree:
ignored entries and everything inside them count as `0 B`, and the bar and
the `pct` column follow the backup size. When you enter a directory that is
itself ignored, every entry shows `0 B` / `0.0%`. The `disk` column shows the
local on-disk size of the entry; `a` toggles it between the apparent bytes
(`st_size`) and the allocated blocks (`st_blocks`). `F2` also drops the
cached bytes from the backup column.

| Key | Action |
|---|---|
| `j` / `k` / arrows | move cursor |
| `Enter` / `l` | enter directory |
| `h` / `Left` / `Backspace` | go to parent, cursor lands on the directory you came from |
| `i` | toggle the selected path in the nearest existing `.kopiaignore` (walks up, bounded by home); first press adds it, second press comments it out with `#`, third press re-enables it |
| `I` | same, but in the `.kopiaignore` of the directory currently shown; new files are created with `# kopiadu` as the first line |
| `e` | toggle the selected entry's extension (`*<ext>`) in the nearest existing `.kopiaignore`; same add/comment/enable flow as `i` |
| `E` | same, but in the `.kopiaignore` of the directory currently shown |
| `b` | open a shell in the current directory; the screen is restored and the scan refreshes when the shell exits |
| `c` | write `CACHEDIR.TAG` in the selected directory (directories only) |
| `F1` | show the key reference |
| `F2` | exclude cache dirs from the total (toggle); `--exclude-caches` starts with it on |
| `a` | toggle the disk column between apparent and allocated size |
| `n` | create an empty `.kopiaignore` in the current directory (with the `# kopiadu` header); pressing `I` afterwards toggles patterns into it |
| `y` | copy the selected path to the clipboard (macOS `pbcopy`) |
| `d` | delete the selected path in the background (press `y` to confirm); the screen stays responsive and the directory rescans when the delete finishes |
| `r` | rescan the current directory |
| `q` | quit |

## Patterns

Ignore patterns are written relative to the ignore file's own directory, so
selecting `~/projects/example-app/crates/subcrate/tmp-db` and
pressing `i` (with `~/.kopiaignore` being the nearest) toggles:

```
projects/example-app/crates/subcrate/tmp-db/
```

Pressing `i` again on the same path comments that line out with `#` (kopia
ignores it, so the dir is backed up again); a third press uncomments it.
If the entry is already covered by an existing pattern in the file (for
example a `*.log` line matching the selected `foo.log`), the app does not
write a redundant line and reports it as already ignored.
`CACHEDIR.TAG` follows the XDG convention: its first line is the standard
signature (the tag file is never overwritten if it already exists), which
is why the `# kopiadu` header is only added to newly created `.kopiaignore`
files. The tag marks the directory as a cache so backup tools (and
`du`/`rsync`) can skip its contents.

## Scanning

The listing is visible immediately, and children are scanned depth-first in
a background thread: each entry's size is computed in place, so you can
navigate into a directory while its scan is still running. The `>` marker
shows the entry currently being scanned, `…` marks entries still waiting, and
the header shows the current sub-path and a `done/total` count. The walk
also applies `.kopiaignore` files as it descends, so the backup column is
computed per subtree and never double-counts nested cache bytes. Sizes are
cached per directory, and the parent view is restored instantly when you go
back. Symlinks and unreadable paths are skipped, matching what kopia would do.
