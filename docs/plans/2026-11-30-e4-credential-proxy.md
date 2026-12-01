# E4 credential proxy and API-key budget

Status: revision 13 (after cold reviews 1-12), not implemented. The fixes for review 12 have had a
self-review only. This spec gets no more full cold reviews. It is built in small parts instead, and
the plan of each part must pass a cold review without blockers **before** any of its code is
written (Order of work). On 2026-11-30 the owner delegated the design decisions and asked for
repeated self-review. Money, keys, signatures and changes to the gate stay with the owner. Nothing
here authorises spending, an API key or a real run. It replaces the credential, quota and
model-selection parts of `2026-11-27-token-sparen-m5.md`. Its grading, freeze, gate statistics and
anchor checks stay.

## Why

1. **E4 cannot start.** Every E4 run sets `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1`. On Linux the
   tested Claude Code versions then refuse to start without bubblewrap, and bubblewrap cannot
   create its namespaces in our containers (pilot plan, D6).
2. **The scrub was never a barrier.** Processes with the agent's uid can read the mounted secret
   file and the agent's `/proc/<pid>/environ` (`bench/container/entry.sh`). Agents run
   third-party code with network access.

The proxy does not repair the scrub. It removes what the scrub protects: with no real credential
in the container, E4 turns the scrub off. The Claude Code docs do not say this is acceptable.
It is a decision of this spec, disclosed in the method.

## Decisions

| # | Decision | By |
|---|---|---|
| 1 | Write this spec; leave the choice of credential to the drafter | owner, 2026-11-30 |
| 2 | E4 uses a new, dedicated API key, not Max OAuth | drafter, under 1 |
| 3 | A host-side proxy, inside the scheduler process | drafter, under 1 |
| 4 | The v1.0 gate does not change, so confirmation keeps its pace (D7) | owner, earlier; pace: drafter |
| 5 | Reaching the run cap is a graded outcome, like the timeout (D6) | drafter, under the owner's delegation of 2026-11-30 |
| 6 | WebSearch is off for all arms (D8) | drafter, under the owner's delegation of 2026-11-30 |
| 7 | The Max quota rules (60 % weekly, 85 % five-hour, four runs per window) no longer apply to E4, because it does not use Max. The owner's limits on Max use for development work are not affected. Screening has no pace; only the budget limits it | drafter, under the owner's delegation of 2026-11-30 |
| 8 | Exact model ids replace M5's `sonnet` alias for screening. The confirmation model is Claude Code's default when its policy is committed, not at the first confirmation run (D7) | drafter, under the owner's delegation of 2026-11-30 |
| 9 | A response of unknown cost never ends a run by itself. It uses up the scope cap. If a harness stop cuts a run off, the run is not graded, the attempt is published, and the campaign stops or pauses (D5, D6) | drafter, under the owner's delegation of 2026-11-30 |
| 10 | The caps of each scope (D5) | **open: owner, before any paid run** |

Why not OAuth: the terms say developers may not "collect, store, or intermediate" Claude.ai
credentials. They allow a user to sign in to the unmodified binary, and do not address a proxy
that injects the user's own token. The pilot's approval and budget do not carry over to E4.

## Goals, non-goals and anti-goals

- **Goals:** the real key never enters a container; all arms use one route; spending is limited by
  durable caps the owner set; a crash never resets a cap or leaves a usable credential.
- **Non-goals:** egress restriction; a general gateway; OAuth, cloud providers, Windows or native
  Linux hosts; calibration of the competitors' liveness probes and of the `TOOL_MARKERS` check
  (both still block E4); changes to the pilot, which stays closed; protection against an owner
  who deletes the budget state on purpose.
- **Anti-goals:** a rule that reruns or excludes a run **because** it was expensive, or a capped or
  cut-off attempt that is not counted in public; an arm that bypasses the proxy; a change of tasks,
  floors or sample size in response to results.

## Approaches

| Approach | Trade-off | Decision |
|---|---|---|
| **Reverse proxy on the host, in the scheduler process** (`ANTHROPIC_BASE_URL`) | No key in Docker and no new dependency; access ends when the scheduler dies. Claude Code changes some defaults behind a custom base URL | **chosen** |
| Proxy in a sidecar container | Same client behaviour, but the key is in Docker, and the one-container rule, orphan handling and an image all grow | rejected |
| Host proxy on a mounted Unix socket | No TCP listener, but every container needs a relay, and mounted host sockets are unproven on this Docker Desktop setup | rejected |
| `HTTPS_PROXY` with TLS interception | Keeps the first-party host name, but needs a CA in every container, affects other tools' traffic, and terminates TLS for more hosts | rejected |
| Key in the container with the scrub off (as in the pilot) | Least work, but any code in the run can take a billable key | rejected |
| Bubblewrap with `enableWeakerNestedSandbox` | Documented for unprivileged Docker, but it addresses mounting `/proc`, while the pilot could not create the namespaces; the key would stay in the container | rejected |

## Design

### D1. Topology and lifecycle

- New modules, standard library only: `bench/proxy.py` (listener and forwarding),
  `bench/proxy_wire.py` (strict HTTP), `bench/proxy_gate.py` (admission, charges and stops of one
  run), `bench/proxy_policy.py` (policy, body checks and reservations), `bench/proxy_meter.py`
  (charges), `bench/budget_log.py` (the journal's bytes) and `bench/budget.py` (its rules and
  arithmetic). They import only `streamjson` and `jsonstore` from outside, so the pilot's import
  test still holds. `bench/ledger.py` does not change its file handling: the journal has its own
  writer and reader (D5).
- `DockerBackend` gets a `ProxyFactory`. Its `open(req)` returns a session with `url`, `run_token`,
  `secret` (for the leak scan), `revoke()` and `close() -> ProxyReport`. `RunOutcome` gains `proxy:
  ProxyReport | None` and `stops: tuple[StopReason, ...]` (D6). It has all the run's stops in
  order: the proxy's, and then the leak scan's, which the backend adds after the scan. `end.proxy`
  copies this list, so a normal leak never counts as a mismatch. The factory holds the key, the
  journal, the scope and the policy; the backend never reads them from an environment.
- Each run gets its own listener in the scheduler process. If that process dies, so does the
  listener, and a surviving container can no longer reach the API with our key.
- It listens on `127.0.0.1` and an ephemeral port. Containers reach it at
  `http://host.docker.internal:<port>`. Binding to `0.0.0.0` is never a fallback. This hop is
  plain HTTP. It carries prompts and the run token, never the key.
- **Host check**, before anything is written by `run`, `smoke` or `proxy rehearse`: macOS;
  `DOCKER_HOST` is unset or `unix://`; the endpoint of the active context is `unix://`; and
  `docker info` gives the operating system `Docker Desktop`. Proxy mode refuses per-arm
  `networks` overrides. Every other host is refused.
- **Order:** the backend's existing checks that can refuse a run (plugin, template, orphans, run
  directory), then `run_open` (D5), run token, listener, container. If `run_open` is refused or
  cannot be synced, `open` raises `RunNotOpened`, no container starts, and the ledger gets **no
  `end`**: the `start` is then treated like a crash before the container. If the scope has too
  little left, for example because the cap was lowered, the result is `paused_budget`. If it could
  not be synced, the hand-over below applies. Every other cause is a usage refusal (2). `wall_s`
  ends when `docker run` returns, so it never includes the steps below. After the container ends:
  revoke, remove the container, drain for at most 120 s, settle, close the listener, scan the
  outputs for the key, write any `stop`, finish any quarantine, `run_close`, then classify.
  Everything from the revoke to `run_close` also runs after an exception. The next run starts only
  after all of it. At the drain deadline the proxy shuts down the remaining upstream sockets and
  charges each open reservation in full.
- **Hand-over to recovery.** If the journal fails (a write, sync or lock timeout) after `run_open`
  was attempted, or the container's removal cannot be confirmed with the daemon (a Docker error or
  timeout included), the process acts **as if it had crashed**. If the journal fails, the proxy
  revokes the run at once but keeps the listener open. The request that met the failure and every
  later one with this run's token get the 503 from D4, even though the token is revoked. Requests
  without this token still get a 401. A watcher thread runs `docker kill` on the container, so the
  main thread's `docker run` returns, with the host's backstop as the fallback. The main thread
  then closes the listener and all upstream sockets, and tries to remove the container. After that
  it writes nothing more for this run: no scan, quarantine, `stop`, `run_close`, result file or
  ledger `end`. It exits with 13. The run directory stays as it is, readable only by the owner, and
  may hold a leaked key until recovery. The next `run`, `smoke` or `budget recover` finishes the
  run. This path has no durable stop, because every restart is an owner action. An internal error
  in the proxy is not a hand-over (D6 row 2). It also applies if a leak's `stop` cannot be recorded
  or the quarantine fails. So quarantine never deletes the evidence first, and a closed run never
  holds leaked contents.
- **Other failures after `run_open`.** The backend catches every exception from here on, so a
  `BackendError` never leaves `run` without the `ProxyReport`. If the listener, secret file or
  proxy fails, the result is an internal error (D6 row 2). For any other error, such as a refused
  mount or a failed `docker run`, the status is `infra_fail/docker`, counted as today. Both get a
  normal `run_close` and an `end` with the report.
- **Startup order** of `run` and `smoke`:
  1. checks that write nothing: host, credential variables (D2), identity (D5) and the key file;
  2. the account lock, and `bench.lock` for step 3;
  3. recovery (below), even if step 4 then refuses the command;
  4. all other checks: a retired key (not checked before, because recovery may need it), stops,
     authorisation, reconciliation, attempts, approval flags, rehearsal and clean smokes.
- **Recovery** works only on an open run of the **same** campaign and workspace (budget id,
  `W/budget.json` and workspace hash). Otherwise it changes nothing, refuses and names the open
  run's campaign. Run directories in `run_open` are relative to `W`. Recovery removes leftover
  bench containers and confirms with the daemon that none is left. If Docker fails or a container
  remains, the command is refused, writes nothing, and the run stays open. Then, for a run left
  open, it settles each open reservation in full as `estimated` (`crash`), scans the run directory
  named in `run_open`, writes any `stop`, finishes any quarantine, and then writes `run_close`. If
  the key's fingerprint is not the run's, the command is refused and changes nothing: the key file
  may simply be the wrong one. If the right key is gone, the owner runs `budget recover
  --without-key`. It first syncs a `stop` with reason `unscanned`, then deletes the directory's
  contents unread, leaves a marker, and writes `run_close`. Because a leak cannot be ruled out,
  this retires the key from that run's `run_open` (D6). In every case, the attempt is treated like
  any crash before `end`. `budget recover --out W --campaign C (--key-file F | --without-key)` does
  steps 1-3 without starting a run. If the open run's workspace or its `budget.json` is lost,
  `budget recover --lost-workspace --campaign C` is the only way to close the run. It needs a valid
  journal and no `--out` or key. Under the account lock, it confirms that no bench container is
  left, settles the open reservations in full, syncs a `stop` with reason `unscanned` (which
  retires the key) and a `campaign_end` (unless the campaign has already ended), and then writes
  `run_close`. After a crash, it repeats only the records that are missing. It never reads or
  deletes a directory, and the owner is told to delete what is left of it. It refuses if the
  workspace recorded in `init` is still `ready`. For this check, `init` also keeps the workspace's
  path (user-local, never published).
- **Locks**, always in this order: account lock, `bench.lock`, journal lock. There is **one**
  `bench.lock`, `W/bench.lock`, which grading uses today. `LocalSwebench.grade` takes it for each
  harness run, so `preflight` and `grade` must not hold it around the grader (`locked` is not
  re-entrant; a fix for `preflight` was made with revision 8). `run`, `smoke`, recovery and the
  rehearsal children use it too. The scheduler gets its path and no longer uses
  `W/stages/<stage>/work/bench.lock`. `power`, `invalidate`, `calibrate`, `preflight`, `prepare
  harness`, `run --plan-only` and standalone `grade` hold the account lock for their whole life, so
  their checks and writes cannot overlap with each other or a run. They need no key. If a run is
  open, they refuse and name `budget recover`. `freeze` also holds the account lock and refuses in
  the same way. Commands that only read (`status`, `analyse`, `gate`, `report`, `budget status`)
  take no new lock. `anchors publish` works as today. D5 says which checks each command makes.
  `run`, `smoke` and `rehearse` hold the account lock for their whole life and `bench.lock` around
  each container (D9 describes the processes of `rehearse`). The journal lock is
  `<home>/.token-sparen-bench/budget-journal.lock`, outside `budget/`, so taking it never creates
  `budget/`. Everything that writes takes it, the first `init` included. Reads take it too, because
  a read without it could mix an old torn tail with the line that replaces it. Commands that only
  read (`status`, for example) hold it only for this read, and never create the state's parent
  directory. `budget` commands take only the journal lock and hold it for the whole check and
  write, so they also work during a run. There are three exceptions. `end-campaign` and `reconcile`
  first take the account lock, so they are refused while a scheduler lives, even if it only waits.
  `recover` takes all three locks, but `--lost-workspace` only the account and journal locks,
  because its `bench.lock` is lost. Both forms of `recover` make the host check first. Timeouts:
  none for the account lock (a second command is refused at once, as today), 6 h for `bench.lock`
  (as today) and 30 s for the journal lock. After 30 s a `budget` command fails, and for the proxy
  it is a journal failure (hand-over). If `bench.lock` times out, the command exits with 2
  (`StoreBusy` joins `_REFUSALS`). `run_open` is only written under `bench.lock`, so the ledger
  `start` then has no `end` and is treated like a crash before the container.

### D2. Credentials

