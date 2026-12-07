"""Throwaway headless test for kopiadu App: fake stdscr, drive keys, assert actions."""
import curses
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import app as kd


class FakeScr:
    def __init__(self):
        self.lines = []

    def erase(self):
        pass

    def getmaxyx(self):
        return (40, 120)

    def addstr(self, y, x, s, *a):
        self.lines.append((y, x, s, a))

    def refresh(self):
        pass

    def getch(self):
        return -1

    def timeout(self, ms):
        pass

    def last_status(self):
        for y, x, s, _ in reversed(self.lines):
            if y == 38:
                return s
        return ""


def make_app(root, keys, exclude_caches=False, sel=None, **kwargs):
    scr = FakeScr()
    a = kd.App(scr, root, exclude_caches=exclude_caches, **kwargs)
    a._scan()
    wait_scan(a)
    if sel is not None:
        for i, e in enumerate(a.entries):
            if e.name == sel:
                a.cursor = i
                break
    for k in keys:
        a.draw()
        a.handle_key(k)
        wait_delete(a)
        wait_scan(a)
    a.draw()
    return a, scr


def wait_scan(a, deadline=20):
    t0 = time.time()
    while a.scanning and time.time() - t0 < deadline:
        time.sleep(0.02)


def wait_delete(a, deadline=10):
    t0 = time.time()
    while (a._deleting or a._delete_result is not None) and time.time() - t0 < deadline:
        a._tick()
        time.sleep(0.02)
    wait_scan(a)


