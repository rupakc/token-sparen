# E4 `stage_fixed` at screening's first run (D5) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans (native) or
> superpowers:subagent-driven-development. Steps use checkbox (`- [ ]`) syntax.

**Goal:** Write the `stage_fixed` record for **screening** at the first real `run`, before any
`run_open`, so a real screening run can open (today the engine refuses `run_open` unless the stage
is fixed, and only the test helper `_fix_stage` writes it). Enforce the D5 `R` floor (R ≥ 5× the
largest known charge of any clean smoke of the stage) once, before the record. This also unblocks
projection, which reads `stage_fixed.prices` and the header's task key set.

**Architecture:** A `stage_fixed` writer resolves the record from the stage's latest authorisation
(`R`, price date, policy hash) plus a copy of the price-table entries of the stage's model and the
full screening header (arms, the ordered keys' sha256, the pool, the preflight `results`). The
budget engine's `_check_stage_fixed` gains the R-floor check (it already has `state.runs` +
`state.smoke_results`, so the 5×-clean-smoke floor is computed there, atomically under the journal
lock, and the record is refused if it fails). `cli._run_stage` (screening) writes it before
`run_campaign`, idempotently (a resume skips it when the stage is already fixed).

**Spec:** `docs/plans/2026-11-30-e4-credential-proxy.md` — D5 lines 392-411 (when a stage is fixed,
the header contents, the order, idempotence) and 448-452 (the R floor). The record shape is
`budget.py:238-247`; the engine checks at `:499-510`; `_check_run_open` refuses an unfixed stage at
`:523`.

## Scope and deferrals

