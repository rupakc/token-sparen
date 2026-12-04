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
import re
import secrets
import stat
import string
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bench import budget as bd
from bench import pilot_verdict
from bench.backends import DockerBackend, Runner, RunOutcome, RunRequest, docker_client_env
from bench.credentials import KEY_PREFIX, CliError
from bench.leak import scan_for_key
from bench.proxy import ProxyReport
from bench.recover import recover_open_run
from bench.rehearse_fake import FakeUpstream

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


# --- the parent's temporary rehearsal budget (D9 973-978) ---------------------------------------

REHEARSAL_CAMPAIGN = bd.REHEARSAL_SCOPE  # the campaign and the scope are both "rehearsal"
REHEARSAL_TASK = "django__django-9296"


def rehearsal_budget(
    state_dir: Path,
    *,
    workspace: Path,
    policy_sha256: str,
    today: str,
    max_reservation: int,
) -> tuple[bd.Budget, str]:
    """A fresh temporary budget state for one rehearsal arm (spec 973-978): a new journal with
    ``host``/``init``/``authorise`` for the ``rehearsal`` scope — campaign ``rehearsal``, ``R = M``,
    ``cap = 20 * M`` (``M`` is the applicable policy's ``max_reservation``), the policy hash,
    today's date and fixed test attestations. The provider limit is set to the cap. The factory
    writes ``run_open`` later; this writes none. Each call makes a fresh random budget id, so one
    invocation (or arm) never affects another."""
    budget = bd.Budget.create(state_dir)
    bid = bd.new_id()
    ws = str(workspace)
    ws_sha = hashlib.sha256(ws.encode("utf-8")).hexdigest()
    m = max_reservation

    def init(_state: bd.State) -> dict[str, Any]:
        return {
            "kind": "init",
            "budget_id": bid,
            "campaign": REHEARSAL_CAMPAIGN,
            "workspace": ws,
            "workspace_sha256": ws_sha,
        }

    def authorise(_state: bd.State) -> dict[str, Any]:
        return {
            "kind": "authorise",
            "budget_id": bid,
            "scope": bd.REHEARSAL_SCOPE,
            "cap": 20 * m,
            "r": m,
            "provider_limit": 20 * m,
            "price_date": today,
            "price_sha256": policy_sha256,
            "policy_sha256": policy_sha256,
            "global_inference": True,
            "no_priority_tier": True,
        }

    budget.write(init)
    budget.write(authorise)
    return budget, bid


# --- the child runner (recovery + one proxied run) (D9 991-997) ---------------------------------


@dataclass
class ChildResult:
    """What a child runner reports back (spec 997). Carries no key: ``upstream_saw_key`` is a bool,
    and the leak/surface evidence the checks read comes from the run dir and the outcome."""

    outcome: RunOutcome | None
    recovered: bool
    upstream_saw_key: bool


def run_child(
    *,
    budget: bd.Budget,
    workspace: Path,
    key: str,
    backend: DockerBackend,
    req: RunRequest,
    runner: Runner,
    upstream: FakeUpstream,
    recover_only: bool = False,
) -> ChildResult:
    """One rehearsal child (spec 991): first recover any open run (a crash/kill left it open),
    then — unless ``recover_only`` (the second child of check 6, spec 997) — one proxied
    ``DockerBackend.run``. ``backend`` is already built with ``credential="proxy"`` and a
    ``ProxyFactory`` pointed at ``upstream``; ``key`` is the real (fake) key, used by recovery's
    scan and held nowhere else. Returns a key-free `ChildResult`."""
    open_run = budget.view().open_run
    recovered = False
    if open_run is not None:
        recover_open_run(budget, open_run, key=key, workspace=workspace, runner=runner)
        recovered = True
    if recover_only:
        return ChildResult(None, recovered, upstream.saw_key(key))
    outcome = backend.run(req)
    return ChildResult(outcome, recovered, upstream.saw_key(key))


# --- the parent's fake key and the check-mode checks (D9 1019-1029) -----------------------------

KEY_SOURCE = "ANTHROPIC_API_KEY"  # check 1: Claude Code's init record must name this source
_ARM_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")  # a safe arm name (no path separators or ..)


def random_fake_key() -> str:
    """A random, ``sk-ant-api``-shaped fake key for one rehearsal state (spec 981). Held only in
    the parent's memory and passed to children over a pipe; never written, logged or reprd."""
    body = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(40))
    return KEY_PREFIX + body


def check_api_key_source(run_dir: Path) -> tuple[bool, str]:
    """Check 1 (spec 1021): Claude Code's init record gives ``apiKeySource`` as
    ``ANTHROPIC_API_KEY`` (the scrub is off and the key came through the proxy env)."""
    try:
        source = pilot_verdict.api_key_source(run_dir)
    except pilot_verdict.UnreadableOutput as exc:
        return False, f"stream.jsonl unreadable: {exc}"
    ok = source == KEY_SOURCE
    return ok, "" if ok else f"apiKeySource is {source!r}, not {KEY_SOURCE!r}"


