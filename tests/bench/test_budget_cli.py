"""The owner ``budget`` CLI verbs (plan 2026-12-02-e4-budget-cli.md; spec D5)."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from bench import budget as bd
from bench import budget_cli, cli
from bench import credentials as cr
from bench.budget import Budget, State, new_id
from bench.credentials import CliError

# Budget verbs are real commands (they go through open_workspace's host check); they are refused
# on Windows exactly like the other real-command tests (open_workspace -> _require_benchmark_host).
pytestmark = pytest.mark.skipif(
    os.name == "nt", reason="real budget commands are refused on Windows (POSIX-only)"
)

ACCOUNT_ENV = bd.ACCOUNT_ENV


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A temporary home that both ``credentials.pwd_home`` and ``$HOME`` agree on (so the real
    ``~/.token-sparen-bench`` is never touched), with the state override unset."""
    h = tmp_path / "home"
    h.mkdir(mode=0o700)
    monkeypatch.setattr(cr, "pwd_home", lambda: h)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.delenv(ACCOUNT_ENV, raising=False)
    yield h


@pytest.fixture(autouse=True)
def _stub_harness(monkeypatch: pytest.MonkeyPatch) -> None:
    """The mutating budget verbs require the pinned harness clone (spec l.369); stub that check
    for every test (a real clone is heavy). A dedicated test re-patches it to verify the wiring."""
    monkeypatch.setattr(cli, "_require_harness", lambda ws: None)


def _account(home: Path) -> Path:
    return home / bd.ACCOUNT_DIRNAME


def _ws(tmp_path: Path, name: str = "ws") -> cli.Workspace:
    root = tmp_path / name
    root.mkdir(mode=0o700, exist_ok=True)
    resolved = Path(os.path.realpath(root))
    return cli.Workspace(root=resolved, meta={"dry_run": False, "campaign": None})


def _seed_ready(account: Path, ws: cli.Workspace, campaign: str = "m5") -> str:
    """Seed a ready campaign (host + init records) and ``W/budget.json``; return the budget id."""
    workspace = os.path.realpath(ws.root)
    ws_sha = _sha(workspace)
    try:
        b = Budget.create(account)
    except bd.budget_log.JournalExists:
        b = Budget(account)
    rec = b.write(
        lambda s: {
            "kind": "init",
            "budget_id": new_id(),
            "campaign": campaign,
            "workspace": workspace,
            "workspace_sha256": ws_sha,
        }
    )
    assert rec is not None
    bid = str(rec["budget_id"])
    state = b.view()
    cli._write_json(
        ws.root / "budget.json",
        {"host_id": state.host_id, "budget_id": bid, "campaign": campaign},
    )
    return bid


# --- Task 1: identity, state detection, parser --------------------------------------------------


def test_require_real_state_refuses_env_and_foreign_home(home: Path) -> None:
    account = _account(home)
    assert cr.require_real_state({"HOME": str(home)}) == account
    assert cr.require_real_state({}) == account  # HOME unset is allowed
    with pytest.raises(CliError):
        cr.require_real_state({ACCOUNT_ENV: str(home), "HOME": str(home)})
    with pytest.raises(CliError):
        cr.require_real_state({"HOME": str(home / "elsewhere")})


def test_budget_state_new_ready_broken(tmp_path: Path, home: Path) -> None:
    account = _account(home)
    # new: no budget/ and no budget.json
    ws_new = _ws(tmp_path, "new")
    assert budget_cli._budget_state(ws_new, account) == "new"
    # ready: host + init + a matching budget.json
    ws_ready = _ws(tmp_path, "ready")
    _seed_ready(account, ws_ready)
    assert budget_cli._budget_state(ws_ready, account) == "ready"
    # new again: a valid journal but no init for this workspace and no budget.json
    ws_fresh = _ws(tmp_path, "fresh")
    assert budget_cli._budget_state(ws_fresh, account) == "new"
    # broken: an interrupted init (an init record but no budget.json)
    ws_half = _ws(tmp_path, "half")
    _seed_ready(account, ws_half, campaign="half")
    (ws_half.root / "budget.json").unlink()
    assert budget_cli._budget_state(ws_half, account) == "broken"


def test_budget_state_broken_on_lost_journal(tmp_path: Path, home: Path) -> None:
    account = _account(home)
    ws = _ws(tmp_path, "lost")
    # a budget/ directory with no valid journal is a lost journal
    (account / "budget").mkdir(parents=True, mode=0o700)
    cli._write_json(ws.root / "budget.json", {"host_id": "a", "budget_id": "b", "campaign": "m5"})
    assert budget_cli._budget_state(ws, account) == "broken"


def test_budget_group_parses(tmp_path: Path) -> None:
    parser = cli.build_parser()
    args = parser.parse_args(["budget", "status", "--out", str(tmp_path / "ws")])
    assert args.verb == "status" and args.fn is budget_cli.cmd_budget
    with pytest.raises(SystemExit):
        parser.parse_args(["budget", "frobnicate", "--out", str(tmp_path / "ws")])


