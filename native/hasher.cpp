// StarkClean native file hasher: BLAKE2b-160 of many files on a thread pool, GIL released.
//
// Digests are byte-identical to hashlib.blake2b(data, digest_size=20), so they mix freely
// with digests computed in Python.
//
// Module API (added to starkclean._native):
//   Hasher(paths, sizes, partial, threads)
//     .run()      -> list of 20-byte digests, None where a file could not be read
//     .progress() -> bytes hashed so far
//     .cancel()
//   With partial=True only the first and last 64 KiB are hashed when the file is larger
//   than 128 KiB (the whole file otherwise), like duplicates._partial_hash.

#define PY_SSIZE_T_CLEAN
#define Py_LIMITED_API 0x030C0000
#include <Python.h>

#include <fcntl.h>
#include <unistd.h>

#include <atomic>
#include <cerrno>
#include <cstdint>
#include <cstring>
#include <string>
#include <system_error>
#include <thread>
#include <vector>

namespace {

// ----------------------------------------------------------------------------- BLAKE2b
// RFC 7693, unkeyed.

const uint64_t IV[8] = {
    0x6a09e667f3bcc908ULL, 0xbb67ae8584caa73bULL, 0x3c6ef372fe94f82bULL,
    0xa54ff53a5f1d36f1ULL, 0x510e527fade682d1ULL, 0x9b05688c2b3e6c1fULL,
    0x1f83d9abfb41bd6bULL, 0x5be0cd19137e2179ULL,
};

const uint8_t SIGMA[12][16] = {
    {0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15},
    {14, 10, 4, 8, 9, 15, 13, 6, 1, 12, 0, 2, 11, 7, 5, 3},
    {11, 8, 12, 0, 5, 2, 15, 13, 10, 14, 3, 6, 7, 1, 9, 4},
    {7, 9, 3, 1, 13, 12, 11, 14, 2, 6, 5, 10, 4, 0, 15, 8},
    {9, 0, 5, 7, 2, 4, 10, 15, 14, 1, 11, 12, 6, 8, 3, 13},
    {2, 12, 6, 10, 0, 11, 8, 3, 4, 13, 7, 5, 15, 14, 1, 9},
    {12, 5, 1, 15, 14, 13, 4, 10, 0, 7, 6, 3, 9, 2, 8, 11},
    {13, 11, 7, 14, 12, 1, 3, 9, 5, 0, 15, 4, 8, 6, 2, 10},
    {6, 15, 14, 9, 11, 3, 0, 8, 12, 2, 13, 7, 1, 4, 10, 5},
    {10, 2, 8, 4, 7, 6, 1, 5, 15, 11, 9, 14, 3, 12, 13, 0},
    {0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15},
    {14, 10, 4, 8, 9, 15, 13, 6, 1, 12, 0, 2, 11, 7, 5, 3},
};

inline uint64_t rotr(uint64_t x, int n) { return (x >> n) | (x << (64 - n)); }

inline uint64_t load64(const uint8_t *p) {
    uint64_t v;
    std::memcpy(&v, p, 8);  // little-endian hosts (x86-64, arm64)
    return v;
}

struct Blake2b {
    uint64_t h[8];
    uint64_t t[2] = {0, 0};
    uint8_t buf[128];
    size_t n = 0;
    size_t outlen;

    explicit Blake2b(size_t out) : outlen(out) {
        std::memcpy(h, IV, sizeof h);
        h[0] ^= 0x01010000ULL ^ out;
    }

    void compress(const uint8_t *block, bool last) {
        uint64_t v[16], m[16];
        for (int i = 0; i < 16; i++) m[i] = load64(block + 8 * i);
        for (int i = 0; i < 8; i++) {
            v[i] = h[i];
            v[i + 8] = IV[i];
        }
        v[12] ^= t[0];
        v[13] ^= t[1];
        if (last) v[14] = ~v[14];
#define G(a, b, c, d, x, y)               \
    v[a] = v[a] + v[b] + x;               \
    v[d] = rotr(v[d] ^ v[a], 32);         \
    v[c] = v[c] + v[d];                   \
    v[b] = rotr(v[b] ^ v[c], 24);         \
    v[a] = v[a] + v[b] + y;               \
    v[d] = rotr(v[d] ^ v[a], 16);         \
    v[c] = v[c] + v[d];                   \
    v[b] = rotr(v[b] ^ v[c], 63);
        for (int r = 0; r < 12; r++) {
            const uint8_t *s = SIGMA[r];
            G(0, 4, 8, 12, m[s[0]], m[s[1]]);
            G(1, 5, 9, 13, m[s[2]], m[s[3]]);
            G(2, 6, 10, 14, m[s[4]], m[s[5]]);
            G(3, 7, 11, 15, m[s[6]], m[s[7]]);
            G(0, 5, 10, 15, m[s[8]], m[s[9]]);
            G(1, 6, 11, 12, m[s[10]], m[s[11]]);
            G(2, 7, 8, 13, m[s[12]], m[s[13]]);
            G(3, 4, 9, 14, m[s[14]], m[s[15]]);
        }
#undef G
        for (int i = 0; i < 8; i++) h[i] ^= v[i] ^ v[i + 8];
    }

