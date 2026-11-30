# Method of the 0.x preview comparison

Fixed on 2026-12-01, **before** any run of this comparison. It is an early, small comparison for a
0.x preview release. It cannot support the v1.0 release gate, which does not change, and it makes
no claim that quality is unchanged: 44 tasks are far too few for that.

- **Tasks:** all 44 tasks of the Mini set in `bench/data` (SWE-bench Verified, arm64), chosen
  before this comparison. None is added, replaced or removed because of a result.
- **Arms:** `baseline` (plain Claude Code) and `token-sparen` (the plugin frozen at the exact
  commit that runs the benchmark, with its default settings). One run per task and arm, 88 in all.
- **Setup:** `claude-sonnet-5-5`, high effort, at most 80 turns and 60 minutes per run, with the
  Claude Code version that the ledger records. The tasks of a repository run in commit order, and
  the order of the arms is shuffled with a fixed seed. token-sparen keeps its learned state from
  one task of a repository to the next.
- **Repeats:** only infrastructure failures are repeated, by the rules of the E4 scheduler. Failed
  and timed-out agent runs count as they are. The comparison is not stopped early because of a
  result. It may pause for a technical failure and then go on.
- **Grading:** the official SWE-bench harness, after all agent runs. An oracle check first grades
  the reference patch twice and a patch without any effect once. A task is left out for **both**
  arms if this check fails, or if an arm has no graded run. This check does not use any agent
  result. The report lists every task that was left out, with its reason.
- **Results:** for both arms, the number of resolved tasks and the cost (Claude Code's own estimate
  at list prices). Then the difference in resolved tasks and the median of the cost ratios per
  task, with bootstrap intervals. The total cost of all attempts is reported too. Wall time is not
  compared.
- **Publication:** the results are published whatever they show, also if token-sparen saves
  nothing, costs more or resolves fewer tasks. Nothing is tuned on these tasks after the run.

**Limits.** One run per task and arm, one model, two repositories and one machine. There are no
external anchors, so the publication itself cannot prove that there was no earlier run. A pilot
with 8 ungraded runs came before this comparison, on four of the same tasks. Its results are not
part of it, and token-sparen trimmed no output in it. The API key was in the containers, and the
subprocess environment scrub was off in both arms, because it cannot run there.
