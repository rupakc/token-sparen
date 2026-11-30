"""File layer of the E4 budget journal (plan 2026-11-30-e4-budget-journal.md, Task 1)."""

from __future__ import annotations

import contextlib
import errno
import json
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from bench import budget_log as bl
from token_sparen.store.jsonstore import StoreBusy

REPO_ROOT = Path(__file__).resolve().parents[2]
POSIX = pytest.mark.skipif(os.name != "posix", reason="POSIX modes, links or directory syncs")
HOST: dict[str, Any] = {"kind": "host", "at": 1}
X: dict[str, Any] = {"kind": "x"}


@pytest.fixture(autouse=True)
def _fresh_process() -> Iterator[None]:
    bl._marks.clear()
    yield
    bl._marks.clear()


def new_process() -> None:
    """Stands in for a new process: no path is blocked."""
    bl._marks.clear()


def _create(parent: Path, first: dict[str, Any] = HOST) -> None:
    with bl.journal_lock(parent, create_parent=True):
        bl.create(parent, first)


def _new(parent: Path) -> tuple[bl.Log, Path]:
    _create(parent)
    return bl.Log(parent), parent / "budget" / "journal.jsonl"


def _read(log: bl.Log) -> list[dict[str, Any]]:
    with log.locked():
        return log.read_new()


def _append(log: bl.Log, rec: dict[str, Any]) -> None:
    with log.locked():
        log.read_new()
        log.append(rec)


def _tail(path: Path, data: bytes) -> None:
    with path.open("ab") as fh:
        fh.write(data)


def _env() -> dict[str, str]:
    names = ("HOME", "USERPROFILE", "PATH", "SYSTEMROOT")
    return {k: os.environ[k] for k in names if k in os.environ}


