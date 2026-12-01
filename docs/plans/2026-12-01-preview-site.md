# Preview website and wiki: plan

**Goal:** publish the planned GitHub Pages site (spec §11) and the wiki for the 0.x preview. The
landing page is interactive, explains the algorithms and compares the approach with other tools.

**Owner request (2026-12-01):** publish the preview, the wiki and the site now. The site must be
lively, interactive, engaging and visually pleasing, and highlight the innovative algorithms and
the differences from other tools. This replaces two M6 decisions, **for the preview only where
stated**:

1. "No JavaScript in v1.0" (M6 Task 7) becomes: one first-party script, on the landing page only.
   Still no external resource, font, analytics, inline script or inline handler. Every page has a CSP
   `<meta>`: `default-src 'none'; style-src 'self'; img-src 'self'; base-uri 'none'; form-action
   'none'` plus `script-src 'self'` on `index.html` and `script-src 'none'` on all others.
2. "Docs go live only after a successful release" gets one exception, the preview path in part C.
   The behaviour of `docs-deploy.yml`, `docs.yml` and `release.yml` does not change. Only comments
   that become wrong change ("Only this workflow writes the wiki", also in `ci.yml`).

## Rules for the content

- **No E4 claim.** No savings, cost or quality claim for token-sparen. The preview comparison
  appears in words and links to its report: nothing was trimmed, so it says nothing about trimming.
  It found no measurable cost difference, which **does not show that cost or quality is equal** (one
  run per task and arm). These limits are always next to the result.
- **Banned on every generated page and wiki page (tested):** "without hurting", "nothing is lost",
  "never dropped", "same answers", "no quality loss". The existing texts that say so are rewritten
  (`index.md`, `concepts.md`, the landing text). Saved outputs can be pruned (14 days, 200 files or
  100 MB by default), and the page says so.
- **Error lines:** in the samples, every error line stays except the pytest section heading
  `=== FAILURES ===`, which `is_error_line` also matches. The page says "error messages and failing
  tests are kept" and mentions the heading. A test pins that exact exception for all 12 pairs. This
  conflicts with the "never elide error lines" invariant, so `MEMORY.md` records it as a known
  issue. It is not fixed here, because a fix changes the released plugin's hash. The only numbers are method constants, settings, and demo figures calculated at
  build time by the real code. The demos are labelled as synthetic samples, not benchmark results.
- **Planned "savings explorer driven by published benchmark JSON":** there is no E4 JSON, so it is
  not built. The trim explorer (below) runs on synthetic samples instead.
- **Other tools:** RTK, Headroom, Caveman, context-mode and TokenEconomizer. Only approach and
  features, from each project's own README (read 2026-12-01, linked), no performance figures, no
  ranking, no logos. Each entry also says when that tool fits better. The date is on the page.
- **Never claim as unique:** recovery of the full output (RTK, Headroom, Caveman and context-mode
  describe it), never-larger output (RTK), or facts, tool pruning and the loop guard
  (TokenEconomizer inspired the cross-session ideas, see `NOTICE`).
- **The difference we state:** token-sparen decides *per output* whether and how strongly to trim
  with a constrained two-posterior bandit, calculates the exact probability of each choice and
  logs it (with a minimum of 0.001). "The five
  READMEs do not mention a bandit, Thompson sampling, regret or propensities (read 2026-12-01)" is
  allowed. "Nobody else does this" is not.
- **The page says "preview" at the top** and that trimming rarely applies to sessions with short
  outputs.

## A. Landing page (`scripts/build_site.py`, `site/`)

Design: tool output as **fan-fold printer paper**. Trimming folds the paper, and a fold opens again.
- Colours: listing white `#F7FAF8`, bar mint `#D8EEE0`, ribbon ink `#1E2A5A`, carriage red
  `#C42847` (kept error lines, and harm in the lab), tab yellow `#FFC93C` (actions), desk blue `#DDE7F3`. Also a
  dark scheme.
