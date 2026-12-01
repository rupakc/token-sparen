"""HTML of the landing page (``index.html``). Figures come from ``scripts.site_demos`` only."""

from __future__ import annotations

import html
import json
import random

from scripts import site_demos as sd
from scripts.site_demos import LEVELS, Block, Demo, Scenario
from token_sparen.compress.base import is_error_line

REPO_URL = "https://github.com/rupakc/token-sparen"
REPORT_URL = f"{REPO_URL}/blob/main/docs/reports/preview-results.md"
FOLD_PEEK = 6  # lines shown inside an opened fold
OFF_LINES = 60  # lines of the untrimmed output shown in the explorer
DOTS = 60
DOT_SCALE = 0.2  # regret at the right edge of the lab's chart
esc = html.escape

# Summaries of each project's README at the pinned commit, read on 2026-12-01.
TOOLS = [
    (
        "RTK",
        "rtk-ai/rtk",
        "c089965bb45fab320403b5f560969d92b22b4f65",
        "A hook rewrites shell commands so that its filters shorten their output. Pipelines are "
        "optional.",
        "Says where the full version is. <code>rtk bypass</code> skips the filters.",
        "Filters for each command, and pipelines that you choose.",
        "you want filters for more than 100 commands, or use one of its other supported tools "
        "(18 in all).",
    ),
    (
        "Headroom",
        "headroomlabs-ai/headroom",
        "3fc26bae0e49a135eb09870c383af44c6caeba4f",
        "A library, proxy, agent wrapper and MCP server that compress what the model reads.",
        "Keeps originals locally for a set time, behind a retrieval tool.",
        "A router picks the compressor by content. <code>headroom learn</code> writes corrections "
        "from failed sessions.",
        "you build your own LLM app, or want to compress more than tool output.",
    ),
    (
        "Caveman",
        "JuliusBrussee/caveman",
        "41d4d9afb04a62a4ced3285326998b44895493b1",
        "A skill for short answers, and a local proxy that shortens what the model reads.",
        "Keeps originals on disk. The agent can fetch them.",
        "<code>trim-2</code> keeps the lines that your request needs.",
        "you also want shorter answers, or automatic model choice.",
    ),
    (
        "context-mode",
        "mksglu/context-mode",
        "09fb152ecd1ebb345799c40d6a90dc059fcfb0fa",
        "Runs work in a local sandbox and gives the agent the part it asks for.",
        "Keeps the full output in a local SQLite index.",
        "The agent searches the output or writes a short script.",
        "you want your agent to search large outputs instead of reading them.",
    ),
    (
        "TokenEconomizer",
        "microsoft/TokenEconomizer",
        "7993da53b42288263e2837c96707a2fc30f90066",
        "Learned repository facts, tool pruning and a loop guard.",
        "Not its focus: these three parts do not trim outputs.",
        "Learns across a repository's sessions. Model calls propose facts and judge loops.",
        "you want learning across sessions on more agents, with published benchmarks.",
    ),
]

IDEAS = [
    (
        "Savings and harm are separate beliefs",
        "One blended score can let big savings hide harm. token-sparen keeps one belief about "
        "savings and one about regret for each trimming level. It samples both, rules out any "
        "level whose sampled regret is over the limit, and only then compares savings.",
        "learning-engine.md",
        "How the learner decides",
    ),
    (
        "It watches for signs that a trim hurt",
        "The agent may open the saved output, run the same command again or ask for the missing "
        "text. These can count as regret, some less than others, and make that level less likely. "
        "Running the command again after editing a file that its output mentions does not count.",
        "learning-engine.md",
        "What counts as regret",
    ),
    (
        "New projects borrow experience carefully",
        "A new situation starts from similar ones in the project, then from your other projects, "
        "then from fixed defaults. The less evidence it has, the more it relies on them.",
        "learning-engine.md",
        "How evidence is shared",
    ),
    (
        "Stronger trimming has to be earned",
        "A stronger level unlocks only after the one before it has enough results and a low "
        "regret estimate. Some outputs are always left whole. A circuit breaker pauses trimming "
        "when regret is clearly too high.",
        "learning-engine.md",
        "The safety steps",
    ),
    (
        "Every choice can be checked later",
        "token-sparen calculates the exact probability of the choice it made and logs it, with a "
        "minimum of 0.001. Other policies can then be estimated on past sessions without "
        "running them (off-policy evaluation).",
        "benchmarks-methodology.md",
        "How we evaluate",
    ),
    (
        "Each kind of output folds its own way",
        "A test report keeps failing tests and turns passing ones into a count. A diff keeps the "
        "changes, and JSON keeps its shape. Error messages are kept, and the result is never "
        "longer than what the model would have seen.",
        "mechanisms/compression.md",
        "What may be trimmed",
    ),
    (
        "It tells error messages apart",
        "The loop guard turns each error into a fingerprint. It ignores changing details such as "
        "line numbers, timings and long numbers, and keeps names. For pytest, jest, go test and "
        "cargo test, it compares the whole set of failing tests, so fixing them one at a time does "
        "not look like a loop.",
        "mechanisms/loop-guard.md",
        "The loop guard",
    ),
    (
        "Facts are tested against going without",
        "token-sparen leaves a learned repository fact out of some sessions to see whether it "
        "helps. No model call is needed. Our cross-session ideas were inspired by "
        "TokenEconomizer, and no code was copied.",
        "mechanisms/facts.md",
        "Learned facts",
    ),
]

