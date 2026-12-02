# E4 Budget CLI Verbs (D5 owner commands) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans (native) or
> superpowers:subagent-driven-development to implement this plan task-by-task. Steps use
> checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add the `budget` CLI command group — `init`, `authorise`, `status`, `end-campaign`,
`clear-stop` — so the owner can create a campaign, authorise scope caps, and control/clear state,
all through `bench.budget`'s already-validated journal engine.

**Architecture:** Each verb is a thin `cmd_budget_*` handler that opens a `bench.budget.Budget`
(journal under the account state dir) and calls `Budget.write(build)` / `Budget.create` /
`Budget.view`, mapping `RecordRefused`/`JournalError`/`AccountBusy` to a `CliError` with a clear
message (exit 2). The engine (`check`/`apply`) already enforces the per-record invariants (e.g.
`provider_limit >= Σcaps`, scope/stage rules, `no_open_run` for `clear_stop`/`campaign_end`); the
CLI adds only the wall-clock / filesystem concerns the engine cannot see: the price-date window,
the `price_sha256`/`policy_sha256` inputs, the `W/budget.json` + `workspace.json` binding, the
identity refusal, and the account lock for `end-campaign`.

**The CLI never takes the journal lock itself** — `Budget.write`/`Budget.create` acquire it
internally (`jsonstore.locked`, non-re-entrant; a second acquire deadlocks → 30 s → `JournalBusy`,
exit 2). So every journal-reading check (the engine ones, and any CLI check that depends on journal
`state`) runs **inside the `build(state: State) -> dict | None` closure**, atomic with the write;
`build` returning `None` writes nothing (a no-op, exit 0). Only filesystem reads (`W/budget.json`
presence) happen outside the lock. `init` is inherently two writes (`create` → `host`, then
`write` → `init`); that is fine — the engine makes each record's own check+write atomic.

**Tech stack:** Python ≥ 3.11, stdlib only. `pytest` (coverage ≥ 90 %), `ruff`, `mypy --strict
token_sparen bench`.

**Spec:** `docs/plans/2026-11-30-e4-credential-proxy.md` — section **D5** (lines 364–539), with the
lock ordering in **D1** (lines 153–179).

## Scope and deferrals

**In scope:** the five owner setup/control verbs `budget init | authorise | status | end-campaign
| clear-stop`, their D5 state-machine (`new`/`ready`/`broken`) gating, and the account+journal
lock ordering those verbs use.

