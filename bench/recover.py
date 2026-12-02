"""Same-run crash recovery for the E4 proxy (spec D1).

A hand-over (`DockerBackend` exit 13) leaves a run **open** in the journal, with no ``run_close``
and a run directory that may still hold the real key. On the next `run`/`smoke`/`budget recover`,
`recover_open_run` finishes that run with the key still in hand: it settles every open reservation
in full as ``estimated``/``crash``, scans the outputs for the **real key**, writes the one leak
`stop` (the same reason mapping as the live teardown), quarantines and then ``run_close``\\s — the
same ordered, fail-closed sequence as `DockerBackend._teardown`, reusing the `proxy_factory`
helpers so the two paths can never diverge.

It changes **nothing** and writes **nothing** when the run cannot be recovered safely: a different
campaign or workspace, a key whose fingerprint is not the run's, or a leftover container that
cannot be confirmed gone. The host check runs first (D1 line 174)."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from bench.backends import CLIENT_ENV_KEYS, Runner, host_check
from bench.budget import Budget, fingerprint
from bench.leak import leak_stop, quarantine, scan_for_key
from bench.proxy_factory import close_run, settle_open_full, write_run_stop


class RecoveryRefused(Exception):
    """The open run cannot be recovered with what was given; nothing was written."""


def _docker_env() -> dict[str, str]:
    """The explicit docker-client environment (same `CLIENT_ENV_KEYS` subset the backend uses):
    `PATH` so the CLI resolves, plus `DOCKER_HOST`/`DOCKER_CONTEXT`/… so it reaches the right
    daemon. An empty env would leave ``docker`` unfound and refuse every recovery on a real host."""
    return {k: os.environ[k] for k in CLIENT_ENV_KEYS if k in os.environ}


def _confirm_container_gone(runner: Runner, key_id: str) -> None:
    """Remove any leftover container of this run's key and confirm none remains (else refuse,
    having written nothing to the journal)."""
    label = f"label=tsb.key={key_id}"
    env = _docker_env()
    listed = runner(["docker", "ps", "-aq", "--filter", label], env, 300.0)
    ids = [line for line in listed.stdout.split() if line]
    if listed.returncode != 0:
        raise RecoveryRefused(f"docker ps failed ({listed.returncode}); not recovering")
    if ids:
        runner(["docker", "rm", "-f", *ids], env, 300.0)
    left = runner(["docker", "ps", "-aq", "--filter", label], env, 300.0)
    if left.returncode != 0 or [line for line in left.stdout.split() if line]:
        raise RecoveryRefused(f"a container of {key_id!r} could not be confirmed gone")


def recover_open_run(
    budget: Budget, run_id: str, *, key: str, workspace: Path, runner: Runner
) -> None:
    """Finish a run left open by a crash/hand-over, with the real ``key`` (spec D1). Refuses
    (writes nothing) a closed/unknown run, a workspace that is not this campaign's, a key whose
    fingerprint is not the run's, or a container that cannot be confirmed gone."""
    host_check(runner)  # D1 line 174: before anything is written
    state = budget.view()
    run = state.runs.get(run_id)
    if run is None or run.closed:
        raise RecoveryRefused(f"no open run {run_id!r} to recover")
    campaign = state.campaigns[run.budget_id]
    if campaign.workspace_sha256 != hashlib.sha256(str(workspace).encode("utf-8")).hexdigest():
        raise RecoveryRefused("the workspace is not this campaign's; not recovering")
    if fingerprint(state.salt, key) != run.fingerprint:
        raise RecoveryRefused("the key's fingerprint is not this run's; not recovering")
    _confirm_container_gone(runner, run.key_id)
    # from here the writes mirror DockerBackend._teardown, reusing the shared helpers
    settle_open_full(budget, run_id, reason="crash")
    run_dir = workspace / run.run_dir
    scan = scan_for_key([run_dir], key)
    reason, fp = leak_stop(scan, run.fingerprint)
    if reason is not None:
        write_run_stop(budget, run_id, reason, fingerprint=fp)  # idempotent: reuses the run's stop
        quarantine(run_dir, scan.hits, key)
    close_run(budget, run_id)
