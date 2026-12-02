"""OAuth token leak scan (Global Constraints; Review Focus 5; Task 5 review ruling I5).

Before anything of a run reaches the ledger, every output (stream, patch, copied-out state and
transcripts) is scanned for the token in raw form, in base64 (standard and URL-safe, all three
alignments) and percent-encoded (upper and lower case), and for the ``sk-ant-oat`` pattern raw
or base64-encoded. The scan fails closed: a path it cannot list or read counts as a hit. Files
are scanned as written by the run, before any packing: compressed archives and git objects are
not decompressed (the backend copies state out unpacked and the scan runs on that copy).

A hit quarantines the run: its files are deleted and a marker records which (redacted relative)
paths held it; the run is ``infra_fail/leak`` and the campaign stops. The token comes from the
bench process environment only and never appears in a message, marker or exception.
"""

from __future__ import annotations

import base64
import json
import os
import re
import stat
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"
API_KEY_ENV = "ANTHROPIC_API_KEY"  # the pilot only (`bench.pilot`)
PATTERN = re.compile(rb"sk-ant-oat[0-9A-Za-z_-]{8,}")
OAT_PREFIX = b"sk-ant-oat"
QUARANTINE_MARKER = "quarantined.json"
CHUNK = 1 << 20
_OVERLAP = 512


def token_from_env(environ: Mapping[str, str] | None = None) -> str:
    """The OAuth token from the bench process environment ("" when unset)."""
    env = os.environ if environ is None else environ
    return env.get(TOKEN_ENV, "")