**In scope:** the screening `stage_fixed` writer + its header (full ledger header + arms, ordered
keys' sha256, pool, preflight `results`) + the price-table copy for the stage's model; the engine
R-floor check (5× the largest clean-smoke known charge); wiring into `_run_stage` for screening
before the first `run_open`, idempotent across a resume/crash (repeat from `stage_fixed`); the
dry-run path unchanged (dry runs have no budget, so no `stage_fixed`).

**Deferred (confirmation):** confirmation's `stage_fixed` is written at plan time (`write_plan`) and
needs the plan + its hash and the 2× screening × **model factor** floor (D7) — that belongs to the
projection/confirmation part, which owns the model factor. This plan only makes `_check_stage_fixed`
tolerate the confirmation case it already handles; it does not add the confirmation writer. Note in
the plan where the confirmation writer will hook in.

## Global constraints

- Python ≥ 3.11, stdlib only. Each task green on `pytest <touched>`, `mypy --strict token_sparen
  bench`, `ruff check .`, `ruff format --check .`, `check_denylist`.
- The record's `r`, `price_date`, `policy_sha256` must equal the stage's latest authorisation
  (engine `:507`); the writer reads them from `campaign.authorised[stage]`.
- Estimated charges never count toward the R floor (spec 450-451); only `known`.
- A screening `stage_fixed` makes the stage "in progress": `authorise` then refuses another `R`,
  smokes of the stage are refused, and `preflight` is refused (engine already enforces the smoke and
  authorise rules via `campaign.fixed`; confirm `preflight` refusal is covered or add it).
- The order (spec 404-408): all checks (nothing written) → `stage_fixed` (synced under the lock) →
  the ledger file with exactly that header. A refused start leaves no ledger header.
- Commits end with the `Co-Authored-By: Claude Opus 4.8 <noreply@anthropic.com>` trailer.

## Review focus

- **A screening run with no clean smoke for any arm** → `stage_fixed` refused (R floor divides by /
  compares against zero smokes): decide (refuse: "no clean smoke sets the R floor"). (Task 1.)
- **R exactly 5× the largest clean-smoke known** → allowed (the floor is ≥, spec 448). (Task 1.)
- **A resume after `stage_fixed` but before the ledger/first run** → does not rewrite `stage_fixed`
  and does not refuse (idempotent; repeat the missing steps). (Task 3.)
- **A crash between `stage_fixed` and the ledger header** → the next run repeats from `stage_fixed`
  (the record exists; write the ledger, open runs). (Task 3.)
- **The largest clean-smoke charge is from another stage or an unclean smoke** → ignored (only this
  stage's clean smokes count). (Task 1.)

---

### Task 1: the R-floor check in the engine

**Files:** `bench/budget.py` (`_check_stage_fixed` + a helper). Test: `tests/bench/test_budget*.py`
(the module that tests `_check_stage_fixed`).

**Interfaces — produces** a helper `largest_clean_smoke_known(state: State, budget_id: str, stage:
str) -> int`: the max `known` over the campaign's runs whose scope is `smoke-<stage>` and that have
a clean `smoke_result`; 0 if none. `_check_stage_fixed` yields `("rule", "R must be at least 5x the
largest clean smoke known charge")` when `rec["r"] < 5 * largest` and `("rule", "no clean smoke of
this stage sets the R floor")` when `largest == 0` (a screening stage_fixed needs at least one clean
smoke).

- [ ] **Step 1:** tests — R ≥ 5×max clean-smoke known passes; R one micro-USD below refuses; a
  stage with no clean smoke refuses; an unclean smoke / another stage's smoke does not count;
  estimated charges do not raise the floor.
- [ ] **Step 2-4:** fail → implement → verify.
- [ ] **Step 5: Commit** — `feat(bench): the stage_fixed R floor (5x clean smoke, D5)`.

---

### Task 2: the screening `stage_fixed` writer

**Files:** `bench/cli.py` (a `_write_stage_fixed(ws, budget, campaign, stage, rig, *, model,
header)` helper or in `budget_cli`). Test: `tests/bench/test_bench_cli.py` or `test_run_path.py`.

**Interfaces — consumes** `campaign.authorised[stage]` (r, price_date, policy_sha256, price_sha256),
`streamjson.PRICE_TABLE`, the screening header pieces. **Produces** a function that writes one
`stage_fixed` record via `budget.write`: `stage`, the full `header` (the ledger header plus
`arms`, `keys_sha256` = a canonical sha256 of the ordered key ids, `pool`, and the preflight `results`
covering the whole committed pool), `r`/`price_date`/`policy_sha256` copied from the authorisation,
`prices` = the price-table entries of the stage's model (`{model: asdict(PRICE_TABLE[model])}`,
matching the authorisation's `price_sha256`), `plan`/`plan_sha256` = None for screening. Returns
nothing (idempotent caller checks `stage in state.campaigns[bid].fixed` first).

- [ ] **Step 1:** a test that the written record round-trips through `budget.view()` (the engine
  accepts it) with the right `header` keys, `prices` for the model, and `plan`/`plan_sha256` None.
- [ ] **Step 2-4:** fail → implement → verify.
- [ ] **Step 5: Commit** — `feat(bench): the screening stage_fixed writer (D5)`.

---

### Task 3: wire `stage_fixed` into the screening run-path

**Files:** `bench/cli.py` (`_run_stage`, the screening branch, before `run_campaign`). Test:
`tests/bench/test_run_path.py` (drop the `_fix_stage` helper in favour of the real writer).

**Interfaces — consumes** Task 2's writer. **Produces:** in `_run_stage`, for a real screening run
(not dry), after the header/keys are resolved and before `run_campaign`: if the stage is not already
fixed (`budget.view().campaigns[bid].fixed`), run the checks and write `stage_fixed`, then proceed
to the ledger + runs; a resume where it is already fixed skips the write. The order is checks →
`stage_fixed` → ledger header → runs (spec 404). Confirmation keeps its current `write_plan` path
(the confirmation `stage_fixed` writer is deferred; leave a one-line `# D5: confirmation stage_fixed
is written at plan time — deferred to the projection/confirmation part` marker).

- [ ] **Step 1:** update `test_run_path.py` to NOT seed `_fix_stage`; instead the run-path writes
  `stage_fixed` itself (seed a clean smoke so the R floor passes), and the first `run_open` opens;
  a second `_campaign` call (resume) does not rewrite `stage_fixed`.
- [ ] **Step 2-4:** fail → implement → verify.
- [ ] **Step 5: Commit** — `feat(bench): write stage_fixed at screening's first run (D5)`.

---

### Task 4: integration, drift-check, full gate

- [ ] **Step 1:** an end-to-end check (extend `test_run_path`): a real screening run with a seeded
  clean smoke opens and records an `end`; a run with R below the floor is refused before any
  `run_open` (no ledger header written).
- [ ] **Step 2: Full gate** — `pytest` (coverage ≥ 90 %), ruff, format, mypy, E2, perf.
- [ ] **Step 3: Drift-check + commit** — `drift-checker` vs D5 (392-411, 448-452); record decisions
  in `MEMORY.md`; `check_denylist`; commit `test(bench): verify stage_fixed at screening's first
  run (D5)`.

---

## Self-review notes & open questions for the cold review

- **Spec coverage:** the header contents (396-402)→Task 2; the order/idempotence (404-408)→Task 3;
  the R floor (448-452)→Task 1; the in-progress effects (409-411: authorise refuses R, smokes
  refused, preflight refused)→mostly the engine already (via `campaign.fixed`); confirm the
  `preflight` refusal from screening's `stage_fixed` exists or add it.
- **Open questions (flag for the reviewer):**
  1. **R-floor location:** is `_check_stage_fixed` (the engine, atomic under the lock) the right
     home for the 5× floor, or must it run in the writer before the record (spec "runs once, before
     stage_fixed")? Both can hold (writer pre-checks for a clean error message; engine enforces).
     Pin which is authoritative.
  2. **The header's exact keys:** does the `stage_fixed.header` equal the existing `_run_stage`
     ledger header plus `{arms, keys_sha256, pool, results}`, and where do `pool` + preflight
     `results` come from (the `preflight.json` / `_gold_ok`)? Pin the exact field list and sources.
  3. **`prices` shape:** `{model: asdict(ModelPrice)}` for the stage's single model, matching the
     authorisation's `price_sha256` (so projection's model-factor read works)? Confirm against
     `budget_cli._price_sha256` (`{id, models:{m: asdict(p)}}`).
  4. **Idempotence vs the ledger:** today `_run_stage` writes the ledger header before any run; the
     spec order is `stage_fixed` → ledger. Does moving `stage_fixed` before `_stage_ledger` break
     any existing screening test, and is a crash between the two safe (the next run sees the stage
     fixed, writes the ledger, opens runs)?
  5. **`other_campaigns`/preflight-refused (409-410):** are these in scope here or already covered /
     deferred? Pin it so the implementer does not add out-of-scope code.

---

## Round-1 resolutions (AUTHORITATIVE — supersede the task bodies; from the cold review, all code-grounded)

- **B1 (R-floor faithful, no zero-smoke refusal):** the R-floor is EXACTLY spec 448-452:
  `r >= 5 * largest_clean_smoke_known(state, bid, stage)`. With zero clean smokes the largest is 0,
  so `r >= 0` passes — DROP the plan's "no clean smoke → refuse" from Task 1. This keeps every
  existing fixture green (`test_run_path._fix_stage` seeds no smoke; `r >= 0` holds), so no fixtures
  break and `_fix_stage` need not be deleted. The spec-1061 "a real `run` needs a clean smoke with
  the current rehearsal id for every arm" is a SEPARATE gate, DEFERRED to a tracked follow-up (not
  this part); noted in MEMORY.md. So this part stays faithful to D5 only.
- **M1 (order):** in `_run_stage` screening, compute `keys` + write `keys.json` FIRST, then (real
  run only) write `stage_fixed` (its header carries `keys_sha256` = a canonical
  sha256 of the ordered key ids), then `_stage_ledger`, then `run_campaign`. Pin: `stage_fixed` is written
  before `_stage_ledger`, not merely before `run_campaign`.
- **M2 (header superset):** do NOT widen `ledger.HEADER_KEYS`. `stage_fixed.header` = the current
  cli ledger header (`campaign, stage, harness_commit, plugin_hash, plugin_ref, pins, model,
  claude_code_version, plugin_version, price_confirmed_on` + the ledger defaults
  `price_table_version/id`) PLUS `{arms, keys_sha256, pool, results}`. "exactly that header" (spec
  404-405) means the ledger file and `stage_fixed.header` agree on the SHARED keys; the extra four
  live only in `stage_fixed` for projection/`power`.
- **M4 (whole-pool results):** `pool` = the committed screening pool = `tuple(SCREENING.tasks)`
  (the full committed pool, not the preflight-passing subset); `results` = the `preflight.json`
  `results` map; before writing, VALIDATE that `results` covers the whole `pool` (every pool task
  has a result), else `CliError` ("preflight must cover the whole pool: run `preflight --tasks
  pool`"). `arms` = the resolved screening arms.
- **M5 (budget plumbing):** `_run_stage` obtains the budget only for a real screening run: `budget =
  Budget(ws.account)`, `state = budget.view()` (wrap `JournalError` → CliError), `campaign =
  budget_cli._campaign_for_workspace(state, ws)` (None → CliError "run `budget init`"); if
  `stage not in campaign.authorised` → CliError "the stage is not authorised (run `budget
  authorise`)" BEFORE building the record (so no engine KeyError). Guard the whole block with
  `if not ws.dry_run` (dry runs have no budget and no `stage_fixed`). Idempotent: skip the write
  when `stage in campaign.fixed`.
- **m1 (prices via longest-prefix):** build `prices` with the price resolver's longest-prefix
  match (`streamjson.price_of` / the same resolution `PRICE_TABLE` uses), keyed by the resolved
  model prefix: `{resolved_prefix: asdict(ModelPrice)}`. Never `PRICE_TABLE[header["model"]]`
  directly (a dated/full model id KeyErrors).
- **m2 (price_sha256 unchanged):** `policy_sha256`/`price` in the record come from
  `campaign.authorised[stage]` verbatim; `prices` is the per-model copy per spec 401. Do NOT try to
  reproduce or verify `prices` against the authorisation's full-table `price_sha256`.
- **M3 (preflight refusal, DEFERRED):** spec 410-411 "preflight refused from screening's
  `stage_fixed` on" is an independent guard that needs budget plumbing in `cmd_preflight`; it is
  NOT needed for a real run to open correctly. DEFER to a tracked follow-up (noted in MEMORY.md),
  keeping this part focused on the writer + R-floor + run-path wiring. `other_campaigns` (spec 443)
  stays with the report part. The authorise-refuses-changed-R and smokes-refused effects are
  ALREADY enforced by the engine via `campaign.fixed` (`:492-494`, `:525-526`) — add nothing.
- **Confirmation** real `run_open` stays refused (`:523`) as today (pre-existing, not a new break);
  its plan-time `stage_fixed` + 2× screening × model-factor floor belong to the projection/
  confirmation part. State this; add nothing here.

These are code-grounded (the reviewer verified each); implement after folding. The R-floor lives in
the engine `_check_stage_fixed` (authoritative, atomic); a writer-side pre-check is optional only
for a nicer message.
