"""Exact duplicate detection: size -> partial hash -> full BLAKE2 hash."""

import hashlib
from collections import defaultdict

from .scanner import ScanCancelled

PARTIAL = 64 * 1024
CHUNK = 1024 * 1024


class DupGroup:
    __slots__ = ("size", "files", "digest")

    def __init__(self, size, files, digest):
        self.size = size
        self.files = files
        self.digest = digest

    @property
    def wasted(self):
        return self.size * (len(self.files) - 1)


def _hash(path, limit, cancel):
    h = hashlib.blake2b(digest_size=20)
    read = 0
    with open(path, "rb", buffering=0) as f:
        while True:
            if cancel is not None and cancel.is_set():
                raise ScanCancelled()
            want = CHUNK if limit is None else min(CHUNK, limit - read)
            if want <= 0:
                break
            b = f.read(want)
            if not b:
                break
            h.update(b)
            read += len(b)
    return h.digest()


def find_duplicates(files, min_size=1, progress=None, cancel=None):
    """Return DupGroups of byte-identical regular files, largest waste first.

    progress(fraction, message) is called from the worker thread.
    """
    by_size = defaultdict(list)
    for f in files:
        if not f.gone and f.kind == "f" and f.asize >= max(1, min_size):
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

    total = sum(size * len(lst) for size, lst in candidates) or 1
    done = 0
    groups = []
    for size, lst in candidates:
        # Stage 1: first 64 KiB.
        partial = defaultdict(list)
        for f in lst:
            try:
                partial[_hash(f.path(), PARTIAL, cancel)].append(f)
            except OSError:
                pass
        stage1_bytes = min(size, PARTIAL) * len(lst)
        # Stage 2: full content, only where partial hashes collide.
        for key, same in partial.items():
            if len(same) < 2:
                continue
            if size <= PARTIAL:
                groups.append(DupGroup(size, same, key))
                continue
            full = defaultdict(list)
            for f in same:
                try:
                    full[_hash(f.path(), None, cancel)].append(f)
                except OSError:
                    pass
                done += size
                if progress:
                    progress(min(done / total, 1.0), f.path())
            for digest, dup in full.items():
                if len(dup) > 1:
                    groups.append(DupGroup(size, dup, digest))
        done += stage1_bytes
        if progress:
            progress(min(done / total, 1.0), lst[0].path())

    for g in groups:
        g.files.sort(key=lambda f: f.mtime)
    groups.sort(key=lambda g: g.wasted, reverse=True)
    return groups


def prune_groups(groups):
    """Drop deleted files from groups; keep only groups still holding duplicates."""
    out = []
    for g in groups:
        g.files = [f for f in g.files if not f.gone]
        if len(g.files) > 1:
            out.append(g)
    return out
