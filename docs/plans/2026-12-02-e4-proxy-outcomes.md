# E4 proxy — part "outcomes" (D6) — implementation plan

> **For agentic workers:** TDD throughout — failing test first, minimal code, full `CLAUDE.md`
> check set. Steps use `- [ ]`. This is **one part** of the E4 proxy (spec "Order of work" step 2:
> backend/entry.sh ✔ → **outcomes** → scheduler/pace → projection → rehearsal/smoke → report/docs).
> The backend part (`ProxyReport`, `RunOutcome.proxy/stops`, teardown, recovery) is built and
> pushed; this part turns that in-memory report into the published **status**, the `end.proxy`
> ledger object, and the breaker's attempt/no-attempt decision. Each later part gets its own plan.

**Goal:** map a run's `ProxyReport` + the existing `S0` status into the D6 **status** and
serialize the `end.proxy` object + `cost_source`, so the scheduler/breaker see the right
attempt/no-attempt outcome — without changing how a non-proxy (pilot/fake) run is graded.

**Architecture:** a new pure function `apply_d6(s0, report, …) -> (RunStatus, reason)` layered on
top of `classify` (unchanged); `ProxyReport` gains only the one proxy-measured field it lacks
(`models`); the end-serialization layer derives the rest (`internal`, `proxy_reason`,
`client_cost`, `cost_source`) at write time; `ledger` writes `end.proxy`; `classify`/`stats`/`e4.py`
recognize the new statuses and the breaker reads `proxy_reason`. **No** run is executed here.

**Scope boundary (resolved from cold review #1):** the **published per-arm counts** (`capped`,
`capped_other`, `cut_off`, `internal`, `no_end`, `refused_runs`, `compared`/`mismatched`/
`not_comparable`), **`journal_mismatches`**, and the **cost cross-check aggregation** are
report-time computations over the ledger+journal union — they belong to the later **report/docs**
part (spec D6 lines 746-780 compute them at `report` time with report-side preconditions), NOT here.
This part produces the per-run `end.proxy` fields those counts later read. The **scheduler/pace**
part owns stops' pause-reason/exit-code, `clear-stop`, and the `budget` CLI.

**Tech stack:** Python ≥3.11 stdlib only. Touches `bench/proxy.py` (`ProxyReport`),
`bench/outcomes.py` (new), `bench/ledger.py`, `bench/classify.py`, `bench/stats.py`, `bench/e4.py`.
`RunStatus = tuple[Literal["ok","agent_fail","infra_fail"], str]` — the **sub-status is an open
`str`**, so `apply_d6` can already return `("infra_fail","billing")` etc. with no type change
(resolves cold-review M2); Task 4 only adds *recognition* of the new sub-statuses.

**Spec:** `docs/plans/2026-11-30-e4-credential-proxy.md` — **D6 (Outcomes)** lines 640-745 (status
rows, corroboration, cost_source, the `end.proxy` field list at 781-783), plus D5 line 534 (a leak
hit appears in the journal/report as a `stop` with reason `key_leak`/`unscanned`/`other_leak`).
X18 (pilot/fake unchanged) must still hold.

## Global Constraints (verbatim invariants)

- Runtime stdlib only. Never tune on the test split. Publish real results whatever they show.
- **A run has two separate results: status and an optional stop.** A stop takes effect whatever the
  status is. Both read only the in-memory `ProxyReport`, which agent code cannot change. Stops are
  **read-only inputs** here (written by the already-built budget engine/backend); this part never
  writes a stop nor decides a pause reason/exit code (scheduler part).
- **`S0` is `classify` in its unchanged order.** Only the D6 rows change `S0`; **first match wins**,
  rows 1→8, tested row by row.
