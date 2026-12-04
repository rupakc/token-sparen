"""ProxyFactory / ProxySession and the journal run-helpers (E4 proxy backend, Task 3)."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pytest

from bench import budget as bd
from bench import budget_log as bl
from bench import proxy as px
from bench import proxy_factory as pf
from bench import proxy_policy as pp

KEY = "sk-ant-api" + "A1b2C3d4" * 4  # synthetic, never a real credential
SALT = "s" * 64
RE = "a" * 64  # a rehearsal id is a 64-hex sha
UP = px.Upstream(host="127.0.0.1", port=1, tls=False)  # these tests send no requests
_n = 0


def _nid() -> str:
    global _n
    _n += 1
    return f"{_n:032x}"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _policy(m: int = 10**11) -> pp.Policy:
    return pp.Policy(
        model="claude-x",
        models={},
        fields=frozenset(),
        tool_types=frozenset(),
        content_types=frozenset(),
        context_edits=frozenset(),
        sha256="0" * 64,
        max_reservation=m,
    )


def _journal(
    tmp_path: Path, *, scope: str = "smoke-screening", r: int = 10**12, cap: int = 10**15
) -> tuple[bd.Budget, str]:
    parent = tmp_path / f"j{_nid()}"
    parent.mkdir()
    budget = bd.Budget.create(parent, clock=lambda: 1.0)
    bid = _nid()

    def put(rec: dict[str, Any]) -> None:
        budget.write(lambda _s, rec=rec: rec)  # type: ignore[misc]

    put(
        {
            "kind": "init",
            "budget_id": bid,
            "campaign": "m5",
            "workspace": "/w",
            "workspace_sha256": _sha("/w"),
        }
    )
    put(
        {
            "kind": "authorise",
            "budget_id": bid,
            "scope": scope,
            "cap": cap,
            "r": r,
            "provider_limit": max(cap, 10**18),
            "price_date": "2026-11-30",
            "price_sha256": _sha("p"),
            "policy_sha256": _sha("q"),
            "global_inference": True,
            "no_priority_tier": True,
        }
    )
    return budget, bid


def _factory(tmp_path: Path, **kw: Any) -> tuple[pf.ProxyFactory, bd.Budget, str]:
    budget, bid = _journal(tmp_path, **kw)
    factory = pf.ProxyFactory(
        KEY,
        budget,
        bid,
        "smoke-screening",
        _policy(),
        SALT,
        workspace=tmp_path,
        upstream=UP,
    )
    return factory, budget, bid


def _req(
    tmp_path: Path,
    *,
    attempt: int = 1,
    key_id: str = "m5/screening/baseline/0/django__x",
    rehearsal_id: str = RE,
) -> pf.OpenReq:
    run_dir = tmp_path / "smoke" / "runs" / "screening" / "baseline" / f"a{attempt}"
    run_dir.mkdir(parents=True, exist_ok=True)
    return pf.OpenReq(key_id=key_id, attempt=attempt, run_dir=run_dir, rehearsal_id=rehearsal_id)


def test_open_writes_run_open_with_distinct_key_id_and_fingerprint(tmp_path: Path) -> None:
    factory, budget, bid = _factory(tmp_path)
    session = factory.open(_req(tmp_path))
    try:
        assert session.started
        assert session.url.startswith("http://host.docker.internal:")
        assert session.run_token.startswith("tsb-run-")
        run = budget.view().runs[session.run_id]
        assert run.key_id == "m5/screening/baseline/0/django__x"  # the D9 logical path
        assert run.fingerprint == bd.fingerprint(SALT, KEY)  # a separate field
        assert run.key_id != run.fingerprint
    finally:
        session.close(drain=0.0)


def test_secret_is_the_key_and_absent_from_repr(tmp_path: Path) -> None:
    factory, budget, bid = _factory(tmp_path)
    session = factory.open(_req(tmp_path))
    try:
        assert session.secret == KEY
        assert KEY not in repr(session)
        assert KEY not in repr(factory)
    finally:
        session.close(drain=0.0)


def test_close_does_not_write_run_close_then_stop_then_close_run(tmp_path: Path) -> None:
    factory, budget, bid = _factory(tmp_path)
    session = factory.open(_req(tmp_path))
    session.revoke()
    report = session.close(drain=0.0)
    assert report.run_id == session.run_id
    assert not budget.view().runs[session.run_id].closed  # close() did NOT run_close (safety #1)
    pf.write_run_stop(budget, session.run_id, "key_leak", fingerprint=session.fingerprint)
    pf.close_run(budget, session.run_id)
    state = budget.view()
    assert state.runs[session.run_id].closed
    assert session.fingerprint in state.retired  # key_leak retires durably


def test_write_run_stop_is_idempotent(tmp_path: Path) -> None:
    factory, budget, bid = _factory(tmp_path)
    session = factory.open(_req(tmp_path))
    session.close(drain=0.0)
    pf.write_run_stop(budget, session.run_id, "other_leak")
    first = budget.view().runs[session.run_id].stops["other_leak"]
    pf.write_run_stop(budget, session.run_id, "other_leak")  # recovery reuse: a no-op
    assert budget.view().runs[session.run_id].stops["other_leak"] == first


def test_open_too_little_left_is_paused_budget(tmp_path: Path) -> None:
    # r + m (10**12 + 10**11) exceeds the cap -> the engine refuses with code "funds"
    factory, budget, bid = _factory(tmp_path, cap=10**12 + 1, r=10**12)
    with pytest.raises(pf.RunNotOpened) as ei:
        factory.open(_req(tmp_path))
    assert ei.value.paused_budget is True
    assert ei.value.handover is False


def test_open_other_run_open_is_plain_run_not_opened(tmp_path: Path) -> None:
    factory, budget, bid = _factory(tmp_path)
    first = factory.open(_req(tmp_path, key_id="m5/screening/baseline/0/a"))
    try:
        with pytest.raises(pf.RunNotOpened) as ei:
            factory.open(_req(tmp_path, attempt=2, key_id="m5/screening/baseline/0/b"))
        assert ei.value.paused_budget is False
        assert ei.value.handover is False
    finally:
        first.close(drain=0.0)


def test_open_journal_failure_is_handover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    factory, budget, bid = _factory(tmp_path)

    def boom(_build: Any) -> Any:
        raise bl.JournalFailed("a write failed")

    monkeypatch.setattr(budget, "write", boom)
    with pytest.raises(pf.RunNotOpened) as ei:
        factory.open(_req(tmp_path))
    assert ei.value.handover is True
