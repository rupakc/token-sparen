# E4 API-key pilot: a standalone, capped cost probe

Status: revision 4, ready to implement (after cold reviews 1-3). The E4 scheduler, stages, ledgers, quota
journal, power step, anchors, gate and reports (`2026-11-27-token-sparen-m5.md`) are **not used
and not changed**. The pilot is not a stage.

## Owner decisions (2026-11-30)

- The API key supplied by the owner pays for the pilot. Planned spend is at most **$50**. An
  overshoot of 10-20 % is accepted, so **$60** is the ceiling. The extra absorbs overshoot only
  and never funds another attempt.
- The owner chose to keep the supplied key. A new key, a dedicated workspace and a Console limit
  are recommended, not required. Afterwards the key file and the raw pilot logs are deleted and
  the owner is advised to revoke the key.
- The v1.0 gate stays. The pilot measures cost, wall time and arm liveness only. It supports no
  claim, sizes nothing, is never graded and is never published.

## Design

### D1. Runner: `bench/pilot.py` (`python -m bench.pilot`)
- A linear driver around `DockerBackend.run`. In a fresh process, importing `bench.pilot` must
  load none of `bench.cli`, `scheduler`, `ledger`, `quota`, `stages`, `grade`, `gate`, `power`,
  `anchors`, `report` (tested through `sys.modules`). `bench.backends` already meets this.
- Constants in code, with no override on the command line or in the environment:

  | What | Value |
  |---|---|
  | Tasks, in order | `django__django-11885`, `sphinx-doc__sphinx-10435`, `django__django-9296`, `sphinx-doc__sphinx-9698` |
  | Arms per task, in order | `baseline`, `token-sparen` (8 attempts in all) |
  | Model | `claude-sonnet-5-5` |
  | Effort, turns, timeout | `high`, 80, 3600 s (as in screening) |
  | CLI budget per attempt | `--max-budget-usd 2.00` |
  | Committed per attempt | $6.00 (8 x $6 = $48) |
  | Seed, campaign, stage labels | 0, `pilot-20261130`, `pilot` (container labels and key ids only) |

  The tasks are 2 per repository from the Mini pool, drawn with `random.Random(20261130)`. They
  were fixed before any run.
- Commands: `init --workspace W --commit SHA`, `smoke --key-file F` (attempts 1-2),
  `rest --key-file F --owner-approved-smoke` (attempts 3-8) and `status`. `--key-file` is
  required: there is no environment fallback. macOS and Linux only. An attempt starts at most
  once, with no retry and no resume of an attempt. Running
  `smoke` or `rest` again goes on with the next attempt only when D2 allows it. Every attempt starts from an empty state directory.
- `init` takes the toolchain, templates and dataset from `W` (layout as in `bench/README.md`),
  which must lie outside any git work tree. After `git fetch origin main`, `SHA` (40 hex) must
  be an ancestor of, or equal to, `origin/main`, and must be the clean checkout's `HEAD`. The
  plugin is exported from it by an explicit commit mode of `bench.freeze.freeze`; the tag rule
  and `dry_run` keep their meaning.
- `init` writes `plan.json` once: every constant above, the workspace path, `SHA`, the plugin
  hash, the Claude Code version from `toolchain/pins.json`, sha256 tree hashes of `toolchain/`
  and both templates (names, modes, contents and link targets), the dataset sha256 and the four
  image ids. `load_dataset_rows` supplies the problem statements, and an empty one is refused.
- Before each attempt is committed, the runner checks all of it again: the code constants equal
  `plan.json`, the checkout is clean at `SHA`, every hash and image id matches, and the problem
  statement is not empty. A mismatch starts nothing and commits nothing.

### D2. Budget and stops
- The state is `<home>/.token-sparen-bench/pilot/`, with `<home>` from
  `pwd.getpwuid(os.getuid()).pw_dir`. The runner refuses to run when `$HOME` differs or
  `TOKEN_SPAREN_BENCH_STATE` is set. The runner sets umask 077 first. The directories it creates
  and its plan, attempt, result and lock files are 0700/0600, owned by the user, no links. The
  frozen plugin (0444/0555), the secret files (0400) and the container outputs keep their own modes.
  Tests replace the home lookup inside the process only, never through the environment.
- The runner holds its own lock in the state directory (`jsonstore.locked`, `timeout=0`) for its
  whole life. `locked` creates missing parents, so `init` first makes the state directory with
  an exclusive `mkdir`, and the other commands check the directory and `plan.json` first. It does not claim to exclude the E4 scheduler: the container checks (D4) reduce
  that risk, and no E4 campaign may run during the pilot.
