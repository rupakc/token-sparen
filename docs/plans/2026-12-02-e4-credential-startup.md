# E4 Credential + Startup Checks (D2) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans (native) or
> superpowers:subagent-driven-development. Steps use checkbox (`- [ ]`) syntax.

**Goal:** Make the real `bench run` credential input match D2 — `--key-file` (not `--token-file`),
the `sk-ant-api` prefix check, the three-variable env refusal, the D5 identity guard, grading that
strips all three credential vars, and a publication check that refuses an `sk-ant-api` pattern —
without yet wiring the ProxyFactory (that is the next, separate proxy-orchestration part).

**Architecture:** Extract the credential/identity helpers that already exist in `bench/pilot.py`
(`KEY_PREFIX`, `CREDENTIAL_VARS`, `_refuse_credentials_env`, `_read_key`) and `bench/budget_cli.py`
(`_require_real_state`, `_pwd_home`) into one shared module (`bench/credentials.py`), and have
`bench.cli`'s real `run` path, `bench.pilot`, `bench.preview` (the constant only), and
`bench.budget_cli` all import them — one definition, many callers. Then rewire `cli._real_rig` to
take the already-read key and guard identity + env on `run`; make `grade.LocalSwebench.env()` strip
all three vars; and add the publication `sk-ant-api` refusal.

**Spec:** `docs/plans/2026-11-30-e4-credential-proxy.md` — **D2** (lines 181–222), the startup order
(D1 lines 125–130), the identity rule (D5 lines 455–457).

## Scope and deferrals

