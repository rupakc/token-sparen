"""Charges and held-back bytes of the E4 proxy (plan 2026-11-30-e4-proxy-rules.md)."""

from __future__ import annotations

import itertools
import json
import math
import random
import subprocess
import sys
from decimal import Context, Inexact, localcontext
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from bench import budget
from bench import proxy_meter as pm
from bench import proxy_policy as pp
from bench.streamjson import PRICE_TABLE, message_cost_usd

SONNET, OPUS, HAIKU = "claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5"
SSE = "text/event-stream"
BIG = 1_000_000_000
RESERVED = 10_000
Doc = dict[str, Any]
DROP = object()

SPLIT = {"ephemeral_5m_input_tokens": 300, "ephemeral_1h_input_tokens": 400}
USAGE: Doc = {
    "input_tokens": 1_000,
    "output_tokens": 100,
    "cache_read_input_tokens": 2_000,
    "cache_creation_input_tokens": 700,
    "cache_creation": SPLIT,
}
PRICED = {
    "input": 1_000,
    "output": 100,
    "cache_read": 2_000,
    "cache_write_5m": 300,
    "cache_write_1h": 400,
}
LIST = 5_550
OK = pm.Charge(LIST, "known", "ok", PRICED, None, False)


def rules(model: str = SONNET) -> pp.ModelRules:
    return pp.ModelRules(1_000_000, 128_000, frozenset({model}), frozenset({"global"}))


def usage(**over: Any) -> Doc:
    return {k: v for k, v in (USAGE | over).items() if v is not DROP}


def meter(
    status: int = 200,
    ctype: str | None = SSE,
    encoding: str | None = None,
    reserved: int = RESERVED,
    model: str = SONNET,
) -> pm.Meter:
    return pm.Meter(
        rules(model),
        model,
        reserved,
        status=status,
        content_type=ctype,
        content_encoding=encoding,
    )


def run(raw: bytes, *, complete: bool = True, **kw: Any) -> pm.Charge:
    m = meter(**kw)
    m.feed(raw)
    return m.finish(complete=complete)


def js(doc: Any, **kw: Any) -> pm.Charge:
    raw = doc if isinstance(doc, bytes) else json.dumps(doc).encode()
    return run(raw, **({"ctype": "application/json"} | kw))


def message(**over: Any) -> Doc:
    doc = {"type": "message", "model": SONNET, "usage": USAGE} | over
    return {k: v for k, v in doc.items() if v is not DROP}


def ev(kind: str, eol: str = "\n", **fields: Any) -> bytes:
    data = json.dumps({"type": kind} | fields, ensure_ascii=False)
    return f"event: {kind}{eol}data: {data}{eol}{eol}".encode()


def start(use: Any = None, **over: Any) -> bytes:
    first = usage(output_tokens=1) if use is None else use
    return ev("message_start", message=message(usage=first, **over))


def delta(use: Any = None) -> bytes:
    fields: Doc = {"delta": {"stop_reason": "end_turn"}}
    if use is not DROP:
        fields["usage"] = {"output_tokens": 100} if use is None else use
    return ev("message_delta", **fields)


BLOCK = ev("content_block_delta", index=0, delta={"type": "text_delta", "text": "héllo 😀"})
PING, STOP = ev("ping"), ev("message_stop")
ERROR = ev("error", error={"type": "overloaded_error", "message": "x"})
GOOD = start() + PING + BLOCK + delta() + STOP


def full(reason: str, reserved: int = RESERVED, *, error: bool = False) -> pm.Charge:
    return pm.Charge(reserved, "estimated", reason, None, None, error)  # type: ignore[arg-type]


# --- known charges ----------------------------------------------------------------------------


def test_a_stream_and_a_json_body_cost_the_same() -> None:
    assert 2_000 + 1_000 + 200 + 750 + 1_600 == LIST
    assert run(GOOD) == js(message()) == OK


def test_the_content_type_and_encoding_headers() -> None:
    for ctype in (SSE, "Text/Event-Stream; charset=utf-8", " text/event-stream ;x=y"):
        for encoding in (None, "", "identity", " Identity "):
            assert run(GOOD, ctype=ctype, encoding=encoding) == OK
    for other in (None, "", "application/json", "text/event-streams"):
        assert run(GOOD, ctype=other) == full("incomplete")
        assert js(message(), ctype=other) == OK
    assert js(message()) == js(message(), status=299) == OK


def _iteration(**over: Any) -> Doc:
    return {"type": "message"} | usage(**over)


HALF = {
    "input_tokens": 500,
    "output_tokens": 50,
    "cache_read_input_tokens": 1_000,
    "cache_creation_input_tokens": 350,
}
COUNTS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)
BAD_COUNTS: list[Any] = [-1, True, 1.0, "1", [], {}, BIG + 1]

BAD_USAGE: list[tuple[str, Any]] = [
    *(("usage", v) for v in ([], "x", 1)),
    *(("usage", usage(**{k: v})) for k in COUNTS for v in BAD_COUNTS),
    *(("usage", usage(**{k: v})) for k in COUNTS[:2] for v in (DROP, None)),
    *(("location", usage(inference_geo=v)) for v in ("", "eu", "GLOBAL", 1, ["global"], {})),
    *(
        (name, usage(**{key: v}))
        for name, key in (("speed", "speed"), ("tier", "service_tier"))
        for v in ("", "turbo", "priority", "batch", "STANDARD", 0, 1, False, [], ["standard"], {})
    ),
    ("speed", usage(speed="auto")),
    ("tier", usage(service_tier="fast")),
    *(("server_tool", usage(server_tool_use=v)) for v in ([], 0, "x", False)),
    *(("server_tool", usage(server_tool_use={"a": v})) for v in (1, False, 0.0, "0", [])),
    *(("iterations", usage(iterations=v)) for v in ([], {}, 0, 5, True, "x", [1], [None])),
    ("iterations", usage(iterations=[_iteration(), _iteration()])),
    ("iterations", usage(iterations=[_iteration() | {"type": "compaction"}])),
    ("iterations", usage(iterations=[usage()])),
    *(("iterations", usage(iterations=[_iteration(**{k: USAGE[k] - 1})])) for k in COUNTS),
    *(("iterations", usage(iterations=[_iteration(**{k: True})])) for k in COUNTS),
    ("iterations", usage(iterations=[_iteration(input_tokens=DROP)])),
    *(("cache_split", usage(cache_creation=v)) for v in (DROP, None, [], {}, 700, "x")),
    *(("cache_split", usage(cache_creation=SPLIT | {k: None})) for k in SPLIT),
    *(("cache_split", usage(cache_creation=SPLIT | {k: SPLIT[k] + 1})) for k in SPLIT),
    *(("cache_split", usage(cache_creation={k: 700})) for k in SPLIT),
    *(("cache_split", usage(cache_creation=SPLIT | {"new": v})) for v in (1, False, "0", [])),
    *(
        ("cache_split", usage(cache_creation_input_tokens=t, cache_creation={k: 5}))
        for t in (0, None, DROP)
        for k in (*SPLIT, "new")
    ),
    (
        "cache_split",
        usage(
            cache_creation_input_tokens=0,
            cache_creation={"ephemeral_5m_input_tokens": 5, "ephemeral_1h_input_tokens": -5},
        ),
    ),
    ("cache_split", usage(cache_creation_input_tokens=0, cache_creation=[])),
    (
        "cache_split",
        usage(cache_creation={"ephemeral_5m_input_tokens": 701, "ephemeral_1h_input_tokens": -1}),
    ),
]

