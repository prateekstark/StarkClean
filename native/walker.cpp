// StarkClean native scanner.
//
// A multithreaded directory walker (openat/fstatat, no GIL held while walking) plus a
// C node type, so the tree of millions of entries is built without running Python code
// per entry. Built against the stable ABI (abi3, Python >= 3.12).
//
// Module API:
//   NodeBase                  base type of starkclean.scanner.Node (C struct fields)
//   Walker(root, skip, one_fs, threads, node_type)
//     .run()      -> (root_node, files, errors, skipped, hardlinks, by_ext); releases the
//                    GIL while walking. files are sorted by apparent size, largest first;
//                    by_ext maps extension -> [disk bytes, count].
//     .progress() -> (files, dirs, bytes, errors, current_path)
//     .cancel()
//   Hasher(...)               threaded BLAKE2b file hashing, see hasher.cpp

#define PY_SSIZE_T_CLEAN
#define Py_LIMITED_API 0x030C0000
#include <Python.h>

#include <dirent.h>
#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cerrno>
#include <condition_variable>
#include <cstddef>
#include <cstring>
#include <deque>
#include <mutex>
#include <set>
#include <string>
#include <thread>
#include <unordered_map>
#include <unordered_set>
#include <utility>
#include <vector>

// Py_XSETREF is not part of the limited API.
#define SET_REF(dst, val)          \
    do {                           \
        PyObject *_old = (dst);    \
        (dst) = (val);             \
        Py_XDECREF(_old);          \
    } while (0)

// ----------------------------------------------------------------------------- NodeBase

typedef struct {
    PyObject_HEAD
    PyObject *name;
    PyObject *parent;
    PyObject *kind;
    PyObject *children;
    long long size;
    long long asize;
    double mtime;
    double newest;
    long long files;
    long long dirs;
    unsigned long long ino;
    char gone;
} NodeObject;

static PyObject *KIND_D, *KIND_F, *KIND_L, *KIND_O;

static int Node_traverse(PyObject *self, visitproc visit, void *arg) {
    NodeObject *n = (NodeObject *)self;
    Py_VISIT(Py_TYPE(self));
    Py_VISIT(n->name);
    Py_VISIT(n->parent);
    Py_VISIT(n->kind);
    Py_VISIT(n->children);
    return 0;
}

static int Node_clear(PyObject *self) {
    NodeObject *n = (NodeObject *)self;
    Py_CLEAR(n->name);
    Py_CLEAR(n->parent);
    Py_CLEAR(n->kind);
    Py_CLEAR(n->children);
    return 0;
}

static void Node_dealloc(PyObject *self) {
    PyTypeObject *tp = Py_TYPE(self);
    PyObject_GC_UnTrack(self);
    Node_clear(self);
    freefunc tp_free = (freefunc)PyType_GetSlot(tp, Py_tp_free);
    tp_free(self);
    Py_DECREF(tp);
}

static int Node_init(PyObject *self, PyObject *args, PyObject *kwds) {
    PyObject *name, *parent, *kind;
    static const char *kwlist[] = {"name", "parent", "kind", nullptr};
    if (!PyArg_ParseTupleAndKeywords(args, kwds, "OOO", (char **)kwlist, &name, &parent, &kind))
        return -1;
    NodeObject *n = (NodeObject *)self;
    Py_INCREF(name);
    SET_REF(n->name, name);
    Py_INCREF(parent);
    SET_REF(n->parent, parent);
    Py_INCREF(kind);
    SET_REF(n->kind, kind);
    int is_dir = PyUnicode_Check(kind) && PyUnicode_CompareWithASCIIString(kind, "d") == 0;
    PyObject *children = is_dir ? PyList_New(0) : Py_NewRef(Py_None);
    if (!children) return -1;
    SET_REF(n->children, children);
    n->size = n->asize = n->files = n->dirs = 0;
    n->mtime = n->newest = 0.0;
    n->ino = 0;
    n->gone = 0;
    return 0;
}