def _python(code: str, *args: str) -> str:
    env = _env()
    proc = subprocess.run(
        [sys.executable, "-c", code, *args], cwd=REPO_ROOT, env=env, capture_output=True, text=True
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def _raiser(exc: BaseException) -> Callable[..., Any]:
    def fail(*_a: Any, **_k: Any) -> Any:
        raise exc

    return fail


# --- encoding ---------------------------------------------------------------------------------


def test_encode_is_one_canonical_line() -> None:
    assert bl.encode({"b": 1, "a": "é"}) == b'{"a":"\\u00e9","b":1}\n'
    with pytest.raises(ValueError):
        bl.encode({"a": float("nan")})


def test_decode_ignores_a_valid_record_without_its_newline() -> None:
    assert bl.decode(b'{"a":1}\n{"a":2}') == ([{"a": 1}], 8)
    assert bl.decode(b"") == ([], 0)


@pytest.mark.parametrize(
    "line",
    [
        b"\n",
        b"[]\n",
        b"{\n",
        b'{"a":1,"a":2}\n',
        b'{"a":NaN}\n',
        b'{"a":Infinity}\n',
        b'{"a":1e999}\n',
        b"\xff\n",
        b'{"a":' + b"9" * 10_000 + b"}\n",
        b'{"a":' + b"[" * 100_000 + b"]" * 100_000 + b"}\n",
    ],
    ids=["empty", "list", "torn", "twice", "nan", "inf", "1e999", "utf8", "digits", "deep"],
)
def test_decode_refuses_malformed_complete_lines(line: bytes) -> None:
    with pytest.raises(bl.JournalInvalid, match="record 6"):
        bl.decode(line, start=5)


# --- creation ---------------------------------------------------------------------------------


def test_create_then_read(tmp_path: Path) -> None:
    log, path = _new(tmp_path)
    assert _read(log) == [HOST] and _read(log) == [] and log.count == 1
    assert {p.name for p in tmp_path.iterdir()} <= {"budget", "budget-journal.lock"}
    if os.name == "posix":
        assert path.parent.stat().st_mode & 0o777 == 0o700
        assert path.stat().st_mode & 0o777 == 0o600


def test_missing_and_lost_are_different(tmp_path: Path) -> None:
    with pytest.raises(bl.JournalMissing):
        _read(bl.Log(tmp_path))
    box = tmp_path / "budget"
    box.mkdir(mode=0o700)
    path = box / "journal.jsonl"
    for content in (None, b"", b'{"kind":"host"}'):
        if content is not None:
            path.write_bytes(content)
            path.chmod(0o600)
        with pytest.raises(bl.JournalLost):
            _read(bl.Log(tmp_path))
        with pytest.raises(bl.JournalLost):
            _create(tmp_path)
        assert (path.read_bytes() if path.exists() else None) == content


def test_a_failed_create_before_the_rename_is_not_a_lost_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as m:
        m.setattr(bl, "sync_file", _raiser(OSError(errno.EIO, "x")))
        with pytest.raises(bl.JournalFailed):
            _create(tmp_path)
    assert not (tmp_path / "budget").exists()
    new_process()
    with pytest.raises(bl.JournalMissing):
        _read(bl.Log(tmp_path))
    _create(tmp_path)
    assert _read(bl.Log(tmp_path)) == [HOST]


@pytest.mark.parametrize("exc", [KeyboardInterrupt(), OSError(errno.EIO, "x")], ids=["int", "os"])
@pytest.mark.parametrize(
    "step",
    [
        "mkdir",
        "write",
        "sync_file",
        pytest.param("sync_tmp", marks=POSIX),
        "before_rename",
        "after_rename",
        pytest.param("sync_box", marks=POSIX),
        pytest.param("sync_parent", marks=POSIX),
        pytest.param("sync_above", marks=POSIX),
    ],
)
def test_create_stopped_at_every_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str, exc: BaseException
) -> None:
    parent = tmp_path / "state"
    parent.mkdir(mode=0o700)
    real_rename, real_dir = os.rename, bl.sync_dir

    def rename(src: Any, dst: Any) -> None:
        if step == "before_rename":
            raise exc
        real_rename(src, dst)
        if step == "after_rename":
            raise exc

    def sync_dir(path: Path) -> None:
        name = {"budget": "sync_box", "state": "sync_parent"}.get(path.name)
        if path == parent.parent:
            name = "sync_above"
        elif name is None:
            name = "sync_tmp"
        if name == step:
            raise exc
        real_dir(path)

    with monkeypatch.context() as m:
        m.setattr(bl.os, "rename", rename)
        m.setattr(bl, "sync_dir", sync_dir)
        if step in ("mkdir", "write"):
            m.setattr(bl.os, step, _raiser(exc))
        elif step == "sync_file":
            m.setattr(bl, "sync_file", _raiser(exc))
        expected = KeyboardInterrupt if isinstance(exc, KeyboardInterrupt) else bl.JournalFailed
        with pytest.raises(expected), bl.journal_lock(parent):
            bl.create(parent, HOST)
    with pytest.raises(bl.JournalFailed):
        _read(bl.Log(parent))
    new_process()
    if step in ("after_rename", "sync_box", "sync_parent", "sync_above"):
        synced: list[str] = []
        monkeypatch.setattr(bl, "sync_file", lambda fd: synced.append("file"))
        monkeypatch.setattr(bl, "sync_dir", lambda p: synced.append(p.name))
        with pytest.raises(bl.JournalExists):
            _create(parent)
        assert sorted(synced) == sorted(["file", "budget", "state", tmp_path.name])
    else:
        assert not (parent / "budget").exists()
        _create(parent)
    assert _read(bl.Log(parent)) == [HOST]


@pytest.mark.parametrize(
    "case",
    [
        "malformed",
        "file_as_budget",
        "directory_as_journal",
        pytest.param("mode", marks=POSIX),
        pytest.param("link", marks=POSIX),
    ],
)
def test_create_with_an_unusable_budget(tmp_path: Path, case: str) -> None:
    box = tmp_path / "budget"
    path = box / "journal.jsonl"
    if case == "file_as_budget":
        box.write_bytes(b"x")
    else:
        _create(tmp_path)
    if case == "malformed":
        _tail(path, b"nonsense\n")
    elif case == "directory_as_journal":
        path.unlink()
        path.mkdir()
    elif case == "mode":
        path.chmod(0o644)
    elif case == "link":
        box.rename(tmp_path / "other")
        box.symlink_to(tmp_path / "other")

    def names() -> list[str]:  # taking the lock may create its file
        found = [p for p in tmp_path.rglob("*") if p.suffix != ".lock"]
        return sorted(f"{p} {p.lstat().st_mode} {p.is_file() and p.read_bytes()!r}" for p in found)

    before = names()
    with pytest.raises(bl.JournalInvalid):
        _create(tmp_path)
    assert names() == before


