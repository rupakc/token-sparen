// Landing page only. No network, no storage. Without this script the default demo panels stay
// visible. The pure functions of the lab are exported for tests that run in Node.
(function () {
  "use strict";

  const ARMS = ["light", "standard", "aggressive"];

  function seeded(seed) {
    let a = seed >>> 0;
    return function () {
      a = (a + 0x6d2b79f5) >>> 0;
      let t = Math.imul(a ^ (a >>> 15), 1 | a);
      t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
  }

  function normal(rng) {
    return Math.sqrt(-2 * Math.log(1 - rng())) * Math.cos(2 * Math.PI * rng());
  }

  // Marsaglia and Tsang's method; shapes below 1 use the usual power correction.
  function gamma(shape, rng) {
    if (shape < 1) return gamma(shape + 1, rng) * Math.pow(1 - rng(), 1 / shape);
    const d = shape - 1 / 3;
    const c = 1 / Math.sqrt(9 * d);
    for (;;) {
      const x = normal(rng);
      const v = Math.pow(1 + c * x, 3);
      if (v > 0 && Math.log(1 - rng()) < 0.5 * x * x + d - d * v + d * Math.log(v)) return d * v;
    }
  }

  function beta(a, b, rng) {
    const x = gamma(a, rng);
    const y = gamma(b, rng);
    return x + y > 0 ? x / (x + y) : 0;
  }

  function freshState() {
    const state = {};
    for (const arm of ARMS) state[arm] = { good: 0, bad: 0 };
    return state;
  }

  function regretBelief(state, params, arm) {
    const mean = params.arms[arm].regret;
    const k = params.kappa_regret;
    return [mean * k + state[arm].bad, (1 - mean) * k + state[arm].good];
  }

  function regretMean(state, params, arm) {
    const [a, b] = regretBelief(state, params, arm);
    return a / (a + b);
  }

  // The ladder: an arm opens only while every gentler arm is open, tried often enough and safe.
  function unlocked(state, params) {
    const open = [];
    for (const arm of ARMS) {
      const prev = open[open.length - 1];
      if (prev) {
        const seen = state[prev].good + state[prev].bad;
        if (seen < params.ladder_obs || regretMean(state, params, prev) > params.tau) break;
      }
      open.push(arm);
    }
    return open;
  }

  function observe(state, arm, bad, times, params) {
    if (!unlocked(state, params).includes(arm)) return false;
    state[arm][bad ? "bad" : "good"] += times;
    return true;
  }

  // One decision: the floor, then "sampled regret within the limit", then the most savings.
  function decide(state, params, open, rng) {
    if (rng() < params.floor) return "off";
    let best = "off";
    let most = 0;
    for (const arm of open) {
      const [ra, rb] = regretBelief(state, params, arm);
      if (beta(ra, rb, rng) > params.tau) continue;
      const mean = params.arms[arm].savings;
      const k = params.kappa_default;
      const s = beta(mean * k, (1 - mean) * k, rng);
      if (s > most) {
        best = arm;
        most = s;
      }
    }
    return best;
  }

  function simulate(state, params, draws, rng) {
    const open = unlocked(state, params);
    const count = { off: 0, light: 0, standard: 0, aggressive: 0 };
    for (let i = 0; i < draws; i++) count[decide(state, params, open, rng)] += 1;
    for (const arm of Object.keys(count)) count[arm] /= draws;
    return count;
  }

  const api = { seeded, beta, freshState, regretBelief, unlocked, observe, simulate };
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
    return;
  }

  const all = (sel, root) => Array.from((root || document).querySelectorAll(sel));
  const checked = (name) => document.querySelector('input[name="' + name + '"]:checked').value;

  all("[data-js]").forEach((el) => { el.hidden = false; });

  function showPanels(root, match, play) {
    for (const panel of all(".panel", root)) {
      const show = match(panel.dataset);
      panel.hidden = !show;
      panel.classList.toggle("play", show && play);
    }
  }

  const explorer = document.getElementById("explorer");
  function explore(play) {
    showPanels(explorer, (d) => d.sample === checked("sample") && d.level === checked("level"), play);
  }
  explorer.addEventListener("change", () => explore(true));
  explore(false);

  const path = document.getElementById("path");
  function follow(play) {
    showPanels(path, (d) => d.scenario === checked("scenario"), play);
  }
  path.addEventListener("change", () => follow(true));
  follow(false);

  const lab = document.getElementById("lab");
  const params = JSON.parse(lab.dataset.params);
  const scale = Number(lab.dataset.scale);
  let state = freshState();

  function draw(message) {
    const open = unlocked(state, params);
    const shares = simulate(state, params, 4000, seeded(11));
    for (const arm of ["off"].concat(ARMS)) {
      const row = lab.querySelector('[data-share="' + arm + '"]');
      const pct = Math.round(shares[arm] * 100);
      row.querySelector("progress").value = pct;
      row.querySelector("output").textContent = pct + " in 100";
    }
    const dice = seeded(23);
    for (const arm of ARMS) {
      const isOpen = open.includes(arm);
      const [a, b] = regretBelief(state, params, arm);
      for (const dot of all('[data-dots="' + arm + '"] circle', lab)) {
        const regret = beta(a, b, dice);
        dot.setAttribute("cx", (20 + Math.min(regret / scale, 1) * 600).toFixed(1));
        dot.classList.toggle("over", regret > params.tau);
      }
      lab.querySelector('[data-dots="' + arm + '"]').classList.toggle("locked", !isOpen);
      const input = lab.querySelector('input[value="' + arm + '"]');
      input.disabled = !isOpen;
      const seen = state[arm].good + state[arm].bad;
      lab.querySelector('[data-state="' + arm + '"]').textContent =
        isOpen ? seen + (seen === 1 ? " result" : " results") : "locked";
    }
    if (!open.includes(checked("arm"))) lab.querySelector('input[value="light"]').checked = true;
    document.getElementById("lab-status").textContent = message;
  }

  function feedback(bad, times) {
    const arm = checked("arm");
    const before = unlocked(state, params);
    observe(state, arm, bad, times, params);
    const after = unlocked(state, params);
    let message = bad
      ? "The agent needed the text back, so token-sparen now trusts " + arm + " less."
      : (times === 1 ? "One good trim" : times + " good trims") + " recorded for " + arm + ".";
    const opened = after.filter((x) => !before.includes(x));
    const closed = before.filter((x) => !after.includes(x));
    if (opened.length) message += " Now unlocked: " + opened.join(", ") + ".";
    if (closed.length) message += " Locked again: " + closed.join(", ") + ".";
    draw(message);
  }

  all("button[data-good]", lab).forEach((b) => {
    b.addEventListener("click", () => feedback(false, Number(b.dataset.good)));
  });
  lab.querySelector("button[data-bad]").addEventListener("click", () => feedback(true, 1));
  lab.querySelector("button[data-reset]").addEventListener("click", () => {
    state = freshState();
    lab.querySelector('input[value="light"]').checked = true;
    draw("Reset. Only light trimming is unlocked.");
  });
  draw("Only light trimming is unlocked.");

  const copy = document.getElementById("copy");
  copy.addEventListener("click", async () => {
    const status = document.getElementById("copy-status");
    try {
      await navigator.clipboard.writeText(document.getElementById("install-code").textContent);
      status.textContent = "Copied";
    } catch {
      status.textContent = "Copying failed. Select the commands and copy them yourself.";
    }
  });
})();
