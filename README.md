<p align="center">
  <img src="data/com.stark.StarkClean.svg" width="112" alt="StarkClean icon">
</p>

<h1 align="center">StarkClean</h1>

<p align="center">
  <b>See what is filling your disk, find duplicates and stale files, and clean up safely.</b><br>
  A native GTK4 / libadwaita disk-usage analyzer and cleaner for Ubuntu, in the spirit of <code>ncdu</code>.
</p>

<p align="center">
  <img alt="Platform" src="https://img.shields.io/badge/platform-Ubuntu%20%7C%20GNOME-E95420?logo=ubuntu&logoColor=white">
  <img alt="GTK" src="https://img.shields.io/badge/GTK-4-4A86CF?logo=gtk&logoColor=white">
  <img alt="libadwaita" src="https://img.shields.io/badge/libadwaita-%E2%89%A51.6-3584e4">
  <img alt="Python" src="https://img.shields.io/badge/python-3.12%2B-3776AB?logo=python&logoColor=white">
  <img alt="C++" src="https://img.shields.io/badge/scanner-C%2B%2B17-00599C?logo=cplusplus&logoColor=white">
  <img alt="License" src="https://img.shields.io/badge/license-MIT-green">
</p>

<p align="center">
  <img src="docs/screenshots/overview.png" width="900" alt="StarkClean overview: total usage, largest items donut chart and breakdown by file type">
</p>

> Screenshots use a small demo folder shown as `/home/demo`. On a real home folder
> the numbers are in GiB, not MiB.

---

## Contents