STEPS = [
    ("floor", "Is it long enough?", "At least 2,000 estimated tokens"),
    ("detect", "What kind of output is it?", "Detected from the command and the text"),
    ("file_content", "Does it print a file?", "File contents are not trimmed by default"),
    ("ctype_not_allowed", "Is this kind allowed?", "Only kinds on the allowed list go on"),
    ("learner", "What does the learner choose?", "Leave it whole, or trim at an unlocked level"),
    (
        "checks",
        "Is the result worth using?",
        "It must save enough, never be longer, and the full text must be saved in time",
    ),
]

OUTCOMES = {
    "floor": "Left whole. It is too short to be worth a trim.",
    "file_content": "Left whole. The agent usually needs the file it asked for.",
    "ctype_not_allowed": "Left whole. This kind of output is not on the allowed list.",
    "learner": "Reaches the learner. It can still leave the output whole, and so can the last "
    "checks.",
}

KINDS = {
    "test_report": "a test report",
    "search": "search results",
    "text": "plain text",
    "code": "source code",
}


def _line(text: str, *classes: str) -> str:
    names = [*classes, *(["err"] if is_error_line(text) and "fold" not in classes else [])]
    cls = f' class="{" ".join(names)}"' if names else ""
    return f"<span{cls}>{esc(text) or ' '}</span>"


def _block_html(block: Block) -> str:
    n = len(block.lines)
    if block.kind == "moved_out":
        return ""  # shown at its new place
    if block.kind == "folded":
        size = "l" if n > 200 else "m" if n > 20 else "s"
        peek = "".join(_line(x, "fold") for x in block.lines[:FOLD_PEEK])
        more = f"<p>{n - FOLD_PEEK:,} more lines not shown here.</p>" if n > FOLD_PEEK else ""
        word = "line" if n == 1 else "lines"
        return (
            f'<details class="fold fold-{size}"><summary>{n:,} {word} folded</summary>'
            f"<div><pre>{peek}</pre>{more}</div></details>"
        )
    body = "".join(_line(x, *([] if block.kind == "kept" else [block.kind])) for x in block.lines)
    if block.kind == "moved":
        return f'<p class="tag">Moved from elsewhere in the output</p><pre>{body}</pre>'
    if block.kind == "written" and any(x.strip() for x in block.lines):
        return f'<p class="tag">Written by the compressor</p><pre>{body}</pre>'
    return f"<pre>{body}</pre>"


def _paper(inner: str, label: str) -> str:
    return (
        f'<div class="paper"><div class="scroller" role="region" tabindex="0" '
        f'aria-label="{esc(label)}"><div class="sheet">{inner}</div></div></div>'
    )


def _panel(i: int, level: str, readout: str, paper: str) -> str:
    hidden = "" if (i, level) == (0, sd.DEMO_LEVEL) else " hidden"
    return (
        f'<div class="panel" data-sample="{i}" data-level="{level}"{hidden}>'
        f'<p class="readout" aria-live="polite">{readout}</p>{paper}</div>'
    )


