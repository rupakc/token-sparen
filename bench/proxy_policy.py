"""What the E4 proxy accepts and reserves (plan ``2026-11-30-e4-proxy-rules.md``; spec
``2026-11-30-e4-credential-proxy.md``, D3 and D5). No sockets, locks or files but the policy.

`load_policy` reads one stage of the committed ``bench/data/proxy_policy.toml``; `record_policy`
needs only its ``[models]`` (rehearsal in record mode). `reservation` is what a request sets
aside, and no accepted request sets aside more than `Policy.max_reservation` (M).

Amounts are integer micro-USD. A list price in USD per million tokens equals micro-USD per
token, so amounts are exact decimals, rounded **up** once at the end. A model needs its exact
key in `PRICE_TABLE`: a prefix match could give a new model the price of an older one.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, Context, Decimal, localcontext
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

from bench.streamjson import PRICE_TABLE, ModelPrice

STAGES = ("screening", "confirmation")
RECORD = "record"
NEVER_FIELDS = frozenset(
    {"inference_geo", "mcp_servers", "container", "fallbacks", "thread", "compaction"}
)
NEEDED_FIELDS = frozenset({"model", "messages", "max_tokens"})
SERVER_TOOL_PREFIXES = (
    "web_search",
    "web_fetch",
    "code_execution",
    "tool_search",
    "mcp_toolset",
    "advisor",
)
COMPACTION_PREFIX = "compact"
DEFINITION = "tool_definition"  # a block can define any tool, server tools included
NEVER_CONTENT_PREFIXES = ("mcp_", COMPACTION_PREFIX)
MAX_CTX = 10_000_000
EXTRA_TOKENS = 20_000  # tokens that the API adds itself
_MODEL_ID = re.compile(r"claude-[a-z0-9-]+", re.ASCII)
_NAME = re.compile(r"[A-Za-z0-9._-]{1,100}", re.ASCII)


class PolicyError(ValueError):
    """The policy file is missing, malformed or breaks a rule."""


@dataclass(frozen=True)
class ModelRules:
    ctx: int
    max_output: int
    response_ids: frozenset[str]  # the model itself and its aliases
    locations: frozenset[str]  # inference_geo values at the standard price


@dataclass(frozen=True)
class Policy:
    model: str  # the stage model
    models: Mapping[str, ModelRules]  # every allowed model
    fields: frozenset[str] | None  # None (record mode): all except NEVER_FIELDS
    tool_types: frozenset[str] | None  # None (record mode): all
    content_types: frozenset[str] | None  # None (record mode): all
    context_edits: frozenset[str] | None  # None (record mode): all except compaction
    sha256: str  # of the resolved policy
    max_reservation: int  # M


# --- prices -----------------------------------------------------------------------------------


def exact(price: float) -> Decimal:
    """The price as it is written in the table, not as its binary float."""
    return Decimal(str(price))


def ceil_sum(*products: tuple[int | Decimal, ...]) -> int:
    """The exact sum of products (for example tokens x price), rounded up once. All arithmetic
    is done here, because the decimal context of the caller may round."""
    with localcontext(Context(prec=60)):
        total = sum((Decimal(math.prod(factors)) for factors in products), Decimal(0))
        return int(total.to_integral_value(rounding=ROUND_CEILING))


def reservation(
    policy: Policy,
    model: str,
    *,
    body_bytes: int,
    expanded: int,
    media: bool,
    max_tokens: int,
) -> int:
    """What a request sets aside: at most one token per byte of the body and of the definitions
    that the API adds for references (``expanded``), all of them written to the dearest cache,
    and the whole ``max_tokens``. Media tokens do not depend on the encoded size,
    so media counts as a full context window. ``ValueError`` is a caller error."""
    rules = policy.models.get(model)
    if rules is None or any(type(n) is not int for n in (body_bytes, expanded, max_tokens)):
        raise ValueError("reservation needs an allowed model and integer sizes")
    if body_bytes < 0 or expanded < 0 or not 1 <= max_tokens <= rules.max_output:
        raise ValueError("a size of the reservation is out of range")
    return _reserve(PRICE_TABLE[model], rules, body_bytes + expanded, media, max_tokens)


def _reserve(
    price: ModelPrice, rules: ModelRules, input_bytes: int, media: bool, max_tokens: int
) -> int:
    bound = rules.ctx if media else min(input_bytes + EXTRA_TOKENS, rules.ctx)
    inp, out = exact(price.input), exact(price.output)
    if price.long_threshold is not None and bound > price.long_threshold:
        # the larger price, so that a larger request never reserves less
        inp, out = max(inp, exact(price.long_input)), max(out, exact(price.long_output))
    return ceil_sum((2 * bound, inp), (max_tokens, out))


# --- the policy file --------------------------------------------------------------------------


def _table(value: Any, what: str, keys: frozenset[str] | None = None) -> dict[str, Any]:
    """``value`` as a table, with exactly ``keys`` if given."""
    if not isinstance(value, dict) or (keys is not None and value.keys() != keys):
        raise PolicyError(f"{what}: not a table with the right keys")
    return value


def _names(value: Any, what: str) -> frozenset[str]:
    """A list of different, valid names."""
    if not isinstance(value, list) or not all(
        isinstance(v, str) and _NAME.fullmatch(v) for v in value
    ):
        raise PolicyError(f"{what}: not a list of valid names")
    if len(set(value)) != len(value):
        raise PolicyError(f"{what}: a value is repeated")
    return frozenset(value)


def _limit(value: Any, high: int, what: str) -> int:
    if type(value) is not int or not 1 <= value <= high:
        raise PolicyError(f"{what}: not an integer from 1 to {high}")
    return value


def _check_price(model: str) -> None:
    price = PRICE_TABLE.get(model)
    if price is None:
        raise PolicyError(f"{model}: no exact entry in the price table")
    rates = [price.input, price.output, price.cache_read]
    if price.long_threshold is not None:
        rates += [price.long_input, price.long_output, price.long_cache_read]
    if not all(rate > 0 for rate in rates):
        raise PolicyError(f"{model}: a price is not above 0")


def _rules(
    models: Mapping[str, Any], model: str, aliases: frozenset[str], locations: frozenset[str]
) -> ModelRules:
    if not _MODEL_ID.fullmatch(model) or model not in models:
        raise PolicyError("an allowed model is not a valid id with an entry in models")
    entry = _table(models[model], model, frozenset({"ctx", "max_output"}))
    ctx = _limit(entry["ctx"], MAX_CTX, f"{model}: ctx")
    max_output = _limit(entry["max_output"], ctx, f"{model}: max_output")
    _check_price(model)
    if model in aliases:
        raise PolicyError(f"{model}: is its own alias")
    if "global" not in locations or "us" in locations:
        raise PolicyError(f"{model}: locations need global and never us")
    return ModelRules(ctx, max_output, aliases | {model}, locations)


def _read(path: Path) -> dict[str, Any]:
    try:
        doc = tomllib.loads(path.read_bytes().decode("utf-8"))
    except (OSError, ValueError, RecursionError) as exc:  # bad TOML and UTF-8 are ValueErrors
        raise PolicyError(f"cannot read the policy file: {type(exc).__name__}") from None
    if not {"models"} <= doc.keys() <= {"models", *STAGES}:
        raise PolicyError("the policy file has missing or unknown top-level keys")
    _table(doc["models"], "models")
    return doc


def _resolve(
    name: str,
    model: str,
    rules: dict[str, ModelRules],
    lists: Mapping[str, frozenset[str]] | None,
) -> Policy:
    resolved = {
        "stage": name,
        "model": model,
        "lists": None if lists is None else {k: sorted(v) for k, v in lists.items()},
        "models": {
            m: [r.ctx, r.max_output, sorted(r.response_ids), sorted(r.locations)]
            for m, r in rules.items()
        },
    }
    text = json.dumps(resolved, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return Policy(
        model=model,
        models=MappingProxyType(rules),
        fields=None if lists is None else lists["fields"],
        tool_types=None if lists is None else lists["tool_types"],
        content_types=None if lists is None else lists["content_types"],
        context_edits=None if lists is None else lists["context_edits"],
        sha256=hashlib.sha256(text.encode("ascii")).hexdigest(),
        max_reservation=max(
            _reserve(PRICE_TABLE[m], r, 0, True, r.max_output) for m, r in rules.items()
        ),
    )


def load_policy(path: Path, stage: str) -> Policy:
    """The resolved policy of ``stage``; other sections and unused models are not checked."""
    doc = _read(path)
    if stage not in STAGES or stage not in doc:
        raise PolicyError("the policy file has no such stage")
    list_keys = ("fields", "tool_types", "content_types", "context_edits")
    section = _table(doc[stage], stage, frozenset({"model", *list_keys, "aliases", "locations"}))
    lists = {key: _names(section[key], f"{stage}: {key}") for key in list_keys}
    if not NEEDED_FIELDS <= lists["fields"] or lists["fields"] & NEVER_FIELDS:
        raise PolicyError(f"{stage}: fields lacks a needed field or has a forbidden one")
    if any(t == "custom" or t.startswith(SERVER_TOOL_PREFIXES) for t in lists["tool_types"]):
        raise PolicyError(f"{stage}: tool_types has custom or a server tool")
    if any(e.startswith(COMPACTION_PREFIX) for e in lists["context_edits"]):
        raise PolicyError(f"{stage}: context_edits has compaction")
    if any(t == DEFINITION or t.startswith(NEVER_CONTENT_PREFIXES) for t in lists["content_types"]):
        raise PolicyError(f"{stage}: content_types has a type that is never allowed")
    aliases = _table(section["aliases"], f"{stage}: aliases")
    locations = _table(section["locations"], f"{stage}: locations", frozenset(aliases))
    rules = {
        m: _rules(
            doc["models"], m, _names(aliases[m], "aliases"), _names(locations[m], "locations")
        )
        for m in aliases
    }
    model = section["model"]
    if not isinstance(model, str) or model not in rules:
        raise PolicyError(f"{stage}: the stage model is not allowed")
    if len(frozenset[str]().union(*(r.response_ids for r in rules.values()))) != sum(
        len(r.response_ids) for r in rules.values()
    ):
        raise PolicyError(f"{stage}: one response id belongs to two models")
    return _resolve(stage, model, rules, lists)


def record_policy(path: Path, model: str) -> Policy:
    """Record mode: every model in ``[models]``, and no lists."""
    models = _read(path)["models"]
    rules = {m: _rules(models, m, frozenset(), frozenset({"global"})) for m in models}
    if model not in rules:
        raise PolicyError("the model has no entry in models")
    return _resolve(RECORD, model, rules, None)


# --- strict JSON ------------------------------------------------------------------------------

MAX_BODY = 32 * 1024 * 1024
MAX_DEPTH = 64
MAX_STRUCTURE = 1_000_000
MAX_NAME = 100
HASHED = "sha256:"
# an escape that could be half of a surrogate pair; only then is the result checked
_SURROGATE = re.compile(rb"\\u[dD][89a-fA-F]")


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError
    return out


def _finite(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError
    return value


def _no_constant(_text: str) -> Any:
    raise ValueError


def strict_json(raw: bytes) -> Any:
    """Parse UTF-8 JSON without duplicate keys, non-finite numbers or lone surrogates. Every
    error is a bare ``ValueError("parse")``: parser messages can quote the content."""
    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_pairs,
            parse_float=_finite,
            parse_constant=_no_constant,
        )
        if _SURROGATE.search(raw):
            json.dumps(value, ensure_ascii=False).encode("utf-8")
        return value
    except (ValueError, RecursionError, MemoryError):
        pass
    raise ValueError("parse")  # outside the handler, so that it has no context


# --- request bodies ---------------------------------------------------------------------------

Reason = Literal[
    "parse",
    "size",
    "field",
    "model",
    "max_tokens",
    "tool",
    "edit",
    "speed",
    "tier",
    "source",
    "block",
]
_SOURCE_TYPES = frozenset({"base64", "text", "content"})
_MEDIA_TYPES = frozenset({"image", "document"})
_TIERS = ("auto", "standard_only")
# Everything up to the next structure character, the end, or a quote that starts no complete
# string. Possessive, so nothing is tried twice; it always matches.
_NEXT = re.compile(
    rb'(?:[^"\[\]{},]++|"(?:[^"\\]++|\\.)*+")*+([\[\]{},"]|\Z)',
    re.DOTALL,
)


class BodyRefused(ValueError):
    """A body that is not forwarded. It holds no content but, in record mode, a model id."""

    def __init__(self, reason: Reason, model: str | None = None) -> None:
        super().__init__(reason)
        self.reason: Reason = reason
        self.model = model


@dataclass(frozen=True)
class Accepted:
    model: str
    max_tokens: int | None  # None for count_tokens
    media: bool
    fields: frozenset[str]
    tool_types: frozenset[str]  # every typed tool, server tools included
    context_edits: frozenset[str]
    content_types: frozenset[str]
    expanded: int  # for `reservation`


@dataclass
class _Content:
    media: bool = False
    types: set[str] = field(default_factory=set)
    references: int = 0


def scan(raw: bytes) -> None:
    """Check depth and size of the structure in linear time, before the parser runs."""
    closing: list[bytes] = []
    count = pos = 0
    while True:
        match = _NEXT.match(raw, pos)
        char = match[1] if match else b'"'
        if not match or char == b'"':
            raise BodyRefused("parse")
        if not char:
            break
        pos = match.end()
        count += 1
        if count > MAX_STRUCTURE:
            raise BodyRefused("size")
        if char in (b"[", b"{"):
            closing.append(b"]" if char == b"[" else b"}")
            if len(closing) > MAX_DEPTH:
                raise BodyRefused("size")
        elif char != b"," and (not closing or closing.pop() != char):
            raise BodyRefused("parse")
    if closing:
        raise BodyRefused("parse")


def check_body(policy: Policy, raw: bytes, *, count_tokens: bool) -> Accepted:
    """Accept a body or raise `BodyRefused` with the first reason (the plan has the order)."""
    try:
        return _check_body(policy, raw, count_tokens)
    except (RecursionError, MemoryError):
        pass
    raise BodyRefused("parse")


def _parse(raw: bytes) -> dict[str, Any]:
    try:
        doc = strict_json(raw)
    except ValueError:
        doc = None
    if not isinstance(doc, dict):
        raise BodyRefused("parse")
    return doc


def _check_body(policy: Policy, raw: bytes, count_tokens: bool) -> Accepted:
    if len(raw) > MAX_BODY:
        raise BodyRefused("size")
    scan(raw)
    doc = _parse(raw)
    _check_fields(policy, doc)
    model = _check_model(policy, doc)
    tools = [tool["type"] for tool in doc.get("tools", []) if "type" in tool]
    edits: list[str] = []
    content = _Content()
    max_tokens: int | None = None
    if not count_tokens:
        edits = _check_edits(policy, doc)
        content = _search(policy, [doc.get("system"), doc["messages"]])
        max_tokens = _check_sampling(policy, policy.models[model], doc, tools)
    return Accepted(
        model=model,
        max_tokens=max_tokens,
        media=content.media,
        fields=short_names(doc),
        tool_types=short_names(t for t in tools if isinstance(t, str)),
        context_edits=short_names(edits),
        content_types=short_names(content.types),
        expanded=_expanded(doc.get("tools", []), content.references),
    )


def short_names(names: Iterable[str]) -> frozenset[str]:
    """The names; a long one becomes a short hash, because records have a size limit. So does
    one that looks like such a hash, so that different names stay different."""
    return frozenset(
        n
        if len(n) <= MAX_NAME and not n.startswith(HASHED)
        else HASHED + hashlib.sha256(n.encode()).hexdigest()[:16]
        for n in names
    )


def _check_fields(policy: Policy, doc: dict[str, Any]) -> None:
    tools = doc.get("tools", [])
    if (
        doc.keys() & NEVER_FIELDS
        or (policy.fields is not None and not doc.keys() <= policy.fields)
        or not isinstance(doc.get("messages"), list)
        or not isinstance(doc.get("system", ""), str | list)
        or not isinstance(tools, list)
        or not all(isinstance(tool, dict) for tool in tools)
        or not isinstance(doc.get("context_management"), dict | None)
    ):
        raise BodyRefused("field")


def _check_model(policy: Policy, doc: dict[str, Any]) -> str:
    model = doc.get("model")
    if isinstance(model, str):
        if model in policy.models:
            return model
        if policy.fields is None and len(model) <= MAX_NAME and _MODEL_ID.fullmatch(model):
            raise BodyRefused("model", model)
    raise BodyRefused("model")


def _check_edits(policy: Policy, doc: dict[str, Any]) -> list[str]:
    management = doc.get("context_management") or {}
    edits = management.get("edits", [])
    if not management.keys() <= {"edits"} or not isinstance(edits, list):
        raise BodyRefused("edit")
    types: list[str] = []
    for edit in edits:
        kind = edit.get("type") if isinstance(edit, dict) else None
        if (
            not isinstance(kind, str)
            or kind.startswith(COMPACTION_PREFIX)
            or (policy.context_edits is not None and kind not in policy.context_edits)
        ):
            raise BodyRefused("edit")
        types.append(kind)
    return types


def _search(policy: Policy, content: list[Any]) -> _Content:
    """Refuse objects with a type that is not on the list, because a block can switch on a
    feature, and then sources that the API would fetch. The ``input`` of a tool call is plain
    data, and tool definitions are not content."""
    found = _Content()
    bad_source = False
    todo = [(item, False) for item in content]  # with: is it the value of a `source` key?
    while todo:
        item, is_source = todo.pop()
        if isinstance(item, list):
            todo.extend((value, False) for value in item)
        elif isinstance(item, dict):
            kind = item.get("type")
            if not is_source and "type" in item:
                found.types.add(_checked_type(policy, kind))
            tool = item.get("tool")
            if isinstance(tool, dict) and not isinstance(tool.get("type"), str):
                raise BodyRefused("block")  # the API might read it as a definition
            source = item.get("source")
            if isinstance(source, dict):
                source_type = source.get("type")
                if not isinstance(source_type, str) or source_type not in _SOURCE_TYPES:
                    bad_source = True
                found.media = found.media or source_type == "base64"
            skip = None
            if isinstance(kind, str):
                found.media = found.media or kind in _MEDIA_TYPES
                found.references += kind == "tool_reference"
                if kind.endswith("tool_use"):
                    skip = "input"
                elif kind == DEFINITION:  # only in record mode; a stage has refused it
                    skip = "definition"
            todo.extend((v, k == "source") for k, v in item.items() if k != skip)
    if bad_source:
        raise BodyRefused("source")
    return found


def _checked_type(policy: Policy, kind: Any) -> str:
    if not isinstance(kind, str) or (
        policy.content_types is not None and kind not in policy.content_types
    ):
        raise BodyRefused("block")
    return kind


def _expanded(tools: list[dict[str, Any]], references: int) -> int:
    """How much the API adds for references to tools: each one counts as the largest definition,
    because the docs do not say whether repeats are billed again."""
    if not references or not tools:
        return 0
    if any(tool.get("type", "custom") != "custom" for tool in tools):
        return MAX_CTX  # the definition of a typed tool is not in the body
    return references * max(len(json.dumps(tool)) for tool in tools)


def _check_sampling(
    policy: Policy, rules: ModelRules, doc: dict[str, Any], tools: list[Any]
) -> int:
    max_tokens = doc.get("max_tokens")
    if type(max_tokens) is not int or not 1 <= max_tokens <= rules.max_output:
        raise BodyRefused("max_tokens")
    for kind in tools:
        if not isinstance(kind, str) or not (
            kind == "custom" or policy.tool_types is None or kind in policy.tool_types
        ):
            raise BodyRefused("tool")
    if doc.get("speed", "standard") != "standard":
        raise BodyRefused("speed")
    if doc.get("service_tier", "auto") not in _TIERS:
        raise BodyRefused("tier")
    return max_tokens
