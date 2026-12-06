"""Filesystem scanner (ncdu-style): builds an in-memory tree with disk usage."""

from operator import attrgetter
import concurrent.futures
import gc
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time

from .util import category_of

# Filesystems that never hold user data worth cleaning (virtual, RAM, network, images).
PSEUDO_FS = {
    "proc", "sysfs", "devtmpfs", "devpts", "tmpfs", "cgroup", "cgroup2", "securityfs",
    "pstore", "bpf", "debugfs", "tracefs", "configfs", "fusectl", "mqueue", "hugetlbfs",
    "autofs", "binfmt_misc", "efivarfs", "nsfs", "rpc_pipefs", "squashfs", "overlay",
    "ramfs", "fuse.portal", "fuse.gvfsd-fuse", "fuse.snapfuse", "nfs", "nfs4", "cifs",
    "smb3", "fuse.sshfs", "fuse.rclone", "selinuxfs", "erofs",
}
ALWAYS_SKIP = {"/proc", "/sys", "/dev", "/run"}

# Filesystems that hold real data, shown on the welcome screen.
REAL_FS = {"ext2", "ext3", "ext4", "btrfs", "xfs", "zfs", "f2fs", "vfat", "exfat", "ntfs",
           "ntfs3", "fuseblk", "jfs", "reiserfs", "bcachefs"}


class ScanCancelled(Exception):
    pass


# Optional C++ backend (native/walker.cpp). STARKCLEAN_NATIVE=0 disables it.
_native = None
if os.environ.get("STARKCLEAN_NATIVE", "1") != "0":
    try:
        from . import _native
    except ImportError:
        _native = None


class _NodeAPI:
    """Methods shared by the C-backed and pure-Python node classes."""

    __slots__ = ()

    @property
    def is_dir(self):
        return self.kind == "d"

    @property
    def items(self):
        return self.files + self.dirs

    def path(self):
        parts = []
        n = self
        while n.parent is not None:
            parts.append(n.name)
            n = n.parent
        if not parts:
            return n.name
        return os.path.join(n.name, *reversed(parts))

    def __repr__(self):
        return f"<Node {self.path()} {self.size}>"


if _native is not None:
    class Node(_native.NodeBase, _NodeAPI):
        """A file or directory, stored in a C struct. Root node's name is its absolute path.

        Fields: name, parent, kind ('d' dir, 'f' file, 'l' symlink, 'o' other), size (disk
        usage, hard links counted once), asize (apparent size), mtime, newest (newest mtime
        in subtree), children (list, or None for non-directories), files, dirs, ino, gone.
        """

        __slots__ = ()
else:
    class Node(_NodeAPI):
        """A file or directory. Root node's name is its absolute path."""

        __slots__ = ("name", "parent", "size", "asize", "mtime", "newest", "kind",
                     "children", "files", "dirs", "ino", "gone")

        def __init__(self, name, parent, kind):
            self.name = name
            self.parent = parent
            self.kind = kind          # 'd' dir, 'f' regular file, 'l' symlink, 'o' other
            self.size = 0             # disk usage (st_blocks * 512), hard links counted once
            self.asize = 0            # apparent size in bytes
            self.mtime = 0.0
            self.newest = 0.0         # newest mtime in subtree
            self.children = [] if kind == "d" else None
            self.files = 0
            self.dirs = 0
            self.ino = 0              # inode, set only for multiply-linked files
            self.gone = False


def default_backend():
    if _native is not None:
        return "native"
    return "find" if shutil.which("find") else "python"


_TAR_LIKE = {e for base in ("gz", "xz", "bz2", "zst") for e in (base, base.upper())}


class ScanStats:
    """Live counters read by the GUI while a scan runs."""

    def __init__(self):
        self.files = 0
        self.dirs = 0
        self.bytes = 0
        self.errors = 0
        self.current = ""
        self.started = time.time()


def ext_key(name):
    """Extension used for the file-type summary ("" if none, "tar" for .tar.gz etc.).

    Must match extension_of() in native/walker.cpp.
    """
    i = name.rfind(".")
    if i <= 0:
        return ""
    ext = name[i + 1:]
    if ext in _TAR_LIKE and name[:i].lower().endswith(".tar"):
        return "tar"
    return ext


_by_size = attrgetter("asize")


