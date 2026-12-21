"""Read-only detection of working tree changes during exploration commands."""

from __future__ import annotations

import hashlib
import os
import stat
import subprocess
from pathlib import Path

WARNING = (
    "<kaipi:guard>WARNING: the working tree changed during exploration. "
    "Stay read-only. Report the change without undoing it.</kaipi:guard>"
)


def _git(cwd: Path, *args: str) -> bytes | None:
    try:
        result = subprocess.run(["git", "--no-optional-locks", *args], cwd=cwd, capture_output=True)
    except OSError:
        return None
    return result.stdout if result.returncode == 0 else None


def is_repo(cwd: Path) -> bool:
    return _git(cwd, "rev-parse", "--show-toplevel") is not None


def fingerprint(cwd: Path) -> bytes | None:
    """Compare HEAD and non-ignored changes without adding files to Git's object store."""
    top = _git(cwd, "rev-parse", "--show-toplevel")
    if not top:
        return None
    root = Path(os.fsdecode(top.removesuffix(b"\n")))
    status = _git(
        cwd, "status", "--porcelain", "-z", "--no-renames", "-uall", "--", ":/", ":(exclude).kaipi"
    )
    if status is None:
        return None
    digest = hashlib.sha256(_git(cwd, "rev-parse", "--verify", "HEAD") or b"")
    digest.update(status)
    # Status alone misses edits to already modified or untracked files.
    for entry in status.split(b"\0"):
        if not entry:
            continue
        path = root / os.fsdecode(entry[3:])  # XY followed by a space and a raw path
        try:
            mode = path.lstat().st_mode
            digest.update(str(mode).encode())
            if stat.S_ISREG(mode):
                with path.open("rb") as f:
                    digest.update(hashlib.file_digest(f, "sha256").digest())
            elif stat.S_ISLNK(mode):
                digest.update(os.fsencode(path.readlink()))
        except OSError:
            continue  # deleted, unreadable, or moved during the check
    return digest.digest()