static PyMemberDef Node_members[] = {
    {"name", Py_T_OBJECT_EX, offsetof(NodeObject, name), 0, nullptr},
    {"parent", Py_T_OBJECT_EX, offsetof(NodeObject, parent), 0, nullptr},
    {"kind", Py_T_OBJECT_EX, offsetof(NodeObject, kind), 0, nullptr},
    {"children", Py_T_OBJECT_EX, offsetof(NodeObject, children), 0, nullptr},
    {"size", Py_T_LONGLONG, offsetof(NodeObject, size), 0, nullptr},
    {"asize", Py_T_LONGLONG, offsetof(NodeObject, asize), 0, nullptr},
    {"mtime", Py_T_DOUBLE, offsetof(NodeObject, mtime), 0, nullptr},
    {"newest", Py_T_DOUBLE, offsetof(NodeObject, newest), 0, nullptr},
    {"files", Py_T_LONGLONG, offsetof(NodeObject, files), 0, nullptr},
    {"dirs", Py_T_LONGLONG, offsetof(NodeObject, dirs), 0, nullptr},
    {"ino", Py_T_ULONGLONG, offsetof(NodeObject, ino), 0, nullptr},
    {"gone", Py_T_BOOL, offsetof(NodeObject, gone), 0, nullptr},
    {nullptr, 0, 0, 0, nullptr},
};

static PyType_Slot Node_slots[] = {
    {Py_tp_init, (void *)Node_init},
    {Py_tp_dealloc, (void *)Node_dealloc},
    {Py_tp_traverse, (void *)Node_traverse},
    {Py_tp_clear, (void *)Node_clear},
    {Py_tp_members, (void *)Node_members},
    {Py_tp_doc, (void *)"File or directory in a scanned tree (C storage)."},
    {0, nullptr},
};

static PyType_Spec Node_spec = {
    "starkclean._native.NodeBase", sizeof(NodeObject), 0,
    Py_TPFLAGS_DEFAULT | Py_TPFLAGS_BASETYPE | Py_TPFLAGS_HAVE_GC, Node_slots,
};

// ----------------------------------------------------------------------------- C++ walk

struct CNode {
    std::string name;
    std::vector<CNode *> kids;
    long long size = 0, asize = 0, files = 0, dirs = 0;
    double mtime = 0, newest = 0;
    unsigned long long ino = 0;
    char kind = 'f';
};

struct Task {
    CNode *node;
    std::string path;
    dev_t dev;
};

struct Walk {
    std::string root_path;
    std::unordered_set<std::string> skip;
    bool one_fs = false;
    int nthreads = 8;
    dev_t root_dev = 0;
    CNode *root = nullptr;

    // Scheduling: each worker walks depth-first from its own local stack and only moves
    // work to the shared queue when another worker is idle (cheap, no lock per folder).
    std::mutex qm;
    std::condition_variable qcv;
    std::deque<Task> queue;
    std::atomic<long> pending{0};   // folders queued or in progress, local or shared
    std::atomic<int> idle{0};       // workers waiting for shared work
    bool done = false;              // guarded by qm

    std::atomic<long long> nfiles{0}, ndirs{0}, nbytes{0}, nerrors{0};
    std::atomic<bool> cancelled{false};
    std::mutex cur_m;
    std::string current;

    std::mutex err_m;
    std::vector<std::pair<std::string, std::string>> errors;
    std::vector<std::string> skipped;

    std::mutex ino_m;
    std::set<std::pair<unsigned long long, unsigned long long>> seen;

    double t_walk = 0, t_aggregate = 0, t_build = 0;  // seconds, for profiling

    void error(const std::string &path, int err) {
        nerrors++;
        std::lock_guard<std::mutex> lk(err_m);
        if (errors.size() < 5000) errors.emplace_back(path, std::strerror(err));
    }