class ScanResult:
    """A finished scan. Invariant: `files` (regular files) is sorted by apparent size,
    largest first, so size-threshold queries stop early. Deleted nodes stay in `files`
    with gone=True and are skipped by every query."""

    def __init__(self, root, files, errors, skipped, duration, one_fs, by_ext=None,
                 files_sorted=False):
        self.root = root
        self.files = files          # regular file nodes, largest first
        self.errors = errors        # [(path, message)]
        self.skipped = skipped      # [(path, reason)]
        self.duration = duration
        self.one_fs = one_fs
        self.types = {}
        self.top_files = []
        self.seen_inodes = set()
        self.prune = set()
        self.backend = "python"
        self.timings = {}
        if not files_sorted:
            self.files.sort(key=_by_size, reverse=True)
        if by_ext is None:
            self.compute_summary()
        else:
            self.by_ext = by_ext
            self._refresh_types()

    def compute_summary(self):
        """Recompute the per-extension summary from scratch (after a graft)."""
        self.files = files = [f for f in self.files if not f.gone]
        by_ext = {}
        get = by_ext.get
        for f in files:
            ext = ext_key(f.name)
            t = get(ext)
            if t is None:
                by_ext[ext] = [f.size, 1]
            else:
                t[0] += f.size
                t[1] += 1
        self.by_ext = by_ext
        self._refresh_types()

    def discard(self, nodes):
        """Update the summary after `nodes` (already detached by remove_node) were deleted.

        Costs O(size of the deleted subtrees), not O(all files)."""
        by_ext = self.by_ext
        for node in nodes:
            for n in iter_subtree(node):
                if n.kind == "f":
                    t = by_ext.get(ext_key(n.name))
                    if t is not None:
                        t[0] -= n.size
                        t[1] -= 1
        for ext in [e for e, t in by_ext.items() if t[1] <= 0]:
            del by_ext[ext]
        self._refresh_types()

    def _refresh_types(self):
        types = {}
        for ext, (size, count) in self.by_ext.items():
            cat = category_of("x." + ext) if ext else "Other"
            t = types.get(cat)
            if t is None:
                types[cat] = [size, count]
            else:
                t[0] += size
                t[1] += count
        self.types = types
        top = []
        for f in self.files:
            if not f.gone:
                top.append(f)
                if len(top) == 12:
                    break
        self.top_files = top

    def find(self, path):
        """Return the node for an absolute path, or None if outside the scan."""
        root = self.root
        rp = root.name.rstrip("/") or "/"
        path = os.path.normpath(path)
        if path == rp:
            return root
        prefix = rp if rp == "/" else rp + "/"
        if not path.startswith(prefix):
            return None
        node = root
        for part in path[len(prefix):].split("/"):
            if node.children is None:
                return None
            for c in node.children:
                if c.name == part:
                    node = c
                    break
            else:
                return None
        return node


_OCT = re.compile(r"\\([0-7]{3})")