def test_create_with_an_unreadable_journal_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, path = _new(tmp_path)
    before = path.read_bytes()
    with monkeypatch.context() as m:
        m.setattr(bl.os, "read", _raiser(OSError(errno.EIO, "x")))
        with pytest.raises(bl.JournalFailed):
            _create(tmp_path)
    assert path.read_bytes() == before


def test_an_unreadable_budget_is_never_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    box = tmp_path / "budget"
    box.mkdir(mode=0o700)
    inode = box.stat().st_ino
    real = os.lstat

    def lstat(path: Any, *args: Any, **kw: Any) -> os.stat_result:
        if str(path).endswith("budget"):
            raise OSError(errno.EIO, "x")
        return real(path, *args, **kw)

    with monkeypatch.context() as m, bl.journal_lock(tmp_path):
        m.setattr(bl.os, "lstat", lstat)
        with pytest.raises(bl.JournalFailed):
            bl.create(tmp_path, HOST)
    assert box.stat().st_ino == inode and list(box.iterdir()) == []


@POSIX
@pytest.mark.parametrize("existing", [True, False])
def test_the_umask_does_not_change_the_modes(tmp_path: Path, existing: bool) -> None:
    parent = tmp_path / "state"
    if existing:
        parent.mkdir(mode=0o700)
    old = os.umask(0o377)
    try:
        _create(parent)
    finally:
        os.umask(old)
    assert _read(bl.Log(parent)) == [HOST]
    modes = {p.name: p.stat().st_mode & 0o7777 for p in [parent, *parent.rglob("*")]}
    assert modes == {
        "state": 0o700,
        "budget": 0o700,
        "journal.jsonl": 0o600,
        "budget-journal.lock": 0o600,
    }


@pytest.mark.parametrize("read_before", [False, True])
def test_an_unreadable_parent_is_not_a_missing_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read_before: bool
) -> None:
    log, _ = _new(tmp_path)
    if read_before:
        _read(log)
    with monkeypatch.context() as m:
        m.setattr(bl.Path, "is_dir", lambda _self: False)  # Python 3.14 hides every OSError
        m.setattr(bl.os, "stat", _raiser(OSError(errno.EIO, "x")))
        with pytest.raises(bl.JournalFailed), log.locked():
            pass
    with pytest.raises(bl.JournalFailed), log.locked():
        pass


def test_two_first_creates_make_one_journal(tmp_path: Path) -> None:
    barrier = threading.Barrier(2)
    results: dict[int, str] = {}

    def run(n: int) -> None:
        barrier.wait()
        try:
            _create(tmp_path, {"kind": "host", "at": n})
            results[n] = "created"
        except bl.JournalError as exc:
            results[n] = type(exc).__name__

    threads = [threading.Thread(target=run, args=(n,)) for n in (1, 2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results.values()) == ["JournalExists", "created"]
    winner = next(n for n, r in results.items() if r == "created")
    assert _read(bl.Log(tmp_path)) == [{"kind": "host", "at": winner}]


# --- lock and parent --------------------------------------------------------------------------


def test_taking_the_lock_does_not_create_the_state(tmp_path: Path) -> None:
    with bl.journal_lock(tmp_path):
        pass
    assert not (tmp_path / "budget").exists()
    _create(tmp_path)


def test_a_missing_parent_is_not_created(tmp_path: Path) -> None:
    parent = tmp_path / "state"
    with pytest.raises(bl.JournalMissing), bl.journal_lock(parent):
        pass
    assert not parent.exists()
    _create(parent)
    if os.name == "posix":
        assert parent.stat().st_mode & 0o777 == 0o700


def test_only_the_parent_is_created(tmp_path: Path) -> None:
    with (
        pytest.raises(bl.JournalMissing),
        bl.journal_lock(tmp_path / "a" / "b", create_parent=True),
    ):
        pass
    assert not (tmp_path / "a").exists()


def test_a_busy_lock_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bl, "LOCK_TIMEOUT_S", 0.05)
    with bl.journal_lock(tmp_path):
        with pytest.raises(bl.JournalBusy), bl.journal_lock(tmp_path):
            pass
    with bl.journal_lock(tmp_path):
        pass


def test_errors_in_the_locked_block_pass_unchanged(tmp_path: Path) -> None:
    for exc in (OSError("mine"), StoreBusy("mine")):
        with pytest.raises(type(exc)) as err, bl.journal_lock(tmp_path):
            raise exc
        assert err.value is exc
    _create(tmp_path)


