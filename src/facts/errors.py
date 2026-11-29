"""Errors whose messages this project authored, and private diagnostics for the rest."""

from datetime import datetime, timezone
import os
from pathlib import Path
import traceback
from uuid import uuid4


class ProjectError(Exception):
    """Marker: the message was written by this project and is safe to show an operator.

    Never interpolate driver exception text, connection URLs or credentials into one.
    """


class FactsError(ProjectError, ValueError):
    pass


class FactsRuntimeError(ProjectError, RuntimeError):
    pass


def save_traceback(root, label, error):
    """Write the full traceback to an owner-only file; return its path or None.

    Driver errors (psycopg, botocore) can carry connection details, so the file
    stays under ignored storage/diagnostics, which backups also exclude.
    """
    try:
        storage = Path(root) / "storage"
        folder = storage / "diagnostics"
        # A redirected folder could place the traceback where a backup would collect it.
        if storage.is_symlink() or not storage.is_dir() or folder.is_symlink():
            return None
        folder.mkdir(exist_ok=True, mode=0o700)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        # Dot-prefixed: backups skip hidden files at any depth, so a nested root's traces stay out too.
        path = folder / f".{stamp}-{label}-{uuid4().hex[:8]}.txt"
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            stream.write("".join(traceback.format_exception(error)))
        return path
    except Exception:
        return None


def failure_message(title, error, root, label):
    """One operator-facing line: project messages verbatim, anything else redacted."""
    if isinstance(error, ProjectError):
        return f"{title} failed: {error}"
    saved = save_traceback(root, label, error)
    where = (
        f"Full traceback (may contain connection details): {saved}" if saved else "No traceback file could be written"
    )
    return (
        f"{title} failed: {type(error).__name__}. The message is withheld because driver errors can carry "
        f"credentials. {where}"
    )
