# bench: the live benchmark E4

Dev-time harness for the E4 benchmark (spec §10.4, §10.5; method
[`docs/reports/m5-method.md`](../docs/reports/m5-method.md); owner runbook
[`docs/release/benchmark-runbook.md`](../docs/release/benchmark-runbook.md)). Never imported by
`token_sparen`, never in the wheel.

## Commands

`python -m bench <command> --out DIR` (or `$TOKEN_SPAREN_BENCH_OUT`; no default). The workspace
must lie outside any git work tree; directories are 0700 and files 0600. A workspace is a dry run
or a real campaign (fixed by its first command) and holds one campaign.

| Command | Does |
|---|---|
| `prepare harness [--ref C] [--replace]` | the pinned, clean harness clone (`<out>/harness`) every real command runs from |
| `prepare toolchain\|templates\|images\|dataset` | checks the toolchain pins and grading venv, the per-arm config templates; pulls the Mini images (no token); fetches the dataset rows |
| `preflight [--tasks mini\|pool]` | oracle check: gold patch twice, no-op once, per task (`grading/preflight.json`) |
| `freeze --stage S --ref TAG` | read-only plugin export; real stages accept only their plain tag (`v0.5.0-screen1`, `v1.0.0-rc1`) |
| `calibrate` | quota and disk projections for the power step (`calibration.json`) |
| `run --stage S --campaign ID [--arms a,b] [--model ID] [--wait] [--plan-only] [--evidence-repo P] [--dry-run]` | runs or resumes a stage (confirmation runs need the committed plan hash in `--evidence-repo`) |
| `smoke --stage S --campaign ID --arm A [--owner-approved-baseline] [--owner-approved-retry]` | one ungraded paid run of `django__django-9296` for a stage+arm, charged to `smoke-S`; writes `<out>/smoke/<stage>/<arm>-<rehearsal id>-<n>.json` and a `smoke_result` journal record (never feeds screening/power/gate/report; sets the `R` floor and gates a real `run`). Baseline first; another arm's first smoke needs `--owner-approved-baseline`; the 2nd/3rd attempt per rehearsal id needs `--owner-approved-retry` (at most three) |
| `quota set --weekly P --five-hour P [--weekly-resets ISO] [--five-hour-resets ISO]` | the owner's `/usage` readings (account-wide) |
| `invalidate --key ID \| --stage S --since ISO --reason TEXT` | reopens keys (never a graded confirmation run) |
| `status` | final runs per arm and status, next key, last pause, breaker, last quota readings; no secrets |
| `grade --stage S`, `analyse --stage S` | grading of final runs; a private analysis |
| `power` | the confirmation spec and power verdict (`power.json`) |
| `gate [--release-hash H] [--github-repo OWNER/NAME] [--evidence-repo P]` | release gate; advisory without server receipts |
| `report --stage S [--publish --repo P]` | `e4.json`, `report.md`, figures; `--publish` copies them into the main checkout `P` |
| `anchors publish` | a manual publication of the confirmation anchors (optional; the scheduler publishes its own heartbeats) |
| `budget init --campaign ID` | create a campaign in the host journal and bind it (`<out>/budget.json`); a repeat for the same pair is a no-op that repairs a missing binding until the first `authorise` |
| `budget authorise --campaign ID --scope SCOPE --usd CAP --run-cap-usd R --price-confirmed-on DATE --provider-limit-usd L --attest-global-inference --attest-no-priority-tier` | record a scope's caps, the live-pricing date (today or at most 7 days before) and the price-table/policy hashes; `SCOPE` is one of `smoke-screening`, `screening`, `smoke-confirmation`, `confirmation` |
| `budget status` | per campaign: scopes (cap/spent/R), uncleared stops, whether a run is open, the ended flag; no secrets; works on a new or broken state with a warning |
| `budget end-campaign --campaign ID --reason TEXT` | end a campaign for good (takes the account lock, then the journal; needs no open run) |
| `budget clear-stop --campaign ID --stop ID --reason TEXT` | clear one stop (needs no open run; a retired key stays retired) |
| `budget reconcile --campaign ID --checkpoint NAME --console-usd X [--correction TEXT]` | record the Console total at a checkpoint (`baseline-smoke-S`, `smokes-S`, `screening`, `confirmation`); passes if `known − tol ≤ X ≤ known + estimated + tol` (tol = max($0.01, 1 %)); a failed checkpoint may be corrected once |

Exit codes of `run`: `0` complete, `3` weekly stop, `4` five-hour wait, `5` incomplete, `6`
breaker, `7` auth, `8` token leak, `9` frozen plugin changed, `10` disk floor; `2` a refusal and
`11` an anchor publication failure for every command. Exit codes of `smoke`: `0` clean, `1`
unclean, `3` too little budget left, `13` handed over for recovery (the run is left open), `2` a
refusal.

## Real campaigns

macOS or Linux only (real workspaces are refused on Windows before anything is written). Real
`run`, `grade`, `preflight` and `gate` run only from the workspace's pinned harness clone at its
recorded commit with no uncommitted change; owner commits go to the main checkout. Credentials: one dedicated Anthropic API key in a private
file (`--key-file`, mode 0600, owned by the user, not a link); `ANTHROPIC_API_KEY`,
`ANTHROPIC_AUTH_TOKEN` and `CLAUDE_CODE_OAUTH_TOKEN` in the environment are refused. State: the
account state lives in `~/.token-sparen-bench` (a set `$TOKEN_SPAREN_BENCH_STATE` or a `$HOME`
differing from the owner's home is refused for a real `run` and the `budget` commands, and is for
dry runs only) and is shared by every workspace; one
scheduler per account. The `budget` owner commands use the real state only: they take `<home>`
from the password database and refuse a set `$TOKEN_SPAREN_BENCH_STATE` or a differing `$HOME`.

