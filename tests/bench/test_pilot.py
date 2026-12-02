"""The API-key pilot (docs/plans/2026-11-30-e4-api-key-pilot.md, P1-P13).

No Docker, no `claude`, no network and no real credential: `Docker` plays the docker CLI and the
container, the origin is a local bare repository, the home directory is temporary and replaced
inside the process only, and the key is a look-alike. Kills are real: a forked child sends
itself SIGKILL at the point under test.
"""

from __future__ import annotations

import base64
import json
import os
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from bench import backends as bk
from bench import budget as bd
from bench import freeze as fz
from bench import leak as lk
from bench import pilot
from bench import pilot_plan as pp
from bench import pilot_state as ps
from bench import pilot_verdict as pv
from bench import streamjson as sj
from bench import tasks as tk

pytestmark = pytest.mark.skipif(os.name != "posix", reason="the pilot runs on macOS and Linux only")

KEY = "sk-ant-api03-" + "Z" * 40
OTHER_KEY = "sk-ant-api03-" + "Y" * 40
VERSION = "2.1.150"
REPO_ROOT = Path(pilot.__file__).resolve().parent.parent
GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
GIT += ["-c", "commit.gpgSign=false", "-c", "init.defaultBranch=main", "-c", "core.autocrlf=false"]
CREDENTIAL_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        [*GIT, "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


# --- the fake container and docker CLI ------------------------------------------------------


@dataclass
class Run:
    """What one container leaves in /run-out (edited by a test before it is written)."""

    arm: str
    init: dict[str, Any]
    events: list[dict[str, Any]]
    result: dict[str, Any] | None
    exit_doc: dict[str, Any] | None = field(
        default_factory=lambda: {"agent_exit": 0, "timed_out": False, "patch_exit": 0}
    )
    state_out: bool = True
    session_file: bool = True
    extra: dict[str, bytes] = field(default_factory=dict)

    def write(self, out: Path) -> None:
        lines = [self.init, *self.events, *([self.result] if self.result else [])]
        text = "".join(json.dumps(e) + "\n" for e in lines)
        (out / "stream.jsonl").write_text(text, encoding="utf-8")
        (out / "patch.diff").write_text("diff --git a/x b/x\n+y\n", encoding="utf-8")
        if self.state_out:
            (out / "state-out" / ".claude").mkdir(parents=True)
            if self.arm == "token-sparen" and self.session_file:
                path = out / "state-out/.token-sparen/projects" / ("0" * 16) / "sessions/s1.json"
                path.parent.mkdir(parents=True)
                path.write_text("{}", encoding="utf-8")
        if self.exit_doc is not None:
            (out / "exit.json").write_text(json.dumps(self.exit_doc), encoding="utf-8")
        for name, data in self.extra.items():
            (out / name).write_bytes(data)


def good_run(arm: str) -> Run:
    plugins = [{"name": "token-sparen", "path": "/opt/plugin/token-sparen"}]
    init = {
        "type": "system",
        "subtype": "init",
        "session_id": "s1",
        "model": "claude-sonnet-5-5",
        "claude_code_version": VERSION,
        "apiKeySource": "ANTHROPIC_API_KEY",
        "plugins": plugins if arm == "token-sparen" else [],
        "mcp_servers": [],
    }
    hook = {
        "type": "system",
        "subtype": "hook_response",
        "hook_event": "SessionStart",
        "hook_name": "SessionStart",
        "command": 'python3 -I "/opt/plugin/token-sparen/hooks/run.py" SessionStart',
        "exit_code": 0,
        "outcome": "success",
    }
    turn = {"type": "assistant", "message": {"id": "m1", "model": "claude-sonnet-5-5"}}
    result = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "num_turns": 3,
        "duration_ms": 1000,
        "total_cost_usd": 0.5,
        "modelUsage": {"claude-sonnet-5-5": {"inputTokens": 10, "outputTokens": 5}},
    }
    return Run(arm, init, [hook, turn] if arm == "token-sparen" else [turn], result)


def budget_end(run: Run) -> None:
    assert run.result is not None
    run.result |= {"subtype": "error_max_budget_usd", "is_error": True, "errors": ["budget"]}


Hook = Callable[[list[str]], None]


class Docker:
    """The docker CLI: logs every call; `docker run` plays the container."""

    def __init__(self, world: Path) -> None:
        self.calls: list[tuple[list[str], dict[str, str]]] = []
        self.images = {t.image: "sha256:" + f"{i:064x}" for i, t in enumerate(pp.tasks(), 1)}
        self.edit: dict[int, Callable[[Run], None]] = {}  # by start number
        self.ps: Callable[[], str] = lambda: ""
        self.ps_rc = 0
        self.on_call: Hook = lambda _argv: None
        self.run_error: BaseException | None = None
        self.starts_log = world / "starts.log"  # shared by forked children
        self.secrets: list[str] = []

    @property
    def starts(self) -> list[str]:
        if not self.starts_log.exists():
            return []
        return self.starts_log.read_text(encoding="utf-8").splitlines()

    def __call__(
        self, argv: list[str], env: Mapping[str, str], timeout: float | None
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(argv), dict(env)))
        self.on_call(argv)
        out, rc = "", 0
        if argv[1] == "ps":
            wide = argv[argv.index("--filter") + 1] == "label=tsb.campaign"
            out, rc = (self.ps() if wide else ""), self.ps_rc
        elif argv[1:3] == ["image", "inspect"]:
            out, rc = self.images.get(argv[-1], ""), int(argv[-1] not in self.images)
        elif argv[1] == "inspect":
            out = "false\n"
        elif argv[1] == "run":
            self._container(argv)
        return subprocess.CompletedProcess(argv, rc, out, "")

    def _container(self, argv: list[str]) -> None:
        key = argv[argv.index("--label") + 3]
        with self.starts_log.open("a", encoding="utf-8") as fh:
            fh.write(key + "\n")
        mounts = {
            spec.removesuffix(":ro").rsplit(":", 1)[1]: spec.removesuffix(":ro").rsplit(":", 1)[0]
            for flag, spec in zip(argv, argv[1:], strict=False)
            if flag == "-v"
        }
        self.secrets.append((Path(mounts[bk.SECRET_MOUNT]) / "token").read_text(encoding="utf-8"))
        assert not list(Path(mounts["/state-in"]).iterdir())  # always an empty state
        run = good_run("token-sparen" if "/token-sparen/" in key else "baseline")
        self.edit.get(len(self.starts), lambda _run: None)(run)
        run.write(Path(mounts["/run-out"]))
        if self.run_error is not None:
            raise self.run_error


# --- the world ------------------------------------------------------------------------------


@dataclass
class World:
    root: Path
    home: Path
    repo: Path
    workspace: Path
    key_file: Path
    commit: str
    docker: Docker

    @property
    def state(self) -> Path:
        return self.home / ".token-sparen-bench" / "pilot"

    def init(self) -> int:
        return pilot.main(["init", "--workspace", str(self.workspace), "--commit", self.commit])

    def smoke(self) -> int:
        return pilot.main(["smoke", "--key-file", str(self.key_file)])

    def rest(self, *flags: str) -> int:
        approved = flags or ("--owner-approved-smoke",)
        return pilot.main(["rest", "--key-file", str(self.key_file), *approved])

    def result(self, n: int) -> dict[str, Any]:
        doc = json.loads((self.state / f"result-{n}.json").read_text(encoding="utf-8"))
        assert isinstance(doc, dict)
        return doc

    def attempts(self) -> list[str]:
        return sorted(p.name for p in self.state.glob("attempt-*"))

    def refuses_everything(self) -> None:
        before = list(self.docker.starts), self.attempts()
        assert self.smoke() != 0 and self.rest() != 0
        assert (list(self.docker.starts), self.attempts()) == before


