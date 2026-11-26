#!/usr/bin/env python3
"""kopiadu: ncdu-like disk browser to keep kopia backups clean.

Navigates the local home tree, shows sizes per entry, and lets you:
  - add the selected path to the nearest existing .kopiaignore
  - create/append a .kopiaignore in the current directory
  - mark a directory as a cache (CACHEDIR.TAG)
  - delete the selected path, copy it to the clipboard, refresh the view

Keys:
  up/down/j/k    move cursor
  Enter/Right    enter directory
  h/Left/Backspace  go to parent
  i              toggle selection in nearest existing .kopiaignore
  I              toggle selection in .kopiaignore of the current directory
  e              toggle selection's extension in nearest .kopiaignore
  E              toggle selection's extension in .kopiaignore of the current directory
  b              open a shell in the current directory; refresh after exit
  c              write CACHEDIR.TAG in selected directory (dirs only)
  y              copy selected path to clipboard
  d              delete selected path (needs confirm)
  r              rescan current directory
  F1             show this help
  F2             exclude cache dirs from total (toggle)
  q              quit

Usage: python3 app.py [--exclude-caches] [path]
"""
import curses
import fnmatch
import os
import shutil
import subprocess
import threading

IGNORE_FILE = ".kopiaignore"
CACHE_TAG = "CACHEDIR.TAG"
CACHE_TAG_CONTENT = "Signature: 8a477f597d28d172789f06886806bcfd\n"


def ignore_rules(path):
    """Collect .kopiaignore files from path and its ancestors, up to home.

    Returns a list of (base_dir, patterns); each rule applies to paths
    relative to the file's directory.
    """
    home = os.path.expanduser("~")
    rules = []
    cur = path
    while True:
        f = os.path.join(cur, IGNORE_FILE)
        if os.path.isfile(f):
            try:
                with open(f) as fh:
                    pats = [ln.strip() for ln in fh if ln.strip() and not ln.startswith("#")]
            except OSError:
                pats = []
            if pats:
                rules.append((cur, pats))
        if cur == home or cur == "/" or os.path.dirname(cur) == cur:
            break
        cur = os.path.dirname(cur)
    return rules


def pattern_matches(pat, e, rel):
    """gitignore-style: one pattern against one entry, rel = path to base."""
    if pat.startswith("/"):
        return False
    if pat.endswith("/"):
        if not e.is_dir:
            return False
        pat = pat.rstrip("/")
    if pat.startswith("**/"):
        pat = pat[3:]
    if "/" not in pat:
        return fnmatch.fnmatch(e.name, pat)
    return fnmatch.fnmatch(rel, pat) or rel.endswith("/" + pat)


def is_ignored(e, rules):
    """Whether the entry is covered by any of the collected ignore rules."""
    for base, pats in rules:
        try:
            rel = os.path.relpath(e.path, base)
        except ValueError:
            continue
        for pat in pats:
            if pattern_matches(pat, e, rel):
                return True
    return False


class Entry:
    __slots__ = ("name", "path", "size", "cache", "is_dir", "is_cache", "state", "ignored")

    def __init__(self, name, path, size, is_dir, state="pending", is_cache=False):
        self.name = name
        self.path = path
        self.size = size
        self.cache = 0
        self.is_dir = is_dir
        self.is_cache = is_cache
        self.state = state
        self.ignored = False


def human(n):
    if n < 1024:
        return f"{n} B"
    for unit in ("KiB", "MiB", "GiB", "TiB", "PiB"):
        n /= 1024.0
        if n < 1024:
            return f"{n:.1f} {unit}"
    return f"{n:.1f} PiB"


