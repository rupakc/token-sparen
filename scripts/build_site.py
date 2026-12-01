"""Build the static documentation site from ``docs/user`` (M6 Task 7).

Python-Markdown plus own templates: no external scripts, fonts or analytics. Only the landing page
(``scripts/site_landing.py``) loads a script, the first-party ``site/site.js``; a CSP on every page
enforces this.
Pages are listed in ``nav.toml``; ``x.md`` links become ``x.html``; heading anchors use GitHub's
slug rules; the ``<!-- evidence -->`` block is filled by ``render_evidence``. The landing page
demos run the real compressors on synthetic fixtures at build time, so no number is hand-made.

Usage:
    python scripts/build_site.py --out _site [--evidence PATH]
"""

from __future__ import annotations

import argparse
import html
import posixpath
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
for _p in (ROOT, ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import markdown  # noqa: E402

from scripts.render_evidence import DEFAULT_EVIDENCE, render_evidence  # noqa: E402
from scripts.site_demos import build_demos  # noqa: E402, F401  (part of this module's interface)
from scripts.site_demos import samples as _samples  # noqa: E402, F401
from scripts.site_landing import REPORT_URL, render_landing  # noqa: E402

SITE_URL = "https://rupakc.github.io/token-sparen/"
REPO_URL = "https://github.com/rupakc/token-sparen"
DOCS_SRC = ROOT / "docs" / "user"
SITE_DIR = ROOT / "site"
EVIDENCE_BLOCK = re.compile(r"<!--\s*evidence\s*-->.*?<!--\s*/evidence\s*-->", re.S)
LINK = re.compile(r'(href=")([^"#:]*?)\.md((?:#[^"]*)?")')


def slugify(value: str, separator: str = "-") -> str:
    """GitHub heading slug: lower-case, drop punctuation, spaces to hyphens."""
    s = re.sub(r"<[^>]+>", "", value).strip().lower()
    s = re.sub(r"[^\w\- ]", "", s)
    return s.replace(" ", separator)


def is_preview(version: str) -> bool:
    """Development versions and every 0.x version are previews."""
    return ".dev" in version or version.split(".")[0] == "0"


CSP = (
    "default-src 'none'; style-src 'self'; img-src 'self'; base-uri 'none'; "
    "form-action 'none'; script-src "
)
PREVIEW_NOTE = (
    '<p class="preview-note">Early preview. Savings are not proven yet. '
    f'<a href="{REPORT_URL}">Read our first results and their limits</a>.</p>'
)


_COMMENT = re.compile(r"<!--.*?-->", re.S)
_HREF = re.compile(r'(href|src)="([^"]*)"')
_SAFE_SCHEME = re.compile(r"(https?|mailto):", re.I)


def _strip_comments(text: str) -> str:
    """Drop HTML comments outside fenced code (they are source notes, never page content)."""
    parts = re.split(r"(^```.*?^```[^\n]*$)", text, flags=re.S | re.M)
    return "".join(p if i % 2 else _COMMENT.sub("", p) for i, p in enumerate(parts))


def _safe_url(m: re.Match[str]) -> str:
    raw = html.unescape(m.group(2)).strip()
    compact = re.sub(r"[\x00-\x20]", "", raw)
    if re.match(r"[a-z][a-z0-9+.-]*:", compact, re.I) and not _SAFE_SCHEME.match(compact):
        return f'{m.group(1)}="#"'
    return m.group(0)


def _md(text: str) -> str:
    """Markdown to HTML with raw HTML escaped (never passed through) and unsafe URLs neutralised."""
    md = markdown.Markdown(
        extensions=["tables", "fenced_code", "toc"],
        extension_configs={"toc": {"slugify": slugify, "permalink": False}},
    )
    md.preprocessors.deregister("html_block")
    md.inlinePatterns.deregister("html")
    return _HREF.sub(_safe_url, md.convert(_strip_comments(text)))


def _rewrite_links(body: str) -> str:
    return LINK.sub(r"\1\2.html\3", body)


def _fix_repo_links(body: str, page: Path, src: Path) -> str:
    """Links that leave docs/user (LICENSE, ../../docs/...) point at the repository on GitHub."""
    repo_root = src.resolve().parent.parent
    page_dir = posixpath.dirname(page.resolve().relative_to(src.resolve()).as_posix())

    def sub(m: re.Match[str]) -> str:
        href = m.group(1)
        if re.match(r"[a-z][a-z0-9+.-]*:|#", href):
            return m.group(0)
        path_part, _, frag = href.partition("#")
        if not path_part or path_part.endswith((".html", ".css")):
            return m.group(0)
        if (page.parent / path_part).resolve().is_file() and (
            page.parent / path_part
        ).resolve().is_relative_to(src.resolve()):
            return m.group(0)
        # relative to docs/user, or written relative to the repository root
        rel = posixpath.normpath(posixpath.join("docs/user", page_dir, path_part))
        alt = posixpath.normpath(path_part)
        if rel.startswith(("..", "docs/user/")) and (repo_root / alt).is_file():
            rel = alt
        if rel.startswith(".."):
            return m.group(0)
        return f'href="{REPO_URL}/blob/main/{rel}{"#" + frag if frag else ""}"'

    return re.sub(r'href="([^"]+)"', sub, body)


def _load_nav(src: Path) -> list[dict[str, Any]]:
    data = tomllib.loads((src / "nav.toml").read_text(encoding="utf-8"))
    pages: list[dict[str, Any]] = data["page"]
    return pages


def _rel(from_page: str, to_page: str) -> str:
    depth = from_page.count("/")
    return "../" * depth + to_page


def _nav_html(pages: list[dict[str, Any]], current: str) -> str:
    out: list[str] = []
    section = None
    for p in pages:
        if p["section"] != section:
            if section is not None:
                out.append("</ul>")
            section = p["section"]
            out.append(f"<h2>{html.escape(section)}</h2><ul>")
        href = _rel(current, str(Path(p["path"]).with_suffix(".html").as_posix()))
        cur = ' aria-current="page"' if p["path"] == current.replace(".html", ".md") else ""
        out.append(f'<li><a href="{href}"{cur}>{html.escape(p["title"])}</a></li>')
    out.append("</ul>")
    return "\n".join(out)


def _render_page(
    template: str,
    pages: list[dict[str, Any]],
    page: dict[str, Any],
    body: str,
    version: str,
    commit: str,
) -> str:
    rel_html = str(Path(page["path"]).with_suffix(".html").as_posix())
    edit = f"{REPO_URL}/edit/main/docs/user/{page['path']}"
    values = {
        "title": html.escape(page["title"]),
        "css": _rel(rel_html, "style.css"),
        "icon": _rel(rel_html, "favicon.svg"),
        "nav": _nav_html(pages, rel_html),
        "content": body,
        "version": html.escape(version),
        "commit": html.escape(commit[:7]),
        "edit_url": edit,
        "home": _rel(rel_html, "index.html"),
        "csp": CSP + ("'self'" if rel_html == "index.html" else "'none'"),
        "preview": PREVIEW_NOTE if is_preview(version) else "",
    }
    out = template
    for k, v in values.items():
        out = out.replace("{{" + k + "}}", v)
    return out


def build_site(
    src: Path, out: Path, *, evidence: Path | None, version: str, commit: str
) -> list[Path]:
    """Write the site into ``out`` (replaced); returns the files written, sorted."""
    pages = _load_nav(src)
    template = (SITE_DIR / "template.html").read_text(encoding="utf-8")
    landing = (SITE_DIR / "landing.html").read_text(encoding="utf-8")
    links = {p["path"]: str(Path(p["path"]).with_suffix(".html").as_posix()) for p in pages}
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    evidence_md = render_evidence(evidence)
    written: list[Path] = []
    for page in pages:
        text = (src / page["path"]).read_text(encoding="utf-8")
        body = _md(EVIDENCE_BLOCK.sub(lambda _m: "\n" + evidence_md + "\n", text))
        body = _rewrite_links(_fix_repo_links(body, src / page["path"], src))
        if page["path"] == "index.md":
            body = re.sub(r"<(/?)h1\b", r"<\1h2", body)  # the landing page has its own h1
            body = (
                render_landing(links, preview=is_preview(version))
                + f'\n<section class="start"><div class="wrap">{body}</div></section>'
            )
        target = out / Path(page["path"]).with_suffix(".html")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            _render_page(
                landing if page["path"] == "index.md" else template,
                pages,
                page,
                body,
                version,
                commit,
            ),
            encoding="utf-8",
        )
        written.append(target)
    for asset in ("style.css", "site.js", "favicon.svg"):
        shutil.copyfile(SITE_DIR / asset, out / asset)
        written.append(out / asset)
    return sorted(written)


def _git(*args: str) -> str:
    try:
        r = subprocess.run(
            ["git", *args], cwd=ROOT, capture_output=True, text=True, check=True, timeout=20
        )
        return r.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _version() -> str:
    from token_sparen import __version__

    return str(__version__)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else "")
    ap.add_argument("--out", type=Path, default=ROOT / "_site")
    ap.add_argument("--src", type=Path, default=DOCS_SRC)
    ap.add_argument("--evidence", type=Path, default=None)
    args = ap.parse_args(sys.argv[1:] if argv is None else argv)
    evidence = args.evidence
    if evidence is None and DEFAULT_EVIDENCE.is_file():
        evidence = DEFAULT_EVIDENCE
    if not (args.src / "nav.toml").is_file():
        print(f"build_site: {args.src}/nav.toml not found")
        return 2
    files = build_site(
        args.src,
        args.out,
        evidence=evidence,
        version=_version(),
        commit=_git("rev-parse", "HEAD") or "unknown",
    )
    print(f"built {len(files)} files into {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
