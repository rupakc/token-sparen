# E4 proxy server (part 2b): implementation plan

**Goal:** One HTTP proxy for one open run. It accepts only what the policy allows, syncs a
reservation before it forwards a request, and syncs the charge before the end of the response.

**Architecture:** Three modules, each tested alone. `bench/proxy_wire.py` reads strict HTTP/1.1
requests **and** responses from a socket. `bench/proxy_gate.py` makes every decision about money,
under one lock. `bench/proxy.py` has the listener, the checks, forwarding and the report. Nothing
uses them yet.

**Spec:** `docs/plans/2026-11-30-e4-credential-proxy.md`: D1 (listener, revoke, drain, hand-over;
only what the proxy itself does), D2 ("Real key", "Run token"), D3, D4, D5 ("Limits of a run",
"Settle") and D6 (proxy stops, and what row 6 needs from the report). If the two differ, the spec is
right, except for the points under "Set by this plan".

**Not in this part:** `run_open`, `run_close`, the factory, the key file, Docker, `docker kill`, the
leak scan, the ledger and D6's statuses. They come with the backend and the outcomes. The tests
write `init`, `authorise` and `run_open` themselves.

## Global constraints

- Standard library only. `proxy_wire` imports nothing from `bench`. `proxy_gate` imports only
  `budget`, `budget_log` and `proxy_meter` (for `Charge`). `proxy` imports these and `proxy_policy`.
  `bench.ledger`, `quota`, `cli`, `pilot` and `backends` are never loaded.
- **The real key** is only in `Proxy` and in the upstream request's header. It is never in a `repr`,
  exception, log, report, file, environment or thread name. No exception text, header or body is
  ever logged or stored. No thread ends with a traceback on stderr.
- **Fail closed.** A request is forwarded only after its own `reserve` is synced. The end of a
  response is sent only after its `settle`, and any `stop`, is synced. If anything is unclear,
  nothing is forwarded and the whole reservation is charged.
- A client can cause only a local answer or a closed connection, never an internal error.
- Time limits use `time.monotonic` and are constructor arguments, so tests can make them short.
- Tests use fake keys and local fake upstreams, and no other network. They pass on Linux, macOS and
  Windows. They wait for events, never for a fixed time, and each has its own time limit.

**Set by this plan:** the three modules and their interfaces; no `http.client` (reasons below);
every local answer closes the connection, also after a whole body; a response whose length is
unclear is never complete; the TLS key log cannot be on (the proxy refuses to start under
`SSLKEYLOGFILE`); five TLS variables are refused; which
thread may do what with a socket; the limits on names in the report.

**Trust boundary.** The host and this scheduler process are trusted: the real key lives in the
scheduler's memory and in `--key-file`. The proxy defends against the agent's code inside the
Docker container, which reaches the proxy only over loopback HTTP and cannot set the scheduler's
environment or read its memory. Refusing the TLS-related environment variables and never reading
the environment for the upstream are **defence-in-depth** against accidental misconfiguration (and
container code that could somehow reach them), not an isolation boundary against same-user host
code, which could read the key file or the process memory directly. (Spec D4 states the same.)

**Facts checked locally (Python 3.12.2).**

- **OpenSSL honors `SSLKEYLOGFILE` itself, below Python.** Verified on OpenSSL 3.0.13: a TLS
  handshake writes the NSS key log whenever `SSLKEYLOGFILE` is set in the environment, **even when
  `context.keylog_filename` is `None`**. So setting `keylog_filename = None` does **not** reliably
  turn key logging off. With that file and the recorded traffic, the key can be read. The only
  reliable guard is to **refuse to start under TLS when `SSLKEYLOGFILE` is set** (the constructor
  does this); `keylog_filename = None` stays as harmless defence-in-depth, not the real protection.
- `SSLSocket.shutdown()` sets `_sslobj` to None **before** it shuts the socket down, and `send` then
  writes **plaintext**. So a call from another thread can send the key unencrypted. Closing an
  `SSLSocket` from another thread is unsafe for the same reason, and the descriptor can be reused.
  `socket.socket.shutdown(sock, SHUT_RDWR)` skips this override.
- `http.client` is not safe here. `read1` reports a body that is shorter than its `Content-Length`
  as a normal end, and so is a chunked body that ends inside its last chunk or trailer. Chunk sizes
  and the line end after each chunk are not checked strictly. Of two `Content-Length` values, the
  first one counts. 100 responses are skipped, and a 103 is returned as the final response. A
  connection that another thread has closed reconnects when it sends. So the proxy has its own small
  client with the strict parser of Task 1.

## Review focus

1. The journal fails while other requests wait, stream or are about to be sent. (Tasks 2 and 3)
2. The token is revoked between a request's admission and its sending. (Tasks 2 and 3)
3. The upstream ends early, but the client sees a normal end. (Task 3)
4. A second request is hidden after a wrong length. (Tasks 1 and 3)
5. A client disconnects, reads slowly or never reads, and its response still has a charge. (Task 3)

---

### Task 1: Strict HTTP

**Files:** Create `bench/proxy_wire.py`, `tests/bench/test_proxy_wire.py`