def _explorer(by_level: dict[str, list[Demo]]) -> str:
    out: list[str] = []
    for i, d in enumerate(by_level["light"]):
        lines = d.before_text.splitlines()
        rest = len(lines) - OFF_LINES
        body = "<pre>" + "".join(_line(x) for x in lines[:OFF_LINES]) + "</pre>"
        body += f'<p class="tag">{rest:,} more lines not shown here</p>' if rest > 0 else ""
        text = f"<strong>{d.before_lines:,} lines</strong>, about {d.before_tokens:,} tokens."
        out.append(_panel(i, "off", text, _paper(body, f"{d.name}, not trimmed")))
        for n, level in enumerate(LEVELS):
            x = by_level[level][i]
            same = next((p for p in LEVELS[:n] if by_level[p][i].after_text == x.after_text), None)
            shown = len(x.after_text.splitlines())
            text = (
                f"{x.before_lines:,} lines became <strong>{shown:,} lines</strong>: about "
                f"{x.before_tokens:,} tokens became {x.after_tokens:,}."
                + (f" Same result as {same} for this sample." if same else "")
            )
            blocks = sd.fold_blocks(x.before_text, x.after_text)
            paper = _paper("".join(map(_block_html, blocks)), f"{x.name}, {level} trimming")
            out.append(_panel(i, level, text, paper))
    return "\n".join(out)


def _radios(name: str, options: list[tuple[str, str]], chosen: str) -> str:
    return "".join(
        f'<label><input type="radio" name="{name}" value="{esc(value)}"'
        f"{' checked' if value == chosen else ''}><span>{esc(label)}</span></label>"
        for value, label in options
    )


def _scenario_html(i: int, s: Scenario) -> str:
    keys = [k for k, _, _ in STEPS]
    stop = keys.index(s.stop)
    items = []
    for n, (key, title, rule) in enumerate(STEPS):
        state = "passed" if n < stop else "stopped" if n == stop else "waiting"
        if s.stop == "learner" and n == stop:
            state = "reached"
        word = {
            "passed": "Passed",
            "stopped": "Stops here",
            "reached": "The learner decides",
            "waiting": "Not decided yet" if s.stop == "learner" else "Not needed",
        }[state]
        if key == "detect" and state == "passed":
            word = "Detected"  # this step only names the kind, it never stops an output
        items.append(
            f'<li class="{state}"><strong>{title}</strong> <span>{rule}</span><em>{word}</em></li>'
        )
    kind = KINDS.get(s.ctype, s.ctype.replace("_", " "))
    # the hook checks the size first, so it never detects the kind of a short output
    detected = "" if s.stop == "floor" else f", detected as {esc(kind)}"
    return (
        f'<div class="panel" data-scenario="{i}" data-stop="{s.stop}"{" hidden" if i else ""}>'
        f"<p><code>{esc(s.command)}</code> printed about {s.tokens:,} tokens"
        f"{detected}.</p>"
        f'<ol class="steps">{"".join(items)}</ol>'
        f'<p class="outcome" aria-live="polite">{OUTCOMES[s.stop]}</p></div>'
    )