**Deferred (each its own later part):** `budget reconcile` (D9 — needs the Console total and
pairs with rehearsal); `budget recover` + its `--without-key`/`--lost-workspace` forms (D1
recovery CLI); `smoke` and `proxy rehearse` (D9); the **run-path wiring** (`cmd_run` opening a
`Budget` + `ProxyFactory`, `credential="proxy"`, `run_open`/`reserve`/`settle` orchestration,
`d6_outcome` into the end record, budget-gating → `paused_budget`, the `stopped_*` producers);
`--key-file` replacing `--token-file` and the D2 credential-variable / D5 identity startup checks;
the `stage_fixed` writer (screening's first run / confirmation plan record). `budget authorise`
writes the `authorise` record and its hashes but **nothing fixes a stage here**, so a stage's
`R`-immutability only takes effect once the run-path part writes `stage_fixed`.

## Global constraints

- Python ≥ 3.11; runtime stdlib only. Every task ends green on `pytest <touched>`,
  `mypy --strict token_sparen bench`, `ruff check .`, `ruff format --check .` (repo-wide — CI's
  lint formats fenced python in `.md` too), and `python scripts/check_denylist.py` before commit.
- Amounts: CLI takes USD (`--usd`, `--run-cap-usd`, `--provider-limit-usd`) parsed as `Decimal`
  from the raw string (never via binary float — `0.07 * 1e6` is `70000.00000000001`); the record
  stores **integer micro-USD, rounded up**: `int((Decimal(arg) * 1_000_000).to_integral_value(ROUND_CEILING))`,
  matching the engine's `_pos`/`_nat` fields (spec line 517).
- Every id (budget, stop, …) is a fresh `uuid4().hex` via `bench.budget.new_id()` (spec line 516).
- The journal lives at `<account>/budget/journal.jsonl`; `init` creates it in one step
  (temp dir → fsync → rename → fsync parent) via `budget_log.create`/`Budget.create` — never
  leaving a half-made `budget/` (spec lines 460–464). Directories 0700, files 0600, no links.
- Identity (spec lines 455–457): a real `budget` command takes `<home>` from the password database
  via a tiny seam `_pwd_home() -> Path` (`Path(pwd.getpwuid(os.getuid()).pw_dir)`), and **refuses**
  (exit 2) a set `TOKEN_SPAREN_BENCH_STATE` or a `$HOME` that differs from `_pwd_home()`; the account
  dir is then `_pwd_home()/.token-sparen-bench` (NOT `default_account_dir`, which honours the env
  override and stays for dry/other paths). No such check exists today — Task 1 adds
  `_require_real_state(environ)` + `_pwd_home()`. **Test recipe:** monkeypatch `_pwd_home` to return
  a temp home, set `$HOME` to that same temp home (so they agree), and leave
  `TOKEN_SPAREN_BENCH_STATE` unset — so the account dir is `<temp-home>/.token-sparen-bench` and the
  real `~/.token-sparen-bench` is never touched. (Patching `_pwd_home` is the seam; do not rely on
  `$HOME` alone, which the helper deliberately cross-checks.)
- Lock order (D1 lines 153–179, read carefully): `budget` commands rely on `Budget.write`'s own
  **journal lock** only. The **account lock** is taken first (by the CLI, `budget.account_lock`)
  by **`end-campaign`** alone among this part's verbs (the spec names end-campaign, reconcile, and
  recover — `clear-stop` is NOT in that list and takes no account lock, l.171–173). `init`,
  `authorise`, `status`, `clear-stop` take no account lock. Journal-lock timeout 30 s → exit 2.
- `check_denylist.py` passes before every commit; commits end with the
  `Co-Authored-By: Claude Opus 4.8 <noreply@anthropic.com>` trailer.

## Review focus

Inputs the spec implies but a happy path misses; each gets a test in the owning task.

- **`authorise` with a price date 8 days old** → refused (window is today or ≤ 7 days, spec line
  385). And a **future** price date → refused. (Task 3.)
- **`authorise` after the price table or policy file changed** → a different `price_sha256`/
  `policy_sha256` is recorded, and the runbook/engine refuses later runs until re-authorised; the
  verb itself must record the *current* hashes, not stale ones. (Task 3.)
- **`init` repeated** for the same campaign+workspace before any `authorise` → idempotent (writes
  no second `init`, rewrites a missing `budget.json`); repeated **after** `authorise`, or for a
  *different* campaign in a bound workspace → refused. (Task 2.)
- **`clear-stop`/`end-campaign` while a run is open** → refused with exit 2, nothing written
  (engine `_no_open_run`). `end-campaign` is *also* refused while a scheduler holds the account lock
  (it takes it); `clear-stop` takes **no** account lock, so it is refused during a scheduler only
  when a run is actually open. (Tasks 5, 6.)
- **A broken state** (a `budget/` with no valid journal, or an interrupted `init`) → `authorise`/
  `end-campaign`/`clear-stop` refuse; only `init` may finish an interrupted setup; `status` warns.
  (Tasks 1, 2.)

---

### Task 1: The `budget` command group, state detection, and lock helper

**Files:** Modify `bench/cli.py` (the `build_parser()` subparser block ~`:1598`, a `budget`
subparser with `init|authorise|status|end-campaign|clear-stop` sub-verbs, `cmd_budget` dispatch);
add `_require_real_state(environ) -> Path` and `_budget_state(ws, account) -> Literal[...]` helpers
(a new module `bench/budget_cli.py` if `cli.py` is already large). Test: `tests/bench/test_budget_cli.py`
(new).

