"""The private credential file of a real run, shared by `bench.cli` (E4) and `bench.pilot`.

Kept apart from `bench.cli` so the pilot can use the same file checks without loading the E4
scheduler, stages or ledgers.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from pathlib import Path

from bench.budget import ACCOUNT_DIRNAME, ACCOUNT_ENV
from bench.leak import API_KEY_ENV, TOKEN_ENV

TOKEN_FILE_ENV = "TOKEN_SPAREN_BENCH_TOKEN_FILE"
EXIT_USAGE = 2

KEY_PREFIX = "sk-ant-api"
# the three credential variables a real command refuses in its environment (D2 l.186-190): any one
# of them would otherwise reach every child process. The key comes from --key-file only.
CREDENTIAL_VARS = (API_KEY_ENV, "ANTHROPIC_AUTH_TOKEN", TOKEN_ENV)


class CliError(Exception):
    """A refusal: printed as one line on stderr, exit ``code``."""

    def __init__(self, message: str, code: int = EXIT_USAGE) -> None:
        super().__init__(message)
        self.code = code


def refuse_credential_env(environ: Mapping[str, str]) -> None:
    """Refuse any of the three credential variables set in ``environ`` (D2 l.186-190)."""
    present = [name for name in CREDENTIAL_VARS if name in environ]
    if present:
        raise CliError(f"unset {', '.join(present)}: the key comes from --key-file only")


def read_key(path: Path | None) -> str:
    """The dedicated benchmark API key from a 0600 ``--key-file`` (D2 l.183-185): `read_token`'s
    file checks plus the ``sk-ant-api`` prefix. A real run always gives a path, so ``None`` is a
    refusal (the ``$TOKEN_SPAREN_BENCH_TOKEN_FILE`` fallback is not used for E4)."""
    if path is None:
        raise CliError("a real run needs the key file (--key-file)")
    try:
        key = read_token(path)
    except OSError as exc:  # a directory passes its open and fails later
        raise CliError("the key file cannot be read") from exc
    if not key.startswith(KEY_PREFIX):
        raise CliError("the key file does not hold an Anthropic API key")
    return key


def pwd_home() -> Path:
    """The home directory from the password database (the monkeypatch seam for tests)."""
    import pwd

    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def require_real_state(environ: Mapping[str, str]) -> Path:
    """The real account state directory (``<home>/.token-sparen-bench``), refusing a set
    ``TOKEN_SPAREN_BENCH_STATE`` or a ``$HOME`` that differs from the password database's home
    (spec l.455-457). The real ``run`` and the budget verbs share this one location."""
    home = pwd_home()
    if environ.get(ACCOUNT_ENV) is not None:
        raise CliError(
            f"the real commands use the real state only; unset {ACCOUNT_ENV} (it is for dry runs)"
        )
    host_home = environ.get("HOME")
    if host_home is not None and host_home != str(home):
        raise CliError("$HOME differs from the account owner's home; the budget state is refused")
    return home / ACCOUNT_DIRNAME


def read_token(path: Path | None) -> str:
    """The dedicated benchmark OAuth token, from a private file only (``--token-file`` or
    ``$TOKEN_SPAREN_BENCH_TOKEN_FILE``): owned by the user, mode 0600 (no group or other bits).
    The token in the environment is refused (it would reach every child process); its value is
    never printed."""
    if os.environ.get(TOKEN_ENV):
        raise CliError(
            f"{TOKEN_ENV} is set in the environment: unset it and give the token in a 0600 file "
            f"(--token-file or {TOKEN_FILE_ENV})"
        )
    if path is None:
        env = os.environ.get(TOKEN_FILE_ENV)
        path = Path(env) if env else None
    if path is None:
        raise CliError(f"a real run needs the token file (--token-file or {TOKEN_FILE_ENV})")
    # one open without following a link, then every check on that descriptor (no TOCTOU)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise CliError("the token file cannot be opened (missing, unreadable or a link)") from exc
    with os.fdopen(fd, "rb") as fh:
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise CliError("the token file must be a regular file (not a link)")
        if os.name == "posix":
            if st.st_mode & 0o077:
                raise CliError("the token file must have mode 0600 (no group or other access)")
            if st.st_uid != os.getuid():
                raise CliError("the token file must be owned by the current user")
        raw = fh.read(4096)
    token = raw.decode("utf-8", errors="replace").strip()
    if not token or any(c.isspace() for c in token):
        raise CliError("the token file must hold exactly one token")
    return token
