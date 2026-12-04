"""Resumable E4 scheduler (M5 Task 7): order, retries, breaker, quota, disk, images, resume.

No Docker and no ``claude``: `ScriptBackend` plays a backend in-process (its learner state is a
``history`` file listing the tasks it has seen, so a wrong carried state is visible), and one
end-to-end test drives `bench.backends.FakeBackend`.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from bench import arms as am
from bench import backends as bk
from bench import budget as bd
from bench import freeze as fz
from bench import ledger as lg
from bench import quota as qt
from bench import scheduler as sc
from bench import tasks as tk
from bench.patch import PATCH_FILE, write_patch_file
from bench.streamjson import RateLimit, RunMetrics, parse_stream

H = 3600.0
T0 = 1_000_000.0
STATE = "st"
TASKS = {
    t.instance_id: replace(t, image=f"img-{t.instance_id}:latest") for t in tk.FAKE_TASKS
}  # alpha-1, alpha-2, beta-1, beta-2 (two repos, commit order 1 then 2)


def _arm(name: str, state: str = "stream") -> am.Arm:
    return am.Arm(
        name=name,
        kind="baseline",
        state=state,  # type: ignore[arg-type]
        state_paths=(STATE,) if state == "stream" else (),
        append_system_prompt=None,
        uses_frozen_plugin=False,
        install=(),
        wrapper=(),
        env={},
        ts_config={},
        liveness="none",
        patch_excludes=(),
    )


ARMS = {"a": _arm("a"), "b": _arm("b"), "c": _arm("c", "none")}


class Clock:
    def __init__(self) -> None:
        self.t = T0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s


class Crash(BaseException):
    """A simulated process crash (not an Exception: nothing in the scheduler may swallow it)."""


Plan = Callable[[bk.RunRequest], "str | bk.RunOutcome"]


class ScriptBackend:
    def __init__(
        self,
        plan: Plan | None = None,
        *,
        disk: Callable[[], float] | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.plan = plan or (lambda _r: "ok/success")
        self.disk = disk or (lambda: 1000.0)
        self.clock = clock
        self.events: list[tuple[str, str]] = []
        self.calls: list[bk.RunRequest] = []
        self.histories: dict[str, list[str]] = {}  # key id -> state_in history at run time

    def reap(self, campaign: str) -> int:
        self.events.append(("reap", campaign))
        return 0

    def ensure_image(self, image: str) -> None:
        self.events.append(("ensure", image))

    def remove_image(self, image: str) -> None:
        self.events.append(("remove", image))

    def free_disk_gb(self) -> float:
        return self.disk()

    def run(self, req: bk.RunRequest) -> bk.RunOutcome:
        self.calls.append(req)
        self.events.append(("run", req.key_id))
        hist_file = req.state_in / STATE / "history"
        history = hist_file.read_text(encoding="utf-8").split() if hist_file.exists() else []
        self.histories[req.key_id] = history
        req.run_dir.mkdir(parents=True, exist_ok=False)
        out = req.run_dir / "state-out" / STATE
        out.mkdir(parents=True)
        (out / "history").write_text(" ".join([*history, req.task.instance_id]), encoding="utf-8")
        write_patch_file(req.run_dir / PATCH_FILE, f"patch {req.key_id}\n")
        planned = self.plan(req)
        if self.clock is not None:
            self.clock.t += 60.0
        if isinstance(planned, bk.RunOutcome):
            return planned
        status, sub = planned.split("/")
        graded = status in ("ok", "agent_fail")
        metrics = RunMetrics(model="claude-test-1", claude_code_version="9.9.9")
        patch = f"patch {req.key_id}\n" if graded else ""
        state = req.run_dir / "state-out" if graded else None
        return bk.RunOutcome((status, sub), metrics, patch, state, 1.5, [])  # type: ignore[arg-type]


def _ledger(
    tmp: Path, *, plugin_hash: str = "h" * 64, readings: bool = True, model: str = "sonnet"
) -> lg.Ledger:
    header = {
        "campaign": "c1",
        "stage": "screening",
        "harness_commit": "0" * 40,
        "plugin_hash": plugin_hash,
        "plugin_ref": "v0.5.0-screen1",
        "pins": {},
        "model": model,
        "claude_code_version": "9.9.9",
    }
    led = lg.Ledger(tmp / "ledger.jsonl", header=header)
    if readings:
        _owner(led, weekly=10.0, five=10.0)
    return led


def _account(led: lg.Ledger) -> qt.Account:
    return qt.Account(led.path.parent / "account")  # tests never touch the real bench state


def _owner(
    led: lg.Ledger,
    *,
    weekly: float,
    five: float,
    at: float = T0 - 60,
    five_resets: float | None = T0 + 2 * H,
    weekly_resets: float = T0 + 72 * H,
) -> None:
    for kind, pct, resets in (("weekly", weekly, weekly_resets), ("five_hour", five, five_resets)):
        reading = qt.QuotaReading(at, "owner", kind, pct, resets)  # type: ignore[arg-type]
        _account(led).record_reading(reading, now=at)


class Grades:
    def __init__(self, backend: ScriptBackend | None = None) -> None:
        self.backend = backend
        self.graded: list[tuple[str, list[str]]] = []
        self.gold_ok: list[frozenset[str]] = []

    def __call__(
        self, ledger: lg.Ledger, *, stage: str, instance_id: str, gold_ok: Any = frozenset()
    ) -> None:
        self.gold_ok.append(frozenset(gold_ok))
        keys = sorted(r.key for r in ledger.final_runs(stage) if r.instance_id == instance_id)
        self.graded.append((instance_id, keys))
        if self.backend is not None:
            self.backend.events.append(("grade", instance_id))


def _keys(arms: Sequence[str] = ("a", "b"), seeds: Sequence[int] = (0,)) -> list[lg.RunKey]:
    streams = tk.streams(list(TASKS.values()))
    return sc.plan_order(streams, arms, seeds, campaign="c1", stage="screening", shuffle_seed=7)


def _run(
    tmp: Path,
    backend: Any,
    keys: Sequence[lg.RunKey],
    led: lg.Ledger | None = None,
    *,
    clock: Clock | None = None,
    grader: Any = None,
    wait: bool = False,
    keep: frozenset[str] = frozenset(),
    frozen: fz.FrozenPlugin | None = None,
    tasks: Mapping[str, tk.Task] = TASKS,
    account: Path | None = None,
    **extra: Any,
) -> sc.CampaignStatus:
    clock = clock or Clock()
    led = led or _ledger(tmp)
    return sc.run_campaign(
        keys,
        backend=backend,
        ledger=led,
        arms={**ARMS, **am.load_arms()},
        tasks=tasks,
        workspace=tmp,
        frozen=frozen,
        grader=grader or Grades(),
        keep_images=keep,
        clock=clock,
        sleep=clock.sleep,
        wait=wait,
        account=account or led.path.parent / "account",
        **extra,
    )


def test_real_campaign_refused_on_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    docker = bk.DockerBackend(tmp_path / "toolchain", tmp_path / "templates", environ={})
    monkeypatch.setattr(sc, "_HOST_OS", "nt")
    with pytest.raises(sc.UnsupportedHost, match="macOS or Linux"):
        _run(tmp_path / "w", docker, _keys())
    assert not (tmp_path / "w" / "state-empty").exists()  # refused before any campaign work
    sc.require_benchmark_host(ScriptBackend())  # the fake backend runs on Windows
    monkeypatch.setattr(sc, "_HOST_OS", "posix")
    sc.require_benchmark_host(docker)


def _ends(led: lg.Ledger) -> list[dict[str, Any]]:
    return [r for r in led.records() if r["kind"] == "end"]


def _final_history(tmp: Path, led: lg.Ledger, key: lg.RunKey) -> list[str]:
    final = led.final(key)
    assert final is not None
    return (tmp / final["run_dir"] / "state-out" / STATE / "history").read_text().split()


# --- order ---------------------------------------------------------------------------------


def test_arms_alternate_within_blocks() -> None:
    keys = _keys(arms=("a", "b", "c"), seeds=(0, 1))
    blocks = [keys[i : i + 6] for i in range(0, len(keys), 6)]
    assert [b[0].instance_id for b in blocks] == [
        "fake__alpha-1",
        "fake__beta-1",
        "fake__alpha-2",
        "fake__beta-2",
    ]
    for block in blocks:
        assert len({k.instance_id for k in block}) == 1  # a task's runs are back to back
        assert sorted((k.arm, k.seed) for k in block) == sorted(
            (a, s) for a in ("a", "b", "c") for s in (0, 1)
        )
    orders = {tuple((k.arm, k.seed) for k in b) for b in blocks}
    assert len(orders) > 1  # seeded permutation per block, not a fixed arm order
    assert keys == _keys(arms=("a", "b", "c"), seeds=(0, 1))
    other = sc.plan_order(
        tk.streams(list(TASKS.values())),
        ("a", "b", "c"),
        (0, 1),
        campaign="c1",
        stage="screening",
        shuffle_seed=8,
    )
    assert other != keys and sorted(k.id for k in other) == sorted(k.id for k in keys)


def test_stream_order_respected(tmp_path: Path) -> None:
    backend = ScriptBackend()
    keys = list(reversed(_keys()))
    assert _run(tmp_path, backend, keys) == "complete"
    seen = [(r.arm.name, r.task.instance_id) for r in backend.calls]
    for arm in ("a", "b"):
        for repo in ("alpha", "beta"):
            order = [iid for a, iid in seen if a == arm and repo in iid]
            assert order == [f"fake__{repo}-1", f"fake__{repo}-2"]
    second = lg.RunKey("c1", "screening", "a", 0, "fake__alpha-2")
    assert backend.histories[second.id] == ["fake__alpha-1"]  # state carried in commit order


def test_task_runs_back_to_back_then_graded_and_image_removed(tmp_path: Path) -> None:
    backend = ScriptBackend()
    grades = Grades(backend)
    assert _run(tmp_path, backend, _keys(), grader=grades) == "complete"
    ev = [e for e in backend.events if e[0] != "reap"]
    blocks: list[list[tuple[str, str]]] = []
    for e in ev:
        if e[0] == "ensure":
            blocks.append([])
        blocks[-1].append(e)
    assert len(blocks) == 4
    for block in blocks:
        iid = block[0][1].removeprefix("img-").removesuffix(":latest")
        kinds = [k for k, _ in block]
        assert kinds == ["ensure", "run", "run", "grade", "remove"]
        assert all(iid in v for _, v in block)
    assert [len(keys) for _, keys in grades.graded] == [2, 2, 2, 2]
    assert backend.events[0] == ("reap", "c1")


def test_kept_images_survive(tmp_path: Path) -> None:
    backend = ScriptBackend()
    keep = frozenset({"img-fake__alpha-1:latest"})
    assert _run(tmp_path, backend, _keys(), keep=keep) == "complete"
    removed = {v for k, v in backend.events if k == "remove"}
    assert removed == {f"img-{i}:latest" for i in TASKS} - keep


# --- resume --------------------------------------------------------------------------------


def test_rerun_skips_final_keys(tmp_path: Path) -> None:
    led = _ledger(tmp_path)
    grades = Grades()
    assert _run(tmp_path, ScriptBackend(), _keys(), led, grader=grades) == "complete"
    again = ScriptBackend()
    assert _run(tmp_path, again, _keys(), led, grader=grades) == "complete"
    assert again.calls == []
    assert len(grades.graded) == 4  # graded blocks are not graded again
    assert len(_ends(led)) == 8


def test_resume_after_crash_reruns_from_promoted_state(tmp_path: Path) -> None:
    led = _ledger(tmp_path)
    crash_key = lg.RunKey("c1", "screening", "a", 0, "fake__alpha-2")

    def plan(req: bk.RunRequest) -> str:
        if req.key_id == crash_key.id:
            raise Crash  # after writing a half state-out: must never be promoted
        return "ok/success"

    with pytest.raises(Crash):
        _run(tmp_path, ScriptBackend(plan), _keys(), led)
    assert led.final(crash_key) is None
    resumed = ScriptBackend()
    assert _run(tmp_path, resumed, _keys(), led) == "complete"
    assert [r.key_id for r in resumed.calls][0] == crash_key.id
    assert resumed.calls[0].attempt == 2  # a fresh container name and run dir
    assert resumed.histories[crash_key.id] == ["fake__alpha-1"]
    assert _final_history(tmp_path, led, crash_key) == ["fake__alpha-1", "fake__alpha-2"]
    assert led.infra_attempts(crash_key) == 0  # a crash of the scheduler is not the run's fault


def test_crash_between_end_and_promotion_promotes_on_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    led = _ledger(tmp_path)
    real = sc.promote_state
    first = lg.RunKey("c1", "screening", "a", 0, "fake__alpha-1")

    def boom(*args: Any, **kwargs: Any) -> Path:
        if kwargs.get("key", args[1] if len(args) > 1 else None) == first:
            raise Crash
        return real(*args, **kwargs)

    monkeypatch.setattr(sc, "promote_state", boom)
    with pytest.raises(Crash):
        _run(tmp_path, ScriptBackend(), _keys(), led)
    assert led.final(first) is not None
    monkeypatch.setattr(sc, "promote_state", real)
    resumed = ScriptBackend()
    assert _run(tmp_path, resumed, _keys(), led) == "complete"
    assert first.id not in [r.key_id for r in resumed.calls]  # never run twice
    second = lg.RunKey("c1", "screening", "a", 0, "fake__alpha-2")
    assert resumed.histories[second.id] == ["fake__alpha-1"]


def _pred(key: lg.RunKey) -> lg.RunKey | None:
    task = TASKS[key.instance_id]
    chain = tk.streams(list(TASKS.values()))[task.repo]
    i = [t.instance_id for t in chain].index(key.instance_id)
    return replace(key, instance_id=chain[i - 1].instance_id) if i else None


SITES = ("run", "promote", "grade", "append")


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    crashes=st.lists(st.tuples(st.integers(0, 14), st.sampled_from(SITES)), max_size=5),
    infra=st.dictionaries(st.integers(1, 16), st.sampled_from(["api", "load", "auth"]), max_size=5),
    invalidations=st.lists(st.tuples(st.integers(0, 8), st.integers(0, 7)), max_size=3),
)
def test_crash_resume_property(
    crashes: list[tuple[int, str]],
    infra: dict[int, str],
    invalidations: list[tuple[int, int]],
) -> None:
    """Crashes anywhere (in a run, in promotion, in grading, mid-append leaving a torn line),
    typed infra failures and operator invalidations: resuming until complete gives a final for
    every runnable key, every run started from the state of the latest valid attempt of its
    predecessor at that moment, no final key ever rerun, unique attempts and container names,
    and every task graded. (Budget/pace gating is not exercised here; D7 removed the quota
    per-window cap — rate handling has its own tests.)"""
    with tempfile.TemporaryDirectory() as tmp_s:
        tmp = Path(tmp_s)
        clock = Clock()
        led = _ledger(tmp)
        counter = dict.fromkeys(SITES, 0)
        pending = sorted(crashes)
        active = {"on": False}
        calls = {"n": 0}
        runs: list[tuple[str, int, list[str]]] = []

        def hit(where: str) -> bool:
            if not active["on"]:
                return False
            n = counter[where]
            counter[where] += 1
            for i, c in enumerate(pending):
                if c == (n, where):
                    del pending[i]
                    return True
            return False

        def plan(req: bk.RunRequest) -> str:
            hist = req.state_in / STATE / "history"
            history = hist.read_text().split() if hist.exists() else []
            runs.append((req.key_id, req.attempt, history))
            out = req.run_dir / "state-out" / STATE / "history"  # unique per attempt
            out.write_text(" ".join([*history, f"{req.task.instance_id}#a{req.attempt}"]))
            if hit("run"):
                raise Crash
            calls["n"] += 1
            sub = infra.get(calls["n"])
            return f"infra_fail/{sub}" if sub else "ok/success"

        real_promote, real_ledger_write, real_quota_write = (
            sc.promote_state,
            lg._write_line,
            qt._write_line,
        )

        def promote(*args: Any, **kwargs: Any) -> Path:
            if hit("promote"):
                raise Crash
            return real_promote(*args, **kwargs)

        def torn(path: Path, doc: Mapping[str, Any]) -> None:
            if hit("append"):
                line = json.dumps(doc).encode()
                with path.open("ab") as fh:
                    fh.write(line[: len(line) // 2])
                raise Crash
            real_ledger_write(path, doc)

        grades = Grades()

        def grade(ledger: lg.Ledger, *, stage: str, instance_id: str, **_kw: Any) -> None:
            if hit("grade"):
                raise Crash
            grades(ledger, stage=stage, instance_id=instance_id)

        keys = _keys()
        sc.promote_state = promote  # type: ignore[assignment]
        lg._write_line = torn  # type: ignore[assignment]
        qt._write_line = torn  # type: ignore[assignment]
        try:
            status: str | None = None
            for it in range(80):
                for when, idx in invalidations:
                    if when == it and led.final(keys[idx]) is not None:
                        led.invalidate(keys[idx], reason="operator")
                backend = ScriptBackend(plan, clock=clock)
                finals_before = {k.id for k in keys if led.final(k) is not None}
                active["on"] = True
                try:
                    status = _run(tmp, backend, keys, led, grader=grade, clock=clock, wait=True)
                except Crash:
                    status = None
                finally:
                    active["on"] = False
                assert not finals_before & {r.key_id for r in backend.calls}
                if status == "complete" and not any(w > it for w, _ in invalidations):
                    break
        finally:
            sc.promote_state = real_promote  # type: ignore[assignment]
            lg._write_line = real_ledger_write  # type: ignore[assignment]
            qt._write_line = real_quota_write  # type: ignore[assignment]
        assert status == "complete"
        records = led.records()
        for key in keys:
            assert led.unrunnable(key) or led.final(key) is not None
        # every run started from the latest valid final attempt of its predecessor
        starts = {
            (r["key"], r["attempt"]): i for i, r in enumerate(records) if r["kind"] == "start"
        }
        for key_id, attempt, history in runs:
            prefix_ends = led._ends(records[: starts[(key_id, attempt)]])
            expect: list[str] = []
            pred = _pred(lg.RunKey.from_id(key_id))
            while pred is not None:
                final = lg._final_of(prefix_ends.get(pred.id, []))
                if final is not None:
                    out = tmp / final["run_dir"] / "state-out" / STATE / "history"
                    expect = out.read_text().split()
                    break
                pred = _pred(pred)
            assert history == expect, (key_id, attempt)
        started = [r for r in records if r["kind"] == "start"]
        assert len({(r["key"], r["attempt"]) for r in started}) == len(started)
        assert len({r["container"] for r in started}) == len(started)
        assert {iid for iid, _ in grades.graded} == set(TASKS)


# --- typed failures ------------------------------------------------------------------------


def test_rate_failure_without_wait_pauses_rate(tmp_path: Path) -> None:
    led = _ledger(tmp_path)
    backend = ScriptBackend(lambda req: "infra_fail/rate")
    clock = Clock()
    status = _run(tmp_path, backend, _keys(), led, clock=clock)
    assert status == "paused_rate" and len(backend.calls) == 1 and clock.sleeps == []


def test_third_consecutive_rate_failure_pauses_even_with_wait(tmp_path: Path) -> None:
    led = _ledger(tmp_path)
    backend = ScriptBackend(lambda req: "infra_fail/rate")  # always rate, across keys
    clock = Clock()
    status = _run(tmp_path, backend, _keys(("a", "b"), (0, 1)), led, clock=clock, wait=True)
    assert status == "paused_rate"
    assert len(clock.sleeps) == sc.MAX_CONSECUTIVE_RATE - 1  # slept before the 2nd and 3rd


def test_a_non_rate_status_resets_the_rate_counter(tmp_path: Path) -> None:
    led = _ledger(tmp_path)
    calls = {"n": 0}

    def plan(req: bk.RunRequest) -> str:
        calls["n"] += 1
        # rate on calls 1,2,4,5: a success at call 3 resets the counter, so call 4 never makes
        # the third rate in a row. Without the reset, call 4 would be the 3rd -> paused_rate.
        return "infra_fail/rate" if calls["n"] in (1, 2, 4, 5) else "ok/success"

    backend = ScriptBackend(plan)
    keys = _keys(("a", "b"), (0, 1))
    assert _run(tmp_path, backend, keys, led, clock=Clock(), wait=True) == "complete"


def test_rate_requeues_without_attempt(tmp_path: Path) -> None:
    clock = Clock()
    key = _keys()[0]
    seen: list[str] = []

    def plan(req: bk.RunRequest) -> bk.RunOutcome | str:
        seen.append(req.key_id)
        if len(seen) == 1:
            rl = RateLimit("rejected", "five_hour", clock.t + 600, None)
            m = RunMetrics(rate_limits=[rl])
            return bk.RunOutcome(("infra_fail", "rate"), m, "", None, 1.0, [])
        return "ok/success"

    led = _ledger(tmp_path)
    assert _run(tmp_path, ScriptBackend(plan), _keys(), led, clock=clock, wait=True) == "complete"
    assert seen[0] == key.id and seen.count(key.id) == 2  # re-queued in its block
    assert led.infra_attempts(key) == 0
    assert clock.sleeps and clock.sleeps[0] >= 600 - 60
    statuses = [e["sub"] for e in _ends(led) if e["key"] == key.id]
    assert statuses == ["rate", "success"]


def test_infra_never_graded_and_unrunnable_after_three(tmp_path: Path) -> None:
    bad = lg.RunKey("c1", "screening", "a", 0, "fake__alpha-1")

    def plan(req: bk.RunRequest) -> str:
        return "infra_fail/load" if req.key_id == bad.id else "ok/success"

    led = _ledger(tmp_path)
    keys = [bad, *[k for k in _keys(arms=("a", "b", "c")) if k != bad]]
    grades = Grades()
    backend = ScriptBackend(plan)
    status = _run(tmp_path, backend, keys, led, grader=grades)
    assert status == "complete"
    assert [r.key_id for r in backend.calls].count(bad.id) == 6  # 3 + one one-sided round
    assert [r.attempt for r in backend.calls if r.key_id == bad.id] == [1, 2, 3, 4, 5, 6]
    assert led.unrunnable(bad) and led.final(bad) is None
    for _, graded_keys in grades.graded:
        assert bad.id not in graded_keys
    # infra failures never promote: the stream's next task starts from the empty state
    nxt = lg.RunKey("c1", "screening", "a", 0, "fake__alpha-2")
    assert backend.histories[nxt.id] == []


def test_breaker_pauses_after_consecutive_infra_fails(tmp_path: Path) -> None:
    led = _ledger(tmp_path)
    backend = ScriptBackend(lambda _r: "infra_fail/docker")
    status = _run(tmp_path, backend, _keys(), led)
    assert status == "paused_breaker" and sc.EXIT_CODES[status] == 6
    assert len(backend.calls) == 3
    assert [r["reason"] for r in led.records() if r["kind"] == "pause"] == ["breaker"]


def test_breaker_counts_only_consecutive_non_rate_non_disk() -> None:
    br = sc.Breaker()
    assert not br.record(("infra_fail", "api"))
    assert not br.record(("infra_fail", "rate"))
    assert not br.record(("infra_fail", "disk"))
    assert not br.record(("infra_fail", "load"))
    assert not br.record(("ok", "success"))  # resets
    assert not br.record(("infra_fail", "api"))
    assert not br.record(("infra_fail", "unknown"))
    assert br.record(("infra_fail", "proxy"))
    assert sc.Breaker(limit=1).record(("infra_fail", "docker"))
    same = sc.Breaker()
    assert not any(same.record(("infra_fail", "load"), "k1") for _ in range(5))  # one key
    assert not same.record(("infra_fail", "load"), "k2")
    assert same.record(("infra_fail", "load"), "k3")


@pytest.mark.parametrize(("sub", "expect"), [("auth", "stopped_auth"), ("leak", "stopped_leak")])
def test_auth_stops_immediately(tmp_path: Path, sub: str, expect: str) -> None:
    backend = ScriptBackend(lambda _r: f"infra_fail/{sub}")
    status = _run(tmp_path, backend, _keys())
    assert status == expect and len(backend.calls) == 1
    assert sc.EXIT_CODES[status] == {"auth": 7, "leak": 8}[sub]


def test_backend_error_is_an_infra_docker_failure(tmp_path: Path) -> None:
    def plan(req: bk.RunRequest) -> str:
        raise bk.BackendError("another bench container is running")

    led = _ledger(tmp_path)
    assert _run(tmp_path, ScriptBackend(plan), _keys(), led) == "paused_breaker"
    assert {(e["status"], e["sub"]) for e in _ends(led)} == {("infra_fail", "docker")}


# --- quota, disk, plugin -------------------------------------------------------------------


def test_disk_floor_pauses_without_breaker(tmp_path: Path) -> None:
    led = _ledger(tmp_path)
    readings = iter([1000.0, 1000.0, 10.0])
    backend = ScriptBackend(lambda _r: "infra_fail/api", disk=lambda: next(readings, 10.0))
    status = _run(tmp_path, backend, _keys(), led)
    assert status == "paused_disk" and sc.EXIT_CODES[status] == 10
    assert len(backend.calls) == 2  # two infra fails, then the floor: not a breaker trip
    (pause,) = [r for r in led.records() if r["kind"] == "pause"]
    assert (pause["reason"], pause["status"], pause["sub"]) == ("disk", "infra_fail", "disk")


def test_disk_floor_checked_before_grading(tmp_path: Path) -> None:
    led = _ledger(tmp_path)
    readings = iter([1000.0, 1000.0])
    backend = ScriptBackend(disk=lambda: next(readings, 10.0))
    grades = Grades()
    assert _run(tmp_path, backend, _keys(), led, grader=grades) == "paused_disk"
    assert grades.graded == [] and len(backend.calls) == 2
    assert _run(tmp_path, ScriptBackend(), _keys(), led, grader=grades) == "complete"
    assert grades.graded[0][0] == _keys()[0].instance_id


GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
GIT += ["-c", "commit.gpgSign=false", "-c", "init.defaultBranch=main", "-c", "core.autocrlf=false"]


def _frozen(tmp: Path) -> fz.FrozenPlugin:
    root = tmp / "plugin-src"
    files = {".claude-plugin/plugin.json": b'{"name": "token-sparen"}\n', "hooks/hooks.json": b"{}"}
    for rel, data in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "p"]):
        subprocess.run([*GIT, "-C", str(root), *args], check=True, capture_output=True)
    return fz.freeze(root, "HEAD", tmp / "frozen", dry_run=True)


def test_plugin_change_refuses_run(tmp_path: Path) -> None:
    frozen = _frozen(tmp_path)
    led = _ledger(tmp_path, plugin_hash=frozen.plugin_hash)
    backend = ScriptBackend()
    keys = _keys()
    assert _run(tmp_path, backend, keys[:1], led, frozen=frozen) == "complete"
    assert len(backend.calls) == 1
    start = next(r for r in led.records() if r["kind"] == "start")
    assert start["plugin_hash"] == frozen.plugin_hash
    changed = replace(frozen, plugin_hash="0" * 64)  # the copy no longer matches its hash
    status = _run(tmp_path, backend, keys, led, frozen=changed)
    assert status == "plugin_changed" and sc.EXIT_CODES[status] == 9
    assert len(backend.calls) == 1
    if os.name == "posix":  # the frozen copy itself changes between runs: verify refuses
        target = frozen.path / "hooks" / "hooks.json"
        os.chmod(frozen.path / "hooks", 0o755)
        os.chmod(target, 0o644)
        target.write_bytes(b'{"changed": true}')
        assert _run(tmp_path, backend, keys, led, frozen=frozen) == "plugin_changed"
        assert len(backend.calls) == 1
        reasons = [r["reason"] for r in led.records() if r["kind"] == "pause"]
        assert reasons == ["plugin_changed", "plugin_changed"]
    (tmp_path / "x").mkdir()
    other = _ledger(tmp_path / "x")  # its header names another plugin hash
    assert _run(tmp_path / "x", ScriptBackend(), keys, other, frozen=frozen) == "plugin_changed"


def test_exit_codes() -> None:
    assert sc.EXIT_CODES == {
        "complete": 0,
        "paused_budget": 3,
        "paused_pace": 4,
        "paused_rate": 4,
        "incomplete": 5,
        "paused_breaker": 6,
        "stopped_auth": 7,
        "stopped_leak": 8,
        "plugin_changed": 9,
        "paused_disk": 10,
        "stopped_budget": 12,
        "stopped_proxy": 13,
        "stopped_billing": 14,
    }
    assert "paused_weekly" not in sc.EXIT_CODES and "paused_five_hour" not in sc.EXIT_CODES


def test_unknown_task_or_arm_leaves_campaign_incomplete(tmp_path: Path) -> None:
    keys = [*_keys()[:2], lg.RunKey("c1", "screening", "a", 0, "nope__x-1")]
    assert _run(tmp_path, ScriptBackend(), keys) == "incomplete"


def test_second_scheduler_refused_account_wide(tmp_path: Path) -> None:
    other = tmp_path / "other-workspace"
    other.mkdir()
    account = other / "account"  # where `_ledger(other)` writes the owner readings
    with bd.account_lock(account):  # held by a scheduler of another workspace
        with pytest.raises(sc.SchedulerBusy):
            _run(other, ScriptBackend(), _keys(), account=account)
    assert _run(other, ScriptBackend(), _keys(), _ledger(other), account=account) == "complete"


def test_uncalibrated_stream_events_never_stop_the_campaign(tmp_path: Path) -> None:
    """Review I2: allowed weekly / five-hour events with no calibrated unit are only logged."""

    def plan(req: bk.RunRequest) -> bk.RunOutcome:
        rls = [
            RateLimit("allowed", "weekly", T0 + 50 * H, 0.97),
            RateLimit("allowed_warning", "five_hour", T0 + H, 0.99),
        ]
        m = RunMetrics(model="m", claude_code_version="v", rate_limits=rls)
        return bk.RunOutcome(
            ("ok", "success"), m, f"patch {req.key_id}\n", req.run_dir / "state-out", 1.0, []
        )

    led = _ledger(tmp_path)
    assert _run(tmp_path, ScriptBackend(plan), _keys(), led) == "complete"
    # D7 line 797: the scheduler writes no `quota` ledger records; the events stay in the metrics.
    assert not [r for r in led.records() if r["kind"] == "quota"]
    ends = [r for r in led.records() if r["kind"] == "end"]
    assert ends and all(e["metrics"]["rate_limits"] for e in ends)


def test_invalidated_stream_head_rerun_carries_new_state(tmp_path: Path) -> None:
    """Review I4: the successor takes the state of the latest valid attempt of its
    predecessor, never a stale promotion of an invalidated one."""
    head = lg.RunKey("c1", "screening", "a", 0, "fake__alpha-1")
    led = _ledger(tmp_path)
    assert _run(tmp_path, ScriptBackend(), [head], led) == "complete"
    led.invalidate(head, reason="operator: rerun")

    def plan(req: bk.RunRequest) -> str:
        if req.key_id == head.id:
            out = req.run_dir / "state-out" / STATE / "history"
            out.write_text("NEW", encoding="utf-8")
        return "ok/success"

    backend = ScriptBackend(plan)
    assert _run(tmp_path, backend, _keys(), led) == "complete"
    second = lg.RunKey("c1", "screening", "a", 0, "fake__alpha-2")
    assert backend.histories[second.id] == ["NEW"]


def test_promotion_failure_pauses_incomplete(tmp_path: Path) -> None:
    head = lg.RunKey("c1", "screening", "a", 0, "fake__alpha-1")
    led = _ledger(tmp_path)
    assert _run(tmp_path, ScriptBackend(), [head], led) == "complete"
    final = led.final(head)
    assert final is not None
    import shutil

    shutil.rmtree(tmp_path / "streams")
    shutil.rmtree(tmp_path / final["run_dir"] / "state-out")
    assert _run(tmp_path, ScriptBackend(), _keys(), led) == "incomplete"
    assert [r["reason"] for r in led.records() if r["kind"] == "pause"][-1] == "error"


def test_grader_error_pauses_incomplete(tmp_path: Path) -> None:
    def bad(ledger: lg.Ledger, *, stage: str, instance_id: str, **_kw: Any) -> None:
        raise lg.LedgerError("patch differs from its recorded sha256")

    led = _ledger(tmp_path)
    assert _run(tmp_path, ScriptBackend(), _keys(), led, grader=bad) == "incomplete"


def test_invalidate_regrades_only_its_task(tmp_path: Path) -> None:
    led = _ledger(tmp_path)
    grades = Grades()
    assert _run(tmp_path, ScriptBackend(), _keys(), led, grader=grades) == "complete"
    key = _keys()[0]
    led.invalidate(key, reason="x")
    assert _run(tmp_path, ScriptBackend(), _keys(), led, grader=grades) == "complete"
    assert [iid for iid, _ in grades.graded[4:]] == [key.instance_id]


# --- end to end with the fake backend ------------------------------------------------------


def _fake_env() -> Mapping[str, str]:
    return {k: os.environ[k] for k in ("PATH", "SYSTEMROOT") if k in os.environ}


def test_fake_backend_end_to_end_records_task9_shape(tmp_path: Path) -> None:
    backend = bk.FakeBackend(environ=_fake_env(), scenario=lambda _r: "success")
    led = _ledger(tmp_path, model="claude-sonnet-4-6")  # the fake agent echoes --model
    streams = tk.streams(list(tk.FAKE_TASKS))
    keys = sc.plan_order(
        streams, ("baseline",), (0,), campaign="c1", stage="screening", shuffle_seed=1
    )
    grades = Grades()
    fake_tasks = {t.instance_id: t for t in tk.FAKE_TASKS}
    assert _run(tmp_path, backend, keys, led, grader=grades, tasks=fake_tasks) == "complete"
    ends = _ends(led)
    assert len(ends) == 4
    for end in ends:
        assert end["status"] == "ok" and end["sub"] == "success"
        for field in (
            "key",
            "at",
            "attempt",
            "run_cost",
            "patch_sha256",
            "wall_s",
            "repo",
            "model",
            "claude_code_version",
            "plugin_hash",
            "live",
            "run_dir",
        ):
            assert field in end, field
        assert end["live"] is True and isinstance(end["metrics"], dict)
    runs = led.final_runs("screening")
    assert len(runs) == 4 and all("calc.py" in r.patch for r in runs)
    assert backend.removed == [] or set(backend.removed) == {tk.FAKE_IMAGE}


# --- Task 9 / Task 8 wiring ----------------------------------------------------------------


def test_one_sided_exclusion_rerun_with_bounded_retries(tmp_path: Path) -> None:
    """Task 9 ruling: a single-arm exclusion gets a fresh, bounded round of attempts before it
    stays excluded; the ledger lists it per key with its cause and rounds."""
    bad = lg.RunKey("c1", "screening", "a", 0, "fake__alpha-1")
    led = _ledger(tmp_path, readings=False)
    _owner(led, weekly=0.0, five=10.0)  # 20 runs x 2.5 % projected stay below 60 %
    backend = ScriptBackend(lambda r: "infra_fail/load" if r.key_id == bad.id else "ok/success")
    keys = [bad, *[k for k in _keys(arms=("a", "b", "c")) if k != bad]]
    assert _run(tmp_path, backend, keys, led, one_sided_retries=2) == "complete"
    assert [r.key_id for r in backend.calls].count(bad.id) == 9  # 3 attempts x (1 + 2 rounds)
    (ex,) = led.excluded_after_retries("screening")
    assert ex == {
        "key": bad.id,
        "arm": "a",
        "seed": 0,
        "instance_id": "fake__alpha-1",
        "cause": "load",
        "attempts": 9,
        "retry_rounds": 2,
        "one_sided": True,
    }
    audit = [r for r in led.records() if r["kind"] == "excluded"]
    assert len(audit) == 1 and audit[0]["key"] == bad.id
    assert [r["reason"] for r in led.records() if r["kind"] == "retry"] == ["one_sided"] * 2
    # a rerun of the campaign neither retries again nor duplicates the audit record
    again = ScriptBackend()
    assert _run(tmp_path, again, keys, led, one_sided_retries=2) == "complete"
    assert again.calls == []
    assert len([r for r in led.records() if r["kind"] == "excluded"]) == 1


def test_one_sided_retry_recovers_the_key(tmp_path: Path) -> None:
    bad = lg.RunKey("c1", "screening", "a", 0, "fake__alpha-1")
    seen = {"n": 0}

    def plan(req: bk.RunRequest) -> str:
        if req.key_id != bad.id:
            return "ok/success"
        seen["n"] += 1
        return "infra_fail/api" if seen["n"] <= 3 else "ok/success"

    led = _ledger(tmp_path)
    keys = [bad, *[k for k in _keys(arms=("a", "b", "c")) if k != bad]]
    assert _run(tmp_path, ScriptBackend(plan), keys, led) == "complete"
    assert led.final(bad) is not None and led.excluded_after_retries("screening") == []


def test_task_level_exclusion_is_not_retried(tmp_path: Path) -> None:
    """Every arm of the task fails: a task-level exclusion (dropped), no extra round."""
    led = _ledger(tmp_path)

    def plan(req: bk.RunRequest) -> str:
        return "infra_fail/docker" if req.task.instance_id == "fake__alpha-1" else "ok/success"

    backend = ScriptBackend(plan)
    assert _run(tmp_path, backend, _keys(), led, breaker_limit=100) == "complete"
    excluded = led.excluded_after_retries("screening")
    assert {e["arm"] for e in excluded} == {"a", "b"}
    assert all(not e["one_sided"] and e["retry_rounds"] == 0 for e in excluded)
    assert [r for r in led.records() if r["kind"] == "retry"] == []


def test_gold_ok_reaches_the_grader(tmp_path: Path) -> None:
    """Task 8 ruling N1: the scheduler passes ``gold_ok`` (preflight-passed tasks) through."""
    grades = Grades()
    gold = frozenset({"fake__alpha-1", "fake__beta-1"})
    assert _run(tmp_path, ScriptBackend(), _keys(), grader=grades, gold_ok=gold) == "complete"
    assert grades.gold_ok == [gold] * 4


def test_confirmation_runs_carry_the_plan_hash(tmp_path: Path) -> None:
    """M5 Task 10 ruling N1: no confirmation run without a recorded plan; every confirmation
    start and end carries its hash; a key outside the plan is refused."""
    from bench import stages
    from bench.power import FlipModel, PowerPlan

    base = _ledger(tmp_path / "s")
    acct = tmp_path / "s" / "account"
    led = lg.Ledger(tmp_path / "ledger.jsonl", header=base.header | {"stage": "confirmation"})
    keys = [replace(k, stage="confirmation") for k in _keys()]
    with pytest.raises(stages.PlanError, match="no confirmation plan"):
        _run(tmp_path, ScriptBackend(), keys, led, account=acct)
    assert not [r for r in led.records() if r["kind"] == "start"]
    spec = stages.StageSpec("confirmation", ("a", "b"), (), (0,), "sonnet", tuple(TASKS))
    plan = stages.ConfirmationPlan(
        spec, "powered", PowerPlan(4, 1, 0.9, "powered"), FlipModel(0.1, 0.05, 4, 0.1, 0.2), ()
    )
    recorded = stages.write_plan(led, plan, plugin_version="1.0.0", price_confirmed_on="2026-11-20")
    # 8 confirmation runs exceed the first pace window (cap 4); with --wait the scheduler sleeps
    # into the next five-hour window (cap 8) and finishes (D7 pace).
    status = _run(tmp_path, ScriptBackend(), keys, led, account=acct, clock=Clock(), wait=True)
    assert status == "complete"
    runs = [r for r in led.records() if r["kind"] in ("start", "end")]
    assert len(runs) == 16 and all(r["plan_sha256"] == recorded.sha256 for r in runs)
    assert stages.read_plan(led) == recorded
    # one external anchor per graded task, each on the final chain
    from bench import anchors

    published = anchors.anchors_to_publish(led)
    assert len(published) == 1 + len(TASKS)  # the plan anchor, then one per graded task
    assert published[0]["runs_started"] == 0 and published[-1]["graded_runs"] == 8
    assert anchors.verify_anchors(led, published) == []
    # a key outside the plan is refused; use a fresh ledger (0 graded) so the pace does not
    # pre-empt the membership check at block entry
    led2 = lg.Ledger(tmp_path / "ledger2.jsonl", header=base.header | {"stage": "confirmation"})
    stages.write_plan(led2, plan, plugin_version="1.0.0", price_confirmed_on="2026-11-20")
    outside = [replace(keys[0], arm="c")]
    with pytest.raises(stages.PlanError, match="not in the recorded"):
        _run(tmp_path, ScriptBackend(), outside, led2, account=acct)
    # screening records carry no plan hash
    assert all("plan_sha256" not in r for r in base.records())


def test_confirmation_pace_pauses_without_wait(tmp_path: Path) -> None:
    """D7 pace: without --wait, a confirmation campaign of more than 4 runs pauses with
    paused_pace once the first five-hour window's cap of 4 graded runs is reached."""
    from bench import stages
    from bench.power import FlipModel, PowerPlan

    base = _ledger(tmp_path / "s")
    acct = tmp_path / "s" / "account"
    led = lg.Ledger(tmp_path / "ledger.jsonl", header=base.header | {"stage": "confirmation"})
    keys = [replace(k, stage="confirmation") for k in _keys()]
    spec = stages.StageSpec("confirmation", ("a", "b"), (), (0,), "sonnet", tuple(TASKS))
    plan = stages.ConfirmationPlan(
        spec, "powered", PowerPlan(4, 1, 0.9, "powered"), FlipModel(0.1, 0.05, 4, 0.1, 0.2), ()
    )
    stages.write_plan(led, plan, plugin_version="1.0.0", price_confirmed_on="2026-11-20")
    status = _run(tmp_path, ScriptBackend(), keys, led, account=acct, clock=Clock(), wait=False)
    assert status == "paused_pace"
    graded = sum(1 for r in led.records() if r["kind"] == "end" and r["status"] in lg.GRADED)
    assert graded == 4  # the first window's cap; the rest wait for a later window
    assert [r["reason"] for r in led.records() if r["kind"] == "pause"][-1] == "pace"