- **Real key.** `--key-file` replaces `--token-file`. `read_token`'s file checks stay (0600, owned
  by the user, no link, one open), and the value must start with `sk-ant-api`. `read_token` itself
  does not change. E4 always gives it a path and checks the prefix afterwards, so the variable for
  the file's path is not used. A **real command** is every `python -m bench` command in a workspace
  that is not a dry run. `bench.pilot` is separate. `run`, `smoke`, `proxy rehearse`, `budget
  recover`, `preflight` and `grade` refuse to run while `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`
  or `CLAUDE_CODE_OAUTH_TOKEN` is set. The value stays in memory. It is never in a child process's
  environment, argv, a file we write, a log or an exception message.
- **Run token.** `tsb-run-` plus `secrets.token_urlsafe(32)`, new for every attempt, compared with
  `hmac.compare_digest`. It works only on its own listener until it is revoked. It does not
  imitate an Anthropic key. The docs say the key's format affects the fast-mode check and
  `/feedback`; E4 uses neither. That a placeholder key works with `-p` is undocumented, so R1
  must prove it.
- **Container.** `DockerBackend.credential` becomes `Literal["proxy", "api-key"] | None`. `None` is
  for image and disk calls, and `run` refuses it. `oauth` is removed. `api-key` stays for the
  closed pilot only, and no E4 command can select it. With `proxy`, the mounted 0400 file holds the
  run token. `entry.sh` gets `TSB_CREDENTIAL=proxy` and `TSB_PROXY_URL`, unsets the three
  credential variables, requires a non-empty secret file and a URL, and sets `ANTHROPIC_API_KEY`
  (the run token) and `ANTHROPIC_BASE_URL` on the agent command only. An unknown `TSB_CREDENTIAL`
  aborts before the agent starts. Unset keeps only the branch without a credential, which no
  backend command uses; its OAuth branch is removed.
- `ANTHROPIC_BASE_URL` joins `HARNESS_ENV`. Arms still may not set any `ANTHROPIC_*` variable.
- `proxy` sets `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=0` for every arm. Agent code can read and use the
  run token; D3 and D5 limit what it can do.
- **Leak scan.** The scan gets the **real** key, never the run token. Every hit that `bench.leak`
  reports today (the key, an `sk-ant-oat` pattern, or an unreadable path) still quarantines the run
  and stops the campaign. Paths that cannot be read are first made readable (`chmod` as their
  owner, links never followed). A path that still cannot be read is handled like an unscanned run
  (`unscanned`, which retires the key). A second check looks only for the key's own forms. Only its
  hits are **key hits**, and only they retire the key (D6). The order is fixed: full scan, key
  check, `stop`, and only then quarantine, which deletes the files. The run token may appear in
  outputs: it is revoked before they are read, so it is not a leak. Each patch is scanned for the
  key with its run's outputs, before its ledger record. The predictions scan stays as it is today.
  `LocalSwebench.env()` removes all three variables. While `run` grades, the scan also looks for
  the real key, as an extra check. Any hit there (`LeakInPredictions`) means that the harness has
  an error. The command grades nothing, writes no journal record and exits with 8 (the scheduler
  and the CLI handle the exception). The owner revokes the key and ends the campaign (D5). A
  standalone `grade` needs no key, because each patch was scanned before its ledger record. The
  publication check also refuses any `sk-ant-api` pattern. The existing scans and their limits
  stay: fragments, compressed forms and data already sent elsewhere are not covered.

### D3. What the proxy accepts

**Policy file.** `bench/data/proxy_policy.toml` is committed and reviewed. Its `[models]` table
gives the **largest** context window `CTX` that any beta, suffix or option can enable according to
the docs, checked when it is committed, and the maximum output of each model E4 may use. It is
committed first and does not depend on a stage. A section per stage (`screening`, `confirmation`)
gives the exact stage model id. It is the same id for `--model`, the init record and the request
body, and suffixes such as `[1m]` are not allowed. The section also gives the allowed auxiliary
models with their response ids and standard-price locations (D5), and the allowed top-level body
fields, client tool types, content types (below) and `context_management` edit types. Each stage
uses only its **resolved policy**: its own section and the `[models]` entries of its models, in
canonical JSON. Every policy hash in this spec is the hash of that, so adding the confirmation
section never changes screening.

**Probes.** Before any check, `HEAD /api/hello` and `GET /v1/models` (with any query) get a local
404 with or without a token. They count as `probe`, not as refusals, and are never forwarded. These
are the best-effort startup requests that the docs let a gateway reject.

A check that fails is answered locally, and nothing is forwarded. **Every answer given before the
whole body was read, probes included, closes the connection**, so unread bytes are never taken as
another request. Checks run in this order:

1. **Token.** The run token in `x-api-key`, as `Authorization: Bearer`, or in both. Each header may
   appear only once, and each one present must hold the run token. Otherwise 401.
2. **Host.** `Host` must be exactly `host.docker.internal:<port>`. Otherwise 403.
3. **Route.** `POST /v1/messages` and `POST /v1/messages/count_tokens`, with no query or exactly
   `beta=true`. Everything else gets a 404 (batches, files, absolute-form targets, `CONNECT`).
4. **Framing.** One valid `Content-Length` of at most 32 MiB and no `Transfer-Encoding`. Otherwise
   400, 411 or 413, and the connection closes.
5. **Body**, otherwise 400. A JSON object without duplicate keys; only allowed top-level fields and
   an allowed model. For `/v1/messages`, also: `max_tokens` is a positive integer up to the model's
   maximum output; only client tools (no `type`, `custom`, or a type on the list). Server tools are
   never put on the list, typed tool-search tools included, because the API can sample more than
   once for them; `context_management` with no other key than `edits`, and only allowed edits,
   **never compaction**; `speed` and `service_tier` absent or `standard` and
   `standard_only`/`auto`; in `system` and `messages`, only allowed content types (below), and
   every `source` object has the type `base64`, `text` or `content`, at any depth of the content
   (`tool_result` included). Tool definitions and the `input` of tool calls are not content, so
   they are not searched. The **content types** are the `type` values of all objects in the
   content, `source` objects excepted. They have a list because beta headers are not restricted,
   and a block can switch on a feature: with a beta header, `tool_addition` in a system message can
   define any tool, server tools included. `tool_definition` and every type that starts with `mcp_`
   or `compact` are never put on this list. If the client needs inline definitions, D3 must change
   first. `inference_geo`, `mcp_servers`, `container`, `fallbacks`, `thread` and `compaction` may
   never be put on the list of allowed fields. Compaction is excluded because its usage is billed
   outside the top-level counts.

**Parsing.** Before the JSON parser runs, a linear scan that skips strings counts brackets and
commas. It refuses a nesting depth over 64 or more than 1,000,000 of these characters. Only one
body is scanned and parsed at a time, and its parsed form is dropped after the checks. The check
for media and sources uses a loop, not recursion. **Any** error caused by the body,
`RecursionError` and `MemoryError` included, is a 400 refusal and never an internal error.

**Resource limits** of one listener, because agent code can reach it:

| What | Limit |
|---|---|
| Open connections | 32; more are closed at once |
| `/v1/messages` waiting for admission; `count_tokens` in flight | 8; 2 |
| Request bodies held in memory, all together | 128 MiB, reserved from `Content-Length` before reading |
| Request headers | 64 KiB, within 10 s of their first byte |
| An idle keep-alive connection | closed after 600 s |
| Reading a body | 60 s |
| A blocked write to the client | 60 s, then it counts as disconnected (D4) |

Over a limit, a request gets a 503 `overloaded_error` without `x-should-retry`, so the client
retries as usual. It counts as the refusal `limit`. Every other local refusal in this section sets
`x-should-retry: false`. Error bodies have the API's JSON shape: `authentication_error` (401),
`permission_error` (403), `not_found_error` (404), `request_too_large` (413), otherwise
`invalid_request_error`. Connections without the token use the same limits, so they can slow at
most the current run. They cannot use up the scheduler's memory or threads.

The body's bytes are forwarded **unchanged**. Beta headers are recorded and not restricted: the
docs say a gateway must not allowlist them. Features that change the price are stopped by the body
rules, and by the settle rules in D5. Refusals are counted by reason. A **refusal** is only a local
answer from this section while the token is valid. It is not a probe, nor an answer after a
`cap_hit`, `cut_off`, stop, internal error or revocation. This meaning applies in D6, D9 and
`refused_runs`. What refusals mean for the run's status is in D6.

### D4. Forwarding

- The only upstream is `https://api.anthropic.com:443`, with `ssl.create_default_context()` and the
  proxy's own strict HTTP parser. It does not use `http.client`, which accepts some cut-off bodies
  as complete and can reconnect by itself. OpenSSL honours `SSLKEYLOGFILE` itself (a handshake
  writes the key log even when `keylog_filename` is `None`), so the reliable guard is that the proxy
  refuses to start under TLS if `SSLKEYLOGFILE`, `SSL_CERT_FILE`, `SSL_CERT_DIR`, `OPENSSL_CONF` or
  `OPENSSL_MODULES` is set: the first enables key logging, the next two change which certificates
  are trusted, and the last two can load a configuration, provider or engine that alters trust or
  crypto. **Trust boundary:** the host and the scheduler process are trusted (the key is in their
  memory and in `--key-file`); the proxy defends against the agent's container code, which reaches
  it only over loopback HTTP. These environment refusals and reading no environment for the upstream
  are defence-in-depth against misconfiguration and container code, not an isolation boundary
  against same-user host code, which could read the key file or the process memory directly. Only
  the thread that owns a TLS socket may call its methods or close it. Other threads only shut down
  the socket below it, because Python's `SSLSocket.shutdown` turns the encryption off first. The
  proxy ignores proxy variables, follows no redirects and never retries. Claude Code's retries are
  new requests with their own reservations. Only an in-process constructor argument can replace the
  upstream (tests and R1); the CLI and environment cannot.
- **Admission.** At most 4 `/v1/messages` requests are in flight per run. One critical section
  checks that the token is not revoked, the client is still connected, no stop is set, no limit has
  been hit, a slot is free and the reservation fits (D5), and then syncs the reservation. A request
  that must wait repeats **all** of these checks when it wakes. Revocation, a limit and any stop
  wake every waiter, and none of them is forwarded. Revocation also closes every `count_tokens`
  connection at once; these cost nothing and are not drained. After a `cap_hit`, a `cut_off` or any
  `stop`, `count_tokens` gets the same refusal as `/v1/messages`. It never writes a `cap_hit` or
  `cut_off`.
- **Request headers:** all are forwarded, `anthropic-version` and `anthropic-beta` verbatim, except
  hop-by-hop headers (with those named in `Connection`), `Host`, `Content-Length`, `Cookie`,
  `Forwarded`, `X-Forwarded-*`, `x-api-key`, `Authorization` and `Accept-Encoding`. The proxy
  sets `Host`, `Content-Length`, `x-api-key` (the real key) and `Accept-Encoding: identity`, so
  that it can read usage.
- **Response:** the status, the body bytes and all headers are passed on, `retry-after`,
  `x-should-retry` and rate-limit headers included. The exceptions are hop-by-hop headers,
  `Set-Cookie`, `anthropic-organization-id` and `anthropic-workspace-id` (private account data).
  Framing is redone as needed. Server-sent events are sent as soon as each one is **complete** and
  its type has been checked. At the first event that is malformed, too large, or final, the stream
  is frozen: nothing from its start on is sent before the `settle`. The end of the HTTP message is
  held too, so a stream without a final event never looks complete before that. If too many bytes
  are held back, the client's connection is broken, but the proxy keeps reading the response. A
  parser reads a copy and never changes the bytes. It holds back only the **end** of a response
  until its `settle`, and any `stop`, is synced: the whole last event of a stream (`message_stop`
  or `error`), the last byte of any other body, or the headers if the body is empty. Everything
  before that passes at once. So a client that waits for the end never sends its next request
  before this charge and its stops count. If that sync fails, the end is never sent, and the
  connection is aborted.
- **Failures.** Before response headers: a DNS, TLS or connection failure gives a 502 `api_error`,
  and a timeout gives a 504 `timeout_error`. Neither sets `x-should-retry`, so the client's normal
  retries apply. After response headers, the client connection is aborted **without** a final
  chunk, so a broken stream never looks complete. A journal failure or an internal error gives a
  503 `api_error` to this request and every later one, and a `cap_hit` or a `cut_off` a 400
  `invalid_request_error`. These 503 and 400 answers set `x-should-retry: false`. The response that
  caused a stop is still passed on unchanged.
- If the client disconnects, the proxy keeps reading upstream to get the final usage, until the
  drain deadline (D1). Connecting (TCP and TLS together, for all addresses) times out after 30 s,
  and a read after 600 s without data. The name lookup before it has only the time limit of the
  operating system.
- The proxy never logs or stores headers, bodies or exception text. It keeps counts, model ids,
  beta names, usage and costs, reason codes and timings. The server's default request logging and
  tracebacks are turned off.

### D5. Budget

**Commands** (procedurally for the owner only; code cannot check who runs them):

- `budget init --out W --campaign C` adds the campaign. It binds the campaign in `workspace.json`,
  as `run` does today, or must match it. `budget`, `proxy rehearse`, `smoke` and `power` need the
  pinned harness clone from `prepare harness`, like the other real commands (`README`). It may be
  repeated until the campaign's first `authorise`, and then completes an interrupted setup with the
  same budget id.
- `budget authorise --out W --campaign C --scope SCOPE --usd CAP --run-cap-usd R
  --price-confirmed-on DATE --provider-limit-usd L --attest-global-inference
  --attest-no-priority-tier`, with the scope one of `smoke-screening`, `screening`,
  `smoke-confirmation` and `confirmation`. Every option is required and has no default. The last
  three record what the owner checked in the Console. Code cannot verify them, but it refuses `L`
  below the sum of the latest caps of all scopes, this one included. So the provider limit is a
  backstop for wrong accounting, not a normal end. Monthly resets do not change our caps.
