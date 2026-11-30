"""What a finished pilot attempt measured, and whether the next one may start (D2).

`RunOutcome` carries neither the load problems of a timed-out run, nor ``exit.json``, nor
``apiKeySource``: they are computed here again from the run directory, which the backend has
already leak-scanned and audited (`audit_run_dir` is repeated). Nothing in `bench.classify` or
`RunMetrics` changes for the pilot.
"""

from __future__ import annotations

import json
import math
import os
import stat
from pathlib import Path
from typing import Any

from bench import backends as bk
from bench.backends import RunOutcome, RunRequest
from bench.classify import verify_load
from bench.liveness import is_live
from bench.streamjson import RunMetrics, run_cost, unpriced_models

STREAM_CAP = bk.OUTPUT_CAPS["stream.jsonl"]
EXIT_CAP = bk.OUTPUT_CAPS["exit.json"]
KEY_SOURCE = "ANTHROPIC_API_KEY"
BUDGET_SUBTYPE = "error_max_budget_usd"
MAX_TEXT = 300


class UnreadableOutput(Exception):
    """A run output is missing, a link, a special file or over its cap."""


def _read(run_dir: Path, name: str, cap: int) -> bytes:
    try:
        fd = os.open(run_dir / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise UnreadableOutput(f"{name} cannot be opened") from exc
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise UnreadableOutput(f"{name} is not a regular file")
        data = fh.read(cap + 1)
    if len(data) > cap:
        raise UnreadableOutput(f"{name} is over {cap} bytes")
    return data


def api_key_source(run_dir: Path) -> object:
    """``apiKeySource`` of the first init record of ``stream.jsonl`` (any JSON value)."""
    text = _read(run_dir, "stream.jsonl", STREAM_CAP).decode("utf-8", "replace")
    for line in text.split("\n"):  # not splitlines(): see `collect_outcome`
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and (event.get("type"), event.get("subtype")) == (
            "system",
            "init",
        ):
            return event.get("apiKeySource")
    return None


def _exit_doc(run_dir: Path) -> dict[str, Any]:
    try:
        doc = json.loads(_read(run_dir, "exit.json", EXIT_CAP).decode("utf-8"))
    except (UnreadableOutput, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _text(value: object) -> str | None:
    return value[:MAX_TEXT] if isinstance(value, str) else None


def _finite(value: float | None) -> float | None:
    return value if value is not None and math.isfinite(value) else None


def measure(outcome: RunOutcome | None) -> dict[str, Any]:
    """The measurements of a result (every key present, JSON-safe; nothing else is kept)."""
    m = outcome.metrics if outcome is not None else None
    return {
        "cost_usd": _finite(run_cost(m)) if m is not None else None,
        "wall_s": _finite(outcome.wall_s) if outcome is not None else None,
        "status": "/".join(outcome.status) if outcome is not None else None,
        "subtype": _text(m.subtype) if m is not None else None,
        "budget_end": False,
        "model": _text(m.model) if m is not None else None,
        "models": [name[:MAX_TEXT] for name in sorted(m.model_usage)] if m is not None else [],
        "claude_code_version": _text(m.claude_code_version) if m is not None else None,
        "api_key_source": None,
        "num_turns": m.num_turns if m is not None else None,
        "duration_ms": m.duration_ms if m is not None else None,
        "tokens": m.tokens.total if m is not None else None,
    }


def _budget_end_problems(
    outcome: RunOutcome, exit_doc: dict[str, Any], has_state: bool
) -> list[str]:
    problems = [f"outcome problem: {p[:MAX_TEXT]}" for p in outcome.problems]
    if outcome.status != ("infra_fail", "unknown"):
        problems.append(f"status {'/'.join(outcome.status)}")
    patch_exit = exit_doc.get("patch_exit")
    if type(patch_exit) is not int or patch_exit != 0:
        problems.append("patch_exit is not 0")
    if exit_doc.get("timed_out") is not False:
        problems.append("timed_out is not false")
    if not has_state:
        problems.append("no state-out")
    return [f"not a clean budget end: {p}" for p in problems]


def _metric_problems(
    m: RunMetrics, *, model: str, claude_code: str, committed_usd: float
) -> list[str]:
    problems: list[str] = []
    cost = run_cost(m)
    if cost is None or not math.isfinite(cost) or not 0 <= cost <= committed_usd:
        problems.append("cost missing, not finite, negative or over the committed amount")
    if m.model != model:
        problems.append(f"init model {_text(m.model)!r}")
    problems += [f"no list price for {name[:MAX_TEXT]}" for name in unpriced_models(m)]
    if m.claude_code_version != claude_code:
        problems.append(f"Claude Code version {_text(m.claude_code_version)!r}")
    if m.pending_api_failure is not None:
        problems.append(f"pending_api_failure {m.pending_api_failure}")
    if m.api_error_status is not None:
        problems.append(f"api_error_status {m.api_error_status}")
    return problems


def judge(
    outcome: RunOutcome,
    req: RunRequest,
    measured: dict[str, Any],
    *,
    claude_code: str,
    committed_usd: float,
) -> list[str]:
    """Why the attempt is not ``go`` (empty: every outcome condition of D2 holds). Adds
    ``api_key_source`` and ``budget_end`` to ``measured``. The caller has checked that no
    container is left, so nothing can still write to the run directory."""
    m, run_dir = outcome.metrics, req.run_dir
    status = "/".join(outcome.status)
    if m is None:  # a leak, an unsafe output or no stream: nothing to read
        return [f"status {status} without metrics"]
    unsafe = bk.audit_run_dir(run_dir)
    if unsafe:
        return ["unsafe run outputs"]
    exit_doc = _exit_doc(run_dir)
    state_out = run_dir / "state-out"
    has_state = state_out.is_dir()
    problems = _metric_problems(
        m, model=req.model, claude_code=claude_code, committed_usd=committed_usd
    )
    source = api_key_source(run_dir)
    measured["api_key_source"] = _text(source)
    if source != KEY_SOURCE:
        problems.append(f"apiKeySource {_text(source)!r}")
    frozen_hash = req.frozen.plugin_hash if req.frozen is not None else None
    load = verify_load(m, req.arm, frozen_hash)
    problems += [f"load problem: {p[:MAX_TEXT]}" for p in load]
    if not has_state or not is_live(m, req.arm, state_out):
        problems.append("the arm is not live")
    if m.subtype == BUDGET_SUBTYPE:
        # whatever `classify` made of it (a timeout wins there): only a clean one goes on
        unclean = _budget_end_problems(outcome, exit_doc, has_state)
        measured["budget_end"] = not (problems or unclean)
        problems += unclean
    elif outcome.status[0] not in ("ok", "agent_fail"):
        problems.append(f"status {status}")
    return problems