- Type: system fonts only. Slab display (`Rockwell`, `Roboto Slab`, fallback serif), humanist sans
  body, monospace only for tool output and code. Sentence case, left-aligned, lines under 80
  characters.
- Motion: only after a user's action (folds, decision steps, lab dots and bars). `prefers-reduced-motion` turns it off.
- Works on phones, with a keyboard, and without JavaScript (the default panel of each demo and all
  text are in the HTML).

Sections, in order:

1. **Hero and trim explorer.** Choose a sample (4 existing ones) and a level (off, light, standard,
   aggressive). `build_demos()` gets a `level` argument (default unchanged).
   - `fold_blocks(before, after)` compares the lines with `difflib` (`autojunk=False`). Then each
     non-blank inserted line that equals a deleted line (each one used once) becomes `moved`: it is
     shown as "moved from elsewhere in the output" and is not part of a folded run. The result has
     kept, folded, moved and written blocks. Counts come from the displayed lines. Each folded run
     is a `<details>` that opens its first 6 lines and says how many more are not shown. It is never
     described as the full output.
   - Kept or moved lines that match `is_error_line` are red (lines inside an opened fold are not). A
     level whose result equals that of a lighter one says so ("same result as light"). The sample
     "build log" is renamed "timestamped log". `_samples()` corrects the pytest sample's passed count
     to its real number of PASSED rows. Line and token counts come from the compressors and
     the estimator. The result does not include the recovery marker, and the page says so.
2. **Where it shines, and where it stays out** (decision path). The steps are in the hook's order:
   size floor, content type (`detect`), file contents, allowed type, learner, last checks (saves
   enough, never longer, saved in time). A note lists what is left out: skipped tools, failed calls,
   recovery reads and learned pre-trims. The scenarios are Bash events with fixed inputs:
   `pytest -v` (the pytest sample), `grep -n TODO src/app.py` (3 short matches), `sed -n 1,400p
   app.py` (`python_source()`), and `./notes.sh` (`plain_text()`). The build calculates where each
   one stops with the real functions (default config). A test sends the same events through
   `handle_post_tool` with a fixed "light" policy. Only the first one may reach the policy, and only
   that one is replaced.
3. **Bandit lab.** One bucket, the three trimming arms and "don't trim". `data-*` attributes hold
   the values from `defaults.toml`: prior means, `kappa_default`, `kappa_regret`, `tau.medium`,
   `floor.medium`, `ladder_obs`.
   - Buttons for the chosen arm: "Trim went fine" (1 or 20 times) and "Agent needed the text back"
     (1 time). A locked arm cannot be chosen. They update only that arm's regret posterior `Beta(a, b)`: a regret adds 1 to `a`, a
     good trim adds 1 to `b`.
   - A row of dots per arm, each one a draw from its regret posterior, with the 5 % limit (dots
     show the sampling better than curves), the ladder's lock state, and bars for
     the share of choices. The script simulates 4,000 decisions with the engine's rule: the floor,
     then sampled regret ≤ τ, then the largest sampled savings. Reset starts again. The random
     generator is seeded and passed in. The SVG elements are in the HTML, and the script only
     changes their attributes.
   - An arm unlocks only when the next safer arm is unlocked, has at least `ladder_obs` observations
     and a regret mean ≤ τ.
   - A label says what is simplified: one bucket, savings beliefs stay at their starting values, every regret counts fully, and
     there is no forgetting, evidence cap, sharing between projects or circuit breaker.
4. **The ideas, in plain words:** two separate beliefs instead of one blended score; regret signals;
   shrinkage from bucket to project to global; the ladder, floor and circuit breaker; exact
   propensities that allow off-policy evaluation; error fingerprints for the loop guard; facts
   tested against sessions without them. Each links to its docs page (plain text if a page is not
   in the nav, so the four-page test fixture still builds; a test on the real docs needs every link). The TokenEconomizer credit is
   next to the cross-session ideas.
5. **How it differs** (table; on phones it scrolls in its own focusable region), then "which tool
   fits you".