GOOD_USAGE: list[Doc] = [
    usage(inference_geo=None),
    usage(inference_geo="global"),
    usage(speed=None, service_tier=None),
    usage(speed="standard", service_tier="standard"),
    usage(server_tool_use=None),
    usage(server_tool_use={}),
    usage(server_tool_use={"web_search_requests": 0, "x": None}),
    usage(iterations=None),
    usage(iterations=[_iteration()]),
    usage(iterations=[{"type": "message"} | HALF, {"type": "message"} | HALF]),
    usage(cache_creation=SPLIT | {"new": 0, "other": None}),
]


@pytest.mark.parametrize("use", GOOD_USAGE)
def test_good_usage(use: Doc) -> None:
    assert js(message(usage=use)) == OK
    assert run(start(use) + delta() + STOP) == OK


# --- rows and reasons -------------------------------------------------------------------------

PROVIDER_400 = [
    "You have reached your specified API usage limits",
    "You have reached your specified workspace API usage limits",
]


def api_error(text: str = "x", **error: Any) -> Doc:
    return {"type": "error", "error": {"type": "x", "message": text} | error}


SPEND_429 = api_error(details={"error_code": "enforced_spend_limit_reached"})
FREE = pm.Charge(0, "known", "http_error", None, None, False)
BILLING = pm.Charge(0, "known", "http_error", None, "provider", False)
US = pm.Charge(11_000, "estimated", "us_location", PRICED, "overcharge", False)
NO_PRICE = pm.Charge(11_000, "estimated", "us_location", None, "overcharge", False)
JSON = "application/json"

ROWS: list[tuple[str, bytes, Doc, pm.Charge]] = [
    *((f"status {s}", GOOD, {"status": s}, FREE) for s in (199, 300, 400, 429, 500, 529)),
    ("402", b"", {"status": 402}, BILLING),
    ("incomplete 500", b"", {"status": 500, "complete": False}, full("incomplete")),
    ("gzip stream", GOOD, {"encoding": "gzip"}, full("encoding")),
    ("gzip json", b"x", {"encoding": "gzip", "ctype": JSON}, full("encoding")),
    ("us", start(usage(inference_geo="us")) + delta() + STOP, {}, US),
    ("us delta", start() + delta({"output_tokens": 100, "inference_geo": "us"}) + STOP, {}, US),
    ("error event", start() + delta() + ERROR, {}, full("error_event", error=True)),
    ("error after stop", GOOD + ERROR, {}, full("error_event", error=True)),
    ("error before stop", start() + ERROR + delta() + STOP, {}, full("error_event", error=True)),
    ("cut off", GOOD, {"complete": False}, full("incomplete")),
    ("no start", delta() + STOP, {}, full("incomplete")),
    ("two starts", start() + start() + delta() + STOP, {}, full("incomplete")),
    ("no delta", start() + STOP, {}, full("incomplete")),
    ("no stop", start() + delta(), {}, full("incomplete")),
    ("block but no delta", start() + BLOCK + STOP, {}, full("incomplete")),
    ("two stops", GOOD + STOP, {}, full("incomplete")),
    ("delta first", delta() + start() + delta() + STOP, {}, full("incomplete")),
    ("delta last", start() + delta() + STOP + delta(), {}, full("incomplete")),
    ("only delta after stop", start() + STOP + delta(), {}, full("incomplete")),
    ("start after stop", delta() + STOP + start(), {}, full("incomplete")),
    ("block after stop", GOOD + BLOCK, {}, full("incomplete")),
    ("bad event", start() + b"data: {\n\n" + delta() + STOP, {}, full("incomplete")),
    ("empty", b"", {}, full("incomplete")),
    ("json cut off", json.dumps(message()).encode(), {"ctype": JSON, "complete": False},
     full("incomplete")),
    *((f"json {raw!r}", raw, {"ctype": JSON}, full("incomplete"))
      for raw in (b"", b"{", b"[]", b"null", b'{"a":1,"a":1}', b"\xff")),
    ("stream without message", ev("message_start") + delta() + STOP, {}, full("model")),
    ("stream message type", ev("message_start", message=[]) + delta() + STOP, {}, full("model")),
    *((f"stream model {m!r}", start(model=m) + delta() + STOP, {}, full("model"))
      for m in (DROP, None, OPUS, SONNET + "-1", [SONNET], {})),
    *((f"json model {m!r}", json.dumps(message(model=m)).encode(), {"ctype": JSON}, full("model"))
      for m in (None, OPUS, [SONNET])),
    ("json without usage", json.dumps(message(usage=None)).encode(), {"ctype": JSON},
     full("usage")),
    ("stream without usage", ev("message_start", message=message(usage=DROP)) + delta() + STOP,
     {}, full("usage")),
    ("stream null usage", ev("message_start", message=message(usage=None)) + delta() + STOP,
     {}, full("usage")),
]  # fmt: skip
ROWS += [
    (f"{reason} {n} json", json.dumps(message(usage=use)).encode(), {"ctype": JSON}, full(reason))
    for n, (reason, use) in enumerate(BAD_USAGE)
]
ROWS += [
    (f"{reason} {n} stream", start(use) + delta() + STOP, {}, full(reason))
    for n, (reason, use) in enumerate(BAD_USAGE)
    if not isinstance(use, dict) or use.get("output_tokens") == 100
]


