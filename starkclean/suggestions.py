"""Rule-based cleanup suggestions built from a scan result."""

import os
import re
import time

from .util import human_age

SAFE, REVIEW, CAUTION = "safe", "review", "caution"
RISK_ORDER = {SAFE: 0, REVIEW: 1, CAUTION: 2}
RISK_LABELS = {SAFE: "Safe", REVIEW: "Review", CAUTION: "Caution"}

MIN_SIZE = 1024 * 1024  # ignore suggestions smaller than 1 MiB

# Paths where name-pattern rules must not fire (system-managed content).
SYSTEM_PREFIXES = ("/usr", "/etc", "/boot", "/bin", "/sbin", "/lib", "/lib32", "/lib64",
                   "/libx32", "/opt", "/snap", "/var", "/proc", "/sys", "/dev", "/run", "/srv")

INSTALLER_EXT = (".deb", ".rpm", ".iso", ".appimage", ".run", ".exe", ".msi", ".dmg",
                 ".zip", ".tar.gz", ".tgz", ".tar.xz", ".tar.bz2", ".7z", ".rar", ".snap")
SAFE_CACHE_DIRS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
                   ".ipynb_checkpoints", ".parcel-cache", ".sass-cache", ".eslintcache",
                   ".nox", ".tox", ".hypothesis", ".turbo"}
CORE_RE = re.compile(r"^core(\.\d+)?$")
ROTATED_LOG_RE = re.compile(r"\.(\d+|gz|xz|old)$")


def _is_system(p):
    return any(p == s or p.startswith(s + "/") for s in SYSTEM_PREFIXES)


class Suggestion:
    __slots__ = ("node", "path", "size", "title", "reason", "risk", "command", "category")

    def __init__(self, node, title, reason, risk, category, command=None, path=None, size=None):
        self.node = node
        self.path = path or (node.path() if node else "")
        self.size = size if size is not None else (node.size if node else 0)
        self.title = title
        self.reason = reason
        self.risk = risk
        self.command = command
        self.category = category

    @property
    def deletable(self):
        return self.node is not None and self.command is None


