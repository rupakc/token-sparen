"""Policy, reservations and body checks of the E4 proxy (plan 2026-11-30-e4-proxy-rules.md)."""

from __future__ import annotations

import copy
import itertools
import json
import math
import random
import re
import tomllib
from collections.abc import Callable
from fractions import Fraction
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

from bench import proxy_policy as pp
from bench.streamjson import PRICE_TABLE, ModelPrice

COMMITTED = Path(pp.__file__).parent / "data" / "proxy_policy.toml"
SONNET, OPUS, HAIKU = "claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5"
CTX, OUT = 1_000_000, 128_000
Doc = dict[str, Any]


def _toml(value: Any) -> str:
    if isinstance(value, dict):
        return "{" + ", ".join(f"{json.dumps(k)} = {_toml(v)}" for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(map(_toml, value)) + "]"
    return json.dumps(value)


def write(tmp_path: Path, doc: Doc) -> Path:
    path = tmp_path / "policy.toml"
    path.write_text("".join(f"{json.dumps(k)} = {_toml(v)}\n" for k, v in doc.items()), "utf-8")
    return path


def stage(model: str = SONNET, *aux: str) -> Doc:
    return {
        "model": model,
        "fields": ["max_tokens", "messages", "model", "system", "tools"],
        "tool_types": ["bash_20250124"],
        "content_types": ["text"],
        "context_edits": ["clear_tool_uses_20250919"],
        "aliases": {m: [] for m in (model, *aux)},
        "locations": {m: ["global"] for m in (model, *aux)},
    }


def valid() -> Doc:
    doc: Doc = {
        "models": {m: {"ctx": CTX, "max_output": OUT} for m in (SONNET, OPUS, HAIKU)},
        "screening": stage(SONNET, HAIKU),
        "confirmation": stage(OPUS),
    }
    doc["screening"]["aliases"][SONNET] = ["claude-sonnet-5-5.v2"]
    doc["screening"]["locations"][HAIKU] = ["global", "not_available"]
    return doc


def load(tmp_path: Path, doc: Doc, name: str = "screening") -> pp.Policy:
    return pp.load_policy(write(tmp_path, doc), name)


# --- the policy file --------------------------------------------------------------------------


def test_the_committed_models_load() -> None:
    text = COMMITTED.read_text("utf-8")
    doc = tomllib.loads(text)
    assert set(doc) == {"models"} and set(doc["models"]) == {SONNET, OPUS, HAIKU}
    for model in doc["models"]:
        policy = pp.record_policy(COMMITTED, model)
        assert policy.model == model and set(policy.models) == set(doc["models"])
        assert model in PRICE_TABLE
    lines = text.splitlines()
    for n, line in enumerate(lines):
        if line.startswith("[models."):
            sources = list(itertools.takewhile(lambda x: x.startswith("#"), reversed(lines[:n])))
            assert sources
            for source in sources:
                assert re.fullmatch(r"# source: https://\S+ \(\d{4}-\d{2}-\d{2}\)", source)


def test_a_valid_stage_policy(tmp_path: Path) -> None:
    policy = load(tmp_path, valid())
    assert policy.model == SONNET and set(policy.models) == {SONNET, HAIKU}
    sonnet, haiku = policy.models[SONNET], policy.models[HAIKU]
    assert (sonnet.ctx, sonnet.max_output) == (CTX, OUT)
    assert sonnet.response_ids == {SONNET, "claude-sonnet-5-5.v2"}
    assert haiku.response_ids == {HAIKU}
    assert sonnet.locations == {"global"} and haiku.locations == {"global", "not_available"}
    assert policy.fields == {"max_tokens", "messages", "model", "system", "tools"}
    assert policy.tool_types == {"bash_20250124"}
    assert policy.content_types == {"text"}
    assert policy.context_edits == {"clear_tool_uses_20250919"}
    with pytest.raises(TypeError):
        policy.models["x"] = sonnet  # type: ignore[index]
    other = load(tmp_path, valid(), "confirmation")
    assert other.model == OPUS and set(other.models) == {OPUS}
    assert other.models[OPUS] == pp.ModelRules(CTX, OUT, frozenset({OPUS}), frozenset({"global"}))
    assert other.fields == set(stage()["fields"])
    assert other.tool_types == {"bash_20250124"}
    assert other.content_types == {"text"}
    assert other.context_edits == {"clear_tool_uses_20250919"}
    assert other.max_reservation == CTX * 8 + OUT * 20


def _set(*path: str, to: Any) -> Callable[[Doc], None]:
    def change(doc: Doc) -> None:
        for key in path[:-1]:
            doc = doc[key]
        doc[path[-1]] = to

    return change


def _drop(*path: str) -> Callable[[Doc], None]:
    def change(doc: Doc) -> None:
        for key in path[:-1]:
            doc = doc[key]
        del doc[path[-1]]

    return change


def _both(*changes: Callable[[Doc], None]) -> Callable[[Doc], None]:
    def change(doc: Doc) -> None:
        for one in changes:
            one(doc)

    return change


SC = "screening"
LISTS = ("tool_types", "content_types", "context_edits")
NEVER_TYPES = ["tool_definition", "mcp_", "mcp_tool_reference", "compaction", "compact"]
LIMITS = [(("models", SONNET, "ctx"), 10_000_000), (("models", SONNET, "max_output"), CTX)]
BAD: dict[str, Callable[[Doc], None]] = {
    "top-level key": _set("other", to=1),
    "models missing": _drop("models"),
    "models type": _set("models", to=[]),
    "models is a string": _set("models", to=f"{SONNET} {HAIKU}"),
    "stage missing": _drop(SC),
    "stage type": _set(SC, to=1),
    "stage unknown key": _set(SC, "price", to=1),
    "model unknown key": _set("models", SONNET, "price", to=1),
    "model entry type": _set("models", SONNET, to=1),
    **{f"stage without {k}": _drop(SC, k) for k in stage()},
    **{f"{k} type": _set(SC, k, to=1) for k in stage()},
    **{f"{k} item type": _set(SC, k, to=[1]) for k in LISTS},
    "fields item type": _set(SC, "fields", to=["model", "messages", "max_tokens", 1]),
    "aliases item type": _set(SC, "aliases", SONNET, to=[1]),
    "aliases value type": _set(SC, "aliases", SONNET, to="x"),
    "locations value type": _set(SC, "locations", SONNET, to="global"),
    **{f"model without {k}": _drop("models", SONNET, k) for k in ("ctx", "max_output")},
    **{
        f"{path[-1]} = {bad!r}": _set(*path, to=bad)
        for path, high in LIMITS
        for bad in (0, -1, True, 1.0, "1", high + 1)
    },
    "stage model not allowed": _set(SC, "model", to=OPUS),
    "stage model is a list": _set(SC, "model", to=[SONNET]),
    "different models": _drop(SC, "locations", HAIKU),
    "model without limits": _drop("models", HAIKU),
    "model id": _both(
        _set("models", "claude-x[1m]", to={"ctx": CTX, "max_output": OUT}),
        _set(SC, "aliases", "claude-x[1m]", to=[]),
        _set(SC, "locations", "claude-x[1m]", to=["global"]),
    ),
    **{f"never {f}": _set(SC, "fields", to=[*stage()["fields"], f]) for f in pp.NEVER_FIELDS},
    **{
        f"fields without {f}": _set(SC, "fields", to=[x for x in stage()["fields"] if x != f])
        for f in ("model", "messages", "max_tokens")
    },
    **{
        f"compaction edit {e}": _set(SC, "context_edits", to=[e])
        for e in ("compact_20260112", "compact", "compactX")
    },
    **{
        f"server tool {p}": _set(SC, "tool_types", to=[f"{p}_20260209"])
        for p in pp.SERVER_TOOL_PREFIXES
    },
    "custom": _set(SC, "tool_types", to=["custom"]),
    **{f"content type {t}": _set(SC, "content_types", to=["text", t]) for t in NEVER_TYPES},
    "repeated content type": _set(SC, "content_types", to=["text", "text"]),
    "no global": _set(SC, "locations", SONNET, to=["not_available"]),
    "us": _set(SC, "locations", SONNET, to=["global", "us"]),
    "one id for two models": _set(SC, "aliases", HAIKU, to=[SONNET]),
    "one alias for two models": _both(
        _set(SC, "aliases", SONNET, to=["shared"]), _set(SC, "aliases", HAIKU, to=["shared"])
    ),
    "repeated field": _set(SC, "fields", to=[*stage()["fields"], "model"]),
    "repeated tool": _set(SC, "tool_types", to=["a", "a"]),
    "repeated edit": _set(SC, "context_edits", to=["a", "a"]),
    "repeated alias": _set(SC, "aliases", SONNET, to=["a", "a"]),
    "own alias": _set(SC, "aliases", SONNET, to=[SONNET]),
    "repeated location": _set(SC, "locations", SONNET, to=["global", "global"]),
    **{
        f"{name} {bad[:5]!r}": change(bad)
        for bad in ("", "a b", "é", "a" * 101)
        for name, change in {
            "field": lambda b: _set(SC, "fields", to=[*stage()["fields"], b]),
            "tool": lambda b: _set(SC, "tool_types", to=[b]),
            "edit": lambda b: _set(SC, "context_edits", to=[b]),
            "content": lambda b: _set(SC, "content_types", to=[b]),
            "alias": lambda b: _set(SC, "aliases", SONNET, to=[b]),
            "location": lambda b: _set(SC, "locations", SONNET, to=["global", b]),
        }.items()
    },
}


@pytest.mark.parametrize("name", BAD)
def test_policy_errors(tmp_path: Path, name: str) -> None:
    doc = valid()
    load(tmp_path, doc)
    BAD[name](doc)
    with pytest.raises(pp.PolicyError):
        load(tmp_path, doc)


def test_a_model_id_is_checked_even_with_a_price(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for model, ok in (("claude-x", True), ("claude-x[1m]", False), ("x-claude", False)):
        monkeypatch.setattr(pp, "PRICE_TABLE", {**PRICE_TABLE, model: PRICE_TABLE[SONNET]})
        doc = valid()
        doc["models"][model] = {"ctx": CTX, "max_output": OUT}
        doc["confirmation"] = stage(model)
        if ok:
            assert load(tmp_path, doc, "confirmation").model == model
            continue
        with pytest.raises(pp.PolicyError):
            load(tmp_path, doc, "confirmation")


def test_the_limits_themselves_are_valid(tmp_path: Path) -> None:
    doc = valid()
    doc["models"][SONNET] = {"ctx": 10_000_000, "max_output": 10_000_000}
    doc["models"][HAIKU] = {"ctx": 1, "max_output": 1}
    doc[SC]["tool_types"] = ["a" * 100, "A-b_c.9"]
    doc[SC]["fields"].append("a" * 100)
    doc[SC]["context_edits"] = ["a" * 100]
    doc[SC]["content_types"] = ["a" * 100, "tool_definitions", "mcp", "x_mcp_", "x_compact"]
    doc[SC]["aliases"][SONNET] = ["a" * 100]
    doc[SC]["locations"][SONNET].append("a" * 100)
    policy = load(tmp_path, doc)
    assert policy.models[SONNET].max_output == 10_000_000 and policy.models[HAIKU].ctx == 1


@pytest.mark.parametrize("name", ["record", "models", "", "Screening"])
def test_only_the_two_stages_load(tmp_path: Path, name: str) -> None:
    with pytest.raises(pp.PolicyError):
        load(tmp_path, valid(), name)


def test_unreadable_and_malformed_files(tmp_path: Path) -> None:
    path = tmp_path / "policy.toml"
    for content in (None, b"[models", b"\xff", b"a = 1\na = 2\n"):
        if content is not None:
            path.write_bytes(content)
        for use in (lambda: pp.load_policy(path, SC), lambda: pp.record_policy(path, SONNET)):
            with pytest.raises(pp.PolicyError):
                use()
    with pytest.raises(pp.PolicyError):
        pp.load_policy(tmp_path, SC)  # a directory


def test_prices_need_an_exact_model(tmp_path: Path) -> None:
    for model in ("claude-opus-5-6", "claude-opus-5-5-20261130"):
        doc = valid()
        doc["models"][model] = {"ctx": CTX, "max_output": OUT}
        doc["confirmation"] = stage(model)
        with pytest.raises(pp.PolicyError):
            load(tmp_path, doc, "confirmation")
        with pytest.raises(pp.PolicyError):
            pp.record_policy(write(tmp_path, doc), model)


@pytest.mark.parametrize(
    "price",
    [
        ModelPrice(0.0, 1.0, 1.0),
        ModelPrice(1.0, 0.0, 1.0),
        ModelPrice(1.0, 1.0, 0.0),
        ModelPrice(-1.0, 1.0, 1.0),
        ModelPrice(1.0, 1.0, 1.0, 100, 0.0, 1.0, 1.0),
        ModelPrice(1.0, 1.0, 1.0, 100, 1.0, 0.0, 1.0),
        ModelPrice(1.0, 1.0, 1.0, 100, 1.0, 1.0, 0.0),
    ],
)
def test_every_price_must_be_above_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, price: ModelPrice
) -> None:
    load(tmp_path, valid())
    monkeypatch.setattr(pp, "PRICE_TABLE", {**PRICE_TABLE, SONNET: price})
    with pytest.raises(pp.PolicyError):
        load(tmp_path, valid())


def test_the_hash_covers_only_the_resolved_policy(tmp_path: Path) -> None:
    base = load(tmp_path, valid()).sha256
    assert re.fullmatch(r"[0-9a-f]{64}", base)
    same: list[Callable[[Doc], None]] = [
        _drop("confirmation"),
        _set("confirmation", to={"anything": 1}),
        _set("models", OPUS, to={"ctx": 5, "max_output": 5}),
        _set("models", "unused", to=1),
        _set(SC, "fields", to=stage()["fields"][::-1]),
        _set(SC, "locations", HAIKU, to=["not_available", "global"]),
        _set(SC, to=dict(reversed(list(valid()[SC].items())))),
    ]
    for change in same:
        doc = valid()
        change(doc)
        assert load(tmp_path, doc).sha256 == base
    path = write(tmp_path, valid())
    path.write_text("# a comment\n" + path.read_text("utf-8"), "utf-8")
    assert pp.load_policy(path, SC).sha256 == base
    different: list[Callable[[Doc], None]] = [
        _set("models", SONNET, "ctx", to=CTX - 1),
        _set("models", HAIKU, "max_output", to=OUT - 1),
        _set("models", SONNET, "max_output", to=OUT - 1),
        _set("models", HAIKU, "ctx", to=CTX - 1),
        _set(SC, "aliases", HAIKU, to=["another"]),
        _set(SC, "locations", SONNET, to=["global", "not_available"]),
        _set(SC, "model", to=HAIKU),
        _set(SC, "fields", to=["max_tokens", "messages", "model"]),
        _set(SC, "tool_types", to=[]),
        _set(SC, "content_types", to=[]),
        _set(SC, "context_edits", to=[]),
        _set(SC, "aliases", SONNET, to=[]),
        _set(SC, "locations", HAIKU, to=["global"]),
    ]
    hashes = {base}
    for change in different:
        doc = valid()
        change(doc)
        hashes.add(load(tmp_path, doc).sha256)
    doc = valid()
    doc["confirmation"] = copy.deepcopy(doc[SC])
    hashes.add(load(tmp_path, doc, "confirmation").sha256)
    hashes.add(pp.record_policy(write(tmp_path, valid()), SONNET).sha256)
    hashes.add(pp.record_policy(write(tmp_path, valid()), HAIKU).sha256)
    assert len(hashes) == len(different) + 4


def test_record_policy(tmp_path: Path) -> None:
    path = write(tmp_path, {"models": valid()["models"], SC: {"ignored": 1}})
    policy = pp.record_policy(path, OPUS)
    assert policy.model == OPUS and set(policy.models) == {SONNET, OPUS, HAIKU}
    assert policy.fields is policy.tool_types is policy.context_edits is None
    assert policy.content_types is None
    for model, rules in policy.models.items():
        assert rules.response_ids == {model} and rules.locations == {"global"}
    with pytest.raises(pp.PolicyError):
        pp.record_policy(path, "claude-sonnet-5")


# --- reservations -----------------------------------------------------------------------------


def res(
    policy: pp.Policy, model: str, size: int, out: int, *, media: bool = False, more: int = 0
) -> int:
    return pp.reservation(
        policy, model, body_bytes=size, expanded=more, media=media, max_tokens=out
    )


def test_reservation_values(tmp_path: Path) -> None:
    policy = load(tmp_path, valid())
    assert res(policy, SONNET, 1_000, 100) == 21_000 * 4 + 1_000 == 85_000
    assert res(policy, SONNET, 0, 1) == 20_000 * 4 + 10
    full = CTX * 4 + 1_000
    assert res(policy, SONNET, CTX - 20_001, 100) == full - 4
    for size in (CTX - 20_000, CTX - 19_999, 10**9):
        assert res(policy, SONNET, size, 100) == full
    assert res(policy, SONNET, 0, 100, media=True) == full
    assert res(policy, SONNET, 1_000, 100, more=500) == 85_000 + 500 * 4
    assert res(policy, SONNET, 1_000, 100, more=CTX - 21_001) == full - 4
    for more in (CTX - 21_000, CTX - 20_999, pp.MAX_CTX, 10**12):
        assert res(policy, SONNET, 1_000, 100, more=more) == full
    assert policy.max_reservation == CTX * 4 + OUT * 10


def test_long_context_prices(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    policy = load(tmp_path, valid())
    assert res(policy, HAIKU, 80_000, 1_000) == 20_000 + 500  # 100,000 x 0.10 x 2 + 1,000 x 0.50
    assert res(policy, HAIKU, 80_001, 1_000) == 100_001 + 2_500
    cheaper = ModelPrice(0.10, 0.50, 0.01, 100_000, 0.05, 0.25, 0.005)
    monkeypatch.setattr(pp, "PRICE_TABLE", {**PRICE_TABLE, HAIKU: cheaper})
    policy = load(tmp_path, valid())
    assert res(policy, HAIKU, 80_001, 1_000) == 20_501  # 100,001 x 0.10 x 2 = 20,000.2


def _expected(price: ModelPrice, bound: int, out: int) -> int:
    inp, outp = Fraction(str(price.input)), Fraction(str(price.output))
    if price.long_threshold is not None and bound > price.long_threshold:
        inp = max(inp, Fraction(str(price.long_input)))
        outp = max(outp, Fraction(str(price.long_output)))
    return math.ceil(bound * inp * 2 + out * outp)


def test_amounts_are_exact_and_rounded_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    price = ModelPrice(0.1, 0.3, 0.01)
    monkeypatch.setattr(pp, "PRICE_TABLE", {**PRICE_TABLE, SONNET: price})
    policy = load(tmp_path, valid())
    for size in range(0, 200):
        for out in (1, 2, 3, 7, 10, 99_999):
            bound = size + 20_000
            amount = res(policy, SONNET, size, out)
            assert amount == _expected(price, bound, out)
    # floats give one micro-USD too much here
    assert math.ceil(439_971 * 0.1 * 2 + 23_176 * 0.3) == 94_948
    assert res(policy, SONNET, 419_971, 23_176) == 94_947
    assert res(policy, SONNET, 0, 10) == 4_003  # exact, so not rounded up


def test_nothing_reserves_more_than_m(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rng = random.Random(0)
    dear = {**PRICE_TABLE, HAIKU: ModelPrice(50.0, 90.0, 1.0, 100_000, 60.0, 80.0, 1.0)}
    for table in (PRICE_TABLE, dear):
        monkeypatch.setattr(pp, "PRICE_TABLE", MappingProxyType(dict(table)))
        policies = [load(tmp_path, valid()), load(tmp_path, valid(), "confirmation")]
        policies += [pp.record_policy(COMMITTED, m) for m in (SONNET, OPUS, HAIKU)]
        for policy in policies:
            reached = set()
            for model, rules in policy.models.items():
                edges = [0, 79_999, 80_000, 80_001, rules.ctx - 20_001, rules.ctx - 20_000]
                cases = [(s, o) for s in [*edges, 10**8] for o in (1, rules.max_output)]
                cases += [
                    (rng.randrange(2 * rules.ctx), rng.randint(1, rules.max_output))
                    for _ in range(2_000)
                ]
                for size, out in cases:
                    for media in (False, True):
                        more = rng.choice([0, 1, 10_000, pp.MAX_CTX])
                        amount = res(policy, model, size, out, media=media, more=more)
                        assert 0 < amount <= policy.max_reservation
                        reached.add(amount)
            assert policy.max_reservation in reached


def test_reservation_caller_errors(tmp_path: Path) -> None:
    policy = load(tmp_path, valid())
    for model, size, out in (
        (OPUS, 1, 1),
        (SONNET, -1, 1),
        (SONNET, 1, 0),
        (SONNET, 1, OUT + 1),
        (SONNET, 1, True),
        (SONNET, True, 1),
        (SONNET, 1.0, 1),
    ):
        with pytest.raises(ValueError):
            res(policy, model, size, out)  # type: ignore[arg-type]
    assert res(policy, SONNET, 1, OUT)
    for more in (-1, True, 1.0):
        with pytest.raises(ValueError):
            res(policy, SONNET, 1, 1, more=more)  # type: ignore[arg-type]


# --- strict JSON and scan ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        b"", b"{", b"\xff", b'{"a":1,"a":2}', b'[{"b":{"a":1,"a":1}}]', b"NaN", b"[-Infinity]",
        b"1e999", b'"\\ud800"', b'{"\\udc00":1}', b'"\xed\xa0\x80"', b"9" * 5_000,
        b"[" * 100_000 + b"]" * 100_000, b"\xef\xbb\xbf{}", b"{} {}",
    ],
)  # fmt: skip
def test_strict_json_refuses(raw: bytes) -> None:
    with pytest.raises(ValueError) as err:
        pp.strict_json(raw)
    assert str(err.value) == "parse"
    assert err.value.__cause__ is None and err.value.__context__ is None


def test_strict_json_accepts() -> None:
    assert pp.strict_json(' {"a": [1, 1.5, "é\\ud83d\\ude00", null, true]} '.encode()) == {
        "a": [1, 1.5, "é\U0001f600", None, True]
    }


@pytest.mark.parametrize("exc", [RecursionError, MemoryError])
def test_strict_json_hides_resource_errors(
    monkeypatch: pytest.MonkeyPatch, exc: type[Exception]
) -> None:
    def fail(*_a: Any, **_k: Any) -> Any:
        raise exc("SECRET")

    monkeypatch.setattr(pp.json, "loads", fail)
    with pytest.raises(ValueError) as err:
        pp.strict_json(b"{}")
    assert str(err.value) == "parse" and err.value.__context__ is None


def reason(call: Callable[[], Any]) -> str:
    with pytest.raises(pp.BodyRefused) as err:
        call()
    assert str(err.value) == err.value.reason
    return err.value.reason


def test_scan_limits() -> None:
    deep = b"[" * 64 + b"]" * 64
    pp.scan(deep)
    assert reason(lambda: pp.scan(b"[" + deep + b"]")) == "size"
    mixed = b'{"a":[' * 32 + b"]}" * 32
    pp.scan(mixed)
    assert reason(lambda: pp.scan(b"[" + mixed + b"]")) == "size"
    many = b"[" + b"," * (pp.MAX_STRUCTURE - 2) + b"]"
    pp.scan(many)
    assert reason(lambda: pp.scan(many[:-1] + b",]")) == "size"
    many = b"[]" * (pp.MAX_STRUCTURE // 2)
    pp.scan(many)
    assert reason(lambda: pp.scan(many + b"{")) == "size"


def test_scan_skips_strings() -> None:
    inside = b"[{,}]" * 300_000
    for text in (inside, b'\\"' + inside, inside + b'\\"', inside + b"\\\\", b"\\\\\\" + b'"['):
        pp.scan(b'{"a":"' + text + b'"}')
    for text in (b"\\", b"\\\\\\"):
        assert reason(lambda text=text: pp.scan(b'["' + text + b'"]')) == "parse"  # type: ignore[misc]


@pytest.mark.parametrize(
    "raw", [b'"', b'["a', b'"\\', b"]", b"[}", b"{]", b"[[]", b"{", b"[]]", b'["a\\"]']
)
def test_scan_finds_broken_structure(raw: bytes) -> None:
    assert reason(lambda: pp.scan(raw)) == "parse"


def test_the_first_scan_problem_wins() -> None:
    most = b"[]" * (pp.MAX_STRUCTURE // 2)
    assert reason(lambda: pp.scan(most + b'"')) == "parse"
    assert reason(lambda: pp.scan(b"]" + b"[" * 65)) == "parse"
    assert reason(lambda: pp.scan(b"[" * 65 + b"}")) == "size"


# --- bodies -----------------------------------------------------------------------------------


def body(**over: Any) -> Doc:
    """A body like Claude Code's."""
    doc: Doc = {
        "model": SONNET,
        "max_tokens": 32_000,
        "system": [{"type": "text", "text": "s", "cache_control": {"type": "ephemeral"}}],
        "tools": [
            {"name": "Read", "input_schema": {"type": "object", "properties": {}}},
            {"type": "custom", "name": "X", "input_schema": {}},
            {"type": "bash_20250124", "name": "bash"},
        ],
        "messages": [
            {"role": "user", "content": "hello"},
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "t", "signature": "s"},
                    {"type": "tool_use", "id": "1", "name": "Read", "input": {"path": "/a"}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "1",
                        "content": [{"type": "text", "text": "x"}],
                    }
                ],
            },
        ],
        "stream": True,
        "thinking": {"type": "adaptive"},
        "context_management": {"edits": [{"type": "clear_tool_uses_20250919"}]},
    }
    return {k: v for k, v in (doc | over).items() if v is not DROP}