@pytest.mark.parametrize(("raw", "kw", "expected"), [r[1:] for r in ROWS], ids=[r[0] for r in ROWS])
def test_each_row(raw: bytes, kw: Doc, expected: pm.Charge) -> None:
    assert run(raw, **kw) == expected


def test_the_first_row_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    us = usage(inference_geo="us")
    assert js(message(usage=us), status=500, encoding="gzip") == FREE
    assert js(message(usage=us), encoding="gzip") == full("encoding")
    # `us` wins over everything that is read without a parse error
    bad = usage(inference_geo="us", input_tokens=-1)
    for raw, kw, error, price in (
        (start(us) + delta() + ERROR, {}, True, PRICED),
        (start(us) + delta(), {}, False, PRICED),
        (start(us) + delta() + STOP, {"complete": False}, False, PRICED),
        (start(us, model=OPUS) + delta() + STOP, {}, False, PRICED),
        (start(bad) + delta() + STOP, {}, False, None),
        (start(us) + delta([]) + STOP, {}, False, None),
        (start(us) + b"data: {\n\n", {}, False, None),
        (start() + delta({"inference_geo": "us"}) + delta({"inference_geo": "global"}) + STOP,
         {}, False, None),
    ):  # fmt: skip
        expected = pm.Charge(11_000, "estimated", "us_location", price, "overcharge", error)
        assert run(raw, **kw) == expected
    assert js(message(usage=us), complete=False) == US
    # each of these breaks one reason; with its neighbour the first one wins
    over: list[tuple[str, Doc]] = [
        ("model", {"model": OPUS}),
        ("usage", {"input_tokens": -1}),
        ("location", {"inference_geo": "eu"}),
        ("speed", {"speed": "turbo"}),
        ("tier", {"service_tier": "priority"}),
        ("server_tool", {"server_tool_use": {"x": 1}}),
        ("iterations", {"iterations": []}),
        ("cache_split", {"cache_creation": None}),
    ]

    def both(*changes: Doc) -> Doc:
        merged: Doc = {}
        for change in changes:
            merged |= change
        model = merged.pop("model", SONNET)
        return message(model=model, usage=usage(**merged))

    for (first, a), (second, b) in itertools.pairwise(over):
        assert js(both(b)) == full(second)
        assert js(both(a, b)) == full(first)
    wrong_model = start(model=OPUS) + delta()
    assert run(wrong_model) == full("incomplete")
    assert run(wrong_model + ERROR, complete=False) == full("error_event", error=True)
    monkeypatch.setattr(pm, "MAX_EVENT", 2_000)
    big = ev("ping", x="x" * 2_000)
    assert run(GOOD + ERROR + big, complete=False) == full("too_large", error=True)
    assert run(start(us) + big) == NO_PRICE
    dear = usage(output_tokens=BIG, cache_creation=None)
    assert js(message(usage=dear)) == full("cache_split")


def test_merged_deltas() -> None:
    first = usage(output_tokens=1, input_tokens=5, server_tool_use={"x": 1})
    raw = start(first) + delta({"output_tokens": 50, "input_tokens": 7, "server_tool_use": {}})
    raw += delta(DROP) + delta({"output_tokens": None, "cache_read_input_tokens": None})
    raw += delta(usage(output_tokens=100)) + delta({}) + STOP
    raw_null = raw.replace(STOP, ev("message_delta", usage=None) + STOP)
    assert run(raw) == run(raw_null) == OK
    nulls = dict.fromkeys(USAGE)
    assert run(start() + delta() + delta(nulls) + STOP) == OK
    # only `message_delta` changes the usage
    block = ev("content_block_delta", usage={"output_tokens": 5})
    assert run(start() + delta() + block + STOP) == OK
    # a nested object is replaced as a whole
    five = {"ephemeral_5m_input_tokens": 700}
    assert run(start() + delta({"output_tokens": 1, "cache_creation": five}) + STOP) == full(
        "cache_split"
    )


PREMIUMS: list[tuple[Doc, Fraction, str]] = [
    ({"inference_geo": "us"}, Fraction(11, 10), "us_location"),
    ({"speed": "fast"}, Fraction(2), "fast_speed"),
    ({"inference_geo": "us", "speed": "fast"}, Fraction(22, 10), "us_location"),
]


@pytest.mark.parametrize(("over", "factor", "reason"), PREMIUMS)
def test_premium_amounts(
    monkeypatch: pytest.MonkeyPatch, over: Doc, factor: Fraction, reason: str
) -> None:
    def premium(amount: Fraction | int, priced: dict[str, int] | None) -> pm.Charge:
        total = math.ceil(amount * factor)
        return pm.Charge(total, "estimated", reason, priced, "overcharge", False)  # type: ignore[arg-type]

    doc = message(usage=usage(**over))
    raw = start(usage(**over)) + delta() + STOP
    for reserved in (1, LIST - 1, LIST, LIST + 1, 9_999, 10_000):
        expected = premium(max(LIST, reserved), PRICED)
        assert js(doc, reserved=reserved) == run(raw, reserved=reserved) == expected
    for bad in (usage(**over, output_tokens=None), usage(**over, cache_creation=None)):
        for reserved in (1, 9, 10, 11, 10**15):
            assert js(message(usage=bad), reserved=reserved) == premium(reserved, None)
    for tokens in (1, 4, 10, 18, 23):  # 0.10 each, so rounding twice would differ
        use = {"input_tokens": tokens, "output_tokens": 0} | over
        charge = js(message(model=HAIKU, usage=use), model=HAIKU, reserved=0)
        assert charge.amount == math.ceil(Fraction(tokens, 10) * factor)
        with localcontext(Context(prec=1)):
            assert js(message(model=HAIKU, usage=use), model=HAIKU, reserved=0) == charge

    def fail(*_a: Any, **_k: Any) -> Any:
        raise MemoryError

    monkeypatch.setattr(pm, "_counts", fail)
    assert js(doc) == run(raw) == premium(RESERVED, None)


