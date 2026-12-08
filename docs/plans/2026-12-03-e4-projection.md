# E4 Projection: cost + pace replaces the Max quota (D7) Implementation Plan

> **Implementers:** the AUTHORITATIVE task list is the ROUND-3 FINAL DESIGN (2026-12-08) section at the END of this file; the Task 1-4 bodies in the middle are superseded.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans (native) or
> superpowers:subagent-driven-development. Steps use checkbox (`- [ ]`) syntax.

**Goal:** Rework `power` and `calibrate` so the confirmation feasibility projection is cost- and
pace-based (the new budget + 4-per-5h pace), not the removed Max weekly quota, and then delete
`bench/quota.py`. After this, `power` decides `underpowered`/`powered` from the screening-scope cost
projection and the confirmation pace, refuses to record a plan whose `projection + R + M` exceeds the
cap, and writes a `power-history.jsonl` chain; `calibrate` stores only disk values and
`screening_last_end`.

**Architecture:** The scheduler-pace part (D7) already removed the per-run Max-quota decision and
moved the account lock out of `quota.py`; `quota.py` survived only because `cmd_calibrate` and
`stages.py` still import `QuotaPolicy`/`per_run_weekly_pct`/`Account`. This part removes those last
uses: replace `stages.QuotaProjection` (weekly-%-based) with a cost projection, move the one constant
`stages` needs (`WEEKLY_STOP_PCT` → gone; the 6-week horizon stays as `WEEKS`), rewrite
`cmd_calibrate` to store only disk + `screening_last_end`, and extend `power` to compute the cost
projection and the pace feasibility. Then delete `bench/quota.py` and `tests/bench/test_quota.py`.

**Spec:** `docs/plans/2026-11-30-e4-credential-proxy.md` — **D7** (lines 785–888), especially 793
(calibrate stores disk only), 794 (the `projection + R + M <= cap` fit test; 6 weeks of planned runs
at the confirmation pace; too-expensive-for-cap cannot record), 831–839 (the projection formula from
the screening-scope journal), 881–888 (`power` is a result; `power-history.jsonl` + sha256 chain;
`e4.json` power-run count).

## Scope and deferrals

**In scope:** rewrite `stages`' confirmation projection to cost+pace; rewrite `cmd_calibrate`;
extend `power`/`power_step` to compute the projection from the screening-scope budget journal (real)
or a journal-free input (dry), apply the `projection + R + M <= cap` refuse-to-record rule and the
6-week pace feasibility, and write `power-history.jsonl` with the sha256 chain + the power-run count
into `e4.json`; delete `bench/quota.py` and `tests/bench/test_quota.py`; drop the now-dead
`quota`-record comments in `ledger.py`/`budget.py`.

**Deferred / out of scope:** the run-path budget wiring, `proxy rehearse`, `smoke`, `stage_fixed`
(their own parts). This part touches only the **projection** (`power`/`calibrate`/`stages`) and the
`quota.py` deletion; it does not open a Budget for a real run. Where `power` needs the screening-scope
spend, it reads an already-written journal via `Budget.view()` **read-only** (no new records).

## Global constraints

- Python ≥ 3.11, stdlib only. Every task ends green on `pytest <touched>`, `mypy --strict
  token_sparen bench`, `ruff check .`, `ruff format --check .` (repo-wide), `check_denylist`.
- The sizing statistics (`power.plan`, `required_size`, `power`) **do not change** (spec 794). Only
  the feasibility/cost gate and what `calibrate` stores change.
- The dry pipeline (`_dry_pipeline` → `power_step`) must keep working with **no budget journal**: in
  dry mode the per-task charge comes from a scripted/calibration value, not `Budget.view()`. A real
  `power` reads the screening-scope journal.
- `power` is idempotent and a **result, not an input** (spec 881–888): the same inputs rewrite
  `power.json` and append to `power-history.jsonl` only when the result changed; the plan carries the
  history's sha256 and `e4.json` carries the count of `power` runs.
- Commits end with the `Co-Authored-By: Claude Opus 4.8 <noreply@anthropic.com>` trailer.

## Review focus

- **A confirmation plan whose `projection + R + M` exceeds the scope cap** → `power` refuses to
  record it (not merely `underpowered`); the owner must raise the cap and re-run `power`. (Task 3.)
- **A plan that fits the cap but needs more than 6 weeks of runs at the 4-per-5h pace** →
  `underpowered` (but still recordable/runnable). (Task 3.)
- **`power` in the dry pipeline with no budget journal** → uses the scripted per-task charge and
  still produces a verdict; never raises `JournalMissing`. (Task 3.)
- **`power` run twice with identical inputs** → `power-history.jsonl` does not grow a duplicate; the
  sha256 chain and the `e4.json` count stay consistent. (Task 4.)
- **Optional arms** join the plan only if pace, cost and disk still fit (spec 794). (Task 2/3.)

---

### Task 1: Replace `stages.QuotaProjection` with a cost projection; drop the quota constant