- `budget end-campaign --out W --campaign C --reason TEXT` ends the campaign for good (below).
- `budget status`, `budget reconcile` (D9) and `budget clear-stop` (D6).

One scope never funds another, and a scope can be authorised only once its stage is in the policy.
So no smoke needs a model that has not been chosen. `DATE` is the day the owner compared
`PRICE_TABLE` with live pricing. It must be today or at most 7 days before, and it is checked only
when `authorise` runs. The record holds it with the sha256 of the table and of the policy. If
either has changed, every run is refused until a new authorisation. `M` is calculated again at
every `run_open`, never copied. `run --price-confirmed-on` is removed: the confirmation plan takes
the date from the latest confirmation authorisation before it. A new record applies from the **next
run**. To stop spending at once, the owner stops the scheduler.

**When a stage is fixed.** In a smoke scope, a new `authorise` may change `R`, because smokes are
never compared. A stage is fixed by its `stage_fixed` record, for screening at its first `run` and
for confirmation when the plan is recorded. It holds everything the stage depends on:

- the full ledger header, with the harness commit and, for screening, the arms, the ordered keys'
  sha256, the task pool and the preflight's `results`. These must cover the **whole** committed
  pool (`preflight --tasks pool`), because the results cannot change later and `power` sizes from
  them;
- for confirmation, the whole plan in canonical JSON, with its hash;
- `R`, the price date, the stage's policy hash and a copy of the price table entries of its models,
  all from the latest authorisation of this scope.

The order is: all checks (nothing is written), `stage_fixed`, synced under the journal lock, the
ledger file with exactly that header, and for confirmation the plan, copied byte for byte, and its
local anchor. `write_plan` also adds a missing anchor if the plan is already there, exactly once
and only before the first `start`. So a refused start leaves no header behind. After a crash, the
missing steps are repeated from `stage_fixed`, and later authorisations do not change them. From
then on, `authorise` refuses another `R`, smokes of the stage are refused, and the stage is **in
progress** until all its keys are settled. `preflight` is refused from screening's `stage_fixed`
on.

**When a campaign ends.** A campaign ends for good in these cases, because its records cannot be
repaired:

- an `overcharge`, or a reconciliation that also fails with its one correction (D9), in smokes too.
  Neither can be cleared;
- a hit in the predictions scan (D2);
- a run graded as `agent_fail/budget` is wrong because of a harness error (D6);
- the owner ends it for another reason;
- while a stage is in progress, an input of its rehearsal id has changed and cannot be restored
  exactly (D9);
- while a stage is in progress: live prices rise, or the client needs something the policy refuses.
  The ledger pins the harness commit, and with it the policy and price table. If prices fall, the
  campaign goes on with its table. Between stages, the policy, the price table and the harness may
  change (D7).

**An ended campaign.** The `stop` for an `overcharge`, the second `internal` stop for one key id
(D6) and the failed record of a correction (D9) end the campaign **by themselves**. Code cannot see
the other cases, so the owner stops the scheduler and records them with `budget end-campaign`. This
takes the account lock, then the journal lock, needs that no run is open, and writes a
`campaign_end` record with the time and the reason. Nothing can be undone. `run_open` also refuses
an ended campaign. Once a campaign has ended, every command refuses that would go on with it or use
its results: `run` (with `--plan-only`), `smoke`, `authorise`, `reconcile`, `clear-stop`,
`invalidate`, `calibrate`, `preflight`, `freeze`, `proxy rehearse`, `power`, `grade`, `gate` and
`report --publish`. `gate` and `report` (the second with and without `--publish`) check this
**first**, whatever the ledger and reconciliations say. A private `report` is labelled `ended`.
`budget recover`, the `status` commands, `analyse` and `anchors publish` still work. The gate's
statistics and rules do not change; this is a check before them.

The owner could also end or leave a campaign because of its results. Code cannot prevent that, and
the journal cannot tell whether a campaign was finished. So every published report gives the number
of **other** campaigns in this host's journal with a `stage_fixed`, whatever became of them
(`other_campaigns`). The report says that it covers only this host. The owner decides whether to
start a new campaign (new id, workspaces, budget and caps). Its results never include those of an
earlier one. The ended campaign and the reason are also recorded in `MEMORY.md`.

**`R` must be well above normal.** For `stage_fixed`, `R` must be at least 5 times the largest
known charge of any clean smoke of that stage. For confirmation, it must also be at least twice the
largest known charge of any screening run, times the model factor (D7). Estimated charges do not
count here, just as for the run cap, so an outage cannot raise `R`. They do count in the
projection. The check runs **once**, before `stage_fixed`, which is refused if it fails.

**State.** There is **one** journal for this host and all its campaigns:
`<home>/.token-sparen-bench/budget/journal.jsonl`, with `<home>` from the password database (looked
up only for real state). Every real command that uses this state refuses a different `$HOME` or a
set `TOKEN_SPAREN_BENCH_STATE`. The table below says what else each command checks. Directories are
0700 and files 0600, with no links.

- **Created in one step.** The first `budget init` writes the journal with its `host` record (a
  random host id and salt) to a new temporary directory next to `budget/`, syncs both, renames the
  directory to `budget/`, and syncs the parent. A crash before the rename leaves only a temporary
  directory, which is ignored. So if `budget/` exists without a valid journal, the state was
  **lost**: every real command refuses, and nothing creates it again.
- **A campaign** is one `init` record with a random budget id, the campaign id and the sha256 of
  the workspace's real path. After it, `W/budget.json` is written with the host id, budget id and
  campaign id. A campaign id or a workspace can have only one `init` record. `init` can be
  repeated for exactly the same pair. It writes a missing `budget.json` again only if this
  campaign has no `authorise` yet.
- **Check.** The state of a workspace and campaign is one of three:
  - **new:** no `W/budget.json`, no `init` record for this workspace or campaign, and either a
    valid journal or no `budget/` at all;
  - **ready:** `budget.json` and the journal exist and agree (host id, budget id, campaign and
    workspace hash);
  - **broken:** everything else, a lost journal included. An interrupted `init` (its record
    exists, but no `budget.json` and no `authorise`) is also broken until `init` is repeated.

| Commands | new | ready | broken | While a run is open on this host |
|---|---|---|---|---|
| `status`, `budget status`, `analyse` | yes | yes | yes, with a warning | yes |
| `anchors publish` | yes | yes | yes, with a warning | yes |
| `budget init` | yes | only as a repeat that changes nothing | only to finish an interrupted `init` | yes |
| `prepare`, `preflight`, `calibrate`, `freeze`, `proxy rehearse` | yes | yes | no | no |
| `budget authorise` | no | yes | no | yes |
| `budget reconcile`, `budget clear-stop`, `budget end-campaign` | no | yes | no | no |
| `budget recover` | no | yes | only `--lost-workspace`, with a valid journal | only for its own run |
| `run`, `smoke` | no | yes | no | only for their own run, which recovery closes first |
| `run --plan-only`, `power`, `invalidate`, standalone `grade`, `gate` | no | yes | no | no |
| `report`, with or without `--publish` | no | yes | no | no |

  The last column applies to all campaigns on this host. If the journal cannot be read, whether a
  run is open is unknown, and only the first two rows work. Dry runs make the same checks on
  their own journal. An ended campaign adds the refusals above. Only the parent of
  `proxy rehearse` makes these checks.

A workspace cannot be moved: the owner moves it back. A dedicated provider workspace holds exactly
one campaign. If all of `budget/` is lost, only a workspace that still has its `budget.json`
notices it. With a **new** workspace, code cannot tell this from a first setup. `budget init` would
then start a new journal without the earlier spending, retired keys, ended campaigns or
`other_campaigns`. So before the first `init` on a host, the runbook has the owner confirm that
there was never a campaign there, or restore the backup. The provider limit is then the only stop,
and the runbook says to back up the directory.

**Writing.** A record is one JSON line and counts only **with** its newline. The reader always
ignores bytes after the last newline, even if they are valid JSON, and the next append first cuts
off and syncs exactly these bytes. Reader and writer therefore agree, and an accepted record is
never removed. A write loops until every byte is written, then syncs (`F_FULLFSYNC` where it
exists, else `fsync`). A new file also has its directory synced. Only after the sync may a record
take effect or a command report success. After any write or sync error, the process never uses the
journal again (hand-over, D1). A complete line that survives such an error counts after a restart.
A surviving `reserve` can only raise the charge. If `authorise` fails, it says that the result is
unknown and that `budget status` shows it. The same rules apply to `power-history.jsonl`. On
Windows, which only runs dry runs, files use `os.fsync`; directories are not synced, and POSIX
modes are not checked. Everything else is the same.

**Records.** Every id (budget, run, request, stop and reconciliation) is a new `uuid4().hex`,
unique in the whole journal. Amounts are integer micro-USD, rounded up. Every record except `host`
has the budget id of its campaign. Scopes, stages, stops and checkpoints belong to one campaign.
Only one run may be open on the whole host.

| Record | Fields besides time | Rule |
|---|---|---|
| `host` | host id, salt | first record, once |
| `init` | budget id, campaign, workspace path and its hash | once per campaign and per workspace |
| `authorise` | scope, cap, R, price date, table and policy hash, attested values | see above |
| `stage_fixed` | stage, ledger header, R, price date, policy hash, price entries; for confirmation also the plan and its hash | once per stage |
| `smoke_result` | run id, clean or not, reasons, rehearsal id | once, after a smoke's `run_close` |
| `run_open` | run id, scope, key id, attempt, run directory, R, M, rehearsal id, key fingerprint | no other run open, the campaign has not ended, no uncleared stop, no failed reconciliation without a passing correction, and the scope has at least `R + M` left |
| `reserve` | run id, request id, model, amount | the run is open; the request id is new |
| `settle` | run id, request id, amount, `known` or `estimated`, reason, usage | once per reservation, while the run is open |
| `cap_hit` | run id, known total | at most once per run, never after a `cut_off`, before the first refusal is sent |
| `cut_off` | run id, reason (`provider`, `overcharge` or `scope`) | at most once per run, never after a `cap_hit`, before the first request is refused for this reason |
| `run_close` | run id | no open reservations left |
| `stop` / `clear_stop` | stop id, key fingerprint (only for the first two reasons), reason (`key_leak`, `unscanned`, `other_leak`, `internal`, `provider` or `overcharge`), run id / stop id, text | D6; one `stop` per run and reason (recovery reuses it); `clear_stop` never after the campaign has ended (so never for `overcharge`), and only while no run is open |
| `campaign_end` | reason | once per campaign, only while no run is open (or by `--lost-workspace`) |
| `reconcile` | checkpoint, Console total, last run id, result, its own id, correction text and the corrected record's id (or none) | D9 |

The key fingerprint is the first 16 hex digits of sha256(host salt + key). A `stop` with reason
`key_leak` or `unscanned` holds the fingerprint, and this retires the key **in the same record**.
Every campaign in the journal refuses a retired key, cleared or not. Any other order, or an invalid
line, stops everything.

**Limits of a run.** For the run, `known` is the sum of its known charges and `open` the sum of its
open reservations. `spent` is the sum of **all** charges in the scope, known and estimated, this
run's included. A run opens only if `spent + R + M <= cap`. A `/v1/messages` request is admitted
only if all three hold:

1. `known < R`, otherwise `cap_hit`;
2. `known + open + its own reservation <= R + M`, otherwise it waits;
3. `spent + open + its own reservation <= cap`, otherwise it waits. If nothing is in flight, it is a
   `cut_off` with reason `scope`.

`cap` is the scope's cap when the run opened, so a change never affects an open run. The checks run
in this order. The first `cap_hit` or `cut_off` fixes how the run ended for good, whatever settles
later during the drain. From then on, every request of the run is refused. With none in flight,
rule 1 implies rule 2, because no reservation is larger than `M`. A larger one is an internal error
(`stopped_proxy`) and is never forwarded. So:

- The **run cap** depends only on **known** charges, not on the size of a request or on outages, and
  is the same for every arm. Known charges stay at or below `R + M`.
- A response of **unknown** cost uses up the scope cap, not the run's. Its client can recover as it
  does today, and it never ends a run by itself.
- Without unknown charges, `run_open` guarantees rule 3, so the scope cap cannot interrupt a run.
  With them, it can do so only when so little is left that the next reservation does not fit. This
  cut-off is published, and it pauses the stage.

While reservations hold, the scope never costs more than its cap. An open run needs no separate
set-aside, because only one run can be open and every admission checks the cap itself.

**Reservation.** For every `/v1/messages` request:

```
input_bound = min(body bytes + expanded + 20,000, CTX)
              (CTX if the body holds any image or document)
reserve     = input_bound x input price x 2 + max_tokens x output price
```

The factor 2 is the one-hour cache write, the dearest input class. Above a model's long-context
threshold, `input_bound` uses the larger of its two prices, so a larger request never reserves
less. `CTX` bounds the input, and image and PDF tokens do not depend on the encoded size. Below
`CTX`, the formula assumes at most one token per body byte; 20,000 covers the tokens the API adds
itself. Images and documents are found at any depth of the content (as in D3), `tool_result`
included. `expanded` covers `tool_reference` blocks, which the API replaces with whole tool
definitions. The docs do not say whether repeats are billed again, so each one counts as the
largest definition in `tools` (as ASCII JSON; this assumes that the API does not keep the
original spelling of numbers or whitespace). With a typed tool other than `custom`, whose
definition is not in the body, one reference makes `input_bound` `CTX`. `M` is the reserve at `CTX`
and the maximum output, for the dearest model the stage allows. This is conservative but **not a
proven bound**. The only independent stop is a provider-side spending limit on a dedicated
workspace, which the owner sets before the first `authorise` and records there, with the workspace
settings. `count_tokens` is free and needs no reservation.

