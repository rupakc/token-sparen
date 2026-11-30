"""What a response costs and which of its bytes may be sent before the charge is synced (plan
``2026-11-30-e4-proxy-rules.md``; spec ``2026-11-30-e4-credential-proxy.md``, D4 and D5).

A `Meter` reads a copy of one response. `Meter.feed` says how many bytes may be sent so far:
of a stream, only whole events that were parsed and found to be ordinary; of everything else,
all but the last byte. At the first final event, parse error or limit, a stream is frozen, so a
client never sees the end of a response whose charge is not in the journal.

A cost is ``known`` only if everything about the response is clear. Otherwise the charge is the
whole reservation. No response raises an error, and results hold no response text.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, TypeGuard

from bench.proxy_policy import ModelRules, ceil_sum, exact, strict_json
from bench.streamjson import CACHE_WRITE_1H, CACHE_WRITE_5M, PRICE_TABLE

MAX_EVENT = 16 * 1024 * 1024
MAX_JSON = 64 * 1024 * 1024
MAX_COUNT = 1_000_000_000
US_FACTOR = Decimal("1.1")
FAST_FACTOR = Decimal(2)
SPEND_CODE = "enforced_spend_limit_reached"
SPEND_TEXTS = (
    "You have reached your specified API usage limits",
    "You have reached your specified workspace API usage limits",
)
_FINAL = frozenset({"message_stop", "error"})
_COUNTS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)
_WRITE_5M, _WRITE_1H = "ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens"
_EOL = re.compile(rb"[\r\n]")
_BOM = b"\xef\xbb\xbf"

Cost = Literal["known", "estimated"]
ChargeReason = Literal[
    "ok",
    "http_error",
    "us_location",
    "fast_speed",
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
    "speed",
    "tier",
    "too_large",
]
Stop = Literal["overcharge", "provider"]
_Odd = Literal["location", "speed", "tier"]
_ODD: tuple[_Odd, ...] = ("location", "speed", "tier")


@dataclass(frozen=True)
class Charge:
    amount: int
    cost: Cost
    reason: ChargeReason
    usage: dict[str, int] | None  # the counts that were priced
    stop: Stop | None
    error_event: bool  # an `error` event was seen before parsing stopped


# --- usage ------------------------------------------------------------------------------------


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _valid(value: Any) -> TypeGuard[int]:
    return type(value) is int and 0 <= value <= MAX_COUNT


def _zero(value: Any) -> bool:
    """0 or null, where ``False`` and ``0.0`` are not 0."""
    return value is None or (type(value) is int and value == 0)


def _counts(usage: Any) -> tuple[int, int, int, int] | None:
    """Input, output, cache reads and cache writes; None if one is not valid."""
    if not isinstance(usage, dict):
        return None
    inp, out, read, write = (usage.get(name) for name in _COUNTS)
    read, write = (0 if v is None else v for v in (read, write))
    if _valid(inp) and _valid(out) and _valid(read) and _valid(write):
        return inp, out, read, write
    return None


def _split(usage: Mapping[str, Any], total: int) -> tuple[int, int] | None:
    """5-minute and 1-hour cache writes; None if their price is unclear."""
    split = usage.get("cache_creation")
    if split is None:
        return (0, 0) if total == 0 else None
    if not isinstance(split, dict):
        return None
    if total == 0:
        return (0, 0) if all(map(_zero, split.values())) else None
    w5m, w1h = split.get(_WRITE_5M), split.get(_WRITE_1H)
    others = (v for k, v in split.items() if k not in (_WRITE_5M, _WRITE_1H))
    if not (_valid(w5m) and _valid(w1h) and w5m + w1h == total and all(map(_zero, others))):
        return None
    return w5m, w1h


def _iterations_agree(usage: Mapping[str, Any], counts: tuple[int, int, int, int]) -> bool:
    iterations = usage.get("iterations")
    if iterations is None:
        return True
    if not isinstance(iterations, list) or not iterations:
        return False
    sums = [0, 0, 0, 0]
    for entry in iterations:
        one = _counts(entry)
        if one is None or entry.get("type") != "message":
            return False
        sums = [a + b for a, b in zip(sums, one, strict=True)]
    return sums == list(counts)


# --- the meter --------------------------------------------------------------------------------


class Meter:
    """Reads one response: `feed` for its bytes in order, then `finish` once."""

    def __init__(
        self,
        rules: ModelRules,
        model: str,
        reserved: int,
        *,
        status: int,
        content_type: str | None,
        content_encoding: str | None,
    ) -> None:
        self._rules, self._price, self._reserved = rules, PRICE_TABLE[model], reserved
        self._status = status
        self._success = 200 <= status <= 299
        self._encoded = (content_encoding or "").strip().lower() not in ("", "identity")
        media_type = (content_type or "").partition(";")[0].strip().lower()
        self._stream = self._success and not self._encoded and media_type == "text/event-stream"
        self._finished = False
        self._total = 0  # bytes fed
        self._buf = bytearray()  # a stream: from the start of the open event; else: the body
        self._problem: Literal["too_large", "incomplete"] | None = None
        # nothing to read in an encoded body, and the status of a 402 says enough
        self._reading = not self._encoded and status != 402
        # stream parser; `_line` and `_pos` are positions in `_buf`
        self._released = 0
        self._frozen = False
        self._line = 0  # the start of the open line
        self._pos = 0  # everything before it was searched for the end of the line
        self._skip_lf = False  # the last byte was a `\r`
        self._first_line = True
        self._event: bytes | None = None
        self._bad_name = False  # an `event:` value is not UTF-8, even if another one follows
        self._data: list[bytes] = []
        # what the stream said
        self._starts = self._deltas = self._stops = 0
        self._ordered = True
        self._error_event = False
        self._us = self._fast = False  # seen in any usage
        self._odd: set[_Odd] = set()  # other values with an unclear price, in any usage
        self._message: dict[str, Any] = {}
        self._usage: Any = None
        self._bad_delta = False
        self._delta_output = False

    @property
    def buffered(self) -> int:
        """How many bytes of the response are in memory."""
        return len(self._buf) + sum(map(len, self._data))

    def feed(self, data: bytes) -> int:
        """Read ``data``; how many bytes of **all** data so far may be sent now."""
        if self._finished:
            raise RuntimeError("feed after finish")
        self._total += len(data)
        if self._reading:
            try:
                if self._stream:
                    self._buf += data
                    self._parse_lines()
                elif len(self._buf) + len(data) > MAX_JSON:
                    self._give_up("too_large")
                else:
                    self._buf += data
            except (RecursionError, MemoryError):
                self._give_up("incomplete")
        return self._released if self._stream else max(0, self._total - 1)

    def _give_up(self, problem: Literal["too_large", "incomplete"]) -> None:
        """Stop reading and free the memory; from now on, only the bytes are counted."""
        self._problem = problem
        self._reading = False
        self._frozen = True
        self._buf = bytearray()
        self._data = []

    # --- stream parser

    def _parse_lines(self) -> None:
        start = 0  # of the open event
        buf = self._buf
        while self._pos < len(buf):
            if self._skip_lf:
                self._skip_lf = False
                if buf[self._pos] == 0x0A:
                    self._pos += 1
                    if self._line == start:  # it belongs to the event that was just closed
                        start = self._pos
                        self._release(len(buf) - start)
                    self._line = self._pos
                    continue
            end = _EOL.search(buf, self._pos)
            if end is None:
                self._pos = len(buf)
                break
            line = bytes(buf[self._line : end.start()])
            self._skip_lf = end.group() == b"\r"
            self._pos = self._line = end.end()
            if self._first_line:
                self._first_line = False
                line = line.removeprefix(_BOM)
            if line:
                self._read_line(line)
                continue
            if self._pos - start > MAX_EVENT:
                return self._give_up("too_large")
            if not self._close_event():
                return self._give_up("incomplete")
            start = self._pos
            self._release(len(buf) - start)
        if len(buf) - start > MAX_EVENT:
            return self._give_up("too_large")
        del buf[:start]  # once per call, so that many small events stay linear
        self._pos -= start
        self._line -= start

    def _release(self, rest: int) -> None:
        if not self._frozen:
            self._released = self._total - rest

    def _read_line(self, line: bytes) -> None:
        name, _, value = line.partition(b":")
        if name == b"event":
            self._event = value.removeprefix(b" ")
            self._bad_name = self._bad_name or not _is_utf8(value)
        elif name == b"data":
            self._data.append(value.removeprefix(b" "))

    def _close_event(self) -> bool:
        """Read the event that just ended; False for a parse error."""
        name, lines = self._event, self._data
        self._event, self._data = None, []
        if self._bad_name:  # only now, so that cuts never change which problem is found first
            return False
        if name is None and not lines:
            return True
        event = _parse_object(b"\n".join(lines))
        kind = event.get("type") if event is not None else None
        if event is None or not isinstance(kind, str):
            return False
        if name is not None and name != kind.encode():
            return False
        if kind in _FINAL:
            self._frozen = True
        self._read_event(kind, event)
        return True

    def _read_event(self, kind: str, event: dict[str, Any]) -> None:
        message = _dict(event.get("message"))
        usage = event.get("usage")
        self._note(usage)
        self._note(message.get("usage"))
        if kind == "ping":
            return
        if self._stops:
            self._ordered = False  # something after the end
        if kind == "error":
            self._error_event = True
        elif kind == "message_stop":
            self._stops += 1
        elif kind == "message_start":
            self._starts += 1
            if self._starts == 1:
                self._message, self._usage = message, message.get("usage")
        elif kind == "message_delta":
            if not self._starts:
                self._ordered = False
                return
            self._deltas += 1
            self._merge(usage)

    def _note(self, usage: Any) -> None:
        """Keep what changes the price. These are not counts, so no later value hides them."""
        usage = _dict(usage)
        iterations = usage.get("iterations")
        for part in (usage, *(iterations if isinstance(iterations, list) else ())):
            part = _dict(part)
            geo, speed = part.get("inference_geo"), part.get("speed")
            if geo == "us":
                self._us = True
            elif geo is not None and not (isinstance(geo, str) and geo in self._rules.locations):
                self._odd.add("location")
            if speed == "fast":
                self._fast = True
            elif speed not in (None, "standard"):
                self._odd.add("speed")
            if part.get("service_tier") not in (None, "standard"):
                self._odd.add("tier")

    def _merge(self, usage: Any) -> None:
        """The counts are cumulative, so a later value replaces the earlier one."""
        if usage is None:
            return
        if not isinstance(usage, dict):
            self._bad_delta = True
            return
        self._delta_output = self._delta_output or _valid(usage.get("output_tokens"))
        if isinstance(self._usage, dict):
            self._usage = self._usage | {k: v for k, v in usage.items() if v is not None}

    # --- the charge

    def finish(self, *, complete: bool) -> Charge:
        """The charge; ``complete`` says that the upstream response ended normally."""
        if self._finished:
            raise RuntimeError("finish was called twice")
        self._finished = True
        if not self._success:
            return self._http_error(complete)
        try:
            return self._success_charge(complete)
        except (RecursionError, MemoryError):
            pass
        if self._us or self._fast:
            return self._premium_charge(None, None)
        return self._full("incomplete")

    def _success_charge(self, complete: bool) -> Charge:
        if self._encoded:
            return self._full("encoding")
        if not self._stream:
            complete = self._read_json() and complete
        elif self._buf:
            self._problem = "incomplete"  # an event without its empty line
        counts = None if self._bad_delta else _counts(self._usage)
        if self._stream and not self._delta_output:
            counts = None
        split = None if counts is None else _split(self._usage, counts[3])
        if self._us or self._fast:
            return self._premium_charge(counts, split)
        reason = self._unclear(complete, counts)
        if reason is not None:
            return self._full(reason)
        if counts is None or split is None:
            return self._full("cache_split")
        tokens, products = self._priced(counts, split)
        amount = ceil_sum(*products)
        if amount > self._reserved:
            return Charge(amount, "known", "overcharge", tokens, "overcharge", False)
        return Charge(amount, "known", "ok", tokens, None, False)

    def _full(self, reason: ChargeReason, stop: Stop | None = None) -> Charge:
        return Charge(self._reserved, "estimated", reason, None, stop, self._error_event)

    def _http_error(self, complete: bool) -> Charge:
        stop: Stop | None = "provider" if self._spending_stop() else None
        if not complete:
            return self._full("incomplete", stop)
        return Charge(0, "known", "http_error", None, stop, False)

    def _spending_stop(self) -> bool:
        if self._status == 402:
            return True
        if self._status not in (400, 429):
            return False
        error = _dict(_dict(_parse_object(self._buf)).get("error"))
        if self._status == 429:
            return bool(_dict(error.get("details")).get("error_code") == SPEND_CODE)
        text = error.get("message")
        return isinstance(text, str) and text.startswith(SPEND_TEXTS)

    def _read_json(self) -> bool:
        """Read the JSON body; False if it cannot be parsed."""
        doc = _parse_object(self._buf)  # empty if reading stopped early
        if doc is None:
            return False
        self._message, self._usage = doc, doc.get("usage")
        self._note(self._usage)
        return True

    def _premium_charge(
        self, counts: tuple[int, int, int, int] | None, split: tuple[int, int] | None
    ) -> Charge:
        premium = (US_FACTOR,) * self._us + (FAST_FACTOR,) * self._fast
        amount = ceil_sum((self._reserved, *premium))
        reason: ChargeReason = "us_location" if self._us else "fast_speed"
        tokens = None
        if counts is not None and split is not None:
            tokens, products = self._priced(counts, split)
            amount = max(amount, ceil_sum(*((*factors, *premium) for factors in products)))
        return Charge(amount, "estimated", reason, tokens, "overcharge", self._error_event)

    def _unclear(
        self, complete: bool, counts: tuple[int, int, int, int] | None
    ) -> ChargeReason | None:
        """The first reason, before the cache split, why the cost is not known."""
        if self._problem == "too_large":
            return "too_large"
        if self._error_event:
            return "error_event"
        if not complete or self._problem is not None:
            return "incomplete"
        if self._stream and not (
            self._ordered and self._starts == 1 and self._deltas and self._stops == 1
        ):
            return "incomplete"
        model = self._message.get("model")
        if not isinstance(model, str) or model not in self._rules.response_ids:
            return "model"
        if counts is None:
            return "usage"
        for odd in _ODD:
            if odd in self._odd:
                return odd
        server = self._usage.get("server_tool_use")
        if server is not None and not (
            isinstance(server, dict) and all(map(_zero, server.values()))
        ):
            return "server_tool"
        return None if _iterations_agree(self._usage, counts) else "iterations"

    def _priced(
        self, counts: tuple[int, int, int, int], split: tuple[int, int]
    ) -> tuple[dict[str, int], list[tuple[int | Decimal, ...]]]:
        """The tokens of each class, and the factors of their prices for `ceil_sum`."""
        (inp, out, read, write), (w5m, w1h) = counts, split
        p = self._price
        rates = (p.input, p.output, p.cache_read)
        if p.long_threshold is not None and inp + read + write > p.long_threshold:
            rates = (p.long_input, p.long_output, p.long_cache_read)
        p_in, p_out, p_read = map(exact, rates)
        tokens = {
            "input": inp,
            "output": out,
            "cache_read": read,
            "cache_write_5m": w5m,
            "cache_write_1h": w1h,
        }
        return tokens, [
            (inp, p_in),
            (out, p_out),
            (read, p_read),
            (w5m, p_in, exact(CACHE_WRITE_5M)),
            (w1h, p_in, exact(CACHE_WRITE_1H)),
        ]


def _is_utf8(raw: bytes) -> bool:
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _parse_object(raw: bytes | bytearray) -> dict[str, Any] | None:
    try:
        value = strict_json(bytes(raw))
    except (ValueError, MemoryError):
        return None
    return value if isinstance(value, dict) else None