6. **What we know so far** (the honest preview result and its link), then the quick start. The
   "Copy" button appears only with JavaScript and says when it has copied or failed.

`site/site.js` is copied to the output. Only `index.html` loads it: `<script src="site.js" defer>`.
Every other page keeps the docs layout, in the new colours and type. The landing page has its own
layout, then the existing "Start here" content. `is_preview(version)` is true for `.dev` versions and for major version 0. It controls the
"Preview" banner on every page (with a link to the report) and all preview text on the landing page.

### Comparison facts (from the pinned READMEs, read 2026-12-01)

| Tool (README at commit) | Approach | Full output | How it adapts | May suit you better if |
|---|---|---|---|---|
| RTK (`rtk-ai/rtk` `c089965`) | A hook rewrites shell commands so that its filters shorten their output; optional pipelines | Says where the full version is; `rtk bypass` | Filters per command; you choose pipelines | You want filters for 100+ commands, or use one of its other supported tools (18 in all) |
| Headroom (`headroomlabs-ai/headroom` `3fc26ba`) | Library, proxy, agent wrapper and MCP server that compress what the model reads | Local originals for a set time, through a retrieval tool | A router chooses the compressor by content; `headroom learn` writes corrections from failed sessions | You build your own LLM app, or want to compress more than tool output |
| Caveman (`JuliusBrussee/caveman` `41d4d9a`) | Short-answer skill and a local proxy that shortens what the model reads | Originals on disk; the agent can fetch them | `trim-2` keeps the lines that the request needs | You also want shorter answers, or automatic model choice |
| context-mode (`mksglu/context-mode` `09fb152`) | Runs work in a local sandbox and gives the agent the part it asks for | Full output in a local SQLite index | The agent searches, or writes a short script | You want to search large outputs instead of reading them |
| TokenEconomizer (`microsoft/TokenEconomizer` `7993da5`) | Learned repository facts, tool pruning and a loop guard | README: not its focus (it does not trim outputs) | Learns across a repository's sessions; model calls propose facts and judge loops | You want learning across sessions on more agents, with published benchmarks |
| token-sparen | Hooks replace long, allowed outputs after the command has run | Saved in the project; `token-sparen show <id>` (pruned by default limits) | For each allowed output, a constrained bandit chooses whether and how much to trim; no model calls | You use Claude Code and want a cautious, local, per-output decision that you can inspect |

Every link is `https://github.com/<repo>/blob/<full commit>/README.md`. The cells are summaries, and
the page asks for corrections through a GitHub issue. Last row: "Choose another tool if you need
other agents or proven savings today".

## B. Docs text

`index.md` no longer says "without hurting output quality", "nothing is lost" or that this is the
v1.0 release. It says that this is a 0.x preview and links to the report. `support.md`, `faq.md` and
`read-dedupe.md` say "this version" instead of "v1.0" where they describe today's behaviour; README
keeps "v1.0 target". The wiki's Home page comes from `index.md`. The README (outside the plugin hash) loses the
same claims, and the banned-claim test covers it. `skills/token-sparen/SKILL.md` has them too but is
hashed, so it is recorded in `MEMORY.md` as a second part of the known issue. `faq.md`, `host-guides/claude-code.md` and
`mechanisms/compression.md` no longer say "every error line" or "never elided": they say that error
messages and failing tests are kept, and that section headings such as `=== FAILURES ===` can be
dropped. The test covers both phrases. `build_wiki.py` already builds every
planned page (the mechanism and host-guide pages are in `nav.toml`). A test fails if the major
version is at least 1 and `index.md` still contains "0.x preview", so a stable release cannot
publish the preview text. `MEMORY.md` gets a dated entry for the owner's request, both changed
decisions and the known issue. The docstring of `build_site.py` is updated.

## C. Publishing: `.github/workflows/docs-preview.yml`