**Settle.** A response is `known` only if all of these hold:

- **Complete:** a full 2xx JSON body, or a 2xx stream with one `message_start`, at least one
  `message_delta`, one `message_stop` with nothing but `ping` events after it, and no `error`
  event.
- **Usage:** for a stream, start from the usage in `message_start`. Each field that is present and
  not null in a `message_delta` replaces the earlier value, because the counts are cumulative. The
  result needs `input_tokens` and `output_tokens` as integers from 0 to 1,000,000,000, and at least
  one `message_delta` must give a valid `output_tokens`, because `message_start` has only its first
  value. Cache counts must be such integers, or absent or null (then 0).
- **Model:** the response model is in the policy's list of response ids for the requested model.
  The list holds exact ids only. It starts with the requested id; others are added in a reviewed
  commit.
- **Iterations:** if `usage.iterations` is present and not null, it is not empty and every entry
  has the type `message`. Each token
  class sums to its top-level count. The top-level counts are then priced **once**; the entries
  are only a check.
- **Cache split:** if the total or any count of the split is not 0, the 5-minute and 1-hour counts
  are both there and add up to the total, and all others are 0 or null. Otherwise their price is
  unclear.
- **No server tools:** all `server_tool_use` counts are absent, null or 0.
- **Location:** `usage.inference_geo` is absent, null, or in the policy's list of values at the
  standard price. That list starts with `global`.
- **Speed and tier:** `usage.speed` and `usage.service_tier` are each absent, null or `standard`.
  These two and the location are not counts. So they must hold for **every** usage that was read,
  the entries of `iterations` included, and a later value never hides an earlier one.

The price comes from the exact `PRICE_TABLE` entry of the requested model (never from a prefix),
with decimal arithmetic, and the amount is rounded up once. `message_cost_usd` is not used: it
counts invalid values as 0 and uses floats. A test compares the two for valid counts.

 

| What happened | Charge |
|---|---|
| A `known` response | its list price (`known`) |
| A complete non-2xx response | $0 (`known`; an assumption, see D9). A provider spending stop also counts if the response is incomplete, as long as its error can be read in full (for a 402, always). Then the charge is the full reservation |
| The location `us` (documented at 1.1 times the price), the speed `fast` (2 times; both together 2.2 times), whatever else is wrong; this row comes first among the 2xx responses whose body has no encoding (an encoded body cannot be read). It also cannot be seen after a malformed or too large part of the response, which is an accepted limit: the charge is then the full reservation, and the next reconciliation checks it | this factor times the larger of the reservation and, if its usage can be priced, the list price (`estimated`), and stop `overcharge` |
| Anything else: lost connection, timeout, `error` event, incomplete or unknown usage, another model, location, speed or tier, an encoded body, a crash or the drain deadline | the full reservation (`estimated`), without a stop |

An `overcharge` or a provider spending stop is synced as `stop` **before** its `settle`, in the
same critical section as admission. From then on, the run sends no new or waiting requests; those
in flight finish and are settled. The first request refused for this reason is preceded by a synced
`cut_off`, unless the run already had a `cap_hit`. If a charge is above its reservation, the real
amount counts and the campaign ends (`overcharge`). `--max-budget-usd` stays off for E4: it would
end runs in a second, different way.

### D6. Outcomes

A run has two **separate** results: its status, and an optional campaign stop. A stop from the proxy
or the leak scan takes effect whatever the status is, so an OOM or an unsafe output can never hide
it. Both use the in-memory `ProxyReport`, which agent code cannot change.

**Stops.** Every stop is in the journal before `run_close`: proxy stops as soon as they happen
(D5), and leak stops after the scan. If a crash comes first, the run is still open, and recovery
scans it (D1). Smokes follow the same rules. A `cut_off` with reason `scope` is not a stop: the
stage ends with `paused_budget`, and it can go on after a higher cap. Any stop, `auth` included,
takes priority over `paused_budget`. The first stop in this order is the pause reason and gives the
exit code. The exception is `auth`, which follows the status as today and is not durable: the next
run would meet the same invalid key and stop again.

| Condition | Stop | Cleared by |
|---|---|---|
| A key hit (D2), reason `key_leak` | `stopped_leak` | `clear-stop` after the owner revoked the key. The key is retired for good on this host, in every campaign, cleared or not |
| Outputs that could not be scanned (D1, D2), reason `unscanned` | `stopped_leak` | `clear-stop` after the owner revoked the key. The key is retired the same way |
| Any other leak scan hit, reason `other_leak` | `stopped_leak` | `clear-stop` after the owner has looked at the quarantine marker. The key stays valid |
| An internal proxy error, reason `internal` | `stopped_proxy` | `clear-stop`, only if the cause was outside the code (for example a full disk or too little memory). If the fix changes an input of the rehearsal id while a stage is in progress, the campaign ends (D5). A second `internal` stop for the same key id ends the campaign **by itself**, so clearing never allows endless reruns. A journal failure records no stop: the hand-over in D1 applies, also with exit 13 |
| A provider spending stop: a 402; a 429 with `error.details.error_code` `enforced_spend_limit_reached`; or a 400 whose message starts with `You have reached your specified API usage limits` or `You have reached your specified workspace API usage limits` | `stopped_billing` | `clear-stop` after the owner changed the limit or the billing |
| An `overcharge` | `stopped_budget` | never: the campaign ends (D5) |
| Status `infra_fail/auth` | `stopped_auth` | a valid key (not durable) |

`budget clear-stop --out W --campaign C --stop ID --reason TEXT` clears one stop. It is refused
while a run is open, and a stop stays in force until its run ends. Until all are cleared, `run` and
`smoke` refuse to start, after a crash too. `budget status` lists them.

**Status.** `S0` is the status the harness gives today: `classify` in its **unchanged** order
(timeout, then `auth`, `rate` and `api`, then load and liveness, and so on), and then the checks of
`collect_outcome`. Only the rows below change `S0`; the first matching row wins.

| # | Condition | Status | An attempt? |
|---|---|---|---|
| 1 | Any leak scan hit, a backstop kill, unsafe outputs, or failed bookkeeping (no `exit.json` or `state-out`, or a failed patch extraction) | `S0` | as today |
| 2 | An internal proxy error (a journal failure leaves no `end`, D1) | `infra_fail/proxy`, reason `internal` | no |
| 3 | A `cut_off` (`provider`, `overcharge` or `scope`); or a provider spending stop without a `cap_hit`, if `S0` is not graded | `infra_fail/billing`, with that reason | no |
| 4 | A `cap_hit`, and load problems or an arm that is not live | `infra_fail/load` | yes |
| 5 | A `cap_hit` | **`agent_fail/budget`**: final, graded with its patch, even after an OOM or a timeout | – |
| 6 | `S0` is `auth`, `rate` or `api`, and the proxy's **last** non-2xx `/v1/messages` response is not a matching upstream failure (below); or `S0` is `infra_fail/unknown`, and that response is a local refusal | `infra_fail/proxy`, reason `refused` if that response is a local refusal, otherwise `uncorroborated` | yes |
| 7 | `S0` is graded, but no `/v1/messages` request got a 2xx response | `infra_fail/proxy`, reason `no_route` | yes |
| 8 | Anything else | `S0` | as today |

Without a `cap_hit`, load problems and liveness keep their place in `classify`. So a 401 or 429
before a tool first acts stays `auth` or `rate`, and a timeout of an arm that is not live stays
`agent_fail/timeout`, unless row 7 applies. Row 7 is a deliberate change: a run that never reached
the model measured nothing. If a provider or overcharge stop refused no request and `S0` is graded,
the run ended normally, so `S0` stays. This never applies to an internal error. Row 2 always
applies then, even if no request was refused, because the proxy's measurement of this run cannot be
trusted. Agent input cannot cause one (D3), and the `internal` count shows every such attempt.

- **Cut-off runs (row 3).** The harness or the provider ended these runs, not the agent, so they
  are not graded and are not attempts. After an overcharge, they never run again. After `provider`
  or `scope`, they run again only after the owner acted, so each repeat needs an owner action.
  Costlier runs are more likely to be open when money runs out, so this can select by cost. That is
  why confirmation cannot start unless its cap covers the projection (D7), `L` must cover all caps,
  and **every** cut-off attempt is published per arm. The report says that a nonzero count can bias
  the comparison.
- **Why row 5 is graded.** The run cap is a fixed resource limit, set before the stage and equal
  for every arm. Like the timeout, it is enforced from outside, and the agent is not told about it.
  A rule that reran or excluded capped runs would select by cost. Agent code that uses up `R` on
  purpose only fails its own run. 
- **No reopening.** `invalidate` refuses every key, time range and stage that would reopen an
  `agent_fail/budget` run, in screening too. If such a run is wrong because of a harness error, the
  owner ends the campaign (D5).
- **What stays possible.** A budget grade needs a readable stream, finished bookkeeping and a live
  arm: the gate checks model, version and liveness, and later tasks need the state. So rows 1-4
  come first. A capped attempt that also matches one of them, or that crashed before its `end`,
  can be rerun or excluded under the existing rules. Agent code can cause some of these cases,
  for example with a link in `/run-out`, just as it can rewrite `stream.jsonl` (a disclosed limit).
  **Every** capped attempt is counted in one of the published fields below.
- **Row 6 (corroboration).** Matching upstream failures are a 401 or 403 for `auth`, a 429 for
  `rate`, and a 5xx status, a stream `error` event or a transport failure for `api`. Failures
  without an HTTP error status, such as a stream `error` event, count as non-2xx responses here.
  Only `/v1/messages` counts, not `count_tokens`. The proxy orders these failures by when each
  response ended. Only the last one counts, and failures after the revocation, the drain's closed
  connections included, never count. So an earlier upstream failure that the client recovered from
  never supports a later local refusal, and a local refusal alone never leads to `auth`, `rate` or
  `api`. Successful requests in between, for example from a background task, change nothing. With
  requests in parallel, the last failure may not be the one that ended the run. That can give a
  counted `proxy` failure, never a grade. Other local refusals are only counted and reported per
  arm. R1 and smoke must show none for the tools' own traffic. If the client's own requests are
  refused later, the runs end in reason `refused`, so the breaker stops a recurring problem. The
  owner then ends the campaign if the policy is the cause (D5). A single refusal can also come from
  agent code and has no further effect. Agent code can trigger requests of its own or rewrite
  `stream.jsonl`, which is already a disclosed limit.
- **Wrapper arms.** `classify`'s existing `infra_fail/proxy` (Headroom's own proxy refused a
  connection) stays, with reason `wrapper`.
- **Breaker.** `proxy` counts, except for reason `internal`, which already stops the
  campaign. `billing` is exempt and joins `NOT_AN_ATTEMPT`. The reason is stored only as
  `end["proxy"]["proxy_reason"]`. `_infra_count` reads it there: `internal` is not an attempt. Old
  records without it are counted as today.
- **Cost of a capped run.** `proxy.client_cost` is exactly today's `run_cost(m)`: `total_cost_usd`
  plus `overhead_cost_usd`, or null if the run reported no cost. If it is null in a row 5 run,
  `run_cost` is set to the known proxy charges, with `cost_source: "proxy"`. Otherwise `run_cost` is
  `client_cost`, with `cost_source: "client"`. Statistics and report only read `run_cost`. A cost
  from the proxy is a lower bound, because the run was cut off. Capped runs stay in the cost
  comparison, and the report says that they can make an arm look cheaper. Timeouts without a cost
  are treated as today.
- **Exclusions.** The existing rule is unchanged (`bench/stats.py`): one-sided exclusions are
  retried first. Then k = max(0, token-sparen-only exclusions that baseline resolved -
  baseline-only exclusions that token-sparen resolved), and k of the former count as
  token-sparen failures. An `agent_fail/budget` run is never excluded for its status.
- **Proof of route.** The run token works only at our proxy. An arm that calls the API directly
  has no valid credential, and row 7 requires at least one successful request through the proxy.
  This proves that the route was used, not that no other traffic existed.
- **Cost cross-check.** `run_cost` stays the primary cost, as pre-specified. Code may make calls
  that Claude Code does not report, so known proxy charges are compared with `client_cost`. A
  run is not comparable if it has an estimated charge or `client_cost` is null, so a proxy cost is
  never compared with itself. Otherwise it is a mismatch if they differ by more than max($0.01,
  5 % of `client_cost`). The same test applies to graded runs and smokes. It never changes a
  status or an estimate.
