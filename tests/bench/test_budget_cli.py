"""The owner ``budget`` CLI verbs (plan 2026-12-02-e4-budget-cli.md; spec D5)."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from bench import budget as bd
from bench import budget_cli, cli
from bench.budget import Budget, new_id
from bench.credentials import CliError

ACCOUNT_ENV = bd.ACCOUNT_ENV


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A temporary home that both ``_pwd_home`` and ``$HOME`` agree on (so the real
    ``~/.token-sparen-bench`` is never touched), with the state override unset."""
    h = tmp_path / "home"
    h.mkdir(mode=0o700)
    monkeypatch.setattr(budget_cli, "_pwd_home", lambda: h)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.delenv(ACCOUNT_ENV, raising=False)
    yield h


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
    assert budget_cli._require_real_state({"HOME": str(home)}) == account
    assert budget_cli._require_real_state({}) == account  # HOME unset is allowed
    with pytest.raises(CliError):
        budget_cli._require_real_state({ACCOUNT_ENV: str(home), "HOME": str(home)})
    with pytest.raises(CliError):
        budget_cli._require_real_state({"HOME": str(home / "elsewhere")})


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