- **D6 status rows (spec table 672-681), exact:**
  1. `leaked or backstop or unsafe or bad_bookkeeping` → `S0`, attempt as today (the `end.proxy`
     `internal` flag is still set if an internal error occurred — see below);
  2. an internal proxy error (`"internal" in report.stops`) → `infra_fail/proxy`, reason
     `internal`, **not** an attempt. Wins over all **later** rows (3-8) — but row 1 precedes it;
  3. a `cut_off` (`report.cut_off ∈ {provider,overcharge,scope}`), **or** a provider spending stop
     with no `cap_hit` when `S0` is not graded → `infra_fail/billing`, reason = the `cut_off`
     reason, or `provider` for a provider-spending-stop with no `cut_off` record (resolves m1); not
     an attempt;
  4. `report.cap_hit` **and** (`S0 == ("infra_fail","load")` **or** not `live`) → `infra_fail/load`,
     an attempt. The explicit `live` flag is needed because `classify` checks auth/rate/api before
     its not-live check, so a not-live capped run with a 401/429 final result is classified
     auth/rate — `S0 == load` alone would miss it and row 5 would wrongly grade it (drift fix);
  5. `report.cap_hit` → `agent_fail/budget` (final, graded with its patch, even after OOM/timeout);
  6. `S0 ∈ {("infra_fail","auth"),("infra_fail","rate"),("infra_fail","api")}` and
     `report.last_failure != S0_sub` (not a matching upstream failure), **or**
     `S0 == ("infra_fail","unknown")` and `report.last_failure == "refused"` (a local refusal) →
     `infra_fail/proxy`, reason `refused` if `report.last_failure == "refused"` else
     `uncorroborated`, an attempt;
  7. `S0` graded (`ok`/`agent_fail`) but `report.successes == 0` (no `/v1/messages` got a 2xx) →
     `infra_fail/proxy`, reason `no_route`, an attempt;
  8. else → `S0`; when `s0 == ("infra_fail","proxy")` (a wrapper arm — classify's existing local-
     proxy refusal), `apply_d6` emits `proxy_reason = "wrapper"`, else `None` (resolves review m2).
- **Corroboration (row 6) — the built `last_failure` is a pre-classified enum (resolves review
  Major 1).** `ProxyReport.last_failure: Failure | None` where `Failure = Literal["auth","rate",
  "api","other","refused"]` (`bench/proxy.py`): the proxy already classified each response
  (401/403→`auth`, 429→`rate`, 5xx/stream-`error`/transport→`api`, local refusal→`refused`), already
  restricted to `/v1/messages`, already dropped post-revocation failures, and already kept the
  **last** one. So `apply_d6` does **no** HTTP-code matrix: a "matching upstream failure" for `S0` is
  exactly `report.last_failure == S0_sub` (the sub-status strings coincide with the enum), and a
  "local refusal" is `report.last_failure == "refused"`. There is no per-response status/path/kind to
  read — only this enum and `report.successes`.
- **`end.proxy.proxy_reason` is the D6 status reason, written from `apply_d6`'s second return value
  (resolves cold-review B1).** It is NOT a `ProxyReport` field and the proxy never sets it. Values:
  `internal` (row 2), `refused`/`uncorroborated` (row 6), `no_route` (row 7), `wrapper` (row 8), the
  billing cause `provider`/`overcharge`/`scope` (row 3), or `None`. The breaker reads it **only** to
  apply the `internal` carve-out (see below); the billing cause is also present in
  `end.proxy.cut_off`/`stops`.
- **`end.proxy.internal`** is derived at write time as `"internal" in report.stops` — true for every
  internal proxy error whatever row set the status (row 1 included).
- **Units are USD floats at the `end` level, pinned (resolves cold-review B2):**
  `end.proxy.client_cost` = `run_cost(m)` **exactly** (today's `total_cost_usd + overhead_cost_usd`,
  a USD `float`, or `None`) — `bench/streamjson.run_cost` returns `float | None`. `end.run_cost`
  stays a USD `float`: for `cost_source="client"` it is `client_cost`; for a **row-5 run with null
  `client_cost`**, it is the known proxy charges **converted to USD** (`report.known / 1_000_000`,
  since journal amounts are integer micro-USD) with `cost_source="proxy"`. A non-proxy run's
  `run_cost` is unchanged (X18). `end.proxy.known`/`estimated` stay the raw integer micro-USD.