    void process(Task &t, std::vector<Task> &out) {
        int flags = O_RDONLY | O_DIRECTORY | O_CLOEXEC;
        if (t.node != root) flags |= O_NOFOLLOW;
        int fd = open(t.path.c_str(), flags);
        if (fd < 0) {
            error(t.path, errno);
            return;
        }
        DIR *d = fdopendir(fd);
        if (!d) {
            error(t.path, errno);
            close(fd);
            return;
        }
        thread_local unsigned tick = 0;
        if ((tick++ & 255) == 0) {  // progress display only: update now and then
            std::lock_guard<std::mutex> lk(cur_m);
            current = t.path;
        }
        const std::string base = t.path == "/" ? std::string("/") : t.path + "/";
        CNode *dir = t.node;
        long long files = 0, bytes = 0;
        struct dirent *e;
        struct stat st;
        while ((e = readdir(d)) != nullptr) {
            const char *nm = e->d_name;
            if (nm[0] == '.' && (nm[1] == 0 || (nm[1] == '.' && nm[2] == 0))) continue;
            if (fstatat(fd, nm, &st, AT_SYMLINK_NOFOLLOW) != 0) {
                error(base + nm, errno);
                continue;
            }
            double mt = (double)st.st_mtim.tv_sec + (double)st.st_mtim.tv_nsec / 1e9;
            if (S_ISDIR(st.st_mode)) {
                std::string full = base + nm;
                if (skip.count(full) || (one_fs && st.st_dev != root_dev)) {
                    std::lock_guard<std::mutex> lk(err_m);
                    skipped.push_back(full);
                    continue;
                }
                CNode *c = new CNode();
                c->name = nm;
                c->kind = 'd';
                c->size = (long long)st.st_blocks * 512;
                c->asize = (long long)st.st_size;
                c->mtime = c->newest = mt;
                dir->kids.push_back(c);
                ndirs++;
                out.push_back(Task{c, std::move(full), st.st_dev});
            } else {
                CNode *n = new CNode();
                n->name = nm;
                n->kind = S_ISREG(st.st_mode) ? 'f' : (S_ISLNK(st.st_mode) ? 'l' : 'o');
                n->size = (long long)st.st_blocks * 512;
                n->asize = (long long)st.st_size;
                n->mtime = n->newest = mt;
                if (n->kind == 'f' && st.st_nlink > 1) {
                    n->ino = (unsigned long long)st.st_ino;
                    std::lock_guard<std::mutex> lk(ino_m);
                    if (!seen.emplace((unsigned long long)st.st_dev, n->ino).second)
                        n->size = 0;  // hard link: count disk usage once
                }
                dir->kids.push_back(n);
                dir->size += n->size;
                dir->asize += n->asize;
                dir->files++;
                if (mt > dir->newest) dir->newest = mt;
                files++;
                bytes += n->size;
            }
        }
        closedir(d);
        nfiles += files;
        nbytes += bytes;
    }

    void worker() {
        std::vector<Task> local, out;
        for (;;) {
            if (local.empty()) {
                std::unique_lock<std::mutex> lk(qm);
                idle++;
                qcv.wait(lk, [&] { return !queue.empty() || done; });
                idle--;
                if (queue.empty()) return;  // done
                // Take a few tasks at once to amortise the lock.
                size_t take = std::min<size_t>(queue.size(), 4);
                for (size_t i = 0; i < take; i++) {
                    local.push_back(std::move(queue.front()));  // shallowest = biggest
                    queue.pop_front();
                }
            }
            Task t = std::move(local.back());
            local.pop_back();
            if (!cancelled.load(std::memory_order_relaxed)) process(t, out);
            if (!out.empty()) {
                pending.fetch_add((long)out.size(), std::memory_order_relaxed);
                for (auto &o : out) local.push_back(std::move(o));
                out.clear();
            }
            // Share half of the local stack (its shallow end) when someone is idle.
            if (idle.load(std::memory_order_relaxed) > 0 && local.size() > 1) {
                size_t give = local.size() / 2;
                {
                    std::lock_guard<std::mutex> lk(qm);
                    for (size_t i = 0; i < give; i++) queue.push_back(std::move(local[i]));
                }
                local.erase(local.begin(), local.begin() + (long)give);
                qcv.notify_all();
            }
            if (pending.fetch_sub(1, std::memory_order_acq_rel) == 1) {
                std::lock_guard<std::mutex> lk(qm);
                done = true;
                qcv.notify_all();
            }
        }
    }