**Files:** Modify `bench/stages.py` — remove `from bench.quota import QuotaPolicy` (`:35`) and
`WEEKLY_STOP_PCT` (`:92`); replace `QuotaProjection` (`:131-153`, weekly-%) with a `CostProjection`
carrying the confirmation-pace feasibility. Keep `WEEKS = 6` and `_EPS`. Test: `tests/bench/test_stages.py`.

**Interfaces — produces** in `bench/stages.py`:
- `FIVE_HOURS_S = 18000.0` and `RUN_CAP = 4` are already in `bench/scheduler.py`/`bench/anchors.py`;
  import the pace horizon from there rather than redefining (consume `scheduler.FIVE_HOURS_S`,
  `anchors.RUN_CAP`) to keep one source of truth.
- `@dataclass(frozen=True) class CostProjection` with fields `charge_per_task_micro: int`,
  `model_factor: float`, and method `micros(tasks: int) -> int` returning
  `ceil(charge_per_task_micro * model_factor * 1.5 * tasks)` (spec 836: charge × model factor × 1.5
  × planned tasks; integer micro-USD, `ROUND_CEILING`).
- `def weeks_at_pace(runs: int) -> float` (module function): `runs / (RUN_CAP * windows_per_week)`
  where `windows_per_week = 7*24*3600 / FIVE_HOURS_S`; retries excluded (spec 794). The 6-week test
  is `weeks_at_pace(runs) <= WEEKS + _EPS`.
- `StageSpec.runs` unchanged. The `ConfirmationPlan` type keeps its arms/seeds/tasks; its projection
  field changes from `QuotaProjection` to `CostProjection` (see Task 2 for the construction site).

- [ ] **Step 1:** write tests — `CostProjection(charge_per_task_micro=1000, model_factor=2.0).micros(10)
  == ceil(1000*2*1.5*10) == 30000`; `weeks_at_pace` for a run count that is exactly 6 weeks of
  4-per-5h returns `<= 6 + eps` and one more run exceeds it.
- [ ] **Step 2–4:** fail → implement → verify; `mypy`/`ruff`/format.
- [ ] **Step 5: Commit** — `refactor(bench): cost projection replaces the weekly-quota projection in stages (D7)`.

---

### Task 2: `cmd_calibrate` stores only disk values and `screening_last_end`

**Files:** Modify `bench/cli.py` — `cmd_calibrate` (`:1404-1444`) drops the quota block
(`Account`/`QuotaPolicy`/`per_run_weekly_pct`/`FIVE_HOURS_S`/`runs`/`retry`) and the `"quota"` key of
`calibration.json`; `_calibration` (`:?`, the reader) returns only the disk projection (and whatever
`power` now needs). Remove the `from bench.quota import (...)` block (`:97-102`). Test:
`tests/bench/test_bench_cli.py` (the calibrate/dry-pipeline tests) and `tests/bench/test_stages.py`.

**Interfaces — consumes** `stages.DiskProjection`. **Produces:**
- `calibration.json` doc = `{"disk": {...}, "at": ..., "screening_last_end": ...}` (no `"quota"`
  key). The `--pct-per-run`, `--runs-per-week`, `--retry-rate` CLI args are **removed** from the
  `calibrate` subparser (spec 793: calibrate no longer projects weekly use).
- `_calibration(ws)` returns `DiskProjection` alone (today it returns `(quota, disk)`); every caller
  (`power_step`, the confirmation-plan builder at `:1089`) updates to the new return and gets the
  cost projection from `power`'s own journal read (Task 3), not from calibration.
- The per-task **charge** input for a **dry** run (no journal): a fixed scripted constant in the dry
  rig (e.g. `DRY_CHARGE_PER_TASK_MICRO`), so `_dry_pipeline`'s `power_step` has a cost to project.

- [ ] **Step 1:** write tests — a real `calibrate` writes `calibration.json` with a `disk` block and
  `screening_last_end` and **no** `quota` key; the parser rejects `--pct-per-run`.
- [ ] **Step 2–4:** fail → implement (strip the quota block; update `_calibration` and its callers;
  drop the quota import) → verify. The dry pipeline still runs end to end.
- [ ] **Step 5: Commit** — `feat(bench): calibrate stores only disk and screening_last_end (D7)`.

---

### Task 3: `power` computes the cost projection + pace feasibility; refuses an over-cap plan

**Files:** Modify `bench/power.py` and `bench/cli.py`'s `power_step`. The screening-scope charge is
read from the budget journal (real) via `Budget.view()` read-only, or from the dry scripted charge.
Test: `tests/bench/test_power.py`, `tests/bench/test_bench_cli.py`.

**Interfaces — consumes** `stages.CostProjection`/`weeks_at_pace`, `power.plan` (unchanged sizing).
**Produces:**
- A function `feasible(plan_runs: int, projection_micro: int, *, r: int, m: int, cap: int) ->
  tuple[bool, str]` encoding spec 794: `fits_cap = projection_micro + r + m <= cap`;
  `fits_pace = weeks_at_pace(plan_runs) <= WEEKS`. Returns `(recordable, verdict_reason)`. A plan
  that does not fit the cap is **not recordable** (the caller raises `CliError`, owner raises the cap
  and re-runs); a plan that fits the cap but not the pace (or is statistically underpowered) is
  recordable with verdict `underpowered`.