def test_an_interruption_while_taking_the_lock_does_not_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = tmp_path / "state"
    real_mkdir = os.mkdir

    def mkdir(path: Any, mode: int = 0o777) -> None:
        real_mkdir(path, mode)
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(bl.os, "mkdir", mkdir)
        with pytest.raises(KeyboardInterrupt), bl.journal_lock(parent, create_parent=True):
            pass
    with monkeypatch.context() as m:
        m.setattr(bl, "locked", _raiser(KeyboardInterrupt()))
        with pytest.raises(KeyboardInterrupt), bl.journal_lock(parent):
            pass
    _create(parent)


# --- appending --------------------------------------------------------------------------------


def test_append_survives_a_kill_at_every_byte(tmp_path: Path) -> None:
    rec = {"kind": "y", "n": 12}
    line = bl.encode(rec)
    for n in range(len(line) + 1):
        parent = tmp_path / str(n)
        _, path = _new(parent)
        _tail(path, line[:n])
        accepted = [HOST, rec] if n == len(line) else [HOST]
        assert _read(bl.Log(parent)) == accepted
        _append(bl.Log(parent), X)
        assert _read(bl.Log(parent)) == [*accepted, X]


def test_the_tail_is_cut_off_and_synced_before_the_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log, path = _new(tmp_path)
    _read(log)
    _tail(path, b'{"torn":1}')
    calls: list[str] = []
    real = {"ftruncate": os.ftruncate, "write": os.write, "sync": bl.sync_file}

    def spy(name: str) -> Callable[..., Any]:
        def call(*args: Any) -> Any:
            calls.append(name)
            return real[name](*args)

        return call

    with log.locked():
        log.read_new()
        monkeypatch.setattr(bl.os, "ftruncate", spy("ftruncate"))
        monkeypatch.setattr(bl.os, "write", spy("write"))
        monkeypatch.setattr(bl, "sync_file", spy("sync"))
        log.append(X)
    assert calls == ["ftruncate", "sync", "write", "sync"]


def test_short_writes_are_finished(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log, _ = _new(tmp_path)
    real = os.write
    with monkeypatch.context() as m:
        m.setattr(bl.os, "write", lambda fd, data: real(fd, bytes(data[:3])))
        _append(log, X)
    assert _read(bl.Log(tmp_path)) == [HOST, X]


def test_a_failed_sync_ends_this_log_but_the_record_survives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = tmp_path / "one"
    log, path = _new(parent)
    with log.locked():
        log.read_new()
        with monkeypatch.context() as m:
            m.setattr(bl, "sync_file", _raiser(OSError(errno.EIO, "x")))
            with pytest.raises(bl.JournalFailed):
                log.append(X)
    before = path.read_bytes()
    for use in (
        lambda: _read(log),
        lambda: _append(log, X),
        lambda: _read(bl.Log(parent)),
        lambda: _create(parent),
        lambda: bl.create(parent, HOST),
        lambda: bl.journal_lock(parent).__enter__(),
    ):
        with pytest.raises(bl.JournalFailed):
            use()
    monkeypatch.chdir(tmp_path)
    with pytest.raises(bl.JournalFailed):
        _read(bl.Log(Path("one")))
    assert path.read_bytes() == before
    _create(tmp_path / "two")  # another journal still works
    code = (
        "import json, sys\nfrom pathlib import Path\nfrom bench import budget_log as bl\n"
        "log = bl.Log(Path(sys.argv[1]))\n"
        "with log.locked():\n    print(json.dumps(log.read_new()))\n"
    )
    assert json.loads(_python(code, str(parent))) == [HOST, X]


def test_a_failed_write_ends_this_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log, _ = _new(tmp_path)
    real, calls = os.write, [0]

    def write(fd: int, data: Any) -> int:
        calls[0] += 1
        if calls[0] > 1:
            raise OSError(errno.ENOSPC, "x")
        return real(fd, bytes(data[:3]))

    with monkeypatch.context() as m:
        m.setattr(bl.os, "write", write)
        with pytest.raises(bl.JournalFailed):
            _append(log, X)
    for use in (
        lambda: _read(log),
        lambda: _append(log, X),
        lambda: _read(bl.Log(tmp_path)),
        lambda: _create(tmp_path),
    ):
        with pytest.raises(bl.JournalFailed):
            use()
    new_process()
    assert _read(bl.Log(tmp_path)) == [HOST]


@pytest.mark.parametrize("where", ["lock", "open", "read"])
def test_errors_outside_append_fail_the_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    log, _ = _new(tmp_path)
    target: tuple[Any, str] = {
        "lock": (bl, "locked"),
        "open": (bl.os, "open"),
        "read": (bl.os, "read"),
    }[where]
    real_open = os.open

    def fail_journal(path: Any, *args: Any, **kw: Any) -> int:
        if str(path).endswith("journal.jsonl"):
            raise OSError(errno.EIO, "x")
        return real_open(path, *args, **kw)

    with monkeypatch.context() as m:
        fail = fail_journal if where == "open" else _raiser(OSError(errno.EIO, "x"))
        m.setattr(*target, fail)
        with pytest.raises(bl.JournalFailed):
            _read(log)
    with pytest.raises(bl.JournalFailed):
        _read(bl.Log(tmp_path))


@pytest.mark.parametrize("exc", [KeyboardInterrupt, MemoryError])
@pytest.mark.parametrize("step", ["read", "ftruncate", "write", "sync", "after_sync"])
def test_an_interruption_blocks_the_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str, exc: type[BaseException]
) -> None:
    log, path = _new(tmp_path)
    _read(log)
    _tail(path, b"torn")
    real_sync, syncs = bl.sync_file, [0]

    def sync(fd: int) -> None:
        syncs[0] += 1
        if syncs[0] == 2 and step == "sync":
            raise exc
        real_sync(fd)
        if syncs[0] == 2 and step == "after_sync":
            raise exc

    with log.locked():
        if step != "read":
            log.read_new()
        with monkeypatch.context() as m:
            if step in ("sync", "after_sync"):
                m.setattr(bl, "sync_file", sync)
            else:
                m.setattr(bl.os, step, _raiser(exc()))
            with pytest.raises(exc):
                if step == "read":
                    log.read_new()
                else:
                    log.append(X)
    with pytest.raises(bl.JournalFailed), bl.journal_lock(tmp_path):
        pass
    new_process()
    fresh = bl.Log(tmp_path)
    expected = [HOST, X] if step in ("sync", "after_sync") else [HOST]
    assert _read(fresh) == expected
    _append(fresh, {"kind": "z"})
    assert _read(bl.Log(tmp_path)) == [*expected, {"kind": "z"}]