def _dataset(workspace: Path, statement: str = "Fix {}.") -> None:
    rows = [
        {"instance_id": i, "problem_statement": statement.format(i) if statement else " \n"}
        for i in pp.TASKS
    ]
    tk.write_dataset_rows(workspace, rows, tk.read_pool_header()["verified_revision"])


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    root = tmp_path.resolve()
    home = root / "pwhome"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(ps, "passwd_home", lambda: str(home))
    for name in CREDENTIAL_VARS:
        monkeypatch.delenv(name, raising=False)

    repo, origin = root / "repo", root / "origin.git"
    files = {
        ".claude-plugin/plugin.json": '{"name": "token-sparen", "version": "0.0.0"}\n',
        "hooks/hooks.json": "{}\n",
        "skills/token-sparen/SKILL.md": "# skill\n",
        "token_sparen/__init__.py": "",
    }
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text, encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "one")
    _git(root, "init", "-q", "--bare", str(origin))
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-q", "origin", "HEAD:refs/heads/main")
    monkeypatch.setattr(pp, "REPO", repo)

    workspace = root / "ws"
    (workspace / "toolchain" / "bin").mkdir(parents=True)
    pins = json.dumps({"claude_code": VERSION, "arms": {}})
    (workspace / "toolchain" / "pins.json").write_text(pins, encoding="utf-8")
    (workspace / "toolchain" / "bin" / "claude").write_text("binary", encoding="utf-8")
    (workspace / "toolchain" / "bin" / "link").symlink_to("claude")
    for arm in pp.ARMS:
        (workspace / "templates" / arm / ".claude").mkdir(parents=True)
        (workspace / "templates" / arm / "mcp.json").write_text("{}", encoding="utf-8")
    _dataset(workspace)

    key_file = root / "key"
    key_file.write_text(KEY + "\n", encoding="utf-8")
    key_file.chmod(0o600)
    docker = Docker(root)
    monkeypatch.setattr(pilot, "RUNNER", docker)
    monkeypatch.setattr(pilot, "_PLATFORM", "darwin")
    old = os.umask(0o022)
    yield World(root, home, repo, workspace, key_file, _git(repo, "rev-parse", "HEAD"), docker)
    os.umask(old)


@pytest.fixture
def ready(world: World) -> World:
    assert world.init() == 0
    return world


def _forked(action: Callable[[], object]) -> int:
    """Run ``action`` in a forked child; its wait status (a kill there is a real crash)."""
    pid = os.fork()
    if pid == 0:  # pragma: no cover - the child never returns to pytest
        code = 99
        try:
            result = action()
            code = result if isinstance(result, int) else 0
        finally:
            os._exit(code)
    return os.waitpid(pid, 0)[1]


def _die(*_args: object, **_kw: object) -> Any:  # pragma: no cover - runs in forked children
    os.kill(os.getpid(), signal.SIGKILL)


# --- P1: at most the fixed sequence ----------------------------------------------------------


def test_p1_fixed_constants_and_sequence() -> None:
    assert pp.TASKS == (
        "django__django-11885",
        "sphinx-doc__sphinx-10435",
        "django__django-9296",
        "sphinx-doc__sphinx-9698",
    )
    assert pp.ARMS == ("baseline", "token-sparen")
    assert pp.SEQUENCE == tuple((t, a) for t in pp.TASKS for a in pp.ARMS)
    constants = pp.constants()
    assert constants["model"] == "claude-sonnet-5-5" and constants["effort"] == "high"
    assert constants["max_turns"] == 80 and constants["timeout_s"] == 3600
    assert constants["cli_budget_usd"] == 2.0 and constants["committed_usd"] == 6.0
    assert constants["seed"] == 0 and constants["stage"] == "pilot"
    assert constants["campaign"] == "pilot-20261130"
    assert len(pp.SEQUENCE) * pp.COMMITTED_USD == 48.0
    assert all(t.mini for t in pp.tasks())


def test_p1_repeated_commands_never_exceed_the_sequence(
    ready: World, capsys: pytest.CaptureFixture[str]
) -> None:
    assert ready.smoke() == 0
    ids = [f"pilot-20261130/pilot/{a}/0/{t}" for t, a in pp.SEQUENCE]
    assert ready.docker.starts == [f"tsb.key={i}" for i in ids[:2]]
    assert ready.smoke() == 2  # smoke never starts attempt 3
    assert ready.rest() == 0
    ready.refuses_everything()
    assert ready.docker.starts == [f"tsb.key={i}" for i in ids]
    assert ready.attempts() == [f"attempt-{n}.json" for n in range(1, 9)]
    capsys.readouterr()
    assert pilot.main(["status"]) == 0
    assert "committed: $48.00" in capsys.readouterr().out
    runs = [argv for argv, _ in ready.docker.calls if argv[1] == "run"]
    for argv in runs:
        assert argv[-2:] == ["--max-budget-usd", "2.00"]
        for flag, value in (
            ("--model", "claude-sonnet-5-5"),
            ("--effort", "high"),
            ("--max-turns", "80"),
        ):
            assert argv[argv.index(flag) + 1] == value
        prompt = argv[argv.index("-p") + 1]
        assert any(f"Fix {t}." in prompt for t in pp.TASKS)
    assert [("--plugin-dir" in a) for a in runs] == [False, True] * 4