- `power_step(ws)` gains the cap/R/M + per-task charge inputs: for a **real** confirmation it reads
  the screening scope's authorised `cap`/`r` and the journal spend via `Budget.view()` (read-only,
  `require_real_state` already guards the command host); for a **dry** run it uses the scripted charge
  and a scripted cap so the verdict path still exercises. The optional arms are admitted only while
  `fits_cap`/`fits_pace`/disk all still hold (spec 794) — extend the existing optional-arm loop.
- `power.json` gains `projection_micro`, `cap_micro`, `r_micro`, `m_micro`, `weeks_at_pace`,
  `recordable`; the verdict stays `powered`/`underpowered`. The sizing fields are unchanged.

- [ ] **Step 1:** write tests — `feasible` returns not-recordable when `projection+R+M > cap`;
  recordable+`underpowered` when it fits the cap but `weeks_at_pace > 6`; recordable+`powered`
  otherwise. A dry `power_step` with the scripted charge produces a verdict and never touches a real
  journal. A real `power_step` reading a seeded screening-scope journal projects the cost.
- [ ] **Step 2–4:** fail → implement → verify (full dry pipeline still green).
- [ ] **Step 5: Commit** — `feat(bench): power projects cost + pace and refuses an over-cap plan (D7)`.

---

### Task 4: `power-history.jsonl` + sha256 chain; `e4.json` power-run count

**Files:** Modify `bench/power.py`/`cli.py` write path and `bench/report.py` (`e4.json` schema).
Test: `tests/bench/test_power.py`, `tests/bench/test_report.py`.

**Interfaces — produces** (spec 881–888):
- Each new `power` **result** (changed from the last) is appended to `power-history.jsonl` and synced,
  then `power.json` is rewritten; identical inputs rewrite `power.json` from the same result without
  growing the history. The plan records the history's sha256; `e4.json` records the number of `power`
  runs (the history line count).
- A canonical sha256 over the history (same style as the other anchors) is added; `e4.json` gains
  `power_runs: int` and `power_history_sha256: str`.

- [ ] **Step 1:** write tests — two `power` runs with identical inputs leave `power-history.jsonl`
  with one line and a stable sha256; a changed input appends a second line and bumps the count in
  `e4.json`.
- [ ] **Step 2–4:** fail → implement → verify.
- [ ] **Step 5: Commit** — `feat(bench): power-history chain and the power-run count in e4.json (D7)`.

---

### Task 5: Delete `bench/quota.py`; integration, drift-check, full gate

- [ ] **Step 1:** confirm no non-test module imports `bench.quota` (grep); delete `bench/quota.py`
  and `tests/bench/test_quota.py`; drop the dead `quota`-record comment lines in `bench/ledger.py`
  (`:19`) and `bench/budget.py` (`:44`, keep the lock comment, drop any stale quota phrasing);
  update `tests/bench/test_scheduler.py`/`test_proxy.py` if they still import quota symbols.
- [ ] **Step 2: Full gate** — `pytest` (coverage ≥ 90 %), `ruff check .`, `ruff format --check .`,
  `mypy --strict token_sparen bench`, `evals/e2/run.py --strict`, perf. Report failures by name.
- [ ] **Step 3: Drift-check + commit** — `drift-checker` against D7 (785–888); record decisions in
  the repo `MEMORY.md`; `check_denylist`; commit `refactor(bench): delete quota.py now that power/calibrate no longer need it (D7)`.

---

## Self-review notes

- **Spec coverage:** D7 793 → Task 2; 794 → Task 1 (`weeks_at_pace`) + Task 3 (`feasible`); 831–839 →
  Task 1 (`CostProjection.micros`) + Task 3 (journal read); 881–888 → Task 4; the `quota.py` deletion
  (789 "removed") → Task 5.
- **Sizing unchanged:** `power.plan`/`required_size`/`power` are untouched; only the feasibility/cost
  gate and the stored outputs change.
- **Dry vs real:** every `power`/`calibrate` path has a journal-free dry branch so the CI dry pipeline
  stays green; the real journal is read-only here (no records written — that is the run-path part).
- **Open question for the cold review:** the exact per-task **charge** source for a real `power` —
  spec 831 says "the journal of the `screening` scope … includes crashed attempts." Confirm whether
  the charge is `total screening spend / screening task count` or a per-task settle aggregation, and
  how a screening scope with zero spend (not yet run) is handled (likely: `power` requires screening
  to have run, as today via `screening_last_end`).

---

## PARKED after cold review (2026-12-03): reorder before implementing