# --- Task 2: budget init ------------------------------------------------------------------------


def _records(account: Path) -> list[dict[str, Any]]:
    path = account / "budget" / "journal.jsonl"
    if not path.is_file():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x]


def _wsdir(tmp_path: Path, name: str = "ws") -> Path:
    root = tmp_path / name
    root.mkdir(mode=0o700, exist_ok=True)
    return root


def _init(ws: Path, campaign: str = "m5") -> int:
    return cli.main(["budget", "init", "--out", str(ws), "--campaign", campaign])


def test_init_creates_journal_budget_json_and_record(tmp_path: Path, home: Path) -> None:
    account = _account(home)
    ws = _wsdir(tmp_path)
    assert _init(ws) == 0
    recs = _records(account)
    assert [r["kind"] for r in recs] == ["host", "init"]
    init = recs[1]
    assert "workspace" in init and "workspace_path" not in init
    assert init["workspace_sha256"] == _sha(init["workspace"])
    assert init["campaign"] == "m5"
    binding = json.loads((Path(os.path.realpath(ws)) / "budget.json").read_text("utf-8"))
    assert binding["campaign"] == "m5" and binding["budget_id"] == init["budget_id"]


def test_init_repeat_on_ready_is_a_noop(tmp_path: Path, home: Path) -> None:
    account = _account(home)
    ws = _wsdir(tmp_path)
    assert _init(ws) == 0
    assert _init(ws) == 0  # identical repeat
    assert [r["kind"] for r in _records(account)] == ["host", "init"]  # no second init


def test_init_restores_a_missing_budget_json_before_authorise(tmp_path: Path, home: Path) -> None:
    account = _account(home)
    ws = _wsdir(tmp_path)
    assert _init(ws) == 0
    binding = Path(os.path.realpath(ws)) / "budget.json"
    binding.unlink()
    assert _init(ws) == 0
    assert binding.is_file()  # restored while the campaign has no authorise
    assert [r["kind"] for r in _records(account)] == ["host", "init"]


def test_init_refuses_a_second_campaign_in_one_workspace(tmp_path: Path, home: Path) -> None:
    ws = _wsdir(tmp_path)
    assert _init(ws, "m5") == 0
    assert _init(ws, "other") == 2  # the workspace already holds a campaign
    assert [r["kind"] for r in _records(_account(home))] == ["host", "init"]


def test_init_does_not_restore_budget_json_after_authorise(tmp_path: Path, home: Path) -> None:
    account = _account(home)
    ws = _wsdir(tmp_path)
    assert _init(ws) == 0
    recs = _records(account)
    bid = recs[1]["budget_id"]
    # seed an authorise for the campaign directly through the engine
    b = Budget(account)
    b.write(
        lambda s: {
            "kind": "authorise",
            "budget_id": bid,
            "scope": "smoke-screening",
            "cap": 1000,
            "r": 100,
            "provider_limit": 10_000,
            "price_date": "2026-11-30",
            "price_sha256": _sha("p"),
            "policy_sha256": _sha("q"),
            "global_inference": True,
            "no_priority_tier": True,
        }
    )
    binding = Path(os.path.realpath(ws)) / "budget.json"
    binding.unlink()
    assert _init(ws) == 0  # still a no-op
    assert not binding.is_file()  # not restored once the campaign is authorised


# --- Task 3: budget authorise -------------------------------------------------------------------