- **`end.proxy` object** (spec 781-783): request/probe/refusal counts, `models`, `betas`,
  `client_cost`, `known`, `estimated` (both micro-USD int), `cap_hit`, `cut_off`, `stops`,
  `internal`, `proxy_reason`. The `end` record also gains `cost_source ∈ {"client","proxy"}`.
- **Breaker (resolves cold-review Major 2) — `billing` is exempted by SUB-STATUS, not
  `proxy_reason`.** `classify.NOT_AN_ATTEMPT` (a **sub-status** set, today `{rate,disk,auth,leak}`;
  `bench/ledger.py`) gains `"billing"`, so every `infra_fail/billing` run is not an attempt whatever
  its reason. Sub-status `"proxy"` is shared by rows 2/6/7/8, so the breaker counts a `proxy` run as
  an attempt **unless** `end["proxy"]["proxy_reason"] == "internal"` — that single carve-out is the
  only thing read from `proxy_reason`. A run with no `proxy` object / no `proxy_reason` counts as
  today. (`proxy_reason` is never `"billing"`.)
- **Exclusions (`stats.py`) unchanged except:** an `agent_fail/budget` run is never excluded for its
  status; it stays in the cost comparison.
- **X18:** a run with no `ProxyReport` (pilot `api-key`, real-grading `FakeBackend`) keeps exactly
  today's status, `end` record (no `proxy`/`cost_source`), and breaker/exclusion behaviour.

## Review focus (each gets a test)

1. Row precedence when several conditions hold: row 1 (leak/backstop/unsafe/bookkeeping) keeps `S0`
   yet still sets `end.proxy.internal` if internal; row 2 (internal) wins over rows 3-8.
2. Row 6 last-failure selection with parallel requests and a post-revocation failure (`last_failure`
   ordering), and the auth/rate/api→corroboration matrix.
3. Row 5 `cost_source="proxy"` only when `client_cost` is null; `run_cost` then = `known/1e6` USD.
4. A non-proxy run (no report) untouched end-to-end: status, `end` (no `proxy`/`cost_source`),
   breaker count, exclusion.
5. The `end.proxy.proxy_reason` written equals `apply_d6`'s returned reason for each row, and the
   breaker reads exactly that.

---

## Tasks

### Task 1 — `ProxyReport.models` (`bench/proxy.py`)
**Produces:** the one proxy-measured `end.proxy` field the report lacks — `models: frozenset[str]`
(models the proxy priced/forwarded) with a `models_overflow: bool` and the same `_NAME_CAP` bound as
`betas` (resolves cold-review m3), tracked where the meter already resolves the model per request.
`client_cost`/`internal`/`proxy_reason` are **not** added here (derived at write time).
- [ ] Failing tests: a report exposes `models`/`models_overflow`; a run that priced two models lists
  both; more than `_NAME_CAP` distinct models sets `models_overflow` and caps the set.
- [ ] Implement; fail→pass. Commit.

### Task 2 — `apply_d6` status mapping (`bench/outcomes.py`, new)
**Consumes:** Task 1, `classify` (S0), `RunOutcome.proxy/stops`. **Produces:**
```
apply_d6(s0: RunStatus, report: ProxyReport, *, leaked: bool, backstop: bool,
         unsafe: bool, bad_bookkeeping: bool, live: bool) -> tuple[RunStatus, str | None]
```
pure, no I/O; implements rows 1-8 and the row-6 corroboration rule, reading `report.cap_hit`,
`report.cut_off`, `report.stops` (`"internal"` for row 2, `"provider"` for row 3's provider-spending
stop — review m3), `report.last_failure` (the pre-classified enum), `report.successes`. The row-1
inputs are explicit flags (the backend/teardown already knows them); `classify` is unchanged.
- [ ] Failing tests: one per row 1-8 with exact spec conditions; review-focus #1 (precedence) and #2
  (row-6 matrix + last-failure/parallel/post-revocation); a graded run with ≥1 success untouched.