A zero-context cold review returned **3 blockers + 5 majors**; more importantly it surfaced a
sequencing fact that reorders the roadmap. **Do not implement this plan as written.** The real
`power` projection reads the **screening-scope budget journal** (per-arm `settle` charges), which is
written only by the **run-path budget wiring** — a later part. So projection's *real* path is
downstream of run-path, which is itself downstream of rehearsal (it needs the `rehearsal_id`).
Correct order: **rehearsal/smoke (D9) → run-path → projection → report.** Build projection only once
run-path has pinned the journal shape this plan must read.

### Findings to fold in when projection is next picked up (grounded in the review)
1. **Feasibility uses the CONFIRMATION scope's `cap`/`r`, not screening's** (spec 794/854/879).
   Screening supplies only the per-task charge (831). `M` is the per-run reserve `m` (it is on
   `run_open`, not `authorise`, budget.py) — pin where `power` obtains it before any confirmation run.
2. **The projection is PER ARM** (spec 835-839): `charge_per_task(arm) = Σ that arm's screening
   settle (known+estimated) / screening task count`; `projection = model_factor × 1.5 ×
   Σ_arms(charge_per_task × planned_tasks)`, recomputed as each optional arm is admitted. Not a
   scalar. Read it by iterating `State.runs` filtered to `scope=="screening"`, grouping by the arm
   parsed from `key_id` (pin the key_id arm-encoding) — NOT `Campaign.spent` (per-scope only).
3. **`model_factor` is spec-defined (842-845):** largest per-token-class ratio of the confirmation
   model's current price over screening's `stage_fixed.prices`, dearest confirmation / cheapest
   non-zero screening, floored at 1. Assign it a task + name the price-table/`stage_fixed` sources.
4. **Real path depends on the deferred screening journal** (run-path writes it). Tests seed a
   journal; the part is not end-to-end runnable until run-path lands — state the dependency.
5. **Import cycle:** `stages` already imports `power`; `feasible` cannot live in `power.py` with a
   module-level `from bench.stages import ...`. Place the admission logic in `stages` (local import
   of power if needed) or use a function-local import.
6. **The admission core is `stages._limits`/`fits`/`plan_confirmation`/`confirmation_spec`** (all
   typed on `QuotaProjection`), driven from `power_step`. The rewrite to cost+pace must own these and
   their new signatures; `tests/bench/test_stages.py` (`quota=`/`ROOMY_QUOTA`/`fits(...)`) is rewritten.
7. **`e4.json` also needs `cap_increases`** (spec 888-889): confirmation authorisations after the
   first `power` whose cap exceeds every earlier one. Add it or state its deferral (needs `authorise`
   records → tied to the run-path/budget sequencing).
8. **`build_report` has no workspace/history access** (report.py:979-990 takes only `power` dict).
   Define how `power_runs`/`power_history_sha256`/`cap_increases` reach `e4.json` (new param, or
   compute in `report_step` and fold into the `power` mapping).
   MINORs: `_calibration`'s only projection consumer is `power_step` (line 1089 is inside it; the
   other callers are `cmd_calibrate`); line drift (`cmd_calibrate` is ~1417-1457); the dry
   `_calibration` write still emits a `quota` block to rewrite; the three removed `calibrate` args are
   created in a shared parser loop that must be restructured, and `power_step` prints
   `quota.weeks_needed(...)` at ~1106 to switch to `weeks_at_pace`.

Deletion coverage (Task 5) was confirmed adequate. The quota.py deletion itself can only happen once
`stages`/`cli` stop importing it, i.e. as part of this reworked part.

---

## Round-1 resolutions — UNBLOCKED 2026-12-04 (run-path landed; AUTHORITATIVE, supersede the parked task bodies)

Run-path is on main (dfa50eb): the screening-scope journal this plan's real projection reads is now
written (`run_open`/`settle` per arm, `key_id = campaign/stage/arm/seed/instance_id`). Concrete
resolutions for the parked findings; implement after one cold re-review.

