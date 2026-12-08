"""Stages (M5 Task 10): screening, power-sized confirmation with quota/disk extras, style."""

from __future__ import annotations

import itertools
import math
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from bench import power, stages
from bench.ledger import Ledger
from bench.stats import Exclusion, RunRow, Summary
from bench.tasks import Task, arm64_image, load_pool
from tests.bench.test_gate import HASH, Store, make_ledger, persist

# small simulation budgets keep the suite fast (the controller-run power step uses the defaults)
FAST: dict[str, Any] = {"n_sim": 60, "n_boot": 120}
# a roomy cost projection with a cap/R/M that never bind, so the pace and disk drive these tests
_ARMS = set(stages.SCREENING_ARMS) | set(stages.COMPETITORS) | {stages.STYLE_ARM}
ROOMY_CAP = 10**15


def _proj(per_task: int = 1, factor: float = 1.0) -> stages.CostProjection:
    return stages.CostProjection({a: per_task for a in _ARMS}, factor)


ROOMY_PROJ = _proj()
# the cost keywords for confirmation_spec/plan_confirmation/fits when cost should never bind
ROOMY: dict[str, Any] = {"projection": ROOMY_PROJ, "r": 0, "m": 0, "cap": ROOMY_CAP}
ROOMY_DISK = stages.DiskProjection(gb_per_image=5.0, gb_kept=100.0, free_gb=1000.0, gb_per_run=0.0)


def _pool(n: int, mini: int = 44) -> list[Task]:
    out = []
    for i in range(n):
        repo = ("alpha/one", "beta/two", "gamma/three")[i % 3]
        iid = repo.replace("/", "__") + f"-{1000 + i}"
        created = f"2021-01-{1 + i % 28:02d}T00:00:{i % 60:02d}Z"
        out.append(Task(iid, repo, "0" * 40, created, arm64_image(iid), mini=i < mini))
    return out


def _summary(
    stage: str,
    outcomes: Mapping[str, Sequence[bool]],
    costs: Mapping[str, Sequence[float]],
    *,
    exclusions: Sequence[Exclusion] = (),
) -> Summary:
    rows = []
    for arm, res in outcomes.items():
        for i, ok in enumerate(res):
            rows.append(
                RunRow(
                    arm, 0, f"r__r-{i}", "r/r", "ok", costs[arm][i], ok, model="m", live=True,
                    plugin_hash=HASH if arm in stages.FROZEN_ARMS else None,
                )
            )  # fmt: skip
    tasks = tuple(sorted({r.instance_id for r in rows}))
    return Summary(
        stage, "baseline", tuple(sorted(outcomes)), (0,), tasks, tuple(rows), tuple(exclusions)
    )


def _screen(n: int = 44, **arms: tuple[float, int]) -> Summary:
    """Every arm resolves the baseline pattern (every other task) except ``drop`` of them, at
    ``ratio`` × the baseline cost (costs vary by task so the intervals are not degenerate)."""
    base = [i % 2 == 0 for i in range(n)]
    base_cost = [1.0 + 0.01 * i for i in range(n)]
    spec: dict[str, tuple[float, int]] = {"baseline": (1.0, 0), "token-sparen": (0.8, 0)}
    spec.update({k.replace("_", "-"): v for k, v in arms.items()})
    outcomes: dict[str, list[bool]] = {}
    costs: dict[str, list[float]] = {}
    for arm, (ratio, drop) in spec.items():
        res = list(base)
        hit = 0
        for i in range(n):
            if hit < drop and res[i]:
                res[i] = False
                hit += 1
        outcomes[arm] = res
        costs[arm] = [c * ratio * (1 + 0.001 * (i % 3)) for i, c in enumerate(base_cost)]
    return _summary("screening", outcomes, costs)


SCREEN = _screen(
    rtk=(0.6, 0),  # eligible, ties tokeneconomizer on cost → rtk by name
    tokeneconomizer=(0.6, 0),
    headroom=(0.4, 5),  # cheapest but resolved-diff point −5/44 < −0.05 → not eligible
    ts_style=(0.6, 0),  # vs token-sparen: same resolved, ratio 0.75 < 1 → screening rule held
)


