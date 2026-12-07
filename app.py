#!/usr/bin/env python3
"""kopiadu: ncdu-like disk browser to keep kopia backups clean.

Navigates the local home tree, shows two size columns per entry (the
backup size: what the backup would add, ignoring .kopiaignore entries;
and the on-disk size) and lets you:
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
  a              toggle disk column apparent (st_size) vs allocated (st_blocks)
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

# Compiled-capability databases probed when the caller's environment (typically
# reset by sudo) no longer points curses at a terminfo directory.
TERMINFO_DIRS = (
    "/usr/share/terminfo",
    "/usr/share/lib/terminfo",
    "/etc/terminfo",
    "/lib/terminfo",
    "/usr/lib/terminfo",
    "/usr/local/share/terminfo",
    "/usr/local/etc/terminfo",
)
TERM_FALLBACKS = (
    "xterm-256color",
    "screen-256color",
    "tmux-256color",
    "xterm",
    "vt100",
    "ansi",
)


def terminfo_paths():
    """Directories holding compiled terminfo entries, from env then system."""
    paths = []

    def add(part):
        if part and part not in paths:
            paths.append(part)

    add(os.environ.get("TERMINFO"))
    for part in (os.environ.get("TERMINFO_DIRS") or "").split(":"):
        add(part)
    for d in TERMINFO_DIRS:
        add(d)
    return paths


def terminfo_present(term, paths):
    """Whether a compiled terminfo entry for `term` exists under `paths`.

    Entries live in a single-character subdirectory (the first character of the
    name), which is the ncurses layout on the platforms this tool targets.
    """
    if not term:
        return False
    first = term[0]
    return any(
        os.path.isfile(os.path.join(base, first, term)) for base in paths
    )


def prepare_terminal(term=None):
    """Point curses at a usable terminfo entry; return the chosen TERM.

    Running under sudo/SSH resets the environment, which can drop the terminfo
    database path and leave a custom TERM with no on-disk entry, so curses dies
    in setupterm(). This restores the standard system databases and falls back
    to a widely available entry when the current TERM is unset, dumb, or absent
    on disk. Only environment variables are touched; no terminal is opened.
    """
    paths = terminfo_paths()
    if paths:
        os.environ["TERMINFO_DIRS"] = ":".join(paths)
    current = term if term is not None else os.environ.get("TERM")
    if current and current not in ("dumb", "unknown") and terminfo_present(current, paths):
        os.environ["TERM"] = current
        return current
    for cand in TERM_FALLBACKS:
        if terminfo_present(cand, paths):
            os.environ["TERM"] = cand
            return cand
    return os.environ.get("TERM")


def is_term_error(exc):
    """Whether a curses error reflects terminfo/setupterm rather than a bug."""
    m = str(exc).lower()
    return (
        "terminfo" in m
        or "setupterm" in m
        or "could not find terminal" in m
    )


def run_curses(func, *args):
    """Run func under curses, retrying with safe TERM fallbacks on setupterm errors."""
    tried = {os.environ.get("TERM")}
    while True:
        try:
            return curses.wrapper(func, *args)
        except KeyboardInterrupt:
            return None
        except curses.error as exc:
            fallback = next(
                (
                    c
                    for c in TERM_FALLBACKS
                    if c not in tried and terminfo_present(c, terminfo_paths())
                ),
                None,
            )
            if fallback is None or not is_term_error(exc):
                raise
            tried.add(fallback)
            os.environ["TERM"] = fallback


def read_patterns(file):
    try:
        with open(file) as fh:
            return [ln.strip() for ln in fh
                    if ln.strip() and not ln.strip().startswith("#")]
    except OSError:
        return []


def ignore_rules(path):
    """Collect .kopiaignore files from path and its ancestors, up to home.

    Returns a list of (base_dir, patterns); each rule applies to paths
    relative to the file's directory. The list is deepest-first.
    """
    home = os.path.expanduser("~")
    rules = []
    cur = path
    while True:
        f = os.path.join(cur, IGNORE_FILE)
        if os.path.isfile(f):
            pats = read_patterns(f)
            if pats:
                rules.append((cur, pats))
        if cur == home or cur == "/" or os.path.dirname(cur) == cur:
            break
        cur = os.path.dirname(cur)
    return rules


def pattern_matches(pat, name, is_dir, rel):
    """gitignore/kopia-style: one pattern against one entry.

    ``rel`` is the entry's path relative to the ignore file's directory.
    A trailing ``/`` makes the pattern directory-only. A leading ``/`` or
    an internal ``/`` anchors the pattern to the ignore file's directory;
    otherwise it matches at any depth. ``**`` as a whole component matches
    zero or more path components. A file matches when its own path matches,
    or when any ancestor directory matches (a directory rule covers
    everything inside it).
    """
    dir_only = pat.endswith("/")
    if dir_only:
        pat = pat[:-1]
    if not pat:
        return False
    anchored = pat.startswith("/") or "/" in pat
    if pat.startswith("/"):
        pat = pat[1:]
    pat_comps = [c for c in pat.split("/") if c]
    rel_comps = [c for c in rel.split("/") if c]
    if not pat_comps:
        return False

    def match_comps(pcomps, scomps):
        if not pcomps:
            return not scomps
        head = pcomps[0]
        if head == "**":
            return any(
                match_comps(pcomps[1:], scomps[k:])
                for k in range(len(scomps) + 1)
            )
        if not scomps:
            return False
        return fnmatch.fnmatch(scomps[0], head) and match_comps(
            pcomps[1:], scomps[1:]
        )

    def match_path(scomps):
        if anchored:
            return match_comps(pat_comps, scomps)
        return any(
            match_comps(pat_comps, scomps[i:]) for i in range(len(scomps))
        )

    if is_dir:
        return match_path(rel_comps)
    if not dir_only and match_path(rel_comps):
        return True
    # a file is also covered when one of its ancestor directories matches
    return any(match_path(rel_comps[:i]) for i in range(1, len(rel_comps)))


def is_ignored(name, path, is_dir, rules):
    """Whether the entry is covered by the collected ignore rules.

    gitignore semantics: a leading ``!`` negates a pattern (re-includes
    the entry) and the last matching pattern wins. Deeper .kopiaignore
    files take precedence; ignore_rules() returns them deepest-first, so
    rules are evaluated shallowest-first.
    """
    ignored = False
    for base, pats in reversed(rules):
        try:
            rel = os.path.relpath(path, base)
        except ValueError:
            continue
        for pat in pats:
            negated = pat.startswith("!")
            if negated:
                pat = pat[1:]
            if pattern_matches(pat, name, is_dir, rel):
                ignored = not negated
    return ignored


class Entry:
    __slots__ = (
        "name", "path", "size", "cache", "is_dir", "is_cache", "state",
        "ignored", "size_a", "size_d", "cache_a", "cache_d", "bk", "bk_c",
        "mtime",
    )

    def __init__(self, name, path, size, is_dir, state="pending", is_cache=False):
        self.name = name
        self.path = path
        self.size = size
        self.cache = 0
        self.mtime = None
        self.is_dir = is_dir
        self.is_cache = is_cache
        self.state = state
        self.ignored = False
        self.size_a = size
        self.size_d = size
        self.cache_a = 0
        self.cache_d = 0
        self.bk = 0
        self.bk_c = 0


def human(n):
    if n < 1024:
        return f"{n} B"
    for unit in ("KiB", "MiB", "GiB", "TiB", "PiB"):
        n /= 1024.0
        if n < 1024:
            return f"{n:.1f} {unit}"
    return f"{n:.1f} PiB"


class App:
    def __init__(self, stdscr, start, exclude_caches=False, mode="apparent"):
        self.stdscr = stdscr
        self.path = os.path.abspath(start)
        self.exclude_caches = exclude_caches
        self.mode = mode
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
        self.dir_ignored = False
        self._deleting = False
        self._delete_result = None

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
        # preserve the user's selection across a re-scan of the same dir
        if (
            self._pending_select is None
            and self.entries
            and 0 <= self.cursor < len(self.entries)
            and os.path.dirname(self.entries[self.cursor].path) == path
        ):
            self._pending_select = (path, self.entries[self.cursor].name)
        self.entries = []
        rules = ignore_rules(path)
        prev = {e.path: e for e in self._cache.get(path, [])}
        # if the current dir itself is excluded by a parent rule, nothing
        # inside it is added to the backup: all entries show 0%
        self.dir_ignored = is_ignored(
            os.path.basename(path), path, True, rules
        )
        for c in children:
            try:
                is_dir = c.is_dir(follow_symlinks=False)
                if not is_dir and not c.is_file(follow_symlinks=False):
                    continue
                ignored = self.dir_ignored or is_ignored(
                    c.name, c.path, is_dir, rules
                )
                try:
                    mt = c.stat(follow_symlinks=False).st_mtime_ns
                except OSError:
                    mt = None
                pe = prev.get(c.path)
                # entries fully scanned with unchanged mtime and ignored
                # flag keep their sizes; the worker skips them.
                if (
                    pe is not None
                    and pe.state == "done"
                    and mt is not None
                    and pe.mtime == mt
                    and pe.ignored == ignored
                ):
                    self.entries.append(pe)
                    continue
                ent = Entry(c.name, c.path, 0, is_dir)
                ent.mtime = mt
                if is_dir:
                    ent.is_cache = os.path.exists(
                        os.path.join(c.path, CACHE_TAG)
                    )
                ent.ignored = ignored
                self.entries.append(ent)
            except OSError:
                continue
        todo = [e for e in self.entries if e.state != "done"]
        self._pending = len(todo)
        self._active = todo[0] if todo else None
        self._active_sub = None
        self.cursor = 0
        self.top = 0
        threading.Thread(
            target=self._scan_worker,
            args=(path, version, list(self.entries), rules),
            daemon=True,
        ).start()

    def _scan_worker(self, path, version, entries, rules):
        # Depth-first: each child's subtree is fully walked before the next
        # sibling; sizes are partial until the walk completes. Each entry
        # records its cache bytes (subtree dirs tagged with CACHEDIR.TAG) so
        # F2 can exclude them from displayed sizes and the total.
        for e in entries:
            if version != self._scan_version:
                return
            if e.state == "done":
                continue
            self._active = e
            e.state = "active"
            self._active_sub = e.path
            if e.is_dir:
                sizes = self._walk(e.path, version, e, rules)
                if sizes is None:
                    return
            else:
                try:
                    st = os.stat(e.path)
                    e.size_a = st.st_size
                    e.size_d = st.st_blocks * 512
                except OSError:
                    e.size_a = e.size_d = 0
                e.bk = 0 if e.ignored else e.size_a
                e.size = e.size_a if self.mode == "apparent" else e.size_d
            e.state = "done"
            self._pending -= 1
        self._active = None
        self._active_sub = None
        if version != self._scan_version:
            return
        entries.sort(key=lambda x: -x.bk)
        self._cache[path] = entries
        self.entries = entries
        self.cursor = min(self.cursor, max(0, len(entries) - 1))
        self.scanning = False
        self._apply_pending()

    def _walk(self, path, version, entry, rules):
        # Iterative post-order walk: each node accumulates its own file
        # bytes and child totals; a tagged directory's whole subtree is
        # counted as cache. Both the apparent (st_size) and the allocated
        # (st_blocks) byte counts are tracked; the displayed size/cache
        # fields follow the current mode. The subtree's own .kopiaignore
        # files are added as rules as they are encountered, so the
        # backup column (bk) counts only bytes the backup would add:
        # non-ignored files, and the non-ignored cache bytes.
        root = {"total_a": 0, "total_d": 0, "cache_a": 0, "cache_d": 0,
                "bk": 0, "bk_c": 0, "children": None, "is_cache": False}
        stack = [(path, root, None, rules)]
        while stack:
            if version != self._scan_version:
                return None
            d, meta, parent, rules = stack[-1]
            if meta["children"] is None:
                try:
                    it = os.scandir(d)
                except OSError:
                    it = None
                children = {}
                is_cache = False
                # the directory's own .kopiaignore adds rules with base d
                if os.path.isfile(os.path.join(d, IGNORE_FILE)):
                    pats = read_patterns(os.path.join(d, IGNORE_FILE))
                    if pats:
                        rules = rules + [(d, pats)]
                if it is not None:
                    with it:
                        for c in it:
                            if version != self._scan_version:
                                return None
                            try:
                                if c.is_dir(follow_symlinks=False):
                                    children[c.path] = {
                                        "total_a": 0, "total_d": 0,
                                        "cache_a": 0, "cache_d": 0,
                                        "bk": 0, "bk_c": 0,
                                        "children": None, "is_cache": False,
                                    }
                                elif c.is_file(follow_symlinks=False):
                                    st = c.stat(follow_symlinks=False)
                                    meta["total_a"] += st.st_size
                                    meta["total_d"] += st.st_blocks * 512
                                    if not is_ignored(
                                        c.name, c.path, False, rules
                                    ):
                                        meta["bk"] += st.st_size
                                    if c.name == CACHE_TAG:
                                        is_cache = True
                            except OSError:
                                continue
                if parent is None:
                    entry.size = self._display(meta)
                    entry.bk = meta["bk"]
                meta["children"] = children
                meta["is_cache"] = is_cache
                for p, child in children.items():
                    stack.append((p, child, meta, rules))
            else:
                stack.pop()
                if meta["is_cache"]:
                    meta["bk_c"] = meta["bk"]
                if parent is not None:
                    parent["total_a"] += meta["total_a"]
                    parent["total_d"] += meta["total_d"]
                    if meta["is_cache"]:
                        parent["cache_a"] += meta["total_a"]
                        parent["cache_d"] += meta["total_d"]
                        parent["bk_c"] += meta["bk"]
                    else:
                        parent["cache_a"] += meta["cache_a"]
                        parent["cache_d"] += meta["cache_d"]
                        parent["bk_c"] += meta["bk_c"]
                    parent["bk"] += meta["bk"]
                    if parent is root:
                        entry.size = self._display(root)
                        entry.bk = root["bk"]
                else:
                    if meta["is_cache"]:
                        root["cache_a"] = meta["total_a"]
                        root["cache_d"] = meta["total_d"]
                    self._set_sizes(entry, root)
        return True

    def _display(self, meta):
        return meta["total_a"] if self.mode == "apparent" else meta["total_d"]

    def _set_sizes(self, entry, meta):
        entry.size_a = meta["total_a"]
        entry.size_d = meta["total_d"]
        entry.cache_a = meta["cache_a"]
        entry.cache_d = meta["cache_d"]
        entry.bk = meta["bk"]
        entry.bk_c = meta["bk_c"]
        if entry.ignored:
            entry.bk = entry.bk_c = 0
        if self.mode == "apparent":
            entry.size, entry.cache = meta["total_a"], meta["cache_a"]
        else:
            entry.size, entry.cache = meta["total_d"], meta["cache_d"]

    def _toggle_mode(self):
        # switch apparent/disk sizing; re-apply to all cached views and
        # re-sort, keeping the cursor on the same entry
        self.mode = "disk" if self.mode == "apparent" else "apparent"
        for entries in list(self._cache.values()) + [self.entries]:
            for e in entries:
                if e.state != "done":
                    continue
                if self.mode == "apparent":
                    e.size, e.cache = e.size_a, e.cache_a
                else:
                    e.size, e.cache = e.size_d, e.cache_d
        sel = self.entries[self.cursor] if self.entries else None
        self.entries.sort(key=lambda x: -x.bk)
        if sel is not None:
            for i, e in enumerate(self.entries):
                if e.name == sel.name:
                    self.cursor = i
                    break
        self.status = "disk: " + self.mode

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
        # a pattern starting with '#' would be an inert comment line
        if pattern.startswith("#"):
            self.status = f"refusing pattern starting with '#': {pattern}"
            return "denied"
        commented = "#" + pattern
        rel = os.path.relpath(entry.path, os.path.dirname(file))
        if not os.path.isfile(file):
            try:
                with open(file, "w") as f:
                    f.write("# kopiadu\n" + pattern + "\n")
            except OSError as exc:
                self.status = f"cannot create {file}: {exc.strerror}"
                return "denied"
            return "on"
        try:
            with open(file) as f:
                lines = f.read().splitlines()
        except OSError as exc:
            self.status = f"cannot read {file}: {exc.strerror}"
            return "denied"
        for line in lines:
            line = line.strip()
            if line.startswith("#") or line == pattern:
                continue
            if any(c in pattern for c in "*?["):
                # a glob pattern adds coverage beyond an exact line
                continue
            if pattern_matches(line, entry.name, entry.is_dir, rel):
                return None
        out = []
        state = None
        for raw in lines:
            line = raw.strip()
            if line == pattern:
                out.append(commented)
                state = "off"
            elif line == commented:
                out.append(pattern)
                state = "on"
            else:
                out.append(raw)
        if state is None:
            out.append(pattern)
            state = "on"
        try:
            with open(file, "w") as f:
                f.write("\n".join(out) + "\n")
        except OSError as exc:
            self.status = f"cannot write {file}: {exc.strerror}"
            return "denied"
        return state

    def apply_ignore(self, file, e, pattern=None):
        state = self.append_ignore(e, file, pattern)
        if state == "denied":
            return
        what = pattern if pattern is not None else self.rel(e)
        label = IGNORE_FILE if file == os.path.join(self.path, IGNORE_FILE) else file
        if state == "on":
            self.status = f"added {what} to {label}"
        elif state == "off":
            self.status = f"ignored {what}: commented out in {label}"
        elif state is None:
            self.status = f"already ignored by {label}: {what}"
        if state in ("on", "off"):
            # ignore rules changed: cached backup sizes are stale
            self._cache.clear()
            self._scan(force=True)
        else:
            self._refresh_ignored()

    def _refresh_ignored(self):
        """Recompute the ignored flags of the current view from the rules."""
        rules = ignore_rules(self.path)
        self.dir_ignored = is_ignored(
            os.path.basename(self.path), self.path, True, rules
        )
        for e in self.entries:
            e.ignored = self.dir_ignored or is_ignored(
                e.name, e.path, e.is_dir, rules
            )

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
        try:
            with open(tag, "w") as f:
                f.write(CACHE_TAG_CONTENT)
        except OSError as exc:
            self.status = f"cannot write {tag}: {exc.strerror}"
            return
        e.is_cache = True
        self.status = f"marked cache: {self.rel(e)}"
        # the tag changes cache accounting; rescan to refresh bk/bk_c
        self._scan(force=True)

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

    def action_create_ignore(self):
        file = os.path.join(self.path, IGNORE_FILE)
        if os.path.isfile(file):
            self.status = f"{IGNORE_FILE} already exists here"
            return
        try:
            with open(file, "w") as f:
                f.write("# kopiadu\n")
        except OSError as exc:
            self.status = f"cannot create {file}: {exc.strerror}"
            return
        self.status = f"created {file}"
        self._refresh_ignored()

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
        footer = "  j/k move  Enter in  h up  i/I ignore  e/E ext  b shell  c cache  y copy  d del  r refresh  a disk  F1 help  F2 excl-caches  q quit"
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
        header = (
            f"{'ty':>2}  name  {'scan':>4} {'bar':>14} "
            f"{'backup':>10} {'disk':>10} {'pct':>6}"
        )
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
        # total = the sum of the backup column: bytes the backup would add
        if self.exclude_caches:
            total = sum(
                (0 if e.ignored else e.bk - e.bk_c) for e in entries
            )
        else:
            total = sum(e.bk for e in entries if not e.ignored)
        div = total or 1
        self.cursor = min(self.cursor, len(entries) - 1)
        if self.cursor < self.top:
            self.top = self.cursor
        if self.cursor >= self.top + rows:
            self.top = self.cursor - rows + 1
        name_w = max(1, w - 53)
        for i in range(self.top, min(len(entries), self.top + rows)):
            e = entries[i]
            y = start + i - self.top
            if self.scanning:
                scan = (
                    ">" if e.state == "active"
                    else "…" if e.state == "pending"
                    else " "
                )
            else:
                scan = " "
            if e.is_dir:
                typ = "cd" if e.is_cache else "d"
            else:
                typ = "f"
            # the backup column shows the bytes the backup would add from
            # this subtree (ignored entries and their contents count 0);
            # the disk column is the local on-disk size; F2 also drops
            # the cached bytes of each entry from the backup column
            if e.ignored:
                disp = 0
                pct = 0.0
            elif self.exclude_caches:
                disp = e.bk - e.bk_c
                pct = 100.0 * disp / div
            else:
                disp = e.bk
                pct = 100.0 * disp / div
            bar = "#" * int(pct / 100 * 14)
            name = e.name
            if len(name) > name_w - 2:
                name = name[: name_w - 3] + "…"
            if len(name) < name_w - 2:
                name += " " * (name_w - 2 - len(name))
            line = (
                f"{typ:>2}  {name}  {scan:>4} {bar:>14} "
                f"{human(disp):>10} {human(e.size):>10} {pct:5.1f}%"
            )
            attr = curses.A_REVERSE if i == self.cursor else curses.A_NORMAL
            if (e.is_cache or e.ignored) and i != self.cursor:
                attr = self._dim
            try:
                scr.addstr(y, 0, line[: w - 1], attr)
            except curses.error:
                pass
        # totals
        n_ignored = sum(1 for e in entries if e.ignored)
        cache = sum(e.bk_c for e in entries if not e.ignored)
        if self.exclude_caches and cache:
            label = f"total {human(total)}  ({human(cache)} cache excluded)"
        else:
            label = f"total {human(total)}  {len(entries)} entries"
        if n_ignored:
            label += f"  {n_ignored} ignored"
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
            ("dim", "already ignored by a .kopiaignore (incl. ancestors); backup 0"),
            ("backup", "bytes the backup would add; ignored dirs and their contents 0"),
            ("disk", "local on-disk size; a toggles apparent vs allocated"),
            ("a", "toggle the disk column (apparent vs allocated)"),
            ("b", "open a shell in this dir"),
            ("F2", "toggle excluding cache dirs"),
            ("c", "write CACHEDIR.TAG (cache dir)"),
            ("n", "create empty .kopiaignore here"),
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
                    if self._deleting:
                        self.status = "delete already in progress"
                    else:
                        label = self.rel(e)
                        self._deleting = True
                        self.status = f"deleting {label} ..."
                        threading.Thread(
                            target=self._delete_worker,
                            args=(e.path, e.is_dir, label),
                            daemon=True,
                        ).start()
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
        elif key == ord("a"):
            self._toggle_mode()
        elif key == ord("n"):
            self.action_create_ignore()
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

    def _delete_worker(self, path, is_dir, label):
        try:
            if is_dir:
                shutil.rmtree(path)
            else:
                os.remove(path)
            self._delete_result = f"deleted {label}"
        except OSError as exc:
            self._delete_result = f"delete failed: {exc}"

    def _tick(self):
        """Drain a finished background delete and rescan."""
        res = self._delete_result
        if res is not None:
            self._delete_result = None
            self._deleting = False
            self.status = res
            self._scan(force=True)

    def run(self):
        self._scan()
        self._confirm = None
        self.quit = False
        while not self.quit:
            self._tick()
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
    prepare_terminal()
    run_curses(main, start, "--exclude-caches" in flags)