    void add_counter(size_t k) {
        t[0] += k;
        if (t[0] < k) t[1]++;
    }

    void update(const uint8_t *p, size_t len) {
        while (len > 0) {
            if (n == 128) {  // the last block is kept back for final()
                add_counter(128);
                compress(buf, false);
                n = 0;
            }
            size_t take = 128 - n < len ? 128 - n : len;
            std::memcpy(buf + n, p, take);
            n += take;
            p += take;
            len -= take;
        }
    }

    void final(uint8_t *out) {
        add_counter(n);
        std::memset(buf + n, 0, 128 - n);
        compress(buf, true);
        std::memcpy(out, h, outlen);  // little-endian
    }
};

// ----------------------------------------------------------------------------- hashing

constexpr size_t PARTIAL = 64 * 1024;
constexpr size_t CHUNK = 1024 * 1024;
constexpr size_t DIGEST = 20;

struct Job {
    std::string path;
    long long size;
    bool ok = false;
    uint8_t digest[DIGEST];
};

struct Hash {
    std::vector<Job> jobs;
    bool partial = false;
    int nthreads = 8;
    std::atomic<size_t> next{0};
    std::atomic<long long> bytes{0};
    std::atomic<bool> cancelled{false};

    // Read up to len bytes at off (or to EOF if len is 0) into the hash; false on error.
    bool feed(int fd, Blake2b &h, std::vector<uint8_t> &buf, off_t off, size_t len) {
        size_t want = len ? len : SIZE_MAX;
        while (want > 0) {
            if (cancelled.load(std::memory_order_relaxed)) return false;
            size_t ask = want < buf.size() ? want : buf.size();
            ssize_t r = pread(fd, buf.data(), ask, off);
            if (r < 0) {
                if (errno == EINTR) continue;
                return false;
            }
            if (r == 0) break;
            h.update(buf.data(), (size_t)r);
            bytes.fetch_add(r, std::memory_order_relaxed);
            off += r;
            want -= (size_t)r;
        }
        return true;
    }

    void one(Job &j, std::vector<uint8_t> &buf) {
        int fd = open(j.path.c_str(), O_RDONLY | O_CLOEXEC | O_NOCTTY);
        if (fd < 0) return;
        Blake2b h(DIGEST);
        bool ok;
        if (!partial) {
            ok = feed(fd, h, buf, 0, 0);
        } else if (j.size > (long long)(2 * PARTIAL)) {
            ok = feed(fd, h, buf, 0, PARTIAL) &&
                 feed(fd, h, buf, (off_t)(j.size - PARTIAL), PARTIAL);
        } else if (j.size > (long long)PARTIAL) {
            ok = feed(fd, h, buf, 0, 0);
        } else {
            ok = feed(fd, h, buf, 0, PARTIAL);
        }
        close(fd);
        if (ok) {
            h.final(j.digest);
            j.ok = true;
        }
    }

    void worker() {
        std::vector<uint8_t> buf(partial ? PARTIAL : CHUNK);
        for (;;) {
            if (cancelled.load(std::memory_order_relaxed)) return;
            size_t i = next.fetch_add(1);
            if (i >= jobs.size()) return;
            one(jobs[i], buf);
        }
    }

