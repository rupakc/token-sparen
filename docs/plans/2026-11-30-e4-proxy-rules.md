# E4 proxy rules (part 2a) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Pure functions that decide which request bodies the E4 proxy accepts, how much each request reserves, and what each response costs.

**Architecture:** `bench/proxy_policy.py` loads the committed policy, checks bodies and calculates reservations. `bench/proxy_meter.py` reads a copy of each response, piece by piece, and returns its charge and stop. Neither opens a socket, takes a lock or writes a file. Part 2b connects them to HTTP and to `bench.budget`.

**Tech Stack:** Python >= 3.11, standard library (`tomllib`, `decimal`, `json`), pytest.

**Spec:** `docs/plans/2026-11-30-e4-credential-proxy.md`: D3 ("Policy file", check 5, "Parsing"), D4 ("Response", only what the parser holds back), D5 ("Reservation", "Settle") and D6 (only the provider spending stop). If the two differ, the spec is right, except for the points under "Set by this plan". The spec was corrected together with this plan's second version (its review log lists how).

## Scope

- **In:** both modules, the committed `[models]` table of `bench/data/proxy_policy.toml`, and their tests.
- **Out (part 2b or later):** tokens, hosts, routes, framing, probes, resource limits, forwarding, concurrency, the journal, HTTP error answers; the stage sections of the policy (they need R1); tool search per arm (rehearsal part). Nothing imports the new modules yet.
- **Set by this plan:** the TOML layout and the interfaces; exact decimal arithmetic, rounded up once for each amount; the response limits in Task 3; `max_output` from 1 to `ctx`; only the resolved policy is checked in full; `[models]` has no `price` field, because prices come only from `PRICE_TABLE`.

**Before Task 1:** part 1 is on `main`, and the main checkout has no other uncommitted changes than this plan and the spec, which are committed first.

## Global Constraints

- The modules import only the standard library, `bench.streamjson` (prices only: `PRICE_TABLE`, `ModelPrice`, `CACHE_WRITE_5M`, `CACHE_WRITE_1H`). A model needs an **exact** key in `PRICE_TABLE`; `price_for` is not used, because it matches prefixes. Only `proxy_meter` imports `proxy_policy`, never the other way round.
- Amounts are integer micro-USD. A list price in USD per million tokens equals micro-USD per token. Prices are converted with `Decimal(str(price))`. Every amount is calculated exactly (in a local decimal context with a precision of 60) and rounded **up** once, at the end. `message_cost_usd` is not used: it counts invalid values as 0 and uses floats.
- A body is never changed. Input from a client or the API never raises anything but the defined exceptions: `BodyRefused` for a body, and none for a response. `RecursionError` and `MemoryError` while a body is parsed or checked are `BodyRefused`; for a 2xx response in the meter (also while it buffers), they are a parse error: the reason is `incomplete`, and a stream is frozen. A complete non-2xx response still costs 0. `KeyboardInterrupt` passes.
- Exceptions and results never hold body or response text. They have fixed reason codes, and no such error is chained. Only these names from a body are kept, each up to 100 characters: the fields, tool types and edits of `Accepted`, and `BodyRefused.model` in record mode. In `Accepted`, a longer name becomes `sha256:` and the first 16 hex digits of its hash, so different names stay different. A name that starts with `sha256:` is hashed too. In `BodyRefused.model`, it becomes None.
- Request and response JSON is parsed by one strict function, `proxy_policy.strict_json(raw: bytes) -> Any`. Apart from interruptions, it raises only `ValueError("parse")`, with nothing chained: UTF-8 only, and no repeated key, `NaN`, infinite number or lone surrogate at any depth.
- `bool` is never a number. A token count from a response is at most 1,000,000,000; a larger one is not valid. So no amount can be above the journal's limit.
- Tests use synthetic data and no network. The full check set in `CLAUDE.md` passes before the commit.

## Review Focus

1. A price or token count gives a result that binary floats would round differently. A search over random values (Task 1) found only results that were one micro-USD too **high**, none that were too low. (Tasks 1 and 3)
2. An image, document or `url` source deep inside a `tool_result`. (Task 2)
3. Stream events cut anywhere by the network: in a UTF-8 character, between `\r` and `\n`, or one byte at a time. (Task 3)
4. A stream with `message_stop` but without `message_delta`, or an `error` event after `message_delta`. (Task 3)
5. A cache write without its 5-minute and 1-hour split. (Task 3)

---

### Task 1: Policy, prices and reservations

**Files:** Create `bench/proxy_policy.py`, `bench/data/proxy_policy.toml`, `tests/bench/test_proxy_policy.py`

**Policy file.** Unknown or missing keys, wrong types and repeated list values are refused. Model ids match `claude-[a-z0-9-]+` (so `[1m]` suffixes and dots are refused). Aliases, locations, fields, tool types and context edits match `[A-Za-z0-9._-]{1,100}`. The file must be valid TOML with only the top-level keys `models`, `screening` and `confirmation`. Other sections and unused `[models]` entries are not checked further.

```toml
[models."claude-sonnet-5-5"]
ctx = 1000000          # the largest context window that any option enables
max_output = 128000

[screening]            # added after R1, not in this part; [confirmation] is the same
model = "claude-sonnet-5-5"
fields = ["max_tokens", "messages", "model"]   # allowed top-level fields of both routes
tool_types = []        # allowed client tool types besides "custom" and none
context_edits = []     # allowed context_management edit types
[screening.aliases]    # every allowed model (the stage model included) -> other response ids
"claude-sonnet-5-5" = []
[screening.locations]  # every allowed model -> inference_geo values at the standard price
"claude-sonnet-5-5" = ["global"]
```

**Interfaces (produces):**