def e4_end_record(tmp_path: Path) -> dict[str, Any]:
    """The `end` record of one finished run whose metrics come from a recorded stream."""
    here = Path(__file__).parent / "fixtures"
    lines = (here / "stream_success.jsonl").read_text(encoding="utf-8").splitlines()
    metrics = parse_stream(lines, observed_at=T0)

    def plan(req: bk.RunRequest) -> bk.RunOutcome:
        state = req.run_dir / "state-out"
        return bk.RunOutcome(
            ("ok", "success"), metrics, f"patch {req.key_id}\n", state, 1.5, ["note"]
        )

    led = _ledger(tmp_path)
    _run(tmp_path, ScriptBackend(plan), _keys(arms=("a",))[:1], led)
    (end,) = _ends(led)
    volatile = ("prev", "sha256", "hash", "seq")  # the ledger's own chain fields, if any
    return {k: v for k, v in end.items() if k not in volatile}


def test_p8_e4_end_record_snapshot(tmp_path: Path) -> None:
    snapshot = Path(__file__).parent / "fixtures" / "e4_snapshot.json"
    expected = json.loads(snapshot.read_text(encoding="utf-8"))["end-record"]
    assert e4_end_record(tmp_path) == expected


# --- D7 confirmation pace gate (Task 3) ------------------------------------------------------


