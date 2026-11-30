"""The fixed plan of the API-key pilot and the checks of its pinned inputs (D1).

The constants below have no override on the command line or in the environment. `observe`
measures everything `plan.json` pins; ``init`` stores it and `require_unchanged` measures it
again before every commitment.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bench import pilot_state as ps
from bench.backends import DockerBackend
from bench.credentials import CliError
from bench.freeze import FrozenPlugin, FrozenPluginChanged, verify
from bench.isolation import IsolationError, check_workspace
from bench.tasks import DATASET_FILE, PoolError, Task, load_dataset_rows, load_pool

REPO = Path(__file__).resolve().parent.parent

# drawn with random.Random(20261130), 2 per repository of the Mini pool, before any run
TASKS = (
    "django__django-11885",
    "sphinx-doc__sphinx-10435",
    "django__django-9296",
    "sphinx-doc__sphinx-9698",
)
ARMS = ("baseline", "token-sparen")
SEQUENCE = tuple((task, arm) for task in TASKS for arm in ARMS)
SMOKE_ATTEMPTS = 2
MODEL = "claude-sonnet-5-5"
EFFORT = "high"
MAX_TURNS = 80
TIMEOUT_S = 3600
CLI_BUDGET_USD = 2.00
COMMITTED_USD = 6.00
SEED = 0
CAMPAIGN = "pilot-20261130"
STAGE = "pilot"

TREES = ("toolchain", *(f"templates/{arm}" for arm in ARMS))
_SHA = re.compile(r"[0-9a-f]{40}")
_IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")


def constants() -> dict[str, Any]:
    return {
        "tasks": list(TASKS),
        "arms": list(ARMS),
        "model": MODEL,
        "effort": EFFORT,
        "max_turns": MAX_TURNS,
        "timeout_s": TIMEOUT_S,
        "cli_budget_usd": CLI_BUDGET_USD,
        "committed_usd": COMMITTED_USD,
        "seed": SEED,
        "campaign": CAMPAIGN,
        "stage": STAGE,
    }


def tasks() -> list[Task]:
    pool = {t.instance_id: t for t in load_pool()}
    return [pool[instance_id] for instance_id in TASKS]


# --------------------------------------------------------------------------- git


def _git(*args: str, isolated: bool = True) -> subprocess.CompletedProcess[str]:
    """git in the checkout, never redirected by ``GIT_*`` variables; ``isolated`` (everything
    but the fetch, which may need the user's credentials) also ignores user configuration."""
    if isolated:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env |= {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    else:
        drop = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY")
        env = {k: v for k, v in os.environ.items() if k not in drop}
        env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(  # noqa: S603
        ["git", "--no-optional-locks", "-C", str(REPO), *args],  # noqa: S607
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def require_checkout(commit: str) -> None:
    if not _SHA.fullmatch(commit):
        raise CliError("the commit must be a full 40-hex id")
    head = _git("rev-parse", "--verify", "HEAD")
    if head.returncode != 0 or head.stdout.strip() != commit:
        raise CliError(f"the checkout is not at {commit[:12]}")
    args = ("status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none")
    dirty = _git(*args)
    if dirty.returncode != 0 or dirty.stdout.strip():
        raise CliError("the checkout is not clean")


def require_published(commit: str) -> None:
    """``commit`` is in ``origin/main`` as of a fetch made now."""
    refspec = "+refs/heads/main:refs/remotes/origin/main"  # whatever the clone is set up to fetch
    if _git("fetch", "origin", refspec, isolated=False).returncode != 0:
        raise CliError("git fetch origin main failed")
    main = "refs/remotes/origin/main"
    if _git("merge-base", "--is-ancestor", commit, main).returncode != 0:
        raise CliError(f"{commit[:12]} is not in origin/main")


# --------------------------------------------------------------------------- hashes


def _file_hash(path: Path) -> bytes:
    digest = hashlib.sha256()
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as fh:
        while chunk := fh.read(1 << 20):
            digest.update(chunk)
    return digest.digest()


def tree_hash(root: Path) -> str:
    """sha256 over the names, modes, contents and link targets of a real directory tree."""
    digest = hashlib.sha256()

    def add(*parts: bytes) -> None:
        for part in parts:  # length-prefixed, so no two trees share an encoding
            digest.update(len(part).to_bytes(8, "big") + part)

    def visit(path: Path, name: bytes) -> None:
        st = path.lstat()
        mode = stat.S_IMODE(st.st_mode).to_bytes(2, "big")
        if stat.S_ISDIR(st.st_mode):
            children = sorted(os.listdir(os.fsencode(path)))
            add(b"dir", name, mode, len(children).to_bytes(8, "big"))
            for child in children:
                visit(path / os.fsdecode(child), child)
        elif stat.S_ISREG(st.st_mode):
            add(b"file", name, mode, _file_hash(path))
        elif stat.S_ISLNK(st.st_mode):
            add(b"link", name, mode, os.readlink(os.fsencode(path)))
        else:
            raise CliError(f"special file in the {root.name} tree: {path.name!r}")

    try:
        if not stat.S_ISDIR(root.lstat().st_mode):
            raise CliError(f"{root.name} must be a real directory")
        visit(root, b"")
    except OSError as exc:
        raise CliError(f"{root.name} is missing or unreadable: {type(exc).__name__}") from exc
    return digest.hexdigest()


def _claude_code_version(workspace: Path) -> str:
    try:
        pins = json.loads((workspace / "toolchain" / "pins.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CliError("toolchain/pins.json is missing or invalid") from exc
    version = pins.get("claude_code") if isinstance(pins, dict) else None
    if not isinstance(version, str) or not version:
        raise CliError("toolchain/pins.json lacks the pinned claude_code version")
    return version


def _image_id(backend: DockerBackend, image: str) -> str:
    try:
        proc = backend._docker("image", "inspect", "--format", "{{.Id}}", image)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CliError(f"docker image inspect failed: {type(exc).__name__}") from exc
    image_id = proc.stdout.strip()
    if proc.returncode != 0 or not _IMAGE_ID.fullmatch(image_id):
        raise CliError(f"image not present: {image}")
    return image_id


def problem_statements(workspace: Path) -> dict[str, str]:
    try:
        rows = load_dataset_rows(workspace)
    except (PoolError, ValueError, KeyError) as exc:
        raise CliError(f"dataset refused: {type(exc).__name__}: {exc}") from exc
    out: dict[str, str] = {}
    for task in TASKS:
        text = rows.get(task, {}).get("problem_statement")
        if not isinstance(text, str) or not text.strip():
            raise CliError(f"{task}: the problem statement is empty or missing")
        out[task] = text
    return out


# --------------------------------------------------------------------------- plan.json


def require_mountable(*paths: Path) -> None:
    """``docker -v`` cannot mount a path with a colon; the backend would refuse it only after
    the commitment."""
    if any(":" in str(path) for path in paths):
        raise CliError("a path with ':' cannot be mounted: move the workspace, checkout or home")


def require_workspace(path: Path) -> Path:
    if not path.is_dir():  # `check_workspace` would create it
        raise CliError("the workspace does not exist")
    try:
        return check_workspace(path)
    except IsolationError as exc:
        raise CliError(f"workspace refused: {exc}") from exc


def observe(workspace: Path, backend: DockerBackend) -> dict[str, Any]:
    """Everything `plan.json` pins except the commit, the plugin and the workspace path, as
    it is now (JSON types only)."""
    try:
        dataset = _file_hash(workspace / DATASET_FILE).hex()
    except OSError as exc:
        raise CliError("dataset.jsonl is missing, unreadable or a link") from exc
    return {
        "constants": constants(),
        "claude_code": _claude_code_version(workspace),
        "trees": {name: tree_hash(workspace / name) for name in TREES},
        "dataset_sha256": dataset,
        "images": {task.image: _image_id(backend, task.image) for task in tasks()},
    }


@dataclass(frozen=True)
class Plan:
    workspace: Path
    commit: str
    claude_code: str
    frozen: FrozenPlugin
    pinned: Mapping[str, Any]  # what `observe` must return again
    sha256: str  # of the bytes of plan.json


_PLAN_STRINGS = ("workspace", "commit", "plugin_hash", "claude_code")
_OBSERVED = ("constants", "claude_code", "trees", "dataset_sha256", "images")


def plan_digest(state: Path) -> str:
    return hashlib.sha256(ps.read_bytes(state / ps.PLAN)).hexdigest()


def load_plan(state: Path) -> Plan:
    data = ps.read_bytes(state / ps.PLAN)
    doc = ps.parse(data, ps.PLAN)
    keys = {"version", *_PLAN_STRINGS, *_OBSERVED}
    strings = all(isinstance(doc.get(k), str) and doc[k] for k in _PLAN_STRINGS)
    if set(doc) != keys or not strings or doc["version"] != 1:
        raise CliError("pilot state: plan.json is invalid")
    commit = doc["commit"]
    return Plan(
        workspace=Path(doc["workspace"]),
        commit=commit,
        claude_code=doc["claude_code"],
        frozen=FrozenPlugin(state / "plugin", commit, commit, doc["plugin_hash"]),
        pinned={key: doc[key] for key in _OBSERVED},
        sha256=hashlib.sha256(data).hexdigest(),
    )


def plan_doc(workspace: Path, frozen: FrozenPlugin, observed: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "version": 1,
        "workspace": str(workspace),
        "commit": frozen.commit,
        "plugin_hash": frozen.plugin_hash,
        **observed,
    }


def require_unchanged(plan: Plan, backend: DockerBackend) -> dict[str, str]:
    """Refuse (`CliError`) unless every pinned input still matches ``plan``; the problem
    statements otherwise."""
    if plan.pinned["constants"] != constants():  # first: a changed constant may move the rest
        raise CliError("changed since init: constants")
    if require_workspace(plan.workspace) != plan.workspace:
        raise CliError("changed since init: the workspace path")
    require_checkout(plan.commit)
    try:
        verify(plan.frozen)
    except (FrozenPluginChanged, OSError) as exc:
        raise CliError(f"changed since init: the frozen plugin ({type(exc).__name__})") from exc
    statements = problem_statements(plan.workspace)
    now = observe(plan.workspace, backend)
    changed = [key for key in _OBSERVED if now[key] != plan.pinned[key]]
    if changed:
        raise CliError(f"changed since init: {', '.join(changed)}")
    return statements
