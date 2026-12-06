"""Safe deletion: move to Trash or delete permanently, with protected-path checks."""

import errno
import os
import shutil
import stat
import subprocess

HOME = os.path.realpath(os.path.expanduser("~"))

# Deleting anything inside these trees breaks the OS.
PROTECTED_TREES = ("/bin", "/boot", "/dev", "/etc", "/lib", "/lib32", "/lib64", "/libx32",
                   "/proc", "/sbin", "/sys", "/usr", "/run", "/snap")
# Paths that may be deleted but deserve a loud warning.
SENSITIVE = tuple(os.path.join(HOME, p) for p in (
    ".ssh", ".gnupg", ".config", ".local/share/keyrings", ".mozilla", ".thunderbird",
    "Documents", "Pictures", "Desktop", ".password-store", ".pki"))
TRASH_DIR = os.path.join(HOME, ".local/share/Trash")


class DeleteError(Exception):
    def __init__(self, path, message, permission=False):
        super().__init__(message)
        self.path = path
        self.message = message
        self.permission = permission


def protection_reason(path):
    """Return why a path must never be deleted, or None if deletion is allowed."""
    p = os.path.normpath(os.path.abspath(path))
    if p == "/" or p.count("/") < 2:
        return "top-level system folder"
    if p == HOME or HOME.startswith(p + "/"):
        return "your home folder"
    for t in PROTECTED_TREES:
        if p == t or p.startswith(t + "/"):
            return "operating-system files"
    return None


def is_sensitive(path):
    p = os.path.normpath(path)
    return any(p == s or p.startswith(s + "/") for s in SENSITIVE)


def in_trash(path):
    p = os.path.normpath(path)
    return p == TRASH_DIR or p.startswith(TRASH_DIR + "/")


def _rmtree_onexc(func, path, exc):
    # Make read-only entries writable and retry (e.g. Go module cache).
    try:
        parent = os.path.dirname(path)
        os.chmod(parent, os.stat(parent).st_mode | stat.S_IWUSR | stat.S_IXUSR)
        if os.path.isdir(path) and not os.path.islink(path):
            os.chmod(path, os.stat(path).st_mode | stat.S_IWUSR | stat.S_IXUSR)
        func(path)
    except OSError:
        raise exc


def delete_path(path, permanent):
    """Delete one path. Raises DeleteError on failure."""
    reason = protection_reason(path)
    if reason:
        raise DeleteError(path, f"Protected: {reason}")
    if not os.path.lexists(path):
        return  # already gone
    if not permanent and not in_trash(path):
        from gi.repository import Gio, GLib
        try:
            Gio.File.new_for_path(path).trash(None)
            return
        except GLib.Error as e:
            perm = e.matches(Gio.io_error_quark(), Gio.IOErrorEnum.PERMISSION_DENIED)
            raise DeleteError(path, e.message, permission=perm) from None
    try:
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path, onexc=_rmtree_onexc)
        else:
            os.unlink(path)
    except OSError as e:
        perm = e.errno in (errno.EACCES, errno.EPERM)
        raise DeleteError(path, e.strerror or str(e), permission=perm) from None


def delete_as_admin(paths):
    """Delete paths permanently via pkexec. Returns (ok, message)."""
    paths = [p for p in paths if not protection_reason(p)]
    if not paths:
        return False, "Nothing to delete."
    try:
        r = subprocess.run(["pkexec", "rm", "-rf", "--", *paths],
                           capture_output=True, text=True)
    except FileNotFoundError:
        return False, "pkexec is not installed."
    if r.returncode == 0:
        return True, ""
    if r.returncode in (126, 127):
        return False, "Authorization was cancelled or refused."
    return False, (r.stderr or "rm failed").strip()


def empty_trash():
    r = subprocess.run(["gio", "trash", "--empty"], capture_output=True, text=True)
    return r.returncode == 0, r.stderr.strip()