def test_pace_cap_before_first_start_is_four() -> None:
    assert sc.pace_cap(now=1000.0, t0=None) == 4


def test_pace_cap_grows_by_four_each_five_hours() -> None:
    t0 = 1000.0
    assert sc.pace_cap(t0, t0) == 4
    assert sc.pace_cap(t0 + sc.FIVE_HOURS_S - 1, t0) == 4
    assert sc.pace_cap(t0 + sc.FIVE_HOURS_S, t0) == 8  # boundary -> next window
    assert sc.pace_cap(t0 + 2 * sc.FIVE_HOURS_S, t0) == 12


def test_pace_cap_clamps_future_t0() -> None:
    assert sc.pace_cap(now=1000.0, t0=5000.0) == 4


def test_pace_allows_blocks_a_full_window() -> None:
    # cap is 4 at the first window; equality fits (spec line 794), a 5th run does not
    assert sc.pace_allows(4, 1, now=1000.0, t0=1000.0) is False  # 5 > 4 -> blocked
    assert sc.pace_allows(3, 1, now=1000.0, t0=1000.0) is True  # 4 <= 4 -> fits
    assert sc.pace_allows(4, 0, now=1000.0, t0=1000.0) is True  # nothing new to run
    assert sc.pace_allows(8, 1, now=1000.0 + sc.FIVE_HOURS_S, t0=1000.0) is False  # window 1 cap 8