def check_no_disallowed_tools(report: ProxyReport) -> tuple[bool, str]:
    """Check 4 (spec 1026): the proxy served requests and refused none, so no WebSearch or other
    disallowed tool was offered (the proxy refuses any tool type not in the policy, D3/D8)."""
    if report.requests <= 0:
        return False, "no request reached the proxy"
    if report.refusals:
        return False, f"the proxy refused request parts: {sorted(report.refusals)}"
    return True, ""


def check_key_absent_from_outputs(
    run_dir: Path, key: str, *, upstream_saw_key: bool
) -> tuple[bool, str]:
    """Check 5 (spec 1028-1029): the planted fake key is in no output (and every output was
    scanned), but the fake upstream did receive it."""
    scan = scan_for_key([run_dir], key)
    # scan.hits already includes unscanned paths, so test the specific causes first for an
    # accurate reason (the key's own forms, then an unreadable output, then any other leak).
    if scan.key_hit:
        return False, "the fake key was found in an output"
    if scan.unscanned:
        return False, "an output could not be scanned (fail closed)"
    if scan.hits:
        return False, "a credential leak was found in an output"
    if not upstream_saw_key:
        return False, "the fake upstream never received the key"
    return True, ""


# --- check mode: run the checks and write the per-arm file (D9 1014-1017) -----------------------


@dataclass
class ArmReport:
    """One arm's check-mode result (spec 1015): the rehearsal id and every check's pass/reason."""

    stage: str
    arm: str
    rehearsal_id: str
    passed: bool
    checks: dict[str, bool]
    reasons: dict[str, str]


def _write_json(path: Path, doc: dict[str, Any]) -> None:
    """Write ``doc`` as private JSON (0700 dirs, 0600 file), replacing atomically. Every directory
    created below the first existing ancestor is made 0700 (mkdir's mode is subject to the umask,
    so each is chmod'd explicitly), not only the leaf."""
    missing: list[Path] = []
    cur = path.parent
    while not cur.exists():
        missing.append(cur)
        cur = cur.parent
    for d in reversed(missing):
        d.mkdir(mode=0o700)
        if os.name == "posix":
            os.chmod(d, 0o700)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(doc, sort_keys=True, indent=2), encoding="utf-8")
    if os.name == "posix":
        os.chmod(tmp, 0o600)
    os.replace(tmp, path)


# the CI-checkable checks (1, 4, 5); checks 2, 3 and 6 are the owner-host integration (D9 1023-1031)
_CI_CHECKS = ("1_api_key_source", "4_no_disallowed_tools", "5_key_absent")


def run_check_mode(
    result: ChildResult,
    *,
    run_dir: Path,
    key: str,
    workspace: Path,
    stage: str,
    arm: str,
    rehearsal_id: str,
) -> ArmReport:
    """Run the CI-checkable checks on a child's result and write
    ``W/rehearsal/<stage>/<arm>.json`` with the id and every check (spec 1014-1017). A passing file
    with the current id is what ``smoke`` and ``run`` require for the arm. Checks 2/3/6 (real
    container surfaces, the multi-turn behaviours) are added by the owner-host integration."""
    report = result.outcome.proxy if result.outcome is not None else None
    raw = {
        "1_api_key_source": check_api_key_source(run_dir),
        "4_no_disallowed_tools": (
            check_no_disallowed_tools(report) if report is not None else (False, "no proxy report")
        ),
        "5_key_absent": check_key_absent_from_outputs(
            run_dir, key, upstream_saw_key=result.upstream_saw_key
        ),
    }
    checks = {name: ok for name, (ok, _reason) in raw.items()}
    reasons = {name: reason for name, (ok, reason) in raw.items() if not ok}
    passed = all(checks.values())
    arm_report = ArmReport(stage, arm, rehearsal_id, passed, checks, reasons)
    _write_json(
        workspace / "rehearsal" / stage / f"{arm}.json",
        {
            "rehearsal_id": rehearsal_id,
            "stage": stage,
            "arm": arm,
            "passed": passed,
            "checks": checks,
            "reasons": reasons,
        },
    )
    return arm_report


# --- record mode and the container purge (D9 1000-1013, 971-972) --------------------------------


def run_record_mode(result: ChildResult, *, workspace: Path, stage: str, arm: str) -> Path:
    """Write the observed typed tools, content types, context edits and largest ``expanded`` a
    record-mode run saw to ``W/rehearsal/observed-<stage>-<arm>.json`` (spec 1008-1009). Record
    mode never counts as a pass, so no check file is written. Raises if the proxy saw nothing (it
    was not in record mode)."""
    report = result.outcome.proxy if result.outcome is not None else None
    observed = report.observed if report is not None else None
    if observed is None:
        raise CliError("record mode produced no observations (the proxy was not in record mode)")
    path = workspace / "rehearsal" / f"observed-{stage}-{arm}.json"
    _write_json(
        path,
        {
            "stage": stage,
            "arm": arm,
            "fields": sorted(observed.fields),
            "tool_types": sorted(observed.tool_types),
            "content_types": sorted(observed.content_types),
            "context_edits": sorted(observed.context_edits),
            "refused_models": sorted(observed.refused_models),
            "largest_expanded": observed.largest_expanded,
            "overflow": observed.overflow,
        },
    )
    return path