def _lab() -> str:
    params = sd.lab_params()
    rng = random.Random(23)
    limit = 20 + params["tau"] / DOT_SCALE * 600
    rows, bars = [], []
    for n, arm in enumerate(LEVELS):
        mean, k = params["arms"][arm]["regret"], params["kappa_regret"]
        y = 34 + n * 66
        dots = []
        for i in range(DOTS):
            regret = rng.betavariate(mean * k, (1 - mean) * k)
            cx = 20 + min(regret / DOT_SCALE, 1) * 600
            over = ' class="over"' if regret > params["tau"] else ""
            dots.append(f'<circle cx="{cx:.1f}" cy="{y + 12 + i % 5 * 7}" r="3.5"{over}></circle>')
        locked = "" if arm == "light" else ' class="locked"'
        rows.append(
            f'<text x="20" y="{y}">{arm.capitalize()}</text>'
            f'<g data-dots="{arm}"{locked}>{"".join(dots)}</g>'
        )
    for arm, label in [("off", "Leave it whole"), *((a, a.capitalize()) for a in LEVELS)]:
        bars.append(
            f'<div class="share" data-share="{arm}"><span>{label}</span>'
            f'<progress max="100" value="0" aria-label="{label}"></progress>'
            f"<output></output></div>"
        )
    arms = "".join(
        f'<label><input type="radio" name="arm" value="{a}"{" checked" if a == "light" else ""}>'
        f'<span>{a.capitalize()} <small data-state="{a}"></small></span></label>'
        for a in LEVELS
    )
    data = json.dumps(params, sort_keys=True)
    pct = f"{params['tau']:.0%}"
    need = params["ladder_obs"]
    return f"""<div id="lab" data-params='{data}' data-scale="{DOT_SCALE}">
<div class="lab-chart">
<svg viewBox="0 0 640 246" role="img" aria-label="Dots are sampled regret for each trimming level.
Dots to the right of the {pct} limit rule that level out for a decision.">
<rect class="safe" x="20" y="14" width="{limit - 20:.0f}" height="204"></rect>
<line class="limit" x1="{limit:.0f}" x2="{limit:.0f}" y1="14" y2="218"></line>
{"".join(rows)}
<text x="20" y="238">No regret</text>
<text x="{limit + 6:.0f}" y="238">{pct} limit</text>
<text x="620" y="238" text-anchor="end">{DOT_SCALE:.0%} or more</text>
</svg>
<p>Each dot is one guess at how often a level causes regret. For each decision, token-sparen
draws a new guess for each unlocked level. If the guess is over the limit, that level is out.
Among the rest, it picks the one with the highest sampled savings.</p>
</div>
<div class="lab-controls" data-js hidden>
<fieldset><legend>Give feedback on a level</legend><div class="choices">{arms}</div></fieldset>
<div class="buttons">
<button type="button" data-good="1">Trim went fine</button>
<button type="button" data-good="{need}">Trim went fine {need} times</button>
<button type="button" class="bad" data-bad>Agent needed the text back</button>
<button type="button" class="plain" data-reset>Reset</button>
</div>
<p id="lab-status" role="status"></p>
<h3>What it would choose next</h3>
{"".join(bars)}
</div>
<noscript><p>Turn on JavaScript to try the lab. The dots show the starting beliefs.</p></noscript>
</div>
<p class="note">This is a simplified simulation of 4,000 decisions in one situation. Savings
beliefs stay at their starting values, and every regret counts fully (real ones can count half).
It leaves out forgetting, the limit on stored evidence,
sharing between projects and the circuit breaker. The starting values and limits are
token-sparen's defaults. These are not benchmark results.</p>"""


def _ideas(link: dict[str, str]) -> str:
    out = []
    for title, text, page, label in IDEAS:
        ref = f'<a href="{link[page]}">{label}</a>' if page in link else label
        out.append(f"<div><dt>{title}</dt><dd>{text} {ref}.</dd></div>")
    return f'<dl class="ideas">{"".join(out)}</dl>'


def _compare() -> str:
    rows = []
    for name, repo, sha, approach, full, adapts, _fit in TOOLS:
        source = f"https://github.com/{repo}/blob/{sha}/README.md"
        rows.append(
            f'<tr><th scope="row">{name}<br><a href="{source}">README</a></th>'
            f"<td>{approach}</td><td>{full}</td><td>{adapts}</td></tr>"
        )
    fits = "".join(f"<li><strong>{t[0]}</strong> if {t[6]}</li>" for t in TOOLS)
    return f"""<div class="scroll" role="region" tabindex="0" aria-label="Comparison of approaches">
<table>
<thead><tr><th scope="col">Tool</th><th scope="col">What it does</th>
<th scope="col">Getting the full output</th><th scope="col">How it adapts</th></tr></thead>
<tbody>
<tr class="ours"><th scope="row">token-sparen</th>
<td>After a command has run, hooks can replace its output if it is long and of an allowed kind.</td>
<td>Saved in your project. <code>token-sparen show &lt;id&gt;</code> prints it, until old files are
removed.</td>
<td>For each allowed output, a constrained bandit chooses whether to trim and how much. It makes
no model calls.</td></tr>
{"".join(rows)}
</tbody></table></div>
<p>Getting the full output back is not special to token-sparen: RTK, Headroom, Caveman and
context-mode describe it too. RTK also promises never to print more than the command did.
TokenEconomizer inspired our cross-session features. When we searched the five READMEs, we did not
find a bandit, Thompson sampling, regret or propensities. That covers only the READMEs, not the
tools' code.</p>
<h3>Which tool may suit you</h3>
<ul class="fits">
<li><strong>token-sparen</strong> if you use Claude Code and want a cautious, local decision for
each output that you can inspect. Choose another tool if you need other agents or proven savings
today.</li>
{fits}
</ul>
<p class="note">These are short summaries of each project's README, read on 1 December 2026. The
links open the exact versions. We did not compare performance. Is something wrong or out of date?
<a href="{REPO_URL}/issues">Tell us in an issue</a>.</p>"""


