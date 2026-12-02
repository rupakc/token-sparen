# E4 Scheduler-Core: Quota → Budget + Pace Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans (native) or
> superpowers:subagent-driven-development to implement this plan task-by-task. Steps use
> checkbox (`- [ ]`) syntax for tracking.

**Goal:** Remove the obsolete Max-subscription quota from the E4 scheduler, move the account lock
into `bench/budget.py`, and install the D7 pace / rate / exit-code spine, so a confirmation block
is paced by the ledger and the status taxonomy is complete and stable for the run-path part that
follows.

**Architecture:** The account-lock mechanism (`Account.hold`) and the constants `ACCOUNT_ENV` /
`ACCOUNT_DIRNAME` / `default_account_dir` move verbatim from `bench/quota.py` to `bench/budget.py`
(pilot tests change only the import). The **scheduler** stops importing and using quota's per-run
decision (`decide`, `window_bounds`) and account journal (`record_start`, the reading writers);
confirmation stages gain a ledger-derived **pace** gate and all stages gain in-memory **rate**
handling. `CampaignStatus` / `EXIT_CODES` gain the D7 taxonomy and lose the weekly/five-hour names.
`anchors.RUN_CAP` becomes the literal `4`, and the `quota set` CLI verb is removed.
`bench/quota.py` itself is **left intact** apart from the moved lock + constants: its remaining
functions stay defined and test-covered, because the deferred `cmd_calibrate` still reads the
account journal through `Account`/`per_run_weekly_pct`. The projection part — which reworks
`calibrate`/`power`/`stages` — removes those last consumers and deletes `quota.py`.

**Tech stack:** Python ≥ 3.11, stdlib only. `pytest` (coverage ≥ 90 %), `ruff`, `mypy --strict
token_sparen bench`.

**Spec:** `docs/plans/2026-11-30-e4-credential-proxy.md` — primarily **D7** (lines 785–891);
with the account-lock move in **D1** (line 789), the exit-code list (D7 line 795), and the
status/exit-code names in **D6** (lines 649–662).

## Scope and deferrals

**In scope (this part):** removing the scheduler's use of the account journal (`quota.jsonl`) and
its per-run decision; moving the account lock + constants to `budget.py`; the complete
`CampaignStatus`/`EXIT_CODES` taxonomy; the confirmation **pace** gate and its `--wait` sleep
(producer of `paused_pace`); **rate** handling (producer of `paused_rate`), including updating the
live `preview` path that relied on the old rate branch; `anchors.RUN_CAP = 4`; removing the
`quota set` CLI verb, `cmd_quota`, and the scheduler's dry-run reading seeding.

**Deferred to the projection part (reworks `power`/`calibrate`), because they consume quota's
journal + projection math (`Account`, `per_run_weekly_pct`, `QuotaReading`, `QuotaPolicy`) through
`cmd_calibrate`/`_calibration`/`QuotaProjection`/`power_step` and can only change together:**
slimming `calibrate` to disk + `screening_last_end`; the `power` sizing/projection/model-factor
rework; `stages.WEEKLY_STOP_PCT`'s retirement (Decision 7); and the **deletion of `quota.py`**
itself. Because `cmd_calibrate` still builds `Account` and reads its journal, `quota.py` keeps all
its reader/decision functions this part (they stay covered by `test_quota.py`); the scheduler just
stops importing them. `stages.py` is left untouched.

**Deferred to the budget-CLI + run-path part (depends on the budget engine being wired into
`cmd_run`, which does not exist today):** budget-gating (writing `run_open` and translating an
insufficient-scope refusal or a `scope` `cut_off` into `paused_budget`); the producers of
`stopped_budget` / `stopped_proxy` / `stopped_billing` (they read budget `stop` records); wiring
`d6_outcome` into the end record; `--key-file` replacing `--token-file` and the credential-variable
/ identity startup checks (D2); the grade-time predictions scan for the real key (D2). This part
**defines** the enum values those producers will set and leaves the producers to that part. No
live paid path runs between the parts (nothing is wired, the key is not shared, the Console limit
is not set) and the spec migrates nothing, so screening's gate moving from quota to the budget
`run_open` admission across two parts changes no real campaign; the one live path today, `preview`,
is updated in Task 4 and keeps exit code `4` on a rate stop.