def _rehearsal_container_ids(runner: Runner) -> list[str]:
    env = docker_client_env()
    proc = runner(
        ["docker", "ps", "-a", "--filter", "label=tsb.campaign=rehearsal", "--format", "{{.ID}}"],
        env,
        300.0,
    )
    return [line for line in proc.stdout.split() if line.strip()]


def purge_rehearsal_containers(runner: Runner) -> None:
    """Remove every leftover container of the ``rehearsal`` campaign and confirm none remains, else
    refuse before anything is written (spec 971-972). Called before each arm, so an earlier failure
    never affects a later rehearsal."""
    env = docker_client_env()
    ids = _rehearsal_container_ids(runner)
    if ids:
        runner(["docker", "rm", "-f", *ids], env, 300.0)
    if _rehearsal_container_ids(runner):
        raise CliError("rehearsal containers could not be confirmed gone; remove them and retry")


# --- the `proxy rehearse` CLI (D9 966) ----------------------------------------------------------


def add_parser(sub: Any, common: Any) -> None:
    """Add the ``proxy`` command group and its ``rehearse`` verb (spec 966)."""
    p = sub.add_parser("proxy", help="proxy commands (offline rehearsal)")
    verbs = p.add_subparsers(dest="verb", required=True)
    r = verbs.add_parser(
        "rehearse", parents=[common], help="offline rehearsal, no key, no cost (R1)"
    )
    r.add_argument("--stage", required=True)
    r.add_argument("--arm", help="one arm (default: every arm of the stage, in turn)")
    r.add_argument("--record", action="store_true", help="record mode: observe tools/types")
    r.add_argument("--model", help="record mode: the stage model id")
    r.set_defaults(fn=cmd_rehearse)


def cmd_rehearse(args: Any) -> int:
    """``proxy rehearse``: the write-nothing refusals (spec 125-130, 962-964), then the per-arm
    rehearsal. The per-arm run (real request, child subprocesses, real containers, checks 2/3/6) is
    the owner-host integration; it is refused clearly until wired."""
    from bench import cli

    if args.record and not args.model:
        raise CliError("--record needs --model ID (the stage model, record mode)")
    if not args.record and args.model:
        raise CliError("--model is for --record only")
    if args.stage not in cli.STAGES:
        raise CliError(f"--stage must be one of {', '.join(cli.STAGES)}")
    if args.arm is not None and not _ARM_RE.fullmatch(args.arm):
        raise CliError("--arm must be a simple name (letters, digits, '-' and '_' only)")
    ws = cli.open_workspace(args)
    if ws.dry_run:
        raise CliError("rehearsal is a real command; use a real --out workspace (not a dry one)")
    cli._require_benchmark_host()  # macOS/Linux, before anything is written
    return _rehearse_all(ws, args)


def _rehearse_all(ws: Any, args: Any) -> int:
    """The per-arm rehearsal loop (owner-host): image+disk check, then for each arm purge
    containers, a fresh temp state, a child subprocess against the fake Messages API, the checks,
    and the per-arm file. Not yet wired — it needs a real Docker host and the prepared workspace."""
    raise CliError("the rehearsal run is the owner-host integration (prepared workspace + Docker)")


def read_check_id(workspace: Path, stage: str, arm: str) -> str:
    """The rehearsal id from the arm's passing check file ``W/rehearsal/<stage>/<arm>.json``
    (spec 1016-1017), for the run/smoke per-arm gate. Refuses if the file is absent, unreadable or
    its run did not pass. Staleness (recomputing the expected id) is the owner-host check, where the
    toolchain/plugin are present; here it enforces presence + pass only."""
    path = workspace / "rehearsal" / stage / f"{arm}.json"
    if not path.is_file():
        raise CliError(
            f"no passing rehearsal for {stage}/{arm}; run `python -m bench proxy rehearse "
            f"--stage {stage} --arm {arm}` first"
        )
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CliError(f"the rehearsal file for {stage}/{arm} cannot be read ({exc})") from exc
    if not (isinstance(doc, dict) and doc.get("passed") is True):
        raise CliError(f"the rehearsal for {stage}/{arm} did not pass; fix the cause and re-run it")
    rid = doc.get("rehearsal_id")
    if not isinstance(rid, str) or not rid:
        raise CliError(f"the rehearsal file for {stage}/{arm} has no rehearsal id")
    return rid
