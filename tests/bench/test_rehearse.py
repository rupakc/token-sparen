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


# --- the parent's fake key and the check-mode checks (spec 1019-1029) ---------------------------

import json  # noqa: E402

from bench.proxy import ProxyReport  # noqa: E402

CHECK_KEY = "sk-ant-api" + "A1b2C3d4" * 4


def _report(*, requests: int = 1, refusals: dict[str, int] | None = None) -> ProxyReport:
    return ProxyReport(
        run_id="r", known=0, estimated=0, cap_hit=False, cut_off=None, stops=(),
        requests=requests, successes=requests, last_failure=None, refusals=refusals or {},
        probes=0, charges={}, betas=frozenset(), betas_overflow=False, observed=None,
    )  # fmt: skip


def test_random_fake_key_is_api_shaped_and_random() -> None:
    import re

    k1, k2 = rehearse.random_fake_key(), rehearse.random_fake_key()
    assert k1.startswith("sk-ant-api") and k1 != k2
    assert re.fullmatch(r"sk-ant-api[A-Za-z0-9_-]+", k1)


def test_check_api_key_source(tmp_path: Path) -> None:
    rd = tmp_path / "run"
    rd.mkdir()
    init = {"type": "system", "subtype": "init", "apiKeySource": "ANTHROPIC_API_KEY"}
    (rd / "stream.jsonl").write_text(json.dumps(init) + "\n", encoding="utf-8")
    assert rehearse.check_api_key_source(rd)[0]
    init["apiKeySource"] = "none"
    (rd / "stream.jsonl").write_text(json.dumps(init) + "\n", encoding="utf-8")
    ok, reason = rehearse.check_api_key_source(rd)
    assert not ok and "none" in reason


def test_check_no_disallowed_tools() -> None:
    assert rehearse.check_no_disallowed_tools(_report())[0]
    assert not rehearse.check_no_disallowed_tools(_report(requests=0))[0]  # nothing forwarded
    assert not rehearse.check_no_disallowed_tools(_report(refusals={"tool": 1}))[0]  # a refusal


def test_check_key_absent_from_outputs(tmp_path: Path) -> None:
    rd = tmp_path / "run"
    rd.mkdir()
    (rd / "out.txt").write_text("a clean output", encoding="utf-8")
    assert rehearse.check_key_absent_from_outputs(rd, CHECK_KEY, upstream_saw_key=True)[0]
    # the upstream must have received it
    assert not rehearse.check_key_absent_from_outputs(rd, CHECK_KEY, upstream_saw_key=False)[0]
    # a leaked key in an output fails
    (rd / "leak.txt").write_text("see " + CHECK_KEY, encoding="utf-8")
    assert not rehearse.check_key_absent_from_outputs(rd, CHECK_KEY, upstream_saw_key=True)[0]


def test_run_check_mode_writes_a_passing_file(tmp_path: Path) -> None:
    from types import SimpleNamespace

    rd = tmp_path / "run"
    rd.mkdir()
    init = {"type": "system", "subtype": "init", "apiKeySource": "ANTHROPIC_API_KEY"}
    (rd / "stream.jsonl").write_text(json.dumps(init) + "\n", encoding="utf-8")
    (rd / "out.txt").write_text("a clean output", encoding="utf-8")
    result = rehearse.ChildResult(
        outcome=SimpleNamespace(proxy=_report()),  # type: ignore[arg-type]
        recovered=False,
        upstream_saw_key=True,
    )
    report = rehearse.run_check_mode(
        result, run_dir=rd, key=CHECK_KEY, workspace=tmp_path,
        stage="screening", arm="baseline", rehearsal_id="a" * 64,
    )  # fmt: skip
    assert report.passed
    doc = json.loads((tmp_path / "rehearsal" / "screening" / "baseline.json").read_text("utf-8"))
    assert doc["passed"] is True and doc["rehearsal_id"] == "a" * 64
    assert set(doc["checks"]) == set(rehearse._CI_CHECKS)


def test_run_check_mode_fails_and_records_the_reason(tmp_path: Path) -> None:
    from types import SimpleNamespace

    rd = tmp_path / "run"
    rd.mkdir()
    init = {"type": "system", "subtype": "init", "apiKeySource": "none"}
    (rd / "stream.jsonl").write_text(json.dumps(init) + "\n", encoding="utf-8")
    result = rehearse.ChildResult(
        outcome=SimpleNamespace(proxy=_report()),  # type: ignore[arg-type]
        recovered=False,
        upstream_saw_key=True,
    )
    report = rehearse.run_check_mode(
        result, run_dir=rd, key=CHECK_KEY, workspace=tmp_path,
        stage="screening", arm="baseline", rehearsal_id="a" * 64,
    )  # fmt: skip
    assert not report.passed and "1_api_key_source" in report.reasons
    doc = json.loads((tmp_path / "rehearsal" / "screening" / "baseline.json").read_text("utf-8"))
    assert doc["passed"] is False


import subprocess  # noqa: E402

from bench.proxy import Observed  # noqa: E402


def _runner(outputs: list[str]):  # type: ignore[no-untyped-def]
    it = iter(outputs)

    def run(argv, env, timeout):  # type: ignore[no-untyped-def]
        return subprocess.CompletedProcess(argv, 0, stdout=next(it, ""), stderr="")

    return run