## Global constraints

- Python ≥ 3.11; runtime is stdlib only.
- **Every task** ends by running the `CLAUDE.md` check set that its change can break — at minimum
  `pytest <touched test files>`, `mypy --strict token_sparen bench`, `ruff check .`,
  `ruff format --check .`, and `python scripts/check_denylist.py` — and only commits when they
  pass. Code-deleting tasks (5–7) also run full `pytest` (coverage ≥ 90 %), since deletions move
  the coverage gate. A commit is never made with a red `mypy --strict`.
- Old ledgers with `quota` records stay readable: `quota` stays in `ledger.RECORD_KINDS`; only the
  scheduler stops **writing** the account journal (D7 line 797 concerns stream events; the
  readable-ledger requirement is D7 line 797–798 "Old ledgers … stay readable").
- **Two distinct `start` records.** The **account-journal** `start` (`quota.jsonl`, written by
  `Account.record_start`) is removed with the account journal. The **ledger** `start`
  (`scheduler.py:541-552`) is **kept** — the pace needs it for `t0` (D7 line 802) and anchors
  depend on it. No task deletes `scheduler.py:541-552`.
- Exit codes (D7 line 795): `3` `paused_budget`, `4` `paused_pace` **or** `paused_rate`, `12`
  `stopped_budget`, `13` `stopped_proxy`, `14` `stopped_billing`; all others keep today's numbers
  (`complete=0`, `incomplete=5`, `paused_breaker=6`, `stopped_auth=7`, `stopped_leak=8`,
  `plugin_changed=9`, `paused_disk=10`). `paused_weekly`/`paused_five_hour` are removed. A refused
  start from an uncleared stop is a usage refusal (exit `2`).
- The pace limit is exactly `4 × (floor((now − t0) / 5 h) + 1)`, with `t0` the time of the ledger's
  first `start`, `4` before the first `start`, and clamped to never go below `4` (D7 lines
  800–808). `5 h = 18000 s`.
- Screening has **no** pace; only the budget limits it (Decision 7, D7 line 790); the weekly 60 %
  rule no longer applies (Decision 7, spec line 35).
- Any design choice beyond the spec's words (the future-`t0` clamp; the "`not counted`"
  interpretation in Task 4) is recorded with a dated line in `MEMORY.md`.

## Review focus

Inputs the spec implies but no happy path exercises; each gets a test in the owning task.

- **A `t0` in the future** (clock skew): `pace_cap` must clamp a negative elapsed so the cap is
  never < 4. (Task 3.)
- **Exactly at a 5 h boundary** (`now − t0 == 18000`): `floor(18000/18000)+1 = 2` → cap `8`; the
  boundary belongs to the later window, pinned by a test. (Task 3.)
- **A rate failure on the last pending key with `--wait`**: sleep-and-retry must not spin forever —
  the third consecutive rate failure across all keys pauses even under `--wait`. (Task 4.)
- **A non-rate status between two rate failures** resets the consecutive-rate counter. (Task 4.)
- **An old ledger that still contains `quota` lines** is read without error (`RECORD_KINDS` is
  untouched; the scheduler just no longer writes new `quota` lines). (No new test needed; covered by
  existing ledger tests — Task 6 confirms in the full run.)

---

### Task 1: Move the account lock + constants from `quota.py` to `budget.py`

Moves only the lock and constants. The scheduler still imports `Account`/`decide`/`QuotaPolicy`
from `quota.py` after this task (removed in Tasks 3–4); `quota.py` still exists. Green throughout.

The lock method `Account.hold` and the constants `ACCOUNT_ENV`/`ACCOUNT_DIRNAME`/
`default_account_dir`/`AccountBusy` are **removed** from `quota.py` (they move, spec line 789), so
every current reference redirects in this task, including the pilot tests. The `Account` **class**
stays in `quota.py` (minus `hold`) — `cmd_calibrate` still uses it.