**Recon first (confirm before coding):** where `run` binds a campaign in `workspace.json` today
(for Task 2 to reuse); the exact `JournalError` subclasses + the journal lock-timeout exception
name; `Workspace`'s accessors for `W` and `W/budget.json`; and how `Budget.view()` exposes a
campaign's `init` record / host id / workspace hash (for `_budget_state`).

**Interfaces — produces:**
- `_pwd_home() -> Path` = `Path(pwd.getpwuid(os.getuid()).pw_dir)` (the monkeypatch seam for tests).
- `_require_real_state(environ) -> Path` (identity, spec 455–457): refuse (`CliError`, exit 2) if
  `TOKEN_SPAREN_BENCH_STATE` is set or `environ.get("HOME")` ∉ `{None, str(_pwd_home())}`; return
  `_pwd_home() / ".token-sparen-bench"` as the account dir.
- `_budget_state(ws, account) -> Literal["new", "ready", "broken"]` (spec 470–476): `new` = no
  `W/budget.json`, no `init` for this workspace/campaign in the journal, and a valid journal or no
  `budget/`; `ready` = `budget.json` + journal agree (host id, budget id, campaign, workspace
  hash); `broken` = anything else (lost journal, or an interrupted `init` — a record but no
  `budget.json`/`authorise`). Reads `budget.json` (filesystem) + `Budget.view()` (journal).
- `_budget_id(state, campaign) -> str` — resolve `--campaign C` to the campaign's random
  `budget_id` by matching `campaign` against `state.campaigns.values()` (`.campaign == C`), raising
  `CliError` if absent. **`Budget.write` injects only `at`, NOT `budget_id`** (budget.py:871), and
  every non-`host` record requires `budget_id` (budget.py:290–293, resolved at :669–671). So each
  verb's `build(state)` closure for `authorise`/`end-campaign`/`clear-stop` must inject
  `budget_id=_budget_id(state, C)`; `init` uses `budget_id=new_id()` (it creates the campaign).
- the `budget` subparser (sub-verbs share the `common` parent for `--out`) and `cmd_budget(args)`
  dispatching to the per-verb handlers added in Tasks 2–6.

- [ ] **Step 1: Write the failing tests** — `test_require_real_state_refuses_env_and_foreign_home`
  (monkeypatch `_pwd_home`→temp; set `TOKEN_SPAREN_BENCH_STATE` → `CliError`; set `$HOME` to a
  *different* dir than `_pwd_home` → `CliError`; `$HOME` == temp home, env unset → returns
  `<temp-home>/.token-sparen-bench`); `test_budget_state_new_ready_broken` builds each state on disk and
  asserts the classification; `test_budget_group_parses` accepts `["budget","status","--out",W]`
  and rejects an unknown sub-verb (`SystemExit`).
- [ ] **Step 2: Run to verify it fails.**
- [ ] **Step 3: Implement** the two helpers + the subparser/dispatch skeleton (handlers may `raise
  NotImplementedError` until their task).
- [ ] **Step 4: Verify** touched tests + `mypy`/`ruff`/format/denylist.
- [ ] **Step 5: Commit** — `feat(bench): the budget CLI group, identity + state detection (D5)`.

---

### Task 2: `budget init`

**Files:** `bench/cli.py`/`bench/budget_cli.py` (`cmd_budget_init`). Test: `test_budget_cli.py`.

