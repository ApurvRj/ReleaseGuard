/* ReleaseGuard Web UI — zero-dependency dashboard with SVG metric charts */

const API_BASE = window.RELEASEGUARD_API_BASE || "";
let allScenarios = [];
let activeScenarioId = null;
let lastPayload = null;

const el = (id) => document.getElementById(id);

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

async function checkHealth() {
  const pill = el("apiStatus");
  try {
    const res = await fetch(`${API_BASE}/health`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    const ver = data.version || data.contract_version || "ok";
    pill.textContent = `API: ok (v${ver})`;
    pill.classList.add("ok");
  } catch (err) {
    pill.textContent = "API: offline";
    pill.classList.remove("ok");
  }
}

async function loadScenarios() {
  const res = await fetch(`${API_BASE}/scenarios`);
  allScenarios = res.ok ? await res.json() : [];
  renderScenarioList();
  // Auto-run the first postmortem scenario for an immediate live dashboard preview
  const preferred = allScenarios.find((s) => s.source === "postmortem_inspired") || allScenarios[0];
  if (preferred) {
    await selectAndRunScenario(preferred.scenario_id);
  }
}

function renderScenarioList() {
  const filter = el("sourceFilter").value;
  const list = el("scenarioList");
  const visible = allScenarios.filter((s) => filter === "all" || s.source === filter);

  if (!visible.length) {
    list.innerHTML = `<div class="empty-muted">No scenarios match filter.</div>`;
    return;
  }

  list.innerHTML = visible
    .map((s) => {
      const isPm = s.source === "postmortem_inspired";
      const activeCls = s.scenario_id === activeScenarioId ? "active" : "";
      return `
        <button class="scenario-card ${activeCls}" data-id="${escapeHtml(s.scenario_id)}">
          <div class="scenario-top">
            <span class="scenario-id">${escapeHtml(s.scenario_id)}</span>
            <span class="tag ${isPm ? "tag-pm" : ""}">${isPm ? "postmortem" : "synthetic"}</span>
          </div>
          <div class="scenario-notes">${escapeHtml(s.notes)}</div>
        </button>
      `;
    })
    .join("");

  list.querySelectorAll(".scenario-card").forEach((btn) => {
    btn.addEventListener("click", () => selectAndRunScenario(btn.dataset.id));
  });
}

async function selectAndRunScenario(scenarioId) {
  activeScenarioId = scenarioId;
  renderScenarioList();
  const payloadRes = await fetch(`${API_BASE}/scenarios/${encodeURIComponent(scenarioId)}`);
  if (!payloadRes.ok) return;
  const payload = await payloadRes.json();
  el("customJsonInput").value = JSON.stringify(payload, null, 2);
  await executeRun(payload);
}

async function executeRun(payload) {
  lastPayload = payload;
  const res = await fetch(`${API_BASE}/run`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    const errText = await res.text();
    throw new Error(`HTTP ${res.status}: ${errText}`);
  }
  const response = await res.json();
  renderVerdict(payload, response);
}

function barColor(value) {
  if (value >= 0.75) return "var(--rollback)";
  if (value >= 0.35) return "var(--hold)";
  return "var(--promote)";
}

function formatNum(v) {
  if (v === null || v === undefined) return "—";
  if (Math.abs(v) < 0.1 && v !== 0) return v.toFixed(4);
  if (Math.abs(v) < 10) return v.toFixed(2);
  return v.toFixed(1);
}

function buildLineChartSvg(baseline, canary) {
  const w = 360;
  const h = 140;
  const padL = 42;
  const padR = 10;
  const padT = 12;
  const padB = 22;

  const all = [...(baseline || []), ...(canary || [])].filter((x) => Number.isFinite(x));
  if (!all.length) return `<div class="empty-muted">No samples</div>`;

  let minV = Math.min(...all);
  let maxV = Math.max(...all);
  if (minV === maxV) {
    minV = minV * 0.9;
    maxV = maxV * 1.1 + 0.001;
  } else {
    const margin = (maxV - minV) * 0.12;
    minV -= margin;
    maxV += margin;
  }

  const maxLen = Math.max(baseline.length, canary.length, 2);
  const xOf = (i) => padL + (i / (maxLen - 1)) * (w - padL - padR);
  const yOf = (v) => padT + (1 - (v - minV) / (maxV - minV)) * (h - padT - padB);

  const pathFor = (arr) =>
    arr.map((v, i) => `${i === 0 ? "M" : "L"}${xOf(i).toFixed(1)},${yOf(v).toFixed(1)}`).join(" ");

  const gridLines = [0, 0.5, 1].map((t) => {
    const val = minV + (maxV - minV) * (1 - t);
    const y = padT + t * (h - padT - padB);
    return `
      <line x1="${padL}" y1="${y.toFixed(1)}" x2="${w - padR}" y2="${y.toFixed(1)}" stroke="#253046" stroke-dasharray="3 3" stroke-width="1"/>
      <text x="${padL - 6}" y="${(y + 3.5).toFixed(1)}" fill="#8ea0bb" font-size="9.5" text-anchor="end">${formatNum(val)}</text>
    `;
  }).join("");

  return `
    <svg class="chart-svg" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none">
      ${gridLines}
      <text x="${padL}" y="${h - 5}" fill="#8ea0bb" font-size="9">t=0</text>
      <text x="${w - padR}" y="${h - 5}" fill="#8ea0bb" font-size="9" text-anchor="end">t=${maxLen - 1}</text>
      <path d="${pathFor(baseline)}" fill="none" stroke="#60a5fa" stroke-width="2" stroke-linejoin="round" opacity="0.9"/>
      <path d="${pathFor(canary)}" fill="none" stroke="#f97316" stroke-width="2.2" stroke-linejoin="round"/>
    </svg>
  `;
}

function renderVerdict(payload, resp) {
  const verdict = resp.artifacts.verdict;
  const hero = el("verdictHero");
  hero.className = `verdict-hero v-${verdict}`;

  const inp = payload?.input || {};
  el("metaLine").textContent = `${inp.service || "service"} · ${inp.baseline_version || "baseline"} → ${inp.version || "canary"}`;
  const badge = el("verdictBadge");
  badge.textContent = verdict;
  badge.className = `verdict-badge badge-${verdict}`;

  const reviewChip = el("reviewChip");
  reviewChip.classList.toggle("hidden", !resp.needs_human_review);

  const sourceChip = el("sourceChip");
  sourceChip.classList.remove("hidden");
  sourceChip.textContent = `Explanation: ${resp.report.explanation_source}`;

  el("explanationText").textContent = resp.report.explanation;
  el("kpiRisk").textContent = resp.artifacts.risk_score.toFixed(2);
  el("kpiConfidence").textContent = `${Math.round(resp.confidence * 100)}%`;
  el("kpiSamples").textContent = resp.report.samples_used;
  el("runIdLabel").textContent = `run_id: ${resp.run_id}`;

  const rulesContainer = el("rulesContainer");
  rulesContainer.innerHTML = (resp.report.rules_triggered || [])
    .map((r) => `<span class="rule-chip">rule: ${escapeHtml(r)}</span>`)
    .join("");

  // Risk breakdown bars
  const breakdown = resp.artifacts.risk_breakdown || {};
  el("riskBars").innerHTML = Object.entries(breakdown)
    .map(([label, val]) => {
      const pct = Math.round(Math.min(1, Math.max(0, val)) * 100);
      return `
        <div class="bar-row">
          <span>${escapeHtml(label.replace("_", " "))}</span>
          <div class="bar-track"><div class="bar-fill" style="width:${pct}%;background:${barColor(val)};"></div></div>
          <span style="text-align:right;font-variant-numeric:tabular-nums;">${val.toFixed(2)}</span>
        </div>
      `;
    })
    .join("");

  // Change risk
  const cr = resp.artifacts.change_risk || {};
  el("changeMeta").textContent = `score: ${(cr.score ?? 0).toFixed(2)} · ${cr.files_changed ?? 0} file(s)`;
  const flags = [];
  if (cr.touches_db_migration) flags.push("DB migration");
  if (cr.touches_config) flags.push("Config change");
  if (cr.touches_dependencies) flags.push("Dependencies");
  if (cr.touches_auth_or_security) flags.push("Auth/security");
  if (cr.has_code_without_tests) flags.push("No tests");
  const factorsHtml = (cr.risk_factors || []).map((f) => `<li>${escapeHtml(f)}</li>`).join("");
  el("changeRiskBody").innerHTML = factorsHtml
    ? `<div class="chip-row" style="margin:0 0 8px;">${flags.map((f) => `<span class="tag tag-pm">${escapeHtml(f)}</span>`).join("")}</div><ul class="plain-list">${factorsHtml}</ul>`
    : `<span class="empty-muted">Low static change risk (no risky diff markers detected).</span>`;

  // Charts
  const mBase = inp.metrics?.baseline || {};
  const mCan = inp.metrics?.canary || {};
  const sigByName = Object.fromEntries((resp.artifacts.signals || []).map((s) => [s.name, s]));
  const metricNames = Array.from(new Set([...Object.keys(mBase), ...Object.keys(mCan)])).sort();
  el("chartsGrid").innerHTML = metricNames.length
    ? metricNames
        .map((name) => {
          const s = sigByName[name];
          const deltaLabel = s && s.delta_pct !== null && s.delta_pct !== undefined
            ? `${s.delta_pct >= 0 ? "+" : ""}${s.delta_pct.toFixed(1)}%`
            : "";
          return `
            <div class="chart-card">
              <div class="chart-title-row">
                <span class="chart-title">${escapeHtml(name)}</span>
                <span class="chart-stat">${deltaLabel} ${s ? `· ${s.status}` : ""}</span>
              </div>
              ${buildLineChartSvg(mBase[name] || [], mCan[name] || [])}
            </div>
          `;
        })
        .join("")
    : `<div class="empty-muted">No metric series in payload.</div>`;

  // Signal table
  const signals = resp.artifacts.signals || [];
  el("signalsBody").innerHTML = signals.length
    ? signals
        .map(
          (s) => `
          <tr>
            <td><strong>${escapeHtml(s.name)}</strong></td>
            <td>${formatNum(s.baseline)}</td>
            <td>${formatNum(s.canary)}</td>
            <td>${s.delta_pct !== null && s.delta_pct !== undefined ? `${s.delta_pct >= 0 ? "+" : ""}${s.delta_pct.toFixed(1)}%` : "—"}</td>
            <td>${s.p_value !== null && s.p_value !== undefined ? s.p_value.toExponential(2) : "—"}</td>
            <td>${s.effect_size !== null && s.effect_size !== undefined ? s.effect_size.toFixed(2) : "—"}</td>
            <td>${s.trend_slope_per_min !== null && s.trend_slope_per_min !== undefined ? `${(s.trend_slope_per_min * 100).toFixed(2)}%/m` : "—"}</td>
            <td><span class="status-pill status-${escapeHtml(s.status)}">${escapeHtml(s.status)}</span></td>
          </tr>`
        )
        .join("")
    : `<tr><td colspan="8" class="empty-muted">No signals computed.</td></tr>`;

  // Logs (supports both contract `new_error_signature_details` / string[] and legacy object[])
  const sigDetails = resp.artifacts.new_error_signature_details || resp.artifacts.new_error_signatures || [];
  el("logsBody").innerHTML = sigDetails.length
    ? sigDetails
        .map((s) => {
          if (typeof s === "string") {
            return `
              <div class="sig-item">
                <div class="sig-code">${escapeHtml(s)}</div>
              </div>`;
          }
          return `
          <div class="sig-item">
            <div class="sig-head">
              <span class="status-pill status-${s.severity === "high" ? "critical" : s.severity === "medium" ? "warn" : "ok"}">${escapeHtml(s.severity)}</span>
              <span class="meta-muted">canary count: ${s.canary_count} (baseline: 0)</span>
            </div>
            <div class="sig-code">${escapeHtml(s.signature)}</div>
          </div>`;
        })
        .join("")
    : `<span class="empty-muted">No new canary-only error signatures detected.</span>`;

  // Assumptions
  el("assumptionsList").innerHTML = (resp.report.assumptions || [])
    .map((a) => `<li>${escapeHtml(a)}</li>`)
    .join("");
}

async function loadHistory() {
  const res = await fetch(`${API_BASE}/runs?limit=25`);
  const body = el("historyBody");
  if (!res.ok) {
    body.innerHTML = `<tr><td colspan="7" class="empty-muted">Failed to fetch audit history.</td></tr>`;
    return;
  }
  const records = await res.json();
  if (!records.length) {
    body.innerHTML = `<tr><td colspan="7" class="empty-muted">No runs recorded yet.</td></tr>`;
    return;
  }
  body.innerHTML = records
    .map(
      (r) => `
      <tr class="clickable-row" data-run='${escapeHtml(JSON.stringify(r.run_id))}'>
        <td><code>${escapeHtml(r.run_id)}</code></td>
        <td>${escapeHtml(r.service)}</td>
        <td>${escapeHtml(r.baseline_version)} → ${escapeHtml(r.version)}</td>
        <td><span class="status-pill status-${r.verdict === "PROMOTE" ? "ok" : r.verdict === "HOLD" ? "warn" : r.verdict === "ROLLBACK" ? "critical" : "insufficient_data"}">${escapeHtml(r.verdict)}</span></td>
        <td>${Number(r.risk_score).toFixed(2)}</td>
        <td>${Math.round(Number(r.confidence) * 100)}%</td>
        <td class="meta-muted">${escapeHtml(r.created_at.slice(0, 19).replace("T", " "))}</td>
      </tr>`
    )
    .join("");
}

// Guided form helpers
function parseNumberList(raw) {
  if (!raw || !raw.trim()) return [];
  return raw
    .split(/[\s,;]+/)
    .map((tok) => tok.trim())
    .filter(Boolean)
    .map((tok) => {
      const n = Number(tok);
      if (!Number.isFinite(n)) throw new Error(`Invalid number: "${tok}"`);
      return n;
    });
}

function addMetricRow(name = "", baselineStr = "", canaryStr = "") {
  const row = document.createElement("div");
  row.className = "metric-row";
  row.innerHTML = `
    <input type="text" class="m-name" placeholder="metric_name" value="${escapeHtml(name)}" />
    <textarea class="m-base" placeholder="baseline values (e.g. 0.004, 0.005, ...)">${escapeHtml(baselineStr)}</textarea>
    <textarea class="m-can" placeholder="canary values (e.g. 0.004, 0.006, ...)">${escapeHtml(canaryStr)}</textarea>
    <button type="button" class="row-del" title="Remove metric">×</button>
  `;
  row.querySelector(".row-del").addEventListener("click", () => row.remove());
  el("metricRows").appendChild(row);
}

function addPromRow(name = "", baseQuery = "", canQuery = "") {
  const row = document.createElement("div");
  row.className = "metric-row";
  row.innerHTML = `
    <input type="text" class="p-name" placeholder="metric_name" value="${escapeHtml(name)}" />
    <textarea class="p-base" placeholder="baseline PromQL query">${escapeHtml(baseQuery)}</textarea>
    <textarea class="p-can" placeholder="canary PromQL query">${escapeHtml(canQuery)}</textarea>
    <button type="button" class="row-del" title="Remove query">×</button>
  `;
  row.querySelector(".row-del").addEventListener("click", () => row.remove());
  el("promRows").appendChild(row);
}

function initDefaultFormRows() {
  if (!el("metricRows").children.length) {
    addMetricRow("error_rate", "", "");
    addMetricRow("latency_p95_ms", "", "");
    addMetricRow("cpu", "", "");
    addMetricRow("memory", "", "");
  }
  if (!el("promRows").children.length) {
    addPromRow(
      "error_rate",
      'sum(rate(http_requests_total{track="baseline",status=~"5.."}[1m])) / sum(rate(http_requests_total{track="baseline"}[1m]))',
      'sum(rate(http_requests_total{track="canary",status=~"5.."}[1m])) / sum(rate(http_requests_total{track="canary"}[1m]))'
    );
    addPromRow(
      "latency_p95_ms",
      'histogram_quantile(0.95, sum(rate(http_request_duration_ms_bucket{track="baseline"}[1m])) by (le))',
      'histogram_quantile(0.95, sum(rate(http_request_duration_ms_bucket{track="canary"}[1m])) by (le))'
    );
  }
  // Default time window: last 30 minutes
  const now = new Date();
  const earlier = new Date(now.getTime() - 30 * 60 * 1000);
  if (!el("pStart").value) el("pStart").value = earlier.toISOString();
  if (!el("pEnd").value) el("pEnd").value = now.toISOString();
}

function populateFormFromPayload(payload) {
  if (!payload || !payload.input) return;
  const inp = payload.input;
  el("fService").value = inp.service || "";
  el("fBaseVer").value = inp.baseline_version || "";
  el("fCanVer").value = inp.version || "";
  el("fInterval").value = inp.metrics?.interval_seconds || 60;
  el("fDiff").value = inp.diff || "";
  el("fBaseLogs").value = (inp.logs?.baseline || []).join("\n");
  el("fCanLogs").value = (inp.logs?.canary || []).join("\n");
  if (inp.policy) {
    el("fMinSamples").value = inp.policy.min_samples ?? 20;
    el("fMaxErr").value = inp.policy.max_error_rate_increase ?? 0.02;
    el("fMaxP95").value = inp.policy.max_p95_increase_pct ?? 50;
  }

  el("metricRows").innerHTML = "";
  const mBase = inp.metrics?.baseline || {};
  const mCan = inp.metrics?.canary || {};
  const names = Array.from(new Set([...Object.keys(mBase), ...Object.keys(mCan)]));
  if (names.length) {
    names.forEach((n) => addMetricRow(n, (mBase[n] || []).join(", "), (mCan[n] || []).join(", ")));
  } else {
    addMetricRow("error_rate", "", "");
  }
}

function parseCsvIntoRows(csvText) {
  // Supports header columns like: error_rate_baseline, error_rate_canary
  // OR baseline_error_rate, canary_error_rate
  const lines = csvText.split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
  if (lines.length < 2) throw new Error("CSV needs a header row and at least one data row.");
  const headers = lines[0].split(",").map((h) => h.trim());
  const series = {};
  headers.forEach((h) => { series[h] = []; });

  for (let i = 1; i < lines.length; i++) {
    const cols = lines[i].split(",");
    headers.forEach((h, idx) => {
      const raw = (cols[idx] || "").trim();
      if (!raw) return;
      const num = Number(raw);
      if (Number.isFinite(num)) series[h].push(num);
    });
  }

  const pairs = {};
  headers.forEach((h) => {
    const low = h.toLowerCase();
    let metric = null;
    let side = null;
    if (low.endsWith("_baseline")) { metric = h.slice(0, -9); side = "baseline"; }
    else if (low.endsWith("_canary")) { metric = h.slice(0, -7); side = "canary"; }
    else if (low.startsWith("baseline_")) { metric = h.slice(9); side = "baseline"; }
    else if (low.startsWith("canary_")) { metric = h.slice(7); side = "canary"; }
    if (metric && side) {
      pairs[metric] = pairs[metric] || { baseline: [], canary: [] };
      pairs[metric][side] = series[h];
    }
  });

  const metricNames = Object.keys(pairs);
  if (!metricNames.length) {
    throw new Error("CSV headers should be named like error_rate_baseline,error_rate_canary (or baseline_*, canary_*).");
  }
  el("metricRows").innerHTML = "";
  metricNames.forEach((m) =>
    addMetricRow(m, pairs[m].baseline.join(", "), pairs[m].canary.join(", "))
  );
}

function hideAllDrawers() {
  el("formPanel").classList.add("hidden");
  el("customPanel").classList.add("hidden");
  el("historyPanel").classList.add("hidden");
}

// Event bindings
el("sourceFilter").addEventListener("change", renderScenarioList);

function openNewCheckForm() {
  hideAllDrawers();
  initDefaultFormRows();
  el("formPanel").classList.remove("hidden");
  el("formPanel").scrollIntoView({ behavior: "smooth", block: "start" });
  el("fService").focus({ preventScroll: true });
}

el("toggleFormBtn").addEventListener("click", () => {
  const opening = el("formPanel").classList.contains("hidden");
  if (opening) {
    openNewCheckForm();
  } else {
    el("formPanel").classList.add("hidden");
  }
});
el("skipScenariosBtn").addEventListener("click", openNewCheckForm);
el("sidebarSkipBtn").addEventListener("click", openNewCheckForm);
el("closeFormBtn").addEventListener("click", () => el("formPanel").classList.add("hidden"));

document.querySelectorAll(".tab-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll(".tab-pane").forEach((p) => p.classList.add("hidden"));
    btn.classList.add("active");
    el(btn.dataset.tab).classList.remove("hidden");
  });
});