DROP = object()
TYPES = [
    "text", "ephemeral", "thinking", "tool_use", "server_tool_use", "tool_result", "image",
    "document", "search_result", "tool_reference", "tool_addition", "tool_removal", "other",
    "tool_use_x",
]  # fmt: skip
OPTIONAL = ["stream", "thinking", "context_management", "speed", "service_tier"]


@pytest.fixture(scope="module")
def policy(tmp_path_factory: pytest.TempPathFactory) -> pp.Policy:
    doc = valid()
    doc[SC]["fields"] += OPTIONAL
    doc[SC]["content_types"] = TYPES
    return load(tmp_path_factory.mktemp("policy"), doc)


@pytest.fixture(scope="module")
def record(tmp_path_factory: pytest.TempPathFactory) -> pp.Policy:
    return pp.record_policy(write(tmp_path_factory.mktemp("record"), valid()), SONNET)


def check(policy: pp.Policy, doc: Any, *, count: bool = False) -> pp.Accepted:
    raw = doc if isinstance(doc, bytes) else json.dumps(doc).encode()
    return pp.check_body(policy, raw, count_tokens=count)


def why(policy: pp.Policy, doc: Any, *, count: bool = False) -> str:
    return reason(lambda: check(policy, doc, count=count))


def user(*blocks: Any) -> list[Any]:
    return [{"role": "user", "content": list(blocks)}]


