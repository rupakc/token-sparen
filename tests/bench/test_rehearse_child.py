"""R1 rehearsal (D9): the child runner (`rehearse.run_child`) — a proxied run through the
in-process fake Messages API via the `FakeDocker` container-callback pattern, and recovery of a
run left open by a crash. The real container surfaces (checks 1/2/5/6) are the owner-host
integration; here the recover+run core is exercised in CI.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
import test_backends as tb
import test_proxy as tp

from bench import budget as bd
from bench import proxy as px
from bench import proxy_factory as pf
from bench import rehearse
from bench import rehearse_fake as rf

pytestmark = pytest.mark.skipif(os.name == "nt", reason="rehearsal is POSIX-only")


@pytest.fixture
def ok_host(monkeypatch: pytest.MonkeyPatch) -> None:
    import bench.backends as bk

    monkeypatch.setattr(bk.platform, "system", lambda: "Darwin")
    monkeypatch.delenv("DOCKER_HOST", raising=False)


def _send_one_request(port: int, run_token: str) -> None:
    import socket

    body = (
        b'{"model":"claude-sonnet-5-5","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}'
    )
    head = (
        f"POST /v1/messages HTTP/1.1\r\nHost: host.docker.internal:{port}\r\n"
        f"x-api-key: {run_token}\r\nContent-Length: {len(body)}\r\n\r\n"
    ).encode()
    sock = socket.create_connection(("127.0.0.1", port), timeout=rf.DEADLINE)
    try:
        sock.sendall(head + body)
        sock.settimeout(rf.DEADLINE)
        while sock.recv(65536):
            pass
    except OSError:
        pass
    finally:
        sock.close()


def _factory(
    tmp_path: Path, budget: bd.Budget, bid: str, up: rf.FakeUpstream, policy: Any
) -> pf.ProxyFactory:
    return pf.ProxyFactory(
        tb.PROXY_KEY,
        budget,
        bid,
        bd.REHEARSAL_SCOPE,
        policy,
        budget.view().salt,
        workspace=tmp_path,
        rehearsal_id="a" * 64,
        upstream=px.Upstream(host="127.0.0.1", port=up.port, tls=False),
    )


def _budget(tmp_path: Path, policy: Any) -> tuple[bd.Budget, str]:
    return rehearse.rehearsal_budget(
        tmp_path / "state",
        workspace=tmp_path,
        policy_sha256="a" * 64,
        today="2026-12-03",
        max_reservation=policy.max_reservation,
    )


def test_run_child_forwards_through_the_fake_and_reports_saw_key(
    tmp_path: Path, ok_host: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    up = rf.FakeUpstream(rf.rehearsal_script())
    try:
        policy = tp.check_policy(tmp_path)
        budget, bid = _budget(tmp_path, policy)
        factory = _factory(tmp_path, budget, bid, up, policy)
        holder: dict[str, pf.ProxySession] = {}
        real_open = factory.open

        def capture(req: pf.OpenReq) -> pf.ProxySession:
            session = real_open(req)
            holder["s"] = session
            return session

        monkeypatch.setattr(factory, "open", capture)

        def container(out: Path, env: Any) -> None:
            _send_one_request(holder["s"]._proxy.port, holder["s"].run_token)
            tb._proxy_ok(out, env)

        docker = tb.FakeDocker(container=container)
        backend = tb._proxy_backend(tmp_path, docker, factory)
        result = rehearse.run_child(
            budget=budget,
            workspace=tmp_path,
            key=tb.PROXY_KEY,
            backend=backend,
            req=tb._req(tmp_path),
            runner=docker,
            upstream=up,
        )
        assert result.outcome is not None and result.outcome.status == ("ok", "success")
        assert result.upstream_saw_key is True  # the fake upstream received the real key
        assert not result.recovered
        assert budget.view().open_run is None  # the run was opened and closed
    finally:
        up.close()


def test_run_child_recover_only_closes_an_open_run(tmp_path: Path, ok_host: None) -> None:
    up = rf.FakeUpstream(rf.rehearsal_script())
    try:
        policy = tp.check_policy(tmp_path)
        budget, bid = _budget(tmp_path, policy)
        salt = budget.view().salt
        run_id = bd.new_id()
        (tmp_path / "run-x").mkdir()
        budget.write(
            lambda _s: {
                "kind": "run_open",
                "budget_id": bid,
                "run_id": run_id,
                "scope": bd.REHEARSAL_SCOPE,
                "key_id": "rehearsal/screening/baseline/0/t",
                "attempt": 1,
                "run_dir": "run-x",
                "r": policy.max_reservation,
                "m": policy.max_reservation,
                "rehearsal_id": "a" * 64,
                "fingerprint": bd.fingerprint(salt, tb.PROXY_KEY),
            }
        )
        assert budget.view().open_run == run_id
        docker = tb.FakeDocker()
        result = rehearse.run_child(
            budget=budget,
            workspace=tmp_path,
            key=tb.PROXY_KEY,
            backend=tb._proxy_backend(
                tmp_path, docker, _factory(tmp_path, budget, bid, up, policy)
            ),
            req=tb._req(tmp_path),
            runner=docker,
            upstream=up,
            recover_only=True,
        )
        assert result.recovered
        assert result.outcome is None  # recover-only: no run
        assert budget.view().open_run is None  # recovered and closed
    finally:
        up.close()