def test_screening_spec() -> None:
    s = stages.SCREENING
    assert s.name == "screening"
    assert s.arms == (
        "baseline", "concise", "token-sparen", "ts-style", "ts-cold", "rtk", "headroom",
        "tokeneconomizer",
    )  # fmt: skip
    assert s.optional_arms == ("caveman", "context-mode")
    assert s.seeds == (0,) and s.model == "sonnet"
    mini = [t.instance_id for t in load_pool() if t.mini]
    assert s.tasks == tuple(mini) and len(s.tasks) == 44  # Mini minus the 6 without arm64 images
    assert s.runs == 8 * 44


def test_size_from_power() -> None:
    pool = _pool(300)
    spec, verdict = stages.confirmation_spec(
        SCREEN, pool=pool, disk=ROOMY_DISK, model="m-1", **ROOMY, **FAST
    )
    plan = power.plan(power.flip_model(SCREEN), pool=len(pool), **FAST)
    assert verdict == "powered" and plan.verdict == "powered"
    assert plan.required_tasks is not None and plan.required_tasks >= power.MIN_PLAN_TASKS
    assert len(spec.tasks) == plan.required_tasks
    mini = [t.instance_id for t in pool if t.mini]
    assert spec.tasks[: len(mini)] == tuple(mini)  # Mini first, then the seeded extension
    assert len(set(spec.tasks)) == len(spec.tasks)
    assert spec.name == "confirmation" and spec.seeds == (0,) and spec.model == "m-1"
    full = stages.plan_confirmation(
        SCREEN, pool=pool, disk=ROOMY_DISK, model="m-1", **ROOMY, **FAST
    )
    assert full.spec == spec and full.power.as_e4()["required_tasks"] == len(spec.tasks)
    assert full.as_e4() == full.power.as_e4() | {"verdict": "powered"}
    # deterministic: the same screening, pool and seed give the same task list
    again, _ = stages.confirmation_spec(
        SCREEN, pool=pool, disk=ROOMY_DISK, model="m-1", **ROOMY, **FAST
    )
    assert again == spec


def test_confirmation_core_arms_then_cost_extras() -> None:
    pool = _pool(300)
    kw: dict[str, Any] = {"pool": pool, "disk": ROOMY_DISK, "model": "m", **FAST}
    spec, verdict = stages.confirmation_spec(SCREEN, **ROOMY, **kw)
    assert verdict == "powered"
    assert spec.arms == ("baseline", "token-sparen", "rtk", "ts-style")
    assert spec.optional_arms == ()
    n = len(spec.tasks)
    per_arm = math.ceil(1.5 * n)  # one arm's projected micros at per_task=1, factor 1.0

    def cost_for(arms: int) -> dict[str, Any]:  # a cap that fits exactly `arms` arms
        return {"projection": _proj(), "r": 0, "m": 0, "cap": arms * per_arm}

    assert stages.confirmation_spec(SCREEN, **cost_for(3), **kw)[0].arms == (
        "baseline", "token-sparen", "rtk",
    )  # fmt: skip
    core, v2 = stages.confirmation_spec(SCREEN, **cost_for(2), **kw)
    assert core.arms == ("baseline", "token-sparen") and v2 == "powered"
    # the pace limit can bind instead of cost: exactly three arms' runs fit six weeks
    slow: dict[str, Any] = {**ROOMY, "weeks": stages.weeks_at_pace(3 * n)}
    assert stages.confirmation_spec(SCREEN, **slow, **kw)[0].arms[-1] == "rtk"
    # no eligible competitor → ts-style still considered; failed style screening → not added
    no_comp = _screen(headroom=(0.4, 5), ts_style=(0.6, 0))
    assert stages.confirmation_spec(no_comp, **ROOMY, **kw)[0].arms == (
        "baseline", "token-sparen", "ts-style",
    )  # fmt: skip
    dear_style = _screen(rtk=(0.6, 0), ts_style=(0.9, 0))  # 0.9/0.8 > 1 vs token-sparen
    assert stages.best_competitor(dear_style, n_boot=50) == "rtk"
    assert not stages.style_screen_held(dear_style, n_boot=50)
    assert stages.confirmation_spec(dear_style, **ROOMY, **kw)[0].arms == (
        "baseline", "token-sparen", "rtk",
    )  # fmt: skip
    worse_style = _screen(ts_style=(0.5, 4))  # 4/44 below token-sparen → rule not held
    assert not stages.style_screen_held(worse_style, n_boot=50)
    assert stages.best_competitor(SCREEN, n_boot=50) == "rtk"