def test_a_normal_body_is_accepted(policy: pp.Policy) -> None:
    assert check(policy, body()) == pp.Accepted(
        model=SONNET,
        max_tokens=32_000,
        media=False,
        fields=frozenset(body()),
        tool_types=frozenset({"custom", "bash_20250124"}),
        context_edits=frozenset({"clear_tool_uses_20250919"}),
        content_types=frozenset({"text", "ephemeral", "thinking", "tool_use", "tool_result"}),
        expanded=0,
    )
    small = {"model": HAIKU, "max_tokens": 1, "messages": []}
    assert check(policy, small).model == HAIKU


EDIT = {"type": "clear_tool_uses_20250919"}
REASONS: list[tuple[str, Doc, Doc]] = [  # (reason, what breaks it, the same corrected)
    ("field", {"metadata": {}}, {}),
    *(("field", {name: None}, {}) for name in sorted(pp.NEVER_FIELDS)),
    ("field", {"messages": DROP}, {}),
    ("field", {"messages": {}}, {}),
    ("field", {"messages": None}, {}),
    ("field", {"system": {}}, {"system": "text"}),
    ("field", {"system": None}, {"system": []}),
    ("field", {"tools": {}}, {"tools": []}),
    ("field", {"tools": None}, {"tools": DROP}),
    ("field", {"tools": ["x"]}, {"tools": [{}]}),
    ("field", {"context_management": []}, {"context_management": {}}),
    ("model", {"model": OPUS}, {"model": HAIKU}),
    ("model", {"model": SONNET + "[1m]"}, {}),
    ("model", {"model": DROP}, {}),
    ("model", {"model": None}, {}),
    ("model", {"model": [SONNET]}, {}),
    ("edit", {"context_management": {"edits": [], "x": 1}}, {"context_management": {"edits": []}}),
    ("edit", {"context_management": {"edits": None}}, {"context_management": None}),
    ("edit", {"context_management": {"edits": {}}}, {}),
    ("edit", {"context_management": {"edits": ["x"]}}, {}),
    ("edit", {"context_management": {"edits": [{}]}}, {}),
    ("edit", {"context_management": {"edits": [{"type": []}]}}, {}),
    ("edit", {"context_management": {"edits": [EDIT, {"type": "other"}]}}, {}),
    ("edit", {"context_management": {"edits": [{"type": "compact_20260112"}]}}, {}),
    ("max_tokens", {"max_tokens": DROP}, {}),
    *(("max_tokens", {"max_tokens": v}, {}) for v in (None, 0, -1, True, 1.0, "1", [1])),
    ("max_tokens", {"max_tokens": OUT + 1}, {"max_tokens": OUT}),
    *(("tool", {"tools": [{"type": v}]}, {}) for v in (None, 1, [], {}, "other", "")),
    *(("tool", {"tools": [{"type": p + "_1"}]}, {}) for p in pp.SERVER_TOOL_PREFIXES),
    *(("speed", {"speed": v}, {"speed": "standard"}) for v in ("fast", None, 1, [])),
    *(("tier", {"service_tier": v}, {"service_tier": "auto"}) for v in ("priority", None, [])),
    ("tier", {"service_tier": "standard"}, {"service_tier": "standard_only"}),
]