    void run() {
        int n = nthreads;
        if ((size_t)n > jobs.size()) n = jobs.size() ? (int)jobs.size() : 1;
        std::vector<std::thread> pool;
        for (int i = 1; i < n; i++) pool.emplace_back(&Hash::worker, this);
        worker();
        for (auto &t : pool) t.join();
    }
};

// ----------------------------------------------------------------------------- Hasher type

typedef struct {
    PyObject_HEAD
    Hash *hash;
    int running;
} HasherObject;

void Hasher_dealloc(PyObject *self) {
    PyTypeObject *tp = Py_TYPE(self);
    delete ((HasherObject *)self)->hash;
    freefunc tp_free = (freefunc)PyType_GetSlot(tp, Py_tp_free);
    tp_free(self);
    Py_DECREF(tp);
}

int Hasher_init(PyObject *self, PyObject *args, PyObject *kwds) {
    HasherObject *o = (HasherObject *)self;
    PyObject *paths, *sizes;
    int partial = 0, threads = 8;
    static const char *kwlist[] = {"paths", "sizes", "partial", "threads", nullptr};
    if (!PyArg_ParseTupleAndKeywords(args, kwds, "OOpi", (char **)kwlist, &paths, &sizes,
                                     &partial, &threads))
        return -1;
    Py_ssize_t n = PyObject_Length(paths);
    if (n < 0) return -1;
    if (PyObject_Length(sizes) != n) {
        PyErr_SetString(PyExc_ValueError, "paths and sizes differ in length");
        return -1;
    }
    Hash *h = new Hash();
    h->partial = partial != 0;
    h->nthreads = threads < 1 ? 1 : (threads > 64 ? 64 : threads);
    h->jobs.resize(n);
    for (Py_ssize_t i = 0; i < n; i++) {
        PyObject *idx = PyLong_FromSsize_t(i);
        PyObject *p = idx ? PyObject_GetItem(paths, idx) : nullptr;
        PyObject *s = idx ? PyObject_GetItem(sizes, idx) : nullptr;
        Py_XDECREF(idx);
        PyObject *b = nullptr;
        bool ok = p && s && PyUnicode_FSConverter(p, &b);
        long long sz = ok ? PyLong_AsLongLong(s) : 0;
        Py_XDECREF(p);
        Py_XDECREF(s);
        if (!ok || PyErr_Occurred()) {
            Py_XDECREF(b);
            delete h;
            return -1;
        }
        h->jobs[i].path = PyBytes_AsString(b);
        h->jobs[i].size = sz;
        Py_DECREF(b);
    }
    delete o->hash;
    o->hash = h;
    return 0;
}

PyObject *Hasher_run(PyObject *self, PyObject *) {
    HasherObject *o = (HasherObject *)self;
    if (!o->hash || o->running) {
        PyErr_SetString(PyExc_RuntimeError, "Hasher cannot run twice");
        return nullptr;
    }
    o->running = 1;
    Hash *h = o->hash;
    try {
        Py_BEGIN_ALLOW_THREADS
        h->run();
        Py_END_ALLOW_THREADS
    } catch (const std::system_error &) {
        PyErr_SetString(PyExc_RuntimeError, "could not start hashing threads");
        return nullptr;
    }
    if (h->cancelled) {
        PyErr_SetString(PyExc_InterruptedError, "cancelled");
        return nullptr;
    }
    PyObject *out = PyList_New((Py_ssize_t)h->jobs.size());
    if (!out) return nullptr;
    for (size_t i = 0; i < h->jobs.size(); i++) {
        const Job &j = h->jobs[i];
        PyObject *v;
        if (j.ok) {
            v = PyBytes_FromStringAndSize((const char *)j.digest, DIGEST);
            if (!v) {
                Py_DECREF(out);
                return nullptr;
            }
        } else {
            v = Py_NewRef(Py_None);
        }
        PyList_SetItem(out, (Py_ssize_t)i, v);
    }
    return out;
}

PyObject *Hasher_progress(PyObject *self, PyObject *) {
    HasherObject *o = (HasherObject *)self;
    return PyLong_FromLongLong(o->hash ? o->hash->bytes.load() : 0);
}

PyObject *Hasher_cancel(PyObject *self, PyObject *) {
    HasherObject *o = (HasherObject *)self;
    if (o->hash) o->hash->cancelled = true;
    Py_RETURN_NONE;
}

PyMethodDef Hasher_methods[] = {
    {"run", Hasher_run, METH_NOARGS, "Hash all files; list of digests (None on error)."},
    {"progress", Hasher_progress, METH_NOARGS, "Bytes hashed so far."},
    {"cancel", Hasher_cancel, METH_NOARGS, "Stop as soon as possible; run() raises."},
    {nullptr, nullptr, 0, nullptr},
};

PyType_Slot Hasher_slots[] = {
    {Py_tp_init, (void *)Hasher_init},
    {Py_tp_dealloc, (void *)Hasher_dealloc},
    {Py_tp_methods, (void *)Hasher_methods},
    {Py_tp_new, (void *)PyType_GenericNew},
    {0, nullptr},
};

PyType_Spec Hasher_spec = {
    "starkclean._native.Hasher", sizeof(HasherObject), 0, Py_TPFLAGS_DEFAULT, Hasher_slots,
};

}  // namespace

int add_hasher(PyObject *m) {
    PyObject *t = PyType_FromSpec(&Hasher_spec);
    if (!t || PyModule_AddObjectRef(m, "Hasher", t) < 0) {
        Py_XDECREF(t);
        return -1;
    }
    Py_DECREF(t);
    return 0;
}