class App:
    def __init__(self, stdscr, start, exclude_caches=False):
        self.stdscr = stdscr
        self.path = os.path.abspath(start)
        self.exclude_caches = exclude_caches
        self._dim = curses.A_DIM
        try:
            curses.start_color()
            curses.use_default_colors()
            curses.init_pair(2, 8, -1)
            self._dim = curses.color_pair(2)
        except curses.error:
            pass
        self.entries = []
        self.cursor = 0
        self.top = 0
        self.status = ""
        self.scanning = False
        self._confirm = None
        self._pending_select = None
        self._help = False
        self._active = None
        self._active_sub = None
        self._pending = 0
        self.quit = False
        self._cache = {}
        self._scan_version = 0

    # --- scanning ---

    def _scan(self, force=False):
        self.scanning = True
        self._scan_version += 1
        version = self._scan_version
        path = self.path
        if not force and path in self._cache:
            self.entries = self._cache[path]
            self.scanning = False
            self._active = None
            self._active_sub = None
            self._pending = 0
            self._apply_pending()
            return
        # Children are listed instantly; the worker fills sizes in as it goes.
        try:
            with os.scandir(path) as it:
                children = list(it)
        except OSError:
            children = []
        self.entries = []
        rules = ignore_rules(path)
        for c in children:
            try:
                if c.is_dir(follow_symlinks=False):
                    ent = Entry(c.name, c.path, 0, True)
                    ent.is_cache = os.path.exists(os.path.join(c.path, CACHE_TAG))
                    ent.ignored = is_ignored(ent, rules)
                    self.entries.append(ent)
                elif c.is_file(follow_symlinks=False):
                    ent = Entry(c.name, c.path, 0, False)
                    ent.ignored = is_ignored(ent, rules)
                    self.entries.append(ent)
            except OSError:
                continue
        self._pending = len(self.entries)
        self._active = self.entries[0] if self.entries else None
        self._active_sub = None
        self.cursor = 0
        self.top = 0
        threading.Thread(
            target=self._scan_worker,
            args=(path, version, list(self.entries)),
            daemon=True,
        ).start()

    def _scan_worker(self, path, version, entries):
        # Depth-first: each child's subtree is fully walked before the next
        # sibling; sizes are partial until the walk completes. Each entry
        # records its cache bytes (subtree dirs tagged with CACHEDIR.TAG) so
        # F2 can exclude them from displayed sizes and the total.
        for e in entries:
            if version != self._scan_version:
                return
            self._active = e
            e.state = "active"
            self._active_sub = e.path
            if e.is_dir:
                sizes = self._walk(e.path, version, e)
                if sizes is None:
                    return
                e.size, e.cache = sizes
            else:
                try:
                    e.size = os.stat(e.path).st_size
                except OSError:
                    e.size = 0
            e.state = "done"
            self._pending -= 1
        self._active = None
        self._active_sub = None
        if version != self._scan_version:
            return
        entries.sort(key=lambda x: -x.size)
        self._cache[path] = entries
        self.entries = entries
        self.cursor = min(self.cursor, max(0, len(entries) - 1))
        self.scanning = False
        self._apply_pending()

    def _walk(self, path, version, entry):
        # Iterative post-order walk: each node accumulates its own file
        # bytes and child totals; a tagged directory's whole subtree is
        # counted as cache. Returns (total, cache) for the subtree.
        root = {"total": 0, "cache": 0, "children": None, "is_cache": False}
        stack = [(path, root, None)]
        while stack:
            if version != self._scan_version:
                return None
            d, meta, parent = stack[-1]
            if meta["children"] is None:
                try:
                    it = os.scandir(d)
                except OSError:
                    it = None
                children = {}
                is_cache = False
                if it is not None:
                    with it:
                        for c in it:
                            if version != self._scan_version:
                                return None
                            try:
                                if c.is_dir(follow_symlinks=False):
                                    children[c.path] = {
                                        "total": 0,
                                        "cache": 0,
                                        "children": None,
                                        "is_cache": False,
                                    }
                                elif c.is_file(follow_symlinks=False):
                                    meta["total"] += c.stat(
                                        follow_symlinks=False
                                    ).st_size
                                    if c.name == CACHE_TAG:
                                        is_cache = True
                            except OSError:
                                continue
                entry.size = meta["total"]
                meta["children"] = children
                meta["is_cache"] = is_cache
                for p, child in children.items():
                    stack.append((p, child, meta))
            else:
                stack.pop()
                if parent is not None:
                    parent["total"] += meta["total"]
                    if meta["is_cache"]:
                        parent["cache"] += meta["total"]
                    else:
                        parent["cache"] += meta["cache"]
                else:
                    if meta["is_cache"]:
                        root["cache"] += meta["total"]
                    entry.size = root["total"]
        return root["total"], root["cache"]

    def _apply_pending(self):
        if not self._pending_select:
            return
        path, name = self._pending_select
        if path != self.path:
            return
        for i, e in enumerate(self.entries):
            if e.name == name:
                self.cursor = i
                break
        self._pending_select = None

    # --- navigation ---

    def selected(self):
        if not self.entries:
            return None
        return self.entries[min(self.cursor, len(self.entries) - 1)]

    def go_parent(self):
        parent = os.path.dirname(self.path)
        if parent == self.path:
            return
        name = os.path.basename(self.path)
        self.path = parent
        if name:
            self._pending_select = (self.path, name)
        self._scan()

    def go_child(self):
        e = self.selected()
        if e and e.is_dir:
            self._pending_select = None
            self.path = e.path
            self._scan()

    # --- actions ---

    def nearest_ignore(self, path):
        """Closest .kopiaignore walking up from path, bounded by home."""
        d = os.path.dirname(path)
        home = os.path.expanduser("~")
        while True:
            f = os.path.join(d, IGNORE_FILE)
            if os.path.isfile(f):
                return f
            if d == home or d == "/" or d == os.path.dirname(d):
                return None
            d = os.path.dirname(d)

    def ignore_pattern(self, entry, base):
        rel = os.path.relpath(entry.path, base)
        if entry.is_dir:
            rel += "/"
        return rel

    def append_ignore(self, entry, file, pattern=None):
        """Toggle the pattern in the file.

        Active -> commented out (kopia ignores it), commented ->
        uncommented, absent -> added. Also detects glob patterns
        (e.g. ``*.log``) already covering the entry, so no redundant
        line is written. Returns the new state, or None if nothing
        changed.
        """
        if pattern is None:
            pattern = self.ignore_pattern(entry, os.path.dirname(file))
        commented = "#" + pattern
        rel = os.path.relpath(entry.path, os.path.dirname(file))
        if not os.path.isfile(file):
            with open(file, "w") as f:
                f.write("# kopiadu\n" + pattern + "\n")
            return "on"
        with open(file) as f:
            lines = f.read().splitlines()
        for line in lines:
            if line.startswith("#") or line == pattern:
                continue
            if any(c in pattern for c in "*?["):
                # a glob pattern is not redundant with other lines
                continue
            if pattern_matches(line, entry, rel):
                return None
        out = []
        state = None
        for line in lines:
            if line == pattern:
                out.append(commented)
                state = "off"
            elif line == commented:
                out.append(pattern)
                state = "on"
            else:
                out.append(line)
        if state is None:
            out.append(pattern)
            state = "on"
        with open(file, "w") as f:
            f.write("\n".join(out) + "\n")
        return state

    def apply_ignore(self, file, e, pattern=None):
        state = self.append_ignore(e, file, pattern)
        what = pattern if pattern is not None else self.rel(e)
        label = IGNORE_FILE if file == os.path.join(self.path, IGNORE_FILE) else file
        if state == "on":
            self.status = f"added {what} to {label}"
        elif state == "off":
            self.status = f"ignored {what}: commented out in {label}"
        elif state is None:
            self.status = f"already ignored by {label}: {what}"
        self._refresh_ignored()

    def _refresh_ignored(self):
        """Recompute the ignored flags of the current view from the rules."""
        rules = ignore_rules(self.path)
        for e in self.entries:
            e.ignored = is_ignored(e, rules)

    def action_ignore_nearest(self):
        e = self.selected()
        if not e:
            self.status = "nothing selected"
            return
        file = self.nearest_ignore(e.path)
        if file is None:
            self.status = "no existing .kopiaignore found; use I to create one"
            return
        self.apply_ignore(file, e)

    def action_ignore_current(self):
        e = self.selected()
        if not e:
            self.status = "nothing selected"
            return
        file = os.path.join(self.path, IGNORE_FILE)
        self.apply_ignore(file, e)

    def action_ignore_ext_nearest(self):
        e = self.selected()
        if not e:
            self.status = "nothing selected"
            return
        ext = os.path.splitext(e.name)[1]
        if not ext:
            self.status = "no extension to ignore"
            return
        file = self.nearest_ignore(e.path)
        if file is None:
            self.status = "no existing .kopiaignore found; use E to create one"
            return
        self.apply_ignore(file, e, pattern="*" + ext)

    def action_ignore_ext_current(self):
        e = self.selected()
        if not e:
            self.status = "nothing selected"
            return
        ext = os.path.splitext(e.name)[1]
        if not ext:
            self.status = "no extension to ignore"
            return
        file = os.path.join(self.path, IGNORE_FILE)
        self.apply_ignore(file, e, pattern="*" + ext)

    def action_cache(self):
        e = self.selected()
        if not e:
            self.status = "nothing selected"
            return
        if not e.is_dir:
            self.status = "files cannot be cache dirs"
            return
        tag = os.path.join(e.path, CACHE_TAG)
        if os.path.exists(tag):
            self.status = f"already tagged: {self.rel(e)}"
            e.is_cache = True
            return
        with open(tag, "w") as f:
            f.write(CACHE_TAG_CONTENT)
        e.is_cache = True
        self.status = f"marked cache: {self.rel(e)}"

    def action_shell(self):
        """Open a shell in the current directory; refresh after it exits."""
        shell = os.environ.get("SHELL", "/bin/bash")
        try:
            curses.endwin()
        except Exception:
            pass
        try:
            subprocess.run([shell], cwd=self.path)
        except OSError as exc:
            self.status = f"shell failed: {exc}"
        try:
            self.stdscr.refresh()
        except curses.error:
            pass
        self._scan(force=True)
        self.status = "shell exited"

    def action_copy(self):
        e = self.selected()
        if not e:
            self.status = "nothing selected"
            return
        try:
            subprocess.run(["pbcopy"], input=e.path.encode(), check=True, timeout=5)
            self.status = f"copied {self.rel(e)}"
        except Exception as exc:
            self.status = f"copy failed: {exc}"

    def rel(self, e):
        """Path of the entry relative to the current directory."""
        return os.path.relpath(e.path, self.path)

    def action_delete(self):
        e = self.selected()
        if not e:
            self.status = "nothing selected"
            return
        self.status = f"DELETE {self.rel(e)} [{human(e.size)}]? press y to confirm"
        self._confirm = ("delete", e)

    def action_refresh(self):
        self._scan(force=True)
        self.status = "refreshed"

    # --- drawing ---

    def draw(self):
        scr = self.stdscr
        scr.erase()
        h, w = scr.getmaxyx()
        if self._help:
            self._draw_help(h, w)
            return
        # header: path
        path = self.path
        if len(path) > w - 1:
            path = "…" + path[-(w - 2):]
        try:
            scr.addstr(0, 0, path, curses.A_BOLD)
        except curses.error:
            pass
        # footer: keys
        footer = "  j/k move  Enter in  h up  i/I ignore  e/E ext  b shell  c cache  y copy  d del  r refresh  F1 help  F2 excl-caches  q quit"
        try:
            scr.addstr(h - 1, 0, footer[: w - 1])
        except curses.error:
            pass
        # status
        try:
            scr.addstr(h - 2, 0, self.status[: w - 1])
        except curses.error:
            pass
        # header row identifying the columns
        header = f"{'ty':>2}  name  {'scan':>4} {'bar':>14} {'size':>10} {'pct':>6}"
        try:
            scr.addstr(1, 0, header[: w - 1], curses.A_BOLD)
        except curses.error:
            pass
        if self.scanning:
            done = len(self.entries) - self._pending
            sub = self._active_sub or ""
            if len(sub) > w - 36:
                sub = "…" + sub[-(w - 38):]
            txt = f"scanning {done}/{len(self.entries)}  {sub}"
            try:
                scr.addstr(2, 0, txt[: w - 1], curses.A_DIM)
            except curses.error:
                pass
        # list
        start = 3
        rows = max(1, h - 3 - start)
        entries = self.entries
        if not entries:
            if not self.scanning:
                try:
                    scr.addstr(start, 0, "(empty)")
                except curses.error:
                    pass
            return
        cache = sum(e.size for e in entries if e.is_cache) + sum(
            e.cache for e in entries if not e.is_cache
        )
        if self.exclude_caches:
            total = sum(e.size for e in entries) - cache or 1
        else:
            total = sum(e.size for e in entries) or 1
        self.cursor = min(self.cursor, len(entries) - 1)
        if self.cursor < self.top:
            self.top = self.cursor
        if self.cursor >= self.top + rows:
            self.top = self.cursor - rows + 1
        name_w = max(1, w - 43)
        for i in range(self.top, min(len(entries), self.top + rows)):
            e = entries[i]
            y = start + i - self.top
            if self.scanning:
                scan = ">" if e.state == "active" else "…"
            else:
                scan = " "
            if e.is_dir:
                typ = "cd" if e.is_cache else "d"
            else:
                typ = "f"
            if self.exclude_caches:
                if e.is_cache:
                    disp = e.size
                    pct = 0.0
                else:
                    disp = e.size - e.cache
                    pct = 100.0 * disp / total
            else:
                disp = e.size
                pct = 100.0 * disp / total
            if e.ignored:
                disp = e.size
                pct = 0.0
            bar = "#" * int(pct / 100 * 14)
            name = e.name
            if len(name) > name_w - 2:
                name = name[: name_w - 3] + "…"
            if len(name) < name_w - 2:
                name += " " * (name_w - 2 - len(name))
            line = f"{typ:>2}  {name}  {scan:>4} {bar:>14} {human(disp):>10} {pct:5.1f}%"
            attr = curses.A_REVERSE if i == self.cursor else curses.A_NORMAL
            if (e.is_cache or e.ignored) and i != self.cursor:
                attr = self._dim
            try:
                scr.addstr(y, 0, line[: w - 1], attr)
            except curses.error:
                pass
        # totals
        ignored = sum(1 for e in entries if e.ignored)
        if self.exclude_caches and cache:
            label = f"total {human(total)}  ({human(cache)} cache excluded)"
        else:
            label = f"total {human(total)}  {len(entries)} entries"
        if ignored:
            label += f"  {ignored} ignored"
        try:
            scr.addstr(start + rows, 0, label[: w - 1])
        except curses.error:
            pass

    # --- event loop ---

    def _draw_help(self, h, w):
        scr = self.stdscr
        rows = [
            ("j / k", "move up / down"),
            ("Enter", "enter directory"),
            ("h / Left", "go to parent"),
            ("i / I", "ignore current dir in .kopiaignore (nearest / current)"),
            ("e / E", "ignore selection's extension in .kopiaignore (nearest / current)"),
            ("dim", "already ignored by a .kopiaignore (incl. ancestors)"),
            ("b", "open a shell in this dir"),
            ("F2", "toggle excluding cache dirs"),
            ("c", "write CACHEDIR.TAG (cache dir)"),
            ("y", "copy path"),
            ("d", "delete"),
            ("r", "refresh"),
            ("F1", "this help"),
            ("q", "quit"),
        ]
        title = "kopiadu keys"
        y = max(1, (h - len(rows) - 1) // 2)
        try:
            scr.addstr(0, 0, title, curses.A_BOLD)
        except curses.error:
            pass
        for k, desc in rows:
            try:
                scr.addstr(y, 2, f"{k:<12} {desc}"[: w - 4])
            except curses.error:
                pass
            y += 1
        try:
            scr.addstr(y + 1, 2, "any key to close")
        except curses.error:
            pass

    def handle_key(self, key):
        if self._help:
            # any key closes the dialog (the idle timeout is not a key)
            if key == -1:
                return
            self._help = False
            return
        if key == -1:
            return
        if self._confirm:
            kind, e = self._confirm
            self._confirm = None
            if key in (ord("y"), ord("Y")):
                if kind == "delete":
                    try:
                        if e.is_dir:
                            shutil.rmtree(e.path)
                        else:
                            os.remove(e.path)
                        self.status = f"deleted {self.rel(e)}"
                    except OSError as exc:
                        self.status = f"delete failed: {exc}"
                    self._scan(force=True)
            else:
                self.status = "cancelled"
            return
        if key in (ord("q"), ord("Q")):
            self.quit = True
        elif key in (curses.KEY_UP, ord("k")):
            self.cursor = max(0, self.cursor - 1)
        elif key in (curses.KEY_DOWN, ord("j")):
            self.cursor = min(len(self.entries) - 1, self.cursor + 1)
            self.status = ""
        elif key in (curses.KEY_ENTER, 10, 13, curses.KEY_RIGHT, ord("l")):
            self.go_child()
        elif key in (curses.KEY_LEFT, 8, ord("h"), 27):
            self.go_parent()
        elif key == ord("i"):
            self.action_ignore_nearest()
        elif key == ord("I"):
            self.action_ignore_current()
        elif key == ord("e"):
            self.action_ignore_ext_nearest()
        elif key == ord("E"):
            self.action_ignore_ext_current()
        elif key == ord("b"):
            self.action_shell()
        elif key == ord("c"):
            self.action_cache()
        elif key == curses.KEY_F2:
            self.exclude_caches = not self.exclude_caches
            self.status = (
                "caches excluded from total"
                if self.exclude_caches
                else "caches included"
            )
        elif key == ord("y"):
            self.action_copy()
        elif key == ord("d"):
            self.action_delete()
        elif key == ord("r"):
            self.action_refresh()
        elif key == curses.KEY_F1:
            self._help = True

    def run(self):
        self._scan()
        self._confirm = None
        self.quit = False
        while not self.quit:
            self.draw()
            self.stdscr.refresh()
            self.handle_key(self.stdscr.getch())
        return self.status


def main(stdscr, start, exclude_caches=False):
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    stdscr.timeout(100)
    app = App(stdscr, start, exclude_caches)
    return app.run()


if __name__ == "__main__":
    import sys

    flags = [a for a in sys.argv[1:] if a.startswith("--")]
    for flag in flags:
        if flag != "--exclude-caches":
            print(f"unknown flag: {flag}", file=sys.stderr)
            sys.exit(2)
    pos = [a for a in sys.argv[1:] if not a.startswith("--")]
    start = pos[0] if pos else os.path.expanduser("~")
    try:
        curses.wrapper(main, start, "--exclude-caches" in flags)
    except KeyboardInterrupt:
        pass