- **Published counts** per arm. `capped`, `capped_other`, `cut_off`, `internal`, `no_end` and
  `refused_runs` count **attempts**, which can be in more than one count, including retried and
  invalidated ones:
  - `capped`: ledger ends with `agent_fail/budget`;
  - `capped_other`: attempts with `cap_hit` in the journal but no such `end`;
  - `cut_off`: attempts with `cut_off` in the journal (`provider`, `overcharge` or `scope`), plus
    attempts with a `provider` stop, no `cap_hit` and no graded `end`. In both, ledger and journal
    count. Crashed attempts are included, and each attempt counts once;
  - `internal`: attempts with an internal `stop` in the journal, or with `end["proxy"]["internal"]`
    set to true. This flag is set for every internal proxy error, whichever row gives the status,
    row 1 included. In row 1, the attempt counts as it does today. An internal `stop` without a
    refused request counts here too;
  - `no_end`: attempts with `run_open` in the journal but no ledger `end`. These are crashes and
    hand-overs, whatever else was recorded;
  - `refused_runs`: attempts with at least one refusal (probes do not count). Only the ledger has
    these, so a crash before `end` loses them. The report says that this count can be too low;
  - `compared`, `mismatched` and `not_comparable` count only **final graded** runs: `compared`
    are the comparable ones, and `mismatched` are part of them.

  The journal is not hash-chained or anchored, and the report says so. Except for `refused_runs`,
  the counts of attempts above use the **union** of ledger and journal: an event counts if either
  one has it. `report` refuses because of the journal only if the state is not `ready` (D5) or a
  run is open, and `--publish` also if the campaign has ended, if the stage's own checkpoint
  (`screening` or `confirmation`) has no passing record, or if any failed record has no passing
  correction. It compares each `end` with the journal by key and attempt, and publishes the number
  of `end`s per arm that differ as `journal_mismatches`. A difference is an `end.proxy` without a
  `run_open`, a `run_open` with a null `end.proxy`, or different `cap_hit`, `cut_off` or stops. No
  failure listed in this spec should cause one, so the report calls a nonzero count unexplained. It
  never blocks the report or changes a result.
- Each `end` record gains a `proxy` object: request, probe and refusal counts, models, betas,
  `client_cost`, known and estimated charges, `cap_hit`, `cut_off`, stops, `internal` and
  `proxy_reason`. The record itself gains `cost_source`.

### D7. Quota becomes budget and pace

| Today | With this spec |
|---|---|
| `bench/quota.py` decides before each run; `quota set`; weekly and five-hour limits | removed. The account lock and the constants `ACCOUNT_ENV` and `ACCOUNT_DIRNAME` (unchanged) move to `bench/budget.py`. In the pilot's tests only the import changes. The lock still allows one scheduler per account. A run starts only if the scope has `R + M` left, otherwise `paused_budget` |
| At most four run starts per window, any stage | **confirmation only**, as a pace (below); screening has no pace |
| `anchors.RUN_CAP` comes from the quota policy | the literal `4`, with the same checks: at most 4 graded runs per publication, the time floor (`anchor_too_fast`) and the five-hour gap. A confirmation block still has at most 4 runs (already checked) |
| A rate failure waits for quota readings | no attempt counted. With `--wait`, sleep 15 minutes and retry; otherwise `paused_rate`. The third rate failure in a row in one invocation, over all keys, also pauses. Any other status resets the count. A restart is an owner action and starts at zero; spending stays within the caps |
| `calibrate` projects weekly use | it only stores the disk values and `screening_last_end`, which `power` still checks and also uses as an input. `power` calculates all costs (below) |
| `power`: over 6 weeks of quota is `underpowered` | over 6 weeks of **planned** runs at the confirmation pace, or too expensive for the cap, is `underpowered`. One test decides this everywhere (the core plan, each optional arm and `stage_fixed`): the plan fits if `projection + R + M <= cap`, also if they are equal. Retries do not count for the pace, because only graded runs do. The report says that time spent on retries comes on top. Optional arms join only if pace, cost and disk still fit. The sizing statistics do not change. A plan that is too expensive for the cap **cannot be recorded**: the owner raises the cap and runs `power` again, or stops. A plan that is `underpowered` for another reason can still run, as today |
| Exit codes 3 (weekly) and 4 (five-hour) | 3 `paused_budget`, 4 `paused_pace` or `paused_rate`, 12 `stopped_budget`, 13 `stopped_proxy`, 14 `stopped_billing`; the others stay. A refused start because of an uncleared stop is a usage refusal (2) |

Stream rate-limit events stay in the metrics and no longer decide anything. Old ledgers with
`quota` records stay readable. No real E4 campaign exists, so nothing is migrated.

**Pace.** The gate accepts at most `4 x (ceil((t - t_plan) / 5 h) + 1)` graded runs in a
publication received at `t`. A faster campaign would be refused after it was paid for. Before a
confirmation block with new runs starts, with `t0` the time of the ledger's first `start`:

```
graded runs so far + unfinished runs of this block <= 4 x (floor((now - t0) / 5 h) + 1)
```

Before the first `start`, the right side is 4. The plan is published before the first start, so
`t0` is after the plan's commit. This limit never exceeds the gate's, even if the plan's server
receipt is almost five hours later than `t0`. Everything comes from the ledger, so a restart
changes nothing. With `--wait` the scheduler sleeps until the block fits, and the anchor
heartbeats go on. Otherwise it stops with `paused_pace`. Once a block has started, all of it
runs, retries included. The pace allows 134.4 runs a week: 160 runs take about 8 days and 564
about 29. `power` prints this time. Going faster would mean changing the gate's time floor, which
only the owner can decide.

**Models and policy.** The screening model is exact: `run --stage screening --model` must equal the
policy's id, and the `sonnet` alias is no longer passed to a real run. **Everything for
confirmation except the size is settled before `power`:** freeze the release candidate, look up
Claude Code's default model at the pinned version, run record mode, commit the stage's policy, pass
check mode, smoke and reconcile. This covers **every** arm that `power` may pick: baseline,
token-sparen, `ts-style` and each screened competitor. `best_competitor` first picks the competitor
from the screening results alone, with today's rule. If that arm has no clean smoke, **no**
competitor is added, never the next best, and the report names the arm and the reason. Selection
then goes on with `ts-style`, which also needs a clean smoke. An arm that does not fit the cost,
pace or disk still ends the selection, as today. `power --model` is required and must equal the
policy's model, and `run --model` must match the plan. If the default model, the policy or the
price table changes before the plan is recorded, these steps and `power` are repeated. After that,
the plan stays as it is.

**Projection.** It uses the **journal** of the `screening` scope, so it includes crashed attempts,
retries and estimated charges. For each arm:

```
charge per task = all screening charges of the arm / number of tasks in the header's key set
projection      = charge per task x model factor x 1.5 x planned confirmation tasks
```

Summed over the arms, retries are already included, so there is no separate retry rate. `calibrate`
loses its usage and `--retry-rate` options, and no cost value can be entered by hand. Disk inputs
stay. The model factor is the largest list-price ratio: the confirmation model's price in the
current table, divided by the screening model's price in screening's `stage_fixed`. For each token
class, the dearest rate of the confirmation model (base or long) is divided by the cheapest rate
above 0 of the screening model (base or long). Rates of 0 mean that there is no such tier and are
left out. The factor is the largest of these ratios and at least 1. The 1.5 allows for a different
number of tokens per run. `stage_fixed` is refused if this test fails for the plan. The pilot's
figures are never an input.

**Fixing the plan.** The first `power` calculates the task count from the screening data and the
fixed pool. Cap, disk, pace, `R`, model, policy and prices only decide the verdict and the optional
arms. So one rule is enough. Before the plan is recorded, `power` may run again after any change,
but:

1. The owner authorises the confirmation cap **before** `power` first shows a size.
2. The screening is fixed at its first `run` (`stage_fixed`, D5), and its ledger header holds the
   arms and the sha256 of the ordered keys. `keys.json` must match that hash, and it is only
   written again from the same keys. A later `run` with other arms or tasks is refused before it
   writes anything, so optional arms must be chosen before the first run. `power` needs a
   **complete** screening. Every key in the header's set must be **settled**: final, or unrunnable
   with no further retry round that the scheduler would grant (none, if no other arm of that task
   and seed is final). Each final run has a definite grade or is `ungradable`, after
   `MAX_GRADE_ATTEMPTS` failures on the same patch (a single failure is not enough). No run is
   open. The first `power` then fixes the hashes of the screening ledger and grades, of the
   preflight's `results` in canonical JSON (without `attempts`) and of the task pool. It must also
   equal the values in `stage_fixed`. The first `power` also **stores its sizing**: the ordered
   task list, the size, the simulation result, the best competitor and whether `ts-style`
   qualifies. Later results copy this and never calculate it again. So changed sizing code cannot
   change the size or the order of the arms. If one has changed, `power` is refused. From then on,
   `invalidate` refuses the screening stage. `run` and `grade` accept it only if nothing would be
   added: every key is settled as defined above, and nothing is left to grade. They then succeed as
   today, so the dry run can be repeated and resumed. After the harness was replaced between
   stages, the ledger still refuses a screening `run`, as today. So `invalidate` always needs the
   harness commit of the stage's ledger, not only the rules above. It can therefore never reopen a
   key that could not run again, and no later step needs a screening `run`. Otherwise they refuse
   before writing anything.
3. A rerun never picks an optional arm that the last result did not have. More money or disk space
   can therefore complete the core comparison but never widen it.

The inputs are the hashes in 2 and the values of cap, `R`, `M`, model, policy hash, price table
hash, each arm's charge per screening task, clean-smoke arms and disk. The projected total is a
result, not an input. The disk values are those of `calibration.json` without its time, and dates
are left out. `power` with the same inputs as the last result writes `power.json` again from that
result and adds nothing. Recording the plan is refused if the current inputs are not exactly those
of the last result.

Each new result is first appended to `power-history.jsonl` and synced, and `power.json` is then
written from the last history record. After a crash between the two, the next command writes
`power.json` again. The plan includes the history's sha256, and `e4.json` the number of `power`
results and cap increases. `cap_increases` counts the `confirmation` authorisations after the first
`power` whose cap is higher than every earlier one, up to the report. Once the plan is recorded,
tasks, arms, seeds, model and `R` are fixed. A later cap increase only lets the plan finish.

### D8. Effects on the measurement

All arms share one route, so the comparison between them stays paired. Absolute costs describe
**API-key use through a custom base URL**, which can differ from a direct connection or a
subscription:

- According to the docs, background tasks use the main model unless
  `ANTHROPIC_DEFAULT_HAIKU_MODEL` is set, fine-grained tool streaming is off, and a few
  diagnostics and defaults apply only to direct connections. Tool search is on by default
  behind a gateway from version 2.1.304; before that it was off. The pilot's toolchain pins
  2.1.332. The docs also say that Claude Code can retry without it after a 400 or 422.
- The prompt-cache TTL may differ from a subscription's. Usage records show the TTL actually used.
- We add no variables to bring back direct-connection defaults. An arm's own documented defaults
  stay (Headroom manages `ENABLE_TOOL_SEARCH` itself). R1 records each arm's models, betas, tool
  types and tool-search state: whether requests hold a tool with `defer_loading` or a tool-search
  tool. If an arm has tools that could be deferred, such as MCP tools, this state must match its
  documented default, which the stage's policy section holds per arm. Check mode of this one arm
  checks that. Baseline and token-sparen must also have the same models, betas and tool-search
  state. Their result files hold these values, but neither file fails because of the other.
  Instead, every `smoke` and `run` compares the two current files for the stage. It refuses if one
  is missing, failed or has an old id, or if the values differ. So the comparison always uses the
  latest results. Differences in other arms are accepted as their defaults, and the report names
  them.
- **WebSearch is off for every arm.** `RunRequest.disallowed_tools` is empty by default, so the
  pilot's command stays byte-identical. The scheduler, smoke and rehearsal set it to `WebSearch`,
  which adds `--disallowedTools WebSearch`. One search request can sample several times over its
  results, so it has no useful cost limit. This also removes one way to look up the upstream fix.
  WebFetch stays. Its domain check calls `api.anthropic.com` directly, without our key.
- Agents still have general network access. With `host.docker.internal` they can reach other
  services on the host's loopback, which Docker Desktop already allowed before this spec. The
  owner is asked to stop unneeded local services during a campaign.

**Headroom.** At our pinned commit (`ce0460cf…`, v0.45.0),
`headroom/cli/wrap.py::_detect_inbound_anthropic_upstream` keeps an `ANTHROPIC_BASE_URL` that does
not point to Headroom itself. `headroom wrap claude` passes it to its own proxy as the
upstream. The route becomes Claude Code → Headroom → our proxy → API. This comes from reading the
source and has not been run. R1 must show that the run token and streaming work through it. If they
do not, the arm is `infeasible`, recorded in `MEMORY.md` and dropped before screening (M5's rule).
It is never sent around the proxy.

### D9. Rehearsal and paid smoke

**Rehearsal id.** One per stage and arm: the sha256 over the names and contents of

- `bench/proxy.py`, `proxy_policy.py`, `proxy_meter.py`, `budget.py`, `budget_log.py`,
  `backends.py`, `leak.py`, `streamjson.py` (with the price table), `classify.py`, `liveness.py`,
  the values of `RunSettings` (`bench/scheduler.py`), `arms.py`, `arms.toml`, `patch.py`,
  `prompt.md`, `container/entry.sh`, and the stage's resolved policy (D3);
- the code, the fake API script and the checks of the rehearsal (`bench/rehearse.py` and its
  fixtures);
- the toolchain with its `pins.json` (Claude Code version and arm pins), the arm's template, the
  stage, and the stage's frozen plugin hash.

Files are sorted by their POSIX path, relative to their own root, and each root has its own label.
The hash covers, for each entry, its path, its type, whether the owner can execute it, and its
content or link target. Other modes, owners and times are left out. No file is skipped: the
toolchain and template are mounted read-only, so runs add none. The task image's id and the Docker
Desktop version are left out on purpose: each task has its own image, and neither an update nor a
new pull may block a started stage. So `power` can calculate ids without Docker. Each result file
records both, and the owner is asked not to update during a campaign.

Repeating an unchanged R1 gives the same id, so it allows no more smoke attempts. Any change to
these inputs, also to the fake script or a check, gives a new id: R1 must pass again, and smoke is
paid again within its cap. Each stage is rehearsed with its own frozen plugin and model. The id is
checked before each new run of the stage. A completed stage starts none, so later changes, such as
the confirmation policy, do not affect it. If an input changes while the stage is in progress,
`run` refuses until it is restored exactly (the same id). If that is impossible, the campaign ends
(D5).

**Images and disk.** `rehearse` and `smoke` need the task's image from `prepare images` (the
backend never pulls it) and the same 30 GB of free disk as `run`. Otherwise they refuse before they
write anything.

