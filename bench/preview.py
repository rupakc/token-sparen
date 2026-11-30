"""The 0.x preview comparison: 44 Mini tasks, baseline and token-sparen, billed by an API key.

``python -m bench.preview {run|grade} --out W`` (method: `docs/reports/preview-method.md`). It
reuses the E4 scheduler, backend, grader and statistics, but it is not a stage of E4. Its
workspace can never support the v1.0 gate: there is no tag, power step, plan or anchor, and the
ledger says ``preview``. There is no subscription quota; a rate failure stops the run.

The API key is in the containers and the subprocess scrub is off, so agent code can read the key
(owner's decision, 2026-12-01). Its outputs are still scanned for the key.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from bench import scheduler as sc
from bench.arms import load_arms
from bench.backends import CLIENT_ENV_KEYS, DockerBackend, ImageBackend
from bench.cli import (
    REPO,
    CliError,
    Workspace,
    _estimate,
    _harness_commit,
    _load_frozen,
    _pins,
    _plugin_version,
    _real_grader,
    _write_json,
    open_workspace,
)
from bench.credentials import read_token
from bench.freeze import FrozenPlugin, freeze
from bench.grade import Grader, grade_stage, preflight, preflight_ok, preflight_reasons
from bench.leak import API_KEY_ENV
from bench.ledger import Ledger
from bench.stats import GATE_SEED, summarise_ledger
from bench.tasks import Task, load_dataset_rows, load_pool, streams

CAMPAIGN = "preview"
STAGE = "screening"
MODEL = "claude-sonnet-5-5"
ARMS = ("baseline", "token-sparen")
SHUFFLE_SEED = 20261201
KEY_PREFIX = "sk-ant-api"


def mini_tasks() -> list[Task]:
    return [t for t in load_pool() if t.mini]


def make_backend(root: Path, key_file: Path | None) -> DockerBackend:
    key = read_token(key_file)
    if not key.startswith(KEY_PREFIX):
        raise CliError("the preview needs an API key")
    environ = {k: os.environ[k] for k in CLIENT_ENV_KEYS if k in os.environ}
    environ[API_KEY_ENV] = key
    return DockerBackend(
        root / "toolchain", root / "templates", environ=environ, credential="api-key"
    )


def _freeze_head(ws: Workspace) -> FrozenPlugin:
    """The plugin of the exact commit that runs the benchmark (once)."""
    record = ws.root / "frozen" / f"{STAGE}.json"
    if not record.is_file():
        commit, dest = _harness_commit(), ws.root / "frozen" / STAGE
        frozen = freeze(REPO, commit, dest, exact_commit=True)
        doc = {
            "stage": STAGE,
            "ref": frozen.ref,
            "commit": frozen.commit,
            "plugin_hash": frozen.plugin_hash,
            "plugin_version": _plugin_version(dest),
            "dry_run": False,
        }
        _write_json(record, doc)
    return _load_frozen(ws, STAGE)[0]


def _grade_later(ledger: Ledger, *, stage: str, instance_id: str, gold_ok: Any) -> None:
    """Grading runs after all agent runs, so that the two never compete for memory."""


def run_preview(
    ws: Workspace,
    backend: ImageBackend,
    *,
    frozen: FrozenPlugin | None,
    version: str,
    tasks: Sequence[Task],
    problems: Mapping[str, str],
) -> sc.CampaignStatus:
    """Run (or resume) every task with both arms."""
    ws.stage_dir(STAGE).mkdir(parents=True, exist_ok=True, mode=0o700)
    header = {
        "campaign": CAMPAIGN,
        "stage": STAGE,
        "preview": True,
        "harness_commit": _harness_commit(),
        "plugin_hash": frozen.plugin_hash if frozen is not None else None,
        "plugin_ref": frozen.ref if frozen is not None else None,
        "pins": {},
        "model": MODEL,
        "claude_code_version": version,
    }
    ledger = Ledger(ws.ledger_path(STAGE), header=header)
    keys = sc.plan_order(
        streams(tasks),
        ARMS,
        (GATE_SEED,),
        campaign=CAMPAIGN,
        stage=STAGE,
        shuffle_seed=SHUFFLE_SEED,
    )
    return sc.run_campaign(
        keys,
        backend=backend,
        ledger=ledger,
        arms=load_arms(),
        tasks={t.instance_id: t for t in tasks},
        workspace=ws.stage_dir(STAGE) / "work",
        frozen=frozen,
        policy=None,
        grader=_grade_later,
        keep_images=frozenset(t.image for t in tasks),
        clock=time.time,
        problems=problems,
        account=ws.root / "account",
    )


def grade_preview(ws: Workspace, grader: Grader) -> dict[str, Any]:
    """Grade every final run and write ``preview.json``. Only tasks that passed the preflight and
    have a graded run of both arms are compared; the others are listed. The totals cover every
    attempt, excluded tasks and failed runs included."""
    excluded = preflight_reasons(ws.grading)
    ledger = ws.ledger(STAGE)
    grade_stage(ledger, grader, stage=STAGE, gold_ok=preflight_ok(ws.grading))
    summ = summarise_ledger(ledger, stage=STAGE)
    for e in summ.exclusions:
        excluded.setdefault(e.instance_id, f"{e.arm}: {e.reason} ({e.cause})")
    summ = replace(summ, runs=tuple(r for r in summ.runs if r.instance_id not in excluded))
    arms: dict[str, Any] = {}
    for arm in ARMS:
        rows = [r for r in summ.runs if r.arm == arm]
        arms[arm] = {
            "tasks": len(rows),
            "resolved": sum(r.resolved for r in rows),
            "cost_usd": sum(r.cost or 0.0 for r in rows),
            "unknown_costs": sum(r.cost is None for r in rows),
        }
    n_boot = ws.n_boot
    doc: dict[str, Any] = {
        "arms": arms,
        "resolved_diff": _estimate(summ.resolved_diff, ARMS[1], n_boot=n_boot),
        "median_cost_ratio": _estimate(summ.cost_ratio, ARMS[1], n_boot=n_boot),
    }
    totals = {arm: {"runs": 0, "cost_usd": 0.0} for arm in ARMS}
    for end in ledger.iter_kind("end"):
        arm = str(end["key"]).split("/")[2]
        totals[arm]["runs"] += 1  # every attempt, failed ones included
        totals[arm]["cost_usd"] += float(end.get("run_cost") or 0.0)
    doc |= {"totals": totals, "excluded_tasks": excluded, "header": dict(ledger.header)}
    _write_json(ws.root / "preview.json", doc)
    return doc


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m bench.preview", description=__doc__)
    p.add_argument("action", choices=("run", "grade"))
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--key-file", type=Path)
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        ws = open_workspace(args)
        ws.bind_campaign(CAMPAIGN)
        rows = load_dataset_rows(ws.root)
        tasks = mini_tasks()
        if args.action == "run":
            backend = make_backend(ws.root, args.key_file)
            status = run_preview(
                ws,
                backend,
                frozen=_freeze_head(ws),
                version=str(_pins(ws)["claude_code"]),
                tasks=tasks,
                problems={i: str(r.get("problem_statement", "")) for i, r in rows.items()},
            )
            print(f"preview: {status}")
            return sc.EXIT_CODES[status]
        grader = _real_grader(ws)
        if not (ws.grading / "preflight.json").is_file():
            ids = {t.instance_id for t in tasks}
            preflight([r for i, r in rows.items() if i in ids], grader, work=ws.grading)
        doc = grade_preview(ws, grader)
        print(f"preview graded: {doc['totals']}")
        return 0
    except CliError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exc.code


if __name__ == "__main__":
    raise SystemExit(main())