@pytest.mark.parametrize(
    "exc",
    [bl.JournalMissing, bl.JournalLost, bl.JournalExists, bl.JournalInvalid, bl.JournalUsage],
)
def test_a_section_releases_listed_errors(tmp_path: Path, exc: type[Exception]) -> None:
    key = os.path.realpath(tmp_path)
    with pytest.raises(exc), bl._section(key):
        raise exc("x")
    with bl._section(key):
        pass


@pytest.mark.parametrize(
    "exc",
    [
        bl.JournalFailed,
        bl.JournalError,
        RuntimeError,
        RecursionError,
        ValueError,
        KeyboardInterrupt,
    ],
)
def test_a_section_keeps_every_other_error(tmp_path: Path, exc: type[BaseException]) -> None:
    key = os.path.realpath(tmp_path)
    with pytest.raises(exc), bl._section(key):
        raise exc("x")
    with pytest.raises(bl.JournalFailed), bl._section(key):
        pass


def test_waiting_threads_are_not_blocked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log, other = _new(tmp_path)[0], bl.Log(tmp_path)
    inside, go, waiting = threading.Event(), threading.Event(), threading.Event()
    real = bl.sync_file
    seen: list[Any] = []

    def slow(fd: int) -> None:
        inside.set()
        go.wait(10)
        real(fd)

    def wait_and_read() -> None:
        try:
            seen.append(_read(other))
        except bl.JournalError as exc:
            seen.append(exc)

    with log.locked():
        log.read_new()
        monkeypatch.setattr(bl, "sync_file", slow)
        writer = threading.Thread(target=log.append, args=(X,))
        writer.start()
        assert inside.wait(10)
        real_locked = bl.locked

        def locked(*args: Any, **kw: Any) -> Any:
            waiting.set()
            return real_locked(*args, **kw)

        monkeypatch.setattr(bl, "locked", locked)
        reader = threading.Thread(target=wait_and_read)
        reader.start()
        assert waiting.wait(10)
        reader.join(0.1)
        assert reader.is_alive() and seen == []
        go.set()
        writer.join()
    reader.join()
    assert seen == [[HOST, X]]


