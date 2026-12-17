"""
File safety utilities for TeslaUSB.

Provides guards to prevent accidental deletion or overwriting of critical
files — most importantly the USB disk images (*.img) that Tesla records to.

Every code path that deletes files MUST call is_protected_file() first.
"""

import logging
import os
import stat
import sqlite3
from enum import Enum
from pathlib import Path
from typing import NamedTuple, Optional

logger = logging.getLogger(__name__)

VAULT = Path('/var/lib/teslausb-incidents')

# Lazy-load GADGET_DIR to avoid circular imports at module level
_gadget_dir = None


def _get_gadget_dir():
    global _gadget_dir
    if _gadget_dir is None:
        from config import GADGET_DIR
        _gadget_dir = os.path.realpath(GADGET_DIR)
    return _gadget_dir


def _resolve(path: Path) -> Path:
    try:
        return path.resolve(strict=True)
    except FileNotFoundError:
        return path.resolve()


def incident_key():
    return VAULT.with_suffix('.ed25519')


def incident_requests():
    return VAULT.with_suffix('.requests')


def _reserved(path: Path, vault: Path) -> bool:
    return ".conflicts" in path.parts or path.is_relative_to(vault)


def is_protected_file(path: str) -> bool:
    """Protect incident and conflict trees even with no readable ledger."""
    try:
        candidate = Path(path).absolute()
        vault = _resolve(VAULT)
        real = _resolve(candidate)
        if (incident_key() in (candidate, real) or _reserved(candidate, VAULT)
                or _reserved(real, vault) or candidate.is_relative_to(incident_requests())
                or real.is_relative_to(_resolve(incident_requests()))):
            return True
        # unlink removes the directory entry even when the link points outside.
        if candidate.is_symlink() and _reserved(_resolve(candidate.parent), vault):
            return True
        if real.name.lower().endswith(".img") and real.is_relative_to(_get_gadget_dir()):
            logger.warning("BLOCKED: protected IMG file: %s", real)
            return True
    except (OSError, ValueError, RuntimeError) as exc:
        logger.warning("Cannot establish safe deletion for %s: %s", path, exc)
        return True
    return False


def safe_remove(path: str) -> bool:
    """Remove a file only if it is not protected.

    Args:
        path: File to remove.

    Returns:
        True if the file was removed, False if it was protected or missing.

    Raises:
        OSError: If removal fails for a reason other than file-not-found.
    """
    if is_protected_file(path):
        logger.error("REFUSED to delete protected file: %s", path)
        return False
    try:
        os.remove(path)
        return True
    except FileNotFoundError:
        return False


class DeleteOutcome(Enum):
    """Three-valued result for :func:`safe_delete_archive_video`.

    Distinguishes the three semantically-different "did not delete"
    cases so callers can react appropriately without re-probing the
    filesystem (which would also double-log the BLOCKED warning).
    """

    DELETED = "deleted"      # File was removed from disk.
    PROTECTED = "protected"  # is_protected_file refused (e.g. *.img).
    MISSING = "missing"      # File didn't exist (FileNotFoundError).
    ERROR = "error"          # Other OSError (permissions, I/O, etc.).


class DeleteResult(NamedTuple):
    """Outcome + bytes freed for :func:`safe_delete_archive_video`.

    ``outcome`` carries the ternary state; ``bytes_freed`` is the size
    of the deleted file (only meaningful when outcome is DELETED, but
    will be 0 for an actually-deleted 0-byte file too — callers should
    use ``outcome is DeleteOutcome.DELETED`` for the boolean test, not
    ``bytes_freed > 0``).
    """

    outcome: "DeleteOutcome"
    bytes_freed: int