- `init` refuses an existing state directory; the other commands refuse a missing directory or
  `plan.json`. Nothing recreates either. Deleting the state by hand is out of scope.
- **Commit first.** Attempt N starts only if attempts 1..N-1 each have a valid `result` with
  verdict `go`, and no `attempt-N` exists. `attempt-N.json` is created with `O_CREAT|O_EXCL`,
  written, and synced (file, then directory) before any `docker run`. Every sync uses
  `fcntl.F_FULLFSYNC` where it exists (macOS), else `os.fsync`; `init` also syncs the parents. From then on its $6 is
  committed for good. The committed total is $6 x the number of `attempt-*` files, whatever
  they contain.
- **One atomic result, no STOP file.** When the run and the checks after it are done, one
  `result-N.json` (temporary file, fsync, rename, directory fsync) holds the measurements, the
  verdict (`go` or `stop`) and the reason. A missing, unreadable or invalid result, or any
  verdict but `go`, blocks every later attempt. So a crash at any point after the commitment
  stops the pilot for good. `status` still works and shows the reason.
- The verdict is `go` only if **all** of these hold:
  - the cost (`run_cost`) is finite, not negative and at most $6.00;
  - the init model equals the plan's model and every `modelUsage` model has a price
    (other models are listed in the result, not refused);
  - the Claude Code version equals the plan's, and `apiKeySource` equals
    `ANTHROPIC_API_KEY`. `RunMetrics` does not change (E4 ledgers store it whole): the pilot reads
    the field from the first init record of `stream.jsonl` with its own size-capped, no-follow
    reader, after the leak scan and the output audit. The docs lookup did not confirm that value verbatim, so any
    other value stops the pilot for investigation;
  - the plugin hash still verifies, the post-run container check is clean, and no leak was found;
  - the status is `ok` or `agent_fail`, or it is a **budget end**: the status is exactly
    `infra_fail/unknown`, the result subtype is `error_max_budget_usd`, `exit.json` reports
    `patch_exit` 0 and `timed_out` false, `state-out` exists, and the outcome has no problems
    (no load, bookkeeping or patch problem), and both `pending_api_failure` and
    `api_error_status` are none. `classify` does not change. The arm must also be
    live (`is_live`);
  - for **every** status, `load_problems` is empty, the arm is live, and both
    `pending_api_failure` and `api_error_status` are none (`classify` checks a timeout first).
- A timeout that leaves no result record has no cost, so it stops the pilot although its status
  is `agent_fail`. Any exception after the commitment, `UnpricedModel` included, is a stop.
- Per the Claude Code docs, `--max-budget-usd` uses a client-side estimate that spend can pass.
  So $6 is headroom, **not a proven bound**, and $60 is a target the code cannot guarantee. A
  provider-side limit is the only independent stop. Console workspace limits are monthly (a
  November limit frees up again on 1 December). The committed total here never resets, so the
  runner has no month rule.

### D3. Credential
- `DockerBackend` gets `credential: Literal["oauth", "api-key"] = "oauth"`. With `api-key` it
  reads `ANTHROPIC_API_KEY` only from the private mapping the pilot passes in, and raises
  `BackendError` before anything starts when it is missing or empty. The value reaches the
  container only as the existing read-only 0400 file. `TSB_CREDENTIAL=api-key` is passed (by
  name) only for `api-key`. `RunRequest.max_budget_usd` is optional and defaults to none, so the
  E4 argv and container environment stay byte-identical.
- `entry.sh`: without `TSB_CREDENTIAL` it behaves exactly as today. With `api-key` it unsets
  `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` and `CLAUDE_CODE_OAUTH_TOKEN`, requires a readable,
  non-empty secret file and sets only `ANTHROPIC_API_KEY`, only on the agent command. Any other
  value aborts before the agent starts.
- The pilot refuses to run when any of the three variables is set in its own environment. The
  file checks of `read_token` move unchanged to `bench/credentials.py` (`CliError` too), and
  `bench.cli` imports them back from there. The pilot also requires the `sk-ant-api` prefix.
  The E4 path gets no new prefix rule.
- Leak scan: `scan_for_token` already covers the exact key value (raw, base64 in every
  alignment, percent-encoded), and the pilot always passes that value. The shared patterns, the
  predictions scan and the report scan do not change. Claim: no run output that is kept holds
  the **full** key in a scanned form. Fragments and compressed forms are not covered.