def test_run_record_mode_writes_the_observed_file(tmp_path: Path) -> None:
    from types import SimpleNamespace

    obs = Observed(
        fields=frozenset({"messages"}),
        tool_types=frozenset({"custom", "web_search_20250305"}),
        content_types=frozenset({"text"}),
        context_edits=frozenset(),
        refused_models=frozenset(),
        largest_expanded=123,
        overflow=False,
    )
    result = rehearse.ChildResult(
        outcome=SimpleNamespace(proxy=SimpleNamespace(observed=obs)),  # type: ignore[arg-type]
        recovered=False,
        upstream_saw_key=True,
    )
    path = rehearse.run_record_mode(result, workspace=tmp_path, stage="screening", arm="baseline")
    doc = json.loads(path.read_text("utf-8"))
    assert doc["largest_expanded"] == 123
    assert "web_search_20250305" in doc["tool_types"]
    assert not (tmp_path / "rehearsal" / "screening" / "baseline.json").exists()  # never a pass


def test_run_record_mode_requires_observations(tmp_path: Path) -> None:
    from types import SimpleNamespace

    result = rehearse.ChildResult(
        outcome=SimpleNamespace(proxy=SimpleNamespace(observed=None)),  # type: ignore[arg-type]
        recovered=False,
        upstream_saw_key=True,
    )
    with pytest.raises(rehearse.CliError):
        rehearse.run_record_mode(result, workspace=tmp_path, stage="screening", arm="baseline")


def test_purge_rehearsal_containers_ok_when_none() -> None:
    rehearse.purge_rehearsal_containers(_runner(["", ""]))  # ps(none), ps-confirm(none)


def test_purge_rehearsal_containers_removes_then_confirms() -> None:
    rehearse.purge_rehearsal_containers(_runner(["abc\n", "", ""]))  # ps, rm, ps-confirm(none)


def test_purge_rehearsal_containers_refuses_if_remaining() -> None:
    with pytest.raises(rehearse.CliError):
        rehearse.purge_rehearsal_containers(_runner(["abc\n", "", "abc\n"]))  # still there


from bench import cli  # noqa: E402


def test_proxy_rehearse_parser_accepts_the_args() -> None:
    ns = cli.build_parser().parse_args(
        ["proxy", "rehearse", "--stage", "screening", "--out", "/x", "--record", "--model", "m"]
    )
    assert ns.stage == "screening" and ns.record is True and ns.model == "m"


def test_proxy_rehearse_record_needs_model(capsys: pytest.CaptureFixture[str]) -> None:
    rc = cli.main(["proxy", "rehearse", "--stage", "screening", "--record", "--out", "/x"])
    assert rc == 2 and "model" in capsys.readouterr().err


def test_proxy_rehearse_model_without_record_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    rc = cli.main(["proxy", "rehearse", "--stage", "screening", "--model", "m", "--out", "/x"])
    assert rc == 2 and "record" in capsys.readouterr().err


def test_proxy_rehearse_rejects_a_bad_stage(capsys: pytest.CaptureFixture[str]) -> None:
    rc = cli.main(["proxy", "rehearse", "--stage", "bogus", "--out", "/x"])
    assert rc == 2 and "stage" in capsys.readouterr().err


def test_proxy_rehearse_rejects_a_traversal_arm(capsys: pytest.CaptureFixture[str]) -> None:
    rc = cli.main(["proxy", "rehearse", "--stage", "screening", "--arm", "../evil", "--out", "/x"])
    assert rc == 2 and "arm" in capsys.readouterr().err


def test_write_json_makes_private_0700_dirs(tmp_path: Path) -> None:
    from types import SimpleNamespace

    rd = tmp_path / "run"
    rd.mkdir()
    init = {"type": "system", "subtype": "init", "apiKeySource": "ANTHROPIC_API_KEY"}
    (rd / "stream.jsonl").write_text(json.dumps(init) + "\n", encoding="utf-8")
    result = rehearse.ChildResult(
        outcome=SimpleNamespace(proxy=_report()),  # type: ignore[arg-type]
        recovered=False,
        upstream_saw_key=True,
    )
    rehearse.run_check_mode(
        result, run_dir=rd, key=CHECK_KEY, workspace=tmp_path,
        stage="screening", arm="baseline", rehearsal_id="a" * 64,
    )  # fmt: skip
    if os.name == "posix":
        import stat as _stat

        for d in (tmp_path / "rehearsal", tmp_path / "rehearsal" / "screening"):
            assert _stat.S_IMODE(d.stat().st_mode) == 0o700, d


def test_read_check_id_returns_the_id_of_a_passing_file(tmp_path: Path) -> None:
    from types import SimpleNamespace

    rd = tmp_path / "run"
    rd.mkdir()
    (rd / "stream.jsonl").write_text(
        json.dumps({"type": "system", "subtype": "init", "apiKeySource": "ANTHROPIC_API_KEY"})
        + "\n",
        encoding="utf-8",
    )
    (rd / "out.txt").write_text("clean", encoding="utf-8")
    result = rehearse.ChildResult(
        outcome=SimpleNamespace(proxy=_report()),  # type: ignore[arg-type]
        recovered=False,
        upstream_saw_key=True,
    )
    rehearse.run_check_mode(
        result, run_dir=rd, key=CHECK_KEY, workspace=tmp_path,
        stage="screening", arm="baseline", rehearsal_id="b" * 64,
    )  # fmt: skip
    assert rehearse.read_check_id(tmp_path, "screening", "baseline") == "b" * 64


def test_read_check_id_refuses_absent_or_failed(tmp_path: Path) -> None:
    with pytest.raises(rehearse.CliError, match="no passing rehearsal"):
        rehearse.read_check_id(tmp_path, "screening", "baseline")
    path = tmp_path / "rehearsal" / "screening" / "baseline.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"passed": False, "rehearsal_id": "c" * 64}), encoding="utf-8")
    with pytest.raises(rehearse.CliError, match="did not pass"):
        rehearse.read_check_id(tmp_path, "screening", "baseline")