el("addMetricRowBtn").addEventListener("click", () => addMetricRow("", "", ""));
el("addPromRowBtn").addEventListener("click", () => addPromRow("", "", ""));
el("fillFromScenarioBtn").addEventListener("click", () => populateFormFromPayload(lastPayload));

el("csvFileInput").addEventListener("change", async (e) => {
  const file = e.target.files?.[0];
  if (!file) return;
  const errEl = el("manualFormError");
  errEl.classList.add("hidden");
  try {
    const text = await file.text();
    parseCsvIntoRows(text);
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.remove("hidden");
  } finally {
    e.target.value = "";
  }
});

el("runFormBtn").addEventListener("click", async () => {
  const errEl = el("manualFormError");
  errEl.classList.add("hidden");
  try {
    const baseline = {};
    const canary = {};
    el("metricRows").querySelectorAll(".metric-row").forEach((row) => {
      const name = row.querySelector(".m-name").value.trim();
      if (!name) return;
      const bVals = parseNumberList(row.querySelector(".m-base").value);
      const cVals = parseNumberList(row.querySelector(".m-can").value);
      if (bVals.length || cVals.length) {
        baseline[name] = bVals;
        canary[name] = cVals;
      }
    });

    const payload = {
      run_id: `manual-${Date.now()}`,
      input: {
        service: el("fService").value.trim() || "my-service",
        baseline_version: el("fBaseVer").value.trim() || "baseline",
        version: el("fCanVer").value.trim() || "canary",
        diff: el("fDiff").value,
        metrics: {
          baseline,
          canary,
          interval_seconds: Math.max(1, Number(el("fInterval").value) || 60),
        },
        logs: {
          baseline: el("fBaseLogs").value.split(/\r?\n/).map((s) => s.trim()).filter(Boolean),
          canary: el("fCanLogs").value.split(/\r?\n/).map((s) => s.trim()).filter(Boolean),
        },
        policy: {
          min_samples: Math.max(1, Number(el("fMinSamples").value) || 20),
          max_error_rate_increase: Math.max(0, Number(el("fMaxErr").value) || 0.02),
          max_p95_increase_pct: Math.max(0, Number(el("fMaxP95").value) || 50),
        },
      },
    };
    el("customJsonInput").value = JSON.stringify(payload, null, 2);
    await executeRun(payload);
    el("formPanel").classList.add("hidden");
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.remove("hidden");
  }
});

