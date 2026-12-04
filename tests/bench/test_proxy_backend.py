"""E4 proxy backend integration (proxy backend, Task 8): one real `DockerBackend.run(proxy)`
forward through the in-process `FakeUpstream`, and a crash recovered by `recover_open_run`.

Reuses the unit fixtures: `test_proxy` for the upstream/client/policy, `test_backends` for the
fake docker and the proxy backend builder."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import test_backends as tb
import test_proxy as tp

from bench import backends as bk
from bench import proxy as px
from bench import proxy_factory as pf
from bench import recover as rc
from bench.proxy_gate import HandOver


@pytest.fixture
def ok_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bk.platform, "system", lambda: "Darwin")
    monkeypatch.delenv("DOCKER_HOST", raising=False)


def _send_one_request(port: int, run_token: str) -> None:
    """Drive one `/v1/messages` request through the proxy (as the container's agent would),
    presenting the run token; the proxy swaps it for the real key upstream."""
    body = json.dumps(
        {"model": tp.SONNET, "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]}
    ).encode()
    head = (
        f"POST /v1/messages HTTP/1.1\r\nHost: host.docker.internal:{port}\r\n"
        f"x-api-key: {run_token}\r\nContent-Length: {len(body)}\r\n\r\n"
    ).encode()
    client = tp.Client(port)
    try:
        client.send(head + body)
        client.head()
        client.read_until_close()
    finally:
        client.close()


def test_proxy_backend_forwards_through_the_upstream_then_tears_down(
    tmp_path: Path, ok_host: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    up = tp.FakeUpstream(tp.echo_known)
    try:
        budget, bid = tb._proxy_journal(tmp_path)
        factory = pf.ProxyFactory(
            tb.PROXY_KEY, budget, bid, "smoke-screening", tp.check_policy(tmp_path),
            budget.view().salt, workspace=tmp_path,
            upstream=px.Upstream(host="127.0.0.1", port=up.port, tls=False),
        )  # fmt: skip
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
        out = tb._proxy_backend(tmp_path, docker, factory).run(
            tb._req(tmp_path, rehearsal_id=tb.REHEARSAL)
        )

        assert out.status == ("ok", "success"), out.problems
        assert out.proxy is not None
        assert out.proxy.requests == 1 and out.proxy.successes == 1
        assert out.proxy.known > 0 and out.proxy.charges.get("ok") == 1  # one known charge
        # the full lifecycle landed: run_open ... settle ... run_close
        run = budget.view().runs[out.proxy.run_id]
        assert run.closed and run.known > 0 and not run.reservations
        assert budget.view().retired == frozenset()
        # the proxy swapped the mounted run token for the REAL key only on the wire upstream
        assert up.saw_key(tb.PROXY_KEY)
        assert docker.secret_seen is not None and docker.secret_seen[0].startswith("tsb-run-")
        for call_argv, call_env, _t in docker.calls:
            assert not any(tb.PROXY_KEY in a for a in call_argv)
            assert not any(tb.PROXY_KEY in v for v in call_env.values())
    finally:
        up.close()


def test_proxy_backend_crash_is_recovered(
    tmp_path: Path, ok_host: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker = tb.FakeDocker(container=tb._proxy_ok)
    factory, budget, _ = tb._proxy_factory(tmp_path)
    backend = tb._proxy_backend(tmp_path, docker, factory)

    real_close = bk.close_run

    def boom(*a: Any, **k: Any) -> None:
        raise bk.JournalError("the journal went down at run_close")

    monkeypatch.setattr(bk, "close_run", boom)
    with pytest.raises(HandOver):
        backend.run(tb._req(tmp_path, rehearsal_id=tb.REHEARSAL))
    run_id = next(iter(budget.view().runs))
    assert not budget.view().runs[run_id].closed  # left open for recovery

    # the journal is back; restore ONLY close_run (keep the ok_host platform patch) and recover
    monkeypatch.setattr(bk, "close_run", real_close)
    rc.recover_open_run(budget, run_id, key=tb.PROXY_KEY, workspace=tmp_path, runner=docker)
    assert budget.view().runs[run_id].closed
    assert budget.view().retired == frozenset()  # a clean run: nothing retired


def test_recover_bad_input_after_a_crash_changes_nothing(
    tmp_path: Path, ok_host: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker = tb.FakeDocker(container=tb._proxy_ok)
    factory, budget, _ = tb._proxy_factory(tmp_path)
    backend = tb._proxy_backend(tmp_path, docker, factory)

    real_close = bk.close_run

    def boom(*a: Any, **k: Any) -> None:
        raise bk.JournalError("down")

    monkeypatch.setattr(bk, "close_run", boom)
    with pytest.raises(HandOver):
        backend.run(tb._req(tmp_path, rehearsal_id=tb.REHEARSAL))
    run_id = next(iter(budget.view().runs))
    monkeypatch.setattr(bk, "close_run", real_close)  # restore only close_run; keep ok_host
    with pytest.raises(rc.RecoveryRefused):  # a wrong key: recovery refuses, writes nothing
        rc.recover_open_run(
            budget, run_id, key="sk-ant-api" + "Z9y8X7w6" * 4, workspace=tmp_path, runner=docker
        )
    assert not budget.view().runs[run_id].closed