def _b64_forms(value: bytes) -> list[bytes]:
    """The base64 text that encodes ``value`` whatever its offset in the encoded data: for
    each of the 3 alignments, the characters determined by ``value``'s bytes alone."""
    out = []
    for encode in (base64.b64encode, base64.urlsafe_b64encode):
        for lead in range(3):
            enc = encode(b"\0" * lead + value)
            start = -(-8 * lead // 6)  # ceil: first char without bits of the lead
            end = 8 * (lead + len(value)) // 6  # floor: last char fully inside value
            out.append(enc[start:end])
    return out


def needles(token: str) -> list[bytes]:
    """Every byte form the scan looks for (empty token: only the ``sk-ant-oat`` forms)."""
    forms = _b64_forms(OAT_PREFIX)
    if token:
        raw = token.encode("utf-8")
        pct = "".join(f"%{b:02X}" for b in raw).encode("ascii")
        forms += [raw, pct, pct.lower(), *_b64_forms(raw)]
    return list(dict.fromkeys(f for f in forms if f))


def _walk(paths: Sequence[Path], unreadable: set[Path]) -> Iterator[Path]:
    for root in paths:
        try:
            mode = root.lstat().st_mode
        except FileNotFoundError:
            continue
        except OSError:
            unreadable.add(root)
            continue
        if stat.S_ISREG(mode):
            yield root
        elif stat.S_ISDIR(mode):
            yield from _walk_dir(root, unreadable)


def _walk_dir(directory: Path, unreadable: set[Path]) -> Iterator[Path]:
    try:
        entries = sorted(os.scandir(directory), key=lambda e: e.name)
    except OSError:
        unreadable.add(directory)  # fail closed: its files cannot be cleared
        return
    for entry in entries:
        path = Path(entry.path)
        try:
            mode = entry.stat(follow_symlinks=False).st_mode
        except OSError:
            unreadable.add(path)
            continue
        if stat.S_ISDIR(mode):
            yield from _walk_dir(path, unreadable)
        elif stat.S_ISREG(mode):
            yield path


def _holds(path: Path, forms: Sequence[bytes]) -> bool:
    keep = max(_OVERLAP, *(len(f) for f in forms)) - 1
    tail = b""
    with path.open("rb") as fh:
        while chunk := fh.read(CHUNK):
            window = tail + chunk
            if PATTERN.search(window) or any(f in window for f in forms):
                return True
            tail = window[-keep:]
    return False


def scan_for_token(paths: Sequence[Path], token: str) -> list[Path]:
    """Paths under ``paths`` (links never followed) whose name or content holds the token or an
    ``sk-ant-oat`` token in any form of `needles`, plus every path that could not be listed or
    read (fail closed); sorted."""
    forms = needles(token)
    hits: set[Path] = set()
    for path in _walk(paths, hits):
        name = os.fsencode(path.name)
        try:
            if PATTERN.search(name) or any(f in name for f in forms) or _holds(path, forms):
                hits.add(path)
        except OSError:
            hits.add(path)
    return sorted(hits)


# --- the real API-key scan (E4 proxy backend; D2) -------------------------------------------
#
# The teardown/recovery scan is given the REAL key (never the run token). The full scan keeps
# today's behaviour (the key's own forms, the ``sk-ant-oat`` pattern, and fail-closed on an
# unreadable path) plus a key-only second pass whose hits alone retire the key. A path that
# cannot be read is first made readable (chmod as its owner, links never followed); one that
# still cannot be read is ``unscanned`` (which also retires the key).


class LeakInPredictions(Exception):
    """A key form found in the predictions while grading (D2): a harness error, not a run leak."""


@dataclass(frozen=True)
class FullScan:
    """Result of the teardown/recovery scan over a run's outputs for the real key."""

    hits: list[Path]  # every path that quarantines the run (sorted), unscanned paths included
    key_hit: bool  # any of the key's OWN forms appeared -> stop reason ``key_leak`` (retires)
    unscanned: bool  # a path stayed unreadable after a chmod retry -> ``unscanned`` (retires)


def _key_forms(key: str) -> list[bytes]:
    """Every byte form of the key itself (raw, percent-encoded, base64), without the oat forms."""
    raw = key.encode("utf-8")
    pct = "".join(f"%{b:02X}" for b in raw).encode("ascii")
    return list(dict.fromkeys(f for f in [raw, pct, pct.lower(), *_b64_forms(raw)] if f))


def _chmod_readable(path: Path) -> None:
    """Best effort: make ``path`` readable as its owner (0700). ``path`` is never a symlink
    (the walk only reaches regular files and directories), so this never follows a link."""
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _scandir_sorted(directory: Path, unscanned: set[Path]) -> list[os.DirEntry[str]] | None:
    """Entries of ``directory`` sorted by name; a chmod retry on failure, then ``unscanned``."""
    for attempt in (0, 1):
        try:
            return sorted(os.scandir(directory), key=lambda e: e.name)
        except OSError:
            if attempt == 0:
                _chmod_readable(directory)
    unscanned.add(directory)
    return None


def _walk_dir_key(directory: Path, unscanned: set[Path]) -> Iterator[Path]:
    entries = _scandir_sorted(directory, unscanned)
    if entries is None:
        return
    for entry in entries:
        path = Path(entry.path)
        try:
            mode = entry.stat(follow_symlinks=False).st_mode
        except OSError:
            unscanned.add(path)
            continue
        if stat.S_ISDIR(mode):
            yield from _walk_dir_key(path, unscanned)
        elif stat.S_ISREG(mode):
            yield path


def _walk_key(paths: Sequence[Path], unscanned: set[Path]) -> Iterator[Path]:
    for root in paths:
        try:
            mode = root.lstat().st_mode
        except FileNotFoundError:
            continue
        except OSError:
            unscanned.add(root)
            continue
        if stat.S_ISREG(mode):
            yield root
        elif stat.S_ISDIR(mode):
            yield from _walk_dir_key(root, unscanned)


def _scan_file(path: Path, key_forms: Sequence[bytes]) -> tuple[bool, bool, bool]:
    """Read ``path`` once; return (key form matched, ``sk-ant-oat`` matched, readable). A chmod
    retry on an open/read error; still unreadable -> (False, False, False)."""
    keep = max(_OVERLAP, *(len(f) for f in key_forms), len(OAT_PREFIX)) - 1
    for attempt in (0, 1):
        tail = b""
        key_m = oat_m = False
        try:
            with path.open("rb") as fh:
                while chunk := fh.read(CHUNK):
                    window = tail + chunk
                    if not key_m and any(f in window for f in key_forms):
                        key_m = True
                    if not oat_m and PATTERN.search(window):
                        oat_m = True
                    if key_m and oat_m:
                        return True, True, True
                    tail = window[-keep:]
            return key_m, oat_m, True
        except OSError:
            if attempt == 0:
                _chmod_readable(path)
    return False, False, False


def scan_for_key(paths: Sequence[Path], key: str) -> FullScan:
    """Scan every output under ``paths`` (links never followed) for the real ``key``. Returns a
    `FullScan`: ``hits`` quarantines the run (key forms, an ``sk-ant-oat`` pattern, a name hit, or
    a path unreadable after a chmod retry); ``key_hit`` iff a key form appeared; ``unscanned`` iff
    a path stayed unreadable."""
    key_forms = _key_forms(key)
    unscanned: set[Path] = set()
    hits: set[Path] = set()
    key_hit = False
    for path in _walk_key(paths, unscanned):
        name = os.fsencode(path.name)
        if any(f in name for f in key_forms):
            key_hit = True
            hits.add(path)
            continue
        name_oat = PATTERN.search(name) is not None
        key_m, oat_m, readable = _scan_file(path, key_forms)
        if not readable:
            unscanned.add(path)
            continue
        if key_m:
            key_hit = True
            hits.add(path)
        elif name_oat or oat_m:
            hits.add(path)
    hits |= unscanned
    return FullScan(hits=sorted(hits), key_hit=key_hit, unscanned=bool(unscanned))


def leak_stop(scan: FullScan, fingerprint: str) -> tuple[str | None, str | None]:
    """Map a `FullScan` to the (stop reason, fingerprint) the teardown/recovery writes (D2/D6):
    the key's own forms retire the key (``key_leak``); an unreadable path retires too
    (``unscanned``); any other hit is ``other_leak`` and carries **no** fingerprint (no retire);
    a clean scan is ``(None, None)``."""
    if scan.key_hit:
        return "key_leak", fingerprint
    if scan.unscanned:
        return "unscanned", fingerprint
    if scan.hits:
        return "other_leak", None
    return None, None


def key_hits(paths: Sequence[Path], key: str) -> list[Path]:
    """Paths whose name or content holds one of the key's OWN forms (no oat, no unreadable).
    Only these retire the key (D2/D6)."""
    key_forms = _key_forms(key)
    sink: set[Path] = set()
    hits: set[Path] = set()
    for path in _walk_key(paths, sink):
        name = os.fsencode(path.name)
        if any(f in name for f in key_forms):
            hits.add(path)
            continue
        if _scan_file(path, key_forms)[0]:
            hits.add(path)
    return sorted(hits)


def _redact(text: str, token: str) -> str:
    if token:
        text = text.replace(token, "[REDACTED]")
    data = PATTERN.sub(b"[REDACTED]", text.encode("utf-8", "surrogateescape"))
    return data.decode("utf-8", "replace")


def _force_remove(path: Path) -> None:
    """Remove ``path`` (links unlinked, never followed); directories we cannot list are made
    accessible first (the run's state may arrive with 0000/0700 modes)."""
    mode = path.lstat().st_mode
    if not stat.S_ISDIR(mode):
        path.unlink()
        return
    try:
        children = list(path.iterdir())
    except PermissionError:
        os.chmod(path, 0o700)
        children = list(path.iterdir())
    for child in children:
        _force_remove(child)
    try:
        path.rmdir()
    except PermissionError:
        os.chmod(path, 0o700)
        path.rmdir()


def quarantine(run_dir: Path, hits: Sequence[Path], token: str = "") -> Path:
    """Delete everything in ``run_dir`` and write a marker that lists the hit paths relative to
    ``run_dir`` with any token text redacted."""
    names = []
    for hit in hits:
        try:
            rel = hit.relative_to(run_dir).as_posix()
        except ValueError:
            rel = hit.name
        names.append(_redact(rel, token))
    for child in list(run_dir.iterdir()):
        _force_remove(child)
    marker = run_dir / QUARANTINE_MARKER
    marker.write_text(
        json.dumps({"reason": "token leak", "files": sorted(names)}, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    os.chmod(marker, 0o600)
    return marker