**In scope:** `--key-file` replacing `--token-file`; the `sk-ant-api` prefix check (on `run`) and
the three-variable refusal (`ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `CLAUDE_CODE_OAUTH_TOKEN`)
on **`run`, `preflight`, and standalone `grade`** (D2 l.188 names these among this part's commands);
the D5 identity guard (refuse a set `TOKEN_SPAREN_BENCH_STATE` or a foreign `$HOME`) on `run`;
`LocalSwebench.env()` stripping all three; the publication check refusing an `sk-ant-api` pattern;
extracting the shared helpers so pilot/budget_cli/run share one copy (preview shares the constant).
All new refusals on `run` run **before any `workspace.json` write** (D1 l.125 "checks that write
nothing").

**Deferred to the proxy-orchestration part (it needs the key in hand):** constructing `ProxyFactory`
and passing `credential="proxy"`/`factory=` into `DockerBackend`; the teardown + **grade-time
real-key scan** that raises `LeakInPredictions` → **exit 8** (D2 216–218 — it runs *during a real
run's grading*, which has the key; standalone `grade` needs no key, D2 220); `ANTHROPIC_BASE_URL`
joining `HARNESS_ENV` (D2 204). So the real `run` stays non-functional after this part (it already
is — `_real_rig` builds a `DockerBackend` with no `credential`, so `backend.run` raises
`BackendError`); this part only hardens and validates the credential *input* and the
grade/publication scans that need no key.

**D2 l.188 commands not in scope because they do not exist yet:** `smoke`, `proxy rehearse` and
`budget recover` are named in D2's refusal list but have no CLI subcommand today (none in
`cli.py`/`budget_cli.py`). They are built in the rehearsal/smoke and recovery parts; each adds the
same `refuse_credential_env` + identity guard from `bench.credentials` when it is built. Recorded
here so a reader cross-checking D2 l.188 sees the omission is intentional.

## Global constraints

- Python ≥ 3.11, stdlib only. Every task ends green on `pytest <touched>`, `mypy --strict
  token_sparen bench`, `ruff check .`, `ruff format --check .` (repo-wide), `check_denylist`.
- The real key is never put into a child/container environment, argv, a file we write, a log, or
  an exception message (D2 189–190). In particular `_real_rig` must **stop** injecting the key as
  `CLAUDE_CODE_OAUTH_TOKEN` into the container environ (today's `environ | {TOKEN_ENV: token}`) —
  the proxy will mount only the run token; the real key is held in memory for the deferred
  ProxyFactory.
- `read_token` itself does **not** change (D2 183): the prefix check and the env refusal live in the
  caller (`read_key`). Reuse the exact pilot behaviour; do not weaken `read_token`'s 0600/owner/
  no-link checks.
- Identity (D5 455–457): the real `run` refuses a set `TOKEN_SPAREN_BENCH_STATE` / foreign `$HOME`
  via the same `require_real_state` the budget verbs use. Note (from review): once that guard
  passes, `$HOME == pwd_home` and `ACCOUNT_ENV` is unset, so `default_account_dir()` (what
  `ws.account` already returns on the real path, cli.py:222-225 / budget.py:54-57) **equals**
  `require_real_state()`'s directory. The guard is therefore the whole behavioural change; the
  account location `run_campaign` uses is unchanged. Do **not** thread a new `account` parameter.
- Commits end with the `Co-Authored-By: Claude Opus 4.8 <noreply@anthropic.com>` trailer.

## Review focus

- **A real `run` with `ANTHROPIC_API_KEY` (or `ANTHROPIC_AUTH_TOKEN`) set in the env** → refused
  before anything is written (today only `CLAUDE_CODE_OAUTH_TOKEN` is caught). (Task 2.)
- **A `--key-file` whose contents do not start with `sk-ant-api`** → refused. (Task 2.)
- **A real `run` with `TOKEN_SPAREN_BENCH_STATE` set** → refused (identity). (Task 2.)
- **The grader subprocess env** still containing `ANTHROPIC_API_KEY`/`ANTHROPIC_AUTH_TOKEN` → must
  be stripped (today only the OAuth var is). (Task 3.)
- **A report/publication artifact containing an `sk-ant-api` string** → publication refused. (Task 4.)

---

### Task 1: Extract shared credential + identity helpers into `bench/credentials.py`

Pure extraction — the shared functions behave exactly as the copies they replace. Two call-site
updates are *not* behaviour changes but are not import-path-only either, and are listed explicitly.

**Files:** Modify `bench/credentials.py` (add the shared names), `bench/pilot.py` (import them, drop
its local copies, **update its three `_refuse_credentials_env()` call sites to
`refuse_credential_env(os.environ)`** — `:316, :375, :395`), `bench/preview.py` (import `KEY_PREFIX`,
drop its local `KEY_PREFIX = "sk-ant-api"` at `:52`; **preview keeps its own `read_token` + prefix
check and message** — it is the api-key preview product, not `run`, so it does *not* adopt
`read_key`), `bench/budget_cli.py` (import `require_real_state`/`pwd_home`, drop its local `_pwd_home`
`:51` and `_require_real_state` `:58`, and update its internal calls at `:251, :331, :401, :421, :447`
from `_require_real_state(os.environ)` to `require_real_state(os.environ)`; **no back-compat alias**).
Tests: `test_pilot.py`/`test_preview.py` stay green (import-path only for them); `test_budget_cli.py`
**must change its monkeypatch target** from `budget_cli._pwd_home` to `credentials.pwd_home` (`:39`) —
once `pwd_home` lives in `credentials`, `require_real_state` resolves it in `credentials`' namespace,
so patching the old `budget_cli` name has no effect. Update the four direct `_require_real_state`
calls at `test_budget_cli.py:95, 96, 98, 100` to `credentials.require_real_state`.

**Interfaces — produces in `bench/credentials.py`:**
- `KEY_PREFIX = "sk-ant-api"`; `CREDENTIAL_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
  "CLAUDE_CODE_OAUTH_TOKEN")` (reuse `API_KEY_ENV`/`TOKEN_ENV` already imported from `bench.leak`;
  `bench.leak` imports no bench module, so no cycle).
- `ACCOUNT_ENV`, `ACCOUNT_DIRNAME` — **imported** `from bench.budget import ACCOUNT_ENV,
  ACCOUNT_DIRNAME` (budget.py:46-47 is the single source of truth; `bench.budget` imports neither
  `credentials` nor `cli`, so no cycle). `require_real_state`'s moved body references them.
- `refuse_credential_env(environ: Mapping[str, str]) -> None` — raise `CliError` naming any present
  var (pilot's `_refuse_credentials_env` body, now taking `environ`).
- `read_key(path: Path | None) -> str` — `read_token(path)` wrapped (`OSError` → `CliError`) + the
  `KEY_PREFIX` check (pilot's `_read_key` body). Signature is `Path | None` and it **raises
  `CliError` on `None`** ("a real run needs the key file (--key-file)") — born this way in Task 1 so
  Task 2's mandatory-key call type-checks. pilot's `_read_key` is only ever called with a real path,
  so widening the type is harmless to it.
- `pwd_home() -> Path` and `require_real_state(environ: Mapping[str, str]) -> Path` (moved verbatim
  from `budget_cli.py`; `pwd_home` is the monkeypatch seam, now `credentials.pwd_home`).

- [ ] **Step 1:** write `tests/bench/test_credentials.py` asserting the shared names exist and
  behave as the copies did: `read_key` rejects a non-`sk-ant-api` file (`CliError`), rejects `None`
  (`CliError`), returns the key for a good 0600 file; `refuse_credential_env({"ANTHROPIC_API_KEY":
  "x"})` raises `CliError` naming the var and `refuse_credential_env({})` does not; `require_real_state`
  mirrors the four budget-CLI identity cases (set `ACCOUNT_ENV` → `CliError`; foreign `$HOME` →
  `CliError`; `$HOME` matching `pwd_home` → the account dir; `$HOME` unset → the account dir), using
  a `monkeypatch.setattr(credentials, "pwd_home", lambda: tmp_home)` seam.
- [ ] **Step 2:** run (fail — names absent).
- [ ] **Step 3:** move the bodies into `credentials.py`; rewire pilot (import + 3 call sites),
  preview (constant only), budget_cli (import + 5 internal call sites, drop 2 local defs).
- [ ] **Step 4:** run the three callers' suites + `test_credentials.py` green; `mypy`/`ruff`/format
  repo-wide.
- [ ] **Step 5: Commit** — `refactor(bench): share credential + identity helpers in credentials (D2)`.

---

### Task 2: `--key-file`, the prefix + three-var refusal, and the identity guard on `run`

**Files:** Modify `bench/cli.py` — the `common` parser `--token-file` → `--key-file` (**drop** the
`$TOKEN_SPAREN_BENCH_TOKEN_FILE` path-env fallback mention in its help: D2 l.185 "E4 always gives it
a path … so the variable for the file's path is not used"); the module docstring (`:17`) losing the
`--token-file`/`$TOKEN_SPAREN_BENCH_TOKEN_FILE` phrasing; `cmd_run` startup ordering (`:1447`);
`_real_rig` (`:681`); `cmd_preflight` (`:1380`); and `cmd_grade` (`:1534`). Test:
`tests/bench/test_bench_cli.py` (Windows-skipped real-command tests). `read_token`/`TOKEN_FILE_ENV`
stay defined (test_p8 asserts they exist); only the `common` parser and `cmd_run` stop consulting
the path-env fallback (via `read_key(args.key_file)`, which raises on `None`).

**Interfaces — consumes** `credentials.refuse_credential_env`/`read_key`/`require_real_state`/
`CREDENTIAL_VARS`. **Produces:**
- `cmd_run` (`:1447`): `open_workspace` is today a single call shared by both branches (`:1455`).
  Move the write-nothing checks **into the existing `if not dry:` block, before** `open_workspace`
  so they fire first on the real path only, in the D1 order (l.125-130): `_require_benchmark_host()`
  (already first), the stage/model arg checks (write nothing), then
  `refuse_credential_env(os.environ)`, `require_real_state(os.environ)` (identity guard — return
  value unused; it raises on violation), `key = read_key(args.key_file)`. Then `open_workspace` /
  `bind_campaign` / (real branch) `_load_frozen` / `_require_harness` / `_real_rig(ws, key)` as
  today. The dry branch is unchanged. **No `account` threading** (`run_campaign(account=ws.account)`
  stays — it already resolves to the same dir once the guard passes; see Global constraints).
- `_real_rig(ws: Workspace, key: str) -> Rig` (`:681`): takes the already-read key instead of a
  token file; **drops** the `read_token` call and the `environ | {TOKEN_ENV: token}` injection —
  `environ = {k: v for k, v in os.environ.items() if k != TOKEN_ENV}` (strip, add nothing). The
  `DockerBackend` is still built with **no** `credential` (so a real run still raises `BackendError`
  — proxy wiring deferred). `key` is accepted and held for the deferred ProxyFactory (unused this
  part; ruff `select` has no ARG rule, so an unused param is fine — add a short comment).
- `cmd_preflight` (`:1380`): add `refuse_credential_env(os.environ)` as the first statement of the
  real (`else`) branch — after we know `not ws.dry_run` — so a dry preflight with a dev's
  `ANTHROPIC_API_KEY` exported does not fail (D2 l.186-188 defines the refusal for *real* commands).
  Reads no key (D2 l.220).
- `cmd_grade` (`:1534`): split the one-liner so the real branch calls `refuse_credential_env(
  os.environ)` before `_real_grader(ws)`; the `DryGrader` branch does not. Reads no key (D2 l.220).
- `--key-file` stays **optional** on the shared `common` parser (budget/other verbs are unaffected);
  `read_key(None)` raising is what makes it mandatory for `run`.

**Test-fixture migration (the round-2/round-3 concern):** the real-run CLI tests redirect off the
real home today by `monkeypatch.setenv("TOKEN_SPAREN_BENCH_STATE", …)` (`no_real_tools` `:50`,
`dry_ws` `:63`). Once `require_real_state` refuses that env on the real `run` branch, those fixtures
must switch to the budget-CLI `home` pattern: `monkeypatch.setattr(credentials, "pwd_home", lambda:
h)`, `monkeypatch.setenv("HOME", str(h))`, and **unset** `TOKEN_SPAREN_BENCH_STATE`
(`monkeypatch.delenv(..., raising=False)`). `no_real_tools` returns `h / ".token-sparen-bench"` as
the "real account" that must stay untouched. **Blast radius (all consumers inherit the migrated
fixtures):**
  - Dry-run consumers (`test_dry_run_end_to_end_needs_no_quota`, the `dry_ws` build, the
    status/report/analyse tests): unaffected — the dry path uses `ws.account = root/dry-account` and
    never calls `require_real_state`; the home-pattern account dir is simply never created, so each
    `assert not <account>.exists()` still holds.
  - `test_real_campaign_refused_on_windows` (`:199`): unaffected — `_require_benchmark_host()` fires
    first (host OS = nt) before any credential/identity check.
  - `test_real_run_refuses_untagged_freeze` (`:159`): the `run` sub-case (`:170-173`) now needs a
    **valid `--key-file`** (0600, `sk-ant-api…`) and the clean `home` identity so the intended
    `freeze` refusal (inside `_load_frozen`, after `open_workspace`) is the first to fire.
  - `test_dry_workspace_cannot_publish_or_run_real` (`:208`): the `run` sub-case (`:218-220`) needs
    the same **valid `--key-file`** + clean identity so the intended "dry run" refusal (inside
    `open_workspace`) is first to fire.
  Add a module-level `GOOD_KEY = "sk-ant-api" + "A1b2C3d4" * 4` and a tiny helper that writes it to a
  0600 file, used by the two reworked tests.

- [ ] **Step 1: Write the failing tests** (Windows-skipped), migrating the fixtures first: a real
  `run` with `ANTHROPIC_API_KEY` set → exit 2 and **no `workspace.json` written**; with
  `TOKEN_SPAREN_BENCH_STATE` set → exit 2; a `--key-file` lacking the `sk-ant-api` prefix → exit 2;
  no `--key-file` → exit 2 ("needs the key file"); the parser accepts `--key-file` and rejects
  `--token-file`; `preflight` and `grade` with `ANTHROPIC_AUTH_TOKEN` set → exit 2 on the real
  branch; and the two reworked freeze/dry tests above still assert their original refusal with a
  valid key.
- [ ] **Step 2–4:** fail → implement (reuse the shared helpers; hoist the checks before
  `open_workspace`; stop the `TOKEN_ENV` injection) → verify. Note: a real `run` with everything
  valid still ends in the backend's `credential is None` `BackendError` (proxy wiring deferred); the
  tests assert the pre-write refusals, not a completed run.
- [ ] **Step 5: Commit** — `feat(bench): run/preflight/grade take --key-file, refuse credential env + foreign state (D2)`.

---

### Task 3: `LocalSwebench.env()` strips all three credential vars

**Files:** Modify `bench/grade.py:266-284` (`env()`), currently pops only `TOKEN_ENV`. Import
`CREDENTIAL_VARS` from `bench.credentials`. Test: `tests/bench/test_grade.py`.

**Interfaces — produces:** `env()` pops all of `CREDENTIAL_VARS` (reuse the shared constant) so the
grader subprocess never sees any of the three (D2 216). No other `env()` behaviour changes (it still
pops `DOCKER_DEFAULT_PLATFORM` and sets the grading HOME/XDG/cache vars).

- [ ] **Step 1: Write the failing test** — construct `LocalSwebench` with a fake `_environ` holding
  all three vars, assert `env()` contains none of them (and still sets `HOME` to the grading home).
- [ ] **Step 2–4:** fail → pop all three (`for v in CREDENTIAL_VARS: env.pop(v, None)`) → verify.
- [ ] **Step 5: Commit** — `feat(bench): the grader env strips all three credential vars (D2)`.

---

### Task 4: Publication check refuses an `sk-ant-api` pattern

**Files:** extend `bench/report.py`'s private-data scan `scan_private` (`:125-145`), which already
runs at both report-write (`:1012`) and `publish` (`:1038`) via `_env_scan` and today carries the
`_OAT` (`sk-ant-oat`) pattern (`:67`). Add a module-level `_API = re.compile(r"sk-ant-api[A-Za-z0-9_-]{8,}",
re.ASCII)` (mirroring `_OAT`'s `{8,}` quantifier and `proxy._KEY`'s shape — **not** `+`, to keep the
false-positive rate as low as `_OAT`'s) and, inside `scan_private`, **append** a hit
`"Anthropic API key pattern"` to the returned list when `_API.search(text)` (alongside the `_OAT`
append at `:143-144`). `scan_private` returns descriptions; the **callers** (`:1012/:1038`) raise
`PrivateDataError` when the list is non-empty — do not raise inside `scan_private`. Do **not** import
`bench.proxy` (it would pull `proxy_wire` et al. into `report.py`) and do **not** use
`leak.scan_for_key` (it encodes actual key bytes and only has `sk-ant-oat`). Test:
`tests/bench/test_report.py`.

- [ ] **Step 1: Write the failing test** — `scan_private("… sk-ant-apiABCDEF12 …", home=…, deny=[],
  token=None)` returns a list containing `"Anthropic API key pattern"`; and an end-to-end publish of
  an artifact containing such a string raises `PrivateDataError` / nothing is published.
- [ ] **Step 2–4:** fail → add `_API` + the append in `scan_private` → verify both the unit and the
  publish-boundary test.
- [ ] **Step 5: Commit** — `feat(bench): publication refuses an sk-ant-api pattern (D2)`.

---

### Task 5: Integration, drift-check, full gate

- [ ] **Step 1:** a test of the full real-`run` startup refusal order (host → credential env →
  identity → key file), asserting the first failing check wins and nothing is written (e.g. with
  both `ANTHROPIC_API_KEY` set and a bad key file, the credential-env refusal fires before the key
  check; with a Windows host set, the host refusal fires before either).
- [ ] **Step 2: Full gate** — `pytest` (coverage ≥ 90 %), `ruff check .`, `ruff format --check .`,
  `mypy --strict token_sparen bench`, `evals/e2/run.py --strict`, perf. Report failures by name.
- [ ] **Step 3: Drift-check + commit** — `drift-checker` against D2 (the in-scope items only; the
  ProxyFactory wiring + grade-time real-key scan are explicitly deferred); record deferrals in the
  repo `MEMORY.md`; `check_denylist`; commit `test(bench): verify the D2 credential/startup checks (D2)`.

---

## Self-review notes

- **Spec coverage:** D2's credential-input items map to tasks 2–4; the shared-helper extraction
  (task 1) removes the pilot/budget_cli duplication the reuse needs. The ProxyFactory wiring and the
  grade-time real-key scan/exit-8 (key-dependent) are the deferred proxy-orchestration part;
  `smoke`/`proxy rehearse`/`budget recover` (D2 l.188) are deferred to their own parts because the
  subcommands do not exist yet (noted in Scope).
- **No key leak:** task 2 stops the `TOKEN_ENV` injection so the real key never reaches the
  container environ; the key is held only in memory for the deferred factory.
- **Every commit green:** task 1 is a behaviour-preserving extraction (two listed call-site updates
  are mechanical, not behavioural); tasks 2–4 are independent.
- **Review findings folded (round 3):** `read_key` is `Path | None` from Task 1 and preview keeps its
  own read path (F1); pilot's three call sites take `os.environ` (F2); the account-threading is
  dropped as redundant — the guard is the only change (F3); `ACCOUNT_ENV`/`ACCOUNT_DIRNAME` imported
  from `bench.budget` (F4); the fixture blast radius is enumerated (F5); the alias is dropped and all
  four `test_budget_cli` call sites switch (F6); the three non-existent commands are noted (F7);
  `scan_private` appends a hit and the regex uses `{8,}` (F8); Task 1/4 name their test files and
  assertions (F9); the parser help, module docstring and `open_workspace` placement are specified
  (F10).
