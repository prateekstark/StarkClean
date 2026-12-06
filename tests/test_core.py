import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from starkclean import deleter, duplicates, scanner, suggestions  # noqa: E402


def write(root, rel, size, byte=b"a", age_days=0):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(byte * size)
    if age_days:
        t = time.time() - age_days * 86400
        os.utime(p, (t, t))
    return p


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="starkclean-test-")
        write(self.d, "a/one.bin", 2 << 20, b"x")
        write(self.d, "b/two.bin", 2 << 20, b"x")          # duplicate of one.bin
        write(self.d, "b/three.bin", 2 << 20, b"y")        # same size, different content
        write(self.d, "old/ancient.dat", 3 << 20, b"z", age_days=800)
        write(self.d, "proj/__pycache__/m.pyc", 2 << 20, b"p")
        write(self.d, "c/space name ü.txt", 10, b"t")
        os.link(os.path.join(self.d, "a/one.bin"), os.path.join(self.d, "a/hardlink.bin"))
        os.symlink("/etc", os.path.join(self.d, "link-to-etc"))

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_find_and_python_backends_agree(self):
        a = scanner.scan(self.d, use_find=False)
        b = scanner.scan(self.d, use_find=True)
        self.assertEqual(a.root.size, b.root.size)
        self.assertEqual(a.root.files, b.root.files)
        self.assertEqual(a.root.dirs, b.root.dirs)
        self.assertEqual(sorted(f.path() for f in a.files), sorted(f.path() for f in b.files))

    @unittest.skipIf(scanner._native is None, "C++ module not built (native/build.sh)")
    def test_native_matches_python(self):
        a = scanner.scan(self.d, backend="python")
        b = scanner.scan(self.d, backend="native")
        self.assertEqual((a.root.size, a.root.asize, a.root.files, a.root.dirs),
                         (b.root.size, b.root.asize, b.root.files, b.root.dirs))
        key = lambda f: (f.path(), f.asize, f.mtime, f.kind)  # noqa: E731
        self.assertEqual(sorted(map(key, a.files)), sorted(map(key, b.files)))
        self.assertEqual(sorted(a.errors), sorted(b.errors))
        n = b.find(os.path.join(self.d, "a"))
        self.assertIsInstance(n, scanner.Node)
        self.assertEqual(n.path(), os.path.join(self.d, "a"))

    def test_scan_totals_and_symlinks(self):
        r = scanner.scan(self.d)
        self.assertEqual(r.root.files, 8)  # 7 regular files + 1 symlink
        link = r.find(os.path.join(self.d, "link-to-etc"))
        self.assertEqual(link.kind, "l")   # symlinks are never followed
        self.assertIsNotNone(r.find(os.path.join(self.d, "c/space name ü.txt")))
        # hard link counted once: a/ holds one 2 MiB file on disk
        a = r.find(os.path.join(self.d, "a"))
        self.assertLess(a.size, 3 << 20)

    def test_duplicates_ignore_hardlinks(self):
        r = scanner.scan(self.d)
        groups = duplicates.find_duplicates(r.files, 1)
        self.assertEqual(len(groups), 1)
        names = sorted(os.path.basename(f.path()) for f in groups[0].files)
        self.assertEqual(len(names), 2)
        self.assertIn("two.bin", names)
        self.assertEqual(groups[0].wasted, 2 << 20)

    def test_duplicate_folders(self):
        t = os.path.join(self.d, "photos")
        for top in ("orig", "backup", "other"):
            write(t, f"{top}/2024/a.jpg", 1 << 20, b"1")
            write(t, f"{top}/2024/tiny.txt", 5, b"s")             # below min_size: still hashed
            write(t, f"{top}/2024/sub/b.jpg", 1 << 20, b"2")
            write(t, f"{top}/empty.log", 0)
            os.symlink("target", os.path.join(t, top, "ln"))
        # "other" differs only in the content of one small file, same sizes and names.
        write(t, "other/2024/tiny.txt", 5, b"q")
        write(t, "loose/2024/a.jpg", 1 << 20, b"1")                # same file, not same folder
        r = scanner.scan(self.d)
        files = duplicates.find_duplicates(r.files, 1 << 20)
        dirs = duplicates.find_duplicate_dirs(r.root, 1 << 20, duplicates.digests_of(files))
        self.assertEqual(len(dirs), 2)
        tops = sorted(sorted(os.path.relpath(d.path(), t) for d in g.dirs) for g in dirs)
        # orig == backup as a whole; their 2024/sub folders also match other/2024/sub.
        self.assertEqual(tops, [["backup", "orig"],
                                ["backup/2024/sub", "orig/2024/sub", "other/2024/sub"]])
        whole = next(g for g in dirs if len(g.dirs) == 2)
        self.assertEqual(whole.wasted, whole.dirs[0].size)
        # b.jpg copies all sit in duplicate folders: shown there, not as a file group.
        # a.jpg also has a copy in "loose", so its group stays.
        left = {g.files[0].name for g in duplicates.uncovered_groups(files, dirs)}
        self.assertIn("a.jpg", left)
        self.assertNotIn("b.jpg", left)
        # Auto-mark: one folder copy plus loose file copies, never nested, nothing kept twice.
        marks = duplicates.plan_marks(files, dirs)
        rel = sorted(os.path.relpath(n.path(), self.d) for n in marks)
        self.assertEqual(len([p for p in rel if p.endswith(("backup", "orig"))]), 1)
        self.assertFalse(any(p.endswith("/sub") and p.startswith(("photos/orig", "photos/backup"))
                             for p in rel))
        self.assertEqual(duplicates.reclaimable(files, dirs), sum(n.size for n in marks))
        # Deleting a file inside one copy invalidates that copy.
        node = r.find(os.path.join(t, "backup/2024/a.jpg"))
        scanner.remove_node(node)
        self.assertEqual([len(g.dirs) for g in duplicates.prune_dir_groups(dirs)], [3])

    def test_old_items(self):
        r = scanner.scan(self.d)
        files = scanner.old_items(r, 365, 1)
        self.assertEqual([f.name for f in files], ["ancient.dat"])

    def test_suggestions(self):
        r = scanner.scan(self.d)
        s = suggestions.build(r)
        self.assertTrue(any(x.node.name == "__pycache__" and x.risk == "safe" for x in s))

    def test_delete_updates_tree(self):
        r = scanner.scan(self.d)
        before = r.root.size
        node = r.find(os.path.join(self.d, "b"))
        deleter.delete_path(node.path(), permanent=True)
        scanner.remove_node(node)
        self.assertFalse(os.path.exists(os.path.join(self.d, "b")))
        self.assertEqual(r.root.size, before - node.size)
        self.assertIsNone(r.find(os.path.join(self.d, "b")))

    def test_files_sorted_largest_first(self):
        for backend in ("python", "find") + (("native",) if scanner._native else ()):
            r = scanner.scan(self.d, backend=backend)
            sizes = [f.asize for f in r.files]
            self.assertEqual(sizes, sorted(sizes, reverse=True), backend)
            self.assertEqual([f.name for f in scanner.large_files(r, 3 << 20)],
                             ["ancient.dat"], backend)

    def test_discard_matches_full_recompute(self):
        r = scanner.scan(self.d)
        node = r.find(os.path.join(self.d, "b"))
        scanner.remove_node(node)
        r.discard([node])
        incremental = {k: list(v) for k, v in r.types.items()}
        r.compute_summary()
        self.assertEqual(incremental, r.types)
        self.assertNotIn("two.bin", [f.name for f in r.top_files])

    def test_break_cycles(self):
        r = scanner.scan(self.d)
        node = r.find(os.path.join(self.d, "proj"))
        child = node.children[0]
        scanner.break_cycles(node)
        self.assertIsNone(child.parent)
        self.assertEqual(node.children, [])
        scanner.dispose(r)
        self.assertIsNone(r.root)

    def test_protection(self):
        for p in ("/", "/usr", "/usr/bin/ls", "/etc/passwd", os.path.expanduser("~"), "/home"):
            self.assertIsNotNone(deleter.protection_reason(p), p)
        self.assertIsNone(deleter.protection_reason(os.path.join(self.d, "a")))
        with self.assertRaises(deleter.DeleteError):
            deleter.delete_path("/usr", permanent=True)


if __name__ == "__main__":
    unittest.main()