**Files:**
- Modify: `bench/budget.py` (add lock + constants); `bench/scheduler.py:76-87` (import
  `account_lock`/`AccountBusy`/`default_account_dir` from `bench.budget`; the remaining quota names
  — `Account`, `QuotaPolicy`, `decide`, `window_bounds`, `reading_from_rate_limit`,
  `reading_record`, `QuotaReading`, `Unit` — still import from `bench.quota`), `:139,649-654` (use
  `account_lock(root)` for the lock; keep constructing the `Account` object for `_Campaign`'s
  readings/starts for now); `bench/cli.py:88-95,227` (`Workspace.account` imports
  `default_account_dir` from `bench.budget`); `bench/quota.py` (delete the `hold` method, the four
  moved names, and the now-unused `StoreBusy` import — only `hold` used it);
  `tests/bench/test_pilot.py:33,405` (import the constants/lock from `bench.budget`);
  `tests/bench/test_quota.py:154-156` (`qt.default_account_dir` → `budget.default_account_dir`, and
  keep the `.name == ".token-sparen-bench"` default-branch assertion so budget keeps that coverage);
  `tests/bench/test_scheduler.py:804` (`qt.Account(account).hold()` → `budget.account_lock(account)`
  in `test_second_scheduler_refused_account_wide`); move the `test_quota.py` cases that exercised
  `Account.hold`/`AccountBusy` to `test_budget.py`. (`bench/pilot*.py` source has no quota import —
  only a docstring mention; leave it.) After the change run `pytest tests/bench/test_scheduler.py`
  in full, not just the budget/pilot files, to catch any other `hold()`/constant reference.
- Test: `tests/bench/test_budget.py`, `tests/bench/test_scheduler.py`, `tests/bench/test_pilot.py`, `tests/bench/test_quota.py`.

**Interfaces — produces in `bench/budget.py`:**
- `ACCOUNT_ENV = "TOKEN_SPAREN_BENCH_STATE"`, `ACCOUNT_DIRNAME = ".token-sparen-bench"` (verbatim).
- `default_account_dir(environ: Mapping[str, str] | None = None) -> Path` (verbatim from
  `quota.py:138-141`).
- `class AccountBusy(RuntimeError)`.
- `account_lock(root: Path) -> ContextManager[None]` — the body of `quota.Account.hold`
  (`quota.py:180-194`): `locked(root / "account", timeout=0)`, re-raising `StoreBusy` as
  `AccountBusy`. A standalone function, not a `Budget` method (only the scheduler takes it; it
  guards one-scheduler-per-account, not the budget journal).

- [ ] **Step 1: Write the failing tests** (`tests/bench/test_budget.py`):

```python
def test_account_lock_is_exclusive(tmp_path):
    from bench import budget
    with budget.account_lock(tmp_path):
        with pytest.raises(budget.AccountBusy):
            with budget.account_lock(tmp_path):
                pass

def test_default_account_dir_prefers_env(tmp_path, monkeypatch):
    from bench import budget
    monkeypatch.setenv(budget.ACCOUNT_ENV, str(tmp_path / "x"))
    assert budget.default_account_dir() == tmp_path / "x"
```

- [ ] **Step 2: Run to verify it fails** — `pytest tests/bench/test_budget.py -k "account or default_account" -v`; expected FAIL (`AttributeError`).
- [ ] **Step 3: Implement** the four names in `bench/budget.py`, copied from `quota.py` (keep the `locked`/`StoreBusy` import).
- [ ] **Step 4: Rewire the lock** — `run_campaign` builds `root = default_account_dir() if account is None else account` and uses `with account_lock(root):` in place of `Account(root).hold()`, re-raising `AccountBusy` as `SchedulerBusy` as today. It still constructs an `Account(root)` object to pass to `_Campaign` for readings/starts (unchanged until Tasks 3–4). `cli.py` `Workspace.account`, the pilot modules, and `test_pilot.py:33,405` import the constants/`default_account_dir` from `bench.budget`.
- [ ] **Step 5: Verify** — `pytest tests/bench/test_budget.py tests/bench/test_scheduler.py tests/bench/test_pilot.py -v` → PASS; `mypy --strict token_sparen bench`; `ruff check .`; `check_denylist`.
- [ ] **Step 6: Commit** — `refactor(bench): move the account lock and constants into budget (D7)`.

---

### Task 2: Add the D7 statuses / exit codes (keep the old ones)