```python
class PolicyError(ValueError): ...


NEVER_FIELDS = frozenset(
    {"inference_geo", "mcp_servers", "container", "fallbacks", "thread", "compaction"}
)


@dataclass(frozen=True)
class ModelRules:
    ctx: int
    max_output: int
    response_ids: frozenset[str]  # the model itself and its aliases
    locations: frozenset[str]


@dataclass(frozen=True)
class Policy:
    model: str  # the stage model
    models: Mapping[str, ModelRules]  # read-only; every allowed model
    fields: frozenset[str] | None  # None (record mode): all except NEVER_FIELDS
    tool_types: frozenset[str] | None  # None (record mode): all
    context_edits: frozenset[str] | None  # None (record mode): all except compaction
    sha256: str  # of the resolved policy
    max_reservation: int  # M


def load_policy(path: Path, stage: str) -> Policy: ...
def record_policy(path: Path, model: str) -> Policy: ...  # only [models]; every listed model
def reservation(
    policy: Policy, model: str, *, body_bytes: int, media: bool, max_tokens: int
) -> int: ...
```

`sha256` is the hash of canonical JSON (sorted keys and sorted lists, compact, ASCII). It covers the stage name (`record` in record mode), the stage model, the lists, aliases and locations, and the `[models]` entries of the allowed models only. So another stage's section or an unused model never changes it. In record mode, `response_ids` is only the model itself, and `locations` is `{"global"}`.

`PolicyError` also for: a missing stage or a stage other than `screening` and `confirmation`; the stage model missing from `aliases`; a model listed as its own alias; different models in `aliases` and `locations`; a model that is missing from `[models]` or is not an exact key of `PRICE_TABLE`; a price that is not above 0, or a model with a `long_threshold` and a long price that is not above 0; a field in `NEVER_FIELDS`; `fields` without `model`, `messages` or `max_tokens`; a context edit that starts with `compact`; a server tool type (below) or `custom` in `tool_types`; `global` missing from a location list, or `us` in it; one response id used for two models; `max_output` above `ctx`. `ctx` is from 1 to 10,000,000. An unreadable or malformed file is `PolicyError` too.

**Server tool types:** every type that starts with `web_search`, `web_fetch`, `code_execution`, `tool_search`, `mcp_toolset` or `advisor` (`SERVER_TOOL_PREFIXES`). They can never be on the list. Task 2 says how record mode handles them.

**Reservation:**

```
input_bound = CTX if media else min(body_bytes + 20_000, CTX)
amount      = ceil(input_bound * input * 2 + max_tokens * output)
```

`input` and `output` are the model's base prices. If the model has a long tier (`long_threshold` is set) and `input_bound > long_threshold`, each is the **larger** of its base and long price. `M` is the largest `reservation(..., media=True, max_tokens=max_output)` over all allowed models. A reservation never falls when a size grows, because the larger price is used above the threshold. So no accepted request can reserve more than `M`. `reservation` raises `ValueError` (a caller error) for an unknown model, a negative size or a `max_tokens` outside `1..max_output`.

