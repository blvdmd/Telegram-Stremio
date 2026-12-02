from typing import Optional

COMPOUND_SUFFIXES = (".tar.gz", ".tar.bz2", ".tar.xz")
API_NAME_MAX_BYTES = 250  # headroom under the 255-byte name limit of SMB and most filesystems


def _compound_suffix(filename: str) -> str:
    return next((s for s in COMPOUND_SUFFIXES if filename[-len(s):].lower() == s), "")


def get_file_extension(filename: Optional[str]) -> str:
    """Lower-case extension without the dot; compound archive extensions are kept whole."""
    if not filename:
        return ""
    compound = _compound_suffix(filename)
    if compound:
        return compound[1:]
    if "." in filename:
        return filename.rsplit(".", 1)[-1].lower()
    return ""


def sanitize_filename(filename: Optional[str], max_bytes: int = API_NAME_MAX_BYTES) -> Optional[str]:
    """Cut a name to max_bytes of UTF-8 for API output, keeping its extension.

    A character split at the cut is dropped, so the result can be a few bytes under the limit.
    """
    if not filename:
        return filename
    encoded = filename.encode("utf-8")
    if len(encoded) <= max_bytes:
        return filename

    compound = _compound_suffix(filename)
    dot = len(filename) - len(compound) if compound else filename.rfind(".")
    base, ext = (filename[:dot], filename[dot:]) if dot > 0 else (filename, "")

    room = max_bytes - len(ext.encode("utf-8"))
    if room <= 0:
        return encoded[:max_bytes].decode("utf-8", errors="ignore")
    return base.encode("utf-8")[:room].decode("utf-8", errors="ignore") + ext
