"""E4 run-path integration: a real `run_campaign` through the budget + per-run proxy, using the
`FakeDocker` container-callback + in-process fake Messages API (no real Docker). Validates that the
scheduler opens a `run_open`, forwards through the proxy, records the D6 `end` (proxy object +
cost_source), closes the run, and that a funds-short scope ends `paused_budget`.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
import test_backends as tb
import test_proxy as tp
import test_scheduler as ts

from bench import proxy as px
from bench import proxy_factory as pf
from bench import rehearse_fake as rf
from bench import scheduler as sc

pytestmark = pytest.mark.skipif(os.name == "nt", reason="real proxy backend is POSIX-only")

_SEND_BODY = (
    b'{"model":"claude-sonnet-5-5","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}'
)


def _forward(port: int, run_token: str) -> None:
    import socket

    head = (
        f"POST /v1/messages HTTP/1.1\r\nHost: host.docker.internal:{port}\r\n"
        f"x-api-key: {run_token}\r\nContent-Length: {len(_SEND_BODY)}\r\n\r\n"
    ).encode()
    sock = socket.create_connection(("127.0.0.1", port), timeout=rf.DEADLINE)
    try:
        sock.sendall(head + _SEND_BODY)
        sock.settimeout(rf.DEADLINE)
        while sock.recv(65536):
            pass
    except OSError:
        pass
    finally:
        sock.close()


def _fix_stage(budget: Any, bid: str, *, stage: str = "screening") -> None:
    """Write the stage_fixed record a real run_open needs (matching the scope's authorise)."""
    auth = budget.view().campaigns[bid].authorised[stage]
    budget.write(
        lambda _s: {
            "kind": "stage_fixed",
            "budget_id": bid,
            "stage": stage,
            "header": {},
            "r": int(auth["r"]),
            "price_date": auth["price_date"],
            "policy_sha256": auth["policy_sha256"],
            "prices": {},
            "plan": None,
            "plan_sha256": None,
        }
    )


def _factory(tmp_path: Path, up: rf.FakeUpstream, *, r: int, cap: int) -> tuple[Any, Any, str]:
    budget, bid = tb._proxy_journal(tmp_path, scope="screening", r=r, cap=cap)
    _fix_stage(budget, bid)
    factory = pf.ProxyFactory(
        tb.PROXY_KEY, budget, bid, "screening", tp.check_policy(tmp_path), budget.view().salt,
        workspace=tmp_path, upstream=px.Upstream(host="127.0.0.1", port=up.port, tls=False),
    )  # fmt: skip
    return factory, budget, bid


def _campaign(
    tmp_path: Path, backend: Any, *, monkeypatch: pytest.MonkeyPatch
) -> tuple[sc.CampaignStatus, Any]:
    monkeypatch.setattr(tb.bk.platform, "system", lambda: "Darwin")
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    clock = ts.Clock()
    led = ts._ledger(tmp_path)
    status = sc.run_campaign(
        ts._keys(arms=("baseline",)),  # a real arm with a template in _proxy_backend
        backend=backend,
        ledger=led,
        arms={**ts.ARMS, **ts.am.load_arms()},
        tasks=ts.TASKS,
        workspace=tmp_path,
        frozen=None,
        grader=ts.Grades(),
        keep_images=frozenset(),
        clock=clock,
        sleep=clock.sleep,
        account=tmp_path / "account",
        rehearsal_id=lambda _arm: "a" * 64,
    )
    return status, led


def test_run_campaign_forwards_through_the_proxy_and_records_the_d6_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    up = rf.FakeUpstream(rf.rehearsal_script())
    try:
        factory, budget, _ = _factory(tmp_path, up, r=10**12, cap=10**15)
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

        backend = tb._proxy_backend(tmp_path, tb.FakeDocker(container=container), factory)
        _status, led = _campaign(tmp_path, backend, monkeypatch=monkeypatch)
        ends = [r for r in led.records() if r["kind"] == "end"]
        assert ends, "a run completed"
        assert ends[0].get("proxy") is not None and ends[0].get("cost_source") in (
            "client",
            "proxy",
        )
        assert up.saw_key(tb.PROXY_KEY)  # the upstream received the real key
        # the run opened and closed cleanly; nothing retired
        view = budget.view()
        assert view.open_run is None and view.retired == frozenset()
    finally:
        up.close()


def test_run_campaign_funds_short_is_paused_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    up = rf.FakeUpstream(rf.rehearsal_script())
    try:
        # R + M exceeds the cap, so run_open is refused for funds -> paused_budget
        factory, _budget, _ = _factory(tmp_path, up, r=10**6, cap=1)
        backend = tb._proxy_backend(tmp_path, tb.FakeDocker(container=tb._proxy_ok), factory)
        status, _led = _campaign(tmp_path, backend, monkeypatch=monkeypatch)
        assert status == "paused_budget"
    finally:
        up.close()