@pytest.mark.parametrize("exc", [KeyboardInterrupt(), OSError("x")], ids=["interrupt", "os"])
def test_a_second_call_under_the_same_lock_is_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc: BaseException
) -> None:
    log, path = _new(tmp_path)
    with log.locked():
        log.read_new()
        with monkeypatch.context() as m:
            m.setattr(bl, "sync_file", _raiser(exc))
            with pytest.raises((KeyboardInterrupt, bl.JournalFailed)):
                log.append(X)
        before = path.read_bytes()
        for use in (log.read_new, lambda: log.append(X), lambda: bl.create(tmp_path, HOST)):
            with pytest.raises(bl.JournalFailed):
                use()
        assert path.read_bytes() == before


def test_another_threads_success_does_not_erase_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = os.path.realpath(tmp_path)
    errors: list[BaseException] = []

    def fail_to_lock() -> None:
        try:
            with bl.journal_lock(tmp_path):
                pass
        except bl.JournalError as exc:
            errors.append(exc)

    with monkeypatch.context() as m:
        m.setattr(bl, "locked", _raiser(OSError(errno.EIO, "x")))
        with bl._section(key):
            t = threading.Thread(target=fail_to_lock)
            t.start()
            t.join()
    assert [type(e) for e in errors] == [bl.JournalFailed]
    with pytest.raises(bl.JournalFailed), bl.journal_lock(tmp_path):
        pass


# --- other writers and changed files ----------------------------------------------------------


def test_read_new_sees_other_writers(tmp_path: Path) -> None:
    a, _ = _new(tmp_path)
    assert _read(a) == [HOST]
    _append(bl.Log(tmp_path), X)
    assert _read(a) == [X]
    _append(a, {"kind": "y"})
    assert _read(a) == [] and a.count == 3
    assert _read(bl.Log(tmp_path)) == [HOST, X, {"kind": "y"}]


def test_found_records_are_synced_before_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = tmp_path / "state"
    _new(parent)
    synced: list[str] = []
    real_file, real_dir = bl.sync_file, bl.sync_dir
    monkeypatch.setattr(bl, "sync_file", lambda fd: (synced.append("file"), real_file(fd))[1])
    monkeypatch.setattr(bl, "sync_dir", lambda p: (synced.append(p.name), real_dir(p))[1])
    log, other = bl.Log(parent), bl.Log(parent)
    assert _read(log) == [HOST]
    assert sorted(synced) == sorted(["file", "budget", "state", tmp_path.name])
    _append(other, X)
    synced.clear()
    assert _read(log) == [X] and synced == ["file"]
    assert _read(log) == [] and synced == ["file"]
    _append(other, X)
    monkeypatch.setattr(bl, "sync_file", _raiser(OSError(errno.EIO, "x")))
    with pytest.raises(bl.JournalFailed):
        _read(log)
    assert log.count == 2


@POSIX
def test_a_failed_directory_sync_returns_no_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log, _ = _new(tmp_path)
    monkeypatch.setattr(bl, "sync_dir", _raiser(OSError(errno.EIO, "x")))
    with pytest.raises(bl.JournalFailed):
        _read(log)
    assert log.count == 0


def _swap(path: Path) -> None:
    copy = path.with_name("copy")
    shutil.copy2(path, copy)
    os.replace(copy, path)


@pytest.mark.parametrize("change", ["parent", "file", "budget", "copy", "empty", "edit"])
def test_a_changed_history_is_refused(tmp_path: Path, change: str) -> None:
    parent = tmp_path / "state"
    log, path = _new(parent)
    _append(log, X)
    content = path.read_bytes()
    away = tmp_path / "away"
    moved = {"parent": parent, "budget": path.parent, "file": path}.get(change)
    if moved is not None:
        moved.rename(away)
    elif change == "copy":
        _swap(path)
    elif change == "empty":
        path.write_bytes(b"")
    else:
        path.write_bytes(content[:-4] + b"z" + content[-3:])
    with pytest.raises(bl.JournalInvalid):
        _read(log)
    if moved is not None:
        away.rename(moved)
    else:
        path.write_bytes(content)
    with pytest.raises(bl.JournalInvalid):
        _read(log)


