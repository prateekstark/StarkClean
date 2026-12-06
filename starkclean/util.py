"""Formatting helpers and file-type classification."""

import time

_UNITS = ("B", "KiB", "MiB", "GiB", "TiB", "PiB")


def human_size(n):
    """Format a byte count, e.g. 1536 -> '1.5 KiB'."""
    n = float(n)
    for unit in _UNITS:
        if abs(n) < 1024 or unit == _UNITS[-1]:
            if unit == "B":
                return f"{int(n)} B"
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PiB"


def human_count(n):
    return f"{n:,}"


def human_date(ts):
    if not ts:
        return "—"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def human_age(ts, now=None):
    """Relative age, e.g. '3 years', '5 days'."""
    if not ts:
        return "—"
    now = now or time.time()
    days = (now - ts) / 86400
    if days < 0:
        return "in the future"
    if days < 1:
        return "today"
    if days < 60:
        return f"{int(days)} days"
    if days < 730:
        return f"{int(days / 30.44)} months"
    return f"{days / 365.25:.1f} years"


CATEGORIES = {
    "Video": {"mp4", "mkv", "avi", "mov", "webm", "flv", "wmv", "m4v", "mpg", "mpeg", "ts", "3gp"},
    "Audio": {"mp3", "flac", "wav", "ogg", "opus", "m4a", "aac", "wma", "aiff"},
    "Images": {"jpg", "jpeg", "png", "gif", "bmp", "webp", "tiff", "tif", "svg", "heic", "raw",
               "cr2", "nef", "arw", "dng", "psd", "xcf", "ico", "avif"},
    "Documents": {"pdf", "doc", "docx", "odt", "xls", "xlsx", "ods", "ppt", "pptx", "odp",
                  "txt", "md", "rtf", "epub", "csv", "tex"},
    "Archives": {"zip", "tar", "gz", "tgz", "bz2", "xz", "zst", "7z", "rar", "lz4", "lzma"},
    "Disk images & packages": {"iso", "img", "qcow2", "vdi", "vmdk", "vhd", "vhdx", "deb", "rpm",
                               "snap", "appimage", "flatpak", "dmg", "exe", "msi", "run"},
    "Code": {"py", "js", "ts", "c", "h", "cpp", "hpp", "cc", "rs", "go", "java", "kt", "rb",
             "php", "sh", "html", "css", "json", "xml", "yaml", "yml", "toml", "ipynb", "lua",
             "swift", "cs", "scala", "sql"},
    "Data & models": {"db", "sqlite", "sqlite3", "pt", "pth", "ckpt", "safetensors", "onnx",
                      "h5", "hdf5", "npy", "npz", "pkl", "pickle", "parquet", "arrow", "bin",
                      "gguf", "tfrecord", "lmdb", "mdb"},
    "Logs": {"log"},
}
_EXT_TO_CAT = {ext: cat for cat, exts in CATEGORIES.items() for ext in exts}

CATEGORY_ICONS = {
    "Video": "video-x-generic-symbolic",
    "Audio": "audio-x-generic-symbolic",
    "Images": "image-x-generic-symbolic",
    "Documents": "x-office-document-symbolic",
    "Archives": "package-x-generic-symbolic",
    "Disk images & packages": "media-optical-symbolic",
    "Code": "text-x-generic-symbolic",
    "Data & models": "application-x-addon-symbolic",
    "Logs": "text-x-generic-symbolic",
    "Other": "text-x-generic-symbolic",
}


_TAR_COMPRESS = {"gz", "xz", "bz2", "zst"}


def extension(name):
    i = name.rfind(".")
    if i <= 0:
        return ""
    ext = name[i + 1:].lower()
    if ext in _TAR_COMPRESS and name[:i].lower().endswith(".tar"):
        return "tar"
    return ext


def category_of(name):
    return _EXT_TO_CAT.get(extension(name), "Other")