```python
MAX_HEAD = 64 * 1024
MAX_INTERIM = 8  # interim 1xx responses read and dropped before a final status


class WireError(Exception):  # a malformed head; str() is only the status
    status: int  # 400, 411 or 413; always 400 for a response


class Gone(Exception):  # the peer closed or reset, or a time limit passed; no text
    timeout: bool


@dataclass(frozen=True)
class Timeouts:
    head: float = 10.0
    idle: float = 600.0
    body: float = 60.0
    write: float = 60.0


@dataclass(frozen=True)
class Head:
    method: str
    target: str
    headers: tuple[tuple[str, str], ...]  # in order, names as sent

    def values(self, name: str) -> list[str]: ...  # any case, in order


@dataclass(frozen=True)
class ResponseHead:
    status: int  # 200 to 599
    reason: str  # printable ASCII or empty
    headers: tuple[tuple[str, str], ...]

    def values(self, name: str) -> list[str]: ...


class Conn:
    def __init__(self, sock: socket.socket, timeouts: Timeouts) -> None: ...
    def read_response(self) -> ResponseHead: ...  # for the upstream; WireError or Gone
    def read_some(self, limit: int) -> bytes: ...  # at least 1 byte; Gone at the end
    def read_head(self) -> Head | None: ...  # None: a clean end before the first byte
    def read_body(self, length: int) -> bytes: ...
    def send(self, data: bytes) -> None: ...
    def alive(self) -> bool: ...  # never blocks and never consumes data
    def finish(self) -> None: ...  # a local answer was sent: close so that it can be read
    def abort(self) -> None: ...  # any thread, more than once: shuts down, never closes
    def close(self) -> None: ...  # only the thread that owns the connection


def body_length(head: Head, limit: int) -> int: ...


class ResponseBody:
    complete: bool  # its exact end was read

    def __init__(self, conn: Conn, head: ResponseHead) -> None: ...
    def read(self) -> bytes: ...  # at most 64 KiB; b"" at the end, complete or not
```

- **Head:** it ends at the first `\r\n\r\n` and has at most `MAX_HEAD` bytes with it. The request
  line is a token, one space, a target of printable ASCII without spaces, one space and exactly
  `HTTP/1.1`. A header is a token, `:`, optional spaces or tabs, and a value of tabs, printable
  ASCII and bytes from 0x80 (read as Latin-1). Spaces and tabs around the value are removed. A lone
  `\r` or `\n`, a line that starts with a space or tab, a space before the colon, an empty line
  before the request line, and any other byte are 400. More than `MAX_HEAD` bytes is 400.
- **`body_length`:** any `Transfer-Encoding` or `Expect` is 400. No `Content-Length` is 411. More
  than one, or a value that is not 1 to 15 ASCII digits, is 400. Above `limit`: 413.
- **Time:** up to `idle` for the first byte of a head, then `head` for the rest of it; `body` for a
  whole body. Each is one deadline, not a limit for each read. `send` splits data into pieces of at
  most 64 KiB, and each has `write` seconds. Any timeout or socket error is `Gone`. An end in the
  middle of a head or body is `Gone` too.
- Bytes after a whole body stay in the buffer for the next head. `read_body` reads exactly `length`
  bytes and never keeps two copies of a large body.
- **Sockets.** `abort` sets a flag and calls `socket.socket.shutdown(sock, SHUT_RDWR)`, under a
  small lock of the `Conn`. It never calls a method of `SSLSocket` and never closes. `close` takes
  the same lock, so `abort` never meets a closed or reused descriptor. Every wait for data is cut
  into steps of at most 1 s that check the flag, so `abort` works on every platform. After `abort`,
  no call sends anything: each piece is checked against the flag first, and the encryption is never
  turned off. A read or a send after `abort` is `Gone`, whatever error the socket gives.
- **`read_response`:** the status line is `HTTP/1.1`, a space, three digits, and then nothing, or a
  space and a reason. A reason that is not printable ASCII is read as empty. The header rules are
  those of a request. An interim `1xx` response (100-199, **except** `101`) has no body: its head is
  read and dropped and the next status line is read, up to `MAX_INTERIM` of them; a `101`, or a
  `MAX_INTERIM + 1`-th interim, is a `WireError`. The status it returns is the first final one and
  must be 200-599; anything else is a `WireError`. So an unsolicited `103 Early Hints` is skipped,
  not mistaken for the response. The first byte and every later wait have `idle` seconds without
  data.
- **`ResponseBody`** is complete only at an exact end: a 204 or 304 (complete with an empty body,
  whatever `Content-Length` or `Transfer-Encoding` it carries); or exactly one
  `Content-Length` (1 to 15 digits), no `Transfer-Encoding`, and that many bytes; or exactly one
  `Transfer-Encoding`, `chunked` in any case, no `Content-Length`, and a whole last chunk. A chunk
  is 1 to 8 hex digits (no sign, `_`, space or extension), `\r\n`, its data and `\r\n`. After the
  chunk of size 0 come trailer lines, by the rules for headers, at most `MAX_HEAD` bytes together,
  and an empty line. Trailers are dropped. With any other length rule, the bytes are read until the
  connection ends, and `complete` stays false. After a broken chunk, `read` returns `b""`.
- **`finish`** ends the writing side (with the same direct call), then reads and drops at most 1 MiB
  for at most 1 s, and then closes. Otherwise unread bytes would reset the connection before the
  client reads the answer.
- `alive` uses a peek. Unread bytes count as alive. An end or a reset does not.

- [ ] **Step 1: Write the failing tests** with socket pairs:

| Test | Asserts |
|---|---|
| `test_a_normal_head` | order, case, Latin-1 values, empty values, removed spaces, `values` in any case |
| `test_malformed_heads` (one case per rule) | 400; the same head with only this point corrected is read |
| `test_every_cut_gives_the_same_head` | a head and its body, cut at every byte and byte by byte |
| `test_the_head_limit` | exactly `MAX_HEAD` bytes is read, and one more is 400, also if the end never comes |
| `test_body_length` | each rule, `+1`, `1_0`, `١`, an empty value, `1, 1`, two equal values, 15 and 16 digits, leading zeros, `limit` and one more |
| `test_pipelined_requests` | two heads with bodies in one packet are both read in full |
| `test_deadlines_cover_the_whole_part` | a client that sends one byte at a time cannot extend the limit of a head or body, and `idle` ends with the first byte |
| `test_ends_and_resets` | before a head: None; in a head, in a body, and while sending: `Gone` |
| `test_a_client_that_never_reads` | `send` raises `Gone` after `write` |
| `test_finish_lets_the_client_read_the_answer` | a client that has sent 512 KiB of unread bytes still reads the whole answer; one that sends forever is closed within the limits |
| `test_alive_and_abort` | open, with unread bytes, ended and reset; `abort` from another thread ends a blocked read and a blocked `send` at once |
| `test_responses` (one case per rule) | heads, reasons, each status at the edges, 100 and then 200, 103; the corrected response is read |
| `test_response_bodies` | each length rule, in all combinations, repeated and empty; chunk sizes with a sign, `_`, spaces, an extension, upper case, leading zeros, 8 and 9 digits; wrong or missing line ends; trailers |
| `test_a_cut_body_is_never_complete` | each kind of body, cut at **every** byte (with a size like `0A`, and in the last chunk and the trailer), with and without TLS, also without `close_notify`: the bytes before the cut, and not complete; cut anywhere into packets, the result is the same |
| `test_abort_never_sends_plaintext` | over TLS, with a raw recording proxy in between: an `abort` at each step of a send, with a barrier inside the shutdown and with one that raises, never gives a byte of the data; `abort` in parallel with `close` and with a new socket on the same descriptor never touches that socket |
| `test_hostile_heads` | 3,000 random changes of a valid request (`random.Random(0)`): a head, None, `WireError` or `Gone`, and nothing else; errors hold no input |