def test_underpowered_when_pool_or_cost_short() -> None:
    small = _pool(70)  # below the 80-task planning floor: no size reaches 80 %
    spec, verdict = stages.confirmation_spec(
        SCREEN, pool=small, disk=ROOMY_DISK, model="m", **ROOMY, **FAST
    )
    assert verdict == "underpowered"
    assert spec.arms == ("baseline", "token-sparen")
    assert len(spec.tasks) == 70  # the whole pool is the best that can be run
    plan = stages.plan_confirmation(SCREEN, pool=small, disk=ROOMY_DISK, model="m", **ROOMY, **FAST)
    assert plan.as_e4()["verdict"] == "underpowered"
    assert any("pool" in r for r in plan.reasons)

    # a cap too small even for one arm: the core does not fit on cost
    tight: dict[str, Any] = {"projection": _proj(), "r": 0, "m": 0, "cap": 1}
    spec, verdict = stages.confirmation_spec(
        SCREEN, pool=_pool(300), disk=ROOMY_DISK, model="m", **tight, **FAST
    )
    assert verdict == "underpowered"
    assert spec.arms == ("baseline", "token-sparen")  # no extras when the core does not fit
    plan = stages.plan_confirmation(
        SCREEN, pool=_pool(300), disk=ROOMY_DISK, model="m", **tight, **FAST
    )
    assert plan.as_e4()["verdict"] == "underpowered" and plan.power.verdict == "powered"
    assert any("cost" in r for r in plan.reasons)


def test_disk_projection_in_sizing() -> None:
    spec = replace(stages.SCREENING, arms=("baseline", "token-sparen"), tasks=("a", "b"))
    assert spec.runs == 4
    cost: dict[str, Any] = {"r": 0, "m": 0, "cap": ROOMY_CAP}
    # free − kept − one live image − growth ≥ 30 GB
    ok = stages.DiskProjection(gb_per_image=10, gb_kept=60, free_gb=100, gb_per_run=0)
    assert stages.fits(spec, ROOMY_PROJ, ok, **cost)
    assert not stages.fits(spec, ROOMY_PROJ, replace(ok, free_gb=99.9), **cost)
    assert not stages.fits(spec, ROOMY_PROJ, replace(ok, gb_per_run=0.1), **cost)
    assert stages.fits(spec, ROOMY_PROJ, replace(ok, free_gb=100.5, gb_per_run=0.1), **cost)
    # the pace limit binds at its boundary: four runs fit exactly weeks_at_pace(4), not just under
    w = stages.weeks_at_pace(spec.runs)
    assert stages.fits(spec, ROOMY_PROJ, ok, weeks=w, **cost)
    assert not stages.fits(spec, ROOMY_PROJ, ok, weeks=w - 1e-6, **cost)

    pool = _pool(300)
    kw: dict[str, Any] = {"pool": pool, "model": "m", **ROOMY, **FAST}
    full, _ = stages.confirmation_spec(SCREEN, disk=ROOMY_DISK, **kw)
    n = len(full.tasks)
    # workspace growth: enough disk for the core arms only
    per_run = stages.DiskProjection(
        gb_per_image=5, gb_kept=100, free_gb=135.5 + n * 2 * 0.01, gb_per_run=0.01
    )
    core, verdict = stages.confirmation_spec(SCREEN, disk=per_run, **kw)
    assert core.arms == ("baseline", "token-sparen") and verdict == "powered"
    # not even the core fits above the 30 GB floor → underpowered
    full_disk = stages.DiskProjection(gb_per_image=5, gb_kept=100, free_gb=130, gb_per_run=0)
    assert stages.confirmation_spec(SCREEN, disk=full_disk, **kw)[1] == "underpowered"