- [ ] Implement; fail→pass. Commit.

### Task 3 — `end.proxy` + `cost_source` + `run_cost` (`bench/ledger.py`, write path)
**Consumes:** Tasks 1-2. **Produces:** the `end` record gains the `proxy` object (field list above;
`internal` = `"internal" in report.stops`; `proxy_reason` = `apply_d6`'s reason; `client_cost` =
`run_cost(m)` float) and `cost_source`; `run_cost` selection with the row-5 null-`client_cost`
fallback (`known/1e6` USD, `cost_source="proxy"`). A non-proxy run writes neither (X18).
- [ ] Failing tests: a proxy run's `end` carries the full `proxy` object, `cost_source="client"`,
  `run_cost == client_cost`; a row-5 null-cost run → `cost_source="proxy"`, `run_cost == known/1e6`
  (review-focus #3); `proxy_reason` equals `apply_d6`'s reason per row (review-focus #5); a
  non-proxy run's `end` is byte-identical to today (review-focus #4).
- [ ] Implement; fail→pass. Commit.

### Task 4 — recognize the new statuses: classify, breaker, exclusions, schema (`classify.py`, `ledger.py`, `stats.py`, `e4.py`)
**Consumes:** Tasks 2-3. **Produces:**
- `classify.INFRA_SUBSTATUSES` gains `"billing"` (and `"proxy"` already present) so the
  `(status=="infra_fail") == (sub in INFRA_SUBSTATUSES)` invariant test keeps passing (review m1).
- `classify.NOT_AN_ATTEMPT` gains `"billing"` (sub-status based); `_infra_count` counts a
  sub-status `"proxy"` run as an attempt **unless** `end["proxy"]["proxy_reason"] == "internal"`;
  a run with no `proxy`/`proxy_reason` counts as today.
- `stats.py` never excludes an `agent_fail/budget` run for its status (stays in the cost set).
- `e4.py` schema + validator admit `end.proxy`, `cost_source` and the new sub-statuses.
No new `RunStatus` type (sub-status is open `str`).
- [ ] Failing tests: the `INFRA_SUBSTATUSES` invariant holds for `billing`/`proxy`; breaker counts a
  `proxy`/`refused` run as an attempt, a `proxy`/`internal` run not, exempts every `billing` run;
  `agent_fail/budget` survives exclusion and stays in the cost set; `e4.py` validates an `end.proxy`
  record and rejects a malformed one; an old `end` with no `proxy_reason` counts as today.
- [ ] Implement; fail→pass. Commit.

### Task 5 — part integration + drift + full checks
- [ ] Integration from a `RunOutcome` (proxy) through `classify`→`apply_d6`→`end` for a graded run,
  a capped run (row 5), an internal-error run (row 2), a cut-off run (row 3) and a row-6 refused
  run; plus a non-proxy run unchanged (X18).
- [ ] `drift-checker` vs D6 (status rows, `end.proxy`, cost_source; confirm the deferred counts are
  genuinely report-scope). Fix code or amend spec; note decisions in `MEMORY.md`.
- [ ] Full `CLAUDE.md` check set + `python scripts/check_denylist.py`; `code-review`. Confirm X18
  (`tests/bench/test_pilot.py`, the `api-key` grading path) unchanged. Commit + push.

## Roadmap (subsequent parts — each its own cold-reviewed plan)
scheduler/pace (D7: budget-gating, account lock move, `budget` CLI verbs incl. `clear-stop`, stops'
pause-reason/exit-code, `run --key-file` + env/identity checks, confirmation pace, grade-time
predictions scan) → projection (D7 `power`) → rehearsal/smoke (D9) → **report/docs** (the deferred
per-arm counts, `journal_mismatches`, cost cross-check aggregation, schema/runbook). Then the
owner-gated run (Console provider-limit + attestations + freeze tag + re-shared key — not
automatable).
