"""The bytes of the E4 budget journal (plan ``2026-11-30-e4-budget-journal.md``).

``<parent>/budget/journal.jsonl`` holds one JSON record per line. A record counts only **with**
its newline: readers ignore the bytes after the last one, even valid JSON, and the next append
cuts exactly these bytes off and syncs that before it writes. A record is synced before
`Log.append` returns. `create` makes the whole directory in one step (temporary directory, sync,
rename), so a ``budget/`` without a valid journal always means that the journal was lost.

Every read and write happens under `journal_lock`. Its file lies next to ``budget/``, so taking
the lock never creates the state.

**Failures block the process.** `create`, `Log.read_new` and `Log.append` each run in a
`_section`, which marks the state directory (its real path and its identity) before it touches
a file. The section removes its
own mark only after a normal end or an error that is raised before the file has changed. Every
other end, ``KeyboardInterrupt`` included, leaves the mark, and the process never uses this
journal again. An ``OSError`` while taking the lock adds a mark that is never removed.

Bytes that another process wrote, or left behind in a crash, are synced before they are returned.
Limit: a disk that loses data after a failed sync but reports a later one as successful cannot
be noticed. Error messages never hold file contents.
"""

from __future__ import annotations

import errno
import json
import math
import os
import secrets
import stat
import sys
import threading
from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Any, NoReturn

from token_sparen.store.jsonstore import StoreBusy, locked