def test_projection_validation() -> None:
    with pytest.raises(ValueError):
        stages.DiskProjection(gb_per_image=-1, gb_kept=0, free_gb=10, gb_per_run=0)
    # the pace: RUN_CAP graded runs a window, so RUN_CAP runs take exactly one window of the week
    assert stages.weeks_at_pace(0) == 0.0
    assert stages.weeks_at_pace(stages.RUN_CAP) == pytest.approx(
        stages.FIVE_HOURS_S / (7 * 24 * 3600)
    )


def _confirm(n: int = 100, **arms: tuple[float, int]) -> Summary:
    return replace(_screen(n, **arms), stage="confirmation")


def _tasks(n: int) -> list[str]:
    return [f"r__r-{i}" for i in range(n)]


FLIP = power.FlipModel(0.1, 0.05, 44, 0.08, 0.16)


def _power(n: int) -> power.PowerPlan:
    return power.PowerPlan(n, 1, 0.85, "powered")


@pytest.fixture(name="store")
def _store(tmp_path: Path) -> Store:
    n = itertools.count()
    return lambda s, **kw: persist(tmp_path / f"l{next(n)}", s, **kw)


def test_style_needs_confirmation_evidence(store: Store) -> None:
    kw: dict[str, Any] = {"n_boot": 200}
    # screening only: never recommended, even with excellent descriptive numbers
    assert stages.style_rule(ledger=store(SCREEN), **kw) == "keep_off"
    good = _confirm(ts_style=(0.6, 0))
    assert stages.style_rule(ledger=store(good), **kw) == "recommend_opt_in"
    # review I2/N2: the stage comes from the ledger, the summary is built from it
    assert stages.style_rule(ledger=store(good, stage="screening"), **kw) == "keep_off"
    with pytest.raises(TypeError):
        stages.style_rule(good, confirmatory=True)  # type: ignore[call-arg, misc]
    # a confirmation ledger without a valid plan → keep off
    assert stages.style_rule(ledger=store(good, write_plan=False), **kw) == "keep_off"
    # not cheaper than token-sparen (upper bound ≥ 1) → keep off
    assert stages.style_rule(ledger=store(_confirm(ts_style=(0.8, 0))), **kw) == "keep_off"
    # inferior vs baseline and token-sparen → keep off
    assert stages.style_rule(ledger=store(_confirm(ts_style=(0.6, 12))), **kw) == "keep_off"
    # not run in this stage
    assert stages.style_rule(ledger=store(_confirm()), **kw) == "not_run"
    assert stages.style_rule(ledger=store(_screen()), **kw) == "not_run"


def test_style_counts_only_live_hash_verified_runs(store: Store) -> None:
    """Review I2: a non-live or unhashed ts-style run is excluded (imputed by the gate rule),
    never counted as evidence; planned tasks without a ts-style outcome keep it off."""
    kw: dict[str, Any] = {"n_boot": 200}
    good = _confirm(ts_style=(0.6, 0))

    def spoil(s: Summary, **changes: Any) -> Summary:
        return replace(
            s, runs=tuple(replace(r, **changes) if r.arm == "ts-style" else r for r in s.runs)
        )

    assert stages.style_rule(ledger=store(spoil(good, live=False)), **kw) == "keep_off"
    assert stages.style_rule(ledger=store(spoil(good, plugin_hash=None)), **kw) == "keep_off"
    assert stages.style_rule(ledger=store(spoil(good, plugin_hash="b" * 64)), **kw) == "keep_off"
    # a few spoiled runs on resolved tasks are imputed as ts-style failures
    runs = list(good.runs)
    spoiled = 0
    for i, r in enumerate(runs):
        if r.arm == "ts-style" and r.resolved and spoiled < 6:
            runs[i], spoiled = replace(r, live=False), spoiled + 1
    assert stages.style_rule(ledger=store(replace(good, runs=tuple(runs))), **kw) == "keep_off"
    # incomplete ts-style evidence (a planned task without a run) → keep off
    short = replace(
        good,
        runs=tuple(r for r in good.runs if not (r.arm == "ts-style" and r.instance_id == "r__r-3")),
    )
    assert stages.style_rule(ledger=store(short), **kw) == "keep_off"


