"""Execution backends of the E4 benchmark (M5 Task 6): one (arm, seed, task) run per call.

`DockerBackend` runs ``claude -p … --output-format stream-json`` inside the task's arm64
SWE-bench image, one container at a time (4 GB / 4 CPU / 4096 pids caps on the 8 GB Docker VM):

* mounts: the toolchain ``/opt/bench`` (read-only), the stage's frozen plugin
  ``/opt/plugin/token-sparen`` (read-only, `bench.freeze.verify` re-checked before every run),
  the arm's config template ``/opt/template`` (read-only), the stream's carried state
  ``/state-in`` (read-only), `entry.sh` and `patch.py` (read-only) and the run directory
  ``/run-out`` (the only writable mount); ``--cap-drop ALL`` plus `CAP_ADD`,
  ``no-new-privileges`` and a per-arm ``--network`` (default ``bridge``);
* environment: built from an explicit base (`fixed_env`, the arm's allow-listed ``env`` and the
  ``TSB_*`` run inputs), never from ``os.environ``; every variable is passed by name only
  (``-e NAME``), the values live in the docker client's own explicit environment;
* the OAuth token is never an environment variable of the container: it is a 0400 file in a
  per-run host temp dir (outside the run dir, removed after the run) mounted read-only at
  `SECRET_MOUNT`; `entry.sh` sets it only in the agent command's environment, so it is in no
  argv, no ``docker inspect`` output and not in PID 1's environment (same-uid processes in the
  container can still read the agent's environment: the dedicated revocable token is the
  mitigation, the subprocess scrub is not a barrier);
* ``credential="api-key"`` (the standalone pilot, never E4) mounts ``ANTHROPIC_API_KEY`` from the
  caller's private mapping the same way and passes ``TSB_CREDENTIAL`` so `entry.sh` sets that
  variable, and no other credential, on the agent command;
* `entry.sh` builds a container-local ``HOME=/home/bench`` from template + state, runs the
  agent under coreutils ``timeout --signal=TERM --kill-after=30 <timeout_s>`` (ruling M5-N1:
  the agent timeout is enforced inside the container), then always extracts the patch and copies
  state paths, liveness paths and transcripts to ``/run-out/state-out/`` and writes
  ``/run-out/exit.json``. A timed-out run keeps its patch and state (``agent_fail/timeout``).
* the host only backs this up: ``docker kill <name>`` at ``timeout_s + 120`` s, which is
  ``infra_fail/docker`` with no patch and nothing promoted. Before a run, every container
  labelled with the run's key and the container of this attempt's name are removed (orphans of
  a crashed scheduler); `reap` removes every container of a campaign. OOM is read from
  ``docker inspect``.

`FakeBackend` keeps the same contract with no Docker and no ``claude``: it runs the fake agent
(`bench/fixtures/fake/agent.py`) on the fake task repository with an isolated ``HOME`` and does
`entry.sh`'s bookkeeping in Python. `collect_outcome` is shared: leak scan first (a hit
quarantines the run), then `audit_run_dir` (``/run-out`` is agent-writable: any link, special
file or oversized output makes the run ``infra_fail/load`` and nothing is read; reads use
``O_NOFOLLOW`` and per-file caps), then stream metrics, load verification, liveness and
`classify`. Known limit (disclosed): the agent can rewrite its own ``stream.jsonl``.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal, Protocol

from bench.arms import Arm, StateError, _copy_tree, _lstat_chain
from bench.budget_log import JournalError
from bench.classify import FROZEN_MOUNT, RunStatus, classify, verify_load
from bench.freeze import FrozenPlugin, verify
from bench.isolation import isolated_env, make_isolated_dirs
from bench.leak import (
    API_KEY_ENV,
    TOKEN_ENV,
    leak_stop,
    quarantine,
    scan_for_key,
    scan_for_token,
    token_from_env,
)
from bench.liveness import LIVENESS_PATHS, is_live
from bench.outcomes import D6End, d6_outcome
from bench.patch import PATCH_FILE, PatchError, extract_patch, git_runner, write_patch_file
from bench.proxy import ProxyReport
from bench.proxy_factory import (
    OpenReq,
    ProxyFactory,
    ProxySession,
    close_run,
    write_run_stop,
)
from bench.proxy_gate import HandOver
from bench.streamjson import RunMetrics, parse_stream, run_cost, with_overhead
from bench.tasks import BENCH_DIR, FAKE_BASE_COMMIT, FAKE_DIR, Task, make_fake_repo

PROMPT_FILE = BENCH_DIR / "prompt.md"
ENTRY_SCRIPT = BENCH_DIR / "container" / "entry.sh"
PATCH_SCRIPT = BENCH_DIR / "patch.py"
BACKSTOP_S = 120  # host `docker kill` after timeout_s + this (ruling M5-N1)
PIDS_LIMIT = 4096
PLATFORM = "linux/arm64"
CONTAINER_HOME = "/home/bench"
CONTAINER_MCP = CONTAINER_HOME + "/mcp.json"
ENTRY_MOUNT = "/opt/tsb/entry.sh"
PATCH_MOUNT = "/opt/tsb/patch.py"
TRANSCRIPTS = ".claude/projects"
DISK_PROBE_IMAGE = "busybox:1.36.1"
DOCKER_TIMEOUT_S = 300.0
PULL_TIMEOUT_S = 3600.0
PATCH_TIMEOUT_S = 60  # in-container limit of the patch extraction (fits inside the backstop)
SECRET_MOUNT = "/run/tsb-secret"  # read-only dir holding the 0400 token file `token`
DEFAULT_NETWORK = "bridge"  # per-arm override (egress allow-lists, Task 13)
# root in the container keeps only what copying a host-owned template into a root-owned HOME
# and ordinary package installs need (calibrated in Task 13)
CAP_ADD = ("CHOWN", "DAC_OVERRIDE", "FOWNER", "SETUID", "SETGID")
RUN_OUT_MAX_BYTES = 4 * 1024**3
OUTPUT_CAPS: dict[str, int] = {
    "stream.jsonl": 512 * 1024**2,
    PATCH_FILE: 64 * 1024**2,
    "exit.json": 64 * 1024,
}
# kill-after 30 s + patch time limit (+ its 5 s kill-after) + copy-out must fit in the backstop
assert BACKSTOP_S > 30 + PATCH_TIMEOUT_S + 5 + 10
# the docker client's own environment: these keys of the host environment, nothing else
CLIENT_ENV_KEYS = (
    "PATH",
    "HOME",
    "SYSTEMROOT",
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_CONFIG",
    "DOCKER_CERT_PATH",
    "DOCKER_TLS_VERIFY",
)
# what the fake agent process may inherit from the host (it needs nothing else)
_FAKE_BASE_KEYS = ("PATH", "SYSTEMROOT")

Credential = Literal["proxy", "api-key"] | None
CREDENTIAL_ENV = "TSB_CREDENTIAL"  # passed to the container for "proxy" and "api-key"
PROXY_URL_ENV = "TSB_PROXY_URL"  # loopback proxy URL (E4); entry.sh sets ANTHROPIC_BASE_URL from it
# On Linux the scrub needs bubblewrap, which cannot run under the container's restrictions.
# Owner decision 2026-11-30: off for the API-key pilot; the E4 proxy only ever exposes the
# revocable per-run token to the container, so the scrub buys nothing there either.
API_KEY_ENV_OVERRIDES = {"CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "0"}
HANDOVER_EXIT = 13  # a hand-over behaves as a crash (spec D1); the CLI maps `HandOver` to this

Runner = Callable[[list[str], Mapping[str, str], float | None], "subprocess.CompletedProcess[str]"]


class BackendError(RuntimeError):
    """The backend refused or could not start a run (nothing ran)."""


@dataclass(frozen=True)
class RunRequest:
    task: Task
    arm: Arm
    seed: int
    stage: str
    model: str
    effort: str
    max_turns: int
    timeout_s: int
    state_in: Path
    run_dir: Path
    frozen: FrozenPlugin | None
    attempt: int
    campaign: str = "dry"  # container label and key (Task 7 `RunKey.campaign`)
    problem_statement: str = ""  # appended to `bench/prompt.md`
    max_budget_usd: float | None = None  # `--max-budget-usd` (the pilot only)
    rehearsal_id: str = ""  # per-arm rehearsal id for a proxy run (filled by the scheduler); "" dry

    @property
    def key_id(self) -> str:
        """Same as Task 7's ``RunKey.id``: campaign/stage/arm/seed/instance_id."""
        parts = (self.campaign, self.stage, self.arm.name, str(self.seed), self.task.instance_id)
        return "/".join(parts)


