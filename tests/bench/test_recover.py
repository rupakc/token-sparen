"""Same-run crash recovery for the E4 proxy (proxy backend, Task 6; spec D1)."""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from bench import backends as bk
from bench import budget as bd
from bench import leak as lk
from bench import recover as rc

KEY = "sk-ant-api" + "A1b2C3d4" * 4  # synthetic, never a real credential
OTHER_KEY = "sk-ant-api" + "Z9y8X7w6" * 4
OAT = "sk-ant-oat01-" + "Q" * 40  # an other-leak token (not the key)
_n = 0


def _nid() -> str:
    global _n
    _n += 1
    return f"{_n:032x}"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _cp(out: str = "", rc_: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["docker"], rc_, out, "")


def _runner(*, containers: str = "", sticky: bool = False, ps_rc: int = 0) -> Any:
    state: dict[str, Any] = {"ids": containers, "calls": []}

    def run(argv: list[str], env: Any, timeout: float | None) -> subprocess.CompletedProcess[str]:
        state["calls"].append((list(argv), dict(env)))
        if argv[1] == "context":
            return _cp("unix:///var/run/docker.sock\n")
        if argv[1] == "info":
            return _cp("Docker Desktop\n")
        if argv[1] == "ps":
            return _cp(state["ids"], ps_rc)
        if argv[1:3] == ["rm", "-f"] and not sticky:
            state["ids"] = ""
        return _cp("")

    run.state = state  # type: ignore[attr-defined]
    return run


@pytest.fixture
def ok_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bk.platform, "system", lambda: "Darwin")
    monkeypatch.delenv("DOCKER_HOST", raising=False)


def _open_run(
    tmp_path: Path, *, key: str = KEY, reserve: int = 0, pre_leak_stop: bool = False
) -> tuple[bd.Budget, str, Path]:
    """A journal with an OPEN run (run_open, optional open reservation), as a crash leaves it."""
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    parent = tmp_path / f"j{_nid()}"
    parent.mkdir()
    budget = bd.Budget.create(parent, clock=lambda: 1.0)
    salt = budget.view().salt
    bid, run_id = _nid(), _nid()

    def put(rec: dict[str, Any]) -> None:
        budget.write(lambda _s, rec=rec: rec)  # type: ignore[misc]

    put({"kind": "init", "budget_id": bid, "campaign": "m5", "workspace": str(workspace),
         "workspace_sha256": _sha(str(workspace))})  # fmt: skip
    put({"kind": "authorise", "budget_id": bid, "scope": "smoke-screening", "cap": 10**15,
         "r": 10**12, "provider_limit": 10**18, "price_date": "2026-11-30",
         "price_sha256": _sha("p"), "policy_sha256": _sha("q"), "global_inference": True,
         "no_priority_tier": True})  # fmt: skip
    put({"kind": "run_open", "budget_id": bid, "run_id": run_id, "scope": "smoke-screening",
         "key_id": "m5/screening/baseline/0/x", "attempt": 1, "run_dir": "runs/a1",
         "r": 10**12, "m": 10**11, "rehearsal_id": _sha("re"),
         "fingerprint": bd.fingerprint(salt, key)})  # fmt: skip
    if reserve:
        put({"kind": "reserve", "budget_id": bid, "run_id": run_id, "request_id": _nid(),
             "model": "claude-x", "amount": reserve})  # fmt: skip
    if pre_leak_stop:
        put({"kind": "stop", "budget_id": bid, "stop_id": _nid(), "run_id": run_id,
             "reason": "key_leak", "fingerprint": bd.fingerprint(salt, key)})  # fmt: skip
    (workspace / "runs" / "a1").mkdir(parents=True, exist_ok=True)
    return budget, run_id, workspace


def test_recover_settles_scans_and_closes_a_clean_run(tmp_path: Path, ok_host: None) -> None:
    budget, run_id, ws = _open_run(tmp_path, reserve=5000)
    rc.recover_open_run(budget, run_id, key=KEY, workspace=ws, runner=_runner())
    run = budget.view().runs[run_id]
    assert run.closed and not run.reservations  # the open reservation was settled in full
    assert run.estimated == 5000  # as `estimated` (a crash charge)
    assert not run.stops  # a clean scan writes no stop
    assert budget.view().retired == frozenset()