@pytest.mark.parametrize(("expected", "broken", "corrected"), REASONS)
def test_each_reason(policy: pp.Policy, expected: str, broken: Doc, corrected: Doc) -> None:
    assert why(policy, body(**broken)) == expected
    check(policy, body(**corrected))


def test_parse_and_size(policy: pp.Policy) -> None:
    for raw in (b"", b"[]", b'"x"', b"null", b"{", b'{"model":1,"model":1}', b"\xff{}"):
        assert why(policy, raw) == "parse"
    raw = json.dumps(body()).encode()
    padded = raw + b" " * (pp.MAX_BODY - len(raw))
    check(policy, padded)
    assert why(policy, padded + b" ") == "size"


def test_the_first_reason_wins(policy: pp.Policy) -> None:
    broken: list[tuple[str, Doc]] = [
        ("field", {"metadata": 1}),
        ("model", {"model": "x"}),
        ("edit", {"context_management": {"edits": [{"type": "x"}]}}),
        ("block", {"messages": user({"type": "unlisted"})}),
        ("source", {"system": [{"type": "document", "source": {"type": "url"}}]}),
        ("max_tokens", {"max_tokens": 0}),
        ("tool", {"tools": [{"type": "x"}]}),
        ("speed", {"speed": "fast"}),
        ("tier", {"service_tier": "priority"}),
    ]
    for (first, a), (second, b) in itertools.pairwise(broken):
        assert why(policy, body(**b)) == second
        assert why(policy, body(**a, **b)) == first
    raw = json.dumps(body(metadata=1)).encode()
    assert why(policy, raw[:-1] + b',"model":1}') == "parse"
    assert why(policy, b" " * pp.MAX_BODY + b"{{") == "size"