**R1, offline** (no key, no cost): `python -m bench proxy rehearse --out W --stage S [--arm A]
[--record --model ID]`. Without `--arm` it runs every arm of the stage, one after another. It uses
the task `django__django-9296`, the campaign `rehearsal`, and a **new** temporary budget state,
account lock and journal for each arm in each invocation (`W/rehearsal/state/<random>/`), deleted
at the end. States left by a crash are never used again. Before each arm, the parent removes
leftover containers of the campaign `rehearsal` and confirms that none is left; otherwise it
refuses. Only the two children of check 6 share one. So an earlier failure, stop, retired key or
used-up cap never affects a later rehearsal. The rehearsal code writes the `host`, `init` and
`authorise` records itself, and a `budget.json` **in the state directory**, not in `W`. Recovery
gets its identity as an argument: the path of `budget.json`, the workspace and the state directory.
Real commands always pass the real ones, and only the rehearsal code can pass others. There, the
workspace in `init` and `budget.json` is `W`. `authorise` has the scope `rehearsal`, `R = M`, a cap
of `20 x M`, the hash of the policy that applies, today's date and fixed test attestations. In
check mode, that policy is the stage's resolved policy. In record mode, it is `[models]` and the id
of `--model`, and the rehearsal id is the fixed text `record`. `M` covers every model in the policy
that applies. The fake key is random for each state. The parent creates it, keeps it in memory, and
gives it to every child through a pipe on stdin, never as an argument, environment variable or
file. So both children of check 6 have the same key. This scope is valid only there, and real
commands refuse it. Rehearsals never read or write the real budget state, except for the parent's
check (D5), and take no key file. A rehearsal run has the key id
`rehearsal/<stage>/<arm>/0/django__django-9296`. Its `n` is counted the same way in its own
journal, and its directory is `W/rehearsal/runs/<random>/a<n>`, with the `<random>` of its state.
So every invocation and the second child of check 6 get a new one. These directories are kept,
because their streams are needed for the probe calibration. The **parent** process holds the real
account lock, so no paid command can run at the same time, and writes the results. It starts each
runner as a **child** process. A runner does recovery and then one `DockerBackend.run`. It uses no
stage, ledger, scheduler, grading, preflight, smoke, reconciliation or existing rehearsal result,
so it needs none of their checks. The host check and the checks of `run_open` apply as in real use.
The child holds the account lock in its temporary state, then `W/bench.lock` (which the parent does
not hold), then the journal lock. Only this internal code path can redirect the state, and it
accepts only the fake upstream. For check 6, the parent kills the first child with SIGKILL during
its run. It starts a second child, which does only the recovery, and records what it finds. The
real backend, `entry.sh` and proxy run against a scripted fake Messages API on the host.

1. **Record mode** (`--record`) needs no stage section in the policy. The stage model comes from
   `--model`, and `CTX`, maximum output and `M` from `[models]`. A model that is not in `[models]`
   is refused and written down, so it can be added in a reviewed commit. Apart from that, record
   mode accepts any top-level field, tool type, content type and context edit (but never compaction
   edits), except the fields that D3 can never allow. The fake upstream costs nothing, so unknown
   typed tools and typed tool-search tools are accepted too, and the client behaves normally. Each
   typed tool is written down, and the reviewer looks it up in the docs. If the client needs a
   server tool, it cannot be put on the list: D3 and D5 must change first. It writes them to
   `W/rehearsal/observed-<stage>-<arm>.json` and never counts as a pass. It also writes down the
   largest `expanded` (D5) of each arm. A reviewed commit copies the needed values into the policy.
   Before check mode, a reviewer must also go through the content types that a fake API cannot show
   (for example `thinking`, `redacted_thinking`, `image`, `document` and `tool_reference`), and add
   each one that the client can send and that is safe. Safe means that it cannot add a tool that is
   not in `tools`, and that the reservation covers its cost.
2. **Check mode** (without `--record`) enforces the policy. It writes
   `W/rehearsal/<stage>/<arm>.json` with the rehearsal id and the result of every check. A new
   result replaces only the same stage's and arm's file. `smoke` and `run` need a passing file
   with the current id for each arm they run.

Check mode must show, for each arm:

1. Claude Code starts with the scrub off, and its init record gives `ANTHROPIC_API_KEY` as
   `apiKeySource`;
2. the container reaches a `127.0.0.1` listener through `host.docker.internal`;
3. streamed text, a tool call with its result, and an error with `retry-after` all work, and
   events arrive before the fake upstream has finished its response;
4. no refusals (probes do not count), WebSearch is not offered to the model, and the tool-search
   rules of D8 hold;
5. a planted fake real key is in no container surface (environment, `/proc`, mounts,
   `docker inspect`) and in no output, but the fake upstream does receive it;
6. after the first runner is killed with SIGKILL, the container's requests fail, and the next start
   removes the container and closes the open run with its reservations charged in full.

R1 also provides real streams for calibrating the competitors' probes, which remains separate work.

**Paid smoke.** `python -m bench smoke --out W --campaign C --stage S --arm A --key-file F` makes
one ungraded run of `django__django-9296` with the stage's model, frozen plugin and `RunSettings`
(effort, turns and timeout), charged to the scope `smoke-S`. Its key id is
`C/smoke-S/A/0/django__django-9296`. `n` is 1 plus the number of earlier `run_open` records with
this key id, over all rehearsal ids. It is also the backend's `attempt`, so directories and
container names never repeat. The run directory is `W/smoke/runs/<stage>/<arm>/a<n>`, `state_in` is
empty, and the result goes to `W/smoke/<stage>/<arm>-<rehearsal id>-<n>.json`. It has no ledger and
never feeds screening, `power`, the gate or a report, except that its charge sets the minimum for
`R` (D5). The baseline goes first. The other arms need `--owner-approved-baseline` and the owner's
approval in chat.

