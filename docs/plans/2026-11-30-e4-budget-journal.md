# E4 budget journal (part 1) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A durable, strictly checked spending journal, and the admission arithmetic that the E4 proxy will use.

**Architecture:** `bench/budget_log.py` handles bytes: one-step creation, the newline rule, synced appends, and reading only new bytes. `bench/budget.py` handles meaning: it replays records into a `State`, refuses every record that breaks a rule **before** it is written, and decides admissions. Every read and write happens under the journal lock. A writer reads what is new, checks its record, appends and syncs it, and only then changes its state.

**Tech Stack:** Python >= 3.11, standard library, `token_sparen.store.jsonstore.locked`, pytest.

**Spec:** `docs/plans/2026-11-30-e4-credential-proxy.md`, D1 (recovery and locks), D5 ("State", "Writing", "Records", "Limits of a run"), D6 ("Stops") and D9 ("Reconciliation", clean smokes). If the two differ, the spec is right and this plan must be corrected, except for the points listed under "Set by this plan".

## Scope

- **In:** both modules and their tests.
- **Out, with their own plans:** all CLI commands; `budget.json` and the new/ready/broken check; the account lock and `bench.lock`; recovery; how `M`, reservations and charges are calculated (policy and prices); the minimum for `R`; which checkpoints a command needs; the parts of a clean smoke that the journal cannot see (status, liveness, model, refusals, cost comparison); the proxy; removing `bench/quota.py`. Nothing imports the new modules yet, so no E4 behaviour changes.
- **Set by this plan** (the spec leaves these open): confirmation is fixed only after screening; `(budget_id, run_dir)` is unique; the field names and types below; the file layer in its own module (added to the spec's list of rehearsal id inputs); parsing only new bytes (not the whole history at each write); replay also checks the limits; `plan` is stored as text; time is `at`, in whole epoch seconds.

## Global Constraints

- Both modules import only the standard library, `token_sparen.store.jsonstore` and each other. They never import `bench.ledger`, `bench.quota`, `bench.cli`, `bench.pilot*` or `bench.backends`.
- A record is one JSON line and counts only **with** its newline. Bytes after the last newline are ignored, even if they are valid JSON. The next append first cuts off and syncs exactly these bytes.
- A write loops until every byte is written, then syncs: `F_FULLFSYNC` where it exists, else `os.fsync`. On POSIX, new files also have their directory synced. `sync_file` and `sync_dir` both sync in this way and never call each other. On Windows, `sync_dir` is called too, but does nothing.
- **File failures block the process.** After any `OSError` while locking, reading, writing or syncing, or an interruption of `create`, `read_new` or `append`, this **process** never uses this journal again, through any object. `budget_log` keeps `_marks: dict[str, set[object]]` protected by a module lock. Its keys are the real path of `parent` and, if `parent` exists and has an inode, its identity (`st_dev:st_ino`), because a case-insensitive disk has several real paths for one directory. A mark is stored under all its keys, and the journal is blocked while any of them has a mark. Only a missing `parent` has no identity. If it cannot be read for another reason, **every** journal is blocked in this process, because another spelling could otherwise get around the block. Accepted limit: if an inode is used again, a new directory can be blocked too, which is too much but never too little.
  - `create`, `Log.read_new` and `Log.append` each run in the private `_section(path)`. It raises `JournalFailed` if the path is blocked, adds its **own** new mark **before** any file access, and then runs the operation. It removes only its own mark, and only if the operation ends normally or with `JournalMissing`, `JournalLost`, `JournalExists`, `JournalInvalid` or `JournalUsage`, which are raised only before the file has changed. Every other exception leaves the mark, `KeyboardInterrupt`, `MemoryError` and `RecursionError` included. Sections are never nested: none of these three calls another, and all run under the journal lock, so a section never meets another's active mark.
  - An `OSError` while taking the lock adds a mark of its own that is never removed, so another thread's successful section cannot erase it. An **interruption** while waiting for the lock or making `parent` adds no mark: no journal file was touched, and both steps can be repeated safely. `journal_lock` checks for marks after it has taken the lock. The check in `_section` also covers a second call under the same lock.
  - Tests stand in for a new process by emptying `_marks`; one test uses a real subprocess.
- **A stale state blocks only its `Budget`.** `Budget` sets `_stale = True` before `read_new` and before `append`. It sets `False` only after the following `replay` or `apply` has ended normally, or if the first `read_new` raises `JournalMissing` or `JournalLost` (nothing was read, so it can be tried again). `JournalInvalid` is kept in the `Budget` and raised by every later call, **before** the flag is checked. Otherwise, `view` and `write` raise `JournalFailed` while the flag is set. If the file itself is not blocked, a new `Budget` is safe, because it replays the whole file. `build` and `check` run while it is `False`.
- A new process can find bytes that were never synced. Before `read_new` returns any new records that this `Log` did not write, it syncs the journal. The first successful read and `create` also sync the three directories named below (POSIX). Limit: if a disk loses data after a failed sync but reports a later sync as successful, code cannot notice it.
- Every `os.open` uses `O_BINARY` where it exists, and the journal is always opened with `O_RDWR`, because Windows can only sync a writable descriptor. Before that, `lstat` checks on every platform that `budget` is a real directory and the journal a regular file (otherwise `JournalInvalid`). After it, `fstat` must give the same file (on Windows, only if its inode is not 0). A file's identity is `(st_dev, st_ino)`. On Windows, it is only `st_ino`, because an open file and its path can report different devices there. Owner and mode are checked only on POSIX.
- `budget/` is 0700 and the journal 0600, owned by the user, with no symbolic links (POSIX). `parent` is resolved with `os.path.realpath` when a `Log` or `Budget` is created, and at each call of `create` or `journal_lock`. A `Log` then uses this saved path for its lock, marks and files. If the saved path later resolves to another one, `Log.locked`, `read_new` and `append` raise a permanent `JournalInvalid`. `journal_lock(create_parent=True)` makes **only** `parent` itself (`os.mkdir`, 0700), never anything above it. If the directory that contains it does not exist, the result is `JournalMissing`. Whoever made `parent`, `create` (before it returns or raises `JournalExists`) and the first successful `read_new` always sync `budget/`, `parent` and the directory that contains `parent`. So a retry after a crash, or a `parent` that another command made, is durable too. `create` sets both modes itself, whatever the umask or an inherited setgid bit is. A new `parent` gets 0700 and a new lock file 0600 in the same way. The lock file holds no data, so its mode is not checked. Only a missing `parent` is `JournalMissing`; every other error there is `JournalFailed`. `locked` also tightens an existing `parent` to 0700, even for a read. If someone else owns `parent`, this fails, and the result is `JournalFailed`. Accepted limit: if `parent` is deleted between our check and `locked`, `locked` makes it again, with any missing directories above it. `budget/` is still missing then, so this never makes a lost journal look new to an object that has read it. Hard links are not checked.
- Amounts are integer micro-USD. `bool` is never accepted as an `int`.
- The journal lock is `<parent>/budget-journal.lock` (`locked(parent / "budget-journal", timeout=...)`, where the timeout is 30 s in total with the thread lock of Task 4), outside `budget/`. Reads take it too, because a read without it can mix an old torn tail with the line that replaces it. Only `create` may make `parent`. Everything else raises `JournalMissing` if it does not exist, before it tries to lock, and creates nothing. If the operating system refuses the lock itself, `locked` cannot tell this from a busy lock. So it is `JournalBusy`, which writes nothing.
- Error messages never hold file contents or record values. They may name the record number, the rule, and only **known** kinds and field names. Others are called `unknown kind` and `unknown field`.
- Tests use `tmp_path`, synthetic data and no network. All of them also pass on Windows, except those marked POSIX for modes, links or directory syncs.
- The full check set in `CLAUDE.md`, the deny-list included, passes before **every** commit in this plan, also where a task only names the quick checks.

## Review Focus

1. A crash leaves a complete JSON record without its newline: the reader ignores it, and the next append removes it. (Task 1)
2. Another process appends between two writes, such as an owner lowering a cap during a run: the writer sees it before its next check, and the open run keeps its cap. (Tasks 1 and 4)
3. The file is deleted, replaced or cut short, or its last accepted record changes, while a process uses it: the process refuses instead of appending to a different history. A changed older record is found only by the next full replay, if it breaks a rule. (Task 1)
4. A failed sync or Ctrl-C comes after the line was written, but before the state changes. Inside `append`, the whole process is blocked. Between `append` and `apply`, only this `Budget` is. The next one that may read the journal syncs the record and counts it exactly once. (Tasks 1 and 4)
5. `true` or `1.0` where an integer is needed, a repeated JSON key, `NaN`, or an unknown field: the journal is invalid. (Tasks 1 and 2)

---

### Task 1: The file layer

**Files:**
- Create: `bench/budget_log.py`
- Test: `tests/bench/test_budget_log.py`

**Interfaces (produces):**

```python
class JournalError(RuntimeError): ...
class JournalMissing(JournalError): ...  # no budget/ directory: nothing was set up
class JournalLost(JournalError): ...     # budget/ exists, but its journal is missing or has no complete record
class JournalExists(JournalError): ...   # create: a journal with at least one complete record is there
class JournalInvalid(JournalError): ...  # malformed, unsafe, or changed while in use
class JournalBusy(JournalError): ...     # the lock was not free within LOCK_TIMEOUT_S
class JournalUsage(JournalError): ...  # a caller error: append without reading first; nothing changed
class JournalFailed(JournalError): ...   # an OSError: this process never uses this path again

LOCK_TIMEOUT_S = 30.0
DIRNAME, FILENAME, LOCKNAME = "budget", "journal.jsonl", "budget-journal"

def encode(rec: Mapping[str, Any]) -> bytes
    # sorted keys, compact, ASCII, allow_nan=False, one trailing b"\n"
def decode(raw: bytes, *, start: int = 0) -> tuple[list[dict[str, Any]], int]
    # the complete records and the offset after the last newline; `start` is added to record numbers
def sync_file(fd: int) -> None
def sync_dir(path: Path) -> None          # does nothing on Windows
def journal_lock(parent: Path, *, create_parent: bool = False, timeout: float | None = None) -> ContextManager[None]
    # timeout None: LOCK_TIMEOUT_S, read at call time. Only errors from TAKING the lock are converted
    # (StoreBusy: JournalBusy; OSError: JournalFailed); errors from the with block pass unchanged
# the block is checked after the lock is taken; see Global Constraints
def create(parent: Path, first: Mapping[str, Any]) -> None
    # the caller holds journal_lock(parent, create_parent=True). If budget/ exists, nothing changes:
    # JournalExists if its journal can be read and all its complete lines decode; JournalLost if it is
    # missing or has no complete record; JournalInvalid if it is malformed, a link, not a directory
    # or file, or has the wrong owner or mode; JournalFailed if it cannot be read

class Log:
    count: int                                 # complete records read or written so far
    def __init__(self, parent: Path) -> None   # reads nothing
    def locked(self, timeout: float | None = None) -> ContextManager[None]
        # journal_lock, but a missing parent after the first successful read is a permanent JournalInvalid
    def read_new(self) -> list[dict[str, Any]] # the caller holds journal_lock; the records after the last read (first call: all)
    def append(self, rec: Mapping[str, Any]) -> None
        # the caller holds journal_lock and has called read_new since it took the lock;
        # JournalUsage (nothing changes) if read_new never succeeded, or if the bytes
        # after the offset hold a newline (a complete record that was not read)
```

`Log` keeps the offset after the last complete record, the file's `(st_dev, st_ino)`, and the bytes of the last complete line. `read_new` opens the file (`O_NOFOLLOW` where it exists) and checks it with `fstat`.  If the file, `budget/` or `parent` has disappeared since the first successful read, the identity changed, the file is shorter than the offset, or the last complete line differs, it raises `JournalInvalid`. From then on this `Log` always raises it, even if the old file comes back. Before the first successful read, a missing file is `JournalMissing` or `JournalLost`. So each read costs only the last line and the new bytes. `append` checks the same identity, length and last line on its own descriptor (a file shorter than the offset is `JournalInvalid`), cuts off the tail if there is one and syncs that, then writes at the offset and syncs. It updates the offset, last line and `count` only after the sync. Except for a missing file or directory, every `OSError` is `JournalFailed`; a link found by `O_NOFOLLOW` (`ELOOP`) is `JournalInvalid`. A file replaced by an equal copy is found only if its inode differs. `sync_file`, `sync_dir`, `os.write` and `budget_log.LOCK_TIMEOUT_S` are looked up at call time, also by `budget`, so tests can replace them.

`create` makes `budget-<random>.tmp` in `parent` with `os.mkdir(mode=0o700)`, and writes and syncs its file. It syncs this directory, renames it to `budget`, and then syncs the three directories. A failure raises `JournalFailed`. If one of these syncs fails after the rename, the journal may be there, and the `create` of a new process then raises `JournalExists`. If the failure comes before the rename, only the temporary directory can be left.

- [ ] **Step 1: Write the failing tests** in `tests/bench/test_budget_log.py`. `HOST = {"kind": "host", "at": 1}`, and `_new(tmp_path)` creates a journal with it and returns `(Log(tmp_path), tmp_path / "budget" / "journal.jsonl")`.

| Test | Asserts |
|---|---|
| `test_encode_is_one_canonical_line` | `encode({"b": 1, "a": "é"}) == b'{"a":"\\u00e9","b":1}\n'`; `float("nan")` raises `ValueError` |
| `test_decode_ignores_a_valid_record_without_its_newline` | `decode(b'{"a":1}\n{"a":2}') == ([{"a": 1}], 8)`; `decode(b"") == ([], 0)` |
| `test_decode_refuses_malformed_complete_lines` (parametrised) | `JournalInvalid` for `b"\n"`, `b"[]\n"`, `b"{\n"`, `b'{"a":1,"a":2}\n'`, `b'{"a":NaN}\n'`, `b'{"a":1e999}\n'`, `b"\xff\n"`, an integer of 10,000 digits and 100,000 nested arrays; with `start=5`, the message names record 6 |
| `test_create_then_read` | `read_new()` is `[HOST]`, then `[]`; the only entry of `tmp_path` apart from `budget` is the lock file, if it exists; on POSIX, the directory has mode 0700 and the file 0600 |
| `test_missing_and_lost_are_different` | no `budget/`: `JournalMissing`. An empty `budget/`, an empty file and a file with only a torn line: `JournalLost`; in these three cases, `create` also raises `JournalLost` and changes nothing |
| `test_a_failed_create_before_the_rename_is_not_a_lost_journal` | `sync_file` raises once: `JournalFailed`, there is no `budget/`, and in a new process (`_marks` emptied) `read_new` raises `JournalMissing` and `create` works. If only a directory sync after the rename fails, the `create` of a new process raises `JournalExists`, and it reads the host record |
| `test_the_directories_are_always_synced` (POSIX) | `budget/`, `parent` and the directory that contains it are synced by `create` with a new and with an existing `parent`, before `JournalExists`, and by the first read of a new `Log`, also if an earlier process was stopped after making `parent` or after the rename |
| `test_only_the_parent_is_created` | if the directory above `parent` is missing, `journal_lock(create_parent=True)` raises `JournalMissing` and creates nothing |
| `test_an_interruption_while_taking_the_lock_does_not_block` | `KeyboardInterrupt` while waiting for the lock, and right after making `parent`: the same process can then take the lock and call `create` |
| `test_a_saved_path_that_moves_is_refused` (POSIX) | `parent` is moved and replaced by a link to its new place: the old `Log` raises `JournalInvalid`, again after the link is removed and `parent` moved back, and its marks never differ from its lock's path |
| `test_one_journal_has_one_name` | a failure blocks the same journal through a link to `parent` (POSIX) and through a relative path; after a `chdir`, a `Log` still uses its first directory |
| `test_create_stopped_at_every_step` (parametrised; the cases at the directory syncs are POSIX) | `KeyboardInterrupt` and `OSError` at the `mkdir`, the write, the file sync, the sync of the temporary directory, **before** the rename, **after** the rename (the replaced function renames and then raises), and each directory sync: this process is blocked. Before the rename, the `create` of a new process works. After it, that `create` raises `JournalExists`, and only after it has synced the journal and the three directories |
| `test_create_with_an_unusable_budget` (parametrised; the mode and link cases are POSIX) | a malformed complete line, a wrong mode, a link, a file as `budget` and a directory as the journal give `JournalInvalid`, and a read error gives `JournalFailed`; nothing changes |
| `test_a_missing_parent_is_not_created` | `journal_lock` without `create_parent` raises `JournalMissing`, and `parent` still does not exist; with it, `create` works |
| `test_found_records_are_synced_before_use` (the directory part is POSIX) | a new `Log` syncs the journal and the three directories before it returns records; another writer's new record causes one more file sync, and reading nothing new causes none. If such a sync fails, the read gives `JournalFailed` and no records |
| `test_an_interruption_blocks_the_process` (parametrised) | `KeyboardInterrupt` and `MemoryError` during a read, the truncate, the write, the sync, and between the sync and the offset update: `journal_lock` then raises `JournalFailed`. A new process reads all complete records and can append |
| `test_a_section_releases_only_listed_errors` (parametrised) | the five listed errors free the path; `JournalFailed`, plain `JournalError`, `RuntimeError`, `RecursionError`, `ValueError` and `KeyboardInterrupt` leave it blocked |
| `test_waiting_threads_are_not_blocked` | a thread that waits for the lock during another thread's `append` then works normally |
| `test_a_second_call_under_the_same_lock_is_blocked` | after an interrupted or failed `append`, `read_new`, `append` and `create` called **under the same held lock** each raise `JournalFailed`, and the file stays the same |
| `test_another_threads_success_does_not_erase_a_failure` | thread A is inside a section while thread B's `journal_lock` fails with an `OSError`; A ends normally, and the path stays blocked |
| `test_errors_in_the_locked_block_pass_unchanged` | an `OSError` and a `StoreBusy` raised inside `with journal_lock(...)` come out as they are, and the path still works |
| `test_taking_the_lock_does_not_create_the_state` | after `with journal_lock(tmp_path): pass`, `budget` does not exist and `create` works |
| `test_two_first_creates_make_one_journal` | two threads start together; each takes `journal_lock` and calls `create` with its own host record. One succeeds, the other raises `JournalExists` (never `JournalLost`), and the journal holds only the winner's record. The loser can read it |
| `test_append_survives_a_kill_at_every_byte` | for every `n` from 0 to `len(line)`, with the first `n` bytes of `line` added to a new journal: a new `Log` reads the record only if `n == len(line)`. After an append of `{"kind": "x"}`, a third `Log` reads exactly the records accepted before, plus this one |
| `test_the_tail_is_cut_off_and_synced_before_the_write` | with a torn tail, the recorded calls are truncate, sync, write, sync |
| `test_short_writes_are_finished` | `os.write` is replaced by one that writes at most 3 bytes at a time; the record is complete |
| `test_a_failed_sync_ends_this_log_but_the_record_survives` | the sync after the write raises: `append` raises `JournalFailed`. Later, so do `read_new`, `append`, a **new** `Log`, `create` and `journal_lock` for this path, also if it is written as a relative path. A journal under another parent still works. A real subprocess reads the record |
| `test_errors_outside_append_fail_the_process` (parametrised) | an `EIO` from opening the lock file (replaced `locked`), opening the journal or reading it gives `JournalFailed`, and later calls do too |
| `test_a_failed_write_ends_this_log` | `os.write` writes 3 bytes and then raises: the same failures. A new process does not read the record |
| `test_read_new_sees_other_writers` | after `Log` B appends, A's `read_new()` returns only B's record. Then A appends, and a new `Log` reads all records in order |
| `test_a_changed_history_is_refused` (parametrised) | each of these makes the next `Log.locked()` or `read_new` raise `JournalInvalid`, and again after the old file is put back: `parent` is moved away, the file is deleted, `budget/` is deleted, the file is replaced by an equal copy (made **before** the old file is removed, so that its inode differs) or cut to 0 bytes, or one byte of the last accepted record is changed at the same length |
| `test_a_read_never_sees_a_tail_being_repaired` | a subprocess repeats this 200 times: take the lock, leave a torn tail, then append. Reads under the lock never raise, and all records are read in order |
| `test_read_cost_does_not_grow` | counted: after 1,000 records, a `read_new` without new records reads at most the last line, and `append` reads no more than that |
| `test_append_never_removes_an_unread_record` | `JournalUsage`, with no change to the file and no block, for `append` before any `read_new`, and after another `Log` has added a record since the last `read_new`. After a new `read_new`, `append` works. If the file was cut short after the read, it is `JournalInvalid`, and nothing is written |
| `test_append_refuses_a_file_replaced_after_the_read` | the file is replaced between `read_new` and `append`: `JournalInvalid`, and the new file does not change |
| `test_unsafe_files_are_refused` (POSIX, parametrised) | each raises `JournalInvalid`: a link as the journal, a link as `budget`, a 0644 journal, a 0755 directory, a FIFO as the journal (must not block: `O_NONBLOCK`) |
| `test_a_busy_lock_is_reported` | with `LOCK_TIMEOUT_S` set to 0.05 and the lock held, `journal_lock` raises `JournalBusy` |
| `test_posix_syncs_the_directories` (POSIX) | `create` calls `sync_dir` for the temporary directory before the rename, and for the three directories after it |
| `test_imports_stay_small` | in a new process, `import bench.budget_log` loads none of `bench.ledger`, `quota`, `cli`, `pilot` and `backends` |

- [ ] **Step 2: Run them.** `pytest tests/bench/test_budget_log.py --no-cov -q` fails with `ModuleNotFoundError: No module named 'bench.budget_log'`.
- [ ] **Step 3: Implement `bench/budget_log.py`** with the interfaces above. `decode` uses `json.loads` with `object_pairs_hook` to refuse repeated keys and `parse_constant` to refuse `NaN` and `Infinity`, and `parse_float` to refuse every non-finite value. Every `ValueError` (too many digits and bad UTF-8 included) and `RecursionError` is `JournalInvalid`.
- [ ] **Step 4: Run them again** (all pass), then `ruff check .`, `ruff format --check .` and `mypy --strict token_sparen bench`.
- [ ] **Step 5: Commit** `feat(bench): durable file layer for the E4 budget journal`.

### Task 2: Record shapes

**Files:**
- Create: `bench/budget.py`
- Test: `tests/bench/test_budget.py`

**Interfaces (produces):** `check_shape(rec: Mapping[str, Any]) -> None`, which raises `RecordRefused("shape", ...)`, the class below, and these constants:

```python
Code = Literal["shape", "funds", "ended", "stopped", "reconcile", "retired", "open_run", "rule"]


class RecordRefused(JournalError):  # a NEW record breaks a rule; nothing was written
    code: Code
```

Constants:

```python
SCOPES = frozenset({"smoke-screening", "screening", "smoke-confirmation", "confirmation"})
REHEARSAL_SCOPE = "rehearsal"
STAGES = frozenset({"screening", "confirmation"})
STOP_REASONS = frozenset(
    {"key_leak", "unscanned", "other_leak", "internal", "provider", "overcharge"}
)
RETIRING = frozenset({"key_leak", "unscanned"})
CUT_OFF_REASONS = frozenset({"provider", "overcharge", "scope"})
CHECKPOINTS = frozenset(
    {
        "baseline-smoke-screening",
        "smokes-screening",
        "screening",
        "baseline-smoke-confirmation",
        "smokes-confirmation",
        "confirmation",
    }
)
```

A record has **exactly** the fields of its kind, plus `kind`, `at` (int >= 0) and, except for `host`, `budget_id`. Types: **id** = 32 lowercase hex digits (`uuid4().hex`); **sha** = 64 lowercase hex digits; **fp** = 16 lowercase hex digits; **pos** = int > 0; **nat** = int >= 0; **text** = non-empty str; **date** = exactly `\d{4}-\d{2}-\d{2}` in ASCII digits, and also valid for `date.fromisoformat`; **obj** = JSON object with only `dict` (with `str` keys), `list`, `str`, `int`, finite `float`, `bool` and `None` inside, nested at most 32 levels deep (the object itself is level 1, and only `dict` and `list` count) and with at most 100,000 values (a value that is used several times counts each time); every integer in a record, also inside an **obj**, is at most 2**63 - 1 and at least -(2**63 - 1); `| null` = may be null.

| Kind | Fields |
|---|---|
| `host` | `host_id` id, `salt` sha |
| `init` | `campaign` (`[a-z0-9][a-z0-9-]{0,39}`), `workspace` text, `workspace_sha256` sha (must be the sha256 of `workspace` as UTF-8) |
| `authorise` | `scope` (`SCOPES` or `REHEARSAL_SCOPE`), `cap` pos, `r` pos, `provider_limit` pos, `price_date` date, `price_sha256` sha, `policy_sha256` sha, `global_inference` and `no_priority_tier` (both must be `true`) |
| `stage_fixed` | `stage` (`STAGES`), `header` obj, `r` pos, `price_date` date, `policy_sha256` sha, `prices` obj, `plan` text \| null, `plan_sha256` sha \| null (both are set for confirmation, and both are null for screening; `plan` is the exact text that is later written to the ledger, so a final newline is refused, and `plan_sha256` is the sha256 of its UTF-8 bytes) |
| `run_open` | `run_id` id, `scope`, `key_id` text, `attempt` pos, `run_dir` (relative POSIX path with no empty, `.` or `..` part; each part has only `a-z`, `0-9`, `.`, `_` and `-`, so two paths are never one directory on a case-insensitive disk), `r` pos, `m` pos, `rehearsal_id` (sha, or the text `record`, only in scope `rehearsal`), `fingerprint` fp |
| `reserve` | `run_id` id, `request_id` id, `model` text, `amount` pos |
| `settle` | `run_id` id, `request_id` id, `amount` nat, `cost` (`known` or `estimated`), `reason` text, `usage` obj \| null |
| `cap_hit` | `run_id` id, `known` nat |
| `cut_off` | `run_id` id, `reason` (`CUT_OFF_REASONS`) |
| `run_close` | `run_id` id |
| `smoke_result` | `run_id` id, `clean` bool, `reasons` list of text (empty if and only if `clean`), `rehearsal_id` sha |
| `stop` | `stop_id` id, `run_id` id, `reason` (`STOP_REASONS`), `fingerprint` fp \| null (set if and only if the reason is in `RETIRING`) |
| `clear_stop` | `stop_id` id, `text` text |
| `campaign_end` | `text` text |
| `reconcile` | `reconcile_id` id, `checkpoint` (`CHECKPOINTS`), `console` nat, `last_run` id, `passed` bool, `correction` text \| null, `corrects` id \| null (both null or both set) |

- [ ] **Step 1: Write the failing tests.** `tests/bench/test_budget.py` gets one builder per kind that returns a valid record, with keyword overrides.

| Test | Asserts |
|---|---|
| `test_every_valid_record_is_accepted` (per kind) | `check_shape` returns None, also for `decode(encode(rec))`, and a `plan` text with spaces, escapes and non-ASCII characters has the same bytes afterwards |
| `test_missing_and_extra_fields_are_refused` (per kind) | `RecordRefused` with code `shape` after each single field is removed, and after `"extra": 1` is added |
| `test_numbers_must_be_real_integers` (per numeric field) | `True`, `1.0`, `"1"` and `-1` are refused; `0` is refused for pos and accepted for nat |
| `test_cross_field_rules` (parametrised) | each rule in brackets in the table is refused on both sides; so are a wrong `plan_sha256`, a `plan` that ends in `\n` but has the right hash, and the dates `20261130`, `2026-W49-1`, `2026-02-30` and one with non-ASCII digits |
| `test_objects_survive_the_file` (parametrised) | in each obj field, these are refused with code `shape`: a tuple, an integer or `None` key, `{1: 0, "1": 0}`, `NaN`, an object of another type, 33 levels (32 are accepted, also with a number in the innermost one), and `2**63` (`2**63 - 1` is accepted). A numeric field refuses `2**63` too. For every accepted record, `decode(encode(rec))[0] == [rec]` with the same types |
| `test_text_must_be_utf8` (per text field) | a lone surrogate is refused with code `shape`, in nested text and keys too |
| `test_run_dir_stays_inside` (parametrised) | `/a`, `../a`, `a/../b`, `a//b`, `./a`, `a/`, `a\\b`, `C:/a` and `""` are refused; `runs/screening/ab/a1` is accepted |
| `test_error_messages_hold_no_values` | `"SECRET"` in each field where it is invalid, `["SECRET"]` in each text field, and `"SECRET"` as the kind and as an extra field name: `SECRET` is never in the message |

- [ ] **Step 2: Run them.** They fail with `ModuleNotFoundError: No module named 'bench.budget'`.
- [ ] **Step 3: Implement** the constants and `check_shape`: one mapping from kind to field checkers, and one function for the cross-field rules. The check of nested JSON uses a loop, not recursion.
- [ ] **Step 4: Run the tests, lint, format and types.** All pass.
- [ ] **Step 5: Commit** `feat(bench): record shapes of the E4 budget journal`.

### Task 3: State, rules and admission

**Files:**
- Modify: `bench/budget.py`
- Test: `tests/bench/test_budget.py`

**Interfaces:**
- Consumes: `check_shape` and the constants (Task 2).
- Produces:

```python
@dataclass
class Run:
    run_id: str; budget_id: str; scope: str; key_id: str; attempt: int; run_dir: str
    r: int; m: int; cap: int            # cap: the scope's cap when the run opened
    rehearsal_id: str; fingerprint: str
    reservations: dict[str, int]        # open request_id -> amount
    known: int; estimated: int
    cap_hit: bool; cut_off: str | None; closed: bool
    stops: dict[str, str]               # reason -> stop_id
    # property open_amount: int = sum(reservations.values())

@dataclass
class Campaign:
    budget_id: str; campaign: str; workspace: str; workspace_sha256: str
    authorised: dict[str, dict[str, Any]]   # scope -> latest authorise record
    authorisations: list[tuple[int, dict[str, Any]]]  # (record number, record), all, in order
    fixed: dict[str, dict[str, Any]]        # stage -> stage_fixed record
    spent: dict[str, int]                   # scope -> all charges, known and estimated
    uncleared: dict[str, str]               # stop_id -> reason
    failed_reconcile: str | None            # id of a failed record that has no correction yet
    ended: bool

@dataclass
class State:
    host_id: str; salt: str
    count: int                              # records applied; power saves it as its position
    campaigns: dict[str, Campaign]          # budget_id -> Campaign
    runs: dict[str, Run]                    # run_id -> Run (all of them)
    open_run: str | None
    retired: set[str]                       # fingerprints
    smoke_results: dict[str, dict[str, Any]]  # run_id -> smoke_result record
    reconciles: list[dict[str, Any]]        # all reconcile records, in order
    closed: dict[str, list[str]]            # budget_id -> closed run_ids, in the order they closed
    # plus private indexes for the rules below

Admission = Literal["admit", "wait", "cap_hit", "scope", "refused", "internal"]
def admission(state: State, run_id: str, amount: int) -> Admission
    # ValueError (a caller error): unknown run_id, or an amount that is not an int > 0
def fingerprint(salt: str, key: str) -> str   # sha256((salt + key).encode()).hexdigest()[:16]
def check(state: State | None, rec: Mapping[str, Any]) -> None   # RecordRefused; never changes the state
def apply(state: State | None, rec: Mapping[str, Any]) -> State  # calls check first, then changes the state
def replay(records: Iterable[Mapping[str, Any]], state: State | None = None, *, start: int = 0) -> State | None
    # turns RecordRefused into JournalInvalid with the record number in the file (start + 1, ...)
    # returns state unchanged for no records (None if there was none)
def reconcile_passes(known: int, estimated: int, console: int) -> bool
    # tolerance = max(10_000, known // 100); known - tolerance <= console <= known + estimated + tolerance
```

`admission` returns the first match. `spent` is the total for the run's scope, this run included:

1. `refused`: the run is closed, or has a `cap_hit`, a `cut_off` or any stop.
2. `cap_hit`: `known >= r`.
3. `internal`: `amount > m`.
4. `wait`: `known + open_amount + amount > r + m`.
5. If `spent + open_amount + amount > cap`: `wait` if a reservation is open, otherwise `scope`.
6. `admit`.

**Rules of `check`**, after `check_shape`. Every id (`host_id`, `budget_id` in `init`, `run_id` in `run_open`, `request_id` in `reserve`, `stop_id` in `stop`, `reconcile_id`) is new in the **whole** journal, in one set for all types (a `stop_id` can never equal a `request_id`). Codes: each rule's code is `rule`, unless its condition names another one in brackets. If several rules are broken, the code is the first that applies in this order: `shape`, `rule` for an unknown or wrong `budget_id` or run (a closed run counts as wrong wherever an open one is needed), `ended`, `open_run`, `stopped`, `reconcile`, `retired`, every other `rule`, `funds`. `at` may go backwards, because clocks do.

| Kind | Refused unless |
|---|---|
| `host` | it is the first record. Every other kind needs a state, and every kind except `host` and `init` needs a known `budget_id` |
| `reserve`, `settle`, `cap_hit`, `cut_off`, `run_close`, `stop` and `smoke_result` (the early run check; `run_open` and the `last_run` of `reconcile` are not part of it) | the run belongs to `budget_id` and, except for `smoke_result`, is open |
| after the campaign has ended (`ended`) | only `settle`, `stop`, `cut_off`, `run_close` and `smoke_result` are accepted |
| `init` | neither the campaign nor `workspace_sha256` has an `init` yet |
| `authorise` | `provider_limit` >= the sum of the latest caps of all scopes, this one included; for the scopes `screening` and `confirmation` only: if this stage is fixed, `r` is the fixed `r`. `rehearsal` is accepted only if the campaign is named `rehearsal`, and that campaign accepts no other scope |
| `stage_fixed` | no run is open on the host (`open_run`); the stage is not fixed; there is no uncleared stop (`stopped`) and no failed reconciliation (`reconcile`); `r`, `price_date` and `policy_sha256` equal those of the scope's latest `authorise`; confirmation also needs screening to be fixed |
| `run_open` | no run is open on the host (`open_run`); there is no uncleared stop (`stopped`) and no failed reconciliation (`reconcile`); the fingerprint is not retired (`retired`); the scope is authorised and `r` equals its latest `r`; `(budget_id, key_id, attempt)` and `(budget_id, run_dir)` are new; a stage scope needs its fixed stage, and a smoke scope needs its stage **not** to be fixed; `spent + r + m <= cap` (`funds`; equal is allowed). `funds` is checked last, so it means that only money is missing |
| `reserve` | `admission` returns `admit` |
| `settle` | the reservation is open; if `amount` is above the reservation, the run already has an `overcharge` stop, whatever `cost` is. An `estimated` amount is at least the reservation |
| `cap_hit` | there is no `cap_hit`, `cut_off` or stop yet; `known` equals the run's `known` and is >= `r` |
| `cut_off` | there is no `cap_hit` or `cut_off` yet; `provider` and `overcharge` need this stop in the run; `scope` needs no stop, no open reservation, `known < r` and `spent + m > cap` (if even a reservation of `m` fits, the scope cannot be the reason) |
| `run_close` | no reservation is open |
| `smoke_result` | the run is closed, its scope is a smoke scope, it has no result yet, and `rehearsal_id` is the same. `clean` also needs that the run has no stop, `cap_hit` or `cut_off` and that `estimated == 0` |
| `stop` | the run does not have this reason yet; a fingerprint is that of the run |
| `clear_stop` | no run is open on the host (`open_run`); the stop belongs to this campaign and is not cleared |
| `campaign_end` | no run is open on the host (`open_run`), or the open run belongs to this campaign, has an `unscanned` stop and has no open reservation (`--lost-workspace`). After an automatic end, it is refused like every other record, and recovery skips it |
| `reconcile` | no run is open on the host (`open_run`); `last_run` is this campaign's **most recently** closed run; `passed` equals `reconcile_passes` with the campaign's totals over all scopes (known and estimated). Without `corrects`: there is no failed reconciliation (`reconcile`), and `(checkpoint, last_run)` is new. With `corrects`: it is the failed reconciliation, with the same `checkpoint` and `last_run` |

**Changes by `apply`** that the fields do not already show (`apply` stores deep copies, so a caller can never change the state through its record):

- `settle` removes the reservation and adds `amount` to `known` or `estimated` of the run and to `spent` of the scope.
- `stop` adds the fingerprint (if any) to `retired` for good and the stop to `uncleared`.
- The campaign has **ended** after: an `overcharge` stop; the second `internal` stop for the same `(budget_id, key_id)`, over all runs, cleared or not; a `reconcile` with `corrects` that did not pass; or `campaign_end`.
- A failed `reconcile` without `corrects` sets `failed_reconcile`. A correction clears it.

- [ ] **Step 1: Write the failing tests.** `_base()` returns a replayed state with `host`, `init` and authorisations of `smoke-screening` and `screening` (`cap=1000`, `r=100`, `provider_limit=10_000`). `_opened(scope="smoke-screening", m=50)` adds an open run. Tests use the builders of Task 2.

| Test | Asserts |
|---|---|
| `test_each_rule` (one case per condition in the rules table) | `check` raises `RecordRefused` with the code from the table, and a deep copy of the state from before is equal to the state after. Records that break several rules get the code that comes first in the order. A matching case with only this condition fixed is accepted |
| `test_run_open_at_the_exact_limit` | `spent + r + m == cap` is accepted, and one more micro-USD is refused |
| `test_admission_order` (parametrised, one case per result, and one for each pair of results that can both apply) | exactly the first match. An amount above `m` after each way a run can end is `refused`, never `internal`. Unknown runs and the amounts `0`, `-1`, `True` and `1.0` raise `ValueError` |
| `test_the_run_cap_ignores_the_request_size` | at `known == 99`, amounts 1 and 50 are both admitted; at `known == 100`, both are `cap_hit` |
| `test_one_request_always_fits_rule_2` | for all `known` in `0..99` and all amounts in `1..50`, with nothing open and enough scope left: `admit` |
| `test_estimated_charges_use_up_only_the_scope` | estimated charges above `r + m` never give `cap_hit`. They give `scope` as soon as the next amount does not fit, and the last amount that fits exactly is admitted |
| `test_an_estimate_is_never_below_its_reservation` | 0 and one micro-USD less are refused, and the exact amount is accepted; a smoke with any estimated charge is then never `clean` |
| `test_waiting_and_then_scope` | a request over the scope's cap waits while another is open; after that one is settled in full as `estimated`, it is `scope` |
| `test_a_changed_cap_applies_to_the_next_run` | with a run open, a lower cap does not change its admissions; the next `run_open` uses the new cap |
| `test_the_run_never_costs_more_than_r_plus_m_known` | 500 random sequences (`random.Random(0)`) of `reserve` and `settle` with `known` charges up to the reservation, and later also `estimated` charges of exactly the reservation, first with `known` costs only: `known + open_amount <= r + m` always holds. When `estimated` charges are mixed in, `spent + open_amount <= cap` always holds too |
| `test_an_overcharge_is_stopped_before_it_is_settled` | for `known` and for `estimated`: a `settle` one micro-USD above its reservation is refused; after the `overcharge` stop it is accepted, and the campaign has ended. Then `run_close` is accepted, while `run_open`, `authorise`, `reconcile` and `clear_stop` are refused |
| `test_retired_keys_are_refused_in_every_campaign` | a `key_leak` in campaign A refuses the same fingerprint in campaign B, also after `clear_stop`; the same with `unscanned` |
| `test_the_second_internal_stop_for_a_key_ends_the_campaign` | after a cleared first stop, a second run of the same `key_id` with an `internal` stop ends the campaign; with another `key_id`, it does not |
| `test_only_one_failed_reconciliation_and_one_correction` | after a failure, `run_open` and every other `reconcile` are refused; a passing correction allows them again, and a failed one ends the campaign. An older `last_run` or a wrong `passed` is refused in both directions |
| `test_reconcile_limits` | with `known` 0, 999_999 and 2_000_000 and `estimated` 500, the tolerance is 10_000, 10_000 and 20_000. `reconcile_passes` is called directly: it is true at both limits and false one micro-USD outside each (also for a negative `console`, which `check_shape` refuses earlier) |
| `test_later_parts_can_read_the_evidence` | `smoke_results`, `reconciles` and `closed` hold the records in order, also after `replay`. So do `authorisations`, with the numbers of their records in the file, even if `at` goes backwards. `count` is the number of records applied |
| `test_a_lost_workspace_can_be_closed` | with a run open: `campaign_end` is refused without an `unscanned` stop. It is also refused with this stop and an open reservation, and accepted after that is settled; `run_close` is then accepted and frees the host for campaign B. If an `overcharge` or a second `internal` stop has already ended the campaign, `campaign_end` is refused, and `unscanned` and `run_close` are still accepted and free the host |
| `test_campaigns_are_independent` | spending, stops, ends and failed reconciliations of A never change B; an open run or retired key of A does |
| `test_fixed_stages` | `r`, the date and the policy hash must match; another `r` is refused afterwards, but another cap is accepted; smokes of this stage are refused, and smokes of the other stage are not |
| `test_replay_equals_apply` | for the random sequences above, `replay(all records) == ` the state built step by step |
| `test_replay_names_the_record_but_no_value` | the message has the record number (from 1) and the kind, and none of its values |
| `test_fingerprint` | `fingerprint("ab", "c") == hashlib.sha256(b"abc").hexdigest()[:16]` |

- [ ] **Step 2: Run them.** They fail because these names do not exist yet.
- [ ] **Step 3: Implement** with one checker and one change function per kind. `check` never changes the state. `apply` makes changes only after `check` has accepted the record. `State` compares by value (a dataclass with its private indexes as fields).
- [ ] **Step 4: Run the tests, lint, format and types.** All pass.
- [ ] **Step 5: Commit** `feat(bench): rules and admission of the E4 budget journal`.

### Task 4: The budget store

**Files:**
- Modify: `bench/budget.py`
- Modify: `bench/README.md` (module list), `MEMORY.md` (dated entry; the spec already names `budget_log.py`)
- Test: `tests/bench/test_budget.py`

**Interfaces:**
- Consumes: `Log`, `create` and `journal_lock` (Task 1); `State`, `apply`, `check` and `admission` (Task 3).
- Produces:

```python
Build = Callable[[State], Mapping[str, Any] | None]   # fields without "at"; None: write nothing

def new_id() -> str                                    # uuid4().hex

class Budget:
    def __init__(self, parent: Path, *, clock: Callable[[], float] = time.time) -> None
    @classmethod
    def create(cls, parent: Path, *, clock: Callable[[], float] = time.time) -> "Budget"
        # under the journal lock: the host record with new_id() and secrets.token_hex(32)
    def view(self) -> State
        # thread lock, then journal lock: (read_new, replay) while _stale, then a deep copy of the state
    def write(self, build: Build) -> Mapping[str, Any] | None
        # thread lock, then journal lock: (read_new, replay) and (append, apply) each while _stale;
        # between them: build, normalise, check
```

`build` gets the store's own state, so that a write never copies it. It must only read it, and only while `write` runs. Code outside `write` uses `view()`. The state is `Budget._state: State | None`, which tests may read without a lock. `write` sets `at = int(clock())`, replacing any `at` that `build` returned, and **normalises** the record. It calls `check_shape`, encodes and decodes it, and refuses it with code `shape` if `encode` or `decode` fails or the result differs in value or type. From then on, it uses only the decoded copy for `check`, the append and `apply`. It returns a deep copy of it. If `apply` raises any `Exception` after the append, `write` raises `JournalFailed` instead, because the record **is** in the file. Interruptions pass unchanged. The first error is not chained, because it could hold a value. `JournalUsage` from `append` changes nothing, so it does not make the state stale. So `RecordRefused` always means that nothing was written. It is always about the **new** record, and `JournalInvalid` always about the existing file, so callers never need the message. If `check` refuses the record, or `build` raises an exception, nothing is written and the store can still be used. After `JournalInvalid`, every later call of this `Budget` raises it. A file failure raises `JournalFailed` for this path in the whole process, and a stale state only for this `Budget`. `Budget` takes the journal lock through `Log.locked`. Before its first successful read, `JournalMissing` and `JournalLost` can be tried again. Any error after that is one of the other types. `replay` gets `start = state.count`, or 0 without a state, from **before** the batch (never `Log.count`, which already includes it). `JournalBusy` writes nothing, and the caller decides what to do (the proxy hands over, a command fails). Each `Budget` has its own `threading.Lock`. `view` and `write` hold it for their whole call, and both waits share **one** deadline of `LOCK_TIMEOUT_S`. If it passes while a call waits for either lock, the call raises `JournalBusy`. Different `Budget` objects and processes exclude each other through the journal lock.

- [ ] **Step 1: Write the failing tests.**

| Test | Asserts |
|---|---|
| `test_create_and_reopen` | the first record is a valid `host`; a new `Budget(parent).view()` is equal to the first one's; a second `create` raises `JournalExists` and changes no byte |
| `test_write_returns_only_after_the_sync` | a replaced `sync_file` sees the full line in the file and the old `_state`; after `write` returns, the state is new |
| `test_a_refused_record_is_not_written` | after a refused record and an exception in `build`, the file's bytes are the same, and the next valid `write` works |
| `test_view_is_a_copy` | changing every field of a `view()` leaves the next `view()` equal to before |
| `test_another_process_is_seen_before_the_check` | budget A has a state, a subprocess lowers the cap, and A's next `run_open` at the old limit is refused |
| `test_a_failed_sync_ends_this_store_and_a_new_one_counts_the_record` | `reserve` with a failing sync raises `JournalFailed`; so do `write` and `view` afterwards, also of a new `Budget` in this process. In a new process, the reservation is open |
| `test_an_interruption_never_loses_or_repeats_a_record` (parametrised) | `KeyboardInterrupt` and `MemoryError` after `read_new`, during `replay`, after `append` returned and before `apply`, and during `apply`; and also a `RecordRefused` (code `funds`, for a `run_open`) and a `ValueError` from `apply` after the append. For these two, this call itself raises `JournalFailed`, never `RecordRefused`. For a `settle`: this `Budget` can neither `write` nor `view` (a second `settle` raises `JournalFailed`, and the file stays the same). A new `Budget` in the same process, and a new process, replay the file. If the interruption is **inside** `append`, the new `Budget` in this process is blocked too. Where they work, the replay is valid, the charge counts exactly once, and a second `settle` is refused |
| `test_recovery_after_every_record_type` (per kind except `host`, which the `create` tests cover) | a subprocess writes a valid history up to this kind. It is killed (`os._exit`) after the write but before the sync, and again after the sync. A new process replays it, accepts the next valid record, and counts every charge once |
| `test_a_record_that_does_not_survive_the_file_is_refused` | with `check_shape` replaced by a function that does nothing, a tuple and a 5,000-level object get code `shape`; the bytes stay the same, and the store still works |
| `test_records_are_copies` | changing the mapping that `build` returned, or the record that `write` returned, never changes `view()` |
| `test_errors_keep_their_type` | after `JournalMissing` or `JournalLost`, the same `Budget` works once a valid journal is there; after `JournalInvalid` from `read_new` or from the middle of `replay`, every call raises `JournalInvalid`, never `JournalFailed` |
| `test_a_lost_parent_is_permanent` | after a successful read, `parent` is moved away: `view` and `write` raise `JournalInvalid`, also after it is put back |
| `test_a_missing_parent` | `view` and `write` raise `JournalMissing` and create nothing; `Budget.create` creates only `parent` |
| `test_both_locks_share_one_deadline` | with `LOCK_TIMEOUT_S` at 0.3, the thread lock held for 0.2 s and the journal lock held for longer, `write` raises `JournalBusy` after less than 0.5 s |
| `test_errors_from_build_pass_unchanged` | an `OSError` and a `StoreBusy` raised by `build` come out as they are, nothing is written, and the store still works |
| `test_a_busy_lock_writes_nothing` | with the journal lock held, and then with the thread lock held, `JournalBusy`; after each release, the same `write` works |
| `test_refused_and_invalid_are_different` | a refused `run_open` without enough money has the code `funds`, and the store still works; an invalid record in the file gives `JournalInvalid` with its exact number in the file, also if it is the second of three records that were added after the first read |
| `test_parallel_reservations_never_pass_a_limit` | 16 threads make 20 attempts each: admit and reserve in one `write`, then settle the full amount as `known`. At the end, `known <= r + m` and no reservation is open, and a new `replay` of the file gives the same state |
| `test_invalid_history_is_never_extended` | a complete but invalid record in the file: `view` and `write` raise `JournalInvalid`, also when called again, and the bytes stay the same |
| `test_a_write_applies_only_new_records` | counted, not timed: after 200 closed runs, one `write` decodes no old record, calls `apply` exactly once, and never passes a `State`, `Campaign`, `Run` or one of the state's collections to `copy.deepcopy` (copies of the one record are allowed) |
| `test_imports_stay_small` | in a new process, `import bench.budget` loads none of `bench.ledger`, `quota`, `cli`, `pilot` and `backends` |

- [ ] **Step 2: Run them.** They fail with `ImportError: cannot import name 'Budget'`.
- [ ] **Step 3: Implement** `new_id` and `Budget`.
- [ ] **Step 4: Update the docs** named above. State in `bench/README.md` that nothing uses these modules yet.
- [ ] **Step 5: Run the full check set** from `CLAUDE.md`. All pass.
- [ ] **Step 6: Commit** `feat(bench): budget store for the E4 journal`.

### Task 5: Drift check, review and push

- [ ] **Step 1:** Run `drift-checker` against this plan and the spec sections named under **Spec**. Fix the code, or correct the plan or spec and record it in `MEMORY.md`.
- [ ] **Step 2:** Self-review the whole diff, then run `code-review`. Fix every real finding with a failing test first.
- [ ] **Step 3:** Run the full check set again and push. CI must pass on Linux, macOS and Windows. A job cancelled for lack of runners is rerun, and is never counted as passed.

## Review log

- **Review 1** (3 blockers, 10 majors, 9 minors). All were accepted:
  - **Blockers.** 1: `JournalExists`. 2: a failure blocks the path for the whole process. 3: every
    charge above its reservation needs the stop first.
  - **Majors.** 4: `refused` first. 5: stricter `cap_hit` and `scope`. 6: `RecordRefused` with codes. 7:
    every `OSError` outside `append` too. 8: a deleted journal. 9: reads take the lock (the spec is
    changed too). 10: the plan is stored as text. 11 and 12: `last_run`, `passed` and `clean` are
    checked, and the state keeps the evidence. 13: recovery skips `campaign_end` after an
    automatic end.
  - **Minors.** 14 only the last line is compared; 15 stage scopes only; 16 exact dates; 17 parser
    errors; 18 caller errors; 19 one set of ids; 20 record numbers; 21 thread lock; 22 all checks
    before every commit.

- **Review 2** (1 blocker, 5 majors, 16 minors). All were accepted:
  - **Blocker.** 1: `guard` marks the path as unsafe before each critical section, so any
    interruption blocks this process, and the record counts exactly once.
  - **Majors.** 2: found bytes are synced before use, with a disclosed limit. 3: only `create` makes
    `parent`. 4: nested values are checked, and only the decoded copy is used. 5: all
    authorisations with their record numbers, and `count`. 6: `append` never cuts off a complete
    record.
  - **Minors.** 7 lock errors that look busy; 8 converted errors; 9 and 10 lock file and inode limits; 11
    `create` results; 12 a test for a new process; 13 messages; 14 `run_dir`; 15 UTF-8; 16
    estimated charges; 17 order of codes; 18 a direct test; 19 one deadline; 20 test hooks; 21
    `O_BINARY`; 22 a crash at every `create` step and for every record type. `budget.json`,
    identity files and commands of X8 belong to later parts.
  - **Self-review.** `guard` frees the path only after a fixed list of errors, so a
    `RecordRefused` from `apply` after an append blocks it. `JournalUsage` is a caller error.

- **Review 3** (1 blocker, 3 majors, 7 minors). All were accepted:
  - **Blocker 1, major 2:** sections that are never nested and have their own marks replace `guard`.
    A stale state blocks only its `Budget`.
  - **Other majors.** 3: a lost `parent` is a permanent `JournalInvalid`. 4: only copies of the state
    are forbidden.
  - **Minors.** 5 `host` in the crash tests; 6 Windows; 7 syncs for new parents; 8 one real path for
    each journal; 9 codes; 10 the plan's newline; 11 record numbers.

- **Review 4** (no blockers, 2 majors, 8 minors). The condition below is met. All findings were
  accepted and fixed before Task 1, and the fixes have had a self-review only:
  - **Majors.** 1: only `parent` itself is ever created, and the same three directories are always
    synced. 2: after the append, every error from `apply` is `JournalFailed`.
  - **Minors.** 3 no `private_mkdir`; 4 interruptions while taking the lock; 5 Review Focus 4; 6 one saved
    path for each `Log`; 7 no open reservation at `campaign_end`; 8 the early run check; 9 integer
    and nesting limits; 10 both sides of the rename.

- **Drift check** (after Tasks 1-4). It found no overspending in the cases it checked. Changes:
  - **Code**, each with a test that failed first: an unreadable `budget/` is never taken for a
    missing one; another spelling of the same directory is blocked too; huge amounts give a result
    instead of an error; the block is checked before a caller error; `create` sets its own modes.
    The inode exception is limited to Windows, by reading only.
  - **Tests:** the missing and incomplete rows were added. The most important: a request after a
    `scope` cut-off, the order of `cap_hit`, and ids that are used twice. Line coverage was 100 %
    for `budget.py`, yet removing these rules did not fail a test. So every condition in the rules
    was also changed one at a time, to see whether a test fails.
  - **This plan:** the identity keys, Windows identities, the effects of `locked` on `parent`, the check
    in `append`, and `at`.
  - **Commits:** Task 1 has its own commit. Tasks 2-4 share one, after one run of the full check set.
- **Code review** (medium; 10 findings, nothing that blocks). All were fixed. Findings 1-6, 9 and 10 have tests. For 5, the test was first run with the limit in place, because it takes about half an hour without it. Every other new test failed first, except the new test for 8. Finding 7 (an inode that is used again) is an accepted limit. For 8, a fake clock replaces real waiting.
- **One change at a time** (after the drift check): 153 changes to the conditions of the rules, of which the tests caught 150. One more is now caught by a new test for an exact limit. The last two have no effect, because other rules always cover them (worked out from the rules, not proven by a test).
- **Self-review** (after Task 4). If the file was replaced during a write, `Budget` did not keep
  `JournalInvalid`. Fixed, with a test that failed first.

This plan had to pass a cold review without blockers before Task 1 started.