el("runPromBtn").addEventListener("click", async () => {
  const errEl = el("promFormError");
  errEl.classList.add("hidden");
  try {
    const promUrl = el("pUrl").value.trim();
    if (!promUrl) throw new Error("Enter a Prometheus base URL (e.g. http://localhost:9090).");

    const baseline_queries = {};
    const canary_queries = {};
    el("promRows").querySelectorAll(".metric-row").forEach((row) => {
      const name = row.querySelector(".p-name").value.trim();
      const bq = row.querySelector(".p-base").value.trim();
      const cq = row.querySelector(".p-can").value.trim();
      if (name && bq && cq) {
        baseline_queries[name] = bq;
        canary_queries[name] = cq;
      }
    });
    if (!Object.keys(baseline_queries).length) {
      throw new Error("Add at least one metric with both baseline and canary PromQL queries.");
    }

    const reqBody = {
      run_id: `prom-${Date.now()}`,
      prometheus_url: promUrl,
      service: el("pService").value.trim() || "my-service",
      baseline_version: el("pBaseVer").value.trim() || "baseline",
      version: el("pCanVer").value.trim() || "canary",
      start: el("pStart").value.trim(),
      end: el("pEnd").value.trim(),
      step: el("pStep").value.trim() || "60s",
      baseline_queries,
      canary_queries,
      diff: el("pDiff").value,
    };

    const res = await fetch(`${API_BASE}/integrations/prometheus/fetch`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(reqBody),
    });
    if (!res.ok) {
      const errData = await res.json().catch(() => ({}));
      throw new Error(errData.detail || `HTTP ${res.status}`);
    }
    const verdictResp = await res.json();
    renderVerdict({ input: reqBody }, verdictResp);
    el("formPanel").classList.add("hidden");
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.remove("hidden");
  }
});

el("toggleCustomBtn").addEventListener("click", () => {
  const opening = el("customPanel").classList.contains("hidden");
  hideAllDrawers();
  if (opening) el("customPanel").classList.remove("hidden");
});
el("toggleHistoryBtn").addEventListener("click", async () => {
  const opening = el("historyPanel").classList.contains("hidden");
  hideAllDrawers();
  if (opening) {
    el("historyPanel").classList.remove("hidden");
    await loadHistory();
  }
});
el("refreshHistoryBtn").addEventListener("click", loadHistory);
el("runCustomBtn").addEventListener("click", async () => {
  const errEl = el("customJsonError");
  errEl.classList.add("hidden");
  try {
    const parsed = JSON.parse(el("customJsonInput").value);
    await executeRun(parsed);
    el("customPanel").classList.add("hidden");
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.remove("hidden");
  }
});

// Boot
checkHealth();
loadScenarios();