- [Features](#features)
- [Screenshots](#screenshots)
- [Install](#install)
- [Usage](#usage)
- [Performance](#performance)
- [How it works](#how-it-works)
- [Safety](#safety)
- [Development](#development)
- [License](#license)

## Features

| | |
|---|---|
| 🗂️ **ncdu-style explorer** | Browse any folder sorted by disk usage, with usage bars, %, item counts and last change. Breadcrumbs, Backspace to go up. |
| 📊 **Overview** | Total usage, filesystem fill level, donut chart of the largest items, breakdown by file type, top 10 largest files. |
| 📏 **Large files** | Every file above a size threshold, sortable by any column, with a filter box. |
| 🧬 **Exact duplicates** | Identical **folders** and files. Size → head+tail hash → full BLAKE2 hash; only byte-identical content, hard links ignored. Expand a duplicate folder to browse the files inside it. **Auto-Mark** keeps the oldest, newest or shortest-path copy, marking whole folder copies where it can. |
| 🕰️ **Old items** | Files, or whole folders, not modified in *N* days. |
| 🧹 **Cleanup suggestions** | Rules for app caches, Trash, APT/snap caches, crash reports, rotated logs, `node_modules`, `__pycache__`, Rust `target/`, build outputs, old virtualenvs, old downloads, core dumps, duplicates and large files untouched for years. Each is labelled **Safe**, **Review** or **Caution**. |
| 🔐 **Admin access on demand** | Folders you can't read get a 🔒. One click on **Read with Admin Access…** asks for your password once (polkit) and fills them in. No rescan. |
| 🗑️ **Delete from the GUI** | Move to Trash (default) or delete permanently. Each item is re-checked on disk before and verified after. Root-owned items get their own confirmation. |
| ⚡ **Fast** | Multithreaded C++ scanner: ~1.8 million files scanned and analysed in about 2.5 s on a warm cache. See [Performance](#performance). |

## Screenshots

<table>
  <tr>
    <td width="50%"><img src="docs/screenshots/welcome.png" alt="Welcome screen with drives"><br><sub><b>Welcome:</b> every drive with its fill level; click one to scan it.</sub></td>
    <td width="50%"><img src="docs/screenshots/explorer.png" alt="Explorer view"><br><sub><b>Explorer:</b> ncdu-style browsing. The 🔒 folder needs admin access; the banner offers it.</sub></td>
  </tr>
  <tr>
    <td><img src="docs/screenshots/large-files.png" alt="Large files view"><br><sub><b>Large Files:</b> everything above a size threshold, sortable and filterable.</sub></td>
    <td><img src="docs/screenshots/duplicates.png" alt="Duplicates view"><br><sub><b>Duplicates:</b> identical folders and files; expand a folder to see inside. Auto-Mark ticked every copy but the oldest.</sub></td>
  </tr>
  <tr>
    <td><img src="docs/screenshots/old-items.png" alt="Old items view"><br><sub><b>Old Items:</b> files or folders untouched for N days.</sub></td>
    <td><img src="docs/screenshots/cleanup.png" alt="Cleanup suggestions"><br><sub><b>Cleanup:</b> rule-based suggestions with risk labels; "Mark All Safe" in one click.</sub></td>
  </tr>
  <tr>
    <td colspan="2" align="center"><img src="docs/screenshots/confirm-delete.png" width="70%" alt="Delete confirmation dialog"><br><sub><b>Delete:</b> every deletion is confirmed, listing paths and total size.</sub></td>
  </tr>
</table>

## Install

**Requirements:** Ubuntu 25.04 or newer (or any distro with GTK 4 and libadwaita ≥ 1.6), Python 3.12+.

### Option 1: `.deb` package (recommended)

Download `starkclean_<version>_amd64.deb` from the
[latest release](https://github.com/prateekstark/StarkClean/releases/latest), then:

```bash
sudo apt install ./starkclean_1.3.0_amd64.deb
```

apt installs the dependencies too. StarkClean then appears in the app grid and as the
`starkclean` command. Remove it with `sudo apt remove starkclean`.

### Option 2: from source, for your user only (no root)

```bash
sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1
sudo apt install g++ python3-dev   # optional: lets install.sh build the fast C++ scanner
git clone https://github.com/prateekstark/StarkClean.git
cd StarkClean
./install.sh            # app in ~/.local/share/starkclean, command in ~/.local/bin
./install.sh --remove   # uninstall
./starkclean.sh         # or run straight from the source folder, without installing
```

### Building the `.deb` yourself

```bash
packaging/build-deb.sh  # writes dist/starkclean_<version>_<arch>.deb (needs g++ and python3-dev)
```

## Usage

```bash
starkclean              # welcome screen: pick Home, the whole computer, a drive or a folder
starkclean ~/Projects   # scan a folder right away
```

1. **Scan** a location. The Overview opens when the scan finishes.
2. **Explore** with the tabs: Explorer, Large Files, Duplicates, Old Items, Cleanup.
3. **Mark** items with the checkboxes, or select rows and press <kbd>Space</kbd>.
   Marks are shared across tabs; the bottom bar shows the count and total size.
4. **Delete:** *Move to Trash* or *Delete Permanently…*, then confirm.

### Keyboard shortcuts

| Key | Action |
|---|---|
| <kbd>Ctrl</kbd>+<kbd>O</kbd> | Choose a folder to scan |
| <kbd>F5</kbd> / <kbd>Ctrl</kbd>+<kbd>R</kbd> | Rescan |
| <kbd>Space</kbd> | Mark / unmark selected rows |
| <kbd>Delete</kbd> | Move marked items to Trash |
| <kbd>Shift</kbd>+<kbd>Delete</kbd> | Delete marked items permanently |
| <kbd>Backspace</kbd> | Parent folder (Explorer) |
| <kbd>→</kbd> / <kbd>←</kbd> | Expand / collapse a duplicate folder (Duplicates) |
| Double-click / <kbd>Enter</kbd> | Open folder, or show the file in Files |

### Scanning the whole system

Your user can't read some system folders (`/root`, parts of `/var`, …). StarkClean still scans
everything else, marks those folders with 🔒 and shows a banner:

- **Read with Admin Access…** asks for your password once and reads just those folders.
- **Scan Entire Computer as Administrator…** (welcome screen or Scan menu) does a full scan,
  then reads all locked folders the same way.

Only a read-only `find` runs as root. The StarkClean window always stays a normal user app.

## Performance

### End to end (home folder, 1.79M files, warm cache)

| Step | v1.1.0 | v1.2.0 |
|---|---:|---:|
| Click **Scan** → results on screen | 5.5 s | **2.7 s** |
| Scan + cleanup suggestions | 4.4 s | **2.5 s** |
| Find duplicates (files ≥ 10 MiB, 152 groups) | 37 s | **11 – 13 s** |
| Update after a delete | 0.65 s | **< 0.01 s** |
| Window freeze when replacing a scan | 1 – 3 s | **none** (freed in background) |

What changed in 1.2.0:

- **Garbage collector:** the C++ backend builds millions of Python objects at once. Python's
  cycle collector kept walking all of them (0.5 s per sweep, several per scan) and could
  never free any. StarkClean now pauses the collector during the build and freezes the tree
  out of later sweeps. Dropped trees are freed by cutting their parent/child links in a
  background thread, instead of a 1–3 s collector pause.
- **Work done in C++:** files come back already sorted by size, and the file-type summary
  is computed during the build. *Large Files*, *Old Items* and *top files* stop at the size
  threshold instead of scanning every file. Deletes update the summary incrementally.
- **Walker scheduling:** each thread walks depth-first from its own stack and only shares
  work when another thread is idle (context switches 45k → 11k per scan).
- **Cleanup rules:** small files are skipped up front, and system-folder status is inherited
  instead of re-checked per folder.
- **Duplicate finder:** files are hashed by C++ threads (`native/hasher.cpp`, BLAKE2b, GIL
  released), and the first pass compares each file's first *and last* 64 KiB, so fewer
  files need a full read. Python threads with `hashlib` are the fallback.
- **GUI:** only the visible tab is rebuilt after a scan or delete; other tabs refresh when
  opened. List sorting is one Python sort instead of a Python comparator called by GTK.

### Scan backends

StarkClean has three interchangeable scan backends. All three produce identical trees: on a
static tree (`/usr`, 500k files) the file and folder checksums match exactly.

| Backend | How it walks | Home folder<br><sub>1.79M files, 242k folders</sub> | `/usr`<br><sub>499k files, 55k folders</sub> |
|---|---|---:|---:|
| **C++** (default) | `native/walker.cpp`: worker threads with `openat` / `fstatat`, tree built in C, GIL released | **2.3 – 3.2 s** | **0.6 – 1.0 s** |
| `find` (fallback) | parallel `find` processes, output parsed in Python | 10.1 – 10.8 s | 2.3 s |
| Pure Python | `os.scandir` walk | 12.1 – 12.3 s | 3.0 s |

<sub>Warm cache, 8-core machine, SSD. Times include building the tree and the file-type summary.
The Python backends were measured with v1.1.0.
Peak memory is about 1.3 GB for 1.8M files with the C++ backend, about 1.1 GB with the others.</sub>

The Python versions spend most of their time creating one Python object per file under the
GIL, so extra threads barely help. The C++ walker does all filesystem calls and tree building
in native threads, and creates the final nodes directly as C structs (`NodeBase`), so the rest
of the app uses them like normal Python objects.

The app uses the C++ backend when `starkclean/_native.abi3.so` is built, and falls back to
`find` (or pure Python) otherwise. The module uses CPython's stable ABI, so one build works on
Python 3.12 and newer. Force a backend for comparison with `STARKCLEAN_NATIVE=0`, or
`scanner.scan(path, backend="native" | "find" | "python")`.

## How it works

```mermaid
flowchart LR
    A[Scan root] --> B["Work queue<br/>(C++)"]
    B --> C1["thread 1<br/>openat + fstatat"]
    B --> C2["thread 2<br/>openat + fstatat"]
    B --> C3["thread N<br/>openat + fstatat"]
    C1 & C2 & C3 --> D["Build tree of<br/>C-backed nodes"]
    D --> E["Aggregate sizes<br/>post-order"]
    E --> F{"Unreadable<br/>folders?"}
    F -- "no" --> G[Views]
    F -- "yes, user clicks<br/>Read with Admin Access" --> H["pkexec find<br/>(one password prompt)"]
    H --> I["Graft into tree<br/>update totals"]
    I --> G
    G --> V1[Overview] & V2[Explorer] & V3[Large Files] & V4[Duplicates] & V5[Old Items] & V6[Cleanup]
```

- **Disk usage** is `st_blocks × 512`, like `du` and `ncdu`. Hard links are counted once, and symlinks are never followed.
- **Skipped filesystems:** virtual, RAM, network and image filesystems are not entered
  (`/proc`, `/sys`, `/dev`, `/run`, tmpfs, squashfs snaps, overlay, NFS/CIFS, FUSE).
  **Stay on One Filesystem** in the main menu also skips other disks, like `ncdu -x`.
- **Speed:** a C++ thread pool walks the tree with `openat`/`fstatat`, without holding the
  GIL, then builds the tree directly as C structs. Without the compiled module, StarkClean
  uses parallel `find` processes, or a pure-Python walker if `find` is missing.
- **Duplicates:** files are grouped by size, then by a hash of their first and last 64 KiB,
  then by a full BLAKE2 hash, so most files are never read in full.
- **Duplicate folders:** a signature of names and sizes, computed from the scan without
  reading anything, picks candidate folders. Every file inside them is then hashed
  (head+tail first, in full only where folders still match). Only the outermost copies are
  listed: if `A` and `B` match, `A/x` and `B/x` show inside them, not again.

## Safety

```mermaid
flowchart TD
    M[Marked items] --> P{"Protected path?<br/>/usr, /etc, /boot, ~ itself…"}
    P -- yes --> X[Refused]
    P -- no --> R["Re-check on disk:<br/>gone? changed since scan?<br/>needs root?"]
    R --> C["Confirm dialog:<br/>paths, total size, warnings"]
    C -- "user items" --> T["Trash (default)<br/>or permanent delete"]
    C -- "root-owned items" --> A["Second confirmation:<br/>Delete as Administrator?"]
    A --> K["pkexec rm<br/>(password prompt)"]
    T & K --> V["Verify every path is gone"]
    V --> U["Update tree, charts,<br/>lists, suggestions"]
```

- **Trash by default:** deletions can be undone from the Trash until you empty it.
- **Never deleted:** OS trees (`/usr`, `/etc`, `/boot`, `/bin`, `/lib*`, …), top-level folders, and your home folder itself.
- **Loud warnings** for personal and config data: `~/.ssh`, `~/.gnupg`, `~/.config`, `~/Documents`, `~/Pictures`, …
- **Changed since the scan:** a file whose size or date changed after the scan is flagged before you confirm.
- **Admin deletes** of root-owned items need a separate confirmation and your password, and are permanent.
- **Verification:** after deleting, each path is checked. Anything still present is reported as failed, never counted as freed.

## Development

```text
starkclean/
├── scanner.py      # backends, mounts, admin graft, large/old queries, in-place node removal
├── duplicates.py   # identical files and folders: size → partial hash → full BLAKE2
├── suggestions.py  # cleanup rules (safe / review / caution)
├── deleter.py      # trash / permanent / pkexec delete, protected paths
├── widgets.py      # donut chart, usage bars, ColumnView helpers
└── app.py          # GTK4 / libadwaita UI
tests/test_core.py  # backend tests (no GUI needed)
data/               # .desktop file, app icon, AppStream metainfo
native/             # walker.cpp (C++ scanner), hasher.cpp (BLAKE2b file hashing), build.sh
packaging/          # build-deb.sh
```

```bash
native/build.sh                            # build the C++ scanner
python3 -m unittest -v tests/test_core.py  # includes a C++ vs Python parity test
STARKCLEAN_NATIVE=0 python3 -m unittest tests/test_core.py
```

## License

[MIT](LICENSE)
