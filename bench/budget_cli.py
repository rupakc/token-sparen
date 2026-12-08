"""The owner ``budget`` CLI verbs: ``init``, ``authorise``, ``status``, ``end-campaign`` and
``clear-stop`` (plan ``2026-12-02-e4-budget-cli.md``; spec ``2026-11-30-e4-credential-proxy.md``,
D5).

Each verb opens the host-global journal under the real account state directory
(``<home>/.token-sparen-bench/budget/journal.jsonl``) and drives `bench.budget.Budget`, which owns
the journal lock. The CLI adds only what the engine cannot see: the identity refusal, the
``new``/``ready``/``broken`` state machine, the price-date window, the price-table and policy
hashes, the ``W/budget.json`` and ``workspace.json`` binding, and the account lock for
``end-campaign``. Every journal checked inside a `Budget.write` ``build`` closure is atomic with
the write; `build` returning ``None`` writes nothing.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import hashlib
import json
import os
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal

from bench import budget as bd
from bench import cli, streamjson
from bench import proxy_policy as pp
from bench.budget import AccountBusy, Budget, State, account_lock, new_id
from bench.budget_log import (
    JournalError,
    JournalFailed,
    JournalInvalid,
    JournalLost,
    JournalMissing,
)
from bench.credentials import CliError, require_real_state

ACCOUNT_ENV = bd.ACCOUNT_ENV
ACCOUNT_DIRNAME = bd.ACCOUNT_DIRNAME
PRICE_WINDOW_DAYS = 7  # the price date is today or at most 7 days before (spec l.385)
SCOPES = ("smoke-screening", "screening", "smoke-confirmation", "confirmation")

BudgetState = Literal["new", "ready", "broken"]


# --- identity and paths -------------------------------------------------------------------------


def _policy_path() -> Path:
    """The committed proxy policy file (the seam tests point at a stage-bearing policy)."""
    return cli.REPO / "bench" / "data" / "proxy_policy.toml"


# --- hashes -------------------------------------------------------------------------------------


def _price_sha256() -> str:
    """A canonical sha256 of the committed price table (spec: the authorisation holds the sha256
    of the table, so a changed table refuses later runs until re-authorisation)."""
    doc = {
        "id": streamjson.PRICE_TABLE_ID,
        "models": {m: dataclasses.asdict(p) for m, p in streamjson.PRICE_TABLE.items()},
    }
    text = json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def stage_fixed_record(
    budget_id: str, stage: str, header: dict[str, Any], model: str, authorised: dict[str, Any]
) -> dict[str, Any]:
    """The screening ``stage_fixed`` record (D5 396-402): the full header, ``r``/``price_date``/
    ``policy_sha256`` copied from the stage's latest authorisation, and a copy of the price-table
    entry of the stage's model, keyed by the resolved prefix. ``plan``/``plan_sha256`` are None for
    screening (the confirmation writer, deferred, fills them at plan time). Raises
    ``streamjson.UnpricedModel`` if the model has no list price."""
    price = streamjson.price_for(model)  # raises UnpricedModel if unknown
    prefix = max(k for k in streamjson.PRICE_TABLE if model.startswith(k))  # the resolved prefix
    return {
        "kind": "stage_fixed",
        "budget_id": budget_id,
        "stage": stage,
        "header": header,
        "r": authorised["r"],
        "price_date": authorised["price_date"],
        "policy_sha256": authorised["policy_sha256"],
        "prices": {prefix: dataclasses.asdict(price)},
        "plan": None,
        "plan_sha256": None,
    }


def _policy_sha256(stage: str) -> str:
    """The resolved policy hash of ``stage``; refuses (spec l.383) a stage with no section in the
    policy, since `load_policy` resolves exactly one stage and raises when it is absent."""
    try:
        return pp.load_policy(_policy_path(), stage).sha256
    except pp.PolicyError as exc:
        if "no such stage" in str(exc):  # the section is absent (spec l.383)
            raise CliError(
                f"the scope's stage {stage!r} is not in the policy yet; authorise it only once "
                "its stage section is added"
            ) from exc
        raise CliError(f"the policy for stage {stage!r} is invalid: {exc}") from exc


# --- state detection ----------------------------------------------------------------------------


def _read_budget_json(ws: cli.Workspace) -> dict[str, Any] | None:
    path = ws.root / "budget.json"
    if not path.is_file():
        return None
    return cli._read_json(path, "budget binding")


def _campaign_for_workspace(state: State, ws: cli.Workspace) -> bd.Campaign | None:
    ws_sha = hashlib.sha256(os.path.realpath(ws.root).encode("utf-8")).hexdigest()
    for campaign in state.campaigns.values():
        if campaign.workspace_sha256 == ws_sha:
            return campaign
    return None


def _budget_state(ws: cli.Workspace, account: Path) -> BudgetState:
    """``new``/``ready``/``broken`` for this workspace (spec l.470-476). Reads ``W/budget.json``
    from the filesystem and the journal via `Budget.view`."""
    binding = _read_budget_json(ws)
    try:
        state = Budget(account).view()
    except JournalMissing:  # no budget/ at all
        return "new" if binding is None else "broken"
    except (JournalLost, JournalInvalid):  # a lost or malformed journal
        return "broken"
    except JournalError as exc:  # JournalBusy / JournalFailed: a real error, not a state
        raise CliError(f"the budget journal could not be read ({exc})") from exc
    campaign = _campaign_for_workspace(state, ws)
    if binding is None:
        # a valid journal with no init for this workspace is new; an init record without a
        # budget.json is an interrupted init (broken until init is repeated)
        return "new" if campaign is None else "broken"
    if campaign is None:
        return "broken"
    agree = (
        binding.get("host_id") == state.host_id
        and binding.get("budget_id") == campaign.budget_id
        and binding.get("campaign") == campaign.campaign
    )
    return "ready" if agree else "broken"


def _budget_id(state: State, campaign: str) -> str:
    """The random budget id of ``campaign`` in the host journal (`CliError` if absent)."""
    for c in state.campaigns.values():
        if c.campaign == campaign:
            return c.budget_id
    raise CliError(f"no campaign {campaign!r} in the budget journal")


def _bound_budget_id(state: State, ws: cli.Workspace, campaign: str) -> str:
    """The budget id of ``campaign``, refusing unless the ``--out`` workspace is the one bound to
    it (spec l.496: one campaign per workspace). Guards a control verb aimed at a campaign whose
    own workspace is not this one."""
    bid = _budget_id(state, campaign)
    bound = _campaign_for_workspace(state, ws)
    if bound is None or bound.budget_id != bid:
        raise CliError(f"this workspace (--out) is not bound to campaign {campaign!r}")
    return bid


# --- amounts ------------------------------------------------------------------------------------


def _micro_usd(arg: str, what: str) -> int:
    """``arg`` USD as integer micro-USD, rounded up (never via a binary float)."""
    try:
        value = Decimal(arg)
    except InvalidOperation:
        raise CliError(f"{what} must be a decimal amount of USD, got {arg!r}") from None
    if not value.is_finite():  # Decimal("nan")/("inf") construct but are not amounts
        raise CliError(f"{what} must be a finite amount of USD, got {arg!r}")
    if value <= 0:
        raise CliError(f"{what} must be above 0")
    return int((value * 1_000_000).to_integral_value(rounding=ROUND_CEILING))


# --- dispatch -----------------------------------------------------------------------------------


def add_parser(sub: Any, common: argparse.ArgumentParser) -> None:
    """Add the ``budget`` command group and its sub-verbs to ``sub`` (spec D5)."""
    p = sub.add_parser("budget", help="owner budget commands (create, authorise, control)")
    verbs = p.add_subparsers(dest="verb", required=True)

    init = verbs.add_parser("init", parents=[common], help="create or repair a campaign")
    init.add_argument("--campaign", required=True)
    init.set_defaults(fn=cmd_budget)

    auth = verbs.add_parser("authorise", parents=[common], help="authorise a scope's cap")
    auth.add_argument("--campaign", required=True)
    auth.add_argument("--scope", choices=SCOPES, required=True)
    auth.add_argument("--usd", required=True, help="the scope cap in USD")
    auth.add_argument("--run-cap-usd", required=True, help="R, the per-run cap in USD")
    auth.add_argument("--price-confirmed-on", required=True, help="YYYY-MM-DD live-pricing check")
    auth.add_argument("--provider-limit-usd", required=True, help="L, the provider backstop in USD")
    auth.add_argument("--attest-global-inference", action="store_true")
    auth.add_argument("--attest-no-priority-tier", action="store_true")
    auth.set_defaults(fn=cmd_budget)

    status = verbs.add_parser("status", parents=[common], help="caps, spend and stops (no secrets)")
    status.set_defaults(fn=cmd_budget)

    end = verbs.add_parser("end-campaign", parents=[common], help="end a campaign for good")
    end.add_argument("--campaign", required=True)
    end.add_argument("--reason", required=True)
    end.set_defaults(fn=cmd_budget)

    clear = verbs.add_parser("clear-stop", parents=[common], help="clear one stop")
    clear.add_argument("--campaign", required=True)
    clear.add_argument("--stop", required=True)
    clear.add_argument("--reason", required=True)
    clear.set_defaults(fn=cmd_budget)

    rec = verbs.add_parser("reconcile", parents=[common], help="record the Console total (D9)")
    rec.add_argument("--campaign", required=True)
    rec.add_argument("--checkpoint", required=True, choices=sorted(bd.CHECKPOINTS))
    rec.add_argument("--console-usd", required=True, help="the Console total in USD since creation")
    rec.add_argument("--correction", help="correct this checkpoint's one failed record")
    rec.set_defaults(fn=cmd_budget)


def cmd_budget_reconcile(args: argparse.Namespace) -> int:
    account = require_real_state(os.environ)
    ws = cli.open_workspace(args)
    cli._require_harness(ws)  # the pinned harness clone, like the other real commands (spec l.369)
    if _budget_state(ws, account) != "ready":
        raise CliError("budget reconcile needs a ready campaign with no open run")
    console = _micro_usd(args.console_usd, "--console-usd")
    correction = args.correction

    def build(state: State) -> dict[str, Any]:
        bid = _bound_budget_id(state, ws, args.campaign)
        runs = [r for r in state.runs.values() if r.budget_id == bid]
        known, estimated = sum(r.known for r in runs), sum(r.estimated for r in runs)
        closed = state.closed.get(bid, [])
        if not closed:
            raise CliError("no closed run to reconcile yet")
        return {
            "kind": "reconcile",
            "budget_id": bid,
            "reconcile_id": new_id(),
            "checkpoint": args.checkpoint,
            "console": console,
            "last_run": closed[-1],
            "passed": bd.reconcile_passes(known, estimated, console),
            "correction": correction,
            "corrects": state.campaigns[bid].failed_reconcile if correction is not None else None,
        }

    try:
        rec = Budget(account).write(build)
    except JournalError as exc:
        raise CliError(f"budget reconcile refused: {exc}") from exc
    assert rec is not None
    if rec["passed"]:
        print(f"budget reconcile: {args.checkpoint} passed")
        return 0
    print(f"budget reconcile: {args.checkpoint} FAILED — correct it once with --correction, or a")
    print("                  failed correction ends the campaign (D5)")
    return 0


def cmd_budget(args: argparse.Namespace) -> int:
    handlers = {
        "init": cmd_budget_init,
        "authorise": cmd_budget_authorise,
        "status": cmd_budget_status,
        "end-campaign": cmd_budget_end_campaign,
        "clear-stop": cmd_budget_clear_stop,
        "reconcile": cmd_budget_reconcile,
    }
    return handlers[args.verb](args)


def _open_journal(account: Path) -> Budget:
    """The journal `Budget`, creating a fresh one only when there is no ``budget/`` at all; a lost
    or malformed journal is refused (spec: nothing recreates it)."""
    b = Budget(account)
    try:
        b.view()
    except JournalMissing:
        return Budget.create(account)
    except (JournalLost, JournalInvalid) as exc:
        raise CliError(
            f"the budget state is broken; a real command never recreates it ({exc})"
        ) from exc
    return b


def cmd_budget_init(args: argparse.Namespace) -> int:
    account = require_real_state(os.environ)
    ws = cli.open_workspace(args)
    cli._require_harness(ws)  # the pinned harness clone, like the other real commands (spec l.369)
    campaign = args.campaign
    ws.bind_campaign(campaign)  # id format + refuse a different already-bound campaign
    workspace = os.path.realpath(ws.root)
    ws_sha = hashlib.sha256(workspace.encode("utf-8")).hexdigest()

    def build(state: State) -> dict[str, Any] | None:
        if _campaign_for_workspace(state, ws) is not None:
            return None  # the pair already has an init: a no-op (bind caught a different one)
        return {
            "kind": "init",
            "budget_id": new_id(),
            "campaign": campaign,
            "workspace": workspace,
            "workspace_sha256": ws_sha,
        }

    b = _open_journal(account)
    try:
        wrote = b.write(build)
        state = b.view()
    except JournalFailed as exc:  # the record WAS appended; apply could not follow (spec l.511)
        raise CliError(
            f"budget init: the result is unknown; run `budget status` to see it ({exc})"
        ) from exc
    except JournalError as exc:
        raise CliError(f"budget init refused: {exc}") from exc
    campaign_rec = _campaign_for_workspace(state, ws)
    assert campaign_rec is not None
    # the binding comes from the matched journal record, never the raw argument (a re-run must
    # not restore a wrong binding)
    binding = {
        "host_id": state.host_id,
        "budget_id": campaign_rec.budget_id,
        "campaign": campaign_rec.campaign,
    }
    path = ws.root / "budget.json"
    existing = _read_budget_json(ws)
    if wrote is not None:  # a fresh init always writes the binding
        cli._write_json(path, binding)
    elif existing is None:
        # a missing binding is restored only before the first authorise (spec l.468); once the
        # campaign is authorised the no-op leaves it for `budget recover`
        if not campaign_rec.authorised:
            cli._write_json(path, binding)
    elif existing != binding:  # present but disagreeing is broken, not an interrupted init
        raise CliError(
            "this workspace's budget.json disagrees with the journal; run `budget recover`"
        )
    final = _budget_state(ws, account)
    if final == "ready":
        bid = campaign_rec.budget_id[:12]
        print(f"budget init: campaign {campaign_rec.campaign} is ready ({bid})")
    else:  # a no-op that leaves the state incomplete (e.g. a binding lost after authorise)
        print(
            f"budget init: campaign {campaign_rec.campaign} exists but its binding is incomplete "
            f"({final}); run `budget recover`"
        )
    return 0


def _check_price_date(date_str: str) -> None:
    """The live-pricing date must be a valid ISO date, today or at most ``PRICE_WINDOW_DAYS``
    before, never in the future (spec l.385)."""
    try:
        day = dt.date.fromisoformat(date_str)
    except ValueError:
        raise CliError("--price-confirmed-on must be an ISO date (YYYY-MM-DD)") from None
    today = dt.date.today()
    if day > today:
        raise CliError("--price-confirmed-on cannot be in the future")
    if (today - day).days > PRICE_WINDOW_DAYS:
        raise CliError(
            f"--price-confirmed-on must be today or at most {PRICE_WINDOW_DAYS} days before"
        )


def cmd_budget_authorise(args: argparse.Namespace) -> int:
    account = require_real_state(os.environ)
    ws = cli.open_workspace(args)
    cli._require_harness(ws)  # the pinned harness clone, like the other real commands (spec l.369)
    campaign, scope = args.campaign, args.scope
    if not (args.attest_global_inference and args.attest_no_priority_tier):
        raise CliError("--attest-global-inference and --attest-no-priority-tier are both required")
    _check_price_date(args.price_confirmed_on)
    stage = scope.removeprefix("smoke-")
    policy_sha = _policy_sha256(stage)  # also refuses a stage with no section in the policy
    price_sha = _price_sha256()
    cap = _micro_usd(args.usd, "--usd")
    r = _micro_usd(args.run_cap_usd, "--run-cap-usd")
    provider_limit = _micro_usd(args.provider_limit_usd, "--provider-limit-usd")
    state_kind = _budget_state(ws, account)
    if state_kind != "ready":
        raise CliError(f"budget authorise needs a ready campaign; this workspace is {state_kind}")

    def build(state: State) -> dict[str, Any]:
        return {
            "kind": "authorise",
            "budget_id": _bound_budget_id(state, ws, campaign),
            "scope": scope,
            "cap": cap,
            "r": r,
            "provider_limit": provider_limit,
            "price_date": args.price_confirmed_on,
            "price_sha256": price_sha,
            "policy_sha256": policy_sha,
            "global_inference": True,
            "no_priority_tier": True,
        }

    try:
        Budget(account).write(build)
    except JournalFailed as exc:
        raise CliError(
            f"budget authorise: the result is unknown; run `budget status` to see it ({exc})"
        ) from exc
    except JournalError as exc:
        raise CliError(f"budget authorise refused: {exc}") from exc
    print(f"budget authorise: {scope} cap {args.usd} USD (R {args.run_cap_usd} USD)")
    return 0


def _usd(micro: int) -> str:
    return f"${Decimal(micro) / 1_000_000:.6f}"


def _status_lines(state: State) -> list[str]:
    """One block per campaign: scopes (cap/spent/R), uncleared stops, whether a run is open and
    the ended flag. Never the host salt or any key (no secrets)."""
    lines = [f"budget host {state.host_id[:12]}: {len(state.campaigns)} campaign(s)"]
    open_bid = state.runs[state.open_run].budget_id if state.open_run is not None else None
    for campaign in state.campaigns.values():
        flag = "ended" if campaign.ended else "active"
        running = ", a run is open" if campaign.budget_id == open_bid else ""
        lines.append(f"campaign {campaign.campaign} ({flag}{running})")
        for scope, auth in sorted(campaign.authorised.items()):
            spent = campaign.spent.get(scope, 0)
            lines.append(
                f"  {scope}: cap {_usd(int(auth['cap']))} spent {_usd(spent)} "
                f"R {_usd(int(auth['r']))}"
            )
        for stop_id, reason in sorted(campaign.uncleared.items()):
            retired = ", key retired" if reason in bd.RETIRING else ""
            lines.append(f"  uncleared stop {stop_id[:12]} ({reason}{retired})")
    return lines


def cmd_budget_status(args: argparse.Namespace) -> int:
    account = require_real_state(os.environ)
    ws = cli.open_workspace(args)  # located only for the broken-state warning (spec l.480)
    try:
        state = Budget(account).view()
    except JournalMissing:
        print("budget status: no budget state on this host yet (`budget init` creates it)")
        return 0
    except (JournalLost, JournalInvalid) as exc:
        print(f"budget status: warning, the budget journal cannot be read ({exc})")
        return 0
    except JournalError as exc:  # JournalBusy / JournalFailed: a real error, no traceback
        raise CliError(f"the budget journal could not be read ({exc})") from exc
    if _budget_state(ws, account) == "broken":
        print("budget status: warning, this workspace's budget state is broken")
    for line in _status_lines(state):
        print(line)
    return 0


def cmd_budget_end_campaign(args: argparse.Namespace) -> int:
    account = require_real_state(os.environ)
    ws = cli.open_workspace(args)
    cli._require_harness(ws)  # the pinned harness clone, like the other real commands (spec l.369)
    campaign, reason = args.campaign, args.reason

    def build(state: State) -> dict[str, Any]:
        return {
            "kind": "campaign_end",
            "budget_id": _bound_budget_id(state, ws, campaign),
            "text": reason,
        }

    try:
        with account_lock(account):  # the account lock first (spec D1 l.171), then the journal
            if _budget_state(ws, account) != "ready":
                raise CliError("budget end-campaign needs a ready campaign with no open run")
            Budget(account).write(build)
    except AccountBusy as exc:  # a RuntimeError, not a JournalError: map it explicitly
        raise CliError(f"a scheduler holds the bench account lock; stop it first ({exc})") from exc
    except JournalError as exc:
        raise CliError(f"budget end-campaign refused: {exc}") from exc
    print(f"budget end-campaign: {campaign} is ended for good ({reason})")
    return 0


def cmd_budget_clear_stop(args: argparse.Namespace) -> int:
    account = require_real_state(os.environ)
    ws = cli.open_workspace(args)  # no account lock (spec l.171-173 names only end-campaign et al.)
    cli._require_harness(ws)  # the pinned harness clone, like the other real commands (spec l.369)
    campaign, stop_id, reason = args.campaign, args.stop, args.reason
    if _budget_state(ws, account) != "ready":
        raise CliError("budget clear-stop needs a ready campaign with no open run")

    def build(state: State) -> dict[str, Any]:
        return {
            "kind": "clear_stop",
            "budget_id": _bound_budget_id(state, ws, campaign),
            "stop_id": stop_id,
            "text": reason,
        }

    try:
        Budget(account).write(build)
    except JournalError as exc:
        raise CliError(f"budget clear-stop refused: {exc}") from exc
    print(f"budget clear-stop: cleared stop {stop_id[:12]} ({reason})")
    return 0