def test_premiums_from_different_usages_combine(monkeypatch: pytest.MonkeyPatch) -> None:
    us, fast = {"inference_geo": "us"}, {"speed": "fast"}
    for first, second in ((us, fast), (fast, us)):
        later = delta({"output_tokens": 100} | second)
        raw = start(usage(**first)) + later + STOP
        expected = pm.Charge(22_000, "estimated", "us_location", PRICED, "overcharge", False)
        assert run(raw) == run(raw.replace(STOP, delta(
            {"inference_geo": "global", "speed": "standard"}) + STOP)) == expected  # fmt: skip
        with monkeypatch.context() as patch:
            patch.setattr(pm, "_counts", lambda _u: (_ for _ in ()).throw(MemoryError()))
            assert run(raw).amount == 22_000


ODD: list[tuple[Doc, Doc, str]] = [
    ({"inference_geo": "eu"}, {"inference_geo": "global"}, "location"),
    ({"speed": "turbo"}, {"speed": "standard"}, "speed"),
    ({"service_tier": "priority"}, {"service_tier": "standard"}, "tier"),
    ({"inference_geo": "us"}, {"inference_geo": "global"}, "us_location"),
    ({"speed": "fast"}, {"speed": "standard"}, "fast_speed"),
]


@pytest.mark.parametrize(("bad", "good", "reason"), ODD)
def test_a_later_value_never_hides_an_earlier_one(bad: Doc, good: Doc, reason: str) -> None:
    last = delta({"output_tokens": 100} | good) + STOP
    entry = usage(iterations=[_iteration(**bad)])
    plain = {"iterations": [_iteration()]}
    for raw in (
        start(usage(**bad)) + last,
        start() + ev("ping", usage=bad) + last,
        start() + ev("ping", message={"usage": bad}) + last,
        start() + ev("content_block_start", usage=bad) + last,
        start() + delta(bad) + last,
        start(entry) + delta(plain) + last,
        start() + delta({"iterations": [1, _iteration(**good), bad]}) + delta(plain) + last,
    ):
        assert run(raw).reason == reason
        assert run(raw.replace(json.dumps(bad)[1:-1].encode(), b'"x": 1')).reason == "ok"
    assert js(message(usage=entry)).reason == reason
    if reason in ("us_location", "fast_speed"):
        for raw in (
            delta(bad) + GOOD,
            GOOD + ev("ping", usage=bad),
            GOOD + ev("content_block_stop", usage=bad),
            start(usage(**bad)) + b"data: {\n\n" + last,
        ):
            assert run(raw).reason == reason
            assert run(raw, complete=False).stop == "overcharge"


def test_us_is_priced_from_the_first_start() -> None:
    raw = start(usage(inference_geo="us")) + start({"input_tokens": 1}) + delta() + STOP
    assert run(raw) == US


def test_no_iterations_is_not_an_empty_response() -> None:
    none = {"input_tokens": 0, "output_tokens": 0}
    assert js(message(usage=none)).reason == "ok"
    assert js(message(usage=none | {"iterations": []})) == full("iterations")


def test_overcharge() -> None:
    assert js(message(), reserved=LIST) == OK
    dear = pm.Charge(LIST, "known", "overcharge", PRICED, "overcharge", False)
    assert js(message(), reserved=LIST - 1) == dear
    assert run(GOOD, reserved=LIST - 1) == dear


def test_prices_agree_with_streamjson() -> None:
    rng = random.Random(0)
    long_seen = set()
    for n in range(4_000):
        model = (SONNET, OPUS, HAIKU)[n % 3]
        high = rng.choice([1_000, 30_000, 10_000_000]) if n < 2_000 else BIG
        i, o, r, write = (rng.randint(0, high) for _ in range(4))
        w5 = rng.randint(0, write)
        w1 = write - w5
        use = {
            "input_tokens": i,
            "output_tokens": o,
            "cache_read_input_tokens": r,
            "cache_creation_input_tokens": w5 + w1,
            "cache_creation": {
                "ephemeral_5m_input_tokens": w5,
                "ephemeral_1h_input_tokens": w1,
            },
        }
        charge = js(message(model=model, usage=use), model=model, reserved=10**18)
        assert charge.reason == "ok"
        assert _list_price(model, i, o, r, w5, w1) == charge.amount
        if n < 2_000:
            assert abs(charge.amount - message_cost_usd(model, use) * 1e6) <= 1
        long_seen.add((model == HAIKU, i + r + w5 + w1 > 100_000))
    assert len(long_seen) == 4


def _list_price(model: str, i: int, o: int, r: int, w5: int, w1: int) -> int:
    p = PRICE_TABLE[model]
    inp, out, read = p.input, p.output, p.cache_read
    if p.long_threshold is not None and i + r + w5 + w1 > p.long_threshold:
        inp, out, read = p.long_input, p.long_output, p.long_cache_read
    fi, fo, fr = (Fraction(str(x)) for x in (inp, out, read))
    return math.ceil(i * fi + o * fo + r * fr + w5 * fi * Fraction(5, 4) + w1 * fi * 2)


def test_the_long_threshold_counts_input_reads_and_writes() -> None:
    at = {
        "input_tokens": 40_000,
        "output_tokens": 1_000,
        "cache_read_input_tokens": 30_000,
        "cache_creation_input_tokens": 30_000,
        "cache_creation": {
            "ephemeral_5m_input_tokens": 10_000,
            "ephemeral_1h_input_tokens": 20_000,
        },
    }
    price = _list_price(HAIKU, 40_000, 1_000, 30_000, 10_000, 20_000)
    kw: Doc = {"model": HAIKU, "reserved": 10**9}
    assert js(message(model=HAIKU, usage=at), **kw).amount == price
    above = at | {"input_tokens": 40_001}
    dear = _list_price(HAIKU, 40_001, 1_000, 30_000, 10_000, 20_000)
    assert js(message(model=HAIKU, usage=above), **kw).amount == dear > 2 * price


# --- provider stops ---------------------------------------------------------------------------