- **F1 feasibility scope:** `power`'s fit test uses the **CONFIRMATION** scope's `cap`/`r`
  (`budget.view().campaigns[bid].authorised["confirmation"]`), not screening's. `M` is the per-run
  reserve = the confirmation policy's `max_reservation` (`load_policy(policy_path,
  "confirmation").max_reservation`), obtained before any confirmation run. Screening supplies only
  the per-task charge (F2).
- **F2 per-arm cost projection:** `charge_per_task(arm) = Σ(known+estimated of that arm's screening
  runs) / screening_task_count`, reading `budget.view().runs` filtered to the runs whose
  `key_id.split("/")[1] == "screening"`, grouped by `arm = key_id.split("/")[2]` (the run-path
  key_id encoding, pinned). `projection_micro = ceil(model_factor × 1.5 × Σ_arms(charge_per_task(arm)
  × planned_tasks))`, recomputed as each optional arm is admitted. NOT `Campaign.spent` (per-scope
  only). A `CostProjection` carries the per-arm charges (a mapping), not a scalar.
- **F3 model_factor:** largest per-token-class ratio of the confirmation model's current price
  (`streamjson.PRICE_TABLE`) over screening's `stage_fixed.prices` (the screening `stage_fixed`
  record's `prices`), dearest confirmation rate / cheapest non-zero screening rate, floored at 1. Its
  own helper `model_factor(confirmation_model, screening_prices) -> float`.
- **F4 journal dependency:** satisfied — run-path writes it. Tests seed a screening journal
  (init/authorise/stage_fixed/run_open/settle) via the budget engine; a `power` with an empty
  screening journal refuses (screening must have run; the existing `screening_last_end` freshness
  check already gates this).
- **F5 import cycle:** `stages` imports `power`, so the feasibility/admission logic lives in
  **`stages`** (not `power.py`): `CostProjection`, `weeks_at_pace`, and a `fits(projection_micro, *,
  r, m, cap) -> bool`. `power_step` (cli) orchestrates: reads the journal + builds the projection +
  calls the stages feasibility. No `from bench.stages import` in `power.py`.
- **F6 admission rewrite:** `stages._limits`/`fits`/`plan_confirmation`/`confirmation_spec` are
  retyped from `QuotaProjection` to `CostProjection` + the budget-derived per-arm charges; optional
  arms join only while `fits` (cost) and `weeks_at_pace <= WEEKS` (pace) and disk all hold. New
  signatures take `CostProjection` + cap/r/m. `tests/bench/test_stages.py` (`quota=`/`ROOMY_QUOTA`/
  `fits(...)`) is rewritten to the cost model.
- **F7 cap_increases:** DEFER to the durable-stop/reconcile part with the other confirmation
  `authorise`-history items — state the deferral in `e4.json` (not needed for the first `power`).
  Add only `power_runs` + `power_history_sha256` now (F8).
- **F8 report threading:** `report_step` (which has the workspace) computes `power_runs` =
  `power-history.jsonl` line count and `power_history_sha256`, and folds them into the `power`
  mapping it already passes to `build_report` — no new `build_report` param.
- **Minors:** the only projection consumer of `_calibration` is `power_step`; `cmd_calibrate` is
  ~1417-1457; drop the `quota` block from the dry `_calibration` write; restructure the shared
  `calibrate` parser loop to keep only the two disk args; `power_step`'s `quota.weeks_needed(...)`
  (~1106) becomes `weeks_at_pace`. `scheduler.FIVE_HOURS_S`/`anchors.RUN_CAP` for the pace horizon.

---

## RE-PARKED 2026-12-04 (round-2 re-review): blocked on the stage_fixed writer, not just run-path

The round-2 re-review confirmed F1/F5/F7/F8 and the per-arm charge NUMERATOR (run-path writes
`run_open`/`settle` per arm). BUT the real projection also needs the screening `stage_fixed` record's
`prices` (the model-factor screening side, spec 842-845) and its header key-set (the per-task
DENOMINATOR, spec 835) — and **no command writes `stage_fixed`** yet (only the run-path integration
TEST helper seeds `prices: {}`). Per spec 393/404 `stage_fixed` is written at screening's first
`run`; run-path DEFERRED that. And `stage_fixed`'s own R>=5x check (D5 448) needs clean **smoke**
charges. So the real order is **smoke (D9c) → stage_fixed (D5) → projection**. Settle before coding
projection: (1) `stage_fixed.prices` exact schema (likely `{model_id: asdict(ModelPrice)}` like
`budget_cli._price_sha256`) + which command writes it; (2) the denominator = distinct screening
tasks vs the header key-set cardinality; (3) `CostProjection` is PER-ARM (mapping arm→charge +
model_factor + a `micros(arms, planned_tasks)` method — the scalar Task-1 body is superseded, its
`micros(10)==30000` test replaced); (4) concrete new signatures for `_limits`/`fits`/
`plan_confirmation`/`confirmation_spec` (fits takes the CostProjection + cap/r/m; plan_confirmation
recomputes the projection per trial arm-set); (5) the confirmation model id for the PRICE_TABLE
lookup = `load_policy(policy_path, "confirmation").model`. Minors 6-12 (empty-journal guard, filter
on `Run.scope`, stale scalar bodies, history-append trigger fields, dry per-arm charge, the
anchors.RUN_CAP module import, F8 nesting) settle during implementation.

---

## UNBLOCKED 2026-12-08 (stage_fixed landed): authoritative resolutions of the round-2 items

`stage_fixed` (D5) is now on main (8ae0f61): `cli._fix_screening` writes the screening record with
`prices` and the full header. The round-2 blockers resolve as:

1. **`stage_fixed.prices` schema (RESOLVED):** `{resolved_prefix: asdict(ModelPrice)}` — a single
   entry for the screening model, keyed by its PRICE_TABLE prefix (see `budget_cli.stage_fixed_record`).
   Projection reads the screening model's rates from `campaign.fixed["screening"]["prices"]` (its one
   value), via `Budget(ws.account).view()`.
2. **The per-task denominator (RESOLVED):** spec 835 "all screening charges of the arm / number of
   tasks in the header's key set". Read from the budget journal, NOT the header hash: filter
   `view().runs` to `run.scope == "screening"` (minor 7), group by `arm = key_id.split("/")[2]`.
   `screening_task_count` = the number of DISTINCT task instance_ids (`key_id.split("/")[4]`) across
   those runs (one screening run per task, the seed is fixed, so this equals each arm's run count).
   `charge_per_task_micro[arm] = sum(run.known + run.estimated for that arm's runs) / task_count`
   (integer division to micro-USD; retries are already included, spec 839). An arm with no screening
   run contributes nothing / is not projectable → refuse (empty-journal guard, minor 6).
3. **`CostProjection` is PER-ARM (RESOLVED):** `@dataclass CostProjection{ charge_per_task_micro:
   dict[str,int], model_factor: float }` with `micros(arms: set[str], planned_tasks: int) -> int =
   sum(round(charge_per_task_micro[a] * model_factor * 1.5 * planned_tasks) for a in arms)` (spec
   836). The scalar Task-1 body and its `micros(10)==30000` test are SUPERSEDED; the new test builds
   a 2-arm projection and checks the summed micros for a given arm-set + planned_tasks.
4. **`model_factor` (RESOLVED, spec 841-846):** the largest list-price ratio, at least 1. For each
   token class c in {input, output, cache_read}: numerator = the dearest of the CONFIRMATION model's
   base/long rate for c = `max(conf[c], conf[long_c])`; denominator = the cheapest ABOVE 0 of the
   SCREENING model's base/long rate for c = `min(v for v in (screen[c], screen[long_c]) if v > 0)`;
   skip a class whose screening denominator has no positive rate. `model_factor = max(1.0, max ratio
   over classes)`. The confirmation model = `load_policy(policy_path, "confirmation").model` →
   `streamjson.price_for(...)` (current table); the screening model's rates = the one value of
   `stage_fixed.prices`. (ModelPrice long fields: long_input/long_output/long_cache_read; 0 = no tier.)
5. **Signatures (RESOLVED):** `fits(projection: CostProjection, *, arms: set[str], planned_tasks: int,
   r: int, m: int, cap: int) -> bool` = `projection.micros(arms, planned_tasks) + r + m <= cap` (spec
   794, `<=` inclusive). `plan_confirmation`/`confirmation_spec` take the `CostProjection` + cap/r/m +
   planned_tasks and recompute `fits` per trial arm-set as each optional arm is admitted. `_limits`
   returns the human reasons (cost `projection+R+M>cap`, pace `weeks_at_pace>WEEKS`, disk headroom).
   Confirmation's own `stage_fixed`/model-factor-refusal (spec 846) stays with the deferred
   confirmation-stage_fixed part; projection only SIZES (power/calibrate) and does not write it.

Minors 6-12 (empty-journal guard, `Run.scope` filter, stale scalar bodies, history-append trigger
fields, dry per-arm charge = one scripted scalar per arm, `anchors.RUN_CAP` module import verified
cycle-free, F8 nests power_runs/power_history_sha256 under the `power` object) settle in
implementation. A fresh cold review confirms readiness before coding.

---

# ROUND-3 FINAL DESIGN (2026-12-08) — THE AUTHORITATIVE TASK LIST (supersedes Tasks 1-4 above)

Implementers follow THIS section; the Task 1-4 bodies above are superseded (they describe the
earlier scalar design). Resolves the round-3 review (1 blocker + 4 majors + minors). The code facts
were verified against main.

## Core types & formulas (money rounds UP everywhere, matching `budget_cli._micro_usd` ROUND_CEILING)

- `@dataclass(frozen=True) class CostProjection`: `charge_per_task_micro: dict[str, int]` (per arm),
  `model_factor: float`. Method `micros(arms: set[str], planned_tasks: int) -> int =
  sum(ceil_div_free(charge_per_task_micro[a] * model_factor * 1.5 * planned_tasks) for a in arms)`,
  where each per-arm term is rounded UP to an int with `math.ceil` (NOT `round`; MAJOR 2). An arm in
  `arms` with no entry in `charge_per_task_micro` is a programming error — callers pass only admitted
  arms that were projected (MINOR 8: the dry scripted dict must cover every candidate arm).
- **Per-arm charge (MAJOR 3):** from the screening budget journal, `state = Budget(ws.account).view()`;
  `screening = [r for r in state.runs.values() if r.scope == "screening"]`; `task_count =
  len({r.key_id.split("/")[4] for r in screening})` (DISTINCT instance ids — NOT `len(runs)`, which
  over-counts retries/crashes, spec 831); group by `arm = r.key_id.split("/")[2]`;
  `charge_per_task_micro[arm] = ceil(sum(r.known + r.estimated for that arm) / task_count)` (spec
  835; retries already included, spec 839). Refuse with `CliError` if `task_count == 0` or a core arm
  has no screening run (MINOR 6 empty-journal guard).
- **`model_factor` (spec 841-846):** confirmation model = `load_policy(_policy_path(),
  "confirmation").model` → `streamjson.price_for(...)`; screening model rates = the single value of
  `campaign.fixed["screening"]["prices"]` (→ `ModelPrice(**that)`). For each class c in `(("input",
  "long_input"), ("output","long_output"), ("cache_read","long_cache_read"))`: num = `max(conf.base,
  conf.long)`; denom candidates = `[v for v in (screen.base, screen.long) if v > 0]`; skip the class
  if `denom` is empty; ratio = `num / min(denom)`. `model_factor = max(1.0, max(ratios))`. The
  cache-WRITE class is excluded because its rates are derived (`input × 1.25/2.0`), adding no
  independent ratio (MINOR 12).
- **`fits(projection: CostProjection, *, arms: set[str], planned_tasks: int, r: int, m: int, cap:
  int) -> bool`** in `stages.py` = `projection.micros(arms, planned_tasks) + r + m <= cap` (spec 794,
  inclusive). There is NO `feasible` in `power.py` (MAJOR 4; the old name is dropped). `m` =
  `load_policy(_policy_path(), "confirmation").max_reservation`.
- `_limits(projection, *, arms, planned_tasks, r, m, cap, disk, headroom_gb, weeks) -> list[str]`:
  the human reasons — cost (`not fits(...)`), pace (`weeks > WEEKS`), disk (`headroom_gb < floor`)
  (MINOR 6). `weeks_at_pace(runs)` unchanged.

## Control flow — the over-cap refuse-to-record seam (BLOCKER 1 + MAJOR 4)

`power_step(ws)` is the single place that decides recordability:
1. `require_real_state`-guarded `Budget(ws.account).view()` (confirm the identity guard on the real
   `power` path, MINOR 9; dry runs use the scripted per-arm charge, no journal).
2. compute `charge_per_task_micro`, `model_factor`, the sizing (`arms`, `planned_tasks` from
   `power.plan(...).required_tasks` as today — `planned_tasks` is derived here, NOT an input to
   `plan_confirmation`, MINOR 7).
3. `projection = CostProjection(charge_per_task_micro, model_factor)`.
4. **COST gate (hard, spec 794 "cannot be recorded"):** if `not fits(projection, arms=…,
   planned_tasks=…, r=R, m=M, cap=cap)` → `raise CliError("the plan is too expensive for the cap
   ($…); raise the cap and run power again, or stop")` and write NO `power.json`. Recording is gated
   downstream purely by `power.json`'s existence (`_confirmation_plan`/`write_plan` need it), so NO
   `recordable` field and NO cost check is added to `write_plan` (resolves the blocker's
   contradiction).
5. else write `power.json` with `verdict` = `"underpowered"` when over-pace (`weeks > WEEKS`) or the
   sizing is underpowered, else `"ok"`; an over-pace plan still records and can run (spec 794).

## Tasks (TDD; each ends green on pytest/ruff/format/mypy/denylist)

- **Task A — CostProjection + model_factor + fits (`stages.py`).** Tests: a 2-arm `CostProjection`
  with a known `charge_per_task_micro`/`model_factor` → `micros({a,b}, tasks)` equals the per-arm
  `ceil(... )` summed (replaces the scalar `micros(10)==30000` test, MAJOR 5); `model_factor` on a
  hand-built conf/screen `ModelPrice` pair (incl. a long-tier and a zero-rate class skipped) → the
  spec ratio, floored at 1.0; `fits` boundary at `projection+R+M == cap` (true) and one micro over
  (false). Commit `feat(bench): cost projection, model factor and fits (D7)`.
- **Task B — the screening-charge reader + dry scalar.** A helper
  `screening_charges(state, *, dry_scalar=None) -> dict[str,int]` returning per-arm
  `charge_per_task_micro` (distinct-instance_id denominator; or the scripted per-arm scalar in dry).
  Tests: a seeded screening journal with retries → per-arm charge divides by DISTINCT tasks not run
  count; empty journal → CliError. Commit `feat(bench): per-arm screening charge-per-task (D7)`.
- **Task C — `power_step` control flow + `cmd_calibrate` + delete `quota.py`.** Rewrite `power_step`
  to the control flow above; `cmd_calibrate` drops `--pct-per-run/--runs-per-week/--retry-rate` and
  the `quota` block (disk + `screening_last_end` only); delete `bench/quota.py` and its imports
  (`stages.py:35`, `cli.py:105`; comments at `ledger.py:19`/`budget.py:44`; `test_quota.py`;
  `test_scheduler.py:28`; the `test_proxy.py` audit literal). Tests: over-cap → CliError + no
  `power.json`; affordable-but-over-pace → `power.json` verdict `underpowered`; affordable+in-pace →
  `ok`. Commit `feat(bench): power sizes on cost+pace and refuses an over-cap plan (D7)`.
- **Task D — power-history + report + gate.** `power.json`/`e4.json` gain `power_runs` and
  `power_history_sha256` NESTED under the `power` object (MINOR 11; `cap_increases` deferred, MINOR
  10, noted as a known D7 divergence). `report_step` folds them in. Then the full gate + drift-check
  vs D7 (785-847) + MEMORY.md + push. Commit `feat(bench): power history + report fields (D7)`.

---

## Task C design pin (2026-12-08): where cap/R/M come from at power time

The cost gate `projection + R + M <= cap` reads the CONFIRMATION scope's budget (F1). Pinned:
- **Real `power_step`:** `state = Budget(ws.account).view()`, `campaign = _campaign_for_workspace`;
  `cap = campaign.authorised["confirmation"]["cap"]`, `R = ...["confirmation"]["r"]`;
  `M = load_policy(_policy_path(), "confirmation").max_reservation`. If `"confirmation"` is not in
  `campaign.authorised` → `CliError("authorise the confirmation scope before power")`. This is
  consistent with the runbook order (init → authorise ALL scopes → screening → power → plan →
  confirmation runs), so confirmation is authorised well before power.
- **model_factor inputs:** confirmation model = `load_policy(_policy_path(), "confirmation").model`
  → `streamjson.price_for(...)`; screening model rates = the one value of
  `campaign.fixed["screening"]["prices"]` (→ `ModelPrice(**that)`).
- **Per-arm charges:** `stages.screening_charges(state)` (Task B).
- **Dry `power_step`:** no budget/policy — scripted: `charge_per_task_micro = {arm:
  DRY_CHARGE_PER_TASK_MICRO}` over the candidate arms, `model_factor = 1.0` (DRY_MODEL priced the
  same both sides), and a large scripted `cap` with small `R`/`M` so the dry plan fits. No journal
  read, no authorise requirement.
- **Pace:** add `stages.weeks_at_pace(runs: int) -> float = runs / (RUN_CAP * windows_per_week)`,
  `windows_per_week = 7*24*3600 / scheduler.FIVE_HOURS_S`; the pace limit is `weeks_at_pace(spec.runs)
  > WEEKS` (retries excluded). `_limits(spec, projection, disk, *, r, m, cap, weeks, floor_gb)`
  combines cost (`not projection.fits(set(spec.arms), len(spec.tasks), r=r, m=m, cap=cap)`), pace and
  disk; `fits = not _limits(...)` keeps its shape. `plan_confirmation`/`confirmation_spec` take
  `projection: CostProjection` + `r`/`m`/`cap` in place of `quota`. Over-cap (the COST limit) at the
  CORE arms → `power_step` raises `CliError` and writes NO `power.json` (spec 794 cannot record);
  over-pace or underpowered core → verdict `underpowered`, writes `power.json` (can still run).

---

## Task C scope CORRECTION (2026-12-08): do NOT delete quota.py in this task

Investigation found the round-3 "delete quota.py" is based on a misread: `bench/quota.py` is the
Max-plan **quota GOVERNOR** (`QuotaReading`, `Account`, `decide`, `per_run_weekly_pct`,
`window_bounds`), NOT the calibration `QuotaProjection` (which lives in `stages.py:134`). Facts:
- The scheduler already moved OFF the governor (its own `FIVE_HOURS_S`; D7:797 "rate-limit events no
  longer decide"); it imports only `bench.budget` (account lock), not `bench.quota`.
- `budget.py:44` and `ledger.py:19` are COMMENTS; `ledger.py:88` is the `"quota"` record-KIND string
  in a set (no code import of `QuotaReading`). So the ledger does not import the governor.
- The only LIVE `bench.quota` code use is `cmd_calibrate` (`Account`, `per_run_weekly_pct`) + the
  `stages.py:35` `QuotaPolicy` import (for `WEEKLY_STOP_PCT`).
- The api-key PILOT ("never part of E4") may still use the governor; deleting it risks that path.

**Corrected Task C scope (cost-model rewrite only; quota.py KEPT):**
1. `stages.py`: remove `QuotaProjection` + `weeks_needed`/`weekly_runs`, the `QuotaPolicy` import and
   `WEEKLY_STOP_PCT`; add `weeks_at_pace`; rewrite `_limits`/`fits`/`plan_confirmation`/
   `confirmation_spec` to the `CostProjection` + `r`/`m`/`cap` model (per the Task C design pin).
2. `cli.py`: rewrite `cmd_calibrate` to drop `--pct-per-run`/`--runs-per-week`/`--retry-rate` and the
   quota block (no more `Account`/`per_run_weekly_pct`), and `power_step`/`_calibration` to the cost
   model (per the design pin); drop the `from bench.quota import (...)` line.
3. `quota.py` is then imported only by tests + the vestigial ledger kind string — HARMLESS dead code.
   DO NOT delete it here (it is the Max-plan governor and may serve the pilot). Its deletion is a
   SEPARATE, verified cleanup (confirm the pilot does not use it) — out of D7's scope. D7's "calibrate
   loses its usage/retry-rate options" is satisfied by step 2, not by deleting the module.

So Task C commits the cost-model rewrite; `test_quota.py`/`test_scheduler.py:28`/the `test_proxy.py`
audit literal are left untouched (quota.py stays). Task D unchanged.