def _known() -> str:
    return f"""<section id="known" class="band"><div class="wrap">
<h2>What we know so far</h2>
<p class="lead">In our first benchmark, token-sparen trimmed nothing.</p>
<p>Almost every output was too short, and the few long ones printed file contents. We found no
measurable difference in cost. Each task ran only once with token-sparen and once without it, so
this does not show that cost or quality is the same. It also says nothing about how well trimming
works. If your outputs are mostly short, token-sparen will rarely trim.</p>
<p><a href="{REPORT_URL}">Read every result and its limits</a></p>
</div></section>"""


def render_landing(link: dict[str, str], *, preview: bool) -> str:
    """The landing page's sections; ``link`` maps docs pages that exist to their URLs."""
    by_level = {level: sd.build_demos(level) for level in LEVELS}
    names = [(str(i), d.name) for i, d in enumerate(by_level["light"])]
    levels = [("off", "Off"), *((x, x.capitalize()) for x in LEVELS)]
    scenarios = sd.build_scenarios()
    chosen = [(str(i), s.title) for i, s in enumerate(scenarios)]
    install = link.get("install.md", "#quick-start")
    return f"""<section class="hero"><div class="wrap">
<div class="pitch">
<h1>Fold the noise. Keep the failures.</h1>
<p class="lead">token-sparen is an open-source Claude Code plugin. It can shorten long tool output
before the model reads it, and learns when that is safe enough to do.</p>
<p>The full text is saved on your computer. Files are not trimmed by default, and nothing is sent
anywhere.</p>
<p class="actions"><a class="button" href="#quick-start">Install token-sparen</a>
<a href="#lab-section">Try the learning lab</a></p>
</div>
<div id="explorer">
<div data-js hidden class="controls">
<fieldset><legend>Sample output</legend><div class="choices">{_radios("sample", names, "0")}</div>
</fieldset>
<fieldset><legend>Trimming</legend>
<div class="choices">{_radios("level", levels, sd.DEMO_LEVEL)}</div></fieldset>
</div>
{_explorer(by_level)}
<p class="note">Open a fold to see its first lines. The real compressors made these results from
synthetic samples when this site was built. They are not benchmark results, and they leave out the
recovery marker that a real trim adds. Error messages and failing tests are kept here, but a
heading such as <code>=== FAILURES ===</code> can be dropped.</p>
</div>
</div></section>

<section id="path"><div class="wrap">
<h2>Where it shines, and where it stays out</h2>
<p class="lead">Most outputs should be left alone. Pick one and see how far it gets.</p>
<fieldset data-js hidden><legend>Output</legend>
<div class="choices">{_radios("scenario", chosen, "0")}</div></fieldset>
{"".join(_scenario_html(i, s) for i, s in enumerate(scenarios))}
<p class="note">token-sparen's own checks calculated these paths, using its default settings. Not
shown: tools that are always skipped, failed commands, reads of saved output, and commands it has
learned are noisy.</p>
</div></section>

<section id="lab-section" class="band"><div class="wrap">
<h2>Teach it when to stop</h2>
<p class="lead">Give the learner good and bad results, and watch its next choices change. A stronger
level unlocks only once the gentler one has proved safe enough.</p>
{_lab()}
</div></section>

<section id="ideas"><div class="wrap">
<h2>The ideas behind it</h2>
<p class="lead">Quality is a limit, not something to trade for savings.</p>
{_ideas(link)}
</div></section>

<section id="compare"><div class="wrap">
<h2>How it differs from other tools</h2>
<p class="lead">token-sparen's main idea is how it decides: one output at a time, with separate
beliefs about savings and harm, and a logged probability for each choice.</p>
{_compare()}
</div></section>

{_known() if preview else ""}

<section id="quick-start-section"><div class="wrap">
<h2 id="quick-start">Quick start</h2>
<div class="install"><pre><code id="install-code">claude plugin marketplace add rupakc/token-sparen
claude plugin install token-sparen@token-sparen</code></pre>
<button type="button" id="copy" data-js hidden>Copy commands</button>
<span id="copy-status" role="status"></span></div>
<p>Start a new session and run <code>/token-sparen doctor</code>. Then ask Claude to run a long test
suite. If the output is trimmed, it ends with a <code>[token-sparen: kept ...]</code> marker. The
learner leaves some outputs whole, so not every long run is trimmed. Saved outputs are removed
after 14 days by default, or sooner if there are more than 200 files or 100 MB. See
<a href="{install}">Install</a> for the requirements.</p>
</div></section>"""