LOCK_TIMEOUT_S = 30.0
DIRNAME, FILENAME, LOCKNAME = "budget", "journal.jsonl", "budget-journal"
_CHUNK = 1 << 20
_FILE_FLAGS = (
    os.O_RDWR
    | getattr(os, "O_BINARY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)  # never wait for a FIFO
)


class JournalError(RuntimeError):
    """Base of every error about the journal."""


class JournalMissing(JournalError):
    """There is no ``budget/`` directory: nothing was set up."""


class JournalLost(JournalError):
    """``budget/`` exists, but its journal is missing or has no complete record."""


class JournalExists(JournalError):
    """`create`: there is already a journal with at least one complete record."""


class JournalInvalid(JournalError):
    """The journal is malformed or unsafe, or it changed while in use."""


class JournalBusy(JournalError):
    """The lock was not free in time; nothing was written."""


class JournalUsage(JournalError):
    """A caller error: `Log.append` without reading first; nothing changed."""


class JournalFailed(JournalError):
    """A file operation failed: this process never uses this journal again."""


# raised only before the file has changed, so a section that ends with one is safe
_SAFE = (JournalMissing, JournalLost, JournalExists, JournalInvalid, JournalUsage)

# --- blocked journals -------------------------------------------------------------------------

_marks: dict[str, set[object]] = {}  # name of a parent (`_names`) -> marks; any mark blocks it
_marks_lock = threading.Lock()
_EVERY = "*"  # a mark under this name blocks every journal


def _failed() -> JournalFailed:
    return JournalFailed("an earlier file operation failed: start a new process")


def _names(root: str) -> tuple[str, ...] | None:
    """The names a parent is blocked under: its real path and, if it exists, its identity (a
    case-insensitive disk has several real paths for one directory). None if the identity
    cannot be read. An inode can be used again after a directory is deleted, which can block a
    new directory too: too much, never too little."""
    try:
        st = os.stat(root)
    except (FileNotFoundError, NotADirectoryError):
        return (root,)
    except OSError:
        return None
    return (root, f"{st.st_dev}:{st.st_ino}") if st.st_ino else (root,)


def _add_mark(root: str) -> None:
    """A permanent mark. Without the identity, another spelling could get around it, so then
    it blocks every journal."""
    mark, names = object(), _names(root) or (root, _EVERY)
    with _marks_lock:
        for name in names:
            _marks.setdefault(name, set()).add(mark)


def _usable_names(root: str) -> tuple[str, ...]:
    """The names of ``root``, or `JournalFailed` if it is blocked or cannot be identified."""
    names = _names(root)
    if names is None:
        _add_mark(root)
        raise _failed()
    return names


def _check_blocked(names: tuple[str, ...]) -> None:
    """The caller holds ``_marks_lock``."""
    if any(_marks.get(name) for name in (*names, _EVERY)):
        raise _failed()


def _check_marks(root: str) -> None:
    names = _usable_names(root)
    with _marks_lock:
        _check_blocked(names)


@contextmanager
def _section(root: str) -> Iterator[None]:
    """One file operation (see the module docstring); never nested."""
    mark, names = object(), _usable_names(root)
    with _marks_lock:
        _check_blocked(names)
        for name in names:
            _marks.setdefault(name, set()).add(mark)

    def release() -> None:
        with _marks_lock:
            for name in names:
                _marks[name].discard(mark)

    try:
        yield
    except _SAFE:
        release()
        raise
    except OSError as exc:
        raise JournalFailed(f"file operation failed: {type(exc).__name__}") from exc
    release()


# --- encoding ---------------------------------------------------------------------------------


def encode(rec: Mapping[str, Any]) -> bytes:
    """``rec`` as one canonical line (sorted keys, compact, ASCII, finite numbers only)."""
    text = json.dumps(
        rec, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    )
    return (text + "\n").encode("ascii")


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("repeated key")
    return out


def _constant(_text: str) -> NoReturn:
    raise ValueError("not a finite number")


def _float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("not a finite number")
    return value


def decode(raw: bytes, *, start: int = 0) -> tuple[list[dict[str, Any]], int]:
    """The complete records of ``raw`` and the offset after its last newline. ``start`` (the
    number of records before ``raw``) is added to the record number in errors."""
    end = raw.rfind(b"\n") + 1
    out: list[dict[str, Any]] = []
    for number, line in enumerate(raw[:end].split(b"\n")[:-1], start + 1):
        try:
            doc = json.loads(
                line.decode("utf-8"),
                object_pairs_hook=_pairs,
                parse_constant=_constant,
                parse_float=_float,
            )
        except (ValueError, RecursionError):
            doc = None
        if not isinstance(doc, dict):  # raised outside the handler: no file content is chained
            raise JournalInvalid(f"record {number} is malformed")
        out.append(doc)
    return out, end


# --- files ------------------------------------------------------------------------------------


def _full_sync(fd: int) -> None:
    if sys.platform != "win32":
        import fcntl

        full = getattr(fcntl, "F_FULLFSYNC", None)  # macOS: fsync leaves data in the drive cache
        if full is not None:
            fcntl.fcntl(fd, full)
            return
    os.fsync(fd)


def sync_file(fd: int) -> None:
    """Flush ``fd`` to stable storage."""
    _full_sync(fd)


def sync_dir(path: Path) -> None:
    """Flush the entries of directory ``path`` (Windows: nothing to do)."""
    if sys.platform == "win32":
        return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _full_sync(fd)
    finally:
        os.close(fd)


def _sync_dirs(root: Path) -> None:
    for path in (root / DIRNAME, root, root.parent):
        sync_dir(path)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def _read_at(fd: int, offset: int, size: int) -> bytes:
    """Up to ``size`` bytes from ``offset`` (fewer only at the end of the file)."""
    os.lseek(fd, offset, os.SEEK_SET)
    parts: list[bytes] = []
    while size > 0:
        part = os.read(fd, min(size, _CHUNK))
        if not part:
            break
        parts.append(part)
        size -= len(part)
    return b"".join(parts)


def _check_private(st: os.stat_result, mode: int, what: str) -> None:
    if sys.platform != "win32" and (st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != mode):
        raise JournalInvalid(f"the {what} must be yours, with mode {mode:04o}")


def _identity(st: os.stat_result) -> tuple[int, int]:
    # the device number of an open file and of its path can differ on Windows
    return (0 if sys.platform == "win32" else st.st_dev, st.st_ino)


def _open_journal(root: Path) -> int:
    """A descriptor of the journal under ``root``, after every safety check."""
    box = root / DIRNAME
    path = box / FILENAME
    try:
        box_st = os.lstat(box)
    except FileNotFoundError:
        raise JournalMissing("there is no budget directory") from None
    if not stat.S_ISDIR(box_st.st_mode):
        raise JournalInvalid("the budget directory is not a real directory")
    _check_private(box_st, 0o700, "budget directory")
    try:
        before = os.lstat(path)
        if not stat.S_ISREG(before.st_mode):
            raise JournalInvalid("the journal is not a regular file")
        _check_private(before, 0o600, "journal")
        fd = os.open(path, _FILE_FLAGS)
    except FileNotFoundError:
        raise JournalLost("the budget directory has no journal") from None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise JournalInvalid("the journal is a link") from None
        raise
    try:
        now = os.fstat(fd)
        known = sys.platform != "win32" or now.st_ino  # 0: Windows does not know it
        if known and _identity(now) != _identity(before):
            raise JournalInvalid("the journal was replaced while it was opened")
    except BaseException:
        os.close(fd)
        raise
    return fd


# --- lock and creation ------------------------------------------------------------------------


def _make_lock_file(path: Path) -> None:
    """`locked` would create it with the umask applied, and might never open it again."""
    try:
        fd = os.open(path, _FILE_FLAGS | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return
    os.close(fd)
    os.chmod(path, 0o600)


@contextmanager
def _hold(root: Path, *, create_parent: bool, timeout: float | None) -> Iterator[None]:
    key = str(root)
    try:
        if create_parent:
            try:
                os.mkdir(root, 0o700)
                os.chmod(root, 0o700)  # whatever the umask is
            except FileExistsError:
                pass
        if not stat.S_ISDIR(os.stat(root).st_mode):  # only a missing one may look missing
            raise FileNotFoundError
        _make_lock_file(root / f"{LOCKNAME}.lock")
        lock = locked(root / LOCKNAME, timeout=LOCK_TIMEOUT_S if timeout is None else timeout)
        lock.__enter__()
    except FileNotFoundError:
        raise JournalMissing("the state directory does not exist") from None
    except StoreBusy:
        raise JournalBusy("the budget journal is locked") from None
    except OSError as exc:
        _add_mark(key)
        raise JournalFailed(f"cannot take the journal lock: {type(exc).__name__}") from exc
    try:
        _check_marks(key)
        yield
    finally:
        lock.__exit__(None, None, None)


def journal_lock(
    parent: Path, *, create_parent: bool = False, timeout: float | None = None
) -> AbstractContextManager[None]:
    """The exclusive journal lock of ``parent``. ``create_parent`` makes ``parent`` itself, but
    nothing above it. Only errors from taking the lock are converted; errors of the ``with``
    block pass unchanged.

    `locked` tightens an existing ``parent`` to 0700. It would also make ``parent`` (and what is
    above it) again if that were deleted between our check and the lock; ``budget/`` would still
    be missing then, so a journal never looks new to an object that has read it."""
    root = Path(os.path.realpath(parent))
    return _hold(root, create_parent=create_parent, timeout=timeout)


def create(parent: Path, first: Mapping[str, Any]) -> None:
    """Create the journal with its first record, in one step. The caller holds
    ``journal_lock(parent, create_parent=True)``. An existing ``budget/`` never changes."""
    root = Path(os.path.realpath(parent))
    data = encode(first)
    with _section(str(root)):
        try:
            os.lstat(root / DIRNAME)
        except FileNotFoundError:  # no other error may look like a missing directory
            pass
        else:
            _refuse_existing(root)
        tmp = root / f"{DIRNAME}-{secrets.token_hex(8)}.tmp"
        os.mkdir(tmp, 0o700)
        os.chmod(tmp, 0o700)  # whatever the umask is, and without an inherited setgid bit
        fd = os.open(tmp / FILENAME, _FILE_FLAGS | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.chmod(tmp / FILENAME, 0o600)
            _write_all(fd, data)
            sync_file(fd)
        finally:
            os.close(fd)
        sync_dir(tmp)
        os.rename(tmp, root / DIRNAME)
        _sync_dirs(root)


def _refuse_existing(root: Path) -> NoReturn:
    fd = _open_journal(root)
    try:
        records, _ = decode(_read_at(fd, 0, os.fstat(fd).st_size))
        if not records:
            raise JournalLost("the journal has no complete record")
        sync_file(fd)
    finally:
        os.close(fd)
    _sync_dirs(root)
    raise JournalExists("there is already a budget journal")


# --- the log ----------------------------------------------------------------------------------


class Log:
    """Reads only what is new, and appends synced records. Every call needs `Log.locked`."""

    def __init__(self, parent: Path) -> None:
        self._root = Path(os.path.realpath(parent))
        self.count = 0  # complete records read or written so far
        self._offset = 0  # after the last complete record
        self._last = b""  # the last complete line
        self._file: tuple[int, int] | None = None  # identity; None before the first read
        self._invalid: str | None = None  # the reason, kept for good

    def locked(self, timeout: float | None = None) -> AbstractContextManager[None]:
        """`journal_lock` of this log's saved path. A missing parent after the first read is a
        permanent `JournalInvalid`."""
        return self._locked(timeout)

    @contextmanager
    def _locked(self, timeout: float | None) -> Iterator[None]:
        self._check_usable()
        lock = _hold(self._root, create_parent=False, timeout=timeout)
        try:
            lock.__enter__()
        except JournalMissing:
            if self._file is None:
                raise
            self._refuse("the state directory disappeared")
        try:
            yield
        finally:
            lock.__exit__(None, None, None)

    def read_new(self) -> list[dict[str, Any]]:
        """The complete records after the last read (the first call: all of them)."""
        self._check_usable()
        try:
            with _section(str(self._root)):
                return self._read()
        except JournalInvalid as exc:
            self._invalid = str(exc)
            raise

    def append(self, rec: Mapping[str, Any]) -> None:
        """Write and sync one record. The caller has called `read_new` since it took the lock."""
        self._check_usable()
        data = encode(rec)
        try:
            with _section(str(self._root)):
                if self._file is None:
                    raise JournalUsage("read_new must come before append")
                self._append(data)
        except JournalInvalid as exc:
            self._invalid = str(exc)
            raise

    def _refuse(self, reason: str) -> NoReturn:
        self._invalid = reason
        raise JournalInvalid(reason)

    def _check_usable(self) -> None:
        if self._invalid is not None:
            raise JournalInvalid(self._invalid)
        if os.path.realpath(self._root) != str(self._root):
            self._refuse("the state directory was replaced by a link")

    def _open(self) -> int:
        try:
            fd = _open_journal(self._root)
        except (JournalMissing, JournalLost):
            if self._file is None:
                raise
            raise JournalInvalid("the journal disappeared") from None
        try:
            self._check_history(fd)
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _check_history(self, fd: int) -> None:
        if self._file is None:
            return
        st = os.fstat(fd)
        if _identity(st) != self._file:
            raise JournalInvalid("the journal was replaced")
        if st.st_size < self._offset:
            raise JournalInvalid("the journal was cut short")
        if _read_at(fd, self._offset - len(self._last), len(self._last)) != self._last:
            raise JournalInvalid("the last record changed")

    def _read(self) -> list[dict[str, Any]]:
        fd = self._open()
        try:
            st = os.fstat(fd)
            raw = _read_at(fd, self._offset, st.st_size - self._offset)
            records, end = decode(raw, start=self.count)
            first = self._file is None
            if first and not records:
                raise JournalLost("the journal has no complete record")
            if records:
                sync_file(fd)
            if first:
                _sync_dirs(self._root)
        finally:
            os.close(fd)
        if records:
            self._last = raw[raw.rfind(b"\n", 0, end - 1) + 1 : end]
            self._offset += end
            self.count += len(records)
        self._file = _identity(st)
        return records

    def _append(self, data: bytes) -> None:
        fd = self._open()
        try:
            tail = os.fstat(fd).st_size - self._offset
            if tail:
                if b"\n" in _read_at(fd, self._offset, tail):
                    raise JournalUsage("append would remove a record that was not read")
                os.ftruncate(fd, self._offset)
                sync_file(fd)
            os.lseek(fd, self._offset, os.SEEK_SET)
            _write_all(fd, data)
            sync_file(fd)
        finally:
            os.close(fd)
        self._offset += len(data)
        self._last = data
        self.count += 1