@dataclass(frozen=True)
class StopReason:
    """A campaign stop found during a run (D6). ``reason`` is one of ``budget.STOP_REASONS``;
    ``fingerprint`` is set only for the retiring reasons (``key_leak``/``unscanned``)."""

    reason: str
    fingerprint: str | None = None


@dataclass(frozen=True)
class RunOutcome:
    status: RunStatus
    metrics: RunMetrics | None
    patch: str
    state_out: Path | None  # set only for a graded outcome (ok / agent_fail): promotable
    wall_s: float
    problems: list[str] = field(default_factory=list)
    # E4 proxy (D6): the in-memory report of the run's proxy, and every stop in journal order
    # (the proxy's first, then the leak scan's, which the backend appends). None for non-proxy runs.
    proxy: ProxyReport | None = None
    stops: tuple[StopReason, ...] = ()
    # the D6 mapping for a proxy run (status/run_cost/cost_source/proxy dict); None for non-proxy.
    d6: D6End | None = None


class Backend(Protocol):
    def run(self, req: RunRequest) -> RunOutcome: ...

    def reap(self, campaign: str) -> int: ...


class ImageBackend(Backend, Protocol):
    def ensure_image(self, image: str) -> None: ...

    def remove_image(self, image: str) -> None: ...

    def free_disk_gb(self) -> float: ...


def container_name(key_id: str, attempt: int) -> str:
    return "tsb-" + hashlib.sha256(key_id.encode("utf-8")).hexdigest()[:12] + f"-a{attempt}"


def docker_client_env() -> dict[str, str]:
    """The explicit docker-client environment: the `CLIENT_ENV_KEYS` subset of the process
    environment (``PATH`` so the CLI resolves, ``DOCKER_HOST``/``DOCKER_CONTEXT``/… so it reaches
    the right daemon) and **nothing else**, so an exported credential never enters a docker
    subprocess. Used by the host probe and by crash recovery (which has no `DockerBackend`)."""
    return {k: os.environ[k] for k in CLIENT_ENV_KEYS if k in os.environ}


def _host_probe(runner: Runner, *args: str) -> str:
    proc = runner(["docker", *args], docker_client_env(), DOCKER_TIMEOUT_S)
    if proc.returncode != 0:
        raise BackendError(f"docker {args[0]} failed ({proc.returncode})")
    return proc.stdout.strip()