# --- run-path: the D6 end fields, and run_open refusal / hand-over (D5/D6/D7) ----------------
from bench.proxy_factory import RunNotOpened  # noqa: E402
from bench.proxy_gate import HandOver  # noqa: E402


def _raise(exc: BaseException) -> Callable[[bk.RunRequest], str]:
    def plan(_req: bk.RunRequest) -> str:
        raise exc

    return plan


def test_proxy_end_record_carries_the_d6_fields(tmp_path: Path) -> None:
    report = {"requests": 1, "known": 5550, "proxy_reason": None}
    d6 = bk.D6End(status=("ok", "success"), run_cost=0.5, cost_source="client", proxy=report)

    def plan(req: bk.RunRequest) -> bk.RunOutcome:
        return bk.RunOutcome(
            ("ok", "success"),
            RunMetrics(model="m", claude_code_version="9.9.9"),
            "patch\n",
            req.run_dir / "state-out",
            1.5,
            [],
            d6=d6,
        )

    led = _ledger(tmp_path)
    _run(tmp_path, ScriptBackend(plan=plan), _keys(arms=("a",)), led=led)
    ends = [r for r in led.records() if r["kind"] == "end"]
    assert ends and ends[0]["proxy"] == report
    assert ends[0]["cost_source"] == "client" and ends[0]["run_cost"] == 0.5