Workspace pieces built during preparation: `toolchain/` (Claude Code binary at the pinned
version, a Python, Node, the competitor tools; `toolchain/pins.json` with `claude_code` and
`arms`), `templates/<arm>/` (each arm's documented default install), `grade-venv/` (a venv with
`bench/requirements-grade.txt`) and `dataset.jsonl` (`prepare dataset`).

Confirmation: the plan (from `power.json`, the frozen plugin's version and the live-pricing date)
is recorded in the ledger before any run, and the plan anchor is pushed to the `bench-anchors`
branch of the repository's `origin` (or `--anchors-remote`) through a private clone in the
workspace (a remote URL with embedded credentials is refused). A failed push leaves its commit
local; every later publication first pushes each pending commit alone, in order. Then one commit
per push after every graded block, a heartbeat every three hours
while running or waiting, and one at the end. `gate` fetches the branch first.

## API-key pilot (never part of E4)

`python -m bench.pilot` is a standalone, capped cost probe (macOS only) paid by an API key
([plan](../docs/plans/2026-11-30-e4-api-key-pilot.md)): 8 fixed runs (4 tasks, `baseline` and
`token-sparen`) that measure cost, wall time and arm liveness. It is not a stage. It uses none of
the E4 scheduler, ledgers, quota journal, grading, gate or reports, supports no claim, and is
never graded or published. No E4 campaign may run during it.

| Command | Does |
|---|---|
| `init --workspace W --commit SHA` | pins every input in `plan.json`, once; `SHA` is this clean checkout's `HEAD` and in `origin/main` |
| `smoke --key-file F` | attempts 1-2 |
| `rest --key-file F --owner-approved-smoke` | attempts 3-8, after the owner's approval |
| `status` | the committed total, each result and why the pilot stopped |

`W` needs `toolchain/`, the two templates, the dataset and the four task images. State lives in
`~/.token-sparen-bench/pilot/` (the password database's home; `$TOKEN_SPAREN_BENCH_STATE` is
refused) and is never recreated. An attempt commits $6 durably before its container starts and
starts at most once. Any missing, invalid or non-`go` result stops the pilot for good. A CLI
budget of $2 per attempt is a client-side estimate that spend can pass, so $6 is headroom, not a
proven bound; a provider-side limit is the only independent stop. The key comes only from a
private file (mode 0600, yours, not a link). `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` and
`CLAUDE_CODE_OAUTH_TOKEN` in the environment are refused. The subprocess env
scrub is off in the pilot only (plan D6): the agent's commands have the key in their
environment and network access, so set a provider-side limit first and revoke the key right
afterwards. Exit codes: `0` done, `1` the attempt stopped the pilot (or
an unexpected error), `2` a refusal.

## 0.x preview comparison (never part of E4)

`python -m bench.preview run --out W --key-file F`, then `python -m bench.preview grade --out W`:
44 Mini tasks, `baseline` and `token-sparen`, billed by an API key
([method](../docs/reports/preview-method.md)). Run it from a clean clone of a commit. `W` needs
`toolchain/`, the two templates, the dataset, `grade-venv/` and the Mini images. It uses the E4
scheduler, grader and statistics, but no tag, plan, quota or anchors, so it can never support the
v1.0 gate. Agent code can read the API key. `run` can be repeated after a stop. The private result
is `W/preview.json`, and the published one is the
[results report](../docs/reports/preview-results.md).

## Dry run

`python -m bench run --dry-run --campaign ci --out DIR` runs screening, grade, analyse, power,
confirmation, gate (advisory, then with receipts simulated from the temporary remote) and report
with `FakeBackend`, a fake grader, the synthetic `FAKE_TASKS`, a frozen copy of the committed
`HEAD` without tag checks, a scripted quota in `DIR/dry-account`, a virtual clock, a temporary
bare repository as the anchors remote and small bootstrap budgets. No Docker, no `claude`, no
grader, no quota, no credential; CI runs it (job `bench-dry-run`). A dry-run workspace never
publishes.

## Modules

`tasks` pool and fake tasks · `arms` + `arms.toml` arm registry · `isolation` workspace and config
isolation · `freeze` frozen plugin · `backends` fake and Docker runs · `streamjson`, `classify`,
`liveness`, `leak` run metrics, statuses, liveness and the token scan · `patch` patch extraction ·
`ledger`, `quota`, `scheduler` the resumable campaign · `grade` local grading and preflight ·
`stats`, `power`, `stages`, `gate` statistics, sizing, stages and the release gate · `anchors`
external chain anchors · `report`, `e4`, `svg` the published report · `budget_log`, `budget` the
durable spending journal of the E4 proxy and its rules (nothing uses them yet;
[spec](../docs/plans/2026-11-30-e4-credential-proxy.md),
[plan](../docs/plans/2026-11-30-e4-budget-journal.md)) · `proxy_policy` (with
`data/proxy_policy.toml`), `proxy_meter` which requests the E4 proxy accepts, what each one
reserves and what its response costs (nothing uses them yet;
[plan](../docs/plans/2026-11-30-e4-proxy-rules.md)) · `credentials` the credential
file checks · `cli` this command line · `pilot`, `pilot_plan`, `pilot_state`, `pilot_verdict` the
standalone API-key pilot.