    bool run() {
        struct stat st;
        if (stat(root_path.c_str(), &st) != 0) {
            error(root_path, errno);
            return false;
        }
        root_dev = st.st_dev;
        root = new CNode();
        root->name = root_path;
        root->kind = 'd';
        root->size = (long long)st.st_blocks * 512;
        root->asize = (long long)st.st_size;
        root->mtime = root->newest = (double)st.st_mtim.tv_sec + (double)st.st_mtim.tv_nsec / 1e9;
        queue.push_back(Task{root, root_path, st.st_dev});
        pending.store(1);
        std::vector<std::thread> threads;
        auto t0 = std::chrono::steady_clock::now();
        for (int i = 0; i < nthreads; i++) threads.emplace_back(&Walk::worker, this);
        for (auto &th : threads) th.join();
        auto t1 = std::chrono::steady_clock::now();
        t_walk = std::chrono::duration<double>(t1 - t0).count();

        // Post-order aggregation: collect directories parents-first, then fold upwards.
        std::vector<std::pair<CNode *, CNode *>> order;  // (dir, parent)
        order.emplace_back(root, nullptr);
        for (size_t i = 0; i < order.size(); i++)
            for (CNode *k : order[i].first->kids)
                if (k->kind == 'd') order.emplace_back(k, order[i].first);
        for (size_t i = order.size(); i-- > 1;) {
            CNode *c = order[i].first, *p = order[i].second;
            p->size += c->size;
            p->asize += c->asize;
            p->files += c->files;
            p->dirs += c->dirs + 1;
            if (c->newest > p->newest) p->newest = c->newest;
        }
        t_aggregate = std::chrono::duration<double>(std::chrono::steady_clock::now() - t1).count();
        return true;
    }

    static void free_tree(CNode *root) {
        std::vector<CNode *> stack{root};
        while (!stack.empty()) {
            CNode *n = stack.back();
            stack.pop_back();
            for (CNode *k : n->kids)
                if (k) stack.push_back(k);
            delete n;
        }
    }

    ~Walk() {
        if (root) free_tree(root);
    }
};

// ----------------------------------------------------------------------------- Walker type

typedef struct {
    PyObject_HEAD
    Walk *walk;
    PyObject *node_type;
    int running;
    double timings[3];
} WalkerObject;

static void Walker_dealloc(PyObject *self) {
    PyTypeObject *tp = Py_TYPE(self);
    WalkerObject *w = (WalkerObject *)self;
    delete w->walk;
    Py_XDECREF(w->node_type);
    freefunc tp_free = (freefunc)PyType_GetSlot(tp, Py_tp_free);
    tp_free(self);
    Py_DECREF(tp);
}

static int Walker_init(PyObject *self, PyObject *args, PyObject *kwds) {
    WalkerObject *w = (WalkerObject *)self;
    PyObject *root, *skip, *node_type;
    int one_fs = 0, threads = 8;
    static const char *kwlist[] = {"root", "skip", "one_fs", "threads", "node_type", nullptr};
    if (!PyArg_ParseTupleAndKeywords(args, kwds, "O&OpiO", (char **)kwlist,
                                     PyUnicode_FSConverter, &root, &skip, &one_fs, &threads,
                                     &node_type))
        return -1;
    if (!PyType_Check(node_type)) {  // must be a subclass of NodeBase (checked in Python)
        PyErr_SetString(PyExc_TypeError, "node_type must be a type");
        return -1;
    }
    delete w->walk;
    w->walk = new Walk();
    char *rp = PyBytes_AsString(root);
    w->walk->root_path = rp ? rp : "";
    Py_DECREF(root);
    PyObject *it = PyObject_GetIter(skip);
    if (!it) return -1;
    PyObject *item;
    while ((item = PyIter_Next(it)) != nullptr) {
        PyObject *b = nullptr;
        if (!PyUnicode_FSConverter(item, &b)) {
            Py_DECREF(item);
            Py_DECREF(it);
            return -1;
        }
        w->walk->skip.insert(PyBytes_AsString(b));
        Py_DECREF(b);
        Py_DECREF(item);
    }
    Py_DECREF(it);
    if (PyErr_Occurred()) return -1;
    w->walk->one_fs = one_fs != 0;
    w->walk->nthreads = threads < 1 ? 1 : (threads > 64 ? 64 : threads);
    Py_INCREF(node_type);
    SET_REF(w->node_type, node_type);
    return 0;
}