def _write(led: Ledger, plan: stages.ConfirmationPlan, **kw: str) -> stages.StagePlan:
    return stages.write_plan(
        led, plan, **({"plugin_version": "1.0.0", "price_confirmed_on": "2026-11-20"} | kw)
    )


def test_plan_persisted_with_content_hash(tmp_path: Path) -> None:
    """Review I3: the confirmation plan is written to the ledger at confirmation start."""
    led = make_ledger(tmp_path, _tasks(90))
    plan = stages.read_plan(led)
    assert plan.tasks == tuple(_tasks(90)) and plan.seed == 0 and plan.verdict == "powered"
    assert plan.model == "claude-x" and plan.claude_code_version == "2.1.0"
    assert plan.plugin_hash == HASH and len(plan.sha256) == 64
    assert plan.plugin_version == "1.0.0" and plan.price_confirmed_on == "2026-11-20"
    assert plan.arms == stages.CORE_ARMS and plan.power["required_tasks"] == 90
    # idempotent for the same plan, refused for a different one
    spec = stages.StageSpec(
        "confirmation", stages.CORE_ARMS, (), (0,), "claude-x", tuple(_tasks(90))
    )
    same = stages.ConfirmationPlan(spec, "powered", _power(90), FLIP, ())
    assert _write(led, same) == plan
    with pytest.raises(stages.PlanError, match="different"):
        _write(led, replace(same, spec=replace(spec, tasks=tuple(_tasks(91)))))
    with pytest.raises(stages.PlanError, match="different"):
        _write(led, same, price_confirmed_on="2026-11-21")
    # tampering is detected
    lines = led.path.read_text(encoding="utf-8").splitlines()
    lines[1] = lines[1].replace('"r__r-5"', '"r__r-500"')
    led.path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(stages.PlanError, match="hash"):
        stages.read_plan(Ledger(led.path))


def test_plan_refused_after_runs_or_on_mismatch(tmp_path: Path) -> None:
    led = make_ledger(tmp_path, _tasks(90), write_plan=False)
    spec = stages.StageSpec(
        "confirmation", stages.CORE_ARMS, (), (0,), "other-model", tuple(_tasks(90))
    )
    plan = stages.ConfirmationPlan(spec, "powered", _power(90), FLIP, ())
    ok = replace(plan, spec=replace(spec, model="claude-x"))
    with pytest.raises(stages.PlanError, match="model"):
        _write(led, plan)
    with pytest.raises(stages.PlanError, match="ISO date"):
        _write(led, ok, price_confirmed_on="soon")
    with pytest.raises(stages.PlanError, match="version"):
        _write(led, ok, plugin_version="")
    led.append({"kind": "start", "key": "c/confirmation/baseline/0/r__r-0", "attempt": 1})
    with pytest.raises(stages.PlanError, match="start"):
        _write(led, ok)
    with pytest.raises(stages.PlanError, match="no confirmation plan"):
        stages.read_plan(led)
    screen = make_ledger(tmp_path / "s", _tasks(44), stage="screening", write_plan=False)
    with pytest.raises(stages.PlanError, match="confirmation"):
        _write(screen, ok)
    # two plans (one appended directly) are refused
    two = make_ledger(tmp_path / "t", _tasks(90))
    rec = next(r for r in two.records() if r["kind"] == "plan")
    two.append(rec)
    with pytest.raises(stages.PlanError, match="more than one"):
        stages.read_plan(two)


def test_cost_and_disk_bound_reasons() -> None:
    """The bound reason names the limit that binds (cost vs disk), each in isolation."""
    pool = _pool(300)
    tight: dict[str, Any] = {"projection": _proj(), "r": 0, "m": 0, "cap": 1}
    plan = stages.plan_confirmation(SCREEN, pool=pool, disk=ROOMY_DISK, model="m", **tight, **FAST)
    assert any("cost" in r for r in plan.reasons) and not any("disk" in r for r in plan.reasons)
    small_disk = stages.DiskProjection(gb_per_image=5, gb_kept=100, free_gb=130, gb_per_run=0)
    plan = stages.plan_confirmation(SCREEN, pool=pool, disk=small_disk, model="m", **ROOMY, **FAST)
    assert any("disk" in r for r in plan.reasons) and not any("cost" in r for r in plan.reasons)