def test_run_open_funds_short_is_paused_budget(tmp_path: Path) -> None:
    backend = ScriptBackend(plan=_raise(RunNotOpened("too little left", paused_budget=True)))
    status = _run(tmp_path, backend, _keys(arms=("a",)))
    assert status == "paused_budget"


def test_run_open_journal_failure_hands_over(tmp_path: Path) -> None:
    backend = ScriptBackend(plan=_raise(RunNotOpened("journal failure", handover=True)))
    with pytest.raises(HandOver):
        _run(tmp_path, backend, _keys(arms=("a",)))


def test_during_run_handover_propagates(tmp_path: Path) -> None:
    with pytest.raises(HandOver):
        _run(
            tmp_path,
            ScriptBackend(plan=_raise(HandOver("journal failed mid-run"))),
            _keys(arms=("a",)),
        )


def test_rehearsal_id_resolver_fills_the_request_per_arm(tmp_path: Path) -> None:
    backend = ScriptBackend()
    _run(tmp_path, backend, _keys(arms=("a",)), rehearsal_id=lambda arm: f"id-{arm}")
    assert backend.calls and backend.calls[0].rehearsal_id == "id-a"


def test_no_resolver_leaves_rehearsal_id_empty(tmp_path: Path) -> None:
    backend = ScriptBackend()
    _run(tmp_path, backend, _keys(arms=("a",)))
    assert backend.calls and backend.calls[0].rehearsal_id == ""