Only **adds** the new names so the enum is stable for Tasks 3–4; the old `paused_weekly` /
`paused_five_hour` are removed in Task 4, after their producers are gone, so no commit here has a
`CampaignStatus` whose producer `mypy` rejects.

**Files:** Modify `bench/scheduler.py:92-113` (`CampaignStatus`, `EXIT_CODES`). Test:
`tests/bench/test_scheduler.py`.

**Interfaces — produces:** `CampaignStatus` gains `"paused_budget"`, `"paused_pace"`,
`"paused_rate"`, `"stopped_budget"`, `"stopped_proxy"`, `"stopped_billing"` (old names retained
this task). `EXIT_CODES` adds `paused_budget=3`, `paused_pace=4`, `paused_rate=4`,
`stopped_budget=12`, `stopped_proxy=13`, `stopped_billing=14` (the retained `paused_weekly=3` /
`paused_five_hour=4` share those codes harmlessly until Task 4 removes them).

- [ ] **Step 1: Update the existing exact-dict test** — `tests/bench/test_scheduler.py:781-792`
  (`test_exit_codes`) asserts `sc.EXIT_CODES == {exact dict}`. Add the six new keys to that expected
  dict (keeping `paused_weekly`/`paused_five_hour` for now — Task 4 removes them and edits this test
  again), and add a line asserting the six new codes (`paused_budget=3`, `paused_pace=4`,
  `paused_rate=4`, `stopped_budget=12`, `stopped_proxy=13`, `stopped_billing=14`).
- [ ] **Step 2: Run to verify it fails** — `pytest tests/bench/test_scheduler.py -k exit_codes -v` (red: `EXIT_CODES` lacks the new keys).
- [ ] **Step 3: Implement** the additions to `CampaignStatus` + `EXIT_CODES`.
- [ ] **Step 4: Verify** — `pytest tests/bench/test_scheduler.py -k exit_codes -v` → PASS; `mypy --strict bench`; `ruff check .`.
- [ ] **Step 5: Commit** — `feat(bench): add the D7 pause/stop status and exit-code names`.

---

### Task 3: The confirmation pace gate (removes `policy`/`decide`/weekly-five_hour)

Removes only the `_checks` quota decision; `self.policy`, the `policy` param, and the
`:607-610` rate branch that reads `self.policy` stay until Task 4 (so this commit compiles).

**Files:** Modify `bench/scheduler.py` — add `import math` and `from bench.ledger import GRADED`
(neither is imported today); add pace helpers + a local `FIVE_HOURS_S = 18000`; rewrite `_checks`
(454-479) to drop the `decide`/`window_bounds` call and the
`_Stop("paused_weekly"|"paused_five_hour")` raises at `:476,478` (keep its frozen `verify` +
`_disk_floor`); remove **only** the `decide` and `window_bounds` imports (76-87). Leave
`self.policy` (287,291), the `policy` param (272,619), the `QuotaPolicy` import, `Account`, and the
reading writers in place — Task 4 removes them with their last readers.

**Test migration (principle, not a fixed line list — the suite names the exact set):** removing the
`_checks` decision makes every `test_scheduler.py` test that asserted weekly/window/five-hour
*pausing* go red. In the **same commit**, run `pytest tests/bench/test_scheduler.py` and, for each
red test, either delete it (if it tests only the removed quota decision) or drop its quota-pause
assertion (if it also covers surviving behavior). The ones known from the current file:
`test_weekly_60_stops_never_sleeps`, `test_no_quota_reading_fails_safe`, `test_window_cap`,
`test_five_hour_waits_with_wait`, `test_rate_without_reset_blocks_until_owner_reading_or_backoff`,
the `policy=None` rate test, `test_quota_is_account_wide_across_ledgers`, and the `paused_weekly`
assertion in the resume test (`:494`). Account-journal/`policy`-param removal and its tests belong
to Task 4; this task may leave tests that still only pass `policy=` (the param still exists). The
commit is gated on a green full `pytest tests/bench/test_scheduler.py`.

**Interfaces — produces:**
- `FIVE_HOURS_S = 18000` (module constant).
- `pace_cap(now: float, t0: float | None) -> int` — `4` when `t0 is None` or `now <= t0`; else
  `4 * (math.floor((now - t0) / FIVE_HOURS_S) + 1)`, never below `4`.