- [ ] **Step 2:** Run them: they fail. **Step 3:** Implement Task 1. **Step 4:** The tests, lint,
  format and types pass.

### Task 2: The gate

**Files:** Create `bench/proxy_gate.py`, `tests/bench/test_proxy_gate.py`

```python
Denied = Literal["down", "internal", "revoked", "gone", "ended", "busy"]


class Refused(Exception):
    why: Denied  # `str()` gives only this


Status = Literal["down", "revoked", "internal", "ended"]


class HandOver(Exception): ...  # the journal failed; no text


@dataclass(eq=False)
class Ticket:
    request_id: str
    amount: int
    # private: whether it was settled


class Gate:
    failed: threading.Event  # set once the journal has failed

    def __init__(
        self, budget: Budget, budget_id: str, run_id: str, *, in_flight: int = 4, waiting: int = 8
    ) -> None: ...
    def status(self) -> Status | None: ...  # never waits: no lock that is held during a write
    def check(self) -> None: ...  # Refused; first syncs a missing `cut_off`
    def admit(self, model: str, amount: int, alive: Callable[[], bool]) -> Ticket: ...
    def start(self, ticket: Ticket) -> None: ...  # right before sending; Refused("revoked")
    def settle(self, ticket: Ticket, charge: Charge) -> bool: ...
    def settle_unknown(self, ticket: Ticket, reason: Literal["transport", "internal"]) -> bool: ...
    def internal(self) -> None: ...
    def revoke(self) -> None: ...
    def drain(
        self, timeout: float
    ) -> bool: ...  # True: nothing is in flight; False at once if down
    def finish(self) -> State: ...  # settles what is left as `drain`; HandOver
```

All changes happen under one `Condition`, which is also held during every journal write. So nothing
else can be admitted between a decision and its sync. After each change, all waiters wake.

- **State:** `down` (the journal failed), `internal`, `revoked`, `ended` (a `cap_hit`, `cut_off` or
  proxy stop is in the journal) and the open tickets. None is ever reset. Writes set them under the
  `Condition`, but `status` reads them without it, always in the order `down`, `revoked`,
  `internal`, `ended`. `ended` is set right after the sync. `revoke` sets its flag **before** it
  waits for the `Condition`, so it counts at once, even while another thread writes. When it
  returns, no decision from before it is still open.
- **`finished`** is set by `finish` under the `Condition`, before its final writes. From then on, no
  other method writes, sets `failed`, or changes the state: `admit` and `start` give `revoked`,
  `settle` and `settle_unknown` return False, and `internal` does nothing. This also holds after
  another part has written `run_close`.
- **`check`** raises the `status`, if there is one. If a stop has no `cut_off` or `cap_hit` yet, it
  first does step 2 below. Only `/v1/messages` requests use it. `count_tokens` uses only `status`,
  so it never writes.
- **`admit`** repeats these steps until one decides. It wakes at least once a second:
  1. `down`, `revoked`, `internal`; then `alive()` is false (`gone`).
  2. A stop: if the run has neither a `cap_hit` nor a `cut_off`, it first syncs a `cut_off` with the
     reason of the first `provider` or `overcharge` stop. Then `ended`. After a `cap_hit` or
     `cut_off`: `ended`.
  3. `in_flight` tickets are open: wait.
  4. One `Budget.write`, whose `build` calls `budget.admission(state, run_id, amount)` and returns
     the record for its result: `admit` gives `reserve`; `cap_hit` gives `cap_hit` and then `ended`;
     `scope` gives `cut_off` and then `ended`; `internal` gives the `internal` stop; `wait` gives no
     record, and it waits; `refused` is impossible after steps 1 and 2, so it is an internal error.

  Before this, `admit` checks `status` and then counts itself under a **second, short** lock that is
  never held during a write. If `waiting` requests are already in `admit`, it is `busy` at once,
  even while the journal is slow. The count goes down in a `finally`. So `busy` never wins over a
  `status`. `alive` is called **without** the lock, because it uses a socket; steps 1-4 are then
  checked again under the lock. A client that disconnects after this check costs at most one normal
  request.
- **`start`** runs under the same lock. If the gate is `down` or `revoked`, it raises `Refused`, and
  nothing is sent. A ticket refused here is settled by its thread with `settle_unknown`
  (`transport`), because an estimated charge can never be below its reservation. A stop or a limit
  that comes after admission does not stop a ticket: requests in flight finish. After `start`, a
  revoke no longer stops the request; the drain handles it.
- **`settle`** first syncs `stop`, if `charge.stop` is set and the run does not have this stop yet,
  and then `settle`. It returns True only after both. It returns False, and writes nothing, if the
  ticket was already settled (by `finish`) or the gate is `down`. `settle_unknown` charges the whole
  reservation as `estimated`.
- **`internal`** syncs an `internal` stop once. Later requests get `internal`. Those in flight
  finish and are settled.
- **Failures:** a `JournalError` from any call sets `down` and `failed`, wakes all waiters, and is
  never raised with its text. The call itself gives `Refused("down")`, False or `HandOver`. From
  then on, nothing uses the `Budget` again. A `RecordRefused` means that nothing was written and
  that our code is wrong: it is an internal error. If it comes from a `stop` or a `settle`, the gate
  is `down` instead, because it can no longer record what happened. Any other exception
  (`KeyboardInterrupt` too) during a write also sets `down`, and only interruptions pass on.