# --- the D7 cost projection + model factor (Task A) --------------------------------------------

from bench.streamjson import ModelPrice as _MP  # noqa: E402


def test_model_factor_is_the_largest_ratio_at_least_one() -> None:
    conf, screen = _MP(4.0, 20.0, 0.2), _MP(2.0, 10.0, 0.1)  # every class ratio 2.0
    assert stages.model_factor(conf, screen) == 2.0


def test_model_factor_floored_at_one() -> None:
    assert stages.model_factor(_MP(1.0, 1.0, 1.0), _MP(5.0, 5.0, 5.0)) == 1.0


def test_model_factor_uses_the_long_tier_and_skips_zero_screen_rates() -> None:
    conf = _MP(2.0, 2.0, 2.0, 100, 10.0, 2.0, 2.0)  # input long rate 10 is dearest
    screen = _MP(2.0, 2.0, 2.0)  # long_* default 0 -> only the base rate counts
    assert stages.model_factor(conf, screen) == 5.0  # input: max(2,10)/min(2) = 5


def test_cost_projection_micros_sums_per_arm_rounded_up() -> None:
    p = stages.CostProjection({"baseline": 1000, "token-sparen": 1001}, 2.0)
    assert p.micros({"baseline"}, 10) == 30000  # ceil(1000*2*1.5*10)
    assert p.micros({"baseline", "token-sparen"}, 10) == 30000 + 30030  # 1001 term ceils to 30030


def test_cost_projection_fits_is_inclusive_at_the_cap() -> None:
    p = stages.CostProjection({"baseline": 1000}, 1.0)
    cost = p.micros({"baseline"}, 10)  # 15000
    assert p.fits({"baseline"}, 10, r=100, m=50, cap=cost + 150)  # exactly R+M left
    assert not p.fits({"baseline"}, 10, r=100, m=50, cap=cost + 149)  # one micro short


def _screen_run(rid: str, arm: str, iid: str, known: int) -> Any:
    from bench.budget import Run

    return Run(
        run_id=rid,
        budget_id="b",
        scope="screening",
        key_id=f"c/screening/{arm}/0/{iid}",
        attempt=1,
        run_dir=rid,
        r=1,
        m=1,
        cap=10,
        rehearsal_id="a" * 64,
        fingerprint="f" * 16,
        known=known,
    )


def test_screening_charges_divides_by_distinct_tasks_not_run_count() -> None:
    from bench.budget import State

    s = State(host_id="h", salt="s")
    rows = [  # baseline t1 runs twice (a retry) + t2; token-sparen t1 + t2
        ("r1", "baseline", "t1", 10),
        ("r2", "baseline", "t1", 20),
        ("r3", "baseline", "t2", 30),
        ("r4", "token-sparen", "t1", 5),
        ("r5", "token-sparen", "t2", 7),
    ]
    for rid, arm, iid, known in rows:
        s.runs[rid] = _screen_run(rid, arm, iid, known)
    charges = stages.screening_charges(s)
    assert charges == {
        "baseline": 30,
        "token-sparen": 6,
    }  # ceil(60/2), ceil(12/2); 2 distinct tasks


def test_screening_charges_refuses_an_empty_journal() -> None:
    from bench.budget import State

    with pytest.raises(ValueError, match="no screening runs"):
        stages.screening_charges(State(host_id="h", salt="s"))


def test_screening_charges_refuses_a_missing_core_arm() -> None:
    from bench.budget import State

    s = State(host_id="h", salt="s")
    s.runs["r1"] = _screen_run("r1", "baseline", "t1", 10)  # token-sparen core arm absent
    with pytest.raises(ValueError, match="core arm"):
        stages.screening_charges(s)
