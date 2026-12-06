"""Exact duplicate detection: size -> head+tail hash -> full BLAKE2 hash.

Duplicate folders: folders whose whole content (names, file contents, subfolders) is
identical. A cheap structural signature (names + sizes) picks candidates without reading
anything; candidates are then confirmed by hashing every file inside them.

Hashing runs on several threads at once (SSDs serve parallel reads much faster): in the
C++ Hasher when the native module is built, else in a Python thread pool with hashlib.
Both give the same BLAKE2b-160 digests.
"""

import concurrent.futures
import hashlib
import os
import threading
from collections import defaultdict

from .scanner import ScanCancelled, _native

PARTIAL = 64 * 1024
CHUNK = 1024 * 1024
WORKERS = min(8, max(2, os.cpu_count() or 4))


class DupGroup:
    __slots__ = ("size", "files", "digest")

    def __init__(self, size, files, digest):
        self.size = size
        self.files = files
        self.digest = digest

    @property
    def wasted(self):
        return self.size * (len(self.files) - 1)


class DirGroup:
    """Folders with identical content. `stamp` records each folder's (asize, files) at
    detection time, so a later deletion inside one copy invalidates it."""
    __slots__ = ("dirs", "digest", "stamp")

    def __init__(self, dirs, digest):
        self.dirs = dirs
        self.digest = digest
        self.stamp = {id(d): (d.asize, d.files) for d in dirs}

    @property
    def size(self):
        return max(d.asize for d in self.dirs)

    @property
    def wasted(self):
        # Disk usage counts hard links once, so copies that are hard-linked trees waste ~0.
        sizes = [d.size for d in self.dirs]
        return sum(sizes) - max(sizes)

    @property
    def files(self):
        return self.dirs[0].files


def _check(cancel):
    if cancel is not None and cancel.is_set():
        raise ScanCancelled()


def _partial_hash(path, size, cancel):
    """Hash of the first and last 64 KiB (the whole file if it is small)."""
    _check(cancel)
    h = hashlib.blake2b(digest_size=20)
    with open(path, "rb", buffering=0) as f:
        h.update(f.read(PARTIAL))
        if size > 2 * PARTIAL:
            f.seek(size - PARTIAL)
            h.update(f.read(PARTIAL))
        elif size > PARTIAL:
            h.update(f.read())
    return h.digest()


def _full_hash(path, cancel, progress_bytes):
    h = hashlib.blake2b(digest_size=20)
    buf = bytearray(CHUNK)
    view = memoryview(buf)
    with open(path, "rb", buffering=0) as f:
        while True:
            _check(cancel)
            n = f.readinto(buf)
            if not n:
                break
            h.update(view[:n])
            progress_bytes(n)
    return h.digest()


def _hash_many(files, partial, progress=None, cancel=None, label="", workers=WORKERS):
    """Digests of `files` (None where unreadable), in order. partial: head+tail only."""
    if not files:
        return []
    paths = [f.path() for f in files]
    sizes = [f.asize for f in files]
    total = max(1, sum(min(s, 2 * PARTIAL) for s in sizes) if partial else sum(sizes))
    if _native is not None:
        h = _native.Hasher(paths, sizes, partial, workers)
        stop = threading.Event()

        def poll():
            while not stop.wait(0.1):
                if cancel is not None and cancel.is_set():
                    h.cancel()
                if progress:
                    progress(min(h.progress() / total, 1.0), label)
        t = threading.Thread(target=poll, daemon=True)
        t.start()
        try:
            return h.run()
        except InterruptedError:
            raise ScanCancelled() from None
        finally:
            stop.set()
            t.join()

    lock = threading.Lock()
    done = [0]

    def add_bytes(n):
        with lock:
            done[0] += n

    def work(i):
        try:
            if partial:
                d = _partial_hash(paths[i], sizes[i], cancel)
                add_bytes(min(sizes[i], 2 * PARTIAL))
            else:
                d = _full_hash(paths[i], cancel, add_bytes)
        except OSError:
            d = None
        if progress:
            progress(min(done[0] / total, 1.0), label or paths[i])
        return d

    pool = concurrent.futures.ThreadPoolExecutor(workers)
    try:
        return list(pool.map(work, range(len(paths))))
    finally:
        # On cancel, drop queued work instead of hashing it.
        pool.shutdown(wait=True, cancel_futures=True)