- `pace_allows(graded_so_far: int, unfinished_in_block: int, now: float, t0: float | None) -> bool`
  — `graded_so_far + unfinished_in_block <= pace_cap(now, t0)`.
- **Derivation (operationalizes spec lines 802–805):** `t0` = the `at` of the earliest ledger
  `start` record (`None` if none yet). `graded_so_far` = the count of **graded run `end`
  records** — `end` records whose status is a graded grade (the `GRADED` set, as
  `anchors.prefix_counts`/`_is_run(rec,"end")` count them, D7 line 794 "only graded runs count"),
  **not** `kind=="graded"` block-completion records. `unfinished_in_block` = the number of this
  block's keys not yet graded that the scheduler is about to launch or has in flight. The gate is
  evaluated **once at `_block` entry for a confirmation stage**, before the block launches any new
  run; screening stages skip it. With `self.wait`, sleep
  `t0 + next_window * FIVE_HOURS_S - now + WAIT_MARGIN_S` and re-evaluate (anchor heartbeats
  continue as today); otherwise `raise _Stop("paused_pace")`.

- [ ] **Step 1: Write the failing tests:**

```python
def test_pace_cap_before_first_start_is_four():
    assert sc.pace_cap(now=1000.0, t0=None) == 4

def test_pace_cap_grows_by_four_each_five_hours():
    t0 = 1000.0
    assert sc.pace_cap(t0, t0) == 4
    assert sc.pace_cap(t0 + 18000 - 1, t0) == 4
    assert sc.pace_cap(t0 + 18000, t0) == 8     # boundary -> next window
    assert sc.pace_cap(t0 + 36000, t0) == 12

def test_pace_cap_clamps_future_t0():
    assert sc.pace_cap(now=1000.0, t0=5000.0) == 4

def test_pace_allows_blocks_a_full_window():
    assert sc.pace_allows(4, 0, now=1000.0, t0=1000.0) is False
    assert sc.pace_allows(3, 1, now=1000.0, t0=1000.0) is False
    assert sc.pace_allows(3, 0, now=1000.0, t0=1000.0) is True
```

- [ ] **Step 2: Run to verify they fail** — `pytest tests/bench/test_scheduler.py -k pace -v`.
- [ ] **Step 3: Implement** `pace_cap`/`pace_allows` (`math.floor`, clamp per the tests).
- [ ] **Step 4: Wire into `_block` + strip the `_checks` decision** — add the confirmation-stage
  gate at `_block` entry per the derivation; remove the `decide`/`window_bounds` call and the two
  old `_Stop` raises from `_checks`; remove only the `decide`/`window_bounds` imports. Leave
  `self.policy`, the `policy` param, the `:607-610` branch, and the other quota imports for Task 4.
- [ ] **Step 5: Add a loop test** — fake clock + fake ledger with 4 graded run `end` records in
  window 0: `wait=False` → `paused_pace`; `wait=True` with a clock advancing past the boundary →
  the 5th run proceeds; assert the slept duration.
- [ ] **Step 6: Verify** — `pytest tests/bench/test_scheduler.py -v` → PASS; `mypy --strict bench`; `ruff`; record the future-`t0` clamp choice in `MEMORY.md`.
- [ ] **Step 7: Commit** — `feat(bench): confirmation pace gate replaces the quota window (D7)`.

---

### Task 4: Rate handling, remove the account journal, drop the old statuses

**Files:**
- `bench/scheduler.py` — rewrite the rate branch in `_record` (570-578 reading writes; 607-610 the
  `policy is None` pause) to the in-memory counter; remove `self.account.record_start` (`:540`),
  the `account: Account` field (`:282`) and its construction in `run_campaign` (`:649`) — the lock
  root path param stays (Task 1); remove `self.policy` (287,291) + the `policy` param (272,619);
  remove the `self.unit`/`unit` param (280,289,636) and its use at `:570`; remove the now-dead
  imports `Account`, `QuotaPolicy`, `reading_from_rate_limit`, `reading_record`, `QuotaReading`,
  `Unit` (76-87). **After** the last producer is gone, remove `"paused_weekly"`/`"paused_five_hour"`
  from `CampaignStatus`/`EXIT_CODES`.
