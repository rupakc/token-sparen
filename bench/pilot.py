"""The API-key pilot of E4: a standalone, capped cost probe (``python -m bench.pilot``).

Plan: docs/plans/2026-11-30-e4-api-key-pilot.md. It measures cost, wall time and arm liveness of
8 fixed runs paid by an API key. It is not a stage: it uses none of the E4 scheduler, ledgers,
quota journal, grading or reports, supports no claim and is never published.

    init --workspace W --commit SHA             pin every input (once)
    smoke --key-file F                          attempts 1-2
    rest --key-file F --owner-approved-smoke    attempts 3-8, after the owner's approval
    status                                      commitments, results, why it stopped

Each attempt commits its whole amount durably before its container starts and starts at most
once; anything but a complete ``go`` result stops the pilot for good (`bench.pilot_state`). The
CLI budget is a client-side estimate that spend can pass: the committed amount is headroom, not
a proven bound. The key reaches the container as a read-only file; the agent runs as the same
user and can read it there, so revoke the key afterwards.

Exit codes: 0 done, 1 an attempt stopped the pilot (or an unexpected error), 2 a refusal.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

from bench import pilot_plan as pp
from bench import pilot_state as ps
from bench.arms import ArmsError, load_arms
from bench.backends import (
    CLIENT_ENV_KEYS,
    BackendError,
    DockerBackend,
    Runner,
    RunOutcome,
    RunRequest,
    container_name,
)
from bench.credentials import EXIT_USAGE, CliError, read_token
from bench.freeze import FreezeError, freeze, verify
from bench.leak import API_KEY_ENV, TOKEN_ENV, _force_remove, needles, quarantine, scan_for_token
from bench.pilot_verdict import MAX_TEXT, judge, measure
from bench.tasks import PoolError

CREDENTIAL_VARS = (API_KEY_ENV, "ANTHROPIC_AUTH_TOKEN", TOKEN_ENV)
KEY_PREFIX = "sk-ant-api"
LABEL = "label=tsb.campaign"
EXIT_STOP = 1
CODE_ROOT = Path(__file__).resolve().parent  # entry.sh and patch.py are mounted from here
RUNNER: Runner | None = None  # tests replace the docker CLI in-process
_PLATFORM = sys.platform
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


def _say(text: str, *, error: bool = False) -> None:
    """Print one line; run outputs are untrusted, so no control characters."""
    line = "".join(c if c.isprintable() else "?" for c in text)
    with contextlib.suppress(OSError, ValueError):  # a closed output never stops a paid run
        print(f"pilot: {line}", file=sys.stderr if error else sys.stdout, flush=True)


# --------------------------------------------------------------------------- docker, secrets


def _backend(
    toolchain: Path, templates: Path, *, key: str = "", secret_root: Path | None = None
) -> DockerBackend:
    """The only Docker client of the pilot, with its private environment mapping."""
    environ = {k: os.environ[k] for k in CLIENT_ENV_KEYS if k in os.environ}
    if key:
        environ[API_KEY_ENV] = key
    return DockerBackend(
        toolchain,
        templates,
        runner=RUNNER,
        environ=environ,
        secret_root=secret_root,
        credential="api-key",
    )


def container_problem(backend: DockerBackend) -> str | None:
    """Why the machine is not free of bench containers (a docker error counts), or None."""
    try:
        # the id is always there: a half-removed container can have an empty name
        proc = backend._docker("ps", "-a", "--filter", LABEL, "--format", "{{.ID}} {{.Names}}")
    except Exception as exc:
        return f"container check failed: {type(exc).__name__}"
    if proc.returncode != 0:
        return f"container check failed: docker ps exited {proc.returncode}"
    found = [line.split() for line in proc.stdout.splitlines() if line.strip()]
    if not found:
        return None
    names = " ".join(p[-1] if _NAME.fullmatch(p[-1]) else p[0] for p in found)
    return f"bench container present: {names}; remove it with: docker rm -f {names}"


def _scanned(state: Path, n: int) -> bool:
    """Whether ``result-N.json`` says the outputs were scanned after the container was gone."""
    try:
        doc = ps.parse(ps.read_bytes(ps.result_file(state, n)), f"result-{n}.json")
    except CliError:
        return False
    return doc.get("scanned") is True


def _purge(state: Path, backend: DockerBackend) -> str | None:
    """Only while no bench container exists (else the container problem): remove leftover
    secrets and quarantine every run's outputs that were not scanned after its container was
    gone. That needs no key: the one that run used may not be at hand."""
    problem = container_problem(backend)
    if problem is None:
        for name in ("secret", "runs"):
            ps.require_private(state / name, directory=True)
        for child in (state / "secret").iterdir():
            _force_remove(child)
        for n in range(1, len(pp.SEQUENCE) + 1):
            run_dir = state / "runs" / str(n)
            if os.path.lexists(run_dir) and not _scanned(state, n):
                ps.require_private(run_dir, directory=True)
                quarantine(run_dir, [])
    return problem


def _refuse_credentials_env() -> None:
    present = [name for name in CREDENTIAL_VARS if name in os.environ]
    if present:
        raise CliError(f"unset {', '.join(present)}: the key comes from --key-file only")


def _read_key(path: Path) -> str:
    try:
        key = read_token(path)
    except OSError as exc:  # a directory passes its open and fails later
        raise CliError("the key file cannot be read") from exc
    if not key.startswith(KEY_PREFIX):
        raise CliError("the key file does not hold an Anthropic API key")
    return key


# --------------------------------------------------------------------------- one attempt


def _request(state: Path, plan: pp.Plan, n: int, statements: dict[str, str]) -> RunRequest:
    task_id, arm_name = pp.SEQUENCE[n - 1]
    arm = load_arms()[arm_name]
    return RunRequest(
        task=next(t for t in pp.tasks() if t.instance_id == task_id),
        arm=arm,
        seed=pp.SEED,
        stage=pp.STAGE,
        model=pp.MODEL,
        effort=pp.EFFORT,
        max_turns=pp.MAX_TURNS,
        timeout_s=pp.TIMEOUT_S,
        state_in=state / "state-in" / str(n),
        run_dir=state / "runs" / str(n),
        frozen=plan.frozen if arm.uses_frozen_plugin else None,
        attempt=n,
        campaign=pp.CAMPAIGN,
        problem_statement=statements[task_id],
        max_budget_usd=pp.CLI_BUDGET_USD,
    )


def _describe(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:MAX_TEXT]


def _leaks(run_dir: Path, key: str) -> list[Path]:
    """The backend scans too, but not when it raised first, and never directory names."""
    forms = needles(key)
    dirs = (Path(top) / d for top, names, _ in os.walk(run_dir) for d in names)
    named = [d for d in dirs if any(form in os.fsencode(d.name) for form in forms)]
    return [*scan_for_token([run_dir], key), *named]


def _checks(
    backend: DockerBackend,
    req: RunRequest,
    plan: pp.Plan,
    outcome: RunOutcome | None,
    measured: dict[str, Any],
    key: str,
    reasons: list[str],
) -> bool:
    """Every check after a run, in order: containers, leak, plugin, then the outcome. Each
    reason is in ``reasons`` before the next check can fail. True when the outputs were scanned
    (and any leak quarantined) with no container left to write more."""
    containers = container_problem(backend)
    reasons += [containers] if containers else []
    scanned = leaked = False
    try:
        hits = _leaks(req.run_dir, key)
        leaked = bool(hits) or (outcome is not None and outcome.status == ("infra_fail", "leak"))
        if leaked:
            reasons.append("key leak in the run outputs")
        if hits:
            quarantine(req.run_dir, hits, key)
        scanned = containers is None
    except Exception as exc:
        reasons.append(f"leak check failed: {_describe(exc)}")
    try:
        verify(plan.frozen)
    except Exception as exc:
        reasons.append(f"the frozen plugin changed ({type(exc).__name__})")
    if outcome is not None and scanned and not leaked:
        try:
            reasons += judge(
                outcome,
                req,
                measured,
                claude_code=plan.claude_code,
                committed_usd=pp.COMMITTED_USD,
            )
        except Exception as exc:
            reasons.append(f"check failed: {_describe(exc)}")
    return scanned


def _run_committed(
    backend: DockerBackend, req: RunRequest, plan: pp.Plan, key: str
) -> tuple[dict[str, Any], list[str], BaseException | None]:
    """(measurements, reasons to stop, an interrupt to re-raise once the result is written)."""
    outcome: RunOutcome | None = None
    interrupt: BaseException | None = None
    reasons: list[str] = []
    try:
        req.state_in.mkdir(mode=0o700)  # new, so empty
        outcome = backend.run(req)
    except BaseException as exc:
        reasons.append(_describe(exc))
        interrupt = None if isinstance(exc, Exception) else exc
    measured = measure(None)
    try:
        measured = measure(outcome)
    except Exception as exc:
        reasons.append(f"check failed: {_describe(exc)}")
    measured["scanned"] = _checks(backend, req, plan, outcome, measured, key, reasons)
    return measured, reasons, interrupt


def _result_bytes(
    identity: dict[str, Any],
    measured: dict[str, Any],
    reasons: list[str],
    run_dir: Path,
    key: str,
) -> tuple[dict[str, Any], bytes]:
    verdict = "stop" if reasons else "go"
    doc = {**identity, **measured, "verdict": verdict, "reason": "; ".join(reasons) or "all clear"}
    data = ps.encode(doc)
    if any(form in data for form in needles(key)):
        # decoded from JSON escapes the byte scan of the outputs cannot see
        if run_dir.is_dir():
            quarantine(run_dir, [], key)
        reason = "key leak in a decoded output: quarantined"
        scanned = measured["scanned"]
        doc = {**identity, **measure(None), "scanned": scanned, "verdict": "stop", "reason": reason}
        data = ps.encode(doc)
    return doc, data


def _attempt(
    state: Path, plan: pp.Plan, backend: DockerBackend, n: int, key: str
) -> dict[str, Any]:
    """Check everything again, commit attempt ``n``, run it and write its one result."""
    for name in ps.SUBDIRS:
        ps.require_private(state / name, directory=True)
    pp.require_mountable(pp.REPO, CODE_ROOT, plan.workspace, state)
    req = _request(state, plan, n, pp.require_unchanged(plan, backend))
    problem = container_problem(backend)
    if problem:
        raise CliError(problem)
    identity = {
        "version": 1,
        "attempt": n,
        "task": req.task.instance_id,
        "arm": req.arm.name,
        "plan_sha256": plan.sha256,
    }
    container = container_name(req.key_id, n)
    at = {"container": container, "committed_usd": pp.COMMITTED_USD, "at": time.time()}
    ps.commit(state, n, {**identity, **at})
    _say(f"attempt {n}: {req.task.instance_id} {req.arm.name} (container {container})")
    measured, reasons, interrupt = _run_committed(backend, req, plan, key)
    doc, data = _result_bytes(identity, measured, reasons, req.run_dir, key)
    ps.write_result(state, n, data)
    _say(_summary(doc))
    if interrupt is not None:
        raise interrupt
    return doc


def _summary(doc: dict[str, Any]) -> str:
    cost = doc["cost_usd"]
    money = f"${cost:.4f}" if isinstance(cost, int | float) else "no cost"
    wall = doc["wall_s"]
    seconds = f"{wall:.0f} s" if isinstance(wall, int | float) else "no time"
    return (
        f"attempt {doc['attempt']}: {doc['task']} {doc['arm']}: {doc['verdict']} "
        f"({doc['status']}, {money}, {seconds}): {doc['reason']}"
    )


# --------------------------------------------------------------------------- commands


def cmd_init(args: argparse.Namespace) -> int:
    state = ps.state_dir()
    _refuse_credentials_env()
    if os.path.lexists(state):
        raise CliError("the pilot state already exists: init runs once")
    pp.require_mountable(pp.REPO, CODE_ROOT, args.workspace.resolve(), state)
    workspace = pp.require_workspace(args.workspace)
    pp.require_checkout(args.commit)
    pp.require_published(args.commit)
    pp.problem_statements(workspace)
    backend = _backend(workspace / "toolchain", workspace / "templates")
    observed = pp.observe(workspace, backend)
    ps.create_state(state)
    try:
        with ps.hold_lock(state):
            for name in ps.SUBDIRS:
                (state / name).mkdir(mode=0o700)
            frozen = freeze(pp.REPO, args.commit, state / "plugin", exact_commit=True)
            ps.create(state / ps.PLAN, ps.encode(pp.plan_doc(workspace, frozen, observed)))
            ps.sync_dir(state)
    except Exception as exc:  # nothing can have started: only smoke and rest start runs
        hint = f"nothing was committed; delete {state} by hand, then run init again"
        raise CliError(f"init failed ({_describe(exc)}): {hint}") from exc
    _say(f"plan written (plugin {frozen.plugin_hash[:12]})")
    return 0


def _run_attempts(state: Path, key_file: Path, first: int, last: int) -> int:
    plan = pp.load_plan(state)

    def upcoming() -> int:
        return ps.next_attempt(state, pp.SEQUENCE, plan.sha256, pp.COMMITTED_USD)

    n = upcoming()
    if n < first:
        raise CliError("the smoke attempts are not complete")
    if n > last:
        raise CliError("nothing left to start with this command")
    key = _read_key(key_file)
    backend = _backend(
        plan.workspace / "toolchain",
        plan.workspace / "templates",
        key=key,
        secret_root=state / "secret",
    )
    while n <= last:
        if _attempt(state, plan, backend, n, key)["verdict"] != "go":
            return EXIT_STOP
        n = upcoming()
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    """``smoke`` and ``rest``."""
    state = ps.state_dir()
    ps.require_state(state)
    rest = args.command == "rest"
    first, last = (pp.SMOKE_ATTEMPTS + 1, len(pp.SEQUENCE)) if rest else (1, pp.SMOKE_ATTEMPTS)
    with ps.hold_lock(state):
        docker = _backend(state, state)
        problem = _purge(state, docker)  # before any refusal below
        _refuse_credentials_env()
        if problem:
            raise CliError(problem)
        if rest and not args.owner_approved_smoke:
            raise CliError("rest needs the owner's approval of the smoke: --owner-approved-smoke")
        code = EXIT_STOP
        try:
            code = _run_attempts(state, args.key_file, first, last)
        finally:  # a cleanup failure never hides the command's own error
            try:
                problem = _purge(state, docker)
            except Exception as exc:
                problem = _describe(exc)
            if problem:
                _say(f"cleanup not done: {problem}", error=True)
        return EXIT_STOP if problem else code


def cmd_status(args: argparse.Namespace) -> int:
    state = ps.state_dir()
    _refuse_credentials_env()
    ps.require_state(state)
    with ps.hold_lock(state):
        _say(f"committed: ${ps.committed_usd(state, pp.COMMITTED_USD):.2f}")
        try:
            digest = pp.plan_digest(state)
            for n in range(1, len(pp.SEQUENCE) + 1):
                if os.path.lexists(ps.attempt_file(state, n)):
                    doc = ps.read_result(state, n, pp.SEQUENCE, digest, pp.COMMITTED_USD)
                    _say(_summary(doc))
            n = ps.next_attempt(state, pp.SEQUENCE, digest, pp.COMMITTED_USD)
            pp.load_plan(state)
        except CliError as exc:
            _say(f"stopped: {exc}")
            return 0
        _say("complete" if n > len(pp.SEQUENCE) else f"next: attempt {n}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    # no abbreviations: the approval flag must be typed in full
    parser = argparse.ArgumentParser(prog="python -m bench.pilot", allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init", allow_abbrev=False, help="pin every input (once)")
    init.add_argument("--workspace", type=Path, required=True)
    init.add_argument("--commit", required=True, help="full 40-hex id, in origin/main")
    init.set_defaults(fn=cmd_init)
    for name, text in (("smoke", "attempts 1-2"), ("rest", "attempts 3-8")):
        run = sub.add_parser(name, allow_abbrev=False, help=text)
        run.add_argument("--key-file", type=Path, required=True, help="0600 file with the API key")
        if name == "rest":
            run.add_argument("--owner-approved-smoke", action="store_true")
        run.set_defaults(fn=cmd_run)
    status = sub.add_parser("status", allow_abbrev=False, help="commitments and results")
    status.set_defaults(fn=cmd_status)
    return parser


def main(argv: list[str] | None = None) -> int:
    if _PLATFORM != "darwin":
        # native Linux Docker leaves root-owned outputs that this user could not scan or remove
        _say("macOS only", error=True)
        return EXIT_USAGE
    os.umask(0o077)
    args = build_parser().parse_args(argv)
    try:
        code: int = args.fn(args)
    except CliError as exc:
        _say(str(exc), error=True)
        return exc.code
    except (ArmsError, BackendError, FreezeError, PoolError) as exc:
        _say(_describe(exc), error=True)
        return EXIT_USAGE
    except Exception as exc:  # no traceback: it could quote run outputs
        _say(f"unexpected error: {type(exc).__name__}", error=True)
        return EXIT_STOP
    return code


if __name__ == "__main__":
    raise SystemExit(main())
