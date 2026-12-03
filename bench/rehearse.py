"""R1 rehearsal (D9): the per-stage/arm rehearsal id, and (later tasks) the offline
``python -m bench proxy rehearse`` command.

The rehearsal id (spec D9 935-948) is one per stage and arm: a sha256 over a sorted, per-root
labeled manifest of the bench source files, the toolchain and the arm's template, and the
stage/plugin-hash/policy/RunSettings scalars. Each entry carries its label, relative POSIX path,
kind, owner-execute bit and content digest; other modes, owners and times are left out. A repeat
with no change gives the same id (so it allows no more smoke attempts); any change gives a new id.
Record mode's id is the fixed text ``record`` (spec 979).

See ``docs/plans/2026-12-03-e4-rehearsal.md``. The ``proxy rehearse`` command (the parent/child
process model, the scripted fake Messages API and the six check-mode checks) is an owner-run
macOS+Docker command built in the later tasks of that plan.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Mapping, Sequence
from pathlib import Path

# The bench source files whose bytes are inputs to the rehearsal id (spec 937-939). scheduler.py is
# NOT hashed whole: its RunSettings values are passed as a scalar instead (spec 939 "the values of
# RunSettings"), so an unrelated scheduler edit does not change the id and end a stage (D5 958-960).
# rehearse.py / rehearse_fake.py and the fixtures dir (spec 941-942) are added when those land.
REHEARSAL_SOURCES: tuple[str, ...] = (
    "proxy.py",
    "proxy_policy.py",
    "proxy_meter.py",
    "budget.py",
    "budget_log.py",
    "backends.py",
    "leak.py",
    "streamjson.py",
    "classify.py",
    "liveness.py",
    "arms.py",
    "arms.toml",
    "patch.py",
    "prompt.md",
    "container/entry.sh",
    "rehearse.py",
    "rehearse_fake.py",
)

_EXCLUDED_DIR_NAMES = frozenset({"__pycache__", ".git"})
_EXCLUDED_FILE_NAMES = frozenset({".DS_Store"})
_EXCLUDED_SUFFIXES = (".pyc", ".pyo")


def _shipped(name: str) -> bool:
    return name not in _EXCLUDED_FILE_NAMES and not name.endswith(_EXCLUDED_SUFFIXES)


def _file_fields(path: Path, rel: str) -> tuple[bool, bytes]:
    """The owner-execute bit and the bytes of a regular file; symlinks and special files are
    refused (reading a FIFO would block; a symlink would leave the hashed set undefined)."""
    mode = path.lstat().st_mode
    if stat.S_ISLNK(mode):
        raise ValueError(f"symlink in rehearsal inputs: {rel}")
    if not stat.S_ISREG(mode):
        raise ValueError(f"not a regular file in rehearsal inputs: {rel}")
    return bool(mode & stat.S_IXUSR), path.read_bytes()


def _line(label: str, rel: str, kind: str, executable: bool, content: bytes) -> str:
    x = "x" if executable else "-"
    return f"{label}\0{rel}\0{kind}\0{x}\0{hashlib.sha256(content).hexdigest()}\n"


def _file_line(label: str, rel: str, path: Path) -> str:
    executable, content = _file_fields(path, rel)
    return _line(label, rel, "file", executable, content)


def _dir_lines(label: str, root: Path) -> list[str]:
    """Every shipped regular file under ``root`` (sorted paths come from the final sort), refusing
    a symlinked file or sub-directory."""
    lines: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _EXCLUDED_DIR_NAMES]
        for d in dirnames:
            if (Path(dirpath) / d).is_symlink():
                raise ValueError(f"symlink in rehearsal inputs: {d}")
        for name in filenames:
            if not _shipped(name):
                continue
            p = Path(dirpath) / name
            lines.append(_file_line(label, p.relative_to(root).as_posix(), p))
    return lines


def rehearsal_id(
    *,
    stage: str,
    plugin_hash: str,
    policy_text: str,
    run_settings: Mapping[str, object],
    source_files: Sequence[tuple[str, Path]],
    dirs: Sequence[tuple[str, Path]],
    record: bool = False,
) -> str:
    """The rehearsal id (spec D9 935-948). ``source_files`` are ``(relative path, absolute path)``
    pairs (the bench sources plus the rehearse code); ``dirs`` are ``(label, directory)`` roots
    (the toolchain with its ``pins.json`` and the arm's template). In record mode the id is the
    fixed text ``record`` (spec 979)."""
    if record:
        return "record"
    lines: list[str] = [_file_line("bench", rel, path) for rel, path in source_files]
    for label, root in dirs:
        lines.extend(_dir_lines(label, root))
    lines.append(_line("scalar", "stage", "scalar", False, stage.encode("utf-8")))
    lines.append(_line("scalar", "plugin_hash", "scalar", False, plugin_hash.encode("utf-8")))
    lines.append(_line("scalar", "policy", "scalar", False, policy_text.encode("utf-8")))
    rs = json.dumps(run_settings, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    lines.append(_line("scalar", "run_settings", "scalar", False, rs.encode("ascii")))
    digest = hashlib.sha256()
    for line in sorted(lines):
        digest.update(line.encode("utf-8"))
    return digest.hexdigest()