- `bench/cli.py` — drop `policy=QuotaPolicy()` at the `run_campaign` call site (the `:988` line; the
  call spans `:980-995`). **Keep `account=ws.account` (`:995`)** — it is the lock-root `Path`, not
  an account object. There is no `unit=` argument to drop. Delete `_scripted_readings` (619-624) and
  the `after_sleep=lambda now: _scripted_readings(account, now)` seeding at `:663`, and the now-dead
  local `account = Account(ws.account)` at `:650` if nothing else in `_dry_rig` uses it (run
  `ruff`/`mypy` to confirm).
- `bench/preview.py` — `run_preview` drops `policy=None` from its `run_campaign` call (`:131`); its
  docstring (line 6) and the status it returns still mean "a rate failure stops the run", now
  `paused_rate` at the **same exit code `4`** (`:202` returns `EXIT_CODES[status]`, unchanged).
- Tests — **principle, suite-gated.** Removing the `policy` param, the account journal
  (`record_start`, the reading writers, the `quota` ledger lines) and the old statuses makes the
  quota-coupled `test_scheduler.py` tests go red; fix each (rewrite to pace/rate, or delete if it
  only tested removed behaviour) and gate the commit on a green full `pytest
  tests/bench/test_scheduler.py`. Known work in that file: rewrite the `_ledger` helper (`:134-150`)
  to drop its `readings=` param and its `_owner(...)` call, and delete the `_owner`/`_account`
  helpers (`:134-168`); remove the account-journal torn-write tests that monkeypatch
  `qt._write_line`/read `_account(led).starts()` (`:476,504,528`); reconcile
  `test_rate_requeues_without_attempt` (`:556`) and the `policy=None` rate test (`:537`) with the
  new rate branch (keep `infra_attempts==0`, status now `paused_rate`); delete the obsolete
  window-cap tests (`test_quota_is_account_wide_across_ledgers` `:810`,
  `test_rate_without_reset...` `:578`) and the resume test's `policy=`/`_owner` scaffolding
  (`:416-417,488`); update `test_exit_codes` (`:781-792`) to drop `paused_weekly`/`paused_five_hour`;
  fix `test_uncalibrated_stream_events_never_stop_the_campaign` (`:835`), which now sees **0** `quota`
  ledger records (the scheduler stops appending them). Also `tests/bench/test_bench_cli.py` — the
  `_dry_rig` seeding and the `_status_lines` `"quota"` assertion (`:155`); `tests/bench/test_preview.py:98`
  (`"paused_five_hour"` → `"paused_rate"`).
- `bench/quota.py` is **not edited** — its `record_start`/reading writers simply lose their last
  scheduler caller but stay defined and covered by `test_quota.py` (the projection part deletes
  them with the file).

**Interfaces — produces:** `RATE_RETRY_SLEEP_S = 900`, `MAX_CONSECUTIVE_RATE = 3` constants; an
in-memory `self._consecutive_rate` on `_Campaign` (starts 0, per invocation, not persisted). On an
end whose status is `infra_fail/rate`: `self._consecutive_rate += 1`; if it reaches
`MAX_CONSECUTIVE_RATE` → `_Stop("paused_rate")`; elif `self.wait` → `self.sleep(RATE_RETRY_SLEEP_S)`
and retry the key; else → `_Stop("paused_rate")`. Any non-rate end sets `self._consecutive_rate = 0`.
**"No attempt counted" (spec line 792):** a rate-failed try is **not** a counted attempt — preserve
the existing `test_rate_requeues_without_attempt` behaviour (`infra_attempts(key) == 0` after a rate
retry). The new rate branch must keep whatever the old `policy is None` branch did to avoid counting
the attempt (read `_run_one`/`_record`/`Ledger.infra_attempts` and the existing test before writing
it); it only swaps the pause status to `paused_rate` and adds the consecutive-rate counter. (This
corrects an earlier draft that called a rate retry an ordinary attempt.) Record the reading in
`MEMORY.md`.

- [ ] **Step 1: Write the failing tests:**