def find_duplicates(files, min_size=1, progress=None, cancel=None, workers=WORKERS):
    """Return DupGroups of byte-identical regular files, largest waste first.

    progress(fraction, message) is called from worker threads.
    """
    by_size = defaultdict(list)
    min_size = max(1, min_size)
    for f in files:
        if f.asize >= min_size and not f.gone and f.kind == "f":
            by_size[f.asize].append(f)

    candidates = []
    for size, lst in by_size.items():
        if len(lst) < 2:
            continue
        # Hard links share an inode: they are the same file, not duplicates.
        uniq = {}
        for f in lst:
            uniq.setdefault(f.ino or id(f), f)
        if len(uniq) > 1:
            candidates.append((size, list(uniq.values())))
    if not candidates:
        return []

    # Stage 1: head+tail hash of every candidate.
    jobs = [f for _size, lst in candidates for f in lst]
    keys = _hash_many(jobs, True, progress, cancel,
                      f"Comparing starts and ends of {len(jobs):,} files…", workers)
    partial = defaultdict(list)
    for f, key in zip(jobs, keys):
        if key is not None:
            partial[(f.asize, key)].append(f)

    # Stage 2: full hash where size and head+tail all match.
    groups = []
    full_jobs = []
    for (size, key), same in partial.items():
        if len(same) < 2:
            continue
        if size <= 2 * PARTIAL:
            groups.append(DupGroup(size, same, key))  # head+tail covered the whole file
        else:
            full_jobs.extend(same)
    full_jobs.sort(key=lambda f: f.asize, reverse=True)  # big files first: better balance
    digests = _hash_many(full_jobs, False, progress, cancel,
                         f"Comparing {len(full_jobs):,} files in full…", workers)
    full = defaultdict(list)
    for f, digest in zip(full_jobs, digests):
        if digest is not None:
            full[(f.asize, digest)].append(f)
    for (size, digest), dup in full.items():
        if len(dup) > 1:
            groups.append(DupGroup(size, dup, digest))

    for g in groups:
        g.files.sort(key=lambda f: f.mtime)
    groups.sort(key=lambda g: g.wasted, reverse=True)
    return groups


_MASK = (1 << 64) - 1


def _structural_sigs(root, skip, cancel):
    """id(dir) -> signature of its names, kinds and sizes (None if anything inside could
    not be read). Order-independent sum of entry hashes: no per-folder sort."""
    sigs = {}
    stack = [(root, False)]
    n_done = 0
    while stack:
        node, done = stack.pop()
        if not done:
            stack.append((node, True))
            for c in node.children or ():
                if c.kind == "d" and not c.gone:
                    stack.append((c, False))
            continue
        n_done += 1
        if n_done % 4096 == 0:
            _check(cancel)
        if id(node) in skip:
            sigs[id(node)] = None
            continue
        acc = 0
        count = 0
        ok = True
        for c in node.children or ():
            if c.gone:
                continue
            if c.kind == "d":
                s = sigs[id(c)]
                if s is None:
                    ok = False
                    break
            else:
                s = c.asize
            acc = (acc + hash((c.name, c.kind, s))) & _MASK
            count += 1
        sigs[id(node)] = hash((acc, count)) if ok else None
    return sigs


def _subtree_files(d):
    st = [d]
    while st:
        n = st.pop()
        for c in n.children or ():
            if c.gone:
                continue
            if c.kind == "d":
                st.append(c)
            elif c.kind == "f":
                yield c


def _group_dirs(by_sig, sigs, known, content, cancel):
    """Group candidate folders by a hash of their entries' names, kinds and digests."""

    def content_sig(d):
        entries = []
        for c in d.children:
            if c.gone:
                continue
            if c.kind == "d":
                s = content[id(c)]
            elif c.kind == "f":
                s = known.get(id(c))
            elif c.kind == "l":
                try:
                    s = os.readlink(c.path()).encode("utf-8", "surrogateescape")
                except OSError:
                    s = None
            else:
                s = b""
            if s is None:
                return None
            entries.append((c.name, c.kind, s))
        entries.sort()
        h = hashlib.blake2b(digest_size=20)
        for name, kind, s in entries:
            h.update(name.encode("utf-8", "surrogateescape"))
            h.update(b"\0" + kind.encode() + b"\0")
            h.update(s)
            h.update(b"\0")
        return h.digest()

    _check(cancel)
    by_content = defaultdict(list)
    for lst in by_sig.values():
        if len(lst) < 2:
            continue
        for d in lst:
            # Children before parents, without recursion (trees can be deep).
            st = [d]
            order = []
            while st:
                n = st.pop()
                if id(n) in content:
                    continue
                order.append(n)
                st.extend(c for c in n.children if c.kind == "d" and not c.gone)
            for n in reversed(order):
                if id(n) not in content:
                    content[id(n)] = content_sig(n)
            s = content[id(d)]
            if s is not None:
                by_content[(sigs[id(d)], s)].append(d)
    return by_content