**Interfaces — consumes** `Budget.create`/`Budget`/`new_id` (`bench.budget`), the workspace hash
(sha256 of `W`'s real path, spec line 465), and the `workspace.json` binding `run` uses.
**Produces:** `budget init --out W --campaign C` → on `new`: `Budget.create` (if no journal), then
`Budget.write(build)` of an `init` record with the engine's exact `_FIELDS["init"]` schema —
`budget_id=new_id()`, `campaign=C`, **`workspace`** (the realpath string) and `workspace_sha256`
(= `sha256(workspace)`; the cross-field check pins this) — then write `W/budget.json` (host id,
budget id, campaign id) and bind the campaign in `workspace.json`. **`workspace.json` binding (spec
368 "or must match it"):** if `workspace.json` already binds a *different* campaign than `--campaign`
(a CLI-only case the engine's journal `_check_init` cannot see), refuse (`CliError`); a binding that
*matches* `C` proceeds. Reuse `run`'s existing `workspace.json` bind/match logic (recon it first). **Repeat semantics (spec 468,
482):** a repeat for the **same** campaign+workspace that is already `ready` is a **no-op, exit 0**
(`build` returns `None`; it still restores a *missing* `budget.json` only while the campaign has no
`authorise` yet); a **different** campaign in a bound workspace is refused (engine `_check_init`:
"this workspace already has a campaign"), and an interrupted `init` (`broken`) is finished by
re-running `init` for the same pair.

- [ ] **Step 1: Write the failing tests** — fresh `init` creates journal + `budget.json` + an
  `init` record carrying field `workspace` (not `workspace_path`); a second identical `init` on a
  `ready` campaign exits 0 and writes no second `init`; deleting `budget.json` then `init` (no
  `authorise` yet) restores it, exit 0; `init` for a second campaign in the same workspace exits 2;
  after `authorise`, a repeat `init` for the same campaign is still exit 0 (no-op) but does NOT
  rewrite a deleted `budget.json` (spec 468).
- [ ] **Step 2–4:** fail → implement → verify (incl. that `budget/` is created atomically via
  `Budget.create`; a crash before rename leaves only a temp dir).
- [ ] **Step 5: Commit** — `feat(bench): budget init creates/repairs a campaign (D5)`.

---

### Task 3: `budget authorise`

**Files:** `cmd_budget_authorise`. Test: `test_budget_cli.py`.

**Recon first:** locate the price table and the policy file (`bench/data/proxy_policy.toml` per D3),
how their canonical sha256 is computed elsewhere (reuse the hashing — `bench.proxy_policy`/`stages`
likely have it), and whether resolving a scope's stage section in the policy already fails loudly
when that section is absent (bears on the policy-stage check below).

**Interfaces — produces:** `budget authorise --out W --campaign C --scope SCOPE --usd CAP
--run-cap-usd R --price-confirmed-on DATE --provider-limit-usd L --attest-global-inference
--attest-no-priority-tier` (all required, `scope ∈ {smoke-screening, screening, smoke-confirmation,
confirmation}`, pinned as argparse `choices` so `rehearsal`/unknown is rejected at parse time — the
engine `_scope` also accepts `rehearsal`, so the four-choice restriction is a CLI concern, spec 375)
→ writes an `authorise` record with the **exact `_FIELDS["authorise"]` names**: `scope`,
`cap`/`r`/`provider_limit` in micro-USD (Decimal-parsed), `price_date=DATE`, `price_sha256`,
`policy_sha256`, and the two attestation booleans whose fields are **`global_inference`** and
**`no_priority_tier`** (NOT `attest_*`), each a `_true` (must be literal `True` — require both flags,
spec 376; a `store_true` left off defaults `False` and is refused). `check_shape` rejects an unknown
field, so the names must match the engine exactly.
**CLI-side checks the engine cannot:** (a) `DATE` is a valid ISO date, today or ≤ 7 days before,
not in the future (spec 385); (b) the hashes are of the *current* committed table/policy; (c) the
scope's **stage has a section in the policy** (spec 383 "a scope can be authorised only once its
stage is in the policy") — verify explicitly unless the recon shows policy-hash resolution already
refuses a missing section, in which case rely on that and note it. The engine (`_check_authorise`)
enforces `provider_limit >= Σcaps`, fixed-stage `R`-immutability, and the rehearsal-scope rule;
the CLI also gates on state `ready`. On a `JournalFailed` mid-write (spec 511) the error message
tells the owner the result is **unknown** and to run `budget status` — not a clean refusal.

- [ ] **Step 1: Write the failing tests** — a valid `authorise` on a `ready` campaign writes the
  record with micro-USD amounts (assert exact ceil of a `0.07`-style value), the `scope` field, and
  both hashes; an unknown or `rehearsal` `--scope` → parse-time `SystemExit`; `--price-confirmed-on`
  8 days ago → exit 2; a future date → exit 2; a scope whose stage is not in the policy → exit 2;
  `--provider-limit-usd` below the sum of caps → exit 2 (engine refusal surfaced); `authorise` on a
  `new`/`broken` campaign → exit 2.
- [ ] **Step 2–4:** fail → implement → verify.
- [ ] **Step 5: Commit** — `feat(bench): budget authorise records a scope cap (D5)`.

---

### Task 4: `budget status`

**Files:** `cmd_budget_status`. Test: `test_budget_cli.py`.

**Interfaces — produces:** `budget status --out W` → read-only (`Budget.view` takes the journal
lock for the read only; works in `new`/`ready`/`broken`, with a warning on `broken`, and while a
run is open — spec table lines 478–493). Prints per campaign: scopes with cap / spent / `R`,
uncleared stops (with reason and whether the key is retired), whether a run is open, and the
campaign-ended flag. **No secrets** — never print the host `State.salt` (a 64-hex secret,
budget.py:849, the fingerprint input) nor the key; the leak test asserts the salt is absent (not
just `sk-ant`). The host-global journal means `status` lists all campaigns on the host; `--out W`
is used only to locate the workspace for the broken-state warning, not to filter campaigns (spec
381/480). It must **catch** the view exceptions that non-`ready` states raise — `JournalMissing`
(`new`, no `budget/`) and `JournalLost`/`JournalInvalid` (`broken`) — and still exit 0 with a
one-line warning (spec table line 480), never a traceback.

- [ ] **Step 1: Write the failing test** — status on a campaign with one authorised scope and one
  uncleared stop prints the cap/spent and the stop reason, exits 0, and contains neither `sk-ant`
  nor the journal's `State.salt`; status on a `new` (`JournalMissing`) and a lost-journal `broken`
  state each exit 0 with a warning line (no traceback).
- [ ] **Step 2–4:** fail → implement → verify.
- [ ] **Step 5: Commit** — `feat(bench): budget status lists caps, spend and stops (D5)`.

---

### Task 5: `budget end-campaign`

**Files:** `cmd_budget_end_campaign`. Test: `test_budget_cli.py`.

**Interfaces — produces:** `budget end-campaign --out W --campaign C --reason TEXT` → takes the
**account lock** (`budget.account_lock`, CLI) and then `Budget.write` (journal lock, engine);
requires no open run (engine `_check_campaign_end` + `_no_open_run`), writes a `campaign_end`
record whose reason field is named **`text`** (not `reason`; `_FIELDS` + records table 535) from
`--reason`. Refused while a scheduler holds the account lock, on an open run, and on a
`new`/`broken` state. `AccountBusy` must be **caught and mapped to `CliError` (exit 2)** — it is a
`RuntimeError`, not a `JournalError`, so the generic `RecordRefused`/`JournalError` mapping misses
it; catch `account_lock`'s `AccountBusy` explicitly. Irreversible (the runbook also records it in
`MEMORY.md`, out of scope for the code).