def read_mounts():
    """Return {mountpoint: fstype} from /proc/self/mounts."""
    mounts = {}
    try:
        with open("/proc/self/mounts", encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 3:
                    mp = _OCT.sub(lambda m: chr(int(m.group(1), 8)), parts[1])
                    mounts[mp] = parts[2]
    except OSError:
        pass
    return mounts


def real_mounts():
    """Mounted filesystems that hold real data: [(mountpoint, fstype, total, used, free)]."""
    out = []
    seen = set()
    for mp, fs in sorted(read_mounts().items()):
        if fs not in REAL_FS or mp.startswith(("/snap/", "/boot/efi", "/var/snap/")):
            continue
        try:
            st = os.statvfs(mp)
            dev = os.stat(mp).st_dev
        except OSError:
            continue
        if dev in seen:
            continue
        seen.add(dev)
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        used = total - st.f_bfree * st.f_frsize
        if total > 0:
            out.append((mp, fs, total, used, free))
    return out


FIND_FMT = "%y\\0%D\\0%i\\0%n\\0%s\\0%b\\0%T@\\0%P\\0"


def _glob_escape(p):
    return "".join("\\" + ch if ch in "\\*?[]" else ch for ch in p)


def scan(root_path, stats=None, cancel=None, one_fs=False, workers=None, use_find=True,
         backend=None):
    """Scan root_path and return a ScanResult. Never follows symlinks.

    The top two levels are listed in Python; each deeper subtree is walked by a
    separate `find` process (parallel I/O, no GIL), whose output is parsed here.
    """
    stats = stats or ScanStats()
    t0 = time.time()
    root_path = os.path.abspath(os.path.expanduser(root_path))
    st = os.stat(root_path)
    if not stat.S_ISDIR(st.st_mode):
        raise NotADirectoryError(root_path)
    mounts = read_mounts()
    if backend is None:
        backend = default_backend() if use_find else "python"
    if backend == "native":
        if _native is None:
            raise RuntimeError("native backend not built (run native/build.sh)")
        return _scan_native(root_path, st, mounts, stats, cancel, one_fs, workers, t0)
    use_find = backend == "find"

    root = Node(root_path, None, "d")
    root.mtime = root.newest = st.st_mtime
    root.size = st.st_blocks * 512
    root.asize = st.st_size

    order = [root]
    files = []
    errors = []
    skipped = []
    seen_inodes = set()
    inode_lock = threading.Lock()
    S_ISDIR, S_ISREG, S_ISLNK = stat.S_ISDIR, stat.S_ISREG, stat.S_ISLNK

    def cancelled():
        return cancel is not None and cancel.is_set()

    def add_error(path, msg):
        stats.errors += 1
        if len(errors) < 5000:
            errors.append((path, msg))

    def account_hardlink(n, dev, ino):
        n.ino = ino
        key = (dev, ino)
        with inode_lock:
            if key in seen_inodes:
                n.size = 0  # hard link: count disk usage only once
            else:
                seen_inodes.add(key)

    def add_file(d, n):
        d.children.append(n)
        d.size += n.size
        d.asize += n.asize
        d.files += 1
        if n.mtime > d.newest:
            d.newest = n.mtime

    def list_dir(d, path, dev):
        """List one directory in Python. Returns [(node, path, dev)] of subdirectories."""
        stats.current = path
        subdirs = []
        try:
            it = os.scandir(path)
        except OSError as e:
            add_error(path, e.strerror or str(e))
            return subdirs
        base = path if path.endswith("/") else path + "/"
        local_files = []
        nbytes = 0
        with it:
            for e in it:
                try:
                    s = e.stat(follow_symlinks=False)
                except OSError as ex:
                    add_error(base + e.name, ex.strerror or str(ex))
                    continue
                mode = s.st_mode
                if S_ISDIR(mode):
                    full = base + e.name
                    if full in ALWAYS_SKIP:
                        skipped.append((full, "system virtual folder"))
                        continue
                    if s.st_dev != dev:
                        fs = mounts.get(full)
                        if one_fs or fs in PSEUDO_FS:
                            skipped.append((full, f"mount point ({fs or 'other filesystem'})"))
                            continue
                    c = Node(e.name, d, "d")
                    c.mtime = c.newest = s.st_mtime
                    c.size = s.st_blocks * 512
                    c.asize = s.st_size
                    d.children.append(c)
                    order.append(c)  # parent was appended earlier: order stays pre-order
                    stats.dirs += 1
                    subdirs.append((c, full, s.st_dev))
                else:
                    kind = "f" if S_ISREG(mode) else ("l" if S_ISLNK(mode) else "o")
                    n = Node(e.name, d, kind)
                    n.mtime = n.newest = s.st_mtime
                    n.asize = s.st_size
                    n.size = s.st_blocks * 512
                    if kind == "f" and s.st_nlink > 1:
                        account_hardlink(n, s.st_dev, s.st_ino)
                    add_file(d, n)
                    nbytes += n.size
                    if kind == "f":
                        local_files.append(n)
        files.extend(local_files)
        stats.files += len(local_files)
        stats.bytes += nbytes
        return subdirs

    # Mount points under the root that must not be entered.
    prune = _prune_set(root_path, mounts, one_fs, st.st_dev)

    def find_job(d, path):
        """Walk one subtree with find(1) and attach the results under node d."""
        if cancelled():
            return
        stats.current = path
        inner = [m for m in prune if m.startswith(path + "/")]
        cmd = ["find", path]
        if inner:
            cmd.append("(")
            for i, m in enumerate(sorted(inner)):
                if i:
                    cmd.append("-o")
                cmd += ["-path", _glob_escape(m)]
            cmd += [")", "-prune", "-o"]
        cmd += ["-printf", FIND_FMT]
        for m in inner:
            if os.path.isdir(m):
                skipped.append((m, f"mount point ({mounts.get(m, 'other filesystem')})"))
        with tempfile.TemporaryFile() as err:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err,
                                    stdin=subprocess.DEVNULL)
            dirs = {b"": d}
            leftover = b""
            local_files = []
            nfiles = nbytes = 0
            dirs_get = dirs.get
            out = proc.stdout
            while True:
                if cancelled():
                    proc.kill()
                    break
                chunk = out.read1(1 << 20)
                if not chunk:
                    break
                fields = (leftover + chunk).split(b"\0")
                last = fields.pop()
                complete = len(fields) - len(fields) % 8
                leftover = b"\0".join(fields[complete:] + [last])
                it = iter(fields[:complete])
                for y, D, ino, nl, s, b, T, P in zip(it, it, it, it, it, it, it, it):
                    if not P:
                        continue
                    par, _, name = P.rpartition(b"/")
                    parent = dirs_get(par)
                    if parent is None:
                        continue
                    name = name.decode("utf-8", "surrogateescape")
                    if y == b"d":
                        c = Node(name, parent, "d")
                        c.size = int(b) * 512
                        c.asize = int(s)
                        c.mtime = c.newest = float(T)
                        parent.children.append(c)
                        order.append(c)
                        dirs[P] = c
                        stats.dirs += 1
                        continue
                    kind = "f" if y == b"f" else ("l" if y == b"l" else "o")
                    n = Node(name, parent, kind)
                    n.size = int(b) * 512
                    n.asize = int(s)
                    n.mtime = n.newest = float(T)
                    if kind == "f":
                        if nl != b"1":
                            account_hardlink(n, int(D), int(ino))
                        local_files.append(n)
                    add_file(parent, n)
                    nfiles += 1
                    nbytes += n.size
                stats.files += nfiles
                stats.bytes += nbytes
                nfiles = nbytes = 0
            out.close()
            proc.wait()
            files.extend(local_files)
            err.seek(0)
            for line in err.read().decode("utf-8", "replace").splitlines():
                if line.startswith("find: "):
                    msg = line[6:]
                    if msg.startswith(("\u2018", "'")):
                        q = msg.find("\u2019" if msg[0] == "\u2018" else "'", 1)
                        if q > 0:
                            add_error(msg[1:q], msg[q + 1:].lstrip(": ").strip())
                            continue
                    add_error(path, msg)

    if use_find and shutil.which("find"):
        # Expand two levels in Python to get enough independent subtrees.
        level1 = list_dir(root, root_path, st.st_dev)
        jobs = []
        for c, full, dev in level1:
            if cancelled():
                break
            jobs.extend(list_dir(c, full, dev))
        jobs.sort(key=lambda j: j[1])
        nworkers = workers or min(8, max(2, os.cpu_count() or 4))
        with concurrent.futures.ThreadPoolExecutor(nworkers) as pool:
            futures = [pool.submit(find_job, c, full) for c, full, _dev in jobs]
            for fu in futures:
                try:
                    fu.result()
                except Exception as ex:  # keep going: report as an error
                    add_error(root_path, str(ex))
    else:
        stack = [(root, root_path, st.st_dev)]
        while stack:
            if cancelled():
                break
            stack.extend(list_dir(*stack.pop()))
    if cancelled():
        raise ScanCancelled()

    # Post-order aggregation: `order` is pre-order, so reversed visits children first.
    for d in reversed(order):
        p = d.parent
        if p is None:
            continue
        p.size += d.size
        p.asize += d.asize
        p.files += d.files
        p.dirs += d.dirs + 1
        if d.newest > p.newest:
            p.newest = d.newest

    res = ScanResult(root, files, errors, skipped, time.time() - t0, one_fs)
    res.backend = backend
    res.seen_inodes = seen_inodes
    res.prune = prune
    return res