def archive_file_identity(st: os.stat_result) -> tuple[int, ...]:
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def safe_delete_archive_video(path: str, *, expected: Optional[tuple[int, ...]] = None) -> DeleteResult:
    """The single doorway for deleting an archived video file.

    Every code path in TeslaUSB that deletes a clip from the local archive
    (retention prune, size trim, free-space trim, corrupt-file purge,
    non-driving prune, watchdog retention, manual cleanup, video-panel
    delete) MUST go through this function. Calling ``os.remove`` /
    ``os.unlink`` directly on archive files is a contract violation —
    past data-loss incidents were caused by a delete path that bypassed
    the protected-file check.

    The helper:

    * Refuses to delete any file flagged by :func:`is_protected_file`
      and returns ``DeleteOutcome.PROTECTED``.
    * Reads the file size BEFORE removing so the caller can update its
      bytes-freed accounting.
    * Returns ``DeleteOutcome.MISSING`` for ``FileNotFoundError`` so
      loops over many candidate files don't blow up on transient races.
    * Returns ``DeleteOutcome.ERROR`` (with a WARNING log) for other
      ``OSError`` so callers can surface "skipped (unwritable)" without
      re-probing the filesystem.

    Geodata reconciliation (``mapping_service.purge_deleted_videos``)
    is intentionally NOT done here — it would create a circular-import
    risk and the May 7 contract requires the caller to control which
    rows get NULL'd. Callers that hold a list of
    successfully-deleted paths should call ``purge_deleted_videos``
    themselves after the loop finishes.

    Args:
        path: Absolute path to the archived video to delete.
        expected: Retention scan identity. Keep replacements and modified clips.

    Returns:
        :class:`DeleteResult` with ``outcome`` and ``bytes_freed``.
        ``bytes_freed`` is the file size at the moment of deletion;
        ``0`` for any non-DELETED outcome (and also for a real 0-byte
        delete, so use ``outcome is DeleteOutcome.DELETED`` for the
        boolean test).
    """
    if is_protected_file(path):
        return DeleteResult(DeleteOutcome.PROTECTED, 0)
    try:
        if expected is None:
            size = os.path.getsize(path)
        else:
            current = os.lstat(path)
            if not stat.S_ISREG(current.st_mode) or archive_file_identity(current) != expected:
                return DeleteResult(DeleteOutcome.PROTECTED, 0)
            size = current.st_size
    except FileNotFoundError:
        return DeleteResult(DeleteOutcome.MISSING, 0)
    except OSError as e:
        logger.warning(
            "safe_delete_archive_video: stat failed for %s: %s", path, e,
        )
        return DeleteResult(DeleteOutcome.ERROR, 0)
    try:
        if expected is None:
            from services.archive_queue import record_manual_deletion
            record_manual_deletion(path)
        os.remove(path)
    except FileNotFoundError:
        return DeleteResult(DeleteOutcome.MISSING, 0)
    except (OSError, sqlite3.Error) as e:
        logger.warning(
            "safe_delete_archive_video: failed to remove %s: %s", path, e,
        )
        return DeleteResult(DeleteOutcome.ERROR, 0)
    return DeleteResult(DeleteOutcome.DELETED, int(size))


def safe_rmtree(path: str) -> bool:
    """Remove a directory tree only if it contains no protected files.

    Scans the tree first; if ANY protected file is found the entire
    operation is refused.

    Args:
        path: Directory to remove.

    Returns:
        True if removed, False if refused or missing.
    """
    import shutil

    if not os.path.isdir(path) or is_protected_file(path):
        return False

    errors = []
    for directory, dirs, files in os.walk(path, onerror=errors.append):
        for name in dirs + files:
            if is_protected_file(os.path.join(directory, name)):
                return False
    if errors:
        logger.warning("Refusing to remove incompletely scanned tree %s: %s", path, errors[0])
        return False

    from services.archive_queue import record_manual_deletion
    try:
        record_manual_deletion(path, tree=True)
    except (OSError, sqlite3.Error) as error:
        logger.warning("Failed to record folder deletion: %s", error)
        return False
    shutil.rmtree(path)
    return True