- [ ] **Step 1: Write the failing tests** — end-campaign on a `ready` campaign with no open run
  writes `campaign_end` and exits 0; a second end-campaign is refused (exit 2); end-campaign while
  the account lock is held (take `budget.account_lock` in the test to simulate a live scheduler)
  exits 2 (not a traceback) and writes nothing.
- [ ] **Step 2–4:** fail → implement → verify.
- [ ] **Step 5: Commit** — `feat(bench): budget end-campaign closes a campaign for good (D5)`.

---

### Task 6: `budget clear-stop`

**Files:** `cmd_budget_clear_stop`. Test: `test_budget_cli.py`.

**Interfaces — produces:** `budget clear-stop --out W --campaign C --stop ID --reason TEXT` →
**no account lock** (spec 171–173 names only end-campaign/reconcile/recover); relies on the engine's
journal lock via `Budget.write`. `--stop ID` → the `stop_id` to clear; `--reason` → the record's
reason field named **`text`** (not `reason`). The engine `_check_clear_stop` enforces no open run +
an existing uncleared stop; a cleared `key_leak`/`unscanned` keeps the key retired (permanent, D6 656–657).

**Test fixture note:** a stop normally comes from a run, which is the deferred run-path. To test
`clear-stop` in isolation, seed the journal via the engine with the minimal valid chain
host → init → authorise → `stage_fixed` → `run_open` → `stop` (written while the run is open; it is
a run-kind record, refused once closed) → `run_close`, then clear. Reuse the record-building
helpers already in `tests/bench/test_budget.py`; if none is reusable, add a small
`_seed_stopped_run(budget, …)` test helper.