def test_the_three_provider_stops() -> None:
    whole: list[tuple[int, Any]] = [(429, SPEND_429), (402, api_error())]
    whole += [(400, api_error(text + " until x")) for text in PROVIDER_400]
    for status, doc in whole:
        assert js(doc, status=status) == js(doc, status=status, ctype=SSE) == BILLING
        cut = js(doc, status=status, complete=False)
        assert cut == pm.Charge(RESERVED, "estimated", "incomplete", None, "provider", False)
    for raw in (b"", b"{", b"\xff"):
        assert js(raw, status=402) == js(raw, status=402, encoding="gzip") == BILLING
        assert js(raw, status=402, complete=False).stop == "provider"
    other: list[tuple[int, Any]] = [
        (429, api_error()),
        (429, api_error(PROVIDER_400[0])),
        (429, api_error(details={"error_code": "other"})),
        (429, api_error(details={"error_code": ["enforced_spend_limit_reached"]})),
        (429, api_error(details="enforced_spend_limit_reached")),
        (429, api_error(details=None)),
        (400, api_error("x " + PROVIDER_400[0])),
        (400, api_error(PROVIDER_400[0].lower())),
        (400, SPEND_429),
        (403, SPEND_429),
        (500, api_error(PROVIDER_400[0])),
    ]
    for status in (400, 429):
        other += [(status, {"error": e}) for e in (PROVIDER_400[0], None, [], {}, {"message": 1})]
        other += [(status, raw) for raw in (b"", b"{", b"[]", b"null", b"\xff", {})]
    for status, doc in other:
        assert js(doc, status=status) == FREE
        assert js(doc, status=status, complete=False) == full("incomplete")
    for status, doc in whole[:1] + whole[2:]:
        raw = json.dumps(doc).encode()
        assert js(raw, status=status, encoding="gzip") == FREE
        assert js(raw[:-1], status=status, complete=False) == full("incomplete")


# --- streams ----------------------------------------------------------------------------------


def mixed() -> bytes:
    lines = GOOD.decode().split("\n")
    ends = itertools.cycle(["\n", "\r\n", "\r"])
    return "".join(line + end for line, end in zip(lines[:-1], ends, strict=False)).encode()


def fancy() -> bytes:
    body = json.dumps({"type": "message_delta", "usage": {"output_tokens": 100}}, indent=1)
    several = "".join(f"data: {line}\n" for line in body.split("\n"))
    return (
        b"\xef\xbb\xbf: hello \xff\nid: 1\nretry: 5\n\n\n\n"
        + start().replace(b"data: ", b"data:")
        + b": only a comment\n\n"
        + BLOCK
        + f"{several}event: message_delta\n\n".encode()
        + b"data\nevent: ping\nevent: ping\ndata:"
        + b' {"type":"ping"}\n\n'
        + STOP
    )


STREAMS: dict[str, bytes] = {
    "lf": GOOD,
    "crlf": GOOD.replace(b"\n", b"\r\n"),
    "cr": GOOD.replace(b"\n", b"\r"),
    "mixed": mixed(),
    "fancy": fancy(),
    "fancy crlf": fancy().replace(b"\n", b"\r\n"),
    "error": start() + BLOCK + ERROR.replace(b"\n", b"\r\n") + PING,
    "no event line": start() + delta() + b'data: {"type":"message_stop"}\n\n' + PING,
    "after the end": GOOD + PING + b": x\r\n\r\n" + PING,
    "bad event": start().replace(b"\n", b"\r\n") + b"event: x\r\n\r\n" + delta() + STOP,
    "no end": start() + delta() + STOP[:-1],
}


def final_at(name: str) -> int:
    raw = STREAMS[name]
    marks = {
        "error": b"event: error",
        "no event line": b'data: {"type":"message_stop"}',
        "bad event": b"event: x",
    }
    return raw.index(marks.get(name, b"event: message_stop"))


def feed_all(raw: bytes, cuts: list[int], **kw: Any) -> tuple[pm.Charge, list[int]]:
    m = meter(**kw)
    released, fed = [0], 0
    for a, b in itertools.pairwise([0, *cuts, len(raw)]):
        released.append(m.feed(raw[a:b]))
        fed = b
        assert released[-2] <= released[-1] <= fed
    return m.finish(complete=True), released


@pytest.mark.parametrize("name", STREAMS)
def test_every_split_gives_the_same_result(name: str) -> None:
    raw = STREAMS[name]
    charge, released = feed_all(raw, [])
    if name in ("error", "bad event", "no end"):
        expected = full("error_event", error=True) if name == "error" else full("incomplete")
        assert charge == expected
    else:
        assert charge == OK
    everything = [[n] for n in range(len(raw) + 1)]
    for cuts in [*everything, list(range(1, len(raw)))]:
        again, steps = feed_all(raw, cuts)
        assert again == charge and steps[-1] == released[-1]


@pytest.mark.parametrize("name", STREAMS)
def test_the_end_is_held_back(name: str) -> None:
    raw = STREAMS[name]
    end = final_at(name)
    for cuts in ([], [end], [end + 1], [end - 1], list(range(1, len(raw)))):
        assert feed_all(raw, cuts)[1][-1] == end


@pytest.mark.parametrize(
    "kw",
    [
        {"ctype": JSON},
        {"ctype": None},
        {"encoding": "gzip"},
        {"status": 500},
        {"status": 402},
        {"status": 400, "ctype": JSON},
    ],
)
def test_other_bodies_keep_their_last_byte(kw: Doc) -> None:
    m = meter(**kw)
    assert m.feed(b"") == 0
    assert [m.feed(b"a"), m.feed(b"b"), m.feed(b""), m.feed(b"cde")] == [0, 1, 1, 4]


BROKEN: dict[str, tuple[bytes, bytes]] = {  # an ordinary and a final event, broken the same way
    "invalid json": (b"event: ping\ndata: {\n\n", b"event: message_stop\ndata: {\n\n"),
    "repeated key": (
        b'data: {"type":"ping","type":"ping"}\n\n',
        b'data: {"type":"message_stop","type":"message_stop"}\n\n',
    ),
    "nan": (b'data: {"type":"ping","x":NaN}\n\n', b'data: {"type":"message_stop","x":NaN}\n\n'),
    "no type": (b"event: ping\ndata: {}\n\n", b"event: message_stop\ndata: {}\n\n"),
    "type is not a string": (
        b'event: ping\ndata: {"type":["ping"]}\n\n',
        b'event: message_stop\ndata: {"type":["message_stop"]}\n\n',
    ),
    "not an object": (b"event: ping\ndata: []\n\n", b'data: ["message_stop"]\n\n'),
    "event differs": (
        b'event: message_stop\ndata: {"type":"ping"}\n\n',
        b'event: ping\ndata: {"type":"message_stop"}\n\n',
    ),
    "empty event": (
        b'event:\ndata: {"type":"ping"}\n\n',
        b'event\ndata: {"type":"message_stop"}\n\n',
    ),
    "no data": (b"event: ping\n\n", b"event: message_stop\n\n"),
    "empty data": (b"data:\n\n", b"event: message_stop\ndata\n\n"),
    "utf-8 in data": (
        b'data: {"type":"ping","x":"\xff"}\n\n',
        b'data: {"type":"message_stop","x":"\xff"}\n\n',
    ),
    "utf-8 in event": (
        b'event: ping\xff\ndata: {"type":"ping"}\n\n',
        b'event: \xffmessage_stop\ndata: {"type":"message_stop"}\n\n',
    ),
    "utf-8 in an earlier event line": (
        b'event: \xff\nevent: ping\ndata: {"type":"ping"}\n\n',
        b'event: \xff\nevent: message_stop\ndata: {"type":"message_stop"}\n\n',
    ),
    "second byte order mark": (
        b'\xef\xbb\xbfevent: x\n\xef\xbb\xbfdata: {"type":"ping"}\nevent: ping\n\n',
        b"\xef\xbb\xbfdata: x\nevent: message_stop\n\n",
    ),
}