def test_recover_key_leak_quarantines_stops_and_retires(tmp_path: Path, ok_host: None) -> None:
    budget, run_id, ws = _open_run(tmp_path)
    (ws / "runs" / "a1" / "leak.txt").write_text("see " + KEY, encoding="utf-8")
    rc.recover_open_run(budget, run_id, key=KEY, workspace=ws, runner=_runner())
    state = budget.view()
    assert "key_leak" in state.runs[run_id].stops and state.runs[run_id].closed
    assert bd.fingerprint(state.salt, KEY) in state.retired
    assert not (ws / "runs" / "a1" / "leak.txt").exists()  # quarantined
    assert (ws / "runs" / "a1" / lk.QUARANTINE_MARKER).exists()


def test_recover_other_leak_does_not_retire(tmp_path: Path, ok_host: None) -> None:
    budget, run_id, ws = _open_run(tmp_path)
    (ws / "runs" / "a1" / "oat.txt").write_text(OAT, encoding="utf-8")
    rc.recover_open_run(budget, run_id, key=KEY, workspace=ws, runner=_runner())
    state = budget.view()
    assert "other_leak" in state.runs[run_id].stops and state.runs[run_id].closed
    assert state.retired == frozenset()


def test_recover_host_check_runs_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bk.platform, "system", lambda: "Linux")
    budget, run_id, ws = _open_run(tmp_path, reserve=5000)
    with pytest.raises(bk.BackendError):
        rc.recover_open_run(budget, run_id, key=KEY, workspace=ws, runner=_runner())
    assert not budget.view().runs[run_id].closed  # nothing written


def test_recover_refuses_a_wrong_workspace(tmp_path: Path, ok_host: None) -> None:
    budget, run_id, ws = _open_run(tmp_path)
    other = tmp_path / "elsewhere"
    other.mkdir()
    with pytest.raises(rc.RecoveryRefused, match="workspace"):
        rc.recover_open_run(budget, run_id, key=KEY, workspace=other, runner=_runner())
    assert not budget.view().runs[run_id].closed


def test_recover_refuses_a_wrong_key(tmp_path: Path, ok_host: None) -> None:
    budget, run_id, ws = _open_run(tmp_path)
    with pytest.raises(rc.RecoveryRefused, match="fingerprint"):
        rc.recover_open_run(budget, run_id, key=OTHER_KEY, workspace=ws, runner=_runner())
    assert not budget.view().runs[run_id].closed


def test_recover_refuses_a_surviving_container(tmp_path: Path, ok_host: None) -> None:
    budget, run_id, ws = _open_run(tmp_path)
    runner = _runner(containers="survivor\n", sticky=True)  # rm does not remove it
    with pytest.raises(rc.RecoveryRefused, match="confirmed gone"):
        rc.recover_open_run(budget, run_id, key=KEY, workspace=ws, runner=runner)
    assert not budget.view().runs[run_id].closed  # nothing written


def test_recover_a_crash_after_a_key_leak_stop_reuses_the_stop(
    tmp_path: Path, ok_host: None
) -> None:
    # the key already retired by the earlier stop; recovery with that same key still finishes
    budget, run_id, ws = _open_run(tmp_path, pre_leak_stop=True)
    (ws / "runs" / "a1" / "leak.txt").write_text(KEY, encoding="utf-8")
    first_stop = budget.view().runs[run_id].stops["key_leak"]
    rc.recover_open_run(budget, run_id, key=KEY, workspace=ws, runner=_runner())
    state = budget.view()
    assert state.runs[run_id].closed
    assert state.runs[run_id].stops["key_leak"] == first_stop  # no second stop for the same reason
    assert bd.fingerprint(state.salt, KEY) in state.retired


def test_recover_gives_docker_a_resolvable_client_env(tmp_path: Path, ok_host: None) -> None:
    # regression: the container-confirmation docker calls must carry PATH (and the client env),
    # not an empty env, or `docker` is unfound on a real host and recovery wrongly refuses
    budget, run_id, ws = _open_run(tmp_path, reserve=5000)
    runner = _runner()
    rc.recover_open_run(budget, run_id, key=KEY, workspace=ws, runner=runner)
    docker_ops = [(argv, env) for argv, env in runner.state["calls"] if argv[1] in ("ps", "rm")]
    assert docker_ops, "recovery ran no container-confirmation docker call"
    assert all("PATH" in env or not os.environ.get("PATH") for _argv, env in docker_ops)