**Attempts.** `smoke` exits with 0 if clean and 1 if not. Pauses, stops and hand-overs use the
codes of `run`, and refusals 2. Each (stage, arm, rehearsal id) gets at most three, counted from
`run_open` in the journal, crashes included. The second and third need `--owner-approved-retry`,
the owner's approval in chat, and no clean smoke for that id, whatever made the earlier one
unclean. A stop must first be cleared. After three unclean attempts, only a reviewed change that
fixes the cause (and so changes the id) allows more. If there is no such fix, a competitor is
`infeasible` (M5's rule); for baseline or token-sparen, E4 stops and the owner decides. This is not
a way to choose results, because smoke results are never evidence.

The journal's `smoke_result` decides whether a smoke is clean. The JSON file is only a readable
copy. A smoke without this record, for example after a crash, is not clean. A smoke is **clean** if
its status is `ok` or `agent_fail` other than `budget` or `timeout`, the arm is live, the model and
Claude Code version are the planned ones, and there are no refusals, no stop and no estimated
charges. For baseline and token-sparen, its cost must also be comparable and not a mismatch (D6).
For competitors, that is only reported: side calls that Claude Code does not report are part of how
such an arm works, and M5's rule removes only arms that cannot run. `run` needs a clean smoke with
the current rehearsal id for every arm of its stage.

**Reconciliation.** `budget reconcile --out W --campaign C --checkpoint NAME --console-usd X
[--correction TEXT]` records the owner's Console total for the dedicated workspace since its
creation, over all scopes. The owner reads it at least one hour after the last run and enters it
only when two readings 30 minutes apart agree. It passes if `known - tolerance <= X <= known +
estimated + tolerance`, with a tolerance of max($0.01, 1 % of the known total). Known and estimated
charges are checked apart, so estimates cannot hide an undercharge. It is refused while a run is
open (`budget recover` closes one), and it covers every run closed before it. Each checkpoint needs
one passing record that covers its last run. Later runs in the **next** phase do not cancel it:

| Checkpoint | Checked before | Must cover |
|---|---|---|
| `baseline-smoke-S`: baseline smoke of stage S | the first smoke of another arm in S | the latest baseline smoke |
| `smokes-S`: smokes of stage S | the first `run` of S (confirmation: `power` and recording the plan) | all smokes of S |
| `screening` | `power` | the last screening run |
| `confirmation` | `gate --github-repo` | the last confirmation run |

A further smoke in a phase must be covered again before its checkpoint. Resuming a stage needs no
new record. `--checkpoint NAME` takes exactly the names in the table, with `S` as `screening` or
`confirmation`. These names are also stored. A record that covers the same last run for the same
checkpoint can be corrected **once**, only if it failed, with `--correction TEXT`. Other repeats
for this run are refused. After a failed record, every run, smoke and `power`, and every
`reconcile` except its correction, is refused, under any checkpoint name. The waiting times are the
owner's duty and are not enforced. If the correction fails too, its failed record ends the campaign
by itself (D5), so a crash cannot lose this. A checkpoint without a passing record blocks the next
step. All records are kept.

Smoke cannot prove every assumption. If no request failed, "failed requests are free" stays
unproven, and text-only requests say nothing about images. The later reconciliations check these
in real use. Until then, the provider-side limit is the backstop.

### D10. Dry run

`FakeBackend` returns a `ProxyReport` built from the fake stream: one successful request, its
`run_cost` as the known charge, and no refusals. New scenarios simulate a `cap_hit` and a
`cut_off`. The dry run uses `budget.py` with a journal in its workspace and creates its own setup
and authorisations with fixed synthetic caps. That code path accepts only dry-run workspaces, and
real commands refuse its journals. Its reconciliations are simulated from the journal's known
total. It uses a synthetic policy (`bench/fixtures/fake/proxy_policy.toml`: the dry model, with a
small `CTX` and maximum output, for both stages), and a fixed fake key fingerprint and rehearsal id.
The dry run skips the host, key file, provider limit, rehearsal and smoke checks, and the minimum
for `R`. Every dry-run arm counts as having a clean smoke. The flag `ws.dry_run` alone decides
this, and unit tests cover every skipped check for real workspaces. All other checks run as in real
use. A resumed or repeated dry run adds no run, grade, authorisation, `power` result or plan. The
virtual clock drives the pace. D6's status rules run in shared code, so both backends use the same
ones.

## Documents and schema to change with the code

- Design spec: C3, §10.4 (credential, scrub, WebSearch, budget, pace, quota as a metric) and §10.5
  (`underpowered` on cost or pace, capped runs).
- M5 plan: a pointer to this spec. Its history is not rewritten.
- `docs/reports/m5-method.md`, `docs/release/benchmark-runbook.md` (key, workspace settings,
  provider limit, authorisation, reconciliation, pace, revocation),
  `docs/user/benchmarks-methodology.md`, `bench/README.md`, `.claude/agents/bench-runner.md`,
  `.claude/skills/run-evals/SKILL.md`, `CHANGELOG.md`. `MEMORY.md` has the delegation, the
  decisions and the replaced OAuth answer since revision 11.
- `.github/workflows/ci.yml`: the dry-run job now checks that the runner's real
  `~/.token-sparen-bench` (home from the password database) does not exist after the dry run.
  The old check with `TOKEN_SPAREN_BENCH_STATE` is removed, because it would always pass.
- `INFRA_SUBSTATUSES` in `bench/classify.py` gains `billing`. There is no list of
  `agent_fail` sub-statuses; the module's table gains a row for `agent_fail/budget`.
- `e4.schema.json`, additive, so `schema_version` stays 1. The schema keeps these fields optional
  so that older documents stay valid; `bench report` always writes them, and `--publish` refuses
  a report without them:
  - `arms[].proxy`: `capped`, `capped_other`, `cut_off`, `compared`,
        `mismatched`, `not_comparable`, `internal`, `no_end`, `refused_runs`, `journal_mismatches`
    (integers, at least 0);
  - `budget`: `power_results` and `cap_increases` (integers, at least 0; null for screening), and
    `other_campaigns` (an integer, at least 0, counted from this host's journal);
    - the separate definition `exclusion_cause` does not change: `billing` is never an attempt, so
      it is never a cause;

  - the disclosure code `api_proxy`: scrub off, API-key billing through a base URL, WebSearch off,
    and the limits of capped and cut-off runs. If a document has it, `validate_e4` requires
    `budget` and, for every arm, `arms[].proxy`.
  - The text of `headroom_proxy` now says that Headroom handles the run token, and the anchor text
    says "four graded runs".

## Acceptance tests

Tests use fake keys and local fake upstreams, with no network. X15 also needs Docker.

| # | Failure | Test |
|---|---|---|
| X1 | The real key reaches a container, child process, file, log or error | every captured surface of a run is scanned, failures included; only the fake upstream sees the key |
| X2 | A run token works for another run, after its run, or with a conflicting credential | each case gets 401 and forwards nothing; a request queued at revocation is never reserved or forwarded |
| X3 | The proxy reaches anything else | routes, queries, methods, absolute-form targets, `CONNECT`, `Host`, redirects, proxy variables; no CLI or environment option changes the upstream |
| X4 | Request smuggling, or agent code that overloads the scheduler | duplicate or bad lengths, `Transfer-Encoding`, duplicate JSON keys; nesting and character limits at their edges, with bodies just under 32 MiB, in parallel, and every parser error gives a 400; every limit in D3 with and without the token, slow headers and bodies, and a client that stops reading; every early answer closes the connection, with a second request hidden in the unread body; `count_tokens` connections close at revocation; probes get a 404 with or without the token |
| X5 | Forwarding changes or delays the exchange | request bytes and betas are identical; the first event arrives while the upstream is still held open, and only the end of a response waits for its `settle` and `stop` (with an empty body, an `error` event and `message_stop`); with a slow sync, a client that waits for the end never gets its next request past a limit or stop; if that sync fails, the end is never sent; error bodies and retry headers pass; the removed headers are absent; each failure in D4 gives its defined response; a broken stream never ends cleanly |
| X6 | A request costs more than its reservation allows for | one test per refused field, edit, source and tool; unknown fields and models; tools without a `type`; nested media reserves `CTX`, and nested `url` and `file` sources are refused; long-context prices; output limits; every `CTX` covers the largest documented window; an overcharge |
| X7 | A request is forwarded before its reservation is durable | the fake upstream sees the synced record; a failed sync or a lock timeout at each record forwards nothing and takes the hand-over, also with an OOM, unsafe output or a key leak: no `end`, no quarantine, and recovery finds the leak and retires the key. A crash at each step around the quarantine, and a failed quarantine, never leave a closed run with leaked contents |
| X8 | A crash or a lost file resets spending | a kill after every record type and at **every byte** of an append, with valid JSON that lacks only its newline (an accepted record is never removed); short writes; failed file and directory syncs; a corrupt earlier line; two first `budget init` commands at once, and taking the journal lock before any setup (neither makes the state look lost); the first `budget init` interrupted at every step, and a repeated `init`; after any `authorise`, a lost journal inside an existing `budget/` refuses with every workspace; a lost `budget/` refuses with every workspace that still has its `budget.json` (a new workspace cannot notice this, as disclosed); one campaign's records never affect another, but a retired key and an open run affect all; each command before any setup, every cell of the command table in D5; recovery from another campaign or workspace, also with `--without-key`, changes nothing; `--lost-workspace` ends the campaign, retires the key and frees the host, also with a crash at any step, and refuses if the workspace is `ready`; another workspace with the same campaign; changed `$HOME` or state override; a second scheduler |
| X9 | The run cap depends on request size, the scope costs more than its cap, or an unknown cost ends a run | small and largest requests are refused at the same known charge; requests in parallel wait, and with none in flight rules 1 and 2 always fit; known charges stay within `R + M`; three and more unknown responses of any size, then a recovery, leave the status as it is today; unknown costs up to exactly the cap, then one request too many (`cut_off` `scope`, `paused_budget`, and a higher cap continues); without unknown charges the scope cap never interrupts a run; neither `cap_hit` nor `cut_off` follows the other, also with late settlements; a reservation above `M` is never forwarded; `run_open` at exactly `R + M` left; a lowered cap applies to the next run, also between the scheduler's check and `run_open` (no `end`); the minimum for `R` is checked once, and estimated charges never raise it; later smokes are refused, and a changed `R` is refused, also in a race with `stage_fixed`; `L` below the sum of caps is refused; the four scopes stay separate |
| X10 | Usage is charged wrongly | each rule for `known` and each row of the settle table (merged and repeated deltas, a missing `message_stop`, response ids, iterations that do not add up, cache splits, each location value), including a client disconnect, the drain deadline and a late result after `run_close` |
| X11 | A status or stop is wrong or hidden | without proxy events, every case of today's `classify` and `collect_outcome` tests gives the same status, above all `auth` and `rate` before a tool acts and the timeout of an arm that is not live; every row with every stop, precedence included; a stop blocks new and waiting requests at once, with the defined response, and stays in force until the run ends; `clear-stop` is refused while a run is open; each stop with and without a refused request, with graded and other statuses, before and after `cap_hit`; an overcharge can never be cleared; an ended campaign is refused by every command listed in D5, above all `gate` and `report --publish`, even if the last response caused the overcharge, every run is graded and all reconciliations passed; `end-campaign` is refused while a scheduler holds the account lock or a run is open, `run_open` refuses an ended campaign, and neither can be undone; an internal error without a refused request still gives row 2; the second `internal` stop for one key id ends the campaign; failures during the drain never change row 6; a crash after a `key_leak` stop can be recovered with the key it retired; a run with several stops gives no mismatch; `other_campaigns` counts every other campaign with a `stage_fixed`; `count_tokens` after each limit and stop; recovery never adds a second stop for the same run and reason; recovered upstream failures before a local refusal, in parallel too, and `count_tokens` failures never corroborate; the startup order, with a wrong daemon, Docker down and a container that cannot be removed (nothing is written); another key refuses and changes nothing; `recover --without-key` retires the run's key, also with a crash at any step; unreadable outputs are made readable or retire the key; any hit in the predictions scan exits with 8, grades nothing and writes no journal record;  a retired key is refused in another campaign; key check and `stop` before quarantine; removal that cannot be confirmed (failed, timed out, `inspect` fails) takes the hand-over; a journal failure during a run answers with a 503, kills the container and returns promptly; each failure between `run_open` and classification has the defined `end`, report and attempt count; the timeout of each lock; a crash at each step from container end to `end`, with the same and another key; recovery comes before every refusal, after the last and the third smoke too; only key hits retire a key; the three provider spending responses; recovered and terminal auth errors; local 400, 401 and 403 responses never give `auth`, `rate` or `api`; attempt and breaker counts for each `proxy_reason`; every durable stop survives a crash before `end` and needs exactly its own way to clear; a leaked key is refused for good |
| X12 | A run is rerun because of its cost, or a capped attempt is not counted | a row 5 run is final, graded, cannot be invalidated in any stage, and stays in the cost comparison, also after an OOM or timeout; each `cut_off` with reason `provider`, `overcharge` or `scope` is counted once in that field, also with a crash before `end`; internal errors (with row 1 too) and attempts without an `end` have their own counts; `cap_hit` with each of rows 1-4, or with a crash before `end`, is counted in `capped_other` even if a later attempt is graded; each count includes invalidated attempts; counts use the union of ledger and journal; every kind of difference is counted in `journal_mismatches` and does not block `report`, and only a missing or invalid journal does; a failed or refused `run_open` leaves no `end` and no attempt; `wall_s` leaves out the proxy's shutdown; `cost_source`, and `client_cost` with side calls; the existing exclusion rule is unchanged |
| X13 | The gate refuses an honest campaign | a paced confirmation on the virtual clock passes the **unchanged** gate and `check_published` with receipts, at the start, over window edges, with a late plan receipt, after restarts and with retries; the same campaign without the pace fails with `anchor_too_fast`; a block of 5 is refused |
| X14 | Money or a model changes the plan | boundaries of pace and cost (`projection + R + M` equal to the cap, and one micro-USD more), the same for the core plan, each optional arm and `stage_fixed`; `power` reruns after each kind of change and combination (R, M, cap, price, policy, model, disk): the same size, no added optional arms, and none if the inputs are identical or only `calibrate`'s time changed; a screening without a preflight of the whole pool is refused; `invalidate` after a harness replacement is refused; a crash between the plan and its anchor gives exactly one anchor; a plan that the cap does not cover cannot be recorded; an incomplete or ungraded screening is refused, while one with a task that failed in every arm is complete; a resume with fewer, more or other arms, or a changed `keys.json`, is refused before and after `power`; a repeated `preflight` is refused after `power`; a crash or refusal before `stage_fixed` leaves no ledger; changed screening data, preflight or pool, and after the first `power` a screening `invalidate`, or a screening `run` or `grade` that would add anything, are refused, while repeats that add nothing succeed; `power`, `invalidate`, `grade`, `calibrate` and `run --plan-only` in parallel with each other or a run, or with a run open; a plan with outdated inputs is refused; a crash between the two `power` files, and one between `stage_fixed` and the ledger with a new authorisation in between, gives the same plan; crashed and repeated attempts count in the projection; the winning competitor without a clean smoke adds no other competitor but still allows `ts-style`; a single grading failure is not settled, and an `ungradable` run is; both sides of the model factor after a price change, also one before the first screening run, with all combinations of long-context tiers; changed sizing code never changes a later result; changes between `stage_fixed` and the first `run_open` count as during the stage; the confirmation policy does not change the screening's id; no cost value can be entered by hand; no added arms; history and plan hashes; wrong or changed models; a changed price table |
| X15 | The real client or an arm does not work through the proxy | R1 for every arm and stage (local, not in CI), with the parent and child locks; a failed or killed rehearsal, with each stop, used-up cap or leftover container, never affects the next one; repeated rehearsals always get a new, empty run directory; record mode without a stage section has a full set of records; real commands refuse the scope `rehearsal`; `smoke` and `run` refuse if the result of baseline or token-sparen is missing, failed, old or different, also after only one was repeated; record mode accepts unknown typed tools and typed tool-search tools, check mode refuses them, and changed `RunSettings` change the id; record mode works without a stage section, refuses models that are not in `[models]`, and never counts as a pass; each input changes the id, and an old id makes `smoke` and `run` refuse; after `R` is fixed, a restored input works again |
| X16 | Smoke funds or feeds E4, or an unclean one counts | a separate scope per stage; the attempt limit after each kind of unclean smoke, repeated R1 and crashes; each condition for a clean smoke; each reconciliation checkpoint, later smokes and resumed stages; a `reconcile` while a scheduler waits is refused, and `run_open` also refuses after a failure; `--publish` without a passing checkpoint is refused; one correction only, and only after a failure; after a failure, nothing else goes on, under another checkpoint either; a missing or edited smoke file does not change whether it is clean; the failed record of a correction ends the campaign without another record; known and estimated charges apart; no path into ledgers, `power`, the gate or reports |
| X17 | The dry run or published data breaks | the dry run and the budget tests pass on Linux, macOS and Windows (CI), and the real state directory is not created; its authorisations cannot reach real state; old `e4.json` documents stay valid; new ones need the new fields; a repeated dry run adds nothing; every check that only a dry run skips is enforced for real workspaces |
| X19 | The replaced quota behaviour is wrong | the 15-minute wait, the pause after the third rate failure over several keys, the reset and a restart; every new exit code; old ledgers with `quota` records |
| X18 | The change breaks the pilot or other callers | `tests/bench/test_pilot.py` passes with only its import of the moved constants changed; the pilot's command and container environment stay byte-identical, and its `api-key` tests in other files pass unchanged; the `read_token` test passes unchanged; image and disk calls work without a credential; no E4 command can select `api-key`; grading, preflight and every run block each other on `W/bench.lock`, and `preflight` with the real `LocalSwebench` never waits for itself. E4's own P8 tests change on purpose: the OAuth cases become proxy cases, and `tests/bench/fixtures/e4_snapshot.json` is recaptured once, with only the changes named here |

## Order of work

1. Twelve cold reviews of this spec and self-reviews (done; see Status). The design decisions are
   delegated; no approval below for money, keys or signatures is.
2. One short plan for each part, in this order: budget journal, proxy, backend and `entry.sh`,
   outcomes, scheduler and pace, projection, rehearsal and smoke, report and docs. Each plan quotes
   the rules it builds and defines its interfaces. It is reviewed cold until there are no blockers.
   Only then is the part built, test-first and without a key, followed by the full checks, a drift
   check and a code review. If a plan finds an error in this spec, the spec is corrected first.
   Real E4 commands stay blocked, as today, until all parts are done. A last cold review then
   compares the whole implementation with this spec, before step 5.
3. Commit the policy's `[models]`. Run `prepare harness` and `prepare dataset`, build `grade-venv`,
   and then run `preflight --tasks pool`. Build and pin the competitor toolchain and templates, run
   `prepare images`, and freeze the screening plugin (M5 Tasks 13 and 14; no API key is needed, but
   the owner signs the tag). Then record mode, the policy commit, `prepare harness --replace`, and
   check mode for every screening arm. Every later commit to the harness also needs `--replace`.
   This takes the account lock and is refused while a run is open or a stage is in progress.
4. Calibrate the competitors' probes and `TOOL_MARKERS` in a separate change, then repeat check
   mode where an id changed.
5. Owner: a new key in a dedicated workspace, its settings and provider-side limit, a live price
   check, then `budget init` (nothing before this step needs it) and the `smoke-screening` cap.
   Then the baseline smoke, reconciliation, the other arms and another reconciliation.
6. Owner: the `screening` cap. Then screening and its reconciliation.
7. Owner: the signed tag of the release candidate. Freeze it. Replace the harness, run record mode,
   commit the confirmation policy, replace the harness again, and pass check mode for every arm
   that `power` may pick (no cost). Owner: the `smoke-confirmation` cap. Smoke and reconcile these
   arms.
8. Owner: the `confirmation` cap, with an `R` that the smokes and screening allow. Then `power`, the
   plan and confirmation at its pace. If an input changes before the plan is recorded, repeat what
   depends on it (D7). Reconcile again before the gate.
9. After the campaign, the owner revokes the key and deletes its file.

## Assumptions to check

| Assumption | Checked by | If false |
|---|---|---|
| `host.docker.internal` reaches a host listener on `127.0.0.1` | R1.2 | stop and revise D1; never bind to `0.0.0.0` |
| A placeholder key works with `-p` and a custom base URL | R1.1 | try `ANTHROPIC_AUTH_TOKEN` in a revised spec |
| Headroom passes on the run token and streams | R1.3 | the arm is infeasible |
| Clients always send `Content-Length` | R1.4 | revise D3; add strict chunked parsing with tests |
| The offline script triggers all fields the real client needs | smoke (no refusals) | extend the script and policy, then repeat R1 and smoke |
| Claude Code does not need a server tool, typed tool-search tools included | R1 record mode | revise D3 and D5 to bound several samplings |
| Claude Code does not need compaction by the API | R1.4, smoke | revise D3 and D5 to price every iteration |
| Response ids and location values match the policy (the docs name only `global` and `us`) | smoke (no estimated charges) | add the exact value in a reviewed commit, then repeat R1 and smoke |
| Failed requests are free; reservations are high enough | every reconciliation; overcharge stops | the campaign ends; revise D5 before a new one |

API facts used here come from the official docs, read on 2026-11-30: error types and spending-limit
responses (API errors, Rate limits), billed iterations (Compaction at a token threshold),
cumulative stream usage and its end (Streaming), and cache, context, location and search prices
(Pricing, Data residency). The Claude Code docs give the tool-search default (MCP) and the startup
requests (LLM gateway protocol); they do not say whether the `HEAD` probe sends a credential. They
must be checked again when the policy is committed.

## Review log

- **Review 1** (revision 1: 8 blockers, 14 majors, 9 minors). All were accepted except one
  suggestion in finding 12:
  - **Blockers.** 1: confirmation keeps the gate's pace, and the gate does not change (D7). 2:
    separate dry-run and rehearsal journals, and a fake `ProxyReport` (D9, D10). 3: record and
    check modes, a policy file, and probes that are not refusals (D3, D9). 4: exact models for each
    stage, tied to `power`, the plan and `run`, and a rehearsal per stage (D7, D9). 5: each run
    sets aside its whole `R`, so the scope cap never interrupts a run; output limits; the run cap
    is graded and never rerun (D5, D6). 6: a synced `cap_hit`, and counts of capped attempts (D5,
    D6). 7: status and stop are separate (D6). 8: torn lines are cut off as in the ledger; nothing
    takes effect before its record is synced (D5).
  - **Majors.** 9 and 22: upstream errors must be corroborated. 10: `billing`. 11: `proxy_reason`.
    12: allowed body fields, no compaction, checked iterations and workspace settings. Betas are
    **not** restricted: the gateway docs forbid it, and the body and settle rules cover the price.
    13: media reserves `W`; WebSearch is off. 14: one critical section for admission, and a hard
    drain deadline. 15: defined failure responses. 16: registry, journal and workspace identity.
    17: rules for reruns and a fixed plan. 18: rehearsal id, attempt limit and a definition of
    clean. 19: reconciliation with limits. 20: exact schema changes. 21: record table; `ack` is
    removed.
  - **Minors.** 23 import boundary (D1); 24 interfaces (D1, D2); 25 host check; 26 rate counter; 27
    lock order; 28 rehearsal command and files; 29 formulas; 30 one price date, tied to the table;
    31 the exact exclusion rule.
- **Review 2** (revision 2: 4 blockers, 13 majors, 7 minors). All were accepted. Two points were
  checked in the docs. For 6, only `us` has a higher price, and `not_available` is not documented,
  so other values are charged as estimates without a stop. For 17, tool search is on behind a
  gateway from 2.1.304; R1 now checks it.
  - **Blockers.** 1: one smoke scope per stage; the confirmation policy and its rehearsal come
    before `power` (D5, D7). 2: up to three approved smoke attempts, whatever the cause (D9). 3: the
    journal has its own writer and reader with exact rules; the ledger's are not reused (D5). 4:
    row 6 now also covers an OOM. The cases where a capped attempt cannot be graded are named, and
    each one is counted in public; the anti-goal and X12 say the same (D6).
  - **Majors.** 5: exact rules for known usage. 7: probes come first. 8: the full list of inputs
    for the id. 9: a parent and a child process with separate locks. 10: resource limits. 11: the
    cap depends on actual charges, a run sets aside `R + M`, and `R` has a minimum based on
    measured charges. 12: `budget init` can be repeated safely. 13: reconciliation checkpoints,
    one campaign per workspace, and corrections. 14: durable stops and how each is cleared. 15:
    allowed `power` reruns, crash recovery, no manual cost values, and charges from the journal.
    16: decision 7.
  - **Minors.** 18 no such constant; 19 no code is moved; 20 `cost_source` and `client_cost`; 21
    `plan_fixed`; 22 planned runs only; 23 tools and nested content; 24 recorded attestations.
- **Review 3** (revision 3: 2 blockers, 11 majors, 8 minors). All were accepted:
  - **Blockers.** 1: `classify` keeps its order, and the table lists only the overrides (D6). 2: one
    rule for `power` reruns, because its inputs other than the screening data never change the
    task count. The confirmation smokes come before `power`, and the plan needs current inputs
    (D7).
  - **Majors.** 3: what a started stage fixes, and when a campaign ends. 4: `[models]` is committed
    first, and record mode takes `--model`. 5: only key hits retire the key. 6: proxy stops are
    written before `settle` and block at once; scan and stop come before `run_close`. 7: recovery
    comes first, also as `budget recover`. 8: `M` is calculated at each run, and authorisations
    include the policy hash. 9: separate limits for known and estimated charges, fixed at the
    first `cap_hit`. 10: capped runs cannot be reopened in any stage. 11: one definition of
    `client_cost`. 12: `plan_fixed` holds the whole plan. 13: rules and tests for Windows dry runs.
  - **Minors.** 14 definitions of the counts; 15 checks against the journal and the disclosure; 16
    where the reason is stored; 17 hashing method; 18 no times in the inputs; 19 lock timeout; 20
    decision 8; 21 the CI check.
- **Review 4** (revision 4: 2 blockers, 5 majors, 6 minors). All were accepted:
  - **Blockers.** 1: `run_open` comes after the backend's own checks, and the report accepts exactly
    the differences that a failure can cause. 2: a run cut off by an overcharge has a defined
    response and status, is never graded, and is published.
  - **Majors.** 3: only the last failed response can corroborate a status. 4: the limit for unknown
    costs counts responses, not money, and an unclear cache split is an unknown cost; a run
    now sets aside `R + 3M`. 5: `power` needs a complete, graded screening and then locks it. 6: a
    full startup order; recovery writes nothing until no container is left. 7: the constants
    move, and the pilot's tests change one import.
  - **Minors.** 8 timeout of each lock; 9 stop reasons and scan order; 10 early answers close the
    connection; 11 the cost check for smokes; 12 no clearing during a run; 13 `wall_s`.
- **Review 5** (revision 5: 2 blockers, 9 majors, 5 minors), and a self-review at the same time. All
  were accepted, mostly by removing rules:
  - **Blockers.** 1: the limit for unknown costs is gone. They use up the scope cap and never end a
    run by themselves; a run opens with `R + M` left (D5). 2: after `power`, only commands that
    would change screening are refused (D7).
  - **Majors.** 3: what the dry run skips and simulates (D10). 4 and 5: a run that does not open
    has no `end`. 6: one `bench.lock`. 7: the account lock for all commands that write. 8: one rule
    for cut-off runs, all published, and `L` covers all caps. 9: an overcharge or a confirmed
    failed reconciliation ends the campaign. 10: the minimum for `R` is checked once, and later
    smokes are refused. 11: the exact tests that may change; the pilot's command does not.
  - **Minors.** 12 smoke numbers and paths; 13 `power` calculates costs; 14 `cap_increases`; 15 one
    stop per run and reason; 16 the owner's limits on Max use for development are separate.
  - **Self-review.** The pace never exceeds the gate's limit but can equal it; decisions 5-9 are
    recorded as delegated, not as the owner's own choices.
- **Review 6** (revision 6: 4 blockers, 6 majors, 5 minors). All were accepted:
  - **Blockers.** 1 and 3: after a journal failure the process acts as if it had crashed and writes
    nothing more for the run, so recovery still finds a leak. The report publishes differences
    and never refuses because of them (D1, D6). 2: every failure after `run_open` has a defined
    result (D1). 4: the screening's arms and keys are fixed in its ledger header (D7).
  - **Majors.** 1: a definition of settled. 2: one correction, then a durable stop. 3: if the
    container's removal cannot be confirmed, the run is left to recovery. 4: the ledger file is
    created after `plan_fixed`. 5: the image is no longer in the id; a changed input must be
    restored, or the campaign ends. 6: only the preflight's results are hashed, and it is refused
    after `power`.
  - **Minors.** 1 order of the settle rows; 2 retry headers and bodies; 3 idle connections; 4
    `workspace.json` and the pinned harness; 5 `CTX`, `S0` and `SCOPE` as separate names.
- **Review 7** (revision 7: 2 blockers, 6 majors, 6 minors). All were accepted:
  - **Blockers.** 1: each stage hashes only its resolved policy, and the freeze ends with the stage.
    2: a bug in today's code, reproduced and fixed with a test: `preflight` waited for its own
    `bench.lock`.
  - **Majors.** 3: quarantine ends before `run_close`, in recovery too. 4: unscanned outputs
    retire the key. 5: started means in progress, and each side of the model factor has its
    table. 6: the competitor is picked before its smoke is checked. 7: a cost mismatch only blocks
    baseline and token-sparen. 8: only `ungradable` counts as settled.
  - **Minors.** 9 registry lock and file names; 10 when the harness is replaced; 11 checkpoint
    names; 12 `refused_runs` is incomplete; 13 credential headers; 14 stops before `paused_budget`.
- **Review 8** (revision 8: 1 blocker, 9 majors, 10 minors). All were accepted:
  - **Blocker.** 1: which commands work before `budget init`, and how a missing setup differs from a
    lost file (D5).
  - **Majors.** 2 and 7: one `stage_fixed` record for both stages; a stage is in progress from
    there and keeps its own prices. 3: counts for internal errors and attempts without an `end`.
    4: a wrong key only refuses. 5: preflight is fixed with screening. 6: the first `power` stores
    its sizing. 8: how a hand-over during a run stops the container. 9: the largest window that
    any option enables. 10: limits for parsing.
  - **Minors.** 11 fields of the record; 12 leaks in predictions; 13 unreadable outputs; 14 keys are
    retired for the whole host; 15 `smoke_result`; 16 a failed reconciliation blocks everything
    else; 17 locks of the other commands; 18 long-context tiers; 19 X19; 20 schema nesting.
- **Review 9** (revision 9: 1 blocker, 7 majors, 7 minors). All were accepted:
  - **Blocker 1, majors 2 and 3:** one journal for the whole host replaces the registry, the
    journals per campaign and their locks. It is created in one step, and a lost journal is never
    created again. A `stop` retires the key in the same record.
  - **Other majors.** 4: `invalidate` needs the ledger's harness commit. 5: the plan's anchor is a
    step that can be recovered. 6: screening needs a preflight of the whole pool. 7: a flag for
    every internal error, whichever row applies. 8: a plan that the cap does not cover cannot
    start.
  - **Minors.** 9 `cut_off` has no internal reason; 10 typed tools in record mode; 11 `RunSettings`;
    12 one exact model id without suffixes; 13 a leak in predictions ends the campaign; 14
    `screening_last_end`; 15 when the date is checked.
- **Review 10** (revision 10: 1 blocker, 7 majors, 4 minors). All were accepted. The fixes have had
  a self-review. Another cold review waits for the owner's `/usage` reading, because the reviews
  also count towards the owner's limits on Max use:
  - **Blocker.** 1: a campaign's end is durable, and `gate`, `report --publish` and every command
    that would go on refuse it. `end-campaign` records the cases that code cannot see, and
    `abandoned_campaigns` comes from the journal (D5).
  - **Majors.** 2: the journal lock is outside `budget/`. 3: recovery only for the same campaign and
    workspace. 4: harness, dataset and grading venv before preflight. 5: the minimum for `R` uses
    only known charges. 6: the end of a response waits for its `settle` and `stop`. 7: exact
    records and results for leaks in predictions. 8: one table of commands and states.
  - **Minors.** 9 `count_tokens` after limits and stops; 10 attempt numbers and rehearsal runs; 11
    `freeze`; 12 `MEMORY.md`.
  - **Self-review.** A lost workspace with an open run would have blocked the host for good:
    `--lost-workspace` ends that campaign.
- **Review 11** (revision 11: 5 blockers, 3 majors, 1 minor). All were accepted, mostly by removing
  rules:
  - **Blockers.** 1: row 2 always applies to an internal error. 2 and 5: `end-campaign` needs that
    no run is open and holds the account lock. `campaign_end` no longer has a run count, and
    recovery only adds missing records. 3: a new temporary budget for each rehearsed arm, with
    defined records and checks. 4: `other_campaigns` replaces `abandoned_campaigns`.
  - **Majors.** 6: the failed record of a correction ends the campaign. 7: no special records for
    the predictions scan; a hit is a harness error. 8: one cost test.
  - **Minor.** 9: what the proxy holds back in every kind of response.
  - **Self-review.** New run directories for each rehearsal, and leftover rehearsal containers are
    removed first.
- **Review 12** (revision 12: 1 blocker, 4 majors, 11 minors). All were accepted:
  - **Blocker.** 1: the spec promised more than its rules. A lost `budget/` cannot be noticed with a
    new workspace. This is now disclosed, and X8 and the runbook say the same (D5).
  - **Majors.** 2: recovery gets its identity as an argument, and the rehearsal children get the
    fake key through a pipe. 3: `reconcile` needs the account lock, and `run_open` checks it too.
    4: internal errors that a code fix solves end the campaign, and so does a second one for the
    same key. 5: every use compares the two results.
  - **Minors.** 6 locks and host check; 7 retired keys in recovery; 8 a list of stops; 9 what a
    refusal is; 10 failures during the drain; 11 the 503; 12 lock exceptions; 13 real commands; 14
    checks before publication; 15 images, disk, exit codes and tags; 16 ids.
  - **Process.** The full reviews kept finding problems in the latest fixes, and the spec has over
    1,200 lines. From here on, each part's plan is reviewed cold. This keeps the rule that no code
    is written before a cold review without blockers, but for each part instead of the whole spec.
    The drafter decided this under the owner's delegation, not the owner.
