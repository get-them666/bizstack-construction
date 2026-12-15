import re
import uuid


_UNSAFE_FILENAME_CHARS = re.compile(r"[^A-Za-z0-9._-]+")


def quote_photo_storage_filename(original_filename: str | None) -> str:
    """Return a unique, path-safe filename for an uploaded quote photo."""
    basename = (original_filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    safe_basename = _UNSAFE_FILENAME_CHARS.sub("_", basename).strip("._")
    safe_basename = safe_basename[:120].rstrip("._") or "photo"
    return f"{uuid.uuid4().hex}_{safe_basename}"