def test_append_never_removes_an_unread_record(tmp_path: Path) -> None:
    log, path = _new(tmp_path)
    with log.locked(), pytest.raises(bl.JournalUsage):
        log.append(X)
    _read(log)
    _append(bl.Log(tmp_path), X)
    before = path.read_bytes()
    with log.locked(), pytest.raises(bl.JournalUsage):
        log.append({"kind": "y"})
    assert path.read_bytes() == before
    _append(log, {"kind": "y"})
    assert _read(bl.Log(tmp_path)) == [HOST, X, {"kind": "y"}]
    with log.locked():
        log.read_new()
        path.write_bytes(b"")
        with pytest.raises(bl.JournalInvalid):
            log.append(X)
    assert path.read_bytes() == b""


def test_append_refuses_a_file_replaced_after_the_read(tmp_path: Path) -> None:
    log, path = _new(tmp_path)
    with log.locked():
        log.read_new()
        _swap(path)
        before = path.read_bytes()
        with pytest.raises(bl.JournalInvalid):
            log.append(X)
    assert path.read_bytes() == before


def test_a_read_never_sees_a_tail_being_repaired(tmp_path: Path) -> None:
    log, _ = _new(tmp_path)
    got = _read(log)
    code = (
        "import sys\nfrom pathlib import Path\nfrom bench import budget_log as bl\n"
        "parent = Path(sys.argv[1])\nlog = bl.Log(parent)\n"
        "bl.sync_file = lambda fd: None\n"
        "for n in range(200):\n"
        "    with log.locked():\n"
        "        log.read_new()\n"
        "        with open(parent / 'budget' / 'journal.jsonl', 'ab') as fh:\n"
        "            fh.write(b'{\"torn\":\"' + b'x' * 50)\n"
        "    with log.locked():\n"
        "        log.read_new()\n"
        "        log.append({'n': n})\n"
    )
    env = _env()
    proc = subprocess.Popen([sys.executable, "-c", code, str(tmp_path)], cwd=REPO_ROOT, env=env)
    while proc.poll() is None:
        got += _read(log)
    assert proc.returncode == 0
    got += _read(log)
    assert got == [HOST, *({"n": n} for n in range(200))]


def test_read_cost_does_not_grow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log, path = _new(tmp_path)
    last = bl.encode({"n": 999})
    _tail(path, b"".join(bl.encode({"n": n}) for n in range(1000)))
    assert len(_read(log)) == 1001
    sizes: list[int] = []
    real = os.read

    def read(fd: int, n: int) -> bytes:
        data = real(fd, n)
        sizes.append(len(data))
        return data

    monkeypatch.setattr(bl.os, "read", read)
    with log.locked():
        assert log.read_new() == []
        assert sum(sizes) <= len(last)
        sizes.clear()
        log.append(X)
        assert sum(sizes) <= len(last)


# --- unsafe files and names -------------------------------------------------------------------


@POSIX
@pytest.mark.parametrize("case", ["file_link", "dir_link", "file_mode", "dir_mode", "fifo"])
def test_unsafe_files_are_refused(tmp_path: Path, case: str) -> None:
    _, path = _new(tmp_path)
    if case == "file_link":
        path.rename(tmp_path / "other")
        path.symlink_to(tmp_path / "other")
    elif case == "dir_link":
        path.parent.rename(tmp_path / "other")
        path.parent.symlink_to(tmp_path / "other")
    elif case == "file_mode":
        path.chmod(0o644)
    elif case == "dir_mode":
        path.parent.chmod(0o755)
    else:
        path.unlink()
        os.mkfifo(path, 0o600)
    with pytest.raises(bl.JournalInvalid):
        _read(bl.Log(tmp_path))


@POSIX
@pytest.mark.parametrize("how", ["copy", "link"])
def test_a_file_swapped_while_it_is_opened_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    _, path = _new(tmp_path)
    real = os.open

    def swap_then_open(name: Any, *args: Any, **kw: Any) -> int:
        if Path(name) == path:
            if how == "copy":
                _swap(path)
            else:
                path.rename(tmp_path / "other")
                path.symlink_to(tmp_path / "other")
        return real(name, *args, **kw)

    monkeypatch.setattr(bl.os, "open", swap_then_open)
    with pytest.raises(bl.JournalInvalid):
        _read(bl.Log(tmp_path))