def _scan_native(root_path, st, mounts, stats, cancel, one_fs, workers, t0):
    """Walk with the C++ extension: parallel openat/fstatat, tree built in C."""
    prune = _prune_set(root_path, mounts, one_fs, st.st_dev)
    threads = workers or min(32, max(4, (os.cpu_count() or 4) * 2))
    walker = _native.Walker(root_path, sorted(prune), one_fs, threads, Node)
    done = threading.Event()

    def poll():
        while not done.wait(0.1):
            (stats.files, stats.dirs, stats.bytes, stats.errors,
             stats.current) = walker.progress()
            if cancel is not None and cancel.is_set():
                walker.cancel()

    poller = threading.Thread(target=poll, daemon=True)
    poller.start()
    # The C++ side creates millions of GC-tracked nodes at once. A collection during or
    # right after that walks all of them (~0.5 s) and can never free any, so pause the
    # GC for the build and then freeze the new tree out of future collections.
    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        root, files, errors, skipped, links, by_ext = walker.run()
    finally:
        gc.freeze()
        if gc_was_enabled:
            gc.enable()
        done.set()
        poller.join()
    if root is None or (cancel is not None and cancel.is_set()):
        raise ScanCancelled()
    skipped = [(p, "system virtual folder" if p in ALWAYS_SKIP else
                f"mount point ({mounts.get(p, 'other filesystem')})") for p in skipped]
    res = ScanResult(root, files, errors, skipped, time.time() - t0, one_fs, by_ext=by_ext,
                     files_sorted=True)
    res.backend = "native"
    res.timings = walker.timings()
    res.seen_inodes = links
    res.prune = prune
    return res