def test_the_limits_stop_the_parser(policy: pp.Policy, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("the parser ran")

    monkeypatch.setattr(pp.json, "loads", fail)
    for raw, expected in (
        (b"[" * 65 + b"]" * 65, "size"),
        (b"[" + b"," * pp.MAX_STRUCTURE + b"]", "size"),
        (b" " * (pp.MAX_BODY + 1), "size"),
        (b'{"a":"', "parse"),
    ):
        assert why(policy, raw) == expected
    with pytest.raises(AssertionError):
        check(policy, b"{}")


def test_never_fields_and_compaction_in_every_mode(policy: pp.Policy, record: pp.Policy) -> None:
    for mode in (policy, record):
        for name in pp.NEVER_FIELDS:
            assert why(mode, body(**{name: {}})) == "field"
        for edit in ("compact_20260112", "compact_x", "compact"):
            edits = {"edits": [{"type": edit}]}
            assert why(mode, body(context_management=edits)) == "edit"


def test_record_mode_accepts_and_records_the_rest(record: pp.Policy) -> None:
    types = [f"{p}_1" for p in pp.SERVER_TOOL_PREFIXES]
    got = check(
        record,
        body(
            new_field=1,
            model=OPUS,
            tools=[{"type": t} for t in types],
            context_management={"edits": [{"type": "new_edit"}]},
        ),
    )
    assert got.model == OPUS and "new_field" in got.fields
    assert got.tool_types == set(types) and got.context_edits == {"new_edit"}
    url = user({"type": "image", "source": {"type": "url"}})
    assert why(record, body(messages=url)) == "source"
    assert why(record, body(speed="fast")) == "speed"
    assert why(record, body(tools=[{"type": None}])) == "tool"
    assert why(record, body(max_tokens=OUT + 1)) == "max_tokens"


def test_the_refused_model_is_kept_only_in_record_mode(
    policy: pp.Policy, record: pp.Policy
) -> None:
    def refused_model(mode: pp.Policy, doc: Doc) -> str | None:
        with pytest.raises(pp.BodyRefused) as err:
            check(mode, doc)
        assert str(err.value) == err.value.reason and err.value.args == (err.value.reason,)
        return err.value.model

    longest = "claude-" + "a" * 93
    for name in ("claude-sonnet-6", longest):
        assert refused_model(record, body(model=name)) == name
        assert refused_model(policy, body(model=name)) is None
    for name in (longest + "a", "claude-x[1m]", "SECRET", "", None, ["claude-x"]):
        assert refused_model(record, body(model=name)) is None
    assert refused_model(record, body(speed="fast")) is None


B64 = {"type": "base64", "media_type": "image/png", "data": "AA=="}


def _places(block: Any) -> dict[str, Doc]:
    """``block`` at each place of the content."""
    result = {"type": "tool_result", "tool_use_id": "1", "content": [block]}
    inner = {"type": "document", "source": {"type": "content", "content": [result]}}
    return {
        "system": {"system": [block]},
        "message": {"messages": user(block)},
        "single": {"messages": [{"role": "user", "content": block}]},
        "tool_result": {"messages": user(result)},
        "nested": {"messages": user(inner)},
    }


@pytest.mark.parametrize("place", _places(None))
def test_sources_and_media_in_content(policy: pp.Policy, place: str) -> None:
    def put(block: Any) -> Doc:
        return body(**_places(block)[place])

    for source in (
        {"type": "url", "url": "x"},
        {"type": "file", "file_id": "x"},
        {"type": "other"},
        {"type": ""},
        {},
        {"type": None},
        {"type": ["base64"]},
        {"type": {}},
    ):
        for kind in ("image", "document", "other"):
            assert why(policy, put({"type": kind, "source": source})) == "source"
        assert why(policy, put({"source": source})) == "source"
    media: list[Any] = [
        {"type": "image", "source": B64},
        {"type": "document", "source": B64},
        {"type": "other", "source": B64},
        {"type": "document", "source": {"type": "text", "data": "x"}},
        {"type": "image"},
    ]
    for block in media:
        assert check(policy, put(block)).media
    plain: list[Any] = [
        {"type": "search_result", "source": "https://example.com", "content": []},
        {"type": "text", "text": 'an image: {"source": {"type": "url"}}'},
        {"type": "other", "source": {"type": "text"}},
        {"type": "other", "source": None},
        "image",
    ]
    for block in plain:
        assert check(policy, put(block)).media is (place == "nested")  # inside a document


URL_INPUT = {"source": {"type": "url"}, "x": [{"type": "image"}, {"source": {"type": "file"}}]}


def test_tools_and_tool_inputs_are_not_content(policy: pp.Policy, record: pp.Policy) -> None:
    for kind in ("string", ["string", "null"]):
        schema = {"type": "object", "properties": {"source": {"type": kind}, "type": {}}}
        tool = {"name": "x", "input_schema": schema, "source": {"type": "url"}}
        assert not check(policy, body(tools=[tool])).media
    for kind in ("tool_use", "server_tool_use"):
        assert not check(policy, body(messages=user({"type": kind, "input": URL_INPUT}))).media
        whole = {"type": kind, "input": {"type": "image"}}
        assert not check(policy, body(messages=user(whole))).media
        assert check(policy, body(messages=user(whole | {"content": [{"type": "image"}]}))).media
        beside = {"type": kind, "input": {}, "content": [URL_INPUT]}
        assert why(policy, body(messages=user(beside))) == "source"
    mcp = {"type": "mcp_tool_use", "input": URL_INPUT}
    got = check(record, body(messages=user(mcp)))
    assert not got.media and got.content_types >= {"mcp_tool_use"}
    assert "image" not in got.content_types
    assert why(record, body(messages=user(mcp | {"content": [URL_INPUT]}))) == "source"
    for other in ("tool_result", "text", "tool_use_x"):
        block = {"type": other, "input": URL_INPUT}
        assert why(policy, body(messages=user(block))) == "source"
        image = {"type": other, "input": {"type": "image"}}
        assert check(policy, body(messages=user(image))).media
    assert why(policy, body(messages=user({"input": URL_INPUT}))) == "source"


def inline_tool(definition: Any, **tool: Any) -> Doc:
    wrapper = {"type": "tool_definition", "definition": definition} | tool
    return {
        "type": "tool_addition",
        "tool": {k: v for k, v in wrapper.items() if v is not DROP},
    }


DEFINITIONS: list[Doc] = [
    {"type": "web_search_20260318", "name": "web_search"},
    {"name": "x", "input_schema": {"type": "object", "properties": {"a": {}}}},
    {"type": "mcp_toolset", "mcp_server_name": "calendar"},
]


@pytest.mark.parametrize("definition", DEFINITIONS)
@pytest.mark.parametrize("place", [*_places(None), "system message"])
def test_inline_tool_definitions_are_refused(
    policy: pp.Policy, record: pp.Policy, definition: Doc, place: str
) -> None:
    def put(block: Any) -> Doc:
        if place == "system message":
            return body(messages=[*user({"type": "text"}), {"role": "system", "content": [block]}])
        return body(**_places(block)[place])

    assert why(policy, put(inline_tool(definition))) == "block"
    got = check(record, put(inline_tool(definition)))
    assert got.content_types >= {"tool_addition", "tool_definition"}
    for bad in (DROP, None, 1, ["tool_definition"], {}):
        for mode in (policy, record):
            assert why(mode, put(inline_tool(definition, type=bad))) == "block"
    for kind in ("tool_addition", "tool_removal"):
        reference = {"type": kind, "tool": {"type": "tool_reference", "name": "Read"}}
        assert check(policy, put(reference)).content_types >= {kind, "tool_reference"}
        mcp = {"type": kind, "tool": {"type": "mcp_toolset_reference", "server_name": "x"}}
        assert why(policy, put(mcp)) == "block"
        assert "mcp_toolset_reference" in check(record, put(mcp)).content_types


def test_a_tool_key_that_is_not_an_object_is_plain(policy: pp.Policy) -> None:
    for value in ("x", None, 1, [], [{"a": 1}]):
        check(policy, body(messages=user({"type": "other", "tool": value})))


@pytest.mark.parametrize("place", _places(None))
def test_content_types(policy: pp.Policy, record: pp.Policy, place: str) -> None:
    def put(block: Any) -> Doc:
        return body(**_places(block)[place])

    assert why(policy, put({"type": "unlisted"})) == "block"
    assert "unlisted" in check(record, put({"type": "unlisted"})).content_types
    assert "other" in check(policy, put({"type": "other"})).content_types
    for bad in (None, 1, True, ["text"], {}):
        for mode in (policy, record):
            assert why(mode, put({"type": bad})) == "block"
    assert check(policy, put({"text": "no type"})).model == SONNET
    cached = {"type": "text", "cache_control": {"type": "persistent"}}
    assert why(policy, put(cached)) == "block"
    nested = {"type": "other", "x": {"y": [[{"type": "unlisted"}]]}}
    assert why(policy, put(nested)) == "block"


def test_what_is_not_a_content_type(policy: pp.Policy) -> None:
    for source in ("base64", "text", "content"):
        block = {"type": "document", "source": {"type": source, "x": {"type": "text"}}}
        types = check(policy, body(system=[], messages=user(block))).content_types
        assert types == {"document", "text"}
        block["source"] = {"type": source, "x": {"type": "unlisted"}}
        assert why(policy, body(messages=user(block))) == "block"
    for nested in ([{"type": "unlisted"}], [[{"type": "base64"}]]):
        assert why(policy, body(messages=user({"type": "text", "source": nested}))) == "block"
    call = {"type": "tool_use", "input": {"type": "unlisted", "x": [{"type": []}]}}
    tool = {"name": "x", "input_schema": {"type": "object", "x": {"type": []}}}
    doc = body(system=[], tools=[tool], messages=user(call))
    assert check(policy, doc).content_types == {"tool_use"}


def test_block_comes_before_source(policy: pp.Policy, record: pp.Policy) -> None:
    source = {"type": "image", "source": {"type": "url"}}
    for bad in ({"type": "unlisted"}, {"type": []}, {"tool": {}}):
        deep = {"type": "other", "x": [[bad]]}
        for pair in ((source, bad), (bad, source), (source, deep), (deep, source)):
            assert why(policy, body(messages=user(*pair))) == "block"
        assert why(policy, body(system=[source], messages=user(bad))) == "block"
        assert why(policy, body(system=[bad], messages=user(source))) == "block"
    assert why(record, body(messages=user(source, {"type": []}))) == "block"
    assert why(policy, body(messages=user(source))) == "source"


def test_record_mode_skips_only_real_definitions(record: pp.Policy) -> None:
    schema = {"properties": {"source": {"type": "string"}, "x": {"type": "image"}}}
    hidden = {"name": "x", "input_schema": schema, "y": {"type": []}}
    got = check(record, body(system=[], messages=user(inline_tool(hidden))))
    assert got.content_types == {"tool_addition", "tool_definition"} and not got.media
    for kind in ("other", "tool_definitions"):
        doc = body(messages=user({"type": kind, "definition": {"input_schema": schema}}))
        assert why(record, doc) == "source"
        image = {"type": kind, "definition": {"type": "image"}}
        assert check(record, body(messages=user(image))).media
    beside = {"type": "tool_definition", "x": {"source": {"type": "url"}}}
    assert why(record, body(messages=user(beside))) == "source"


def test_references_expand(policy: pp.Policy, record: pp.Policy) -> None:
    small = {"name": "a", "input_schema": {}}
    large = {"type": "custom", "name": "b", "description": "é" * 50}
    size = len(json.dumps(large))
    assert size > 300 + len(json.dumps(small)) - 60
    ref = {"type": "tool_reference", "tool_name": "a"}

    def expanded(*blocks: Any, mode: pp.Policy = policy, **over: Any) -> int:
        return check(
            mode, body(**({"tools": [small, large]} | over), messages=user(*blocks))
        ).expanded

    for tools in ([small, large], [large, small]):
        for count in (0, 1, 2, 40):
            assert expanded(*[ref] * count, tools=tools) == count * size
            in_result = {"type": "tool_result", "content": [ref] * count}
            assert expanded(in_result, ref, tools=tools) == (count + 1) * size
    addition = {"type": "tool_addition", "tool": {"type": "tool_reference", "name": "a"}}
    assert expanded(ref, addition) == 2 * size
    assert expanded({"type": "tool_use", "input": ref}) == 0
    assert expanded({"type": "text", "text": "tool_reference"}) == 0
    assert expanded(ref, tools=[small]) == len(json.dumps(small))
    for tools in ([], DROP):
        assert expanded(ref, tools=tools) == 0
    typed = {"type": "bash_20250124", "name": "bash"}
    for tools in ([typed], [small, typed], [typed, large]):
        assert expanded(ref, tools=tools) == pp.MAX_CTX
        assert expanded({"type": "text"}, tools=tools) == 0
    assert expanded(ref, ref, mode=record, tools=[small, large]) == 2 * size


def test_null_is_not_absent(policy: pp.Policy) -> None:
    for over, expected in (
        ({"speed": None}, "speed"),
        ({"service_tier": None}, "tier"),
        ({"tools": [{"type": None}]}, "tool"),
        ({"max_tokens": None}, "max_tokens"),
    ):
        assert why(policy, body(**over)) == expected
    assert check(policy, body(context_management=None)).context_edits == frozenset()


def test_count_tokens(policy: pp.Policy) -> None:
    broken = body(
        context_management={"edits": [{"type": "compact_1"}]},
        messages=user({"type": "image", "source": {"type": "url"}}),
        max_tokens=DROP,
        speed="fast",
        service_tier="priority",
        tools=[
            {"type": "web_search_1"}, {"type": "custom"}, {},
            *({"type": v} for v in (None, 1, [], {})),
        ],
    )  # fmt: skip
    assert check(policy, broken, count=True) == pp.Accepted(
        model=SONNET,
        max_tokens=None,
        media=False,
        fields=frozenset(broken),
        tool_types=frozenset({"web_search_1", "custom"}),
        context_edits=frozenset(),
        content_types=frozenset(),
        expanded=0,
    )
    inline = user({"type": "unlisted"}, {"type": []}, inline_tool({"type": "web_search_1"}))
    inline[0]["content"].append({"type": "tool_reference", "tool_name": "x"})
    got = check(policy, body(messages=inline), count=True)
    assert got.content_types == frozenset() and got.expanded == 0
    assert check(policy, body(), count=True).max_tokens is None
    for expected, over in (("field", {"x": 1}), ("field", {"tools": [1]}), ("model", {"model": 1})):
        assert why(policy, body(**over), count=True) == expected
    assert why(policy, b"[", count=True) == why(policy, b"[]", count=True) == "parse"
    assert why(policy, b"[" * 65, count=True) == "size"


def test_long_names(record: pp.Policy) -> None:
    ok, a, b = "n" * 100, "n" * 100 + "a", "n" * 100 + "b"
    for make, read in (
        (lambda n: {n: 1}, lambda r: r.fields),
        (lambda n: {"tools": [{"type": n}]}, lambda r: r.tool_types),
        (
            lambda n: {"system": [], "messages": user({"type": n})},
            lambda r: r.content_types,
        ),
        (lambda n: {"context_management": {"edits": [{"type": n}]}}, lambda r: r.context_edits),
    ):
        assert ok in read(check(record, body(**make(ok))))
        short = [read(check(record, body(**make(n)))) - set(body()) for n in (a, b)]
        assert short[0] != short[1]
        for names in short:
            (name,) = names
            assert re.fullmatch(r"sha256:[0-9a-f]{16}", name)


def _with_secrets(doc: Doc) -> Doc:
    """``doc`` with a secret wherever it changes no reason."""
    doc = copy.deepcopy(doc)
    text = {"type": "text", "text": "SECRET"}
    if isinstance(doc.get("messages"), list):
        doc["messages"] += user(text, {"type": "tool_use", "input": {"SECRET": "SECRET"}})
    if isinstance(doc.get("system"), list):
        doc["system"].append(text)
    if isinstance(doc.get("tools"), list):
        doc["tools"].append({"name": "SECRET", "input_schema": {"SECRET": "SECRET"}})
    return doc


def test_a_name_that_looks_like_a_hash_stays_different(record: pp.Policy) -> None:
    long = "n" * 101
    (hashed,) = check(record, body(**{long: 1})).fields - set(body())
    both = check(record, body(**{long: 1, hashed: 1})).fields - set(body())
    assert hashed in both and len(both) == 2


def test_reasons_hold_no_content(policy: pp.Policy) -> None:
    for expected, broken, _ in REASONS:
        doc = _with_secrets({k: v for k, v in body(**broken).items()})
        assert "SECRET" in json.dumps(doc) and why(policy, doc) == expected
    docs: list[Any] = [_with_secrets(body(**broken)) for _, broken, _ in REASONS]
    docs += [body(max_tokens="SECRET"), b'["SECRET",' + b"[" * 65]
    docs += [body(context_management={"edits": [{"type": "compact_SECRET"}]})]
    docs += [body(context_management={"SECRET": 1}), body(tools=["SECRET"])]
    docs += [
        body(SECRET=1),
        body(model="SECRET"),
        body(speed="SECRET"),
        body(service_tier="SECRET"),
    ]
    docs += [
        body(tools=[{"type": "SECRET"}]),
        b'{"SECRET": "SECRET',
        b'["SECRET"]',
        b'{"SECRET":x}',
    ]
    docs += [body(context_management={"edits": [{"type": "SECRET"}]})]
    docs += [body(messages=user({"type": "SECRET"})), body(messages=user({"type": ["SECRET"]}))]
    docs += [body(messages=user({"source": {"type": "SECRET"}})), b'{"SECRET":1,"SECRET":2}']
    for doc in docs:
        with pytest.raises(pp.BodyRefused) as err:
            check(policy, doc)
        exc = err.value
        assert exc.__cause__ is None and exc.__context__ is None and exc.model is None
        assert "SECRET" not in f"{exc} {exc!r} {exc.args}"


def damage(rng: random.Random, raw: bytes, pieces: list[bytes]) -> bytes:
    """One to three random changes: cut, insert, replace or repeat."""
    for _ in range(rng.randint(1, 3)):
        a = rng.randint(0, len(raw))
        b = min(len(raw), a + rng.choice([0, 1, 2, 10, 100]))
        match rng.randrange(4):
            case 0:
                raw = raw[:a] + raw[b:]
            case 1:
                raw = raw[:a] + rng.choice(pieces) + raw[a:]
            case 2:
                raw = raw[:a] + rng.choice(pieces) + raw[b:]
            case _:
                raw = raw[:b] + raw[a:]
    return raw


PIECES = [
    b"{", b"}", b"[", b"]", b",", b":", b'"', b"\\", b"null", b"1e999", b"NaN", b"\xff", b"[]",
    b'{"type":[]}', b'{"type":"tool_reference"},', b'{"tool":{}},', b'"type":"tool_definition"',
    b'"type":"url"', b'"source":{}', b"-1", b"true", b"\\ud800", b"\x00",
]  # fmt: skip


def test_hostile_bytes_only_raise_body_refused(policy: pp.Policy, record: pp.Policy) -> None:
    rng = random.Random(0)
    image = {"type": "image", "source": B64}
    good = json.dumps(body(messages=[*body()["messages"], *user(image)])).encode()
    outcomes = set()
    for n in range(3_000):
        raw = damage(rng, good, PIECES) if n % 10 else rng.randbytes(rng.randrange(200))
        for mode in (policy, record):
            for count in (False, True):
                try:
                    accepted = check(mode, raw, count=count)
                except pp.BodyRefused as exc:
                    outcomes.add(exc.reason)
                else:
                    outcomes.add("accepted")
                    if accepted.max_tokens is not None:
                        size = len(raw)
                        out = accepted.max_tokens
                        amount = res(
                            mode, accepted.model, size, out,
                            media=accepted.media, more=accepted.expanded,
                        )  # fmt: skip
                        assert amount <= mode.max_reservation
    assert {"accepted", "parse", "field"} <= outcomes


@pytest.mark.parametrize("exc", [RecursionError, MemoryError])
@pytest.mark.parametrize("where", ["scan", "_search", "json.loads"])
def test_resource_errors_are_refusals(
    policy: pp.Policy, monkeypatch: pytest.MonkeyPatch, where: str, exc: type[Exception]
) -> None:
    def fail(*_a: Any, **_k: Any) -> Any:
        raise exc("SECRET")

    if where == "json.loads":
        monkeypatch.setattr(pp.json, "loads", fail)
    else:
        monkeypatch.setattr(pp, where, fail)
    with pytest.raises(pp.BodyRefused) as err:
        check(policy, json.dumps(body()).encode())
    assert err.value.reason == "parse" and err.value.__context__ is None


def test_short_names_hashes_long_or_hashlike_names() -> None:
    short, long_name = "a.tool-1", "x" * (pp.MAX_NAME + 1)
    out = pp.short_names([short, long_name, pp.HASHED + "deadbeef"])
    assert short in out  # a short, ordinary name is kept verbatim
    hashed = out - {short}
    assert all(h.startswith(pp.HASHED) for h in hashed)  # long and hash-like both hashed
    assert len(out) == 3 and pp.short_names([short]) == frozenset({short})
    # an exactly-MAX_NAME name is still verbatim; one over is hashed and stays distinct
    edge = "y" * pp.MAX_NAME
    assert pp.short_names([edge]) == frozenset({edge})
    assert pp.short_names([long_name]) != pp.short_names([long_name + "z"])
