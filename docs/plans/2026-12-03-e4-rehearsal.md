# E4 Rehearsal: the rehearsal id and `proxy rehearse` (R1, D9) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans (native) or
> superpowers:subagent-driven-development. Steps use checkbox (`- [ ]`) syntax.

**Goal:** Build the per-stage/arm **rehearsal id** (a sha256 over a labeled file set) and the offline
`python -m bench proxy rehearse` command (record and check modes) that exercises the real proxy +
backend + `entry.sh` against a scripted fake Messages API on the host, with no key and no cost, and
writes the passing check-mode file (with the current id) that `smoke` and `run` will require. This
is the D9 foundation: `run_open` already requires a 64-hex `rehearsal_id`, and no paid command can
run without a passing rehearsal for its stage+arm.

**Architecture:** A new module `bench/rehearse.py` plus a scripted fake Messages API
(`bench/rehearse_fake.py`) and fixtures. The parent process (`proxy rehearse`) holds the real account
lock, creates a temporary budget state per arm under `W/rehearsal/state/<random>/`, keeps a random
fake key in memory, and spawns child runner processes; it passes the fake key to each child over a
stdin pipe (never argv/env/file). Each child does recovery then one `DockerBackend.run` with
`credential="proxy"` and a `ProxyFactory(upstream=<fake API>)` pointed at its temporary state. Check
mode asserts the six properties of spec 1019–1031; record mode logs observed tools/types. The
rehearsal id reuses the `scripts/plugin_hash.py` tree-hash style (path, type, exec bit,
content/link, sorted, per-root label).

**Spec:** `docs/plans/2026-11-30-e4-credential-proxy.md` — **D9** (933–1033): the rehearsal id
(935–960), images/disk (962–964), the R1 process model (966–998), record mode (1000–1013), check
mode + the six checks (1014–1033).

## Scope and deferrals

**In scope:** the rehearsal-id function; `proxy rehearse --out W --stage S [--arm A] [--record
--model ID]`; the fake Messages API; the parent/child orchestration (temp state per arm, account
lock, pipe-passed fake key, leftover-container purge); record mode (observed tools/types/expanded →
`W/rehearsal/observed-<stage>-<arm>.json`, never a pass; id = fixed text `record`); check mode (the
six checks → `W/rehearsal/<stage>/<arm>.json` with the id); the images/disk pre-check.

**Deferred to their own D9 sub-parts:** paid `smoke` + `smoke_result` + the clean definition +
attempts (D9c); `budget reconcile` + checkpoints (D9d); `stage_fixed` (its own part — though `run`
already references it). This part does **not** wire `smoke`/`run` to *require* the rehearsal file;
it only *produces* it and the id. The id's consumption by `run_open` already exists (the factory
takes a `rehearsal_id`); wiring `cmd_run`/`cmd_smoke` to pass the current id and refuse without a
passing file is the run-path / smoke parts.

## Global constraints

- Python ≥ 3.11, stdlib only. Every task ends green on `pytest <touched>`, `mypy --strict
  token_sparen bench`, `ruff check .`, `ruff format --check .` (repo-wide), `check_denylist`.
- Offline and free: R1 uses **no** real key, **no** real budget state (except the parent's D5
  pre-check, read-only), and never reaches the network — the proxy forwards only to the in-process
  fake Messages API. The fake key is random per state, held only in the parent's memory, and passed
  to children over stdin (never argv/env/file). It appears in no record, log, repr or exception.
- The rehearsal scope `rehearsal` (R=M, cap=20×M) is valid **only** in the rehearsal code path; real
  commands refuse it. Only this internal path may redirect the budget state or accept the fake
  upstream (`require_real_state`/the real factory never do).
- POSIX only (like every real command); refuse on Windows via the existing host check before any
  write. Needs `prepare images` (the backend never pulls) and 30 GB free disk, else refuse first.
- Commits end with the `Co-Authored-By: Claude Opus 4.8 <noreply@anthropic.com>` trailer.

## Review focus

- **An input of the rehearsal id changes** (a bench source file, the fake script, a check, the
  toolchain/template/plugin) → a new id; a repeat with no change → the same id (so no extra smoke
  attempts). (Task 1.)
