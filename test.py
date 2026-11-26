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


def make_app(root, keys, exclude_caches=False, **kwargs):
    scr = FakeScr()
    a = kd.App(scr, root, exclude_caches=exclude_caches, **kwargs)
    a._scan()
    wait_scan(a)
    for k in keys:
        a.draw()
        a.handle_key(k)
        wait_scan(a)
    a.draw()
    return a, scr


def wait_scan(a, deadline=20):
    t0 = time.time()
    while a.scanning and time.time() - t0 < deadline:
        time.sleep(0.02)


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
    a, scr = make_app(root, [ord("j"), ord("I")])
    assert open(os.path.join(root, ".kopiaignore")).read() == "# kopiadu\n#b.txt\n"
    assert "commented" in scr.last_status(), scr.last_status()
    # 4b. third press re-enables it
    a, scr = make_app(root, [ord("j"), ord("I")])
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
    a, scr = make_app(root, [ord("j"), ord("j"), ord("i")])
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
    # entries: a(5000), b.txt(2000), c.txt(100), x.log(10); j -> b.txt -> .txt
    a, scr = make_app(root, [ord("j"), ord("e")])
    assert open(os.path.join(root, ".kopiaignore")).read() == "# kopiadu\n*.log\nb.txt\n*.txt\n"

    # 7d. e again toggles the extension off
    a, scr = make_app(root, [ord("j"), ord("e")])
    assert open(os.path.join(root, ".kopiaignore")).read() == "# kopiadu\n*.log\nb.txt\n#*.txt\n"

    # 8. navigation: Enter into a/ (fresh entries, no stale parent), then back with cursor on a
    a, scr = make_app(root, [ord("l")])
    assert a.path == os.path.join(root, "a"), a.path
    assert [e.name for e in a.entries] == ["deep", "CACHEDIR.TAG"], a.entries
    a, scr = make_app(root, [ord("l"), ord("h")])
    assert a.path == root, a.path
    assert a.selected() and a.selected().name == "a", (a.cursor, a.entries)

    # 9. delete: confirm flow (relative path in notification)
    a, scr = make_app(root, [ord("j"), ord("d"), ord("y")])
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
    # totals line counts ignored
    assert any("ignored" in s for _, _, s, _ in scr.lines), scr.lines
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

    print("all checks passed")
    shutil.rmtree(root)


if __name__ == "__main__":
    main()