@pytest.mark.parametrize("name", BROKEN)
@pytest.mark.parametrize("which", [0, 1])
def test_a_frozen_stream_stays_frozen(name: str, which: int) -> None:
    before = start() + delta()
    bad = BROKEN[name][which]
    m = meter()
    assert m.feed(before) == len(before)
    for data in (bad, PING, STOP, GOOD, b"\n\n", ERROR):
        assert m.feed(data) == len(before)
    assert m.finish(complete=True) == full("incomplete")


def test_events_at_the_size_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    before = start() + delta()
    ping = ev("ping", x="x" * 500)
    for event, fits_at in (
        (ping, len(before) + len(ping)),
        (ev("message_stop", x="x" * 500), None),
    ):
        for eol in (b"\n", b"\r", b"\r\n"):
            # the `\n` after the closing `\r` is not part of the event
            raw = event.replace(b"\n", eol)
            size = len(raw) - (eol == b"\r\n")
            for limit, ok in ((size, True), (size - 1, False)):
                for cuts in ([], list(range(1, len(raw)))):
                    m = meter()
                    assert m.feed(before) == len(before)
                    monkeypatch.setattr(pm, "MAX_EVENT", limit)
                    for a, b in itertools.pairwise([0, *cuts, len(raw)]):
                        last = m.feed(raw[a:b])
                    if ok and fits_at is not None:
                        assert last == len(before) + len(raw)
                        tail, expected = STOP, OK
                    else:
                        assert last == len(before)
                        tail = b"" if ok else PING + STOP
                        expected = OK if ok else full("too_large")
                    assert m.feed(tail) == last
                    assert m.finish(complete=True) == expected
                    monkeypatch.undo()


def test_ordinary_events_are_released_at_once() -> None:
    for eol in (b"\n", b"\r\n", b"\r"):
        m = meter()
        sent = 0
        for event in (start(), PING, BLOCK, b": comment\n\n", b"\n", b"id: 1\n\n", delta()):
            raw = event.replace(b"\n", eol)
            if eol == b"\r\n":
                assert m.feed(raw[:-1]) == sent + len(raw) - 1  # complete after its `\r`
                assert m.feed(raw[-1:]) == sent + len(raw)
            else:
                assert m.feed(raw[:-1]) == sent
                assert m.feed(raw[-1:]) == sent + len(raw)
            sent += len(raw)
        assert m.finish(complete=True) == full("incomplete")


def test_repeated_event_lines() -> None:
    before = start() + delta()
    final = b'event: ping\nevent: message_stop\ndata: {"type":"message_stop"}\n\n'
    late = b'data: {"type":"message_stop"}\nevent: message_stop\n\n'
    for event in (final, late):
        m = meter()
        assert m.feed(before + event) == len(before)
        assert m.finish(complete=True) == OK
    ordinary = b'event: message_stop\nevent: ping\ndata: {"type":"ping"}\n\n'
    m = meter()
    assert m.feed(before + ordinary) == len(before + ordinary)
    m.feed(STOP)
    assert m.finish(complete=True) == OK


def test_an_unfinished_event_at_the_end() -> None:
    for tail in (STOP[:-1], STOP[:-2]):
        m = meter()
        assert m.feed(start() + delta() + tail) == len(start() + delta())
        assert m.finish(complete=True) == full("incomplete")


def test_text_that_looks_like_an_event_is_not_one() -> None:
    text = '\n\nevent: message_stop\ndata: {"type":"message_stop"}\n\r\n\r\ndata: x\n\n'
    block = ev("content_block_delta", delta={"text": text})
    m = meter()
    before = start() + block + delta()
    assert m.feed(before) == len(before)
    assert m.feed(STOP) == len(before)
    assert m.finish(complete=True) == OK


def test_too_large_responses_free_their_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pm, "MAX_EVENT", 1_000)
    monkeypatch.setattr(pm, "MAX_JSON", 1_000)
    m = meter()
    assert m.feed(PING) == len(PING)
    for _ in range(5):
        assert m.feed(b"data: " + b"x" * 600) == len(PING)
        assert m.buffered <= 1_000
    assert m.buffered == 0
    assert m.finish(complete=True) == full("too_large")
    m = meter()
    for n in range(5):  # whole lines of one event
        m.feed(b"data: " + b"x" * 250 + b"\n")
        assert (m.buffered > 0) == (n < 3)
    for size, reason in ((1_000, "incomplete"), (1_001, "too_large")):
        assert run(GOOD + b"x" * size) == full(reason)
    for kw, expected in (
        ({"ctype": JSON}, full("too_large")),
        ({"ctype": JSON, "status": 400}, FREE),
    ):
        m = meter(**kw)  # type: ignore[arg-type]
        for n in range(1, 6):
            assert m.feed(b"x" * 600) == 600 * n - 1
            assert m.buffered == (600 if n == 1 else 0)
        assert m.finish(complete=True) == expected
    raw = json.dumps(message()).encode()
    monkeypatch.setattr(pm, "MAX_JSON", len(raw))
    assert js(raw) == OK
    assert js(raw + b" ") == full("too_large")
    spend = json.dumps(SPEND_429).encode()
    monkeypatch.setattr(pm, "MAX_JSON", len(spend))
    assert js(spend, status=429) == BILLING
    assert js(spend + b" ", status=429) == FREE


def test_bodies_that_are_never_parsed_are_not_kept() -> None:
    for kw in ({"encoding": "gzip"}, {"encoding": "gzip", "status": 400}, {"status": 402}):
        m = meter(**kw)  # type: ignore[arg-type]
        m.feed(b"x" * 100)
        assert m.buffered == 0