- **The fake key leaks into a container surface** (env, `/proc`, mounts, `docker inspect`) or any
  output → check 5 fails; but the fake upstream does receive it. (Task 6.)
- **A child is SIGKILLed mid-run** → the next start removes the container and closes the open run
  with its reservations charged in full (check 6). (Task 7.)
- **A crash leaves a temp state** → it is never reused; a later rehearsal makes a fresh `<random>`.
  (Task 4.)
- **Record mode meets a tool/type not in the policy** → written to the observed file, never counted
  as a pass. (Task 5.)

---

### Task 1: The rehearsal id

**Files:** Create `bench/rehearse.py` with the id function; Test: `tests/bench/test_rehearse.py`.

**Interfaces — produces:**
- `REHEARSAL_SOURCES: tuple[str, ...]` — the bench files of spec 937–939 (`proxy.py`,
  `proxy_policy.py`, `proxy_meter.py`, `budget.py`, `budget_log.py`, `backends.py`, `leak.py`,
  `streamjson.py`, `classify.py`, `liveness.py`, `scheduler.py`, `arms.py`, `arms.toml`, `patch.py`,
  `prompt.md`, `container/entry.sh`) plus the rehearse code + fixtures (`rehearse.py`,
  `rehearse_fake.py`, and the fixtures dir). `scheduler.py` is hashed whole (its bytes include the
  `RunSettings` values; hashing the file is a superset of "the values of `RunSettings`" and is
  simpler and strictly safe — note for review).