static PyObject *decode(const std::string &s) {
    return PyUnicode_DecodeFSDefaultAndSize(s.data(), (Py_ssize_t)s.size());
}

static PyObject *new_node(PyTypeObject *tp, allocfunc alloc, const CNode *c, PyObject *name,
                          PyObject *parent) {
    NodeObject *n = (NodeObject *)alloc(tp, 0);
    if (!n) return nullptr;
    n->name = name;  // steals
    n->parent = Py_NewRef(parent);
    PyObject *k = c->kind == 'd' ? KIND_D : c->kind == 'f' ? KIND_F : c->kind == 'l' ? KIND_L : KIND_O;
    n->kind = Py_NewRef(k);
    n->size = c->size;
    n->asize = c->asize;
    n->mtime = c->mtime;
    n->newest = c->newest;
    n->files = c->files;
    n->dirs = c->dirs;
    n->ino = c->ino;
    n->gone = 0;
    if (c->kind == 'd') {
        n->children = PyList_New((Py_ssize_t)c->kids.size());
        if (!n->children) {
            Py_DECREF(n);
            return nullptr;
        }
    } else {
        n->children = Py_NewRef(Py_None);
    }
    return (PyObject *)n;
}

using ExtStats = std::unordered_map<std::string, std::pair<long long, long long>>;

// File extension as the file-type summary expects ("" if none, "tar" for .tar.gz etc.).
static std::string extension_of(const std::string &name) {
    size_t i = name.rfind('.');
    if (i == std::string::npos || i == 0) return std::string();
    std::string ext = name.substr(i + 1);
    std::string low = ext;
    for (auto &ch : low) ch = (char)tolower((unsigned char)ch);
    if ((low == "gz" || low == "xz" || low == "bz2" || low == "zst") && i >= 4) {
        std::string stem = name.substr(i - 4, 4);
        for (auto &ch : stem) ch = (char)tolower((unsigned char)ch);
        if (stem == ".tar") return "tar";
    }
    return ext;
}

// Convert the C++ tree to Python nodes; frees C++ nodes as it goes. Regular files are
// collected in `files` (borrowed refs, with apparent size) and summarised per extension.
static PyObject *build_tree(Walk *w, PyTypeObject *tp,
                            std::vector<std::pair<long long, PyObject *>> &files,
                            ExtStats &by_ext) {
    allocfunc alloc = (allocfunc)PyType_GetSlot(tp, Py_tp_alloc);
    PyObject *name = decode(w->root->name);
    if (!name) return nullptr;
    PyObject *root = new_node(tp, alloc, w->root, name, Py_None);
    if (!root) return nullptr;
    std::vector<std::pair<CNode *, PyObject *>> stack{{w->root, root}};  // borrowed py refs
    while (!stack.empty()) {
        auto [c, py] = stack.back();
        stack.pop_back();
        PyObject *list = ((NodeObject *)py)->children;
        for (size_t i = 0; i < c->kids.size(); i++) {
            CNode *k = c->kids[i];
            PyObject *nm = decode(k->name);
            PyObject *child = nm ? new_node(tp, alloc, k, nm, py) : nullptr;
            if (!child) {
                Py_XDECREF(nm);
                Py_DECREF(root);
                return nullptr;
            }
            PyList_SetItem(list, (Py_ssize_t)i, child);  // steals; list keeps it alive
            if (k->kind == 'd') {
                stack.emplace_back(k, child);
            } else {
                if (k->kind == 'f') {
                    files.emplace_back(k->asize, child);
                    auto &e = by_ext[extension_of(k->name)];
                    e.first += k->size;
                    e.second += 1;
                }
                delete k;
            }
        }
        // Children are converted: files were freed above, subdirectories are on the
        // stack. Drop this directory's C++ node now (the root is freed by ~Walk).
        c->kids.clear();
        c->kids.shrink_to_fit();
        if (c != w->root) delete c;
    }
    return root;
}

