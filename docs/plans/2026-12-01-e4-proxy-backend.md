# E4 proxy — part "backend and `entry.sh`" — implementation plan

> **For agentic workers:** TDD throughout — failing test first, minimal code, full `CLAUDE.md`
> check set. Steps use `- [ ]`. This is **one part** of the E4 proxy (spec "Order of work" step 2:
> backend and `entry.sh` → outcomes → scheduler and pace → projection → rehearsal and smoke →
> report and docs). Only this part is built here; each later part gets its own cold-reviewed plan.

**Goal:** make a container's agent reach Anthropic **only** through a per-run loopback proxy that
holds the real key, so that one `DockerBackend.run(credential="proxy")` call opens a run in the
journal, runs the container pointed at the proxy, and on the way out always revokes → drains →
settles → closes → scans the **real key** → records any leak stop → quarantines → closes the run —
with the key never in the container and a crash never leaving a usable credential or an unscanned
directory.

**Architecture:** a new `ProxyFactory` (holds the key, `Budget`, scope, policy, host salt) opens
one `Proxy` listener per run inside the scheduler process and returns a `ProxySession`. The backend
mounts only the per-attempt run token and points the container at `http://host.docker.internal:
<port>`. Teardown and a crash-recovery function share the scan→stop→quarantine→`run_close`
sequence. This part produces a `ProxyReport` object and populates `RunOutcome.proxy/stops`; it does
**not** map D6 status rows, serialize `end.proxy`, change the scheduler/CLI, or build
rehearse/smoke/reconcile (later parts).

**Tech stack:** Python ≥3.11 stdlib only; Docker Desktop (macOS); `trustme` (dev) + the 2b
`FakeUpstream`/`Client` fixtures. Built with no key.

**Spec:** `docs/plans/2026-11-30-e4-credential-proxy.md` — D1 (lifecycle, locks, recovery,
hand-over), D2 (credentials, container wiring, leak scan), D4 (teardown/drain references), D9
(key-id/run-dir conventions for `run_open`), D10 (FakeBackend `ProxyReport` for dry runs).
Acceptance families this part must satisfy: X1, X7, X8(recovery rows),
X11(hand-over/scan/recovery rows), X17(FakeBackend `ProxyReport` slice), X18(pilot unchanged,
`api-key` still works, no E4 `api-key`). (X2 queued-at-revocation and X5 streaming are the proxy
part, already built in `proxy.py`/`proxy_gate.py`; not re-tested here.) Built modules it wires in: `bench/proxy.py` (`Proxy`), `bench/budget.py` (engine),
`bench/leak.py`.

## Global Constraints (verbatim invariants)

- Runtime stdlib only; proxy/budget modules import only `streamjson`/`jsonstore` from outside.
- **The real key never enters a container, an argv, a file we write, a log, a `repr`, or an
  exception message.** Only the per-attempt run token (`tsb-run-` + `secrets.token_urlsafe(32)`)
  is mounted (0400). The factory holds the key in memory; the backend reads it **only** to scan
  (via `session.secret`), never writes or logs it.
- **Teardown always runs, and `run_close` is the last record.** After the container ends (or any
  exception after `open`): revoke → remove container → drain ≤120 s → settle → close listener →
  **scan the real key → write any leak `stop` (synced) → finish quarantine → `run_close`** →
  classify. `close()` does **not** write `run_close`; the session exposes a separate stop-write and
  a separate `run_close`. The next run starts only after all of it. At the drain deadline, shut
  remaining upstream sockets and charge each open reservation in full.
- **Quarantine never deletes before its `stop` is synced** — so a closed run never holds leaked
  contents and a genuine leak is never un-recordable.