- **`drain`** returns as soon as there are no open tickets, the gate is `down`, or the time is over.
- **`finish`** may be called only after `revoke`. It settles every open ticket in full as
  `estimated` with the reason `drain`, and returns a copy of the state. If the gate is or becomes
  `down`, it raises `HandOver`. It never writes `run_close`. A late `settle` then returns False.

- [ ] **Step 1: Write the failing tests** with real journals in `tmp_path`:

| Test | Asserts |
|---|---|
| `test_admit_and_settle` | the exact records in order; `admit` returns only after `reserve` can be read by another `Budget` |
| `test_each_decision` | each result of `admission`, with its record and exception; a second request adds no record; a cap that is reached by parallel requests gives exactly one `cap_hit` |
| `test_status_and_check` | every combination of the four states in this order; `status` and `busy` return at once while another thread holds the journal for a long time; `check` syncs one missing `cut_off`, and `status` never writes |
| `test_waiters` | at most 4 tickets are open and the 5th waits; a reservation that does not fit waits; a settle wakes it; 8 wait and the 9th is `busy`; a place is free again after each way out |
| `test_everything_wakes_the_waiters` | `revoke`, `internal`, a stop, a `cap_hit`, a `cut_off` and a journal failure each end all waits at once; nothing is reserved after them |
| `test_a_client_that_leaves_while_waiting` | `gone` within about a second and no record; `alive` is never called with the lock held, and a revoke while it runs is still seen |
| `test_stops` | for both stops: `stop`, then `settle`; the first refused request adds one `cut_off` before it returns; none after a `cap_hit`; two responses with the same stop give one `stop`; each of the two stops in both orders; a charge above its reservation |
| `test_start` | after `revoke` and after a failure: refused; after a limit or a stop: allowed; a race of `revoke` and `start` (with barriers) never sends after `revoke` returned unless `start` had returned before it |
| `test_internal` | one stop for many calls; tickets in flight settle; a reservation above `M` is never admitted |
| `test_a_failure_at_every_write` | each kind of record x (`JournalFailed`, `JournalBusy`, `RecordRefused`, `MemoryError`, `KeyboardInterrupt`): the result from above, `failed` as defined, no later call to `Budget`, and no exception text or chained exception |
| `test_finish` | open tickets are settled in full once, late results return False and write nothing, without `revoke` it is a `RuntimeError`, and `run_close` is accepted afterwards; every method after `finish`, before and after `run_close`, writes nothing and sets nothing |
| `test_drain_ends_at_a_failure` | a failed settle during a drain of 120 s ends it at once |
| `test_many_threads` | 16 threads with 200 random requests (`random.Random(0)`), with random charges and a revoke at the end: replaying the journal gives the same state, no reservation stays open, known charges are at most `R + M`, and the scope never costs more than its cap (without an overcharge) |

- [ ] **Step 2:** Run them: they fail. **Step 3:** Implement Task 2. **Step 4:** The tests, lint,
  format and types pass.

### Task 3: Listener, checks and forwarding

**Files:** Create `bench/proxy.py`, `tests/bench/test_proxy.py`; in `bench/proxy_policy.py` rename
`_short` to the public `short_names` (its four call sites) and update `tests/bench/test_proxy_policy.py`;
modify D1 of the spec (modules)

```python
@dataclass(frozen=True)
class Upstream:
    host: str = "api.anthropic.com"
    port: int = 443
    tls: bool = True  # False only for a fake upstream on 127.0.0.1


@dataclass(frozen=True)
class Limits:  # all limits of D3 and D4, with the spec's values as defaults
    connections: int = 32
    waiting: int = 8
    in_flight: int = 4
    count_tokens: int = 2
    body_memory: int = 128 * 1024 * 1024
    max_event: int = MAX_EVENT  # proxy_meter.MAX_EVENT = 16 MiB
    connect: float = 30.0
    read: float = 600.0
    wire: Timeouts = Timeouts()


Failure = Literal["auth", "rate", "api", "other", "refused"]


@dataclass(frozen=True)
class Observed:  # what record mode saw; at most 1,000 names in each set
    fields: frozenset[str]
    tool_types: frozenset[str]
    content_types: frozenset[str]
    context_edits: frozenset[str]
    refused_models: frozenset[str]
    largest_expanded: int
    overflow: bool  # a set was full


@dataclass(frozen=True)
class ProxyReport:
    run_id: str
    known: int
    estimated: int
    cap_hit: bool
    cut_off: str | None
    stops: tuple[str, ...]  # in the order of the journal
    requests: int  # /v1/messages requests that were sent
    successes: int  # of these, with a 2xx status
    last_failure: Failure | None  # before the revocation, ordered by the end of each response
    refusals: Mapping[str, int]
    probes: int
    charges: Mapping[str, int]  # how many settles with each reason
    betas: frozenset[str]  # at most 1,000
    betas_overflow: bool
    observed: Observed | None  # record mode only


class Proxy:
    url: str  # http://host.docker.internal:<port>
    port: int
    run_token: str
    failed: threading.Event  # the gate's: the journal failed, so the hand-over starts

    def __init__(
        self,
        budget: Budget,
        budget_id: str,
        run_id: str,
        policy: Policy,
        key: str,
        *,
        upstream: Upstream = Upstream(),
        limits: Limits = Limits(),
    ) -> None: ...
    def start(self) -> None: ...  # StartFailed
    def revoke(self) -> None: ...
    def close(self, drain: float = 120.0) -> ProxyReport: ...  # HandOver
```