def main():
    root = tempfile.mkdtemp(prefix="kopiadu-test-")
    os.makedirs(os.path.join(root, "a", "deep"))
    with open(os.path.join(root, "a", "deep", "f.bin"), "wb") as f:
        f.write(b"x" * 5000)
    with open(os.path.join(root, "b.txt"), "wb") as f:
        f.write(b"y" * 2000)
    with open(os.path.join(root, "c.txt"), "wb") as f:
        f.write(b"z" * 100)

    # 1. scan: sorted by size, a/ 5000 > b 2000 > c 100
    a, scr = make_app(root, [])
    assert [e.name for e in a.entries] == ["a", "b.txt", "c.txt"], a.entries
    assert a.entries[0].size == 5000

    # 1b. incremental scan: entries visible, state per entry
    bigroot = os.path.join(root, "big")
    os.makedirs(bigroot)
    for i in range(30000):
        open(os.path.join(bigroot, "f%05d" % i), "w").close()
    scr = FakeScr()
    a = kd.App(scr, bigroot)
    a._scan()
    assert len(a.entries) == 30000, len(a.entries)
    assert a.scanning
    assert all(e.state in ("pending", "active", "done") for e in a.entries)
    while a._pending > 100 and a.scanning:
        time.sleep(0.02)
    if a.scanning:
        assert any(e.state == "active" for e in a.entries)
    wait_scan(a, 30)
    assert not a.scanning
    assert all(e.state == "done" for e in a.entries)

    # 2. i with no existing ignore -> message, no file created
    a, scr = make_app(root, [ord("j"), ord("i")])
    assert "no existing" in scr.last_status(), scr.last_status()
    assert not os.path.exists(os.path.join(root, ".kopiaignore"))

    # 3. I creates .kopiaignore with header, pattern for selected entry
    a, scr = make_app(root, [ord("j"), ord("I")])
    assert open(os.path.join(root, ".kopiaignore")).read() == "# kopiadu\nb.txt\n"
    assert "added" in scr.last_status(), scr.last_status()

    # 4. i again toggles the same entry off (comments it out)
    a, scr = make_app(root, [ord("I")], sel="b.txt")
    assert open(os.path.join(root, ".kopiaignore")).read() == "# kopiadu\n#b.txt\n"
    assert "commented" in scr.last_status(), scr.last_status()
    # 4b. third press re-enables it
    a, scr = make_app(root, [ord("I")], sel="b.txt")
    assert open(os.path.join(root, ".kopiaignore")).read() == "# kopiadu\nb.txt\n"
    assert "added" in scr.last_status(), scr.last_status()

    # 5. c on dir: writes CACHEDIR.TAG with signature
    a, scr = make_app(root, [ord("c")])
    assert open(os.path.join(root, "a", "CACHEDIR.TAG")).read() == kd.CACHE_TAG_CONTENT

    # 5b. c marks the selected entry in the current view immediately
    a, scr = make_app(root, [ord("c")])
    assert a.selected().is_cache is True

    # 5c. a fresh scan detects the tag without opening the directory
    a, scr = make_app(root, [])
    assert a.selected().is_cache is True and a.selected().name == "a"

    # 5d. F2 excludes cache sizes from total and bar
    a, scr = make_app(root, [curses.KEY_F2])
    assert a.exclude_caches is True
    assert any("cache excluded" in s for _, _, s, _ in scr.lines), scr.lines
    assert any("0.0%" in s for _, _, s, _ in scr.lines)

    # 5e. init flag starts excluded
    a, scr = make_app(root, [], exclude_caches=True)
    assert a.exclude_caches is True

    # 6. c on file: rejected
    a, scr = make_app(root, [ord("j"), ord("c")])
    assert "cannot" in scr.last_status(), scr.last_status()

    # 7. nearest ignore: existing .kopiaignore in root is found, pattern relative
    a, scr = make_app(root, [ord("i")], sel="c.txt")
    assert "added" in scr.last_status(), scr.last_status()
    assert open(os.path.join(root, ".kopiaignore")).read() == "# kopiadu\nb.txt\nc.txt\n"

    # 7b. glob already-ignored: *.log in the file covers b.log
    a, scr = make_app(root, [])
    with open(os.path.join(root, ".kopiaignore"), "w") as f:
        f.write("# kopiadu\n*.log\nb.txt\n")
    os.makedirs(os.path.join(root, "g"))
    with open(os.path.join(root, "g", "b.log"), "wb") as f:
        f.write(b"w" * 50)
    a, scr = make_app(root, [])
    # navigate into g, select b.log, press i -> no write, already-ignored msg
    a, scr = make_app(os.path.join(root, "g"), [ord("i")])
    assert "already ignored" in scr.last_status(), scr.last_status()
    assert open(os.path.join(root, ".kopiaignore")).read() == "# kopiadu\n*.log\nb.txt\n"

    # 7c. e: add extension pattern to nearest; E: current dir
    with open(os.path.join(root, "x.log"), "wb") as f:
        f.write(b"w" * 10)
    a, scr = make_app(root, [ord("e")])
    # cursor on first (a/, a directory) -> "no extension to ignore"
    assert "no extension" in scr.last_status(), scr.last_status()
    # entries: a(5000), b.txt(2000), c.txt(100), x.log(10); select b.txt -> .txt
    a, scr = make_app(root, [ord("e")], sel="b.txt")
    assert open(os.path.join(root, ".kopiaignore")).read() == "# kopiadu\n*.log\nb.txt\n*.txt\n"

    # 7d. e again toggles the extension off
    a, scr = make_app(root, [ord("e")], sel="b.txt")
    assert open(os.path.join(root, ".kopiaignore")).read() == "# kopiadu\n*.log\nb.txt\n#*.txt\n"

    # 8. navigation: Enter into a/ (fresh entries, no stale parent), then back with cursor on a
    a, scr = make_app(root, [ord("l")])
    assert a.path == os.path.join(root, "a"), a.path
    assert [e.name for e in a.entries] == ["deep", "CACHEDIR.TAG"], a.entries
    a, scr = make_app(root, [ord("l"), ord("h")])
    assert a.path == root, a.path
    assert a.selected() and a.selected().name == "a", (a.cursor, a.entries)

    # 9. delete: confirm flow (relative path in notification)
    a, scr = make_app(root, [ord("d"), ord("y")], sel="b.txt")
    assert not os.path.exists(os.path.join(root, "b.txt"))
    assert "deleted b.txt" in scr.last_status(), scr.last_status()
    # dir delete
    a, scr = make_app(root, [ord("d"), ord("y")])
    assert not os.path.exists(os.path.join(root, "a"))
    assert "deleted a" in scr.last_status(), scr.last_status()
    # cancel: no delete
    a, scr = make_app(root, [ord("d"), ord("n")])
    assert os.path.exists(os.path.join(root, "c.txt"))
    assert "cancelled" in scr.last_status()

    # 9b. n creates an empty .kopiaignore; I toggles into it
    nnd = os.path.join(root, "nn")
    os.makedirs(nnd)
    open(os.path.join(nnd, "q.txt"), "w").close()
    a, scr = make_app(nnd, [ord("n")])
    assert open(os.path.join(nnd, ".kopiaignore")).read() == "# kopiadu\n"
    assert "created" in scr.last_status(), scr.last_status()
    a, scr = make_app(nnd, [ord("I")], sel="q.txt")
    assert open(os.path.join(nnd, ".kopiaignore")).read() == "# kopiadu\nq.txt\n"
    assert "added" in scr.last_status(), scr.last_status()

    # 9c. unwritable .kopiaignore: graceful status, no crash
    udir = os.path.join(root, "unwritable")
    os.makedirs(udir)
    open(os.path.join(udir, "z.txt"), "w").close()
    ig = os.path.join(udir, ".kopiaignore")
    with open(ig, "w") as f:
        f.write("old\n")
    os.chmod(ig, 0o444)
    a, scr = make_app(udir, [ord("I")], sel="z.txt")
    assert "cannot write" in scr.last_status(), scr.last_status()
    assert open(ig).read() == "old\n"
    os.chmod(ig, 0o644)

    # 9d. refresh reuses fully scanned unchanged entries (same objects)
    a, scr = make_app(root, [])
    ids = {e.name: id(e) for e in a.entries}
    sizes = {e.name: e.size for e in a.entries}
    a.action_refresh()
    wait_scan(a, 30)
    assert {e.name: id(e) for e in a.entries} == ids
    assert {e.name: e.size for e in a.entries} == sizes

    # 10. copy to clipboard
    a, scr = make_app(root, [ord("y")])
    assert "copied" in scr.last_status(), scr.last_status()

    # 11. refresh: rescan current dir
    a, scr = make_app(root, [ord("r")])
    assert "refreshed" in scr.last_status(), scr.last_status()

    # 12. F1 shows help dialog; any key closes it, q quits after closing
    a, scr = make_app(root, [curses.KEY_F1])
    assert a._help is True
    assert any("kopiadu keys" in s for _, _, s, _ in scr.lines)
    a, scr = make_app(root, [curses.KEY_F1, ord("q"), ord("q")])
    assert a._help is False
    assert a.quit is True

    # 13. b launches a shell; refresh runs after exit
    a, scr = make_app(root, [])
    os.environ["SHELL"] = "/bin/false"
    a.action_shell()
    wait_scan(a)
    assert a.status == "shell exited", a.status
    assert not a.scanning

    # 14. ignored entries: glob and dir patterns, **/ any depth, ancestors
    d = tempfile.mkdtemp()
    with open(os.path.join(d, ".kopiaignore"), "w") as f:
        f.write("*.m4a\noutput*/\n")
    os.makedirs(os.path.join(d, "output"))
    os.makedirs(os.path.join(d, "deep"))
    with open(os.path.join(d, "deep", ".kopiaignore"), "w") as f:
        f.write("**/x/\n")
    os.makedirs(os.path.join(d, "deep", "x"))
    with open(os.path.join(d, "rec.m4a"), "wb") as f:
        f.write(b"m" * 5)
    with open(os.path.join(d, "s.txt"), "wb") as f:
        f.write(b"m" * 5)
    a, scr = make_app(d, [])
    flags = {e.name: e.ignored for e in a.entries}
    assert flags["rec.m4a"] and flags["output"] and flags["s.txt"] is False
    assert flags["deep"] is False  # rule lives in deep/, not above it
    # dimmed rendering: ignored rows get the dim attribute
    a, scr = make_app(d, [])
    row = [ln for ln in scr.lines if ln[0] >= 3 and ".m4a" in ln[2]]
    assert row, scr.lines
    assert row[0][3] == (a._dim,), row[0]
    assert "0.0%" in row[0][2], row[0][2]
    srow = [ln for ln in scr.lines if ln[0] >= 3 and "s.txt" in ln[2]]
    assert "0.0%" not in srow[0][2], srow[0][2]
    # totals line counts ignored
    assert any("ignored" in s for _, _, s, _ in scr.lines), scr.lines
    # nested cache inside an ignored dir must not double-subtract:
    # non-ignored bytes = .kopiaignore 15 + deep 6 + s.txt 5 = 26
    with open(os.path.join(d, "output", "CACHEDIR.TAG"), "w") as f:
        f.write(kd.CACHE_TAG_CONTENT)
    a, scr = make_app(d, [], exclude_caches=True)
    trow = [ln for ln in scr.lines if "total" in ln[2]]
    assert "26 B" in trow[0][2], trow[0][2]
    # entering deep: x/ is ignored via **/
    a, scr = make_app(d, [ord("j"), ord("l")])
    assert a.path == os.path.join(d, "deep")
    assert any(e.name == "x" and e.ignored for e in a.entries), a.entries
    # toggle off: i on *.m4a-covered file -> already ignored, no write
    shutil.rmtree(d)

    # 15. e: extension toggle adds *ext, repress comments, again re-enables
    d = tempfile.mkdtemp()
    with open(os.path.join(d, ".kopiaignore"), "w") as f:
        f.write("keep\n")
    os.makedirs(os.path.join(d, "a"))
    with open(os.path.join(d, "v.mkv"), "wb") as f:
        f.write(b"v" * 3)
    a, scr = make_app(d, [ord("j"), ord("e")])
    assert open(os.path.join(d, ".kopiaignore")).read() == "keep\n*.mkv\n"
    assert "added" in scr.last_status(), scr.last_status()
    a, scr = make_app(d, [ord("j"), ord("e")])
    assert open(os.path.join(d, ".kopiaignore")).read() == "keep\n#*.mkv\n"
    a, scr = make_app(d, [ord("j"), ord("e")])
    assert open(os.path.join(d, ".kopiaignore")).read() == "keep\n*.mkv\n"
    # e on a directory: no extension
    a, scr = make_app(d, [ord("e")])
    assert "no extension" in scr.last_status(), scr.last_status()
    # i on a file already covered by *.mkv -> already ignored
    a, scr = make_app(d, [ord("j"), ord("i")])
    assert "already ignored" in scr.last_status(), scr.last_status()
    shutil.rmtree(d)

    # 16. apparent/disk sizing: dirs are file bytes only (no dir's own
    # size); `a` toggles the displayed metric; cursor stays on the entry
    d = tempfile.mkdtemp()
    os.makedirs(os.path.join(d, "sub"))
    with open(os.path.join(d, "sub", "f.bin"), "wb") as f:
        f.write(b"x" * 5000)
    a, scr = make_app(d, [])
    assert a.entries[0].name == "sub"
    assert a.entries[0].size == 5000, a.entries[0].size
    assert a.entries[0].size_a == 5000
    st = os.stat(os.path.join(d, "sub", "f.bin"))
    assert a.entries[0].size_d == st.st_blocks * 512, a.entries[0].size_d
    # toggle: disk mode shows allocated bytes, cursor stays on the entry
    a, scr = make_app(d, [ord("a")])
    assert a.mode == "disk"
    assert "disk: disk" in scr.last_status(), scr.last_status()
    assert a.entries[0].size == st.st_blocks * 512
    assert a.cursor == 0
    # toggle back
    a, scr = make_app(d, [ord("a"), ord("a")])
    assert a.mode == "apparent" and a.entries[0].size == 5000
    shutil.rmtree(d)

    # 17. backup vs disk columns: ignored dirs count 0 in the backup
    # column; entering an ignored dir shows 0 B / 0.0% for everything
    d = tempfile.mkdtemp()
    with open(os.path.join(d, ".kopiaignore"), "w") as f:
        f.write("out/\n")
    os.makedirs(os.path.join(d, "out"))
    with open(os.path.join(d, "out", "big.bin"), "wb") as f:
        f.write(b"x" * 4000)
    with open(os.path.join(d, "keep.bin"), "wb") as f:
        f.write(b"y" * 1000)
    a, scr = make_app(d, [])
    names = [e.name for e in a.entries]
    assert names == ["keep.bin", ".kopiaignore", "out"], names
    out = a.entries[2]
    assert out.size == 4000 and out.bk == 0, (out.size, out.bk)
    orow = [ln for ln in scr.lines if ln[0] >= 3 and "out" in ln[2]]
    assert " 0 B" in orow[0][2] and "3.9 KiB" in orow[0][2], orow[0][2]
    assert "0.0%" in orow[0][2], orow[0][2]
    krow = [ln for ln in scr.lines if ln[0] >= 3 and "keep.bin" in ln[2]]
    assert "1000 B" in krow[0][2] and "99.5%" in krow[0][2], krow[0][2]
    # the total is the backup sum only (ignored bytes excluded)
    trow = [ln for ln in scr.lines if "total" in ln[2]]
    assert "1005 B" in trow[0][2], trow[0][2]
    # entering the ignored dir: everything shows 0 B / 0.0%
    a, scr = make_app(d, [ord("j"), ord("j"), ord("l")])
    assert a.path == os.path.join(d, "out"), a.path
    assert a.dir_ignored is True
    assert all(e.ignored for e in a.entries), a.entries
    brows = [ln for ln in scr.lines if 3 <= ln[0] <= 36 and "big.bin" in ln[2]]
    assert brows, scr.lines
    assert all(" 0 B" in ln[2] and "0.0%" in ln[2] for ln in brows), brows
    trow = [ln for ln in scr.lines if "total" in ln[2]]
    assert "0 B" in trow[-1][2], trow[-1][2]
    shutil.rmtree(d)

    # 18. pattern engine: gitignore semantics (negation, anchoring, dir-only)
    rules = [("/base", ["*.log", "!keep.log"])]
    assert kd.is_ignored("keep.log", "/base/keep.log", False, rules) is False
    assert kd.is_ignored("other.log", "/base/other.log", False, rules) is True
    # a leading slash anchors to the ignore file's own directory
    assert kd.pattern_matches("/foo", "foo", True, "foo") is True
    assert kd.pattern_matches("/foo", "foo", True, "a/foo") is False
    # a trailing slash matches directories only
    assert kd.pattern_matches("build/", "build", True, "build") is True
    assert kd.pattern_matches("build/", "build", False, "build") is False

    # 19. toggling an ignore rescans the tree: the backup column updates
    # and the cursor stays on the entry (the re-scan is force=True, so the
    # old cached sizes are gone; without C3 the row would keep 0 B)
    d = tempfile.mkdtemp()
    os.makedirs(os.path.join(d, "sub"))
    with open(os.path.join(d, "sub", "big.bin"), "wb") as f:
        f.write(b"x" * 4000)
    with open(os.path.join(d, ".kopiaignore"), "w") as f:
        f.write("sub/\n")
    a, scr = make_app(d, [], sel="sub")
    sub = [e for e in a.entries if e.name == "sub"][0]
    assert sub.ignored and sub.bk == 0, (sub.ignored, sub.bk)
    a.handle_key(ord("I"))  # comments out sub/ -> no longer ignored
    wait_scan(a)
    sub = [e for e in a.entries if e.name == "sub"][0]
    assert not sub.ignored and sub.bk == 4000, (sub.ignored, sub.bk)
    assert a.selected().name == "sub", a.selected()
    assert "#sub/" in open(os.path.join(d, ".kopiaignore")).read()
    shutil.rmtree(d)

    # 20. terminfo fallback for a stripped environment (running under sudo the
    # terminfo database path and a custom TERM can be lost, so curses would die
    # in setupterm()); uses a fake terminfo db, never the real HOME
    db = tempfile.mkdtemp()
    for t in ("xterm", "vt100"):
        os.makedirs(os.path.join(db, t[0]), exist_ok=True)
        open(os.path.join(db, t[0], t), "wb").close()
    saved = {k: os.environ.get(k) for k in ("TERM", "TERMINFO", "TERMINFO_DIRS")}
    try:
        os.environ.pop("TERMINFO", None)
        os.environ["TERMINFO_DIRS"] = db
        assert kd.terminfo_present("vt100", [db]) is True
        assert kd.terminfo_present("nope", [db]) is False
        # a TERM with no on-disk entry (a custom ssh terminal) picks a fallback
        assert kd.prepare_terminal("weird-custom-term") in kd.TERM_FALLBACKS
        # a present entry is preserved
        assert kd.prepare_terminal("vt100") == "vt100"
        # the system databases are now on the search path
        assert db in os.environ["TERMINFO_DIRS"].split(":")
        assert any(p in os.environ["TERMINFO_DIRS"] for p in kd.TERMINFO_DIRS)
        # is_term_error separates terminfo failures from real curses bugs
        assert kd.is_term_error(kd.curses.error("setupterm: no terminfo"))
        assert not kd.is_term_error(kd.curses.error("bad window"))

        # run_curses retries with a safe fallback TERM after a setupterm error,
        # then runs the app once the terminal resolves (fake wrapper: 1st fails,
        # 2nd returns). Only the fake db is on the path, so the fallback exists.
        seen = []

        def fake_wrapper(func, *a):
            seen.append(os.environ["TERM"])
            if len(seen) == 1:
                raise kd.curses.error("setupterm: could not find terminfo database")
            return "ran"

        real_wrapper = kd.curses.wrapper
        kd.curses.wrapper = fake_wrapper
        os.environ["TERM"] = "weird-custom-term"
        try:
            result = kd.run_curses(lambda s: None)
        finally:
            kd.curses.wrapper = real_wrapper
        assert result == "ran", result
        assert len(seen) == 2 and seen[0] == "weird-custom-term", seen
        assert seen[1] in kd.TERM_FALLBACKS, seen
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    shutil.rmtree(db)

    print("all checks passed")
    shutil.rmtree(root)


if __name__ == "__main__":
    main()