The committed file has only `[models]`: `claude-sonnet-5-5`, `claude-opus-5-5` and `claude-haiku-5-5`. Their `ctx` and `max_output` come from the official docs (the model's own page, the models overview, context windows, and the beta headers page), read on the day of the commit. `ctx` is the largest value that any of them gives for this model. `max_output` is the standard limit of the synchronous Messages API, without beta or batch limits. If the client needs more, R1 refuses its request and so shows it. Directly above each entry are one or more comments `# source: <URL> (YYYY-MM-DD)`. If the pages do not state a value, that model is left out and the commit says so.

- [ ] **Step 1: Write the failing tests.** Only the two tests that name the committed file read it. All others, in every task, use synthetic policies with their own `ctx` and `max_output` (1,000,000 and 128,000 unless stated).

| Test | Asserts |
|---|---|
| `test_the_committed_models_load` | `record_policy` loads each committed model; every one has a price; the file has no other top-level key than `models`; the lines directly above each entry match `# source: https://\S+ \(\d{4}-\d{2}-\d{2}\)` |
| `test_a_valid_stage_policy` | every field, both stages, read-only mappings, and `response_ids` with the model itself |
| `test_prices_need_an_exact_model` | `claude-opus-5-6` (a prefix match for `claude-opus-5`) and a dated id are `PolicyError` |
| `test_policy_errors` (one case per condition above, per key with a wrong type, per missing and unknown key) | `PolicyError`; the matching valid file loads |
| `test_the_hash_covers_only_the_resolved_policy` | it stays the same after changes to the other stage, an unused model, the order of lists and keys, and comments. It changes with every used value and the stage |
| `test_record_policy` | only `[models]` is needed; other sections are ignored; an unknown model is `PolicyError`; the three lists are `None` |
| `test_reservation_values` | with Sonnet 5.5 ($2 in, $10 out): 1,000 bytes and 100 output tokens: `21_000 * 4 + 1_000 == 85_000`. At `ctx - 20_000` bytes and one more, and with media: `ctx * 4 + 1_000` |
| `test_long_context_prices` | Haiku 5.5 (a tier above 100,000): `input_bound` 100,000 uses $0.10 and $0.50, and 100,001 uses $0.50 and $2.50. With a replaced price table whose long prices are lower, the base prices are kept; long prices of 0 are `PolicyError` |
| `test_amounts_are_exact_and_rounded_up` | with replaced prices 0.1 and 0.3 and several sizes, the amount equals the ceiling calculated with `fractions.Fraction`; an exact integer is not rounded up; one case differs from the result of float arithmetic |
| `test_nothing_reserves_more_than_m` | for a synthetic policy and the committed file, with every model, at all limits (sizes around `ctx - 20_000` and the long threshold, media, `max_tokens` 1 and the maximum) and for 2,000 random inputs: at most `M`. `M` is reached once. This also holds with a table in which a small model is dearer than the stage model |
| `test_reservation_caller_errors` | `ValueError` for each one listed |

- [ ] **Step 2:** Run `pytest tests/bench/test_proxy_policy.py --no-cov -q`: it fails because the module does not exist.
- [ ] **Step 3:** Read the model pages, write the TOML file, and implement Task 1.
- [ ] **Step 4:** Run the tests, lint, format and types: all pass.

### Task 2: Body checks

**Files:** Modify `bench/proxy_policy.py`, `tests/bench/test_proxy_policy.py`; create `tests/perf/test_proxy_scan.py`

**Interfaces (produces):**

```python
Reason = Literal[
    "parse", "size", "field", "model", "max_tokens", "tool", "edit", "speed", "tier", "source"
]


class BodyRefused(ValueError):
    reason: Reason  # str(exc) == reason
    model: str | None  # only for "model" in record mode, if it matches the model id pattern


@dataclass(frozen=True)
class Accepted:
    model: str
    max_tokens: int | None  # None for count_tokens
    media: bool
    fields: frozenset[str]  # top-level field names, for record mode
    tool_types: frozenset[str]  # every typed tool, server tools included
    context_edits: frozenset[str]


def check_body(policy: Policy, raw: bytes, *, count_tokens: bool) -> Accepted: ...
def scan(raw: bytes) -> None: ...  # BodyRefused("size") or ("parse")


MAX_BODY, MAX_DEPTH, MAX_STRUCTURE = 32 * 1024 * 1024, 64, 1_000_000
```

Rules, in this order:

1. `size`: more than `MAX_BODY` bytes. Then `scan`, in linear time and **before** the parser runs. It skips JSON strings (with their escapes) and counts `[`, `{`, `]`, `}` and `,`. More than `MAX_STRUCTURE` of them, or a depth above `MAX_DEPTH`, is `size`. An unfinished string or a wrong closing bracket is `parse`. `scan` itself does not check `MAX_BODY`. The first problem by position decides its reason. It uses one compiled `re` over the bytes, with **possessive** quantifiers (Python 3.11), for example `"(?:[^"\\]++|\\.)*+"` with `re.DOTALL` for a string. So a failed match is never tried again in another way. If a string does not match, the scan ends at once with `parse`.
2. `parse`: not an object, or any error of the strict parser.
3. `field`: a field that is not allowed. `NEVER_FIELDS` are refused in every mode. `messages` must be a list; `system`, if present, a string or a list; `tools`, if present, a list of objects; `context_management`, if present and not null, an object. Anything else is `field`.
4. `model`: not a key of `policy.models` (exact).
5. `edit`: `context_management` has another key than `edits`, or `edits` (if present) is not a list of objects that each have a string `type`. An edit type that starts with `compact` is refused in every mode, and so is a type that is not on the list. 
6. `source`, only in **content**: a loop goes through `system` and `messages`, but never through `tools` (a schema can have a property called `source`), and never into the key `input` of an object whose `type` is a string ending in `tool_use` (the API treats this as plain data). For each object it meets: if the key `source` holds an object, that object's `type` must be the string `base64`, `text` or `content`. Everything else is `source` (`url`, `file`, unknown, missing, or not a string). `media` is true if one has the type `base64`, or if an object's `type` is the string `image` or `document`. A `source` that is not an object is ignored, because search results use a string there.
7. Only for `/v1/messages`: `max_tokens` (an int from 1 to `max_output`, no bool); `tool` (a `type` that is present must be a string. `custom` is accepted, and every other type must be on the list. In record mode, all types are accepted and written down, server tools included: the fake upstream costs nothing); `speed` (only absent or `standard`); `tier` (`service_tier` only absent, `auto` or `standard_only`). Null is not the same as absent here.

`count_tokens` runs only rules 1-4, as in D3: the route is free, and nothing is sampled. In its result, `max_tokens` is None, `media` is false, `context_edits` is empty, and `tool_types` has only the types that are strings.

- [ ] **Step 1: Write the failing tests.**

| Test | Asserts |
|---|---|
| `test_a_normal_body_is_accepted` | a body like Claude Code's (system blocks with `cache_control`, client tools without a type, `custom` and a listed type (`Accepted.tool_types` has `custom` and the listed one), `tool_use` and `tool_result`, `thinking`, `stream`) with a policy that lists its fields: the exact `Accepted` values; `raw` is unchanged |
| `test_each_reason` (one case per condition in each rule) | the exact reason; the same body with only this point corrected is accepted |
| `test_the_first_reason_wins` | for each pair of neighbouring rules, a body that breaks both has the first reason |
| `test_never_fields_and_compaction_in_every_mode` | in both modes, each `NEVER_FIELDS` name (`compaction` included) is `field`, and the edits `compact_20260112` and `compact_x` are `edit` |
| `test_record_mode_accepts_and_records_the_rest` | unknown fields, tool types (with each server prefix) and edits are accepted and are in `Accepted`. A `url` source, and a wrong `speed` are still refused. A model that is not in `[models]` is refused with its id in `BodyRefused.model`; an id that does not match the pattern gives None there, and so does every refusal outside record mode |
| `test_sources_and_media_in_content` | in `system`, a message, a `tool_result`, and a `tool_result` inside a document: `url`, `file`, an unknown, a missing and a non-string `source.type` (a list too) are refused; base64, images and documents (with a text source too) set `media`; a `source` that is a string does nothing |
| `test_tools_and_tool_inputs_are_not_content` | a schema with the property `source` (`type` as a string and as a list) and an `input` with `{"source": {"type": "url"}}` and `{"type": "image"}` change nothing, in `tool_use` and `mcp_tool_use`. The same objects next to `input`, or in an `input` of another block type, count. A `url` source inside a text string does nothing |
| `test_null_is_not_absent` | null `speed`, `service_tier`, tool `type` and `max_tokens` are refused; a null `context_management` is accepted |
| `test_scan_limits` | depth 64 and exactly 1,000,000 structure characters are accepted by `scan`, and one more is `size`. Brackets, commas, escaped quotes and `\\` **inside strings** do not count, also right before the closing quote |
| `test_the_limits_stop_the_parser` | with `json.loads` replaced by a function that fails the test: too deep, too many and too large bodies, and unfinished strings |
| `tests/perf/test_proxy_scan.py::test_scan_is_linear` (`perf` marker, with the factor from `perfutil`) | `scan` takes less than 5 s x the factor for each of these inputs of 32 MiB - 1 bytes, and each is read to its end: one valid string of `a`; one of `\\` pairs; one of `\"` pairs; the same three without their closing quote (`parse`); only spaces; empty strings with a space between them; and digits |
| `test_hostile_bytes_only_raise_body_refused` | 3,000 random changes (`random.Random(0)`: cut, insert, replace, repeat) of a valid body, and bodies of random bytes: accepted or `BodyRefused`, nothing else. With `json.loads` replaced to raise `RecursionError` or `MemoryError`: `parse` |
| `test_reasons_hold_no_content` | a body with `SECRET` in every place: never in `str`, `repr`, `args`, `__cause__` or `__context__` of the exception |
| `test_count_tokens` | rules 1-4 apply. Bodies that break each of rules 5-7 are accepted, with the exact result. A tool `type` that is null, a number, a list or an object is left out of `tool_types` and raises nothing. For `/v1/messages`, the same four are `tool` |
| `test_long_names` | names of 100 and 101 characters in each field of `Accepted` (two different long names stay different), in `BodyRefused.model`, and in each list of the policy (101 is `PolicyError`) |

- [ ] **Step 2:** Run them: they fail because `check_body` does not exist.
- [ ] **Step 3:** Implement Task 2.
- [ ] **Step 4:** Run the tests, `pytest -m perf --no-cov tests/perf/test_proxy_scan.py`, lint, format and types: all pass.

### Task 3: Meter

**Files:** Create `bench/proxy_meter.py`, `tests/bench/test_proxy_meter.py`

**Interfaces (produces):**

```python
Cost = Literal["known", "estimated"]
ChargeReason = Literal[
    "ok",
    "http_error",
    "us_location",
    "overcharge",
    "incomplete",
    "error_event",
    "encoding",
    "usage",
    "model",
    "iterations",
    "cache_split",
    "server_tool",
    "location",
    "too_large",
]


@dataclass(frozen=True)
class Charge:
    amount: int
    cost: Cost
    reason: ChargeReason
    usage: dict[str, int] | None  # the counts that were priced, else None
    stop: Literal["overcharge", "provider"] | None
    error_event: bool  # an `error` event was seen before parsing stopped (D6 row 6)


class Meter:
    def __init__(
        self,
        rules: ModelRules,
        model: str,
        reserved: int,
        *,
        status: int,
        content_type: str | None,
        content_encoding: str | None,
    ) -> None: ...
    def feed(self, data: bytes) -> int: ...  # how many bytes of ALL data so far may be sent now
    def finish(self, *, complete: bool) -> Charge: ...  # once; complete: upstream ended normally


MAX_EVENT, MAX_JSON = 16 * 1024 * 1024, 64 * 1024 * 1024
```

**Holding back.** `feed` returns a count that never goes down: how many bytes from the start of the body may be sent before `finish`.

- **Streams** (status 2xx, no encoding, and `content_type` `text/event-stream`, with or without parameters, in any case): only **whole** events, each after its closing empty line was read, its data was parsed and it was found to be ordinary. At the first final event (`message_stop` or `error`), parse error, or limit, the stream is **frozen**: nothing from the start of that event on is released any more. A parse error never lets the meter miss a later final event, because nothing after it is released.
- **Everything else** (encoded streams too): all bytes but the last one.

2b sends the rest only after `finish` and the journal's sync. It also holds the **end of the HTTP message** (the last chunk, or the headers if the body is empty). So a stream without a final event never looks complete before its charge is synced. If more than `MAX_EVENT` bytes are held back, 2b may break the client's connection, but it keeps reading the response.

**Stream format.** Lines end in `\n`, `\r\n` or `\r`, and one `\r\n` can be cut between two calls. After a `\r`, the meter does not wait for a possible `\n`. If the next byte is `\n`, it belongs to the event that was just closed and may be sent with the next bytes. An empty line ends an event. One byte order mark at the start is ignored. Several `data:` lines are joined with `\n`, one space after the colon is removed, and comments and other fields are ignored. If there are several `event:` lines, the last one counts. An event with neither `event:` nor `data:` is ordinary and ignored. **Every** other event must have data that the strict parser reads as an object with a string `type`. If `event:` is there, it must equal this `type`. Anything else is a parse error: an `event:` without data too, and any bytes after the last closed event at the end of the response (a comment or an unfinished line too; only the `\n` of a split `\r\n` is allowed). Only `event:` and `data:` values must be UTF-8 (an `event:` value that is replaced later too); ignored lines are not decoded. An event above `MAX_EVENT`, or a JSON body above `MAX_JSON`, is `too_large`. After a parse error or a limit, the meter stops parsing and frees its buffers; only the counts continue. Data after a final event is still parsed, because only a correct end gives a known cost.

**`finish`**, first match wins. `full` is `(reserved, "estimated")`:

1. Status outside 200-299. The stop does not depend on `complete`. It is `provider` for: every 402; a 429 with `error.details.error_code` equal to `enforced_spend_limit_reached`; a 400 whose `error.message` starts with one of the two texts in D6. For 400 and 429, the received body must parse in full and have no encoding, otherwise there is no stop. If `complete`, the charge is 0, `known`, `http_error`, otherwise it is `full`, `incomplete`.
2. `content_encoding` other than absent, empty or `identity`: `full`, `encoding`.
3. The location is `us` in **any** `usage` seen so far, even if the response is incomplete or wrong in another way: `estimated`, `us_location`, stop `overcharge`. The amount is the ceiling of 1.1 x the larger of `reserved` and the list price (only if `usage`, its cache split and, for a stream, the `output_tokens` of a delta are all valid by the rules below; otherwise `Charge.usage` is None). Accepted limit: `us` cannot be seen after a parse error or limit, or in a JSON body that cannot be parsed.
4. `full` with the first reason that applies: `too_large`; `error_event`; `incomplete` (`complete` is false, the body cannot be parsed, or a parse error, or a stream does not have exactly one `message_start`, at least one `message_delta`, all of them after it, and then exactly one `message_stop` as its last event; `ping` events may come anywhere); `model`; `usage`; `location`; `server_tool`; `iterations`; `cache_split`.
5. The list price, `known`, `ok`. If it is above `reserved`, the reason and the stop are `overcharge`, and the amount is the list price.

**Details:**

- **Usage of a stream:** a `message_delta` before `message_start` is `incomplete`, but its location still counts for row 3. Start from `message_start.message.usage`. Each non-null field of a `message_delta.usage` replaces the earlier one as a whole, nested objects included. A `message_delta` without `usage`, or with a null one, changes nothing. If it is neither null nor an object, the reason is `usage`. At least one delta must have a valid `output_tokens` (otherwise `usage`), because `message_start` has only the first count. A JSON response uses its `usage`. The model is `message_start.message.model`, or `model`.
- **`usage`:** `input_tokens` and `output_tokens` are ints from 0 to 1,000,000,000. `cache_creation_input_tokens` and `cache_read_input_tokens` are too, or they are absent or null (then 0). `usage` is an object.
- **`model`:** it is not in `rules.response_ids`.
- **`location`:** `inference_geo` is absent, null or in `rules.locations`. An empty string is not allowed.
- **`server_tool`:** `server_tool_use` is absent, null, or an object in which every value is 0 or null.
- **`iterations`:** absent or null is fine. Otherwise it is a non-empty list of objects with the type `message` and valid counts by the rules above. Each of the four classes sums to its top-level count. The top-level counts are priced once.
- **`cache_split`:** `cache_creation` may be absent or null only if there are no cache writes. If it is there, it must be an object. If the total or any of its values is not 0, then `ephemeral_5m_input_tokens` and `ephemeral_1h_input_tokens` are both valid ints, add up to the total, and every other value is 0 or null. If the total is 0, null counts as 0 everywhere in the split. So a split without a matching total is never priced as 0.
- **List price:** `input * p + output * o + read * c + w5m * p * 1.25 + w1h * p * 2`. Long prices apply if the model has a long tier and input, reads and writes together are above its threshold. Unlike in `reservation`, these are exactly the tier's prices, as in `message_cost_usd`.
- `Charge.usage` has exactly the keys `input`, `output`, `cache_read`, `cache_write_5m` and `cache_write_1h`. It is set if the list price was calculated. `error_event` is set whatever the reason is, but an `error` event after a parse error or limit cannot be seen. This limit is accepted: D6 row 6 then sees an incomplete response, which counts as a transport failure.

- [ ] **Step 1: Write the failing tests.**

| Test | Asserts |
|---|---|
| `test_a_stream_and_a_json_body_cost_the_same` | Sonnet 5.5 with 1,000 input, 100 output, 2,000 read, 300 five-minute and 400 one-hour tokens: `2_000 + 1_000 + 200 + 750 + 1_600 == 5_550`, with the exact `usage` |
| `test_each_row` (one case per row and per reason, with the smallest change) | the exact `Charge`; the corrected response is `ok` |
| `test_the_first_row_wins` | for each pair of neighbouring rows and reasons, a response with both has the first. `us` also wins over an error event, a missing end, a wrong model, invalid counts and `complete=False` |
| `test_merged_deltas` | several deltas replace fields; null and absent fields do not; nested objects are replaced as a whole; counts are never added |
| `test_us_location_amounts` | list price below, equal to and above `reserved`, and without a price: the ceiling of 1.1 x the larger one |
| `test_overcharge` | a list price equal to `reserved` is `ok`; one micro-USD more has the stop and the real amount |
| `test_prices_agree_with_streamjson` | for 2,000 random valid usages (`random.Random(0)`) of Sonnet, Opus and Haiku 5.5, on both sides of the long threshold: with counts up to 10,000,000: within one micro-USD of `message_cost_usd * 1e6`. With counts up to 1,000,000,000: equal to the ceiling calculated with `Fraction` |
| `test_the_three_provider_stops` | each one; a normal 429, another 400 (also with the text later in its message), a 402 without a body, invalid JSON, `error` as a string or null, and an encoded body (a 402 still stops). With `complete=False`, each whole spending error still stops, with a `full`, `incomplete` charge; a cut-off 400 or 429 does not stop, and a cut-off 402 does |
| `test_every_split_gives_the_same_result` | for several streams (with `\n`, `\r\n`, `\r` and mixed endings, UTF-8 text, comments, several `data:` lines and a byte order mark): cut at every byte, byte by byte, and all at once, with the same `Charge`. The final released counts are also the same |
| `test_the_end_is_held_back` | in each of those cuts, `feed` never goes down, is never above the bytes fed, and ends exactly where the first final event starts, also for `error`, for a final event without `event:`, and with data after it. JSON bodies, errors and encoded streams keep exactly their last byte |
| `test_a_frozen_stream_stays_frozen` (parametrised) | invalid JSON, a repeated key, `NaN`, a missing or non-string `type`, an `event:` that differs from the `type` in both directions, an `event:` without data, and an event above the limit, each **before** and **in** a final event and followed by a valid one: nothing from the bad event on is released, whatever follows; the charge is `full` |
| `test_ordinary_events_are_released_at_once` | a whole ordinary event is released in the call that completes it, also after `\r`; a stream without a final event releases all its whole events, and its charge is `incomplete` |
| `test_repeated_event_lines` | `ping` then `message_stop` (with the type `message_stop`) is final; the other way round (with the type `ping`) is ordinary; `event:` after `data:` counts too |
| `test_an_unfinished_event_at_the_end` | a whole `message_stop` without its empty line is `incomplete`, and it is not released |
| `test_text_that_looks_like_an_event_is_not_one` | `event: message_stop`, blank lines and `data:` inside a JSON string of a delta change nothing |
| `test_too_large_responses_free_their_memory` | with small limits: `too_large`, the buffers stay empty for more data; a stream is frozen, and a JSON body keeps only its last byte |
| `test_missing_usage_is_never_cheap` | no delta usage, a null one, one without `output_tokens`, and one that is a list, with a valid `message_start`: `full`, `usage`. A split of 5 with a total of 0, null or absent, an unknown third value, and a split that is a list: `full`, `cache_split`. A total of 0 with a split of zeros and nulls is `ok`. A stream with `us` in `message_start` that then breaks off has no `usage` and costs 1.1 x `reserved` |
| `test_stream_edges` | a delta before `message_start` (also with `us`), a comment or half a line after `message_stop`, invalid UTF-8 in a comment (ordinary) and in `data:` and `event:` (parse errors), and a `\r\n` split at the very end (`ok`) |
| `test_parser_resource_errors` | `RecursionError` and `MemoryError` from `json.loads`, and `MemoryError` while buffering: a 2xx stream is frozen, a JSON body keeps its last byte, and both are `full`, `incomplete`. A complete 400 costs 0 without a stop |
| `test_error_event_is_reported` | it is true with `us_location` and with `error_event`, and false after an earlier parse error |
| `test_parsing_is_linear` | counted, not timed: 10,000 single-byte calls within one event look at no more than 5 x its bytes (a counting `bytearray` subclass or a counter in the scanner) |
| `test_hostile_responses_never_raise` | 3,000 random changes (`random.Random(0)`) of valid streams and bodies, each with every status in {200, 206, 400, 402, 429, 500}, with random cuts, and with `json.loads` replaced to raise `RecursionError` and `MemoryError`: always a `Charge` with `amount >= 0`. An `estimated` charge is at least `reserved`, and a charge above `reserved` has the stop `overcharge` |
| `test_a_charge_fits_the_journal` | for every `Charge` of `test_each_row`, and for a response with every count at 1,000,000,000 with each of these three models, the matching `settle` record passes `bench.budget.check_shape`. 1,000,000,001 is `usage` |
| `test_finish_and_feed_are_used_correctly` | a second `finish`, and `feed` after `finish`, raise `RuntimeError` |
| `test_imports_stay_small` | in a new process, both modules together load none of `bench.ledger`, `quota`, `cli`, `pilot`, `backends`, `budget` and `budget_log` |

- [ ] **Step 2:** Run them: they fail because the module does not exist.
- [ ] **Step 3:** Implement Task 3.
- [ ] **Step 4:** Run the tests, lint, format and types: all pass.

### Task 3a: Content types, references, speed and tier

Added after the code review. Where it differs from Tasks 1-3, this task is right. Sources (read
2026-11-30): the docs pages on mid-conversation system messages (tool changes), the tool search
tool, fast mode and the Messages API reference. In short:

- With the beta header `inline-tools-2026-09-15`, a `role: "system"` message can hold
  `{"type": "tool_addition", "tool": {"type": "tool_definition", "definition": {...}}}`. The
  definition is any entry of `tools`, server tools included. `tool_addition` and `tool_removal` can
  also hold `{"type": "tool_reference", "name": ...}`, `mcp_tool_reference` or
  `mcp_toolset_reference`.
- `tool_reference` blocks (with `tool_name`) in a `tool_result` load the definitions of deferred
  tools, and these "count as input tokens like any other tool definition". The docs give no limit on
  references or repeats, and do not say whether repeats are billed again.
- `usage.speed` is `fast` or `standard`. Fast mode costs 2 times the standard price and also applies
  on top of the cache and location factors. `usage.service_tier` is `standard`, `priority`, `batch`
  or null.

**Files:** Modify `bench/proxy_policy.py`, `bench/proxy_meter.py` and their two test files.

**Interfaces (changes):**

```python
# proxy_policy
Reason = Literal[..., "block"]
Policy.content_types: frozenset[str] | None  # None: record mode
Accepted.content_types: frozenset[str]
Accepted.expanded: int  # for `reservation`


def reservation(
    policy, model, *, body_bytes: int, expanded: int, media: bool, max_tokens: int
) -> int: ...


# proxy_meter
ChargeReason = Literal[..., "fast_speed", "speed", "tier"]
```

**Policy.** Each stage needs the list `content_types`, with the same name rules as `tool_types`. It
is part of the resolved policy and its hash. It is `PolicyError` if it has `tool_definition` or a
type that starts with `mcp_` or `compact`. The list comes from record mode (R1) **and** from a required review, because a fake API cannot
show every type that a real response makes the client send back. Before check mode, the reviewer
goes through the types that the API returns or client tools create (at least `thinking`,
`redacted_thinking`, `image`, `document`, `tool_reference`, and nested types such as the `direct`
of a `caller`), and lists each one that the client can send and that is safe. A type is safe if it
cannot add a tool that is not in `tools`, and if the reservation covers its cost. `tool_reference`
is safe, because it only loads tools from `tools` and `expanded` covers its cost.

**Body check.** These rules extend the content search of rule 6, so they do not run for
`count_tokens`, which gives `content_types` empty and `expanded` 0. The search visits the same
objects as before, with one exception (below).

1. `block` comes before `source`: the whole content is searched for both, and then `block` wins.
2. For each visited object except an object that is itself the value of a `source` key (objects in a `source` **list** are checked as usual): if `type` is there, it must be a
   string (in both modes). In a stage, it must be in `content_types`. An object without `type` is
   accepted, but the **value** of a key `tool`, if it is an object, must have a string `type` (in
   both modes). So an inline definition never gets past the list by leaving out its type. Anything
   else is `block`. `cache_control` objects and the like need their types (`ephemeral`) on the list
   too. An object under `source` keeps its own rule, also if it is found in an unusual place, and
   the objects **inside** it are checked as usual.
3. In record mode, all string types are accepted and written down in `Accepted.content_types` (long
   names as for the other fields). This includes the types that can never be put on the list,
   because the fake upstream costs nothing. Record mode does not search the value of `definition`
   in an object with the type `tool_definition`, so the reason is never a misleading `source`. A
   stage refuses this type anyway. If record mode shows `tool_definition` in normal traffic, D3
   must change before that stage can run.
4. `expanded` is the number of visited objects whose type is `tool_reference` times the largest
   `len(json.dumps(tool))` (ASCII, default separators) of the entries in `tools`, or 0 if `tools` is absent or empty. This assumes that the API does not keep the original spelling of numbers and the whitespace of a definition. If it does, a definition can be larger than this (an accepted limit, like one token per byte). If there is a reference and any entry has a type other than `custom`, `expanded` is
   `MAX_CTX`, because the definition of such a tool is not in the body.

**Reservation.** `input_bound = CTX if media else min(body_bytes + expanded + 20_000, CTX)`.
`expanded` must be an int of at least 0, like `body_bytes`. `M` does not change.

**Meter.** "Every usage read" means the usage of a JSON body. For a stream, it means a `usage`
object at the top of **any** event and in its `message`, also in events that are out of order. It also means every object in the `iterations` list of such a usage, when it is read, so before the merge. The three values below are checked in every usage read, and the merge never hides one:

- `inference_geo` `us` and `speed` `fast` are premiums. Row 3 applies if one was seen. The factor is 1.1 for `us`, 2 for `fast`, and 2.2 for both, also if they were seen in different usages, in either order. The amount is the ceiling of the factor x the
  larger of `reserved` and the list price (if it can be calculated, as before), rounded once. The
  cost is `estimated`, the stop is `overcharge`, and the reason is `us_location` if `us` was seen,
  otherwise `fast_speed`. The fallback for resource errors in `finish` uses the same factor. A
  `fast` response ends the campaign, like `us`: the request never asks for it, so a basic
  assumption about the price is wrong.
- Any other `inference_geo` that is not absent, null or in `rules.locations`: `location`.
- Any other `speed` that is not absent, null or `standard`: `speed`. A `service_tier` that is not
  absent, null or `standard`: `tier`. All three are `full` without a stop. In row 4, the order is
  `model`, `usage`, `location`, `speed`, `tier`, `server_tool`, `iterations`, `cache_split`.
- `Charge.usage` and the other rules do not change.

- [ ] **Step 1: Write the failing tests** (the existing ones get the new list and parameter).

| Test | Asserts |
|---|---|
| `test_policy_errors`, `test_a_valid_stage_policy`, `test_the_hash_covers_only_the_resolved_policy`, `test_record_policy`, `test_the_limits_themselves_are_valid` | also cover `content_types`, with each never-allowed type and prefix |
| `test_inline_tool_definitions_are_refused` | `web_search_20260318`, a custom tool and an MCP toolset, each defined in `tool_addition` in a system message, a user message, `system`, a `tool_result` and a document's content: `block` in a stage, also with `tool_addition` and `tool_reference` on the list; a `tool` object without a type or with a list as its type: `block` in both modes; a `tool_addition` and a `tool_removal` with a listed `tool_reference` are accepted |
| `test_content_types` | one unlisted type at each place of the content is `block`, and the same body with it on the list is accepted; `cache_control` needs `ephemeral`; a type that is null, a number, a list or an object is `block` in both modes; an object without a type is accepted; types in `tools`, in a tool call's `input` and in `source` objects are not content types, but those of objects inside a `source` are, and those in a `source` list too |
| `test_the_first_reason_wins` | also `edit`, `block`, `source`, `max_tokens` in this order |
| `test_block_comes_before_source` | in both orders within the body, and at different depths |
| `test_record_mode_accepts_and_records_the_rest` | also all content types, `tool_definition` and `mcp_tool_reference` included. A definition whose schema has the properties `source` and `type` (`image`) is accepted and changes nothing, but `definition` in an object of another type is searched as usual |
| `test_references_expand` | 0, 1, 2 and 40 references (also the same name again, nested ones, and ones in `tool_addition`), two tools of different sizes, non-ASCII text (counted as ASCII escapes), `tools` absent or empty, and a typed tool (`MAX_CTX`); a `custom` type is not a typed tool. A reference in a tool call's `input` does not count |
| `test_reservation_values`, `test_nothing_reserves_more_than_m`, `test_reservation_caller_errors` | also with `expanded`: exact values, at the `CTX` limit and one below it, and -1, a bool and a float are `ValueError` |
| `test_hostile_bytes_only_raise_body_refused` | also pieces with the new types; `expanded` is used for the reservation |
| `test_count_tokens` | unlisted types and inline definitions are accepted; `content_types` is empty and `expanded` is 0 |
| `test_long_names`, `test_reasons_hold_no_content` | also for content types and `block` |
| `test_each_row`, `test_the_first_row_wins` | also `speed`, `tier` and `fast_speed`: each other string, a number, a bool, a list and an object; `standard` and null are `ok`; the new order |
| `test_premium_amounts` (replaces `test_us_location_amounts`) | `us`, `fast` and both, for a list price below, equal to and above `reserved`, and without a price: the ceiling of 1.1, 2 and 2.2 times the larger one, rounded once (an amount where rounding twice would differ); also in the resource error fallback, and with `us` and `fast` in different usages, in both orders |
| `test_a_later_value_never_hides_an_earlier_one` | for each of the three values: a bad one in `message_start`, in an early delta, in the usage and the `message.usage` of a `ping`, in an entry of `iterations` (which a later delta replaces) and in the first of two deltas, followed by a good one: the same reason as without the good one. Also in an event after `message_stop` for `us` and `fast`, and with a parse error after them. An entry of `iterations` in a JSON body counts too |

- [ ] **Step 2:** Run them: the new ones fail. **Step 3:** Implement Task 3a. **Step 4:** Run both
  test files, the perf test, lint, format and types: all pass.

### Task 4: Checks, review and push

- [ ] **Step 1:** Change every condition in both modules once (policy loading, body checks, `scan`, `feed` and its stream parser, `finish`, pricing, and every helper), one at a time, in a copy (as in part 1). Each change must fail a test, or the review log explains why it has no effect.
- [ ] **Step 2:** Run `drift-checker` and `code-review`. Fix every real finding, with a failing test first where one is possible.
- [ ] **Step 3:** Update `bench/README.md` and `MEMORY.md`. 
- [ ] **Step 4:** Make a detached git worktree of `HEAD` (equal to `origin/main`) and copy exactly these files into it: `tests/perf/test_proxy_scan.py`, `bench/proxy_policy.py`, `bench/proxy_meter.py`, `bench/data/proxy_policy.toml`, `tests/bench/test_proxy_policy.py`, `tests/bench/test_proxy_meter.py`, `bench/README.md`, `MEMORY.md`, and this plan and the spec if they changed. Run the full check set there, with a script that stops at the first failure. Check that the files still have the same checksums. Commit them **in the worktree** as `feat(bench): policy, reservations and charges of the E4 proxy`. In the main checkout, run `git reset <commit>` (mixed, so no file changes), check that its files did not change, `git push origin main`, and remove the worktree. Check CI; cancelled jobs are rerun and never counted as passed.

## Review log

- **Review 1** (2 blockers, 9 majors, 9 minors). All were accepted:
  - **Blockers.** 1: only whole, checked events are released, and a stream is frozen at the first
    final event or error. 2: the search covers only content, never tool definitions or inputs.
  - **Majors.** 3: limited token counts. 4: the refused model id in record mode. 5: exact price keys.
    6: every event is parsed, so a wrong type is found before any byte is released. 7: a delta must
    give `output_tokens`. 8: a split without a matching total is unclear. 9: stops do not depend
    on `complete`. 10: the spec is corrected first (below). 11: part 1 first, the files, and how
    they are frozen.
  - **Minors.** 12 count ranges; 13 `M`; 14 encoded streams; 15 policy checks; 16 body results; 17
    `error_event`; 18 one strict parser; 19 sources; 20 the perf marker.
  - **Spec corrections:** what counts as content, `compaction` and the edits in
    `context_management` (D3); whole events and frozen streams (D4); exact prices, the larger price
    above a threshold, the needed `output_tokens`, the cache split, count limits, the order of
    `encoding` and `us`, and stops of incomplete errors (D5); the module names (D1, D9).

- **Review 2** (no blockers, 4 majors, 12 minors). The condition below is met. All findings were
  accepted and fixed before Task 1, and the fixes have had a self-review only:
  - **Majors.** 1: `count_tokens` runs only rules 1-4, as in D3. 2: only string types are collected.
    3: `max_output` is the standard limit. 4: a complete non-2xx response costs 0; for 2xx, errors
    of the parser are `incomplete`.
  - **Minors.** 5 and 6 pricing and limits for `us` (the spec lists them too); 7 nulls in the split; 8 stream edges;
    9 long names; 10 `strict_json` and the import direction; 11 possessive matching; 12 the perf test;
    13 all conditions in both modules; 14 long prices of 0; 15 synthetic policies; 16 part 1 first, and
    the push steps.

- **Drift check** (Tasks 1-3): four code findings, each fixed after a failing test: price products
  outside the local decimal context, resource errors in `finish`, an invalid `event:` value that is
  replaced later, and names that look like a hash. Weaker tests were strengthened, except for the
  check that `raw` is unchanged (`bytes` cannot change). The spec and plan wording was corrected.
- **One change at a time** (671 changes, 29 not noticed): the real gaps got tests, and four pieces
  of redundant code were removed. After the drift fixes: 674 changes, 8 not noticed. None of them
  changes a result: `stage not in STAGES` (the file allows no other section), the surrogate
  pre-check (only speed), `match` and `not match` in `scan` (the pattern always matches; needed for
  types), `_frozen` in `_give_up` (nothing is parsed after it), and three checks for None that
  another condition already covers (needed for types).
- **Code review** (4 important findings, 1 nit; all accepted): the official docs confirm that a
  message can define tools, and that definitions loaded by references are billed as input. They do
  not say how repeats are billed. Task 3a has the new rules.

This plan must pass a cold review without blockers before Task 1 starts. Task 3a was added later
and must pass one of its own before its code is written.

- **Review of Task 3a** (no blockers, 2 majors, 7 minors). All were accepted and fixed before its
  code, with a self-review only:
  - **Majors.** 1: a required review of the types that a fake API cannot show. 2: the entries of
    `iterations` are checked too.
  - **Minors.** 3 and 4 premiums from different usages and the places where a usage is read; 5
    empty `tools`; 6 the assumption about number spelling (recorded, not changed); 7 `source` lists;
    8 the order of `edit` and `block`; 9 record mode also writes down the largest `expanded`.
- **One change at a time, with Task 3a** (742 changes): the same 8 as above were not noticed, and
  none in the new rules. Task 3a's code had no drift check or code review of its own, only a
  self-review. The last cold review of the whole implementation covers it.