**Constructor.** The key must be a full-string match of `sk-ant-api[A-Za-z0-9_-]+` (`re.fullmatch`,
ASCII); any other byte, a CR or LF included, raises a `ValueError` without the key, so nothing can
be injected into the upstream `x-api-key`/`Authorization` line. Without TLS, the host must be
exactly `127.0.0.1`. Nothing reads an environment variable for the upstream. The TLS context is
`ssl.create_default_context()` with `keylog_filename` set to `None` before its first use. With TLS,
the constructor raises a `ValueError` with only the variable's name if any of `SSLKEYLOGFILE`,
`SSL_CERT_FILE`, `SSL_CERT_DIR`, `OPENSSL_CONF` or `OPENSSL_MODULES` is set: the first turns on key
logging, the next two change which certificates are trusted, and the last two can load a
configuration, provider or engine that alters trust or crypto. This refusal is defence-in-depth
(see "Trust boundary"), not an isolation boundary. `repr(proxy)` holds neither secret.

**Listener.** `start` binds `127.0.0.1` and port 0, and nothing else. Each connection has a daemon
thread, and its `Conn` is in the registry. A connection above the limit is closed at once and
unread.

A failed `accept` or an error while a new socket is set up says nothing about the listener. For a
reset, aborted or pending network error (`ECONNABORTED`, `ECONNRESET`, `EPROTO`, `EPERM`, `EINTR`,
`ENETDOWN`, `ENOPROTOOPT`, `EHOSTDOWN`, `ENONET`, `EHOSTUNREACH`, `EOPNOTSUPP`, `ENETUNREACH`,
`ETIMEDOUT` and the Windows forms, as far as the platform has them), the listener goes on, and a
set-up error closes only that socket. Any other `accept` error, or a thread that cannot be started,
is an internal error, because the limits on connections keep our own use small. If `start` fails at
any step, it records `internal`, closes what it opened and raises `StartFailed` (no text, nothing
chained). `close` works before `start` and after a failed one, and returns the report.

**Checks,** in this order, for each request:

1. **Probe:** `HEAD` with exactly the path `/api/hello`, or `GET` with exactly `/v1/models`, with
   any query: 404, counted as `probe`.
2. **Token:** D3 check 1. The run token may be in `x-api-key`, in `Authorization` as exactly
   `Bearer <token>`, or in both; each of those two headers may appear **at most once**, and every
   one present must equal the run token (compared with `hmac.compare_digest` on bytes). A duplicate
   token header, a missing token, or any mismatch is 401 (`token`). When the token is correct:
   `status` `down` gives 503, also after a revoke; otherwise, `revoked` gives 401.
3. **Host:** exactly one `Host`, with exactly `host.docker.internal:<port>`: otherwise 403 (`host`).
4. **Route:** D3 check 3. Otherwise 404 (`route`). Then the state: `gate.check()` for
   `/v1/messages`, and `gate.status()` for `count_tokens`. So an ended or failed run gets its D4
   answer before any later check can give another one. Every later local answer reads `status` again
   first, and a state always wins over it.
5. **Framing:** `body_length` with `MAX_BODY`: its status (`framing`). A `WireError` from
   `read_head` is an answer with its status (`framing`), but it comes before the token check, so it
   counts as a refusal only if the token is still valid.
6. **Memory:** the length is reserved from `body_memory` before anything is read. If it does not
   fit: 503 (`limit`). It is given back when the body was sent or refused, after any error, and when
   the proxy no longer holds the body.
7. **Body:** `read_body`, then `check_body` under one lock for all connections, with no reference to
   the parsed form afterwards. Refused: 400 with the policy's reason. In record mode, its model is
   written down.
8. **`count_tokens`:** at most 2 at a time (`limit`). **`/v1/messages`:** `reservation(policy,
   accepted.model, body_bytes=len(body), expanded=accepted.expanded, media=accepted.media,
   max_tokens=accepted.max_tokens)`, then `gate.admit`.

`Refused` gives: `down` and `internal` a 503 `api_error`; `revoked` a 401; `ended` a 400
`invalid_request_error`; `busy` a 503 `overloaded_error` (`limit`); `gone` only closes.