def _prune_set(root_path, mounts, one_fs, root_dev):
    """Mount points below root_path that a scan must not enter."""
    base = root_path.rstrip("/") + "/"
    prune = set()
    for mp, fs in mounts.items():
        if mp == root_path or not mp.startswith(base):
            continue
        if mp in ALWAYS_SKIP or fs in PSEUDO_FS:
            prune.add(mp)
        elif one_fs:
            try:
                if os.stat(mp).st_dev != root_dev:
                    prune.add(mp)
            except OSError:
                prune.add(mp)
    prune.update(p for p in ALWAYS_SKIP if p.startswith(base))
    return prune


def unreadable_dirs(result):
    """Directory nodes that could not be listed (they have no children in the tree)."""
    out = []
    seen = set()
    for path, _msg in result.errors:
        n = result.find(path)
        if n is not None and n.is_dir and not n.children and not n.gone and id(n) not in seen:
            seen.add(id(n))
            out.append(n)
    return out


class AuthCancelled(Exception):
    pass


FIND_FMT_FULL = FIND_FMT.replace("%P", "%p")


def graft(result, targets, as_admin=True, stats=None, cancel=None):
    """Read directories the first scan could not list and attach them to the tree.

    With as_admin, find(1) runs through pkexec: the user gets one password prompt and
    only the read-only `find` command runs as root. Returns the number of folders read.
    Raises AuthCancelled if authorization was refused.
    """
    stats = stats or ScanStats()
    targets = [t for t in targets if t.is_dir and not t.gone]
    if not targets:
        return 0
    find_bin = shutil.which("find") or "/usr/bin/find"
    paths = [t.path() for t in targets]
    starts = {os.fsencode(p): t for p, t in zip(paths, targets)}
    inner = sorted(m for m in result.prune if any(m.startswith(p.rstrip("/") + "/")
                                                  for p in paths))
    cmd = (["pkexec", find_bin] if as_admin else [find_bin]) + paths
    if inner:
        cmd.append("(")
        for i, m in enumerate(inner):
            if i:
                cmd.append("-o")
            cmd += ["-path", _glob_escape(m)]
        cmd += [")", "-prune", "-o"]
    cmd += ["-printf", FIND_FMT_FULL]

    before = {id(t): (t.size, t.asize, t.files, t.dirs) for t in targets}
    new_dirs = []
    new_files = []
    dirs = dict(starts)
    with tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err,
                                stdin=subprocess.DEVNULL)
        out = proc.stdout
        leftover = b""
        try:
            while True:
                if cancel is not None and cancel.is_set():
                    break  # closing the pipe makes the root-owned find exit (SIGPIPE)
                chunk = out.read1(1 << 20)
                if not chunk:
                    break
                fields = (leftover + chunk).split(b"\0")
                last = fields.pop()
                complete = len(fields) - len(fields) % 8
                leftover = b"\0".join(fields[complete:] + [last])
                it = iter(fields[:complete])
                for y, D, ino, nl, s, b, T, P in zip(it, it, it, it, it, it, it, it):
                    if P in starts:
                        continue
                    par, _, name = P.rpartition(b"/")
                    parent = dirs.get(par or b"/")
                    if parent is None:
                        continue
                    name = name.decode("utf-8", "surrogateescape")
                    kind = "d" if y == b"d" else ("f" if y == b"f" else
                                                  ("l" if y == b"l" else "o"))
                    n = Node(name, parent, kind)
                    n.size = int(b) * 512
                    n.asize = int(s)
                    n.mtime = n.newest = float(T)
                    parent.children.append(n)
                    if kind == "d":
                        dirs[P] = n
                        new_dirs.append(n)
                        stats.dirs += 1
                        continue
                    if kind == "f" and nl != b"1":
                        n.ino = int(ino)
                        key = (int(D), n.ino)
                        if key in result.seen_inodes:
                            n.size = 0
                        else:
                            result.seen_inodes.add(key)
                    parent.size += n.size
                    parent.asize += n.asize
                    parent.files += 1
                    if n.mtime > parent.newest:
                        parent.newest = n.mtime
                    if kind == "f":
                        new_files.append(n)
                    stats.files += 1
                    stats.bytes += n.size
                    stats.current = par.decode("utf-8", "replace")
        finally:
            out.close()
            rc = proc.wait()
        err.seek(0)
        err_text = err.read().decode("utf-8", "replace")

    if as_admin and rc in (126, 127) and not new_dirs and not new_files:
        raise AuthCancelled(err_text.strip() or "Authorization was cancelled.")

    # Aggregate the new subtrees (pre-order list, so reversed = children first) ...
    for d in reversed(new_dirs):
        p = d.parent
        p.size += d.size
        p.asize += d.asize
        p.files += d.files
        p.dirs += d.dirs + 1
        if d.newest > p.newest:
            p.newest = d.newest
    # ... then push each target's growth up to its ancestors.
    for t in targets:
        s0, a0, f0, d0 = before[id(t)]
        ds, da, df, dd = t.size - s0, t.asize - a0, t.files - f0, t.dirs - d0
        a = t.parent
        while a is not None:
            a.size += ds
            a.asize += da
            a.files += df
            a.dirs += dd
            if t.newest > a.newest:
                a.newest = t.newest
            a = a.parent

    done = {os.path.normpath(p) for p in paths}
    result.errors = [(p, m) for p, m in result.errors if os.path.normpath(p) not in done]
    for line in err_text.splitlines():
        if line.startswith("find: "):
            msg = line[6:]
            if msg.startswith(("\u2018", "'")):
                q = msg.find("\u2019" if msg[0] == "\u2018" else "'", 1)
                if q > 0:
                    result.errors.append((msg[1:q], msg[q + 1:].lstrip(": ").strip()))
    result.files.extend(new_files)
    result.files.sort(key=_by_size, reverse=True)  # nearly sorted: Timsort merges quickly
    result.compute_summary()
    return len(targets)