def test_missing_usage_is_never_cheap() -> None:
    for use in (DROP, {}, {"input_tokens": 5}, {"output_tokens": None}, [], "x", 0, False):
        assert run(start() + delta(use) + STOP) == full("usage")
    assert run(start() + ev("message_delta", usage=None) + STOP) == full("usage")
    for bad in BAD_COUNTS:
        assert run(start() + delta({"output_tokens": bad}) + STOP) == full("usage")
    assert run(start() + delta([]) + delta() + STOP) == full("usage")
    for total in (0, None, DROP):
        for split in (
            {},
            None,
            DROP,
            {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": None, "x": 0},
        ):
            use = usage(cache_creation_input_tokens=total, cache_creation=split)
            assert js(message(usage=use)).reason == "ok"
    cut = start(usage(inference_geo="us"))
    assert run(cut, complete=False) == run(cut) == NO_PRICE


def test_stream_edges() -> None:
    early = delta({"output_tokens": 100, "inference_geo": "us"})
    assert run(delta() + GOOD) == full("incomplete")
    assert run(early + start() + STOP) == NO_PRICE  # the early delta gives no output tokens
    assert run(early + GOOD) == US
    for tail in (b": comment", b": comment\n", b"x", b"\xef\xbb\xbf", b"event: ping\n"):
        assert run(GOOD + tail) == full("incomplete")
    for tail in (b"\n", b"\r", b"\r\n", b": comment\n\n", PING):
        assert run(GOOD + tail) == OK
    assert run(b": \xff\n\xff\n\n" + GOOD) == OK
    crlf = GOOD.replace(b"\n", b"\r\n")
    for cuts in ([len(crlf) - 1], [len(crlf) - 2], [len(crlf) - 3]):
        assert feed_all(crlf, cuts)[0] == OK
    assert run(crlf[:-1]) == OK
    # the mark is removed, so this `data:` line counts
    assert run(b"\xef\xbb\xbf" + GOOD[GOOD.index(b"data:") :]) == OK
    assert run(b"\xef\xbb\xbf" + GOOD.replace(b"message_start\n", b"x\n", 1)) == full("incomplete")
    assert run(b"\xef\xbb\xbf" + GOOD) == run(b"\xef\xbb\xbf\n\n" + GOOD) == OK
    # a second mark makes `event:` an unknown field, and the type in `data:` still counts
    assert run(b"\xef\xbb\xbf\xef\xbb\xbf" + GOOD) == OK
    assert run(b"\xef\xbb\xbf\xef\xbb\xbf" + GOOD[GOOD.index(b"data:") :]) == full("incomplete")


@pytest.mark.parametrize("exc", [RecursionError, MemoryError])
def test_parser_resource_errors(monkeypatch: pytest.MonkeyPatch, exc: type[Exception]) -> None:
    def fail(*_a: Any, **_k: Any) -> Any:
        raise exc("SECRET")

    monkeypatch.setattr(pp.json, "loads", fail)
    m = meter()
    assert m.feed(b": c\n\n") == 5
    assert m.feed(GOOD) == m.feed(STOP) == 5
    assert m.finish(complete=True) == full("incomplete")
    raw = json.dumps(message()).encode()
    m = meter(ctype=JSON)
    assert m.feed(raw) == len(raw) - 1
    assert m.finish(complete=True) == full("incomplete")
    assert js(SPEND_429, status=429) == js(api_error(PROVIDER_400[0]), status=400) == FREE


class Full(bytearray):
    """A buffer without memory for more data."""

    def extend(self, _data: Any) -> None:
        raise MemoryError("SECRET")

    def __iadd__(self, _data: Any) -> Any:
        raise MemoryError("SECRET")


def test_no_memory_while_buffering() -> None:
    m = meter()
    assert m.feed(PING) == len(PING)
    m._buf = Full()
    assert m.feed(GOOD) == m.feed(STOP) == len(PING)
    assert m.buffered == 0
    assert m.finish(complete=True) == full("incomplete")
    for status, expected in ((200, full("incomplete")), (400, FREE)):
        m = meter(status=status, ctype=JSON)
        m._buf = Full()
        assert m.feed(b"abc") == 2
        assert m.feed(b"d") == 3
        assert m.buffered == 0
        assert m.finish(complete=True) == expected


class FullOnce(bytearray):
    """A buffer without memory for the first data only."""

    def __iadd__(self, data: Any) -> Any:
        if not getattr(self, "failed", False):
            self.failed = True
            raise MemoryError("SECRET")
        return super().__iadd__(data)


def test_reading_never_resumes_after_a_memory_error() -> None:
    m = meter()
    m._buf = FullOnce()
    assert m.feed(PING) == m.feed(GOOD) == 0
    assert m.finish(complete=True) == full("incomplete")
    bodies = ((200, message(), full("incomplete")), (429, SPEND_429, FREE))
    for status, doc, expected in bodies:
        m = meter(status=status, ctype=JSON)
        m._buf = FullOnce()
        m.feed(b" ")
        m.feed(json.dumps(doc).encode())
        assert m.finish(complete=True) == expected


def test_error_event_is_reported() -> None:
    us = start(usage(inference_geo="us"))
    charge = run(us + ERROR)
    assert charge.reason == "us_location" and charge.error_event
    assert run(start() + ERROR) == full("error_event", error=True)
    assert run(start() + ERROR + b"data: {\n\n") == full("error_event", error=True)
    assert run(start() + b"data: {\n\n" + ERROR) == full("incomplete")


class CountingPattern:
    def __init__(self, pattern: Any) -> None:
        self.pattern, self.seen = pattern, 0

    def search(self, buf: bytearray, pos: int) -> Any:
        match = self.pattern.search(buf, pos)
        self.seen += (match.end() if match else len(buf)) - pos
        return match


def test_parsing_is_linear(monkeypatch: pytest.MonkeyPatch) -> None:
    counter = CountingPattern(pm._EOL)
    monkeypatch.setattr(pm, "_EOL", counter)
    raw = ev("ping", x="x" * 10_000)
    charge, steps = feed_all(raw, list(range(1, len(raw))))
    assert steps[-1] == len(raw) and charge == full("incomplete")
    assert len(raw) <= counter.seen <= 5 * len(raw)


# --- hostile responses and the journal --------------------------------------------------------

PIECES = [
    b"{", b"}", b"[", b"]", b",", b":", b'"', b"\\", b"\n", b"\r", b"\r\n", b"\n\n", b"null",
    b"NaN", b"1e999", b"-1", b"true", b"\xff", b"\xef\xbb\xbf", b"\x00", b"event:", b"data:",
    b'"us"', b'"inference_geo":"us",', b'"speed":"fast",',
    b'"service_tier":"batch",', b"1000000001", b"9999999", PING, STOP, ERROR, delta(),
]  # fmt: skip


def damage(rng: random.Random, raw: bytes) -> bytes:
    for _ in range(rng.randint(1, 3)):
        a = rng.randint(0, len(raw))
        b = min(len(raw), a + rng.choice([0, 1, 2, 10, 100]))
        new = [b"", rng.choice(PIECES), raw[a:b] * 2][rng.randrange(3)]
        raw = raw[:a] + new + raw[b if rng.randrange(2) else a :]
    return raw


def settle(charge: pm.Charge) -> Doc:
    return {
        "kind": "settle", "at": 1, "budget_id": "0" * 32, "run_id": "1" * 32,
        "request_id": "2" * 32, "amount": charge.amount, "cost": charge.cost,
        "reason": charge.reason, "usage": charge.usage,
    }  # fmt: skip


def test_hostile_responses_never_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    rng = random.Random(0)
    us = start(usage(inference_geo="us")) + delta() + STOP
    fast = start(usage(speed="fast")) + delta() + STOP
    bodies = [json.dumps(d).encode() for d in (message(), SPEND_429, api_error(PROVIDER_400[0]))]
    sources = [(raw, SSE) for raw in (*STREAMS.values(), us, fast)] + [
        (raw, JSON) for raw in bodies
    ]
    reasons = set()

    def check(raw: bytes, ctype: str, status: int) -> None:
        cuts = sorted(rng.randint(0, len(raw)) for _ in range(rng.randrange(4)))
        m = meter(status=status, ctype=ctype)
        last = fed = 0
        for a, b in itertools.pairwise([0, *cuts, len(raw)]):
            fed = b
            released = m.feed(raw[a:b])
            assert last <= released <= fed
            last = released
        charge = m.finish(complete=rng.random() < 0.8)
        reasons.add(charge.reason)
        assert charge.amount >= 0
        assert charge.cost == "known" or charge.amount >= RESERVED
        assert charge.amount <= RESERVED or charge.stop == "overcharge"
        budget.check_shape(settle(charge))

    changed = []
    for n in range(3_000):
        raw, ctype = sources[n % len(sources)]
        changed.append((damage(rng, raw), ctype))
        for status in (200, 206, 400, 402, 429, 500):
            check(*changed[-1], status)
    assert {
        "ok",
        "http_error",
        "incomplete",
        "us_location",
        "fast_speed",
        "usage",
        "error_event",
    } <= reasons
    for exc in (RecursionError, MemoryError):

        def fail(*_a: Any, _exc: type[Exception] = exc, **_k: Any) -> Any:
            raise _exc

        monkeypatch.setattr(pp.json, "loads", fail)
        for raw, ctype in changed:
            for status in (200, 206, 400, 402, 429, 500):
                check(raw, ctype, status)


def test_a_charge_fits_the_journal() -> None:
    for _, raw, kw, _ in ROWS:
        budget.check_shape(settle(run(raw, **kw)))
    budget.check_shape(settle(js(message(), reserved=1)))
    most = {
        "input_tokens": BIG,
        "output_tokens": BIG,
        "cache_read_input_tokens": BIG,
        "cache_creation_input_tokens": BIG,
        "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": BIG},
    }
    for model in (SONNET, OPUS, HAIKU):
        for over in ({}, *(premium[0] for premium in PREMIUMS)):
            doc = message(model=model, usage=most | over)
            charge = js(doc, model=model)
            assert charge.stop == "overcharge" and charge.amount > 10**9
            budget.check_shape(settle(charge))
        for name in COUNTS:
            doc = message(model=model, usage=most | {name: BIG + 1})
            assert js(doc, model=model) == full("usage")