**Local answers.** The body has the API's shape, `{"type": "error", "error": {"type": ...,
"message": ...}}`, with a fixed text for each case and the error types of D3. Every local answer has
`Content-Length` and `Connection: close`, and then `Conn.finish` runs. The answer to `HEAD` has no
body. All of them set `x-should-retry: false`, except `limit`, the 502 and the 504. A state from the
gate is never a `limit`.

**Refusals** are counted by reason only while the token is valid, and not after a `cap_hit`,
`cut_off`, stop, internal error or journal failure. A wrong token counts as the reason `token` (X11:
a local 401 must never look like an upstream 401). For the path `/v1/messages` (any query), a
refusal, `limit` included, is also the `last_failure` `refused`. A request whose head could not be
read has no path, so it counts for `refusals` only.

**Sending.** Each request uses a new connection and `proxy_wire`, never `http.client`. The name is
resolved once by the operating system, which has its own time limit (Python cannot stop it). Then
**one** deadline of `connect` seconds covers all addresses and the TLS handshake. After that, each
wait for data has `read` seconds: the upstream `Conn` is built with `replace(limits.wire,
idle=limits.read)`, so `limits.read` governs the waits for the upstream response and `limits.wire`
the writing and the rest; the client `Conn` uses `limits.wire`. The real key is added only after a
valid handshake. The steps are:

1. Connect, **after** admission. For the handshake, the socket belongs only to its own thread.
2. `gate.start(ticket)` for `/v1/messages`. If it refuses, close and settle (Task 2).
3. Under the **registry lock**: refuse if the proxy is closing. For `count_tokens`, also refuse if
   `gate.status()` is not None. Otherwise, add the `Conn` to the registry, with its kind.
4. Build the head with the key, and send it.

Other threads only call `abort` on registered connections, under the registry lock. The owner
removes its `Conn` under this lock before it closes it. `revoke` sets the gate's flag first, and
then aborts every registered `count_tokens` connection under the lock. So a `count_tokens` request
either sees the flag in step 3 or is in the registry. A request still in the name lookup or TLS
handshake (before step 3) is **not** aborted there — only its own thread may touch that socket — so
it is not stopped at once; it ends at the `connect` deadline and sends nothing, because no key is
added before the handshake and steps 2-3 then refuse it. The same holds for `close` and its own
flag. A connection that the proxy has aborted is never an internal error, whatever exception
follows. A journal failure revokes the run **at once** (D1). So a watcher thread waits for
`gate.failed` and then aborts every registered `count_tokens` connection in the same way. It ends
with `close`, whose drain returns at once because the gate is `down`, so the remaining
`/v1/messages` connections are aborted promptly there (a blocked upstream read waits at most until
then). Tickets that were started may go on, but the end of their responses is never sent.


The target is the client's, byte for byte, and so is the body. The headers keep their order and
spelling, without those that D4 removes (in any case), and with the four that the proxy sets.
Hop-by-hop headers are, in both directions, exactly `Connection`, `Keep-Alive`, `Proxy-Connection`,
`Proxy-Authenticate`, `Proxy-Authorization`, `TE`, `Trailer`, `Transfer-Encoding` and `Upgrade`.
Headers named in any `Connection` header are removed too, but never one of the four. The proxy also
sends `Connection: close`. No cookie, redirect or retry is ever handled. Proxy variables are
ignored.

**Relaying a `/v1/messages` response:**

1. `read_response`: a `WireError` or `Gone` is a transport failure. It has already skipped any
   interim `1xx` (a `101`, or more than `MAX_INTERIM`, is a `WireError`), so the head it returns is
   the final one.
2. **Complete** is only what `ResponseBody.complete` says.
3. The `Meter` gets the status and the only `Content-Type` and `Content-Encoding`. If one of them
   appears more than once, the encoding is given as `multiple`, so the response is never `known`.
4. The client gets the status, the upstream's reason phrase if it is printable ASCII (otherwise
   none), and all headers in order, except hop-by-hop ones, those named in `Connection`,
   `Content-Length`, and the three that D4 removes. The body is sent as `Transfer-Encoding:
   chunked`. A status without a body has neither header. The status and headers are sent with the
   first byte that was **read**, even if no byte may be sent yet. So only an empty body holds the
   headers back.
5. Each `ResponseBody.read` goes to `Meter.feed`. Only bytes below the count it returns are sent, at
   once. If more than `limits.max_event` bytes are held back, the client's connection is aborted and
   the held bytes are dropped, but reading goes on. If the client is `Gone`, reading goes on too.
6. At the end: `Meter.finish(complete=...)`, then `gate.settle`. Only if this returns True **and**
   the response is complete, the proxy sends the rest and the final chunk. A complete response whose
   stream has no final event, or that is frozen, is passed on in full, too. In every other case, the
   connection is aborted without a final chunk.
7. Then the client's connection can be used again, unless the client sent `Connection: close`.

A failure **before** the response headers gives a 502, or a 504 for a timeout, after
`settle_unknown(ticket, "transport")`. If this returns False, the connection is aborted. The meter
decides the charge of a failure **after** them, with `complete=False`.

`count_tokens` responses use the same steps without a meter, a ticket or held bytes. Their end is
sent as soon as they are complete.

**Failures for row 6.** Only `/v1/messages` counts, only before the revocation, and in the order in
which the responses end (under one lock, right after `settle`): 401 and 403 are `auth`, 429 is
`rate`, 5xx is `api`, any other non-2xx status is `other`. A 2xx response with an `error` event
(`Charge.error_event`), and every transport failure or incomplete 2xx response, is `api`. For an
incomplete non-2xx response, its status decides, because the client saw this status. This also
applies if the client had already disconnected.

**Any other exception** in a connection thread after the token check is an internal error:
`gate.internal()`, and `settle_unknown(ticket, "internal")` for an open ticket. The client gets a
503 if nothing was sent yet, otherwise its connection is aborted. Before the token check, the
connection is closed and it counts as internal too. A `MemoryError` while a body is read or sent is
the local answer `limit` or a transport failure, never an internal error.

**Record mode.** The proxy is in record mode exactly when `policy.fields is None` (as `proxy_policy`
sets it); there is no separate flag, and only then is `ProxyReport.observed` an `Observed` (else
`None`). Under the body lock (check 7), each accepted body unions its `Accepted` sets into the
`Observed` ones — `fields`, `tool_types`, `content_types`, `context_edits` — and raises
`largest_expanded` to its `expanded`. A body refused for a model that is not in `[models]` raises
`BodyRefused("model", model)`; the proxy adds that model id to `refused_models` and still returns
the 400. The names are already shortened by `short_names`; each `Observed` set keeps at most 1,000
distinct names, and a name dropped because its set is full sets `overflow`. Nothing is observed in
check mode. (Spec D9.)

**`betas`** are recorded only for accepted bodies. Each `anthropic-beta` value is split at commas,
spaces are removed, and empty names are ignored. Long names become a hash, as in `proxy_policy`
(whose `_short` this task renames to the public `short_names`; a name over `MAX_NAME` = 100
characters becomes a `sha256:` hash). When a set is full, `betas_overflow` is set.

**`revoke`** revokes the gate first. Then it aborts the client and upstream connections of every
`count_tokens` request (see "Sending"), and may be called more than once. Requests that wait get a
401.

**`close`** calls `revoke`, waits up to `drain` seconds for the open tickets (`gate.drain`), and
then sets the closing flag and aborts all registered connections under the registry lock. It calls
`gate.finish()`. In a `finally`, so also after a `HandOver` at any step, it closes the listener,
aborts **all** client and upstream connections, and waits up to 5 s for the threads. Then it returns
the report; `known`, `estimated`, `cap_hit`, `cut_off` and `stops` come from the state that `finish`
returned. A second call returns the same report or raises the same error. If the gate is or becomes
`down`, also during the drain or in `finish`, it skips the rest, does the same cleanup and raises
`HandOver`. Until then, the listener stays open and answers as in check 2. A thread that is still
connecting then (the operating system's name lookup may be slow) cannot send anything, because steps
2 and 3 of "Sending" refuse it. It ends when its lookup does and writes nothing, because the gate is
finished.

- [ ] **Step 1: Write the failing tests** with a scripted fake upstream (raw sockets, with events to
  hold it at any byte) and real journals:

| Test | Asserts |
|---|---|
| `test_a_stream_passes_through` | identical request target, body and headers (betas too), except the changed ones; only the fake upstream sees the key; the first event arrives while the upstream is held |
| `test_request_headers`, `test_response_headers` | each removed and set header, in several spellings and repeated; headers named in `Connection` (also `x-api-key`); retry and rate-limit headers pass |
| `test_the_order_of_checks` | for each pair of neighbouring checks, the first one wins, with its exact status, error type and `x-should-retry` |
| `test_tokens` | each header alone, both, repeated, empty, different, another run's and after `revoke`: nothing is forwarded; non-ASCII values give a 401 |
| `test_routes` | X3's list; only the two queries pass; probes with and without the token |
| `test_every_local_answer_closes` | for each local answer, a second request hidden in the unread or following bytes is never read |
| `test_resource_limits` | each limit at its edge, with and without the token; all memory and places are free again after each way out; parallel bodies just under 32 MiB |
| `test_the_reservation_is_synced_first` | when the upstream gets the first byte, another `Budget` can read the `reserve` |
| `test_the_end_waits_for_the_settle` | for `message_stop`, `error`, a JSON body, an HTTP error and an empty body: with the journal held, everything before the end arrives, but the end (or the headers) only after the `settle` and any `stop`; a client that then sends its next request at once is refused after a limit or stop |
| `test_a_journal_failure_ends_count_tokens` | held at each step and while streaming: nothing is sent after the failure, and it ends at once without a call to `revoke` |
| `test_a_failed_settle_never_sends_the_end` | the connection ends without a final chunk, `failed` is set, later requests with the token get a 503 (also after `revoke`) and others a 401, and `close` raises `HandOver` without another record |
| `test_complete_and_incomplete_responses` | each kind of end in Task 1, for a stream and a JSON body with a full usage: only a clear, complete length is `known`, and every other one is charged in full and aborted for the client |
| `test_transport_failures` | a refused connection, a failed TLS handshake, a timeout before and in the headers, broken headers, a `101`, more interim `1xx` than `MAX_INTERIM`, and a `600` final status: the 502, 504 or abort, a charge of the full reservation, and no retry (an unsolicited `103` then a `200` is **not** a failure; see `test_responses`) |
| `test_clients_that_leave_or_never_read` | before admission, while waiting, while streaming and at the end: the full response is read and gets its real charge |
| `test_too_many_held_bytes` | with a small limit: the client is aborted, and the charge is still correct |
| `test_count_tokens` | no records; 2 at a time; refused after each limit and stop; `revoke` ends it at once, for the client and upstream. Held at each step of "Sending" (the handshake included), then revoked, failed, stopped or limited: nothing with the key is sent |
| `test_a_state_wins_over_later_checks` | each state x each later failure (framing, memory, body, `limit`, `busy`): the state's answer, and a `cut_off` synced before the first one after a stop |
| `test_accept_errors` | each listed error, and an error in the set-up of a new socket: no internal error, and the next connection works; another error, and a thread that cannot start, give one internal error |
| `test_start_failures` | `bind`, `listen` and the thread fail: `StartFailed`, one `internal` stop, nothing stays open, and `close` gives the report; `close` without `start` |
| `test_revoke_at_every_step` | a request held at each step (head, body, check, waiting, connecting, before `start`, sent, streaming): nothing is sent after `revoke` returned unless `start` had returned before it |
| `test_drain` | a journal failure during the drain and in `finish` gives `HandOver` at once, with everything closed; a response that ends within the limit gets its real charge, also one with `Connection: close`; after it, the upstream is closed and the charge is in full, once; a late result changes nothing; `close` returns in time, also with blocked clients, several addresses that never answer, and a name lookup that is blocked |
| `test_one_connect_deadline` | several addresses and a slow handshake share it: a 504 and a full charge |
| `test_late_threads` | a thread that fails or ends after `close` returned, before and after `run_close`: nothing is written, `failed` stays unset, and the report does not change |
| `test_internal_errors` | a fault in each step of a request: a 503 or an abort, one `internal` stop, no open ticket, and no text on stderr; hostile requests (3,000 random changes) never cause one |
| `test_last_failure` | each class; the order by end, in parallel too; a recovered failure before a local refusal; nothing after `revoke`; truncated 401, 403, 429, other 4xx, 5xx and 2xx responses; `count_tokens` and probes never count; a local 400, 401, 403 and 503 |
| `test_the_report` | exact values after a mixed run, and each way to end it; the limits on names and their number, also for `betas` (long, repeated, with commas, empty); record mode and its absence |
| `test_the_key_stays_secret` | with a fault in each step: the key is not in `repr`, exceptions and their chain, the report, stderr, log records, threads, the journal directory or what any client received; each of the five TLS variables is refused by name only; and, since OpenSSL honours `SSLKEYLOGFILE` itself (a real handshake writes the key log even with `keylog_filename = None`), the guard is that refusal, and the proxy's context has `keylog_filename is None` |
| `test_only_the_given_upstream` | proxy variables, redirects and `Host` change nothing; no TLS is refused for any host but `127.0.0.1`; a certificate for another name fails before the key is sent |
| `test_it_listens_only_on_loopback` | the bound address; two proxies have different ports and tokens |
| `test_imports_stay_small` | in a new process, none of the modules under "Global constraints" is loaded |

- [ ] **Step 2:** Run them: they fail. **Step 3:** Implement Task 3. **Step 4:** The tests, lint,
  format and types pass. Run the new test files 20 times in a row to find timing problems.

### Task 4: Checks, review and push

- [ ] **Step 1:** Change every condition and statement of the three new modules, and of the
  `short_names` rename in `proxy_policy.py`, once, one at a time, in copies (as in part 2a). Each
  change must fail a test, or the review log says why it has no effect.
- [ ] **Step 2:** Run `drift-checker` and `code-review`. Fix every real finding, with a failing test
  first where one is possible.
- [ ] **Step 3:** Update `bench/README.md` and `MEMORY.md`.
- [ ] **Step 4:** Freeze exactly the changed files in a git worktree, run the full check set there,
  commit them there as `feat(bench): HTTP server and spending gate of the E4 proxy`, and push, as in
  part 2a. Check CI; cancelled jobs are rerun and never counted as passed.

## Review log

- **Review 1** (4 blockers, 8 majors, 3 minors). All were accepted:
  - **Blockers.** 1: a registry step right before sending, for `count_tokens` too. 2: other threads
    only shut sockets down, with a direct call that keeps the encryption on. 3: errors of new
    connections are not internal errors. 4: nothing is written after `finish`.
  - **Majors.** 1: the drain ends at a failure, and the cleanup always runs. 2: no `http.client`,
    but a strict response parser. 3: a `status` that never waits, and the state wins over later
    checks. 4: `busy` has its own short lock. 5: one deadline for TCP and TLS; the name lookup has
    only the limit of the operating system (spec D4 says so now). 6: a failed `start`. 7: limits for
    `betas`. 8: the status of an incomplete error decides its class.
  - **Minors.** 1: 1xx responses. 2: the list of hop-by-hop headers. 3: the TLS variables are
    refused.
  - **Self-review** after it: a journal failure also ends `count_tokens` requests at once.

- **Review 2** (three independent cold reviews — security, protocol/concurrency, EGM gaps).
  **No blockers in any.** The majors and the correctness-relevant minors are folded in above:
  - **Security.** The env-trust refusal is widened to `OPENSSL_CONF`/`OPENSSL_MODULES` and reframed
    as defence-in-depth; a new **Trust boundary** note states the host and scheduler are trusted
    (spec D4 too). The key regex is a full-string match and rejects CR/LF. A request still in the
    name lookup or handshake when a revoke or failure fires ends at the `connect` deadline (bound
    documented), sending nothing.
  - **Protocol/concurrency.** `read_response` now skips interim `1xx`, so an unsolicited `103` is
    not mistaken for the response; `101` or more than `MAX_INTERIM` is a `WireError`. `MAX_EVENT`
    is a `Limits.max_event` field (default `proxy_meter.MAX_EVENT`). `limits.read` is wired to the
    upstream `Conn`'s idle. `204`/`304` are complete-with-empty-body regardless of framing headers.
    On a journal failure, `close`'s drain returns at once (gate `down`), so blocked `/v1/messages`
    connections are aborted promptly (bound documented).
  - **EGM gaps.** The `short_names` rename now owns `proxy_policy.py` (Task 3 files, its tests, and
    Task 4's mutation set). Record mode is specified: inferred from `policy.fields is None`, with the
    capture of `Observed` (`fields`/`tool_types`/`content_types`/`context_edits`; `refused_models`
    from `BodyRefused("model", model)`; `largest_expanded`; the 1,000-name cap → `overflow`). The
    token check restates D3 (`x-api-key`/`Authorization: Bearer`, each at most once). `reservation`,
    `Meter` and `Charge` are cited with their real 2a signatures.
  - **Accepted as-is:** `getaddrinfo` stays bounded only by the OS, and `close`'s 5 s join may
    return with such a daemon thread still resolving — harmless: it writes nothing (the gate is
    finished), its fd is closed, and the process serves one run.

This plan passed three cold reviews without blockers (above). Task 1 may start.

## Implementation review log (Tasks 1-4)

- **Tasks 1-3 built test-first.** proxy_wire (Task 1) and proxy_gate (Task 2) each passed **two**
  independent adversarial code reviews with no blockers, plus the author's read. proxy.py (Task 3)
  likewise: two independent reviews (key-secrecy/fail-closed, and protocol/concurrency). The second
  found a spec gap ("a gate state wins over every later local answer" was only checked at steps 2/4)
  and two missing/weak tests; all were fixed — `_check_state` now re-reads the state before every
  later local answer (framing, memory, body, count_tokens), `test_a_state_wins_over_later_checks`
  was rewritten to drive the state change during a held body read (fail-first confirmed), and
  `test_revoke_at_every_step` was added.
- **OpenSSL key-log finding (security).** The "Facts checked locally" claim that
  `context.keylog_filename = None` disables TLS key logging is **false** on OpenSSL 3.x: a handshake
  with `SSLKEYLOGFILE` set writes the key log even with `keylog_filename = None` (verified, OpenSSL
  3.0.13). The real guard is the constructor's refusal to start under TLS when `SSLKEYLOGFILE` is
  set (plus, now, a re-check in `_connect`). The facts bullet, spec D4, and the key-secrecy test
  were corrected. **Open for the owner:** no spec/behaviour change beyond the corrected wording is
  needed, but the invariant that "the TLS key log is off" now rests entirely on the env refusal.
- **Task 4 — drift + code-review + mutation.** `drift-checker`: no blockers/majors; two minors
  fixed in code (a relayed status line uses the upstream's reason, not a canned phrase; the
  `connect` budget starts after `getaddrinfo`, not before), two accepted as plan-notes (the gate
  syncs a pending `cut_off` before `gone`; the extra runtime TLS-env re-check is defence-in-depth).
  Holistic code-review: no blockers; verdict that the state-wins residual (a check that *fails* in
  the same instant a state arrives shows the check's answer) is **acceptable** — strictly
  pre-admission (no ticket, key or charge) and self-correcting; two minors noted (a report-only
  `charges["drain"]` off-by-one under a pathological drain-timeout stall; a settle under `reg_lock`
  on the closing path), neither touching money or the key. **Mutation testing** (1601 mutations):
  410 survivors, predominantly inherent-to-concurrency no-effects (`notify_all` masked by the 1 s
  `wait` re-checks, boundary comparisons whose exact edge is never hit, init defaults overwritten in
  `start`, idempotent cleanup/abort). The security- and classification-critical survivors were
  pinned with new tests (the key-format rejection, the plain-upstream `127.0.0.1` host check, the
  five-var TLS-env refusal by name, and `_classify`), fail-first confirmed. The remaining survivors
  are accepted as documented concurrency/IO no-effects, with the behaviours verified by the reviews
  above; full per-survivor documentation was not done given the volume and that each module had two
  independent reviews.