- **Hand-over = behave as crashed (exit 13).** Two sub-cases, both leave the run open for recovery
  and write no `run_close`/`end`:
  (a) **early/during-run:** a journal failure (write/sync/lock-timeout) after `run_open` was
  attempted, or an unconfirmable container removal → revoke but keep the listener (503 to this
  token thereafter; 401 without it), a **watcher thread** `docker kill`s the container (host
  backstop as fallback), then write nothing more (no scan/stop/quarantine/`run_close`/`end`);
  (b) **teardown-stage:** after the scan, a leak `stop` that cannot be recorded (journal failure)
  **or a quarantine (filesystem) failure** (spec D1 117–118) → stop, write nothing more, do **not**
  `close_run`, leave the (still-leaked) run dir for recovery. The container is already gone here,
  so quarantine never deletes evidence before its `stop` is synced, and a closed run never holds
  leaked contents. An internal proxy error is **not** a hand-over (full teardown + normal `end`).
- **`run_open` has two distinct fields:** `key_id` is the **D9 logical path** (from the `RunReq`,
  e.g. a smoke's `C/smoke-S/A/0/django__django-9296`, a rehearsal's
  `rehearsal/<stage>/<arm>/0/django__django-9296`) — it drives per-key-id attempt counting and the
  per-key-id `internal`-stop rule; `fingerprint` = `budget.fingerprint(salt, key)` is a **separate**
  field. They are never collapsed.
- **Leak reasons / retirement:** `key_hits` → `key_leak`; any other full-scan hit → `other_leak`;
  unreadable-after-chmod → `unscanned`. Only `key_leak`/`unscanned` (= `budget.RETIRING`) carry the
  run's `fingerprint` and retire the key durably across every campaign on the host; `other_leak`
  carries **no** fingerprint and does **not** retire.
- **Budget refusal mapping:** `Budget.write` raises `RecordRefused(code, msg)` with `code ∈
  {shape, funds, ended, stopped, reconcile, retired, open_run, rule}`. `open` maps `funds →
  paused_budget`; every other refusal → `RunNotOpened`. A journal write/sync/lock-timeout failure
  (not a `RecordRefused`) at `run_open` → `RunNotOpened(handover=True)` (exit 13, no listener).
- Only the owning thread touches a TLS socket; other threads use `socket.socket.shutdown` below it.
- Locks: account → `bench.lock` → journal; journal timeout 30 s **is** a proxy hand-over.
- Host check before `run`/recover writes anything: macOS; `DOCKER_HOST` unset or `unix://`; active
  context endpoint `unix://`; `docker info` OS `Docker Desktop`; proxy mode refuses per-arm
  `networks` overrides.
- Pilot untouched: `credential="api-key"` stays for the pilot; **no E4 command selects `api-key`**;
  `read_token` and the pilot's env/command stay byte-identical; image/disk calls need no credential.

## Review focus (from the two cold reviews of the prior draft; each gets a test below)