def build(result, dup_groups=None, now=None):
    now = now or time.time()
    home = os.path.expanduser("~")
    out = []
    claimed = set()   # ids of nodes already covered by a suggestion (skip their subtree)

    def add(node, title, reason, risk, category, command=None):
        if node is None or node.gone or id(node) in claimed:
            return
        if node.size < MIN_SIZE:
            return
        claimed.add(id(node))
        out.append(Suggestion(node, title, reason, risk, category, command))

    def find(p):
        return result.find(p)

    # ---- Known caches and system locations -------------------------------------------
    cache = find(f"{home}/.cache")
    if cache is not None and cache.children:
        for c in cache.children:
            add(c, f"App cache: {c.name}",
                "Cached data that the application rebuilds automatically. "
                "Close the app first.", SAFE, "Caches")
        claimed.add(id(cache))

    trash = find(f"{home}/.local/share/Trash")
    if trash is not None:
        add(trash, "Trash",
            "Files you already deleted. Removing them here empties the Trash permanently.",
            SAFE, "Trash")

    for path, title, reason, risk, cat, cmd in [
        (f"{home}/.thumbnails", "Old thumbnail cache", "Image previews; regenerated on demand.",
         SAFE, "Caches", None),
        (f"{home}/.npm/_cacache", "npm download cache", "Packages npm can download again.",
         SAFE, "Developer caches", None),
        (f"{home}/.cache/yarn", "Yarn cache", "Packages Yarn can download again.",
         SAFE, "Developer caches", None),
        (f"{home}/.gradle/caches", "Gradle caches", "Downloaded build dependencies. "
         "Next build re-downloads them.", REVIEW, "Developer caches", None),
        (f"{home}/.m2/repository", "Maven repository", "Downloaded Java dependencies. "
         "Next build re-downloads them.", REVIEW, "Developer caches", None),
        (f"{home}/.cargo/registry", "Cargo registry cache", "Downloaded Rust crates.",
         REVIEW, "Developer caches", None),
        (f"{home}/go/pkg/mod", "Go module cache", "Go marks these files read-only; "
         "use the command instead.", REVIEW, "Developer caches", "go clean -modcache"),
        (f"{home}/.local/share/Steam/steamapps/shadercache", "Steam shader cache",
         "Rebuilt when games start.", SAFE, "Caches", None),
        ("/var/cache/apt/archives", "APT package cache",
         "Downloaded .deb files of installed packages.", SAFE, "System",
         "sudo apt clean"),
        ("/var/crash", "Crash reports", "Old application crash dumps.", SAFE, "System", None),
        ("/var/lib/snapd/cache", "Snap download cache", "Cached snap downloads.",
         SAFE, "System", None),
        ("/var/log/journal", "Systemd journal", "System logs. Shrink them safely with the "
         "command.", REVIEW, "System", "sudo journalctl --vacuum-size=200M"),
        ("/var/lib/docker", "Docker data", "Unused images, containers and build cache.",
         REVIEW, "System", "docker system prune"),
    ]:
        n = find(path)
        if n is not None:
            add(n, title, reason, risk, cat, cmd)

    snaps = find("/var/lib/snapd/snaps")
    if snaps is not None and snaps.size > 1024 ** 3:
        add(snaps, "Old snap revisions",
            "Snap keeps disabled older revisions of every app. Remove them with the command.",
            REVIEW, "System",
            "snap list --all | awk '/disabled/{print $1, $3}' | "
            "while read n r; do sudo snap remove \"$n\" --revision=\"$r\"; done")

    for flat in (f"{home}/.local/share/flatpak", "/var/lib/flatpak"):
        n = find(flat)
        if n is not None and n.size > 1024 ** 3:
            add(n, "Flatpak runtimes",
                "Unused Flatpak runtimes can be removed with the command.",
                REVIEW, "System", "flatpak uninstall --unused")

    var_app = find(f"{home}/.var/app")
    if var_app is not None and var_app.children:
        for app in var_app.children:
            if app.children:
                for c in app.children:
                    if c.name == "cache":
                        add(c, f"Flatpak app cache: {app.name}",
                            "Cache of a Flatpak app; rebuilt automatically.", SAFE, "Caches")

    varlog = find("/var/log")
    if varlog is not None and varlog.children:
        stack = [varlog]
        while stack:
            d = stack.pop()
            for c in d.children:
                if c.is_dir:
                    if c.name != "journal":
                        stack.append(c)
                elif ROTATED_LOG_RE.search(c.name):
                    add(c, f"Rotated log: {c.name}", "Archived old log file.", SAFE, "Logs")

    # ---- Walk the tree for developer artefacts and stray files ------------------------
    downloads = os.path.join(home, "Downloads")
    stack = [(result.root, result.root.path())]
    while stack:
        d, p = stack.pop()
        if id(d) in claimed:
            continue
        system = _is_system(p) and not (p == home or p.startswith(home + "/"))
        names = {c.name for c in d.children}
        for c in d.children:
            cp = p.rstrip("/") + "/" + c.name
            if c.is_dir:
                if system:
                    if home.startswith(cp + "/") or cp == home:
                        stack.append((c, cp))  # descend only toward the home folder
                    continue
                age_days = (now - c.newest) / 86400
                if c.name == "node_modules":
                    add(c, "node_modules", f"JavaScript dependencies, unchanged for "
                        f"{human_age(c.newest, now)}. Restore with 'npm install'.",
                        SAFE if age_days > 90 else REVIEW, "Developer artefacts")
                    continue
                if c.name in SAFE_CACHE_DIRS:
                    add(c, f"Tool cache: {c.name}", "Generated by Python/JS tooling; "
                        "recreated automatically.", SAFE, "Developer artefacts")
                    continue
                if c.name in (".venv", "venv", "env") and c.children and \
                        any(x.name == "pyvenv.cfg" for x in c.children) and age_days > 90:
                    add(c, f"Old Python virtualenv: {c.name}", f"Unchanged for "
                        f"{human_age(c.newest, now)}. Recreate from requirements if needed.",
                        REVIEW, "Developer artefacts")
                    continue
                if c.name == "target" and "Cargo.toml" in names:
                    add(c, "Rust build output", "Rebuilt by 'cargo build' (same as "
                        "'cargo clean').", SAFE, "Developer artefacts")
                    continue
                if c.name in ("build", "dist", "cmake-build-debug", "cmake-build-release") and \
                        names & {"pyproject.toml", "setup.py", "package.json", "CMakeLists.txt",
                                 "meson.build", "Makefile"}:
                    add(c, f"Build output: {c.name}", "Generated by the project's build; "
                        "rebuilt on next build.", REVIEW, "Developer artefacts")
                    continue
                if c.name == ".gradle" and names & {"build.gradle", "build.gradle.kts",
                                                     "settings.gradle"}:
                    add(c, "Gradle project cache", "Per-project Gradle cache.", SAFE,
                        "Developer artefacts")
                    continue
                stack.append((c, cp))
            elif c.kind == "f" and not system:
                lname = c.name.lower()
                if CORE_RE.match(c.name):
                    add(c, "Core dump", "Memory dump from a crashed program.", SAFE, "Stray files")
                elif lname.endswith(".log") and c.size > 50 * 1024 ** 2:
                    add(c, f"Large log: {c.name}", "Big log file; usually safe to remove.",
                        REVIEW, "Logs")
                elif lname.endswith((".tmp", ".temp", ".swp", "~", ".bak", ".old", ".crdownload",
                                     ".part")) and c.size > 10 * 1024 ** 2:
                    add(c, f"Temporary/backup file: {c.name}", "Leftover temporary or backup "
                        "file.", REVIEW, "Stray files")
                elif p.startswith(downloads) and lname.endswith(INSTALLER_EXT) and \
                        (now - c.mtime) > 30 * 86400:
                    add(c, f"Old download: {c.name}", f"Installer or archive downloaded "
                        f"{human_age(c.mtime, now)} ago. Probably already installed or "
                        f"extracted.", REVIEW, "Downloads")

    # ---- Duplicates: every copy except the oldest -------------------------------------
    if dup_groups:
        count = 0
        for g in dup_groups:
            keep = g.files[0]
            for f in g.files[1:]:
                if count >= 300:
                    break
                before = len(out)
                add(f, f"Duplicate: {f.name}", f"Identical to {keep.path()}", REVIEW,
                    "Duplicates")
                count += len(out) - before

    # ---- Very old, very large files ----------------------------------------------------
    old_cut = now - 2 * 365 * 86400
    big_old = [f for f in result.files if not f.gone and f.asize >= 500 * 1024 ** 2
               and f.mtime < old_cut]
    big_old.sort(key=lambda f: f.size, reverse=True)
    for f in big_old[:50]:
        add(f, f"Old large file: {f.name}", f"Not modified for {human_age(f.mtime, now)}. "
            "Archive or delete if no longer needed.", CAUTION, "Old files")

    out.sort(key=lambda s: (RISK_ORDER[s.risk], -s.size))
    return out