def host_check(runner: Runner) -> None:
    """Refuse every host but macOS running Docker Desktop over a unix socket (spec D1). The proxy
    binds ``127.0.0.1`` and the containers reach it at ``host.docker.internal``; only this topology
    is validated. Called by ``run`` and by ``recover_open_run`` before either writes anything."""
    if platform.system() != "Darwin":
        raise BackendError("the E4 proxy runs on macOS only")
    docker_host = os.environ.get("DOCKER_HOST", "")
    if docker_host and not docker_host.startswith("unix://"):
        raise BackendError("DOCKER_HOST must be unset or a unix:// socket for the E4 proxy")
    endpoint = _host_probe(runner, "context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
    if not endpoint.startswith("unix://"):
        raise BackendError(f"the active Docker context must use a unix:// socket, not {endpoint!r}")
    os_name = _host_probe(runner, "info", "--format", "{{.OperatingSystem}}")
    if os_name != "Docker Desktop":
        raise BackendError(f"the Docker daemon must be Docker Desktop, not {os_name!r}")


def refuse_networks_override(networks: Mapping[str, str]) -> None:
    """Proxy mode forbids per-arm docker network overrides (spec D1): every arm must use the
    default bridge so ``host.docker.internal`` resolves to the host listener."""
    if networks:
        raise BackendError(f"proxy mode forbids per-arm network overrides: {sorted(networks)}")


def fixed_env(max_turns: int) -> dict[str, str]:
    """The run variables fixed for every arm (Global Constraints)."""
    return {
        "CLAUDE_CODE_MAX_TURNS": str(max_turns),
        "DISABLE_AUTOUPDATER": "1",
        "IS_SANDBOX": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1",
        "DO_NOT_TRACK": "1",
    }


def prompt_text(problem_statement: str) -> str:
    head = PROMPT_FILE.read_text(encoding="utf-8").rstrip("\n")
    return head + "\n\n" + problem_statement.strip() + "\n"


def build_claude_argv(req: RunRequest, *, mcp_path: str) -> list[str]:
    """The agent command: ``claude`` (or the arm's wrapper prefix) with the pinned flags."""
    arm = req.arm
    prefix = list(arm.wrapper) if arm.kind == "wrapper" else ["claude"]
    argv = [
        *prefix,
        "-p",
        prompt_text(req.problem_statement),
        "--model",
        req.model,
        "--effort",
        req.effort,
        "--max-turns",
        str(req.max_turns),
        "--output-format",
        "stream-json",
        "--verbose",
        "--include-hook-events",
        "--permission-mode",
        "bypassPermissions",
        "--setting-sources",
        "user",
        "--strict-mcp-config",
        "--mcp-config",
        mcp_path,
    ]
    if arm.uses_frozen_plugin:
        argv += ["--plugin-dir", FROZEN_MOUNT]
    if arm.append_system_prompt is not None:
        argv += ["--append-system-prompt", arm.append_system_prompt]
    if req.max_budget_usd is not None:
        argv += ["--max-budget-usd", f"{req.max_budget_usd:.2f}"]
    return argv


def state_paths_out(arm: Arm) -> tuple[str, ...]:
    """HOME-relative paths copied out of every run: the arm's state, every liveness path and
    the transcripts (side-call overhead). Only ``arm.state_paths`` are ever promoted."""
    paths = [*arm.state_paths]
    for rels in LIVENESS_PATHS.values():
        paths += rels
    paths.append(TRANSCRIPTS)
    return tuple(dict.fromkeys(paths))


def container_env(req: RunRequest) -> dict[str, str]:
    """Every variable the container gets (passed by name; values only in the client env).
    Never the OAuth token: it reaches the container only as a read-only file (`SECRET_MOUNT`),
    so it is in no container config (``docker inspect``) and in no PID 1 environment."""
    arm = req.arm
    env = fixed_env(req.max_turns)
    env.update(arm.env)
    env.update(
        {
            "TSB_TIMEOUT_S": str(req.timeout_s),
            "TSB_BASE_COMMIT": req.task.base_commit,
            "TSB_PATCH_EXCLUDES": "\n".join(arm.patch_excludes),
            "TSB_STATE_PATHS": "\n".join(state_paths_out(arm)),
            "TSB_PATCH_TIMEOUT_S": str(PATCH_TIMEOUT_S),
        }
    )
    clash = set(env) & set(CLIENT_ENV_KEYS)
    if clash:  # pragma: no cover - arms.py refuses these keys already
        raise BackendError(f"container variables clash with the client env: {sorted(clash)}")
    return env


def release_image(backend: ImageBackend, image: str, *, keep: frozenset[str]) -> bool:
    """After a task's block (all arms and seeds, graded): remove its image unless a later
    stage needs it (ruling M5-N2). True when removed."""
    if image in keep:
        return False
    backend.remove_image(image)
    return True


def _prepare_run_dir(run_dir: Path) -> None:
    if run_dir.exists() and any(run_dir.iterdir()):
        raise BackendError(f"run directory is not empty: {run_dir}")
    run_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == "posix":
        os.chmod(run_dir, 0o700)


def _missing_plugin(req: RunRequest) -> RunOutcome | None:
    """Pre-run check of a frozen-plugin arm (no quota spent on a run that cannot be valid);
    a changed frozen copy raises `bench.freeze.FrozenPluginChanged` (scheduler: stop)."""
    if not req.arm.uses_frozen_plugin:
        return None
    if req.frozen is None:
        problem = "frozen-plugin arm without a frozen plugin"
        return RunOutcome(("infra_fail", "load"), None, "", None, 0.0, [problem])
    verify(req.frozen)
    return None


class _UnsafeOutput(Exception):
    """A run output is a link, a special file or over its size cap: nothing is read."""


def audit_run_dir(run_dir: Path) -> list[str]:
    """Problems that forbid reading ``run_dir`` on the host (fix round 1, I1): any entry under
    it (``lstat``, never followed) that is not a regular file or a directory, the directory
    itself being a link, or more than `RUN_OUT_MAX_BYTES` in total. The agent can write
    ``/run-out`` (it can also rewrite its own ``stream.jsonl``: a disclosed limit)."""
    try:
        if not stat.S_ISDIR(run_dir.lstat().st_mode):
            return ["run directory is not a plain directory"]
    except OSError as exc:
        return [f"run directory unreadable: {exc.__class__.__name__}"]
    problems: list[str] = []
    total = 0
    stack = [run_dir]
    while stack:
        here = stack.pop()
        try:
            entries = list(os.scandir(here))
        except OSError:
            problems.append(f"unlistable output dir: {here.relative_to(run_dir).as_posix()}")
            continue
        for entry in entries:
            rel = Path(entry.path).relative_to(run_dir).as_posix()
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                problems.append(f"unreadable output: {rel}")
                continue
            if stat.S_ISDIR(st.st_mode):
                stack.append(Path(entry.path))
            elif stat.S_ISREG(st.st_mode):
                total += st.st_size
            else:
                problems.append(f"output is a link or special file: {rel}")
    if total > RUN_OUT_MAX_BYTES:
        problems.append(f"run outputs exceed {RUN_OUT_MAX_BYTES} bytes")
    return sorted(problems)


def _read_capped(run_dir: Path, name: str) -> bytes | None:
    """A top-level output of ``run_dir`` (None when absent); `_UnsafeOutput` when it is not a
    regular file or is over its cap. Opened with ``O_NOFOLLOW`` where the OS has it."""
    path = run_dir / name
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _UnsafeOutput(f"{name} cannot be opened safely") from exc
    with os.fdopen(fd, "rb") as fh:
        st = os.fstat(fh.fileno())
        cap = OUTPUT_CAPS[name]
        if not stat.S_ISREG(st.st_mode) or st.st_size > cap:
            raise _UnsafeOutput(f"{name} is not a regular file of at most {cap} bytes")
        return fh.read(cap + 1)[:cap]


def _json_object(data: bytes | None) -> dict[str, Any] | None:
    if data is None:
        return None
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def collect_outcome(
    req: RunRequest,
    *,
    started: float,
    wall_s: float,
    docker_exit: int,
    backstop_killed: bool,
    oom_killed: bool,
    token: str,
    problems: list[str] | None = None,
    proxy: ProxyReport | None = None,
    stops: tuple[StopReason, ...] = (),
    prescanned: bool = False,
    leaked: bool = False,
) -> RunOutcome:
    """Turn a finished run directory into a `RunOutcome` (shared by both backends): leak scan
    first (a hit quarantines), then `audit_run_dir` (an unsafe output: ``infra_fail/load``,
    nothing read), then the capped reads, metrics, load checks, liveness and `classify`.

    The E4 proxy path passes ``prescanned`` (the teardown already scanned the **real key** and
    quarantined) with ``proxy``/``stops`` and a ``leaked`` flag, so no second scan runs here."""
    run_dir, arm = req.run_dir, req.arm
    notes = list(problems or [])

    def _outcome(
        s0: RunStatus,
        m: RunMetrics | None,
        patch: str,
        state_out_dir: Path | None,
        *,
        leaked_flag: bool = False,
        unsafe_flag: bool = False,
        bad_bookkeeping: bool = False,
        live: bool = False,
    ) -> RunOutcome:
        """Build the `RunOutcome`. For a proxy run, apply the D6 mapping (`d6_outcome`) here where
        every input is in scope; the D6 status becomes the run's final status (so promotion follows
        it). A non-proxy run keeps ``s0`` and carries no `D6End`."""
        if proxy is None:
            final, d6end = s0, None
        else:
            d6end = d6_outcome(
                s0,
                proxy,
                client_cost=run_cost(m) if m is not None else None,
                leaked=leaked_flag,
                backstop=backstop_killed,
                unsafe=unsafe_flag,
                bad_bookkeeping=bad_bookkeeping,
                live=live,
                all_stops=tuple(s.reason for s in stops),  # proxy + leak, so end.proxy copies it
            )
            final = d6end.status
        out_state = state_out_dir if final[0] in ("ok", "agent_fail") else None
        return RunOutcome(final, m, patch, out_state, wall_s, notes, proxy, stops, d6end)

    if prescanned:
        if leaked:
            notes.append("key or other credential found in the run outputs: run quarantined")
            return _outcome(("infra_fail", "leak"), None, "", None, leaked_flag=True)
    else:
        hits = scan_for_token([run_dir], token)
        if hits:
            quarantine(run_dir, hits, token)
            notes.append("OAuth token found in the run outputs: run quarantined")
            return _outcome(("infra_fail", "leak"), None, "", None, leaked_flag=True)
    if backstop_killed:
        notes.append(f"host backstop kill at timeout_s + {BACKSTOP_S} s")
    unsafe = audit_run_dir(run_dir)
    try:
        if unsafe:
            raise _UnsafeOutput("; ".join(unsafe))
        stream_data = _read_capped(run_dir, "stream.jsonl")
        exit_doc = _json_object(_read_capped(run_dir, "exit.json"))
        patch_data = _read_capped(run_dir, PATCH_FILE)
    except _UnsafeOutput as exc:
        bad: RunStatus = ("infra_fail", "docker" if backstop_killed or oom_killed else "load")
        notes.append(f"unsafe run outputs, nothing read: {exc}")
        return _outcome(bad, None, "", None, unsafe_flag=True)
    m: RunMetrics | None = None
    if stream_data is not None:
        # not splitlines(): JSON strings may hold raw U+0085, U+2028 and U+2029
        lines = stream_data.decode("utf-8", "replace").split("\n")
        m = parse_stream(lines, observed_at=started)
    state_dir = run_dir / "state-out"
    finished = exit_doc is not None and state_dir.is_dir()
    if m is not None and finished and (state_dir / ".claude").is_dir():
        m = with_overhead(m, state_dir / ".claude", started)
    frozen_hash = req.frozen.plugin_hash if req.frozen is not None else None
    load_problems = verify_load(m, arm, frozen_hash) if m is not None else []
    live = m is not None and finished and is_live(m, arm, state_dir)
    timed_out = bool(exit_doc and exit_doc.get("timed_out") is True)
    status = classify(
        m,
        exit_code=docker_exit,
        killed_for_timeout=timed_out,
        backstop_killed=backstop_killed,
        disk_low=False,
        oom_killed=oom_killed,
        load_problems=load_problems,
        live=live,
        leak=False,
        wrapper=arm.kind == "wrapper",
    )
    notes += load_problems
    if oom_killed:
        notes.append("container OOM-killed")
    bad_bk = False
    if status != ("infra_fail", "docker"):
        if not finished:
            status = ("infra_fail", "unknown")
            notes.append("run did not finish its bookkeeping (no exit.json or state-out)")
            bad_bk = True
        elif exit_doc is not None and exit_doc.get("patch_exit") != 0:
            status = ("infra_fail", "unknown")
            notes.append("patch extraction failed or overran its time limit")
            bad_bk = True
    patch = ""
    if not backstop_killed and patch_data is not None:
        patch = patch_data.decode("utf-8", "surrogateescape")
    return _outcome(status, m, patch, state_dir, live=live, bad_bookkeeping=bad_bk)


# --- fake ----------------------------------------------------------------------------------


def _default_scenario(req: RunRequest) -> str:
    return os.environ.get("TSB_FAKE_SCENARIO", "success")


def fake_proxy_report(req: RunRequest, m: RunMetrics | None, scenario: str) -> ProxyReport:
    """A synthetic `ProxyReport` for a dry run (spec D10): one priced request whose ``known`` is the
    run's cost in micro-USD (``amount`` units), no refusals; the ``cap_hit``/``cut_off`` scenarios
    set only those fields. No real state is read — the numbers come from the fake stream."""
    cost = run_cost(m) if m is not None else None
    known = math.ceil(cost * 1_000_000) if cost else 0
    priced = m is not None and m.total_cost_usd is not None
    return ProxyReport(
        run_id="dry-" + hashlib.sha256(req.key_id.encode("utf-8")).hexdigest()[:28],
        known=known,
        estimated=0,
        cap_hit=scenario == "cap_hit",
        cut_off="scope" if scenario == "cut_off" else None,
        stops=(),
        requests=1 if priced else 0,
        successes=1 if priced else 0,
        last_failure=None,
        refusals={},
        probes=0,
        charges={"known": 1} if known else {},
        betas=frozenset(),
        betas_overflow=False,
        observed=None,
    )


def copy_state_out(home: Path, rels: tuple[str, ...], dest: Path) -> None:
    """`entry.sh`'s copy-out in Python: each path only when no link lies between ``home`` and
    it; links inside a copied tree are skipped, never followed."""
    dest.mkdir(parents=True, exist_ok=True)
    for rel in rels:
        try:
            src = _lstat_chain(home, rel)
        except StateError:
            continue
        if src is None:
            continue
        target = dest.joinpath(*rel.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        mode = src.lstat().st_mode
        if stat.S_ISDIR(mode):
            _copy_tree(src, target)
        elif stat.S_ISREG(mode):
            shutil.copy2(src, target, follow_symlinks=False)


class FakeBackend:
    """The backend contract with no Docker and no ``claude`` (CI and the dry run)."""

    def __init__(
        self,
        fixtures: Path = FAKE_DIR,
        *,
        scenario: Callable[[RunRequest], str] | None = None,
        environ: Mapping[str, str] | None = None,
        disk_gb: float = 1000.0,
        proxy: bool = False,
    ) -> None:
        self.fixtures = fixtures
        self._scenario = scenario or _default_scenario
        self._environ = dict(os.environ if environ is None else environ)
        self._disk_gb = disk_gb
        self._proxy = proxy  # D10 dry-run: attach a synthetic ProxyReport to each outcome
        self.last_argv: list[str] = []
        self.last_env_names: list[str] = []
        self.ensured: list[str] = []
        self.removed: list[str] = []

    def ensure_image(self, image: str) -> None:
        self.ensured.append(image)

    def remove_image(self, image: str) -> None:
        self.removed.append(image)

    def free_disk_gb(self) -> float:
        return self._disk_gb

    def reap(self, campaign: str) -> int:
        return 0

    def run(self, req: RunRequest) -> RunOutcome:
        refused = _missing_plugin(req)
        if refused is not None:
            return refused
        if req.task.base_commit != FAKE_BASE_COMMIT:
            raise BackendError(f"the fake backend runs fake tasks only, not {req.task.instance_id}")
        _prepare_run_dir(req.run_dir)
        scenario = self._scenario(req)
        token = token_from_env(self._environ)
        started = time.time()
        backstop, agent_exit = False, 0
        with tempfile.TemporaryDirectory(prefix="tsb-fake-", ignore_cleanup_errors=True) as tmp:
            testbed, home = Path(tmp) / "testbed", Path(tmp) / "home"
            make_fake_repo(testbed)
            iso = isolated_env(home)
            make_isolated_dirs(iso)
            if req.state_in.is_dir():
                _copy_tree(req.state_in, home)
            (home / "mcp.json").write_text('{"mcpServers": {}}\n', encoding="utf-8", newline="\n")
            argv = build_claude_argv(req, mcp_path=str(home / "mcp.json"))
            skip = len(req.arm.wrapper) if req.arm.kind == "wrapper" else 1
            agent = [sys.executable, "-I", str(self.fixtures / "agent.py"), *argv[skip:]]
            env = {k: self._environ[k] for k in _FAKE_BASE_KEYS if k in self._environ}
            env |= iso | fixed_env(req.max_turns) | dict(req.arm.env)
            env["TSB_FAKE_SCENARIO"] = scenario
            if token:
                env[TOKEN_ENV] = token  # as in the container; the fake agent leaks it on `leak`
            self.last_argv, self.last_env_names = agent, sorted(env)
            out_path, err_path = req.run_dir / "stream.jsonl", req.run_dir / "stderr.txt"
            with out_path.open("wb") as out, err_path.open("wb") as err:
                try:
                    proc = subprocess.run(  # noqa: S603
                        agent,
                        cwd=testbed,
                        env=env,
                        stdin=subprocess.DEVNULL,
                        stdout=out,
                        stderr=err,
                        timeout=req.timeout_s + BACKSTOP_S,
                        check=False,
                    )
                    agent_exit = proc.returncode
                except subprocess.TimeoutExpired:  # pragma: no cover - needs a hung fake agent
                    backstop = True
            if not backstop and scenario != "crash":
                self._bookkeeping(req, testbed, home, agent_exit)
        outcome = collect_outcome(
            req,
            started=started,
            wall_s=time.time() - started,
            docker_exit=0,
            backstop_killed=backstop,
            oom_killed=False,
            token=token,
        )
        if self._proxy:  # D10 dry-run slice: a synthetic report, built from the fake stream
            outcome = replace(outcome, proxy=fake_proxy_report(req, outcome.metrics, scenario))
        return outcome

    def _bookkeeping(self, req: RunRequest, testbed: Path, home: Path, agent_exit: int) -> None:
        """What `entry.sh` does after the agent: patch, state copy-out, then exit.json."""
        patch_exit = 0
        try:
            patch = extract_patch(
                str(testbed),
                req.task.base_commit,
                req.arm.patch_excludes,
                run=git_runner(self._environ),
            )
            write_patch_file(req.run_dir / PATCH_FILE, patch)
        except PatchError:  # pragma: no cover - git failure on the fake repo
            patch_exit = 1
        copy_state_out(home, state_paths_out(req.arm), req.run_dir / "state-out")
        doc = {"agent_exit": agent_exit, "timed_out": agent_exit == 124, "patch_exit": patch_exit}
        (req.run_dir / "exit.json").write_text(
            json.dumps(doc) + "\n", encoding="utf-8", newline="\n"
        )


# --- docker --------------------------------------------------------------------------------


def _subprocess_runner(
    argv: list[str], env: Mapping[str, str], timeout: float | None
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(  # noqa: S603
            argv,
            env=dict(env),
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:  # docker CLI missing: same as "command not found"
        return subprocess.CompletedProcess(argv, 127, "", str(exc))


def _volume(src: Path, dst: str, *, read_only: bool) -> list[str]:
    text = str(src)
    if os.name == "posix" and ":" in text:
        raise BackendError(f"mount source holds ':' and cannot be bind-mounted with -v: {text}")
    return ["-v", f"{text}:{dst}" + (":ro" if read_only else "")]


def _write_secret(root: Path | None, token: str) -> Path:
    """A fresh 0700 directory holding the token as a 0400 file ``token`` (mounted read-only at
    `SECRET_MOUNT`, removed by the caller after the run; never inside the run directory)."""
    directory = Path(tempfile.mkdtemp(prefix="tsb-secret-", dir=root))
    fd = os.open(directory / "token", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(token)
    return directory


def _remove_secret(directory: Path) -> None:
    for path in (directory / "token", directory):
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
    shutil.rmtree(directory, ignore_errors=True)


class DockerBackend:
    """Runs each request in its task's arm64 image (module docstring)."""

    def __init__(
        self,
        toolchain: Path,
        templates: Path,
        *,
        memory: str = "4g",
        cpus: int = 4,
        runner: Runner | None = None,
        environ: Mapping[str, str] | None = None,
        probe_image: str = DISK_PROBE_IMAGE,
        disk_path: Path | None = None,
        networks: Mapping[str, str] | None = None,
        secret_root: Path | None = None,
        credential: Credential = None,
        factory: ProxyFactory | None = None,
    ) -> None:
        if credential not in ("proxy", "api-key", None):
            raise BackendError(f"unknown credential kind {credential!r}")
        if credential == "proxy" and factory is None:
            raise BackendError("proxy credential needs a ProxyFactory")
        self.credential: Credential = credential
        self._factory = factory
        # never from os.environ: only the mapping the caller passed in
        self._api_key = (environ or {}).get(API_KEY_ENV, "") if credential == "api-key" else ""
        self.toolchain, self.templates = toolchain, templates
        self.memory, self.cpus = memory, cpus
        self._runner: Runner = runner or _subprocess_runner
        self._environ = dict(os.environ if environ is None else environ)
        self.probe_image = probe_image
        self.disk_path = disk_path or templates
        self.networks = dict(networks or {})  # arm name -> docker network (default bridge)
        self.secret_root = secret_root  # where the per-run token dir is made (system temp)

    def _client_env(self, container: Mapping[str, str] | None = None) -> dict[str, str]:
        env = {k: self._environ[k] for k in CLIENT_ENV_KEYS if k in self._environ}
        env.update(container or {})
        return env

    def _docker(
        self, *args: str, timeout: float = DOCKER_TIMEOUT_S
    ) -> subprocess.CompletedProcess[str]:
        return self._runner(["docker", *args], self._client_env(), timeout)

    def _ids(self, *args: str) -> list[str]:
        """Container ids a ``docker ps`` lists; `BackendError` when docker fails (fail closed:
        an unreadable daemon never passes the orphan or one-container checks)."""
        proc = self._docker(*args)
        if proc.returncode != 0:
            raise BackendError(f"docker {' '.join(args[:2])} failed ({proc.returncode})")
        return [line for line in proc.stdout.split() if line]

    # images and disk (ruling M5-N2) --------------------------------------------------------

    def ensure_image(self, image: str) -> None:
        if self._docker("image", "inspect", image).returncode == 0:
            return
        pulled = self._docker("pull", "--platform", PLATFORM, image, timeout=PULL_TIMEOUT_S)
        if pulled.returncode != 0:
            raise BackendError(f"docker pull {image} failed: {pulled.stderr.strip()[:300]}")

    def remove_image(self, image: str) -> None:
        self._docker("image", "rm", image)
        self._docker("image", "prune", "-f")  # dangling layers only

    def free_disk_gb(self) -> float:
        """Free GB: the minimum of the host disk and the Docker VM disk (0.0 when the VM disk
        cannot be read: the scheduler then pauses rather than fill the disk)."""
        host = shutil.disk_usage(self.disk_path).free / 1e9
        probe = self._docker(
            "run", "--rm", "--network", "none", "--entrypoint", "df", self.probe_image, "-Pk", "/"
        )
        try:
            fields = probe.stdout.strip().splitlines()[-1].split()
            vm = int(fields[3]) * 1024 / 1e9
        except (IndexError, ValueError):
            return 0.0
        return min(host, vm) if probe.returncode == 0 else 0.0

    # containers --------------------------------------------------------------------------

    def reap(self, campaign: str) -> int:
        ids = self._ids("ps", "-aq", "--filter", f"label=tsb.campaign={campaign}")
        if ids:
            self._docker("rm", "-f", *ids)
        return len(ids)

    def _remove_orphans(self, key_id: str, name: str) -> None:
        """Remove every container of this key and of this attempt's name, then confirm none is
        left (`BackendError` otherwise: never two containers of one key)."""
        ids = self._ids("ps", "-aq", "--filter", f"label=tsb.key={key_id}")
        if ids:
            self._docker("rm", "-f", *ids)
        self._docker("rm", "-f", name)
        left = self._ids("ps", "-aq", "--filter", f"label=tsb.key={key_id}")
        left += self._ids("ps", "-aq", "--filter", f"name=^/?{name}$")
        if left:
            raise BackendError(f"orphan containers of {name} survived removal")

    def run_argv(
        self, req: RunRequest, name: str, env: Mapping[str, str], secret: Path | None = None
    ) -> list[str]:
        arm = req.arm
        argv = ["docker", "run", "--name", name]
        argv += ["--label", f"tsb.campaign={req.campaign}", "--label", f"tsb.key={req.key_id}"]
        argv += ["--platform", PLATFORM, "--pull", "never"]
        argv += ["--memory", self.memory, "--memory-swap", self.memory]
        argv += ["--cpus", str(self.cpus), "--pids-limit", str(PIDS_LIMIT)]
        argv += ["--network", self.networks.get(arm.name, DEFAULT_NETWORK)]
        argv += ["--cap-drop", "ALL"]
        for cap in CAP_ADD:
            argv += ["--cap-add", cap]
        argv += ["--security-opt", "no-new-privileges"]
        argv += ["--entrypoint", "/bin/sh", "--workdir", "/testbed"]
        argv += _volume(self.toolchain, "/opt/bench", read_only=True)
        argv += _volume(self.templates / arm.name, "/opt/template", read_only=True)
        if arm.uses_frozen_plugin and req.frozen is not None:
            argv += _volume(req.frozen.path, FROZEN_MOUNT, read_only=True)
        argv += _volume(req.state_in, "/state-in", read_only=True)
        argv += _volume(req.run_dir, "/run-out", read_only=False)
        argv += _volume(ENTRY_SCRIPT, ENTRY_MOUNT, read_only=True)
        argv += _volume(PATCH_SCRIPT, PATCH_MOUNT, read_only=True)
        if secret is not None:
            argv += _volume(secret, SECRET_MOUNT, read_only=True)
        for key in sorted(env):
            argv += ["-e", key]  # by name only: the value stays in the client's environment
        argv += [req.task.image, ENTRY_MOUNT]
        return argv + build_claude_argv(req, mcp_path=CONTAINER_MCP)

    def run(self, req: RunRequest) -> RunOutcome:
        if self.credential == "proxy":
            return self._run_proxy(req)
        if self.credential != "api-key":
            raise BackendError("a run needs the 'proxy' (E4) or 'api-key' (pilot) credential")
        if not self._api_key:
            raise BackendError(f"no {API_KEY_ENV} in the private environment mapping")
        refused = _missing_plugin(req)
        if refused is not None:
            return refused
        if not (self.templates / req.arm.name).is_dir():
            raise BackendError(f"no config template for arm {req.arm.name}")
        name = container_name(req.key_id, req.attempt)
        self._remove_orphans(req.key_id, name)
        if self._ids("ps", "-q", "--filter", "label=tsb.campaign"):
            raise BackendError("another bench container is running (one container at a time)")
        _prepare_run_dir(req.run_dir)
        env = container_env(req)
        token = self._api_key
        env |= {CREDENTIAL_ENV: self.credential, **API_KEY_ENV_OVERRIDES}
        secret = _write_secret(self.secret_root, token) if token else None
        try:
            argv = self.run_argv(req, name, env, secret)
            started = time.time()
            backstop, problems = False, []
            try:
                proc = self._runner(argv, self._client_env(env), req.timeout_s + BACKSTOP_S)
                docker_exit = proc.returncode
            except subprocess.TimeoutExpired:
                backstop, docker_exit = True, -9
                self._docker("kill", name)  # the container, not only the client
            inspect = self._docker("inspect", "--format", "{{.State.OOMKilled}}", name)
            oom = inspect.stdout.strip() == "true"
            self._docker("rm", "-f", name)
        finally:
            if secret is not None:
                _remove_secret(secret)
        if docker_exit not in (0, -9):
            problems.append(f"docker run exited {docker_exit}")
        return collect_outcome(
            req,
            started=started,
            wall_s=time.time() - started,
            docker_exit=docker_exit,
            backstop_killed=backstop,
            oom_killed=oom,
            token=token,
            problems=problems,
        )

    # E4 proxy run (spec D1/D2/D6) ----------------------------------------------------------

    def _run_proxy(self, req: RunRequest) -> RunOutcome:
        """Run one container pointed at a per-run loopback proxy that holds the real key, then
        always tear the run down (revoke → remove container → drain → settle → close → scan the
        **real key** → stop → quarantine → ``run_close``). The key never enters the container:
        only the per-attempt run token is mounted. A journal failure or an unconfirmable removal
        hands the run over to recovery (`HandOver`, exit 13); an internal proxy/listener/secret
        failure is torn down normally (not a hand-over)."""
        host_check(self._runner)
        refuse_networks_override(self.networks)
        refused = _missing_plugin(req)
        if refused is not None:
            return refused
        if not (self.templates / req.arm.name).is_dir():
            raise BackendError(f"no config template for arm {req.arm.name}")
        name = container_name(req.key_id, req.attempt)
        self._remove_orphans(req.key_id, name)
        if self._ids("ps", "-q", "--filter", "label=tsb.campaign"):
            raise BackendError("another bench container is running (one container at a time)")
        _prepare_run_dir(req.run_dir)
        assert self._factory is not None  # guaranteed for credential == "proxy" by __init__
        session = self._factory.open(
            OpenReq(
                key_id=req.key_id,
                attempt=req.attempt,
                run_dir=req.run_dir,
                rehearsal_id=req.rehearsal_id,
            )
        )
        # The session is open: from here every path (including an exception) tears it down.
        return self._run_container_and_teardown(req, name, session)

    def _run_container_and_teardown(
        self, req: RunRequest, name: str, session: ProxySession
    ) -> RunOutcome:
        internal = False
        problems: list[str] = []
        started = wall_s = 0.0
        docker_exit = 0
        backstop = oom = False
        secret: Path | None = None
        try:
            try:
                if not session.started:  # the listener never bound: an internal error (D6 row 2)
                    internal = True
                    problems.append("the proxy listener did not start")
                else:
                    try:
                        secret = _write_secret(self.secret_root, session.run_token)
                    except OSError as exc:  # secret file: an internal error, torn down normally
                        internal = True
                        problems.append(f"the run-token secret file could not be written: {exc!r}")
                if secret is not None:
                    env = container_env(req)
                    env |= {
                        CREDENTIAL_ENV: "proxy",
                        PROXY_URL_ENV: session.url,
                        **API_KEY_ENV_OVERRIDES,
                    }
                    argv = self.run_argv(req, name, env, secret)
                    started = time.time()
                    backstop, docker_exit = self._docker_run_watched(argv, env, req, name, session)
                    wall_s = time.time() - started  # wall_s ends when `docker run` returns (D1)
                    oom = (
                        self._docker(
                            "inspect", "--format", "{{.State.OOMKilled}}", name
                        ).stdout.strip()
                        == "true"
                    )  # noqa: E501
                    if docker_exit not in (0, -9):
                        problems.append(f"docker run exited {docker_exit}")
            finally:
                if secret is not None:
                    _remove_secret(secret)
        except Exception as exc:  # any other failure after open: infra_fail/docker, normal end (D1)
            problems.append(f"the proxy run failed before teardown: {exc!r}")
            docker_exit = docker_exit if docker_exit not in (0, -9) else 125
        if session.failed.is_set():  # a journal failure during the run -> hand over (D1 105-116)
            self._handover_abandon(session, name)
            raise HandOver()
        if internal:
            session.mark_internal()  # idempotent internal stop, so the report carries it
        return self._teardown(
            req,
            name,
            session,
            started=started,
            wall_s=wall_s,
            docker_exit=docker_exit,
            backstop=backstop,
            oom=oom,
            problems=problems,
        )

    def _docker_run_watched(
        self,
        argv: list[str],
        env: Mapping[str, str],
        req: RunRequest,
        name: str,
        session: ProxySession,
    ) -> tuple[bool, int]:
        """Run the container while a watcher thread `docker kill`s it the moment the proxy's
        journal fails (so the blocked `docker run` returns; the host backstop is the fallback)."""
        stop_watch = threading.Event()
        watcher = threading.Thread(
            target=self._kill_on_failure, args=(session, name, stop_watch), daemon=True
        )
        watcher.start()
        try:
            proc = self._runner(argv, self._client_env(env), req.timeout_s + BACKSTOP_S)
            return False, proc.returncode
        except subprocess.TimeoutExpired:
            self._docker("kill", name)  # the container, not only the client
            return True, -9
        finally:
            stop_watch.set()
            watcher.join(5.0)

    def _kill_on_failure(
        self, session: ProxySession, name: str, stop_watch: threading.Event
    ) -> None:
        while not stop_watch.wait(0.05):
            if session.failed.is_set():
                self._docker("kill", name)
                return

    def _handover_abandon(self, session: ProxySession, name: str) -> None:
        """A journal-failure/unconfirmable-removal hand-over: close the listener and upstream
        sockets, try to remove the container, then write **nothing** (no scan/stop/quarantine/
        ``run_close``/``end``). The run dir stays as it is for recovery (spec D1 105-119)."""
        session.revoke()
        try:
            session.close(drain=0.0)
        except HandOver:
            pass  # the journal is down; closing still shut the listener and the sockets
        self._docker("rm", "-f", name)

    def _teardown(
        self,
        req: RunRequest,
        name: str,
        session: ProxySession,
        *,
        started: float,
        wall_s: float,
        docker_exit: int,
        backstop: bool,
        oom: bool,
        problems: list[str],
    ) -> RunOutcome:
        """revoke → remove container (confirmed) → drain/settle/close → scan the real key → stop →
        quarantine → ``run_close`` → classify. A journal failure or an unconfirmable removal hands
        over (exit 13, no ``run_close``); a leak stop or quarantine that fails after the scan hands
        over too, leaving the still-leaked dir for recovery (spec D1)."""
        session.revoke()
        try:
            self._remove_container_confirmed(req, name)
        except (BackendError, HandOver):
            self._handover_abandon(session, name)
            raise HandOver() from None
        try:
            report = session.close()  # drain, settle open reservations in full, close the listener
        except HandOver:
            self._docker("rm", "-f", name)
            raise HandOver() from None
        scan = scan_for_key([req.run_dir], session.secret)  # the REAL key, in memory only
        reason, fingerprint = leak_stop(scan, session.fingerprint)
        stops = tuple(StopReason(r) for r in report.stops)
        if reason is not None:
            try:
                write_run_stop(session.budget, session.run_id, reason, fingerprint=fingerprint)
            except (JournalError, HandOver):
                raise HandOver() from None  # a leak stop that cannot be synced: hand over
            try:
                quarantine(req.run_dir, scan.hits, session.secret)
            except OSError:
                raise HandOver() from None  # quarantine failed: do NOT close_run; recovery finishes
            stops += (StopReason(reason, fingerprint),)
        try:
            close_run(session.budget, session.run_id)
        except (JournalError, HandOver):
            raise HandOver() from None
        return collect_outcome(
            req,
            started=started,
            wall_s=wall_s,
            docker_exit=docker_exit,
            backstop_killed=backstop,
            oom_killed=oom,
            token="",
            problems=problems,
            proxy=report,
            stops=stops,
            prescanned=True,
            leaked=reason is not None,
        )

    def _remove_container_confirmed(self, req: RunRequest, name: str) -> None:
        """Remove the container and confirm with the daemon that none of this key/name is left;
        a docker error, timeout or a survivor is an unconfirmable removal (`BackendError`)."""
        self._docker("rm", "-f", name)
        left = self._ids("ps", "-aq", "--filter", f"label=tsb.key={req.key_id}")
        left += self._ids("ps", "-aq", "--filter", f"name=^/?{name}$")
        if left:
            raise BackendError(f"container removal of {name} could not be confirmed")