1. A post-scan `key_leak` stop must be writable — proves `close()` did **not** pre-write
   `run_close` (safety review #1). Test: scan finds a key → `stop` then `run_close` both land, in
   that order, on a still-open run.
2. The scan runs on the **real key**, not the run token (safety #2). Test: `session.secret` is the
   key; a planted `sk-ant-api…` in an output quarantines; the `tsb-run-…` token in an output does
   **not**.
3. Crash recovery of a run left open (general #B2 / safety #3). Test: a run dir left open →
   recovery settles open reservations in full as `estimated/crash`, scans the key, writes a stop if
   hit, `run_close`; refuses a different campaign/workspace.
4. Every `run_open` refusal is surfaced correctly by the factory (general #M4). Test: the engine
   refusing for each of {other run open, campaign ended, uncleared stop, failed reconcile w/o
   correction, too little left} → `paused_budget` only for too-little-left, else `RunNotOpened`.
5. The open→teardown window is zero (safety #7). Test: an exception thrown immediately after
   `open()` returns still runs full teardown and yields a `ProxyReport`.

---

## Tasks

### Task 1 — Leak scan rework (`bench/leak.py`)
**Produces:** `scan_for_key(paths, key) -> FullScan` (today's hits ∪ `sk-ant-api` forms; unlistable/
unreadable path → fail-closed hit after a `chmod`-as-owner retry, links never followed, still
unreadable → `unscanned`); `key_hits(paths, key) -> bool` (key-only second pass); `LeakInPredictions`
(exception class only — grade-time wiring is the scheduler part); `needles()` extended for
`sk-ant-api` (raw, base64 ×3 alignments std+url-safe, percent-encoded).
- [ ] Failing tests (X1): each `sk-ant-api` encoding found; unreadable-after-chmod → `unscanned`;
  `tsb-run-…` present but **not** a key hit; existing `sk-ant-oat`/unreadable behaviour unchanged;
  `key_hits` true only for the key's own forms.
- [ ] Implement; fail→pass. Keep fail-closed on any unlistable path. Commit.

### Task 2 — `ProxyReport`, `RunOutcome` fields, `StopReason` (`bench/backends.py`, `bench/proxy.py`)
**Consumes:** `Proxy.close() -> ProxyReport` (already built in `proxy.py`). **Produces:**
`RunOutcome.proxy: ProxyReport | None` and `RunOutcome.stops: tuple[StopReason, ...]` (proxy stops
first, then leak stops the backend appends); a `StopReason` type carrying `reason` ∈
{`key_leak`,`unscanned`,`other_leak`,`internal`,`provider`,`overcharge`} and an optional
`fingerprint`. No D6 status logic here (outcomes part). Confirm `ProxyReport` already carries the
fields the backend needs (requests/probes/refusals/models/betas/client_cost/known/estimated/
`cap_hit`/`cut_off`/stops/`internal`/`proxy_reason`); if not, add them in `proxy.py` with tests.
**Ownership of `internal`/`proxy_reason`:** the proxy sets them on its own internal errors; the
backend sets `ProxyReport.internal=true` when it routes a listener/secret/proxy failure (Task 5).
The *derivation of D6 status* from these fields is the outcomes part — not here.
- [ ] Failing tests: `RunOutcome` round-trips `proxy`/`stops`; `stops` ordering proxy-then-leak;
  `ProxyReport` exposes every field the plan's later parts consume.
- [ ] Implement; fail→pass. Commit.

### Task 3 — journal run-helpers + `ProxyFactory` / `ProxySession` (`bench/proxy_factory.py`)
**Consumes:** `Budget` (`budget.py`), `Proxy` (`proxy.py`), the stage's resolved policy, the key,
the host salt. **Produces:** first, three **module-level helpers over `Budget`** (so both teardown
and crash-recovery, which has no live session, drive the same per-run+reason dedup — resolving the
review's Major 2):
```
settle_open_full(budget, run_id, *, reason) -> None   # settle each open reservation in full,
                                                       # estimated; reason "drain" (teardown) or
                                                       # "crash" (recovery)
write_run_stop(budget, run_id, reason, *, fingerprint=None) -> None  # one synced stop; the engine
                                                       # dedups per run+reason, so a reuse is a
                                                       # no-op; fingerprint required iff reason in
                                                       # budget.RETIRING
close_run(budget, run_id) -> None                     # the final run_close; engine refuses it
                                                       # while reservations remain
```
then:
```
ProxyFactory(key, budget, scope, policy, salt)
  .open(req: RunReq) -> ProxySession        # computes M; key_id = req's D9 logical path;
                                             # fingerprint = budget.fingerprint(salt, key);
                                             # writes run_open under the journal lock; mints the
                                             # run token (tsb-run- + token_urlsafe(32)); starts Proxy
ProxySession:
  url: str            # http://host.docker.internal:<port>
  run_token: str
  secret: str         # the REAL key (in memory only), for the backend's scan
  key_id: str         # the D9 logical path (NOT the fingerprint)
  fingerprint: str
  run_id: str
  revoke() -> None
  close() -> ProxyReport   # drain, settle_open_full(reason="drain"), close listener, return report
                           # — does NOT write run_close
```
The session exposes `run_id`/`fingerprint` so the backend calls the module helpers
(`write_run_stop`, `close_run`) itself after the scan — keeping the stop/`run_close` writers shared
with recovery. `open` maps refusals per the Global-Constraints mapping (`funds → paused_budget`,
else `RunNotOpened`; a sync/lock failure → `RunNotOpened(handover=True)`, no listener, no `end`).
- [ ] Failing tests (fake `Budget` + 2b in-process upstream): `open` writes `run_open` (with
  `key_id` = the `RunReq` path and a separate `fingerprint`) then yields a live `url`/token;
  **review-focus #4** — each `RecordRefused.code` mapped (`funds`→`paused_budget`;
  `ended`/`stopped`/`reconcile`/`open_run`/`retired`→`RunNotOpened`); a sync failure at `run_open`
  → `RunNotOpened(handover=True)` with **no** listener (distinct from the plain refusals);
  **#2** `secret` is the key, and the key is absent from every written byte / `repr` / exception
  (while `proxy.py` already guarantees its own `repr`/error hygiene); `close` drains + settles and
  returns a report **without** a `run_close`; then `write_run_stop(...)` then `close_run(...)` both
  land on the still-open run in order (**#1**); a second `write_run_stop` for the same run+reason is
  a no-op; `run_token` matches `tsb-run-` + 43 url-safe chars.
- [ ] Implement; fail→pass. Commit.

### Task 4 — `entry.sh` proxy branch (`bench/container/entry.sh`)
**Produces:** with `TSB_CREDENTIAL=proxy`, a non-empty 0400 secret (run token) and non-empty
`TSB_PROXY_URL`: unset `ANTHROPIC_API_KEY`/`ANTHROPIC_AUTH_TOKEN`/`CLAUDE_CODE_OAUTH_TOKEN` from the
inherited env, then set `ANTHROPIC_API_KEY=<token>` and `ANTHROPIC_BASE_URL=<url>` **on the agent
command only**; abort before the agent on unknown `TSB_CREDENTIAL`; OAuth branch removed; `api-key`
branch unchanged.
- [ ] Failing test (shell harness): agent command sees token+base URL and none of the three
  inherited vars; missing secret/URL aborts; unknown credential aborts non-zero; `api-key` branch
  still works (X18).
- [ ] Implement; fail→pass. Commit.

### Task 4b — `host_check()` (`bench/backends.py`)
**Produces:** `host_check() -> None` (raises `BackendError`): macOS; `DOCKER_HOST` unset or
`unix://`; active-context endpoint `unix://`; `docker info` OS `Docker Desktop`; and a
`refuse_networks_override(arm_cfg)` guard. Owned here because both `run()` (Task 5) and
`recover_open_run` (Task 6) must call it before writing anything (spec D1 lines 89–92, 174); the
scheduler part only invokes it from the CLI.
- [ ] Failing tests (fake `_docker`/`platform`): each of the five conditions fails independently;
  a per-arm `networks` override is refused; all-pass returns.
- [ ] Implement; fail→pass. Commit.

### Task 5 — `DockerBackend` proxy branch, teardown, watcher (`bench/backends.py`)
**Consumes:** Tasks 1–4b. **Produces:** `Credential = Literal["proxy","api-key"]|None` (`oauth`
removed; `None`/`api-key` unchanged, `run` refuses `None`); the `proxy` branch in `run()`:
`host_check()` → existing refusals → `factory.open(req)` → **immediately** enter `try/finally` →
container with the run token as the 0400 secret, `TSB_CREDENTIAL=proxy`, `TSB_PROXY_URL`,
`CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=0`, `ANTHROPIC_BASE_URL` in `HARNESS_ENV` → `wall_s` ends when
`docker run` returns → teardown: `revoke()` → remove container → `close()` (drain +
`settle_open_full(reason="drain")`) → **scan `session.secret` (the real key)** → map the scan to a
reason (`key_hits`→`key_leak`+fingerprint; other hit→`other_leak`, no fingerprint;
unreadable→`unscanned`+fingerprint) → `write_run_stop(...)` → `quarantine()` → `close_run(...)`.
`collect_outcome` only **assembles** `RunOutcome.proxy/stops` from that single teardown scan and the
`ProxyReport` (it does not re-scan). **Two distinct failure classes:**
- **internal** (listener/secret/proxy failure after `open`): full teardown still runs (scan → stop
  → quarantine → `close_run`), `ProxyReport.internal=true`, a **normal** `end` — **not** exit 13
  (spec D1 lines 120–124).
- **hand-over** (spec D1 105–119): (a) a journal write/sync/lock-timeout failure, or an
  unconfirmable container removal → keep the listener open (503 to this token, 401 without it), a
  **watcher thread** `docker kill`s the container (host backstop fallback), write **nothing** more
  (no scan/stop/quarantine/`close_run`/`end`), exit 13; (b) a teardown-stage failure after the scan
  — a leak `stop` that cannot be synced **or `quarantine()` raising** (spec D1 117–118) → write
  nothing more, do **not** `close_run`, leave the run dir for recovery, exit 13. Non-owning threads
  use `socket.socket.shutdown`, never `SSLSocket` methods.
- [ ] Failing tests (fake upstream, fake `_docker`): **X1** key in no container surface
  (`env`/`/proc`/mounts/`docker inspect`) or output, only the fake upstream sees it; happy path
  mounts the **token** not the key and sets the three env values; `credential=None` → `run` refuses;
  **review-focus #5** an exception right after `open` still runs full teardown + yields a report;
  **#1/#2** scan→stop→quarantine→`close_run` order on the real key; **Major 6** reason mapping —
  `key_leak` (fingerprint, retires via the engine), `other_leak` (**no** fingerprint, no
  retirement), `unscanned` (fingerprint, retires); **internal-vs-hand-over (Major 3)** a
  listener/proxy failure → full teardown + `internal=true` + `end`, no exit 13, **vs** a journal
  failure → watcher `docker kill`, exit 13, listener kept, 503-to-token/401-without, nothing written
  (**Major 7**); unconfirmable removal → hand-over; a `quarantine()` failure (or an unsyncable leak
  `stop`) after the scan → hand-over, **no** `close_run`, run dir left for recovery, exit 13 (X7);
  drain deadline charges open reservations in full; `wall_s` excludes teardown.
- [ ] Implement; fail→pass. Commit.

### Task 6 — same-run crash recovery (`bench/proxy_factory.py` or `bench/recover.py`)
**Consumes:** Tasks 1,3,4b,5. **Produces:** `recover_open_run(budget, run_open_rec, *, key,
workspace, state_dir) -> None` (D1): `host_check()` first (D1 line 174), then — for a run left open
on the **same** campaign+workspace (budget id, `budget.json`, workspace hash) — remove leftover
bench containers and confirm none remain (else refuse, write nothing), then reuse the Task-3
helpers: `settle_open_full(budget, run_id, reason="crash")`, scan the run dir for the **real key**,
`write_run_stop(...)` by the same reason mapping as Task 5 (reusing the run's one stop),
`quarantine()`, `close_run(...)`; refuse (change nothing) a different campaign/workspace or a key
whose fingerprint ≠ the run's. The CLI `budget recover` verb and `--without-key`/`--lost-workspace`
are the scheduler part; this builds the reusable function so `run`/`smoke` can close their own prior
open run first.
- [ ] Failing tests (**review-focus #3**, X8/X11 recovery rows): host check runs first; left-open
  run → settle-full-as-crash → scan → stop-if-hit (correct reason/fingerprint) → `close_run`; wrong
  campaign/workspace → refuse, no change; wrong-key fingerprint → refuse; a container still present
  → refuse, write nothing; recovery never adds a second stop for the same run+reason; a crash after
  a `key_leak` stop is recoverable with the key it retired.
- [ ] Implement; fail→pass. Commit.

### Task 7 — `FakeBackend` `ProxyReport` for dry runs (`bench/backends.py`) — D10 slice
**Consumes:** Task 2. **Produces:** `FakeBackend` returns a `ProxyReport` built from the fake stream
(one successful request, `run_cost` as the known charge, no refusals), plus `cap_hit`/`cut_off`
scenarios, so the existing dry-run pipeline keeps working once the scheduler part switches to
budget. No real-state access; dry-run workspaces only.
- [ ] Failing tests (X17 slice): a dry run yields a `ProxyReport`; `cap_hit`/`cut_off` scenarios
  produce the right report shape; no real `~/.token-sparen-bench` touched.
- [ ] Implement; fail→pass. Commit.

### Task 8 — part integration test + drift + full checks
- [ ] `tests/bench/test_proxy_backend.py`: one `DockerBackend.run(credential="proxy")` against the
  in-process `FakeUpstream` through `ProxyFactory` with a fake `Budget`, asserting `run_open`→(run)
  →revoke→drain→settle→scan(real key)→`run_close`, `RunOutcome.proxy/stops` populated, key absent
  from every captured surface, token mounted; then a killed-mid-run variant recovered by Task 6.
- [ ] `drift-checker` vs D1/D2 (+ D9 key-id/run-dir, D10 FakeBackend). Fix code or amend spec; note
  decisions in `MEMORY.md`.
- [ ] Full `CLAUDE.md` check set + `python scripts/check_denylist.py`; `code-review`. Confirm X18:
  `tests/bench/test_pilot.py` and the `api-key`/`read_token` tests pass unchanged.
- [ ] Commit.

## Roadmap (subsequent parts — each its own cold-reviewed plan, not built here)
- **outcomes** (D6): `apply_d6` status rows 1–8, published per-arm counts, cost cross-check,
  `end.proxy` ledger serialization + `cost_source`, `classify` `billing`/`agent_fail/budget`.
- **scheduler and pace** (D7): remove `quota.py`, move account lock to `budget.py`, budget-gating +
  `paused_*` exit codes, rate handling, `run --key-file` + the three env refusals + identity
  ($HOME/`TOKEN_SPAREN_BENCH_STATE`) check, the `budget` CLI verbs (`init|authorise|status|
  end-campaign|clear-stop|reconcile|recover`), confirmation pace, grade-time predictions scan →
  exit 8 + `env()` stripping.
- **projection** (D7 `power`), **rehearsal and smoke** (D9 `proxy rehearse`, `smoke`, the reconcile
  checkpoints `baseline-smoke-S`/`smokes-S` that gate the first run), **report and docs** (schema,
  counts, runbook/methodology/README, the deferred `recover --without-key`/`--lost-workspace` with
  their manual-Console-revoke runbook note).

## Self-review notes (findings resolved from the 3rd cold review)
- **Blocker 1** (key_id vs fingerprint): fixed — `key_id` is the D9 logical path from the `RunReq`,
  `fingerprint` is a separate `run_open` field; both stated in Global Constraints and Task 3.
- **Major 2** (stop/`run_close` placement): fixed — `settle_open_full`/`write_run_stop`/`close_run`
  are module-level helpers over `Budget`, used by both teardown (Task 5) and recovery (Task 6).
- **Major 3** (internal vs hand-over): Task 5 now specifies and tests both classes distinctly.
- **Major 4** (host check): Task 4b owns `host_check()` with tests; called by Task 5 and Task 6.
- **Major 5** (refusal API): quoted the real `RecordRefused.code` literals; Task 3 maps each.
- **Major 6** (leak-reason→stop mapping + fingerprint-by-reason): pinned in Task 5/6 tests.
- **Major 7** (keep-listener/503/401 + `run_open`-sync-failure): pinned in Tasks 3 and 5.
- **4th-review blocker** (quarantine-failure hand-over): fixed — the hand-over taxonomy now has a
  teardown-stage sub-case (b): an unsyncable leak `stop` **or** a `quarantine()` failure → exit 13,
  no `close_run`, dir left for recovery (spec D1 117–118); pinned by a Task 5 test (X7).
- Minors 8–11: X2/X5 noted as the proxy part; X17 added; `collect_outcome` assembles, not re-scans;
  `internal`/`proxy_reason` ownership stated; `credential=None`/token-format/`wall_s`/drain-reason
  pinned.
- Part boundary matches the spec's order of work; nothing here depends on a later part.
- Owner gates unchanged and out of scope: provider-side spend limit + attestations, signed tags,
  the run itself.