- Only `workflow_dispatch`, and only on `refs/heads/main`. It builds the dispatched commit.
- The first job fails if a stable release exists: any release that is neither a draft nor a
  pre-release. The check is `gh api --paginate "repos/$GH_REPO/releases?per_page=100"` with a `--jq`
  filter, under `set -euo pipefail` and with the output stored in a variable first, so any API error
  fails the job. All three checks set `GH_REPO: ${{ github.repository }}` and
  `GH_TOKEN: ${{ github.token }}` (tested), and need `contents: read` (the wiki job has
  `contents: write`). So the preview path never replaces
  released docs.
- Then the same steps as `docs-deploy.yml`: build without a pip cache, scan both trees with
  `--require-private-words`, deploy Pages through the `github-pages` environment, and update the
  wiki (`--ref` is the commit). Same pinned actions and least permissions per job, and the same
  `pages` and `wiki` concurrency groups. `deploy-pages` and `wiki` run the stable-release check
  again just before they publish.
- Set up once: Pages source = GitHub Actions (as in O2). The wiki already exists (O3).
- `docs/release/runbook.md` describes the exception.

## Tests (written first)

- Changed assertions in `test_build_site.py`: the no-script test is replaced, and the demo test uses
  `bs._samples()`, the new sample name and the displayed line counts ("Where it shines" and "Quick
  start" stay). `NAV` and `PAGES` do not change, because `test_build_wiki.py` uses them.
- `test_site_scripts_are_first_party_only` (replaces the no-script test): `index.html` has exactly
  one script, `src="site.js"` with `defer` and an empty body; other pages have none. The existing
  checks for external resources, embeds and inline handlers stay, and there are no `style=`
  attributes. `site.js` has no `fetch`, `XMLHttpRequest`, `WebSocket`, `sendBeacon`, `eval`,
  `innerHTML`, cookies, storage or `http` URLs. Every page has its exact CSP.
- `test_fold_blocks_reconstruct_both_texts`: kept + folded gives the input, kept + written gives the
  output, for all 12 sample and level pairs (moved lines count on both sides,
  each once). The pytest summary line is `moved`, and no line is both folded and written.
- `test_samples_lose_only_the_failures_heading`, `test_no_banned_claims` (real site and wiki),
  `test_real_landing_links_every_idea`, `test_stable_version_has_no_preview_text`.
- `test_explorer_figures_come_from_compressors`, `test_decision_path_matches_the_hook_rules` (each
  scenario's stopping point, compared with `gated` and the floor),
  `test_lab_parameters_match_defaults`, `test_comparison_names_sources_and_date`,
  `test_preview_text_only_for_preview_versions`
  (`0.1.0.dev0`, `0.9.0` and `1.0.0`).
- `test_lab_cold_start_matches_engine` (skipped without Node): the script's cold-start share of
  "light" is within 0.03 of `Engine.action_probs` in an empty store. The same test checks the unlock
  after 20 good trims and that a regret moves the share down. The script exports its pure functions
  for Node only.
- `test_docs_preview_workflow_*`: trigger, `main` only, the stable-release check in all three
  places, private-word scans before upload, pinned actions and permissions.
- The existing link, determinism and raw-HTML tests must still pass.

## Finish

Full check set, drift check, review, screenshots in a browser (desktop and phone width, light and
dark), keyboard check. Then push, wait for CI, switch Pages on, run the workflow, and check the live
site and the wiki. Set the repository's homepage URL to the site.

**Not included:** custom domain, search, PyPI, changes to the plugin, its version or the v1.0 gate.

## Review log

Review 1 (2026-12-01): 3 blockers, 8 majors and 4 minors, all accepted and worked in above. The
dropped heading is disclosed and recorded instead of fixed, because a fix would change the plugin.

Review 2 (2026-12-01): no blockers, 4 majors, all accepted: error-line wording in the docs, the same
claims in the README, `GH_REPO` in all three release checks, and the 0.001 minimum of the logged
probability.

Drift check (2026-12-01): no blockers, 2 majors and 4 minors, all fixed: which re-runs count as
regret, the limits next to the benchmark result (the banner now states no result), regret weights in
the lab, the loop guard's limits, motion and the use of red, and the missing idea link in the test.