static PyObject *Walker_run(PyObject *self, PyObject *) {
    WalkerObject *w = (WalkerObject *)self;
    if (!w->walk || w->running) {
        PyErr_SetString(PyExc_RuntimeError, "Walker cannot run twice");
        return nullptr;
    }
    w->running = 1;
    Walk *walk = w->walk;
    bool ok = false;
    try {
        Py_BEGIN_ALLOW_THREADS
        ok = walk->run();
        Py_END_ALLOW_THREADS
    } catch (const std::bad_alloc &) {
        return PyErr_NoMemory();
    }
    if (!ok) {
        const auto &e = walk->errors.empty() ? std::make_pair(walk->root_path, std::string("error"))
                                             : walk->errors.front();
        PyErr_Format(PyExc_OSError, "%s: %s", e.first.c_str(), e.second.c_str());
        return nullptr;
    }
    if (walk->cancelled)
        return Py_BuildValue("(OOOOOO)", Py_None, Py_None, Py_None, Py_None, Py_None, Py_None);

    PyObject *files = PyList_New(0);
    PyObject *errors = PyList_New(0);
    PyObject *skipped = PyList_New(0);
    PyObject *links = PySet_New(nullptr);
    PyObject *root = nullptr;
    PyObject *by_ext = nullptr;
    if (!files || !errors || !skipped || !links) goto fail;
    for (auto &e : walk->errors) {
        PyObject *t = Py_BuildValue("(NN)", decode(e.first), decode(e.second));
        if (!t || PyList_Append(errors, t) < 0) {
            Py_XDECREF(t);
            goto fail;
        }
        Py_DECREF(t);
    }
    for (auto &s : walk->skipped) {
        PyObject *p = decode(s);
        if (!p || PyList_Append(skipped, p) < 0) {
            Py_XDECREF(p);
            goto fail;
        }
        Py_DECREF(p);
    }
    for (auto &k : walk->seen) {
        PyObject *t = Py_BuildValue("(KK)", k.first, k.second);
        if (!t || PySet_Add(links, t) < 0) {
            Py_XDECREF(t);
            goto fail;
        }
        Py_DECREF(t);
    }
    {
        auto b0 = std::chrono::steady_clock::now();
        std::vector<std::pair<long long, PyObject *>> fv;
        ExtStats ext;
        fv.reserve((size_t)walk->nfiles.load());
        root = build_tree(walk, (PyTypeObject *)w->node_type, fv, ext);
        if (root) {
            // Largest first: lets "large files", "old files" and "top files" stop early.
            std::stable_sort(fv.begin(), fv.end(),
                             [](const auto &a, const auto &b) { return a.first > b.first; });
            Py_DECREF(files);
            files = PyList_New((Py_ssize_t)fv.size());
            by_ext = files ? PyDict_New() : nullptr;
            if (!files || !by_ext) {
                Py_DECREF(root);
                root = nullptr;
            } else {
                for (size_t i = 0; i < fv.size(); i++)
                    PyList_SetItem(files, (Py_ssize_t)i, Py_NewRef(fv[i].second));
                for (auto &kv : ext) {
                    PyObject *key = decode(kv.first);
                    PyObject *val = Py_BuildValue("[LL]", kv.second.first, kv.second.second);
                    if (!key || !val || PyDict_SetItem(by_ext, key, val) < 0) {
                        Py_XDECREF(key);
                        Py_XDECREF(val);
                        Py_DECREF(root);
                        root = nullptr;
                        break;
                    }
                    Py_DECREF(key);
                    Py_DECREF(val);
                }
            }
        }
        walk->t_build = std::chrono::duration<double>(std::chrono::steady_clock::now() - b0).count();
    }
    w->timings[0] = walk->t_walk;
    w->timings[1] = walk->t_aggregate;
    w->timings[2] = walk->t_build;
    if (!root) goto fail;
    delete w->walk;  // remaining C++ directory nodes
    w->walk = nullptr;
    return Py_BuildValue("(NNNNNN)", root, files, errors, skipped, links, by_ext);
fail:
    Py_XDECREF(by_ext);
    Py_XDECREF(files);
    Py_XDECREF(errors);
    Py_XDECREF(skipped);
    Py_XDECREF(links);
    return nullptr;
}

