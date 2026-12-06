"""Exact duplicate detection: size -> head+tail hash -> full BLAKE2 hash.

Hashing runs in a thread pool: file reads and hashlib updates release the GIL, so several
files are read and hashed at once (SSDs serve parallel reads much faster).
"""

import concurrent.futures
import hashlib
import os
import threading
from collections import defaultdict

from .scanner import ScanCancelled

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

    lock = threading.Lock()
    state = {"done": 0, "total": 1, "msg": ""}

    def report(message):
        if progress:
            progress(min(state["done"] / state["total"], 1.0), message)

    def add_bytes(n):
        with lock:
            state["done"] += n

    groups = []
    pool = concurrent.futures.ThreadPoolExecutor(workers)
    try:
        # Stage 1: head+tail hash of every candidate.
        jobs = [(size, f, f.path()) for size, lst in candidates for f in lst]
        state["total"] = max(1, sum(min(size, 2 * PARTIAL) for size, _f, _p in jobs))

        def stage1(job):
            size, f, path = job
            try:
                key = _partial_hash(path, size, cancel)
            except OSError:
                key = None
            add_bytes(min(size, 2 * PARTIAL))
            return size, f, key

        partial = defaultdict(list)
        for i, (size, f, key) in enumerate(pool.map(stage1, jobs)):
            if key is not None:
                partial[(size, key)].append(f)
            if i % 64 == 0:
                report(f"Comparing file starts and ends… {i}/{len(jobs)}")

        # Stage 2: full hash where size and head+tail all match.
        full_jobs = []
        for (size, key), same in partial.items():
            if len(same) < 2:
                continue
            if size <= 2 * PARTIAL:
                groups.append(DupGroup(size, same, key))  # head+tail covered the whole file
            else:
                full_jobs.extend((size, f) for f in same)
        full_jobs.sort(key=lambda j: j[0], reverse=True)  # big files first: better balance
        state["done"], state["total"] = 0, max(1, sum(size for size, _f in full_jobs))

        def stage2(job):
            size, f = job
            path = f.path()
            try:
                digest = _full_hash(path, cancel, add_bytes)
            except OSError:
                digest = None
            report(path)
            return size, f, digest

        full = defaultdict(list)
        for size, f, digest in pool.map(stage2, full_jobs):
            if digest is not None:
                full[(size, digest)].append(f)
        for (size, digest), dup in full.items():
            if len(dup) > 1:
                groups.append(DupGroup(size, dup, digest))
    finally:
        # On cancel, drop queued work instead of hashing it.
        pool.shutdown(wait=True, cancel_futures=True)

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
