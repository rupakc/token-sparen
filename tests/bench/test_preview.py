"""The API-billed 0.x preview comparison (`bench.preview`), on the fake backend only."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from bench import preview as pv
from bench import scheduler as sc
from bench.backends import DockerBackend, FakeBackend
from bench.cli import CliError, DryGrader, open_workspace
from bench.grade import preflight
from bench.leak import API_KEY_ENV
from bench.tasks import FAKE_DIR, FAKE_TASKS

KEY = "sk-ant-api03-" + "x" * 60


def _environ() -> dict[str, str]:
    return {k: os.environ[k] for k in ("PATH", "SYSTEMROOT") if k in os.environ}


def _workspace(tmp_path: Path) -> Any:
    ws = open_workspace(pv.parser().parse_args(["run", "--out", str(tmp_path / "w")]))
    ws.bind_campaign(pv.CAMPAIGN)
    return ws


def _run(ws: Any, backend: Any) -> str:
    frozen = pv._freeze_head(ws)
    assert frozen.ref == frozen.commit  # an exact commit, never a tag
    return pv.run_preview(
        ws, backend, frozen=frozen, version="9.9.9", tasks=FAKE_TASKS, problems={}
    )


@pytest.mark.skipif(os.name == "nt", reason="real workspaces need macOS or Linux")
def test_preview_runs_both_arms_then_grades_and_reports(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    assert _run(ws, FakeBackend(FAKE_DIR, environ=_environ())) == "complete"
    ledger = ws.ledger(pv.STAGE)
    assert ledger.header["preview"] is True and ledger.header["model"] == pv.MODEL
    ends = list(ledger.iter_kind("end"))
    assert {e["key"].split("/")[2] for e in ends} == {"baseline", "token-sparen"}
    assert len(ends) == 2 * len(FAKE_TASKS)
    gold = (FAKE_DIR / "fix.patch").read_text(encoding="utf-8").replace("\r\n", "\n")
    preflight(
        [{"instance_id": t.instance_id, "patch": gold} for t in FAKE_TASKS],
        DryGrader(),
        work=ws.grading,
    )
    doc = pv.grade_preview(ws, DryGrader())
    assert set(doc["arms"]) == {"baseline", "token-sparen"}
    assert doc["excluded_tasks"] == {}
    for row in doc["totals"].values():
        assert row["runs"] == len(FAKE_TASKS) and row["cost_usd"] >= 0
    saved = json.loads((ws.root / "preview.json").read_text(encoding="utf-8"))
    assert saved == json.loads(json.dumps(doc))
    # a task that failed the preflight leaves both arms, but its cost stays in the totals
    record = ws.grading / "preflight.json"
    checked = json.loads(record.read_text(encoding="utf-8"))
    dropped = FAKE_TASKS[0].instance_id
    checked["results"][dropped] = {"status": "excluded", "reason": "gold_failed"}
    record.write_text(json.dumps(checked), encoding="utf-8")
    less = pv.grade_preview(ws, DryGrader())
    assert less["excluded_tasks"] == {dropped: "gold_failed"}
    assert less["totals"] == doc["totals"]
    for arm in pv.ARMS:
        assert doc["arms"][arm]["tasks"] == len(FAKE_TASKS)
        assert less["arms"][arm]["tasks"] == len(FAKE_TASKS) - 1
    # a second call resumes: nothing runs twice
    assert _run(ws, FakeBackend(FAKE_DIR, environ=_environ())) == "complete"
    assert len(list(ws.ledger(pv.STAGE).iter_kind("end"))) == len(ends)


def test_the_backend_uses_the_api_key_without_the_scrub(tmp_path: Path) -> None:
    key_file = tmp_path / "key"
    key_file.write_text(KEY, encoding="utf-8")
    key_file.chmod(0o600)
    backend = pv.make_backend(tmp_path, key_file)
    assert isinstance(backend, DockerBackend) and backend.credential == "api-key"
    assert backend._environ[API_KEY_ENV] == KEY
    key_file.write_text("sk-ant-oat01-nope", encoding="utf-8")
    with pytest.raises(CliError) as err:
        pv.make_backend(tmp_path, key_file)
    assert "nope" not in str(err.value)


@pytest.mark.skipif(os.name == "nt", reason="real workspaces need macOS or Linux")
def test_preview_is_only_the_two_core_arms_and_44_tasks() -> None:
    assert pv.ARMS == ("baseline", "token-sparen")
    assert len(pv.mini_tasks()) == 44
    assert pv.STAGE == "screening" and pv.CAMPAIGN == "preview"
    assert "paused_rate" in sc.EXIT_CODES  # a rate failure stops the preview run (D7)
