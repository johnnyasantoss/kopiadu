# Repository Guidelines

## Project Overview
kopiadu is an ncdu-like curses TUI that inspects the local disk to keep kopia backups clean. Per entry it shows the backup size (bytes kopia would add after `.kopiaignore` rules) next to the on-disk size, and performs cleanup directly on disk: toggling `.kopiaignore` patterns, marking cache dirs with `CACHEDIR.TAG`, deleting paths.

## Architecture & Data Flow
Single-file app (`app.py`, ~970 lines, no package). The `App` class owns everything: ignore engine, background scanning, actions, rendering, key dispatch.

- `_scan()`: `os.scandir` lists children instantly; `ignore_rules()` collects `.kopiaignore` files from the directory up to `$HOME`; entries fully scanned with unchanged mtime and ignored flag are reused as the same objects, the rest are queued; one daemon thread `_scan_worker` starts.
- `_scan_worker` walks each pending child depth-first; `_walk()` is an iterative post-order stack that accumulates per-directory metrics (`total_a/total_d`, `cache_a/cache_d`, `bk`, `bk_c`) while live partial sizes land on the `Entry`. `.kopiaignore` files found during descent are appended to the rules, so the backup column counts subtree bytes once.
- Stale workers cancel themselves on a monotonic `_scan_version`: every loop checks `version != self._scan_version` and returns. Finished scans cache per path in `self._cache`, so revisits render instantly.
- `run()` loop: `_tick()` drains finished background deletes (`_delete_worker` thread → `_delete_result`), then `draw()`, then `handle_key(stdscr.getch())`. `stdscr.timeout(100)` (set in `main()`) makes `getch()` return -1 on idle, so the UI refreshes while the scan thread mutates shared `Entry` objects. No locks: the thread only writes fields the draw reads.
- Two metrics live per entry (`size_a` = `st_size`, `size_d` = `st_blocks * 512`); `mode` selects which one displays, and `a` (`_toggle_mode`) re-applies across all cached views and re-sorts. The backup column, bar, and `pct` derive from `bk`; ignored entries render `0 B` / `0.0%` dimmed, and `F2` subtracts each entry's cache bytes (`bk_c`).

## Key Directories
Flat repo, no subdirectories:
- `app.py`: entire application (module-level ignore functions, `Entry`, `App`, `main()`).
- `test.py`: headless test harness (fake stdscr, drives real keys against temp trees).
- `README.md`: user-facing docs; keep it generic (public repo).
- `.kopiaignore` / `.gitignore`: this repo's own hygiene (`__pycache__/`).

## Development Commands
```sh
python3 app.py                      # start at $HOME
python3 app.py ~/projects           # start at a path
python3 app.py --exclude-caches ~/projects
python3 test.py                     # all checks; prints "all checks passed"
```
No build, no lint config, no dependency install.

## Code Conventions & Common Patterns
- Naming: module-level helpers are bare functions (`ignore_rules`, `pattern_matches`, `is_ignored`, `human`); `App` internals use `_prefix`; every key action is a public `action_*` method dispatched from `handle_key` via `ord("i")` / `curses.KEY_F1`.
- Never raise into the TUI: actions set `self.status` and return. This includes "nothing selected", missing ignore files, and write failures.
- Every filesystem write must catch `OSError` and surface `exc.strerror` in the status. Files under the user's home are not guaranteed writable: some tool-managed `.kopiaignore` files are root-owned, and rewrite raises `EACCES`. `append_ignore` returns `"denied"` in that case; `apply_ignore` skips the refresh.
- Background work is one daemon thread plus a version/flag, drained on the main loop (`_scan_version`, `_delete_result` + `_tick`). Do not block `handle_key` except `action_shell`, which suspends the TUI with `curses.endwin()` / `subprocess.run([shell])` / `_scan(force=True)`.
- Ignore toggling (`i`/`I`/`e`/`E`) is a three-state cycle implemented in `append_ignore`: absent → add, active → comment (`#pattern`), commented → uncomment. It never writes a redundant line when an existing pattern already covers the entry (`pattern_matches` against each line), and a pattern containing `*?[` is never treated as redundant.
- `Entry` uses `__slots__`; entry state is a `"pending" | "active" | "done"` string used by the `scan` column markers (`>`, `…`).
- Sorting is always backup-descending (`key=lambda x: -x.bk`); navigation keeps the cursor on the entry you came from via `_pending_select` + `_apply_pending`.
- Comments explain invariants and platform quirks only (e.g. why cache bytes must not double-subtract inside ignored subtrees), never narration of code.

## Important Files
- `app.py`: entry point (`python3 app.py`), all logic. Key constants at top: `IGNORE_FILE = ".kopiaignore"`, `CACHE_TAG`, `CACHE_TAG_CONTENT` (fixed XDG signature; existing tag files are never overwritten).
- `test.py`: run before and after any `app.py` change; numbered sections mirror README keys.
- `README.md`: the key table is the behavior contract; update it together with key changes.

## Runtime/Tooling Preferences
- Python 3.9+, stdlib only (`curses`, `fnmatch`, `os`, `shutil`, `subprocess`, `threading`). Add no dependencies.
- macOS target: clipboard is `pbcopy`, `st_blocks * 512` matches BSD `du -sk` units.
- No virtualenv or package manager involved; run with `python3`.

## Testing & QA
- Framework: `test.py` only, no pytest. `python3 test.py` builds a `tempfile.mkdtemp` tree, runs numbered `assert`s, prints `all checks passed`; it asserts both filesystem effects (`.kopiaignore` contents byte-for-byte) and rendered rows via `FakeScr.lines` (status bar is row 38, use `scr.last_status()`).
- Drain before asserting, always with the helpers: `wait_scan(a)` / `wait_delete(a, ...)` after each key (`make_app` already does it per key). Background-thread effects are nondeterministic until drained; `FakeScr.getch()` returns -1, so only `handle_key` drives state.
- Tests must never touch real home files (`~/.kopiaignore` or anything under `~/repos`).
- Behavior changes get a numbered section in `test.py`; `r` reuse keeps object identity, `a` keeps the cursor, ignored subtree totals must not double-count cache.

## Git
- Auto-commit after a batch of changes without asking.
- Format: `<type>[(<area>)]: <≤50 char what>` header; body = one paragraph of why, not what; trailer `Assisted-By: <model>@<harness>`.
- Verify with `git log -1` before saying done (a missing trailer needs an amend).
