"""Paid-smoke run path (D9c): `smoke.run_smoke` through the budget + per-run proxy, using the
`FakeDocker` container callback + in-process fake Messages API (no real Docker). Validates that a
clean smoke writes a `smoke_result` + the JSON copy and exits 0, and an unclean one exits 1.
"""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import test_backends as tb
import test_proxy as tp
from test_run_path import _forward

from bench import proxy as px
from bench import proxy_factory as pf
from bench import rehearse_fake as rf
from bench import smoke

pytestmark = pytest.mark.skipif(os.name == "nt", reason="real proxy backend is POSIX-only")

VERSION = "2.1.150"  # the fake stream's claude_code_version (test_backends.STREAM[0])


def _smoke_backend(
    tmp_path: Path, up: rf.FakeUpstream, monkeypatch: pytest.MonkeyPatch, *, r: int, cap: int
) -> tuple[Any, Any]:
    budget, bid = tb._proxy_journal(tmp_path, scope="smoke-screening", r=r, cap=cap)
    factory = pf.ProxyFactory(
        tb.PROXY_KEY, budget, bid, "smoke-screening", tp.check_policy(tmp_path), budget.view().salt,
        workspace=tmp_path, upstream=px.Upstream(host="127.0.0.1", port=up.port, tls=False),
    )  # fmt: skip
    holder: dict[str, pf.ProxySession] = {}
    real_open = factory.open

    def capture(req: pf.OpenReq) -> pf.ProxySession:
        session = real_open(req)
        holder["s"] = session
        return session

    monkeypatch.setattr(factory, "open", capture)

    def container(out: Path, env: Any) -> None:
        _forward(holder["s"]._proxy.port, holder["s"].run_token)
        tb._proxy_ok(out, env)

    monkeypatch.setattr(tb.bk.platform, "system", lambda: "Darwin")
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    backend = tb._proxy_backend(tmp_path, tb.FakeDocker(container=container), factory)
    return budget, backend


def _req(tmp_path: Path) -> Any:
    return replace(
        tb._req(tmp_path, "baseline"),
        stage="smoke-screening",
        campaign="C",
        attempt=1,
        rehearsal_id=tb.REHEARSAL,
    )


def test_run_smoke_clean_writes_the_result_and_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    up = rf.FakeUpstream(rf.rehearsal_script())
    try:
        budget, backend = _smoke_backend(tmp_path, up, monkeypatch, r=10**12, cap=10**15)
        req = _req(tmp_path)
        out = tmp_path / "smoke" / "screening" / "baseline.json"
        # competitor cost treatment (cost_must_match=False): isolate the smoke_result/JSON plumbing
        code = smoke.run_smoke(
            budget, backend, req, planned_model=tb.MODEL, planned_version=VERSION,
            cost_must_match=False, result_path=out,
        )  # fmt: skip
        assert code == 0
        st = budget.view()
        run_id = next(
            r.run_id for r in st.runs.values() if r.key_id == req.key_id and r.attempt == 1
        )
        assert st.smoke_results[run_id]["clean"] is True
        assert st.smoke_results[run_id]["rehearsal_id"] == tb.REHEARSAL
        assert out.is_file() and '"clean": true' in out.read_text()
        assert st.open_run is None  # the run closed
    finally:
        up.close()


def test_run_smoke_wrong_version_is_unclean_exit_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    up = rf.FakeUpstream(rf.rehearsal_script())
    try:
        budget, backend = _smoke_backend(tmp_path, up, monkeypatch, r=10**12, cap=10**15)
        req = _req(tmp_path)
        out = tmp_path / "smoke" / "screening" / "baseline.json"
        code = smoke.run_smoke(
            budget, backend, req, planned_model=tb.MODEL, planned_version="9.9.9",
            cost_must_match=False, result_path=out,
        )  # fmt: skip
        assert code == 1
        st = budget.view()
        run_id = next(
            r.run_id for r in st.runs.values() if r.key_id == req.key_id and r.attempt == 1
        )
        assert st.smoke_results[run_id]["clean"] is False
    finally:
        up.close()