- [ ] **Step 1: Write the failing tests** — clear-stop of an uncleared stop writes `clear_stop`
  and exits 0; clearing an unknown/already-cleared stop exits 2; clear-stop while a run is open
  exits 2; a `key_leak`/`unscanned` key stays retired after clearing (assert via
  `Budget.view().retired`).
- [ ] **Step 2–4:** fail → implement → verify.
- [ ] **Step 5: Commit** — `feat(bench): budget clear-stop clears one stop (D5)`.

---

### Task 7: Integration, drift-check, full gate

**Files:** `tests/bench/test_budget_cli.py` (an end-to-end: `init → authorise → status →
end-campaign` sequence through the real CLI on a temp workspace). Docs: add the `budget` verbs to
`bench/README.md` if it enumerates commands.

- [ ] **Step 1:** end-to-end test of the owner setup sequence producing a `ready` campaign with an
  authorised screening scope, then ended.
- [ ] **Step 2: Full gate** — `pytest` (coverage ≥ 90 %), `ruff check .`, `ruff format --check .`,
  `mypy --strict token_sparen bench`, `python evals/e2/run.py --strict`,
  `TOKEN_SPAREN_PERF_FACTOR=1.5 pytest -m perf --no-cov`. Report any failure by name.
- [ ] **Step 3: Drift-check + commit** — `drift-checker` against D5 (the five in-scope verbs only);
  record deferrals in `MEMORY.md`; `check_denylist`; commit
  `test(bench): end-to-end budget CLI; verify the D5 owner commands (D5)`.

---

## Self-review notes

- **Spec coverage:** the five in-scope D5 verbs each map to a task (2–6); the state machine +
  lock scaffolding to Task 1; the rest of D5 (`reconcile`, `recover`, `stage_fixed`, run-path) is
  explicitly deferred.
- **Engine vs CLI:** the CLI builds records (journal-dependent checks inside the `build` closure,
  never a CLI-held journal lock) and adds only price-date/hash/state-machine/identity concerns plus
  `end-campaign`'s account lock; all per-record invariants stay in `bench.budget`'s `check`, so a
  refusal is one code path to surface. `AccountBusy` (end-campaign) is mapped to exit 2 explicitly.
- **Lock model (blocker fix):** no verb re-takes the journal lock (`Budget.write`/`create` own it,
  non-re-entrant); only `end-campaign` takes the account lock; `clear-stop` does not (spec 171–173).
- **Every commit green:** verbs are independent (each its own handler + tests); no verb depends on
  a later verb's code.
- **Proportion:** signatures + test names + the exact spec values (micro-USD rounding, the 7-day
  window, scope set); bodies left to the implementer.