static PyObject *Walker_progress(PyObject *self, PyObject *) {
    WalkerObject *w = (WalkerObject *)self;
    if (!w->walk) return Py_BuildValue("(iiiis)", 0, 0, 0, 0, "");
    Walk *k = w->walk;
    std::string cur;
    {
        std::lock_guard<std::mutex> lk(k->cur_m);
        cur = k->current;
    }
    return Py_BuildValue("(LLLLN)", (long long)k->nfiles, (long long)k->ndirs,
                         (long long)k->nbytes, (long long)k->nerrors, decode(cur));
}

static PyObject *Walker_cancel(PyObject *self, PyObject *) {
    WalkerObject *w = (WalkerObject *)self;
    if (w->walk) w->walk->cancelled = true;
    Py_RETURN_NONE;
}

static PyObject *Walker_timings(PyObject *self, PyObject *) {
    WalkerObject *w = (WalkerObject *)self;
    return Py_BuildValue("{sdsdsd}", "walk", w->timings[0], "aggregate", w->timings[1],
                         "build", w->timings[2]);
}

static PyMethodDef Walker_methods[] = {
    {"timings", Walker_timings, METH_NOARGS, "Seconds spent in walk/aggregate/build."},
    {"run", Walker_run, METH_NOARGS,
     "Walk the tree; returns (root, files_by_size_desc, errors, skipped, links, by_ext)."},
    {"progress", Walker_progress, METH_NOARGS, "(files, dirs, bytes, errors, current)"},
    {"cancel", Walker_cancel, METH_NOARGS, "Stop the walk as soon as possible."},
    {nullptr, nullptr, 0, nullptr},
};

static PyType_Slot Walker_slots[] = {
    {Py_tp_init, (void *)Walker_init},
    {Py_tp_dealloc, (void *)Walker_dealloc},
    {Py_tp_methods, (void *)Walker_methods},
    {Py_tp_new, (void *)PyType_GenericNew},
    {0, nullptr},
};

static PyType_Spec Walker_spec = {
    "starkclean._native.Walker", sizeof(WalkerObject), 0, Py_TPFLAGS_DEFAULT, Walker_slots,
};

// ----------------------------------------------------------------------------- module

int add_hasher(PyObject *m);  // hasher.cpp

static int native_exec(PyObject *m) {
    KIND_D = PyUnicode_InternFromString("d");
    KIND_F = PyUnicode_InternFromString("f");
    KIND_L = PyUnicode_InternFromString("l");
    KIND_O = PyUnicode_InternFromString("o");
    if (!KIND_D || !KIND_F || !KIND_L || !KIND_O) return -1;
    PyObject *node = PyType_FromSpec(&Node_spec);
    if (!node || PyModule_AddObjectRef(m, "NodeBase", node) < 0) {
        Py_XDECREF(node);
        return -1;
    }
    Py_DECREF(node);
    PyObject *walker = PyType_FromSpec(&Walker_spec);
    if (!walker || PyModule_AddObjectRef(m, "Walker", walker) < 0) {
        Py_XDECREF(walker);
        return -1;
    }
    Py_DECREF(walker);
    return add_hasher(m);
}

static PyModuleDef_Slot native_slots[] = {
    {Py_mod_exec, (void *)native_exec},
    {0, nullptr},
};

static PyModuleDef native_module = {
    PyModuleDef_HEAD_INIT, "_native", "StarkClean native scanner and file hasher (C++).", 0,
    nullptr, native_slots, nullptr, nullptr, nullptr,
};

PyMODINIT_FUNC PyInit__native(void) { return PyModuleDef_Init(&native_module); }
