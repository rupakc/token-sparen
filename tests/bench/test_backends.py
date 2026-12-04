"""Execution backends (M5 Task 6): fake backend end to end, Docker backend via a mocked CLI.

No test here runs Docker or `claude`: the Docker backend's subprocess calls go to `FakeDocker`,
which records them and plays the container's part (writing what `entry.sh` writes to
/run-out); `entry.sh` itself runs on POSIX hosts with a fake `timeout` and a fake agent.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from bench import arms as am
from bench import backends as bk
from bench import budget as bd
from bench import budget_log as bl
from bench import freeze as fz
from bench import leak as lk
from bench import proxy as px
from bench import proxy_factory as pf
from bench import proxy_policy as pp
from bench import tasks as tk
from bench.proxy_gate import HandOver

SECRET = "sk-ant-oat01-" + "Q" * 40
MODEL = "claude-sonnet-4-6"
ARMS = am.load_arms()
TASK = tk.FAKE_TASKS[0]
GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
GIT += ["-c", "commit.gpgSign=false", "-c", "init.defaultBranch=main", "-c", "core.autocrlf=false"]
POSIX = pytest.mark.skipif(os.name != "posix", reason="entry.sh runs under a POSIX shell")


@pytest.fixture(scope="module")
def frozen(tmp_path_factory: pytest.TempPathFactory) -> fz.FrozenPlugin:
    root = tmp_path_factory.mktemp("plugin-src")
    files = {
        ".claude-plugin/plugin.json": b'{"name": "token-sparen", "version": "0.0.0"}\n',
        "hooks/hooks.json": b"{}\n",
        "skills/token-sparen/SKILL.md": b"# skill\n",
        "token_sparen/__init__.py": b"",
    }
    for rel, data in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "p"]):
        subprocess.run([*GIT, "-C", str(root), *args], check=True, capture_output=True)
    dest = tmp_path_factory.mktemp("frozen-parent") / "frozen"
    return fz.freeze(root, "HEAD", dest, dry_run=True)


def _req(
    tmp_path: Path,
    arm: str = "baseline",
    *,
    frozen: fz.FrozenPlugin | None = None,
    timeout_s: int = 600,
    attempt: int = 1,
    tag: str = "r",
    rehearsal_id: str = "a" * 64,  # = REHEARSAL (a valid 64-hex id); the api-key path ignores it
) -> bk.RunRequest:
    state_in = tmp_path / f"state-in-{tag}"
    state_in.mkdir(exist_ok=True)
    return bk.RunRequest(
        task=TASK,
        arm=ARMS[arm],
        seed=0,
        stage="screening",
        model=MODEL,
        effort="high",
        max_turns=80,
        timeout_s=timeout_s,
        state_in=state_in,
        run_dir=tmp_path / f"run-{tag}",
        frozen=frozen if ARMS[arm].uses_frozen_plugin else None,
        attempt=attempt,
        campaign="c1",
        problem_statement="calc.total(n) misses n.",
        rehearsal_id=rehearsal_id,
    )


def _env_base() -> dict[str, str]:
    base = {"CLAUDE_CODE_OAUTH_TOKEN": SECRET, "ANTHROPIC_API_KEY": "sk-ant-api-nope"}
    for key in ("PATH", "SYSTEMROOT"):
        if key in os.environ:
            base[key] = os.environ[key]
    return base


# --- argv --------------------------------------------------------------------------------


def test_argv_pins_flags(tmp_path: Path, frozen: fz.FrozenPlugin) -> None:
    argv = bk.build_claude_argv(_req(tmp_path, "token-sparen", frozen=frozen), mcp_path="/m.json")
    assert argv[0] == "claude"
    pairs = {argv[i]: argv[i + 1] for i in range(1, len(argv) - 1)}
    assert pairs["--model"] == MODEL and pairs["--effort"] == "high"
    assert pairs["--max-turns"] == "80"
    assert pairs["--output-format"] == "stream-json"
    assert pairs["--permission-mode"] == "bypassPermissions"
    assert pairs["--setting-sources"] == "user"
    assert pairs["--mcp-config"] == "/m.json"
    assert pairs["--plugin-dir"] == "/opt/plugin/token-sparen"
    for flag in ("--verbose", "--include-hook-events", "--strict-mcp-config"):
        assert flag in argv
    prompt = pairs["-p"]
    assert prompt.startswith(bk.PROMPT_FILE.read_text(encoding="utf-8").strip()[:40])
    assert prompt.rstrip().endswith("calc.total(n) misses n.")
    assert "--append-system-prompt" not in argv

    base = bk.build_claude_argv(_req(tmp_path), mcp_path="/m.json")
    assert "--plugin-dir" not in base
    concise = bk.build_claude_argv(_req(tmp_path, "concise"), mcp_path="/m.json")
    i = concise.index("--append-system-prompt")
    assert concise[i + 1] == ARMS["concise"].append_system_prompt
    wrapped = bk.build_claude_argv(_req(tmp_path, "headroom"), mcp_path="/m.json")
    assert wrapped[:4] == ["headroom", "wrap", "claude", "--"] and wrapped[4] == "-p"


def test_container_name_and_key(tmp_path: Path) -> None:
    req = _req(tmp_path, attempt=2)
    assert req.key_id == f"c1/screening/baseline/0/{TASK.instance_id}"
    name = bk.container_name(req.key_id, 2)
    assert name.startswith("tsb-") and name.endswith("-a2") and len(name) == len("tsb-") + 12 + 3
    assert name == bk.container_name(req.key_id, 2) != bk.container_name(req.key_id, 3)


def test_fixed_env_pins_global_constraints() -> None:
    env = bk.fixed_env(80)
    assert env["CLAUDE_CODE_MAX_TURNS"] == "80"
    for key in (
        "DISABLE_AUTOUPDATER",
        "IS_SANDBOX",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY",
        "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB",
        "DO_NOT_TRACK",
    ):
        assert env[key] == "1"


# --- fake backend ------------------------------------------------------------------------


def _fake(scenario: str) -> bk.FakeBackend:
    return bk.FakeBackend(scenario=lambda _req: scenario, environ=_env_base())


@pytest.mark.parametrize(
    ("scenario", "status", "has_patch", "promoted"),
    [
        ("success", ("ok", "success"), True, True),
        ("fail", ("ok", "success"), False, True),
        ("quota", ("infra_fail", "rate"), False, False),
        ("auth", ("infra_fail", "auth"), False, False),
        ("api", ("infra_fail", "api"), False, False),
        ("inert", ("infra_fail", "load"), True, False),
        ("timeout", ("agent_fail", "timeout"), True, True),
        ("leak", ("infra_fail", "leak"), False, False),
        ("crash", ("infra_fail", "unknown"), False, False),
    ],
)
def test_fake_backend_scenarios(
    tmp_path: Path,
    frozen: fz.FrozenPlugin,
    scenario: str,
    status: tuple[str, str],
    has_patch: bool,
    promoted: bool,
) -> None:
    req = _req(tmp_path, "token-sparen", frozen=frozen)
    out = _fake(scenario).run(req)
    assert out.status == status, out.problems
    assert ("n + 1" in out.patch) is has_patch
    assert (out.state_out is not None) is promoted
    if promoted:
        assert out.state_out is not None
        assert (out.state_out / ".token-sparen" / "projects").is_dir()
        assert list((out.state_out / ".claude" / "projects").rglob("*.jsonl"))
    if scenario == "leak":
        assert (req.run_dir / lk.QUARANTINE_MARKER).is_file()
        assert [p.name for p in req.run_dir.iterdir()] == [lk.QUARANTINE_MARKER]
    if scenario == "success":
        assert out.metrics is not None and out.metrics.session_id
        assert json.loads((req.run_dir / "exit.json").read_text(encoding="utf-8")) == {
            "agent_exit": 0,
            "timed_out": False,
            "patch_exit": 0,
        }
    assert out.wall_s >= 0


def test_fake_backend_state_in_reaches_the_run_and_carries(
    tmp_path: Path, frozen: fz.FrozenPlugin
) -> None:
    req = _req(tmp_path, "token-sparen", frozen=frozen)
    marker = req.state_in / ".token-sparen" / "global" / "carried.json"
    marker.parent.mkdir(parents=True)
    marker.write_text("{}", encoding="utf-8")
    out = _fake("success").run(req)
    assert out.state_out is not None
    assert (out.state_out / ".token-sparen" / "global" / "carried.json").is_file()


def test_fake_backend_baseline_and_refusals(tmp_path: Path, frozen: fz.FrozenPlugin) -> None:
    out = _fake("success").run(_req(tmp_path, "baseline", tag="b"))
    assert out.status == ("ok", "success")
    # a frozen-plugin arm without a frozen plugin is a load failure, never a run of nothing
    no_plugin = replace(_req(tmp_path, "token-sparen", tag="np"), frozen=None)
    assert _fake("success").run(no_plugin).status == ("infra_fail", "load")
    # a run directory that already holds outputs is refused
    used = _req(tmp_path, tag="used")
    used.run_dir.mkdir()
    (used.run_dir / "stream.jsonl").write_text("", encoding="utf-8")
    with pytest.raises(bk.BackendError):
        _fake("success").run(used)
    # a task that is not the fake task
    other = replace(_req(tmp_path, tag="o"), task=replace(TASK, base_commit="0" * 40))
    with pytest.raises(bk.BackendError):
        _fake("success").run(other)


def test_fake_backend_refuses_changed_frozen_plugin(
    tmp_path: Path, frozen: fz.FrozenPlugin
) -> None:
    changed = replace(frozen, plugin_hash="0" * 64)
    req = _req(tmp_path, "token-sparen", frozen=changed)
    with pytest.raises(fz.FrozenPluginChanged):
        _fake("success").run(req)


def test_fake_backend_image_and_disk_contract(tmp_path: Path) -> None:
    fake = _fake("success")
    fake.ensure_image("img:1")
    assert bk.release_image(fake, "img:1", keep=frozenset()) is True
    assert bk.release_image(fake, "img:2", keep=frozenset({"img:2"})) is False
    assert fake.removed == ["img:1"] and fake.ensured == ["img:1"]
    assert fake.free_disk_gb() > 30
    assert fake.reap("c1") == 0


def test_token_never_in_argv_or_files(tmp_path: Path, frozen: fz.FrozenPlugin) -> None:
    # the fake backend still carries the OAuth token to the fake agent (Task 7 moves it to the
    # proxy); the DockerBackend secret-file guarantees live in the api-key/proxy tests below.
    fake = _fake("success")
    req = _req(tmp_path, "token-sparen", frozen=frozen)
    out = fake.run(req)
    assert out.status == ("ok", "success")
    assert fake.last_argv and not any(SECRET in a for a in fake.last_argv)
    assert "ANTHROPIC_API_KEY" not in fake.last_env_names
    assert lk.scan_for_token([req.run_dir], SECRET) == []
    entry = bk.ENTRY_SCRIPT.read_text(encoding="utf-8")
    assert "export CLAUDE_CODE_OAUTH_TOKEN" not in entry


# --- docker backend (mocked CLI) ---------------------------------------------------------


def _cp(argv: list[str], out: str = "", rc: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(argv, rc, out, "")


Container = Callable[[Path, Mapping[str, str]], None]


class FakeDocker:
    """Records docker CLI calls; plays the container for `docker run`."""

    def __init__(
        self,
        *,
        container: Container | None = None,
        key_ids: str = "",
        oom: bool = False,
        hang: bool = False,
        run_rc: int = 0,
        busy: str = "",
        image_present: bool = True,
        ps_rc: int = 0,
        sticky: bool = False,
        df: str = "Filesystem 1024-blocks Used Available Capacity Mounted on\n"
        "overlay 100000000 1000 62500000 1% /\n",
    ) -> None:
        self.calls: list[tuple[list[str], dict[str, str], float | None]] = []
        self.container, self.key_ids, self.oom, self.hang = container, key_ids, oom, hang
        self.run_rc, self.busy, self.image_present, self.df = run_rc, busy, image_present, df
        self.ps_rc, self.sticky = ps_rc, sticky  # sticky: `rm -f` does not remove orphans
        self.secret_seen: tuple[str, int] | None = None

    def __call__(
        self, argv: list[str], env: Mapping[str, str], timeout: float | None
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(argv), dict(env), timeout))
        assert argv[0] == "docker"
        if argv[1] == "context":  # host_check: active context endpoint
            return _cp(argv, "unix:///var/run/docker.sock\n")
        if argv[1] == "info":  # host_check: daemon OS
            return _cp(argv, "Docker Desktop\n")
        if argv[1] == "ps":
            label = argv[argv.index("--filter") + 1]
            if label.startswith("label=tsb.key="):
                return _cp(argv, self.key_ids, self.ps_rc)
            return _cp(argv, "" if label.startswith("name=") else self.busy, self.ps_rc)
        if argv[1:3] == ["rm", "-f"] and not self.sticky:
            self.key_ids = "\n".join(i for i in self.key_ids.split() if i not in argv[3:])
        if argv[1] == "run" and "--rm" not in argv:
            mounts = dict(_mounts(argv))
            if bk.SECRET_MOUNT in mounts:
                token_file = Path(mounts[bk.SECRET_MOUNT].removesuffix(":ro")) / "token"
                mode = token_file.stat().st_mode & 0o777
                self.secret_seen = (token_file.read_text(encoding="utf-8"), mode)
            if self.hang:
                raise subprocess.TimeoutExpired(argv, timeout or 0)
            if self.container is not None:
                self.container(Path(mounts["/run-out"]), env)
            return _cp(argv, rc=self.run_rc)
        if argv[1] == "run":  # disk probe
            return _cp(argv, self.df)
        if argv[1] == "inspect":
            return _cp(argv, "true\n" if self.oom else "false\n")
        if argv[1:3] == ["image", "inspect"]:
            return _cp(argv, rc=0 if self.image_present else 1)
        return _cp(argv)

    def run_call(self) -> tuple[list[str], dict[str, str], float | None]:
        runs = [c for c in self.calls if c[0][1] == "run" and "--rm" not in c[0]]
        assert len(runs) == 1
        return runs[0]

    def last_index(self, *prefix: str) -> int:
        hits = [i for i, c in enumerate(self.calls) if c[0][: len(prefix)] == list(prefix)]
        assert hits, f"no call {prefix}"
        return hits[-1]

    def index(self, *prefix: str) -> int:
        for i, (argv, _, _) in enumerate(self.calls):
            if argv[: len(prefix)] == list(prefix):
                return i
        raise AssertionError(f"no call {prefix}")


def _mounts(argv: list[str]) -> list[tuple[str, str]]:
    """(container path, host path + ":ro" when read-only) of every -v."""
    out = []
    for i, a in enumerate(argv):
        if a == "-v":
            spec = argv[i + 1]
            ro = spec.endswith(":ro")
            src, dst = spec.removesuffix(":ro").rsplit(":", 1)
            out.append((dst, src + (":ro" if ro else "")))
    return out


STREAM = [
    {
        "type": "system",
        "subtype": "init",
        "session_id": "s1",
        "model": MODEL,
        "claude_code_version": "2.1.150",
        "plugins": [],
        "mcp_servers": [],
    },
    {
        "type": "system",
        "subtype": "hook_response",
        "hook_event": "SessionStart",
        "hook_name": "SessionStart",
        "command": 'python3 -I "/opt/plugin/token-sparen/hooks/run.py" SessionStart',
        "exit_code": 0,
        "outcome": "success",
        "session_id": "s1",
    },
    {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "session_id": "s1",
        "num_turns": 1,
        "total_cost_usd": 0.01,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    },
]


def _write_container_outputs(
    out: Path, *, agent_exit: int, timed_out: bool, stream: list[dict[str, Any]], ts: bool
) -> None:
    lines = [json.dumps(e) for e in stream]
    if ts:
        init = dict(
            stream[0], plugins=[{"name": "token-sparen", "path": "/opt/plugin/token-sparen"}]
        )
        lines[0] = json.dumps(init)
    (out / "stream.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (out / "patch.diff").write_text("diff --git a/calc.py b/calc.py\n+n + 1\n", encoding="utf-8")
    sess = out / "state-out" / ".token-sparen" / "projects" / ("0" * 16) / "sessions" / "s1.json"
    sess.parent.mkdir(parents=True)
    sess.write_text("{}", encoding="utf-8")
    exit_doc = {"agent_exit": agent_exit, "timed_out": timed_out, "patch_exit": 0}
    (out / "exit.json").write_text(json.dumps(exit_doc), encoding="utf-8")


def _container_success(out: Path, env: Mapping[str, str]) -> None:
    _write_container_outputs(out, agent_exit=0, timed_out=False, stream=STREAM, ts=True)


def _container_timeout(out: Path, env: Mapping[str, str]) -> None:
    _write_container_outputs(out, agent_exit=124, timed_out=True, stream=STREAM[:2], ts=True)


def _docker(tmp_path: Path, docker: FakeDocker, **kw: Any) -> bk.DockerBackend:
    toolchain = tmp_path / "toolchain"
    templates = tmp_path / "templates"
    for name in ("baseline", "token-sparen"):
        (templates / name / ".claude").mkdir(parents=True, exist_ok=True)
    toolchain.mkdir(exist_ok=True)
    kw.setdefault("credential", "api-key")  # the container mechanics are credential-agnostic
    return bk.DockerBackend(toolchain, templates, runner=docker, environ=_env_base(), **kw)


def test_docker_command_limits_and_mounts(tmp_path: Path, frozen: fz.FrozenPlugin) -> None:
    docker = FakeDocker(container=_container_success)
    backend = _docker(tmp_path, docker)
    req = _req(tmp_path, "token-sparen", frozen=frozen)
    out = backend.run(req)
    assert out.status == ("ok", "success"), out.problems
    argv, env, timeout = docker.run_call()
    name = bk.container_name(req.key_id, req.attempt)
    flags = {argv[i]: argv[i + 1] for i in range(len(argv) - 1) if argv[i].startswith("--")}
    assert flags["--name"] == name
    assert flags["--platform"] == "linux/arm64"
    assert flags["--memory"] == "4g" and flags["--memory-swap"] == "4g"
    assert flags["--cpus"] == "4" and flags["--pids-limit"] == "4096"
    assert flags["--pull"] == "never"
    labels = [argv[i + 1] for i, a in enumerate(argv) if a == "--label"]
    assert labels == ["tsb.campaign=c1", f"tsb.key={req.key_id}"]
    mounts = dict(_mounts(argv))
    assert mounts["/opt/bench"] == f"{tmp_path / 'toolchain'}:ro"
    assert mounts["/opt/plugin/token-sparen"] == f"{frozen.path}:ro"
    assert mounts["/state-in"] == f"{req.state_in}:ro"
    assert mounts["/run-out"] == str(req.run_dir)  # the only writable mount
    assert mounts["/opt/template"] == f"{tmp_path / 'templates' / 'token-sparen'}:ro"
    assert mounts["/opt/tsb/entry.sh"].endswith(":ro") and mounts["/opt/tsb/patch.py"].endswith(
        ":ro"
    )
    writable = [dst for dst, src in mounts.items() if not src.endswith(":ro")]
    assert writable == ["/run-out"]
    names = [argv[i + 1] for i, a in enumerate(argv) if a == "-e"]
    assert "ANTHROPIC_API_KEY" not in names and "HOME" not in names
    assert env["TSB_TIMEOUT_S"] == "600" and "TSB_TIMEOUT_S" in names
    assert env["TOKEN_SPAREN_PYTHON"] == "/opt/bench/bin/python3.12"
    assert ".headroom/logs" in env["TSB_STATE_PATHS"].splitlines()
    assert ".token-sparen" in env["TSB_STATE_PATHS"].splitlines()
    assert ".claude/projects" in env["TSB_STATE_PATHS"].splitlines()
    assert env["TSB_PATCH_EXCLUDES"].splitlines() == list(ARMS["token-sparen"].patch_excludes)
    assert env["TSB_BASE_COMMIT"] == TASK.base_commit
    # image, then the entry script, then the claude argv
    image_at = argv.index(TASK.image)
    assert argv[image_at + 1 : image_at + 3] == ["/opt/tsb/entry.sh", "claude"]
    assert flags["--entrypoint"] == "/bin/sh"
    # the host backstop is the agent timeout + 120 s; the agent timeout runs inside
    assert timeout == 600 + bk.BACKSTOP_S == 720
    entry = bk.ENTRY_SCRIPT.read_text(encoding="utf-8")
    assert 'timeout --signal=TERM --kill-after=30 "$TSB_TIMEOUT_S"' in entry
    # client env is explicit: no stray host variable reaches docker
    assert set(env) <= set(bk.CLIENT_ENV_KEYS) | set(names)
    # container inspected for OOM, then removed
    removals = [i for i, c in enumerate(docker.calls) if c[0] == ["docker", "rm", "-f", name]]
    assert removals[0] < docker.index("docker", "run", "--name") < docker.index("docker", "inspect")
    assert docker.index("docker", "inspect") < removals[-1]


def test_docker_hardening_and_per_arm_network(tmp_path: Path) -> None:
    docker = FakeDocker(container=_container_success)
    backend = _docker(tmp_path, docker, networks={"baseline": "tsb-egress"})
    backend.run(_req(tmp_path))
    argv, _, _ = docker.run_call()
    flags = {argv[i]: argv[i + 1] for i in range(len(argv) - 1) if argv[i].startswith("--")}
    assert flags["--network"] == "tsb-egress"
    assert flags["--cap-drop"] == "ALL"
    assert flags["--security-opt"] == "no-new-privileges"
    added = {argv[i + 1] for i, a in enumerate(argv) if a == "--cap-add"}
    assert added == set(bk.CAP_ADD)
    other = FakeDocker(container=_container_success)
    _docker(tmp_path, other).run(_req(tmp_path, tag="n2"))
    argv2, _, _ = other.run_call()
    assert argv2[argv2.index("--network") + 1] == bk.DEFAULT_NETWORK


def _planted_link(out: Path, env: Mapping[str, str]) -> None:
    _container_success(out, env)
    secret = out.parent / "host-private.txt"
    secret.write_text("HOST PRIVATE CONTENT", encoding="utf-8")
    (out / "patch.diff").unlink()
    (out / "patch.diff").symlink_to(secret)


@POSIX
def test_planted_link_in_run_out_is_never_read(tmp_path: Path) -> None:
    out = _docker(tmp_path, FakeDocker(container=_planted_link)).run(_req(tmp_path))
    assert out.status == ("infra_fail", "load")
    assert out.patch == "" and out.metrics is None and out.state_out is None
    assert "HOST PRIVATE CONTENT" not in repr(out)
    assert any("patch.diff" in p for p in out.problems)


def test_oversized_run_output_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bk, "RUN_OUT_MAX_BYTES", 100)
    out = _docker(tmp_path, FakeDocker(container=_container_success)).run(_req(tmp_path))
    assert out.status == ("infra_fail", "load") and out.patch == ""
    assert any("exceed" in p for p in out.problems)


def test_oversized_single_output_is_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(bk.OUTPUT_CAPS, "patch.diff", 10)
    out = _docker(tmp_path, FakeDocker(container=_container_success)).run(_req(tmp_path))
    assert out.status == ("infra_fail", "load") and out.patch == ""


def test_docker_ps_failure_fails_closed(tmp_path: Path) -> None:
    docker = FakeDocker(container=_container_success, ps_rc=1)
    with pytest.raises(bk.BackendError):
        _docker(tmp_path, docker).run(_req(tmp_path))
    assert not [c for c in docker.calls if c[0][1] == "run"]
    with pytest.raises(bk.BackendError):
        _docker(tmp_path, FakeDocker(ps_rc=1)).reap("c1")


def test_orphan_that_survives_removal_blocks_the_run(tmp_path: Path) -> None:
    docker = FakeDocker(container=_container_success, key_ids="dead1\n", sticky=True)
    with pytest.raises(bk.BackendError):
        _docker(tmp_path, docker).run(_req(tmp_path))
    assert not [c for c in docker.calls if c[0][1] == "run"]


def test_docker_oom_is_infra(tmp_path: Path) -> None:
    docker = FakeDocker(container=_container_success, oom=True)
    out = _docker(tmp_path, docker).run(_req(tmp_path))
    assert out.status == ("infra_fail", "docker") and out.state_out is None


def test_docker_client_exit_125_is_infra(tmp_path: Path) -> None:
    docker = FakeDocker(container=None, run_rc=125)
    out = _docker(tmp_path, docker).run(_req(tmp_path))
    assert out.status == ("infra_fail", "docker") and out.patch == ""


def test_orphan_container_killed_before_rerun(tmp_path: Path) -> None:
    docker = FakeDocker(container=_container_success, key_ids="dead1\ndead2\n")
    req = _req(tmp_path, attempt=2)
    _docker(tmp_path, docker).run(req)
    run_at = docker.index("docker", "run", "--name")
    ps_at = docker.index("docker", "ps", "-aq", "--filter", f"label=tsb.key={req.key_id}")
    assert ps_at < docker.index("docker", "rm", "-f", "dead1", "dead2") < run_at
    name = bk.container_name(req.key_id, 2)
    assert docker.index("docker", "rm", "-f", name) < run_at


def test_refuses_when_another_bench_container_runs(tmp_path: Path) -> None:
    docker = FakeDocker(container=_container_success, busy="other\n")
    with pytest.raises(bk.BackendError):
        _docker(tmp_path, docker).run(_req(tmp_path))
    assert not [c for c in docker.calls if c[0][1] == "run"]


def test_reap_kills_campaign_containers(tmp_path: Path) -> None:
    docker = FakeDocker(busy="a\nb\n")
    assert _docker(tmp_path, docker).reap("c1") == 2
    assert ["docker", "ps", "-aq", "--filter", "label=tsb.campaign=c1"] in [
        c[0] for c in docker.calls
    ]
    assert ["docker", "rm", "-f", "a", "b"] in [c[0] for c in docker.calls]
    assert _docker(tmp_path, FakeDocker()).reap("c1") == 0


def test_timeout_inside_container_keeps_patch_and_state(
    tmp_path: Path, frozen: fz.FrozenPlugin
) -> None:
    docker = FakeDocker(container=_container_timeout)
    out = _docker(tmp_path, docker).run(_req(tmp_path, "token-sparen", frozen=frozen))
    assert out.status == ("agent_fail", "timeout")
    assert "n + 1" in out.patch
    assert out.state_out is not None and (out.state_out / ".token-sparen").is_dir()


def test_backstop_kill_at_timeout_plus_120(tmp_path: Path) -> None:
    docker = FakeDocker(hang=True)
    req = _req(tmp_path, timeout_s=900)
    out = _docker(tmp_path, docker).run(req)
    _, _, timeout = docker.run_call()
    assert timeout == 900 + 120
    name = bk.container_name(req.key_id, req.attempt)
    assert docker.index("docker", "rm", "-f", name) < docker.index("docker", "run", "--name")
    assert docker.index("docker", "kill", name) < docker.last_index("docker", "rm", "-f", name)
    assert out.status == ("infra_fail", "docker")
    assert out.patch == "" and out.state_out is None
    assert any("backstop" in p for p in out.problems)


def test_image_removed_after_task_block_unless_kept(tmp_path: Path) -> None:
    docker = FakeDocker()
    backend = _docker(tmp_path, docker)
    assert bk.release_image(backend, "img:a", keep=frozenset({"img:b"})) is True
    assert docker.index("docker", "image", "rm", "img:a") < docker.index(
        "docker", "image", "prune", "-f"
    )
    n = len(docker.calls)
    assert bk.release_image(backend, "img:b", keep=frozenset({"img:b"})) is False
    assert len(docker.calls) == n


def test_ensure_image_pulls_only_when_missing(tmp_path: Path) -> None:
    present = FakeDocker()
    _docker(tmp_path, present).ensure_image("img:a")
    assert not [c for c in present.calls if c[0][1] == "pull"]
    missing = FakeDocker(image_present=False)
    _docker(tmp_path, missing).ensure_image("img:a")
    assert ["docker", "pull", "--platform", "linux/arm64", "img:a"] in [c[0] for c in missing.calls]


def test_free_disk_is_min_of_host_and_docker(tmp_path: Path) -> None:
    docker = FakeDocker()  # 62_500_000 KiB available in the VM = 64.0 GB
    backend = _docker(tmp_path, docker)
    host = shutil.disk_usage(tmp_path).free / 1e9
    assert backend.free_disk_gb() == pytest.approx(min(host, 64.0))
    broken = _docker(tmp_path, FakeDocker(df="garbage"))
    assert broken.free_disk_gb() == 0.0  # unknown = fail closed (pauses the scheduler)


# --- entry.sh (POSIX hosts; the container's part) ----------------------------------------


def _entry_env(tmp_path: Path, scenario: str, timeout_rc: int) -> tuple[dict[str, str], Path]:
    root = tmp_path / "ctr"
    template, state_in, out, home = (root / n for n in ("template", "state-in", "out", "home"))
    for d in (template / ".claude", state_in / ".token-sparen" / "global", out):
        d.mkdir(parents=True)
    (state_in / ".token-sparen" / "global" / "carried.json").write_text("{}", encoding="utf-8")
    os.symlink("/", state_in / "escape")  # never carried into the run home
    testbed = root / "testbed"
    tk.make_fake_repo(testbed)
    bindir = root / "bin"
    bindir.mkdir()
    # fake coreutils `timeout`: drops its options and duration, runs the command, and for
    # the agent (`claude`) reports `timeout_rc` the way GNU timeout does when the limit fired
    fake_timeout = bindir / "timeout"
    fake_timeout.write_text(
        "#!/bin/sh\n"
        'while case "$1" in --*) true ;; *) false ;; esac; do shift; done\n'
        "shift\n"
        'agent=$1\n"$@"\nrc=$?\n'
        f'if [ "$agent" = claude ] && [ {timeout_rc} -ne 0 ]; then exit {timeout_rc}; fi\n'
        "exit $rc\n",
        encoding="utf-8",
    )
    # the fake claude records which credential variables reached its own environment
    fake_claude = bindir / "claude"
    seen = root / "agent-token-seen"
    fake_claude.write_text(
        "#!/bin/sh\n"
        f'printf "key=%s base=%s oauth=%s auth=%s" "${{ANTHROPIC_API_KEY:-}}" '
        f'"${{ANTHROPIC_BASE_URL:-}}" "${{CLAUDE_CODE_OAUTH_TOKEN:-}}" '
        f'"${{ANTHROPIC_AUTH_TOKEN:-}}" > "{seen}"\n'
        f'exec "{sys.executable}" -I "{tk.FAKE_DIR / "agent.py"}" "$@"\n',
        encoding="utf-8",
    )
    secret_dir = root / "secret"
    secret_dir.mkdir()
    (secret_dir / "token").write_text(SECRET, encoding="utf-8")
    (secret_dir / "token").chmod(0o400)
    for f in (fake_timeout, fake_claude):
        f.chmod(0o755)
    env = {
        "PATH": f"{bindir}:/usr/bin:/bin",
        "TSB_BIN": str(bindir),
        "TSB_HOME_DIR": str(home),
        "TSB_TEMPLATE": str(template),
        "TSB_STATE_IN": str(state_in),
        "TSB_OUT": str(out),
        "TSB_TESTBED": str(testbed),
        "TSB_PYTHON": sys.executable,
        "TSB_PATCH_PY": str(bk.PATCH_SCRIPT),
        "TSB_TIMEOUT_S": "5",
        "TSB_BASE_COMMIT": tk.FAKE_BASE_COMMIT,
        "TSB_PATCH_EXCLUDES": "\n".join(ARMS["token-sparen"].patch_excludes),
        "TSB_STATE_PATHS": ".token-sparen\n.claude/projects\n.headroom/logs\n../escape\n",
        "TSB_FAKE_SCENARIO": scenario,
        "TSB_TOKEN_FILE": str(secret_dir / "token"),
        "TSB_CREDENTIAL": "proxy",  # E4's credential mode (the secret stands in for the run token)
        "TSB_PROXY_URL": "http://host.docker.internal:9",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }
    return env, out


def _entry(env: Mapping[str, str], *args: str) -> int:
    return subprocess.run(
        ["/bin/sh", str(bk.ENTRY_SCRIPT), *args], env=dict(env), capture_output=True, check=False
    ).returncode


@POSIX
def test_entry_script_timeout_keeps_patch_and_state(tmp_path: Path) -> None:
    env, out = _entry_env(tmp_path, "timeout", 124)
    argv = ["claude", "-p", "fix", "--model", MODEL, "--plugin-dir", "/opt/plugin/token-sparen"]
    assert _entry(env, *argv) == 0
    assert json.loads((out / "exit.json").read_text(encoding="utf-8")) == {
        "agent_exit": 124,
        "timed_out": True,
        "patch_exit": 0,
    }
    assert "n + 1" in (out / "patch.diff").read_text(encoding="utf-8")
    state = out / "state-out"
    assert (state / ".token-sparen" / "global" / "carried.json").is_file()
    assert list((state / ".token-sparen" / "projects").rglob("*.json"))
    assert list((state / ".claude" / "projects").rglob("*.jsonl"))
    assert not (state / "escape").exists() and not (tmp_path / "ctr" / "escape").exists()
    assert not [p for p in state.rglob("*") if p.is_symlink()]
    assert lk.scan_for_token([out], SECRET) == []
    home = tmp_path / "ctr" / "home"
    assert not (home / "escape").exists()
    assert json.loads((home / "mcp.json").read_text(encoding="utf-8")) == {"mcpServers": {}}
    # the run token + base URL reached the agent's own environment only (entry.sh never exports
    # them to PID 1), and no inherited credential survived
    assert (tmp_path / "ctr" / "agent-token-seen").read_text(encoding="utf-8") == (
        f"key={SECRET} base=http://host.docker.internal:9 oauth= auth="
    )
    assert "TSB_PATCH_TIMEOUT_S" in bk.ENTRY_SCRIPT.read_text(encoding="utf-8")


@POSIX
def test_entry_script_copy_in_failure_aborts_before_the_agent(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads unreadable files")
    env, out = _entry_env(tmp_path, "success", 0)
    bad = Path(env["TSB_TEMPLATE"]) / ".claude" / "unreadable.json"
    bad.write_text("{}", encoding="utf-8")
    bad.chmod(0)
    try:
        assert _entry(env, "claude", "-p", "fix", "--model", MODEL) != 0
    finally:
        bad.chmod(0o600)
    assert not (out / "exit.json").exists() and not (out / "stream.jsonl").exists()
    assert not (tmp_path / "ctr" / "agent-token-seen").exists()


@POSIX
def test_entry_script_replaces_state_out_planted_by_the_agent(tmp_path: Path) -> None:
    env, out = _entry_env(tmp_path, "success", 0)
    planted = out / "state-out" / ".token-sparen"
    planted.mkdir(parents=True)
    (planted / "planted.txt").write_text("x", encoding="utf-8")
    assert _entry(env, "claude", "-p", "fix", "--model", MODEL) == 0
    state = out / "state-out" / ".token-sparen"
    assert (state / "global" / "carried.json").is_file()
    assert not (state / ".token-sparen").exists() and not (state / "planted.txt").exists()


@POSIX
def test_entry_script_success_and_symlinked_state_path(tmp_path: Path) -> None:
    env, out = _entry_env(tmp_path, "success", 0)
    # a run that turns a state path into a link: not copied out
    env["TSB_FAKE_SCENARIO"] = "symlink"
    assert _entry(env, "claude", "-p", "fix", "--model", MODEL) == 0
    doc = json.loads((out / "exit.json").read_text(encoding="utf-8"))
    assert doc == {"agent_exit": 0, "timed_out": False, "patch_exit": 0}
    assert not (out / "state-out" / ".token-sparen").exists()
    assert (out / "stream.jsonl").read_text(encoding="utf-8").count('"type"') >= 3


# --- E4 snapshots: pin the exact container command (pilot plan P8) -------------------------
# `fixtures/e4_snapshot.json` pins the `api-key` pilot's docker command and the agent env for the
# `proxy` (E4) and no-credential modes; recaptured when the OAuth path was removed (proxy backend).

SNAPSHOT = Path(__file__).parent / "fixtures" / "e4_snapshot.json"
ENV_MARKS = {"ANTHROPIC_API_KEY": "stray-key", "ANTHROPIC_AUTH_TOKEN": "stray-auth"}


def e4_docker_snapshot(tmp_path: Path, frozen: fz.FrozenPlugin, arm: str) -> dict[str, Any]:
    docker = FakeDocker(container=_container_success)
    req = _req(tmp_path, arm, frozen=frozen)
    _docker(tmp_path, docker).run(req)
    argv, client_env, timeout = docker.run_call()
    secret = dict(_mounts(argv))[bk.SECRET_MOUNT].removesuffix(":ro")
    places = {
        secret: "<SECRET>",
        str(frozen.path): "<PLUGIN>",
        str(tmp_path): "<TMP>",
        str(bk.BENCH_DIR): "<BENCH>",
        bk.prompt_text(req.problem_statement): "<PROMPT>",
    }

    def clean(text: str) -> str:
        for real, mark in places.items():
            text = text.replace(real, mark)
        return text

    names = {argv[i + 1] for i, a in enumerate(argv) if a == "-e"}
    return {
        "argv": [clean(a) for a in argv],
        "client_env": {k: v for k, v in client_env.items() if k in names},
        "container_env": bk.container_env(req),
        "extra_client_keys": sorted(set(client_env) - names - set(bk.CLIENT_ENV_KEYS)),
        "timeout": timeout,
    }


def agent_env(env: Mapping[str, str], tmp_path: Path) -> dict[str, str]:
    """The environment the agent command gets from `entry.sh` (paths made stable)."""
    dump = tmp_path / "agent-env"
    claude = Path(env["TSB_BIN"]) / "claude"
    claude.write_text(f'#!/bin/sh\n/usr/bin/env > "{dump}"\n', encoding="utf-8")
    assert _entry(env, "claude", "-p", "fix") == 0
    out: dict[str, str] = {}
    places = {
        str(tmp_path.resolve()): "<TMP>",
        str(tmp_path): "<TMP>",
        sys.executable: "<PY>",
        str(bk.BENCH_DIR): "<BENCH>",
    }
    key = ""
    for line in dump.read_text(encoding="utf-8").splitlines():
        for real, mark in places.items():
            line = line.replace(real, mark)
        name, sep, value = line.partition("=")
        if sep and name.replace("_", "x").isalnum():
            key = name
            out[key] = value
        else:  # a further line of a newline-separated value
            out[key] += "\n" + line
    return {k: v for k, v in out.items() if k not in ("PWD", "OLDPWD", "SHLVL", "_")}


@POSIX
@pytest.mark.parametrize("arm", ["baseline", "token-sparen"])
def test_p8_e4_argv_and_container_env_snapshot(
    tmp_path: Path, frozen: fz.FrozenPlugin, arm: str
) -> None:
    expected = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    assert e4_docker_snapshot(tmp_path, frozen, arm) == expected[f"docker-{arm}"]


@POSIX
@pytest.mark.parametrize("credential", ["proxy", "none"])
def test_p8_e4_agent_env_snapshot(tmp_path: Path, credential: str) -> None:
    expected = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    env, _ = _entry_env(tmp_path, "success", 0)
    env |= ENV_MARKS | {"CLAUDE_CODE_OAUTH_TOKEN": "stray-oauth"}
    if credential == "none":  # no credential: TSB_CREDENTIAL unset, no secret mount
        env = {k: v for k, v in env.items() if k not in ("TSB_CREDENTIAL", "TSB_PROXY_URL")}
        Path(env["TSB_TOKEN_FILE"]).unlink()
    assert agent_env(env, tmp_path) == expected[f"agent-env-{credential}"]


# --- the pilot's API key credential (pilot plan D3; P6) -----------------------------------

API_KEY = "sk-ant-api03-" + "Z" * 40


def _api_backend(
    tmp_path: Path, docker: FakeDocker, environ: Mapping[str, str] | None
) -> bk.DockerBackend:
    base = _docker(tmp_path, docker)
    return bk.DockerBackend(
        base.toolchain, base.templates, runner=docker, environ=environ, credential="api-key"
    )


def test_p6_backend_api_key_reaches_only_the_secret_file(tmp_path: Path) -> None:
    docker = FakeDocker(container=_container_success)
    environ = _env_base() | {"ANTHROPIC_API_KEY": API_KEY}
    _api_backend(tmp_path, docker, environ).run(_req(tmp_path))
    argv, env, _ = docker.run_call()
    assert docker.secret_seen is not None and docker.secret_seen[0] == API_KEY
    if os.name == "posix":
        assert docker.secret_seen[1] == 0o400
    names = [argv[i + 1] for i, a in enumerate(argv) if a == "-e"]
    assert "TSB_CREDENTIAL" in names and env["TSB_CREDENTIAL"] == "api-key"
    assert lk.API_KEY_ENV not in env and lk.TOKEN_ENV not in env
    for call_argv, call_env, _ in docker.calls:
        assert not any(API_KEY in a or SECRET in a for a in call_argv)
        assert not any(API_KEY in v or SECRET in v for v in call_env.values())


def test_p8_the_env_scrub_is_off_for_the_api_key_only(tmp_path: Path) -> None:
    # owner decision 2026-11-30: pilot only; every E4 run keeps the scrub
    name = "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"
    docker = FakeDocker(container=_container_success)
    _api_backend(tmp_path, docker, _env_base() | {"ANTHROPIC_API_KEY": API_KEY}).run(_req(tmp_path))
    argv, env, _ = docker.run_call()
    assert env[name] == "0" and argv.count(name) == 1
    assert bk.fixed_env(80)[name] == "1"
    assert bk.container_env(_req(tmp_path))[name] == "1"


@pytest.mark.parametrize("environ", [None, {}, {"ANTHROPIC_API_KEY": ""}, {"X": "y"}])
def test_p6_backend_refuses_a_missing_api_key_before_anything_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, environ: Mapping[str, str] | None
) -> None:
    # never from the process environment, even when no mapping is given
    monkeypatch.setenv("ANTHROPIC_API_KEY", API_KEY)
    docker = FakeDocker(container=_container_success)
    req = _req(tmp_path)
    with pytest.raises(bk.BackendError, match="ANTHROPIC_API_KEY"):
        _api_backend(tmp_path, docker, environ).run(req)
    assert docker.calls == [] and not req.run_dir.exists()


def test_p6_backend_refuses_an_unknown_credential(tmp_path: Path) -> None:
    with pytest.raises(bk.BackendError, match="credential"):
        bk.DockerBackend(tmp_path, tmp_path, credential="other")  # type: ignore[arg-type]


def test_max_budget_is_optional_and_exact(tmp_path: Path) -> None:
    req = _req(tmp_path)
    plain = bk.build_claude_argv(req, mcp_path="/m.json")
    assert "--max-budget-usd" not in plain
    capped = bk.build_claude_argv(replace(req, max_budget_usd=2.0), mcp_path="/m.json")
    assert capped == [*plain, "--max-budget-usd", "2.00"]


@POSIX
def test_p6_entry_api_key_sets_only_the_api_key_on_the_agent(tmp_path: Path) -> None:
    env, out = _entry_env(tmp_path, "success", 0)
    Path(env["TSB_TOKEN_FILE"]).chmod(0o600)
    Path(env["TSB_TOKEN_FILE"]).write_text(API_KEY, encoding="utf-8")
    env |= ENV_MARKS | {"CLAUDE_CODE_OAUTH_TOKEN": "stray-oauth", "TSB_CREDENTIAL": "api-key"}
    # the patch step runs after the agent: it must not see the key
    probe, seen = tmp_path / "probe.sh", tmp_path / "probe-env"
    probe.write_text(f'#!/bin/sh\n/usr/bin/env > "{seen}"\n', encoding="utf-8")
    probe.chmod(0o755)
    env["TSB_PYTHON"] = str(probe)
    got = agent_env(env, tmp_path)
    assert got["ANTHROPIC_API_KEY"] == API_KEY
    assert "ANTHROPIC_AUTH_TOKEN" not in got and "CLAUDE_CODE_OAUTH_TOKEN" not in got
    after = seen.read_text(encoding="utf-8")
    assert API_KEY not in after and "stray-" not in after
    assert lk.scan_for_token([out], API_KEY) == []


@POSIX
@pytest.mark.parametrize("case", ["missing", "empty", "newline", "unreadable", "other", "blank"])
def test_p6_entry_aborts_before_the_agent(tmp_path: Path, case: str) -> None:
    env, out = _entry_env(tmp_path, "success", 0)
    token = Path(env["TSB_TOKEN_FILE"])
    token.chmod(0o600)
    env["TSB_CREDENTIAL"] = {"other": "oauth", "blank": ""}.get(case, "api-key")
    if case == "missing":
        token.unlink()
    elif case in ("empty", "newline"):
        token.write_text("" if case == "empty" else "\n", encoding="utf-8")
    elif case == "unreadable":
        if os.geteuid() == 0:
            pytest.skip("root reads unreadable files")
        token.chmod(0)
    assert _entry(env, "claude", "-p", "fix", "--model", MODEL) == 4
    assert not (out / "exit.json").exists() and not (out / "stream.jsonl").exists()
    assert not (tmp_path / "ctr" / "agent-token-seen").exists()


# --- RunOutcome proxy/stops fields (E4 proxy backend, Task 2) --------------------------------
def _proxy_report(**kw: Any) -> Any:
    from bench.proxy import ProxyReport

    base: dict[str, Any] = dict(
        run_id="r",
        known=0,
        estimated=0,
        cap_hit=False,
        cut_off=None,
        stops=(),
        requests=0,
        successes=0,
        last_failure=None,
        refusals={},
        probes=0,
        charges={},
        betas=frozenset(),
        betas_overflow=False,
        observed=None,
    )
    base.update(kw)
    return ProxyReport(**base)


def test_run_outcome_carries_proxy_and_ordered_stops() -> None:
    report = _proxy_report(known=10)
    stops = (bk.StopReason("internal"), bk.StopReason("key_leak", fingerprint="abcd1234ef567890"))
    oc = bk.RunOutcome(
        status=("ok", ""),
        metrics=None,
        patch="",
        state_out=None,
        wall_s=1.0,
        proxy=report,
        stops=stops,
    )
    assert oc.proxy is report
    assert oc.stops[0].reason == "internal" and oc.stops[0].fingerprint is None
    assert oc.stops[1].reason == "key_leak" and oc.stops[1].fingerprint == "abcd1234ef567890"


def test_run_outcome_defaults_have_no_proxy_or_stops() -> None:
    oc = bk.RunOutcome(status=("ok", ""), metrics=None, patch="", state_out=None, wall_s=0.0)
    assert oc.proxy is None and oc.stops == ()


# --- host_check / refuse_networks_override (E4 proxy backend, Task 4b) -----------------------
def _host_runner(context: str, info: str) -> Any:
    def run(argv: list[str], env: Any, timeout: Any) -> subprocess.CompletedProcess[str]:
        out = {"context": context, "info": info}[argv[1]]
        return subprocess.CompletedProcess(argv, 0, out, "")

    return run


def test_host_check_passes_on_macos_docker_desktop_unix(monkeypatch: Any) -> None:
    monkeypatch.setattr(bk.platform, "system", lambda: "Darwin")
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    bk.host_check(_host_runner("unix:///var/run/docker.sock\n", "Docker Desktop\n"))


@pytest.mark.parametrize("sys_name", ["Linux", "Windows"])
def test_host_check_refuses_non_macos(monkeypatch: Any, sys_name: str) -> None:
    monkeypatch.setattr(bk.platform, "system", lambda: sys_name)
    with pytest.raises(bk.BackendError):
        bk.host_check(_host_runner("unix://x", "Docker Desktop"))


def test_host_check_refuses_tcp_docker_host(monkeypatch: Any) -> None:
    monkeypatch.setattr(bk.platform, "system", lambda: "Darwin")
    monkeypatch.setenv("DOCKER_HOST", "tcp://1.2.3.4:2375")
    with pytest.raises(bk.BackendError):
        bk.host_check(_host_runner("unix://x", "Docker Desktop"))


def test_host_check_refuses_non_unix_context(monkeypatch: Any) -> None:
    monkeypatch.setattr(bk.platform, "system", lambda: "Darwin")
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    with pytest.raises(bk.BackendError):
        bk.host_check(_host_runner("tcp://host:2375", "Docker Desktop"))


def test_host_check_refuses_non_docker_desktop(monkeypatch: Any) -> None:
    monkeypatch.setattr(bk.platform, "system", lambda: "Darwin")
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    with pytest.raises(bk.BackendError):
        bk.host_check(_host_runner("unix://x", "Docker Engine - Community"))


def test_refuse_networks_override() -> None:
    bk.refuse_networks_override({})  # no override: fine
    with pytest.raises(bk.BackendError):
        bk.refuse_networks_override({"baseline": "mynet"})


@POSIX
def test_entry_proxy_strips_inherited_credentials(tmp_path: Path) -> None:
    env, out = _entry_env(tmp_path, "success", 0)
    env = {
        **env,
        "ANTHROPIC_API_KEY": "inherited-key",
        "ANTHROPIC_AUTH_TOKEN": "inherited-auth",
        "CLAUDE_CODE_OAUTH_TOKEN": "inherited-oauth",
    }
    assert _entry(env, "claude", "-p", "fix", "--model", MODEL) == 0
    seen = (tmp_path / "ctr" / "agent-token-seen").read_text(encoding="utf-8")
    # the run token (the mounted secret) and base URL only; every inherited credential stripped
    assert seen == f"key={SECRET} base=http://host.docker.internal:9 oauth= auth="


@POSIX
def test_entry_proxy_requires_proxy_url(tmp_path: Path) -> None:
    env, out = _entry_env(tmp_path, "success", 0)
    env = {k: v for k, v in env.items() if k != "TSB_PROXY_URL"}
    assert _entry(env, "claude", "-p", "fix") == 4
    assert not (tmp_path / "ctr" / "agent-token-seen").exists()


@POSIX
def test_entry_unknown_credential_aborts(tmp_path: Path) -> None:
    env, out = _entry_env(tmp_path, "success", 0)
    env = {**env, "TSB_CREDENTIAL": "bogus"}
    assert _entry(env, "claude", "-p", "fix") == 4
    assert not (tmp_path / "ctr" / "agent-token-seen").exists()


@POSIX
def test_entry_proxy_requires_a_secret(tmp_path: Path) -> None:
    env, out = _entry_env(tmp_path, "success", 0)
    secret = Path(env["TSB_TOKEN_FILE"])
    secret.chmod(0o600)
    secret.write_text("", encoding="utf-8")  # empty mounted secret
    secret.chmod(0o400)
    assert _entry(env, "claude", "-p", "fix") == 4
    assert not (tmp_path / "ctr" / "agent-token-seen").exists()


# --- E4 proxy run (Task 5): teardown, leak scan on the real key, hand-over -----------------

PROXY_KEY = "sk-ant-api" + "A1b2C3d4" * 4  # synthetic, never a real credential
SALT = "p" * 64  # a dummy host salt where the budget salt is not needed
REHEARSAL = "a" * 64  # a rehearsal id is a 64-hex sha
DEAD_UPSTREAM = px.Upstream(host="127.0.0.1", port=1, tls=False)  # no request ever reaches it
_pn = 0


def _pnid() -> str:
    global _pn
    _pn += 1
    return f"{_pn:032x}"


def _proxy_journal(
    tmp_path: Path, *, r: int = 10**12, cap: int = 10**15, scope: str = "smoke-screening"
) -> tuple[bd.Budget, str]:
    """A journal with host/init/authorise but NO run_open (the factory writes run_open)."""
    import hashlib

    parent = tmp_path / f"pj{_pnid()}"
    parent.mkdir()
    budget = bd.Budget.create(parent, clock=lambda: 1.0)
    bid = _pnid()

    def sha(text: str) -> str:
        return hashlib.sha256(text.encode()).hexdigest()

    def put(rec: dict[str, Any]) -> None:
        budget.write(lambda _s, rec=rec: rec)  # type: ignore[misc]

    put({"kind": "init", "budget_id": bid, "campaign": "m5", "workspace": str(tmp_path),
         "workspace_sha256": sha(str(tmp_path))})  # fmt: skip
    put({"kind": "authorise", "budget_id": bid, "scope": scope, "cap": cap, "r": r,
         "provider_limit": max(cap, 10**18), "price_date": "2026-11-30",
         "price_sha256": sha("p"), "policy_sha256": sha("q"),
         "global_inference": True, "no_priority_tier": True})  # fmt: skip
    return budget, bid


def _proxy_policy() -> pp.Policy:
    return pp.Policy(
        model="claude-x", models={}, fields=frozenset(), tool_types=frozenset(),
        content_types=frozenset(), context_edits=frozenset(), sha256="0" * 64,
        max_reservation=10**11,
    )  # fmt: skip


def _proxy_factory(tmp_path: Path, **kw: Any) -> tuple[pf.ProxyFactory, bd.Budget, str]:
    budget, bid = _proxy_journal(tmp_path, **kw)
    factory = pf.ProxyFactory(
        PROXY_KEY, budget, bid, "smoke-screening", _proxy_policy(), budget.view().salt,
        workspace=tmp_path, upstream=DEAD_UPSTREAM,
    )  # fmt: skip
    return factory, budget, bid


def _proxy_backend(
    tmp_path: Path, docker: FakeDocker, factory: pf.ProxyFactory, **kw: Any
) -> bk.DockerBackend:
    toolchain, templates = tmp_path / "toolchain", tmp_path / "templates"
    for name in ("baseline", "token-sparen"):
        (templates / name / ".claude").mkdir(parents=True, exist_ok=True)
    toolchain.mkdir(exist_ok=True)
    return bk.DockerBackend(
        toolchain, templates, runner=docker, environ=_env_base(), credential="proxy",
        factory=factory, **kw
    )  # fmt: skip


@pytest.fixture
def ok_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bk.platform, "system", lambda: "Darwin")
    monkeypatch.delenv("DOCKER_HOST", raising=False)


def _proxy_ok(out: Path, env: Mapping[str, str]) -> None:
    # a clean baseline run (no token-sparen plugin or hook): load verification must pass
    stream = [STREAM[0], STREAM[2]]  # init + result, without the token-sparen hook_response
    _write_container_outputs(out, agent_exit=0, timed_out=False, stream=stream, ts=False)


def _plant_key(out: Path, env: Mapping[str, str]) -> None:
    _proxy_ok(out, env)
    (out / "leak.txt").write_text("see " + PROXY_KEY, encoding="utf-8")


def _plant_oat(out: Path, env: Mapping[str, str]) -> None:
    _proxy_ok(out, env)
    (out / "oat.txt").write_text(SECRET, encoding="utf-8")  # an sk-ant-oat token: other_leak


def _plant_run_token(out: Path, env: Mapping[str, str]) -> None:
    _proxy_ok(out, env)
    (out / "tok.txt").write_text("tsb-run-" + "x" * 43, encoding="utf-8")


def _stops(out: bk.RunOutcome) -> dict[str, str | None]:
    return {s.reason: s.fingerprint for s in out.stops}


def test_proxy_happy_path_mounts_the_token_not_the_key(tmp_path: Path, ok_host: None) -> None:
    docker = FakeDocker(container=_proxy_ok)
    factory, budget, _ = _proxy_factory(tmp_path)
    out = _proxy_backend(tmp_path, docker, factory).run(_req(tmp_path))
    # _proxy_ok writes a graded stream but drives no request to the (dead) upstream, so D6 row 7
    # maps it to no_route; this test is about the mounted secret + teardown, which hold regardless.
    # (The forwarding happy path is test_proxy_backend.py's forward-through-the-upstream test.)
    assert out.status == ("infra_fail", "proxy") and out.d6 is not None
    assert out.d6.proxy["proxy_reason"] == "no_route"
    argv, env, _ = docker.run_call()
    # the run TOKEN is mounted (tsb-run-…), never the real key; env points the agent at the proxy
    assert docker.secret_seen is not None and docker.secret_seen[0].startswith("tsb-run-")
    assert docker.secret_seen[0] != PROXY_KEY and PROXY_KEY not in docker.secret_seen[0]
    names = [argv[i + 1] for i, a in enumerate(argv) if a == "-e"]
    assert env[bk.CREDENTIAL_ENV] == "proxy" and "TSB_CREDENTIAL" in names
    assert env[bk.PROXY_URL_ENV].startswith("http://host.docker.internal:")
    assert env["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] == "0"
    # the real key is in no docker call surface at all
    for call_argv, call_env, _t in docker.calls:
        assert not any(PROXY_KEY in a for a in call_argv)
        assert not any(PROXY_KEY in v for v in call_env.values())
    # the run opened and closed; nothing retired on a clean run
    run = budget.view().runs[out.proxy.run_id]  # type: ignore[union-attr]
    assert run.closed and budget.view().retired == frozenset()
    assert out.proxy is not None


def test_proxy_credential_without_a_factory_is_refused(tmp_path: Path) -> None:
    with pytest.raises(bk.BackendError, match="ProxyFactory"):
        bk.DockerBackend(tmp_path, tmp_path, credential="proxy")


def test_run_refuses_a_none_credential(tmp_path: Path) -> None:
    backend = bk.DockerBackend(tmp_path, tmp_path, credential=None)
    with pytest.raises(bk.BackendError, match="credential"):
        backend.run(_req(tmp_path))


def test_proxy_planted_key_quarantines_then_stops_then_closes(
    tmp_path: Path, ok_host: None
) -> None:
    docker = FakeDocker(container=_plant_key)
    factory, budget, _ = _proxy_factory(tmp_path)
    req = _req(tmp_path)
    out = _proxy_backend(tmp_path, docker, factory).run(req)
    assert out.status == ("infra_fail", "leak")
    run_id = out.proxy.run_id  # type: ignore[union-attr]
    # the leak stop carries the fingerprint and the run is closed AFTER it (run_close is last)
    assert _stops(out)["key_leak"] == bd.fingerprint(budget.view().salt, PROXY_KEY)
    state = budget.view()
    assert "key_leak" in state.runs[run_id].stops and state.runs[run_id].closed
    assert bd.fingerprint(budget.view().salt, PROXY_KEY) in state.retired  # retires
    # the outputs were quarantined: the planted file is gone, a marker remains
    assert not (req.run_dir / "leak.txt").exists()
    assert (req.run_dir / lk.QUARANTINE_MARKER).exists()


def test_proxy_other_leak_does_not_retire(tmp_path: Path, ok_host: None) -> None:
    docker = FakeDocker(container=_plant_oat)
    factory, budget, _ = _proxy_factory(tmp_path)
    out = _proxy_backend(tmp_path, docker, factory).run(_req(tmp_path))
    assert out.status == ("infra_fail", "leak")
    assert _stops(out)["other_leak"] is None  # no fingerprint
    assert budget.view().retired == frozenset()  # other_leak does not retire


@pytest.mark.skipif(os.name == "nt", reason="chmod(0) does not deny owner read on Windows")
def test_proxy_unscanned_retires(
    tmp_path: Path, ok_host: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_chmod = lk.os.chmod
    # the scan's chmod-to-0700 retry cannot help (no-op); a real chmod(0) still seals the file
    monkeypatch.setattr(
        lk.os, "chmod", lambda p, m, *a, **k: None if m == 0o700 else real_chmod(p, m, *a, **k)
    )

    def plant_unreadable(out: Path, env: Mapping[str, str]) -> None:
        _proxy_ok(out, env)
        bad = out / "sealed.txt"
        bad.write_text("x", encoding="utf-8")
        bad.chmod(0)

    docker = FakeDocker(container=plant_unreadable)
    factory, budget, _ = _proxy_factory(tmp_path)
    try:
        out = _proxy_backend(tmp_path, docker, factory).run(_req(tmp_path))
    finally:
        pass
    assert out.status == ("infra_fail", "leak")
    assert _stops(out)["unscanned"] == bd.fingerprint(budget.view().salt, PROXY_KEY)
    assert bd.fingerprint(budget.view().salt, PROXY_KEY) in budget.view().retired


def test_proxy_run_token_in_output_is_not_a_leak(tmp_path: Path, ok_host: None) -> None:
    docker = FakeDocker(container=_plant_run_token)
    factory, budget, _ = _proxy_factory(tmp_path)
    out = _proxy_backend(tmp_path, docker, factory).run(_req(tmp_path))
    # the run token in the output is NOT a leak: nothing retired, and the status is not a leak
    # (no_route here because this fixture forwards nothing to the dead upstream).
    assert out.status != ("infra_fail", "leak")
    assert budget.view().retired == frozenset()


def test_proxy_internal_listener_failure_tears_down_without_handover(
    tmp_path: Path, ok_host: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(px.Proxy, "start", lambda self: (_ for _ in ()).throw(px.StartFailed()))
    docker = FakeDocker(container=_container_success)
    factory, budget, _ = _proxy_factory(tmp_path)
    out = _proxy_backend(tmp_path, docker, factory).run(_req(tmp_path))  # no HandOver
    assert out.status[0] == "infra_fail"
    assert "internal" in _stops(out)  # the backend recorded the internal stop
    assert budget.view().runs[out.proxy.run_id].closed  # type: ignore[union-attr]
    assert not any(c[0][1] == "run" and "--rm" not in c[0] for c in docker.calls)  # no container


def test_proxy_journal_failure_at_close_run_hands_over(
    tmp_path: Path, ok_host: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker = FakeDocker(container=_container_success)
    factory, budget, _ = _proxy_factory(tmp_path)

    def boom(*a: Any, **k: Any) -> None:
        raise bl.JournalFailed("sync failed")

    monkeypatch.setattr(bk, "close_run", boom)
    req = _req(tmp_path)
    with pytest.raises(HandOver):
        _proxy_backend(tmp_path, docker, factory).run(req)
    # the run was left OPEN for recovery: no run_close, no end
    run_id = next(iter(budget.view().runs))
    assert not budget.view().runs[run_id].closed


def test_proxy_quarantine_failure_after_scan_hands_over_leaving_evidence(
    tmp_path: Path, ok_host: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker = FakeDocker(container=_plant_key)
    factory, budget, _ = _proxy_factory(tmp_path)

    def boom(*a: Any, **k: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(bk, "quarantine", boom)
    req = _req(tmp_path)
    with pytest.raises(HandOver):
        _proxy_backend(tmp_path, docker, factory).run(req)
    run_id = next(iter(budget.view().runs))
    state = budget.view()
    # the stop was synced BEFORE the quarantine was attempted; the run is NOT closed; the leaked
    # file is still there for recovery (quarantine never deletes before its stop is synced)
    assert "key_leak" in state.runs[run_id].stops and not state.runs[run_id].closed
    assert (req.run_dir / "leak.txt").exists()


def test_proxy_unconfirmable_removal_hands_over(
    tmp_path: Path, ok_host: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker = FakeDocker(container=_proxy_ok)
    factory, budget, _ = _proxy_factory(tmp_path)
    backend = _proxy_backend(tmp_path, docker, factory)

    def boom(req: bk.RunRequest, name: str) -> None:
        raise bk.BackendError("container removal could not be confirmed")

    monkeypatch.setattr(backend, "_remove_container_confirmed", boom)
    with pytest.raises(HandOver):
        backend.run(_req(tmp_path))
    run_id = next(iter(budget.view().runs))
    assert not budget.view().runs[run_id].closed


def test_proxy_journal_failed_during_run_hands_over(
    tmp_path: Path, ok_host: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker = FakeDocker(container=_container_success)
    factory, budget, _ = _proxy_factory(tmp_path)
    real_open = factory.open

    def open_then_fail(req: pf.OpenReq) -> pf.ProxySession:
        session = real_open(req)
        session.failed.set()  # the gate's journal-failure event, as if a forward's sync failed
        return session

    monkeypatch.setattr(factory, "open", open_then_fail)
    with pytest.raises(HandOver):
        _proxy_backend(tmp_path, docker, factory).run(_req(tmp_path))
    run_id = next(iter(budget.view().runs))
    assert not budget.view().runs[run_id].closed  # nothing written after the failure


def test_proxy_watcher_kills_the_container_on_journal_failure(
    tmp_path: Path, ok_host: None
) -> None:
    import threading

    docker = FakeDocker(container=_container_success)
    factory, budget, _ = _proxy_factory(tmp_path)
    backend = _proxy_backend(tmp_path, docker, factory)
    run_dir = tmp_path / "runs" / "a1"
    run_dir.mkdir(parents=True)
    session = factory.open(
        pf.OpenReq(key_id="k", attempt=1, run_dir=run_dir, rehearsal_id=REHEARSAL)
    )
    try:
        session.failed.set()
        stop_watch = threading.Event()
        watcher = threading.Thread(
            target=backend._kill_on_failure, args=(session, "tsb-x", stop_watch)
        )
        watcher.start()
        watcher.join(2.0)
        stop_watch.set()
        assert ["docker", "kill", "tsb-x"] in [c[0] for c in docker.calls]
    finally:
        session.revoke()
        try:
            session.close(drain=0.0)
        except HandOver:
            pass


def test_proxy_refuses_non_default_network(tmp_path: Path, ok_host: None) -> None:
    docker = FakeDocker(container=_container_success)
    factory, _, _ = _proxy_factory(tmp_path)
    backend = _proxy_backend(tmp_path, docker, factory, networks={"baseline": "egress"})
    with pytest.raises(bk.BackendError, match="network"):
        backend.run(_req(tmp_path))


def test_proxy_exception_right_after_open_still_tears_down(
    tmp_path: Path, ok_host: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # review-focus #5: an exception the instant the container step begins still runs full teardown
    docker = FakeDocker(container=_container_success)
    factory, budget, _ = _proxy_factory(tmp_path)
    backend = _proxy_backend(tmp_path, docker, factory)

    def boom(*a: Any, **k: Any) -> list[str]:
        raise RuntimeError("mount refused")

    monkeypatch.setattr(backend, "run_argv", boom)
    out = backend.run(_req(tmp_path))  # no HandOver: this is infra_fail/docker, torn down normally
    assert out.status == ("infra_fail", "docker")
    assert out.proxy is not None and budget.view().runs[out.proxy.run_id].closed


# --- FakeBackend dry-run ProxyReport (Task 7, D10 slice) -----------------------------------


def _fake_proxy(scenario: str) -> bk.FakeBackend:
    return bk.FakeBackend(scenario=lambda _req: scenario, environ=_env_base(), proxy=True)


def test_fake_backend_dry_run_yields_a_proxy_report(tmp_path: Path) -> None:
    out = _fake_proxy("success").run(_req(tmp_path))
    assert out.status == ("ok", "success")
    assert out.proxy is not None
    report = out.proxy
    assert report.run_id.startswith("dry-")  # synthetic: no real journal run id
    assert report.known > 0 and report.estimated == 0  # the fake stream's cost, in micro-USD
    assert report.requests == 1 and report.successes == 1 and report.refusals == {}
    assert not report.cap_hit and report.cut_off is None and report.stops == ()


def test_fake_backend_without_proxy_has_no_report(tmp_path: Path) -> None:
    assert _fake("success").run(_req(tmp_path)).proxy is None


@pytest.mark.parametrize(
    ("scenario", "cap_hit", "cut_off"),
    [("cap_hit", True, None), ("cut_off", False, "scope")],
)
def test_fake_backend_cap_hit_and_cut_off_report_shape(
    tmp_path: Path, scenario: str, cap_hit: bool, cut_off: str | None
) -> None:
    out = _fake_proxy(scenario).run(_req(tmp_path))
    assert out.proxy is not None
    assert out.proxy.cap_hit is cap_hit and out.proxy.cut_off == cut_off


def test_fake_backend_dry_run_touches_no_real_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # a dry run reads no real budget journal: point the state root at an empty dir and assert it
    # stays empty (the report is built from the fake stream only)
    root = tmp_path / "state-root"
    root.mkdir()
    monkeypatch.setenv("TOKEN_SPAREN_BENCH_STATE", str(root))
    out = _fake_proxy("success").run(_req(tmp_path, tag="state"))
    assert out.proxy is not None
    assert list(root.iterdir()) == []


# --- collect_outcome applies d6 for a proxy run (run-path, D6) -------------------------------
def test_collect_outcome_proxy_cap_hit_is_budget_with_d6(tmp_path: Path) -> None:
    req = _req(tmp_path)
    req.run_dir.mkdir(parents=True, exist_ok=True)
    _write_container_outputs(
        req.run_dir, agent_exit=0, timed_out=False, stream=[STREAM[0], STREAM[2]], ts=False
    )
    report = _proxy_report(cap_hit=True, requests=1, successes=1, known=5550)
    out = bk.collect_outcome(
        req, started=0.0, wall_s=1.0, docker_exit=0, backstop_killed=False, oom_killed=False,
        token="", proxy=report, prescanned=True, leaked=False,
    )  # fmt: skip
    assert out.status == ("agent_fail", "budget")  # D6 row 5: graded + cap_hit
    assert out.d6 is not None and out.d6.proxy["cap_hit"] is True


def test_collect_outcome_proxy_leak_records_d6(tmp_path: Path) -> None:
    req = _req(tmp_path)
    req.run_dir.mkdir(parents=True, exist_ok=True)
    stops = (bk.StopReason("key_leak", fingerprint="abcd1234ef567890"),)
    out = bk.collect_outcome(
        req, started=0.0, wall_s=1.0, docker_exit=0, backstop_killed=False, oom_killed=False,
        token="", proxy=_proxy_report(known=0), stops=stops, prescanned=True, leaked=True,
    )  # fmt: skip
    assert out.status == ("infra_fail", "leak")  # D6 row 1: a leak keeps S0
    assert out.d6 is not None and out.d6.status == ("infra_fail", "leak")
    # end.proxy copies the full stop list (proxy + leak), so a normal leak is no journal mismatch
    assert out.d6.proxy["stops"] == ["key_leak"]


def test_collect_outcome_non_proxy_has_no_d6(tmp_path: Path) -> None:
    req = _req(tmp_path)
    req.run_dir.mkdir(parents=True, exist_ok=True)
    _write_container_outputs(
        req.run_dir, agent_exit=0, timed_out=False, stream=[STREAM[0], STREAM[2]], ts=False
    )
    out = bk.collect_outcome(
        req, started=0.0, wall_s=1.0, docker_exit=0, backstop_killed=False, oom_killed=False,
        token="",
    )  # fmt: skip
    assert out.d6 is None and out.status[0] == "ok"
