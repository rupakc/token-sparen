"""The preview landing page: explorer, decision path, bandit lab, comparison and wording."""

from __future__ import annotations

import json
import os
import random
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

if not os.environ.get("TOKEN_SPAREN_REQUIRE_DOCS"):
    pytest.importorskip("markdown")

from scripts import build_site as bs  # noqa: E402
from scripts import build_wiki as bw  # noqa: E402
from scripts import site_demos as sd  # noqa: E402
from token_sparen import __version__  # noqa: E402
from token_sparen.compress.base import is_error_line  # noqa: E402
from token_sparen.config import load_config  # noqa: E402
from token_sparen.learn.policy import COMPRESSION, Decision  # noqa: E402
from token_sparen.mechanisms import compression  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
LEVELS = ("light", "standard", "aggressive")
IDEAS = {
    "learning-engine.html",
    "benchmarks-methodology.html",
    "mechanisms/loop-guard.html",
    "mechanisms/facts.html",
    "mechanisms/compression.html",
}
BANNED = re.compile(
    r"without hurting|nothing is lost|never dropped|same answers|no quality loss|"
    r"every error line|never elided",
    re.I,
)


@pytest.fixture(scope="module")
def site(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("site") / "out"
    bs.build_site(bs.DOCS_SRC, out, evidence=None, version="0.1.0.dev0", commit="abcdef1")
    return out


@pytest.fixture(scope="module")
def landing(site: Path) -> str:
    return (site / "index.html").read_text(encoding="utf-8")


def _lines(blocks: list[sd.Block], *kinds: str) -> list[str]:
    return [ln for b in blocks if b.kind in kinds for ln in b.lines]


@pytest.mark.parametrize("level", LEVELS)
def test_fold_blocks_reconstruct_both_texts(level: str) -> None:
    for d in sd.build_demos(level):
        blocks = sd.fold_blocks(d.before_text, d.after_text)
        before, after = d.before_text.splitlines(), d.after_text.splitlines()
        assert _lines(blocks, "kept", "folded", "moved_out") == before
        assert _lines(blocks, "kept", "moved", "written") == after
        assert sorted(_lines(blocks, "moved")) == sorted(_lines(blocks, "moved_out"))
        folded = {ln for ln in _lines(blocks, "folded") if ln.strip()}
        assert not folded & set(_lines(blocks, "written")), d.name


def test_pytest_summary_is_shown_as_moved() -> None:
    d = next(d for d in sd.build_demos("standard") if d.name == "pytest run")
    moved = _lines(sd.fold_blocks(d.before_text, d.after_text), "moved")
    assert any(re.search(r"\d+ failed, \d+ passed", ln) for ln in moved)


@pytest.mark.parametrize("level", LEVELS)
def test_samples_lose_only_the_failures_heading(level: str) -> None:
    lost = []
    for d in sd.build_demos(level):
        shown = set(d.after_text.splitlines())
        lost += [x for x in d.before_text.splitlines() if is_error_line(x) and x not in shown]
    assert [x.strip("= ") for x in lost] == ["FAILURES"]


def test_explorer_figures_come_from_compressors(landing: str) -> None:
    light = {d.name: d for d in sd.build_demos("light")}
    for level in LEVELS:
        for i, d in enumerate(sd.build_demos(level)):
            m = re.search(rf'<div class="panel" data-sample="{i}" data-level="{level}".*?</p>',
                          landing, re.S)  # fmt: skip
            assert m, (d.name, level)
            assert f"{d.before_tokens:,}" in m[0] and f"{d.after_tokens:,}" in m[0]
            same = level != "light" and d.after_text == light[d.name].after_text
            assert ("Same result as light" in m[0]) == same
    assert "synthetic" in landing and "not benchmark results" in landing
    assert "recovery marker" in landing


class _Light:
    """A policy that always trims lightly and records that it was asked."""

    def __init__(self) -> None:
        self.asked = 0

    def decide(self, point: Any, features: Any, sctx: Any) -> Decision:
        self.asked += 1
        return Decision("d", point.name, "light", 1.0, "b")

    def reward(self, *_a: Any, **_k: Any) -> None:
        return None


def test_decision_path_matches_the_hook_rules(tmp_path: Path, landing: str) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    env = {"TOKEN_SPAREN_HOME": str(tmp_path / "home")}
    cfg = load_config(proj, env)
    stops = {}
    for s in sd.build_scenarios():
        event = sd.scenario_event(s.command, s.output, proj)
        policy = _Light()
        act = compression.handle_post_tool(event, policy, cfg, env=env)  # type: ignore[arg-type]
        assert (policy.asked == 1) == (s.stop == "learner"), s.command
        assert (act.replace_output is not None) == (s.stop == "learner"), s.command
        assert f'data-stop="{s.stop}"' in landing
        stops[s.command] = s.stop
    short = landing.split('data-stop="floor"')[1].split("</p>")[0]
    assert "detected as" not in short  # the size check comes first
    assert list(stops.values()) == ["learner", "floor", "file_content", "ctype_not_allowed"]
    assert "Where it shines" in landing


def test_lab_parameters_match_defaults(tmp_path: Path, landing: str) -> None:
    cfg = load_config(tmp_path, {"TOKEN_SPAREN_HOME": str(tmp_path / "h")})
    lab = sd.lab_params()
    for key in ("kappa_default", "kappa_regret", "ladder_obs"):
        assert lab[key] == cfg.get(f"learn.{key}")
    assert lab["tau"] == cfg.get("learn.tau.medium")
    assert lab["floor"] == cfg.get("learn.floor.medium")
    for arm in LEVELS:
        for kind in ("savings", "regret"):
            assert lab["arms"][arm][kind] == cfg.get(f"learn.defaults.compression.{arm}.{kind}")
    assert f"data-params='{json.dumps(lab, sort_keys=True)}'" in landing
    assert COMPRESSION.tier == "medium"


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node")
def test_lab_cold_start_matches_engine(tmp_path: Path) -> None:
    from token_sparen.learn.engine import Engine
    from token_sparen.learn.hierarchy import StoreChain

    code = """
const lab = require(process.argv[1]);
const p = JSON.parse(process.argv[2]);
const shares = (s) => lab.simulate(s, p, 20000, lab.seeded(7));
const s = lab.freshState(p);
const cold = shares(s);
const locked0 = lab.unlocked(s, p);
lab.observe(s, "standard", false, 20, p);
const refused = s.standard.good + s.standard.bad;
for (let i = 0; i < 20; i++) lab.observe(s, "light", false, 1, p);
const locked20 = lab.unlocked(s, p);
const r = lab.freshState(p);
lab.observe(r, "light", true, 1, p);
console.log(JSON.stringify({cold, locked0, locked20, refused, regret: shares(r)}));
"""
    cmd = ["node", "-e", code, str(ROOT / "site" / "site.js"), json.dumps(sd.lab_params())]
    run = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    assert run.returncode == 0, run.stderr
    got = json.loads(run.stdout)
    env = {"TOKEN_SPAREN_HOME": str(tmp_path / "home")}
    cfg = load_config(tmp_path, env)
    chain = StoreChain("0123456789abcdef", tmp_path / "home", params=cfg.data)
    engine = Engine(chain, cfg, random.Random(1))
    feats = dict.fromkeys(("band", "cat", "size", "ctype", "phase"), "x")
    want = engine.action_probs(COMPRESSION, feats)
    for arm, share in want.items():
        assert got["cold"][arm] == pytest.approx(share, abs=0.03), arm
    assert got["locked0"] == ["light"] and got["locked20"] == ["light", "standard"]
    assert got["refused"] == 0  # a locked arm takes no feedback
    assert got["regret"]["light"] < got["cold"]["light"]


def test_real_landing_links_every_idea(landing: str) -> None:
    ideas = landing.split('id="ideas"')[1].split("</section>")[0]
    assert set(re.findall(r'href="([^"#:]+)', ideas)) >= IDEAS
    assert "TokenEconomizer" in ideas


def test_comparison_names_sources_and_date(landing: str) -> None:
    part = landing.split('id="compare"')[1].split("</section>")[0]
    for repo, sha in {
        "rtk-ai/rtk": "c089965bb45fab320403b5f560969d92b22b4f65",
        "headroomlabs-ai/headroom": "3fc26bae0e49a135eb09870c383af44c6caeba4f",
        "JuliusBrussee/caveman": "41d4d9afb04a62a4ced3285326998b44895493b1",
        "mksglu/context-mode": "09fb152ecd1ebb345799c40d6a90dc059fcfb0fa",
        "microsoft/TokenEconomizer": "7993da53b42288263e2837c96707a2fc30f90066",
    }.items():
        assert f'href="https://github.com/{repo}/blob/{sha}/README.md"' in part
    assert "1 December 2026" in part and "/issues" in part
    assert "%" not in part and not re.search(r"\b(best|only tool|nobody else|unlike)\b", part, re.I)


def test_preview_result_has_its_limits(landing: str) -> None:
    part = landing.split('id="known"')[1].split("</section>")[0]
    assert "trimmed nothing" in part and "does not show" in part
    assert "docs/reports/preview-results.md" in part
    start = landing.split('class="start"')[1]
    assert "only once" in start and "does not show" in start
    assert "measurable" not in landing.split("<header>")[0]  # the banner states no result


def test_no_banned_claims(site: Path, tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    bw.build_wiki(bs.DOCS_SRC, wiki, evidence=None, commit="main")
    pages = [*site.rglob("*.html"), *wiki.glob("*.md"), ROOT / "README.md"]
    assert len(pages) > 50
    for f in pages:
        text = re.sub(r"\s+", " ", f.read_text(encoding="utf-8"))
        assert not BANNED.search(text), (f.name, BANNED.search(text))


def test_preview_text_only_for_preview_versions(tmp_path: Path) -> None:
    for version, preview in (("0.1.0.dev0", True), ("0.9.0", True), ("1.0.0", False)):
        assert bs.is_preview(version) is preview
        out = tmp_path / version
        bs.build_site(bs.DOCS_SRC, out, evidence=None, version=version, commit="abcdef1")
        for page in ("index.html", "install.html"):
            text = (out / page).read_text(encoding="utf-8")
            assert ('class="preview-note"' in text) is preview, (version, page)
        assert ('id="known"' in (out / "index.html").read_text(encoding="utf-8")) is preview


def test_stable_version_has_no_preview_text() -> None:
    if int(__version__.split(".")[0]) >= 1:
        assert "0.x preview" not in (bs.DOCS_SRC / "index.md").read_text(encoding="utf-8")


def _workflow() -> str:
    lines = (ROOT / ".github/workflows/docs-preview.yml").read_text(encoding="utf-8").splitlines()
    return "\n".join(ln for ln in lines if ln.strip() and not ln.lstrip().startswith("#"))


def test_docs_preview_workflow_is_manual_main_only_and_never_replaces_a_release() -> None:
    text = _workflow()
    top = text.split("jobs:")[0]
    assert re.search(r"^on:\n  workflow_dispatch:$", top, re.M)
    for trigger in ("push:", "tags:", "pull_request", "schedule", "workflow_run", "release:"):
        assert trigger not in top, trigger
    assert re.search(r"^permissions: \{\}$", top, re.M)
    names = re.findall(r"^  ([a-z-]+):$", text.split("jobs:\n")[1], re.M)
    assert names == ["guard", "build", "deploy-pages", "wiki"]
    bodies = re.split(r"^  [a-z-]+:$", text.split("jobs:\n")[1], flags=re.M)[1:]
    jobs = dict(zip(names, bodies, strict=True))
    assert '[ "$GITHUB_REF" = "refs/heads/main" ]' in jobs["guard"]
    assert "needs: guard" in jobs["build"] and "ref: ${{ github.sha }}" in jobs["build"]
    query = 'stable=$(gh api --paginate "repos/$GH_REPO/releases?per_page=100"'
    for name in ("guard", "deploy-pages", "wiki"):
        job = jobs[name]
        assert query in job and "set -euo pipefail" in job, name
        assert "select((.draft or .prerelease) | not)" in job and '[ -z "$stable" ]' in job
        assert "GH_REPO: ${{ github.repository }}" in job
        assert "GH_TOKEN: ${{ github.token }}" in job
        assert "contents: " in job
    assert jobs["deploy-pages"].index(query) < jobs["deploy-pages"].index("actions/deploy-pages@")
    assert jobs["wiki"].index(query) < jobs["wiki"].index("git push")


def test_docs_preview_workflow_scans_before_upload_and_matches_the_release_deploy() -> None:
    text = _workflow()
    build = text.split("\n  build:")[1].split("\n  deploy-pages:")[0]
    for tree in ("_site", "_wiki"):
        scan = f"scripts/check_denylist.py --path {tree} --require-private-words"
        assert build.index(scan) < build.index("actions/upload-")
    assert "write" not in build and "cache: pip" not in build
    assert "--no-cache-dir" in build and "persist-credentials: false" in build
    release = (ROOT / ".github/workflows/docs-deploy.yml").read_text(encoding="utf-8")
    uses = set(re.findall(r"uses: (\S+)", text))
    assert uses <= set(re.findall(r"uses: (\S+)", release))
    for group in ("group: pages", "group: wiki", "name: github-pages"):
        assert group in text and group in release