@pytest.mark.parametrize("trap", [False, True])
def test_amounts_ignore_the_decimal_context_of_the_caller(trap: bool) -> None:
    use = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_creation_input_tokens": 100_000,
        "cache_creation": {
            "ephemeral_5m_input_tokens": 100_000,
            "ephemeral_1h_input_tokens": 0,
        },
    }
    us = use | {"inference_geo": "us"}
    kw: Doc = {"model": HAIKU, "reserved": 12_500}
    with localcontext(Context(prec=2, traps=[Inexact] if trap else [])):
        assert js(message(model=HAIKU, usage=use), **kw).amount == 12_500
        assert js(message(model=HAIKU, usage=us), model=HAIKU, reserved=1).amount == 13_750


@pytest.mark.parametrize("exc", [RecursionError, MemoryError])
@pytest.mark.parametrize("where", ["_counts", "_split", "_iterations_agree", "ceil_sum"])
def test_finish_never_raises(
    monkeypatch: pytest.MonkeyPatch, where: str, exc: type[Exception]
) -> None:
    def fail(*_a: Any, **_k: Any) -> Any:
        raise exc("SECRET")

    monkeypatch.setattr(pm, where, fail)
    assert run(GOOD) == js(message()) == full("incomplete")
    assert run(GOOD, status=500) == FREE
    if where in ("_counts", "_split"):
        us = start(usage(inference_geo="us")) + delta() + STOP
        assert run(us) == NO_PRICE


def test_finish_and_feed_are_used_correctly() -> None:
    m = meter()
    m.finish(complete=True)
    with pytest.raises(RuntimeError):
        m.finish(complete=True)
    with pytest.raises(RuntimeError):
        m.feed(b"x")


def test_imports_stay_small() -> None:
    code = (
        "import sys, bench.proxy_meter, bench.proxy_policy\n"
        "bad = ['ledger', 'quota', 'cli', 'pilot', 'backends', 'budget', 'budget_log']\n"
        "print([b for b in bad if 'bench.' + b in sys.modules])\n"
    )
    root = Path(pm.__file__).parent.parent
    out = subprocess.run(
        [sys.executable, "-c", code], cwd=root, capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == "[]"
    policy_only = "import sys, bench.proxy_policy; print('bench.proxy_meter' in sys.modules)"
    out = subprocess.run(
        [sys.executable, "-c", policy_only], cwd=root, capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == "False"
