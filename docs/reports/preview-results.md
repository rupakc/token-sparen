# Results of the 0.x preview comparison

Run and graded on 2026-12-01 with the [method](preview-method.md) that was fixed before the runs.
**These are early results and not E4 evidence. They do not show that token-sparen saves anything,
and they do not show that quality is unchanged.**

## Summary

- **token-sparen changed nothing that the model read from its tools.** In its 44 runs, all 646
  recorded hook calls succeeded and returned the no-op `{}`. No output was trimmed.
- **No measurable cost difference.** The median cost ratio per task (token-sparen / baseline) is
  1.023, with a 95 % interval of 0.946 to 1.076. A value below 1 would mean that token-sparen was
  cheaper. It was cheaper on 19 tasks and more expensive on 23.
- **One more task resolved, which is not evidence of better quality.** token-sparen resolved 40 of
  42 compared tasks and the baseline 39. The only difference is `django__django-12325`. As no
  output was changed, trimming cannot have caused it. Two runs of the same task can end differently.

## Results

| | baseline | token-sparen |
|---|---|---|
| Resolved, of the 42 compared tasks | 39 | 40 |
| Cost of the 42 compared tasks (USD) | 2.1367 | 2.1204 |
| Cost of all 44 runs (USD) | 2.2083 | 2.2162 |

- **Difference in resolved tasks:** +2.4 percentage points, 95 % interval 0.0 to 11.9 (bootstrap
  over the 42 tasks). The lower end is 0 only because the baseline alone resolved no task. One run
  per task on 42 tasks is far too few to rule out a loss of quality.
- **Total cost of all 88 runs:** 4.42 USD. The two cost rows point in opposite directions, and both
  differences are below 1 %.
- Costs are Claude Code's own estimates, not a bill. The rates that they imply (USD per million
  tokens: 2 for input, 2.50 for cache writes, 0.10 for cache reads, 10 for output) match the
  official price page, read on 2026-12-01.
- All 88 runs ended normally on the first attempt and were graded. No cost is unknown.

## Excluded tasks

Both tasks were left out for both arms, by the rule fixed in advance. Their reference patch did not
pass the oracle check in this setup (`gold_fail`). Neither arm resolved them.

- `sphinx-doc__sphinx-10323`
- `sphinx-doc__sphinx-10435`

## Why nothing was trimmed

These checks were **added after the results were known**. They explain the results and change none.

- token-sparen never changes an output below 2000 estimated tokens. The median tool output in its
  runs had about 100, and only 2 of 285 reached 2000. Both came from commands that print file
  contents, which are never trimmed by default.
- Neither output was trimmed when it was replayed through the frozen plugin. A made-up test report
  was trimmed in 8 of 12 separate replays. In the other 4, the decision log shows that learning
  chose not to trim, which it sometimes does. This ran locally, not in the containers.
- No run left a decision log, a saved output or an error log.

So these runs say nothing about sessions with large test reports, build logs or search results.
The plugin still adds its skill to the session, so its cost is not exactly that of the baseline.

## Setup

`claude-sonnet-5-5`, high effort, Claude Code 2.1.332, harness and plugin at commit
`c28cf7a6a6a5818dcfffaac3b095adce5e5552f3`, plugin hash
`7fe8ebd74ac945d44fdc2e8ea5f86feb28f64ae1dc7802206f4f7ba65236be3f`.

The [limits in the method](preview-method.md) apply: one run per task and arm, one model, two
repositories, one machine and no external anchors. The API key was in the containers, and the
subprocess environment scrub was off in both arms. Nothing is tuned on these tasks.

## All tasks

Costs are in USD. The runs of excluded tasks count only in the row for all 44 runs.

| Task | baseline resolved | token-sparen resolved | baseline cost | token-sparen cost |
|---|---|---|---|---|
| `django__django-11790` | yes | yes | 0.0310 | 0.0353 |
| `django__django-11815` | yes | yes | 0.0323 | 0.0356 |
| `django__django-11848` | yes | yes | 0.0326 | 0.0345 |
| `django__django-11880` | yes | yes | 0.0186 | 0.0220 |
| `django__django-11885` | yes | yes | 0.1184 | 0.1104 |
| `django__django-11951` | yes | yes | 0.0220 | 0.0202 |
| `django__django-11964` | yes | yes | 0.0462 | 0.0474 |
| `django__django-11999` | yes | yes | 0.0408 | 0.0446 |
| `django__django-12039` | yes | yes | 0.0563 | 0.0543 |
| `django__django-12050` | yes | yes | 0.0248 | 0.0223 |
| `django__django-12143` | yes | yes | 0.0184 | 0.0217 |
| `django__django-12155` | yes | yes | 0.0356 | 0.0335 |
| `django__django-12193` | yes | yes | 0.0315 | 0.0492 |
| `django__django-12209` | yes | yes | 0.0572 | 0.0561 |
| `django__django-12262` | yes | yes | 0.0445 | 0.0270 |
| `django__django-12273` | yes | yes | 0.0490 | 0.0539 |
| `django__django-12276` | yes | yes | 0.0375 | 0.0383 |
| `django__django-12304` | yes | yes | 0.0505 | 0.0396 |
| `django__django-12308` | yes | yes | 0.0511 | 0.0492 |
| `django__django-12325` | no | yes | 0.0929 | 0.0678 |
| `django__django-12406` | yes | yes | 0.0834 | 0.0703 |
| `django__django-12708` | yes | yes | 0.0283 | 0.0234 |
| `django__django-12713` | yes | yes | 0.0328 | 0.0336 |
| `django__django-12774` | yes | yes | 0.0497 | 0.0315 |
| `django__django-9296` | yes | yes | 0.0224 | 0.0182 |
| `sphinx-doc__sphinx-10323` | excluded | excluded | 0.0318 | 0.0408 |
| `sphinx-doc__sphinx-10435` | excluded | excluded | 0.0399 | 0.0551 |
| `sphinx-doc__sphinx-10466` | yes | yes | 0.0222 | 0.0320 |
| `sphinx-doc__sphinx-11510` | no | no | 0.0898 | 0.0951 |
| `sphinx-doc__sphinx-7590` | no | no | 0.1356 | 0.1404 |
| `sphinx-doc__sphinx-8035` | yes | yes | 0.0589 | 0.0645 |
| `sphinx-doc__sphinx-8265` | yes | yes | 0.0527 | 0.0639 |
| `sphinx-doc__sphinx-8269` | yes | yes | 0.0269 | 0.0275 |
| `sphinx-doc__sphinx-8475` | yes | yes | 0.0277 | 0.0247 |
| `sphinx-doc__sphinx-8548` | yes | yes | 0.1815 | 0.1723 |
| `sphinx-doc__sphinx-8551` | yes | yes | 0.0721 | 0.0616 |
| `sphinx-doc__sphinx-8638` | yes | yes | 0.0613 | 0.0709 |
| `sphinx-doc__sphinx-8721` | yes | yes | 0.0313 | 0.0208 |
| `sphinx-doc__sphinx-9230` | yes | yes | 0.0344 | 0.0482 |
| `sphinx-doc__sphinx-9281` | yes | yes | 0.0348 | 0.0398 |
| `sphinx-doc__sphinx-9320` | yes | yes | 0.0211 | 0.0376 |
| `sphinx-doc__sphinx-9367` | yes | yes | 0.0266 | 0.0361 |
| `sphinx-doc__sphinx-9461` | yes | yes | 0.1198 | 0.1255 |
| `sphinx-doc__sphinx-9698` | yes | yes | 0.0322 | 0.0197 |