- `rehearsal_id(*, stage: str, arm: str, policy_text: str, toolchain: Path, template: Path,
  plugin_hash: str, model: str | None) -> str` — sha256 hex over the sorted, per-root-labeled
  manifest: for each entry its label, POSIX path (relative to its root), type (file/link), owner
  execute bit, and content bytes or link target. Roots: `bench-source` (REHEARSAL_SOURCES under the
  repo), `toolchain` (the workspace toolchain dir with `pins.json`), `template` (the arm's template),
  plus scalar entries `stage`, `plugin_hash`, and `policy` (the stage's resolved policy text, D3).
  In **record mode** the id is the fixed text `record` (not this hash) — the function returns
  `"record"` when a `record=True` flag is passed (or the caller substitutes it; decide in review).
- Reuse the `scripts/plugin_hash.py` manifest style (concatenate `f"{label}\0{path}\0{type}\0{x}\0"`
  + content, sha256), refusing FIFOs/sockets/devices like `_regular` does; symlinks are recorded by
  target, not refused (entry.sh or templates may link — confirm in review whether any input may be a
  link, else refuse like plugin_hash).

- [ ] **Step 1:** write tests — a fixed fixture tree gives a stable 64-hex id; changing one source
  byte changes it; reordering files does not; two calls with identical inputs match; a missing
  required source raises.
- [ ] **Step 2–4:** fail → implement → verify; `mypy`/`ruff`/format.
- [ ] **Step 5: Commit** — `feat(bench): the per-stage/arm rehearsal id (D9)`.

---

### Task 2: The scripted fake Messages API

**Files:** Create `bench/rehearse_fake.py`; Test: `tests/bench/test_rehearse.py`. Reuse the proxy's
`Upstream` protocol (`bench/proxy.py:117`) and mirror the test double `FakeUpstream`
(`tests/bench/test_proxy.py:188`) — but as shipped code (R1 hashes it), not a test fixture.

**Interfaces — produces:** a `RehearseUpstream(Upstream)` (or a scripted-response server) that
serves, deterministically and with **no cost/network**: streamed text, a tool call + its result, and
an error carrying `retry-after`, with events arriving before the response finishes (for check 3);
and that **records** the Authorization/`x-api-key` it received (so check 5 can assert the fake key
reached the upstream). It costs nothing, so record mode accepts unknown typed tools (check that the
`Upstream` seam the `ProxyFactory` takes via `upstream=` is exactly what this plugs into).

- [ ] **Step 1:** write tests — the fake serves a streamed-text turn, a tool-call turn, and a
  `retry-after` error turn; it captures the inbound key; it needs no socket to the network.
- [ ] **Step 2–4:** fail → implement → verify.
- [ ] **Step 5: Commit** — `feat(bench): the scripted fake Messages API for rehearsal (D9)`.

---

### Task 3: The child runner (recovery + one proxied run)

**Files:** `bench/rehearse.py` — the child entry point. Consumes `DockerBackend(credential="proxy",
factory=...)` (`bench/backends.py:755`), `ProxyFactory(..., upstream=RehearseUpstream())`
(`bench/proxy_factory.py:171`), `recover_open_run` (`bench/recover.py`). Test:
`tests/bench/test_rehearse.py` (with a `FakeDocker` + the in-process fake upstream, as
`test_proxy_backend.py` does).

**Interfaces — produces:**
- `run_child(*, state_dir, budget_json, workspace, stage, arm, fake_key_fd) -> ChildResult` — reads
  the fake key from the stdin pipe (fd), does `recover_open_run` first (D9 l.991), then one
  `DockerBackend.run` of `django__django-9296` with the stage's model/frozen plugin/`RunSettings`,
  the key id `rehearsal/<stage>/<arm>/0/django__django-9296`, run dir
  `W/rehearsal/runs/<random>/a<n>`. The child holds its temp account lock, then `W/bench.lock`, then
  the journal lock (D9 l.994). It uses no stage/ledger/scheduler/grading/preflight/smoke/reconcile.
  Returns the outcome + the artifacts the checks inspect.
- The `ChildResult` carries what the parent's checks need (the run outcome, the recovered-run facts
  for check 6, the container-surface probes for check 5).

- [ ] **Step 1:** write tests — a child run against the fake upstream produces an outcome; the
  container saw only the run token (not the fake key); the fake upstream saw the fake key; recovery
  of a pre-seeded open run settles it.
- [ ] **Step 2–4:** fail → implement → verify.
- [ ] **Step 5: Commit** — `feat(bench): the rehearsal child runner (recovery + one proxied run) (D9)`.

---

### Task 4: The parent orchestration (lock, temp state, pipe, purge)

**Files:** `bench/rehearse.py` — the parent. Consumes `budget.account_lock`, `Budget.create`, the
host check. Test: `tests/bench/test_rehearse.py`.

**Interfaces — produces:**
- `rehearse(*, workspace, stage, arms, record, model, …) -> RehearseResult` — holds the **real**
  account lock (so no paid command runs concurrently), and for each arm: a fresh
  `W/rehearsal/state/<random>/` with its own journal + account lock + `budget.json`; the rehearsal
  code writes `host`/`init`/`authorise` itself (scope `rehearsal`, R=M, cap=20×M, the applicable
  policy hash, today's date, fixed test attestations); a random fake key kept in the parent and
  passed to each child via a stdin pipe. Before each arm, purge leftover `rehearsal`-campaign
  containers and confirm none remain, else refuse. Temp states from a crash are never reused; delete
  on success.
- The identity is passed to recovery as arguments (the `budget.json` path, the workspace, the state
  dir), per spec 975; only the rehearsal code may pass non-real ones.

- [ ] **Step 1:** write tests — the parent makes a fresh `<random>` state per arm; the fake key
  reaches the child only via the pipe (never argv/env/file); a leftover container makes it refuse; a
  crashed state is not reused; states are deleted on success.
- [ ] **Step 2–4:** fail → implement → verify.
- [ ] **Step 5: Commit** — `feat(bench): the rehearsal parent orchestration (D9)`.

---

### Task 5: Record mode

**Files:** `bench/rehearse.py`. Test: `tests/bench/test_rehearse.py`.

**Interfaces — produces:** record mode (`--record --model ID`, no stage section needed): the stage
model is `--model`; `CTX`/max-output/`M` come from `[models]`; a model not in `[models]` is refused
and written down. It accepts any top-level field/tool type/content type/context edit except what D3
can never allow, writes observed typed tools + the largest `expanded` to
`W/rehearsal/observed-<stage>-<arm>.json`, and **never counts as a pass**. The id is the fixed text
`record`.

- [ ] **Step 1:** write tests — a record run with a tool/type not in the policy writes it to the
  observed file and does not produce a passing check file; a model not in `[models]` is refused and
  recorded.
- [ ] **Step 2–4:** fail → implement → verify.
- [ ] **Step 5: Commit** — `feat(bench): rehearsal record mode writes observed tools/types (D9)`.

---

### Task 6: Check mode, checks 1–5

**Files:** `bench/rehearse.py`. Test: `tests/bench/test_rehearse.py`.

**Interfaces — produces:** check mode (no `--record`) enforces the stage's resolved policy and writes
`W/rehearsal/<stage>/<arm>.json` with the id + each check's result; a new result replaces only the
same stage+arm file. Checks (spec 1019–1029): (1) Claude Code starts with the scrub off and
`apiKeySource == ANTHROPIC_API_KEY` in its init record; (2) the container reaches a `127.0.0.1`
listener through `host.docker.internal`; (3) streamed text + a tool call with its result + a
`retry-after` error all work, events arriving before the fake upstream finishes; (4) no refusals
(probes excepted), WebSearch not offered, the D8 tool-search rules hold; (5) the planted fake key is
in no container surface (env, `/proc`, mounts, `docker inspect`) and no output, but the fake upstream
received it.

- [ ] **Step 1:** write tests — each check passes on a conformant run and fails on a planted
  violation (e.g. a key echoed into a mount fails check 5; a refusal fails check 4).
- [ ] **Step 2–4:** fail → implement → verify.
- [ ] **Step 5: Commit** — `feat(bench): rehearsal check mode, checks 1-5 (D9)`.

---

### Task 7: Check 6 (SIGKILL mid-run recovery)

**Files:** `bench/rehearse.py`. Test: `tests/bench/test_rehearse.py`.

**Interfaces — produces:** for check 6 the parent kills the first child with SIGKILL during its run,
then starts a second child that does **only** recovery and records what it finds: the container's
requests fail, and the next start removes the container and closes the open run with its reservations
charged in full. Both children of check 6 share one temp state and the same fake key (spec 983, 996).

- [ ] **Step 1:** write tests — after a SIGKILLed first child, the second child's recovery removes
  the container and the journal shows the open run closed with reservations settled in full.
- [ ] **Step 2–4:** fail → implement → verify.
- [ ] **Step 5: Commit** — `feat(bench): rehearsal check 6 (SIGKILL recovery) (D9)`.

---

### Task 8: `proxy rehearse` CLI wiring; integration, drift, gate

**Files:** `bench/cli.py` (the `proxy rehearse` subparser + handler; a `proxy` command group may be
new), `bench/README.md`, the spec's doc/schema list. Test: `tests/bench/test_rehearse.py`,
`tests/bench/test_bench_cli.py`.

- [ ] **Step 1:** a CLI test — `proxy rehearse --out W --stage screening` (dry-safe harness) runs
  every arm, writes the check files with the id, and refuses on Windows / without images / without
  disk; `--record --model ID` writes the observed file.
- [ ] **Step 2: Full gate** — `pytest` (coverage ≥ 90 %), `ruff check .`, `ruff format --check .`,
  `mypy --strict token_sparen bench`, `evals/e2/run.py --strict`, perf. Report failures by name.
- [ ] **Step 3: Drift-check + commit** — `drift-checker` against D9 (933–1033, R1 only); record
  decisions in the repo `MEMORY.md`; `check_denylist`; commit `feat(bench): the proxy rehearse command (R1, D9)`.

---

## Self-review notes & open questions for the cold review

- **Spec coverage:** id 935–960 → Task 1; images/disk 962–964 → Task 4/8; process model 966–998 →
  Tasks 3–4, 7; record 1000–1013 → Task 5; check mode + 6 checks 1014–1033 → Tasks 6–7.
- **Open questions (flag for the reviewer):**
  1. Can the six checks be exercised with the existing `FakeDocker` + in-process fake upstream (as
     `test_proxy_backend.py` does), or does check 1 (`apiKeySource` in Claude Code's init record) /
     check 2 (`host.docker.internal`) / check 5 (`docker inspect`, `/proc`) need a real container,
     making these tests `docker`-marked (optional, like `test_live_gold_grading`)? If real-container,
     the unit tests assert the *check logic* against synthetic artifacts and a `docker`-marked test
     covers the end-to-end path.
  2. The scripted **fake Messages API transport**: the real proxy forwards over TLS to an `Upstream`.
     Is `RehearseUpstream` an in-process `Upstream` object (no socket), or a real localhost server the
     container-side proxy connects to? Pin which, since checks 2–3 depend on the container actually
     reaching the proxy.
  3. How does R1 observe **check 1's `apiKeySource`** and **check 4's WebSearch-not-offered** — from
     the agent transcript the backend copies out, or from the proxy's seen requests? Name the source.
  4. Is `scheduler.py` hashed whole, or only the `RunSettings` values (spec 939 says "the values of
     `RunSettings`")? Whole-file is safe-superset but changes the id on unrelated scheduler edits —
     confirm the owner's intent.
  5. The id must hash `rehearse.py`/`rehearse_fake.py`/fixtures, which this part creates — confirm
     there is no bootstrap paradox (a file hashing its own current bytes is fine; the id simply reads
     them), and that the fixtures set is enumerable and stable.

---

## Round-1 cold review: resolutions (fold before implementing)

A zero-context cold review returned **2 blockers + 5 majors + minors**, with firm answers to all five
open questions. Resolutions below (verified against the code); apply them, then re-review once.

**B1 — observation sources for checks 1 & 4 (now pinned):**
- Check 1 (`apiKeySource == ANTHROPIC_API_KEY`, scrub off): read from the **copied-out agent
  transcript** — `backends.py` copies transcripts to `/run-out/state-out/` and captures
  `stream.jsonl`; R1 parses Claude Code's init record there. Confirm during Task 6 that the init
  record is actually among the copied-out artifacts (if not, the entry.sh copy-out set must include
  it — note for the run-path/entry.sh owner).
- Check 4 (no refusals / WebSearch not offered / D8 tool-search): the proxy **already enforces**
  D3/D8, so refusals surface in the `ProxyReport` (`last_failure`, the stop reasons). `Observed`
  (`proxy.py:137,163`) captures `tool_types` but is **record-mode only** — so check mode must either
  (a) rely on "the run completed with no refusal/stop in the report" for WebSearch/tool-search, or
  (b) extend the proxy to expose the seen `tool_types` in check mode. Pick (b) if check 4 must
  positively assert "WebSearch not among offered tools"; (a) if "no refusal" suffices. Decide in the
  re-review.

**B2 — test strategy (real container vs FakeDocker):** `proxy rehearse` is inherently an **owner-run
macOS + Docker Desktop command, not a CI step** — checks 1/2/5/6 inspect real container surfaces
(`FakeDocker` only records CLI calls). Rewrite Task 8 step 1: the unit tests assert each **check's
logic** against planted synthetic artifacts (a transcript with/without `apiKeySource`; a mount with a
planted key for check 5; a seeded open run for check 6); a single **`docker`-marked** integration
test (skipped in CI, like `test_live_gold_grading`) covers the real end-to-end path. State plainly
that producing a real passing rehearsal file requires the owner's host.

**M1 — upstream seam:** `Upstream` is a frozen `(host, port, tls)` dataclass (`proxy.py:116`); the
proxy opens a **real socket**. `bench/rehearse_fake.py` is a **standalone loopback socket server**
(promote `test_proxy.FakeUpstream` to shipped code), wired via
`upstream=Upstream(host="127.0.0.1", port=<fake port>, tls=False)`. Drop the `RehearseUpstream(Upstream)`
naming — it is not an `Upstream` subclass.

**M2 — the fake must drive a real multi-turn agent to deterministic termination:** a real Claude Code
run on `django__django-9296` makes an unknown, large number of `/v1/messages` turns. Specify the full
deterministic script: stream text, one tool call + result, one `retry-after` error, then a **final
text turn with no tool calls** that terminates the loop; every turn reports tiny usage so the run
stays under the rehearsal `R = M`; all three target interactions settle before any cap. Unscripted
turns return the terminating final text.

**M3 — `recover_open_run` interface:** real signature is `recover_open_run(budget: Budget, run_id,
*, key, workspace, runner)` (`recover.py:51`), and it raises `RecoveryRefused` on "no open run"
(`:60-61`). `run_child` must build `Budget(state_dir)`, discover the open `run_id` from
`budget.view()`, **skip recovery when none is open** (the first arm has nothing to recover; check-6's
second child does), and pass the fake `key` + a `runner`. Update `run_child`'s signature to carry
what it needs to construct these (drop `budget_json`/`fake_key_fd`-only framing; it reads the key
from the pipe then calls the real API).

**M4 — hash only the `RunSettings` values, not `scheduler.py` whole** (spec 939): whole-file hashing
makes any unrelated `scheduler.py` edit change the id, and under D5 (423, 958-960) an id-input change
mid-stage can **end the campaign**. Hash the serialized `RunSettings` values (effort/turns/timeout…)
as a scalar manifest entry.

**M5 — fake key format:** random but **`sk-ant-api`-shaped** (the proxy validates `_KEY =
sk-ant-api[A-Za-z0-9_-]+`, `proxy.py:52,238`), held only in the parent's memory, same key across
check-6's two children (the `recover` fingerprint check needs it). Never written (the denylist + D2
publication scan refuse `sk-ant-api` — consistent with memory-only).

**Minors:** use `spawn` not fork for children (so the pipe is the only key path and the SIGKILLed
child's in-process listener dies cleanly); `host_check` reads `platform.system()` directly
(`backends.py:234`) so tests monkeypatch `bk.platform.system` (as `test_proxy_backend.py:26`) — on
Linux CI it always refuses, so the logic tests must patch it; refuse symlinks in the id manifest to
match `plugin_hash` (inputs are regular files); `rehearsal_id(..., record: bool)` returns the fixed
text `"record"` when `record=True` (one clean interface); Task 1 tests against a controlled fixture
tree (it enumerates files Tasks 2+ create), excluding `__pycache__`/`.DS_Store`; the `proxy` command
group is **new** — mirror the nested `budget` group (`cli.py` `budget_cli.add_parser`).

**Net:** R1 is implementable once these fold in, but its real exercise (a passing rehearsal file) is
an **owner-host** step; CI covers only the check-logic unit tests + a skipped docker-marked test.

---

## Round-2 cold review: resolutions (AUTHORITATIVE — supersede stale task bodies above)

Round-2 verdict: blockers de-risked, mechanisms all exist in code; fold-level edits only. These
pin the open items and OVERRIDE any conflicting earlier task text:

- **Task 1 (id):** `REHEARSAL_SOURCES` **excludes** `scheduler.py`; its `RunSettings` values are a
  scalar manifest entry (M4). (The implemented `bench/rehearse.py` already does this.) The command
  assembler must serialize the stage's `RunSettings` deterministically (json sort_keys) to feed
  `run_settings=`.
- **Check 1 (apiKeySource):** reuse `bench/pilot_verdict.py:49 api_key_source(run_dir)` (reads the
  init record in `stream.jsonl`, checks `== "ANTHROPIC_API_KEY"`). NOT state-out; no entry.sh change.
- **Check 4 (no WebSearch / tool-search):** option (a) — assert `ProxyReport.refusals` is empty
  (probes aside) and `requests > 0`. The proxy already raises `BodyRefused("tool")` for any
  disallowed tool type (`proxy_policy.py:549-553`), so an empty refusal set positively entails "no
  disallowed tool offered." No proxy extension needed.
- **Task 2 (fake upstream):** `bench/rehearse_fake.py` is a **standalone loopback socket server**
  (promote `test_proxy.FakeUpstream` to shipped code), wired via
  `upstream=Upstream(host="127.0.0.1", port=<fake port>, tls=False)` (`Upstream` is a frozen
  `(host, port, tls)` dataclass at `proxy.py:116`, NOT a subclassable protocol). Drop the
  `RehearseUpstream(Upstream)` naming.
- **Test split (supersedes the earlier B2 "owner-host" framing):** checks 1, 2, 3 and the
  "upstream received the key" half of check 5 are exercised **in CI, in-process**, via the
  `FakeDocker(container=<callback>)` pattern (`test_proxy_backend.py:49-80`): the callback opens a
  real socket to the proxy port and sends a real `/v1/messages` to an in-process `FakeUpstream`,
  writing real run-dir artifacts (incl. `stream.jsonl` with the init record). Only the genuinely
  container-level surfaces — `docker inspect`, `/proc`, container env isolation, and the literal
  `host.docker.internal` DNS — need the `docker`-marked integration test. Split per check accordingly;
  keep the coverage gate satisfied by the in-process logic tests.
- **Check 6 (SIGKILL):** `run_child` needs a **recover-only** mode (no run) for the second child
  (spec 997 "does only the recovery"), distinct from the normal "recover-if-open then one run" mode
  (spec 991). Add a `recover_only: bool` to `run_child`.
- **Check 5 evidence crosses child→parent as a boolean/fingerprint**, never the raw key (the fake
  upstream runs in the child; `ChildResult` carries "upstream saw the key" as a bool, not the key).
- `Upstream` is at `proxy.py:116` (not :117).

With these, the plan is implementable; remaining decisions (the exact `RunSettings` serialization,
the per-check assertion details) are settled during implementation against the cited code.

---

## Task 3/4 integration design (grounded in the code; implement next)

Tasks 3 (child) and 4 (parent-setup) are intertwined — the child needs the parent's temp budget
state. Build them together. Mirror `tests/bench/test_proxy_backend.py` + the `test_backends.py`
helpers (`_proxy_journal`, `_proxy_backend`, `FakeDocker(container=...)`, `_proxy_ok`), as SHIPPED
code in `bench/rehearse.py`:

- `bd.REHEARSAL_SCOPE` already exists (budget.py:311-313 admits `(rehearsal_id, scope) ==
  ("record", REHEARSAL_SCOPE)` for record mode, and run_open's rehearsal_id otherwise). Use it.
- **Parent temp-state** `_rehearsal_budget(state_dir, *, workspace, campaign, policy, today) ->
  (Budget, bid)`: `bd.Budget.create(state_dir)`, then `budget.write` three records:
  `init` (budget_id, campaign="rehearsal", workspace=W, workspace_sha256); `authorise`
  (scope=`bd.REHEARSAL_SCOPE`, `cap=20*M`, `r=M` where `M=policy.max_reservation`,
  `provider_limit` large, `price_date=today`, `price_sha256`/`policy_sha256`=policy.sha256 or a
  fixed test hash, `global_inference=True`, `no_priority_tier=True`) — spec 977-978 "R=M, cap=20×M,
  the policy hash, today's date and fixed test attestations". The parent writes `host` via
  `Budget.create` and a `budget.json` IN the state dir (spec 974).
- **Child** `run_child(*, budget, bid, workspace, stage, arm, key, policy, upstream_host,
  upstream_port, toolchain, templates, runner, rehearsal_id, record, recover_only=False) ->
  ChildResult`: build `factory = pf.ProxyFactory(key, budget, bid, bd.REHEARSAL_SCOPE, policy,
  budget.view().salt, workspace=workspace, rehearsal_id=rehearsal_id, upstream=px.Upstream(
  host=upstream_host, port=upstream_port, tls=False))`; discover any open run via `budget.view()`
  and `recover_open_run(...)` (skip when none / catch `RecoveryRefused("no open run")`); if
  `recover_only` stop here (check-6 second child, spec 997); else build
  `DockerBackend(toolchain, templates, runner=runner, environ=..., credential="proxy",
  factory=factory)` and `backend.run(req)` for the rehearsal task
  (`django__django-9296`, key_id `rehearsal/<stage>/<arm>/0/django__django-9296`, run dir
  `W/rehearsal/runs/<rand>/a<n>`). Return a `ChildResult(outcome, …)` with the fields the checks
  read (the run dir for check 1/5 artifacts, the outcome.proxy for check 3/4, a `saw_key` bool from
  the upstream for check 5 — never the key).
- **Key via stdin pipe (spec 982):** the parent passes the fake key to the child over a pipe on
  stdin; use `spawn` so the pipe is the only path. In CI the child logic is tested in-process
  (passing `key=` directly) with `FakeDocker(container=<callback that drives rehearse_fake>)`; the
  real subprocess + pipe is the owner-host path.
- **Test (CI):** set up `_rehearsal_budget` in a tmp dir, a `rehearse_fake.FakeUpstream(
  rehearsal_script())`, a `FakeDocker` whose container callback sends `/v1/messages` through the
  proxy (as `_send_one_request` does) then writes `_proxy_ok` outputs, and assert `run_child`
  returns an ok outcome, `saw_key` True, the container saw only the run token, and a seeded open run
  is recovered. Monkeypatch `bk.platform.system`→Darwin (host_check).
