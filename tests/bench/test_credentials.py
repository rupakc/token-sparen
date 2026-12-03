"""The shared credential + identity helpers in `bench.credentials` (D2): the key-file read with
its `sk-ant-api` prefix check, the three-variable environment refusal, and the real-state identity
guard. These behave exactly as the per-caller copies they replace (`bench.pilot`,
`bench.budget_cli`).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from bench import credentials as cr

GOOD_KEY = "sk-ant-api" + "A1b2C3d4" * 4


def _write_key(path: Path, text: str) -> Path:
    path.write_text(text + "\n", encoding="utf-8")
    if os.name == "posix":
        os.chmod(path, 0o600)
    return path


def test_credential_vars_cover_all_three() -> None:
    assert cr.CREDENTIAL_VARS == (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
    )
    assert cr.KEY_PREFIX == "sk-ant-api"


def test_read_key_accepts_a_good_file(tmp_path: Path) -> None:
    assert cr.read_key(_write_key(tmp_path / "k", GOOD_KEY)) == GOOD_KEY


def test_read_key_rejects_a_wrong_prefix(tmp_path: Path) -> None:
    bad = _write_key(tmp_path / "k", "sk-ant-oat01-" + "Z" * 40)
    with pytest.raises(cr.CliError):
        cr.read_key(bad)


def test_read_key_rejects_none(tmp_path: Path) -> None:
    with pytest.raises(cr.CliError, match="key file"):
        cr.read_key(None)


@pytest.mark.parametrize(
    "var", ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"]
)
def test_refuse_credential_env_names_a_present_var(var: str) -> None:
    with pytest.raises(cr.CliError, match=var):
        cr.refuse_credential_env({var: "x"})


def test_refuse_credential_env_passes_when_clean() -> None:
    assert cr.refuse_credential_env({"PATH": "/usr/bin"}) is None


def test_require_real_state_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(cr, "pwd_home", lambda: home)
    account = home / cr.ACCOUNT_DIRNAME
    assert cr.require_real_state({"HOME": str(home)}) == account
    assert cr.require_real_state({}) == account  # HOME unset is allowed
    with pytest.raises(cr.CliError):
        cr.require_real_state({cr.ACCOUNT_ENV: str(home), "HOME": str(home)})
    with pytest.raises(cr.CliError):
        cr.require_real_state({"HOME": str(home / "elsewhere")})
