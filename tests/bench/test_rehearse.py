"""R1 rehearsal (D9): the per-stage/arm rehearsal id. The ``proxy rehearse`` command itself is an
owner-run macOS+Docker command (its six checks inspect real container surfaces); the CI tests here
cover the pure rehearsal-id logic against controlled fixture trees.
"""

from __future__ import annotations

import os
import string
from pathlib import Path

import pytest

from bench import rehearse

pytestmark = pytest.mark.skipif(
    os.name == "nt", reason="rehearsal is POSIX-only (exec bits, symlinks, real containers)"
)


def _tree(tmp_path: Path) -> tuple[Path, Path, Path]:
    bench = tmp_path / "bench"
    (bench / "container").mkdir(parents=True)
    (bench / "a.py").write_text("print(1)\n", encoding="utf-8")
    entry = bench / "container" / "entry.sh"
    entry.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    os.chmod(entry, 0o755)
    tc = tmp_path / "tc"
    tc.mkdir()
    (tc / "pins.json").write_text('{"claude_code": "1.2.3"}', encoding="utf-8")
    tpl = tmp_path / "tpl"
    tpl.mkdir()
    (tpl / "t.txt").write_text("template", encoding="utf-8")
    return bench, tc, tpl


def _kw(bench: Path, tc: Path, tpl: Path) -> dict[str, object]:
    return {
        "stage": "screening",
        "plugin_hash": "deadbeef",
        "policy_text": "[policy]\n",
        "run_settings": {"turns": 40, "timeout_s": 1800},
        "source_files": [
            ("a.py", bench / "a.py"),
            ("container/entry.sh", bench / "container/entry.sh"),
        ],
        "dirs": [("toolchain", tc), ("template", tpl)],
    }


def test_rehearsal_id_is_64_hex_and_stable(tmp_path: Path) -> None:
    kw = _kw(*_tree(tmp_path))
    i1 = rehearse.rehearsal_id(**kw)  # type: ignore[arg-type]
    assert len(i1) == 64 and all(c in string.hexdigits for c in i1)
    assert rehearse.rehearsal_id(**kw) == i1  # type: ignore[arg-type]


def test_record_mode_is_fixed_text(tmp_path: Path) -> None:
    kw = _kw(*_tree(tmp_path))
    assert rehearse.rehearsal_id(**kw, record=True) == "record"  # type: ignore[arg-type]


def test_a_changed_source_byte_changes_the_id(tmp_path: Path) -> None:
    bench, tc, tpl = _tree(tmp_path)
    kw = _kw(bench, tc, tpl)
    i1 = rehearse.rehearsal_id(**kw)  # type: ignore[arg-type]
    (bench / "a.py").write_text("print(2)\n", encoding="utf-8")
    assert rehearse.rehearsal_id(**kw) != i1  # type: ignore[arg-type]


def test_changed_run_settings_change_the_id(tmp_path: Path) -> None:
    bench, tc, tpl = _tree(tmp_path)
    kw = _kw(bench, tc, tpl)
    i1 = rehearse.rehearsal_id(**kw)  # type: ignore[arg-type]
    kw["run_settings"] = {"turns": 41, "timeout_s": 1800}
    assert rehearse.rehearsal_id(**kw) != i1  # type: ignore[arg-type]


def test_the_owner_execute_bit_matters(tmp_path: Path) -> None:
    bench, tc, tpl = _tree(tmp_path)
    kw = _kw(bench, tc, tpl)
    i1 = rehearse.rehearsal_id(**kw)  # type: ignore[arg-type]
    os.chmod(bench / "a.py", 0o755)
    assert rehearse.rehearsal_id(**kw) != i1  # type: ignore[arg-type]


def test_a_dir_symlink_is_refused(tmp_path: Path) -> None:
    bench, tc, tpl = _tree(tmp_path)
    (tpl / "link.txt").symlink_to(tpl / "t.txt")
    with pytest.raises(ValueError, match="symlink"):
        rehearse.rehearsal_id(**_kw(bench, tc, tpl))  # type: ignore[arg-type]


def test_a_missing_source_raises(tmp_path: Path) -> None:
    bench, tc, tpl = _tree(tmp_path)
    kw = _kw(bench, tc, tpl)
    kw["source_files"] = [("missing.py", bench / "missing.py")]
    with pytest.raises((OSError, ValueError)):
        rehearse.rehearsal_id(**kw)  # type: ignore[arg-type]


# --- the parent's temporary rehearsal budget (spec 973-978) -------------------------------------


def test_rehearsal_budget_authorises_the_rehearsal_scope(tmp_path: Path) -> None:
    state = tmp_path / "state"
    ws = tmp_path / "ws"
    ws.mkdir()
    budget, bid = rehearse.rehearsal_budget(
        state,
        workspace=ws,
        policy_sha256="a" * 64,
        today="2026-12-03",
        max_reservation=10**11,
    )
    view = budget.view()
    campaign = view.campaigns[bid]
    assert campaign.campaign == "rehearsal"
    auth = campaign.authorised["rehearsal"]
    assert int(auth["cap"]) == 20 * 10**11  # cap = 20 * M (spec 977)
    assert int(auth["r"]) == 10**11  # R = M
    assert view.open_run is None  # the factory writes run_open, not this


def test_rehearsal_budget_is_isolated_per_call(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    b1, id1 = rehearse.rehearsal_budget(
        tmp_path / "s1",
        workspace=ws,
        policy_sha256="a" * 64,
        today="2026-12-03",
        max_reservation=10**11,
    )
    b2, id2 = rehearse.rehearsal_budget(
        tmp_path / "s2",
        workspace=ws,
        policy_sha256="a" * 64,
        today="2026-12-03",
        max_reservation=10**11,
    )
    assert id1 != id2  # a fresh random budget id per call (fresh state per arm)