- Per-run secret directories live under `<state>/secret/`. Leftovers are purged at the start of
  `smoke` and `rest` (even when the command then refuses to start) and at their end, under the
  lock, and only while no bench container exists.
- The agent runs as the same uid as Claude Code and can read the key inside the container. This
  is disclosed; the owner is advised to revoke the key afterwards.

### D4. Containers
- Before the commitment and after the run, `docker ps -a --filter label=tsb.campaign` must list
  nothing. A Docker error counts as a failure. These checks use the backend's own Docker client
  and environment, so both see the same daemon. `DockerBackend.run` keeps its own cleanup of the
  attempt's container name and key. Beyond that the pilot removes nothing: it stops and prints
  the container name and the `docker rm -f` command.
- If the runner is SIGKILLed, its container can keep running until its own timeout or budget
  limit. Its $6 is already committed, and the missing result blocks any later attempt.

### D5. Order
1. Implement test-first with a fake Docker runner and no network. Run the full battery, the
   drift check and a code review, then push `main`.
2. Build the toolchain, the two arm templates and the dataset, and pull the four images. None of
   this uses the key.
3. `init`, then `smoke`. Report the measured cost and time; the owner compares the cost with the
   Console usage. `rest` starts only after the owner approves in chat.
4. `rest`, then a private summary: measured cost and wall time per arm, and a projection for
   screening and confirmation that states its uncertainty (8 runs, 4 tasks). Then the cleanup
   the owner asked for.

## Acceptance tests

| # | Failure | Test |
|---|---|---|
| P1 | more than 8 starts, or one attempt started twice | repeated and concurrent commands never exceed the fixed sequence |
| P2 | the count resets | changed `$HOME`, the state override, existing or missing state, empty or truncated attempt files, a different key |
| P3 | a start before its commitment is durable | the fake runner sees the fsynced attempt file at `docker run` |
| P4 | a stop is lost | a kill after the commitment, during the run, before the result's temporary file, before its rename: no later start each time; one test per `go` condition |
| P5 | the key reaches argv, the container environment, logs, stdout, stderr, state or results | every captured surface is scanned for the full key |
| P6 | a wrong, missing or empty credential | backend and `entry.sh` (run under `sh`) cases; the pilot's own environment |
| P7 | a key leak is missed | raw, base64 and percent-encoded exact key: quarantined and stopped |
| P8 | E4 changes | snapshots of E4 argv, container environment and the agent environment from `entry.sh`; an E4 `end` record; E4 token acceptance and scan results as before; the existing bench tests pass |
| P9 | pilot data reaches E4 | the `sys.modules` test; a full fake pilot writes only under its own state directory |
| P10 | leftover containers or secrets | found before: no commitment, no start; found after: stop; secrets purged only when no container exists |
| P11 | an infrastructure failure passes as a budget end | the subtype combined with auth, rate, API, load, bookkeeping, patch, timeout, a pending API retry and API statuses (400, 402, 404): each stops; only the clean case goes on |
| P12 | `rest` without a clean, approved smoke | refused without the flag, with a missing result, or with a `stop` verdict |
| P13 | changed inputs | a changed constant, dataset, toolchain, template, image, plugin, checkout or an empty statement: refused before the commitment |

## Review log

- **Review 1** (4 blockers, 7 majors, 4 minors): most findings came from adding the pilot to the
  E4 scheduler, so revision 2 moved it out. Settlements, resumes, grading, preflight, `--limit`
  and `--cap` were removed.
- **Review 2** (3 blockers, 5 majors, 5 minors):
  - B1: home directory from the password database. B2: one atomic result that carries the
    verdict, no STOP file. B3: `bench/credentials.py`, the pilot's own lock, a `sys.modules` test.
  - M1: the month rule is removed (the committed total never resets; the Console limit is now
    optional). M2: the lock claim is narrowed. M3: a strict budget end. M4: no change to the
    shared scans or the E4 prefix rule; P8 is wider. M5: literal inputs and a pinned `plan.json`.
  - All five minors are covered in D1-D4.
- **Review 3** (3 blockers, 5 clarifications), all accepted: B1 `RunMetrics` unchanged, with a
  separate reader; B2 API failure fields must be none; B3 the permission rule covers only
  runner-created files. The five clarifications are settled in D1-D4. The fixes are narrow, so
  there is no fourth spec review; the drift check and the code review check them before any
  paid run.
