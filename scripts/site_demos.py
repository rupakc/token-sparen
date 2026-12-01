"""Data for the landing page demos, calculated at build time by the real token-sparen code.

``build_demos`` runs the compressors on synthetic samples, ``fold_blocks`` turns a before/after
pair into folds, ``build_scenarios`` finds where the hook's own checks stop an output, and
``lab_params`` reads the learner's defaults. No figure on the page is written by hand.
"""

from __future__ import annotations

import difflib
import re
import sys
import tempfile
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

ROOT = Path(__file__).resolve().parent.parent
for _p in (ROOT, ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from token_sparen.config import Config, load_config  # noqa: E402
from token_sparen.events import Event, ToolCall  # noqa: E402

DEMO_LEVEL = "standard"
LEVELS = ("light", "standard", "aggressive")
Kind = Literal["kept", "folded", "moved_out", "moved", "written"]


@dataclass(frozen=True)
class Demo:
    name: str
    before_lines: int
    after_lines: int
    before_tokens: int
    after_tokens: int
    before_text: str
    after_text: str


@dataclass(frozen=True)
class Block:
    """A run of lines: ``kept`` (in both texts), ``folded`` and ``moved_out`` (only in the
    input), ``moved`` and ``written`` (only in the output; ``moved`` is also in the input)."""

    kind: Kind
    lines: tuple[str, ...]


@dataclass(frozen=True)
class Scenario:
    title: str
    command: str
    output: str
    tokens: int
    ctype: str
    stop: str  # floor | file_content | ctype_not_allowed | learner


@contextmanager
def _default_config() -> Iterator[Config]:
    with tempfile.TemporaryDirectory() as tmp:
        yield load_config(Path(tmp), {"TOKEN_SPAREN_HOME": str(Path(tmp) / "home")})


def samples() -> list[tuple[str, str]]:
    import sampleoutputs as so

    report = so.big_pytest()
    # the fixture's summary line counts only its own tail; use the real number of PASSED rows
    report = re.sub(r"\d+ passed", f"{report.count(' PASSED')} passed", report)
    return [
        ("pytest run", report),
        ("git diff", so.big_diff()),
        ("timestamped log", so.big_log()),
        ("JSON listing", so.big_json()),
    ]


def build_demos(level: str = DEMO_LEVEL) -> list[Demo]:
    """Run the real compressors on the synthetic samples (isolated default configuration)."""
    from token_sparen.compress import CompressContext, detect, load_level, registry
    from token_sparen.estimate import estimate_tokens

    out: list[Demo] = []
    with _default_config() as cfg:
        for name, text in samples():
            ctype = detect(text)
            res = registry.for_type(ctype).compress(
                text, load_level(cfg, level), CompressContext(None, (), cfg)
            )
            out.append(
                Demo(
                    name,
                    len(text.splitlines()),
                    res.kept_lines,
                    estimate_tokens(text, str(ctype)),
                    estimate_tokens(res.text, str(ctype)),
                    text,
                    res.text,
                )
            )
    return out


def _runs(pairs: list[tuple[Kind, str]]) -> Iterator[Block]:
    start = 0
    for i in range(1, len(pairs) + 1):
        if i == len(pairs) or pairs[i][0] != pairs[start][0]:
            yield Block(pairs[start][0], tuple(line for _, line in pairs[start:i]))
            start = i


def fold_blocks(before: str, after: str) -> list[Block]:
    """Line diff of a compressor's input and output. A non-blank line that the diff sees as both
    deleted and inserted was moved, so it is never shown as folded and as written."""
    a, b = before.splitlines(), after.splitlines()
    ops = difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes()
    deleted = Counter(x for op, i, j, _, _ in ops if op != "equal" for x in a[i:j] if x.strip())
    inserted = Counter(x for op, _, _, i, j in ops if op != "equal" for x in b[i:j] if x.strip())
    both = deleted & inserted
    left_out, left_in = Counter(both), Counter(both)
    pairs: list[tuple[Kind, str]] = []

    def add(line: str, left: Counter[str], moved: Kind, other: Kind) -> None:
        if left[line] > 0:
            left[line] -= 1
            pairs.append((moved, line))
        else:
            pairs.append((other, line))

    for op, i1, i2, j1, j2 in ops:
        if op == "equal":
            pairs.extend(("kept", line) for line in a[i1:i2])
            continue
        for line in a[i1:i2]:
            add(line, left_out, "moved_out", "folded")
        for line in b[j1:j2]:
            add(line, left_in, "moved", "written")
    return list(_runs(pairs))


def scenario_event(command: str, output: str, project: Path) -> Event:
    """The Bash event a hook would see for ``command`` printing ``output``."""
    return Event(
        host="claude",
        kind="post_tool",
        session_id="site-demo",
        project_dir=project,
        project_key="0123456789abcdef",
        transcript_path=None,
        tool=ToolCall("Bash", "shell", {"command": command}, "site-demo-1"),
        output_text=output,
        raw_response={"stdout": output, "stderr": "", "interrupted": False, "isImage": False},
    )


def build_scenarios() -> list[Scenario]:
    """Where the hook's checks (its own functions, in its order) stop four fixed outputs."""
    import sampleoutputs as so

    from token_sparen.compress import detect
    from token_sparen.estimate import estimate_tokens
    from token_sparen.mechanisms import compression

    matches = "".join(f"{n}:    # TODO: tidy up\n" for n in (12, 48, 97))
    inputs = [
        ("A long test report", "pytest -v", dict(samples())["pytest run"]),
        ("A short search", "grep -n TODO src/app.py", matches),
        ("A printed source file", "sed -n 1,400p app.py", so.python_source(400)),
        ("Plain text from a script", "./notes.sh", so.plain_text()),
    ]
    out: list[Scenario] = []
    with _default_config() as cfg:
        for title, command, text in inputs:
            event = scenario_event(command, text, Path("demo"))
            tokens = estimate_tokens(text)
            ctype = detect(text, event.tool)
            if tokens < compression.min_tokens(cfg):
                stop = "floor"
            else:
                stop = compression.gated(event, ctype, cfg) or "learner"
            out.append(Scenario(title, command, text, tokens, str(ctype), stop))
    return out


def lab_params() -> dict[str, Any]:
    """The packaged defaults that the bandit lab simulates (compression, medium tier)."""
    with _default_config() as cfg:
        params: dict[str, Any] = {
            key: cfg.get(f"learn.{key}") for key in ("kappa_default", "kappa_regret", "ladder_obs")
        }
        params["tau"] = cfg.get("learn.tau.medium")
        params["floor"] = cfg.get("learn.floor.medium")
        params["arms"] = {
            arm: {
                kind: cfg.get(f"learn.defaults.compression.{arm}.{kind}")
                for kind in ("savings", "regret")
            }
            for arm in LEVELS
        }
    return params