def test_one_journal_has_one_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    parent = tmp_path / "state"
    _new(parent)
    monkeypatch.chdir(tmp_path)
    relative = bl.Log(Path("state"))
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(tmp_path / "elsewhere")
    assert _read(relative) == [HOST]
    monkeypatch.chdir(tmp_path)
    names = [Path("state")]
    if os.name == "posix":
        (tmp_path / "link").symlink_to(parent)
        names.append(tmp_path / "link")
    with contextlib.suppress(KeyboardInterrupt), bl._section(os.path.realpath(parent)):
        raise KeyboardInterrupt
    for name in names:
        with pytest.raises(bl.JournalFailed):
            _read(bl.Log(name))


def test_another_spelling_of_the_same_directory_is_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A case-insensitive disk: ``realpath`` keeps the caller's spelling."""
    parent, other = tmp_path / "state", tmp_path / "STATE"
    _new(parent)
    if not other.exists():
        pytest.skip("this disk is case-sensitive")
    with pytest.raises(KeyboardInterrupt), bl._section(os.path.realpath(parent)):
        raise KeyboardInterrupt
    with pytest.raises(bl.JournalFailed):
        _read(bl.Log(other))
    with pytest.raises(bl.JournalFailed), bl.journal_lock(other):
        pass


@pytest.mark.parametrize("when", ["mark", "check"])
def test_a_parent_that_cannot_be_identified_blocks_every_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    root, other = os.path.realpath(tmp_path / "a"), tmp_path / "b"
    _create(Path(root))
    _create(other)
    with monkeypatch.context() as m:
        m.setattr(bl.os, "stat", _raiser(OSError(errno.EIO, "x")))
        if when == "mark":
            bl._add_mark(root)
        else:
            with pytest.raises(bl.JournalFailed):
                bl._check_marks(root)
    for parent in (Path(root), other):  # ``other`` could be another name of the first one
        with pytest.raises(bl.JournalFailed):
            _read(bl.Log(parent))


def test_a_blocked_log_reports_the_block_before_a_caller_error(tmp_path: Path) -> None:
    log, _ = _new(tmp_path)
    with log.locked():
        bl._add_mark(os.path.realpath(tmp_path))
        with pytest.raises(bl.JournalFailed):
            log.append(X)


@POSIX
def test_a_saved_path_that_moves_is_refused(tmp_path: Path) -> None:
    parent, moved = tmp_path / "state", tmp_path / "moved"
    log, _ = _new(parent)
    _read(log)
    parent.rename(moved)
    parent.symlink_to(moved)
    with pytest.raises(bl.JournalInvalid):
        _read(log)
    assert not any(bl._marks.values())  # the old path was never used again
    parent.unlink()
    moved.rename(parent)
    with pytest.raises(bl.JournalInvalid):
        _read(log)
    assert _read(bl.Log(parent)) == [HOST]


@POSIX
@pytest.mark.parametrize("existing", [True, False])
def test_the_directories_are_always_synced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: bool
) -> None:
    parent = tmp_path / "state"
    if existing:
        parent.mkdir(mode=0o700)
    events: list[str] = []
    real_dir, real_rename = bl.sync_dir, os.rename

    def sync_dir(path: Path) -> None:
        events.append("tmp" if path.name.endswith(".tmp") else path.name)
        real_dir(path)

    def rename(src: Any, dst: Any) -> None:
        events.append("rename")
        real_rename(src, dst)

    monkeypatch.setattr(bl, "sync_dir", sync_dir)
    monkeypatch.setattr(bl.os, "rename", rename)
    three = sorted(["budget", "state", tmp_path.name])
    if existing:  # a process that was stopped after the rename: the next read syncs too
        with monkeypatch.context() as m:
            m.setattr(bl, "sync_dir", lambda p: p.name.endswith(".tmp") or _raiser(OSError())())
            with pytest.raises(bl.JournalFailed):
                _create(parent)
        new_process()
        events.clear()
        assert _read(bl.Log(parent)) == [HOST] and sorted(events) == three
        shutil.rmtree(parent / "budget")
        events.clear()
    _create(parent)
    assert events[:2] == ["tmp", "rename"] and sorted(events[2:]) == three
    events.clear()
    with pytest.raises(bl.JournalExists):
        _create(parent)
    assert sorted(events) == three
    events.clear()
    _read(bl.Log(parent))
    assert sorted(events) == three


def test_imports_stay_small() -> None:
    banned = [f"bench.{m}" for m in ("ledger", "quota", "cli", "pilot", "backends")]
    code = f"import sys, bench.budget_log\nprint([m for m in {banned!r} if m in sys.modules])"
    assert _python(code) == "[]"
