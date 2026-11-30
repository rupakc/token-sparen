"""Durable state of the API-key pilot (docs/plans/2026-11-30-e4-api-key-pilot.md, D2).

``<home>/.token-sparen-bench/pilot/`` with the home of the password database. One
``attempt-N.json`` per commitment (created exclusively and synced before any container starts)
and one atomic ``result-N.json`` that carries the verdict. A missing, unreadable or invalid
result, or any verdict but ``go``, blocks every later attempt, so a crash at any point after a
commitment stops the pilot for good. Nothing here recreates or removes state.
"""

from __future__ import annotations

import contextlib
import json
import os
import stat
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from bench.credentials import CliError
from token_sparen.store.jsonstore import StoreBusy, locked

STATE_PARENT = ".token-sparen-bench"
STATE_NAME = "pilot"
STATE_ENV = "TOKEN_SPAREN_BENCH_STATE"  # E4's override: refused here
PLAN = "plan.json"
LOCK = "runner"  # `jsonstore.locked` adds ".lock"
SUBDIRS = ("secret", "runs", "state-in")
MAX_DOC_BYTES = 1 << 20
RESULT_KEYS = frozenset(
    {
        "version",
        "attempt",
        "task",
        "arm",
        "plan_sha256",
        "verdict",
        "reason",
        "scanned",
        "cost_usd",
        "wall_s",
        "status",
        "subtype",
        "budget_end",
        "model",
        "models",
        "claude_code_version",
        "api_key_source",
        "num_turns",
        "duration_ms",
        "tokens",
    }
)


def passwd_home() -> str:
    """The user's home from the password database, never from the environment."""
    import pwd

    return pwd.getpwuid(os.getuid()).pw_dir


def state_dir() -> Path:
    home = passwd_home()
    if os.environ.get("HOME") != home:
        raise CliError("$HOME differs from the home directory of the password database")
    if STATE_ENV in os.environ:
        raise CliError(f"{STATE_ENV} is set: the pilot state cannot be moved")
    return Path(home) / STATE_PARENT / STATE_NAME


# --------------------------------------------------------------------------- durable files


def sync_fd(fd: int) -> None:
    """Flush ``fd`` to stable storage (`F_FULLFSYNC` where it exists: macOS ``fsync`` leaves
    data in the drive's cache)."""
    import fcntl

    full = getattr(fcntl, "F_FULLFSYNC", None)
    if full is not None:
        fcntl.fcntl(fd, full)
    else:
        os.fsync(fd)


def sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        sync_fd(fd)
    finally:
        os.close(fd)


