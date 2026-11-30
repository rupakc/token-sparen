"""`bench.proxy_policy.scan` is linear, whatever the body is (plan 2026-11-30-e4-proxy-rules.md)."""

from __future__ import annotations

import time

import pytest
from perfutil import perf_factor

from bench import proxy_policy as pp

SIZE = pp.MAX_BODY - 1


def _string(pair: bytes) -> bytes:
    return b'"' + pair * ((SIZE - 2) // len(pair))


INPUTS = {
    "text": (_string(b"a") + b'"', True),
    "backslashes": (_string(b"\\\\") + b'"', True),
    "quotes": (_string(b'\\"') + b'"', True),
    "open text": (_string(b"a"), False),
    "open backslashes": (_string(b"\\\\"), False),
    "open quotes": (_string(b'\\"'), False),
    "spaces": (b" " * SIZE, True),
    "empty strings": (b'"" ' * (SIZE // 3), True),
    "digits": (b"1" * SIZE, True),
}


@pytest.mark.perf
@pytest.mark.parametrize("name", INPUTS)
def test_scan_is_linear(name: str) -> None:
    raw, valid = INPUTS[name]
    assert SIZE - 3 <= len(raw) <= SIZE
    start = time.perf_counter()
    if valid:
        pp.scan(raw)
    else:
        with pytest.raises(pp.BodyRefused) as err:
            pp.scan(raw)
        assert err.value.reason == "parse"
    assert time.perf_counter() - start < 5 * perf_factor()