```python
def test_rate_failure_without_wait_pauses_rate(): ...        # one rate end, wait=False -> paused_rate
def test_third_consecutive_rate_failure_pauses_even_with_wait(): ...  # 3 rate ends, wait=True -> paused_rate; sleep called twice
def test_a_non_rate_status_resets_the_rate_counter(): ...    # rate, rate, graded, rate -> no pause
def test_rate_retry_is_an_ordinary_new_attempt(): ...        # rate(wait) then graded -> key retried, a new ledger start written
```

- [ ] **Step 2: Run to verify they fail** — `pytest tests/bench/test_scheduler.py -k rate -v`.
- [ ] **Step 3: Implement** the counter + loop branch; delete the account-journal writes
  (`record_reading`/`reading_record`/the synthetic rejected reading at `:572`/`record_start` at
  `:540`); keep the stream rate-limit numbers in `metrics` only (they decide nothing, D7 line 797);
  remove the `account` object, the `policy`/`unit` params + fields, and the listed quota imports;
  delete `_scripted_readings` and its `_dry_rig` call; update the `cli.py:988` and `preview.py:131`
  call sites and the `preview.py` docstring. Rate handling is now uniform (no `policy is None`
  distinction), so `preview` gets the same counter + `paused_rate` as every other invocation.
- [ ] **Step 4: Remove the old statuses** — now that no code raises `paused_weekly`/`paused_five_hour`, delete them from `CampaignStatus`/`EXIT_CODES`; update the Task 2 test to assert their absence.
- [ ] **Step 5: Verify** — `pytest tests/bench/test_scheduler.py tests/bench/test_cli.py -v` → PASS; `mypy --strict bench`; `ruff`; record the "not counted" reading in `MEMORY.md`.
- [ ] **Step 6: Commit** — `feat(bench): in-memory rate handling; drop the account journal (D7)`.

---

### Task 5: `anchors.RUN_CAP` literal and the `quota set` CLI verb

`stages.py` is **left untouched** — its `WEEKLY_STOP_PCT = QuotaPolicy().weekly_stop_pct` still
reads the surviving `quota.QuotaPolicy` and is retired by the projection part (Decision 7).
`cmd_calibrate` keeps its `per_run_weekly_pct`/`QuotaPolicy`/`FIVE_HOURS_S` imports (also projection
part). So this task removes only the `quota set` surface and the one spec-mandated literal.

**Files:** Modify `bench/anchors.py:66,83` (`RUN_CAP = 4`; drop its `QuotaPolicy` import),
`bench/cli.py` (`cmd_quota` 1532-1564; the `quota` subparser 1695-1702; the quota lines in
`_status_lines` ~1355). **`cmd_calibrate` still uses `Account`, `per_run_weekly_pct`,
`QuotaPolicy`, `FIVE_HOURS_S` (`:1435-1437`), so those imports STAY**; drop a quota import only if
it is genuinely unused after `cmd_quota`/`_status_lines` are gone (likely just `QuotaReading`,
which `cmd_quota` constructed). Test: `tests/bench/test_anchors.py`, `tests/bench/test_bench_cli.py`
(delete `test_quota_set_records_an_owner_reading` `:224-235`; drop the `"quota" in text`
`_status_lines` assertion `:155`; the `quota` verb reference `:421`).

**Interfaces — produces:** `anchors.RUN_CAP = 4` (literal; the four existing checks — ≤ 4 graded per
publication, `anchor_too_fast`, the five-hour gap — unchanged). The `quota` subcommand, `cmd_quota`,
and the quota section of `_status_lines` are removed.

- [ ] **Step 1: Write / adjust the failing tests** — `test_anchors.py`: `RUN_CAP == 4` and the module does not import `bench.quota`; `test_bench_cli.py`: `["quota","set",...]` raises `SystemExit` (no such subcommand), delete `test_quota_set_records_an_owner_reading`, and the `_status_lines` output has no quota line.
- [ ] **Step 2: Run to verify they fail**.
- [ ] **Step 3: Implement** — inline `RUN_CAP = 4` and drop `anchors.py`'s `QuotaPolicy` import;
  delete the `quota` subparser, `cmd_quota`, and the `_status_lines` quota section. Run
  `mypy`/`ruff` to confirm which `cli.py` quota imports are now unused and remove exactly those,
  keeping the four `cmd_calibrate` needs.