def iter_subtree(node):
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        if n.children:
            stack.extend(n.children)


def remove_node(node):
    """Detach a deleted node from the tree and update ancestor totals."""
    p = node.parent
    if p is None or node.gone:
        return
    try:
        p.children.remove(node)
    except ValueError:
        return
    if node.is_dir:
        files, dirs = node.files, node.dirs + 1
    else:
        files, dirs = 1, 0
    a = p
    while a is not None:
        a.size -= node.size
        a.asize -= node.asize
        a.files -= files
        a.dirs -= dirs
        a = a.parent
    for n in iter_subtree(node):
        n.gone = True


def break_cycles(node):
    """Detach a subtree's parent/children links so reference counting frees it.

    Nodes point both ways, so a dropped tree is a large reference cycle that only the
    cyclic GC could free, in one long pause. Cut top-down instead: each step frees one
    folder's files. Safe to run in a background thread (the GIL is released between steps)
    as long as nothing else walks the subtree.
    """
    stack = [node]
    while stack:
        n = stack.pop()
        kids = n.children
        if kids:
            n.children = [] if n.kind == "d" else None
            stack.extend(k for k in kids if k.kind == "d")
            del kids
        n.parent = None


def dispose(result):
    """Free a whole ScanResult without a long garbage-collector pause."""
    root = result.root
    result.files = []
    result.top_files = []
    result.root = None
    if root is not None:
        break_cycles(root)


def old_items(result, days, min_size, folders=False, limit=20000):
    """Files (or top-most folders) whose content has not changed for `days` days."""
    cutoff = time.time() - days * 86400
    if not folders:
        out = []
        for f in result.files:  # largest first: stop at the size threshold
            if f.asize < min_size:
                break
            if f.mtime < cutoff and not f.gone:
                out.append(f)
                if len(out) >= limit:
                    break
        return out
    out = []
    stack = [c for c in result.root.children if c.is_dir]
    while stack:
        d = stack.pop()
        if d.newest < cutoff:
            if d.size >= min_size:
                out.append(d)
            continue
        stack.extend(c for c in d.children if c.is_dir)
    out.sort(key=lambda n: n.size, reverse=True)
    return out[:limit]


def large_files(result, min_size, limit=20000):
    out = []
    for f in result.files:  # largest first: stop at the size threshold
        if f.asize < min_size:
            break
        if not f.gone:
            out.append(f)
            if len(out) >= limit:
                break
    return out
