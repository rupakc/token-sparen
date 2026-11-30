"""The private credential file of a real run, shared by `bench.cli` (E4) and `bench.pilot`.

Kept apart from `bench.cli` so the pilot can use the same file checks without loading the E4
scheduler, stages or ledgers.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

from bench.leak import TOKEN_ENV

TOKEN_FILE_ENV = "TOKEN_SPAREN_BENCH_TOKEN_FILE"
EXIT_USAGE = 2


class CliError(Exception):
    """A refusal: printed as one line on stderr, exit ``code``."""

    def __init__(self, message: str, code: int = EXIT_USAGE) -> None:
        super().__init__(message)
        self.code = code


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
