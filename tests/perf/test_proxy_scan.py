"""`bench.proxy_policy.scan` is linear, whatever the body is (plan 2026-11-30-e4-proxy-rules.md)."""

from __future__ import annotations

import time
from collections.abc import Callable

import pytest
from perfutil import perf_factor

from bench import proxy_policy as pp

SIZE = pp.MAX_BODY - 1


def _string(pair: bytes) -> bytes:
    return b'"' + pair * ((SIZE - 2) // len(pair))


# built inside each test: on Linux, forked workers of other perf tests inherit what is kept here,
# and it counts towards their memory limit
INPUTS: dict[str, tuple[Callable[[], bytes], bool]] = {
    "text": (lambda: _string(b"a") + b'"', True),
    "backslashes": (lambda: _string(b"\\\\") + b'"', True),
    "quotes": (lambda: _string(b'\\"') + b'"', True),
    "open text": (lambda: _string(b"a"), False),
    "open backslashes": (lambda: _string(b"\\\\"), False),
    "open quotes": (lambda: _string(b'\\"'), False),
    "spaces": (lambda: b" " * SIZE, True),
    "empty strings": (lambda: b'"" ' * (SIZE // 3), True),
    "digits": (lambda: b"1" * SIZE, True),
}


@pytest.mark.perf
@pytest.mark.parametrize("name", INPUTS)
def test_scan_is_linear(name: str) -> None:
    build, valid = INPUTS[name]
    raw = build()
    assert SIZE - 3 <= len(raw) <= SIZE
    start = time.perf_counter()
    if valid:
        pp.scan(raw)
    else:
        with pytest.raises(pp.BodyRefused) as err:
            pp.scan(raw)
        assert err.value.reason == "parse"
    assert time.perf_counter() - start < 5 * perf_factor()