def find_duplicate_dirs(root, min_size=1, known=None, skip=(), progress=None, cancel=None,
                        workers=WORKERS):
    """Return DirGroups of folders with byte-identical content, largest waste first.

    Only the outermost duplicates are reported: if A and B are identical, A/x and B/x are
    not listed again (they show inside A and B). `known` maps id(file) -> content digest
    for files already hashed (see digests_of); `skip` holds ids of unreadable folders.
    """
    min_size = max(1, min_size)
    skip = set(skip)
    sigs = _structural_sigs(root, skip, cancel)

    by_sig = defaultdict(list)
    stack = [root]
    while stack:
        n = stack.pop()
        for c in n.children or ():
            if c.kind == "d" and not c.gone:
                stack.append(c)
        s = sigs.get(id(n))
        if s is not None and n.files > 0 and n.asize >= min_size:
            by_sig[s].append(n)
    cand = {id(d): s for s, lst in by_sig.items() if len(lst) > 1 for d in lst}
    if not cand:
        return []

    # Files under the outermost candidates (nested candidates are inside them).
    tops = [d for lst in by_sig.values() if len(lst) > 1 for d in lst
            if id(d.parent) not in cand]
    known = dict(known or {})
    jobs = []
    for top in tops:
        st = [top]
        while st:
            n = st.pop()
            for c in n.children or ():
                if c.gone:
                    continue
                if c.kind == "d":
                    st.append(c)
                elif c.kind == "f" and id(c) not in known:
                    if c.asize == 0:
                        known[id(c)] = b""
                    else:
                        jobs.append(c)

    def run(files, partial, label):
        for f, d in zip(files, _hash_many(files, partial, progress, cancel, label, workers)):
            # Up to 2*PARTIAL head+tail covers the whole file: it is the content hash.
            known[id(f)] = d if d is None or not partial or f.asize <= 2 * PARTIAL \
                else b"~" + d

    # Pass 1: head+tail of every file. Pass 2: full hash, only in folders still matching.
    run(jobs, True, f"Comparing {len(jobs):,} files in candidate folders…")
    content = {}
    by_content = _group_dirs(by_sig, sigs, known, content, cancel)
    big = [f for g in by_content.values() if len(g) > 1 for d in g
           for f in _subtree_files(d) if (known.get(id(f)) or b"")[:1] == b"~"]
    big = list({id(f): f for f in big}.values())
    if big:
        run(big, False, f"Verifying {len(big):,} files in matching folders…")
        content = {}
        by_content = _group_dirs(by_sig, sigs, known, content, cancel)

    groups = [g for g in by_content.values() if len(g) > 1]
    group_of = {id(d): i for i, g in enumerate(groups) for d in g}
    out = []
    for i, g in enumerate(groups):
        parents = [group_of.get(id(d.parent)) for d in g]
        # Implied by an identical parent pair: shown inside the parents' group instead.
        if parents[0] is not None and all(p == parents[0] for p in parents) and \
                len({id(d.parent) for d in g}) == len(g):
            continue
        dg = DirGroup(sorted(g, key=lambda d: d.newest), content[id(g[0])])
        if dg.wasted > 0:
            out.append(dg)
    out.sort(key=lambda g: g.wasted, reverse=True)
    return out


def digests_of(groups):
    """id(file) -> content digest, from DupGroups (both stages hash the whole content of
    the files they group: small files fully in stage 1, the rest in stage 2)."""
    return {id(f): g.digest for g in groups for f in g.files}


def prune_dir_groups(groups):
    """Drop deleted or changed folders; keep groups still holding two or more copies."""
    out = []
    for g in groups:
        g.dirs = [d for d in g.dirs if not d.gone and g.stamp.get(id(d)) == (d.asize, d.files)]
        if len(g.dirs) > 1:
            out.append(g)
    return out


def inside_dirs(node, dir_ids):
    """True if one of node's ancestors is in dir_ids."""
    p = node.parent
    while p is not None:
        if id(p) in dir_ids:
            return True
        p = p.parent
    return False


def uncovered_groups(groups, dir_groups):
    """File groups not entirely inside duplicate folders (those show within the folders)."""
    ids = {id(d) for g in dir_groups for d in g.dirs}
    if not ids:
        return list(groups)
    return [g for g in groups if not all(inside_dirs(f, ids) for f in g.files)]


def _age(n):
    return n.newest if n.kind == "d" else n.mtime


KEEP = {
    "oldest": _age,
    "newest": lambda n: -_age(n),
    "shortest": lambda n: (len(n.path()), n.path()),
}


def plan_marks(groups, dir_groups, keep="oldest"):
    """Nodes to delete so one copy of everything is kept: extra folder copies first, then
    extra copies of files not already inside one. No node is inside another one."""
    key = KEEP[keep]
    extra = set()
    for g in sorted(dir_groups, key=lambda g: g.wasted, reverse=True):
        alive = [d for d in g.dirs if id(d) not in extra and not inside_dirs(d, extra)]
        if len(alive) < 2:
            continue
        keeper = min(alive, key=key)
        extra.update(id(d) for d in alive if d is not keeper)
    out = [d for g in dir_groups for d in g.dirs
           if id(d) in extra and not inside_dirs(d, extra)]
    out = list({id(d): d for d in out}.values())
    for g in groups:
        free = [f for f in g.files if not inside_dirs(f, extra)]
        if len(free) > 1:
            keeper = min(free, key=key)
            out.extend(f for f in free if f is not keeper)
    return out


def reclaimable(groups, dir_groups):
    """Disk space freed by deleting every extra copy (files and folders, no overlap)."""
    return sum(n.size for n in plan_marks(groups, dir_groups))


def prune_groups(groups):
    """Drop deleted files from groups; keep only groups still holding duplicates."""
    out = []
    for g in groups:
        g.files = [f for f in g.files if not f.gone]
        if len(g.files) > 1:
            out.append(g)
    return out