def test_p1_concurrent_commands_start_each_attempt_once(
    ready: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def slow(argv: list[str]) -> None:
        if argv[1] == "run":
            time.sleep(0.5)

    ready.docker.on_call = slow
    pids = []
    for _ in range(4):
        pid = os.fork()
        if pid == 0:  # pragma: no cover - child
            os._exit(ready.smoke())
        pids.append(pid)
    codes = [os.waitstatus_to_exitcode(os.waitpid(p, 0)[1]) for p in pids]
    assert codes.count(0) == 1 and set(codes) == {0, 2}
    assert len(ready.docker.starts) == len(set(ready.docker.starts)) == 2
    assert ready.attempts() == ["attempt-1.json", "attempt-2.json"]


def test_p1_a_held_lock_refuses_every_command(
    ready: World, capsys: pytest.CaptureFixture[str]
) -> None:
    with ps.hold_lock(ready.state):
        assert _forked(ready.smoke) >> 8 == 2
        assert _forked(lambda: pilot.main(["status"])) >> 8 == 2
    assert ready.docker.starts == [] and ready.attempts() == []


def test_p1_abbreviated_and_unknown_options_are_refused(ready: World) -> None:
    for argv in (
        ["rest", "--key-file", str(ready.key_file), "--owner"],
        ["smoke", "--key", str(ready.key_file)],
        ["smoke"],
        ["smoke", "--key-file", str(ready.key_file), "--model", "x"],
    ):
        with pytest.raises(SystemExit):
            pilot.main(argv)
    assert ready.docker.starts == []


# --- P2: the count never resets --------------------------------------------------------------


def test_p2_changed_home_or_state_override_is_refused(
    ready: World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert ps.STATE_ENV == bd.ACCOUNT_ENV and ps.STATE_PARENT == bd.ACCOUNT_DIRNAME
    for value in (str(tmp_path / "other"), str(ready.home) + "/", ""):
        monkeypatch.setenv("HOME", value)
        assert ready.init() == 2 and pilot.main(["status"]) == 2
        ready.refuses_everything()
    monkeypatch.delenv("HOME")
    assert ready.smoke() == 2
    monkeypatch.setenv("HOME", str(ready.home))
    for value in (str(tmp_path / "x"), ""):
        monkeypatch.setenv("TOKEN_SPAREN_BENCH_STATE", value)
        assert ready.init() == 2 and pilot.main(["status"]) == 2
        ready.refuses_everything()
    assert ready.docker.starts == [] and not (tmp_path / "x").exists()


def test_p2_home_comes_from_the_password_database() -> None:
    code = (
        "import os, pwd\n"
        "from bench import pilot_state as ps\n"
        "assert ps.passwd_home() == pwd.getpwuid(os.getuid()).pw_dir\n"
        "assert os.environ['HOME'] != ps.passwd_home()\n"
    )
    env = {"HOME": os.environ["HOME"], "PATH": os.environ["PATH"]}
    subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT, env=env, check=True)


def test_p2_existing_or_missing_state_is_never_recreated(world: World) -> None:
    assert world.smoke() == 2 and world.rest() == 2 and pilot.main(["status"]) == 2
    assert not (world.home / ".token-sparen-bench").exists()
    assert world.init() == 0
    before = (world.state / "plan.json").read_bytes()
    assert world.init() == 2
    assert (world.state / "plan.json").read_bytes() == before
    (world.state / "plan.json").unlink()
    assert world.init() == 2
    world.refuses_everything()
    assert not (world.state / "plan.json").exists() and world.docker.starts == []


def test_p2_a_linked_or_loose_state_is_refused(ready: World) -> None:
    real = ready.home / "elsewhere"
    ready.state.rename(real)
    ready.state.symlink_to(real)
    assert ready.smoke() == 2 and ready.init() == 2
    ready.state.unlink()
    real.rename(ready.state)
    ready.state.chmod(0o755)
    assert ready.smoke() == 2
    ready.state.chmod(0o700)
    (ready.state / "plan.json").chmod(0o644)
    assert ready.smoke() == 2
    assert ready.docker.starts == []


def test_p2_a_linked_parent_or_subdirectory_is_refused(ready: World) -> None:
    for path in (ready.state.parent, ready.state / "runs", ready.state / "state-in"):
        moved = ready.home / "moved"
        path.rename(moved)
        path.symlink_to(moved)
        ready.refuses_everything()
        path.unlink()
        moved.rename(path)
    assert ready.docker.starts == [] and ready.attempts() == []


@pytest.mark.parametrize("content", [b"", b'{"attempt": 1', b"\xff\xfe"])
def test_p2_empty_or_truncated_attempt_files_still_count(
    ready: World, content: bytes, capsys: pytest.CaptureFixture[str]
) -> None:
    path = ready.state / "attempt-1.json"
    path.write_bytes(content)
    path.chmod(0o600)
    ready.refuses_everything()
    capsys.readouterr()
    assert pilot.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "committed: $6.00" in out and "no result" in out


def test_p2_stray_or_out_of_order_files_block(ready: World) -> None:
    for name in ("attempt-2.json", "attempt-9.json", "attempt-x", "result-1.json"):
        path = ready.state / name
        path.write_text("{}", encoding="utf-8")
        path.chmod(0o600)
        ready.refuses_everything()
        path.unlink()
    (ready.state / "attempt-1.json").symlink_to(ready.root / "nowhere")
    ready.refuses_everything()
    assert ps.committed_usd(ready.state, 6.0) == 6.0
    assert ready.docker.starts == []


def test_p2_a_different_key_does_not_reset_the_count(ready: World) -> None:
    assert ready.smoke() == 0
    ready.key_file.write_text(OTHER_KEY, encoding="utf-8")
    assert ready.smoke() == 2
    assert ready.rest() == 0
    ready.refuses_everything()
    assert len(ready.docker.starts) == 8 and ready.docker.secrets == [KEY] * 2 + [OTHER_KEY] * 6


# --- P3: the commitment is durable before the start ------------------------------------------


def test_p3_attempt_file_is_synced_before_docker_run(
    ready: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    synced: list[tuple[int, int]] = []  # (inode, size at the sync)
    real = ps.sync_fd

    def spy(fd: int) -> None:
        real(fd)
        st = os.fstat(fd)
        synced.append((st.st_ino, st.st_size))

    monkeypatch.setattr(ps, "sync_fd", spy)
    seen: list[int] = []

    def check(argv: list[str]) -> None:
        if argv[1] != "run":
            return
        n = len(ready.docker.starts) + 1
        st = (ready.state / f"attempt-{n}.json").stat()
        assert st.st_size > 0 and stat.S_IMODE(st.st_mode) == 0o600
        order = [inode for inode, _ in synced]
        assert (st.st_ino, st.st_size) in synced
        assert ready.state.stat().st_ino in order[order.index(st.st_ino) + 1 :]
        seen.append(n)

    ready.docker.on_call = check
    assert ready.smoke() == 0
    assert seen == [1, 2]


def test_p3_sync_uses_the_full_sync_where_it_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fcntl

    calls: list[object] = []
    monkeypatch.setattr(fcntl, "F_FULLFSYNC", 51, raising=False)
    monkeypatch.setattr(fcntl, "fcntl", lambda fd, op: calls.append(op))
    monkeypatch.setattr(os, "fsync", lambda fd: calls.append("fsync"))
    ps.sync_fd(0)
    assert calls == [51]
    monkeypatch.delattr(fcntl, "F_FULLFSYNC")
    ps.sync_fd(0)
    assert calls == [51, "fsync"]


def test_p3_init_syncs_the_plan_and_its_parents(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    synced: set[int] = set()
    monkeypatch.setattr(ps, "sync_fd", lambda fd: synced.add(os.fstat(fd).st_ino))
    assert world.init() == 0
    for path in (world.state / "plan.json", world.state, world.state.parent, world.home):
        assert path.stat().st_ino in synced, path


def test_p3_a_failed_sync_starts_nothing(ready: World, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(fd: int) -> None:
        raise OSError("sync failed")

    with monkeypatch.context() as m:
        m.setattr(ps, "sync_fd", broken)
        assert ready.smoke() != 0
    assert ready.docker.starts == [] and ready.attempts() == ["attempt-1.json"]
    ready.refuses_everything()


# --- P4: a stop is never lost ----------------------------------------------------------------


@pytest.mark.parametrize("attempt", [1, 2])
@pytest.mark.parametrize(
    "point",
    ["empty-commit", "commit-unsynced", "committed", "running", "before-temp", "before-rename"],
)
def test_p4_sigkill_after_the_commitment_blocks_for_good(
    ready: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    point: str,
    attempt: int,
) -> None:
    name = f"attempt-{attempt}.json"

    def killed() -> int:  # pragma: no cover - the child dies
        def on_call(argv: list[str]) -> None:
            if (ready.state / name).exists() and (point == "committed" or argv[1] == "run"):
                _die()

        def die_when_committed(real: Callable[..., Any]) -> Callable[..., Any]:
            return lambda *a, **k: (_die if (ready.state / name).exists() else real)(*a, **k)

        if point in ("committed", "running"):
            ready.docker.on_call = on_call
        target = {
            "empty-commit": "fill",
            "commit-unsynced": "sync_fd",
            "before-temp": "write_result",
            "before-rename": "rename",
        }.get(point)
        if target is not None:
            monkeypatch.setattr(ps, target, die_when_committed(getattr(ps, target)))
        return ready.smoke()

    status = _forked(killed)
    assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL
    assert ready.attempts() == [f"attempt-{n}.json" for n in range(1, attempt + 1)]
    assert not (ready.state / f"result-{attempt}.json").exists()
    if point == "empty-commit":
        assert (ready.state / name).read_bytes() == b""
    if point == "running":
        assert list((ready.state / "secret").iterdir())  # left by the kill
    ready.refuses_everything()
    assert list((ready.state / "secret").iterdir()) == []  # purged although it refused
    capsys.readouterr()
    assert pilot.main(["status"]) == 0
    out = capsys.readouterr().out
    assert f"attempt {attempt}" in out and "no result" in out
    assert f"committed: ${6 * attempt}.00" in out


def _set_init(key: str, value: object) -> Callable[[Run], None]:
    return lambda run: run.init.__setitem__(key, value)


def _set_result(**values: object) -> Callable[[Run], None]:
    def edit(run: Run) -> None:
        assert run.result is not None
        run.result |= values

    return edit


def _timeout(**result: object) -> Callable[[Run], None]:
    """A run whose in-container timeout fired (`classify` decides before every load check)."""

    def edit(run: Run) -> None:
        assert run.result is not None
        run.result |= {"subtype": "error_during_execution", "is_error": True, **result}
        run.exit_doc = {"agent_exit": 124, "timed_out": True, "patch_exit": 0}

    return edit


def _and(*edits: Callable[[Run], None]) -> Callable[[Run], None]:
    def edit(run: Run) -> None:
        for one in edits:
            one(run)

    return edit


def _no_result(run: Run) -> None:
    _timeout()(run)
    run.result = None


def _inert(run: Run) -> None:
    run.session_file = False


def _retry(run: Run) -> None:
    run.events.append({"type": "system", "subtype": "api_retry", "attempt": 1, "max_retries": 9})


def _drop_source(run: Run) -> None:
    del run.init["apiKeySource"]


STOPS: dict[str, tuple[int, Callable[[Run], None], str]] = {
    "no cost": (1, _set_result(total_cost_usd=None), "cost"),
    "nan cost": (1, _set_result(total_cost_usd=float("nan")), "cost"),
    "infinite cost": (1, _set_result(total_cost_usd=float("inf")), "cost"),
    "negative cost": (1, _set_result(total_cost_usd=-0.01), "cost"),
    "cost over 6": (1, _set_result(total_cost_usd=6.01), "cost"),
    "model": (1, _set_init("model", "claude-opus-5-5"), "model"),
    "dated model": (1, _set_init("model", "claude-sonnet-5-5-20261001"), "model"),
    "unpriced": (1, _and(_timeout(modelUsage={"mystery-1": {}})), "price"),
    "version": (1, _set_init("claude_code_version", "9.9.9"), "version"),
    "key source": (1, _set_init("apiKeySource", "none"), "apiKeySource"),
    "key source type": (1, _set_init("apiKeySource", ["ANTHROPIC_API_KEY"]), "apiKeySource"),
    "no key source": (1, _drop_source, "apiKeySource"),
    "status": (1, _set_result(subtype="mystery"), "status infra_fail/unknown"),
    "execution with status": (
        1,
        _and(_timeout(), _set_result(api_error_status=400)),
        "api_error_status",
    ),
    "timeout, load problem": (
        2,
        _and(_timeout(), _set_init("plugin_errors", ["bad"])),
        "load problem",
    ),
    "timeout, not live": (2, _and(_timeout(), _inert), "not live"),
    "timeout without a result": (1, _no_result, "cost"),
    "not live": (2, _inert, "not live"),
}


@pytest.mark.parametrize("case", list(STOPS))
def test_p4_each_go_condition_stops_when_it_fails(ready: World, case: str) -> None:
    attempt, edit, reason = STOPS[case]
    ready.docker.edit[attempt] = edit
    assert ready.smoke() == 1
    result = ready.result(attempt)
    assert result["verdict"] == "stop" and reason in result["reason"]
    assert len(ready.docker.starts) == attempt
    ready.refuses_everything()


def test_p4_pending_api_failure_stops_whatever_the_status(ready: World) -> None:
    ready.docker.edit[1] = _retry  # a retry with no later turn, then a success record
    assert ready.smoke() == 1
    result = ready.result(1)
    assert result["status"] == "ok/success" and "pending_api_failure" in result["reason"]
    ready.refuses_everything()


GOES: dict[str, tuple[Callable[[Run], None], str]] = {
    "success": (lambda run: None, "ok/success"),
    "cost at the limit": (_set_result(total_cost_usd=6.0), "ok/success"),
    "zero cost": (_set_result(total_cost_usd=0), "ok/success"),
    "max turns": (_set_result(subtype="error_max_turns", is_error=True), "agent_fail/max_turns"),
    "timeout with a cost": (_timeout(), "agent_fail/timeout"),
    "budget end": (budget_end, "infra_fail/unknown"),
}


@pytest.mark.parametrize("case", list(GOES))
@pytest.mark.parametrize("attempt", [1, 2])
def test_p4_clean_outcomes_go_on(ready: World, case: str, attempt: int) -> None:
    edit, status = GOES[case]
    ready.docker.edit[attempt] = edit
    assert ready.smoke() == 0
    result = ready.result(attempt)
    assert (result["verdict"], result["status"]) == ("go", status)
    assert len(ready.docker.starts) == 2


def test_p4_other_priced_models_are_listed_not_refused(ready: World) -> None:
    usage = {"claude-sonnet-5-5": {}, "claude-haiku-5-5": {}}
    ready.docker.edit[1] = _set_result(modelUsage=usage)
    assert ready.smoke() == 0
    assert ready.result(1)["models"] == ["claude-haiku-5-5", "claude-sonnet-5-5"]


def test_p4_changed_plugin_after_the_run_stops(ready: World) -> None:
    def change(argv: list[str]) -> None:
        if argv[1] == "run":
            target = ready.state / "plugin" / "hooks" / "hooks.json"
            target.chmod(0o644)
            target.write_text("changed", encoding="utf-8")
            target.chmod(0o444)

    ready.docker.on_call = change
    assert ready.smoke() == 1
    assert "plugin" in ready.result(1)["reason"]
    ready.refuses_everything()


@pytest.mark.parametrize(
    "error",
    [RuntimeError("boom"), OSError("gone"), sj.UnpricedModel("no list price"), KeyboardInterrupt()],
)
def test_p4_any_exception_after_the_commitment_is_a_stop(
    ready: World, error: BaseException
) -> None:
    ready.docker.run_error = error
    if isinstance(error, Exception):
        assert ready.smoke() == 1
    else:
        with pytest.raises(KeyboardInterrupt):
            ready.smoke()
    result = ready.result(1)
    assert result["verdict"] == "stop" and type(error).__name__ in result["reason"]
    ready.refuses_everything()


def test_p4_an_unpriced_side_call_is_a_stop(ready: World) -> None:
    record = {
        "type": "assistant",
        "sessionId": "side",
        "timestamp": "2999-01-01T00:00:00Z",
        "message": {"id": "x", "model": "mystery-model", "usage": {"input_tokens": 1}},
    }

    def edit(run: Run) -> None:
        run.extra["state-out/.claude/projects.jsonl"] = b""
        real_write = run.write

        def write(out: Path) -> None:
            real_write(out)
            side = out / "state-out" / ".claude" / "projects" / "p" / "side.jsonl"
            side.parent.mkdir(parents=True)
            side.write_text(json.dumps(record) + "\n", encoding="utf-8")

        run.write = write  # type: ignore[method-assign]

    ready.docker.edit[1] = edit
    assert ready.smoke() == 1
    assert "UnpricedModel" in ready.result(1)["reason"]
    ready.refuses_everything()


def _tamper(**changes: object) -> Callable[[bytes], bytes]:
    return lambda data: json.dumps(json.loads(data) | changes).encode()


@pytest.mark.parametrize(
    "change",
    [
        lambda data: b"",
        lambda data: data[:40],
        lambda data: b"[]",
        lambda data: b"\xff",
        lambda data: data.replace(b'"go"', b'"maybe"'),
        _tamper(cost_usd=None),
        _tamper(cost_usd=6.5),
        _tamper(cost_usd=True),
        _tamper(cost_usd=10**400),
        _tamper(verdict="stop", cost_usd=10**400),
        _tamper(verdict="stop", wall_s="long"),
        _tamper(verdict=["go"]),
        _tamper(cost_usd=float("nan")),
        _tamper(attempt=2),
        _tamper(arm="token-sparen"),
        _tamper(version=2),
        _tamper(extra=1),
        _tamper(plan_sha256="0" * 64),
    ],
)
def test_p4_an_invalid_result_blocks(
    ready: World, change: Callable[[bytes], bytes], capsys: pytest.CaptureFixture[str]
) -> None:
    assert ready.smoke() == 0
    path = ready.state / "result-1.json"
    path.write_bytes(change(path.read_bytes()))
    ready.refuses_everything()
    capsys.readouterr()
    assert pilot.main(["status"]) == 0
    assert "invalid" in capsys.readouterr().out


def test_p4_an_unreadable_or_linked_result_blocks(ready: World) -> None:
    assert ready.smoke() == 0
    path = ready.state / "result-2.json"
    path.chmod(0o644)
    ready.refuses_everything()
    path.chmod(0o600)
    path.rename(ready.state / "moved")
    path.symlink_to(ready.state / "moved")
    ready.refuses_everything()


# --- P5: the key is on no captured surface ---------------------------------------------------


def test_p5_the_key_reaches_no_captured_surface(
    ready: World, capfd: pytest.CaptureFixture[str]
) -> None:
    assert ready.smoke() == 0
    ready.docker.edit[3] = _set_result(total_cost_usd=9)
    assert ready.rest() == 1
    assert pilot.main(["status"]) == 0
    assert ready.docker.secrets == [KEY] * 3
    out, err = capfd.readouterr()
    forms = [f.decode("ascii") for f in lk.needles(KEY)]
    surfaces = [out, err]
    for argv, env in ready.docker.calls:
        surfaces += [*argv, *env, *env.values()]
    assert not [s for s in surfaces if any(f in s for f in forms)]
    assert not [1 for _, env in ready.docker.calls for k in env if k in CREDENTIAL_VARS]
    assert lk.scan_for_token([ready.state, ready.workspace, ready.repo], KEY) == []


def test_p5_a_key_decoded_from_the_stream_never_reaches_the_result(
    ready: World, capfd: pytest.CaptureFixture[str]
) -> None:
    def edit(run: Run) -> None:
        run.init["apiKeySource"] = "PLACEHOLDER"
        real_write = run.write

        def write(out: Path) -> None:
            real_write(out)
            stream = out / "stream.jsonl"  # JSON escapes hide the key from the byte scan
            hidden = KEY.replace("-", "\\u002d")
            text = stream.read_text(encoding="utf-8").replace("PLACEHOLDER", hidden)
            stream.write_text(text, encoding="utf-8")

        run.write = write  # type: ignore[method-assign]

    ready.docker.edit[1] = edit
    assert ready.smoke() == 1
    assert "key" in ready.result(1)["reason"]
    out, err = capfd.readouterr()
    assert KEY not in out + err and lk.scan_for_token([ready.state], KEY) == []
    run_dir = ready.state / "runs" / "1"
    assert [p.name for p in run_dir.iterdir()] == [lk.QUARANTINE_MARKER]
    ready.refuses_everything()


def test_p5_modes_of_everything_the_runner_creates(ready: World) -> None:
    os.umask(0)  # the runner sets its own umask
    assert ready.smoke() == 0
    for path in (ready.state.parent, ready.state, *ready.state.iterdir()):
        st = path.lstat()
        assert st.st_uid == os.getuid() and not stat.S_ISLNK(st.st_mode)
        if path.name == "plugin":
            assert stat.S_IMODE(st.st_mode) == 0o555
        else:
            want = 0o700 if stat.S_ISDIR(st.st_mode) else 0o600
            assert stat.S_IMODE(st.st_mode) == want, path


# --- P6: credentials -------------------------------------------------------------------------


@pytest.mark.parametrize("name", CREDENTIAL_VARS)
@pytest.mark.parametrize("value", [OTHER_KEY, ""])
def test_p6_a_credential_in_the_environment_is_refused(
    world: World, monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    with monkeypatch.context() as m:
        m.setenv(name, value)
        assert world.init() == 2
        assert not world.state.exists()
    assert world.init() == 0
    monkeypatch.setenv(name, value)
    world.refuses_everything()
    assert pilot.main(["status"]) == 2
    assert world.docker.starts == []


def test_p6_a_wrong_key_file_is_refused_before_the_commitment(
    ready: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TOKEN_SPAREN_BENCH_TOKEN_FILE", str(ready.key_file))  # never a fallback
    good = ready.key_file
    bad = ready.root / "bad"
    for content in ("", "\n", "sk-ant-oat01-" + "Q" * 40, "x" + KEY, KEY + " " + KEY):
        bad.write_text(content, encoding="utf-8")
        bad.chmod(0o600)
        assert pilot.main(["smoke", "--key-file", str(bad)]) == 2
    bad.write_text(KEY, encoding="utf-8")
    bad.chmod(0o640)
    link = ready.root / "link"
    link.symlink_to(good)
    for path in (str(bad), str(link), str(ready.root / "missing"), str(ready.root), ""):
        assert pilot.main(["smoke", "--key-file", path]) == 2
    out, err = capsys.readouterr()
    assert KEY not in out + err
    assert ready.docker.starts == [] and ready.attempts() == []


# --- P7: leaks -------------------------------------------------------------------------------


@pytest.mark.parametrize("raised", [False, True])
@pytest.mark.parametrize(
    "form",
    [
        KEY.encode(),
        base64.b64encode(KEY.encode()),
        base64.b64encode(b"a" + KEY.encode()),
        base64.urlsafe_b64encode(b"ab" + KEY.encode()),
        "".join(f"%{b:02X}" for b in KEY.encode()).encode(),
        "".join(f"%{b:02x}" for b in KEY.encode()).encode(),
    ],
)
def test_p7_a_leaked_key_is_quarantined_and_stops(
    ready: World, form: bytes, raised: bool, capfd: pytest.CaptureFixture[str]
) -> None:
    ready.docker.edit[1] = lambda run: run.extra.__setitem__("stderr.txt", b"x " + form + b" y")
    if raised:  # the backend never reached its own scan
        ready.docker.run_error = RuntimeError("client died")
    assert ready.smoke() == 1
    result = ready.result(1)
    assert result["verdict"] == "stop" and "leak" in result["reason"]
    run_dir = ready.state / "runs" / "1"
    assert [p.name for p in run_dir.iterdir()] == [lk.QUARANTINE_MARKER]
    assert lk.scan_for_token([ready.state], KEY) == []
    out, err = capfd.readouterr()
    assert KEY not in out + err
    ready.refuses_everything()


# --- P8: E4 unchanged (see test_p8_* in test_backends, test_scheduler, test_bench_cli, test_leak)


def test_p8_run_metrics_fields_are_unchanged() -> None:
    assert "api_key_source" not in {f for f in sj.RunMetrics.__dataclass_fields__}


# --- P9: no pilot data reaches E4 ------------------------------------------------------------


def test_p9_importing_the_pilot_loads_no_e4_module() -> None:
    banned = ["cli", "scheduler", "ledger", "quota", "stages", "grade", "gate", "power"]
    banned += ["anchors", "report"]
    code = (
        f"import sys, bench.pilot\nprint([m for m in {banned!r} if 'bench.' + m in sys.modules])\n"
    )
    env = {"HOME": os.environ["HOME"], "PATH": os.environ["PATH"]}
    proc = subprocess.run(
        [sys.executable, "-c", code], cwd=REPO_ROOT, env=env, capture_output=True, text=True
    )
    assert proc.stdout.strip() == "[]", proc.stderr


def _tree(root: Path) -> dict[str, tuple[int, int, bytes]]:
    out = {}
    for path in sorted(root.rglob("*")):
        st = path.lstat()
        data = path.read_bytes() if stat.S_ISREG(st.st_mode) else b""
        out[path.relative_to(root).as_posix()] = (st.st_mode, st.st_mtime_ns, data)
    return out


def test_p9_a_full_pilot_writes_only_under_its_state(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready = world
    ready.docker.starts_log.touch()
    tmp = ready.root / "tmp"
    tmp.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(tmp))

    def outside() -> dict[str, tuple[int, int, bytes]]:
        rel = ready.state.relative_to(ready.root).as_posix()
        return {
            k: v
            for k, v in _tree(ready.root).items()
            if k != "starts.log"
            and k not in (rel, Path(rel).parent.as_posix(), "pwhome")
            and not k.startswith(rel + "/")
            # the required `git fetch` of init writes git's own data, nothing else
            and k != "repo/.git"
            and not k.startswith("repo/.git/")
        }

    before = outside()
    assert ready.init() == 0
    assert ready.smoke() == 0 and ready.rest() == 0 and pilot.main(["status"]) == 0
    assert outside() == before
    assert sorted(p.name for p in ready.state.parent.iterdir()) == ["pilot"]


# --- P10: leftover containers and secrets ----------------------------------------------------


def _plant_secret(world: World) -> Path:
    directory = world.state / "secret" / "tsb-secret-old"
    directory.mkdir(mode=0o700)
    (directory / "token").write_text(KEY, encoding="utf-8")
    (directory / "token").chmod(0o400)
    return directory


def test_p10_a_container_found_before_the_start(
    ready: World, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = _plant_secret(ready)
    ready.docker.ps = lambda: "0123456789ab tsb-old-a1\n"
    ready.refuses_everything()
    assert "docker rm -f tsb-old-a1" in capsys.readouterr().err
    assert secret.exists()
    ready.docker.ps = lambda: "0123456789ab \n"  # a nameless (half-removed) container counts
    ready.refuses_everything()
    assert "docker rm -f 0123456789ab" in capsys.readouterr().err
    assert ready.attempts() == [] and secret.exists()
    assert not [a for a, _ in ready.docker.calls if a[1] in ("rm", "kill", "run")]


def test_p10_a_docker_error_before_the_start(ready: World) -> None:
    secret = _plant_secret(ready)
    ready.docker.ps_rc = 1
    ready.refuses_everything()
    ready.docker.ps_rc = 0

    def hang(argv: list[str]) -> None:
        raise subprocess.TimeoutExpired(argv, 1)

    ready.docker.on_call = hang
    ready.refuses_everything()
    assert ready.attempts() == [] and secret.exists()


@pytest.mark.parametrize("failure", ["found", "error"])
def test_p10_a_problem_after_the_run_stops(
    ready: World, capsys: pytest.CaptureFixture[str], failure: str
) -> None:
    secret: list[Path] = []

    def after(argv: list[str]) -> None:
        if argv[1] == "inspect":  # the backend's first call after `docker run`
            secret.append(_plant_secret(ready))
            if failure == "found":
                ready.docker.ps = lambda: "0123456789ab tsb-left-a1\n"
            else:
                ready.docker.ps_rc = 1

    ready.docker.on_call = after
    assert ready.smoke() == 1
    assert "container" in ready.result(1)["reason"]
    assert secret[0].exists()  # never purged while a container may be using it
    if failure == "found":
        assert "docker rm -f tsb-left-a1" in "".join(capsys.readouterr())
    removed = [a for a, _ in ready.docker.calls if a[1] == "rm" and "tsb-left-a1" in a]
    assert removed == []
    ready.docker.ps, ready.docker.ps_rc = (lambda: ""), 0
    ready.docker.on_call = lambda _argv: None
    ready.refuses_everything()
    assert not secret[0].exists()


@pytest.mark.parametrize("command", ["smoke", "no-flag", "bad-key", "environment"])
def test_p10_secrets_are_purged_at_the_start_even_when_refused(
    ready: World, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    secret = _plant_secret(ready)
    outside = ready.root / "outside"
    outside.write_text("keep", encoding="utf-8")
    (ready.state / "secret" / "link").symlink_to(outside)
    if command == "smoke":
        (ready.state / "plan.json").write_text("{", encoding="utf-8")
        assert ready.smoke() == 2
    elif command == "no-flag":
        assert pilot.main(["rest", "--key-file", str(ready.key_file)]) == 2
    elif command == "bad-key":
        assert pilot.main(["smoke", "--key-file", str(ready.root / "none")]) == 2
    else:
        monkeypatch.setenv("ANTHROPIC_API_KEY", OTHER_KEY)
        assert ready.smoke() == 2
    assert not secret.exists() and list((ready.state / "secret").iterdir()) == []
    assert outside.read_text(encoding="utf-8") == "keep"


def test_p10_secrets_are_purged_at_the_end(ready: World) -> None:
    planted: list[Path] = []

    def plant(argv: list[str]) -> None:
        if argv[1] == "run" and not planted:
            planted.append(_plant_secret(ready))

    ready.docker.on_call = plant
    assert ready.smoke() == 0
    assert planted and list((ready.state / "secret").iterdir()) == []


def test_p10_checks_use_the_backend_client_and_environment(
    ready: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOCKER_HOST", "unix:///tmp/other.sock")
    monkeypatch.setenv("UNRELATED", "x")
    assert ready.smoke() == 0
    envs = [env for _, env in ready.docker.calls if "DOCKER_HOST" in env]
    started = [a for a, e in ready.docker.calls if e.get("DOCKER_HOST")]
    assert {a[1] for a in started} >= {"ps", "run", "image"}
    assert all("UNRELATED" not in env for env in envs)
    checks = [a for a, _ in ready.docker.calls if a[1:5] == ["ps", "-a", "--filter", pilot.LABEL]]
    assert pilot.LABEL == "label=tsb.campaign" and len(checks) >= 4


def _after_purge(world: World, change: Callable[[], None]) -> None:
    """Call ``change`` after the command's first container check (the purge)."""
    seen: list[int] = []

    def on_call(argv: list[str]) -> None:
        if argv[1:5] == ["ps", "-a", "--filter", pilot.LABEL]:
            seen.append(1)
            if len(seen) == 2:
                change()

    world.docker.on_call = on_call


@pytest.mark.parametrize("failure", ["found", "error"])
def test_p10_the_check_right_before_the_commitment(ready: World, failure: str) -> None:
    def change() -> None:
        if failure == "found":
            ready.docker.ps = lambda: "0123456789ab tsb-late-a1\n"
        else:
            ready.docker.ps_rc = 1

    _after_purge(ready, change)
    assert ready.smoke() == 2
    assert ready.attempts() == [] and ready.docker.starts == []


def test_p10_a_refused_final_purge_is_not_success(ready: World) -> None:
    def on_call(argv: list[str]) -> None:
        if (
            argv[1:5] == ["ps", "-a", "--filter", pilot.LABEL]
            and (ready.state / "result-2.json").exists()
        ):
            ready.docker.ps_rc = 1

    ready.docker.on_call = on_call
    assert ready.smoke() == 1
    assert ready.result(2)["verdict"] == "go"


# --- review fixes: unscanned outputs, kept reasons, late refusals ------------------------------


def _leak_late(world: World, n: int) -> Path:
    path = world.state / "runs" / str(n) / "late.txt"
    path.write_text(KEY, encoding="utf-8")
    return path


@pytest.mark.parametrize("refused", [False, True])
def test_p7_outputs_written_after_the_scan_are_quarantined_without_the_key(
    ready: World, refused: bool
) -> None:
    def after(argv: list[str]) -> None:
        if argv[1] == "inspect":
            ready.docker.ps = lambda: "0123456789ab tsb-left-a1\n"

    ready.docker.on_call = after
    assert ready.smoke() == 1
    assert ready.result(1)["scanned"] is False
    late = _leak_late(ready, 1)
    ready.docker.on_call = lambda _argv: None
    assert ready.smoke() == 2 and late.exists()  # the container may still write
    ready.docker.ps = lambda: ""
    if refused:  # no key at all: still removed
        assert pilot.main(["smoke", "--key-file", str(ready.root / "none")]) == 2
    else:
        assert ready.smoke() == 2
    assert not late.exists()
    assert [p.name for p in late.parent.iterdir()] == [lk.QUARANTINE_MARKER]


def test_p7_outputs_of_a_killed_run_are_quarantined(ready: World) -> None:
    def kill(argv: list[str]) -> None:
        if argv[1] == "inspect":
            _die()

    ready.docker.on_call = kill
    assert os.WIFSIGNALED(_forked(ready.smoke))
    late = _leak_late(ready, 1)
    ready.docker.on_call = lambda _argv: None
    assert ready.smoke() == 2 and not late.exists()


def test_p7_scanned_outputs_are_kept(ready: World) -> None:
    assert ready.smoke() == 0 and ready.rest() == 0
    for n in range(1, 9):
        assert ready.result(n)["scanned"] is True
        assert (ready.state / "runs" / str(n) / "stream.jsonl").is_file()


def test_p7_a_directory_named_like_the_key_is_a_leak(ready: World) -> None:
    def name(argv: list[str]) -> None:
        if argv[1] == "inspect":
            (ready.state / "runs" / "1" / "state-out" / KEY).mkdir()

    ready.docker.on_call = name
    assert ready.smoke() == 1
    assert "key leak" in ready.result(1)["reason"]
    assert not (ready.state / "runs" / "1" / "state-out").exists()


def test_p4_reasons_found_before_a_failing_check_are_kept(
    ready: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def after(argv: list[str]) -> None:
        if argv[1] == "inspect":
            ready.docker.ps = lambda: "0123456789ab tsb-left-a1\n"
            (ready.state / "runs" / "1" / "leak.txt").write_text(KEY, encoding="utf-8")

    def broken(*_args: object) -> Path:
        raise OSError("directory not empty")

    ready.docker.on_call = after
    monkeypatch.setattr(pilot, "scan_for_token", lambda paths, _key: list(paths))
    monkeypatch.setattr(pilot, "quarantine", broken)
    monkeypatch.setattr(bk, "scan_for_token", lambda _paths, _key: [])
    assert ready.smoke() == 1
    reason = ready.result(1)["reason"]
    assert "docker rm -f tsb-left-a1" in reason and "key leak" in reason
    assert "OSError" in reason and ready.result(1)["scanned"] is False


def test_p1_a_closed_stdout_does_not_waste_an_attempt(
    ready: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def closed(*_args: object, **_kw: object) -> None:
        raise BrokenPipeError

    monkeypatch.setattr("builtins.print", closed)
    assert ready.smoke() == 0
    assert len(ready.docker.starts) == 2


def test_p13_a_path_docker_cannot_mount_is_refused_before_any_state(world: World) -> None:
    bad = world.root / "ws:1"
    world.workspace.rename(bad)
    world.workspace = bad
    assert world.init() == 2 and not world.state.exists()


def test_p13_init_fetches_main_whatever_the_refspec(world: World) -> None:
    _git(world.repo, "config", "remote.origin.fetch", "+refs/heads/x:refs/remotes/origin/x")
    _git(world.repo, "update-ref", "-d", "refs/remotes/origin/main")
    assert world.init() == 0


def test_p2_a_failed_init_says_how_to_start_over(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail(*_args: object, **_kw: object) -> Any:
        raise fz.FreezeError("disk full")

    monkeypatch.setattr(pilot, "freeze", fail)
    assert world.init() == 2
    err = capsys.readouterr().err
    assert "disk full" in err and "nothing was committed" in err and str(world.state) in err
    assert world.attempts() == []


def test_a_unicode_line_separator_never_splits_a_record(ready: World) -> None:
    def odd(run: Run) -> None:
        assert run.result is not None
        run.result["result"] = "a\x85b\u2028c\u2029d"
        run.init["note"] = "x\x85y"

    real = json.dumps
    ready.docker.edit[1] = odd
    with pytest.MonkeyPatch.context() as mp:
        # as JSON.stringify writes them: raw, not escaped
        mp.setattr(Run, "write", _raw_writer(real))
        assert ready.smoke() == 0
    assert ready.result(1)["cost_usd"] == 0.5
    assert ready.result(1)["api_key_source"] == "ANTHROPIC_API_KEY"


def _raw_writer(dumps: Callable[..., str]) -> Callable[[Run, Path], None]:
    plain = Run.write

    def write(self: Run, out: Path) -> None:
        plain(self, out)
        lines = [self.init, *self.events, *([self.result] if self.result else [])]
        text = "".join(dumps(e, ensure_ascii=False) + "\n" for e in lines)
        (out / "stream.jsonl").write_bytes(text.encode("utf-8"))

    return write


def test_only_macos_is_supported(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # on native Linux Docker the host user could not read the container's root-owned outputs
    monkeypatch.setattr(pilot, "_PLATFORM", "linux")
    assert world.init() == 2 and not world.state.exists()
    assert "macOS only" in capsys.readouterr().err


# --- P11: the budget end ---------------------------------------------------------------------


def _pend(run: Run) -> None:
    budget_end(run)
    _retry(run)


def _exit_doc(**changes: object) -> Callable[[Run], None]:
    def edit(run: Run) -> None:
        budget_end(run)
        assert run.exit_doc is not None
        run.exit_doc |= changes

    return edit


def _no_state(run: Run) -> None:
    budget_end(run)
    run.state_out = False


def _no_exit(run: Run) -> None:
    budget_end(run)
    run.exit_doc = None


def _rejected(run: Run) -> None:
    budget_end(run)
    info = {"status": "rejected", "rateLimitType": "five_hour"}
    run.events.insert(0, {"type": "rate_limit_event", "rate_limit_info": info})


def _bud(**result: object) -> Callable[[Run], None]:
    return _and(budget_end, _set_result(**result))


NOT_BUDGET: dict[str, Callable[[Run], None]] = {
    "auth text": _bud(errors=["authentication_error"]),
    "auth status": _bud(api_error_status=401),
    "rate text": _bud(errors=["rate_limit_error"]),
    "rate status": _bud(api_error_status=429),
    "rate event": _rejected,
    "api text": _bud(errors=["overloaded_error"]),
    "api status": _bud(api_error_status=529),
    "api 400": _bud(api_error_status=400),
    "api 402": _bud(api_error_status=402),
    "api 404": _bud(api_error_status=404),
    "api 402 text": _bud(errors=["API Error: 402 billing"]),
    "context": _bud(errors=["prompt is too long"]),
    "load": _and(budget_end, _set_init("plugin_errors", ["bad"])),
    "no init": _and(budget_end, _set_init("subtype", "other")),
    "no exit.json": _no_exit,
    "no state-out": _no_state,
    "patch exit": _exit_doc(patch_exit=1),
    "patch exit false": _exit_doc(patch_exit=False),
    "patch exit missing": _exit_doc(patch_exit=None),
    "timeout": _exit_doc(timed_out=True, agent_exit=124),
    "timed_out missing": _exit_doc(timed_out=None),
    "pending retry": _pend,
}


@pytest.mark.parametrize("case", list(NOT_BUDGET))
@pytest.mark.parametrize("attempt", [1, 2])
def test_p11_only_a_clean_budget_end_goes_on(ready: World, case: str, attempt: int) -> None:
    ready.docker.edit[attempt] = NOT_BUDGET[case]
    assert ready.smoke() == 1
    assert ready.result(attempt)["verdict"] == "stop"
    ready.refuses_everything()


def test_p11_outcome_problems_and_liveness_stop_a_budget_end(ready: World) -> None:
    ready.docker.edit[2] = _and(budget_end, _inert)
    assert ready.smoke() == 1
    assert "not live" in ready.result(2)["reason"]


def test_p11_a_nonzero_docker_exit_stops_a_budget_end(
    ready: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready.docker.edit[1] = budget_end
    real = ready.docker.__call__

    def failing(
        argv: list[str], env: Mapping[str, str], timeout: float | None
    ) -> subprocess.CompletedProcess[str]:
        proc = real(argv, env, timeout)
        return subprocess.CompletedProcess(argv, 3, "", "") if argv[1] == "run" else proc

    monkeypatch.setattr(pilot, "RUNNER", failing)
    assert ready.smoke() == 1
    assert "docker run exited 3" in ready.result(1)["reason"]


def test_p11_key_source_reader_is_capped_and_never_follows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    stream = run_dir / "stream.jsonl"
    first = {"type": "system", "subtype": "init", "apiKeySource": "one"}
    lines = ["not json", "[1]", json.dumps({"type": "x"}), json.dumps(first)]
    lines.append(json.dumps(first | {"apiKeySource": "two"}))
    stream.write_text("\n".join(lines), encoding="utf-8")
    assert pv.api_key_source(run_dir) == "one"
    with monkeypatch.context() as m:
        m.setattr(pv, "STREAM_CAP", 10)
        with pytest.raises(pv.UnreadableOutput):
            pv.api_key_source(run_dir)
    stream.rename(tmp_path / "real")
    stream.symlink_to(tmp_path / "real")
    with pytest.raises(pv.UnreadableOutput):
        pv.api_key_source(run_dir)
    stream.unlink()
    with pytest.raises(pv.UnreadableOutput):
        pv.api_key_source(run_dir)
    os.mkfifo(stream)
    with pytest.raises(pv.UnreadableOutput):
        pv.api_key_source(run_dir)


# --- P12: rest needs a clean, approved smoke -------------------------------------------------


def test_p12_rest_needs_the_flag_and_both_go_results(
    ready: World, capsys: pytest.CaptureFixture[str]
) -> None:
    assert ready.rest() == 2  # nothing ran yet
    assert "smoke" in capsys.readouterr().err
    ready.docker.edit[2] = _set_result(total_cost_usd=7)
    assert ready.smoke() == 1
    assert ready.rest() == 2  # a stop verdict
    assert len(ready.docker.starts) == 2


def test_p12_rest_without_the_flag_or_a_result(ready: World) -> None:
    assert ready.smoke() == 0
    assert pilot.main(["rest", "--key-file", str(ready.key_file)]) == 2
    (ready.state / "result-2.json").rename(ready.root / "kept")
    assert ready.rest() == 2
    assert len(ready.docker.starts) == 2 and len(ready.attempts()) == 2


# --- P13: changed inputs ---------------------------------------------------------------------


def _change_constant(w: World, m: pytest.MonkeyPatch) -> None:
    m.setattr(pp, "MAX_TURNS", 81)


def _change_plan(w: World, m: pytest.MonkeyPatch) -> None:
    path = w.state / "plan.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["constants"]["cli_budget_usd"] = 3.0
    path.write_text(json.dumps(doc), encoding="utf-8")


def _change_dataset(w: World, m: pytest.MonkeyPatch) -> None:
    _dataset(w.workspace, "Another {}.")


def _corrupt_dataset(w: World, m: pytest.MonkeyPatch) -> None:
    with (w.workspace / "dataset.jsonl").open("a", encoding="utf-8") as fh:
        fh.write("\n")


def _empty_statement(w: World, m: pytest.MonkeyPatch) -> None:
    _dataset(w.workspace, "")


def _toolchain_content(w: World, m: pytest.MonkeyPatch) -> None:
    (w.workspace / "toolchain/bin/claude").write_text("other", encoding="utf-8")


def _toolchain_mode(w: World, m: pytest.MonkeyPatch) -> None:
    (w.workspace / "toolchain/bin/claude").chmod(0o755)


def _toolchain_link(w: World, m: pytest.MonkeyPatch) -> None:
    link = w.workspace / "toolchain/bin/link"
    link.unlink()
    link.symlink_to("other")


def _toolchain_name(w: World, m: pytest.MonkeyPatch) -> None:
    (w.workspace / "toolchain/bin/claude").rename(w.workspace / "toolchain/bin/claude2")


def _template_base(w: World, m: pytest.MonkeyPatch) -> None:
    (w.workspace / "templates/baseline/new").mkdir()


def _template_ts(w: World, m: pytest.MonkeyPatch) -> None:
    (w.workspace / "templates/token-sparen/mcp.json").write_text("[]", encoding="utf-8")


def _change_image(w: World, m: pytest.MonkeyPatch) -> None:
    w.docker.images[pp.tasks()[3].image] = "sha256:" + "f" * 64


def _missing_image(w: World, m: pytest.MonkeyPatch) -> None:
    del w.docker.images[pp.tasks()[1].image]


def _plugin(w: World, m: pytest.MonkeyPatch) -> None:
    (w.state / "plugin/hooks/hooks.json").chmod(0o644)


def _dirty(w: World, m: pytest.MonkeyPatch) -> None:
    (w.repo / "hooks/hooks.json").write_text("[]", encoding="utf-8")


def _untracked(w: World, m: pytest.MonkeyPatch) -> None:
    _git(w.repo, "config", "status.showUntrackedFiles", "no")
    (w.repo / "new.py").write_text("", encoding="utf-8")


def _new_head(w: World, m: pytest.MonkeyPatch) -> None:
    _git(w.repo, "commit", "-q", "--allow-empty", "-m", "two")


CHANGES: dict[str, Callable[[World, pytest.MonkeyPatch], None]] = {
    "constant": _change_constant,
    "plan": _change_plan,
    "dataset": _change_dataset,
    "corrupt dataset": _corrupt_dataset,
    "statement": _empty_statement,
    "toolchain content": _toolchain_content,
    "toolchain mode": _toolchain_mode,
    "toolchain link": _toolchain_link,
    "toolchain name": _toolchain_name,
    "baseline template": _template_base,
    "token-sparen template": _template_ts,
    "image": _change_image,
    "missing image": _missing_image,
    "plugin": _plugin,
    "dirty checkout": _dirty,
    "untracked file": _untracked,
    "other HEAD": _new_head,
}


@pytest.mark.parametrize("case", list(CHANGES))
def test_p13_changed_inputs_are_refused_before_the_commitment(
    ready: World, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    CHANGES[case](ready, monkeypatch)
    ready.refuses_everything()
    assert ready.attempts() == [] and ready.docker.starts == []


@pytest.mark.parametrize("case", ["constant", "image", "dirty checkout", "plugin"])
def test_p13_inputs_are_checked_again_before_every_attempt(
    ready: World, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    def change_during_first_run(argv: list[str]) -> None:
        if argv[1] == "rm" and ready.docker.starts:
            CHANGES[case](ready, monkeypatch)

    if case == "plugin":  # already checked after each run (P4): change it between commands
        assert ready.smoke() == 0
        CHANGES[case](ready, monkeypatch)
        assert ready.rest() == 2
        assert len(ready.docker.starts) == 2
        return
    ready.docker.on_call = change_during_first_run
    assert ready.smoke() == 2
    assert ready.attempts() == ["attempt-1.json"] and ready.result(1)["verdict"] == "go"


def test_p13_init_records_every_pinned_input(ready: World) -> None:
    plan = json.loads((ready.state / "plan.json").read_text(encoding="utf-8"))
    assert plan["constants"] == json.loads(json.dumps(pp.constants()))
    assert plan["workspace"] == str(ready.workspace) and plan["commit"] == ready.commit
    assert plan["claude_code"] == VERSION
    assert set(plan["trees"]) == {"toolchain", "templates/baseline", "templates/token-sparen"}
    assert plan["images"] == ready.docker.images and len(plan["images"]) == 4
    meta = json.loads((ready.workspace / "dataset.meta.json").read_text(encoding="utf-8"))
    assert plan["dataset_sha256"] == meta["sha256"]
    frozen = fz.FrozenPlugin(
        ready.state / "plugin", ready.commit, ready.commit, plan["plugin_hash"]
    )
    fz.verify(frozen)


def test_p13_init_accepts_an_ancestor_of_origin_main(world: World) -> None:
    clone = world.root / "clone"
    _git(world.root, "clone", "-q", str(world.root / "origin.git"), str(clone))
    _git(clone, "commit", "-q", "--allow-empty", "-m", "two")
    _git(clone, "push", "-q", "origin", "HEAD:refs/heads/main")
    assert world.init() == 0


@pytest.mark.parametrize(
    "case",
    ["unpushed", "short sha", "head name", "not head", "dirty", "statement", "image", "offline"],
)
def test_p13_init_refusals_create_no_state(
    world: World, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    if case == "unpushed":
        _new_head(world, monkeypatch)
        world.commit = _git(world.repo, "rev-parse", "HEAD")
        _git(world.repo, "branch", "origin/main")  # a local branch never stands in for the remote
    elif case == "short sha":
        world.commit = world.commit[:12]
    elif case == "head name":
        world.commit = "HEAD"
    elif case == "not head":
        _new_head(world, monkeypatch)
        _git(world.repo, "push", "-q", "origin", "HEAD:refs/heads/main")
    elif case == "dirty":
        _dirty(world, monkeypatch)
    elif case == "statement":
        _empty_statement(world, monkeypatch)
    elif case == "image":
        _missing_image(world, monkeypatch)
    else:
        (world.root / "origin.git").rename(world.root / "gone.git")
    assert world.init() == 2
    assert not (world.home / ".token-sparen-bench").exists()


def test_p13_init_refuses_a_workspace_in_a_git_tree_or_missing(world: World) -> None:
    missing = world.root / "missing"
    assert pilot.main(["init", "--workspace", str(missing), "--commit", world.commit]) == 2
    assert not missing.exists()
    inside = world.repo / "ws"
    world.workspace.rename(inside)
    _git(world.repo, "config", "core.excludesFile", "/dev/null")
    assert pilot.main(["init", "--workspace", str(inside), "--commit", world.commit]) == 2
    assert not world.state.exists()


def test_tree_hash_covers_names_modes_contents_and_links(tmp_path: Path) -> None:
    root = tmp_path / "t"
    (root / "a").mkdir(parents=True)
    (root / "a" / "f").write_text("1", encoding="utf-8")
    base = pp.tree_hash(root)
    assert base == pp.tree_hash(root) and len(base) == 64
    (root / "a" / "f").write_text("2", encoding="utf-8")
    assert pp.tree_hash(root) != base
    (root / "a" / "f").write_text("1", encoding="utf-8")
    assert pp.tree_hash(root) == base
    root.chmod(0o711)
    assert pp.tree_hash(root) != base
    os.mkfifo(root / "pipe")
    with pytest.raises(pilot.CliError):
        pp.tree_hash(root)
    link = tmp_path / "link"
    link.symlink_to(root / "a")
    with pytest.raises(pilot.CliError):
        pp.tree_hash(link)


def test_windows_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pilot, "_PLATFORM", "win32")
    assert pilot.main(["status"]) == 2