def fill(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def rename(src: Path, dst: Path) -> None:
    os.rename(src, dst)


def create(path: Path, data: bytes) -> None:
    """Create ``path`` (it must not exist), write ``data`` and sync the file."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        fill(fd, data)
        sync_fd(fd)
    finally:
        os.close(fd)


def encode(doc: Mapping[str, Any]) -> bytes:
    text = json.dumps(doc, indent=2, sort_keys=True, allow_nan=False)
    return (text + "\n").encode("ascii")


def require_private(path: Path, *, directory: bool) -> None:
    """``path`` is a real directory (0700) or regular file (0600) owned by the user."""
    try:
        st = path.lstat()
    except OSError as exc:
        raise CliError(f"pilot state: {path.name} is missing or unreadable") from exc
    kind = stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode)
    mode = 0o700 if directory else 0o600
    if not kind or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != mode:
        what = "directory" if directory else "file"
        raise CliError(f"pilot state: {path.name} must be a real {what}, yours, mode {mode:04o}")


def _no_constant(name: str) -> float:
    raise ValueError(f"{name} is not valid JSON")


def read_bytes(path: Path) -> bytes:
    """A private state file, read without following a link, at most `MAX_DOC_BYTES`."""
    require_private(path, directory=False)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as fh:
            data = fh.read(MAX_DOC_BYTES + 1)
    except OSError as exc:
        raise CliError(f"pilot state: {path.name} is unreadable") from exc
    if len(data) > MAX_DOC_BYTES:
        raise CliError(f"pilot state: {path.name} is too large")
    return data


def parse(data: bytes, name: str) -> dict[str, Any]:
    try:
        doc = json.loads(data.decode("utf-8"), parse_constant=_no_constant)
    except (ValueError, RecursionError) as exc:
        raise CliError(f"pilot state: {name} is invalid") from exc
    if not isinstance(doc, dict):
        raise CliError(f"pilot state: {name} is invalid")
    return doc


# --------------------------------------------------------------------------- directory, lock


def _require_parent(parent: Path) -> None:
    """E4 may have made it, so its mode is not ours to fix; a link could swap the state."""
    try:
        st = parent.lstat()
    except OSError as exc:
        raise CliError("there is no pilot state: run init first") from exc
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise CliError(f"{parent.name} must be a real directory owned by you")


def create_state(state: Path) -> None:
    """Create the state directory exclusively (its parent too when missing)."""
    parent = state.parent
    with contextlib.suppress(FileExistsError):
        os.mkdir(parent, 0o700)
    _require_parent(parent)
    try:
        os.mkdir(state, 0o700)
    except FileExistsError as exc:
        raise CliError("the pilot state already exists: init runs once") from exc
    for directory in (state, parent, parent.parent):
        sync_dir(directory)


def require_state(state: Path) -> None:
    """Checked before `hold_lock`, which would create a missing directory."""
    _require_parent(state.parent)
    require_private(state, directory=True)
    require_private(state / PLAN, directory=False)


@contextlib.contextmanager
def hold_lock(state: Path) -> Iterator[None]:
    lock = state / f"{LOCK}.lock"
    if os.path.lexists(lock):
        require_private(lock, directory=False)
    with contextlib.ExitStack() as held:
        try:
            held.enter_context(locked(state / LOCK, timeout=0))
        except StoreBusy as exc:
            raise CliError("another pilot command is running") from exc
        yield


# --------------------------------------------------------------------------- attempts, results


def attempt_file(state: Path, n: int) -> Path:
    return state / f"attempt-{n}.json"


def result_file(state: Path, n: int) -> Path:
    return state / f"result-{n}.json"


def _named(state: Path, prefix: str) -> set[str]:
    return {name for name in os.listdir(state) if name.startswith(prefix)}


def committed_usd(state: Path, each: float) -> float:
    """The committed total: every ``attempt-*`` name counts, whatever it holds."""
    return each * len(_named(state, "attempt-"))


def commit(state: Path, n: int, doc: Mapping[str, Any]) -> None:
    create(attempt_file(state, n), encode(doc))
    sync_dir(state)


def write_result(state: Path, n: int, data: bytes) -> None:
    tmp = state / f".result-{n}.json.tmp"
    create(tmp, data)
    rename(tmp, result_file(state, n))
    sync_dir(state)


def _number(value: object, low: float, high: float) -> bool:
    """A JSON number in range (compared, never converted: an int may exceed any float)."""
    return not isinstance(value, bool) and isinstance(value, int | float) and low <= value <= high


def read_result(
    state: Path, n: int, sequence: Sequence[tuple[str, str]], plan_sha256: str, limit: float
) -> dict[str, Any]:
    """``result-N.json``, valid for attempt ``n`` of this plan; `CliError` otherwise."""
    path = result_file(state, n)
    if not os.path.lexists(path):
        raise CliError(f"attempt {n}: no result (the run did not finish): the pilot has stopped")
    doc = parse(read_bytes(path), path.name)
    task, arm = sequence[n - 1]
    want = {"version": 1, "attempt": n, "task": task, "arm": arm, "plan_sha256": plan_sha256}
    valid = (
        set(doc) == RESULT_KEYS
        and all(type(doc[k]) is type(v) and doc[k] == v for k, v in want.items())
        and isinstance(doc["verdict"], str)
        and doc["verdict"] in ("go", "stop")
        and isinstance(doc["reason"], str)
        and isinstance(doc["scanned"], bool)
        and (doc["verdict"] == "stop" or doc["scanned"])
        and all(doc[k] is None or _number(doc[k], -1e9, 1e9) for k in ("cost_usd", "wall_s"))
        and (doc["verdict"] == "stop" or _number(doc["cost_usd"], 0, limit))
    )
    if not valid:
        raise CliError(f"attempt {n}: the result is invalid: the pilot has stopped")
    return doc


def next_attempt(
    state: Path, sequence: Sequence[tuple[str, str]], plan_sha256: str, limit: float
) -> int:
    """The only attempt that may start now (``len(sequence) + 1`` when all are done);
    `CliError` when the pilot has stopped or the files are not a clean prefix."""
    n = 1
    while n <= len(sequence) and os.path.lexists(attempt_file(state, n)):
        require_private(attempt_file(state, n), directory=False)
        result = read_result(state, n, sequence, plan_sha256, limit)
        if result["verdict"] != "go":
            raise CliError(f"attempt {n}: verdict stop: {result['reason']}")
        n += 1
    done = range(1, n)
    if _named(state, "attempt-") != {attempt_file(state, k).name for k in done}:
        raise CliError("pilot state: unexpected attempt files")
    if _named(state, "result-") != {result_file(state, k).name for k in done}:
        raise CliError("pilot state: unexpected result files")
    return n