- [ ] **Step 4: Verify** — `pytest tests/bench/test_anchors.py tests/bench/test_bench_cli.py -v` → PASS; `mypy --strict bench`; `ruff`; `check_denylist`.
- [ ] **Step 5: Commit** — `refactor(bench): RUN_CAP literal 4, drop the quota CLI verb (D7)`.

---

### Task 6: Full-suite verification, docstrings, and drift-check

No code behavior changes here beyond stale-comment cleanup. `quota.py` is **not touched** (its
decision/journal functions stay defined and covered by `test_quota.py`; the projection part deletes
the file). This task runs the whole gate once and records the drift decision.

**Files:** Clean the stale quota docstrings that now misdescribe the scheduler/CLI
(`cli.py:11,17,28`; `scheduler.py:13,20,32-34`). Keep `bench/ledger.py:85-95` (`quota` stays in
`RECORD_KINDS`, so old ledgers with `quota` lines still load). Leave the `test_proxy.py:1558` /
`test_pilot.py:1006` import-audit literals as they are — `bench.quota` is still a legal import this
part.

- [ ] **Step 1:** Clean the stale docstrings; `grep -rn "quota" bench/scheduler.py bench/anchors.py`
  confirms the scheduler/anchors no longer reference quota in code or comments.
- [ ] **Step 2: Full verification** — the whole `CLAUDE.md` set: `pytest` (coverage ≥ 90 %),
  `ruff check .`, `ruff format --check .`, `mypy --strict token_sparen bench`,
  `python evals/e2/run.py --strict`, `TOKEN_SPAREN_PERF_FACTOR=1.5 pytest -m perf --no-cov`. Report
  any failure by name.
- [ ] **Step 3: Drift-check + commit** — run `drift-checker` against D7; note in `MEMORY.md` that
  `quota.py`'s slimming and deletion, `calibrate`/`power`'s rework, and `stages.WEEKLY_STOP_PCT`'s
  retirement are deferred to the projection part, with the reason (shared projection math);
  `python scripts/check_denylist.py`; commit `chore(bench): tidy quota docstrings; verify the D7 scheduler-core (D7)`.

---

## Self-review notes

- **Spec coverage:** D7's table rows map to tasks — account-lock move (T1), confirmation-only pace
  (T3), rate without readings (T4), exit codes (T2 add / T4 drop-old), `RUN_CAP` literal + quota
  CLI removal (T5), verification (T6). The `calibrate`/`power`/projection/model-factor rows (D7
  lines 793–891), `stages.WEEKLY_STOP_PCT`'s retirement, and the deletion of `quota.py` are the
  deferred projection part and are intentionally absent — `quota.py` is left intact this part
  because the deferred `cmd_calibrate` still reads its account journal.
- **Blast radius of the scheduler's quota-runtime removal** is fully assigned: the lock + moved
  constants and their test redirects (T1), the `_checks` decision + its tests (T3),
  `self.policy`/`policy`/`unit`/`self.account`/`:540`/`_scripted_readings`/`_dry_rig`/`cli.py:988`/
  `preview.py` + the account-journal tests (T4), `anchors.RUN_CAP` + the `quota set` surface (T5).
  After this part `bench.quota` is imported only by `cmd_calibrate`, `stages`, and `test_quota.py`,
  none of which this part changes — no orphan references a removed name, and `quota.py`'s own
  functions stay defined and covered.
- **Every commit stays green:** the new taxonomy is added before the old names are dropped
  (T2 → T4); the `_checks` decision and the tests asserting its statuses go together in T3;
  `self.policy`/`policy`/`unit` and their last readers are removed together in T4; each task runs
  `mypy --strict` before committing.
- **Live path:** `preview` (the only live caller) is migrated in T4 and keeps exit code `4` on a
  rate stop, so the 88-run preview path's observable contract is unchanged.
- **Type consistency:** `pace_cap`/`pace_allows` and `account_lock`/`AccountBusy`/
  `default_account_dir` signatures match between definition and consumers; `graded_so_far` is
  graded run `end` records (not `kind=="graded"`).
- **Proportion:** signatures + test names + assertions; bodies only where the spec fixes an exact
  formula (the pace cap) or constants.