def _toml(value: Any) -> str:
    if isinstance(value, dict):
        return "{" + ", ".join(f"{json.dumps(k)} = {_toml(v)}" for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(map(_toml, value)) + "]"
    return json.dumps(value)


def _stage_section(model: str, *aux: str) -> dict[str, Any]:
    models = (model, *aux)
    return {
        "model": model,
        "fields": ["max_tokens", "messages", "model", "system", "tools"],
        "tool_types": ["bash_20250124"],
        "content_types": ["text"],
        "context_edits": ["clear_tool_uses_20250919"],
        "aliases": {m: [] for m in models},
        "locations": {m: ["global"] for m in models},
    }


def _write_policy(
    tmp_path: Path, *, stages: tuple[str, ...] = ("screening", "confirmation")
) -> Path:
    sonnet, opus, haiku = "claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5"
    doc: dict[str, Any] = {
        "models": {m: {"ctx": 1_000_000, "max_output": 128_000} for m in (sonnet, opus, haiku)},
    }
    if "screening" in stages:
        doc["screening"] = _stage_section(sonnet, haiku)
    if "confirmation" in stages:
        doc["confirmation"] = _stage_section(opus)
    path = tmp_path / "policy.toml"
    path.write_text("".join(f"{json.dumps(k)} = {_toml(v)}\n" for k, v in doc.items()), "utf-8")
    return path


@pytest.fixture
def policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = _write_policy(tmp_path)
    monkeypatch.setattr(budget_cli, "_policy_path", lambda: path)
    return path


def _authorise(ws: Path, **over: str) -> int:
    today = dt.date.today().isoformat()
    opts = {
        "--campaign": "m5",
        "--scope": "screening",
        "--usd": "1.2345678",
        "--run-cap-usd": "0.5",
        "--price-confirmed-on": today,
        "--provider-limit-usd": "2",
    }
    opts.update({f"--{k}": v for k, v in over.items()})
    argv = ["budget", "authorise", "--out", str(ws)]
    for k, v in opts.items():
        argv += [k, v]
    argv += ["--attest-global-inference", "--attest-no-priority-tier"]
    return cli.main(argv)


def test_authorise_writes_the_record_with_micro_usd_and_hashes(
    tmp_path: Path, home: Path, policy: Path
) -> None:
    account = _account(home)
    ws = _wsdir(tmp_path)
    assert _init(ws) == 0
    assert _authorise(ws) == 0
    auth = [r for r in _records(account) if r["kind"] == "authorise"][-1]
    assert auth["scope"] == "screening"
    assert auth["cap"] == 1_234_568  # ceil(1.2345678 * 1e6)
    assert auth["r"] == 500_000 and auth["provider_limit"] == 2_000_000
    assert auth["price_date"] == dt.date.today().isoformat()
    assert auth["global_inference"] is True and auth["no_priority_tier"] is True
    import bench.proxy_policy as pp

    assert auth["policy_sha256"] == pp.load_policy(policy, "screening").sha256
    assert auth["price_sha256"] == budget_cli._price_sha256()


def test_authorise_rejects_rehearsal_and_unknown_scope_at_parse_time() -> None:
    parser = cli.build_parser()
    for scope in ("rehearsal", "bogus"):
        with pytest.raises(SystemExit):
            parser.parse_args(
                [
                    "budget",
                    "authorise",
                    "--out",
                    "w",
                    "--campaign",
                    "m5",
                    "--scope",
                    scope,
                    "--usd",
                    "1",
                    "--run-cap-usd",
                    "1",
                    "--price-confirmed-on",
                    "2026-11-30",
                    "--provider-limit-usd",
                    "1",
                ]
            )


def test_authorise_refuses_a_stale_or_future_price_date(
    tmp_path: Path, home: Path, policy: Path
) -> None:
    ws = _wsdir(tmp_path)
    assert _init(ws) == 0
    stale = (dt.date.today() - dt.timedelta(days=8)).isoformat()
    future = (dt.date.today() + dt.timedelta(days=1)).isoformat()
    assert _authorise(ws, **{"price-confirmed-on": stale}) == 2
    assert _authorise(ws, **{"price-confirmed-on": future}) == 2


def test_authorise_refuses_a_scope_whose_stage_is_absent_from_the_policy(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    only_screening = _write_policy(tmp_path, stages=("screening",))
    monkeypatch.setattr(budget_cli, "_policy_path", lambda: only_screening)
    ws = _wsdir(tmp_path)
    assert _init(ws) == 0
    assert _authorise(ws, scope="confirmation") == 2


def test_authorise_refuses_a_provider_limit_below_the_caps(
    tmp_path: Path, home: Path, policy: Path
) -> None:
    ws = _wsdir(tmp_path)
    assert _init(ws) == 0
    assert _authorise(ws, usd="1", **{"provider-limit-usd": "0.5"}) == 2


def test_authorise_refuses_a_new_or_broken_campaign(
    tmp_path: Path, home: Path, policy: Path
) -> None:
    ws_new = _wsdir(tmp_path, "new")
    # a bound-but-uninitialised workspace is new; authorise refuses it
    assert _authorise(ws_new) == 2


# --- Task 4: budget status ----------------------------------------------------------------------


def _open_or_create(account: Path) -> Budget:
    try:
        return Budget.create(account)
    except bd.budget_log.JournalExists:
        return Budget(account)


def _seed_stopped_run(
    account: Path,
    ws: cli.Workspace,
    *,
    campaign: str = "m5",
    reason: str = "key_leak",
    close: bool = True,
) -> tuple[str, str]:
    """Seed host -> init -> authorise -> stage_fixed -> run_open -> stop (-> run_close) through
    the engine, plus ``W/budget.json``; return (budget_id, stop_id). ``close=False`` leaves the
    run open."""
    workspace = os.path.realpath(ws.root)
    ws_sha = _sha(workspace)
    policy_sha, price_sha = _sha("policy"), _sha("prices")
    b = _open_or_create(account)
    init = b.write(
        lambda s: {
            "kind": "init",
            "budget_id": new_id(),
            "campaign": campaign,
            "workspace": workspace,
            "workspace_sha256": ws_sha,
        }
    )
    assert init is not None
    bid = str(init["budget_id"])
    b.write(
        lambda s: {
            "kind": "authorise",
            "budget_id": bid,
            "scope": "screening",
            "cap": 10_000,
            "r": 100,
            "provider_limit": 10_000,
            "price_date": "2026-11-30",
            "price_sha256": price_sha,
            "policy_sha256": policy_sha,
            "global_inference": True,
            "no_priority_tier": True,
        }
    )
    b.write(
        lambda s: {
            "kind": "stage_fixed",
            "budget_id": bid,
            "stage": "screening",
            "header": {"campaign": campaign, "arms": ["baseline"]},
            "r": 100,
            "price_date": "2026-11-30",
            "policy_sha256": policy_sha,
            "prices": {"claude-sonnet-5-5": {"input": 2.0}},
            "plan": None,
            "plan_sha256": None,
        }
    )
    run_id = new_id()
    b.write(
        lambda s: {
            "kind": "run_open",
            "budget_id": bid,
            "run_id": run_id,
            "scope": "screening",
            "key_id": "m5/screening/baseline/0/t",
            "attempt": 1,
            "run_dir": "runs/screening/ab/cd",
            "r": 100,
            "m": 50,
            "rehearsal_id": _sha("rehearsal"),
            "fingerprint": "f" * 16,
        }
    )
    stop_id = new_id()
    fp = "f" * 16 if reason in ("key_leak", "unscanned") else None
    b.write(
        lambda s: {
            "kind": "stop",
            "budget_id": bid,
            "stop_id": stop_id,
            "run_id": run_id,
            "reason": reason,
            "fingerprint": fp,
        }
    )
    if close:
        b.write(lambda s: {"kind": "run_close", "budget_id": bid, "run_id": run_id})
    state = b.view()
    cli._write_json(
        ws.root / "budget.json",
        {"host_id": state.host_id, "budget_id": bid, "campaign": campaign},
    )
    return bid, stop_id


def test_status_lists_caps_spend_and_stops_without_secrets(
    tmp_path: Path, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    account = _account(home)
    ws = _ws(tmp_path)
    _seed_stopped_run(account, ws)
    salt = Budget(account).view().salt
    assert cli.main(["budget", "status", "--out", str(ws.root)]) == 0
    out = capsys.readouterr().out
    assert "screening" in out and "cap" in out and "key_leak" in out
    assert "sk-ant" not in out and salt not in out


def test_status_warns_on_new_and_broken_without_a_traceback(
    tmp_path: Path, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    account = _account(home)
    ws_new = _wsdir(tmp_path, "new")
    assert cli.main(["budget", "status", "--out", str(ws_new)]) == 0
    assert "budget status" in capsys.readouterr().out
    # a lost journal: a budget/ directory with no valid journal
    (account / "budget").mkdir(parents=True, mode=0o700)
    os.chmod(account / "budget", 0o700)
    ws_lost = _wsdir(tmp_path, "lost")
    cli._write_json(ws_lost / "budget.json", {"host_id": "a", "budget_id": "b", "campaign": "m5"})
    assert cli.main(["budget", "status", "--out", str(ws_lost)]) == 0
    assert "warning" in capsys.readouterr().out.lower()


# --- Task 5: budget end-campaign ----------------------------------------------------------------


def _end_campaign(ws: cli.Workspace, campaign: str = "m5", reason: str = "owner decision") -> int:
    return cli.main(
        [
            "budget",
            "end-campaign",
            "--out",
            str(ws.root),
            "--campaign",
            campaign,
            "--reason",
            reason,
        ]
    )


def test_end_campaign_writes_record_then_refuses_a_second(tmp_path: Path, home: Path) -> None:
    account = _account(home)
    ws = _ws(tmp_path)
    _seed_ready(account, ws)
    assert _end_campaign(ws) == 0
    ends = [r for r in _records(account) if r["kind"] == "campaign_end"]
    assert len(ends) == 1 and ends[0]["text"] == "owner decision"
    assert _end_campaign(ws) == 2  # already ended
    assert len([r for r in _records(account) if r["kind"] == "campaign_end"]) == 1


def test_end_campaign_refused_while_the_account_lock_is_held(tmp_path: Path, home: Path) -> None:
    account = _account(home)
    ws = _ws(tmp_path)
    _seed_ready(account, ws)
    with bd.account_lock(account):
        assert _end_campaign(ws) == 2
    assert not any(r["kind"] == "campaign_end" for r in _records(account))


# --- Task 6: budget clear-stop ------------------------------------------------------------------


def _clear_stop(
    ws: cli.Workspace, stop_id: str, campaign: str = "m5", reason: str = "fixed"
) -> int:
    return cli.main(
        [
            "budget",
            "clear-stop",
            "--out",
            str(ws.root),
            "--campaign",
            campaign,
            "--stop",
            stop_id,
            "--reason",
            reason,
        ]
    )


def test_clear_stop_clears_an_uncleared_stop_but_keeps_the_key_retired(
    tmp_path: Path, home: Path
) -> None:
    account = _account(home)
    ws = _ws(tmp_path)
    _bid, stop_id = _seed_stopped_run(account, ws, reason="key_leak")
    assert ("f" * 16) in Budget(account).view().retired
    assert _clear_stop(ws, stop_id) == 0
    cleared = [r for r in _records(account) if r["kind"] == "clear_stop"]
    assert len(cleared) == 1 and cleared[0]["stop_id"] == stop_id
    state = Budget(account).view()
    assert stop_id not in next(iter(state.campaigns.values())).uncleared
    assert ("f" * 16) in state.retired  # retiring a key_leak key is permanent


def test_clear_stop_refuses_unknown_or_already_cleared(tmp_path: Path, home: Path) -> None:
    account = _account(home)
    ws = _ws(tmp_path)
    _bid, stop_id = _seed_stopped_run(account, ws, reason="key_leak")
    assert _clear_stop(ws, new_id()) == 2  # unknown stop id
    assert _clear_stop(ws, stop_id) == 0
    assert _clear_stop(ws, stop_id) == 2  # already cleared


def test_clear_stop_refused_while_a_run_is_open(tmp_path: Path, home: Path) -> None:
    account = _account(home)
    ws = _ws(tmp_path)
    _bid, stop_id = _seed_stopped_run(account, ws, reason="internal", close=False)
    assert Budget(account).view().open_run is not None
    assert _clear_stop(ws, stop_id) == 2
    assert not any(r["kind"] == "clear_stop" for r in _records(account))


# --- Task 7: end-to-end owner setup -------------------------------------------------------------


def test_owner_setup_sequence_init_authorise_status_end(
    tmp_path: Path, home: Path, policy: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    account = _account(home)
    ws = _wsdir(tmp_path)
    assert _init(ws) == 0
    assert _authorise(ws, scope="screening") == 0
    capsys.readouterr()
    assert cli.main(["budget", "status", "--out", str(ws)]) == 0
    out = capsys.readouterr().out
    assert "screening" in out and "active" in out
    assert (
        cli.main(
            ["budget", "end-campaign", "--out", str(ws), "--campaign", "m5", "--reason", "done"]
        )
        == 0
    )
    kinds = [r["kind"] for r in _records(account)]
    assert kinds == ["host", "init", "authorise", "campaign_end"]


# --- drift-check fixes: workspace/campaign pairing and a disagreeing binding ---------------------


def test_init_refuses_a_budget_json_that_disagrees_with_the_journal(
    tmp_path: Path, home: Path
) -> None:
    account = _account(home)
    ws = _wsdir(tmp_path)
    assert _init(ws) == 0
    binding_path = Path(os.path.realpath(ws)) / "budget.json"
    doc = json.loads(binding_path.read_text("utf-8"))
    doc["budget_id"] = "0" * 32  # a budget id the journal does not have
    cli._write_json(binding_path, doc)
    assert _init(ws) == 2  # broken (not an interrupted init): recover, never a silent "ready"
    assert [r["kind"] for r in _records(account)] == ["host", "init"]


def test_control_verbs_refuse_a_campaign_not_bound_to_this_workspace(
    tmp_path: Path, home: Path, policy: Path
) -> None:
    account = _account(home)
    ws1, ws2 = _ws(tmp_path, "one"), _ws(tmp_path, "two")
    _seed_ready(account, ws1, campaign="m5")
    _seed_ready(account, ws2, campaign="other")
    # both campaigns are ready on the host, but each in its own workspace; ws1 is bound to m5
    assert _authorise(ws1.root, campaign="other") == 2
    assert _end_campaign(ws1, campaign="other") == 2
    assert _clear_stop(ws1, new_id(), campaign="other") == 2
    assert not any(
        r["kind"] in ("authorise", "campaign_end", "clear_stop") for r in _records(account)
    )
    # the correct workspace/campaign pairing still authorises
    assert _authorise(ws1.root, campaign="m5") == 0


# --- code-review fixes ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["nan", "inf", "-inf", "notanumber"])
def test_micro_usd_rejects_non_finite_and_garbage(bad: str) -> None:
    with pytest.raises(CliError):
        budget_cli._micro_usd(bad, "--usd")  # never a raw InvalidOperation/OverflowError


@pytest.mark.parametrize("bad", ["nan", "inf"])
@pytest.mark.parametrize("flag", ["usd", "run-cap-usd", "provider-limit-usd"])
def test_authorise_refuses_non_finite_amounts(
    tmp_path: Path, home: Path, policy: Path, flag: str, bad: str
) -> None:
    ws = _wsdir(tmp_path)
    assert _init(ws) == 0
    assert _authorise(ws, **{flag: bad}) == 2  # a CliError, never a raw traceback


def test_view_journal_busy_is_mapped_not_a_traceback(
    tmp_path: Path, home: Path, policy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _wsdir(tmp_path)
    assert _init(ws) == 0

    def busy(self: Budget) -> State:
        raise bd.budget_log.JournalBusy("another process holds the lock")

    monkeypatch.setattr(budget_cli.Budget, "view", busy)
    assert _authorise(ws) == 2  # authorise maps JournalBusy from _budget_state to a CliError
    assert cli.main(["budget", "status", "--out", str(ws)]) == 2  # status too, no traceback


def test_init_after_authorise_does_not_claim_ready(
    tmp_path: Path, home: Path, policy: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ws = _wsdir(tmp_path)
    assert _init(ws) == 0
    assert _authorise(ws) == 0
    binding = Path(os.path.realpath(ws)) / "budget.json"
    binding.unlink()
    capsys.readouterr()
    assert _init(ws) == 0  # a no-op that leaves the state broken
    out = capsys.readouterr().out
    assert "is ready" not in out and not binding.is_file()


def test_init_journal_failed_reports_unknown(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ws = _wsdir(tmp_path)

    def failed(self: Budget, build: Any) -> None:
        raise bd.budget_log.JournalFailed("the state could not follow a written record")

    monkeypatch.setattr(budget_cli.Budget, "write", failed)
    assert _init(ws) == 2
    err = capsys.readouterr().err
    assert "unknown" in err and "budget status" in err  # not a clean "refused"


def test_policy_sha256_distinguishes_malformed_from_absent(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # a screening section that is present but malformed (missing the required keys)
    sonnet = "claude-sonnet-5-5"
    doc: dict[str, Any] = {
        "models": {sonnet: {"ctx": 1_000_000, "max_output": 128_000}},
        "screening": {"model": sonnet},  # missing fields/aliases/locations/...
    }
    path = tmp_path / "policy.toml"
    path.write_text("".join(f"{json.dumps(k)} = {_toml(v)}\n" for k, v in doc.items()), "utf-8")
    monkeypatch.setattr(budget_cli, "_policy_path", lambda: path)
    ws = _wsdir(tmp_path)
    assert _init(ws) == 0
    assert _authorise(ws, scope="screening") == 2
    assert "not in the policy" not in capsys.readouterr().err  # it is present, just malformed


def test_mutating_verbs_require_the_pinned_harness(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    account = _account(home)

    def boom(ws: cli.Workspace) -> None:
        raise CliError("no pinned harness: run `python -m bench prepare harness` first")

    monkeypatch.setattr(cli, "_require_harness", boom)  # overrides the autouse stub
    ws = _wsdir(tmp_path)
    assert _init(ws) == 2  # the mutating verb is gated on the harness
    assert _records(account) == []  # nothing written, no journal created
    assert cli.main(["budget", "status", "--out", str(ws)]) == 0  # status is NOT gated


def test_stage_fixed_record_copies_the_authorisation_and_the_model_price() -> None:
    auth = {"r": 500, "price_date": "2026-11-30", "policy_sha256": "a" * 64, "cap": 10_000}
    header = {"campaign": "m5", "stage": "screening", "arms": ["baseline", "token-sparen"]}
    rec = budget_cli.stage_fixed_record(
        "b" * 32, "screening", header, "claude-sonnet-5-5-20261101", auth
    )
    assert rec["kind"] == "stage_fixed" and rec["stage"] == "screening"
    assert (rec["r"], rec["price_date"], rec["policy_sha256"]) == (500, "2026-11-30", "a" * 64)
    assert rec["plan"] is None and rec["plan_sha256"] is None
    assert rec["header"] is header
    # the price is keyed by the RESOLVED prefix (dated model id -> the prefix), not the full id
    assert set(rec["prices"]) == {"claude-sonnet-5-5"}
    assert rec["prices"]["claude-sonnet-5-5"]["input"] == 2.0


def test_stage_fixed_record_refuses_an_unpriced_model() -> None:
    from bench import streamjson

    auth = {"r": 1, "price_date": "2026-11-30", "policy_sha256": "a" * 64}
    with pytest.raises(streamjson.UnpricedModel):
        budget_cli.stage_fixed_record("b" * 32, "screening", {}, "no-such-model", auth)


# --- _fix_screening: writing stage_fixed at the first screening run (D5) -----------------------


def _authorise_screening(account: Path, bid: str, r: int = 100) -> None:
    Budget(account).write(
        lambda s: {
            "kind": "authorise",
            "budget_id": bid,
            "scope": "screening",
            "cap": 10_000,
            "r": r,
            "provider_limit": 1_000_000,
            "price_date": "2026-11-30",
            "price_sha256": budget_cli._price_sha256(),
            "policy_sha256": "a" * 64,
            "global_inference": True,
            "no_priority_tier": True,
        }
    )


def _write_preflight(ws: cli.Workspace, tasks: Any) -> None:
    ws.grading.mkdir(parents=True, exist_ok=True)
    cli._write_json(
        ws.grading / "preflight.json",
        {"results": {t: {"status": "ok", "reason": None} for t in tasks}},
    )


_HEADER = {"campaign": "m5", "stage": "screening", "model": "claude-sonnet-5-5"}


def test_fix_screening_writes_stage_fixed_and_is_idempotent(home: Path, tmp_path: Path) -> None:
    account, ws = _account(home), _ws(tmp_path)
    bid = _seed_ready(account, ws)
    _authorise_screening(account, bid)
    _write_preflight(ws, cli.SCREENING.tasks)
    cli._fix_screening(
        ws, dict(_HEADER), ("baseline", "token-sparen"), ["m5/screening/baseline/0/t"]
    )
    fixed = Budget(account).view().campaigns[bid].fixed
    assert "screening" in fixed
    fh = fixed["screening"]["header"]
    assert fh["arms"] == ["baseline", "token-sparen"]
    assert "keys_sha256" in fh and fh["pool"] and fh["results"]
    # the full ledger header: the two price-table defaults the Ledger adds are present (D5 396)
    assert "price_table_version" in fh and "price_table_id" in fh
    assert set(fixed["screening"]["prices"]) == {"claude-sonnet-5-5"}
    assert fixed["screening"]["plan"] is None
    # idempotent: a second call with different inputs does not raise or overwrite
    cli._fix_screening(ws, dict(_HEADER), ("baseline",), ["other"])
    again = Budget(account).view().campaigns[bid].fixed["screening"]
    assert again["header"]["arms"] == ["baseline", "token-sparen"]


def test_fix_screening_refuses_an_incomplete_preflight(home: Path, tmp_path: Path) -> None:
    account, ws = _account(home), _ws(tmp_path)
    bid = _seed_ready(account, ws)
    _authorise_screening(account, bid)
    _write_preflight(ws, list(cli.SCREENING.tasks)[:1])  # covers only part of the pool
    with pytest.raises(CliError, match="whole pool"):
        cli._fix_screening(ws, dict(_HEADER), ("baseline",), ["t"])
    assert "screening" not in Budget(account).view().campaigns[bid].fixed


def test_fix_screening_refuses_an_unauthorised_stage(home: Path, tmp_path: Path) -> None:
    account, ws = _account(home), _ws(tmp_path)
    _seed_ready(account, ws)  # no authorise
    _write_preflight(ws, cli.SCREENING.tasks)
    with pytest.raises(CliError, match="not authorised"):
        cli._fix_screening(ws, dict(_HEADER), ("baseline",), ["t"])


# --- _require_clean_smokes: a real run needs a clean smoke per arm (D9c 1061) -----------------

_RID = _sha("rehearsal-current")


def _seed_clean_smoke(
    account: Path, bid: str, arm: str, *, rid: str = _RID, clean: bool = True
) -> None:
    b = Budget(account)
    if "smoke-screening" not in b.view().campaigns[bid].authorised:
        b.write(
            lambda s: {
                "kind": "authorise",
                "budget_id": bid,
                "scope": "smoke-screening",
                "cap": 10_000,
                "r": 100,
                "provider_limit": 1_000_000,
                "price_date": "2026-11-30",
                "price_sha256": budget_cli._price_sha256(),
                "policy_sha256": "a" * 64,
                "global_inference": True,
                "no_priority_tier": True,
            }
        )
    run_id = new_id()
    key_id = f"m5/smoke-screening/{arm}/0/django__django-9296"
    b.write(
        lambda s: {
            "kind": "run_open",
            "budget_id": bid,
            "run_id": run_id,
            "scope": "smoke-screening",
            "key_id": key_id,
            "attempt": 1,
            "run_dir": f"smoke/{arm}/{run_id[-6:]}",
            "r": 100,
            "m": 50,
            "rehearsal_id": rid,
            "fingerprint": "f" * 16,
        }
    )
    b.write(lambda s: {"kind": "run_close", "budget_id": bid, "run_id": run_id})
    b.write(
        lambda s: {
            "kind": "smoke_result",
            "budget_id": bid,
            "run_id": run_id,
            "clean": clean,
            "reasons": [] if clean else ["unclean"],
            "rehearsal_id": rid,
        }
    )


def test_require_clean_smokes_passes_when_every_arm_has_a_clean_smoke(
    home: Path, tmp_path: Path
) -> None:
    account, ws = _account(home), _ws(tmp_path)
    bid = _seed_ready(account, ws)
    _seed_clean_smoke(account, bid, "baseline")
    _seed_clean_smoke(account, bid, "token-sparen")
    cli._require_clean_smokes(
        ws, "screening", ("baseline", "token-sparen"), lambda _a: _RID
    )  # no raise


def test_require_clean_smokes_refuses_a_missing_arm(home: Path, tmp_path: Path) -> None:
    account, ws = _account(home), _ws(tmp_path)
    bid = _seed_ready(account, ws)
    _seed_clean_smoke(account, bid, "baseline")  # token-sparen has none
    with pytest.raises(CliError, match="token-sparen"):
        cli._require_clean_smokes(ws, "screening", ("baseline", "token-sparen"), lambda _a: _RID)


def test_require_clean_smokes_refuses_a_stale_rehearsal_id_or_unclean(
    home: Path, tmp_path: Path
) -> None:
    account, ws = _account(home), _ws(tmp_path)
    bid = _seed_ready(account, ws)
    _seed_clean_smoke(account, bid, "baseline", rid=_sha("old"))  # clean but a stale rehearsal id
    _seed_clean_smoke(account, bid, "token-sparen", clean=False)  # current id but unclean
    with pytest.raises(CliError, match="baseline, token-sparen"):
        cli._require_clean_smokes(ws, "screening", ("baseline", "token-sparen"), lambda _a: _RID)


# --- _refuse_preflight_if_fixed: preflight refused once screening is fixed (D5 410-411) --------


def test_refuse_preflight_if_fixed_allows_before_fixing_and_without_a_budget(
    home: Path, tmp_path: Path
) -> None:
    account, ws = _account(home), _ws(tmp_path)
    cli._refuse_preflight_if_fixed(ws)  # no budget journal yet -> allowed, no raise
    bid = _seed_ready(account, ws)
    _authorise_screening(account, bid)
    cli._refuse_preflight_if_fixed(ws)  # authorised but not fixed -> allowed


def test_refuse_preflight_if_fixed_refuses_once_screening_is_fixed(
    home: Path, tmp_path: Path
) -> None:
    account, ws = _account(home), _ws(tmp_path)
    bid = _seed_ready(account, ws)
    _authorise_screening(account, bid)
    _write_preflight(ws, cli.SCREENING.tasks)
    cli._fix_screening(ws, dict(_HEADER), ("baseline",), ["m5/screening/baseline/0/t"])
    with pytest.raises(CliError, match="screening is fixed"):
        cli._refuse_preflight_if_fixed(ws)


# --- budget reconcile verb (D9d) --------------------------------------------------------------


def _seed_closed_run(account: Path, bid: str, known_micro: int) -> str:
    """A ready campaign with one closed smoke-screening run carrying a `known_micro` charge."""
    b = Budget(account)
    if "smoke-screening" not in b.view().campaigns[bid].authorised:
        b.write(
            lambda s: {
                "kind": "authorise",
                "budget_id": bid,
                "scope": "smoke-screening",
                "cap": 10**7,
                "r": 100,
                "provider_limit": 10**9,
                "price_date": "2026-11-30",
                "price_sha256": budget_cli._price_sha256(),
                "policy_sha256": "a" * 64,
                "global_inference": True,
                "no_priority_tier": True,
            }
        )
    run_id, req = new_id(), new_id()
    b.write(
        lambda s: {
            "kind": "run_open",
            "budget_id": bid,
            "run_id": run_id,
            "scope": "smoke-screening",
            "key_id": "m5/smoke-screening/baseline/0/t",
            "attempt": 1,
            "run_dir": f"r/{run_id[-6:]}",
            "r": 100,
            "m": 10**6,
            "rehearsal_id": _sha("r"),
            "fingerprint": "f" * 16,
        }
    )
    b.write(
        lambda s: {
            "kind": "reserve",
            "budget_id": bid,
            "run_id": run_id,
            "request_id": req,
            "model": "claude-sonnet-5-5",
            "amount": known_micro,
        }
    )
    b.write(
        lambda s: {
            "kind": "settle",
            "budget_id": bid,
            "run_id": run_id,
            "request_id": req,
            "amount": known_micro,
            "cost": "known",
            "reason": "ok",
            "usage": {"input_tokens": 1},
        }
    )
    b.write(lambda s: {"kind": "run_close", "budget_id": bid, "run_id": run_id})
    return run_id


def test_budget_reconcile_records_a_passing_checkpoint(home: Path, tmp_path: Path) -> None:
    account, ws = _account(home), _ws(tmp_path)
    bid = _seed_ready(account, ws)
    _seed_closed_run(account, bid, 5000)  # $0.005 known
    out = ["--campaign", "m5", "--out", str(ws.root)]
    rc = cli.main(
        ["budget", "reconcile", "--checkpoint", "smokes-screening", "--console-usd", "0.005", *out]
    )
    assert rc == 0
    recs = Budget(account).view().reconciles
    assert recs[-1]["checkpoint"] == "smokes-screening" and recs[-1]["passed"]


def test_budget_reconcile_failed_then_corrected(home: Path, tmp_path: Path) -> None:
    account, ws = _account(home), _ws(tmp_path)
    bid = _seed_ready(account, ws)
    _seed_closed_run(account, bid, 5000)
    out = ["--campaign", "m5", "--out", str(ws.root)]
    base = ["budget", "reconcile", "--checkpoint", "smokes-screening"]
    assert cli.main([*base, "--console-usd", "1.00", *out]) == 0  # wildly off -> FAILED (recorded)
    assert Budget(account).view().campaigns[bid].failed_reconcile is not None
    assert (
        cli.main([*base, "--console-usd", "0.005", *out]) == 2
    )  # a bare repeat needs a correction
    assert cli.main([*base, "--console-usd", "0.005", "--correction", "re-read", *out]) == 0
    assert Budget(account).view().campaigns[bid].failed_reconcile is None
